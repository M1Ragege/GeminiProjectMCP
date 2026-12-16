"""Synthetic Unity Play sessions only. No editor, desktop input or game workspace."""
from contextlib import contextmanager
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import outcomes
from project_scopes import ProjectScope, scope_root_key
from unity_compile import parse_console
import unity_playtest as api
from workspace import WorkspaceError


SCENE = "Assets/ProjectFiles-TestLab/Play.unity"
INSTANCE = "editor-one"
EXISTS = dict(op="exists", path="Ball", equals=True)
CLICK = dict(op="click", path="Canvas/Go")
PUSH = dict(op="impulse", path="Ball", vector=[1, 0, 0])


def workspace():
    return SimpleNamespace(root=Path.cwd() / "Fixture",
                           active_scope=lambda: ProjectScope(unity_scenes=(SCENE,)))


class Fixture:
    def __init__(self):
        self.ws = workspace()
        self.now = 0
        self.readonly = False
        self.playing = True
        self.paused = False
        self.changing = False
        self.instance = INSTANCE
        self.generation = 0
        self.step = lambda data: None
        self.sample = parse_console([], limit=8)
        self.calls = []
        self.deadlines = []
        self.stop = None
        self.driver = Driver(self)
        self.api = api.build_playtest_api(
            resolve=lambda project, path: self.ws, readonly=lambda ws: self.readonly,
            check=self.check, call=self.call, fresh=self.fresh, console=self.console, bounded=self.bounded,
            driver=self.driver, clock=lambda: self.now, sleep=self.sleep, fatal=RuntimeError)["playtest"]

    @contextmanager
    def bounded(self, deadline):
        self.deadlines.append(deadline)
        try:
            yield
        finally:
            self.deadlines.pop()

    def check(self):
        if self.stop:
            raise self.stop

    def sleep(self, seconds):
        self.now += seconds

    def fresh(self, uri, deadline):
        assert self.deadlines == [deadline]
        self.calls.append(uri)
        if uri == "mcpforunity://project/info":
            return dict(projectRoot=str(self.ws.root), instance_id=INSTANCE)
        assert uri == "mcpforunity://editor/state"
        play = dict(is_playing=self.playing, is_changing=self.changing, is_paused=self.paused)
        return dict(instance_id=self.instance, editor=dict(play_mode=play, active_scene=dict(path=SCENE)))

    def call(self, name, args):
        assert name == "execute_custom_tool" and args["tool_name"] == "project_files_scene"
        request = json.loads(args["parameters"]["request"])
        assert request["scene"] == SCENE and request["refresh"] is True
        assert request["assets"] == (self.ws.root / "Assets").as_posix()
        self.calls.append(name)
        self.generation += 1
        groups = []
        for q in request["queries"]:
            path = q["path"]
            present = not (path == "New" and self.generation == 1 or path == "Old" and self.generation == 2)
            props = [dict(path=key, available=True, kind="Integer", value=self.generation)
                     for key in q.get("properties", [])]
            obj = dict(id={"New": 8, "Old": 9}.get(path, 7), path=path, name=path, active=True, activeInHierarchy=True,
                       components=["Transform", "Rigidbody", "Health"], position=[self.generation, 0, 0],
                       colliders=[dict(type="BoxCollider", enabled=True, trigger=False)],
                       inspection=dict(complete=True, missing=[], properties=props))
            groups.append(dict(key=q["key"], matched=int(present), truncated=False, objects=[obj] if present else []))
        data = dict(version=1, scene=SCENE, playing=True, generation=self.generation, rebuilt=True, results=groups)
        self.step(data)
        return dict(success=True, data=data)

    def console(self, args):
        assert args == dict(action="get", count="8", types=["error"], include_stacktrace=True, format="detailed")
        self.calls.append("read_console")
        return {}, self.sample

    def run(self, checks=(EXISTS,), mode="observe", **kwargs):
        return self.api(checks, mode=mode, project="Fixture", scene=SCENE, **kwargs)


class Driver:
    """Mock an independently isolated, lease-enforcing driver. Never installed at runtime."""
    def __init__(self, fixture):
        self.fixture = fixture
        self.events = []
        self.authorized = True
        self.fail = ""
        self.restored = True

    def emit(self, event, nonce, **kwargs):
        self.events.append(event)
        if self.fail == event:
            raise OSError("secret=never publish")
        return dict(lease=nonce, scene=SCENE, instance=INSTANCE, root=scope_root_key(self.fixture.ws.root), **kwargs)

    def reserve(self, ws, scene, identity, nonce, deadline):
        return self.emit("reserve", nonce, isolated=True, authorized=self.authorized, exclusive=True, clean=True)

    def start(self, nonce, deadline):
        self.fixture.playing = True
        return self.emit("start", nonce, started=True)

    def perform(self, nonce, index, action, deadline):
        return self.emit(action["op"], nonce, op=action["op"], index=index, applied=True)

    def capture(self, nonce, index, deadline):
        return self.emit("frame", nonce, attached=True, index=index, image=index + 1)

    def finish(self, nonce, deadline):
        self.fixture.playing = False
        return self.emit("finish", nonce, stopped=True, restored=self.restored)


class Playtest(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()

    def test_plan_local_only(self):
        r = self.fx.run(mode="plan", actions=[CLICK, PUSH], frames=4)
        self.assertIsNone(r["passed"])
        self.assertFalse(r["run_enabled"])
        self.assertEqual(r["status"], "planned")
        self.assertEqual(self.fx.calls, [])
        self.assertEqual(self.fx.driver.events, [])

    def test_fail_closed_default_no_rpc(self):
        for args in [dict(mode="run"), dict(actions=[CLICK]), dict(frames=1)]:
            result = self.fx.run(**args)
            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["passed"])
        self.assertEqual(self.fx.calls, [])
        self.assertEqual(self.fx.driver.events, [])

    def test_malformed_program_no_partial_execution(self):
        for args in [
            dict(checks=[]), dict(checks=[EXISTS] * 13), dict(timeout=True), dict(interval_ms=-1),
            dict(frames=5), dict(frames=False), dict(mode="execute"), dict(checks=[dict(EXISTS, path="../x")]),
            dict(checks=[dict(EXISTS, equals=1)]), dict(checks=[dict(EXISTS, code="eval")]),
            dict(actions=[dict(op="execute", path="x")]), dict(actions=[CLICK] * 5),
            dict(actions=[dict(PUSH, vector=[0, True, 1])]), dict(actions=[dict(PUSH, vector=[1, float("nan"), 0])]),
            dict(checks=[dict(op="changed", path="Ball", component="Health", property="x()")]),
        ]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.fx.run(**args)
        self.assertEqual(self.fx.calls, [])

    def test_workspace_scene_and_permission_are_enforced(self):
        with self.assertRaises(WorkspaceError):
            self.fx.api([EXISTS], mode="observe", project="Fixture", scene="Assets/Other.unity")
        self.fx.readonly = True
        self.assertEqual(self.fx.run()["code"], "UNITY_PLAY_ACCESS_DENIED")
        self.assertFalse(self.fx.calls)

    def test_two_snapshots_for_whole_program_no_action_or_stop(self):
        checks = [EXISTS, dict(op="appeared", path="New"), dict(op="removed", path="Old"),
                  dict(op="active", path="Ball", equals=True), dict(op="component", path="Ball",
                                                                      component="Rigidbody", equals=True),
                  dict(op="collider", path="Ball", equals=True),
                  dict(op="value", path="Ball", component="Health", property="life", equals=2),
                  dict(op="changed", path="Ball", component="Health", property="life"),
                  dict(op="moved", path="Ball", minimum=.5), dict(op="rigidbody_moved", path="Ball", minimum=1)]
        r = self.fx.run(checks)
        self.assertTrue(r["passed"], r)
        self.assertEqual(len(r["checks"]), 10)
        self.assertEqual(self.fx.calls.count("execute_custom_tool"), 2)
        self.assertEqual(self.fx.calls.count("read_console"), 1)
        self.assertEqual(self.fx.driver.events, [])
        self.assertFalse(r["started"] or r["stopped"])
        self.assertIsNone(r["restored"])
        self.assertAlmostEqual(self.fx.now, .2)

    def test_assertion_failure_and_outcomes(self):
        collector = outcomes.OutcomeCollector()
        token = outcomes._ACTIVE.set(collector)
        try:
            r = self.fx.run([dict(EXISTS, equals=False)])
        finally:
            outcomes._ACTIVE.reset(token)
        self.assertEqual(r["status"], "failed")
        self.assertFalse(r["passed"])
        self.assertEqual(collector.finish()["verification"], "failed")
        self.assertEqual(collector.finish()["effect"], "none")

    def test_missing_ambiguous_or_replaced_evidence_never_passes(self):
        def ambiguous(data):
            group = data["results"][0]
            group["objects"].append(dict(group["objects"][0], id=99))
            group["matched"] = 2

        for step in [ambiguous, lambda d: d["results"][0]["objects"][0].update(id=d["generation"]),
                     lambda d: d["results"][0]["objects"][0].pop("inspection")]:
            fx = Fixture()
            fx.step = step
            r = fx.run([dict(op="changed", path="Ball", component="Health", property="life")])
            self.assertEqual(r["status"], "incomplete")
            self.assertIsNone(r["checks"][0]["passed"])

    def test_boolean_is_not_one_and_scalar_kind_is_checked(self):
        check = dict(op="value", path="Ball", component="Health", property="live", equals=1)
        self.fx.step = lambda d: d["results"][0]["objects"][0]["inspection"]["properties"][0].update(
            kind="Boolean", value=True)
        self.assertEqual(self.fx.run([check])["status"], "failed")

    def test_edit_paused_transition_wrong_instance_never_sample(self):
        for key, value in [("playing", False), ("paused", True), ("changing", True), ("instance", "other")]:
            fx = Fixture()
            setattr(fx, key, value)
            self.assertFalse(fx.run()["ready"])
            self.assertNotIn("execute_custom_tool", fx.calls)
            self.assertFalse(fx.driver.events)

    def test_scene_change_readonly_switch_and_same_generation(self):
        for step in [lambda d: d.update(generation=1), lambda d: d.update(scene="Assets/Other.unity"),
                     lambda d: d.update(playing=False), lambda d: d.update(stale=True),
                     lambda d: d.update(rebuilt=False), lambda d: d.update(instanceId="other"),
                     lambda d: d["results"][0].update(key="wrong"), lambda d: d.update(version=True),
                     lambda d: d["results"][0].update(truncated=True)]:
            fx = Fixture()
            fx.step = step
            self.assertFalse(fx.run()["passed"])
        self.fx.step = lambda d: setattr(self.fx, "readonly", True)
        self.assertEqual(self.fx.run()["code"], "UNITY_PLAY_ACCESS_DENIED")
        self.assertEqual(self.fx.generation, 1)

    def test_conflicting_same_object_rows_or_live_flags_cannot_pass(self):
        for step in [lambda d: d["results"][1]["objects"][0].update(id=9),
                     lambda d: d["results"][0]["objects"][0].update(active=False),
                     lambda d: d.update(isPlaying=False), lambda d: d.update(isPaused=True),
                     lambda d: d.update(isCompiling=True), lambda d: d.update(isChanging=True)]:
            fx = Fixture()
            fx.step = step
            self.assertFalse(fx.run([EXISTS, EXISTS])["passed"])

    def test_conflicting_replies_for_one_property_never_verify(self):
        a = dict(op="value", path="Ball", component="Health", property="hp", equals=2)

        def field(d, i):
            return d["results"][i]["objects"][0]["inspection"]["properties"][0]

        for corrupt in [
            lambda d: field(d, 1).update(value=3),
            lambda d: field(d, 1).update(kind="Enum"),
            lambda d: field(d, 1).update(available=False),
            lambda d: field(d, 1).update(value=float(field(d, 0)["value"])),
            lambda d: field(d, 1).pop("value"),
            lambda d: d["results"][1]["objects"][0]["inspection"]["properties"].clear(),
        ]:
            with self.subTest(corrupt=corrupt):
                fx = Fixture()
                fx.step = lambda d: corrupt(d) if d["generation"] == 2 else None
                report = fx.run([a, dict(a, equals=3)])
                self.assertFalse(report["passed"])
                self.assertEqual(report["code"], "UNITY_PLAY_EVIDENCE_INVALID")
                self.assertEqual(report["checks"], [])
                self.assertNotIn("read_console", fx.calls)
                self.assertEqual(fx.generation, 2)
                self.assertFalse(fx.driver.events)

    def test_agreeing_replies_independent_fields_and_changes_across_snapshots(self):
        a = dict(op="value", path="Ball", component="Health", property="hp", equals=2)

        def distinct(d):
            d["results"][2]["objects"][0]["inspection"]["properties"][0].update(value=7)
            d["results"][3]["objects"][0]["inspection"]["properties"][0].update(value=8)

        self.fx.step = distinct
        rows = [a, a, dict(a, property="stamina", equals=7), dict(a, component="Rigidbody", equals=8),
                dict(op="changed", path="Ball", component="Health", property="hp")]
        r = self.fx.run(rows)
        self.assertTrue(r["passed"], r)
        self.assertEqual(r["checks"][-1]["before"], 1)
        self.assertEqual(r["checks"][-1]["actual"], 2)

    def test_property_absent_in_all_replies_is_incomplete(self):
        a = dict(op="value", path="Ball", component="Health", property="hp", equals=2)

        def absent(d):
            for row in d["results"]:
                row["objects"][0]["inspection"]["properties"].clear()

        self.fx.step = absent
        r = self.fx.run([a, a])
        self.assertEqual(r["code"], "UNITY_PLAY_CHECK_INCOMPLETE")
        self.assertEqual([row["passed"] for row in r["checks"]], [None, None])

    def test_console_redacts_sensitive_text_and_extracts_bounded_stack(self):
        self.fx.sample = parse_console([dict(type="Exception", message="Bearer never_publish",
                                            stackTrace="Play() (at Assets/Ball.cs:17)")], limit=8)
        r = self.fx.run()
        self.assertEqual(r["code"], "UNITY_PLAY_CONSOLE_REVIEW")
        self.assertNotIn("never_publish", str(r))
        self.assertEqual(r["console"]["errors"][0]["frames"], [dict(file="Ball.cs", line=17)])

    def test_unknown_partial_or_misattributed_console_not_clean(self):
        for value in [None, dict(entries=[], total=3), dict(entries=[], instance_id="other")]:
            fx = Fixture()
            fx.sample = parse_console(value, limit=8)
            self.assertFalse(fx.run()["passed"])

    def test_timeout_cancellation_and_fatal_budget(self):
        for exc, code in [(InterruptedError(), "UNITY_PLAY_CANCELLED"), (TimeoutError(), "UNITY_PLAY_TIMEOUT")]:
            fx = Fixture()
            fx.step = lambda d: setattr(fx, "stop", exc)
            self.assertEqual(fx.run()["code"], code)
            self.assertEqual(fx.generation, 1)
            self.assertFalse(fx.deadlines)
        self.fx.step = lambda d: setattr(self.fx, "stop", RuntimeError("budget"))
        with self.assertRaisesRegex(RuntimeError, "budget"):
            self.fx.run()

    def test_local_timeout_never_returns_a_late_pass(self):
        self.fx.step = lambda d: setattr(self.fx, "now", 2.0)
        self.assertEqual(self.fx.run(timeout=1)["code"], "UNITY_PLAY_TIMEOUT")
        self.assertEqual(self.fx.generation, 1)


@patch.object(api, "_OWNED_PLAY_VERIFIED", True)
class OwnedPlaytest(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()
        self.fx.playing = False
        self.driver = self.fx.driver

    def test_lease_actions_series_and_verified_edit_return(self):
        r = self.fx.run(mode="run", actions=[CLICK, PUSH], frames=2)
        self.assertTrue(r["passed"], r)
        self.assertTrue(r["started"] and r["stopped"] and r["restored"])
        self.assertEqual(self.driver.events, ["reserve", "start", "click", "impulse", "frame", "frame", "finish"])
        self.assertEqual(r["frames"], [1, 2])
        self.assertTrue(r["check_before_retry"])

    def test_unowned_existing_play_never_stopped(self):
        self.fx.playing = True
        self.assertEqual(self.fx.run(mode="run")["code"], "UNITY_PLAY_EDIT_REQUIRED")
        self.assertFalse(self.driver.events)

    def test_missing_authority_never_starts(self):
        self.driver.authorized = False
        self.assertEqual(self.fx.run(mode="run")["code"], "UNITY_PLAY_AUTHORITY_REQUIRED")
        self.assertEqual(self.driver.events, ["reserve"])

    def test_disposable_lease_for_another_project_cannot_start(self):
        reserve = self.driver.reserve
        self.driver.reserve = lambda *a: dict(reserve(*a), root="other")
        r = self.fx.run(mode="run")
        self.assertEqual(r["code"], "UNITY_PLAY_OWNERSHIP_UNKNOWN")
        self.assertEqual(self.driver.events, ["reserve"])

    def test_missing_start_ack_does_not_retry_or_guess_stop(self):
        self.driver.fail = "start"
        report = self.fx.run(mode="run")
        self.assertIsNone(report["started"])
        self.assertEqual(report["effect"], "unknown")
        self.assertNotIn("never publish", str(report))
        self.assertEqual(self.driver.events, ["reserve", "start"])

    def test_action_error_cleaned_up_once_without_replay(self):
        self.driver.fail = "click"
        report = self.fx.run(mode="run", actions=[CLICK, PUSH])
        self.assertTrue(report["restored"])
        self.assertEqual(report["effect"], "unknown")
        self.assertEqual(self.driver.events, ["reserve", "start", "click", "finish"])

    def test_changed_instance_aborts_owned_operations(self):
        self.fx.step = lambda d: setattr(self.fx, "instance", "other")
        r = self.fx.run(mode="run", actions=[PUSH])
        self.assertEqual(self.driver.events, ["reserve", "start"])
        self.assertIsNone(r["stopped"])
        self.assertEqual(r["effect"], "unknown")

    def test_no_restore_proof_even_when_stopped(self):
        self.driver.restored = False
        r = self.fx.run(mode="run")
        self.assertTrue(r["stopped"])
        self.assertFalse(r["restored"])
        self.assertEqual(r["code"], "UNITY_PLAY_RESTORE_UNVERIFIED")

    def test_duplicate_slot_or_bogus_frame_lease_cannot_count(self):
        for bad in [dict(image=1), dict(image=True), dict(lease="wrong")]:
            fx = Fixture()
            fx.playing = False
            capture = fx.driver.capture
            fx.driver.capture = lambda *args: {**capture(*args), **bad}
            r = fx.run(mode="run", frames=2)
            self.assertFalse(r["passed"])
            self.assertTrue(r["restored"])

    def test_unconfirmed_stop_no_second_attempt(self):
        self.driver.fail = "finish"
        r = self.fx.run(mode="run")
        self.assertEqual(self.driver.events.count("finish"), 1)
        self.assertEqual(r["effect"], "unknown")
        self.assertIsNone(r["stopped"])
        self.assertIsNone(r["restored"])


class CodeModeEntry(unittest.IsolatedAsyncioTestCase):
    async def test_public_observer_with_synthetic_editor(self):
        from code_mode import run_code

        fx = Fixture()
        fx.deadlines.append(9)

        async def resource(uri, **kwargs):
            data = fx.fresh(uri, 9)
            return dict(uri=uri, contents=[dict(text=json.dumps(dict(success=True, data=data)))])

        async def rpc(name, args, **kwargs):
            if name == "read_console":
                fx.console(args)
                return dict(structured_content=dict(success=True, data=[]))
            return dict(structured_content=fx.call(name, args))

        bridge = SimpleNamespace(url="mock://editor", call_tool=rpc, read_resource=resource)
        code = (f"result = unity.playtest([{EXISTS!r}], project='Fixture', scene={SCENE!r}, "
                "interval_ms=1, mode='observe')")
        reply = await run_code(fx.ws, code, bridge=bridge)
        self.assertTrue(reply["result"]["passed"], reply)
        self.assertEqual(fx.generation, 2)
        self.assertEqual(fx.calls.count("read_console"), 1)
        self.assertFalse(fx.driver.events)


class EditorLifecycle(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()
        self.fx.playing = False
        self.events = []
        self.editor = "a" * 32
        self.disconnect = False
        self.read = self.fx.fresh
        self.fx.api = api.build_playtest_api(
            resolve=lambda project, path: self.fx.ws, readonly=lambda ws: self.fx.readonly,
            check=self.fx.check, call=self.rpc, fresh=self.resource, console=self.fx.console,
            bounded=self.fx.bounded, clock=lambda: self.fx.now, sleep=self.fx.sleep,
            editor_lifecycle=True)["playtest"]

    def resource(self, uri, deadline):
        if self.disconnect:
            self.disconnect = False
            raise OSError("domain reload")
        data = self.read(uri, deadline)
        data.pop("instance_id")
        if uri.endswith("/state"):
            data["unity"] = {"instance_id": self.fx.instance}
        return data

    def rpc(self, name, args):
        request = json.loads(args["parameters"]["request"])
        if args["tool_name"] == "project_files_scene":
            self.assertEqual(request["playLease"], self.lease)
            return self.fx.call(name, args)
        self.assertEqual(args["tool_name"], "project_files_playtest")
        action = request["action"]
        self.events.append(action)
        if action == "prepare":
            self.lease = request["lease"]
        else:
            self.assertEqual(request["lease"], self.lease)
        if action in ("start", "finish"):
            self.fx.playing = action == "start"
            self.disconnect = True
        phase = dict(prepare="prepared", start="queued", finish="finishing",
                     status="playing" if self.fx.playing else "ended")[action]
        return dict(success=True, data=dict(version=1, phase=phase, editor=self.editor,
                    lease=self.lease, assets=request["assets"], scene=SCENE, dirty=True, roots=3,
                    restored=phase == "ended"))

    def test_nested_identity_reload_and_return(self):
        r = self.fx.run(mode="run")
        self.assertTrue(r["passed"] and r["restored"] and r["stopped"], r)
        self.assertTrue(r["scene_dirty_after"])
        self.assertEqual(self.events[:3], ["prepare", "start", "status"])
        self.assertEqual(self.events[-2:], ["finish", "status"])
        self.assertEqual(self.events.count("start"), 1)
        self.assertEqual(self.fx.generation, 2)

    def test_editor_run_never_steals_play_or_injects_actions(self):
        for options in [dict(actions=[CLICK]), dict(frames=1)]:
            self.assertEqual(self.fx.run(mode="run", **options)["code"], "UNITY_PLAY_ACTIONS_UNSUPPORTED")
        self.fx.playing = True
        self.assertEqual(self.fx.run(mode="run")["code"], "UNITY_PLAY_EDIT_REQUIRED")
        self.assertEqual(self.events, [])

    def test_failed_check_still_exits(self):
        r = self.fx.run([dict(EXISTS, equals=False)], mode="run")
        self.assertEqual(r["status"], "failed")
        self.assertTrue(r["restored"])
        self.assertEqual(self.events.count("finish"), 1)

    def test_conflicting_editor_state_never_starts(self):
        read = self.read
        self.read = lambda uri, deadline: dict(read(uri, deadline), instanceId="wrong")
        self.assertEqual(self.fx.run(mode="run")["code"], "UNITY_PLAY_CONTEXT_MISMATCH")
        self.assertFalse(self.events)

    def test_changed_editor_cannot_receive_stop(self):
        self.fx.step = lambda data: setattr(self, "editor", "b" * 32)
        r = self.fx.run(mode="run")
        self.assertEqual(r["effect"], "unknown")
        self.assertIsNone(r["restored"])
        self.assertFalse(r["passed"])
        self.assertNotIn("finish", self.events)

    def test_stale_playmode_transition_requires_live_editor_receipt(self):
        read = self.read
        def stale(uri, deadline):
            data = read(uri, deadline)
            if self.fx.playing and uri.endswith("/state"):
                data["staleness"] = dict(is_stale=True)
                data["editor"]["play_mode"]["is_changing"] = True
            return data
        self.read = stale
        report = self.fx.run(mode="run")
        self.assertEqual(report["state_source"], "editor_lease")
        self.assertTrue(report["passed"] and report["restored"])
