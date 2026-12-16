"""B04: synthetic RNA metadata only, without Blender, sockets or executable snippets."""
import json
from statistics import median
import unittest
from unittest.mock import AsyncMock

from blender_bridge import BlenderBridge, BpyLookupProjection


TYPE = "bpy.types.Mesh"
OP = "bpy.ops.mesh.primitive_cube_add"
MESH = {
    "properties": [{"identifier": "vertices", "name": "Vertices", "type": "COLLECTION", "readonly": True}],
    "functions": [{"identifier": "calc_loop_triangles", "description": "Refresh triangles.",
                   "parameters": [], "unrequested": "not projected"}],
}
OPERATOR = {
    "kind": "operator", "parameters": {"size": {"description": "Edge length", "type": "FLOAT", "default": 2.0}},
    "properties": [{"name": "not_an_operator_parameter"}],
}


class RNAProjectionTests(unittest.TestCase):
    def test_legacy_payload_not_rewrapped_or_filtered(self):
        for data in (MESH, OPERATOR, {"query": "primitive_cube", "matches": [OP]}, {"old": True}):
            self.assertIs(BpyLookupProjection("legacy").project(data), data)

    def test_exact_type_member_with_identifier_and_requested_fields(self):
        projection = BpyLookupProjection(TYPE, member="calc_loop_triangles",
                                         fields=["description", "parameters"], limit=1)
        self.assertEqual(projection.project(MESH), {
            "kind": "type", "query": TYPE, "matched": 1, "truncated": False, "missing_fields": [],
            "items": [{"kind": "function", "name": "calc_loop_triangles",
                       "description": "Refresh triangles.", "parameters": []}],
        })
        self.assertIn("unrequested", MESH["functions"][0])

    def test_properties_and_functions_distinct_with_missing_metadata(self):
        reply = BpyLookupProjection(TYPE, fields=["type", "type", "description"]).project(MESH)
        self.assertEqual(reply["matched"], 2)
        self.assertEqual(reply["missing_fields"], ["type", "description"])
        self.assertEqual(reply["items"][0], {"kind": "property", "name": "vertices", "type": "COLLECTION"})
        self.assertEqual(reply["items"][1]["kind"], "function")
        self.assertNotIn("type", reply["items"][1])
        self.assertNotIn("readonly", reply["items"][0])

    def test_operator_parameters_do_not_include_type_properties(self):
        reply = BpyLookupProjection(OP, fields=["default", "type"]).project(OPERATOR)
        self.assertEqual(reply["kind"], "operator")
        self.assertEqual(reply["matched"], 1)
        self.assertEqual(reply["items"], [{"kind": "parameter", "name": "size", "default": 2.0, "type": "FLOAT"}])

    def test_limit_counts_before_clipping_and_empty_fields_are_name_only(self):
        reply = BpyLookupProjection(TYPE, fields=[], limit=1).project(MESH)
        self.assertTrue(reply["truncated"])
        self.assertEqual(reply["matched"], 2)
        self.assertEqual(reply["items"], [{"kind": "property", "name": "vertices"}])
        search = BpyLookupProjection("primitive_cube", limit=1).project({"matches": [OP]})
        self.assertEqual(search["kind"], "search")
        self.assertEqual(search["items"], [{"kind": "match", "name": OP}])

    def test_unknown_member_bounded_hints_only_from_returned_names(self):
        names = ["vertices", "vertices_a", "vertices_b", "vertices_c", "vertices_d"]
        result = BpyLookupProjection(TYPE, member="vertice").project({"properties": names})
        self.assertEqual(result["items"], [])
        self.assertEqual(result["matched"], 0)
        self.assertEqual(result["reason_code"], "unknown_member")
        self.assertIn("vertices", result["suggestions"])
        self.assertLessEqual(len(result["suggestions"]), 3)
        self.assertTrue(set(result["suggestions"]).issubset(names))

    def test_unrecognized_or_incomplete_source_cannot_prove_absence(self):
        for payload in ({"old": []}, {"properties": 5}, {"properties": [{}]}, {**MESH, "has_more": True},
                        {**MESH, "status": "timeout"}, {**MESH, "functions_count": 40},
                        {"properties": ["co"] * 4097}):
            result = BpyLookupProjection(TYPE, member="unseen").project(payload)
            self.assertTrue(result["truncated"])
            self.assertNotEqual(result["reason_code"], "unknown_member")
        hit = BpyLookupProjection(TYPE, member="vertices").project({**MESH, "partial": True})
        self.assertTrue(hit["truncated"])
        self.assertEqual(hit["matched"], 1)

    def test_missing_sections_and_page_counts_do_not_prove_absence(self):
        for payload in ({"properties": [], "functions_count": 34},
                        {"properties": [], "functions_truncated": True},
                        {"matches": [], "total": 5}):
            with self.subTest(payload=payload):
                report = BpyLookupProjection(TYPE, member="calc_loop_triangles").project(payload)
                self.assertEqual(report["reason_code"], "upstream_incomplete")
                self.assertTrue(report["truncated"])
                self.assertEqual(report["items"], [])
                self.assertNotIn("suggestions", report)

    def test_wrapped_pages_and_error_receipts_are_not_members(self):
        for payload in ({"properties": {"items": [{"identifier": "vertices"}], "count": 5}},
                        {"properties": [{"identifier": "p", "error": "missing"}]},
                        {"success": False, "properties": [{"identifier": "p"}]},
                        {"status": "Failed", "properties": [{"identifier": "p"}]}):
            with self.subTest(payload=payload):
                report = BpyLookupProjection(TYPE, limit=8).project(payload)
                self.assertEqual(report["matched"], 0)
                self.assertEqual(report["items"], [])
                self.assertTrue(report["truncated"])
                self.assertIs(BpyLookupProjection(TYPE).project(payload), payload)

    def test_requested_fields_do_not_echo_unrecognized_nested_data(self):
        row = {"identifier": "f", "description": {"hidden": "REDACT"},
               "parameters": [{"name": "x", "type": "INT", "hidden": "REDACT"}],
               "returns": [{"identifier": "ok", "type": "BOOL", "nested": {"hidden": "REDACT"}}],
               "default": ["safe", {"hidden": "REDACT"}]}
        data = {"functions": [row]}
        report = BpyLookupProjection(TYPE, member="f", fields=["description", "parameters", "returns", "default"]).project(data)
        self.assertNotIn("REDACT", json.dumps(report))
        self.assertTrue(report["truncated"])
        self.assertEqual(report["missing_fields"], ["description", "default"])
        self.assertEqual(report["items"][0]["parameters"], [{"name": "x", "type": "INT"}])
        self.assertEqual(report["items"][0]["returns"], [{"identifier": "ok", "type": "BOOL"}])
        self.assertIs(BpyLookupProjection(TYPE).project(data), data)
        self.assertEqual(row["parameters"][0]["hidden"], "REDACT")

    def test_budget_clips_nested_fields_but_preserves_identifier(self):
        rows = {"functions": [{"name": "heavy", "description": "\U0001f331" * 5000,
                               "parameters": [{"name": "long"}] * 800, "return_type": "BOOL"}]}
        report = BpyLookupProjection(TYPE, member="heavy").project(rows)
        self.assertTrue(report["truncated"])
        self.assertEqual(report["items"], [{"name": "heavy", "kind": "function", "return_type": "BOOL"}])
        self.assertLessEqual(len(json.dumps(report)), 4096)
        many = {"properties": [{"name": "p" + str(n), "description": "abc" * 100} for n in range(32)]}
        result = BpyLookupProjection(TYPE, limit=32).project(many)
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(json.dumps(result)), 4096)

    def test_synthetic_mesh_text_reduction_is_not_a_wire_saving(self):
        # Match the audit cardinalities, not the contents of any user's scene.
        props = [{"identifier": f"p{i}", "type": "FLOAT", "description": "Property"} for i in range(71)]
        funcs = [{"identifier": f"f{i}", "parameters": [], "description": "Function"} for i in range(34)]
        data = {"properties": props, "functions": funcs}
        sizes = []
        for row in props + funcs:
            selected = BpyLookupProjection(TYPE, member=row["identifier"]).project(data)
            self.assertEqual(selected["matched"], 1)
            sizes.append(len(json.dumps(selected)))
        self.assertLessEqual(median(sizes), len(json.dumps(data)) * 0.30)


class RNABridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_query_on_wire_and_legacy_timeout_preserved(self):
        bridge = BlenderBridge()
        bridge.send_command = AsyncMock(return_value=MESH)
        reply = await bridge.bpy_api_lookup("  " + TYPE + " ", member="vertices", fields=["type"], limit=1, timeout=3)
        self.assertEqual(reply["items"][0]["type"], "COLLECTION")
        bridge.send_command.assert_awaited_once_with("bpy_api_lookup", {"query": TYPE}, timeout=3)
        self.assertIs(await bridge.bpy_api_lookup(TYPE), MESH)
        self.assertEqual(bridge.send_command.await_count, 2)

    async def test_invalid_selectors_rejected_without_rpc(self):
        bridge = BlenderBridge()
        bridge.send_command = AsyncMock()
        with self.assertRaisesRegex(ValueError, "invalid_field"):
            await bridge.bpy_api_lookup(TYPE, fields=["not_a_field"])
        for bad in ({"member": ""}, {"member": 2}, {"limit": 0}, {"limit": True},
                    {"limit": 33}, {"fields": "type"}, {"fields": [None]}):
            with self.assertRaises((TypeError, ValueError)):
                await bridge.bpy_api_lookup(TYPE, **bad)
        bridge.send_command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
