"""Counterfactual timing and attributable diagnostics on a generic instrument."""
from copy import deepcopy
import json
from types import SimpleNamespace
import unittest

from gameplay_agent import replay_review, temporal
from gameplay_agent.dynamics import Dynamics


def point(tick, value):
    return dict(scene_epoch=0, physics_tick=tick, value=value)


def row(active, transition=80):
    first = point(0, False)
    end = transition or 130
    span = dict(first=first, last=point(end, active), changes=int(active))
    if active:
        span.update(first_change=point(50, True))
    stream = [dict(physics_tick=0, step=0, actions=["connect"], pressed=True),
              dict(physics_tick=10, step=0, actions=["connect"], pressed=False)]
    if active:
        stream.extend([dict(physics_tick=t, step=2, actions=["scan"], pressed=pressed)
                       for t, pressed in ((10, True), (130, False))])
    steps = [{"input": ["connect"], "frames": 10}, {"observe": "ready"},
             {"input": ["scan"], "frames": 120} if active else {"wait": 120}, {"observe": "@scene"}]
    events = [dict(scene="lab", scene_epoch=0, physics_tick=0)]
    if transition:
        events.append(dict(scene="next", scene_epoch=1, physics_tick=transition))
    data = dict(action_stream=stream, scene_events=events,
                replay_timing=dict(ticks_per_second=60, physics_ticks=130),
                monitors={"ready": span, "reading": dict(first=point(0, 0), last=point(end, 0), changes=0)})
    return SimpleNamespace(event=1 if active else 2, output=json.dumps(data),
                           spec=dict(tool="play", args=dict(steps=steps)),
                           samples={0:dict(step=1, physics_tick=10, value=0)}, input_samples={0})


class TemporalTests(unittest.TestCase):
    def test_missing_tail_does_not_change_a_constant_field(self):
        active, control = row(True), row(False, None)
        result = temporal.contrast(active, control, 2)
        self.assertEqual(result["status"], "observed")
        self.assertEqual(set(result["first_changes"]), {"ready"})
        self.assertEqual(result["first_changes"]["ready"]["through_tick"], 79)
        self.assertEqual(result["first_changes"]["ready"]["active"]["physics_tick"], 50)

    def test_unequal_prefix_or_elapsed_time_cannot_isolate_input(self):
        active = row(True)
        for attr in ("action_stream", "replay_timing", "samples", "spec"):
            control = row(False, None)
            data = json.loads(control.output)
            if attr == "samples":
                control.samples[0]["value"] = False
            elif attr == "spec":
                control.spec["args"]["steps"][-2]["wait"] -= 1
            elif attr == "action_stream":
                data["action_stream"][0]["actions"] = ["disconnect"]
            else:
                data["replay_timing"]["physics_ticks"] -= 1
            control.output = json.dumps(data)
            self.assertEqual(temporal.contrast(active, control, 2)["status"], "unmatched")

    def test_never_carry_measurement_past_error_or_scene_change(self):
        for transition, missing in [(48, False), (79, True)]:
            control = row(False, transition)
            d = json.loads(control.output)
            if missing:
                d["monitors"]["ready"]["first_error"] = {"physics_tick": 38}
            control.output = json.dumps(d)
            self.assertFalse(temporal.contrast(row(True), control, 2)["first_changes"])

    def test_observation_horizon_requires_forecast_and_contrast(self):
        contrast = temporal.contrast(row(True), row(False, None), 2)
        start = {"@scene": "lab", "ready": False}
        for prediction, effects in [(True, True), (False, True), (True, False)]:
            model = Dynamics(prediction=prediction, effects=effects)
            self.assertIsNone(model.observation_window(start, "scan", contrast))
            model.observe(start, "scan", {"@scene": "next"}, 1)
            result = model.observation_window(start, "scan", contrast)
            if prediction and effects:
                self.assertEqual(result["frames"], 41)
                self.assertEqual(result["evidence"], [1, 2])
                self.assertIsNone(model.observation_window(start, "scan", dict(contrast, active=4)))
            else:
                self.assertIsNone(result)

    def test_boundary_time_is_distinct_from_end_sample(self):
        left, right = row(True), row(True, 55)
        paired = temporal.comparison(left, right, "identical")
        self.assertEqual(paired["first_transition_difference"]["after"]["physics_tick"], 55)
        self.assertNotIn("first_transition_difference", temporal.comparison(left, right, "different"))

    def test_preserve_active_readings_in_secondary_archive(self):
        scene = dict(observation_id=4, tool="play", samples=[{"value": 6}], scene_events=[{"physics_tick": 9}],
                     scene_landmarks=["o"*3500])
        original = dict(diagnosis=dict(reproduction=dict(observed_interaction=dict(
            replay=dict(tool="play", args={}), readback=dict(tool="play", observation_id=3))),
            recorded_replays=[scene]))
        archive = {}
        version = deepcopy(original)
        result = replay_review.compact_handoff(original, archive=archive)
        preview = result["diagnosis"]["recorded_replays"][0]
        self.assertEqual(original, version)
        self.assertTrue(preview["archived"])
        self.assertEqual(preview["scene_events"], scene["scene_events"])
        self.assertEqual(preview["samples"], scene["samples"])
        self.assertEqual(archive[4]["recorded_replay"], scene)
        self.assertEqual(replay_review.compact_handoff(result, archive=archive), result)
