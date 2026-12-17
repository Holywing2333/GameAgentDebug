"""Transfer between navigation, interaction and timing on independently generated controls."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import autonomy, behavior, evidence, exploration, godot, replay_review, skills
from gameplay_agent.workspace import Workspace


SCENE = "res://mill.tscn"
KEYS = ["walk_left", "walk_right", "walk_up", "walk_down", "pump"]
PUBLIC = "Visit the Windmill. Hold for 2 seconds to finish.\n# Controls\n" + " ".join(KEYS)


class ControlTests(unittest.TestCase):
    def test_envelope_is_only_for_learned_noninteger_replay_gates(self):
        value = 1/37
        logged = float(format(value, ".15f"))
        self.assertFalse(evidence.replay_match(value, logged))
        gate = skills.learned_gate(logged)
        self.assertTrue(evidence.replay_match(value, gate))
        self.assertFalse(evidence.replay_match(value+1e-10, gate))
        for exact in (False, True, 0, 2.0, "phase", None):
            self.assertIs(skills.learned_gate(exact), exact)
        self.assertFalse(evidence.replay_match(0, False))

    def test_no_credit_for_deadline_or_missing_control_effect(self):
        book = skills.SkillBook("play", dict(project=".", scene=SCENE), KEYS, 60, [], compound=True)
        book.navigation = "seek"
        book.options["seek"] = [{"steer": dict(x=KEYS[:2], y=KEYS[2:4])}]
        book.interval = 120
        start = {".:ready": False}
        ready = {".:ready": True}
        trial = SimpleNamespace(boundaries=[(1, 2), (3, 4)])
        def observe(reason, result):
            row = SimpleNamespace(event=7, output=json.dumps(dict(steering=[dict(step=1,reason=reason)])))
            book.feedback(trial, row, [(start,"seek",ready), (ready,"pump",result)])
        observe("deadline", {".:ready": False})
        self.assertFalse(book.followups(ready))
        observe("motion_discontinuity", {})
        self.assertEqual(list(book.followups(ready)), ["pump"])
        self.assertFalse(book.contextual_controls(ready))
        observe("within_tolerance", {".:ready": False})
        self.assertEqual(book.contextual_controls(ready), ["sustain:pump"])
        self.assertFalse(book.contextual_controls(start))

    def play_mill(self, *, change_scene=False):
        root = Path(self.enterContext(TemporaryDirectory()))
        settings = f'config_version=5\n[application]\nrun/main_scene="{SCENE}"\n[input]\n'
        for key in KEYS:
            settings += key + '={\n"deadzone": 0.5,\n"events": []\n}\n'
        (root / "project.godot").write_text(settings)
        (root / "mill.tscn").write_text("""[gd_scene load_steps=2 format=3]
[ext_resource type="Script" path="res://valve.gd" id="1"]
[node name="Mill" type="Node2D"]
script = ExtResource("1")
[node name="Walker" type="CharacterBody2D" parent="."]
[node name="Windmill" type="Marker2D" parent="."]
position = Vector2(128, 0)
""")
        (root / "result.tscn").write_text('[gd_scene format=3]\n[node name="Result" type="Node"]\n')
        script = """extends Node2D
var indoors := false
var pressure := 0
var filled := false
func _physics_process(_delta):
    $Walker.position += Input.get_vector("walk_left", "walk_right", "walk_up", "walk_down") * 4.0
    if not indoors and $Walker.position.distance_to($Windmill.position) < 10.0:
        $Walker.position = Vector2(30, 240)
        indoors = true
    if indoors and Input.is_action_pressed("pump"):
        pressure += 1
        filled = pressure >= 120
"""
        if change_scene:
            script += """        if pressure >= 60:
            get_tree().change_scene_to_file("res://result.tscn")
"""
        (root / "valve.gd").write_text(script)
        workspace = Workspace(root)
        runner = godot.GodotReplay(binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
        context = runner.input_context(workspace)
        adapter = replay_review.InteractionReplay(godot.planned_interaction, godot.interaction_samples)
        survey = dict(tool="play", args=runner.discover_scene(context, [SCENE]))
        rows = {1: replay_review.Readback.from_result(1, survey, runner.run(workspace, survey["args"], 40),
                                                     interaction=adapter, calibration=True)}
        contract = behavior.Contract.extract(PUBLIC)
        book = skills.godot_skills(contract, context, list(rows.values()))
        actor = autonomy.AutonomousPlay(exploration.Features(), contract, None, book,
                                        [dict(line=1, observe="filled", expect=True)], lambda *a, **kw: None)

        def execute(spec, _):
            event = len(rows)+1
            raw = runner.run(workspace, spec["args"], 40)
            rows[event] = replay_review.Readback.from_result(event, spec, raw, interaction=adapter)
            return {"replay_readback": {"observation_id": event}}

        actor.run(adapter, context, rows, execute, lambda _: True, 3)
        self.assertFalse(actor.completed)
        self.assertEqual(actor.plans[1]["executed"], [book.navigation])
        self.assertEqual(actor.plans[1]["steering"][0]["reason"], "motion_discontinuity")
        self.assertEqual(actor.plans[2]["executed"], [book.navigation, "pump"])
        actor.run(adapter, context, rows, execute, lambda _: True, 3)
        self.assertEqual(actor.plans[3]["executed"], [book.navigation, "sustain:pump"])
        return actor, rows

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "requires isolated Godot 4")
    def test_displacement_then_measure_interaction_before_extending_it(self):
        actor, _ = self.play_mill()
        self.assertTrue(actor.completed)
        self.assertIs(actor.plans[3]["measured"][-1][".:filled"], True)
        self.assertEqual(actor.mission.witness, 5)

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "requires isolated Godot 4")
    def test_switch_before_hold_ends_is_followed_by_control_and_earlier_read(self):
        actor, rows = self.play_mill(change_scene=True)
        self.assertFalse(actor.completed)
        self.assertEqual(actor.plans[4]["reason"], "withheld_input")
        self.assertEqual(actor.contrasts[0]["status"], "observed")
        self.assertIn(".:pressure", actor.contrasts[0]["first_changes"])
        self.assertEqual(actor.contrasts[0]["proposed_window"]["signal"], ".:pressure")
        self.assertEqual(actor.brief(rows)["window_measurement"]["observation_id"], 7)
        self.assertGreater(actor.plans[5]["measured"][-1][".:pressure"], 0)
        self.assertFalse(actor.plans[5]["measured"][-1][".:filled"])
