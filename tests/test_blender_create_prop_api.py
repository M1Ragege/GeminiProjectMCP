"""Full host admission + simulated Blender wire and scene, without Blender or sockets."""
import json
from pathlib import Path
import tempfile
import unittest

from blender_bridge import BLENDER_PROP_CREATE_COMMAND as CREATE, BLENDER_PROP_TARGET_COMMAND as TARGET
from blender_bridge import BlenderBridge, BlenderBridgeError
from blender_prop_native import apply_prop_mesh, describe_prop_target
from blender_prop_recipe import compile_prop_recipe
from code_mode import SandboxError, run_code
from workspace import Workspace

if __package__:
    from .test_blender_prop_native import World
    from .test_blender_prop_recipe import crate
else:
    from test_blender_prop_native import World
    from test_blender_prop_recipe import crate


class FakeWire(BlenderBridge):
    def __init__(self, *, old=False, lose_proof=False):
        super().__init__()
        self.old, self.lose_proof = old, lose_proof
        self.calls = []
        self.world = World()
        self.world.context.selected_objects = []
        self.world.context.view_layer.objects.active = None

    async def _ensure_connected_locked(self, connect_timeout):
        return self, self

    def is_closing(self):
        return False

    def write(self, body):
        self.calls.append(json.loads(body))

    async def drain(self):
        pass

    async def _read_response_locked(self, reader, *, deadline):
        call = self.calls[-1]
        kind, p = call["type"], call["params"]
        if kind == "get_addon_info":
            items = ["get_scene_info"] if self.old else [TARGET, CREATE]
            result = dict(protocol_version=14, addon_version=[1, 8], capabilities=items)
        elif kind == TARGET:
            result = describe_prop_target(self.world)
        elif kind == CREATE:
            result = apply_prop_mesh(self.world, **p)
            if self.lose_proof:
                result["geometry_verified"] = False
        else:
            raise AssertionError("unexpected native command")
        return {"status": "success", "result": result}

    @property
    def commands(self):
        return [x["type"] for x in self.calls]


class TestBlenderCreatePropApi(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory(prefix="blend-prop-test-"))
        self.ws = Workspace(Path(temp))
        self.spec = dict(crate(), select_created=True)
        self.sha = compile_prop_recipe(self.spec)["summary"]["if_match"]

    async def evaluate(self, wire, code, **options):
        out = await run_code(self.ws, code, blender_bridge=wire, blender_error_type=BlenderBridgeError, **options)
        return out["result"]

    def apply(self, wire, *, hash_=None):
        target = describe_prop_target(wire.world)["target"]
        return f"blender.create_prop({self.spec!r},mode='apply',if_match={hash_ or self.sha!r},target={target!r})"

    async def test_plan_is_local_and_addressed_help_is_specific(self):
        w = FakeWire(old=True)
        code = (f"p=blender.create_prop({self.spec!r});h=api_help('blender',name='create_prop',detail='contract');"
                "result=[p,h['items'][0]['signature']]")
        p, sig = await self.evaluate(w, code)
        self.assertEqual((p["status"], p["if_match"], type(p["vertices"])), ("planned", self.sha, int))
        self.assertIn("mode='plan'", sig)
        self.assertEqual(w.commands, [])

    async def test_new_host_old_addon_blocks_observation_and_apply(self):
        w = FakeWire(old=True)
        result = await self.evaluate(w, "result=[blender.create_prop(mode='target')," + self.apply(w) + "]")
        self.assertEqual([r["code"] for r in result], ["BLENDER_PROP_COMPANION_UNAVAILABLE"] * 2)
        self.assertTrue(w.commands and set(w.commands) == {"get_addon_info"})
        self.assertEqual(w.world.allocations, [])

    async def test_mock_native_apply_selects_new_object_no_overwrite(self):
        w = FakeWire()
        t = await self.evaluate(w, "result=blender.create_prop(mode='target')")
        self.assertTrue(t["select_created_available"])
        r = await self.evaluate(w, "result=" + self.apply(w))
        self.assertEqual((r["status"], r["geometry_verified"], r["selected_created"]), ("applied", True, True))
        created = w.world.data.objects["Crate"]
        self.assertIs(w.world.context.view_layer.objects.active, created)
        prior = list(w.world.allocations)
        again = await self.evaluate(w, "result=" + self.apply(w))
        self.assertEqual(again["status"], "blocked")
        self.assertEqual(w.world.allocations, prior)
        self.assertIs(w.world.data.objects["Crate"], created)

    async def test_local_stale_plan_dry_run_and_direct_route_fail_closed(self):
        w = FakeWire()
        with self.assertRaisesRegex((SandboxError, ValueError), "hash does not match"):
            await self.evaluate(w, "result=" + self.apply(w, hash_="0" * 64))
        dry = await self.evaluate(w, "result=" + self.apply(w), dry_run=True)
        self.assertEqual(dry["code"], "DRY_RUN_UNSUPPORTED")
        with self.assertRaisesRegex(SandboxError, "typed blender.create_prop"):
            await self.evaluate(w, f"result=blender.command({CREATE!r},{{}})")
        with self.assertRaisesRegex(BlenderBridgeError, "Missing admission"):
            await w.send_command(CREATE, {})
        self.assertEqual(w.commands, [])

    async def test_missing_geometry_proof_does_not_retry_a_dispatched_write(self):
        w = FakeWire(lose_proof=True)
        one = self.apply(w)
        first, second = await self.evaluate(w, f"result=[{one},{one}]")
        self.assertEqual(first["status"], "unknown")
        self.assertTrue(first["check_before_retry"])
        self.assertEqual(second["code"], "BLENDER_PROP_ALREADY_ATTEMPTED")
        self.assertEqual(w.commands.count(CREATE), 1)
        self.assertIn("Crate", w.world.data.objects)
