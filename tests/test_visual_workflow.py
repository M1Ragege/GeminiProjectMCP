import asyncio
import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from io import BytesIO

from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, ImageContent
from PIL import Image

from activity_log import read_media_image
from blender_bridge import BlenderBridgeError
from code_mode import run_code
from project_scopes import ProjectScope
from server import create_server
from visual_review import compare_frames, unity_view
from workspace import Workspace


def image_data(label):
    return base64.b64encode((label * 1000).encode()).decode()


class Editors:
    url = "http://127.0.0.1:8080/mcp"
    address = "127.0.0.1:9876"

    def __init__(self, root):
        self.scene = {"assets": (root / "Assets").as_posix(), "sceneHandle": 7,
                      "scenePath": "Assets/Main.unity", "ready": True}
        self.events = []
        self.scripts = []
        self.export_error = False
        self.place_error = False
        self.no_viewport = False

    async def capture_viewport_screenshot(self, **kwargs):
        self.events.append("blender_shot")
        if self.no_viewport:
            raise BlenderBridgeError("No 3D viewport")
        return {"data_base64": image_data(f"frame{len(self.events)}"), "mime_type": "image/jpeg"}

    async def send_command(self, cmd, params, **kwargs):
        self.events.append(cmd)
        if cmd == "export_scene":
            if self.export_error:
                return {"error": "Objects not found"}
            self.export = params
            path = Path(params["filepath"])
            path.write_bytes(b"FBX")
            return {"bytes": 3}
        if cmd == "execute_code":
            await asyncio.sleep(0.005)
        return {"executed": True}

    async def supports_tool(self, name):
        return False

    async def call_tool(self, name, arguments, **kwargs):
        if name == "manage_camera":
            self.events.append(arguments["capture_source"])
            return {"content": [{"type": "image", "data": image_data("unity")}]}
        if name != "execute_code":
            raise AssertionError(name)
        code = arguments["code"]
        self.scripts.append(code)
        if code.startswith("// MCP inspection"):
            self.events.append("check")
            data = self.scene
        else:
            self.events.append("place")
            data = {"error": "Scene changed"} if self.place_error else {"placed": True, "created": True}
        return {"structured_content": {"success": True, "data": {"result": json.dumps(data)}}}


class VisualWorkflowTests(unittest.IsolatedAsyncioTestCase):
    script = """blender.execute_code("make lamp")
result = blender.to_unity(["Lamp"], "Assets/Models/Lamp.fbx", position=(1,2,3))"""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "Assets").mkdir()
        (self.root / "ProjectSettings").mkdir()
        self.asset = self.root / "Assets" / "Models" / "Lamp.fbx"
        self.log = self.root / "activity.jsonl"
        self.ws = Workspace(self.root)
        self.editors = Editors(self.root)
        self.mcp = self.make_server()

    def make_server(self, **options):
        with patch("server.UnityBridge", return_value=self.editors), patch("server.BlenderBridge", return_value=self.editors):
            return create_server(
                self.ws, unity_mcp_url=self.editors.url, blender_mcp_addr=self.editors.address,
                code_mode_only=options.pop("code_mode_only", True), activity_log_path=self.log, **options,
            )

    async def test_cold_start_and_end_to_end(self):
        desc = next(t.description for t in await self.mcp.list_tools() if t.name == "run_code")
        info = json.loads((await self.mcp.call_tool("workspace_info", {}))[0].text)
        self.assertEqual(info["unity_projects"], [self.root.name])
        for text in (desc, self.mcp.instructions, " ".join(info["workflow"])):
            self.assertIn("blender.to_unity", text)
            self.assertIn("BEFORE/AFTER", text)
        self.assertLess(len(desc), 4000)
        help_result = await self.mcp.call_tool("run_code", {"code": "api_help('blender')"})
        self.assertIn("blender.to_unity(object_names, asset_path", help_result[0].text)
        self.assertEqual(self.editors.events, [])

        response = await self.mcp.call_tool("run_code", {"code": self.script})
        self.assertIsInstance(response, CallToolResult)
        self.assertFalse(response.isError, response.content[0].text)
        payload = response.structuredContent
        self.assertEqual([block.type for block in response.content], ["text"] + ["image"] * 4)
        self.assertEqual(payload["visual_checks"], [
            {"view": "blender", "before": 1, "after": 2, "identical_bytes": False, "pixel_comparison": "unavailable"},
            {"view": "scene_view", "before": 3, "after": 4, "identical_bytes": True, "changed_percent": 0.0},
        ])
        self.assertTrue(payload["result"]["placed"])
        self.assertFalse(payload["result"]["scene_saved"])
        self.assertEqual(payload["stats"]["unity_calls"], 2)
        self.assertEqual(self.editors.events[:6], [
            "blender_shot", "execute_code", "check", "export_scene", "scene_view", "place",
        ])
        self.assertCountEqual(self.editors.events[6:], ["scene_view", "blender_shot"])
        self.assertEqual(self.asset.read_bytes(), b"FBX")
        self.assertEqual(self.editors.export["object_names"], ["Lamp"])
        self.assertEqual(self.editors.export["format"], "fbx")
        self.assertFalse(Path(self.editors.export["filepath"]).exists())
        place = self.editors.scripts[-1]
        for marker in ("ImportAsset(", "InstantiatePrefab(", "RegisterCreatedObjectUndo", "Vector3(1f, 2f, 3f)"):
            self.assertIn(marker, place)
        self.assertNotIn("SaveScene", place)
        log_text = self.log.read_text(encoding="utf-8")
        entry = json.loads(log_text.splitlines()[-1])
        self.assertEqual(entry["stats"]["write_ops"], 1)
        # The model receives both comparisons. The log only keeps the changed pair.
        self.assertEqual([m["phase"] for m in entry["images"]], ["before", "after"])
        self.assertEqual([m["capture_source"] for m in entry["images"]], ["blender"] * 2)
        self.assertNotIn(image_data("unity")[:128], log_text)

    async def test_camera_frames_survive_direct_and_code_mode_calls(self):
        server = self.make_server(code_mode_only=False)
        args = {"action": "screenshot", "capture_source": "game_view", "include_image": True,
                "view_position": [2, 3, 4], "view_target": "Lamp"}
        for tool, params in [
            ("unity_call_tool", {"name": "manage_camera", "arguments": args, "include_binary": True}),
            ("run_code", {"code": f"unity.call_tool('manage_camera', {args!r}, include_binary=True)\nresult = 1"}),
        ]:
            self.editors.events.clear()
            with patch.object(self.editors, "call_tool", return_value={
                "tool": "manage_camera", "content": [
                    {"type": "image", "mime_type": "image/png", "data": image_data("camera")}
                ],
            }) as call:
                await server.call_tool(tool, params)
                self.assertEqual(call.await_count, 1)
            log = self.log.read_text(encoding="utf-8")
            entry = json.loads(log.splitlines()[-1])
            self.assertNotIn("phase", entry["image"])
            self.assertNotIn(image_data("camera")[:100], log)
            self.assertEqual(read_media_image(self.log, entry["image"]["id"])[0],
                             base64.b64decode(image_data("camera")))

    async def test_positioned_manage_camera_restores_preset_even_on_failure(self):
        server = self.make_server(code_mode_only=False)
        pose = {"action": "screenshot", "include_image": True, "view_position": [-624, 6, 693],
                "view_target": [-609, 10, 719]}
        params = {"name": "manage_camera", "arguments": pose, "include_binary": True}
        prep = {"structured_content": {"changed": True, "orig_index": 3, "chosen_index": 7}}
        restore = {"structured_content": {"restored": True}}
        with patch.object(self.editors, "supports_tool", return_value=True):
            for fail in (False, True):
                shot = RuntimeError("camera error") if fail else {"content": []}
                with patch.object(self.editors, "call_tool", side_effect=[prep, shot, restore]) as call:
                    if fail:
                        with self.assertRaises(ToolError):
                            await server.call_tool("unity_call_tool", params)
                    else:
                        await server.call_tool("unity_call_tool", params)
                    prepare, camera, reset = call.await_args_list
                    self.assertIn("bool tryOverlayCapture = false;", prepare.args[1]["code"])
                    self.assertEqual(camera.args, ("manage_camera", {**pose, "max_resolution": 1280}))
                    self.assertGreater(camera.kwargs["max_binary_chars"], 64000)
                    self.assertIn("int origIdx = 3;", reset.args[1]["code"])

    async def test_query_and_search_scope(self):
        self.assertIsNone(unity_view("execute_code", {"code": "return Camera.main.transform.position;"}))
        self.assertIsNone(unity_view("manage_camera", {"action": "screenshot_multiview"}))
        await self.mcp.call_tool("run_code", {"code": "search_text('test', glob='code_mode.py')"})
        entry = json.loads(self.log.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(entry["targets"]["search_path"], ["code_mode.py"])

    def test_pixel_comparison_threshold_bounds_and_resolution(self):
        def frame(value, size=(4, 5)):
            img = Image.new("RGB", size)
            img.putpixel((1, 2), (0, value, 0))
            buf = BytesIO()
            img.save(buf, format="PNG")
            return ImageContent(type="image", mimeType="image/png", data=base64.b64encode(buf.getvalue()).decode())

        self.assertEqual(compare_frames(frame(0), frame(255)), {
            "identical_bytes": False, "changed_percent": 5.0, "bounds_xyxy": [1, 2, 2, 3], "frame_size": [4, 5],
        })
        self.assertEqual(compare_frames(frame(0), frame(15))["changed_percent"], 0.0)
        self.assertTrue(compare_frames(frame(0), frame(0, (5, 5)))["size_changed"])

    async def test_scope_project_play_mode_and_no_overwrite(self):
        code = self.script.splitlines()[1]
        for change in ({"ready": False}, {"assets": "Other/Assets"}, {"scenePath": "Assets/Other.unity"}):
            self.ws.set_scope(ProjectScope(unity_scenes=("Assets/Main.unity",)))
            with patch.dict(self.editors.scene, change), self.assertRaises(ToolError):
                await self.mcp.call_tool("run_code", {"code": code})
        self.assertEqual(self.editors.events, ["check"] * 3)
        self.ws.set_scope(ProjectScope(excluded_dirs=("Assets/Models",)))
        with self.assertRaises(ToolError):
            await self.mcp.call_tool("run_code", {"code": code})
        self.ws.set_scope(None)
        self.asset.parent.mkdir()
        self.asset.write_bytes(b"original")
        for bad in (code, code.replace("Models", ".."), code.replace("Lamp.fbx", "Lamp.glb"),
                    code.replace('["Lamp"]', '[]'), code.replace("(1,2,3)", "(1,2)")):
            with self.subTest(bad=bad), self.assertRaises(ToolError):
                await self.mcp.call_tool("run_code", {"code": bad})
        self.assertEqual(self.editors.events, ["check"] * 3)
        self.assertEqual(self.asset.read_bytes(), b"original")

    async def test_visual_failure_does_not_replay_or_hide_writes(self):
        self.editors.no_viewport = True
        response = await self.mcp.call_tool("run_code", {"code": "blender.execute_code('change')"})
        self.assertFalse(response.isError)
        self.assertTrue(response.structuredContent["result"]["executed"])
        self.assertIn("No 3D viewport", response.structuredContent["visual_checks"][0]["before_error"])
        self.assertEqual(self.editors.events, ["blender_shot", "execute_code", "blender_shot"])

    async def test_failure_stages_distinguish_published_file(self):
        self.editors.export_error = True
        error = await self.mcp.call_tool("run_code", {"code": self.script})
        self.assertTrue(error.isError)
        self.assertIn("Objects not found", error.content[0].text)
        self.assertFalse(self.asset.exists())
        self.assertNotIn("place", self.editors.events)
        self.editors.export_error = False
        self.editors.place_error = True
        error = await self.mcp.call_tool("run_code", {"code": self.script})
        self.assertTrue(error.isError)
        self.assertIn("FBX already written", error.content[0].text)
        self.assertTrue(self.asset.is_file())
        self.assertEqual(len(error.content), 5)

    async def test_readonly_dry_run_and_no_false_visual_calls(self):
        ro = self.make_server(read_only=True)
        self.assertNotIn("to_unity", ro.instructions)
        for mcp, options in ((ro, {}), (self.mcp, {"dry_run": True})):
            api = await mcp.call_tool("run_code", {"code": "api_help('blender')", **options})
            self.assertNotIn("blender.to_unity", api[0].text)
            for snippet in (self.script.splitlines()[1], "blender.execute_code('change')"):
                with self.assertRaises(ToolError):
                    await mcp.call_tool("run_code", {"code": snippet, **options})
            with self.assertRaises(ToolError):
                await mcp.call_tool("run_code", {"code": "1", "visual": "both", **options})
        await self.mcp.call_tool("run_code", {"code": "if False: blender.execute_code('change')"})
        self.assertEqual(self.editors.events, [])
        self.assertIsNone(unity_view("manage_camera", {"action": "screenshot"}))
        self.assertIsNone(unity_view("read_console", {"action": "clear"}))
        self.assertEqual(unity_view("batch_execute", {"commands": [
            {"tool": "manage_gameobject", "params": {"action": "create"}},
        ]}), "scene_view")
        self.assertEqual(unity_view("execute_code", {"code": "var t = new RectTransform();"}), "game_view")

    async def test_overlapping_calls_keep_pairs_separate(self):
        async def edit():
            return await self.mcp.call_tool("run_code", {"code": "blender.execute_code('change')"})
        await asyncio.gather(edit(), edit())
        self.assertEqual(self.editors.events, ["blender_shot", "execute_code", "blender_shot"] * 2)

    async def test_oversize_after_edit_returns_bounded_preview(self):
        reply = await run_code(self.ws, 'create_file("once.txt", "ok")\nresult = "x" * 71000')
        self.assertTrue(reply["truncated"])
        self.assertIsNone(reply["result"])
        self.assertEqual(reply["stats"]["write_ops"], 1)
        self.assertLess(len(json.dumps(reply)), 64000)
        self.assertIn("Do not repeat", reply["hint"])
        self.assertTrue((self.root / "once.txt").is_file())
