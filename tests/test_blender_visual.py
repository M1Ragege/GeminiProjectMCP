"""Blender visual diagnostics: only a synthetic mesh, in-memory transport and real PNG frames."""
import ast
import asyncio
import base64
import hashlib
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from mcp.types import ImageContent
from PIL import Image

from blender_bridge import BlenderBridge, BlenderBridgeError
import blender_visual as bv
import code_mode
import outcomes
from visual_review import VisualReview


class Objects(list):
    def get(self, name):
        return next((o for o in self if o.name == name), None)


class Transform:
    def __matmul__(self, p):
        return [p[0]+121., p[1]-420., p[2]+17.]


class Fixture:
    """Evaluate only the imported *constant* against this double. Never execute wire code."""
    def __init__(self):
        self.calls = []
        tri = [(0,1,2),(0,2,3),(4,5,6),(4,6,7),(0,1,5),(0,5,4),
               (3,2,6),(3,6,7),(0,3,7),(0,7,4),(1,2,6),(1,6,5)]
        self.mesh = NS(library=None, override_library=None, animation_data=None, is_editmode=False,
                       shape_keys=None, loops=[None]*36, polygons=[NS(loop_total=3,material_index=i//6)
                                                                 for i in range(len(tri))],
                       loop_triangles=[NS(vertices=t,polygon_index=i) for i,t in enumerate(tri)],
                       vertices=[NS(co=(x,y,z)) for z in (0,3) for x,y in ((0,0),(4,0),(4,1),(0,1))])
        self.obj = NS(name="Box", type="MESH", mode="OBJECT", hide_render=False, modifiers=[],
                      constraints=[], parent=None, instance_type="NONE", library=None, override_library=None,
                      animation_data=None, matrix_world=Transform(), data=self.mesh,
                      material_slots=[NS(material=NS(diffuse_color=[1.,0.,0.,1.])),NS(material=None)],
                      select_get=lambda **_: True, visible_get=lambda **_: True)
        objects = Objects([self.obj])
        objects.active = self.obj
        self.region = NS(view_perspective="PERSP",view_location=[0,1,2],view_rotation=[1,0,0,0],
                         view_distance=3,view_camera_zoom=1,view_camera_offset=[0,0])
        self.camera = NS(as_pointer=lambda:4, matrix_world=[(1,0),(0,1)],
                         data=NS(as_pointer=lambda:5, type="PERSP", lens=35., ortho_scale=1.,
                                 shift_x=0, shift_y=0, clip_start=.1, clip_end=500.))
        space = NS(as_pointer=lambda:6, lens=25, clip_start=.1, clip_end=100,
                   camera=None, shading=NS(type="SOLID"),region_quadviews=[],region_3d=self.region)
        area = NS(type="VIEW_3D",as_pointer=lambda:9, spaces=NS(active=space))
        self.screen = NS(as_pointer=lambda:7,areas=[area])
        self.context = NS(mode="OBJECT",window=NS(as_pointer=lambda:1,screen=self.screen),
                          scene=NS(objects=objects,camera=self.camera,as_pointer=lambda:2,frame_current=1),
                          view_layer=NS(as_pointer=lambda:3,objects=objects))

    def __call__(self, code):
        program, data = code.rsplit("\n_main(*json.loads(",1)
        assert program == bv._PROGRAM and data.endswith("))\n")
        token, name = json.loads(ast.literal_eval(data[:-3]))
        self.calls.append((token, name))
        lines = []
        ns = {"bpy":self, "print":lines.append}
        exec(compile(bv._PROGRAM, "<fixed selected mesh reader>", "exec"), ns)
        ns["_main"](token, name)
        return {"executed":True, "result":"\n".join(lines)+"\n"}


def call(editor, review, check=lambda:None):
    return bv.build_visual_api(execute_code=editor, frame_review=lambda fn:fn(review),
                               check=check)["review_model"]


class Preview(unittest.TestCase):
    def setUp(self):
        self.editor = Fixture()
        self.review = VisualReview(None)
        self.request = call(self.editor, self.review)

    def test_sheet_framed_with_explicit_provenance(self):
        result = self.request("Box")
        self.assertEqual(result["status"], "projected")
        self.assertTrue(result["camera_and_view_unchanged"])
        self.assertEqual(result["source"], "mesh_projection")
        self.assertEqual([r["pose"] for r in result["views"]], list(bv._VIEWS))
        self.assertTrue(all(r["silhouette_pixels"]>0 for r in result["views"]))
        self.assertEqual(result["empty_slots"],1)
        self.assertEqual(result["unassigned_triangles"],6)
        self.assertEqual(result["scene_lighting"],"not_checked")
        self.assertEqual(result["blender_render"],"not_run")
        self.assertNotIn("iVBOR",json.dumps(result))
        self.assertEqual(len(self.editor.calls),1)
        report = self.review.finalize(requested_blocks=self.review._requested_blocks)
        row, = report["frames"]
        self.assertEqual(row["actual_source"],"mesh_projection")
        self.assertEqual(row["observed_size"],[768,512])
        self.assertEqual({v["frame_id"] for v in result["views"]},{row["frame_id"]})
        self.assertEqual(report["evidence"],"complete")
        image, = self.review.image_blocks
        self.assertIsInstance(image,ImageContent)
        raw=base64.b64decode(image.data,validate=True)
        self.assertEqual(hashlib.sha256(raw).hexdigest(),row["sha256"])
        with Image.open(BytesIO(raw)) as img:
            self.assertEqual(img.size,(768,512))
            self.assertEqual(img.getpixel((0,0)),(24,29,39))
            self.assertNotEqual(img.getpixel((128,128)),(24,29,39))
            self.assertEqual(img.getpixel((700,450)),(16,19,24))

    def test_camera_axes_and_centered_auto_fit(self):
        verts = [(0,0,0),(2,1,3)]
        for pose,(sx,sy) in {"front":(1,-1),"side":(1,-1),"back":(-1,-1),"top":(1,-1)}.items():
            a,b = bv._camera(verts,pose,128)
            self.assertGreater((b[0]-a[0])*sx,0)
            self.assertGreater((b[1]-a[1])*sy,0)
            self.assertAlmostEqual(a[0]+b[0],128)
            self.assertAlmostEqual(a[1]+b[1],112)

    def test_depth_not_face_order_and_empty_silhouette(self):
        verts = [[x,y,z] for y in (-1,1) for x,z in ((0,0),(4,0),(2,3))]
        mesh = [verts,[[0,1,2,0],[3,4,5,1]],[[1.,0.,0.,1.],[0.,0.,1.,1.]],False]
        for _ in range(2):
            image,_,_ = bv._draw(mesh,"front",128,lambda:None,200000)
            red, _, blue = image.getpixel((64,56))
            self.assertGreater(red,blue)
            mesh[1].reverse()
        self.assertEqual(bv._draw(mesh,"side",128,lambda:None,200000)[1],0)

    def test_images_are_independent_and_preserve_wire_positions(self):
        result=self.request("Box",mode="images",views=["side","top","back"],size=128)
        first=self.review._requested_blocks[0]
        prior=self.review.register_frame(source="game_view",role="automatic",phase="before")
        report=self.review.finalize(automatic_blocks=[(prior,first[1])],
                                    requested_blocks=self.review._requested_blocks)
        rows={row["frame_id"]:row for row in report["frames"]}
        self.assertEqual([rows[t["frame_id"]]["image_index"] for t in result["views"]],[2,3,4])
        self.assertEqual([rows[t["frame_id"]]["pose"] for t in result["views"]],["side","top","back"])
        self.assertEqual(len(self.review.image_blocks),4)
        self.assertTrue(all("image_index" not in t for t in result["views"]))

    def test_input_is_data_not_source(self):
        name = self.editor.obj.name = "box');print(7);#"
        self.assertEqual(self.request(name,size=128,views=["top"])["status"], "projected")
        self.assertEqual(self.editor.calls[0][1],name)

    def test_reject_invalid_inputs_before_dispatch(self):
        for kwargs in ({"views":[]},{"views":["back","back"]},{"views":"side"},{"views":["camera"]},
                       {"size":True},{"size":8192},{"mode":"live"},{"mode":"render"}):
            with self.assertRaises(ValueError):
                self.request("Box",**kwargs)
        for name in (1, "", " ", "name\n"):
            with self.assertRaises(ValueError):
                self.request(name)
        self.assertEqual(self.editor.calls,[])

    def test_no_v1_no_dispatch(self):
        api = bv.build_visual_api(execute_code=self.editor,frame_review=None,check=lambda:None)
        with self.assertRaisesRegex(ValueError,"outcome_version=1"):
            api["review_model"]("Box")
        self.assertEqual(self.editor.calls,[])

    def test_before_and_after_state_guard_blocks_more_dispatch(self):
        for attr in ("_sealed","restore_failed","restore_conflict","capture_denied"):
            with patch.object(self.review,attr,True),self.assertRaises(ValueError):
                self.request("Box")
        self.assertEqual(self.editor.calls,[])
        self.request("Box",mode="images",size=128,views=["top","front"])
        with self.assertRaises(ValueError):
            self.request("Box",mode="images")
        self.assertEqual(len(self.editor.calls),1)

    def test_refuse_out_of_scope_or_oversized(self):
        for obj,field,value in ((self.editor.obj,"name","different"),(self.editor.obj,"modifiers",[1]),
                                (self.editor.obj,"library",object()),(self.editor.mesh,"is_editmode",True),
                                (self.editor.obj,"visible_get",lambda **k:False),
                                (self.editor.screen,"areas",[]),(self.editor.mesh,"vertices",[0]*513),
                                (self.editor.mesh.vertices[0],"co",[float("nan"),1,2])):
            with self.subTest(field=field),patch.object(obj,field,value):
                self.assertEqual(self.request("Box")["status"],"blocked")
        self.assertFalse(self.review._requested_blocks)

    def test_no_inferred_restoration_if_camera_or_viewport_changes(self):
        for field in ("lens","view_distance","areas"):
            editor=Fixture()
            review=VisualReview(None)
            def disturb(**_):
                if field=="lens":
                    editor.camera.data.lens=60
                elif field=="areas":
                    editor.screen.areas.clear()
                else:
                    editor.region.view_distance=9
                return True
            editor.obj.visible_get=disturb
            request=call(editor,review)
            result=request("Box")
            self.assertEqual(result["status"],"unknown")
            self.assertTrue(result["check_before_retry"])
            self.assertTrue(review.restore_conflict)
            self.assertFalse(review._requested_blocks)
            with self.assertRaises(ValueError):
                request("Box")
            self.assertEqual(len(editor.calls),1)

    def test_invalid_transcripts_and_media_smuggling(self):
        for mutate in (lambda p:p.__setitem__(0,"stale"),lambda p:p.__setitem__(1,"other"),
                       lambda p:p[2].update(image="fake"),lambda p:p[2].update(after=1),
                       lambda p:p[2]["mesh"][0][0].__setitem__(0,float("inf")),
                       lambda p:p[2]["mesh"][1][0].__setitem__(0,True),
                       lambda p:p[2]["mesh"][1][0].__setitem__(0,9999),
                       lambda p:p[2]["mesh"][1][0].__setitem__(3,1)):
            def corrupt(code):
                raw=self.editor(code)
                p=json.loads(raw["result"])
                mutate(p)
                return dict(raw,result=json.dumps(p))
            review=VisualReview(None)
            self.assertEqual(call(corrupt,review)("Box")["status"],"unknown")
            self.assertFalse(review._requested_blocks)

    def test_oversized_duplicate_key_and_contradictory_reply(self):
        for wire in ({"executed":True,"result":'{"a":1,"a":0}'},
                     {"executed":True,"result":"x"*90001},{"executed":True,"result":"[]","error":"bad"}):
            callback=Mock(return_value=wire)
            result=call(callback,VisualReview(None))("Box")
            self.assertTrue(result["check_before_retry"])
            callback.assert_called_once()

    def test_work_budget_no_partial_relabel_or_rerender(self):
        m=self.editor.mesh
        m.loop_triangles=m.loop_triangles*60
        m.polygons=m.polygons*60
        result=self.request("Box")
        self.assertEqual(result["reason"],"projection_limit")
        self.assertFalse(self.review._requested_blocks)
        self.assertEqual(len(self.editor.calls),1)

    def test_deadline_during_projection_no_second_sample(self):
        check=Mock(side_effect=[None,None,None,TimeoutError()])
        with self.assertRaises(TimeoutError):
            call(self.editor,self.review,check)("Box")
        self.assertFalse(self.review._requested_blocks)
        self.assertEqual(len(self.editor.calls),1)

    def test_sandbox_cancellation_is_not_a_projection_refusal(self):
        check=Mock(side_effect=[None,None,None,code_mode.SandboxError("cancelled")])
        with self.assertRaisesRegex(code_mode.SandboxError,"cancelled"):
            call(self.editor,self.review,check)("Box")
        self.assertFalse(self.review._requested_blocks)
        self.assertEqual(len(self.editor.calls),1)

    def test_sealed_during_worker_does_not_publish(self):
        def seal():
            if self.editor.calls:
                self.review._sealed=True
        with self.assertRaisesRegex(ValueError,"publication unavailable"):
            call(self.editor,self.review,seal)("Box",views=["top"],size=128)
        self.assertFalse(self.review._requested_blocks)


class Wire(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for key in ("socket.socket.connect","socket.getaddrinfo","asyncio.open_connection","subprocess.Popen"):
            deny=self.enterContext(patch(key,side_effect=AssertionError(key)))
            self.addCleanup(deny.assert_not_called)
        self.enterContext(patch.multiple(code_mode,search_backend_info=dict,csharp_parser_info=dict,
                                         unity_index_backend_info=dict))
        self.editor=Fixture()
        self.ws=NS(root=Path("fixture"),read_only=False)
        self.bridge=BlenderBridge()
        self.bridge._get_lock()
        self.bridge._writer=NS(write=Mock(),drain=AsyncMock(),is_closing=lambda:False,
                               close=Mock(),wait_closed=AsyncMock())
        self.bridge._reader=NS(read=AsyncMock(side_effect=self.response))
        self.addAsyncCleanup(self.bridge.close)
        self.shot=AsyncMock(side_effect=AssertionError("unexpected scene capture"))
        self.review=VisualReview(asyncio.Lock(),blender_shot=self.shot)

    def response(self,_):
        packet=json.loads(self.bridge._writer.write.call_args.args[0])
        self.assertEqual(packet["type"],"execute_code")
        self.assertEqual(packet["params"].keys(),{"code"})
        return json.dumps({"status":"success","result":self.editor(packet["params"]["code"])}).encode()

    async def invoke(self,**opts):
        expr="result = blender.review_model('Box', mode='images',size=128)"
        return await outcomes.invoke(code_mode.run_code,(self.ws,expr),
            dict(blender_bridge=self.bridge,blender_error_type=BlenderBridgeError,
                 before_call=self.review.before_call,frame_review=self.review,max_blender_calls=1,**opts),
            version=1,limit=64000)

    async def test_native_verified_path_with_v1_images_and_no_scene_capture(self):
        reply=await self.invoke()
        report=await self.review.finalize_bounded()
        self.assertEqual(reply.structuredContent["result"]["status"],"projected")
        self.assertEqual(reply.structuredContent["outcome"]["effect"],"none")
        self.assertEqual([r["image_index"] for r in report["frames"]],[1,2,3,4,5])
        self.assertTrue(all(r["actual_source"]=="mesh_projection" for r in report["frames"]))
        self.assertEqual(len(self.review.image_blocks),5)
        self.shot.assert_not_called()
        self.bridge._writer.write.assert_called_once()

    async def test_read_only_and_dry_run_do_not_consume_frames(self):
        for flag in ("read_only","dry_run"):
            with self.assertRaises(code_mode.SandboxError):
                await self.invoke(**{flag:True})
        self.bridge._writer.write.assert_not_called()
        self.shot.assert_not_called()
        self.assertFalse(self.review.has_frames)
