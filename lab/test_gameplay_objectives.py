"""Offline tests for objective selection, with no model or engine dependency."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from gameplay_agent.objectives import Option, adjudicate, choose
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
        _, response = _proposal(self.h, self.lead, {"motion":[]}, ({"args":{}}, ""), self.source)
        role, handoff, turns = self.h.stage.call_args.args
        self.assertEqual((role, turns), ("interaction_objective", 1))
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

    def test_disabled_or_unbound_uses_original_decision_path(self):
        self.assertIsNone(adjudicate(self.h, {}, self.options))
        self.h.modules.roles.clear()
        _proposal(self.h, self.lead, {"motion":[]}, ({"args":{}}, ""), self.source)
        self.assertEqual(self.h.stage.call_args.args[0], "scene_decision")
