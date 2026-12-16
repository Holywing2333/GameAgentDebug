import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import spatial_readers as sr
from gameplay_agent.component_trials import trial_components
from gameplay_agent.godot import GodotReplay
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.replay_review import InteractionReplay
from gameplay_agent.startup_flow import godot_comparisons
from gameplay_agent.workspace import Workspace, WriteJournal


OWNER = """extends Node2D
@onready var beacon = $Beacon
@onready var pilot = $Pilot
func nearby() -> bool:
    return abs(pilot.position.y - beacon.height()) < 6.0
"""
BEACON = """extends Node2D
var slot := 4
func _ready() -> void:
    position = Vector2(1, (slot + 0.5) * 6)
func height() -> float:
    return slot * 6.0
func label() -> Dictionary:
    return {"y": height()}
"""


class SpatialReaders(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.game = self.root/"game"
        self.game.mkdir()
        self.ws = Workspace(self.game)
        self.refs = {"beacon": "Beacon", "pilot": "Pilot"}
        self.actors = {".": {"script":"res://main.gd", "refs":self.refs, "values":{}},
                       "Beacon": {"script":"res://beacon.gd", "refs":{}, "values":{"slot":4}}}

    def discover(self, owner=OWNER, script=BEACON):
        (self.game/"main.gd").write_text(owner)
        (self.game/"beacon.gd").write_text(script)
        pairs = []
        godot_comparisons(self.ws, self.game, self.actors, spatial=pairs)
        return pairs

    def test_requires_public_projection_or_opposite_bounds(self):
        without = BEACON.split("func label")[0]
        self.assertFalse(self.discover(script=without))
        bounds = OWNER + """func clamp_range(v: float) -> float:
    var ref := beacon.height()
    return clampf(v, ref - MARGIN, ref + MARGIN)
"""
        self.assertFalse(self.discover(bounds.replace(" + MARGIN", " + OTHER"), without))
        self.assertTrue(self.discover(bounds, without))
        self.assertTrue(self.discover(OWNER.replace("pilot.position.y - beacon.height()",
                                                    "beacon.height() - pilot.position.y")))
        # Both edges must be evidenced. They can occupy distinct branches.
        bounds = bounds.replace("return clampf(v, ref - MARGIN, ref + MARGIN)",
                                "if v < 0:\n        return ref - MARGIN\n    return ref + MARGIN")
        self.assertEqual(len(self.discover(bounds, without)[0]["mirrored"]), 3)
        self.assertFalse(self.discover(bounds.replace("return ref +", "return ref -"), without))
        self.assertFalse(self.discover(OWNER.replace("abs(", "(")))
        self.assertFalse(self.discover(OWNER.replace("position", "global_position")))
        self.refs["pilot"] = "Hud/Pilot"
        self.assertFalse(self.discover())

    def test_stale_owner_or_component_invalidates_proposal(self):
        for name in ("main.gd", "beacon.gd"):
            pair, = self.discover()
            self.assertEqual(sr.proposal(self.ws, pair)["new"].strip(), "return position.y")
            (self.game/name).write_text("# changed\n")
            self.assertIsNone(sr.proposal(self.ws, pair))

    def test_decline_offsets_motion_and_nontrivial_getters(self):
        for old, new in [("slot * 6.0", "slot * 6.0 + MARGIN"), ("slot * 6.0", "width * 6.0"),
                         ("slot * 6.0", "compute(slot)"), ("return slot", "notify()\n    return slot"),
                         ("func height", "    position.y += speed\nfunc height"),
                         ("func height", "    global_position = target\nfunc height")]:
            self.assertFalse(self.discover(script=BEACON.replace(old, new)))

    def test_three_dimensions_and_invalid_readbacks(self):
        pair, = self.discover(OWNER.replace(".y", ".z"), BEACON.replace('"y"', '"z"')
                              .replace("Vector2(1,", "Vector3(1, 2,").replace("Node2D", "Node3D"))
        self.assertEqual(pair["axis"], "z")
        rows = [dict(step=3*i+int(j==2), node="Beacon", physics_tick=tick, property=key, value=value)
                for i, tick in enumerate(sr._TICKS) for j, (key, value)
                in enumerate([("slot", 4), ("position.z", 27), ("height()", 24)])]
        def measure():
            return sr.summarize(pair, json.dumps(dict(observations=rows)))
        before = pair["samples"] = measure()
        self.assertIsNone(sr.restored(pair, before))
        for row in rows[2::3]:
            row.update(value=27)
        self.assertEqual(sr.restored(pair, measure())["previous_offset"], -3)
        for key, value in [("node","Other"), ("physics_tick",77), ("value",28), ("value",True),
                           ("step",0), ("property","global_position.z")]:
            original = rows[-1]
            rows[-1] = dict(original, **{key:value})
            self.assertIsNone(measure())
            rows[-1] = original
        for row in rows[::3]:
            row["value"] = 9
        self.assertIsNone(sr.restored(pair, measure()))
        rows.pop()
        self.assertIsNone(measure())

    def test_projected_predicate_does_not_substitute_for_a_player_sample(self):
        pair, = self.discover()
        pair["samples"] = [[0, 4, 27, 24, 24, 30]]
        effect = {"samples":[[0, 4, 27, 27, 24, 30]]}
        h = Harness(SimpleNamespace(engine="other"), self.ws, None, Modules(), Limits(), self.root)
        h.spatial_request = {"args":{"project":"."}}
        pair["distance"] = [12, "return abs(pilot.position.y - beacon.height()) <= Rules.RANGE"]
        (self.game/"constants.gd").write_text("class_name Rules\nconst RANGE: float = 3.0\n")
        info = sr.coverage(h, pair, effect)
        self.assertEqual(info["original_interval"], [21, 27])
        self.assertEqual(info["trial_interval"], [24, 30])
        witnesses = info["calculated_examples"]
        self.assertEqual([case["original_condition"] for case in witnesses], [True, False])
        self.assertEqual([case["inside_image_rectangle"] for case in witnesses], [False, True])
        self.assertEqual([case["trial_condition"] for case in witnesses], [False, True])
        (self.game/"constants.gd").write_text("class_name Rules\nconst RANGE := 3 * 2\n")
        self.assertIsNone(sr.coverage(h, pair, effect))
        pair["distance"] = [12, "return abs(pilot.position.y - beacon.height()) <= 3.0 and enabled"]
        self.assertIsNone(sr.coverage(h, pair, effect))
        self.assertIsNone(sr.restored(pair, [[0, 4, 27, 27, 25, 31]]))

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "needs Linux Godot")
    def test_live_scene_standalone_trial_with_review_and_replay(self):
        self.discover()
        (self.game/"project.godot").write_text('config_version=5\n[application]\nconfig/name="Night"\n')
        (self.game/"play.tscn").write_text('''[gd_scene load_steps=4 format=3]
[ext_resource type="Script" id="1" path="res://main.gd"]
[ext_resource type="Script" id="2" path="res://beacon.gd"]
[sub_resource type="GradientTexture2D" id="glow"]
width = 8
height = 12
[node name="Sky" type="Node2D"]
script = ExtResource("1")
[node name="Beacon" type="Node2D" parent="."]
script = ExtResource("2")
[node name="Light" type="Sprite2D" parent="Beacon"]
texture = SubResource("glow")
[node name="Pilot" type="Node2D" parent="."]
''')
        replay = GodotReplay(None, binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
        modules = Modules()
        adapter = InteractionReplay(lambda x: False, lambda *a: (), spatial_probe=sr.probe)
        modules.tools["play"] = Tool("play", False, replay.run, native=True, interaction=adapter)
        modules.replay_tools.add("play")
        task = SimpleNamespace(engine="godot", writable=lambda p:p=="beacon.gd", benchmark="project",
                               progression=[{"document":"guide"}], prompt="The beacon signals pilots near its center.")
        h = Harness(task, self.ws, None, modules, Limits(native_calls=5), self.root,
                    guided_repair=True, reflection_policy="interaction-review")
        args = dict(scene="res://play.tscn", sample_bodies=True, steps=[{"node":"Beacon", "observe":"slot"}])
        spec = {"tool":"play", "args":args}
        ok, output = h.observe(spec)
        self.assertTrue(ok, output)
        h.discovery_only[h.observation_id] = (spec, json.loads(output))
        diag = {}
        h._startup_evidence(diag)
        self.assertEqual(diag["spatial_consistency"]["samples"][0], [0, 4, 27, 24, 21, 33])
        self.assertFalse(h.baseline_readbacks)
        folder = self.root/"backups"
        folder.mkdir()
        h.write_journal = WriteJournal(self.ws, folder)
        h.stage = lambda *a, **kw: {"test":True, "rule_id":"bad"}
        self.assertEqual(trial_components(h, diag, 1)[0]["status"], "declined")
        self.assertFalse(h.write_journal.changed_paths)
        def accept(name, context, *args, **kw):
            self.assertEqual(name, "component_decision")
            self.assertEqual(context["isolated_result"]["projected_coverage"]["trial_interval"], [21, 33])
            self.assertEqual((self.game/"beacon.gd").read_text(), BEACON)
            self.assertFalse(h.write_journal.changed_paths)
            return {"test":True, "rule_id":"R1"}
        h.stage = accept
        report, = trial_components(h, diag, 1)
        self.assertEqual(report["status"], "retained", report)
        self.assertEqual(report["local_effect"]["unchanged_position"], 27)
        self.assertEqual(h.native_calls, 4)


if __name__ == "__main__":
    unittest.main()
