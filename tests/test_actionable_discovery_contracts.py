"""Regression checks for targeted discovery; never calls a file or editor binding."""

import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from api_discovery import addressed_help
import code_mode as cm


class ActionableDiscoveryContractTests(unittest.TestCase):
    def setUp(self):
        denied = Mock(side_effect=AssertionError("help must not perform file or editor operations"))
        self.addCleanup(denied.assert_not_called)
        self.enterContext(patch.multiple(
            cm, search_backend_info=dict, csharp_parser_info=dict, unity_index_backend_info=dict,
        ))
        workspace = SimpleNamespace(root=Path("synthetic"), read=denied, exists=denied)
        unity = cm.UnityCodeBindings("unused", False, denied, denied, denied, call_tool=denied)
        blender = cm.BlenderCodeBindings("unused", False, denied, supports_receipts=True,
                                         supports_read_veto=True, supports_snapshot_audit=True)
        self.sandbox = cm._Sandbox(workspace, timeout=8, allow_writes=True, unity=unity, blender=blender)
        self.help = self.sandbox.global_frame.variables["api_help"]

    def card(self, topic, name, detail="contract"):
        item, = self.help(topic, name=name, detail=detail)["items"]
        return item

    def test_full_scene_card_preserves_scope_flags_and_bounded_diagnostics(self):
        card = self.card("files", "unity_asset_report")
        mode = next(p for p in card["parameters"] if p["name"] == "full_scene")
        self.assertIs(mode["default"], False)
        for token in ("primary .unity", "64 MiB", "100000", "262144", "4096", "stream_byte_limit", "long_line"):
            self.assertIn(token, mode["limits"])
        shape = card["returns"]["shape"]
        for token in ("coverage=partial", "named_files_only", "scan_complete", "full_sha256",
                      "analysis_complete", "assets[].issues", "scanned_bytes", "analyzed_lines", "truncated"):
            self.assertIn(token, shape)
        self.assertIn("not live editor state", card["summary"])

    def test_blender_example_uses_supported_default_and_unity_plan_is_not_a_run(self):
        transfer = self.card("blender", "to_unity")
        call = ast.parse(transfer["example"], mode="eval").body
        self.assertEqual(ast.unparse(call.func), "blender.to_unity")
        self.assertNotIn("verified", transfer["example"])
        self.assertIn("probe=False", transfer["summary"])
        self.assertIn("verified profile is disabled", transfer["summary"])
        self.assertIn("not proof", self.card("unity", "plan_scene_edits")["summary"])

    def test_batch_and_single_window_preview_is_not_a_cursor(self):
        for key in ("read_file", "read_windows"):
            self.assertIn("result_preview", self.card("files", key)["summary"])
        self.assertIn("even if truncated=false", self.card("files", "read_file")["summary"])

    def test_exact_selector_cards_and_legacy_menu_are_separate(self):
        legacy_menu = self.help("files").splitlines()
        self.assertIn("read_symbol(path, name, include_attributes=True, max_chars=200000, project='')",
                      legacy_menu)
        self.assertIn("code_context(path, symbol, search_root='', max_chars=12000, project='')",
                      legacy_menu)
        for key in ("read_symbol", "code_context"):
            with self.subTest(key=key):
                card = self.card("files", key)
                ordered = card["parameters"]
                self.assertEqual([p["name"] for p in ordered[-2:]], ["at_line", "if_match"])
                self.assertTrue(all(p["kind"] == "keyword_only" and p["default"] is None for p in ordered[-2:]))
                self.assertIn("file_outline", ordered[-2]["limits"])
                self.assertIn("VERSION_MISMATCH", card["errors"])
                self.assertIn("if_match=outline", card["example"])
                self.assertIn("at_line=", self.card("files", key, "signature")["signature"])
        self.assertIn("lexical", self.card("files", "code_context")["summary"])

    def test_targeted_verifier_cards_are_only_on_exact_listed_path_resolvers(self):
        legacy_menu = self.help("files").splitlines()
        self.assertIn("unity_resolve_guid(guid, project='')", legacy_menu)
        self.assertIn("unity_resolve_guids(guids, project='')", legacy_menu)
        for key in ("resolve_guid", "resolve_guids"):
            with self.subTest(key=key):
                global_card = self.card("files", "unity_" + key)
                alias_card = self.card("unity", key)
                p = next(x for x in global_card["parameters"] if x["name"] == "verify_paths")
                self.assertEqual(p["kind"], "keyword_only")
                self.assertIsNone(p["default"])
                for token in ("verify_content=True", "1..32", "64 KiB", "2048", "3 seconds"):
                    self.assertIn(token, p["limits"])
                self.assertIn("verify_paths=", global_card["example"])
                self.assertIn("verify_paths=", self.card("files", "unity_" + key, "signature")["signature"])
                self.assertEqual(alias_card["returns"], global_card["returns"])
                for token in ("listed_asset_meta_prefixes", "global_complete=false", "found=null"):
                    self.assertIn(token, global_card["returns"]["shape"])
        batch = self.card("files", "unity_resolve_guids")
        self.assertIn("missing=null", batch["returns"]["shape"])
        for key in ("unity_find_refs", "unity_missing_refs"):
            self.assertNotIn("verify_paths", self.card("files", key)["signature"])

    def test_legacy_binding_cannot_advertise_parameters_it_does_not_accept(self):
        def old_symbol(path, name, include_attributes=True, max_chars=200000, project=""):
            self.fail("contract discovery invoked an old binding")

        def old_resolver(guid, project="", *, verify_content=False):
            self.fail("contract discovery invoked an old binding")

        for name, binding, parameter in (
            ("read_symbol", old_symbol, "at_line"), ("unity_resolve_guid", old_resolver, "verify_paths"),
        ):
            card, = addressed_help("files", {name: binding}, name=name, detail="contract")["items"]
            self.assertNotIn(parameter, card["summary"])
            self.assertNotIn(parameter, card["example"])
            self.assertNotIn(parameter, card["signature"])
