"""B02a: every legacy cleanup entry point fails before dispatch. No real editors or sockets."""
import asyncio
import inspect
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from code_mode import SandboxError, run_code
from blender_bridge import (
    BlenderBridge,
    BlenderBridgeError,
    BlenderCapabilities,
    BlenderClearSceneError,
    build_clear_scene_script,
    is_blender_command_readonly,
)


CASES = (
    ({}, "scope_required"),
    ({"keep_cameras": True, "keep_lights": True, "purge_orphans": True}, "scope_required"),
    ({"scope": " ", "collection": "Generated", "confirm_global": True}, "scope_required"),
    ({"scope": None, "mode": "apply", "if_match": "stale"}, "scope_required"),
    ({"scope": "collection", "collection": "Generated"}, "unsupported"),
    ({"scope": "collection", "collection": "Generated", "mode": "apply", "if_match": "stale"}, "unsupported"),
    ({"scope": "file", "mode": "apply", "purge_orphans": True, "confirm_global": True}, "unsupported"),
)


class BridgeClearSceneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bridge = BlenderBridge()
        # Even an advertised command on protocol 14 is not a safe plan/apply contract.
        self.bridge._capabilities = BlenderCapabilities(4).observe("get_addon_info", {
            "status": "success", "result": {"protocol_version": 14, "capabilities": ["clear_scene"]},
        })
        no_network = patch.object(asyncio, "open_connection", side_effect=AssertionError("Unexpected connection"))
        self.connect = no_network.start()
        self.addCleanup(no_network.stop)
        self.addCleanup(self.connect.assert_not_called)

    def check_refusal(self, exc, code):
        self.assertIsInstance(exc, BlenderBridgeError)
        self.assertEqual(exc.code, code)
        self.assertFalse(exc.dispatched)
        self.assertTrue(str(exc).startswith(code + ":"))
        self.assertNotIn("stale", str(exc))

    def test_legacy_generator_never_builds_a_script(self):
        for args, code in CASES:
            with self.subTest(args=args), self.assertRaises(BlenderClearSceneError) as ctx:
                build_clear_scene_script(**args)
            self.check_refusal(ctx.exception, code)

    def test_keyword_only_bridge_and_safe_defaults(self):
        params = inspect.signature(self.bridge.clear_scene).parameters
        self.assertEqual(list(params), ["keep_cameras", "keep_lights", "purge_orphans", "timeout",
                                        "scope", "collection", "mode", "if_match", "confirm_global"])
        self.assertTrue(all(p.kind == inspect.Parameter.KEYWORD_ONLY for p in params.values()))
        self.assertIs(params["purge_orphans"].default, False)
        self.assertIs(params["confirm_global"].default, False)
        self.assertEqual(params["mode"].default, "plan")

    async def test_direct_path_never_builds_executes_or_dispatches(self):
        with (patch("blender_bridge.build_clear_scene_script") as build,
              patch.object(self.bridge, "send_command", new_callable=AsyncMock) as send,
              patch.object(self.bridge, "execute_code", new_callable=AsyncMock) as execute):
            for args, code in CASES:
                with self.subTest(args=args), self.assertRaises(BlenderClearSceneError) as ctx:
                    await self.bridge.clear_scene(**args, timeout=5.0)
                self.check_refusal(ctx.exception, code)
            build.assert_not_called()
            send.assert_not_called()
            execute.assert_not_called()

    async def test_raw_commands_rejected_before_serialize_connect_or_retry(self):
        before = self.bridge.capabilities_snapshot()
        for name in ("clear_scene", "  CLEAR_SCENE ", "blender_clear_scene", "blender.clear_scene"):
            self.assertFalse(is_blender_command_readonly(name))
            for args, code in CASES:
                with self.subTest(name=name, args=args), self.assertRaises(BlenderClearSceneError) as ctx:
                    await self.bridge.send_command(name, {**args, "ignored": object()})
                self.check_refusal(ctx.exception, code)
        self.assertIsNone(self.bridge._lock)
        self.assertIs(before, self.bridge.capabilities_snapshot())


class CodeModeClearSceneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.send = AsyncMock(side_effect=AssertionError("Unexpected Blender call"))
        self.before = AsyncMock(side_effect=AssertionError("Unexpected capture"))
        self.workspace = SimpleNamespace(root=Path("fixture"), read_only=False)
        self.options = dict(blender_bridge=SimpleNamespace(send_command=self.send),
                            blender_error_type=BlenderBridgeError, before_call=self.before)
        self.addCleanup(self.send.assert_not_called)
        self.addCleanup(self.before.assert_not_called)

    async def test_aliases_raw_and_legacy_positional_arguments_fail_before_policy_or_dispatch(self):
        calls = (
            ("blender.clear_scene()", "scope_required"),
            ("blender_clear_scene(True, False, True, 5.0)", "scope_required"),
            ("blender.command('clear_scene')", "scope_required"),
            ("blender_command('  CLEAR_SCENE ', {'confirm_global': True})", "scope_required"),
            ("blender.clear_scene(scope='collection', collection='Generated')", "unsupported"),
            ("blender_clear_scene(scope='file', confirm_global=True, mode='apply')", "unsupported"),
            ("blender.command('clear_scene', {'scope':'collection'})", "unsupported"),
            ("blender_command('blender_clear_scene', {'scope':'file'})", "unsupported"),
        )
        for options in ({}, {"read_only": True}, {"dry_run": True}):
            for call, code in calls:
                with self.subTest(call=call, options=options), self.assertRaises(SandboxError) as ctx:
                    await run_code(self.workspace, call, **self.options, **options)
                self.assertEqual(ctx.exception.code, code)
                self.assertFalse(ctx.exception.dispatched)
                self.assertIn(code, str(ctx.exception))

    async def test_legacy_script_cannot_continue_after_implicit_clear(self):
        script = "try:\n    blender_clear_scene()\nexcept Exception:\n    pass\nblender.ping()"
        with self.assertRaisesRegex(SandboxError, "scope_required"):
            await run_code(self.workspace, script, **self.options)

    async def test_registry_and_dynamic_proxy_do_not_trigger_a_probe_or_fallback(self):
        from diagnostics import ProjectRegistry

        class Proxy:
            address = "unused"

            def __getattr__(self, name):
                raise AssertionError(f"Unexpected dynamic hook: {name}")

        registry = ProjectRegistry((self.workspace, SimpleNamespace(root=Path("second"), read_only=True)))
        opts = {**self.options, "registry": registry, "blender_bridge": Proxy()}
        for call in ("blender.command('clear_scene')", "blender.clear_scene()", "blender_clear_scene()"):
            with self.subTest(call=call), self.assertRaisesRegex(SandboxError, "scope_required"):
                await run_code(None, call, **opts)

    async def test_alias_help_preserves_old_positions_and_exposes_only_safe_defaults(self):
        script = "result = [api_help('blender',name='blender_clear_scene'),api_help('blender',name='clear_scene')]"
        alias, named = (await run_code(self.workspace, script, **self.options))["result"]
        self.assertEqual(alias, named)
        self.assertEqual(named["items"][0]["signature"],
                         "blender.clear_scene(keep_cameras=False, keep_lights=False, purge_orphans=False, "
                         "timeout=None, *, scope=None, collection=None, mode='plan', if_match=None, confirm_global=False)")

    async def test_v1_reports_definite_refusal_and_no_effect(self):
        from mcp.server.fastmcp.exceptions import ToolError
        import outcomes

        async def adapter(script):
            try:
                return await run_code(self.workspace, script, **self.options)
            except SandboxError as exc:
                raise ToolError(str(exc)) from exc

        for script, reason in (("blender.clear_scene()", "SCOPE_REQUIRED"),
                               ("blender_command('clear_scene', {'scope':'file'})", "UNSUPPORTED")):
            result = await outcomes.invoke(adapter, (script,), {}, version=1, limit=64_000)
            self.assertTrue(result.isError)
            outcome = result.structuredContent["outcome"]
            self.assertEqual((outcome["status"], outcome["effect"]), ("failed", "none"))
            self.assertEqual(outcome["issues"][0]["code"], "BLENDER_CLEAR_SCENE_" + reason)
            self.assertFalse(outcome["issues"][0]["dispatched"])


if __name__ == "__main__":
    unittest.main()
