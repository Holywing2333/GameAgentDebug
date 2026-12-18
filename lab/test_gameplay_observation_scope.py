"""Independent launch sites, typed signals and diagnostic recovery."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import behavior, exploration, replay, skills, strategy
from gameplay_agent.godot import GodotReplay
from gameplay_agent.harness import Harness, Limits, Modules
from gameplay_agent.providers import Reply
from gameplay_agent.workspace import Workspace


class ScopeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.ws = Workspace(self.root)
        self.rules = behavior.Contract.extract("Count must reach 4.\n# Controls\npull")

    def linked(self, paths, n=3):
        names = []
        resources = {"res://meter.tscn": ["meter.gd"]}
        for i in range(n):
            scene = f"res://shop{i}.tscn"
            names.append(scene)
            resources[scene] = ["common.gd", f"settings/{i}.cfg"]
            src = '[ext_resource type="PackedScene" path="res://meter.tscn" id="m"]\n[node name="Shop" type="Node"]\n'
            if i:
                src += '[node name="A" parent="." instance=ExtResource("m")]\n'
            (self.root/scene[6:]).write_text(src)
        ctx = {"scenes": names + ["res://meter.tscn"], "scene_resources": resources,
               "public_interface": {"levels": names + ["res://not_shipped.tscn"]}}
        return GodotReplay.linked_scenes(self.ws, ctx, paths)

    def test_common_resource_and_unused_import_cannot_pick_a_host(self):
        self.assertEqual(self.linked(["common.gd"]), [])
        self.assertEqual(self.linked(["meter.gd"]), ["res://shop1.tscn", "res://shop2.tscn"])
        self.assertEqual(self.linked(["settings/2.cfg", "meter.gd"]), ["res://shop2.tscn"])
        self.assertFalse(self.linked(["meter.gd"], 6))

    def test_tied_resources_are_comparison_sites_not_a_single_winner(self):
        self.assertEqual(self.linked(["common.gd", "settings/0.cfg", "settings/2.cfg"]),
                         ["res://shop0.tscn", "res://shop2.tscn"])
        self.assertFalse(self.linked(["other/meter.gd"]))

    def test_catalog_rejects_guesses_and_type_substitution(self):
        catalog = strategy.Observables(self.rules, ["Pump:count", "Pump:ready"],
                                       {"Pump:count": 0, "Pump:ready": True})
        goals = [dict(line=1, observe=key, expect=value) for key, value in [
            ("Pump.count", {"min": 4}), ("Pump:ready", 1), ("Pump:count", False),
            ("Pump speed on startup", True), ("Other:count", 4)]]
        selected, refused = catalog.bind(goals)
        self.assertEqual(selected, [{"line": 1, "observe": "Pump:count", "expect": {"min": 4}}])
        self.assertEqual([r["index"] for r in refused], [1, 2, 3, 4])
        self.assertFalse(catalog.bind([dict(goals[0], line=3)])[0])
        self.assertEqual(catalog.choices()[0], {"observe": "Pump:count", "type": "number", "reading": 0})
        self.assertTrue(all("expect" not in row for row in catalog.choices()))

    def test_ambiguous_dot_and_empty_signal_list_do_not_manufacture_goals(self):
        c = strategy.Observables(self.rules, [".:point.x", "point:x"], {})
        self.assertFalse(c.bind([dict(line=1, observe="point.x", expect=2)])[0])
        c = strategy.Observables(self.rules, [], {})
        self.assertFalse(c.bind([dict(line=1, observe="point:x", expect=2)])[0])

    def test_scoped_goal_does_not_cross_launch_or_bypass_ablation(self):
        def run(disabled, scene):
            def book(*a, **kw):
                return skills.SkillBook("io", dict(project=".", scene=scene), ["pull"], 60,
                                        ["Valve:height"], compound=False)
            actor = exploration.Exploration(exploration.Features.select(disabled), self.rules, lambda *a,**kw:None)
            adapter = SimpleNamespace(skill_book=book, route_control=True)
            plan = dict(progression_audit=dict(goal_scope=["io", ".", "a"],
                        play_goals=[dict(line=1, observe="Valve.height", expect=2)]))
            actor.play({"io": adapter}, dict(input_context={"io": {}}, diagnosis=plan), None, {}, None, lambda _:False)
            return actor.player.mission.target()
        self.assertEqual(run([], "a"), {"Valve:height": 2})
        self.assertFalse(run([], "b"))
        self.assertFalse(run(["goal_binding"], "a"))

    def test_metadata_and_qualified_fields_keep_indices(self):
        raw = {"observe": ["Lift:active", "@scene", ".:revision"]}
        step = replay.normalize_step(raw)
        self.assertEqual(replay.observation_members(step), [("Lift", "active"), (".", "@scene"), (".", "revision")])
        self.assertEqual(raw["observe"][1], "@scene")
        for group in (["height", "Lift:active"], ["@scene", ".:Lift:active"]):
            with self.assertRaises(ValueError):
                replay.normalize_step({"observe": group})

    def harness(self):
        task = SimpleNamespace(engine="custom", prompt="Pump pressure", writable=lambda p:True)
        return Harness(task, self.ws, None, Modules(), Limits(calls=16,native_calls=12), self.root,
                       guided_repair=True, reflection_policy="interaction-review")

    def test_dependency_index_outlives_short_excerpts_and_stays_run_local(self):
        h = self.harness()
        for i in range(12):
            h._remember_diagnostic_read({"tool":"read","args":{"path":f"machine/{i}"}}, "excerpt")
        self.assertEqual(len(h.diagnostic_observations), 8)
        self.assertIn("machine/0",h.diagnostic_paths)
        self.assertFalse(self.harness().diagnostic_paths)

    def test_survey_uses_authored_sites_and_keeps_explicit_requests_intact(self):
        h = self.harness()
        h.explorer = SimpleNamespace(features=exploration.Features())
        context = {"public_interface": {"levels": ["shop", "dock"]}}
        adapter = SimpleNamespace(linked_scenes=lambda ws,c,p: ["shop","dock"],
                                  discover_scene=lambda c,r: {"scene":r[0]})
        original = ["part"]
        self.assertEqual(h._survey_references("io", adapter, context, original), ["shop"])
        self.assertEqual(original, ["part"])
        self.assertEqual(h._survey_references("io", adapter, context, ["dock"]), ["dock"])
        self.assertEqual(h._survey_references("io", adapter, {}, original), original)
        adapter.linked_scenes = lambda ws,c,p: []
        adapter.contrast_scope = lambda ws,c,seen,refs: ["dock","shop"] if seen == {"part"} else []
        self.assertEqual(h._survey_references("io", adapter, context, original), ["shop"])
        self.assertEqual(h._survey_references("io", adapter, context, ["other"]), ["other"])
        h.explorer.features = exploration.Features.select(["scene_scope"])
        self.assertEqual(h._survey_references("io", adapter, context, original), original)

    def test_progression_choices_follow_the_next_launch_after_a_passive_survey(self):
        actor = exploration.Exploration(exploration.Features(), self.rules, lambda *a, **kw:None)
        def book(contract, ctx, rows, **kw):
            name = rows[-1].name if rows else "mill"
            return skills.SkillBook("io", dict(project=".", scene=name), ["pull"], 30,
                                    [name+":count"], compound=False)
        adapters = {"io": SimpleNamespace(route_control=True, skill_book=book)}
        context = {"io": {}}
        rows = {}
        actor.play(adapters, dict(input_context=context), None, rows, None, lambda _:False)
        rows[2] = SimpleNamespace(spec={"tool":"io"}, name="warehouse")
        menu = actor.goal_catalog(adapters,context,rows)
        self.assertEqual(menu["goal_scope"], ["io", ".", "warehouse"])
        self.assertIn("warehouse:count", [c["observe"] for c in menu["goal_choices"]])
        self.assertNotIn("mill:count", [c["observe"] for c in menu["goal_choices"]])
        self.assertEqual(actor.player.scope[2], "mill")

    def test_measured_anomaly_reserves_followup_capacity_only_in_scope(self):
        h = self.harness()
        h.explorer = SimpleNamespace(features=exploration.Features())
        h.baseline_readbacks[2] = SimpleNamespace(spec={"tool":"io","args":{"sample_bodies":True}},
                           input_samples=[], calibration=True,
                           output=json.dumps({"startup_comparisons":[{}, {}],"paired_readers":[{}]}))
        self.assertEqual(h._diagnostic_reserve("other"), 0)
        self.assertEqual(h._diagnostic_reserve("io"), 5)
        h.baseline_readbacks[3] = SimpleNamespace(spec={"tool":"io","args":{"sample_bodies":True}},
                            input_samples=[1], calibration=False, output=json.dumps({"spatial_readers":[{}]}))
        self.assertEqual(h._diagnostic_reserve("io"), 8)
        h.reserve_pair = True
        self.assertEqual(h._diagnostic_reserve("io"), 8)
        h.explorer.features = exploration.Features.select(["scene_scope"])
        self.assertEqual(h._diagnostic_reserve("io"), 0)

    def test_rejected_check_does_not_erase_hypotheses_or_become_a_fact(self):
        h = self.harness()
        report = dict(summary="Two causes", hypotheses=["overload","wiring"],probes=[],
                      checks=[dict(tool="read",args={"path":"pump"},purpose="regression",expect="provisional-value")])
        turns = iter([report,dict(report, checks=[])])
        inbox = []
        def complete(messages, **kw):
            inbox.append(messages[-1]["content"])
            return Reply(json.dumps({"report":next(turns)}),"local",{"completion_tokens":8})
        h.provider = SimpleNamespace(complete=complete)
        h._preflight_checks = lambda items, message: [{"reason":"not grounded"}] if items else []
        result = h.stage("diagnose", {}, 2)
        self.assertFalse(result["checks"])
        prompt = json.JSONDecoder().raw_decode(inbox[1])[0]
        self.assertEqual(prompt["unverified_draft"],dict(call=1,hypotheses=report["hypotheses"],summary="Two causes"))
        self.assertNotIn("provisional-value",inbox[1])
        self.assertEqual(h.calls, 2)
