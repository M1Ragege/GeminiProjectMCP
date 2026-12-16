import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from code_mode import run_query
import unity_index
from unity_index import UnityProjectIndex
from workspace import Workspace, WorkspaceError


class UnityIndexTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="project-files-unity-index-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "unity_proj"
        (self.root / "Assets" / "Scripts").mkdir(parents=True)
        (self.root / "Assets" / "Prefabs").mkdir(parents=True)
        (self.root / "Assets" / "Scenes").mkdir(parents=True)
        (self.root / "Assets" / "Materials").mkdir(parents=True)
        (self.root / "Library").mkdir(parents=True)

        self.script_guid = "11111111222222223333333344444444"
        self.mat_guid = "aaaaaaaabbbbbbbbccccccccdddddddd"
        self.folder_guid = "1234567890abcdef1234567890abcdef"
        self.missing_guid = "deadbeefdeadbeefdeadbeefdeadbeef"
        self.builtin_guid = "0000000000000000e000000000000000"

        (self.root / "Assets" / "Scripts.meta").write_text(
            f"fileFormatVersion: 2\nguid: {self.folder_guid}\nfolderAsset: yes\n",
            encoding="utf-8",
        )
        (self.root / "Assets" / "Scripts" / "CarController.cs").write_text(
            "public class CarController {}\n",
            encoding="utf-8",
        )
        (self.root / "Assets" / "Scripts" / "CarController.cs.meta").write_text(
            f"fileFormatVersion: 2\nguid: {self.script_guid}\n",
            encoding="utf-8",
        )
        (self.root / "Assets" / "Materials" / "CarPaint.mat").write_text(
            "%YAML 1.1\n--- !u!21 &2100000\nMaterial:\n  m_Name: CarPaintMat\n"
            f"  m_Shader: {{fileID: 46, guid: {self.builtin_guid}, type: 0}}\n",
            encoding="utf-8",
        )
        (self.root / "Assets" / "Materials" / "CarPaint.mat.meta").write_text(
            f"fileFormatVersion: 2\nguid: {self.mat_guid}\n",
            encoding="utf-8",
        )
        (self.root / "Assets" / "Prefabs" / "PlayerCar.prefab").write_text(
            "%YAML 1.1\n"
            "--- !u!1 &100001\n"
            "GameObject:\n"
            "  m_Name: PlayerCarRoot\n"
            "--- !u!114 &100002\n"
            "MonoBehaviour:\n"
            "  m_GameObject: {fileID: 100001}\n"
            f"  m_Script: {{fileID: 11500000, guid: {self.script_guid}, type: 3}}\n"
            f"  m_MissingRef: {{fileID: 11500000, guid: {self.missing_guid}, type: 3}}\n"
            "--- !u!23 &100003\n"
            "MeshRenderer:\n"
            "  m_GameObject: {fileID: 100001}\n"
            "  m_Materials:\n"
            f"  - {{fileID: 2100000, guid: {self.mat_guid}, type: 2}}\n",
            encoding="utf-8",
        )
        (self.root / "Assets" / "Scenes" / "Main.unity").write_text(
            "%YAML 1.1\n"
            "--- !u!1 &50001\n"
            "GameObject:\n"
            "  m_Name: TrafficCar\n"
            "--- !u!114 &50002\n"
            "MonoBehaviour:\n"
            "  m_GameObject: {fileID: 50001}\n"
            f"  m_Script: {{fileID: 11500000, guid: {self.script_guid}, type: 3}}\n",
            encoding="utf-8",
        )
        # Binary .asset must be ignored gracefully without false positives
        (self.root / "Assets" / "Scenes" / "BinaryData.asset").write_bytes(
            b"\x00\x01\x02guid: deadbeefdeadbeefdeadbeefdeadbeef\x00"
        )
        # Library/ directory must be skipped entirely
        (self.root / "Library" / "Cached.asset").write_text(
            f"guid: {self.missing_guid}\n",
            encoding="utf-8",
        )
        self.workspace = Workspace(self.root)

    def test_resolve_find_missing_and_incremental_refresh(self):
        try:
            with patch.dict(os.environ, {"MCP_UNITY_INDEX_BACKEND": "python"}, clear=False):
                unity_index.reset_unity_index_backend_cache()
                idx = UnityProjectIndex(self.root)
                self.assertEqual(idx.backend, "python")

                rep1 = idx.refresh()
                self.assertEqual(rep1["indexed_assets"], 3)
                self.assertEqual(rep1["indexed_yaml_files"], 4)  # mat, prefab, unity, binary asset
                self.assertEqual(rep1["scanned_meta"], 3)
                self.assertEqual(rep1["scanned_yaml"], 4)

                # Second refresh with no disk changes scans 0 files
                rep2 = idx.refresh()
                self.assertEqual(rep2["scanned_meta"], 0)
                self.assertEqual(rep2["scanned_yaml"], 0)
                self.assertEqual(rep2["removed_files"], 0)

                # Resolve script, folder, built-in, unknown, and invalid GUIDs
                res_script = idx.resolve_guid(self.script_guid.upper(), auto_refresh=False)
                self.assertTrue(res_script["found"])
                self.assertEqual(res_script["path"], "Assets/Scripts/CarController.cs")
                self.assertEqual(res_script["kind"], "script")
                self.assertFalse(res_script["builtin"])

                res_folder = idx.resolve_guid(self.folder_guid, auto_refresh=False)
                self.assertTrue(res_folder["found"])
                self.assertEqual(res_folder["kind"], "folder")

                res_builtin = idx.resolve_guid(self.builtin_guid, auto_refresh=False)
                self.assertTrue(res_builtin["found"])
                self.assertTrue(res_builtin["builtin"])
                self.assertEqual(res_builtin["kind"], "builtin")
                self.assertEqual(res_builtin["path"], "Resources/unity_builtin_extra")

                res_unknown = idx.resolve_guid(self.missing_guid, auto_refresh=False)
                self.assertFalse(res_unknown["found"])
                self.assertTrue(res_unknown["valid_guid"])

                res_bad = idx.resolve_guid("not-a-guid", auto_refresh=False)
                self.assertFalse(res_bad["found"])
                self.assertFalse(res_bad["valid_guid"])

                # Find refs by full path, unique filename suffix, and GUID
                refs_by_path = idx.find_refs("Assets/Scripts/CarController.cs", auto_refresh=False)
                self.assertTrue(refs_by_path["found"])
                self.assertEqual(refs_by_path["total_refs"], 2)
                owners = {(r["source_path"], r["owner_name"]) for r in refs_by_path["refs"]}
                self.assertEqual(
                    owners,
                    {
                        ("Assets/Prefabs/PlayerCar.prefab", "PlayerCarRoot"),
                        ("Assets/Scenes/Main.unity", "TrafficCar"),
                    },
                )

                refs_by_suffix = idx.find_refs("CarController.cs", path_prefix="Assets/Prefabs", auto_refresh=False)
                self.assertTrue(refs_by_suffix["found"])
                self.assertEqual(refs_by_suffix["total_refs"], 1)
                self.assertEqual(refs_by_suffix["refs"][0]["source_path"], "Assets/Prefabs/PlayerCar.prefab")

                refs_mat = idx.find_refs(self.mat_guid, auto_refresh=False)
                self.assertTrue(refs_mat["found"])
                self.assertEqual(refs_mat["target"]["kind"], "material")
                self.assertEqual(refs_mat["total_refs"], 1)
                self.assertEqual(refs_mat["refs"][0]["owner_name"], "PlayerCarRoot")

                # Missing refs ignores built-ins, binary assets, and Library/
                miss_all = idx.missing_refs(auto_refresh=False)
                self.assertEqual(miss_all["total_missing"], 1)
                self.assertEqual(miss_all["unique_missing_guids"], 1)
                self.assertEqual(miss_all["missing"][0]["guid"], self.missing_guid)
                self.assertEqual(miss_all["missing"][0]["source_path"], "Assets/Prefabs/PlayerCar.prefab")
                self.assertEqual(miss_all["missing"][0]["owner_name"], "PlayerCarRoot")

                miss_scenes = idx.missing_refs(path_prefix="Assets/Scenes", auto_refresh=False)
                self.assertEqual(miss_scenes["total_missing"], 0)

                # Incremental update: deleting CarPaint.mat.meta turns its ref into a missing ref
                (self.root / "Assets" / "Materials" / "CarPaint.mat.meta").unlink()
                miss_after_del = idx.missing_refs(auto_refresh=True)
                self.assertEqual(miss_after_del["total_missing"], 2)
                self.assertEqual(miss_after_del["unique_missing_guids"], 2)

                # Incremental update: editing prefab removes missing ref
                prefab_path = self.root / "Assets" / "Prefabs" / "PlayerCar.prefab"
                time.sleep(0.02)
                prefab_path.write_text(
                    "%YAML 1.1\n--- !u!1 &100001\nGameObject:\n  m_Name: CleanCar\n",
                    encoding="utf-8",
                )
                miss_after_edit = idx.missing_refs(auto_refresh=True)
                self.assertEqual(miss_after_edit["total_missing"], 0)
        finally:
            unity_index.reset_unity_index_backend_cache()

    def test_code_mode_exposes_unity_index_functions_and_project_handles(self):
        script = f"""
apis = available_apis()
g = unity_resolve_guid("{self.script_guid}")
refs = unity_find_refs("Assets/Scripts/CarController.cs")
miss = unity_missing_refs(path="Assets/Prefabs")
proj = get_project("{self.root.name}")
p_refs = proj.unity_find_refs("{self.mat_guid}")
result = {{
    "unity_index": apis.get("unity_index"),
    "g": g,
    "refs": refs,
    "miss": miss,
    "p_refs": p_refs,
}}
"""
        res = run_query(self.workspace, script)["result"]
        self.assertIn(res["unity_index"]["backend"], ("rust", "python"))
        self.assertTrue(res["g"]["found"])
        self.assertEqual(res["g"]["path"], "Assets/Scripts/CarController.cs")
        self.assertEqual(res["refs"]["total_refs"], 2)
        self.assertEqual(res["miss"]["total_missing"], 1)
        self.assertEqual(res["p_refs"]["total_refs"], 1)

    def test_native_rust_backend_delegation_when_mocked_and_env_toggle(self):
        calls: list[tuple[str, tuple]] = []

        class _FakeRustIndex:
            def __init__(self, root: str):
                self.root = root
                calls.append(("init", (root,)))

            def refresh(self):
                calls.append(("refresh", ()))
                return {"backend": "rust", "indexed_assets": 1, "indexed_yaml_files": 1, "total_refs": 1}

            def resolve_guid(self, guid: str, auto_refresh: bool = True):
                calls.append(("resolve_guid", (guid, auto_refresh)))
                return {"backend": "rust", "found": True, "valid_guid": True, "guid": guid, "path": "Assets/A.cs"}

            def resolve_guids(self, guids: list[str], auto_refresh: bool = True):
                calls.append(("resolve_guids", (tuple(guids), auto_refresh)))
                return {
                    "backend": "rust",
                    "total": len(guids),
                    "found": len(guids),
                    "missing": 0,
                    "results": {
                        g: {"backend": "rust", "found": True, "valid_guid": True, "guid": g, "path": "Assets/A.cs"}
                        for g in guids
                    },
                }

            def find_refs(self, q: str, path_prefix: str = "", max_results: int = 100, auto_refresh: bool = True):
                calls.append(("find_refs", (q, path_prefix, max_results, auto_refresh)))
                return {"backend": "rust", "found": True, "total_refs": 1, "truncated": False, "refs": []}

            def missing_refs(self, path_prefix: str = "", max_results: int = 200, auto_refresh: bool = True):
                calls.append(("missing_refs", (path_prefix, max_results, auto_refresh)))
                return {"backend": "rust", "total_missing": 0, "unique_missing_guids": 0, "truncated": False, "missing": []}

            def stats(self):
                return {"backend": "rust", "root": self.root, "indexed_assets": 1, "indexed_yaml_files": 1, "total_refs": 1}

        class _FakeMod:
            __version__ = "0.3.0"
            UnityIndex = _FakeRustIndex

        legacy_calls: list[tuple[str, tuple]] = []

        class _FakeLegacyRustIndex:
            def __init__(self, root: str):
                self.root = root

            def refresh(self):
                legacy_calls.append(("refresh", ()))
                return {"backend": "rust", "indexed_assets": 1, "indexed_yaml_files": 1, "total_refs": 1}

            def resolve_guid(self, guid: str, auto_refresh: bool = True):
                legacy_calls.append(("resolve_guid", (guid, auto_refresh)))
                return {"backend": "rust", "found": True, "valid_guid": True, "guid": guid, "path": "Assets/A.cs"}

        class _FakeLegacyMod:
            __version__ = "0.2.0"
            UnityIndex = _FakeLegacyRustIndex

        try:
            with patch.object(unity_index, "_get_native_fastcore", return_value=(_FakeMod, "0.3.0")):
                info = unity_index.unity_index_backend_info()
                self.assertEqual(info["backend"], "rust")
                self.assertTrue(info["rust_available"])
                self.assertTrue(info["native_batch_resolve"])
                self.assertEqual(info["version"], "0.3.0")

                idx = UnityProjectIndex(self.root)
                self.assertEqual(idx.backend, "rust")
                self.assertEqual(idx.resolve_guid(self.script_guid)["backend"], "rust")
                batch_res = idx.resolve_guids([self.script_guid, self.mat_guid])
                self.assertEqual(batch_res["backend"], "rust")
                self.assertEqual(batch_res["total"], 2)
                self.assertEqual(idx.find_refs(self.script_guid, path_prefix="Assets")["backend"], "rust")
                self.assertEqual(idx.missing_refs(path_prefix="Assets")["backend"], "rust")
                self.assertEqual(
                    [c[0] for c in calls],
                    ["init", "resolve_guid", "resolve_guids", "find_refs", "missing_refs"],
                )

            with patch.object(unity_index, "_get_native_fastcore", return_value=(_FakeLegacyMod, "0.2.0")):
                info_old = unity_index.unity_index_backend_info()
                self.assertFalse(info_old["native_batch_resolve"])
                idx_old = UnityProjectIndex(self.root)
                fb_res = idx_old.resolve_guids([self.script_guid, self.mat_guid, self.script_guid])
                self.assertEqual(fb_res["total"], 2)
                self.assertEqual(fb_res["found"], 2)
                self.assertEqual(
                    legacy_calls,
                    [
                        ("refresh", ()),
                        ("resolve_guid", (self.script_guid, False)),
                        ("resolve_guid", (self.mat_guid, False)),
                    ],
                )

            with patch.dict(os.environ, {"MCP_UNITY_INDEX_BACKEND": "python"}, clear=False):
                unity_index.reset_unity_index_backend_cache()
                info_py = unity_index.unity_index_backend_info()
                self.assertEqual(info_py["backend"], "python")
                self.assertEqual(info_py["mode"], "python")
                self.assertFalse(info_py["rust_available"])
        finally:
            unity_index.reset_unity_index_backend_cache()

    def test_resolve_guids_batches_lookups_in_single_refresh(self):
        idx = UnityProjectIndex(self.root)
        missing_guid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        res = idx.resolve_guids([self.script_guid, missing_guid, self.script_guid, "not-a-guid"])
        self.assertEqual(res["total"], 3)
        self.assertEqual(res["found"], 1)
        self.assertEqual(res["missing"], 2)
        self.assertTrue(res["results"][self.script_guid]["found"])
        self.assertFalse(res["results"][missing_guid]["found"])
        self.assertFalse(res["results"]["not-a-guid"]["valid_guid"])

    def test_duplicate_guid_deletion_preserves_live_asset_and_cyrillic_paths(self):
        shared_guid = "22222222333333334444444455555555"
        cyr_dir = self.root / "Assets" / "Машины"
        dup_dir = self.root / "Assets" / "Копии"
        cyr_dir.mkdir(parents=True, exist_ok=True)
        dup_dir.mkdir(parents=True, exist_ok=True)
        (cyr_dir / "Авто.cs").write_text("public class Auto {}\n", encoding="utf-8")
        (cyr_dir / "Авто.cs.meta").write_text(f"fileFormatVersion: 2\nguid: {shared_guid}\n", encoding="utf-8")
        (dup_dir / "АвтоДубль.cs").write_text("public class AutoDup {}\n", encoding="utf-8")
        dup_meta = dup_dir / "АвтоДубль.cs.meta"
        dup_meta.write_text(f"fileFormatVersion: 2\nguid: {shared_guid}\n", encoding="utf-8")
        (cyr_dir / "Гараж.prefab").write_text(
            "%YAML 1.1\n--- !u!114 &1\nMonoBehaviour:\n"
            f"  m_Script: {{fileID: 11500000, guid: {shared_guid}, type: 3}}\n",
            encoding="utf-8",
        )
        try:
            with patch.dict(os.environ, {"MCP_UNITY_INDEX_BACKEND": "python"}, clear=False):
                unity_index.reset_unity_index_backend_cache()
                idx = UnityProjectIndex(self.root)
                idx.refresh()
                # Case-insensitive Cyrillic path lookup and prefix filtering
                refs = idx.find_refs("assets/машины/авто.cs", path_prefix="assets/машины", auto_refresh=False)
                self.assertTrue(refs["found"])
                self.assertEqual(refs["total_refs"], 1)
                # Delete duplicate .meta -> live asset must remain resolved with 0 missing_refs
                dup_meta.unlink()
                res_after = idx.resolve_guid(shared_guid, auto_refresh=True)
                self.assertTrue(res_after["found"])
                self.assertEqual(res_after["path"], "Assets/Машины/Авто.cs")
                miss = idx.missing_refs(path_prefix="assets/машины", auto_refresh=False)
                self.assertEqual(miss["total_missing"], 0)
        finally:
            unity_index.reset_unity_index_backend_cache()


if __name__ == "__main__":
    unittest.main()
