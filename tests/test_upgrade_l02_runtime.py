"""L02: local relay correlation without a live listener, profile or user data."""

import asyncio
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

import codex_relay as relay
from request_trace import ClientInstance


LOCAL, PUBLIC = 18766, 18765
HINT = relay.RELAY_INSTANCE_HEADER.lower().encode("ascii")
BUDGET = relay.BUDGET_HEADER.lower().encode("ascii")
A, B = b"a" * 32, b"b" * 32


def scope(port, *headers):
    return {"type": "http", "path": "/mcp", "method": "POST", "server": ("127.0.0.1", port),
            "headers": [(b"x-forwarded-port", str(LOCAL).encode()), *headers]}


class RelayTrace(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target in ("socket.socket.connect", "subprocess.Popen", "codex_relay.channel"):
            guard = patch(target, side_effect=AssertionError("not an offline fixture"))
            guard.start()
            self.addCleanup(guard.stop)

    async def observe(self, received, receive, send):
        alias = relay.relay_instance.get()
        budget = relay.request_deadline.get()
        local = relay.local_request.get()
        self.assertEqual(received["headers"], [(b"x-forwarded-port", str(LOCAL).encode())])
        await asyncio.sleep(0)
        self.assertIs(alias, relay.relay_instance.get())
        self.assertIs(alias, await asyncio.to_thread(relay.relay_instance.get))
        self.assertIs(budget, relay.request_deadline.get())
        self.assertIs(local, relay.local_request.get())
        return alias, budget, local

    async def test_concurrent_local_instances_and_public_spoof(self):
        app = relay._listener_dispatch(self.observe, LOCAL)
        first, again, second, public = await asyncio.gather(*(
            app(scope(port, (HINT.upper(), hint), (BUDGET, b"1234")), None, None)
            for port, hint in ((LOCAL, A), (LOCAL, A), (LOCAL, B), (PUBLIC, A))
        ))
        self.assertIsInstance(first[0], ClientInstance)
        self.assertNotEqual(first[0].value.encode(), A)
        self.assertIs(again[0], first[0])
        self.assertIsNotNone(first[1])
        self.assertIsNot(again[1], first[1])
        self.assertTrue(first[2])
        self.assertIsNot(second[0], first[0])
        self.assertEqual(public, (None, None, False))
        other = relay._listener_dispatch(self.observe, LOCAL)
        self.assertIsNot((await other(scope(LOCAL, (HINT, A)), None, None))[0], first[0])

    async def test_malformed_ambiguous_and_absent_hints_do_not_affect_dispatch(self):
        app = relay._listener_dispatch(self.observe, LOCAL)
        for values in ((), (A, A), (A, B), (b"", A), (A, b""), (A.upper(),), (A[:-1],),
                       (b"\xff" * 32,), (b"0" * 65536,), (b"",), (None,)):
            observed = await app(scope(LOCAL, *((HINT, v) for v in values)), None, None)
            self.assertEqual(observed, (None, None, True))
        for extra, status in (((BUDGET, b"x"), 400), ((b"origin", b"fixture"), 403)):
            send = AsyncMock()
            await app(scope(LOCAL, (HINT, A), extra), None, send)
            self.assertEqual(send.await_args_list[0].args[0]["status"], status)
        self.assertIsNone(relay.relay_instance.get())

    async def test_exception_cancellation_and_nested_public_restore_context(self):
        async def nested(received, receive, send):
            alias = relay.relay_instance.get()
            budget = relay.request_deadline.get()
            self.assertIsInstance(alias, ClientInstance)
            inner = relay._listener_dispatch(self.observe, LOCAL)
            result = await inner(scope(PUBLIC, (HINT, A)), None, None)
            self.assertEqual(result, (None, None, False))
            self.assertIs(relay.relay_instance.get(), alias)
            self.assertIs(relay.request_deadline.get(), budget)
            self.assertTrue(relay.local_request.get())
            raise failure()

        app = relay._listener_dispatch(nested, LOCAL)
        for failure in (RuntimeError, asyncio.CancelledError):
            with self.assertRaises(failure):
                await app(scope(LOCAL, (HINT, A), (BUDGET, b"1234")), None, None)
            self.assertIsNone(relay.relay_instance.get())
            self.assertIsNone(relay.request_deadline.get())
            self.assertFalse(relay.local_request.get())

    async def test_local_display_tag_is_bounded_and_stripped(self):
        app = relay._listener_dispatch(self.observe, LOCAL)
        label = relay.RELAY_DISPLAY_HEADER.lower().encode("ascii")
        for value in (b"dot:2", b"codex", b"codex:1", b"local"):
            alias, _, _ = await app(scope(LOCAL, (HINT, A), (label, value)), None, None)
            self.assertEqual(alias.display_tag, value.decode("ascii"))
        for bad in (b"dot:0", b"codex:100", b"<bad>", b"dot:1\n"):
            alias, _, _ = await app(scope(LOCAL, (HINT, A), (label, bad)), None, None)
            self.assertIsNone(alias.display_tag)
        alias, _, _ = await app(scope(LOCAL, (HINT, A), (label, b"dot"), (label, b"dot")), None, None)
        self.assertIsNone(alias.display_tag)
        alias, _, _ = await app(scope(PUBLIC, (HINT, A), (label, b"dot:1")), None, None)
        self.assertIsNone(alias)
        for name, expected in (("codex-mcp-client", "codex"), ("Dot", "dot"), ("mcp", "local")):
            self.assertEqual(relay._display_client({"params": {"clientInfo": {"name": name}}}), expected)

    def test_automatic_client_selection_and_partial_hints(self):
        frame = {"params": {"clientInfo": {"name": "mcp"}}}
        env = {"DOT_AGENT_ID": "4", "DOT_MODEL": "GPT-6.3-ASTRA", "DOT_REASONING_EFFORT": "MAX"}
        with (patch.object(relay, "_parent_client", return_value="dot") as parent,
              patch.object(relay, "os", SimpleNamespace(environ=env))):
            auto = relay._connection_hints(frame, None, None, relay.ModelHint())
            self.assertEqual(auto, ("dot", 4, relay.ModelHint("gpt-6.3-astra", "max")))
            frame["params"]["clientInfo"].update(title="Codex Desktop", modelId="gpt-6", subagentId=2)
            auto = relay._connection_hints(frame, None, None, relay.ModelHint())
            self.assertEqual(auto, ("codex", 2, relay.ModelHint("gpt-6")))
            parent.assert_called_once()
            explicit = relay._connection_hints(frame, "dot", 6, relay.ModelHint("gpt-6", "low"))
            self.assertEqual(explicit, ("dot", 6, relay.ModelHint("gpt-6", "low")))
        for invalid in (True, 0, "100", "private", {"name": "agent"}):
            self.assertIsNone(relay._agent_number({"subagent_id": invalid}))
        self.assertEqual(relay._frame_model({"params": {"arguments": env}}, relay.ModelHint()), relay.ModelHint())

    async def test_shared_relay_uses_current_agent_without_carrying_over_model(self):
        frames = [
            {"method": "initialize", "params": {"clientInfo": {"name": "Dot", "version": "1"},
             "_meta": {"agentId": 2, "model": "gpt-6.3-astra", "reasoningEffort": "max"}}},
            {"method": "tools/call", "params": {"_meta": {"agentId": 5}}},
            {"method": "tools/call", "params": {"_meta": {"agentId": 4, "modelId": "gpt-6",
                                                           "reasoning": {"effort": "high"}}}},
            {"method": "tools/call", "params": {"arguments": {"agentId": 6, "model": "gpt-5"}}},
            {"method": "initialize", "params": {"clientInfo": {"name": "mcp"}}},
            {"method": "ping"},
        ]
        lines = b"".join(json.dumps(dict(f, jsonrpc="2.0", id=i)).encode() + b"\n" for i, f in enumerate(frames))
        observed = []

        async def forward(message, *, client, **kwargs):
            observed.append((client.headers.get(relay.RELAY_DISPLAY_HEADER),
                             client.headers.get(relay.RELAY_MODEL_HEADER)))
            return {"id": message["id"], "result": {"protocolVersion": relay.SUPPORTED_PROTOCOL_VERSIONS[0]}}

        with (patch.object(relay, "forward_one", side_effect=forward),
              patch.object(relay, "_parent_client", return_value=None),
              patch.object(relay, "os", SimpleNamespace(environ={})),
              patch.object(relay, "sys", SimpleNamespace(stdin=SimpleNamespace(buffer=BytesIO(lines)))),
              redirect_stdout(StringIO())):
            await relay._relay()
        self.assertEqual(observed, [("dot:2", "gpt-6.3-astra:max"), ("dot:5", None),
                                    ("dot:4", "gpt-6:high"), ("dot:2", "gpt-6.3-astra:max"),
                                    ("local", None), ("local", None)])

    async def test_model_labels_are_local_per_request_and_do_not_identify_connections(self):
        key = relay.RELAY_MODEL_HEADER.lower().encode("ascii")

        async def endpoint(received, receive, send):
            alias, _, _ = await self.observe(received, receive, send)
            return alias, relay.relay_model_hint.get()

        app = relay._listener_dispatch(endpoint, LOCAL)
        first, second = await asyncio.gather(*[
            app(scope(LOCAL, (HINT, A), (key, b"gpt-6.3-astra:" + effort)), None, None)
            for effort in (b"max", b"high")
        ])
        self.assertIs(first[0], second[0])
        self.assertEqual(first[1], relay.ModelHint("gpt-6.3-astra", "max"))
        self.assertEqual(second[1].effort, "high")
        self.assertIsNone(relay.relay_model_hint.get())
        valid = (key, b"gpt-6.3-astra:max")
        for port, headers in ((PUBLIC, [valid]), (LOCAL, []), (LOCAL, [valid, valid]),
                              (LOCAL, [(key, b"<bad>:wrong")]), (LOCAL, [(key, b"bad")])):
            _, info = await app(scope(port, (HINT, A), *headers), None, None)
            self.assertIsNone(info)
        meta = {"model": "gpt-6", "ignored": "private"}
        self.assertEqual(relay._frame_model({"params": {"_meta": meta}}, first[1]), relay.ModelHint("gpt-6"))
        self.assertEqual(relay._frame_model({"params": {"arguments": meta}}, first[1]), first[1])

    async def test_bounded_listener_cache(self):
        app = relay._listener_dispatch(self.observe, LOCAL)
        before = await app(scope(LOCAL, (HINT, A)), None, None)
        for i in range(relay._MAX_RELAY_INSTANCES):
            await app(scope(LOCAL, (HINT, f"{i:032x}".encode())), None, None)
        after = await app(scope(LOCAL, (HINT, A)), None, None)
        self.assertIsNot(before[0], after[0])

    async def test_stdio_to_asgi_reuses_hint_only_per_relay_instance(self):
        hints, aliases, models = [], [], []

        async def endpoint(received, receive, send):
            req = Request(received, receive)
            self.assertNotIn(relay.RELAY_INSTANCE_HEADER, req.headers)
            self.assertNotIn(relay.RELAY_DISPLAY_HEADER, req.headers)
            self.assertNotIn(relay.RELAY_MODEL_HEADER, req.headers)
            models.append(relay.relay_model_hint.get())
            self.assertNotIn(relay.BUDGET_HEADER, req.headers)
            self.assertIsNotNone(relay.request_deadline.get())
            self.assertTrue(relay.local_request.get())
            aliases.append(relay.relay_instance.get())
            frame = await req.json()
            reply = JSONResponse({"jsonrpc": "2.0", "id": frame["id"], "result": {}})
            await reply(received, receive, send)

        dispatch = relay._listener_dispatch(endpoint, LOCAL)

        async def capture(received, receive, send):
            hints.append(Request(received).headers[relay.RELAY_INSTANCE_HEADER])
            await dispatch(received, receive, send)

        lines = b"".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": "ping"}).encode() + b"\n"
                         for i in range(2))
        model = relay.ModelHint("gpt-6.3-astra", "max")
        for options in ({}, {"client_name": "dot", "agent": 3, "model_hint": model}):
            client = httpx.AsyncClient(transport=httpx.ASGITransport(app=capture), trust_env=False)
            with (
                patch.object(relay, "_current_channel", return_value=(LOCAL, PUBLIC, "fixture")),
                patch.object(relay.httpx, "AsyncClient", return_value=client),
                patch.object(relay, "sys", SimpleNamespace(stdin=SimpleNamespace(buffer=BytesIO(lines)))),
                redirect_stdout(StringIO()) as out,
            ):
                await relay._relay(**options)
            self.assertEqual([json.loads(s) for s in out.getvalue().splitlines()],
                             [{"jsonrpc": "2.0", "id": i, "result": {}} for i in range(2)])
            self.assertIsNone(relay.relay_instance.get())
        self.assertEqual(len(hints), 4)
        self.assertEqual(models, [None, None, model, model])
        self.assertEqual([a.display_tag for a in aliases], [None, None, "dot:3", "dot:3"])
        for i in (0, 2):
            self.assertRegex(hints[i], r"^[a-f0-9]{32}$")
            self.assertEqual(hints[i], hints[i + 1])
            self.assertIsInstance(aliases[i], ClientInstance)
            self.assertIs(aliases[i], aliases[i + 1])
            self.assertNotEqual(aliases[i].value, hints[i])
        self.assertNotEqual(hints[0], hints[2])
        self.assertIsNot(aliases[0], aliases[2])
