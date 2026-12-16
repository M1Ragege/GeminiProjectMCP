"""Synthetic job observations only. No editors, files or subprocesses."""

import asyncio
from contextvars import ContextVar
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import project_jobs
from project_jobs import ProjectJobs
from request_trace import JobRef
from workspace import WorkspaceError


async def success(code):
    return {"result": {"ok": True, "private": "fixture-output"}}


class JobObservations(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.jobs = ProjectJobs()
        self.addAsyncCleanup(self.jobs.close)
        self.observed = []
        self.terminal = []

    def hooks(self):
        return dict(on_terminal=lambda *args: self.terminal.append(args),
                    on_observation=lambda *args: self.observed.append(args))

    async def start(self, run=success, root="A"):
        return await self.jobs.dispatch(root, "tests", ["fixture-filter"], None, run, **self.hooks())

    async def poll(self, key, root="A"):
        return await self.jobs.dispatch(root, None, None, key, None, **self.hooks())

    async def drain(self, key):
        task = self.jobs.tasks[key][0]
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)  # done callbacks may still be queued

    async def test_one_terminal_per_job_and_observations_only_after_scope_check(self):
        started = await self.start()
        key = started["job_id"]
        ref, state = self.observed[0]
        self.assertIsInstance(ref, JobRef)
        self.assertNotIn(ref.value, str(started))
        self.assertEqual(state, "running")
        self.assertEqual(set(started), {"job_id", "kind", "status", "elapsed_ms"})
        for root, job_id in (("B", key), ("A", ref.value), ("A", "missing")):
            with self.assertRaises(WorkspaceError):
                await self.poll(job_id, root)
        with self.assertRaises(WorkspaceError):
            await self.start()
        self.assertEqual(len(self.observed), 1)
        for _ in range(4):
            self.assertEqual((await self.poll(key))["status"], "running")
        await self.drain(key)
        for _ in range(3):
            reply = await self.poll(key)
            self.assertEqual(reply["status"], "completed")
            self.assertEqual(reply["result"]["private"], "fixture-output")
            self.assertNotIn(ref.value, str(reply))
        self.assertEqual(self.observed, [(ref, "running")] * 5 + [(ref, "completed")] * 3)
        self.assertEqual(self.terminal, [(ref, "completed")])

    async def test_cancel_before_first_step_and_during_execution(self):
        for before_start in (True, False):
            entered = asyncio.Event()

            async def wait(code):
                entered.set()
                await asyncio.Future()

            key = (await self.start(wait))["job_id"]
            ref = self.observed[-1][0]
            if not before_start:
                await entered.wait()
            self.jobs.tasks[key][0].cancel()
            await self.drain(key)
            self.assertEqual(entered.is_set(), not before_start)
            self.assertEqual(self.terminal.count((ref, "cancelled")), 1)
            self.assertEqual((await self.poll(key))["status"], "cancelled")
        self.assertEqual(len(self.terminal), 2)

    async def test_normalized_states_do_not_echo_result_or_error(self):
        for raw, wire_state, observed in (
            ({"result": {"ok": False}}, "failed", "failed"),
            ({"result": {"success": True}}, "completed", "completed"),
            ({"result": {"private": "fixture"}}, "completed", "unknown"),
            ({"result": {"ok": "yes"}}, "completed", "unknown"),
            ({"result": {"compile_state": "unknown", "success": True}}, "failed", "failed"),
            ({"truncated": True, "result": {}}, "error", "error"),
        ):
            key = (await self.start(AsyncMock(return_value=raw)))["job_id"]
            ref = self.observed[-1][0]
            await self.drain(key)
            self.assertEqual(self.terminal[-1], (ref, observed))
            self.assertEqual((await self.poll(key))["status"], wire_state)
            self.assertEqual(self.observed[-1], (ref, observed))

        for execute, expected in (
            (AsyncMock(side_effect=RuntimeError("fixture-secret")), "error"),
            (AsyncMock(return_value={"status": "fixture-secret"}), "unknown"),
            (AsyncMock(return_value={"status": "running"}), "unknown"),
            (AsyncMock(return_value=None), "unknown"),
        ):
            with patch.object(self.jobs, "_execute", execute):
                key = (await self.start())["job_id"]
                ref = self.observed[-1][0]
                await self.drain(key)
            self.assertEqual(self.terminal[-1], (ref, expected))
        self.assertNotIn("fixture", str(self.terminal))

    async def test_two_clients_are_isolated_and_poll_cannot_replace_original_hook(self):
        ambient = ContextVar("private-collector", default=None)
        records = []
        refs = {}
        ids = {}

        def record(client, op):
            return lambda ref, state: records.append((client, op, ref, state, ambient.get()))

        for i in ("A", "B"):
            token = ambient.set(["private", i])
            try:
                reply = await self.jobs.dispatch(i, "tests", None, None, success,
                                                 on_terminal=record(i, "terminal"),
                                                 on_observation=record(i, "start"))
                refs[i], ids[i] = records[-1][2], reply["job_id"]
            finally:
                ambient.reset(token)
        self.assertIsNot(refs["A"], refs["B"])
        await self.jobs.dispatch("A", None, None, ids["A"], None,
                                 on_terminal=record("B", "wrong"),
                                 on_observation=record("B", "poll"))
        await self.jobs.close()
        self.assertCountEqual(records, [
            ("A", "start", refs["A"], "running", None),
            ("B", "start", refs["B"], "running", None),
            ("B", "poll", refs["A"], "running", None),
            ("A", "terminal", refs["A"], "completed", None),
            ("B", "terminal", refs["B"], "completed", None),
        ])
        self.assertFalse(self.jobs._refs)

    async def test_hook_failure_cannot_change_job_or_repeat_delivery(self):
        terminal = Mock(side_effect=asyncio.CancelledError)
        observer = Mock(side_effect=ValueError("private"))
        run = AsyncMock(side_effect=success)
        hooks = dict(on_observation=observer, on_terminal=terminal)
        reply = await self.jobs.dispatch("A", "tests", None, None, run, **hooks)
        key = reply["job_id"]
        await self.drain(key)
        for _ in range(2):
            reply = await self.jobs.dispatch("A", None, None, key, None, **hooks)
            self.assertEqual(reply["status"], "completed")
        self.assertEqual(observer.call_count, 3)
        terminal.assert_called_once()
        run.assert_awaited_once()

    async def test_disabled_hooks_no_alias_and_no_retroactive_tracking(self):
        with patch.object(project_jobs, "JobRef", side_effect=AssertionError("not enabled")):
            key = (await self.jobs.dispatch("A", "tests", None, None, success))["job_id"]
            await self.drain(key)
            self.assertEqual((await self.poll(key))["status"], "completed")
        self.assertFalse(self.observed or self.terminal or self.jobs._refs)

    async def test_alias_lifetime_tracks_queue_eviction_and_expiry(self):
        first = None
        for _ in range(33):
            key = (await self.start())["job_id"]
            first = first or key
            await self.drain(key)
        self.assertEqual(len(self.jobs._refs), 32)
        self.assertNotIn(first, self.jobs._refs)
        self.assertEqual(self.jobs._refs.keys(), self.jobs.tasks.keys())
        later = project_jobs.time.monotonic() + 901
        with patch.object(project_jobs, "time", SimpleNamespace(monotonic=lambda: later)):
            with self.assertRaises(WorkspaceError):
                await self.poll(key)
        self.assertFalse(self.jobs.tasks or self.jobs._refs)
        self.assertEqual(len(self.terminal), 33)
