"""U05: synthetic ProjectFilesScene snapshots only, never an editor process."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from code_mode import SandboxError, run_code, run_unity_code
from diagnostics import ProjectRegistry
from project_scopes import ProjectScope
from scene_queries import SceneError, check_queries, check_results, run_scenario, scene_query

if __package__:
    from .test_mcp_contract import OfflineFixture
    from .test_project_workflow import Editor
else:
    from test_mcp_contract import OfflineFixture
    from test_project_workflow import Editor

SCENE = "Assets/Test.unity"
INVALID = "UNITY_SCENE_RESPONSE_INVALID"
CHANGED = "UNITY_SCENARIO_CONTEXT_CHANGED"


def scenario(base=5, play=2):
    checks = [{"key": "lamp", "name": f"lamp{i}", "count": i} for i in range(base + play)]
    return {"scene": SCENE, "checks": checks[:base], "play_checks": checks[base:]}


class Snapshots(unittest.TestCase):
    def setUp(self):
        self.scope = ProjectScope()
        self.ws = SimpleNamespace(root=Path.cwd() / "Fixture", active_scope=lambda: self.scope)
        self.calls = []
        self.playing = True
        self.mutate = lambda data: None

    def rpc(self, tool, args):
        self.assertEqual(tool, "execute_custom_tool")
        self.assertEqual(args["tool_name"], "project_files_scene")
        encoded = args["parameters"]["request"]
        self.assertLessEqual(len(encoded.encode("utf-16-le")), 64000)
        req = json.loads(encoded)
        self.calls.append(req)
        self.assertEqual(req["assets"], (self.ws.root / "Assets").as_posix())
        self.assertFalse(req["refresh"])
        self.assertLessEqual(len(req["queries"]), 12)
        results = []
        for query in req["queries"]:
            self.assertEqual(query["limit"], 1)
            self.assertEqual(query["fields"], [])
            self.assertNotIn("count_only", query)
            self.assertNotIn("count", query)
            count = int(query["name"][4:])
            results.append({"key": query.get("key"), "matched": count,
                            "objects": [{"id": 42}] if count else [], "truncated": count > 1})
        data = {"version": 1, "scene": SCENE, "results": results,
                "playing": self.playing, "generation": len(self.calls)}
        self.mutate(data)
        return {"success": True, "data": data}

    def evaluate(self, spec=None, **options):
        return run_scenario(self.rpc, self.ws, "fixture", scenario() if spec is None else spec, **options)

    def test_two_play_scenarios_equal_legacy_checks_with_four_to_two_synthetic_rpcs(self):
        specs = [scenario(), scenario()]
        for check in specs[1]["checks"]:
            check["count"] += 1
        old = []
        for spec in specs:
            rows = []
            for group in (spec["checks"], spec["play_checks"]):
                raw = scene_query(self.rpc, self.ws, check_queries(group), False)
                rows.extend(check_results(group, raw)["checks"])
            old.append(rows)
        self.assertEqual(len(self.calls), 4)
        self.calls.clear()
        current = [self.evaluate(spec, require_play=True) for spec in specs]
        self.assertEqual(len(self.calls), 2)
        self.assertEqual([row["checks"] for row in current], old)
        self.assertEqual([row["passed"] for row in current], [True, False])
        self.assertEqual([sum(c["passed"] for c in r["checks"]) for r in current], [7, 2])
        for req, report in zip(self.calls, current):
            self.assertEqual(req["scene"], SCENE)
            self.assertEqual(len(req["queries"]), 7)
            self.assertEqual(report["checked"], report["expected_checks"])
            self.assertEqual(report["coverage"], "complete")
            self.assertEqual(report["snapshot_count"], 1)
            self.assertTrue(report["single_snapshot"])
            self.assertNotIn("skipped_play_checks", report)

    def test_duplicate_keys_matched_not_length_and_position_preserved(self):
        spec = scenario(10, 2)
        before = json.dumps(spec)
        report = self.evaluate(spec)
        self.assertEqual(json.dumps(spec), before)
        self.assertTrue(report["passed"])
        self.assertEqual([row["key"] for row in report["checks"]], ["lamp"] * 12)
        self.assertEqual([row["actual"] for row in report["checks"]], list(range(12)))
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("objects", json.dumps(report))

    def test_split_play_snapshots_are_counted_and_need_not_share_index_generation(self):
        observed = []

        def with_context(data):
            data.update(projectRoot=str(self.ws.root), instance_id="editor-7")

        self.mutate = with_context
        report = self.evaluate(scenario(9, 4), observe=lambda page, data: observed.append(
            (len(page), data["generation"])))
        self.assertEqual(observed, [(9, 1), (4, 2)])
        self.assertEqual(report["snapshot_count"], 2)
        self.assertFalse(report["single_snapshot"])
        self.assertEqual(report["coverage"], "complete")
        self.assertTrue(report["passed"])
        self.assertEqual(report["checked"], 13)
        self.assertTrue(all(req["scene"] == SCENE for req in self.calls))

    def test_edit_preserves_legacy_assertions_and_skips_all_play_conditions(self):
        self.playing = False
        for size in (5, 12):
            spec = scenario(size, 2)
            spec["play_checks"][0]["count"] = 700
            for require in (False, True):
                with self.subTest(size=size, require=require):
                    self.calls.clear()
                    report = self.evaluate(spec, require_play=require)
                    self.assertEqual(len(self.calls), 1)
                    self.assertEqual(report["checked"], size)
                    self.assertEqual(report["expected_checks"], size + 2)
                    self.assertEqual(report["skipped_play_checks"], 2)
                    self.assertEqual(report["skipped"], 2)
                    self.assertEqual(report["coverage"], "partial")
                    self.assertEqual(report["passed"], not require)
                    self.assertEqual(report["code"], "UNITY_PLAY_REQUIRED" if require else "UNITY_SCENARIO_PARTIAL")
                    self.assertFalse(report["playing"])

    def test_missing_or_unconfirmed_mode_never_fabricates_runtime_counts(self):
        for mode in ("missing", None, 0, 1, "true"):
            with self.subTest(mode=mode):
                def old(data):
                    if mode == "missing":
                        data.pop("playing")
                    else:
                        data["playing"] = mode
                    for row in data["results"]:
                        row.pop("key")

                self.mutate = old
                report = self.evaluate()
                self.assertIsNone(report["playing"])
                self.assertEqual(report["coverage"], "partial")
                self.assertTrue(report["passed"])
                self.assertEqual([r["actual"] for r in report["checks"]], list(range(5)))
                self.assertEqual(report["skipped_play_checks"], 2)
                required = self.evaluate(require_play=True)
                self.assertFalse(required["passed"])
                self.assertEqual(required["code"], "UNITY_PLAY_REQUIRED")

    def test_required_runtime_assertions_must_be_declared(self):
        report = self.evaluate(scenario(3, 0), require_play=True)
        self.assertFalse(report["passed"])
        self.assertEqual(report["code"], "UNITY_PLAY_REQUIRED")
        self.assertEqual(report["coverage"], "partial")

    def test_oversized_request_measured_in_utf16_splits_before_rpc(self):
        spec = scenario(5, 2)
        for row in spec["checks"] + spec["play_checks"]:
            for field in ("path", "component", "prefix", "parent", "source_component"):
                row[field] = "\U0001F332" * 475
        self.assertLess(len(json.dumps(spec, ensure_ascii=False)), 32000)
        report = self.evaluate(spec)
        self.assertEqual(report["snapshot_count"], 2)
        self.assertTrue(report["passed"])

    def test_large_base_group_never_treated_as_play_only(self):
        self.playing = False
        report = self.evaluate(scenario(13, 1))
        self.assertEqual([len(req["queries"]) for req in self.calls], [12, 1])
        self.assertEqual(report["checked"], 13)
        self.assertEqual(report["skipped"], 1)

    def test_context_switch_rejects_split_result(self):
        for field, first, second in (
            ("playing", True, False), ("playing", True, None), ("scene", SCENE, "Assets/Other.unity"),
            ("instance_id", "A", "B"), ("instance_id", "A", None),
            ("projectRoot", str(self.ws.root), str(self.ws.root.parent)),
            ("assets", str(self.ws.root / "Assets"), str(self.ws.root.parent / "Assets")),
        ):
            with self.subTest(field=field, second=second):
                self.calls.clear()
                self.mutate = lambda data: data.update({field: first if len(self.calls) == 1 else second})
                with self.assertRaises(SceneError) as exc:
                    self.evaluate(scenario(12, 1))
                self.assertEqual(exc.exception.code, CHANGED)
                self.assertEqual(len(self.calls), 2)

    def test_wrong_scene_project_or_revoked_scope_stops_at_first_response(self):
        for change in (
            lambda data: data.update(scene="Assets/Other.unity"),
            lambda data: data.update(project_root=str(self.ws.root.parent)),
            lambda data: setattr(self, "scope", ProjectScope(excluded_dirs=("Assets",))),
        ):
            self.calls.clear()
            self.mutate = change
            with self.assertRaises(SceneError) as exc:
                self.evaluate(scenario(12, 1))
            self.assertEqual(exc.exception.code, CHANGED)
            self.assertEqual(len(self.calls), 1)

    def test_excluded_manifest_scene_and_malformed_checks_block_before_any_rpc(self):
        for invalid in (
            {}, {"checks": []}, {"scene": "../Other.unity"}, {"scene": "/Assets/Test.unity"},
            {"scene": "Assets/../Other.unity"}, {"scene": "Assets/dir./Other.unity"},
            {"play_checks": {}}, {"play_checks": [{"count": True}]},
            {"play_checks": [{"count": -1}]}, {"checks": [{"count": 1, "links": "in"}]},
            {"play_checks": [{"count": 1, "offset": 0}]}, {"checks": [{"count": 1, "typo": True}]},
            scenario(13, 12),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.evaluate({**scenario(), **invalid} if invalid else {})
        with self.assertRaises(ValueError):
            self.evaluate(require_play=1)
        for scope in (ProjectScope(excluded_dirs=("Assets",)),
                      ProjectScope(unity_scenes=("Assets/Other.unity", "Assets/Other2.unity"))):
            self.scope = scope
            with self.assertRaises(SceneError) as exc:
                self.evaluate()
            self.assertEqual(exc.exception.code, CHANGED)
        self.assertEqual(self.calls, [])

    def test_invalid_results_never_become_zero_or_partial_passes(self):
        for change in (
            lambda data: data.update(version=True), lambda data: data.update(results={}),
            lambda data: data["results"].pop(), lambda data: data["results"].reverse(),
            lambda data: data["results"][0].pop("matched"),
            lambda data: data["results"][0].update(matched=False),
            lambda data: data["results"][0].update(matched=-1),
            lambda data: data["results"][0].update(success=False),
            lambda data: data["results"][0].update(error="bad query"),
            lambda data: data.update(stale=True), lambda data: data.update(success=False),
        ):
            self.mutate = change
            with self.assertRaises(SceneError) as exc:
                self.evaluate()
            self.assertEqual(exc.exception.code, INVALID)

    def test_plugin_rejection_is_not_an_instruction_to_probe_or_retry(self):
        calls = []

        def denied(tool, args):
            calls.append(tool)
            return {"success": False, "message": "private response"}

        with self.assertRaises(SceneError) as exc:
            run_scenario(denied, self.ws, "fixture", scenario(12, 2))
        self.assertEqual(exc.exception.code, INVALID)
        self.assertNotIn("private response", str(exc.exception))
        self.assertEqual(calls, ["execute_custom_tool"])

    def test_legacy_check_scene_limit_remains_twelve(self):
        with self.assertRaises(ValueError):
            check_queries(scenario(13, 0)["checks"])
        self.assertEqual(len(check_queries(scenario(12, 0)["checks"])), 12)


class CounterPlugin(Editor):
    playing = True

    async def call_tool(self, name, args, **kwargs):
        reply = await super().call_tool(name, args, **kwargs)
        if name == "execute_custom_tool":
            data = reply["structured_content"]["data"]
            data["playing"] = self.playing
            for q, row in zip(self.requests[-1]["queries"], data["results"]):
                row["matched"] = int(q["name"][4:])
        return reply


class CodeModeScenario(OfflineFixture):
    def setUp(self):
        super().setUp()
        self.editor = CounterPlugin()
        positive = dict(scenario(), views=["front"])
        alternative = scenario()
        for row in alternative["checks"]:
            row["count"] += 1
        data = {"version": 1, "scenarios": {"positive": positive, "alternative": alternative,
                                            "split": scenario(12, 1), "empty": scenario(1, 0)},
                "views": {"front": {"view_position": [0, 1, 2], "view_target": [0, 0, 0]}}}
        self.manifest = self.root / "ProjectFiles.json"
        self.manifest.write_text(json.dumps(data), encoding="utf8")

    async def test_public_path_pair_and_legacy_binding_have_no_extra_rpc(self):
        telemetry = {}
        reply = await run_code(self.ws, "[unity.test_scenario('positive', require_play=True), "
                               "unity.test_scenario('alternative', False, 'Fixture')]",
                               bridge=self.editor, telemetry_sink=telemetry)
        self.assertEqual([r["passed"] for r in reply["result"]], [True, False])
        self.assertEqual([r["checked"] for r in reply["result"]], [7, 7])
        self.assertEqual([len(req["queries"]) for req in self.editor.requests], [7, 7])
        self.assertEqual(reply["stats"]["unity_calls"], 2)
        self.assertEqual(len(telemetry["scene_queries"]), 2)
        self.assertEqual(self.editor.poses, [])
        legacy = await run_unity_code(self.ws, self.editor, "unity.test_scenario('split')")
        self.assertTrue(legacy["result"]["passed"])
        self.assertEqual(legacy["result"]["snapshot_count"], 2)
        self.assertEqual(legacy["stats"]["unity_calls"], 2)

    async def test_a02_optional_required_and_known_verdicts(self):
        app = self.server(unity=True, editor=self.editor)
        for playing, scenario_name, require, status, verdict, code, error in (
            (True, "positive", True, "ok", "passed", None, False),
            (True, "alternative", False, "failed", "failed", "UNITY_SCENARIO_CHECK_FAILED", True),
            (False, "positive", False, "partial", "incomplete", "UNITY_SCENARIO_PARTIAL", False),
            (False, "positive", True, "partial", "incomplete", "UNITY_PLAY_REQUIRED", True),
            (True, "empty", True, "partial", "incomplete", "UNITY_PLAY_REQUIRED", True),
        ):
            with self.subTest(mode=playing, name=scenario_name, required=require):
                self.editor.playing = playing
                reply = await app.call_tool("run_code", {
                    "code": f"unity.test_scenario({scenario_name!r}, require_play={require!r})",
                    "outcome_version": 1,
                })
                result = reply.structuredContent
                outcome = result["outcome"]
                self.assertEqual((outcome["status"], outcome["verification"]), (status, verdict))
                self.assertEqual(outcome["effect"], "none")
                self.assertEqual(reply.isError, error)
                self.assertEqual(result["result"]["passed"], not error)
                self.assertEqual([i["code"] for i in outcome["issues"]], [code] if code else [])
                self.assertEqual(result["stats"]["unity_calls"], 1)
        self.assertEqual(self.editor.poses, [])

    async def test_capture_only_when_requested_and_no_capture_if_context_invalid(self):
        app = self.server(unity=True, editor=self.editor)
        for scene in (SCENE, "Assets/Other.unity"):
            self.editor.scene = scene
            result = await app.call_tool("run_code", {
                "code": "unity.test_scenario('positive', capture=True)", "outcome_version": 1,
            })
            if scene == SCENE:
                self.assertEqual([b.type for b in result.content], ["text", "image"])
                self.assertEqual(result.structuredContent["result"]["frames"][0]["image"], 1)
            else:
                self.assertTrue(result.isError)
                self.assertEqual(result.structuredContent["outcome"]["issues"][0]["code"], CHANGED)
            self.assertEqual(len(self.editor.poses), 1)

    async def test_invalid_flags_scope_and_oversize_manifest_send_nothing(self):
        for script, opts in [
            ("unity.test_scenario('positive', require_play=1)", {}),
            ("unity.test_scenario('positive', False, '', True)", {}),
            ("unity.test_scenario('positive')", {"registry": ProjectRegistry(self.ws, default_read_only=True)}),
        ]:
            with self.assertRaises(SandboxError):
                await run_code(self.ws, script, bridge=self.editor, **opts)
        self.ws.set_scope(ProjectScope(excluded_dirs=("Assets",)))
        with self.assertRaises(SceneError):
            await run_code(self.ws, "unity.test_scenario('positive')", bridge=self.editor)
        self.ws.set_scope(ProjectScope())
        self.manifest.write_text(" " * 32001 + "{}", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "too large"):
            await run_code(self.ws, "unity.test_scenario('positive')", bridge=self.editor)
        self.assertEqual(self.editor.requests, [])
        self.assertEqual(self.editor.poses, [])
