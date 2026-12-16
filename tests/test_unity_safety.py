"""T01: reproduce U01-U04 with scripted RPCs, not a running editor."""
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mcp.types import TextContent

from code_mode import SandboxError, run_code
from project_jobs import ProjectJobs
from unity_bridge import UnityBridge, UnityBridgeError
from workspace import Workspace

if __package__:
    from .test_mcp_contract import OfflineFixture
    from .test_project_workflow import Editor
else:
    from test_mcp_contract import OfflineFixture
    from test_project_workflow import Editor


def tool_reply(ok=True, *, is_error=False):
    text = "ok" if ok else "Compilation in progress" if is_error else "Domain reload in progress"
    return SimpleNamespace(
        isError=is_error, content=[TextContent(type="text", text=text)],
        structuredContent=None if is_error else {"success": ok, "message": text},
    )


class RetrySafety(OfflineFixture):
    @staticmethod
    def scripted_bridge(*steps):
        rpc = AsyncMock(side_effect=steps)
        bridge = UnityBridge("http://127.0.0.1:9999/mcp", session_retry_delays=(0.0,))
        bridge._ensure_connected_locked = AsyncMock(return_value=SimpleNamespace(call_tool=rpc))
        return bridge, rpc

    async def test_not_ready_never_replays_mutation_or_mixed_batch(self):
        for name, args in (
            ("manage_gameobject", {"action": "create"}),
            ("batch_execute", {"commands": [
                {"tool": "read_console", "params": {"action": "get"}},
                {"tool": "manage_gameobject", "params": {"action": "create"}},
            ]}),
        ):
            for is_error in (False, True):
                with self.subTest(name=name, is_error=is_error):
                    bridge, rpc = self.scripted_bridge(tool_reply(False, is_error=is_error), tool_reply())
                    try:
                        result = await bridge.call_tool(name, args)
                    except UnityBridgeError:
                        result = None
                    self.assertEqual(rpc.await_count, 1)
                    if result is not None:
                        self.assertIs(result["structured_content"]["success"], False)

    async def test_lost_response_is_not_replayed(self):
        bridge, rpc = self.scripted_bridge(ConnectionResetError("response lost"), tool_reply())
        with self.assertRaises(UnityBridgeError):
            await bridge.call_tool("manage_gameobject", {"action": "create"})
        self.assertEqual(rpc.await_count, 1)

    async def test_safe_read_can_recover_in_budget(self):
        for is_error in (False, True):
            with self.subTest(is_error=is_error):
                bridge, rpc = self.scripted_bridge(tool_reply(False, is_error=is_error), tool_reply())
                result = await bridge.call_tool("read_console", {"action": "get"})
                self.assertIs(result["structured_content"]["success"], True)
                self.assertEqual(rpc.await_count, 2)


class FakeClock:
    """Only patch code_mode.time, never the event loop's global time module."""
    now = 0.0
    perf_counter = staticmethod(time.perf_counter)

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.01, seconds)


class ScriptedEditor(Editor):
    def __init__(self, root, *, mode="edit", native=False):
        super().__init__()
        self.root = root
        self.mode = mode
        self.native = native
        self.calls = []
        self.resources = []
        self.on_refresh = None
        self.refresh_ok = True
        self.console_ok = True

    async def supports_tool(self, name):
        return self.native and name == "batch_execute"

    async def read_resource(self, uri, **kwargs):
        self.resources.append(uri)
        if uri == "mcpforunity://project/info":
            data = {"projectRoot": self.root.as_posix(), "instance_id": "fixture-A"}
        elif uri == "mcpforunity://editor/state":
            data = {} if self.mode == "unknown" else {
                "instance_id": "fixture-A", "editor": {
                    "play_mode": {"is_playing": self.mode == "play", "is_changing": False},
                    "active_scene": {"name": "Fixture", "path": "Assets/Fixture.unity"},
                },
            }
        else:
            raise AssertionError(uri)
        return {"uri": uri, "contents": [{"text": json.dumps({"success": True, "data": data})}]}

    async def call_tool(self, name, arguments=None, **kwargs):
        args = arguments or {}
        action = args.get("action")
        self.calls.append((name, action))
        if (name, action) == ("manage_editor", "stop"):
            text = {"edit": "Already stopped (not in play mode).", "play": "Exited play mode.",
                    "unknown": "Request accepted."}[self.mode]
            value = {"success": True, "message": text}
        elif name == "execute_code":
            value = {"success": True, "data": {"result": 1}}
        elif name == "batch_execute":
            rows = [{"tool": c["tool"], "callSucceeded": True,
                     "result": self.item(c["tool"])} for c in args["commands"]]
            value = {"success": True, "data": {"results": rows}}
        elif name in {"manage_gameobject", "manage_scene"}:
            value = self.item(name)
        elif name == "read_console":
            if action == "clear" or self.console_ok:
                value = {"success": True, "data": []}
            else:
                value = {"success": False, "message": "Console unavailable"}
        elif name == "refresh_unity":
            if self.on_refresh:
                self.on_refresh()
            value = {"success": self.refresh_ok, "data": {"ready": True}}
        else:
            raise AssertionError((name, action))
        return {"tool": name, "structured_content": value, "content": []}

    @staticmethod
    def item(name):
        if name == "manage_gameobject":
            return {"success": False, "message": "Operation failed"}
        return {"success": True, "data": {"name": "Fixture"}}


class ModeSafety(OfflineFixture):
    async def test_unconfirmed_edit_mode_blocks_body_and_does_not_repeat_stop(self):
        for mode in ("play", "unknown"):
            with self.subTest(mode=mode), patch("code_mode.time", FakeClock()):
                editor = ScriptedEditor(self.root, mode=mode)
                try:
                    response = await run_code(self.ws, 'unity.execute_code("return 1;", ensure_edit_mode=True)',
                                              bridge=editor, error_type=UnityBridgeError)
                except (SandboxError, UnityBridgeError):
                    response = None
                self.assertNotIn(("execute_code", "execute"), editor.calls)
                self.assertLessEqual(editor.calls.count(("manage_editor", "stop")), 1)
                self.assertTrue(editor.resources or editor.calls)
                if response is not None:
                    self.assertIs(response["result"]["success"], False)

    async def test_edit_confirmed_and_unrestricted_play_read(self):
        for mode, required in (("edit", True), ("play", False)):
            with self.subTest(mode=mode), patch("code_mode.time", FakeClock()):
                editor = ScriptedEditor(self.root, mode=mode)
                await run_code(self.ws, f'unity.execute_code("return 1;", ensure_edit_mode={required})',
                               bridge=editor, error_type=UnityBridgeError)
                self.assertEqual(editor.calls.count(("execute_code", "execute")), 1)
                if not required:
                    self.assertNotIn(("manage_editor", "stop"), editor.calls)


class BatchSafety(OfflineFixture):
    async def test_failed_operation_does_not_become_successful_transport(self):
        calls = [("manage_gameobject", {"action": "create"}), ("manage_scene", {"action": "get_active"})]
        for native in (True, False):
            with self.subTest(native=native):
                editor = ScriptedEditor(self.root, native=native)
                reply = await run_code(self.ws, f"unity.batch({calls!r}, stop_on_error=False)",
                                       bridge=editor, error_type=UnityBridgeError)
                self.assertEqual(editor.calls, [("batch_execute", None)] if native else
                                 [("manage_gameobject", "create"), ("manage_scene", "get_active")])
                self.assertEqual([(item["index"], item["ok"]) for item in reply["result"]],
                                 [(0, False), (1, True)])

    async def test_stop_on_error_skips_undispatched_tail(self):
        # The native chunk may already have run. Never send item 26 or retry.
        calls = [("manage_gameobject", {"action": "create"})] + [("manage_scene", {"action": "get_active"})] * 25
        for native in (True, False):
            with self.subTest(native=native):
                editor = ScriptedEditor(self.root, native=native)
                try:
                    reply = await run_code(self.ws, f"unity.batch({calls!r}, stop_on_error=True)",
                                           bridge=editor, error_type=UnityBridgeError)
                except UnityBridgeError:
                    reply = None
                self.assertEqual(editor.calls, [("batch_execute", None) if native else ("manage_gameobject", "create")])
                if reply is not None:
                    self.assertIs(reply["result"][0]["ok"], False)


class CompilationSafety(OfflineFixture):
    async def test_console_denied_is_not_verified_or_a_completed_job(self):
        editor = ScriptedEditor(self.root)
        editor.console_ok = False

        async def run(code):
            return await run_code(self.ws, code, bridge=editor, error_type=UnityBridgeError)

        result = await ProjectJobs._execute(run, ProjectJobs.command("compile", None, self.root))
        self.assertEqual(editor.calls.count(("refresh_unity", None)), 1)
        self.assertEqual(editor.calls.count(("read_console", "get")), 1)
        self.assertNotIn(("read_console", "clear"), editor.calls)
        self.assertEqual(result["status"], "failed", result)
        self.assertIs(result["result"]["success"], False)

    async def test_concurrent_and_foreign_dirty_marks_survive_failed_refresh(self):
        other_root = self.root.parent / "Other"
        other_root.mkdir()
        other = Workspace(other_root)
        self.ws.create_file("Assets/A.cs", "class A {}")
        other.create_file("B.cs", "class B {}")
        editor = ScriptedEditor(self.root)
        editor.refresh_ok = False

        def concurrent_edit():
            (self.root / "Assets" / "A.cs").write_text("class A { int v2; }", encoding="utf-8")
            self.ws._mark_dirty_cs("Assets/A.cs")

        editor.on_refresh = concurrent_edit
        result = await run_code(self.ws, "unity.refresh_and_check(clear_first=False)",
                                projects=(self.ws, other), bridge=editor, error_type=UnityBridgeError)
        self.assertIs(result["result"]["success"], False)
        self.assertEqual(editor.calls.count(("refresh_unity", None)), 1)
        self.assertNotIn(("read_console", "clear"), editor.calls)
        self.assertIn("v2", (self.root / "Assets" / "A.cs").read_text(encoding="utf-8"))
        self.assertEqual((self.ws.dirty_cs_files(), other.dirty_cs_files()), (["Assets/A.cs"], ["B.cs"]))

    async def test_selected_project_preflight_ignores_foreign_error(self):
        other_root = self.root.parent / "Other"
        other_root.mkdir()
        other = Workspace(other_root)
        other.create_file("B.cs", "class B {")
        editor = ScriptedEditor(self.root)
        await run_code(self.ws, "unity.refresh_and_check(clear_first=False)",
                       projects=(self.ws, other), bridge=editor, error_type=UnityBridgeError)
        self.assertEqual(editor.calls.count(("refresh_unity", None)), 1)
        self.assertNotIn(("read_console", "clear"), editor.calls)
        self.assertEqual(other.dirty_cs_files(), ["B.cs"])

    async def test_local_preflight_failure_never_clears_or_refreshes(self):
        self.ws.create_file("Assets/A.cs", "class A {")
        editor = ScriptedEditor(self.root)
        result = await run_code(self.ws, "unity.refresh_and_check(clear_first=True)",
                                bridge=editor, error_type=UnityBridgeError)
        self.assertIs(result["result"]["success"], False)
        self.assertIs(result["result"]["aborted_before_reload"], True)
        self.assertEqual(editor.calls, [])
        self.assertEqual(self.ws.dirty_cs_files(), ["Assets/A.cs"])
