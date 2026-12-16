"""B01 Code Mode contracts using in-memory add-on responses, no sockets or editor processes."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import code_mode
import outcomes
from blender_bridge import BlenderBridgeError, BlenderCapabilities, WorldSnapshotProjection


INFO = {"protocol_version": 14, "addon_version": [1, 8], "capabilities": ["get_scene_info"]}
WORLD = {"objects": [{"name": "Lamp", "mesh": {"uv": True}, "notes": "x" * 4000},
                     {"name": "Cube", "dimensions": [1, 2, 3]}], "object_count": 2}
PROBE = "blender.addon_info(probe=True,commands=['ping','export_scene','execute_code','get_scene_info'])"


class SyntheticBridge:
    """Record legacy wire messages; instructions in probe arguments are never dispatched."""

    def __init__(self):
        self.state = BlenderCapabilities(generation=3)
        self.calls = []
        self.info = INFO
        self.world = WORLD
        self.offline = False

    def capabilities_snapshot(self):
        return self.state

    async def send_command(self, name, params, *, timeout):
        self.calls.append((name, params))
        if self.offline:
            self.state = BlenderCapabilities(self.state.generation)
            raise BlenderBridgeError("transport detail not for output")
        replies = {"get_addon_info": self.info, "get_world_state_snapshot": self.world, "ping": {"pong": True}}
        if name not in replies or params:
            raise AssertionError("Only unparameterized metadata/snapshot and explicit ping are allowed")
        result = replies[name]
        self.state = self.state.observe(name, {"status": "success", "result": result})
        return result


class BindingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bridge = SyntheticBridge()
        self.workspace = SimpleNamespace(root=Path("fixture"), read_only=True)
        self.before_call = AsyncMock()

    async def run_script(self, script, *, v1=False, **options):
        kwargs = dict(blender_bridge=self.bridge, blender_error_type=BlenderBridgeError, before_call=self.before_call)
        kwargs.update(options)
        args = self.workspace, script
        if not v1:
            return await code_mode.run_code(*args, **kwargs)
        response = await outcomes.invoke(code_mode.run_code, args, kwargs, version=1, limit=64_000)
        self.assertFalse(response.isError)
        self.assertEqual(json.loads(response.content[0].text), response.structuredContent)
        self.assertEqual(response.structuredContent["outcome"]["effect"], "none")
        return response.structuredContent

    async def test_probe_is_metadata_only_under_read_only_and_dry_run(self):
        for options in ({"read_only": True}, {"dry_run": True}):
            self.bridge = SyntheticBridge()
            self.before_call.reset_mock()
            reply = await self.run_script("result = " + PROBE, v1=True, **options)
            info = reply["result"]
            self.assertEqual((info["configured"], info["reachable"], info["generation"]), (True, True, 3))
            self.assertEqual(info["protocol_version"], 14)
            self.assertEqual(info["commands"]["get_scene_info"]["status"], "advertised")
            for name in ("ping", "export_scene", "execute_code"):
                self.assertEqual(info["commands"][name]["status"], "unknown")
            self.assertEqual(reply["stats"]["blender_calls"], 1)
            self.assertEqual(self.bridge.calls, [("get_addon_info", {})])
            self.before_call.assert_awaited_once_with("blender", "get_addon_info", {})
            with self.assertRaises(code_mode.SandboxError):
                await self.run_script("result = blender.command('export_scene')", **options)
            self.assertEqual(len(self.bridge.calls), 1)

    async def test_legacy_aliases_unchanged_and_local_cache_defensive_copy(self):
        reply = await self.run_script(
            "a = blender_addon_info(False)\na['protocol_version'] = 99\n"
            "result = [blender.addon_info(), blender_world_snapshot()]"
        )
        self.assertEqual(reply["result"], [INFO, WORLD])
        self.assertNotIn("outcome", reply)
        self.assertEqual(self.bridge.calls, [("get_addon_info", {}), ("get_world_state_snapshot", {})])

    async def test_hot_probe_and_refresh_only_dispatch_when_needed(self):
        await self.run_script("result = blender.addon_info()")
        reply = await self.run_script("result = " + PROBE)
        self.assertEqual(reply["stats"]["blender_calls"], 0)
        self.assertEqual(reply["stats"]["read_bytes"], 0)
        self.bridge.info = {**INFO, "capabilities": ["ping"]}
        reply = await self.run_script("result = blender_addon_info(True, probe=True, commands=['ping'])")
        self.assertEqual(reply["result"]["commands"]["ping"]["status"], "advertised")
        self.assertEqual(self.bridge.calls, [("get_addon_info", {})] * 2)

    async def test_observed_ping_expires_on_reconnect(self):
        reply = await self.run_script("blender.ping()\nresult = " + PROBE)
        self.assertEqual(reply["result"]["commands"]["ping"]["status"], "observed_ok")
        self.bridge.state = BlenderCapabilities(generation=4)
        reply = await self.run_script("result = " + PROBE)
        self.assertEqual(reply["result"]["generation"], 4)
        self.assertEqual(reply["result"]["commands"]["ping"]["status"], "unknown")
        self.assertEqual(self.bridge.calls, [("ping", {}), ("get_addon_info", {}), ("get_addon_info", {})])

    async def test_adapter_without_capability_hook_uses_local_metadata(self):
        send = AsyncMock(return_value=INFO)
        adapter = SimpleNamespace(send_command=send)
        reply = await self.run_script("a = blender.addon_info()\nresult = " + PROBE, blender_bridge=adapter)
        self.assertEqual(reply["result"]["commands"]["get_scene_info"]["status"], "advertised")
        self.assertEqual(reply["result"]["commands"]["export_scene"]["status"], "unknown")
        self.assertEqual(send.await_count, 1)

    async def test_legacy_dynamic_proxy_cannot_dispatch_a_capability_hook(self):
        class LegacyProxy:
            async def send_command(self, name, params, *, timeout):
                if name != "get_addon_info":
                    raise AssertionError("Only metadata may be called")
                return INFO

            def __getattr__(self, name):
                if name == "capabilities_snapshot":
                    raise AssertionError("A dynamic proxy may turn this into a command")
                raise AttributeError(name)

        reply = await self.run_script("result = " + PROBE, blender_bridge=LegacyProxy())
        self.assertEqual(reply["result"]["commands"]["get_scene_info"]["status"], "advertised")

    async def test_help_and_available_apis_remain_local(self):
        reply = await self.run_script("result = [available_apis(), api_help('blender')]", read_only=True)
        apis, help_text = reply["result"]
        self.assertTrue(apis["blender"])
        self.assertIn("blender.addon_info(", help_text)
        self.assertIn("probe=False", help_text)
        self.assertIn("blender.world_snapshot(", help_text)
        self.assertIn("max_items=None", help_text)
        self.assertEqual(self.bridge.calls, [])
        self.before_call.assert_not_called()

    async def test_snapshot_one_legacy_rpc_full_input_charge_no_projection_io(self):
        reply = await self.run_script(
            "result = blender.world_snapshot(names=['Lamp','Cube','Lamp','Sky'],fields=['mesh'],max_items=1)",
            read_only=True, v1=True,
        )
        result = reply["result"]
        self.assertEqual(result["objects"], [{"name": "Lamp", "mesh": {"uv": True}}])
        self.assertEqual(result["matched"], 2)
        self.assertEqual(result["missing"], ["Sky"])
        self.assertEqual(result["truncated_reason"], "max_items")
        self.assertEqual(reply["stats"]["read_bytes"], len(json.dumps(WORLD, ensure_ascii=False).encode()))
        self.assertEqual(self.bridge.calls, [("get_world_state_snapshot", {})])
        self.assertEqual(reply["outcome"]["status"], "ok")

    async def test_partial_snapshot_keeps_hits_and_reports_incomplete_verification(self):
        self.bridge.world = {**WORLD, "partial": True}
        reply = await self.run_script("result = blender_world_snapshot(names=['Cube','Sky'], fields=[])", v1=True)
        self.assertEqual(reply["result"]["unknown_names"], ["Sky"])
        self.assertEqual(reply["result"]["objects"], [{"name": "Cube"}])
        self.assertEqual(reply["outcome"]["verification"], "incomplete")
        self.assertEqual(reply["outcome"]["status"], "partial")

    async def test_transport_loss_is_not_unsupported_or_empty_success(self):
        self.bridge.offline = True
        reply = await self.run_script(
            "result = [" + PROBE + ", blender.world_snapshot(names=['Cube'])]", v1=True)
        info, snapshot = reply["result"]
        self.assertFalse(info["reachable"])
        self.assertEqual(info["commands"]["export_scene"]["status"], "unknown")
        self.assertTrue(snapshot["truncated"])
        self.assertEqual(snapshot["unknown_names"], ["Cube"])
        self.assertEqual(snapshot["missing"], [])
        self.assertEqual(reply["outcome"]["verification"], "incomplete")
        self.assertNotIn("transport detail", str(reply))
        for legacy in ("blender.addon_info()", "blender.world_snapshot()"):
            with self.assertRaises(BlenderBridgeError):
                await self.run_script("result = " + legacy)

    async def test_read_budget_is_charged_before_filtering(self):
        with patch.object(code_mode, "MAX_READ_BYTES", 512), patch.object(WorldSnapshotProjection, "project") as project:
            with self.assertRaisesRegex(code_mode.SandboxError, "read budget"):
                await self.run_script("result = blender.world_snapshot(fields=['name'],max_items=1)")
            project.assert_not_called()
        self.assertEqual(self.bridge.calls, [("get_world_state_snapshot", {})])

    async def test_bad_inputs_and_call_budget_never_dispatch_extra_rpc(self):
        for invalid in ("blender.addon_info(probe=1)", "blender.addon_info(probe=True,commands='ping')",
                        "blender.addon_info(commands=['ping'])", "blender.world_snapshot(names='Cube')",
                        "blender.world_snapshot(max_items=True)"):
            with self.assertRaises(code_mode.SandboxError):
                await self.run_script("result = " + invalid)
        self.assertEqual(self.bridge.calls, [])
        with self.assertRaisesRegex(code_mode.SandboxError, "maximum Blender MCP calls"):
            await self.run_script("blender.ping()\nresult = " + PROBE, max_blender_calls=1)
        self.assertEqual(self.bridge.calls, [("ping", {})])


if __name__ == "__main__":
    unittest.main()
