"""Offline, scripted repair calls with real workspace, journal and check accounting."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import reflection
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.providers import Reply
from gameplay_agent.workspace import Workspace


READ = {"tool": "read", "args": {"path": "switch.txt"}}
EDIT = {"tool": "edit", "args": {"path": "switch.txt", "old": "disabled", "new": "enabled"}}
BLOCKED = {"report": {"summary": "Insufficient evidence", "blocker": "Missing activation rule"}}
VERDICT = {"report": {"summary": "Observed local effect only", "revise": False}}


class DecisionRecoveryTests(unittest.TestCase):
    def solve(self, *answers, calls=6, tokens=None, native_editor=False):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        folder = root / "workspace"
        folder.mkdir()
        self.switch = folder / "switch.txt"
        self.switch.write_text("disabled\n", encoding="utf-8")
        self.requests = []
        replies = iter(answers)

        def complete(messages, **kwargs):
            self.requests.append(messages)
            return Reply(json.dumps(next(replies)), "fixture", {"completion_tokens": 32})

        def measure(workspace, args, timeout):
            return self.switch.read_text(encoding="utf-8")

        modules = Modules()
        modules.tools["measure"] = Tool("fixture", False, measure, native=True)
        if native_editor:
            modules.tools["replace"] = Tool("fixture", True, measure, native=True)
        task = SimpleNamespace(engine="custom", prompt="Restore switching.", writable=lambda p: True)
        limits = Limits(calls=calls, native_calls=2, output_tokens=tokens, reply_tokens=256, revisions=1)
        h = Harness(task, Workspace(folder), SimpleNamespace(complete=complete), modules, limits, root,
                    guided_repair=True, reflection_policy="interaction-review")
        h.frozen_checks = (dict(tool="measure", args={}, purpose="target", expect="enabled"),)
        h.check_authority = ("diagnostic",)
        state = {"diagnosis": {"checks": h.frozen_checks}, "before": h.check(h.frozen_checks)}
        reflection.repair(h, state)
        self.events = [json.loads(line) for line in (root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        self.attempt, = state["reflection"]["attempts"]
        self.assertIsNone(h.decision_reserve)
        self.assertEqual(h.native_calls, 2)
        self.assertLessEqual(h.calls, calls)
        self.assertEqual(h.calls, len(answers))
        return state

    def test_finish_in_same_dialogue_and_keep_checks_and_independent_review(self):
        # Two initial calls, one decision from retry headroom, one independent review.
        state = self.solve(READ, READ, EDIT, VERDICT, tokens=2 * 32 + 2 * 256)
        self.assertEqual(self.attempt["repair_allowance"], 2)
        self.assertTrue(self.attempt["decision_recovery"])
        self.assertEqual(self.attempt["persisted_write_paths"], ["switch.txt"])
        self.assertEqual(self.attempt["outcome"], "local")
        self.assertTrue(state["after"][0]["matched"])
        self.assertEqual(state["review"], VERDICT["report"])
        self.assertIn("blocker", self.requests[2][0]["content"])
        self.assertIn("disabled", self.requests[2][-1]["content"])
        self.assertEqual([m["role"] for m in self.requests[3]], ["system", "user"])
        self.assertEqual(sum(e["kind"] == "repair_decision_recovery" for e in self.events), 1)

    def test_legal_reports_always_end_the_stage(self):
        for report in (BLOCKED, {"report": {"summary": "No supported repair"}}):
            with self.subTest(report=report):
                state = self.solve(READ, report)
                self.assertEqual(state["repair"], report["report"])
                self.assertNotIn("decision_recovery", self.attempt)
                self.assertIsNone(state["reflection"]["selected_revision"])

    def test_last_batch_can_lead_to_abstention(self):
        state = self.solve(READ, {"reads": [READ, READ]}, BLOCKED)
        self.assertEqual(state["repair"], BLOCKED["report"])
        self.assertTrue(self.attempt["decision_recovery"])
        self.assertFalse(self.attempt["write_paths"])

    def test_another_read_is_neither_executed_nor_retried(self):
        state = self.solve(READ, READ, READ)
        reads = [e for e in self.events if e["kind"] == "tool_call" and e["tool"] == "read"]
        self.assertEqual(len(reads), 2)
        self.assertTrue(self.attempt["decision_recovery"])
        self.assertIsNone(state["reflection"]["selected_revision"])

    def test_no_extra_call_for_invalid_answer_or_edit(self):
        for action in ({"reads": [EDIT]}, dict(EDIT, args=dict(EDIT["args"], old="absent"))):
            with self.subTest(action=action):
                self.solve(READ, action)
                self.assertNotIn("decision_recovery", self.attempt)
        self.solve(READ, EDIT, VERDICT)
        self.assertNotIn("decision_recovery", self.attempt)

    def test_review_and_verification_reservations_are_preserved(self):
        for limits in ({"calls": 3}, {"tokens": 2 * 32 + 2 * 256 - 1}, {"native_editor": True}):
            with self.subTest(**limits):
                self.solve(READ, READ, **limits)
                self.assertNotIn("decision_recovery", self.attempt)
                self.assertFalse(self.attempt["write_paths"])


if __name__ == "__main__":
    unittest.main()
