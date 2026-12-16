"""V02 decisions only: no service, file effects or editor dispatch."""

from dataclasses import replace
from itertools import permutations
import unittest

from unity_actions import classify_dispatch
from visual_intent import (
    FallbackAccess, VisualOptions, classify_visual, fallback_step, plan_views,
)


SCENE = {"tool": "manage_gameobject", "params": {"action": "create"}}
UI = {"tool": "manage_ui", "params": {"action": "modify"}}
STATS = {"tool": "manage_graphics", "params": {"action": "stats_get"}}
SHOT = {"tool": "manage_camera", "params": {"action": "screenshot"}}


def batch(*items):
    return classify_visual("unity", "batch_execute", {"commands": items})


class IntentTests(unittest.TestCase):
    def test_mixed_batch_order_does_not_choose_the_view(self):
        choices = {batch(*p) for p in permutations((SCENE, UI, STATS, SHOT))}
        self.assertEqual(len(choices), 1)
        intent = choices.pop()
        self.assertEqual((intent.kind, intent.views), ("mixed", ("scene_view", "game_view")))
        self.assertTrue(intent.potential_mutation)
        self.assertTrue(intent.media_capture)
        plan = plan_views(intent)
        self.assertEqual(plan.before, ("scene_view",))
        self.assertEqual(plan.uncovered_views, ("game_view",))

    def test_explicit_selection_and_both_retain_their_meaning(self):
        intent = batch(UI, SCENE)
        plan = plan_views(intent, visual="game_view")
        self.assertEqual(plan.before, ("game_view",))
        self.assertEqual(plan.uncovered_views, ("scene_view",))
        both = plan_views(intent, visual="both")
        self.assertEqual(both.before, ("blender", "scene_view"))
        self.assertEqual(both.uncovered_views, ("game_view",))
        self.assertEqual(plan_views(batch(STATS), visual="scene_view").before, ("scene_view",))
        self.assertRaises(ValueError, plan_views, intent, visual="everything")

    def test_started_pair_is_not_replaced_by_a_late_before(self):
        intent = batch(SCENE, UI)
        plan = plan_views(intent, active=("game_view",))
        self.assertEqual(plan.before, ())
        self.assertEqual(plan.uncovered_views, ("scene_view",))
        self.assertEqual(plan_views(batch(SCENE), active=("scene_view",)).before, ())
        self.assertEqual(plan_views(batch(SCENE), active=("blender",)).before, ("scene_view",))

    def test_read_state_and_media_are_independent_of_retry_and_edits(self):
        for tool, action, kind in (
            ("manage_editor", "get_state", "read"), ("manage_graphics", "stats_get", "read"),
            ("manage_scene", "scene_view_frame", "state"), ("manage_editor", "play", "state"),
            ("manage_scene", "screenshot", "media"), ("manage_camera", "screenshot_multiview", "media"),
            ("manage_ui", "render_ui", "media"),
        ):
            with self.subTest(tool=tool, action=action):
                intent = classify_visual("unity", tool, {"action": action})
                self.assertEqual(intent.kind, kind)
                self.assertEqual(intent.potential_mutation, kind != "read")
                self.assertEqual(intent.media_capture, kind == "media")
                self.assertEqual(plan_views(intent).before, ())
        self.assertFalse(classify_dispatch(STATS["tool"], STATS["params"]).replay_safe)
        self.assertTrue(classify_dispatch("manage_editor", {"action": "get_state"}).replay_safe)

    def test_unknowns_csharp_text_and_untrusted_hints_are_not_decisions(self):
        for args in ({"code": "return 1;"},
                     {"action": "execute", "code": "new RectTransform();", "visual": "game_view"},
                     {"action": "get_history", "code": "new GameObject();", "readonly": True}):
            intent = classify_visual("unity", "execute_code", args)
            self.assertEqual((intent.views, intent.kind, intent.potential_mutation), ((), "unknown", True))
        for item in ({"tool": "future", "params": {"action": "create"}},
                     {"tool": "batch_execute", "params": {"commands": [UI]}},
                     {"tool": "manage_ui", "params": {"action": []}}, None):
            self.assertEqual(batch(item).kind, "unknown")
        self.assertEqual(batch(*(26 * [UI])).kind, "unknown")
        self.assertEqual(batch().kind, "unknown")
        self.assertTrue(batch(STATS, None).potential_mutation)

    def test_blender_uses_command_labels_not_python_content(self):
        for tool, expected in (("get_world_state_snapshot", "read"), ("get_viewport_screenshot", "media"),
                               ("export_scene", "state"), ("unknown", "unknown"), ("execute_code", "edit")):
            a = classify_visual("blender", tool, {"code": "pass"})
            b = classify_visual("blender", tool, {"code": "edit()", "visual": "scene_view"})
            self.assertEqual(a, b)
            self.assertEqual(a.kind, expected)
            self.assertEqual(plan_views(a).before, ("blender",) if expected == "edit" else ())


SCENE_MISSING = {"frame_id": "f2", "requested_source": "scene_view", "image_index": None,
                 "phase": "after", "reason": "NO_ACTIVE_SCENE_VIEW"}
GAME_MISSING = {**SCENE_MISSING, "requested_source": "game_view", "reason": "NO_ACTIVE_GAME_VIEW"}
BLENDER_MISSING = {**SCENE_MISSING, "requested_source": "blender", "reason": "NO_ACTIVE_BLENDER_VIEWPORT"}
OPTIONS = VisualOptions(target="Lamp", fallback="capture_if_allowed", max_extra_frames=1)
SCOPE = FallbackAccess(read=True, media=True, editor_state=True, read_only=False, dry_run=False, budget=True)
PROBE = {"confirmed": True, "target": "Lamp", "view": "scene_view"}


class FallbackTests(unittest.TestCase):
    def test_strict_options_do_not_grant_access(self):
        self.assertEqual(VisualOptions.parse(None), VisualOptions.parse({}))
        self.assertIsNone(fallback_step(SCENE_MISSING, VisualOptions(), SCOPE))
        self.assertIsNone(fallback_step(SCENE_MISSING, OPTIONS, FallbackAccess()))
        for value in ([], {"target": ""}, {"target": " "}, {"target": "a\nb"}, {"target": "x" * 201},
                      {"fallback": "replay"}, {"include_assertions": 1}, {"max_extra_frames": True},
                      {"max_extra_frames": 2}, {"max_extra_frames": -1}, {"max_extra_frames": 0.5},
                      {"read": True}, {"editor_state": True}, {"probe": PROBE}):
            with self.subTest(value=value):
                self.assertRaises(ValueError, VisualOptions.parse, value)

    def test_only_matching_observed_machine_codes_enable_a_suggestion(self):
        options = VisualOptions.parse({"fallback": "suggest", "include_assertions": True})
        scope = FallbackAccess(read=True)
        for frame, tool in ((SCENE_MISSING, "manage_scene"), (GAME_MISSING, "manage_editor")):
            step = fallback_step(frame, options, scope)
            self.assertEqual((step["kind"], step["method"], step["tool"]), ("suggest", "unity.call_tool", tool))
            self.assertTrue(classify_dispatch(tool, {"action": step["action"]}).replay_safe)
        for patch in ({"reason": "NO_ACTIVE_GAME_VIEW"}, {"reason": "window missing"},
                      {"reason": "CAPTURE_TIMEOUT"}, {"reason": "RESTORE_FAILED"}, {"image_index": 1},
                      {"actual_source": "game_view"}, {"requested_source": "future"}):
            self.assertIsNone(fallback_step({**SCENE_MISSING, **patch}, options, scope))
        self.assertIsNone(fallback_step(SCENE_MISSING, options, FallbackAccess()))

    def test_no_state_changes_from_suggestion_or_denied_access(self):
        for patch in ({"read": False}, {"budget": False}, {"dry_run": True}, {"read_only": True},
                      {"read": 1}, {"budget": "true"}, {"dry_run": 0}):
            scope = replace(SCOPE, **patch)
            self.assertIsNone(fallback_step(SCENE_MISSING, OPTIONS, scope))
            self.assertIsNone(fallback_step(SCENE_MISSING, OPTIONS, scope, probe=PROBE))
        for scope in (replace(SCOPE, media=False), replace(SCOPE, editor_state=False)):
            self.assertEqual(fallback_step(SCENE_MISSING, OPTIONS, scope)["kind"], "probe")
            self.assertIsNone(fallback_step(SCENE_MISSING, OPTIONS, scope, probe=PROBE))

    def test_restoration_failure_blocks_even_a_previously_confirmed_target(self):
        missing = {**GAME_MISSING, "restored": False}
        receipt = {**PROBE, "view": "game_view"}
        for options in (OPTIONS, replace(OPTIONS, fallback="suggest")):
            for probe in (None, receipt):
                with self.subTest(fallback=options.fallback, probe=probe):
                    self.assertIsNone(fallback_step(missing, options, SCOPE, probe=probe))
        self.assertEqual(missing["reason"], "NO_ACTIVE_GAME_VIEW")
        self.assertIs(missing["restored"], False)

    def test_other_frame_restore_failure_blocks_the_entire_review(self):
        denied = replace(SCOPE, restore_failed=True)
        for frame in (SCENE_MISSING, GAME_MISSING, BLENDER_MISSING):
            receipt = {**PROBE, "view": frame["requested_source"]}
            self.assertIsNone(fallback_step(frame, OPTIONS, denied))
            self.assertIsNone(fallback_step(frame, OPTIONS, denied, probe=receipt))
        self.assertRaises(ValueError, VisualOptions.parse, {"restore_failed": False})

    def test_probe_is_not_a_frame_and_before_cannot_be_reconstructed(self):
        for phase in ("before", "after"):
            frame = {**SCENE_MISSING, "phase": phase}
            initial = dict(frame)
            self.assertEqual(fallback_step(frame, OPTIONS, SCOPE),
                             {"kind": "probe", "method": "unity.call_tool", "tool": "find_gameobjects"})
            step = fallback_step(frame, OPTIONS, SCOPE, probe=PROBE)
            if phase == "before":
                self.assertIsNone(step)
            else:
                self.assertEqual(step, {"kind": "supplemental", "source": "scene_view", "role": "inspection"})
            self.assertEqual(frame, initial)

    def test_supplemental_requires_budget_and_matching_verified_target(self):
        for probe in ({}, False, {**PROBE, "target": "Other"}, {**PROBE, "view": "game_view"},
                      {**PROBE, "confirmed": 1}, {**PROBE, "confirmed": False}):
            self.assertIsNone(fallback_step(SCENE_MISSING, OPTIONS, SCOPE, probe=probe))
        for options in (replace(OPTIONS, target=None), replace(OPTIONS, max_extra_frames=0)):
            self.assertIsNone(fallback_step(SCENE_MISSING, options, SCOPE, probe=PROBE))
        for used in (1, -1, False):
            self.assertIsNone(fallback_step(SCENE_MISSING, OPTIONS, SCOPE, probe=PROBE, extra_frames=used))

    def test_blender_structural_only_even_when_all_permissions_are_set(self):
        for target, method in ((None, "blender.world_snapshot"), ("Lamp", "blender.object_info")):
            options = replace(OPTIONS, target=target)
            self.assertEqual(fallback_step(BLENDER_MISSING, options, SCOPE), {"kind": "probe", "method": method})
            receipt = {**PROBE, "view": "blender", "target": target}
            self.assertIsNone(fallback_step(BLENDER_MISSING, options, SCOPE, probe=receipt))
