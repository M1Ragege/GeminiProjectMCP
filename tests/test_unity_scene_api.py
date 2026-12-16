"""Project Files Scene 1.3: synthetic snapshots only. Never load Unity or a game project."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from project_scopes import ProjectScope
import unity_scene_api
from workspace import WorkspaceError


SCENE = "Assets/ProjectFiles-TestLab/Scene.unity"
TICKET = "c" * 32
PROGRAM = [
    dict(op="create", key="root", name="Root"),
    dict(op="create", key="box", name="Box", parent="root"),
    dict(op="transform", target="box", position=[1, 2, 3], rotation=[0, 90, 0], local_scale=[1, 1, 1]),
    dict(op="add_component", target="box", component="BoxCollider"),
    dict(op="configure", target="box", component="BoxCollider", properties=dict(size=[2, 2, 2], isTrigger=False)),
    dict(op="duplicate", target="box", key="other", name="Other", parent="root"),
    dict(op="place", target="box", surface=-4),
    dict(op="align", targets=["box", "other"], axis="z"),
    dict(op="distribute", targets=["box", "other", 12], axis="x"),
]


def obj(ident=1, x=0):
    return {"id": ident, "name": "Box", "path": "Root/Box", "parent": -5, "children": 0,
            "position": [x, 0, 0], "rotation": [0, 0, 0], "scale": [1, 1, 1], "active": True,
            "activeInHierarchy": True, "components": ["Transform", "BoxCollider"], "colliders": [],
            "renderer": {"enabled": True, "hidden": False}, "bounds": {"center": [x, 0, 0], "size": [2, 2, 2]},
            "inspection": {"complete": True, "missing": [], "properties": []}}


class SceneAPI(unittest.TestCase):
    def setUp(self):
        self.scope = ProjectScope(unity_scenes=(SCENE,))
        self.ws = SimpleNamespace(root=Path.cwd() / "Synthetic", active_scope=lambda: self.scope)
        self.calls = []
        self.rows = [obj()]
        self.legacy = False
        self.read_only = False
        self.deadline = False
        self.change = lambda data: None
        self.wrap = lambda value: {"structured_content": value}
        self.api = SimpleNamespace(**unity_scene_api.build_scene_api(
            resolve=lambda project, path: self.ws, dispatch=self.dispatch, check=self.check,
            read_only=lambda ws: self.read_only))

    def check(self):
        if self.deadline:
            raise TimeoutError("cancelled")

    def dispatch(self, name, args):
        self.assertEqual(name, "execute_custom_tool")
        tool = args["tool_name"]
        req = json.loads(args["parameters"]["request"])
        self.calls.append(req)
        self.assertEqual(req["assets"], (self.ws.root / "Assets").as_posix())
        self.assertEqual(req["scene"], SCENE)
        data = {"version": 1, "scene": SCENE, "playing": False}
        if tool == "project_files_scene":
            self.assertTrue(req["refresh"])
            groups = []
            for q in req["queries"]:
                rows = [r for r in self.rows if "id" not in q or r["id"] == q["id"]]
                if q.get("parent") == "":
                    rows = [r for r in rows if r["parent"] == 0]
                if self.legacy:
                    rows = [{k: v for k, v in row.items() if k != "parent_game_object_id"} for row in rows]
                options = {}
                if not self.legacy and q.get("order") == "instance_id":
                    rows = sorted(rows, key=lambda r: r["id"])
                    options["order"] = "instance_id"
                start, end = q["offset"], q["offset"] + q["limit"]
                groups.append(dict(matched=len(rows), objects=rows[start:end], truncated=end < len(rows), **options))
            data.update(results=groups)
        else:
            self.assertEqual(tool, "project_files_scene_edits")
            data.update(ticket=TICKET, observed=True, applied=req["action"] == "apply", count=len(req["operations"]),
                        saved=False, undo="Project Files scene edit")
        self.change(data)
        return self.wrap(dict(success=True, data=data))

    def test_compound_filters_one_snapshot_and_paging(self):
        self.rows.append(obj(2))
        report = self.api.search_objects({"prefix": "B", "near": [0, 0, 0], "radius": 2,
                                          "active": True, "component": "BoxCollider"}, limit=1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["queries"][0]["component"], "BoxCollider")
        self.assertEqual(report["next_offset"], 1)
        second = self.api.hierarchy(parent="Root", offset=1)
        self.assertIsNone(second["next_offset"])
        self.assertEqual(second["objects"][0]["parent"], -5)
        self.assertNotIn("inspection", second["objects"][0])

    def test_hierarchy_links_game_objects_not_parent_transforms(self):
        # Producer shape: id is GameObject; historical parent is Transform.
        root = dict(obj(101), name="Root", path="Root", parent=0, parent_game_object_id=0, children=1)
        child = dict(obj(201), parent=102, parent_game_object_id=101)
        self.rows = [child, root]
        page = self.api.hierarchy(limit=1)
        self.assertEqual(page["order"], "instance_id")
        self.assertEqual(page["objects"][0]["parent_game_object_id"], 0)
        self.assertEqual(page["next_offset"], 1)
        tail = self.api.hierarchy(limit=1, offset=page["next_offset"])
        self.assertEqual(tail["objects"][0]["parent_game_object_id"], page["objects"][0]["id"])
        self.assertEqual(tail["objects"][0]["parent"], 102)
        self.assertIsNone(tail["next_offset"])
        self.assertEqual(self.api.hierarchy(parent="")["objects"][0]["id"], 101)
        self.assertEqual(self.api.search_objects({"id": 201})["objects"][0]["parent_game_object_id"], 101)
        self.assertEqual(self.api.object_detail(201)["object"]["parent_game_object_id"], 101)
        self.assertEqual(self.calls[0]["queries"][0]["order"], "instance_id")
        self.assertIn("parent_game_object_id", self.calls[0]["queries"][0]["fields"])

    def test_legacy_parent_and_order_remain_unverified_not_inferred_by_path(self):
        self.legacy = True
        self.rows = [obj(201), dict(obj(101), name="Root", path="Root", parent=0, children=1)]
        page = self.api.hierarchy()
        self.assertIsNone(page["order"])
        self.assertEqual([o["id"] for o in page["objects"]], [201, 101])  # never re-sort just one page
        self.assertIsNone(page["objects"][0]["parent_game_object_id"])
        self.assertEqual(page["objects"][1]["parent_game_object_id"], 0)

    def test_contradictory_parent_or_order_rejected(self):
        for old, new in ((0, 101), (102, 0), (102, 102), (102, 201), (102, None), (102, True), (102, 2**31)):
            self.rows = [dict(obj(201), parent=old, parent_game_object_id=new)]
            with self.subTest(old=old, new=new), self.assertRaises(WorkspaceError):
                self.api.hierarchy()
        self.rows = [obj(101), obj(201)]
        self.change = lambda d: d["results"][0]["objects"].reverse()
        with self.assertRaises(WorkspaceError):
            self.api.hierarchy()
        self.change = lambda d: d["results"][0].update(order="type")
        with self.assertRaises(WorkspaceError):
            self.api.hierarchy()

    def test_typed_serialized_property_allowlist_and_projection(self):
        props = self.rows[0]["inspection"]["properties"]
        props[:] = [
            dict(path="m_Size", available=True, kind="Vector3", value=[1, 2, 3], extra="not exposed"),
            dict(path="m_Link", available=True, kind="ObjectReference",
                 value={"id": -3, "resolved": False, "extra": "not exposed"}),
            dict(path="m_Label", available=False, kind="unsupported", value=None),
        ]
        result = self.api.object_detail(1, component="BoxCollider", properties=["m_Size", "m_Link", "m_Label"])
        got = result["object"]["inspection"]["properties"]
        self.assertEqual(got[0]["value"], [1, 2, 3])
        self.assertEqual(got[1]["value"], {"id": -3, "resolved": False})
        self.assertNotIn("extra", got[0])
        self.assertEqual(result["unavailable_properties"], ["m_Label"])
        for kind, value, available in (("String", "secret", True), ("unsupported", True, True),
                                        ("Boolean", 1, True), ("Vector2", [1, True], True),
                                        ("Enum", -2, True), ("Integer", 2**63, True),
                                        ("Float", float("inf"), True), ("Float", "NaN", True),
                                        ("ObjectReference", {"id": 0, "resolved": True}, True),
                                        ("ObjectReference", {"id": False, "resolved": False}, True),
                                        ("unsupported", "secret", False)):
            props[:] = [dict(path="m_Label", available=available, kind=kind, value=value)]
            with self.subTest(kind=kind, value=value), self.assertRaises(WorkspaceError):
                self.api.object_detail(1, component="BoxCollider", properties=["m_Label"])

    def test_stale_or_pending_nested_inspection_never_passes(self):
        for flag in (dict(stale=True), dict(staleness={"isStale": True}), dict(status="pending"),
                     dict(is_complete=False)):
            self.rows[0]["inspection"] = dict(complete=True, missing=[], properties=[], **flag)
            with self.subTest(flag=flag), self.assertRaises(WorkspaceError):
                self.api.scene_diagnostics()
        self.rows[0]["inspection"] = dict(complete=False, missing=[], properties=[])
        self.assertFalse(self.api.scene_diagnostics()["passed"])

    def test_unique_selection_and_bounded_fields(self):
        self.rows[0]["inspection"]["properties"] = [dict(path="m_Enabled", available=True, kind="Boolean", value=True)]
        report = self.api.object_detail("Root/Box", component="BoxCollider", properties=["m_Enabled", "m_bad"])
        self.assertEqual(report["unavailable_properties"], ["m_bad"])
        self.assertTrue(report["object"]["visible"])
        self.assertTrue(report["references_checked"])
        self.rows[0]["inspection"]["properties"].clear()
        self.rows.append(obj(2))
        with self.assertRaisesRegex(WorkspaceError, "AMBIGUOUS"):
            self.api.object_detail("Box")
        with self.assertRaisesRegex(WorkspaceError, "NOT_FOUND"):
            self.api.object_detail(999)

    def test_older_plugin_never_reports_verified_references(self):
        del self.rows[0]["inspection"]
        self.assertFalse(self.api.object_detail(1)["references_checked"])
        report = self.api.scene_diagnostics()
        self.assertFalse(report["passed"])
        self.assertEqual(report["unverified_references"], [1])

    def test_missing_script_component_and_reference(self):
        self.assertTrue(self.api.scene_diagnostics()["passed"])
        self.rows[0]["components"].append("(missing)")
        self.rows[0]["inspection"]["missing"] = [dict(component="Example", path="m_link", id=-22)]
        result = self.api.scene_diagnostics(required_components=["Transform", "Light"])
        self.assertFalse(result["passed"])
        gap = result["issues"][0]
        self.assertEqual(gap["absent_components"], ["Light"])
        self.assertEqual(gap["missing_scripts"], 1)
        self.assertEqual(gap["missing_references"][0]["id"], -22)

    def test_partial_page_empty_selection_and_missing_fields_are_not_clean(self):
        self.rows.append(obj(2))
        self.assertFalse(self.api.scene_diagnostics(limit=1)["passed"])
        self.assertFalse(self.api.scene_diagnostics(offset=1)["complete"])
        self.rows[0]["inspection"]["complete"] = False
        self.assertFalse(self.api.scene_diagnostics()["passed"])
        self.rows.clear()
        self.assertFalse(self.api.scene_diagnostics()["passed"])

    def test_visibility_not_camera_visibility(self):
        self.rows[0]["renderer"]["hidden"] = True
        self.assertFalse(self.api.object_detail(1)["object"]["visible"])
        self.rows[0].pop("renderer")
        self.assertIsNone(self.api.object_detail(1)["object"]["visible"])

    def test_bounds_touch_overlap_and_missing_from_single_rpc(self):
        self.rows.extend((obj(2, 1.5), obj(3, 2), obj(4, 100)))
        self.rows[3]["bounds"] = None
        report = self.api.intersections([1, 2, 3, 4])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(report["without_bounds"], [4])
        self.assertEqual(report["pairs"][0]["depth"], [.5, 2, 2])
        self.assertTrue(report["pairs"][1]["touching"])
        with self.assertRaises(ValueError):
            self.api.intersections([1, 1])
        self.rows[0]["bounds"]["size"][0] = -1
        with self.assertRaises(WorkspaceError):
            self.api.intersections([1, 2])

    def test_invalid_input_does_not_dispatch(self):
        for q in ({"id": True}, {"id": 0}, {"near": [0, 0, 0]}, {"parent": "x\n"}, {"eval": "x"}):
            with self.assertRaises(ValueError):
                self.api.search_objects(q)
        with self.assertRaises(ValueError):
            self.api.hierarchy(limit=41)
        with self.assertRaises(ValueError):
            self.api.object_detail(1, properties=["x"])
        with self.assertRaises(ValueError):
            self.api.intersections(range(20))
        self.assertFalse(self.calls)

    def test_wrong_or_malformed_scene_and_play_state_rejected(self):
        for change in ({"scene": "Assets/Wrong.unity"}, {"scene": "//X.unity"}, {"scene": "Assets/../X.unity"},
                       {"scene": ""}, {"projectRoot": str(self.ws.root / "Other")}, {"playing": 0},
                       {"is_playing": True}, {"isPlaying": True}, {"isChanging": True},
                       {"stale": True}, {"version": True}, {"results": []}):
            self.change = lambda d: d.update(change)
            with self.assertRaises(WorkspaceError):
                self.api.hierarchy()

    def test_error_empty_conflicting_and_truncated_receipts_rejected(self):
        for payload in (None, {}, {"structured_content": {}}, {"isError": True}, {"content": []},
                        {"content": [dict(type="text", text='{"success":true,"success":false}')]},
                        {"structured_truncated": True}, {"structured_content": {"success": True, "data": {}}}):
            self.wrap = lambda _: payload
            with self.assertRaises(WorkspaceError):
                self.api.hierarchy()
        self.wrap = lambda r: dict(structured_content=r, content=[dict(type="text", text="{}")])
        with self.assertRaises(WorkspaceError):
            self.api.hierarchy()
        self.wrap = lambda r: dict(content=[dict(type="text", text=json.dumps(r))])
        self.assertEqual(self.api.hierarchy()["matched"], 1)

    def test_custom_bridge_rejects_conflicting_metadata_on_all_envelopes(self):
        for flag in ({"errors": ["failed"]}, {"is_complete": False}, {"staleness": {"isStale": True}},
                     {"status": "pending"}, {"check_before_retry": True}, {"truncated": True},
                     {"is_partial": True}, {"connected": 1}, {"success": "true"}):
            for level in ("raw", "result", "data"):
                data = {"version": 1}
                result = {"success": True, "data": data}
                raw = {"tool": "execute_custom_tool", "structured_content": result}
                {"raw": raw, "result": result, "data": data}[level].update(flag)
                with self.subTest(flag=flag, level=level), self.assertRaises(WorkspaceError):
                    unity_scene_api.custom_tool_reply(raw)

    def test_shared_prefab_receipt_accepts_only_the_typed_source(self):
        result = {"success": True, "data": {"version": 1, "operation": "inspect", "rows": [{"status": "pending"}]}}
        raw = {"tool": "execute_custom_tool", "structured_content": result,
               "content": [{"type": "text", "text": json.dumps(result)}]}
        self.assertEqual(unity_scene_api.custom_tool_reply(raw), result)
        for extra in (dict(tool="execute_code"), dict(result=result), dict(data=result), dict(structuredContent=result)):
            with self.assertRaises(WorkspaceError):
                unity_scene_api.custom_tool_reply({**raw, **extra})

    def test_malformed_page_cannot_claim_completion(self):
        for update in (dict(matched=0), dict(matched=True), dict(truncated=True),
                       dict(objects=[{"id": 1}]), dict(objects=[obj(True)])):
            self.change = lambda d: d["results"][0].update(update)
            with self.assertRaises(WorkspaceError):
                self.api.hierarchy()

    def test_deadline_read_only_disconnected_no_follow_up(self):
        self.deadline = True
        with self.assertRaises(TimeoutError):
            self.api.hierarchy()
        self.deadline = False
        self.read_only = True
        with self.assertRaises(WorkspaceError):
            self.api.hierarchy()
        self.assertEqual(self.calls, [])
        self.read_only = False
        self.change = lambda _: (_ for _ in ()).throw(ConnectionError())
        with self.assertRaises(ConnectionError):
            self.api.object_detail(1)
        self.assertEqual(len(self.calls), 1)

    def test_local_preview_has_no_effect_and_whole_program_is_validated(self):
        program = json.loads(json.dumps(PROGRAM))
        report = self.api.plan_scene_edits(program, scene=SCENE)
        self.assertEqual(program, PROGRAM)
        self.assertEqual(report["effect"], "none")
        self.assertFalse(report["observed"])
        self.assertFalse(report["apply_enabled"])
        self.assertFalse(self.calls)
        for invalid in (dict(op="delete"), dict(op="transform", target=0, position=[1, 2, 3]),
                        dict(op="transform", target=1, position=[1, 2, float("nan")]),
                        dict(op="transform", target=1, local_scale=[1, 0, 1]),
                        dict(op="duplicate", key="box", target=2, name="Duplicate"),
                        dict(op="add_component", target=3, component="UserScript"),
                        dict(op="configure", target=3, component="BoxCollider", properties=dict(enabled=1)),
                        dict(op="create", key="bad", parent="later", name="Box"),
                        dict(op="place", target=1, surface=1), dict(op="align", targets=[1, 1], axis="y"),
                        dict(op="transform", target=1, position=[1, 2, 3], save=True)):
            with self.assertRaises(ValueError):
                self.api.plan_scene_edits(PROGRAM + [invalid], scene=SCENE, observe=True)
        self.assertEqual(self.calls, [])

    def test_confirmed_editor_ticket_once(self):
        self.change = lambda d: d.update(supportsUndoApply=True)
        p = self.api.plan_scene_edits(PROGRAM, scene=SCENE, observe=True)
        self.assertTrue(p["apply_enabled"])
        with self.assertRaises(ValueError):
            self.api.apply_scene_edits(p)
        result = self.api.apply_scene_edits(p, confirm=True)
        self.assertTrue(self.calls[-1]["confirm"])
        self.assertFalse(result["saved"])
        with self.assertRaises(WorkspaceError):
            self.api.apply_scene_edits(p, confirm=True)
        self.assertEqual(len(self.calls), 2)

    def test_changed_operations_never_reach_editor(self):
        self.change = lambda d: d.update(supportsUndoApply=True)
        p = self.api.plan_scene_edits(PROGRAM, scene=SCENE, observe=True)
        p["operations"] = [dict(op="create", key="rogue", name="Different")]
        with self.assertRaises(WorkspaceError):
            self.api.apply_scene_edits(p, confirm=True)
        self.assertEqual(len(self.calls), 1)

    def test_observed_plan_cannot_arm_release(self):
        report = self.api.plan_scene_edits(PROGRAM, scene=SCENE, observe=True)
        self.assertEqual(self.calls[0]["action"], "plan")
        self.assertTrue(report["observed"])
        report["apply_enabled"] = True
        with self.assertRaisesRegex(WorkspaceError, "DISABLED"):
            self.api.apply_scene_edits(report, confirm=True)
        with self.assertRaises(ValueError):
            self.api.apply_scene_edits(report, confirm=1)
        self.assertEqual(len(self.calls), 1)

    def test_scope_and_play_refuse_preview(self):
        with self.assertRaises(WorkspaceError):
            self.api.plan_scene_edits(PROGRAM, scene="Assets/Other.unity", observe=True)
        self.assertFalse(self.calls)
        self.change = lambda d: d.update(playing=True)
        with self.assertRaises(WorkspaceError):
            self.api.plan_scene_edits(PROGRAM, scene=SCENE, observe=True)

    def test_mock_ambiguous_effect_stops_without_read_retry_or_compensation(self):
        with patch.object(unity_scene_api, "_SCENE_EDITS_VERIFIED", True):
            report = self.api.plan_scene_edits(PROGRAM, scene=SCENE, observe=True)
            self.change = lambda d: d.update(ticket="0" * 32)
            with self.assertRaisesRegex(WorkspaceError, "UNITY_OUTCOME_UNKNOWN"):
                self.api.apply_scene_edits(report, confirm=True)
        self.assertEqual([c["action"] for c in self.calls], ["plan", "apply"])
        self.assertFalse(unity_scene_api._SCENE_EDITS_VERIFIED)

    def test_mock_accepted_batch_is_one_rpc_and_one_undo_no_save(self):
        with patch.object(unity_scene_api, "_SCENE_EDITS_VERIFIED", True):
            report = self.api.plan_scene_edits(PROGRAM, scene=SCENE, observe=True)
            applied = self.api.apply_scene_edits(report, confirm=True)
        self.assertEqual(applied["undo"], "Project Files scene edit")
        self.assertFalse(applied["saved"])
        self.assertEqual([c["action"] for c in self.calls], ["plan", "apply"])


class SceneEntry(unittest.IsolatedAsyncioTestCase):
    async def test_unified_code_mode_synthetic_bridge(self):
        from code_mode import run_code

        ws = SimpleNamespace(root=Path.cwd() / "Fixture", active_scope=lambda: ProjectScope(unity_scenes=(SCENE,)))
        calls = []

        async def rpc(name, args, **kwargs):
            self.assertEqual(name, "execute_custom_tool")
            self.assertEqual(args["tool_name"], "project_files_scene")
            calls.append(json.loads(args["parameters"]["request"]))
            return dict(structured_content=dict(success=True, data=dict(
                version=1, scene=SCENE, playing=False, results=[dict(matched=1, truncated=False, objects=[obj()])])))

        reply = await run_code(ws, 'result = unity.hierarchy(parent="Root", limit=2)',
                               bridge=SimpleNamespace(url="mock://editor", call_tool=rpc))
        self.assertEqual(reply["result"]["objects"][0]["parent"], -5)
        self.assertIsNone(reply["result"]["objects"][0]["parent_game_object_id"])
        self.assertEqual(reply["stats"]["unity_calls"], 1)
        self.assertEqual(calls[0]["scene"], SCENE)

