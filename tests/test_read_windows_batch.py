"""Tests for ordered snapshot windows and bounded Unity sampling."""

import codecs
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import workspace
from read_window import ReadLineIndexCache, bound_read_windows


class ReadWindowsBatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ws = workspace.Workspace(self.root)

    def test_small_utf16_snapshot_cursors_and_sha(self):
        text = ("first\r\nsecond\u2028inside\r" * 150) + "last"
        data = codecs.BOM_UTF16_LE + text.encode("utf-16-le")
        (self.root / "sample.txt").write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        ranges = [(129, 3, 2), (1, 1, 1), (-1, 2, 1), (400, 1, 1)]
        seen = []
        pages, count = self.ws.read_windows("sample.txt", ranges, if_match=digest, on_read=seen.append)
        self.assertEqual(seen, [len(data)])
        self.assertEqual(count, len(data))
        self.assertEqual(pages, [self.ws.read("sample.txt", *r, if_match=digest) for r in ranges])
        self.assertEqual(pages[2]["text"], "last")
        self.assertTrue(pages[3]["eof"])
        with self.assertRaisesRegex(workspace.WorkspaceError, "version_mismatch"):
            self.ws.read_windows("sample.txt", ranges, if_match="0" * 64)

    def test_output_bound_and_index_eviction(self):
        (self.root / "sample.txt").write_text("x" * 3000 + "\n" + "y" * 3000, encoding="utf-8")
        ranges = [(1, 1, 1), (2, 1, 2)]
        pages, count = self.ws.read_windows("sample.txt", ranges)
        answer = bound_read_windows(pages, ranges, input_bytes=count, max_output_chars=1600)
        self.assertLessEqual(len(json.dumps(answer, ensure_ascii=False)), 1600)
        self.assertEqual(answer["windows"][0]["next_column"], len(answer["windows"][0]["text"]) + 1)
        self.assertEqual(answer["windows"][1]["next_column"], len(answer["windows"][1]["text"]) + 2)
        cache = ReadLineIndexCache(max_bytes=4096, max_entries=1)
        first = cache.for_snapshot("1" * 64, lambda: "one")
        self.assertIs(first, cache.for_snapshot("1" * 64, lambda: "unused"))
        cache.for_snapshot("2" * 64, lambda: "two")
        self.assertIsNot(first, cache.for_snapshot("1" * 64, lambda: "one"))

    def test_large_one_pass_and_shared_replay(self):
        raw = codecs.BOM_UTF8 + ("one\r\ntwo\nthree\r" * 80).encode("utf-8")
        (self.root / "sample.txt").write_bytes(raw)
        with patch.object(workspace, "FILE_LIMIT", 32), patch.object(workspace, "SEARCH_STREAM_CHUNK_BYTES", 17):
            ranges = [(37, 5, 2), (1, 5, 1), (-10, 4, 1)]
            seen = []
            pages, used = self.ws.read_windows("sample.txt", ranges, max_scan_bytes=len(raw), on_read=seen.append)
            self.assertEqual(used, len(raw))
            self.assertEqual(sum(seen), used)
            self.assertEqual(pages, [self.ws.read("sample.txt", *r) for r in ranges])
            self.assertTrue(all(p["sha256"] is None and p["read_only_large"] for p in pages))
            with patch.object(workspace, "_READ_TAIL_CACHE_BYTES", 0):
                distant = [(-200, 5, 1), (-180, 7, 1)]
                pages, used = self.ws.read_windows("sample.txt", distant)
                self.assertLess(len(raw), used)
                self.assertLess(used, 2 * len(raw))
                self.assertEqual(pages, [self.ws.read("sample.txt", *r) for r in distant])
                attempted = []
                with self.assertRaises(workspace.WorkspaceError):
                    self.ws.read_windows("sample.txt", distant, max_scan_bytes=len(raw) + 17,
                                         on_read=attempted.append)
                self.assertEqual(sum(attempted), len(raw) + 17)

    def test_deadline_keeps_bytes_already_read(self):
        (self.root / "sample.txt").write_bytes(b"text\n" * 100)
        clock = [0]
        seen = []

        def on_read(count):
            seen.append(count)
            clock[0] = 2

        with patch.object(workspace, "FILE_LIMIT", 32), patch.object(workspace, "SEARCH_STREAM_CHUNK_BYTES", 20), \
                patch.object(workspace, "time", SimpleNamespace(monotonic=lambda: clock[0])):
            with self.assertRaises(workspace.WorkspaceError):
                self.ws.read_windows("sample.txt", [(1, 3, 1)], deadline=1, on_read=on_read)
        self.assertEqual(seen, [20])

    def test_unity_hash_is_complete_or_unavailable(self):
        raw = ("long first line with no newline in the sample\n" + "next\n" * 35).encode()
        (self.root / "Sample.unity").write_bytes(raw)
        with patch.object(workspace, "FILE_LIMIT", 32):
            seen = []
            partial = self.ws.read_large_unity_scene_sample(
                "Sample.unity", 12, max_scan_bytes=16, on_read=seen.append, tick=lambda: None,
            )
            self.assertEqual(partial["text"], "")
            self.assertTrue(partial["stream_limited"])
            self.assertIsNone(partial["sha256"])
            self.assertLessEqual(sum(seen), 16)
            seen.clear()
            complete = self.ws.read_large_unity_scene_sample(
                "Sample.unity", 12, max_scan_bytes=len(raw), on_read=seen.append, tick=lambda: None,
            )
            self.assertEqual(sum(seen), len(raw))
            self.assertEqual(complete["sha256"], hashlib.sha256(raw).hexdigest())
            self.assertFalse(complete["stream_limited"])
            self.assertTrue(complete["truncated"])
            with self.assertRaises(workspace.WorkspaceError):
                self.ws.read_version_with_bytes("Sample.unity", max_chars=12)

    def test_batch_budget_reserves_source_counter_width_before_reading(self):
        from code_mode import MAX_READ_BYTES, _Sandbox

        data = b"one line\n"
        (self.root / "sample.txt").write_bytes(data)
        sandbox = _Sandbox(self.ws, timeout=4, allow_writes=False)
        old_boundary = len(json.dumps({"windows": [], "input_bytes": 0})) + 512
        with self.assertRaisesRegex(workspace.WorkspaceError, "budget_too_small"):
            sandbox._run_read_windows(self.ws, "sample.txt", [[1, 1, 1]], max_output_chars=old_boundary)
        self.assertEqual((sandbox.io_calls, sandbox.read_bytes), (0, 0))
        safe_boundary = len(json.dumps({"windows": [], "input_bytes": MAX_READ_BYTES})) + 512
        value = sandbox._run_read_windows(self.ws, "sample.txt", [[1, 1, 1]], max_output_chars=safe_boundary)
        self.assertEqual(value["input_bytes"], len(data))
        self.assertEqual(sandbox.read_bytes, len(data))

    def test_code_mode_contract_and_no_double_counting(self):
        from code_mode import _Sandbox

        data = b"first\nsecond\n"
        (self.root / "sample.txt").write_bytes(data)
        cmd = """p = read_windows("sample.txt", [[1, 1, 1], [2, 1, 1]])
h = api_help("files", name="read_windows", detail="contract")
result = [p, h, available_apis(effective=True)["extensions"], api_help()]
"""
        reply = _Sandbox(self.ws, timeout=4, allow_writes=False).execute(cmd)
        value, help_page, extensions, legacy_help = reply["result"]
        self.assertEqual(value["input_bytes"], len(data))
        self.assertEqual(reply["stats"]["read_bytes"], len(data))
        self.assertEqual(reply["stats"]["io_calls"], 1)
        self.assertEqual(help_page["items"][0]["availability"], "read")
        self.assertIn("read_windows", extensions["files"])
        self.assertNotIn("read_windows(", legacy_help)


if __name__ == "__main__":
    unittest.main()
