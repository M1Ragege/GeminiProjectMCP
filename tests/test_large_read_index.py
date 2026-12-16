"""Defensive tests for verified large line summaries; all source files are synthetic."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from unittest.mock import patch

from project_scopes import ProjectScope
from read_window import VerifiedLargeLineCache
import read_window as read_window_module
import workspace as wsmod


class _ObservedDecoder:
    def __init__(self, make, event):
        self._decoder = make()
        self._event = event

    def decode(self, chunk, final=False):
        self._event("decode", len(chunk))
        return self._decoder.decode(chunk, final)

    def getstate(self):
        return self._decoder.getstate()

    def setstate(self, state):
        self._event("reuse", 1)
        self._decoder.setstate(state)


class _AdjustedStat:
    """Override just the measured stat fields of a synthetic test file."""

    def __init__(self, original, **changes):
        self.original = original
        self.__dict__.update(changes)

    def __getattr__(self, name):
        return getattr(self.original, name)


class LargeReadIndexTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = wsmod.Workspace(self.root)
        self.cache = VerifiedLargeLineCache()
        for key, value in (("FILE_LIMIT", 48), ("SEARCH_STREAM_CHUNK_BYTES", 17),
                           ("_LARGE_READ_LINE_INDEX", self.cache)):
            p = patch.object(wsmod, key, value)
            p.start()
            self.addCleanup(p.stop)

    def _read(self, name, raw, ranges):
        path = self.root / name
        if not path.exists():
            path.write_bytes(raw)
        read = []
        phases = []
        pages, count = self.workspace.read_windows(
            name, ranges, max_scan_bytes=len(raw),
            on_read=read.append, phase_sink=lambda name, ms: phases.append((name, ms)),
        )
        self.assertEqual(count, len(raw))
        self.assertEqual(sum(read), len(raw))
        self.assertEqual({name for name, _ in phases}, {"source_read", "line_processing"})
        self.assertTrue(all(ms >= 0 for _, ms in phases))
        return pages

    def test_verified_warm_ranges_match_cold_with_split_utf_and_crlf(self):
        events = []
        hashes = []
        original = wsmod.codecs.getincrementaldecoder

        def observed_sha256(chunk):
            hashes.append(len(chunk))
            return sha256(chunk)

        def make(encoding):
            return lambda: _ObservedDecoder(original(encoding), lambda *event: events.append(event))

        text = ("first\n" + ("caf\u00e9\U0001f642\r\nA\rB\n" * 61) + "final")
        expected = text.replace("\r\n", "\n").replace("\r", "\n").splitlines(keepends=True)
        requests = [(134, 2, 1), (6, 2, 2), (1000, 1, 1)]
        for encoding in ("utf-8-sig", "utf-16-le", "utf-16-be"):
            with (self.subTest(encoding=encoding),
                  patch.object(wsmod.codecs, "getincrementaldecoder", make),
                  patch.object(read_window_module, "sha256", observed_sha256)):
                bom = (wsmod.codecs.BOM_UTF16_LE if encoding == "utf-16-le"
                       else wsmod.codecs.BOM_UTF16_BE if encoding == "utf-16-be" else b"")
                raw = bom + text.encode(encoding)
                name = encoding + ".txt"
                events.clear()
                hashes.clear()
                first = self._read(name, raw, requests)
                self.assertEqual(hashes, [])
                events.clear()
                cold = self._read(name, raw, requests)
                cold_bytes = sum(value for key, value in events if key == "decode")
                self.assertEqual(first, cold)
                self.assertTrue(hashes)
                self.assertFalse(any(key == "reuse" for key, _ in events))
                events.clear()
                hashes.clear()
                warm = self._read(name, raw, requests)
                self.assertTrue(hashes)
                warm_bytes = sum(value for key, value in events if key == "decode")
                self.assertTrue(any(key == "reuse" for key, _ in events))
                self.assertLess(warm_bytes, cold_bytes)
                self.assertEqual(warm, cold)
                self.assertEqual(warm[0]["text"], "".join(expected[133:135]))
                self.assertEqual(warm[0]["total_lines"], len(expected))
                self.assertTrue(all(page["sha256"] is None for page in warm))

    def test_rewrite_with_same_size_and_mtime_invalidates_downstream_prefix(self):
        raw = b"first\n" + b"123456\n" * 100
        requests = [(52, 2, 1)]
        self._read("scene.txt", raw, requests)
        self._read("scene.txt", raw, requests)  # Train a candidate after first-use admission.
        path = self.root / "scene.txt"
        old = path.stat()
        new = b"first+" + raw[6:]
        path.write_bytes(new)
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertEqual(path.stat().st_size, old.st_size)
        self.assertEqual(path.stat().st_mtime_ns, old.st_mtime_ns)
        live = self._read("scene.txt", new, requests)
        clear = self._read("different-path.txt", new, requests)
        self.assertEqual(live[0]["total_lines"], 100)
        self.assertEqual(live[0]["text"], clear[0]["text"])
        self.assertEqual(live[0]["total_lines"], clear[0]["total_lines"])

    def test_stale_checkpoint_cannot_hide_normal_decode_error(self):
        raw = b"012345\n" * 100
        self._read("fixture.txt", raw, [(1, 1, 1)])
        self._read("fixture.txt", raw, [(1, 1, 1)])
        path = self.root / "fixture.txt"
        path.write_bytes(raw[:21] + b"\xff" + raw[22:])
        with self.assertRaises(wsmod.WorkspaceError):
            self.workspace.read_windows("fixture.txt", [(1, 1, 1)])

    def test_cache_is_bounded_and_a_mismatch_never_resumes_a_chain(self):
        cache = VerifiedLargeLineCache(max_entries=1)
        key = ("first", "utf-8", 0)
        self.assertIsNone(cache.start(key))
        scan = cache.start(key)
        digest, first = scan.verify(b"abc\n")
        self.assertIsNone(first)
        scan.record(digest, 1, (b"", 0), "")
        second_digest, _ = scan.verify(b"line\n")
        scan.record(second_digest, 1, (b"", 0), "")
        cache.commit(key, scan)
        proof = cache.start(key)
        miss, prior = proof.verify(b"abc+")
        self.assertIsNone(prior)
        proof.record(miss, 0, (b"", 0), "abc+")
        self.assertIsNone(proof.verify(b"line\n")[1])
        other = ("second", "utf-8", 0)
        cache.commit(other, scan)
        self.assertIsNone(cache.start(key).verify(b"abc\n")[1])
        self.assertIsNotNone(cache.start(other).verify(b"abc\n")[1])
        seen_only = VerifiedLargeLineCache(max_entries=2, max_recent=1)
        self.assertIsNone(seen_only.start(key))
        self.assertIsNone(seen_only.start(other))
        self.assertIsNone(seen_only.start(key))

    def test_unity_stream_gives_sha_only_for_complete_stable_source(self):
        text = ("--- !u!1 &1\r\nm_Name: fixture\U0001f642\r\n" * 15)
        raw = wsmod.codecs.BOM_UTF16_LE + text.encode("utf-16-le")
        (self.root / "example.unity").write_bytes(raw)
        read = []
        decoded = []
        scan = self.workspace.scan_unity_scene(
            "example.unity", max_scan_bytes=len(raw), on_read=read.append, tick=lambda: None,
            on_chunk=decoded.append,
        )
        self.assertEqual("".join(decoded), text)
        self.assertEqual(sum(read), len(raw))
        self.assertEqual(scan["sha256"], sha256(raw).hexdigest())
        self.assertTrue(scan["scan_complete"])
        self.assertFalse(scan["stream_limited"])
        for cap, stop in ((0, False), (34, False), (len(raw), True)):
            read.clear()
            scan = self.workspace.scan_unity_scene(
                "example.unity", max_scan_bytes=cap, on_read=read.append, tick=lambda: None,
                on_chunk=lambda _: False if stop else None,
            )
            self.assertEqual(scan["scanned_bytes"], sum(read))
            self.assertIsNone(scan["sha256"])
            self.assertFalse(scan["scan_complete"])
            self.assertEqual(scan["stream_limited"], not stop)

    def _unity_scene_fixture(self):
        source = self.root / "stream-fixture.unity"
        raw = b"%YAML 1.1\n--- !u!1 &1\nGameObject:\n  m_Name: Fixture\n"
        source.write_bytes(raw)
        return source, raw

    def _scan_unity_fixture(self, name, cap, read, decode):
        return self.workspace.scan_unity_scene(
            name, max_scan_bytes=cap, on_read=read.append, tick=lambda: None,
            on_chunk=decode,
        )

    def test_unity_open_accepts_only_windows_path_handle_ctime_representation_difference(self):
        source, raw = self._unity_scene_fixture()
        original_stat = type(source).stat
        with source.open("rb", buffering=0) as f:
            handle_ctime = os.fstat(f.fileno()).st_ctime_ns

        def pathname_stat(path, *args, **kwargs):
            info = original_stat(path, *args, **kwargs)
            if path == source:
                return _AdjustedStat(info, st_ctime_ns=handle_ctime + 1)
            return info

        read, decoded = [], []
        with patch.object(type(source), "stat", pathname_stat):
            if os.name != "nt":
                with self.assertRaises(wsmod.WorkspaceError):
                    self._scan_unity_fixture(source.name, len(raw), read, decoded.append)
                self.assertEqual(read, [])
                return
            result = self._scan_unity_fixture(source.name, len(raw), read, decoded.append)
        self.assertEqual(sum(read), len(raw))
        self.assertEqual("".join(decoded).encode(), raw)
        self.assertTrue(result["scan_complete"])
        self.assertEqual(result["sha256"], sha256(raw).hexdigest())

    def test_unity_open_preserves_comparable_signature_checks(self):
        source, raw = self._unity_scene_fixture()
        original_stat = type(source).stat
        for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns"):
            with self.subTest(field=field):
                def pathname_stat(path, *args, **kwargs):
                    info = original_stat(path, *args, **kwargs)
                    if path == source:
                        return _AdjustedStat(info, **{field: getattr(info, field) + 1})
                    return info

                read, decoded = [], []
                with patch.object(type(source), "stat", pathname_stat), patch.object(
                        wsmod, "_tag_failure", wraps=wsmod._tag_failure) as failure:
                    with self.assertRaises(wsmod.WorkspaceError):
                        self._scan_unity_fixture(source.name, len(raw), read, decoded.append)
                self.assertEqual(failure.call_args.args[1], "VERSION_MISMATCH")
                self.assertEqual((read, decoded), ([], []))

    def test_unity_scan_still_rejects_same_handle_ctime_drift_at_completion(self):
        source, raw = self._unity_scene_fixture()
        original = os.fstat
        descriptors = []

        def handle_stat(fd):
            info = original(fd)
            descriptors.append(fd)
            if len(descriptors) == 2:
                return _AdjustedStat(info, st_ctime_ns=info.st_ctime_ns + 1)
            return info

        read, decoded = [], []
        with patch.object(wsmod.os, "fstat", handle_stat), patch.object(
                wsmod, "_tag_failure", wraps=wsmod._tag_failure) as failure:
            with self.assertRaises(wsmod.WorkspaceError):
                self._scan_unity_fixture(source.name, len(raw), read, decoded.append)
        self.assertEqual(len(descriptors), 2)
        self.assertEqual(descriptors[0], descriptors[1])
        self.assertEqual(sum(read), len(raw))
        self.assertEqual(failure.call_args.args[1], "VERSION_MISMATCH")

    def test_unity_scan_rejects_a_real_size_change_of_its_temporary_fixture(self):
        source, raw = self._unity_scene_fixture()
        changed = False

        def append_once(_):
            nonlocal changed
            if not changed:
                with source.open("ab") as target:
                    target.write(b"# synthetic tail\n")
                changed = True

        read = []
        with patch.object(wsmod, "_tag_failure", wraps=wsmod._tag_failure) as failure:
            with self.assertRaises(wsmod.WorkspaceError):
                self._scan_unity_fixture(source.name, len(raw), read, append_once)
        self.assertTrue(changed)
        self.assertEqual(sum(read), len(raw))
        self.assertEqual(failure.call_args.args[1], "VERSION_MISMATCH")

    def test_unity_scan_rejects_empty_or_too_short_first_read_without_decoding(self):
        source, raw = self._unity_scene_fixture()
        original_open = type(source).open
        for returned in (0, 2):
            with self.subTest(returned=returned):
                read, decoded, requested = [], [], []

                class ShortFirstRead:
                    def __init__(self, actual):
                        self.actual = actual

                    def __enter__(self):
                        self.actual.__enter__()
                        return self

                    def __exit__(self, *args):
                        return self.actual.__exit__(*args)

                    def fileno(self):
                        return self.actual.fileno()

                    def read(self, count):
                        requested.append(count)
                        return self.actual.read(min(returned, count))

                def open_fixture(path, *args, **opts):
                    actual = original_open(path, *args, **opts)
                    return ShortFirstRead(actual) if path == source else actual

                with patch.object(type(source), "open", open_fixture), patch.object(
                        wsmod, "_tag_failure", wraps=wsmod._tag_failure) as failure:
                    with self.assertRaises(wsmod.WorkspaceError):
                        self._scan_unity_fixture(source.name, len(raw), read, decoded.append)
                self.assertEqual(requested, [17])
                self.assertEqual(read, [2] if returned else [])
                self.assertEqual(decoded, [])
                self.assertEqual(failure.call_args.args[1], "VERSION_MISMATCH")

    def test_unity_scan_does_not_read_an_excluded_or_multiply_linked_snapshot(self):
        source, raw = self._unity_scene_fixture()
        folder = self.root / "Excluded"
        folder.mkdir()
        hidden = folder / "example.unity"
        hidden.write_bytes(raw)
        self.workspace.set_scope(ProjectScope(excluded_dirs=("Excluded",)))
        read, decoded = [], []
        with self.assertRaises((wsmod.WorkspaceError, FileNotFoundError)):
            self._scan_unity_fixture("Excluded/example.unity", len(raw), read, decoded.append)
        self.workspace.set_scope(ProjectScope())

        original = os.fstat

        def multiple_links(fd):
            return _AdjustedStat(original(fd), st_nlink=2)

        with patch.object(wsmod.os, "fstat", multiple_links):
            with self.assertRaises(wsmod.WorkspaceError):
                self._scan_unity_fixture(source.name, len(raw), read, decoded.append)
        self.assertEqual((read, decoded), ([], []))
