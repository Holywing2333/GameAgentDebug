"""Synthetic input traces for public controls and grouped observation reuse."""

import unittest

from gameplay_agent import behavior, godot
from gameplay_agent.route_control import Controller
from gameplay_agent.route_plan import RoutePlan
from gameplay_agent.transition_memory import TransitionMemory
from test_gameplay_transition_memory import SCENE, player, press, sample


PUBLIC = behavior.Contract.extract(
    "## Controls\n| Advance | advance, `fire` |\n"
    "| Extras | turn-left, fire_fast, `fire`, hold, zoom, ui.reset |\n"
    "## Result\nAfter 2 seconds the lamp must glow. Reset with reset.")
CONTEXT = {"declared_input_actions": ["turn", "left", "hold", "fire", "advance", "reset", "fast"]}
MOVE = {"input": ["advance"], "frames": 5}


def plan_for(*fields):
    milestones = {}
    for i, field in enumerate((*fields, "lit")):
        milestones[str(i)] = {"observe": field, "expect": True, "requires": [str(i-1)] if i else [],
                              "options": [[{"wait": 1}]] if i else [[MOVE]]}
    return RoutePlan.build({"line": 5, "goal": str(len(fields)), "milestones": milestones}, PUBLIC, CONTEXT)


def controller(plan, row, *, feedback=True):
    memory = TransitionMemory()
    memory.observe(row)
    return Controller(plan, "play", {"scene": SCENE}, memory, {row.event: row}, planning=True, feedback=feedback)


class PrefixReuseTests(unittest.TestCase):
    def test_public_and_coverage_share_exact_documented_names_in_order(self):
        offered = CONTEXT["declared_input_actions"]
        self.assertEqual(PUBLIC.documented_actions(offered), ["advance", "fire", "hold"])
        self.assertEqual(PUBLIC.documented_actions([]), [])
        route = {"line": 5, "goal": "enter", "milestones": {
            "enter": {"observe": "open", "expect": True, "try": "public", "frames": 2}}}
        options = RoutePlan.build(route, PUBLIC, CONTEXT).milestones[0].options
        self.assertEqual([s[0]["input"] for s in options], [["advance"], ["fire"], ["hold"]])
        row = player(1, [MOVE, {"observe": "open"}], [sample(1, 5, True, "open")], [press(0, 0)],
                     input_actions=offered)
        self.assertEqual(PUBLIC.coverage({1: row})["documented_untried"], ["fire", "hold"])
        with self.assertRaisesRegex(ValueError, "No documented"):
            RoutePlan.build(route, PUBLIC, {"declared_input_actions": ["reset", "left", "turn"]})

    def test_multinode_group_kept_and_each_milestone_rechecked_in_dependency_order(self):
        group = {"observe": [".:active", "B:open", "A:open"]}
        prior = [sample(1, 5, False, "active"), dict(sample(1, 5, True, "open"), node="B"),
                 dict(sample(1, 5, True, "open"), node="A")]
        row = player(1, [MOVE, group], prior, [press(0, 0)])
        plan = plan_for("A:open", "B:open")
        for feedback in (True, False):
            run = controller(plan, row, feedback=feedback)
            trial = run.validate(godot.planned_interaction)
            self.assertEqual(trial.prefix_event, 1)
            steps = trial.spec["args"]["steps"]
            self.assertEqual(steps[:2], [MOVE, group])
            self.assertEqual(trial.checkpoints, [2, 3, 5])
            self.assertEqual([s["node"] for s in steps[2:4]], ["A", "B"])
            self.assertEqual([i for i, s in enumerate(steps) if "proceed_if" in s],
                             [2, 3] if feedback else [])
            current = prior + [dict(prior[2], step=2), dict(prior[1], step=3), sample(5, 6, True, "lit")]
            replay = player(2, steps, current, [press(0, 0)])
            self.assertFalse(run.update(trial, replay))
            self.assertEqual(run.visits[-1]["satisfied_samples"], [3, 4, 5])
            # Reusing this trajectory again must not grow duplicate checkpoints.
            again = controller(plan, replay, feedback=False).validate(godot.planned_interaction)
            self.assertEqual(again.checkpoints, trial.checkpoints)
            self.assertFalse(any("proceed_if" in s for s in again.spec["args"]["steps"]))

    def test_a_successful_group_does_not_mask_a_drifted_gate(self):
        steps = [MOVE, {"observe": ["charge", "active"]}]
        prior = [sample(1, 5, 9, "charge"), sample(1, 5, True, "active")]
        plan = plan_for("active")
        run = controller(plan, player(1, steps, prior, [press(0, 0)]))
        trial = run.validate(godot.planned_interaction)
        self.assertEqual(trial.checkpoints, [2, 4])
        missing = sample(4, 5, True, "lit")
        del missing["value"]
        replay = player(2, trial.spec["args"]["steps"],
                        prior + [sample(2, 5, False, "active"), dict(missing, error="skipped")],
                        [press(0, 0)], skipped_steps=[{"step": 3}, {"step": 4}])
        self.assertFalse(run.update(trial, replay))  # no retry of the same input without the grouped read
        self.assertEqual(run.visits[-1]["satisfied_samples"], [])
        self.assertEqual(run.visits[-1]["unmet_sample"], 2)
        self.assertIsNone(controller(plan, replay).propose().prefix_event)

    def test_two_groups_shift_later_checkpoints_without_replacing_other_fields(self):
        steps = [MOVE, {"observe": ["a", "extra"]}, {"wait": 4}, {"observe": ["other", "b"]}]
        readings = [sample(1, 5, True, "a"), sample(1, 5, 8, "extra"),
                    sample(3, 9, 4, "other"), sample(3, 9, True, "b")]
        row = player(1, steps, readings, [press(0, 0)])
        trial = controller(plan_for("a", "b"), row).validate(godot.planned_interaction)
        self.assertEqual(trial.checkpoints, [2, 5, 7])
        self.assertEqual([s for s in trial.spec["args"]["steps"][:6] if "proceed_if" not in s], steps)
        self.assertEqual(controller(plan_for("a", "a"), row).propose().choices, [None, 0, 0])
        self.assertIsNone(controller(plan_for("Other:a"), row).propose().prefix_event)

    def test_unrelated_gate_cannot_leak_into_an_ungated_route(self):
        steps = [MOVE, {"observe": "unrelated", "proceed_if": True}, {"observe": ["active", "extra"]}]
        row = player(1, steps, [sample(1, 5, True, "unrelated"), sample(2, 5, True, "active"),
                                sample(2, 5, 0, "extra")], [press(0, 0)])
        trial = controller(plan_for("active"), row, feedback=False).validate(godot.planned_interaction)
        self.assertIsNone(trial.prefix_event)
        self.assertFalse(any("proceed_if" in s for s in trial.spec["args"]["steps"]))

    def test_group_crossing_scene_epochs_cannot_supply_both_prerequisites(self):
        row = player(1, [MOVE, {"observe": ["a", "b"]}],
                     [sample(1, 5, True, "a"), sample(1, 5, True, "b", epoch=1)], [press(0, 0)])
        trial = controller(plan_for("a", "b"), row).validate(godot.planned_interaction)
        self.assertEqual(trial.choices, [None, 0, 0])

    def test_projection_over_limit_falls_back_to_full_plan_with_its_own_gates(self):
        row = player(1, [MOVE, {"observe": ["a", "b"]}],
                     [sample(1, 5, True, "a"), sample(1, 5, False, "b")], [press(0, 0)])
        trial = controller(plan_for("a"), row).validate(
            lambda args: len(args["steps"]) <= 4 and godot.planned_interaction(args))
        self.assertIsNone(trial.prefix_event)
        self.assertEqual(trial.checkpoints, [1, 3])
        self.assertEqual(trial.spec["args"]["steps"][1], {"observe": "a", "proceed_if": True})


if __name__ == "__main__":
    unittest.main()
