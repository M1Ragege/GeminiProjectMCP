"""A02: request-local, opt-in outcomes. No live services or editor processes."""

import asyncio
import base64
import json
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, ImageContent, TextContent
from pydantic import TypeAdapter

import outcomes
from blender_bridge import BlenderBridgeError
from codex_relay import local_request
from outcomes import Issue, OutcomeCollector
from project_jobs import ProjectJobs
from server import OutcomeVersion
from visual_review import VisualReview

if __package__:
    from .test_mcp_contract import OfflineFixture
else:
    from test_mcp_contract import OfflineFixture


async def call(fn, *args, version=1):
    return await outcomes.invoke(fn, args, {}, version=version, limit=64_000)


class CollectorTests(unittest.TestCase):
    def test_bounded_issues_keep_unknown_even_after_recovered_errors(self):
        collector = OutcomeCollector()
        for index in range(12):
            collector.record(step=index, operation="read", state="failed", effect="none",
                             issue=Issue("READ_FAILED", "read", "warning", "safe_read", "m\n" * 200))
        self.assertEqual(collector.status, "ok")
        self.assertFalse(collector.is_error)
        collector.record(step=12, operation="edit", state="unknown", effect="unknown",
                         issue=Issue("UNITY_OUTCOME_UNKNOWN", "dispatch", "error", "inspect_first",
                                     "token=not-for-the-wire", dispatched=True))
        collector.verify(check="compile", state="failed", required=True)
        result = collector.finish()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["effect"], "unknown")
        self.assertTrue(collector.is_error)
        self.assertEqual(len(result["issues"]), 8)
        self.assertEqual(result["issues_omitted"], 5)
        self.assertLessEqual(max(len(i["message"]) for i in result["issues"]), 300)
        self.assertEqual(result["issues"][-1]["step"], 12)
        self.assertEqual(result["issues"][-1]["retry"], "inspect_first")
        self.assertNotIn("not-for-the-wire", str(result))
        bad = Issue("BAD_TEXT", "verify", "warning", "safe_read", "broken \ud800")
        self.assertEqual(bad.public(1)["message"], "broken ?")

    def test_required_and_optional_checks_are_distinct(self):
        for state, required, status in [("passed", True, "ok"), ("incomplete", False, "ok"),
                                         ("incomplete", True, "partial"), ("failed", True, "failed")]:
            with self.subTest(state=state, required=required):
                collector = OutcomeCollector()
                collector.verify(check="compile", state=state, required=required)
                self.assertEqual(collector.finish()["verification"], state)
                self.assertEqual(collector.status, status)
                self.assertEqual(collector.is_error, status != "ok")

    def test_version_rejects_coercion(self):
        adapter = TypeAdapter(OutcomeVersion)
        for bad in (2, 0, True, 1.0, "1", {}):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                adapter.validate_python(bad)
        self.assertEqual(adapter.validate_python(1), 1)
        self.assertIsNone(adapter.validate_python(None))


class InvocationTests(unittest.IsolatedAsyncioTestCase):
    def wire(self, reply):
        self.assertIsInstance(reply, CallToolResult)
        self.assertEqual(json.loads(reply.content[0].text), reply.structuredContent)
        self.assertLessEqual(len(reply.content[0].text), 64_000)
        return reply.structuredContent

    async def test_legacy_and_optin_do_not_infer_from_user_result(self):
        value = {"result": {"ok": False, "success": False, "outcome": {"effect": "unknown"}},
                 "stats": {"write_ops": 7}}
        calls = []

        async def operation():
            calls.append(1)
            return value

        self.assertIs(await call(operation, version=None), value)
        reply = await call(operation)
        self.assertFalse(reply.isError)
        self.assertEqual(self.wire(reply), {**value, "outcome": {
            "version": 1, "status": "ok", "effect": "none", "verification": "not_requested", "issues": []}})
        self.assertNotIn("outcome", value)
        with self.assertRaises(ValueError):
            await call(operation, version=9)
        self.assertEqual(len(calls), 2)

    async def test_partial_and_unknown_no_replay(self):
        count = []

        async def edit(state):
            count.append(state)
            outcomes.record("write", effect="applied")
            if state == "failed":
                raise ToolError("later step failed")
            outcomes.record("batch", state=state, effect=state, issue=Issue(
                "BATCH_ERROR", "dispatch", "error", "inspect_first", "Inspect before retry."))
            return {"result": {"success": True}}

        for state in ("failed", "partial", "unknown"):
            with self.subTest(state=state):
                reply = await call(edit, state)
                self.assertTrue(reply.isError)
                data = self.wire(reply)
                self.assertEqual(data["outcome"]["effect"], "applied" if state == "failed" else state)
                self.assertEqual(data["outcome"]["status"], "partial" if state == "failed" else state)
                if state == "unknown":
                    self.assertEqual(data["next"], "inspect")
        self.assertEqual(count, ["failed", "partial", "unknown"])
        with self.assertRaises(ToolError):
            await call(edit, "failed", version=None)

    async def test_optional_missing_evidence_preserves_attachments(self):
        images = [ImageContent(type="image", mimeType="image/png", data=s) for s in ("MTIz", "NDU2")]
        raw = CallToolResult(content=[TextContent(type="text", text="old"), *images],
                             structuredContent={"result": 7, "visual_checks": [{"before_error": "no viewport"}]})

        async def operation():
            outcomes.record("edit", effect="applied")
            return raw

        self.assertIs(await call(operation, version=None), raw)
        reply = await call(operation)
        self.assertFalse(reply.isError)
        self.assertEqual(reply.content[1:], images)
        self.assertNotIn("MTIz", reply.content[0].text)
        outcome = self.wire(reply)["outcome"]
        self.assertEqual((outcome["status"], outcome["effect"], outcome["verification"]),
                         ("ok", "applied", "incomplete"))
        self.assertEqual(outcome["issues"][0]["severity"], "warning")
        self.assertEqual(raw.content[0].text, "old")

    async def test_known_diagnostics_redacted_without_mutating_legacy_or_user_data(self):
        async def fail():
            raise ToolError("token=EXAMPLE_FAKE")

        async def shot(**kwargs):
            raise ToolError("password=EXAMPLE_FAKE")

        raw = await VisualReview(asyncio.Lock(), unity_shot=shot).run(fail, "scene_view")
        raw.structuredContent["result"] = {"error": "token=USER_VALUE"}

        async def visual():
            return raw

        for operation in (fail, visual):
            reply = await call(operation)
            self.assertTrue(reply.isError)
            data = self.wire(reply)
            self.assertNotIn("EXAMPLE_FAKE", reply.content[0].text)
        self.assertEqual(data["result"]["error"], "token=USER_VALUE")
        self.assertIn("EXAMPLE_FAKE", raw.structuredContent["error"])
        self.assertIn("EXAMPLE_FAKE", raw.structuredContent["visual_checks"][0]["before_error"])

    async def test_publication_compaction_or_encoding_failure_runs_only_once(self):
        count = []

        async def operation(value):
            count.append(1)
            outcomes.record("write", effect="applied")
            return {"result": value, "next": "inspect", "stdout": "\t" * 500}

        for value in ("y" * 63_500, "x" * 63_990, object(), "\ud800"):
            reply = await call(operation, value)
            data = self.wire(reply)
            self.assertEqual(data["outcome"]["effect"], "applied")
            self.assertEqual(data["next"], "inspect")
            if isinstance(value, str) and value.startswith("y"):
                self.assertTrue(data["stdout_truncated"])
                self.assertEqual(data["result"], value)
                self.assertEqual(data["stdout_omitted_chars"] + len(data["stdout"]), 500)
            else:
                self.assertTrue(data["truncated"])
                self.assertIsNone(data["result"])
            if reply.isError:
                self.assertEqual(data["outcome"]["status"], "partial")
                self.assertEqual(data["outcome"]["issues"][0]["code"], "OUTCOME_ENCODING_FAILED")
        self.assertEqual(len(count), 4)

    async def test_concurrent_workers_and_nested_job_do_not_mix(self):
        barrier = asyncio.Barrier(2)

        async def job():
            outcomes.verify("compile", state="incomplete", required=True)
            return {"result": {"success": True}}

        async def operation(effect):
            collector = outcomes.active()
            await asyncio.to_thread(outcomes.record, "write", effect=effect)
            await barrier.wait()
            nested = await ProjectJobs._execute(lambda code: call(job), "fixed job")
            self.assertEqual(nested["status"], "failed")
            self.assertIs(outcomes.active(), collector)
            return {"result": nested}

        replies = await asyncio.gather(call(operation, "simulated"), call(operation, "applied"))
        for reply, expected in zip(replies, ("simulated", "applied")):
            outcome = self.wire(reply)["outcome"]
            self.assertEqual((outcome["status"], outcome["effect"], outcome["verification"]),
                             ("ok", expected, "not_requested"))
        self.assertIsNone(outcomes.active())

    async def test_job_legacy_visual_and_unknown(self):
        for raw, expected in [
            ({"result": {"ok": True}}, "completed"),
            ({"result": {"success": False}}, "failed"),
            ({"result": {"compile_state": "unknown"}}, "failed"),
            ({"result": {"success": True}, "outcome": {"status": "unknown"}}, "failed"),
            ({"result": {"ok": True}, "truncated": True}, "error"),
            (CallToolResult(content=[], structuredContent={"result": {"ok": True}}), "completed"),
            (CallToolResult(content=[], structuredContent={"result": {"ok": True}}, isError=True), "failed"),
        ]:
            with self.subTest(expected=expected):
                async def run(code):
                    return raw

                job = await ProjectJobs._execute(run, "fixed")
                self.assertEqual(job["status"], expected)
                self.assertNotIn("outcome", job)


class WireTests(OfflineFixture):
    async def test_sdk_client_roundtrip_uses_registered_handler(self):
        # The SDK fixture performs initialize() and connects via in-memory channels only.
        app = self.server(code_mode_only=True)
        async with create_connected_server_and_client_session(app) as client:
            tools = (await client.list_tools()).tools
            run = next(tool for tool in tools if tool.name == "run_code")
            self.assertIn("outcome_version", run.inputSchema["properties"])
            code = "result = [3, 1, 3]"
            old = await client.call_tool("run_code", {"code": code})
            self.assertFalse(old.isError)
            self.assertIsNone(old.structuredContent)
            legacy = json.loads(old.content[0].text)
            self.assertNotIn("outcome", legacy)
            current = await client.call_tool("run_code", {"code": code, "outcome_version": 1})
            self.assertFalse(current.isError)
            data = json.loads(current.content[0].text)
            self.assertEqual(data, current.structuredContent)
            self.assertEqual(data.pop("outcome")["status"], "ok")
            self.assertEqual(data, legacy)
            bad = await client.call_tool("run_code", {"code": "result = missing_name", "outcome_version": 1})
            self.assertTrue(bad.isError)
            self.assertEqual(bad.structuredContent["outcome"]["status"], "failed")
            self.assertEqual(bad.structuredContent, json.loads(bad.content[0].text))
            with patch("server.execute_code_mode", new_callable=AsyncMock) as execute:
                for version in (True, 1.0, "null", "1", 2):
                    rejected = await client.call_tool("run_code", {
                        "code": 'create_file("invalid.txt","x")', "outcome_version": version})
                    self.assertTrue(rejected.isError, repr(version))
                execute.assert_not_awaited()
            self.assertFalse((self.root / "invalid.txt").exists())

    async def test_only_run_code_exposes_optional_version(self):
        app = self.server(unity=True)
        tools = {tool.name: tool for tool in await app.list_tools()}
        self.assertIn("unity_run_code", tools)
        for name, tool in tools.items():
            properties = tool.inputSchema["properties"]
            if name == "run_code":
                self.assertEqual(list(properties)[-1], "outcome_version")
                self.assertNotIn("outcome_version", tool.inputSchema.get("required", ()))
                self.assertIn({"const": 1, "type": "integer"}, properties["outcome_version"]["anyOf"])
                self.assertIsNone(tool.outputSchema)
            else:
                self.assertNotIn("outcome_version", properties)

    async def test_invalid_version_rejected_before_any_effect(self):
        app = self.server(code_mode_only=True)
        with patch("server.execute_code_mode", new_callable=AsyncMock) as execute:
            for invalid in (0, -1, 2, True, False, 1.0, "1", "null", " null ", "", [], {}):
                with self.subTest(version=invalid), self.assertRaises(ToolError):
                    await app.call_tool("run_code", {
                        "code": 'create_file("forbidden.txt", "not executed")', "outcome_version": invalid})
            execute.assert_not_awaited()
        self.assertFalse((self.root / "forbidden.txt").exists())

    async def test_confirmed_edits_and_dry_run_not_attempt_counters(self):
        app = self.server(code_mode_only=True)

        async def execute(code, **kw):
            return await app.call_tool("run_code", {"code": code, "outcome_version": 1, **kw})

        create = 'create_file("once.txt", "old")'
        simulated = await execute(create, dry_run=True)
        self.assertEqual(simulated.structuredContent["outcome"]["effect"], "simulated")
        self.assertFalse((self.root / "once.txt").exists())
        oversized = await execute(create + '\nresult = "x" * 71000')
        self.assertEqual(oversized.structuredContent["outcome"]["effect"], "applied")
        self.assertTrue(oversized.structuredContent["truncated"])
        self.assertEqual(oversized.structuredContent["stats"]["write_ops"], 1)
        self.assertEqual((self.root / "once.txt").read_text(), "old")
        refused = await execute(create)
        self.assertTrue(refused.isError)
        self.assertEqual(refused.structuredContent["outcome"]["effect"], "none")
        recovered = await execute(
            'try:\n    create_file("once.txt", "duplicate")\nexcept WorkspaceError:\n    result=read_text("once.txt")')
        self.assertFalse(recovered.isError)
        self.assertEqual(recovered.structuredContent["result"], "old")
        self.assertEqual(recovered.structuredContent["outcome"]["status"], "ok")
        self.assertEqual(recovered.structuredContent["outcome"]["effect"], "none")
        for code in ('replace_text("once.txt",read_version("once.txt")["sha256"],"old","new")',
                     'create_directory("sub")', 'move_file("once.txt","sub/once.txt")'):
            with self.subTest(script=code):
                result = await execute(code)
                self.assertFalse(result.isError)
                self.assertEqual(result.structuredContent["outcome"]["effect"], "applied")
        failure = await execute('delete_file("sub/once.txt")\nresult = missing_name')
        self.assertTrue(failure.isError)
        outcome = failure.structuredContent["outcome"]
        self.assertEqual((outcome["status"], outcome["effect"]), ("partial", "applied"))
        self.assertFalse((self.root / "sub/once.txt").exists())

    async def test_test_runner_verdict_from_adapter_not_sandbox_result(self):
        app = self.server(code_mode_only=True)
        (self.root / "run_tests.py").write_text("# fixture: never run")
        for raw, expected in [({"ok": True}, "passed"), ({"ok": False}, "failed"), ({}, "incomplete")]:
            with self.subTest(expected=expected):
                proc = SimpleNamespace(returncode=0, stdout=json.dumps(raw), stderr="")
                with patch("code_mode.subprocess.run", return_value=proc) as run:
                    result = await app.call_tool("run_code", {
                        "code": "run_tests()\nresult = {'ok': True}", "outcome_version": 1})
                    run.assert_called_once()
                self.assertEqual(result.structuredContent["outcome"]["verification"], expected)
                self.assertEqual(result.isError, expected != "passed")

    async def test_missing_runner_report_after_launch_cannot_be_hidden_by_script(self):
        app = self.server(code_mode_only=True)
        (self.root / "run_tests.py").write_text("# fixture: never run")
        caught = "try:\n    run_tests()\nexcept WorkspaceError:\n    pass\nresult=True"
        for stdout in ("", "broken", "[]", None):
            for code in (caught, "run_tests()"):
                with self.subTest(stdout=stdout, caught=code == caught):
                    proc = SimpleNamespace(returncode=0, stdout=stdout, stderr="PRIVATE_TEST_MARKER")
                    timeout = subprocess.TimeoutExpired(["fixture"], 2) if stdout is None else None
                    with patch("code_mode.subprocess.run", return_value=proc, side_effect=timeout) as run:
                        reply = await app.call_tool("run_code", {"code": code, "outcome_version": 1})
                        run.assert_called_once()
                    self.assertTrue(reply.isError)
                    self.assertNotIn("PRIVATE_TEST_MARKER", reply.content[0].text)
                    self.assertEqual(json.loads(reply.content[0].text), reply.structuredContent)
                    outcome = reply.structuredContent["outcome"]
                    self.assertEqual((outcome["status"], outcome["verification"]), ("partial", "incomplete"))
                    self.assertEqual([i["code"] for i in outcome["issues"]], ["TESTS_UNVERIFIED"])
                    self.assertTrue(outcome["issues"][0]["dispatched"])
                    if code == caught:
                        self.assertIs(reply.structuredContent["result"], True)
        with patch("code_mode.subprocess.run", return_value=SimpleNamespace(
                returncode=1, stdout="bad", stderr="legacy detail")) as run:
            with self.assertRaisesRegex(ToolError, "legacy detail"):
                await app.call_tool("run_code", {"code": "run_tests()"})
            run.assert_called_once()

    async def test_no_runner_verification_before_launch(self):
        app = self.server(code_mode_only=True)
        (self.root / "run_tests.py").write_text("# fixture: never run")
        with patch("code_mode.subprocess.run", side_effect=OSError("cannot start")) as run:
            blocked = await app.call_tool("run_code", {"code": 'run_tests(filters=["--bad"])', "outcome_version": 1})
            run.assert_not_called()
            unavailable = await app.call_tool("run_code", {"code": "run_tests()", "outcome_version": 1})
            run.assert_called_once()
        for reply in (blocked, unavailable):
            self.assertTrue(reply.isError)
            self.assertEqual(reply.structuredContent["outcome"]["verification"], "not_requested")

    async def test_image_limit_omits_the_seventh_frame_from_v1_json_only(self):
        images = [base64.b64encode(f"fixture-image-{i}".encode()).decode() for i in range(7)]
        for name in ("manage_camera", "manage_scene"):
            with self.subTest(tool=name):
                blocks = [{"type": "image", "mime_type": "image/png", "width": 42, "height": 21, "data": b64}
                          for b64 in images]
                blocks.extend([{"type": "audio", "data": "YXVkaW8="},
                               {"type": "resource", "resource": {"blob": "YmxvYg=="}}])
                editor = SimpleNamespace(url="http://127.0.0.1:9999/mcp", close=AsyncMock(),
                                         call_tool=AsyncMock(return_value={"tool": name, "content": blocks}))
                app = self.server(code_mode_only=True, unity=True, editor=editor)
                code = f"result=unity.call_tool({name!r},{{'action':'screenshot'}},include_binary=True)"
                legacy = await app.call_tool("run_code", {"code": code})
                self.assertEqual(legacy.structuredContent["result"]["content"], blocks)
                self.assertEqual([b.data for b in legacy.content[1:]], images[:6])
                reply = await app.call_tool("run_code", {"code": code, "outcome_version": 1})
                self.assertEqual(editor.call_tool.await_count, 2)
                self.assertEqual(json.loads(reply.content[0].text), reply.structuredContent)
                self.assertEqual([b.data for b in reply.content[1:]], images[:6])
                summary = reply.structuredContent["result"]["content"]
                for item, data in zip(summary, images):
                    self.assertNotIn(data, reply.content[0].text)
                    self.assertNotIn("data", item)
                    self.assertTrue(item["data_omitted"])
                    self.assertEqual(item["base64_length"], len(data))
                    self.assertEqual((item["width"], item["height"]), (42, 21))
                self.assertEqual([b["omission_reason"] for b in summary[:7]],
                                 ["attachment"] * 6 + ["attachment_limit"])
                self.assertNotIn("data", summary[7])
                self.assertNotIn("blob", summary[8]["resource"])
                self.assertEqual(blocks[6]["data"], images[6])

    async def test_blender_and_attachment_order_without_live_editors(self):
        command = AsyncMock(return_value={"executed": True})
        editor = SimpleNamespace(
            address="127.0.0.1:9876", url="http://127.0.0.1:9999/mcp", close=AsyncMock(),
            send_command=command, capture_viewport_screenshot=AsyncMock(side_effect=BlenderBridgeError("absent")),
            call_tool=AsyncMock(return_value={
                "tool": "manage_camera", "content": [
                    {"type": "image", "mime_type": "image/png", "data": b64} for b64 in ("QUJD", "REVG")]})
        )
        app = self.server(code_mode_only=True, unity=True, blender=True, editor=editor)
        shot = "result=unity.call_tool('manage_camera',{'action':'screenshot'},include_binary=True)"
        reply = await app.call_tool("run_code", {
            "code": "blender.execute_code('fixture')\n" + shot, "outcome_version": 1})
        self.assertFalse(reply.isError)
        data = reply.structuredContent
        self.assertEqual(json.loads(reply.content[0].text), data)
        self.assertEqual([b.data for b in reply.content[1:]], ["QUJD", "REVG"])
        self.assertNotIn("QUJD", reply.content[0].text)
        self.assertEqual(data["outcome"]["effect"], "applied")
        self.assertEqual(data["outcome"]["verification"], "incomplete")
        self.assertEqual(command.await_count, 1)
        command.side_effect = BlenderBridgeError("reply lost")
        lost = await app.call_tool("run_code", {"code": "blender.execute_code('fixture')", "outcome_version": 1})
        self.assertTrue(lost.isError)
        self.assertEqual(lost.structuredContent["outcome"]["status"], "unknown")
        self.assertEqual(lost.structuredContent["next"], "inspect")
        self.assertEqual(command.await_count, 2)

    async def test_legacy_and_v1_in_memory_for_both_request_contexts(self):
        for local in (True, False):
            token = local_request.set(local)
            try:
                app = self.server(code_mode_only=True, activity_log_path=self.root / "activity.jsonl")
                code = "result = {'success': False, 'verification': 'failed'}"
                for version in ({}, {"outcome_version": None}):
                    legacy = await app.call_tool("run_code", {"code": code, **version})
                    self.assertIsInstance(legacy, list)
                    old = json.loads(legacy[0].text)
                    self.assertNotIn("outcome", old)
                reply = await app.call_tool("run_code", {"code": code, "outcome_version": 1})
                self.assertIsInstance(reply, CallToolResult)
                self.assertFalse(reply.isError)
                data = json.loads(reply.content[0].text)
                self.assertEqual(data, reply.structuredContent)
                self.assertEqual(data.pop("outcome")["status"], "ok")
                self.assertEqual(data, old)
            finally:
                local_request.reset(token)

    async def test_script_rejection_preserves_legacy_error(self):
        app = self.server(code_mode_only=True, read_only=True)
        code = 'create_file("forbidden.txt", "read_only")'
        with self.assertRaises(ToolError):
            await app.call_tool("run_code", {"code": code})
        reply = await app.call_tool("run_code", {"code": code, "outcome_version": 1})
        self.assertTrue(reply.isError)
        outcome = reply.structuredContent["outcome"]
        self.assertEqual((outcome["status"], outcome["effect"]), ("failed", "none"))
        self.assertFalse((self.root / "forbidden.txt").exists())
