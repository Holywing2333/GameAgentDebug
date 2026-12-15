"""Offline tests for objective selection, with no model or engine dependency."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from gameplay_agent.objectives import Option, adjudicate, choose
from gameplay_agent.cycle_origin import changed_origin, start_control
from gameplay_agent.scene_trials import _interaction_options, _proposal


class ObjectiveTests(unittest.TestCase):
    def setUp(self):
        self.lead = {"path": "island.tscn", "object": "Raft", "script": "res://raft.gd",
                     "property": "period", "measured": 1, "observation_id": 61,
                     "motion_match": {"control_id": 17}, "rate_match": {"control_id": 31},
                     "margin_option": {"control_id": 4},
                     "supported_controls": [
                         {"control_id": 17, "value": 5}, {"control_id": 31, "value": 3},
                         {"control_id": 4, "value": 6, "margin_model": {"original_ticks": 2}}]}
        self.options = _interaction_options(self.lead)
        self.source = {"passages": [{"line": 73, "excerpt": "Wait for the raft and board."}]}
        self.answer = {"objective": "landing_tolerance", "line": 73, "reason": "Need to board."}
        self.h = SimpleNamespace(modules=SimpleNamespace(roles={"interaction_objective": True}),
                                 observe=Mock(return_value=(True, "extends Node")),
                                 observation_id=1, stage=Mock(return_value=self.answer), log=Mock())

    def test_objective_and_deadline_change_choice_independently_of_ids_or_order(self):
        self.assertEqual(choose(self.options, "landing_tolerance"), 4)
        self.assertEqual(choose(self.options[::-1], "landing_tolerance", 5), 17)
        self.assertEqual(choose(self.options, "travel_speed"), 31)
        self.assertEqual(choose(self.options, "synchrony"), 17)
        for limit in [False, "6", 0, 2, float("nan")]:
            self.assertIsNone(choose(self.options, "landing_tolerance", limit))
        equal = Option(90, {"synchrony": 1})
        self.assertIsNone(choose([*self.options, equal], "synchrony"))

    def test_reader_does_not_receive_alternatives_or_default_votes(self):
        self.h.observe.return_value = (True, "1: @export_range(1,9) var cycle = 7.0\n2: travel(cycle)")
        _, response = _proposal(self.h, self.lead, {"motion":[]}, ({"args":{}}, ""), self.source)
        role, handoff, turns = self.h.stage.call_args.args
        self.assertEqual((role, turns), ("interaction_objective", 1))
        self.assertEqual(handoff["script_excerpt"], "2: travel(cycle)")
        self.assertEqual(set(handoff["objectives"]), {"landing_tolerance", "travel_speed", "synchrony", "keep"})
        self.assertNotIn("start_alignment", str(handoff))
        for field in ("control_id", "supported_controls", "declaration", "margin_model"):
            self.assertNotIn(field, str(handoff))
        self.assertEqual(response["control_id"], 4)

    def test_bad_reference_unknown_goal_and_direct_action_abstain(self):
        for changes in ({"line": 99}, {"objective": "keep"}, {"line": True},
                        {"objective": "unknown", "control_id": 4}, {"objective": []}):
            self.h.stage.return_value = {**self.answer, **changes}
            decision = adjudicate(self.h, {"public_mechanic":self.source}, self.options)
            self.assertEqual(decision["decision"], "keep")
            self.assertNotIn("control_id", decision)
            if changes.get("objective") == "unknown":
                self.assertIn("unsupported", decision["rejection"])

    def test_disabled_or_unbound_uses_original_decision_path(self):
        self.assertIsNone(adjudicate(self.h, {}, self.options))
        self.h.modules.roles.clear()
        _proposal(self.h, self.lead, {"motion":[]}, ({"args":{}}, ""), self.source)
        self.assertEqual(self.h.stage.call_args.args[0], "scene_decision")

    def test_action_reader_does_not_infer_a_parameter_or_bypass_a_deadline(self):
        self.h.guided_repair = True
        context = {"public_mechanic": self.source}
        self.h.stage.return_value = {**self.answer, "objective": "ride"}
        chosen = adjudicate(self.h, context, self.options)
        self.assertEqual((chosen["player_action"], chosen["objective"], chosen["control_id"]),
                         ("ride", "landing_tolerance", 4))
        vocabulary = self.h.stage.call_args.args[1]["objectives"]
        self.assertNotIn("landing_tolerance", vocabulary)
        self.assertIn("travel_speed", vocabulary)
        phase = [Option(99, {"start_alignment": 1}, 5)]
        self.assertEqual(adjudicate(self.h, context, phase)["control_id"], 99)
        self.assertEqual(adjudicate(self.h, context, self.options + phase)["decision"], "keep")
        self.h.stage.return_value = {**self.answer, "objective": "ride", "max_seconds": 2}
        self.assertEqual(adjudicate(self.h, context, phase)["decision"], "keep")
        self.h.stage.return_value = self.answer
        self.assertEqual(adjudicate(self.h, context, self.options)["decision"], "keep")
        self.h.stage.return_value = {**self.answer, "objective": "keep"}
        self.assertEqual(adjudicate(self.h, context, self.options)["decision"], "keep")

    def test_phase_requires_a_full_return_and_consistent_inheritance(self):
        lead = {"property": "start_phase", "path": "pier", "object": "lift", "measured": 0,
                "declaration": {"defaults": [{"value":"0.5"}]},
                "supported_controls": [{"value": 0.5, "peer_count":2, "control_id":8}]}
        track = {"path":"pier", "node":"lift", "axis":"y", "values":{"cycle_duration":2},
                 "ticks_per_second":20, "tick_value":[[0,2],[10,5],[20,8],[30,5],[40,2]]}
        option = start_control(lead, [track])
        self.assertEqual(option["origin_test"]["cycle_ticks"], 40)
        self.assertEqual(choose(_interaction_options({"supported_controls":[option]}), "start_alignment"), 8)
        for other in ({"ticks_per_second": 30}, {"node":"other"}, {"values":{"speed":2}}):
            self.assertIsNone(start_control(lead, [{**track, **other}]))
        self.assertIsNone(start_control({**lead,"declaration":{"defaults":[{"value":0.25}]}}, [track]))
        self.assertIsNone(start_control({**lead,"property":"delay"}, [track]))

    def test_shift_cannot_pass_by_moving_the_track_or_changing_the_window(self):
        def track(values):
            return {"tick_value":list(enumerate(values)), "axis":"z"}
        original = track([3, 5, 7, 5, 3])
        shifted = track([7, 5, 3, 5, 7])
        self.assertEqual(changed_origin(original, shifted)["starts"], [3,7])
        for other in [original, track([7, 5, 4, 5, 7]), track([7, 5, 3, 6, 6]),
                      track([7, 5, 3, 4, 6, 7]), {**shifted, "axis":"x"}]:
            self.assertIsNone(changed_origin(original, other))
