import asyncio
import base64
import json
import os
from pathlib import Path
import socket
import struct
from tempfile import TemporaryDirectory
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch
import zlib

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import activity_log
from blender_bridge import (
    DEFAULT_BLENDER_MCP_ADDR,
    BlenderBridge,
    BlenderBridgeError,
    is_blender_command_readonly,
    parse_blender_address,
    validate_blender_address,
)
from code_mode import SandboxError, run_code
from workspace import Workspace

if os.name == "nt":
    from launcher_server import LauncherApp
    from manager_service import Manager, ManagerError, Settings, Status, diff_settings


SERVER = Path(__file__).resolve().parent.parent / "server.py"
LOOPBACK = "127.0.0.1"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK, 0))
        return sock.getsockname()[1]


def _make_minimal_png(width: int = 2, height: int = 2) -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + b"\xff\x00\x00\xff" * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )


class _MockBlenderAddonServer:
    """In-process TCP JSON server matching ahujasid/mcp-for-blender add-on protocol."""

    def __init__(self, port: int | None = None) -> None:
        self.port = port or _free_port()
        self.address = f"{LOOPBACK}:{self.port}"
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._clients: list[socket.socket] = []
        self.received: list[dict[str, Any]] = []
        self.scene_objects: list[dict[str, Any]] = [
            {"name": "Cube", "type": "MESH", "location": [0.0, 0.0, 0.0]},
            {"name": "Camera", "type": "CAMERA", "location": [7.3, -6.9, 4.9]},
        ]
        self.drop_next_read = False

    def start(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((LOOPBACK, self.port))
        srv.listen(5)
        srv.settimeout(0.2)
        self._sock = srv
        self._running = True
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        for c in list(self._clients):
            try:
                c.close()
            except OSError:
                pass
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def force_close_clients(self) -> None:
        for c in list(self._clients):
            try:
                c.close()
            except OSError:
                pass

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while self._running:
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._clients.append(client)
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    def _handle_client(self, client: socket.socket) -> None:
        client.settimeout(0.3)
        buf = b""
        try:
            while self._running:
                try:
                    data = client.recv(8192)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break
                buf += data
                try:
                    cmd = json.loads(buf.decode("utf-8"))
                    buf = b""
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if self.drop_next_read:
                    self.drop_next_read = False
                    break
                self.received.append(cmd)
                reply = self._dispatch(cmd)
                raw = json.dumps(reply).encode("utf-8")
                # Split large payloads into chunks to exercise client framing
                if len(raw) > 2048:
                    mid = len(raw) // 2
                    client.sendall(raw[:mid])
                    time.sleep(0.01)
                    client.sendall(raw[mid:])
                else:
                    client.sendall(raw)
        finally:
            try:
                client.close()
            except OSError:
                pass

    def _dispatch(self, cmd: dict[str, Any]) -> dict[str, Any]:
        ctype = cmd.get("type")
        params = cmd.get("params") or {}
        if ctype == "ping":
            return {"status": "success", "result": {"pong": True}}
        if ctype == "get_addon_info":
            return {
                "status": "success",
                "result": {
                    "name": "MCP for Blender",
                    "addon_version": [1, 8],
                    "protocol_version": 14,
                    "blender_version": "5.2.0",
                },
            }
        if ctype == "get_scene_info":
            return {
                "status": "success",
                "result": {
                    "name": "Scene",
                    "object_count": len(self.scene_objects),
                    "objects": list(self.scene_objects),
                },
            }
        if ctype == "list_scene_items":
            q = str(params.get("query") or "").lower()
            limit = int(params.get("limit") or 30)
            items = [o for o in self.scene_objects if q in o["name"].lower()][:limit]
            return {"status": "success", "result": {"items": items, "total": len(items)}}
        if ctype == "get_world_state_snapshot":
            return {"status": "success", "result": {"objects": len(self.scene_objects), "selected": ["Cube"]}}
        if ctype == "get_object_info":
            name = params.get("name")
            for o in self.scene_objects:
                if o["name"] == name:
                    return {"status": "success", "result": dict(o)}
            return {"status": "error", "message": f"Object not found: {name}"}
        if ctype == "bpy_api_lookup":
            return {"status": "success", "result": {"query": params.get("query"), "matches": ["bpy.ops.mesh.primitive_cube_add"]}}
        if ctype == "describe_node_type":
            return {"status": "success", "result": {"bl_idname": params.get("bl_idname"), "inputs": ["Base Color", "Roughness"]}}
        if ctype == "execute_code":
            code = str(params.get("code") or "")
            if "RAISE_ERROR" in code:
                err_payload = json.dumps({
                    "exception_type": "NameError",
                    "message": "name 'missing_var' is not defined",
                    "traceback": "Traceback (most recent call last):\n  File \"<string>\", line 1\nNameError: name 'missing_var' is not defined",
                })
                return {"status": "error", "message": err_payload}
            if "SLEEP_SLOW" in code:
                time.sleep(1.5)
                return {"status": "success", "result": {"executed": True, "result": "slept"}}
            if "ADD_SPHERE" in code:
                self.scene_objects.append({"name": "Sphere", "type": "MESH", "location": [1.0, 2.0, 3.0]})
                return {"status": "success", "result": {"executed": True, "result": "Created Sphere\n"}}
            if "bpy.data.objects.remove(" in code:
                keep_cam = "'CAMERA'" in code
                keep_light = "'LIGHT'" in code
                before = len(self.scene_objects)
                kept = []
                for o in self.scene_objects:
                    if (keep_cam and o["type"] == "CAMERA") or (keep_light and o["type"] == "LIGHT"):
                        kept.append(o)
                self.scene_objects = kept
                payload = json.dumps({
                    "cleared": True,
                    "removed_objects": before - len(kept),
                    "remaining_objects": len(kept),
                    "purged": {"meshes": 1} if "if True:" in code else {},
                })
                return {"status": "success", "result": {"executed": True, "result": payload + "\n"}}
            if "LARGE_OUTPUT" in code:
                return {"status": "success", "result": {"executed": True, "result": "X" * 6000}}
            return {"status": "success", "result": {"executed": True, "result": f"ran:{len(code)}"}}
        if ctype == "export_scene":
            return {
                "status": "success",
                "result": {
                    "filepath": params.get("filepath"),
                    "format": params.get("format"),
                    "exported": True,
                },
            }
        if ctype == "get_viewport_screenshot":
            fp = params.get("filepath")
            if not fp:
                return {"status": "success", "result": {"error": "No filepath provided"}}
            Path(fp).write_bytes(_make_minimal_png(4, 3))
            return {
                "status": "success",
                "result": {
                    "success": True,
                    "width": 4,
                    "height": 3,
                    "filepath": fp,
                    "method": "offscreen",
                    "file": "demo.blend",
                    "scene": "Scene",
                    "scene_count": 1,
                },
            }
        return {"status": "error", "message": f"Unknown command type: {ctype}"}


class BlenderAddressValidationTests(unittest.TestCase):
    def test_valid_loopback_addresses_normalize(self):
        self.assertEqual(validate_blender_address("127.0.0.1:9876"), DEFAULT_BLENDER_MCP_ADDR)
        self.assertEqual(validate_blender_address("localhost"), "localhost:9876")
        self.assertEqual(validate_blender_address("localhost:9999"), "localhost:9999")
        self.assertEqual(validate_blender_address("[::1]:9877"), "[::1]:9877")
        self.assertEqual(validate_blender_address("tcp://127.0.0.1:9876"), "127.0.0.1:9876")
        self.assertEqual(parse_blender_address("127.0.0.1:9876"), ("127.0.0.1", 9876))

    def test_rejects_non_loopback_and_malformed_addresses(self):
        for bad in (
            "",
            "   ",
            "192.168.1.10:9876",
            "example.com:9876",
            "127.0.0.1:0",
            "127.0.0.1:70000",
            "127.0.0.1:9876/extra",
            "user:pass@127.0.0.1:9876",
            "ftp://127.0.0.1:9876",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(BlenderBridgeError):
                    validate_blender_address(bad)

    def test_readonly_command_classification(self):
        self.assertTrue(is_blender_command_readonly("ping"))
        self.assertTrue(is_blender_command_readonly("get_scene_info"))
        self.assertTrue(is_blender_command_readonly("bpy_api_lookup"))
        self.assertFalse(is_blender_command_readonly("execute_code"))
        self.assertFalse(is_blender_command_readonly("export_scene"))
        self.assertFalse(is_blender_command_readonly("set_texture"))
        self.assertFalse(is_blender_command_readonly("download_polyhaven_asset"))


class BlenderBridgeLiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mock_server = _MockBlenderAddonServer()
        cls.mock_server.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.mock_server.stop()

    def setUp(self) -> None:
        self.mock_server.received.clear()
        self.mock_server.drop_next_read = False
        self.mock_server.scene_objects = [
            {"name": "Cube", "type": "MESH", "location": [0.0, 0.0, 0.0]},
            {"name": "Camera", "type": "CAMERA", "location": [7.3, -6.9, 4.9]},
        ]

    def test_bridge_commands_chunked_payload_and_reconnect(self):
        async def _run():
            bridge = BlenderBridge(self.mock_server.address)
            try:
                pong = await bridge.ping()
                self.assertTrue(pong["pong"])

                info = await bridge.get_addon_info()
                self.assertEqual(info["protocol_version"], 14)

                # Chunked large JSON payload
                large = await bridge.execute_code("LARGE_OUTPUT")
                self.assertEqual(len(large["result"]), 6000)

                # Simulate server closing stale persistent socket; next call reconnects cleanly
                self.mock_server.drop_next_read = True
                scene = await bridge.get_scene_info()
                self.assertEqual(scene["object_count"], 2)

                # After sending an edit its outcome may be unknown. Never replay it.
                self.mock_server.drop_next_read = True
                with self.assertRaisesRegex(BlenderBridgeError, "могла выполниться"):
                    await bridge.execute_code("ADD_SPHERE")
                self.assertEqual(len(self.mock_server.scene_objects), 2)

                # Structured traceback error formatting
                with self.assertRaises(BlenderBridgeError) as ctx:
                    await bridge.execute_code("RAISE_ERROR")
                self.assertIn("NameError", str(ctx.exception))
                self.assertIn("missing_var", str(ctx.exception))

                # Viewport screenshot returns valid PNG base64
                shot = await bridge.capture_viewport_screenshot(max_size=512, image_format="png")
                self.assertEqual(shot["mime_type"], "image/png")
                self.assertEqual(shot["width"], 4)
                self.assertEqual(shot["height"], 3)
                raw_png = base64.b64decode(shot["data_base64"])
                self.assertTrue(raw_png.startswith(b"\x89PNG"))
            finally:
                await bridge.close()

        asyncio.run(_run())

    def test_code_mode_blender_namespace_caching_readonly_and_telemetry(self):
        with TemporaryDirectory(prefix="blender-cm-") as tmp:
            ws = Workspace(tmp)
            (Path(tmp) / "notes.txt").write_text("hello blender", encoding="utf-8")

            async def _run():
                bridge = BlenderBridge(self.mock_server.address)
                try:
                    sink: dict[str, Any] = {}
                    out = await run_code(
                        ws,
                        """
apis = available_apis()
p = blender.ping()
s1 = blender.scene_info()
s2 = blender.scene_info()  # cached
exec_res = blender.execute_code("ADD_SPHERE")
s3 = blender.scene_info()  # cache invalidated after write
items = blender_list_items("Sphere", 10)
obj = blender.object_info("Sphere")
lk = blender.bpy_lookup("primitive_cube")
nd = blender.describe_node("ShaderNodeBsdfPrincipled")
exp = blender.export_scene("out.glb", format="glb", object_names=["Sphere"])
txt = read_text("notes.txt")
caught = ""
try:
    blender.object_info("NoSuchObject")
except BlenderBridgeError as err:
    caught = str(err)
result = {
    "has_blender": apis["blender"],
    "pong": p["pong"],
    "before": s1["object_count"],
    "cached": s2["object_count"],
    "after": s3["object_count"],
    "exec_out": exec_res["result"].strip(),
    "found_items": len(items["items"]),
    "obj_loc": obj["location"],
    "lookup": lk["matches"][0],
    "node_inputs": nd["inputs"],
    "exported": exp["exported"],
    "file_text": txt,
    "caught": caught,
}
""",
                        blender_bridge=bridge,
                        blender_error_type=BlenderBridgeError,
                        telemetry_sink=sink,
                    )
                    res = out["result"]
                    self.assertTrue(res["has_blender"])
                    self.assertTrue(res["pong"])
                    self.assertEqual(res["before"], 2)
                    self.assertEqual(res["cached"], 2)
                    self.assertEqual(res["after"], 3)
                    self.assertEqual(res["exec_out"], "Created Sphere")
                    self.assertEqual(res["found_items"], 1)
                    self.assertEqual(res["obj_loc"], [1.0, 2.0, 3.0])
                    self.assertIn("Object not found", res["caught"])
                    self.assertEqual(res["file_text"], "hello blender")
                    # scene_info was called 3 times in script, cached once -> 10 actual bridge calls
                    self.assertEqual(out["stats"]["blender_calls"], 10)
                    self.assertGreaterEqual(sink["timings_ms"]["blender"], 0.0)
                    self.assertIn("blender:execute_code", sink["ops"])
                    self.assertIn("execute_code", sink["targets"]["blender"])

                    # Read-only mode allows read commands and blocks execute_code / export_scene
                    ro_ok = await run_code(
                        ws,
                        "result = {'ro': blender.read_only, 'cnt': blender.scene_info()['object_count']}",
                        blender_bridge=bridge,
                        blender_error_type=BlenderBridgeError,
                        read_only=True,
                    )
                    self.assertTrue(ro_ok["result"]["ro"])
                    self.assertEqual(ro_ok["result"]["cnt"], 3)

                    with self.assertRaises(SandboxError):
                        await run_code(
                            ws,
                            "blender.execute_code('print(1)')",
                            blender_bridge=bridge,
                            blender_error_type=BlenderBridgeError,
                            read_only=True,
                        )

                    # B02a intentionally retires unscoped cleanup, including the old helper import.
                    from blender_bridge import build_clear_scene_script
                    with self.assertRaisesRegex(BlenderBridgeError, "scope_required"):
                        build_clear_scene_script(keep_cameras=True, keep_lights=False, purge_orphans=True)
                    received = len(self.mock_server.received)
                    objects = [dict(item) for item in self.mock_server.scene_objects]
                    for blocked_cmd in ("blender.clear_scene(keep_cameras=True)",
                                        "blender_clear_scene(purge_orphans=False)"):
                        with self.assertRaisesRegex(SandboxError, "scope_required") as refusal:
                            await run_code(ws, blocked_cmd, blender_bridge=bridge, blender_error_type=BlenderBridgeError)
                        self.assertFalse(refusal.exception.dispatched)
                        self.assertEqual(len(self.mock_server.received), received)
                        self.assertEqual(self.mock_server.scene_objects, objects)

                    # dry_run and read_only block mutating commands including clear_scene
                    for blocked_cmd in ("blender.export_scene('test.glb')", "blender.clear_scene()"):
                        with self.assertRaises(SandboxError):
                            await run_code(
                                ws,
                                blocked_cmd,
                                blender_bridge=bridge,
                                blender_error_type=BlenderBridgeError,
                                dry_run=True,
                            )
                        with self.assertRaises(SandboxError):
                            await run_code(
                                ws,
                                blocked_cmd,
                                blender_bridge=bridge,
                                blender_error_type=BlenderBridgeError,
                                read_only=True,
                            )
                finally:
                    await bridge.close()

            asyncio.run(_run())

    def test_stdio_server_exposes_blender_code_mode_and_screenshot(self):
        with TemporaryDirectory(prefix="blender-stdio-") as tmp:
            (Path(tmp) / "README.md").write_text("# Demo", encoding="utf-8")

            async def _run():
                params = StdioServerParameters(
                    command=str(Path(__file__).resolve().parent.parent / ".venv" / "Scripts" / "python.exe"),
                    args=[
                        "-B",
                        str(SERVER),
                        "--root",
                        tmp,
                        "--code-mode",
                        "--blender-mcp-addr",
                        self.mock_server.address,
                    ],
                )
                if not Path(params.command).is_file():
                    import sys
                    params.command = sys.executable

                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        tool_names = {t.name for t in tools.tools}
                        self.assertIn("workspace_info", tool_names)
                        self.assertIn("run_code", tool_names)
                        self.assertIn("blender_screenshot", tool_names)

                        ws_res = await session.call_tool("workspace_info", {})
                        ws_data = ws_res.structuredContent or json.loads(ws_res.content[0].text)
                        self.assertEqual(ws_data["blender_mcp"]["address"], self.mock_server.address)

                        rc_res = await session.call_tool(
                            "run_code",
                            {"code": "result = {'readme': read_text('README.md'), 'scene': blender.scene_info()['name']}"},
                        )
                        rc_data = rc_res.structuredContent or json.loads(rc_res.content[0].text)
                        self.assertEqual(rc_data["result"]["readme"], "# Demo")
                        self.assertEqual(rc_data["result"]["scene"], "Scene")
                        self.assertEqual(len(rc_res.content), 1)

                        edit = await session.call_tool("run_code", {
                            "code": "blender.execute_code('ADD_SPHERE')\nblender.execute_code('ADD_SPHERE')",
                        })
                        self.assertFalse(edit.isError)
                        self.assertEqual([b.type for b in edit.content], ["text", "image", "image"])
                        self.assertEqual(edit.structuredContent["stats"]["blender_calls"], 2)
                        self.assertEqual(edit.structuredContent["visual_checks"][0]["view"], "blender")
                        self.assertEqual(json.loads(edit.content[0].text), edit.structuredContent)
                        failed = await session.call_tool("run_code", {"code": "blender.execute_code('RAISE_ERROR')"})
                        self.assertTrue(failed.isError)
                        self.assertIn("NameError", failed.content[0].text)
                        self.assertEqual(len(failed.content), 3)

                        shot_res = await session.call_tool("blender_screenshot", {"max_size": 400})
                        self.assertEqual(len(shot_res.content), 2)
                        meta = json.loads(shot_res.content[0].text)
                        self.assertEqual(meta["width"], 4)
                        self.assertEqual(shot_res.content[1].type, "image")
                        self.assertEqual(shot_res.content[1].mimeType, "image/png")

            asyncio.run(_run())


class BlenderSettingsLauncherAndLogTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows process manager required")
    def test_manager_settings_diff_validation_and_listener_parsing(self):
        with TemporaryDirectory(prefix="blender-mgr-") as directory:
            manager = Manager(profile=directory)
            base = Settings((directory,), "https://pc.example/mcp")
            with_blender = Settings((directory,), "https://pc.example/mcp", blender_address="localhost:9876")
            diff = diff_settings(base, with_blender)
            self.assertTrue(diff.blender_changed)
            self.assertEqual(diff.count, 1)

            checked = manager.validated(with_blender)
            self.assertEqual(checked.blender_address, "localhost:9876")

            manager.save(checked)
            loaded = manager.load()
            self.assertEqual(loaded.blender_address, "localhost:9876")

            with self.assertRaises(ManagerError):
                manager.validated(Settings((directory,), "https://pc.example/mcp", blender_address="192.168.1.5:9876"))

            cmd = (
                f'"C:\\Python\\python.exe" -X utf8 -B "{SERVER}" --port 8765 '
                f'--public-url "https://pc.example/mcp" --root "{directory}" '
                f'--code-mode --blender-mcp-addr "{DEFAULT_BLENDER_MCP_ADDR}"'
            )
            parsed, _ = manager._listener_settings(cmd)
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertEqual(parsed.blender_address, DEFAULT_BLENDER_MCP_ADDR)
            self.assertTrue(parsed.code_mode)

    @unittest.skipUnless(os.name == "nt", "Windows launcher server requires Manager")
    def test_launcher_draft_handles_blender_toggle(self):
        with TemporaryDirectory(prefix="blender-launcher-") as directory:
            manager = Manager(profile=directory)
            manager.save(Settings((directory,), "https://pc.example/mcp"))
            with (
                patch.object(manager, "discover_url", return_value="https://pc.example/mcp"),
                patch.object(manager, "listener", return_value=None),
                patch.object(manager, "status", return_value=Status(None, False, True, False, "")),
            ):
                app = LauncherApp(manager)
                state = app.update_draft({
                    "roots": [directory],
                    "blender_enabled": True,
                    "blender_address": "localhost:9877",
                })
                self.assertTrue(state["draft"]["blender_enabled"])
                self.assertEqual(state["draft"]["blender_address"], "localhost:9877")
                self.assertEqual(state["default_blender_address"], DEFAULT_BLENDER_MCP_ADDR)

                disabled = app.update_draft({"roots": [directory], "blender_enabled": False})
                self.assertFalse(disabled["draft"]["blender_enabled"])
                self.assertEqual(disabled["draft"]["raw_blender_address"], "")

    def test_activity_log_categorizes_and_summarizes_blender(self):
        self.assertEqual(activity_log.categorize_tool("blender_screenshot"), "blender")
        code, _ = activity_log.classify_error("BlenderBridgeError", "Blender MCP command failed")
        self.assertEqual(code, "blender_error")
        code2, _ = activity_log.classify_error("SandboxError", "Script exceeded maximum Blender MCP calls (150).")
        self.assertEqual(code2, "blender_call_limit")
        with TemporaryDirectory(prefix="blender-log-") as tmp:
            log_path = Path(tmp) / "activity.jsonl"
            logger = activity_log.ActivityLogger(log_path)
            logger.record(
                tool="run_code",
                args={"code": "blender.execute_code('print(1)')"},
                status="ok",
                duration_ms=42.0,
                result={"result": {"ok": True}, "stats": {"blender_calls": 1}},
                telemetry={
                    "stats": {"blender_calls": 1},
                    "timings_ms": {"fs": 0.0, "unity": 0.0, "blender": 38.0, "diag": 0.0, "sandbox": 4.0},
                    "ops": {"blender:execute_code": {"n": 1, "ms": 38.0, "max_ms": 38.0}},
                    "targets": {"blender": ["execute_code"]},
                },
            )
            logger.record(
                tool="blender_screenshot",
                args={"max_size": 800, "image_format": "png"},
                status="ok",
                duration_ms=55.0,
            )
            entries = activity_log.read_entries(log_path)["entries"]
            self.assertEqual(len(entries), 2)
            self.assertIn("Blender:", entries[0]["summary"])
            self.assertEqual(entries[1]["category"], "blender")
            stats = activity_log.summarize_telemetry(log_path)
            self.assertGreater(stats["timings_ms_totals"]["blender"], 0.0)


if __name__ == "__main__":
    unittest.main()
