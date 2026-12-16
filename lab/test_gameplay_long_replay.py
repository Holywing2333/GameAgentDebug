"""Exercise long inputs, conditional transitions and clock semantics without any provider."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gameplay_agent.godot import (DESCRIPTION, LIMITS, MARKER, GodotReplay, interaction_samples,
                                  planned_interaction, replay_plan)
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
