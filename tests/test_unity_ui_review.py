"""Synthetic Canvas data. No editor, user profiles, screenshots or project files."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from project_scopes import ProjectScope
from unity_scene_api import custom_tool_reply
from unity_ui_review import build_ui_api
from workspace import WorkspaceError


SCENE = "Assets/Fixture/UI.unity"
CURRENT = dict(mode="current", scene=SCENE, canvas=87)


def rect(ident=1, **overrides):
    return {**dict(id=ident, anchor_min=[0, 0], anchor_max=[1, 1], pivot=[.5, .5],
                   position=[0, 0], size_delta=[0, 0]), **overrides}


def layout(*rows, scaler=None):
    return dict(render_mode="overlay", scaler=scaler or dict(mode="constant", factor=1), rects=list(rows))


def fake_workspace():
    return SimpleNamespace(root=Path.cwd() / "Synthetic", active_scope=lambda: ProjectScope(unity_scenes=(SCENE,)))


def measurement(request):
    row = rect(active=True, graphic=True, mask=False, parent=0, box=[80, 30, 140, 70],
               tmp=dict(font=6, overflow=True, cut=True))
    return dict(**request, playing=False, screen=[800, 600], safe_area=[10, 0, 790, 600], count=1,
                layout=layout(row, scaler=dict(driver="ScaleWithScreenSize", factor=1.5)))


class Estimate(unittest.TestCase):
    def setUp(self):
        self.review = build_ui_api(resolve=self.fail, readonly=self.fail, call=self.fail, check=lambda: None)["review_ui"]

    def test_defaults_without_editor(self):
        got = self.review(layout(rect()))
        self.assertEqual(got["requested_size"], [[390, 844], [844, 390], [1024, 768], [1920, 1080]])
        self.assertEqual(got["status"], "estimated")
        self.assertEqual(got["counts"], {})
        self.assertIsNone(got["sizes"][0]["safe_area"])
        self.assertIsNone(got["observed_size"])
        self.assertFalse(got["dispatched"] or got["visual_evidence"] or got["frame_ids"])

    def test_nested_anchor_pivot_and_safe_area(self):
        parent = rect(size_delta=[-40, -40])
        child = rect(2, parent=1, anchor_min=[1, 1], pivot=[0, .5], size_delta=[30, 40])
        got = self.review(layout(parent, child), sizes=[dict(size=[200, 100], safe_area=[0, 0, 190, 100])])
        self.assertEqual(got["issues"][0]["box"], [180, 60, 210, 100])
        self.assertEqual(got["counts"], {"outside_screen": 1, "outside_safe_area": 1})

    def test_scaler_log_interpolation_and_readability(self):
        row = rect(tmp=dict(font=8, preferred=[220, 60]))
        for fit, expected in (("expand", 1), ("match", 2), ("shrink", 4)):
            scaler = dict(mode="screen", fit=fit, reference=[100, 100])
            if fit == "match":
                scaler["match"] = .5
            got = self.review(layout(row, scaler=scaler), sizes=[[400, 100]])
            self.assertAlmostEqual(got["sizes"][0]["scale"], expected)
            self.assertEqual("small_text_risk" in got["counts"], expected == 1)
            self.assertEqual("text_fit_risk" in got["counts"], expected > 1)
            self.assertNotIn("tmp_reports_truncation", got["counts"])

    def test_overlap_only_visible_siblings_and_positive_area(self):
        rects = [rect(1, graphic=True), rect(2, parent=1, anchor_max=[.5, 1], graphic=True),
                 rect(3, parent=1, anchor_min=[.5, 0], graphic=True), rect(4, parent=1, active=False),
                 rect(5, parent=4, graphic=True)]
        result = self.review(layout(*rects), sizes=[[600, 200]])
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["sizes"][0]["skipped_inactive"], 2)
        rects[2]["position"] = [-1, 0]
        result = self.review(layout(*rects), sizes=[[600, 200]])
        self.assertEqual(result["issues"], [dict(id=3, other=2, kind="sibling_overlap_risk", size_index=0)])

    def test_layout_driven_axes_and_scroll_viewport(self):
        scroll = dict(axes=[False, True], viewport=2, content=3)
        group = dict(kind="vertical", control=[False, True])
        content = rect(3, parent=2, fitter=["free", "preferred"], size_delta=[0, 25])
        rows = [rect(scroll=scroll), rect(2, parent=1, mask=True, group=group, size_delta=[-50, -50]), content]
        got = self.review(layout(*rows), sizes=[[390, 844]])
        self.assertEqual(got["counts"], {"viewport_clipping_risk": 1, "layout_fitter_conflict_risk": 1})
        scroll["content"] = 999
        scroll["axes"] = [False, False]
        content["fitter"] = ["minimum", "free"]
        got = self.review(layout(*rows), sizes=[[390, 844]])
        self.assertEqual(got["counts"].get("scroll_hierarchy_invalid"), 1)
        self.assertEqual(got["counts"].get("scroll_axes_disabled"), 1)
        self.assertNotIn("layout_fitter_conflict_risk", got["counts"])

    def test_mask_prevents_invisible_intersection(self):
        rows = [rect(mask=True, size_delta=[-300, 0])]
        rows += [rect(i, parent=1, graphic=True, position=[120, 0]) for i in (2, 3)]
        got = self.review(layout(*rows), sizes=[[400, 200]])
        self.assertEqual(got["counts"], {"viewport_clipping_risk": 2})

    def test_bounded_examples_not_bounded_counts(self):
        rows = [rect(i, graphic=True) for i in range(1, 65)]
        got = self.review(layout(*rows), sizes=[[800, 600]], max_issues=2)
        self.assertEqual(len(got["issues"]), 2)
        self.assertEqual(got["issue_count"], 64 * 63 // 2)
        self.assertTrue(got["truncated"])
        with self.assertRaises(ValueError):
            self.review(layout(*rows, rect(65)))

    def test_bad_inputs_do_not_dispatch(self):
        for row in (rect(parent=1), rect(id=True), rect(position=[float("nan"), 0]),
                    rect(rotation=15), rect(box=[0, 0, 10, 10]), rect(active=1),
                    rect(tmp=dict(cut=True, font=10)), rect(tmp=dict(font=float("inf"))),
                    rect(group=dict(kind="grid", control=[True, 1]))):
            with self.assertRaises(ValueError):
                self.review(layout(row))
        for opts in ({"sizes": []}, {"sizes": [[500, 500]]*9}, {"min_text_px": True}, {"capture": True},
                     {"mode": "legacy"}, {"canvas": 2}, {"mode": "current", "canvas": 10},
                     {"sizes": [dict(size=[100, 200], safe_area=[0, 0, 200, 200])]}):
            with self.assertRaises(ValueError):
                self.review(layout(rect()), **opts)


class Current(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.ws = fake_workspace()
        self.readonly = False
        self.change = lambda data: None
        self.checks = 0
        self.stop = None
        self.review = build_ui_api(resolve=lambda project, path: self.ws, readonly=lambda ws: self.readonly,
                                   call=self.call, check=self.check)["review_ui"]

    def call(self, name, args):
        self.assertEqual(name, "execute_custom_tool")
        self.assertEqual(args["tool_name"], "project_files_ui")
        req = json.loads(args["parameters"]["request"])
        self.assertEqual(set(req), {"version", "assets", "scene", "nonce", "canvas"})
        self.assertEqual(req["assets"], (self.ws.root / "Assets").as_posix())
        self.calls.append(req)
        data = measurement(req)
        self.change(data)
        return custom_tool_reply({"structured_content": dict(success=True, data=data)})

    def check(self):
        self.checks += 1
        if self.stop == self.checks:
            from code_mode import SandboxError
            raise SandboxError("cancelled")

    def test_large_canvas_summary_and_validation(self):
        def measure(name, arguments):
            req = json.loads(arguments["parameters"]["request"])
            self.assertEqual(req.pop("limit"), 40)
            self.assertEqual(req.pop("minText"), 12)
            self.assertEqual(req["version"], 2)
            summary = dict(total=4875, inspected=159, skipped=0, nested=5, scaled=144, rotated=156,
                           components={"tmp": 33}, counts={}, issues=0, examples=[], overlapLimited=False)
            data = dict(**req, playing=False, screen=[1280, 720], safe_area=[0, 0, 1280, 720],
                        scaler=dict(driver="ConstantPixelSize", factor=1), summary=summary)
            self.change(data)
            return dict(success=True, data=data)
        review = build_ui_api(resolve=lambda project, path: self.ws, readonly=lambda ws: False,
                              call=measure, check=self.check, extended=True)["review_ui"]
        result = review(**CURRENT)
        self.assertEqual(result["rect_count"], 4875)
        self.assertEqual(result["nested_canvases"], 5)
        self.assertEqual(result["sizes"][0]["skipped_inactive"], 4716)
        self.change = lambda d: d["summary"].update(overlapLimited=True)
        self.assertFalse(review(**CURRENT)["success"])
        for change in (lambda d: d.update(nonce="invalid"),
                       lambda d: d["summary"].update(inspected=5000),
                       lambda d: d["summary"].update(issues=10)):
            self.change = change
            with self.assertRaises(WorkspaceError):
                review(**CURRENT)

    def test_only_observed_geometry_never_pixels_or_requested_size(self):
        got = self.review(**CURRENT, sizes=[[1280, 720]], capture=True)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(got["code"], "RESOLUTION_NOT_CONFIRMED")
        self.assertEqual(got["observed_size"], [800, 600])
        self.assertEqual(got["source"], "editor_metrics")
        self.assertFalse(got["success"] or got["visual_evidence"] or got["frame_ids"])
        self.assertEqual(got["capture_status"], "not_run")
        self.assertEqual(got["restore_status"], "not_needed")
        self.assertIn("auto_resize_game_view=False", got["next_manual_tool"])
        self.assertEqual(got["counts"], {"tmp_reports_truncation": 1, "tmp_reports_overflow": 1, "small_text_risk": 1})

    def test_capture_explicitly_partial_and_never_sent_to_editor(self):
        result = self.review(**CURRENT, capture=True)
        self.assertEqual(result["code"], "UI_CAPTURE_NOT_RUN")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("capture", self.calls[0])

    def test_scope_and_readonly_preflight(self):
        with self.assertRaises(WorkspaceError):
            self.review(mode="current", scene="Assets/Other.unity", canvas=31)
        with self.assertRaises(ValueError):
            self.review(**CURRENT, sizes=[[960, 600], [840, 390]])
        self.readonly = True
        with self.assertRaisesRegex(WorkspaceError, "READ_DISABLED"):
            self.review(**CURRENT)
        self.assertEqual(self.calls, [])

    def test_revocation_and_deadline_not_misreported_as_invalid_layout(self):
        self.change = lambda data: setattr(self, "readonly", True)
        with self.assertRaisesRegex(WorkspaceError, "READ_DISABLED"):
            self.review(**CURRENT)
        self.readonly = False
        self.change = lambda data: None
        self.stop = self.checks + 4
        from code_mode import SandboxError
        with self.assertRaisesRegex(SandboxError, "cancelled"):
            self.review(**CURRENT)

    def test_wrong_receipts_accepted_neither_as_success_nor_estimate(self):
        for change in (dict(count=2), dict(scene="Assets/Other.unity"), dict(canvas=1), dict(version=True),
                       dict(nonce="0"*32), dict(partial=True), dict(assets="wrong"), dict(playing=1),
                       dict(stale=True), dict(truncated=True), dict(restore_status="ok")):
            self.change = lambda data: data.update(change)
            with self.assertRaises(WorkspaceError):
                self.review(**CURRENT)
        self.assertEqual(len(self.calls), 11)
        self.assertEqual(len({req["nonce"] for req in self.calls}), 11)

    def test_bad_embedded_metrics(self):
        for change in (dict(box=[]), dict(success=False), dict(status="error"),
                       dict(tmp=dict(cut=1, font=12, overflow=False)), dict(active=None)):
            self.change = lambda data: data["layout"]["rects"][0].update(change)
            with self.assertRaisesRegex(WorkspaceError, "UI_RESPONSE_INVALID"):
                self.review(**CURRENT)


class Entry(unittest.IsolatedAsyncioTestCase):
    async def test_code_mode_current_and_local_dry_run(self):
        from code_mode import run_code

        calls = []

        async def rpc(name, args, **kwargs):
            self.assertEqual((name, args["tool_name"]), ("execute_custom_tool", "project_files_ui"))
            calls.append(name)
            data = measurement(json.loads(args["parameters"]["request"]))
            return dict(structured_content=dict(success=True, data=data))

        bridge = SimpleNamespace(url="mock://editor", call_tool=rpc)
        ws = fake_workspace()
        reply = await run_code(ws, f"result = unity.review_ui(mode='current',scene='{SCENE}',canvas=87)", bridge=bridge)
        self.assertEqual(reply["result"]["status"], "observed_geometry")
        self.assertEqual(reply["stats"]["unity_calls"], 1)
        for flags in (dict(read_only=True), dict(dry_run=True)):
            estimate = await run_code(ws, f"result = unity.review_ui({layout(rect())!r})", bridge=bridge, **flags)
            self.assertEqual(estimate["result"]["source"], "caller_snapshot")
            self.assertEqual(estimate["stats"]["unity_calls"], 0)
            with self.assertRaisesRegex(WorkspaceError, "READ_DISABLED"):
                await run_code(ws, f"result = unity.review_ui(mode='current',scene='{SCENE}',canvas=87)",
                               bridge=bridge, **flags)
        self.assertEqual(len(calls), 1)

    async def test_contradictory_envelope_does_not_fall_back_or_retry(self):
        from code_mode import run_code

        calls = []

        async def rpc(name, args, **kwargs):
            calls.append(name)
            response = dict(success=True, data=measurement(json.loads(args["parameters"]["request"])))
            return dict(structured_content=response,
                        content=[dict(type="text", text=json.dumps({"success": False}))])

        with self.assertRaisesRegex(WorkspaceError, "UNITY_CUSTOM_RESPONSE_INVALID"):
            await run_code(fake_workspace(), f"result = unity.review_ui(mode='current',scene='{SCENE}',canvas=87)",
                           bridge=SimpleNamespace(url="mock://editor", call_tool=rpc))
        self.assertEqual(calls, ["execute_custom_tool"])
