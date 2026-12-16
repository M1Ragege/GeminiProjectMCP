import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp.server.fastmcp.exceptions import ToolError

from code_mode import run_code
from project_jobs import ProjectJobs
from project_scopes import ProjectScope
from scene_queries import camera_plan, validate
from server import create_server
from workspace import Workspace, WorkspaceError


class Editor:
    url = "http://127.0.0.1:8080/mcp"

    def __init__(self):
        self.requests = []
        self.poses = []
        self.scene = "Assets/Test.unity"

    async def supports_tool(self, name):
        return False

    async def call_tool(self, name, args, **kw):
        if name == "execute_custom_tool":
            assert args["tool_name"] == "project_files_scene"
            req = json.loads(args["parameters"]["request"])
            self.requests.append(req)
            results = []
            for q in req["queries"]:
                row = {"matched": 1, "key": q.get("key"), "objects": [{
                    "id": 17, "name": "Lamp", "bounds": {"center": [1,2,3], "size": [2,2,2]},
                    "views": [{"position": [5, 6, 7], "blocked": 0}]
                }]}
                if "links" in q:
                    row["links"] = [{"field": "lamps.Array.data[0]"}]
                results.append(row)
            return {"structured_content": {"success": True, "data": {
                "version": 1, "results": results, "scene": self.scene, "playing": False,
                "elapsedMs": .42, "indexed": 3, "rebuilt": False
            }}}
        if name == "manage_camera":
            self.poses.append(args)
            return {"content": [{"type": "image", "mime_type": "image/png",
                                 "data": base64.b64encode(b"frame" * 20000).decode()}]}
        raise AssertionError(name)


class ProjectWorkflow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "Assets").mkdir()
        self.file = self.root / "Assets" / "Light.cs"
        self.file.write_text("class Light {\n int count;\n void Add() { count++; }\n void On() { Add(); }\n}\n")
        self.manifest = {"version": 1, "systems": {"lights": ["Assets/Light.cs"]},
                         "views": {"A": {"view_position": [1,2,3], "view_target": [0,0,0]}},
                         "scenarios": {"lamp": {"scene": "Assets/Test.unity",
                            "checks": [{"key": "one", "name": "Lamp", "count": 1}],
                            "play_checks": [{"name": "Other", "count": 0}], "views": ["A"]}}}
        (self.root / "ProjectFiles.json").write_text(json.dumps(self.manifest))
        self.ws = Workspace(self.root)
        self.editor = Editor()

    def server(self, **kwargs):
        with patch("server.UnityBridge", return_value=self.editor):
            return create_server(self.ws, unity_mcp_url=self.editor.url, **kwargs)

    async def test_query_and_live_links(self):
        reply = await run_code(self.ws, 'unity.scene_query([{"name":"A"},{"parent":"A","active":False}])',
                               bridge=self.editor)
        self.assertEqual(len(reply["result"]["results"]), 2)
        self.assertEqual(reply["stats"]["unity_calls"], 1)
        reply = await run_code(self.ws, 'unity.references("Map/Light", "out", refresh=True)', bridge=self.editor)
        self.assertEqual(reply["result"]["links"][0]["field"], "lamps.Array.data[0]")
        self.assertTrue(self.editor.requests[-1]["refresh"])
        self.assertEqual(self.editor.requests[-1]["queries"][0]["path"], "Map/Light")

    async def test_check_counts_and_scope(self):
        reply = await run_code(self.ws, 'unity.check_scene([{"name":"Lamp","count":2}])', bridge=self.editor)
        self.assertFalse(reply["result"]["passed"])
        self.ws.set_scope(ProjectScope(unity_scenes=("Assets/Other.unity",)))
        with self.assertRaises(WorkspaceError):
            await run_code(self.ws, 'unity.find("Lamp")', bridge=self.editor)
        self.assertEqual(self.editor.requests[-1]["scene"], "Assets/Other.unity")

    async def test_auto_camera_and_large_frames_without_logger(self):
        server = self.server()
        result = await server.call_tool("run_code", {
            "code": "unity.capture_views(unity.camera_plan('Lamp', ['auto', 'top']))"})
        self.assertEqual([b.type for b in result.content], ["text", "image", "image"])
        self.assertNotIn("ZnJhbW", result.content[0].text)
        self.assertEqual(self.editor.poses[0]["view_position"], [5,6,7])
        self.assertEqual(self.editor.poses[1]["view_target"], [1,2,3])
        self.assertGreater(self.editor.poses[1]["view_position"][1], 2)
        with self.assertRaises(ToolError):
            await server.call_tool("run_code", {"code": "unity.capture_views([{}])"})
        self.assertEqual(len(self.editor.poses), 2)

    async def test_scenario_and_telemetry(self):
        log = self.root / "activity.jsonl"
        server = self.server(activity_log_path=log)
        result = await server.call_tool("run_code", {"code": "unity.test_scenario('lamp', capture=True)"})
        report = result.structuredContent["result"]
        self.assertTrue(report["passed"])
        self.assertEqual(report["skipped_play_checks"], 1)
        self.assertEqual(len(self.editor.poses), 1)
        entry = json.loads(log.read_text(encoding="utf8").splitlines()[-1])
        self.assertEqual(entry["scene_queries"][0]["indexed"], 3)
        self.assertEqual(entry["image"]["camera"], "camera")
        self.assertEqual(entry["image"]["capture_source"], "game_view")
        self.editor.scene = "Assets/Other.unity"
        with self.assertRaises(ToolError):
            await server.call_tool("run_code", {"code": "unity.test_scenario('lamp', capture=True)"})
        self.assertEqual(len(self.editor.poses), 1)

    async def test_context_and_map_refresh(self):
        reply = await run_code(self.ws, 'code_context("Assets/Light.cs","Add")')
        result = reply["result"]
        self.assertEqual(result["possible_calls"][0]["line"], 4)
        self.assertIn("Light.count", [x["name"] for x in result["related_declarations"]])
        self.file.write_text("class Light {\n void Switch() {}\n}\n")
        info = (await run_code(self.ws, "project_map('lights')"))["result"]["sources"]["Assets/Light.cs"]
        self.assertIn("Light.Switch", info["symbols"])
        self.assertNotEqual(result["symbol"]["sha256"], info["sha256"])

    def test_bad_queries(self):
        for q in [{"limit": 202}, {"offset": -1}, {"near": [1,2,3]}, {"fields": ["bogus"]},
                  {"id": True}, {"visible": 1}, {"near": [0,1,float("nan")], "radius": 2}, {"unknown": 2}]:
            with self.assertRaises(ValueError):
                validate([q])
        with self.assertRaises(ValueError):
            camera_plan(None, ["auto"], 1.2)

    async def test_readonly_and_dry_run(self):
        for ro in (True, False):
            m = self.server(read_only=ro, code_mode_only=True)
            for code in ("start_job('tests')", "unity.find('Lamp')", "unity.test_scenario('lamp')"):
                with self.assertRaises(ToolError):
                    await m.call_tool("run_code", {"code": code, "dry_run": not ro})
        self.assertFalse(self.editor.requests)

    async def test_start_and_retrieve_background_tests(self):
        (self.root / "run_tests.py").write_text(
            'import json, time\ntime.sleep(.1)\nprint(json.dumps({"ok":True,"total":17}))\n')
        m = self.server()
        # Drain the child before TemporaryDirectory cleanup, even on assertion failure.
        self.addAsyncCleanup(m._close_bridges)

        async def call(code):
            reply = await m.call_tool("run_code", {"code": code})
            return json.loads(reply[0].text)["result"]

        job = await call("start_job('tests', ['light'])")
        self.assertEqual(job["status"], "running")
        self.assertEqual((await call("file_info('Assets/Light.cs')"))["language"], "csharp")
        # A cold Python subprocess can take several seconds on Windows.
        async with asyncio.timeout(30):
            while True:
                reply = await call(f"job_status('{job['job_id']}')")
                if reply["status"] != "running":
                    break
                await asyncio.sleep(.1)
        self.assertEqual(reply["status"], "completed", reply)
        self.assertEqual(reply["result"]["total"], 17)
        with self.assertRaises(ToolError):
            await call("start_job('arbitrary')")

    async def test_server_discovery_and_help(self):
        (self.root / "Assets" / "Editor").mkdir()
        (self.root / "Assets" / "Editor" / "ProjectFilesScene.cs").write_text("// stub")
        m = self.server()
        info = json.loads((await m.call_tool("workspace_info", {}))[0].text)
        self.assertIn(self.root.name, info["scene_index_projects"])
        self.assertIn(self.root.name, info["mapped_projects"])
        self.assertFalse(info["build"]["reload_needed"])
        help_text = json.loads((await m.call_tool("run_code", {"code": "api_help('scene')"}))[0].text)["result"]
        self.assertIn("unity.scene_query", help_text)
        self.assertIn("unity.test_scenario", help_text)

    async def test_jobs_scoped_and_deduplicated(self):
        jobs = ProjectJobs()
        event = asyncio.Event()
        async def run(code):
            await event.wait()
            return {"result": {"ok":False}}
        first = await jobs.dispatch(self.root, "tests", None, None, run)
        with self.assertRaises(WorkspaceError):
            await jobs.dispatch(self.root, "tests", None, None, run)
        with self.assertRaises(WorkspaceError):
            await jobs.dispatch(self.root.parent, None, None, first["job_id"], run)
        event.set()
        await asyncio.sleep(0)
        state = await jobs.dispatch(self.root, None, None, first["job_id"], run)
        self.assertEqual(state["status"], "failed")
        await jobs.close()
