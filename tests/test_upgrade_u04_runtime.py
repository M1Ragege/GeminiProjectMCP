"""U04: isolated Code Mode + scripted Unity replies; no server or editor process."""
import os
import unittest
from unittest.mock import patch

from mcp.server.fastmcp.exceptions import ToolError

import outcomes
from code_mode import SandboxError, run_code
from diagnostics import ProjectRegistry
from project_jobs import ProjectJobs
from unity_bridge import UnityBridgeError
from unity_compile import assess_compile, compiler_event, parse_console
from unity_editor import EditorIdentity
from workspace import WorkspaceError

if __package__:
    from .test_mcp_contract import OfflineFixture
    from .test_unity_safety import ScriptedEditor
else:
    from test_mcp_contract import OfflineFixture
    from test_unity_safety import ScriptedEditor


CLEAR = ("read_console", "clear")
REFRESH = ("refresh_unity", None)
GET = ("read_console", "get")
CHECK = "unity.refresh_and_check(clear_first=False)"


class CompileEditor(ScriptedEditor):
    """Synthetic explicit event contract, not a claim about the installed bridge."""
    def __init__(self, root):
        super().__init__(root)
        self.event = {"version": 1, "id": "build-7", "state": "passed",
                      "instance_id": "fixture-A", "refresh_id": "refresh-2"}
        self.refresh = {"success": True, "data": {"ready": True, "refresh_id": "refresh-2", "compilation": self.event}}
        self.console = {"success": True, "data": [], "complete": True, "compilation_id": "build-7"}
        self.clear = {"success": True}
        self.console_truncated = False

    async def call_tool(self, name, arguments=None, **kwargs):
        reply = await super().call_tool(name, arguments, **kwargs)
        operation = self.calls[-1]
        value = {CLEAR: self.clear, REFRESH: self.refresh, GET: self.console}[operation]
        if isinstance(value, Exception):
            raise value
        reply["structured_content"] = value
        if operation == GET and self.console_truncated:
            reply["structured_truncated"] = True
        return reply


class CompilerEvidence(unittest.TestCase):
    def setUp(self):
        self.editor = CompileEditor(None)
        self.identity = EditorIdentity("fixture", "fixture-A")

    def evaluate(self, *, cleared=False, errors=0):
        refresh = self.editor.refresh
        return assess_compile(refresh, parse_console(self.editor.console, limit=10),
                              compiler_event(refresh, self.identity), requested=True, cleared=cleared,
                              includes_errors=True, error_count=errors)

    def test_explicit_matched_event_or_cleared_boundary_not_just_ready(self):
        data, issue = self.evaluate()
        self.assertIsNone(issue)
        self.assertEqual(data["compile_state"], "passed")
        self.editor.console.pop("compilation_id")
        self.assertEqual(self.evaluate()[0]["compile_state"], "unknown")
        self.assertEqual(self.evaluate(cleared=True)[0]["compile_state"], "passed")
        self.editor.refresh["data"].pop("compilation")
        self.assertEqual(self.evaluate(cleared=True)[1], "UNITY_COMPILE_UNVERIFIED")

    def test_rejects_stale_conflicting_or_malformed_identity(self):
        for changes in ({"refresh_id": "other"}, {"instance_id": "other"}, {"projectRoot": "other"},
                        {"id": ""}, {"version": 2}, {"version": True}, {"state": "accepted"}, {"stale": True}):
            with self.subTest(changes=changes):
                self.editor = CompileEditor(None)
                self.editor.event.update(changes)
                self.assertIsNone(compiler_event(self.editor.refresh, self.identity))
        self.editor = CompileEditor(None)
        self.editor.console["compilation_id"] = "older"
        self.assertEqual(self.evaluate(cleared=True)[0]["compile_state"], "unknown")

    def test_nested_incomplete_stale_and_conflicting_provenance_cannot_verify(self):
        samples = (("console", {"result": {"truncated": True}}),
                   ("console", {"result": {"complete": False}}),
                   ("console", {"is_stale": True}), ("data", {"isStale": True}),
                   ("event", {"staleness": {"isStale": True}}),
                   ("refresh", {"instanceId": "wrong"}), ("console", {"instanceId": "wrong"}),
                   ("console", {"projectRoot": "other"}), ("console", {"refresh_id": "prior"}),
                   ("refresh", {"refresh_id": "prior"}), ("event", {"compilationId": "other"}),
                   ("event", {"refreshId": "prior"}), ("data", {"complete": False}),
                   ("console", {"data": [{"type": "Warning", "message": "warn", "instanceId": "other"}]}),
                   ("console", {"data": [{"message": "warn", "compilation_id": "other"}]}))
        for source, changes in samples:
            with self.subTest(source=source, changes=changes):
                self.editor = CompileEditor(None)
                node = self.editor.refresh["data"] if source == "data" else getattr(self.editor, source)
                node.update(changes)
                self.assertEqual(self.evaluate(cleared=True)[0]["compile_state"], "unknown")
        self.editor = CompileEditor(None)
        self.editor.console["data"] = [{"type": "Warning", "message": '{"instanceId": "user text"}'}]
        self.assertEqual(self.evaluate()[0]["compile_state"], "passed")

    def test_refused_truncated_and_uncertain_count_are_not_valid_empty_diagnostics(self):
        self.assertTrue(parse_console([], limit=1).complete)
        for value in (None, {}, {"success": False, "data": []}, {"data": [None]},
                      {"data": [], "truncated": True}, {"data": [], "total": 1},
                      {"data": [], "version": 9}, {"entries": ["at limit"]}):
            with self.subTest(value=value):
                self.assertFalse(parse_console(value, limit=1).complete)

    def test_failure_requires_correlated_diagnostics(self):
        self.editor.event["state"] = "failed"
        self.assertEqual(self.evaluate()[0]["compile_state"], "unknown")
        self.editor.console["data"] = ["error CS0103"]
        self.assertEqual(self.evaluate(errors=1)[1], "UNITY_COMPILE_FAILED")
        self.editor.console["complete"] = False
        self.assertEqual(self.evaluate(errors=1)[0]["compile_state"], "unknown")


class CompileRuntime(OfflineFixture):
    path = "Assets/Item.cs"

    def setUp(self):
        super().setUp()
        self.ws.create_file(self.path, "class Item {}")

    async def legacy(self, editor, code=CHECK, **options):
        return await run_code(self.ws, code, bridge=editor, error_type=UnityBridgeError, **options)

    async def current(self, editor, code=CHECK, **options):
        async def script():
            try:
                return await self.legacy(editor, code, **options)
            except (SandboxError, WorkspaceError, UnityBridgeError, OSError) as exc:
                raise ToolError(str(exc)) from exc

        return await outcomes.invoke(script, (), {}, version=1, limit=64000)

    def assert_unverified(self, reply, *, issue=None):
        self.assertTrue(reply.isError)
        result = reply.structuredContent["result"]
        verdict = reply.structuredContent["outcome"]
        self.assertIs(result["success"], False)
        self.assertIs(result["compiled"], True)  # Legacy intent, not evidence.
        self.assertIs(result["compile_requested"], True)
        self.assertIs(result["compile_verified"], False)
        self.assertEqual(result["compile_state"], "unknown")
        self.assertEqual((verdict["status"], verdict["verification"]), ("partial", "incomplete"))
        if issue:
            self.assertIn(issue, [entry["code"] for entry in verdict["issues"]])
        self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    async def test_confirmed_event_empty_console_and_default_clear(self):
        editor = CompileEditor(self.root)
        editor.console = {"success": True, "data": []}
        reply = await self.current(editor, "unity.refresh_and_check()")
        self.assertEqual(editor.calls, [CLEAR, REFRESH, GET])
        self.assertFalse(reply.isError, reply.structuredContent)
        result, verdict = (reply.structuredContent[k] for k in ("result", "outcome"))
        for key in ("success", "compiled", "compile_requested", "compile_verified", "ready",
                    "diagnostics_ok", "diagnostics_complete"):
            self.assertIs(result[key], True, key)
        self.assertEqual((result["compile_state"], result["diagnostic_origin"]), ("passed", "fresh"))
        self.assertEqual((verdict["status"], verdict["verification"]), ("ok", "passed"))
        self.assertEqual(result["error_count"], 0)
        self.assertEqual(result["syntax_check"]["checked_files"], [self.path])
        self.assertEqual(self.ws.dirty_cs_files(), [])

    async def test_fresh_compiler_failure_does_not_acknowledge(self):
        editor = CompileEditor(self.root)
        editor.event["state"] = "failed"
        editor.console["data"] = [{"type": "Error", "message": "Item.cs(1,2): error CS0246: Bad type"}]
        reply = await self.current(editor)
        self.assertTrue(reply.isError)
        result, verdict = (reply.structuredContent[k] for k in ("result", "outcome"))
        self.assertEqual((result["compile_state"], result["error_count"]), ("failed", 1))
        self.assertEqual((verdict["status"], verdict["verification"]), ("failed", "failed"))
        self.assertIn("UNITY_COMPILE_FAILED", [entry["code"] for entry in verdict["issues"]])
        self.assertEqual(editor.calls, [REFRESH, GET])
        self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    async def test_ready_only_unsupported_event_and_different_instance_do_not_verify(self):
        for change in (None, {"version": 2}, {"version": True}, {"instance_id": "fixture-B"},
                       {"id": ""}, {"refresh_id": "prior-refresh"}):
            with self.subTest(change=change):
                editor = CompileEditor(self.root)
                if change is None:
                    editor.refresh["data"] = {"ready": True, "compiled": True}
                else:
                    editor.event.update(change)
                self.assert_unverified(await self.current(editor))
                self.assertEqual(editor.calls, [REFRESH, GET])
        editor = CompileEditor(self.root)
        editor.refresh["data"]["ready"] = False
        self.assert_unverified(await self.current(editor))

    async def test_same_event_cannot_verify_a_second_refresh_in_one_script(self):
        for direct in ("unity.refresh(compile=False)", "unity.refresh(scope='assets')", "unity.refresh()"):
            with self.subTest(direct=direct):
                editor = CompileEditor(self.root)
                reply = await self.current(editor, direct + "\nresult = " + CHECK)
                self.assertEqual(editor.calls, [REFRESH, REFRESH, GET])
                self.assert_unverified(reply)
        editor = CompileEditor(self.root)
        reply = await self.current(editor, CHECK + "\nresult = " + CHECK)
        self.assertEqual(editor.calls, [REFRESH, GET, REFRESH, GET])
        self.assertTrue(reply.isError)
        self.assertEqual(reply.structuredContent["result"]["compile_state"], "unknown")

    async def test_console_refusal_is_not_zero_errors_or_a_successful_script(self):
        editor = CompileEditor(self.root)
        editor.console = {"success": False, "message": "unavailable"}
        reply = await self.current(editor)
        self.assert_unverified(reply, issue="UNITY_CONSOLE_UNAVAILABLE")
        result = reply.structuredContent["result"]
        self.assertIs(result["diagnostics_ok"], False)
        self.assertNotEqual(result["error_count"], 0)
        editor = CompileEditor(self.root)
        editor.console = UnityBridgeError("no response")
        reply = await self.current(editor, CHECK + "\nresult = True")
        self.assertTrue(reply.isError)
        self.assertIs(reply.structuredContent["result"], True)
        self.assertEqual(reply.structuredContent["outcome"]["verification"], "incomplete")
        self.assertEqual(editor.calls, [REFRESH, GET])

    async def test_malformed_truncated_or_filtered_console_is_incomplete(self):
        for override in ({"data": {}}, {"data": [None]}, {"truncated": True}, {"complete": False},
                         {"total": 8}, {"success": "false"}, {"result": {"success": False}}):
            with self.subTest(override=override):
                editor = CompileEditor(self.root)
                editor.console.update(override)
                self.assert_unverified(await self.current(editor))
        editor = CompileEditor(self.root)
        editor.console_truncated = True
        self.assert_unverified(await self.current(editor))
        editor = CompileEditor(self.root)
        self.assert_unverified(await self.current(editor, "unity.refresh_and_check(console_types='warning')"))

    async def test_old_errors_or_unlinked_empty_sample_are_not_current_evidence(self):
        for entries in ([], ["Item.cs: error CS0103 old"]):
            editor = CompileEditor(self.root)
            editor.console = {"success": True, "data": entries}
            reply = await self.current(editor)
            self.assert_unverified(reply)
            self.assertNotEqual(reply.structuredContent["result"]["diagnostic_origin"], "fresh")
            self.assertEqual(editor.calls, [REFRESH, GET])

    async def test_direct_refresh_and_assets_do_not_consume_dirty_marks(self):
        editor = CompileEditor(self.root)
        editor.refresh = {"success": True, "data": {"ready": True}}
        await self.legacy(editor, "unity.refresh()")
        self.assertEqual(self.ws.dirty_cs_files(), [self.path])
        reply = await self.current(editor, "unity.refresh_and_check(scope='assets', clear_first=False)")
        result = reply.structuredContent["result"]
        self.assertFalse(reply.isError)
        self.assertEqual(result["compile_state"], "not_requested")
        self.assertIs(result["compiled"], False)
        self.assertEqual(editor.calls, [REFRESH, REFRESH, GET])
        self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    async def test_no_clear_before_argument_permission_or_project_checks(self):
        for argument in ("mode='invalid'", "error_count=True", "error_count=0",
                         "timeout=0", "compile=1", "wait_for_ready=1"):
            with self.subTest(argument=argument):
                editor = CompileEditor(self.root)
                with self.assertRaises(SandboxError):
                    await self.legacy(editor, f"unity.refresh_and_check({argument})")
                self.assertEqual(editor.calls, [])
        for options in ({"dry_run": True}, {"read_only": True},
                        {"registry": ProjectRegistry(self.ws, default_read_only=True)}):
            editor = CompileEditor(self.root)
            with self.assertRaises(SandboxError):
                await self.legacy(editor, "unity.refresh_and_check()", **options)
            self.assertEqual(editor.calls, [])
        for mode in ("foreign", "unknown", "play"):
            editor = CompileEditor(self.root)
            if mode == "foreign":
                editor.root = self.root.parent / "Other"
            else:
                editor.mode = mode
            reply = await self.current(editor, "unity.refresh_and_check()")
            self.assertTrue(reply.isError)
            self.assertEqual(editor.calls, [])
        self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    async def test_read_error_and_pre_dispatch_edit_never_clear(self):
        editor = CompileEditor(self.root)
        with patch.object(self.ws, "_read", side_effect=PermissionError("unavailable")):
            reply = await self.current(editor, "unity.refresh_and_check()")
        self.assertTrue(reply.isError)
        self.assertEqual(editor.calls, [])
        self.assertIn("CS_PREFLIGHT_INCOMPLETE", [i["code"] for i in reply.structuredContent["outcome"]["issues"]])

        async def before(subsystem, name, args):
            if name == "read_console" and args["action"] == "clear":
                (self.root / self.path).write_bytes(b"class Copy {}")

        reply = await self.current(editor, "unity.refresh_and_check()", before_call=before)
        self.assertTrue(reply.isError)
        self.assertEqual(editor.calls, [])
        self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    async def test_truncated_project_or_state_prefix_does_not_authorize_clear(self):
        for resource in ("project/info", "editor/state"):
            with self.subTest(resource=resource):
                editor = CompileEditor(self.root)
                read = editor.read_resource

                async def truncated(uri, **kwargs):
                    reply = await read(uri, **kwargs)
                    if uri.endswith(resource):
                        reply["contents"][0].update(truncated=True, original_length=1_000_000)
                    return reply

                editor.read_resource = truncated
                reply = await self.current(editor, "unity.refresh_and_check()")
                self.assertTrue(reply.isError)
                self.assertEqual(editor.calls, [])
                self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    async def test_clear_must_acknowledge_this_editor_before_refresh_without_retry(self):
        for change in ({"stale": True}, {"instance_id": "wrong"}, {"projectRoot": "other"},
                       {"data": {"ok": False}}, {"data": {"isError": True}},
                       {"result": {"complete": False}}, {"result": {"is_stale": True}},
                       {"data": {"instanceId": "wrong"}}, {"data": {"cleared": False}},
                       {"data": {"result": {"success": False}}}):
            with self.subTest(change=change):
                editor = CompileEditor(self.root)
                editor.console.pop("compilation_id")
                editor.clear.update(change)
                reply = await self.current(editor, "unity.refresh_and_check()")
                self.assertEqual(editor.calls, [CLEAR])
                self.assertTrue(reply.isError)
                self.assertEqual(reply.structuredContent["outcome"]["status"], "unknown")
                self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    async def test_console_conflicting_levels_and_partial_build_link_cannot_verify(self):
        for entries in ([{"type": "Warning", "level": "Error", "message": "error CS0123"}],
                        [{"type": "Warning", "message": "one", "compilation_id": "build-7"},
                         {"type": "Warning", "message": "two"}]):
            editor = CompileEditor(self.root)
            if len(entries) > 1:
                editor.console.pop("compilation_id")
            editor.console["data"] = entries
            reply = await self.current(editor, "unity.refresh_and_check(clear_first=False, console_types='all')")
            self.assert_unverified(reply)
            self.assertEqual(editor.calls, [REFRESH, GET])

        editor = CompileEditor(self.root)
        editor.console["data"] = [{"type": "Warning", "level": "warning", "message": "one"},
                                  {"type": "Warning", "message": "two", "compilationId": "build-7"}]
        reply = await self.current(editor, "unity.refresh_and_check(clear_first=False, console_types='all')")
        self.assertFalse(reply.isError)
        self.assertEqual(reply.structuredContent["result"]["warning_count"], 2)

    async def test_uncertain_clear_or_refresh_stops_chain_no_retry(self):
        for step in ("clear", "refresh"):
            editor = CompileEditor(self.root)
            setattr(editor, step, UnityBridgeError("no response", code="UNITY_OUTCOME_UNKNOWN", dispatched=True))
            reply = await self.current(editor, "unity.refresh_and_check()")
            self.assertTrue(reply.isError)
            self.assertEqual(reply.structuredContent["outcome"]["status"], "unknown")
            self.assertEqual(editor.calls, [CLEAR] if step == "clear" else [CLEAR, REFRESH])
            self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    async def test_project_switch_or_untracked_edit_during_rpc_cannot_acknowledge(self):
        for action in ("switch", "edit"):
            editor = CompileEditor(self.root)

            def change():
                if action == "switch":
                    editor.root = self.root.parent / "Different"
                else:
                    (self.root / self.path).write_bytes(b"class Copy {}")

            editor.on_refresh = change
            reply = await self.current(editor)
            self.assertTrue(reply.isError)
            self.assertEqual(editor.calls.count(REFRESH), 1)
            self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    async def test_legacy_job_uses_project_identity_and_is_not_extended(self):
        root = type(self.root)(str(self.root).swapcase()) if os.name == "nt" else self.root
        editor = CompileEditor(root)
        job = await ProjectJobs._execute(lambda code: self.legacy(editor, code),
                                         ProjectJobs.command("compile", None, self.root))
        self.assertEqual(editor.calls, [REFRESH, GET])
        self.assertEqual(job["status"], "completed")
        self.assertIs(job["result"]["compiled"], True)
        self.assertNotIn("compile_verified", job["result"])
        self.assertEqual(self.ws.dirty_cs_files(), [])
