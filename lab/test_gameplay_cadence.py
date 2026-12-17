"""Synthetic observations with no game-specific assets or solution data."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent.contact_margin import measured_margin, peer_timing
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.objectives import choose
from gameplay_agent.scene_trials import _bounded_wait, _interaction_options
from gameplay_agent.workspace import Workspace


def support(scene, step, axis="x"):
    return {"path": scene, "node": "lift", "script": "motion", "ticks_per_second": 20,
            "deck": {"half": [1, .2, 1]}, "axis": "global_position." + axis,
            "tick_value": [[i * step, x] for i, x in enumerate([0, 2, 4, 2, 0])]}


class TimingTests(unittest.TestCase):
    def setUp(self):
        self.actor = support("a", 8)
        self.peers = [support("b", 10, "z"), support("c", 12)]
        self.model = {"grid": [7, 8, 9], "original_ticks": 4, "half_width": 1}
        self.lead = {"path": "a", "object": "lift", "measured": 4,
                     "margin_option": {}, "rate_match": {"control_id": 1},
                     "supported_controls": [{"control_id": 1, "value": 8},
                                            {"control_id": 2, "value": 10, "margin_model": self.model}]}

    def test_shortest_grid_wait_meeting_scene_median_requires_observed_gain(self):
        original = deepcopy(self.lead)
        lead = _bounded_wait(self.lead, [self.actor, *self.peers, self.peers[0]])
        self.assertEqual(self.lead, original)
        options = _interaction_options(lead)
        self.assertEqual(choose(options, "travel_speed"), 1)
        self.assertEqual(choose(options, "landing_tolerance"), 3)
        self.assertIsNone(choose(options, "landing_tolerance", 5))
        choice = lead["supported_controls"][-1]
        self.assertEqual(choice["value"], 6)
        model = choice["margin_model"]
        self.assertEqual(model["target_ticks"], 5.5)
        self.assertIsNone(measured_margin(self.actor, support("a", 10), model))
        self.assertEqual(measured_margin(self.actor, support("a", 12), model), [4, 6])

    def test_require_independent_compatible_dynamic_measurements(self):
        for bad in [support("b", 12), support("a", 12), support("c", 12, "y"),
                    {**self.peers[1], "script": "other"}, {**self.peers[1], "ticks_per_second": 60},
                    {**self.peers[1], "deck": {"half": [2, .2, 1]}},
                    {**self.peers[1], "tick_value": [[i, i] for i in range(10)]},
                    support("c", 0), support("c", float("nan")), support("c", 6)]:
            self.assertIs(_bounded_wait(self.lead, [self.actor, self.peers[0], bad]), self.lead)
        for grid in [[7, 8, 11], [7, 7.01, 7.02], [4.1, 4.2, 4.3]]:
            self.assertIsNone(peer_timing(self.actor, self.peers, {**self.model, "grid": grid}, 4))

    def test_reuse_matching_control_without_duplicate_choices(self):
        lead = _bounded_wait(self.lead, [self.actor, support("b", 16), support("c", 16)])
        self.assertEqual(len(lead["supported_controls"]), 2)
        self.assertEqual(choose(_interaction_options(lead), "landing_tolerance"), 1)

    def test_check_preflight_respects_scope_and_creation(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        task = SimpleNamespace(writable=lambda path: path == "new.txt")
        h = Harness(task, Workspace(root), None, Modules(), Limits(), root, guided_repair=True)
        spec = {"tool": "read", "args": {"path": "absent.txt"}, "purpose": "target", "expect": "text"}
        self.assertIn("absent", h._preflight_checks([spec])[0]["reason"])
        create = {**spec, "args": {"path": "new.txt"}}
        self.assertFalse(h._preflight_checks([create]))
        self.assertTrue(h._preflight_checks([{**create, "purpose": "regression"}]))
        self.assertTrue(h._preflight_checks([{**spec, "tool": "edit"}]))
        h.guided_repair = False
        self.assertFalse(h._preflight_checks([spec]))

    def test_structural_baseline_is_charged_and_revision_checked(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        cache = []
        def read(workspace, args, timeout):
            cache.append(args["path"])
            return '{"open":false}'
        modules = Modules()
        modules.tools["graph"] = Tool("query", False, read, native=True, require_target_selector=True,
                                      requires_engine=lambda ws, args: not cache,
                                      validate_check=lambda ws, check: check["expect"] is False if cache else None)
        spec = {"tool": "graph", "args": {"path": "asset"}, "purpose": "target",
                "select": "/open", "expect": False}
        h = Harness(None, Workspace(root), None, modules, Limits(native_calls=3), root, guided_repair=True)
        h._sample_structural_target([spec])
        self.assertEqual(h.native_calls, 1)
        self.assertIn("already passes", h._preflight_checks([spec])[0]["reason"])
        self.assertFalse(h._preflight_checks([{**spec, "expect": True}]))
        cache.clear()
        h._sample_structural_target([spec])
        self.assertEqual(h.native_calls, 1)
        self.assertFalse(h._preflight_checks([spec]))

    def test_scene_reserve_distinguishes_observed_input_from_discovery(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        task = SimpleNamespace(engine="sample", progression=("chapter",))
        h = Harness(task, Workspace(root), None, Modules(), Limits(native_calls=12), root,
                    reflection_policy="interaction-review", guided_repair=True)
        h.interactions = {"play": SimpleNamespace(contrast_scenes=True, trial_contrasts=True,
                                                   context=lambda ws: {}, related_scenes=lambda *_: ["B", "C"])}
        spec = {"tool": "play", "args": {"scene": "A"}}
        h.native_calls = 3
        reading = SimpleNamespace(spec=spec, input_samples={1}, calibration=True)
        h.baseline_readbacks[1] = reading
        self.assertFalse(h._reserve_scene_probe("reproduce", spec))
        reading.calibration = False
        self.assertTrue(h._reserve_scene_probe("reproduce", spec))
        h.native_calls = 2
        self.assertFalse(h._reserve_scene_probe("reproduce", spec))
        self.assertTrue(h._reserve_scene_probe("reproduce", spec, extra=1))
        h.native_calls = 3
        h.guided_repair = False
        self.assertFalse(h._reserve_scene_probe("reproduce", spec))
        h.guided_repair = True
        reading.input_samples = set()
        self.assertFalse(h._reserve_scene_probe("reproduce", spec))
        h.native_calls = 4
        self.assertTrue(h._reserve_scene_probe("reproduce", spec))
