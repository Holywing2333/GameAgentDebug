"""Check that aligned trials promote one declaration and protect its peer observations."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent.evidence_graph import EvidenceGraph
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.owner_trial import DESCRIPTION, verify_owner_edit
from gameplay_agent.ownership import Ownership
from gameplay_agent.reflection import repair
from gameplay_agent.workspace import Workspace
from test_gameplay_evidence_graph import CHECKS, faulty_door, replay_output
from test_gameplay_harness import action


class OwnerTrialTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.root = Path(temp)
        self.project = faulty_door(self.root)
        self.ws = Workspace(self.project)
        self.owner = Ownership()
        modules = Modules()
        self.owner.register(modules)
        modules.tools["godot_replay"] = Tool("Test replay", False, self.replay, native=True)
        modules.replay_tools.add("godot_replay")
        modules.tools["verify_owner_edit"] = Tool(DESCRIPTION, True, verify_owner_edit,
                                                  single_destination=True, contextual=True)
        modules.graph = EvidenceGraph(modules.graph_extractors)
        self.harness = Harness(SimpleNamespace(writable=lambda _: True), self.ws, None, modules,
                               Limits(revisions=0), self.root, review=False)
        self.harness.frozen_checks = (CHECKS[0],)
        self.jitter = False

    def replay(self, workspace, _args, _timeout):
        def enabled(node):
            data = json.loads(Ownership().trace(workspace, {"path": "world.tscn", "object": node,
                                                            "property": "opens_on_use"}, 0))
            return data["declarations"][0]["value"] == "true"

        values = [enabled(node) for node in ("door_a", "door_b", "door_c")]
        output = json.loads(replay_output([*values, *values]))
        for row in output["observations"]:
            row["physics_tick"] = 2 if self.jitter and values[0] else 1
        return json.dumps(output)

    def trial(self, owner_index, value):
        observed = json.loads(self.owner.trace(self.ws, {"path": "world.tscn", "object": "door_a",
                                                          "property": "opens_on_use"}, 0))
        declaration = observed["declarations"][owner_index]
        path = declaration["path"]
        edit = action("set_observed_value", path=path, anchor=declaration["anchor"], value=value)
        ok, output = self.harness.observe(action("verify_owner_edit", path=path, check_index=0, change=edit), writable=True)
        self.assertTrue(ok, output)
        return json.loads(output)

    def test_promotes_instance_and_rechecks_derived_peers_with_one_shared_read(self):
        self.assertFalse(self.harness.check([CHECKS[0]])[0]["matched"])
        trial = self.trial(0, "true")
        self.assertEqual((trial["status"], trial["derived_regressions"]), ("verified", 2))
        self.assertEqual(trial["impact"]["predicted_affected"], ["door_a"])
        self.assertTrue(self.harness.check([CHECKS[0]])[0]["matched"])
        self.assertEqual([row["matched"] for row in self.harness.guard_results], [True, True])
        self.assertEqual(self.harness.native_calls, 4)
        self.assertNotIn("false", (self.project / "world.tscn").read_text().split('name="door_b"')[0])

    def test_shadowed_shared_trial_and_misaligned_trial_are_not_promoted(self):
        before = (self.project / "gate.tscn").read_bytes()
        trial = self.trial(1, "false")
        self.assertEqual(trial["status"], "rejected")
        self.assertEqual(trial["impact"]["predicted_affected"], ["door_b"])
        self.assertEqual(trial["impact"]["shadowed"], ["door_a", "door_c"])
        self.assertEqual((self.project / "gate.tscn").read_bytes(), before)
        self.jitter = True
        self.assertEqual(self.trial(0, "true")["status"], "inconclusive")
        self.assertFalse(self.harness.guards)
        self.assertFalse(self.harness.check([CHECKS[0]])[0]["matched"])

    def test_short_budget_does_not_start_half_of_a_trial(self):
        trace = json.loads(self.owner.trace(self.ws, {"path": "world.tscn", "object": "door_a",
                                                       "property": "opens_on_use"}, 0))
        edit = action("set_observed_value", path="world.tscn", anchor=trace["declarations"][0]["anchor"], value="true")
        self.harness.limits.native_calls = 1
        spec = action("verify_owner_edit", path="world.tscn", check_index=0, change=edit)
        ok, output = self.harness.observe(spec, writable=True)
        self.assertFalse(ok)
        self.assertIn("both sides", output)
        self.assertEqual(self.harness.native_calls, 0)

    def test_derived_regression_rolls_back_candidate_even_with_no_original_passing_check(self):
        original = (self.project / "world.tscn").read_bytes()
        plan = {"checks": [CHECKS[0]], "probes": []}
        before = self.harness.check(plan["checks"])

        def stage(*_, **_options):
            self.assertTrue(self.trial(0, "true")["applied"])
            # A later ordinary edit damages a sibling that was only observed,
            # so only the adopted regression guard detects the damage.
            scene = (self.project / "world.tscn").read_text()
            node = '[node name="door_c" parent="." instance=ExtResource("2_gate")]'
            change = action("edit", path="world.tscn", old=node + "\nopens_on_use = false",
                            new=node + "\nopens_on_use = true")
            ok, result = self.harness.observe(change, writable=True)
            self.assertTrue(ok, (scene, result))
            return {"summary": "Introduced a neighboring regression"}

        self.harness.stage = stage
        after = repair(self.harness, {"diagnosis": plan, "before": before})
        attempt = after["reflection"]["attempts"][0]
        self.assertEqual(attempt["route"], "restore_affected_instances")
        self.assertTrue(attempt["rolled_back"])
        self.assertFalse(self.harness.guards)
        self.assertEqual((self.project / "world.tscn").read_bytes(), original)
