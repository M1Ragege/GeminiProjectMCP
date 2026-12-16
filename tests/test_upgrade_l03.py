"""L03: existing-task observation only; fake runners, clocks, credentials and editors."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult

from activity_log import telemetry_path_for
import code_mode
from codex_relay import request_deadline
import project_jobs
from project_jobs import ProjectJobs
from relay_protocol import Deadline
import request_trace
import server
from workspace import Workspace, WorkspaceError


class Offline(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name in ("socket.socket.connect", "asyncio.open_connection", "subprocess.Popen", "codex_relay.channel"):
            guard = self.enterContext(patch(name, side_effect=AssertionError(name)))
            self.addCleanup(guard.assert_not_called)


class BoundedObservation(Offline):
    def setUp(self):
        super().setUp()
        self.jobs = ProjectJobs()
        self.release = asyncio.Event()
        self.terminal = Mock()
        self.observed = Mock()
        self.hooks = dict(on_terminal=self.terminal, on_observation=self.observed)
        self.addAsyncCleanup(self.jobs.close)
        self.addCleanup(self.release.set)

        async def run(_script):
            await self.release.wait()
            return {"result": {"ok": True}}

        self.run = AsyncMock(side_effect=run)

    async def start(self):
        reply = await self.jobs.dispatch("A", "tests", None, None, self.run, **self.hooks)
        self.key = reply["job_id"]
        self.task = self.jobs.tasks[self.key][0]
        return reply

    async def poll(self, **options):
        return await self.jobs.dispatch("A", None, None, self.key, None, **self.hooks, **options)

    async def test_only_poll_can_wait_and_only_for_valid_integer_milliseconds(self):
        with patch.object(self.jobs, "command") as command:
            for value in (True, False, 1.0, -1, 3001, "2", None, 1):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    await self.jobs.dispatch("A", "tests", None, None, self.run, wait_ms=value)
            command.assert_not_called()
        with self.assertRaises(WorkspaceError):
            await self.jobs.dispatch("A", "tests", None, None, self.run, deadline=time.monotonic()-1)
        self.assertFalse(self.jobs.tasks)
        self.run.assert_not_awaited()

    async def test_concurrent_close_drains_accepted_job_and_poll_but_rejects_new_start(self):
        await self.start()
        poll = asyncio.create_task(self.poll(wait_ms=3000))
        await asyncio.sleep(0)  # Observer has captured its task and JobRef.
        closing = [asyncio.create_task(self.jobs.close()) for _ in range(2)]
        try:
            await asyncio.sleep(0)
            self.assertTrue(self.jobs._closing)
            self.assertFalse(any(t.done() for t in [poll, *closing]))
            with patch.object(self.jobs, "command", wraps=self.jobs.command) as command:
                with self.assertRaisesRegex(WorkspaceError, "shutting down"):
                    await self.jobs.dispatch("B", "tests", None, None, self.run, **self.hooks)
                command.assert_not_called()
            self.assertEqual(list(self.jobs.tasks), [self.key])
            self.assertEqual((await self.poll())["status"], "running")
            self.terminal.assert_not_called()
        finally:
            self.release.set()
            await asyncio.gather(*closing)
        self.assertEqual((await poll)["status"], "completed")
        self.run.assert_awaited_once()
        self.terminal.assert_called_once()
        self.assertEqual(self.terminal.call_args, self.observed.call_args)
        self.assertFalse(self.jobs.tasks or self.jobs._refs)

    async def test_wrong_project_unknown_and_expired_have_the_same_response_without_wait(self):
        await self.start()
        wait = AsyncMock()
        failures = []
        with patch.object(project_jobs, "asyncio", SimpleNamespace(wait=wait)):
            for root, key in (("B", self.key), ("A", "missing")):
                with self.assertRaises(WorkspaceError) as error:
                    await self.jobs.dispatch(root, None, None, key, None, wait_ms=3000, **self.hooks)
                failures.append(str(error.exception))
        self.release.set()
        await self.task
        with patch.object(project_jobs, "time", SimpleNamespace(monotonic=lambda: time.monotonic()+901)):
            with self.assertRaises(WorkspaceError) as error:
                await self.poll(wait_ms=3000)
            failures.append(str(error.exception))
        self.assertEqual(failures, ["Unknown or expired job in this project."] * 3)
        wait.assert_not_awaited()
        self.observed.assert_called_once()

    async def test_current_remainder_and_reserve_never_extend_a_wait(self):
        now = 100.0
        async def wait(tasks, *, timeout):
            nonlocal now
            self.assertEqual(tasks, {self.task})
            now += timeout
            return set(), tasks

        with patch.object(project_jobs, "time", SimpleNamespace(monotonic=lambda: now)):
            legacy = await self.start()
            self.assertEqual(set(legacy), {"status", "kind", "job_id", "elapsed_ms"})
            with patch.object(project_jobs, "asyncio", SimpleNamespace(wait=AsyncMock(side_effect=wait))) as clock:
                self.assertEqual(await self.poll(wait_ms=0), legacy)
                for request, left, expected in ((3000, 10, 3000), (2000, .15, 50), (100, .01, 0)):
                    with self.subTest(left=left):
                        reply = await self.poll(wait_ms=request, deadline=now+left)
                        self.assertEqual(reply["status"], "running")
                        self.assertEqual(reply["waited_ms"], expected)
                        self.assertEqual(reply["retry_after_ms"], 2000)
                        self.assertEqual(reply["elapsed_ms"], round((now-100)*1000))
                self.assertEqual(clock.wait.await_count, 2)

    async def test_task_completion_wins_boundary_and_repeat_read_never_reemits_terminal(self):
        await self.start()
        async def raced(tasks, *, timeout):
            self.release.set()
            await self.task
            return set(), tasks  # A stale wait result cannot override task.done().

        fake = AsyncMock(side_effect=raced)
        with patch.object(project_jobs, "asyncio", SimpleNamespace(wait=fake)):
            first = await self.poll(wait_ms=1)
            self.assertEqual(first, await self.poll(wait_ms=3000))
            self.assertEqual(first, await self.poll())
        fake.assert_awaited_once()
        self.assertEqual(first["status"], "completed")
        self.assertNotIn("waited_ms", first)
        self.assertNotIn("retry_after_ms", first)
        self.assertEqual(self.observed.call_args, self.terminal.call_args)
        self.terminal.assert_called_once()
        self.run.assert_awaited_once()

    async def test_two_waiters_one_cancelled_one_receives_actual_result(self):
        await self.start()
        with patch.object(self.jobs, "command", side_effect=AssertionError("poll attempted restart")):
            first, second = (asyncio.create_task(self.poll(wait_ms=3000)) for _ in range(2))
            await asyncio.sleep(0)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertFalse(self.task.done() or second.done())
            self.release.set()
            self.assertEqual((await second)["status"], "completed")
        self.assertEqual(self.observed.call_count, 2)  # Start and the surviving poll.
        self.terminal.assert_called_once()
        self.run.assert_awaited_once()

    async def test_waiting_does_not_change_legacy_wire_or_normalize_an_unknown_as_success(self):
        for payload, wire, observed in (({"ok": False}, "failed", "failed"), ({}, "completed", "unknown")):
            with self.subTest(payload=payload):
                self.run.side_effect = None
                self.run.return_value = {"result": payload}
                await self.start()
                reply = await self.poll(wait_ms=3000)
                self.assertEqual(reply, await self.poll())
                self.assertEqual(reply["status"], wire)
                self.assertEqual(self.observed.call_args.args[1], observed)
                self.assertEqual(self.terminal.call_args.args[1], observed)


class Integration(Offline):
    def setUp(self):
        super().setUp()
        for name in ("server.mcp_build_id", "activity_log.mcp_build_id"):
            self.enterContext(patch(name, return_value="fixture"))
        root = Path(self.enterContext(TemporaryDirectory(prefix="l03-")))
        self.path = root / "activity-fixture.jsonl"
        (root / "fixture").mkdir()
        self.ws = Workspace(root / "fixture")
        self.app = server.create_server(self.ws, code_mode_only=True, activity_log_path=self.path)
        self.addAsyncCleanup(self.app._close_bridges)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.addCleanup(self.release.set)
        self.internal = []
        execute = server.execute_code_mode

        async def run(ws, code, **kwargs):
            trace = request_trace.current()
            if trace.origin == "internal":
                self.internal.append(trace)
                self.entered.set()
                await self.release.wait()
                return {"result": {"ok": True}}
            return await execute(ws, code, **kwargs)

        self.enterContext(patch("server.execute_code_mode", run))

    async def call(self, code, **kwargs):
        response = await self.app.call_tool("run_code", dict(code=code, **kwargs))
        if isinstance(response, CallToolResult):
            return response.structuredContent
        return json.loads(response[0].text)

    async def start(self):
        key = (await self.call("start_job('tests')"))["result"]["job_id"]
        await asyncio.wait_for(self.entered.wait(), 2)
        return key

    def rows(self):
        return [json.loads(line) for line in telemetry_path_for(self.path).read_text(encoding="utf-8").splitlines()]

    async def test_one_empty_poll_then_terminal_has_one_job_and_no_hard_wait_failure(self):
        key = await self.start()
        poll = f"job_status('{key}', wait_ms=1)"
        running = await self.call(poll, outcome_version=1)
        self.assertEqual(running["outcome"]["status"], "ok")
        self.assertEqual(running["result"]["status"], "running")
        self.assertEqual(running["result"]["retry_after_ms"], 2000)
        self.release.set()
        terminal = (await self.call(f"job_status('{key}', wait_ms=3000)"))["result"]
        self.assertEqual(terminal["status"], "completed")
        self.assertNotIn("waited_ms", terminal)
        await asyncio.sleep(0)
        rows = self.rows()
        polls = [row for row in rows if row["operation"] == "job_status"]
        self.assertEqual([p["job_state"] for p in polls], ["running", "completed"])
        self.assertEqual(polls[0]["error_code"], "job_wait_expired")
        self.assertEqual(polls[0]["status"], "ok")
        self.assertEqual(len([row for row in rows if row["origin"] == "job"]), 1)
        self.assertEqual(len({r["job_ref"] for r in rows}), 1)
        self.assertEqual(len(self.internal), 1)

    async def test_cancelling_poll_detaches_waiter_and_does_not_block_independent_reads(self):
        key = await self.start()
        entered, detached = asyncio.Event(), asyncio.Event()
        async def wait(tasks, *, timeout):
            entered.set()
            try:
                return await asyncio.wait(tasks, timeout=timeout)
            finally:
                detached.set()

        with patch.object(project_jobs, "asyncio", SimpleNamespace(wait=wait)):
            observer = asyncio.create_task(self.call(f"job_status('{key}', wait_ms=3000)"))
            await asyncio.wait_for(entered.wait(), 1)
            self.assertFalse((await self.call("exists('missing.txt')"))["result"])
            self.assertFalse(observer.done())
            observer.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await observer
            self.assertTrue(detached.is_set())
        self.release.set()
        self.assertEqual((await self.call(f"job_status('{key}', wait_ms=3000)"))["result"]["status"], "completed")
        self.assertEqual(len(self.internal), 1)

    async def test_wait_bound_uses_tighter_of_script_request_and_visual_budget(self):
        key = await self.start()
        wait = AsyncMock(return_value=(set(), set()))
        poll = f"job_status('{key}', wait_ms=3000)"
        with patch.object(project_jobs, "asyncio", SimpleNamespace(wait=wait)):
            for request, script, cap in ((20, 1, .9), (.5, 5, .4)):
                token = request_deadline.set(Deadline.after(request))
                try:
                    await self.call(poll, timeout=script)
                    self.assertLessEqual(wait.await_args.kwargs["timeout"], cap)
                    self.assertIsNotNone(request_deadline.get())
                finally:
                    request_deadline.reset(token)

            async def locked(review, operation, visual):
                async with review.lock:
                    review.locked = True
                    try:
                        return await operation()
                    finally:
                        review.locked = False

            with patch("server.VisualReview.run", locked):
                self.assertEqual((await self.call(poll))["result"]["waited_ms"], 0)
            self.assertEqual(wait.await_count, 2)

    async def test_four_argument_callback_and_new_api_validation(self):
        calls = []
        def old(root, kind, filters, key):
            calls.append(key)
            return {"status": "running"}
        await code_mode.run_code(self.ws, "job_status('abc', wait_ms=0)", job_callback=old)
        self.assertEqual(calls, ["abc"])
        for arg in ("True", "False", "-1", "3001", "1.0", "'100'", "None"):
            with self.subTest(arg=arg), self.assertRaisesRegex(ToolError, "wait_ms"):
                await self.call("job_status('abc', wait_ms=" + arg + ")")
        for code in ("job_status('abc', '', 1)", "job_status(None, wait_ms=1)", "start_job('tests', wait_ms=1)"):
            with self.assertRaises(ToolError):
                await self.call(code)
        self.assertFalse(self.internal)

    async def test_dispatch_ack_timeout_never_resubmits_or_claims_read_effect(self):
        submit = asyncio.run_coroutine_threadsafe
        replies = []

        def lost_ack(coro, loop):
            future = submit(coro, loop)
            def result(timeout):
                replies.append(future.result(timeout=timeout))
                raise TimeoutError
            return SimpleNamespace(result=result, cancel=future.cancel)

        with patch("server.asyncio.run_coroutine_threadsafe", lost_ack):
            start = await self.call("start_job('tests')", outcome_version=1)
            self.assertEqual(start["outcome"]["effect"], "unknown")
            key = replies[0]["job_id"]
            poll = await self.call(f"job_status('{key}')", outcome_version=1)
            self.assertEqual(poll["outcome"]["effect"], "none")
            self.assertEqual(poll["outcome"]["issues"][0]["retry"], "safe_read")
        self.assertEqual([r["error_code"] for r in self.rows()], ["job_dispatch_timeout"] * 2)
        self.assertEqual(len(replies), 2)
        self.assertEqual(len(self.internal), 1)

    async def test_tests_timeout_and_insufficient_budget_have_distinct_trace_and_dispatch(self):
        (self.ws.root / "run_tests.py").write_text("# inert fixture", encoding="utf-8")
        with patch("code_mode.subprocess.run", side_effect=subprocess.TimeoutExpired("mock", .2)) as run:
            short = await self.call("run_tests()", timeout=.5, outcome_version=1)
            run.assert_not_called()
            self.assertEqual(short["outcome"]["verification"], "not_requested")
            self.assertIs(short["outcome"]["issues"][0]["dispatched"], False)
            late = await self.call("run_tests()", timeout=1, outcome_version=1)
            run.assert_called_once()
            self.assertTrue(0 < run.call_args.kwargs["timeout"] <= .5)
            self.assertEqual(late["outcome"]["verification"], "incomplete")
        self.assertEqual([r["error_code"] for r in self.rows()], ["insufficient_time_budget", "tests_timeout"])

    async def test_remaining_budget_rechecked_immediately_before_runner(self):
        (self.ws.root / "run_tests.py").write_text("# inert fixture", encoding="utf-8")
        now = 100.0
        record = code_mode._Sandbox._record_target
        def spend(sandbox, kind, target):
            nonlocal now
            if kind == "tests":
                now += .75
            return record(sandbox, kind, target)

        clock = SimpleNamespace(monotonic=lambda: now, perf_counter=time.perf_counter, time=time.time)
        with (patch.object(code_mode, "time", clock), patch.object(code_mode._Sandbox, "_record_target", spend),
              patch("code_mode.subprocess.run") as run):
            with self.assertRaises(code_mode.SandboxError):
                await code_mode.run_code(self.ws, "run_tests()", deadline=101)
            run.assert_not_called()

    async def pressure(self, workers):
        """Two real waiters maximum; ordinary reads and a second job must finish admission first."""
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(workers, thread_name_prefix="fixture-default"))
        other = self.ws.root.parent / "other"
        other.mkdir()
        self.app = server.create_server((self.ws, Workspace(other)), code_mode_only=True, activity_log_path=self.path)
        self.addAsyncCleanup(self.app._close_bridges)
        started, excess_done = asyncio.Event(), asyncio.Event()
        waits, early, threads = [], [], []
        record = code_mode._Sandbox._record_target

        def mark(sandbox, kind, target):
            if target in ("job:tests", "job:status"):
                threads.append((target, threading.current_thread().name, request_trace.current().origin))
            return record(sandbox, kind, target)

        async def wait(tasks, *, timeout):
            waits.append(tasks)
            if len(waits) >= min(2, workers):
                started.set()
            return await asyncio.wait(tasks, timeout=timeout)

        async def poll(key):
            reply = await self.call(f"p=job_status\np('{key}', wait_ms=2500)", project="fixture", outcome_version=1)
            status = reply["result"]
            if status["status"] == "running":
                early.append(status)
                if len(early) == workers:
                    excess_done.set()
            return status

        fake = SimpleNamespace(wait=wait, create_task=asyncio.create_task, CancelledError=asyncio.CancelledError)
        with patch.object(project_jobs, "asyncio", fake), patch.object(code_mode._Sandbox, "_record_target", mark):
            key = (await self.call("start_job('tests')", project="fixture"))["result"]["job_id"]
            observers = [asyncio.create_task(poll(key)) for _ in range(workers + 2)]
            try:
                await asyncio.wait_for(started.wait(), 1)
                read = await self.call("exists('missing.txt')", project="fixture", timeout=.5)
                self.assertIs(read["result"], False)
                second = await self.call("start_job('tests')", project="other", timeout=.5)
                self.assertEqual(second["result"]["status"], "running")
                await asyncio.wait_for(excess_done.wait(), 1)
                self.assertEqual(len(waits), 2)
                self.assertTrue(all(s["waited_ms"] == 0 and s["retry_after_ms"] == 2000 for s in early))
                self.assertEqual(len(early), workers)
                self.assertTrue(all(not t.done() for group in waits for t in group))
                with self.assertRaisesRegex(ToolError, "Unknown or expired"):
                    await self.call(f"job_status('{key}', wait_ms=2500)", project="other")
                self.assertEqual(len(waits), 2)
                self.assertEqual(len(self.internal), 2)
                self.assertEqual(sum(kind == "job:tests" and name.startswith("fixture-default")
                                     for kind, name, _ in threads), 2)
                self.assertTrue(all(origin == "external" for _, _, origin in threads))
            finally:
                self.release.set()
                replies = await asyncio.gather(*observers, return_exceptions=True)
        self.assertEqual(sum(r["status"] == "completed" for r in replies), 2)
        self.assertEqual(len([r for r in self.rows() if r["operation"] == "job_terminal"]), 2)

    async def test_one_default_worker_and_three_observers(self):
        await self.pressure(1)

    async def test_two_default_workers_and_four_observers(self):
        await self.pressure(2)

    async def test_four_default_workers_and_six_observers(self):
        await self.pressure(4)

    async def test_hint_parses_once_and_misses_only_take_scoped_snapshots(self):
        key = await self.start()
        parse = code_mode.ast.parse
        load = f"p=job_status\np('{key}', wait_ms=2500)"
        inert = "exists('job_status') # job_status('ignored', wait_ms=2500)"
        invalid = "job_status("
        large = "job_status\n" + "pass\n" * code_mode.MAX_AST_NODES
        too_long = "x" * (code_mode.CODE_LIMIT + 1)
        parsed = []

        def count(source, *args, **kwargs):
            if source in (load, inert, invalid, large, too_long):
                parsed.append(source)
            return parse(source, *args, **kwargs)

        with (patch.object(code_mode.ast, "parse", count),
              patch.object(project_jobs.JobBinding, "try_submit", return_value=None) as hint):
            self.assertFalse((await self.call(inert))["result"])
            for source, pattern in ((invalid, "SyntaxError"), (large, "AST exceeds"), (too_long, "string_too_long")):
                with self.assertRaisesRegex(ToolError, pattern):
                    await self.call(source)
            with self.assertRaisesRegex(code_mode.SandboxError, "maximum length"):
                await code_mode.run_code(self.ws, too_long)
            hint.assert_not_called()
            reply = (await self.call(load))["result"]
            hint.assert_called_once()
            self.assertEqual(reply["status"], "running")
            self.assertEqual(reply["waited_ms"], 0)
            self.assertEqual(parsed, [inert, invalid, large, load])
        self.assertEqual(len(self.internal), 1)

    async def test_prepared_worker_cannot_start_job_after_bridge_close(self):
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        submit = project_jobs.JobBinding.try_submit
        queues = []

        def barrier(binding, work):
            def pause():
                queues.append(binding.jobs)
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(4):
                    raise AssertionError("fixture barrier timed out")
                return work()
            return submit(binding, pause)

        with (patch.object(project_jobs.JobBinding, "try_submit", barrier),
              patch.object(ProjectJobs, "command", wraps=ProjectJobs.command) as command):
            owner = asyncio.create_task(self.call("p=job_status\nresult=start_job('tests')"))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                await asyncio.wait_for(self.app._close_bridges(), 1)
                self.assertTrue(queues[0]._closing)
                self.assertFalse(queues[0].tasks)
            finally:
                release.set()
            with self.assertRaisesRegex(ToolError, "shutting down"):
                await asyncio.wait_for(owner, 1)
            self.assertEqual(len(queues), 1)
            command.assert_not_called()
            self.assertFalse(queues[0].tasks or queues[0]._refs)
            self.assertFalse(self.internal)

    async def test_closed_scheduler_never_falls_back_or_admits_an_unhinted_start(self):
        await self.app._close_bridges()
        with (patch.object(Workspace, "exists", return_value=False) as exists,
              patch.object(ProjectJobs, "command", wraps=ProjectJobs.command) as command):
            with self.assertRaisesRegex(ToolError, "shutting down"):
                await self.call("p=job_status\nexists('never')")
            with self.assertRaisesRegex(ToolError, "shutting down"):
                await self.call("start_job('tests')")
            exists.assert_not_called()
            command.assert_not_called()
            self.assertFalse(self.internal)

    async def test_cancelled_owner_cannot_free_a_worker_that_has_not_exited(self):
        loop = asyncio.get_running_loop()
        key = await self.start()
        gate = threading.Event()
        occupied = asyncio.Event()
        entered, raw = [], []
        submit = project_jobs.JobBinding.try_submit

        def barrier(binding, work):
            def pause():
                entered.append(True)
                if len(entered) == 2:
                    loop.call_soon_threadsafe(occupied.set)
                if not gate.wait(4):
                    raise AssertionError("fixture barrier timed out")
                return work()
            future = submit(binding, pause)
            if future is not None:
                raw.append(future)
            return future

        late = f"exists('never'); job_status('{key}', wait_ms=2500)"
        with (patch.object(project_jobs.JobBinding, "try_submit", barrier),
              patch.object(Workspace, "exists", side_effect=AssertionError("late script")) as exists):
            owners = [asyncio.create_task(self.call(late)) for _ in range(2)]
            try:
                await asyncio.wait_for(occupied.wait(), 1)
                for owner in owners:
                    owner.cancel()
                for owner in owners:
                    with self.assertRaises(asyncio.CancelledError):
                        await owner
                snapshot = await self.call(f"job_status('{key}', wait_ms=2500)", timeout=.5)
                self.assertEqual(snapshot["result"]["waited_ms"], 0)
                self.assertEqual(len(raw), 2)
            finally:
                gate.set()
                await asyncio.gather(*(asyncio.wrap_future(f) for f in raw), return_exceptions=True)
                await asyncio.gather(*owners, return_exceptions=True)
            exists.assert_not_called()
        self.assertEqual(len(self.internal), 1)
        self.release.set()
        done = await self.call(f"job_status('{key}', wait_ms=2500)")
        self.assertEqual(done["result"]["status"], "completed")

    async def test_deadline_after_preparation_blocks_submission_and_first_action(self):
        now = 100.0
        parse = code_mode.ast.parse

        def spend(source, *args, **kwargs):
            nonlocal now
            tree = parse(source, *args, **kwargs)
            now += 2
            return tree

        jobs = ProjectJobs()
        self.addAsyncCleanup(jobs.close)
        callback = Mock()
        clock = SimpleNamespace(monotonic=lambda: now, perf_counter=time.perf_counter, time=time.time)
        with (patch.object(code_mode, "time", clock), patch("code_mode.ast.parse", spend),
              patch.object(project_jobs.JobBinding, "try_submit") as submit, patch.object(Workspace, "exists") as exists):
            with self.assertRaisesRegex(code_mode.SandboxError, "timed out"):
                await code_mode.run_code(self.ws, "exists('never'); job_status('abc', wait_ms=100)",
                                         deadline=101, job_callback=project_jobs.JobBinding(jobs, callback))
        submit.assert_not_called()
        exists.assert_not_called()
        callback.assert_not_called()

    async def test_slots_span_all_job_queues_and_release_on_submit_failure_or_exit(self):
        one, two = ProjectJobs(), ProjectJobs()
        self.addAsyncCleanup(one.close)
        self.addAsyncCleanup(two.close)
        a = project_jobs.JobBinding(one, Mock())
        b = project_jobs.JobBinding(two, Mock())
        with patch.object(one._poll_pool, "submit", side_effect=RuntimeError("test")):
            with self.assertRaisesRegex(RuntimeError, "test"):
                a.try_submit(lambda: None)
        gate = threading.Event()
        held = [a.try_submit(lambda: gate.wait(3)) for _ in range(2)]
        try:
            self.assertTrue(all(held))
            self.assertIsNone(b.try_submit(lambda: None))
        finally:
            gate.set()
            await asyncio.gather(*(asyncio.wrap_future(f) for f in held if f))
        self.assertEqual(await asyncio.wrap_future(b.try_submit(lambda: 7)), 7)
        await two.close()
        work = Mock()
        with self.assertRaisesRegex(WorkspaceError, "shutting down"):
            b.try_submit(work)
        work.assert_not_called()
