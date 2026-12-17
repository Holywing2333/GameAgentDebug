"""Independent fixtures for state learning, inverse search and single-session control."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import behavior, exploration, godot, replay_review, skills, stage_control, strategy
from gameplay_agent.dynamics import Dynamics
from gameplay_agent.evidence_graph import EvidenceGraph
from gameplay_agent.graph_sources import EXTRACTORS
from gameplay_agent.harness import Harness, Limits, Modules
from gameplay_agent.path_search import PathSearch
from gameplay_agent.replay_ledger import ReplayLedger
from gameplay_agent.workspace import Workspace

SCENE = "res://console.tscn"
MENU = ["shine", "dial", "plug"]
RULES = "Charge must reach 6.\n# Controls\n" + " ".join(MENU)
PANEL = """extends Node
var armed := false
var charge := 0
func _physics_process(_delta):
    if Input.is_action_just_pressed("dial") and armed:
        charge += 1
    if Input.is_action_just_pressed("plug"):
        armed = true
"""


def project(root, source=PANEL, actions=MENU):
    cfg = 'config_version=5\n[application]\nrun/main_scene="res://console.tscn"\n[input]\n'
    for key in actions:
        cfg += key + '={\n"deadzone": 0.5,\n"events": []\n}\n'
    (root/"project.godot").write_text(cfg)
    (root/"console.tscn").write_text("""[gd_scene load_steps=2 format=3]
[ext_resource type="Script" path="res://console.gd" id="1"]
[node name="Console" type="Node"]
script = ExtResource("1")
""")
    (root/"console.gd").write_text(source)


def milestone(key, value, via):
    return dict(line=1, observe=".:"+key, expect=value, via=via)


def boot(root, source=PANEL, goals=None, disabled=(), limit=8, *, actions=MENU, rules=RULES):
    project(root, source, actions)
    runner = godot.GodotReplay(binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
    workspace = Workspace(root)
    adapter = replay_review.InteractionReplay(godot.planned_interaction, godot.interaction_samples,
                                               route_control=True, skill_book=skills.godot_skills)
    context = runner.input_context(workspace)
    graph = EvidenceGraph({**EXTRACTORS, "play": EXTRACTORS["godot_replay"]})
    sources = sorted(root.glob("*.gd"))
    for event, script in enumerate(sources,1):
        request = dict(tool="read", args={"path": script.name})
        graph.capture(workspace, request, workspace.run("read", request["args"], writable=False), event)
    rows = {}
    def execute(spec, calibration):
        event = len(sources)+len(rows)+1
        output = runner.run(workspace, spec["args"], 110)
        rows[event] = replay_review.Readback.from_result(event, spec, output, interaction=adapter,
                                                         calibration=calibration)
        return {"replay_readback": {"observation_id": event}}
    execute(dict(tool="play", args=runner.discover_scene(context, [SCENE])), True)
    rules = behavior.Contract.extract(rules)
    exp = exploration.Exploration(exploration.Features.select(disabled), rules, lambda *a, **kw: None)
    exp.play({"play": adapter}, dict(input_context={"play":context}, diagnosis={"play_goals":goals}),
             graph, rows, execute, lambda _:len(rows)<limit)
    return exp.player, rows


class PlanTests(unittest.TestCase):
    def test_public_task_alone_supplies_a_destination_and_punctuated_action_ids(self):
        rules = behavior.Contract.extract(
            "The observatory should open.\n# Controls\nUse crane.lift. Move with slide_w/e.")
        self.assertEqual(rules.player_actions(["crane", "crane.lift", "slide_w", "slide_e"]),
                         ["crane.lift", "slide_w", "slide_e"])
        lead = strategy.scene_lead(rules, {"endings": {"observatory": "dome"}})
        self.assertEqual((lead["line"], lead["expect"], lead["origin"]), (1,"dome","public_probe_only"))

    def test_public_hint_needs_one_positive_named_destination(self):
        endings = dict(endings=dict(harbor="h",station="s"))
        lead = lambda text:strategy.scene_lead(behavior.Contract("p",(),(),(),(text,)),endings)
        self.assertEqual(lead("The harbor should open.")["expect"],"h")
        self.assertIsNone(lead("We should avoid the harbor."))
        self.assertIsNone(lead("Both harbor and station should respond."))
        self.assertIsNone(lead("A station was observed."))

    def test_body_motion_selects_a_new_sensor_without_teaching_an_effect(self):
        book = skills.SkillBook("io",dict(project=".",scene=SCENE),MENU,60,[".:power"],compound=True)
        book.expanded = True
        sample = lambda a,b,epoch:SimpleNamespace(event=7,output=json.dumps(dict(body_motion=dict(
            before_epoch=0,after_epoch=epoch,before={k:{"position":"start"} for k in a},
            after={k:{"position":"end"} for k in b}))))
        self.assertFalse(book.refocus(sample(["A"],["A"],1)))
        self.assertFalse(book.refocus(sample(["A","B"],["A","B"],0)))
        self.assertEqual(book.refocus(sample(["A"],["A"],0)), ["A:global_position.x","A:global_position.y"])
        self.assertNotIn("A:global_position.x",book.observed)
        self.assertFalse(book.refocus(sample(["B"],["B"],0)))

    def test_repeated_measurement_cannot_unlock_an_unwitnessed_suffix(self):
        rules = behavior.Contract.extract(RULES)
        goals = [milestone(name, True, "dial") for name in ("a","b","a","c")]
        mission = strategy.Mission(rules,goals,[])
        path = dict(actions=["dial"],states=[None],reason="probe")
        gates = stage_control.extend(path,mission,dict.fromkeys(range(4),"dial"),0)
        self.assertEqual(len(gates),3)
        self.assertEqual(len(path["actions"]),3)

    def test_new_symptom_ids_never_authorize_a_check(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path/"GAMEPLAY_REQUIREMENTS.md").write_text("# Heading\nPower must reach 6.\n# Controls\ndial")
            (path/"BUG_REPORT.md").write_text("# Trouble\nAfter a delay the output should change.")
            rules = behavior.Contract.for_task(SimpleNamespace(benchmark="swe-game", workspace=path))
            line = rules.planning_rules()[0]["line"]
            self.assertFalse(rules.line(line))
            menu = strategy.Observables(rules, [".:x"], {".:x":1}, ["dial"])
            entry = dict(line=line, observe="x", expect=2, via="dial")
            self.assertEqual(len(menu.bind([entry])[0]), 1)
            for bad in [dict(line=1), dict(line=4), dict(expect={"min":0,"max":6}),
                        dict(via="other"), dict(via=[{"call":"method"}]), dict(via=[{"wait":4}])]:
                self.assertFalse(menu.bind([{**entry, **bad}, entry])[0])

    def test_public_shorthand_needs_a_unique_live_match(self):
        rules = behavior.Contract.extract("# Controls\nmove_n/s/e/w, knob\n# Other\nMap `spin` to a key.")
        keys = ["move_n","move_s","move_e","s","knob","spin","hidden"]
        self.assertEqual(rules.player_actions(keys), ["move_n","knob","move_e","spin"])

    def test_observed_repetition_requires_an_intervening_departure(self):
        goals = [milestone(key, True, "dial") for key in ("a","b","a")]
        mission = strategy.Mission(behavior.Contract.extract(RULES), goals, [])
        mid = {".:b":True, ".:a":True}
        for observed, expected in [(True,2),(None,2),(False,3)]:
            states = [{".:a":True},{**mid, ".:a":observed},mid]
            mission.update(MENU, states, 4, replaying=True)
            self.assertEqual(mission.depth, expected)

    def test_review_ledger_separates_script_calls_wrong_revisions_and_changed_inputs(self):
        from test_gameplay_autonomy import simulate, ADAPTER, SCENE as initial
        ledger = ReplayLedger()
        steps = [dict(input=["lift"], frames=5), dict(observe="raised")]
        spec = dict(tool="play",args=dict(scene=initial,steps=steps))
        output = json.loads(simulate(spec["args"]))
        output["action_stream"] = [dict(actions=["lift"],physics_tick=0,pressed=True)]
        record = lambda n,v:ledger.record(n,v,spec,json.dumps(output),ADAPTER)
        self.assertEqual(record(1,0)["phase"],"baseline")
        self.assertEqual(record(2,1)["matching_baseline_input"],1)
        output["action_stream"][0]["physics_tick"] = 1
        self.assertNotIn("matching_baseline_input", record(3,2))
        steps.append({"call":"test"})
        result = record(4,2)
        self.assertEqual((result["mode"], result["phase"]), ("method_diagnostic","edited"))
        self.assertNotIn(1, [x["revision"] for x in ledger.brief(2)])
        self.assertEqual(ledger.brief(2)[0]["observation_id"],4)

    def test_dynamic_reserve_releases_visited_surveys(self):
        with TemporaryDirectory() as tmp:
            h = Harness(SimpleNamespace(engine="test", prompt=RULES, progression=["note"]),
                        Workspace(Path(tmp)), None, Modules(), Limits(native_calls=12), Path(tmp),
                        guided_repair=True, reflection_policy="interaction-review")
            h.explorer = SimpleNamespace(features=exploration.Features())
            h.interactions = {"play":SimpleNamespace(contrast_scenes=True, trial_contrasts=True,
                context=lambda _: {}, related_scenes=lambda *_:["b","c"])}
            spec = dict(tool="play", args={"scene":"a"})
            h.native_calls = 6
            self.assertTrue(h._reserve_scene_probe("reproduce", spec, extra=1))
            for i, scene in enumerate(["b","c"]):
                h.baseline_readbacks[i] = SimpleNamespace(spec=dict(tool="play",args=dict(scene=scene)),input_samples=())
            self.assertFalse(h._reserve_scene_probe("reproduce", spec, extra=1))
            h.native_calls = 8
            self.assertTrue(h._reserve_scene_probe("reproduce", spec, extra=1))
            h.native_calls = 6
            h.explorer.features = exploration.Features.select(["adaptive_budget"])
            h.scene_reservations.clear()  # configuration is fixed for the lifetime of a run
            self.assertTrue(h._reserve_scene_probe("reproduce", spec, extra=1))

    def test_contrast_cost_is_repriced_after_each_passive_survey(self):
        from gameplay_agent.scene_contrast import contrast_demand
        root = Path(self.enterContext(TemporaryDirectory()))
        h = Harness(SimpleNamespace(engine="test", prompt=RULES, progression=["note"]),
                    Workspace(root), None, Modules(), Limits(native_calls=12), root,
                    guided_repair=True, reflection_policy="interaction-review")
        h.explorer = SimpleNamespace(features=exploration.Features())
        h.interactions = {"play":SimpleNamespace(contrast_scenes=True, trial_contrasts=True,
            context=lambda _: {}, related_scenes=lambda *_:["b","c"], contrast_demand=contrast_demand)}
        def discovery(scene, visible):
            spec = dict(tool="play", args=dict(scene=scene, sample_bodies=True))
            return SimpleNamespace(spec=spec, input_samples=(), calibration=True,
                output=json.dumps(dict(survey_targets=dict(movers=[{}] if visible else [], sensors=[]))))
        a = discovery("a", True)
        h.baseline_readbacks[1] = a
        h.native_calls = 2
        self.assertFalse(h._reserve_scene_probe("reproduce", a.spec))
        self.assertTrue(h._reserve_scene_probe("reproduce", a.spec, extra=1))
        self.assertEqual(h.scene_reservations["play"], 9)
        h.native_calls += 1
        h.baseline_readbacks[2] = discovery("b", False)
        self.assertFalse(h._reserve_scene_probe("reproduce", a.spec, extra=1))
        self.assertEqual(h.scene_reservations["play"], 6)
        h.explorer.features = exploration.Features.select(["contrast_budget"])
        h._reserve_scene_probe("reproduce", a.spec)
        self.assertEqual(h.scene_reservations["play"], 4)
        self.assertIsNone(contrast_demand([discovery("a",False)],2))

    def test_launch_anchor_survives_an_unrelated_survey(self):
        def book(c, context, rows, **kw):
            return skills.SkillBook("io",dict(project=".",scene=rows[-1].name),["dial"],60,[],compound=True)
        adapter = SimpleNamespace(skill_book=book,route_control=True)
        def row(scene):
            return SimpleNamespace(spec={"tool":"io"}, name=scene, calibration=True)
        for disabled, expected in [([], "a"),(["continuity"], "b")]:
            x = exploration.Exploration(exploration.Features.select(disabled), behavior.Contract.extract(RULES), None)
            menu = lambda rows:x.goal_catalog({"io":adapter},{"io":{}},rows)["goal_scope"][-1]
            a, b = row("a"), row("b")
            self.assertEqual(menu({1:a}), "a")
            self.assertEqual(menu({1:a,2:b}), expected)
            b.calibration = False
            self.assertEqual(menu({1:a,2:b}), "b")

    def test_observed_delta_can_suggest_a_predecessor_but_never_a_cross_scene_shortcut(self):
        model = Dynamics()
        for i in [0,1]:
            model.observe({"@scene":"x","p":i},"dial",{"@scene":"x","p":i+1},i)
        x = {"@scene":"x","p":2}
        self.assertEqual(list(model.predecessors(x,"p",4)), [("dial",3,[0,1])])
        self.assertFalse(list(model.predecessors(x,"p",False)))
        self.assertFalse(model.producers({"p":1},scope={"@scene":"y"}))
        self.assertFalse(list(model.predecessors({"@scene":"y","p":2},"p",4)))
        model.observe(x,"dial",{"@scene":"x","p":2},3)
        self.assertFalse(list(model.predecessors(x,"p",4)))

    def test_measured_guard_changes_an_unseen_action_under_ablation(self):
        model = Dynamics(prediction=False)
        a = {"power":False,"record":False}
        b = {**a,"power":True}
        model.observe(a,"write",a,1)
        model.observe(b,"write",{**b,"record":True},2)
        model.observe(a,"connect",b,3)
        pick = lambda inverse:PathSearch().choose(a,{"record":True},["idle","write","connect"],model,{},inverse=inverse)
        self.assertEqual(pick(True)["actions"],["connect"])
        self.assertEqual(pick(False)["actions"],["idle"])

    def test_segmented_limits_do_not_grant_an_unguarded_long_run(self):
        leg = [dict(input=["roll"],frames=7200),dict(wait=7200)]
        gate = dict(observe="port",proceed_if=True)
        plan = lambda steps:godot.replay_plan(dict(scene=SCENE, steps=steps))
        self.assertEqual(plan((leg+[gate])*4)["planned"]["total_frames"],57600)
        for steps in [leg*2+[gate], (leg+[gate])*5, (leg+[gate])*2+[{"call":"start"}]]:
            with self.assertRaises(ValueError):
                plan(steps)


@unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "requires isolated Godot 4")
class EngineTests(unittest.TestCase):
    def test_repeated_room_is_reached_via_two_real_departures(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        project(root, "extends Node\n")
        for label in ("bridge", "outlet"):
            (root/(label+".tscn")).write_text('[gd_scene format=3]\n[node name="Port" type="Node"]\n')
        with (root/"project.godot").open("a") as f:
            f.write('[autoload]\nRelay="*res://relay.gd"\n')
        (root/"relay.gd").write_text("""extends Node
var visits := 0
func _input(event):
    if event.is_action_pressed("dial"):
        visits += 1
        get_tree().change_scene_to_file("res://bridge.tscn")
    if event.is_action_pressed("plug"):
        get_tree().change_scene_to_file("res://outlet.tscn" if visits == 2 else "res://console.tscn")
""")
        runner = godot.GodotReplay(binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
        workspace = Workspace(root)
        context = runner.input_context(workspace)
        ad = replay_review.InteractionReplay(godot.planned_interaction, godot.interaction_samples,
                                             route_control=True, skill_book=skills.godot_skills)
        rows = {}
        def execute(spec, calibration):
            eid = len(rows)+1
            raw = runner.run(workspace, spec["args"], 60)
            rows[eid] = replay_review.Readback.from_result(eid,spec,raw,interaction=ad,calibration=calibration)
            return {"replay_readback":{"observation_id":eid}}
        execute(dict(tool="play",args=runner.discover_scene(context,[SCENE])),True)
        goals = [dict(line=1,observe="@scene",expect="res://"+name+".tscn",via=action)
                 for name, action in zip(["bridge","console","bridge","outlet"],["dial","plug"]*2)]
        rules = behavior.Contract.extract("Return to the bridge before reaching the outlet.\n# Controls\ndial plug")
        exp = exploration.Exploration(exploration.Features(),rules,lambda *a,**kw:None)
        exp.play({"play":ad},dict(input_context={"play":context},diagnosis={"play_goals":goals}),
                 None,rows,execute,lambda _:len(rows)<2)
        self.assertEqual(exp.player.mission.hits, [0,1,2,3])
        self.assertEqual(exp.player.mission.witness, 2)
        self.assertEqual(exp.player.stats["stage_witnesses"],4)

    def test_learn_then_predict_without_an_authored_route(self):
        player, rows = boot(Path(self.enterContext(TemporaryDirectory())))
        self.assertTrue(player.completed, [(p["actions"],p["measured"]) for p in player.plans])
        final = player.plans[-1]
        self.assertEqual(final["reason"], "predicted_path")
        self.assertTrue(final["provenance"])
        self.assertTrue(any(g["basis"]=="delta_hypothesis" for g in final["subgoals"]))
        self.assertGreater(player.stats["inverse_matches"],0)
        self.assertEqual(final["measured"][-1][".:charge"],6)
        self.assertTrue(all(not any("call" in s for s in r.spec["args"]["steps"]) for r in rows.values()))

    def test_long_sequence_and_failed_gate_are_both_real_player_sessions(self):
        code = """extends Node
var charge := 0
var armed := false
var sealed := false
func _physics_process(_delta):
    if Input.is_action_pressed("dial"):
        charge += 1
    if charge >= 15300 and Input.is_action_pressed("plug"):
        sealed = true
"""
        goals = [milestone("charge",{"min":n},[dict(input=["dial"],frames=5200)]) for n in (5000,10000,15300)]
        goals.append(milestone("sealed",True,"plug"))
        player, rows = boot(Path(self.enterContext(TemporaryDirectory())), code, goals, limit=2)
        self.assertTrue(player.completed)
        self.assertEqual(len(player.plans),1)
        self.assertGreater(json.loads(rows[3].output)["replay_timing"]["physics_ticks"],14400)
        blocked = [milestone("armed",True,"shine"),goals[-1]]
        player, rows = boot(Path(self.enterContext(TemporaryDirectory())), code, blocked, limit=2)
        self.assertFalse(player.completed)
        self.assertEqual(player.plans[0]["executed"], ["shine"])
        self.assertEqual(len(json.loads(rows[3].output)["input_events"]),1)
        self.assertEqual(player.stats["measured_edges"],1)
