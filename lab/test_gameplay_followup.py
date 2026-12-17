"""Offline tests of measurement retention and independent review on synthetic projects."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import protocol, reflection, role_handoff
from gameplay_agent.evidence_graph import EvidenceGraph
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.providers import Reply
from gameplay_agent.workspace import Workspace, WriteJournal


class FollowUpTests(unittest.TestCase):
    def test_only_an_explicit_unambiguous_last_line_recovers_a_vote(self):
        for flag in (True, False):
            text = "The latch is still closed.\r\n\r\nrevise: " + str(flag).lower()
            vote = protocol.report_body({"report": text}, "review")
            self.assertEqual(vote, {"summary": "The latch is still closed.", "revise": flag})
            self.assertEqual(protocol.report_body({"report": text}, "repair"), {"summary": text})
            with self.assertRaises(ValueError):
                protocol.report_body({"report": text, "revise": not flag}, "review")
        for text in ("please revise: true", "revise: true\nmore", "unclear\nrevise: yes",
                     "revise: true\nrevise: false", "revise: false"):
            self.assertNotIn("revise", protocol.report_body({"report": text}, "review"))

    def test_observed_joint_inputs_only(self):
        edit = dict(path="switch.py", old="    permit = enabled()", new="    permit = allowed()")
        lines = ["    voltage = read()", edit["old"], "    if permit and voltage > threshold:"]
        def inspect(source):
            text = "\n".join(f"{i}: {line}" for i, line in enumerate(source, 1) if line)
            batch = SimpleNamespace(kind="source", material=text, depends_on={edit["path"]}, event=9)
            return role_handoff.joint_condition(SimpleNamespace(batches={9: batch}), edit)
        hint = inspect(lines)
        self.assertEqual(hint["other_possible_inputs"], [{"name": "voltage", "line": 1, "observation_id": 9}])
        for invalid in ([lines[0], "", *lines[1:]], [*lines, lines[1]],
                        [*lines[:2], lines[2].replace("and", "or")],
                        [*lines[:2], "    permit = False", lines[2]],
                        [*lines[:2], "if permit and voltage:"]):
            self.assertIsNone(inspect(invalid))

    def exercise(self, *, stream="identical", native=4, decision="Inspect the second predicate.\nrevise: true",
                 limit=10, tokens=None):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "switch.py"
            source.write_text("heat = sense()\nfuse = bypass()\nif heat > 0 and fuse:\n    open()\n")
            calls = []
            responses = iter([
                {"tool": "read", "args": {"path": source.name}},
                {"tool": "edit", "args": {"path": source.name, "old": "fuse = bypass()", "new": "fuse = read()"}},
                {"report": {"summary": "private proposal"}},
                {"report": decision},
                {"tool": "edit", "args": {"path": source.name, "old": "heat = sense()", "new": "heat = measure()"}},
                {"report": {"summary": "second trial"}},
                {"report": decision},
            ])
            def complete(messages, **_):
                calls.append(messages)
                return Reply(json.dumps(next(responses)), "script", {"completion_tokens": 80})
            modules = Modules()
            modules.graph = EvidenceGraph(modules.graph_extractors)
            h = Harness(SimpleNamespace(engine="mock", prompt="Check latch", writable=lambda _: True),
                        Workspace(root), SimpleNamespace(complete=complete), modules,
                        Limits(calls=limit, revisions=4, native_calls=native, output_tokens=tokens), root, guided_repair=True,
                        reflection_policy="interaction-review")
            h.check_authority = ()
            def compare(_):
                h.native_calls += 1
                return {"status": "exploratory", "baseline_event": 1, "candidate_event": 2,
                        "observations": [{"action_stream": stream, "changed": False}]}
            h.compare_unbound_inputs = compare
            state = reflection.repair(h, {"diagnosis": {"checks": []}, "before": []})
            self.assertEqual(state["reflection"]["outcome"], "unresolved")
            return state["reflection"]["attempts"], calls

    def test_one_bounded_followup_with_live_pair_and_independent_review(self):
        attempts, calls = self.exercise()
        self.assertEqual(len(attempts), 2)
        self.assertTrue(attempts[0]["review_followup"])
        self.assertEqual(len(calls), 7)
        self.assertIn("pre_edit_condition", calls[2][-1]["content"])
        self.assertIn("other_possible_inputs", calls[3][1]["content"])
        self.assertNotIn("private proposal", str(calls[3]))
        self.assertIn("address_review_findings", calls[4][1]["content"])

    def test_review_cannot_restart_alone_or_exceed_budgets(self):
        for options in ({"stream": "different"}, {"native": 1}, {"decision": {"revise": True}},
                        {"decision": "No follow-up.\nrevise: false"}, {"limit": 6}, {"tokens": 321},
                        {"tokens": 160}):
            with self.subTest(options=options):
                attempts, calls = self.exercise(**options)
                self.assertEqual(len(attempts), 1)
                self.assertLessEqual(len(calls), 4)

    def test_last_native_call_survives_exploration_during_a_followup(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            modules = Modules()
            for name, write in (("play", False), ("apply", True)):
                modules.tools[name] = Tool("native", write, lambda *_: "done", native=True)
            h = Harness(SimpleNamespace(engine="mock", writable=lambda _: True), Workspace(root), None,
                        modules, Limits(native_calls=1), root, guided_repair=True)
            h.verification_pending = h.reserve_pair = True
            for name in ("play", "apply"):
                ok, output = h.observe({"tool": name, "args": {"path": "demo"}}, writable=True)
                self.assertFalse(ok)
                self.assertIn("Reserved 1", output)
                self.assertEqual(h.native_calls, 0)
            h.verification_pending = h.reserve_pair = False
            self.assertTrue(h.observe({"tool": "play", "args": {}})[0])
            self.assertEqual(h.native_calls, 1)

    def test_last_turn_can_resolve_the_review_or_preserve_the_live_candidate(self):
        for apply in (True, False):
            with self.subTest(apply=apply), TemporaryDirectory() as directory:
                path = Path(directory) / "lever"
                path.write_text("locked")
                edit = {"tool": "edit", "args": {"path": "lever", "old": "locked", "new": "free"}}
                keep = {"report": {"summary": "retain", "blocker": "missing observation"}}
                turns = iter([{"tool": "read", "args": {"path": "lever"}}, edit if apply else keep])
                prompts = []
                def complete(messages, **_):
                    prompts.append(messages)
                    return Reply(json.dumps(next(turns)), "local", {})
                h = Harness(SimpleNamespace(engine="mock", prompt="Check the lever", writable=lambda _: True),
                            Workspace(path.parent), SimpleNamespace(complete=complete), Modules(),
                            Limits(calls=2), path.parent, guided_repair=True, reflection_policy="interaction-review")
                h.write_journal = WriteJournal(h.workspace, None)
                focus = {"candidate_revision": 0, "subgoal": "address_review_findings"}
                h.stage("repair", {"reflection_subgoal": focus}, 2, allow_incomplete=True)
                self.assertIn("A candidate is already saved", prompts[-1][0]["content"])
                self.assertNotIn("No change saved.", prompts[-1][-1]["content"])
                self.assertEqual(path.read_text(), "free" if apply else "locked")


if __name__ == "__main__":
    unittest.main()
