"""P01 Code Mode bindings with only inert resources, fake editor replies and a synthetic FBX."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from blender_bridge import BlenderBridgeError, BlenderCapabilities, BlenderDeadlineError
from code_mode import SandboxError, run_code
from diagnostics import ProjectRegistry
from model_transfer import SCENE_INFO
import outcomes
from project_scopes import ProjectScope
from unity_bridge import UnityBridgeError
from workspace import Workspace, WorkspaceError


ASSET = "Assets/Models/Beacon.fbx"
SCENE = "Assets/Test.unity"
PLAN = f"blender.plan_transfer(['Beacon'], {ASSET!r}"
TRANSFER = f"blender.to_unity(['Beacon'], {ASSET!r}"
REPORT = TRANSFER + ", report=True)"


class Editors:
    def __init__(self, root):
        self.root = root
        self.events = []
        self.metadata = {"protocol_version": 14, "commands": ["ping"]}
        self.objects = {"objects": [{"name": "Beacon", "secret_fixture_key": "hidden"}]}
        self.info = {"projectRoot": root.as_posix(), "instance_id": "A"}
        self.scene = {"ready": True, "assets": (root / "Assets").as_posix(),
                      "scenePath": SCENE, "sceneHandle": 17}
        self.state = {"instance_id": "A", "editor": {"play_mode": {"is_playing": False, "is_changing": False},
                                                     "active_scene": {"path": SCENE}}}
        self.on_export = None
        self.inspect_reply = None
        self.export_reply = {"bytes": 7}
        self.placement = {"placed": True, "created": True}
        self.placement_header = {}
        self.probe_error = None

    async def send_command(self, cmd, params, **kw):
        self.events.append(cmd)
        if cmd == "get_addon_info":
            if self.probe_error:
                raise self.probe_error
            return self.metadata
        if cmd == "get_world_state_snapshot":
            return self.objects
        if cmd != "export_scene":
            raise AssertionError(cmd)
        target = Path(params["filepath"])
        if (target.parent.parent != self.root or not target.parent.name.startswith(".mcp-fbx-")
                or target.parent.resolve(strict=True) != target.parent):
            raise AssertionError("Unexpected export location")
        with target.open("xb") as stream:
            stream.write(b"fixture")
        if self.on_export:
            self.on_export()
        return self.export_reply

    async def read_resource(self, uri, **kw):
        self.events.append(uri)
        data = {"mcpforunity://project/info": self.info, "mcpforunity://editor/state": self.state}[uri]
        return {"contents": [{"text": json.dumps(data)}]}

    async def call_tool(self, name, arguments, **kw):
        if name != "execute_code" or arguments["safety_checks"] is not True:
            raise AssertionError(name)
        if arguments["code"] == SCENE_INFO:
            self.events.append("inspect")
            if self.inspect_reply:
                return self.inspect_reply
            result = self.scene
            header = {}
        else:
            self.events.append("place")
            if not (self.root / ASSET).exists() or "ImportAsset(" not in arguments["code"]:
                raise AssertionError("Unexpected placement")
            if isinstance(self.placement, Exception):
                raise self.placement
            result, header = self.placement, self.placement_header
        return dict(header, structured_content={"success": True, "data": {"result": json.dumps(result)}})


class TransferBinding(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target in ("socket.socket.connect", "socket.getaddrinfo", "subprocess.Popen", "os.system"):
            guard = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(guard.assert_not_called)
        tmp = self.enterContext(TemporaryDirectory(prefix="mcp-p01-"))
        self.root = Path(tmp).resolve() / "Fixture"
        (self.root / "Assets").mkdir(parents=True)
        (self.root / SCENE).write_bytes(b"fixture scene")
        self.ws = Workspace(self.root, scope=ProjectScope(unity_scenes=(SCENE,), excluded_dirs=("Assets/Secret",)))
        self.asset = self.root / ASSET
        self.editor = Editors(self.root)

    def tearDown(self):
        self.assertEqual(list(self.root.glob(".mcp-fbx-*")), [])
        self.assertEqual((self.root / SCENE).read_bytes(), b"fixture scene")

    async def invoke(self, code=REPORT, **opts):
        defaults = dict(bridge=self.editor, blender_bridge=self.editor, error_type=UnityBridgeError,
                        blender_error_type=BlenderBridgeError)
        return await run_code(self.ws, code, **{**defaults, **opts})

    async def report(self, **opts):
        return (await self.invoke(**opts))["result"]

    async def test_public_help_and_alias_are_local_and_report_is_keyword_only(self):
        result = (await self.invoke("""result = [
    api_help("blender", name="blender_plan_transfer"),
    api_help("blender", name="to_unity"),
    blender_plan_transfer(["Beacon"], "Assets/Models/Beacon.fbx", probe=False)]"""))["result"]
        self.assertIn("*, profile='legacy', probe=True, check_objects=True", result[0]["items"][0]["signature"])
        self.assertIn("*, report=False", result[1]["items"][0]["signature"])
        self.assertEqual(result[2]["decision"], "review")
        self.assertEqual(self.editor.events, [])

    async def test_local_policy_dry_readonly_registry_hidden_and_missing_route_block_before_rpc(self):
        registry = ProjectRegistry((self.ws,))
        for options, reason in ((dict(read_only=True), "READ_ONLY"), (dict(dry_run=True), "DRY_RUN"),
                                (dict(bridge=None), "ROUTE_UNAVAILABLE"), (dict(registry=registry), "READ_ONLY")):
            with self.subTest(reason=reason), patch.object(registry, "is_read_only", return_value=True):
                result = (await self.invoke(PLAN + ")", **options))["result"]
                self.assertEqual((result["decision"], result["reason_code"]), ("blocked", reason))
        hidden = (await self.invoke(PLAN.replace("Models", "Secret") + ")"))["result"]
        self.assertEqual(hidden["decision"], "blocked")
        with self.assertRaises(WorkspaceError):
            await self.invoke(PLAN + ", project='Other')")
        for call in (PLAN + ", probe=1)", PLAN + ", profile='future')", TRANSFER + ", report=1)"):
            with self.assertRaises((SandboxError, ValueError)):
                await self.invoke(call)
        self.assertEqual(self.editor.events, [])

    async def test_probe_only_once_without_screenshots_or_writes(self):
        before = list(self.root.rglob("*"))
        payload = await self.invoke(PLAN + ", project='Fixture')")
        result = payload["result"]
        self.assertEqual(result["decision"], "review")
        self.assertEqual(result["effects"], "none")
        self.assertEqual(result["export"], {"status": "unknown", "reason_code": "not_advertised"})
        self.assertEqual(result["objects"], "present")
        self.assertEqual(result["scene"], "unknown")
        self.assertNotIn("secret_fixture", json.dumps(payload))
        self.assertNotIn(self.root.as_posix(), json.dumps(payload))
        self.assertEqual(self.editor.events, ["get_addon_info", "mcpforunity://project/info",
                                             "mcpforunity://editor/state", "get_world_state_snapshot"])
        self.assertEqual(payload["stats"]["write_ops"], 0)
        self.assertEqual(list(self.root.rglob("*")), before)

    async def test_no_fake_authority_from_incomplete_or_unavailable_bridges(self):
        self.editor.probe_error = TimeoutError()
        result = (await self.invoke(PLAN + ")"))["result"]
        self.assertEqual((result["decision"], result["export"]["reason_code"]), ("review", "PROBE_TIMEOUT"))
        self.assertEqual(self.editor.events, ["get_addon_info"])
        self.editor.events.clear()
        self.editor.probe_error = BlenderDeadlineError(dispatched=True)
        result = (await self.invoke(PLAN + ")"))["result"]
        self.assertEqual(result["export"]["reason_code"], "PROBE_TIMEOUT")
        self.assertEqual(self.editor.events, ["get_addon_info"])
        self.editor.events.clear()
        self.editor.probe_error = None
        self.editor.capabilities_snapshot = lambda: BlenderCapabilities().observe(
            "get_addon_info", {"status": "success", "result": self.editor.metadata}).observe(
            "export_scene", {"status": "error", "code": "unsupported_command"})
        self.assertEqual((await self.invoke(PLAN + ")"))["result"]["reason_code"], "EXPORT_UNAVAILABLE")
        self.assertEqual((await self.report())["errors"], ["EXPORT_UNAVAILABLE"])
        self.assertEqual(self.editor.events, [])

    async def test_incomplete_vs_missing_objects_and_legacy_long_names(self):
        self.editor.objects = {"objects": [], "truncated": True}
        self.assertEqual((await self.invoke(PLAN + ")"))["result"]["objects"], "unknown")
        self.editor.objects = {"objects": []}
        self.assertEqual((await self.invoke(PLAN + ")"))["result"]["reason_code"], "OBJECTS_MISSING")
        self.editor.events.clear()
        self.assertEqual((await self.invoke(PLAN + ", check_objects=False)"))["result"]["objects"], "not_checked")
        long_plan = PLAN.replace("Beacon']", "B" * 256 + "']")
        self.assertEqual((await self.invoke(long_plan + ")"))["result"]["objects"], "unknown")
        self.assertNotIn("get_world_state_snapshot", self.editor.events)
        self.assertNotIn("export_scene", self.editor.events)

    async def test_snapshot_error_or_truncation_never_proves_presence_or_absence(self):
        self.editor.capabilities_snapshot = lambda: BlenderCapabilities().observe(
            "get_addon_info", {"status": "success", "result": self.editor.metadata}).observe(
            "export_scene", {"status": "success", "result": {"bytes": 7}})
        self.editor.state.update(self.editor.scene)
        for flags in ({"isError": True}, {"is_error": True}, {"structured_truncated": True},
                      {"success": True, "isError": True}, {"operation_ok": False},
                      {"errors": ["fixture"]}, {"complete": 0}, {"structured_truncated": 1}):
            for rows in ([], [{"name": "Beacon"}]):
                with self.subTest(flags=flags, rows=rows):
                    self.editor.objects = dict(flags, objects=rows)
                    plan = (await self.invoke(PLAN + ")"))["result"]
                    self.assertEqual((plan["decision"], plan["objects"]), ("review", "unknown"))
                    self.assertEqual(plan["effects"], "none")
        self.assertNotIn("export_scene", self.editor.events)
        self.assertNotIn("inspect", self.editor.events)

    async def test_partial_projection_preserves_known_rows_not_a_complete_snapshot(self):
        self.editor.objects = {"structured_truncated": True, "objects": [{"name": "Beacon"}]}
        code = "result = [blender.world_snapshot(), blender.world_snapshot(names=['Beacon','Other'], fields=[])]"
        legacy, projection = (await self.invoke(code))["result"]
        self.assertEqual(legacy, self.editor.objects)
        self.assertEqual(projection["objects"], [{"name": "Beacon"}])
        self.assertEqual(projection["missing"], [])
        self.assertEqual(projection["unknown_names"], ["Other"])
        self.assertTrue(projection["truncated"])
        self.assertEqual(projection["truncated_reason"], "upstream")

    async def test_editor_state_rejects_ambiguous_result_and_conflicting_outer_scene_fields(self):
        self.editor.capabilities_snapshot = lambda: BlenderCapabilities().observe(
            "get_addon_info", {"status": "success", "result": self.editor.metadata}).observe(
            "export_scene", {"status": "success", "result": {"bytes": 7}})
        good = {**self.editor.state, **self.editor.scene}
        for fields in ({"ready": False}, {"scenePath": "Assets/Other.unity"}, {"sceneHandle": 99},
                       {"sceneHandle": 17.0}, {"assets": "Other/Assets"}, {"result": {"success": False}}):
            with self.subTest(fields=fields):
                self.editor.state = dict(fields, data=good)
                plan = (await self.invoke(PLAN + ")"))["result"]
                self.assertEqual((plan["decision"], plan["scene"]), ("review", "unknown"))
        self.editor.state = {"sceneHandle": None, "data": {k: v for k, v in good.items() if k != "sceneHandle"}}
        self.assertEqual((await self.invoke(PLAN + ")"))["result"]["decision"], "review")
        self.editor.state = dict(self.editor.scene, data=good)
        self.assertEqual((await self.invoke(PLAN + ")"))["result"]["decision"], "ready")
        self.assertNotIn("inspect", self.editor.events)
        self.assertNotIn("export_scene", self.editor.events)

    async def test_conflicting_placement_scene_path_alias_retains_only_publication(self):
        self.editor.placement.update(scene=SCENE, scenePath="Assets/Other.unity")
        result = await self.report()
        self.assertEqual((result["phase"], result["operation_ok"], result["placed"]), ("published", None, None))
        self.assertEqual(self.editor.events.count("place"), 1)
        self.assertEqual(self.asset.read_bytes(), b"fixture")

    async def test_conflicting_placement_scene_handle_retains_only_publication(self):
        self.editor.placement.update(sceneHandle=99)
        result = await self.report()
        self.assertEqual((result["phase"], result["operation_ok"], result["placed"]), ("published", None, None))

    async def test_conflicting_placement_header_and_body(self):
        self.editor.placement_header.update(sceneHandle=99)
        self.editor.placement.update(scenePath=SCENE, sceneHandle=17)
        self.assertEqual((await self.report())["phase"], "published")

    async def test_matching_placement_aliases_confirm_placement(self):
        self.editor.placement.update(scenePath=SCENE, sceneHandle=17)
        self.assertEqual((await self.report())["phase"], "placed")

    async def test_scope_and_editor_project_and_play_mode(self):
        for changes in ({"instance_id": "B"}, {"projectRoot": self.root.parent.as_posix()}):
            with patch.dict(self.editor.info, changes):
                self.assertEqual((await self.invoke(PLAN + ")"))["result"]["decision"], "blocked")
        for key, changes in (("play_mode", {"is_playing": True}), ("active_scene", {"path": "Assets/Bad.unity"})):
            with patch.dict(self.editor.state["editor"][key], changes):
                self.assertEqual((await self.invoke(PLAN + ")"))["result"]["decision"], "blocked")
        self.assertNotIn("get_world_state_snapshot", self.editor.events)
        self.assertNotIn("inspect", self.editor.events)

    async def test_orphan_meta_is_denied_for_legacy_and_report_before_any_rpc(self):
        self.asset.parent.mkdir()
        meta = Path(str(self.asset) + ".meta")
        meta.write_bytes(b"existing GUID")
        self.assertEqual((await self.report())["errors"], ["ORPHAN_META"])
        with self.assertRaises(WorkspaceError):
            await self.invoke(TRANSFER + ")")
        self.assertEqual(self.editor.events, [])
        self.assertEqual(meta.read_bytes(), b"existing GUID")
        self.assertFalse(self.asset.exists())

    async def test_incomplete_or_failed_scene_envelopes_do_not_export(self):
        for change in (dict(status="failed"), dict(structured_truncated=True), dict(truncated_reason="budget"),
                       dict(isError=True), dict(data={"success": False})):
            self.editor.inspect_reply = dict(change, structured_content={"data": {"result": self.editor.scene}})
            self.assertEqual((await self.report())["phase"], "preflight")
        self.editor.inspect_reply = {"structured_content": {"success": True, "data": {
            "success": False, "result": self.editor.scene}}}
        self.assertEqual((await self.report())["phase"], "preflight")
        self.assertNotIn("export_scene", self.editor.events)

    async def test_failed_or_ambiguous_export_never_publishes(self):
        for change in (dict(exported=False), dict(success=False), dict(bytes=4), dict(truncated=True),
                       dict(result={"success": False})):
            with self.subTest(change=change):
                self.editor.export_reply = dict({"bytes": 7}, **change)
                result = await self.report()
                self.assertIsNot(result["operation_ok"], True)
                if "exported" in change or "success" in change:
                    self.assertIs(result["operation_ok"], False)
                self.assertIsNot(result["published"], True)
                self.assertFalse(self.asset.parent.exists())

    async def test_late_orphan_and_scene_change_after_export_do_not_publish(self):
        self.editor.on_export = lambda: self.editor.scene.update(sceneHandle=40)
        self.assertEqual((await self.report())["phase"], "exported")
        self.assertFalse(self.asset.parent.exists())
        self.asset.parent.mkdir()
        meta = Path(str(self.asset) + ".meta")
        self.editor.on_export = lambda: meta.write_bytes(b"external")
        self.assertEqual((await self.report())["phase"], "exported")
        self.assertFalse(self.asset.exists())
        self.assertEqual(meta.read_bytes(), b"external")
        self.assertNotIn("place", self.editor.events)

    async def test_access_revocation_after_export_hook_blocks_export(self):
        async def revoke(editor, name, args):
            if name == "export_scene":
                self.ws.set_scope(ProjectScope(excluded_dirs=("Assets/Models",)))
        result = await self.report(before_call=revoke)
        self.assertEqual(result["phase"], "preflight")
        self.assertNotIn("export_scene", self.editor.events)

    async def test_post_publication_change_retains_asset_without_placement_or_replay(self):
        original = self.ws.move_file
        def switch(*args):
            value = original(*args)
            self.editor.scene.update(sceneHandle=81)
            return value
        with patch.object(self.ws, "move_file", side_effect=switch):
            result = await self.report()
        self.assertEqual(result["phase"], "published")
        self.assertFalse(result["operation_ok"])
        self.assertEqual(self.asset.read_bytes(), b"fixture")
        again = await self.report()
        self.assertEqual(again["errors"], ["DESTINATION_EXISTS"])
        self.assertNotIn("place", self.editor.events)
        self.assertEqual(self.editor.events.count("export_scene"), 1)

    async def test_revocation_after_visual_hook_prevents_placement(self):
        async def revoke(editor, name, args):
            if name == "execute_code" and args.get("code") != SCENE_INFO:
                self.ws.set_scope(ProjectScope(unity_scenes=("Assets/Other.unity",)))
        self.assertEqual((await self.report(before_call=revoke))["phase"], "published")
        self.assertNotIn("place", self.editor.events)
        self.assertEqual(self.asset.read_bytes(), b"fixture")

    async def test_overlapping_asset_changes_and_lost_move_acknowledgement(self):
        move = self.ws.move_file

        def lost_ack(*args):
            move(*args)
            raise OSError("mock after move")

        with patch.object(self.ws, "move_file", side_effect=lost_ack):
            result = await self.report()
        self.assertEqual(result["phase"], "published")
        self.assertIsNot(result["operation_ok"], True)
        self.assertNotIn("place", self.editor.events)
        self.assertEqual(self.asset.read_bytes(), b"fixture")

    async def test_changed_asset_in_before_hook_is_not_imported(self):
        async def change(editor, name, args):
            if name == "execute_code" and args.get("code") != SCENE_INFO:
                self.asset.write_bytes(b"other data")
        result = await self.report(before_call=change)
        self.assertEqual(result["phase"], "published")
        self.assertNotIn("place", self.editor.events)
        self.assertEqual(self.asset.read_bytes(), b"other data")

    async def test_positive_plan_requires_complete_scene_and_current_observation(self):
        self.editor.capabilities_snapshot = lambda: BlenderCapabilities().observe(
            "get_addon_info", {"status": "success", "result": self.editor.metadata}).observe(
            "export_scene", {"status": "success", "result": {"bytes": 7}})
        self.editor.state.update(self.editor.scene)
        self.assertEqual((await self.invoke(PLAN + ")"))["result"]["decision"], "ready")
        with patch.dict(self.editor.state, status="pending"):
            self.assertEqual((await self.invoke(PLAN + ")"))["result"]["decision"], "review")
        self.assertNotIn("inspect", self.editor.events)
        self.assertNotIn("export_scene", self.editor.events)
        self.assertFalse(self.asset.parent.exists())

    async def test_lost_reply_is_unknown_not_a_retry(self):
        self.editor.placement = UnityBridgeError("lost", code="UNITY_OUTCOME_UNKNOWN", dispatched=True)
        response = await outcomes.invoke(self.invoke, (), {}, version=1, limit=32000)
        result = response.structuredContent["result"]
        self.assertEqual(result["phase"], "published")
        self.assertIsNone(result["operation_ok"])
        self.assertIsNone(result["placed"])
        self.assertEqual(response.structuredContent["outcome"]["status"], "unknown")
        self.assertTrue(response.isError)
        self.assertEqual(self.editor.events.count("place"), 1)
        self.assertEqual(self.asset.read_bytes(), b"fixture")

    async def test_outer_truncation_cannot_be_hidden_by_placement(self):
        self.editor.placement_header = {"structured_truncated": True}
        result = await self.report()
        self.assertEqual(result["phase"], "published")
        self.assertIsNone(result["operation_ok"])

    async def test_placement_for_another_scene_does_not_confirm_this_transfer(self):
        self.editor.placement.update(scene="Assets/Different.unity")
        result = await self.report()
        self.assertEqual(result["phase"], "published")
        self.assertIsNone(result["operation_ok"])
        self.assertIsNone(result["placed"])
        self.assertEqual(self.editor.events.count("place"), 1)

    async def test_conflicting_outer_fact_cannot_confirm_placement(self):
        self.editor.placement_header = {"published": False}
        result = await self.report()
        self.assertEqual(result["phase"], "published")
        self.assertIs(result["operation_ok"], False)
        self.assertIsNone(result["placed"])

    async def test_nested_failure_partial_a02(self):
        self.editor.placement.update(success=False, error="do not repeat raw content")
        response = await outcomes.invoke(self.invoke, (), {}, version=1, limit=32000)
        result = response.structuredContent["result"]
        self.assertEqual(result["phase"], "published")
        self.assertIs(result["operation_ok"], False)
        self.assertEqual(response.structuredContent["outcome"]["status"], "partial")
        self.assertTrue(response.isError)
        self.assertNotIn("raw content", json.dumps(response.structuredContent))

    async def test_success_and_legacy_confirm_no_automatic_verification_or_save(self):
        result = await self.report()
        self.assertEqual(result["phase"], "placed")
        self.assertIs(result["operation_ok"], True)
        self.assertIsNone(result["verified"])
        self.assertFalse(result["scene_saved"])
        self.assertEqual(result["bytes"], 7)
        self.assertEqual(self.editor.events.count("place"), 1)
        self.editor.events.clear()
        legacy = TRANSFER.replace("Beacon.fbx", "Legacy.fbx") + ", (0,0,0), '', 'Fixture', False)"
        output = (await self.invoke(legacy))["result"]
        self.assertEqual(output, {"asset_path": "Assets/Models/Legacy.fbx", "placed": True, "created": True,
                                  "scene_saved": False, "bytes": 7})
        self.assertEqual(self.editor.events, ["inspect", "export_scene", "place"])
