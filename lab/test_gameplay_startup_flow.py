import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from gameplay_agent.evidence_graph import EvidenceGraph
from gameplay_agent.godot import GodotReplay, exploratory_read, startup_readback, survey_on_launch, survey_on_read
from gameplay_agent.graph_sources import EXTRACTORS
from gameplay_agent.role_handoff import collect
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.replay_review import InteractionReplay, Readback
from gameplay_agent.startup_flow import differences, godot_comparisons, startup_comparisons
from gameplay_agent import component_trials, transition_window
from gameplay_agent.workspace import Workspace, WriteJournal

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


class TransitionTests(unittest.TestCase):
    SOURCE = """extends Node
var on := false
var blend := 0.0
var age := 0.0
func brighten() -> void:
    on = true
    blend = 0.0
    age = 0.0
func _physics_process(dt: float) -> void:
    if not on:
        return
    if blend < 0.2:
        blend += dt
    age += dt
func intensity() -> int:
    if blend < 0.2:
        return 0
    return 1 if age < 1.0 else 2
"""
    OWNER = SENDER + "func flash() -> void:\n    season.brighten()\n"
    PAIR = {"script": "season.gd", "caller": "driver.gd", "node": "Season",
            "site": [6, "season.configure("], "differences": [{"field": "age"}]}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ws = Workspace(self.root)
        (self.root/"driver.gd").write_text(self.OWNER)
        (self.root/"season.gd").write_text(self.SOURCE)
        self.args = {"scene": "res://play.tscn", "sample_bodies": True}

    def test_exposed_clock_is_not_an_isolated_scheduling_candidate(self):
        _, info = transition_window.plan(self.ws, self.args, [self.PAIR])
        task = SimpleNamespace(engine="other", writable=lambda name: False)
        h = Harness(task, self.ws, None, Modules(), Limits(), self.root, guided_repair=True)
        (self.root/"menu.gd").write_text("# season.age\nvar v = season.age_multiplier\n")
        self.assertEqual(transition_window.external_uses(h, info)["status"], "none_found")
        (self.root/"menu.gd").write_text("var elapsed = world.season.age\n")
        evidence = transition_window.external_uses(h, info)
        self.assertEqual(evidence["status"], "observed")
        self.assertIn("menu.gd", evidence["lines"][0])
        h.modules.disabled.add("search")
        self.assertEqual(transition_window.external_uses(h, info)["status"], "unknown")

    def test_ignores_unbound_actions_and_distinct_phases(self):
        find = transition_window.coupled_timers
        self.assertIsNone(find(self.SOURCE, SENDER, "season"))
        self.assertIsNone(find(self.SOURCE, self.OWNER, "other"))
        self.assertIsNone(find(self.SOURCE.replace("age += dt", "else:\n        age += dt"),
                               self.OWNER, "season"))
        self.assertIsNone(find(self.SOURCE.replace("brighten()", "brighten(x)"), self.OWNER, "season"))
        self.assertIsNone(transition_window.plan(self.ws, self.args, [dict(self.PAIR, node="../unknown")]))

    def test_separate_measurement_charges_the_budget_and_does_not_replace_a_check(self):
        adapter = InteractionReplay(lambda x: False, lambda *a: (), transition_plan=transition_window.plan,
                                    transition_summary=transition_window.summarize)
        request, info = transition_window.plan(self.ws, self.args, [self.PAIR])
        self.assertEqual(request["steps"][0], {"node":"Season", "call":"brighten"})
        rows = []
        for j, tick in enumerate(transition_window._TICKS):
            for k, (name, value) in enumerate([("blend", min(tick, 5)), ("age", tick), ("intensity()", int(tick>5))]):
                rows.append(dict(node="Season", physics_tick=tick, step=3*j+1+int(k==2), property=name, value=value))
        out = json.dumps({"observations": rows})
        m = Modules()
        m.tools["watch"] = Tool("time", False, lambda *a: out, native=True, interaction=adapter)
        m.replay_tools.add("watch")
        h = Harness(SimpleNamespace(engine="other"), self.ws, None, m, Limits(native_calls=4),
                    self.root, guided_repair=True, reflection_policy="interaction-review")
        spec = {"tool": "watch", "args": self.args}
        h.frozen_checks = (spec,)
        h.discovery_only[4] = (spec, {"startup_comparisons":[self.PAIR]})
        packet = {}
        h._startup_evidence(packet)
        self.assertTrue(packet["transition_window"]["both_advanced_before_first_change"])
        self.assertIsNone(h._transition_sample("candidate"))
        self.assertEqual(h.native_calls, 1)
        self.assertEqual(h.frozen_checks, (spec,))
        self.assertFalse(h.baseline_readbacks)
        for r in rows:
            if r["property"] == "age" and r["physics_tick"] <= 5:
                r["value"] = 0
        corrected = transition_window.summarize(info, json.dumps({"observations": rows}))
        self.assertFalse(corrected["both_advanced_before_first_change"])
        rows[2]["node"] = "Another"
        self.assertIsNone(transition_window.summarize(info, json.dumps({"observations": rows})))

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "needs Linux Godot")
    def test_native_isolated_transition(self):
        (self.root/"project.godot").write_text('config_version=5\n[application]\nconfig/name="Day"\n')
        (self.root/"play.tscn").write_text('''[gd_scene load_steps=2 format=3]
[ext_resource type="Script" id="1" path="res://season.gd"]
[node name="Sky" type="Node"]
[node name="Season" type="Node" parent="."]
script = ExtResource("1")
''')
        request, info = transition_window.plan(self.ws, self.args, [self.PAIR])
        replay = GodotReplay(None, binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
        data = transition_window.summarize(info, replay.run(self.ws, request, 90))
        self.assertTrue(data["both_advanced_before_first_change"])
        self.assertEqual({r[-1] for r in data["samples"]}, {0, 1, 2})


class ComponentTrials(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        game = root/"game"
        game.mkdir()
        (game/"driver.gd").write_text(SENDER)
        self.receiver = game/"season.gd"
        self.receiver.write_text(RECEIVER)
        ws = Workspace(game)
        self.values = {"speed":"(11, 2)", "duration":7}
        self.seen = []

        def replay(branch, args, timeout):
            self.seen.append(branch.root)
            self.assertIn("speed = Vector2i(e, u)", (branch.root/"season.gd").read_text())
            self.assertIn("duration = seconds", (branch.root/"season.gd").read_text())
            return json.dumps({"observations": [dict(step=0, physics_tick=0, node="Season", property=k, value=v)
                                                for k, v in self.values.items()]})

        m = Modules()
        m.tools["simulate"] = Tool("sim", False, replay, native=True,
                                  interaction=InteractionReplay(lambda x:False, lambda *a:(), startup_readback=startup_readback))
        m.replay_tools.add("simulate")
        h = Harness(SimpleNamespace(engine="other", writable=lambda name: name == "season.gd"),
                    ws, None, m, Limits(native_calls=5), root, guided_repair=True, reflection_policy="interaction-review")
        comparison = godot_comparisons(ws, game, snapshot())
        h.discovery_only[12] = ({"tool":"simulate", "args":{"scene":"res://wind.tscn", "sample_bodies":True}},
                                {"startup_comparisons": comparison})
        self.plan = {}
        h._startup_evidence(self.plan)
        (root/"journal").mkdir()
        h.write_journal = WriteJournal(ws, root/"journal")
        h.stage = lambda *a, **kw: {"test": True, "reason":"Restore the wind input."}
        self.h = h

    def test_retain_only_matching_measurements_and_revert_all_writes(self):
        self.values["duration"] = -5
        trial, = component_trials.trial_components(self.h, self.plan, 1)
        self.assertEqual(trial["status"], "unconfirmed")
        self.assertEqual(self.receiver.read_text(), RECEIVER)
        self.assertFalse(self.h.write_journal.changed_paths)
        self.values["duration"] = 7
        trial, = component_trials.trial_components(self.h, self.plan, 1)
        self.assertEqual(trial["status"], "retained")
        self.assertTrue(all(path != self.h.workspace.root for path in self.seen))
        self.assertEqual(self.h.native_calls, 2)
        self.assertIn("speed = Vector2i(e, u)", self.receiver.read_text())
        self.assertEqual(self.h.write_journal.changed_paths, ["season.gd"])
        self.h.write_journal.restore()
        self.assertEqual(self.receiver.read_text(), RECEIVER)

    def test_approval_scope_and_reserve(self):
        self.h.stage = lambda *a, **kw: {"test": "true"}
        trial, = component_trials.trial_components(self.h, self.plan, 1)
        self.assertEqual(trial["status"], "declined")
        self.h.stage = lambda *a, **kw: {"test": True}
        self.h.limits.native_calls = 1
        self.assertEqual(component_trials.trial_components(self.h, self.plan, 1), [])
        self.h.limits.native_calls = 4
        self.h.startup_origin = 88
        self.assertEqual(component_trials.trial_components(self.h, self.plan, 1), [])
        self.h.startup_origin = 12
        self.h.modules.disabled.add("edit")
        self.assertEqual(component_trials.trial_components(self.h, self.plan, 1), [])
        self.assertFalse(self.seen)
        self.h.modules.disabled.clear()
        ok, _ = self.h.observe({"tool":"edit", "args":{"path":"season.gd", "old":"pass", "new":"pass # change"}},
                               writable=True, trial_workspace=self.h.workspace)
        self.assertFalse(ok)
        self.assertEqual(self.receiver.read_text(), RECEIVER)

    def test_use_last_unreserved_slot_without_spending_the_frozen_check(self):
        self.h.frozen_checks = (self.h.startup_request,)
        self.h.limits.native_calls = 2
        self.assertEqual(self.h.verification_reserve(), 1)
        trial, = component_trials.trial_components(self.h, self.plan, 1)
        self.assertEqual(trial["status"], "retained")
        self.assertEqual(self.h.native_calls, 1)
        self.assertEqual(component_trials.trial_components(self.h, self.plan, 1), [])
        self.assertTrue(self.h.observe(self.h.startup_request, verification=True)[0])
        self.assertEqual(self.h.native_calls, 2)

    def test_vector_component_order_is_independent_of_json_key_order(self):
        data = self.plan["startup_comparisons"][0]
        first = data["differences"][0]
        first["inputs"] = dict(reversed(first["inputs"].items()))
        op = component_trials._binding(data, RECEIVER.splitlines(), SENDER.splitlines()[5].strip())
        self.assertIn("speed = Vector2i(e, u)", op["new"])
        self.assertIsNone(component_trials._binding(data, RECEIVER.splitlines(), "season.configure(1,2,3)"))
        self.assertIsNone(component_trials._binding(data, RECEIVER.replace("pass","duration = 15").splitlines(),
                                                     SENDER.splitlines()[5].strip()))

    def test_callers_and_public_rules_are_grounded_separately(self):
        uses = component_trials._consumers(
            "func sample():\n    return season.duration - elapsed\n    # season.speed\n    other.duration",
            "season.configure(a, b)", ["duration", "speed"])
        self.assertEqual(uses, [[2, "return season.duration - elapsed"]])
        rules = [dict(line=7, excerpt="Wind lasts for a complete cycle after warming up.")]
        replies = iter([{"test":True, "line":7}, {"test":True, "rule_id":"R1", "cited_rule":{}}])
        self.h.stage = lambda *a, **kw: next(replies)
        decision, used = component_trials._review(self.h, {}, rules, True, 2)
        self.assertEqual((decision["cited_rule"], used), (rules[0], 2))
        self.h.stage = lambda *a, **kw: {"test":True, "rule_id":"R2", "line":7}
        decision, used = component_trials._review(self.h, {}, rules, True, 1)
        self.assertFalse(decision["test"])
        self.assertEqual(used, 1)
        self.assertEqual(component_trials._review(self.h, {}, rules, True, 0)[1], 0)

    def test_launch_survey_preserves_input_and_explicit_sampling_preferences(self):
        args = dict(scene="res://play.tscn", steps=[{"input":["go"], "frames":4}, {"observe":"speed"}])
        self.assertEqual(survey_on_launch(args), dict(args, sample_bodies=True))
        self.assertNotIn("sample_bodies", args)
        self.assertIsNone(survey_on_launch(dict(args, sample_bodies=False)))
        self.assertIsNone(survey_on_read(args))

    def test_exploration_retains_valid_siblings_without_overriding_strict_requests(self):
        args = dict(scene="res://play.tscn", steps=[{"input":["go"], "frames":4},
                                                 {"observe":["speed", "missing"]}])
        self.assertEqual(exploratory_read(args), dict(args, allow_partial=True))
        self.assertNotIn("allow_partial", args)
        self.assertIsNone(exploratory_read(dict(args, allow_partial=False)))
        self.assertIsNone(exploratory_read(dict(args, steps=[{"observe": "speed"}])))

    def test_interval_bounds_reject_constant_and_unrelated_changes(self):
        old = dict(both_advanced_before_first_change=True,
                   samples=[[x, None, None, v] for x, v in enumerate([0,0,1,2,2,2,2,2,1])])
        new = dict(both_advanced_before_first_change=False,
                   samples=[[x, None, None, v] for x, v in enumerate([0,0,1,1,1,2,2,2,1])])
        self.assertIsNotNone(component_trials._timing_effect(old, new))
        self.assertIsNone(component_trials._timing_effect(old, old))
        self.assertIsNone(component_trials._timing_effect(old, dict(new, samples=new["samples"][:3])))
        original = dict(old, action="brighten", read="intensity", counters=["blend", "age"])
        edit = component_trials._schedule(TransitionTests.PAIR, TransitionTests.SOURCE.splitlines(),
                                          TransitionTests.OWNER, "season.configure()", original)
        self.assertIn("else:\n        age += dt", edit["new"])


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
