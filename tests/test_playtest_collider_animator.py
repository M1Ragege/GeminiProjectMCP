"""Closed evidence checks over a synthetic Unity Play session, no Unity process."""
import json
import unittest

if __package__:
    from .test_unity_playtest import Fixture
else:
    from test_unity_playtest import Fixture


COLLIDER = dict(op="collider_state", path="Ball", component="BoxCollider", field="enabled", equals=False)
ANIMATOR = dict(op="animator_state", path="Ball", layer=0, state="Base Layer.Idle", equals=True)


class Evidence(Fixture):
    def __init__(self, *, animator="valid", collider="single"):
        self.animator = animator
        self.collider = collider
        self.queries = []
        super().__init__()

    def call(self, name, args):
        reply = super().call(name, args)
        queries = json.loads(args["parameters"]["request"])["queries"]
        self.queries.append(queries)
        for query, page in zip(queries, reply["data"]["results"]):
            for obj in page["objects"]:
                row = dict(type="BoxCollider", enabled=False, trigger=True)
                obj["colliders"] = ([row, dict(row)] if self.collider == "duplicate"
                                    else [row] if self.collider == "single" else [])
                if "animator_state" not in query["fields"] or self.animator == "old":
                    continue
                if self.animator == "unavailable":
                    obj["animator_state"] = None
                    continue
                state = query["animatorState"]
                proof = dict(layer=query["animatorLayer"], state=state,
                             matches=state == ANIMATOR["state"] or self.animator == "conflicting")
                if self.animator == "wrong_layer":
                    proof["layer"] += 1
                elif self.animator == "wrong_state":
                    proof["state"] = "Base Layer.Other"
                elif self.animator == "not_boolean":
                    proof["matches"] = 0
                obj["animator_state"] = proof
        return reply


class TestPlaytestColliderAnimator(unittest.TestCase):
    def test_plan_does_not_sample_or_start(self):
        fx = Evidence()
        result = fx.run([COLLIDER, ANIMATOR], mode="plan")
        self.assertEqual(result["checks"], [COLLIDER, ANIMATOR])
        self.assertEqual(result["status"], "planned")
        self.assertIsNone(result["passed"])
        self.assertEqual(fx.calls, [])
        self.assertEqual(fx.driver.events, [])

    def test_two_verified_samples_keep_legacy_and_typed_evidence_distinct(self):
        fx = Evidence()
        old = dict(op="collider", path="Ball", equals=False)
        trigger = dict(COLLIDER, field="is_trigger", equals=True)
        other_state = dict(ANIMATOR, state="Base Layer.Walk", equals=False)
        result = fx.run([old, COLLIDER, trigger, ANIMATOR, other_state])
        self.assertTrue(result["passed"], result)
        checks = result["checks"]
        self.assertEqual([x["actual"] for x in checks], [False, False, True, True, False])
        self.assertEqual([x.get("basis") for x in checks],
                         [None, "collider_component_flag", "collider_component_flag",
                          "animator_current_state", "animator_current_state"])
        self.assertEqual(len(fx.queries), 2)
        self.assertEqual(fx.queries[0][1]["fields"], ["colliders"])
        self.assertEqual(fx.queries[0][3]["fields"], ["animator_state"])
        self.assertEqual(fx.queries[0][3]["animatorState"], ANIMATOR["state"])
        self.assertEqual(fx.driver.events, [])
        self.assertEqual(result["effect"], "none")

    def test_observed_state_mismatch_is_not_unknown(self):
        result = Evidence().run([dict(ANIMATOR, state="Base Layer.Walk")])
        self.assertEqual(result["status"], "failed")
        check, = result["checks"]
        self.assertTrue(check["verified"])
        self.assertIs(check["actual"], False)
        self.assertIs(check["passed"], False)

    def test_disabled_expectation_does_not_pass_missing_duplicate_or_old_data(self):
        for case in ("old", "unavailable", "wrong_layer", "wrong_state", "not_boolean"):
            with self.subTest(case=case):
                result = Evidence(animator=case).run([dict(ANIMATOR, equals=False)])
                self.assertEqual(result["status"], "incomplete")
                self.assertFalse(result["passed"])
                self.assertFalse(any(c["verified"] for c in result["checks"]))
        for case in ("duplicate", "missing"):
            with self.subTest(case=case):
                result = Evidence(collider=case).run([COLLIDER])
                self.assertEqual(result["status"], "incomplete")
                self.assertIsNone(result["checks"][0]["passed"])

    def test_conflicting_state_matches_on_same_layer_never_pass(self):
        fx = Evidence(animator="conflicting")
        result = fx.run([ANIMATOR, dict(ANIMATOR, state="Base Layer.Walk")])
        self.assertFalse(result["passed"])
        self.assertEqual(result["code"], "UNITY_PLAY_EVIDENCE_INVALID")
        self.assertEqual(result["checks"], [])

    def test_unbounded_or_untyped_selectors_fail_before_sampling(self):
        fx = Evidence()
        for check in (dict(ANIMATOR, layer=True), dict(ANIMATOR, layer=32), dict(ANIMATOR, state="Idle"),
                      dict(ANIMATOR, state="Base Layer..Idle"), dict(ANIMATOR, equals=1),
                      dict(COLLIDER, field="contact"), dict(COLLIDER, component="BoxCollider2D")):
            with self.subTest(check=check), self.assertRaises(ValueError):
                fx.run([check])
        self.assertEqual(fx.calls, [])
