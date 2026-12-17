"""Exercise long inputs, conditional transitions and clock semantics without any provider."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gameplay_agent import behavior, replay_review
from gameplay_agent.godot import (DESCRIPTION, LIMITS, MARKER, GodotReplay, _spec, exploratory_read,
                                  interaction_samples, planned_interaction, replay_plan)
from gameplay_agent.replay import coordinate, samples
from gameplay_agent.workspace import Workspace


START = "res://course.tscn"
FINISH = "res://landing.tscn"


def course(project, hz):
    (project / "project.godot").write_text(f'''config_version=5
[application]
run/main_scene="{START}"
[autoload]
Tracker="*res://tracker.gd"
[physics]
common/physics_ticks_per_second={hz}
[input]
cruise={{
"deadzone": 0.5,
"events": []
}}
''', encoding="utf-8")
    for name in ("course", "landing"):
        (project / f"{name}.tscn").write_text(
            f'[gd_scene format=3]\n[node name="{name}" type="Node"]\n', encoding="utf-8")
    (project / "tracker.gd").write_text('''extends Node
var total := 0
var presses := 0
var breaks := 0

func _ready():
    process_mode = Node.PROCESS_MODE_ALWAYS

func _input(event):
    if event.is_action_pressed("cruise"):
        presses += 1

func _physics_process(_delta):
    if Input.is_action_pressed("cruise"):
        total += 1
        if total == 73:
            get_tree().paused = true
        if total == 113:
            get_tree().paused = false
        if total == 1531:
            get_tree().change_scene_to_file("res://landing.tscn")
    elif total > 0:
        breaks += 1
''', encoding="utf-8")


class LongReplayTests(unittest.TestCase):
    def test_scene_path_and_root_fields_have_distinct_coordinates(self):
        args = {"scene": START, "monitor": ["@scene", "@scene:laps"], "steps": [
            {"observe": "@scene"}, {"node": "@scene", "observe": "laps"},
            {"wait": 2, "until": {"observe": "@scene:ready", "expect": True}},
            {"observe": ["@scene:laps", "Cart:speed"]}]}
        wire = json.loads(_spec(args)[1])
        self.assertEqual(wire["monitor"], ["@scene", ".:laps"])
        self.assertEqual(wire["steps"][-1], {"observe": [".:laps", "Cart:speed"]})
        rows = [{"step": i, "node": n, "property": field, "value": value} for i, n, field, value in (
            (0, ".", "@scene", START), (1, ".", "laps", 0), (2, ".", "until(ready)", True),
            (3, ".", "laps", 1), (3, "Cart", "speed", 4))]
        self.assertEqual([s["value"] for s in samples(args, json.dumps({"observations": rows}))],
                         [START, 0, True, 1, 4])

    def test_split_address_call_stays_diagnostic(self):
        output = json.dumps({"observations": [{"step": 1, "node": ".", "property": "laps",
                                               "value": 2, "physics_tick": 3}], "input_events": []})
        for path, node in ((".", {}), (".", {"node": "."}), ("Track/Cart", {})):
            with self.subTest(path=path, node=node):
                args = {"scene": START, "steps": [
                    {"call": path, **node, "method": "_set_laps", "args": [2]}, {"observe": "laps"}]}
                self.assertEqual(json.loads(_spec(args)[1])["steps"][0],
                                 {"node": path, "call": "_set_laps", "args": [2]})
                self.assertFalse(planned_interaction(args))
                self.assertFalse(interaction_samples(args, output))
                spec = {"args": args, "select": "/observations/0/value", "basis": {"line": 1, "action": "cruise"}}
                verdict = behavior.assess(behavior.Contract.extract("Complete two laps."), spec, output, aligned=True)
                self.assertEqual((verdict["authority"], verdict["reason"]), ("diagnostic", "assisted_setup"))

    def test_ambiguous_or_unsafe_addresses_are_rejected(self):
        for step in ({"node": "Cart", "observe": "@scene:laps"}, {"node": "@scene", "observe": "Cart:speed"},
                     {"observe": "@scene:Cart:speed"}, {"call": "go", "method": "stop"},
                     {"call": ".", "node": "Cart", "method": "go"}, {"call": ".", "method": "go()"},
                     {"call": "/root/Cart", "method": "go"}, {"call": "../Cart", "method": "go"},
                     {"call": "@autoload/Tracker", "method": "go"}, {"call": "Track/\0Cart", "method": "go"}):
            with self.subTest(step=step), self.assertRaises(ValueError):
                replay_plan({"scene": START, "steps": [step, {"observe": "name"}]})

    def test_exploration_repeats_last_read_and_binds_the_actual_steps(self):
        press = {"input": ["cruise"], "frames": 4}
        read = {"node": "Cart", "observe": ["speed", "laps"]}
        args = {"scene": START, "allow_partial": True, "steps": [{"observe": "name"}, press, read, press]}
        adjusted = exploratory_read(args)
        self.assertEqual(adjusted["steps"], [*args["steps"], read])
        self.assertIsNone(exploratory_read(adjusted))
        self.assertEqual(replay_plan(adjusted)["planned"]["total_frames"], 8)
        output = json.dumps({
            "input_events": [{"step": i, "physics_tick": tick, "actions": ["cruise"]} for i, tick in [(1, 0), (3, 4)]],
            "observations": [{"step": 0, "node": ".", "property": "name", "value": "Track", "physics_tick": 0},
                             *[{"step": i, "node": "Cart", "property": field, "value": 1, "physics_tick": tick}
                               for i, tick in [(2, 4), (4, 8)] for field in ("speed", "laps")]]})
        adapter = replay_review.InteractionReplay(planned_interaction, interaction_samples)
        trace = replay_review.Readback.from_result(1, {"tool": "play", "args": adjusted}, output, interaction=adapter)
        checks, _, _ = replay_review.bind_report(
            [{"observation_id": 1, "sample": 4, "purpose": "target", "expect": 2}], {1: trace}, require_input=True)
        self.assertEqual(checks[0]["args"], adjusted)
        self.assertEqual(checks[0]["select"], "/observations/4/value")

    def test_exploration_respects_existing_endpoints_and_budgets(self):
        press = {"input": ["cruise"], "frames": 2}
        read = {"observe": "laps"}
        steer = {"steer": {"actor": "Cart", "target": "Depot", "x": ["left", "right"], "y": ["up", "down"],
                           "tolerance": 2}, "frames": 6}
        for steps in ([read, press, {"wait": 1}], [read, steer],
                      [read, {"action": "cruise", "pressed": True}, {"wait": 1}]):
            request = {"scene": START, "steps": steps}
            self.assertEqual(exploratory_read(request), {**request, "steps": [*steps, read], "allow_partial": True})
            self.assertFalse(exploratory_read({**request, "allow_partial": False})["allow_partial"])
        for steps in ([read, {"wait": 2}], [press], [read, press, read], [read, {"call": "reset"}, {"wait": 2}],
                      [read, {**press, "until": {"observe": "laps", "expect": 3}}],
                      [read] * (LIMITS["expanded_steps"] - 1) + [press],
                      [{"observe": ["laps", "name"]}] * (LIMITS["observations"] // 2) + [press]):
            with self.subTest(length=len(steps)):
                self.assertIsNone(exploratory_read({"scene": START, "steps": steps}))
        self.assertIsNone(exploratory_read({"scene": START, "steps": [read, press], "preflight": True}))

    def test_preflight_has_no_native_charge(self):
        with tempfile.TemporaryDirectory() as tmp:
            course(Path(tmp), 30)
            ws = Workspace(Path(tmp))
            runner = GodotReplay("local")
            args = {"preflight": True, "scene": START, "steps": [
                {"input": ["cruise"], "frames": 1800}, {"observe": "@game_seconds"}]}
            self.assertFalse(runner.requires_engine(ws, args))
            self.assertFalse(planned_interaction(args))
            report = json.loads(runner.run(ws, args, 8))
            self.assertNotIn("observations", report)
            self.assertEqual(report["wall_budget"], 8)
            self.assertEqual(report["nominal_seconds"], 60)
            self.assertEqual(report["room"]["total_frames"], LIMITS["total_frames"] - 1800)
            self.assertEqual(report["unconfirmed_actions"], [])
            self.assertIn("@autoload/Tracker", report["autoloads"])
            self.assertEqual(report["replay_limits"], LIMITS)
            self.assertIn(str(LIMITS["total_frames"]), DESCRIPTION)

    def test_bounded_plan_and_read_only_monitors(self):
        read = {"observe": "@scene"}
        for steps in ([{"wait": LIMITS["step_frames"] + 1}, read],
                      [{"wait": LIMITS["step_frames"]}] * 3 + [read],
                      [{"wait": 8, "when": {"observe": "@paused"}}, read],
                      [{"node": "@autoload/../Tracker", "observe": "total"}],
                      [{"observe": "@unknown"}]):
            with self.subTest(steps=steps), self.assertRaises(ValueError):
                replay_plan({"scene": START, "steps": steps})
        for monitors in (["../bad:total"], ["advance()"], ["@scene"] * (LIMITS["monitors"] + 1)):
            with self.subTest(monitors=monitors), self.assertRaises(ValueError):
                replay_plan({"scene": START, "monitor": monitors, "steps": [read]})

    def test_large_trace_retains_every_reading_or_fails_as_one_unit(self):
        with tempfile.TemporaryDirectory() as tmp:
            course(Path(tmp), 60)
            spec = {"scene": START, "steps": [{"observe": "name"}] * 64}
            ws = Workspace(Path(tmp))
            runner = GodotReplay("local")
            rows = [{"step": i, "node": ".", "property": "name", "value": "a" * 360} for i in range(64)]
            result = {"observations": rows, "scene_properties": {"Actor": "large" * 12000}}
            log = MARKER + json.dumps(result).encode()
            with patch("gameplay_agent.godot._run_bounded", return_value=(0, log, False)):
                data = runner.run(ws, spec, 60)
                self.assertGreater(len(data), 20000)
                self.assertLessEqual(len(data.encode()), LIMITS["result_bytes"])
                self.assertEqual(json.loads(data)["observations"], rows)
            for row in rows:
                row["value"] *= 4
            with patch("gameplay_agent.godot._run_bounded", return_value=(0, MARKER + json.dumps(result).encode(), False)):
                with self.assertRaisesRegex(ValueError, "64 KiB"):
                    runner.run(ws, spec, 60)

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "requires isolated Godot 4")
    def test_steer_uses_requested_input_map_and_visible_nodes_only(self):
        runner = GodotReplay(binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            course(project, 60)
            (project / "course.tscn").write_text('''[gd_scene load_steps=2 format=3]
[ext_resource type="Script" path="res://cart.gd" id="1"]
[node name="Depot" type="Node2D"]
[node name="Cart" type="Node2D" parent="."]
script = ExtResource("1")
[node name="Sign" type="Marker2D" parent="."]
position = Vector2(20, -8)
[node name="Concealed" type="Marker2D" parent="."]
visible = false
position = Vector2(25, -8)
''', encoding="utf-8")
            (project / "cart.gd").write_text('''extends Node2D
func _physics_process(_delta):
    position += Vector2(Input.get_axis("ui_left", "ui_right"), Input.get_axis("ui_up", "ui_down"))
''', encoding="utf-8")
            policy = {"actor": "Cart", "target": "Sign", "x": ["ui_left", "ui_right"],
                      "y": ["ui_up", "ui_down"], "tolerance": 0.5}
            args = {"scene": START, "steps": [
                {"steer": policy, "frames": 100},
                {"steer": dict(policy, target="Concealed"), "frames": 20},
                {"node": "Cart", "observe": ["position.x", "position.y"]},
            ]}
            self.assertTrue(planned_interaction(args))
            output = runner.run(Workspace(project), args, 60)
            result = json.loads(output)
            self.assertEqual([r["reason"] for r in result["steering"]], ["within_tolerance", "visible_nodes_required"])
            self.assertEqual([r["value"] for r in samples(args, output)], [20, -8])
            self.assertEqual(result["action_stream"][0]["actions"], ["ui_right", "ui_up"])
            self.assertEqual(result["action_stream"][1]["actions"], ["ui_up"])
            self.assertEqual(interaction_samples(args, output), {0, 1})

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "requires isolated Godot 4")
    def test_sustained_input_across_scenes_and_pause(self):
        runner = GodotReplay(binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
        for hz in (30, 120):
            with self.subTest(hz=hz), tempfile.TemporaryDirectory() as tmp:
                course(Path(tmp), hz)
                ws = Workspace(Path(tmp))
                steps = [
                    {"action": "cruise", "pressed": True},
                    {"wait": 90}, {"observe": "@paused"},
                    {"wait": 2000, "until": {"observe": "@scene", "expect": FINISH}},
                    {"observe": ["name", "@scene"]},
                    {"wait": 2000, "until": {"node": "@autoload/Tracker", "observe": "total",
                                              "expect": {"min": 2800}}},
                    {"action": "cruise", "pressed": False},
                    {"input": ["cruise"], "frames": 5, "when": {"observe": "@scene", "expect": START}},
                ]
                outcome = {"observe": ["@autoload/Tracker:total", "@autoload/Tracker:presses",
                                       "@autoload/Tracker:breaks", ".:@scene", ".:@physics_tick", ".:@game_seconds"]}
                args = {"scene": START, "steps": [*steps, outcome], "monitor": ["@autoload/Tracker:total", "@paused"]}
                output = runner.run(ws, args, 60)
                rows = samples(args, output)
                result = json.loads(output)
                self.assertEqual([r["value"] for r in rows[:5]], [True, True, "landing", FINISH, True])
                self.assertEqual([r["value"] for r in rows[-6:-1]], [2800, 1, 0, FINISH, 2800])
                self.assertAlmostEqual(rows[-1]["value"], (2800 - 40) / hz, places=4)
                self.assertEqual(result["replay_timing"]["ticks_per_second"], hz)
                self.assertEqual(result["replay_timing"]["paused_ticks"], 40)
                self.assertEqual([s["scene"] for s in result["scene_events"]], [START, FINISH])
                self.assertEqual([e["pressed"] for e in result["action_stream"]], [True, False])
                self.assertEqual(result["skipped_steps"][0]["step"], 7)
                self.assertLessEqual(len(result["monitors"]["@autoload/Tracker:total"]["recent"]), 3)
                self.assertEqual(result["monitors"]["@paused"]["changes"], 2)
                self.assertEqual(interaction_samples(args, output), set(range(len(rows))))
                self.assertNotEqual(coordinate(rows[-1]), coordinate({**rows[-1], "scene": START}))
                direct = {"scene": START, "steps": [{"input": ["cruise"], "frames": 2800}, outcome]}
                direct_result = runner.run(ws, direct, 60)
                replayed = samples(direct, direct_result)
                self.assertEqual(json.loads(direct_result)["action_stream_sha256"], result["action_stream_sha256"])
                self.assertEqual([r["value"] for r in rows[-6:]], [r["value"] for r in replayed])
