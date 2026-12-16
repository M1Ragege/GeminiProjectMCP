import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from code_mode import run_query
from project_scopes import ProjectScope
from workspace import Workspace, WorkspaceError
import unity_index as index


_A = "1" * 32
_B = "2" * 32
_C = "3" * 32


def _meta(guid):
    return ("fileFormatVersion: 2\nguid: " + guid + "\n").encode("ascii")


class TargetedUnityIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.asset = "Assets/Meshes/Plate.mat"
        self.make(self.asset, _A)
        self.ws = Workspace(self.root)

    def make(self, rel, guid=None):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic backing asset; not an index input")
        if guid is not None:
            path.with_name(path.name + ".meta").write_bytes(_meta(guid))
        return path

    def resolve(self, guid, paths=None, **kwargs):
        return self.ws.unity_resolve_guid(
            guid, verify_content=True, verify_paths=[self.asset] if paths is None else paths, **kwargs,
        )

    def test_only_observed_prefix_read_no_inventory_and_digest_binds_path_and_prefix(self):
        physical = self.root / (self.asset + ".meta")
        prefix = _meta(_A).ljust(index._META_PROBE_BYTES, b"a")
        physical.write_bytes(prefix + b"irrelevant tail")
        reads = []
        real_open = Path.open
        def checked_open(path, *args, **kwargs):
            self.assertEqual(path, physical)
            reads.append(path)
            return real_open(path, *args, **kwargs)
        inst = self.ws._get_unity_index()
        # A slow broad verification does not queue the bounded targeted one.
        with inst._verification_gate, \
             patch.object(index.os, "scandir", side_effect=AssertionError("targeted must not enumerate")), \
             patch.object(Path, "open", checked_open):
            result = self.resolve(_A, [self.asset.replace("/", "\\")])
        self.assertIs(result["found"], True)
        self.assertEqual(result["path"], self.asset)
        self.assertEqual(result["status"], "observed")
        self.assertEqual(reads, [physical])
        obs = result["freshness"]
        self.assertFalse(obs["atomic"])
        self.assertFalse(obs["global_complete"])
        self.assertTrue(obs["complete_for_inputs"])
        self.assertEqual(obs["paths"], [self.asset])
        self.assertEqual(obs["coverage"], "listed_asset_meta_prefixes")
        self.assertEqual(obs["read_bytes"], index._META_PROBE_BYTES)
        self.assertEqual(obs["meta_files"], 1)
        self.assertEqual(obs["yaml_files"], 0)
        label = (self.asset + ".meta").encode()
        manifest = (b"mcp-unity-observed-content-v1\0M" + len(label).to_bytes(4, "big") + label
                    + len(prefix).to_bytes(8, "big") + hashlib.sha256(prefix).digest())
        self.assertEqual(obs["sha256"], hashlib.sha256(manifest).hexdigest())

    def test_unmatched_and_ambiguous_in_listed_paths_are_not_global_negatives(self):
        outside = "Assets/Meshes/Outside.mat"
        self.make(outside, _B)
        self.assertTrue(self.ws.unity_resolve_guid(_B)["found"])  # the ordinary index can see this asset
        unknown = self.resolve(_B)
        self.assertIsNone(unknown["found"])
        self.assertEqual(unknown["status"], "not_observed_in_listed_paths")
        self.assertIsNone(unknown["path"])
        copied = "Assets/Meshes/Copy.mat"
        self.make(copied, _A)
        r = self.ws.unity_resolve_guids([_A, _B, "not-a-guid"], verify_content=True,
                                       verify_paths=[self.asset, copied])
        self.assertEqual((r["total"], r["found"], r["missing"], r["unknown"], r["invalid"]), (3, 0, None, 2, 1))
        self.assertIsNone(r["results"][_A]["found"])
        self.assertEqual(r["results"][_A]["status"], "ambiguous_in_listed_paths")
        self.assertEqual(r["results"][_B]["status"], "not_observed_in_listed_paths")
        self.assertIs(r["results"]["not-a-guid"]["found"], False)
        self.assertEqual(r["results"]["not-a-guid"]["status"], "invalid_guid")

    def test_whole_list_preflight_denies_fixture_paths_without_one_content_read(self):
        missing = "Assets/Meshes/NoMetadata.mat"
        hidden = "Assets/FixtureExcluded/Panel.mat"
        other_scene = "Assets/FixtureScenes/Outside.unity"
        self.make(missing)
        self.make(hidden, _B)
        self.make(other_scene, _C)
        self.ws = Workspace(self.root, scope=ProjectScope(
            excluded_dirs=("Assets/FixtureExcluded",), unity_scenes=("Assets/FixtureScenes/Chosen.unity",),
        ))
        cases = [
            [self.asset, hidden], [self.asset, other_scene], [self.asset, missing],
            [self.asset, self.asset + ".meta"], [self.asset, self.asset],
            [self.asset, "Library/NonAsset"], [], ["Assets/Meshes/"] * 33,
        ]
        for paths in cases:
            with self.subTest(paths=paths):
                with patch.object(Path, "open", side_effect=AssertionError("preflight must not read")):
                    with self.assertRaises(WorkspaceError):
                        self.resolve(_A, paths)
        with patch.object(Path, "open", side_effect=AssertionError("byte refusal must not read")):
            with self.assertRaisesRegex(WorkspaceError, "byte_limit"):
                self.resolve(_A, verification_budget=(1, None, None))
        with patch.object(Path, "open", side_effect=AssertionError("requires explicit opt-in")):
            with self.assertRaisesRegex(WorkspaceError, "verify_content"):
                self.ws.unity_resolve_guid(_A, verify_paths=[self.asset])

    def test_prefix_cut_cannot_invent_a_delimited_guid(self):
        path = self.root / (self.asset + ".meta")
        suffix = b"\nguid: " + _A.encode()
        path.write_bytes(b"#" * (index._META_PROBE_BYTES - len(suffix)) + suffix + b"f\n")
        r = self.resolve(_A)
        self.assertIsNone(r["found"])
        self.assertEqual(r["status"], "not_observed_in_listed_paths")
        self.assertEqual(r["freshness"]["read_bytes"], index._META_PROBE_BYTES)

    def test_same_size_same_mtime_reobserves_meta_bytes(self):
        path = self.root / (self.asset + ".meta")
        before = self.resolve(_A)
        stamp = path.stat()
        path.write_bytes(_meta(_B))
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        final = path.stat()
        self.assertEqual((final.st_ino, final.st_size, final.st_mtime_ns),
                         (stamp.st_ino, stamp.st_size, stamp.st_mtime_ns))
        after = self.resolve(_B)
        self.assertIs(after["found"], True)
        self.assertNotEqual(before["freshness"]["sha256"], after["freshness"]["sha256"])
        self.assertIsNone(self.resolve(_A)["found"])

    def test_changed_scope_after_read_yields_no_proof(self):
        def revoke(_amount):
            self.ws.set_scope(ProjectScope(excluded_dirs=("Assets/Meshes",)))
        with self.assertRaises(WorkspaceError):
            self.resolve(_A, verification_budget=(64 * 1024, None, revoke))
        self.ws.set_scope(ProjectScope())
        self.assertIs(self.resolve(_A)["found"], True)

    def test_code_mode_targeted_option_charges_meta_bytes_and_legacy_discovery_stays_short(self):
        out = run_query(self.ws, f"result = unity_resolve_guid({_A!r}, verify_content=True, verify_paths=[{self.asset!r}])")
        self.assertIs(out["result"]["found"], True)
        self.assertEqual(out["stats"]["read_bytes"], len(_meta(_A)))
        addressed = run_query(self.ws, 'result = api_help("files", name="unity_resolve_guid")')
        self.assertIn("verify_paths", addressed["result"]["items"][0]["signature"])
        legacy = run_query(self.ws, 'result = api_help("files")')
        line = next(line for line in legacy["result"].splitlines() if line.startswith("unity_resolve_guid("))
        self.assertNotIn("verify_paths", line)
        default = run_query(self.ws, f"result = unity_resolve_guid({_A!r})")
        self.assertIs(default["result"]["found"], True)
        self.assertNotIn("freshness", default["result"])
