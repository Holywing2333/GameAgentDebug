"""Offline tests for proposal recovery, ordered history and autonomous inverse control."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import behavior, exploration, godot, milestones, replay_review, skills, strategy
from gameplay_agent.dynamics import Dynamics
from gameplay_agent.evidence_graph import EvidenceGraph
from gameplay_agent.graph_sources import EXTRACTORS
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.providers import Reply
from gameplay_agent.workspace import Workspace
from test_gameplay_autonomy import ADAPTER, CONTEXT, RULE, SCENE, simulate
from test_gameplay_continuity import boot


class ProposalTests(unittest.TestCase):
    def setUp(self):
        self.contract = behavior.Contract.extract(RULE)
        self.catalog = strategy.Observables(self.contract, [".:raised", ".:marked"],
                                            {".:marked": False, "@scene": SCENE}, ["lift", "ink"])
        self.first = dict(line=1, observe=".:raised", expect=True, via="lift")
        self.last = dict(line=1, observe=".:marked", expect=True, via="ink")

    def test_independent_goal_survives_invalid_parent_and_every_error_is_visible(self):
        invalid = dict(line=2, observe=".:@scene", expect=7, via="guess")
        goals, issues = self.catalog.bind([invalid, self.last, dict(self.first, independent=True)])
        self.assertEqual(goals, [self.first])
        self.assertEqual(issues[0]["errors"], ["invalid_reference","incompatible_type","unsupported_player_sequence"])
        self.assertEqual(issues[1]["errors"], ["missing_prerequisite"])
        self.assertEqual(self.catalog.bind([dict(invalid, line=1, via="ink", expect="dock")])[0][0]["observe"],
                         "@scene")

    def test_unexplained_settings_do_not_block_independent_player_outcomes(self):
        catalog = strategy.Observables(self.contract, [".:raised",".:marked"], {}, ["lift","ink"],
                                       parameters={".:raised":False})
        draft = [{k:v for k,v in g.items() if k!="via"} for g in (self.first,self.last)]
        accepted, refused = catalog.bind(draft)
        self.assertEqual(accepted, draft[1:])
        self.assertEqual(refused[0]["errors"], ["setup_without_input"])
        self.assertEqual(catalog.bind([self.first])[0], [self.first])
        self.assertEqual(self.catalog.bind(draft)[0], draft)

    def test_keep_valid_prefix_rebind_suffix_and_explicit_clear(self):
        draft = strategy.GoalDraft(("play", ".", SCENE), self.catalog)
        draft.review(dict(play_goals=[self.first, dict(self.last, via="missing")]))
        self.assertEqual(draft.review({"play_goals":[]})["retained"], [self.first])
        self.assertEqual(draft.review({"play_goals":[self.first,self.last]})["retained"], [self.first,self.last])
        self.assertFalse(draft.review({"clear_play_goals":True})["retained"])
        self.assertFalse(draft.review({"play_goals":[dict(self.first, line=2),self.last]})["retained"])

    def test_relative_goal_uses_a_measured_counter_not_a_preset_threshold(self):
        def candidate(text, fields=("Bay:pending_jobs",)):
            return milestones.counter_goal(behavior.Contract.extract(text), fields)
        for verb, expected in [("Increase", {"min":8}), ("Decrement", {"max":6})]:
            rule = verb+" the pending jobs count."
            c = candidate(rule)
            self.assertFalse(c.bind({}))
            self.assertFalse(c.bind({"Bay:pending_jobs":False}))
            self.assertEqual(c.bind({"Bay:pending_jobs":7}).expect, expected)
            self.assertIsNone(candidate(rule, ["a:pending_jobs", "b:pending_jobs"]))
            self.assertIsNone(candidate("Do not "+rule))
        self.assertIsNone(candidate("Raise pending jobs count. Lower pending jobs count."))

    def harness(self, disabled=()):
        folder = Path(self.enterContext(TemporaryDirectory()))
        mods = Modules()
        mods.graph = EvidenceGraph({**EXTRACTORS, "play": EXTRACTORS["godot_replay"]})
        mods.tools["play"] = Tool("play", False, lambda ws,args,timeout: simulate(args), native=True,
                                  interaction=ADAPTER)
        mods.replay_tools.add("play")
        mods.exploration = exploration.Features.select(disabled)
        return Harness(SimpleNamespace(engine="test", prompt=RULE, writable=lambda _:True), Workspace(folder),
                       None, mods, Limits(calls=24,native_calls=8,revisions=0), folder,
                       reflection_policy="interaction-review", guided_repair=True)

    def test_check_retry_does_not_lose_target_or_grant_check_authority(self):
        h = self.harness()
        menu = h._initial_catalog()
        self.assertEqual(menu["catalog_observations"], [1])
        self.assertIn({"observe": ".:raised"}, menu["goal_choices"])
        self.assertEqual(h.native_calls, 1)
        self.assertFalse(self.harness(["goal_recovery"])._initial_catalog())
        checks = [dict(tool="read",args={"path":"file"},purpose="regression",expect="bad-check")]
        common = dict(summary="Two leads", hypotheses=["A","B"], probes=[])
        turns = iter([dict(common, checks=checks, play_goals=[self.first, dict(self.last,via="absent")]),
                      dict(common, checks=[], play_goals=[])])
        prompts = []
        def report(messages, **kw):
            prompts.append(messages[-1]["content"])
            return Reply(json.dumps({"report": next(turns)}), "local", {"completion_tokens": 8})
        h.provider = SimpleNamespace(complete=report)
        h._preflight_checks = lambda items, message:[{"reason":"not grounded"}] if items else []
        diagnosis = h.stage("diagnose", menu, 2)
        retry = json.JSONDecoder().raw_decode(prompts[1])[0]
        self.assertEqual(retry["goal_review"]["retained"], [self.first])
        self.assertNotIn("bad-check",prompts[1])
        self.assertEqual(diagnosis["play_goals"],[self.first])
        self.assertFalse(diagnosis["checks"])
        self.assertEqual(h.native_calls, 1)
        h._discover_scene("play", ADAPTER, CONTEXT, [SCENE])
        self.assertEqual(h.native_calls, 1)

    def test_initial_truth_requires_a_new_event_in_the_same_attempt(self):
        mission = strategy.Mission(self.contract,[self.first],[])
        on, off = {".:raised":True}, {".:raised":False}
        for readings, depth in [([on],0), ([{}, on],0), ([off,on],1), ([on],0)]:
            mission.update(["lift"]*len(readings), readings, 8, replaying=True, initial=on)
            self.assertEqual(mission.depth,depth)
        self.assertIsNone(mission.witness)

    def test_only_an_unconfirmed_autonomous_pair_yields_to_competing_trials(self):
        for measured,disabled,expected in [(False,[],False), (True,[],True), (False,["adaptive_budget"],True),
                                           (None,[],False)]:
            h = self.harness(disabled)
            hit = [self.first] if measured else []
            h.explorer.players["tool"] = SimpleNamespace(plans=[
                dict(observation_id=7, target={".:raised":True} if measured is not None else {},
                     depth=0, milestone_hits=hit)])
            h.reserve_pair = True
            h.native_calls = h.limits.native_calls - 4
            h.frozen_checks = [dict(tool="play", args=dict(scene=SCENE,steps=[dict(input=["ink"],frames=5)]))]
            state = dict(reproduction=dict(observed_interaction=dict(readback=dict(observation_id=7))))
            self.assertEqual(h._trial_reserve(state, 2), 4)
            self.assertTrue(h.reserve_pair)
            self.assertEqual(h._trial_reserve(state, 3), 4 + int(expected))
            self.assertEqual(h.reserve_pair, expected)
            self.assertEqual(h.verification_reserve(), 1 + int(expected))
            self.assertFalse(h.explorer.unconfirmed_probe(8))

    def test_revised_control_does_not_repeat_an_already_witnessed_goal(self):
        h = self.harness()
        h._initial_catalog()
        h.explorer.play(h.interactions, dict(diagnosis=dict(play_goals=[self.first]),input_context={"play":CONTEXT}),
                        h.graph,h.baseline_readbacks,None,lambda _:False)
        player = h.explorer.player
        player.mission.update(["lift"], [{".:raised":True}], 9, initial={".:raised":False})
        player.retarget([dict(self.first, via="ink"), self.last])
        self.assertEqual(player.mission.prefix, ["lift"])
        self.assertEqual(player.mission.target(), {".:marked": True})
        self.assertEqual(player.mission.witness, 9)

    def test_identical_scenes_do_not_share_a_transition_after_different_paths(self):
        a,b,c,d = ({"@scene":x} for x in "abcd")
        edges = list(strategy.with_history([(a,"enter",b),(b,"exit",c),(c,"enter",b),(b,"exit",d)]))
        self.assertNotEqual(edges[0][2],edges[2][2])
        model = Dynamics()
        for before,action,after in edges:
            model.observe(before,action,after,5)
        self.assertEqual(model.predict(edges[0][2],"exit")["state"]["@scene"],"c")
        self.assertEqual(model.predict(edges[2][2],"exit")["state"]["@scene"],"d")
        self.assertFalse(model.predict(b,"exit")["support"])

    def test_independent_replay_does_not_replace_an_unfinished_launch(self):
        h = self.harness()
        h._initial_catalog()
        x = h.explorer
        x.play(h.interactions,dict(diagnosis=dict(play_goals=[self.first]),input_context={"play":CONTEXT}),
               h.graph,h.baseline_readbacks,None,lambda _:False)
        x.player.plans.append(dict(actions=["ink"]))
        spec = dict(tool="play",args=dict(scene="res://other.tscn",steps=[dict(input=["ink"],frames=4),
                                                                           dict(observe="marked")]))
        h.baseline_readbacks[2] = replay_review.Readback.from_result(2,spec,simulate(spec["args"]),interaction=ADAPTER)
        menu = lambda:x.goal_catalog(h.interactions,{"play":CONTEXT},h.baseline_readbacks)["goal_scope"][-1]
        self.assertEqual(menu(),SCENE)
        x.features = exploration.Features.select(["history"])
        self.assertEqual(menu(),"res://other.tscn")

    def test_only_the_provisional_launch_can_follow_a_measured_discrepancy(self):
        h = self.harness()
        h.task.progression = ["a", "b", "c"]
        ctx = {"public_interface":{"levels":h.task.progression}}
        def sample(event, scene, differences):
            return SimpleNamespace(spec=dict(tool="play",args=dict(scene=scene,sample_bodies=True)),
                event=event, calibration=True, input_samples=[],
                output=json.dumps(dict(startup_comparisons=[{}]*differences,spatial_readers=[{}])))
        first, peer = sample(1,"a",0), sample(2,"b",2)
        h.baseline_readbacks.update({1:first, 2:peer})
        h.explorer.anchors["play"] = first
        probes = []
        def discover(tool, adapter, inputs, scenes):
            probes.extend(scenes)
            h.baseline_readbacks[3] = sample(3,scenes[0],1)
            return {"discovery":{"observation_id":3}}
        h._discover_scene = discover
        scan = lambda d:h._startup_portfolio("play",SimpleNamespace(trial_components=True),ctx,d)
        scan({"play_goals":[self.first]})
        self.assertIs(h.explorer.anchors["play"],first)
        scan({})
        self.assertIs(h.explorer.anchors["play"],peer)
        self.assertEqual(probes,["c"])
        h.explorer.player = object()
        h.explorer.anchors["play"] = first
        scan({})
        self.assertIs(h.explorer.anchors["play"],first)

    def test_visible_interface_and_explicit_progression_create_an_ordered_mission(self):
        c = behavior.Contract.extract("Each transfer should advance the journey.")
        lead = strategy.scene_lead(c,dict(endings={"transfer":"hub"}))
        path = milestones.destinations(lead, "alpha", ["alpha","beta","gamma"], c)
        self.assertEqual([g.expect for g in path], ["hub","beta","hub","gamma","hub"])
        self.assertEqual(len(milestones.destinations(lead, "hub", ["alpha","beta"], c)),1)

    def test_only_documented_unambiguous_sequences_are_proposed(self):
        rules = behavior.Contract.extract("The valve should open.\n# Controls\n"
                                          "Use `V`, then `1`–`2` with `submit`.")
        keys = ["valve_panel","select_a","select_b","submit"]
        fields = ["Box:valve_panel_open"]
        self.assertEqual(milestones.affordances(rules,keys,fields)[0]["action"],"valve_panel")
        self.assertFalse(milestones.affordances(rules,keys,fields+["Other:valve_panel_open"]))
        self.assertFalse(list(milestones.sequences(rules, keys, {})))
        candidates = list(milestones.sequences(rules,keys,{"V":"valve_panel","1":"select_a","2":"select_b"}))
        self.assertEqual([x["actions"] for x in candidates], [[keys[0],k,"submit"] for k in keys[1:3]])
        self.assertFalse(milestones.probe_links({"@scene":"other"}, [], {}, set()))
        self.assertFalse(milestones.chain({"a":True},[dict(action="x",signal="a",requires={"a":True},source_events=[1])]))

    def test_ambiguous_physical_keys_and_modified_shortcuts_are_not_public_aliases(self):
        file = Path(self.enterContext(TemporaryDirectory()))/"project.godot"
        file.write_text('[input]\na={\nObject(InputEventKey,"keycode":65)\n}\n'
                        'b={\nObject(InputEventKey,"physical_keycode":65)\n}\n'
                        'c={\nObject(InputEventKey,"alt_pressed":true,"keycode":67)\n}\n'
                        'd={\nObject(InputEventKey,"keycode":68)\n}\n')
        self.assertEqual(godot.GodotReplay._settings(file)["key_bindings"], {"D":"d"})

    def test_contradictory_rates_never_authorize_a_long_press(self):
        legs = [dict(action="pour",goal={"load":{"min":300}}),dict(action="serve",goal={"done":True})]
        controls = {"pour":[{"frames":10}],"hold:pour":[{"frames":60}]}
        rows = [dict(observation_id=i, executed=[k],launch={"load":0},measured=[{"load":10}],
                     first_elapsed=controls[k][0]["frames"])
                for i,k in enumerate(controls)]
        self.assertEqual(milestones.pace(legs,rows[:1],controls,7200)["calibrate"], "hold:pour")
        self.assertIsNone(milestones.pace(legs,rows,controls,7200))

    def test_scene_only_terminal_uses_visible_guard_instead_of_an_unrelated_control(self):
        h = self.harness()
        (h.workspace.root/"actor.gd").write_text('''var raised := false
func update():
    if Input.is_action_pressed("lift"):
        raised = true
    if raised and Input.is_action_pressed("ink"):
        get_tree().change_scene_to_file("res://terminal.tscn")
''')
        h.observe(dict(tool="read",args=dict(path="actor.gd")))
        h._initial_catalog()
        goals = [dict(line=1,observe="@scene",expect="res://terminal.tscn")]
        ctx = {**CONTEXT,"scenes":[SCENE, "res://terminal.tscn"]}
        h.explorer.play(h.interactions,dict(diagnosis=dict(play_goals=goals),input_context={"play":ctx}),
                        h.graph,h.baseline_readbacks,None,lambda _:False)
        plan,_ = h.explorer.player.decide()
        self.assertEqual(plan["actions"],["lift"])
        self.assertEqual(plan["milestones"][0]["goal"],{".:raised":True})

    def test_pre_edit_and_post_edit_requests_share_the_last_native_slot(self):
        h = self.harness()
        (h.workspace.root/"note.txt").write_text("before")
        turns = iter([
            {"report":dict(summary="two stages",hypotheses=["A"],probes=[],checks=[],play_goals=[self.first,self.last])},
            {"report":dict(summary="exploratory",checks=[])},
            {"tool":"edit","args":dict(path="note.txt",old="before",new="after")},
            {"report":dict(summary="edited")},
            {"report":dict(summary="no qualified check",revise=False)}])
        def reply(messages,**kw):
            return Reply(json.dumps(next(turns)), "local",{"completion_tokens": 5})
        h.provider=SimpleNamespace(complete=reply)
        h.limits=Limits(calls=24,native_calls=4,revisions=0)
        def spend_remaining_probes(_):
            spec = h.baseline_readbacks[1].spec
            self.assertTrue(h.observe(spec)[0])
            accepted, reason = h.observe(spec)
            self.assertFalse(accepted)
            self.assertIn("Reserved 1", reason)
        h._audit_progression = spend_remaining_probes
        audit=h.execute()
        self.assertFalse(audit["after"])
        self.assertEqual(h.native_calls,4)
        pair=audit["exploratory_comparison"]
        self.assertEqual(pair["baseline_event"], 2)
        self.assertEqual(pair["candidate_event"], h.observation_id)
        self.assertEqual(audit["reflection"]["outcome"],"unresolved")


@unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "requires isolated Godot 4")
class InverseEngineTests(unittest.TestCase):
    def test_relative_goal_is_proposed_before_reading_the_counter(self):
        source = """extends Node
var backlog := 23
func _physics_process(_delta):
    if Input.is_action_just_pressed("release"):
        backlog -= 1
"""
        for disabled in ([], ["relative_goals"]):
            player, _ = boot(Path(self.enterContext(TemporaryDirectory())),source,
                             actions=["release","look"], disabled=disabled, limit=3,
                             rules="Decrease the backlog count.\n# Controls\nrelease look")
            self.assertEqual(player.completed, not disabled)
            if not disabled:
                self.assertEqual(player.mission.goals[0].expect, {"max":22})
                self.assertEqual(player.mission.states[-1][".:backlog"], 22)

    def test_public_transfer_rule_alone_reaches_a_repeated_scene_in_one_session(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        def source(key, destination):
            return f'''extends Node
func _physics_process(_delta):
    if Input.is_action_just_pressed("{key}"):
        get_tree().change_scene_to_file("res://{destination}.tscn")
'''
        for scene, key, destination in [("transfer", "cross", "annex"), ("annex", "ring", "transfer")]:
            (root/(scene+".gd")).write_text(source(key, destination))
            (root/(scene+".tscn")).write_text(f'''[gd_scene load_steps=2 format=3]
[ext_resource type="Script" path="res://{scene}.gd" id="1"]
[node name="Station" type="Node"]
script = ExtResource("1")
''')
        hub = "res://transfer.tscn"
        annex = "res://annex.tscn"
        (root/"journey.json").write_text(json.dumps(dict(levels=["res://console.tscn",annex],
                                                       endings={"transfer":hub})))
        player,rows = boot(root,source("turn","transfer"),actions=["look","ring","cross","turn"], limit=4,
                           rules="Each transfer should advance the journey.\n# Controls\nlook ring cross turn")
        self.assertTrue(player.completed, [(p["actions"],p["measured"]) for p in player.plans])
        self.assertEqual(player.mission.witness,max(rows))
        self.assertEqual(player.mission.prefix,["turn","cross","ring"])
        self.assertEqual([s["@scene"] for s in player.mission.states],[hub,annex,hub])
        self.assertNotEqual(player.mission.states[0]["@history"],player.mission.states[2]["@history"])
        self.assertEqual(player.plans[-1]["executed"],player.mission.prefix)

    def test_only_terminal_condition_is_given_and_names_and_thresholds_change(self):
        for sensor,goal,key,final,threshold in [("reserve","delivered","spin","stamp",15840),
                                                ("capacity","arrived","wind","ship",14900)]:
            source = f"""extends Node
var {sensor} := 0
var {goal} := false
func _physics_process(_delta):
    if Input.is_action_pressed("{key}"):
        {sensor} += 1
    if {sensor} >= {threshold} and Input.is_action_pressed("{final}"):
        {goal} = true
"""
            for disabled in ([],["inverse"],["duration"]):
                with self.subTest(goal=goal,disabled=disabled):
                    keys = ["look",final,key]
                    player, rows = boot(Path(self.enterContext(TemporaryDirectory())),source,disabled=disabled,
                                        rules=goal+" must be true.\n# Controls\n"+" ".join(keys),actions=keys,limit=4)
                    self.assertLessEqual(len(rows),4)
                    self.assertEqual(player.plans[0]["executed"], [final if "inverse" in disabled else key])
                    self.assertEqual(player.completed,not disabled)
                    if disabled:
                        continue
                    last = player.plans[-1]
                    self.assertEqual(last["reason"],"milestone_route")
                    self.assertEqual(last["measured"][-1][".:"+sensor],threshold)
                    self.assertEqual(last["measured"][-1][".:"+goal],True)
                    self.assertEqual(last["timing"]["observations"],[3,4])
                    self.assertEqual(len(last["milestone_hits"]),4)
                    self.assertEqual(json.loads(rows[5].output)["replay_timing"]["physics_ticks"],threshold+10)

    def test_boolean_stages_cut_off_at_a_failed_inferred_gate(self):
        source = """extends Node
var relay := false
var lockout := true
var landed := false
func _physics_process(_delta):
    if Input.is_action_just_pressed("send") and not lockout:
        landed = true
    if Input.is_action_just_pressed("open") and relay:
        lockout = false
    if Input.is_action_just_pressed("switch"):
        relay = true
"""
        for broken in [False,True]:
            program = source.replace("relay = true","relay = false") if broken else source
            player,_ = boot(Path(self.enterContext(TemporaryDirectory())),program,
                            actions=["look","send","open","switch"],limit=2,
                            rules="Landed must be true.\n# Controls\nlook send open switch")
            self.assertEqual(player.plans[0]["executed"],["switch"] if broken else ["switch","open","send"])
            self.assertEqual(player.completed,not broken)
            self.assertEqual(player.stats["measured_edges"],1 if broken else 3)
