import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from activity_log import ActivityLogger, classify_error
from diagnostics import ProjectRegistry
import code_mode
from code_mode import SandboxError, run_code, run_query
import workspace
from workspace import Workspace, WorkspaceError


SERVER = Path(__file__).resolve().parent.parent / "server.py"


def output(result):
    return result.structuredContent or json.loads(result.content[0].text)


class CodeModeUnitTests(unittest.TestCase):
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

    def test_multi_file_regex_and_aggregation(self):
        code = """
files = walk_files(".", "*.py")
found = {}
for path in files:
    text = read_text(path)
    found[path] = re.findall(r"def\\s+(\\w+)\\(", text)
result = {"count": len(files), "functions": found}
"""
        reply = run_query(self.workspace, code)
        self.assertEqual(reply["result"]["count"], 2)
        self.assertEqual(
            reply["result"]["functions"],
            {"src/alpha.py": ["add", "mul"], "src/sub/beta.py": ["helper"]},
        )
        self.assertGreaterEqual(reply["stats"]["io_calls"], 3)
        self.assertGreater(reply["stats"]["read_bytes"], 0)

    def test_json_math_fnmatch_functions_and_print_stdout(self):
        code = """
import json
from math import floor

data = json.loads(read_text("data.json"))
def avg(nums):
    return floor(sum(nums) / len(nums))

names = fnmatch.filter(walk_files(), "*.json")
print("matched", len(names))
{"avg": avg(data["items"]), "json_files": names}
"""
        reply = run_query(self.workspace, code)
        self.assertEqual(reply["result"], {"avg": 20, "json_files": ["data.json"]})
        self.assertEqual(reply["stdout"], "matched 1\n")

    def test_workspace_helpers_and_try_except(self):
        code = """
listing = list_files("src", depth=2)
hits = search_text("helper", glob="*.py")
chunk = read_file("src/alpha.py", start_line=1, line_count=2)
caught = None
try:
    read_text("../secret.txt")
except WorkspaceError as err:
    caught = str(err)
result = {
    "entry_count": len(listing["entries"]),
    "first_hit": hits["matches"][0]["path"],
    "has_sha": len(chunk["sha256"]) == 64,
    "blocked": bool(caught),
}
"""
        reply = run_query(self.workspace, code)
        self.assertEqual(
            reply["result"],
            {"entry_count": 3, "first_hit": "src/sub/beta.py", "has_sha": True, "blocked": True},
        )

    def test_sandbox_blocks_escapes_and_dangerous_constructs(self):
        attacks = [
            "import os\nos.listdir('.')",
            "from os import system\nsystem('echo hi')",
            "open('data.json').read()",
            "eval('1 + 1')",
            "().__class__.__bases__",
            "'{0.__class__}'.format(1)",
            "__import__('os')",
            "read_text.__globals__",
            "class Evil:\n    pass",
        ]
        for snippet in attacks:
            with self.subTest(snippet=snippet):
                with self.assertRaises(SandboxError):
                    run_query(self.workspace, snippet)

    def test_sandbox_enforces_workspace_boundaries_and_git_exclusion(self):
        os.link(self.outside, self.root / "hardlink.txt")
        for path in ("../secret.txt", str(self.outside), ".git/config", "hardlink.txt"):
            with self.subTest(path=path):
                with self.assertRaises(WorkspaceError):
                    run_query(self.workspace, f"read_text({path!r})")

    def test_sandbox_enforces_resource_limits(self):
        abuse_cases = [
            "while True:\n    pass",
            "x = 'a' * 2_000_000",
            "x = [0] * 100_000",
            "x = 9 ** 9 ** 9",
            "def f(n):\n    return f(n + 1)\nf(0)",
            f"result = 'x' * {code_mode.MAX_OUTPUT_CHARS + 1_000}",
        ]
        for snippet in abuse_cases:
            with self.subTest(snippet=snippet):
                with self.assertRaises(SandboxError):
                    run_query(self.workspace, snippet, timeout=2.0)

    def test_sandbox_error_cannot_be_swallowed_by_except(self):
        code = """
try:
    while True:
        pass
except Exception:
    result = "escaped"
"""
        with self.assertRaises(SandboxError):
            run_query(self.workspace, code, timeout=2.0)

    def test_sandbox_enforces_total_memory_budget_and_percent_format(self):
        mem_bomb = """
buf = []
chunk = "a" * 500_000
for i in range(80):
    buf.append(chunk + str(i))
"""
        with self.assertRaises(SandboxError):
            run_query(self.workspace, mem_bomb, timeout=5.0)

        percent_bomb = """
fmt = "%s" * 30
args = ("a" * 50_000,) * 30
res = fmt % args
"""
        with self.assertRaises(SandboxError):
            run_query(self.workspace, percent_bomb, timeout=2.0)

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

    def test_higher_step_limit_allows_larger_loops(self):
        code = """
total = 0
for i in range(40_000):
    total += i
result = total
"""
        reply = run_query(self.workspace, code, timeout=5.0)
        self.assertEqual(reply["result"], sum(range(40_000)))
        self.assertGreater(reply["stats"]["steps"], 100_000)

    def test_multi_project_list_get_project_and_project_kwarg(self):
        second_root = self.root.parent / "backend"
        (second_root / "api").mkdir(parents=True)
        (second_root / "api" / "routes.py").write_text("ROUTES = ['/health', '/items']\n", encoding="utf-8")
        second = Workspace(second_root)

        code = """
infos = list_projects()
names = [item["name"] for item in infos]
by_handle = {}
for item in infos:
    proj = get_project(item["root"])
    by_handle[proj.name] = {
        "files": proj.walk_files(".", "*.py"),
        "hits": len(proj.search_text("def", glob="*.py")["matches"]),
    }
routes_text = read_text("api/routes.py", project="backend")
default_alpha = read_text("src/alpha.py")
result = {
    "names": names,
    "by_handle": by_handle,
    "has_health": "/health" in routes_text,
    "has_add": "def add" in default_alpha,
}
"""
        reply = run_query(self.workspace, code, projects=(self.workspace, second))
        self.assertEqual(reply["result"]["names"], ["workspace", "backend"])
        self.assertEqual(reply["result"]["by_handle"]["workspace"]["files"], ["src/alpha.py", "src/sub/beta.py"])
        self.assertEqual(reply["result"]["by_handle"]["backend"]["files"], ["api/routes.py"])
        self.assertTrue(reply["result"]["has_health"])
        self.assertTrue(reply["result"]["has_add"])

    def test_multi_project_without_default_requires_project_and_handles_ambiguous_names(self):
        dup_a_root = self.root.parent / "dir_a" / "shared"
        dup_b_root = self.root.parent / "dir_b" / "shared"
        dup_a_root.mkdir(parents=True)
        dup_b_root.mkdir(parents=True)
        (dup_a_root / "id.txt").write_text("A", encoding="utf-8")
        (dup_b_root / "id.txt").write_text("B", encoding="utf-8")
        ws_a = Workspace(dup_a_root)
        ws_b = Workspace(dup_b_root)

        # Calling read_text without project when workspace=None and 2+ projects raises WorkspaceError
        with self.assertRaises(WorkspaceError):
            run_query(None, 'read_text("id.txt")', projects=(ws_a, ws_b))

        # Ambiguous project name raises WorkspaceError, while exact root succeeds
        with self.assertRaises(WorkspaceError):
            run_query(None, 'get_project("shared")', projects=(ws_a, ws_b))

        # Unknown project raises WorkspaceError
        with self.assertRaises(WorkspaceError):
            run_query(None, 'get_project("nonexistent")', projects=(ws_a, ws_b))

        code = """
out = []
for item in list_projects():
    out.append(get_project(item["root"]).read_text("id.txt"))
result = out
"""
        reply = run_query(None, code, projects=(ws_a, ws_b))
        self.assertEqual(reply["result"], ["A", "B"])

    def test_multi_project_shares_read_budget_and_blocks_private_handle_access(self):
        second_root = self.root.parent / "other"
        second_root.mkdir()
        (self.root / "part1.txt").write_text("a" * 3_000, encoding="utf-8")
        (second_root / "part2.txt").write_text("b" * 3_000, encoding="utf-8")
        second = Workspace(second_root)

        with patch.object(code_mode, "MAX_READ_BYTES", 4_096):
            with self.assertRaises(SandboxError):
                run_query(
                    None,
                    'get_project("workspace").read_text("part1.txt")\nget_project("other").read_text("part2.txt")',
                    projects=(self.workspace, second),
                )

        # Project handles cannot leak private attributes or be returned raw as JSON
        for snippet in (
            'get_project("workspace")._members',
            'get_project("workspace").__class__',
            'result = get_project("workspace")',
        ):
            with self.subTest(snippet=snippet):
                with self.assertRaises(SandboxError):
                    run_query(None, snippet, projects=(self.workspace, second))

    def test_read_version_returns_full_text_sha256_and_truncation_flag(self):
        code = """
full = read_version("src/alpha.py")
short = read_version("src/alpha.py", max_chars=12)
via_handle = get_project("workspace").read_version("data.json")
result = {
    "full_len": len(full["sha256"]),
    "same_sha": full["sha256"] == short["sha256"],
    "full_lines": full["total_lines"],
    "full_truncated": full["truncated"],
    "short_truncated": short["truncated"],
    "short_text": short["text"],
    "handle_lines": via_handle["total_lines"],
}
"""
        reply = run_query(self.workspace, code)
        self.assertEqual(
            reply["result"],
            {
                "full_len": 64,
                "same_sha": True,
                "full_lines": 5,
                "full_truncated": False,
                "short_truncated": True,
                "short_text": "def add(a, b",
                "handle_lines": 1,
            },
        )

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

    def test_dict_fromkeys_works_in_sandbox_with_safety_limits(self):
        script = """
dedup = list(dict.fromkeys(["b", "a", "b", "c", "a"]))
with_val = dict.fromkeys(["x", "y"], 7)
constructed = dict([("k", 1)], m=2)
is_d = isinstance(with_val, dict)
result = {"dedup": dedup, "with_val": with_val, "constructed": constructed, "is_d": is_d}
"""
        res = run_query(self.workspace, script)["result"]
        self.assertEqual(res["dedup"], ["b", "a", "c"])
        self.assertEqual(res["with_val"], {"x": 7, "y": 7})
        self.assertEqual(res["constructed"], {"k": 1, "m": 2})
        self.assertTrue(res["is_d"])

        # Private attributes remain blocked on dict type wrapper
        with self.assertRaises(SandboxError):
            run_query(self.workspace, 'dict.__subclasses__')
        # Unknown public attributes raise AttributeError (catchable)
        caught = run_query(
            self.workspace,
            'ok = False\ntry:\n    _ = dict.nonexistent\nexcept AttributeError:\n    ok = True\nresult = ok',
        )["result"]
        self.assertTrue(caught)

    def test_assert_statement_and_assertion_error_in_sandbox(self):
        script = """
assert 2 + 2 == 4
assert True, "should not trigger"
caught_msg = None
try:
    assert False, "bad invariant"
except AssertionError as exc:
    caught_msg = str(exc)
caught_bare = False
try:
    assert 0
except AssertionError:
    caught_bare = True
result = {"caught_msg": caught_msg, "caught_bare": caught_bare}
"""
        res = run_query(self.workspace, script)["result"]
        self.assertEqual(res["caught_msg"], "bad invariant")
        self.assertTrue(res["caught_bare"])

        # Uncaught assert surfaces cleanly as SandboxError('AssertionError: ...')
        with self.assertRaises(SandboxError) as ctx:
            run_query(self.workspace, 'assert 1 == 2, "mismatch"')
        self.assertIn("AssertionError", str(ctx.exception))
        self.assertIn("mismatch", str(ctx.exception))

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

    def test_nonetype_attribute_raises_catchable_attribute_error_and_search_target_keeps_backslashes(self):
        script = """
caught = None
try:
    x = None
    _ = x.get("k")
except AttributeError as exc:
    caught = str(exc)
result = caught
"""
        res = run_query(self.workspace, script)["result"]
        self.assertIn("NoneType", res)
        self.assertIn("get", res)

        with self.assertRaises(SandboxError) as priv:
            run_query(self.workspace, 'x = None\n_ = x.__class__')
        self.assertIn("private attribute", str(priv.exception))

        sink = {}
        run_query(
            self.workspace,
            r'search_text(r"\u0423\u0427", path="src")',
            telemetry_sink=sink,
        )
        self.assertEqual(sink["targets"]["search"], [r"\u0423\u0427"])

    def test_oversized_output_error_reports_largest_keys(self):
        with patch.object(code_mode, "MAX_OUTPUT_CHARS", 300):
            with self.assertRaises(SandboxError) as ctx:
                run_query(self.workspace, 'result = {"small": 1, "huge_blob": "x" * 500}')
        msg = str(ctx.exception)
        self.assertIn("Largest keys:", msg)
        self.assertIn("huge_blob=", msg)

    def test_available_apis_name_error_and_check_syntax(self):
        (self.root / "src" / "broken.py").write_text("def oops(:\n    pass\n", encoding="utf-8")
        script = """
caught_name = False
try:
    _ = nonexistent_symbol
except NameError:
    caught_name = True
apis = available_apis()
ok_chk = check_syntax("src/alpha.py")
bad_chk = check_syntax("src/broken.py")
result = {
    "caught_name": caught_name,
    "apis": apis,
    "ok_chk": ok_chk,
    "bad_chk": bad_chk,
}
"""
        reply = run_query(self.workspace, script)
        res = reply["result"]
        self.assertTrue(res["caught_name"])
        self.assertFalse(res["apis"]["writes"])
        self.assertFalse(res["apis"]["unity"])
        self.assertFalse(res["apis"]["diag"])
        self.assertEqual(res["apis"]["limits"]["code_limit"], code_mode.CODE_LIMIT)
        self.assertEqual(res["apis"]["limits"]["max_read_bytes"], 64 * 1024 * 1024)
        self.assertEqual(res["apis"]["limits"]["max_search_bytes"], 256 * 1024 * 1024)
        self.assertEqual(res["apis"]["limits"]["max_unity_calls"], 250)
        self.assertTrue(res["ok_chk"]["ok"])
        self.assertFalse(res["bad_chk"]["ok"])
        self.assertEqual(res["bad_chk"]["line"], 1)

    def test_duplicate_project_names_expose_and_resolve_aliases(self):
        dup_a = self.root.parent / "dir_a" / "shared"
        dup_b = self.root.parent / "dir_b" / "shared"
        dup_a.mkdir(parents=True)
        dup_b.mkdir(parents=True)
        (dup_a / "id.txt").write_text("A", encoding="utf-8")
        (dup_b / "id.txt").write_text("B", encoding="utf-8")
        ws_a, ws_b = Workspace(dup_a), Workspace(dup_b)
        script = """
infos = list_projects()
vals = [get_project(item["alias"]).read_text("id.txt") for item in infos]
result = {"aliases": [item.get("alias") for item in infos], "vals": vals}
"""
        reply = run_query(None, script, projects=(ws_a, ws_b))
        self.assertEqual(reply["result"]["aliases"], ["shared (dir_a)", "shared (dir_b)"])
        self.assertEqual(reply["result"]["vals"], ["A", "B"])
        with self.assertRaises(WorkspaceError) as ctx:
            run_query(None, 'get_project("shared")', projects=(ws_a, ws_b))
        self.assertIn("shared (dir_a)", str(ctx.exception))

    def test_activity_logs_helper_reads_filters_and_handles_unconfigured(self):
        unconf = run_query(self.workspace, 'result = activity_logs()')["result"]
        self.assertFalse(unconf["available"])
        self.assertEqual(unconf["entries"], [])

        log_path = self.root.parent / "activity.jsonl"
        logger = ActivityLogger(log_path)
        logger.record(
            tool="run_code",
            args={"code": "x = 1", "token": "topsecret"},
            status="ok",
            duration_ms=12.5,
            result={"result": 1, "stats": {"io_calls": 1, "unity_calls": 2}},
        )
        logger.record(
            tool="run_code",
            args={"code": "1 / 0"},
            status="error",
            duration_ms=3.0,
            error="ZeroDivisionError: division by zero",
        )
        reply = run_query(
            self.workspace,
            'result = {"apis": available_apis(), "errs": activity_logs(status="error"), "all": activity_logs(include_code=True)}',
            activity_log_path=log_path,
        )["result"]
        self.assertTrue(reply["apis"]["activity_logs"])
        self.assertEqual(reply["errs"]["summary"]["error_count"], 1)
        self.assertEqual(len(reply["errs"]["entries"]), 1)
        self.assertEqual(reply["all"]["entries"][0]["args"]["token"], "***")
        self.assertEqual(reply["all"]["entries"][0]["stats"]["unity_calls"], 2)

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

    def test_telemetry_sink_captures_timings_ops_truncations_and_partial_stats_on_error(self):
        (self.root / "src" / "many.txt").write_text("needle\n" * 15, encoding="utf-8")
        ok_sink = {}
        run_query(
            self.workspace,
            'hits = search_text("needle", path="src", max_matches=3)\nver = read_version("src/many.txt", max_chars=10)\nresult = len(hits["matches"])',
            telemetry_sink=ok_sink,
        )
        self.assertIn("timings_ms", ok_sink)
        self.assertIn("fs", ok_sink["timings_ms"])
        self.assertIn("search_text", ok_sink["ops"])
        self.assertIn("read_version", ok_sink["ops"])
        self.assertEqual(ok_sink["projects"], ["workspace"])
        self.assertEqual(ok_sink["truncations"].get("search_text:max_matches"), 1)
        self.assertEqual(ok_sink["truncations"].get("read_version"), 1)
        self.assertEqual(ok_sink["targets"].get("search"), ["needle"])
        self.assertEqual(ok_sink["targets"].get("search_path"), ["src"])
        self.assertEqual(ok_sink["targets"].get("read"), ["src/many.txt"])
        self.assertGreater(ok_sink["payload"]["code_chars"], 0)
        self.assertGreater(ok_sink["payload"]["output_chars"], 0)

        # Partial stats and ops are still captured when execution raises an error mid-script
        err_sink = {}
        with self.assertRaises(SandboxError):
            run_query(
                self.workspace,
                'x = read_text("src/alpha.py")\n_ = nonexistent_var',
                telemetry_sink=err_sink,
            )
        self.assertEqual(err_sink["stats"]["io_calls"], 1)
        self.assertIn("read_text", err_sink["ops"])
        self.assertEqual(err_sink["projects"], ["workspace"])

    def test_activity_stats_and_compact_activity_logs_expose_telemetry_fields(self):
        unconf = run_query(self.workspace, 'result = activity_stats()')["result"]
        self.assertFalse(unconf["available"])
        self.assertEqual(unconf["analyzed"], 0)

        log_path = self.root.parent / "activity-8765.jsonl"
        logger = ActivityLogger(log_path)
        e1 = logger.record(
            tool="run_code",
            args={"code": "_ = bad_sym"},
            status="error",
            duration_ms=5.0,
            error="NameError: name 'bad_sym' is not defined",
            error_type="SandboxError",
            telemetry={
                "stats": {"io_calls": 1, "steps": 10},
                "timings_ms": {"fs": 2.0, "unity": 0.0, "diag": 0.0, "sandbox": 3.0},
                "ops": {"read_text": {"n": 1, "ms": 2.0, "max_ms": 2.0}},
                "projects": ["workspace"],
            },
        )
        logger.record(
            tool="run_code",
            args={"code": "result = 1"},
            status="ok",
            duration_ms=3.0,
            result={"result": 1, "stats": {"io_calls": 0, "steps": 5}},
            telemetry={"timings_ms": {"fs": 0.0, "unity": 0.0, "diag": 0.0, "sandbox": 3.0}, "projects": ["workspace"]},
        )
        script = """
result = {
    "apis": available_apis(),
    "compact": activity_logs(limit=10, include_code=False),
    "stats": activity_stats(last_n=100),
}
"""
        res = run_query(self.workspace, script, activity_log_path=log_path)["result"]
        self.assertTrue(res["apis"]["activity_stats"])
        first_entry, second_entry = res["compact"]["entries"]
        self.assertEqual(first_entry["error_code"], "missing_name")
        self.assertEqual(first_entry["error_detail"], {"missing_name": "bad_sym"})
        self.assertEqual(first_entry["projects"], ["workspace"])
        self.assertIn("read_text", first_entry["ops"])
        self.assertEqual(second_entry["retry_of"], e1["id"])
        self.assertEqual(res["stats"]["source"], "telemetry")
        self.assertEqual(res["stats"]["error_count"], 1)
        self.assertEqual(res["stats"]["wasted_turns"]["retry_calls"], 1)
        self.assertEqual(res["stats"]["missing_names"], {"bad_sym": 1})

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

        with patch.object(
            workspace.Workspace,
            "_read_raw_for_search_with_stat",
            wraps=workspace.Workspace._read_raw_for_search_with_stat,
        ) as spy_read:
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

    def test_sandbox_iter_next_and_lazy_generators(self):
        script = """
# 1. iter() / next() basics + default + StopIteration + identity
it = iter([10, 20])
same_it = iter(it) is it
a = next(it)
b = next(it)
c_default = next(it, "done")
caught_stop = False
try:
    next(it)
except StopIteration:
    caught_stop = True

# 2. Lazy generator expression short-circuits on next() and any()
seen = []
def track(x):
    seen.append(x)
    return x

first_gt3 = next((track(x) for x in [1, 2, 3, 4, 5, 6] if x > 3), None)
seen_after_next = list(seen)
found_any = any(track(x) == 2 for x in [1, 2, 3, 4, 5])
seen_after_any = list(seen)

# 3. Outermost iterable of GeneratorExp is evaluated eagerly (matching Python)
src = [1, 2, 3]
g = (x * 10 for x in src)
src = [9, 9]
eager_outer = [next(g), *g]

# 4. Nested generator clauses, dict/str iterators, and 2-arg iter(callable, sentinel)
pairs = list((x, y) for x in [1, 2] for y in [10, 20] if x + y > 11)
dict_first = next(iter({"alpha": 1, "beta": 2}))
str_first = next(iter("xyz"))
box = [0]
def pull():
    box[0] += 1
    return box[0]
sentinel_vals = list(iter(pull, 4))

# 5. Type checks match Python: next(list) and iter(int) raise TypeError
bad_next = False
try:
    next([1, 2, 3])
except TypeError:
    bad_next = True
bad_iter = False
try:
    iter(123)
except TypeError:
    bad_iter = True
bad_sentinel = False
try:
    iter(123, 0)
except TypeError:
    bad_sentinel = True

result = {
    "same_it": same_it,
    "vals": [a, b, c_default],
    "caught_stop": caught_stop,
    "first_gt3": first_gt3,
    "seen_after_next": seen_after_next,
    "found_any": found_any,
    "seen_after_any": seen_after_any,
    "eager_outer": eager_outer,
    "pairs": pairs,
    "dict_first": dict_first,
    "str_first": str_first,
    "sentinel_vals": sentinel_vals,
    "bad_next": bad_next,
    "bad_iter": bad_iter,
    "bad_sentinel": bad_sentinel,
}
"""
        res = run_query(self.workspace, script)["result"]
        self.assertTrue(res["same_it"])
        self.assertEqual(res["vals"], [10, 20, "done"])
        self.assertTrue(res["caught_stop"])
        self.assertEqual(res["first_gt3"], 4)
        self.assertEqual(res["seen_after_next"], [4])
        self.assertTrue(res["found_any"])
        self.assertEqual(res["seen_after_any"], [4, 1, 2])
        self.assertEqual(res["eager_outer"], [10, 20, 30])
        self.assertEqual(res["pairs"], [[1, 20], [2, 10], [2, 20]])
        self.assertEqual(res["dict_first"], "alpha")
        self.assertEqual(res["str_first"], "x")
        self.assertEqual(res["sentinel_vals"], [1, 2, 3])
        self.assertTrue(res["bad_next"])
        self.assertTrue(res["bad_iter"])
        self.assertTrue(res["bad_sentinel"])

    def test_sandbox_iter_next_enforces_security_and_limits(self):
        # 1. Raw generator/iterator attributes are blocked
        for bad_attr in (
            "g = (x for x in [1, 2]); g.gi_frame",
            "g = (x for x in [1, 2]); g.send(None)",
            "g = (x for x in [1, 2]); g.close()",
            "g = iter([1, 2]); g._iterator",
        ):
            with self.subTest(bad_attr=bad_attr):
                with self.assertRaises(SandboxError):
                    run_query(self.workspace, bad_attr)

        # 2. Returning unconsumed generator directly fails JSON serialization cleanly
        with self.assertRaises(SandboxError) as ctx:
            run_query(self.workspace, "result = (x for x in [1, 2])")
        self.assertIn("generator", str(ctx.exception))

        # 3. Infinite sentinel iterator hits MAX_CONTAINER_LEN on materialization
        with patch.object(code_mode, "MAX_CONTAINER_LEN", 100):
            with self.assertRaises(SandboxError):
                run_query(self.workspace, "list(iter(lambda: 1, 0))")

        # 4. Non-matching lazy generator loop hits MAX_STEPS
        with patch.object(code_mode, "MAX_STEPS", 500):
            with self.assertRaises(SandboxError):
                run_query(
                    self.workspace,
                    "next((x for x in range(100) for y in range(100) if False), None)",
                )

        # 5. Deeply chained generator expressions hit MAX_CALL_DEPTH
        chain_script = """
g = iter([1])
for _ in range(40):
    g = (x + 1 for x in g)
result = next(g)
"""
        with self.assertRaises(SandboxError):
            run_query(self.workspace, chain_script)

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

        # 3. match_not_found with indentation mismatch shows closest lines + whitespace note
        with self.assertRaises(WorkspaceError) as ws_ctx:
            self.workspace.prepare_edit(
                "src/Sample.cs",
                ver.sha256,
                "    float neutralZone = 0.12f;\n    bool enabled = true;",
                "    float neutralZone = 0.2f;",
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

    def test_read_file_soft_eof_and_dict_slice_error(self):
        (self.root / "src" / "short.txt").write_text("a\nb\nc\n", encoding="utf-8")
        (self.root / "src" / "empty2.txt").write_text("", encoding="utf-8")
        script = """
eof_short = read_file("src/short.txt", start_line=100, line_count=50)
eof_empty = read_file("src/empty2.txt", start_line=5, line_count=10)

slice_err = None
try:
    hits = search_text("def", path="src", glob="*.py")
    _ = hits[:10]
except TypeError as exc:
    slice_err = str(exc)

empty_dict_err = None
try:
    d = {}
    _ = d[:2]
except TypeError as exc:
    empty_dict_err = str(exc)

result = {
    "eof_short": eof_short,
    "eof_empty": eof_empty,
    "slice_err": slice_err,
    "empty_dict_err": empty_dict_err,
}
"""
        res = run_query(self.workspace, script)["result"]
        self.assertTrue(res["eof_short"]["eof"])
        self.assertEqual(res["eof_short"]["text"], "")
        self.assertEqual(res["eof_short"]["total_lines"], 3)
        self.assertEqual(res["eof_short"]["end_line"], 3)
        self.assertIsNone(res["eof_short"]["next_line"])
        self.assertTrue(res["eof_short"]["sha256"])

        self.assertTrue(res["eof_empty"]["eof"])
        self.assertEqual(res["eof_empty"]["total_lines"], 0)
        self.assertEqual(res["eof_empty"]["text"], "")

        self.assertIn("Cannot slice a dict", res["slice_err"])
        self.assertIn("'matches'", res["slice_err"])
        self.assertIn("d['matches'][...]", res["slice_err"])
        self.assertIn("empty dict", res["empty_dict_err"])

    def test_multi_project_auto_resolves_unique_path_and_rejects_ambiguous(self):
        game_root = self.root.parent / "LesorubSim"
        mcp_root = self.root.parent / "McpSim"
        (game_root / "Assets" / "Scripts").mkdir(parents=True)
        mcp_root.mkdir(parents=True)
        (game_root / "Assets" / "Scripts" / "Hero.cs").write_text("public class Hero {}\n", encoding="utf-8")
        (game_root / "README.md").write_text("game readme\n", encoding="utf-8")
        (mcp_root / "server.py").write_text("VERSION = 1\n", encoding="utf-8")
        (mcp_root / "README.md").write_text("mcp readme\n", encoding="utf-8")

        ws_game = Workspace(game_root)
        ws_mcp = Workspace(mcp_root)
        registry = ProjectRegistry((ws_game, ws_mcp))

        script = """
has_assets = exists("Assets")
has_missing_in_assets = exists("Assets/Scripts/Missing.cs")
cs_files = walk_files("Assets", "*.cs")
hits = search_text("Hero", path="Assets", glob="*.cs")["matches"]
hero_txt = read_text("Assets/Scripts/Hero.cs").strip()
srv_txt = read_text("server.py").strip()

ambig_readme = None
try:
    read_text("README.md")
except WorkspaceError as exc:
    ambig_readme = str(exc)

ambig_root = None
try:
    walk_files(".", "*.py")
except WorkspaceError as exc:
    ambig_root = str(exc)

result = {
    "has_assets": has_assets,
    "has_missing_in_assets": has_missing_in_assets,
    "cs_files": cs_files,
    "hits": [m["path"] for m in hits],
    "hero_txt": hero_txt,
    "srv_txt": srv_txt,
    "ambig_readme": ambig_readme,
    "ambig_root": ambig_root,
}
"""
        for kwargs in ({"projects": (ws_game, ws_mcp)}, {"registry": registry}):
            with self.subTest(mode=list(kwargs.keys())[0]):
                res = run_query(None, script, **kwargs)["result"]
                self.assertTrue(res["has_assets"])
                self.assertFalse(res["has_missing_in_assets"])
                self.assertEqual(res["cs_files"], ["Assets/Scripts/Hero.cs"])
                self.assertEqual(res["hits"], ["Assets/Scripts/Hero.cs"])
                self.assertEqual(res["hero_txt"], "public class Hero {}")
                self.assertEqual(res["srv_txt"], "VERSION = 1")
                self.assertIn("multiple projects", res["ambig_readme"])
                self.assertEqual(classify_error("WorkspaceError", res["ambig_readme"])[0], "unspecified_project")
                self.assertEqual(classify_error("WorkspaceError", res["ambig_root"])[0], "unspecified_project")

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

    def test_file_outline_and_read_symbol_for_python_with_caching(self):
        mod = self.root / "src" / "service.py"
        mod.write_text(
            "MAX_RETRIES = 3\n"
            "\n"
            "def decorate(fn):\n"
            "    return fn\n"
            "\n"
            "class Worker:\n"
            "    default_timeout = 10\n"
            "\n"
            "    @decorate\n"
            "    async def run(self, item: str) -> bool:\n"
            "        def inner():\n"
            "            return True\n"
            "        return inner()\n"
            "\n"
            "    def stop(self):\n"
            "        pass\n",
            encoding="utf-8",
        )
        old_ts = time.time() - 10.0
        os.utime(mod, (old_ts, old_ts))

        with patch.object(
            workspace,
            "extract_outline",
            wraps=workspace.extract_outline,
        ) as spy_outline:
            script = """
out_all = file_outline("src/service.py")
out_cached = file_outline("src/service.py")
out_no_fields = file_outline("src/service.py", include_fields=False)
sym_with_attr = read_symbol("src/service.py", "Worker.run")
sym_no_attr = read_symbol("src/service.py", "run", include_attributes=False)
via_handle = get_project("workspace").read_symbol("src/service.py", "Worker.stop")
result = {
    "out_all": out_all,
    "out_cached": out_cached,
    "out_no_fields": out_no_fields,
    "sym_with_attr": sym_with_attr,
    "sym_no_attr": sym_no_attr,
    "via_handle": via_handle,
}
"""
            res = run_query(self.workspace, script)["result"]
            # 1 for include_fields=True (second call & read_symbol hit cache!) + 1 for include_fields=False = 2
            self.assertEqual(spy_outline.call_count, 2)

        quals = [s["qualified"] for s in res["out_all"]["symbols"]]
        self.assertIn("MAX_RETRIES", quals)
        self.assertIn("Worker", quals)
        self.assertIn("Worker.default_timeout", quals)
        self.assertIn("Worker.run", quals)
        # Default include_nested=False omits inner helper functions for compact outlines
        self.assertNotIn("Worker.run.inner", quals)
        self.assertEqual(res["out_all"]["language"], "python")

        # Opting into include_nested=True exposes nested functions, and read_symbol finds them automatically
        nested_out = run_query(self.workspace, 'file_outline("src/service.py", include_nested=True)')["result"]
        self.assertIn("Worker.run.inner", [s["qualified"] for s in nested_out["symbols"]])
        inner_sym = run_query(self.workspace, 'read_symbol("src/service.py", "Worker.run.inner")')["result"]
        self.assertEqual(inner_sym["qualified"], "Worker.run.inner")
        self.assertIn("return True", inner_sym["text"])
        self.assertEqual(res["out_all"]["sha256"], res["out_cached"]["sha256"])

        nf_kinds = {s["kind"] for s in res["out_no_fields"]["symbols"]}
        self.assertNotIn("constant", nf_kinds)
        self.assertNotIn("field", nf_kinds)

        self.assertEqual(res["sym_with_attr"]["start_line"], 9)
        self.assertEqual(res["sym_with_attr"]["end_line"], 13)
        self.assertIn("@decorate", res["sym_with_attr"]["text"])
        self.assertEqual(res["sym_with_attr"]["sha256"], res["out_all"]["sha256"])

        self.assertEqual(res["sym_no_attr"]["start_line"], 10)
        self.assertNotIn("@decorate", res["sym_no_attr"]["text"])
        self.assertEqual(res["via_handle"]["qualified"], "Worker.stop")

        # Workspace.apply invalidates outline cache immediately
        ver = self.workspace._read("src/service.py")
        edit = self.workspace.prepare_edit("src/service.py", ver.sha256, "def stop(self):", "def halt(self):")
        self.workspace.apply(edit)
        after_out = run_query(self.workspace, 'file_outline("src/service.py")')["result"]
        after_quals = [s["qualified"] for s in after_out["symbols"]]
        self.assertIn("Worker.halt", after_quals)
        self.assertNotIn("Worker.stop", after_quals)

        # Regex fallback still outlines Python files with syntax errors
        (self.root / "src" / "broken_nav.py").write_text(
            "class Broken:\n    def ok_method(self):\n        return (\n",
            encoding="utf-8",
        )
        fb = run_query(self.workspace, 'file_outline("src/broken_nav.py")')["result"]
        self.assertTrue(fb["parse_fallback"])
        self.assertIn("syntax_error", fb)
        self.assertEqual([s["qualified"] for s in fb["symbols"]], ["Broken", "Broken.ok_method"])

    def test_file_outline_and_read_symbol_for_csharp(self):
        cs_file = self.root / "src" / "DrivingHud.cs"
        cs_file.write_text(
            "using UnityEngine;\n"
            "#if UNITY_EDITOR\n"
            "using UnityEditor;\n"
            "#endif\n"
            "\n"
            "namespace Game.UI\n"
            "{\n"
            "    [DisallowMultipleComponent]\n"
            "    public sealed class DrivingHud : MonoBehaviour\n"
            "    {\n"
            "        private const float MaxSpeed = 240f;\n"
            "        private static readonly string[] Panels =\n"
            "        {\n"
            "            \"Vip\",\n"
            "            \"Shop\"\n"
            "        };\n"
            "\n"
            "        [Header(\"Controls\")]\n"
            "        [SerializeField] private float steerGap = 0.30f;\n"
            "\n"
            "        public static DrivingHud Instance { get; private set; }\n"
            "        public float EffectiveGap => steerGap * 1.1f;\n"
            "        public event System.Action OnUpdated;\n"
            "\n"
            "        private struct ItemSlot\n"
            "        {\n"
            "            public int id;\n"
            "            public void Reset() => id = 0;\n"
            "        }\n"
            "\n"
            "        private void Awake()\n"
            "        {\n"
            "            Instance = this;\n"
            "        }\n"
            "\n"
            "        public void SetGap(float gap)\n"
            "        {\n"
            "            steerGap = gap;\n"
            "        }\n"
            "\n"
            "        public void SetGap(float gap, bool clamp)\n"
            "        {\n"
            "            steerGap = clamp ? Mathf.Clamp01(gap) : gap;\n"
            "        }\n"
            "\n"
            "        public void Reset()\n"
            "        {\n"
            "            steerGap = 0.30f;\n"
            "        }\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )
        script = """
out = file_outline("src/DrivingHud.cs")
out_no_fields = file_outline("src/DrivingHud.cs", include_fields=False)
awake = read_symbol("src/DrivingHud.cs", "Awake")
overloaded = read_symbol("src/DrivingHud.cs", "SetGap")
expr_prop = read_symbol("src/DrivingHud.cs", "EffectiveGap")
field_sym = read_symbol("src/DrivingHud.cs", "steerGap")

ambig_err = None
try:
    read_symbol("src/DrivingHud.cs", "Reset")
except WorkspaceError as exc:
    ambig_err = str(exc)

qualified_reset = read_symbol("src/DrivingHud.cs", "DrivingHud.Reset")

missing_err = None
try:
    read_symbol("src/DrivingHud.cs", "SetGapp")
except WorkspaceError as exc:
    missing_err = str(exc)

result = {
    "out": out,
    "out_no_fields": out_no_fields,
    "awake": awake,
    "overloaded": overloaded,
    "expr_prop": expr_prop,
    "field_sym": field_sym,
    "ambig_err": ambig_err,
    "qualified_reset": qualified_reset,
    "missing_err": missing_err,
}
"""
        res = run_query(self.workspace, script)["result"]
        by_qual = {s["qualified"]: s for s in res["out"]["symbols"]}
        self.assertEqual(res["out"]["language"], "csharp")
        self.assertIn("Game.UI", by_qual)
        self.assertIn("Game.UI.DrivingHud", by_qual)
        self.assertIn("Game.UI.DrivingHud.MaxSpeed", by_qual)
        self.assertIn("Game.UI.DrivingHud.Panels", by_qual)
        self.assertIn("Game.UI.DrivingHud.steerGap", by_qual)
        self.assertIn("[SerializeField]", by_qual["Game.UI.DrivingHud.steerGap"]["signature"])
        self.assertIn("Game.UI.DrivingHud.Instance", by_qual)
        self.assertIn("Game.UI.DrivingHud.EffectiveGap", by_qual)
        self.assertIn("Game.UI.DrivingHud.OnUpdated", by_qual)
        self.assertIn("Game.UI.DrivingHud.ItemSlot", by_qual)
        self.assertIn("Game.UI.DrivingHud.ItemSlot.Reset", by_qual)
        self.assertIn("Game.UI.DrivingHud.Awake", by_qual)

        nf_kinds = {s["kind"] for s in res["out_no_fields"]["symbols"]}
        self.assertNotIn("field", nf_kinds)
        self.assertNotIn("constant", nf_kinds)

        self.assertEqual(res["awake"]["qualified"], "Game.UI.DrivingHud.Awake")
        self.assertIn("Instance = this;", res["awake"]["text"])
        self.assertEqual(res["awake"]["sha256"], res["out"]["sha256"])

        self.assertEqual(res["overloaded"]["qualified"], "Game.UI.DrivingHud.SetGap")
        self.assertEqual(len(res["overloaded"]["overloads"]), 1)
        self.assertIn("bool clamp", res["overloaded"]["overloads"][0]["signature"])

        self.assertEqual(res["expr_prop"]["kind"], "property")
        self.assertIn("steerGap * 1.1f", res["expr_prop"]["text"])

        self.assertIn("[Header(", res["field_sym"]["text"])
        self.assertIn("ambiguous", res["ambig_err"])
        self.assertIn("ItemSlot.Reset", res["ambig_err"])
        self.assertEqual(res["qualified_reset"]["qualified"], "Game.UI.DrivingHud.Reset")
        self.assertIn("SetGap", res["missing_err"])

    def test_check_syntax_for_csharp_valid_and_invalid_cases(self):
        valid_cs = self.root / "src" / "Valid.cs"
        valid_cs.write_text(
            "using System;\n"
            "#region Core\n"
            "public class Valid\n"
            "{\n"
            "    public string Format(float x, bool ok)\n"
            "    {\n"
            "        // Comment with unmatched { ( [ \"\n"
            "        /* Block comment with } ] ) */\n"
            "        char q = '\\'';\n"
            "        string v = @\"verbatim \"\" { [ \n multi \";\n"
            "        string s = $\"val={x:F2}, brace={{ok}}, cond={(ok ? \"y\" : \"n\")}\";\n"
            "        string raw = \"\"\"raw { [ ( \"\"\";\n"
            "#if UNITY_EDITOR\n"
            "        if (ok)\n"
            "        {\n"
            "            return s + v + raw + q;\n"
            "        }\n"
            "#elif UNITY_WEBGL\n"
            "        if (!ok)\n"
            "        {\n"
            "            return s;\n"
            "        }\n"
            "#else\n"
            "        return s;\n"
            "#endif\n"
            "        return s;\n"
            "    }\n"
            "}\n"
            "#endregion\n",
            encoding="utf-8",
        )
        ok_res = run_query(self.workspace, 'check_syntax("src/Valid.cs")')["result"]
        self.assertTrue(ok_res["ok"], ok_res)
        self.assertEqual(ok_res["language"], "csharp")

        bad_cases = [
            ("unclosed_brace.cs", "public class A {\n    void F() {\n}\n", "Unclosed '{'"),
            ("mismatch_paren.cs", "public class A {\n    void F(int x] {}\n}\n", "Mismatched closing ']'"),
            ("unclosed_str.cs", "public class A {\n    string s = \"oops;\n}\n", "Unclosed string"),
            ("unclosed_comment.cs", "public class A {\n    /* never closed\n}\n", "Unclosed block comment"),
            ("unclosed_if.cs", "#if UNITY_EDITOR\npublic class A {}\n", "Unclosed #if"),
            ("elif_after_else.cs", "#if A\n#else\n#elif B\n#endif\n", "#elif after #else"),
            (
                "branch_mismatch.cs",
                "public class A {\n#if A\n    void F() {\n#else\n    void F() {}\n#endif\n    }\n}\n",
                "Mismatched bracket balance",
            ),
        ]
        for fname, content, expected_sub in bad_cases:
            with self.subTest(case=fname):
                (self.root / "src" / fname).write_text(content, encoding="utf-8")
                chk = run_query(self.workspace, f'check_syntax("src/{fname}")')["result"]
                self.assertFalse(chk["ok"], chk)
                self.assertEqual(chk["language"], "csharp")
                self.assertIn(expected_sub, chk["error"])
                self.assertIsInstance(chk["line"], int)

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

    def test_json_dumps_supports_ensure_ascii_and_separators(self):
        script = """
data = {"msg": "привет", "n": 1}
s_utf8 = json.dumps(data, ensure_ascii=False)
s_ascii = json.dumps(data, ensure_ascii=True)
s_compact = json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
bad_sep = False
try:
    json.dumps(data, separators=(",",))
except TypeError:
    bad_sep = True
result = {
    "s_utf8": s_utf8,
    "s_ascii": s_ascii,
    "s_compact": s_compact,
    "bad_sep": bad_sep,
}
"""
        res = run_query(self.workspace, script)["result"]
        self.assertIn("привет", res["s_utf8"])
        self.assertIn("\\u043f", res["s_ascii"])
        self.assertEqual(res["s_compact"], '{"msg":"привет","n":1}')
        self.assertTrue(res["bad_sep"])

    def test_code_nav_supports_lua_js_ts_and_json(self):
        # 1. Lua
        lua_file = self.root / "src" / "bot_ai.lua"
        lua_file.write_text(
            "--[=[\n"
            "  Block comment with unmatched function if end ( [\n"
            "]=]\n"
            "local MAX_RANGE = 900\n"
            "BotAI = {\n"
            "    version = 2,\n"
            "}\n"
            "\n"
            "function BotAI:Think(hero)\n"
            "    local function innerHelper(x)\n"
            "        return x + 1\n"
            "    end\n"
            "    for i = 1, 3 do\n"
            "        if hero.end_time then\n"
            "            repeat\n"
            "                i = innerHelper(i)\n"
            "            until i > 2\n"
            "        end\n"
            "    end\n"
            "end\n"
            "\n"
            "BotAI.Reset = function()\n"
            "    local s = [[long string with if end {]]\n"
            "    return s\n"
            "end\n",
            encoding="utf-8",
        )
        (self.root / "src" / "broken.lua").write_text(
            "function Bad()\n    repeat\n        x = 1\n    end\nend\n",
            encoding="utf-8",
        )

        # 2. TypeScript / JavaScript
        ts_file = self.root / "src" / "panel.ts"
        ts_file.write_text(
            "export const API_VERSION = 2;\n"
            "export type PanelId = 'vip' | 'shop';\n"
            "\n"
            "export interface PanelState {\n"
            "    open: boolean;\n"
            "}\n"
            "\n"
            "export class PanelController {\n"
            "    private activeId: PanelId = 'vip';\n"
            "\n"
            "    async openPanel(id: PanelId): Promise<void> {\n"
            "        const msg = `Opening ${id} / ${10 / 2}`;\n"
            "        const re = /panel\\/(\\w+)/gi;\n"
            "        if (re.test(msg)) {\n"
            "            this.activeId = id;\n"
            "        }\n"
            "    }\n"
            "}\n"
            "\n"
            "export const formatLabel = (name: string) => {\n"
            "    function helper(s: string) { return s.trim(); }\n"
            "    return helper(name);\n"
            "};\n",
            encoding="utf-8",
        )
        (self.root / "src" / "broken.js").write_text(
            "function oops() {\n  const s = `unclosed ${1 + 2};\n}\n",
            encoding="utf-8",
        )

        # 3. JSON
        json_file = self.root / "src" / "manifest.json"
        json_file.write_text(
            "{\n"
            '  "name": "car-obby",\n'
            '  "scripts": {\n'
            '    "build": "vite build",\n'
            '    "test": "vitest"\n'
            "  },\n"
            '  "tags": ["obby", "cars"]\n'
            "}\n",
            encoding="utf-8",
        )
        (self.root / "src" / "broken.json").write_text('{\n  "a": 1,\n}\n', encoding="utf-8")

        script = """
lua_ok = check_syntax("src/bot_ai.lua")
lua_bad = check_syntax("src/broken.lua")
lua_out = file_outline("src/bot_ai.lua")
lua_nested = file_outline("src/bot_ai.lua", include_nested=True)
lua_method = read_symbol("src/bot_ai.lua", "BotAI:Think")
lua_inner = read_symbol("src/bot_ai.lua", "innerHelper")

ts_ok = check_syntax("src/panel.ts")
js_bad = check_syntax("src/broken.js")
ts_out = file_outline("src/panel.ts")
ts_nested = file_outline("src/panel.ts", include_nested=True)
ts_method = read_symbol("src/panel.ts", "PanelController.openPanel")
ts_arrow = read_symbol("src/panel.ts", "formatLabel")
ts_inner = read_symbol("src/panel.ts", "helper")

json_ok = check_syntax("src/manifest.json")
json_bad = check_syntax("src/broken.json")
json_out = file_outline("src/manifest.json")
json_scripts = read_symbol("src/manifest.json", "scripts")
json_build = read_symbol("src/manifest.json", "scripts.build")

result = {
    "lua_ok": lua_ok,
    "lua_bad": lua_bad,
    "lua_quals": [s["qualified"] for s in lua_out["symbols"]],
    "lua_nested_quals": [s["qualified"] for s in lua_nested["symbols"]],
    "lua_method": lua_method,
    "lua_inner": lua_inner,
    "ts_ok": ts_ok,
    "js_bad": js_bad,
    "ts_quals": [s["qualified"] for s in ts_out["symbols"]],
    "ts_nested_quals": [s["qualified"] for s in ts_nested["symbols"]],
    "ts_method": ts_method,
    "ts_arrow": ts_arrow,
    "ts_inner": ts_inner,
    "json_ok": json_ok,
    "json_bad": json_bad,
    "json_quals": [s["qualified"] for s in json_out["symbols"]],
    "json_scripts": json_scripts,
    "json_build": json_build,
}
"""
        res = run_query(self.workspace, script)["result"]

        # Lua assertions
        self.assertTrue(res["lua_ok"]["ok"], res["lua_ok"])
        self.assertEqual(res["lua_ok"]["language"], "lua")
        self.assertFalse(res["lua_bad"]["ok"])
        self.assertIn("until", res["lua_bad"]["error"])
        self.assertIn("MAX_RANGE", res["lua_quals"])
        self.assertIn("BotAI", res["lua_quals"])
        self.assertIn("BotAI:Think", res["lua_quals"])
        self.assertIn("BotAI.Reset", res["lua_quals"])
        self.assertNotIn("BotAI:Think.innerHelper", res["lua_quals"])
        self.assertIn("BotAI:Think.innerHelper", res["lua_nested_quals"])
        self.assertEqual(res["lua_method"]["start_line"], 9)
        self.assertEqual(res["lua_method"]["end_line"], 20)
        self.assertIn("repeat", res["lua_method"]["text"])
        self.assertEqual(res["lua_inner"]["qualified"], "BotAI:Think.innerHelper")

        # TypeScript / JavaScript assertions
        self.assertTrue(res["ts_ok"]["ok"], res["ts_ok"])
        self.assertEqual(res["ts_ok"]["language"], "typescript")
        self.assertFalse(res["js_bad"]["ok"])
        self.assertEqual(res["js_bad"]["language"], "javascript")
        self.assertIn("template", res["js_bad"]["error"])
        self.assertIn("API_VERSION", res["ts_quals"])
        self.assertIn("PanelId", res["ts_quals"])
        self.assertIn("PanelState", res["ts_quals"])
        self.assertIn("PanelController", res["ts_quals"])
        self.assertIn("PanelController.openPanel", res["ts_quals"])
        self.assertIn("formatLabel", res["ts_quals"])
        self.assertNotIn("formatLabel.helper", res["ts_quals"])
        self.assertIn("formatLabel.helper", res["ts_nested_quals"])
        self.assertEqual(res["ts_method"]["kind"], "async_method")
        self.assertIn("this.activeId = id;", res["ts_method"]["text"])
        self.assertEqual(res["ts_arrow"]["kind"], "function")
        self.assertEqual(res["ts_inner"]["qualified"], "formatLabel.helper")

        # JSON assertions
        self.assertTrue(res["json_ok"]["ok"], res["json_ok"])
        self.assertEqual(res["json_ok"]["language"], "json")
        self.assertFalse(res["json_bad"]["ok"])
        self.assertEqual(res["json_bad"]["language"], "json")
        self.assertIn("name", res["json_quals"])
        self.assertIn("scripts", res["json_quals"])
        self.assertIn("scripts.build", res["json_quals"])
        self.assertIn("tags", res["json_quals"])
        self.assertEqual(res["json_scripts"]["start_line"], 3)
        self.assertEqual(res["json_scripts"]["end_line"], 6)
        self.assertIn('"vite build"', res["json_scripts"]["text"])
        self.assertEqual(res["json_build"]["start_line"], 4)


class UnifiedRunCodeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="project-files-run-code-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "app"
        (self.root / "src").mkdir(parents=True)
        (self.root / "src" / "a.py").write_text("ALPHA = 1\nBETA = 2\nGAMMA = 3\n", encoding="utf-8")
        (self.root / "src" / "b.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
        self.workspace = Workspace(self.root)

    async def test_run_code_edits_creates_moves_files_and_supports_multi_project(self):
        second_root = self.root.parent / "lib"
        second_root.mkdir()
        (second_root / "cfg.txt").write_text("MODE=dev\n", encoding="utf-8")
        second = Workspace(second_root)

        script = """
va = read_version("src/a.py")
r1 = batch_replace("src/a.py", va["sha256"], [
    ("ALPHA = 1", "ALPHA = 10"),
    {"old_text": "GAMMA = 3", "new_text": "GAMMA = 30"},
])
vb = read_version("src/b.py")
r2 = replace_lines("src/b.py", vb["sha256"], 2, 2, "LINE_TWO")
d1 = create_directory("src/out")
f1 = create_file("src/out/draft.txt", "hello\\n")
m1 = move_file("src/out/draft.txt", "src/out/final.txt")

lib = get_project("lib")
vc = lib.read_version("cfg.txt")
r3 = lib.replace_text("cfg.txt", vc["sha256"], "MODE=dev", "MODE=prod")

result = {
    "edits_applied": r1["edits_applied"],
    "b_written": r2["written"],
    "dir_written": d1["written"],
    "file_written": f1["written"],
    "moved_to": m1["destination"],
    "lib_written": r3["written"],
}
"""
        reply = await run_code(self.workspace, script, projects=(self.workspace, second))
        self.assertEqual(
            reply["result"],
            {
                "edits_applied": 2,
                "b_written": True,
                "dir_written": True,
                "file_written": True,
                "moved_to": "src/out/final.txt",
                "lib_written": True,
            },
        )
        self.assertEqual(reply["stats"]["write_ops"], 6)
        self.assertEqual(
            (self.root / "src" / "a.py").read_text(encoding="utf-8"),
            "ALPHA = 10\nBETA = 2\nGAMMA = 30\n",
        )
        self.assertEqual(
            (self.root / "src" / "b.py").read_text(encoding="utf-8"),
            "line1\nLINE_TWO\nline3\n",
        )
        self.assertFalse((self.root / "src" / "out" / "draft.txt").exists())
        self.assertEqual((self.root / "src" / "out" / "final.txt").read_text(encoding="utf-8"), "hello\n")
        self.assertEqual((second_root / "cfg.txt").read_text(encoding="utf-8"), "MODE=prod\n")

    async def test_run_code_global_dry_run_previews_without_modifying_disk(self):
        before_a = (self.root / "src" / "a.py").read_bytes()
        script = """
va = read_version("src/a.py")
p1 = replace_text("src/a.py", va["sha256"], "BETA = 2", "BETA = 20")
p2 = create_directory("src/preview_dir")
p3 = create_file("src/new_file.txt", "preview")
p4 = move_file("src/b.py", "src/b_renamed.py")
result = {
    "p1_written": p1["written"],
    "has_diff": "+BETA = 20" in p1["diff"],
    "p2_written": p2["written"],
    "p3_written": p3["written"],
    "p4_written": p4["written"],
}
"""
        reply = await run_code(self.workspace, script, dry_run=True)
        self.assertEqual(
            reply["result"],
            {
                "p1_written": False,
                "has_diff": True,
                "p2_written": False,
                "p3_written": False,
                "p4_written": False,
            },
        )
        self.assertTrue(reply["stats"]["dry_run"])
        self.assertEqual(reply["stats"]["write_ops"], 4)
        self.assertEqual((self.root / "src" / "a.py").read_bytes(), before_a)
        self.assertFalse((self.root / "src" / "preview_dir").exists())
        self.assertFalse((self.root / "src" / "new_file.txt").exists())
        self.assertTrue((self.root / "src" / "b.py").exists())
        self.assertFalse((self.root / "src" / "b_renamed.py").exists())

    async def test_run_code_compact_edit_omits_diff_by_default_unless_requested(self):
        script = """
va = read_version("src/a.py")
r_compact = replace_text("src/a.py", va["sha256"], "ALPHA = 1", "ALPHA = 10\\nEXTRA = 99")
r_with_diff = batch_replace(
    "src/a.py",
    r_compact["sha256"],
    [{"old_text": "BETA = 2", "new_text": "BETA = 20"}],
    include_diff=True,
)
vb = read_version("src/b.py")
r_lines_compact = replace_lines("src/b.py", vb["sha256"], 2, 2, "LINE_2_NEW")
r_dry = replace_lines("src/b.py", r_lines_compact["sha256"], 1, 1, "LINE_1_PREVIEW", dry_run=True)
result = {
    "r_compact": r_compact,
    "r_with_diff": r_with_diff,
    "r_lines_compact": r_lines_compact,
    "r_dry": r_dry,
}
"""
        reply = await run_code(self.workspace, script)
        res = reply["result"]
        self.assertTrue(res["r_compact"]["written"])
        self.assertNotIn("diff", res["r_compact"])
        self.assertEqual(res["r_compact"]["lines_added"], 2)
        self.assertEqual(res["r_compact"]["lines_removed"], 1)

        self.assertTrue(res["r_with_diff"]["written"])
        self.assertIn("+BETA = 20", res["r_with_diff"]["diff"])
        self.assertEqual(res["r_with_diff"]["lines_added"], 1)
        self.assertEqual(res["r_with_diff"]["lines_removed"], 1)

        self.assertTrue(res["r_lines_compact"]["written"])
        self.assertNotIn("diff", res["r_lines_compact"])
        self.assertEqual(res["r_lines_compact"]["lines_added"], 1)

        self.assertFalse(res["r_dry"]["written"])
        self.assertIn("+LINE_1_PREVIEW", res["r_dry"]["diff"])
        self.assertEqual(res["r_dry"]["lines_added"], 1)

    async def test_run_code_enforces_write_limit_read_only_and_stale_sha(self):
        limit_script = """
try:
    for i in range(4):
        create_file(f"src/f_{i}.txt", "x")
except Exception:
    result = "swallowed"
"""
        with self.assertRaises(SandboxError) as limit_ctx:
            await run_code(self.workspace, limit_script, max_write_ops=2)
        self.assertIn("maximum write operations", str(limit_ctx.exception))

        stale_script = """
va = read_version("src/a.py")
replace_text("src/a.py", va["sha256"], "ALPHA = 1", "ALPHA = 2")
caught = None
try:
    replace_text("src/a.py", va["sha256"], "BETA = 2", "BETA = 3")
except WorkspaceError as err:
    caught = str(err)
result = bool(caught)
"""
        stale_reply = await run_code(self.workspace, stale_script)
        self.assertTrue(stale_reply["result"])

        with self.assertRaises(SandboxError):
            await run_code(self.workspace, 'create_file("src/ro.txt", "nope")', read_only=True)


    async def test_run_code_records_unity_logical_errors_in_telemetry_without_false_positives(self):
        class _FakeUnityError(RuntimeError):
            pass

        class _FakeUnityBridge:
            url = "http://127.0.0.1:8080/mcp"

            async def list_tools(self, search="", include_schema=False):
                return {"tools": []}

            async def list_resources(self):
                return {"resources": [], "templates": []}

            async def read_resource(self, uri, include_binary=False):
                return {"uri": uri, "contents": []}

            async def call_tool(self, name, arguments=None, timeout=None, include_binary=False):
                mode = (arguments or {}).get("mode", "ok")
                if mode == "ok_refresh":
                    return {
                        "tool": name,
                        "structured_content": {
                            "result": {"success": "True", "message": "Ready", "error": "None", "data": "ok"}
                        },
                        "content": [],
                    }
                if mode == "ok_exec":
                    return {
                        "tool": name,
                        "structured_content": {
                            "success": True, "message": "Code executed successfully.",
                            "data": {"result": "OK: Rebuilt PanelPets"}
                        },
                        "content": [],
                    }
                if mode == "err_prefix":
                    return {
                        "tool": name,
                        "structured_content": {
                            "success": True, "message": "Code executed successfully.",
                            "data": {"result": "ERR: PanelPets not found"}
                        },
                        "content": [],
                    }
                if mode == "is_error_top":
                    return {
                        "tool": name,
                        "isError": True,
                        "content": [{"type": "text", "text": "Scene load failed"}],
                    }
                if mode == "is_error_json":
                    return {
                        "tool": name,
                        "content": [{"type": "text", "text": json.dumps({"isError": True, "message": "Missing prefab"})}],
                    }
                if mode == "success_false":
                    return {
                        "tool": name,
                        "content": [{"type": "text", "text": json.dumps({"success": False, "error": "Compile failed"})}],
                    }
                if mode == "plain_err_text":
                    return {
                        "tool": name,
                        "content": [{"type": "text", "text": "ERR: In Play Mode\nDetails..."}],
                    }
                if mode == "raise_is_error":
                    raise _FakeUnityError("Unity MCP tool 'execute_code' failed: upstream tool returned isError=True")
                return {"tool": name, "content": [{"type": "text", "text": "{}"}]}

        bridge = _FakeUnityBridge()

        # 1. Clean calls produce NO unity_errors (including string 'error': 'None' from refresh_unity)
        clean_sink = {}
        await run_code(
            self.workspace,
            'unity.call_json("refresh_unity", {"mode": "ok_refresh"})\nunity.call_json("execute_code", {"mode": "ok_exec"})\nresult = True',
            bridge=bridge,
            error_type=_FakeUnityError,
            telemetry_sink=clean_sink,
        )
        self.assertNotIn("unity_errors", clean_sink)

        # 2. All logical error shapes + caught UnityBridgeError are captured in telemetry
        err_sink = {}
        script = """
a = unity.call_json("execute_code", {"mode": "err_prefix"})
b = unity.call_tool("manage_scene", {"mode": "is_error_top"})
c = unity.call_json("manage_gameobject", {"mode": "is_error_json"})
d = unity.call_json("refresh_unity", {"mode": "success_false"})
e = unity.call_tool("execute_code", {"mode": "plain_err_text"})
caught = False
try:
    unity.call_tool("execute_code", {"mode": "raise_is_error"})
except UnityBridgeError:
    caught = True
result = {"caught": caught, "a_msg": a["data"]["result"]}
"""
        reply = await run_code(
            self.workspace,
            script,
            bridge=bridge,
            error_type=_FakeUnityError,
            telemetry_sink=err_sink,
        )
        self.assertTrue(reply["result"]["caught"])
        uerrs = err_sink.get("unity_errors", [])
        self.assertEqual(len(uerrs), 6)
        self.assertEqual(
            [(u["tool"], u["kind"]) for u in uerrs],
            [
                ("execute_code", "err_prefix"),
                ("manage_scene", "is_error"),
                ("manage_gameobject", "is_error"),
                ("refresh_unity", "success_false"),
                ("execute_code", "err_prefix"),
                ("execute_code", "is_error"),
            ],
        )
        self.assertIn("PanelPets not found", uerrs[0]["message"])
        self.assertIn("In Play Mode", uerrs[4]["message"])


class CodeModeStdioTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="project-files-code-mode-mcp-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "app"
        (self.root / "pkg").mkdir(parents=True)
        (self.root / "pkg" / "one.py").write_text("VALUE = 7\n", encoding="utf-8")
        (self.root / "pkg" / "two.py").write_text("VALUE = 35\n", encoding="utf-8")

    def server(self, *flags):
        return stdio_client(StdioServerParameters(
            command=sys.executable, args=["-B", str(SERVER), "--root", str(self.root), *flags]
        ))

    async def test_query_project_works_over_mcp_in_read_only_mode(self):
        async with self.server("--read-only") as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                script = """
total = 0
for path in walk_files("pkg", "*.py"):
    m = re.search(r"VALUE\\s*=\\s*(\\d+)", read_text(path))
    if m:
        total += int(m.group(1))
result = total
"""
                reply = await client.call_tool("query_project", {"code": script})
                self.assertFalse(reply.isError, reply)
                self.assertEqual(output(reply)["result"], 42)
                blocked = await client.call_tool("query_project", {"code": "import os"})
                self.assertTrue(blocked.isError)

    async def test_query_project_across_multiple_roots_over_mcp(self):
        second = self.root.parent / "lib"
        second.mkdir()
        (second / "const.py").write_text("VALUE = 100\n", encoding="utf-8")
        async with self.server("--root", str(second), "--read-only") as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                # Omit `project` to query across all active projects in one call
                cross_script = """
totals = {}
for info in list_projects():
    proj = get_project(info["root"])
    subtotal = 0
    for path in proj.walk_files(".", "*.py"):
        m = re.search(r"VALUE\\s*=\\s*(\\d+)", proj.read_text(path))
        if m:
            subtotal += int(m.group(1))
    totals[info["name"]] = subtotal
result = totals
"""
                cross_reply = await client.call_tool("query_project", {"code": cross_script})
                self.assertFalse(cross_reply.isError, cross_reply)
                self.assertEqual(output(cross_reply)["result"], {"app": 42, "lib": 100})

                # Pass explicit `project` for default workspace while still able to inspect another project
                scoped_script = """
result = {
    "default_files": walk_files(".", "*.py"),
    "other_const": read_text("const.py", project="lib").strip(),
}
"""
                scoped_reply = await client.call_tool(
                    "query_project", {"code": scoped_script, "project": "app"}
                )
                self.assertFalse(scoped_reply.isError, scoped_reply)
                self.assertEqual(
                    output(scoped_reply)["result"],
                    {"default_files": ["pkg/one.py", "pkg/two.py"], "other_const": "VALUE = 100"},
                )

                # Omitting `project` in both tool call and script helper still errors cleanly
                ambiguous = await client.call_tool("query_project", {"code": 'walk_files(".", "*.py")'})
                self.assertTrue(ambiguous.isError)

    async def test_run_code_logs_telemetry_and_exposes_activity_stats_over_mcp(self):
        log_path = self.root.parent / "activity-test.jsonl"
        async with self.server("--code-mode", "--activity-log", str(log_path)) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                bad = await client.call_tool(
                    "run_code",
                    {"code": 't = read_text("pkg/one.py")\n_ = missing_api_xyz'},
                )
                self.assertTrue(bad.isError)

                ok_reply = await client.call_tool(
                    "run_code",
                    {"code": 'result = read_text("pkg/one.py").strip()'},
                )
                self.assertFalse(ok_reply.isError, ok_reply)

                stats_reply = await client.call_tool(
                    "run_code",
                    {"code": 'result = {"stats": activity_stats(), "logs": activity_logs(limit=10)}'},
                )
                self.assertFalse(stats_reply.isError, stats_reply)
                data = output(stats_reply)["result"]
                stats = data["stats"]
                entries = data["logs"]["entries"]
                self.assertEqual(stats["source"], "telemetry")
                self.assertEqual(stats["error_count"], 1)
                self.assertEqual(stats["missing_names"], {"missing_api_xyz": 1})
                self.assertEqual(stats["wasted_turns"]["retry_calls"], 1)
                self.assertEqual(entries[0]["error_code"], "missing_name")
                self.assertEqual(entries[0]["stats"]["io_calls"], 1)
                self.assertEqual(entries[0]["projects"], ["app"])
                self.assertEqual(entries[1]["retry_of"], entries[0]["id"])
