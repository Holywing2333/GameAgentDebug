"""Synthetic, independent traces. No game, network or solution script required."""

import json
import unittest

from gameplay_agent.dynamics import Dynamics
from gameplay_agent.path_search import PathSearch


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.start = {"@scene": "loft", "panel:armed": False, "panel:level": 0}
        self.ready = {**self.start, "panel:armed": True}
        self.finish = {**self.ready, "panel:level": 8}
        self.goal = {"panel:level": {"min": 6, "max": 10}}

    def test_shortest_path_reuses_edges_from_three_independent_traces(self):
        graph = PathSearch()
        mid = {**self.ready, "panel:level": 3}
        graph.observe(self.start, "wheel", self.finish, 1, cost=12)
        graph.observe(self.start, "unlock", self.ready, 3, cost=2)
        graph.observe(mid, "slide", self.finish, 5)
        graph.observe(self.ready, "twist", mid, 4)
        # A different scene with the same displayed values cannot supply a shortcut.
        graph.observe({**self.start, "@scene": "hall"}, "slide", self.finish, 7)
        skills = ["wheel", "slide", "unlock", "twist"]
        pick = graph.choose(self.start, self.goal, skills, None, {})
        self.assertEqual(pick["reason"], "observed_path")
        self.assertEqual(pick["actions"], ["unlock", "twist", "slide"])
        self.assertEqual(pick["states"], [self.ready, mid, self.finish])
        self.assertEqual(pick["provenance"], [3, 4, 5])
        self.assertTrue(pick["composed"])
        self.assertEqual(pick["cost"], 4)
        self.assertEqual(len(graph.export()["edges"]), 5)
        # Restricting permitted skills must also constrain old edges.
        pick = graph.choose(self.start, self.goal, skills[:-1], None, {})
        self.assertEqual(pick["actions"], ["wheel"])
        self.assertEqual(graph.choose(self.finish, self.goal, skills, None, {})["actions"], [])

    def test_replan_after_execution_failure_without_inventing_an_edge(self):
        graph = PathSearch()
        graph.observe(self.start, "wheel", self.finish, 1, cost=4)
        graph.observe(self.start, "unlock", self.ready, 2)
        graph.observe(self.ready, "slide", self.finish, 3)
        skills = ["wheel", "unlock", "slide"]
        self.assertEqual(graph.choose(self.start, self.goal, skills, None, {})["actions"], ["unlock", "slide"])
        graph.failed(self.ready, "slide", 4)
        pick = graph.choose(self.start, self.goal, skills, None, {})
        self.assertEqual(pick["actions"], ["wheel"])
        self.assertEqual(pick["provenance"], [1])
        snapshot = json.loads(json.dumps(graph.export()))
        self.assertEqual(len(snapshot["edges"]), 3)
        self.assertEqual(snapshot["failures"][0]["event"], 4)
        graph.observe(self.ready, "slide", self.finish, 5)
        self.assertEqual(graph.choose(self.start, self.goal, skills, None, {})["actions"], ["unlock", "slide"])

    def test_cost_penalizes_an_unreliable_shortcut(self):
        graph = PathSearch()
        graph.observe(self.start, "unlock", self.ready, 1)
        graph.observe(self.ready, "slide", self.finish, 2)
        graph.observe(self.start, "wheel", self.finish, 3)
        for event in range(4, 9):
            graph.observe(self.start, "wheel", self.start, event)
        pick = graph.choose(self.start, self.goal, ["wheel", "unlock", "slide"], None, {})
        self.assertEqual(pick["actions"], ["unlock", "slide"])
        self.assertEqual(pick["cost"], 2)

    def test_shorter_costlier_prefix_can_fit_an_action_bound(self):
        graph = PathSearch()
        half = {**self.start, "panel:level": 1}
        graph.observe(self.start, "first", half, 1)
        graph.observe(half, "second", self.ready, 2)
        graph.observe(self.start, "slow", self.ready, 3, cost=6)
        graph.observe(self.ready, "use", self.finish, 4)
        graph.observe(self.ready, "reset", self.start, 5)
        skills = ["first", "second", "slow", "reset", "use"]
        pick = graph.choose(self.start, self.goal, skills, None, {}, max_depth=2)
        self.assertEqual(pick["actions"], ["slow", "use"])
        self.assertEqual(graph.choose(self.start, self.goal, skills, None, {})["actions"],
                         ["first", "second", "use"])

    def test_explores_new_frontier_then_stops_at_one_unknown_skill(self):
        graph = PathSearch()
        keys = ["lock", "shake", "look", "turn", "jump"]
        first = graph.choose(self.start, {}, keys, None, {"turn": 1})
        self.assertEqual(first["actions"], ["turn"])
        graph.observe(self.start, "turn", self.ready, 1)
        pick = graph.choose(self.start, {}, keys, None, {})
        self.assertEqual(pick["actions"], ["turn", "lock"])
        self.assertEqual(pick["states"], [self.ready, None])
        self.assertEqual(pick["provenance"], [1])
        self.assertEqual(pick["reason"], "probe")
        graph.observe(self.ready, "lock", self.ready, 2)
        graph.failed(self.ready, "shake", 3)
        self.assertNotEqual(graph.choose(self.start, {}, keys, None, {})["actions"], pick["actions"])
        graph.failed(self.start, "lock", 4)
        graph.failed(self.ready, "turn", 5)
        self.assertIsNone(graph.choose(self.start, {}, ["lock", "turn"], None, {}))

    def test_typed_keys_and_missing_fields(self):
        graph = PathSearch()
        graph.observe({"x": 0}, "fire", {"x": 1}, 3)
        for state in ({"x": False}, {"x": "0"}, {}):
            pick = graph.choose(state, {"x": 1}, ["fire"], None, {})
            self.assertEqual(pick["reason"], "probe")
        self.assertEqual(graph.choose({"x": 0.0}, {"x": 1}, ["fire"], None, {})["reason"], "observed_path")
        self.assertIsNone(graph.choose({"x": 0}, {"x": True}, ["fire"], None, {}, max_depth=1))

    def test_independent_ablations(self):
        for graph in (PathSearch(memory=False), PathSearch(planner=False)):
            graph.observe(self.start, "arm", self.ready, 1)
            graph.observe(self.ready, "fire", self.finish, 2)
            pick = graph.choose(self.start, self.goal, ["arm", "fire"], None, {})
            self.assertEqual(pick["actions"], ["fire"])
            if not graph.memory:
                self.assertFalse(graph.export()["edges"])
                self.assertFalse(graph.export()["states"])
            else:
                self.assertEqual(pick["reason"], "single_step")
                self.assertEqual(len(graph.export()["edges"]), 2)


class PlanningTests(unittest.TestCase):
    def setUp(self):
        # The agent saw a tool operate under a different cosmetic setting.
        self.start = {"power": False, "hot": False, "stamp": False, "paint": "red"}
        self.goal = {"stamp": True}
        self.skills = ["idle", "etch", "heat", "connect"]

    def observations(self, *, prediction=True, effects=True):
        model = Dynamics(prediction=prediction, effects=effects)
        cold = {**self.start, "paint": "grey"}
        live = {**cold, "power": True}
        hot = {**live, "hot": True}
        model.observe(cold, "connect", live, 1)
        model.observe(cold, "heat", cold, 2)
        model.observe(live, "heat", hot, 3)
        model.observe(live, "etch", live, 4)
        model.observe(hot, "etch", {**hot, "stamp": True}, 5)
        return model

    def test_reconstruct_chain_from_contrasts_and_compare_future_paths(self):
        graph, model = PathSearch(), self.observations()
        snapshot = model.export()
        pick = graph.choose(self.start, self.goal, self.skills, model, {"idle": 1})
        self.assertEqual(pick["reason"], "predicted_path")
        self.assertEqual(pick["actions"], ["connect", "heat", "etch"])
        self.assertEqual([r["action"] for r in pick["subgoals"]], pick["actions"])
        self.assertEqual(pick["subgoals"][-1]["requires"], {"hot": True})
        self.assertEqual(pick["subgoals"][1]["requires"], {"power": True})
        self.assertEqual(pick["provenance"], [])
        self.assertTrue(pick["states"][-1]["stamp"])
        self.assertEqual(pick["states"][-1]["paint"], "red")
        self.assertTrue(all(s["confidence"] > 0 and s["kind"] == "forecast" for s in pick["predicted"]))
        self.assertFalse(graph.export()["edges"])
        self.assertEqual(model.export(), snapshot)
        self.assertFalse(self.start["stamp"])
        graph.observe(self.start, "idle", {**self.start, "stamp": True}, 6, cost=100)
        pick = graph.choose(self.start, self.goal, self.skills, model, {})
        self.assertEqual((pick["reason"], pick["actions"]), ("observed_path", ["idle"]))

    def test_effects_alone_can_choose_a_missing_prerequisite(self):
        graph = PathSearch()
        model = self.observations(prediction=False)
        pick = graph.choose(self.start, self.goal, self.skills, model, {"idle": 1})
        self.assertEqual(pick["reason"], "probe")
        self.assertEqual(pick["actions"], ["connect"])
        self.assertEqual(pick["states"], [None])
        off = self.observations(prediction=False, effects=False)
        pick = graph.choose(self.start, self.goal, self.skills, off, {"idle": 1})
        self.assertEqual(pick["actions"], ["idle"])
        self.assertEqual(pick["subgoals"], [])
