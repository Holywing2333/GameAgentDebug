"""Strategy, causal practice, repeated scenes and exact control in unrelated fixtures."""
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS

from gameplay_agent import agenda, behavior, experience, godot, live_godot, navigation, proposal, strategy
from gameplay_agent.workspace import Workspace


def device():
    return NS(
        keys={"pulse", "align", "expel"},
        context={"scenes": ["home", "away"]},
        state=dict(scene="home", scene_epoch=1, nodes={".": {"voltage": 0, "ready": False, "locked": True}}),
        tape=[],
    )


class Decisions(unittest.TestCase):
    def test_learned_gate_moves_with_the_destination_and_inverse_changes_dispatch(self):
        # A previous calibration found the switch and then walked to an exit.
        # This launch has a different layout and a distraction with no effect on it.
        history = []

        def event(kind, keys, effects, approach=None):
            history.append(
                dict(
                    kind=kind,
                    scene="home",
                    keys=keys,
                    effects=effects,
                    approach=approach,
                    elapsed=5,
                    delta={},
                    before={},
                )
            )

        event("button", ["align"], {})
        event("wait", [], {"Dial:on": True})
        event("button", ["pulse"], {})
        event("wait", [], {"Dock:lit": True})
        event("motion", ["right"], {}, ("Cart", "Dock", [0, 0]))
        event("wait", [], {"@scene": "away"})
        for enabled in (True, False):
            p = device()
            p.keys.update(["left", "right", "up", "down"])
            p.context["project_ticks_per_second"] = 60
            p.state.update(
                maps={},
                nodes={"Cart": {"@xy": [90, 4]}, "Dock": {"@xy": [10, 4], "lit": False}, "Dial": {"on": False}},
            )

            def step(keys, frames):
                p.tape.extend(keys)
                nodes = p.state["nodes"]
                if keys == ["pulse"]:
                    nodes["Dock"]["lit"] = True
                if keys == ["left"]:
                    nodes["Cart"]["@xy"] = [nodes["Cart"]["@xy"][0] - frames, 4]
                if not keys and nodes["Dock"]["lit"] and nodes["Cart"]["@xy"][0] <= 15:
                    p.state.update(scene="away", scene_epoch=2)

            p.step = step
            routes, _, ops = experience.pathways(history, agenda.View(p.state), p.state, "away")
            steps = [dict(rule=1, test=k, expect=v, do=[op]) for op, k, v in routes[0]["steps"]]
            plan = agenda.Agenda.bind(
                agenda.sequence(dict(steps=steps)), p, {1: "Reach the dock"}, inverse=enabled, operators=ops
            )
            self.assertEqual(plan.execute(p, lambda x: None), enabled)
            self.assertEqual(p.tape[0], "pulse" if enabled else "left")
            self.assertNotIn("align", p.tape)
            self.assertNotIn("right", p.tape)

    def test_replan_uses_remaining_handles_after_an_unsupported_action(self):
        menu = dict(
            goal_rules=[{"line": 1, "text": "Raise before picking up"}],
            goal_choices=[{"observe": ".:full", "reading": False}, {"observe": ".:y", "reading": 0}],
            goal_options=[],
            player_controls=["grab", "raise"],
        )
        miss = dict(target={".:full": True}, controls=["grab"], changed=[])

        def decide(messages):
            request = json.loads(messages[1]["content"])
            self.assertEqual(list(request["fields"]), ["F2"])
            self.assertEqual(request["controls"], ["raise"])
            return {"steps": [dict(field="F2", rule="R1", change="increase", via=["raise"])]}

        result = proposal.propose(menu, decide, lambda r: dict(retained=r["play_goals"], declined=[]), miss=miss)
        self.assertEqual(result["retained"][0]["observe"], ".:y")

    def test_controller_cannot_replace_a_strategic_goal_with_a_toggle(self):
        p = device()
        p.context["project_ticks_per_second"] = 60
        p.state.update(maps={}, physics_tick=0)
        p.transitions = [dict(scene="home")]
        rules = {1: "Increase voltage."}
        goal = dict(rule=1, test=".:voltage", expect={"min": 1})
        context = dict(milestone=goal, next_scene="away")

        def decide(messages):
            current = json.loads(messages[1]["content"])["feedback"]["milestone"]
            self.assertEqual(current, goal)
            return dict(test=".:ready", expect=True, do=["pulse"])

        plan = agenda.next_step(p, rules, NS(controls=[]), context, decide)
        (step,) = agenda.Agenda.bind(agenda.sequence(plan), p, rules).goals
        self.assertEqual((step["test"], step["expect"], step["do"]), (".:voltage", {"min": 1}, ["pulse"]))
        with self.assertRaises(ValueError):
            agenda.next_step(p, rules, NS(controls=[]), context, lambda m: dict(operations=[]))

    def test_addresses_resolve_within_a_scene_and_satisfied_prefix_costs_no_input(self):
        p = device()
        p.state["nodes"]["Port"] = {"active": False}
        rules = {1: "Start the port before departing."}
        report = dict(
            steps=[
                dict(rule=1, test=".:locked", expect=True),
                dict(rule=1, test=".:Port.active", expect=True),
                dict(rule=1, test="@scene", expect="feedback.next_scene"),
            ]
        )
        plan = agenda.milestones_for_scene(report, p, rules, "away")
        self.assertEqual(
            [(r["test"], r["expect"]) for r in plan["steps"]], [("Port:active", True), ("@scene", "away")]
        )
        for update in [dict(test="Ghost.active"), dict(rule=3), dict(expect=1)]:
            with self.subTest(update), self.assertRaises(ValueError):
                agenda.milestones_for_scene(dict(steps=[dict(report["steps"][1], **update)]), p, rules, "away")

    def test_cold_session_preserves_the_agenda_and_skips_a_measured_side_effect(self):
        from unittest.mock import patch

        for inverse in (True, False):
            p = device()
            p.context.update(project_ticks_per_second=60, public_interface={"levels": ["home", "away"]})
            p.transitions = [dict(scene="home")]
            p.state.update(physics_tick=0, maps={"floor": {"step": 1, "centres": [[0, 0]]}})
            contract = behavior.Contract.extract("Voltage must reach 1.")

            def step(keys, frames):
                p.state["physics_tick"] += frames
                p.tape.extend(keys)
                node = p.state["nodes"]["."]
                if keys == ["pulse"]:
                    node.update(voltage=1, locked=False)
                if keys == ["expel"] and not node["locked"]:
                    p.transitions.append(dict(scene="away"))
                    p.state.update(scene="away", scene_epoch=2)

            p.step = step

            def decide(messages):
                feedback = json.loads(messages[1]["content"])["feedback"]
                if "milestone" not in feedback:
                    return dict(
                        steps=[
                            dict(rule=1, test=".:voltage", expect=1),
                            dict(rule=1, test=".:locked", expect=False),
                            dict(rule=1, test="@scene", expect="away"),
                        ]
                    )
                key = {".:voltage": "pulse", ".:locked": "align", "@scene": "expel"}[feedback["milestone"]["test"]]
                return dict(do=[key])

            with patch.object(agenda, "route", return_value=["home", "away"]):
                result = agenda.play(p, contract, decide, 3, lambda *a, **k: None, inverse=inverse)
            self.assertEqual(result["complete"], inverse)
            self.assertEqual(p.tape, ["pulse", "expel"] if inverse else ["expel"])

    def test_explicit_tap_and_documented_control_share_a_miss(self):
        import test_gameplay_public_intent as panel

        h = panel.StrategicTests.harness(self, jammed=True)
        catalog = h._initial_catalog()
        draft = h.explorer.draft
        goal = dict(catalog["goal_options"][0]["goal"], via=["lift"])
        self.assertTrue(draft.review(dict(play_goals=[goal]))["retained"])
        h.stage("diagnose", catalog, 2)
        player = h.explorer.player
        self.assertEqual(player.plans[0]["executed"], ["lift"])
        self.assertIsNone(proposal.reconsider(player))
        plan, trial = player.decide()
        self.assertNotEqual(trial.actions[0], "lift")
        self.assertEqual(plan["inverse_choices"][0]["basis"], "control_contrast")

    def test_typed_directions_use_the_selected_live_reading(self):
        menu = dict(
            goal_rules=[{"line": 1, "text": "Make the light switch on as voltage rises"}],
            goal_choices=[{"observe": ".:lit", "reading": False}, {"observe": ".:voltage", "reading": 2.5}],
            goal_options=[],
            player_controls=["pulse"],
        )
        steps = [dict(rule="R1", field="F2", change="increase"), dict(rule="R1", field="F1", change="toggle")]
        output = proposal.propose(
            menu, lambda _: dict(steps=steps), lambda r: dict(retained=r["play_goals"], declined=[])
        )
        first, second = output["retained"]
        self.assertGreater(first["expect"]["min"], 2.5)
        self.assertIs(second["expect"], True)

    def test_self_authored_goal_corrects_without_substituting_a_reference(self):
        contract = behavior.Contract.extract("# Output\nVoltage must increase.")
        catalog = strategy.Observables(contract, [".:voltage"], {".:voltage": 0}, ["pulse"], tap_frames=6)
        draft = strategy.GoalDraft(("port",), catalog)
        menu = dict(
            goal_choices=[{"observe": ".:voltage", "reading": 0}],
            goal_rules=[{"line": 2, "text": contract.line(2)}],
            player_controls=["pulse"],
            scene_choices=[],
            goal_options=[],
        )
        turns = []

        def decide(messages):
            turns.append(json.loads(messages[1]["content"]))
            return {
                "steps": [
                    dict(rule="R2" if len(turns) > 1 else "R1", field="F1", expect={"min": 3}, via=["pulse"])
                ]
            }

        result = proposal.propose(menu, decide, draft.review)
        self.assertEqual(turns[-1]["correct"]["errors"][0]["reason"], "invalid_reference")
        self.assertEqual(
            result["retained"],
            [dict(observe=".:voltage", line=2, expect={"min": 3}, via=[{"input": ["pulse"], "frames": 6}])],
        )

    def test_snapshot_cannot_justify_a_disappearance_on_scene_change(self):
        p = device()
        view = agenda.View(p.state)
        self.assertTrue(view.read(p.state, ".:@present", None))
        p.state.update(scene="away", scene_epoch=2, nodes={})
        self.assertIsNone(view.read(p.state, ".:@present", None))

    def test_branch_reuses_shared_dependency_and_rechecks_volatile_guards(self):
        plan = dict(
            target="finish",
            goals=[
                dict(id="finish", rule=1, test="@scene", expect="away", do=["expel"], keep=["power", "release"]),
                dict(id="release", rule=1, test=".:locked", expect=False, do=["align"], after=["power"]),
                dict(id="power", rule=1, test=".:voltage", expect=1, do=["pulse"]),
            ],
        )
        p = device()

        def step(keys, frames):
            p.tape.extend(keys)
            p.state["nodes"]["."]["voltage"] = int(keys == ["pulse"])
            if keys == ["align"]:
                p.state["nodes"]["."]["locked"] = False
            if keys == ["expel"]:
                p.state.update(scene="away", scene_epoch=2)

        p.step = step
        logs = []
        a = agenda.Agenda.bind(plan, p, {1: "finish"})
        self.assertFalse(a.execute(p, logs.append))
        self.assertEqual(p.tape, ["pulse", "align"])
        self.assertEqual(logs[-1]["error"], "prerequisite revoked")

    def test_single_scene_action_and_invalid_prerequisites(self):
        p = device()
        g = dict(id="a", rule=2, test=".:voltage", expect=2, do=["pulse"])
        for patch in [
            dict(after=["a"]),
            dict(test=".:invisible"),
            dict(expect=False),
            dict(rule=1),
            dict(do=["missing"]),
            dict(do=[{"call": "override"}]),
        ]:
            with self.subTest(patch), self.assertRaises(ValueError):
                agenda.Agenda.bind(dict(target="a", goals=[dict(g, **patch)]), p, {2: "valid"})
        self.assertEqual(p.tape, [])

    def test_renamed_instrument_uses_cost_to_generate_new_subgoals(self):
        rules = behavior.Contract.extract("| Recharge | at dock | Adds flux |\n# Controls\nUse pad_recharge")
        cards = {
            "S2": dict(start={".:flux": 21}, controls={"pulse": 2}),
            "S3": dict(start={".:echo": 6}, measured={".:echo": 0}),
        }
        parts = [
            dict(kind="wait", keys=[]),
            dict(kind="button", keys=["pulse"], delta={".:echo": 2, ".:flux": -7}),
            dict(kind="wait", keys=[]),
        ]
        for r in parts:
            r.update(effects={}, elapsed=10)
        cards["S2"].update(start={".:flux": 21, ".:echo": 2}, duration=100)
        path = dict(steps=[("S1",), ("S2",), ("S3",)], partial=True)
        change = experience.reinforce(path, cards, parts, rules, {"pulse", "pad_recharge"})
        self.assertEqual(
            (change["output"], change["amount"], change["load"], change["support"]),
            (".:echo", 6, 14, "pad_recharge"),
        )
        self.assertIsNone(experience.reinforce(path, cards, parts, rules, {"pulse"}))
        self.assertIsNone(
            experience.reinforce(dict(path, partial=False), cards, parts, rules, {"pulse", "pad_recharge"})
        )

    def test_tile_leg_uses_real_region_and_detours(self):
        tiles = {"centres": [[0, 0], [0, 5], [5, 5], [10, 5], [10, 0]], "step": 5}
        self.assertEqual(navigation._leg([0, 0], [10, 0], tiles, set()), (0, 5))
        self.assertIsNone(navigation._leg([0, 0], [10, 0], tiles, {(5, 5)}))


@unittest.skipUnless(os.environ.get("GAMEPLAY_TEST_LINUX_GODOT"), "requires Linux Godot")
class NativeEpisode(unittest.TestCase):
    def test_new_controls_are_measured_in_one_world_and_repeat(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "project.godot").write_text(
            'config_version=5\n[application]\nrun/main_scene="res://lab.tscn"\n[input]\ncharge={}\nbeam={}\n'
        )
        (root / "lab.tscn").write_text(
            "[gd_scene load_steps=2 format=3]\n"
            '[ext_resource type="Script" path="res://lab.gd" id="1"]\n[node name="Room" type="Node"]\n'
            'script = ExtResource("1")\n'
        )
        (root / "lab.gd").write_text(
            """extends Node
var power := 0
var lit := false
func _physics_process(_delta):
    if Input.is_action_pressed("charge"):
        power += 1
    if power >= 170 and Input.is_action_pressed("beam"):
        lit = true
"""
        )
        adapter = godot.GodotReplay(binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
        ws = Workspace(root)
        plan = agenda.sequence(
            dict(
                steps=[
                    dict(rule=1, test=".:power", expect={"min": 170}, do=[["hold", "charge", 180]]),
                    dict(rule=1, test=".:lit", expect=True, do=["beam"]),
                ]
            )
        )
        for enabled in (True, False):
            with live_godot.episode(adapter, ws, 75) as p:
                records = []
                task = agenda.Agenda.bind(plan, p, {1: "Light must turn on"}, inverse=enabled)
                self.assertEqual(task.execute(p, records.append), enabled)
                self.assertEqual(p.state["nodes"]["."]["lit"], enabled)
                self.assertEqual(p.state["physics_tick"], 183 if enabled else 3)
                if enabled:
                    tape = p.tape
        with live_godot.episode(adapter, ws, 75) as p:
            for entry in tape:
                p.step(entry["input"], entry["frames"])
            self.assertTrue(p.state["nodes"]["."]["lit"])
            with self.assertRaises(ValueError):
                p.step(["not_a_button"], 10)
