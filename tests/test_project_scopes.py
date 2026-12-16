import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from project_scopes import (
    ProjectScope,
    ProjectScopeStore,
    inspect_project_scope_options,
    normalize_excluded_dirs,
    normalize_rel_path,
    normalize_unity_scenes,
    scope_root_key,
)
from server import client_configuration, create_server
import unity_index
from workspace import Workspace, WorkspaceError, reset_ripgrep_cache, search_backend_info

if os.name == "nt":
    from launcher_server import LauncherApp, LauncherHTTPServer
    from manager_service import Listener, Manager, Settings, Status


def _extract_mcp_result(raw):
    if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[1], dict):
        return raw[1]
    if isinstance(raw, list) and raw:
        first = raw[0]
        text = getattr(first, "text", None)
        if isinstance(text, str):
            return json.loads(text)
    if isinstance(raw, dict):
        return raw
    raise AssertionError(f"Unexpected MCP call_tool return shape: {type(raw)!r}")


def _build_unity_fixture(base: Path) -> dict:
    root = base / "LesorubFixture"
    (root / "ProjectSettings").mkdir(parents=True)
    (root / "Library").mkdir(parents=True)
    (root / "Assets" / "Scenes").mkdir(parents=True)
    (root / "Assets" / "0CarObby" / "Scripts").mkdir(parents=True)
    (root / "Assets" / "0CarObby" / "Prefabs").mkdir(parents=True)
    (root / "Assets" / "0Mine" / "Prefabs").mkdir(parents=True)
    (root / "Assets" / "AssetPack" / "Demo" / "Nested").mkdir(parents=True)

    script_guid = "11111111222222223333333344444444"
    missing_car_guid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    missing_old_guid = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    missing_mine_guid = "cccccccccccccccccccccccccccccccc"

    (root / "Assets" / "0CarObby" / "Scripts" / "CarController.cs").write_text(
        "// MARKER_TOKEN active car script\npublic class CarController {}\n",
        encoding="utf-8",
    )
    (root / "Assets" / "0CarObby" / "Scripts" / "CarController.cs.meta").write_text(
        f"fileFormatVersion: 2\nguid: {script_guid}\n",
        encoding="utf-8",
    )
    (root / "Assets" / "0CarObby" / "Prefabs" / "Car.prefab").write_text(
        "%YAML 1.1\n"
        "--- !u!1 &10001\n"
        "GameObject:\n"
        "  m_Name: ActiveCarPrefab\n"
        "--- !u!114 &10002\n"
        "MonoBehaviour:\n"
        "  m_GameObject: {fileID: 10001}\n"
        f"  m_Script: {{fileID: 11500000, guid: {script_guid}, type: 3}}\n",
        encoding="utf-8",
    )
    (root / "Assets" / "Scenes" / "CarObby.unity").write_text(
        "%YAML 1.1\n"
        "--- !u!1 &20001\n"
        "GameObject:\n"
        "  m_Name: MARKER_TOKEN_CarObby\n"
        "--- !u!114 &20002\n"
        "MonoBehaviour:\n"
        "  m_GameObject: {fileID: 20001}\n"
        f"  m_Script: {{fileID: 11500000, guid: {script_guid}, type: 3}}\n"
        f"  m_Missing: {{fileID: 11500000, guid: {missing_car_guid}, type: 3}}\n",
        encoding="utf-8",
    )
    (root / "Assets" / "Scenes" / "CarObby.unity.meta").write_text(
        "fileFormatVersion: 2\nguid: 10101010101010101010101010101010\n",
        encoding="utf-8",
    )
    (root / "Assets" / "Scenes" / "2LEVELScene.unity").write_text(
        "%YAML 1.1\n"
        "--- !u!1 &30001\n"
        "GameObject:\n"
        "  m_Name: MARKER_TOKEN_OldLevel\n"
        "--- !u!114 &30002\n"
        "MonoBehaviour:\n"
        "  m_GameObject: {fileID: 30001}\n"
        f"  m_Script: {{fileID: 11500000, guid: {script_guid}, type: 3}}\n"
        f"  m_Missing: {{fileID: 11500000, guid: {missing_old_guid}, type: 3}}\n",
        encoding="utf-8",
    )
    (root / "Assets" / "Scenes" / "2LEVELScene.unity.meta").write_text(
        "fileFormatVersion: 2\nguid: 20202020202020202020202020202020\n",
        encoding="utf-8",
    )
    (root / "Assets" / "0Mine" / "MineWorker.cs").write_text(
        "// MARKER_TOKEN old mine script\npublic class MineWorker {}\n",
        encoding="utf-8",
    )
    (root / "Assets" / "0Mine" / "Prefabs" / "MineCart.prefab").write_text(
        "%YAML 1.1\n"
        "--- !u!1 &40001\n"
        "GameObject:\n"
        "  m_Name: MARKER_TOKEN_MineCart\n"
        "--- !u!114 &40002\n"
        "MonoBehaviour:\n"
        "  m_GameObject: {fileID: 40001}\n"
        f"  m_Script: {{fileID: 11500000, guid: {script_guid}, type: 3}}\n"
        f"  m_Missing: {{fileID: 11500000, guid: {missing_mine_guid}, type: 3}}\n",
        encoding="utf-8",
    )
    (root / "Assets" / "AssetPack" / "Demo" / "DemoScene.unity").write_text(
        "%YAML 1.1\n--- !u!1 &50001\nGameObject:\n  m_Name: MARKER_TOKEN_Demo\n",
        encoding="utf-8",
    )
    (root / "Assets" / "AssetPack" / "Demo" / "Nested" / "DemoHelper.cs").write_text(
        "// MARKER_TOKEN demo helper\n",
        encoding="utf-8",
    )
    (root / "Library" / "Noise.cs").write_text("// MARKER_TOKEN library\n", encoding="utf-8")

    return {
        "root": root,
        "script_guid": script_guid,
        "missing_car_guid": missing_car_guid,
        "missing_old_guid": missing_old_guid,
        "missing_mine_guid": missing_mine_guid,
    }


class ProjectScopeUnitTests(unittest.TestCase):
    def test_normalization_rejects_traversal_and_deduplicates(self):
        self.assertEqual(normalize_rel_path("./Assets\\Scenes/CarObby.unity/"), "Assets/Scenes/CarObby.unity")
        self.assertIsNone(normalize_rel_path("../secret"))
        self.assertIsNone(normalize_rel_path("C:/Windows/System32"))
        self.assertIsNone(normalize_rel_path(""))

        scenes = normalize_unity_scenes([
            "Assets/Scenes/CarObby.unity",
            "assets\\scenes\\carobby.unity",
            "Assets/Scripts/NotAScene.cs",
            "../Evil.unity",
        ])
        self.assertEqual(scenes, ("Assets/Scenes/CarObby.unity",))

        dirs = normalize_excluded_dirs(["Assets/0Mine/", "assets\\0mine", "../bad", "Assets/TeoGames"])
        self.assertEqual(dirs, ("Assets/0Mine", "Assets/TeoGames"))

    def test_scope_matching_and_store_hot_reload(self):
        scope = ProjectScope(
            unity_scenes=("Assets/Scenes/CarObby.unity",),
            excluded_dirs=("Assets/0Mine",),
        )
        self.assertFalse(scope.is_empty)
        self.assertTrue(scope.is_dir_excluded("assets/0mine"))
        self.assertTrue(scope.is_dir_excluded("assets/0mine/prefabs"))
        self.assertFalse(scope.is_dir_excluded("assets/0mine2"))
        self.assertTrue(scope.has_excluded_descendant("assets"))
        self.assertFalse(scope.has_excluded_descendant("assets/0carobby"))

        self.assertFalse(scope.is_file_excluded("assets/scenes/carobby.unity"))
        self.assertFalse(scope.is_file_excluded("assets/scenes/carobby.unity.meta"))
        self.assertTrue(scope.is_file_excluded("assets/scenes/2levelscene.unity"))
        self.assertTrue(scope.is_file_excluded("assets/scenes/2levelscene.unity.meta"))
        self.assertTrue(scope.is_file_excluded("assets/0mine/mineworker.cs"))
        self.assertFalse(scope.is_file_excluded("assets/0carobby/scripts/carcontroller.cs"))
        self.assertEqual(
            scope.describe_fields(),
            {
                "unity_scenes": ["Assets/Scenes/CarObby.unity"],
                "excluded_dirs": ["Assets/0Mine"],
            },
        )

        with TemporaryDirectory(prefix="scope-store-") as tmp:
            store_path = Path(tmp) / "project_scopes.json"
            proj = Path(tmp) / "MyUnityGame"
            proj.mkdir()

            writer = ProjectScopeStore(store_path)
            reader = ProjectScopeStore(store_path)
            self.assertTrue(reader.get(proj).is_empty)

            writer.set_scope(
                proj,
                unity_scenes=["Assets/Scenes/CarObby.unity"],
                excluded_dirs=["Assets/0Mine"],
            )
            # Hot reload in separate store instance without recreating reader
            loaded = reader.get(proj)
            self.assertEqual(loaded.unity_scenes, ("Assets/Scenes/CarObby.unity",))
            self.assertEqual(loaded.excluded_dirs, ("Assets/0Mine",))

            # Clear removes project entry and hot reloads back to empty
            writer.clear_scope(proj)
            self.assertTrue(reader.get(proj).is_empty)
            self.assertEqual(reader.all_scopes(), {})

            # Corrupt JSON degrades gracefully without crashing
            store_path.write_text("{not valid json", encoding="utf-8")
            self.assertTrue(reader.get(proj).is_empty)

    def test_inspect_project_scope_options_unity_and_non_unity(self):
        with TemporaryDirectory(prefix="scope-inspect-") as tmp:
            base = Path(tmp)
            fx = _build_unity_fixture(base)
            root = fx["root"]

            info = inspect_project_scope_options(root)
            self.assertTrue(info["is_unity"])
            self.assertEqual(info["browse_base"], "Assets")
            scene_paths = [s["path"] for s in info["scenes"]]
            self.assertEqual(
                scene_paths,
                [
                    "Assets/Scenes/2LEVELScene.unity",
                    "Assets/Scenes/CarObby.unity",
                    "Assets/AssetPack/Demo/DemoScene.unity",
                ],
            )
            self.assertTrue(info["scenes"][0]["in_scenes_dir"])
            self.assertFalse(info["scenes"][0]["is_demo"])
            self.assertTrue(info["scenes"][2]["is_demo"])

            folders_by_name = {f["name"]: f for f in info["folders"]}
            self.assertNotIn("Library", folders_by_name)
            self.assertEqual(folders_by_name["0CarObby"]["cs_count"], 1)
            self.assertEqual(folders_by_name["0CarObby"]["prefab_count"], 1)
            self.assertTrue(folders_by_name["0CarObby"]["has_subdirs"])
            self.assertEqual(folders_by_name["0Mine"]["cs_count"], 1)
            self.assertEqual(folders_by_name["0Mine"]["prefab_count"], 1)
            self.assertTrue(folders_by_name["AssetPack"]["is_demo_like"])

            # Drill down into subfolder
            sub = inspect_project_scope_options(root, subpath="Assets/0Mine")
            self.assertEqual(sub["browse_base"], "Assets/0Mine")
            self.assertEqual([f["path"] for f in sub["folders"]], ["Assets/0Mine/Prefabs"])
            with self.assertRaises(ValueError):
                inspect_project_scope_options(root, subpath="../outside")

            # Non-Unity project
            plain = base / "PlainPython"
            (plain / "src" / "sub").mkdir(parents=True)
            (plain / "docs").mkdir()
            (plain / "src" / "app.py").write_text("print(1)\n", encoding="utf-8")
            plain_info = inspect_project_scope_options(plain)
            self.assertFalse(plain_info["is_unity"])
            self.assertEqual(plain_info["browse_base"], "")
            self.assertEqual(plain_info["scenes"], [])
            self.assertEqual([f["path"] for f in plain_info["folders"]], ["docs", "src"])


class WorkspaceAndServerScopeTests(unittest.TestCase):
    def _assert_search_scoped(self, ws: Workspace, backend_mode: str):
        with patch.dict(os.environ, {"MCP_SEARCH_BACKEND": backend_mode}, clear=False):
            reset_ripgrep_cache()
            res = ws.search_text("Assets", "MARKER_TOKEN", "*", 50)
            matched = sorted({m["path"] for m in res["matches"]})
            self.assertEqual(
                matched,
                [
                    "Assets/0CarObby/Scripts/CarController.cs",
                    "Assets/Scenes/CarObby.unity",
                ],
                f"Unexpected matches under backend={backend_mode}: {matched}",
            )
            self.assertTrue(res.get("scope_applied"))

            for path in ("Assets/0Mine", "Assets/0Mine/MineWorker.cs"):
                with self.assertRaisesRegex(WorkspaceError, "скрытой папке"):
                    ws.search_text(path, "MARKER_TOKEN", "*", 50)

            # Explicit direct file search still works on excluded scene
            direct = ws.search_text("Assets/Scenes/2LEVELScene.unity", "MARKER_TOKEN", "*", 10)
            self.assertEqual(len(direct["matches"]), 1)
            self.assertEqual(direct["matches"][0]["path"], "Assets/Scenes/2LEVELScene.unity")

    def _assert_unity_index_scoped(self, ws: Workspace, fx: dict, backend_mode: str):
        with patch.dict(os.environ, {"MCP_UNITY_INDEX_BACKEND": backend_mode}, clear=False):
            unity_index.reset_unity_index_backend_cache()
            # Reset cached index so requested backend is instantiated
            ws._unity_index = None
            idx = ws._get_unity_index()
            if backend_mode == "rust" and idx.backend != "rust":
                return

            refs = ws.unity_find_refs(fx["script_guid"])
            ref_sources = sorted({r["source_path"] for r in refs["refs"]})
            self.assertEqual(
                ref_sources,
                [
                    "Assets/0CarObby/Prefabs/Car.prefab",
                    "Assets/Scenes/CarObby.unity",
                ],
                f"Unexpected find_refs under {backend_mode}: {ref_sources}",
            )
            self.assertTrue(refs.get("scope_applied"))

            missing = ws.unity_missing_refs()
            missing_guids = {m["guid"] for m in missing["missing"]}
            self.assertEqual(missing_guids, {fx["missing_car_guid"]})
            self.assertTrue(missing.get("scope_applied"))

            # Explicit file path still inspects non-selected scene on demand
            direct_missing = ws.unity_missing_refs(path="Assets/Scenes/2LEVELScene.unity")
            self.assertEqual({m["guid"] for m in direct_missing["missing"]}, {fx["missing_old_guid"]})

    def test_workspace_hot_reloads_scope_across_list_walk_search_and_unity_index(self):
        try:
            with TemporaryDirectory(prefix="ws-scope-") as tmp:
                base = Path(tmp)
                fx = _build_unity_fixture(base)
                root = fx["root"]
                store = ProjectScopeStore(base / "project_scopes.json")
                ws = Workspace(root, scope_provider=store.get)

                # Unscoped baseline sees all scenes and folders
                all_scenes = ws.walk_files("Assets", "*.unity")
                self.assertEqual(len(all_scenes), 3)

                # Apply scope dynamically (no new Workspace instance)
                store.set_scope(
                    root,
                    unity_scenes=["Assets/Scenes/CarObby.unity"],
                    excluded_dirs=["Assets/0Mine", "Assets/AssetPack"],
                )

                # walk_files hides unselected scenes, their .meta, and excluded dirs
                scoped_walk = ws.walk_files("Assets")
                self.assertIn("Assets/Scenes/CarObby.unity", scoped_walk)
                self.assertIn("Assets/Scenes/CarObby.unity.meta", scoped_walk)
                self.assertIn("Assets/0CarObby/Scripts/CarController.cs", scoped_walk)
                self.assertNotIn("Assets/Scenes/2LEVELScene.unity", scoped_walk)
                self.assertNotIn("Assets/Scenes/2LEVELScene.unity.meta", scoped_walk)
                self.assertNotIn("Assets/0Mine/MineWorker.cs", scoped_walk)
                self.assertNotIn("Assets/AssetPack/Demo/DemoScene.unity", scoped_walk)
                with self.assertRaisesRegex(WorkspaceError, "скрытой папке"):
                    ws.walk_files("Assets/0Mine")

                # list_files hides excluded dir and unselected scenes
                listed = ws.list_files("Assets", 0, depth=2, page_size=100)
                listed_paths = {e["path"] for e in listed["entries"]}
                self.assertTrue(listed.get("scope_applied"))
                self.assertIn("Assets/0CarObby", listed_paths)
                self.assertIn("Assets/Scenes/CarObby.unity", listed_paths)
                self.assertNotIn("Assets/0Mine", listed_paths)
                self.assertNotIn("Assets/AssetPack", listed_paths)
                self.assertNotIn("Assets/Scenes/2LEVELScene.unity", listed_paths)
                self.assertNotIn("Assets/Scenes/2LEVELScene.unity.meta", listed_paths)
                with self.assertRaisesRegex(WorkspaceError, "скрытой папке"):
                    ws.list_files("Assets/0Mine", 0, depth=1)

                # Scene selection is a discovery filter, folder exclusion is a denial.
                read_old = ws.read("Assets/Scenes/2LEVELScene.unity", 1, 20)
                self.assertIn("MARKER_TOKEN_OldLevel", read_old["text"])
                with self.assertRaisesRegex(WorkspaceError, "скрытой папке"):
                    ws.read("Assets/0Mine/MineWorker.cs", 1, 20)

                # Search filtering on Python, Rust (if available), and ripgrep (if available)
                self._assert_search_scoped(ws, "python")
                info = search_backend_info()
                if info.get("rust_available"):
                    self._assert_search_scoped(ws, "rust")
                if info.get("rg_available"):
                    self._assert_search_scoped(ws, "ripgrep")

                # Unity GUID index filtering on Python and Rust (if available)
                self._assert_unity_index_scoped(ws, fx, "python")
                if unity_index.unity_index_backend_info().get("rust_available"):
                    self._assert_unity_index_scoped(ws, fx, "rust")

                # Clearing scope restores everything immediately
                store.clear_scope(root)
                self.assertEqual(len(ws.walk_files("Assets", "*.unity")), 3)
        finally:
            reset_ripgrep_cache()
            unity_index.reset_unity_index_backend_cache()

    def test_hidden_paths_cover_cached_reads_previews_and_both_ends_of_moves(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Private").mkdir()
            path = "Private/secret.py"
            (root / path).write_text("def secret(): return 1\n", encoding="utf-8")
            (root / "public.txt").write_text("public", encoding="utf-8")
            ws = Workspace(root)
            sha = ws.file_outline_with_bytes(path)[0]["sha256"]
            pending = ws.prepare_edit(path, sha, "return 1", "return 2")
            ws.set_scope(ProjectScope(excluded_dirs=["private", "Future/Hidden"]))
            self.assertFalse(ws.exists(path))
            self.assertFalse(ws.exists("Private", kind="dir"))
            for operation in (
                lambda: ws.read(r"PRIVATE\secret.py", 1, 1),
                lambda: ws.read_version_with_bytes(path),
                lambda: ws.file_info_with_bytes(path),
                lambda: ws.file_outline_with_bytes(path),
                lambda: ws.read_symbol_with_bytes(path, "secret"),
                lambda: ws.read_image("Private/nonexistent.png"),
                lambda: ws.prepare_edit(path, sha, "return 1", "return 2"),
                lambda: ws.apply(pending),
                lambda: ws.create_directory("Private/new"),
                lambda: ws.preview_create_file("Private/new.py", ""),
                lambda: ws.create_file("Future/Hidden/sub/new.py", ""),
                lambda: ws.move_file(path, "moved.py"),
                lambda: ws.move_file("public.txt", "Private/new.txt"),
                lambda: ws.preview_delete_file(path),
                lambda: ws.delete_file(path),
            ):
                with self.subTest(operation=operation.__code__.co_firstlineno):
                    with self.assertRaisesRegex(WorkspaceError, "скрытой папке"):
                        operation()
            self.assertFalse((root / "Future").exists())
            self.assertTrue(ws.exists("public.txt"))
            ws.create_file("Private2/visible.py", "ok")
            ws.set_scope(None)
            self.assertEqual(ws.read(path, 1, 1)["sha256"], sha)

    def test_hidden_assets_not_returned_by_guid_suffix_or_explicit_reference_queries(self):
        with TemporaryDirectory() as tmp:
            fx = _build_unity_fixture(Path(tmp))
            root = fx["root"]
            hidden = "Assets/0Mine/MineWorker.cs"
            guid = "a1" * 16
            (root / (hidden + ".meta")).write_text(f"guid: {guid}\n", encoding="utf-8")
            for backend in ("python", "rust"):
                with self.subTest(backend=backend), patch.dict(os.environ, {"MCP_UNITY_INDEX_BACKEND": backend}):
                    unity_index.reset_unity_index_backend_cache()
                    self.addCleanup(unity_index.reset_unity_index_backend_cache)
                    ws = Workspace(root)
                    self.assertTrue(ws.unity_resolve_guid(guid)["found"])
                    ws.set_scope(ProjectScope(excluded_dirs=["Assets/0Mine"]))
                    self.assertFalse(ws.unity_resolve_guid(guid)["found"])
                    batch = ws.unity_resolve_guids([guid, fx["script_guid"]])
                    self.assertEqual((batch["found"], batch["missing"]), (1, 1))
                    self.assertNotIn("0Mine", json.dumps(batch))
                    for query in (guid, "MineWorker.cs"):
                        refs = ws.unity_find_refs(query)
                        self.assertFalse(refs["found"])
                        self.assertIsNone(refs["target"])
                    with self.assertRaises(WorkspaceError):
                        ws.unity_find_refs(hidden)
                    source = "./Assets/0Mine/Prefabs/MineCart.prefab"
                    with self.assertRaises(WorkspaceError):
                        ws.unity_find_refs(fx["script_guid"], path=source)
                    with self.assertRaises(WorkspaceError):
                        ws.unity_missing_refs(path=source)
                    ws.set_scope(None)
                    self.assertTrue(ws.unity_resolve_guid(guid, auto_refresh=False)["found"])

    def test_mcp_server_workspace_info_and_run_code_hot_reload_scopes(self):
        with TemporaryDirectory(prefix="srv-scope-") as tmp:
            base = Path(tmp)
            fx = _build_unity_fixture(base)
            root = fx["root"]
            scopes_file = base / "project_scopes.json"

            cfg = client_configuration(Workspace(root), "claude-code", scopes_path=scopes_file)
            args = cfg["mcpServers"]["project-files"]["args"]
            self.assertIn("--scopes-file", args)
            self.assertEqual(args[args.index("--scopes-file") + 1], str(scopes_file))

            async def verify():
                server = create_server(
                    Workspace(root),
                    code_mode_only=True,
                    read_only=True,
                    scopes_path=scopes_file,
                )
                info0 = _extract_mcp_result(await server.call_tool("workspace_info", {}))
                self.assertNotIn("unity_scenes", info0["projects"][0])
                self.assertNotIn("excluded_dirs", info0["projects"][0])

                # External update (e.g. from launcher UI) applies immediately without restarting server
                ProjectScopeStore(scopes_file).set_scope(
                    root,
                    unity_scenes=["Assets/Scenes/CarObby.unity"],
                    excluded_dirs=["Assets/0Mine", "Assets/AssetPack"],
                )

                info1 = _extract_mcp_result(await server.call_tool("workspace_info", {}))
                proj = info1["projects"][0]
                self.assertEqual(proj["unity_scenes"], ["Assets/Scenes/CarObby.unity"])
                self.assertEqual(proj["excluded_dirs"], ["Assets/0Mine", "Assets/AssetPack"])

                code_res = _extract_mcp_result(
                    await server.call_tool(
                        "run_code",
                        {
                            "code": (
                                "result = {"
                                "'projects': list_projects(), "
                                "'scenes': walk_files('Assets', '*.unity'), "
                                "'cs': walk_files('Assets', '*.cs')"
                                "}"
                            )
                        },
                    )
                )
                payload = code_res["result"]
                self.assertEqual(payload["projects"][0]["unity_scenes"], ["Assets/Scenes/CarObby.unity"])
                self.assertEqual(payload["scenes"], ["Assets/Scenes/CarObby.unity"])
                self.assertEqual(payload["cs"], ["Assets/0CarObby/Scripts/CarController.cs"])
                from mcp.server.fastmcp.exceptions import ToolError
                hidden = "Assets/0Mine/MineWorker.cs"
                with self.assertRaisesRegex(ToolError, "скрытой папке"):
                    await server.call_tool("run_code", {"code": f"read_text({hidden!r})"})
                ProjectScopeStore(scopes_file).clear_scope(root)
                raw = await server.call_tool("run_code", {"code": f"read_text({hidden!r})"})
                self.assertIn("MineWorker", _extract_mcp_result(raw)["result"])

            asyncio.run(verify())


@unittest.skipUnless(os.name == "nt", "Windows Manager and LauncherApp required")
class ManagerAndLauncherScopeTests(unittest.TestCase):
    def test_manager_start_passes_scopes_file_and_listener_settings_parses_it(self):
        with TemporaryDirectory(prefix="mgr-scopes-") as base:
            profile = Path(base) / "profile"
            proj = Path(base) / "UnityProj"
            proj.mkdir()
            manager = Manager(profile=profile, port=8765)
            target = Settings((str(proj.resolve()),), "https://pc.example/mcp", False, "", True, False)

            fake_proc = MagicMock()
            fake_proc.pid = 7170
            fake_proc.poll.return_value = None
            expected_listener = Listener(7170, 1000, "20261209", target, manager.auth_file(target.url))

            with (
                patch.object(manager, "listener", side_effect=[None, expected_listener]),
                patch.object(manager, "healthy", return_value=True),
                patch("manager_service.subprocess.Popen", return_value=fake_proc) as popen,
            ):
                manager.start(target)

            args = popen.call_args.args[0]
            self.assertIn("--scopes-file", args)
            self.assertEqual(args[args.index("--scopes-file") + 1], str(manager.scopes_path))

            cmd_line = " ".join(f'"{a}"' if " " in str(a) else str(a) for a in args)
            with patch("manager_service.win32api.CommandLineToArgv", return_value=[str(a) for a in args]):
                parsed, _ = manager._listener_settings(cmd_line)
            self.assertEqual(parsed, target)

    def test_launcher_http_scope_inspect_save_and_state(self):
        with TemporaryDirectory(prefix="launcher-scope-") as tmp:
            base = Path(tmp)
            profile = base / "profile"
            fx = _build_unity_fixture(base)
            root = fx["root"]
            unknown = base / "UnknownDir"
            unknown.mkdir()

            manager = Manager(profile=profile)
            active_listener = None

            def fake_status(_settings):
                active = active_listener.settings if active_listener else None
                return Status(listener=active_listener, ready=active is not None, funnel=True, paired=False)

            with (
                patch.object(manager, "discover_url", return_value="https://pc.example/mcp"),
                patch.object(manager, "listener", side_effect=lambda: active_listener),
                patch.object(manager, "status", side_effect=fake_status),
            ):
                app = LauncherApp(manager, open_local_callback=lambda _p: None)
                server = LauncherHTTPServer(app, host="127.0.0.1", port=0)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    def req(path, method="GET", body=None):
                        url = server.url.rstrip("/") + path
                        headers = {"X-Panel-Token": app.token}
                        data = None
                        if body is not None:
                            data = json.dumps(body).encode("utf-8")
                            headers["Content-Type"] = "application/json"
                        r = Request(url, data=data, headers=headers, method=method)
                        try:
                            with urlopen(r, timeout=3) as resp:
                                raw = resp.read()
                                ctype = resp.headers.get("Content-Type", "")
                                parsed = json.loads(raw.decode("utf-8")) if "application/json" in ctype else raw.decode("utf-8")
                                return resp.status, parsed
                        except HTTPError as err:
                            raw = err.read()
                            return err.code, json.loads(raw.decode("utf-8")) if raw else {}

                    # UI HTML exposes scope modal markup
                    code, html = req("/")
                    self.assertEqual(code, 200)
                    self.assertIn('id="scopeModal"', html)

                    # Add Unity project to draft
                    code, _ = req("/api/folders/add", method="POST", body={"path": str(root)})
                    self.assertEqual(code, 200)

                    # Inspect known Unity project
                    code, inspected = req("/api/scope/inspect", method="POST", body={"root": str(root)})
                    self.assertEqual(code, 200)
                    self.assertTrue(inspected["is_unity"])
                    self.assertEqual(len(inspected["scenes"]), 3)
                    self.assertEqual(inspected["current"], {"unity_scenes": [], "excluded_dirs": []})

                    # Reject unknown directory outside draft/history
                    code, err = req("/api/scope/inspect", method="POST", body={"root": str(unknown)})
                    self.assertEqual(code, 400)
                    self.assertIn("error", err)

                    # Save scope and verify immediate persistence + state reflection
                    code, saved = req(
                        "/api/scope/save",
                        method="POST",
                        body={
                            "root": str(root),
                            "unity_scenes": ["Assets/Scenes/CarObby.unity"],
                            "excluded_dirs": ["Assets/0Mine"],
                        },
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(
                        saved["scope"],
                        {
                            "unity_scenes": ["Assets/Scenes/CarObby.unity"],
                            "excluded_dirs": ["Assets/0Mine"],
                        },
                    )
                    rk = scope_root_key(root.resolve())
                    self.assertEqual(
                        saved["state"]["scopes"][rk]["unity_scenes"],
                        ["Assets/Scenes/CarObby.unity"],
                    )
                    self.assertEqual(
                        saved["state"]["scopes"][rk]["excluded_dirs"],
                        ["Assets/0Mine"],
                    )

                    # Verify file written on disk for MCP server hot reload
                    reloaded = ProjectScopeStore(manager.scopes_path).get(root)
                    self.assertEqual(reloaded.unity_scenes, ("Assets/Scenes/CarObby.unity",))
                    self.assertEqual(reloaded.excluded_dirs, ("Assets/0Mine",))

                    # Clear scope back to empty
                    code, cleared = req(
                        "/api/scope/save",
                        method="POST",
                        body={"root": str(root), "unity_scenes": [], "excluded_dirs": []},
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(cleared["scope"], {"unity_scenes": [], "excluded_dirs": []})
                    self.assertEqual(cleared["state"]["scopes"][rk]["unity_scenes"], [])
                    self.assertEqual(cleared["state"]["scopes"][rk]["excluded_dirs"], [])
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
