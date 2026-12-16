"""Code Mode C01 integration with synthetic roots and forbidden bridge callbacks."""

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import code_mode as cm
from diagnostics import ProjectRegistry, compute_project_aliases


class DiscoveryBindings(unittest.TestCase):
    def setUp(self):
        self.deny = Mock(side_effect=AssertionError("unexpected probe or side effect"))
        self.addCleanup(self.deny.assert_not_called)
        self.enterContext(patch.multiple(
            cm, search_backend_info=dict, csharp_parser_info=dict, unity_index_backend_info=dict,
        ))
        self.ws = SimpleNamespace(root=Path("synthetic"), read=self.deny, exists=self.deny)

    def sandbox(self, *, read_only=False, dry_run=False, dispatch=True, **kwargs):
        no = self.deny
        unity = cm.UnityCodeBindings("unused", read_only, no, no, no, call_tool=no if dispatch else None,
                                     supports_batch_execute=no)
        blender = cm.BlenderCodeBindings("unused", read_only, no, capabilities_snapshot=no)
        return cm._Sandbox(
            self.ws, timeout=5, unity=unity, blender=blender, allow_writes=not read_only,
            dry_run=dry_run, max_write_ops=4, max_diag_calls=7, **kwargs,
        )

    def test_legacy_shapes_no_limit_unchanged_cache_and_scene_text(self):
        sandbox = self.sandbox()
        old, topics, scene, report, again = sandbox.execute("""
old = api_help()
topics = available_apis()
scene = api_help("scene")
short = api_help(limit=2)
result = [old, topics, scene, available_apis(effective=True), api_help("files")]
""")["result"]
        self.assertEqual(old, again)
        self.assertGreater(len(old.splitlines()), 8)
        self.assertIn("available_apis()", old.splitlines())
        self.assertIn("api_help(topic='files')", old.splitlines())
        self.assertEqual(scene, cm.scene_queries.HELP)
        self.assertEqual(topics, report["configured"])
        self.assertNotIn("effective", topics)
        self.assertEqual(report["connectivity"], {"unity": "unverified", "blender": "unverified"})
        self.assertEqual(report["limits"]["max_write_ops"], 4)
        self.assertEqual(report["limits"]["max_diag_calls"], 7)
        self.assertEqual(report["limits"]["max_ast_nodes"], cm.MAX_AST_NODES)
        self.assertEqual(report["limits"]["read_file_max_output_chars"], 48000)
        self.assertEqual(report["limits"]["read_file_chars"], cm.READ_LIMIT)

    def test_real_aliases_not_script_aliases_and_no_editor_callbacks(self):
        reply = self.sandbox().execute("""
invented = unity_batch
result = [
    api_help("unity", name="unity_batch", detail="contract"),
    api_help("unity", name="unity.batch", detail="contract"),
    api_help("unity", name="invented"),
    api_help("files", name="read_file", detail="contract"),
    api_help("blender", query="blender_", limit=2),
    api_help("files", name="activity_logs"),
]
""")
        original, qualified, invented, read, limited, logs = reply["result"]
        self.assertEqual(original, qualified)
        self.assertEqual(original["items"][0]["effect"], "depends_on_calls")
        self.assertEqual(invented["items"], [])
        self.assertIn("*, max_output_chars=None, if_match=None", read["items"][0]["signature"])
        self.assertTrue(limited["truncated"])
        self.assertEqual(len(limited["items"]), 2)
        self.assertEqual(logs["items"], [])
        for key in ("io_calls", "read_bytes", "unity_calls", "blender_calls", "write_ops"):
            self.assertEqual(reply["stats"][key], 0)

    def test_dry_run_read_only_and_missing_dispatch(self):
        for options, expected in (({"dry_run": True}, "preview"), ({"read_only": True}, "disabled"),
                                  ({"dispatch": False}, "write")):
            with self.subTest(options=options):
                report, batch, transfer, create, tests = self.sandbox(**options).execute("""
result = [available_apis(effective=True), api_help("unity", name="unity_batch"),
          api_help("blender", name="to_unity"), api_help(name="create_file", detail="contract"),
          api_help(name="run_tests")]
""")["result"]
                self.assertEqual(report["effective"]["writes"], expected)
                self.assertEqual(report["effective"]["blender_to_unity"], "disabled")
                self.assertEqual(batch["items"], [])
                self.assertEqual(transfer["items"], [])
                if expected == "disabled":
                    self.assertEqual(create["items"], [])
                else:
                    self.assertEqual(create["items"][0]["availability"], expected)
                if expected != "write":
                    self.assertEqual(report["effective"]["run_tests"], "disabled")
                    self.assertEqual(tests["items"], [])

    def test_multiple_roots_alias_and_permission_recheck(self):
        a = SimpleNamespace(root=Path("first/shared"))
        b = SimpleNamespace(root=Path("second/shared"))
        registry = ProjectRegistry((a, b))
        first, second = compute_project_aliases([a.root, b.root])
        sb = cm._Sandbox(None, registry=registry, timeout=5, allow_writes=True)
        api = sb.global_frame.variables["available_apis"]
        with patch.object(registry, "is_read_only", side_effect=lambda ws: ws is b) as checked:
            for name in ("", "shared", "missing"):
                report = api(effective=True, project=name)
                self.assertEqual(report["effective"]["writes"], "unverified")
            checked.assert_not_called()
            self.assertEqual(api(effective=True, project=first)["effective"]["writes"], "write")
            self.assertEqual(api(effective=True, project=second)["effective"]["writes"], "disabled")
            checked.side_effect = lambda ws: True
            self.assertEqual(api(effective=True, project=first)["effective"]["writes"], "disabled")

    def test_missing_topic_and_invalid_arguments(self):
        api = cm._Sandbox(self.ws, timeout=5).global_frame.variables
        for options in ({"topic": "unity"}, {"topic": "blender", "name": "ping"},
                        {"name": "read_file", "query": "read"}, {"limit": 8.0}):
            with self.assertRaises(ValueError):
                api["api_help"](**options)
        for options in ({"effective": 1}, {"project": 99}, {"project": "missing"}):
            with self.assertRaises(ValueError):
                api["available_apis"](**options)


class DiscoveryEntryPoints(unittest.IsolatedAsyncioTestCase):
    async def test_only_unified_run_code_advertises_outcome_v1(self):
        ws = SimpleNamespace(root=Path("synthetic"))
        with patch.multiple(cm, search_backend_info=dict, csharp_parser_info=dict, unity_index_backend_info=dict):
            query = "available_apis(effective=True)"
            read = cm.run_query(ws, query)
            unified = await cm.run_code(ws, query, read_only=True)
        self.assertEqual(read["result"]["outcome_versions"], [])
        self.assertEqual(unified["result"]["outcome_versions"], [1])
        self.assertEqual(read["result"]["configured"], unified["result"]["configured"])
