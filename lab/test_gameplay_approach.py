"""Offline planning and recovery. Every actor, binding and destination is synthetic."""

from dataclasses import replace
import json
import unittest

from gameplay_agent import approach, behavior, exploration, godot, replay_review
from gameplay_agent.replay import normalize_steps


KEYS = ["drift_up", "drift_down", "drift_right", "drift_left"]
CONTEXT = {"declared_input_actions": KEYS}
TOOL = "drill"
SCENE = "res://terrain.tscn"
ADAPTER = replay_review.InteractionReplay(godot.planned_interaction, godot.interaction_samples,
                                          route_control=True, approach_probe=approach.propose)


def rules(text="Visit the quarry. Then approach the river.", keys=KEYS):
    return behavior.Contract.extract(text + "\n# Controls\n" + ", ".join(keys))


def row(event=7, *, setup=False, survey=True, project=".", scene=SCENE, calibration=False, **extra):
    steps = [{"call": "rotate"}] if setup else []
    index = len(steps)
    steps += [{"input": ["drift_right"], "frames": 10}, {"observe": "wood"}]
    args = dict(scene=scene, project=project, steps=steps)
    output = dict(input_actions=KEYS, input_events=[dict(actions=["drift_right"], step=index, physics_tick=0)],
                  replay_timing={"physics_ticks": 10},
                  observations=[dict(step=index+1, physics_tick=10, node=".", property="wood", value=0)],
                  body_motion={"before": {"Mole": {"position": "(0.0, 0.0)"}},
                               "after": {"Mole": {"position": "(5.0, 0.2)"}},
                               "before_epoch": 0, "after_epoch": 0})
    if survey:
        output["scene_landmarks"] = [
            dict(node="Mole", world_position=[0, 0]),
            dict(node="River", world_position=[2, 0]),
            dict(node="Quarry", world_position=[1, 1], visible=False),
            dict(node="SouthQuarry", world_position=[3, 4]),
            dict(node="Quarry2", world_position=[20, 2])]
    output.update(extra)
    return replay_review.Readback.from_result(event, {"tool": TOOL, "args": args}, json.dumps(output),
                                               interaction=ADAPTER, calibration=calibration)


class ApproachTests(unittest.TestCase):
    def test_order_distance_visibility_and_actual_direction(self):
        proposal = approach.propose(rules(), CONTEXT, [row()])
        policy = proposal["steps"][0]
        self.assertEqual(policy["steer"]["target"], "SouthQuarry")
        self.assertEqual(policy["steer"]["x"], ["drift_left", "drift_right"])
        self.assertEqual(policy["frames"], 20)
        self.assertEqual(proposal["motion"], 7)
        self.assertEqual(proposal["line"], 1)

    def test_scope_ambiguity_and_negative_requirements(self):
        sample = row(4, calibration=True)
        for other in (row(scene="res://else.tscn", survey=False), row(project="extra", survey=False),
                      row(setup=True), row(input_actions=KEYS[1:])):
            self.assertIsNone(approach.propose(rules(), CONTEXT, [sample, other]))
        motion = json.loads(row().output)["body_motion"]
        for changed in ({"after_epoch": 2}, {"after": {"Mole": {"position": [-5, 0]}}},
                        {"after": dict(motion["after"], Bird={"position": [2, 0]}),
                         "before": dict(motion["before"], Bird={"position": [0, 0]})}):
            self.assertIsNone(approach.propose(rules(), CONTEXT, [row(body_motion={**motion, **changed})]))
        for contract in (rules("Do not visit the quarry."), rules("River is blue."), rules(keys=KEYS[1:])):
            self.assertIsNone(approach.propose(contract, CONTEXT, [row()]))
        self.assertEqual(approach.propose(rules(), CONTEXT, [sample, row(survey=False)])["survey"], 4)

    def test_skips_ablated_or_unfunded_probe_and_never_retries(self):
        for disabled, funds in [(["planner"], True), (["controller"], True), ([], False), ([], True)]:
            exp = exploration.Exploration(exploration.Features.select(disabled), rules(), lambda *a, **k: None)
            attempts = []

            def execute(spec, writable):
                self.assertFalse(writable)
                self.assertTrue(godot.planned_interaction(spec["args"]))
                attempts.append(spec)
                return {"ok": False, "output": "Unavailable"}

            for _ in range(2):
                exp.recover_approach({TOOL: ADAPTER}, {TOOL: CONTEXT}, {7: row()}, execute, lambda _: funds)
            self.assertEqual(len(attempts), int(not disabled and funds))

    def test_exploration_can_expand_default_root_beside_singletons_only(self):
        fields = ["fuel", "@autoload/Panel:dial", "gear"]
        args = {"scene": SCENE, "steps": [{"input": ["spin"], "frames": 3}, {"observe": fields}]}
        corrected = godot.exploratory_read(args)
        self.assertTrue(godot.planned_interaction(corrected))
        self.assertEqual(corrected["steps"][-1]["observe"], [".:fuel", "@autoload/Panel:dial", ".:gear"])
        self.assertEqual(fields[0], "fuel")
        self.assertIsNone(godot.exploratory_read(corrected))
        for group in ({"node": "Wheel", "observe": fields}, {"observe": ["gear", "Engine:fuel"]}):
            with self.assertRaises(ValueError):
                normalize_steps(godot.exploratory_read({"scene": SCENE, "steps": [group]})["steps"])

    def test_idle_time_flag_uses_measured_change(self):
        contract = rules("Hold for 3 seconds.")
        for changed in (True, False):
            record = row(replay_timing=dict(physics_ticks=40, game_seconds=4, ticks_per_second=10),
                         action_stream=[dict(physics_tick=0, pressed=True, actions=["drift_right"]),
                                        dict(physics_tick=10, pressed=False, actions=["drift_right"])])
            record.samples[1] = {**record.samples[0], "physics_tick": 40, "value": int(changed)}
            horizon, = contract.coverage({7: record})["separate_replays"]
            self.assertEqual(bool(horizon.get("no_sampled_change_during_long_wait")), not changed)

    def test_clock_rank_requires_two_distinct_aligned_signals(self):
        exp = exploration.Exploration(exploration.Features(), rules("Hold for 3 seconds."), lambda *a, **k: None)
        record = row(replay_timing=dict(physics_ticks=80, game_seconds=8, ticks_per_second=10))
        record.samples[0]["game_seconds"] = 1
        record.samples[1] = {**record.samples[0], "game_seconds": 5}
        record = replace(record, input_samples=frozenset((0, 1)))
        self.assertFalse(exp._rank(record)[2])
        record.samples[1]["property"] = "ready"
        self.assertTrue(exp._rank(record)[2])
        record.samples[1]["game_seconds"] = 2
        self.assertFalse(exp._rank(record)[2])

    def test_geometry_is_not_a_model_goal_or_preferred_replay(self):
        exp = exploration.Exploration(exploration.Features(), rules(), lambda *a, **k: None)
        record = row()
        action = approach.propose(rules(), CONTEXT, [record])["action"]
        with self.assertRaisesRegex(ValueError, "diagnostic"):
            exp.run_route(action, CONTEXT, ADAPTER, {}, None, None)
        for name in behavior.GEOMETRY:
            record.samples[0]["property"] = name
            self.assertIsNone(exp.preferred({7: record}))
            with self.assertRaisesRegex(ValueError, "diagnostic"):
                replay_review.bind_report([dict(observation_id=7, purpose="target", sample=0, expect=1)],
                                          {7: record}, require_input=True)
