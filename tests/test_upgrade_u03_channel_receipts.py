"""U03/U04: the same RPC cannot both confirm and deny an operation."""
import json
import unittest
from unittest.mock import patch

if __package__:
    from . import test_upgrade_u03 as batch, test_upgrade_u04_runtime as compile_cases
else:
    import test_upgrade_u03 as batch
    import test_upgrade_u04_runtime as compile_cases


def wire(structured, *texts):
    return {"structured_content": structured, "content": [
        {"type": "text", "text": text if isinstance(text, str) else json.dumps(text)} for text in texts
    ]}


class ChannelReceipts(unittest.IsolatedAsyncioTestCase):
    execute = batch.UnityBatchRuntime.execute

    def test_conflicting_or_incomplete_status_is_never_a_write_receipt(self):
        truncated = wire(batch.OK, batch.OK)
        truncated["content"][0]["truncated"] = True
        for raw in (
            wire(batch.OK, batch.DENIED), wire(batch.DENIED, batch.OK),
            wire(batch.OK, {"result": batch.DENIED}), wire({"result": batch.OK}, {"ok": False}),
            wire(batch.OK, {"result": json.dumps(batch.DENIED)}),
            wire(batch.OK, {"isError": True}), wire(batch.OK, {"is_error": True}),
            wire(batch.OK, {"error": "untrusted_detail"}), wire(batch.OK, {"ok": 1}),
            wire(batch.OK, {"complete": False}), wire(batch.OK, {"partial": True}),
            wire(batch.OK, {"truncated": True}), wire(batch.OK, {"structured_truncated": True}),
            wire(batch.OK, batch.OK, batch.DENIED), wire(batch.OK, '{"success":false,"success":true}'),
            wire(batch.OK, "{"), truncated,
        ):
            for native in (True, False):
                with self.subTest(raw=raw, native=native):
                    result = batch.verdict(batch.row(raw) if native else raw, native=native)
                    self.assertIsNone(result.operation_ok)
                    self.assertIs(result.dispatched, True)
                    self.assertFalse(result.retry_safe)
                    self.assertEqual(result.code, "UNITY_OUTCOME_UNKNOWN")

    def test_matching_statuses_ignore_different_game_values_and_prose(self):
        for text in (
            {"ok": True}, {"success": "True", "data": {"success": False}},
            {"result": {"success": True, "message": "ERR: log"}},
            {"success": True, "result": {"success": False}},
            {"data": {"success": False}}, {"message": "ERR: example"}, "ERR: user log",
        ):
            with self.subTest(text=text):
                self.assertTrue(batch.verdict(wire(batch.OK, text), as_json=True).operation_ok)
        self.assertEqual(batch.verdict(wire(batch.DENIED, {"ok": False})).code, "UNITY_OPERATION_FAILED")

    async def test_no_unsent_tail_after_conflict_even_when_stop_is_false(self):
        for native in (False, True):
            for stop in (False, True):
                for reverse in (False, True):
                    with self.subTest(native=native, stop=stop, reverse=reverse):
                        raw = wire(batch.DENIED, batch.OK) if reverse else wire(batch.OK, {"result": batch.DENIED})
                        first = batch.native_reply(batch.row(raw), *([batch.row(batch.OK)] * 24)) if native else raw
                        calls = [batch.WRITE] + [batch.READ] * (25 if native else 1)
                        report, rpc, _ = await self.execute(calls, first, native=native, stop=stop, catch=True)
                        self.assertEqual(report["caught"], "UNITY_OUTCOME_UNKNOWN")
                        self.assertEqual(report["outcome"]["status"], "unknown")
                        self.assertEqual([i["code"] for i in report["outcome"]["issues"]], [report["caught"]])
                        rpc.assert_awaited_once()
                        if native:
                            self.assertEqual(len(rpc.await_args.args[1]["commands"]), 25)


class CompileReceipts(compile_cases.OfflineFixture):
    path = compile_cases.CompileRuntime.path
    legacy = compile_cases.CompileRuntime.legacy
    current = compile_cases.CompileRuntime.current

    def setUp(self):
        super().setUp()
        self.ws.create_file(self.path, "class Item {}")

    def channels(self, step, text):
        editor = compile_cases.CompileEditor(self.root)
        send = editor.call_tool

        async def dispatch(*args, **kwargs):
            result = await send(*args, **kwargs)
            if step is None or editor.calls[-1] == step:
                result["content"] = wire(None, text)["content"]
            return result

        editor.call_tool = dispatch
        return editor

    async def test_conflict_never_verifies_or_consumes_a_dirty_revision(self):
        steps = [compile_cases.CLEAR, compile_cases.REFRESH, compile_cases.GET]
        for index, step in enumerate(steps):
            for text in ({"success": False}, {"result": {"ok": False}}, {"complete": False}):
                with self.subTest(step=step, text=text):
                    editor = self.channels(step, text)
                    with patch.object(self.ws, "acknowledge_dirty_cs", return_value=[]) as ack:
                        reply = await self.current(editor, "unity.refresh_and_check()")
                    self.assertEqual(editor.calls, steps[:index + 1])
                    ack.assert_not_called()
                    self.assertTrue(reply.isError)
                    self.assertFalse(reply.structuredContent.get("result", {}).get("compile_verified", False))
                    self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    async def test_status_only_confirmation_allows_the_proven_compile_once(self):
        editor = self.channels(None, {"success": True, "data": {"display": "summary"}})
        with patch.object(self.ws, "acknowledge_dirty_cs", wraps=self.ws.acknowledge_dirty_cs) as ack:
            reply = await self.current(editor, "unity.refresh_and_check()")
        self.assertFalse(reply.isError)
        self.assertTrue(reply.structuredContent["result"]["compile_verified"])
        self.assertEqual(editor.calls, [compile_cases.CLEAR, compile_cases.REFRESH, compile_cases.GET])
        ack.assert_called_once()
        self.assertEqual(self.ws.dirty_cs_files(), [])
