"""Offline: real Code Mode + in-memory Blender wire, fixed Python executed against fake bpy only.
No installed editors, user files, scene traffic, socket connections or subprocesses.
"""

import ast
from contextlib import asynccontextmanager, redirect_stdout
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import _verified_fbx
import verified_transfer

if __package__:
    from . import test_upgrade_p01_receipt as p01
else:
    import test_upgrade_p01_receipt as p01


CODE = "result = " + p01.TRANSFER + ", profile='verified', report=True)"
FBX = b"Kaydara FBX Binary  \x00\x1a\x00fixture"
ASSET_ONLY = "Assets/ProjectFilesStaging/PF_Beacon.fbx"
ASSET_CODE = f"result=blender.to_unity(['Beacon'], {ASSET_ONLY!r}, profile='verified', report=True, asset_only=True)"
META = ("fileFormatVersion: 2\nguid: " + "b" * 32 + "\n").encode()


class Matrix(list):
    translation = (0, 0, 0)

    def __init__(self):
        super().__init__([[int(i == j) for j in range(4)] for i in range(4)])

    def to_3x3(self):
        return NS(determinant=lambda: 1)


class Item:
    def __init__(self, name, uid, selected):
        self.name, self.session_uid, self.selected = name, uid, selected
        self.type, self.matrix_world = "MESH", Matrix()
        self.library = self.animation_data = self.hide_select = self.is_instancer = False
        self.children_recursive = []
        self.parent, self.constraints = None, []
        self.modifiers, self.material_slots = [], []
        self.bound_box = list(itertools.product((-1, 1), (-2, 2), (0, 1)))
        self.data = NS(polygons=[NS(normal=NS(length=1), loop_total=3)], library=None,
                       animation_data=None, shape_keys=None)

    def visible_get(self, **kw):
        return True

    def select_get(self, **kw):
        return self.selected

    def select_set(self, value, **kw):
        self.selected = value

    def evaluated_get(self, deps):
        return self


class Items(list):
    def get(self, name):
        return next((item for item in self if item.name == name), None)

    def __setattr__(self, name, value):
        if name == "active" and getattr(self, "lock_active", False):
            raise AssertionError("Asset-only must not assign the active object")
        super().__setattr__(name, value)


class Context:
    def __init__(self):
        self.mode = "OBJECT"
        self.scene = NS(session_uid=7, unit_settings=NS(system="METRIC", scale_length=1))
        self.items = Items([Item("Beacon", 1, False), Item("Previously selected", 2, True)])
        self.items.active = self.items[1]
        self.view_layer = NS(objects=self.items, as_pointer=lambda: 87)

    @property
    def selected_objects(self):
        return [o for o in self.items if o.selected]

    def evaluated_depsgraph_get(self):
        return object()


class VerifiedTransferTests(unittest.IsolatedAsyncioTestCase):
    setUp = p01.TransferReceiptTests.setUp

    @asynccontextmanager
    async def fixture(self, **settings):
        self.context = Context()
        self.blender_data = NS(is_dirty=False)
        self.settings = settings
        self.actions = []
        self.case = p01.TransferReceiptTests()
        self.exports = self.places = 0
        async with self.case.fixture():
            self.case.writer.write.side_effect = self.on_write
            self.case.bridge._reader.read.side_effect = lambda n: self.frame
            self.case.call_tool = self.unity
            if settings.get("asset_only"):
                target = self.case.root / ASSET_ONLY
                if not settings.get("missing_parent"):
                    target.parent.mkdir()
                self.case.read_resource = self.asset_resource
                self.case.move.side_effect = self.publish_asset
                if not settings.get("wrong_selection"):
                    self.context.items[1].selected = False
                    self.context.items[0].selected = True
                    self.context.items.active = self.context.items[0]
                self.context.items.lock_active = True
                for obj in self.context.items:
                    obj.select_set = self.no_selection_write
            with patch.object(verified_transfer, "VERIFIED_TRANSFER_LIVE", settings.get("live", True)):
                yield
            self.assertLessEqual(self.exports, 1)
            self.assertLessEqual(self.places, 1)

    @staticmethod
    def no_selection_write(*args, **kwargs):
        raise AssertionError("Asset-only must not call select_set")

    async def asset_resource(self, uri, **kwargs):
        project = "mcpforunity://project/info"
        mode = "mcpforunity://editor/state"
        self.assertIn(uri, (project, mode))
        if uri == project:
            foreign = self.settings.get("foreign") or (self.settings.get("changed_project") and "after" in self.actions)
            root = self.case.root / "other" if foreign else self.case.root
            self.actions.append("project_info")
            data = {"projectRoot": root.as_posix(), "instance_id": "Fixture"}
        else:
            self.actions.append("edit_mode")
            data = {"instance_id": "Fixture",
                    "editor": {"play_mode": {"is_playing": self.settings.get("playing", False), "is_changing": False}}}
        return {"uri": uri, "contents": [{"text": json.dumps(data)}]}

    def publish_asset(self, source, target):
        self.assertEqual(target, ASSET_ONLY)
        moved = type(self.case.ws).move_file(self.case.ws, source, target)
        if not self.settings.get("pending_import"):
            (self.case.root / (target + ".meta")).write_bytes(META)
        return moved

    def fake_fbx(self, **opts):
        self.exports += 1
        self.assertEqual(self.context.selected_objects, [self.context.items[0]])
        self.assertIs(self.context.items.active, self.context.items[0])
        self.assertTrue(opts["use_selection"])
        self.assertEqual((opts["axis_forward"], opts["axis_up"], opts["bake_anim"]), ("-Z", "Y", False))
        self.target = Path(opts["filepath"])
        self.assertEqual(self.target.parent.parent.resolve(), self.case.root)
        self.assertTrue(self.target.parent.name.startswith(".mcp-fbx-"))
        self.assertEqual(self.target.name, "PF_Beacon.fbx" if self.settings.get("asset_only") else "Beacon.fbx")
        if self.settings.get("throw"):
            raise RuntimeError("PRIVATE FAILURE")
        if self.settings.get("cancel"):
            return {"CANCELLED"}
        with self.target.open("xb") as output:
            output.write(FBX)
        if self.settings.get("no_restore"):
            self.context.items[1].select_set = lambda *a, **kw: None
        if self.settings.get("dirty_changed"):
            self.blender_data.is_dirty = True
        return {"FINISHED"}

    def on_write(self, payload):
        frame = json.loads(payload)
        cmd = frame["type"]
        if cmd == "get_addon_info":
            self.actions.append("metadata")
            reply = {"protocol_version": 14, "addon_version": [1, 8], "capabilities": ["execute_code"]}
            reply.update(self.settings.get("metadata", {}))
        else:
            self.assertEqual(cmd, "execute_code")
            code = frame["params"]["code"]
            request = json.loads(ast.literal_eval(ast.parse(code).body[1].value.args[0]))
            action = request["action"]
            self.actions.append(action)
            self.assertEqual(code, _verified_fbx.transaction(**request))
            fake = NS(context=self.context, data=self.blender_data, ops=NS(export_scene=NS(fbx=self.fake_fbx)))
            with redirect_stdout(io.StringIO()) as out:
                exec(compile(code, "fixed-verified-transaction", "exec"), {"bpy": fake})
            body = json.loads(out.getvalue())
            if action == "export" and self.settings.get("tamper"):
                stat = self.target.stat()
                self.target.write_bytes(FBX[:-1] + b"!")
                os.utime(self.target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            if action == self.settings.get("alter_at"):
                self.settings["alter"](body)
            reply = {"executed": True, "result": json.dumps(body)}
        answer = {"status": "success", "result": reply}
        if self.settings.get("partial_at") == self.actions[-1]:
            answer["partial"] = True
        self.frame = json.dumps(answer).encode("utf-8")

    async def unity(self, name, args, **kw):
        if self.settings.get("asset_only"):
            self.assertEqual(name, "execute_custom_tool")
            self.assertEqual(args["tool_name"], "project_files_asset")
            req = json.loads(args["parameters"]["request"])
            self.assertEqual(req["operation"], "inventory")
            self.assertEqual(req["path"], ASSET_ONLY)
            self.assertEqual(req["sha256"], hashlib.sha256(FBX).hexdigest())
            self.assertEqual(req["meta_sha256"], hashlib.sha256(META).hexdigest())
            self.assertEqual((self.case.root / ASSET_ONLY).read_bytes(), FBX)
            self.actions.append("inventory")
            if self.settings.get("changed_meta"):
                (self.case.root / (ASSET_ONLY + ".meta")).write_bytes(META + b"# changed")
            return {"structured_content": {"success": True, "data": dict(
                req, version=1, guid="b" * 32, kind=self.settings.get("kind", "Model"), total=2, skipped=0,
                enabled=False, effect="none", override_count=-1,
                rows=[{"main": True, "type": "GameObject", "file_id": "100100000"},
                      {"main": False, "type": "Mesh", "file_id": "4300000"}])}}
        self.assertEqual(name, "execute_code")
        self.assertIs(args["safety_checks"], True)
        code = args["code"]
        scene = dict(assets=(self.case.root / "Assets").as_posix(), sceneHandle=37)
        if code == p01.SCENE_INFO:
            self.actions.append("inspect")
            result = dict(scene, ready=True, scenePath=p01.SCENE)
        else:
            self.actions.append("place")
            self.places += 1
            self.assertIn("ImportAsset(", code)
            self.assertIn("Undo.RegisterCreatedObjectUndo", code)
            self.assertNotIn("SaveScene", code)
            self.assertNotIn("SaveAsPrefab", code)
            self.assertEqual((self.case.root / p01.ASSET).read_bytes(), FBX)
            details = dict(guid="a" * 32, instance_id=-24, position=[0, 0, 0], linked=True, import_scale=1,
                           size_m=[2, 1, 4], offset_m=[0, .5, 0], visible=1, meshes=1, renderers=1,
                           with_normals=1, slots=1, missing_materials=0, textures=0)
            details.update(self.settings.get("details", {}))
            result = dict(scene, imported=True, placed=True, created=True, scene=p01.SCENE,
                          name="Beacon", asset_path=p01.ASSET, details=details,
                          witness=re.search('string witness = "([a-f0-9]+)"', code)[1])
            result.update(self.settings.get("placement", {}))
        return {"structured_content": {"success": True, "data": {"result": json.dumps(result)}}}

    async def invoke(self, **opts):
        response = await self.case.invoke(script=CODE, **opts)
        self.assertNotIn("Previously selected", json.dumps(response))
        self.assertNotIn("PRIVATE FAILURE", json.dumps(response))
        return response

    def stopped(self, result, code=None):
        self.assertEqual(self.places, 0)
        self.case.move.assert_not_called()
        self.assertFalse((self.case.root / p01.ASSET).exists())
        self.assertIsNone(result["published"])
        self.assertIsNot(result["verified"], True)
        if code:
            self.assertEqual(result["errors"], [code])

    async def test_production_gate_prevents_dispatch_and_plan_is_local(self):
        self.assertFalse(verified_transfer.VERIFIED_TRANSFER_LIVE)
        async with self.fixture(live=False):
            plan = await self.case.invoke(script=CODE.replace("to_unity", "plan_transfer").replace(", report=True", ""))
            self.assertEqual(plan["result"]["reason_code"], "EXPORT_PROFILE_NOT_VALIDATED")
            self.assertEqual(self.actions, [])
            self.stopped((await self.invoke())["result"], "EXPORT_PROFILE_NOT_VALIDATED")
            self.assertNotIn("before", self.actions)
            self.assertNotIn("inspect", self.actions)

    async def test_happy_path_checks_receipt_restore_asset_and_placement_even_without_outcomes(self):
        for version in (1, None):
            async with self.fixture():
                result = (await self.invoke(version=version))["result"]
                self.assertEqual(self.actions, ["metadata", "inspect", "before", "export", "after",
                                                "inspect", "inspect", "place"])
                self.assertIs(result["restored"], True)
                self.assertIs(result["verified"], True)
                self.assertEqual(result["visual"], "not_run")
                self.assertFalse(result["scene_saved"] or result["prefab_saved"])
                self.assertEqual(result["sha256"], hashlib.sha256(FBX).hexdigest())
                self.assertEqual(result["unity"]["instance_id"], -24)
                self.assertEqual(self.context.selected_objects, [self.context.items[1]])
                self.assertIs(self.context.items.active, self.context.items[1])

    async def test_addon_shape_or_stale_proof_cannot_authorize(self):
        for metadata in ({"addon_version": [True, 8]}, {"capabilities": []}, {"protocol_version": 13}):
            async with self.fixture(metadata=metadata):
                self.stopped((await self.invoke())["result"], "EXPORT_PROOF_UNAVAILABLE")
                self.assertEqual(self.actions, ["metadata"])

    async def test_unsupported_mode_source_external_texture_and_normals_block_before_fbx(self):
        for setting in ("mode", "missing", "texture", "normal"):
            async with self.fixture():
                item = self.context.items[0]
                if setting == "mode":
                    self.context.mode = "EDIT_MESH"
                elif setting == "missing":
                    item.name = "Another"
                elif setting == "texture":
                    node = NS(type="TEX_IMAGE", image=NS(library=None, source="FILE", packed_file=None))
                    material = NS(library=None, animation_data=None, node_tree=NS(animation_data=None, nodes=[node]))
                    item.material_slots = [NS(material=material)]
                else:
                    item.data.polygons[0].normal.length = 0
                result = (await self.invoke())["result"]
                self.stopped(result, "EXPORT_OBJECT_MODE_REQUIRED" if setting == "mode" else "EXPORT_UNSUPPORTED_SOURCE")
                self.assertEqual(self.exports, 0)
                self.assertIs(self.context.items.active, self.context.items[1])

    async def test_export_exception_cancel_and_restore_failure_never_retry(self):
        for key in ("throw", "cancel", "no_restore"):
            async with self.fixture(**{key: True}):
                reply = await self.invoke()
                self.stopped(reply["result"], "EXPORT_RESTORE_UNVERIFIED" if key == "no_restore" else "EXPORT_UNKNOWN")
                self.assertIs(reply["check_before_retry"], True)
                self.assertEqual(self.exports, 1)
                if key != "no_restore":
                    self.assertEqual(self.context.selected_objects, [self.context.items[1]])
                    self.assertIs(self.context.items.active, self.context.items[1])

    async def test_independent_observation_must_match_all_four_facts(self):
        for key in ("context", "active", "selection", "mode"):
            async with self.fixture(alter_at="after", alter=lambda body: body["data"]["state"].update({key: "other"})):
                reply = await self.invoke()
                self.stopped(reply["result"], "EXPORT_RESTORE_UNVERIFIED")
                self.assertIs(reply["result"]["exported"], True)
                self.assertIs(reply["check_before_retry"], True)

    async def test_token_digest_and_native_receipt_are_not_trusted_on_shape_alone(self):
        for alter in (lambda b: b.update(token="foreign"),
                      lambda b: b["data"]["receipt"].update(path="elsewhere"),
                      lambda b: b["data"]["receipt"].update(bytes=True),
                      lambda b: b["data"]["receipt"].update(exported=["other"]),
                      lambda b: b["data"]["metrics"].update(slots=False),
                      lambda b: b["data"].update(sha256="A" * 64)):
            async with self.fixture(alter_at="export", alter=alter):
                self.stopped((await self.invoke())["result"], "EXPORT_UNKNOWN")

    async def test_impossible_blender_counts_are_rejected_before_publication(self):
        for counts in ({"meshes": 2, "triangles": 1}, {"slots": 0, "packed_images": 1},
                       {"slots": 1, "packed_images": 65}):
            with self.subTest(counts=counts):
                def alter(body):
                    export = body["data"]
                    export["receipt"]["exported"] = ["Beacon", "Child"]
                    export["metrics"].update(counts)

                two_meshes = {"meshes": 2, "with_normals": 2, "renderers": 2, "visible": 2}
                async with self.fixture(details=two_meshes, alter_at="export", alter=alter):
                    reply = await self.invoke()
                    self.stopped(reply["result"], "EXPORT_UNKNOWN")
                    self.assertIs(reply["check_before_retry"], True)
                    self.assertEqual(self.actions, ["metadata", "inspect", "before", "export"])
                    self.assertEqual(self.exports, 1)
                    self.case.parents.assert_not_called()

    async def test_verified_position_outside_receipt_range_is_rejected_before_dispatch(self):
        from model_transfer import validate_transfer

        for coord in (1e15, -1e15, 1e18):
            with self.subTest(coord=coord):
                position = [coord, 0, 0]
                self.assertEqual(validate_transfer(["Beacon"], p01.ASSET, position, "", True)[0], p01.ASSET)
                script = CODE.replace(", profile=", f", position={position!r}, profile=")
                async with self.fixture(details={"position": position}):
                    with self.assertRaisesRegex(ValueError, "verified position"):
                        await self.case.invoke(script=script)
                    self.assertEqual(self.actions, [])
                    self.case.writer.write.assert_not_called()
                    self.case.parents.assert_not_called()
                    self.case.move.assert_not_called()
                    self.assertFalse((self.case.root / p01.ASSET).exists())

    async def test_same_size_and_mtime_fbx_mutation_stops_publication(self):
        async with self.fixture(tamper=True):
            self.stopped((await self.invoke())["result"], "ASSET_CHANGED")

    async def test_wire_veto_checks_each_phase(self):
        for phase in ("metadata", "before", "export", "after"):
            async with self.fixture(partial_at=phase):
                self.stopped((await self.invoke(version=None))["result"])
                self.assertEqual(self.actions[-1], phase)

    async def test_before_hook_cannot_replace_verified_script(self):
        async def rewrite(editor, name, args):
            if editor == "blender" and name == "execute_code":
                args["code"] = "print('changed')"

        async with self.fixture():
            with self.assertRaises(p01.code_mode.SandboxError):
                await self.invoke(before=rewrite)
            self.assertEqual(self.actions, ["metadata", "inspect"])

    async def test_staged_placement_stays_distinct_from_semantic_verification(self):
        for key, value in (("size_m", [200, 100, 400]), ("offset_m", [0, 1, 0]), ("linked", False),
                           ("with_normals", 0), ("missing_materials", 1), ("visible", 0)):
            async with self.fixture(details={key: value}):
                reply = await self.invoke()
                self.assertIs(reply["result"]["placed"], True)
                self.assertIs(reply["result"]["verified"], False)
                self.assertEqual(reply["result"]["retry"], "inspect_first")
                self.assertNotEqual(reply["outcome"]["status"], "ok")

    async def test_contradictory_typed_counts_cannot_prove_unity_placement(self):
        for details in (
            {"meshes": 2, "with_normals": 2, "renderers": 1},
            {"textures": 1, "missing_materials": 1, "slots": 1},
            {"renderers": 0, "visible": 0, "meshes": 0, "with_normals": 0, "slots": 1},
            {"instance_id": 2**31}, {"instance_id": -(2**31)-1}, {"instance_id": 0},
        ):
            with self.subTest(details=details):
                async with self.fixture(details=details):
                    reply = await self.invoke()
                    result = reply["result"]
                    self.assertIs(result["published"], True)
                    self.assertIsNone(result["placed"])
                    self.assertIsNone(result["verified"])
                    self.assertEqual(result["errors"], ["PLACEMENT_UNKNOWN"])
                    self.assertEqual(result["retry"], "inspect_first")
                    self.assertIs(reply["check_before_retry"], True)
                    self.assertEqual(self.actions.count("place"), 1)
                    self.assertEqual(self.exports, 1)
                    self.case.move.assert_called_once()
                    self.assertEqual((self.case.root / p01.ASSET).read_bytes(), FBX)

    async def test_two_meshes_with_two_renderers_and_matching_source_are_verified(self):
        async with self.fixture(details={"meshes": 2, "with_normals": 2, "renderers": 2, "visible": 2}):
            child = Item("Beacon.Part", 3, False)
            self.context.items[0].children_recursive.append(child)
            self.context.items.append(child)
            def export(**options):
                self.assertEqual(self.context.selected_objects, [self.context.items[0], child])
                self.assertIs(self.context.items.active, self.context.items[0])
                self.exports += 1
                target = Path(options["filepath"])
                self.assertEqual(target.parent.parent.resolve(), self.case.root)
                with target.open("xb") as output:
                    output.write(FBX)
                return {"FINISHED"}

            with patch.object(self, "fake_fbx", export):
                reply = await self.invoke()
            result = reply["result"]
            self.assertIs(result["placed"], True)
            self.assertIs(result["verified"], True)
            self.assertEqual(result["blender"]["meshes"], 2)
            self.assertEqual(result["unity"]["meshes"], 2)
            self.assertNotIn(child, self.context.selected_objects)

    async def test_placement_identity_and_metric_type_conflicts_are_unknown(self):
        for opts in ({"placement": {"witness": "wrong"}}, {"details": {"instance_id": True}},
                     {"details": {"meshes": "1"}}, {"placement": {"sceneHandle": False}}):
            async with self.fixture(**opts):
                reply = await self.invoke()
                self.assertIs(reply["result"]["published"], True)
                self.assertIsNone(reply["result"]["placed"])
                self.assertIs(reply["check_before_retry"], True)
                self.assertEqual(self.places, 1)


    async def test_asset_only_is_disabled_before_any_editor_dispatch(self):
        self.assertFalse(verified_transfer.VERIFIED_TRANSFER_LIVE)
        async with self.fixture(asset_only=True, live=False):
            result = (await self.case.invoke(script=ASSET_CODE))["result"]
            self.assertEqual(result["errors"], ["EXPORT_PROFILE_NOT_VALIDATED"])
            self.assertEqual(result["placement"], "not_requested")
            self.assertIsNone(result["placed"])
            self.assertEqual(self.actions, [])
            self.case.move.assert_not_called()

    async def test_asset_only_requires_verified_explicit_staging_and_no_placement_args(self):
        for script, reason in (
                (ASSET_CODE.replace("'verified'", "'legacy'"), "asset_only requires"),
                (ASSET_CODE.replace("report=True", "report=False"), "asset_only requires"),
                (ASSET_CODE.replace("PF_Beacon.fbx", "Beacon.fbx"), "without placement arguments"),
                (ASSET_CODE.replace("PF_Beacon.fbx", "nested/PF_Beacon.fbx"), "without placement arguments"),
                (ASSET_CODE.replace("asset_only=True", "asset_only=True, position=(1, 0, 0)"),
                 "without placement arguments"),
                (ASSET_CODE.replace("['Beacon']", "['Beacon', 'Other']"), "exactly one named Mesh")):
            async with self.fixture(asset_only=True):
                with self.assertRaisesRegex(p01.code_mode.SandboxError, reason):
                    await self.case.invoke(script=script)
                self.assertEqual(self.actions, [])
                self.case.move.assert_not_called()

    async def test_asset_only_help_and_dry_run_do_not_dispatch(self):
        async with self.fixture(asset_only=True):
            response = await self.case.invoke(script="result=api_help(topic='blender', name='to_unity')")
            self.assertIn("asset_only=False", response["result"]["items"][0]["signature"])
            with self.assertRaises(p01.code_mode.SandboxError):
                await p01.code_mode.run_code(
                    self.case.ws, ASSET_CODE, dry_run=True, bridge=self.case, error_type=p01.UnityBridgeError,
                    blender_bridge=self.case.bridge, blender_error_type=p01.BlenderBridgeError)
            self.assertEqual(self.actions, [])
            self.case.move.assert_not_called()

    async def test_asset_only_uses_no_selection_set_no_scene_command_and_matching_model(self):
        async with self.fixture(asset_only=True):
            result = (await self.case.invoke(script=ASSET_CODE))["result"]
            self.assertEqual(self.actions, ["project_info", "edit_mode", "metadata", "before", "export",
                                            "after", "project_info", "edit_mode", "inventory"])
            self.assertEqual(result["errors"], [])
            self.assertTrue(result["exported"] and result["published"] and result["imported"])
            self.assertTrue(result["verified"] and result["restored"])
            self.assertEqual(result["placement"], "not_requested")
            self.assertIsNone(result["placed"])
            self.assertFalse(result["scene_saved"])
            self.assertEqual(result["unity"]["guid"], "b" * 32)
            self.assertEqual(result["unity"]["kind"], "Model")
            self.case.move.assert_called_once()
            self.case.parents.assert_not_called()
            self.assertEqual(self.context.selected_objects, [self.context.items[0]])

    async def test_asset_only_guard_fails_before_publish_without_exact_scope_and_mesh(self):
        for opts, code, exports in (
                ({"foreign": True}, "UNITY_PROJECT_UNCONFIRMED", 0),
                ({"playing": True}, "UNITY_EDIT_MODE_UNCONFIRMED", 0),
                ({"changed_project": True}, "UNITY_PROJECT_UNCONFIRMED", 1),
                ({"wrong_selection": True}, "EXPORT_SINGLE_ACTIVE_MESH_REQUIRED", 0),
                ({"dirty_changed": True}, "EXPORT_RESTORE_UNVERIFIED", 1),
                ({"tamper": True}, "ASSET_CHANGED", 1),
                ({"pending_import": True, "missing_parent": True}, "PREFLIGHT_FAILED", 0)):
            async with self.fixture(asset_only=True, **opts):
                result = (await self.case.invoke(script=ASSET_CODE))["result"]
                self.assertEqual(result["errors"], [code])
                self.assertIsNone(result["published"])
                self.assertFalse((self.case.root / ASSET_ONLY).exists())
                self.assertEqual(self.exports, exports)
                self.case.move.assert_not_called()
                self.case.parents.assert_not_called()

    async def test_asset_only_existing_sidecar_is_never_overwritten(self):
        async with self.fixture(asset_only=True):
            sidecar = self.case.root / (ASSET_ONLY + ".meta")
            sidecar.write_bytes(META)
            result = (await self.case.invoke(script=ASSET_CODE))["result"]
            self.assertEqual(result["errors"], ["ORPHAN_META"])
            self.assertEqual(sidecar.read_bytes(), META)
            self.assertEqual(self.actions, [])
            self.case.move.assert_not_called()

    async def test_asset_only_unobserved_auto_import_reports_partial_never_retries(self):
        for opts in ({"pending_import": True}, {"kind": "Regular"}, {"changed_meta": True}):
            async with self.fixture(asset_only=True, **opts):
                response = await self.case.invoke(script=ASSET_CODE)
                result = response["result"]
                self.assertTrue(result["exported"] and result["published"] and result["restored"])
                self.assertIsNone(result["imported"])
                self.assertIsNone(result["verified"])
                self.assertIsNone(result["placed"])
                self.assertEqual(result["phase"], "published")
                self.assertEqual(result["retry"], "inspect_first")
                self.assertEqual(result["warnings"], ["UNITY_IMPORT_NOT_OBSERVED"])
                self.case.move.assert_called_once()
                self.case.parents.assert_not_called()
