"""Run the project-facing entry, with checks authored outside model outputs."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from gameplay_agent.project import prepare_project
from test_gameplay_harness import action, report, scripted_gateway


ENTRY = Path(__file__).resolve().parents[1] / "gameagentdebug.py"


class ProjectTests(unittest.TestCase):
    def test_project_cli_keeps_developer_checks_and_reports_actual_changes(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "game"
            source.mkdir()
            (source / "Binaries").mkdir()
            (source / "Binaries/data.bin").write_bytes(b"used by this game")
            (source / "level/.git").mkdir(parents=True)
            (source / "level/.git/config").write_text("ignored", encoding="utf-8")
            rules = source / "rules.txt"
            rules.write_text("door_A=closed\ndoor_B=open\n", encoding="utf-8")
            prompt = root / "bug.md"
            prompt.write_text("Open door A without closing door B.", encoding="utf-8")
            run = root / "repair"
            plugin = root / "state_probe.py"
            plugin.write_text(
                """import json
from gameplay_agent.harness import Tool

def read_state(workspace, args, timeout):
    values = dict(row.split("=", 1) for row in workspace.path("rules.txt").read_text(encoding="utf-8").splitlines())
    observed = {key: values[key] for key in args["keys"]}
    args["keys"].clear()
    return json.dumps(observed)

def register(modules):
    modules.tools["read_state"] = Tool("Read the door state from the fixture", False, read_state)
""", encoding="utf-8")
            read = action("read_state", keys=["door_A", "door_B"])
            checks = [{**read, "purpose": "target", "select": "/door_A", "expect": "open"},
                      {**read, "purpose": "regression", "select": "/door_B", "expect": "open"}]
            check_file = root / "checks.json"
            check_file.write_text(json.dumps(checks), encoding="utf-8")
            turns = [
                report(hypotheses=["local door state"], probes=[], checks=[{**checks[0], "expect": "closed"}]),
                action("edit", path="rules.txt", old="door_A=closed", new="door_A=open"),
                report(summary="Updated the state", changed_paths=["made-up.txt"]),
                report(revise=False),
            ]
            with scripted_gateway(turns) as (route, requests):
                result = subprocess.run([sys.executable, "-B", str(ENTRY), "--source", str(source), "--out", str(run),
                                         "--task-prompt", str(prompt), "--checks", str(check_file),
                                         "--plugin", str(plugin), *route], capture_output=True, text=True, timeout=25)
            self.assertEqual(result.returncode, 0, result.stderr)
            audit = json.loads((run / "diagnosis_and_repair.json").read_text(encoding="utf-8"))
            self.assertEqual(audit["diagnosis"]["checks"], checks)
            self.assertEqual(audit["diagnosis"]["developer_check_count"], 2)
            self.assertEqual([row["matched"] for row in audit["before"]], [False, True])
            self.assertEqual([row["matched"] for row in audit["after"]], [True, True])
            first, _ = json.JSONDecoder().raw_decode(requests[0]["messages"][1]["content"])
            self.assertEqual(first["handoff"]["developer_checks"], checks)
            receipt = json.loads((run / "experiment.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["verification"]["status"], "checks_passed")
            self.assertEqual(receipt["limits"]["seconds"], 1200)
            changed = json.loads((run / "changes.json").read_text(encoding="utf-8"))["files"]
            self.assertEqual([(row["path"], row["change"]) for row in changed], [("rules.txt", "modified")])
            self.assertIn("door_A=closed", rules.read_text(encoding="utf-8"))
            candidate = Path(receipt["candidate"])
            self.assertTrue((candidate / "Binaries/data.bin").is_file())
            self.assertFalse((candidate / "level/.git").exists())

    def test_unreal_caches_are_filtered_only_at_the_project_root(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            game = root / "game"
            (game / "Binaries").mkdir(parents=True)
            (game / "Content/Library").mkdir(parents=True)
            (game / "MyGame.uproject").write_text("{}", encoding="utf-8")
            (game / "Binaries/cache.dll").write_bytes(b"generated")
            (game / "Content/Library/item.bin").write_bytes(b"asset")
            prompt = root / "bug.txt"
            prompt.write_text("Reproduce and repair.", encoding="utf-8")
            task = prepare_project(game, root / "run", prompt)
            self.assertEqual(task.engine, "unreal")
            self.assertFalse((task.workspace / "Binaries").exists())
            self.assertTrue((task.workspace / "Content/Library/item.bin").is_file())
