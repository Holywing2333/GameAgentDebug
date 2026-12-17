"""Independent postconditions, trace provenance and revision-scoped cause hypotheses."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import evidence, godot, reflection, replay_review, semantic_review
from gameplay_agent.evidence_graph import EvidenceGraph, request_key
from gameplay_agent.graph_sources import EXTRACTORS
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.workspace import Workspace


SCENE = "res://signal.tscn"
RULES = """The alarm must sound and the beacon must light.
The tally must be at least 5.
The game must be paused."""
ACT = {"input": ["signal"], "frames": 30}
STEPS = [{"observe": "armed"}, ACT, {"observe": ["alarm", "beacon"]}]
REQUIRES = [{"sample": 0, "expect": True}]


def target(slot, *, line=1, expect=True, requires=REQUIRES):
    return {"select": f"/observations/{slot}/value", "expect": expect, "purpose": "target",
            "basis": {"line": line, "action": "signal", "requires": requires}}


def point(name, value, step=2, **data):
    return {"node": ".", "property": name, "step": step, "value": value, "physics_tick": 30 if step else 0,
            "scene": SCENE, "scene_epoch": 0, **data}


def trace(armed=True, alarm=False, beacon=False, **data):
    return [point("armed", armed, 0), point("alarm", alarm, **data), point("beacon", beacon, **data)]


class SemanticReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ws = Workspace(self.root)
        modules = Modules()
        modules.replay_tools.add("godot_replay")
        adapter = replay_review.InteractionReplay(godot.planned_interaction, godot.interaction_samples)
        modules.tools["godot_replay"] = Tool("local", False, None, native=True, interaction=adapter)
        task = SimpleNamespace(engine="mock", prompt=RULES)
        self.harness = Harness(task, self.ws, None, modules, Limits(), self.root,
                               reflection_policy="interaction-review", guided_repair=True)

    def evaluate(self, readings, checks=None, *, steps=STEPS, before=(), event=10, stream="same", graph=None):
        plan = {"tool": "godot_replay", "args": {"scene": SCENE, "steps": steps}}
        specs = [{**plan, **check} for check in (checks or [target(1), target(2)])]
        output = json.dumps({"observations": readings, "action_stream_sha256": stream,
                             "input_events": [{"step": 1, "actions": ["signal"], "physics_tick": 0}]})
        key = request_key(plan)
        outputs, events = {key: (True, output)}, {key: event}
        rows = evidence.check(specs, lambda _: outputs[key], typed_replays={"godot_replay"})
        self.harness.frozen_checks = tuple(r["check"] for r in before)
        self.harness.check_authority = tuple(r["assessment"]["authority"] for r in before)
        self.harness._grade_checks(rows, outputs)
        if graph:
            graph.capture(self.ws, plan, output, event)
            graph.bind_checks(rows, events)
        summary = semantic_review.review(rows, outputs, events, before=before, graph=graph)
        json.dumps(summary, allow_nan=False)
        return rows, summary

    def test_missing_entry_and_reached_but_failed_are_distinct(self):
        rows, review = self.evaluate(trace(armed=False))
        issue = review["findings"][0]
        self.assertEqual((issue["status"], issue["missing_sample"]), ("prerequisite_unmet", 0))
        self.assertEqual(rows[0]["assessment"]["authority"], "diagnostic")
        rows, review = self.evaluate(trace(), [target(1), target(2, requires=[])])
        first, second = review["findings"]
        self.assertEqual(first["status"], "transition_unmet_at_checkpoint")
        self.assertEqual(first["prior_state_samples"], [0])
        self.assertEqual(second["status"], "violation_observed")
        self.assertEqual(rows[0]["assessment"]["state"], "violated")

    def test_joint_rule_tracks_each_field_and_never_proclaims_a_global_repair(self):
        before, _ = self.evaluate(trace())
        saved = json.dumps(before)
        after, summary = self.evaluate(trace(alarm=True), before=before, event=11)
        passed, failed = summary["findings"]
        self.assertEqual(passed["status"], "check_restored")
        self.assertEqual(passed["other_outcomes"]["failed"], [1])
        self.assertEqual(failed["other_outcomes"]["passed"], [0])
        self.assertIn("diverge", summary["next_probe"])
        outcome = reflection._outcome(before, after, ("behavior", "behavior"), [],
                                      regression=False, local_effect=False)
        self.assertEqual(outcome, "local")
        self.assertEqual(json.dumps(before), saved)
        _, summary = self.evaluate(trace(alarm=True, beacon=True), before=before, event=12, stream="other")
        self.assertEqual(summary["findings"][0]["status"], "policy_check_now_passes")
        self.assertEqual(summary["findings"][0]["inputs"], "different")

    def test_different_checkpoints_are_not_cross_witnesses(self):
        for changes in ({"physics_tick": 31}, {"scene_epoch": 1}):
            readings = trace()
            readings[2].update(changes)
            _, summary = self.evaluate(readings)
            self.assertNotIn("other_outcomes", summary["findings"][0])
        steps = [*STEPS[:2], {"observe": "alarm"}, {"wait": 1}, {"observe": "beacon"}]
        readings = trace()
        readings[2]["step"] = 4
        _, summary = self.evaluate(readings, steps=steps)
        self.assertNotIn("other_outcomes", summary["findings"][0])

    def test_condition_and_raw_value_must_agree_before_and_after(self):
        steps = [STEPS[0], {**ACT, "until": {"observe": "tally", "expect": {"min": 5}}}, {"observe": "tally"}]
        checks = [target(1, line=2), target(2, line=2, expect={"min": 5})]
        def measure(flag, value, **kwargs):
            readings = [point("armed", True, 0), point("until(tally)", flag, 1, observed=value),
                        point("tally", value)]
            return self.evaluate(readings, checks, steps=steps, **kwargs)
        invalid, summary = measure(False, 5)
        self.assertEqual(invalid[0]["assessment"]["authority"], "diagnostic")
        self.assertEqual(invalid[0]["assessment"]["state"], "unobserved")
        self.assertEqual(summary["findings"][0]["conflict"], "condition_readback_conflict")
        before, summary = measure(False, 1)
        self.assertNotIn("other_outcomes", summary["findings"][0])
        after, summary = measure(True, 4, before=before, event=11)
        self.assertEqual([r["matched"] for r in after], [None, False])
        self.assertEqual(after[0]["assessment"]["authority"], "behavior")
        self.assertEqual(evidence.restored_targets(before, after), [])
        self.assertEqual(summary["findings"][1]["status"], "transition_unmet_at_checkpoint")

    def test_contradictions_in_prerequisites_and_engine_stamps(self):
        steps = [{"wait": 2, "until": {"observe": "armed", "expect": True}}, ACT, {"observe": "alarm"}]
        readings = [point("until(armed)", True, 0, observed=False), point("alarm", False)]
        rows, _ = self.evaluate(readings, [target(1)], steps=steps)
        self.assertEqual(rows[0]["unmeasured_reason"], "condition_readback_conflict")
        readings = [point("armed", True, 0), point("@paused", True, paused=False)]
        rows, _ = self.evaluate(readings, [target(1, line=3)], steps=[*STEPS[:2], {"observe": "@paused"}])
        self.assertEqual(rows[0]["unmeasured_reason"], "native_stamp_conflict")

    def test_candidate_uses_fresh_event_and_same_local_subject(self):
        before, _ = self.evaluate(trace())
        after, _ = self.evaluate(trace(alarm=True), before=before)
        self.assertEqual(after[0]["unmeasured_reason"], "baseline_event_reused")
        after, _ = self.evaluate(trace(alarm=True, scene_epoch=1), before=before, event=11)
        self.assertEqual(after[0]["unmeasured_reason"], "scene_local_subject_changed")
        steps = [*STEPS[:2], {"node": "@autoload/Signals", "observe": ["alarm", "beacon"]}]
        before, _ = self.evaluate(trace(node="@autoload/Signals"), steps=steps)
        after, _ = self.evaluate(trace(alarm=True, node="@autoload/Signals", scene_epoch=1),
                                 steps=steps, before=before, event=12)
        self.assertTrue(after[0]["matched"])

    def test_graph_prefers_bound_guard_then_invalidates_writes(self):
        graph = EvidenceGraph(EXTRACTORS)
        script = "func tick():\n    if armed:\n        alarm = true\n"
        (self.root / "control.gd").write_bytes(script.encode())
        path = {"tool": "read", "args": {"path": "control.gd"}}
        graph.capture(self.ws, path, "3:         alarm = true", 1)
        _, summary = self.evaluate(trace(), graph=graph)
        weak, = summary["findings"][0]["cause_candidates"]
        self.assertEqual((weak["kind"], weak["source_event"]), ("name_only_write", 1))
        owner = {"tool": "trace_property", "args": {"path": "signal.tscn", "property": "armed", "object": "."}}
        output = {"sources": {"control.gd": hashlib.sha256(script.encode()).hexdigest()}, "declarations": []}
        graph.capture(self.ws, owner, json.dumps(output), 11)
        _, summary = self.evaluate(trace(), graph=graph, event=12)
        guard, = summary["findings"][0]["cause_candidates"]
        self.assertEqual((guard["kind"], guard["source_event"], guard["line"]), ("guard_rule", 11, 2))
        self.assertIn("guarded_assignment", guard["via"])
        graph.invalidate("control.gd")
        _, summary = self.evaluate(trace(), graph=graph, event=13)
        self.assertNotIn("cause_candidates", summary["findings"][0])

    def test_hard_and_structural_checks_are_untouched(self):
        rows = [{"check": {}, "assessment": assessment, "matched": True} for assessment in
                ({"authority": "hard", "sample": 1}, {"authority": "behavior", "reason": "structural_selector"}, {})]
        frozen = json.dumps(rows)
        self.assertEqual(semantic_review.review(rows, {}, {}), {})
        self.assertEqual(json.dumps(rows), frozen)
