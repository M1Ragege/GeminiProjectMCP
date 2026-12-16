"""Server-local, bounded background test and Unity refresh jobs for Code Mode."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context, ContextVar, copy_context
from functools import partial
import math
import secrets
from threading import BoundedSemaphore
import time

from request_trace import JobRef
from workspace import WorkspaceError


def _observed_state(task):
    """Normalize only the scheduler's own envelope. Never pass the result to a hook."""
    if not task.done():
        return "running"
    if task.cancelled():
        return "cancelled"
    if task.exception() is not None:
        return "error"
    reply = task.result()
    state = reply.get("status") if type(reply) is dict else None
    if type(state) is not str or state not in ("completed", "failed", "cancelled", "error"):
        return "unknown"
    if state == "completed":
        # Legacy wire can report completion without a positive test/compile verdict.
        result = reply.get("result")
        if type(result) is not dict or not (result.get("ok") is True or result.get("success") is True):
            return "unknown"
    return state


def _observe(hook, ref, task):
    try:
        hook(ref, _observed_state(task))
    except (Exception, asyncio.CancelledError):
        # Diagnostics must never change job dispatch, cancellation, or reply.
        pass


JOB_WAIT_RESERVE_SECONDS = 0.1
_POLL_LIMIT = 2
_POLL_SLOTS = BoundedSemaphore(_POLL_LIMIT)
_POLL_WORKER = ContextVar("project_files_poll_worker", default=None)


class JobBinding:
    """Internal scheduler hint only. Scope and job validation still run on the loop."""

    def __init__(self, jobs, callback):
        self.jobs = jobs
        self.callback = callback

    def __call__(self, root, kind, filters, job_id, *, wait_ms=0, deadline=None):
        return self.callback(root, kind, filters, job_id, wait_ms=wait_ms, deadline=deadline,
                             can_wait=_POLL_WORKER.get() is self)

    def try_submit(self, work):
        # No queue: an unreserved worker can only ask for a scoped snapshot.
        self.jobs._require_open()  # Closed is not saturation: never fall back to a shared worker.
        if not _POLL_SLOTS.acquire(blocking=False):
            return None
        try:
            context = copy_context()
            context.run(_POLL_WORKER.set, self)
            raw = self.jobs._poll_pool.submit(context.run, work)
        except BaseException:
            _POLL_SLOTS.release()
            raise
        # Cancelling an asyncio wrapper cannot reclaim a still-running thread.
        raw.add_done_callback(lambda _: _POLL_SLOTS.release())
        return raw


def validate_wait_ms(wait_ms):
    if type(wait_ms) is not int or not 0 <= wait_ms <= 3000:
        raise ValueError("wait_ms must be an integer between 0 and 3000.")


class JobDispatchTimeout(WorkspaceError):
    """Admission expired without creating a task."""


class ProjectJobs:
    def __init__(self):
        self.tasks = {}
        self._refs = {}
        self._closing = False
        self._poll_pool = ThreadPoolExecutor(max_workers=_POLL_LIMIT, thread_name_prefix="pf-poll")

    def _require_open(self):
        if self._closing:
            raise WorkspaceError("Project job scheduler is shutting down.")

    def _forget(self, key):
        del self.tasks[key]
        self._refs.pop(key, None)

    @staticmethod
    def command(kind, filters, root):
        if kind == "compile":
            if filters:
                raise WorkspaceError("compile does not take test filters.")
            # run_job binds project=str(root). The refresh guard checks that
            # exact Workspace against the live editor using canonical paths.
            return ("result = unity.refresh_and_check(scope='all', mode='force', compile='request', "
                    "clear_first=False, timeout=100)")
        if kind != "tests":
            raise WorkspaceError("Supported jobs: tests and compile.")
        if filters is None:
            filters = []
        if isinstance(filters, str):
            filters = [filters]
        if not isinstance(filters, (list, tuple)) or len(filters) > 20 or any(
                type(s) is not str or len(s) > 120 or s.strip().startswith("-") for s in filters):
            raise WorkspaceError("Expected up to 20 test filters.")
        return f"run_tests(filters={list(filters)!r}, timeout=110)"

    async def dispatch(self, root, kind, filters, job_id, run, *, on_terminal=None, on_observation=None,
                       wait_ms=0, deadline=None):
        """Optional sync hooks receive (JobRef, normalized_state), never credentials or content."""
        validate_wait_ms(wait_ms)
        if wait_ms and job_id is None:
            raise ValueError("wait_ms only applies to an existing job.")
        if deadline is not None and (type(deadline) not in (float, int) or not math.isfinite(deadline)):
            raise ValueError("Expected a finite local job deadline.")
        if job_id is None:
            # Start and close share the scheduler loop. No await from this gate
            # through registration: close either drains this task or rejects it.
            self._require_open()
        now = time.monotonic()
        for key, job in list(self.tasks.items()):
            if job[0].done() and now - job[2] > 900:
                self._forget(key)
        if job_id is not None:
            if not isinstance(job_id, str) or job_id not in self.tasks or self.tasks[job_id][1] != root:
                raise WorkspaceError("Unknown or expired job in this project.")
        else:
            code = self.command(kind, filters, root)
            if any(not task.done() and r == root and k == kind for task, r, _, k in self.tasks.values()):
                raise WorkspaceError("A job of that kind is already running for this project.")
            if len(self.tasks) >= 32:
                finished = next((k for k,v in self.tasks.items() if v[0].done()), None)
                if not finished:
                    raise WorkspaceError("Job queue full.")
                self._forget(finished)
            if sum(not v[0].done() for v in self.tasks.values()) >= 3:
                raise WorkspaceError("Already running three jobs.")
            job_id = secrets.token_hex(12)
            ref = JobRef() if on_terminal is not None or on_observation is not None else None
            if deadline is not None and time.monotonic() >= deadline:
                raise JobDispatchTimeout("Request expired before job dispatch.")
            task = asyncio.create_task(self._execute(run, code))
            self.tasks[job_id] = (task, root, now, kind)
            if ref is not None:
                self._refs[job_id] = ref
                if on_terminal is not None:
                    # Exactly once, even on cancellation before the coroutine starts.
                    # Never inherit mutable request collectors, auth or a poller's deadline.
                    task.add_done_callback(partial(_observe, on_terminal, ref), context=Context())

        task, _, started, kind = self.tasks[job_id]
        ref = self._refs.get(job_id)
        if wait_ms and not task.done():
            before = time.monotonic()
            wait = wait_ms / 1000
            if deadline is not None:
                wait = min(wait, deadline - before - JOB_WAIT_RESERVE_SECONDS)
            if wait > 0:
                # Never propagate a polling timeout or cancellation to the actual job.
                await asyncio.wait({task}, timeout=wait)
            now = time.monotonic()
        # Recheck the task, not the waiter's possibly stale set at the timeout boundary.
        if on_observation is not None and ref is not None:
            Context().run(_observe, on_observation, ref, task)
        state = {"job_id": job_id, "kind": kind}
        if not task.done():
            if wait_ms:
                state.update(waited_ms=round(1000 * (now - before)), retry_after_ms=2000)
            return {**state, "status": "running", "elapsed_ms": round(1000 * (now - started))}
        if task.cancelled():
            return {**state, "status": "cancelled"}
        return {**state, **task.result()}

    @staticmethod
    async def _execute(run, code):
        t0 = time.monotonic()
        try:
            response = await run(code)
            tool_error = False
            if not isinstance(response, dict):
                # FastMCP CallToolResult (visual and outcome v1). Ignore attachment bytes.
                tool_error = response.isError
                response = response.structuredContent or {}
            payload = response.get("result")
            if response.get("truncated") or not isinstance(payload, dict):
                raise WorkspaceError("Job response missing or truncated. Check the activity log.")
            # Only inspect the server's envelope and our own fixed test/compile job result.
            # Keep the pre-existing job wire, including the result payload, in both modes.
            outcome = response.get("outcome")
            failed = (
                tool_error
                or (outcome is not None and (not isinstance(outcome, dict) or outcome.get("status") != "ok"))
                or payload.get("success") is False
                or payload.get("ok") is False
                or bool(payload.get("failures"))
                or payload.get("compile_state") in ("failed", "unknown")
                or (payload.get("compile_requested") is True and payload.get("compile_verified") is not True)
            )
            result = {"status": "failed" if failed else "completed", "result": payload}
        except Exception as exc:
            result = {"status": "error", "error": str(exc)[:1000]}
        return {**result, "elapsed_ms": round(1000 * (time.monotonic() - t0))}

    async def close(self):
        self._closing = True
        self._poll_pool.shutdown(wait=False, cancel_futures=True)
        running = [v[0] for v in self.tasks.values() if not v[0].done()]
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        self.tasks.clear()
        self._refs.clear()
