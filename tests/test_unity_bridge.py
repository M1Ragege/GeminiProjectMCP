import asyncio
import json
from pathlib import Path
import secrets
import socket
import sys
from tempfile import TemporaryDirectory
import threading
import time
from typing import Any
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.auth.provider import RefreshToken
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.auth import OAuthClientInformationFull
from mcp.types import ImageContent, TextContent
from starlette.testclient import TestClient
import uvicorn

from code_mode import SandboxError, run_code, run_unity_code
from gemini_http import GOOGLE_CALLBACKS, GeminiAuthorization, SCOPE
from server import create_server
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

    def __init__(self, port: int | None = None) -> None:
        self.port = port or _free_port()
        self.url = _url(LOOPBACK, self.port, "/mcp")
        self.base_url = _url(LOOPBACK, self.port)
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.active_slow_reads = 0
        self.peak_slow_reads = 0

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
                await asyncio.sleep(0.12)
                return json.dumps({"id": item_id, "ok": True})
            finally:
                self.active_slow_reads -= 1

        @mcp.resource("mcpforunity://plain/{name}")
        def plain_text(name: str) -> str:
            return f"plain:{name}"

        app = mcp.streamable_http_app()
        config = uvicorn.Config(app, host=LOOPBACK, port=self.port, log_level="error", access_log=False)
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
            time.sleep(0.05)

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self._server = None
        self._thread = None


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


class UnityBridgeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="unity-bridge-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "hello.txt").write_text("hi\n", encoding="utf-8")
        self.mock_unity = _MockUnityServer()
        self.mock_unity.start()
        self.addCleanup(self.mock_unity.stop)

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
                        "unity_list_tools",
                        "unity_list_resources",
                        "unity_read_resource",
                        "unity_run_code",
                        "unity_call_tool",
                    }.issubset(names)
                )

                info = _output(await client.call_tool("workspace_info"))
                self.assertEqual(info["unity_mcp"]["url"], self.mock_unity.url)

                all_tools = _output(await client.call_tool("unity_list_tools"))
                self.assertEqual(all_tools["total"], 5)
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
                self.assertIn("unity_run_code", names)
                self.assertNotIn("unity_call_tool", names)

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

        timeout_script = 'unity.call_tool("slow_tool", {"delay": 2.0})'
        with self.assertRaises(SandboxError) as timeout_ctx:
            await run_unity_code(
                ws,
                bridge,
                timeout_script,
                timeout=0.6,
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
        ):
            with self.subTest(bad_script=bad_script):
                with self.assertRaises(SandboxError):
                    await run_unity_code(ws, bridge, bad_script, error_type=UnityBridgeError)

    async def test_unified_run_code_and_code_mode_flag_with_unity_mcp(self):
        (self.root / "scene_config.json").write_text('{"scene": "OldScene"}\n', encoding="utf-8")

        async with self._stdio_server("--code-mode", "--unity-mcp-url", self.mock_unity.url) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                names = {item.name for item in (await client.list_tools()).tools}
                self.assertEqual(names, {"workspace_info", "run_code", "unity_list_tools"})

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
        self.assertEqual((self.root / "scene_config.json").read_text(encoding="utf-8"), '{"scene": "CarObby"}\n')

        # --code-mode + --read-only + Unity still exposes only the 3 minimal tools and blocks mutations
        async with self._stdio_server(
            "--code-mode", "--read-only", "--unity-mcp-url", self.mock_unity.url
        ) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                names = {item.name for item in (await client.list_tools()).tools}
                self.assertEqual(names, {"workspace_info", "run_code", "unity_list_tools"})

                ok = _output(await client.call_tool(
                    "run_code",
                    {"code": 'result = {"scene": unity.read_json("mcpforunity://editor/state")["scene"], "cfg": read_version("scene_config.json")["total_lines"]}'},
                ))
                self.assertEqual(ok["result"], {"scene": "CarObby", "cfg": 1})

                blocked_unity = await client.call_tool("run_code", {"code": 'unity.call_json("manage_scene")'})
                self.assertTrue(blocked_unity.isError)
                blocked_file = await client.call_tool("run_code", {"code": 'create_file("blocked.txt", "x")'})
                self.assertTrue(blocked_file.isError)

    async def test_bridge_reconnects_after_upstream_restart(self):
        bridge = UnityBridge(self.mock_unity.url)
        self.addAsyncCleanup(bridge.close)

        first = await bridge.list_tools()
        first_sid = first["session_id"]
        self.assertTrue(first_sid)

        # Restart upstream Unity MCP on the same port -> old session ID becomes invalid (404)
        self.mock_unity.stop()
        self.mock_unity.start()

        second = await bridge.list_tools()
        second_sid = second["session_id"]
        self.assertTrue(second_sid)
        self.assertNotEqual(first_sid, second_sid)

    async def test_unreachable_unity_server_returns_clear_error(self):
        dead_port = _free_port()
        bridge = UnityBridge(_url(LOOPBACK, dead_port, "/mcp"), connect_timeout=3.0)
        self.addAsyncCleanup(bridge.close)
        with self.assertRaises(UnityBridgeError) as ctx:
            await bridge.list_tools()
        self.assertIn("Unity MCP", str(ctx.exception))


class UnityBridgeStatelessHttpTests(unittest.TestCase):
    def test_stateless_http_keeps_unity_session_across_requests(self):
        mock_unity = _MockUnityServer()
        mock_unity.start()
        self.addCleanup(mock_unity.stop)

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
