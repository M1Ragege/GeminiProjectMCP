"""T01. Legacy MCP contracts, without subprocesses, a launcher or real editors.

The golden records the original hints, not the desired safety policy. The latter
is asserted separately in test_tool_effects; do not regenerate after A01.
"""
import json
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from server import create_server
from workspace import Workspace


GOLDEN = Path(__file__).parent / "fixtures" / "mcp_contract_v1.json"
PROFILES = {
    "legacy": {},
    "legacy_ro": dict(read_only=True),
    "code": dict(code_mode_only=True),
    "code_ro": dict(code_mode_only=True, read_only=True),
    "unity_ro": dict(unity=True, read_only=True),
    "blender": dict(blender=True),
    "full": dict(unity=True, blender=True, diagnostics=True, notify=True),
    "full_ro": dict(unity=True, blender=True, read_only=True, diagnostics=True, notify=True),
    "launcher": dict(unity=True, blender=True, code_mode_only=True, notify=True),
    "launcher_ro": dict(unity=True, blender=True, code_mode_only=True, read_only=True, notify=True),
}


def in_memory(workspace, *, unity=False, blender=False, diagnostics=False, notify=False,
              editor=None, **settings):
    editor = editor or SimpleNamespace(url="http://127.0.0.1:9999/mcp", address="127.0.0.1:9876",
                                       close=AsyncMock())
    notifier = SimpleNamespace(enabled=True, notify_now=Mock()) if notify else None
    with patch("server.UnityBridge", return_value=editor), patch("server.BlenderBridge", return_value=editor):
        return create_server(workspace, diagnostic_mode=diagnostics, notifier=notifier,
                             unity_mcp_url=editor.url if unity else None,
                             blender_mcp_addr=editor.address if blender else None, **settings)


class OfflineFixture(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.network = self.enterContext(patch.object(
            socket.socket, "connect", side_effect=AssertionError("unexpected network access")))
        self.addCleanup(self.network.assert_not_called)
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="mcp-contract-"))
        self.root = Path(tmp).resolve() / "Fixture"
        (self.root / "Assets").mkdir(parents=True)
        (self.root / "ProjectSettings").mkdir()
        self.ws = Workspace(self.root)

    def server(self, **profile):
        app = in_memory(self.ws, **profile)
        self.addAsyncCleanup(app._close_bridges)
        return app


def schema_shape(value):
    """Exclude descriptive prose, keep types, defaults, required fields and constraints."""
    if isinstance(value, list):
        return [schema_shape(v) for v in value]
    if isinstance(value, dict):
        return {k: schema_shape(v) for k, v in value.items() if k not in {"title", "description"}}
    return value


async def payload(app, name, **kwargs):
    blocks = await app.call_tool(name, kwargs)
    if isinstance(blocks, tuple):
        blocks, _ = blocks
    if not isinstance(blocks, list):
        blocks = blocks.content
    if [b.type for b in blocks] != ["text"]:
        raise AssertionError(f"Unexpected legacy response to {name}")
    return json.loads(blocks[0].text)


async def legacy_sample(app, tools):
    info = await payload(app, "workspace_info")
    # Only synthetic names, flags and availability. No absolute paths, times,
    # local backends, IDs, media, log contents or generated builds.
    result = {
        "workspace_info": {
            "keys": sorted(info),
            "projects": [p["name"] for p in info["projects"]],
            "flags": {k: info[k] for k in ("read_only", "code_mode", "diagnostic_mode", "notify_sound")
                      if k in info},
            "unity_projects": info.get("unity_projects"),
        },
    }
    if "run_code" in tools:
        reply = await payload(app, "run_code", code="result = [{'index': 1}, {'index': 0}, {'index': 1}]")
        result["run_code"] = {
            "keys": sorted(reply),
            "result": reply["result"],
            "stats": sorted(reply["stats"]),
            "writes": reply["stats"].get("write_ops"),
        }
    return result


class LegacyContracts(OfflineFixture):
    async def test_legacy_schema_and_result_by_profile(self):
        baseline = json.loads(GOLDEN.read_text(encoding="utf-8"))
        self.assertEqual(set(PROFILES), set(baseline["profiles"]))
        observed = set()
        for profile, settings in PROFILES.items():
            with self.subTest(profile=profile):
                app = self.server(**settings)
                tools = {tool.name: tool for tool in await app.list_tools()}
                observed.update(tools)
                sample = {"tools": list(tools), **(await legacy_sample(app, tools))}
                expected_profile = baseline["profiles"][profile]
                legacy_info = expected_profile["workspace_info"]
                # Product/SDK identity was added without changing the legacy response fields.
                info_with_identity = {**legacy_info, "keys": sorted({
                    *legacy_info["keys"], "product_version", "sdk_version",
                })}
                self.assertEqual(sample, {**expected_profile, "workspace_info": info_with_identity})
                for name, tool in tools.items():
                    expected = baseline["tools"][name]
                    actual = schema_shape(tool.inputSchema)
                    # A02/V02 and compact workspace discovery are opt-in additions.
                    if name == "workspace_info":
                        self.assertNotIn("compact", actual.get("required", ()))
                        self.assertEqual(actual["properties"].pop("compact"), {"default": False, "type": "boolean"})
                    if name == "run_code":
                        self.assertNotIn("visual_options", actual.get("required", ()))
                        self.assertEqual(actual["properties"].pop("visual_options"), {
                            "anyOf": [{"additionalProperties": True, "type": "object"}, {"type": "null"}],
                            "default": None,
                        })
                    if name == "run_code" and "outcome_version" in actual["properties"]:
                        self.assertNotIn("outcome_version", actual.get("required", ()))
                        opt_in = actual["properties"].pop("outcome_version")
                        self.assertIsNone(opt_in["default"])
                    self.assertEqual(actual, expected["schema"], name)
                    if name in {"workspace_info", "view_image", "read_file"}:
                        self.assertEqual(tool.annotations.readOnlyHint, expected["annotations"]["readOnlyHint"])
        self.assertEqual(observed, set(baseline["tools"]))
