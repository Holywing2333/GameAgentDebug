"""Synthetic dispatch timing and diagnostic geometry checks, without an engine."""

import json
from types import SimpleNamespace
import unittest

from gameplay_agent import behavior


RULES = behavior.Contract.extract("The lamp must glow.")


def edge(tick, pressed, *actions, step=0):
    return dict(physics_tick=tick, pressed=pressed, actions=list(actions), step=step)


def replay(event, stream, *, end=20, hz=10, **data):
    timing = {"physics_ticks": end, "game_seconds": .25}
    if hz is not None:
        timing["ticks_per_second"] = hz
    output = dict(replay_timing=timing, action_stream=stream, **data)
    return SimpleNamespace(event=event, output=json.dumps(output), calibration=False, input_samples=())


class TimelineTests(unittest.TestCase):
    def test_union_of_holds_and_idle_tail_excludes_leading_and_internal_idle_time(self):
        stream = [edge(2, True, "lift"), edge(4, True, "spin"), edge(7, False, "lift"),
                  edge(8, False, "spin"), edge(11, True, "lift", "tilt"),
                  edge(13, False, "tilt"), edge(14, False, "lift")]
        row = replay(1, stream, input_events=[e for e in stream if e["pressed"]])
        horizon, = RULES.coverage({1: row})["separate_replays"]
        self.assertEqual(horizon["input_held_ticks"], 9)
        self.assertEqual(horizon["released_tail_ticks"], 6)
        self.assertEqual(horizon["nominal_input_held_seconds"], .9)
        self.assertEqual(horizon["nominal_released_tail_seconds"], .6)
        self.assertEqual(horizon["game_seconds"], .25)

    def test_scene_resume_same_tick_switch_and_separate_replays(self):
        stream = [edge(0, True, "lift"), edge(3, True, "lift", step=-1),
                  edge(4, False, "lift"), edge(4, True, "spin"), edge(7, False, "spin")]
        first = replay(1, stream, end=7, input_events=[stream[0], stream[3]])
        second = replay(2, [edge(2, True, "tilt"), edge(5, False, "tilt")], end=10, hz=None)
        a, b = RULES.coverage({1: first, 2: second})["separate_replays"]
        self.assertEqual((a["input_held_ticks"], a["released_tail_ticks"]), (7, 0))
        self.assertEqual((b["input_held_ticks"], b["released_tail_ticks"]), (3, 5))
        self.assertNotIn("nominal_input_held_seconds", b)
        self.assertNotIn("nominal_released_tail_seconds", b)

    def test_only_complete_observed_intervals_are_published(self):
        start, end = edge(2, True, "lift"), edge(6, False, "lift")
        for row in (replay(1, None), replay(1, []), replay(1, [start]), replay(1, [end]),
                    replay(1, [start, end], end=None), replay(1, [start, end], end=5),
                    replay(1, [start, dict(end, physics_tick=1)]), replay(1, [start, dict(end, pressed=0)]),
                    replay(1, [start, dict(end, actions=[])]), replay(1, [start, end], input_events=[]),
                    replay(1, [dict(start, step=-1), end])):
            with self.subTest(trace=row.output):
                horizon, = RULES.coverage({1: row})["separate_replays"]
                self.assertNotIn("input_held_ticks", horizon)
                self.assertNotIn("released_tail_ticks", horizon)


class GeometryTests(unittest.TestCase):
    def assess(self, fields, requires=(0, 1)):
        output = {"observations": [dict(property=name, physics_tick=i+1, value=True, step=i+1)
                                   for i, name in enumerate(fields)], "input_events": [edge(0, True, "lift")]}
        spec = {"select": "/observations/2/value", "expect": True,
                "args": {"steps": [{"input": ["lift"], "frames": 1}, *({"observe": s} for s in fields)]},
                "basis": {"line": 1, "action": "lift", "requires": [
                    {"sample": i, "expect": True} for i in requires]}}
        return behavior.assess(RULES, spec, json.dumps(output), aligned=True)

    def test_geometry_never_qualifies_a_target_or_an_earlier_prerequisite(self):
        for position in range(3):
            for field in ("@steer_gap", "until(@steer_gap)"):
                with self.subTest(position=position, field=field):
                    names = ["active", "ready", "glow"]
                    names[position] = field
                    result = self.assess(names)
                    self.assertEqual((result["authority"], result["reason"]), ("diagnostic", "diagnostic_geometry"))

    def test_unreferenced_measurement_does_not_taint_a_public_outcome(self):
        result = self.assess(["active", "@steer_gap", "glow"], requires=(0,))
        self.assertEqual(result["authority"], "behavior")


if __name__ == "__main__":
    unittest.main()
