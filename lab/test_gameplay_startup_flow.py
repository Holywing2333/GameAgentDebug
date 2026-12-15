import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from gameplay_agent.evidence_graph import EvidenceGraph
from gameplay_agent.godot import GodotReplay, startup_readback, survey_on_read
from gameplay_agent.graph_sources import EXTRACTORS
from gameplay_agent.role_handoff import collect
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.replay_review import InteractionReplay, Readback
from gameplay_agent.startup_flow import differences, godot_comparisons, startup_comparisons
from gameplay_agent.workspace import Workspace

SENDER = """extends Node
@onready var season: Node = $Season
var preset: Dictionary = {}
func _ready() -> void:
    preset = {"wind": {"east": 11, "up": 2, "duration": 7}}
    season.configure(int(preset.wind.east), int(preset.wind.up), preset.wind.duration)
"""
RECEIVER = """extends Node
var speed := Vector2i.ZERO
var duration := 1
func _ready() -> void:
    var spec = {}
    speed = Vector2i(spec.get("east", 0), spec.get("up", 0))
    duration = 2
func configure(e: int, u: int, seconds: int) -> void:
    pass
"""


def snapshot():
    return {".": {"script": "res://driver.gd", "refs": {"season": "Season"},
                  "values": {"preset": {"wind": {"east": 11, "up": 2, "duration": 7}}}},
            "Season": {"script": "res://season.gd", "refs": {}, "values": {"speed": [0, 0], "duration": 2}}}


class StartupTests(unittest.TestCase):
    def test_actual_instance_and_ordered_components(self):
        def source(key):
            return key, SENDER if "driver" in key else RECEIVER

        actors = snapshot()
        report, = startup_comparisons(actors, source)
        self.assertEqual(report["node"], "Season")
        self.assertEqual(report["site"][0], 6)
        self.assertEqual([d["field"] for d in report["differences"]], ["speed", "duration"])
        actors["Season"]["values"] = {"speed": [11, 2], "duration": 7}
        self.assertEqual(startup_comparisons(actors, source), [])
        actors["."]["refs"]["season"] = "Other"
        self.assertEqual(startup_comparisons(actors, source), [])
        self.assertFalse(differences({"count": [("data.count", True)]}, {"count": 2}))

    def test_ineligible_binding_and_source_paths(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = Workspace(root)
            (root/"driver.gd").write_text(SENDER)
            (root/"season.gd").write_text(RECEIVER.replace("pass", "speed = Vector2i(e,u)\n    duration = seconds"))
            self.assertEqual(godot_comparisons(ws, root, snapshot()), [])
            for bad in ("res://../private.gd", "file:///season.gd", "res://D:/external.gd", "res://a.txt"):
                actors = snapshot()
                actors["."]["script"] = bad
                self.assertEqual(godot_comparisons(ws, root, actors), [])

    def test_survey_uses_real_unique_references_and_numbered_sources(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root/"project.godot").write_text("[application]\n")
            for name in ("north", "south"):
                (root/(name+".tscn")).write_text(f'profile = "res://{name}.json"\nscript = "res://driver.gd"')
            (root/"driver.gd").write_text(SENDER)
            (root/"season.gd").write_text(RECEIVER)
            ws = Workspace(root)
            ctx = GodotReplay.input_context(ws)
            self.assertIsNone(GodotReplay.discover_scene(ctx, ["driver.gd"]))
            calls = GodotReplay.discover_scene(ctx, ["north.json", "driver.gd"])
            self.assertEqual(calls["scene"], "res://north.tscn")
            m = Modules()
            m.graph = EvidenceGraph(EXTRACTORS)
            h = Harness(SimpleNamespace(engine="godot"), ws, None, m, Limits(), root)
            result = {"startup_comparisons": godot_comparisons(ws, root, snapshot())}
            h.baseline_readbacks[8] = Readback(8, {"tool": "replay", "args": calls},
                                                json.dumps(result), {}, False, calibration=True)
            handoff = {}
            h._startup_evidence(handoff)
            row, = handoff["startup_comparisons"]
            self.assertEqual(row["observation_id"], 8)
            entry, = collect(m.graph, handoff)["source"]
            self.assertIn(row["source_observation_id"], entry["observation_ids"])
            self.assertIn("func configure", entry["numbered_lines"])
            self.assertEqual(h.native_calls, 0)

    def test_passive_startup_is_reusable_but_cannot_prove_player_input(self):
        args = {"scene": "res://weather.tscn", "steps": [{"observe": "name"}]}
        for step in ({"input": ["start"]}, {"call": "change"}, {"wait": 2, "until": {}}):
            self.assertIsNone(survey_on_read(dict(args, steps=[step, *args["steps"]])))
        self.assertIsNone(survey_on_read(dict(args, sample_bodies=False)))
        combined = survey_on_read(args)
        self.assertTrue(combined["sample_bodies"])
        self.assertNotIn("sample_bodies", args)
        adapter = InteractionReplay(lambda x: False, lambda *a: (), survey_on_read=survey_on_read,
                                    discover_scene=lambda context, refs: context)
        record = {"observations": [{"step": 0, "node": ".", "property": "name", "value": "Day", "physics_tick": 0}],
                  "scene_landmarks": [{"node": "."}]}
        result = Readback.from_result(4, {"tool": "survey", "args": combined}, json.dumps(record),
                                      interaction=adapter, calibration=True)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            h = Harness(SimpleNamespace(engine="other"), Workspace(root), None, Modules(),
                        Limits(native_calls=3), root)
            h.baseline_readbacks[4] = result
            saved = h._discover_scene("survey", adapter, args, [])
            self.assertEqual(saved["discovery"]["observation_id"], 4)
            self.assertEqual(saved["discovery"]["input_sample_count"], 0)
            self.assertIsNone(h._discover_scene("survey", adapter, dict(args, project="other"), []))
            self.assertIsNone(h._discover_scene("survey", adapter, dict(args, scene="res://other.tscn"), []))
            self.assertEqual(h.native_calls, 0)

    def test_discovery_without_a_scalar_can_guide_but_not_prove_a_fix(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            m = Modules()
            adapter = InteractionReplay(lambda x: False, lambda *a: (), startup_readback=startup_readback)
            out = {"observations": [{"node": "Season", "property": "duration", "value": 7}]}
            m.tools["survey"] = Tool("weather", False, lambda *a: json.dumps(out),
                                     native=True, interaction=adapter)
            m.replay_tools.add("survey")
            h = Harness(SimpleNamespace(engine="other"), Workspace(root), None, m, Limits(native_calls=1),
                        root, guided_repair=True, reflection_policy="interaction-review")
            spec = {"tool": "survey", "args": {"scene": "res://view.tscn", "sample_bodies": True,
                                                "steps": [{"call": "prepare"}]}}
            data = {"discovery_only": True, "startup_comparisons": [
                {"script": "weather.gd", "node": "Season", "differences": [{"field": "duration"}]}]}
            h.discovery_only[10] = (spec, data)
            plan = {}
            h._startup_evidence(plan)
            self.assertEqual(plan["startup_comparisons"][0]["observation_id"], 10)
            self.assertEqual(h.baseline_readbacks, {})
            self.assertEqual(h.startup_request["args"]["steps"], [{"observe": ["Season:duration"]}])
            h.frozen_checks = (spec,)
            self.assertIsNone(h.recheck_startup())
            h.frozen_checks = ()
            self.assertEqual(h.recheck_startup()["observations"], out["observations"])
            self.assertEqual(h.native_calls, 1)
            self.assertIsNone(h.recheck_startup())

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "needs Linux Godot")
    def test_native_startup_reports_disagreement_then_clears(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root/"project.godot").write_text('config_version=5\n[application]\nconfig/name="Sky"\n')
            (root/"driver.gd").write_text(SENDER)
            (root/"season.gd").write_text(RECEIVER)
            (root/"view.tscn").write_text('''[gd_scene load_steps=3 format=3]
[ext_resource type="Script" id="1" path="res://driver.gd"]
[ext_resource type="Script" id="2" path="res://season.gd"]
[node name="View" type="Node2D"]
script = ExtResource("1")
[node name="Season" type="Node" parent="."]
script = ExtResource("2")
''')
            replay = GodotReplay(None, binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
            args = {"scene": "res://view.tscn", "steps": [{"observe": "name"}], "sample_bodies": True}
            data = json.loads(replay.run(Workspace(root), args, 90))
            self.assertNotIn("_startup_state", data)
            self.assertEqual(len(data["startup_comparisons"][0]["differences"]), 2)
            check = startup_readback(args, data["startup_comparisons"])
            (root/"season.gd").write_text(RECEIVER.replace("pass", "speed = Vector2i(e,u)\n    duration = seconds"))
            self.assertNotIn("startup_comparisons", json.loads(replay.run(Workspace(root), args, 90)))
            measured = json.loads(replay.run(Workspace(root), check, 90))
            self.assertEqual([r["value"] for r in measured["observations"]], ["(11, 2)", 7])
