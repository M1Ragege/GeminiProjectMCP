"""MCP for Blender 1.8 / protocol 14: native export receipts, no live editors.

The add-on returns exported object names (including children) and echoes the
requested path. Only the established fake P01 transport writes a fixture file.
"""

from contextlib import asynccontextmanager
from itertools import product
import json
import unittest

from blender_bridge import BlenderCapabilities, blender_write_verdict

if __package__:
    from . import test_upgrade_p01_receipt as p01
else:
    import test_upgrade_p01_receipt as p01


def native(path, *, selected=True):
    return {"path": path, "bytes": len(p01.DATA), "selection_only": selected,
            "exported": ["Beacon", "Beacon.Child"]}


def success(data):
    return {"status": "success", "result": data}


def observed(state):
    return state.report(["export_scene"])["commands"]["export_scene"]["status"]


class Protocol14Receipts(unittest.IsolatedAsyncioTestCase):
    # Reuse the same I/O denials without inheriting/discovering the old tests twice.
    setUp = p01.TransferReceiptTests.setUp

    @asynccontextmanager
    async def fixture(self, *, inner=None, outer=None):
        case = p01.TransferReceiptTests()
        async with case.fixture():
            def read(_):
                command = json.loads(case.writer.write.call_args.args[0])
                path = command["params"]["filepath"]
                data = native(path, selected=path != "direct.glb")
                data.update(inner or {})
                return json.dumps({**success(data), **(outer or {})}).encode()
            case.bridge._reader.read.side_effect = read
            yield case

    def test_wire_shape_is_scoped_to_this_export_and_never_mutated(self):
        data = native("fixture.fbx")
        for receipt in (data, {"bytes": 7}, {"exported": True}, {"exported": True, "filepath": "fixture.fbx"}):
            frame = success(receipt)
            before = json.dumps(frame)
            self.assertEqual(blender_write_verdict("export_scene", frame), "applied")
            self.assertEqual(observed(BlenderCapabilities().observe("export_scene", frame)), "observed_ok")
            self.assertEqual(json.dumps(frame), before)
        self.assertEqual(blender_write_verdict("execute_code", success(dict(data, executed=True))), "unknown")
        self.assertEqual(blender_write_verdict("execute_code", success({"executed": True, "result": "ok"})),
                         "applied")

    def test_incomplete_or_malformed_native_proof_is_never_a_positive_observation(self):
        data = native("fixture.fbx")
        bad = [success({k: v for k, v in data.items() if k != missing}) for missing in data]
        for field, values in (
            ("path", (False, "", " ", "p\0", "p" * 1025)),
            ("selection_only", (None, 1, "true")),
            ("bytes", (True, 0, -1, 7.0, "7")),
            ("exported", ([], [None], [" "], ["a", "a"], ["a", False], ["a" * 257],
                          [str(i) for i in range(4097)])),
        ):
            bad.extend(success({**data, field: value}) for value in values)
        for flags in ({"pending": True}, {"partial": True}, {"has_more": True}, {"complete": False},
                      {"truncated": True}, {"error": "bad"}, {"success": False}, {"command": "ping"},
                      {"dispatched": False}, {"hasMore": True}, {"type": "other"}):
            bad.extend((success({**data, **flags}), {**success(data), **flags}))
        for index, frame in enumerate(bad):
            with self.subTest(index=index):
                self.assertEqual(blender_write_verdict("export_scene", frame), "unknown")
                self.assertEqual(observed(BlenderCapabilities().observe("export_scene", frame)), "unknown")

    async def test_direct_export_preserves_list_and_binds_observation_to_requested_path(self):
        for version, match in product((1, None), (True, False)):
            path = "direct.glb" if match else "another.glb"
            async with self.fixture(inner={"path": path}) as case:
                payload = await case.invoke(script="result = blender.export_scene('direct.glb')", version=version)
                self.assertEqual(payload["result"], native(path, selected=False))
                case.writer.write.assert_called_once()
                self.assertEqual(observed(case.bridge.capabilities_snapshot()), "observed_ok" if match else "unknown")
                if version:
                    self.assertEqual(payload["outcome"]["effect"], "applied" if match else "unknown")
                    if not match:
                        self.assertIs(payload["check_before_retry"], True)

    def assert_restoration_withheld(self, result):
        self.assertEqual(result["phase"], "exported")
        self.assertIs(result["exported"], True)
        self.assertEqual(result["errors"], ["EXPORT_RESTORE_UNVERIFIED"])
        for key in ("published", "imported", "placed", "created", "operation_ok"):
            self.assertIsNone(result[key])

    async def test_current_native_receipt_cannot_enable_automatic_transfer(self):
        for report, version in product((True, False), (1, None)):
            async with self.fixture() as case:
                response = await case.invoke(report=report, version=version)
                if report:
                    self.assert_restoration_withheld(response["result"])
                else:
                    self.assertEqual(response["result"], "blocked")
                if version:
                    self.assertEqual(response["next"], "inspect")
                    self.assertIs(response["check_before_retry"], True)
                    self.assertNotEqual(response["outcome"]["effect"], "none")
                    self.assertTrue(any(issue["code"] == "EXPORT_RESTORE_UNVERIFIED" and
                                        issue["retry"] == "inspect_first" for issue in response["outcome"]["issues"]))
                self.assertEqual(case.receipts[0].verdict, "applied")
                self.assertEqual(case.events, ["inspect", "export"])
                case.move.assert_not_called()
                case.parents.assert_not_called()
                self.assertFalse((case.root / p01.ASSET).parent.exists())
                case.writer.write.assert_called_once()

    async def test_legacy_transfer_exception_mentions_possible_effect_and_no_publication(self):
        async with self.fixture() as case:
            with self.assertRaisesRegex(p01.code_mode.WorkspaceError,
                                        "may have changed editor state. Nothing was published to Unity"):
                await case.invoke(script="result = " + p01.TRANSFER + ")", version=None)
            self.assertEqual(case.events, ["inspect", "export"])
            case.move.assert_not_called()
            case.parents.assert_not_called()
            case.writer.write.assert_called_once()

    async def test_foreign_or_uncertain_receipt_cannot_publish_any_staged_file(self):
        for report, version in product((True, False), (1, None)):
            for inner, outer in (
                ({"path": "../Beacon.fbx"}, {}), ({"path": "Beacon.fbx"}, {}),
                ({"exported": ["Another"]}, {}), ({"selection_only": False}, {}),
                ({"bytes": len(p01.DATA) + 1}, {}), ({"exported": []}, {}),
                ({"partial": True}, {}), ({}, {"pending": True}),
            ):
                with self.subTest(report=report, version=version, inner=inner, outer=outer):
                    async with self.fixture(inner=inner, outer=outer) as case:
                        case.assert_stopped(await case.invoke(report=report, version=version), report=report)

    async def test_stale_receipt_after_success_is_not_authority_for_a_second_transfer(self):
        async with self.fixture() as case:
            original_read = case.bridge._reader.read.side_effect
            first = []
            def replay(size):
                if not first:
                    first.append(original_read(size))
                return first[0]
            case.bridge._reader.read.side_effect = replay
            second = p01.TRANSFER.replace("Assets/New/", "Assets/Second/")
            script = ("a = " + p01.TRANSFER + ", report=True)\n"
                      "b = " + second + ", report=True)\nresult = [a, b]")
            ok, blocked = (await case.invoke(script=script, version=None))["result"]
            self.assert_restoration_withheld(ok)
            self.assertEqual(blocked["errors"], ["EXPORT_UNKNOWN"])
            self.assertFalse((case.root / ok["asset_path"]).parent.exists())
            self.assertFalse((case.root / blocked["asset_path"]).parent.exists())
            self.assertEqual(case.writer.write.call_count, 2)
            self.assertNotIn("place", case.events)
            case.move.assert_not_called()
            case.parents.assert_not_called()
