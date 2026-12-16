import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from gameplay_agent.benchmarks import finalize, prepare
from gameplay_agent.blueprint_plan import check_readback
from gameplay_agent_results import compare


def write_json(path, content):
    path.write_text(json.dumps(content), encoding="utf-8")


class BenchmarkTests(unittest.TestCase):
    def test_readback_requires_additions_and_removals_in_the_selected_graph(self):
        def graph(name, targets):
            pin = {"name": "then", "direction": "out",
                   "links": [{"node": target, "pin": "in"} for target in targets]}
            return {"name": name, "nodes": [{"id": "Start", "pins": [pin]}]}
        receipt = {"graph": "Flow", "added": [["Start", "then", "Next", "in"]],
                   "removed": [["Start", "then", "Prev", "in"]]}
        self.assertTrue(check_readback({"graphs": [graph("Flow", ["Next"])]}, receipt))
        self.assertFalse(check_readback({"graphs": [graph("Flow", ["Prev", "Next"])]}, receipt))
        self.assertFalse(check_readback({"graphs": [graph("Other", ["Next"])]}, receipt))

    def test_long_bugfix_contract_keeps_public_progression_and_acceptance(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            package = root / "package"
            visible = package / "visible"
            visible.mkdir(parents=True)
            write_json(package / "manifest.json", {"game_id": "room", "mode": "bugfix", "target_engine": "godot"})
            (package / "private-reference.md").write_text("evaluator-only sequence", encoding="utf-8")
            (visible / "PROMPT.md").write_text("Repair the lift.", encoding="utf-8")
            (visible / "BUG_REPORT.md").write_text("Lift stops after the first ride.", encoding="utf-8")
            (visible / "GAMEPLAY_REQUIREMENTS.md").write_text(
                "# Lift requirements\n\n## Device catalog\n" + "Unrelated catalog entry.\n" * 260
                + "```md\n## Acceptance\nFenced sample must not become a requirement.\n```\n"
                + "## Progression\nReach the second room by riding the lift.\n"
                + "## Acceptance\nClear both rooms with ordinary controls.\n", encoding="utf-8",
            )
            task = prepare("swe-game", package, root / "run")
            self.assertEqual(task.reported_symptom, "Lift stops after the first ride.")
            self.assertIn("Reach the second room by riding the lift.", task.prompt)
            self.assertIn("Clear both rooms with ordinary controls.", task.prompt)
            self.assertIn("[Lines 268", task.prompt)
            self.assertEqual(task.progression, ({"document": "GAMEPLAY_REQUIREMENTS.md",
                                                 "heading": "Progression", "line": 268},))
            self.assertNotIn("Fenced sample must not become a requirement.", task.prompt)
            self.assertNotIn("evaluator-only sequence", task.prompt)

    def test_roblox_zip_with_declared_sidecar(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "sample"
            (source / "input/starter").mkdir(parents=True)
            (source / "input/prompt.md").write_text("Build the gameplay.", encoding="utf-8")
            (source / "private").mkdir()
            write_json(source / "sample.json", {
                "sample_id": "test", "sample_version": "1", "engine": {"name": "Roblox Studio"},
                "input": {"path": "input", "prompt": "input/prompt.md", "starter_project": "input/starter"},
                "submission": {"type": "complete_project", "required": ["project/default.project.json", "Native.rbxlx"]},
            })
            task = prepare("cegame-bench", source, root / "run")
            self.assertIn("Required native Place filename: Native.rbxlx", task.prompt)
            self.assertFalse((task.workspace / "private").exists())
            with ZipFile(task.workspace / "submission.zip", "w") as archive:
                archive.writestr("project/default.project.json", "{}")
            place = task.workspace / "Native.rbxlx"
            place.write_text("<roblox/>", encoding="utf-8")
            result = finalize(task)
            self.assertEqual(result.parent, Path(task.metadata["candidate_bundle"]))
            self.assertEqual((result.parent / place.name).read_bytes(), place.read_bytes())
            with ZipFile(result) as archive:
                self.assertEqual(archive.namelist(), ["project/default.project.json"])

    def test_pair_keeps_zero_and_refuses_a_different_bug_case(self):
        with TemporaryDirectory() as temp:
            run = Path(temp)
            candidate = str(run / "submission")
            write_json(run / "experiment.json", {
                "benchmark": "swe-game", "status": "submitted", "task": "brake-a", "candidate": candidate,
                "task_metadata": {"game": "cart", "mode": "bugfix", "case_id": "brake-a"},
            })
            card = {"registry_version": "2026-09-15.mode4-redesign1",
                    "difficulty_evidence": {"case_id": "brake-a"},
                    "weighted_total": {"status": "complete", "score": 0}}
            report = {"game_id": "cart", "mode": "bugfix", "submission": candidate, "scorecard": card}
            current, baseline = run / "report.json", run / "baseline.json"
            write_json(current, report)
            write_json(baseline, report)
            self.assertEqual(compare(run, current, baseline)["deltas"], {"total_100": 0})
            card["weighted_total"]["status"] = "incomplete"
            write_json(baseline, report)
            self.assertEqual(compare(run, current, baseline)["deltas"], {})
            card["difficulty_evidence"]["case_id"] = "brake-b"
            write_json(baseline, report)
            with self.assertRaisesRegex(ValueError, "different tasks"):
                compare(run, current, baseline)
