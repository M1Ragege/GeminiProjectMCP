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

from activity_log import ActivityLogger, classify_error, read_entries, telemetry_path_for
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

    def test_stdout_keeps_result_and_counts_omitted_chars(self):
        limit = code_mode.MAX_STDOUT_CHARS
        exact = run_query(self.workspace, f"print('a' * {limit}, end='')")
        self.assertNotIn("stdout_truncated", exact)
        reply = run_query(self.workspace, """
print("a" * 15998, end="")
print("я", "б", sep="→", end="")
print("c" * 33)
result = available_apis()["limits"]["max_stdout_chars"]
""")
        self.assertEqual(reply["result"], limit)
        self.assertTrue(reply["stdout_truncated"])
        self.assertEqual(reply["stdout"], "a" * 15998 + "я→")
        self.assertEqual(reply["stdout_total_chars"], 16035)
        self.assertEqual(reply["stdout_omitted_chars"], 35)

    def test_stdout_yields_to_result_in_serialized_budget(self):
        reply = run_query(self.workspace, r'print("\n" * 15000); result = "x" * 55000')
        self.assertEqual(len(reply["result"]), 55000)
        self.assertLessEqual(len(json.dumps(reply, ensure_ascii=False)), code_mode.MAX_OUTPUT_CHARS)
        self.assertTrue(reply["stdout_truncated"])
        self.assertEqual(reply["stdout_omitted_chars"], 15001 - len(reply["stdout"]))

    def test_missing_file_suggests_meta_siblings_and_respects_scope(self):
        from project_scopes import ProjectScope
        for name in ("SnowDrifts.asset", "SnowDrifts.asset.meta", "SnowDrifts.unity.meta"):
            (self.root / "src" / name).write_text("test", encoding="utf-8")
        self.workspace.set_scope(ProjectScope(unity_scenes=["other.unity"]))
        reply = run_query(self.workspace, """
try:
    read_text("src/SnowDrifts.png.meta")
except FileNotFoundError as exc:
    result = str(exc)
""")
        self.assertIn("src/SnowDrifts.asset.meta", reply["result"])
        self.assertNotIn("SnowDrifts.unity.meta", reply["result"])
        self.workspace.set_scope(ProjectScope(excluded_dirs=["src"]))
        with self.assertRaisesRegex(WorkspaceError, "скрытой папке"):
            self.workspace.read("src/SnowDrifts.png.meta", 1, 10)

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

    def test_telemetry_sink_captures_timings_ops_truncations_and_partial_stats_on_error(self):
        ok_sink: dict = {}
        ok_reply = run_query(
            self.workspace,
            'hits = search_text("def", path="src", max_matches=1)\nver = read_version("src/alpha.py", max_chars=10)\nno_txt = read_version("src/alpha.py", max_chars=10, include_text=False)\nresult = {"hits": len(hits["matches"]), "no_txt_sha": no_txt["sha256"] == ver["sha256"], "no_txt_empty": no_txt["text"] == "", "no_txt_trunc": no_txt["truncated"]}',
            telemetry_sink=ok_sink,
        )
        self.assertEqual(ok_reply["result"], {"hits": 1, "no_txt_sha": True, "no_txt_empty": True, "no_txt_trunc": False})
        self.assertEqual(ok_sink["stats"]["io_calls"], 3)
        self.assertIn("search_text", ok_sink["ops"])
        self.assertIn("read_version", ok_sink["ops"])
        self.assertEqual(ok_sink["truncations"].get("search_text:max_matches"), 1)
        self.assertEqual(ok_sink["truncations"].get("read_version"), 1)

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
        self.assertNotIn("retry_of", second_entry)
        self.assertEqual(res["stats"]["source"], "telemetry")
        self.assertEqual(res["stats"]["error_count"], 1)
        self.assertEqual(res["stats"]["wasted_turns"]["retry_calls"], 0)
        self.assertEqual(res["stats"]["missing_names"], {"bad_sym": 1})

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

set_slice_err = None
del_slice_err = None
sample_d = {"matches": [1, 2, 3], "truncated": False}
try:
    sample_d[:2] = [9]
except TypeError as exc:
    set_slice_err = str(exc)
try:
    del sample_d[:2]
except TypeError as exc:
    del_slice_err = str(exc)

result = {
    "eof_short": eof_short,
    "eof_empty": eof_empty,
    "slice_err": slice_err,
    "empty_dict_err": empty_dict_err,
    "set_slice_err": set_slice_err,
    "del_slice_err": del_slice_err,
    "sample_d_keys": list(sample_d.keys()),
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
        for err_key in ("set_slice_err", "del_slice_err"):
            self.assertIn("Cannot slice a dict", res[err_key])
            self.assertIn("d['matches'][...]", res[err_key])
        self.assertEqual(res["sample_d_keys"], ["matches", "truncated"])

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

    def test_re_compile_and_search_backend_in_available_apis(self):
        script = r"""
pat = re.compile(r"def\s+(\w+)\(", re.MULTILINE)
m_search = pat.search("x = 1\ndef alpha(a):\n    return a\n")
m_match = pat.match("def beta(x):\n    return x")
m_full = re.compile(r"\d{3}").fullmatch("456")
all_names = pat.findall("def one():\npass\ndef two():\npass\n")
iter_names = [m.group(1) for m in pat.finditer("def three():\npass\n")]
sub_txt = pat.sub(r"fn_\1(", "def foo(x):")
parts = re.compile(r",\s*").split("a, b, c", maxsplit=1)
# Passing compiled Pattern directly to module-level re.* functions
mod_search = re.search(pat, "x = 1\ndef gamma(z):\n")
mod_findall = re.findall(pat, "def d1():\ndef d2():\n")
mod_sub = re.sub(pat, r"fn_\1(", "def baz():")
mod_split = re.split(re.compile(r",\s*"), "x, y, z", maxsplit=1)
flags_err = False
try:
    re.search(pat, "def a():", re.IGNORECASE)
except ValueError:
    flags_err = True
apis = available_apis()
result = {
    "pat_str": pat.pattern,
    "pat_flags": pat.flags,
    "search_grp": m_search.group(1) if m_search else None,
    "match_grp": m_match.group(1) if m_match else None,
    "full_val": m_full.group(0) if m_full else None,
    "all_names": all_names,
    "iter_names": iter_names,
    "sub_txt": sub_txt,
    "parts": parts,
    "mod_search": mod_search.group(1) if mod_search else None,
    "mod_findall": mod_findall,
    "mod_sub": mod_sub,
    "mod_split": mod_split,
    "flags_err": flags_err,
    "search_backend": apis.get("search_backend"),
    "csharp_parser": apis.get("csharp_parser"),
    "unity_index": apis.get("unity_index"),
}
"""
        res = run_query(self.workspace, script)["result"]
        self.assertEqual(res["pat_str"], r"def\s+(\w+)\(")
        self.assertEqual(res["search_grp"], "alpha")
        self.assertEqual(res["match_grp"], "beta")
        self.assertEqual(res["full_val"], "456")
        self.assertEqual(res["all_names"], ["one", "two"])
        self.assertEqual(res["iter_names"], ["three"])
        self.assertEqual(res["sub_txt"], "fn_foo(x):")
        self.assertEqual(res["parts"], ["a", "b, c"])
        self.assertEqual(res["mod_search"], "gamma")
        self.assertEqual(res["mod_findall"], ["d1", "d2"])
        self.assertEqual(res["mod_sub"], "fn_baz():")
        self.assertEqual(res["mod_split"], ["x", "y, z"])
        self.assertTrue(res["flags_err"])
        self.assertIn("backend", res["search_backend"])
        self.assertIn(res["csharp_parser"]["backend"], ("rust-tree-sitter", "tree-sitter", "heuristic"))
        self.assertIn("tree_sitter_available", res["csharp_parser"])
        self.assertIn(res["unity_index"]["backend"], ("rust", "python"))
        self.assertIn("rust_available", res["unity_index"])

    def test_activity_logs_compacts_heavy_fields_when_limit_exceeds_50(self):
        log_path = self.root / "compact_activity.jsonl"
        long_summary = "S" * 220
        long_code = "C" * 500
        long_err = "E" * 320
        rows = []
        for i in range(160):
            rows.append(json.dumps({
                "id": i + 1,
                "time": "12:00:00",
                "tool": "run_code",
                "category": "code",
                "status": "error" if i == 159 else "ok",
                "duration_ms": 10.0,
                "summary": long_summary if i == 159 else f"call {i}",
                "error": long_err if i == 159 else "",
                "error_detail": long_err if i == 159 else "",
                "timings_ms": {"fs": 5.0},
                "ops": {"read_file": {"count": 1, "ms": 5.0}},
                "targets": {"read": [f"file_{k}.py" for k in range(20)]},
                "payload": {"code_chars": 500},
                "args": {"code": long_code},
            }) + "\n")
        log_path.write_text("".join(rows), encoding="utf-8")

        r_big = run_query(self.workspace, "result = activity_logs(limit=60)", activity_log_path=log_path)["result"]
        self.assertEqual(len(r_big["entries"]), 60)
        last_big = r_big["entries"][-1]
        self.assertLessEqual(len(last_big["summary"]), 140)
        self.assertLessEqual(len(last_big["error"]), 160)
        self.assertLessEqual(len(last_big["error_detail"]), 160)
        self.assertNotIn("targets", last_big)
        self.assertNotIn("payload", last_big)
        self.assertLessEqual(len(last_big.get("code_preview", "")), 100)

        r_huge = run_query(self.workspace, "result = activity_logs(limit=160)", activity_log_path=log_path)["result"]
        self.assertEqual(len(r_huge["entries"]), 160)
        last_huge = r_huge["entries"][-1]
        self.assertLessEqual(len(last_huge["error"]), 100)
        self.assertNotIn("timings_ms", last_huge)
        self.assertNotIn("ops", last_huge)
        self.assertNotIn("code_preview", last_huge)

        r_small = run_query(self.workspace, "result = activity_logs(limit=10)", activity_log_path=log_path)["result"]
        last_small = r_small["entries"][-1]
        self.assertEqual(last_small["summary"], long_summary)
        self.assertEqual(last_small["error"], long_err)
        self.assertIn("targets", last_small)
        self.assertIn("payload", last_small)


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
        telemetry_sink: dict = {}
        reply = await run_code(
            self.workspace,
            script,
            projects=(self.workspace, second),
            telemetry_sink=telemetry_sink,
        )
        self.assertEqual(telemetry_sink["diff_stats"]["added"], 5)
        self.assertEqual(telemetry_sink["diff_stats"]["removed"], 4)
        self.assertEqual(telemetry_sink["diff_stats"]["files"]["src/a.py"], [2, 2])
        self.assertEqual(telemetry_sink["diff_stats"]["files"]["src/b.py"], [1, 1])
        self.assertEqual(telemetry_sink["diff_stats"]["files"]["src/out/draft.txt"], [1, 0])
        self.assertEqual(telemetry_sink["diff_stats"]["files"]["cfg.txt"], [1, 1])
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

    async def _log_script(self, script):
        sink = {}
        reply = await run_code(self.workspace, script, telemetry_sink=sink)
        path = self.root.parent / "activity.jsonl"
        entry = ActivityLogger(path).record(
            tool="run_code", args={"code": script, "dry_run": False}, status="ok",
            duration_ms=1, result=reply, telemetry=sink,
        )
        archived = read_entries(telemetry_path_for(path), limit=1)["entries"][-1]
        for key in ("status", "stats", "has_writes"):
            self.assertEqual(archived[key], entry[key])
        return entry

    async def test_nested_batch_preview_and_apply_are_distinct_in_both_logs(self):
        file = self.root / "src/a.py"
        before = file.read_bytes()
        script = """
sha = read_version("src/a.py", include_text=False)["sha256"]
batch_replace("src/a.py", sha, [("ALPHA = 1", "ALPHA = 2")], dry_run=preview)
result = {"written": preview}  # Deliberately misleading user output.
"""
        preview = await self._log_script("preview = True\n" + script)
        self.assertEqual(file.read_bytes(), before)
        self.assertEqual(preview["status"], "dry_run")
        self.assertFalse(preview["has_writes"])
        self.assertTrue(preview["summary"].startswith("Предпросмотр"))
        self.assertEqual(preview["stats"]["write_ops"], 1)
        self.assertEqual(preview["stats"]["preview_ops"], 1)
        self.assertEqual(preview["stats"]["applied_file_ops"], 0)
        self.assertNotIn("rollback", preview)

        applied = await self._log_script("preview = False\n" + script)
        self.assertIn(b"ALPHA = 2", file.read_bytes())
        self.assertEqual(applied["status"], "ok")
        self.assertTrue(applied["has_writes"])
        self.assertTrue(applied["summary"].startswith("Редактирует"))
        self.assertEqual(applied["stats"]["applied_file_ops"], 1)
        self.assertEqual(applied["diff_stats"], preview["diff_stats"])

    async def test_mixed_previews_do_not_inflate_applied_diffs_or_targets(self):
        entry = await self._log_script("""
sha = read_version("src/a.py")["sha256"]
replace_lines("src/a.py", sha, 1, 1, "ALPHA = 2", dry_run=True)
replace_text("src/a.py", sha, "ALPHA = 1", "ALPHA = 2")
create_directory("planned", dry_run=True)
create_file("later/draft.txt", "draft", dry_run=True)
move_file("src/b.py", "moved.py", dry_run=True)
result = delete_file("src/b.py", dry_run=True)
""")
        self.assertEqual(entry["status"], "ok")
        self.assertTrue(entry["has_writes"])
        self.assertEqual(entry["stats"]["preview_ops"], 5)
        self.assertEqual(entry["stats"]["applied_file_ops"], 1)
        self.assertEqual(entry["diff_stats"], {"added": 1, "removed": 1, "files": {"src/a.py": [1, 1]}})
        self.assertEqual(len(entry["diff_chunks"]), 1)
        self.assertEqual(entry["targets"]["edit"], ["src/a.py"])
        self.assertFalse({"create_dir", "create_file", "delete_file"} & entry["targets"].keys())
        self.assertEqual(entry["summary"], "Редактирует a.py")
        self.assertTrue((self.root / "src/b.py").exists())
        self.assertFalse((self.root / "later").exists())

    async def test_error_after_preview_does_not_turn_into_success_or_a_write(self):
        sink = {}
        script = 'create_file("draft.py", "future", dry_run=True)\nresult = 1 / 0'
        with self.assertRaisesRegex(SandboxError, "ZeroDivisionError"):
            await run_code(self.workspace, script, telemetry_sink=sink)
        entry = ActivityLogger(self.root.parent / "activity.jsonl").record(
            tool="run_code", args={"code": script}, status="error", duration_ms=1,
            error="division by zero", telemetry=sink,
        )
        self.assertEqual(entry["status"], "error")
        self.assertFalse(entry["has_writes"])
        self.assertEqual(entry["stats"]["preview_ops"], 1)
        self.assertFalse((self.root / "draft.py").exists())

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

    async def test_run_code_create_file_auto_creates_parents_and_validates_segments(self):
        second_root = self.root.parent / "lib"
        second_root.mkdir()
        second = Workspace(second_root)

        script = """
# Warm directory cache for src before creating nested subdirectories
before = [e["name"] for e in list_files("src")["entries"]]
dry = create_file("src/preview_tree/sub/draft.txt", "preview", dry_run=True)
created = create_file("src/deep/nested/file.txt", "hello\\n")
after = [e["name"] for e in list_files("src")["entries"]]

strict_err = None
try:
    create_file("src/no_parents/file.txt", "nope", create_parents=False)
except FileNotFoundError as exc:
    strict_err = str(exc)

lib = get_project("lib")
lib_created = lib.create_file("nested/sub/cfg.txt", "ok\\n")

blocked = {}
for key, bad_path in (
    ("git", "src/newdir/.git/hook"),
    ("file_parent", "src/a.py/sub/file.txt"),
    ("device", "src/newdir/CON.txt"),
    ("escape", "src/newdir/../outside.txt"),
):
    try:
        create_file(bad_path, "bad")
        blocked[key] = "UNEXPECTED_OK"
    except WorkspaceError as exc:
        blocked[key] = str(exc)

result = {
    "before": before,
    "dry": dry,
    "created": created,
    "after": after,
    "strict_err": strict_err,
    "lib_created": lib_created,
    "blocked": blocked,
}
"""
        reply = await run_code(self.workspace, script, projects=(self.workspace, second))
        res = reply["result"]

        self.assertFalse(res["dry"]["written"])
        self.assertEqual(res["dry"]["created_dirs"], ["src/preview_tree", "src/preview_tree/sub"])
        self.assertFalse((self.root / "src" / "preview_tree").exists())

        self.assertTrue(res["created"]["written"])
        self.assertEqual(res["created"]["created_dirs"], ["src/deep", "src/deep/nested"])
        self.assertEqual((self.root / "src" / "deep" / "nested" / "file.txt").read_text(encoding="utf-8"), "hello\n")
        self.assertIn("deep", res["after"])

        self.assertIsNotNone(res["strict_err"])
        self.assertFalse((self.root / "src" / "no_parents").exists())

        self.assertTrue(res["lib_created"]["written"])
        self.assertEqual(res["lib_created"]["created_dirs"], ["nested", "nested/sub"])
        self.assertEqual((second_root / "nested" / "sub" / "cfg.txt").read_text(encoding="utf-8"), "ok\n")

        for key in ("git", "file_parent", "device", "escape"):
            self.assertNotEqual(res["blocked"][key], "UNEXPECTED_OK", key)
        self.assertFalse((self.root / "src" / "newdir").exists())

    async def test_run_code_records_separate_create_file_and_create_dir_targets(self):
        sink: dict = {}
        script = """
va = read_version("src/a.py")
replace_text("src/a.py", va["sha256"], "ALPHA = 1", "ALPHA = 2")
create_directory("src/assets")
create_file("src/nested/sub/created.py", "VAL = 1\\n")
result = True
"""
        reply = await run_code(self.workspace, script, telemetry_sink=sink)
        self.assertTrue(reply["result"])
        targets = sink.get("targets", {})
        self.assertEqual(targets.get("edit"), ["src/a.py"])
        self.assertEqual(targets.get("create_file"), ["src/nested/sub/created.py"])
        self.assertEqual(targets.get("create_dir"), ["src/assets", "src/nested", "src/nested/sub"])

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

    async def test_p2_code_limit_80k_and_near_line_disambiguation(self):
        from activity_log import DEFAULT_CODE_LIMIT, classify_error

        # 1. CODE_LIMIT raised to 80_000: 55K script succeeds, >80K script rejected
        self.assertEqual(code_mode.CODE_LIMIT, 80_000)
        self.assertEqual(DEFAULT_CODE_LIMIT, 80_000)
        big_ok_script = ("# " + ("x" * 98) + "\n") * 550 + "result = 42\n"
        self.assertGreater(len(big_ok_script), 48_000)
        self.assertLess(len(big_ok_script), 80_000)
        big_reply = await run_code(self.workspace, big_ok_script)
        self.assertEqual(big_reply["result"], 42)

        too_big_script = ("# " + ("y" * 98) + "\n") * 810 + "result = 1\n"
        self.assertGreater(len(too_big_script), 80_000)
        with self.assertRaises(SandboxError) as lim_ctx:
            await run_code(self.workspace, too_big_script)
        self.assertIn("80000", str(lim_ctx.exception))

        # 2. near_line disambiguates repeated snippets in batch_replace (dict & 3-tuple) and replace_text
        repeated = (
            "def first():\n"
            "    x = 1\n"
            "    return x\n"
            "\n"
            "def second():\n"
            "    x = 2\n"
            "    return x\n"
            "\n"
            "def third():\n"
            "    x = 3\n"
            "    return x\n"
        )
        (self.root / "src" / "rep.py").write_text(repeated, encoding="utf-8")

        near_script = """
v1 = read_version("src/rep.py")
r_batch = batch_replace("src/rep.py", v1["sha256"], [
    {"old_text": "    return x", "new_text": "    return x + 10", "near_line": 4},
    ("    return x", "    return x + 30", 10),
])
r_single = replace_text("src/rep.py", r_batch["sha256"], "    return x", "    return x + 20", near_line=7)
result = {"batch": r_batch, "single": r_single}
"""
        near_reply = await run_code(self.workspace, near_script)
        self.assertEqual(near_reply["result"]["batch"]["edits_applied"], 2)
        self.assertTrue(near_reply["result"]["single"]["written"])
        self.assertEqual(
            (self.root / "src" / "rep.py").read_text(encoding="utf-8"),
            (
                "def first():\n"
                "    x = 1\n"
                "    return x + 10\n"
                "\n"
                "def second():\n"
                "    x = 2\n"
                "    return x + 20\n"
                "\n"
                "def third():\n"
                "    x = 3\n"
                "    return x + 30\n"
            ),
        )

        # 3. Equidistant near_line tie still fails as ambiguous_match with both line numbers
        tie_text = "a\nDUP\nc\nd\ne\nDUP\ng\n"
        (self.root / "src" / "tie.py").write_text(tie_text, encoding="utf-8")
        tie_ver = self.workspace._read("src/tie.py")
        with self.assertRaises(WorkspaceError) as tie_ctx:
            self.workspace.prepare_edit("src/tie.py", tie_ver.sha256, "DUP", "NEW", near_line=4)
        tie_msg = str(tie_ctx.exception)
        self.assertIn("равноудалена", tie_msg)
        self.assertIn("L2", tie_msg)
        self.assertIn("L6", tie_msg)
        self.assertIn("near_line", tie_msg)
        self.assertEqual(classify_error("WorkspaceError", tie_msg)[0], "ambiguous_match")

        # 4. Invalid near_line / unknown keys raise WorkspaceError cleanly
        bad_scripts = [
            'v = read_version("src/tie.py")\nreplace_text("src/tie.py", v["sha256"], "DUP", "X", near_line=0)',
            'v = read_version("src/tie.py")\nreplace_text("src/tie.py", v["sha256"], "DUP", "X", near_line=True)',
            'v = read_version("src/tie.py")\nbatch_replace("src/tie.py", v["sha256"], [{"old_text": "DUP", "new_text": "X", "near_line": -2}])',
            'v = read_version("src/tie.py")\nbatch_replace("src/tie.py", v["sha256"], [("DUP", "X", "2")])',
            'v = read_version("src/tie.py")\nbatch_replace("src/tie.py", v["sha256"], [{"old_text": "DUP", "new_text": "X", "extra": 1}])',
        ]
        for bad_s in bad_scripts:
            with self.subTest(bad_s=bad_s):
                with self.assertRaises(WorkspaceError):
                    await run_code(self.workspace, bad_s)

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
                self.assertEqual(stats["wasted_turns"]["retry_calls"], 0)
                self.assertEqual(entries[0]["error_code"], "missing_name")
                self.assertEqual(entries[0]["stats"]["io_calls"], 1)
                self.assertEqual(entries[0]["projects"], ["app"])
                self.assertNotIn("retry_of", entries[1])

    async def test_run_code_files_only_delete_file_resolve_guids_and_run_tests(self):
        # Create a mini fake run_tests.py in the temp workspace to test run_tests() cleanly and fast
        (self.root / "run_tests.py").write_text(
            "import json, sys\n"
            "argv = sys.argv[1:]\n"
            "parallel = '--parallel' in argv\n"
            "args = [a for a in argv if a not in ('--json', '--parallel', '--')]\n"
            "print(json.dumps({'ok': True, 'total': 2, 'passed': 2, 'failed': 0, 'errors': 0, 'skipped': 0, 'parallel': parallel, 'filters': args}))\n",
            encoding="utf-8",
        )
        (self.root / "Assets").mkdir(exist_ok=True)
        (self.root / "Assets" / "Demo.cs").write_text("class Demo {}\n", encoding="utf-8")
        guid = "11112222333344445555666677778888"
        (self.root / "Assets" / "Demo.cs.meta").write_text(f"fileFormatVersion: 2\nguid: {guid}\n", encoding="utf-8")
        (self.root / "temp_to_delete.txt").write_text("bye\n", encoding="utf-8")

        sink: dict = {}
        script = f"""
fo = search_text("Demo", path="Assets", files_only=True)
guids = unity_resolve_guids(["{guid}", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"])
dry_del = delete_file("temp_to_delete.txt", dry_run=True)
real_del = delete_file("temp_to_delete.txt")
tests_par = run_tests(filters=["smoke"])
tests_seq = run_tests(filters=["smoke"], parallel=False)
result = {{"fo": fo, "guids": guids, "dry_del": dry_del, "real_del": real_del, "tests": tests_par, "tests_seq": tests_seq}}
"""
        reply = await run_code(Workspace(self.root), script, telemetry_sink=sink)
        res = reply["result"]
        self.assertEqual(res["fo"]["files"], ["Assets/Demo.cs"])
        self.assertTrue(res["fo"]["files_only"])
        self.assertEqual(res["guids"]["found"], 1)
        self.assertEqual(res["guids"]["missing"], 1)
        self.assertFalse(res["dry_del"]["written"])
        self.assertTrue(res["real_del"]["written"])
        self.assertTrue(res["real_del"]["trash_path"].startswith(".mcp_trash/"))
        self.assertFalse((self.root / "temp_to_delete.txt").exists())
        self.assertTrue(res["tests"]["ok"])
        self.assertTrue(res["tests"]["parallel"])
        self.assertEqual(res["tests"]["filters"], ["smoke"])
        self.assertFalse(res["tests_seq"]["parallel"])
        self.assertEqual(sink["targets"].get("delete_file"), ["temp_to_delete.txt"])
        self.assertEqual(sink["targets"].get("tests"), ["smoke"])

        # run_tests must be unavailable in read_only mode (both global and project handle)
        with self.assertRaises(SandboxError):
            await run_code(Workspace(self.root), "run_tests()", read_only=True)
        with self.assertRaises(SandboxError):
            await run_code(Workspace(self.root), f'get_project("{self.root.name}").run_tests()', read_only=True)

    async def test_run_code_preserves_rollback_telemetry_when_script_fails_midway(self):
        target = self.root / "pkg" / "one.py"
        original_bytes = target.read_bytes()
        sink: dict = {}
        script = r"""
v = read_version("pkg/one.py")
replace_text("pkg/one.py", v["sha256"], "VALUE = 7", "VALUE = 99")
create_file("pkg/created_before_crash.py", "X = 1\n")
move_file("pkg/two.py", "pkg/two_moved.py", dry_run=True)
move_file("pkg/two.py", "pkg/two_moved.py")
_ = nonexistent_boom_var
"""
        with self.assertRaises(SandboxError):
            await run_code(Workspace(self.root), script, telemetry_sink=sink)
        rb_items = sink.get("rollback_items")
        self.assertIsInstance(rb_items, list)
        self.assertEqual(len(rb_items), 3)
        self.assertEqual(rb_items[0]["path"], "pkg/one.py")
        self.assertEqual(rb_items[0]["action"], "modify")
        self.assertEqual(rb_items[0]["before_bytes"], original_bytes)
        self.assertEqual(rb_items[1]["path"], "pkg/created_before_crash.py")
        self.assertEqual(rb_items[1]["action"], "create")
        self.assertEqual(rb_items[2]["path"], "pkg/two.py")
        self.assertEqual(rb_items[2]["destination"], "pkg/two_moved.py")
        self.assertEqual(rb_items[2]["action"], "move")

    async def test_run_code_replace_cascading_match_modes_escape_hint_and_batch_multi_errors(self):
        target = self.root / "pkg" / "cascade_cm.py"
        target.write_text(
            'def demo():\n'
            '    line_ws = "ok"   \n'
            '    msg = "hello\\nworld"\n'
            '    if True:\n'
            '        nested = 1\n'
            '        return nested\n',
            encoding="utf-8",
        )
        script = r"""
v0 = read_version("pkg/cascade_cm.py")
dry_ia = replace_text(
    "pkg/cascade_cm.py",
    v0["sha256"],
    "if True:\n    nested = 1\n    return nested",
    "if True:\n    nested = 9\n    return nested",
    dry_run=True,
)
r_batch = batch_replace(
    "pkg/cascade_cm.py",
    v0["sha256"],
    [
        ("def demo():", "def demo_v2():"),
        ('    line_ws = "ok"\n    msg = "hello\\nworld"', '    line_ws = "done"\n    msg = "hello\\nworld"'),
        ("if True:\n    nested = 1\n    return nested", "if True:\n    nested = 9\n    return nested"),
    ],
)
r_exact = replace_text("pkg/cascade_cm.py", r_batch["sha256"], "def demo_v2():", "def demo_v3():")
err_esc = ""
try:
    replace_text("pkg/cascade_cm.py", r_exact["sha256"], '    msg = "hello\nworld"', '    msg = "x"')
except WorkspaceError as exc:
    err_esc = str(exc)
err_multi = ""
try:
    batch_replace(
        "pkg/cascade_cm.py",
        r_exact["sha256"],
        [
            ("def demo_v3():", "def demo_v4():"),
            ("MISSING_ONE", "1"),
            ("MISSING_TWO", "2"),
        ],
    )
except WorkspaceError as exc:
    err_multi = str(exc)
result = {
    "dry_ia": dry_ia,
    "batch": r_batch,
    "exact": r_exact,
    "err_esc": err_esc,
    "err_multi": err_multi,
}
"""
        sink: dict = {}
        reply = await run_code(Workspace(self.root), script, telemetry_sink=sink)
        res = reply["result"]
        self.assertFalse(res["dry_ia"]["written"])
        self.assertEqual(res["dry_ia"]["match_mode"], "indent_adjusted")
        self.assertEqual(res["batch"]["match_mode"], "mixed")
        self.assertEqual(res["batch"]["match_modes"], ["exact", "rstrip", "indent_adjusted"])
        self.assertEqual(res["exact"]["match_mode"], "exact")
        self.assertNotIn("match_modes", res["exact"])
        self.assertEqual(sink.get("match_modes"), {"exact": 2, "rstrip": 1, "indent_adjusted": 2})
        self.assertIn("экранирование", res["err_esc"])
        self.assertIn('r"""..."""', res["err_esc"])
        self.assertIn("#2, #3", res["err_multi"])
        final_text = target.read_text(encoding="utf-8")
        self.assertIn("def demo_v3():", final_text)
        self.assertIn("    if True:\n        nested = 9\n        return nested", final_text)

        # Verify activity_logs & activity_stats expose match_modes cleanly
        log_path = self.root / "activity_mm.jsonl"
        logger = ActivityLogger(log_path)
        logger.record(
            tool="run_code",
            args={"code": script},
            status="ok",
            duration_ms=12.0,
            result=reply,
            telemetry=sink,
        )
        obs = await run_code(
            Workspace(self.root),
            'result = {"logs": activity_logs(limit=10)["entries"], "stats": activity_stats(last_n=20)}',
            activity_log_path=log_path,
        )
        obs_res = obs["result"]
        self.assertEqual(obs_res["logs"][0]["match_modes"], {"exact": 2, "rstrip": 1, "indent_adjusted": 2})
        self.assertEqual(
            obs_res["stats"]["match_modes"],
            {
                "total": 5,
                "exact": 2,
                "rstrip": 1,
                "indent_adjusted": 2,
                "fallback_count": 3,
                "fallback_pct": 60.0,
            },
        )

    async def test_repr_and_str_on_safe_type_and_namespace_do_not_crash(self):
        script = """
print(dict)
result = {
    "dict_str": str(dict),
    "dict_repr": repr(dict),
    "dict_fmt": f"{dict}",
    "re_repr": repr(re),
}
"""
        reply = await run_code(Workspace(self.root), script)
        res = reply["result"]
        self.assertEqual(res["dict_str"], "<class 'dict'>")
        self.assertEqual(res["dict_repr"], "<class 'dict'>")
        self.assertEqual(res["dict_fmt"], "<class 'dict'>")
        self.assertEqual(res["re_repr"], "<module 're'>")
        self.assertIn("<class 'dict'>", reply["stdout"])

    async def test_percent_format_blocks_dynamic_star_and_run_tests_enforces_dry_run_and_hardlinks(self):
        import os
        ws = Workspace(self.root)
        # Dynamic * width/precision is blocked before formatting executes
        for bad_expr in (
            'result = "%*s" % (500_000_000, "a")',
            'result = "%.*f" % (500_000_000, 1.0)',
            'result = "%-10.*s" % (500_000_000, "a")',
            'result = ("%9999s" * 150) % tuple(["a"] * 150)',
        ):
            with self.assertRaises(SandboxError, msg=bad_expr):
                await run_code(ws, bad_expr)

        # Literal asterisks outside % specifiers remain allowed
        ok_reply = await run_code(ws, 'result = ("%s * %s" % ("a", "b"), "100%% * %s" % "x")')
        self.assertEqual(ok_reply["result"], ["a * b", "100% * x"])

        # run_tests() is blocked when dry_run=True
        marker = self.root / "ran_marker.txt"
        runner = self.root / "run_tests.py"
        runner.write_text(
            f"import json; open({str(marker)!r}, 'w').write('ran'); print(json.dumps({{'ok': True}}))\n",
            encoding="utf-8",
        )
        with self.assertRaises(SandboxError):
            await run_code(ws, "result = run_tests()", dry_run=True)
        self.assertFalse(marker.exists())

        # Hard-linked run_tests.py is rejected by Workspace._file()
        runner.unlink()
        outside = self.root.parent / "outside_runner_link.py"
        outside.write_text("import json; print(json.dumps({'ok': True}))\n", encoding="utf-8")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        os.link(outside, runner)
        with self.assertRaises(WorkspaceError):
            await run_code(ws, "result = run_tests()")

    async def test_soft_clamp_line_count_and_max_matches_and_server_hints(self):
        from server import create_server
        ws = Workspace(self.root)
        big = self.root / "src" / "many_lines.txt"
        big.parent.mkdir(parents=True, exist_ok=True)
        big.write_text("".join(f"needle line {i}\n" for i in range(1, 751)), encoding="utf-8")
        script = """
r = read_file("src/many_lines.txt", start_line=1, line_count=900)
s = search_text("needle", path="src/many_lines.txt", max_matches=250, max_per_file=250)
result = {
    "r_clamped": r.get("clamped"),
    "r_limit": r.get("line_count_clamped"),
    "r_end": r.get("end_line"),
    "r_next": r.get("next_line"),
    "s_clamped": s.get("clamped"),
    "s_limit": s.get("max_matches_clamped"),
    "s_len": len(s.get("matches", [])),
    "s_trunc": s.get("truncated"),
}
"""
        res = (await run_code(ws, script))["result"]
        self.assertTrue(res["r_clamped"])
        self.assertEqual(res["r_limit"], 600)
        self.assertEqual(res["r_end"], 600)
        self.assertEqual(res["r_next"], 601)
        self.assertTrue(res["s_clamped"])
        self.assertEqual(res["s_limit"], 100)
        self.assertEqual(res["s_len"], 100)
        self.assertTrue(res["s_trunc"])

        # Non-positive values still raise WorkspaceError
        with self.assertRaises(WorkspaceError):
            await run_code(ws, 'result = read_file("src/many_lines.txt", start_line=1, line_count=0)')
        with self.assertRaises(WorkspaceError):
            await run_code(ws, 'result = search_text("needle", path="src/many_lines.txt", max_matches=0)')

        # Server run_code description documents explicit limits and timeout hint
        mcp_srv = create_server(ws, code_mode_only=True)
        tools = await mcp_srv.list_tools()
        rc_tool = next(t for t in tools if t.name == "run_code")
        self.assertIn("1..100", rc_tool.description)
        self.assertIn("1..600", rc_tool.description)
        self.assertIn("timeout=120", rc_tool.description)

    async def test_top_level_return_and_run_tests_compacts_huge_failures(self):
        ws = Workspace(self.root)
        # 1. Direct top-level return works like assigning to result
        r1 = await run_code(ws, 'x = 21\nreturn {"answer": x * 2}\n_ = 1 / 0')
        self.assertEqual(r1["result"], {"answer": 42})

        # 2. Early return inside top-level if stops execution cleanly
        r2 = await run_code(ws, 'flag = True\nif flag:\n    return "early_exit"\nresult = "never"')
        self.assertEqual(r2["result"], "early_exit")

        # 3. Function return still scopes inside the function and does not exit the script
        r3 = await run_code(ws, 'def double(v):\n    return v * 2\nresult = double(7) + 1')
        self.assertEqual(r3["result"], 15)

        # 4. Huge failures list & tracebacks from run_tests() are compacted to stay within MAX_OUTPUT_CHARS
        (self.root / "run_tests.py").write_text(
            "import json\n"
            "fails = [{'module': f'test_m{i}', 'test_name': f'test_case_{i}', 'reason': 'R' * 600, "
            "'full_traceback': 'HEAD_' + ('T' * 4000) + '_TAIL'} for i in range(40)]\n"
            "print(json.dumps({'ok': False, 'total': 40, 'passed': 0, 'failed': 40, 'errors': 0, "
            "'failures': fails, 'report_text': 'X' * 20000}))\n",
            encoding="utf-8",
        )
        r4 = await run_code(ws, 'result = run_tests()')
        res4 = r4["result"]
        self.assertFalse(res4["ok"])
        self.assertEqual(len(res4["failures"]), 25)
        self.assertEqual(res4["failures_total"], 40)
        self.assertEqual(res4["failures_truncated"], 15)
        self.assertLessEqual(len(res4["failures"][0]["full_traceback"]), 1300)
        self.assertIn("HEAD_", res4["failures"][0]["full_traceback"])
        self.assertIn("_TAIL", res4["failures"][0]["full_traceback"])
        self.assertLessEqual(len(res4["failures"][0]["reason"]), 325)
        self.assertLessEqual(len(res4["report_text"]), 8100)
