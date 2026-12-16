"""Synthetic Unity camera/scene receipts only. No editor, launcher, or external files."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from project_scopes import ProjectScope
import unity_visual
from visual_review import VisualReview
from workspace import WorkspaceError

if __package__:
    from .test_mcp_contract import OfflineFixture
    from .test_upgrade_v01_runtime import png, reply
else:
    from test_mcp_contract import OfflineFixture
    from test_upgrade_v01_runtime import png, reply


SCENE = "Assets/TestLab/Review.unity"
CHECK = "unity.review_visual('Box', scene='" + SCENE + "')"
SHOT = ("unity.call_tool('manage_camera', {'action':'screenshot', 'capture_source':'game_view',"
        " 'include_image':True}, include_binary=True)")


def obj(ident=42):
    return {"id": ident, "name": "Box", "path": "Root/Box", "active": True, "activeInHierarchy": True,
            "bounds": {"center": [0, 0, 0], "size": [1, 1, 2]},
            "renderer": {"enabled": True, "hidden": False}, "materials": ["private-material", None],
            "views": [{"position": [3, 0, 0], "blocked": 2}, {"position": [0, 0, 2], "blocked": 0},
                      {"position": [0, 2, 0], "blocked": 0}, {"position": [0, 0, -2], "blocked": 0}]}


def snapshot(gen, rows=None, **changes):
    rows = [obj()] if rows is None else rows
    data = {"version": 1, "scene": SCENE, "playing": False, "rebuilt": True, "generation": gen,
            "results": [{"matched": len(rows), "truncated": len(rows) > 2, "objects": rows[:2]}], **changes}
    return {"success": True, "data": data}


class Visual(unittest.TestCase):
    def setUp(self):
        self.v = VisualReview(None)
        self.ws = SimpleNamespace(root=Path.cwd() / "TestLab", active_scope=lambda: ProjectScope(unity_scenes=(SCENE,)))
        self.calls = []
        self.change = lambda gen: snapshot(gen)
        self.disabled = False
        self.api = self.bind(lambda fn: fn(self.v))

    def bind(self, fn):
        return unity_visual.build_visual_api(resolve=lambda project, path: self.ws, readonly=lambda ws: self.disabled,
                                             check=lambda: None, call=self.rpc, frame_review=fn)["review_visual"]

    def rpc(self, name, args):
        self.assertEqual((name, args["tool_name"]), ("execute_custom_tool", "project_files_scene"))
        query = json.loads(args["parameters"]["request"])
        self.assertEqual(query["scene"], SCENE)
        self.assertEqual(query["assets"], (self.ws.root / "Assets").as_posix())
        self.assertTrue(query["refresh"])
        self.calls.append(query)
        return self.change(len(self.calls))

    def step(self, target="Box", **kwargs):
        return self.api(target, scene=SCENE, **kwargs)

    def add(self, value=None, *, source="game_view", pose=None, facts=None):
        args = dict(action="screenshot", capture_source=source)
        ref = self.v.begin_requested(args, pose)
        self.v.finish_requested(ref, args, pose, value or reply(png("red"), source=source), facts=facts)

    def finish(self):
        data = self.v.finalize(requested_blocks=self.v._requested_blocks)
        return unity_visual.finalize_visual(self.v, data)

    def test_advice_spreads_least_blocked_angles_reports_missing_material_no_capture(self):
        result = self.step()
        self.assertEqual(result["stage"], "baseline")
        self.assertEqual(result["missing_direct_material_slots"], [1])
        self.assertEqual(result["blocked_rays_of_three"], [0, 0, 0])
        self.assertEqual(result["suggested_poses"][1]["view_position"], [0, 0, -2])
        self.assertNotIn("private-material", json.dumps(result))
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.v.has_frames)

    def test_no_bound_is_not_no_occlusion(self):
        self.change = lambda n: snapshot(n, [dict(obj(), bounds=None, renderer=None, materials=[], views=[])])
        r = self.step()
        self.assertFalse(r["suggested_poses"])
        self.assertIn("NO_DIRECT_RENDERER", r["issues"])
        self.assertIn("NO_FRAMING_BOUNDS", r["issues"])

    def test_obstruction_risk_not_absolute_and_disabled_renderer_flag(self):
        self.change = lambda n: snapshot(n, [dict(obj(), renderer={"enabled": False, "hidden": False},
                                                 views=[{"position": [0, 1, 2], "blocked": 1}])])
        flags = self.step()["issues"]
        self.assertIn("POSSIBLE_OCCLUSION", flags)
        self.assertIn("RENDERER_DISABLED_OR_HIDDEN", flags)

    def test_invalid_scope_or_limit_or_missing_v1_no_dispatch(self):
        with self.assertRaises(WorkspaceError):
            self.bind(None)("Box", scene=SCENE)
        with self.assertRaises(WorkspaceError):
            self.api("Box", scene="Assets/Other.unity")
        for invalid in (True, 0, 4, 1.1):
            with self.assertRaises(ValueError):
                self.step(max_iterations=invalid)
        self.disabled = True
        with self.assertRaises(WorkspaceError):
            self.step()
        self.assertFalse(self.calls)

    def test_missing_or_ambiguous_stops_without_retry(self):
        for rows, reason in (([], "TARGET_NOT_FOUND"), ([obj(), obj(43)], "TARGET_AMBIGUOUS")):
            self.setUp()
            self.change = lambda n: snapshot(n, rows)
            self.assertEqual(self.step()["stop"], reason)
            self.assertEqual(self.step()["stop"], reason)
            self.assertEqual(len(self.calls), 1)

    def test_refused_stale_wrong_scene_or_non_bool_mode_never_replayed(self):
        for bad in ({"stale": True}, {"scene": "Assets/Other.unity"}, {"projectRoot": "elsewhere"},
                    {"playing": 0}, {"is_playing": True}, {"is_changing": True}, {"generation": True},
                    {"rebuilt": False}, {"version": True}, {"partial": True}):
            self.setUp()
            self.change = lambda n: snapshot(n, **bad)
            with self.subTest(bad=bad), self.assertRaises(WorkspaceError):
                self.step()
            self.assertEqual(self.step()["stop"], "OBSERVATION_INTERRUPTED")
            self.assertEqual(len(self.calls), 1)

    def test_invalid_candidates_never_become_poses(self):
        for view in ({"blocked": True, "position": [3, 2, 1]}, {"blocked": 4, "position": [1, 1, 1]},
                     {"blocked": 1, "position": [0, 0, 0]}, {"blocked": 1, "position": [1, float("inf"), 3]}):
            self.setUp()
            self.change = lambda n: snapshot(n, [dict(obj(), views=[view])])
            with self.assertRaises(WorkspaceError):
                self.step()

    def test_object_instance_mode_generation_continuity(self):
        for change in (snapshot(2, [obj(3)]), snapshot(1), snapshot(2, playing=True), snapshot(2, instance_id="new"),
                       snapshot(2, [dict(obj(), path="Different/Box")])):
            self.setUp()
            self.step()
            self.add()
            self.change = lambda n: change
            self.assertEqual(self.step()["stop"], "SCENE_OR_TARGET_CHANGED")
            self.assertNotIn("observations", self.finish())

    def test_frames_must_follow_baseline_and_be_new(self):
        self.add()
        self.assertEqual(self.step()["stop"], "UNBRACKETED_FRAMES")
        self.assertFalse(self.calls)
        self.setUp()
        self.step()
        self.assertEqual(self.step()["stop"], "NO_NEW_FRAMES")
        self.add()
        self.assertEqual(self.step()["stop"], "NO_NEW_FRAMES")
        self.assertEqual(len(self.calls), 1)

    def test_valid_scene_and_game_sequences_return_exact_indices_and_gray_deltas(self):
        self.step()
        for i, color in enumerate(("black", "white")):
            for source in ("scene_view", "game_view"):
                self.add(reply(png(color), source=source), source=source)
            r = self.step()
            self.assertEqual(r["iterations"], i + 1)
            self.assertEqual(r["stage"], ("observe", "recheck")[i])
        r["frame_ids"][0] = "forged"
        summary = self.finish()
        self.assertNotIn("forged", json.dumps(summary))
        before, after = summary["observations"]
        self.assertEqual([f["image_index"] for f in before + after], [1, 2, 3, 4])
        self.assertEqual([f["source"] for f in after], ["scene_view", "game_view"])
        self.assertEqual(after[0]["change"]["changed_percent"], 100)
        self.assertEqual(after[0]["change"]["gray_delta"], 255)
        self.assertEqual(summary["appearance"], "not_verified")

    def test_limit_survives_caller_attempt_to_restart(self):
        self.step(max_iterations=1)
        self.add()
        self.assertEqual(self.step(max_iterations=1)["stop"], "ITERATION_LIMIT")
        self.assertEqual(self.step(target="Other", max_iterations=3)["stop"], "ITERATION_LIMIT")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.finish()["stop"], "ITERATION_LIMIT")

    def test_identical_bytes_no_success_unconditional_or_retry(self):
        self.step()
        for i in range(3):
            self.add()
            r = self.step()
        self.assertEqual(r["stop"], "ITERATION_LIMIT")
        summary = self.finish()
        self.assertTrue(summary["observations"][-1][0]["change"]["identical_bytes"])
        self.assertFalse(summary["replay_edit"])
        self.assertNotIn("passed", summary)

    def test_changed_viewpoint_or_source_drops_comparison(self):
        for kwargs in ({"source": "scene_view"}, {"pose": "side"}):
            self.setUp()
            self.step()
            self.add()
            self.step()
            self.add(**kwargs)
            self.assertEqual(self.step()["stop"], "VIEW_SEQUENCE_CHANGED")
            self.assertNotIn("observations", self.finish())

    def test_unknown_unsupported_and_conflicting_source_do_not_trigger_another_read(self):
        for value in (reply(png("white"), source="scene_view"), reply(png("white"), source=None),
                      reply("notbase64"), {"content": []}, dict(reply(png("white")), is_error=True),
                      dict(reply(png("white")), structured_content={"captureSource": "blender"})):
            self.setUp()
            self.step()
            self.add(value)
            self.assertTrue(self.step()["stop"])
            self.assertEqual(len(self.calls), 1)
            self.assertNotIn("observations", self.finish())

    def test_unconfirmed_resize_failure_or_conflict_latches_stop(self):
        for facts in ({"game_view_resized": {"restored": None}}, {"game_view_resized": {"restored": False}},
                      {"_restore_conflict": True}):
            self.setUp()
            self.step()
            with patch("visual_review.outcomes.active", return_value=object()):
                self.add(facts=facts)
            self.assertEqual(self.step()["stop"], "RESTORE_UNCONFIRMED")
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(self.finish()["stop"], "RESTORE_UNCONFIRMED")

    def test_tail_frame_after_limit_unreviewed(self):
        self.step(max_iterations=1)
        self.add()
        self.step(max_iterations=1)
        self.add()
        self.assertEqual(self.finish()["stop"], "UNBRACKETED_FRAMES")

    def test_partial_or_unrelated_manifest_cannot_certify(self):
        self.step()
        self.add()
        self.step()
        report = self.v.finalize(requested_blocks=self.v._requested_blocks)
        for bad in (None, {}, {"evidence": "partial"}, dict(report, frames_omitted=1),
                    dict(report, frames=[dict(report["frames"][0], image_index=True)]),
                    dict(report, frames=[dict(report["frames"][0], sha256="changed")])):
            self.assertNotIn("observations", unity_visual.finalize_visual(self.v, bad))


class Registered(OfflineFixture):
    async def test_registered_run_code_order_no_auto_retry_and_no_forged_visual_report(self):
        red, blue = png("red"), png("blue")
        frames = [reply(red, source="scene_view"), {"structured_content": snapshot(1)},
                  reply(blue), {"structured_content": snapshot(2)}, reply(red, source="scene_view")]
        editor = SimpleNamespace(url="http://127.0.0.1:9999/mcp", close=AsyncMock(),
                                 supports_tool=AsyncMock(return_value=False), call_tool=AsyncMock(side_effect=frames))
        app = self.server(unity=True, editor=editor, code_mode_only=True)
        code = CHECK + "\n" + SHOT + "\nresult = " + CHECK + "\nresult['frame_ids'][0] = 'forged'"
        result = await app.call_tool("run_code", dict(code=code, visual="scene_view", outcome_version=1))
        self.assertFalse(result.isError, result.content[0].text)
        self.assertEqual(editor.call_tool.await_count, 5)
        self.assertEqual([b.data for b in result.content[1:]], [red, red, blue])
        report = result.structuredContent["visual_report"]
        fact = report["unity_visual"]["observations"][0][0]
        self.assertEqual((fact["frame_id"], fact["image_index"]), ("f2", 3))
        self.assertNotIn("forged", json.dumps(report))
        self.assertNotIn(blue, result.content[0].text)

    async def test_auto_baseline_no_capture_and_actionless_followup(self):
        editor = SimpleNamespace(url="http://127.0.0.1:9999/mcp", close=AsyncMock(),
                                 supports_tool=AsyncMock(return_value=False),
                                 call_tool=AsyncMock(return_value={"structured_content": snapshot(1)}))
        app = self.server(unity=True, editor=editor, code_mode_only=True)
        result = await app.call_tool("run_code", dict(code=CHECK + "\nresult = " + CHECK,
                                                      outcome_version=1, visual_options={}))
        self.assertFalse(result.isError, result.content[0].text)
        self.assertEqual(result.structuredContent["result"]["stop"], "NO_NEW_FRAMES")
        editor.call_tool.assert_awaited_once()

    async def test_unknown_resize_ack_does_not_trigger_next_scene_read(self):
        prep = {"structured_content": {"changed": True, "orig_index": 3, "chosen_index": 7}}
        responses = [{"structured_content": snapshot(1)}, prep, reply(png("white")),
                     {"structured_content": {"restored": "false"}}]
        editor = SimpleNamespace(url="http://127.0.0.1:9999/mcp", close=AsyncMock(),
                                 supports_tool=AsyncMock(return_value=True), call_tool=AsyncMock(side_effect=responses))
        app = self.server(unity=True, editor=editor, code_mode_only=True)
        result = await app.call_tool("run_code", dict(code=CHECK + "\n" + SHOT + "\nresult = " + CHECK,
                                                      outcome_version=1, visual_options={}))
        data = result.structuredContent
        self.assertEqual(data["result"]["stop"], "RESTORE_UNCONFIRMED")
        self.assertEqual(data["visual_report"]["unity_visual"]["stop"], "RESTORE_UNCONFIRMED")
        self.assertIsNone(data["visual_report"]["frames"][0]["restored"])
        self.assertEqual(editor.call_tool.await_count, 4)
