"""Code Mode extension contracts: local discovery and fixed Blender wire; no real socket."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import blender_assets
from blender_bridge import BlenderBridge, BlenderBridgeError, BlenderReadVeto, BlenderWriteReceipt
import code_mode as cm
from diagnostics import ProjectRegistry


def response(**edits):
    return dict({"status": "success", "result": {"executed": True, "result": "sample"}}, **edits)


def factory(*, execute_code, allow_apply):
    assert allow_apply is False
    def fixed(*, count=1):
        for _ in range(count):
            reply = execute_code("print('sample')")
        return reply
    return {"fixed": fixed}


class VerifiedBinding(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target in ("socket.socket.connect", "socket.getaddrinfo", "asyncio.open_connection", "subprocess.Popen"):
            deny = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(deny.assert_not_called)
        self.enterContext(patch.multiple(cm, search_backend_info=dict, csharp_parser_info=dict,
                                         unity_index_backend_info=dict))
        self.enterContext(patch.object(blender_assets, "build_asset_api", factory))
        self.ws = SimpleNamespace(root=Path("fixture"))

    def adapter(self, *replies):
        bridge = BlenderBridge()
        bridge._get_lock()
        bridge._reader = SimpleNamespace(read=AsyncMock(side_effect=[
            item if isinstance(item, bytes) else json.dumps(item).encode() for item in replies]))
        bridge._writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), is_closing=lambda: False,
                                         close=Mock(), wait_closed=AsyncMock())
        self.addAsyncCleanup(bridge.close)
        return bridge, bridge._writer.write

    async def invoke(self, bridge, expr="blender.fixed()", **opts):
        reply = await cm.run_code(self.ws, "result = " + expr, blender_bridge=bridge,
                                  blender_error_type=BlenderBridgeError, **opts)
        return reply["result"]

    async def test_unified_binding_keeps_default_discovery_local(self):
        bridge, sent = self.adapter(response())
        legacy, item, extra = await self.invoke(bridge, """[
            api_help('blender'), api_help('blender',name='fixed'),
            available_apis(effective=True)['extensions']]""")
        self.assertNotIn("blender.fixed", legacy)
        self.assertEqual(item["items"][0]["signature"], "blender.fixed(*, count=1)")
        self.assertIn("fixed", extra["blender"])
        self.assertIn("unity_asset_report", extra["files"])
        sent.assert_not_called()
        self.assertEqual(await self.invoke(bridge), response()["result"])
        sent.assert_called_once()
        self.assertEqual(json.loads(sent.call_args.args[0]), {
            "type": "execute_code", "params": {"code": "print('sample')"}})

    async def test_raw_proxy_dry_run_and_read_only_cannot_dispatch(self):
        bridge, sent = self.adapter(response())
        proxy = SimpleNamespace(send_command=AsyncMock(return_value=response()["result"]))
        for channel, opts in ((bridge, {"read_only": True}), (bridge, {"dry_run": True}), (proxy, {})):
            with self.subTest(opts=opts):
                result = await self.invoke(channel, "api_help('blender',name='fixed')", **opts)
                self.assertEqual(result["items"], [])
                with self.assertRaisesRegex(cm.SandboxError, "has no attribute"):
                    await self.invoke(channel, **opts)
        sent.assert_not_called()
        proxy.send_command.assert_not_called()

    async def test_no_replay_or_fallback_on_invalid_or_partial_wire(self):
        good = response()["result"]
        for index, item in enumerate((
            response(dispatched=False), response(pending=True), response(complete=False),
            response(hasMore=True), response(unknown_marker=True),
            response(result={**good, "truncated": False}), response(result={**good, "executed": 1}),
            response(result={"executed": True}), response(result={**good, "result": 123}),
            response(result={**good, "result": ""}), response(result={**good, "result": "x"*120001}),
            b'{"status":"error","status":"success","result":{"executed":true,"result":"sample"}}',
            b'{"status":"success","result":{"executed":false,"executed":true,"result":"sample"}}', b"",
        )):
            with self.subTest(index=index):
                bridge, sent = self.adapter(item, response())
                with self.assertRaises(BlenderBridgeError):
                    await self.invoke(bridge)
                sent.assert_called_once()

    async def test_receipt_and_explicit_wire_veto_are_both_mandatory(self):
        for cls in (BlenderWriteReceipt, BlenderReadVeto):
            with self.subTest(missing=cls.__name__), patch.object(cls, "observe", return_value=None):
                bridge, sent = self.adapter(response())
                with self.assertRaisesRegex(BlenderBridgeError, "Unconfirmed"):
                    await self.invoke(bridge)
                sent.assert_called_once()

    async def test_frozen_code_cannot_be_swapped_in_before_hook(self):
        async def change(_editor, _command, params):
            params["code"] = "different"
        bridge, sent = self.adapter(response())
        with self.assertRaisesRegex(cm.SandboxError, "changed before dispatch"):
            await self.invoke(bridge, before_call=change)
        sent.assert_not_called()

    async def test_revocation_while_waiting_for_transport_denies_write(self):
        bridge, sent = self.adapter(response())
        registry = ProjectRegistry((self.ws,))
        allowed = True
        connect = bridge._ensure_connected_locked

        async def wait_and_revoke(timeout):
            nonlocal allowed
            pair = await connect(timeout)
            allowed = False
            return pair

        with patch.object(registry, "is_read_only", side_effect=lambda ws: not allowed), \
                patch.object(bridge, "_ensure_connected_locked", wait_and_revoke):
            with self.assertRaisesRegex(cm.SandboxError, "revoked"):
                await self.invoke(bridge, registry=registry)
        sent.assert_not_called()

    async def test_budget_applies_to_each_verified_program(self):
        for budget in ("max_write_ops", "max_blender_calls"):
            with self.subTest(budget=budget):
                bridge, sent = self.adapter(response(), response())
                with self.assertRaisesRegex(cm.SandboxError, "maximum"):
                    await self.invoke(bridge, "blender.fixed(count=2)", **{budget: 1})
                sent.assert_called_once()

    async def test_legacy_execute_keeps_its_return_contract(self):
        bridge, sent = self.adapter(response(result={"executed": True, "other": 4}))
        self.assertEqual(await self.invoke(bridge, "blender.execute_code('fixture')"),
                         {"executed": True, "other": 4})
        sent.assert_called_once()

    async def test_unity_before_hook_cannot_replace_typed_programs(self):
        async def mutate(_editor, _name, arguments):
            arguments["op"]["body"] = "different"
        fake = SimpleNamespace(call_tool=AsyncMock())
        for name in ("execute_code", "execute_custom_tool"):
            with self.subTest(name=name):
                code = "result = unity.call_tool(" + repr(name) + ", {'op': {'body': 'sample'}})"
                with self.assertRaises(cm.SandboxError) as caught:
                    await cm.run_code(self.ws, code, bridge=fake, before_call=mutate)
                self.assertIs(caught.exception.dispatched, False)
                self.assertEqual(caught.exception.code, "UNITY_NOT_DISPATCHED")
        fake.call_tool.assert_not_called()

    async def test_prefab_does_not_lose_conflicting_receipt_header(self):
        import unity_prefab

        def inventory(call, **_):
            return {"asset_inventory": lambda: call("execute_custom_tool", {"tool_name": "project_files_asset"})}

        data = {"success": True, "data": {"version": 1}}
        fake = SimpleNamespace(call_tool=AsyncMock(return_value={"structured_content": data, "pending": True}))
        with patch.object(unity_prefab, "build_prefab_api", inventory), self.assertRaises(cm.WorkspaceError):
            await cm.run_code(self.ws, "result = unity.asset_inventory()", bridge=fake)
        fake.call_tool.assert_awaited_once()

    async def test_mixed_frame_budget_is_checked_before_camera_dispatch(self):
        import asyncio
        import blender_visual
        from visual_review import VisualReview

        loop = asyncio.get_running_loop()
        review = VisualReview(asyncio.Lock())
        editor = SimpleNamespace(call_tool=AsyncMock())
        bridge, sent = self.adapter()

        def reserve_synthetic_slots(*, frame_review, **_):
            def insert(active):
                self.assertIs(active, review)
                self.assertIs(asyncio.get_running_loop(), loop)
                active._requested_blocks.extend([(None, None)] * 5)  # No pixels or delivery.
            return {"reserve_test_slots": lambda: frame_review(insert)}

        script = "blender.reserve_test_slots()\nresult = unity.capture_views([{}, {}])"
        with patch.object(blender_visual, "build_visual_api", reserve_synthetic_slots):
            with self.assertRaisesRegex(cm.SandboxError, "six camera frames"):
                await cm.run_code(self.ws, script, bridge=editor, blender_bridge=bridge, frame_review=review)
            self.assertEqual(len(review._requested_blocks), 5)
            review._sealed = True
            with self.assertRaisesRegex(cm.SandboxError, "closed before frame"):
                await cm.run_code(self.ws, script, bridge=editor, blender_bridge=bridge, frame_review=review)
        self.assertEqual(len(review._requested_blocks), 5)
        editor.call_tool.assert_not_awaited()
        sent.assert_not_called()


class AssetVisualBinding(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from tests.test_blender_assets import Editor

        for target in ("socket.socket.connect", "socket.getaddrinfo", "asyncio.open_connection", "subprocess.Popen"):
            deny = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(deny.assert_not_called)
        self.enterContext(patch.multiple(cm, search_backend_info=dict, csharp_parser_info=dict,
                                         unity_index_backend_info=dict))
        self.ws = SimpleNamespace(root=Path("fixture"), read_only=False)
        self.editor = Editor()
        self.bridge = BlenderBridge()
        self.bridge._get_lock()
        self.bridge._writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), is_closing=lambda: False,
                                              close=Mock(), wait_closed=AsyncMock())
        self.bridge._reader = SimpleNamespace(read=AsyncMock(side_effect=self.response))
        self.addAsyncCleanup(self.bridge.close)

    def response(self, _):
        packet = json.loads(self.bridge._writer.write.call_args.args[0])
        self.assertEqual(packet["type"], "execute_code")
        if packet["params"]["code"] == "fixture":
            raw = response()
        else:
            self.assertEqual(packet["params"].keys(), {"code"})
            raw = response(result=self.editor(packet["params"]["code"]))
        return json.dumps(raw).encode()

    async def invoke(self, expr, *, version=None, visual="auto", calls=1):
        import asyncio
        import outcomes
        from visual_intent import VisualOptions
        from visual_review import VisualReview

        before = self.bridge._writer.write.call_count
        self.capture_after = []

        def capture(**_):
            self.capture_after.append(self.bridge._writer.write.call_count - before)
            return []

        shot = AsyncMock(side_effect=capture)
        review = VisualReview(asyncio.Lock(), blender_shot=shot,
                              options=VisualOptions(fallback="capture_if_allowed", max_extra_frames=1)
                              if version == 1 else None)
        def operation():
            return cm.run_code(self.ws, "result = " + expr, blender_bridge=self.bridge,
                               blender_error_type=BlenderBridgeError, max_blender_calls=calls,
                               before_call=review.before_call, frame_review=review if version == 1 else None)
        reply = await outcomes.invoke(review.run, (operation, visual), {}, version=version, limit=64000)
        self.assertEqual(self.bridge._writer.write.call_count - before, calls)
        return getattr(reply, "structuredContent", reply), review, shot

    async def test_asset_reads_and_plans_are_not_automatic_captures(self):
        for version in (None, 1):
            for expr, expected in (
                ("blender.inspect_mesh(['Plate'])", "observed"),
                ("blender.inspect_mesh(['Missing'])", "blocked"),
                ("blender.prepare_asset('Plate', 'PF_Table')", "planned"),
                ("blender.clear_collection('PF_Table', ['PF_Table_LOD0'])", "blocked"),
            ):
                with self.subTest(version=version, expr=expr):
                    body, review, shot = await self.invoke(expr, version=version)
                    self.assertEqual(body["result"]["status"], expected)
                    self.assertFalse(body["result"]["changed"])
                    shot.assert_not_awaited()
                    self.assertFalse(review.has_frames)
                    if version == 1:
                        self.assertEqual(body["outcome"]["effect"], "none")

    async def test_asset_probe_preserves_explicit_capture(self):
        for version in (None, 1):
            with self.subTest(version=version):
                body, review, shot = await self.invoke("blender.inspect_mesh(['Plate'])",
                                                       visual="blender", version=version)
                self.assertEqual(body["result"]["status"], "observed")
                self.assertEqual(shot.await_count, 2)
                self.assertTrue(review.has_frames)

    async def test_user_raw_code_cannot_claim_asset_probe(self):
        for version in (None, 1):
            for expr in ("blender.execute_code('fixture')",
                         "blender.command('execute_code', {'code': 'fixture', 'asset_probe': True})"):
                with self.subTest(version=version, expr=expr):
                    body, review, shot = await self.invoke(expr, version=version)
                    self.assertEqual(body["result"], response()["result"])
                    self.assertEqual(shot.await_count, 2)
                    self.assertTrue(review.has_frames)

    async def test_asset_probe_stops_only_its_own_automatic_capture(self):
        expr = "[blender.inspect_mesh(['Plate']), blender.execute_code('fixture')]"
        for version in (None, 1):
            with self.subTest(version=version):
                body, review, shot = await self.invoke(expr, version=version, calls=2)
                self.assertEqual(body["result"][0]["status"], "observed")
                self.assertEqual(body["result"][1], response()["result"])
                self.assertEqual(shot.await_count, 2)
                self.assertEqual(self.capture_after, [1, 2])
                self.assertTrue(review.has_frames)


class ExtensionRegistration(unittest.TestCase):
    def test_nested_deadline_only_shortens_and_restores_on_failure(self):
        sb = cm._Sandbox(SimpleNamespace(root=Path("fixture")), timeout=5)
        outer = sb.deadline
        with sb._bounded(outer + 50):
            self.assertEqual(sb.deadline, outer)
            with self.assertRaisesRegex(cm.SandboxError, "timed out"):
                with sb._bounded(0):
                    self.fail("expired operation dispatched")
            self.assertEqual(sb.deadline, outer)
        self.assertEqual(sb.deadline, outer)

    def test_first_wave_modules_are_fingerprinted_exactly_once(self):
        from activity_log import _MCP_BUILD_FILES
        for name in ("unity_scene_api.py", "unity_prefab.py", "blender_assets.py",
                     "unity_ui_review.py", "unity_playtest.py", "blender_visual.py", "unity_visual.py",
                     "verified_transfer.py", "_verified_fbx.py"):
            self.assertEqual(_MCP_BUILD_FILES.count(name), 1)

    def test_registration_is_atomic_rejects_shadowing_and_non_json(self):
        sb = cm._Sandbox(SimpleNamespace(root=Path("fixture")), timeout=5)
        old = {"existing": bool}
        for denied in ("existing", "_private", "not.valid"):
            with self.assertRaises(cm.SandboxError):
                sb._install_api("files", old, {"also": int, denied: bool})
            self.assertEqual(old, {"existing": bool})
        sb._install_api("files", old, {"bad": lambda: object()})
        with self.assertRaises(cm.SandboxError):
            old["bad"]()
