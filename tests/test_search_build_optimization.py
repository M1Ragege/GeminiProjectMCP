"""Regression tests for build fingerprint reuse and ordered, early-stop search."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import activity_log
import workspace


class BuildDigestReuse(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.root / "server.py"
        self.source.write_bytes(b"version = 1\n")
        self.enterContext(patch.object(activity_log, "_MCP_BUILD_FILES", ("server.py", "extra.py")))
        self.enterContext(patch.object(activity_log, "_BUILD_CACHE", {}))

    def test_unchanged_bytes_reuse_hash_but_same_size_restored_mtime_cannot(self):
        with patch.object(activity_log, "_build_content_digest",
                          wraps=activity_log._build_content_digest) as digest:
            timestamp = self.source.stat().st_mtime_ns
            original = activity_log.mcp_build_id(self.root)
            self.assertEqual(activity_log.mcp_build_id(self.root), original)
            self.assertEqual(digest.call_count, 1)
            self.source.write_bytes(b"version = 2\n")
            os.utime(self.source, ns=(timestamp, timestamp))
            self.assertNotEqual(activity_log.mcp_build_id(self.root), original)
            self.assertEqual(digest.call_count, 2)

    def test_cache_budget_and_missing_files(self):
        original = activity_log.mcp_build_id(self.root)
        extra = self.root / "extra.py"
        extra.write_bytes(b"new")
        with patch.object(activity_log, "_BUILD_CACHE_BYTES", 3):
            changed = activity_log.mcp_build_id(self.root)
            self.assertNotEqual(changed, original)
            self.assertEqual(list(activity_log._BUILD_CACHE), ["extra.py"])
            self.assertEqual(activity_log.mcp_build_id(self.root), changed)
            extra.unlink()
            self.assertEqual(activity_log.mcp_build_id(self.root), original)
            self.assertFalse(activity_log._BUILD_CACHE)

    def test_concurrent_calls_do_not_share_stale_digest_between_roots(self):
        other = self.root / "other"
        other.mkdir()
        (other / "server.py").write_bytes(b"version = 3\n")
        roots = [self.root, other]
        expected = [activity_log.mcp_build_id(p) for p in roots]
        self.assertNotEqual(*expected)
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(activity_log.mcp_build_id, roots * 8)), expected * 8)


class CompactUnityMetrics(unittest.TestCase):
    def test_emit_only_present_nonnegative_index_counters(self):
        base = {"io_calls": 2, "dry_run": False}
        self.assertEqual(activity_log._compact_stats(base), base)
        for bad in (None, [], {"work_us": False, "coalesced": -1, "wait_us": 1.5, "path": "ignore"}):
            self.assertEqual(activity_log._compact_stats({**base, "unity_index": bad}), base)
        for metrics in ({"coalesced": 1, "wait_us": 0}, {"refreshes": 2, "work_us": 18}):
            index = {**metrics, "file": "ignore", "other": 12}
            self.assertEqual(activity_log._compact_stats({**base, "unity_index": index}),
                             {**base, "unity_index": metrics})


class OrderedDiscovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.ws = workspace.Workspace(self.root)
        self.enterContext(patch.object(workspace, "_get_native_search", return_value=(None, None)))
        self.enterContext(patch.object(workspace, "_find_ripgrep", return_value=None))

    def add(self, path, data=b"hit\n"):
        dest = self.root / path
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_bytes(data)

    def test_early_limit_skips_descendants_without_changing_file_counts(self):
        for i in reversed(range(16)):
            self.add(f"p{i:02}.py", b"hit\n" * 5)
        for i in range(12):
            self.add(f"nested/{i:02}.py")
        result, charged = self.ws.search_text_with_bytes(".", "hit", "*.py", max_matches=3,
                                                        files_only=True)
        self.assertEqual(result["files"], ["p00.py", "p01.py", "p02.py"])
        self.assertEqual(result["total_matches"], 15)
        self.assertEqual(result["visited"], 3)
        self.assertEqual(charged, 3 * 5 * 4)
        self.assertEqual(result["truncated_reason"], "max_matches")
        self.assertEqual(result["scanned"], 17)  # only the parent directory
        complete = self.ws.search_text(".", "hit", "*.py", max_matches=50, files_only=True)
        self.assertEqual(complete["files"][:3], result["files"])
        self.assertEqual(complete["total_matches"], 92)
        self.assertEqual(complete["scanned"], 29)
        self.assertFalse(complete["truncated"])

    def test_miss_in_initial_prefix_keeps_bfs_then_global_tiers(self):
        for i in range(16):
            self.add(f"p{i:02}.py", b"nothing\n")
        for name in ("x.txt", "x.anim", "a/q.py", "a/deep/a.py", "B/z.py",
                     "B/Z0.py", "skip/ignored.py", "B/x.meta", "a/x.prefab"):
            self.add(name)
        result = self.ws.search_text(".", "hit", "*", max_matches=9, exclude=["skip"])
        self.assertEqual([m["path"] for m in result["matches"]], [
            "a/q.py", "B/z.py", "B/Z0.py", "a/deep/a.py", "x.txt",
            "a/x.prefab", "B/x.meta", "x.anim",
        ])
        self.assertFalse(result["truncated"])

    def test_scan_limit_keeps_partial_tier_and_reason(self):
        for i in range(24):
            self.add(f"p{i:02}.py")
        with patch.object(workspace, "SEARCH_SCAN_LIMIT", 12):
            result = self.ws.search_text(".", "hit", "*.py", max_matches=24)
        self.assertEqual(result["scanned"], 12)
        self.assertEqual(len(result["matches"]), 12)
        self.assertEqual(result["truncated_reason"], "scan_limit")
        names = [m["path"] for m in result["matches"]]
        self.assertEqual(names, sorted(names))
