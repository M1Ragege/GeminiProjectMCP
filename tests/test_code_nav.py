import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import code_mode
from code_mode import SandboxError, run_query
import code_nav
import workspace
from workspace import Workspace, WorkspaceError


class CodeNavTests(unittest.TestCase):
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
        for sym in res["out_all"]["symbols"]:
            self.assertEqual(sym["start_line"], sym["line"])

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

    def test_csharp_tree_sitter_backend_env_toggle_utf8_preproc_cst_outline_and_fallback(self):
        class _FakeNode:
            def __init__(
                self,
                node_type: str,
                start_point: tuple[int, int],
                end_point: tuple[int, int],
                start_byte: int = 0,
                end_byte: int = 0,
                *,
                children: list | None = None,
                fields: dict | None = None,
                is_missing: bool = False,
                has_error: bool = False,
            ):
                self.type = node_type
                self.start_point = start_point
                self.end_point = end_point
                self.start_byte = start_byte
                self.end_byte = end_byte
                self.children = list(children or [])
                self._fields = dict(fields or {})
                self.is_missing = is_missing
                self.has_error = has_error or is_missing or node_type == "ERROR" or any(
                    ch.has_error for ch in self.children
                )

            def child_by_field_name(self, name: str):
                return self._fields.get(name)

        class _FakeTree:
            def __init__(self, root):
                self.root_node = root

        def _span(raw: bytes, needle: str, occurrence: int = 0) -> tuple[int, int, tuple[int, int], tuple[int, int]]:
            nb = needle.encode("utf-8")
            pos = -1
            for _ in range(occurrence + 1):
                pos = raw.index(nb, pos + 1)
            end = pos + len(nb)
            s_lines = raw[:pos].split(b"\n")
            e_lines = raw[:end].split(b"\n")
            return pos, end, (len(s_lines) - 1, len(s_lines[-1])), (len(e_lines) - 1, len(e_lines[-1]))

        try:
            # 1. MCP_CSHARP_PARSER=heuristic disables tree-sitter cleanly
            with patch.dict(os.environ, {"MCP_CSHARP_PARSER": "heuristic"}, clear=False):
                code_nav.reset_csharp_parser_cache()
                info = code_nav.csharp_parser_info()
                self.assertEqual(info["backend"], "heuristic")
                self.assertEqual(info["mode"], "heuristic")
                self.assertFalse(info["tree_sitter_available"])
                chk = code_nav.check_csharp_syntax("public class Ok { int x = 1; }\n", "Ok.cs")
                self.assertTrue(chk["ok"])
                self.assertEqual(chk["parser"], "heuristic")

            # 2. Mocked tree-sitter: MISSING ';' with Cyrillic prefix computes accurate UTF-8 char offset
            utf8_cs = 'public class Ру\n{\n    string текст = "привет"\n}\n'
            utf8_bytes = utf8_cs.encode("utf-8")
            # Place missing ';' right after closing quote on line 3 (row=2)
            line3_bytes = utf8_cs.splitlines()[2].encode("utf-8")
            miss_node = _FakeNode(
                ";",
                (2, len(line3_bytes)),
                (2, len(line3_bytes)),
                len(utf8_bytes) - 3,
                len(utf8_bytes) - 3,
                is_missing=True,
            )
            err_root = _FakeNode("compilation_unit", (0, 0), (3, 1), 0, len(utf8_bytes), children=[miss_node])

            class _MissingParser:
                def parse(self, _raw: bytes):
                    return _FakeTree(err_root)

            with patch.object(code_nav, "_get_rust_csharp_ast", return_value=None), \
                    patch.object(code_nav, "_get_ts_csharp_parser", return_value=_MissingParser()):
                chk_miss = code_nav.check_csharp_syntax(utf8_cs, "Ru.cs")
            self.assertFalse(chk_miss["ok"])
            self.assertEqual(chk_miss["parser"], "tree-sitter")
            self.assertEqual(chk_miss["line"], 3)
            # len('    string текст = "привет"') == 27 -> 1-based char offset is 28 (NOT UTF-8 byte offset 39)
            self.assertEqual(chk_miss["offset"], len(utf8_cs.splitlines()[2]) + 1)
            self.assertIn("missing ';'", chk_miss["error"])

            # 3. Mocked tree-sitter: #if / #elif / #else preprocessor branches validated per-branch
            preproc_cs = (
                "public class PlatformView\n"
                "{\n"
                "#if UNITY_EDITOR\n"
                "    public int Mode() { return 1; }\n"
                "#elif UNITY_WEBGL\n"
                "    public int Mode() { return 2; }\n"
                "#else\n"
                "    public int Mode() { return 3; }\n"
                "#endif\n"
                "}\n"
            )
            views = code_nav._cs_extract_preprocessor_branch_views(preproc_cs)
            self.assertEqual(len(views), 3)
            for v in views:
                self.assertEqual(len(v.splitlines()), len(preproc_cs.splitlines()))

            seen_views: list[bytes] = []

            class _BranchAwareParser:
                def parse(self, raw: bytes):
                    seen_views.append(raw)
                    if b"#if" in raw:
                        # Simulate grammar choking on raw preprocessor directives
                        e = _FakeNode("ERROR", (2, 0), (2, 3), 0, 3)
                        return _FakeTree(_FakeNode("compilation_unit", (0, 0), (9, 1), children=[e]))
                    return _FakeTree(_FakeNode("compilation_unit", (0, 0), (9, 1), has_error=False))

            with patch.object(code_nav, "_get_rust_csharp_ast", return_value=None), \
                    patch.object(code_nav, "_get_ts_csharp_parser", return_value=_BranchAwareParser()):
                chk_pre = code_nav.check_csharp_syntax(preproc_cs, "PlatformView.cs")
            self.assertTrue(chk_pre["ok"], chk_pre)
            self.assertEqual(chk_pre["parser"], "tree-sitter")
            self.assertGreaterEqual(len(seen_views), 4)  # initial parse + 3 branch views

            # Failing inside #else branch still reports exact line number
            class _ElseFailParser:
                def parse(self, raw: bytes):
                    if b"#if" in raw or b"return 3" in raw:
                        sb = raw.find(b"return 3")
                        row = 7 if sb >= 0 else 2
                        e = _FakeNode("ERROR", (row, 4), (row, 12), max(0, sb), max(0, sb) + 8)
                        return _FakeTree(_FakeNode("compilation_unit", (0, 0), (9, 1), children=[e]))
                    return _FakeTree(_FakeNode("compilation_unit", (0, 0), (9, 1), has_error=False))

            with patch.object(code_nav, "_get_rust_csharp_ast", return_value=None), \
                    patch.object(code_nav, "_get_ts_csharp_parser", return_value=_ElseFailParser()):
                chk_else_bad = code_nav.check_csharp_syntax(preproc_cs, "PlatformView.cs")
            self.assertFalse(chk_else_bad["ok"])
            self.assertEqual(chk_else_bad["parser"], "tree-sitter")
            self.assertEqual(chk_else_bad["line"], 8)

            # 4. Mocked tree-sitter CST outline extraction (file-scoped ns, class, [SerializeField], const, prop, method, event)
            outline_cs = (
                "namespace Game.Core;\n"
                "public class CarEngine\n"
                "{\n"
                "    private const float MaxRpm = 8000f;\n"
                "    [SerializeField]\n"
                "    private float torque = 120f;\n"
                "    public float Rpm => torque * 10f;\n"
                "    public event System.Action OnRev;\n"
                "    public void Rev() { }\n"
                "}\n"
            )
            ob = outline_cs.encode("utf-8")

            def _ident(tok: str, occ: int = 0) -> _FakeNode:
                sb, eb, sp, ep = _span(ob, tok, occ)
                return _FakeNode("identifier", sp, ep, sb, eb)

            ns_name_sb, ns_name_eb, ns_name_sp, ns_name_ep = _span(ob, "Game.Core")
            ns_node = _FakeNode(
                "file_scoped_namespace_declaration",
                (0, 0),
                (0, 20),
                0,
                20,
                fields={"name": _FakeNode("qualified_name", ns_name_sp, ns_name_ep, ns_name_sb, ns_name_eb)},
            )
            const_mod_sb, const_mod_eb, const_mod_sp, const_mod_ep = _span(ob, "const")
            const_decl = _FakeNode(
                "field_declaration",
                (3, 4),
                (3, 39),
                children=[
                    _FakeNode("modifier", const_mod_sp, const_mod_ep, const_mod_sb, const_mod_eb),
                    _FakeNode(
                        "variable_declaration",
                        (3, 18),
                        (3, 38),
                        children=[_FakeNode("variable_declarator", (3, 24), (3, 38), fields={"name": _ident("MaxRpm")})],
                    ),
                ],
            )
            attr_node = _FakeNode("attribute_list", (4, 4), (4, 20))
            field_decl = _FakeNode(
                "field_declaration",
                (4, 4),
                (5, 32),
                children=[
                    attr_node,
                    _FakeNode(
                        "variable_declaration",
                        (5, 4),
                        (5, 31),
                        children=[_FakeNode("variable_declarator", (5, 18), (5, 31), fields={"name": _ident("torque")})],
                    ),
                ],
            )
            prop_decl = _FakeNode("property_declaration", (6, 4), (6, 37), fields={"name": _ident("Rpm")})
            ev_decl = _FakeNode(
                "event_field_declaration",
                (7, 4),
                (7, 37),
                children=[
                    _FakeNode(
                        "variable_declaration",
                        (7, 17),
                        (7, 36),
                        children=[_FakeNode("variable_declarator", (7, 31), (7, 36), fields={"name": _ident("OnRev")})],
                    )
                ],
            )
            meth_decl = _FakeNode("method_declaration", (8, 4), (8, 25), fields={"name": _ident("Rev")})
            cls_body = _FakeNode(
                "declaration_list",
                (2, 0),
                (9, 1),
                children=[const_decl, field_decl, prop_decl, ev_decl, meth_decl],
            )
            cls_node = _FakeNode(
                "class_declaration",
                (1, 0),
                (9, 1),
                fields={"name": _ident("CarEngine"), "body": cls_body},
            )
            outline_root = _FakeNode("compilation_unit", (0, 0), (9, 1), children=[ns_node, cls_node])

            class _OutlineParser:
                def parse(self, _raw: bytes):
                    return _FakeTree(outline_root)

            with patch.object(code_nav, "_get_rust_csharp_ast", return_value=None), \
                    patch.object(code_nav, "_get_ts_csharp_parser", return_value=_OutlineParser()):
                ts_out = code_nav.extract_csharp_outline(outline_cs, "CarEngine.cs", include_fields=True)
                ts_no_fields = code_nav.extract_csharp_outline(outline_cs, "CarEngine.cs", include_fields=False)

            self.assertEqual(ts_out["parser"], "tree-sitter")
            by_q = {s["qualified"]: s for s in ts_out["symbols"]}
            self.assertIn("Game.Core", by_q)
            self.assertEqual(by_q["Game.Core.CarEngine"]["kind"], "class")
            self.assertEqual(by_q["Game.Core.CarEngine.MaxRpm"]["kind"], "constant")
            self.assertEqual(by_q["Game.Core.CarEngine.torque"]["kind"], "field")
            self.assertEqual(by_q["Game.Core.CarEngine.torque"]["attr_line"], 5)
            self.assertIn("[SerializeField]", by_q["Game.Core.CarEngine.torque"]["signature"])
            self.assertEqual(by_q["Game.Core.CarEngine.Rpm"]["kind"], "property")
            self.assertEqual(by_q["Game.Core.CarEngine.OnRev"]["kind"], "event")
            self.assertEqual(by_q["Game.Core.CarEngine.Rev"]["kind"], "method")
            self.assertNotIn("Game.Core.CarEngine.torque", {s["qualified"] for s in ts_no_fields["symbols"]})
            self.assertNotIn("Game.Core.CarEngine.MaxRpm", {s["qualified"] for s in ts_no_fields["symbols"]})

            # 5. Fallback to heuristic outline if CST has error and extracted 0 symbols
            class _EmptyErrParser:
                def parse(self, _raw: bytes):
                    e = _FakeNode("ERROR", (0, 0), (0, 5))
                    return _FakeTree(_FakeNode("compilation_unit", (0, 0), (1, 0), children=[e]))

            with patch.object(code_nav, "_get_rust_csharp_ast", return_value=None), \
                    patch.object(code_nav, "_get_ts_csharp_parser", return_value=_EmptyErrParser()):
                fb_out = code_nav.extract_csharp_outline(outline_cs, "CarEngine.cs")
            self.assertEqual(fb_out["parser"], "heuristic")
            self.assertTrue(any(s["name"] == "CarEngine" for s in fb_out["symbols"]))

            # 6. Mocked Rust _mcp_fastcore C# AST backend priority & delegation
            rust_calls: list[str] = []

            class _FakeRustCsAst:
                @staticmethod
                def check_csharp_syntax(_text: str, p: str):
                    rust_calls.append("syntax")
                    return {"path": p, "ok": False, "language": "csharp", "parser": "rust-tree-sitter",
                            "error": "Syntax error: missing ';'.", "line": 1, "offset": 10, "text": "", "lines": 1, "errors": []}

                @staticmethod
                def extract_csharp_outline(_text: str, p: str, *, include_fields: bool = True):
                    rust_calls.append(f"outline:{include_fields}")
                    return {"path": p, "language": "csharp", "parser": "rust-tree-sitter", "total_lines": 1,
                            "symbols": [{"name": "CarEngine", "qualified": "CarEngine", "kind": "class", "line": 1, "end_line": 1, "signature": "class CarEngine"}]}

            with patch.object(code_nav, "_get_rust_csharp_ast", return_value=_FakeRustCsAst):
                r_info = code_nav.csharp_parser_info()
                self.assertEqual(r_info["backend"], "rust-tree-sitter")
                self.assertTrue(r_info["rust_available"])
                self.assertTrue(r_info["tree_sitter_available"])
                r_chk = code_nav.check_csharp_syntax("public class Semi { void F() { int x = 1 } }\n", "Semi.cs")
                self.assertFalse(r_chk["ok"])
                self.assertEqual(r_chk["parser"], "rust-tree-sitter")
                r_out = code_nav.extract_csharp_outline(outline_cs, "CarEngine.cs", include_fields=False)
                self.assertEqual(r_out["parser"], "rust-tree-sitter")
                self.assertEqual(rust_calls, ["syntax", "outline:False"])

            # 7. Live tree-sitter (rust-tree-sitter or pip tree-sitter) smoke check if available
            code_nav.reset_csharp_parser_cache()
            live_info = code_nav.csharp_parser_info()
            if live_info["tree_sitter_available"]:
                expected_parser = live_info["backend"]
                bad_semi = "public class Semi { public void F() { int x = 1 } }\n"
                live_bad = code_nav.check_csharp_syntax(bad_semi, "Semi.cs")
                self.assertFalse(live_bad["ok"], live_bad)
                self.assertEqual(live_bad["parser"], expected_parser)
                live_ok = code_nav.check_csharp_syntax(preproc_cs, "PlatformView.cs")
                self.assertTrue(live_ok["ok"], live_ok)
                self.assertEqual(live_ok["parser"], expected_parser)
                live_out = code_nav.extract_csharp_outline(outline_cs, "CarEngine.cs")
                self.assertEqual(live_out["parser"], expected_parser)
                live_qs = {s["qualified"] for s in live_out["symbols"]}
                self.assertIn("Game.Core.CarEngine.Rev", live_qs)
                self.assertIn("Game.Core.CarEngine.torque", live_qs)
        finally:
            code_nav.reset_csharp_parser_cache()



if __name__ == "__main__":
    unittest.main()
