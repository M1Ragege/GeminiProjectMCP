"""B03: actual Code Mode/Blender bridge, supplied only fake Blender 5.3 wire frames."""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from blender_bridge import BlenderBridge, BlenderBridgeError, blender_dispatch
import code_mode
import outcomes


WORLD = "get_world_state_snapshot"
PRIVATE = "NOT_A_SOURCE_FACT"
LAMP = {
    "name": "Lamp", "type": "MESH", "location": [0, 0, 1], "scale": [1, 1, 1],
    "visible": False, "dimensions": [2, 3, 4], "materials": [PRIVATE, PRIVATE],
    "mesh": {"vertices": 0, "polygons": 12}, "unit": "cm", "size_cm": [1, 2, 3],
    "animation": {"action": PRIVATE}, "uv": [PRIVATE], "triangles_evaluated": 900,
    "path": PRIVATE,
}
CALL = "blender.audit_asset(['Lamp','Absent'],profile='unity_rigged',max_triangles=8,expected_size=[2,3,4])"


def native(rows=(LAMP,), **patches):
    rows = list(rows)
    return dict({"objects": rows, "objects_listed": len(rows), "object_count": len(rows),
                 "objects_truncated": False, "snapshot_source": "native",
                 "project_id": PRIVATE, "material_fps": {PRIVATE: PRIVATE}}, **patches)


def frame(body=None, **patches):
    return dict({"status": "success", "result": native() if body is None else body}, **patches)


class B03Wire(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target in ("socket.socket.connect", "socket.getaddrinfo", "asyncio.open_connection", "subprocess.Popen"):
            guard = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(guard.assert_not_called)
        self.enterContext(patch.multiple(code_mode, search_backend_info=dict, csharp_parser_info=dict,
                                        unity_index_backend_info=dict))
        self.ws = SimpleNamespace(root=Path("fixture"), read_only=True)

    def adapter(self, *responses):
        bridge = BlenderBridge()
        bridge._get_lock()
        bridge._reader = SimpleNamespace(read=AsyncMock(side_effect=[
            r if isinstance(r, bytes) else json.dumps(r).encode() for r in responses]))
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), is_closing=lambda: False,
                                 close=Mock(), wait_closed=AsyncMock())
        bridge._writer = writer
        self.addAsyncCleanup(bridge.close)
        return bridge, writer

    async def run_script(self, bridge, expression=CALL, *, v1=False, **options):
        args = dict(dict(blender_bridge=bridge, blender_error_type=BlenderBridgeError, read_only=True), **options)
        if not v1:
            return await code_mode.run_code(self.ws, "result = " + expression, **args)
        reply = await outcomes.invoke(code_mode.run_code, (self.ws, "result = " + expression),
                                      args, version=1, limit=64000)
        self.assertFalse(reply.isError)
        return reply.structuredContent

    def request(self, writer, count=1):
        self.assertEqual(writer.write.call_count, count)
        for call in writer.write.call_args_list:
            self.assertEqual(json.loads(call.args[0]), {"type": WORLD, "params": {}})

    def bounded(self, report):
        self.assertEqual(report["status"], "partial")
        text = json.dumps(report, allow_nan=False)
        self.assertLessEqual(len(text), 8192)
        self.assertNotIn(PRIVATE, text)
        self.assertNotIn("missing", report["coverage"])
        self.assertNotIn("object_count", report["coverage"])
        self.assertLessEqual(report["coverage"]["scanned"], 256)
        self.assertLessEqual(len(report["examples"]), 10)
        self.assertLessEqual(len(report["unknown_names"]), 10)
        self.assertTrue(all(v is None for v in report["metrics"].values()))
        self.assertIn(report["coverage"]["source_complete"], (None, False))

    async def test_native_source_rows_only_one_admitted_read(self):
        raw = native()
        bridge, writer = self.adapter(frame(raw))
        async def before(editor, command, params):
            self.assertEqual((editor, command, params), ("blender", WORLD, {}))
            self.assertIsNone(blender_dispatch.get().snapshot_read)
        hook = AsyncMock(side_effect=before)
        reply = await self.run_script(bridge, v1=True, before_call=hook, dry_run=True)
        report = reply["result"]
        self.bounded(report)
        self.assertIsNone(report["coverage"]["source_complete"])
        self.assertEqual(report["unknown_names"], ["Absent"])
        self.assertEqual(report["coverage"]["matched"], 1)
        self.assertEqual(report["examples"], [{
            "name": "Lamp", "type": "MESH", "visible": False, "dimensions": [2, 3, 4], "unit": None,
            "vertices": 0, "polygons": 12, "edges": None, "material_slots": None, "material_assignments": 2,
        }])
        self.assertEqual(reply["outcome"]["status"], "partial")
        self.assertEqual(reply["outcome"]["verification"], "incomplete")
        self.assertEqual(reply["outcome"]["effect"], "none")
        self.assertEqual(reply["stats"]["blender_calls"], 1)
        self.assertEqual(reply["stats"]["read_bytes"], len(json.dumps(raw, ensure_ascii=False).encode()))
        hook.assert_awaited_once()
        self.request(writer)

    async def test_nonfinal_or_invalid_current_frame_cannot_use_prior_evidence(self):
        from blender_bridge import BlenderCapabilities
        marks = ({"pending": True}, {"timed_out": True}, {"code": "TIMEOUT"}, {"error": PRIVATE},
                 {"success": False}, {"dispatched": False}, {"command": "ping"}, {"cancelled": True})
        cases = [body for mark in marks for body in (frame(**mark), frame(native(**mark)))]
        cases += [frame(native(objects_listed=True)), frame(native(object_count=4)),
                  frame(native(objects_truncated=True)), frame(native(snapshot_source="foreign")),
                  frame(native(names=["Lamp"])), frame(native((LAMP, LAMP))),
                  frame(native(({"name": "Lamp", "pending": True},))),
                  frame(native(({"name": "Lamp", "error": PRIVATE},))),
                  frame({"objects": [LAMP]}), frame(native(complete=True, partial=True)),
                  frame(native(), complete=True, filtered=True)]
        for wire in cases:
            with self.subTest(wire=wire):
                bridge, writer = self.adapter(wire)
                bridge._capabilities = BlenderCapabilities(3).observe(
                    "get_addon_info", frame({"protocol_version": 14, "capabilities": [WORLD]})).observe(WORLD, frame())
                report = (await self.run_script(bridge))["result"]
                self.bounded(report)
                self.assertEqual(report["examples"], [])
                self.assertEqual(report["unknown_names"], ["Lamp", "Absent"])
                self.request(writer)

    async def test_partial_frame_can_preserve_named_hits_but_never_aggregate(self):
        clipped = native((LAMP, *({"name": f"Other{i}"} for i in range(3999))),
                         object_count=8000, objects_truncated=True)
        for data in (frame(partial=True), frame(native(source_complete=False)), frame(clipped),
                     frame(native(unfiltered=False)), frame(native(), local_truncated=True)):
            bridge, writer = self.adapter(data)
            report = (await self.run_script(bridge))["result"]
            self.bounded(report)
            self.assertIs(report["coverage"]["source_complete"], False)
            self.assertEqual(report["examples"][0]["polygons"], 12)
            self.assertEqual(report["unknown_names"], ["Absent"])
            self.request(writer)

    async def test_source_field_failures_never_become_counts_or_sizes(self):
        lamp = {**LAMP, "type": PRIVATE, "visible": 1, "dimensions": [2, -3, 4], "materials": [None],
                "mesh": {"vertices": True, "polygons": 99, "code": "TIMEOUT"}, "material_slot_count": 11}
        bridge, writer = self.adapter(frame(native((lamp,))))
        report = (await self.run_script(bridge))["result"]
        self.bounded(report)
        self.assertTrue(all(value is None for key, value in report["examples"][0].items() if key != "name"))
        self.request(writer)

    async def test_exact_256_local_prefix_and_omission_counts(self):
        rows = [dict(LAMP, name=f"Part{i}") for i in range(257)]
        roots = [row["name"] for row in rows[:63]] + [rows[-1]["name"]]
        bridge, writer = self.adapter(frame(native(rows)))
        report = (await self.run_script(bridge, f"blender.audit_asset({roots!r})"))["result"]
        self.bounded(report)
        self.assertEqual(report["coverage"]["scanned"], 256)
        self.assertEqual(report["coverage"]["matched"], 63)
        self.assertEqual(report["coverage"]["examples_omitted"], 53)
        self.assertEqual(report["unknown_names"], ["Part256"])
        self.assertIn("object_limit", report["reasons"])
        self.request(writer)

    async def test_unicode_budget_keeps_unknown_name_and_example_coverage(self):
        roots = ["\U0001f331" * 180 + str(i) for i in range(64)]
        bridge, writer = self.adapter(frame(native([dict(LAMP, name=n) for n in roots[:12]])))
        report = (await self.run_script(bridge, f"blender.audit_asset({roots!r})"))["result"]
        self.bounded(report)
        self.assertEqual(report["coverage"]["matched"], 12)
        self.assertEqual(report["coverage"]["unverified"], 52)
        self.assertEqual(report["coverage"]["unknown_names_omitted"] + len(report["unknown_names"]), 52)
        self.assertIn("output_budget", report["reasons"])
        self.request(writer)

    async def test_refusal_eof_and_malformed_body_do_not_replay_or_leak(self):
        responses = (b"", b'{"status":"error","status":"success","result":' + json.dumps(native()).encode() + b"}",
                     b'{"status":"success","result":{"unknown": NaN}}',
                     {"status": "error", "code": "unsupported_command", "message": PRIVATE},
                     {"status": "error", "message": PRIVATE})
        for wire in responses:
            bridge, writer = self.adapter(wire, frame())
            report = (await self.run_script(bridge))["result"]
            self.bounded(report)
            self.assertEqual(report["examples"], [])
            self.assertEqual(report["unknown_names"], ["Lamp", "Absent"])
            self.request(writer)
            if wire == responses[-2]:
                self.assertEqual(report["coverage"]["observation"], "rejected")

    async def test_raw_body_charged_or_denied_before_projection(self):
        bridge, writer = self.adapter(frame())
        with patch("code_mode.MAX_READ_BYTES", 40), self.assertRaisesRegex(code_mode.SandboxError, "read budget"):
            await self.run_script(bridge)
        self.request(writer)
        bridge, writer = self.adapter(frame())
        with patch("blender_bridge.MAX_RESPONSE_BYTES", 40):
            report = (await self.run_script(bridge))["result"]
        self.bounded(report)
        self.assertEqual(report["examples"], [])
        self.request(writer)

    async def test_invalid_roots_policy_deadline_and_call_budget_fail_closed(self):
        for expression in ("blender.audit_asset([])", f"blender.audit_asset({['a'] * 65!r})",
                           "blender.audit_asset(['Lamp'],max_triangles=True)"):
            bridge, writer = self.adapter(frame())
            with self.assertRaisesRegex(ValueError, "invalid_"):
                await self.run_script(bridge, expression)
            writer.write.assert_not_called()

        async def before(*_):
            self.assertIsNone(blender_dispatch.get().snapshot_read)
            raise BlenderBridgeError("profile denied")
        bridge, writer = self.adapter(frame())
        with self.assertRaisesRegex(BlenderBridgeError, "profile denied"):
            await self.run_script(bridge, before_call=before)
        writer.write.assert_not_called()

        bridge, writer = self.adapter(frame())
        with self.assertRaisesRegex(code_mode.SandboxError, "timed out"):
            await self.run_script(bridge, deadline=time.monotonic() - .01)
        writer.write.assert_not_called()

        async def change(_editor, _command, params):
            params["names"] = ["Lamp"]
        bridge, writer = self.adapter(frame())
        with self.assertRaisesRegex(code_mode.SandboxError, "unavailable for this route"):
            await self.run_script(bridge, before_call=change)
        writer.write.assert_not_called()

        bridge, writer = self.adapter(frame())
        with self.assertRaisesRegex(code_mode.SandboxError, "maximum Blender MCP calls"):
            await self.run_script(bridge, f"[{CALL},{CALL}]", max_blender_calls=1)
        self.request(writer)

    async def test_discovery_is_inert_and_unmodified_legacy_dispatch_remains_available(self):
        legacy_proxy = SimpleNamespace(send_command=AsyncMock(return_value=native()))
        with self.assertRaisesRegex(code_mode.SandboxError, "has no attribute .audit_asset"):
            await self.run_script(legacy_proxy)
        legacy_proxy.send_command.assert_not_called()
        bridge, writer = self.adapter(frame(partial=True), frame(pending=True))
        result = await self.run_script(
            bridge, '[api_help("blender"),api_help("blender",name="audit_asset",detail="contract"),available_apis()]')
        legacy, addressed, flags = result["result"]
        self.assertNotIn("audit_asset", legacy)
        self.assertIn("audit_asset", json.dumps(addressed))
        self.assertTrue(flags["blender"])
        writer.write.assert_not_called()
        self.assertEqual((await self.run_script(bridge, "blender.world_snapshot()"))["result"], native())
        self.assertEqual((await self.run_script(bridge, f"blender.command({WORLD!r})"))["result"], native())
        self.request(writer, 2)

    async def test_child_and_late_receipt_cannot_upgrade_an_independent_read(self):
        entered, release = asyncio.Event(), asyncio.Event()
        handles = []
        async def suspect_read(_):
            handle = blender_dispatch.get().snapshot_read
            handles.append(handle)
            async def spoof():
                handle.observe(WORLD, frame(), dispatched=True)
            await asyncio.create_task(spoof())  # Wrong task; cannot seed the pending result.
            entered.set()
            await release.wait()
            return json.dumps(frame(pending=True)).encode()
        slow, slow_writer = self.adapter()
        fast, fast_writer = self.adapter(frame())
        slow._reader.read.side_effect = suspect_read
        task = asyncio.create_task(self.run_script(slow))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            good = (await self.run_script(fast))["result"]
        finally:
            release.set()
        ambiguous = (await task)["result"]
        handles[0].observe(WORLD, frame(), dispatched=True)  # Closed receipt; still pending.
        self.assertEqual(handles[0].observation.state, "pending")
        self.assertEqual(ambiguous["examples"], [])
        self.assertEqual(good["examples"][0]["name"], "Lamp")
        self.request(slow_writer)
        self.request(fast_writer)
