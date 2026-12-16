"""B01 contract tests. No add-on process, TCP listener, filesystem projects or live editors."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from blender_bridge import (
    CAPABILITY_TTL_SECONDS,
    BlenderBridge,
    BlenderBridgeError,
    BlenderCapabilities,
    WorldSnapshotProjection,
    validate_probe_commands,
)


def success(result):
    return {"status": "success", "result": result}


def manifest(commands=(), *, protocol=14, addon=(1, 8)):
    return success({"protocol_version": protocol, "addon_version": list(addon), "commands": list(commands)})


class CapabilityTests(unittest.TestCase):
    def test_protocol_14_not_listed_is_not_unsupported(self):
        state = BlenderCapabilities(3).observe("get_addon_info", manifest(["get_scene_info"]))
        report = state.report(["get_scene_info", "ping", "export_scene"])
        self.assertEqual((report["configured"], report["reachable"], report["protocol_version"],
                          report["generation"]), (True, True, 14, 3))
        self.assertEqual(report["commands"]["get_scene_info"]["status"], "advertised")
        for cmd in ("ping", "export_scene"):
            self.assertEqual(report["commands"][cmd],
                             {"status": "unknown", "reason_code": "not_advertised", "age_ms": None})
        report["commands"]["ping"]["status"] = "advertised"
        self.assertEqual(state.report()["commands"]["ping"]["status"], "unknown")

    def test_empty_and_malformed_manifests_are_not_refusals(self):
        for info in ({}, {"commands": []}, {"commands": 1}, {"commands": [None, [], 3, ""]}):
            state = BlenderCapabilities().observe("get_addon_info", success(info))
            self.assertEqual(state.report()["commands"]["export_scene"]["status"], "unknown")
        for key in ("available_commands", "supported_commands"):
            state = BlenderCapabilities().observe("get_addon_info", success({key: ["ping"]}))
            self.assertEqual(state.report()["commands"]["ping"]["status"], "advertised")

    def test_protocol_14_capabilities_manifest(self):
        for extra in ({}, {"commands": []}, {"commands": ["get_scene_info"]}):
            info = {"protocol_version": 14, "capabilities": ["ping"], **extra}
            state = BlenderCapabilities().observe("get_addon_info", success(info))
            commands = state.report()["commands"]
            self.assertEqual(commands["ping"]["status"], "advertised")
            self.assertEqual(commands["export_scene"]["status"], "unknown")
            if extra.get("commands"):
                self.assertEqual(commands["get_scene_info"]["status"], "advertised")

    def test_nonfinal_export_with_bytes_is_neither_success_nor_refusal(self):
        for manifest_names, expected in (([], "unknown"), (["export_scene"], "advertised")):
            state = BlenderCapabilities().observe("get_addon_info", manifest(manifest_names))
            for status in ("timeout", "pending", "partial", " TIMEOUT ", "unknown"):
                receipt = success({"status": status, "bytes": 42})
                observed = state.observe("export_scene", receipt)
                self.assertEqual(observed.report()["commands"]["export_scene"]["status"], expected)
            done = state.observe("export_scene", success({"status": "completed", "bytes": 42}))
            self.assertEqual(done.report()["commands"]["export_scene"]["status"], "observed_ok")

    def test_only_confirmation_or_explicit_refusal_is_evidence(self):
        state = BlenderCapabilities().observe("get_addon_info", manifest())
        for event in (
            success({}), success({"success": True}), success({"bytes": True}),
            success({"success": False, "bytes": 2}), success({"exported": False, "bytes": 2}),
            success({"error": "failure", "exported": True}),
            {"status": "error", "message": "Object not found"},
            {"status": "error", "message": "Unknown command type: other"},
            {"status": "error", "message": "Timeout"},
        ):
            observed = state.observe("export_scene", event)
            self.assertEqual(observed.report()["commands"]["export_scene"]["status"], "unknown")
        for refusal in ({"status": "error", "message": "Unknown command type: export_scene"},
                        {"status": "error", "code": "unsupported_command"}):
            denied = state.observe("export_scene", refusal)
            self.assertEqual(denied.report()["commands"]["export_scene"]["status"], "unavailable")
            confirmed = denied.observe("export_scene", success({"exported": True}))
            self.assertEqual(confirmed.report()["commands"]["export_scene"]["status"], "observed_ok")

    def test_ttl_refresh_and_version_change(self):
        clock = Mock()
        with patch("blender_bridge.time", clock):
            clock.monotonic.return_value = 100.0
            state = BlenderCapabilities().observe("ping", success({"pong": True}))
            state = state.observe("get_addon_info", manifest(["get_scene_info"]))
            state = state.observe("export_scene", {"status": "error", "code": "unknown_command"})
            clock.monotonic.return_value = 100.5
            self.assertTrue(state.metadata_fresh)
            self.assertEqual(state.report()["commands"]["ping"]["age_ms"], 500)
            fresh = state.observe("get_addon_info", manifest())
            self.assertEqual(fresh.report()["commands"]["ping"]["status"], "observed_ok")
            self.assertEqual(fresh.report(["get_scene_info"])["commands"]["get_scene_info"]["status"], "unknown")
            for changed in (manifest(protocol=15), manifest(addon=(1, 9))):
                report = state.observe("get_addon_info", changed).report()
                self.assertEqual([v["status"] for v in report["commands"].values()], ["unknown", "unknown"])
            clock.monotonic.return_value = 100.0 + CAPABILITY_TTL_SECONDS
            self.assertFalse(state.metadata_fresh)
            expired = state.report(["get_scene_info", "export_scene", "ping"])
            self.assertTrue(all(v["status"] == "unknown" for v in expired["commands"].values()))

    def test_unverified_metadata_does_not_suggest_a_manifest_was_seen(self):
        state = BlenderCapabilities().observe("ping", success({"pong": True}))
        self.assertFalse(state.metadata_fresh)
        commands = state.report()["commands"]
        self.assertEqual(commands["ping"]["status"], "observed_ok")
        self.assertEqual(commands["export_scene"]["reason_code"], "metadata_unverified")
        state = state.observe("get_addon_info", {"status": "error", "code": "unknown_command"})
        self.assertFalse(state.metadata_fresh)
        self.assertTrue(state.report()["reachable"])
        report = state.report(["get_addon_info", "export_scene"])
        self.assertEqual(report["commands"]["get_addon_info"]["status"], "unavailable")
        self.assertEqual(report["commands"]["export_scene"]["status"], "unknown")

    def test_limits_precede_dispatch(self):
        for bad in ("ping", [""], [False], ["a" * 201], ["ping"] * 129):
            with self.assertRaises((TypeError, ValueError)):
                validate_probe_commands(bad)
        self.assertEqual(validate_probe_commands(["ping", "ping"]), ("ping",))


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bridge = BlenderBridge()
        self.written = []
        self.responses = []
        self.writer = Mock()
        self.writer.is_closing.return_value = False
        self.writer.write.side_effect = lambda payload: self.written.append(json.loads(payload))
        self.writer.drain = AsyncMock()
        self.writer.wait_closed = AsyncMock()
        self.reader = Mock()
        self.reader.read = AsyncMock(side_effect=self._read)
        fake = patch.object(asyncio, "open_connection", return_value=(self.reader, self.writer))
        self.connect = fake.start()
        self.addCleanup(fake.stop)
        self.addAsyncCleanup(self.bridge.close)

    def _read(self, size):
        reply = self.responses.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return b"" if reply is None else json.dumps(reply).encode()

    async def test_local_snapshot_no_probe_or_blind_dispatch(self):
        self.assertFalse(self.bridge.capabilities_snapshot().report()["reachable"])
        self.connect.assert_not_called()
        self.responses.append(manifest(["get_scene_info"]))
        info = await self.bridge.get_addon_info()
        self.assertEqual(info, manifest(["get_scene_info"])["result"])
        for _ in range(2):
            state = self.bridge.capabilities_snapshot()
            self.assertTrue(state.metadata_fresh)
            commands = state.report(["export_scene", "execute_code"])["commands"]
            self.assertEqual([item["status"] for item in commands.values()], ["unknown", "unknown"])
        self.assertEqual(self.written, [{"type": "get_addon_info", "params": {}}])

    async def test_read_retry_clears_positive_and_negative_evidence(self):
        self.responses.extend([success({"pong": True}),
                               {"status": "error", "message": "Unknown command type: get_scene_info"},
                               None, manifest()])
        await self.bridge.ping()
        with self.assertRaises(BlenderBridgeError):
            await self.bridge.get_scene_info()
        before = self.bridge.capabilities_snapshot().report(["ping", "get_scene_info"])
        self.assertEqual([v["status"] for v in before["commands"].values()], ["observed_ok", "unavailable"])
        await self.bridge.get_addon_info()
        after = self.bridge.capabilities_snapshot().report(["ping", "get_scene_info"])
        self.assertEqual(after["generation"], before["generation"] + 1)
        self.assertEqual([v["status"] for v in after["commands"].values()], ["unknown", "unknown"])
        self.assertEqual(self.connect.await_count, 2)

    async def test_timeout_and_close_are_not_refusals(self):
        self.responses.extend([manifest(["ping"]), TimeoutError(), manifest(["ping"])])
        await self.bridge.get_addon_info()
        with self.assertRaises(BlenderBridgeError):
            await self.bridge.ping()
        self.assert_disconnected()
        await self.bridge.get_addon_info()
        await self.bridge.close()
        self.assert_disconnected()

    def assert_disconnected(self):
        state = self.bridge.capabilities_snapshot()
        self.assertFalse(state.metadata_fresh)
        self.assertFalse(state.report()["reachable"])
        self.assertEqual(state.report()["commands"]["ping"]["status"], "unknown")


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.data = {"objects": [{"name": "Lamp", "mesh": {"uv": True}, "other": 1},
                                 {"name": "Cube", "dimensions": [2, 2, 2]}], "object_count": 2}

    def test_legacy_shape_untouched(self):
        for payload in (self.data, {"objects": 2, "selected": ["Cube"]}):
            self.assertIs(WorldSnapshotProjection().project(payload), payload)

    def test_only_requested_fields_and_deduplicated_names(self):
        projection = WorldSnapshotProjection(names=["Lamp", "Lamp", "lamp", "lamp"],
                                             fields=["mesh", "not_present", "mesh"])
        result = projection.project(self.data)
        self.assertEqual(result, {"objects": [{"name": "Lamp", "mesh": {"uv": True}}], "matched": 1,
                                  "missing": ["lamp"], "unknown_names": [], "truncated": False,
                                  "truncated_reason": None})
        self.assertEqual(self.data["objects"][0]["other"], 1)

    def test_local_limit_does_not_hide_matches_from_scan(self):
        result = WorldSnapshotProjection(names=["Lamp", "Cube", "Sky"], fields=[], max_items=1).project(self.data)
        self.assertEqual(result["objects"], [{"name": "Lamp"}])
        self.assertEqual(result["matched"], 2)
        self.assertEqual(result["missing"], ["Sky"])
        self.assertEqual(result["unknown_names"], [])
        self.assertEqual(result["truncated_reason"], "max_items")

    def test_upstream_clipping_never_proves_absence(self):
        names = ["Lamp", "Cube", "Sky"]
        for indicator in ({"truncated": True}, {"object_count": 3}, {"has_more": True}, {"complete": False}):
            for limit, reason in ((None, "upstream"), (1, "upstream_and_max_items")):
                projection = WorldSnapshotProjection(names=names, max_items=limit)
                result = projection.project({**self.data, **indicator})
                self.assertEqual(result["unknown_names"], ["Sky"])
                self.assertEqual(result["missing"], [])
                self.assertEqual(result["matched"], 2)
                self.assertTrue(result["truncated"])
                self.assertEqual(result["truncated_reason"], reason)

    def test_partial_receipts_keep_hits_without_proving_absence(self):
        projection = WorldSnapshotProjection(names=["Lamp", "Sky"], fields=[])
        for indicator in ({"status": "partial"}, {"status": "timeout"}, {"partial": True},
                          {"truncated_reason": "budget"}, {"status": "timeout", "success": False}):
            with self.subTest(indicator=indicator):
                result = projection.project({**self.data, **indicator})
                self.assertEqual(result["objects"], [{"name": "Lamp"}])
                self.assertEqual(result["matched"], 1)
                self.assertEqual(result["missing"], [])
                self.assertEqual(result["unknown_names"], ["Sky"])
                self.assertTrue(result["truncated"])
                self.assertEqual(result["truncated_reason"], "upstream")

    def test_incomplete_and_unknown_shapes(self):
        projection = WorldSnapshotProjection(names=["Missing"])
        for result in (projection.project({"objects": 5}), projection.project({"objects": [None]}),
                       projection.project({"error": "offline"}), projection.incomplete("unreachable"),
                       projection.project({"objects": [], "status": "error"})):
            self.assertTrue(result["truncated"])
            self.assertEqual(result["unknown_names"], ["Missing"])
            self.assertEqual(result["missing"], [])

    def test_invalid_selectors(self):
        for params in ({"names": "Cube"}, {"fields": [False]}, {"max_items": 0}, {"max_items": True},
                       {"names": [""]}, {"fields": ["name"] * 65}, {"max_items": 501}):
            with self.assertRaises((ValueError, TypeError)):
                WorldSnapshotProjection(**params)


if __name__ == "__main__":
    unittest.main()
