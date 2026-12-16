"""A03: the ASGI listener decides the route. No live channel, socket or user profile."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp.exceptions import ToolError

from codex_relay import _listener_dispatch, local_request, request_deadline
from gemini_http import GeminiAuthorization, SCOPE
from relay_protocol import BUDGET_HEADER, Deadline
from server import create_server
from workspace import Workspace


PUBLIC, LOCAL = 8765, 8766
KEY = BUDGET_HEADER.lower().encode("ascii")


def scope(port, *headers):
    return {"type": "http", "server": ("127.0.0.1", port), "path": "/mcp", "method": "POST",
            "headers": [(b"host", b"localhost:8766"), (b"x-forwarded-port", b"8766"), *headers]}


class BudgetBoundary(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target in ("socket.socket.connect", "subprocess.Popen", "codex_relay.channel"):
            guard = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(guard.assert_not_called)
        self.clock = self.enterContext(patch("relay_protocol.monotonic", return_value=100.0))
        # The review now receives that same absolute, process-monotonic deadline.
        self.enterContext(patch("visual_review.time", SimpleNamespace(
            monotonic=self.clock, perf_counter=time.perf_counter)))

    async def test_invalid_local_budget_and_origin_are_not_dispatched(self):
        app = AsyncMock()
        dispatch = _listener_dispatch(app, LOCAL)
        for value in (b"0", b"-1", b" 12", b"+2", b"1.0", b"335001", b"1234567890", b"\xff", b"9" * 2048):
            with self.subTest(value=value[:8]):
                send = AsyncMock()
                await dispatch(scope(LOCAL, (KEY, value)), AsyncMock(), send)
                self.assertEqual(send.await_args_list[0].args[0]["status"], 400)
        for header, expected in [((KEY.upper(), b"234"), 400), ((b"Origin", b"fixture"), 403)]:
            send = AsyncMock()
            await dispatch(scope(LOCAL, (KEY, b"123"), header), AsyncMock(), send)
            self.assertEqual(send.await_args_list[0].args[0]["status"], expected)
        app.assert_not_awaited()

    async def test_isolated_concurrent_requests_and_legacy_header_absence(self):
        async def probe(request, receive, send):
            self.assertFalse(any(k.lower() == KEY for k, _ in request["headers"]))
            await asyncio.sleep(0)
            bound = request_deadline.get()
            return local_request.get(), bound.remaining() if bound else None

        dispatch = _listener_dispatch(probe, LOCAL)
        calls = [scope(LOCAL, (KEY, b"1250")), scope(LOCAL, (KEY.upper(), b"2500")),
                 scope(LOCAL), scope(PUBLIC, (KEY, b"1"), (KEY.upper(), b"invalid"))]
        values = await asyncio.gather(*(dispatch(s, None, None) for s in calls))
        self.assertEqual(values, [(True, 1.25), (True, 2.5), (True, None), (False, None)])
        self.assertIsNone(request_deadline.get())
        self.assertFalse(local_request.get())

    async def test_public_spoof_ignored_and_context_restored_after_exception_or_cancellation(self):
        parent = Deadline.after(3)
        local_token = local_request.set(True)
        deadline_token = request_deadline.set(parent)
        try:
            for exc in (ValueError, asyncio.CancelledError):
                async def probe(request, receive, send):
                    self.assertFalse(local_request.get())
                    self.assertIsNone(request_deadline.get())
                    self.assertNotIn(KEY, dict(request["headers"]))
                    raise exc()

                with self.assertRaises(exc):
                    await _listener_dispatch(probe, LOCAL)(scope(PUBLIC, (KEY, b"1")), None, None)
                self.assertTrue(local_request.get())
                self.assertIs(request_deadline.get(), parent)
        finally:
            request_deadline.reset(deadline_token)
            local_request.reset(local_token)

    def server(self, notify, *, logged=False, code_mode_only=True, **settings):
        root = Path(self.enterContext(TemporaryDirectory(prefix="a03-test-")))
        app = create_server(Workspace(root), code_mode_only=code_mode_only,
                            notifier=SimpleNamespace(enabled=True, notify_now=notify),
                            activity_log_path=root / "fixture.jsonl" if logged else None, **settings)
        self.addAsyncCleanup(app._close_bridges)
        return app

    async def test_tool_cap_never_extends_budget_and_resets_for_sync_and_async(self):
        seen = []

        def notified(*args):
            seen.append(request_deadline.get().remaining())
            return {"notified": False}

        async def run(*args, **kwargs):
            seen.append(await asyncio.to_thread(lambda: request_deadline.get().remaining()))
            return {"result": "fixture"}

        for logged in (False, True):
            app = self.server(notified, logged=logged)
            with patch("server.execute_code_mode", run):
                for inherited, expected in [(None, [65, 155]), (Deadline.after(335), [65, 155]),
                                            (Deadline.after(2), [2, 2])]:
                    token = request_deadline.set(inherited)
                    try:
                        await app.call_tool("notify_done", {"message": "fixture"})
                        await app.call_tool("run_code", {"code": "fixture", "timeout": 120})
                        self.assertEqual(seen[-2:], expected)
                        self.assertIs(request_deadline.get(), inherited)
                    finally:
                        request_deadline.reset(token)

    async def test_expired_sync_edit_never_reads_snapshot_or_dispatches(self):
        args = dict(path="fixture.txt", sha256="0" * 64, old_text="old", new_text="new")
        for logged in (False, True):
            app = self.server(Mock(), logged=logged, code_mode_only=False)
            with (self.subTest(logged=logged), patch.object(Workspace, "_read") as read,
                  patch.object(Workspace, "prepare_edit") as prepare, patch.object(Workspace, "apply") as apply):
                token = request_deadline.set(Deadline.after(0))
                try:
                    with self.assertRaisesRegex(ToolError, "expired before tool dispatch"):
                        await app.call_tool("replace_text", args)
                finally:
                    request_deadline.reset(token)
                self.assertEqual((read.call_count, prepare.call_count, apply.call_count), (0, 0, 0))

    async def test_logged_edit_rechecks_same_cap_after_slow_snapshot(self):
        app = self.server(Mock(), logged=True, code_mode_only=False)
        args = dict(path="fixture.txt", sha256="0" * 64, old_text="old", new_text="new")

        def snapshot(_path):
            self.clock.return_value += 66
            return SimpleNamespace(raw=b"old", sha256=args["sha256"])

        for inherited in (None, Deadline.after(1)):
            self.clock.return_value = 100.0
            with (self.subTest(inherited=inherited), patch.object(Workspace, "_read", side_effect=snapshot) as read,
                  patch.object(Workspace, "prepare_edit") as prepare, patch.object(Workspace, "apply") as apply):
                token = request_deadline.set(inherited)
                try:
                    with self.assertRaisesRegex(ToolError, "expired before tool dispatch"):
                        await app.call_tool("replace_text", args)
                    self.assertIs(request_deadline.get(), inherited)
                finally:
                    request_deadline.reset(token)
                self.assertEqual((read.call_count, prepare.call_count, apply.call_count), (1, 0, 0))

    async def test_expired_before_admission_has_no_dispatch_in_either_wire_format(self):
        play = Mock()
        app = self.server(play)

        async def probe(request, receive, send):
            self.clock.return_value += 0.2
            with self.assertRaises(ToolError):
                await app.call_tool("notify_done", {"message": "fixture"})
            with self.assertRaises(ToolError):
                await app.call_tool("run_code", {"code": "fixture"})
            reply = await app.call_tool("run_code", {"code": "fixture", "outcome_version": 1})
            self.assertTrue(reply.isError)
            info = reply.structuredContent["outcome"]
            self.assertEqual((info["status"], info["effect"]), ("failed", "none"))
            self.assertEqual(info["issues"][0]["code"], "REQUEST_DEADLINE_EXCEEDED")
            self.assertIs(info["issues"][0]["dispatched"], False)

        with patch("server.execute_code_mode") as execute:
            await _listener_dispatch(probe, LOCAL)(scope(LOCAL, (KEY, b"100")), None, None)
            execute.assert_not_called()
        play.assert_not_called()
        self.assertIsNone(request_deadline.get())

    async def test_asgi_auth_and_tool_use_listener_not_host_or_sender_claims(self):
        resource = "https://project.example/mcp"
        auth = GeminiAuthorization(resource)
        auth.local_secret = "synthetic-local"
        auth.grants.append(SimpleNamespace(access=AccessToken(
            token="synthetic-public", client_id="fixture", resource=resource, scopes=[SCOPE],
            expires_at=int(time.time()) + 300)))
        app = self.server(Mock(), **auth.settings(PUBLIC))
        middleware = auth.app(app)
        inner = middleware.app
        transport = httpx.ASGITransport(app=_listener_dispatch(middleware, LOCAL))

        async def probe(*args, **kwargs):
            return {"result": [local_request.get(), request_deadline.get().remaining()]}

        async with inner.router.lifespan_context(inner), httpx.AsyncClient(transport=transport, trust_env=False) as client:
            for port, identity, expected in ((LOCAL, "synthetic-local", [True, 2.5]),
                                             (PUBLIC, "synthetic-public", [False, 65]),
                                             (PUBLIC, "synthetic-local", None),
                                             (LOCAL, "synthetic-wrong", None)):
                headers = {"Host": "localhost:8765", "X-Forwarded-Port": "8766", BUDGET_HEADER: "2500",
                           "Authorization": "Bearer " + identity, "Accept": "application/json, text/event-stream"}
                payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "run_code", "arguments": {"code": "fixture"}}}
                with patch("server.execute_code_mode", side_effect=probe) as execute:
                    response = await client.post(f"http://127.0.0.1:{port}/mcp", headers=headers, json=payload)
                    if expected is None:
                        self.assertEqual(response.status_code, 401)
                        execute.assert_not_called()
                    else:
                        self.assertEqual(response.status_code, 200)
                        text = response.json()["result"]["content"][0]["text"]
                        self.assertEqual(json.loads(text)["result"], expected)
        self.assertFalse(local_request.get())
        self.assertIsNone(request_deadline.get())
