"""Exercise script diagnostics and replay-backed rollback without a model."""

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gameplay_agent import godot, reflection, replay_review
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.workspace import Workspace


ARGS = dict(scene="res://dial.tscn", steps=[{"input": ["turn"], "frames": 2}, {"observe": "value"}])
DIAGNOSTIC = (b"SCRIPT ERROR: Parse Error: Unexpected token\n"
              b"          at: GDScript::reload (res://dial.gd:3)\n")


class CandidateErrorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "project.godot").write_text(
            'config_version=5\n[input]\nturn={\n"deadzone":0.5,\n"events":[]\n}\n')
        (self.root / "dial.tscn").write_text(
            '[gd_scene load_steps=2 format=3]\n[ext_resource type="Script" path="res://dial.gd" id="1"]\n'
            '[node name="Dial" type="Node"]\nscript = ExtResource("1")\n')
        self.source = self.root / "dial.gd"
        self.original = "extends Node\nvar value := 0\n"
        self.source.write_text(self.original)
        self.workspace = Workspace(self.root)

    def test_diagnostic_survives_large_result_and_chunk_boundary(self):
        output = b"x"*8188 + b"\n" + DIAGNOSTIC + godot.MARKER
        command = [sys.executable, "-B", "-c",
                   f"import sys;sys.stdout.buffer.write({output!r}+b'x'*300000)"]
        outcome = godot._run_bounded(command, 10)
        self.assertEqual(outcome, (0, DIAGNOSTIC, True))
        with patch.object(godot, "_run_bounded", return_value=outcome):
            with self.assertRaisesRegex(ValueError, r"^Replay compilation failed: res://dial.gd:3\nSCRIPT ERROR"):
                godot.GodotReplay("local").run(self.workspace, ARGS, 30)

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "requires isolated Godot 4")
    def test_native_import_reports_project_script_and_line(self):
        runner = godot.GodotReplay(binary=Path(os.environ["GAMEPLAY_TEST_LINUX_GODOT"]))
        self.source.write_text(self.original + "func broken(:\n    pass\n")
        with self.assertRaisesRegex(ValueError, r"^Replay compilation failed: res://dial.gd:3"):
            runner.run(self.workspace, ARGS, 40)

    def exercise(self, *, error=DIAGNOSTIC, native=2, calibration=False):
        adapter = replay_review.InteractionReplay(godot.planned_interaction, godot.interaction_samples)
        mods = Modules()
        mods.tools["play"] = Tool("fixture", False, godot.GodotReplay("local").run,
                                  native=True, interaction=adapter)
        mods.replay_tools.add("play")
        h = Harness(SimpleNamespace(engine="test", prompt="Observe the dial", writable=lambda _: True),
                    self.workspace, None, mods, Limits(calls=6, revisions=1, native_calls=native),
                    self.root, review=False, reflection_policy="interaction-review", guided_repair=True)
        h.check_authority = ()
        spec = {"tool": "play", "args": ARGS}
        reply = json.dumps(dict(input_events=[dict(step=0, physics_tick=0, actions=["turn"])],
                                observations=[dict(node=".", property="value", step=1, physics_tick=2, value=0)]))
        h.baseline_readbacks[1] = replay_review.Readback.from_result(
            1, spec, reply, interaction=adapter, calibration=calibration)
        self.assertTrue(h.baseline_readbacks[1].input_samples)
        h.observation_id = 1
        contexts = []

        def stage(name, context, allowance, **kwargs):
            contexts.append(context)
            self.assertEqual(self.source.read_text(), self.original)
            new = "broken" if len(contexts) == 1 else "1"
            change = dict(tool="edit", args=dict(path="dial.gd", old="0", new=new))
            self.assertTrue(h.observe(change, writable=True)[0])
            return {"summary": "attempt"}

        h.stage = stage
        reproduction = {"observed_interaction": {"readback": {"observation_id": 1}}}
        state = {"diagnosis": {"checks": [], "reproduction": reproduction}, "before": []}
        with patch.object(godot, "_run_bounded", side_effect=[
                (1, error, True), (0, godot.MARKER + reply.encode(), False)]):
            reflection.repair(h, state)
        return state["reflection"], contexts, h.native_calls

    def test_new_compiler_error_restores_then_remeasures_alternative(self):
        report, contexts, calls = self.exercise()
        first, second = report["attempts"]
        self.assertEqual(first["route"], "restore_compile_failure")
        self.assertTrue(first["rolled_back"])
        failure = contexts[1]["reflection_subgoal"]["rejected_replay"]
        self.assertIn("dial.gd:3", failure["reason"])
        self.assertEqual(failure["baseline_event"], 1)
        self.assertEqual((calls, report["selected_revision"]), (2, 1))
        self.assertFalse(second["rolled_back"])
        self.assertIn("value := 1", self.source.read_text())

    def test_no_unfunded_retry_after_rollback(self):
        report, contexts, calls = self.exercise(native=1)
        self.assertEqual((len(contexts), calls), (1, 1))
        self.assertIsNone(report["selected_revision"])
        self.assertEqual(self.source.read_text(), self.original)

    def test_runtime_error_does_not_veto(self):
        report, _, calls = self.exercise(error=b"SCRIPT ERROR: Invalid operand\n")
        self.assertFalse(report["attempts"][0]["rolled_back"])
        self.assertEqual(calls, 1)

    def test_calibration_cannot_authorize_a_rollback(self):
        report, _, calls = self.exercise(calibration=True)
        self.assertFalse(report["attempts"][0]["rolled_back"])
        self.assertEqual(calls, 0)
