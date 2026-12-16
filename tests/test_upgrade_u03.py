"""U03: no live MCP transport, server, launcher, editor or user files."""

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

import outcomes
from code_mode import _detect_unity_logical_error, run_code
from unity_batch_outcome import normalize_unity_item
from unity_bridge import UnityBridgeError, unconfirmed_mutation_result


def verdict(raw, *, native=False, as_json=False, readonly=False, detect=_detect_unity_logical_error):
    return normalize_unity_item(
        25, "fixture", raw, native=native, as_json=as_json, readonly=readonly,
        detect=detect, unconfirmed=unconfirmed_mutation_result,
    )


class UnityBatchVerdicts(unittest.TestCase):
    def test_known_failure_has_one_verdict_before_formatting(self):
        denied = {"success": False, "message": "untrusted_detail"}
        for native, raw in (
            (True, {"callSucceeded": False, "error": "untrusted_detail"}),
            (True, {"callSucceeded": True, "result": denied}),
            (True, {"ok": True, "result": json.dumps(denied)}),
            (True, {"success": True, "result": {"structured_content": denied}}),
            (False, {"structured_content": denied, "content": []}),
            (False, {"content": [{"type": "text", "text": json.dumps(denied)}]}),
            (False, {"structured_content": {"result": denied}}),
            (False, {"isError": True, "content": [{"type": "text", "text": "untrusted_detail"}]}),
            (False, denied),
        ):
            for as_json in (True, False):
                with self.subTest(native=native, raw=raw, as_json=as_json):
                    detect = Mock(wraps=_detect_unity_logical_error)
                    before = deepcopy(raw)
                    item = verdict(raw, native=native, as_json=as_json, detect=detect)
                    detect.assert_called_once()
                    self.assertEqual(raw, before)
                    self.assertNotIn("untrusted_detail", repr(item))
                    legacy = {"index": 25, "name": "fixture", "ok": False}
                    self.assertEqual(item.fields(extended=False), legacy)
                    self.assertEqual(item.fields(extended=True), dict(
                        legacy, transport_ok=True, operation_ok=False, dispatched=True,
                        retry_safe=False, code="UNITY_OPERATION_FAILED",
                    ))

    def test_single_result_text_wrapper_is_decoded_but_user_results_are_opaque(self):
        for text, expected in (('{"success":false}', False), ('{"success":true}', True),
                               ("{", None), ("  ", None)):
            for readonly in (True, False):
                for as_json in (True, False):
                    with self.subTest(text=text, readonly=readonly, as_json=as_json):
                        raw = {"structured_content": {"result": text}}
                        item = verdict(raw, readonly=readonly, as_json=as_json)
                        self.assertIs(item.operation_ok, expected)
                        if expected is False:
                            self.assertEqual(item.code, "UNITY_OPERATION_FAILED")
                        if expected is None and not readonly:
                            self.assertEqual(item.code, "UNITY_OUTCOME_UNKNOWN")
        busy = {"success": False, "message": "Domain reload in progress"}
        for data in (busy, {"result": json.dumps(busy)}):
            reply = {"success": True, "data": data, "message": "ERR: Domain reload in progress"}
            self.assertTrue(verdict({"structured_content": reply}).operation_ok)

    def test_only_status_at_the_unity_boundary_counts(self):
        user_result = {"isError": True, "success": False, "message": "ERR: user log"}
        for projected in (
            {"success": True, "data": {"result": user_result}},
            {"success": "True", "message": "ERR: example", "result": user_result},
            {"ok": True, "data": user_result},  # legacy manage_gameobject response
            {"result": {"success": True, "data": {"result": "ERR: user text"}}},
        ):
            for native in (True, False):
                raw = ({"callSucceeded": True, "result": projected} if native else
                       {"content": [{"type": "text", "text": json.dumps(projected)}]})
                with self.subTest(native=native, projected=projected):
                    item = verdict(raw, native=native)
                    self.assertIs(item.operation_ok, True)
                    self.assertIsNone(item.code)
                    self.assertFalse(item.retry_safe)

    def test_legacy_read_data_is_not_positive_evidence_of_a_write(self):
        for value in ({"scene": "Fixture"}, {"data": {"success": True}}, [1, 2], "done", 0):
            for native in (True, False):
                raw = ({"callSucceeded": True, "result": value} if native else
                       {"structured_content": value, "content": []})
                with self.subTest(native=native, value=value):
                    self.assertIs(verdict(raw, native=native, readonly=True).operation_ok, True)
                    self.assertEqual(verdict(raw, native=native).code, "UNITY_OUTCOME_UNKNOWN")
        image = {"content": [{"type": "image", "data_omitted": True}]}
        self.assertTrue(verdict(image, readonly=True).operation_ok)
        self.assertIsNone(verdict(image, as_json=True, readonly=True).operation_ok)

    def test_missing_or_invalid_reply_is_not_a_confirmed_refusal(self):
        for native, raw, suffix in (
            (True, None, "MISSING"),
            (True, {"callSucceeded": True}, "MISSING"),
            (True, {"callSucceeded": True, "result": {}}, "MISSING"),
            (True, {"callSucceeded": "true", "result": {"success": True}}, "INVALID"),
            (True, {"ok": True, "callSucceeded": False}, "INVALID"),
            (True, {"tool": "other", "callSucceeded": True, "result": {"success": True}}, "INVALID"),
            (False, {"content": []}, "MISSING"),
            (False, {"structured_truncated": True, "structured_content": {"success": True}}, "MISSING"),
            (False, {"content": [{"type": "text", "text": '{"success":true}', "truncated": True}]}, "MISSING"),
            (False, {"content": [{"type": "text", "text": "{"}]}, "INVALID"),
            (False, {"structured_content": {"success": 1}}, "INVALID"),
        ):
            with self.subTest(native=native, raw=raw):
                unknown = verdict(raw, native=native)
                self.assertIsNone(unknown.operation_ok)
                self.assertFalse(unknown.retry_safe)
                self.assertEqual(unknown.code, "UNITY_OUTCOME_UNKNOWN")
                if raw is None:
                    self.assertIsNone(unknown.dispatched)
                read = verdict(raw, native=native, readonly=True)
                self.assertIsNone(read.operation_ok)
                self.assertTrue(read.retry_safe)
                self.assertEqual(read.code, "UNITY_BATCH_RESULT_" + suffix)

    def test_conflicts_cannot_turn_an_ambiguous_mutation_into_success(self):
        for native, raw in (
            (False, {"structured_content": {"ok": False, "success": True}}),
            (False, {"success": False, "structured_content": {"success": True}}),
            (False, {"structured_content": {"success": True}, "truncated": "true"}),
            (False, {"structured_content": {"success": True, "truncated": "true"}}),
            (False, {"structured_content": {"result": '{"success":false,"success":true}'}}),
            (True, {"callSucceeded": True, "result": '{"success":false,"success":true}'}),
            (True, {"callSucceeded": True, "isError": True, "result": {"success": True}}),
            (True, {"callSucceeded": False, "result": {"success": True}}),
            (True, {"callSucceeded": True, "error": "Editor is reloading", "result": {"success": True}}),
            (False, {"structured_content": {"isError": "true", "success": True}}),
            (False, {"structured_content": {"success": True}, "isError": "false"}),
            (False, {"structured_content": {"success": True}, "contents": None}),
            (False, {"tool": "other", "structured_content": {"success": True}}),
            (True, {"callSucceeded": True, "result": {"success": True}, "truncated": True}),
            (True, {"callSucceeded": True, "result": {"success": True, "truncated": True}}),
            (True, {"callSucceeded": True, "result": {"tool": "other", "structured_content": {"ok": True}}}),
        ):
            with self.subTest(native=native, raw=raw):
                item = verdict(raw, native=native)
                self.assertIsNone(item.operation_ok)
                self.assertEqual(item.code, "UNITY_OUTCOME_UNKNOWN")
                self.assertFalse(item.retry_safe)

    def test_not_ready_writes_remain_unknown_even_inside_a_complete_native_batch(self):
        busy = {"success": False, "message": "Domain reload in progress"}
        for native, raw in (
            (True, {"callSucceeded": False, "error": "Editor is reloading"}),
            (True, {"callSucceeded": False, "result": json.dumps(busy)}),
            (True, {"callSucceeded": False, "result": {"structured_content": busy}}),
            (True, {"callSucceeded": False, "result": {"ok": False, "message": busy["message"]}}),
            (True, {"callSucceeded": True, "result": {"ok": False, "message": busy["message"]}}),
            (True, {"ok": False, "message": busy["message"]}),
            (False, {"ok": False, "message": busy["message"]}),
            (False, {"structured_content": {"ok": False, "message": busy["message"]}}),
            (True, {"callSucceeded": True, "result": busy}),
            (True, {"callSucceeded": True, "result": json.dumps(busy)}),
            (False, {"structured_content": busy}),
            (False, {"structured_content": {"result": busy}}),
        ):
            with self.subTest(native=native, raw=raw):
                item = verdict(raw, native=native)
                self.assertIsNone(item.operation_ok)
                self.assertEqual(item.code, "UNITY_OUTCOME_UNKNOWN")
                self.assertFalse(item.retry_safe)


READ = ("manage_scene", {"action": "get_active"})
WRITE = ("manage_gameobject", {"action": "create"})
OK = {"success": True, "data": {"result": {"success": False}}}
DENIED = {"success": False, "message": "untrusted_detail"}


def envelope(value):
    return {"structured_content": value, "content": []}


def native_reply(*rows):
    return envelope({"data": {"results": list(rows)}})


def row(value):
    return {"callSucceeded": True, "result": value}


class UnityBatchRuntime(unittest.IsolatedAsyncioTestCase):
    """Exercise the sandbox and outcome boundary with strictly scripted RPCs."""

    async def execute(self, calls, *replies, native, stop=False, version=1, catch=False):
        rpc = AsyncMock(side_effect=replies)
        bridge = SimpleNamespace(url="offline", supports_tool=AsyncMock(return_value=native), call_tool=rpc)
        ws = SimpleNamespace(root=Path.cwd() / "SyntheticProject")
        telemetry = {}
        code = f"result=unity.batch({calls!r},stop_on_error={stop!r})"

        async def script():
            try:
                reply = await run_code(ws, code, bridge=bridge, error_type=UnityBridgeError,
                                       telemetry_sink=telemetry)
            except UnityBridgeError as exc:
                if not catch:
                    raise
                return {"caught": exc.code, "message": str(exc)}
            self.assertFalse(catch, "expected a terminal failure")
            return reply

        response = await outcomes.invoke(script, (), {}, version=version, limit=64000)
        self.assertEqual(rpc.await_count, len(replies))
        if version is None:
            self.assertNotIn("outcome", response)
            return response, rpc, telemetry
        report = response.structuredContent
        self.assertEqual(json.loads(response.content[0].text), report)
        self.assertEqual(response.isError, report["outcome"]["status"] != "ok")
        self.assertNotIn("untrusted_detail", json.dumps([report, telemetry]))
        return report, rpc, telemetry

    async def test_mixed_result_and_legacy_shapes_before_json_formatting(self):
        for native in (True, False):
            for as_json in (True, False):
                for version in (None, 1):
                    with self.subTest(native=native, as_json=as_json, version=version):
                        calls = [dict(name=n, arguments=a, as_json=as_json) for n, a in (WRITE, READ)]
                        replies = ([native_reply(row(DENIED), row(OK))] if native
                                   else [envelope(DENIED), envelope(OK)])
                        report, rpc, sink = await self.execute(calls, *replies, native=native, version=version)
                        first, second = report["result"]
                        self.assertEqual([(r["index"], r["ok"]) for r in (first, second)], [(0, False), (1, True)])
                        self.assertEqual((second["result"] if as_json else second["result"]["structured_content"]), OK)
                        self.assertEqual(len(sink["unity_errors"]), 1)
                        if native:
                            self.assertFalse(rpc.await_args.args[1]["parallel"])
                        if version is None:
                            self.assertEqual(set(first), {"index", "name", "ok", "error"})
                            self.assertEqual(set(second), {"index", "name", "ok", "result"})
                        else:
                            self.assertTrue(first["transport_ok"] and first["dispatched"])
                            self.assertIs(first["operation_ok"], False)
                            self.assertFalse(first["retry_safe"])
                            self.assertTrue(second["retry_safe"])
                            self.assertEqual(first["code"], "UNITY_OPERATION_FAILED")
                            outcome = report["outcome"]
                            self.assertEqual((outcome["status"], outcome["effect"]), ("partial", "none"))
                            self.assertEqual([i["code"] for i in outcome["issues"]], [first["code"]])

    async def test_native_ambiguous_envelope_never_sends_the_26th_write(self):
        rows = [row(OK)] * 25
        good = {"results": rows}
        bad = {"results": [row(DENIED)] * 25}
        plain = json.dumps(good)

        def text(*messages):
            return {"content": [{"type": "text", "text": t} for t in messages]}

        for raw in (
            text(plain.replace('"success": true', '"success": false, "success": true', 1)),
            text(plain, "BROKEN"),
            text(plain, json.dumps(bad)),
            {**text(json.dumps(bad)), "structured_content": good},
            {**envelope(good), "tool": "other"},
            {**envelope(good), "ok": False},
            envelope({"success": "false", "message": "Domain reload in progress", "data": good}),
            envelope({"error": "Editor is reloading", "data": good}),
            envelope({"data": dict(good, success=False)}),
            envelope({"data": dict(good, ok=False)}),
            envelope({"success": True, "data": dict(good, ok=False)}),
            envelope({"results": bad["results"], "data": good}),
        ):
            with self.subTest(case=str(raw)[:65]):
                report, rpc, _ = await self.execute([WRITE] * 26, raw, native=True, catch=True)
                self.assertEqual((report["caught"], report["next"]), ("UNITY_OUTCOME_UNKNOWN", "inspect"))
                self.assertEqual(report["outcome"]["status"], "unknown")
                self.assertEqual([e["code"] for e in report["outcome"]["issues"]], ["UNITY_OUTCOME_UNKNOWN"])
                rpc.assert_awaited_once()

    async def test_native_whole_json_and_consistent_sources_preserve_known_partial_result(self):
        mixed = {"success": False, "data": {"results": [row(DENIED), row(OK)]}}
        text = {"type": "text", "text": json.dumps(mixed)}
        for raw in (
            {"content": [text]},
            {"structured_content": mixed, "content": [text]},
            {"structured_content": mixed, "content": [{"type": "text", "text": "Batch summary"}]},
        ):
            with self.subTest(keys=tuple(raw)):
                report, _, _ = await self.execute([WRITE, READ], raw, native=True)
                self.assertEqual([r["ok"] for r in report["result"]], [False, True])
                self.assertEqual(report["outcome"]["status"], "partial")
                self.assertEqual(len(report["outcome"]["issues"]), 1)

    async def test_opt_in_native_dispatch_failure_never_returns_upstream_diagnostics(self):
        for call, code, sent, retry in (
            (READ, "UNITY_RETRY_EXHAUSTED", True, "safe_read"),
            (WRITE, "UNITY_NOT_DISPATCHED", False, "after_fix"),
        ):
            with self.subTest(code=code):
                exc = UnityBridgeError("untrusted_detail", code=code, dispatched=sent, retry=retry)
                report, _, _ = await self.execute([call, call], exc, native=True, catch=True)
                self.assertEqual(report["caught"], code)
                self.assertEqual([e["code"] for e in report["outcome"]["issues"]], [code])

    async def test_native_25_and_26_keep_indices_and_only_send_requested_tail(self):
        for total in (25, 26):
            for stop in (True, False):
                with self.subTest(total=total, stop=stop):
                    replies = [native_reply(row(DENIED), *([row(OK)] * 24))]
                    if not stop and total == 26:
                        replies.append(envelope(OK))
                    report, rpc, _ = await self.execute([READ, WRITE] + [READ] * (total - 2), *replies,
                                                        native=True, stop=stop, catch=stop)
                    self.assertEqual(rpc.await_args_list[0].args[0], "batch_execute")
                    self.assertEqual(len(rpc.await_args_list[0].args[1]["commands"]), 25)
                    self.assertIs(rpc.await_args_list[0].args[1]["fail_fast"], stop)
                    self.assertEqual(report["outcome"]["status"], "partial")
                    self.assertEqual(report["outcome"]["effect"], "applied")
                    if stop:
                        self.assertEqual(report["caught"], "UNITY_OPERATION_FAILED")
                    else:
                        self.assertEqual([r["index"] for r in report["result"]], list(range(total)))

    async def test_stop_uses_raw_result_even_in_sequential_json_mode(self):
        calls = [dict(name=WRITE[0], arguments=WRITE[1], as_json=True), READ]
        report, _, _ = await self.execute(calls, envelope({"result": json.dumps(DENIED)}),
                                          native=False, stop=True, catch=True)
        self.assertEqual(report["caught"], "UNITY_OPERATION_FAILED")
        self.assertEqual(report["outcome"]["status"], "failed")

    async def test_uncertain_writes_are_terminal_even_after_an_earlier_refusal(self):
        for replies, native, stop in (
            ([native_reply(row(DENIED), row(None))], True, True),
            ([native_reply(row(OK))], True, False),
            ([envelope({"data": {"results": [row(OK)] * 25, "truncated": True}})], True, False),
            ([{"content": [{"type": "text", "text": json.dumps({"results": [row(OK)] * 25}),
                            "truncated": True}]}], True, False),
            ([native_reply(*([row(OK)] * 26))], True, False),
            ([native_reply({"callSucceeded": True, "tool": "other", "result": OK}, row(OK))], True, False),
            ([envelope({"ok": False, "message": "Domain reload in progress"})], False, False),
        ):
            with self.subTest(native=native, stop=stop):
                report, _, _ = await self.execute([WRITE] * 26, *replies, native=native, stop=stop, catch=True)
                self.assertEqual((report["caught"], report["next"]), ("UNITY_OUTCOME_UNKNOWN", "inspect"))
                self.assertEqual(report["outcome"]["status"], "unknown")
                self.assertEqual([e["code"] for e in report["outcome"]["issues"]].count(report["caught"]), 1)

    async def test_read_transport_loss_does_not_duplicate_the_bridge_issue(self):
        lost = UnityBridgeError("untrusted_detail", code="UNITY_RETRY_EXHAUSTED", dispatched=True)
        report, _, sink = await self.execute([READ, READ], lost, envelope(OK), native=False)
        first = report["result"][0]
        self.assertFalse(first["transport_ok"])
        self.assertIsNone(first["operation_ok"])
        self.assertTrue(first["retry_safe"])
        self.assertEqual(len(sink["unity_errors"]), 1)
        self.assertEqual([i["code"] for i in report["outcome"]["issues"]], ["UNITY_RETRY_EXHAUSTED"])

    async def test_short_or_invalid_read_result_is_not_a_success_or_an_implicit_retry(self):
        for bad, kind in (([], "MISSING"), ([{"callSucceeded": "true", "result": OK}], "INVALID")):
            with self.subTest(kind=kind):
                report, _, _ = await self.execute([READ, READ], native_reply(row(OK), *bad), native=True)
                item = report["result"][1]
                self.assertTrue(item["transport_ok"])
                self.assertFalse(item["ok"])
                self.assertIsNone(item["operation_ok"])
                self.assertEqual(item["code"], "UNITY_BATCH_RESULT_" + kind)
                self.assertEqual(report["outcome"]["status"], "partial")
