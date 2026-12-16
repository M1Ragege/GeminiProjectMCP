"""Synthetic L01 fixtures only, with no network, editor, or active user logs."""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import activity_log
import activity_paging as paging
from activity_paging import MAX_ID, MAX_LINE, MAX_ROWS, read_safe_activity_page, safe_asc_page


def row(n, **extra):
    return dict({"id": n, "tool": "run_code", "category": "code", "status": "ok"}, **extra)


def encode(rows, ending=b"\n"):
    return b"".join(json.dumps(r, ensure_ascii=False).encode("utf-8") + ending for r in rows)


def read(data, **options):
    args = {"scope": b"fixture-A", "generation": b"generation-one", **options}
    return safe_asc_page(None if data is None else lambda: data, **args)


def resume(data, page, **options):
    return read(data, after_id=page["next_after_id"], snapshot=page["snapshot"], **options)


def ids(page):
    return [r["id"] for r in page["entries"]]


def size(page):
    return len(json.dumps(page, ensure_ascii=False, allow_nan=False).encode("utf-8"))


class SafeAscendingTests(unittest.TestCase):

    def test_431_with_appends_stops_exactly_at_original_high(self):
        rows = [row(i) for i in range(401, 832)]
        page = read(encode(rows), after_id=400, limit=100)
        self.assertEqual((page["high_water"], page["next_after_id"], page["available_from_id"]),
                         (831, 500, 401))
        seen = ids(page)
        for i in range(832, 836):
            self.assertTrue(page["has_more"])
            rows.append(row(i))
            page = resume(encode(rows), page, limit=100, high_water=831)
            self.assertEqual((page["last_id"], page["high_water"]), (i, 831))
            seen.extend(ids(page))
        self.assertFalse(page["has_more"])
        self.assertEqual(page["returned"], 31)
        self.assertEqual(seen, list(range(401, 832)))

    def test_limits_and_exact_final_boundary(self):
        data = encode([row(i) for i in range(1, 401)])
        for limit in (1, 50, 51, 100, 101, 150, 151, 400):
            with self.subTest(limit=limit):
                page = read(data, limit=limit)
                self.assertEqual(ids(page), list(range(1, limit + 1)))
                self.assertEqual(page["has_more"], limit < 400)
                self.assertEqual(page["summary"]["returned"], limit)
                self.assertLessEqual(size(page), 64_000)
                end = read(data, after_id=400 - limit, limit=limit)
                self.assertEqual(end["next_after_id"], 400)
                self.assertFalse(end["has_more"])

    def test_sparse_filters_before_exclusive_high_inclusive(self):
        data = encode([row(i, status="error") if i in (3, 11, 21) else row(i)
                       for i in range(1, 30)])
        first = read(data, status=" ERROR ", tool="Run_Code", category="CODE",
                     before_id=21, limit=1)
        self.assertEqual((ids(first), first["matched"], first["high_water"]), ([3], 2, 29))
        rest = resume(data, first, category="code", tool="run_code", status="error",
                      before_id=21, limit=1)
        self.assertEqual(ids(rest), [11])
        self.assertFalse(rest["has_more"])
        self.assertEqual(rest["summary"]["error_count"], 1)
        self.assertEqual(ids(read(data, high_water=11, status="error")), [3, 11])
        self.assertEqual(ids(read(data, after_id=11, high_water=21, status="error")), [21])
        self.assertEqual(ids(read(data, category="read")), [])

    def test_rotation_480_to_400_after_consumed_prefix(self):
        rows = [row(i) for i in range(1, 481)]
        first = read(encode(rows[:-1]), limit=80)
        rotated = encode(rows[80:], ending=b"\r\n")
        second = resume(rotated, first, limit=400)
        self.assertEqual(ids(second), list(range(81, 480)))
        self.assertFalse(second["reset_required"])
        self.assertFalse(second["has_more"])
        self.assertEqual(second["available_from_id"], 81)

    def test_rotation_unread_gap_and_clear_reset(self):
        rows = [row(i) for i in range(1, 481)]
        page = read(encode(rows[:-1]), limit=79)
        for changed in (encode(rows[80:]), b"", encode(rows[:5])):
            other = resume(changed, page)
            self.assertTrue(other["reset_required"])
            self.assertEqual(other["entries"], [])
        self.assertEqual(read(encode(rows[80:]), after_id=5)["reason"], "range_unavailable")

    def test_reused_ids_mutation_and_filtered_out_rows_invalidate(self):
        rows = [row(1), row(2, status="error"), row(3)]
        page = read(encode(rows), limit=1, status="ok")
        for replacement in ([row(1), row(3)], [row(1), row(2, status="error", args={"x": 4}), row(3)],
                            [row(1), row(2, status="error"), row(3, summary="replacement")]):
            changed = resume(encode(replacement), page, status="ok")
            self.assertEqual(changed["reason"], "snapshot_changed")
            self.assertTrue(changed["reset_required"])
            self.assertEqual(changed["entries"], [])

    def test_snapshot_is_bounded_and_bound_to_scope_generation_and_query(self):
        data = encode([row(10), row(20), row(MAX_ID)])
        page = read(data, limit=1)
        self.assertLessEqual(len(page["snapshot"]), 87)
        self.assertNotIn("fixture-A", page["snapshot"])
        self.assertEqual(ids(resume(data, page, limit=2)), [20, MAX_ID])
        for changed in ({"scope": b"fixture-B"}, {"generation": b"generation-two"},
                        {"tool": "read_file"}, {"status": "error"}, {"category": "read"},
                        {"before_id": MAX_ID}, {"high_water": 20}):
            with self.subTest(changed=changed):
                result = resume(data, page, **changed)
                self.assertTrue(result["reset_required"])
                self.assertEqual(result["entries"], [])
        wrong = read(data, after_id=20, snapshot=page["snapshot"])
        self.assertEqual(wrong["reason"], "snapshot_changed")

    def test_append_to_empty_snapshot_does_not_leak_new_rows(self):
        page = read(b"")
        self.assertTrue(page["available"])
        self.assertFalse(page["has_more"])
        self.assertIsNone(page["available_from_id"])
        self.assertEqual(page["high_water"], 0)
        self.assertEqual(ids(resume(encode([row(1)]), page)), [])
        self.assertFalse(read(None)["available"])
        self.assertEqual(read(None)["reason"], "log_disabled")

    def test_host_budget_trims_to_real_cursor_and_matches_exact_bytes(self):
        data = encode([row(i) for i in range(1, 41)])
        cap = size(read(data, limit=3))
        page = read(data, limit=40, output_limit=cap)
        self.assertEqual(size(page), cap)
        self.assertEqual(page["next_after_id"], 3)
        self.assertEqual(read(data, limit=40, output_limit=cap - 1)["next_after_id"], 2)
        seen = ids(page)
        while page["has_more"]:
            page = resume(data, page, limit=40, output_limit=cap)
            self.assertLessEqual(size(page), cap)
            self.assertGreater(page["returned"], 0)
            seen.extend(ids(page))
            self.assertLessEqual(len(seen), 40)
        self.assertEqual(seen, list(range(1, 41)))

    def test_large_single_entry_is_an_explicit_nonadvancing_error(self):
        data = encode([row(97, stats={"steps": MAX_ID, "io_calls": 12}, error_code="timeout")])
        page = read(data, after_id=96, output_limit=512)
        self.assertEqual((page["reason"], page["entry_id"], page["max_bytes"]),
                         ("entry_too_large", 97, 512))
        self.assertEqual(page["next_after_id"], 96)
        self.assertTrue(page["incomplete"])
        self.assertFalse(page["has_more"])
        self.assertLessEqual(size(page), 512)

    def test_no_untrusted_text_in_rows_available_fields_or_aggregates(self):
        marker = "SYNTHETIC_PRIVATE_TEXT"
        unsafe = {k: marker for k in (
            "code_preview", "result_preview", "summary", "error_detail", "targets",
            "args", "error", "error_type", "session_id", "tool", "category", "status",
            "error_code", "projects", "time", "ts", "duration_ms", "retry_of",
            "has_writes", "build_id", "image", "rollback", marker,
        )}
        unsafe.update(ops={marker: {"n": 3}}, stats={marker: 1, "steps": marker,
                      "read_bytes": True, "io_calls": 9, "write_ops": -1, "dry_run": True},
                      payload={"code_chars": marker}, timings_ms={"fs": marker})
        rows = [row(1, **unsafe), row(2, tool=[marker], category={marker: 1}, status=False,
                                     error_code={"bad": marker}, args={"code": marker})]
        data = encode(rows)
        for preview in (None, False):
            page = read(data, include_preview=preview)
            self.assertNotIn(marker, json.dumps(page))
            self.assertEqual(page["summary"]["by_tool"], {"unknown": 2})
            self.assertEqual(page["summary"]["by_status"], {"unknown": 2})
            self.assertEqual(page["entries"][0],
                             {"id": 1, "tool": "unknown", "status": "unknown",
                              "category": "unknown", "error_code": "unknown",
                              "stats": {"io_calls": 9, "dry_run": True}})
        self.assertEqual(read(data, tool=marker)["matched"], 0)

    def test_canonical_scalars_and_counters_only(self):
        data = encode([row(4, status="error", error_code="tests_timeout", has_writes=True,
                           duration_ms=1.5, retry_of=1, stats={"steps": 2, "extra": 4})])
        page = read(data)
        self.assertEqual(page["entries"], [row(4, status="error", error_code="tests_timeout",
                                              has_writes=True, duration_ms=1.5,
                                              stats={"steps": 2})])
        self.assertEqual(page["summary"]["by_status"], {"error": 1})

    def test_policy_range_and_malformed_mark_rejected_before_read(self):
        reader = Mock(side_effect=AssertionError("unnecessary read"))
        for options, reason in (
            ({"include_code": True}, "invalid_preview_policy"),
            ({"include_code": True, "include_preview": False}, "invalid_preview_policy"),
            ({"include_preview": True}, "invalid_preview_policy"),
            ({"include_preview": 0}, "invalid_preview_policy"),
            ({"limit": True}, "invalid_range"), ({"limit": 401}, "invalid_range"),
            ({"limit": 0}, "invalid_range"), ({"after_id": -1}, "invalid_range"),
            ({"before_id": False}, "invalid_range"), ({"high_water": MAX_ID + 1}, "invalid_range"),
            ({"tool": []}, "invalid_filter"), ({"category": "x" * 129}, "invalid_filter"),
            ({"snapshot": "x" * 1000}, "invalid_snapshot"), ({"snapshot": []}, "invalid_snapshot"),
        ):
            with self.subTest(reason=reason):
                p = safe_asc_page(reader, scope=b"A", generation=b"G", **options)
                self.assertEqual(p["reason"], reason)
        reader.assert_not_called()

    def test_non_utf8_corruption_duplicate_keys_nonfinite_and_incomplete_fail_closed(self):
        leading = encode([row(1)])
        for bad in (b'not JSON\n', b'[]\n', b'{"id":true}\n', b'{"id":1}\n', b'{}\n',
                    b'{"id":2,"id":3}\n', b'{"id":2,"stats":{"a":0,"a":1}}\n',
                    b'{"id":2,"duration_ms":NaN}\n', b'{"id":2,"x":1e999}\n',
                    b'{"id":2,"summary":"\xff"}\n', b'{"id":2}\n{"id":1}\n',
                    b'{"id":2}', b'{"id":3,', b'\n'):
            with self.subTest(bad=bad):
                page = read(leading + bad, limit=1)
                self.assertTrue(page["incomplete"])
                self.assertTrue(page["reset_required"])
                self.assertEqual(page["entries"], [])
                self.assertEqual(page["reason"], "invalid_jsonl" if bad.endswith(b"\n")
                                 else "incomplete_line")

    def test_json_unicode_separator_is_not_a_record_boundary(self):
        self.assertEqual(ids(read(encode([row(1, summary="a\u2028b")]))), [1])

    def test_source_size_limits_and_read_error_never_return_partial_data(self):
        for data in (encode([row(i) for i in range(1, MAX_ROWS + 2)]),
                     encode([row(1, summary="x" * MAX_LINE)])):
            page = read(data)
            self.assertEqual(page["reason"], "source_too_large")
            self.assertEqual(page["entries"], [])
        page = safe_asc_page(Mock(side_effect=OSError("SYNTHETIC_PRIVATE_TEXT")),
                             scope=b"A", generation=b"G")
        self.assertNotIn("SYNTHETIC_PRIVATE_TEXT", json.dumps(page))
        self.assertFalse(page["available"])
        self.assertEqual(page["reason"], "log_unavailable")


class TrustedSourceTests(unittest.TestCase):
    """Only ephemeral JSONL fixtures; do not initialize a real logger or a server."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "fixture-A.jsonl"
        self.data = encode([row(1), row(2), row(3)])
        self.path.write_bytes(self.data)
        self.addCleanup(paging.invalidate_activity_source, self.path)

    def first(self, **options):
        page = read_safe_activity_page(self.path, limit=1, **options)
        self.assertEqual(ids(page), [1], page)
        return page

    def more(self, page, path=None, **options):
        return read_safe_activity_page(
            self.path if path is None else path, after_id=page["next_after_id"],
            high_water=page["high_water"], snapshot=page["snapshot"], **options)

    def assert_reset(self, page):
        self.assertTrue(page["reset_required"], page)
        self.assertEqual(page["entries"], [])

    def test_trusted_scope_and_no_fallback_or_user_overrides(self):
        first = self.first()
        other = self.path.with_name("fixture-B.jsonl")
        other.write_bytes(self.data)
        self.assert_reset(self.more(first, path=other))
        self.assertEqual(ids(self.more(first)), [2, 3])
        for opts in ({"scope": b"B"}, {"generation": b"new"}, {"path": other}):
            with self.assertRaises(TypeError):
                read_safe_activity_page(self.path, **opts)
        with self.assertRaises(TypeError):
            read_safe_activity_page(str(other))
        self.assertEqual(read_safe_activity_page(None)["reason"], "log_disabled")
        self.path.unlink()
        activity_log.telemetry_path_for(self.path).write_bytes(self.data)
        missing = self.more(first)
        self.assert_reset(missing)
        self.assertFalse(missing["available"])
        self.assertFalse(self.path.exists())

    def test_legacy_tail_unchanged_and_safe_output_has_no_source_details(self):
        self.path.write_bytes(encode([row(i, summary="PRIVATE", args={"code": "PRIVATE"})
                                     for i in range(1, 4)]))
        tail = activity_log.read_entries(self.path, limit=1)
        self.assertEqual(ids(tail), [3])
        self.assertEqual(tail["entries"][0]["args"]["code"], "PRIVATE")
        safe = json.dumps(self.first())
        self.assertNotIn("PRIVATE", safe)
        self.assertNotIn(self.path.name, safe)

    def test_policy_precedes_any_source_access(self):
        with patch.object(Path, "lstat", side_effect=AssertionError("unexpected stat")):
            result = read_safe_activity_page(self.path, include_code=True)
            self.assertEqual(result["reason"], "invalid_preview_policy")
            result = read_safe_activity_page(self.path, snapshot="bad")
            self.assertEqual(result["reason"], "invalid_snapshot")

    def test_initial_size_checked_before_open_and_each_read_bounded(self):
        with patch.object(paging, "MAX_INPUT", len(self.data) - 1):
            with patch.object(Path, "open", side_effect=AssertionError("unexpected open")):
                result = read_safe_activity_page(self.path)
            self.assertEqual(result["reason"], "source_too_large")
            self.assert_reset(result)

            class GuardedStream(BytesIO):
                def readline(self, size=-1):
                    if not 0 < size <= min(paging.MAX_LINE, paging.MAX_INPUT - self.tell()) + 1:
                        raise AssertionError("unbounded read")
                    return super().readline(size)

            with self.assertRaises(OverflowError):
                paging._strict_rows(GuardedStream(self.data))
        with patch.object(paging, "MAX_INPUT", len(self.data)):
            self.assertEqual(ids(read_safe_activity_page(self.path)), [1, 2, 3])

    def test_nonregular_links_reparse_and_racing_replacement_fail_closed(self):
        lstat = Path.lstat
        original = self.path.lstat()
        for override in ({"st_nlink": 2}, {"st_mode": stat.S_IFLNK},
                         {"st_file_attributes": stat.FILE_ATTRIBUTE_REPARSE_POINT},
                         {"st_ino": 0}):
            fake = SimpleNamespace(**{**{key: getattr(original, key) for key in
                                          ("st_nlink", "st_mode", "st_ino")}, **override})
            with patch.object(Path, "lstat", lambda p: fake if p == self.path else lstat(p)):
                with patch.object(Path, "open", side_effect=AssertionError("unexpected open")):
                    page = read_safe_activity_page(self.path)
            self.assert_reset(page)
        changed = list(original)
        changed[1] += 1
        leaf = iter((original, os.stat_result(changed)))
        with patch.object(Path, "lstat", lambda p: next(leaf) if p == self.path else lstat(p)):
            self.assert_reset(read_safe_activity_page(self.path))

    def test_parent_junction_symlink_or_unverifiable_root_blocks_before_leaf(self):
        lstat = Path.lstat
        for ancestor, flags, mode, inode in (
            (self.path.parent, stat.FILE_ATTRIBUTE_REPARSE_POINT, stat.S_IFDIR, 17),
            (self.path.parents[1], stat.FILE_ATTRIBUTE_REPARSE_POINT, stat.S_IFDIR, 17),
            (self.path.parents[1], 0, stat.S_IFLNK, 17),
            (self.path.parents[-1], 0, stat.S_IFDIR, 0),
        ):
            visited = []
            fake = SimpleNamespace(st_file_attributes=flags, st_mode=mode, st_ino=inode, st_dev=1)

            def inspect(p):
                visited.append(p)
                return fake if p == ancestor else lstat(p)

            with self.subTest(ancestor=ancestor, mode=mode), patch.object(Path, "lstat", inspect):
                with patch.object(Path, "open", side_effect=AssertionError("unexpected open")):
                    page = read_safe_activity_page(self.path)
                self.assert_reset(page)
                self.assertEqual(page["reason"], "source_changed")
                self.assertEqual(visited[0], self.path.parents[-1])
                self.assertEqual(visited[-1], ancestor)
                self.assertNotIn(self.path, visited)

    def test_parent_swap_before_open_during_read_and_between_pages(self):
        lstat = Path.lstat
        parse = paging._strict_rows
        original = self.path.parent.lstat()
        moved = SimpleNamespace(st_mode=stat.S_IFDIR, st_ino=original.st_ino + 1,
                                st_dev=original.st_dev, st_file_attributes=0)
        first = self.first()
        for when in ("before_open", "during_read", "between_pages"):
            swapped = when == "between_pages"

            def inspect(p):
                nonlocal swapped
                if when == "before_open" and p == self.path:
                    swapped = True
                return moved if swapped and p == self.path.parent else lstat(p)

            def parse_then_swap(handle):
                nonlocal swapped
                result = parse(handle)
                swapped = True
                return result

            with self.subTest(when=when), patch.object(Path, "lstat", inspect):
                if when == "before_open":
                    with patch.object(Path, "open", side_effect=AssertionError("unexpected open")):
                        page = read_safe_activity_page(self.path)
                elif when == "during_read":
                    with patch.object(paging, "_strict_rows", parse_then_swap):
                        page = read_safe_activity_page(self.path)
                else:
                    page = self.more(first)
                self.assert_reset(page)
                self.assertEqual(page["reason"], "snapshot_changed" if when == "between_pages"
                                 else "source_changed")

    def test_unchanged_first_and_old_high_survive_touch_and_append(self):
        page = self.first()
        stamp = self.path.stat().st_mtime_ns + 10_000_000_000
        os.utime(self.path, ns=(stamp, stamp))
        self.assertEqual(ids(self.more(page)), [2, 3])
        with self.path.open("ab") as handle:
            handle.write(encode([row(4)]))
        result = self.more(page)
        self.assertEqual(ids(result), [2, 3])
        self.assertEqual((result["last_id"], result["high_water"]), (4, 3))

    def test_anchors_reject_first_or_last_reuse_even_outside_unread_window(self):
        for idx in (0, 2):
            with self.subTest(idx=idx):
                self.path.write_bytes(self.data)
                page = self.first(before_id=3)
                rows = [row(1), row(2), row(3)]
                rows[idx]["summary"] = "generation changed"
                self.path.write_bytes(encode(rows))
                self.assert_reset(self.more(page, before_id=3))

    def test_reset_on_identical_replay_after_clear_or_external_replacement(self):
        first = self.first()
        activity_log.clear_log(self.path)
        self.path.write_bytes(self.data)
        self.assert_reset(self.more(first))
        first = self.first()
        replacement = self.path.with_suffix(".new")
        replacement.write_bytes(self.data)
        replacement.replace(self.path)
        self.assert_reset(self.more(first))

    def test_writer_rotation_preserves_provable_continuation_only(self):
        self.path.write_bytes(encode([row(i) for i in range(1, 480)]))
        safe = read_safe_activity_page(self.path, limit=80)
        lost = read_safe_activity_page(self.path, limit=79)
        retained = activity_log.ActivityLogger._append_file_locked(
            self.path, row(480), 479, 400, 480)
        self.assertEqual(retained, 400)
        page = self.more(safe, limit=400)
        self.assertEqual(ids(page), list(range(81, 480)))
        self.assertEqual((page["last_id"], page["high_water"]), (480, 479))
        self.assert_reset(self.more(lost, limit=400))

    def test_invalid_tail_on_later_read_never_returns_valid_prefix(self):
        first = self.first()
        with self.path.open("ab") as handle:
            handle.write(b'{"id":4')
        result = self.more(first)
        self.assert_reset(result)
        self.assertEqual(result["reason"], "incomplete_line")
        self.assertTrue(result["incomplete"])

    def test_parallel_readers_share_generation_and_registry_is_bounded(self):
        with patch.object(paging, "_EPOCHS", OrderedDict()), patch.object(paging, "_MAX_SOURCES", 2):
            with ThreadPoolExecutor(max_workers=4) as pool:
                marks = list(pool.map(lambda _: self.first()["snapshot"], range(12)))
            self.assertEqual(len(set(marks)), 1)
            page = self.first()
            for n in range(2):
                other = self.path.with_name(f"other-{n}.jsonl")
                other.write_bytes(self.data)
                read_safe_activity_page(other)
            self.assertEqual(len(paging._EPOCHS), 2)
            self.assert_reset(self.more(page))


if __name__ == "__main__":
    unittest.main()
