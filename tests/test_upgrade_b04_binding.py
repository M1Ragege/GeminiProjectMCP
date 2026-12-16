"""B04: RNA discovery through the real AST sandbox, with synthetic Blender receipts only."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from blender_bridge import BlenderBridgeError, BlenderCapabilities, BpyLookupProjection
import code_mode
import outcomes


TYPE = "bpy.types.Mesh"
LOOKUP = ("blender_bpy_lookup('  bpy.types.Mesh  ',member='calc_loop_triangles',"
          "fields=['description','parameters'],limit=1)")
MESH = {
    "properties": [{"identifier": "vertices", "description": "v" * 5000}],
    "functions": [{"identifier": "calc_loop_triangles", "description": "Refresh triangles.",
                   "parameters": [{"name": "x", "type": "INT", "private": "REDACT"}]}],
}


class RNABindingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target in ("socket.socket.connect", "asyncio.open_connection", "subprocess.Popen"):
            guard = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(guard.assert_not_called)
        self.enterContext(patch.multiple(code_mode, search_backend_info=dict, csharp_parser_info=dict,
                                        unity_index_backend_info=dict))
        self.workspace = SimpleNamespace(root=Path("fixture"), read_only=True)
        self.send = AsyncMock(return_value=MESH)
        self.before = AsyncMock()
        self.options = dict(blender_bridge=SimpleNamespace(send_command=self.send),
                            blender_error_type=BlenderBridgeError, before_call=self.before)

    async def call(self, script, *, v1=False, **kwargs):
        args = self.workspace, script
        options = {**self.options, **kwargs}
        if not v1:
            return await code_mode.run_code(*args, **options)
        reply = await outcomes.invoke(code_mode.run_code, args, options, version=1, limit=64_000)
        self.assertFalse(reply.isError)
        self.assertEqual(json.loads(reply.content[0].text), reply.structuredContent)
        self.assertEqual(reply.structuredContent["outcome"]["effect"], "none")
        return reply.structuredContent

    async def test_filtered_alias_raw_cost_and_one_readonly_call(self):
        for options in ({"read_only": True}, {"dry_run": True}):
            self.send.reset_mock()
            self.before.reset_mock()
            reply = await self.call("result = " + LOOKUP, v1=True, **options)
            self.assertEqual(reply["stats"]["read_bytes"], len(json.dumps(MESH, ensure_ascii=False).encode()))
            self.assertEqual(reply["stats"]["blender_calls"], 1)
            self.assertNotIn("REDACT", str(reply))
            self.assertEqual(reply["result"]["items"][0]["parameters"], [{"name": "x", "type": "INT"}])
            self.assertEqual(self.send.await_count, 1)
            self.assertEqual(self.send.await_args.args, ("bpy_api_lookup", {"query": TYPE}))
            self.before.assert_awaited_once_with("blender", "bpy_api_lookup", {"query": TYPE})

    async def test_authoritative_snapshot_does_not_prompt_an_extra_probe(self):
        class Adapter:
            state = BlenderCapabilities(6).observe("get_addon_info", {
                "status": "success", "result": {"protocol_version": 14, "capabilities": ["bpy_api_lookup"]},
            })

            def capabilities_snapshot(self):
                return self.state

            async def send_command(self, cmd, params, *, timeout):
                if (cmd, params) != ("bpy_api_lookup", {"query": TYPE}):
                    raise AssertionError("unexpected command or selector forwarded")
                self.state = self.state.observe(cmd, {"status": "success", "result": MESH})
                return MESH

        probe = "blender.addon_info(probe=True,commands=['bpy_api_lookup','export_scene'])"
        reply = await self.call(f"before={probe}\nhit={LOOKUP}\nresult=[before,{probe}]",
                                blender_bridge=Adapter(), read_only=True, max_blender_calls=1)
        before, after = reply["result"]
        self.assertEqual(before["commands"]["bpy_api_lookup"]["status"], "advertised")
        self.assertEqual(after["commands"]["bpy_api_lookup"]["status"], "observed_ok")
        self.assertEqual(after["commands"]["export_scene"]["status"], "unknown")
        self.assertEqual(after["generation"], 6)
        self.assertEqual(reply["stats"]["blender_calls"], 1)

    async def test_legacy_shape_and_local_discovery(self):
        script = ("result = [blender.bpy_lookup('bpy.types.Mesh'),"
                  "api_help('blender',name='blender_bpy_lookup'),api_help('blender',name='get_scene_info')]")
        old, alias, missing = (await self.call(script, read_only=True))["result"]
        self.assertEqual(old, MESH)
        self.assertIn("*, member=None, fields=None, limit=None", alias["items"][0]["signature"])
        self.assertEqual(missing["items"], [])
        self.assertEqual(self.send.await_count, 1)

    async def test_bad_fields_and_unexposed_spelling_do_not_dispatch(self):
        with self.assertRaisesRegex(code_mode.SandboxError, "invalid_field"):
            await self.call("result=blender.bpy_lookup('Mesh',fields=['unknown'])")
        with self.assertRaisesRegex(code_mode.SandboxError, r"blender\.scene_info\(\)"):
            await self.call("result=blender.get_scene_info()")
        self.send.assert_not_called()
        self.before.assert_not_called()

    async def test_projection_cannot_evade_read_budget(self):
        with (patch.object(code_mode, "MAX_READ_BYTES", 512),
              patch.object(BpyLookupProjection, "project") as project):
            with self.assertRaisesRegex(code_mode.SandboxError, "read budget"):
                await self.call("result = " + LOOKUP)
            project.assert_not_called()
        self.assertEqual(self.send.await_count, 1)

    async def test_incomplete_is_not_unknown_member_or_raw_diagnostic(self):
        for payload in ({"properties": [], "functions_count": 34}, {"success": False, "error": "REDACT"},
                        {"unknown_shape": "REDACT"}, BlenderBridgeError("REDACT")):
            self.send.side_effect = [payload]
            reply = await self.call("result = " + LOOKUP, v1=True)
            self.assertNotIn("REDACT", str(reply))
            self.assertTrue(reply["result"]["truncated"])
            self.assertNotEqual(reply["result"]["reason_code"], "unknown_member")
            self.assertEqual(reply["outcome"]["status"], "partial")
            self.assertEqual(reply["outcome"]["verification"], "incomplete")
        self.assertEqual(self.send.await_count, 4)

    async def test_complete_unknown_member_and_local_limit_are_not_upstream_failures(self):
        reply = await self.call(
            "result = [blender.bpy_lookup('Mesh', member='calc_loop_triangle'),"
            "blender.bpy_lookup('Mesh', fields=[], limit=1)]", v1=True)
        unknown, limited = reply["result"]
        self.assertEqual(unknown["reason_code"], "unknown_member")
        self.assertIn("calc_loop_triangles", unknown["suggestions"])
        self.assertTrue(limited["truncated"])
        self.assertEqual(limited["matched"], 2)
        self.assertEqual(reply["outcome"]["status"], "ok")
        self.assertEqual(self.send.await_count, 2)

    async def test_legacy_errors_and_deadline_denials_are_not_swallowed(self):
        self.send.side_effect = BlenderBridgeError("legacy")
        with self.assertRaisesRegex(BlenderBridgeError, "legacy"):
            await self.call("result = blender.bpy_lookup('Mesh')")
        denial = BlenderBridgeError("deadline")
        denial.dispatched = False
        self.send.side_effect = denial
        with self.assertRaisesRegex(BlenderBridgeError, "deadline"):
            await self.call("result = " + LOOKUP)
        self.assertEqual(self.send.await_count, 2)


if __name__ == "__main__":
    unittest.main()
