"""C01: inspect only local bindings and explicit facts, never call editors."""

import ast
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from api_discovery import addressed_help, effective_apis


def unused(path, /, count=12, *, option: "NeverEvaluate()" = None):
    raise AssertionError("help executed a binding")


class AddressedHelpTests(unittest.TestCase):
    def test_sorted_bounded_matches_and_plain_query(self):
        members = {f"read_{i:02}": unused for i in reversed(range(26))}
        page = addressed_help("files", members, query="FILES.ReAd_")
        self.assertEqual(page["matched"], 26)
        self.assertTrue(page["truncated"])
        self.assertEqual([item["name"] for item in page["items"]], sorted(members)[:8])
        self.assertEqual(len(addressed_help("files", members, limit=20)["items"]), 20)
        self.assertEqual(addressed_help("files", members, query=".*")["matched"], 0)
        self.assertEqual(addressed_help("files", members, name="read_")["matched"], 0)

    def test_exact_qualified_name_and_alias_require_same_visible_callable(self):
        members = {"search": unused, "url": "hidden-endpoint"}
        aliases = {"unity_search": unused, "wrong": lambda: None}
        for name in ("search", "unity.search", "unity_search"):
            page = addressed_help("unity", members, name=name, aliases=aliases, detail="contract")
            self.assertEqual(page["items"], [{
                "name": "unity.search", "signature": "unity.search(path, /, count=12, *, option=None)",
            }])
            self.assertNotIn("hidden-endpoint", json.dumps(page))
        for name in ("wrong", "blender.search", "url"):
            self.assertFalse(addressed_help("unity", members, name=name, aliases=aliases)["items"])
        self.assertEqual(addressed_help("unity", members, name="unity_search")["matched"], 0)

    def test_disabled_and_hidden_bindings_never_appear_even_as_suggestions(self):
        denied = Mock(side_effect=AssertionError("unexpected dispatch"))
        members = {"_read_secret": denied, "read_hidden": denied, "origin": "private",
                   **{f"read_file{i}": unused for i in range(7)}}
        options = dict(availability={"read_hidden": "disabled"}, aliases={"read_alias": denied})
        for name in ("_read_secret", "read_hidden", "read_alias", "origin"):
            miss = addressed_help("files", members, name=name, **options)
            self.assertEqual(miss["items"], [])
            self.assertTrue(all(key.startswith("read_file") for key in miss["suggestions"]))
        page = addressed_help("files", members, query="read", **options)
        self.assertEqual(page["matched"], 7)
        miss = addressed_help("files", members, name="read_file", **options)
        self.assertEqual(len(miss["suggestions"]), 3)
        self.assertEqual(addressed_help("files", {}, name="missing")["suggestions"], [])
        denied.assert_not_called()

    def test_invalid_selectors(self):
        for options in (
            {"name": "abc", "query": "a"}, {"query": None}, {"name": 1}, {"detail": "source"},
            {"limit": 0}, {"limit": 21}, {"limit": True}, {"limit": 1.5}, {"limit": "3"},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                addressed_help("files", {}, **options)

    def test_actual_signatures_and_examples_without_dispatch(self):
        # Use real sandbox function objects with forbidden callbacks and no real project.
        from code_mode import BlenderCodeBindings, UnityCodeBindings, _Sandbox
        deny = Mock(side_effect=AssertionError("unexpected editor or filesystem operation"))
        ws = SimpleNamespace(root=Path("synthetic"), read=deny)
        unity = UnityCodeBindings("unused", False, deny, deny, deny, call_tool=deny)
        blender = BlenderCodeBindings("unused", False, deny)
        sandbox = _Sandbox(ws, timeout=4, allow_writes=True, unity=unity, blender=blender)
        exposed = sandbox.global_frame.variables
        for topic, key in (
            ("files", "read_file"), ("files", "read_text"), ("files", "create_file"),
            ("files", "run_tests"), ("unity", "batch"), ("blender", "to_unity"),
        ):
            with self.subTest(topic=topic, key=key):
                fn = exposed[key] if topic == "files" else sandbox.namespaces[topic]._members[key]
                options = {"aliases": {"unity_batch": exposed["unity_batch"]}} if topic == "unity" else {}
                name = "unity_batch" if topic == "unity" else key
                page = addressed_help(topic, {key: fn}, name=name, detail="contract", **options)
                item, = page["items"]
                self.assertEqual(set(item), {"name", "signature", "summary", "effect", "example",
                                             "errors", "availability", "parameters", "returns"})
                self.assertEqual(item["availability"], "unverified")
                signature = inspect.signature(fn)
                self.assertEqual([p["name"] for p in item["parameters"]], list(signature.parameters))
                self.assertTrue(item["returns"]["type"])
                call = ast.parse(item["example"], mode="eval").body
                self.assertEqual(ast.unparse(call.func), item["name"])
                signature.bind(*call.args, **{k.arg: k.value for k in call.keywords})
                if key == "read_file":
                    self.assertIn("*, max_output_chars=None, if_match=None", item["signature"])
                    self.assertEqual(item["parameters"][-1]["kind"], "keyword_only")
                if key == "batch":
                    self.assertEqual(item["effect"], "depends_on_calls")
                    self.assertIn("ok", item["returns"]["shape"])
                    self.assertNotIn("depends_on_calls", item["signature"])
                json.dumps(page, allow_nan=False)
        deny.assert_not_called()
        self.assertEqual((sandbox.io_calls, sandbox.unity_calls, sandbox.blender_calls), (0, 0, 0))

    def test_handle_does_not_inherit_global_members_or_project_argument(self):
        from code_mode import _Sandbox
        ws = SimpleNamespace(root=Path("synthetic"))
        sandbox = _Sandbox(ws, timeout=4, allow_writes=False)
        members = sandbox._build_project_handle(ws)._members
        item, = addressed_help("files", members, name="read_file", detail="contract",
                               availability={"read_file": "read"})["items"]
        self.assertEqual(item["availability"], "read")
        self.assertNotIn("project", item["signature"])
        for name in ("activity_logs", "run_tests", "create_file", "name", "root"):
            self.assertEqual(addressed_help("files", members, name=name)["matched"], 0)


class EffectiveApiTests(unittest.TestCase):
    def setUp(self):
        self.configured = dict(
            writes=True, dry_run=False, unity=True, unity_read_only=False, blender=True,
            blender_read_only=False, blender_to_unity=True, limits={"max_output_chars": 64000},
        )
        self.facts = dict(
            writes_bound=True, tests_bound=True, transfer_bound=True, project_writable=True,
            extra_limits={"max_write_ops": 7, "max_diag_calls": 3}, outcome_versions=(1,),
        )

    def report(self, **changes):
        result = effective_apis(self.configured, **{**self.facts, **changes})
        self.assertEqual(json.loads(json.dumps(result, allow_nan=False)), result)
        return result

    def test_legacy_configuration_and_explicit_limits_are_separate(self):
        before = json.loads(json.dumps(self.configured))
        report = self.report()
        self.assertEqual(report["configured"], before)
        self.assertEqual(self.configured, before)
        self.assertEqual(report["limits"], {"max_output_chars": 64000, "max_write_ops": 7, "max_diag_calls": 3})
        self.assertEqual(report["outcome_versions"], [1])
        self.assertEqual(set(report["effective"].values()), {"write"})
        self.assertEqual(report["connectivity"], {"unity": "unverified", "blender": "unverified"})

    def test_dry_run_previews_files_not_tests_or_transfer(self):
        self.configured.update(dry_run=True, blender_to_unity=False)
        report = self.report()
        self.assertTrue(report["configured"]["writes"])
        self.assertEqual(report["effective"], {"writes": "preview", "run_tests": "disabled",
                                               "blender_to_unity": "disabled"})
        self.assertEqual(report["reasons"]["run_tests"], "dry_run")
        self.assertEqual(self.report(project_writable=False)["effective"]["writes"], "disabled")
        self.assertEqual(self.report(project_writable=None)["effective"]["writes"], "unverified")

    def test_unknown_project_and_read_only_are_not_permissions(self):
        self.assertEqual(set(self.report(project_writable=None)["effective"].values()), {"unverified"})
        self.assertEqual(set(self.report(project_writable=False)["effective"].values()), {"disabled"})
        self.configured.update(writes=False)
        self.assertEqual(set(self.report()["effective"].values()), {"disabled"})

    def test_binding_missing_or_editor_not_configured(self):
        report = self.report(writes_bound=False, tests_bound=False, transfer_bound=False, outcome_versions=())
        self.assertEqual(set(report["effective"].values()), {"disabled"})
        self.assertEqual(report["outcome_versions"], [])
        self.configured.update(unity_read_only=True)
        self.assertEqual(self.report()["effective"]["blender_to_unity"], "disabled")
        self.configured.update(unity_read_only=False, blender=False, blender_read_only=None)
        report = self.report()
        self.assertEqual(report["effective"]["blender_to_unity"], "disabled")
        self.assertEqual(report["connectivity"]["blender"], "disabled")
        self.assertEqual(report["connectivity"]["unity"], "unverified")
