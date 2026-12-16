"""Cross-adapter regression: real Code Mode interpreter, inert editor doubles only."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from blender_bridge import BlenderBridge, BlenderBridgeError

from code_mode import SandboxError, run_code
from project_scopes import ProjectScope
from workspace import Workspace, WorkspaceError


SCENE = "Assets/Example.unity"
UNITY = "unity.hierarchy(limit=3)"
BLENDER = "blender.inspect_mesh(['Block'])"


class LegacyEditors:
    """No deadline kwargs or implicit **kwargs on legacy adapter methods."""

    def __init__(self, root):
        self.calls = []
        self.scene = {"version": 1, "scene": SCENE, "playing": False, "assets": (root / "Assets").as_posix(),
                      "results": [{"matched": 0, "truncated": False, "objects": []}]}
        self.unity = {"structured_content": {"success": True, "data": self.scene}}
        self.blender = {"executed": True, "result": "synthetic-private-marker"}

    async def call_tool(self, name, arguments, *, timeout, include_binary):
        self.calls.append(("unity", name, arguments))
        return self.unity

    async def send_command(self, name, params, *, timeout):
        self.calls.append(("blender", name, params))
        return {"pong": True} if name == "ping" else self.blender


class CrossAdapter(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target in ("socket.socket.connect", "socket.getaddrinfo", "asyncio.open_connection", "subprocess.Popen", "os.system"):
            guard = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(guard.assert_not_called)
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "Example"
        (self.root / "Assets").mkdir(parents=True)
        for name, blob in ((SCENE, b"scene\r\n"), ("Assets/Block.fbx", b"\x00user bytes\xff"),
                           ("Assets/Block.fbx.meta", b"guid: " + b"a" * 32 + b"\r\n"),
                           ("Assets/Example.unity.meta", b"guid: " + b"b" * 32 + b"\r\n")):
            (self.root / name).write_bytes(blob)
        self.before = self.snapshot()
        self.ws = Workspace(self.root, scope=ProjectScope(unity_scenes=(SCENE,)))
        self.adapter = LegacyEditors(self.root)

    def native(self):
        # Preserve the production receipt path. No socket, editor, or user project.
        bridge = BlenderBridge()
        bridge._get_lock()
        frame = json.dumps({"status": "success", "result": self.adapter.blender}).encode()
        bridge._reader = SimpleNamespace(read=AsyncMock(side_effect=[frame]))
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), is_closing=lambda: False,
                                 close=Mock(), wait_closed=AsyncMock())
        bridge._writer = writer
        self.addAsyncCleanup(bridge.close)
        return bridge, writer

    def snapshot(self):
        return {p.relative_to(self.root): (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                if p.is_file() else None for p in self.root.rglob("*")}

    def tearDown(self):
        self.assertEqual(self.snapshot(), self.before)

    async def script(self, code, **kwargs):
        options = {"bridge": self.adapter, "blender_bridge": self.adapter,
                   "blender_error_type": BlenderBridgeError, **kwargs}
        return await run_code(self.ws, code, **options)

    async def test_unconfigured_bridges_do_not_claim_connectivity_or_fall_back_to_disk(self):
        no_editors = {"bridge": None, "blender_bridge": None}
        reply = await self.script("result = available_apis(effective=True)", **no_editors)
        self.assertEqual(reply["result"]["connectivity"], {"unity": "disabled", "blender": "disabled"})
        self.assertEqual(reply["result"]["effective"]["blender_to_unity"], "disabled")
        for call in (UNITY, BLENDER):
            with self.subTest(call=call), self.assertRaises(SandboxError):
                await self.script("result = " + call, **no_editors)
        self.assertEqual(self.adapter.calls, [])

    async def test_existing_aliases_and_call_shapes_stay_available(self):
        reply = await self.script("""result = [blender_ping(), blender.ping(),
    unity.call_tool("manage_scene", {"action":"get_active"})]""")
        self.assertEqual(reply["result"], [{"pong": True}, {"pong": True}, self.adapter.unity])
        self.assertEqual([x[:2] for x in self.adapter.calls],
                         [("blender", "ping"), ("blender", "ping"), ("unity", "manage_scene")])

    async def test_expired_or_invalid_parent_budget_never_reaches_either_editor(self):
        for call in (UNITY, BLENDER):
            for deadline in (False, float("nan"), time.monotonic() - 1):
                with self.subTest(call=call, deadline=deadline), self.assertRaisesRegex(SandboxError, "deadline|timed out"):
                    await self.script("result = " + call, deadline=deadline)
        self.assertEqual(self.adapter.calls, [])

    async def test_invalid_or_forbidden_requests_cannot_fall_through_to_generic_dispatch(self):
        bridge, writer = self.native()
        for call, opts in (("unity.hierarchy(limit=True)", {}), ("blender.inspect_mesh([])", {}),
                           (UNITY, {"dry_run": True}), (UNITY, {"read_only": True}),
                           (BLENDER, {"dry_run": True}), (BLENDER, {"read_only": True})):
            with self.subTest(call=call, opts=opts), self.assertRaises((SandboxError, WorkspaceError)):
                await self.script("result = " + call, blender_bridge=bridge, **opts)
        writer.write.assert_not_called()
        self.assertEqual(self.adapter.calls, [])

    async def test_unbound_text_is_not_evidence_and_each_adapter_receives_one_request(self):
        bridge, writer = self.native()
        reply = await self.script(f"result = [{UNITY}, {BLENDER}]", blender_bridge=bridge)
        unity, blender = reply["result"]
        self.assertEqual((unity["scene"], unity["objects"], unity["next_offset"]), (SCENE, [], None))
        self.assertEqual((blender["status"], blender["changed"], blender["check_before_retry"]),
                         ("unknown", None, True))
        self.assertNotIn("synthetic-private-marker", json.dumps(reply))
        self.assertEqual([x[:2] for x in self.adapter.calls],
                         [("unity", "execute_custom_tool")])
        writer.write.assert_called_once()
        self.assertEqual(json.loads(writer.write.call_args.args[0])["type"], "execute_code")
        self.assertEqual(self.adapter.calls[0][2]["tool_name"], "project_files_scene")
        self.assertEqual(reply["stats"]["write_ops"], 1)

    async def test_wrong_or_partial_scene_blocks_second_editor(self):
        for bad in ({"scene": "Assets/Other.unity"}, {"version": True}, {"partial": True},
                    {"assets": (self.root.parent / "Other/Assets").as_posix()}):
            with self.subTest(bad=bad), patch.dict(self.adapter.scene, bad):
                self.adapter.calls.clear()
                bridge, writer = self.native()
                with self.assertRaises((WorkspaceError, SandboxError)):
                    await self.script(f"result = [{UNITY}, {BLENDER}]", blender_bridge=bridge)
                writer.write.assert_not_called()
                self.assertEqual([x[:2] for x in self.adapter.calls], [("unity", "execute_custom_tool")])

    async def test_cancelling_before_rpc_stops_both_legs_even_after_callback_is_released(self):
        for first, second in ((UNITY, BLENDER), (BLENDER, UNITY)):
            started, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def wait(*args, **kwargs):
                started.set()
                try:
                    await release.wait()
                finally:
                    done.set()

            bridge, writer = self.native()
            task = asyncio.create_task(self.script(f"result = [{first}, {second}]", before_call=wait,
                                                   blender_bridge=bridge))
            try:
                await asyncio.wait_for(started.wait(), 3)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                await asyncio.wait_for(done.wait(), 3)
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            writer.write.assert_not_called()
            self.assertEqual(self.adapter.calls, [])

    async def test_timeout_after_dispatch_is_not_an_invitation_to_retry_or_call_the_other_editor(self):
        ping = "blender.ping()"
        for first, second, method in ((ping, UNITY, "send_command"), (UNITY, ping, "call_tool")):
            with self.subTest(method=method), patch.object(self.adapter, method, side_effect=TimeoutError()) as rpc:
                with self.assertRaisesRegex(SandboxError, "timed out"):
                    await self.script(f"result = [{first}, {second}]")
                rpc.assert_awaited_once()
                self.assertEqual(self.adapter.calls, [])

    async def test_absent_wire_receipts_disable_new_blender_operations_but_not_ping(self):
        info = await self.script("result = available_apis(effective=True)")
        self.assertNotIn("inspect_mesh", info["result"]["extensions"].get("blender", []))
        with self.assertRaises(SandboxError):
            await self.script("result = " + BLENDER)
        self.assertEqual(self.adapter.calls, [])

    async def test_changing_the_generated_request_before_dispatch_blocks_the_entire_chain(self):
        bridge, writer = self.native()

        async def changed(editor, name, params):
            self.assertEqual((editor, name), ("blender", "execute_code"))
            params["code"] += "\n# synthetic drift"

        with self.assertRaisesRegex(SandboxError, "changed before dispatch"):
            await self.script(f"result = [{BLENDER}, {UNITY}]", before_call=changed, blender_bridge=bridge)
        writer.write.assert_not_called()
        self.assertEqual(self.adapter.calls, [])

    async def test_user_assets_are_sampled_without_either_editor_and_never_written_in_read_only(self):
        reply = await self.script("result = unity_asset_report('Assets/Block.fbx')",
                                  read_only=True, bridge=None, blender_bridge=None)
        asset = reply["result"]
        self.assertEqual(asset["effect"], "none")
        self.assertEqual(asset["assets"][0]["guid"], "a" * 32)
        self.assertNotIn("user bytes", json.dumps(asset))
        self.assertEqual(reply["stats"].get("write_ops", 0), 0)
        self.assertEqual(self.adapter.calls, [])
