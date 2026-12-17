"""Offline checks for reversible projection of repair and review handoffs."""

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent.harness import Harness, Limits, Modules, encode
from gameplay_agent.providers import Reply
from gameplay_agent.replay_review import compact_handoff, index_baseline
from gameplay_agent.workspace import Workspace


def handoff():
    scenes = ["dock", "river", "port", "lock", "canal", "shore"] + [f"basin-{i}" for i in range(20)]
    controls = ["drive", "dock"]
    context = {"main_scene": "dock", "declared_input_actions": controls, "scenes": scenes,
               "scene_resources": {name: [name + "/data", name + "/rules"] for name in scenes},
               "public_interface": {"levels": ["river", "port"]}, "project_ticks_per_second": 50}
    replay = {"tool": "play", "args": {"scene": "river", "steps": [{"input": ["drive"], "frames": 7},
                                                                 {"observe": "speed"}]}}
    reading = {"observation_id": 8, "tool": "play", "input_actions": controls, "scene_methods": ["x" * 500],
               "input_sample_count": 1, "scene_events": [{"scene": "port", "physics_tick": 5}],
               "replay_timing": {"physics_ticks": 7}, "body_motion": {"before": {}, "after": {}},
               "samples": [{"sample": 12, "after_input": True, "property": "speed", "value": 0}]}
    reproduction = {"observed_interaction": {"replay": replay, "readback": reading}, "gap": "no_bound_target",
                    "input_context": {"play": context, "other": {"scenes": ["elsewhere"]}}}
    rows = [{"observation_id": i, "tool": "play", "location": {"scene": "river"}, "excerpt": "a" * 700}
            for i in (7, 8)]
    plan = {"reproduction": reproduction, "runtime_observations": rows,
            "recorded_replays": [dict(reading, observation_id=7), reading],
            "checks": [{"tool": "play", "args": {"scene": "canal"}, "select": "/observations/1/value"}],
            "progression_audit": {"scene_candidates": {"play": {"related_unmeasured": ["lock"],
                                                                 "contrast_scope": ["shore"]}}}}
    return {"diagnosis": plan, "before": [{"matched": False}], "reflection_subgoal": {"focus": []}}


class ContextTests(unittest.TestCase):
    def test_projection_preserves_checks_routes_branches_and_exact_measurements(self):
        original = handoff()
        before = deepcopy(original)
        projected, archive = index_baseline(original)
        result = compact_handoff(projected, archive=archive)
        self.assertEqual(before, original)
        self.assertEqual(compact_handoff(result, archive=archive), result)
        self.assertLess(len(encode(result)), len(encode(original)) - 1800)
        plan = result["diagnosis"]
        previous = before["diagnosis"]["reproduction"]
        current = plan["reproduction"]
        self.assertEqual(plan["checks"], original["diagnosis"]["checks"])
        self.assertEqual(result["before"], original["before"])
        self.assertEqual(current["gap"], previous["gap"])
        self.assertEqual(current["observed_interaction"]["replay"], previous["observed_interaction"]["replay"])
        old = previous["observed_interaction"]["readback"]
        now = current["observed_interaction"]["readback"]
        for key in ("samples", "input_sample_count", "body_motion", "replay_timing", "scene_events"):
            self.assertEqual(now[key], old[key])
        self.assertTrue(now["archived"])
        self.assertEqual([r["observation_id"] for r in plan["recorded_replays"]], [7])
        self.assertEqual([r["observation_id"] for r in plan["runtime_observations"]], [7])
        self.assertEqual(current["input_context"]["other"], previous["input_context"]["other"])
        context = current["input_context"]["play"]
        self.assertEqual(context["full_catalog_observation_id"], 8)
        self.assertEqual(context["scenes"], ["dock", "river", "port", "lock", "canal", "shore"])
        self.assertEqual(set(context["scene_resources"]), set(context["scenes"]))
        self.assertEqual(context["declared_input_actions"], old["input_actions"])
        self.assertEqual(archive[8]["observed_interaction"], previous["observed_interaction"])
        self.assertEqual(archive[8]["input_context"]["play"], previous["input_context"]["play"])
        self.assertEqual(archive[8]["runtime_observations"], original["diagnosis"]["runtime_observations"][1:])

    def test_frozen_target_keeps_its_own_measurement_and_retrievable_catalog(self):
        original = handoff()
        reproduction = original["diagnosis"]["reproduction"]
        reproduction.pop("observed_interaction")
        reproduction.update(events=[7], status="failing_target_measured")
        archive = {}
        result = compact_handoff(original, archive=archive)["diagnosis"]
        self.assertEqual(result["runtime_observations"], original["diagnosis"]["runtime_observations"])
        self.assertEqual(set(archive), {7})
        self.assertEqual(result["reproduction"]["input_context"]["play"]["full_catalog_observation_id"], 7)
        self.assertNotIn("observed_interaction", result["reproduction"])

    def test_no_loss_when_archive_is_missing_occupied_or_too_large(self):
        for archive in (None, {8: {"other": "kept"}}, {}):
            original = handoff()
            if archive == {}:
                original["diagnosis"]["reproduction"]["input_context"]["play"]["extra"] = "x" * 20000
            saved = deepcopy(archive)
            result = compact_handoff(original, archive=archive)["diagnosis"]
            self.assertEqual(result["reproduction"], original["diagnosis"]["reproduction"])
            self.assertEqual(result["runtime_observations"], original["diagnosis"]["runtime_observations"])
            self.assertEqual(archive, saved)

    def test_review_can_expand_original_pre_edit_context_and_tool_expires(self):
        original = handoff()
        replies = iter([{"tool": "read_baseline", "args": {"observation_id": 8}},
                        {"report": {"revise": False, "summary": "done"}}])
        messages = []

        def complete(request, **kwargs):
            messages.append(request)
            return Reply(encode(next(replies)), "local", {})

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            h = Harness(SimpleNamespace(engine="test", prompt="task"), Workspace(root),
                        SimpleNamespace(complete=complete), Modules(), Limits(), root, guided_repair=True)
            h.contract = object()
            h.stage("review", original, 2)
            self.assertNotIn("read_baseline", h.modules.tools)
            feedback, _ = json.JSONDecoder().raw_decode(messages[1][-1]["content"])
            record = json.loads(feedback["output"])
            self.assertTrue(record["pre_edit_only"])
            self.assertEqual(record["record"]["observed_interaction"],
                             original["diagnosis"]["reproduction"]["observed_interaction"])
            self.assertEqual(h.native_calls, 0)


if __name__ == "__main__":
    unittest.main()
