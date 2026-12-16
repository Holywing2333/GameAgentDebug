"""Check authority and conflict resolution using synthetic tasks without an engine or provider."""

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import owner_trial, reflection
from gameplay_agent.harness import Harness, Limits, Modules
from gameplay_agent.workspace import Workspace


class CandidateTests(unittest.TestCase):
    def run_candidate(self, authority, before, after, *, edit=True, revisions=1, variants=None):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "signal"
            source.write_bytes(b"initial")
            h = Harness(SimpleNamespace(engine="test"), Workspace(root), None, Modules(),
                        Limits(calls=24, revisions=revisions), root, guided_repair=True,
                        reflection_policy="interaction-review")
            h.check_authority = authority
            h.frozen_checks = tuple({"purpose": "regression" if i else "target"} for i in range(len(before)))
            stages = []

            def readings(values):
                return [dict(check=c, matched=ok, observation=ok)
                        for c, ok in zip(h.frozen_checks, values, strict=True)]

            def stage(name, handoff, allowance, **_):
                stages.append(name)
                h.calls += 1
                self.assertEqual(handoff["check_authority"], authority)
                if name == "review":
                    self.assertLessEqual(allowance, 2)
                    return {"revise": True}
                if edit:
                    h.write_journal.record("signal", single_destination=True)
                    source.write_bytes(next(variants) if variants is not None else b"modified")
                return {"summary": "tested alternate signal"}

            h.stage = stage
            h.check = lambda specs: readings(after)
            state = reflection.repair(h, {"diagnosis": {"checks": h.frozen_checks}, "before": readings(before)})
            return state["reflection"], stages, source.read_bytes()

    def test_incidental_threshold_is_not_a_veto(self):
        decision, stages, saved = self.run_candidate(("behavior", "diagnostic"), [False, True], [True, False])
        attempt, = decision["attempts"]
        self.assertEqual(stages, ["repair", "review"])
        self.assertEqual(decision["outcome"], "verified")
        self.assertEqual(saved, b"modified")
        self.assertEqual(attempt["diagnostic_conflicts"], (1,))
        self.assertFalse(attempt["rolled_back"])
        self.assertEqual(attempt["tested_files"]["signal"], hashlib.sha256(saved).hexdigest())

    def test_trusted_loss_overrides_local_improvements(self):
        for guard in ("hard", "behavior"):
            with self.subTest(authority=guard):
                decision, _, saved = self.run_candidate(("behavior", guard), [False, True], [True, False],
                                                        revisions=0)
                attempt, = decision["attempts"]
                self.assertEqual(attempt["outcome"], "regression")
                self.assertTrue(attempt["rolled_back"])
                self.assertIsNone(decision["selected_revision"])
                self.assertEqual(decision["outcome"], "unresolved")
                self.assertEqual(saved, b"initial")

    def test_identical_rejected_patch_and_evidence_do_not_consume_remaining_retries(self):
        decision, stages, saved = self.run_candidate(("hard", "behavior"), [False, True], [True, False], revisions=4)
        self.assertEqual(stages, ["repair", "repair"])
        self.assertEqual([a["repeated_candidate"] for a in decision["attempts"]], [False, True])
        self.assertEqual(saved, b"initial")

    def test_identical_proposal_summaries_do_not_collapse_distinct_patches(self):
        decision, stages, _ = self.run_candidate(("behavior", "hard"), [False, True], [False, False],
                                                  revisions=2, variants=iter((b"one", b"two", b"three")))
        self.assertEqual(stages.count("repair"), 3)
        attempts = decision["attempts"]
        self.assertEqual(len({a["proposal"] for a in attempts}), 1)
        self.assertEqual(len({a["tested_files"]["signal"] for a in attempts}), 3)
        self.assertFalse(any(a["repeated_candidate"] for a in attempts))

    def test_router_prioritizes_trusted_loss_over_incidental_conflicts(self):
        before = [{"matched": True, "check": {"purpose": "regression"}} for _ in range(2)]
        after = [dict(item, matched=False) for item in before]
        soft = reflection.route_by_evidence(before, after, ("diagnostic", "diagnostic"))
        self.assertEqual(soft.name, "inspect_diagnostic_conflict")
        self.assertFalse(soft.restore)
        hard = reflection.route_by_evidence(before, after, ("diagnostic", "hard"))
        self.assertEqual(hard.focus, (1,))
        self.assertTrue(hard.restore)

    def test_unavailable_trusted_read_is_uncertainty_not_a_regression(self):
        decision, _, saved = self.run_candidate(("behavior", "hard"), [False, True], [True, None], revisions=0)
        attempt, = decision["attempts"]
        self.assertEqual(attempt["route"], "retain_measured_candidate")
        self.assertNotEqual(attempt["outcome"], "regression")
        self.assertEqual(saved, b"initial")

    def test_diagnostic_success_is_local_and_reviewer_alone_cannot_restart(self):
        decision, stages, _ = self.run_candidate(("diagnostic",), [False], [True])
        self.assertEqual(decision["outcome"], "local")
        self.assertEqual(stages, ["repair", "review"])

    def test_empty_check_set_cannot_validate_or_authorize_repetition(self):
        for edit in (True, False):
            with self.subTest(edit=edit):
                decision, stages, _ = self.run_candidate((), [], [], edit=edit)
                self.assertEqual(decision["outcome"], "unresolved")
                self.assertEqual(stages, ["repair", "review"] if edit else ["repair"])

    def test_single_confirmed_recovery_skips_redundant_review(self):
        for authority in ("hard", "behavior"):
            with self.subTest(authority=authority):
                decision, stages, _ = self.run_candidate((authority,), [False], [True])
                self.assertEqual(decision["outcome"], "verified")
                self.assertEqual(stages, ["repair"])

    def test_incidental_conflict_without_public_target_reaches_independent_review(self):
        decision, stages, saved = self.run_candidate(("diagnostic", "diagnostic"), [False, True], [False, False])
        self.assertEqual(decision["outcome"], "unresolved")
        self.assertEqual(decision["attempts"][0]["route"], "inspect_diagnostic_conflict")
        self.assertEqual(saved, b"modified")
        self.assertEqual(stages, ["repair", "review"])

    def test_single_owner_trial_keeps_independent_peers_but_drops_guessed_threshold(self):
        target = {"tool": "measure", "args": {}, "purpose": "target",
                  "select": "/observations/0/value", "expect": True}
        diagnostic = {**target, "purpose": "regression", "select": "/observations/1/value", "expect": {"min": 8}}
        before = [{"node": "motor", "property": "active", "value": False, "phase": 0, "physics_tick": 5},
                  {"node": "motor", "property": "rate", "value": 9, "phase": 0, "physics_tick": 5},
                  {"node": "other", "property": "active", "value": True, "phase": 0, "physics_tick": 5}]
        h = SimpleNamespace(check_authority=("behavior", "diagnostic"), frozen_checks=[target, diagnostic], guards={})
        guards, peers = owner_trial._protect(h, target, before, before[0])
        self.assertFalse(guards)
        self.assertEqual([g["check"]["select"] for g in peers], ["/observations/2/value"])
        h.check_authority = ("behavior", "hard")
        guards, _ = owner_trial._protect(h, target, before, before[0])
        self.assertEqual([g["check"] for g in guards], [diagnostic])


if __name__ == "__main__":
    unittest.main()
