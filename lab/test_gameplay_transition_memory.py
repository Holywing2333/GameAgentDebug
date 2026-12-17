"""Local player traces. No benchmark, saved solution or provider is needed."""

from dataclasses import replace
import json
import unittest

from gameplay_agent import godot
from gameplay_agent.replay_review import InteractionReplay, Readback
from gameplay_agent.transition_memory import TransitionMemory


ADAPTER = InteractionReplay(godot.planned_interaction, godot.interaction_samples)
SCENE = "res://example.tscn"


def press(step, tick, action="advance"):
    return dict(step=step, physics_tick=tick, actions=[action])


def sample(step, tick, value, prop="stage", scene=SCENE, epoch=0):
    return dict(node=".", property=prop, value=value, physics_tick=tick, step=step,
                scene=scene, scene_epoch=epoch)


def player(event, steps, rows, presses, **extra):
    spec = {"tool": "play", "args": {"scene": SCENE, "steps": steps}}
    output = json.dumps(dict(observations=rows, input_events=presses, **extra))
    return Readback.from_result(event, spec, output, interaction=ADAPTER)


def route(event, values=("start", "open"), *, frames=5, prop="stage", epoch=0, **extra):
    steps = [{"observe": prop}]
    readings = [sample(0, 0, values[0], prop, epoch=epoch)]
    presses, stream = [], []
    for i, value in enumerate(values[1:]):
        button = press(len(steps), frames*i)
        presses.append(button)
        stream.extend([dict(button, pressed=True), dict(button, pressed=False, physics_tick=frames*(i+1))])
        steps += [{"input": button["actions"], "frames": frames}, {"observe": prop}]
        readings.append(sample(len(steps)-1, frames*(i+1), value, prop, epoch=epoch))
    return player(event, steps, readings, presses, action_stream=stream, **extra)


class TransitionMemoryTests(unittest.TestCase):
    def test_prefixes_never_join_visits_or_extrapolate_reliability(self):
        memory = TransitionMemory()
        first = route(1, ["start", "open", "saved"])
        memory.observe(first)
        self.assertEqual(memory.reliability(1), .5)
        self.assertIsNone(memory.prefix(1, 0))  # before the press
        self.assertEqual(memory.observe(first), {})  # repeated handoff
        self.assertEqual(memory.reliability(1), .5)
        memory.observe(route(2, ["start", "open", "failed"]))
        self.assertAlmostEqual(memory.reliability(1, 1), 2/3)
        self.assertAlmostEqual(memory.reliability(1), 1/3)
        # A matching tail from a different intermediate state is not a match.
        memory.observe(route(3, ["start", "closed", "saved"]))
        self.assertEqual(memory.reliability(1), .25)
        prefix = memory.prefix(1, 1)
        self.assertEqual(prefix["args"]["steps"], first.spec["args"]["steps"][:3])
        prefix["args"]["steps"].clear()
        self.assertEqual(memory.prefix(1), first.spec)
        self.assertIsNone(memory.prefix(3, 3))
        self.assertEqual(memory.reliability(47), 0)
        for edge in memory.export()["edges"]:
            self.assertIn(edge["observation_id"], (1, 2, 3))
            self.assertEqual(edge["ticks"][1] - edge["ticks"][0], 5)

    def test_no_calibration_or_project_call_or_unwitnessed_dispatch(self):
        memory = TransitionMemory()
        normal = route(1)
        data = json.loads(normal.output)
        data["action_stream"][0]["actions"] = ["unrelated"]
        assisted = player(2, [{"call": "setup"}, {"input": ["advance"], "frames": 1},
                              {"observe": "stage"}], [sample(2, 1, 3)], [press(1, 0)])
        self.assertTrue(assisted.input_samples)
        for invalid in (replace(normal, calibration=True), replace(normal, input_samples=None),
                        replace(normal, input_samples=frozenset()), replace(normal, output=json.dumps(data)),
                        assisted):
            self.assertEqual(memory.observe(invalid), {})
        self.assertEqual(memory.brief(), {})
        self.assertEqual(memory.priorities(), {})

    def test_revisions_projects_launch_and_scene_instances_isolate_learning(self):
        memory = TransitionMemory()
        memory.observe(route(1))
        for event, fields in enumerate((dict(resolved_project="second"), dict(epoch=1),
                                        dict(resolved_scene="res://other.tscn")), start=2):
            memory.observe(route(event, ["start", "changed"], **fields))
            self.assertEqual(memory.priorities()[event], 0)
        self.assertEqual(memory.reliability(1), .5)
        memory.observe(route(5, ["start", "other"]), revision=1)
        self.assertEqual(memory.priorities(), {5: 0})
        self.assertIsNone(memory.prefix(1))
        memory.observe(route(6), revision=0)  # rollback
        self.assertEqual(memory.priorities(), {6: 0})
        self.assertEqual(memory.brief()["replays"], 1)

    def test_scene_resume_and_real_ticks_are_preserved(self):
        steps = [{"action": "advance", "pressed": True, "frames": 3}, {"observe": "stage"},
                 {"wait": 20, "until": {"observe": "visible", "expect": True}}, {"observe": "stage"},
                 {"action": "advance", "pressed": False, "frames": 1}, {"observe": "stage"}]
        rows = [sample(1, 3, "same"), dict(sample(2, 8, True, "until(visible)", epoch=1), observed=True),
                sample(3, 8, "same", epoch=1), sample(5, 9, "same", epoch=1)]
        stream = [dict(press(0, 0), pressed=True), dict(press(-1, 5), pressed=True),
                  dict(press(4, 8), pressed=False)]
        memory = TransitionMemory()
        memory.observe(player(1, steps, rows, [press(0, 0)], action_stream=stream))
        state = memory.export()
        before, switch, released = state["edges"]
        self.assertEqual(switch["samples"], [1, 2])
        self.assertEqual(switch["ticks"], [3, 8])
        self.assertEqual(switch["stream"], [stream[1]])
        self.assertEqual(switch["source"], before["target"])
        self.assertNotEqual(switch["source"], switch["target"])
        self.assertEqual(state["states"][switch["target"]]["epoch"], 1)
        self.assertEqual(state["states"][before["target"]]["held"], ["advance"])
        self.assertEqual(state["states"][released["target"]]["held"], [])
        self.assertEqual(memory.prefix(1, 1)["args"]["steps"], steps[:3])
        self.assertEqual(memory.prefix(1, 2)["args"]["steps"], steps[:4])

    def test_missed_conditions_and_gated_suffix_never_add_phantom_inputs(self):
        memory = TransitionMemory()
        steps = [{"input": ["advance"], "frames": 5, "until": {"observe": "active", "expect": True}},
                 {"observe": "active", "proceed_if": True},
                 {"input": ["submit"], "frames": 4}, {"observe": "stage"}]
        missing = sample(3, 5, None)
        del missing["value"]
        missing["error"] = "Prerequisite not reached"
        rows = [dict(sample(0, 5, False, "until(active)"), observed=False),
                sample(1, 5, False, "active"), missing]
        trace = player(1, steps, rows, [press(0, 0)], skipped_steps=[
            dict(step=i, blocked_at=1, physics_tick=5) for i in (2, 3)])
        result = memory.observe(trace)
        self.assertEqual((result["blocked_at"], result["skipped_steps"], result["unmet_until"]), (1, 2, 1))
        self.assertEqual(memory.prefix(1)["args"]["steps"], steps[:2])
        self.assertIsNone(memory.prefix(1, 2))
        self.assertEqual(memory.export()["edges"][0]["stream"], [dict(press(0, 0), pressed=True)])

    def test_only_onset_scores_and_no_within_episode_self_training(self):
        memory = TransitionMemory()
        memory.observe(route(1, ["a", "b", "b", "b"]))
        self.assertTrue(all(row["prior_count"] == 0 for row in memory.export()["predictions"][0]["forecasts"]))
        memory.observe(route(2, ["x", "b"]))
        memory.observe(route(3, ["a", "x", "y"]))
        first, second = memory.export()["predictions"][-1]["forecasts"]
        self.assertEqual(first["prior_count"], 1)
        self.assertEqual(first["observed_probability"], 0)
        self.assertEqual(second["observed_probability"], 0)
        self.assertEqual(second["excess"], 0)
        self.assertGreater(memory.priorities()[3], 0)
        memory.observe(route(4, ["a", "x"]))
        current = memory.export()["predictions"][-1]["forecasts"][0]
        self.assertEqual(current["observed_probability"], .5)
        self.assertLess(memory.priorities()[4], memory.priorities()[3])

    def test_distinguishes_typed_facts_but_not_advancing_clock(self):
        memory = TransitionMemory()
        memory.observe(route(1, [True, False]))
        memory.observe(route(2, [True, 0]))
        self.assertGreater(memory.priorities()[2], 0)
        memory.observe(route(3, [True, 0], frames=6))
        self.assertEqual(memory.priorities()[3], 0)
        memory.observe(route(4, [0, 10], prop="@game_seconds"))
        memory.observe(route(5, [0, 20], prop="@game_seconds"))
        self.assertEqual(memory.priorities()[5], 0)

    def test_ablation_axes_and_bounded_brief(self):
        for graph in (True, False):
            for prediction in (True, False):
                with self.subTest(graph=graph, prediction=prediction):
                    memory = TransitionMemory(graph=graph, prediction=prediction)
                    for i in range(10):
                        memory.observe(route(i, ["a", i]))
                    self.assertEqual(bool(memory.priorities()), prediction)
                    if prediction:
                        self.assertGreater(memory.priorities()[1], 0)
                    self.assertEqual(bool(memory.prefix(0)), graph)
                    self.assertEqual(bool(memory.reliability(0)), graph)
                    audit = json.loads(json.dumps(memory.export(), allow_nan=False))
                    self.assertEqual("states" in audit, graph)
                    self.assertEqual("predictions" in audit, prediction)
                    self.assertLessEqual(len(memory.brief().get("recent", [])), 3)


if __name__ == "__main__":
    unittest.main()
