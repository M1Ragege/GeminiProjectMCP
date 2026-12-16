"""Mock only Blender data blocks and main-thread context; never import bpy."""
from copy import deepcopy
from types import SimpleNamespace as S
import unittest

from blender_prop_native import apply_prop_mesh, describe_prop_target
from blender_prop_recipe import compile_prop_recipe, verify_prop_receipt

if __package__:
    from .test_blender_prop_recipe import crate
else:
    from test_blender_prop_recipe import crate


class Links(list):
    def link(self, value):
        self.append(value)


class Bank(dict):
    def __init__(self, world, kind, maker):
        super().__init__()
        self.world, self.kind, self.maker = world, kind, maker

    def new(self, name, *args):
        self.world.allocations.append((self.kind, name))
        block = self.maker(name, *args)
        self[name] = block
        return block

    def remove(self, block, *, do_unlink):
        assert do_unlink and self[block.name] is block
        if self.world.fail_remove == self.kind:
            raise RuntimeError("unexpected synthetic cleanup failure")
        for links in self.world.links:
            links[:] = [item for item in links if item is not block]
        del self[block.name]


class Mesh:
    def __init__(self, world, name):
        self.world, self.name = world, name
        self.materials = []

    def from_pydata(self, verts, edges, faces):
        assert edges == []
        if self.world.fail_geometry:
            raise RuntimeError("private mock error")
        self.vertices = [S(co=tuple(v)) for v in verts]
        self.polygons = [S(vertices=tuple(f), material_index=0) for f in faces]
        if self.world.corrupt_geometry:
            old = self.vertices[0].co
            self.vertices[0].co = (old[0] + .1, *old[1:])

    def update(self):
        pass

    def calc_loop_triangles(self):
        self.loop_triangles = range(sum(len(p.vertices) - 2 for p in self.polygons))


class World:
    def __init__(self, *, fail_geometry=False, fail_remove="", corrupt_geometry=False, fail_select=False):
        self.links, self.allocations = [], []
        self.fail_select = fail_select
        self.fail_geometry, self.fail_remove, self.corrupt_geometry = fail_geometry, fail_remove, corrupt_geometry
        self.serial = 0
        self.root = self.linked()
        self.original_collection = self.collection("Existing")
        self.root.link(self.original_collection)
        self.original = self.object("Existing", None)
        self.original_collection.objects.link(self.original)
        self.data = S(objects=Bank(self, "objects", self.object),
                      collections=Bank(self, "collections", self.collection),
                      meshes=Bank(self, "meshes", lambda name: Mesh(self, name)),
                      materials=Bank(self, "materials", self.material))
        self.data.objects[self.original.name] = self.original
        self.data.collections[self.original_collection.name] = self.original_collection
        self.context = S(mode="OBJECT",
                         scene=S(name="Workshop", session_uid=9, collection=S(children=self.root)),
                         view_layer=S(as_pointer=lambda: 20, update=lambda: None, objects=S(active=self.original)),
                         selected_objects=[self.original])

    def next_id(self):
        self.serial += 1
        return self.serial

    def linked(self):
        values = Links()
        self.links.append(values)
        return values

    def collection(self, name):
        return S(name=name, session_uid=self.next_id(), objects=self.linked())

    def object(self, name, mesh):
        obj = S(name=name, session_uid=self.next_id(), data=mesh, location=[0, 0, 0],
                scale=[1, 1, 1], rotation_euler=[0, 0, 0], parent=None, modifiers=[])
        def select(state, *, view_layer):
            assert view_layer is self.context.view_layer
            items = self.context.selected_objects
            items[:] = [item for item in items if item is not obj]
            if state:
                items.append(obj)
                if self.fail_select:
                    raise RuntimeError("mock selection failure after change")
        obj.select_set = select
        return obj

    def material(self, name):
        inputs = {k: S(default_value=None) for k in ("Base Color", "Roughness", "Metallic")}
        return S(name=name, use_nodes=True, diffuse_color=None,
                 node_tree=S(nodes=[S(type="BSDF_PRINCIPLED", inputs=inputs)]))

    def apply(self, plan, **opts):
        args = dict(payload=plan["payload"], if_match=plan["summary"]["if_match"],
                    target=describe_prop_target(self)["target"])
        return apply_prop_mesh(self, **dict(args, **opts))


class TestBlenderPropNative(unittest.TestCase):
    def setUp(self):
        self.plan = compile_prop_recipe(crate())

    def test_compiler_payload_writes_one_verified_mesh_without_changing_selection(self):
        w = World()
        observed = describe_prop_target(w)
        self.assertEqual(observed["scene"], "Workshop")
        self.assertEqual(w.allocations, [])
        result = w.apply(self.plan)
        self.assertTrue(verify_prop_receipt(self.plan, result), result)
        self.assertEqual(list(w.root), [w.original_collection, w.data.collections["PF_Crate"]])
        self.assertEqual(w.context.selected_objects, [w.original])
        self.assertIs(w.context.view_layer.objects.active, w.original)
        self.assertEqual(w.context.mode, "OBJECT")

    def test_stale_confirmation_and_target_never_allocate(self):
        w = World()
        changed = deepcopy(self.plan["payload"])
        changed["vertices"][0][0] += .1
        cases = [dict(if_match="0" * 64), dict(target="0" * 64), dict(payload=changed)]
        for opts in cases:
            with self.subTest(opts=list(opts)):
                result = w.apply(self.plan, **opts)
                self.assertEqual(result["status"], "blocked")
                self.assertFalse(result["changed"])
        self.assertEqual(w.allocations, [])

    def test_collision_keeps_existing_data(self):
        w = World()
        w.data.objects["Crate"] = w.original
        r = w.apply(self.plan)
        self.assertEqual(r["code"], "BLENDER_PROP_NAME_OCCUPIED")
        self.assertIs(w.data.objects["Crate"], w.original)
        self.assertEqual(w.allocations, [])

    def test_failed_or_wrong_geometry_rolls_back_only_owned_blocks(self):
        for w in (World(fail_geometry=True), World(corrupt_geometry=True)):
            r = w.apply(self.plan)
            self.assertEqual(r, dict(status="failed", changed=False, code="BLENDER_PROP_ROLLED_BACK"))
            self.assertEqual(list(w.data.objects), ["Existing"])
            self.assertEqual(list(w.data.collections), ["Existing"])
            self.assertEqual(list(w.data.materials), [])
            self.assertEqual(list(w.root), [w.original_collection])
            self.assertEqual(w.context.selected_objects, [w.original])
            self.assertIs(w.context.view_layer.objects.active, w.original)

    def test_opt_in_selects_only_new_object_from_null_active_and_empty_selection(self):
        plan = compile_prop_recipe(dict(crate(), select_created=True))
        w = World()
        self.assertFalse(describe_prop_target(w)["select_created_available"])
        self.assertEqual(w.apply(plan)["code"], "BLENDER_PROP_SELECTION_NOT_EMPTY")
        self.assertEqual(w.allocations, [])
        w.context.selected_objects = []
        w.context.view_layer.objects.active = None
        self.assertTrue(describe_prop_target(w)["select_created_available"])
        result = w.apply(plan)
        self.assertTrue(verify_prop_receipt(plan, result), result)
        obj = w.data.objects["Crate"]
        self.assertIs(w.context.view_layer.objects.active, obj)
        self.assertEqual(w.context.selected_objects, [obj])

    def test_opt_in_selection_failure_restores_null_active_and_empty_selection(self):
        w = World(fail_select=True)
        w.context.selected_objects = []
        w.context.view_layer.objects.active = None
        r = w.apply(compile_prop_recipe(dict(crate(), select_created=True)))
        self.assertEqual(r["code"], "BLENDER_PROP_ROLLED_BACK")
        self.assertEqual(list(w.data.objects), ["Existing"])
        self.assertIsNone(w.context.view_layer.objects.active)
        self.assertEqual(w.context.selected_objects, [])
        self.assertEqual(list(w.root), [w.original_collection])

    def test_unverified_cleanup_is_unknown_without_retry(self):
        w = World(fail_geometry=True, fail_remove="meshes")
        r = w.apply(self.plan)
        self.assertIsNone(r["changed"])
        self.assertTrue(r["check_before_retry"])
        self.assertEqual(r["status"], "unknown")
        self.assertEqual([a for a in w.allocations if a[0] == "meshes"], [("meshes", "Crate_Mesh")])
