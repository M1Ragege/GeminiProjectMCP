"""Incremental updates and bounded refresh sharing; no live assets or editors."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import unity_index
from project_scopes import ProjectScope
from unity_index import UnityProjectIndex, capture_index_metrics


A, B, C = ("a" * 32, "b" * 32, "c" * 32)


class _QueueGate:
    """Register the entire test cohort before allowing any scan to start."""
    def __init__(self, size):
        self.barrier = threading.Barrier(size)
        self.lock = threading.Lock()

    def __enter__(self):
        self.barrier.wait(timeout=10)
        self.lock.acquire()

    def __exit__(self, *exc):
        self.lock.release()


class RefreshTests(unittest.TestCase):
    def setUp(self):
        with patch.object(unity_index, "_get_native_fastcore", return_value=(None, None)):
            self.index = UnityProjectIndex(Path(__file__).parent)
        self.impl = self.index._impl

    def test_refresh_walk_add_edit_delete_preserves_unaffected_postings(self):
        # Exercise the real walk, stamp checks, YAML scanner and reverse index
        # without creating a project, touching an editor, or relying on sleeps.
        assets = self.index.root / "Assets"
        data = {}
        stamps = {}
        def put(name, *guids):
            data[name] = "".join(f"  item: {{guid: {g}}}\n" for g in guids).encode()
            stamps[name] = stamps.get(name, 0) + 1

        def entry(name):
            return SimpleNamespace(
                name=name, path=str(assets / name),
                is_dir=lambda **kw: False, is_file=lambda **kw: True,
                stat=lambda **kw: SimpleNamespace(
                    st_size=len(data[name]), st_mtime_ns=stamps[name],
                    st_ctime_ns=1000, st_ino=100,
                ),
            )

        def scan(root):
            self.assertEqual(Path(root), assets)
            return nullcontext([entry(name) for name in data])

        put("Z.prefab", A, A)
        put("M.unity", C)
        with (
            patch.object(self.impl, "_scan_roots", return_value=[assets]),
            patch.object(unity_index.os, "scandir", side_effect=scan),
            patch.object(Path, "read_bytes", lambda p: data[p.name]),
        ):
            initial = self.index.refresh()
            self.assertEqual((initial["total_refs"], initial["updated_reverse_guids"]), (3, 2))
            untouched = self.impl._reverse_refs[C]
            warm = self.index.refresh()
            self.assertEqual((warm["scanned_yaml"], warm["updated_reverse_guids"]), (0, 0))
            for key in ("walk_ms", "parse_ms", "reverse_ms", "duration_ms"):
                self.assertGreaterEqual(warm[key], 0)

            put("A.mat", B, A)
            rows = self.index.find_refs(A)["refs"]
            self.assertEqual([(r["source_path"], r["line"]) for r in rows],
                             [("Assets/A.mat", 2), ("Assets/Z.prefab", 1), ("Assets/Z.prefab", 2)])
            put("Z.prefab", B, B)  # same length, new mtime
            self.assertEqual(self.index.find_refs(A)["total_refs"], 1)
            self.assertEqual(self.index.find_refs(B, max_results=1)["total_refs"], 3)
            self.assertIs(self.impl._reverse_refs[C], untouched)
            put("M.unity", C)  # new stamp, identical postings
            self.assertEqual(self.index.refresh()["updated_reverse_guids"], 0)
            del data["Z.prefab"]
            deleted = self.index.refresh()
            self.assertEqual((deleted["removed_files"], deleted["total_refs"]), (1, 3))
            self.assertEqual(self.index.find_refs(B)["total_refs"], 1)
            del data["A.mat"]
            self.assertEqual(self.index.find_refs(A)["total_refs"], 0)
            self.assertNotIn(B, self.impl._reverse_refs)
            self.assertEqual(self.index.stats()["total_refs"], 1)
            self.assertIs(self.impl._reverse_refs[C], untouched)

    def test_cohort_shares_scan_not_results_or_counters(self):
        def worker(guid):
            counts = {}
            with capture_index_metrics(counts):
                hit = self.index.resolve_guid(guid)
            return hit["guid"], counts

        with patch.object(self.impl, "_refresh_locked", return_value={}) as scan:
            with patch.object(self.index, "_refresh_gate", _QueueGate(3)):
                with ThreadPoolExecutor(max_workers=3) as pool:
                    rows = list(pool.map(worker, (A, B, C)))
            self.assertEqual([key for key, _ in rows], [A, B, C])
            self.assertEqual(scan.call_count, 1)
            self.assertEqual(sum(m.get("refreshes", 0) for _, m in rows), 1)
            self.assertEqual(sum(m.get("coalesced", 0) for _, m in rows), 2)
            self.assertTrue(all(m["wait_us"] >= 0 and m["work_us"] >= 0 for _, m in rows))
            self.index.resolve_guid(A)  # later requests always check again
            self.assertEqual(scan.call_count, 2)
            self.index.resolve_guid(A, auto_refresh=False)
            self.assertEqual(scan.call_count, 2)
            self.index.refresh()
            self.assertEqual(scan.call_count, 3)

    def test_arrival_during_previous_scan_requires_new_scan(self):
        # First caller arrives at 10, starts at 20. Second arrives at 21,
        # acquires gate at 40; it cannot reuse the first scan.
        with (
            patch.object(self.impl, "_refresh_locked", return_value={}) as scan,
            patch.object(unity_index, "time") as clock,
        ):
            clock.perf_counter_ns.side_effect = [10, 20, 21, 40]
            self.index.resolve_guid(A)
            self.index.resolve_guid(A)
            self.assertEqual(scan.call_count, 2)

    def test_scope_and_prefix_are_part_of_refresh_key(self):
        blocked = ProjectScope(excluded_dirs=("Assets/Hidden",))
        with (
            patch.object(self.impl, "_refresh_locked", return_value={}) as scan,
            patch.object(unity_index, "time") as clock,
        ):
            clock.perf_counter_ns.side_effect = [1, 10, 2, 11, 3, 12]
            self.index.find_refs(A)
            self.index.find_refs(A, scope=blocked)
            self.index.find_refs(A, scope=blocked, path_prefix="Assets")
            self.assertEqual(scan.call_count, 3)

    def test_failed_scan_does_not_publish_and_capture_is_scoped(self):
        outer, inner = {}, {}
        with (
            patch.object(self.impl, "_refresh_locked", side_effect=[OSError("busy"), {}, {}]) as scan,
            patch.object(unity_index, "time") as clock,
            capture_index_metrics(outer),
        ):
            clock.perf_counter_ns.side_effect = [1, 10, 11, 2, 12, 13, 14, 15, 16]
            with self.assertRaises(OSError), capture_index_metrics(inner):
                self.index.resolve_guid(A)
            self.index.resolve_guid(B)
            self.index.resolve_guid(C)
            self.assertEqual(scan.call_count, 3)
        self.assertEqual(inner["refreshes"], 1)
        self.assertEqual(outer["refreshes"], 2)
        self.assertIsNone(unity_index._INDEX_METRICS.get())

    def test_scoped_native_early_returns_scan_before_sharing(self):
        scope = ProjectScope(excluded_dirs=("Assets/Hidden",))
        scans = []

        def refresh():
            scans.append(1)

        def native_find(target, **kwargs):
            self.assertFalse(kwargs["auto_refresh"])
            return {"backend": "rust", "total_refs": 0, "refs": [], "found": False}

        self.index.backend = "rust"
        self.index._impl = SimpleNamespace(refresh=refresh, find_refs=native_find)
        with patch.object(unity_index, "time") as clock:
            clock.perf_counter_ns.side_effect = [1, 5, 2, 6, 7, 15, 8, 16]
            for prefix in ("Assets/Hidden", "Assets/Nothing"):
                for guid in (A, B):
                    response = self.index.find_refs(guid, path_prefix=prefix, scope=scope)
                    self.assertTrue(response["scope_applied"])
                    self.assertFalse(response["found"])
        self.assertEqual(len(scans), 2)


class IndexTelemetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_code_mode_sync_and_worker_metrics_are_per_request(self):
        from code_mode import run_code, run_query
        from workspace import Workspace

        workspace = Workspace(Path(__file__).parent)
        with patch.object(unity_index, "_get_native_fastcore", return_value=(None, None)):
            index = workspace._get_unity_index()
        sync_sink, worker_sink = {}, {}
        script = (
            f"unity_resolve_guid({A!r})\n"
            f"unity_resolve_guids([{A!r}, {B!r}])\n"
            f"unity_find_refs({A!r})\n"
            "result=unity_missing_refs()"
        )
        with patch.object(index._impl, "_refresh_locked", return_value={}) as scan:
            plain = run_query(workspace, "result=1")
            self.assertNotIn("unity_index", plain["stats"])
            sync = run_query(workspace, script, telemetry_sink=sync_sink)
            worker = await run_code(workspace, script, read_only=True, telemetry_sink=worker_sink)
            self.assertEqual(scan.call_count, 8)
        for response, sink in ((sync, sync_sink), (worker, worker_sink)):
            self.assertEqual(response["result"]["total_missing"], 0)
            metrics = response["stats"]["unity_index"]
            self.assertEqual(metrics["refreshes"], 4)
            self.assertEqual(metrics.get("coalesced", 0), 0)
            self.assertGreaterEqual(metrics["wait_us"], 0)
            self.assertGreaterEqual(metrics["work_us"], 0)
            self.assertEqual(sink["stats"]["unity_index"], metrics)
            self.assertEqual(response["stats"]["io_calls"], 4)
