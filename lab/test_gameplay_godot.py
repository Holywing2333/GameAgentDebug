import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from gameplay_agent import evidence, reflection
from gameplay_agent.godot import (GodotReplay, MARKER, PROBE, _spec, calibrate_interaction,
                                  interaction_samples, planned_interaction)
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.public_context import mechanic_passages
from gameplay_agent.replay import coordinate, observed_after_step, samples, scene_path
from gameplay_agent.scene_contrast import _connects_heights, _occupied, _peer_outliers, _run_up, contrast_scenes
from gameplay_agent.scene_trials import _candidate, _effect, _requirements, _selected_control, _single_hypothesis
from gameplay_agent.workspace import Workspace


FIXTURE = Path(__file__).resolve().parent / "door" / "godot"
TRACE = {"scene": "res://world.tscn", "steps": [
    {"call": "take_key", "args": ["player"]}, {"call": "use_door", "args": ["player", "door_c"]},
    {"wait": 1}, {"observe": "is_open", "node": "door_c"}, {"observe": "player_has_key"},
]}


class GodotTests(unittest.TestCase):
    def test_contact_margin_requires_a_regular_observed_grid_and_visible_outbound_trip(self):
        from gameplay_agent.contact_margin import margin_option, measured_margin

        points = [0, 1, 4, 7, 8, 7, 4, 1, 0]
        original = {"axis": "global_position.x", "ticks_per_second": 40,
                    "deck": {"half": [2, 1]}, "tick_value": [[i*20, v] for i,v in enumerate(points)]}
        option = margin_option(original, 4, [5, 6, 7], 3)
        self.assertEqual(option["value"], 8)
        self.assertIsNone(margin_option(original, 4, [5, 6.2, 7], 3))
        self.assertIsNone(margin_option(original, 4, [6, 7, 8], 3))
        self.assertIsNone(margin_option(original, 4, [5, 5, 6], 3))
        self.assertIsNone(margin_option({**original, "axis": "global_position.y"}, 4, [5, 6, 7], 3))
        self.assertIsNone(margin_option({**original, "ticks_per_second": 0}, 4, [5, 6, 7], 3))
        model = option["margin_model"]
        def sweep(scale):
            return {"tick_value": [[i*20, i*scale] for i in range(9)]}
        self.assertIsNone(measured_margin(original, sweep(0), model))
        self.assertIsNone(measured_margin(original, sweep(0.25), model))
        self.assertIsNone(measured_margin(original, original, model))
        a,b = measured_margin(original, sweep(1), model)
        self.assertGreater(b, a)

    def test_current_mechanic_retrieves_the_public_rule_and_keeps_line_numbers(self):
        task = SimpleNamespace(benchmark="project", progression=[{"document": "play.md", "line": 1}],
                               prompt="# Progression\nBoard a raft.\nUse a wind switch to raise the bridge.\n"
                                      "A switch also controls the lamps.\nAvoid lava.")
        document, lines = _requirements(SimpleNamespace(task=task))
        self.assertEqual(document["origin"], "task_prompt")
        for name in ("WindSwitch", "wind_switch_2"):
            matches = mechanic_passages(lines, [name, "switch_offset"])
            self.assertEqual([row["line"] for row in matches], [3, 4])
            self.assertEqual(matches[0]["excerpt"], task.prompt.splitlines()[2])
        self.assertFalse(mechanic_passages(lines, ["torch"]))

    def test_document_passages_use_only_successful_readbacks(self):
        task = SimpleNamespace(progression=[{"document": "play.md", "line": 80}])
        reader = SimpleNamespace(task=task, observation_id=5, observe=lambda spec: (True, "26: Wind rail\n27: Stop"))
        doc, lines = _requirements(reader)
        self.assertEqual(doc["observation_id"], 5)
        self.assertEqual(lines[0], (26, "Wind rail"))
        reader.observe = lambda spec: (False, "27: unavailable")
        self.assertEqual(_requirements(reader), ({}, []))

    def test_cadence_match_needs_an_unambiguous_mechanical_peer(self):
        def row(index, period, axis="x", size=12, scale=1):
            return {"path": f"room{index}.tscn", "node": "Shuttle", "script": "res://shuttle.gd",
                    "axis": "global_position." + axis, "observation_id": index, "deck": {"half": [size, 5]},
                    "values": {"period": period},
                    "tick_value": [[i, scale * abs(4 - i)] for i in range(9)]}

        group = [row(1, 17), row(2, 5, scale=-1), row(3, 6, "y"), row(4, 7, size=4)]
        lead, = _peer_outliers(group)
        match = lead["motion_match"]
        self.assertEqual(match["observations"], [2])
        self.assertEqual(_selected_control(lead, match)["value"], 5)
        for extra in [row(5, 6), row(5, 6, scale=5), row(5, 6, scale=0),
                      {**row(5, 6), "tick_value": [[i, i] for i in range(9)]}]:
            rows = group + [extra] if extra == row(5, 6) else [group[0], extra, *group[2:]]
            item, = _peer_outliers(rows)
            self.assertNotIn("motion_match", item)

    def test_track_length_match_can_only_select_one_supported_local_clock(self):
        def track(index, axis, duration, distance):
            return {"path": f"bay{index}.tscn", "node": "Cart", "script": "res://cart.gd",
                    "axis": "global_position." + axis, "observation_id": index, "deck": {"half": [7, 3]},
                    "values": {"period": duration},
                    "tick_value": [[i, distance * abs(4 - i) / 4] for i in range(9)]}

        rows = [track(0, "x", 1, 15), track(1, "x", 5, 25), track(2, "y", 6, 20)]
        clock = {"node": "Ferry", "axis": "global_position.x", "values": {"period": 3}}
        rows[0]["scene_clocks"] = [clock]
        lead, = _peer_outliers(rows)
        lead["declaration"] = {"anchor": "live"}
        trial = {"decision": "trial", "reason": "same travel rate", **lead["rate_match"]}
        control = _selected_control(lead, trial)
        self.assertEqual(control["scene_sources"], ["Ferry"])
        planned = _single_hypothesis(lead, rows, "")
        self.assertEqual(planned["supported_controls"], lead["supported_controls"])
        self.assertEqual(planned["trial_basis"]["corroborated_defaults"], [])
        first = {"path": "cart.gd", "value": "5.0"}
        lead["declaration"]["defaults"] = [first, first, {"path": "x", "value": "not numeric"}]
        self.assertEqual(_single_hypothesis(lead, rows, "")["trial_basis"]["corroborated_defaults"], [])
        lead["declaration"]["defaults"].append({"path": "cart.tscn", "value": "5"})
        supported, = _single_hypothesis(lead, rows, "")["trial_basis"]["corroborated_defaults"]
        self.assertEqual(supported["control_id"], lead["motion_match"]["control_id"])
        self.assertGreater(len(lead["supported_controls"]), 1)
        self.assertIsNone(_candidate(planned, {"decision": "trial", "value": 5, "reason": "other"}))
        self.assertEqual(_candidate(lead, trial, control)["args"]["value"], "3")
        self.assertIsNone(_candidate(lead, {"decision": "trial", "reason": "unsupported", "value": 3}))
        for options in ([], [{**clock, "axis": "global_position.y"}], [clock, {**clock, "values": {"period": 3.1}}],
                        [{**clock, "values": {"period": 2}}]):
            rows[0]["scene_clocks"] = options
            item, = _peer_outliers(rows)
            self.assertNotIn("rate_match", item)

    def test_contact_window_needs_a_sampled_return_and_ground_activation(self):
        pre = {"control_id": 7, "before_takeoff": {"approach_to": "Elevator"}}
        lead = {"path": "mine.tscn", "sensor": "Pad", "supported_controls": [pre, {"control_id": 8}],
                "windows": {"hold_seconds": 8}}
        motion = {"path": "mine.tscn", "node": "Elevator", "ticks_per_second": 20, "values": {"period": 6},
                  "tick_value": [(i * 15, abs(4-i)) for i in range(9)]}
        script = "for item in pad.get_overlapping_bodies():\n    remaining = hold_seconds"
        pick = _single_hypothesis(lead, [motion], script)
        self.assertEqual(pick["supported_controls"], [pre])
        edge = {"control_id": 8, "point": [17, 4], "hit_node": "PadFloor"}
        approach = {**pre, "before_takeoff": {"approach_to": "Elevator", "takeoff": [17, 4]}}
        trial = {**lead, "supported_controls": [approach, edge]}
        pick = _single_hypothesis(trial, [motion], script, guided=True)
        self.assertEqual(pick["supported_controls"][0]["control_id"], 8)
        self.assertEqual(_single_hypothesis(trial, [motion], script)["supported_controls"], [approach])
        self.assertIs(_single_hypothesis(trial, [motion], "# " + script, guided=True), trial)
        self.assertEqual(len(lead["supported_controls"]), 2)
        for change in ({"path": "other.tscn"}, {"values": {"period": 9}},
                       {"tick_value": [(i*15,i) for i in range(9)]}):
            self.assertIs(_single_hypothesis(lead, [{**motion, **change}], script), lead)
        self.assertIs(_single_hypothesis(lead, [motion], "# " + script), lead)
        short = {**lead, "windows": {"hold_seconds": 2}}
        self.assertIs(_single_hypothesis(short, [motion], script), short)
        self.assertTrue(_occupied([3, 0, 4], [{"point": [3, 2, 4], "half": [1, 1, 1]}]))
        self.assertFalse(_occupied([3, 0, 6], [{"point": [3, 2, 4], "half": [1, 1, 1]}]))

    def test_scene_trial_rejects_unbounded_or_unsupported_change(self):
        lead = {"property": "duration", "path": "room.tscn", "peer_values": [3, 4],
                "declaration": {"anchor": "asset"}}
        trial = {"decision": "trial", "reason": "Compare with the adjacent cycle", "value": 3.5}
        self.assertEqual(_candidate(lead, trial)["args"]["value"], "3.5")
        for item in ({"decision": "keep"}, {**trial, "value": "nan"}, {**trial, "value": 6}, {**trial, "reason": ""}):
            self.assertIsNone(_candidate(lead, item))
        self.assertIsNone(_candidate({**lead, "property": "reward"}, trial))

    def test_spatial_trial_binds_control_to_its_world_point_even_on_shared_terrain(self):
        target = {"control_id": 0, "point": [5, 3, 1], "hit_node": "Floor", "world_delta_from_owner": [-2, -1, 0]}
        sensor = {"path": "room.tscn", "sensor": "Pad", "sensor_world": [10, 3, 1],
                  "declaration": {"anchor": "bound"}, "supported_controls": [target]}
        choice = {"decision": "trial", "control_id": 0, "value": "Vector3(5, 0, 8)", "reason": "supported"}
        self.assertEqual(_selected_control(sensor, choice), target)
        self.assertEqual(_candidate(sensor, choice, target)["args"]["value"], "Vector3(-2, -1, 0)")
        self.assertEqual(_selected_control(sensor, {"value": "Vector3(-2, -1, 0)"}), target)
        for bad in (False, -1, 1, "0", None):
            self.assertIsNone(_selected_control(sensor, {**choice, "control_id": bad}))
        spec = {"args": {"scene": "res://room.tscn", "steps": [{"ray": {"origin": "Pad", "measure": "hit"}}]}}
        row = {"node": "Pad", "property": "ray_hit", "step": 0, "value": False, "physics_tick": 1,
               "origin_world": sensor["sensor_world"]}
        before = json.dumps({"observations": [row]})
        measured = {**row, "value": True, "hit_node": "Floor", "origin_world": [5.000001, 3, 1]}
        after = json.dumps({"observations": [measured]})
        self.assertEqual(_effect(sensor, spec, before, after, target)["control_id"], 0)
        for bad in ({"hit_node": "Wall"}, {"physics_tick": 2}, {"origin_world": [6, 3, 1]}, {"origin_world": None}):
            after = json.dumps({"observations": [{**measured, **bad}]})
            self.assertIsNone(_effect(sensor, spec, before, after, target))

    def test_timing_trial_resolves_a_peer_id_in_the_current_lead_only(self):
        motions = [{"script": "res://lift.gd", "path": f"port{i}.tscn", "node": "Lift",
                    "values": {"duration": value}, "observation_id": i}
                   for i, value in enumerate((9, 4, 3, 4))]
        lead, = _peer_outliers(motions)
        lead["declaration"] = {"anchor": "this-version"}
        self.assertEqual(lead["supported_controls"], [
            {"control_id": 0, "value": 3, "peer_count": 1},
            {"control_id": 1, "value": 4, "peer_count": 2},
        ])
        decision = {"decision": "trial", "control_id": 1, "reason": "compare cycle with most peers"}
        selected = _selected_control(lead, decision)
        self.assertEqual(_candidate(lead, decision, selected)["args"]["value"], "4")
        for invalid in (2, -1, True, "1", None):
            bad = {**decision, "control_id": invalid, "value": "3"}
            self.assertIsNone(_candidate(lead, bad, _selected_control(lead, bad)))
        self.assertIsNone(_selected_control(lead, {**decision, "decision": "keep"}))

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "needs isolated native Godot")
    def test_native_scene_trials_address_two_independent_owners(self):
        from run_gameplay_agent import assemble, parser

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project = root / "project"
            project.mkdir()
            (project / "project.godot").write_text('config_version=5\n[application]\nconfig/name="Test"\n')
            (project / "ferry.gd").write_text('extends AnimatableBody2D\n@export var period := 1.0\n'
                                              'var elapsed := 0.0\nfunc _physics_process(delta):\n'
                                              '\telapsed += delta\n\tposition.x = 10 * sin(TAU * elapsed / period)\n')
            (project / "link.gd").write_text('extends Node2D\n@export var displacement := Vector2.ZERO\n'
                                             'func _ready():\n\t$Pad.position = displacement\n')
            for index, period in enumerate((2, 1, 1)):
                scene = ('[gd_scene load_steps=4 format=3]\n[ext_resource type="Script" path="res://ferry.gd" id="1"]\n'
                         '[ext_resource type="Script" path="res://link.gd" id="2"]\n'
                         '[sub_resource type="RectangleShape2D" id="box"]\nsize = Vector2(30, 10)\n'
                         '[node name="Bay" type="Node2D"]\n[node name="Raft" type="AnimatableBody2D" parent="."]\n'
                         f'script = ExtResource("1")\nperiod = {period}.0\n')
                if index == 1:
                    scene += ('[node name="Link" type="Node2D" parent="."]\nscript = ExtResource("2")\n'
                              'displacement = Vector2(100, 0)\n[node name="Pad" type="Area2D" parent="Link"]\n'
                              '[node name="Floor" type="StaticBody2D" parent="."]\n'
                              '[node name="Shape" type="CollisionShape2D" parent="Floor"]\n'
                              'position = Vector2(5, 5)\nshape = SubResource("box")\n')
                (project / f"bay{index}.tscn").write_text(scene)
            args = parser().parse_args(["swe-game", "--source", str(project), "--godot-bin",
                                        os.environ["GAMEPLAY_TEST_LINUX_GODOT"]])
            task = SimpleNamespace(engine="godot", progression=["cross bays"], writable=lambda path: path.endswith(".tscn"))
            harness = Harness(task, Workspace(project), None, assemble(args, root), Limits(native_calls=12), root,
                              reflection_policy="interaction-review", review=False)
            adapter = harness.interactions["godot_replay"]
            context = adapter.context(harness.workspace)
            self.assertIsNotNone(harness._discover_scene("godot_replay", adapter, context, ["res://bay0.tscn"]))
            plan = {"checks": [], "reproduction": {"input_context": {"godot_replay": context}}}

            def decide(name, handoff, *args, **kwargs):
                if name == "scene_decision":
                    control, = handoff["instance"]["supported_controls"]
                    return {"decision": "trial", "control_id": control["control_id"], "reason": "exercise test mechanism"}
                return {}

            with patch.object(harness, "stage", side_effect=decide):
                plan["progression_audit"] = harness._audit_progression(plan)
                state = reflection.repair(harness, {"diagnosis": plan, "before": []})
            self.assertEqual([row["status"] for row in state["scene_trials"]], ["retained", "retained"])
            self.assertEqual(harness.native_calls, 8)
            self.assertIn("period = 1.0", (project / "bay0.tscn").read_text())
            self.assertRegex((project / "bay1.tscn").read_text(), r"displacement = Vector2\(5(?:\.0)?, 0(?:\.0)?\)")
            self.assertEqual(state["scene_trials"][1]["local_effect"]["point"], [5, 0])
            self.assertEqual(state["after"], [])

    def test_motion_leads_need_distinct_scenes_a_common_script_and_an_isolated_value(self):
        rows = [{"script": "res://shared.gd", "path": f"room_{index}.tscn", "node": "Lift",
                 "values": {"lag": lag, "rate": rate}, "observation_id": index}
                for index, (lag, rate) in enumerate([(0.1, 7), (0.2, 7), (0.3, 2)])]
        leads = list(_peer_outliers(rows))
        self.assertEqual([(lead["property"], lead["measured"]) for lead in leads], [("rate", 2)])
        self.assertEqual(list(_peer_outliers([{**row, "path": "one.tscn"} for row in rows])), [])
        rows[2]["script"] = "res://other.gd"
        self.assertEqual(list(_peer_outliers(rows)), [])

    def test_sensor_contrast_needs_a_measured_miss_and_a_measured_control(self):
        target = {"node": "Panel/Sensor", "owner": "Panel", "origin": [50, 12], "world": [100, 12],
                  "property": "trigger_delta", "surfaces": [{"point": [70, 12]}]}
        discovery = SimpleNamespace(event=2, spec={"args": {"scene": "res://arena.tscn"}},
                                    output=json.dumps({"survey_targets": {"movers": [], "sensors": [target]}}))

        def replay(args):
            steps = json.loads(_spec(args)[1])["steps"]
            self.assertEqual(steps[1]["ray"]["offset"], [0, -16])
            self.assertEqual(steps[2]["ray"]["offset"], [-30, -16])
            self.assertFalse(planned_interaction(args))
            return 3, json.dumps({"observations": rows})

        rows = [{"node": "Panel/Sensor", "property": "ray_hit", "step": 1, "value": False, "origin_world": [100, 12]},
                {"node": "Panel/Sensor", "property": "ray_hit", "step": 2, "error": "missing", "origin_world": [100, 12]}]
        self.assertIsNone(contrast_scenes([discovery], replay, self.fail))
        rows[1].update(value=True, hit_node="Floor")
        del rows[1]["error"]
        result = contrast_scenes([discovery], replay, lambda owner: {"anchor": "verified", "observation_id": 4})
        lead, = result["leads"]
        self.assertEqual(lead["supported_controls"][0]["world_delta_from_owner"], [20, 0])
        self.assertEqual((lead["discovery_id"], lead["observation_id"], lead["declaration"]["observation_id"]), (2, 3, 4))
        rows[1]["origin_world"] = [140, 12]
        self.assertIsNone(contrast_scenes([discovery], replay, self.fail))
        rows[1]["origin_world"] = [100, 12]
        rows[0]["value"] = True
        self.assertIsNone(contrast_scenes([discovery], replay, self.fail))

    def test_pre_jump_control_requires_a_connected_approach_and_a_vertical_transfer(self):
        ledge = {"point": [12, 60], "half": [8, 2]}
        floor = {"point": [50, 60], "half": [30, 2]}
        sensor = {"origin": [-10, 28], "world": [100, 60], "surfaces": [ledge, floor]}
        lift = {"node": "Lift", "axes": "xy", "deck": {"point": [0, 60], "half": [3, 3], "offset_y": -3}}
        control = _run_up(sensor, [lift])
        self.assertEqual(control["point"], [31, 60])
        self.assertIsNone(_run_up({**sensor, "surfaces": [ledge, {**floor, "point": [60, 60]}]}, [lift]))
        self.assertIsNone(_run_up({**sensor, "origin": [90, 28]}, [lift]))
        move = {**lift, "axis": "global_position.y", "tick_value": [[i, 63 - 4*i] for i in range(9)]}
        lateral = [{"node": "Lift", "property": "global_position.x", "value": 0}] * 9
        self.assertTrue(_connects_heights(control, sensor, [move], lateral))
        self.assertFalse(_connects_heights(control, {**sensor, "origin": [-10, 6]}, [move], lateral))
        self.assertFalse(_connects_heights(control, sensor, [move], lateral[:-1]))
        lateral[1] = {**lateral[1], "value": 7}
        self.assertFalse(_connects_heights(control, sensor, [move], lateral))

    def test_run_up_aligns_to_narrow_ledge_and_rejects_an_off_axis_deck(self):
        sensor = {"origin": [13, 5, 12], "world": [15, 1, 7], "surfaces": [
            {"point": [12, 1, 8], "half": [2, 1, 1]}, {"point": [11, 1, 2], "half": [4, 1, 5]}]}
        deck = {"point": [12, 1, 10], "half": [1, 1, 1]}
        self.assertEqual(_run_up(sensor, [{"node": "Cabin", "deck": deck}])["point"], [12, 1, 5])
        self.assertIsNone(_run_up(sensor, [{"node": "Cabin", "deck": {**deck, "point": [16, 1, 10]}}]))

    def test_contrast_reserves_candidate_calls_and_rejects_unmeasured_motion(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            modules = Modules()
            modules.tools["read_replay"] = Tool("Native", False, lambda *_: '{"observations":[]}', native=True)
            harness = Harness(None, Workspace(root), None, modules, Limits(native_calls=4), root)
            mover = {"node": "Bridge", "axes": "xy", "script": "res://bridge.gd", "values": {"period": 2}}
            targets = {"movers": [mover], "sensors": [], "ticks_per_second": 60}
            scenes = [SimpleNamespace(event=index, spec={"args": {"scene": f"res://bay{index}.tscn"}},
                                      output=json.dumps({"survey_targets": targets})) for index in range(3)]
            adapter = SimpleNamespace(contrast_scenes=contrast_scenes)
            self.assertIsNone(harness._contrast_scenes("read_replay", adapter, scenes))
            self.assertEqual(harness.native_calls, 1)
            self.assertEqual(harness.baseline_readbacks, {})

    def test_watch_expands_without_losing_the_actual_input_phase(self):
        trace = {**TRACE, "steps": [
            {"input": ["walk"], "frames": 2},
            {"watch": {"node": "Actor", "observe": "position.x", "every": 3, "count": 3}},
        ]}
        wire = json.loads(_spec(trace)[1])
        self.assertEqual([s.get("wait") for s in wire["steps"] if "wait" in s], [3, 3])
        rows = [{"step": index, "node": "Actor", "property": "position.x", "value": 1.0 + i,
                 "physics_tick": 2 + 3 * i} for i, index in enumerate((1, 3, 5))]
        output = json.dumps({"observations": rows, "input_events": [{"step": 0, "actions": ["walk"], "physics_tick": 0}]})
        self.assertTrue(planned_interaction(trace))
        self.assertEqual(interaction_samples(trace, output), {0, 1, 2})
        self.assertEqual([row["phase"] for row in samples(trace, output)], [0, 2, 4])
        with self.assertRaisesRegex(ValueError, "expanded replay"):
            _spec({**trace, "steps": [trace["steps"][1]] * 13})

    def test_ray_validates_dimensions_and_collision_mask_before_use(self):
        ray = {"origin": "Actors/Trigger", "delta": [0, -4, 0], "measure": "hit", "mask": 1}
        trace = {**TRACE, "steps": [{"ray": ray}]}
        self.assertEqual(json.loads(_spec(trace)[1])["steps"], trace["steps"])
        for invalid in ({"origin": "/root/Trigger"}, {"delta": [0, 0, 0]},
                        {"offset": [0, 1]}, {"mask": True}, {"measure": "raw"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                _spec({**trace, "steps": [{"ray": {**ray, **invalid}}]})

    def test_validate_trace(self):
        for bad in ({"wait": 0}, {"observe": "x", "node": "../owner"}, {"call": "x", "args": [{}]},
                    {"action": "jump", "pressed": "true"}, {"observe": "x", "extra": 1}):
            with self.subTest(step=bad), self.assertRaises(ValueError):
                _spec({"scene": TRACE["scene"], "steps": [bad]})
        with self.assertRaises(ValueError):
            _spec({**TRACE, "scene": "res://../outsider.tscn"})
        self.assertEqual(_spec(TRACE)[0], "world.tscn")

    def test_observation_component_remains_a_read_only_selector(self):
        step = {"observe": "global_position.x"}
        replay = {"scene": TRACE["scene"], "steps": [step]}
        self.assertEqual(json.loads(_spec(replay)[1])["steps"], [step])
        for bad in ({"observe": "global_position.unknown"}, {"call": "global_position.x"}):
            with self.subTest(step=bad), self.assertRaisesRegex(ValueError, "method or property"):
                _spec({"scene": TRACE["scene"], "steps": [bad, step]})

    def test_method_result_selectors_are_bound_to_the_call(self):
        steps = [{"wait": 5}, {"call": "snapshot", "capture": ["/position/x", "/on_floor"]},
                 {"observe": "player_has_key"}]
        replay = {"scene": TRACE["scene"], "steps": steps}
        self.assertEqual(json.loads(_spec(replay)[1])["steps"], steps)
        result = {"observations": [
            {"step": 1, "node": ".", "property": "snapshot()/position/x", "physics_tick": 5, "value": 2.5},
            {"step": 1, "node": ".", "property": "snapshot()/on_floor", "physics_tick": 5, "value": True},
            {"step": 2, "node": ".", "property": "player_has_key", "physics_tick": 5, "value": False},
        ]}
        self.assertEqual([coordinate(sample) for sample in samples(replay, json.dumps(result))], [(1, 5)] * 3)
        result["observations"][0]["step"] = 2
        with self.assertRaisesRegex(ValueError, "declared step"):
            samples(replay, json.dumps(result))
        for capture in (True, [], ["position"], ["/malformed~2"], ["/same", "/same"]):
            with self.subTest(capture=capture), self.assertRaisesRegex(ValueError, "distinct JSON pointers"):
                _spec({**replay, "steps": [{"call": "snapshot", "capture": capture}]})

    def test_method_argument_uses_a_bounded_typed_vector_literal(self):
        def replay(value):
            return {"scene": TRACE["scene"], "steps": [
                {"call": "snapshot", "args": [value], "capture": ["/position/x"]}]}

        typed = {"vector3": [2.5, 0, 0]}
        self.assertEqual(json.loads(_spec(replay(typed))[1])["steps"][0]["args"], [typed])
        for value in ({"vector3": [True, 0, 0]}, {"vector2": [0, 0, 0]}, {"vector3": [float('inf'), 0, 0]},
                      {"vector3": [10**1000, 0, 0]}, {"vector2": [0, 0], "other": 1}, [1, 2]):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "method arguments"):
                _spec(replay(value))
        landmark = {"position_of": "Actors/Start", "offset": [0, 0.5, 0]}
        self.assertEqual(json.loads(_spec(replay(landmark))[1])["steps"][0]["args"], [landmark])
        for value in ({**landmark, "position_of": "/root/Start"}, {**landmark, "position_of": "../Start"},
                      {**landmark, "offset": [0, True]}, {**landmark, "offset": [0]}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _spec(replay(value))

    def test_scene_relative_nodepath_reads_preserve_the_original_sample_step(self):
        trace = {"scene": TRACE["scene"], "steps": [{"wait": 5},
                 {"observe": ["./door_c:is_open", "./door_c:opens_on_use"]}]}
        expected = {"node": "door_c", "observe": ["is_open", "opens_on_use"]}
        self.assertEqual(json.loads(_spec(trace)[1])["steps"][1], expected)
        nested = {**trace, "steps": [trace["steps"][0], {"observe": {"props": trace["steps"][1]["observe"]}}]}
        self.assertEqual(json.loads(_spec(nested)[1])["steps"][1], expected)
        rows = [{"step": 1, "node": "door_c", "property": name, "physics_tick": 5, "value": False}
                for name in expected["observe"]]
        self.assertEqual([coordinate(row) for row in samples(trace, json.dumps({"observations": rows}))], [(0, 5)] * 2)
        multiple = {"observe": ["./door_a:is_open", "./door_b:is_open"]}
        self.assertEqual(json.loads(_spec({**trace, "steps": [multiple]})[1])["steps"],
                         [{"observe": ["door_a:is_open", "door_b:is_open"]}])
        defaulted = {"node": ".", **multiple}
        self.assertEqual(_spec({**trace, "steps": [defaulted]}), _spec({**trace, "steps": [multiple]}))
        self.assertEqual(defaulted["node"], ".")
        for step in ({"node": "door_a", **multiple}, {"node": ".", "observe": ["ready", "actor:ready"]},
                     {"observe": "/root/door_c:is_open"}, {"observe": "../door_c:is_open"},
                     {"node": "door_a", "observe": "door_c:is_open"}, {"node": [], "observe": "door_c:is_open"}):
            with self.subTest(step=step), self.assertRaises(ValueError):
                _spec({**trace, "steps": [step]})

    def test_nested_replay_actions_compile_to_the_same_coordinates(self):
        steps = [{"action": {"node": ".", "action": "jump", "pressed": True}}, {"wait": 1},
                 {"call": {"node": "Player", "method": "snapshot", "capture": [""]}},
                 {"node": "Player", "method": "snapshot", "capture": [""]}]
        trace = {"scene": TRACE["scene"], "steps": steps}
        wire_steps = json.loads(_spec(trace)[1])["steps"]
        self.assertEqual(wire_steps[0], {"action": "jump", "pressed": True})
        self.assertEqual(wire_steps[2:], [{"node": "Player", "call": "snapshot", "capture": [""]}] * 2)
        output = {"observations": [{"step": i, "node": "Player", "property": "snapshot()",
                                   "physics_tick": 1, "value": True} for i in (2, 3)]}
        self.assertEqual([coordinate(r) for r in samples(trace, json.dumps(output))], [(2, 1), (3, 1)])
        with self.assertRaisesRegex(ValueError, "global"):
            bad = {**steps[0]["action"], "node": "Player"}
            _spec({**trace, "steps": [{"action": bad}, *steps[1:]]})

    def test_interaction_samples_require_dispatch_physics_and_no_later_setup(self):
        read = {"node": "Player", "observe": "is_on_floor()"}
        turn = {"input": ["jump", "move_right"], "frames": 4}
        trace = {"scene": TRACE["scene"], "steps": [read, turn, read, {"call": "reset"}, read]}
        self.assertTrue(planned_interaction(trace))
        for miss in ([{"wait": 4}, read], [{"action": "jump", "pressed": True}, read],
                     [{"action": "jump", "pressed": False}, {"wait": 4}, read],
                     [turn, {"call": "reset"}, read]):
            self.assertFalse(planned_interaction({**trace, "steps": miss}))
        for invalid in ({**turn, "frames": True}, {**turn, "frames": 7201}, {**turn, "input": ["jump", "jump"]}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "input step"):
                _spec({**trace, "steps": [invalid, read]})
        rows = [{"step": step, "node": "Player", "property": "is_on_floor()", "physics_tick": tick, "value": False}
                for step, tick in ((0, 0), (2, 4), (4, 4))]
        event = {"step": 1, "actions": turn["input"], "physics_tick": 0}
        payload = {"observations": rows, "input_events": [event]}
        self.assertEqual(interaction_samples(trace, json.dumps(payload)), {1})
        for events in ([], [{**event, "step": 0}], [{**event, "actions": ["jump"]}],
                       [{**event, "physics_tick": 4}]):
            self.assertFalse(interaction_samples(trace, json.dumps({**payload, "input_events": events})))

    def test_calibration_uses_an_unambiguous_declared_action(self):
        trace = {"project": "arena", "scene": TRACE["scene"], "steps": [{"wait": 30}, {"observe": "ready"}]}
        context = {"project": "arena", "declared_input_actions": ["jump", "gb_jump", "interact"]}
        result = calibrate_interaction(trace, context, "The player cannot jump after leaving the gate.")
        self.assertEqual(result["steps"][2]["input"], ["jump"])
        self.assertEqual(trace["steps"], [{"wait": 30}, {"observe": "ready"}])
        self.assertIsNone(calibrate_interaction(trace, context, "Jump and interact."))
        self.assertIsNone(calibrate_interaction(trace, context, "The approach fails."))
        context = {**context, "scenes": [TRACE["scene"]]}
        survey = calibrate_interaction(trace, context, "The approach fails.")
        self.assertTrue(survey["sample_bodies"])
        self.assertFalse(planned_interaction(survey))
        self.assertIsNone(calibrate_interaction({**trace, "scene": "res://unknown.tscn"}, context, "No clue"))
        self.assertIsNone(calibrate_interaction({**trace, "project": "other"}, context, "Jump."))
        setup = {**trace, "steps": [{"call": "reset"}, *trace["steps"]]}
        self.assertIsNone(calibrate_interaction(setup, context, "Jump."))

    def test_input_deadline_observation_keeps_the_checkpoint_across_different_ticks(self):
        condition = {"node": "Actor", "observe": "position.x", "expect": {"min": 2}}
        step = {"input": ["right"], "frames": 20, "until": condition}
        trace = {"scene": TRACE["scene"], "steps": [step, {"node": "Actor", "observe": "position.x"}]}
        self.assertTrue(planned_interaction(trace))

        def output(tick, reached, value):
            return json.dumps({"input_events": [{"step": 0, "actions": ["right"], "physics_tick": 0}],
                "observations": [{"step": 0, "node": "Actor", "property": "until(position.x)",
                                  "physics_tick": tick, "value": reached, "observed": value},
                                 {"step": 1, "node": "Actor", "property": "position.x",
                                  "physics_tick": tick, "value": value}]})

        before, after = output(20, False, 1.3), output(13, True, 2.1)
        self.assertEqual(interaction_samples(trace, after), {0, 1})
        self.assertEqual([coordinate(row) for row in samples(trace, before)], [(0, "condition_end")] * 2)
        self.assertEqual([coordinate(row) for row in samples(trace, after)], [(0, "condition_end")] * 2)
        with self.assertRaisesRegex(ValueError, "condition was reached"):
            samples(trace, output(13, 1, 2.1))
        with self.assertRaisesRegex(ValueError, "inclusive numeric interval"):
            _spec({**trace, "steps": [{**step, "until": {**condition, "expect": {"min": 3, "max": 2}}}]})

    def test_grouped_partial_read_does_not_turn_a_missing_value_into_null(self):
        trace = {"scene": TRACE["scene"], "allow_partial": True, "steps": [
            {"action": "observe", "observe": {"node": ".", "props": ["player_has_key", "unknown"]}},
        ]}
        self.assertEqual(json.loads(_spec(trace)[1])["steps"], [
            {"node": ".", "observe": ["player_has_key", "unknown"]},
        ])
        rows = [
            {"node": ".", "step": 0, "physics_tick": 0, "property": "player_has_key", "value": False},
            {"node": ".", "step": 0, "physics_tick": 0, "property": "unknown", "error": "Missing property: unknown"},
        ]
        output = json.dumps({"observations": rows})
        self.assertEqual([coordinate(row) for row in samples(trace, output)], [(-1, 0), (-1, 0)])
        checks = [{"tool": "godot_replay", "args": trace, "purpose": "target", "select": f"/observations/{i}/value",
                   "expect": expected} for i, expected in enumerate((False, None))]
        self.assertEqual([row["matched"] for row in evidence.check(checks, lambda _: (True, output))], [True, None])
        incompatible = {**trace["steps"][0], "pressed": True}
        with self.assertRaises(ValueError):
            _spec({**trace, "steps": [incompatible]})

    def test_reproduction_requires_observation_after_a_declared_trigger(self):
        first = {"step": 0, "node": ".", "property": "open", "physics_tick": 0, "value": False}
        actions = [{"observe": "open"}, {"wait": 10}, {"observe": "open"}]
        self.assertTrue(observed_after_step({"steps": actions[:1]}, json.dumps({"observations": [first]})))
        self.assertFalse(observed_after_step({"steps": actions[:2]}, json.dumps({"observations": [first]})))
        second = {**first, "step": 2, "physics_tick": 10, "value": True}
        self.assertTrue(observed_after_step({"steps": actions}, json.dumps({"observations": [first, second]})))
        second.pop("value")
        second["error"] = "Unavailable observation"
        self.assertFalse(observed_after_step({"steps": actions}, json.dumps({"observations": [first, second]})))

    def test_malformed_godot_steps_do_not_charge_native_budget(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            runner = GodotReplay("godot:local")
            modules = Modules()
            modules.tools["godot_replay"] = Tool(
                "Godot replay", False, runner.run, native=True, requires_engine=runner.requires_engine)
            harness = Harness(None, Workspace(root), None, modules, Limits(native_calls=1), root)
            spec = {"tool": "godot_replay", "args": {
                "scene": TRACE["scene"], "steps": [{"wait": 2, "observe": "position.x"}],
            }}
            ok, error = harness.observe(spec)
            self.assertFalse(ok)
            self.assertIn("own step", error)
            self.assertEqual(harness.native_calls, 0)

    def test_docker_wiring_and_normalization(self):
        log = b'noise\n' + MARKER + b'{"observations":[{"value":false,"node":"door_c"}]}\n'
        with patch("gameplay_agent.godot._run_bounded", return_value=(0, log, False)) as run:
            output = GodotReplay("godot:local").run(SimpleNamespace(root=FIXTURE), TRACE, 800)
            self.assertEqual(output, '{"observations":[{"node":"door_c","value":false}]}')
            command, timeout = run.call_args.args
            name = run.call_args.kwargs["container"]
            for flag in ("--pull=never", "--network=none", "--read-only", "--cap-drop=ALL", name):
                self.assertIn(flag, command)
            self.assertIn(str(FIXTURE) + ":/candidate:ro", command)
            self.assertLessEqual(timeout, 120)
            self.assertNotIn("take_key", " ".join(command))

    def test_script_error_overrides_observation(self):
        log = MARKER + b'{"observations":[]}\nSCRIPT ERROR: failed'
        with patch("gameplay_agent.godot._run_bounded", return_value=(0, log, True)):
            with self.assertRaisesRegex(ValueError, "SCRIPT ERROR"):
                GodotReplay("godot:local").run(SimpleNamespace(root=FIXTURE), TRACE, 3)

    def test_native_replay_error_preserves_actionable_node_path(self):
        log = b'Asset import progress\nREPLAY ERROR: Missing node: x. Matching scene paths: Devices/X\nEngine shutdown\n'
        with patch("gameplay_agent.godot._run_bounded", return_value=(2, log, False)):
            with self.assertRaisesRegex(ValueError, r"^Godot replay failed: Missing node: x\. Matching scene paths: Devices/X$"):
                GodotReplay("godot:local").run(SimpleNamespace(root=FIXTURE), TRACE, 3)

    def test_failed_property_discovery_preserves_native_landmarks(self):
        origin = {"node": "Actor/Missing", "observe": "position.x"}
        trace = {**TRACE, "steps": [{"observe": {"node": origin["node"], "observe": ["position.x"]}}],
                 "allow_partial": True, "sample_bodies": True}
        self.assertEqual(json.loads(_spec(trace)[1])["steps"], [{"node": origin["node"], "observe": ["position.x"]}])
        returned = {"observations": [{"step": 0, "node": origin["node"], "property": "position.x",
                                     "physics_tick": 0, "error": "Missing node"}],
                    "scene_landmarks": [{"node": "Actor", "class": "CharacterBody3D", "world_position": [0, 0, 0]}]}
        log = MARKER + json.dumps(returned).encode()
        with patch("gameplay_agent.godot._run_bounded", return_value=(0, log, False)):
            replay = GodotReplay("godot:local")
            output = json.loads(replay.run(Workspace(FIXTURE), trace, 3))
            self.assertTrue(output["discovery_only"])
            self.assertEqual(output["scene_landmarks"], returned["scene_landmarks"])
            with self.assertRaisesRegex(ValueError, "produced no observations"):
                replay.run(Workspace(FIXTURE), {**trace, "sample_bodies": False}, 3)

    def test_related_unmeasured_scenes_use_actual_asset_family(self):
        prior = "res://levels/tower_08.tscn"
        siblings = ["res://levels/tower_09.tscn", "res://levels/tower_11.tscn"]
        available = [prior, *siblings, "res://levels/tutorial_09.tscn", "res://extras/tower_12.tscn"]
        self.assertEqual(GodotReplay.related_scenes({"scenes": available}, {prior}), siblings)
        self.assertEqual(GodotReplay.related_scenes({"scenes": available}, {"res://unrelated.tscn"}), [])

    def test_contrast_scope_separates_a_prefab_from_its_authored_siblings(self):
        prefab = "res://parts/Raft.tscn"
        maps = [f"res://worlds/shore{i}.tscn" for i in range(10)]
        other = ["res://worlds/ice1.tscn", "res://worlds/ice2.tscn"]
        context = {"project": "island", "scenes": [prefab, *maps, *other]}
        pick = GodotReplay.contrast_scope
        self.assertEqual(pick(None, context, {prefab, maps[-1]}, []), [maps[-1], *maps[:2]])
        self.assertEqual(pick(None, context, {prefab}, ["island/worlds/ice1.tscn"]), other)
        self.assertEqual(pick(None, context, {maps[1], other[0]}, []), [])

    def test_contrast_scope_requires_a_real_instantiation_for_parent_inference(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Workspace(Path(folder))
            prefab = "res://raft.tscn"
            scene = Path(folder) / "bay2.tscn"
            context = {"scenes": [prefab, "res://bay1.tscn", "res://bay2.tscn"]}
            declaration = '[ext_resource type="PackedScene" path="res://raft.tscn" id="3_abc"]\n'
            scene.write_text(declaration + '[node name="Decoy" instance=ExtResource("4")]\n')
            self.assertEqual(GodotReplay.contrast_scope(workspace, context, {prefab}, []), [])
            scene.write_text(declaration + '[node name="Boat" instance=ExtResource("3_abc")]\n')
            self.assertEqual(GodotReplay.contrast_scope(workspace, context, {prefab}, []),
                             ["res://bay2.tscn", "res://bay1.tscn"])

    def test_discovery_selects_only_a_scene_supported_by_observed_paths(self):
        local = "res://maps/courtyard.tscn"
        other = "res://maps/basement.tscn"
        context = {"project": "game", "scenes": [local, other]}
        references = ["game/maps/courtyard.tscn", "game/notes.md"]
        request = GodotReplay.discover_scene(context, references)
        self.assertEqual(request["scene"], local)
        self.assertTrue(request["sample_bodies"])
        self.assertEqual(_spec(request)[0], "maps/courtyard.tscn")
        self.assertIsNone(GodotReplay.discover_scene(context, [local, other]))
        self.assertIsNone(GodotReplay.discover_scene(context, ["game/maps/missing.tscn"]))

    def test_replay_canonicalizes_a_single_vector_and_a_grouped_read(self):
        trace = {**TRACE, "steps": [
            {"call": {"method": "set_original_position", "node": "Actor", "args": {"vector3": [1, 2, 3]}}},
            {"observe": [{"node": "Actor", "observe": ["position.x"]}]},
        ]}
        steps = json.loads(_spec(trace)[1])["steps"]
        self.assertEqual(steps[0], {"call": "set_original_position", "node": "Actor", "args": [{"vector3": [1, 2, 3]}]})
        self.assertEqual(steps[1], {"observe": ["position.x"], "node": "Actor"})

    def test_replay_resolves_single_nested_project_for_asset_evidence(self):
        output = MARKER + b'{"observations":[]}\n'
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            game = root / "game"
            shutil.copytree(FIXTURE, game)
            runner = GodotReplay("godot:local")
            workspace = Workspace(root)
            with patch("gameplay_agent.godot._run_bounded", return_value=(0, output, False)) as run:
                replay = runner.run(workspace, TRACE, 20)
                self.assertIn(f"{game.resolve()}:/candidate:ro", run.call_args.args[0])
                self.assertEqual(scene_path(TRACE, replay), "game/world.tscn")
                shutil.copytree(FIXTURE, root / "other")
                with self.assertRaisesRegex(ValueError, "workspace-relative folder"):
                    runner.run(workspace, TRACE, 20)
                runner.run(workspace, {**TRACE, "project": "game"}, 20)

    def test_replay_reports_unique_corrected_scene_and_rejects_ambiguous_names(self):
        result = MARKER + b'{"observations":[]}\n'
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            game = root / "game"
            shutil.copytree(FIXTURE, game)
            replay = {**TRACE, "scene": "res://misspelled/world.tscn"}
            adapter = GodotReplay("godot:local")
            workspace = Workspace(root)
            with patch("gameplay_agent.godot._run_bounded", return_value=(0, result, False)):
                output = adapter.run(workspace, replay, 20)
                self.assertEqual(json.loads(output)["resolved_scene"], "res://world.tscn")
                self.assertEqual(scene_path(replay, output), "game/world.tscn")
                (game / "other").mkdir()
                shutil.copyfile(game / "world.tscn", game / "other/world.tscn")
                with self.assertRaisesRegex(ValueError, "Matching names"):
                    adapter.run(workspace, replay, 20)

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_GODOT"), "set GAMEPLAY_TEST_GODOT for the trusted native fixture")
    def test_trusted_fixture_with_real_godot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project = root / "project"
            shutil.copytree(FIXTURE, project)
            with (project / "world.gd").open("a", encoding="utf-8") as script:
                script.write('\n\nfunc snapshot(position: Vector3) -> Dictionary:\n\treturn {"position": position, '
                             '"nodes": [get_node("door_c")], "on_floor": true}\n')
                script.write('\n\nfunc _physics_process(_delta: float) -> void:\n'
                             '\t$Walker2D.move_and_slide()\n\t$Walker3D.move_and_slide()\n')
            scene_path = project / "world.tscn"
            scene_text = scene_path.read_text(encoding="utf-8").replace("load_steps=3", "load_steps=5")
            scene_text = scene_text.replace('[node name="World"',
                                           '[sub_resource type="BoxShape3D" id="RayBox3D"]\nsize = Vector3(4, 1, 4)\n\n'
                                           '[sub_resource type="RectangleShape2D" id="RayBox2D"]\nsize = Vector2(20, 4)\n\n'
                                           '[node name="World"')
            scene_path.write_text(scene_text, encoding="utf-8")
            with scene_path.open("a", encoding="utf-8") as scene:
                scene.write('\n[node name="Walker2D" type="CharacterBody2D" parent="."]\n'
                            '\n[node name="Walker3D" type="CharacterBody3D" parent="."]\n'
                            '\n[node name="Landmark" type="Node3D" parent="."]\n'
                            'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, 1.5, 0, 0)\n'
                            '\n[node name="Mechanisms" type="Node3D" parent="."]\n'
                            '\n[node name="hinged_panel_3" type="Node3D" parent="Mechanisms"]\n'
                            '\n[node name="HingedPanel7" type="Node3D" parent="Mechanisms"]\n'
                            '\n[node name="Ground3D" type="StaticBody3D" parent="."]\n'
                            'position = Vector3(0, -0.5, 0)\n'
                            '\n[node name="Shape" type="CollisionShape3D" parent="Ground3D"]\n'
                            'shape = SubResource("RayBox3D")\n'
                            '\n[node name="Ground2D" type="StaticBody2D" parent="."]\n'
                            '\n[node name="Shape" type="CollisionShape2D" parent="Ground2D"]\n'
                            'shape = SubResource("RayBox2D")\n'
                            '\n[node name="Point2D" type="Marker2D" parent="."]\nposition = Vector2(0, -10)\n')
            trace = {**TRACE, "sample_bodies": True, "steps": [*TRACE["steps"][:3],
                     {"observe": ["./door_c:is_open", "./door_c:opens_on_use", ".:player_has_key"]},
                     {"call": "snapshot", "args": [{"position_of": "Landmark", "offset": [1, 0, 0]}],
                      "capture": ["/position/x", "/nodes/0", "/on_floor"]},
                     {"observe": ["Walker2D:is_on_floor()", "Walker2D:get_platform_velocity().x",
                                  "Walker3D:is_on_floor()", "Walker3D:get_platform_velocity().z",
                                  "Walker2D:is_on_floor", "Walker3D:get_platform_velocity.z",
                                  "Walker3D:on_floor", "Walker2D:platform_velocity.x"]},
                     {"ray": {"origin": "Landmark", "offset": [0, 2, 0], "delta": [0, -4, 0]}},
                     {"ray": {"origin": "Point2D", "delta": [0, 20], "measure": "hit"}},
                     {"ray": {"origin": "Point2D", "delta": [0, 20], "measure": "hit", "mask": 2}}]}
            spec = root / "spec.json"
            spec.write_text(_spec(trace)[1], encoding="utf-8")
            cmd = [os.environ["GAMEPLAY_TEST_GODOT"], "--headless", "--fixed-fps", "60", "--path", str(project),
                   "--log-file", str(root / "godot.log"), "--script", str(PROBE.resolve()), "--", str(spec)]
            env = {**os.environ, "APPDATA": temp, "LOCALAPPDATA": temp, "XDG_DATA_HOME": temp,
                   "XDG_CONFIG_HOME": temp, "XDG_CACHE_HOME": temp}
            result = subprocess.run(cmd, capture_output=True, env=env, timeout=20)
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
            report = next(line for line in result.stdout.splitlines() if line.startswith(MARKER))
            observations = samples(trace, report[len(MARKER):])
            self.assertEqual([o["value"] for o in observations], [False, False, True, 2.5, "door_c", True,
                                                                 False, 0.0, False, 0.0, False, 0.0,
                                                                 False, 0.0, 2.0, True, False])
            self.assertEqual(observations[-3]["hit_node"], "Ground3D")
            self.assertEqual(observations[-2]["hit_node"], "Ground2D")
            self.assertEqual(observations[-2]["distance"], 8.0)
            self.assertIsNone(observations[-1]["distance"])
            self.assertEqual([o["node"] for o in observations[:3]], ["door_c", "door_c", "."])
            self.assertEqual(len({coordinate(o) for o in observations[:3]}), 1)
            self.assertEqual(observations[4]["node_reference"], "door_c")
            runtime = json.loads(report[len(MARKER):])
            self.assertIn("ui_accept", runtime["input_actions"])
            self.assertIn("snapshot", runtime["scene_methods"]["."])
            self.assertIn("is_open", runtime["scene_properties"]["door_c"])
            self.assertNotIn("use", runtime["scene_properties"]["door_c"])
            snapshot = next(m for m in runtime["setup_signatures"]["."] if m["method"] == "snapshot")
            self.assertEqual(snapshot["arguments"], [{"name": "position", "type": "Vector3", "optional": False}])
            self.assertIn({"node": "Point2D", "class": "Marker2D", "world_position": [0, -10]},
                          runtime["scene_landmarks"])
            bad = {**TRACE, "steps": [{"call": "unknown", "node": "DOOR_C", "capture": [""]}]}
            spec.write_text(_spec(bad)[1], encoding="utf-8")
            result = subprocess.run(cmd, capture_output=True, env=env, timeout=20)
            self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
            self.assertIn(b"Missing node: DOOR_C. Matching scene paths: door_c", result.stderr)
            missing = {**TRACE, "steps": [
                {"wait": 3, "until": {"node": "HingedPanel", "observe": "global_position.x", "expect": 2}},
            ]}
            spec.write_text(_spec(missing)[1], encoding="utf-8")
            result = subprocess.run(cmd, capture_output=True, env=env, timeout=20)
            self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
            self.assertIn(b"Missing condition node: HingedPanel. Matching scene paths:", result.stderr)
            self.assertIn(b"Mechanisms/hinged_panel_3 | Mechanisms/HingedPanel7", result.stderr)
            anchor = {**TRACE, "steps": [
                {"call": "snapshot", "args": [{"position_of": "Mechanisms/Missing"}], "capture": ["/position/x"]},
            ]}
            spec.write_text(_spec(anchor)[1], encoding="utf-8")
            result = subprocess.run(cmd, capture_output=True, env=env, timeout=20)
            self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
            self.assertIn(b"Children of Mechanisms: Mechanisms/hinged_panel_3", result.stderr)
            partial = {**TRACE, "allow_partial": True, "steps": [
                {"observe": {"node": ".", "props": ["unknown", "player_has_key"]}},
                {"observe": "is_open", "node": "absent"},
                {"call": "take_key", "args": ["player"]}, {"observe": "player_has_key"},
            ]}
            spec.write_text(_spec(partial)[1], encoding="utf-8")
            result = subprocess.run(cmd, capture_output=True, env=env, timeout=20)
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
            report = next(line for line in result.stdout.splitlines() if line.startswith(MARKER))
            rows = samples(partial, report[len(MARKER):])
            self.assertEqual([row["value"] for row in rows if "value" in row], [False, True])
            self.assertEqual([row["step"] for row in rows if "error" in row], [0, 1])

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "set GAMEPLAY_TEST_LINUX_GODOT in Linux or WSL")
    def test_native_harness_probes_target_and_regression(self):
        from contextlib import redirect_stdout
        import io

        from gameplay_agent.ownership import Ownership
        from gameplay_agent.workspace import Workspace
        from run_gameplay_agent import main
        from test_gameplay_harness import action, report, scripted_gateway

        def trace(door):
            return {**TRACE, "steps": [
                {**step, "args": ["player", door]} if step.get("call") == "use_door" else
                {**step, "node": door} if step.get("node") == "door_c" else step
                for step in TRACE["steps"]]}

        def probe(door):
            return {"tool": "godot_replay", "args": trace(door), "select": "/observations/0/value"}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, run = root / "game", root / "run"
            shutil.copytree(FIXTURE, project)
            scene = project / "world.tscn"
            original = scene.read_text(encoding="utf-8")
            scene.write_text(original.replace('[node name="door_b"', 'opens_on_use = false\n\n[node name="door_b"'),
                             encoding="utf-8")
            prompt = root / "bug.txt"
            prompt.write_text("Player with key cannot open door A. Restore A. Door B opens and door C remains locked.",
                              encoding="utf-8")
            spec = {"path": "world.tscn", "object": "door_a", "property": "opens_on_use"}
            anchor = json.loads(Ownership().trace(Workspace(project), spec, 1))["declarations"][0]["anchor"]
            structural = {**action("read", path="world.tscn"), "purpose": "target", "expect": 'name="door_a"'}
            turns = iter([
                report(hypotheses=["instance override"], probes=[], checks=[structural]),
                action("godot_replay", **trace("door_a")),
                action("trace_property", **spec),
                report(hypotheses=["shared default", "instance override"],
                       probes=[{**probe("door_b"), "predictions": {"shared default": False, "instance override": True}}],
                       checks=[{**probe("door_a"), "purpose": "target", "expect": True},
                               {**probe("door_b"), "purpose": "regression", "expect": True},
                               {**probe("door_c"), "purpose": "regression", "expect": False}]),
                action("set_observed_value", path="world.tscn", anchor=anchor, value="true"),
                report(summary="Repaired the saved instance override"),
                report(summary="Verified target and both neighboring doors", revise=False),
            ])
            with scripted_gateway(turns) as (route, requests), redirect_stdout(io.StringIO()):
                code = main(["project", "--source", str(project), "--task-prompt", str(prompt), "--out", str(run),
                             "--godot-bin", os.environ["GAMEPLAY_TEST_LINUX_GODOT"], "--timeout", "240", *route])
            self.assertEqual(code, 0)
            audit = json.loads((run / "diagnosis_and_repair.json").read_text(encoding="utf-8"))
            self.assertEqual(audit["localization"]["remaining"], ["instance override"])
            self.assertEqual([r["matched"] for r in audit["before"]], [False, True, True])
            self.assertEqual([r["matched"] for r in audit["after"]], [True, True, True])
            self.assertIn("The target failure is still unmeasured", requests[1]["messages"][1]["content"])
            self.assertIn("with a small native replay", requests[1]["messages"][0]["content"])
            self.assertEqual(audit["diagnosis"]["runtime_observations"][0]["tool"], "godot_replay")
            receipt = json.loads((run / "experiment.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["verification"]["status"], "checks_passed")
            self.assertEqual(receipt["verification"]["restored_target_indices"], [0])
            self.assertEqual(scene.read_text(encoding="utf-8").count("opens_on_use = false"), 2)


if __name__ == "__main__":
    unittest.main()
