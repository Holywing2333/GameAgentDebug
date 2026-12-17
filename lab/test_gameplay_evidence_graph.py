"""Verify typed ownership, gameplay observations and rollback of evidence."""

import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from gameplay_agent.blueprint import Blueprint
from gameplay_agent.evidence_graph import EvidenceGraph, compact_arguments, replay_excerpt, request_key
from gameplay_agent.graph_sources import EXTRACTORS
from gameplay_agent.harness import Harness, Limits, Modules
from gameplay_agent.ownership import Ownership
from gameplay_agent.workspace import Workspace
from test_gameplay_godot import FIXTURE
from test_gameplay_harness import action, report
from test_gameplay_reflection import run_case


DOORS = ("door_a", "door_b", "door_c")
REPLAY = action("godot_replay", scene="res://world.tscn", steps=[
    {"call": "take_key", "args": ["player"]},
    *({"call": "use_door", "args": ["player", door]} for door in DOORS),
    {"wait": 1},
    *({"observe": field, "node": door} for field in ("is_open", "opens_on_use") for door in DOORS),
])
CHECKS = [
    {**REPLAY, "purpose": purpose, "expect": expected, "select": f"/observations/{i}/value"}
    for i, (purpose, expected) in enumerate([("target", True), ("regression", True), ("regression", False)])
]
TRACE_OWNER = action("trace_property", path="world.tscn", object="door_a", property="opens_on_use")


def faulty_door(root):
    project = root / "door"
    shutil.copytree(FIXTURE, project)
    scene = project / "world.tscn"
    marker = '[node name="door_a" parent="." instance=ExtResource("2_gate")]'
    scene.write_text(scene.read_text(encoding="utf-8").replace(marker, marker + "\nopens_on_use = false"),
                     encoding="utf-8")
    return project


def replay_output(values):
    rows = [{"step": i + 5, "node": step["node"], "property": step["observe"],
             "value": values[i], "physics_tick": 1}
            for i, step in enumerate(REPLAY["args"]["steps"][5:])]
    return json.dumps({"observations": rows})


class EvidenceGraphTests(unittest.TestCase):
    def test_exact_guard_sample_does_not_inherit_an_earlier_divergence(self):
        with TemporaryDirectory() as tmp:
            ws = Workspace(faulty_door(Path(tmp)))
            graph = EvidenceGraph(EXTRACTORS)
            replay = action("godot_replay", scene="res://world.tscn", steps=[
                {"observe": "level"}, {"wait": 20}, {"observe": ["level", "ready"]}])
            guard = {**replay, "select": "/observations/1/value", "expect": {"min": 5}, "purpose": "regression"}

            def capture(event, first, second, tick):
                values = [
                    {"step": 0, "node": ".", "property": "level", "value": first, "physics_tick": 0},
                    {"step": 2, "node": ".", "property": "level", "value": second, "physics_tick": tick},
                    {"step": 2, "node": ".", "property": "ready", "value": True, "physics_tick": tick}]
                graph.capture(ws, replay, json.dumps({"observations": values}), event)
                graph.bind_checks([{"check": guard, "matched": second >= 5}], {request_key(replay): event})

            capture(1, 12, 8, 20)
            base = graph.checkpoint()
            graph.invalidate("clock.gd")
            capture(2, 7, 3, 20)
            earliest, trigger = graph.compare_changes(base, (0,))
            self.assertEqual((earliest[0]["before"], earliest[0]["after"]), (12, 7))
            self.assertEqual((trigger[0]["before"], trigger[0]["after"]), (8, 3))
            self.assertEqual(trigger[0]["select"], guard["select"])
            self.assertEqual(trigger[0]["before_tick"], 20)
            capture(3, 7, 3, 21)
            self.assertEqual(graph.compare_changes(base, (0,)), ([dict(earliest[0], after_event=3)], []))

    def test_handoff_keeps_observed_lines_for_assets_named_in_diagnosis(self):
        with TemporaryDirectory() as tmp:
            ws = Workspace(faulty_door(Path(tmp)))
            graph = EvidenceGraph(EXTRACTORS)
            graph.capture(ws, action("read", path="world.tscn"), '84: [node name="door_a" parent="."]', 1)
            graph.capture(ws, action("read", path="gate.gd"), '13: func use(key):', 2)
            handoff = graph.recent_reads("Reproduce the instance described in world.tscn")
            self.assertEqual([row["observation_id"] for row in handoff], [1])
            self.assertEqual(handoff[0]["facts"][0]["text"], '[node name="door_a" parent="."]')
            graph.invalidate("world.tscn")
            self.assertFalse(graph.recent_reads("world.tscn"))

    def test_handoff_keeps_both_same_tick_and_timed_replay_readbacks(self):
        with TemporaryDirectory() as tmp:
            ws = Workspace(faulty_door(Path(tmp)))
            graph = EvidenceGraph(EXTRACTORS)
            steps = [{"observe": "is_open", "node": "door_a"}, {"wait": 1}] * 6
            replay = action("godot_replay", scene="res://world.tscn", steps=steps)
            readings = [{"step": 2 * i, "node": "door_a", "property": "is_open",
                         "physics_tick": i, "value": i > 2} for i in range(6)]
            graph.capture(ws, replay, json.dumps({"observations": readings}), 1)
            graph.capture(ws, action("godot_replay", scene="res://world.tscn", steps=steps[:1]),
                          json.dumps({"observations": readings[:1]}), 2)
            handoff = graph.recent_reads()
            self.assertEqual([row["observation_id"] for row in handoff], [2, 1])
            self.assertEqual([row["physics_tick"] for row in handoff[1]["facts"]], [0, 1, 4, 5])

    def test_returned_node_reference_follows_runtime_observation_to_owner(self):
        with TemporaryDirectory() as tmp:
            ws = Workspace(faulty_door(Path(tmp)))
            graph = EvidenceGraph(EXTRACTORS)
            spec = action("godot_replay", scene="res://world.tscn",
                          steps=[{"call": "focused_door", "capture": [""]}])
            output = {"observations": [{"step": 0, "node": ".", "property": "focused_door()",
                                        "physics_tick": 0, "value": "door_a"}]}
            graph.capture(ws, spec, json.dumps(output), 1)
            graph.capture(ws, TRACE_OWNER, Ownership().trace(ws, TRACE_OWNER["args"], 1), 2)
            self.assertFalse(graph.locate(event=1)["locations"])
            output["observations"][0]["node_reference"] = "door_a"
            graph.capture(ws, spec, json.dumps(output), 3)
            declaration = graph.locate(event=3)["locations"][0]
            self.assertEqual(declaration["object"], "door_a")
            self.assertIn("references_instance", [edge["relation"] for edge in declaration["evidence_path"]])

    def test_different_action_phases_and_engine_ticks_are_not_sibling_evidence(self):
        for mismatch in ("wait", "tick", "missing_tick"):
            with self.subTest(mismatch=mismatch), TemporaryDirectory() as tmp:
                project = faulty_door(Path(tmp))
                actions = [{"observe": "is_open", "node": name} for name in ("door_a", "door_b")]
                actions += [{"observe": "opens_on_use", "node": "door_a"}]
                if mismatch == "wait":
                    actions.append({"wait": 30})
                actions.append({"observe": "opens_on_use", "node": "door_b"})
                replay = action("godot_replay", scene="res://world.tscn", steps=actions)
                output = {"observations": [
                    {"step": step, "node": row["node"], "property": row["observe"],
                     "physics_tick": int(mismatch == "tick" and step == 3),
                     "value": row["node"] == "door_b"}
                    for step, row in enumerate(actions) if "observe" in row
                ]}
                if mismatch == "missing_tick":
                    del output["observations"][-1]["physics_tick"]
                graph = EvidenceGraph(EXTRACTORS)
                graph.capture(Workspace(project), replay, json.dumps(output), 1)
                graph.bind_checks([
                    {"check": {**replay, "purpose": purpose, "expect": True, "select": f"/observations/{i}/value"},
                     "matched": i == 1}
                    for i, purpose in enumerate(("target", "regression"))
                ], {request_key(replay): 1})
                query = graph.locate(check_index=0)
                self.assertEqual(query["contrast"], [])
                self.assertEqual(query["incomparable_pairs"], 1)
                self.assertNotIn("untraced_property", query)

    def test_paired_runtime_evidence_prioritizes_the_instance_owner(self):
        with TemporaryDirectory() as tmp:
            project = faulty_door(Path(tmp))
            ws, graph = Workspace(project), EvidenceGraph(EXTRACTORS)
            graph.capture(ws, REPLAY, replay_output([False, True, False, False, True, False]), 1)
            graph.bind_checks([{"check": spec, "matched": matched}
                               for spec, matched in zip(CHECKS, (False, True, True), strict=True)],
                              {request_key(REPLAY): 1})
            query = graph.locate(check_index=0)
            self.assertEqual(query["contrast"][0]["passing"]["object"], "door_b")
            self.assertEqual(query["untraced_property"],
                             {"path": "world.tscn", "object": "door_a", "property": "opens_on_use"})

            data = Ownership().trace(ws, TRACE_OWNER["args"], 1)
            graph.capture(ws, TRACE_OWNER, data, 2)
            original = graph.locate(check_index=0)
            self.assertNotIn("untraced_property", original)
            owner = original["locations"][0]
            self.assertEqual((owner["path"], owner["object"], owner["property"]),
                             ("world.tscn", "door_a", "opens_on_use"))
            self.assertTrue(owner["anchor"])
            self.assertIn("guard_rule", {node["kind"] for node in graph.export()["nodes"]})
            self.assertEqual([edge["event"] for edge in owner["evidence_path"]][-1], 2)
            self.assertEqual([row["observation_id"] for row in graph.recent_reads()], [2, 1])
            graph.capture(ws, action("inspect", path="project.godot"), "1: config_version=5", 3)

            checkpoint = graph.checkpoint()
            graph.invalidate("gate.gd")  # Includes the script behind the instance, not just the edited .tscn.
            self.assertEqual([row["event"] for row in graph.export()["origins"]], [3])
            self.assertEqual(graph.recent_reads(), [])
            self.assertEqual(graph.locate(check_index=0)["locations"], [])
            graph.restore(checkpoint)
            self.assertEqual(graph.locate(check_index=0), original)
            graph.invalidate(None)
            self.assertFalse(graph.export()["nodes"])

    def test_unity_scene_identity_and_meta_invalidation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            guid = "0123456789abcdef0123456789abcdef"
            (root / "Door.prefab.meta").write_text(f"fileFormatVersion: 2\nguid: {guid}\n", encoding="utf-8")
            (root / "Door.prefab").write_text("--- !u!114 &42\nMonoBehaviour:\n  openOnUse: 1\n",
                                              encoding="utf-8")
            (root / "Room.unity").write_text(
                f"""--- !u!1001 &12
PrefabInstance:
  m_Modification:
    m_Modifications:
    - target: {{fileID: 42, guid: {guid}, type: 3}}
      propertyPath: openOnUse
      value: 0
      objectReference: {{fileID: 0}}
  m_SourcePrefab: {{fileID: 100100000, guid: {guid}, type: 3}}
""", encoding="utf-8")
            ws, graph = Workspace(root), EvidenceGraph(EXTRACTORS)
            trace = action("trace_property", path="Room.unity", object="12", source_id="42", property="openOnUse")
            graph.capture(ws, trace, Ownership().trace(ws, trace["args"], 1), 1)
            result = json.loads(graph.query(ws, {"path": "Room.unity", "object": "12/42", "property": "openOnUse"}, 1))
            self.assertEqual([row["path"] for row in result["locations"]], ["Room.unity", "Door.prefab"])
            self.assertEqual(result["locations"][0]["layer"], "prefab_override")
            graph.invalidate("Door.prefab.meta")
            self.assertFalse(graph.export()["nodes"])

    def test_blueprint_pin_selector_preserves_edge_direction(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "door.uasset").touch()
            ws, graph = Workspace(path), EvidenceGraph(EXTRACTORS)
            spec = action("bp_graph", path="door.uasset", graph="EventGraph")
            graph.capture(ws, spec, json.dumps([{"id": "Use", "title": "Use door", "pins": [
                ["then", "out", "", [{"node": "Timeline", "pin": "PlayFromStart"}]]]}]), 1)
            graph.bind_checks([{"check": {**spec, "purpose": "target", "expect": "Play",
                                         "select": "/0/pins/0/3/0/pin"}, "matched": False}],
                              {request_key(spec): 1})
            result = graph.locate(check_index=0)
            pin = result["locations"][0]
            self.assertEqual((pin["object"], pin["pin"], pin["direction"]), ("Timeline", "PlayFromStart", "in"))
            self.assertEqual(result["locations"][1]["evidence_path"][-1],
                             {"from": "Use.then", "relation": "wired_to", "to": "Timeline.PlayFromStart", "event": 1})

    def test_blueprint_edge_requires_consistent_endpoints_and_an_explicit_target(self):
        edge = {"from_node": "Sensor", "from_pin": "ready", "to_node": "Motor", "to_pin": "resume"}
        source = {"name": "ready", "direction": "out", "value": "", "links": []}
        dest = {"name": "resume", "direction": "in", "value": "", "links": []}
        nodes = [{"id": "Sensor", "title": "Sensor", "pins": [source]},
                 {"id": "Motor", "title": "Motor", "pins": [dest]}]
        view = {"graphs": [{"name": "Logic", "nodes": nodes}]}
        args = {"path": "Content/Ferry.uasset", "graph": "Logic", "edge": edge}
        self.assertFalse(json.loads(Blueprint.page(view, args))["connected"])
        with self.assertRaises(ValueError):
            Blueprint.page(view, {**args, "edge": {**edge, "to_pin": "typo"}})
        source["links"].append({"node": "Motor", "pin": "resume"})
        with self.assertRaises(ValueError):
            Blueprint.page(view, args)
        dest["links"].append({"node": "Sensor", "pin": "ready"})
        self.assertTrue(json.loads(Blueprint.page(view, args))["connected"])
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            editor = root / "Engine/Binaries/Win64/UnrealEditor-Cmd.exe"
            editor.parent.mkdir(parents=True)
            editor.touch()
            asset = root / args["path"]
            asset.parent.mkdir()
            asset.touch()
            adapter, modules = Blueprint(root, root), Modules()
            adapter.graphs[asset] = (adapter._signature(asset), view)
            adapter.register(modules)
            modules.graph = EvidenceGraph(EXTRACTORS)
            literal = {**action("bp_graph", path=args["path"], graph="Logic"), "purpose": "target", "expect": "resume"}
            typed = {**action("bp_graph", **args), "purpose": "target", "select": "/connected", "expect": True}
            harness = Harness(None, Workspace(root), None, modules, Limits(native_calls=0), root)
            checks = [literal, typed, {**literal, "purpose": "regression"}]
            page = {**literal, "select": "/0/title", "expect": "Sensor"}
            invalid = [literal, {**literal, "select": "/connected", "expect": True},
                       {**page, "select": "/0/pins"}, {**page, "select": "/92/title"},
                       {**typed, "expect": "true"}]
            self.assertEqual([err["index"] for err in harness._preflight_checks(invalid)],
                             list(range(len(invalid))))
            self.assertIn("already passes", harness._preflight_checks([typed, page])[0]["reason"])
            absent = {**typed, "expect": False}
            self.assertEqual(harness._preflight_checks([absent, page, checks[-1]]), [])
            self.assertIn("already fails", harness._preflight_checks([
                {**absent, "purpose": "regression"}])[0]["reason"])
            self.assertTrue(typed["expect"])  # Feedback must not silently invert a target.
            asset.write_bytes(b"changed")
            self.assertEqual(harness._preflight_checks([typed]), [])
            asset.write_bytes(b"")
            self.assertEqual((harness.native_calls, harness.observation_id), (0, 0))
            self.assertEqual([r["matched"] for r in harness.check(checks)], [None, True, True])
            self.assertTrue(any(row.get("pin") == "resume"
                                for row in modules.graph.locate(check_index=1)["locations"]))
            harness.developer_checks = [literal]
            self.assertTrue(harness.check([literal])[0]["matched"])
            source["links"].clear()
            dest["links"].clear()
            self.assertFalse(harness.check([typed])[0]["matched"])

    def test_blueprint_link_only_patch_defaults_absent_operation_lists(self):
        link = {"from_node": "Action", "from_pin": "then", "to_node": "Effect", "to_pin": "execute"}
        draft = {"graph": "EventGraph", "add_links": [link]}
        self.assertEqual(Blueprint._patch(draft),
                         {**draft, "add_nodes": [], "remove_links": []})
        self.assertNotIn("add_nodes", draft)
        with self.assertRaisesRegex(ValueError, "add_links"):
            Blueprint._patch({**draft, "add_links": [dict(link, to_pin="")]})

    def test_blueprint_cache_reads_survive_a_spent_engine_budget(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            editor = root / "Engine/Binaries/Win64/UnrealEditor-Cmd.exe"
            editor.parent.mkdir(parents=True)
            editor.touch()
            asset = root / "Content/Door.uasset"
            asset.parent.mkdir()
            asset.write_bytes(b"original")
            ws = Workspace(root)
            adapter = Blueprint(root, root)
            adapter.graphs[asset] = (adapter._signature(asset), {"graphs": [{"name": "EventGraph", "nodes": []}]})
            modules = Modules()
            adapter.register(modules)
            harness = Harness(None, ws, None, modules, Limits(native_calls=0), root)
            spec = action("bp_graph", path="Content/Door.uasset")
            ok, payload = harness.observe(spec)
            self.assertTrue(ok)
            self.assertEqual(json.loads(payload), [{"name": "EventGraph", "nodes": 0}])
            self.assertEqual(harness.native_calls, 0)
            asset.write_bytes(b"different")
            self.assertEqual(harness.observe(spec), (False, "Native tool-call budget exhausted"))

    def test_partial_diagnosis_handoffs_are_lossless_and_idempotent(self):
        brief = {"diagnosis": {"summary": "Review a conditional operation."}}
        self.assertEqual(compact_arguments(brief), (brief, 0))
        checks_only = {"diagnosis": {"checks": CHECKS}}
        compact, saved = compact_arguments(checks_only)
        self.assertGreater(saved, 0)
        self.assertNotIn("probes", compact["diagnosis"])
        self.assertEqual(compact_arguments(compact), (compact, 0))

    def test_handoff_shares_replay_arguments_without_changing_checks(self):
        plan = {"checks": CHECKS, "probes": []}
        compact, saved = compact_arguments({"diagnosis": plan})
        self.assertGreater(saved, 0)
        self.assertEqual(len(compact["diagnosis"]["tool_requests"]), 1)
        self.assertEqual(compact["diagnosis"]["checks"][2]["args_ref"], 0)
        self.assertEqual(plan["checks"], CHECKS)
        self.assertIn("args", plan["checks"][2])

    def test_folded_replay_keeps_actual_inputs_and_last_read_even_after_batch_clipping(self):
        with TemporaryDirectory() as tmp:
            graph = EvidenceGraph(EXTRACTORS)
            spec = action("godot_replay", scene="res://canal.tscn", steps=[
                {"input": ["pump"], "frames": 8}, {"observe": ["pressure", "ready", "missing"]}, {"wait": 92}])
            common = {"node": ".", "step": 1, "physics_tick": 8}
            readings = [{**common, "property": "pressure", "value": 0},
                        {**common, "property": "ready", "value": False},
                        {**common, "property": "missing", "error": "unavailable"}]
            output = json.dumps({"padding": "x" * 6000, "input_actions": ["pump", "unused"],
                                 "input_events": [{"step": 0, "actions": ["pump"], "physics_tick": 0}],
                                 "replay_timing": {"physics_ticks": 100, "ticks_per_second": 50, "game_seconds": 2},
                                 "observations": readings})
            graph.capture(Workspace(Path(tmp)), spec, output, 17)
            row = {"ok": True, "evidence_event": 17, "observed_revision": 0}
            feedback = {**row, "output": output, "input_coverage": {"dispatched_actions": ["other_run"]},
                        "replay_readback": {"observation_id": 17, "tool": "godot_replay", "input_sample_count": 2,
                                            "samples": [{**readings[1], "sample": 1, "after_input": True}]}}
            clipped = {"reads": [{**row, "output": output[:5000] + "\n[Batch excerpt.]"}]}
            history = [item for result in (feedback, clipped, feedback)
                       for item in ({"role": "assistant", "content": "{}"},
                                    {"role": "user", "content": json.dumps(result)})]
            graph.compact_history(history)
            full = json.loads(history[1]["content"])["replay_readback"]
            batch = json.loads(history[3]["content"])["reads"][0]["replay_readback"]
            for brief in (full, batch):
                self.assertEqual((brief["observation_id"], brief["dispatched"]), (17, ["pump"]))
                self.assertEqual((brief["last_observed_tick"], brief["end_tick"], brief["game_seconds"]), (8, 100, 2))
                self.assertEqual(brief["unobserved_tail_ticks"], 92)
                self.assertTrue(brief["partial_observations"])
                self.assertEqual([r["sample"] for r in brief["samples"]], [0, 1])
                self.assertEqual(brief["samples"][-1]["step"], 1)
                self.assertIs(brief["samples"][-1]["value"], False)
            self.assertTrue(full["samples"][-1]["after_input"])
            self.assertEqual(full["input_sample_count"], 2)
            self.assertNotIn("after_input", batch["samples"][-1])
            self.assertEqual(json.loads(history[-1]["content"]), feedback)
            old = json.dumps(history)
            graph.compact_history(history)
            self.assertEqual(json.dumps(history), old)

    def test_excerpt_preserves_sparse_slots_without_fabricating_controls_or_values(self):
        data = {"input_actions": ["unused"], "excerpt_by_original_slot": {
            str(i): {"step": 1, "value": i, "physics_tick": i} for i in range(12, 24)}}
        row = {"replay_readback": {"observation_id": 4, "calibration": True}, "output": json.dumps(data)}
        brief = replay_excerpt(row)
        self.assertTrue(brief["calibration"])
        self.assertEqual([r["sample"] for r in brief["samples"]], list(range(16, 24)))
        self.assertNotIn("end_tick", brief)
        self.assertNotIn("dispatched", brief)
        data["excerpt_by_original_slot"]["41"] = {"value": "x" * 900, "physics_tick": 103}
        brief = replay_excerpt({**row, "output": json.dumps(data)}, limit=480)
        self.assertLessEqual(len(json.dumps(brief, separators=(",", ":"))), 480)
        self.assertEqual(brief["samples"][-1], {"sample": 41, "physics_tick": 103, "detail_omitted": True})

    def test_optional_malformed_replay_fields_do_not_break_compaction(self):
        row = {"ok": True, "evidence_event": 9, "observed_revision": 0,
               "replay_readback": {"samples": [None, {"sample": []}], "replay_timing": None},
               "output": json.dumps({"padding": "x" * 2500, "input_events": None, "replay_timing": {"physics_ticks": None},
                                     "observations": [None, {"physics_tick": 7, "value": 3}],
                                     "excerpt_by_original_slot": {"unknown": {}}})}
        history = [{}, {"content": json.dumps(row)}, {}, {}]
        EvidenceGraph(EXTRACTORS).compact_history(history)
        brief = json.loads(history[1]["content"])["replay_readback"]
        self.assertEqual(brief["samples"], [{"sample": 1, "physics_tick": 7, "value": 3}])
        self.assertNotIn("end_tick", brief)
        self.assertNotIn("dispatched", brief)

    def test_history_retains_unique_numbered_source_in_place_of_repeated_lists(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        graph, ws = EvidenceGraph(EXTRACTORS), Workspace(root)
        history = []
        listing = "\n".join(f"folder/item_{i}.txt" for i in range(300))
        source = action("read", path="machine.gd")
        (root / "machine.gd").write_text("\n".join(f"set_state({i})" for i in range(120)))

        def add(spec, result):
            history.extend([{"content": json.dumps(spec)}, {"content": json.dumps(result)}])

        def read(event, start, limit):
            output = ws._read("machine.gd", start, limit)
            graph.capture(ws, source, output, event)
            return dict(ok=True, output=output, evidence_event=event, observed_revision=0)

        names = action("list", path=".")
        add(names, dict(ok=True, output=listing))
        add({"reads": [names, source]}, {"reads": [dict(ok=True, output=listing), read(1, 1, 100)]})
        add(source, read(2, 1, 100))
        add(source, read(3, 90, 31))
        latest = history[-1].copy()
        graph.compact_history(history)
        self.assertEqual(history[-1], latest)
        items = json.loads(history[3]["content"])["reads"]
        self.assertLess(len(items[0]["excerpt"]), 500)
        self.assertLess(len(history[1]["content"]), 500)
        self.assertEqual(items[1]["also_in_events"], [2, 3])
        self.assertEqual(items[1]["evidence_event"], 1)
        self.assertNotIn("excerpt", items[1])
        page = json.loads(history[5]["content"])
        self.assertEqual(page["also_in_events"], [3])
        self.assertIn("89: set_state(88)", page["excerpt"])
        self.assertNotIn("90: set_state(89)", page["excerpt"])
        original = json.dumps(history)
        graph.compact_history(history)
        self.assertEqual(json.dumps(history), original)
        graph.invalidate("machine.gd")
        graph.compact_history(history)
        self.assertNotIn("set_state", json.dumps(history))
        self.assertTrue(json.loads(history[5]["content"])["inactive"])

    def test_batch_history_never_expands_beyond_visible_lines_or_crosses_files(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        graph, ws = EvidenceGraph(EXTRACTORS), Workspace(root)
        spec = action("read", path="panel.gd")
        (root / "panel.gd").touch()
        text = "[100 lines]\n" + "\n".join(f"{i}: " + "x"*70 for i in range(1, 101))
        graph.capture(ws, spec, text, 1)
        read = {"ok": True, "output": text[:5000]+"\n[Batch excerpt. Use a narrower read.]",
                "evidence_event": 1, "observed_revision": 0}
        other = action("read", path="sibling.gd")
        (root / "sibling.gd").touch()
        graph.capture(ws, other, text, 2)
        listing = {"ok": True, "output": "a\n"*900}
        latest = {"reads": [listing, {**read, "evidence_event": 2}]}
        history = [{"content": json.dumps(x)} for x in
                   ({"reads": [spec]}, {"reads": [read]}, {"reads": [action("list", path="."), other]}, latest)]
        graph.compact_history(history)
        excerpt = json.loads(history[1]["content"])["reads"][0]["excerpt"]
        self.assertEqual(json.loads(history[-1]["content"]), latest)
        self.assertTrue(excerpt.endswith(text[:5000].splitlines()[-2]))
        self.assertTrue(all(line in text[:5000].splitlines()[:-1] for line in excerpt.splitlines()))
        self.assertNotIn("100: ", excerpt)
        self.assertLessEqual(len(excerpt), 4500)

    def test_history_replaces_old_payload_and_resolves_only_active_observations(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "script.gd").touch()
            ws, graph = Workspace(path), EvidenceGraph(EXTRACTORS)
            output = "1: " + ("a" * 3000)
            graph.capture(ws, action("read", path="script.gd"), output, 1)
            feedback = {"ok": True, "output": output, "evidence_event": 1, "observed_revision": 0}
            history = [{"role": "assistant", "content": "{}"}, {"role": "user", "content": json.dumps(feedback)}] * 2
            history = [row.copy() for row in history]
            graph.compact_history(history)
            compact = json.loads(history[1]["content"])
            self.assertEqual((compact["evidence_event"], compact["observed_revision"]), (1, 0))
            self.assertGreater(graph.counts["compacted_result_chars"], 2000)
            self.assertEqual(json.loads(history[-1]["content"])["output"], output)
            batched = {"reads": [feedback, {"ok": False, "output": "Missing path"}]}
            history[1]["content"] = json.dumps(batched)
            graph.compact_history(history)
            batch = json.loads(history[1]["content"])["reads"]
            self.assertEqual(batch[0]["excerpt"], output[:400])
            self.assertEqual(batch[1], batched["reads"][1])
            self.assertTrue(graph.locate(event=1)["observation_available"])
            graph.invalidate("script.gd")
            self.assertFalse(graph.locate(event=1)["observation_available"])

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "set GAMEPLAY_TEST_LINUX_GODOT in Linux or WSL")
    def test_native_repair_uses_the_restored_graph_and_edit_anchor(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = faulty_door(root)
            prompt = root / "task.txt"
            prompt.write_text("Restore A with the key. Keep B opening and C locked.", encoding="utf-8")
            diagnosis = report(hypotheses=["rule", "instance"], probes=[], checks=CHECKS)
            broad = action("edit", path="gate.gd", old="if has_key and opens_on_use:", new="if has_key:")

            def use_returned_anchor(request):
                feedback, _ = json.JSONDecoder().raw_decode(request["messages"][-1]["content"])
                locations = json.loads(feedback["output"])
                selected = locations["locations"][0]
                self.assertEqual(locations["revision"], 0)
                self.assertEqual(selected["path"], "world.tscn")
                return action("set_observed_value", path=selected["path"], anchor=selected["anchor"], value="true")

            turns = [TRACE_OWNER, diagnosis, broad, report(summary="Overbroad repair"),
                     action("query_evidence", check_index=0), use_returned_anchor,
                     report(summary="Repaired the current instance owner"), report(revise=False)]
            audit, usage, requests = run_case(project, prompt, root / "run", "evidence", turns,
                                              "--godot-bin", os.environ["GAMEPLAY_TEST_LINUX_GODOT"],
                                              "--max-native-calls", "3", "--timeout", "120")
            attempt = audit["reflection"]["attempts"][0]
            self.assertTrue(attempt["rolled_back"])
            self.assertEqual((attempt["tested_evidence_revision"], attempt["retained_evidence_revision"]), (1, 0))
            self.assertEqual(attempt["measured_changes"][0]["object"], "door_c")
            self.assertEqual((attempt["measured_changes"][0]["property"], attempt["measured_changes"][0]["before"],
                              attempt["measured_changes"][0]["after"]), ("is_open", False, True))
            handoff, _ = json.JSONDecoder().raw_decode(requests[4]["messages"][1]["content"])
            self.assertEqual(handoff["handoff"]["reflection_subgoal"]["rejected_evidence"]["revision"], 1)
            self.assertEqual(handoff["handoff"]["current_evidence"]["revision"], 0)
            self.assertEqual(handoff["handoff"]["current_evidence"]["checks"][0]["check_index"], 0)
            self.assertEqual([row["matched"] for row in audit["after"]], [True, True, True])
            self.assertEqual(usage["native_calls"], 3)
            self.assertEqual(usage["evidence_graph"]["restores"], 1)
            self.assertEqual(usage["evidence_graph"]["queries"], 1)
            final = json.loads((root / "run/evidence_graph.json").read_text(encoding="utf-8"))
            self.assertEqual(final["revision"], 2)
            self.assertNotIn(1, {origin["observed_revision"] for origin in final["origins"]})
