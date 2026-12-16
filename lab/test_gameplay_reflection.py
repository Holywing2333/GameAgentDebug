"""Compare the repair paths under the same check and model-call allowances."""

from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import evidence, replay_review
from gameplay_agent.reflection import POLICIES, repair, route_by_evidence
from gameplay_agent.workspace import Workspace, WorkspaceError, WriteJournal
from run_gameplay_agent import main
from test_gameplay_godot import FIXTURE
from test_gameplay_harness import action, report, scripted_gateway


def run_case(project, prompt, run, policy, turns, *options):
    with scripted_gateway(turns) as (provider, requests), redirect_stdout(io.StringIO()):
        status = main(["project", "--source", str(project), "--task-prompt", str(prompt), "--out", str(run),
                       "--reflection-policy", policy, "--max-calls", "16", *options, *provider])
    if status:
        raise AssertionError((run / "experiment.json").read_text(encoding="utf-8"))
    audit, usage = (json.loads((run / name).read_text(encoding="utf-8"))
                    for name in ("diagnosis_and_repair.json", "usage.json"))
    return audit, usage, requests


class ReflectionTests(unittest.TestCase):
    def _compete(self, *, improves=False, unrelated=False, partial=False, revisions=1, live=2,
                 caller=False, alternative=b"alternative"):
        """Exercise real rollback files without an engine, gateway or grading service."""
        with TemporaryDirectory() as folder:
            root = Path(folder)
            paths = ["ferry.scene", "lift.scene", "clock.scene"]
            for name in paths:
                (root / name).write_bytes(b"original")

            def write(name, data):
                h.write_journal.record(name, single_destination=True)
                (root / name).write_bytes(data)

            def trial(*args):
                for path in paths[:live]:
                    write(path, b"measured")
                return [dict(path=p, status="retained", local_effect={"moved": True},
                             source_sites={paths[2]:["original"]} if caller else {},
                             tested_sha256=hashlib.sha256(b"measured").hexdigest()) for p in paths[:live]]

            stages = []
            def stage(name, *args, **kwargs):
                stages.append(name)
                if name == "review":
                    return {"revise": True}
                if "review" in stages or name == "repair" and partial:
                    write(paths[2 if unrelated else 0], alternative)
                return {"summary": "ordinary repair"}

            def check(specs):
                ok = improves and (root / paths[2 if unrelated else 0]).read_bytes() == alternative
                return [{"check": specs[0], "matched": True if ok else None, "observation": ok}]

            h = SimpleNamespace(
                reflection_policy=POLICIES["interaction-review"],
                limits=SimpleNamespace(calls=16, revisions=revisions, output_tokens=None), calls=0, review=True,
                guards={}, guard_results=[], graph=None, run=root, workspace=Workspace(root),
                modules=SimpleNamespace(tools={"verify_owner_edit"}, disabled=set()),
                interactions={"replay": SimpleNamespace(trial_contrasts=trial)},
                stage=stage, check=check, log=lambda *a, **kw: None, compare_unbound_inputs=lambda d: None,
                reflection_usage={"rollbacks": 0, "deferred_reviews": 0})
            leads = [{"path": p} for p in (paths if partial else paths[:2])]
            plan = {"checks": [{"purpose": "target"}],
                    "progression_audit": {"scene_contrasts": {"replay": {"leads": leads}}}}
            result = repair(h, {"diagnosis": plan, "before": check(plan["checks"])})
            return result, stages, [(root / p).read_bytes() for p in paths]

    def test_replayed_proposals_do_not_bypass_repair_or_veto_other_edits(self):
        result, stages, contents = self._compete()
        self.assertEqual(stages, ["repair", "review", "repair", "review"])
        self.assertEqual(result["reflection"]["selected_revision"], 1)
        self.assertEqual(result["reflection"]["outcome"], "local")
        self.assertFalse(result["reflection"]["attempts"][1]["rolled_back"])
        self.assertEqual(contents, [b"alternative", b"measured", b"original"])
        self.assertIsNone(result["after"][0]["matched"])

    def test_new_evidence_supersedes_only_the_replaced_trial(self):
        result, _, contents = self._compete(improves=True)
        self.assertEqual(contents[0], b"alternative")
        self.assertEqual([t["status"] for t in result["scene_trials"]], ["superseded", "retained"])
        self.assertEqual(result["reflection"]["selected_revision"], 1)

    def test_caller_arguments_remain_part_of_the_measured_hypothesis(self):
        state, _, files = self._compete(caller=True, unrelated=True)
        self.assertEqual(files[2], b"alternative")
        self.assertEqual(state["reflection"]["outcome"], "unresolved")
        self.assertTrue(all(t["status"] == "superseded" for t in state["scene_trials"]))
        self.assertEqual(state["reflection"]["attempts"][1]["changed_trial_inputs"], ["clock.scene"])
        state, _, files = self._compete(caller=True, unrelated=True, improves=True)
        self.assertEqual(files[2], b"alternative")
        self.assertTrue(all(t["status"] == "superseded" for t in state["scene_trials"]))
        _, _, files = self._compete(caller=True, unrelated=True, alternative=b"original\nother")
        self.assertEqual(files[2], b"original\nother")

    def test_one_live_asset_is_preserved_when_other_owners_are_unresolved(self):
        state, stages, files = self._compete(live=1, revisions=0)
        self.assertEqual(stages, ["repair", "review"])
        self.assertEqual(state["reflection"]["attempts"][0]["replayed_paths"], ["ferry.scene"])
        self.assertEqual(files, [b"measured", b"original", b"original"])

    def test_trial_selection_allows_unrelated_writes_and_immediate_supersession(self):
        self.assertEqual(self._compete(unrelated=True)[2][-1], b"alternative")
        state, stages, files = self._compete(partial=True, revisions=0)
        self.assertEqual(stages, ["repair", "review"])
        self.assertEqual(state["reflection"]["attempts"][0]["replayed_paths"], ["lift.scene"])
        self.assertEqual(files[0], b"alternative")
        self.assertEqual(state["scene_trials"][0]["status"], "superseded")

    def test_replay_review_binds_checks_to_measured_rows_after_the_trigger(self):
        spec = action("godot_replay", scene="res://world.tscn", steps=[
            {"observe": "is_open"}, {"wait": 1}, {"observe": "is_open"},
        ])
        rows = [{"step": i, "physics_tick": i, "node": ".", "property": "is_open", "value": False}
                for i in (0, 2)]
        saved = replay_review.Readback.from_result(4, spec, json.dumps({"observations": rows}))
        early = {"observation_id": 4, "sample": 0, "purpose": "target", "expect": True}
        later = {**early, "sample": 1}
        with self.assertRaisesRegex(ValueError, "after a step"):
            replay_review.bind_report([early, later], {4: saved})
        checks, reused, rejected = replay_review.bind_report([early, later], {4: saved}, allow_partial=True)
        self.assertEqual(checks, [{**spec, "purpose": "target", "expect": True, "select": "/observations/1/value"}])
        self.assertEqual([row.event for row in reused.values()], [4])
        self.assertEqual([row["index"] for row in rejected], [0])

    def test_reproduction_coverage_keeps_first_unavailable_value(self):
        data = {"input_events": [{"step": 0}], "observations": [
            {"step": 1, "node": "box", "property": "used", "error": "unknown property"},
            {"step": 2, "node": "lamp", "property": "lit", "value": False}]}
        row = replay_review.Readback(9, {}, json.dumps(data), {}, True, frozenset({1}))
        trace, = replay_review.input_evidence({9: row})
        self.assertEqual(trace["aligned_samples"], 1)
        self.assertEqual(trace["first_unavailable"]["node"], "box")
        self.assertEqual(trace["dispatched"], 1)

    def test_native_coordinate_keeps_incompatible_expectations_unmeasured(self):
        spec = action("godot_replay", scene="res://arena.tscn",
                      steps=[{"wait": 4}, {"observe": "position.x"}])

        def emitted(value):
            return json.dumps({"observations": [{"step": 1, "physics_tick": 4, "node": ".",
                                                "property": "position.x", "value": value}]})

        measured = replay_review.Readback.from_result(3, spec, emitted(0.75))
        proposed = {"observation_id": 3, "sample": 0, "purpose": "target", "expect": False}
        with self.assertRaisesRegex(ValueError, "compatible scalar"):
            replay_review.bind_report([proposed], {3: measured})
        bounded = {**proposed, "expect": {"min": 1, "max": 2}}
        checks, _, _ = replay_review.bind_report([bounded], {3: measured})
        conflicting = {**checks[0], "expect": False}
        rows = evidence.check([conflicting, *checks], lambda _: (True, emitted(0.75)), typed_replays=(spec["tool"],))
        self.assertEqual([row["matched"] for row in rows], [None, False])
        final = evidence.check(checks, lambda _: (True, emitted(1.25)))
        self.assertEqual(evidence.restored_targets(rows[1:], final), [0])
        for limits in ({}, {"min": False}, {"min": 3, "max": 2}):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                evidence.validate_checks([{**checks[0], "expect": limits}])

    def test_replay_review_hands_failed_action_and_measured_controls_to_repair(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            (project / "rules.txt").write_text("closed", encoding="utf-8")
            prompt = root / "task.txt"
            prompt.write_text("Open the door.", encoding="utf-8")
            plugin = root / "replay_plugin.py"
            plugin.write_text(
                "import json\n"
                "from gameplay_agent.harness import Tool\n"
                "def observe(workspace, args, timeout):\n"
                "    if 'call' in args['steps'][0]:\n"
                "        raise ValueError('Unknown actor method')\n"
                "    return json.dumps({'observations': [{'step': 0, 'node': '.', 'property': 'open', "
                "'physics_tick': 0, 'value': False}], 'input_actions': ['use'], 'scene_methods': {'.': ['use']}})\n"
                "def register(modules):\n"
                "    modules.tools['arena_replay'] = Tool('Replay', False, observe)\n"
                "    modules.replay_tools.add('arena_replay')\n", encoding="utf-8")
            measured = action("arena_replay", steps=[{"observe": "open"}])
            broken = action("arena_replay", steps=[{"call": "push"}, {"observe": "open"}])
            turns = [report(hypotheses=["rule"], probes=[], checks=[]),
                     measured, action("read", path="rules.txt"), measured, broken,
                     report(summary="The interaction was not measured", checks=[]),
                     action("edit", path="rules.txt", old="closed", new="open"), report(summary="Edit saved"),
                     report(revise=False)]
            audit, _, requests = run_case(project, prompt, root / "run", "replay-review", turns,
                                         "--plugin", str(plugin), "--max-revisions", "0")
            diagnosis = audit["diagnosis"]
            self.assertEqual(diagnosis["baseline_replay_failure"]["args"], broken["args"])
            self.assertEqual(diagnosis["baseline_replay_failure"]["error"], "Unknown actor method")
            self.assertEqual(diagnosis["recorded_replays"][0]["input_actions"], ["use"])
            context, _ = json.JSONDecoder().raw_decode(requests[6]["messages"][1]["content"])
            self.assertEqual(context["handoff"]["diagnosis"]["recorded_replays"][0]["scene_methods"], {".": ["use"]})
            self.assertEqual(audit["before"], [])

    def test_replay_review_retains_the_candidate_with_measured_support(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            (project / "rules.json").write_text('{"open":false}', encoding="utf-8")
            prompt = root / "task.txt"
            prompt.write_text("Open the door.", encoding="utf-8")
            plugin = root / "readback.py"
            plugin.write_text(
                "from gameplay_agent.harness import Tool\n"
                "def readback(workspace, args, timeout):\n"
                "    return workspace.path(args['path']).read_text(encoding='utf-8')\n"
                "def register(modules):\n"
                "    modules.tools['readback'] = Tool('Read state', False, readback)\n", encoding="utf-8")
            check = {**action("readback", path="rules.json"), "purpose": "target", "expect": True, "select": "/open"}
            checks = root / "checks.json"
            checks.write_text(json.dumps([check]), encoding="utf-8")
            turns = [report(hypotheses=["rule"], probes=[], checks=[]),
                     action("edit", path="rules.json", old="false", new="true"),
                     report(summary="Verified the door is open"), report(revise=True, summary="Try a revised rule"),
                     action("edit", path="rules.json", old='"open"', new='"renamed"'),
                     report(summary="Renamed the state"), report(revise=False)]
            audit, usage, _ = run_case(project, prompt, root / "run", "replay-review", turns,
                                       "--plugin", str(plugin), "--checks", str(checks))
            self.assertEqual(audit["reflection"]["selected_revision"], 0)
            rejected = audit["reflection"]["attempts"][1]
            self.assertEqual(rejected["route"], "retain_measured_candidate")
            self.assertEqual(rejected["check_matches"], [None])
            self.assertTrue(rejected["rolled_back"] and audit["after"][0]["matched"])
            self.assertEqual(usage["reflection"]["rollbacks"], 1)
            self.assertEqual((root / "run/workspace/rules.json").read_text(encoding="utf-8"), '{"open":true}')

    def test_interaction_review_uses_existing_checks_without_an_input_adapter(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            (project / "rules.txt").write_text("door=closed\n", encoding="utf-8")
            prompt = root / "task.txt"
            prompt.write_text("Restore the intended rule for the door.", encoding="utf-8")
            check = {**action("read", path="rules.txt"), "purpose": "target", "expect": "door=open"}
            turns = [report(hypotheses=["rule"], probes=[], checks=[check]),
                     action("edit", path="rules.txt", old="door=closed", new="door=open"),
                     report(summary="Edit saved"), report(revise=False)]
            audit, usage, _ = run_case(project, prompt, root / "run", "interaction-review", turns,
                                       "--engine", "unreal", "--max-revisions", "0")
            self.assertEqual(audit["before"][0]["matched"], False)
            self.assertEqual(audit["after"][0]["matched"], True)
            self.assertEqual(usage["reflection"]["input_evidence"], "unavailable")

    def test_unbound_input_comparison_reaches_review_without_becoming_a_check(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            (project / "rules.txt").write_text("closed", encoding="utf-8")
            prompt = root / "task.txt"
            prompt.write_text("Open the door with normal input.", encoding="utf-8")
            plugin = root / "native.py"
            plugin.write_text(
                "import json\n"
                "from gameplay_agent.harness import Tool\n"
                "from gameplay_agent.godot import planned_interaction, interaction_samples\n"
                "from gameplay_agent.replay_review import InteractionReplay\n"
                "def observe(workspace, args, timeout):\n"
                "    opened = workspace.path('rules.txt').read_text() == 'open'\n"
                "    return json.dumps({'input_events': [{'step': 0, 'actions': ['use'], 'physics_tick': 0}], "
                "'observations': [{'node': '.', 'property': 'opened', 'step': 1, 'physics_tick': 2, 'value': opened}]})\n"
                "def register(modules):\n"
                "    adapter = InteractionReplay(planned_interaction, interaction_samples, engine='godot')\n"
                "    modules.tools['play_scene'] = Tool('Replay', False, observe, native=True, interaction=adapter)\n"
                "    modules.replay_tools.add('play_scene')\n", encoding="utf-8",
            )
            step = action("play_scene", scene="res://room.tscn",
                          steps=[{"input": ["use"], "frames": 2}, {"observe": "opened"}])
            read = action("read", path="rules.txt")
            turns = [report(hypotheses=["rule"], probes=[], checks=[]), read, {"reads": [step]},
                     report(summary="Observed one interaction", checks=[]),
                     action("edit", path="rules.txt", old="closed", new="open"), report(summary="Edit saved"),
                     report(summary="Reviewed", revise=False)]
            audit, usage, requests = run_case(project, prompt, root / "run", "interaction-review", turns,
                                              "--plugin", str(plugin), "--engine", "godot",
                                              "--max-revisions", "0", "--max-native-calls", "2")
            self.assertEqual(usage["native_calls"], 2)
            self.assertEqual(audit["before"], [])
            self.assertEqual(audit["after"], [])
            pair = audit["exploratory_comparison"]
            self.assertEqual(pair["status"], "exploratory")
            self.assertNotEqual(pair["baseline_event"], pair["candidate_event"])
            sample = pair["observations"][0]
            self.assertEqual((sample["property"], sample["before"], sample["after"], sample["changed"]),
                             ("opened", False, True, True))
            review, _ = json.JSONDecoder().raw_decode(requests[-1]["messages"][1]["content"])
            self.assertEqual(review["handoff"]["exploratory_comparison"], pair)
            log = (root / "run/events.jsonl").read_text(encoding="utf-8")
            self.assertIn("replay_action_recovered", log)

    def test_progression_role_hands_off_only_its_read_observations(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            (project / "doors.txt").write_text("first=closed\nlater=blocked", encoding="utf-8")
            prompt = root / "task.md"
            prompt.write_text("# Tasks\n\n## Progression\nEnter both rooms and leave the building.", encoding="utf-8")
            plugin = root / "checks.py"
            plugin.write_text(
                "from gameplay_agent.harness import Tool\n"
                "def observe(workspace, args, timeout):\n"
                "    return 'Exit sensor is blocked.'\n"
                "def register(modules):\n"
                "    modules.tools['exit_sensor'] = Tool('Read exit', False, observe, native=True)\n",
                encoding="utf-8",
            )
            read = action("read", path="doors.txt")
            edit = action("edit", path="doors.txt", old="first=closed", new="first=open")
            turns = [report(hypotheses=["door"], probes=[], checks=[]), edit,
                     {"reads": [read, action("exit_sensor")]},
                     report(summary="The later exit needs independent evidence", findings=[
                         {"observation_id": 3, "summary": "The later exit condition is blocked."},
                         {"observation_id": 1, "summary": "The attempted write is not evidence."},
                     ]), edit, report(summary="Opened the initial door"), report(revise=False)]
            audit, usage, requests = run_case(project, prompt, root / "run", "interaction-review", turns,
                                              "--max-revisions", "0", "--plugin", str(plugin), "--max-native-calls", "1")
            discovery = audit["diagnosis"]["progression_audit"]
            self.assertEqual(discovery["public_progression"][0]["line"], 3)
            self.assertEqual([row["observation_id"] for row in discovery["findings"]], [3])
            self.assertEqual([row["tool"] for row in discovery["observations"]], ["read", "exit_sensor"])
            self.assertEqual(usage["native_calls"], 1)
            self.assertIn("You are the progression agent", requests[1]["messages"][0]["content"])
            repair, _ = json.JSONDecoder().raw_decode(requests[4]["messages"][1]["content"])
            self.assertEqual(repair["handoff"]["diagnosis"]["progression_audit"], discovery)
            self.assertEqual((root / "run/workspace/doors.txt").read_text(), "first=open\nlater=blocked")

    def test_unknown_measurement_is_not_a_regression_or_a_pass(self):
        previous = [{"matched": True, "check": {"purpose": "regression"}}]
        current = [{**previous[0], "matched": None}]
        result = route_by_evidence(previous, current)
        self.assertEqual(result.name, "inspect_unmeasured_checks")
        self.assertFalse(result.restore or result.defer_review)

    def test_review_receives_the_restored_candidate_when_the_revision_budget_ends(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            (project / "guard.txt").write_text("lock=enabled\n", encoding="utf-8")
            prompt = root / "task.txt"
            prompt.write_text("Preserve the lock.", encoding="utf-8")
            plan = report(hypotheses=["rules"], probes=[], checks=[
                {**action("read", path="guard.txt"), "purpose": "regression", "expect": "lock=enabled"},
            ])
            turns = [plan, action("edit", path="guard.txt", old="enabled", new="disabled"),
                     report(summary="Overbroad candidate"), report(summary="Original lock preserved", revise=False)]
            audit, usage, requests = run_case(project, prompt, root / "run", "evidence", turns, "--max-revisions", "0")
            self.assertIsNone(audit["reflection"]["selected_revision"])
            self.assertTrue(audit["after"][0]["matched"])
            self.assertFalse(audit["reflection"]["attempts"][0]["review_deferred"])
            self.assertEqual(usage["reflection"]["rollbacks"], 1)
            handoff, _ = json.JSONDecoder().raw_decode(requests[-1]["messages"][1]["content"])
            self.assertTrue(handoff["handoff"]["after"][0]["matched"])
            self.assertEqual((root / "run/workspace/guard.txt").read_text(encoding="utf-8"), "lock=enabled\n")

    def test_journal_restores_binary_and_removes_only_new_paths(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            project, copies = base / "project", base / "copies"
            (project / "Content").mkdir(parents=True)
            copies.mkdir()
            asset = project / "Content/widget.uasset"
            asset.write_bytes(b"\x00serialized-original")
            journal = WriteJournal(Workspace(project), copies)
            journal.record("Content/widget.uasset", single_destination=True)
            asset.write_bytes(b"\x00changed")
            journal.record("Content/widget.uasset", single_destination=True)
            journal.record("Content/new/note.txt", single_destination=True)
            new = project / "Content/new/note.txt"
            new.parent.mkdir()
            new.write_bytes(b"temporary")
            journal.restore()
            self.assertEqual(asset.read_bytes(), b"\x00serialized-original")
            self.assertTrue((project / "Content").is_dir())
            self.assertFalse(new.parent.exists())

    def test_journal_does_not_partially_restore_an_extension(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "copies").mkdir()
            journal = WriteJournal(Workspace(root), root / "copies")
            journal.record("generated.asset", single_destination=False)
            self.assertFalse(journal.can_restore)
            with self.assertRaises(WorkspaceError):
                journal.restore()

    def test_regression_can_backtrack_and_skip_intermediate_review(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            (project / "rules.txt").write_text("A=closed\nB=open\n", encoding="utf-8")
            prompt = root / "task.txt"
            prompt.write_text("Open A without closing B.", encoding="utf-8")
            read = action("read", path="rules.txt")
            plan = report(hypotheses=["instance"], probes=[], checks=[
                {**read, "purpose": "target", "expect": "A=open"},
                {**read, "purpose": "regression", "expect": "B=open"},
            ])
            first = [plan, action("edit", path="rules.txt", old="A=closed\nB=open", new="A=open\nB=closed"),
                     report(summary="First attempt")]
            last = [report(summary="Second attempt"), report(revise=False)]
            legacy = [*first, report(revise=True),
                      action("edit", path="rules.txt", old="B=closed", new="B=open"), *last]
            guarded = [*first, action("edit", path="rules.txt", old="A=closed", new="A=open"), *last]
            _, linear, _ = run_case(project, prompt, root / "linear", "linear", legacy)
            audit, evidence, requests = run_case(project, prompt, root / "evidence", "evidence", guarded)
            self.assertEqual(audit["reflection"]["selected_revision"], 1)
            rolled_back = audit["reflection"]["attempts"][0]
            self.assertTrue(rolled_back["rolled_back"] and rolled_back["review_deferred"])
            self.assertEqual(rolled_back["check_matches"], [True, False])
            self.assertEqual(rolled_back["focus_check_indices"], [1])
            followup, _ = json.JSONDecoder().raw_decode(requests[3]["messages"][1]["content"])
            focus = followup["handoff"]["reflection_subgoal"]
            self.assertTrue(focus["attempt_rolled_back"])
            self.assertEqual(focus["focus"][0]["purpose"], "regression")
            self.assertEqual(focus["focus"][0]["check_index"], 1)
            self.assertNotIn("args", followup["handoff"]["before"][0])
            self.assertEqual([row["matched"] for row in audit["after"]], [True, True])
            self.assertEqual((linear["calls"], evidence["calls"]), (7, 6))
            self.assertEqual(evidence["reflection"]["shared_check_reads"], 3)
            self.assertEqual((root / "evidence/workspace/rules.txt").read_bytes(),
                             (root / "linear/workspace/rules.txt").read_bytes())
            self.assertEqual((project / "rules.txt").read_text(encoding="utf-8"), "A=closed\nB=open\n")

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "set GAMEPLAY_TEST_LINUX_GODOT in Linux or WSL")
    def test_godot_interaction_policy_replays_input_across_role_handoffs(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "door"
            shutil.copytree(FIXTURE, project)
            scene = project / "world.tscn"
            anchor = '[node name="door_a" parent="." instance=ExtResource("2_gate")]'
            faulty = anchor + "\nopens_on_use = false"
            scene.write_text(scene.read_text(encoding="utf-8").replace(anchor, faulty), encoding="utf-8")
            with (project / "project.godot").open("a", encoding="utf-8") as settings:
                settings.write('\n[input]\n\ninteract={\n"deadzone":0.5,\n"events":[]\n}\n')
            with (project / "world.gd").open("a", encoding="utf-8") as script:
                script.write('\n\nfunc _physics_process(_delta: float) -> void:\n'
                             '\tif Input.is_action_just_pressed("interact"):\n'
                             '\t\ttake_key("player")\n\t\tuse_door("player", "door_a")\n'
                             '\t\tuse_door("player", "door_b")\n')
            prompt = root / "task.txt"
            prompt.write_text("Press Interact to open A. Preserve the same interaction with B.", encoding="utf-8")
            read = {"observe": ["door_a:is_open", "door_b:is_open"]}
            passive = action("godot_replay", scene="res://world.tscn", steps=[{"wait": 2}, read])
            active = action("godot_replay", scene="res://world.tscn", steps=[
                {"observe": "door_a:is_open"},
                {"input": ["interact"], "frames": 8, "until": {"node": "door_a", "observe": "is_open", "expect": True}},
                read,
            ])
            static_target = {**action("read", path="world.tscn"), "purpose": "target", "expect": "opens_on_use = true"}
            turns = [
                report(hypotheses=["instance"], probes=[], checks=[static_target]),
                action("read", path="world.gd"), passive, active, action("read", path="world.tscn"),
                # Event 2 is the calibration. Event 3 contains the independent trace.
                report(summary="A fails after Interact while B opens", checks=[
                    {"observation_id": 2, "sample": 2, "purpose": "target", "expect": True},
                    *({"observation_id": 3, "sample": i, "purpose": purpose, "expect": True}
                      for i, purpose in ((0, "target"), (1, "target"), (3, "regression"))),
                ]),
                action("edit", path="world.tscn", old=faulty, new=anchor + "\nopens_on_use = true"),
                report(summary="Instance repaired"), report(summary="Both opened", revise=False),
            ]
            run = root / "run"
            audit, usage, requests = run_case(project, prompt, run, "interaction-review", turns,
                                              "--godot-bin", os.environ["GAMEPLAY_TEST_LINUX_GODOT"],
                                              "--max-native-calls", "3", "--max-revisions", "0")
            self.assertEqual(audit["diagnosis"]["reproduction"]["status"], "failing_target_measured")
            self.assertEqual(audit["diagnosis"]["reproduction"]["events"], [3])
            self.assertEqual([row["matched"] for row in audit["before"]], [False, True])
            self.assertEqual([row["matched"] for row in audit["after"]], [True, True])
            self.assertEqual(usage["native_calls"], 3)
            self.assertEqual(usage["reflection"]["input_evidence"], "native")
            events = [json.loads(line) for line in (run/"events.jsonl").read_text(encoding="utf-8").splitlines()]
            replays = [event for event in events if event["kind"] == "tool_call" and event.get("tool") == "godot_replay"]
            self.assertEqual([row["args"] for row in replays[1:]], [active["args"], active["args"]])
            self.assertEqual(replays[0]["args"]["steps"][2]["input"], ["interact"])
            self.assertTrue(replays[0]["args"]["sample_bodies"])
            initial, repaired = [json.loads(row["output"])["observations"][1] for row in replays[1:]]
            self.assertLess(repaired["physics_tick"], initial["physics_tick"])
            self.assertTrue(any(event["kind"] == "interaction_calibration" for event in events))
            skipped = [row["reason"] for event in events if event["kind"] == "replay_checks_skipped"
                       for row in event["checks"]]
            self.assertTrue(any(reason.startswith("Calibration provides") for reason in skipped))
            self.assertTrue(any(event["kind"] == "baseline_replay_reused" for event in events))
            self.assertIn("You are the reproduce agent", requests[1]["messages"][0]["content"])
            context, _ = json.JSONDecoder().raw_decode(requests[1]["messages"][1]["content"])
            self.assertEqual(context["handoff"]["input_context"]["godot_replay"]["declared_input_actions"], ["interact"])

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "set GAMEPLAY_TEST_LINUX_GODOT in Linux or WSL")
    def test_native_replay_review_freezes_and_reuses_baseline_evidence(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "door"
            shutil.copytree(FIXTURE, project)
            scene = project / "world.tscn"
            anchor = '[node name="door_a" parent="." instance=ExtResource("2_gate")]'
            faulty = anchor + "\nopens_on_use = false"
            scene.write_text(scene.read_text(encoding="utf-8").replace(anchor, faulty), encoding="utf-8")
            prompt = root / "task.txt"
            prompt.write_text("Open A with the key, and preserve B.", encoding="utf-8")
            replay = action("godot_replay", scene="res://world.tscn", steps=[
                {"call": "take_key", "args": ["player"]},
                *({"call": "use_door", "args": ["player", d]} for d in ("door_a", "door_b")),
                {"wait": 1}, {"observe": ["door_a:is_open", "door_b:is_open"]},
            ])
            turns = [report(summary="Door A has a local override", hypotheses=["override"], probes=[], checks=[]),
                     replay, report(summary="Reproduced A after interact and checked B", checks=[
                         {"observation_id": 1, "sample": i, "purpose": purpose, "expect": True}
                         for i, purpose in enumerate(("target", "regression"))
                     ]), action("edit", path="world.tscn", old=faulty, new=anchor + "\nopens_on_use = true"),
                     report(summary="Repair was saved"), report(revise=False, summary="Both doors open")]
            run = root / "run"
            audit, usage, requests = run_case(project, prompt, run, "replay-review", turns,
                                              "--godot-bin", os.environ["GAMEPLAY_TEST_LINUX_GODOT"],
                                              "--max-native-calls", "2")
            self.assertEqual(audit["diagnosis"]["reproduction"]["events"], [1])
            self.assertEqual([row["matched"] for row in audit["before"]], [False, True])
            self.assertEqual([row["matched"] for row in audit["after"]], [True, True])
            self.assertEqual(usage["native_calls"], 2)
            self.assertIn("You are the reproduce agent", requests[1]["messages"][0]["content"])
            self.assertIn("baseline_replay_reused", (run / "events.jsonl").read_text(encoding="utf-8"))

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "set GAMEPLAY_TEST_LINUX_GODOT in Linux or WSL")
    def test_native_pair_saves_replays_and_keeps_the_same_candidate(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "door"
            shutil.copytree(FIXTURE, project)
            scene = project / "world.tscn"
            anchor = '[node name="door_a" parent="." instance=ExtResource("2_gate")]'
            scene.write_text(scene.read_text(encoding="utf-8").replace(anchor, anchor + "\nopens_on_use = false"),
                             encoding="utf-8")
            prompt = root / "task.txt"
            prompt.write_text("Open A with the key. B must still open, and C must stay locked.", encoding="utf-8")
            doors = ["door_a", "door_b", "door_c"]
            replay = action("godot_replay", scene="res://world.tscn", steps=[
                {"call": "take_key", "args": ["player"]},
                *({"call": "use_door", "args": ["player", d]} for d in doors),
                {"wait": 1}, *({"observe": "is_open", "node": d} for d in doors),
            ])
            plan = report(hypotheses=["shared rule", "instance override"], probes=[], checks=[
                {**replay, "purpose": purpose, "expect": expected, "select": f"/observations/{i}/value"}
                for i, (purpose, expected) in enumerate([("target", True), ("regression", True), ("regression", False)])
            ])
            broad = action("edit", path="gate.gd", old="if has_key and opens_on_use:", new="if has_key:")
            undo = action("edit", path="gate.gd", old="if has_key:", new="if has_key and opens_on_use:")
            local = action("edit", path="world.tscn", old=anchor + "\nopens_on_use = false",
                           new=anchor + "\nopens_on_use = true")
            first = [plan, broad, report(summary="Remove the open-on-use restriction")]
            last = [local, report(summary="Restore the intended instance behavior"), report(revise=False)]
            options = ["--godot-bin", os.environ["GAMEPLAY_TEST_LINUX_GODOT"], "--timeout", "240",
                       "--max-native-calls", "9"]
            linear, flat_usage, _ = run_case(project, prompt, root / "linear", "linear",
                                             [*first, report(revise=True), undo, *last], *options)
            active, evidence_usage, _ = run_case(project, prompt, root / "evidence", "evidence",
                                                 [*first, *last], *options)
            self.assertEqual([row["matched"] for row in active["before"]], [False, True, True])
            self.assertEqual([row["matched"] for row in active["after"]], [True, True, True])
            self.assertEqual(active["after"], linear["after"])
            self.assertEqual(active["reflection"]["attempts"][0]["check_matches"], [True, True, False])
            self.assertEqual((flat_usage["native_calls"], evidence_usage["native_calls"]), (9, 3))
            self.assertEqual((flat_usage["calls"], evidence_usage["calls"]), (8, 6))
            for name in ("gate.gd", "world.tscn"):
                self.assertEqual((root / "linear/workspace" / name).read_bytes(),
                                 (root / "evidence/workspace" / name).read_bytes())
