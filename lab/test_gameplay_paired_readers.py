"""Visible scalar/decision consistency, measured separately from player outcomes."""

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from gameplay_agent.component_trials import _reader_evidence
from gameplay_agent.godot import GodotReplay, _spec
from gameplay_agent.paired_readers import paired_readers, plan, summarize, restored
from gameplay_agent.public_context import mechanic_passages
from gameplay_agent.startup_flow import godot_comparisons
from gameplay_agent.workspace import Workspace


SOURCE = """extends Node
var phase := 0.0
func _physics_process(delta: float) -> void:
    phase += delta

func temperature(u: float) -> float:
    return 15.0 + 10.0 * sin(u * 4.0)
func display() -> float:
    return temperature(phase)

func warning_at(x: float) -> bool:
    return temperature(x * 0.5) >= 20.0
func warning() -> bool:
    return warning_at(phase)
"""

RULE = "| Thermal gauge | Issue a warning at readings of 20 degrees or more. |"


class ReaderTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.ws = Workspace(self.root)
        self.source = self.root/"gauge.gd"
        self.source.write_text(SOURCE)
        self.args = {"scene": "res://climate.tscn", "sample_bodies": True}
        actors = {"Gauge": {"script": "res://gauge.gd", "values": {"phase": 0.0}}}
        pairs = []
        self.assertEqual(godot_comparisons(self.ws, self.root, actors, readers=pairs), [])
        self.item, = pairs
        self.spec = plan(self.ws, self.args, self.item)
        _spec(self.spec)

    def test_readers_are_source_bound(self):
        self.assertEqual(self.item["new"], "    return temperature(x) >= 20.0")
        self.assertIsNone(plan(self.ws, self.args, dict(self.item, node="../Unknown")))
        self.assertIsNone(plan(self.ws, self.args, dict(self.item, new="    return false")))
        self.source.write_text(SOURCE.replace("0.5", "0.75"))
        self.assertIsNone(plan(self.ws, self.args, self.item))

    def test_single_use_alias_keeps_the_edit_on_its_definition(self):
        source = SOURCE.replace("return temperature(x * 0.5) >=", "var sample := temperature(x * 0.5)\n    return sample >=")
        item = paired_readers(source, {"phase": 0.0})
        self.assertEqual(item["new"].strip(), "var sample := temperature(x)")
        self.assertIsNone(paired_readers(source.replace("return sample", "emit(sample)\n    return sample"),
                                         {"phase": 0.0}))

    def test_abstain_on_side_effects_unrelated_readers_and_correct_input(self):
        for src in (SOURCE.replace("x * 0.5", "x"),
                    SOURCE.replace("temperature(phase)", "temperature(other)"),
                    SOURCE.replace("return temperature(phase)", "phase += 1\n    return temperature(phase)"),
                    SOURCE.replace("sin(u * 4.0)", "change_resource(u)"),
                    SOURCE.replace("x * 0.5", "x + transform()")):
            self.assertIsNone(paired_readers(src, {"phase": 0, "other": 3}))
        self.assertIsNone(paired_readers(SOURCE, {"phase": False}))

    def _rows(self, shifted):
        tick, rows = 0, []
        for i, step in enumerate(self.spec["steps"]):
            if "wait" in step:
                tick += step["wait"]
                continue
            measurement = (11, 21, 14, 18, 23)[(i//3) % 5]
            alarm = measurement >= 20
            if shifted and i//3 == 2:
                alarm = True
            rows.append(dict(physics_tick=tick, step=i, node="Gauge", property=step["call"]+"()",
                             value=alarm if step["call"] == "warning" else measurement))
        return rows

    def test_recheck_requires_citation_unchanged_measurement_and_aligned_samples(self):
        def parse(rows):
            return summarize(self.item, json.dumps({"observations": rows}))
        before = parse(self._rows(True))
        item = dict(self.item, measurement=before)
        self.assertLess(before["separation"], 0)
        rows = self._rows(False)
        after = parse(rows)
        self.assertEqual(restored(item, after, RULE)["public_boundary"], 20.0)
        self.assertIsNone(restored(item, after, "Sensor present"))
        self.assertIsNone(restored(item, after, "Threshold between 19 and 20"))
        self.assertIsNone(restored(item, after, "Threshold of 18"))
        self.assertIsNone(restored(item, before, RULE))
        rows[0]["value"] += 1
        self.assertIsNone(restored(item, parse(rows), RULE))
        rows[0]["physics_tick"] = 1
        self.assertIsNone(parse(rows))
        self.assertIsNone(parse(rows[:-2]))
        self.assertEqual(mechanic_passages([(1, "The thermal gauge exists."), (2, RULE)],
                                           ["thermal_gauge"])[0]["line"], 2)

    def test_review_sees_competing_readings_and_only_supported_numeric_matches(self):
        before = summarize(self.item, json.dumps({"observations":self._rows(True)}))
        item = dict(self.item, measurement=before)
        h = SimpleNamespace(observation_id=112)
        rules = [{"excerpt":"Range 19 to 20"}, {"excerpt":RULE}]
        def trial(shifted):
            return _reader_evidence(h, item, json.dumps({"observations":self._rows(shifted)}), False, rules)
        self.assertIsNone(trial(True))
        result = trial(False)
        self.assertEqual(list(result["distinct_numeric_matches"]), ["R2"])
        self.assertEqual(result["observation_id"], 112)
        self.assertEqual(result["changed_readings"][0]["scalar"], 14)
        self.assertEqual(result["unchanged_scalar_samples"], len(self._rows(True))//2)

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "needs Linux Godot")
    def test_native_measurements(self):
        (self.root/"project.godot").write_text('config_version=5\n[application]\nconfig/name="Climate"\n')
        (self.root/"climate.tscn").write_text('''[gd_scene load_steps=2 format=3]
[ext_resource type="Script" id="1" path="res://gauge.gd"]
[node name="Lab" type="Node"]
[node name="Gauge" type="Node" parent="."]
script = ExtResource("1")
''')
        replay = GodotReplay(None, binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
        def read():
            return summarize(self.item, replay.run(self.ws, self.spec, 90))
        item = dict(self.item, measurement=read())
        self.source.write_text(SOURCE.replace(self.item["old"], self.item["new"]))
        self.assertIsNotNone(restored(item, read(), RULE))

    def test_supplementary_scene_needs_controller_and_host_evidence(self):
        def host(filename, children, driver):
            lines = ['[gd_scene format=3]', f'[ext_resource type="Script" path="res://{driver}.gd" id="c"]']
            for child in children:
                lines.append(f'[ext_resource type="PackedScene" id="{child}" path="res://{child}.tscn"]')
            lines.extend(['[node name="Test" type="Node"]', 'script = ExtResource("c")'])
            for child in children:
                lines.append(f'[node name="Part" parent="." instance=ExtResource("{child}")]')
            (self.root/filename).write_text("\n".join(lines))
        host("station.tscn", ["dial"], "panel")
        host("workshop.tscn", ["dial", "fuse"], "panel")
        host("cab.tscn", ["dial", "fuse", "bolt"], "vehicle")
        ctx = {"scenes": ["res://station.tscn", "res://workshop.tscn", "res://cab.tscn"]}
        self.assertEqual(GodotReplay.contrast_scope(self.ws, ctx, set(), []), [])
        self.assertEqual(GodotReplay.contrast_scope(self.ws, ctx, {"res://station.tscn"}, []),
                         ["res://workshop.tscn"])
        self.assertEqual(GodotReplay.contrast_scope(self.ws, ctx, {"res://workshop.tscn"}, []), [])
        self.assertEqual(GodotReplay.contrast_scope(self.ws, ctx, {"res://cab.tscn"}, []), [])
