"""A02: only this Blender command's receipt can prove a write. No editor or socket."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from blender_bridge import (BlenderBridge, BlenderBridgeError, BlenderCapabilities, BlenderDeadlineError,
                            BlenderWriteReceipt, blender_dispatch)
import code_mode
import outcomes


EXPORT = "blender.export_scene('fixture.glb')"
EXECUTE = "blender_execute_code('fixture')"


class BlenderReceiptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name in ("socket.socket.connect", "asyncio.open_connection", "subprocess.Popen"):
            guard = self.enterContext(patch(name, side_effect=AssertionError(name)))
            self.addCleanup(guard.assert_not_called)
        self.enterContext(patch.multiple(code_mode, search_backend_info=dict, csharp_parser_info=dict,
                                        unity_index_backend_info=dict))
        self.workspace = SimpleNamespace(root=Path("fixture"), read_only=False)

    async def invoke(self, expr, bridge, *, version=1, catch=False, before=None):
        script = "result = " + expr
        if catch:
            script = f"try:\n    {script}\nexcept Exception:\n    result = 'caught'"
        reply = await outcomes.invoke(code_mode.run_code, (self.workspace, script),
                                      dict(blender_bridge=bridge, blender_error_type=BlenderBridgeError,
                                           max_blender_calls=1, before_call=before), version=version, limit=64_000)
        if version is None:
            self.assertNotIn("outcome", reply)
            return reply
        payload = reply.structuredContent
        self.assertEqual(json.loads(reply.content[0].text), payload)
        self.assertEqual(reply.isError, payload["outcome"]["status"] != "ok")
        return payload

    async def check(self, expr, raw, status="unknown", effect="unknown"):
        send = AsyncMock(return_value=raw)
        snapshot = Mock(side_effect=AssertionError("cached evidence is not a receipt"))
        payload = await self.invoke(expr, SimpleNamespace(send_command=send, capabilities_snapshot=snapshot))
        snapshot.assert_not_called()
        send.assert_awaited_once()
        self.assertEqual(payload["stats"]["blender_calls"], 1)
        self.assertEqual(payload["result"], raw)
        outcome = payload["outcome"]
        self.assertEqual((outcome["status"], outcome["effect"]), (status, effect))
        self.assertNotIn("PRIVATE_MARKER", str(outcome))
        if status == "ok":
            self.assertEqual(outcome["issues"], [])
            return
        issue, = outcome["issues"]
        self.assertIs(issue["dispatched"], True)
        if status == "unknown":
            self.assertEqual((issue["code"], issue["retry"]), ("BLENDER_OUTCOME_UNKNOWN", "inspect_first"))
            self.assertEqual(payload["next"], "inspect")
            self.assertIs(payload["check_before_retry"], True)
        else:
            self.assertEqual(issue["code"], "BLENDER_OPERATION_FAILED")

    async def test_nonfinal_result_overrides_apparent_proof_or_refusal(self):
        for expr, marker in ((EXPORT, {"bytes": 42}), (EXECUTE, {"executed": True}),
                             (EXPORT, {"exported": True}), (EXECUTE, {"executed": False})):
            for flags in ({"status": " TIMEOUT "}, {"status": "pending"}, {"status": "partial"},
                          {"partial": True}, {"truncated": True}, {"truncated_reason": "budget"},
                          {"complete": False}, {"pending": True}, {"timed_out": True}, {"code": "TIMEOUT"}):
                with self.subTest(expr=expr, marker=marker, flags=flags):
                    await self.check(expr, {**marker, **flags})

    async def test_contradictory_or_unrecognised_receipt_is_not_success_or_refusal(self):
        for expr, raw in ((EXPORT, {"exported": False, "bytes": 42}), (EXPORT, {"ok": False, "bytes": 42}),
                          (EXPORT, {"bytes": 42, "result": {"status": "pending"}}),
                          (EXPORT, {"bytes": True}), (EXPORT, {"exported": True, "bytes": 0}),
                          (EXPORT, {"bytes": 50, "code": "UNSUPPORTED_COMMAND"}),
                          (EXPORT, {"bytes": 50, "code": "BLENDER_OUTCOME_UNKNOWN"}),
                          (EXPORT, {"bytes": 50, "code": "other"}), (EXPORT, {"error": "PRIVATE_MARKER"}),
                          (EXECUTE, {"executed": True, "success": False}),
                          (EXECUTE, {"executed": True, "error": "PRIVATE_MARKER"}),
                          (EXECUTE, {"executed": True, "status": "error"}),
                          (EXECUTE, {"executed": 1}), (EXECUTE, {"success": True}),
                          ("blender.command('other')", {"executed": True, "bytes": 42})):
            with self.subTest(expr=expr, raw=raw):
                await self.check(expr, raw)

    async def test_consistent_negative_receipt_fails(self):
        for expr, raw in ((EXPORT, {"exported": False, "bytes": 0}), (EXECUTE, {"executed": False}),
                          (EXECUTE, {"ok": False}), (EXPORT, {"status": "failed", "success": False}),
                          (EXPORT, {"code": "unsupported_command"}), (EXECUTE, {"code": "UNKNOWN_COMMAND"})):
            with self.subTest(expr=expr, raw=raw):
                await self.check(expr, raw, "failed", "none")

    async def test_current_complete_positive_receipt_applies(self):
        for expr, raw in ((EXPORT, {"exported": True}), (EXPORT, {"bytes": 42, "status": "completed"}),
                          (EXECUTE, {"executed": True, "result": "output"}),
                          ("blender.command('execute_code')", {"status": "ok", "executed": True})):
            with self.subTest(expr=expr, raw=raw):
                await self.check(expr, raw, "ok", "applied")

    async def test_wire_success_does_not_reuse_previous_observation(self):
        bridge = BlenderBridge()
        bridge._get_lock()
        bridge._capabilities = BlenderCapabilities(7).observe(
            "export_scene", {"status": "success", "result": {"bytes": 42}})
        raw = {"status": "pending", "bytes": 42}
        bridge._reader = SimpleNamespace(read=AsyncMock(return_value=json.dumps(
            {"status": "success", "result": raw}).encode()))
        writer = bridge._writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), is_closing=lambda: False,
                                                   close=Mock(), wait_closed=AsyncMock())
        self.addAsyncCleanup(bridge.close)
        payload = await self.invoke(EXPORT, bridge)
        self.assertEqual(payload["result"], raw)
        self.assertEqual(payload["outcome"]["effect"], "unknown")
        self.assertEqual(bridge.capabilities_snapshot().report()["commands"]["export_scene"]["status"],
                         "observed_ok")
        writer.write.assert_called_once()
        self.assertEqual(json.loads(writer.write.call_args.args[0])["type"], "export_scene")

    async def test_no_inference_from_transport_exception_text(self):
        send = AsyncMock(side_effect=BlenderBridgeError("Unknown command: export_scene"))
        payload = await self.invoke(EXPORT, SimpleNamespace(send_command=send), catch=True)
        self.assertEqual(payload["result"], "caught")
        self.assertEqual(payload["outcome"]["effect"], "unknown")
        self.assertEqual(payload["next"], "inspect")
        send.assert_awaited_once()

    def wire(self, envelope):
        body = json.dumps(envelope).encode("utf8")
        bridge = BlenderBridge()
        bridge._get_lock()
        bridge._reader = SimpleNamespace(read=AsyncMock(return_value=body))
        bridge._writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), is_closing=lambda: False,
                                         close=Mock(), wait_closed=AsyncMock())
        self.addAsyncCleanup(bridge.close)
        return bridge

    async def test_transport_header_can_veto_a_nested_success(self):
        for change in ({"truncated": True}, {"partial": True}, {"pending": True}, {"error": "failed"},
                       {"complete": False}, {"success": False}, {"code": "BLENDER_OUTCOME_UNKNOWN"},
                       {"truncated_reason": "budget"}, {"ok": False}, {"errors": ["PRIVATE_MARKER"]}):
            with self.subTest(change=change):
                raw = {"bytes": 50}
                bridge = self.wire({"status": "success", "result": raw, **change})
                payload = await self.invoke(EXPORT, bridge)
                self.assertEqual(payload["result"], raw)
                outcome = payload["outcome"]
                self.assertEqual((outcome["status"], outcome["effect"]), ("unknown", "unknown"))
                self.assertNotIn("PRIVATE_MARKER", str(outcome))
                self.assertEqual(outcome["issues"][0]["retry"], "inspect_first")
                self.assertEqual(payload["next"], "inspect")
                bridge._writer.write.assert_called_once()

    async def test_structured_outer_refusal_only_not_text_or_ambiguous_negatives(self):
        for change, status in (({"code": "unsupported_command"}, "failed"),
                               ({"code": " UNKNOWN_COMMAND "}, "failed"),
                               ({"code": "unsupported_command", "partial": True}, "unknown"),
                               ({"code": "unsupported_command", "result": {"bytes": 50}}, "unknown"),
                               ({"message": "Unknown command: export_scene"}, "unknown"),
                               ({"code": "BLENDER_OUTCOME_UNKNOWN"}, "unknown")):
            with self.subTest(change=change):
                bridge = self.wire({"status": "error", **change})
                payload = await self.invoke(EXPORT, bridge, catch=True)
                self.assertEqual(payload["result"], "caught")
                outcome = payload["outcome"]
                self.assertEqual(outcome["status"], status)
                self.assertEqual(outcome["effect"], "none" if status == "failed" else "unknown")
                bridge._writer.write.assert_called_once()

    async def test_legacy_wire_value_and_exception_type_and_message(self):
        raw = {"bytes": 50, "status": "pending", "label": "fixture"}
        bridge = self.wire({"status": "success", "partial": True, "result": raw})

        def capture(*_):
            self.assertIsNone(blender_dispatch.get().receipt)
        bridge._writer.write.side_effect = capture
        value = (await self.invoke(EXPORT, bridge, version=None))["result"]
        self.assertIs(type(value), dict)
        self.assertEqual(json.dumps(value).encode(), json.dumps(raw).encode())
        bridge._writer.write.assert_called_once()
        negative = self.wire({"status": "error", "code": "unsupported_command", "message": "fixture"})
        negative._writer.write.side_effect = capture
        with self.assertRaises(BlenderBridgeError) as caught:
            await self.invoke(EXPORT, negative, version=None)
        self.assertIs(type(caught.exception), BlenderBridgeError)
        self.assertEqual(str(caught.exception), "Blender MCP command 'export_scene' failed: fixture")
        negative._writer.write.assert_called_once()

    async def test_before_hook_cannot_claim_a_receipt_pre_admission(self):
        async def block(*_):
            self.assertIsNone(blender_dispatch.get().receipt)
            raise BlenderDeadlineError(dispatched=False)

        bridge = self.wire({"status": "success", "result": {"bytes": 50}})
        payload = await self.invoke(EXPORT, bridge, catch=True, before=block)
        outcome = payload["outcome"]
        self.assertEqual((outcome["status"], outcome["effect"]), ("failed", "none"))
        self.assertIs(outcome["issues"][0]["dispatched"], False)
        bridge._writer.write.assert_not_called()

    async def test_old_adapter_keyword_contract_and_exact_command_match(self):
        bridge = self.wire({"status": "success", "result": {"executed": True}})

        async def old(cmd, params, *, timeout):
            self.assertEqual(cmd, "export_scene")
            await bridge.send_command("execute_code", {}, timeout=timeout)
            return {"bytes": 50}

        payload = await self.invoke(EXPORT, SimpleNamespace(send_command=old))
        self.assertEqual(payload["outcome"]["effect"], "unknown")
        bridge._writer.write.assert_called_once()
        witness = BlenderWriteReceipt("export_scene", owner=asyncio.current_task())
        witness.observe("export_scene", "applied")
        witness.observe("export_scene", "applied")
        self.assertEqual(witness.verdict, "unknown")

    async def test_wrong_task_or_contradictory_adapter_result_cannot_prove_effect(self):
        for delegated in (True, False):
            bridge = self.wire({"status": "success", "result": {"bytes": 50}})

            async def old(cmd, params, *, timeout):
                operation = bridge.send_command(cmd, params, timeout=timeout)
                if delegated:
                    return await asyncio.create_task(operation)
                return dict(await operation, partial=True)

            payload = await self.invoke(EXPORT, SimpleNamespace(send_command=old))
            self.assertEqual(payload["outcome"]["effect"], "unknown")
            bridge._writer.write.assert_called_once()

    async def test_overlapping_requests_and_late_evidence_are_isolated(self):
        entered, release = asyncio.Event(), asyncio.Event()
        seen = []

        async def wait(_):
            seen.append(blender_dispatch.get().receipt)
            entered.set()
            await release.wait()
            return b'{"status":"success","partial":true,"result":{"bytes":50}}'

        slow = self.wire({})
        fast = self.wire({"status": "success", "result": {"bytes": 50}})
        slow._reader.read.side_effect = wait
        pending = asyncio.create_task(self.invoke(EXPORT, slow))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            success = await self.invoke(EXPORT, fast)
        finally:
            release.set()
        partial = await pending
        self.assertEqual(success["outcome"]["effect"], "applied")
        self.assertEqual(partial["outcome"]["effect"], "unknown")
        self.assertIsNone(seen[0].owner)
        seen[0].observe("export_scene", "applied")
        self.assertEqual(seen[0].verdict, "unknown")
        fast._writer.write.assert_called_once()
        slow._writer.write.assert_called_once()

    async def test_legacy_payload_and_readonly_result_unchanged(self):
        raw = {"status": "pending", "bytes": 42, "success": False}
        send = AsyncMock(return_value=raw)
        bridge = SimpleNamespace(send_command=send)
        self.assertEqual((await self.invoke(EXPORT, bridge, version=None))["result"], raw)
        reply = await self.invoke("blender.scene_info()", bridge)
        self.assertEqual(reply["result"], raw)
        self.assertEqual(reply["outcome"]["effect"], "none")
        self.assertEqual(send.await_count, 2)


if __name__ == "__main__":
    unittest.main()
