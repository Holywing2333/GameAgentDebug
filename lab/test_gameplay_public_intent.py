"""Exercise public planning, dispatch, and the limits of structural evidence."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import approach, behavior, blueprint, exploration, milestones, public_intent, reflection, skills
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.providers import Reply
from gameplay_agent.workspace import Workspace
from test_gameplay_autonomy import ADAPTER, CONTEXT, SCENE, simulate
from test_gameplay_continuity import boot


DOCUMENT = """| Raise | Press lift | Raise the panel. |
# Controls
| Inspect | tap | Show the dial. |
| Raise | lift | Raise the panel. |
| Print | ink | Print a copy. |
"""


class StrategicTests(unittest.TestCase):
    def harness(self, disabled=(), limit=8, jammed=False):
        root = Path(self.enterContext(TemporaryDirectory()))
        modules = Modules()
        modules.replay_tools.add("play")
        modules.tools["play"] = Tool("panel", False, lambda ws, args, t: simulate(args, jammed=jammed),
                                     native=True, interaction=ADAPTER)
        modules.exploration = exploration.Features.select(disabled, evidence_graph=False)
        self.packets = []

        def choose(messages, **kw):
            self.packets.append(json.JSONDecoder().raw_decode(messages[1]["content"])[0])
            report = dict(summary="Panel", hypotheses=["Latch", "Power"], checks=[], probes=[],
                          play_goals=[{"choice": 1}])
            return Reply(json.dumps({"report": report}), "local", {})

        return Harness(SimpleNamespace(engine="test", prompt=DOCUMENT, writable=lambda _: True), Workspace(root),
                       SimpleNamespace(complete=choose), modules, Limits(calls=24, native_calls=limit), root,
                       reflection_policy="interaction-review", guided_repair=True)

    def test_first_diagnosis_sees_real_player_result_and_selects_exact_option(self):
        h = self.harness()
        catalog = h._initial_catalog()
        option, = catalog["goal_options"]
        self.assertEqual(option["goal"], dict(line=1, observe=".:raised", expect=True))
        self.assertNotIn(2, [q["line"] for q in catalog["goal_rules"]])
        report = h.stage("diagnose", catalog, 2)
        self.assertEqual(report["play_goals"], [option["goal"]])
        self.assertEqual(self.packets[0]["autonomous_play"]["mission"]["reached"], 1)
        player = h.explorer.player
        self.assertEqual(player.plans[0]["executed"], ["lift"])
        self.assertEqual(player.stats["inverse_matches"], 1)
        self.assertFalse(player.search.edges)
        self.assertFalse(h.frozen_checks)
        self.assertEqual(h.native_calls, 2)
        h.explorer.play({"play": ADAPTER}, dict(diagnosis=report, input_context={"play": CONTEXT}),
                        None, h.baseline_readbacks, None, lambda s: False)
        self.assertEqual((player.mission.depth, len(player.plans)), (1, 1))

    def test_reserve_and_early_probe_switch_leave_the_explicit_menu_available(self):
        for flags, budget in [(["early_probe"], 8), ([], 4)]:
            h = self.harness(flags, budget)
            menu = h._initial_catalog()
            h.pending_checks = (dict(tool="play", args={"scene": SCENE}),)
            self.assertTrue(h.stage("diagnose", menu, 2)["play_goals"])
            self.assertEqual(h.native_calls, 1)
            self.assertNotIn("autonomous_play", self.packets[0])

    def test_disabled_inverse_keeps_goal_but_changes_first_input(self):
        h = self.harness(["inverse"])
        h.stage("diagnose", h._initial_catalog(), 2)
        trial = h.explorer.player.plans[0]
        self.assertEqual(trial["target"], {".:raised": True})
        self.assertEqual(trial["executed"][0], "tap")
        self.assertFalse(trial["subgoals"])
        h = self.harness(["public_goals"])
        self.assertFalse(h._initial_catalog()["goal_options"])

    def test_a_failed_documented_button_is_a_contrast_not_a_verified_writer(self):
        h = self.harness(jammed=True)
        h.stage("diagnose", h._initial_catalog(), 2)
        p = h.explorer.player
        plan, trial = p.decide()
        self.assertNotEqual(trial.actions[0], "lift")
        self.assertEqual(plan["inverse_choices"][0]["basis"], "control_contrast")
        self.assertEqual(plan["inverse_choices"][0]["source_events"], [2])
        self.assertEqual(p.stats["inverse_matches"], 0)

    def test_role_can_replace_incidental_milestone_without_an_artificial_prefix(self):
        h = self.harness()
        h.stage("diagnose", h._initial_catalog(), 2)
        new = dict(line=1, observe=".:marked", expect=True, via=["lift", "ink"])
        h.explorer.play({"play": ADAPTER}, dict(diagnosis={"play_goals": [new]}, input_context={"play": CONTEXT}),
                        None, h.baseline_readbacks, None, lambda s: False)
        p = h.explorer.player
        self.assertFalse(p.completed)
        self.assertFalse(p.mission.prefix)
        self.assertEqual(p.mission.target(), {".:marked": True})
        self.assertEqual(p.mission.goals[0].via, [{"input": [k], "frames": 5} for k in new["via"]])

    def test_stale_choice_or_heading_is_never_fixed_by_guessing(self):
        h = self.harness()
        menu = h._initial_catalog()
        draft = h.explorer.draft
        goal = menu["goal_options"][0]["goal"]
        for item in ({"choice": 7}, {"choice": True}, {"choice": 1, "expect": False},
                     dict(goal, line=2), dict(goal, via=["ghost"]), dict(goal, via=[{"wait": 1}])):
            feedback = draft.review(dict(play_goals=[item]))
            self.assertFalse(feedback["retained"])
            self.assertTrue(feedback["declined"])

    def test_renamed_controls_ambiguity_and_negation(self):
        doc = DOCUMENT.replace("lift", "key_B").replace("Raise", "Rotate")
        book = skills.SkillBook("play", {"scene": SCENE}, ["key_B"], 60, ["A:rotating"], compound=True)
        def options(text):
            return public_intent.experiments(behavior.Contract.extract(text), book)
        self.assertEqual(options(doc)[0].action, "key_B")
        self.assertFalse(options(doc.replace("Rotate the panel", "Do not rotate the panel")))
        book.observed["A:rotating"] = 0
        self.assertFalse(options(doc))
        book.observed.clear()
        book.catalog = ("A:rotating", "B:rotating")
        self.assertFalse(options(doc))

    def test_shared_precondition_is_planned_once_and_ambiguous_writers_defer(self):
        def step(name, *needs):
            return dict(signal=name, action="make_" + name, requires=dict.fromkeys(needs, True), source_events=[1])
        steps = [step("out", "a", "b"), step("a", "c"), step("b", "c"), step("c")]
        plan = milestones.chain({"out": True}, steps, {})
        self.assertEqual([s["action"] for s in plan], ["make_c", "make_a", "make_b", "make_out"])
        self.assertFalse(milestones.chain({"out": True}, steps + [step("a")], {}))
        self.assertEqual(len(milestones.chain({"out": True}, steps, {"c": True})), 3)

    def test_hold_and_release_duration_requires_agreeing_public_rules(self):
        doc = """| Rotate | Hold dial for 2.35 s, then release | Rotate the arm. |
# Controls
| Rotate | handle | Hold for 2.35 s to rotate. |
"""
        book = skills.SkillBook("play", {"scene": SCENE}, ["handle"], 30, ["Arm:rotating"], compound=True)
        for text, frames in [(doc, 71), (doc.replace("2.35", "1.5", 1), 0),
                             (doc.replace(", then release", ""), 0)]:
            experiment, = public_intent.experiments(behavior.Contract.extract(text), book)
            self.assertEqual(experiment.hold_frames, frames)

    def test_only_direction_calibration_for_a_named_destination_requires_isolation(self):
        axes = ["pad_left", "pad_right", "pad_up", "pad_down"]
        landmarks = [{"node": "North/Beacon", "world_position": [10, 35]}]
        for rule, needed in [("Reach the beacon.", True), ("Do not reach the beacon.", False),
                             ("Score three points.", False)]:
            keys = approach.calibration_keys(behavior.Contract.extract(rule), [*axes, "collect"], landmarks)
            self.assertEqual(keys, set(axes) if needed else set())


class StructuralTests(unittest.TestCase):
    def test_cut_replace_and_actual_behavior_have_distinct_authority(self):
        def edge(pin, expect):
            args = {"graph": "relay", "edge": dict(from_node="start", from_pin="go", to_node="switch", to_pin=pin)}
            return dict(tool="graph", purpose="target", args=args, select="/connected", expect=expect)
        original, replacement = edge("reset", False), edge("resume", True)
        measured = dict(tool="native", purpose="target", args={}, expect="running")
        reader = SimpleNamespace(structural_predicate=blueprint.directed_edge_check)
        for specs, actual, expected in [([original], [True], "local"),
                                        ([original, replacement], [True, True], "local"),
                                        ([original, replacement, measured], [True, True, False], "local"),
                                        ([original, replacement, measured], [True, True, True], "verified")]:
            h = SimpleNamespace(modules=SimpleNamespace(tools={"graph": reader}), frozen_checks=tuple(specs),
                                check_authority=None, interactions={}, developer_checks=[measured])
            before = [dict(check=s, matched=False) for s in specs]
            after = [dict(check=s, matched=v) for s, v in zip(specs, actual)]
            Harness._grade_checks(h, before, {})
            h.check_authority = tuple(r["assessment"]["authority"] for r in before)
            Harness._grade_checks(h, after, {})
            self.assertEqual(h.check_authority[0], "structure")
            self.assertEqual(reflection._outcome(before, after, h.check_authority, [], regression=False,
                                                 local_effect=False), expected)
        self.assertTrue(reflection.route_by_evidence([{"matched": True}], [{"matched": False}],
                                                     ("structure",)).restore)


@unittest.skipUnless(os.environ.get("GAMEPLAY_TEST_LINUX_GODOT"), "requires Linux Godot")
class EngineTests(unittest.TestCase):
    def test_infer_a_timed_conjunction_then_cross_scenes_from_a_terminal_only(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        dock = "res://dock.tscn"
        (root / "dock.tscn").write_text('[gd_scene format=3]\n[node name="Dock" type="Node"]\n')
        source = """extends Node
var turns := 0
var latched := false
func _physics_process(_delta):
    if Input.is_action_pressed("turn"):
        turns += 1
    if Input.is_action_just_pressed("latch"):
        latched = true
    if Input.is_action_just_pressed("depart") and latched and turns >= 7430:
        get_tree().change_scene_to_file("res://dock.tscn")
"""
        destination = [dict(line=1, observe="@scene", expect=dock)]
        player, rows = boot(root, source, destination, limit=4, actions=["scan", "depart", "latch", "turn"],
                            rules="Reach the dock.\n# Controls\nscan depart latch turn")
        self.assertTrue(player.completed)
        plan = player.plans[-1]
        self.assertEqual(plan["executed"], ["hold:7200:turn", "hold:230:turn", "latch", "depart"])
        self.assertEqual(plan["stage_gates"][2], {".:turns": {"min": 7430}, ".:latched": True})
        self.assertEqual(plan["measured"][-1]["@scene"], dock)
        self.assertEqual(player.mission.witness, max(rows))
        self.assertEqual(len(plan["milestone_hits"]), 4)

    def test_observe_both_hold_and_release_without_a_scripted_goal(self):
        source = """extends Node
var rotating := false
func _physics_process(_delta):
    rotating = Input.is_action_pressed("twist")
"""
        rules = """| Rotate | Hold twist for 1.2 s, then release | Rotate the spindle. |
# Controls
| View | scan | Inspect the panel. |
| Rotate | twist | Hold for 1.2 s to rotate. |
"""
        player, rows = boot(Path(self.enterContext(TemporaryDirectory())), source,
                            disabled=["memory", "grounding"], actions=["scan", "twist"], rules=rules, limit=2)
        plan, = player.plans
        self.assertEqual(plan["first_elapsed"], 72)
        self.assertEqual([r[".:rotating"] for r in plan["measured"]], [True, False])
        self.assertEqual(player.stats["inverse_matches"], 1)
        self.assertEqual(json.loads(rows[max(rows)].output)["replay_timing"]["physics_ticks"], 73)

    def test_recheck_every_prerequisite_in_the_same_execution(self):
        source = """extends Node
var left := false
var right := false
var sealed := false
func _physics_process(_delta):
    if Input.is_action_just_pressed("print") and left and right:
        sealed = true
    if Input.is_action_just_pressed("red"):
        left = true
    if Input.is_action_just_pressed("blue"):
        right = true
"""
        for revoke in [False, True]:
            src = source + ("    if right:\n        left = false\n" if revoke else "")
            player, _ = boot(Path(self.enterContext(TemporaryDirectory())), src,
                             actions=["scan", "print", "blue", "red"], limit=2,
                             rules="Sealed must be true.\n# Controls\nscan print blue red")
            plan, = player.plans
            self.assertEqual(plan["stage_gates"][1], {".:left": True, ".:right": True})
            self.assertEqual(plan["executed"], ["red", "blue"] if revoke else ["red", "blue", "print"])
            self.assertEqual(player.completed, not revoke)

    def test_no_graph_still_compiles_and_gates_a_long_session(self):
        source = """extends Node
var pulse := 0
var linked := false
func _physics_process(_delta):
    if Input.is_action_pressed("drive"):
        pulse += 1
    if Input.is_action_just_pressed("join") and pulse >= 1310:
        linked = true
"""
        goals = [dict(line=1, observe=".:pulse", expect={"min": 1310}, via=[{"input": ["drive"], "frames": 1310}]),
                 dict(line=1, observe=".:linked", expect=True, via="join")]
        for flags in (["grounding", "memory", "prefix_replay"], ["grounding", "memory", "continuity"]):
            player, rows = boot(Path(self.enterContext(TemporaryDirectory())), source, goals, flags, limit=2,
                                actions=["scan", "join", "drive"], rules="Link the cable.\n# Controls\nscan join drive")
            self.assertFalse(player.search.edges)
            self.assertEqual(player.completed, "continuity" not in flags)
            if player.completed:
                self.assertEqual(player.mission.hits, [0, 1])
                self.assertEqual(player.plans[0]["measured"][-1][".:pulse"], 1310)
                self.assertEqual(len(rows), 2)
