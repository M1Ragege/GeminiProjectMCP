from pathlib import Path
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from project_scopes import ProjectScope
import workspace as mod


class _ProbeEntry:
    def __init__(self, raw, stats):
        self.raw = raw
        self.stats = stats

    def __getattr__(self, name):
        return getattr(self.raw, name)

    def stat(self, *args, **kwargs):
        self.stats.append(self.name)
        return self.raw.stat(*args, **kwargs)


class _ProbeScandir:
    def __init__(self, stream, stats):
        self.stream = stream
        self.stats = stats

    def __enter__(self):
        self.stream.__enter__()
        return (_ProbeEntry(entry, self.stats) for entry in self.stream)

    def __exit__(self, *args):
        return self.stream.__exit__(*args)


class NarrowSearchParityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.assets = self.root / "Assets"
        for name in ("Alpha", "Beta", "Hidden", "Library"):
            (self.assets / name).mkdir(parents=True, exist_ok=True)
        for path, body in {
            "A.cs": "keyword one\nkeyword two\n", "z.CS": "keyword Z\n", "doc.txt": "keyword text\n",
            "old.unity": "keyword YAML\n", "notes.json": "never\n", "Alpha/b.Cs": "keyword alpha\n",
            "Beta/d.cs": "keyword beta\n", "Hidden/x.cs": "keyword must-not-leak\n",
            "Library/y.cs": "keyword dependencies\n", "Alpha/outline.bin": "unreadable-looking\n",
        }.items():
            (self.assets / path).write_text(body, encoding="utf-8")
        self.scope = ProjectScope(excluded_dirs=("Assets/Hidden",))
        self.scan_default = mod.Workspace._scan_dir_entries

    def ws(self):
        return mod.Workspace(self.root, scope=self.scope)

    def search(self, workspace, glob="*.CS", *, old=False, native=None, **kwargs):
        def no_early_filter(owner, *args, suffix_filter=(), **options):
            return self.scan_default(owner, *args, **options)
        with patch.object(mod, "_get_native_search", return_value=(native, None)), \
             patch.object(mod, "_find_ripgrep", return_value=None):
            if old:
                with patch.object(mod.Workspace, "_scan_dir_entries", no_early_filter):
                    return workspace.search_text_with_bytes("Assets", "keyword", glob, **kwargs)
            return workspace.search_text_with_bytes("Assets", "keyword", glob, **kwargs)

    def test_python_exact_order_scope_caps_and_regex(self):
        for pattern, flags in (
            ("*.CS", {}),
            (["*.Cs", "*.txt"], {"files_only": True, "max_per_file": 1}),
            ("*.cs", {"max_matches": 1}),
            ("*.cs", {"max_bytes": 10}),
            ("*.cs", {"regex": True, "exclude": ["Beta/**"]}),
            (["a*.CS", "*.TXT"], {}),
            ("*", {}),
        ):
            with self.subTest(pattern=pattern, flags=flags):
                self.assertEqual(self.search(self.ws(), pattern, old=True, **flags),
                                 self.search(self.ws(), pattern, **flags))
        out, _ = self.search(self.ws())
        kept = [m["path"] for m in out["matches"]]
        self.assertEqual(kept, ["Assets/A.cs", "Assets/A.cs", "Assets/z.CS",
                                "Assets/Alpha/b.Cs", "Assets/Beta/d.cs"])

    def test_caps_on_entries_and_files_preserve_exact_prefix(self):
        for opt in ("SEARCH_SCAN_LIMIT", "SEARCH_FILE_LIMIT"):
            with self.subTest(cap=opt), patch.object(mod, opt, 3):
                self.assertEqual(self.search(self.ws(), old=True), self.search(self.ws()))

    def test_native_dispatch_observes_the_same_candidate_order(self):
        all_candidates = []
        def native(files, queries, *, regex, max_matches, max_per_file, timeout_secs, files_only=False):
            all_candidates.append(tuple(rel for _, rel, _ in files))
            matches = []
            for _, rel, _ in files:
                matches.append({"path": rel, "line": 1, "text": "keyword"})
            return {"visited": len(files), "read_bytes": sum(size for _, _, size in files), "matches": matches}
        before = self.search(self.ws(), old=True, native=native, max_matches=3)
        order = all_candidates.copy()
        all_candidates.clear()
        self.assertEqual(before, self.search(self.ws(), native=native, max_matches=3))
        self.assertTrue(all_candidates)
        self.assertEqual(order, all_candidates)

    def test_cold_narrow_avoids_irrelevant_file_stats_without_poisoning_cache(self):
        ws = self.ws()
        count = []
        raw_scandir = os.scandir
        def probe(path):
            return _ProbeScandir(raw_scandir(path), count)
        def scan(filter_key=()):
            return ws._scan_dir_entries(
                self.assets, "Assets", self.assets.stat().st_mtime_ns, time.monotonic(), time.time_ns(),
                remaining_scan=100, suffix_filter=filter_key,
            )
        with patch.object(mod, "DIR_CACHE_MIN_AGE_NS", 0), patch.object(mod.os, "scandir", probe):
            narrow = scan((".cs",))
            self.assertIn("A.cs", count)
            self.assertIn("z.CS", count)
            self.assertNotIn("doc.txt", count)
            self.assertNotIn("old.unity", count)
            count.clear()
            self.assertEqual(scan((".cs",)), narrow)
            self.assertEqual(count, [])
            different = scan((".txt",))
            self.assertIn("doc.txt", count)
            self.assertNotIn("A.cs", count)
            count.clear()
            full = scan()
            self.assertIn("doc.txt", count)
            self.assertIn("A.cs", count)
            self.assertEqual(len(full[0]), len(narrow[0]))
            self.assertEqual(len(full[0]), len(different[0]))
            count.clear()
            self.assertEqual(scan((".cs",)), full)
            self.assertEqual(count, [])
            (self.assets / "new.cs").write_text("keyword later", encoding="utf-8")
            ws._cache_invalidate("Assets/new.cs")
            self.assertIn("new.cs", [r[2] for r in scan((".cs",))[0] if r[0] == "f"])

    def test_phase_sink_is_opt_in_and_never_changes_the_result(self):
        phases = []
        out = self.search(self.ws(), phase_sink=lambda name, ms: phases.append((name, ms)))
        self.assertEqual(out, self.search(self.ws()))
        self.assertEqual({name for name, _ in phases}, {"search_walk", "search_backend"})
        self.assertTrue(all(ms >= 0 for _, ms in phases))
