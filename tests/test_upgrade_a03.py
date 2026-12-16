"""A03: frame and timeout policy plus an isolated stdio loop with mock HTTP."""
import asyncio
from contextlib import redirect_stdout
from io import BytesIO, TextIOWrapper
import json
import math
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

import codex_relay

from relay_protocol import (
    Deadline, DeadlineExpired, budget_for, decode_frame, expects_reply,
    negotiated_version, response_for, rpc_error,
)


def request(request_id=0, method="tools/call", **params):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


def encoded(**fields):
    return json.dumps({"jsonrpc": "2.0", **fields}).encode()


def initialize(n):
    return request(n, "initialize", protocolVersion="2025-11-25", capabilities={},
                   clientInfo={"name": "fixture-client", "version": "1"})


def initialized(version):
    return {"protocolVersion": version, "capabilities": {"tools": {}},
            "serverInfo": {"name": "fixture-server", "version": "1"}}


class BudgetTests(unittest.TestCase):
    def test_monotonic_total_limits_each_stage(self):
        with patch("relay_protocol.monotonic", return_value=100.0) as clock:
            deadline = Deadline.after(20)
            self.assertEqual(deadline.timeouts(), dict(connect=3, pool=3, write=10, read=20))
            clock.return_value = 118.25
            self.assertEqual(deadline.check("channel"), 1.75)
            self.assertEqual(set(deadline.timeouts().values()), {1.75})
            self.assertEqual(deadline.remaining_ms(), 1750)
            clock.return_value = 120
            self.assertEqual(deadline.remaining(), 0)
            with self.assertRaises(DeadlineExpired) as caught:
                deadline.check("send")
            self.assertEqual(caught.exception.stage, "send")
            with self.assertRaises(DeadlineExpired):
                deadline.timeouts()

    def test_wire_uses_checked_relative_milliseconds_only(self):
        with patch("relay_protocol.monotonic", return_value=1234.0):
            self.assertEqual(Deadline.from_ms("2500").expires_at, 1236.5)
            with self.assertRaises(DeadlineExpired):
                Deadline.after(0.0005).remaining_ms()
        for invalid in ("", "0", "-1", "1.2", " 4", "+4", "335001", "1e5", "9" * 100, None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                Deadline.from_ms(invalid)
        for invalid in (math.nan, math.inf, -math.inf, True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                Deadline(invalid)

    def test_method_budgets_and_bounds(self):
        for method in ("initialize", "tools/list", "resources/list", "ping"):
            self.assertEqual(budget_for(request(method=method)), 20)
        for name, default, minimum, maximum in (
            ("run_code", 30, 0.5, 120),
            ("unity_run_code", 30, 0.5, 120),
            ("unity_call_tool", 60, 1, 300),
        ):
            with self.subTest(name=name):
                self.assertEqual(budget_for(request(name=name)), default + 35)
                for timeout, expected in ((minimum, minimum), (str(maximum), maximum),
                                          (maximum + 1, maximum), (True, default), ([], default),
                                          (math.nan, default), (math.inf, default)):
                    params = dict(code="not inspected", timeout=timeout)
                    self.assertEqual(budget_for(request(name=name, arguments=params)), expected + 35)
        self.assertEqual(budget_for(request(name="unity_screenshot")), 95)
        self.assertEqual(budget_for(request(name="blender_screenshot")), 65)
        for params in ([], None, {"name": []}, {"name": "run_code", "arguments": None}):
            self.assertTrue(0 < budget_for({**request(), "params": params}) <= 335)


class FrameTests(unittest.TestCase):
    def test_bad_input_then_valid_next_frame(self):
        bad = [b"", b"\xff", b"{", b"[]", b"null", b'{"jsonrpc":"2.0","method":"x","id":true}',
               b'{"jsonrpc":"2.0","method":"x","id":1.0}', b'{"jsonrpc":"2.0","method":"x","id":null}',
               b'{"jsonrpc":"2.0","method":"x","params":{"x":1e500}}',
               b'{"jsonrpc":"2.0","method":"x","params":{"x":NaN}}',
               b'{"jsonrpc":"2.0","method":"x","id":2,"id":3}']
        frames = [decode_frame(raw) for raw in [*bad, encoded(id=0, method="ping")]]
        self.assertEqual(frames[:-1], [None] * len(bad))
        self.assertTrue(expects_reply(frames[-1]))

    def test_no_notification_or_client_response_echo(self):
        for raw in (encoded(method="notifications/initialized"),
                    encoded(id=1, result={}), encoded(id=1, error={"code": -1, "message": "done"})):
            frame = decode_frame(raw)
            self.assertIsNotNone(frame)
            self.assertFalse(expects_reply(frame))
            for body in (b"", b"invalid", encoded(id=1, result={})):
                self.assertIsNone(response_for(frame, body))

    def test_strict_response_identity_and_shape(self):
        for identifier in (0, 1, "", "1", "catalog"):
            msg = request(identifier)
            for payload in ({"result": {"isError": True}}, {"error": {"code": -32601, "message": "unknown"}}):
                body = encoded(id=identifier, **payload)
                self.assertEqual(response_for(msg, body), json.loads(body))
        for wrong in (True, 1.0, "1", 2, None):
            with self.subTest(wrong=wrong):
                error = response_for(request(1), encoded(id=wrong, result={}))
                self.assertEqual(error["id"], 1)
                self.assertEqual(error["error"]["data"]["code"], "relay.id_mismatch")
        for body in (b"", b" \n", b"not-json", b"[]", b'{"id":1,"result":{}}',
                     encoded(id=1), encoded(id=1, result={}, error={}),
                     encoded(id=1, error={"code": True, "message": "bad"})):
            with self.subTest(body=body):
                reply = response_for(request(1), body)
                facts = reply["error"]["data"]
                self.assertEqual(reply["id"], 1)
                self.assertEqual((facts["outcome"], facts["retry"]), ("unknown", "inspect_first"))

    def test_negotiation_uses_server_result_not_requested_or_untrusted_header(self):
        supported = ("2025-06-18", "2025-11-25")
        for version in (*supported, "2027-01-01", "2025-11-25\r\nother: x", None, []):
            reply = {"result": initialized(version)}
            self.assertEqual(negotiated_version(reply, supported), version if version in supported else None)
        self.assertIsNone(negotiated_version({"result": {"protocolVersion": supported[0]}}, supported))
        self.assertIsNone(negotiated_version({"error": {"message": "unavailable"}}, supported))

    def test_transport_errors_are_bounded_and_do_not_authorize_replay(self):
        before = rpc_error(0, stage="channel", code="relay.channel_unavailable",
                           dispatched=False, retry="after_fix")
        self.assertEqual(before["error"]["data"]["outcome"], "failed")
        for sent in (True, None):
            error = rpc_error("call", stage="receive", code="relay.response_timeout",
                              dispatched=sent, retry="safe_read")
            self.assertEqual(error["id"], "call")
            self.assertEqual(error["error"]["code"], -32000)
            self.assertEqual(error["error"]["data"], {
                "code": "relay.response_timeout", "stage": "receive", "dispatched": sent,
                "outcome": "unknown", "retry": "inspect_first",
            })
        marker = "fixture-private-value"
        self.assertNotIn(marker, json.dumps(rpc_error(1, stage=marker, code=marker,
                                                     dispatched=False, retry=marker)))

    def test_untyped_boundary_metadata_is_not_echoed(self):
        # Adapters must never pass through malformed stage, cause or dispatch values.
        private = "fixture-only"
        for metadata in (private, [private]):
            error = rpc_error("id", stage=metadata, code=metadata, dispatched=metadata, retry=metadata)
            self.assertNotIn(private, json.dumps(error))
            self.assertIsNone(error["error"]["data"]["dispatched"])
            self.assertEqual(error["error"]["data"]["retry"], "inspect_first")


class RelayTests(unittest.TestCase):
    VERSION = "2025-06-18"
    CHANNEL = (8766, 8765, "fixture-private-value")

    def setUp(self):
        # Windows creates its event-loop self-pipe before the connection guard.
        self.runner = self.enterContext(asyncio.Runner())
        for target in ("socket.socket.connect", "subprocess.Popen", "codex_relay.WindowsOAuthState",
                       "httpx.Client"):
            blocked = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(blocked.assert_not_called)
        self.posts = []

    def relay(self, frames, handler, channels=None):
        raw = b"".join((f if isinstance(f, bytes) else json.dumps(f).encode()) + b"\n" for f in frames)
        stdin = SimpleNamespace(buffer=BytesIO(raw))
        stdout = TextIOWrapper(BytesIO(), encoding="utf-8", errors="strict", write_through=True)

        def post(req):
            self.posts.append(req)
            self.assertEqual((req.method, req.url.host, req.url.path), ("POST", "127.0.0.1", "/mcp"))
            self.assertEqual(req.headers["authorization"], "Bearer " + self.CHANNEL[2])
            self.assertEqual(req.headers["host"], "localhost:8765")
            return handler(json.loads(req.content))

        fake = httpx.AsyncClient(transport=httpx.MockTransport(post), trust_env=False)
        with (
            patch.object(codex_relay, "channel", return_value=object()),
            patch.object(codex_relay, "load_channel", return_value=self.CHANNEL, side_effect=channels),
            patch.object(codex_relay, "sys", SimpleNamespace(stdin=stdin)),
            patch.object(codex_relay, "os", SimpleNamespace(environ={"LOCALAPPDATA": "fixture"})),
            patch.object(codex_relay.httpx, "AsyncClient", return_value=fake) as constructor,
            patch.object(codex_relay.asyncio, "run", self.runner.run),
            redirect_stdout(stdout),
        ):
            codex_relay.main()
        constructor.assert_called_once()
        self.assertIs(constructor.call_args.kwargs["trust_env"], False)
        self.assertTrue(fake.is_closed)
        raw_output = stdout.buffer.getvalue()
        stdout.close()
        self.assertNotIn(self.CHANNEL[2].encode(), raw_output)
        return [json.loads(line) for line in raw_output.splitlines()]

    def test_negotiated_header_channel_refresh_and_separate_sessions(self):
        def handler(frame):
            if frame["method"] == "initialize":
                return httpx.Response(200, content=encoded(id=frame["id"], result=initialized(self.VERSION)))
            if "id" not in frame:
                return httpx.Response(202)
            return httpx.Response(200, content=encoded(id=frame["id"], result={}))

        frames = [initialize(0),
                  encoded(method="notifications/initialized"), request("list", "tools/list"),
                  request(2, name="run_code", arguments={"timeout": 120, "budget_ms": 999999})]
        channels = [self.CHANNEL] * 3 + [(8767, *self.CHANNEL[1:])]
        replies = self.relay(frames, handler, channels)
        self.assertEqual([r["id"] for r in replies], [0, "list", 2])
        self.relay([request(3, "ping")], handler)
        self.assertEqual([p.headers.get("MCP-Protocol-Version") for p in self.posts],
                         [None, self.VERSION, self.VERSION, self.VERSION, None])
        self.assertEqual([p.url.port for p in self.posts], [8766, 8766, 8766, 8767, 8766])
        for p, limit in zip(self.posts, (20, 20, 20, 155, 20), strict=True):
            self.assertTrue(0 < int(p.headers["X-Project-Files-Budget-Ms"]) <= limit * 1000)
            caps = p.extensions["timeout"]
            for key, cap in dict(connect=3, pool=3, write=10, read=limit).items():
                self.assertTrue(0 < caps[key] <= cap)

    def test_malformed_surrogate_input_and_reply_do_not_break_next_frame(self):
        frames = [b"{", b"\xff", encoded(id="\ud800", method="ping"),
                  request(5, args=["\udfff"]), request(6), request("\U0001f4a1")]

        def handler(frame):
            result = {"nested": [{"text": "\udc00"}]} if frame["id"] == 6 else {"ok": True}
            return httpx.Response(200, content=encoded(id=frame["id"], result=result))

        replies = self.relay(frames, handler)
        self.assertEqual([r["id"] for r in replies], [6, "\U0001f4a1"])
        self.assertEqual(replies[0]["error"]["data"]["code"], "relay.invalid_response")
        self.assertEqual(replies[1]["result"], {"ok": True})
        self.assertEqual(len(self.posts), 2)

    def test_one_response_and_no_notification_echo_on_bad_http(self):
        replies = iter([httpx.Response(202), httpx.Response(204),
                        httpx.Response(200, content=encoded(id="1", result={})),
                        httpx.Response(200, content=b"{"),
                        httpx.Response(200, content=encoded(id=3, result={"isError": True})),
                        httpx.Response(503, text=self.CHANNEL[2])])
        frames = [encoded(method="notifications/initialized"), *(request(n) for n in range(4)),
                  encoded(method="notifications/cancelled")]
        actual = self.relay(frames, lambda _: next(replies))
        self.assertEqual([r["id"] for r in actual], list(range(4)))
        self.assertEqual([r["error"]["data"]["code"] for r in actual[:3]],
                         ["relay.empty_response", "relay.id_mismatch", "relay.invalid_response"])
        self.assertTrue(actual[3]["result"]["isError"])
        self.assertEqual(len(self.posts), len(frames))

    def test_scalar_results_and_non_200_success_never_confirm_a_request(self):
        cases = [(200, v) for v in (None, True, 0, [], "ok")] + [(201, {}), (202, {"isError": False})]
        frames = [request(i, name="run_code") for i in range(len(cases) + 1)]

        def handler(frame):
            index = frame["id"]
            status, result = cases[index] if index < len(cases) else (200, {})
            return httpx.Response(status, content=encoded(id=index, result=result))

        replies = self.relay(frames, handler)
        self.assertEqual([r["id"] for r in replies], list(range(len(frames))))
        self.assertEqual([json.loads(p.content)["id"] for p in self.posts], list(range(len(frames))))
        for reply in replies[:-1]:
            data = reply["error"]["data"]
            self.assertEqual((data["code"], data["outcome"], data["retry"]),
                             ("relay.invalid_response", "unknown", "inspect_first"))
        self.assertEqual(replies[-1]["result"], {})

    def test_invalid_init_never_pins_version_or_permits_following_dispatch(self):
        good = initialized(self.VERSION)
        cases = [(202, good), (200, {"protocolVersion": self.VERSION}),
                 (200, {**good, "capabilities": 42}), (200, {**good, "serverInfo": {"name": "x"}})]
        for status, result in cases:
            with self.subTest(status=status, result=result):
                self.posts.clear()

                def handler(frame):
                    i = frame["id"]
                    if i == 0:
                        return httpx.Response(status, content=encoded(id=0, result=result))
                    return httpx.Response(200, content=encoded(id=i, result=good if i == 2 else {}))

                frames = [initialize(0), request(1, name="run_code"), initialize(2), request(3, "ping")]
                replies = self.relay(frames, handler)
                self.assertEqual([r["id"] for r in replies], [0, 1, 2, 3])
                self.assertEqual(replies[0]["error"]["data"]["code"], "relay.invalid_response")
                self.assertIs(replies[1]["error"]["data"]["dispatched"], False)
                self.assertEqual([json.loads(p.content)["id"] for p in self.posts], [0, 2, 3])
                self.assertEqual([p.headers.get("MCP-Protocol-Version") for p in self.posts],
                                 [None, None, self.VERSION])

    def test_invalid_params_do_not_reach_http(self):
        frames = [encoded(id=0, method="tools/call", params=42),
                  encoded(method="notifications/initialized", params=[]), request(1, "ping")]
        handler = lambda f: httpx.Response(200, content=encoded(id=f.get("id"), result={}))
        replies = self.relay(frames, handler)
        self.assertEqual([json.loads(p.content)["id"] for p in self.posts], [1])
        self.assertEqual(replies[-1]["id"], 1)

    def test_protocol_rejection_requires_reinitialization_not_replay(self):
        def handler(frame):
            number = frame["id"]
            if number == 1:
                return httpx.Response(200, content=encoded(id=1, result=initialized("2099-01-01")))
            if number == 4:
                return httpx.Response(400, content=encoded(id="server-error", error={
                    "code": -32600, "message": "Bad Request: Unsupported protocol version: 2025-06-18",
                }))
            self.assertIn(number, {3, 6, 7})
            return httpx.Response(200, content=encoded(id=number, result=initialized(self.VERSION) if number != 7 else {}))

        frames = [initialize(n) if n in (1, 3, 6) else request(n, name="run_code")
                  for n in range(1, 8)]
        actual = self.relay(frames, handler)
        self.assertEqual([r["id"] for r in actual], list(range(1, 8)))
        for i in (1, 2, 4, 5):
            self.assertEqual(actual[i - 1]["error"]["data"]["code"], "relay.protocol_mismatch")
        self.assertEqual([json.loads(p.content)["id"] for p in self.posts], [1, 3, 4, 6, 7])
        self.assertNotIn("MCP-Protocol-Version", self.posts[3].headers)

    def test_channel_connect_write_receive_and_http_errors_never_replay(self):
        failures = [httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError,
                    httpx.WriteTimeout, httpx.ReadTimeout, httpx.RemoteProtocolError]

        def handler(frame):
            number = frame["id"]
            if number <= len(failures):
                raise failures[number - 1](self.CHANNEL[2])
            if number == 7:
                return httpx.Response(503, text=self.CHANNEL[2])
            return httpx.Response(200, content=encoded(id=number, result={}))

        frames = [request(n, name="run_code", arguments={"code": "synthetic"}) for n in range(9)]
        actual = self.relay(frames, handler, [FileNotFoundError(self.CHANNEL[2])] + [self.CHANNEL] * 8)
        self.assertEqual([r["id"] for r in actual], list(range(9)))
        self.assertEqual([json.loads(p.content)["id"] for p in self.posts], list(range(1, 9)))
        for i, reply in enumerate(actual[:-1]):
            data = reply["error"]["data"]
            if i < 4:
                self.assertEqual((data["dispatched"], data["outcome"]), (False, "failed"))
            else:
                self.assertIsNot(data["dispatched"], False)
                self.assertEqual((data["outcome"], data["retry"]), ("unknown", "inspect_first"))
        self.assertIn("result", actual[-1])

    def test_expiry_while_loading_channel_prevents_dispatch(self):
        now = [100.0]

        def channel(_):
            now[0] += 25
            return self.CHANNEL

        with patch("relay_protocol.monotonic", side_effect=lambda: now[0]), \
                patch("codex_relay.monotonic", side_effect=lambda: now[0]):
            actual = self.relay([request(0, "ping")], lambda _: self.fail("late dispatch"), channel)
        self.assertIs(actual[0]["error"]["data"]["dispatched"], False)
        self.assertEqual(self.posts, [])

    def test_total_deadline_interrupts_slow_transport_and_next_frame_succeeds(self):
        stopped = []

        async def handler(frame):
            if frame["id"] == 1:
                try:
                    await asyncio.wait_for(asyncio.Event().wait(), timeout=2)
                except asyncio.CancelledError:
                    stopped.append(1)
                    raise
                except TimeoutError:
                    self.fail("the relay did not enforce its total deadline")
            return httpx.Response(200, content=encoded(id=frame["id"], result={}))

        with patch.object(codex_relay, "budget_for", side_effect=[0.15, 2]):
            actual = self.relay([request(1, name="run_code"), request(2)], handler)
        self.assertEqual(stopped, [1])
        self.assertEqual(actual[0]["error"]["data"]["retry"], "inspect_first")
        self.assertIn("result", actual[1])
        self.assertEqual(len(self.posts), 2)
