"""Offline regression tests for addressed contract cards and their legacy neighbors."""
from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
import unittest
from unittest.mock import Mock, patch

import code_mode as cm
from api_discovery import MAX_HELP_BYTES, addressed_help, call_hint


if TYPE_CHECKING:
    class LatePath: ...
    class LateResult: ...
    class AnyLater: ...


def _generic(path: LatePath, /, count: int = 7, *extras: str,
             label: str | None = None, **options: AnyLater) -> LateResult:
    raise AssertionError("contract introspection must not call a binding")


class _Opaque:
    __signature__ = object()

    def __call__(self):
        raise AssertionError("uninspectable bindings must not be called")


class DiscoveryCatalogTests(unittest.TestCase):
    def setUp(self):
        deny = Mock(side_effect=AssertionError("unexpected editor or filesystem operation"))
        self.deny = deny
        self.addCleanup(deny.assert_not_called)
        self.enterContext(patch.multiple(
            cm, search_backend_info=dict, csharp_parser_info=dict, unity_index_backend_info=dict,
        ))
        ws = SimpleNamespace(root=Path("synthetic"), read=deny, exists=deny)
        unity = cm.UnityCodeBindings("unused", False, deny, deny, deny, call_tool=deny)
        blender = cm.BlenderCodeBindings(
            "unused", False, deny, supports_receipts=True,
            supports_read_veto=True, supports_snapshot_audit=True,
        )
        self.sandbox = cm._Sandbox(ws, timeout=8, allow_writes=True, unity=unity, blender=blender,
                                   activity_log_path=Path("synthetic-activity-not-read.jsonl"))
        self.members = self.sandbox.global_frame.variables
        self.help = self.members["api_help"]

    def test_checked_contracts_use_live_parameters_and_bound_examples(self):
        keys = {
            "files": (
                "api_help", "available_apis", "list_projects", "get_project", "exists", "walk_files",
                "read_file", "read_windows", "read_text", "read_version", "file_info", "file_outline",
                "read_symbol", "code_context", "check_syntax", "project_map", "unity_asset_report",
                "unity_resolve_guid", "unity_resolve_guids", "unity_find_refs", "unity_missing_refs",
                "replace_text", "batch_replace", "replace_lines", "create_file",
                "create_directory", "move_file", "delete_file",
            ),
            "unity": (
                "resolve_guid", "resolve_guids", "find_refs", "missing_refs", "hierarchy",
                "search_objects", "object_detail", "scene_diagnostics", "batch", "intersections",
                "plan_scene_edits", "apply_scene_edits", "playtest", "asset_inventory",
                "prefab_plan", "prefab_create", "review_ui", "review_visual",
            ),
            "blender": ("inspect_mesh", "to_unity", "prepare_asset", "clear_collection", "review_model"),
        }
        for topic, names in keys.items():
            for key in names:
                with self.subTest(topic=topic, key=key):
                    table = self.members if topic == "files" else self.sandbox.namespaces[topic]._members
                    signature = inspect.signature(table[key], eval_str=False)
                    card, = self.help(topic, name=key, detail="contract")["items"]
                    self.assertEqual(
                        set(card),
                        {"name", "signature", "parameters", "returns", "availability",
                         "summary", "effect", "example", "errors"},
                    )
                    self.assertEqual(card["returns"]["source"], "documented")
                    self.assertTrue(card["returns"]["shape"])
                    self.assertEqual([p["name"] for p in card["parameters"]], list(signature.parameters))
                    call = ast.parse(card["example"], mode="eval").body
                    self.assertIsInstance(call, ast.Call)
                    self.assertEqual(ast.unparse(call.func), card["name"])
                    signature.bind(*call.args, **{kw.arg: kw.value for kw in call.keywords})
                    json.dumps(card, allow_nan=False)
        self.assertEqual((self.sandbox.io_calls, self.sandbox.unity_calls, self.sandbox.blender_calls), (0, 0, 0))

    def test_explicit_ranges_and_alias_limits_are_not_inferred_defaults(self):
        card, = self.help("files", name="read_windows", detail="contract")["items"]
        fields = {p["name"]: p for p in card["parameters"]}
        self.assertTrue(fields["ranges"]["required"])
        self.assertNotIn("default", fields["ranges"])
        self.assertIn("1..16", fields["ranges"]["limits"])
        self.assertEqual(fields["max_output_chars"]["default"], 48000)
        self.assertIn("whole batch", card["summary"])
        self.assertIsNone(fields["if_match"]["default"])
        self.assertIn("input_bytes", card["returns"]["shape"])
        a, = self.help("files", name="unity_find_refs", detail="contract")["items"]
        b, = self.help("unity", name="find_refs", detail="contract")["items"]
        self.assertIn("freshness", a["returns"]["shape"])
        self.assertEqual(a["returns"], b["returns"])
        self.assertEqual(a["parameters"], b["parameters"])
        self.assertIn("1..5000", next(p["limits"] for p in b["parameters"] if p["name"] == "max_results"))

    def test_verified_unity_index_cards_match_the_globals_and_their_true_aliases(self):
        for name in ("resolve_guid", "resolve_guids", "find_refs", "missing_refs"):
            with self.subTest(name=name):
                global_card, = self.help("files", name="unity_" + name, detail="contract")["items"]
                alias, = self.help("unity", name=name, detail="contract")["items"]
                keyword = next(p for p in global_card["parameters"] if p["name"] == "verify_content")
                self.assertIs(keyword["default"], False)
                self.assertIn("32 MiB", keyword["limits"])
                self.assertIn("freshness", global_card["returns"]["shape"])
                self.assertIn("VERSION_MISMATCH", global_card["errors"])
                self.assertIn("verify_content=True", global_card["example"])
                self.assertIn("verify_content", alias["signature"])
                self.assertIn("verify_content=True", alias["example"])
                self.assertEqual(alias["returns"], global_card["returns"])
                self.assertIs(self.sandbox.namespaces["unity"]._members[name], self.members["unity_" + name])
        resolve = self.sandbox.namespaces["unity"]._members["resolve_guid"]
        with patch.object(self.sandbox.workspace, "unity_resolve_guid", create=True,
                          return_value={"freshness": {"mode": "observed_content"}}) as checked:
            self.assertEqual(resolve("a" * 32, verify_content=True)["freshness"]["mode"], "observed_content")
            self.assertIs(checked.call_args.kwargs["verify_content"], True)
        activity, = self.help("files", name="activity_logs", detail="contract")["items"]
        self.assertIn("ascending page", activity["summary"])
        self.assertIn("ACTIVITY_SNAPSHOT_CHANGED", activity["errors"])

    def test_compact_capability_card_tracks_the_real_selector(self):
        card, = self.help("files", name="available_apis", detail="contract")["items"]
        compact = next(p for p in card["parameters"] if p["name"] == "compact")
        self.assertIs(compact["default"], False)
        self.assertIn("effective=True", compact["limits"])
        self.assertIn("product_version", card["returns"]["shape"])
        self.assertIn("sdk_version", card["returns"]["shape"])

    def test_full_scene_card_separates_input_analysis_and_output_coverage(self):
        card, = self.help("files", name="unity_asset_report", detail="contract")["items"]
        policy = next(p for p in card["parameters"] if p["name"] == "full_scene")
        self.assertIs(policy["default"], False)
        self.assertIn("primary .unity", policy["limits"])
        self.assertTrue(all(k in card["returns"]["shape"] for k in (
            "scan_complete", "analysis_complete", "full_sha256", "truncated",
        )))
        self.assertIn("full_scene=True", card["example"])

    def test_observation_cards_do_not_imply_apply_or_visual_proof(self):
        ui, = self.help("unity", name="review_ui", detail="contract")["items"]
        self.assertIn("does not take a screenshot", ui["summary"])
        self.assertIn("capture_status", ui["returns"]["shape"])
        visual, = self.help("unity", name="review_visual", detail="contract")["items"]
        self.assertIn("outcome_version=1", visual["summary"])
        self.assertIn("Does not capture", visual["summary"])
        scene, = self.help("unity", name="apply_scene_edits", detail="contract")["items"]
        self.assertEqual(scene["effect"], "write")
        self.assertIn("saved=False", scene["returns"]["shape"])
        self.assertIs(next(p for p in scene["parameters"] if p["name"] == "confirm")["default"], False)
        delete, = self.help("files", name="delete_file", detail="contract")["items"]
        self.assertIn("not an apply precondition", delete["summary"])

    def test_generic_public_contract_keeps_unknown_facts_unknown(self):
        generic, = self.help("blender", name="describe_node", detail="contract")["items"]
        self.assertEqual(generic["returns"]["source"], "introspection")
        self.assertIsNone(generic["returns"]["shape"])
        self.assertTrue(generic["parameters"])
        for key in ("effect", "summary", "errors", "example"):
            self.assertIsNone(generic[key])
        local, = addressed_help("files", {"sample": _generic}, name="sample", detail="contract",
                                availability={"sample": "read"})["items"]
        params = {p["name"]: p for p in local["parameters"]}
        self.assertIn("LatePath", params["path"]["type"])
        self.assertIn("LateResult", local["returns"]["type"])
        self.assertEqual(params["path"]["kind"], "positional_only")
        self.assertTrue(params["path"]["required"])
        self.assertNotIn("default", params["path"])
        self.assertEqual(params["count"]["default"], 7)
        self.assertFalse(params["extras"]["required"])
        self.assertEqual(params["label"]["kind"], "keyword_only")
        self.assertIsNone(params["label"]["default"])
        self.assertFalse(params["options"]["required"])
        self.assertEqual(local["availability"], "read")
        self.assertNotIn("limits", params["count"])

    def test_uninspectable_and_disabled_bindings_keep_no_invented_contract(self):
        members = {"opaque": _Opaque(), "hidden": _generic}
        options = dict(availability={"hidden": "disabled"})
        card, = addressed_help("files", members, name="opaque", detail="contract", **options)["items"]
        self.assertIsNone(card["signature"])
        self.assertIsNone(card["parameters"])
        self.assertEqual(card["returns"], {"type": None, "shape": None, "source": "unavailable"})
        self.assertEqual(addressed_help("files", members, name="hidden", detail="contract", **options)["items"], [])

    def test_legacy_shapes_and_call_hints_do_not_expand(self):
        legacy = self.help("files")
        self.assertIsInstance(legacy, str)
        self.assertIn("api_help(topic='files')", legacy.splitlines())
        self.assertNotIn("read_windows(", legacy)
        signature, = self.help("files", name="read_windows", detail="signature")["items"]
        self.assertEqual(set(signature), {"name", "signature"})
        compact, = self.help("files", name="read_windows", detail="compact")["items"]
        self.assertEqual(compact, {"name": "read_windows", "required": ["path", "ranges"]})
        bare, = addressed_help("files", {"sample": _generic}, name="sample", detail="contract")["items"]
        self.assertEqual(set(bare), {"name", "signature"})
        self.assertEqual(call_hint("files", "file_inf", {"file_info": _generic}), "")
        self.assertIn("read_file", call_hint("files", "read_fil", {"read_file": _generic}))

    def test_contract_pages_fit_budget_with_no_omitted_items(self):
        def generic(first: str, *, long_hint: str = "default"):
            raise AssertionError("catalog must not call a member")

        extras = inspect.Parameter("details", inspect.Parameter.KEYWORD_ONLY,
                                   annotation="ForwardType_" + "long_" * 200, default=None)
        base = inspect.signature(generic)
        setattr(generic, "__signature__", base.replace(parameters=[*base.parameters.values(), extras]))
        members = {f"member_{i:02d}": generic for i in range(57)}
        emitted = []
        shortened = False
        offset = 0
        while offset is not None:
            prior = offset
            page = addressed_help("files", members, query="member_", detail="contract",
                                  availability={}, offset=offset, limit=20)
            chunk = [card["name"] for card in page["items"]]
            self.assertTrue(chunk)
            self.assertEqual(page["matched"], len(members))
            self.assertLessEqual(len(json.dumps(page, allow_nan=False)), MAX_HELP_BYTES)
            emitted.extend(chunk)
            offset = page["next_offset"]
            if offset is not None:
                shortened |= len(chunk) < 20
                self.assertEqual(offset, prior + len(chunk))
        self.assertTrue(shortened)
        self.assertEqual(emitted, sorted(members))


if __name__ == "__main__":
    unittest.main()
