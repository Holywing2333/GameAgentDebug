"""Offline exploration tests. No external model, game package or evaluator."""

from copy import deepcopy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import behavior, exploration, godot, replay_review
from gameplay_agent.evidence_graph import EvidenceGraph, request_key
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.providers import Reply
from gameplay_agent.route_control import Controller
from gameplay_agent.route_plan import RoutePlan
from gameplay_agent.workspace import Workspace
from run_gameplay_agent import assemble, parser
from gameplay_ablation import effort
from exploration_ablation import compare, matrix, metrics


SCENE = "res://station.tscn"
RULE = "After 36 seconds in active mode the beacon must light."
CONTEXT = {"project_ticks_per_second": 30, "declared_input_actions": ["ring", "link", "set"]}
ADAPTER = replay_review.InteractionReplay(godot.planned_interaction, godot.interaction_samples,
                                          context=lambda _: CONTEXT, route_control=True)
ROUTE = {"goal": "light", "line": 1, "milestones": {
    "light": {"observe": "beacon", "expect": True, "options": [[{"wait": "interval"}]],
              "requires": ["enter"]},
    "unrelated": {"observe": "idle", "expect": False, "try": ["ring"], "frames": 1},
    "enter": {"observe": "active", "expect": True, "try": ["ring", "link"], "frames": 4,
              "requires": ["start"]},
    "start": {"observe": "armed", "expect": True, "try": ["set"], "frames": 2}}}
ACTION = {"tool": "play", "args": {"scene": SCENE, "route": ROUTE}}
CHECK = {"purpose": "target", "observation_id": 2, "sample": 2, "expect": True,
         "basis": {"line": 1, "action": "link", "requires": [{"sample": 1, "expect": True}]}}


def simulate(workspace, args, timeout):
    """A deterministic three-stage plant. A faulty lamp never lights."""
    data = {"input_events": [], "observations": [], "skipped_steps": []}
    ticks = 0
    fields = {"armed": False, "active": False, "beacon": False}
    stop = False
    for i, step in enumerate(args["steps"]):
        if stop:
            data["skipped_steps"].append({"step": i})
        elif "input" in step:
            keys = step["input"]
            data["input_events"].append(dict(step=i, physics_tick=ticks, actions=keys))
            ticks += step["frames"]
            if "set" in keys:
                fields["armed"] = True
            if fields["armed"] and "link" in keys:
                fields["active"] = True
        elif "wait" in step:
            ticks += step["wait"]
            fields["beacon"] = fields["active"] and (workspace.root / "switch.txt").read_text() == "working"
        if "observe" in step:
            value = fields[step["observe"]]
            data["observations"].append(dict(node=".", step=i, physics_tick=ticks, property=step["observe"],
                                             **({"error": "skipped"} if stop else {"value": value})))
            stop = stop or ("proceed_if" in step and step["proceed_if"] != value)
    data["replay_timing"] = {"physics_ticks": ticks, "game_seconds": ticks / 30, "ticks_per_second": 30}
    data["action_stream_sha256"] = "same" if ticks == 1086 else "other"
    return json.dumps(data)


class RouteTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "switch.txt").write_text("broken")
        self.contract = behavior.Contract.extract(RULE)

    def harness(self, replies, *, native=4, disabled=(), handler=simulate):
        mods = Modules()
        mods.exploration = exploration.Features.select(disabled)
        mods.replay_tools.add("play")
        mods.tools["play"] = Tool("Play", False, handler, native=True, interaction=ADAPTER)
        self.prompts = []
        turns = iter(replies)

        def complete(messages, **kw):
            self.prompts.append(messages)
            return Reply(json.dumps(next(turns)), "offline", {"completion_tokens": 30})

        return Harness(SimpleNamespace(engine="synthetic", prompt=RULE, writable=lambda _: True),
                       Workspace(self.root), SimpleNamespace(complete=complete), mods,
                       Limits(native_calls=native, calls=22, revisions=0), self.root,
                       guided_repair=True, reflection_policy="interaction-review")

    def test_component_exclusions_and_no_graph(self):
        for excluded in [*exploration.COMPONENTS, "all"]:
            args = parser().parse_args(["project", "--source", str(self.root), "--guided-repair",
                                        "--reflection-policy", "interaction-review", "--godot-image", "mock",
                                        "--without-exploration", excluded])
            modules = assemble(args, self.root)
            enabled = exploration.resolve(modules, "godot", True, args.reflection_policy).enabled()
            self.assertEqual(set(enabled), set(exploration.COMPONENTS) - {excluded} if excluded != "all" else set())
            self.assertEqual(exploration.resolve(modules, "unreal", True, args.reflection_policy).enabled(), [])
            self.assertEqual(exploration.resolve(modules, "godot", False, args.reflection_policy).enabled(), [])
            self.assertIsInstance(modules.graph, EvidenceGraph)
        args.no_evidence_graph = True
        args.without_exploration = ["prediction"]
        modules = assemble(args, self.root)
        self.assertIsNone(modules.graph)
        self.assertEqual(set(modules.exploration.enabled()), set(exploration.COMPONENTS)
                         - {"memory", "grounding", "prediction"})
        self.assertIsNone(self.harness([], disabled=["all"]).explorer)
        self.assertEqual(exploration.Features().available({"read": replay_review.InteractionReplay(
            godot.planned_interaction, godot.interaction_samples)}).enabled(),
            ["memory", "prediction", "semantics", "handoff"])
        effort([dict(eid=1, kind="transition_observed", excess=0.5)], graph_disabled=True)
        for item in (dict(kind="transition_observed", transitions=1), dict(kind="route_observed", prefix_event=4)):
            with self.assertRaisesRegex(ValueError, "Transition memory"):
                effort([dict(item, eid=1)], graph_disabled=True)

    def test_matched_receipts_reject_budget_drift_and_incomplete_arms(self):
        paths = []
        for profile, flags in matrix().items():
            run = self.root / profile
            paths.append(run)
            run.mkdir()
            excluded = flags[1:]
            settings = {"excluded": excluded, "enabled": exploration.Features.select(excluded).enabled(),
                        "route_adapters": ["play"]}
            receipt = dict(exploration=settings, limits={"calls": 20}, dry_run=True, status="prepared")
            (run / "experiment.json").write_text(json.dumps(receipt))
        self.assertEqual(compare(paths)["missing"], [])
        self.assertEqual(compare(paths[1:])["missing"], ["full"])
        with self.assertRaisesRegex(ValueError, "one run"):
            compare(paths + paths)
        receipt["limits"]["calls"] += 1
        (run / "experiment.json").write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, "limits"):
            compare(paths)

    def test_local_action_choice_is_explicit_and_scoped_to_one_observation(self):
        check = {**CHECK, "basis": dict(line=1, action_id=1, requires=CHECK["basis"]["requires"])}
        h = self.harness([ACTION, {"report": {"checks": [check]}}])
        result = h.stage("reproduce", {"input_context": {"play": CONTEXT}}, 2, reserve_replay={"play"})
        self.assertEqual(result["checks"][0]["basis"], CHECK["basis"])
        self.assertIn('"action_id":1,"action":"link"', self.prompts[-1][-1]["content"])
        first = h.explorer.resolve_actions([dict(check, observation_id=1)], h.baseline_readbacks)
        self.assertEqual(first[0]["basis"]["action"], "ring")
        invalid = dict(check, basis=dict(line=1, action_id=True))
        self.assertEqual(h.explorer.resolve_actions([invalid], h.baseline_readbacks), [invalid])
        self.assertEqual(h.explorer.resolve_actions([CHECK], h.baseline_readbacks), [CHECK])

    def test_public_alternatives_and_no_retry_of_known_failed_gate(self):
        public = behavior.Contract.extract("## Controls\n`ring` `not_declared` `link`\n## Goal\n" + RULE)
        route = deepcopy(ROUTE)
        route["line"] = 4
        route["milestones"]["enter"]["try"] = "public"
        plan = RoutePlan.build(route, public, CONTEXT)
        self.assertEqual(len(plan.milestones[1].options), 2)
        initial = {"tool": "play", "args": {"scene": SCENE, "steps": [
            {"input": ["set"], "frames": 2}, {"observe": "armed"},
            {"input": ["ring"], "frames": 4}, {"observe": "active"}]}}
        h = self.harness([initial, {"report": {"checks": []}}], native=2)
        h.stage("reproduce", {"input_context": {"play": CONTEXT}}, 2, reserve_replay={"play"})
        driver = Controller(plan, "play", {"scene": SCENE}, h.explorer.memory, h.baseline_readbacks,
                            planning=True, feedback=True)
        self.assertEqual(driver.propose().choices, [None, 1, 0])
        self.assertIsNotNone(h.explorer.memory.prefix(1))
        h.explorer.memory.observe(replay_review.Readback.from_result(2, initial, h.baseline_readbacks[1].output,
                                                                     interaction=ADAPTER), revision=1)
        self.assertIsNone(h.explorer.memory.prefix(1))

    def test_prediction_breaks_an_exploration_tie_but_cannot_override_a_public_signal(self):
        from test_gameplay_transition_memory import route
        rows = {i: route(i, ["start", label]) for i, label in enumerate(("a", "b", "a", "b"), 1)}
        with_model = self.harness([]).explorer
        without_model = self.harness([], disabled=["prediction"]).explorer
        for explorer in (with_model, without_model):
            for row in rows.values():
                explorer.observe(row, 0)
        # After four observations each outcome has two witnesses. Compare
        # the novel second observation against the later familiar third one.
        choices = {i: rows[i] for i in (2, 3)}
        self.assertEqual(with_model.preferred(choices).event, 2)
        self.assertEqual(without_model.preferred(choices).event, 3)
        public = route(5, ["start", "a"], prop="beacon")
        with_model.observe(public, 0)
        self.assertEqual(with_model.preferred({**rows, 5: public}).event, 5)

    def test_bad_alternative_keeps_first_evidence_and_stops_locally(self):
        action = deepcopy(ACTION)
        entry = action["args"]["route"]["milestones"]["enter"]
        entry.pop("try")
        entry["options"] = [[{"input": ["ring"], "frames": 4}], [{"input": ["link"], "frames": 999999}]]
        h = self.harness([action, {"report": {"checks": []}}])
        h.stage("reproduce", {"input_context": {"play": CONTEXT}}, 2, reserve_replay={"play"})
        self.assertEqual((h.native_calls, h.protocol_usage["rejected_replies"]), (1, 0))
        self.assertIn("branch_stopped", self.prompts[1][-1]["content"])
        self.assertEqual(h.explorer.attempts[1]["first_unmet"], "enter")

    def test_first_milestone_requires_input_and_regression_reserve_is_priced(self):
        h = self.harness([ACTION, {"report": {"checks": []}}], native=5)
        h.pending_checks = ({"tool": "play", "args": {"scene": SCENE, "steps": [{"observe": "armed"}]}},)
        h.stage("reproduce", {"input_context": {"play": CONTEXT}}, 2, reserve_replay={"play"})
        self.assertEqual(h.native_calls, 2)
        self.assertEqual(h.verification_reserve(), 1)
        route = deepcopy(ROUTE)
        route["milestones"]["start"] = {"observe": "armed", "expect": True, "options": [[{"wait": 1}]]}
        controller = Controller(RoutePlan.build(route, self.contract, CONTEXT), "play", {"scene": SCENE},
                                h.explorer.memory, {}, planning=True, feedback=True)
        with self.assertRaisesRegex(ValueError, "before the first milestone"):
            controller.validate(ADAPTER.planned)

    def test_backward_reachable_only_and_invalid_graph(self):
        plan = RoutePlan.build(ROUTE, self.contract, CONTEXT)
        self.assertEqual([g.name for g in plan.milestones], ["start", "enter", "light"])
        self.assertEqual(plan.milestones[-1].options[0], [{"wait": 1080}])
        self.assertEqual(ROUTE["milestones"]["light"]["options"][0], [{"wait": "interval"}])
        for delta in ({"requires": ["light"]}, {"requires": ["ghost"]}, {"try": ["invented"]},
                      {"try": [], "options": [[{"call": "setup"}]]}):
            route = deepcopy(ROUTE)
            route["milestones"]["start"].update(delta)
            with self.assertRaises(ValueError):
                RoutePlan.build(route, self.contract, CONTEXT)
        with self.assertRaises(ValueError):
            RoutePlan.build(ROUTE, self.contract, CONTEXT, planner=False)
        with self.assertRaises(ValueError):
            RoutePlan.build(ROUTE, self.contract, {})
        with self.assertRaises(ValueError):
            RoutePlan.build(ROUTE, behavior.Contract.extract("within 3 seconds"), CONTEXT)

    def test_closed_loop_and_independent_graded_repair(self):
        answers = [{"report": {"summary": "Inspect the lamp", "hypotheses": ["H1"], "probes": [], "checks": []}},
                   ACTION, {"report": {"checks": [CHECK]}},
                   {"tool": "edit", "args": {"path": "switch.txt", "old": "broken", "new": "working"}},
                   {"report": {"summary": "changed"}}]
        h = self.harness(answers, native=3)
        state = h.execute()
        self.assertEqual(h.native_calls, 3)
        self.assertEqual(h.calls, len(answers))
        self.assertEqual(h.explorer.retries, 1)
        self.assertEqual(h.explorer.attempts[1]["first_unmet"], "enter")
        self.assertEqual(h.explorer.attempts[2]["satisfied_samples"], [0, 1])
        self.assertEqual(h.baseline_readbacks[1].input_samples, {0, 1})
        self.assertEqual(state["before"][0]["assessment"]["semantic"]["status"], "transition_unmet_at_checkpoint")
        self.assertEqual(state["after"][0]["assessment"]["semantic"]["status"], "check_restored")
        self.assertEqual(state["diagnosis"]["exploration"]["pre_edit_event"], 2)
        self.assertIn("transition_unmet_at_checkpoint", json.dumps(self.prompts[-1]))
        self.assertFalse(state["reflection"]["attempts"][0]["review_requested"])
        self.assertNotIn("exploration", state["diagnosis"]["checks"][0]["args"])
        self.assertEqual(h.explorer.memory.brief()["replays"], 2)
        self.assertEqual(len(json.loads(json.dumps(h.explorer.export()))["reviews"]), 2)
        usage = h.usage()
        (self.root / "usage.json").write_text(json.dumps(usage))
        (self.root / "exploration.json").write_text(json.dumps(h.explorer.export()))
        # This adapter accepts explicit routes but has no autonomous skill factory.
        receipt = {"exploration": {"enabled": ["memory", "planner", "controller", "prediction",
                                              "semantics", "handoff"]}}
        result = metrics(self.root, receipt)
        self.assertEqual((result["native_calls"], result["local_retries"], result["handoffs"]), (3, 1, 1))
        self.assertEqual(result["prior_predictions"], 1)
        usage["native_calls"] += 1
        (self.root / "usage.json").write_text(json.dumps(usage))
        with self.assertRaisesRegex(ValueError, "recorded calls"):
            metrics(self.root, receipt)

    def test_replay_reserve_no_automatic_retry_or_forged_suffix(self):
        h = self.harness([ACTION, {"report": {"checks": []}}], native=2)
        h.stage("reproduce", {"input_context": {"play": CONTEXT}}, 2, reserve_replay={"play"})
        self.assertEqual(h.native_calls, 1)
        row = h.baseline_readbacks[1]
        self.assertNotIn(2, row.samples)
        tampered = json.loads(row.output)
        tampered["observations"][-1] = dict(tampered["observations"][-1], value=True)
        self.assertFalse(godot.interaction_samples(row.spec["args"], json.dumps(tampered)))
        self.assertEqual(h.explorer.retries, 0)
        with self.assertRaises(ValueError):
            replay_review.bind_report([dict(CHECK, observation_id=1)], h.baseline_readbacks, require_input=True)

    def test_prefix_replayed_and_controller_ablation_removes_gates(self):
        h = self.harness([ACTION, {"report": {"checks": [CHECK]}}])
        h.stage("reproduce", {"input_context": {"play": CONTEXT}}, 2, reserve_replay={"play"})
        for enabled in (False, True):
            plan = RoutePlan.build(ROUTE, self.contract, CONTEXT)
            driver = Controller(plan, "play", {"scene": SCENE}, h.explorer.memory, h.baseline_readbacks,
                                planning=True, feedback=enabled)
            trial = driver.propose()
            self.assertEqual(trial.prefix_event, 2)
            self.assertEqual(trial.spec["args"]["steps"][2]["input"], ["link"])
            self.assertEqual([i for i, s in enumerate(trial.spec["args"]["steps"]) if "proceed_if" in s],
                             [1, 3] if enabled else [])
            self.assertIsNone(plan.prefix(h.explorer.memory, h.baseline_readbacks, "play", {"scene": "other"}))
            self.assertIsNone(plan.prefix(h.explorer.memory, h.baseline_readbacks, "play",
                                          {"scene": SCENE, "project": "other"}))
        self.assertEqual(h.explorer.preferred(h.baseline_readbacks).event, 2)

    def test_ablation_changes_execution_not_only_receipt(self):
        for disabled in ("controller", "memory", "prediction", "handoff", "semantics", "planner"):
            action = deepcopy(ACTION)
            if disabled == "planner":
                goals = action["args"]["route"]["milestones"]
                action["args"]["route"]["milestones"] = {k: {a: b for a, b in goals[k].items() if a != "requires"}
                                                          for k in ["start", "enter", "light"]}
            checks = [] if disabled == "controller" else [CHECK]
            h = self.harness([action, {"report": {"checks": checks}}], disabled=[disabled])
            result = h.stage("reproduce", {"input_context": {"play": CONTEXT}}, 2, reserve_replay={"play"})
            self.assertEqual(h.native_calls, 1 if disabled == "controller" else 2)
            if disabled == "controller":
                self.assertEqual(h.baseline_readbacks[1].input_samples, {0, 1, 2})
            self.assertEqual(bool(h.explorer.handoff(h.baseline_readbacks)), disabled != "handoff")
            export = h.explorer.memory.export()
            self.assertEqual("states" in export, disabled != "memory")
            self.assertEqual("predictions" in export, disabled != "prediction")
            if checks:
                rows = h.check(result["checks"])
                self.assertEqual("semantic" in rows[0]["assessment"], disabled != "semantics")

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "requires isolated Godot 4")
    def test_native_gates_long_interval_and_repair(self):
        runner = godot.GodotReplay(binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
        settings = 'config_version=5\n[application]\nrun/main_scene="res://station.tscn"\n[physics]\ncommon/physics_ticks_per_second=30\n[input]\n'
        for key in CONTEXT["declared_input_actions"]:
            settings += key + '={\n"deadzone": 0.5,\n"events": []\n}\n'
        (self.root / "project.godot").write_text(settings)
        (self.root / "station.tscn").write_text("""[gd_scene load_steps=2 format=3]
[ext_resource type="Script" path="res://station.gd" id="1"]
[node name="Station" type="Node"]
script = ExtResource("1")
""")
        script = self.root / "station.gd"
        script.write_text("""extends Node
var armed := false
var active := false
var beacon := false
var ticks := 0
func _physics_process(_delta):
    if Input.is_action_pressed("set"):
        armed = true
    if armed and Input.is_action_pressed("link"):
        active = true
    if active:
        ticks += 1
        beacon = ticks >= 5000
""")
        h = self.harness([ACTION, {"report": {"checks": [CHECK]}}], handler=runner.run)
        result = h.stage("reproduce", {"input_context": {"play": CONTEXT}}, 2, reserve_replay={"play"})
        self.assertEqual(result["replay_events"], [2])
        blocked, reached = h.baseline_readbacks.values()
        self.assertEqual(json.loads(blocked.output)["replay_timing"]["physics_ticks"], 6)
        self.assertEqual(blocked.input_samples, {0, 1})
        self.assertEqual(json.loads(reached.output)["replay_timing"]["physics_ticks"], 1086)
        self.assertFalse(reached.samples[2]["value"])
        before = h.check(result["checks"], baseline_readbacks={
            request_key(reached.spec): reached})
        self.assertIs(before[0]["matched"], False)
        h.explorer.baseline = tuple(before)
        h.frozen_checks, h.check_authority = tuple(result["checks"]), ("behavior",)
        script.write_text(script.read_text().replace(">= 5000", ">= 1080"))
        after = h.check(result["checks"])
        self.assertEqual(after[0]["assessment"]["semantic"]["status"], "check_restored")
        self.assertEqual(h.native_calls, 3)
