"""Synthetic records only. No models, engines or benchmark jobs."""
from collections import Counter
import itertools
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gameplay_ablation import ARMS, PLAN, schedule, summarize, verdict, effort
from gameplay_agent_results import digest


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.report = self.root / "report.json"
        self.report.write_text(json.dumps({
            "task_id": "door", "layers": {"L1": {"status": "pass"}, "L2": {"status": "pass"}},
            "overall": "pass", "submission_sha": "0" * 64, "substrate_revision": "fixture",
            "substrate_source": "git-head", "ue_version": "test",
        }), encoding="utf-8")

    def row(self, arm="A", r=1, env="Env4", **overrides):
        sample = dict(environment=env, arm=arm, round=r, trial_id=f"{env}/{arm}/{r}",
                      status="model_failed", reason="invalid patch", protocol=PLAN["protocol"],
                      model=PLAN["model"], seal_sha256="e"*64, generation_seconds=1200,
                      candidate="0"*64, task="door" if env == "Env4" else env,
                      report=self.report.name, report_sha256=digest(self.report))
        return {**sample, **overrides}

    def test_plan_and_positions(self):
        slots = list(schedule())
        self.assertEqual(len(slots), 90)
        self.assertEqual({s[1] for s in slots[:30]}, set(PLAN["priority"]))
        self.assertEqual(len(set((s[1], s[3], s[5]) for s in slots)), 90)
        self.assertEqual(Counter((s[4], s[5]) for s in slots),
                         Counter({(p, a): 10 for p, a in itertools.product((1, 2, 3), ARMS)}))
        self.assertEqual(PLAN["groups"]["C"]["native_calls"], 0)
        for name in ("native_calls", "model_calls"):
            self.assertEqual(PLAN["groups"]["A"][name], PLAN["groups"]["B"][name])

    def test_matched_blocks_and_no_fabricated_zeros(self):
        rows = [self.row(a, r, status="scored" if a == "A" else "model_failed")
                for r in range(1, 6) for a in ARMS]
        partial = summarize(rows[:-1], self.root)
        self.assertEqual(partial["environments"]["Env4"]["paired_rounds"], [1, 2, 3, 4])
        self.assertIsNone(partial["environments"]["Env4"]["groups"]["A"]["RSR_percent"])
        full = summarize(rows, self.root)
        a, b, c = full["environments"]["Env4"]["groups"].values()
        self.assertEqual([x["RSR_percent"] for x in (a, b, c)], [100, 0, 0])
        self.assertIsNone(full["macro_RSR_percent"]["A"])
        self.assertIsNone(c["AS"])
        self.assertIsNone(a["AE"])
        rows[0]["status"] = "infrastructure"
        self.assertEqual(summarize(rows, self.root)["environments"]["Env4"]["paired_rounds"], [2, 3, 4, 5])

    def test_swe_boolean_only_and_ue_deadline(self):
        self.assertFalse(verdict(self.row(status="scored", generation_seconds=1201), self.root))
        with self.assertRaises(ValueError):
            verdict(self.row(status="scored", candidate="another"), self.root)
        record = self.row(env="Env1", status="scored")
        data = {"valid_score": True, "identity": {"mode": "bugfix", "case_id": "Env1"},
                "metrics": {"official_report_total_100": 100}}
        with patch("gameplay_ablation.read_official", return_value=({"submission": record["candidate"]}, data, {})):
            self.assertIsNone(verdict(record, self.root))
            data["metrics"]["resolved"] = False
            self.assertFalse(verdict(record, self.root))
            data["metrics"]["resolved"] = True
            self.assertTrue(verdict(record, self.root))

    def test_guard_against_duplicates_drift_and_changed_report(self):
        for extra in (self.row(), self.row("B", seal_sha256="a"*64),
                      self.row("C", trial_id="Env4/A/1"), self.row("B", model="other"),
                      self.row("B", task="different"), self.row("C", status="scored", report_sha256="wrong")):
            with self.assertRaises(ValueError):
                summarize([self.row(), extra], self.root)

    def test_counters_including_failed_calls_and_excluding_diagnosis(self):
        events = [dict(eid=1, kind="tool_call"), dict(eid=2, kind="attempt_start", revision=0),
                  dict(eid=3, kind="tool_start"), dict(eid=4, kind="tool_call", attempt=0, ok=False),
                  dict(eid=5, kind="attempt_start", revision=1),
                  dict(eid=6, kind="tool_call", attempt=1), dict(eid=7, kind="tool_call", attempt=1)]
        self.assertEqual(effort(events), (2, 3))
        with self.assertRaises(ValueError):
            effort(events[1:])
        path = self.root / "events.jsonl"
        path.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
        rows = [self.row(arm, trace_complete=True, events=path.name, events_sha256=digest(path)) for arm in ARMS]
        summary = summarize(rows, self.root)["environments"]["Env4"]["groups"]
        self.assertEqual((summary["A"]["AE"], summary["A"]["AS"]), (2, 1.5))
        self.assertIsNone(summary["C"]["AE"])
        self.assertIsNone(summary["C"]["AS"])

    def test_macro_requires_every_slot(self):
        rows = [self.row(arm, r, env) for _, env, _, r, _, arm, _ in schedule()]
        self.assertEqual(summarize(rows, self.root)["macro_RSR_percent"], dict.fromkeys(ARMS, 0))
        self.assertIsNone(summarize(rows[1:], self.root)["macro_RSR_percent"]["A"])


if __name__ == "__main__":
    unittest.main()
