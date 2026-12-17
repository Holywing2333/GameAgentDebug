"""Synthetic skill transitions only. Forecasts never become training examples."""

import json
import unittest

from gameplay_agent.dynamics import Dynamics


def circuit(**settings):
    model = Dynamics(**settings)
    cold = {".:power": False, "Lamp:lit": False}
    on = {**cold, ".:power": True}
    model.observe(cold, "pulse", cold, 11)
    model.observe(on, "pulse", {**on, "Lamp:lit": True}, 12)
    model.observe(cold, "supply", on, 13)
    return model, cold, on


class EffectTests(unittest.TestCase):
    def test_identical_action_with_one_controlled_difference(self):
        model, cold, on = circuit()
        self.assertEqual(model.prerequisites("pulse"), {".:power": True})
        self.assertEqual(model.producers({"Lamp:lit": True}), ["pulse"])
        self.assertEqual(model.producers({".:power": True}), ["supply"])
        original = model.predict(cold, "pulse")
        self.assertTrue(original["blocked"])
        self.assertGreater(original["confidence"], 0)
        self.assertEqual(original["requirement_evidence"], [11, 12])
        self.assertEqual(original["effects"], {})
        self.assertEqual(model.predict(on, "pulse")["effects"], {"Lamp:lit": True})
        detail = model.export()["prerequisites"]["pulse"][".:power"]
        self.assertEqual(detail, {"value": True, "contrasts": [
            {"field": "Lamp:lit", "changed_event": 12, "unchanged_event": 11}]})
        detail["value"] = False
        self.assertEqual(model.prerequisites("pulse"), {".:power": True})

    def test_missing_origin_missing_effect_and_already_satisfied_outcome(self):
        for before, after in [
            ({"lit": False}, {"lit": False}), ({"power": False}, {"power": False, "lit": False}),
            ({"power": False, "lit": False}, {"power": False}),
            ({"power": False, "lit": True}, {"power": False, "lit": True})]:
            with self.subTest(before=before, after=after):
                model = Dynamics()
                model.observe({"power": True, "lit": False}, "touch", {"lit": True}, 1)
                model.observe(before, "touch", after, 2)
                self.assertEqual(model.prerequisites("touch"), {})
        model, _, _ = circuit()
        unknown = model.predict({"Lamp:lit": False}, "pulse")
        self.assertFalse(unknown["blocked"])
        self.assertEqual(unknown["unknown_requires"], [".:power"])
        self.assertEqual(unknown["confidence"], 0)

    def test_multiple_independent_contrasts_and_co_varying_factors(self):
        model = Dynamics()
        ready = {"a": True, "b": True, "score": 0}
        model.observe(ready, "ring", {**ready, "score": 1}, 1)
        both = {"a": False, "b": False, "score": 0}
        model.observe(both, "ring", both, 2)
        self.assertEqual(model.prerequisites("ring"), {})
        for i, key in enumerate(("a", "b"), 3):
            fail = {**ready, key: False}
            model.observe(fail, "ring", fail, i)
        self.assertEqual(model.prerequisites("ring"), {"a": True, "b": True})
        self.assertTrue(model.predict({**ready, "a": False}, "ring")["blocked"])
        model.observe(ready, "ring", ready, 5)
        self.assertEqual(model.prerequisites("ring"), {})

    def test_opposing_successes_are_not_a_global_precondition(self):
        model, cold, _ = circuit()
        model.observe(cold, "pulse", {**cold, "Lamp:lit": True}, 14)
        self.assertEqual(model.prerequisites("pulse"), {})
        self.assertFalse(model.predict(cold, "pulse")["blocked"])

    def test_goals_rank_joint_changes_then_distinct_events(self):
        model = Dynamics()
        start = {"n": 0, "wet": False}
        for i in (1, 2):
            model.observe(start, "count", {"n": i}, i)
        model.observe(start, "spray", {"wet": True}, 3)
        model.observe(start, "both", {"n": 4, "wet": True}, 4)
        model.observe({"n": 3}, "more", {"n": 5}, 5)
        self.assertEqual(model.producers({"wet": True, "n": {"min": 1}}), ["both", "count", "spray"])
        self.assertEqual(model.producers({"n": True}), [])
        self.assertEqual(model.producers({"wet": 1}), [])

    def test_unmeasured_time_and_geometry_are_never_outcome_or_cause(self):
        model = Dynamics()
        for key in ("@physics_tick", ".:@game_seconds", "Node:@steer_gap", "until(@steer_gap)", "@scene_epoch"):
            model.observe({"ready": False, key: 0}, key, {"ready": True, key: 1}, 1)
            model.observe({"ready": False, key: 1}, key, {"ready": False, key: 1}, 2)
            self.assertEqual(model.prerequisites(key), {})
            self.assertEqual(model.producers({key: 1}), [])
        self.assertEqual(model.producers({"unread": None}), [])


class PredictionTests(unittest.TestCase):
    def test_similar_state_and_counterfactual_rollout_do_not_train(self):
        model, cold, on = circuit()
        source = {**cold, "Cab:level": "upper"}
        snapshot = model.export()
        left = model.rollout(source, ["pulse", "supply"])
        right = model.rollout(source, ["supply", "pulse"])
        self.assertFalse(left[-1]["state"]["Lamp:lit"])
        self.assertTrue(right[-1]["state"]["Lamp:lit"])
        self.assertEqual(right[-1]["state"]["Cab:level"], "upper")
        self.assertEqual(right[-1]["evidence"], [12])
        self.assertLess(right[-1]["confidence"], model.predict(on, "pulse")["confidence"])
        self.assertGreater(right[-1]["path_confidence"], 0)
        self.assertLess(right[-1]["path_confidence"], right[0]["path_confidence"])
        self.assertEqual(model.export(), snapshot)
        self.assertEqual(source, {**cold, "Cab:level": "upper"})
        self.assertEqual(model.rollout(source, []), [])

    def test_one_replay_does_not_outvote_another_or_erase_disagreement(self):
        model = Dynamics()
        before = {"dial": 0}
        for name in ("x", "y", "z"):
            model.observe(before, "turn", {"dial": 1, name: True}, 1)
        first = model.predict(before, "turn")
        self.assertEqual(first["support"], 1)
        self.assertTrue(0 < first["confidence"] < 1)
        model.observe(before, "turn", before, 2)
        tied = model.predict(before, "turn")
        self.assertEqual(tied["evidence"], [1, 2])
        self.assertEqual(tied["effects"], {})
        self.assertEqual(tied["disagreement"], .5)
        self.assertEqual(tied["uncertainty"], 1)
        model.observe(before, "turn", {"dial": 1}, 3)
        majority = model.predict(before, "turn")
        self.assertEqual(majority["effects"], {"dial": 1})
        self.assertTrue(0 < majority["confidence"] < first["confidence"])

    def test_partial_views_cannot_invent_a_joint_success(self):
        model = Dynamics()
        state = {"open": False, "total": 0}
        model.observe(state, "move", {"open": True}, 1)
        model.observe(state, "move", {"total": 1}, 2)
        forecast = model.predict(state, "move")
        self.assertEqual(forecast["effects"], {})
        self.assertEqual(forecast["uncertainty"], 1)
        self.assertEqual(forecast["evidence"], [1, 2])
        model.observe(state, "move", {"open": True, "total": 1}, 3)
        self.assertEqual(model.predict(state, "move")["effects"], {"open": True, "total": 1})

    def test_unchanged_and_changed_majorities_must_be_jointly_witnessed(self):
        model = Dynamics()
        state = {"a": True, "b": False}
        model.observe(state, "lever", {"a": False, "b": True}, 1)
        for event in (2, 3):
            model.observe(state, "lever", {"a": True}, event)
        result = model.predict(state, "lever")
        self.assertEqual(result["effects"], {})
        self.assertEqual(result["confidence"], 0)

    def test_displacement_requires_multiple_origins_and_events(self):
        model = Dynamics()
        model.observe({"x": 0}, "shift", {"x": 2}, 1)
        model.observe({"x": 2}, "shift", {"x": 4}, 1)
        self.assertEqual(model.predict({"x": 4}, "shift")["effects"], {})
        model.observe({"x": 0}, "shift", {"x": 2}, 2)
        path = model.rollout({"x": 4}, ["shift", "shift"])
        self.assertEqual([s["state"]["x"] for s in path], [6, 8])
        self.assertEqual(path[0]["evidence"], [1, 2])
        model.observe({"x": 3}, "shift", {"x": 3}, 3)
        self.assertEqual(model.predict({"x": 4}, "shift")["effects"], {})

    def test_scene_scope_drops_obsolete_local_properties_on_transition(self):
        model = Dynamics()
        start = {"@scene": "hall", ".:open": True, "@autoload/Board:count": 2}
        model.observe(start, "leave", {"@scene": "park", ".:open": False}, 5)
        result = model.predict(start, "leave")
        self.assertEqual(result["state"], {"@scene": "park", "@autoload/Board:count": 2})
        self.assertEqual(result["effects"], {"@scene": "park"})
        self.assertEqual(model.predict({**start, "@scene": "shop"}, "leave")["support"], 0)
        self.assertEqual(model.producers({".:open": False}), [])

    def test_true_cross_scene_measurements_replace_retained_global_properties(self):
        model = Dynamics()
        source = {"@scene": "attic", "@autoload/Count:value": 0, "Door:open": True}
        target = {"@scene": "loft", "@autoload/Count:value": 1, "Door:open": False}
        model.observe(source, "cross", target, 1)
        self.assertEqual(model.predict(source, "cross")["state"],
                         {"@scene": "loft", "@autoload/Count:value": 1})

    def test_transfer_cites_both_origins_even_when_one_has_closer_context(self):
        model = Dynamics()
        model.observe({"x": 1, "light": True}, "glide", {"x": 3}, 1)
        model.observe({"x": 3, "light": False}, "glide", {"x": 5}, 2)
        prediction = model.predict({"x": 5, "light": True}, "glide")
        self.assertEqual(prediction["effects"], {"x": 7})
        self.assertEqual(prediction["evidence"], [1, 2])

    def test_explicit_null_does_not_equal_absence_false_or_zero(self):
        model = Dynamics()
        model.observe({"mode": False}, "clear", {"mode": None}, 1)
        self.assertEqual(model.predict({"mode": False}, "clear")["effects"], {"mode": None})
        self.assertEqual(model.producers({"mode": None}), ["clear"])
        for state in ({}, {"mode": 0}, {"mode": "false"}):
            self.assertEqual(model.predict(state, "clear")["support"], 0)

    def test_independent_ablations_and_empty_instances(self):
        for effects in (False, True):
            for prediction in (False, True):
                model, cold, on = circuit(effects=effects, prediction=prediction)
                ready = model.predict(on, "pulse")
                self.assertEqual(bool(model.producers({"Lamp:lit": True})), effects)
                self.assertEqual(bool(model.prerequisites("pulse")), effects)
                self.assertEqual(model.predict(cold, "pulse")["blocked"], effects)
                self.assertEqual(bool(ready["effects"]), prediction)
                self.assertEqual(ready["confidence"] > 0, prediction)
                self.assertEqual("prerequisites" in model.export(), effects)
                self.assertEqual(bool(model.export()["observations"]), effects or prediction)
                json.dumps(model.export(), allow_nan=False)
        unseen = Dynamics().predict(on, "pulse")
        self.assertEqual(unseen["state"], on)
        self.assertEqual(unseen["support"], 0)
        self.assertEqual(unseen["uncertainty"], 1)

    def test_deduplication_is_per_event_and_snapshot_safe(self):
        model = Dynamics()
        after = {"height": 4}
        for _ in range(2):
            model.observe({"height": 3}, "rise", after, 7)
        after["height"] = 8
        model.observe({"height": 8}, "rise", {"height": 9}, 7)
        self.assertEqual(len(model.export()["observations"]), 2)
        self.assertEqual(model.predict({"height": 3}, "rise")["effects"], {"height": 4})
        with self.assertRaises(ValueError):
            model.observe({"key": []}, "bad", {"key": 2}, 1)
        with self.assertRaises(ValueError):
            model.observe({"key": 0}, "bad", {"key": float("inf")}, 2)


if __name__ == "__main__":
    unittest.main()
