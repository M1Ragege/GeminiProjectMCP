"""T03 synthetic-only contracts: real Code Mode, file publication and frame accounting.

The staged .fbx contains deterministic JSON, never importer input. No live runner:
Unity import, Undo, actual pixels and Blender state restoration remain not_run
until a separate, explicitly isolated pair of editor projects is available.
"""
import asyncio
import base64
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mcp.types import ImageContent, TextContent
from PIL import Image

from code_mode import run_code
from model_transfer import SCENE_INFO
from project_scopes import ProjectScope
from unity_bridge import UnityBridgeError
from visual_review import VisualReview
from workspace import Workspace, WorkspaceError


SCENE = "Assets/T03.unity"
ASSET = "Assets/Models/Beacon.fbx"
LABEL = 'Beacon "A"'
TRANSFER = (
    f"result = blender.to_unity(['Beacon'], {ASSET!r}, position=(1.25, -2, 3.5), "
    f"name={LABEL!r}, apply_modifiers=False)"
)


class FixtureEditors:
    """Only two Unity calls and two Blender commands are representable here."""

    def __init__(self, root):
        self.root = root
        self.scene = {"ready": True, "assets": (root / "Assets").as_posix(),
                      "scenePath": SCENE, "sceneHandle": 37}
        self.objects = [
            {"name": "Beacon", "children": ["Vane"], "up": "+Z", "forward": "-Y",
             "scale": [1, 2, 0.5], "size_cm": [25, 180, 75], "pivot": "base_center"},
            {"name": "Vane", "parent": "Beacon", "uv": True, "face_vertices": 5,
             "evaluated_triangles": 3, "bones": ["Base", "Tip"], "clips": ["Open", "Close"]},
            {"name": "OutsideSelection", "linked": True},
        ]
        self.calls = []
        self.on_export = None
        self.fault = None

    async def send_command(self, name, params, **options):
        self.calls.append(name)
        if name == "get_world_state_snapshot" and not params:
            return {"objects": self.objects, "object_count": len(self.objects)}
        if name != "export_scene":
            raise AssertionError(name)
        self.export = params
        path = Path(params["filepath"])
        # Only a fresh file in the direct, resolved staging directory is writable.
        if (path.parent.parent != self.root or not path.parent.name.startswith(".mcp-fbx-")
                or path.parent.resolve(strict=True) != path.parent or path.name != Path(ASSET).name):
            raise AssertionError("Unapproved fixture export path")
        data = json.dumps({"synthetic_t03": 1, "seed": 37, "objects": self.objects[:2]},
                          sort_keys=True, separators=(",", ":")).encode("ascii")
        with path.open("xb") as target:
            target.write(data)
        if self.on_export:
            self.on_export()
        return {"exported": True, "bytes": len(data) + int(self.fault == "wrong_size")}

    async def call_tool(self, name, arguments, **options):
        if name != "execute_code" or arguments.get("safety_checks") is not True:
            raise AssertionError(name)
        code = arguments["code"]
        if code == SCENE_INFO:
            self.calls.append("inspect")
            result = self.scene
        else:
            self.calls.append("place")
            if not (self.root / ASSET).is_file():
                raise AssertionError("Placement before publication")
            self.placement = code
            if self.fault == "lost_reply":
                raise UnityBridgeError("reply lost", code="UNITY_OUTCOME_UNKNOWN", dispatched=True)
            result = ({"error": "scene changed"} if self.fault == "scene_changed" else
                      {"placed": True, "created": True, "scene": SCENE, "name": LABEL})
        return {"structured_content": {"success": True, "data": {"result": json.dumps(result)}}}


class SyntheticTransfer(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # The test loop already exists. No transport, DNS or child process from a case.
        for target in ("socket.socket.__init__", "socket.getaddrinfo", "subprocess.Popen", "os.system"):
            guard = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(guard.assert_not_called)
        temp = self.enterContext(tempfile.TemporaryDirectory(prefix="mcp-t03-"))
        self.root = Path(temp).resolve() / "UnityFixture"
        (self.root / "Assets").mkdir(parents=True)
        (self.root / "ProjectSettings").mkdir()
        (self.root / SCENE).write_bytes(b"synthetic scene: unsaved edits must stay in memory")
        self.asset = self.root / ASSET
        self.ws = Workspace(self.root)
        self.ws.set_scope(ProjectScope(unity_scenes=(SCENE,), excluded_dirs=("Assets/Private",)))
        self.publish = self.enterContext(patch.object(self.ws, "move_file", wraps=self.ws.move_file))
        self.editors = FixtureEditors(self.root)

    def tearDown(self):
        self.assertEqual(list(self.root.glob(".mcp-fbx-*")), [])
        self.assertEqual((self.root / SCENE).read_bytes(), b"synthetic scene: unsaved edits must stay in memory")

    async def invoke(self, code=TRANSFER, **options):
        return await run_code(self.ws, code, bridge=self.editors, blender_bridge=self.editors,
                              error_type=UnityBridgeError, **options)

    def assert_one_publication(self):
        self.assertEqual(self.editors.calls, ["inspect", "export_scene", "place"])
        self.publish.assert_called_once()
        self.assertEqual(self.publish.call_args.args[1], ASSET)
        self.assertEqual(list(self.root.rglob("*.fbx")), [self.asset])
        self.assertEqual(json.loads(self.asset.read_bytes()),
                         {"synthetic_t03": 1, "seed": 37, "objects": self.editors.objects[:2]})

    async def test_export_and_placement_match_the_read_only_snapshot(self):
        snapshot = await self.invoke(
            "blender.world_snapshot(names=['Beacon','Vane'], "
            "fields=['children','up','forward','scale','size_cm','parent'])", read_only=True)
        self.assertEqual(snapshot["result"]["objects"], [
            {"name": "Beacon", "children": ["Vane"], "up": "+Z", "forward": "-Y",
             "scale": [1, 2, 0.5], "size_cm": [25, 180, 75]},
            {"name": "Vane", "parent": "Beacon"},
        ])
        self.assertEqual(self.editors.calls, ["get_world_state_snapshot"])
        self.editors.calls.clear()
        result = await self.invoke()
        self.assert_one_publication()
        self.assertEqual(result["stats"]["write_ops"], 1)
        self.assertEqual(result["result"]["bytes"], self.asset.stat().st_size)
        self.assertEqual(result["result"]["asset_path"], ASSET)
        self.assertIs(result["result"]["placed"], True)
        self.assertIs(result["result"]["scene_saved"], False)
        export = self.editors.export
        self.assertEqual(export["object_names"], ["Beacon"])
        self.assertEqual(export["format"], "fbx")
        self.assertIs(export["selection_only"], False)
        self.assertIs(export["apply_modifiers"], False)
        script = self.editors.placement
        for marker in (f"string objectName = {json.dumps(LABEL)};", f'string assetPath = "{ASSET}";',
                       "Vector3(1.25f, -2f, 3.5f)", "Undo.RegisterCreatedObjectUndo(", "MarkSceneDirty("):
            self.assertIn(marker, script)
        for guard in ("scene.handle != 37", f'scene.path != "{SCENE}"', "Application.dataPath !=",
                      "isPlayingOrWillChangePlaymode", "isCompiling"):
            self.assertLess(script.index(guard), script.index("ImportAsset("))
        self.assertNotIn("SaveScene", script)
        self.assertNotIn("SaveAssets", script)

    async def test_wrong_project_scene_mode_and_hidden_destination_block_before_export(self):
        for change in ({"assets": (self.root.parent / "Other/Assets").as_posix()},
                       {"scenePath": "Assets/Other.unity"}, {"ready": False}):
            with self.subTest(change=change), patch.dict(self.editors.scene, change):
                with self.assertRaises(WorkspaceError):
                    await self.invoke()
        with self.assertRaises(WorkspaceError):
            await self.invoke(TRANSFER.replace("Models", "Private"))
        self.assertEqual(self.editors.calls, ["inspect"] * 3)
        self.publish.assert_not_called()
        self.assertFalse(list(self.root.rglob("*.fbx")))

    async def test_fixture_rejects_exports_to_assets_or_a_sibling_project(self):
        sibling = self.root.parent / "Other" / ".mcp-fbx-synthetic"
        sibling.mkdir(parents=True)
        for folder in (self.root / "Assets", sibling):
            target = folder / self.asset.name
            with self.subTest(folder=folder), self.assertRaisesRegex(AssertionError, "Unapproved"):
                await self.editors.send_command("export_scene", {"filepath": str(target)})
            self.assertFalse(target.exists())

    async def test_no_overwrite_even_when_destination_appears_during_export(self):
        self.asset.parent.mkdir()

        def concurrent_create():
            with self.asset.open("xb") as f:
                f.write(b"concurrent fixture")

        self.editors.on_export = concurrent_create
        with self.assertRaises(WorkspaceError):
            await self.invoke()
        # Now the same conflict exists before inspection: no second export or scene RPC.
        with self.assertRaises(WorkspaceError):
            await self.invoke()
        self.assertEqual(self.editors.calls, ["inspect", "export_scene"])
        self.publish.assert_not_called()
        self.assertEqual(self.asset.read_bytes(), b"concurrent fixture")

    async def test_revoked_scope_after_export_discards_staging_before_publish(self):
        self.editors.on_export = lambda: self.ws.set_scope(ProjectScope(unity_scenes=("Assets/Other.unity",)))
        with self.assertRaisesRegex(WorkspaceError, "scope"):
            await self.invoke()
        self.assertEqual(self.editors.calls, ["inspect", "export_scene"])
        self.publish.assert_not_called()
        self.assertFalse(self.asset.parent.exists())

    async def test_short_export_is_discarded_without_creating_asset_folder(self):
        self.editors.fault = "wrong_size"
        with self.assertRaisesRegex(WorkspaceError, "incomplete FBX"):
            await self.invoke()
        self.assertEqual(self.editors.calls, ["inspect", "export_scene"])
        self.publish.assert_not_called()
        self.assertFalse(self.asset.parent.exists())

    async def check_published_failure(self, fault):
        self.editors.fault = fault
        with self.assertRaisesRegex(WorkspaceError, "FBX already written") as caught:
            await self.invoke()
        self.assertIn(ASSET, str(caught.exception))
        self.assert_one_publication()
        before = self.asset.read_bytes()
        with self.assertRaises(WorkspaceError):
            await self.invoke()
        self.assert_one_publication()
        self.assertEqual(self.asset.read_bytes(), before)

    async def test_scene_change_after_publication_does_not_repeat_or_remove_file(self):
        await self.check_published_failure("scene_changed")

    async def test_lost_placement_reply_does_not_replay_either_editor(self):
        await self.check_published_failure("lost_reply")

    async def test_missing_viewports_preserve_one_effect_without_fallback(self):
        async def missing(**options):
            reason = {"scene_view": "NO_ACTIVE_SCENE_VIEW", "blender": "NO_ACTIVE_BLENDER_VIEWPORT"}[
                options.get("capture_source", "blender")]
            return [TextContent(type="text", text=json.dumps({"reason": reason}))]

        review = VisualReview(asyncio.Lock(), unity_shot=missing, blender_shot=missing)
        reply = await review.run(lambda: self.invoke(before_call=review.before_call), "both")
        self.assertFalse(reply.isError)
        self.assertIs(reply.structuredContent["result"]["placed"], True)
        self.assert_one_publication()
        report = review.finalize()
        self.assertEqual(report["evidence"], "missing")
        self.assertCountEqual([f["reason"] for f in report["frames"]],
                              ["NO_ACTIVE_SCENE_VIEW", "NO_ACTIVE_BLENDER_VIEWPORT"] * 2)
        self.assertEqual(review.image_blocks, ())

    async def test_missing_game_ui_never_substitutes_a_scene_view(self):
        async def no_ui(**options):
            self.assertEqual(options["capture_source"], "game_view")
            return [TextContent(type="text", text='{"reason":"NO_ACTIVE_GAME_VIEW"}')]

        review = VisualReview(asyncio.Lock(), unity_shot=no_ui)
        await review.run(lambda: self.invoke(before_call=review.before_call), "game_view")
        report = review.finalize()
        self.assertEqual(report["evidence"], "missing")
        self.assertEqual([f["reason"] for f in report["frames"]], ["NO_ACTIVE_GAME_VIEW"] * 2)
        self.assert_one_publication()

    async def test_restore_failure_keeps_frame_not_a_successful_comparison(self):
        # Model a 4:3 preset resized for each 16:9 capture. Only the first restores.
        preset = (12, 9)
        after_capture = []

        async def capture(**options):
            nonlocal preset
            original, preset = preset, (16, 9)
            stream = BytesIO()
            Image.new("RGB", preset, "blue").save(stream, format="PNG")
            if not after_capture:
                preset = original
            after_capture.append(preset)
            meta = {"camera": "Camera", "captureSource": "game_view",
                    "game_view_resized": {"restored": preset == original}}
            if preset != original:
                meta["reason"] = "RESTORE_FAILED"
            return [TextContent(type="text", text=json.dumps(meta)),
                    ImageContent(type="image", mimeType="image/png",
                                 data=base64.b64encode(stream.getvalue()).decode("ascii"))]

        review = VisualReview(asyncio.Lock(), unity_shot=capture)
        reply = await review.run(lambda: self.invoke(before_call=review.before_call), "game_view")
        self.assertFalse(reply.isError)
        self.assert_one_publication()
        report = review.finalize()
        self.assertEqual(after_capture, [(12, 9), (16, 9)])
        self.assertEqual([f["restored"] for f in report["frames"]], [True, False])
        self.assertEqual([f["observed_size"] for f in report["frames"]], [[16, 9]] * 2)
        self.assertEqual([f["image_index"] for f in report["frames"]], [1, 2])
        self.assertEqual(report["evidence"], "partial")
        self.assertEqual(report["comparisons"][0]["state"], "not_comparable")


if __name__ == "__main__":
    unittest.main()
