"""Offline native Blender contracts. Fake wire and empty workspace only; no live editor."""
from contextlib import asynccontextmanager
import hashlib
import json
from pathlib import Path
import unittest

from blender_bridge import (
    BLENDER_SELECTED_MESH_FEATURE,
    BLENDER_SNAPSHOT_FILTER_COMMAND,
    WorldSnapshotProjection,
    blender_write_verdict,
)

if __package__:
    from . import test_upgrade_p01_receipt as p01
else:
    import test_upgrade_p01_receipt as p01


FBX = b"Kaydara FBX Binary  \x00\x1a\x00fixture"
TARGET = "PF_OneCube.fbx"
CUBE = {"name": "Cube", "type": "MESH", "location": [0, 0, 0]}


class ProjectionContractTests(unittest.TestCase):
    def test_echo_limit_missing_unknown_and_legacy_parity(self):
        p = WorldSnapshotProjection(names=["Missing", "Other", "Cube"], fields=["type", "absent"], max_items=1)
        rows = [CUBE, {"name": "Unrequested"}, {"name": "Other", "type": "MESH"}]
        for partial in (False, True):
            native = dict(projection_version=1, query=p.native_arguments(), objects=[{"name": "Cube", "type": "MESH"}],
                          matched=2, seen_names=["Other", "Cube"], source_truncated=partial)
            self.assertEqual(p.from_native(native), p.project({"objects": rows, "objects_truncated": partial}))
            for key, value in (("seen_names", ["Other", "Intruder"]), ("matched", True),
                               ("projection_version", True), ("objects", [CUBE])):
                self.assertIsNone(p.from_native(dict(native, **{key: value})), key)
            self.assertIsNone(p.from_native(dict(native, query=dict(native["query"], max_items=True))))

    def test_strict_export_cannot_accept_legacy_or_wrong_witness(self):
        params = {"filepath": "stage/PF_OneCube.fbx", "format": "fbx", "selection_only": True,
                  "expected_active_mesh": "Cube"}
        legacy = {"path": params["filepath"], "bytes": len(FBX), "selection_only": True, "exported": ["Cube"]}
        native = dict(legacy, selected_mesh_version=1, sha256=hashlib.sha256(FBX).hexdigest())
        verdict = lambda d: blender_write_verdict("export_scene", {"status": "success", "result": d}, params=params)
        self.assertEqual(verdict(native), "applied")
        self.assertEqual(verdict(legacy), "unknown")
        for patch in ({"exported": ["Cube", "Other"]}, {"selected_mesh_version": True},
                      {"sha256": "a" * 63}, {"selection_only": False}, {"path": "other.fbx"}):
            self.assertEqual(verdict(dict(native, **patch)), "unknown", patch)


class NativeBlenderCodeModeTests(unittest.IsolatedAsyncioTestCase):
    setUp = p01.TransferReceiptTests.setUp

    @asynccontextmanager
    async def fixture(self, **settings):
        self.case = p01.TransferReceiptTests()
        self.settings = settings
        self.actions = []
        async with self.case.fixture():
            self.case.writer.write.side_effect = self.respond
            self.case.bridge._reader.read.side_effect = lambda n: self.frame
            yield

    def respond(self, packet):
        request = json.loads(packet)
        cmd, args = request["type"], request["params"]
        self.actions.append(cmd)
        if cmd == "get_addon_info":
            result = {"addon_version": [1, 8], "protocol_version": self.settings.get("protocol", 14),
                      "capabilities": [] if self.settings.get("no_capability") else
                      [BLENDER_SNAPSHOT_FILTER_COMMAND, BLENDER_SELECTED_MESH_FEATURE]}
        elif cmd == BLENDER_SNAPSHOT_FILTER_COMMAND:
            self.assertEqual(args, {"names": ["Cube"], "fields": ["type"], "max_items": 1})
            result = dict(projection_version=1, query=args, objects=[{"name": "Cube", "type": "MESH"}],
                          matched=1, seen_names=["Cube"], source_truncated=False)
            if self.settings.get("bad_projection"):
                result["query"] = dict(args, max_items=3)
        elif cmd == "get_world_state_snapshot":
            self.assertEqual(args, {})
            selected = ["Other"] if self.settings.get("selection_changed") else ["Cube"]
            result = {"objects": [CUBE, {"name": "Other", "notes": "X" * 1000}],
                      "selected": selected, "selected_count": 1, "selected_truncated": False,
                      "objects_truncated": False, "snapshot_source": "native", "object_count": 2}
        elif cmd == "export_scene":
            p = Path(args["filepath"])
            self.assertEqual(p.parent.parent.resolve(), self.case.root)
            self.assertTrue(p.parent.name.startswith(".mcp-fbx-"))
            self.assertEqual(p.name, TARGET)
            self.assertEqual(args, {"filepath": str(p), "selection_only": True, "format": "fbx",
                                    "expected_active_mesh": "Cube", "apply_modifiers": True})
            with p.open("xb") as output:
                output.write(FBX)
            result = {"path": str(p), "bytes": len(FBX), "selection_only": True, "exported": ["Cube"],
                      "selected_mesh_version": 1,
                      "sha256": "b" * 64 if self.settings.get("wrong_hash") else hashlib.sha256(FBX).hexdigest()}
            if self.settings.get("unknown_export"):
                del result["selected_mesh_version"]
        else:
            self.fail(f"Unplanned Blender dispatch: {cmd}")
        self.frame = json.dumps({"status": "success", "result": result}).encode("utf-8")

    async def test_negotiated_projection_matches_legacy_with_less_charged_data(self):
        calls = []
        for settings in ({}, {"no_capability": True}, {"bad_projection": True}):
            async with self.fixture(**settings):
                script = ("blender.addon_info()\n"
                          "result=blender.world_snapshot(names=['Cube'],fields=['type'],max_items=1)")
                reply = await self.case.invoke(script=script, version=None)
                self.assertEqual(reply["result"]["objects"], [{"name": "Cube", "type": "MESH"}])
                self.assertFalse(reply["result"]["truncated"])
                calls.append(reply["stats"]["read_bytes"])
                expected = (["get_world_state_snapshot"] if settings.get("no_capability")
                            else [BLENDER_SNAPSHOT_FILTER_COMMAND, "get_world_state_snapshot"]
                            if settings else [BLENDER_SNAPSHOT_FILTER_COMMAND])
                self.assertEqual(self.actions, ["get_addon_info"] + expected)
        self.assertLess(calls[0], calls[1])

    async def test_unfiltered_snapshot_remains_legacy(self):
        async with self.fixture():
            self.assertEqual((await self.case.invoke(script="blender.addon_info()\nresult=blender.world_snapshot()"))
                             ["result"]["objects"][0], CUBE)
            self.assertEqual(self.actions, ["get_addon_info", "get_world_state_snapshot"])

    def export_script(self, path=TARGET):
        return (f"result=blender.export_selected_mesh_fbx('Cube',{path!r},"
                f"project={self.case.root.name!r})")

    async def test_scoped_export_publishes_exact_fbx_without_any_unity_call(self):
        async with self.fixture():
            result = (await self.case.invoke(script=self.export_script()))["result"]
            self.assertEqual(result, {"path": TARGET, "exported": ["Cube"], "bytes": len(FBX),
                                      "sha256": hashlib.sha256(FBX).hexdigest(), "written": True,
                                      "selection_unchanged": True, "imported": False, "scene_saved": False})
            self.assertEqual(self.actions, ["get_addon_info", "export_scene", "get_world_state_snapshot"])
            self.assertEqual((self.case.root / TARGET).read_bytes(), FBX)
            self.case.move.assert_called_once()
            self.case.parents.assert_not_called()

    async def test_missing_wrong_capability_and_raw_marker_fail_before_export(self):
        for opts in ({"no_capability": True}, {"protocol": 13}):
            async with self.fixture(**opts):
                with self.assertRaises(p01.code_mode.SandboxError):
                    await self.case.invoke(script=self.export_script())
                self.assertEqual(self.actions, ["get_addon_info"])
                self.case.move.assert_not_called()
        async with self.fixture():
            for script in ("result=blender.command('export_scene',{'expected_active_mesh':'Cube'})",
                           self.export_script("Assets/PF_OneCube.fbx")):
                with self.assertRaises(p01.code_mode.SandboxError):
                    await self.case.invoke(script=script)
            self.assertEqual(self.actions, [])
            self.case.move.assert_not_called()

    async def test_assets_nested_workspace_is_refused_before_addon_dispatch(self):
        async with self.fixture():
            self.case.ws = p01.Workspace(self.case.root / "Assets")
            script = f"result=blender.export_selected_mesh_fbx('Cube',{TARGET!r},project='Assets')"
            with self.assertRaisesRegex(p01.code_mode.SandboxError, "outside Unity Assets"):
                await self.case.invoke(script=script)
            self.assertEqual(self.actions, [])
            self.case.move.assert_not_called()

    async def test_lost_promotion_acknowledgement_never_replays_or_removes_output(self):
        async with self.fixture():
            def move_then_lose_ack(source, target):
                type(self.case.ws).move_file(self.case.ws, source, target)
                raise OSError("synthetic lost write acknowledgement")

            self.case.move.side_effect = move_then_lose_ack
            with self.assertRaisesRegex(p01.code_mode.SandboxError, "Inspect the destination"):
                await self.case.invoke(script=self.export_script())
            self.assertEqual(self.actions.count("export_scene"), 1)
            self.assertEqual((self.case.root / TARGET).read_bytes(), FBX)
            self.case.move.assert_called_once()

    async def test_unconfirmed_fbx_stops_no_fallback_publish_or_retry(self):
        for opts in ({"unknown_export": True}, {"selection_changed": True}, {"wrong_hash": True}):
            async with self.fixture(**opts):
                with self.assertRaises(p01.code_mode.SandboxError):
                    await self.case.invoke(script=self.export_script())
                self.assertEqual(self.actions.count("export_scene"), 1)
                self.assertNotIn("execute_code", self.actions)
                self.assertFalse((self.case.root / TARGET).exists())
                self.case.move.assert_not_called()
