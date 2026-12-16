"""Offline B03 fixtures: the only dependency supplied to the prototype is a mock returning JSON."""
from copy import deepcopy
import json
import unittest
from unittest.mock import Mock, patch

from blender_audit import audit_asset


LAMP = {
    "name": "Lamp", "type": "MESH", "dimensions": [12, 18, 25], "unit": "cm", "visible": False,
    "mesh": {"vertices": 955, "edges": 1600, "polygons": 731}, "materials": ["REDACT"],
    "face_vertices": 5, "triangles": 800, "evaluated_triangles": 999, "modifiers": ["REDACT"],
    "uv": [], "weights": ["REDACT"], "is_manifold": True,
}


def selection(*rows):
    return {"objects": list(rows), "matched": len(rows), "missing": [], "unknown_names": [],
            "truncated": False, "truncated_reason": None}


def unknown(report):
    return {item["check"]: item["reason_code"] for item in report["unknown"]}


class SourceOnlyTests(unittest.TestCase):
    def setUp(self):
        for target in ("socket.socket.connect", "socket.getaddrinfo", "subprocess.Popen", "os.system", "builtins.open"):
            guard = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(guard.assert_not_called)

    def audit(self, data, names=("Lamp",), **options):
        before = deepcopy(data)
        provider = Mock(return_value=data)
        report = audit_asset(names, world_snapshot=provider, **options)
        provider.assert_called_once_with(names=list(dict.fromkeys(names)), max_items=256)
        self.assertEqual(before, data)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["source"], "world_snapshot")
        self.assertIsNone(report["metrics"]["triangles_evaluated"])
        self.assertTrue(report["unknown"])
        self.assertLessEqual(len(report["examples"]), 10)
        coverage = report["coverage"]
        self.assertEqual(coverage["matched"] + coverage["missing"] + coverage["unverified"], coverage["requested"])
        self.assertLessEqual(coverage["scanned"], 256)
        text = json.dumps(report, allow_nan=False)
        self.assertLessEqual(len(text), 8192)
        self.assertNotIn("REDACT", text)
        return report

    def test_invalid_inputs_fail_before_snapshot(self):
        provider = Mock()
        for bad in ({"names": []}, {"names": "Lamp"}, {"names": [""]}, {"names": [None]},
                    {"names": ["x"] * 65}, {"names": ["x" * 201]}, {"names": ["\0"]},
                    {"profile": "guess"}, {"checks": "uv"}, {"checks": []}, {"checks": ["fix"]},
                    {"max_triangles": -1}, {"max_triangles": 0}, {"max_triangles": 1.5}, {"max_triangles": True},
                    {"expected_size": [1, 2]}, {"expected_size": [1, 0, 2]}, {"expected_size": [1, 2, True]},
                    {"expected_size": [1, float("inf"), 2]}, {"expected_size": [1, float("nan"), 2]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                audit_asset(**{"names": ["Lamp"], **bad}, world_snapshot=provider)
        provider.assert_not_called()

    def test_snapshot_exceptions_propagate_without_second_attempt(self):
        for exc in (PermissionError(), TimeoutError(), ValueError("budget")):
            provider = Mock(side_effect=exc)
            with self.assertRaises(type(exc)):
                audit_asset(["Lamp"], world_snapshot=provider)
            provider.assert_called_once()

    def test_named_source_counts_are_not_evaluated_or_material_verification(self):
        report = self.audit(selection(LAMP), names=["Lamp", "Lamp"], max_triangles=1,
                            expected_size=[12, 18, 25], checks=["geometry", "uv", "materials"])
        metrics = report["metrics"]
        self.assertEqual(metrics["polygons"], 731)
        self.assertEqual(metrics["material_slots"], 1)
        self.assertIsNone(metrics["within_triangle_limit"])
        self.assertTrue(metrics["source_size_matches"])
        self.assertEqual(report["examples"][0]["unit"], "cm")
        self.assertFalse(report["examples"][0]["visible"])
        self.assertFalse(report["truncated"])
        for key in ("uv", "triangles_evaluated", "max_triangles", "materials"):
            self.assertEqual(unknown(report)[key], "addon_extension_required")

    def test_ngon_open_mesh_uv_and_animation_hints_are_not_addon_evidence(self):
        data = selection({"name": "Lamp", "type": "MESH", "size_cm": [25, 180, 75],
                          "face_vertices": 5, "evaluated_triangles": 3, "uv": True, "is_manifold": False,
                          "bones": ["REDACT"], "clips": ["REDACT"]})
        report = self.audit(data, profile="unity_rigged")
        self.assertIsNone(report["metrics"]["polygons"])
        self.assertEqual(report["examples"][0]["unit"], "cm")
        for key in ("topology", "uv", "rig", "animation"):
            self.assertEqual(unknown(report)[key], "addon_extension_required")

    def test_zero_is_not_unknown_and_missing_counts_are_never_zero(self):
        zero = self.audit(selection({"name": "Lamp", "polygon_count": 0, "materials": []}))
        self.assertEqual(zero["metrics"]["polygons"], 0)
        self.assertEqual(zero["metrics"]["material_slots"], 0)
        for item in ({}, {"mesh": {"polygons": True}}, {"mesh": {"polygons": -2}},
                     {"mesh": {"polygons": ["REDACT"]}}, {"mesh": {"polygons": 7, "partial": True}},
                     {"polygon_count": 8, "mesh": {"polygons": 7}}):
            result = self.audit(selection({"name": "Lamp", **item}))
            self.assertIsNone(result["metrics"]["polygons"])
            self.assertIsNone(result["metrics"]["material_slots"])

    def test_no_implicit_meters_or_mixed_units(self):
        for update in ({"unit": None}, {"units": "m"}, {"unit": "metric"}, {"dimensions": [2, -1, 7]}):
            result = self.audit(selection({**LAMP, **update}), expected_size=[12, 18, 25])
            self.assertIsNone(result["metrics"]["source_size_matches"])
            self.assertIn("expected_size", unknown(result))
        mismatch = self.audit(selection(LAMP), expected_size=[0.12, 0.18, 0.25])
        self.assertFalse(mismatch["metrics"]["source_size_matches"])

    def test_conflicting_or_invalid_size_sources_are_unknown(self):
        for change in ({"size_cm": [13, 18, 25]}, {"size_cm": [12, float("nan"), 25]},
                       {"size_cm": [12, 18, 25], "dimensions": [float("nan"), 18, 25]},
                       {"size_cm": [12, 18, 25], "dimensions": None},
                       {"size_cm": [12, 18, 25], "units": "m"},
                       {"size_cm": [12, 18, 25], "unit": "m"},
                       {"size_cm": [12, 18, 25], "unit": None},
                       {"size_cm": [12, 18, 25], "unit": float("nan")},
                       {"size_cm": [0, 1.8, 2.5], "unit": "mm", "dimensions": [5e-324, 18, 25]},
                       {"size_cm": [1e308, 1800, 2500], "unit": "m", "dimensions": [1e308, 18, 25]}):
            with self.subTest(change=change):
                report = self.audit(selection({**LAMP, **change}), expected_size=[12, 18, 25])
                self.assertIsNone(report["metrics"]["source_size_matches"])
                self.assertEqual(unknown(report)["expected_size"], "size_or_unit_unverified")
        data = {"name": "Lamp", "size_cm": [12, 18, 25]}
        self.assertTrue(self.audit(selection(data), expected_size=[12, 18, 25])["metrics"]["source_size_matches"])
        for invalid in ({"unit": "m"}, {"unit": "mm", "units": "cm"}, {"units": "guess"}):
            result = self.audit(selection({**data, **invalid}), expected_size=[12, 18, 25])
            self.assertIsNone(result["metrics"]["source_size_matches"])

    def test_rounding_tolerance_is_shared_without_implicit_units(self):
        data = selection({**LAMP, "units": "CENTIMETERS", "size_cm": [12.000003, 18, 25]})
        close = self.audit(data, expected_size=[12, 17.999995, 25])
        self.assertTrue(close["metrics"]["source_size_matches"])
        far = self.audit(data, expected_size=[12, 17.995, 25])
        self.assertFalse(far["metrics"]["source_size_matches"])
        # Auxiliary cm metadata must agree; expected_size stays in the source units.
        metric = selection({**LAMP, "unit": "meters", "dimensions": [.12, .18, .25], "size_cm": [12, 18, 25]})
        self.assertTrue(self.audit(metric, expected_size=[.12, .18, .25])["metrics"]["source_size_matches"])
        self.assertFalse(self.audit(metric, expected_size=[12, 18, 25])["metrics"]["source_size_matches"])

    def test_only_known_blender_type_identifiers_are_disclosed(self):
        for value in ("REDACT", "CUSTOM_OBJECT", [], None, "mesh"):
            report = self.audit(selection({**LAMP, "type": value}))
            self.assertIsNone(report["examples"][0]["type"])
            self.assertEqual(unknown(report)["geometry"], "source_metrics_incomplete")
        for value in ("MESH", "CURVE", "CAMERA", "LIGHT", "ARMATURE", "EMPTY"):
            report = self.audit(selection({**LAMP, "type": value}))
            self.assertEqual(report["examples"][0]["type"], value)

    def test_absence_requires_explicit_consistent_unique_b01_evidence(self):
        data = {**selection(LAMP), "missing": ["Sky"]}
        for row in ({"objects": [LAMP]}, {k: v for k, v in data.items() if k != "missing"},
                    {k: v for k, v in data.items() if k != "truncated"}, {**data, "unknown_names": None},
                    {**data, "missing": ["Sky", "Sky"]}, {**data, "missing": ["Lamp"]},
                    {**data, "missing": [None]}, {**data, "missing": "Sky"}, {**data, "matched": 0},
                    {**data, "matched": True}, {**data, "truncated": None},
                    {**selection(LAMP, {"name": "Other"}), "missing": ["Sky"]},
                    {**selection(LAMP, LAMP), "missing": ["Sky"]}):
            with self.subTest(row=row):
                result = self.audit(row, ["Lamp", "Sky"])
                self.assertEqual(result["coverage"]["missing"], 0)
                self.assertGreaterEqual(result["coverage"]["unverified"], 1)
                self.assertEqual(unknown(result)["selection"], "source_incomplete")
        confirmed = self.audit({**selection(), "missing": ["Sky", "Lamp"]}, ["Lamp", "Sky"])
        self.assertEqual(confirmed["coverage"]["missing"], 2)
        self.assertEqual(confirmed["coverage"]["unverified"], 0)

    def test_no_automatic_children_or_unrequested_objects(self):
        data = selection({**LAMP, "children": ["REDACT"]}, {"name": "REDACT", "polygon_count": 100})
        report = self.audit(data, expected_size=[12, 18, 25])
        self.assertEqual(report["coverage"]["scope"], "named_objects_only")
        self.assertEqual(report["metrics"]["polygons"], 731)
        self.assertEqual(unknown(report)["hierarchy"], "named_objects_only")
        self.assertIsNone(report["metrics"]["source_size_matches"])

    def test_exact_selection_and_incomplete_names(self):
        data = {**selection(LAMP), "missing": ["lamp"]}
        complete = self.audit(data, ["Lamp", "lamp"])
        self.assertEqual(complete["coverage"]["missing"], 1)
        self.assertEqual(complete["coverage"]["unverified"], 0)
        self.assertIsNone(complete["metrics"]["polygons"])
        partial = self.audit({**data, "missing": [], "unknown_names": ["lamp"], "truncated": True},
                             ["Lamp", "lamp"])
        self.assertEqual(partial["coverage"]["unverified"], 1)
        self.assertEqual(partial["coverage"]["missing"], 0)
        self.assertEqual(partial["examples"][0]["polygons"], 731)

    def test_duplicate_names_and_errors_cannot_claim_success(self):
        for data in (None, {"objects": 3}, selection(None), selection(LAMP, LAMP),
                     selection({**LAMP, "error": "REDACT"}), {**selection(LAMP), "success": False},
                     {**selection(LAMP), "isError": True}, {**selection(LAMP), "callSucceeded": False}):
            report = self.audit(data)
            self.assertTrue(report["truncated"])
            self.assertEqual(report["coverage"]["unverified"], 1)
            self.assertEqual(report["examples"], [])
            self.assertIsNone(report["metrics"]["polygons"])

    def test_partial_and_conflicting_envelopes_cannot_prove_totals(self):
        for flags in ({"partial": True}, {"status": "timeout"}, {"complete": False}, {"matched": 9},
                      {"matched": True}, {"truncated_reason": "upstream"}, {"unknown_names": ["Lamp"]},
                      {"missing": ["Lamp"]}, {"structured_truncated": True}):
            report = self.audit({**selection(LAMP), **flags})
            self.assertTrue(report["truncated"])
            self.assertIsNone(report["metrics"]["polygons"])

    def test_object_and_example_caps(self):
        clipped = self.audit(selection(*([{"name": "Other"}] * 256 + [LAMP])))
        self.assertIn("object_limit", clipped["reasons"])
        self.assertEqual(clipped["coverage"]["unverified"], 1)
        names = [f"Part{i}" for i in range(64)]
        report = self.audit(selection(*[{**LAMP, "name": n} for n in names]), names)
        self.assertEqual(report["metrics"]["polygons"], 64 * 731)
        self.assertEqual(report["coverage"]["examples_omitted"], 54)
        self.assertIn("example_limit", report["reasons"])

    def test_unicode_output_budget_keeps_coverage(self):
        names = ["\U0001f331" * 190 + str(i) for i in range(10)]
        report = self.audit(selection(*[{**LAMP, "name": n} for n in names]), names)
        self.assertIn("output_budget", report["reasons"])
        self.assertEqual(report["coverage"]["matched"], 10)
        self.assertGreater(report["coverage"]["examples_omitted"], 0)


if __name__ == "__main__":
    unittest.main()
