"""Project Files release identity and opt-in discovery; no listener or real editor."""

import importlib.metadata
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import code_mode
import product_metadata as meta
import server
from project_scopes import ProjectScope
from workspace import Workspace


RUNNING = "a1b2c3d4e5f6"
ON_DISK = "0f1e2d3c4b5a"


def _result(reply):
    if isinstance(reply, tuple):
        return reply[1]
    if isinstance(reply, list):
        return json.loads(reply[0].text)
    return reply


def _utf8_size(data):
    return len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


class ProductIdentityTests(unittest.TestCase):
    def test_release_sdk_and_loaded_build_are_distinct_and_metadata_is_not_shared(self):
        meta.sdk_version.cache_clear()
        self.addCleanup(meta.sdk_version.cache_clear)
        with patch.object(meta, "distribution_version", return_value="8.17.0") as version:
            identity = meta.product_identity(RUNNING)
            self.assertEqual(identity, {
                "product_version": "1.3.1", "sdk_version": "8.17.0", "build": {"running": RUNNING},
            })
            identity["build"]["running"] = ON_DISK
            self.assertEqual(meta.product_identity(RUNNING)["build"], {"running": RUNNING})
            version.assert_called_once_with("mcp")

    def test_missing_sdk_distribution_and_missing_loaded_build_are_not_guessed(self):
        meta.sdk_version.cache_clear()
        self.addCleanup(meta.sdk_version.cache_clear)
        missing = importlib.metadata.PackageNotFoundError("mcp")
        with patch.object(meta, "distribution_version", side_effect=missing):
            self.assertEqual(meta.product_identity(None), {
                "product_version": "1.3.1", "sdk_version": None, "build": {"running": None},
            })


class CompactDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="pf-identity-test-")))
        self.workspace = Workspace(self.root)
        self.workspace.set_scope(ProjectScope(
            unity_scenes=("Assets/Scenes/Only.unity",), excluded_dirs=("Assets/Hidden",),
        ))

    async def test_compact_workspace_retains_scope_and_skips_project_and_backend_probes(self):
        with patch.object(server, "mcp_build_id", side_effect=(RUNNING, ON_DISK, ON_DISK)) as fingerprint:
            app = server.create_server(self.workspace, read_only=True)
            self.addAsyncCleanup(app._close_bridges)
            full = _result(await app.call_tool("workspace_info", {}))
            deny = Mock(side_effect=AssertionError("unexpected compact discovery probe"))
            with patch.multiple(
                server, search_backend_info=deny, csharp_parser_info=deny, unity_index_backend_info=deny,
            ), patch.object(self.workspace, "exists", deny):
                compact = _result(await app.call_tool("workspace_info", {"compact": True}))
            deny.assert_not_called()
            self.assertEqual(fingerprint.call_count, 3)
        for field in ("projects", "root", "read_only", "product_version", "sdk_version", "build"):
            self.assertEqual(full[field], compact[field])
        self.assertEqual(compact["projects"][0]["unity_scenes"], ["Assets/Scenes/Only.unity"])
        self.assertEqual(compact["projects"][0]["excluded_dirs"], ["Assets/Hidden"])
        self.assertTrue(compact["read_only"])
        self.assertNotIn("workflow", compact)
        self.assertNotIn("search_backend", compact)
        self.assertNotIn("mapped_projects", compact)
        self.assertEqual(compact["product_version"], "1.3.1")
        self.assertEqual(compact["build"], {"running": RUNNING, "reload_needed": True})
        self.assertEqual(compact["capabilities"], {
            "run_code": False, "query_project": True, "unity": "disabled", "blender": "disabled",
        })
        self.assertLess(_utf8_size(compact), _utf8_size(full))

    async def test_effective_compact_preserves_scoped_modes_and_loaded_build_for_server_entry_points(self):
        with patch.object(server, "mcp_build_id", return_value=RUNNING) as fingerprint:
            app = server.create_server(self.workspace)
            self.addAsyncCleanup(app._close_bridges)
            script = """result = [available_apis(), available_apis(effective=True),
        available_apis(effective=True, compact=True)]"""
            legacy, full, compact = _result(await app.call_tool("run_code", {
                "project": self.root.name, "code": script, "dry_run": True,
            }))["result"]
            deny = Mock(side_effect=AssertionError("unexpected compact discovery probe"))
            with patch.multiple(
                code_mode, search_backend_info=deny, csharp_parser_info=deny, unity_index_backend_info=deny,
            ):
                query = _result(await app.call_tool("query_project", {
                    "project": self.root.name, "code": "available_apis(effective=True, compact=True)",
                }))["result"]
            fingerprint.assert_called_once()
            deny.assert_not_called()
        self.assertEqual(legacy, full["configured"])
        self.assertNotIn("product_version", legacy)
        self.assertNotIn("limits", compact)
        self.assertNotIn("configured", compact)
        self.assertEqual(compact["api_help"], legacy["api_help"])
        for field in ("effective", "reasons", "connectivity", "extensions", "outcome_versions",
                      "product_version", "sdk_version", "build"):
            self.assertEqual(full[field], compact[field])
        self.assertEqual(compact["effective"]["writes"], "preview")
        self.assertEqual(query["effective"]["writes"], "disabled")
        self.assertEqual(compact["build"], query["build"])
        self.assertEqual(compact["build"], {"running": RUNNING})
        self.assertLess(_utf8_size(compact), _utf8_size(full))

    def test_compact_keeps_the_restricted_session_signal_without_predicting_write_access(self):
        compact = code_mode.run_query(
            self.workspace, "available_apis(effective=True, compact=True)",
            running_build=RUNNING, session_read_only=True,
        )["result"]
        self.assertEqual(compact["session_access"], "read_only")
        self.assertEqual(compact["effective"]["writes"], "disabled")
        self.assertEqual(compact["connectivity"], {"unity": "disabled", "blender": "disabled"})
        self.assertNotIn("configured", compact)

    def test_compact_requires_effective_and_standalone_query_does_not_claim_a_build(self):
        report = code_mode.run_query(
            self.workspace, "available_apis(effective=True, compact=True)",
        )["result"]
        self.assertEqual(report["build"], {"running": None})
        for statement in ("available_apis(compact=True)", "available_apis(effective=True, compact=1)"):
            with self.subTest(statement=statement), self.assertRaises(code_mode.SandboxError):
                code_mode.run_query(self.workspace, statement)
