"""L02 unit fixtures: synthetic typed facts and isolated task/thread contexts only."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
import json
import math
import unittest

from request_trace import (
    ClientInstance, JobRef, RequestTrace, bind, current, event_fields, event_origin, summarize_events,
)


MARK = "SYNTHETIC_PRIVATE_TEXT"


class TraceTests(unittest.TestCase):
    def test_ids_are_fresh_local_pseudonyms_not_external_ids(self):
        client, job = ClientInstance(), JobRef()
        first = RequestTrace("start_job", client, job)
        second = RequestTrace("job_status", client, job)
        ids = {first.request_id, second.request_id, first.trace_id, second.trace_id,
               client.value, job.value, ClientInstance().value, JobRef().value}
        self.assertEqual(len(ids), 8)
        for value in ids:
            self.assertRegex(value, "^[0-9a-f]{32}$")
        self.assertEqual(event_fields(first)["client_instance_id"], client.value)
        self.assertEqual(event_fields(second)["job_ref"], job.value)
        with self.assertRaises(TypeError):
            RequestTrace("run_code", request_id="x" * 32)
        with self.assertRaises(TypeError):
            ClientInstance("a" * 32)
        with self.assertRaises(FrozenInstanceError):
            first.origin = "job"

    def test_no_ambient_root_inheritance_and_reset_on_exception(self):
        outer = RequestTrace("run_code", ClientInstance(), JobRef())
        self.assertIsNone(current())
        with bind(outer):
            inner = outer.child("run_tests", origin="job")
            with self.assertRaisesRegex(RuntimeError, "fixture"):
                with bind(inner):
                    self.assertIs(current(), inner)
                    self.assertIs(inner.client, outer.client)
                    self.assertIs(inner.job, outer.job)
                    self.assertEqual(inner.trace_id, outer.trace_id)
                    self.assertEqual(inner.parent_request_id, outer.request_id)
                    self.assertNotEqual(inner.request_id, outer.request_id)
                    nested = inner.child("compile")
                    self.assertEqual(nested.origin, "internal")
                    self.assertEqual(nested.parent_request_id, inner.request_id)
                    self.assertEqual(nested.trace_id, outer.trace_id)
                    raise RuntimeError("fixture")
            self.assertIs(current(), outer)
            unrelated = RequestTrace("workspace_info")
            self.assertIsNone(unrelated.client)
            self.assertIsNone(unrelated.parent_request_id)
            self.assertNotEqual(unrelated.trace_id, outer.trace_id)
            with bind(None):
                self.assertIsNone(current())
            self.assertIs(current(), outer)
        self.assertIsNone(current())

    def test_explicit_and_inferred_retries_require_a_known_matching_client(self):
        a, b = ClientInstance(), ClientInstance()
        previous = RequestTrace("run_code", a)
        for kind in ("explicit", "inferred"):
            retry = RequestTrace("run_code", a, retry_of=previous, retry_kind=kind)
            self.assertEqual(event_fields(retry)["retry_link"],
                             {"kind": kind, "request_id": previous.request_id})
            for bad in (RequestTrace("run_code", b), RequestTrace("query_project", a),
                        previous.child("run_code"), None, previous.request_id, MARK):
                attempt = RequestTrace("run_code", a, retry_of=bad, retry_kind=kind)
                self.assertEqual(event_fields(attempt)["retry_link"],
                                 {"kind": "unknown", "request_id": None})
        anon = RequestTrace("run_code", retry_of=RequestTrace("run_code"), retry_kind="explicit")
        self.assertEqual(anon.retry_kind, "unknown")
        poll = RequestTrace("job_status", a, retry_of=RequestTrace("job_status", a), retry_kind="explicit")
        self.assertEqual(poll.retry_kind, "none")
        self.assertEqual(previous.retry_kind, "none")

    def test_no_free_text_ids_or_hidden_fields_allowed(self):
        trace = RequestTrace(MARK, client="a" * 32, job=MARK, origin=MARK,
                             retry_of=MARK, retry_kind=MARK)
        result = event_fields(trace, job_state=MARK, domain_outcome=MARK, failure_stage=[MARK],
                              error_code=MARK, evidence={"frames": [MARK]},
                              phase_ms={MARK: 45, "queue": MARK}, wire_bytes={"args": MARK})
        self.assertNotIn(MARK, repr(trace))
        self.assertNotIn(MARK, json.dumps(result))
        self.assertIsNone(result["client_instance_id"])
        self.assertIsNone(result["job_ref"])
        self.assertIsNone(result["wire_bytes"])
        self.assertEqual(result["origin"], "unknown")
        self.assertEqual(result["operation"], "unknown")
        with self.assertRaises(TypeError):
            event_fields(trace, headers={MARK: MARK})
        self.assertEqual(event_fields(None)["origin"], "unknown")
        self.assertIsNone(event_fields(None)["request_id"])

    def test_only_observed_metric_keys_and_nonnegative_finite_values(self):
        root = RequestTrace("run_tests")
        wire = {"http_request_body": 0, "stdio_response_frame": 720,
                "http_response_body": 9.7, "stdio_request_frame": False,
                "read_bytes": 700, "output_chars": 900, MARK: 0}
        phase = {"parse": math.nan, "send": math.inf, "receive": -3, "decode": False,
                 "queue": 0, "execution": 0.125, "validation": 1 << 90}
        event = event_fields(root, failure_stage="tests", error_code="tests_timeout",
                             phase_ms=phase, wire_bytes=wire)
        wire["http_request_body"] = 118
        self.assertEqual(event["wire_bytes"], {"http_request_body": 0, "stdio_response_frame": 720})
        self.assertEqual(event["phase_ms"], {"queue": 0, "execution": 0.125})
        self.assertEqual(event["error_code"], "tests_timeout")
        self.assertNotIn(MARK, json.dumps(event, allow_nan=False))
        self.assertIsNone(event_fields(root)["wire_bytes"])
        self.assertIsNone(event_fields(root)["phase_ms"])

    def test_explicit_thread_handoff_and_reused_worker_does_not_leak(self):
        root = RequestTrace("run_code", ClientInstance())
        child = root.child("run_tests", origin="job", job=JobRef())

        def worker(t):
            with bind(t):
                return event_fields(current())

        with ThreadPoolExecutor(max_workers=1) as pool:
            self.assertIsNone(pool.submit(current).result())
            with bind(root):
                row = pool.submit(worker, child).result()
                self.assertIs(current(), root)
                self.assertEqual(row["parent_request_id"], root.request_id)
                self.assertEqual(row["trace_id"], root.trace_id)
            self.assertIsNone(pool.submit(current).result())


class ConcurrentTraceTests(unittest.IsolatedAsyncioTestCase):
    async def test_child_tasks_clients_and_cancel_are_isolated(self):
        arrived = asyncio.Event()
        resume = asyncio.Event()
        a, b = RequestTrace("run_code", ClientInstance()), RequestTrace("run_code", ClientInstance())
        observed = []

        async def run(t, waiter):
            with bind(t):
                with bind(t.child("run_tests", origin="job", job=JobRef())):
                    if waiter:
                        arrived.set()
                        await resume.wait()
                    else:
                        await arrived.wait()
                    observed.append(await asyncio.to_thread(lambda: event_fields(current())))
                self.assertIs(current(), t)
            self.assertIsNone(current())

        first = asyncio.create_task(run(a, True))
        await run(b, False)
        resume.set()
        await first
        self.assertEqual([r["trace_id"] for r in observed], [b.trace_id, a.trace_id])
        self.assertNotEqual(*[r["client_instance_id"] for r in observed])
        self.assertIsNone(current())

        exited = []
        entered = asyncio.Event()

        async def cancelled():
            try:
                with bind(a):
                    entered.set()
                    await asyncio.Event().wait()
            finally:
                exited.append(current())

        task = asyncio.create_task(cancelled())
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(exited, [None])


class WindowTests(unittest.TestCase):
    def jobs(self):
        client, ref = ClientInstance(), JobRef()
        start = RequestTrace("start_job", client, ref)
        poll = lambda: RequestTrace("job_status", client, ref)
        return [event_fields(start, job_state="running"),
                *[event_fields(poll(), job_state="running") for _ in range(4)],
                event_fields(start.child("run_code")),
                event_fields(start.child("run_tests", origin="job"), job_state="completed"),
                event_fields(poll(), job_state="completed")]

    def test_job_terminal_once_and_filtered_terminal_unknown_not_zero(self):
        rows = self.jobs()
        all_rows = summarize_events(rows)
        self.assertEqual(all_rows["origins"], {"external": 6, "job": 1, "internal": 1})
        self.assertEqual(all_rows["jobs"]["polls"], 5)
        self.assertEqual(all_rows["jobs"]["terminal"], 1)
        self.assertEqual(all_rows["jobs"]["outcomes"], {"completed": 1})
        self.assertEqual(all_rows["retries"], {"none": 8})
        self.assertEqual(summarize_events(rows + [rows[-2]])["jobs"]["terminal"], 1)
        for window in (summarize_events(rows, origin="external"), summarize_events(rows, last_n=1)):
            self.assertIsNone(window["jobs"]["terminal"])
            self.assertEqual(window["jobs"]["reason"], "terminal_not_observed")
            self.assertIsNone(window["jobs"]["outcomes"])
        self.assertEqual(summarize_events(rows, origin="job", last_n=1)["jobs"]["terminal"], 1)
        self.assertEqual(summarize_events(rows, origin="external", last_n=3)["jobs"]["polls"], 3)

    def test_nested_polls_never_create_or_conflict_with_terminal(self):
        start = RequestTrace("start_job", ClientInstance(), JobRef())
        nested = start.child("job_status", origin="job")
        observed = event_fields(nested, job_state="completed")
        for origin in ("all", "job"):
            summary = summarize_events([observed], origin=origin)
            self.assertEqual(summary["jobs"]["polls"], 1)
            self.assertIsNone(summary["jobs"]["terminal"])
            self.assertEqual(summary["jobs"]["reason"], "terminal_not_observed")
        terminal = event_fields(start.child("run_tests", origin="job"), job_state="failed")
        internal = event_fields(start.child("job_status"), job_state="completed")
        jobs = summarize_events([observed, terminal, internal])["jobs"]
        self.assertEqual(jobs["polls"], 2)
        self.assertEqual(jobs["terminal"], 1)
        self.assertEqual(jobs["outcomes"], {"failed": 1})
        self.assertIsNone(jobs["reason"])

    def test_retry_self_reference_is_unknown_but_predecessor_can_rotate_out(self):
        client = ClientInstance()
        prior = RequestTrace("run_code", client)
        for kind in ("explicit", "inferred"):
            retry = RequestTrace("run_code", client, retry_kind=kind, retry_of=prior)
            row = event_fields(retry)
            self.assertEqual(summarize_events([row])["retries"], {kind: 1})
            self.assertEqual(summarize_events([event_fields(prior), row], last_n=1)["retries"],
                             {kind: 1})
            row["retry_link"]["request_id"] = row["request_id"]
            self.assertEqual(summarize_events([row])["retries"], {"unknown": 1})

    def test_rotation_legacy_hidden_data_and_no_authorship_inference(self):
        legacy = {"origin": "external", "tool": "run_code", "retry_of": 7, "args": MARK,
                  "payload": {"output_chars": 777}, "session_id": MARK, "domain_outcome": "ok"}
        self.assertEqual(event_origin(legacy), "unknown")
        unknown = summarize_events([legacy])
        self.assertIsNone(unknown["coverage"]["origin_known"])
        self.assertIsNone(unknown["coverage"]["wire_bytes_measured"])
        self.assertIsNone(unknown["coverage"]["domain_known"])
        self.assertEqual(unknown["retries"], {"unknown": 1})
        self.assertEqual(unknown["domain_outcomes"], {"unknown": 1})
        self.assertNotIn(MARK, json.dumps(unknown))
        self.assertEqual(summarize_events([legacy], origin="external")["coverage"]["events"], 0)
        self.assertEqual(summarize_events(self.jobs() + [legacy], origin="job", last_n=1)
                         ["coverage"]["events"], 1)

    def test_mixed_outcome_evidence_and_stage_do_not_reclassify_hard_failures(self):
        a = RequestTrace("run_code")
        rows = [event_fields(a, domain_outcome="failed", evidence="missing", failure_stage="unity"),
                event_fields(a.child("run_tests"), domain_outcome="partial", evidence="complete",
                             phase_ms={"tests": 4}, wire_bytes={"http_response_body": 0}),
                {"status": "error", "error": MARK}]
        result = summarize_events(rows)
        self.assertEqual(result["domain_outcomes"], {"failed": 1, "partial": 1, "unknown": 1})
        self.assertEqual(result["evidence"], {"missing": 1, "complete": 1, "unknown": 1})
        self.assertEqual(result["failure_stages"], {"unity": 1})
        self.assertAlmostEqual(result["coverage"]["domain_known"], 2 / 3)
        self.assertAlmostEqual(result["coverage"]["wire_bytes_measured"], 1 / 3)
        self.assertNotIn("hard", result)
        self.assertNotIn(MARK, json.dumps(result))

    def test_conflicts_malformed_and_bounded_window(self):
        rows = self.jobs()
        conflicting = {**rows[-2], "job_state": "failed"}
        summary = summarize_events(rows + [conflicting])
        self.assertEqual(summary["jobs"]["reason"], "conflicting_terminal")
        self.assertIsNone(summary["jobs"]["terminal"])
        malformed = {**rows[0], "job_ref": MARK, "retry_link": {"kind": "explicit", "request_id": MARK},
                     "failure_stage": MARK, "evidence": MARK, "domain_outcome": MARK}
        summary = summarize_events([malformed])
        self.assertEqual(summary["jobs"]["reason"], "missing_job_ref")
        self.assertEqual(summary["retries"], {"unknown": 1})
        self.assertNotIn(MARK, json.dumps(summary))
        for opts in ({"last_n": True}, {"last_n": 0}, {"last_n": 5001}, {"origin": MARK}):
            with self.assertRaises(ValueError):
                summarize_events(rows, **opts)


if __name__ == "__main__":
    unittest.main()
