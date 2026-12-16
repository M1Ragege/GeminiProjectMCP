"""Trusted source of structured Code Mode error guidance, without live services."""

import hashlib
import json
from unittest.mock import patch

from mcp.server.fastmcp.exceptions import ToolError

import code_mode
import outcomes
from project_scopes import ProjectScope

if __package__:
    from .test_mcp_contract import OfflineFixture
else:
    from test_mcp_contract import OfflineFixture


class MachineErrorGuidanceTests(OfflineFixture):
    def setUp(self):
        super().setUp()
        self.raw = b"one\ntwo\nthree\n"
        self.path = self.root / "Assets" / "source.txt"
        self.path.write_bytes(self.raw)

    def issue(self, reply, expected, retry):
        self.assertTrue(reply.isError)
        body = reply.structuredContent
        self.assertEqual(json.loads(reply.content[0].text), body)
        self.assertLessEqual(len(reply.content[0].text), code_mode.MAX_OUTPUT_CHARS)
        self.assertTrue(body["check_before_retry"])
        (issue,) = body["outcome"]["issues"]
        self.assertEqual((issue["code"], issue["retry"]), (expected, retry))
        self.assertTrue(issue["message"])
        self.assertNotIn(str(self.root), issue["message"])
        return body, issue

    async def test_missing_file_is_observed_and_legacy_error_is_unchanged(self):
        app = self.server(code_mode_only=True)
        request = {"code": 'read_file("Assets/not-created.txt")', "project": "Fixture"}
        body, item = self.issue(await app.call_tool("run_code", {**request, "outcome_version": 1}),
                                "FILE_NOT_FOUND", "after_fix")
        self.assertIn("read-only listing", item["message"])
        with self.assertRaisesRegex(ToolError, "FileNotFoundError"):
            await app.call_tool("run_code", request)
        self.assertEqual(body["outcome"]["effect"], "none")
        for code in ('read_text("Assets/not-created.txt")', 'file_info("Assets/sourc.txt")'):
            self.issue(await app.call_tool("run_code", dict(code=code, outcome_version=1)),
                       "FILE_NOT_FOUND", "after_fix")
        exists = await app.call_tool(
            "run_code", dict(code='exists("Assets/not-created.txt")', outcome_version=1))
        self.assertFalse(exists.isError)
        self.assertIs(exists.structuredContent["result"], False)
        self.assertEqual(exists.structuredContent["outcome"]["issues"], [])

    async def test_stale_read_batch_and_edit_guards(self):
        app = self.server(code_mode_only=True)
        for code in (
            'read_file("Assets/source.txt", if_match="0" * 64)',
            'read_windows("Assets/source.txt", [[1, 1, 1]], if_match="0" * 64)',
            'replace_text("Assets/source.txt", "0" * 64, "one", "new", dry_run=True)',
        ):
            with self.subTest(code=code):
                body, item = self.issue(await app.call_tool("run_code", dict(code=code, outcome_version=1)),
                                        "VERSION_MISMATCH", "safe_read")
                self.assertEqual(body["outcome"]["effect"], "none")
                self.assertIn("current file version", item["message"])
        self.assertEqual(self.path.read_bytes(), self.raw)

    async def test_project_scope_denial_precedes_io(self):
        self.ws.set_scope(ProjectScope(excluded_dirs=["Assets/Hidden"]))
        app = self.server(code_mode_only=True)
        reply = await app.call_tool(
            "run_code", dict(code='read_file("Assets/Hidden/absent.txt")', outcome_version=1))
        _, item = self.issue(reply, "ACCESS_DENIED", "never")
        self.assertNotIn("Hidden", item["message"])

    async def test_real_budgets_classify_without_changing_the_limits(self):
        app = self.server(code_mode_only=True)
        args = dict(outcome_version=1)
        with patch.object(code_mode, "MAX_IO_CALLS", 1):
            reply = await app.call_tool("run_code", dict(
                code='read_file("Assets/source.txt"); read_file("Assets/source.txt")', **args))
            self.issue(reply, "LIMIT_EXCEEDED", "after_fix")
        reply = await app.call_tool("run_code", dict(
            code='read_windows("Assets/source.txt", [[1, 1, 1], [2, 1, 1]], max_output_chars=512)', **args))
        self.issue(reply, "LIMIT_EXCEEDED", "after_fix")

    async def test_argument_syntax_and_unversioned_read(self):
        app = self.server(code_mode_only=True)
        for code, expected in (
            ('read_windows("Assets/source.txt", [])', "INVALID_ARGUMENT"),
            ('read_windows("Assets/source.txt", [[1, 1, 9]])', "INVALID_ARGUMENT"),
            ("result = (", "SYNTAX_ERROR"),
        ):
            with self.subTest(code=code):
                self.issue(await app.call_tool("run_code", dict(code=code, outcome_version=1)),
                           expected, "after_fix")
        digest = hashlib.sha256(self.raw).hexdigest()
        with patch("workspace.FILE_LIMIT", 2):
            reply = await app.call_tool("run_code", dict(
                code=f'read_file("Assets/source.txt", if_match={digest!r})', outcome_version=1))
            self.issue(reply, "VERSION_UNAVAILABLE", "never")

    async def test_unattached_error_keeps_generic_fallback(self):
        async def ordinary_error():
            # The exception type alone supplies no trusted operation evidence.
            raise ToolError("failed with a message") from FileNotFoundError("unproven error")
        reply = await outcomes.invoke(ordinary_error, (), {}, version=1, limit=64000)
        self.issue(reply, "SCRIPT_FAILED", "inspect_first")

    async def test_prior_effect_forces_inspection_not_replay(self):
        calls = []

        async def operation():
            calls.append(1)
            outcomes.record("write", effect="applied")
            exc = FileNotFoundError("offline source disappeared")
            outcomes.tag_filesystem_failure(exc)
            raise ToolError("later operation failed") from exc

        reply = await outcomes.invoke(operation, (), {}, version=1, limit=64000)
        body, issue = self.issue(reply, "FILE_NOT_FOUND", "inspect_first")
        self.assertEqual((body["outcome"]["status"], body["outcome"]["effect"]), ("partial", "applied"))
        self.assertIn("without repeating the script", issue["message"])
        self.assertEqual(calls, [1])
