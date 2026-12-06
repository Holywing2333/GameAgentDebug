import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from gameplay_agent.godot import GodotReplay, MARKER, PROBE, _spec


FIXTURE = Path(__file__).resolve().parent / "door" / "godot"
TRACE = {"scene": "res://world.tscn", "steps": [
    {"call": "take_key", "args": ["player"]}, {"call": "use_door", "args": ["player", "door_c"]},
    {"wait": 1}, {"observe": "is_open", "node": "door_c"}, {"observe": "player_has_key"},
]}


class GodotTests(unittest.TestCase):
    def test_validate_trace(self):
        for bad in ({"wait": 0}, {"observe": "x", "node": "../owner"}, {"call": "x", "args": [{}]},
                    {"action": "jump", "pressed": "true"}, {"observe": "x", "extra": 1}):
            with self.subTest(step=bad), self.assertRaises(ValueError):
                _spec({"scene": TRACE["scene"], "steps": [bad]})
        with self.assertRaises(ValueError):
            _spec({**TRACE, "scene": "res://../outsider.tscn"})
        self.assertEqual(_spec(TRACE)[0], "world.tscn")

    def test_docker_wiring_and_normalization(self):
        log = b'noise\n' + MARKER + b'{"observations":[{"value":false,"node":"door_c"}]}\n'
        with patch("gameplay_agent.godot._run_bounded", return_value=(0, log, False)) as run:
            output = GodotReplay("godot:local").run(SimpleNamespace(root=FIXTURE), TRACE, 800)
            self.assertEqual(output, '{"observations":[{"node":"door_c","value":false}]}')
            command, timeout = run.call_args.args
            name = run.call_args.kwargs["container"]
            for flag in ("--pull=never", "--network=none", "--read-only", "--cap-drop=ALL", name):
                self.assertIn(flag, command)
            self.assertIn(str(FIXTURE) + ":/candidate:ro", command)
            self.assertLessEqual(timeout, 120)
            self.assertNotIn("take_key", " ".join(command))

    def test_script_error_overrides_observation(self):
        log = MARKER + b'{"observations":[]}\nSCRIPT ERROR: failed'
        with patch("gameplay_agent.godot._run_bounded", return_value=(0, log, True)):
            with self.assertRaisesRegex(ValueError, "SCRIPT ERROR"):
                GodotReplay("godot:local").run(SimpleNamespace(root=FIXTURE), TRACE, 3)

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_GODOT"), "set GAMEPLAY_TEST_GODOT for the trusted native fixture")
    def test_trusted_fixture_with_real_godot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project = root / "project"
            shutil.copytree(FIXTURE, project)
            spec = root / "spec.json"
            spec.write_text(_spec(TRACE)[1], encoding="utf-8")
            cmd = [os.environ["GAMEPLAY_TEST_GODOT"], "--headless", "--fixed-fps", "60", "--path", str(project),
                   "--log-file", str(root / "godot.log"), "--script", str(PROBE.resolve()), "--", str(spec)]
            env = {**os.environ, "APPDATA": temp, "LOCALAPPDATA": temp, "XDG_DATA_HOME": temp,
                   "XDG_CONFIG_HOME": temp, "XDG_CACHE_HOME": temp}
            result = subprocess.run(cmd, capture_output=True, env=env, timeout=20)
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
            report = next(line for line in result.stdout.splitlines() if line.startswith(MARKER))
            observations = json.loads(report[len(MARKER):])["observations"]
            self.assertEqual([o["value"] for o in observations], [False, True])

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "set GAMEPLAY_TEST_LINUX_GODOT in Linux or WSL")
    def test_native_harness_probes_target_and_regression(self):
        from contextlib import redirect_stdout
        import io

        from gameplay_agent.ownership import Ownership
        from gameplay_agent.workspace import Workspace
        from run_gameplay_agent import main
        from test_gameplay_harness import action, report, scripted_gateway

        def trace(door):
            return {**TRACE, "steps": [
                {**step, "args": ["player", door]} if step.get("call") == "use_door" else
                {**step, "node": door} if step.get("node") == "door_c" else step
                for step in TRACE["steps"]]}

        def probe(door):
            return {"tool": "godot_replay", "args": trace(door), "select": "/observations/0/value"}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, run = root / "game", root / "run"
            shutil.copytree(FIXTURE, project)
            scene = project / "world.tscn"
            original = scene.read_text(encoding="utf-8")
            scene.write_text(original.replace('[node name="door_b"', 'opens_on_use = false\n\n[node name="door_b"'),
                             encoding="utf-8")
            prompt = root / "bug.txt"
            prompt.write_text("Player with key cannot open door A. Restore A. Door B opens and door C remains locked.",
                              encoding="utf-8")
            spec = {"path": "world.tscn", "object": "door_a", "property": "opens_on_use"}
            anchor = json.loads(Ownership().trace(Workspace(project), spec, 1))["declarations"][0]["anchor"]
            structural = {**action("read", path="world.tscn"), "purpose": "target", "expect": 'name="door_a"'}
            turns = iter([
                report(hypotheses=["instance override"], probes=[], checks=[structural]),
                action("godot_replay", **trace("door_a")),
                action("trace_property", **spec),
                report(hypotheses=["shared default", "instance override"],
                       probes=[{**probe("door_b"), "predictions": {"shared default": False, "instance override": True}}],
                       checks=[{**probe("door_a"), "purpose": "target", "expect": True},
                               {**probe("door_b"), "purpose": "regression", "expect": True},
                               {**probe("door_c"), "purpose": "regression", "expect": False}]),
                action("set_observed_value", path="world.tscn", anchor=anchor, value="true"),
                report(summary="Repaired the saved instance override"),
                report(summary="Verified target and both neighboring doors", revise=False),
            ])
            with scripted_gateway(turns) as (route, requests), redirect_stdout(io.StringIO()):
                code = main(["project", "--source", str(project), "--task-prompt", str(prompt), "--out", str(run),
                             "--godot-bin", os.environ["GAMEPLAY_TEST_LINUX_GODOT"], "--timeout", "240", *route])
            self.assertEqual(code, 0)
            audit = json.loads((run / "diagnosis_and_repair.json").read_text(encoding="utf-8"))
            self.assertEqual(audit["localization"]["remaining"], ["instance override"])
            self.assertEqual([r["matched"] for r in audit["before"]], [False, True, True])
            self.assertEqual([r["matched"] for r in audit["after"]], [True, True, True])
            self.assertIn("The target failure is still unmeasured", requests[1]["messages"][1]["content"])
            self.assertIn("with a small native replay", requests[1]["messages"][0]["content"])
            self.assertEqual(audit["diagnosis"]["runtime_observations"][0]["tool"], "godot_replay")
            receipt = json.loads((run / "experiment.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["verification"]["status"], "checks_passed")
            self.assertEqual(receipt["verification"]["restored_target_indices"], [0])
            self.assertEqual(scene.read_text(encoding="utf-8").count("opens_on_use = false"), 2)


if __name__ == "__main__":
    unittest.main()
