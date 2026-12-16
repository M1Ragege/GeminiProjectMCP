"""L02 opt-in metric windows on isolated synthetic archives, never a live logger."""

import hashlib
import json
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import activity_log
import activity_paging
from request_trace import ClientInstance, JobRef, RequestTrace, event_fields


MARK = "DO_NOT_COPY_SYNTHETIC"


def save(path, rows):
    with path.open("wb") as handle:
        for item in rows:
            handle.write(json.dumps(item, ensure_ascii=False).encode("utf-8") + b"\n")


def row(n, trace, **facts):
    return {"id": n, "status": "ok", "tool": "run_code", "category": "code",
            "build_id": "fixture", "duration_ms": 2, **event_fields(trace, **facts)}


def legacy_rows():
    return [
        {"id": 1, "time": "10:00:01", "status": "ok", "duration_ms": 1.5, "tool": "run_code",
         "category": "code", "projects": ["Sample"], "session_id": "session-a",
         "build_id": "fixture", "payload": {"code_chars": 27, "output_chars": 36}},
        {"id": 2, "time": "10:00:02", "status": "error", "duration_ms": 3, "tool": "read_file",
         "category": "read", "error_code": "file_not_found", "error": "synthetic",
         "projects": ["Sample"], "session_id": "session-b"},
        {"id": 3, "time": "10:00:03", "status": "ok", "duration_ms": 6, "tool": "run_code",
         "category": "code", "retry_of": 2, "build_id": "fixture",
         "unity_errors": [{"kind": "is_error", "message": "fixture", "tool": "unity"}]},
    ]


class MetricWindows(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.log = Path(directory.name) / "activity-one.jsonl"
        self.archive = activity_log.telemetry_path_for(self.log)
        build = patch.object(activity_log, "mcp_build_id", return_value="fixture")
        build.start()
        self.addCleanup(build.stop)

    def stats(self, **options):
        return activity_log.summarize_telemetry(self.log, metrics_version=2, **options)

    def test_default_output_matches_three_pre_l02_snapshots_byte_for_byte(self):
        save(self.archive, legacy_rows())
        # Golden UTF-8 bytes from the pre-metrics implementation at fee9ddf.
        for opts, digest in (
            ({}, "783a1a89870e6c80b30af198356c7899395420baa0edbee1b67faa5e9e45176d"),
            ({"last_n": 1, "build": "current"}, "c4daacca5cc267f3d6a542e2b6cc12398401112b9c174ae15780234c788321a6"),
            ({"build": "previous"}, "53da36c7c5525ddcd5292b301eadbf5e5f6a68f9712702b7d267bdd44d0380ed"),
        ):
            result = activity_log.summarize_telemetry(self.log, **opts)
            self.assertNotIn("metrics_version", result)
            self.assertNotIn("jobs", result)
            wasted = result["wasted_turns"]
            self.assertEqual((wasted["retry_calls"], wasted["retry_pct"], wasted["retry_ms"]), (0, 0.0, 0.0))
            # The old snapshots counted row 3 as a retry of a different tool.
            # Reconstruct just those three historical values to verify every
            # other byte against the original, unchanged golden hashes.
            if opts.get("build") != "previous":
                wasted.update(retry_calls=1, retry_pct=100.0 if opts else 33.3, retry_ms=6.0)
            raw = json.dumps(result, ensure_ascii=False).encode("utf-8")
            self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)

    def test_filters_validated_before_reading(self):
        with patch.object(activity_paging, "_read_verified_rows", side_effect=AssertionError("I/O")), \
                patch.object(activity_log, "_parse_jsonl_lines", side_effect=AssertionError("I/O")):
            for options in ({"metrics_version": True}, {"metrics_version": 2.0},
                            {"origin": "external"}, {"metrics_version": 2, "origin": "other"},
                            {"metrics_version": 2, "last_n": True}, {"metrics_version": 2, "last_n": 5001},
                            {"metrics_version": 2, "since_hours": float("inf")}):
                with self.subTest(options=options), self.assertRaises(ValueError):
                    activity_log.summarize_telemetry(self.log, **options)

    def test_origin_is_applied_before_build_windows_and_last_n(self):
        client = ClientInstance()
        one = RequestTrace("run_code", client)
        rows = [
            row(1, one, evidence="complete"),
            {**row(2, RequestTrace("run_code", client), evidence="partial"), "build_id": "old"},
            row(3, one.child("run_tests"), evidence="missing"),
            row(4, one.child("run_tests", origin="job", job=JobRef()), evidence="partial"),
            {"id": 5, "origin": "external", "session_id": "not-an-identity"},
        ]
        save(self.archive, rows)
        current = self.stats(last_n=1, origin="external", build="current")
        self.assertEqual(current["id_range"], [1, 1])
        self.assertEqual(current["builds"]["all"]["total"], 2)
        self.assertEqual(current["evidence"], {"complete": 1})
        self.assertEqual(current["coverage"]["events"], 1)
        self.assertEqual(current["total_in_file"], 5)
        self.assertEqual(self.stats(last_n=1, origin="external")["id_range"], [2, 2])
        self.assertEqual(self.stats(origin="unknown")["id_range"], [5, 5])
        self.assertEqual(self.stats(origin="internal")["id_range"], [3, 3])

    def test_project_time_and_session_before_window_with_no_filter_echo(self):
        t = RequestTrace("run_code")
        save(self.archive, [
            {**row(1, t), "ts": 9900, "session_id": MARK, "projects": [MARK]},
            {**row(2, t), "ts": 9000, "session_id": MARK, "args": {"project": MARK}},
            {**row(3, t), "ts": 1, "session_id": MARK, "projects": [MARK]},
            {**row(4, t), "ts": 9999, "session_id": MARK, "projects": ["other"]},
            {**row(5, t), "ts": 9999, "session_id": "other", "projects": [MARK]},
        ])
        with patch.object(activity_log.time, "time", return_value=10000):
            page = self.stats(since_hours=1, project=MARK.lower(), session_id=MARK, last_n=1)
        self.assertEqual(page["id_range"], [2, 2])
        self.assertEqual(page["builds"]["all"]["total"], 2)
        self.assertNotIn(MARK, json.dumps(page))

    def test_jobs_polls_terminal_visibility_and_nonterminal_observations(self):
        client, ref = ClientInstance(), JobRef()
        start = RequestTrace("start_job", client, ref)
        rows = [row(1, start, job_state="running")]
        for i in range(2, 6):
            rows.append(row(i, RequestTrace("job_status", client, ref),
                            job_state="running", error_code="job_wait_expired"))
        rows.append(row(6, start.child("run_code")))
        rows.append(row(7, start.child("run_tests", origin="job"), job_state="completed"))
        rows.append(row(8, RequestTrace("job_status", client, ref), job_state="completed"))
        rows.append(row(9, start.child("job_status", origin="job"), job_state="failed"))
        save(self.archive, rows)
        report = self.stats()
        self.assertEqual(report["jobs"]["terminal"], 1)
        self.assertEqual(report["jobs"]["polls"], 6)
        self.assertEqual(report["jobs"]["outcomes"], {"completed": 1})
        self.assertEqual(report["error_count"], 0)
        self.assertEqual(report["retries"], {"none": 9})
        for selected in (self.stats(origin="external"), self.stats(last_n=2)):
            self.assertIsNone(selected["jobs"]["terminal"])
            self.assertEqual(selected["jobs"]["reason"], "terminal_not_observed")
            self.assertIsNone(selected["jobs"]["outcomes"])

    def test_measurement_coverage_only_inside_selected_window(self):
        t = RequestTrace("run_code")
        save(self.archive, [
            row(1, t, phase_ms={"tests": 99}, wire_bytes={"http_response_body": 500}),
            row(2, t, phase_ms={"send": 0}, wire_bytes={"stdio_request_frame": 0}),
            row(3, t, phase_ms={"send": 0.5}, wire_bytes={"http_request_body": 150}),
            {**row(4, t), "wire_bytes": {"stdio_request_frame": -1, "http_request_body": True},
             "payload": {"output_chars": 999}, "stats": {"read_bytes": 123}},
        ])
        report = self.stats(last_n=3)
        self.assertEqual(report["phase_ms"], {"send": {"observed": 2, "total": 0.5}})
        self.assertEqual(report["wire_bytes"], {
            "stdio_request_frame": {"observed": 1, "total": 0},
            "http_request_body": {"observed": 1, "total": 150},
        })
        self.assertAlmostEqual(report["coverage"]["wire_bytes_measured"], 2 / 3)
        missing = self.stats(last_n=1)
        self.assertIsNone(missing["phase_ms"])
        self.assertIsNone(missing["wire_bytes"])
        self.assertIsNone(missing["coverage"]["wire_bytes_measured"])

    def test_known_retries_survive_rotation_but_not_cross_client_or_self_links(self):
        client = ClientInstance()
        prior = RequestTrace("run_code", client)
        def retry(n, owner, kind):
            return row(n, RequestTrace("run_code", owner, retry_kind=kind, retry_of=prior))
        circular = retry(99, client, "explicit")
        circular["retry_link"]["request_id"] = circular["request_id"]
        save(self.archive, [retry(96, client, "explicit"), retry(97, client, "inferred"),
                            retry(98, ClientInstance(), "explicit"), circular])
        self.assertEqual(self.stats()["retries"], {"explicit": 1, "inferred": 1, "unknown": 2})

    def test_all_raw_labels_and_nested_content_are_excluded_from_v2(self):
        t = RequestTrace("run_code")
        save(self.archive, [
            {**row(1, t), **{k: MARK for k in (
                "time", "summary", "tool", "session_id", "category", "status",
                "operation", "job_ref", "request_id", "trace_id", "client_instance_id",
                "error", "error_type", "error_code", "failure_stage", "domain_outcome", "evidence")},
             "projects": [MARK], "error_detail": {"missing_name": MARK},
             "args": {"code": MARK}, "ops": {MARK: {"n": 1}}, "timings_ms": {MARK: 50},
             "truncations": {MARK: 1}, "wire_bytes": {MARK: 2}, "phase_ms": {MARK: 1}},
            {**row(2, t, domain_outcome="failed"), "unity_errors": [
                {"tool": MARK, "kind": MARK, "message": MARK}]},
            {**row(3, t, domain_outcome="failed", evidence="missing"), "tests": {"failures": [MARK]}},
        ])
        report = self.stats()
        self.assertNotIn(MARK, json.dumps(report, allow_nan=False))
        self.assertEqual(report["error_count"], 1)
        self.assertEqual(report["effective_error_count"], 2)
        self.assertEqual(report["domain_outcomes"], {"unknown": 1, "failed": 2})
        self.assertEqual(report["evidence"]["missing"], 1)

    def test_full_archive_cap_does_not_raise_l01_public_limit(self):
        def rows(n):
            return ({"id": i} for i in range(1, n + 1))
        save(self.archive, rows(5500))
        report = self.stats(last_n=5000)
        self.assertEqual(report["analyzed"], 5000)
        self.assertEqual(report["id_range"], [501, 5500])
        self.assertEqual(activity_paging.read_safe_activity_page(self.archive)["reason"], "source_too_large")
        with self.assertRaises(TypeError):
            activity_paging.read_safe_activity_page(self.archive, archive=True)
        save(self.archive, rows(5501))
        result = self.stats()
        self.assertFalse(result["available"])
        self.assertEqual(result["reason"], "source_too_large")
        self.assertTrue(result["reset_required"])

    def test_empty_missing_fallback_and_corruption_are_distinct(self):
        self.assertEqual(self.stats()["source"], "empty")
        save(self.log, legacy_rows())
        self.assertEqual(self.stats()["source"], "activity_fallback")
        for bad, reason in ((b'{"id":2}', "incomplete_line"), (b'invalid\n', "invalid_jsonl"),
                            (b'{"id":1}\n', "invalid_jsonl")):
            self.archive.write_bytes(b'{"id":1}\n' + bad)
            result = self.stats()
            self.assertFalse(result["available"])
            self.assertEqual(result["reason"], reason)
            self.assertTrue(result["reset_required"])
            self.assertEqual(result["analyzed"], 0)
            self.assertIsNone(result["jobs"]["terminal"])

    def test_archive_vanishing_after_lstat_must_not_open_fallback(self):
        save(self.log, legacy_rows())
        save(self.archive, legacy_rows())
        opened = []
        original = Path.open

        def disappear(path, *args, **kwargs):
            opened.append(path)
            if path == self.archive:
                raise FileNotFoundError(MARK)
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", disappear):
            result = self.stats()
        self.assertFalse(result["available"])
        self.assertEqual(result["reason"], "source_changed")
        self.assertTrue(result["reset_required"])
        self.assertTrue(result["incomplete"])
        self.assertEqual(result["analyzed"], 0)
        self.assertNotIn(MARK, json.dumps(result))
        self.assertEqual(opened, [self.archive])

    def test_empty_archive_must_be_stable_until_final_check_for_fallback(self):
        save(self.log, legacy_rows())
        self.archive.write_bytes(b"")
        self.assertEqual(self.stats()["source"], "activity_fallback")
        original = Path.lstat
        checks = 0

        def disappear(path):
            nonlocal checks
            if path == self.archive:
                checks += 1
                if checks > 1:
                    raise FileNotFoundError(MARK)
            return original(path)

        with patch.object(Path, "lstat", disappear):
            result = self.stats()
        self.assertEqual(checks, 2)
        self.assertFalse(result["available"])
        self.assertEqual(result["reason"], "source_changed")
        self.assertTrue(result["reset_required"])

    def test_parent_reparse_rejected_before_any_open_no_cross_source_fallback(self):
        save(self.archive, legacy_rows())
        save(self.log, legacy_rows())
        original = Path.lstat
        fake = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        with patch.object(Path, "lstat", lambda p: fake if p == self.archive.parent else original(p)), \
                patch.object(Path, "open", side_effect=AssertionError("unexpected open")):
            result = self.stats()
        self.assertFalse(result["available"])
        self.assertEqual(result["reason"], "source_changed")
        self.assertTrue(result["reset_required"])


if __name__ == "__main__":
    unittest.main()
