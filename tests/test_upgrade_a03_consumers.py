"""A03 budget consumers. Synthetic clocks, queues, editors and streams only."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ImageContent, TextContent

import blender_bridge
from blender_bridge import BlenderBridge, BlenderBridgeError
import code_mode
from code_mode import SandboxError
from codex_relay import request_deadline
from relay_protocol import Deadline
import server
from unity_bridge import UnityBridgeError
import visual_review
from visual_review import VisualReview
from workspace import Workspace


class Clock:
    now = 100.0
    perf_counter = staticmethod(time.perf_counter)
    time = staticmethod(time.time)

    def monotonic(self):
        return self.now

    def spend(self, seconds=1.2):
        self.now += seconds


class Offline(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name in ("socket.socket.connect", "asyncio.open_connection", "subprocess.Popen"):
            guard = self.enterContext(patch(name, side_effect=AssertionError(name)))
            self.addCleanup(guard.assert_not_called)
        self.clock = Clock()
        # Never change the event loop's own monotonic clock.
        for module in (blender_bridge, code_mode, server, visual_review):
            self.enterContext(patch.object(module, "time", self.clock))
        self.enterContext(patch("relay_protocol.monotonic", self.clock.monotonic))
        self.enterContext(patch("project_jobs.time", self.clock))

    def workspace(self):
        return Workspace(Path(self.enterContext(TemporaryDirectory(prefix="consumer-test-"))))


class BlenderWireBudget(Offline):
    """Check the last boundary, not only the arguments of a fake bridge."""

    async def probe(self, delay):
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), is_closing=lambda: False)
        if delay == "write":
            writer.write.side_effect = lambda _: self.clock.spend()
        bridge = BlenderBridge()
        connects = []
        if delay == "reconnect":
            bridge._writer = writer

        async def acquire():
            if delay == "queue":
                self.clock.spend()
            return True

        class Lock:
            async def __aenter__(self):
                await acquire()
                return self

            async def __aexit__(self, *args):
                pass

        async def connect(timeout):
            connects.append(timeout)
            if delay == ("connect" if len(connects) == 1 else "reconnect"):
                self.clock.spend()
            return None, writer

        async def read(reader, *, deadline):
            if delay == "reconnect" and len(connects) == 1:
                raise blender_bridge._EmptyReadEOF()
            return {"status": "success", "result": {}}

        bridge._get_lock = Lock
        bridge._ensure_connected_locked = connect
        bridge._read_response_locked = read
        bridge._disconnect_locked = AsyncMock()
        with self.assertRaises(BlenderBridgeError) as caught:
            await bridge.send_command("ping" if delay == "reconnect" else "execute_code", {},
                                      timeout=10.0, deadline=self.clock.now + 1)
        return writer, caught.exception

    async def test_queue_connect_reconnect_cannot_refresh_budget(self):
        for delay, expected in (("queue", 0), ("connect", 0), ("reconnect", 1)):
            with self.subTest(delay=delay):
                writer, error = await self.probe(delay)
                self.assertEqual(writer.write.call_count, expected)
                if expected == 0:
                    self.assertIs(error.dispatched, False)

    async def test_post_write_timeout_never_replays(self):
        writer, error = await self.probe("write")
        writer.write.assert_called_once()
        self.assertIs(error.dispatched, True)
        self.assertEqual(error.retry, "inspect_first")


    async def test_closed_writer_cleanup_cannot_buy_another_connect(self):
        bridge = BlenderBridge()
        bridge._disconnect_locked = AsyncMock(side_effect=self.clock.spend)
        with self.assertRaises(BlenderBridgeError) as caught:
            await bridge.send_command("execute_code", {}, timeout=3.0, deadline=self.clock.now + 0.1)
        self.assertIs(caught.exception.dispatched, False)

    async def test_subsecond_remaining_reaches_real_bridge_without_new_floor(self):
        bridge = BlenderBridge()
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
        seen = []

        async def connect(timeout):
            seen.append(timeout)
            self.clock.spend(0.2)
            return None, writer

        bridge._ensure_connected_locked = connect
        with self.assertRaises(BlenderBridgeError) as caught:
            await code_mode.run_code(self.workspace(), "blender.execute_code('fixture')",
                                     blender_bridge=bridge, blender_error_type=BlenderBridgeError,
                                     deadline=self.clock.now + 0.1)
        self.assertFalse(caught.exception.dispatched)
        self.assertEqual(len(seen), 1)
        self.assertAlmostEqual(seen[0], 0.1)
        writer.write.assert_not_called()


class BlenderCancellation(Offline):
    def fixture(self):
        bridge = BlenderBridge()
        lock = bridge._get_lock()
        reader = SimpleNamespace(read=AsyncMock(return_value=b'{"status":"success","result":{"executed":true}}'))
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), close=Mock(), wait_closed=AsyncMock(),
                                 is_closing=lambda: False)
        bridge._reader, bridge._writer = reader, writer
        return bridge, lock, reader, writer

    def start(self, bridge, *, script="blender.execute_code('fixture')", before_call=None):
        return asyncio.create_task(code_mode.run_code(
            self.workspace(), script, blender_bridge=bridge, blender_error_type=BlenderBridgeError,
            timeout=3, before_call=before_call))

    async def test_cancelled_lock_wait_never_sends_even_if_release_wins_the_loop(self):
        for race in (False, True):
            with self.subTest(release_first=race):
                bridge, lock, reader, writer = self.fixture()
                await lock.acquire()
                task = self.start(bridge)
                async with asyncio.timeout(2):
                    while not lock._waiters:
                        await asyncio.sleep(0)
                if race:
                    lock.release()  # Wake the RPC first. Do not yield before cancellation.
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                if not race:
                    lock.release()
                async with asyncio.timeout(1), lock:
                    writer.write.assert_not_called()
                    writer.drain.assert_not_awaited()
                    reader.read.assert_not_awaited()

    async def test_cancel_during_connect_or_reconnect_even_if_cleanup_eats_cancel(self):
        for reconnect in (False, True):
            with self.subTest(reconnect=reconnect):
                bridge, lock, reader, writer = self.fixture()
                arrived = asyncio.Event()
                resume = asyncio.Event()
                attempts = []

                async def connect(_timeout):
                    attempts.append(1)
                    if not reconnect or len(attempts) == 2:
                        arrived.set()
                        try:
                            await resume.wait()
                        except asyncio.CancelledError:
                            asyncio.current_task().uncancel()  # Deliberately hostile adapter cleanup.
                    return reader, writer

                if reconnect:
                    reader.read.side_effect = [b"", b'{"status":"success","result":{}}']
                bridge._ensure_connected_locked = connect
                task = self.start(bridge, script="blender.ping()" if reconnect else "blender.execute_code('fixture')")
                await asyncio.wait_for(arrived.wait(), 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 1)
                resume.set()
                async with asyncio.timeout(1), lock:
                    self.assertEqual(writer.write.call_count, int(reconnect))
                    self.assertEqual(writer.drain.await_count, int(reconnect))

    async def test_cancel_after_dispatch_closes_stream_without_replay(self):
        bridge, lock, reader, writer = self.fixture()
        arrived = asyncio.Event()
        resume = asyncio.Event()

        async def drain():
            arrived.set()
            await resume.wait()

        writer.drain.side_effect = drain
        task = self.start(bridge)
        await asyncio.wait_for(arrived.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        resume.set()
        async with asyncio.timeout(1), lock:
            writer.write.assert_called_once()
            writer.close.assert_called_once()
            reader.read.assert_not_awaited()

    async def test_cancel_waits_for_before_cleanup_without_sending(self):
        bridge, lock, reader, writer = self.fixture()
        entered, drained = asyncio.Event(), asyncio.Event()

        async def before(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                drained.set()

        task = self.start(bridge, before_call=before)
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        self.assertTrue(drained.is_set())
        writer.write.assert_not_called()


class SandboxBudget(Offline):
    async def test_expired_worker_queue_never_restarts_the_clock(self):
        real = asyncio.to_thread
        ws = self.workspace()

        async def deferred(fn, *args, **kwargs):
            self.clock.spend(2)
            return await real(fn, *args, **kwargs)

        for timeout, budget in ((30, 1), (1, 30)):
            with (self.subTest(timeout=timeout), patch("code_mode.asyncio.to_thread", deferred),
                  patch.object(ws, "create_file") as write):
                with self.assertRaises(SandboxError):
                    await code_mode.run_code(ws, "create_file('mock', 'no')",
                                             timeout=timeout, deadline=self.clock.now + budget)
                write.assert_not_called()

    async def test_expiry_waiting_for_file_lock_or_preparing_edit_prevents_apply(self):
        ws = self.workspace()
        for stage in ("lock", "prepare"):
            with self.subTest(stage=stage):
                lock = Mock()
                def acquire(*args, **kwargs):
                    if stage == "lock":
                        self.clock.spend()
                    return True

                def prepare(*args, **kwargs):
                    self.clock.spend()
                    return SimpleNamespace(diff="", path="fixture")

                lock.acquire.side_effect = acquire
                with patch.object(ws, "prepare_edit", side_effect=prepare) as edit, patch.object(ws, "apply") as apply:
                    with self.assertRaises(SandboxError):
                        await code_mode.run_code(ws, "replace_text('fixture', 'sha', 'old', 'new')",
                                                 write_lock=lock, deadline=self.clock.now + 1)
                self.assertEqual(edit.call_count, int(stage == "prepare"))
                apply.assert_not_called()
                lock.release.assert_called_once()

    async def test_notify_after_budget_is_not_dispatched(self):
        calls = []

        def notify(*_):
            calls.append(True)
            self.clock.spend()
            return {}

        for fn in (code_mode.run_query, code_mode.run_code):
            calls.clear()
            ws = self.workspace()
            with self.subTest(fn=fn.__name__), self.assertRaises(SandboxError):
                result = fn(ws, "notify_done(); notify_done()", deadline=self.clock.now + 1, notify_callback=notify)
                if asyncio.iscoroutine(result):
                    await result
            self.assertEqual(calls, [True])

    async def test_before_call_media_cannot_run_out_the_clock_and_then_dispatch(self):
        async def before(*_):
            self.clock.spend()

        for editor in ("unity", "blender"):
            with self.subTest(editor=editor):
                send = AsyncMock(return_value={})
                options = {"bridge": SimpleNamespace(call_tool=send), "error_type": UnityBridgeError}
                script = "unity.call_tool('manage_editor', {'action':'pause'})"
                if editor == "blender":
                    options = {"blender_bridge": SimpleNamespace(send_command=send),
                               "blender_error_type": BlenderBridgeError}
                    script = "blender.command('execute_code', {'code':'pass'})"
                with self.assertRaises((SandboxError, BlenderBridgeError, UnityBridgeError)):
                    await code_mode.run_code(self.workspace(), script, before_call=before,
                                             deadline=self.clock.now + 1, **options)
                send.assert_not_awaited()

    async def test_old_adapter_receives_no_new_keyword_and_type_error_is_not_replayed(self):
        calls = []

        async def legacy(cmd, params, *, timeout):
            calls.append((cmd, timeout))
            raise TypeError("failure inside adapter")

        with self.assertRaises(SandboxError):
            await code_mode.run_code(self.workspace(), "blender.command('execute_code', {'code':'pass'})",
                                     blender_bridge=SimpleNamespace(send_command=legacy),
                                     deadline=self.clock.now + 2)
        self.assertEqual(len(calls), 1)
        self.assertTrue(0 < calls[0][1] <= 2)


class MediaBudget(Offline):
    async def test_queue_or_before_expiry_blocks_operation_and_releases_lock(self):
        for phase in ("queue", "before"):
            with self.subTest(phase=phase):
                async def acquire():
                    if phase == "queue":
                        self.clock.spend()
                    return True

                async def shot(**kwargs):
                    self.clock.spend()
                    return []

                lock = SimpleNamespace(acquire=acquire, release=Mock())
                capture = AsyncMock(side_effect=shot)
                operation = AsyncMock(return_value={})
                review = VisualReview(lock, capture, deadline=self.clock.now + 1)
                with self.assertRaises(ToolError):
                    await review.run(operation, "scene_view")
                operation.assert_not_awaited()
                self.assertEqual(capture.await_count, int(phase == "before"))
                lock.release.assert_called_once()

    async def test_expired_optional_after_does_not_invalidate_confirmed_effect(self):
        async def operation():
            self.clock.spend()
            return {"result": "applied"}

        shot = AsyncMock(return_value=[TextContent(type="text", text=json.dumps({"captureSource": "scene_view"})),
                                       ImageContent(type="image", mimeType="image/png", data="AA==")])
        lock = asyncio.Lock()
        review = VisualReview(lock, shot, deadline=self.clock.now + 1)
        reply = await review.run(operation, "scene_view")
        self.assertFalse(reply.isError)
        self.assertEqual(reply.structuredContent["result"], "applied")
        self.assertIn("after_error", reply.structuredContent["visual_checks"][0])
        shot.assert_awaited_once()
        self.assertFalse(lock.locked())


class ServerConsumers(Offline):
    def app(self, *, unity=None, blender=None, **settings):
        with patch("server.UnityBridge", return_value=unity), patch("server.BlenderBridge", return_value=blender):
            app = server.create_server(self.workspace(),
                                       unity_mcp_url="http://127.0.0.1:9999/mcp" if unity else None,
                                       blender_mcp_addr="127.0.0.1:9876" if blender else None, **settings)
        self.addAsyncCleanup(app._close_bridges)
        return app

    async def test_direct_edit_rechecks_lock_and_preparation(self):
        for stage in ("lock", "prepare"):
            with self.subTest(stage=stage):
                lock = Mock()
                def acquire(*, timeout):
                    self.assertAlmostEqual(timeout, 1)
                    if stage == "lock":
                        self.clock.spend()
                    return True

                lock.acquire.side_effect = acquire
                with patch("server.Lock", return_value=lock):
                    app = self.app()
                with (patch.object(Workspace, "prepare_edit", side_effect=lambda *_: self.clock.spend()) as edit,
                      patch.object(Workspace, "apply") as apply):
                    token = request_deadline.set(Deadline.after(1))
                    try:
                        with self.assertRaisesRegex(ToolError, "expired"):
                            await app.call_tool("replace_text", dict(path="fixture.txt", sha256="0"*64,
                                                                      old_text="old", new_text="new"))
                    finally:
                        request_deadline.reset(token)
                    self.assertEqual(edit.call_count, int(stage == "prepare"))
                    apply.assert_not_called()
                    lock.release.assert_called_once()

    async def test_camera_spent_budget_only_allows_restoration(self):
        dispatched = []

        async def send(tool, args, **kwargs):
            dispatched.append(tool)
            if len(dispatched) == 1:
                self.clock.spend()
                return dict(changed=True, orig_index=0, chosen_index=1)
            return dict(restored=True)

        editor = SimpleNamespace(close=AsyncMock(), supports_tool=AsyncMock(return_value=True),
                                 call_tool=send, url="http://127.0.0.1:9999/mcp")
        app = self.app(unity=editor)
        token = request_deadline.set(Deadline.after(1))
        try:
            with patch("server._extract_unity_execute_result", side_effect=lambda x: x):
                with self.assertRaisesRegex(ToolError, "expired"):
                    await app.call_tool("unity_screenshot", {"capture_source": "game_view"})
        finally:
            request_deadline.reset(token)
        self.assertEqual(dispatched, ["execute_code", "execute_code"])

    async def test_rpc_cancel_before_or_after_write_has_different_receipt(self):
        for sent in (False, True):
            with self.subTest(sent=sent):
                bridge = BlenderBridge()
                bridge._get_lock()
                writer = SimpleNamespace(write=Mock(), drain=AsyncMock(side_effect=asyncio.CancelledError),
                                         close=Mock(), wait_closed=AsyncMock(), is_closing=lambda: False)
                bridge._reader, bridge._writer = SimpleNamespace(read=AsyncMock()), writer
                bridge.capture_viewport_screenshot = AsyncMock(side_effect=BlenderBridgeError("mock"))
                if not sent:
                    bridge._ensure_connected_locked = AsyncMock(side_effect=asyncio.CancelledError)
                app = self.app(blender=bridge, code_mode_only=True)
                reply = await app.call_tool("run_code", {"code": "blender.execute_code('fixture')",
                                                         "outcome_version": 1})
                self.assertEqual(writer.write.call_count, int(sent))
                summary = reply.structuredContent["outcome"]
                self.assertEqual(summary["effect"], "unknown" if sent else "none")
                issue = summary["issues"][0]
                self.assertEqual(issue["retry"], "inspect_first" if sent else "after_fix")
                if not sent:
                    self.assertIs(issue["dispatched"], False)

    async def test_legacy_adapter_raises_type_error_after_one_write_is_unknown(self):
        write = Mock()

        async def legacy(cmd, params, *, timeout):
            write("fixture")
            raise TypeError("adapter crashed after send")

        adapter = SimpleNamespace(close=AsyncMock(), send_command=legacy, address="127.0.0.1:9876",
                                  capture_viewport_screenshot=AsyncMock(side_effect=BlenderBridgeError("mock")))
        app = self.app(blender=adapter, code_mode_only=True)
        reply = await app.call_tool("run_code", {"code": "blender.execute_code('fixture')", "outcome_version": 1})
        write.assert_called_once_with("fixture")
        summary = reply.structuredContent["outcome"]
        self.assertEqual((summary["status"], summary["effect"]), ("unknown", "unknown"))
        issue = summary["issues"][0]
        self.assertEqual((issue["code"], issue["retry"]), ("BLENDER_OUTCOME_UNKNOWN", "inspect_first"))
        self.assertEqual(reply.structuredContent["next"], "inspect")

    async def test_blender_deadline_issues_distinguish_pre_and_post_write(self):
        for dispatched in (False, True):
            with self.subTest(dispatched=dispatched):
                calls = []
                async def send(cmd, params, *, timeout, deadline):
                    calls.append(deadline)
                    raise blender_bridge.BlenderDeadlineError(dispatched=dispatched)

                editor = SimpleNamespace(close=AsyncMock(), send_command=send, address="127.0.0.1:9876",
                                         capture_viewport_screenshot=AsyncMock(side_effect=BlenderBridgeError("mock")))
                app = self.app(blender=editor, code_mode_only=True)
                token = request_deadline.set(Deadline.after(1))
                try:
                    reply = await app.call_tool("run_code", {"code": "blender.execute_code('fixture')",
                                                             "outcome_version": 1})
                finally:
                    request_deadline.reset(token)
                self.assertEqual(calls, [self.clock.now + 1])
                outcome = reply.structuredContent["outcome"]
                self.assertEqual(outcome["effect"], "unknown" if dispatched else "none")
                issue = outcome["issues"][0]
                self.assertEqual(issue["retry"], "inspect_first" if dispatched else "after_fix")
                if not dispatched:
                    self.assertIs(issue["dispatched"], False)


class JobBudget(Offline):
    async def test_admitted_job_starts_with_own_budget_not_pollers_remainder(self):
        ws = self.workspace()
        app = server.create_server(ws, code_mode_only=True)
        self.addAsyncCleanup(app._close_bridges)
        observed = []
        completed = asyncio.Event()

        async def probe(workspace, code, **kwargs):
            observed.append((kwargs.get("deadline"), request_deadline.get().expires_at))
            if code == "parent":
                result = await asyncio.to_thread(kwargs["job_callback"], ws.root, "tests", None, None)
                return {"result": result}
            completed.set()
            return {"result": {"ok": True}}

        token = request_deadline.set(Deadline.after(1))
        try:
            with patch("server.execute_code_mode", side_effect=probe):
                await app.call_tool("run_code", {"code": "parent"})
                await asyncio.wait_for(completed.wait(), 2)
            self.assertEqual(observed, [(101.0, 101.0), (255.0, 255.0)])
            self.assertEqual(request_deadline.get().expires_at, 101.0)
        finally:
            request_deadline.reset(token)
