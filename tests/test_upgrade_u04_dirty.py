"""U04b: isolated Workspace fixtures. No editor, server, or real projects."""
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from project_scopes import ProjectScope
from workspace import FILE_LIMIT, DirtyCsChanged, Workspace, WorkspaceError


class DirtyCsTests(unittest.TestCase):
    path = "Assets/Item.cs"

    def setUp(self):
        temp = TemporaryDirectory(prefix="project-files-u04-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "A"
        self.root.mkdir()
        self.ws = Workspace(self.root)
        self.source = "class Item {}\r\n"
        self.ws.create_file(self.path, self.source)

    def test_snapshot_uses_exact_checked_bytes_and_acknowledges_once(self):
        seen = []
        snapshot = self.ws.snapshot_dirty_cs(on_read=lambda p, v: seen.append((p, v.raw)))
        raw = (self.root / self.path).read_bytes()
        self.assertEqual(seen, [(self.path, raw)])
        self.assertEqual(snapshot[self.path].sha256, hashlib.sha256(raw).hexdigest())
        self.assertEqual(self.ws.dirty_cs_files(), [self.path])
        self.assertEqual(self.ws.acknowledge_dirty_cs(snapshot), [self.path])
        self.assertEqual(self.ws.acknowledge_dirty_cs(snapshot), [])
        self.assertEqual(self.ws.snapshot_dirty_cs(), {})

    def test_same_name_revision_and_bytes_in_another_workspace_do_not_ack(self):
        other_root = self.root.parent / "B"
        other_root.mkdir()
        other = Workspace(other_root)
        other.create_file(self.path, self.source)
        snapshot = self.ws.snapshot_dirty_cs()
        self.assertEqual(other.snapshot_dirty_cs()[self.path].revision, snapshot[self.path].revision)
        self.assertEqual(other.acknowledge_dirty_cs(
            snapshot, on_read=lambda *_: self.fail("Foreign snapshot performed I/O")), [])
        self.assertEqual(other.dirty_cs_files(), [self.path])
        self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    def test_edit_during_compile_retains_new_and_added_marks(self):
        self.ws.create_file("Stable.cs", "class Stable {}")
        snapshot = self.ws.snapshot_dirty_cs()
        edit = self.ws.prepare_edit(self.path, snapshot[self.path].sha256, "Item", "Changed")
        self.ws.apply(edit)
        self.ws.create_file("New.cs", "class New {}")
        self.assertEqual(self.ws.acknowledge_dirty_cs(snapshot), ["Stable.cs"])
        self.assertEqual(self.ws.dirty_cs_files(), [self.path, "New.cs"])
        self.assertGreater(self.ws.snapshot_dirty_cs()[self.path].revision, snapshot[self.path].revision)

    def test_untracked_same_size_same_timestamp_change_retained_by_sha(self):
        snapshot = self.ws.snapshot_dirty_cs()
        target = self.root / self.path
        before = target.stat()
        target.write_bytes(target.read_bytes().replace(b"Item", b"Copy"))
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        current = self.ws.snapshot_dirty_cs()
        self.assertEqual(snapshot[self.path].revision, current[self.path].revision)
        self.assertNotEqual(snapshot[self.path].sha256, current[self.path].sha256)
        self.assertEqual(self.ws.acknowledge_dirty_cs(snapshot), [])
        self.assertEqual(self.ws.acknowledge_dirty_cs(current), [self.path])

    def test_late_oversize_read_failure_preserves_every_mark(self):
        self.ws.create_file("Z.cs", "class Z {}")
        snapshot = self.ws.snapshot_dirty_cs()
        with (self.root / "Z.cs").open("r+b") as target:
            target.truncate(FILE_LIMIT + 1)
        with self.assertRaises(WorkspaceError):
            self.ws.acknowledge_dirty_cs(snapshot)
        self.assertEqual(self.ws.dirty_cs_files(), [self.path, "Z.cs"])

    def test_late_permission_error_does_not_consume_staged_marks(self):
        self.ws.create_file("Z.cs", "class Z {}")
        snapshot = self.ws.snapshot_dirty_cs()
        read = self.ws._read

        def deny_last(path, **kwargs):
            self.assertFalse(self.ws._search_cache_lock.locked())
            if path == "Z.cs":
                raise PermissionError("Read denied")
            return read(path, **kwargs)

        with patch.object(self.ws, "_read", side_effect=deny_last), self.assertRaises(PermissionError):
            self.ws.acknowledge_dirty_cs(snapshot)
        self.assertEqual(self.ws.dirty_cs_files(), [self.path, "Z.cs"])

    def test_commit_rechecks_revision_changed_during_final_read_of_neighbor(self):
        self.ws.create_file("Z.cs", "class Z {}")
        snapshot = self.ws.snapshot_dirty_cs()
        read = self.ws._read

        def edit_first(path, **kwargs):
            if path == "Z.cs":
                self.assertFalse(self.ws._search_cache_lock.locked())
                self.ws._mark_dirty_cs(self.path)
            return read(path, **kwargs)

        with patch.object(self.ws, "_read", side_effect=edit_first):
            self.assertEqual(self.ws.acknowledge_dirty_cs(snapshot), ["Z.cs"])
        self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    def test_late_sha_mismatch_keeps_changed_mark_but_acknowledges_stable_neighbor(self):
        self.ws.create_file("Z.cs", "class Z {}")
        snapshot = self.ws.snapshot_dirty_cs()
        (self.root / "Z.cs").write_bytes(b"class X {}")
        self.assertEqual(self.ws.acknowledge_dirty_cs(snapshot), [self.path])
        self.assertEqual(self.ws.dirty_cs_files(), ["Z.cs"])

    def test_late_observer_editing_an_earlier_path_keeps_its_mark(self):
        self.ws.create_file("Z.cs", "class Z {}")
        snapshot = self.ws.snapshot_dirty_cs()
        target = self.root / self.path
        old = target.stat()
        observed = []

        def change_first(path, version):
            observed.append(path)
            if path == "Z.cs":
                target.write_bytes(target.read_bytes().replace(b"Item", b"Copy"))
                os.utime(target, ns=(old.st_atime_ns, old.st_mtime_ns))

        self.assertEqual(self.ws.acknowledge_dirty_cs(snapshot, on_read=change_first), ["Z.cs"])
        self.assertEqual(observed, [self.path, "Z.cs"])
        self.assertEqual(self.ws.dirty_cs_files(), [self.path])
        self.assertNotEqual(self.ws.snapshot_dirty_cs()[self.path].sha256, snapshot[self.path].sha256)

    def test_observer_replacing_file_with_identical_bytes_keeps_its_mark(self):
        snapshot = self.ws.snapshot_dirty_cs()
        target = self.root / self.path
        reserved = []

        def replace(path, version):
            other = self.root / "replacement"
            other.write_bytes(version.raw)
            other.replace(target)

        self.assertEqual(self.ws.acknowledge_dirty_cs(
            snapshot, on_read=replace, reserve_bytes=reserved.append), [])
        self.assertEqual(reserved, [2 * target.stat().st_size])
        self.assertEqual(snapshot[self.path].sha256, self.ws.snapshot_dirty_cs()[self.path].sha256)
        self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    def test_ack_budget_refusal_and_growth_after_reservation_fail_closed(self):
        snapshot = self.ws.snapshot_dirty_cs()
        target = self.root / self.path
        size = target.stat().st_size

        def deny(amount):
            self.assertEqual(amount, 2 * size)
            raise WorkspaceError("Read budget exhausted")

        with self.assertRaisesRegex(WorkspaceError, "budget"):
            self.ws.acknowledge_dirty_cs(snapshot, reserve_bytes=deny,
                                         on_read=lambda *_: self.fail("Read before reservation"))
        self.assertEqual(self.ws.dirty_cs_files(), [self.path])

        def grow(amount):
            self.assertEqual(amount, size)
            target.write_bytes(b"x" * (size + 1))

        self.assertEqual(self.ws.acknowledge_dirty_cs(snapshot, reserve_bytes=grow), [])
        self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    def test_recreate_or_rename_roundtrip_with_same_bytes_cannot_reuse_revision(self):
        initial = self.ws.snapshot_dirty_cs()
        self.ws.delete_file(self.path)
        self.assertEqual(self.ws.dirty_cs_files(), [])
        self.ws.create_file(self.path, self.source)
        recreated = self.ws.snapshot_dirty_cs()
        self.assertEqual(initial[self.path].sha256, recreated[self.path].sha256)
        self.assertGreater(recreated[self.path].revision, initial[self.path].revision)
        self.assertEqual(self.ws.acknowledge_dirty_cs(initial), [])
        self.ws.move_file(self.path, "Other.cs")
        self.assertEqual(self.ws.dirty_cs_files(), ["Other.cs"])
        self.ws.move_file("Other.cs", self.path)
        self.assertEqual(self.ws.acknowledge_dirty_cs(recreated), [])
        self.assertGreater(self.ws.snapshot_dirty_cs()[self.path].revision, recreated[self.path].revision)

    def test_new_revision_during_snapshot_or_ack_survives_even_if_bytes_same(self):
        def mark_again(path, version):
            self.assertFalse(self.ws._search_cache_lock.locked())
            self.ws._mark_dirty_cs(path)

        with self.assertRaises(DirtyCsChanged):
            self.ws.snapshot_dirty_cs(on_read=mark_again)
        snapshot = self.ws.snapshot_dirty_cs()
        self.assertEqual(self.ws.acknowledge_dirty_cs(snapshot, on_read=mark_again), [])
        self.assertEqual(self.ws.dirty_cs_files(), [self.path])

    def test_scope_revoked_while_compiling_consumes_no_marks(self):
        self.ws.create_file("Z/Denied.cs", "class Denied {}")
        snapshot = self.ws.snapshot_dirty_cs()
        self.ws.set_scope(ProjectScope(excluded_dirs=("Z",)))
        for operation in [self.ws.snapshot_dirty_cs, lambda: self.ws.acknowledge_dirty_cs(snapshot)]:
            with self.assertRaises(WorkspaceError):
                operation()
            self.assertEqual(self.ws.dirty_cs_files(), [self.path, "Z/Denied.cs"])

    def test_legacy_clear_and_normalization_do_not_reset_sequence(self):
        snapshot = self.ws.snapshot_dirty_cs()
        self.ws._mark_dirty_cs("./Assets\\Item.cs", "non-script.txt")
        self.ws.create_file("Extra.CS", "class Extra {}")
        self.assertEqual(self.ws.dirty_cs_files(), [self.path, "Extra.CS"])
        self.ws.clear_dirty_cs(["./Assets\\Item.cs"])
        self.assertEqual(self.ws.dirty_cs_files(), ["Extra.CS"])
        self.ws.clear_dirty_cs()
        self.assertEqual(self.ws.dirty_cs_files(), [])
        self.ws._mark_dirty_cs(self.path)
        self.assertGreater(self.ws.snapshot_dirty_cs()[self.path].revision, snapshot[self.path].revision)
        self.assertEqual(self.ws.acknowledge_dirty_cs(snapshot), [])

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_windows_aliases_cannot_create_independent_revisions(self):
        snapshot = self.ws.snapshot_dirty_cs()
        self.ws._mark_dirty_cs("assets\\ITEM.CS")
        self.assertEqual(len(self.ws.dirty_cs_files()), 1)
        self.assertEqual(self.ws.acknowledge_dirty_cs(snapshot), [])
        self.ws.clear_dirty_cs([self.path])
        self.assertEqual(self.ws.dirty_cs_files(), [])
