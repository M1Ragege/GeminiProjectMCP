import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import unity_index as ui
from project_scopes import ProjectScope


_A = "1" * 32
_B = "2" * 32
_C = "3" * 32


def _meta(guid):
    return f"fileFormatVersion: 2\nguid: {guid}\n".encode()


def _yaml(guid):
    return f"%YAML 1.1\n--- !u!114 &1\nMonoBehaviour:\n  m_Material: {{fileID: 1, guid: {guid}, type: 3}}\n".encode()


def _rewrite_same_observation(path, raw):
    old = path.stat()
    assert len(raw) == old.st_size
    path.write_bytes(raw)
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    after = path.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (old.st_ino, old.st_size, old.st_mtime_ns)
    return old, after


class UnityIndexFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / "Assets").mkdir()
        self.asset = self.root / "Assets/Material.mat.meta"
        self.scene = self.root / "Assets/View.unity"
        self.asset.write_bytes(_meta(_A))
        self.scene.write_bytes(_yaml(_A))
        self.allowed = []

    def approve(self, rel):
        self.allowed.append(rel)
        f = self.root / rel
        assert f.resolve().is_relative_to(self.root)
        return f, f.lstat()

    def verify(self, idx, operation, value=None, **kwargs):
        kwargs.setdefault("scope", ProjectScope())
        kwargs.setdefault("approve", self.approve)
        return idx.verified_query(operation, value, **kwargs)

    def test_same_time_length_inode_meta_and_yaml_are_reobserved(self):
        with patch.object(ui, "_get_native_fastcore", return_value=(None, None)):
            idx = ui.UnityProjectIndex(self.root)
        idx.refresh()
        first = self.verify(idx, "find_refs", _A, path_prefix="Assets/View.unity")
        self.assertEqual(first["total_refs"], 1)
        old_m, now_m = _rewrite_same_observation(self.asset, _meta(_B))
        old_y, now_y = _rewrite_same_observation(self.scene, _yaml(_B))
        if os.name == "nt" and hasattr(old_m, "st_birthtime_ns"):
            self.assertEqual(ui._file_stamp(old_m), ui._file_stamp(now_m))
            self.assertEqual(ui._file_stamp(old_y), ui._file_stamp(now_y))
        second = self.verify(idx, "find_refs", _B, path_prefix="Assets/View.unity")
        self.assertEqual(second["total_refs"], 1)
        self.assertEqual(second["refs"][0]["source_path"], "Assets/View.unity")
        self.assertFalse(second["freshness"]["atomic"])
        self.assertNotEqual(first["freshness"]["sha256"], second["freshness"]["sha256"])
        self.assertEqual(idx.resolve_guid(_A, auto_refresh=False)["found"], True)
        self.assertEqual(idx.resolve_guid(_B, auto_refresh=False)["found"], False)
        self.assertFalse(self.verify(idx, "resolve_guid", _A)["found"])
        self.assertTrue(self.verify(idx, "resolve_guid", _B)["found"])

    def test_resolve_observes_only_parser_meta_prefix_and_accounts_bytes(self):
        idx = ui.UnityProjectIndex(self.root)
        prefix = _meta(_A).ljust(ui._META_PROBE_BYTES, b"a")
        self.asset.write_bytes(prefix + b"a" * 2500)
        meter = []
        before = self.verify(idx, "resolve_guids", [_A, _B], on_read=meter.append)
        self.assertEqual(before["freshness"]["coverage"], "allowed_meta_prefixes")
        self.assertEqual(before["freshness"]["read_bytes"], ui._META_PROBE_BYTES)
        self.assertEqual(sum(meter), ui._META_PROBE_BYTES)
        self.assertNotIn("Assets/View.unity", self.allowed)
        _rewrite_same_observation(self.asset, prefix + b"x" * 2500)
        after = self.verify(idx, "resolve_guid", _A)
        self.assertEqual(before["freshness"]["sha256"], after["freshness"]["sha256"])

    def test_scope_and_selected_prefix_do_not_approve_excluded_inputs(self):
        self.scene.write_bytes(_yaml(_C))
        idx = ui.UnityProjectIndex(self.root)
        scope = ProjectScope(unity_scenes=("Assets/View.unity",), excluded_dirs=("Assets/Hidden",))
        before = self.verify(idx, "missing_refs", scope=scope, path_prefix="Assets")
        (self.root / "Assets/Hidden").mkdir()
        (self.root / "Assets/Hidden/Invisible.mat.meta").write_bytes(_meta(_C))
        (self.root / "Assets/Hidden.meta").write_bytes(_meta(_C))
        (self.root / "Assets/Outside.unity").write_bytes(_yaml(_A))
        (self.root / "Assets/Outside.unity.meta").write_bytes(_meta(_C))

        found = self.verify(idx, "find_refs", _C, scope=scope, path_prefix="Assets")
        self.assertFalse(found["found"])
        self.assertEqual(found["refs"], [])
        resolved = self.verify(idx, "resolve_guids", [_A, _C], scope=scope)
        self.assertTrue(resolved["results"][_A]["found"])
        self.assertFalse(resolved["results"][_C]["found"])
        missing = self.verify(idx, "missing_refs", scope=scope, path_prefix="Assets")
        self.assertFalse(any("Hidden" in a or "Outside" in a for a in self.allowed))
        self.assertEqual(missing["total_missing"], 1)
        self.assertEqual(missing["missing"][0]["guid"], _C)
        self.assertEqual(missing["freshness"]["meta_files"], 1)
        self.assertEqual(missing["freshness"]["yaml_files"], 1)
        self.assertEqual(before["freshness"], missing["freshness"])
        self.assertEqual(missing["path_prefix"], "Assets")

    def test_budget_deadline_and_unreadable_name_do_not_produce_a_proof(self):
        idx = ui.UnityProjectIndex(self.root)
        with self.assertRaisesRegex(ui.UnityVerificationError, "byte_limit"):
            self.verify(idx, "resolve_guid", _A, byte_budget=1)
        with self.assertRaisesRegex(ui.UnityVerificationError, "deadline"):
            self.verify(idx, "resolve_guid", _A, deadline=time.monotonic() - 1)
        def deny(rel):
            if rel.endswith(".meta"):
                raise PermissionError("private fixture path")
            return self.approve(rel)
        with self.assertRaisesRegex(ui.UnityVerificationError, r"^Unity index content verification unavailable \(unreadable_or_changed\)\.$"):
            self.verify(idx, "resolve_guid", _A, approve=deny)
        self.assertTrue(self.verify(idx, "resolve_guid", _A)["found"])

    def test_detects_path_replacement_after_handle_read(self):
        idx = ui.UnityProjectIndex(self.root)
        seen = 0
        def swap(rel):
            nonlocal seen
            if rel == "Assets/Material.mat.meta":
                seen += 1
                if seen == 2:
                    other = self.root / "Assets/changed.tmp"
                    other.write_bytes(_meta(_B))
                    os.replace(other, self.asset)
            return self.approve(rel)
        with self.assertRaisesRegex(ui.UnityVerificationError, "changed_during_read"):
            self.verify(idx, "resolve_guid", _A, approve=swap)
        self.assertTrue(self.verify(idx, "resolve_guid", _B)["found"])

    def test_native_legacy_backend_does_not_fake_a_verified_native_abi(self):
        native = Mock()
        with patch.object(ui, "_get_native_fastcore", return_value=(SimpleNamespace(UnityIndex=Mock(return_value=native)), "test")):
            idx = ui.UnityProjectIndex(self.root)
        self.assertEqual(idx.backend, "rust")
        got = self.verify(idx, "resolve_guid", _A)
        self.assertEqual(got["backend"], "python")
        self.assertEqual(got["freshness"]["mode"], "observed_content")
        native.resolve_guid.assert_not_called()
        native.refresh.assert_not_called()

    def test_workspace_scope_and_code_mode_budget_are_wired(self):
        from code_mode import run_query
        from workspace import Workspace, WorkspaceError

        hidden = self.root / "Assets/Hidden"
        hidden.mkdir()
        (hidden / "Invisible.mat.meta").write_bytes(_meta(_C))
        workspace = Workspace(self.root, scope=ProjectScope(excluded_dirs=("Assets/Hidden",)))
        with self.assertRaises(WorkspaceError):
            workspace.unity_resolve_guid(_A, verify_content=True, auto_refresh=False)
        plain = run_query(workspace, f"result = unity_resolve_guid({_A!r})")
        self.assertNotIn("freshness", plain["result"])
        script = f"result = unity_find_refs({_A!r}, path='Assets/View.unity', verify_content=True)"
        verified = run_query(workspace, script)
        self.assertEqual(verified["result"]["total_refs"], 1)
        observed = verified["result"]["freshness"]["read_bytes"]
        self.assertEqual(observed, len(_meta(_A)) + len(_yaml(_A)))
        self.assertEqual(verified["stats"]["read_bytes"], observed)
        help_call = run_query(workspace, 'result = api_help("files", name="unity_find_refs")')
        self.assertIn("verify_content", help_call["result"]["items"][0]["signature"])
        legacy_help = run_query(workspace, 'result = api_help("files")')
        line = next(s for s in legacy_help["result"].splitlines() if s.startswith("unity_find_refs("))
        self.assertNotIn("verify_content", line)
        self.assertFalse(workspace.unity_resolve_guid(_C, verify_content=True)["found"])

    def test_verified_parser_matches_line_semantics(self):
        raw = _yaml(_A)
        for text in (raw, raw[:-1], raw.replace(b"\n", b"\r"), raw.replace(b"\n", b"\r\n"),
                     b"\n\n" + raw + b"\r\n\r", b"ignored\vheader\n" + raw):
            self.assertEqual(ui.scan_unity_yaml_bytes(text),
                             ui.scan_unity_yaml_bytes(text, checkpoint=lambda: None, max_refs=10))
        with self.assertRaisesRegex(ui.UnityVerificationError, "reference_limit"):
            ui.scan_unity_yaml_bytes(raw, checkpoint=lambda: None, max_refs=0)
