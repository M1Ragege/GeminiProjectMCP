"""Scoped preflight and trusted editor failures, no live editors or tokens."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mcp.server.fastmcp.exceptions import ToolError

import outcomes
from blender_bridge import BlenderDeadlineError
from session_policy import local_read_only_carrier
from unity_bridge import UnityBridgeError

if __package__:
    from .test_mcp_contract import OfflineFixture
else:
    from test_mcp_contract import OfflineFixture


class Stage3MachineErrors(OfflineFixture):
    def issue(self, reply, code, retry):
        self.assertTrue(reply.isError)
        body = reply.structuredContent
        self.assertEqual(json.loads(reply.content[0].text), body)
        (issue,) = body["outcome"]["issues"]
        self.assertEqual((issue["code"], issue["retry"]), (code, retry))
        self.assertNotIn("FIXTURE_PRIVATE", issue["message"])
        return body, issue

    @staticmethod
    def unity_failure(cause):
        error = UnityBridgeError("fixture bridge returned a local read failure")
        error.__cause__ = cause
        return error

    async def test_read_only_visual_is_typed_without_dispatch(self):
        app = self.server(code_mode_only=True)
        args = dict(code="result = 1", visual="game_view")
        token = local_read_only_carrier.set(True)
        try:
            with patch("server.execute_code_mode", new_callable=AsyncMock) as execute:
                body, issue = self.issue(await app.call_tool("run_code", dict(args, outcome_version=1)),
                                         "ACCESS_DENIED", "never")
                self.assertIs(issue["dispatched"], False)
                self.assertEqual(body["outcome"]["effect"], "none")
                with self.assertRaisesRegex(ToolError, "editor visuals are unavailable"):
                    await app.call_tool("run_code", args)
                execute.assert_not_awaited()
        finally:
            local_read_only_carrier.reset(token)

    async def test_unity_reads_classify_only_known_typed_causes(self):
        editor = SimpleNamespace(
            url="http://127.0.0.1:9999/mcp", address="127.0.0.1:9876", close=AsyncMock(),
            list_tools=AsyncMock(side_effect=self.unity_failure(ConnectionRefusedError("FIXTURE_PRIVATE"))),
            list_resources=AsyncMock(side_effect=self.unity_failure(TimeoutError("FIXTURE_PRIVATE"))),
            read_resource=AsyncMock(side_effect=UnityBridgeError("unclassified fixture refusal")),
        )
        app = self.server(code_mode_only=True, unity=True, editor=editor)
        for code, expected, retry in (
            ("result=unity.list_tools()", "UNITY_UNAVAILABLE", "after_fix"),
            ("result=unity.list_resources()", "UNITY_READ_TIMEOUT", "safe_read"),
            ('result=unity.read_resource("fixture://resource")', "SCRIPT_FAILED", "inspect_first"),
        ):
            with self.subTest(code=code):
                body, _ = self.issue(await app.call_tool("run_code", dict(code=code, outcome_version=1)),
                                     expected, retry)
                self.assertEqual(body["outcome"]["effect"], "none")
        for mock in (editor.list_tools, editor.list_resources, editor.read_resource):
            mock.assert_awaited_once()

    async def test_blender_read_deadline_and_unsupported_dry_run(self):
        command = AsyncMock(side_effect=BlenderDeadlineError(dispatched=True))
        editor = SimpleNamespace(
            url="http://127.0.0.1:9999/mcp", address="127.0.0.1:9876",
            close=AsyncMock(), send_command=command,
        )
        app = self.server(code_mode_only=True, blender=True, editor=editor)
        # The known read was sent, but no edit was requested.
        body, issue = self.issue(await app.call_tool(
            "run_code", dict(code="result=blender.ping()", outcome_version=1)), "BLENDER_READ_TIMEOUT", "safe_read")
        self.assertIs(issue["dispatched"], True)
        self.assertEqual(body["outcome"]["effect"], "none")
        command.assert_awaited_once()
        command.reset_mock()
        body, issue = self.issue(await app.call_tool("run_code", dict(
            code='result=blender.command("execute_code", {})', dry_run=True, outcome_version=1)),
            "DRY_RUN_UNSUPPORTED", "never")
        self.assertIs(issue["dispatched"], False)
        self.assertEqual(body["outcome"]["effect"], "none")
        command.assert_not_awaited()

    async def test_known_read_after_effect_preserves_inspect_guard(self):
        calls = []

        async def fixture():
            calls.append(1)
            outcomes.record("write", effect="applied")
            error = self.unity_failure(TimeoutError("FIXTURE_PRIVATE"))
            outcomes.tag_unity_read_failure(error)
            raise ToolError("later read failed") from error

        reply = await outcomes.invoke(fixture, (), {}, version=1, limit=64000)
        body, issue = self.issue(reply, "UNITY_READ_TIMEOUT", "inspect_first")
        self.assertEqual((body["outcome"]["status"], body["outcome"]["effect"]), ("partial", "applied"))
        self.assertIn("without repeating the script", issue["message"])
        self.assertEqual(calls, [1])
