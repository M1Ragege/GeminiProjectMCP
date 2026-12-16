"""P01: transport-free tests. Synthetic FBX bytes are a sentinel, never an import test."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from blender_bridge import BlenderCapabilities, CAPABILITY_TTL_SECONDS, WorldSnapshotProjection
import model_transfer as transfer
from project_scopes import ProjectScope
from workspace import Workspace


ASSET = "Assets/Models/Lamp.fbx"


class TransferPreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "Assets").mkdir()
        self.ws = Workspace(self.root, scope=ProjectScope(unity_scenes=("Assets/Main.unity",)))
        self.scene = dict(ready=True, sceneHandle=7, scenePath="Assets/Main.unity",
                          assets=(self.root / "Assets").as_posix())
        self.probe = BlenderCapabilities().observe("get_addon_info", {
            "status": "success", "result": {"protocol_version": 14, "commands": ["ping"]}})
        self.observed = self.probe.observe("export_scene", {
            "status": "success", "result": {"exported": True}}).report(["export_scene"])
        self.projection = WorldSnapshotProjection(names=["Lamp"], fields=["name"])
        self.objects = self.projection.project({"objects": [{"name": "Lamp"}]})

    def plan(self, path=ASSET, **changes):
        options = dict(configured=True, writable=True, dry_run=False, capabilities=self.observed,
                       snapshot=self.objects, scene=self.scene)
        options.update(changes)
        return transfer.plan_transfer(self.ws, ["Lamp"], path, **options)

    def test_known_route_no_materialization(self):
        before = list(self.root.rglob("*"))
        result = self.plan(path=ASSET.replace("/", "\\"))
        self.assertEqual(result["route"], "blender.to_unity")
        self.assertEqual(result["asset_path"], ASSET)
        self.assertEqual(result["decision"], "ready")
        self.assertEqual(result["effects"], "none")
        self.assertEqual(result["destination"], "new")
        self.assertNotIn(str(self.root.name), json.dumps(result))
        self.assertEqual(list(self.root.rglob("*")), before)

    def test_no_permission_does_not_even_read_destination(self):
        self.ws = Mock(spec=Workspace)
        for key, value, reason in (("configured", False, "ROUTE_UNAVAILABLE"), ("writable", False, "READ_ONLY"),
                                   ("dry_run", True, "DRY_RUN")):
            result = self.plan(**{key: value})
            self.assertEqual((result["decision"], result["reason_code"]), ("blocked", reason))
            self.assertEqual(result["destination"], "not_checked")
        self.assertEqual(self.ws.mock_calls, [])

    def test_validate_before_inspection(self):
        for path in ("../Lamp.fbx", "Assets/../Lamp.fbx", "Assets/.hidden/file.fbx", "Assets/Lamp.obj"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.plan(path)
        for flag in ("probe", "check_objects", "configured", "writable", "dry_run", "probe_timeout"):
            with self.subTest(flag=flag), self.assertRaises(TypeError):
                self.plan(**{flag: 1})
        with self.assertRaises(ValueError):
            self.plan(profile="future")
        self.assertEqual(self.plan("Assets/NUL.fbx")["decision"], "blocked")

    def test_destination_and_orphan_meta_are_not_overwritten(self):
        target = self.root / ASSET
        target.parent.mkdir()
        meta = Path(str(target) + ".meta")
        meta.write_bytes(b"old GUID")
        self.assertEqual(self.plan()["destination"], "orphan_meta")
        self.assertEqual(self.plan()["decision"], "blocked")
        self.assertFalse(target.exists())
        target.write_bytes(b"original")
        self.assertEqual(self.plan()["destination"], "existing")
        self.assertEqual(meta.read_bytes(), b"old GUID")
        self.assertEqual(target.read_bytes(), b"original")

    def test_excluded_destination_or_meta_never_looks_free(self):
        for excluded in ("Assets/Models", ASSET + ".meta"):
            self.ws.set_scope(ProjectScope(excluded_dirs=(excluded,)))
            self.assertEqual(self.plan()["reason_code"], "DESTINATION_DENIED")

    def test_scene_requires_explicit_matching_observation(self):
        for scene in (None, {}, {"ready": True}, dict(self.scene, sceneHandle=True),
                      dict(self.scene, success=False)):
            with self.subTest(scene=scene):
                self.assertEqual(self.plan(scene=scene)["decision"], "review")
        for change in (dict(ready=False), dict(scenePath="Assets/Other.unity"), dict(scenePath=""),
                       dict(scenePath="Assets/../Main.unity"), dict(assets="Other/Assets")):
            with self.subTest(change=change):
                self.assertEqual(self.plan(scene=dict(self.scene, **change))["decision"], "blocked")
        self.assertEqual(self.plan(expected_scene=dict(self.scene, sceneHandle=6))["reason_code"], "SCENE_CHANGED")

    def test_scene_status_or_incomplete_data_cannot_prove_readiness(self):
        for change in (dict(status="failed"), dict(status="pending"), dict(structured_truncated=True),
                       dict(truncated_reason="output_budget"), dict(result={"success": False}),
                       dict(data={"ready": False}), dict(callSucceeded=False), dict(complete=False)):
            with self.subTest(change=change):
                bad = dict(self.scene, **change)
                self.assertEqual(self.plan(scene=bad)["decision"], "review")
                self.assertNotEqual(self.plan(expected_scene=bad)["decision"], "ready")
        self.assertEqual(self.plan(scene=dict(self.scene, status="success"))["decision"], "ready")

    def test_unknown_or_advertised_is_neither_permission_nor_refusal(self):
        current = self.probe.report(["export_scene"])
        result = self.plan(capabilities=current, check_objects=False)
        self.assertEqual(result["decision"], "review")
        self.assertEqual(result["objects"], "not_checked")
        self.assertEqual(result["export"], {"status": "unknown", "reason_code": "not_advertised"})
        advertised = self.probe.observe("get_addon_info", {"status": "success", "result": {
            "commands": ["export_scene"], "protocol_version": 14}}).report(["export_scene"])
        for change in (dict(capabilities=advertised), dict(capabilities=None), dict(probe=False),
                       dict(capabilities=dict(self.observed, reachable=False)), dict(probe_timeout=True)):
            with self.subTest(change=change):
                self.assertEqual(self.plan(**change)["decision"], "review")
        self.assertEqual(self.plan(probe_timeout=True)["export"]["reason_code"], "PROBE_TIMEOUT")
        unavailable = self.probe.observe("export_scene", {"status": "error", "code": "unknown_command"})
        self.assertEqual(self.plan(capabilities=unavailable.report())["reason_code"], "EXPORT_UNAVAILABLE")

    def test_malformed_or_stale_probe_cannot_authorize_or_block(self):
        for age in (None, True, -1, int(CAPABILITY_TTL_SECONDS * 1000)):
            for status, reason in (("observed_ok", "command_succeeded"), ("unavailable", "unsupported_command")):
                row = dict(status=status, reason_code=reason, age_ms=age)
                report = dict(self.observed, commands={"export_scene": row})
                self.assertEqual(self.plan(capabilities=report)["decision"], "review")

    def test_missing_and_partial_projection_are_distinct(self):
        absent = self.projection.project({"objects": []})
        partial = self.projection.project({"objects": [], "truncated": True})
        self.assertEqual(self.plan(snapshot=absent)["reason_code"], "OBJECTS_MISSING")
        self.assertEqual(self.plan(snapshot=partial)["decision"], "review")
        self.assertEqual(self.plan(snapshot=absent, check_objects=False)["objects"], "not_checked")
        self.assertEqual(self.plan(snapshot=None)["objects"], "unknown")

    def test_scene_change_after_publication_retains_one_sentinel(self):
        target = self.root / ASSET
        target.parent.mkdir()
        target.write_bytes(b"mock only")
        evidence = transfer.placement_evidence({"success": True, "data": {"result": '{"error":"Scene changed"}'}})
        result = transfer.transfer_report(ASSET, exported=True, published=True, **evidence)
        self.assertEqual(result["phase"], "published")
        self.assertIs(result["operation_ok"], False)
        self.assertIsNone(result["placed"])
        self.assertIsNone(result["imported"])
        self.assertEqual(list(target.parent.iterdir()), [target])
        self.assertEqual(target.read_bytes(), b"mock only")


class TransferReportTests(unittest.TestCase):
    def report(self, reply, **options):
        return transfer.transfer_report(ASSET, exported=True, published=True,
                                        **transfer.placement_evidence(reply), **options)

    def test_disconnected_or_invalid_does_not_prove_failure_or_success(self):
        for reply in (None, {}, {"success": True}, {"data": {"result": "{broken"}},
                      {"placed": 1, "created": True}, {"truncated": True, "placed": True, "created": True},
                      {"result": '{"placed":false,"placed":true,"created":true}'},
                      {"data": {"placed": True, "created": True}, "result": {"success": False}},
                      {"status": "pending", "placed": True, "created": True}):
            result = self.report(reply)
            self.assertIsNone(result["operation_ok"])
            self.assertIsNone(result["placed"])
            self.assertIsNone(result["created"])
            self.assertEqual(result["phase"], "published")
            self.assertEqual(result["errors"], ["PLACEMENT_UNKNOWN"])

    def test_inner_failure_cannot_be_hidden_by_outer_success(self):
        for reply in ({"success": True, "data": {"success": False, "result": {"placed": True, "created": True}}},
                      {"data": {"result": '{"success":false,"error":"private","placed":true,"created":true}'}},
                      {"success": True, "data": {"result": {"placed": False}}},
                      {"status": "failed", "placed": True, "created": True}):
            result = self.report(reply)
            self.assertIs(result["operation_ok"], False)
            self.assertNotIn("private", json.dumps(result))
            self.assertEqual(result["phase"], "published")

    def test_negative_or_incomplete_ancestors_override_positive_leaf(self):
        leaf = {"placed": True, "created": True}
        for change in (dict(imported=False), dict(truncated_reason="budget"), dict(structured_truncated=True),
                       dict(status="pending"), dict(callSucceeded=False), dict(complete=False),
                       dict(exported=False), dict(published=False),
                       dict(placed=False), dict(operation_ok=False), dict(truncated="false")):
            for reply in (dict(change, data={"result": leaf}), {"data": dict(change, result=leaf)}):
                with self.subTest(reply=reply):
                    result = self.report(reply)
                    self.assertIsNot(result["operation_ok"], True)
                    self.assertIsNot(result["imported"], True)
                    self.assertIsNot(result["placed"], True)
                    self.assertIsNone(result["created"])
                    self.assertEqual(result["phase"], "published")

    def test_extra_status_envelopes_are_not_placement_receipts(self):
        mixed = {"data": {"data": {"success": False}, "result": {"placed": True, "created": True}}}
        self.assertEqual(self.report(mixed)["phase"], "published")
        for key in ("data", "result", "structured_content", "structuredContent", "content"):
            for extra in (False, {"success": False}, {"imported": False}):
                with self.subTest(key=key, extra=extra):
                    leaf = {"placed": True, "created": True, key: extra}
                    result = self.report({"success": True, "data": {"result": json.dumps(leaf)}})
                    self.assertEqual(result["phase"], "published")
                    self.assertIsNone(result["imported"])
                    self.assertIsNone(result["placed"])
                    self.assertIsNone(result["operation_ok"])

    def test_only_known_fields_count_and_confirmed_import_survives_placement_failure(self):
        leaf = dict(placed=True, created=False, game_data={"result": {"success": False}})
        for reply in (leaf, {"result": leaf}, {"data": leaf}, {"data": {"result": json.dumps(leaf)}}):
            with self.subTest(reply=reply):
                result = self.report(reply)
                self.assertEqual(result["phase"], "placed")
                self.assertIs(result["created"], False)
        partial = self.report({"data": {"result": {"imported": True, "placed": False}}})
        self.assertEqual(partial["phase"], "imported")
        self.assertIs(partial["operation_ok"], False)
        self.assertIs(partial["placed"], False)

    def test_verification_never_follows_from_placement(self):
        for created in (True, False):
            reply = {"success": True, "data": {"result": json.dumps(dict(placed=True, created=created))}}
            for verification, expected in (("not_requested", None), ("incomplete", None),
                                           ("failed", False), ("passed", True)):
                result = self.report(reply, verification=verification)
                self.assertEqual(result["schema_version"], 1)
                self.assertEqual(result["phase"], "verified" if expected else "placed")
                self.assertIs(result["created"], created)
                self.assertIs(result["operation_ok"], True)
                self.assertIs(result["verified"], expected)
                self.assertIs(result["scene_saved"], False)

    def test_partial_stages_and_invalid_evidence(self):
        for kwargs, phase in ((dict(exported=False), "preflight"), (dict(exported=True, published=False), "exported"),
                              (dict(exported=True, published=True, imported=True, placed=False), "imported")):
            result = transfer.transfer_report(ASSET, **kwargs)
            self.assertEqual(result["phase"], phase)
            self.assertIs(result["operation_ok"], False)
        for statuses in (dict(published=True), dict(placed=True), dict(created=True), dict(verification="passed"),
                         dict(operation_ok=True), dict(exported=1), dict(errors=["raw editor detail"])):
            with self.subTest(statuses=statuses), self.assertRaises((TypeError, ValueError)):
                transfer.transfer_report(ASSET, **statuses)


if __name__ == "__main__":
    unittest.main()
