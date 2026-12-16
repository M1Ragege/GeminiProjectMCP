"""Offline U02 checks. Identity, evidence, and project scope are independent gates."""
from pathlib import Path
from types import SimpleNamespace
import unittest

from project_scopes import ProjectScope, scope_root_key
from unity_editor import matches_editor_context, parse_editor_state, parse_project_identity


def snapshot(playing=False, changing=False, *, instance="fixture-A", scene="Fixture"):
    return {"success": True, "data": {
        "instance_id": instance, "editor": {
            "play_mode": {"is_playing": playing, "is_changing": changing},
            "active_scene": {"name": scene, "path": f"Assets/{scene}.unity"},
        },
    }}


class EditorEvidence(unittest.TestCase):
    def setUp(self):
        self.scope = ProjectScope()
        self.ws = SimpleNamespace(root=Path.cwd() / "SyntheticProject", active_scope=lambda: self.scope)
        self.info = {"projectRoot": self.ws.root.as_posix(), "instance_id": "fixture-A"}
        self.identity = parse_project_identity({"success": True, "data": self.info}, self.ws)
        self.assertIsNotNone(self.identity)

    def test_modern_and_legacy_explicit_modes(self):
        for raw in (snapshot(), {"scene": "Fixture", "isPlaying": False},
                    {"data": {"scene": "Fixture", "is_playing": False, "is_changing": False}}):
            with self.subTest(raw=raw):
                state = parse_editor_state(raw, now=1)
                self.assertTrue(state.stable_edit)
                self.assertEqual(state.scene, "Fixture")
                self.assertTrue(matches_editor_context(self.ws, self.identity, state))
        self.assertEqual(parse_editor_state(snapshot(True), now=1).mode, "play")
        self.assertFalse(parse_editor_state(snapshot(False, True), now=1).stable_edit)

    def test_missing_ambiguous_malformed_or_stale_is_not_edit(self):
        no_transition_flag = snapshot()
        del no_transition_flag["data"]["editor"]["play_mode"]["is_changing"]
        for raw in (None, {}, [], {"success": False, "isPlaying": False},
                    {"data": None, "isPlaying": False}, {"isPlaying": "false"},
                    {"isPlaying": 0}, {"isPlaying": False, "is_playing": True},
                    dict(snapshot(), isPlaying=True), snapshot(None), snapshot(False, 0),
                    no_transition_flag, dict(snapshot(), is_stale=True), dict(snapshot(), error="failed"),
                    dict(snapshot(), staleness={"is_stale": True}), dict(snapshot(), connected=False)):
            with self.subTest(raw=raw):
                state = parse_editor_state(raw, now=1)
                self.assertEqual(state.mode, "unknown")
                self.assertFalse(state.stable_edit)
                self.assertFalse(matches_editor_context(self.ws, self.identity, state))

    def test_explicitly_failed_or_stale_scene_is_not_evidence(self):
        for flags in ({"error": "unavailable"}, {"success": False}, {"is_stale": True},
                      {"staleness": {"isStale": True}}, {"staleness": {"stale": True}}):
            with self.subTest(flags=flags):
                raw = snapshot()
                raw["data"]["editor"]["active_scene"].update(flags)
                self.assertEqual(parse_editor_state(raw, now=1).mode, "unknown")

    def test_identity_uses_only_selected_absolute_root(self):
        self.assertEqual(self.identity.root, scope_root_key(self.ws.root))
        self.assertEqual(self.identity.instance, "fixture-A")
        self.assertEqual(parse_project_identity(dict(self.info, projectRoot=str(self.ws.root)), self.ws),
                         self.identity)
        for raw in ({}, {"projectRoot": self.ws.root.name},
                    {"projectRoot": (self.ws.root.parent / "other" / self.ws.root.name).as_posix()},
                    {"projectRoot": self.info["projectRoot"] + "/child/.."},
                    dict(self.info, success=False), dict(self.info, instanceId="fixture-B"),
                    {"success": True, "data": self.info, "projectRoot": "other"}):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_project_identity(raw, self.ws))

    def test_context_rejects_switched_editor_scene_or_scope(self):
        first = parse_editor_state(snapshot(), now=0)
        for raw in (snapshot(instance="fixture-B"), snapshot(scene="Other"),
                    dict(snapshot(), projectRoot=str(self.ws.root.parent))):
            with self.subTest(raw=raw):
                state = parse_editor_state(raw, now=1)
                self.assertFalse(matches_editor_context(self.ws, self.identity, state, previous=first))
        self.scope = ProjectScope(unity_scenes=("Assets/Fixture.unity",))
        self.assertTrue(matches_editor_context(self.ws, self.identity, first))
        legacy = parse_editor_state({"scene": "Fixture", "isPlaying": False}, now=1)
        self.assertFalse(matches_editor_context(self.ws, self.identity, legacy))
        self.scope = ProjectScope(unity_scenes=("Assets/Other.unity",))
        self.assertFalse(matches_editor_context(self.ws, self.identity, first))
        self.scope = ProjectScope(excluded_dirs=("Assets",))
        self.assertFalse(matches_editor_context(self.ws, self.identity, first))

    def test_scene_paths_must_be_project_relative_and_unambiguous(self):
        for path in ("Assets/../Fixture.unity", "/Assets/Fixture.unity", "C:/Other/Fixture.unity",
                     "Assets/Other.unity", "Assets/Fixture.txt", "Assets/Hidden./Fixture.unity"):
            raw = snapshot()
            raw["data"]["editor"]["active_scene"]["path"] = path
            with self.subTest(path=path):
                self.assertEqual(parse_editor_state(raw, now=1).mode, "unknown")

    def test_freshness_never_trusts_peer_clock_or_expired_observations(self):
        state = parse_editor_state(dict(snapshot(), observed_at=999999), now=1)
        self.assertTrue(state.current(now=1, max_age=1))
        self.assertFalse(state.current(now=2, max_age=1))
        self.assertFalse(state.current(now=0, max_age=1))
        self.assertFalse(state.current(now=1, max_age=0))


# The following cases use the same inert resources and fake clock as T01.
import asyncio
import json
import time
from unittest.mock import AsyncMock, patch

from code_mode import SandboxError, run_code, run_unity_code
from diagnostics import ProjectRegistry
import outcomes
from unity_bridge import UnityBridge, UnityBridgeError

if __package__:
    from .test_mcp_contract import OfflineFixture, payload
    from .test_unity_safety import FakeClock, ScriptedEditor
else:
    from test_mcp_contract import OfflineFixture, payload
    from test_unity_safety import FakeClock, ScriptedEditor


class ModeEditor(ScriptedEditor):
    def __init__(self, root, *, mode="edit", stop="hold"):
        super().__init__(root, mode=mode)
        self.stop = stop
        self.scene = "Fixture"
        self.instance = "fixture-A"
        self.unavailable = False

    async def read_resource(self, uri, **kwargs):
        data = await super().read_resource(uri, **kwargs)
        if uri == "mcpforunity://editor/state" and self.mode != "unknown":
            data["contents"][0]["text"] = (
                "{" if self.unavailable else json.dumps(snapshot(
                    self.mode == "play", self.mode == "changing", scene=self.scene, instance=self.instance,
                ))
            )
        return data

    async def call_tool(self, name, arguments=None, **kwargs):
        data = await super().call_tool(name, arguments, **kwargs)
        if name == "manage_editor" and arguments.get("action") == "stop":
            if self.stop == "switch":
                self.mode = "edit"
            elif self.stop == "lost":
                raise UnityBridgeError("No reply", code="UNITY_OUTCOME_UNKNOWN", dispatched=True)
        return data


BODY = 'unity.execute_code("return 1;", ensure_edit_mode=True)'
SAVE = "unity.execute_code('UnityEditor.SceneManagement.EditorSceneManager.SaveScene(UnityEngine.SceneManagement.SceneManager.GetActiveScene());')"
STOP = ("manage_editor", "stop")
EXECUTE = ("execute_code", "execute")


class ProtectedBody(OfflineFixture):
    async def execute(self, editor, script=BODY, **kwargs):
        with patch("code_mode.time", FakeClock()):
            reply = await run_code(self.ws, script, bridge=editor, error_type=UnityBridgeError, **kwargs)
        return reply["result"]

    async def test_stop_once_then_confirm_state_not_stop_text(self):
        editor = ModeEditor(self.root, mode="play", stop="switch")
        result = await self.execute(editor)
        self.assertTrue(result["success"])
        self.assertEqual(editor.calls, [STOP, EXECUTE])
        self.assertGreaterEqual(editor.resources.count("mcpforunity://editor/state"), 2)

    async def test_explicit_and_detected_edit_only_operations_require_proof(self):
        for script in (BODY, SAVE):
            for mode in ("unknown", "play", "changing"):
                with self.subTest(script=script, mode=mode):
                    editor = ModeEditor(self.root, mode=mode)
                    result = await self.execute(editor, script)
                    self.assertFalse(result["success"])
                    self.assertFalse(result["body_dispatched"])
                    self.assertNotIn(EXECUTE, editor.calls)
                    self.assertEqual(editor.calls.count(STOP), int(mode == "play"))
                    self.assertEqual(result["stop_requested"], mode == "play")
                    self.assertIn(result["code"], {"UNITY_EDITOR_STATE_UNKNOWN", "UNITY_EDIT_MODE_TIMEOUT"})

    async def test_zero_wait_and_malformed_json_do_not_change_play(self):
        editor = ModeEditor(self.root, mode="play")
        result = await self.execute(editor, "unity.ensure_edit_mode(wait_seconds=0)")
        self.assertFalse(result["in_edit_mode"])
        self.assertEqual(result["code"], "UNITY_EDIT_MODE_TIMEOUT")
        editor.unavailable = True
        result = await self.execute(editor)
        self.assertEqual(result["code"], "UNITY_EDITOR_STATE_UNKNOWN")
        self.assertEqual(editor.calls, [])

    async def test_permissions_and_invalid_body_fail_locally(self):
        for script, options in (
            (BODY, {"read_only": True}), (BODY, {"dry_run": True}),
            ('unity.execute_code("if (true) {", ensure_edit_mode=True)', {}),
            ('unity.execute_code("return 1;", ensure_edit_mode=True, timeout=0)', {}),
        ):
            with self.subTest(script=script, options=options):
                editor = ModeEditor(self.root, mode="play")
                with self.assertRaises(SandboxError):
                    await self.execute(editor, script, **options)
                self.assertEqual(editor.calls, [])
                self.assertEqual(editor.resources, [])

    async def test_after_capture_changes_editor_context_never_dispatches(self):
        for field, value in (("mode", "play"), ("mode", "changing"), ("instance", "fixture-B"),
                             ("scene", "Other"), ("root", self.root.parent)):
            with self.subTest(field=field):
                editor = ModeEditor(self.root)
                preflight = []

                async def before(subsystem, name, args):
                    preflight.append(name)
                    setattr(editor, field, value)

                result = await self.execute(editor, before_call=before)
                self.assertEqual(preflight, ["execute_code"])
                self.assertFalse(result["body_dispatched"])
                self.assertIn(result["code"], {"UNITY_CONTEXT_MISMATCH", "UNITY_EDITOR_STATE_UNKNOWN"})
                self.assertEqual(editor.calls, [])

    async def test_stop_preflight_rejects_editor_or_scope_changed_by_hook(self):
        for field, value in (("root", self.root.parent), ("instance", "fixture-B"),
                             ("scene", "Other"), ("scope", "Assets/Other.unity"), ("mode", "changing")):
            with self.subTest(field=field):
                self.ws.set_scope(ProjectScope())
                editor = ModeEditor(self.root, mode="play", stop="switch")
                preflight = []

                async def before(subsystem, name, args):
                    preflight.append(name)
                    if field == "scope":
                        self.ws.set_scope(ProjectScope(unity_scenes=(value,)))
                    else:
                        setattr(editor, field, value)

                result = await self.execute(editor, before_call=before)
                self.assertEqual(preflight, ["manage_editor"])
                self.assertEqual(editor.calls, [])
                self.assertFalse(result["stop_requested"])
                self.assertFalse(result["body_dispatched"])
                self.assertEqual(result["code"], "UNITY_EDITOR_STATE_UNKNOWN" if field == "mode"
                                 else "UNITY_CONTEXT_MISMATCH")

    async def test_hook_already_reached_edit_does_not_issue_stop(self):
        for script in ("unity.ensure_edit_mode()", BODY):
            with self.subTest(script=script):
                editor = ModeEditor(self.root, mode="play")

                async def before(subsystem, name, args):
                    if name == "manage_editor":
                        editor.mode = "edit"

                result = await self.execute(editor, script, before_call=before)
                if script == BODY:
                    self.assertTrue(result["success"])
                    self.assertEqual(editor.calls, [EXECUTE])
                else:
                    self.assertTrue(result["in_edit_mode"])
                    self.assertTrue(result["was_playing"])
                    self.assertFalse(result["stopped"])
                    self.assertEqual(editor.calls, [])

    async def test_project_permissions_are_separate_from_global_and_file_write_flags(self):
        for legacy in (False, True):
            async def invoke(editor, registry, script=BODY, **kwargs):
                options = dict(registry=registry, error_type=UnityBridgeError, **kwargs)
                if legacy:
                    return (await run_unity_code(self.ws, editor, script, **options))["result"]
                return (await run_code(self.ws, script, bridge=editor, **options))["result"]

            for mode in ("edit", "play"):
                with self.subTest(legacy=legacy, mode=mode):
                    readonly = ProjectRegistry(self.ws, default_read_only=True)
                    editor = ModeEditor(self.root, mode=mode, stop="switch")
                    with self.assertRaises(SandboxError):
                        await invoke(editor, readonly)
                    self.assertEqual(editor.calls, [])
                    self.assertEqual(editor.resources, [])
                    if mode == "edit":
                        read = await invoke(editor, readonly, "unity.ensure_edit_mode()")
                        self.assertTrue(read["in_edit_mode"])
                    else:
                        with self.assertRaises(SandboxError):
                            await invoke(editor, readonly, "unity.ensure_edit_mode()")
                    self.assertEqual(editor.calls, [])

                    writable = ProjectRegistry(self.ws)
                    editor = ModeEditor(self.root, mode=mode, stop="switch")
                    self.assertTrue((await invoke(editor, writable))["success"])
                    self.assertEqual(editor.calls, [STOP, EXECUTE] if mode == "play" else [EXECUTE])

                    editor = ModeEditor(self.root, mode=mode, stop="switch")
                    with patch.object(writable, "is_read_only", return_value=False) as permission:
                        async def revoke(subsystem, name, args):
                            permission.return_value = True

                        blocked = await invoke(editor, writable, before_call=revoke)
                    self.assertEqual(editor.calls, [])
                    self.assertFalse(blocked["stop_requested"])
                    self.assertFalse(blocked["body_dispatched"])
                    self.assertEqual(blocked["code"], "UNITY_CONTEXT_MISMATCH")

    async def test_camera_proxy_forwards_transport_ticket_only_for_guarded_actions(self):
        editor = ModeEditor(self.root, mode="play", stop="switch")
        editor.editor_revision = lambda: 19
        editor.call_tool = AsyncMock(wraps=editor.call_tool)
        app = self.server(unity=True, editor=editor)
        with patch("server.VisualReview.before_call", new_callable=AsyncMock):
            result = await payload(app, "unity_run_code", code=BODY)
            self.assertTrue(result["result"]["success"])
            await payload(app, "run_code", code='unity.execute_code("return 1;")')
        self.assertEqual(editor.calls, [STOP, EXECUTE, EXECUTE])
        stop, body, normal = editor.call_tool.await_args_list
        for guarded in (stop, body):
            revision, when, permitted = guarded.kwargs["_edit_ticket"]
            self.assertTrue(permitted())
            self.assertEqual(revision, 19)
            self.assertIsInstance(when, float)
        self.assertNotIn("_edit_ticket", normal.kwargs)

    async def test_standalone_explicit_wrong_state_root_not_cached(self):
        editor = ModeEditor(self.root)
        original = editor.read_resource

        async def wrong_root(uri, **kwargs):
            data = await original(uri, **kwargs)
            if uri == "mcpforunity://editor/state":
                data["contents"][0]["text"] = json.dumps(dict(snapshot(), projectRoot=str(self.root.parent)))
            return data

        editor.read_resource = wrong_root
        result = await self.execute(editor, "unity.ensure_edit_mode()\nunity.ensure_edit_mode()")
        self.assertEqual(result["code"], "UNITY_CONTEXT_MISMATCH")
        self.assertEqual(editor.resources.count("mcpforunity://editor/state"), 2)
        self.assertEqual(editor.calls, [])

    async def test_scope_and_wrong_project_rejected_before_stop(self):
        for workspace_root, scope in (
            (self.root.parent, ProjectScope()),
            (self.root, ProjectScope(unity_scenes=("Assets/Other.unity",))),
            (self.root, ProjectScope(excluded_dirs=("Assets",))),
        ):
            with self.subTest(workspace_root=workspace_root, scope=scope):
                self.ws.set_scope(scope)
                editor = ModeEditor(workspace_root, mode="play")
                result = await self.execute(editor)
                self.assertEqual(result["code"], "UNITY_CONTEXT_MISMATCH")
                self.assertFalse(result["body_dispatched"])
                self.assertEqual(editor.calls, [])

    async def test_cached_diagnostic_is_never_permission_to_run(self):
        editor = ModeEditor(self.root)
        initial = editor.read_resource

        async def changing(uri, **kwargs):
            result = await initial(uri, **kwargs)
            if uri == "mcpforunity://editor/state":
                editor.mode = "unknown"
            return result

        editor.read_resource = changing
        result = await self.execute(editor, "unity.ensure_edit_mode()\n" + BODY)
        self.assertEqual(result["code"], "UNITY_EDITOR_STATE_UNKNOWN")
        self.assertEqual(editor.calls, [])

    async def test_unknown_stop_is_not_reissued_or_treated_as_confirmed(self):
        editor = ModeEditor(self.root, mode="play", stop="lost")
        with self.assertRaises(UnityBridgeError) as failure:
            await self.execute(editor)
        self.assertEqual(failure.exception.code, "UNITY_OUTCOME_UNKNOWN")
        self.assertEqual(editor.calls, [STOP])

    async def test_unrestricted_play_read_never_stops_or_requests_mode(self):
        editor = ModeEditor(self.root, mode="play")
        result = await self.execute(editor, 'unity.execute_code("return 1; // EditorSceneManager.SaveScene")')
        self.assertTrue(result["success"])
        self.assertEqual(editor.calls, [EXECUTE])
        self.assertEqual(editor.resources, [])

    async def test_opt_in_timeout_reports_no_body_and_one_accepted_stop(self):
        editor = ModeEditor(self.root, mode="play")

        async def script():
            return {"result": await self.execute(editor)}

        reply = await outcomes.invoke(script, (), {}, version=1, limit=64000)
        self.assertTrue(reply.isError)
        self.assertEqual(editor.calls, [STOP])
        self.assertTrue(reply.structuredContent["result"]["stop_requested"])
        self.assertFalse(reply.structuredContent["result"]["body_dispatched"])
        issues = reply.structuredContent["outcome"]["issues"]
        self.assertEqual([(x["code"], x["dispatched"]) for x in issues], [("UNITY_EDIT_MODE_TIMEOUT", False)])

    async def test_revision_guard_is_checked_inside_existing_transport_lock(self):
        bridge = UnityBridge("http://127.0.0.1:9999/mcp")
        rpc = AsyncMock(side_effect=AssertionError("stale command reached SDK"))
        bridge._ensure_connected_locked = AsyncMock(return_value=SimpleNamespace(call_tool=rpc))
        async with bridge._get_lock():
            ticket = (bridge.editor_revision(), time.monotonic(), lambda: True)
            task = asyncio.create_task(bridge.call_tool("execute_code", {"action": "execute"}, _edit_ticket=ticket))
            await asyncio.sleep(0)
            bridge.invalidate_edit_mode_cache()
        with self.assertRaises(UnityBridgeError) as failure:
            await task
        self.assertEqual(failure.exception.code, "UNITY_CONTEXT_MISMATCH")
        self.assertIs(failure.exception.dispatched, False)
        rpc.assert_not_awaited()

    async def test_stop_ticket_voided_in_queue_and_on_reconnect(self):
        for disconnect in (False, True):
            with self.subTest(disconnect=disconnect):
                bridge = UnityBridge("http://127.0.0.1:9999/mcp")
                rpc = AsyncMock(side_effect=AssertionError("stale stop reached SDK"))

                async def connect():
                    if disconnect:
                        await bridge._disconnect_locked()
                    return SimpleNamespace(call_tool=rpc)

                bridge._ensure_connected_locked = connect
                async with bridge._get_lock():
                    ticket = (bridge.editor_revision(), time.monotonic(), lambda: True)
                    task = asyncio.create_task(bridge.call_tool(
                        "manage_editor", {"action": "stop"}, _edit_ticket=ticket,
                    ))
                    await asyncio.sleep(0)
                    if not disconnect:
                        bridge.invalidate_edit_mode_cache()
                with self.assertRaises(UnityBridgeError) as failure:
                    await task
                self.assertEqual(failure.exception.code, "UNITY_CONTEXT_MISMATCH")
                self.assertIs(failure.exception.dispatched, False)
                rpc.assert_not_awaited()

    async def test_queued_stop_and_body_recheck_scope_and_registry_before_sdk(self):
        for mode in ("play", "edit"):
            for revoke in ("scope", "registry", "reconnect"):
                with self.subTest(mode=mode, revoke=revoke):
                    self.ws.set_scope(ProjectScope())
                    bridge = UnityBridge("http://127.0.0.1:9999/mcp")
                    bridge._get_lock()  # Initialize the in-memory revision before snapshots.
                    editor = ModeEditor(self.root, mode=mode, stop="switch")
                    bridge.read_resource = editor.read_resource
                    registry = ProjectRegistry(self.ws)
                    rpc = AsyncMock(side_effect=AssertionError("revoked dispatch reached SDK"))
                    gate = bridge._run_with_reconnect
                    queued = []

                    async def revoke_in_queue(action, operation, **kwargs):
                        queued.append(action)
                        if revoke == "scope":
                            self.ws.set_scope(ProjectScope(unity_scenes=("Assets/Other.unity",)))
                        elif revoke == "registry":
                            permission.return_value = True
                        else:
                            await bridge._disconnect_locked()
                        return await gate(action, operation, **kwargs)

                    bridge._run_with_reconnect = revoke_in_queue
                    bridge._ensure_connected_locked = AsyncMock(return_value=SimpleNamespace(call_tool=rpc))
                    with patch.object(registry, "is_read_only", return_value=False) as permission:
                        reply = await run_code(self.ws, BODY, bridge=bridge, registry=registry,
                                               error_type=UnityBridgeError)
                    self.assertEqual(queued, ["call_tool(manage_editor)" if mode == "play"
                                              else "call_tool(execute_code)"])
                    self.assertEqual(reply["result"]["code"], "UNITY_CONTEXT_MISMATCH")
                    self.assertFalse(reply["result"]["stop_requested"])
                    self.assertFalse(reply["result"]["body_dispatched"])
                    rpc.assert_not_awaited()
