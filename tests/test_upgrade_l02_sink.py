"""L02 recorder tests: synthetic per-channel files, no active servers or clients."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import activity_log
from activity_log import ActivityLogger, clear_log, summarize_telemetry
import request_trace
from request_trace import ClientInstance, JobRef, RequestTrace, bind, current


MARK = "PRIVATE_SYNTHETIC_EVENT_MARKER"


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class TraceRecordTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        build = patch.object(activity_log, "mcp_build_id", return_value="fixture")
        build.start()
        self.addCleanup(build.stop)
        self.a = ActivityLogger(Path(directory.name) / "activity-one.jsonl")
        self.b = ActivityLogger(Path(directory.name) / "activity-two.jsonl")

    def test_old_record_and_ambient_context_do_not_emit_new_fields(self):
        fake_fields = {"event_version": 2, "operation": MARK, "request_id": MARK, "origin": "job"}
        with bind(RequestTrace("run_code", ClientInstance())):
            first = self.a.record(tool="run_code", args={"code": "1+1"}, result={"result": 2},
                                  telemetry=fake_fields, trace_facts=fake_fields)
            self.a.record(tool="workspace_info", trace=fake_fields)
        self.assertEqual(first["args"], {"code": "1+1"})
        self.assertIn("result_preview", first)
        for path in (self.a.path, self.a.telemetry_path):
            for item in rows(path):
                self.assertNotIn("event_version", item)
                self.assertNotIn("request_id", item)
                self.assertNotIn(MARK, json.dumps(item))
        self.assertIsNone(current())

    def test_typed_fields_match_one_detail_and_one_archive_row(self):
        t = RequestTrace("run_code", ClientInstance())
        facts = {"domain_outcome": "partial", "evidence": "missing", "failure_stage": "verification",
                 "phase_ms": {"execution": 0.5}, "wire_bytes": {"http_request_body": 24}}
        recorded = self.a.record(tool="run_code", trace=t, trace_facts=facts, args={"code": "2+2"})
        facts["phase_ms"]["execution"] = 99
        self.assertEqual(recorded["phase_ms"], {"execution": 0.5})
        detail, = rows(self.a.path)
        archive, = rows(self.a.telemetry_path)
        for field in ("id", "request_id", "trace_id", "parent_request_id", "event_version", "origin",
                      "client_instance_id", "retry_link", "operation", "job_ref", *facts):
            self.assertEqual(detail[field], archive[field])
        self.assertEqual(detail["request_id"], t.request_id)
        self.assertEqual(detail["client_instance_id"], t.client.value)
        self.assertEqual(detail["args"], {"code": "2+2"})
        self.assertNotIn("args", archive)
        report = summarize_telemetry(self.a.path, metrics_version=2)
        self.assertEqual(report["domain_outcomes"], {"partial": 1})
        self.assertEqual(report["evidence"], {"missing": 1})
        self.assertEqual(report["phase_ms"]["execution"], {"observed": 1, "total": 0.5})
        self.assertNotIn("2+2", json.dumps(report))

    def test_untrusted_strings_cannot_create_or_replace_event_identities(self):
        fake_id = "a" * 32
        facts = {"event_version": 99, "client_instance_id": fake_id, "request_id": fake_id,
                 "trace_id": fake_id, "origin": "job", "job_ref": fake_id, "parent_request_id": fake_id,
                 "retry_link": {"kind": "explicit", "request_id": fake_id},
                 "operation": MARK, "headers": {"Authorization": MARK}, "args": {"code": MARK},
                 "error": MARK, "error_code": MARK, "failure_stage": MARK,
                 "evidence": {"frames": [MARK]}, "job_state": MARK, "domain_outcome": MARK,
                 "wire_bytes": {MARK: 1, "stdio_response_frame": False, "output_chars": 12345},
                 "phase_ms": {MARK: 1, "execution": float("nan")}}
        t = RequestTrace("workspace_info")
        self.a.record(tool="workspace_info", trace=t, trace_facts=facts)
        for path in (self.a.path, self.a.telemetry_path):
            event, = rows(path)
            raw = json.dumps(event, allow_nan=False)
            self.assertNotIn(MARK, raw)
            self.assertNotIn(fake_id, raw)
            self.assertIsNone(event["job_ref"])
            self.assertIsNone(event["client_instance_id"])
            self.assertIsNone(event["wire_bytes"])
            self.assertIsNone(event["phase_ms"])
            self.assertEqual(event["request_id"], t.request_id)
            self.assertEqual(event["origin"], "external")
            self.assertEqual(event["operation"], "workspace_info")
            self.assertEqual(event["event_version"], 2)
            self.assertEqual(event["retry_link"], {"kind": "none", "request_id": None})

    def test_stage_code_not_hard_but_trusted_test_timeout_is_classified(self):
        poll = RequestTrace("job_status", job=JobRef())
        self.a.record(tool="run_code", trace=poll,
                      trace_facts={"job_state": "running", "error_code": "job_wait_expired"})
        self.a.record(tool="run_code", status="error", error="synthetic failure",
                      error_type="WorkspaceError", trace=RequestTrace("run_tests"),
                      trace_facts={"failure_stage": "tests", "error_code": "tests_timeout"})
        self.a.record(tool="run_code", status="error", error="ZeroDivisionError: division by zero",
                      error_type="ZeroDivisionError", trace=RequestTrace("run_code"),
                      trace_facts={"error_code": "workspace_error"})
        for path in (self.a.path, self.a.telemetry_path):
            self.assertEqual([r["error_code"] for r in rows(path)],
                             ["job_wait_expired", "tests_timeout", "zero_division"])
        self.assertEqual(summarize_telemetry(self.a.path)["error_count"], 2)
        stats = summarize_telemetry(self.a.path, metrics_version=2)
        self.assertEqual(stats["error_count"], 2)
        self.assertEqual(stats["failure_stages"], {"tests": 1})
        self.assertEqual(stats["jobs"]["polls"], 1)
        self.assertIsNone(stats["jobs"]["terminal"])

    def test_legacy_retry_heuristic_is_not_a_typed_cross_client_edge(self):
        client = ClientInstance()
        first = RequestTrace("run_code", client)
        self.a.record(tool="run_code", status="error", error="synthetic", trace=first)
        foreign = RequestTrace("run_code", ClientInstance(), retry_of=first, retry_kind="explicit")
        self.a.record(tool="run_code", trace=foreign)
        for kind in ("explicit", "inferred"):
            self.a.record(tool="run_code", trace=RequestTrace(
                "run_code", client, retry_of=first, retry_kind=kind))
        for path in (self.a.path, self.a.telemetry_path):
            original, unrelated, retry, inferred = rows(path)
            self.assertNotIn("retry_of", unrelated)
            self.assertNotIn("retry_of", inferred)
            self.assertEqual(retry["retry_of"], original["id"])
            self.assertEqual(unrelated["retry_link"], {"kind": "unknown", "request_id": None})
            self.assertEqual(retry["retry_link"], {"kind": "explicit", "request_id": first.request_id})
            self.assertEqual(inferred["retry_link"], {"kind": "inferred", "request_id": first.request_id})

    def test_unrelated_calls_after_an_error_and_historical_false_links(self):
        client = ClientInstance()
        first = RequestTrace("run_code", client)
        failed = self.a.record(tool="run_code", trace=first, status="error", error="version_mismatch")
        for tool, owner in (("workspace_info", ClientInstance()), ("workspace_info", client),
                            ("run_code", client), ("run_code", ClientInstance())):
            item = self.a.record(tool=tool, trace=RequestTrace(tool, owner))
            self.assertNotIn("retry_of", item)

        # Model the old recorder, which marked the next workspace_info as a retry.
        for path in (self.a.path, self.a.telemetry_path):
            history = rows(path)
            history[1]["retry_of"] = failed["id"]
            history[2]["retry_of"] = failed["id"]
            history[3]["retry_of"] = failed["id"]
            path.write_text("".join(json.dumps(row) + "\n" for row in history), encoding="utf-8")
            before = path.read_bytes()
            view = activity_log.read_entries(path, after_id=failed["id"])["entries"]
            self.assertEqual(len(view), 4)
            self.assertFalse(any("retry_of" in row for row in view))
            self.assertEqual(path.read_bytes(), before)
        for version in (None, 2):
            stats = summarize_telemetry(self.a.path, metrics_version=version)
            self.assertEqual(stats["wasted_turns"]["retry_calls"], 0)
            self.assertEqual(stats["error_count"], 1)

    def test_concurrent_failures_keep_their_own_retry_ids(self):
        def attempt(client):
            trace = RequestTrace("run_code", client)
            row = self.a.record(tool="run_code", trace=trace, status="error", error="synthetic")
            self.assertNotIn("retry_of", row)
            return trace, row["id"]

        def repeat(pair):
            trace, number = pair
            retry = RequestTrace("run_code", trace.client, retry_kind="explicit", retry_of=trace)
            self.assertEqual(self.a.record(tool="run_code", trace=retry)["retry_of"], number)

        with ThreadPoolExecutor(max_workers=6) as pool:
            failures = list(pool.map(attempt, [ClientInstance() for _ in range(6)]))
            list(pool.map(repeat, reversed(failures)))
        for version in (None, 2):
            stats = summarize_telemetry(self.a.path, metrics_version=version)
            self.assertEqual(stats["wasted_turns"]["retry_calls"], 6)

    def test_parallel_channels_reset_and_clear_have_no_cross_access(self):
        def work(logger, root):
            self.assertIsNone(current())
            with bind(root):
                logger.record(tool="run_code", trace=current(), trace_facts={"job_state": "running"})
                with bind(root.child("run_tests", origin="job")):
                    logger.record(tool="run_code", trace=current(), trace_facts={"job_state": "completed"})
                self.assertIs(current(), root)
            self.assertIsNone(current())

        t1 = RequestTrace("start_job", ClientInstance(), JobRef())
        t2 = RequestTrace("start_job", ClientInstance(), JobRef())
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(work, (self.a, self.b), (t1, t2)))
        for logger, t in ((self.a, t1), (self.b, t2)):
            for path in (logger.path, logger.telemetry_path):
                outer, inner = rows(path)
                self.assertEqual(outer["request_id"], t.request_id)
                self.assertEqual(inner["client_instance_id"], t.client.value)
                self.assertEqual(inner["parent_request_id"], t.request_id)
                self.assertEqual(inner["trace_id"], t.trace_id)
                self.assertEqual(inner["job_ref"], t.job.value)
            self.assertEqual(summarize_telemetry(logger.path, metrics_version=2)["jobs"]["terminal"], 1)
        clear_log(self.a.path)
        self.assertEqual(rows(self.a.path), [])
        self.assertEqual(len(rows(self.a.telemetry_path)), 2)
        clear_log(self.a.path, clear_telemetry=True)
        self.assertEqual(rows(self.a.telemetry_path), [])
        self.assertEqual(len(rows(self.b.telemetry_path)), 2)
        self.assertEqual(len(rows(self.b.path)), 2)

    def test_observer_and_file_failures_do_not_change_the_call_result(self):
        t = RequestTrace("workspace_info")
        with patch.object(request_trace, "event_fields", side_effect=RuntimeError(MARK)):
            event = self.a.record(tool="workspace_info", trace=t)
        self.assertEqual(event["status"], "ok")
        self.assertNotIn("event_version", event)
        self.assertNotIn(MARK, self.a.telemetry_path.read_text(encoding="utf-8"))
        with patch.object(self.b, "_append_file_locked", side_effect=OSError(MARK)):
            event = self.b.record(tool="workspace_info", trace=t)
        self.assertEqual(event["status"], "ok")
        self.assertEqual(event["request_id"], t.request_id)


if __name__ == "__main__":
    unittest.main()
