"""A local Godot fixture exercises automatic movement with a scripted dialogue."""

import json
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from exploration_ablation import metrics
from gameplay_agent import approach, godot, replay_review
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.providers import Reply
from gameplay_agent.workspace import Workspace


KEYS = ["walk_left", "walk_right", "walk_up", "walk_down"]
SCENE = "res://meadow.tscn"


def meadow(root):
    settings = f'config_version=5\n[application]\nrun/main_scene="{SCENE}"\n[input]\n'
    for key in KEYS:
        settings += key + '={\n"deadzone": 0.5,\n"events": []\n}\n'
    (root / "project.godot").write_text(settings)
    (root / "meadow.tscn").write_text("""[gd_scene load_steps=2 format=3]
[ext_resource type="Script" path="res://walker.gd" id="1"]
[node name="Meadow" type="Node2D"]
[node name="Walker" type="CharacterBody2D" parent="."]
script = ExtResource("1")
[node name="Windmill" type="Marker2D" parent="."]
position = Vector2(144, -64)
""")
    (root / "walker.gd").write_text("""extends CharacterBody2D
func _physics_process(_delta):
    var direction := Input.get_vector("walk_left", "walk_right", "walk_up", "walk_down")
    position += direction * 4.0
    var field := get_parent()
    var mill := field.get_node("Windmill") as Node2D
    if position.distance_to(mill.position) < 12 and not field.has_node("Vane"):
        var vane := preload("res://vane.gd").new()
        vane.name = "Vane"
        field.add_child(vane)
""")
    (root / "vane.gd").write_text("extends Node\nvar spinning := true\n")


@unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "requires isolated Godot 4")
class NativeApproachTests(unittest.TestCase):
    def test_direction_probe_discovers_new_property_without_claiming_success(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        meadow(root)
        runner = godot.GodotReplay(binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
        adapter = replay_review.InteractionReplay(
            godot.planned_interaction, godot.interaction_samples, context=runner.input_context,
            route_control=True, approach_probe=approach.propose)
        modules = Modules()
        modules.replay_tools.add("play")
        modules.tools["play"] = Tool("Play", False, runner.run, native=True, interaction=adapter)
        # The dialogue asks for a single step away from the landmark. No route is supplied.
        first = {"scene": SCENE, "sample_bodies": True, "steps": [
            {"input": ["walk_left"], "frames": 8}, {"observe": "Walker:position.x"}]}
        invalid = dict(observation_id=2, sample=0, purpose="target", expect={"max": 10})
        actual = dict(observation_id=3, sample=0, purpose="target", expect=True)
        replies = iter([{"tool": "play", "args": first}, {"report": {"checks": []}},
                        {"report": {"checks": [invalid, actual]}}])
        prompts = []

        def complete(messages, **kwargs):
            prompts.append(messages)
            if len(prompts) == 3:
                # Reuse the proposed inputs from launch to measure the newly discovered property.
                context, _ = json.JSONDecoder().raw_decode(messages[1]["content"])
                probe = context["diagnostic_approach"]
                self.assertTrue(probe["input_aligned"])
                self.assertIn("spinning", probe["properties_after"]["Vane"])
                steps = probe["steps"] + [{"observe": "Vane:spinning"}]
                return Reply(json.dumps({"tool": "play", "args": {**probe["launch"], "steps": steps}}),
                             "offline", {"completion_tokens": 30})
            return Reply(json.dumps(next(replies)), "offline", {"completion_tokens": 30})

        task = SimpleNamespace(engine="synthetic", prompt="Reach the Windmill.\n# Controls\n" + " ".join(KEYS))
        h = Harness(task, Workspace(root), SimpleNamespace(complete=complete), modules,
                    Limits(calls=6, native_calls=5), root, guided_repair=True, reflection_policy="interaction-review")
        context = {"input_context": {"play": runner.input_context(h.workspace)}}
        h.stage("reproduce", context, 2, reserve_replay={"play"})
        survey, = h.baseline_readbacks.values()
        self.assertLess(survey.samples[0]["value"], 0)
        initial = json.loads(survey.output)
        self.assertNotIn("Vane", initial["scene_properties"])
        self.assertEqual([e["actions"] for e in initial["input_events"]], [["walk_left"]])

        report = h.stage("reproduce", dict(context, previous_gap="no_bound_target"), 2, reserve_replay={"play"})
        self.assertEqual((h.calls, h.native_calls), (4, 3))
        probe = h.baseline_readbacks[2]
        observed = json.loads(probe.output)
        self.assertEqual(probe.samples[0]["property"], "@steer_gap")
        self.assertEqual(observed["steering"][0]["reason"], "within_tolerance")
        self.assertEqual({k for e in observed["input_events"] for k in e["actions"]}, {"walk_right", "walk_up"})
        arrival = observed["after_steering"]
        positions = {p["node"]: p["world_position"] for p in arrival["scene_landmarks"]}
        tolerance = probe.spec["args"]["steps"][0]["steer"]["tolerance"]
        self.assertLessEqual(probe.samples[0]["value"], tolerance)
        self.assertLessEqual(math.dist(positions["Walker"], positions["Windmill"]), math.sqrt(2) * tolerance)
        self.assertIn("spinning", arrival["scene_properties"]["Vane"])
        self.assertEqual(report["replay_events"], [3])
        check, = report["checks"]
        self.assertEqual(check["args"]["steps"][-1], {"observe": "Vane:spinning"})
        self.assertIs(h.baseline_readbacks[3].samples[0]["value"], True)
        with self.assertRaisesRegex(ValueError, "diagnostic"):
            replay_review.bind_report([invalid], h.baseline_readbacks, require_input=True)
        usage = h.usage()
        (root / "usage.json").write_text(json.dumps(usage))
        (root / "exploration.json").write_text(json.dumps(h.explorer.export()))
        counts = metrics(root, {"exploration": usage["exploration"]})
        self.assertEqual(counts["diagnostic_approaches"], 1)
        self.assertEqual(counts["proposed_routes_reached"], 0)
