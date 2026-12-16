"""B01/B04: current wire evidence only. Fake streams, no network or live editors."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from blender_bridge import (BlenderBridge, BlenderBridgeError, BlenderCapabilities,
                            CAPABILITY_TTL_SECONDS, blender_dispatch, blender_write_verdict)
import code_mode
import outcomes


WORLD = "get_world_state_snapshot"
RNA = "bpy_api_lookup"
INFO = "get_addon_info"
LAMP = {"objects": [{"name": "Lamp", "unused": "PRIVATE_MARKER"}]}
MESH = {"properties": [{"identifier": "vertices"}]}
READ = "blender.world_snapshot(names=['Lamp','Absent'],fields=[])"
LOOKUP = "blender_bpy_lookup('Mesh',member='Absent')"
FLAGS = ({"pending": True}, {"timed_out": True}, {"code": "TIMEOUT"}, {"partial": True},
         {"error": "PRIVATE_MARKER"}, {"operation_ok": False}, {"truncated": True},
         {"complete": False}, {"code": "BLENDER_OUTCOME_UNKNOWN"}, {"isError": True})


def wire(payload, **flags):
    return {"status": "success", "result": payload, **flags}


def ambiguous(payload):
    for flags in FLAGS:
        yield wire(payload, **flags)
        yield wire(dict(payload, **flags))


def item(state, name):
    return state.report([name])["commands"][name]


class CapabilityEvidenceTests(unittest.TestCase):
    def test_nonfinal_cannot_seed_writes_or_reads(self):
        for name, data in (("export_scene", {"bytes": 50}), ("execute_code", {"executed": True}),
                           (WORLD, LAMP), (RNA, MESH), ("ping", {"pong": True})):
            for response in ambiguous(data):
                with self.subTest(name=name, response=response):
                    observed = BlenderCapabilities(9).observe(name, response)
                    self.assertEqual(item(observed, name)["status"], "unknown")
                    if name in ("export_scene", "execute_code"):
                        self.assertEqual(blender_write_verdict(name, response), "unknown")
            ok = BlenderCapabilities(9).observe(name, wire(data))
            self.assertEqual(item(ok, name)["status"], "observed_ok")

    def test_current_refusal_must_be_unambiguous_and_command_specific(self):
        for fields in ({"code": "unsupported_command"}, {"message": "Unknown command type: export_scene"}):
            denied = dict(status="error", **fields)
            known = BlenderCapabilities().observe("export_scene", denied)
            self.assertEqual(item(known, "export_scene")["status"], "unavailable")
            for conflict in (dict(pending=True), dict(partial=True), dict(result={"bytes": 50}),
                             dict(success=True), dict(code="TIMEOUT"), dict(command="ping")):
                current = BlenderCapabilities().observe("export_scene", {**denied, **conflict})
                self.assertEqual(item(current, "export_scene")["status"], "unknown")

    def test_manifest_and_prior_evidence_have_independent_original_expiries(self):
        manifest = {"protocol_version": 14, "capabilities": ["ping"]}
        forged = dict(manifest, capabilities=["export_scene"])
        with patch("blender_bridge.time") as clock:
            clock.monotonic.return_value = 1.
            base = BlenderCapabilities(7).observe(INFO, wire(manifest))
            clock.monotonic.return_value = 5.
            ok = base.observe("export_scene", wire({"bytes": 50}))
            no = base.observe("export_scene", {"status": "error", "code": "unknown_command"})
            clock.monotonic.return_value = 10.
            for response in (*ambiguous(forged), {"status": "success"}, wire(None), wire({}),
                             wire(dict(forged, capabilities_count=2)), wire(forged, commands_truncated=True)):
                fresh = BlenderCapabilities().observe(INFO, response)
                self.assertFalse(fresh.metadata_fresh)
                self.assertEqual(item(fresh, "export_scene")["status"], "unknown")
                for prior in (base, ok, no):
                    state = prior.observe(INFO, response).observe("export_scene", wire({"bytes": 7}, pending=True))
                    self.assertEqual(state.report(), prior.report())
                    self.assertEqual(item(state, "ping")["age_ms"], 9000)
            clock.monotonic.return_value = 1 + CAPABILITY_TTL_SECONDS
            self.assertFalse(ok.metadata_fresh)
            self.assertEqual(item(ok, "export_scene")["age_ms"], int((CAPABILITY_TTL_SECONDS - 4) * 1000))
            changed = ok.observe(INFO, wire(dict(manifest, protocol_version=15)))
            self.assertEqual(item(changed, "export_scene")["status"], "unknown")
            clock.monotonic.return_value = 5 + CAPABILITY_TTL_SECONDS
            for expired in (ok, no):
                expired = expired.observe(INFO, wire(forged, partial=True))
                expired = expired.observe("export_scene", wire({"bytes": 50, "timed_out": True}))
                self.assertEqual(item(expired, "export_scene")["status"], "unknown")


class ProjectedReadTests(unittest.IsolatedAsyncioTestCase):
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
        bridge._reader = SimpleNamespace(read=AsyncMock(side_effect=[json.dumps(r).encode() for r in responses]))
        bridge._writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), is_closing=lambda: False,
                                         close=Mock(), wait_closed=AsyncMock())
        self.addAsyncCleanup(bridge.close)
        return bridge

    async def run_script(self, adapter, expression, *, v1=True, before=None, calls=1):
        reply = await outcomes.invoke(code_mode.run_code, (self.ws, "result = " + expression),
                                      dict(blender_bridge=adapter, blender_error_type=BlenderBridgeError,
                                           before_call=before, max_blender_calls=calls, read_only=True),
                                      version=1 if v1 else None, limit=64000)
        if not v1:
            self.assertNotIn("outcome", reply)
            return reply["result"]
        self.assertFalse(reply.isError)
        self.assertEqual(json.loads(reply.content[0].text), reply.structuredContent)
        return reply.structuredContent

    async def test_wire_header_or_body_veto_is_charged_once_without_false_absence(self):
        for name, expr, body in ((WORLD, READ, LAMP), (RNA, LOOKUP, MESH)):
            for response in ambiguous(body):
                with self.subTest(name=name, response=response):
                    bridge = self.adapter(response)
                    result = await self.run_script(bridge, expr)
                    self.assertEqual(result["stats"]["blender_calls"], 1)
                    self.assertEqual(result["stats"]["read_bytes"],
                                     len(json.dumps(response["result"], ensure_ascii=False).encode()))
                    self.assertNotIn("PRIVATE_MARKER", json.dumps(result))
                    self.assertEqual(result["outcome"]["verification"], "incomplete")
                    self.assertEqual(result["outcome"]["status"], "partial")
                    payload = result["result"]
                    self.assertTrue(payload["truncated"])
                    if name == WORLD:
                        self.assertEqual(payload["objects"], [{"name": "Lamp"}])
                        self.assertEqual((payload["missing"], payload["unknown_names"]), ([], ["Absent"]))
                    else:
                        self.assertIn(payload["reason_code"], ("upstream_error", "upstream_incomplete"))
                    bridge._writer.write.assert_called_once()
                    self.assertEqual(json.loads(bridge._writer.write.call_args.args[0])["type"], name)

    async def test_clean_current_reads_after_uncertain_reads_do_not_inherit_the_veto(self):
        responses = [wire(LAMP, partial=True), wire(LAMP), wire(MESH, pending=True), wire(MESH)]
        bridge = self.adapter(*responses)
        script = f"[{READ}, {READ}, {LOOKUP.replace('Absent', 'vertices')}, {LOOKUP}]"
        a, b, c, d = await self.run_script(bridge, script, v1=False, calls=4)
        self.assertTrue(a["truncated"])
        self.assertEqual(b["missing"], ["Absent"])
        self.assertEqual(c["items"][0]["name"], "vertices")
        self.assertEqual(c["reason_code"], "upstream_incomplete")
        self.assertEqual(d["reason_code"], "unknown_member")
        self.assertFalse(d["truncated"])
        self.assertEqual(bridge._writer.write.call_count, 4)

    async def test_unprojected_shapes_and_exceptions_are_unchanged(self):
        for name, expr, data in ((WORLD, "blender.world_snapshot()", LAMP), (RNA, "blender.bpy_lookup('Mesh')", MESH)):
            bridge = self.adapter(wire(data, partial=True), wire(data, pending=True), wire(data, timed_out=True),
                                  {"status": "error", "message": "fixture"})
            self.assertEqual(await bridge.send_command(name), data)
            self.assertEqual(await self.run_script(bridge, expr, v1=False), data)
            self.assertEqual(await self.run_script(bridge, f"blender.command({name!r})", v1=False), data)
            with self.assertRaisesRegex(BlenderBridgeError, "fixture"):
                await self.run_script(bridge, expr, v1=False)
            self.assertEqual(bridge._writer.write.call_count, 4)

    async def test_legacy_adapters_only_see_the_old_keywords_and_current_body(self):
        async def old(cmd, params, *, timeout):
            return dict(LAMP if cmd == WORLD else MESH, timed_out=True)
        adapter = SimpleNamespace(send_command=old)
        for expr in (LOOKUP, READ):
            payload = await self.run_script(adapter, expr)
            self.assertTrue(payload["result"]["truncated"])
            self.assertEqual(payload["outcome"]["verification"], "incomplete")

    async def test_before_denial_legacy_callbacks_and_unrelated_dispatch(self):
        async def denied(*_):
            self.assertIsNone(blender_dispatch.get().read_veto)
            failure = BlenderBridgeError("deadline")
            failure.dispatched = False
            raise failure

        for expr in (READ, LOOKUP):
            bridge = self.adapter(wire(LAMP))
            with self.assertRaisesRegex(BlenderBridgeError, "deadline"):
                await self.run_script(bridge, expr, before=denied)
            bridge._writer.write.assert_not_called()

        for child in (True, False):
            bridge = self.adapter(wire(LAMP))

            async def old(cmd, params, *, timeout):
                if child:
                    return await asyncio.create_task(bridge.send_command(cmd, params, timeout=timeout))
                return await bridge.send_command("get_scene_info", {}, timeout=timeout)

            result = await self.run_script(SimpleNamespace(send_command=old), READ)
            self.assertEqual(result["result"]["unknown_names"], ["Absent"])
            bridge._writer.write.assert_called_once()

    async def test_late_veto_cannot_contaminate_another_read(self):
        entered, release = asyncio.Event(), asyncio.Event()
        seen = []

        async def wait(_):
            seen.append(blender_dispatch.get().read_veto)
            entered.set()
            await release.wait()
            return json.dumps(wire(LAMP, pending=True)).encode()

        slow, fast = self.adapter(), self.adapter(wire(LAMP))
        slow._reader.read.side_effect = wait
        task = asyncio.create_task(self.run_script(slow, READ))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            confirmed = await self.run_script(fast, READ)
        finally:
            release.set()
        partial = await task
        self.assertIsNone(seen[0].owner)
        seen[0].observe(WORLD, False)
        self.assertIs(seen[0].blocked, True)
        self.assertEqual(confirmed["result"]["missing"], ["Absent"])
        self.assertEqual(partial["result"]["unknown_names"], ["Absent"])
        fast._writer.write.assert_called_once()
        slow._writer.write.assert_called_once()

    async def test_fresh_uncertain_metadata_and_write_do_not_seed_probes(self):
        for flag in (dict(code="TIMEOUT"), dict(pending=True), dict(error="PRIVATE_MARKER")):
            response = wire({"protocol_version": 14, "capabilities": ["export_scene"]}, **flag)
            bridge = self.adapter(wire({"bytes": 50}, **flag), response)
            self.assertEqual(await bridge.send_command("export_scene"), {"bytes": 50})
            reply = await self.run_script(bridge, "blender.addon_info(probe=True,commands=['export_scene'])")
            self.assertEqual(reply["result"]["commands"]["export_scene"]["status"], "unknown")
            self.assertEqual(reply["outcome"]["verification"], "incomplete")
            self.assertEqual(bridge._writer.write.call_count, 2)


if __name__ == "__main__":
    unittest.main()
