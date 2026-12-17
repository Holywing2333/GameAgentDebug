"""A tiny independent state machine exercises the autonomous path from a passive survey."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import autonomy, behavior, exploration, godot, replay_review, skills, strategy
from gameplay_agent.evidence_graph import EvidenceGraph
from gameplay_agent.graph_sources import EXTRACTORS
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.providers import Reply
from gameplay_agent.replay import normalize_steps, observation_members
from gameplay_agent.workspace import Workspace
from exploration_ablation import metrics

SCENE = "res://stage.tscn"
KEYS = ["tap", "lift", "ink"]
CONTEXT = dict(main_scene=SCENE, scenes=[SCENE], project=".", project_ticks_per_second=30,
               declared_input_actions=KEYS)
ADAPTER = replay_review.InteractionReplay(
    godot.planned_interaction, godot.interaction_samples, context=lambda _: CONTEXT,
    discover_scene=godot.GodotReplay.discover_scene, route_control=True, skill_book=skills.godot_skills)
RULE = "Marked must be true.\n# Controls\ntap lift ink"
SOURCE = """var raised := false
var marked := false
func simulate():
    if Input.is_action_pressed("ink") and raised:
        marked = true
    if Input.is_action_pressed("lift"):
        raised = true
"""


def simulate(args, *, jammed=False):
    pressed, observations, skipped = [], [], []
    state = {"raised": False, "marked": False}
    tick, blocked = 0, False
    for i, step in enumerate(normalize_steps(args["steps"])):
        if blocked:
            skipped.append({"step": i})
        if "observe" in step:
            for node, key in observation_members(step):
                val = {"@scene": SCENE, "name": "Stage", **state}.get(key)
                item = dict(step=i, node=node, property=key, physics_tick=tick, scene=SCENE,
                            game_seconds=tick/30, scene_epoch=0)
                if blocked or val is None:
                    item["error"] = "missing"
                else:
                    item["value"] = val
                observations.append(item)
                if "proceed_if" in step and step["proceed_if"] != val:
                    blocked = True
        elif not blocked and "input" in step:
            actions = step["input"]
            pressed.append(dict(step=i, physics_tick=tick, actions=actions))
            if "ink" in actions and state["raised"]:
                state["marked"] = True
            if "lift" in actions and not jammed:
                state["raised"] = True
            tick += step["frames"]
        elif not blocked:
            tick += step["wait"]
    return json.dumps(dict(scene_properties={".": list(state)}, input_actions=KEYS,
                           skipped_steps=skipped, input_events=pressed, observations=observations,
                           replay_timing=dict(physics_ticks=tick, game_seconds=tick/30, ticks_per_second=30)))


class LoopTests(unittest.TestCase):
    def setup_harness(self, excluded=(), limit=8, jam_on=None):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "device.gd").write_text(SOURCE)
        mods = Modules()
        mods.graph = EvidenceGraph({**EXTRACTORS, "play": EXTRACTORS["godot_replay"]})
        mods.exploration = exploration.Features.select(excluded)
        mods.replay_tools.add("play")
        self.calls, self.inbox = [], []

        def engine(ws, args, timeout):
            self.calls.append(args)
            return simulate(args, jammed=len(self.calls) == jam_on)

        def report(messages, **options):
            self.inbox.append(json.JSONDecoder().raw_decode(messages[1]["content"])[0])
            return Reply('{"report":{"checks":[]}}', "script", {"completion_tokens": 5})

        mods.tools["play"] = Tool("play", False, engine, native=True, interaction=ADAPTER)
        return Harness(SimpleNamespace(engine="test", prompt=RULE), Workspace(root),
                       SimpleNamespace(complete=report), mods, Limits(calls=30, native_calls=limit),
                       root, reflection_policy="interaction-review", guided_repair=True)

    def exercise(self, h, source=True):
        if source:
            h.observe(dict(tool="read", args=dict(path="device.gd")))
        h._reproduce({"checks": [], "reproduction": {}}, [])
        return h.explorer.player if h.explorer else None

    def test_no_model_route_goal_or_steps(self):
        h = self.setup_harness()
        player = self.exercise(h)
        self.assertTrue(player.completed)
        self.assertEqual(player.mission.goals[0].origin, "public_text")
        self.assertEqual([p["actions"] for p in player.plans], [["lift"], ["lift", "ink"]])
        self.assertEqual(h.calls, 1)
        packet = self.inbox[0]["autonomous_play"]
        self.assertEqual(packet["mission"]["reached"], 1)
        self.assertIn("source_leads", packet)
        self.assertEqual(h.native_calls, 3)
        self.assertFalse(h.frozen_checks)
        h.explorer.seal_play(h.baseline_readbacks)
        h.graph.invalidate("device.gd")
        self.assertFalse(player.links.brief({".:marked": True}))
        export = h.explorer.export()
        self.assertTrue(export["autonomous"]["links"]["observations"])
        (h.run/"exploration.json").write_text(json.dumps(export))
        (h.run/"usage.json").write_text(json.dumps(h.usage()))
        result = metrics(h.run, {"exploration": {"enabled": h.explorer.features.enabled()}})
        self.assertEqual(result["autonomous_attempts"], 2)
        self.assertEqual(result["autonomous_steps"], 3)
        self.assertEqual(result["multi_step_plans"], 1)

    def test_cutoff_then_choose_an_alternative(self):
        player = self.exercise(self.setup_harness(jam_on=3))
        self.assertEqual(player.stats["cutoffs"], 1)
        self.assertEqual(len(player.plans[1]["measured"]), 1)
        self.assertNotEqual(player.plans[2]["actions"][0], "lift")
        self.assertEqual(len(player.plans), 3)
        self.assertEqual(player.plans[1]["drift"], 0)

    def test_unknown_controls_stop_at_a_change_and_are_retried_in_a_new_state(self):
        player = self.exercise(self.setup_harness(), source=False)
        self.assertTrue(player.completed)
        first, second, last = player.plans
        self.assertEqual(first["executed"], ["tap"])
        self.assertEqual(second["actions"], ["lift", "ink"])
        self.assertEqual(second["executed"], ["lift"])
        self.assertEqual(second["probe_stop"], 0)
        self.assertEqual(last["executed"], ["lift", "ink"])
        self.assertFalse(player.search.failures)
        self.assertEqual(player.stats["measured_edges"], 4)

    def test_no_attribution_to_a_tap_inside_a_held_key(self):
        h = self.setup_harness()
        player = self.exercise(h)
        steps = [dict(action="lift", pressed=True), dict(observe="marked"),
                 dict(input=["ink"], frames=5), dict(observe="marked"),
                 dict(action="lift", pressed=False)]
        spec = dict(tool="play", args=dict(project=".", scene=SCENE, steps=steps))
        samples = {i: dict(node=".", property="marked", step=step, value=bool(i), scene=SCENE)
                   for i, step in enumerate((1, 3))}
        output = json.dumps(dict(input_events=[dict(step=0), dict(step=2)]))
        player.ingest([replay_review.Readback(999, spec, output, samples, True, frozenset({1}))])
        self.assertIn(999, player.seen)
        self.assertEqual(player.stats["measured_edges"], 3)

    def test_failed_first_step_discards_two_step_milestone(self):
        contract = behavior.Contract.extract(RULE)
        goals = [dict(line=1, observe=k, expect=True) for k in ("raised", "marked")]
        mission = strategy.Mission(contract, goals, [])
        mission.update(["lift", "ink"], [{".:raised": True}, {".:marked": True}], 1)
        self.assertEqual(mission.depth, 2)
        mission.update(["lift"], [{".:raised": False}], 2, replaying=True)
        self.assertEqual((mission.prefix, mission.depth), ([], 0))

    def test_launch_scopes_have_separate_graphs_and_one_receipt(self):
        h = self.setup_harness()
        first = self.exercise(h)
        explorer = h.explorer
        def second_book(*args, **kwargs):
            return skills.SkillBook("play", dict(project=".", scene="res://other.tscn"),
                                    KEYS, 30, [".:marked"], compound=True)
        second = replace(ADAPTER, skill_book=second_book)
        explorer.play({"play": second}, {"input_context": {"play": CONTEXT}}, h.graph,
                      h.baseline_readbacks, None, lambda _: False)
        self.assertIsNot(explorer.player, first)
        self.assertFalse(explorer.player.search.edges)
        self.assertEqual(explorer.usage()["autonomous"]["attempts"], 2)
        explorer.seal_play(h.baseline_readbacks)
        report = explorer.export()
        self.assertEqual(report["other_launches"], [first.export()])
        self.assertIsNone(explorer.play(None, None, None, None, None, None))

    def test_each_exclusion_changes_only_eligible_computation(self):
        for flag in (*exploration.COMPONENTS, "all"):
            with self.subTest(flag=flag):
                h = self.setup_harness([flag])
                player = self.exercise(h)
                if flag in ("autonomy", "all"):
                    self.assertIsNone(player)
                    continue
                payload = player.export()
                if flag == "prediction":
                    self.assertFalse(any("forecast" in p for p in player.plans))
                if flag == "controller":
                    self.assertEqual(len(player.plans), 1)
                if flag == "planner":
                    self.assertTrue(all(p["reason"] == "single_step" for p in player.plans))
                if flag == "memory":
                    self.assertFalse(payload["graph"]["edges"])
                if flag == "search":
                    self.assertTrue(payload["graph"]["edges"])
                    self.assertFalse(any(p["provenance"] for p in player.plans))
                if flag == "effects":
                    self.assertNotIn("prerequisites", payload["dynamics"])
                if flag == "grounding":
                    self.assertFalse(payload["links"]["observations"])
                    self.assertEqual(player.plans[0]["actions"], ["tap"])
                if flag == "skills":
                    self.assertEqual(list(player.book.options), KEYS)
                if flag == "handoff":
                    self.assertFalse(h.explorer.handoff(h.baseline_readbacks))

    def test_automatic_play_reserves_readback_and_candidate(self):
        h = self.setup_harness(limit=4)
        player = self.exercise(h)
        self.assertEqual(len(player.plans), 1)
        self.assertEqual(h.native_calls, 2)
        self.assertFalse(player.completed)

    def test_temporal_skill_needs_real_stage_and_keeps_press_semantics(self):
        contract = behavior.Contract.extract("Hold for 3 seconds.\n# Controls\ntap")
        goals = [dict(line=1, observe="raised", expect=True)]
        mission = strategy.Mission(contract, goals, [])
        book = skills.SkillBook("play", {"scene": SCENE}, KEYS, 30, [".:raised"], compound=True)
        book.configure(contract, mission, [])
        self.assertNotIn("wait:interval", book.controls(mission))
        mission.update(["lift"], [{".:raised": True}], 2)
        self.assertIn("wait:interval", book.controls(mission))
        self.assertEqual(book.options["sustain:tap"], [{"input": ["tap"], "frames": 90}])
        self.assertIsNone(book.recognize([dict(action="lift", pressed=True, frames=3)]))
        self.assertIsNone(book.recognize([dict(call="force")]))
        grouped = [dict(action="lift", pressed=True, frames=3), dict(action="lift", pressed=False),
                   dict(input=["tap", "ink"], frames=10)]
        name = book.recognize(grouped)
        self.assertEqual(book.options[name], grouped)
        self.assertNotIn(name, KEYS)

    def test_long_plan_retains_gates_and_fits_engine_budget(self):
        fields = [f".:stage{i}" for i in range(7)]
        book = skills.SkillBook("play", dict(project=".", scene=SCENE), KEYS, 30, fields, compound=True)
        book.focus = [fields[-1]]
        initial = {**dict.fromkeys(fields, False), "@scene": SCENE}
        states = [{**initial, **dict.fromkeys(fields[:i+1], True)} for i in range(7)]
        trial = book.compile(["lift"]*7, states, feedback=True, initial=initial)
        args = trial.spec["args"]
        self.assertTrue(godot.planned_interaction(args))
        self.assertIn(fields[-1], args["steps"][-1]["observe"])
        self.assertEqual(sum("proceed_if" in step for step in args["steps"]), 12)

    def test_contrast_drives_forecast_then_one_continuous_execution(self):
        contract = behavior.Contract.extract(RULE)
        book = skills.SkillBook("play", dict(project=".", scene=SCENE), KEYS, 30,
                                [".:raised", ".:marked"], compound=True)
        actor = autonomy.AutonomousPlay(exploration.Features(), contract, None, book, [], lambda *a, **kw: None)
        cold = {"@scene": SCENE, ".:raised": False, ".:marked": False, ".:paint": "blue"}
        ready = {**cold, ".:raised": True}
        actor._learn(cold, "ink", cold, 1)
        actor._learn(ready, "ink", {**ready, ".:marked": True}, 2)
        actor._learn(cold, "lift", ready, 3)
        # The exact launch node is new. Merely joining existing edges cannot solve it.
        actor.initial = {**cold, ".:paint": "green"}
        plan, trial = actor.decide()
        self.assertEqual((plan["reason"], trial.actions), ("predicted_path", ["lift", "ink"]))
        self.assertEqual(plan["subgoals"][-1]["requires"], {".:raised": True})
        self.assertFalse(actor.completed)
        args = trial.spec["args"]
        row = replay_review.Readback.from_result(4, trial.spec, simulate(args), interaction=ADAPTER)
        actor.record(plan, trial, row)
        self.assertTrue(actor.completed)
        self.assertEqual(actor.mission.witness, 4)
        self.assertEqual(actor.stats["confirmed_steps"], 2)
