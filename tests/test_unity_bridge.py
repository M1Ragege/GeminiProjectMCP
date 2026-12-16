import asyncio
import base64
import json
import struct
from pathlib import Path
import secrets
import socket
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import threading
import time
from typing import Any
import unittest
from unittest.mock import AsyncMock

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.auth.provider import RefreshToken
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.auth import OAuthClientInformationFull
from mcp.types import ImageContent, TextContent
from starlette.testclient import TestClient
import uvicorn

from code_mode import SandboxError, _lint_unity_csharp6, run_code, run_unity_code
from gemini_http import GOOGLE_CALLBACKS, GeminiAuthorization, SCOPE
from server import (
    _build_game_view_prepare_csharp,
    _build_game_view_restore_csharp,
    _extract_unity_execute_result,
    create_server,
)
from unity_bridge import (
    DEFAULT_UNITY_MCP_URL,
    UnityBridge,
    UnityBridgeError,
    validate_unity_url,
)
from workspace import Workspace


SERVER = Path(__file__).resolve().parent.parent / "server.py"
LOOPBACK = "127.0.0.1"


def _url(host: str, port: int | None = None, path: str = "", scheme: str = "http") -> str:
    netloc = f"{host}:{port}" if port is not None else host
    return f"{scheme}://{netloc}{path}"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK, 0))
        return sock.getsockname()[1]


def _output(result):
    return result.structuredContent or json.loads(result.content[0].text)


class _MockUnityServer:
    """In-process FastMCP Streamable HTTP server simulating CoplayDev/unity-mcp."""

    def __init__(self, port: int | None = None, *, include_execute_code: bool = False) -> None:
        self.port = port or _free_port()
        self.url = _url(LOOPBACK, self.port, "/mcp")
        self.base_url = _url(LOOPBACK, self.port)
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.active_slow_reads = 0
        self.peak_slow_reads = 0
        self.include_execute_code = include_execute_code
        self.screenshot_events: list[tuple[str, dict[str, Any]]] = []
        self.game_view_prepare_response: dict[str, Any] = {
            "changed": False,
            "reason": "already_large",
            "width": 1366,
            "height": 768,
        }
        self.game_view_restore_response: dict[str, Any] = {"restored": True}

    def start(self) -> None:
        mcp = FastMCP("mock-unity-mcp", host=LOOPBACK, port=self.port, log_level="ERROR")

        @mcp.tool()
        def manage_gameobject(action: str, name: str = "Canvas") -> dict[str, Any]:
            """Create, inspect, or modify GameObjects in the active Unity scene."""
            return {"ok": True, "action": action, "name": name}

        @mcp.tool()
        def manage_scene(action: str = "get_active") -> dict[str, Any]:
            """Inspect or manage Unity scenes."""
            return {"ok": True, "action": action, "scene": "CarObby"}

        @mcp.tool()
        def failing_tool() -> str:
            """Always raises a ToolError to verify upstream error propagation."""
            raise ToolError("Unity compile error: missing semicolon")

        @mcp.tool()
        def image_tool() -> list:
            """Returns text plus a base64 PNG image."""
            return [
                TextContent(type="text", text="captured"),
                ImageContent(type="image", data="QUFB" * 40, mimeType="image/png"),
            ]

        @mcp.tool()
        async def slow_tool(delay: float = 1.5) -> dict[str, Any]:
            """Waits for delay seconds to test Unity Code Mode timeout enforcement."""
            await asyncio.sleep(delay)
            return {"ok": True, "delay": delay}

        @mcp.tool()
        def manage_camera(
            action: str = "screenshot",
            include_image: bool = False,
            max_resolution: int = 640,
            capture_source: str = "game_view",
            view_target: str = "",
            camera: str = "",
            batch: str = "",
            screenshot_file_name: str = "mcp_preview.png",
            output_folder: str = "Library/McpScreenshots",
        ) -> list:
            """Capture a mock Unity screenshot (supports large inline base64, disk fallback, and error simulation)."""
            self.screenshot_events.append((
                "manage_camera",
                {
                    "capture_source": capture_source,
                    "max_resolution": max_resolution,
                    "view_target": view_target,
                    "batch": batch,
                },
            ))
            if view_target == "__FAIL__":
                return [
                    TextContent(
                        type="text",
                        text=json.dumps({"success": False, "error": "No Game View open"}),
                    )
                ]
            rel_path = f"{output_folder.rstrip('/')}/{screenshot_file_name}"
            meta = {
                "success": True,
                "message": f"Screenshot captured to '{rel_path}'.",
                "data": {
                    "path": rel_path,
                    "fullPath": view_target if view_target.startswith("__DISK__:") else rel_path,
                    "camera": camera or "Main Camera",
                    "captureSource": capture_source,
                    "imageWidth": max_resolution,
                    "imageHeight": max(128, max_resolution // 2),
                    "isAsync": False,
                },
            }
            if view_target.startswith("__DISK__:"):
                meta["data"]["fullPath"] = view_target[len("__DISK__:"):]
                return [TextContent(type="text", text=json.dumps(meta))]
            # >70K chars base64 payload to verify MAX_SCREENSHOT_BINARY_CHARS bypasses the 64K default limit
            large_b64 = "QUFB" * 18_000
            blocks: list[Any] = [TextContent(type="text", text=json.dumps(meta))]
            if include_image:
                blocks.append(ImageContent(type="image", data=large_b64, mimeType="image/png"))
            return blocks

        if self.include_execute_code:
            @mcp.tool()
            def execute_code(
                action: str = "execute",
                code: str = "",
                safety_checks: bool = True,
                compiler: str = "auto",
            ) -> dict[str, Any]:
                """Simulate Unity MCP execute_code for Game View prepare/restore scripts."""
                kind = (
                    "prepare"
                    if "int minLongEdge =" in code
                    else ("restore" if "int origIdx =" in code else "other")
                )
                self.screenshot_events.append((kind, {"action": action, "code": code, "compiler": compiler}))
                payload = self.game_view_restore_response if kind == "restore" else self.game_view_prepare_response
                return {
                    "success": True,
                    "message": "Code executed successfully.",
                    "data": {
                        "result": json.dumps(payload),
                        "compiler": compiler,
                    },
                }

        @mcp.resource("mcpforunity://editor/state")
        def editor_state() -> str:
            return json.dumps({"scene": "CarObby", "isPlaying": False})

        @mcp.resource("mcpforunity://scene/{name}")
        def scene_info(name: str) -> str:
            return json.dumps({"scene": name, "objects": 12})

        @mcp.resource("mcpforunity://slow/{item_id}")
        async def slow_item(item_id: str) -> str:
            self.active_slow_reads += 1
            if self.active_slow_reads > self.peak_slow_reads:
                self.peak_slow_reads = self.active_slow_reads
            try:
                await asyncio.sleep(0.03)
                return json.dumps({"id": item_id, "ok": True})
            finally:
                self.active_slow_reads -= 1

        @mcp.resource("mcpforunity://plain/{name}")
        def plain_text(name: str) -> str:
            return f"plain:{name}"

        app = mcp.streamable_http_app()
        config = uvicorn.Config(
            app,
            host=LOOPBACK,
            port=self.port,
            log_level="error",
            access_log=False,
            timeout_graceful_shutdown=0.2,
        )
        self._server = uvicorn.Server(config)
        self._server.install_signal_handlers = lambda: None
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()

        deadline = time.monotonic() + 10.0
        while not self._server.started:
            if not self._thread.is_alive():
                raise RuntimeError("Mock Unity MCP server failed to start.")
            if time.monotonic() > deadline:
                raise TimeoutError("Timed out waiting for Mock Unity MCP server.")
            time.sleep(0.01)

    def reset_state(self) -> None:
        self.active_slow_reads = 0
        self.peak_slow_reads = 0
        self.screenshot_events.clear()
        self.game_view_prepare_response = {
            "changed": False,
            "reason": "already_large",
            "width": 1366,
            "height": 768,
        }
        self.game_view_restore_response = {"restored": True}

    def stop(self) -> None:
        srv = self._server
        thr = self._thread
        self._server = None
        self._thread = None
        if srv is not None:
            srv.should_exit = True
            srv.force_exit = True
        if thr is not None and thr.is_alive():
            thr.join(timeout=1.5)


_SHARED_MOCK_UNITY: _MockUnityServer | None = None
_SHARED_MOCK_UNITY_EXEC: _MockUnityServer | None = None


def _get_shared_mock_unity(*, include_execute_code: bool = False) -> _MockUnityServer:
    global _SHARED_MOCK_UNITY, _SHARED_MOCK_UNITY_EXEC
    if include_execute_code:
        if _SHARED_MOCK_UNITY_EXEC is None:
            srv = _MockUnityServer(include_execute_code=True)
            srv.start()
            _SHARED_MOCK_UNITY_EXEC = srv
        _SHARED_MOCK_UNITY_EXEC.reset_state()
        return _SHARED_MOCK_UNITY_EXEC
    if _SHARED_MOCK_UNITY is None:
        srv = _MockUnityServer(include_execute_code=False)
        srv.start()
        _SHARED_MOCK_UNITY = srv
    _SHARED_MOCK_UNITY.reset_state()
    return _SHARED_MOCK_UNITY


def tearDownModule() -> None:
    global _SHARED_MOCK_UNITY, _SHARED_MOCK_UNITY_EXEC
    if _SHARED_MOCK_UNITY_EXEC is not None:
        _SHARED_MOCK_UNITY_EXEC.stop()
        _SHARED_MOCK_UNITY_EXEC = None
    if _SHARED_MOCK_UNITY is not None:
        _SHARED_MOCK_UNITY.stop()
        _SHARED_MOCK_UNITY = None


class UnityUrlValidationTests(unittest.TestCase):
    def test_validate_unity_url_normalizes_and_enforces_loopback(self):
        self.assertEqual(validate_unity_url(_url(LOOPBACK, 8080)), DEFAULT_UNITY_MCP_URL)
        self.assertEqual(validate_unity_url(_url(LOOPBACK, 8080, "/")), DEFAULT_UNITY_MCP_URL)
        self.assertEqual(validate_unity_url(_url("localhost", 8080)), _url("localhost", 8080, "/mcp"))
        self.assertEqual(validate_unity_url(_url(LOOPBACK, 8080, "/custom")), _url(LOOPBACK, 8080, "/custom"))
        self.assertEqual(
            validate_unity_url(_url("unity.example", None, "/mcp", scheme="https")),
            _url("unity.example", None, "/mcp", scheme="https"),
        )
        for bad in (
            "",
            _url("192.168.1.25", 8080, "/mcp"),
            _url(LOOPBACK, 8080, "/mcp?token=1"),
            _url(LOOPBACK, 8080, "/mcp#frag"),
            _url(LOOPBACK, 8080, "/mcp", scheme="ftp"),
            "http://" + "user:pass@" + LOOPBACK + ":8080/mcp",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(UnityBridgeError):
                    validate_unity_url(bad)

    def test_serialize_structured_caps_preview_within_code_mode_output_limit(self):
        import unity_bridge as _ub
        import code_mode as _cm
        huge = {"data": {"result": "A" * (_ub.MAX_TEXT_CHARS + 5000)}}
        payload, truncated = _ub._serialize_structured(huge)
        self.assertTrue(truncated)
        self.assertTrue(payload["truncated"])
        self.assertEqual(len(payload["preview"]), _ub.MAX_STRUCTURED_PREVIEW_CHARS)
        self.assertLess(len(json.dumps(payload)), _cm.MAX_OUTPUT_CHARS)


class UnityBridgeUnitTests(unittest.IsolatedAsyncioTestCase):
    """Fast in-memory unit tests for Unity bridge/code-mode helpers (no uvicorn server startup)."""

    def setUp(self):
        directory = TemporaryDirectory(prefix="unity-bridge-unit-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "hello.txt").write_text("hi\n", encoding="utf-8")

    async def test_csharp_preflight_stops_before_edit_mode_or_screenshots(self):
        from code_nav import csharp_parser_info
        from types import SimpleNamespace

        ws = Workspace(self.root)
        bridge = SimpleNamespace(url="http://127.0.0.1:1234/mcp")
        async def must_not_dispatch(*args, **kwargs):
            self.fail("Preflight contacted Unity or requested a visual capture")

        bridge.call_tool = must_not_dispatch
        cases = [
            ('// notes\nvar hits = search_text("hello", path="Assets");', "Line 2: `search_text`"),
            ('var t = mat.HasProperty("_Base") ? mat.GetTexture("_Base") : (mat.HasProperty("_Tex") ? mat.GetTexture("_Tex") : null);\nreturn t.format;', "Line 2: `t.format`"),
            ('UnityEngine.Texture image = renderer.material.mainTexture; return image.format;', "Texture2D"),
            ('var t = mat.mainTexture;\nreturn t?.format;', "Line 2:"),
            ('return " txt="" + tmp.text.Replace("\n", "\\n") + "" fs=";', "raw Python"),
        ]
        if csharp_parser_info()["tree_sitter_available"]:
            cases.append(('// line 1\nint x = ;\nreturn x;', 'Line 2:'))
        for body, hint in cases:
            with self.subTest(body=body):
                with self.assertRaises(SandboxError) as blocked:
                    await run_code(ws, f"unity.execute_code({body!r}, ensure_edit_mode=True)",
                                   bridge=bridge, before_call=must_not_dispatch)
                self.assertIn(hint, str(blocked.exception))
                reply = await run_unity_code(ws, bridge, f"result = unity.check_code({body!r})", read_only=True)
                self.assertFalse(reply["result"]["ok"])
                self.assertIn(hint, str(reply["result"]["errors"]))
                self.assertEqual(reply["stats"]["unity_calls"], 0)

        body = 'var hero = UnityEngine.Object.FindObjectOfType<Hero>();\nreturn hero.name;'
        safe = await run_code(ws, f"result = [unity.check_code({body!r}), api_help('unity')]", bridge=bridge, dry_run=True)
        self.assertTrue(safe["result"][0]["ok"])
        self.assertIn("hero == null", safe["result"][0]["warnings"][0])
        self.assertIn("unity.check_code(", safe["result"][1])
        self.assertEqual(safe["stats"]["unity_calls"], 0)
        for valid in (
            '// search_text("word")\nvar s = @"mat.mainTexture.format ""ok"""; return s;',
            r'var s = " txt=\"" + tmp.text.Replace("\n", "\\n") + "\""; return s;',
            'var t = mat.GetTexture("_Tex") as UnityEngine.Texture2D; if (t != null) return t.format; return null;',
            'var t = (UnityEngine.Texture2D)mat.mainTexture; return t.format;',
            'var t = Wrap(mat.GetTexture("_MainTex")); return t.format;',
            'var x = GameObject.Find("x"); if (!x) return null; return x.name;',
            'System.Func<int> search_text = () => 1; return search_text();',
            'return obj.search_text("example");',
        ):
            with self.subTest(valid=valid):
                res = await run_unity_code(ws, bridge, f"result = unity_check_code({valid!r})", read_only=True)
                self.assertEqual(res["result"]["errors"], [])
                self.assertEqual(res["result"]["warnings"], [])

    async def test_csharp_preflight_checks_expressions_but_ignores_literal_text(self):
        from types import SimpleNamespace
        ws = Workspace(self.root)
        bridge = SimpleNamespace(url="http://127.0.0.1:1234/mcp")

        async def unexpected_dispatch(*args, **kwargs):
            self.fail("Invalid C# was dispatched to Unity")

        bridge.call_tool = unexpected_dispatch
        for body, expected in (
            ('var t = renderer.sharedMaterial.mainTexture;\nreturn $"format {t.format}";', "Line 2:"),
            ('return $@"hits {search_text("hero")}";', "Python MCP helper"),
            ('return mat.GetTexture("_Tex")?.format;', "Texture2D"),
            ('Texture tex; tex = mat.mainTexture; return tex.format;', "Texture2D"),
            ('return mat.mainTexture.format;', "Texture2D"),
        ):
            for compiler in ("auto", "roslyn"):
                with self.subTest(body=body, compiler=compiler):
                    with self.assertRaisesRegex(SandboxError, expected):
                        await run_code(ws, f"unity.execute_code({body!r}, compiler={compiler!r})", bridge=bridge)
        for body in (
            'return obj. /* qualified */ search_text("word");',
            'var tex = mat.mainTexture; return other. tex.format;',
            'return $"{{search_text()}} {string.Join("", names)} {{mat.mainTexture.format}}";',
            'return $@"{obj.Name} says ""search_text()""";',
            'var t = r.material.mainTexture as UnityEngine.Texture2D; return $"{t?.format}";',
            'var t = mat.mainTexture; return $"{t.name}";',
        ):
            with self.subTest(body=body):
                self.assertEqual(_lint_unity_csharp6(body), [])

    async def test_csharp_optional_reflection_batches_public_symbols_without_running_body(self):
        calls = []
        class Reflection:
            url = "http://127.0.0.1:1234/mcp"

            async def supports_tool(self, name):
                return name == "batch_execute"

            async def call_tool(self, name, arguments=None, **kwargs):
                calls.append((name, arguments))
                results = []
                for command in arguments["commands"]:
                    params = command["params"]
                    if params["action"] == "search":
                        types = [{"name": "Hero", "full_name": "Hero"}] if params["query"] == "Hero" else []
                        data = {"results": types}
                    else:
                        data = {"found": False}
                    results.append({"tool": "unity_reflect", "callSucceeded": True,
                                    "result": {"success": True, "data": data}})
                return {"structured_content": {"success": True, "data": {"results": results}}}

        body = (
            'var a = Resources.FindObjectsOfTypeAll<Hero>();\nvar b = go.GetComponent<Hero>();\n'
            'var c = go.GetComponent<HiddenType>();\nWidget.EnsureOn(rect);\n'
            'var so = new UnityEditor.SerializedObject(b);\n// Widget.Comment()\nreturn "private source";'
        )
        ws, bridge = Workspace(self.root), Reflection()
        reply = await run_unity_code(ws, bridge, f"result = unity.check_code({body!r}, verify_types=True)")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "batch_execute")
        self.assertTrue(all(c["tool"] == "unity_reflect" for c in calls[0][1]["commands"]))
        self.assertNotIn("private source", str(calls))
        report = reply["result"]
        self.assertFalse(report["ok"])
        self.assertEqual(report["symbol_queries"], 3)
        self.assertEqual(report["verified_symbols"], 1)
        self.assertIn("Line 3: Public type `HiddenType`", report["errors"][0])
        self.assertIn("Line 4: No public `Widget.EnsureOn`", report["errors"][1])
        with self.assertRaises(SandboxError):
            await run_unity_code(ws, bridge, f"unity.check_code({body!r}, verify_types=True)", read_only=True)
        bad = await run_unity_code(ws, bridge, 'unity.check_code("var h = go.GetComponent<Hero>(); return search_text();", verify_types=True)')
        self.assertFalse(bad["result"]["ok"])
        self.assertEqual(len(calls), 1)

    async def test_unity_read_resource_cache_invalidation_and_limit(self):
        import code_mode
        self.assertEqual(code_mode.MAX_UNITY_CALLS, 250)
        ws = Workspace(self.root)
        calls = {"read_resource": 0, "call_tool": 0}
        state_version = [1]

        class _StatefulBridge:
            url = "http://127.0.0.1:9999/mcp"

            async def list_tools(self, search="", include_schema=False):
                return {"tools": [], "total": 0, "matched": 0, "schemas_included": False}

            async def list_resources(self):
                return {"resources": [], "templates": []}

            async def read_resource(self, uri, include_binary=False):
                calls["read_resource"] += 1
                return {"uri": uri, "contents": [{"text": json.dumps({"ver": state_version[0]})}]}

            async def call_tool(self, name, arguments=None, timeout=60.0, include_binary=False):
                calls["call_tool"] += 1
                if name == "manage_gameobject":
                    state_version[0] += 1
                return {"tool": name, "structured_content": {"ok": True, "ver": state_version[0]}}

        script = """
r1 = unity.read_json("mcpforunity://editor/state")
r1["ver"] = 999
# Cache hit (does not call bridge, not poisoned by local mutation)
r2 = unity.read_json("mcpforunity://editor/state")
# Read-only Unity tool preserves resource cache
_ = unity.call_json("manage_scene", {"action": "get_active"})
r3 = unity.read_json("mcpforunity://editor/state")
# Explicit refresh=True bypasses cache
r4 = unity.read_json("mcpforunity://editor/state", refresh=True)
# Mutating tool invalidates resource cache automatically
_ = unity.call_json("manage_gameobject", {"action": "create", "name": "Box"})
r5 = unity.read_json("mcpforunity://editor/state")
# Clean qualname in TypeError when wrong kwarg passed
bad_kw = ""
try:
    unity.call_json("manage_scene", {}, include_binary=True)
except TypeError as exc:
    bad_kw = str(exc)
result = {"r2": r2["ver"], "r3": r3["ver"], "r4": r4["ver"], "r5": r5["ver"], "bad_kw": bad_kw}
"""
        reply = await run_unity_code(ws, _StatefulBridge(), script)
        self.assertEqual(reply["result"]["r2"], 1)
        self.assertEqual(reply["result"]["r3"], 1)
        self.assertEqual(reply["result"]["r4"], 1)
        self.assertEqual(reply["result"]["r5"], 2)
        self.assertIn("unity.call_json", reply["result"]["bad_kw"])
        self.assertNotIn("_Sandbox", reply["result"]["bad_kw"])
        # read_resource hit bridge only 3 times (initial, refresh=True, post-mutation) instead of 5
        self.assertEqual(calls["read_resource"], 3)
        self.assertEqual(calls["call_tool"], 2)
        self.assertEqual(reply["stats"]["unity_calls"], 5)

    async def test_unity_batch_forwards_to_native_batch_execute_and_readonly_cache(self):
        ws = Workspace(self.root)
        recorded_batches: list[dict[str, Any]] = []
        read_res_calls = [0]
        state_ver = [1]

        class _NativeBatchBridge:
            url = "http://127.0.0.1:9999/mcp"

            async def supports_tool(self, name: str) -> bool:
                return name == "batch_execute"

            async def list_tools(self, search="", include_schema=False):
                return {"tools": [{"name": "batch_execute"}], "total": 1, "matched": 1, "schemas_included": False}

            async def list_resources(self):
                return {"resources": [], "templates": []}

            async def read_resource(self, uri, include_binary=False):
                read_res_calls[0] += 1
                return {"uri": uri, "contents": [{"text": json.dumps({"ver": state_ver[0]})}]}

            async def call_tool(self, name, arguments=None, timeout=60.0, include_binary=False):
                args = arguments or {}
                if name == "batch_execute":
                    recorded_batches.append(args)
                    cmds = args.get("commands", [])
                    fail_fast = bool(args.get("fail_fast", False))
                    out_results = []
                    failed = 0
                    for cmd in cmds:
                        tname = cmd["tool"]
                        params = cmd.get("params") or {}
                        if tname == "failing_tool":
                            failed += 1
                            out_results.append({
                                "tool": tname,
                                "callSucceeded": False,
                                "error": "Simulated batch failure",
                            })
                            if fail_fast:
                                break
                            continue
                        if tname == "manage_gameobject":
                            state_ver[0] += 1
                        out_results.append({
                            "tool": tname,
                            "callSucceeded": True,
                            "result": {"success": True, "tool": tname, "params": params},
                        })
                    return {
                        "tool": "batch_execute",
                        "structured_content": {
                            "success": failed == 0,
                            "data": {"results": out_results},
                        },
                        "content": [],
                    }
                if name == "read_console" and args.get("action") == "clear":
                    state_ver[0] += 1
                return {"tool": name, "structured_content": {"ok": True, "tool": name, "args": args}, "content": []}

        script = """
v0 = unity.read_json("mcpforunity://editor/state")["ver"]
# New v3.4.13 read-only tools/actions keep resource_cache intact
_ = unity.call_json("manage_scene", {"action": "get_loaded_scenes"})
_ = unity.call_json("manage_prefabs", {"action": "get_hierarchy"})
_ = unity.call_json("manage_material", {"action": "get_material_info"})
_ = unity.call_json("manage_packages", {"action": "list_packages"})
_ = unity.call_json("unity_reflect", {"action": "get_type", "class_name": "Camera"})
_ = unity.call_json("read_console", {"action": "get"})
v_after_ro_calls = unity.read_json("mcpforunity://editor/state")["ver"]

# Read-only batch uses native batch_execute(parallel=True) and preserves resource_cache
ro_batch = unity.batch([
    {"name": "find_gameobjects", "arguments": {"search_term": "Task1"}, "as_json": True},
    {"name": "manage_scene", "arguments": {"action": "get_loaded_scenes"}, "as_json": True},
    ("unity_docs", {"action": "get_doc", "class_name": "Camera"}),
])
v_after_ro_batch = unity.read_json("mcpforunity://editor/state")["ver"]

# Mutating batch uses parallel=False and invalidates resource_cache
mut_batch = unity.batch([
    {"name": "manage_gameobject", "arguments": {"action": "create", "name": "A"}, "as_json": True},
    {"name": "failing_tool"},
    {"name": "manage_gameobject", "arguments": {"action": "create", "name": "B"}, "as_json": True},
], stop_on_error=False)
v_after_mut_batch = unity.read_json("mcpforunity://editor/state")["ver"]

# read_console(action="clear") invalidates resource_cache
_ = unity.call_json("read_console", {"action": "clear"})
v_after_clear = unity.read_json("mcpforunity://editor/state")["ver"]

# > 25 calls splits into 2 native batch_execute chunks (25 + 2)
chunked = unity.batch([
    {"name": "find_gameobjects", "arguments": {"search_term": f"Obj{i}"}, "as_json": True}
    for i in range(27)
])

result = {
    "vers": [v0, v_after_ro_calls, v_after_ro_batch, v_after_mut_batch, v_after_clear],
    "ro_ok": [x["ok"] for x in ro_batch],
    "ro_first_term": ro_batch[0]["result"]["params"]["search_term"],
    "ro_third_has_sc": ro_batch[2]["result"]["structured_content"]["tool"],
    "mut_ok": [x["ok"] for x in mut_batch],
    "mut_err": mut_batch[1]["error"],
    "chunked_len": len(chunked),
    "chunked_indices": [chunked[0]["index"], chunked[25]["index"], chunked[26]["index"]],
}
"""
        sink: dict[str, Any] = {}
        reply = await run_unity_code(ws, _NativeBatchBridge(), script, error_type=UnityBridgeError, telemetry_sink=sink)
        res = reply["result"]
        self.assertEqual(res["vers"], [1, 1, 1, 3, 4])
        self.assertEqual(read_res_calls[0], 3)  # initial + after mut_batch + after read_console:clear
        self.assertEqual(res["ro_ok"], [True, True, True])
        self.assertEqual(res["ro_first_term"], "Task1")
        self.assertEqual(res["ro_third_has_sc"], "unity_docs")
        self.assertEqual(res["mut_ok"], [True, False, True])
        self.assertIn("Simulated batch failure", res["mut_err"])
        self.assertEqual(res["chunked_len"], 27)
        self.assertEqual(res["chunked_indices"], [0, 25, 26])

        # Verify native batch_execute invocations: ro(3), mut(3), chunk1(25), chunk2(2)
        self.assertEqual([len(b["commands"]) for b in recorded_batches], [3, 3, 25, 2])
        self.assertTrue(recorded_batches[0]["parallel"])
        self.assertTrue(recorded_batches[0]["fail_fast"])
        self.assertFalse(recorded_batches[1]["parallel"])
        self.assertFalse(recorded_batches[1]["fail_fast"])
        self.assertTrue(recorded_batches[2]["parallel"])
        self.assertTrue(recorded_batches[3]["parallel"])
        # supports_tool probe is measured under unity timings (not leaked into sandbox)
        self.assertIn("unity:supports_tool", sink.get("ops", {}))
        self.assertIn("unity:batch_execute", sink.get("ops", {}))
        # Logical error from failing_tool inside batch_execute recorded in telemetry
        uerrs = sink.get("unity_errors", [])
        self.assertEqual(len(uerrs), 1)
        self.assertEqual(uerrs[0]["tool"], "failing_tool")

        # stop_on_error=True raises UnityBridgeError immediately from batch_execute
        with self.assertRaises(UnityBridgeError):
            await run_unity_code(
                ws,
                _NativeBatchBridge(),
                'unity.batch([{"name": "failing_tool"}, {"name": "manage_scene", "arguments": {"action": "get_active"}}], stop_on_error=True)',
                error_type=UnityBridgeError,
            )

    async def test_unity_ensure_edit_mode_read_console_unique_and_inspect_scene(self):
        from code_nav import check_csharp_syntax

        ws = Workspace(self.root)
        play_states: list[dict[str, Any]] = []
        stop_calls: list[dict[str, Any]] = []
        console_calls: list[dict[str, Any]] = []
        exec_codes: list[str] = []
        console_response: list[Any] = [
            {
                "success": True,
                "data": [
                    "NullReferenceException: Object reference not set\r\n",
                    "NullReferenceException: Object reference not set\n",
                    "NullReferenceException: Object reference not set",
                    "MissingReferenceException: Car was destroyed",
                ],
            }
        ]
        inspect_response: list[dict[str, Any]] = [
            {
                "success": True,
                "data": {
                    "result": {
                        "scene": "CarObby",
                        "parentFound": True,
                        "scanned": 120,
                        "matched": 2,
                        "truncated": False,
                        "objects": [
                            {"id": 101, "name": "Task1", "path": "CanvasGame/Task1"},
                            {"id": 102, "name": "Task2", "path": "CanvasGame/Task2"},
                        ],
                    }
                },
            }
        ]

        class _HelpersBridge:
            url = "http://127.0.0.1:9999/mcp"

            async def list_tools(self, search="", include_schema=False):
                return {"tools": [], "total": 0, "matched": 0, "schemas_included": False}

            async def list_resources(self):
                return {"resources": [], "templates": []}

            async def read_resource(self, uri, include_binary=False):
                if uri == "mcpforunity://project/info":
                    return {"uri": uri, "contents": [{"text": json.dumps({"projectRoot": str(ws.root)})}]}
                if uri == "mcpforunity://editor/state":
                    payload = play_states.pop(0) if len(play_states) > 1 else play_states[0]
                    return {"uri": uri, "contents": [{"text": json.dumps(payload)}]}
                return {"uri": uri, "contents": [{"text": "{}"}]}

            async def call_tool(self, name, arguments=None, timeout=60.0, include_binary=False):
                args = arguments or {}
                if name == "manage_editor":
                    stop_calls.append(args)
                    return {"tool": name, "structured_content": {"success": True}, "content": []}
                if name == "read_console":
                    console_calls.append(args)
                    return {"tool": name, "structured_content": console_response[0], "content": []}
                if name == "execute_code":
                    exec_codes.append(str(args.get("code") or ""))
                    return {"tool": name, "structured_content": inspect_response[0], "content": []}
                return {"tool": name, "structured_content": {"success": True}, "content": []}

        bridge = _HelpersBridge()

        # 1. ensure_edit_mode when already in Edit Mode (works even in read_only and dry_run)
        play_states[:] = [
            {
                "success": True,
                "data": {
                    "editor": {
                        "play_mode": {"is_playing": False, "is_paused": False, "is_changing": False},
                        "active_scene": {"name": "CarObby"},
                    }
                },
            }
        ]
        ro_edit = await run_unity_code(
            ws, bridge, "result = unity.ensure_edit_mode()", read_only=True, error_type=UnityBridgeError
        )
        self.assertEqual(
            ro_edit["result"],
            {"in_edit_mode": True, "was_playing": False, "stopped": False, "active_scene": "CarObby"},
        )
        dry_edit = await run_code(
            ws, "result = unity_ensure_edit_mode()", bridge=bridge, dry_run=True, error_type=UnityBridgeError
        )
        self.assertTrue(dry_edit["result"]["in_edit_mode"])
        self.assertEqual(len(stop_calls), 0)

        # 2. ensure_edit_mode when in Play Mode stops and polls until Edit Mode
        play_states[:] = [
            {"data": {"editor": {"play_mode": {"is_playing": True, "is_changing": False}, "active_scene": {"name": "CarObby"}}}},
            # Confirm Play again immediately before the single stop dispatch.
            {"data": {"editor": {"play_mode": {"is_playing": True, "is_changing": False}, "active_scene": {"name": "CarObby"}}}},
            {"data": {"editor": {"play_mode": {"is_playing": True, "is_changing": True}, "active_scene": {"name": "CarObby"}}}},
            {"data": {"editor": {"play_mode": {"is_playing": False, "is_changing": False}, "active_scene": {"name": "CarObby"}}}},
        ]
        stopped_res = await run_unity_code(
            ws, bridge, "result = unity.ensure_edit_mode(wait_seconds=2.0)", error_type=UnityBridgeError
        )
        self.assertEqual(stop_calls, [{"action": "stop"}])
        self.assertTrue(stopped_res["result"]["in_edit_mode"])
        self.assertTrue(stopped_res["result"]["was_playing"])
        self.assertTrue(stopped_res["result"]["stopped"])
        self.assertEqual(stopped_res["result"]["polls"], 2)
        self.assertEqual(stopped_res["result"]["active_scene"], "CarObby")

        # 3. ensure_edit_mode blocks stopping Play Mode in read_only and dry_run
        play_states[:] = [{"isPlaying": True, "scene": "CarObby"}]
        with self.assertRaises(SandboxError):
            await run_unity_code(ws, bridge, "unity.ensure_edit_mode()", read_only=True, error_type=UnityBridgeError)
        with self.assertRaises(SandboxError):
            await run_code(ws, "unity.ensure_edit_mode()", bridge=bridge, dry_run=True, error_type=UnityBridgeError)

        # 4. read_console_unique deduplicates string entries and dict entries with stacktraces
        cons_str = await run_unity_code(
            ws,
            bridge,
            'result = unity.read_console_unique(types=["error"], count=25, filter_text="Exception")',
            error_type=UnityBridgeError,
        )
        self.assertEqual(
            console_calls[-1],
            {"action": "get", "count": "25", "types": ["error"], "filter_text": "Exception"},
        )
        self.assertEqual(cons_str["result"]["total_raw"], 4)
        self.assertEqual(cons_str["result"]["unique_count"], 2)
        self.assertEqual(cons_str["result"]["duplicates_collapsed"], 2)
        self.assertEqual(
            cons_str["result"]["entries"],
            [
                {"message": "NullReferenceException: Object reference not set", "count": 3},
                {"message": "MissingReferenceException: Car was destroyed", "count": 1},
            ],
        )

        console_response[0] = {
            "success": True,
            "data": [
                {"type": "Error", "message": "Boom", "stackTrace": "at A.Foo()"},
                {"type": "Error", "message": "Boom", "stackTrace": "at A.Foo()"},
                {"type": "Warning", "message": "Boom", "stackTrace": "at B.Bar()"},
            ],
        }
        cons_dict = await run_unity_code(
            ws,
            bridge,
            'result = unity_read_console_unique(types="all", count=10, include_stacktrace=True)',
            error_type=UnityBridgeError,
        )
        self.assertTrue(console_calls[-1]["include_stacktrace"])
        self.assertEqual(cons_dict["result"]["unique_count"], 2)
        self.assertEqual(cons_dict["result"]["duplicates_collapsed"], 1)
        self.assertEqual(cons_dict["result"]["entries"][0]["count"], 2)
        self.assertEqual(cons_dict["result"]["entries"][0]["stacktrace"], "at A.Foo()")
        self.assertEqual(cons_dict["result"]["entries"][1]["type"], "Warning")

        # 5. inspect_scene generates valid C# 6 code (no top-level using), auto-fills components from component+fields, and unwraps result
        insp_script = """
r1 = unity.inspect_scene(
    names=["Task1", "Task2"],
    name_prefix="Task",
    parent_path='CanvasGame/Panel "Main"',
    components=["RectTransform", "Image"],
    max_objects=20,
)
r2 = unity_inspect_scene(
    component="TrainingPlayer",
    fields=["task", "arrow"],
    include_inactive=False,
)
result = {"r1": r1, "r2": r2}
"""
        insp_reply = await run_unity_code(ws, bridge, insp_script, error_type=UnityBridgeError)
        self.assertTrue(insp_reply["result"]["r1"]["success"])
        self.assertEqual(insp_reply["result"]["r1"]["matched"], 2)
        self.assertEqual(insp_reply["result"]["r1"]["objects"][0]["name"], "Task1")
        self.assertEqual(len(exec_codes), 2)

        for idx, generated_cs in enumerate(exec_codes):
            wrapped_cs = f"public class _Check_{idx} {{\npublic object Run() {{\n{generated_cs}\n}}\n}}\n"
            chk = check_csharp_syntax(wrapped_cs, f"generated_{idx}.cs")
            self.assertTrue(chk["ok"], chk)
            self.assertNotIn("\nusing ", generated_cs)

        self.assertIn('"Task1", "Task2"', exec_codes[0])
        self.assertIn(r'CanvasGame/Panel \"Main\"', exec_codes[0])
        self.assertIn('"RectTransform", "Image"', exec_codes[0])
        # Second call had component="TrainingPlayer" + fields without explicit components -> auto-populated inspectComps
        self.assertIn('var inspectComps = new string[] { "TrainingPlayer" };', exec_codes[1])
        self.assertIn('var fieldFilters = new string[] { "task", "arrow" };', exec_codes[1])
        self.assertIn("bool includeInactive = false;", exec_codes[1])

        # 5b. audit_ui generates valid C# 6 code and summarizes detected layout issues byKind
        inspect_response[0] = {
            "success": True,
            "data": {
                "result": {
                    "scene": "CarObby",
                    "canvasesFound": 1,
                    "canvases": [{"name": "CanvasGame", "path": "CanvasGame"}],
                    "auditedElements": 24,
                    "issueCount": 2,
                    "truncated": False,
                    "issues": [
                        {"kind": "out_of_bounds", "severity": "error", "resolution": "800x450", "path": "CanvasGame/Hud/Btn"},
                        {"kind": "button_overlap", "severity": "warn", "resolution": "800x450", "path": "CanvasGame/Hud/Btn"},
                    ],
                }
            },
        }
        aud_res = await run_unity_code(
            ws,
            bridge,
            'result = unity.audit_ui(root_path="CanvasGame", resolutions=[(1366, 768), (800, 450)], include_inactive=False)',
            error_type=UnityBridgeError,
        )
        self.assertTrue(aud_res["result"]["success"])
        self.assertEqual(aud_res["result"]["resolutions"], ["1366x768", "800x450"])
        self.assertEqual(aud_res["result"]["byKind"], {"out_of_bounds": 1, "button_overlap": 1})
        audit_cs = exec_codes[-1]
        wrapped_audit = f"public class _CheckAudit {{\npublic object Run() {{\n{audit_cs}\n}}\n}}\n"
        self.assertTrue(check_csharp_syntax(wrapped_audit, "audit_ui.cs")["ok"])
        self.assertIn("bool includeInactive = false;", audit_cs)
        self.assertIn("(float)System.Math.Max(2.0", audit_cs)
        self.assertIn("(float)System.Math.Max(0.0", audit_cs)
        inspect_response[0] = {"success": True, "data": {"result": {"scene": "CarObby", "objects": []}}}

        # 6. inspect_scene returns structured failure when execute_code fails logically
        inspect_response[0] = {"success": False, "error": "Compilation failed"}
        fail_insp = await run_unity_code(
            ws, bridge, 'result = unity.inspect_scene(name_prefix="Task")', error_type=UnityBridgeError
        )
        self.assertFalse(fail_insp["result"]["success"])
        self.assertIn("Compilation failed", fail_insp["result"]["error"])
        self.assertEqual(fail_insp["result"]["objects"], [])

        # 7. inspect_scene & read_console_unique are blocked in read_only and dry_run (call_tool guards)
        for blocked_script in (
            'unity.inspect_scene(name_prefix="Task")',
            'unity.read_console_unique(types=["error"])',
        ):
            with self.subTest(blocked_script=blocked_script):
                with self.assertRaises(SandboxError):
                    await run_unity_code(ws, bridge, blocked_script, read_only=True, error_type=UnityBridgeError)
                with self.assertRaises(SandboxError):
                    await run_code(ws, blocked_script, bridge=bridge, dry_run=True, error_type=UnityBridgeError)

        # 8. Input validation raises SandboxError/ValueError cleanly
        for bad_script in (
            "unity.ensure_edit_mode(wait_seconds=-1)",
            "unity.read_console_unique(count=0)",
            'unity.read_console_unique(types=["invalid_level"])',
            "unity.inspect_scene(max_objects=500)",
            "unity.inspect_scene(tree_depth=9)",
            "unity.inspect_scene(queries=[])",
            'unity.inspect_scene(queries=[{"unknown_field": 1}])',
            'unity.refresh(scope="bad_scope")',
            'unity.refresh(mode="bad_mode")',
            'unity.refresh(compile="bad_compile")',
            'unity.execute_code("   ")',
            'unity.execute_code("return 1;", compiler="bad_compiler")',
        ):
            with self.subTest(bad_script=bad_script):
                with self.assertRaises(SandboxError):
                    await run_unity_code(ws, bridge, bad_script, error_type=UnityBridgeError)

    async def test_unity_execute_code_lint_refresh_clear_console_batch_inspect_and_tool_ranking(self):
        from types import SimpleNamespace
        from code_nav import check_csharp_syntax

        ws = Workspace(self.root)
        recorded_calls: list[tuple[str, dict[str, Any]]] = []
        play_states = [
            {"data": {"editor": {"play_mode": {"is_playing": True, "is_changing": False}, "active_scene": {"name": "CarObby"}}}},
            # Confirm Play again immediately before the single stop dispatch.
            {"data": {"editor": {"play_mode": {"is_playing": True, "is_changing": False}, "active_scene": {"name": "CarObby"}}}},
            {"data": {"editor": {"play_mode": {"is_playing": False, "is_changing": False}, "active_scene": {"name": "CarObby"}}}},
        ]

        class _P0Bridge:
            url = "http://127.0.0.1:9999/mcp"

            async def list_tools(self, search="", include_schema=False):
                return {"tools": [], "total": 0, "matched": 0, "schemas_included": False}

            async def list_resources(self):
                return {"resources": [], "templates": []}

            async def read_resource(self, uri, include_binary=False):
                if uri == "mcpforunity://project/info":
                    return {"uri": uri, "contents": [{"text": json.dumps({"projectRoot": str(ws.root)})}]}
                payload = play_states.pop(0) if len(play_states) > 1 else play_states[0]
                return {"uri": uri, "contents": [{"text": json.dumps(payload)}]}

            async def call_tool(self, name, arguments=None, timeout=60.0, include_binary=False):
                args = dict(arguments or {})
                recorded_calls.append((name, args))
                if name == "execute_code" and "batchResults" in str(args.get("code", "")):
                    return {
                        "tool": name,
                        "structured_content": {
                            "success": True,
                            "data": {
                                "result": {
                                    "scene": "CarObby",
                                    "count": 2,
                                    "results": [
                                        {"key": "cam", "matched": 1, "objects": [{"name": "Main Camera"}]},
                                        {"key": "eggs", "matched": 3, "objects": [{"name": "Golden Egg"}]},
                                    ],
                                }
                            },
                        },
                        "content": [],
                    }
                return {"tool": name, "structured_content": {"success": True, "data": {"result": {"ok": True}}}, "content": []}

        bridge = _P0Bridge()

        # 1. Pre-flight C# 6 linter blocks common CodeDom errors BEFORE calling Unity
        lint_bad_cases = [
            ('using UnityEngine;\nreturn 1;', "using"),
            ('var v = new UnityEditor.Vector3(1, 2, 3);\nreturn v;', "UnityEditor.Vector3 -> UnityEngine.Vector3"),
            (
                'var sc = UnityEditor.SceneManagement.SceneManager.GetActiveScene(); return sc.name;',
                "UnityEditor.SceneManagement.SceneManager -> UnityEngine.SceneManagement.SceneManager",
            ),
            ('var t = System.Tuple.Create(1, 2);\nreturn t;', "System.Tuple"),
            ('if (int.TryParse("1", out var n)) return n;', "out var"),
            ('if (int.TryParse("1", out int n)) return n;', "out int n"),
            ('if (go.TryGetComponent(out UnityEngine.BoxCollider col)) return col;', "out UnityEngine.BoxCollider col"),
            (
                'if (TryGet(out System.Collections.Generic.Dictionary<string, System.Collections.Generic.List<int>> map)) return map;',
                "out System.Collections.Generic.Dictionary<string, System.Collections.Generic.List<int>> map",
            ),
            ('list ??= new System.Collections.Generic.List<string>(); return list;', "??="),
            ('if (obj is not null) return obj;', "is not"),
            ('if (obj is null) return 0;', "is null"),
            ('if (comp is UnityEngine.MeshRenderer mr && mr.enabled) return mr.name;', "is UnityEngine.MeshRenderer mr"),
            (
                'if (x is System.Collections.Generic.Dictionary<string, System.Collections.Generic.List<int>> d) return d;',
                "is System.Collections.Generic.Dictionary<string, System.Collections.Generic.List<int>> d",
            ),
            ('UnityEngine.Vector3 v = new(1f, 2f, 3f); return v;', "new(...)"),
            ('var label = state switch { 0 => "a", _ => "b" }; return label;', "switch"),
            ('var (a, b) = pair; return a;', "var (a, b)"),
            ('var last = items[^1]; return last;', "[^n]"),
            ('var slice = items[1..3]; return slice;', ".."),
            ('UnityEngine.Vector3 v = default; return v;', "default(Type)"),
            ('return default;', "default(Type)"),
            ('if (int.TryParse("1", out _)) return 1;', "out _"),
            ('var vt = System.ValueTuple.Create(1, 2); return vt;', "System.ValueTuple"),
            ('var list = new System.Collections.Generic.List<(string, int)>(); return list.Count;', "<(T1, T2)>"),
            ('(int a, string b) = pair; return a;', "typed tuple deconstruction"),
            ('using var sw = new System.IO.StringWriter(); return sw.ToString();', "using var"),
            ('int big = 1_000_000; return big;', "1_000_000"),
            ('if (x is > 5) return 1;', "relational pattern"),
            ('System.Func<int, int> sq = static (x) => x * x; return sq(2);', "static` lambda"),
            ('void Helper(int x) { UnityEngine.Debug.Log(x); }\nHelper(1);', "local function `void Helper"),
            ('static string Fmt(int x) => x.ToString();\nreturn Fmt(1);', "local function `string Fmt"),
            ('var go = UnityEngine.GameObject.CreatePrimitive(UnityEngine.PrimitiveType.Box); return go;', "PrimitiveType.Cube"),
            ('var c = UnityEngine.Color.orange; return c;', "UnityEngine.Color.orange"),
            ('var k = UnityEngine.KeyCode.Enter; return k;', "UnityEngine.KeyCode.Return"),
            ('var p = UnityEditor.PrimitiveType.Cube; return p;', "UnityEditor.PrimitiveType -> UnityEngine.PrimitiveType"),
            ('if (true) { return 1;', "unclosed `{`"),
            ('var x = (1 + 2)); return x;', "unexpected closing `)`"),
            ('var s = "unclosed; return s;', "unclosed string literal"),
            ('/* unclosed comment\nreturn 1;', "unclosed block comment"),
        ]
        for bad_cs, expected_hint in lint_bad_cases:
            with self.subTest(bad_cs=bad_cs):
                with self.assertRaises(SandboxError) as ctx:
                    await run_unity_code(
                        ws, bridge, f"unity.execute_code({bad_cs!r})", error_type=UnityBridgeError
                    )
                self.assertIn(expected_hint, str(ctx.exception))
        self.assertEqual(recorded_calls, [])

        # 2. Valid C# 6 and strings/comments containing lint keywords do NOT false-positive;
        #    lint=False & compiler='roslyn' bypass linter
        safe_cs = (
            "// using UnityEngine; UnityEditor.Vector3 System.Tuple out var out int x ??= is not new() switch { var (a, b) [^1] .. default;\n"
            'var msg = "using System; UnityEditor.Vector3 System.Tuple out var out int x ??= is not null new() switch { [^1] .. default;";\n'
            'var verbatim = @"Assets/../Prefabs/Car.prefab";\n'
            "int parsed; if (int.TryParse(\"1\", out parsed)) { }\n"
            "if (x is System.Collections.Generic.List<int> && y > z) { }\n"
            "var q = from c in comps where c is UnityEngine.Light select c;\n"
            "var d = default(UnityEngine.Vector3);\n"
            "switch (mode) { case 0: break; default: break; }\n"
            "var xorVal = items[a ^ b];\n"
            "UnityEditor.SceneManagement.EditorSceneManager.MarkSceneDirty(UnityEngine.SceneManagement.SceneManager.GetActiveScene());\n"
            "var p_ok = UnityEngine.PrimitiveType.Cube;\n"
            "var k_ok = UnityEngine.KeyCode.Return;\n"
            "var item1_2 = 1000;\n"
            "System.Func<int, int> sq = (x) => x * x;\n"
            "System.Func<int, bool> cb = delegate (out int v) { v = 1; return true; };\n"
            "using (var sw = new System.IO.StringWriter()) { sw.Write(msg); }\n"
            "return msg;\n"
        )
        safe_script = (
            f"r_ok = unity.execute_code({safe_cs!r}, safety_checks=False, ensure_edit_mode=True)\n"
            "r_bypass = unity_execute_code('var t = System.Tuple.Create(1, 2); return t;', lint=False)\n"
            "r_roslyn = unity.execute_code('if (int.TryParse(\"1\", out var n)) return n; return 0;', compiler='roslyn')\n"
            "r_ref = unity.refresh(scope='assets', compile=False, mode='if_dirty', wait_for_ready=False)\n"
            "r_ref_alias = unity_refresh()\n"
            "r_ref_force = unity.refresh(mode='force')\n"
            "r_clr = unity.clear_console()\n"
            "r_clr_alias = unity_clear_console()\n"
            "result = {'ok': r_ok['success'], 'bypass': r_bypass['success'], 'roslyn': r_roslyn['success'], 'ref': r_ref['success'], 'ref_force': r_ref_force['success'], 'clr': r_clr['success']}\n"
        )
        ok_reply = await run_unity_code(ws, bridge, safe_script, error_type=UnityBridgeError)
        self.assertTrue(all(ok_reply["result"].values()))
        # First call was manage_editor(stop) triggered by ensure_edit_mode=True
        self.assertEqual(recorded_calls[0], ("manage_editor", {"action": "stop"}))
        self.assertEqual(recorded_calls[1][0], "execute_code")
        self.assertEqual(recorded_calls[1][1]["action"], "execute")
        self.assertIs(recorded_calls[1][1]["safety_checks"], False)
        self.assertNotIn("compiler", recorded_calls[1][1])
        self.assertEqual(recorded_calls[3][1]["compiler"], "roslyn")
        self.assertEqual(
            recorded_calls[4],
            ("refresh_unity", {"mode": "if_dirty", "scope": "assets", "compile": "none", "wait_for_ready": False}),
        )
        self.assertEqual(
            recorded_calls[5],
            ("refresh_unity", {"mode": "if_dirty", "scope": "scripts", "compile": "request", "wait_for_ready": True}),
        )
        self.assertEqual(
            recorded_calls[6],
            ("refresh_unity", {"mode": "force", "scope": "scripts", "compile": "request", "wait_for_ready": True}),
        )
        self.assertEqual(recorded_calls[7], ("read_console", {"action": "clear"}))
        self.assertEqual(recorded_calls[8], ("read_console", {"action": "clear"}))

        # 2b. Pre-flight safety_checks blocks destructive patterns locally, auto-ensure_edit_mode triggers on SaveScene,
        #     and protection-level compilation errors include a SerializedObject/Reflection hint.
        recorded_calls.clear()
        with self.assertRaises(SandboxError) as safe_ctx:
            await run_unity_code(
                ws,
                bridge,
                "unity.execute_code('UnityEditor.AssetDatabase.DeleteAsset(\"Assets/tmp.mat\");')",
                error_type=UnityBridgeError,
            )
        self.assertIn("AssetDatabase.DeleteAsset", str(safe_ctx.exception))
        self.assertIn("safety_checks=False", str(safe_ctx.exception))
        self.assertEqual(recorded_calls, [])

        # Passing safety_checks=False allows it through
        allow_del = await run_unity_code(
            ws,
            bridge,
            "result = unity.execute_code('UnityEditor.AssetDatabase.DeleteAsset(\"Assets/tmp.mat\");', safety_checks=False)",
            error_type=UnityBridgeError,
        )
        self.assertTrue(allow_del["result"]["success"])
        self.assertEqual(recorded_calls[0][0], "execute_code")

        # Auto ensure_edit_mode on EditorSceneManager.SaveScene even when ensure_edit_mode=False
        recorded_calls.clear()
        save_res = await run_unity_code(
            ws,
            bridge,
            "result = unity.execute_code('UnityEditor.SceneManagement.EditorSceneManager.SaveScene(UnityEngine.SceneManagement.SceneManager.GetActiveScene());')",
            error_type=UnityBridgeError,
        )
        self.assertTrue(save_res["result"]["success"])
        # Edit is already confirmed. No redundant stop is permitted.
        self.assertEqual([name for name, _ in recorded_calls], ["execute_code"])

        # Protection-level compilation error gets enriched with SerializedObject/Reflection hint
        class _ProtBridge(_P0Bridge):
            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None, *, timeout: float | None = None, include_binary: bool = False) -> dict[str, Any]:
                if name == "execute_code":
                    return {
                        "tool": name,
                        "structured_content": {
                            "success": False,
                            "error": "Compilation failed",
                            "data": {
                                "errors": [
                                    "Line 9: `CarObbyTrailShopArtwork.cash' is inaccessible due to its protection level"
                                ]
                            },
                        },
                        "content": [],
                    }
                return await super().call_tool(name, arguments, timeout=timeout)

        prot_reply = await run_unity_code(
            ws,
            _ProtBridge(),
            "result = unity.execute_code('return 1;')",
            error_type=UnityBridgeError,
        )
        self.assertFalse(prot_reply["result"]["success"])
        self.assertIn("SerializedObject", prot_reply["result"].get("hint", ""))
        self.assertIn("BindingFlags.NonPublic", prot_reply["result"].get("hint", ""))

        # Missing member, NullReferenceException, and FormatException also get actionable hints; success does not
        for err_payload, expected_token in (
            (
                {
                    "success": False,
                    "error": "Compilation failed",
                    "data": {"errors": ["Line 52: Type `CarController' does not contain a definition for `FrontLeftWheel'"]},
                },
                "file_outline",
            ),
            (
                {"success": False, "error": "Runtime error: Object reference not set to an instance of an object"},
                "NullReferenceException",
            ),
            (
                {"success": False, "error": "Runtime error: Input string was not in a correct format."},
                "InvariantCulture",
            ),
        ):
            class _ErrHintBridge(_P0Bridge):
                async def call_tool(self, name, arguments=None, *, timeout=None, include_binary=False):
                    if name == "execute_code":
                        return {"tool": name, "structured_content": err_payload, "content": []}
                    return await super().call_tool(name, arguments, timeout=timeout)

            hint_reply = await run_unity_code(
                ws, _ErrHintBridge(), "result = unity.execute_code('return 1;')", error_type=UnityBridgeError
            )
            self.assertIn(expected_token, hint_reply["result"].get("hint", ""))

        class _OkNullTextBridge(_P0Bridge):
            async def call_tool(self, name, arguments=None, *, timeout=None, include_binary=False):
                if name == "execute_code":
                    return {
                        "tool": name,
                        "structured_content": {"success": True, "result": "Logged: NullReferenceException"},
                        "content": [],
                    }
                return await super().call_tool(name, arguments, timeout=timeout)

        ok_reply = await run_unity_code(
            ws, _OkNullTextBridge(), "result = unity.execute_code('return 1;')", error_type=UnityBridgeError
        )
        self.assertTrue(ok_reply["result"]["success"])
        self.assertNotIn("hint", ok_reply["result"])

        # 3. inspect_scene with tree_depth, include_materials, and batched queries generates valid C# 6 + byKey
        recorded_calls.clear()
        batch_script = """
single = unity.inspect_scene(names=["Main Camera"], tree_depth=2, include_materials=True)
batched = unity.inspect_scene(
    include_inactive=False,
    queries=[
        {"key": "cam", "names": ["Main Camera"], "components": ["Transform"], "tree_depth": 1},
        {"key": "eggs", "name_prefix": "Golden", "include_materials": True, "max_objects": 10},
    ],
)
result = {"single": single, "batched": batched}
"""
        b_reply = await run_unity_code(ws, bridge, batch_script, error_type=UnityBridgeError)
        self.assertEqual(len(recorded_calls), 2)
        single_cs = recorded_calls[0][1]["code"]
        batch_cs = recorded_calls[1][1]["code"]
        self.assertIn("int treeDepth = 2;", single_cs)
        self.assertIn("bool includeMaterials = true;", single_cs)
        for idx, cs_body in enumerate((single_cs, batch_cs)):
            wrapped = f"public class _Chk_{idx} {{\npublic object Run() {{\n{cs_body}\n}}\n}}\n"
            chk = check_csharp_syntax(wrapped, f"chk_{idx}.cs")
            self.assertTrue(chk["ok"], chk)
            self.assertNotIn("\nusing ", cs_body)
        batched_res = b_reply["result"]["batched"]
        self.assertTrue(batched_res["success"])
        self.assertEqual(batched_res["byKey"]["cam"]["matched"], 1)
        self.assertEqual(batched_res["byKey"]["eggs"]["matched"], 3)

        # 4. read_only / dry_run block execute_code, refresh, clear_console
        for blocked in (
            'unity.execute_code("return 1;")',
            'unity.refresh()',
            'unity.clear_console()',
        ):
            with self.subTest(blocked=blocked):
                with self.assertRaises(SandboxError):
                    await run_unity_code(ws, bridge, blocked, read_only=True, error_type=UnityBridgeError)
                with self.assertRaises(SandboxError):
                    await run_code(ws, blocked, bridge=bridge, dry_run=True, error_type=UnityBridgeError)

        # 5. UnityBridge.list_tools ranks exact > prefix > substring > description matches
        fake_tools = [
            SimpleNamespace(name="generate_audio", description="Generate audio and refresh asset database", inputSchema={}),
            SimpleNamespace(name="unity_refresh_all", description="Force refresh", inputSchema={}),
            SimpleNamespace(name="refresh_unity", description="Refresh Unity assets/scripts", inputSchema={}),
            SimpleNamespace(name="refresh", description="Exact refresh tool", inputSchema={}),
        ]

        class _FakeSession:
            async def list_tools(self, cursor=None):
                return SimpleNamespace(tools=fake_tools, nextCursor=None)

        ub = UnityBridge("http://127.0.0.1:9999/mcp")

        async def _fake_run(_action, op):
            return await op(_FakeSession())

        ub._run_with_reconnect = _fake_run  # type: ignore[method-assign]
        ranked = await ub.list_tools(search="refresh")
        self.assertEqual(
            [t["name"] for t in ranked["tools"]],
            ["refresh", "refresh_unity", "unity_refresh_all", "generate_audio"],
        )

    async def test_catalog_caches_pages_for_search_and_supports_explicit_refresh(self):
        bridge = UnityBridge(DEFAULT_UNITY_MCP_URL)
        calls = []

        async def page(cursor=None):
            calls.append(cursor)
            tool = SimpleNamespace(name="manage_camera" if cursor else "batch_execute",
                                   description="", inputSchema={"properties": {}})
            return SimpleNamespace(tools=[tool], nextCursor=None if cursor else "p2")

        session = SimpleNamespace(list_tools=page)
        bridge._ensure_connected_locked = AsyncMock(return_value=session)
        self.assertTrue(await bridge.supports_tool("batch_execute"))
        first = await bridge.list_tools("manage_camera")
        first["tools"][0]["input_schema"]["properties"]["bogus"] = {}
        other = await bridge.list_tools("camera")
        self.assertEqual(other["tools"][0]["input_schema"]["properties"], {})
        self.assertEqual(calls, [None, "p2"])
        await run_unity_code(Workspace(self.root), bridge, "unity.list_tools('camera', refresh=True)")
        self.assertEqual(calls, [None, "p2"] * 2)
        await bridge.list_tools()
        self.assertEqual(calls, [None, "p2"] * 3)

    async def test_transport_retries_only_reads_and_never_replays_uncertain_batch(self):
        bridge = UnityBridge(DEFAULT_UNITY_MCP_URL)
        rpc = AsyncMock(side_effect=ConnectionResetError("response lost"))
        session = SimpleNamespace(call_tool=rpc)
        bridge._ensure_connected_locked = AsyncMock(return_value=session)
        with self.assertRaisesRegex(UnityBridgeError, "may have run"):
            await bridge.call_tool("manage_gameobject", {"action": "create"})
        self.assertEqual(rpc.await_count, 1)
        with self.assertRaises(UnityBridgeError):
            await bridge.call_tool("manage_scene", {"action": "get_active"})
        self.assertEqual(rpc.await_count, 3)
        bridge.supports_tool = AsyncMock(return_value=True)
        bridge.call_tool = AsyncMock(return_value={"content": [{"type": "text", "text": "lost result"}]})
        with self.assertRaisesRegex(UnityBridgeError, "may have run"):
            await run_unity_code(
                Workspace(self.root), bridge,
                'unity.batch([("manage_gameobject", {"action":"create"})] * 2)',
                error_type=UnityBridgeError,
            )
        self.assertEqual(bridge.call_tool.await_count, 1)
        self.assertEqual(bridge.call_tool.await_args.args[0], "batch_execute")

    async def test_unity_ensure_edit_mode_caching_and_invalidation(self):
        ws = Workspace(self.root)
        state_reads: list[str] = []
        tool_calls: list[tuple[str, dict[str, Any]]] = []
        current_state: list[dict[str, Any]] = [
            {"data": {"editor": {"play_mode": {"is_playing": False, "is_changing": False}, "active_scene": {"name": "CarObby"}}}},
        ]

        class _CacheBridge:
            url = "http://127.0.0.1:9999/mcp"

            async def list_tools(self, search="", include_schema=False):
                return {"tools": [], "total": 0, "matched": 0, "schemas_included": False}

            async def supports_tool(self, name):
                return name == "batch_execute"

            async def list_resources(self):
                return {"resources": [], "templates": []}

            async def read_resource(self, uri, include_binary=False):
                if uri == "mcpforunity://project/info":
                    return {"uri": uri, "contents": [{"text": json.dumps({"projectRoot": str(ws.root)})}]}
                state_reads.append(uri)
                payload = current_state.pop(0) if len(current_state) > 1 else current_state[0]
                return {"uri": uri, "contents": [{"text": json.dumps(payload)}]}

            async def call_tool(self, name, arguments=None, timeout=60.0, include_binary=False):
                args = dict(arguments or {})
                tool_calls.append((name, args))
                if name == "manage_editor" and args.get("action") == "play":
                    scene = current_state[0]["data"]["editor"]["active_scene"]["name"]
                    current_state[:] = [
                        {"data": {"editor": {"play_mode": {"is_playing": True, "is_changing": False}, "active_scene": {"name": scene}}}},
                    ]
                elif name == "manage_editor" and args.get("action") == "stop":
                    was_playing = current_state[0]["data"]["editor"]["play_mode"]["is_playing"]
                    scene = current_state[0]["data"]["editor"]["active_scene"]["name"]
                    current_state[:] = [
                        {"data": {"editor": {"play_mode": {"is_playing": False, "is_changing": False}, "active_scene": {"name": scene}}}},
                    ]
                    msg = "Exited play mode." if was_playing else "Already stopped (not in play mode)."
                    return {"tool": name, "structured_content": {"success": True, "message": msg, "data": None}, "content": []}
                elif name == "manage_scene" and args.get("action") == "load":
                    current_state[:] = [
                        {"data": {"editor": {"play_mode": {"is_playing": False, "is_changing": False}, "active_scene": {"name": args.get("name", "Garage")}}}},
                    ]
                elif name == "batch_execute":
                    cmds = args.get("commands") or []
                    results = []
                    for c in cmds:
                        if c.get("tool") == "manage_editor" and (c.get("params") or {}).get("action") == "play":
                            current_state[:] = [
                                {"data": {"editor": {"play_mode": {"is_playing": True, "is_changing": False}, "active_scene": {"name": "Garage"}}}},
                            ]
                        results.append({"callSucceeded": True, "result": {"success": True}})
                    return {"tool": name, "structured_content": {"success": True, "data": {"results": results}}, "content": []}
                return {"tool": name, "structured_content": {"success": True, "data": {"result": {"ok": True}}}, "content": []}

        bridge = _CacheBridge()

        script = """
e1 = unity.ensure_edit_mode()
e2 = unity.ensure_edit_mode()
# Arbitrary code invalidates the advisory cache; it cannot authorize a later body.
unity.execute_code("var a = 1; return a;", ensure_edit_mode=True)
unity.clear_console()
e3 = unity.ensure_edit_mode()
# refresh=True forces a live state read.
e4 = unity.ensure_edit_mode(refresh=True)
# Entering Play Mode invalidates cache; only one stop is allowed.
unity.call_json("manage_editor", {"action": "play"})
e5 = unity.ensure_edit_mode()
# After stopping Play Mode, cache is warm again
e6 = unity.ensure_edit_mode()
# Scene load invalidates cache -> include_scene=True reads editor/state and picks up new scene name
unity.call_json("manage_scene", {"action": "load", "name": "Garage"})
e7 = unity.ensure_edit_mode(include_scene=True)
e7_cached = unity.ensure_edit_mode(include_scene=True)
# execute_code touching isPlaying invalidates cache
unity.execute_code("var p = UnityEditor.EditorApplication.isPlaying; return p;")
e8 = unity.ensure_edit_mode()
# batch_execute (>=2 items) with manage_editor(play) invalidates cache too
unity.batch([
    {"name": "read_console", "arguments": {"action": "clear"}},
    {"name": "manage_editor", "arguments": {"action": "play"}},
])
e9 = unity.ensure_edit_mode()
result = {"e1": e1, "e2": e2, "e3": e3, "e4": e4, "e5": e5, "e6": e6, "e7": e7, "e7_cached": e7_cached, "e8": e8, "e9": e9}
"""
        out = await run_unity_code(ws, bridge, script, error_type=UnityBridgeError)
        res = out["result"]

        self.assertTrue(res["e1"]["in_edit_mode"])
        self.assertNotIn("cached", res["e1"])
        self.assertTrue(res["e2"].get("cached"))
        self.assertNotIn("cached", res["e3"])
        self.assertNotIn("cached", res["e4"])
        self.assertTrue(res["e5"]["was_playing"])
        self.assertTrue(res["e5"]["stopped"])
        self.assertTrue(res["e6"].get("cached"))
        self.assertNotIn("cached", res["e7"])
        self.assertEqual(res["e7"]["active_scene"], "Garage")
        self.assertTrue(res["e7_cached"].get("cached"))
        self.assertEqual(res["e7_cached"]["active_scene"], "Garage")
        self.assertNotIn("cached", res["e8"])
        self.assertTrue(res["e9"]["was_playing"])
        self.assertTrue(res["e9"]["stopped"])

        # Each stop also needs one fresh pre-dispatch state read in addition to the poll.
        self.assertIn("batch_execute", [name for name, _ in tool_calls])
        self.assertEqual(state_reads, ["mcpforunity://editor/state"] * 13)
        stop_calls = [args for name, args in tool_calls if name == "manage_editor" and args.get("action") == "stop"]
        self.assertEqual(stop_calls, [{"action": "stop"}] * 2)  # e5 and e9 only

        with self.assertRaises(SandboxError):
            await run_unity_code(ws, bridge, 'unity.ensure_edit_mode(refresh="yes")', error_type=UnityBridgeError)
        with self.assertRaises(SandboxError):
            await run_unity_code(ws, bridge, 'unity.ensure_edit_mode(include_scene="yes")', error_type=UnityBridgeError)

    async def test_unity_ensure_edit_mode_cross_call_cache_ttl_and_invalidation(self):
        from types import SimpleNamespace
        from mcp.types import TextResourceContents
        from pydantic import AnyUrl

        ws = Workspace(self.root)
        state_reads: list[str] = []
        stop_calls: list[dict[str, Any]] = []
        current_state: dict[str, Any] = {
            "data": {"editor": {"play_mode": {"is_playing": False, "is_changing": False}, "active_scene": {"name": "CarObby"}}}
        }

        class _FakeSession:
            async def read_resource(self, uri):
                uri_str = str(uri)
                if uri_str == "mcpforunity://project/info":
                    value = {"projectRoot": str(ws.root)}
                else:
                    state_reads.append(uri_str)
                    value = current_state
                return SimpleNamespace(
                    contents=[
                        TextResourceContents(
                            uri=AnyUrl(uri_str),
                            text=json.dumps(value),
                            mimeType="application/json",
                        )
                    ]
                )

            async def call_tool(self, name, arguments=None, read_timeout_seconds=None):
                args = dict(arguments or {})
                if name == "manage_editor" and args.get("action") == "play":
                    current_state["data"]["editor"]["play_mode"]["is_playing"] = True
                elif name == "manage_editor" and args.get("action") == "stop":
                    stop_calls.append(args)
                    was_playing = current_state["data"]["editor"]["play_mode"]["is_playing"]
                    current_state["data"]["editor"]["play_mode"]["is_playing"] = False
                    msg = "Exited play mode." if was_playing else "Already stopped (not in play mode)."
                    payload = {"success": True, "message": msg, "data": None}
                    return SimpleNamespace(
                        isError=False,
                        content=[TextContent(type="text", text=json.dumps(payload))],
                        structuredContent=payload,
                    )
                elif name == "manage_scene" and args.get("action") == "load":
                    current_state["data"]["editor"]["active_scene"]["name"] = args.get("name", "Garage")
                return SimpleNamespace(
                    isError=False,
                    content=[TextContent(type="text", text=json.dumps({"success": True, "data": {"result": {"ok": True}}}))],
                    structuredContent={"success": True, "data": {"result": {"ok": True}}},
                )

        def _make_bridge(ttl: float) -> UnityBridge:
            b = UnityBridge("http://127.0.0.1:9999/mcp", edit_mode_cache_ttl=ttl, session_retry_delays=(0.01,))
            fake_session = _FakeSession()

            async def _fake_run(_action, op, **kwargs):
                return await op(fake_session)

            b._run_with_reconnect = _fake_run  # type: ignore[method-assign]
            b._run_read_with_reconnect = _fake_run  # type: ignore[method-assign]
            return b

        bridge = _make_bridge(ttl=5.0)

        # Call 1 populates bridge-level Edit Mode cache from one fresh editor/state read
        r1 = await run_unity_code(ws, bridge, "result = unity.ensure_edit_mode()", error_type=UnityBridgeError)
        self.assertTrue(r1["result"]["in_edit_mode"])
        self.assertNotIn("cached", r1["result"])
        self.assertEqual(len(stop_calls), 0)
        self.assertEqual(len(state_reads), 1)

        # Call 2 (separate run_unity_code!) hits cross-call cache with 0 RPCs
        r2 = await run_unity_code(ws, bridge, "result = unity.ensure_edit_mode()", error_type=UnityBridgeError)
        self.assertTrue(r2["result"].get("cached"))
        self.assertEqual(len(stop_calls), 0)
        self.assertEqual(len(state_reads), 1)

        # Call 2b: include_scene=True reuses the already observed active_scene
        r2_scene = await run_unity_code(
            ws, bridge, "result = unity.ensure_edit_mode(include_scene=True)", error_type=UnityBridgeError
        )
        self.assertEqual(r2_scene["result"]["active_scene"], "CarObby")
        self.assertTrue(r2_scene["result"]["cached"])
        self.assertEqual(len(state_reads), 1)

        # Call 2c: subsequent include_scene=True hits cross-call cache with active_scene populated
        r2_scene_cached = await run_unity_code(
            ws, bridge, "result = unity.ensure_edit_mode(include_scene=True)", error_type=UnityBridgeError
        )
        self.assertTrue(r2_scene_cached["result"].get("cached"))
        self.assertEqual(r2_scene_cached["result"]["active_scene"], "CarObby")
        self.assertEqual(len(state_reads), 1)

        # Call 3: protected execute_code must revalidate despite a warm cache
        r3 = await run_unity_code(
            ws, bridge, 'result = unity.execute_code("return 1;", ensure_edit_mode=True)', error_type=UnityBridgeError
        )
        self.assertTrue(r3["result"]["success"])
        self.assertEqual(len(stop_calls), 0)
        self.assertEqual(len(state_reads), 3)

        # Call 4: unity.refresh() invalidates bridge cache -> next run observes the editor directly
        await run_unity_code(ws, bridge, "result = unity.refresh()", error_type=UnityBridgeError)
        self.assertIsNone(bridge.get_edit_mode_cache())
        r4 = await run_unity_code(ws, bridge, "result = unity.ensure_edit_mode()", error_type=UnityBridgeError)
        self.assertNotIn("cached", r4["result"])
        self.assertEqual(len(stop_calls), 0)
        self.assertEqual(len(state_reads), 6)  # refresh: initial context + pre-dispatch confirmation

        # Call 5: manage_editor(play) invalidates bridge cache -> next run stops once and confirms via a state read
        await run_unity_code(ws, bridge, 'result = unity.call_json("manage_editor", {"action": "play"})', error_type=UnityBridgeError)
        self.assertIsNone(bridge.get_edit_mode_cache())
        r5 = await run_unity_code(ws, bridge, "result = unity.ensure_edit_mode(wait_seconds=2.0)", error_type=UnityBridgeError)
        self.assertTrue(r5["result"]["was_playing"])
        self.assertTrue(r5["result"]["stopped"])
        self.assertEqual(r5["result"]["polls"], 1)
        self.assertEqual(len(stop_calls), 1)
        self.assertEqual(len(state_reads), 9)  # initial + stop guard + poll

        # Call 6: manage_scene(load) invalidates bridge cache -> include_scene=True picks up new scene name
        await run_unity_code(
            ws, bridge, 'result = unity.call_json("manage_scene", {"action": "load", "name": "Garage"})', error_type=UnityBridgeError
        )
        self.assertIsNone(bridge.get_edit_mode_cache())
        r6 = await run_unity_code(
            ws, bridge, "result = unity.ensure_edit_mode(include_scene=True)", error_type=UnityBridgeError
        )
        self.assertEqual(r6["result"]["active_scene"], "Garage")
        self.assertNotIn("cached", r6["result"])
        self.assertEqual(len(state_reads), 10)

        # Call 7: disconnect invalidates bridge cache
        await bridge._disconnect_locked()
        self.assertIsNone(bridge.get_edit_mode_cache())
        r7 = await run_unity_code(ws, bridge, "result = unity.ensure_edit_mode()", error_type=UnityBridgeError)
        self.assertNotIn("cached", r7["result"])
        self.assertEqual(len(stop_calls), 1)

        # Call 8: TTL expiration forces a fresh check
        short_bridge = _make_bridge(ttl=0.03)
        stops_before_ttl = len(stop_calls)
        reads_before_ttl = len(state_reads)
        await run_unity_code(ws, short_bridge, "result = unity.ensure_edit_mode()", error_type=UnityBridgeError)
        self.assertEqual(len(stop_calls), stops_before_ttl)
        self.assertEqual(len(state_reads), reads_before_ttl + 1)
        await asyncio.sleep(0.05)
        self.assertIsNone(short_bridge.get_edit_mode_cache())
        r_after_ttl = await run_unity_code(ws, short_bridge, "result = unity.ensure_edit_mode()", error_type=UnityBridgeError)
        self.assertNotIn("cached", r_after_ttl["result"])
        self.assertEqual(len(stop_calls), stops_before_ttl)
        self.assertEqual(len(state_reads), reads_before_ttl + 2)

    async def test_unity_ensure_edit_mode_polls_state_without_repeating_stop(self):
        ws = Workspace(self.root)
        resource_reads = []
        stop_calls = []
        states = iter(((True, False), (True, False), (True, True), (False, False)))

        class _PollBridge:
            url = "http://127.0.0.1:9999/mcp"

            async def read_resource(self, uri, include_binary=False):
                resource_reads.append(uri)
                if uri == "mcpforunity://project/info":
                    value = {"projectRoot": str(ws.root)}
                else:
                    playing, changing = next(states)
                    value = {"scene": "Fixture", "isPlaying": playing, "isChanging": changing}
                return {"uri": uri, "contents": [{"text": json.dumps(value)}]}

            async def call_tool(self, name, arguments=None, **kwargs):
                stop_calls.append((name, arguments))
                payload = {"success": True, "message": "Exited play mode."}
                return {"tool": name, "structured_content": payload, "content": []}

        reply = await run_unity_code(
            ws, _PollBridge(), "result = unity.ensure_edit_mode(wait_seconds=2.0)", error_type=UnityBridgeError,
        )
        res = reply["result"]
        self.assertTrue(res["in_edit_mode"])
        self.assertTrue(res["was_playing"])
        self.assertTrue(res["stopped"])
        self.assertEqual(res["polls"], 2)
        self.assertEqual(stop_calls, [("manage_editor", {"action": "stop"})])
        self.assertEqual(resource_reads.count("mcpforunity://editor/state"), 4)
        self.assertEqual(resource_reads.count("mcpforunity://project/info"), 2)

    async def test_unity_bridge_session_not_ready_auto_retry(self):
        from types import SimpleNamespace
        from mcp.types import TextResourceContents
        from pydantic import AnyUrl

        tool_attempts: list[tuple[str, dict[str, Any]]] = []
        resource_attempts: list[str] = []
        tool_script: list[Any] = []
        resource_script: list[Any] = []

        class _RetrySession:
            async def call_tool(self, name, arguments=None, read_timeout_seconds=None):
                tool_attempts.append((name, dict(arguments or {})))
                nxt = tool_script.pop(0)
                return nxt

            async def read_resource(self, uri):
                uri_str = str(uri)
                resource_attempts.append(uri_str)
                nxt = resource_script.pop(0)
                return SimpleNamespace(
                    contents=[
                        TextResourceContents(
                            uri=AnyUrl(uri_str),
                            text=json.dumps(nxt),
                            mimeType="application/json",
                        )
                    ]
                )

        bridge = UnityBridge("http://127.0.0.1:9999/mcp", session_retry_delays=(0.01, 0.01, 0.01))
        session = _RetrySession()

        async def _fake_run(_action, op, **kwargs):
            return await op(session)

        bridge._run_with_reconnect = _fake_run  # type: ignore[method-assign]
        bridge._run_read_with_reconnect = _fake_run  # type: ignore[method-assign]

        def _tool_reply(payload: dict[str, Any], *, is_error: bool = False):
            return SimpleNamespace(
                isError=is_error,
                content=[TextContent(type="text", text=json.dumps(payload))],
                structuredContent=payload,
            )

        # 1. Transient JSON "Unity session not ready (ping not answered)" retries until success
        tool_attempts.clear()
        tool_script[:] = [
            _tool_reply({"success": False, "message": "Unity session not ready for 'read_console' (ping not answered); please retry"}),
            _tool_reply({"success": False, "message": "Domain reload in progress, please retry"}),
            _tool_reply({"success": True, "data": [{"message": "Clean compile"}]}),
        ]
        res1 = await bridge.call_tool("read_console", {"action": "get"})
        self.assertTrue(res1["structured_content"]["success"])
        self.assertEqual(len(tool_attempts), 3)

        # 2. Transient isError=True (UnityBridgeError) retries until success
        tool_attempts.clear()
        tool_script[:] = [
            SimpleNamespace(
                isError=True,
                content=[TextContent(type="text", text="Unity session not ready for 'read_console' (ping not answered); please retry")],
                structuredContent=None,
            ),
            _tool_reply({"success": True, "data": []}),
        ]
        res2 = await bridge.call_tool("read_console", {"action": "get"})
        self.assertTrue(res2["structured_content"]["success"])
        self.assertEqual(len(tool_attempts), 2)

        # 3. read_resource retries on transient "Compilation in progress, please retry"
        resource_attempts.clear()
        resource_script[:] = [
            {"success": False, "error": "Compilation in progress, please retry"},
            {"success": True, "data": {"editor": {"play_mode": {"is_playing": False}}}},
        ]
        res3 = await bridge.read_resource("mcpforunity://editor/state")
        parsed3 = json.loads(res3["contents"][0]["text"])
        self.assertTrue(parsed3["success"])
        self.assertEqual(len(resource_attempts), 2)

        # 4. Non-transient logical error (Compilation failed) does NOT retry
        tool_attempts.clear()
        tool_script[:] = [
            _tool_reply({"success": False, "error": "Compilation failed"}),
            _tool_reply({"success": True}),
        ]
        res4 = await bridge.call_tool("execute_code", {"action": "execute", "code": "bad"})
        self.assertFalse(res4["structured_content"]["success"])
        self.assertEqual(len(tool_attempts), 1)

        # 5. Non-transient isError=True does NOT retry
        tool_attempts.clear()
        tool_script[:] = [
            SimpleNamespace(
                isError=True,
                content=[TextContent(type="text", text="Syntax error at line 1")],
                structuredContent=None,
            ),
            _tool_reply({"success": True}),
        ]
        with self.assertRaises(UnityBridgeError) as ctx:
            await bridge.call_tool("execute_code", {"action": "execute", "code": "bad"})
        self.assertIn("Syntax error", str(ctx.exception))
        self.assertEqual(len(tool_attempts), 1)

        # 6. Exhausting retries returns last not-ready payload cleanly after 1 + len(delays) attempts
        tool_attempts.clear()
        tool_script[:] = [
            _tool_reply({"success": False, "message": "Unity session not ready (ping not answered); please retry"})
            for _ in range(4)
        ]
        res6 = await bridge.call_tool("read_console", {"action": "get"})
        self.assertFalse(res6["structured_content"]["success"])
        self.assertEqual(len(tool_attempts), 4)

    async def test_unreachable_unity_server_returns_clear_error(self):
        dead_port = _free_port()
        bridge = UnityBridge(_url(LOOPBACK, dead_port, "/mcp"), connect_timeout=0.35)
        self.addAsyncCleanup(bridge.close)
        with self.assertRaises(UnityBridgeError) as ctx:
            await bridge.list_tools()
        self.assertIn("Unity MCP", str(ctx.exception))

    class _RefreshFixture:
        """Synthetic v1 evidence for these tests only; no active editor or network."""
        url = "http://127.0.0.1:9999/mcp"

        def __init__(self, ws, calls, samples):
            self.ws, self.calls, self.samples = ws, calls, samples
            self.build = 0
            self.verified = True

        async def read_resource(self, uri, include_binary=False):
            if uri == "mcpforunity://project/info":
                value = {"projectRoot": str(self.ws.root)}
            elif uri == "mcpforunity://editor/state":
                value = {"isPlaying": False, "scene": "Fixture"}
            else:
                raise AssertionError(uri)
            value["instance_id"] = "fixture"
            return {"uri": uri, "contents": [{"text": json.dumps(value)}]}

        async def call_tool(self, name, arguments=None, timeout=60.0, include_binary=False):
            args = dict(arguments or {})
            self.calls.append((name, args))
            value = {"success": True}
            if name == "refresh_unity":
                self.build += 1
                data = {"ready": True}
                if self.verified and args["compile"] == "request":
                    state = "failed" if self.samples and any(
                        isinstance(entry, dict) and entry.get("type") == "Error" for entry in self.samples[0]
                    ) else "passed"
                    data.update(refresh_id=f"r{self.build}", compilation={
                        "version": 1, "id": f"c{self.build}", "refresh_id": f"r{self.build}",
                        "state": state, "instance_id": "fixture",
                    })
                value["data"] = data
            elif name == "read_console" and args["action"] == "get":
                value.update(data=self.samples.pop(0) if self.samples else [], compilation_id=f"c{self.build}")
            elif name != "read_console" or args["action"] != "clear":
                raise AssertionError((name, args))
            return {"tool": name, "structured_content": value, "content": []}

    async def test_unity_refresh_and_check_helper_and_assets_no_compile(self):
        ws = Workspace(self.root)
        calls: list[tuple[str, dict[str, Any]]] = []
        console_errors: list[list[dict[str, Any]]] = [
            [{"type": "Error", "message": "CS0246: Foo", "stackTrace": "at Bar.cs:1"}],
            [],
        ]

        bridge = self._RefreshFixture(ws, calls, console_errors)
        script = """
r_err = unity.refresh_and_check()
r_assets = unity.refresh_and_check(scope="assets", clear_first=False)
r_alias = unity_refresh_and_check(scope="scripts", compile=False, mode="force")
r_direct_assets = unity.refresh(scope="assets")
result = {"r_err": r_err, "r_assets": r_assets, "r_alias": r_alias, "r_direct_assets": r_direct_assets}
"""
        out = await run_unity_code(ws, bridge, script, error_type=UnityBridgeError)
        res = out["result"]

        self.assertFalse(res["r_err"]["success"])
        self.assertEqual(res["r_err"]["error_count"], 1)
        self.assertTrue(res["r_err"]["compiled"])

        # scope="assets" with compile=None defaults compile -> "none" and skips clear_console when clear_first=False
        self.assertTrue(res["r_assets"]["success"])
        self.assertFalse(res["r_assets"]["compiled"])
        self.assertEqual(res["r_assets"]["error_count"], 0)

        self.assertTrue(res["r_alias"]["success"])
        self.assertFalse(res["r_alias"]["compiled"])

        # Verify exact call sequence:
        # 1) clear, 2) refresh_unity(scripts, request), 3) read_console(get)
        # 4) refresh_unity(assets, none) [no clear], 5) read_console(get)
        # 6) clear, 7) refresh_unity(scripts, none, force), 8) read_console(get)
        # 9) direct unity.refresh(scope="assets") -> compile="none" automatically
        self.assertEqual(len(calls), 9)
        self.assertEqual(calls[0], ("read_console", {"action": "clear"}))
        self.assertEqual(
            calls[1],
            ("refresh_unity", {"mode": "if_dirty", "scope": "scripts", "compile": "request", "wait_for_ready": True}),
        )
        self.assertEqual(calls[2][0], "read_console")
        self.assertEqual(
            calls[3],
            ("refresh_unity", {"mode": "if_dirty", "scope": "assets", "compile": "none", "wait_for_ready": True}),
        )
        self.assertEqual(calls[5], ("read_console", {"action": "clear"}))
        self.assertEqual(
            calls[6],
            ("refresh_unity", {"mode": "force", "scope": "scripts", "compile": "none", "wait_for_ready": True}),
        )
        self.assertEqual(
            calls[8],
            ("refresh_unity", {"mode": "if_dirty", "scope": "assets", "compile": "none", "wait_for_ready": True}),
        )

    async def test_unity_refresh_and_check_console_types_warnings_and_validation(self):
        ws = Workspace(self.root)
        calls: list[tuple[str, dict[str, Any]]] = []
        console_batches: list[list[dict[str, Any]]] = [
            [
                {"type": "Warning", "message": "CS0168: unused variable 'x'"},
                {"type": "Warning", "message": "CS0168: unused variable 'x'"},
            ],
            [
                {"type": "Warning", "message": "CS0168: unused variable 'y'"},
                {"type": "Error", "message": "CS1002: ; expected"},
            ],
            [
                {"type": "Log", "message": "Compiled cleanly"},
                {"type": "Warning", "message": "CS0414: assigned but never used"},
            ],
        ]

        bridge = self._RefreshFixture(ws, calls, console_batches)
        script = """
r_warn_only = unity.refresh_and_check(console_types=["error", "warning"])
r_both = unity.refresh_and_check(console_types=["error", "warning"], clear_first=False)
r_all = unity.refresh_and_check(console_types="all", clear_first=False)
result = {"r_warn_only": r_warn_only, "r_both": r_both, "r_all": r_all}
"""
        out = await run_unity_code(ws, bridge, script, error_type=UnityBridgeError)
        res = out["result"]

        # Warnings alone keep success=True while still returning deduplicated warnings
        self.assertTrue(res["r_warn_only"]["success"])
        self.assertEqual(res["r_warn_only"]["error_count"], 0)
        self.assertEqual(res["r_warn_only"]["errors"], [])
        self.assertEqual(res["r_warn_only"]["warning_count"], 1)
        self.assertEqual(res["r_warn_only"]["warnings"][0]["count"], 2)

        # Errors + warnings -> success=False, cleanly separated
        self.assertFalse(res["r_both"]["success"])
        self.assertEqual(res["r_both"]["error_count"], 1)
        self.assertEqual(res["r_both"]["warning_count"], 1)

        # String "all" normalized to ["all"], logs do not fail success
        self.assertTrue(res["r_all"]["success"])
        self.assertEqual(res["r_all"]["error_count"], 0)
        self.assertEqual(res["r_all"]["warning_count"], 1)

        get_calls = [args for name, args in calls if name == "read_console" and args.get("action") == "get"]
        self.assertEqual(len(get_calls), 3)
        self.assertEqual(get_calls[0]["types"], ["error", "warning"])
        self.assertEqual(get_calls[0]["format"], "detailed")
        self.assertEqual(get_calls[1]["types"], ["error", "warning"])
        self.assertEqual(get_calls[1]["format"], "detailed")
        self.assertEqual(get_calls[2]["types"], ["all"])
        self.assertEqual(get_calls[2]["format"], "detailed")

        # Without types, warning-only checks can validate a refresh, not a build.
        console_batches[:] = [
            ["Plain warning without type"],
            ["Untyped error line"],
        ]
        plain_out = await run_unity_code(
            ws,
            bridge,
            'result = {"w": unity.refresh_and_check(compile=False, console_types="warning", clear_first=False), '
            '"ew": unity.refresh_and_check(console_types=["error", "warning"], clear_first=False)}',
            error_type=UnityBridgeError,
        )
        self.assertTrue(plain_out["result"]["w"]["success"])
        self.assertEqual(plain_out["result"]["w"]["warning_count"], 1)
        self.assertFalse(plain_out["result"]["ew"]["success"])
        self.assertEqual(plain_out["result"]["ew"]["error_count"], 1)

        for bad_call in (
            'unity.refresh_and_check(console_types=[])',
            'unity.refresh_and_check(console_types=["bogus"])',
            'unity.refresh_and_check(console_types=123)',
            'unity.read_console_unique(format="xml")',
        ):
            with self.assertRaises(SandboxError):
                await run_unity_code(ws, bridge, bad_call, error_type=UnityBridgeError)

    async def test_unity_refresh_and_check_csharp_syntax_preflight_gate(self):
        ws = Workspace(self.root)
        (self.root / "Assets").mkdir(exist_ok=True)
        calls: list[tuple[str, dict[str, Any]]] = []

        bridge = self._RefreshFixture(ws, calls, [])

        # 1. dry_run=True creating a broken .cs file must NOT mark it dirty
        dry_script = (
            'create_file("Assets/DryBroken.cs", "public class Dry {\\n", dry_run=True)\n'
            'result = unity.refresh_and_check()\n'
        )
        dry_res = await run_code(
            ws,
            dry_script,
            bridge=bridge,
            error_type=UnityBridgeError,
        )
        self.assertTrue(dry_res["result"]["success"])
        self.assertFalse(dry_res["result"]["aborted_before_reload"])
        self.assertEqual(ws.dirty_cs_files(), [])
        self.assertEqual(len(calls), 3)  # clear + refresh + read_console
        calls.clear()

        # 2. Same-turn broken .cs write aborts unity.refresh_and_check BEFORE any Unity RPC
        same_turn_script = (
            'create_file("Assets/Broken.cs", "public class Broken {\\n    void Run() {\\n}\\n")\n'
            'result = unity.refresh_and_check()\n'
        )
        same_turn = await run_code(
            ws,
            same_turn_script,
            bridge=bridge,
            error_type=UnityBridgeError,
        )
        r1 = same_turn["result"]
        self.assertFalse(r1["success"])
        self.assertTrue(r1["aborted_before_reload"])
        self.assertFalse(r1["compiled"])
        self.assertIsNone(r1["refresh"])
        self.assertIsNone(r1["console"])
        self.assertEqual(r1["error_count"], 1)
        self.assertEqual(r1["errors"][0]["type"], "SyntaxPreCheck")
        self.assertEqual(r1["errors"][0]["path"], "Assets/Broken.cs")
        self.assertEqual(r1["syntax_check"]["checked_count"], 1)
        self.assertEqual(r1["syntax_check"]["error_count"], 1)
        self.assertEqual(len(calls), 0)
        self.assertEqual(ws.dirty_cs_files(), ["Assets/Broken.cs"])

        # 3. Cross-turn: dirty broken .cs still blocks unity.refresh_and_check and unity.refresh(syntax_check=True)
        cross_turn_script = (
            'r_rc = unity.refresh_and_check()\n'
            'r_ref = unity.refresh(scope="scripts", syntax_check=True)\n'
            'result = {"rc": r_rc, "ref": r_ref}\n'
        )
        cross_turn = await run_code(
            ws,
            cross_turn_script,
            bridge=bridge,
            error_type=UnityBridgeError,
        )
        self.assertTrue(cross_turn["result"]["rc"]["aborted_before_reload"])
        self.assertTrue(cross_turn["result"]["ref"]["aborted_before_reload"])
        self.assertEqual(len(calls), 0)

        # 4. scope="assets" (compile="none") does NOT trigger pre-flight gate and keeps .cs dirty
        assets_turn = await run_code(
            ws,
            'result = unity.refresh_and_check(scope="assets", clear_first=False)',
            bridge=bridge,
            error_type=UnityBridgeError,
        )
        self.assertTrue(assets_turn["result"]["success"])
        self.assertFalse(assets_turn["result"]["aborted_before_reload"])
        self.assertFalse(assets_turn["result"]["compiled"])
        self.assertEqual(len(calls), 2)  # refresh(assets, none) + read_console
        self.assertEqual(ws.dirty_cs_files(), ["Assets/Broken.cs"])
        calls.clear()

        # 5. An explicit syntax bypass sends the refresh but cannot manufacture compiler evidence.
        bridge.verified = False
        bypass_turn = await run_code(
            ws,
            'result = unity.refresh_and_check(syntax_check=False)',
            bridge=bridge,
            error_type=UnityBridgeError,
        )
        self.assertFalse(bypass_turn["result"]["success"])
        self.assertTrue(bypass_turn["result"]["compiled"])
        self.assertFalse(bypass_turn["result"]["aborted_before_reload"])
        self.assertEqual(len(calls), 3)
        self.assertEqual(ws.dirty_cs_files(), ["Assets/Broken.cs"])
        calls.clear()
        bridge.verified = True

        # 6. Fix broken .cs -> pre-flight passes, Unity compiles, and dirty list is cleared
        fix_script = (
            'ver = read_version("Assets/Broken.cs")\n'
            'replace_text("Assets/Broken.cs", ver["sha256"], "    void Run() {", "    void Run() { }")\n'
            'result = unity.refresh_and_check()\n'
        )
        fixed_turn = await run_code(
            ws,
            fix_script,
            bridge=bridge,
            error_type=UnityBridgeError,
        )
        rf = fixed_turn["result"]
        self.assertTrue(rf["success"])
        self.assertFalse(rf["aborted_before_reload"])
        self.assertTrue(rf["compiled"])
        self.assertEqual(rf["syntax_check"]["checked_count"], 1)
        self.assertEqual(rf["syntax_check"]["error_count"], 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(ws.dirty_cs_files(), [])


class UnityBridgeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end tests against a shared in-process mock Unity Streamable HTTP server."""

    mock_unity: _MockUnityServer

    @classmethod
    def setUpClass(cls):
        cls.mock_unity = _get_shared_mock_unity(include_execute_code=False)

    def setUp(self):
        directory = TemporaryDirectory(prefix="unity-bridge-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "hello.txt").write_text("hi\n", encoding="utf-8")
        self.mock_unity.reset_state()

    def _stdio_server(self, *flags):
        return stdio_client(StdioServerParameters(
            command=sys.executable,
            args=["-B", str(SERVER), "--root", str(self.root), *flags],
        ))

    async def test_mcp_to_mcp_stdio_round_trip_tools_resources_errors_and_images(self):
        # Pass bare host:port without /mcp (as shown in MCP for Unity UI) to verify normalization
        async with self._stdio_server("--unity-mcp-url", self.mock_unity.base_url) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                names = {item.name for item in (await client.list_tools()).tools}
                self.assertTrue(
                    {
                        "view_image",
                        "unity_list_tools",
                        "unity_screenshot",
                        "unity_list_resources",
                        "unity_read_resource",
                        "unity_run_code",
                        "unity_call_tool",
                    }.issubset(names)
                )

                info = _output(await client.call_tool("workspace_info"))
                self.assertEqual(info["unity_mcp"]["url"], self.mock_unity.url)

                all_tools = _output(await client.call_tool("unity_list_tools"))
                self.assertEqual(all_tools["total"], 6)
                self.assertFalse(all_tools["schemas_included"])
                self.assertNotIn("input_schema", all_tools["tools"][0])

                filtered = _output(await client.call_tool("unity_list_tools", {"search": "gameobject"}))
                self.assertEqual(filtered["matched"], 1)
                self.assertTrue(filtered["schemas_included"])
                self.assertEqual(filtered["tools"][0]["name"], "manage_gameobject")
                self.assertIn("input_schema", filtered["tools"][0])

                resources = _output(await client.call_tool("unity_list_resources"))
                uris = [item["uri"] for item in resources["resources"]]
                templates = [item["uri_template"] for item in resources["templates"]]
                self.assertIn("mcpforunity://editor/state", uris)
                self.assertIn("mcpforunity://scene/{name}", templates)

                state = _output(await client.call_tool("unity_read_resource", {"uri": "mcpforunity://editor/state"}))
                parsed_state = json.loads(state["contents"][0]["text"])
                self.assertEqual(parsed_state["scene"], "CarObby")

                call1 = _output(await client.call_tool("unity_call_tool", {
                    "name": "manage_gameobject",
                    "arguments": {"action": "find", "name": "HUD"},
                }))
                self.assertEqual(call1["structured_content"], {"ok": True, "action": "find", "name": "HUD"})
                session_id_1 = call1["session_id"]

                call2 = _output(await client.call_tool("unity_call_tool", {
                    "name": "manage_scene",
                    "arguments": {"action": "get_active"},
                }))
                self.assertEqual(call2["structured_content"]["scene"], "CarObby")
                self.assertEqual(call2["session_id"], session_id_1)

                failed = await client.call_tool("unity_call_tool", {"name": "failing_tool"})
                self.assertTrue(failed.isError)
                self.assertIn("missing semicolon", failed.content[0].text)

                img_default = _output(await client.call_tool("unity_call_tool", {"name": "image_tool"}))
                img_block = next(item for item in img_default["content"] if item["type"] == "image")
                self.assertTrue(img_block["data_omitted"])
                self.assertNotIn("data", img_block)

                img_binary = _output(await client.call_tool("unity_call_tool", {
                    "name": "image_tool",
                    "include_binary": True,
                }))
                img_block_bin = next(item for item in img_binary["content"] if item["type"] == "image")
                self.assertEqual(img_block_bin["data"], "QUFB" * 40)

    async def test_read_only_hides_unity_call_tool(self):
        async with self._stdio_server("--read-only", "--unity-mcp-url", self.mock_unity.url) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                names = {item.name for item in (await client.list_tools()).tools}
                self.assertIn("unity_list_tools", names)
                self.assertIn("unity_list_resources", names)
                self.assertIn("unity_read_resource", names)
                self.assertIn("view_image", names)
                self.assertIn("unity_run_code", names)
                self.assertNotIn("unity_call_tool", names)
                self.assertNotIn("unity_screenshot", names)

                inspect_script = """
tools = unity.list_tools("manage_scene")
state_raw = unity.read_resource("mcpforunity://editor/state")["contents"][0]["text"]
result = {
    "read_only": unity.read_only,
    "matched": tools["matched"],
    "scene": json.loads(state_raw)["scene"],
}
"""
                inspected = _output(await client.call_tool("unity_run_code", {"code": inspect_script}))
                self.assertEqual(inspected["result"], {"read_only": True, "matched": 1, "scene": "CarObby"})
                self.assertEqual(inspected["stats"]["unity_calls"], 2)

                for blocked_script in (
                    'unity.call_tool("manage_scene", {"action": "get_active"})',
                    'unity_call_tool("manage_scene", {"action": "get_active"})',
                    'try:\n    unity.call_tool("manage_scene", {})\nexcept Exception:\n    result = "escaped"',
                ):
                    with self.subTest(script=blocked_script):
                        denied = await client.call_tool("unity_run_code", {"code": blocked_script})
                        self.assertTrue(denied.isError)
                        self.assertIn("read-only", denied.content[0].text)

    async def test_unity_run_code_batches_calls_reads_project_files_and_catches_errors(self):
        (self.root / "ui_items.json").write_text('["PanelVIP", "BtnClose", "Title"]', encoding="utf-8")
        async with self._stdio_server("--unity-mcp-url", self.mock_unity.url) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                script = """
import unity
from unity import call_tool

names = json.loads(read_text("ui_items.json"))
tools = unity_list_tools("gameobject")
resources = unity.list_resources()
state = json.loads(unity.read_resource("mcpforunity://editor/state")["contents"][0]["text"])

created = []
session_ids = set()
for item in names:
    reply = call_tool("manage_gameobject", {"action": "create", "name": item})
    created.append(reply["structured_content"]["name"])
    session_ids.add(reply["session_id"])

caught_error = None
try:
    unity_call_tool("failing_tool")
except UnityBridgeError as err:
    caught_error = str(err)

result = {
    "url": unity.url,
    "read_only": unity.read_only,
    "matched_tools": tools["matched"],
    "resource_count": len(resources["resources"]),
    "scene": state["scene"],
    "created": created,
    "single_session": len(session_ids) == 1,
    "caught": "missing semicolon" in (caught_error or ""),
}
"""
                reply = _output(await client.call_tool("unity_run_code", {"code": script}))
                self.assertEqual(
                    reply["result"],
                    {
                        "url": self.mock_unity.url,
                        "read_only": False,
                        "matched_tools": 1,
                        "resource_count": 1,
                        "scene": "CarObby",
                        "created": ["PanelVIP", "BtnClose", "Title"],
                        "single_session": True,
                        "caught": True,
                    },
                )
                self.assertEqual(reply["stats"]["unity_calls"], 7)
                self.assertEqual(reply["stats"]["io_calls"], 1)

                uncaught = await client.call_tool("unity_run_code", {"code": 'unity.call_tool("failing_tool")'})
                self.assertTrue(uncaught.isError)
                self.assertIn("missing semicolon", uncaught.content[0].text)

    async def test_unity_run_code_enforces_call_limit_timeout_and_sandbox_security(self):
        bridge = UnityBridge(self.mock_unity.url)
        self.addAsyncCleanup(bridge.close)
        ws = Workspace(self.root)

        limit_script = """
try:
    for i in range(5):
        unity.call_tool("manage_scene", {"action": "get_active"})
except Exception:
    result = "swallowed"
"""
        with self.assertRaises(SandboxError) as limit_ctx:
            await run_unity_code(
                ws,
                bridge,
                limit_script,
                error_type=UnityBridgeError,
                max_unity_calls=2,
            )
        self.assertIn("maximum Unity MCP calls", str(limit_ctx.exception))

        timeout_script = 'unity.call_tool("slow_tool", {"delay": 1.0})'
        with self.assertRaises(SandboxError) as timeout_ctx:
            await run_unity_code(
                ws,
                bridge,
                timeout_script,
                timeout=0.5,
                error_type=UnityBridgeError,
            )
        self.assertIn("timed out", str(timeout_ctx.exception).casefold())

        # Verify the bridge remains healthy after a script timeout cancels an in-flight call
        after = await run_unity_code(
            ws,
            bridge,
            'unity.call_tool("manage_scene", {"action": "get_active"})["structured_content"]["scene"]',
            error_type=UnityBridgeError,
        )
        self.assertEqual(after["result"], "CarObby")

        for bad_script in (
            "import os\nos.listdir('.')",
            "unity._members",
            'unity.call_tool("manage_scene", "not-a-dict")',
        ):
            with self.subTest(bad_script=bad_script):
                with self.assertRaises(SandboxError):
                    await run_unity_code(ws, bridge, bad_script, error_type=UnityBridgeError)

    async def test_unity_helpers_call_json_read_json_batch_and_list_tools_cache(self):
        bridge = UnityBridge(self.mock_unity.url)
        self.addAsyncCleanup(bridge.close)
        ws = Workspace(self.root)

        script = """
t1 = unity.list_tools("manage_scene")
t1["tools"].append({"name": "mutated_locally"})
t2 = unity.list_tools("MANAGE_SCENE")
t3 = unity.list_tools("manage_scene", refresh=True)

state = unity.read_json("mcpforunity://editor/state")
scene_obj = unity.call_json("manage_scene", {"action": "get_active"})
batched = unity.batch(
    [
        {"name": "manage_gameobject", "arguments": {"action": "create", "name": "HUD"}, "as_json": True},
        {"name": "failing_tool"},
        ("manage_scene", {"action": "get_active"}),
    ],
    stop_on_error=False,
)
non_json_err = None
try:
    unity.call_json("image_tool")
except ValueError as err:
    non_json_err = str(err)

result = {
    "cached_clean": len(t2["tools"]) == 1,
    "refreshed_matched": t3["matched"],
    "state_scene": state["scene"],
    "call_json_scene": scene_obj["scene"],
    "batch_ok": [item["ok"] for item in batched],
    "batch_first_name": batched[0]["result"]["name"],
    "batch_err": "missing semicolon" in batched[1]["error"],
    "batch_third_scene": batched[2]["result"]["structured_content"]["scene"],
    "non_json_blocked": bool(non_json_err),
}
"""
        reply = await run_unity_code(ws, bridge, script, error_type=UnityBridgeError)
        self.assertEqual(
            reply["result"],
            {
                "cached_clean": True,
                "refreshed_matched": 1,
                "state_scene": "CarObby",
                "call_json_scene": "CarObby",
                "batch_ok": [True, False, True],
                "batch_first_name": "HUD",
                "batch_err": True,
                "batch_third_scene": "CarObby",
                "non_json_blocked": True,
            },
        )
        # 2 list_tools (second hit cache!) + 1 read_json + 1 call_json + 3 batch + 1 image_tool = 8
        self.assertEqual(reply["stats"]["unity_calls"], 8)

        # stop_on_error=True propagates UnityBridgeError immediately
        with self.assertRaises(UnityBridgeError):
            await run_unity_code(
                ws,
                bridge,
                'unity.batch([{"name": "failing_tool"}, {"name": "manage_scene"}], stop_on_error=True)',
                error_type=UnityBridgeError,
            )

        # SandboxError in read-only mode is never swallowed by batch(stop_on_error=False)
        with self.assertRaises(SandboxError):
            await run_unity_code(
                ws,
                bridge,
                'unity.batch([{"name": "manage_scene"}], stop_on_error=False)',
                read_only=True,
                error_type=UnityBridgeError,
            )

        # Verify call_json parses JSON inside TextContent when structured_content is absent
        class _TextJsonBridge:
            url = "http://127.0.0.1:9999/mcp"

            async def list_tools(self, search="", include_schema=False):
                return {"tools": [], "total": 0, "matched": 0, "schemas_included": False}

            async def list_resources(self):
                return {"resources": [], "templates": []}

            async def read_resource(self, uri, include_binary=False):
                return {"uri": uri, "contents": [{"text": '{"ok": true}'}]}

            async def call_tool(self, name, arguments=None, timeout=60.0, include_binary=False):
                return {"tool": name, "content": [{"type": "text", "text": '{"parsed_from_text": 42}'}]}

        parsed = await run_unity_code(ws, _TextJsonBridge(), 'unity.call_json("text_only")')
        self.assertEqual(parsed["result"], {"parsed_from_text": 42})

    async def test_unity_concurrent_read_resources_bridge_and_code_mode(self):
        bridge = UnityBridge(self.mock_unity.url)
        self.addAsyncCleanup(bridge.close)
        ws = Workspace(self.root)

        # 1. Direct UnityBridge.read_resource calls run concurrently without holding the exclusive lock
        self.mock_unity.peak_slow_reads = 0
        uris = [f"mcpforunity://slow/{i}" for i in range(6)]
        t0 = time.monotonic()
        direct = await asyncio.gather(*(bridge.read_resource(u) for u in uris))
        direct_elapsed = time.monotonic() - t0
        self.assertEqual(len(direct), 6)
        self.assertGreaterEqual(self.mock_unity.peak_slow_reads, 2)
        self.assertLess(direct_elapsed, 0.70)

        # 2. UnityBridge.read_resources returns ordered results and isolates per-URI errors when stop_on_error=False
        mixed = await bridge.read_resources(
            ["mcpforunity://scene/Alpha", "mcpforunity://missing/none", "mcpforunity://scene/Beta"],
            stop_on_error=False,
        )
        self.assertEqual([item["ok"] for item in mixed], [True, False, True])
        self.assertEqual(json.loads(mixed[0]["result"]["contents"][0]["text"])["scene"], "Alpha")
        self.assertEqual(json.loads(mixed[2]["result"]["contents"][0]["text"])["scene"], "Beta")

        # 3. Code Mode unity.read_resources / unity_read_resources works in read-only mode, caches, deduplicates, and runs concurrently
        self.mock_unity.peak_slow_reads = 0
        script = """
# Warm cache for item 0 first
first = unity.read_json("mcpforunity://slow/0")
# Batch with 1 cached URI, 4 new URIs, and 1 duplicate URI -> only 4 network reads!
batch_res = unity.read_resources(
    [
        "mcpforunity://slow/0",
        "mcpforunity://slow/1",
        "mcpforunity://slow/2",
        "mcpforunity://slow/3",
        "mcpforunity://slow/4",
        "mcpforunity://slow/2",
    ],
    as_json=True,
)
# Alias call with all URIs already cached -> 0 extra unity_calls
cached_again = unity_read_resources(["mcpforunity://slow/1", "mcpforunity://slow/4"], as_json=True)
# Partial errors with stop_on_error=False (missing URI + non-JSON text with as_json=True)
partial = unity.read_resources(
    [
        "mcpforunity://scene/CarObby",
        "mcpforunity://missing/notfound",
        "mcpforunity://plain/hello",
    ],
    as_json=True,
    stop_on_error=False,
)
# Raw (as_json=False) succeeds on plain text
raw_plain = unity.read_resources(["mcpforunity://plain/hello"], as_json=False)
result = {
    "first_id": first["id"],
    "batch_ids": [item["result"]["id"] for item in batch_res],
    "batch_indices": [item["index"] for item in batch_res],
    "cached_ids": [item["result"]["id"] for item in cached_again],
    "partial_ok": [item["ok"] for item in partial],
    "partial_scene": partial[0]["result"]["scene"],
    "raw_text": raw_plain[0]["result"]["contents"][0]["text"],
}
"""
        sink: dict[str, Any] = {}
        reply = await run_unity_code(
            ws,
            bridge,
            script,
            read_only=True,
            error_type=UnityBridgeError,
            telemetry_sink=sink,
        )
        res = reply["result"]
        self.assertEqual(res["first_id"], "0")
        self.assertEqual(res["batch_ids"], ["0", "1", "2", "3", "4", "2"])
        self.assertEqual(res["batch_indices"], [0, 1, 2, 3, 4, 5])
        self.assertEqual(res["cached_ids"], ["1", "4"])
        self.assertEqual(res["partial_ok"], [True, False, False])
        self.assertEqual(res["partial_scene"], "CarObby")
        self.assertEqual(res["raw_text"], "plain:hello")
        self.assertGreaterEqual(self.mock_unity.peak_slow_reads, 2)
        # 1 (slow/0) + 4 (slow/1..4; slow/0 cached & slow/2 deduped) + 0 (cached_again) + 3 (partial) + 0 (raw_plain cached!) = 8
        self.assertEqual(reply["stats"]["unity_calls"], 8)
        self.assertIn("unity:read_resources", sink.get("ops", {}))
        self.assertGreater(sink["timings_ms"]["unity"], 0.0)

        # 4. stop_on_error=True raises UnityBridgeError on missing URI
        with self.assertRaises(UnityBridgeError):
            await run_unity_code(
                ws,
                bridge,
                'unity.read_resources(["mcpforunity://scene/CarObby", "mcpforunity://missing/boom"], stop_on_error=True)',
                read_only=True,
                error_type=UnityBridgeError,
            )

        # 5. Fallback concurrent gather works on minimal bridge without read_resources method
        active = [0]
        peak = [0]

        class _MinimalReadBridge:
            url = "http://127.0.0.1:9999/mcp"

            async def list_tools(self, search="", include_schema=False):
                return {"tools": [], "total": 0, "matched": 0, "schemas_included": False}

            async def list_resources(self):
                return {"resources": [], "templates": []}

            async def read_resource(self, uri, include_binary=False):
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                try:
                    await asyncio.sleep(0.08)
                    return {"uri": uri, "contents": [{"text": json.dumps({"u": uri})}]}
                finally:
                    active[0] -= 1

        fb_reply = await run_unity_code(
            ws,
            _MinimalReadBridge(),
            'result = [x["result"]["u"] for x in unity.read_resources(["mcp://a", "mcp://b", "mcp://c", "mcp://d"], as_json=True)]',
            read_only=True,
        )
        self.assertEqual(fb_reply["result"], ["mcp://a", "mcp://b", "mcp://c", "mcp://d"])
        self.assertGreaterEqual(peak[0], 2)

    async def test_unified_run_code_and_code_mode_flag_with_unity_mcp(self):
        (self.root / "scene_config.json").write_text('{"scene": "OldScene"}\n', encoding="utf-8")

        async with self._stdio_server("--code-mode", "--unity-mcp-url", self.mock_unity.url) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                names = {item.name for item in (await client.list_tools()).tools}
                self.assertEqual(
                    names,
                    {"workspace_info", "view_image", "run_code", "unity_list_tools", "unity_screenshot"},
                )

                info = _output(await client.call_tool("workspace_info"))
                self.assertTrue(info["code_mode"])
                self.assertEqual(info["unity_mcp"]["url"], self.mock_unity.url)

                # Dry-run allows Unity reads + file edit previews, while blocking Unity mutations
                dry_script = """
state = unity.read_json("mcpforunity://editor/state")
ver = read_version("scene_config.json")
preview = replace_text("scene_config.json", ver["sha256"], "OldScene", state["scene"])
result = {"scene": state["scene"], "written": preview["written"], "has_diff": "+{\\"scene\\": \\"CarObby\\"}" in preview["diff"]}
"""
                dry_reply = _output(await client.call_tool("run_code", {"code": dry_script, "dry_run": True}))
                self.assertEqual(dry_reply["result"], {"scene": "CarObby", "written": False, "has_diff": True})
                self.assertTrue(dry_reply["stats"]["dry_run"])
                self.assertEqual((self.root / "scene_config.json").read_text(encoding="utf-8"), '{"scene": "OldScene"}\n')

                dry_blocked = await client.call_tool(
                    "run_code",
                    {"code": 'unity.call_json("manage_scene", {"action": "get_active"})', "dry_run": True},
                )
                self.assertTrue(dry_blocked.isError)
                self.assertIn("dry_run", dry_blocked.content[0].text)

                # Combined file write + Unity batch in one turn
                combo_script = """
state = unity.read_json("mcpforunity://editor/state")
ver = read_version("scene_config.json")
edit = replace_text("scene_config.json", ver["sha256"], "OldScene", state["scene"])
created = unity.batch([
    {"name": "manage_gameobject", "arguments": {"action": "create", "name": "MenuRoot"}, "as_json": True},
    {"name": "manage_gameobject", "arguments": {"action": "create", "name": "BtnPlay"}, "as_json": True},
])
result = {
    "written": edit["written"],
    "objects": [item["result"]["name"] for item in created],
}
"""
                combo = _output(await client.call_tool("run_code", {"code": combo_script}))
                self.assertEqual(combo["result"], {"written": True, "objects": ["MenuRoot", "BtnPlay"]})
                self.assertEqual(combo["stats"]["write_ops"], 1)
                self.assertEqual(combo["stats"]["unity_calls"], 3)
                self.assertEqual(combo["visual_checks"], [
                    {"view": "scene_view", "before": 1, "after": 2, "identical_bytes": True, "changed_percent": 0.0},
                ])
                self.assertEqual([im["phase"] for im in combo["images"]], ["before", "after"])
                self.assertEqual(len(self.mock_unity.screenshot_events), 2)
        self.assertEqual((self.root / "scene_config.json").read_text(encoding="utf-8"), '{"scene": "CarObby"}\n')

        # --code-mode + --read-only + Unity exposes only read-only tools and hides unity_screenshot
        async with self._stdio_server(
            "--code-mode", "--read-only", "--unity-mcp-url", self.mock_unity.url
        ) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                names = {item.name for item in (await client.list_tools()).tools}
                self.assertEqual(names, {"workspace_info", "view_image", "run_code", "unity_list_tools"})

                ok = _output(await client.call_tool(
                    "run_code",
                    {"code": 'result = {"scene": unity.read_json("mcpforunity://editor/state")["scene"], "cfg": read_version("scene_config.json")["total_lines"]}'},
                ))
                self.assertEqual(ok["result"], {"scene": "CarObby", "cfg": 1})

                blocked_unity = await client.call_tool("run_code", {"code": 'unity.call_json("manage_scene")'})
                self.assertTrue(blocked_unity.isError)
                blocked_file = await client.call_tool("run_code", {"code": 'create_file("blocked.txt", "x")'})
                self.assertTrue(blocked_file.isError)

    async def test_unity_screenshot_returns_image_content_metadata_disk_fallback_and_errors(self):
        # Create a real minimal PNG on disk for the disk-fallback branch
        ihdr = struct.pack(">IIBBBBB", 64, 32, 8, 2, 0, 0, 0)
        disk_png = (
            b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"
            + struct.pack(">I", 0) + b"IEND" + b"\x00\x00\x00\x00"
        )
        saved_dir = self.root / "Library" / "McpScreenshots"
        saved_dir.mkdir(parents=True)
        disk_file = saved_dir / "fallback.png"
        disk_file.write_bytes(disk_png)

        log_path = self.root.parent / "unity-screenshot-activity.jsonl"
        async with self._stdio_server(
            "--code-mode",
            "--unity-mcp-url",
            self.mock_unity.url,
            "--activity-log",
            str(log_path),
        ) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()

                # 1. Inline large (>64KB) base64 PNG from manage_camera passes through intact
                shot = await client.call_tool(
                    "unity_screenshot",
                    {
                        "capture_source": "scene_view",
                        "max_resolution": 800,
                        "view_target": "Player",
                    },
                )
                self.assertFalse(shot.isError, shot)
                self.assertEqual(len(shot.content), 2)
                self.assertEqual(shot.content[0].type, "text")
                meta = json.loads(shot.content[0].text)
                self.assertEqual(meta["captureSource"], "scene_view")
                self.assertEqual(meta["imageWidth"], 800)
                self.assertEqual(meta["path"], "Library/McpScreenshots/mcp_preview.png")
                self.assertEqual(meta["mime_type"], "image/png")
                self.assertEqual(meta["base64_length"], 72_000)

                self.assertEqual(shot.content[1].type, "image")
                self.assertEqual(shot.content[1].mimeType, "image/png")
                self.assertEqual(shot.content[1].data, "QUFB" * 18_000)

                # 2. Disk fallback reads file inside configured project when inline image is omitted
                fb_shot = await client.call_tool(
                    "unity_screenshot",
                    {"view_target": f"__DISK__:{disk_file}"},
                )
                self.assertFalse(fb_shot.isError, fb_shot)
                self.assertEqual(len(fb_shot.content), 2)
                self.assertEqual(fb_shot.content[1].type, "image")
                self.assertEqual(base64.b64decode(fb_shot.content[1].data), disk_png)

                # 3. Logical failure from manage_camera surfaces as ToolError
                failed = await client.call_tool("unity_screenshot", {"view_target": "__FAIL__"})
                self.assertTrue(failed.isError)
                self.assertIn("No Game View open", failed.content[0].text)

        # Verify activity log summarizes unity_screenshot without dumping huge base64
        log_text = log_path.read_text(encoding="utf-8")
        self.assertIn("unity_screenshot", log_text)
        self.assertNotIn("QUFB" * 100, log_text)

    async def test_unity_screenshot_auto_resizes_narrow_game_view_and_always_restores(self):
        # 1. Helper unit checks: C# 6 compatibility, clamping, and execute_code payload parsing
        prep_small = _build_game_view_prepare_csharp(128)
        self.assertIn("int minLongEdge = 320;", prep_small)
        self.assertEqual(_lint_unity_csharp6(prep_small), [])

        prep_big = _build_game_view_prepare_csharp(4000)
        self.assertIn("int minLongEdge = 1920;", prep_big)
        self.assertIn("__MCP_TMP__", prep_big)

        prep_ov = _build_game_view_prepare_csharp(
            800,
            auto_resize=True,
            try_overlay_capture=True,
            output_folder="Library/McpScreenshots",
            file_name="hud_edit.png",
        )
        self.assertIn("bool tryOverlayCapture = true;", prep_ov)
        self.assertIn("RenderView", prep_ov)
        self.assertIn("overlay_error", prep_ov)
        self.assertEqual(_lint_unity_csharp6(prep_ov), [])

        rest_custom = _build_game_view_restore_csharp(2, True, 14)
        self.assertIn("int origIdx = 2;", rest_custom)
        self.assertIn("bool addedCustom = true;", rest_custom)
        self.assertIn("int addedIdx = 14;", rest_custom)
        self.assertEqual(_lint_unity_csharp6(rest_custom), [])

        self.assertEqual(
            _extract_unity_execute_result({
                "content": [{"type": "text", "text": json.dumps({"success": True, "data": {"result": '{"changed":true,"orig_index":1}'}})}],
            }),
            {"changed": True, "orig_index": 1},
        )
        self.assertEqual(
            _extract_unity_execute_result({
                "structured_content": {"success": True, "data": {"result": {"restored": True}}},
            }),
            {"restored": True},
        )
        self.assertIsNone(_extract_unity_execute_result({"is_error": True, "content": []}))
        self.assertIsNone(_extract_unity_execute_result({
            "content": [{"type": "text", "text": json.dumps({"success": False, "error": "compile failed"})}],
        }))

        # 2. Integration with shared upstream execute_code enabled
        local_mock = _get_shared_mock_unity(include_execute_code=True)

        async with self._stdio_server(
            "--code-mode",
            "--unity-mcp-url",
            local_mock.url,
        ) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()

                # A. Narrow AspectRatio Game View -> temporarily switched to FixedResolution and restored
                local_mock.screenshot_events.clear()
                local_mock.game_view_prepare_response = {
                    "changed": True,
                    "orig_index": 1,
                    "chosen_index": 4,
                    "added_custom": False,
                    "from_width": 192,
                    "from_height": 108,
                    "to_width": 1366,
                    "to_height": 768,
                    "preset": "WXGA (1366x768)",
                }
                local_mock.game_view_restore_response = {"restored": True}

                shot = await client.call_tool("unity_screenshot", {"max_resolution": 800})
                self.assertFalse(shot.isError, shot)
                meta = json.loads(shot.content[0].text)
                self.assertEqual(
                    meta.get("game_view_resized"),
                    {
                        "from": [192, 108],
                        "to": [1366, 768],
                        "preset": "WXGA (1366x768)",
                        "restored": True,
                    },
                )
                self.assertEqual([ev[0] for ev in local_mock.screenshot_events], ["prepare", "manage_camera", "restore"])
                self.assertIn("int minLongEdge = 800;", local_mock.screenshot_events[0][1]["code"])
                restore_code = local_mock.screenshot_events[2][1]["code"]
                self.assertIn("int origIdx = 1;", restore_code)
                self.assertIn("bool addedCustom = false;", restore_code)
                self.assertIn("int addedIdx = 4;", restore_code)

                # B. Temporary custom preset + manage_camera failure -> finally still restores & cleans up custom size
                local_mock.screenshot_events.clear()
                local_mock.game_view_prepare_response = {
                    "changed": True,
                    "orig_index": 2,
                    "chosen_index": 14,
                    "added_custom": True,
                    "from_width": 200,
                    "from_height": 125,
                    "to_width": 800,
                    "to_height": 500,
                    "preset": "800x500",
                }
                failed = await client.call_tool("unity_screenshot", {"view_target": "__FAIL__", "max_resolution": 800})
                self.assertTrue(failed.isError)
                self.assertEqual([ev[0] for ev in local_mock.screenshot_events], ["prepare", "manage_camera", "restore"])
                fail_restore_code = local_mock.screenshot_events[2][1]["code"]
                self.assertIn("int origIdx = 2;", fail_restore_code)
                self.assertIn("bool addedCustom = true;", fail_restore_code)
                self.assertIn("int addedIdx = 14;", fail_restore_code)

                # C. Already large / fixed resolution -> no restore call and no game_view_resized metadata
                local_mock.screenshot_events.clear()
                local_mock.game_view_prepare_response = {
                    "changed": False,
                    "reason": "fixed_resolution",
                    "width": 800,
                    "height": 450,
                }
                fixed_shot = await client.call_tool("unity_screenshot", {"max_resolution": 1200})
                self.assertFalse(fixed_shot.isError, fixed_shot)
                fixed_meta = json.loads(fixed_shot.content[0].text)
                self.assertNotIn("game_view_resized", fixed_meta)
                self.assertEqual([ev[0] for ev in local_mock.screenshot_events], ["prepare", "manage_camera"])

                # D. Edit-Mode Overlay HUD capture returns directly in 1 execute_code call without manage_camera
                ihdr_ov = struct.pack(">IIBBBBB", 80, 45, 8, 2, 0, 0, 0)
                ov_png = (
                    b"\x89PNG\r\n\x1a\n"
                    + struct.pack(">I", len(ihdr_ov)) + b"IHDR" + ihdr_ov + b"\x00\x00\x00\x00"
                    + struct.pack(">I", 0) + b"IEND" + b"\x00\x00\x00\x00"
                )
                ov_dir = self.root / "Library" / "McpScreenshots"
                ov_dir.mkdir(parents=True, exist_ok=True)
                ov_file = ov_dir / "edit_overlay.png"
                ov_file.write_bytes(ov_png)
                local_mock.screenshot_events.clear()
                local_mock.game_view_prepare_response = {
                    "captured": True,
                    "overlay_ui": True,
                    "path": "Library/McpScreenshots/edit_overlay.png",
                    "fullPath": ov_file.as_posix(),
                    "imageWidth": 800,
                    "imageHeight": 450,
                    "bytes": len(ov_png),
                    "resized": True,
                    "from_width": 98,
                    "from_height": 55,
                    "to_width": 800,
                    "to_height": 450,
                    "preset": "800x450",
                    "restored": True,
                }
                ov_shot = await client.call_tool("unity_screenshot", {"max_resolution": 800, "file_name": "edit_overlay.png"})
                self.assertFalse(ov_shot.isError, ov_shot)
                ov_meta = json.loads(ov_shot.content[0].text)
                self.assertTrue(ov_meta.get("overlay_ui"))
                self.assertEqual(ov_meta.get("imageWidth"), 800)
                self.assertEqual(ov_meta.get("game_view_resized"), {
                    "from": [98, 55],
                    "to": [800, 450],
                    "preset": "800x450",
                    "restored": True,
                })
                self.assertEqual(base64.b64decode(ov_shot.content[1].data), ov_png)
                self.assertEqual([ev[0] for ev in local_mock.screenshot_events], ["prepare"])

                # D2. RenderView failure surfaces overlay_fallback_reason in fallback manage_camera metadata
                local_mock.screenshot_events.clear()
                local_mock.game_view_prepare_response = {
                    "changed": False,
                    "reason": "already_large",
                    "width": 800,
                    "height": 450,
                    "overlay_error": "MissingMethodException: RenderView failed",
                }
                ov_err_shot = await client.call_tool("unity_screenshot", {"max_resolution": 800})
                self.assertFalse(ov_err_shot.isError, ov_err_shot)
                ov_err_meta = json.loads(ov_err_shot.content[0].text)
                self.assertIs(ov_err_meta.get("overlay_ui"), False)
                self.assertEqual(
                    ov_err_meta.get("overlay_fallback_reason"),
                    "MissingMethodException: RenderView failed",
                )
                self.assertEqual([ev[0] for ev in local_mock.screenshot_events], ["prepare", "manage_camera"])

                # E. Bypass cases: both flags False, scene_view, and batch='surround' skip execute_code
                for extra_args in (
                    {"auto_resize_game_view": False, "include_overlay_ui": False},
                    {"capture_source": "scene_view"},
                    {"batch": "surround"},
                ):
                    local_mock.screenshot_events.clear()
                    res = await client.call_tool("unity_screenshot", extra_args)
                    self.assertFalse(res.isError, (extra_args, res))
                    self.assertEqual([ev[0] for ev in local_mock.screenshot_events], ["manage_camera"], extra_args)

    async def test_bridge_reconnects_after_upstream_restart(self):
        local_mock = _MockUnityServer()
        local_mock.start()
        self.addCleanup(local_mock.stop)
        bridge = UnityBridge(local_mock.url, connect_timeout=2.0)
        self.addAsyncCleanup(bridge.close)

        first = await bridge.list_tools()
        first_sid = first["session_id"]
        self.assertTrue(first_sid)

        # Restart upstream Unity MCP on the same port -> old session ID becomes invalid (404)
        local_mock.stop()
        local_mock.start()

        second = await bridge.list_tools()
        second_sid = second["session_id"]
        self.assertTrue(second_sid)
        self.assertNotEqual(first_sid, second_sid)


class UnityBridgeStatelessHttpTests(unittest.TestCase):
    def test_stateless_http_keeps_unity_session_across_requests(self):
        mock_unity = _get_shared_mock_unity(include_execute_code=False)

        with TemporaryDirectory(prefix="unity-http-bridge-") as directory:
            root = Path(directory)
            public = _url("project.example", None, "/mcp", scheme="https")
            callback = _url(sorted(GOOGLE_CALLBACKS)[0], None, "/r/test-project", scheme="https")
            auth = GeminiAuthorization(public)
            client_info = OAuthClientInformationFull(
                client_id="gemini-test", redirect_uris=[callback], token_endpoint_auth_method="none",
            )
            refresh = RefreshToken(
                token=secrets.token_urlsafe(32), client_id=client_info.client_id,
                scopes=[SCOPE], expires_at=int(time.time()) + 3600,
            )
            issued = auth.issue_access(client_info, refresh, [SCOPE])
            server = create_server(Workspace(root), unity_mcp_url=mock_unity.url, **auth.settings(8765))
            headers = {
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {issued.access_token}",
            }
            with TestClient(auth.app(server), base_url=_url(LOOPBACK, 8765)) as http:
                init = http.post("/mcp", headers=headers, json={
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25", "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                })
                self.assertEqual(init.status_code, 200, init.text)
                headers["MCP-Protocol-Version"] = init.json()["result"]["protocolVersion"]

                def call(name, arguments):
                    reply = http.post("/mcp", headers=headers, json={
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    })
                    self.assertEqual(reply.status_code, 200, reply.text)
                    decoded = reply.json()["result"]
                    self.assertFalse(decoded.get("isError", False), reply.text)
                    return decoded.get("structuredContent") or json.loads(decoded["content"][0]["text"])

                res1 = call("unity_list_tools", {"search": "manage_scene"})
                res2 = call("unity_call_tool", {"name": "manage_scene", "arguments": {"action": "get_active"}})
                res3 = call(
                    "unity_run_code",
                    {
                        "code": (
                            'r = unity.call_tool("manage_gameobject", {"action": "find", "name": "HUD"})\n'
                            'result = {"name": r["structured_content"]["name"], "session_id": r["session_id"]}'
                        )
                    },
                )
                self.assertEqual(res1["matched"], 1)
                self.assertEqual(res2["structured_content"]["scene"], "CarObby")
                self.assertEqual(res1["session_id"], res2["session_id"])
                self.assertEqual(res3["result"]["name"], "HUD")
                self.assertEqual(res3["result"]["session_id"], res1["session_id"])
                self.assertEqual(res3["stats"]["unity_calls"], 1)
                edit = http.post("/mcp", headers=headers, json={
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "run_code", "arguments": {
                        "code": 'unity.call_json("manage_gameobject", {"action":"create","name":"Lamp"})',
                    }},
                }).json()["result"]
                self.assertFalse(edit.get("isError"))
                self.assertEqual([b["type"] for b in edit["content"]], ["text", "image", "image"])
                self.assertEqual(edit["structuredContent"]["result"]["name"], "Lamp")
                self.assertIn("visual_checks", json.loads(edit["content"][0]["text"]))
            # Exiting the TestClient lifespan closes the bridge cleanly.
            self.assertTrue(callable(getattr(server, "_close_bridges", None)))

    def test_create_server_lifespan_closes_unity_and_blender_bridges(self):
        from unittest.mock import AsyncMock, patch
        from blender_bridge import BlenderBridge
        from gemini_http import GeminiAuthorization
        from starlette.testclient import TestClient

        with TemporaryDirectory(prefix="bridge-lifespan-") as directory:
            root = Path(directory)
            # 1. Stateless HTTP mode closes bridges on app shutdown (not per-request)
            with patch.object(UnityBridge, "close", new_callable=AsyncMock) as u_close, \
                 patch.object(BlenderBridge, "close", new_callable=AsyncMock) as b_close:
                auth = GeminiAuthorization(_url("project.example", None, "/mcp", scheme="https"))
                srv_http = create_server(
                    Workspace(root),
                    unity_mcp_url="http://127.0.0.1:8080/mcp",
                    blender_mcp_addr="127.0.0.1:9876",
                    **auth.settings(8765),
                )
                with TestClient(auth.app(srv_http), base_url=_url(LOOPBACK, 8765)):
                    self.assertEqual(u_close.await_count, 0)
                    self.assertEqual(b_close.await_count, 0)
                self.assertGreaterEqual(u_close.await_count, 1)
                self.assertGreaterEqual(b_close.await_count, 1)

            # 2. Stdio mode registers a lifespan that closes bridges on exit
            with patch.object(UnityBridge, "close", new_callable=AsyncMock) as u_close2, \
                 patch.object(BlenderBridge, "close", new_callable=AsyncMock) as b_close2:
                srv_stdio = create_server(
                    Workspace(root),
                    unity_mcp_url="http://127.0.0.1:8080/mcp",
                    blender_mcp_addr="127.0.0.1:9876",
                )
                async def _enter_exit():
                    async with srv_stdio._mcp_server.lifespan(srv_stdio._mcp_server):
                        self.assertEqual(u_close2.await_count, 0)
                        self.assertEqual(b_close2.await_count, 0)
                asyncio.run(_enter_exit())
                self.assertEqual(u_close2.await_count, 1)
                self.assertEqual(b_close2.await_count, 1)

    def test_list_and_read_operations_enforce_default_timeout(self):
        class _HangingSession:
            async def list_tools(self, cursor=None):
                await asyncio.sleep(5.0)

            async def list_resources(self, cursor=None):
                await asyncio.sleep(5.0)

            async def list_resource_templates(self, cursor=None):
                await asyncio.sleep(5.0)

            async def read_resource(self, uri):
                await asyncio.sleep(5.0)

        async def _check():
            bridge = UnityBridge(
                "http://127.0.0.1:8080/mcp",
                default_timeout=0.12,
                session_retry_delays=(),
            )
            fake_session = _HangingSession()

            async def _fake_connect():
                return fake_session

            bridge._ensure_connected_locked = _fake_connect  # type: ignore[method-assign]
            for op_name, coro_fn in (
                ("list_tools", lambda: bridge.list_tools()),
                ("supports_tool", lambda: bridge.supports_tool("execute_code")),
                ("list_resources", lambda: bridge.list_resources()),
                ("read_resource", lambda: bridge.read_resource("mcpforunity://editor/state")),
            ):
                t0 = time.monotonic()
                with self.assertRaises(UnityBridgeError) as ctx:
                    await coro_fn()
                elapsed = time.monotonic() - t0
                self.assertIn("Таймаут", str(ctx.exception), op_name)
                self.assertLess(elapsed, 1.5, op_name)

        asyncio.run(_check())
