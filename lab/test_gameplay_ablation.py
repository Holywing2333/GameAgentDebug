"""Synthetic records only. No models, engines or benchmark jobs."""
from collections import Counter
import itertools
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gameplay_ablation import ARMS, PLAN, GRAPH_PLAN, LEGACY_GRAPH_PLAN, schedule, summarize, verdict, effort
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

    def test_graph_study_rotates_only_new_runs(self):
        keep = GRAPH_PLAN["order"][:4]
        plain = list(schedule(GRAPH_PLAN))
        self.assertEqual(len(plain), 120)
        self.assertTrue(all(1 <= s[4] <= 4 for s in plain))
        slots = list(schedule(GRAPH_PLAN, keep))
        self.assertEqual(len({(s[1], s[3], s[5]) for s in slots}), 120)
        self.assertEqual([s[1] for s in slots[::20]], [f"Env{i}" for i in range(1, 7)])
        self.assertEqual(sum(s[4] == 0 for s in slots), 20)
        for _, env, _, r, pos, arm, _ in slots:
            self.assertEqual(pos == 0, env in keep and arm == "D")
        self.assertEqual(GRAPH_PLAN["groups"]["C"],
                         dict(GRAPH_PLAN["groups"]["A"], mode="no_graph", evidence_graph=False))
        for plan, retained in ((GRAPH_PLAN, ["Env7"]), (PLAN, keep)):
            with self.assertRaises(ValueError):
                list(schedule(plan, retained))

    def test_api_and_ablation_follow_mode_across_protocols(self):
        for plan, api, graph_off in ((GRAPH_PLAN, "D", "C"), (LEGACY_GRAPH_PLAN, "C", "D")):
            keep = plan["order"]
            slots = list(schedule(plan, keep))
            self.assertEqual(Counter((a, m) for _, _, _, _, i, a, m in slots if not i),
                             Counter({(api, "api"): 30}))
            self.assertEqual(plan["groups"][graph_off]["mode"], "no_graph")
            rows = [self.row(a, r, e, protocol=p, mode=m, position=i, retained=i == 0)
                    for p, e, _, r, i, a, m in slots]
            groups = summarize(rows, self.root, plan, keep)["environments"]["Env2"]["groups"]
            self.assertIsNone(groups[api]["traces"])
            self.assertEqual(groups[graph_off]["traces"], 0)
            other = LEGACY_GRAPH_PLAN if plan is GRAPH_PLAN else GRAPH_PLAN
            with self.assertRaises(ValueError):
                summarize(rows, self.root, other, keep)

    def test_four_arm_pairing_and_provenance(self):
        keep = ["Env1"]
        rows = [self.row(a, r, e, protocol=p, mode=m, position=i, retained=i == 0)
                for p, e, _, r, i, a, m in schedule(GRAPH_PLAN, keep)]
        out = summarize(rows, self.root, GRAPH_PLAN, keep)
        self.assertEqual(out["macro_RSR_percent"], dict.fromkeys("ABCD", 0))
        partial = summarize([row for row in rows if row["arm"] != "D"], self.root, GRAPH_PLAN, keep)
        self.assertEqual(partial["environments"]["Env1"]["paired_rounds"], [])
        self.assertIsNone(partial["macro_RSR_percent"]["A"])
        ablation = next(row for row in rows if row["arm"] == "C")
        for updates in (dict(position=0), dict(retained=True), dict(mode="gameplay"),
                        dict(queries=1), dict(transfers=1)):
            with self.assertRaises(ValueError):
                summarize([dict(ablation, **updates)], self.root, GRAPH_PLAN, keep)
        with self.assertRaises(ValueError):
            summarize(rows, self.root, GRAPH_PLAN)
        with self.assertRaises(ValueError):
            summarize(rows, self.root)
        for event in (dict(kind="role_evidence"), dict(kind="tool_call", tool="query_evidence", ok=True)):
            with self.assertRaises(ValueError):
                effort([dict(event, eid=1)], graph_disabled=True)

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
