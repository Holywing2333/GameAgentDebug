import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from gameplay_agent.benchmarks import finalize, prepare
from gameplay_agent_results import compare


def write_json(path, content):
    path.write_text(json.dumps(content), encoding="utf-8")


class BenchmarkTests(unittest.TestCase):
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
