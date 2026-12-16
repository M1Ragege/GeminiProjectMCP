"""Private B03 observations, synthetic frames only. No transport or application imports."""
from concurrent.futures import ThreadPoolExecutor
from copy import copy, deepcopy
from dataclasses import asdict, FrozenInstanceError
import json
from threading import Barrier
import unittest
from unittest.mock import patch

from _blender_read_observation import ReadObservation, SnapshotRead


COMMAND = "get_world_state_snapshot"
ROWS = [{"name": "Lamp", "mesh": {"polygons": 731, "custom": "PRIVATE_MARKER"}}]


def frame(**fields):
    return {"status": "success", "result": {"objects": deepcopy(ROWS), **fields}}


def observe(response, **overrides):
    read = SnapshotRead()
    options = dict(token=read.token, command=COMMAND, dispatched=True, unfiltered=True, local_truncated=False)
    before = deepcopy(response)
    result = read.finish(response, **{**options, **overrides})
    if response != before or read.token is not None:
        raise AssertionError("Mutated the input or retained the dispatch token.")
    return result


class ReadObservationTests(unittest.TestCase):
    def setUp(self):
        for name in ("socket.socket.connect", "socket.getaddrinfo", "subprocess.Popen", "os.system", "builtins.open"):
            guard = self.enterContext(patch(name, side_effect=AssertionError(name)))
            self.addCleanup(guard.assert_not_called)

    def blocked(self, result, state="unknown"):
        self.assertEqual(result.state, state)
        self.assertFalse(result.rows_eligible)
        self.assertFalse(result.coverage_eligible)
        self.assertIsNot(result.source_complete, True)

    def test_four_sanitized_immutable_fields_only(self):
        response = frame(complete=True, total=1, message="PRIVATE_MARKER")
        result = observe(response)
        self.assertEqual(asdict(result), dict(dispatched=True, state="accepted", source_complete=True,
                                              reason_code="source_complete"))
        self.assertNotIn("PRIVATE_MARKER", json.dumps(asdict(result)))
        self.assertNotIn("Lamp", repr(result))
        with self.assertRaises(FrozenInstanceError):
            result.source_complete = False

    def test_local_denial_is_not_an_empty_or_successful_snapshot(self):
        refusal = SnapshotRead().finish(dispatched=False)
        self.assertEqual(refusal, ReadObservation(False, "rejected", None, "not_dispatched"))
        self.blocked(refusal, "rejected")
        self.assertEqual(observe(frame(complete=True, total=1), dispatched=False), refusal)

    def test_origin_cannot_be_provided_by_payload_or_stale_callbacks(self):
        response = dict(frame(complete=True, total=1), dispatched=True, token="fake", command=COMMAND)
        for fields in (dict(token=None), dict(token=object()), dict(token="fake"), dict(command="ping"),
                       dict(dispatched=None), dict(dispatched=1), dict(dispatched=0),
                       dict(command=COMMAND + " "), dict(unfiltered=1), dict(local_truncated=0)):
            with self.subTest(fields=fields):
                self.blocked(observe(response, **fields))
        first, second = SnapshotRead(), SnapshotRead()
        stale = first.token
        fresh = second.token
        self.blocked(first.finish(response, dispatched=True, command=COMMAND, token=fresh))
        self.blocked(first.finish(response, dispatched=True, command=COMMAND, token=stale))
        valid = second.finish(response, dispatched=True, command=COMMAND, token=fresh,
                              local_truncated=False, unfiltered=True)
        self.assertTrue(valid.coverage_eligible)
        self.blocked(second.finish(response, dispatched=True, command=COMMAND, token=fresh))

    def test_copies_cannot_redeem_or_reopen_a_consumed_handle(self):
        for clone in (copy, deepcopy):
            with self.subTest(clone=clone):
                original = SnapshotRead()
                alias = clone(original)
                options = dict(dispatched=True, token=original.token, command=COMMAND,
                               unfiltered=True, local_truncated=False)
                full = frame(complete=True, total=1)
                self.assertIs(alias.token, original.token)
                self.assertTrue(alias.finish(full, **options).coverage_eligible)
                self.assertIsNone(original.token)
                for stale in (original, alias, clone(original)):
                    self.blocked(stale.finish(full, **options))

    def test_concurrent_finish_redeems_same_token_exactly_once(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            for clone in (lambda value: value, copy, deepcopy):
                read = SnapshotRead()
                token = read.token
                start = Barrier(2, timeout=5)

                def finish(handle):
                    start.wait()
                    return handle.finish(frame(complete=True, total=1), dispatched=True, token=token,
                                         command=COMMAND, unfiltered=True, local_truncated=False)

                results = list(pool.map(finish, (read, clone(read))))
                self.assertCountEqual([r.reason_code for r in results], ["source_complete", "already_consumed"])
                self.assertEqual(sum(r.rows_eligible for r in results), 1)
                self.assertEqual(sum(r.coverage_eligible for r in results), 1)
                self.assertIsNone(read.token)

    def test_no_rows_for_legacy_result_only_or_untrusted_shape(self):
        for response in (None, [], frame()["result"], {"result": frame()["result"]},
                         {"status": "success"}, {"status": "success", "result": 1}, frame(objects=2),
                         frame(objects={}), frame(objects=None), dict(frame(), objects=[]),
                         dict(frame(), data=frame()), frame(result={}), frame(content=[]),
                         frame(matched=1, missing=[], unknown_names=[]), frame(next_cursor="opaque")):
            with self.subTest(response=response):
                self.blocked(observe(response))

    def test_no_text_or_capability_inference(self):
        for outer in ({"status": "error", "message": "Unknown command: get_world_state_snapshot"},
                      {"status": "error", "message": "unsupported_command"},
                      {"status": "observed_ok", "result": frame()["result"]},
                      dict(frame(), code="BLENDER_OUTCOME_UNKNOWN"), frame(error="PRIVATE_MARKER")):
            result = observe(outer)
            self.blocked(result)
            self.assertNotIn("PRIVATE_MARKER", str(result))
        for denied in ({"status": "error", "code": "UNSUPPORTED_COMMAND"},
                       {"status": "success", "result": {"success": False}},
                       {"status": "rejected"}):
            self.blocked(observe(denied), "rejected")

    def test_old_count_is_not_a_complete_unfiltered_total(self):
        for kwargs in ({}, {"object_count": 1}, {"complete": True, "object_count": 1},
                       {"total": 1}, {"complete": True}, {"truncated": False},
                       {"source_complete": True, "total_objects": 1}):
            result = observe(frame(**kwargs))
            self.assertTrue(result.rows_eligible)
            self.assertIsNone(result.source_complete)
            self.assertFalse(result.coverage_eligible)
        outer_only = observe(dict(frame(), complete=True, total=1))
        self.assertIsNone(outer_only.source_complete)

    def test_complete_requires_exact_unique_names_total_and_no_scope_or_local_limit(self):
        for rows in ([], ROWS, [{"name": "Lamp"}, {"name": "lamp"}]):
            result = observe(frame(objects=rows, complete=True, total_objects=len(rows), total=len(rows)))
            self.assertTrue(result.rows_eligible)
            self.assertTrue(result.coverage_eligible)
        for opts in (dict(unfiltered=None), dict(local_truncated=None), dict(unfiltered=False),
                     dict(local_truncated=True)):
            result = observe(frame(complete=True, total=1), **opts)
            self.assertTrue(result.rows_eligible)
            self.assertFalse(result.coverage_eligible)

    def test_partial_can_only_keep_candidate_hits_not_missing_or_totals(self):
        for flags in ({"truncated": True}, {"partial": True}, {"objects_truncated": True}, {"has_more": True},
                      {"truncated_reason": "PRIVATE_MARKER"}, {"complete": False}, {"total": 8},
                      {"structured_truncated": True}, {"source_complete": False}, {"filtered": True}):
            for response in (dict(frame(), **flags), frame(**flags)):
                with self.subTest(flags=flags):
                    result = observe(response)
                    self.assertTrue(result.rows_eligible)
                    self.assertIs(result.source_complete, False)
                    self.assertFalse(result.coverage_eligible)
                    self.assertNotIn("PRIVATE_MARKER", str(result))
        self.assertTrue(observe(frame(status="partial")).rows_eligible)
        self.assertIs(observe(frame(status="partial")).source_complete, False)

    def test_pending_timeout_or_conflict_never_yields_positive_hits(self):
        for fields in (dict(pending=True), dict(code="PENDING"), dict(status="pending")):
            for response in (dict(frame(), **fields), frame(**fields)):
                self.blocked(observe(response), "pending")
        for fields in (dict(error="PRIVATE_MARKER"), dict(success=False), dict(isError=True),
                       dict(callSucceeded=False), dict(status="timeout"), dict(timeout=True), dict(timed_out=True),
                       dict(status="failed"), dict(code="unsupported_command"), dict(dispatched=False),
                       dict(status="unknown"), dict(complete=1), dict(partial=0), dict(truncated_reason=42)):
            for response in (dict(frame(), **fields), frame(**fields)):
                with self.subTest(fields=fields):
                    self.blocked(observe(response))
        for conflict in (dict(frame(complete=True, total=1), partial=True),
                         frame(complete=True, total=2), frame(total=1, total_objects=2),
                         frame(status="partial", complete=True, total=1), frame(objects=ROWS * 2, total=2)):
            result = observe(conflict)
            self.blocked(result)
            self.assertIs(result.source_complete, False)

    def test_scope_markers_veto_but_never_supply_trusted_coverage(self):
        full = frame(complete=True, total=1)
        for fields in ({"unfiltered": False}, {"names": ["Lamp"]}, {"local_truncated": True},
                       {"object_names": ["Lamp"]}, {"root_names": ["Lamp"]}, {"selection_only": True},
                       {"selected_only": True}, {"localTruncated": True}):
            for response in (dict(full, **fields), frame(complete=True, total=1, **fields)):
                with self.subTest(response=response):
                    result = observe(response)
                    self.blocked(result)
                    self.assertIs(result.source_complete, False)
        for fields in ({"unfiltered": 0}, {"local_truncated": 1}):
            for response in (dict(full, **fields), frame(complete=True, total=1, **fields)):
                self.blocked(observe(response))
        positive = dict(unfiltered=True, local_truncated=False)
        for response in (dict(full, **positive), frame(complete=True, total=1, **positive)):
            self.assertTrue(observe(response).coverage_eligible)
            self.assertFalse(observe(response, unfiltered=None).coverage_eligible)
            self.assertFalse(observe(response, local_truncated=None).coverage_eligible)

    def test_scoped_or_paginated_claim_is_not_an_unfiltered_scene_total(self):
        full = frame(complete=True, total=1)
        for field in ({"scope": "selection"}, {"filter": "Lamp"}, {"limit": 1}, {"next_cursor": "PRIVATE_MARKER"},
                      {"page": 2}, {"offset": 1}, {"hasMore": True}, {"body_dispatched": False},
                      {"command": "ping"}, {"command_type": "get_scene_info"},
                      {"truncated": False, "truncated_reason": "PRIVATE_MARKER"}):
            for response in (dict(full, **field), frame(complete=True, total=1, **field)):
                result = observe(response)
                self.blocked(result)
                self.assertNotIn("PRIVATE_MARKER", repr(result))

    def test_bool_counts_bad_rows_duplicates_and_overflow_fail_closed(self):
        for fields in (dict(total=True), dict(total_objects=1.0), dict(object_count=False),
                       dict(total=0), dict(total=-1), dict(objects=[None]), dict(objects=[{}]),
                       dict(objects=[{"name": name} for name in ("Lamp", "Lamp")]),
                       dict(objects=[{"name": "Lamp", "error": "PRIVATE_MARKER"}]),
                       dict(objects=[{"name": "Lamp", "pending": True}]),
                       dict(objects=[{"name": "x" * 201}]), dict(objects=[{"name": "  "}])):
            self.blocked(observe(frame(complete=True, **fields)))
        rows = [dict(name=f"Object{i}") for i in range(257)]
        self.assertTrue(observe(frame(objects=rows[:256], complete=True, total=256)).coverage_eligible)
        limited = observe(frame(objects=rows, complete=True, total=257))
        self.blocked(limited)
        self.assertEqual(limited.reason_code, "row_limit")


if __name__ == "__main__":
    unittest.main()
