"""U01: exercise the SDK boundary and the Code Mode caller using only inert RPCs."""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from mcp.types import TextContent

import code_mode
import outcomes
import unity_bridge
from code_mode import run_unity_code
from unity_actions import classify_dispatch
from unity_bridge import UnityBridge, UnityBridgeError

if __package__:
    from .test_mcp_contract import OfflineFixture
else:
    from test_mcp_contract import OfflineFixture


def response(payload, *, text_only=False, error=False):
    return SimpleNamespace(
        content=[TextContent(type="text", text=json.dumps(payload))],
        isError=error, structuredContent=None if text_only else payload,
    )


def adapter(*steps):
    bridge = UnityBridge("http://127.0.0.1:9999/mcp", session_retry_delays=(0, 0))
    rpc = AsyncMock(side_effect=steps)
    bridge._ensure_connected_locked = AsyncMock(return_value=SimpleNamespace(call_tool=rpc))
    bridge._get_lock()
    bridge.set_edit_mode_cache("Fixture")
    return bridge, rpc


READ = {"tool": "read_console", "params": {"action": "get"}}
WRITE = {"tool": "manage_gameobject", "params": {"action": "create"}}
BATCH = 'result = unity.batch([("manage_gameobject", {"action":"create"})] * 26, stop_on_error=False)'
PAIR = 'result = unity.batch([("manage_gameobject", {"action":"create"})] * 2, stop_on_error=False)'


class DispatchSafety(OfflineFixture):
    def test_only_unambiguous_read_commands_are_replayable(self):
        self.assertTrue(classify_dispatch("batch_execute", {"commands": [READ, READ]}).replay_safe)
        for name, args in (
            ("future_tool", {"action": "get"}), ("read_console", {"action": None}),
            ("execute_code", {"action": "get_history", "code": "return 1;"}),
            ("batch_execute", {"commands": []}), ("batch_execute", {"commands": [READ, WRITE]}),
            ("batch_execute", {"commands": [dict(READ, arguments={"action": "clear"})]}),
            ("batch_execute", {"commands": [{"tool": "batch_execute", "params": {"commands": [READ]}}]}),
        ):
            with self.subTest(name=name, args=args):
                self.assertFalse(classify_dispatch(name, args).replay_safe)

    async def test_unknown_tool_lost_reply_or_timeout_invalidates_state(self):
        for first in (
            ConnectionResetError("lost"), TimeoutError("lost"), UnityBridgeError("Editor is reloading"),
            response({"success": False, "message": "Domain reload in progress"}, text_only=True),
            response({"message": "Compilation in progress"}, error=True),
        ):
            with self.subTest(first=first):
                bridge, rpc = adapter(first, response({"success": True}))
                with self.assertRaises(UnityBridgeError) as caught:
                    await bridge.call_tool("future_tool", {"code": "private_detail"})
                self.assertEqual(rpc.await_count, 1)
                self.assertEqual(caught.exception.code, "UNITY_OUTCOME_UNKNOWN")
                self.assertIs(caught.exception.dispatched, True)
                self.assertEqual(caught.exception.retry, "inspect_first")
                self.assertNotIn("private_detail", str(caught.exception))
                self.assertIsNone(bridge.get_edit_mode_cache())

    async def test_cancel_before_and_during_dispatch_propagates(self):
        for sent in (False, True):
            with self.subTest(sent=sent):
                bridge, rpc = adapter(asyncio.CancelledError(), response({"success": True}))
                if not sent:
                    bridge._ensure_connected_locked.side_effect = asyncio.CancelledError()
                with self.assertRaises(asyncio.CancelledError):
                    await bridge.call_tool(WRITE["tool"], WRITE["params"])
                self.assertEqual(rpc.await_count, int(sent))
                if sent:
                    self.assertIsNone(bridge.get_edit_mode_cache())

    async def test_expired_while_connecting_never_reaches_sdk(self):
        bridge, rpc = adapter(response({"success": True}))
        clock = SimpleNamespace(monotonic=Mock(return_value=5.0))

        async def connected():
            clock.monotonic.return_value = 6.1
            return SimpleNamespace(call_tool=rpc)

        bridge._ensure_connected_locked.side_effect = connected
        with patch.object(unity_bridge, "time", clock), self.assertRaises(UnityBridgeError) as caught:
            await bridge.call_tool(WRITE["tool"], WRITE["params"], timeout=1)
        rpc.assert_not_awaited()
        self.assertIs(caught.exception.dispatched, False)
        self.assertEqual(caught.exception.code, "UNITY_NOT_DISPATCHED")

    async def test_read_batch_recovers_and_uses_a_stable_request_snapshot(self):
        args = {"commands": [dict(READ), dict(READ)]}
        bridge, rpc = adapter(ConnectionResetError(), response({"success": True}))

        async def connected():
            args["commands"][0] = WRITE
            return SimpleNamespace(call_tool=rpc)

        bridge._ensure_connected_locked.side_effect = connected
        result = await bridge.call_tool("batch_execute", args)
        self.assertIs(result["structured_content"]["success"], True)
        self.assertEqual(rpc.await_count, 2)
        for call in rpc.await_args_list:
            self.assertEqual(call.args[1]["commands"], [READ, READ])

    async def test_transient_read_exception_is_bounded_and_typed(self):
        transient = response({"message": "Compilation in progress"}, error=True)
        bridge, rpc = adapter(transient, transient, transient, response({"success": True}))
        with self.assertRaises(UnityBridgeError) as caught:
            await bridge.call_tool(READ["tool"], READ["params"])
        self.assertEqual(rpc.await_count, 3)
        self.assertEqual(caught.exception.code, "UNITY_RETRY_EXHAUSTED")
        self.assertEqual(caught.exception.retry, "safe_read")

    async def test_preflight_cannot_extend_the_per_call_deadline(self):
        bridge, rpc = adapter(response({"success": True}))
        clock = Mock(wraps=time)
        clock.monotonic.return_value = 1.0

        async def before(*_):
            clock.monotonic.return_value = 2.5

        with patch.object(code_mode, "time", clock), self.assertRaises(UnityBridgeError) as caught:
            await run_unity_code(
                self.ws, bridge, 'unity.call_tool("manage_gameobject", {"action":"create"}, timeout=1)',
                error_type=UnityBridgeError, before_call=before,
            )
        rpc.assert_not_awaited()
        self.assertEqual(caught.exception.code, "UNITY_NOT_DISPATCHED")

    async def test_native_failure_cannot_replay_the_batch_or_send_its_tail(self):
        for first in (
            UnityBridgeError("unknown tool: batch_execute"),
            {"content": [{"type": "text", "text": "private_detail"}]},
            {"structured_content": {"results": [{"callSucceeded": True, "result": {"success": True}}]}},
        ):
            with self.subTest(first=first):
                bridge, _ = adapter()
                bridge.supports_tool = AsyncMock(return_value=True)
                bridge.call_tool = AsyncMock(side_effect=[first, AssertionError("unexpected replay")])

                async def script():
                    with self.assertRaises(UnityBridgeError) as caught:
                        await run_unity_code(self.ws, bridge, BATCH, error_type=UnityBridgeError)
                    self.assertEqual(caught.exception.code, "UNITY_OUTCOME_UNKNOWN")
                    return {"result": "caught"}

                result = await outcomes.invoke(script, (), {}, version=1, limit=64000)
                bridge.call_tool.assert_awaited_once()
                self.assertEqual(bridge.call_tool.await_args.args[0], "batch_execute")
                self.assertIsNone(bridge.get_edit_mode_cache())
                self.assertTrue(result.isError)
                self.assertEqual(result.structuredContent["next"], "inspect")
                outcome = result.structuredContent["outcome"]
                self.assertEqual((outcome["status"], outcome["effect"]), ("unknown", "unknown"))
                self.assertEqual([x["code"] for x in outcome["issues"]], ["UNITY_OUTCOME_UNKNOWN"])
                self.assertNotIn("private_detail", json.dumps(outcome))

    async def test_probe_failure_does_not_silently_dispatch_writes(self):
        for probe in (None, UnityBridgeError("unavailable")):
            bridge, rpc = adapter()
            bridge.supports_tool = AsyncMock(side_effect=[probe])
            with self.assertRaises(UnityBridgeError) as caught:
                await run_unity_code(self.ws, bridge, PAIR, error_type=UnityBridgeError)
            self.assertEqual(caught.exception.code, "UNITY_NOT_DISPATCHED")
            rpc.assert_not_awaited()

    async def test_fallback_only_with_positive_evidence(self):
        ok = {"structured_content": {"success": True}, "content": []}
        for native in (False, True):
            bridge, _ = adapter()
            bridge.supports_tool = AsyncMock(return_value=native)
            proof = UnityBridgeError("unavailable", code="UNITY_NOT_DISPATCHED", dispatched=False)
            bridge.call_tool = AsyncMock(side_effect=([proof] if native else []) + [ok, ok])
            result = await run_unity_code(self.ws, bridge, PAIR, error_type=UnityBridgeError)
            self.assertEqual([r["ok"] for r in result["result"]], [True, True])
            expected = (["batch_execute"] if native else []) + ["manage_gameobject"] * 2
            self.assertEqual([c.args[0] for c in bridge.call_tool.await_args_list], expected)

    async def test_sequential_unknown_stops_even_when_stop_on_error_is_false(self):
        bridge, rpc = adapter(ConnectionResetError("lost"), response({"success": True}))
        bridge.supports_tool = AsyncMock(return_value=False)
        with self.assertRaises(UnityBridgeError) as caught:
            await run_unity_code(self.ws, bridge, PAIR, error_type=UnityBridgeError)
        self.assertEqual(caught.exception.code, "UNITY_OUTCOME_UNKNOWN")
        rpc.assert_awaited_once()

    async def test_cancelled_worker_cannot_dispatch_after_preflight_or_send_tail(self):
        for during_preflight in (True, False):
            with self.subTest(during_preflight=during_preflight):
                bridge, rpc = adapter()
                bridge.supports_tool = AsyncMock(return_value=False)
                started, released, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

                async def hold(*args, **kwargs):
                    started.set()
                    try:
                        await released.wait()
                    finally:
                        finished.set()
                    return response({"success": True})

                rpc.side_effect = hold
                task = asyncio.create_task(run_unity_code(
                    self.ws, bridge, PAIR, error_type=UnityBridgeError,
                    before_call=hold if during_preflight else None,
                ))
                try:
                    await asyncio.wait_for(started.wait(), timeout=2)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    await asyncio.wait_for(finished.wait(), timeout=2)
                    self.assertEqual(rpc.await_count, 0 if during_preflight else 1)
                finally:
                    released.set()
                    task.cancel()

    async def test_legacy_final_read_payload_also_reports_opt_in_exhaustion(self):
        busy = response({"success": False, "message": "Domain reload in progress"})
        bridge, rpc = adapter(busy, busy, busy)

        async def script():
            return {"result": await bridge.call_tool(READ["tool"], READ["params"])}

        response_v1 = await outcomes.invoke(script, (), {}, version=1, limit=64000)
        self.assertEqual(rpc.await_count, 3)
        payload = response_v1.structuredContent
        self.assertFalse(payload["result"]["structured_content"]["success"])
        self.assertNotIn("code", payload["result"])
        self.assertEqual(payload["outcome"]["issues"][0]["code"], "UNITY_RETRY_EXHAUSTED")

    async def assert_unconfirmed(self, bridge, rpc, script):
        async def run():
            with self.assertRaises(UnityBridgeError) as failure:
                await run_unity_code(self.ws, bridge, script, error_type=UnityBridgeError)
            self.assertEqual(failure.exception.code, "UNITY_OUTCOME_UNKNOWN")
            self.assertEqual(failure.exception.retry, "inspect_first")
            return {"result": "caught"}

        report = (await outcomes.invoke(run, (), {}, version=1, limit=64000)).structuredContent
        self.assertEqual(report["next"], "inspect")
        self.assertEqual(report["outcome"]["status"], "unknown")
        self.assertEqual(report["outcome"]["effect"], "unknown")
        self.assertEqual([e["code"] for e in report["outcome"]["issues"]], ["UNITY_OUTCOME_UNKNOWN"])
        rpc.assert_awaited_once()

    async def test_native_ambiguous_item_never_sends_next_chunk(self):
        for first in ({}, {"callSucceeded": True}, {"callSucceeded": "false", "error": "Domain reload in progress"}):
            with self.subTest(first=first):
                bridge, rpc = adapter(response({"results": [first] * 25}), response({"success": True}))
                bridge.supports_tool = AsyncMock(return_value=True)
                await self.assert_unconfirmed(bridge, rpc, BATCH)

    async def test_native_nested_reload_never_sends_next_chunk(self):
        busy = {"success": False, "message": "Domain reload in progress"}
        for first in (
            {"callSucceeded": True, "result": busy},
            {"callSucceeded": True, "result": json.dumps(busy)},
            {"callSucceeded": False, "error": "Editor is reloading"},
        ):
            with self.subTest(first=first):
                bridge, rpc = adapter(response({"results": [first] * 25}), response({"success": True}))
                bridge.supports_tool = AsyncMock(return_value=True)
                await self.assert_unconfirmed(bridge, rpc, BATCH)

    async def test_sequential_missing_json_stops_before_next_mutation(self):
        for as_json in (True, False):
            with self.subTest(as_json=as_json):
                first = response(None)
                first.content = []
                bridge, rpc = adapter(first, response({"success": True}))
                bridge.supports_tool = AsyncMock(return_value=False)
                calls = [{"name": WRITE["tool"], "arguments": WRITE["params"], "as_json": as_json}] * 2
                await self.assert_unconfirmed(
                    bridge, rpc, f"unity.batch({calls!r}, stop_on_error=False)",
                )

    async def test_conflicting_text_does_not_hide_structured_not_ready(self):
        first = response({"message": "generic"}, error=True)
        first.structuredContent = {"success": False, "message": "Domain reload in progress"}
        bridge, rpc = adapter(first, response({"success": True}))
        bridge.supports_tool = AsyncMock(return_value=False)
        await self.assert_unconfirmed(bridge, rpc, PAIR)

    async def test_native_unknown_never_exposes_upstream_payload(self):
        bridge, rpc = adapter(response({"error": "unknown tool: batch_execute; private_detail"}, error=True))
        bridge.supports_tool = AsyncMock(return_value=True)
        sink = {}
        with self.assertRaises(UnityBridgeError) as failure:
            await run_unity_code(self.ws, bridge, BATCH, error_type=UnityBridgeError, telemetry_sink=sink)
        self.assertEqual(failure.exception.code, "UNITY_OUTCOME_UNKNOWN")
        self.assertNotIn("private_detail", str(failure.exception))
        self.assertNotIn("private_detail", json.dumps(sink))
        rpc.assert_awaited_once()

    async def test_cancel_during_transport_cleanup_stays_cancelled(self):
        bridge, rpc = adapter(ConnectionResetError(), response({"success": True}))
        bridge._stop_event = mark = asyncio.Event()
        bridge._owner_task = runner = asyncio.create_task(asyncio.Event().wait())
        task = asyncio.create_task(bridge.call_tool(WRITE["tool"], WRITE["params"]))
        try:
            await asyncio.wait_for(mark.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            rpc.assert_awaited_once()
        finally:
            task.cancel()
            runner.cancel()
            await asyncio.gather(task, runner, return_exceptions=True)

    def test_plain_code_mode_imports_and_runs_without_mcp_sdk(self):
        import importlib
        import sys

        with patch.dict(sys.modules, {"mcp": None}):
            for key in list(sys.modules):
                if key in {"code_mode", "outcomes", "unity_bridge"} or key.startswith("mcp."):
                    sys.modules.pop(key)
            bare = importlib.import_module("code_mode")
            self.assertEqual(bare.run_query(self.ws, "result = 1")["result"], 1)
            self.assertNotIn("unity_bridge", sys.modules)

    async def test_raw_wrapper_cannot_hide_a_missing_or_not_ready_reply(self):
        for raw in (None, "{", "Domain reload in progress"):
            with self.subTest(raw=raw):
                first = response({} if raw is None else None)
                first.content = [] if raw is None else [TextContent(type="text", text=raw)]
                bridge, rpc = adapter(first, response({"success": True}))
                bridge.supports_tool = AsyncMock(return_value=False)
                await self.assert_unconfirmed(bridge, rpc, PAIR)

    async def test_bare_not_ready_read_recovers_but_normal_text_is_not_a_failure(self):
        first = response(None)
        first.content = [TextContent(type="text", text="Domain reload in progress")]
        bridge, rpc = adapter(first, response({"success": True}))
        result = await bridge.call_tool(READ["tool"], READ["params"])
        self.assertTrue(result["structured_content"]["success"])
        self.assertEqual(rpc.await_count, 2)

        message = "Created a label: Domain reload in progress"
        first.content = [TextContent(type="text", text=message)]
        bridge, rpc = adapter(first)
        direct = await bridge.call_tool(WRITE["tool"], WRITE["params"])
        self.assertEqual(direct["content"][0]["text"], message)
        rpc.assert_awaited_once()

        bridge, rpc = adapter(first)
        read = await run_unity_code(
            self.ws, bridge, 'unity.batch([("read_console", {"action":"get"})])',
            error_type=UnityBridgeError,
        )
        self.assertTrue(read["result"][0]["ok"])
        self.assertEqual(read["result"][0]["result"]["content"][0]["text"], message)
        rpc.assert_awaited_once()

        # U01 preserves ordinary text. U03 additionally requires machine confirmation
        # before sending a second edit: a label alone proves neither success nor refusal.
        bridge, rpc = adapter(first, response({"success": True}))
        bridge.supports_tool = AsyncMock(return_value=False)
        await self.assert_unconfirmed(bridge, rpc, PAIR)

        confirmed = response({"success": True, "message": message})
        bridge, rpc = adapter(confirmed, response({"success": True}))
        bridge.supports_tool = AsyncMock(return_value=False)
        reply = await run_unity_code(self.ws, bridge, PAIR, error_type=UnityBridgeError)
        self.assertEqual([item["ok"] for item in reply["result"]], [True, True])
        self.assertEqual(rpc.await_count, 2)
