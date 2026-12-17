"""Synthetic native exploration from public goals. The dialogue only reports checks."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import autonomy, behavior, exploration, godot, replay_review, skills
from gameplay_agent.evidence_graph import EvidenceGraph, request_key
from gameplay_agent.graph_sources import EXTRACTORS
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.providers import Reply
from gameplay_agent.workspace import Workspace


# The controls are listed in reverse causal order, after an irrelevant decoration.
CONTROLS = ["polish", "stamp", "wind", "load"]
PUBLIC = """The card must be seated.
The mechanism must then be wound.
The card must then be printed.
After printing the card must be readable.
# Controls
""" + " ".join(CONTROLS)
SOURCE = """extends Node
var seated := false
var wound := false
var printed := false
var readable := false
var shiny := false
func _physics_process(_delta):
    if Input.is_action_pressed("polish"):
        shiny = true
    if Input.is_action_pressed("stamp") and wound:
        printed = true
    if Input.is_action_pressed("wind") and seated:
        wound = true
    if Input.is_action_pressed("load"):
        seated = true
"""


def workshop(root):
    settings = ('config_version=5\n[application]\nrun/main_scene="res://press.tscn"\n'
                '[physics]\ncommon/physics_ticks_per_second=30\n[input]\n')
    for key in CONTROLS:
        settings += key + '={\n"deadzone": 0.5,\n"events": []\n}\n'
    (root / "project.godot").write_text(settings)
    (root / "press.tscn").write_text("""[gd_scene load_steps=2 format=3]
[ext_resource type="Script" path="res://press.gd" id="1"]
[node name="Press" type="Node"]
script = ExtResource("1")
""")
    script = root / "press.gd"
    script.write_text(SOURCE)
    return script


@unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "requires isolated Godot 4")
class NativeAutonomyTests(unittest.TestCase):
    def test_final_goal_only_without_source_stops_on_the_first_new_effect(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        workshop(root)
        workspace = Workspace(root)
        runner = godot.GodotReplay(binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
        adapter = replay_review.InteractionReplay(godot.planned_interaction, godot.interaction_samples)
        context = runner.input_context(workspace)
        contract = behavior.Contract.extract(PUBLIC)
        survey = dict(tool="play", args=runner.discover_scene(context, [context["main_scene"]]))
        row = replay_review.Readback.from_result(1, survey, runner.run(workspace, survey["args"], 40),
                                                 interaction=adapter, calibration=True)
        rows = {1: row}
        book = skills.godot_skills(contract, context, [row])
        actor = autonomy.AutonomousPlay(exploration.Features(), contract, None, book,
                                        [dict(line=3, observe="printed", expect=True)], lambda *a, **kw: None)

        def execute(spec, _):
            eid = len(rows)+1
            raw = runner.run(workspace, spec["args"], 40)
            rows[eid] = replay_review.Readback.from_result(eid, spec, raw, interaction=adapter)
            return {"replay_readback": {"observation_id": eid}}

        for _ in range(2):
            actor.run(adapter, context, rows, execute, lambda _: True, 3)
        self.assertTrue(actor.completed)
        self.assertTrue(actor.stats["probe_stops"])
        self.assertFalse(actor.search.failures)
        for plan in actor.plans:
            data = json.loads(rows[plan["observation_id"]].output)
            self.assertEqual(plan["executed"], [e["actions"][0] for e in data["input_events"]])
            if "probe_stop" in plan:
                self.assertTrue(data["skipped_steps"])

    def test_derive_three_skills_gate_the_prefix_and_bind_a_separate_effect(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        script = workshop(root)
        runner = godot.GodotReplay(binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
        adapter = replay_review.InteractionReplay(
            godot.planned_interaction, godot.interaction_samples, context=runner.input_context,
            discover_scene=runner.discover_scene, route_control=True, skill_book=skills.godot_skills)
        modules = Modules()
        modules.graph = EvidenceGraph({**EXTRACTORS, "play": EXTRACTORS["godot_replay"]})
        modules.replay_tools.add("play")
        modules.tools["play"] = Tool("Play", False, runner.run, native=True, interaction=adapter)
        task = SimpleNamespace(engine="synthetic", prompt=PUBLIC, writable=lambda _: True)

        def complete(messages, **kwargs):
            # Bind only sample IDs actually exposed in the measured handoff.
            packet, _ = json.JSONDecoder().raw_decode(messages[1]["content"])
            play = packet["autonomous_play"]
            self.assertEqual(play["mission"]["reached"], 3)
            measured = play["measured"]
            rows = {s["property"]: s for s in measured["samples"] if s.get("after_input")}
            self.assertIs(rows["printed"]["value"], True)
            self.assertIs(rows["readable"]["value"], False)
            basis = dict(line=4, action=play["last_decision"]["actions"][-1],
                         requires=[dict(sample=rows["printed"]["sample"], expect=True)])
            check = dict(observation_id=measured["observation_id"], sample=rows["readable"]["sample"],
                         purpose="target", expect=True, basis=basis)
            return Reply(json.dumps({"report": {"checks": [check]}}), "offline", {"completion_tokens": 40})

        h = Harness(task, Workspace(root), SimpleNamespace(complete=complete), modules,
                    Limits(calls=8, native_calls=7), root, guided_repair=True, reflection_policy="interaction-review")
        self.assertTrue(h.observe({"tool": "read", "args": {"path": script.name}})[0])
        context = runner.input_context(h.workspace)
        survey = h._discover_scene("play", adapter, context, [context["main_scene"]])
        self.assertIn("readable", survey["discovery"]["scene_properties"]["."])
        goals = [dict(line=n, observe=".:" + field, expect=True)
                 for n, field in enumerate(("seated", "wound", "printed"), 1)]
        report = h.stage("reproduce", dict(diagnosis={"play_goals": goals}, input_context={"play": context}),
                         2, reserve_replay={"play"})
        self.assertEqual((h.calls, h.native_calls), (1, 4))
        player = h.explorer.player
        self.assertTrue(player.completed)
        self.assertEqual([p["actions"] for p in player.plans],
                         [["load"], ["load", "wind"], ["load", "wind", "stamp"]])
        self.assertEqual([p["confirmed_prefix"] for p in player.plans], [0, 1, 2])
        self.assertEqual(player.stats["measured_edges"], 6)
        self.assertTrue(player.links.brief({".:printed": True})["links"])
        event, = report["replay_events"]
        trace = h.baseline_readbacks[event]
        receipt = json.loads(trace.output)
        self.assertEqual([e["actions"] for e in receipt["input_events"]], [["load"], ["wind"], ["stamp"]])
        gates = {s["observe"] for s in trace.spec["args"]["steps"] if "proceed_if" in s}
        self.assertTrue({"seated", "wound"} <= gates)

        # Reaching every search goal does not satisfy the independently cited requirement.
        checks = report["checks"]
        initial, = h.check(checks, baseline_readbacks={request_key(trace.spec): trace})
        self.assertEqual(initial["assessment"]["authority"], "behavior")
        self.assertIs(initial["matched"], False)
        h.explorer.seal_play(h.baseline_readbacks)
        h.frozen_checks, h.check_authority = tuple(checks), ("behavior",)
        script.write_text(SOURCE.replace("printed = true", "printed = true\n        readable = true"))
        h.graph.invalidate(script.name)
        repaired, = h.check(checks)
        self.assertIs(repaired["matched"], True)
        script.write_text(SOURCE.replace("seated = true", "seated = false"))
        h.graph.invalidate(script.name)
        blocked, = h.check(checks)
        self.assertIsNone(blocked["matched"])
        self.assertEqual((h.calls, h.native_calls), (1, 6))
        events = [json.loads(s) for s in (root / "events.jsonl").read_text().splitlines()]
        last = next(e for e in reversed(events) if e["kind"] == "tool_call" and e["tool"] == "play")
        cutoff = json.loads(last["output"])
        self.assertEqual([e["actions"] for e in cutoff["input_events"]], [["load"]])
        self.assertTrue(cutoff["skipped_steps"])
