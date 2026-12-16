"""Pure static prop tests. No Blender process, project data or file writes."""
import copy
import hashlib
import json
import unittest

from blender_prop_recipe import PropRecipeError, compile_prop_recipe, require_prop_plan, verify_prop_receipt


def crate():
    return {
        "name": "Crate", "collection": "PF_Crate",
        "parts": [
            dict(shape="box", size=[2, 1, .75], center=[0, 0, .375], material="wood"),
            dict(shape="box", size=[.25, 1.08, .5], center=[.5, 0, .6], material="edge"),
        ],
        "materials": {
            "wood": dict(color=[.4, .21, .08], roughness=.7),
            "edge": dict(color=[.1, .1, .11], metallic=.7),
        },
    }


def fake_measured(plan):
    s, p = plan["summary"], plan["payload"]
    return dict(version=1, status="applied", changed=True, geometry_verified=True, content_id=s["if_match"], name=s["name"],
                collection=s["collection"], object_count=1, vertices=s["vertices"], faces=s["faces"],
                triangles=s["triangles"], origin=[0.0, 0.0, 0.0], bounds=copy.deepcopy(s["bounds"]),
                materials=copy.deepcopy(p["materials"]), face_material_counts=s["face_material_counts"][:],
                selected_created=s["select_created"])


class TestBlenderPropRecipe(unittest.TestCase):
    def test_crate_bottom_dimensions_palette_and_budget(self):
        plan = compile_prop_recipe(crate())
        s, p = plan["summary"], plan["payload"]
        self.assertEqual((s["status"], s["effect"], s["changed"]), ("planned", "none", False))
        self.assertEqual(s["destination"], "unverified")
        self.assertEqual(s["dimensions"], [2, 1.08, .85])
        self.assertEqual(s["bounds"], dict(min=[-1, -.54, 0], max=[1, .54, .85]))
        self.assertEqual((s["vertices"], s["faces"], s["triangles"]), (16, 12, 24))
        self.assertEqual(s["materials"], ["edge", "wood"])
        self.assertEqual(s["face_material_counts"], [6, 6])
        self.assertEqual(p["face_materials"], [1] * 6 + [0] * 6)
        self.assertEqual(len(p["vertices"]), s["vertices"])
        self.assertLess(len(json.dumps(p, separators=(",", ":")).encode("ascii")), 32_000)

    def test_primitives_rotation_and_center_pivot(self):
        r = crate()
        r.update(pivot="center", parts=[dict(shape="box", size=[2, 1, .75], rotation_deg=[0, 0, 90], material="wood")])
        r["materials"].pop("edge")
        s = compile_prop_recipe(r)["summary"]
        self.assertEqual(s["dimensions"], [1, 2, .75])
        self.assertEqual(s["bounds"], dict(min=[-.5, -1, -.375], max=[.5, 1, .375]))
        r["parts"] = [dict(shape="cylinder", size=[1, 1, 2], segments=16, material="wood"),
                      dict(shape="cone", size=[1, 1, .5], segments=12, center=[0, 0, 1], material="wood")]
        s = compile_prop_recipe(r)["summary"]
        self.assertEqual((s["vertices"], s["faces"], s["triangles"]), (45, 31, 82))

    def test_content_id_canonical_and_changes_with_mesh_or_material(self):
        plan = compile_prop_recipe(crate())
        changed = crate()
        changed["materials"] = dict(reversed(list(changed["materials"].items())))
        changed["parts"][0]["rotation_deg"] = [0, 0.0, -0.0]
        self.assertEqual(plan, compile_prop_recipe(changed))
        payload = {k: v for k, v in plan["payload"].items() if k != "content_id"}
        expected = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()
        self.assertEqual(plan["summary"]["if_match"], expected)
        require_prop_plan(plan, expected)
        self.assertNotEqual(compile_prop_recipe(dict(crate(), select_created=True))["summary"]["if_match"], expected)
        self.assertFalse(plan["summary"]["select_created"])
        changed["materials"]["wood"]["roughness"] = .3
        different = compile_prop_recipe(changed)
        self.assertNotEqual(different["summary"]["if_match"], expected)
        with self.assertRaisesRegex(PropRecipeError, "hash does not match"):
            require_prop_plan(different, expected)

    def test_rejects_unbounded_or_nontyped_inputs(self):
        for patch in [
            dict(collection="Scene Collection"), dict(name="path/Crate"), dict(pivot="cursor"),
            dict(select_created=1),
            dict(parts=[]), dict(parts=crate()["parts"] * 7),
            dict(parts=[dict(crate()["parts"][0], size=[True, 1, 1])]),
            dict(parts=[dict(crate()["parts"][0], size=[float("nan"), 1, 1])]),
            dict(parts=[dict(crate()["parts"][0], segments=8)]),
            dict(parts=[dict(crate()["parts"][0], material="other")]),
        ]:
            with self.subTest(patch=list(patch)), self.assertRaises(PropRecipeError):
                compile_prop_recipe(dict(crate(), **patch))
        r = crate()
        r["materials"].pop("edge")
        cylinder = dict(shape="cylinder", size=[1, 1, 1], segments=32, material="wood")
        r["parts"] = [cylinder] * 7
        with self.assertRaisesRegex(PropRecipeError, "vertices or 768 triangles"):
            compile_prop_recipe(r)

    def test_native_receipt_requires_identity_and_measured_fields(self):
        p = compile_prop_recipe(crate())
        self.assertTrue(verify_prop_receipt(p, fake_measured(p)))
        for changes in [dict(status="planned"), dict(changed=False), dict(geometry_verified=1), dict(selected_created=True), dict(content_id="0" * 64), dict(name="Crate.001"),
                        dict(collection="PF_Other"), dict(object_count=True), dict(faces=0),
                        dict(origin=[0, 0, .1]), dict(face_material_counts=[12, 0]), dict(materials=[])]:
            with self.subTest(changes=changes):
                self.assertFalse(verify_prop_receipt(p, dict(fake_measured(p), **changes)))
        raw = fake_measured(p)
        raw["bounds"]["min"][0] += .1
        self.assertFalse(verify_prop_receipt(p, raw))
        raw = fake_measured(p)
        raw["materials"][0]["metallic"] = .4
        self.assertFalse(verify_prop_receipt(p, raw))
