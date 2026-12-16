"""V03 local geometry and opt-in dispatch barriers, without a live Unity project."""

import copy
import json
import math
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from code_mode import SandboxError, _build_audit_ui_csharp, run_code, run_unity_code
from diagnostics import ProjectRegistry
from ui_audit import audit_snapshot
from workspace import Workspace, WorkspaceError

if __package__:
    from .test_mcp_contract import OfflineFixture
else:
    from test_mcp_contract import OfflineFixture


RECT = dict(anchor_min=[0, 0], anchor_max=[1, 1], offset_min=[8, 8], offset_max=[-8, -8])
LAYOUT = dict(unit="px", transform="identity", rects=[RECT])


def estimate(**kwargs):
    params = dict(mode="estimate", capture=False, layout=LAYOUT, root_path=None,
                  sizes=[(800, 450)], include_inactive=True, max_issues=80, tick=lambda: None)
    return audit_snapshot(**{**params, **kwargs})


class FlatRects(unittest.TestCase):
    def test_geometry_uses_each_requested_size_not_an_observed_resolution(self):
        # A fixed 200px rect anchored at center fits one requested size, not the other.
        centered = dict(anchor_min=[0.5, 0.5], anchor_max=[0.5, 0.5], offset_min=[-100, -25], offset_max=[100, 25])
        inactive = dict(RECT, active=False, anchor_max=[0, 1], offset_max=[8, 0])
        layout = dict(LAYOUT, rects=[RECT, centered, inactive])
        snapshot = copy.deepcopy(layout)
        report = estimate(layout=layout, sizes=[(200, 100), (180, 100)], include_inactive=False)
        self.assertEqual(report["checked_rect_sizes"], 4)
        self.assertEqual(report["issues"], [{"kind": "out_of_bounds", "rect_index": 1, "size_index": 1}])
        self.assertEqual(report["requested_size"], [[200, 100], [180, 100]])
        self.assertIsNone(report["observed_size"])
        self.assertEqual(estimate(layout=layout)["byKind"], {"zero_size": 1})
        self.assertEqual(layout, snapshot)

    def test_numbers_and_coordinates_are_strict_and_bounded(self):
        for value in (True, False, None, "0", [], math.inf, -math.inf, math.nan,
                      10**500, -10**500, 32769, -32769, 1e308):
            for key in ("anchor_min", "anchor_max", "offset_min", "offset_max"):
                with self.subTest(value=value, key=key), self.assertRaises(ValueError):
                    estimate(layout=dict(LAYOUT, rects=[{**RECT, key: [value, 0]}]))
        for change in ({"anchor_min": [-0.1, 0]}, {"anchor_max": [1, 1.1]},
                       {"anchor_min": [1, 0], "anchor_max": [0.5, 1]},
                       {"offset_max": [0]}, {"offset_min": [0, 0, 0]},
                       {"offset_min": [1000, 0]}, {"active": 1},
                       {"transform": "rotate"}, {"unit": "dp"}, {"TMP_Text": True}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                estimate(layout=dict(LAYOUT, rects=[{**RECT, "active": False, **change}]), include_inactive=False)

    def test_model_shape_and_limits_reject_instead_of_silently_approximating(self):
        for data in (None, [], {}, dict(LAYOUT, unit="cm"), dict(LAYOUT, transform="3d"),
                     dict(LAYOUT, rotation=0), dict(LAYOUT, rects=[]), dict(LAYOUT, rects=[RECT] * 65),
                     dict(LAYOUT, rects=[{}]), dict(LAYOUT, rects=[None])):
            with self.subTest(data=data), self.assertRaises(ValueError):
                estimate(layout=data)
        for size in ([], [(100, 100)] * 9, [(99, 100)], [(100, 7681)], [(100, 1e6)], [(100, True)]):
            with self.subTest(size=size), self.assertRaises(ValueError):
                estimate(sizes=size)
        for count in (False, 0, 301):
            with self.assertRaises(ValueError):
                estimate(max_issues=count)

    def test_extreme_valid_sizes_bound_findings_and_count_all_cells(self):
        large = dict(RECT, offset_min=[-32768, 0], offset_max=[32768, 0])
        layout = dict(LAYOUT, rects=[large] * 64)
        for limit, displayed in ((1, 1), (300, 48)):
            tick = Mock()
            report = estimate(layout=layout, sizes=[(100, 7680)] * 8, max_issues=limit, tick=tick)
            self.assertEqual((tick.call_count, report["issueCount"]), (512, 512))
            self.assertEqual(report["byKind"], {"out_of_bounds": 512})
            self.assertEqual(len(report["issues"]), displayed)
            self.assertTrue(report["truncated"])
            self.assertLess(len(json.dumps(report, allow_nan=False)), 8192)

    def test_work_budget_failure_is_terminal(self):
        tick = Mock(side_effect=[None, SandboxError("Execution timed out.")])
        with self.assertRaises(SandboxError):
            estimate(sizes=[(100, 100)] * 8, tick=tick)
        self.assertEqual(tick.call_count, 2)


class AuditUIRuntime(OfflineFixture):
    def editor(self, *, legacy=False):
        editor = SimpleNamespace(url="http://127.0.0.1:9999/mcp", close=AsyncMock())
        for name in ("call_tool", "list_tools", "supports_tool", "list_resources", "read_resource",
                     "read_resources", "read_ui_layout", "capture_viewport_screenshot"):
            if name == "call_tool" and legacy:
                continue
            call = AsyncMock(side_effect=AssertionError(f"unexpected RPC: {name}"))
            self.addCleanup(call.assert_not_awaited)
            setattr(editor, name, call)
        return editor

    async def test_opt_in_estimate_is_not_visual_evidence_or_a_unity_call(self):
        app = self.server(unity=True, editor=self.editor(), code_mode_only=True)
        code = f"result=unity.audit_ui(None, [(800,450)], False, 12, mode='estimate', layout={LAYOUT!r})"
        with patch("code_mode._build_audit_ui_csharp") as cs:
            response = await app.call_tool("run_code", {"code": code, "outcome_version": 1, "visual_options": {}})
            cs.assert_not_called()
        self.assertFalse(response.isError)
        self.assertEqual(len(response.content), 1)
        payload = response.structuredContent
        self.assertEqual(json.loads(response.content[0].text), payload)
        report = payload["result"]
        self.assertEqual((report["status"], report["source"], report["coverage"]),
                         ("estimated", "caller_snapshot", "flat_rects_only"))
        self.assertEqual((report["frame_ids"], report["observed_size"], report["restore_status"]),
                         ([], None, "not_needed"))
        self.assertFalse(report["visual_evidence"])
        self.assertFalse(report["dispatched"])
        self.assertNotIn("passed", report)
        self.assertEqual((payload["outcome"]["effect"], payload["outcome"]["verification"]),
                         ("none", "not_requested"))
        self.assertEqual(payload["visual_report"]["evidence"], "not_requested")
        self.assertEqual(payload["stats"]["unity_calls"], 0)

    async def test_current_capture_and_isolated_are_unsupported_without_inference_or_fallback(self):
        app = self.server(unity=True, editor=self.editor(), code_mode_only=True)
        with patch("code_mode._build_audit_ui_csharp") as cs:
            for args in ("mode='current'", "mode='isolated'", "capture=True", "mode='current',capture=True"):
                with self.subTest(args=args):
                    response = await app.call_tool("run_code", dict(
                        code=f"result=unity_audit_ui({args})", outcome_version=1))
                    output = response.structuredContent
                    self.assertTrue(response.isError)
                    self.assertEqual(output["stats"]["unity_calls"], 0)
                    report = output["result"]
                    self.assertEqual((report["status"], report["coverage"]), ("unsupported", "none"))
                    self.assertEqual(report["requested_size"], [])
                    self.assertIsNone(report["observed_size"])
                    self.assertIsNone(report["canvas_count"])
                    self.assertEqual(report["frame_ids"], [])
                    self.assertEqual(report["code"], "PANEL_CAPTURE_UNAVAILABLE" if "capture=True" in args
                                     else "RESOLUTION_NOT_CONFIRMED")
                    outcome = output["outcome"]
                    self.assertEqual((outcome["status"], outcome["verification"], outcome["effect"]),
                                     ("failed", "incomplete", "none"))
                    self.assertIs(outcome["issues"][0]["dispatched"], False)
            cs.assert_not_called()

    async def test_invalid_arguments_never_reach_the_legacy_path(self):
        editor = self.editor()
        with patch("code_mode._build_audit_ui_csharp") as cs:
            for args in ("mode='unknown'", "mode='estimate'", "capture=0", "capture='false'",
                         "None, None, True, 80, 'current'", f"layout={LAYOUT!r}",
                         f"mode='current',layout={LAYOUT!r}", f"mode='isolated',layout={LAYOUT!r}",
                         f"mode='estimate',layout={LAYOUT!r},capture=True",
                         f"mode='estimate',layout={LAYOUT!r},root_path='HUD'",
                         "mode='estimate',layout={'unit':'px','transform':'identity','rects':[]}"):
                with self.subTest(args=args), self.assertRaises(SandboxError):
                    await run_code(self.ws, f"unity.audit_ui({args})", bridge=editor)
            cs.assert_not_called()

    async def test_hidden_catalog_and_permissions_do_not_expand_to_estimates(self):
        editor = self.editor()
        for flags in ({"read_only": True}, {"dry_run": True},
                      {"registry": ProjectRegistry(self.ws, default_read_only=True)}):
            if "registry" not in flags:
                help_info = await run_code(self.ws, "result=[api_help('unity'), "
                                           "api_help('unity',name='unity_audit_ui')]", bridge=editor, **flags)
                self.assertNotIn("audit_ui", help_info["result"][0])
                self.assertEqual(help_info["result"][1]["matched"], 0)
            for args in ("", "mode='current'", f"mode='estimate',layout={LAYOUT!r}"):
                with self.subTest(flags=tuple(flags), args=args), self.assertRaises(SandboxError):
                    await run_code(self.ws, f"unity_audit_ui({args})", bridge=editor, **flags)

    async def test_missing_project_and_expired_deadline_are_local_failures(self):
        editor = self.editor()
        other = self.root.parent / "Other"
        other.mkdir()
        code = f"unity.audit_ui(mode='estimate',layout={LAYOUT!r})"
        with self.assertRaises(WorkspaceError):
            await run_code(None, code, projects=(self.ws, Workspace(other)), bridge=editor)
        with self.assertRaises(SandboxError):
            await run_code(self.ws, code, deadline=0.0, bridge=editor)

    def multi_root(self):
        other = self.root.parent / "Other"
        other.mkdir()
        projects = (self.ws, Workspace(other))
        mixed = ProjectRegistry(projects)
        self.enterContext(patch.object(mixed, "is_read_only", side_effect=lambda ws: ws.root == other))
        return projects, mixed

    async def test_legacy_multi_root_uses_bound_editor_but_opt_in_requires_project(self):
        projects, mixed = self.multi_root()
        editor = self.editor(legacy=True)
        reply = {"success": True, "data": {"result": {"issues": []}}}
        editor.call_tool = AsyncMock(return_value={"structured_content": reply})
        stmt = "result=unity.audit_ui('Canvas',[(1366,768)],True,80)"
        expected = _build_audit_ui_csharp(
            root_path="Canvas", resolutions=[(1366, 768)], include_inactive=True, max_issues=80)
        for runner in (run_code, run_unity_code):
            for kind, flags in (("projects", dict(projects=projects)),
                                ("registry", dict(registry=ProjectRegistry(projects))),
                                ("mixed", dict(registry=mixed))):
                with self.subTest(runner=runner.__name__, kind=kind):
                    editor.call_tool.reset_mock()
                    result = await runner(None, bridge=editor, code=stmt, **flags)
                    self.assertEqual(result["result"], {"issues": [], "success": True,
                                                        "resolutions": ["1366x768"], "byKind": {}})
                    editor.call_tool.assert_awaited_once()
                    self.assertEqual(editor.call_tool.await_args.args[:2],
                                     ("execute_code", {"action": "execute", "code": expected}))
                    for args in ("mode='current'", "capture=True", f"mode='estimate',layout={LAYOUT!r}"):
                        with self.assertRaises(WorkspaceError):
                            await runner(None, bridge=editor, code=f"unity.audit_ui({args})", **flags)
                    editor.call_tool.assert_awaited_once()

    async def test_legacy_multi_root_cannot_override_a_read_only_selection_or_profile(self):
        projects, mixed = self.multi_root()
        readonly = ProjectRegistry(projects, default_read_only=True)
        editor = self.editor()
        for runner in (run_code, run_unity_code):
            # A selected read-only root is blocked even if the global editor is writable.
            denied = [(projects[1], dict(registry=mixed)), (None, dict(registry=readonly)),
                      (None, dict(registry=mixed, read_only=True))]
            if runner is run_code:
                denied.append((None, dict(registry=mixed, dry_run=True)))
            for ws, flags in denied:
                for args in ("", "mode='current'", f"mode='estimate',layout={LAYOUT!r}"):
                    error = WorkspaceError if args and flags["registry"] is readonly else SandboxError
                    with self.subTest(runner=runner.__name__, selected=bool(ws),
                                      flags=tuple(flags), args=args), self.assertRaises(error):
                        await runner(ws, bridge=editor, code=f"unity.audit_ui({args})", **flags)

    async def test_legacy_positional_alias_and_unfiltered_help_remain_compatible(self):
        editor = self.editor(legacy=True)
        inner = {"scene": "Fixture", "canvasesFound": 1, "issues": [{"kind": "zero_size"}]}
        editor.call_tool = AsyncMock(return_value={"structured_content": {"success": True, "data": {"result": inner}}})
        code = "result=unity_audit_ui('Canvas',[(1366,768),(800,450)],False,12)"
        report = (await run_unity_code(self.ws, editor, code))["result"]
        self.assertEqual(report, {**inner, "success": True, "resolutions": ["1366x768", "800x450"],
                                  "byKind": {"zero_size": 1}})
        editor.call_tool.assert_awaited_once()
        name, args = editor.call_tool.await_args.args
        self.assertEqual(name, "execute_code")
        self.assertEqual(args["code"], _build_audit_ui_csharp(
            root_path="Canvas", resolutions=[(1366, 768), (800, 450)], include_inactive=False, max_issues=12))
        info = (await run_code(self.ws, "result=[api_help('unity'),api_help('unity',name='audit_ui')]",
                               bridge=editor))["result"]
        self.assertIn("unity.audit_ui(root_path=None, resolutions=None, include_inactive=True, max_issues=80)", info[0])
        self.assertIn("*, mode=None, capture=False, layout=None", info[1]["items"][0]["signature"])
        editor.call_tool.assert_awaited_once()
