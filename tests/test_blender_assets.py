"""Synthetic Blender only. Exercise the fixed program and the real Code Mode dispatch."""
import ast
import copy
import json
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import blender_assets as assets
from blender_bridge import BlenderBridge, BlenderBridgeError
import code_mode
import outcomes


class Matrix:
    translation = (0, 0, 0)

    def __matmul__(self, value):
        return value

    def __iter__(self):
        return iter(((1, 0, 0), (0, 1, 0), (0, 0, 1)))

    def to_3x3(self):
        return self

    def determinant(self):
        return 1.

    def copy(self):
        return Matrix()


class IDs(list):
    def get(self, name):
        return next((o for o in self if o.name == name), None)

    def __getitem__(self, index):
        return self.get(index) if isinstance(index, str) else super().__getitem__(index)

    def link(self, item):
        item.users += 1
        self.append(item)

    def unlink(self, item):
        item.users -= 1
        super().remove(item)

    def remove(self, item, *, do_unlink):
        assert not do_unlink and not item.users
        super().remove(item)


class Collection:
    def __init__(self, name):
        self.name, self.objects, self.children = name, IDs(), IDs()
        self.library = self.override_library = None
        self.users, self.session_uid, self.props = 0, id(self), {}
        self.hide_viewport = self.hide_render = False

    def as_pointer(self):
        return id(self)

    def __setitem__(self, name, value):
        self.props[name] = value

    def get(self, name):
        return self.props.get(name)


class UVs(list):
    @property
    def active(self):
        return self[0] if self else None


def mesh():
    normal = NS(length_squared=1.)
    verts = [(0, 0, 0), (4, 0, 0), (4, 2, 0), (0, 2, 0), (0, 0, 0)]
    return NS(session_uid=33, library=None, override_library=None, animation_data=None, is_editmode=False,
              users=1, shape_keys=None, update=Mock(),
              vertices=[NS(co=co, normal=normal) for co in verts],
              edges=[NS(vertices=(i, (i+1) % 4)) for i in range(4)],
              polygons=[NS(area=8, normal=normal, loop_total=4, loop_start=0, loop_indices=range(4),
                           material_index=0, use_smooth=False)],
              loops=[NS(edge_index=i, vertex_index=i) for i in range(4)],
              uv_layers=UVs([NS(name="UV", uv=[NS(vector=v[:2]) for v in verts[:4]])]))


class Editor:
    """Only this test double is provided to the trusted local constant. No bpy or sockets."""
    def __init__(self):
        self.calls = []
        self.data = NS(filepath="", collections=IDs(), objects=IDs(), meshes=IDs())
        self.data.objects.new = self.new
        self.data.meshes.new_from_object = self.clone
        self.data.collections.new = self.collection
        self.source = self.new("Plate", mesh())
        self.source.data.users = 1
        self.source.modifiers = [NS(type="BEVEL", show_viewport=True, show_render=True)]
        root = Collection("Model")
        root.objects.link(self.source)
        self.source.users_collection = [root]
        self.context = NS(mode="OBJECT", active_object=self.source, window=None,
                          scene=NS(library=None, override_library=None, session_uid=100, frame_current=1,
                                   collection=root, objects=self.data.objects, as_pointer=lambda: 7),
                          view_layer=NS(name="View", as_pointer=lambda: 8, objects=self.data.objects,
                                        update=Mock()), evaluated_depsgraph_get=lambda: object())

    def collection(self, name):
        c = Collection(name)
        self.data.collections.append(c)
        return c

    def new(self, name, data):
        data.users += 1
        mods = IDs()
        obj = NS(name=name, data=data, users=0, type="MESH", mode="OBJECT", library=None,
                 override_library=None, animation_data=None, vertex_groups=[], constraints=[], parent=None,
                 matrix_world=Matrix(), modifiers=mods, select_get=lambda: False, instance_type="NONE",
                 material_slots=[NS(link="DATA", material=NS(session_uid=71))], users_collection=[])
        def modifier(label, kind):
            m = NS(name=label, type=kind, show_viewport=True, show_render=True)
            mods.append(m)
            return m

        def evaluated(dg):
            result = NS(**vars(obj), original=obj, is_evaluated=True)
            if mods and mods[0].type == "DECIMATE" and mods[0].ratio == .5:
                result.data = copy.copy(data)
                p = copy.copy(data.polygons[0])
                p.loop_total, p.loop_indices = 3, range(3)
                result.data.polygons = [p]
            return result

        mods.new = modifier
        obj.evaluated_get = evaluated
        obj.session_uid = id(obj)
        self.data.objects.append(obj)
        return obj

    def clone(self, obj, **kwargs):
        item = copy.deepcopy(obj.data)
        item.users = 0
        item.session_uid = id(item)
        item.copy = lambda: self.clone(NS(data=item))
        self.data.meshes.append(item)
        return item

    def __call__(self, code):
        self.calls.append(code)
        req = request(code)
        lines = []
        ns = {"bpy": self, "print": lines.append}
        # Only execute the statically imported program. No untrusted code from a response.
        program = assets._program(req[1]["op"], req[2])
        exec(compile(program, "<fixed Blender program>", "exec"), ns)
        ns["_main"](*req)
        return {"executed": True, "result": "\n".join(lines)+"\n"}


def request(code):
    program, payload = code.rsplit("\n_main(*json.loads(", 1)
    req = json.loads(ast.literal_eval(payload[:-3]))
    assert program == assets._program(req[1]["op"], req[2]) and payload.endswith("))\n")
    return req


class Assets(unittest.TestCase):
    def setUp(self):
        self.editor = Editor()
        self.api = NS(**assets.build_asset_api(execute_code=self.editor, allow_apply=True))

    def prepare(self):
        plan = self.api.prepare_asset("Plate", "PF_Table")
        return self.api.prepare_asset("Plate", "PF_Table", mode="apply", if_match=plan["if_match"])

    def test_source_and_evaluated_facts_without_edits(self):
        for evaluated in (True, False):
            result = self.api.inspect_mesh(["Plate"], evaluated=evaluated)
            self.assertEqual(result["geometry"], "evaluated_viewport" if evaluated else "source")
            self.assertIs(result["changed"], False)
            row = result["objects"][0]
            self.assertEqual(row["modifiers"], [{"type": "BEVEL", "viewport": True, "render": True}])
            self.assertEqual(row["collections"], ["Model"])
            for key, value in dict(vertices=5, polygons=1, triangles=2, non_manifold_edges=4,
                                   loose_vertices=1, duplicate_vertices=1, uv_layers=1, uv_collapsed=0,
                                   invalid_normals=0, empty_slots=0, unassigned_faces=0,
                                   world_size=[4,2,0], proportions=[1,.5,0]).items():
                self.assertEqual(row["mesh"][key], value, key)
        self.assertEqual(len(self.editor.calls), 2)
        self.assertEqual(len(self.editor.data.objects), 1)
        self.editor.context.view_layer.update.assert_not_called()

    def test_collection_names_only_from_current_scene(self):
        e = self.editor
        local = Collection("Nested")
        e.context.scene.collection.children.link(local)
        local.objects.link(e.source)
        foreign_root, foreign = Collection("SecondSceneRoot"), Collection("OutsideActiveScene")
        foreign_root.children.link(foreign)
        foreign.objects.link(e.source)
        e.source.users_scene = [e.context.scene, NS(collection=foreign_root)]
        e.source.users_collection.extend([local, foreign])
        report = self.api.inspect_mesh(["Plate"])
        self.assertEqual(report["objects"][0]["collections"], ["Model", "Nested"])
        self.assertNotIn("OutsideActiveScene", json.dumps(report))
        self.assertFalse(report["changed"])

    def test_collection_scope_limit_is_unknown_without_losing_mesh_facts(self):
        e = self.editor
        for i in range(256):
            e.context.scene.collection.children.link(Collection(f"Nested{i}"))
        report = self.api.inspect_mesh(["Plate"])
        self.assertIsNone(report["objects"][0]["collections"])
        self.assertEqual(report["objects"][0]["mesh"]["triangles"], 2)
        self.assertEqual(report["status"], "observed")

    def test_diagnostics_and_missing_uv_are_distinct(self):
        m = self.editor.source.data
        m.polygons[0].normal = NS(length_squared=0.)
        m.polygons[0].area = 0.
        self.editor.source.material_slots[0].material = None
        for point in m.uv_layers.active.uv:
            point.vector = (0, 0)
        row = self.api.inspect_mesh(["Plate"])["objects"][0]["mesh"]
        for k in ("invalid_normals", "degenerate_faces", "empty_slots", "unassigned_faces", "uv_collapsed"):
            self.assertEqual(row[k], 1)
        m.uv_layers.active.uv[0].vector = (0, float("nan"))
        self.assertEqual(self.api.inspect_mesh(["Plate"])["objects"][0]["mesh"]["uv_invalid"], 1)
        m.uv_layers.clear()
        self.assertIsNone(self.api.inspect_mesh(["Plate"])["objects"][0]["mesh"]["uv_invalid"])

    def test_shared_edges_and_winding(self):
        m = self.editor.source.data
        m.polygons *= 2
        facts = self.api.inspect_mesh(["Plate"])["objects"][0]["mesh"]
        self.assertEqual(facts["winding_conflicts"], 4)
        self.assertEqual(facts["non_manifold_edges"], 0)
        m.polygons.append(m.polygons[0])
        self.assertEqual(self.api.inspect_mesh(["Plate"])["objects"][0]["mesh"]["multi_face_edges"], 4)

    def test_bounded_refusals_before_mutation(self):
        e = self.editor
        self.assertEqual(self.api.inspect_mesh(["Not here"])["reason"], "missing_or_unsupported_mesh")
        e.context.mode = "EDIT_MESH"
        self.assertEqual(self.api.prepare_asset("Plate", "PF_Target")["reason"], "object_mode_required")
        e.context.mode = "OBJECT"
        e.source.data.vertices[0].co = (0, 0, float("inf"))
        self.assertEqual(self.api.inspect_mesh(["Plate"])["reason"], "nonfinite_geometry")
        e.source.data.vertices *= 12001
        self.assertEqual(self.api.inspect_mesh(["Plate"])["reason"], "mesh_limit")
        self.assertFalse(e.data.collections)

    def test_invalid_arguments_never_dispatch(self):
        for names in ("Plate", [], ["x", "x"], ["\x00"], ["a","b","c","d","e"]):
            with self.assertRaises(ValueError):
                self.api.inspect_mesh(names)
        for kwargs in (dict(collection="ALL"), dict(origin="cursor"), dict(merge_distance=True),
                       dict(merge_distance=float("nan")), dict(triangulate=1), dict(mode="apply"),
                       dict(if_match="a"*64), dict(lod_ratios=[.5, .8]), dict(lod_ratios=[True])):
            with self.assertRaises(ValueError):
                self.api.prepare_asset("Plate", **({"collection":"PF_Target"} | kwargs))
        self.assertFalse(self.editor.calls)

    def test_user_text_survives_as_data_only(self):
        self.editor.source.name = name = "椅子');print('forged') #"
        self.assertEqual(self.api.inspect_mesh([name])["objects"][0]["name"], name)
        tree = ast.parse(self.editor.calls[0])
        self.assertEqual(len(tree.body), len(ast.parse(assets._program("inspect", "inspect")).body)+1)

    def test_unvalidated_apply_not_exposed_in_production(self):
        api = NS(**assets.build_asset_api(execute_code=self.editor))
        plan = api.prepare_asset("Plate", "PF_New")
        self.assertIs(plan["apply_enabled"], False)
        with self.assertRaisesRegex(ValueError, "disabled"):
            api.prepare_asset("Plate", "PF_New", mode="apply", if_match=plan["if_match"])
        with self.assertRaisesRegex(ValueError, "disabled"):
            api.clear_collection("PF_New", ["x"], mode="apply", if_match="a"*64)
        self.assertEqual(len(self.editor.calls), 1)

    def test_plan_binds_context_options_coordinates_and_uv(self):
        def plan():
            return self.api.prepare_asset("Plate", "PF_Table")["if_match"]
        for change in (lambda: setattr(self.editor.context.scene, "session_uid", 12),
                       lambda: setattr(self.editor.source.data.vertices[0], "co", (1, 0, 0)),
                       lambda: setattr(self.editor.source.data.uv_layers[0].uv[0], "vector", (1, 1))):
            token = plan()
            change()
            result = self.api.prepare_asset("Plate", "PF_Table", mode="apply", if_match=token)
            self.assertEqual(result["reason"], "stale_plan")
        self.assertEqual(self.api.prepare_asset("Plate", "PF_Table", origin="center", mode="apply",
                                                if_match=plan())["reason"], "stale_plan")
        self.assertFalse(self.editor.data.collections)

    def test_copy_only_and_reversible_scope(self):
        result = self.prepare()
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["levels"][0]["triangles"], 2)
        self.assertEqual(result["names"], ["PF_Table_LOD0"])
        self.assertIsNot(self.editor.data.objects[1].data, self.editor.source.data)
        self.assertIs(self.editor.context.active_object, self.editor.source)
        coll = self.editor.data.collections[0]
        self.assertEqual(self.api.prepare_asset("Plate", "PF_Table")["reason"], "name_conflict")
        for restore in (False, True):
            plan = self.api.clear_collection(coll.name, result["names"], restore=restore)
            self.assertEqual(coll.hide_render, restore)
            out = self.api.clear_collection(coll.name, result["names"], restore=restore, mode="apply",
                                            if_match=plan["if_match"])
            self.assertEqual(out["hidden"], not restore)
            self.assertEqual(coll.hide_viewport, not restore)
            self.assertEqual(len(self.editor.data.objects), 2)

    def test_plans_and_analysis_do_not_send_mutation_code(self):
        self.api.inspect_mesh(["Plate"])
        plan = self.api.prepare_asset("Plate", "PF_Table")
        self.assertEqual(plan["viewport_mesh"]["triangles"], 2)
        self.api.clear_collection("PF_Table", ["PF_Table_LOD0"])
        for program in self.editor.calls:
            for marker in ("new_from_object(", ".unlink(", ".remove(", ".hide_render =", "bmesh.ops"):
                self.assertNotIn(marker, program)

    def test_shared_source_rejected_before_copy(self):
        self.editor.source.data.users += 1
        result = self.api.prepare_asset("Plate", "PF_Table")
        self.assertEqual(result["reason"], "unsupported_source")
        self.assertFalse(self.editor.data.collections)

    def test_lod_names_and_evaluated_triangle_reduction(self):
        task = dict(name="Plate", collection="PF_Level", lod_ratios=[.5])
        plan = self.api.prepare_asset(**task)
        self.assertEqual(plan["names"], ["PF_Level_LOD0","PF_Level_LOD1"])
        report = self.api.prepare_asset(**task, mode="apply", if_match=plan["if_match"])
        self.assertEqual([row["triangles"] for row in report["levels"]], [2, 1])
        self.assertEqual(self.editor.source.data.polygons[0].loop_total, 4)

    def test_unreduced_lod_rolls_back(self):
        task = dict(name="Plate", collection="PF_Level", lod_ratios=[.9])
        plan = self.api.prepare_asset(**task)
        with self.assertRaisesRegex(RuntimeError, "Unverified preparation"):
            self.api.prepare_asset(**task, mode="apply", if_match=plan["if_match"])
        self.assertFalse(self.editor.context.scene.collection.children)
        self.assertEqual(self.editor.data.objects, [self.editor.source])

    def test_corrections_use_only_new_mesh(self):
        task = dict(name="Plate", collection="PF_Fixed", merge_distance=.001,
                    recalc_normals=True, triangulate=True)
        plan = self.api.prepare_asset(**task)
        bm = NS(verts=[], faces=[], from_mesh=Mock(), to_mesh=Mock(), free=Mock())
        lib = NS(new=Mock(return_value=bm), ops=Mock())
        with patch.dict("sys.modules", {"bmesh":lib}):
            report = self.api.prepare_asset(**task, mode="apply", if_match=plan["if_match"])
        self.assertEqual(report["status"], "applied")
        self.assertIs(bm.to_mesh.call_args.args[0], self.editor.data.objects[1].data)
        self.assertIsNot(bm.to_mesh.call_args.args[0], self.editor.source.data)
        lib.ops.remove_doubles.assert_called_once_with(bm, verts=[], dist=.001)
        lib.ops.recalc_face_normals.assert_called_once_with(bm, faces=[])
        lib.ops.triangulate.assert_called_once_with(bm, faces=[])
        bm.free.assert_called_once()

    def test_wrong_scope_and_linked_or_selected_copies_blocked(self):
        names = self.prepare()["names"]
        c = self.editor.data.collections[0]
        obj = c.objects[0]
        self.assertEqual(self.api.clear_collection(c.name, ["Other"])["reason"], "scope_conflict")
        for owner, field, value in ((c,"users",2), (obj,"users",2), (obj,"library",object()),
                                    (obj.data,"users",2), (obj,"select_get",lambda:True),
                                    (obj,"session_uid",1)):
            with patch.object(owner, field, value):
                self.assertEqual(self.api.clear_collection(c.name, names)["reason"], "scope_conflict")
        c.props.clear()
        self.assertEqual(self.api.clear_collection(c.name, names)["reason"], "scope_conflict")
        self.assertFalse(c.hide_viewport)

    def test_copy_failure_unlinks_only_new_objects_and_propagates(self):
        self.editor.context.view_layer.update.side_effect = RuntimeError("fixture")
        with self.assertRaisesRegex(RuntimeError, "Unverified preparation"):
            self.prepare()
        self.assertEqual(self.editor.data.objects, [self.editor.source])
        self.assertFalse(self.editor.context.scene.collection.children)

    def test_ambiguous_receipts_and_replay_return_unknown(self):
        raw = self.editor
        self.api.inspect_mesh(["Plate"])
        stale = raw(raw.calls[0])
        for data in (stale, None, {"executed":True, "result":"{}"},
                     {"executed": True, "result":'{"x":1,"x":2}'}, {**stale, "pending":True},
                     {**stale, "result":"x"*24001}):
            callback = Mock(return_value=data)
            result = assets.build_asset_api(execute_code=callback)["inspect_mesh"](["Plate"])
            self.assertIsNone(result["changed"])
            self.assertTrue(result["check_before_retry"])
            callback.assert_called_once()

    def test_wrong_inner_report_rejected_even_with_current_nonce(self):
        def corrupt(code):
            wire = self.editor(code)
            body = json.loads(wire["result"])
            body["data"]["objects"][0]["mesh"]["vertices"] = True
            return {**wire,"result":json.dumps(body)}
        self.assertEqual(assets.build_asset_api(execute_code=corrupt)["inspect_mesh"](["Plate"])["status"],
                         "unknown")

    def test_timeout_no_retry(self):
        callback = Mock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            assets.build_asset_api(execute_code=callback)["inspect_mesh"](["Plate"])
        callback.assert_called_once()


class Wire(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for target in ("socket.socket.connect", "socket.getaddrinfo", "asyncio.open_connection", "subprocess.Popen"):
            watch = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(watch.assert_not_called)
        self.enterContext(patch.multiple(code_mode, search_backend_info=dict, csharp_parser_info=dict,
                                        unity_index_backend_info=dict))
        self.editor = Editor()
        self.ws = NS(root=Path("fixture"), read_only=False)
        self.bridge = BlenderBridge()
        self.bridge._get_lock()
        self.bridge._writer = NS(write=Mock(), drain=AsyncMock(), is_closing=lambda:False,
                                 close=Mock(), wait_closed=AsyncMock())
        self.bridge._reader = NS(read=AsyncMock(side_effect=self.response))
        self.addAsyncCleanup(self.bridge.close)

    def response(self, _):
        packet = json.loads(self.bridge._writer.write.call_args.args[0])
        self.assertEqual(packet["type"], "execute_code")
        return json.dumps({"status":"success", "result":self.editor(packet["params"]["code"])}).encode()

    async def invoke(self, expr="blender.inspect_mesh(['Plate'])", **kwargs):
        reply = await outcomes.invoke(code_mode.run_code, (self.ws,"result = "+expr),
                                      dict(blender_bridge=self.bridge, blender_error_type=BlenderBridgeError,
                                           max_blender_calls=1, **kwargs), version=1, limit=64000)
        return reply.structuredContent

    async def test_real_code_mode_receipt_and_no_changes(self):
        response = await self.invoke()
        self.assertEqual(response["outcome"]["effect"], "none")
        self.assertEqual(response["result"]["status"], "observed")
        self.assertEqual(len(self.editor.calls), 1)

    async def test_mutation_hidden_by_default(self):
        with self.assertRaisesRegex(code_mode.SandboxError, "apply disabled"):
            await self.invoke("blender.prepare_asset('Plate','PF_New',mode='apply',if_match='a'*64)")
        self.bridge._writer.write.assert_not_called()

    async def test_no_dispatch_dry_or_read_only(self):
        for flag in ("dry_run","read_only"):
            with self.assertRaisesRegex(code_mode.SandboxError, "inspect_mesh"):
                await self.invoke(**{flag:True})
        self.bridge._writer.write.assert_not_called()
