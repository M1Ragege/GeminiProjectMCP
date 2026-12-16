import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from activity_log import classify_error
import code_mode
from code_mode import SandboxError, run_query
import workspace
from workspace import Workspace, WorkspaceError


class WorkspaceSearchTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="project-files-code-mode-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "workspace"
        (self.root / "src" / "sub").mkdir(parents=True)
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text("secret = true\n", encoding="utf-8")
        (self.root / "src" / "alpha.py").write_text(
            "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
            encoding="utf-8",
        )
        (self.root / "src" / "sub" / "beta.py").write_text(
            "def helper(x):\n    return x * 2\n",
            encoding="utf-8",
        )
        (self.root / "data.json").write_text('{"items": [10, 20, 30], "ok": true}\n', encoding="utf-8")
        self.outside = self.root.parent / "secret.txt"
        self.outside.write_text("top-secret\n", encoding="utf-8")
        self.workspace = Workspace(self.root)

    def test_search_text_uses_dedicated_search_bytes_budget_and_soft_cutoff(self):
        (self.root / "a_small.txt").write_text("needle in small\n", encoding="utf-8")
        (self.root / "z_big.txt").write_text("needle\n" + ("x" * 10_000), encoding="utf-8")
        reply = run_query(self.workspace, 'search_text("needle", glob="*.txt")')
        self.assertGreaterEqual(reply["stats"]["search_bytes"], 10_000)
        self.assertEqual(reply["stats"]["read_bytes"], 0)
        self.assertGreater(reply["stats"]["alloc_bytes"], 0)
        self.assertEqual(code_mode.MAX_READ_BYTES, 64 * 1024 * 1024)
        self.assertEqual(code_mode.MAX_SEARCH_BYTES, 256 * 1024 * 1024)
        self.assertEqual(code_mode.MAX_SEARCH_BYTES, workspace.SEARCH_BYTE_LIMIT)
        self.assertEqual(len(reply["result"]["matches"]), 2)
        self.assertFalse(reply["result"]["truncated"])
        self.assertNotIn("truncated_reason", reply["result"])

        # Soft cutoff stops before exceeding MAX_SEARCH_BYTES without raising SandboxError
        sink = {}
        with patch.object(code_mode, "MAX_SEARCH_BYTES", 4_096):
            capped = run_query(self.workspace, 'search_text("needle", glob="*.txt")', telemetry_sink=sink)
        self.assertTrue(capped["result"]["truncated"])
        self.assertEqual(capped["result"]["truncated_reason"], "byte_limit")
        self.assertEqual([m["path"] for m in capped["result"]["matches"]], ["a_small.txt"])
        self.assertLessEqual(capped["stats"]["search_bytes"], 4_096)
        self.assertEqual(sink["truncations"].get("search_text:byte_limit"), 1)
    def test_read_version_returns_full_text_sha256_and_truncation_flag(self):
        script = """
full = read_version("src/alpha.py")
short = read_version("src/alpha.py", max_chars=12)
no_text = read_version("src/alpha.py", include_text=False)
via_handle = get_project("workspace").read_version("data.json")
via_handle_no_text = get_project("workspace").read_version("data.json", include_text=False)
result = {
    "full": full,
    "short": short,
    "no_text": no_text,
    "via_handle": via_handle,
    "via_handle_no_text": via_handle_no_text,
}
"""
        res = run_query(self.workspace, script)["result"]
        self.assertFalse(res["full"]["truncated"])
        self.assertIn("def add(a, b):", res["full"]["text"])
        self.assertTrue(res["short"]["truncated"])
        self.assertEqual(res["short"]["text"], res["full"]["text"][:12])
        self.assertEqual(res["short"]["sha256"], res["full"]["sha256"])
        self.assertFalse(res["no_text"]["truncated"])
        self.assertEqual(res["no_text"]["text"], "")
        self.assertEqual(res["no_text"]["sha256"], res["full"]["sha256"])
        self.assertEqual(res["no_text"]["total_lines"], res["full"]["total_lines"])
        self.assertEqual(res["via_handle"]["text"], '{"items": [10, 20, 30], "ok": true}\n')
        self.assertEqual(res["via_handle_no_text"]["text"], "")
        self.assertFalse(res["via_handle_no_text"]["truncated"])
        self.assertEqual(res["via_handle_no_text"]["sha256"], res["via_handle"]["sha256"])

    def test_search_text_file_target_multi_query_regex_exclude_and_list_paths(self):
        (self.root / "src" / "ThirdParty").mkdir(parents=True)
        (self.root / "src" / "ThirdParty" / "vendor.py").write_text("NEEDLE_ONE = 1\n", encoding="utf-8")
        (self.root / "src" / "game.py").write_text(
            "NEEDLE_ONE = 10\nNEEDLE_TWO = 20\nplayer_jump_42()\n",
            encoding="utf-8",
        )
        script = r"""
top = list_files(".", depth=1)
single_file = search_text("NEEDLE_TWO", path="src/game.py")
multi = search_text(["NEEDLE_ONE", "NEEDLE_TWO"], path="src", glob="*.py", exclude=["ThirdParty"])
rx = search_text(r"jump_\d+", path="src", glob="*.py", regex=True)
walked = walk_files("src", "*.py", exclude=("ThirdParty",))
result = {
    "top_has_paths": all("path" in e for e in top["entries"]),
    "single_file_hits": single_file["matches"],
    "multi_hits": multi["matches"],
    "rx_hits": rx["matches"],
    "walked": walked,
}
"""
        reply = run_query(self.workspace, script)
        res = reply["result"]
        self.assertTrue(res["top_has_paths"])
        self.assertEqual(len(res["single_file_hits"]), 1)
        self.assertEqual(res["single_file_hits"][0]["path"], "src/game.py")
        self.assertEqual(len(res["multi_hits"]), 2)
        self.assertTrue(all("ThirdParty" not in m["path"] for m in res["multi_hits"]))
        self.assertEqual({m["query"] for m in res["multi_hits"]}, {"NEEDLE_ONE", "NEEDLE_TWO"})
        self.assertEqual(len(res["rx_hits"]), 1)
        self.assertEqual(res["rx_hits"][0]["line"], 3)
        self.assertTrue(all("ThirdParty" not in p for p in res["walked"]))

    def test_search_text_skips_unity_dirs_uses_separate_scan_limit_and_prefilters_safely(self):
        # Unity generated/cache folders skipped on recursive search from '.', but explicit path works
        for udir in ("Library", "Temp", "obj", "Logs", "UserSettings", "Builds"):
            (self.root / udir).mkdir(parents=True, exist_ok=True)
            (self.root / udir / "hit.cs").write_text("TARGET_TOKEN = 1;\n", encoding="utf-8")
        # Regular file named 'temp' is NOT skipped by directory SKIP_SEARCH
        (self.root / "src" / "temp").write_text("TARGET_TOKEN_FILE = 1\n", encoding="utf-8")
        # Non-matching files (.meta/.png) should not exhaust SEARCH_FILE_LIMIT
        assets_dir = self.root / "Assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        for i in range(25):
            (assets_dir / f"sprite_{i}.png.meta").write_text("guid: abc\n", encoding="utf-8")
        for i in range(4):
            (assets_dir / f"Script{i}.cs").write_bytes(
                f"// header\r\npublic class Script{i} {{ int TARGET_TOKEN = {i}; }}\r\n".encode("utf-8")
            )
        # Binary NUL file and UTF-16 BOM file + hard-linked outside file
        (assets_dir / "Binary.cs").write_bytes(b"TARGET_TOKEN\x00binary")
        (assets_dir / "Utf16.cs").write_bytes("line1\r\nTARGET_TOKEN_UTF16\r\n".encode("utf-16"))
        outside_file = self.root.parent / "linked_outside.cs"
        outside_file.write_text("TARGET_TOKEN_HARDLINK\n", encoding="utf-8")
        os.link(outside_file, assets_dir / "HardLink.cs")

        # Recursive search from '.' skips Unity dirs and hard-link/binary, finds Assets & regular file 'temp'
        with patch.object(workspace, "SEARCH_FILE_LIMIT", 8):
            cs_res = self.workspace.search_text(".", "TARGET_TOKEN", "*.cs", max_matches=30)
            self.assertFalse(cs_res["truncated"])
            hit_paths = {m["path"] for m in cs_res["matches"]}
            self.assertEqual(
                hit_paths,
                {"Assets/Script0.cs", "Assets/Script1.cs", "Assets/Script2.cs", "Assets/Script3.cs", "Assets/Utf16.cs"},
            )
            # visited counts matched candidate files (6: 4 scripts + Binary + Utf16), scanned counts all DirEntries
            self.assertEqual(cs_res["visited"], 6)
            self.assertGreaterEqual(cs_res["scanned"], 30)

        # Explicit path='Logs' still searches inside Logs
        logs_res = self.workspace.search_text("Logs", "TARGET_TOKEN", "*.cs")
        self.assertEqual([m["path"] for m in logs_res["matches"]], ["Logs/hit.cs"])

        # Regular file named 'temp' is still searchable
        temp_file_res = self.workspace.search_text("src", "TARGET_TOKEN_FILE", "*")
        self.assertEqual([m["path"] for m in temp_file_res["matches"]], ["src/temp"])

        # Regex prefilter preserves ^ / $ and \A line anchors
        rx_anchor = self.workspace.search_text("Assets", r"^public class Script\d+", "*.cs", regex=True)
        self.assertEqual(len(rx_anchor["matches"]), 4)
        rx_a = self.workspace.search_text("Assets", r"\Apublic class Script0", "*.cs", regex=True)
        self.assertEqual(len(rx_a["matches"]), 1)
        self.assertEqual(rx_a["matches"][0]["line"], 2)

        # SEARCH_SCAN_LIMIT caps total scanned DirEntries cleanly
        with patch.object(workspace, "SEARCH_SCAN_LIMIT", 10):
            capped = self.workspace.search_text("Assets", "TARGET_TOKEN", "*.cs")
            self.assertTrue(capped["truncated"])
            self.assertEqual(capped["scanned"], 10)

    def test_search_text_skips_binary_extensions_and_probes_unknown_binary_files(self):
        media_dir = self.root / "Assets" / "Media"
        media_dir.mkdir(parents=True, exist_ok=True)
        # Known binary extension (.png, .fbx, .dll) with 120 KB payload containing token must be skipped when glob='*'
        (media_dir / "atlas.png").write_bytes(b"FINDME_BIN" + (b"A" * 120_000))
        (media_dir / "model.fbx").write_bytes(b"FINDME_BIN" + (b"B" * 120_000))
        # Unknown extension binary file with NUL byte: probed at BINARY_PROBE_BYTES (8 KiB), NOT fully read
        (media_dir / "blob.custom").write_bytes(b"FINDME_BIN\x00" + (b"C" * 200_000))
        # Text prefab/cs files ARE searched normally when glob='*'
        (media_dir / "panel.prefab").write_text("m_Name: FINDME_BIN\n", encoding="utf-8")

        res, used_bytes = self.workspace.search_text_with_bytes("Assets/Media", "FINDME_BIN", "*", max_matches=20)
        self.assertFalse(res["truncated"])
        self.assertEqual([m["path"] for m in res["matches"]], ["Assets/Media/panel.prefab"])
        # Only blob.custom probe (8 KiB) + panel.prefab (~20 B) were read, far below the 440 KB total
        self.assertLess(used_bytes, 16_000)

    def test_walk_files_supports_glob_list_fast_scan_and_exceeds_inventory_limit(self):
        assets = self.root / "Assets"
        (assets / "RewardGarage").mkdir(parents=True, exist_ok=True)
        (assets / "ThirdParty").mkdir(parents=True, exist_ok=True)
        (self.root / "Library").mkdir(parents=True, exist_ok=True)
        (self.root / "Library" / "RewardCache.cs").write_text("// ignored\n", encoding="utf-8")
        (assets / "RewardGarage" / "RewardGarage.cs").write_text("// ok\n", encoding="utf-8")
        (assets / "RewardGarage" / "RewardArt.png").write_bytes(b"png")
        (assets / "ThirdParty" / "Vendor.cs").write_text("// skip\n", encoding="utf-8")
        for i in range(15):
            (assets / f"noise_{i}.meta").write_text("meta\n", encoding="utf-8")

        # Patch INVENTORY_LIMIT low to prove walk_files now uses SEARCH_SCAN_LIMIT
        with patch.object(workspace, "INVENTORY_LIMIT", 5):
            script = """
multi = walk_files(".", ["*Reward*", "*.cs"], exclude=["ThirdParty"])
via_handle = get_project("workspace").walk_files("Assets", ["*.png", "*.cs"], exclude="ThirdParty")
result = {"multi": multi, "via_handle": via_handle}
"""
            res = run_query(self.workspace, script)["result"]
        self.assertIn("Assets/RewardGarage/RewardGarage.cs", res["multi"])
        self.assertIn("Assets/RewardGarage/RewardArt.png", res["multi"])
        self.assertTrue(all("Library/" not in p and "ThirdParty/" not in p for p in res["multi"]))
        self.assertEqual(
            res["via_handle"],
            ["Assets/RewardGarage/RewardArt.png", "Assets/RewardGarage/RewardGarage.cs"],
        )

    def test_exists_helper_and_file_not_found_catching_in_sandbox(self):
        script = """
caught_fnf = False
try:
    walk_files("src/no_such_dir")
except FileNotFoundError:
    caught_fnf = True
proj = get_project("workspace")
result = {
    "caught_fnf": caught_fnf,
    "dir_any": exists("src"),
    "dir_only": exists("src", kind="dir"),
    "dir_as_file": exists("src", kind="file"),
    "file_any": exists("src/alpha.py"),
    "file_only": exists("src/alpha.py", kind="file"),
    "file_as_dir": exists("src/alpha.py", kind="dir"),
    "missing": exists("src/no_such_dir"),
    "under_file": exists("src/alpha.py/child"),
    "handle_exists": proj.exists("src/sub/beta.py", kind="file"),
}
"""
        res = run_query(self.workspace, script)["result"]
        self.assertTrue(res["caught_fnf"])
        self.assertTrue(res["dir_any"])
        self.assertTrue(res["dir_only"])
        self.assertFalse(res["dir_as_file"])
        self.assertTrue(res["file_any"])
        self.assertTrue(res["file_only"])
        self.assertFalse(res["file_as_dir"])
        self.assertFalse(res["missing"])
        self.assertFalse(res["under_file"])
        self.assertTrue(res["handle_exists"])

        # Escaping workspace still raises WorkspaceError
        with self.assertRaises(WorkspaceError):
            run_query(self.workspace, 'exists("../secret.txt")')

        # Secret-filtered workspace hides .env in exists()
        (self.root / ".env").write_text("SECRET=1\n", encoding="utf-8")
        filtered_ws = Workspace(self.root, filter_secrets=True)
        self.assertFalse(filtered_ws.exists(".env"))

    def test_large_edits_up_to_2000_lines_succeed_and_above_2000_reject(self):
        self.assertEqual(workspace.MAX_EDIT_LINES, 2_000)
        big = self.root / "src" / "large_view.cs"
        original = "".join(f"// line {i}\n" for i in range(1, 851))
        replacement = "".join(f"// updated {i}\n" for i in range(1, 851))
        big.write_text(original, encoding="utf-8")

        ver = self.workspace.read_version_with_bytes("src/large_view.cs")[0]
        edit = self.workspace.prepare_edit("src/large_view.cs", ver["sha256"], original, replacement)
        self.workspace.apply(edit)
        self.assertEqual(big.read_text(encoding="utf-8"), replacement)

        # Line edit spanning 850 lines also works
        ver2 = self.workspace.read_version_with_bytes("src/large_view.cs")[0]
        line_edit = self.workspace.prepare_line_edit("src/large_view.cs", ver2["sha256"], 1, 850, original)
        self.workspace.apply(line_edit)
        self.assertEqual(big.read_text(encoding="utf-8"), original)

        # Over 2000 lines is still rejected with clear message
        huge = self.root / "src" / "huge.txt"
        huge.write_text("x\n" * 2_050, encoding="utf-8")
        ver_huge = self.workspace.read_version_with_bytes("src/huge.txt")[0]
        with self.assertRaises(WorkspaceError) as ctx:
            self.workspace.prepare_line_edit("src/huge.txt", ver_huge["sha256"], 1, 2_001, "y\n")
        self.assertIn("2000", str(ctx.exception))

    def test_search_text_three_tier_priority_and_glob_list_support(self):
        assets = self.root / "Assets"
        assets.mkdir(parents=True, exist_ok=True)
        # Tier 1: code, Tier 2: Unity prefab/scene, Tier 3: .meta noise
        (assets / "00_noise.meta").write_text("TOKEN_ANY\nTOKEN_META_ONLY\n", encoding="utf-8")
        (assets / "01_panel.prefab").write_text("TOKEN_ANY\nTOKEN_PREFAB_ONLY\n", encoding="utf-8")
        (assets / "02_scene.unity").write_text("TOKEN_ANY\nTOKEN_SCENE_ONLY\n", encoding="utf-8")
        (assets / "99_script.cs").write_text("TOKEN_ANY\nTOKEN_ANY\n", encoding="utf-8")

        # 1. When Tier 1 fills max_matches=2, Tier 2 and Tier 3 are NOT read
        r_t1 = self.workspace.search_text("Assets", "TOKEN_ANY", "*", max_matches=2)
        self.assertTrue(r_t1["truncated"])
        self.assertEqual(r_t1["truncated_reason"], "max_matches")
        self.assertEqual([m["path"] for m in r_t1["matches"]], ["Assets/99_script.cs", "Assets/99_script.cs"])
        self.assertEqual(r_t1["visited"], 1)

        # 2. When Tier 1 does not match, Tier 2 (.prefab / .unity) is searched automatically (no blind spot)
        r_t2 = self.workspace.search_text("Assets", "TOKEN_PREFAB_ONLY", "*", max_matches=5)
        self.assertFalse(r_t2["truncated"])
        self.assertEqual([m["path"] for m in r_t2["matches"]], ["Assets/01_panel.prefab"])

        # 3. Tier 3 (.meta) is also reachable automatically when Tier 1 & Tier 2 do not fill max_matches
        r_t3 = self.workspace.search_text("Assets", "TOKEN_META_ONLY", "*", max_matches=5)
        self.assertFalse(r_t3["truncated"])
        self.assertEqual([m["path"] for m in r_t3["matches"]], ["Assets/00_noise.meta"])

        # 4. Priority order across tiers when max_matches allows all
        r_all = self.workspace.search_text("Assets", "TOKEN_ANY", "*", max_matches=10)
        self.assertEqual(
            [m["path"] for m in r_all["matches"]],
            [
                "Assets/99_script.cs",
                "Assets/99_script.cs",
                "Assets/01_panel.prefab",
                "Assets/02_scene.unity",
                "Assets/00_noise.meta",
            ],
        )

        # 5. List of globs in search_text (both top-level and get_project handle)
        script = """
a = search_text("TOKEN_ANY", path="Assets", glob=["*.cs", "*.prefab"], max_matches=10)
b = get_project("workspace").search_text("TOKEN_ANY", path="Assets", glob=["*.unity", "*.meta"], max_matches=10)
result = {"a": [m["path"] for m in a["matches"]], "b": [m["path"] for m in b["matches"]]}
"""
        res = run_query(self.workspace, script)["result"]
        self.assertEqual(res["a"], ["Assets/01_panel.prefab", "Assets/99_script.cs", "Assets/99_script.cs"])
        self.assertEqual(res["b"], ["Assets/00_noise.meta", "Assets/02_scene.unity"])

    def test_search_text_bytes_prefilter_parallel_pool_and_large_scenes(self):
        # Create >= 12 files to exercise ThreadPoolExecutor parallel scanning + deterministic ordering
        pool_dir = self.root / "Pool"
        pool_dir.mkdir(parents=True, exist_ok=True)
        for i in range(12):
            body = f"// file {i}\n"
            if i == 3:
                body += "public class AlphaHero {}\n"
            elif i == 7:
                body += "// ГАРАЖ НАГРАД заголовок\n"
            elif i == 10:
                body += "public class BetaHero {}\n"
            (pool_dir / f"f_{i:02d}.cs").write_text(body, encoding="utf-8")
        (pool_dir / "f_12_utf16.cs").write_bytes("// utf16\r\nAlphaHeroUtf16\r\n".encode("utf-16"))

        # Mixed ASCII + Cyrillic multi-query (tests pure-ASCII bytes prefilter + non-ASCII fallback + UTF-16)
        r_mix = self.workspace.search_text("Pool", ["гараж наград", "alphahero"], "*.cs", max_matches=20)
        self.assertFalse(r_mix["truncated"])
        self.assertEqual(
            [(m["path"], m["query"]) for m in r_mix["matches"]],
            [
                ("Pool/f_03.cs", "alphahero"),
                ("Pool/f_07.cs", "гараж наград"),
                ("Pool/f_12_utf16.cs", "alphahero"),
            ],
        )

        # ASCII regex prefilter across parallel pool (including '$' anchor on CRLF file)
        (pool_dir / "f_13_crlf.cs").write_bytes(b"// header\r\nint EndToken = 42;\r\n")
        r_rx = self.workspace.search_text("Pool", r"class (alpha|beta)hero", "*.cs", regex=True, max_matches=20)
        self.assertEqual([m["path"] for m in r_rx["matches"]], ["Pool/f_03.cs", "Pool/f_10.cs"])
        r_eol = self.workspace.search_text("Pool", r"EndToken = 42;$", "*.cs", regex=True, max_matches=10)
        self.assertEqual([m["path"] for m in r_eol["matches"]], ["Pool/f_13_crlf.cs"])

        # Large Unity scene (> FILE_LIMIT, <= SEARCH_SINGLE_FILE_LIMIT = 32 MiB) is searchable
        self.assertEqual(workspace.SEARCH_SINGLE_FILE_LIMIT, 32 * 1024 * 1024)
        big_scene = self.root / "BigScene.unity"
        big_scene.write_text(("%YAML 1.1\n" + ("# pad\n" * 12_000) + "m_Name: PanelGoodLuck\n"), encoding="utf-8")
        # Patch FILE_LIMIT smaller than big_scene (~72 KiB) while SEARCH_SINGLE_FILE_LIMIT allows it
        with patch.object(workspace, "FILE_LIMIT", 32 * 1024):
            dir_hit = self.workspace.search_text(".", "PanelGoodLuck", "*.unity", max_matches=5)
            single_hit = self.workspace.search_text("BigScene.unity", "PanelGoodLuck", max_matches=5)
        self.assertEqual([m["path"] for m in dir_hit["matches"]], ["BigScene.unity"])
        self.assertEqual([m["path"] for m in single_hit["matches"]], ["BigScene.unity"])

    def test_streaming_search_handles_files_above_single_file_limit_and_tier3_3d_exts(self):
        self.assertEqual(workspace.SEARCH_STREAM_FILE_LIMIT, 512 * 1024 * 1024)
        for ext in (".gltf", ".obj", ".mtl", ".ply"):
            self.assertIn(ext, workspace.SEARCH_TIER3_EXTENSIONS)

        scenes_dir = self.root / "Scenes"
        scenes_dir.mkdir(parents=True, exist_ok=True)
        # Build a ~64 KiB scene with matches across multiple chunks (UTF-8 + Cyrillic + CRLF)
        lines = ["%YAML 1.1\r\n"]
        for i in range(2, 2001):
            if i == 15:
                lines.append("  m_Name: EarlyTarget\r\n")
            elif i == 1250:
                lines.append("  m_Name: ГАРАЖ НАГРАД DeepTarget\r\n")
            elif i == 1950:
                lines.append("  m_Name: TailTarget\r\n")
            else:
                lines.append(f"  # padding line {i:04d} xxxxxxxxxxxxxxxx\r\n")
        huge_scene = scenes_dir / "HugeScene.unity"
        huge_scene.write_bytes("".join(lines).encode("utf-8"))

        # Also test UTF-16 BOM streaming
        u16_lines = ["line 1\r\n"] + [f"pad {i:04d} yyyyyyyyyy\r\n" for i in range(2, 600)] + ["Utf16DeepNeedle\r\n"]
        u16_scene = scenes_dir / "Utf16Scene.unity"
        u16_scene.write_bytes("".join(u16_lines).encode("utf-16"))

        # Patch SEARCH_SINGLE_FILE_LIMIT low (12 KiB) & chunk size (4 KiB) to force streaming path
        with patch.object(workspace, "SEARCH_SINGLE_FILE_LIMIT", 12 * 1024), \
                patch.object(workspace, "SEARCH_STREAM_CHUNK_BYTES", 4 * 1024):
            # 1. Single-file streaming finds exact line numbers across chunks (ASCII & Cyrillic)
            s_single = self.workspace.search_text(
                "Scenes/HugeScene.unity",
                ["EarlyTarget", "гараж наград", "TailTarget"],
                max_matches=10,
            )
            self.assertFalse(s_single["truncated"])
            self.assertEqual(
                [(m["line"], m["query"]) for m in s_single["matches"]],
                [(15, "EarlyTarget"), (1250, "гараж наград"), (1950, "TailTarget")],
            )

            # 2. Directory search streams large scenes too (no silent skip!)
            s_dir = self.workspace.search_text("Scenes", "TailTarget", "*.unity", max_matches=5)
            self.assertFalse(s_dir["truncated"])
            self.assertEqual([(m["path"], m["line"]) for m in s_dir["matches"]], [("Scenes/HugeScene.unity", 1950)])

            # 3. UTF-16 streaming finds exact line number (600)
            s_u16 = self.workspace.search_text("Scenes/Utf16Scene.unity", "Utf16DeepNeedle", max_matches=5)
            self.assertFalse(s_u16["truncated"])
            self.assertEqual([m["line"] for m in s_u16["matches"]], [600])

            # 4. Soft byte_limit cutoff during streaming returns early hits without crashing
            s_cap, used = self.workspace.search_text_with_bytes(
                "Scenes/HugeScene.unity", ["EarlyTarget", "TailTarget"], max_matches=10, byte_limit=16 * 1024
            )
            self.assertTrue(s_cap["truncated"])
            self.assertEqual(s_cap["truncated_reason"], "byte_limit")
            self.assertEqual([m["line"] for m in s_cap["matches"]], [15])
            self.assertLessEqual(used, 16 * 1024)

            # 5. File above SEARCH_STREAM_FILE_LIMIT raises clear WorkspaceError
            with patch.object(workspace, "SEARCH_STREAM_FILE_LIMIT", 20 * 1024):
                with self.assertRaises(WorkspaceError) as ctx:
                    self.workspace.search_text("Scenes/HugeScene.unity", "EarlyTarget")
            self.assertIn("Размер файла превышает", str(ctx.exception))

        # 6. .gltf / .obj are placed in Tier 3 (code in Tier 1 is matched first when glob='*')
        mesh_dir = self.root / "MeshTier"
        mesh_dir.mkdir(parents=True, exist_ok=True)
        (mesh_dir / "00_model.gltf").write_text('{"name": "MESH_TOK"}\n', encoding="utf-8")
        (mesh_dir / "01_mesh.obj").write_text("o MESH_TOK\n", encoding="utf-8")
        (mesh_dir / "99_code.cs").write_text("// MESH_TOK\n", encoding="utf-8")
        tier_res = self.workspace.search_text("MeshTier", "MESH_TOK", "*", max_matches=1)
        self.assertEqual([m["path"] for m in tier_res["matches"]], ["MeshTier/99_code.cs"])
        self.assertEqual(tier_res["visited"], 1)

    def test_search_text_code_first_tier1_adaptive_followup_budgets_and_ml_binaries(self):
        self.assertEqual(workspace.SEARCH_TIER2_FOLLOWUP_BYTES, 24 * 1024 * 1024)
        self.assertEqual(workspace.SEARCH_TIER3_FOLLOWUP_BYTES, 4 * 1024 * 1024)
        for ext in (".npz", ".npy", ".safetensors", ".onnx", ".pt", ".pth", ".ckpt"):
            self.assertIn(ext, workspace.BINARY_SEARCH_EXTENSIONS)

        pack = self.root / "AdaptivePack"
        pack.mkdir(parents=True, exist_ok=True)
        # Binary ML file must be skipped before open() on glob='*'
        (pack / "weights.npz").write_bytes(b"FIND_ADAPTIVE\n" + (b"Z" * 50_000))
        # Tier 1 data (.json) alphabetically before Tier 1 code (.cs)
        (pack / "00_dump.json").write_text('{"tag": "FIND_ADAPTIVE"}\n', encoding="utf-8")
        (pack / "99_logic.cs").write_text("// FIND_ADAPTIVE in code\n", encoding="utf-8")
        # Tier 2 (.prefab): 20 KiB payload
        (pack / "10_big.prefab").write_text("m_Name: ONLY_IN_PREFAB\n" + ("# p\n" * 5_000), encoding="utf-8")
        # Tier 3 light (.meta) and Tier 3 heavy (.anim): 30 KiB payload
        (pack / "01_ref.meta").write_text("guid: ONLY_IN_META\n", encoding="utf-8")
        (pack / "00_heavy.anim").write_text("m_Name: ONLY_IN_ANIM\n" + ("# a\n" * 8_000), encoding="utf-8")

        # 1. Code-first in Tier 1: .cs is matched before 00_dump.json even though '00_' sorts earlier
        r_code_first = self.workspace.search_text("AdaptivePack", "FIND_ADAPTIVE", "*", max_matches=1)
        self.assertEqual([m["path"] for m in r_code_first["matches"]], ["AdaptivePack/99_logic.cs"])
        self.assertEqual(r_code_first["truncated_reason"], "max_matches")
        self.assertEqual(r_code_first["visited"], 1)

        # 2. Adaptive Tier 2 followup budget triggers 'tier_budget' when Tier 1 already has matches
        sink = {}
        with patch.object(workspace, "SEARCH_TIER2_FOLLOWUP_BYTES", 4_096), \
                patch.object(workspace, "SEARCH_TIER3_FOLLOWUP_BYTES", 2_048):
            reply = run_query(
                self.workspace,
                'search_text("FIND_ADAPTIVE", path="AdaptivePack", glob="*", max_matches=10)',
                telemetry_sink=sink,
            )
            res = reply["result"]
            self.assertEqual(
                [m["path"] for m in res["matches"]],
                ["AdaptivePack/99_logic.cs", "AdaptivePack/00_dump.json"],
            )
            self.assertTrue(res["truncated"])
            self.assertEqual(res["truncated_reason"], "tier_budget")
            self.assertEqual(sink["truncations"].get("search_text:tier_budget"), 1)
            # Neither 10_big.prefab (20 KB) nor 00_heavy.anim (30 KB) nor weights.npz (50 KB) was read
            self.assertLess(reply["stats"]["search_bytes"], 4_096)

            # 3. When Tier 1 has 0 matches, Tier 2 gets full budget (no blind spot), and Tier 3 heavy is bounded by Tier 3 followup
            r_prefab = self.workspace.search_text("AdaptivePack", "ONLY_IN_PREFAB", "*", max_matches=10)
            self.assertEqual([m["path"] for m in r_prefab["matches"]], ["AdaptivePack/10_big.prefab"])
            self.assertTrue(r_prefab["truncated"])
            self.assertEqual(r_prefab["truncated_reason"], "tier_budget")

            # 4. When Tier 1 and Tier 2 have 0 matches, Tier 3 (.meta then .anim) gets full budget (zero blind spots)
            r_anim = self.workspace.search_text("AdaptivePack", "ONLY_IN_ANIM", "*", max_matches=5)
            self.assertFalse(r_anim["truncated"])
            self.assertEqual([m["path"] for m in r_anim["matches"]], ["AdaptivePack/00_heavy.anim"])

            # 5. Inside Tier 3, .meta runs before .anim even when 00_heavy.anim sorts alphabetically first
            r_meta = self.workspace.search_text("AdaptivePack", ["ONLY_IN_META", "ONLY_IN_ANIM"], "*", max_matches=1)
            self.assertEqual([m["path"] for m in r_meta["matches"]], ["AdaptivePack/01_ref.meta"])

            # 6. Explicit glob='*.anim' never applies adaptive followup budget
            r_explicit = self.workspace.search_text("AdaptivePack", "ONLY_IN_ANIM", "*.anim", max_matches=5)
            self.assertFalse(r_explicit["truncated"])
            self.assertEqual([m["path"] for m in r_explicit["matches"]], ["AdaptivePack/00_heavy.anim"])

    def test_search_text_yaml_soft_cap_max_per_file_and_default_50_matches(self):
        self.assertEqual(workspace.SEARCH_YAML_MAX_BYTES, 48 * 1024 * 1024)
        mix = self.root / "YamlCap"
        mix.mkdir(parents=True, exist_ok=True)
        # Heavy Unity scene (~20 KiB) sorts before z_script.cs alphabetically
        (mix / "00_heavy.unity").write_text("%YAML 1.1\n" + ("# pad_yaml_line\n" * 1_400) + "m_Name: DEEP_YAML_TOKEN\n", encoding="utf-8")
        (mix / "z_script.cs").write_text("// HIT_IN_CS\n", encoding="utf-8")

        # 1. Mixed explicit glob=['*.cs', '*.unity'] enforces SEARCH_YAML_MAX_BYTES on heavy YAML
        #    WITHOUT aborting remaining .cs files!
        with patch.object(workspace, "SEARCH_YAML_MAX_BYTES", 4_096):
            res_capped = run_query(
                self.workspace,
                'search_text(["HIT_IN_CS", "DEEP_YAML_TOKEN"], path="YamlCap", glob=["*.cs", "*.unity"])',
            )["result"]
            self.assertEqual([m["path"] for m in res_capped["matches"]], ["YamlCap/z_script.cs"])
            self.assertTrue(res_capped["truncated"])
            self.assertEqual(res_capped["truncated_reason"], "tier_budget")
            self.assertEqual(res_capped.get("skipped_heavy_files"), 1)

            # 2. Explicit max_bytes overrides the YAML soft cap when deep YAML scan is desired
            res_override = run_query(
                self.workspace,
                'search_text("DEEP_YAML_TOKEN", path="YamlCap", glob=["*.cs", "*.unity"], max_bytes=1_000_000)',
            )["result"]
            self.assertEqual([m["path"] for m in res_override["matches"]], ["YamlCap/00_heavy.unity"])
            self.assertFalse(res_override["truncated"])

        # 3. max_per_file prevents one noisy file from consuming all max_matches
        noisy = self.root / "Noisy"
        noisy.mkdir(parents=True, exist_ok=True)
        (noisy / "01_noisy.cs").write_text("REPEAT_TOK\n" * 15, encoding="utf-8")
        (noisy / "02_other.cs").write_text("REPEAT_TOK\nREPEAT_TOK\n", encoding="utf-8")
        r_pf = run_query(
            self.workspace,
            'search_text("REPEAT_TOK", path="Noisy", glob="*.cs", max_matches=10, max_per_file=2)',
        )["result"]
        self.assertEqual(
            [m["path"] for m in r_pf["matches"]],
            ["Noisy/01_noisy.cs", "Noisy/01_noisy.cs", "Noisy/02_other.cs", "Noisy/02_other.cs"],
        )

        # 4. Default max_matches is now 50 (40 hits returned without truncation)
        many = self.root / "Many"
        many.mkdir(parents=True, exist_ok=True)
        (many / "forty.cs").write_text("DEF50_TOK\n" * 40, encoding="utf-8")
        r_def = run_query(self.workspace, 'search_text("DEF50_TOK", path="Many", glob="*.cs")')["result"]
        self.assertEqual(len(r_def["matches"]), 40)
        self.assertFalse(r_def["truncated"])

    def test_read_file_streams_large_files_above_file_limit(self):
        big_scene = self.root / "LargeScene.unity"
        lines = [f"line {i:04d} padding_xxxxxxxxxxxx\r\n" for i in range(1, 501)]
        big_scene.write_bytes("".join(lines).encode("utf-8"))
        u16_scene = self.root / "LargeUtf16.unity"
        u16_scene.write_bytes("".join(f"u16 {i:04d} yyyyyyyyyy\r\n" for i in range(1, 201)).encode("utf-16"))

        with patch.object(workspace, "FILE_LIMIT", 4 * 1024), \
                patch.object(workspace, "SEARCH_STREAM_CHUNK_BYTES", 2 * 1024):
            mid = run_query(
                self.workspace,
                'read_file("LargeScene.unity", start_line=250, line_count=3)',
            )["result"]
            self.assertTrue(mid["read_only_large"])
            self.assertIsNone(mid["sha256"])
            self.assertEqual(mid["start_line"], 250)
            self.assertEqual(mid["end_line"], 252)
            self.assertEqual(mid["total_lines"], 500)
            self.assertEqual(mid["next_line"], 253)
            self.assertEqual(mid["text"].splitlines(), [
                "line 0250 padding_xxxxxxxxxxxx",
                "line 0251 padding_xxxxxxxxxxxx",
                "line 0252 padding_xxxxxxxxxxxx",
            ])

            tail = self.workspace.read("LargeScene.unity", -2, 10)
            self.assertTrue(tail["read_only_large"])
            self.assertEqual(tail["start_line"], 499)
            self.assertEqual(tail["end_line"], 500)
            self.assertEqual(tail["total_lines"], 500)
            self.assertIsNone(tail["next_line"])
            self.assertEqual(tail["text"].splitlines(), [
                "line 0499 padding_xxxxxxxxxxxx",
                "line 0500 padding_xxxxxxxxxxxx",
            ])

            u16_mid = self.workspace.read("LargeUtf16.unity", 150, 2)
            self.assertTrue(u16_mid["read_only_large"])
            self.assertEqual(u16_mid["total_lines"], 200)
            self.assertEqual(u16_mid["text"].splitlines(), ["u16 0150 yyyyyyyyyy", "u16 0151 yyyyyyyyyy"])

            oob = self.workspace.read("LargeScene.unity", 501, 5)
            self.assertTrue(oob["eof"])
            self.assertTrue(oob["read_only_large"])
            self.assertEqual(oob["total_lines"], 500)
            self.assertEqual(oob["end_line"], 500)
            self.assertEqual(oob["text"], "")
            self.assertIsNone(oob["next_line"])

            with patch.object(workspace, "SEARCH_STREAM_FILE_LIMIT", 8 * 1024):
                with self.assertRaises(WorkspaceError) as huge:
                    self.workspace.read("LargeScene.unity", 1, 5)
            self.assertIn("Размер файла превышает", str(huge.exception))

    def test_read_file_supports_negative_start_line_and_rejects_zero(self):
        (self.root / "src" / "ten.txt").write_text(
            "".join(f"line-{i}\n" for i in range(1, 11)),
            encoding="utf-8",
        )
        (self.root / "src" / "empty.txt").write_text("", encoding="utf-8")
        script = """
tail3 = read_file("src/ten.txt", start_line=-3)
last1 = read_file("src/ten.txt", start_line=-1)
clamped = read_file("src/ten.txt", start_line=-80)
paged = read_file("src/ten.txt", start_line=-5, line_count=2)
empty_tail = read_file("src/empty.txt", start_line=-10)
via_handle = get_project("workspace").read_file("src/ten.txt", start_line=-2)
zero_rejected = False
try:
    read_file("src/ten.txt", start_line=0)
except WorkspaceError:
    zero_rejected = True
result = {
    "tail3": tail3,
    "last1": last1,
    "clamped": clamped,
    "paged": paged,
    "empty_tail": empty_tail,
    "via_handle": via_handle,
    "zero_rejected": zero_rejected,
}
"""
        res = run_query(self.workspace, script)["result"]
        self.assertEqual(res["tail3"]["start_line"], 8)
        self.assertEqual(res["tail3"]["end_line"], 10)
        self.assertIsNone(res["tail3"]["next_line"])
        self.assertEqual(res["tail3"]["text"], "line-8\nline-9\nline-10\n")
        self.assertEqual(res["last1"]["start_line"], 10)
        self.assertEqual(res["last1"]["text"], "line-10\n")
        self.assertEqual(res["clamped"]["start_line"], 1)
        self.assertEqual(res["clamped"]["end_line"], 10)
        self.assertEqual(res["paged"]["start_line"], 6)
        self.assertEqual(res["paged"]["end_line"], 7)
        self.assertEqual(res["paged"]["next_line"], 8)
        self.assertEqual(res["paged"]["text"], "line-6\nline-7\n")
        self.assertEqual(res["empty_tail"]["start_line"], 1)
        self.assertEqual(res["empty_tail"]["end_line"], 0)
        self.assertEqual(res["empty_tail"]["text"], "")
        self.assertEqual(res["via_handle"]["start_line"], 9)
        self.assertEqual(res["via_handle"]["text"], "line-9\nline-10\n")
        self.assertTrue(res["zero_rejected"])

    def test_search_text_exclude_trailing_wildcard_prunes_directories(self):
        yg_dir = self.root / "Assets" / "YandexGame"
        ed_dir = self.root / "Assets" / "Sub" / "Editor"
        game_dir = self.root / "Assets" / "0CarObby"
        yg_dir.mkdir(parents=True)
        ed_dir.mkdir(parents=True)
        game_dir.mkdir(parents=True)
        for i in range(20):
            (yg_dir / f"sdk_{i}.cs").write_text("TOKEN_PRUNE = 1;\n", encoding="utf-8")
        for i in range(10):
            (ed_dir / f"ed_{i}.cs").write_text("TOKEN_PRUNE = 2;\n", encoding="utf-8")
        (game_dir / "real.cs").write_text("TOKEN_PRUNE = 3;\n", encoding="utf-8")

        res = self.workspace.search_text(
            "Assets",
            "TOKEN_PRUNE",
            "*.cs",
            max_matches=20,
            exclude=["Assets/YandexGame/*", "*/Editor/*"],
        )
        self.assertEqual([m["path"] for m in res["matches"]], ["Assets/0CarObby/real.cs"])
        # YandexGame (20 files) and Editor (10 files) must be pruned before scandir
        self.assertLess(res["scanned"], 15)

        walked = self.workspace.walk_files(
            "Assets",
            "*.cs",
            exclude=["Assets/YandexGame/*", "*/Editor/**"],
        )
        self.assertEqual(walked, ["Assets/0CarObby/real.cs"])

    def test_search_text_cache_hits_and_invalidates_on_edit_and_mtime(self):
        scripts_dir = self.root / "Assets" / "Scripts"
        scripts_dir.mkdir(parents=True)
        target_file = scripts_dir / "CachedScript.cs"
        # > BINARY_PROBE_BYTES (8 KiB) to also exercise single-read fast path for .cs
        body = ("// padding line\n" * 800) + "public const string FIRST_TAG = \"A\";\n"
        target_file.write_text(body, encoding="utf-8")
        old_ts = time.time() - 10.0
        os.utime(target_file, (old_ts, old_ts))

        try:
            with patch.dict(os.environ, {"MCP_SEARCH_BACKEND": "python"}, clear=False), \
                    patch.object(
                        workspace.Workspace,
                        "_read_raw_for_search_with_stat",
                        wraps=workspace.Workspace._read_raw_for_search_with_stat,
                    ) as spy_read:
                workspace.reset_ripgrep_cache()
                r1 = self.workspace.search_text("Assets/Scripts", "FIRST_TAG", "*.cs")
                self.assertEqual(len(r1["matches"]), 1)
                self.assertEqual(spy_read.call_count, 1)

                # Second search hits mtime/ctime/size cache without opening the file
                r2 = self.workspace.search_text("Assets/Scripts", "padding line", "*.cs", max_matches=3)
                self.assertEqual(len(r2["matches"]), 3)
                self.assertEqual(spy_read.call_count, 1)

                # Workspace.apply() invalidates cache immediately
                ver = self.workspace._read("Assets/Scripts/CachedScript.cs")
                edit = self.workspace.prepare_edit(
                    "Assets/Scripts/CachedScript.cs", ver.sha256, "FIRST_TAG", "SECOND_TAG"
                )
                self.workspace.apply(edit)
                r3 = self.workspace.search_text("Assets/Scripts", "SECOND_TAG", "*.cs")
                self.assertEqual(len(r3["matches"]), 1)
                self.assertEqual(spy_read.call_count, 2)

                # External modification changes mtime/size and bypasses stale cache
                target_file.write_text(body.replace("FIRST_TAG", "THIRD_TAG_EXT"), encoding="utf-8")
                r4 = self.workspace.search_text("Assets/Scripts", "THIRD_TAG_EXT", "*.cs")
                self.assertEqual(len(r4["matches"]), 1)
                self.assertEqual(spy_read.call_count, 3)
        finally:
            workspace.reset_ripgrep_cache()

    def test_edit_errors_include_line_numbers_and_context(self):
        sample = self.root / "src" / "Sample.cs"
        sample.write_text(
            "public class Sample\n"
            "{\n"
            "    void First()\n"
            "    {\n"
            "        return;\n"
            "    }\n"
            "\n"
            "    void Second()\n"
            "    {\n"
            "        return;\n"
            "    }\n"
            "\n"
            "    void TargetMethod()\n"
            "    {\n"
            "        float neutralZone = 0.12f;\n"
            "        bool enabled = true;\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )
        ver = self.workspace._read("src/Sample.cs")

        # 1. ambiguous_match includes count, line numbers, preceding context, and classifies cleanly
        with self.assertRaises(WorkspaceError) as amb_ctx:
            self.workspace.prepare_edit("src/Sample.cs", ver.sha256, "        return;", "        return; // ok")
        amb_msg = str(amb_ctx.exception)
        self.assertIn("2 совпадений", amb_msg)
        self.assertIn("L5", amb_msg)
        self.assertIn("L10", amb_msg)
        self.assertIn("void First()", amb_msg)
        self.assertIn("void Second()", amb_msg)
        self.assertEqual(classify_error("WorkspaceError", amb_msg)[0], "ambiguous_match")

        # 2. batch ambiguous_match preserves edit_index classification
        with self.assertRaises(WorkspaceError) as bamb_ctx:
            self.workspace.prepare_batch_edit(
                "src/Sample.cs",
                ver.sha256,
                [
                    ("bool enabled = true;", "bool enabled = false;"),
                    ("        return;", "        return; // x"),
                ],
            )
        bamb_msg = str(bamb_ctx.exception)
        bcode, bdetail = classify_error("WorkspaceError", bamb_msg)
        self.assertEqual(bcode, "ambiguous_match")
        self.assertEqual(bdetail.get("edit_index"), 2)
        self.assertIn("L5", bamb_msg)

        # 3a. uniform indentation shift succeeds via indent_adjusted and preserves file indentation
        ia_edit = self.workspace.prepare_edit(
            "src/Sample.cs",
            ver.sha256,
            "    float neutralZone = 0.12f;\n    bool enabled = true;",
            "    float neutralZone = 0.2f;",
        )
        self.assertEqual(ia_edit.match_mode, "indent_adjusted")
        self.assertIn("        float neutralZone = 0.2f;", ia_edit.after.decode("utf-8").splitlines())

        # 3b. match_not_found with non-uniform indentation mismatch shows closest lines + whitespace note
        with self.assertRaises(WorkspaceError) as ws_ctx:
            self.workspace.prepare_edit(
                "src/Sample.cs",
                ver.sha256,
                "            float neutralZone = 0.12f;\n        bool enabled = true;",
                "        float neutralZone = 0.2f;",
            )
        ws_msg = str(ws_ctx.exception)
        self.assertIn("отступах/пробелах", ws_msg)
        self.assertIn("15:", ws_msg)
        self.assertIn("neutralZone = 0.12f;", ws_msg)
        self.assertEqual(classify_error("WorkspaceError", ws_msg)[0], "match_not_found")

        # 4. batch match_not_found with typo shows nearby snippet and preserves edit_index
        with self.assertRaises(WorkspaceError) as nf_ctx:
            self.workspace.prepare_batch_edit(
                "src/Sample.cs",
                ver.sha256,
                [
                    ("void First()", "void FirstOne()"),
                    ("        float neutralZone = 0.99f;\n        bool enabled = true;", "x"),
                ],
            )
        nf_msg = str(nf_ctx.exception)
        nf_code, nf_detail = classify_error("WorkspaceError", nf_msg)
        self.assertEqual(nf_code, "match_not_found")
        self.assertEqual(nf_detail.get("edit_index"), 2)
        self.assertIn("15:", nf_msg)
        self.assertIn("neutralZone = 0.12f;", nf_msg)

    def test_file_info_returns_metadata_for_normal_binary_and_large_files(self):
        (self.root / "src" / "bin.dat").write_bytes(b"\x89PNG\x00\x01\x02\x03")
        big_file = self.root / "src" / "huge.cs"
        big_file.write_text("public class Huge {}\n" * 400, encoding="utf-8")

        script = """
py_info = file_info("src/alpha.py")
bin_info = file_info("src/bin.dat")
via_handle = get_project("workspace").file_info("src/alpha.py")
result = {
    "py_info": py_info,
    "bin_info": bin_info,
    "same_sha": py_info["sha256"] == via_handle["sha256"],
}
"""
        res = run_query(self.workspace, script)["result"]
        self.assertEqual(res["py_info"]["language"], "python")
        self.assertEqual(len(res["py_info"]["sha256"]), 64)
        self.assertEqual(res["py_info"]["total_lines"], 5)
        self.assertGreater(res["py_info"]["bytes"], 0)
        self.assertTrue(res["same_sha"])

        self.assertTrue(res["bin_info"]["binary"])
        self.assertIsNone(res["bin_info"]["total_lines"])
        self.assertEqual(len(res["bin_info"]["sha256"]), 64)

        with patch.object(workspace, "FILE_LIMIT", 1024):
            large_info = run_query(self.workspace, 'file_info("src/huge.cs")')["result"]
        self.assertTrue(large_info["read_only_large"])
        self.assertIsNone(large_info["sha256"])
        self.assertIsNone(large_info["total_lines"])
        self.assertEqual(large_info["language"], "csharp")
        self.assertGreater(large_info["bytes"], 1024)

    def test_dir_tree_cache_speeds_up_scans_and_invalidates_on_writes_and_ttl(self):
        tree_dir = self.root / "Assets" / "TreeCache"
        sub_dir = tree_dir / "Sub"
        sub_dir.mkdir(parents=True)
        (tree_dir / "a.cs").write_text("TOKEN_A = 1;\n", encoding="utf-8")
        (sub_dir / "b.cs").write_text("TOKEN_B = 2;\n", encoding="utf-8")
        old_ts = time.time() - 10.0
        for p in (tree_dir / "a.cs", sub_dir / "b.cs", sub_dir, tree_dir, self.root / "Assets"):
            os.utime(p, (old_ts, old_ts))

        with patch.object(workspace, "DIR_CACHE_TTL_SECONDS", 10.0), \
                patch.object(workspace.os, "scandir", wraps=os.scandir) as spy_scandir:
            # 1. Cold search populates directory cache
            r1 = self.workspace.search_text("Assets/TreeCache", "TOKEN_A", "*.cs")
            self.assertEqual([m["path"] for m in r1["matches"]], ["Assets/TreeCache/a.cs"])
            cold_calls = spy_scandir.call_count
            self.assertEqual(cold_calls, 2)  # TreeCache + Sub

            # 2. Warm search and walk_files hit directory cache with 0 os.scandir calls
            r2 = self.workspace.search_text("Assets/TreeCache", "TOKEN_B", "*.cs")
            self.assertEqual([m["path"] for m in r2["matches"]], ["Assets/TreeCache/Sub/b.cs"])
            w1 = self.workspace.walk_files("Assets/TreeCache", "*.cs")
            self.assertEqual(w1, ["Assets/TreeCache/a.cs", "Assets/TreeCache/Sub/b.cs"])
            self.assertEqual(spy_scandir.call_count, cold_calls)

            # 3. create_file invalidates parent directory immediately
            self.workspace.create_file("Assets/TreeCache/c.cs", "TOKEN_C = 3;\n")
            w2 = self.workspace.walk_files("Assets/TreeCache", "*.cs")
            self.assertIn("Assets/TreeCache/c.cs", w2)
            self.assertGreater(spy_scandir.call_count, cold_calls)

            # 4. create_directory & move_file invalidate affected directories immediately
            self.workspace.create_directory("Assets/TreeCache/Extra")
            self.workspace.move_file("Assets/TreeCache/c.cs", "Assets/TreeCache/Extra/c_moved.cs")
            w3 = self.workspace.walk_files("Assets/TreeCache", "*.cs")
            self.assertNotIn("Assets/TreeCache/c.cs", w3)
            self.assertIn("Assets/TreeCache/Extra/c_moved.cs", w3)

            # 5. Expiring TTL forces fresh os.scandir on next call
            before_ttl_calls = spy_scandir.call_count
            with patch.object(workspace.time, "monotonic", return_value=time.monotonic() + 60.0):
                w4 = self.workspace.walk_files("Assets/TreeCache", "*.cs")
            self.assertEqual(w4, w3)
            self.assertGreater(spy_scandir.call_count, before_ttl_calls)

    def test_ripgrep_discovery_env_toggles_and_unsupported_regex_detection(self):
        fake_rg = self.root / "fake_rg.exe"
        fake_rg.write_bytes(b"")
        try:
            with patch.object(workspace, "_get_native_search", return_value=(None, None)):
                with patch.dict(os.environ, {"MCP_RG_PATH": str(fake_rg)}, clear=False):
                    os.environ.pop("MCP_DISABLE_RG", None)
                    os.environ.pop("MCP_SEARCH_BACKEND", None)
                    workspace.reset_ripgrep_cache()
                    self.assertEqual(workspace._find_ripgrep(), str(fake_rg))
                    info = workspace.search_backend_info()
                    self.assertEqual(info["backend"], "ripgrep")
                    self.assertTrue(info["rg_available"])

                with patch.dict(os.environ, {"MCP_RG_PATH": str(self.root / "missing_rg.exe")}, clear=False):
                    os.environ.pop("MCP_DISABLE_RG", None)
                    os.environ.pop("MCP_SEARCH_BACKEND", None)
                    workspace.reset_ripgrep_cache()
                    self.assertIsNone(workspace._find_ripgrep())
                    self.assertEqual(workspace.search_backend_info()["backend"], "python")

            with patch.dict(os.environ, {"MCP_RG_PATH": str(fake_rg), "MCP_DISABLE_RG": "1"}, clear=False):
                workspace.reset_ripgrep_cache()
                self.assertIsNone(workspace._find_ripgrep())

            with patch.dict(os.environ, {"MCP_RG_PATH": str(fake_rg), "MCP_SEARCH_BACKEND": "python"}, clear=False):
                os.environ.pop("MCP_DISABLE_RG", None)
                workspace.reset_ripgrep_cache()
                self.assertIsNone(workspace._find_ripgrep())

            with patch.object(workspace, "SEARCH_RG_ENABLED", False), \
                    patch.dict(os.environ, {"MCP_RG_PATH": str(fake_rg)}, clear=False):
                workspace.reset_ripgrep_cache()
                self.assertIsNone(workspace._find_ripgrep())
        finally:
            workspace.reset_ripgrep_cache()

        # Regex compatibility gate
        self.assertTrue(workspace._rg_supports_queries(("(?<=foo)bar", r"\1"), regex=False))
        self.assertTrue(workspace._rg_supports_queries((r"class (Alpha|Beta)\d+", r"(?P<id>\w+)"), regex=True))
        for bad_rx in (r"(?<=public )class", r"foo(?=bar)", r"foo(?!bar)", r"(?<!a)b", r"(\w+)\s+\1", r"\Astart", r"end\Z"):
            self.assertFalse(workspace._rg_supports_queries((bad_rx,), regex=True), bad_rx)

        # Compact brace glob builder
        self.assertEqual(workspace._rg_ext_glob(frozenset({".cs"})), "*.cs")
        self.assertEqual(workspace._rg_ext_glob(frozenset({".py", ".cs"}), negate=False), "*.{cs,py}")
        self.assertEqual(workspace._rg_ext_glob(frozenset({".png", ".jpg"}), negate=True), "!*.{jpg,png}")

    def test_ripgrep_search_argv_tiers_cyrillic_multiquery_and_security_validation(self):
        import tempfile

        # Place filter_secrets=True fixture outside sensitive OS temp dirs (e.g. C:\Windows\Temp)
        default_tmp = Path(tempfile.gettempdir()).resolve()
        sec_parent = Path(__file__).resolve().parent if workspace.is_sensitive_directory(default_tmp) else None
        sec_tmp = TemporaryDirectory(prefix="project-files-rg-sec-", dir=sec_parent)
        self.addCleanup(sec_tmp.cleanup)
        sec_root = Path(sec_tmp.name) / "workspace"
        assets = sec_root / "Assets"
        (assets / "YandexGame").mkdir(parents=True)
        (assets / "Library").mkdir(parents=True)
        (assets / "secrets").mkdir(parents=True)
        (assets / ".ssh").mkdir(parents=True)
        (assets / "99_script.cs").write_text(
            "// АВТОМАСТЕРСКАЯ TOKEN_ANY\n// second TOKEN_ANY\n// third TOKEN_ANY\n",
            encoding="utf-8",
        )
        (assets / "00_data.json").write_text('{"k": "TOKEN_ANY"}\n', encoding="utf-8")
        (assets / "01_panel.prefab").write_text("m_Name: TOKEN_PREFAB TOKEN_ANY\n", encoding="utf-8")
        (assets / "00_noise.meta").write_text("guid: TOKEN_META\n", encoding="utf-8")
        (assets / "YandexGame" / "sdk.cs").write_text("// TOKEN_ANY in excluded dir\n", encoding="utf-8")
        (assets / "Library" / "cache.cs").write_text("// TOKEN_ANY in skip dir\n", encoding="utf-8")
        (assets / "secrets" / ".env").write_text("API_KEY=TOKEN_ANY\n", encoding="utf-8")
        (assets / ".ssh" / "id_rsa").write_text("TOKEN_ANY SSH KEY\n", encoding="utf-8")
        outside_file = sec_root.parent / "outside_hardlink_rg.cs"
        outside_file.write_text("// TOKEN_ANY outside\n", encoding="utf-8")
        hardlink_path = assets / "hardlink.cs"
        os.link(outside_file, hardlink_path)

        def _rg_match(rel_path: str, line_no: int, text: str) -> bytes:
            return (json.dumps({
                "type": "match",
                "data": {
                    "path": {"text": rel_path},
                    "lines": {"text": text + "\n"},
                    "line_number": line_no,
                },
            }) + "\n").encode("utf-8")

        def _rg_summary(searches: int, bytes_searched: int) -> bytes:
            return (json.dumps({
                "type": "summary",
                "data": {"stats": {"searches": searches, "bytes_searched": bytes_searched}},
            }) + "\n").encode("utf-8")

        class _FakeProc:
            def __init__(self, lines: list[bytes], returncode: int = 0):
                self.stdout = _FakeStdout(lines)
                self._rc = returncode
                self.killed = False
                self.terminated = False

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                return self._rc

        class _FakeStdout:
            def __init__(self, lines: list[bytes]):
                self._lines = list(lines)
                self._idx = 0
                self.closed = False

            def __iter__(self):
                return self

            def __next__(self):
                if self._idx >= len(self._lines):
                    raise StopIteration
                val = self._lines[self._idx]
                self._idx += 1
                return val

            def close(self):
                self.closed = True

        recorded_argvs: list[list[str]] = []
        scripted_procs: list[_FakeProc] = []

        def _fake_popen(argv, **kwargs):
            recorded_argvs.append(list(argv))
            return scripted_procs.pop(0)

        fake_rg = sec_root / "fake_rg.exe"
        fake_rg.write_bytes(b"")
        ws_sec = Workspace(sec_root, filter_secrets=True)

        try:
            with patch.dict(os.environ, {"MCP_RG_PATH": str(fake_rg), "MCP_SEARCH_BACKEND": "ripgrep"}, clear=False):
                os.environ.pop("MCP_DISABLE_RG", None)
                workspace.reset_ripgrep_cache()

                # 1. Tier 1 fills max_matches=2 -> Tier 2/3 never spawned; forbidden paths filtered out by post-validation!
                scripted_procs[:] = [
                    _FakeProc([
                        _rg_match("../outside_hardlink_rg.cs", 1, "// TOKEN_ANY outside"),
                        _rg_match(".git/config", 1, "TOKEN_ANY"),
                        _rg_match("Library/cache.cs", 1, "// TOKEN_ANY in skip dir"),
                        _rg_match("YandexGame/sdk.cs", 1, "// TOKEN_ANY in excluded dir"),
                        _rg_match("secrets/.env", 1, "API_KEY=TOKEN_ANY"),
                        _rg_match(".ssh/id_rsa", 1, "TOKEN_ANY SSH KEY"),
                        _rg_match("hardlink.cs", 1, "// TOKEN_ANY outside"),
                        _rg_match("99_script.cs", 1, "// АВТОМАСТЕРСКАЯ TOKEN_ANY"),
                        _rg_match("99_script.cs", 2, "// second TOKEN_ANY"),
                        _rg_match("99_script.cs", 3, "// third TOKEN_ANY"),
                        _rg_summary(5, 2048),
                    ]),
                ]
                with patch.object(workspace.subprocess, "Popen", side_effect=_fake_popen):
                    res = ws_sec.search_text(
                        "Assets",
                        ["авТОмастерская", "TOKEN_ANY"],
                        "*",
                        max_matches=2,
                        exclude=["Assets/YandexGame/*"],
                    )
                # Only 1 pass (Tier 1 code) ran because max_matches=2 was filled immediately
                self.assertEqual(len(recorded_argvs), 1)
                argv0 = recorded_argvs[0]
                self.assertIn("--no-config", argv0)
                self.assertIn("--no-ignore", argv0)
                self.assertIn("--hidden", argv0)
                self.assertIn("--ignore-case", argv0)
                self.assertIn("--fixed-strings", argv0)
                self.assertNotIn("--follow", argv0)
                self.assertNotIn("-L", argv0)
                self.assertEqual(argv0[-2:], ["--", "."])
                # Positive --iglob must precede negative --iglob exclusions
                iglob_vals = [argv0[i + 1] for i in range(len(argv0) - 1) if argv0[i] == "--iglob"]
                first_neg = next(i for i, g in enumerate(iglob_vals) if g.startswith("!"))
                last_pos = max(i for i, g in enumerate(iglob_vals) if not g.startswith("!"))
                self.assertLess(last_pos, first_neg)
                self.assertIn("!library/", iglob_vals)
                self.assertIn("!yandexgame/", iglob_vals)
                # Only validated 99_script.cs hits survive (forbidden/secret/hardlink/excluded all blocked)
                self.assertTrue(res["truncated"])
                self.assertEqual(res["truncated_reason"], "max_matches")
                self.assertEqual(
                    [(m["path"], m["line"], m["query"]) for m in res["matches"]],
                    [
                        ("Assets/99_script.cs", 1, "авТОмастерская"),
                        ("Assets/99_script.cs", 1, "TOKEN_ANY"),
                    ],
                )

                # 2. Tiered fallback when Tier 1 has 0 matches -> reaches Tier 2 (.prefab)
                #    Heavy tiers pass pre-budgeted file paths and skip empty tiers (Tier 3 heavy has 0 files)
                recorded_argvs.clear()
                scripted_procs[:] = [
                    _FakeProc([_rg_summary(1, 200)], returncode=1),  # Tier 1 code
                    _FakeProc([_rg_summary(1, 100)], returncode=1),  # Tier 1 data
                    _FakeProc([_rg_match("01_panel.prefab", 1, "m_Name: TOKEN_PREFAB TOKEN_ANY"), _rg_summary(1, 300)], returncode=0),  # Tier 2
                    _FakeProc([_rg_summary(1, 50)], returncode=1),   # Tier 3 meta
                ]
                with patch.object(workspace.subprocess, "Popen", side_effect=_fake_popen):
                    res_t2, used_bytes = ws_sec.search_text_with_bytes("Assets", "TOKEN_PREFAB", "*", max_matches=5)
                self.assertEqual(len(recorded_argvs), 4)
                self.assertEqual(recorded_argvs[2][-2:], ["--", "01_panel.prefab"])
                self.assertEqual(recorded_argvs[3][-2:], ["--", "00_noise.meta"])
                self.assertFalse(res_t2["truncated"])
                self.assertEqual([m["path"] for m in res_t2["matches"]], ["Assets/01_panel.prefab"])
                self.assertEqual(used_bytes, 650)

                # 3. max_per_file cap respected on ripgrep path
                recorded_argvs.clear()
                scripted_procs[:] = [
                    _FakeProc([
                        _rg_match("99_script.cs", 1, "// АВТОМАСТЕРСКАЯ TOKEN_ANY"),
                        _rg_match("99_script.cs", 2, "// second TOKEN_ANY"),
                        _rg_match("99_script.cs", 3, "// third TOKEN_ANY"),
                        _rg_summary(1, 128),
                    ]),
                ]
                with patch.object(workspace.subprocess, "Popen", side_effect=_fake_popen):
                    res_pf = ws_sec.search_text("Assets", "TOKEN_ANY", "*.cs", max_matches=10, max_per_file=2)
                self.assertEqual(len(res_pf["matches"]), 2)
                self.assertEqual([m["line"] for m in res_pf["matches"]], [1, 2])
                self.assertIn("--max-count", recorded_argvs[0])
                mc_idx = recorded_argvs[0].index("--max-count")
                self.assertEqual(recorded_argvs[0][mc_idx + 1], "2")
        finally:
            workspace.reset_ripgrep_cache()

    def test_ripgrep_cumulative_tier_budget_mixed_globs_and_max_bytes_enforcement(self):
        heavy_dir = self.root / "HeavyRg"
        heavy_dir.mkdir(parents=True)
        (heavy_dir / "code_hit.cs").write_text("// BUDGET_CODE_TOK\n", encoding="utf-8")
        # 10 prefabs × ~12 KiB = ~120 KiB total (each individually < 30 KiB budget, but sum >> 30 KiB)
        pad_prefab = "# prefab_padding_line_0123456789\n" * 360  # ~12 KiB
        for i in range(10):
            (heavy_dir / f"p_{i:02d}.prefab").write_text(
                f"m_Name: Prefab_{i}\nBUDGET_PREFAB_TOK\n" + pad_prefab,
                encoding="utf-8",
            )
        (heavy_dir / "noise.meta").write_text("guid: BUDGET_META_TOK\n", encoding="utf-8")

        # 1. _chunk_rg_file_args keeps Windows command lines strictly bounded
        many_paths = [f"Assets/SubFolder/Item_{i:04d}.prefab" for i in range(60)]
        chunks = workspace._chunk_rg_file_args(many_paths, max_chars=400, max_files=25)
        self.assertGreater(len(chunks), 2)
        self.assertEqual([p for ch in chunks for p in ch], many_paths)
        for ch in chunks:
            self.assertLessEqual(len(ch), 25)
            self.assertLessEqual(sum(len(p) + 4 for p in ch), 400)

        def _rg_match(rel_path: str, line_no: int, text: str) -> bytes:
            return (json.dumps({
                "type": "match",
                "data": {
                    "path": {"text": rel_path},
                    "lines": {"text": text + "\n"},
                    "line_number": line_no,
                },
            }) + "\n").encode("utf-8")

        def _rg_summary(searches: int, bytes_searched: int) -> bytes:
            return (json.dumps({
                "type": "summary",
                "data": {"stats": {"searches": searches, "bytes_searched": bytes_searched}},
            }) + "\n").encode("utf-8")

        import io

        class _MockProc:
            def __init__(self, lines: list[bytes], rc: int = 0):
                self.stdout = io.BytesIO(b"".join(lines))
                self._rc = rc
            def terminate(self): pass
            def kill(self): pass
            def wait(self, timeout=None): return self._rc

        fake_rg = self.root / "fake_rg_budget.exe"
        fake_rg.write_bytes(b"")
        recorded_argvs: list[list[str]] = []

        def _make_smart_popen():
            def _popen(argv, **kwargs):
                recorded_argvs.append(list(argv))
                sep = argv.index("--")
                targets = argv[sep + 1:]
                # Simulate rg scanning ONLY the files passed (or '.' for Tier 1)
                if targets == ["."]:
                    if any("*.{" in a and "cs" in a and not a.startswith("!") for a in argv) or "*.cs" in argv:
                        return _MockProc([_rg_match("code_hit.cs", 1, "// BUDGET_CODE_TOK"), _rg_summary(1, 20)], 0)
                    return _MockProc([_rg_summary(0, 0)], 1)
                total_b = sum((heavy_dir / t).stat().st_size for t in targets)
                out_lines = [_rg_match(targets[0], 2, "BUDGET_PREFAB_TOK")] if targets else []
                out_lines.append(_rg_summary(len(targets), total_b))
                return _MockProc(out_lines, 0 if targets else 1)
            return _popen

        try:
            with patch.dict(os.environ, {"MCP_RG_PATH": str(fake_rg), "MCP_SEARCH_BACKEND": "ripgrep"}, clear=False):
                os.environ.pop("MCP_DISABLE_RG", None)
                workspace.reset_ripgrep_cache()

                # 2. glob="*" with Tier 1 hit + Tier 2 followup budget 30 KiB:
                #    only <= 30 KiB of prefabs passed to rg, Tier 3 skipped, truncated_reason='tier_budget'
                recorded_argvs.clear()
                with patch.object(workspace, "SEARCH_TIER2_FOLLOWUP_BYTES", 30_000), \
                        patch.object(workspace, "SEARCH_TIER3_FOLLOWUP_BYTES", 8_000), \
                        patch.object(workspace.subprocess, "Popen", side_effect=_make_smart_popen()):
                    res_t2cap, bytes_t2cap = self.workspace.search_text_with_bytes(
                        "HeavyRg", ["BUDGET_CODE_TOK", "BUDGET_PREFAB_TOK"], "*", max_matches=20
                    )
                self.assertTrue(res_t2cap["truncated"])
                self.assertEqual(res_t2cap["truncated_reason"], "tier_budget")
                self.assertGreater(res_t2cap.get("skipped_heavy_files", 0), 0)
                self.assertLessEqual(bytes_t2cap, 30_500)
                # Tier 1 code + Tier 1 data + Tier 2 (budgeted) -> Tier 3 NOT spawned!
                self.assertEqual(len(recorded_argvs), 3)
                t2_targets = recorded_argvs[2][recorded_argvs[2].index("--") + 1:]
                self.assertGreaterEqual(len(t2_targets), 1)
                self.assertLess(len(t2_targets), 10)
                self.assertTrue(all(t.endswith(".prefab") for t in t2_targets))

                # 3. Mixed explicit glob=['*.cs', '*.prefab'] enforces SEARCH_YAML_MAX_BYTES on prefabs
                #    while still returning .cs hits
                recorded_argvs.clear()
                with patch.object(workspace, "SEARCH_YAML_MAX_BYTES", 30_000), \
                        patch.object(workspace.subprocess, "Popen", side_effect=_make_smart_popen()):
                    res_mix, bytes_mix = self.workspace.search_text_with_bytes(
                        "HeavyRg", ["BUDGET_CODE_TOK", "BUDGET_PREFAB_TOK"], ["*.cs", "*.prefab"], max_matches=20
                    )
                self.assertTrue(res_mix["truncated"])
                self.assertEqual(res_mix["truncated_reason"], "tier_budget")
                self.assertGreater(res_mix.get("skipped_heavy_files", 0), 0)
                self.assertLessEqual(bytes_mix, 30_500)
                self.assertIn("HeavyRg/code_hit.cs", [m["path"] for m in res_mix["matches"]])

                # 4. Explicit max_bytes=28_000 enforces hard cumulative byte_limit across prefabs
                recorded_argvs.clear()
                with patch.object(workspace.subprocess, "Popen", side_effect=_make_smart_popen()):
                    res_mb, bytes_mb = self.workspace.search_text_with_bytes(
                        "HeavyRg", "BUDGET_PREFAB_TOK", "*.prefab", max_matches=20, max_bytes=28_000
                    )
                self.assertTrue(res_mb["truncated"])
                self.assertEqual(res_mb["truncated_reason"], "byte_limit")
                self.assertLessEqual(bytes_mb, 28_000)

                # 5. Unclipped heavy pass spanning >1 argv chunk collapses to ONE rg --iglob ... -- . process
                meta_many = self.root / "ManyMetaRg"
                meta_many.mkdir(parents=True)
                for i in range(18):
                    (meta_many / f"m_{i:02d}.meta").write_text(
                        f"guid: META_SINGLE_PROC_{i}\n", encoding="utf-8"
                    )
                recorded_argvs.clear()

                def _single_proc_popen(argv, **kwargs):
                    recorded_argvs.append(list(argv))
                    return _MockProc(
                        [_rg_match("m_07.meta", 1, "guid: META_SINGLE_PROC_7"), _rg_summary(18, 450)],
                        0,
                    )

                with patch.object(workspace, "SEARCH_RG_ARG_MAX_FILES", 5), \
                        patch.object(workspace.subprocess, "Popen", side_effect=_single_proc_popen):
                    res_meta, bytes_meta = self.workspace.search_text_with_bytes(
                        "ManyMetaRg", "META_SINGLE_PROC_7", "*.meta", max_matches=10
                    )
                self.assertEqual(len(recorded_argvs), 1)
                self.assertEqual(recorded_argvs[0][-2:], ["--", "."])
                self.assertIn("*.meta", recorded_argvs[0])
                self.assertFalse(res_meta["truncated"])
                self.assertEqual([m["path"] for m in res_meta["matches"]], ["ManyMetaRg/m_07.meta"])
                self.assertEqual(bytes_meta, 450)

            # 6. Live e2e check with real rg if installed
            workspace.reset_ripgrep_cache()
            if workspace._find_ripgrep():
                with patch.dict(os.environ, {"MCP_SEARCH_BACKEND": "ripgrep"}, clear=False):
                    workspace.reset_ripgrep_cache()
                    with patch.object(workspace, "SEARCH_YAML_MAX_BYTES", 30_000):
                        live_res, live_bytes = self.workspace.search_text_with_bytes(
                            "HeavyRg", "BUDGET_PREFAB_TOK", "*.prefab", max_matches=20
                        )
                    self.assertTrue(live_res["truncated"])
                    self.assertEqual(live_res["truncated_reason"], "tier_budget")
                    self.assertLessEqual(live_bytes, 30_000)
                    self.assertGreaterEqual(len(live_res["matches"]), 1)

                    with patch.object(workspace, "SEARCH_RG_ARG_MAX_FILES", 5):
                        live_meta, _ = self.workspace.search_text_with_bytes(
                            "ManyMetaRg", "META_SINGLE_PROC_7", "*.meta", max_matches=10
                        )
                    self.assertFalse(live_meta["truncated"])
                    self.assertEqual([m["path"] for m in live_meta["matches"]], ["ManyMetaRg/m_07.meta"])
        finally:
            workspace.reset_ripgrep_cache()

    def test_ripgrep_fallback_to_python_on_errors_unsupported_regex_and_small_dirs(self):
        fake_rg = self.root / "fake_rg.exe"
        fake_rg.write_bytes(b"")
        (self.root / "src" / "sample.cs").write_text("public class HeroLookbehind {}\n", encoding="utf-8")

        try:
            # 1. Small dir (< SEARCH_RG_MIN_ENTRIES) in auto mode stays on Python without spawning rg
            with patch.dict(os.environ, {"MCP_RG_PATH": str(fake_rg)}, clear=False):
                os.environ.pop("MCP_DISABLE_RG", None)
                os.environ.pop("MCP_SEARCH_BACKEND", None)
                workspace.reset_ripgrep_cache()
                with patch.object(workspace.subprocess, "Popen") as mock_popen:
                    r_small = self.workspace.search_text("src", "HeroLookbehind", "*.cs")
                self.assertEqual(mock_popen.call_count, 0)
                self.assertEqual([m["path"] for m in r_small["matches"]], ["src/sample.cs"])

            # 2. Unsupported regex (lookbehind) bypasses rg even in forced ripgrep mode -> Python succeeds
            with patch.dict(os.environ, {"MCP_RG_PATH": str(fake_rg), "MCP_SEARCH_BACKEND": "ripgrep"}, clear=False):
                workspace.reset_ripgrep_cache()
                with patch.object(workspace.subprocess, "Popen") as mock_popen:
                    r_lb = self.workspace.search_text("src", r"(?<=public )class HeroLookbehind", "*.cs", regex=True)
                self.assertEqual(mock_popen.call_count, 0)
                self.assertEqual([m["path"] for m in r_lb["matches"]], ["src/sample.cs"])

                # 3. rg exit code 2 without summary -> transparent fallback to Python
                import io

                class _ErrProc:
                    def __init__(self, payload: bytes = b"", rc: int = 2):
                        self.stdout = io.BytesIO(payload)
                        self._rc = rc
                    def kill(self): pass
                    def terminate(self): pass
                    def wait(self, timeout=None): return self._rc

                with patch.object(workspace.subprocess, "Popen", return_value=_ErrProc(b"", 2)):
                    r_rc2 = self.workspace.search_text("src", "HeroLookbehind", "*.cs")
                self.assertEqual([m["path"] for m in r_rc2["matches"]], ["src/sample.cs"])

                # 3b. Malformed JSON from rg -> transparent fallback to Python
                with patch.object(workspace.subprocess, "Popen", return_value=_ErrProc(b"not-json\n", 0)):
                    r_badjson = self.workspace.search_text("src", "HeroLookbehind", "*.cs")
                self.assertEqual([m["path"] for m in r_badjson["matches"]], ["src/sample.cs"])
                self.assertEqual([m["path"] for m in r_rc2["matches"]], ["src/sample.cs"])

                # 4. Popen OSError -> transparent fallback to Python
                with patch.object(workspace.subprocess, "Popen", side_effect=OSError("cannot exec")):
                    r_oserr = self.workspace.search_text("src", "HeroLookbehind", "*.cs")
                self.assertEqual([m["path"] for m in r_oserr["matches"]], ["src/sample.cs"])
        finally:
            workspace.reset_ripgrep_cache()

    def test_ripgrep_live_end_to_end_parity_when_installed(self):
        workspace.reset_ripgrep_cache()
        rg_bin = workspace._find_ripgrep()
        if not rg_bin:
            # Environment has no rg installed; verify graceful fallback to Python works cleanly
            res = self.workspace.search_text("src", "def add", "*.py")
            self.assertEqual([m["path"] for m in res["matches"]], ["src/alpha.py"])
            return

        parity_dir = self.root / "Parity"
        (parity_dir / "SkipMe").mkdir(parents=True)
        (parity_dir / "a_code.cs").write_text(
            "public class GarageView {\n    string title = \"АВТОМАСТЕРСКАЯ\";\n    int val = 42;\n}\n",
            encoding="utf-8",
        )
        (parity_dir / "b_utf16.cs").write_bytes("// utf16\r\nАВТОМАСТЕРСКАЯ_U16\r\n".encode("utf-16"))
        (parity_dir / "c_bin.cs").write_bytes("АВТОМАСТЕРСКАЯ".encode("utf-8") + b"\x00BINARY")
        (parity_dir / "d_scene.unity").write_text("m_Name: АВТОМАСТЕРСКАЯ_SCENE\n", encoding="utf-8")
        (parity_dir / "SkipMe" / "ignored.cs").write_text("АВТОМАСТЕРСКАЯ\n", encoding="utf-8")

        cases = [
            ("АВТОМАСТЕРСКАЯ", "*.cs", False, ("Parity/SkipMe/*",), 20, None),
            (["автомастерская", "GarageView"], "*.cs", False, ("Parity/SkipMe/*",), 20, None),
            (r"class\s+garage\w+", "*.cs", True, ("Parity/SkipMe/*",), 20, None),
            ("АВТОМАСТЕРСКАЯ", "*", False, ("Parity/SkipMe/*",), 20, 1),
        ]
        try:
            for query, glob_pat, is_rx, excl, max_m, max_pf in cases:
                with patch.dict(os.environ, {"MCP_SEARCH_BACKEND": "python"}, clear=False):
                    workspace.reset_ripgrep_cache()
                    py_res = self.workspace.search_text(
                        "Parity", query, glob_pat, max_matches=max_m, regex=is_rx, exclude=excl, max_per_file=max_pf
                    )
                with patch.dict(os.environ, {"MCP_SEARCH_BACKEND": "ripgrep"}, clear=False):
                    workspace.reset_ripgrep_cache()
                    rg_res = self.workspace.search_text(
                        "Parity", query, glob_pat, max_matches=max_m, regex=is_rx, exclude=excl, max_per_file=max_pf
                    )
                self.assertEqual(rg_res["matches"], py_res["matches"], (query, glob_pat))
                self.assertEqual(rg_res["truncated"], py_res["truncated"], (query, glob_pat))
        finally:
            workspace.reset_ripgrep_cache()

    def test_match_not_found_error_includes_compact_diff_for_close_snippet(self):
        target = self.root / "src" / "diff_target.cs"
        target.write_text(
            "public class DemoView\n{\n    public int Speed = 10;\n    public bool Active = true;\n}\n",
            encoding="utf-8",
        )
        ver = self.workspace.read_version_with_bytes("src/diff_target.cs")[0]
        with self.assertRaises(WorkspaceError) as ctx:
            self.workspace.prepare_edit(
                "src/diff_target.cs",
                ver["sha256"],
                "    public int Speed = 25;\n    public bool Active = true;",
                "    public int Speed = 30;\n    public bool Active = true;",
            )
        msg = str(ctx.exception)
        self.assertIn("Ближайший фрагмент", msg)
        self.assertIn("схожесть", msg)
        self.assertIn("Отличия (- old_text / + файл):", msg)
        self.assertIn("Speed = 25", msg)
        self.assertIn("Speed = 10", msg)

        # Extra longest line in old_text still localizes via secondary anchor + window +-1
        with self.assertRaises(WorkspaceError) as ctx2:
            self.workspace.prepare_edit(
                "src/diff_target.cs",
                ver["sha256"],
                "    // extra non-existent very long comment line that would break single-anchor\n    public int Speed = 10;\n    public bool Active = true;",
                "    public int Speed = 99;",
            )
        msg2 = str(ctx2.exception)
        self.assertIn("Ближайший фрагмент", msg2)
        self.assertIn("public int Speed = 10;", msg2)

    def test_rust_in_process_search_backend_priority_delegation_and_fallback(self):
        (self.root / "src" / "rust_a.cs").write_text("public class TurboEngine { int Speed = 77; }\n", encoding="utf-8")
        (self.root / "src" / "rust_b.cs").write_text("public class TurboWheel { int Speed = 88; }\n", encoding="utf-8")
        calls: list[dict] = []

        def _fake_rust_search(files, queries, *, regex=False, max_matches=50, max_per_file=50, timeout_secs=15.0):
            calls.append({
                "files": list(files),
                "queries": list(queries),
                "regex": regex,
                "max_matches": max_matches,
                "max_per_file": max_per_file,
            })
            hits = []
            for _abs, rel, _sz in files:
                if rel.endswith("rust_a.cs"):
                    hits.append({"path": rel, "line": 1, "text": "public class TurboEngine { int Speed = 77; }"})
            return {
                "backend": "rust",
                "visited": len(files),
                "read_bytes": sum(sz for _, _, sz in files),
                "truncated_reason": None,
                "matches": hits[:max_matches],
            }

        try:
            # 1. Priority chain: rust beats ripgrep in auto mode and skips rg subprocess completely
            with patch.object(workspace, "_get_native_search", return_value=(_fake_rust_search, "0.2.0")):
                info = workspace.search_backend_info()
                self.assertEqual(info["backend"], "rust")
                self.assertTrue(info["rust_available"])
                self.assertEqual(info["rust_version"], "0.2.0")

                with patch.object(Workspace, "_search_with_ripgrep", side_effect=AssertionError("rg must not run when rust active")):
                    res = self.workspace.search_text("src", "TurboEngine", "*.cs")
                self.assertEqual(len(calls), 1)
                self.assertEqual(len(res["matches"]), 1)
                self.assertEqual(res["matches"][0]["path"], "src/rust_a.cs")
                self.assertFalse(res["truncated"])

            # 2. Fallback to Python if Rust search_files raises ValueError
            def _failing_rust_search(*_args, **_kwargs):
                raise ValueError("simulated rust regex error")

            with patch.object(workspace, "_get_native_search", return_value=(_failing_rust_search, "0.2.0")):
                res_fb = self.workspace.search_text("src", "TurboWheel", "*.cs")
            self.assertEqual(len(res_fb["matches"]), 1)
            self.assertEqual(res_fb["matches"][0]["path"], "src/rust_b.cs")

            # 3. MCP_SEARCH_BACKEND=rust disables rg.exe fallback lookup
            with patch.dict(os.environ, {"MCP_SEARCH_BACKEND": "rust"}, clear=False):
                os.environ.pop("MCP_DISABLE_RG", None)
                workspace.reset_ripgrep_cache()
                self.assertEqual(workspace._rg_backend_mode(), "rust")
                self.assertIsNone(workspace._find_ripgrep())

            # 4. Live smoke parity check if _mcp_fastcore.search_files is compiled in this environment
            workspace.reset_ripgrep_cache()
            live_fn, _ = workspace._get_native_search()
            if live_fn is not None:
                with patch.dict(os.environ, {"MCP_SEARCH_BACKEND": "rust"}, clear=False):
                    workspace.reset_ripgrep_cache()
                    rust_res = self.workspace.search_text("src", "Turbo", "*.cs")
                with patch.dict(os.environ, {"MCP_SEARCH_BACKEND": "python"}, clear=False):
                    workspace.reset_ripgrep_cache()
                    py_res = self.workspace.search_text("src", "Turbo", "*.cs")
                self.assertEqual(rust_res["matches"], py_res["matches"])
        finally:
            workspace.reset_ripgrep_cache()

    def test_search_text_files_only_and_safe_delete_file_to_trash(self):
        (self.root / "src" / "multi_a.py").write_text("NEEDLE = 1\nNEEDLE = 2\nNEEDLE = 3\n", encoding="utf-8")
        (self.root / "src" / "multi_b.py").write_text("OTHER = 0\nNEEDLE = 4\n", encoding="utf-8")

        res = self.workspace.search_text("src", "NEEDLE", "*.py", max_matches=5, files_only=True)
        self.assertTrue(res["files_only"])
        self.assertEqual(sorted(res["files"]), ["src/multi_a.py", "src/multi_b.py"])
        self.assertEqual(len(res["matches"]), 2)
        self.assertNotIn("text", res["matches"][0])
        by_path = {m["path"]: m for m in res["matches"]}
        self.assertEqual(by_path["src/multi_a.py"], {"path": "src/multi_a.py", "line": 1, "count": 3})
        self.assertEqual(by_path["src/multi_b.py"], {"path": "src/multi_b.py", "line": 2, "count": 1})
        self.assertEqual(res["total_matches"], 4)

        # Single-file files_only counts all occurrences without truncating on max_matches=1
        single_res = self.workspace.search_text("src/multi_a.py", "NEEDLE", max_matches=1, files_only=True)
        self.assertTrue(single_res["files_only"])
        self.assertFalse(single_res["truncated"])
        self.assertEqual(single_res["files"], ["src/multi_a.py"])
        self.assertEqual(single_res["matches"], [{"path": "src/multi_a.py", "line": 1, "count": 3}])
        self.assertEqual(single_res["total_matches"], 3)

        # Multi-query files_only counts hits across queries and preserves first query
        multi_res = self.workspace.search_text("src", ["NEEDLE", "OTHER"], "*.py", max_matches=5, files_only=True)
        multi_by_path = {m["path"]: m for m in multi_res["matches"]}
        self.assertEqual(multi_by_path["src/multi_a.py"]["count"], 3)
        self.assertEqual(multi_by_path["src/multi_a.py"]["query"], "NEEDLE")
        self.assertEqual(multi_by_path["src/multi_b.py"]["count"], 2)
        self.assertEqual(multi_by_path["src/multi_b.py"]["query"], "OTHER")
        self.assertEqual(multi_res["total_matches"], 5)

        # Native Rust files_only delegation + legacy .pyd fallback without files_only kwarg
        rust_fo_calls: list[dict] = []

        def _fake_rust_fo(files, queries, *, regex=False, max_matches=50, max_per_file=50, timeout_secs=15.0, files_only=False):
            rust_fo_calls.append({"files_only": files_only, "queries": list(queries)})
            return {
                "backend": "rust",
                "visited": len(files),
                "read_bytes": sum(sz for _, _, sz in files),
                "truncated_reason": None,
                "files_only": files_only,
                "matches": [
                    {"path": "src/multi_a.py", "line": 1, "count": 3},
                    {"path": "src/multi_b.py", "line": 2, "count": 1},
                ],
            }

        def _fake_rust_legacy(files, queries, *, regex=False, max_matches=50, max_per_file=50, timeout_secs=15.0):
            raise AssertionError("legacy Rust without files_only must not be called for files_only=True")

        try:
            with patch.object(workspace, "_get_native_search", return_value=(_fake_rust_fo, "0.3.0")):
                info_fo = workspace.search_backend_info()
                self.assertTrue(info_fo["rust_files_only"])
                res_rust_fo = self.workspace.search_text("src", "NEEDLE", "*.py", max_matches=5, files_only=True)
            self.assertEqual(rust_fo_calls, [{"files_only": True, "queries": ["NEEDLE"]}])
            self.assertEqual(res_rust_fo["total_matches"], 4)
            self.assertEqual(res_rust_fo["matches"][0]["count"], 3)

            with patch.object(workspace, "_get_native_search", return_value=(_fake_rust_legacy, "0.2.0")):
                info_old = workspace.search_backend_info()
                self.assertFalse(info_old["rust_files_only"])
                res_fallback_fo = self.workspace.search_text("src", "NEEDLE", "*.py", max_matches=5, files_only=True)
            self.assertEqual(res_fallback_fo["total_matches"], 4)
            self.assertEqual({m["path"]: m["count"] for m in res_fallback_fo["matches"]}, {"src/multi_a.py": 3, "src/multi_b.py": 1})

            # Parity check across python and ripgrep (if installed)
            with patch.dict(os.environ, {"MCP_SEARCH_BACKEND": "python"}, clear=False):
                workspace.reset_ripgrep_cache()
                py_fo = self.workspace.search_text("src", "NEEDLE", "*.py", max_matches=5, files_only=True)
            self.assertEqual(py_fo["total_matches"], 4)
            with patch.dict(os.environ, {"MCP_SEARCH_BACKEND": "ripgrep"}, clear=False):
                workspace.reset_ripgrep_cache()
                if workspace._find_ripgrep() is not None:
                    rg_fo = self.workspace.search_text("src", "NEEDLE", "*.py", max_matches=5, files_only=True)
                    self.assertEqual(rg_fo["matches"], py_fo["matches"])
                    self.assertEqual(rg_fo["total_matches"], py_fo["total_matches"])
        finally:
            workspace.reset_ripgrep_cache()

        preview = self.workspace.preview_delete_file("src/multi_b.py")
        self.assertFalse(preview["written"])
        self.assertTrue(preview["would_trash"])
        self.assertTrue((self.root / "src" / "multi_b.py").is_file())

        deleted = self.workspace.delete_file("src/multi_b.py")
        self.assertFalse((self.root / "src" / "multi_b.py").exists())
        self.assertTrue(deleted["trash_path"].startswith(".mcp_trash/"))
        self.assertTrue((self.root / deleted["trash_path"]).is_file())
        # .mcp_trash is excluded from subsequent searches
        after = self.workspace.search_text(".", "NEEDLE", "*.py", files_only=True)
        self.assertEqual(after["files"], ["src/multi_a.py"])
        self.assertEqual(after["total_matches"], 3)
        with self.assertRaises(WorkspaceError):
            self.workspace.delete_file(deleted["trash_path"])

    def test_cascading_match_rstrip_and_indent_adjusted_modes(self):
        target = self.root / "src" / "cascade.py"
        target.write_text(
            "def first():\n"
            "    value = 1   \n"
            "    return value\n"
            "\n"
            "def second():\n"
            "        if True:\n"
            "            total = 10\n"
            "\n"
            "            return total\n"
            "\n"
            "def dup_a():\n"
            "        flag = True\n"
            "        return flag\n"
            "\n"
            "def dup_b():\n"
            "        flag = True\n"
            "        return flag\n",
            encoding="utf-8",
        )
        ver = self.workspace._read("src/cascade.py")

        # 1. rstrip fallback ignores trailing horizontal spaces when match is unique
        rs_edit = self.workspace.prepare_edit(
            "src/cascade.py",
            ver.sha256,
            "    value = 1\n    return value",
            "    value = 2\n    return value",
        )
        self.assertEqual(rs_edit.match_mode, "rstrip")
        self.assertIn("    value = 2\n    return value", rs_edit.after.decode("utf-8").replace("\r\n", "\n"))

        # 2. indent_adjusted preserves nested relative indentation and blank lines
        ia_edit = self.workspace.prepare_edit(
            "src/cascade.py",
            ver.sha256,
            "    if True:\n        total = 10\n\n        return total",
            "    if True:\n        total = 42\n\n        return total + 1",
        )
        self.assertEqual(ia_edit.match_mode, "indent_adjusted")
        ia_after = ia_edit.after.decode("utf-8").replace("\r\n", "\n")
        self.assertIn(
            "        if True:\n            total = 42\n\n            return total + 1",
            ia_after,
        )

        # 3. incompatible base indent in new_text rejects indent_adjusted safely
        with self.assertRaises(WorkspaceError) as bad_new_ctx:
            self.workspace.prepare_edit(
                "src/cascade.py",
                ver.sha256,
                "    if True:\n        total = 10\n\n        return total",
                "if True:\n    total = 99",
            )
        self.assertEqual(classify_error("WorkspaceError", str(bad_new_ctx.exception))[0], "match_not_found")

        # 4. ambiguous indent_adjusted fails without near_line and succeeds with near_line
        with self.assertRaises(WorkspaceError) as amb_ia_ctx:
            self.workspace.prepare_edit(
                "src/cascade.py",
                ver.sha256,
                "    flag = True\n    return flag",
                "    flag = False\n    return flag",
            )
        amb_ia_msg = str(amb_ia_ctx.exception)
        self.assertIn("сдвиг", amb_ia_msg)
        self.assertEqual(classify_error("WorkspaceError", amb_ia_msg)[0], "ambiguous_match")

        near_ia = self.workspace.prepare_edit(
            "src/cascade.py",
            ver.sha256,
            "    flag = True\n    return flag",
            "    flag = False\n    return flag",
            near_line=16,
        )
        self.assertEqual(near_ia.match_mode, "indent_adjusted")
        near_after = near_ia.after.decode("utf-8").replace("\r\n", "\n")
        self.assertIn("def dup_a():\n        flag = True", near_after)
        self.assertIn("def dup_b():\n        flag = False", near_after)

        # 5. batch mixing exact, rstrip, and indent_adjusted reports summary mode="mixed" and per-edit match_modes
        batch_edit = self.workspace.prepare_batch_edit(
            "src/cascade.py",
            ver.sha256,
            [
                ("def first():", "def first_v2():"),
                ("    value = 1\n    return value", "    value = 5\n    return value"),
                ("    if True:\n        total = 10\n\n        return total", "    if True:\n        total = 55\n\n        return total"),
            ],
        )
        self.assertEqual(batch_edit.match_mode, "mixed")
        self.assertEqual(batch_edit.match_modes, ("exact", "rstrip", "indent_adjusted"))

    def test_escape_mismatch_diagnostics_and_batch_multi_error_collection(self):
        target = self.root / "src" / "escape_case.rs"
        target.write_text(
            'fn demo() {\n'
            '    fs::write(&outside, "public class LinkedClass { int x = 1; }\\n").unwrap();\n'
            '    let alpha = 1;\n'
            '    let dup = 2;\n'
            '    let dup = 2;\n'
            '    let beta = 3;\n'
            '}\n',
            encoding="utf-8",
        )
        ver = self.workspace._read("src/escape_case.rs")

        # 1. Direction A: real newline inside old_text where file contains literal \n
        with self.assertRaises(WorkspaceError) as esc_a:
            self.workspace.prepare_edit(
                "src/escape_case.rs",
                ver.sha256,
                '    fs::write(&outside, "public class LinkedClass { int x = 1; }\n").unwrap();',
                '    fs::write(&outside, "ok\\n").unwrap();',
            )
        msg_a = str(esc_a.exception)
        self.assertIn("экранирование", msg_a)
        self.assertIn('r"""..."""', msg_a)
        self.assertIn("Ближайший фрагмент", msg_a)
        self.assertEqual(classify_error("WorkspaceError", msg_a)[0], "match_not_found")

        # 2. Direction B: literal \n in old_text where file has real newline
        with self.assertRaises(WorkspaceError) as esc_b:
            self.workspace.prepare_edit(
                "src/escape_case.rs",
                ver.sha256,
                "    let alpha = 1;\\n    let dup = 2;",
                "    let alpha = 10;",
            )
        msg_b = str(esc_b.exception)
        self.assertIn("буквальные", msg_b)
        self.assertIn('r"""..."""', msg_b)
        self.assertEqual(classify_error("WorkspaceError", msg_b)[0], "match_not_found")

        # 3. batch_replace collects all unmatched edits in one pass without modifying disk
        before_bytes = target.read_bytes()
        with self.assertRaises(WorkspaceError) as multi_nf:
            self.workspace.prepare_batch_edit(
                "src/escape_case.rs",
                ver.sha256,
                [
                    ("    let alpha = 1;", "    let alpha = 10;"),
                    ("    let missing_one = 111;", "x"),
                    ("    let beta = 3;", "    let beta = 30;"),
                    ("    let missing_two = 222;", "y"),
                ],
            )
        multi_msg = str(multi_nf.exception)
        self.assertIn("#2, #4", multi_msg)
        self.assertIn("Правка #2:", multi_msg)
        self.assertIn("Правка #4:", multi_msg)
        code, detail = classify_error("WorkspaceError", multi_msg)
        self.assertEqual(code, "match_not_found")
        self.assertEqual(detail.get("edit_index"), 2)
        self.assertEqual(detail.get("edit_indices"), [2, 4])
        self.assertEqual(target.read_bytes(), before_bytes)

        # 4. mixed batch (match_not_found + ambiguous_match) reports both in one error
        with self.assertRaises(WorkspaceError) as mixed_err:
            self.workspace.prepare_batch_edit(
                "src/escape_case.rs",
                ver.sha256,
                [
                    ("    let nonexistent = 0;", "x"),
                    ("    let dup = 2;", "    let dup = 20;"),
                ],
            )
        mixed_msg = str(mixed_err.exception)
        self.assertIn("#1, #2", mixed_msg)
        self.assertIn("Правка #1:", mixed_msg)
        self.assertIn("Правка #2:", mixed_msg)

        # 5. more than 5 failing edits in one batch caps detail blocks at 5 and summarizes the rest
        with self.assertRaises(WorkspaceError) as cap_err:
            self.workspace.prepare_batch_edit(
                "src/escape_case.rs",
                ver.sha256,
                [(f"    let missing_{i} = {i};", "x") for i in range(1, 7)],
            )
        cap_msg = str(cap_err.exception)
        self.assertIn("6 правок", cap_msg)
        self.assertIn("и ещё 1 правок с ошибками (#6)", cap_msg)



if __name__ == "__main__":
    unittest.main()
