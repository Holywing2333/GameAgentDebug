"""Exercise the actual CLI against a local Chat Completions endpoint and a public task handoff."""

from contextlib import contextmanager, redirect_stdout, redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gameplay_agent import evidence
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.providers import Reply
from gameplay_agent.replay import observed_after_step
from gameplay_agent.workspace import Workspace, WriteJournal
from run_gameplay_agent import main


def action(name, **args):
    return {"tool": name, "args": args}


def report(**args):
    return {"report": args}


@contextmanager
def scripted_gateway(turns):
    """Local protocol fixture. Receipts from this endpoint must never enter model leaderboards."""
    turns = iter(turns)
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            action = next(turns, None)
            if action is None:
                self.send_error(409, "Fixture ran out of replies")
                return
            if callable(action):
                action = action(body)
            if not isinstance(action, Reply):
                content = action if isinstance(action, str) else json.dumps(action)
                action = Reply(content, "scripted-fixture", {"prompt_tokens": 13, "completion_tokens": 7}, "stop")
            data = json.dumps({"model": action.model, "choices": [{"message": {"content": action.text},
                                                                    "finish_reason": action.finish_reason}],
                               "usage": action.usage}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with patch.dict(os.environ, {"GAMEPLAY_TEST_KEY": "fixture-local-only",
                                     "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
            yield ["--provider", "custom", "--base-url", f"http://127.0.0.1:{server.server_port}/v1",
                   "--model", "scripted-fixture", "--key-env", "GAMEPLAY_TEST_KEY"], requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class ProtocolTest(unittest.TestCase):
    def test_localization_preserves_trial_slots_and_reuses_only_exact_baselines(self):
        with TemporaryDirectory() as folder:
            modules = Modules()
            modules.replay_tools.add("engine")
            task = SimpleNamespace(writable=lambda p: True)
            h = Harness(task, Workspace(Path(folder)), None, modules, Limits(native_calls=6), Path(folder))
            h.interactions = {"engine": SimpleNamespace(trial_contrasts=self.fail,
                                                         trial_slots=lambda h, c: len(c["leads"]))}
            h.native_calls = 3
            h.contrast_probes = {1: {}, 2: {}}
            h.observe = self.fail
            probe = {**action("engine", scene="lift"), "predictions": {"a":"moving", "b":"stalled"}}
            leads = [{"path": path, "observation_id": idx, "declaration": {"anchor":"live"}}
                     for idx, path in enumerate(["a.scene", "b.scene"], 1)]
            plan = {"hypotheses": ["a", "b"], "probes": [probe],
                    "progression_audit":{"scene_contrasts":{"engine":{"leads":leads}}}}
            h.frozen_checks = (action("engine", scene="other"),)
            h.baseline_readbacks = {4:SimpleNamespace(event=4, spec=probe, calibration=True, output="moving")}
            self.assertEqual(h._localize(plan)["remaining"], ["a", "b"])
            h.baseline_readbacks[4].calibration = False
            self.assertEqual(h._localize(plan)["remaining"], ["a"])
            h.baseline_readbacks[4].spec = action("engine", scene="other")
            self.assertEqual(h._localize(plan)["remaining"], ["a", "b"])
            h.observe = lambda spec: (True, "stalled")
            h.native_calls -= 1
            self.assertEqual(h._localize(plan)["remaining"], ["b"])

    def test_preflight_respects_tool_overrides_and_does_not_mutate_checks(self):
        with TemporaryDirectory() as folder:
            modules = Modules()
            h = Harness(None, Workspace(Path(folder)), None, modules, Limits(), Path(folder))
            spec = {**action("read", path="ship.txt"), "purpose": "regression",
                    "select": "/ready", "expect": True}
            self.assertIn("numbered text", h._preflight_checks([spec])[0]["reason"])
            rule = {**action("read", path="ship.txt"), "purpose":"regression", "expect":"delay = 1.25"}
            self.assertIn("delay", h._preflight_checks([rule], "H1: delay is wrong")[0]["reason"])
            self.assertFalse(h._preflight_checks([rule], "H1: boarding_delay is wrong"))
            self.assertFalse(h._preflight_checks([{**rule, "purpose":"target"}], "delay is wrong"))
            self.assertEqual(rule["expect"], "delay = 1.25")
            modules.tools["read"] = Tool("structured plugin", False, self.fail,
                                         validate_check=lambda w, s: s["args"].clear())
            self.assertEqual(h._preflight_checks([spec]), [])
            self.assertEqual(spec["args"], {"path": "ship.txt"})
            self.assertEqual(h.native_calls, 0)

    def test_shared_scene_decision_keeps_history_before_current_instance(self):
        prompts = []

        def complete(messages, **_):
            prompts.append(messages)
            return Reply(json.dumps(report(decision="keep", reason="no signal")), "fixture", {})

        with TemporaryDirectory() as folder:
            root = Path(folder)
            task = SimpleNamespace(engine="custom", prompt="Review the course")
            h = Harness(task, Workspace(root), SimpleNamespace(complete=complete), Modules(), Limits(), root, single=True)
            h.shared.extend([{"role": "assistant", "content": "previous rail"},
                             {"role": "user", "content": "previous receipt"}])
            h.stage("scene_decision", {"instance": "new ferry"}, 1)
        self.assertEqual([m["role"] for m in prompts[0]], ["system", "user", "assistant", "user"])
        self.assertIn("previous rail", prompts[0][2]["content"])
        self.assertIn("new ferry", prompts[0][-1]["content"])
        self.assertNotIn("new ferry", h.shared[1]["content"])

    def test_objective_reader_omits_implicit_graph_context(self):
        requests = []
        def complete(messages, **_):
            requests.append(messages)
            return Reply(json.dumps(report(objective="keep", reason="unknown")), "fixture", {})

        with TemporaryDirectory() as folder:
            root = Path(folder)
            task = SimpleNamespace(engine="custom", prompt="Keep the other lifts working")
            modules = Modules()
            modules.graph = SimpleNamespace(focus=self.fail, recent_reads=self.fail, compact_history=self.fail)
            h = Harness(task, Workspace(root), SimpleNamespace(complete=complete), modules, Limits(), root)
            h.stage("interaction_objective", {"mechanism": {"path": "lift.scene"}}, 1)
            self.assertIn("Keep the other lifts working", requests[0][1]["content"])
            self.assertIn("lift.scene", requests[0][1]["content"])

    def test_editor_in_reads_must_be_resubmitted_explicitly(self):
        calls, prompts = [], []
        edit = action("save_graph", path="local.asset")
        turns = iter([{"reads": [edit]}, {"reads": [action("read", path="local.asset"), edit]},
                      edit, report(summary="Saved")])

        def complete(messages, **_):
            prompts.append(messages)
            return Reply(json.dumps(next(turns)), "fixture", {})

        def save(workspace, args, timeout):
            calls.append(args["path"])
            return "saved"

        modules = Modules()
        modules.tools["save_graph"] = Tool("persist a graph", True, save)
        modules.tools["copy"] = Tool("read-only replacement", False, save)
        modules.disabled.add("archive")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            task = SimpleNamespace(engine="custom", prompt="Fix a link", writable=lambda path: True)
            harness = Harness(task, Workspace(root), SimpleNamespace(complete=complete), modules, Limits(), root)
            harness.stage("repair", {}, 4)
        self.assertIn("Enabled editors: create, edit, save_graph.", prompts[0][0]["content"])
        self.assertIn("save_graph is an enabled editor", prompts[1][-1]["content"])
        self.assertIn("read-only tools", prompts[2][-1]["content"])
        self.assertEqual(calls, ["local.asset"])
        self.assertEqual(harness.observation_id, 1)

    def test_persist_repair_rechecks_once_and_honors_explicit_abstention(self):
        for first, expected in [(report(summary="Planned"), 2), (report(blocker="Missing component"), 1)]:
            with self.subTest(first=first), TemporaryDirectory() as folder:
                root = Path(folder)
                task = SimpleNamespace(engine="custom", prompt="Fix a link")
                provider = SimpleNamespace(complete=lambda *args, **kwargs: Reply(json.dumps(first), "fixture", {}))
                harness = Harness(task, Workspace(root), provider, Modules(), Limits(), root)
                harness.write_journal = WriteJournal(harness.workspace, None)
                result = harness.stage("repair", {"reflection_subgoal": {"subgoal": "persist_repair"}}, 6)
                self.assertEqual(harness.calls, expected)
                self.assertEqual(result, first["report"])
                self.assertFalse(harness.write_journal.paths)

    def test_reasoning_exhaustion_preserves_the_report_and_repair_path(self):
        exhausted = Reply("", "deepseek-flash", {"completion_tokens": 4096,
                                                 "completion_tokens_details": {"reasoning_tokens": 4096}}, "length")
        for with_report in (True, False):
            with self.subTest(with_report=with_report), TemporaryDirectory() as directory:
                root = Path(directory)
                project = root / "game"
                project.mkdir()
                rules = project / "rules.txt"
                rules.write_text("A=closed\nB=open\n", encoding="utf-8")
                prompt = root / "task.md"
                prompt.write_text("Restore A and preserve B.", encoding="utf-8")
                read = action("read", path="rules.txt")
                checks = [{**read, "purpose": "target", "expect": "A=open"},
                          {**read, "purpose": "regression", "expect": "B=open"}]
                checks_path = root / "checks.json"
                checks_path.write_text(json.dumps(checks), encoding="utf-8")
                final = report(hypotheses=["local rule"], probes=[], checks=[]) if with_report else exhausted
                turns = [exhausted, read, read, exhausted, final,
                         action("edit", path="rules.txt", old="A=closed", new="A=open"),
                         report(summary="Opened A"), report(revise=False)]
                run = root / "run"
                with scripted_gateway(turns) as (route, requests), redirect_stdout(io.StringIO()):
                    code = main(["project", "--source", str(project), "--task-prompt", str(prompt), "--out", str(run),
                                 "--checks", str(checks_path), "--max-calls", "20", *route, "--provider", "deepseek"])
                self.assertEqual(code, 0)
                self.assertEqual(len(requests), len(turns))
                self.assertNotIn("thinking", requests[0])
                for index in (1, 3, 4):
                    self.assertEqual(requests[index]["thinking"], {"type": "disabled"})
                for index in (3, 4):
                    self.assertIn("reserved for the final report", requests[index]["messages"][0]["content"])
                self.assertNotIn('edit(path, old, new', requests[3]["messages"][0]["content"])
                audit = json.loads((run / "diagnosis_and_repair.json").read_text(encoding="utf-8"))
                receipt = json.loads((run / "experiment.json").read_text(encoding="utf-8"))
                events = [json.loads(line) for line in (run / "events.jsonl").read_text(encoding="utf-8").splitlines()]
                self.assertEqual(audit["diagnosis"]["checks"], checks)
                self.assertEqual(audit["diagnosis"].get("status"), None if with_report else "observations_only")
                self.assertEqual(any(row["kind"] == "diagnosis_fallback" for row in events), not with_report)
                self.assertTrue(any("4096 reasoning tokens" in row.get("reason", "") for row in events))
                self.assertEqual(receipt["verification"]["status"], "checks_passed")
                self.assertEqual(receipt["verification"]["restored_target_indices"], [0])

    def test_candidate_and_audit_through_public_entry(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "package"
            game = package / "visible/game"
            game.mkdir(parents=True)
            (package / "hidden").mkdir()
            (package / "hidden/oracle.txt").write_text("forbidden unique oracle")
            (package / "manifest.json").write_text(json.dumps({"game_id": "doors", "mode": "bugfix",
                      "case_id": "one", "target_engine": "godot"}))
            (game.parent / "PROMPT.md").write_text("Repair door A without changing door B.")
            (game / "project.godot").write_text("config_version=5\n")
            scene = game / "world.tscn"
            scene.write_text("door_A=false\ndoor_B=true\n")
            read = action("read", path="game/world.tscn")
            plan = {"hypotheses": ["script", "instance"], "probes": [
                        {**read, "predictions": {"script": "door_A=true", "instance": "door_A=false"}}],
                    "checks": [{**read, "purpose": "target", "expect": "door_A=true"},
                               {**read, "purpose": "regression", "expect": "door_B=true"}]}
            turns = iter([action("edit", path="game/world.tscn", old="true", new="bad"),
                          report(**plan), report(summary="First candidate"), report(revise=True, summary="A is closed"),
                          action("edit", path="game/world.tscn", old="door_A=false", new="door_A=true"),
                          report(summary="Corrected the instance"), report(revise=False, summary="Verified readback")])
            run = root / "experiment"
            with scripted_gateway(turns) as (route, requests):
                args = ["swe-game", "--source", str(package), "--out", str(run), "--max-calls", "16",
                        "--reflection-policy", "linear", *route]
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(main(args), 0)
            saved = json.loads((run / "experiment.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "submitted")
            self.assertEqual(saved["returned_models"], ["scripted-fixture"])
            self.assertEqual((Path(saved["candidate"]) / "game/world.tscn").read_text(), "door_A=true\ndoor_B=true\n")
            self.assertIn("door_A=false", scene.read_text())
            audit = json.loads((run / "diagnosis_and_repair.json").read_text(encoding="utf-8"))
            self.assertEqual(audit["localization"]["remaining"], ["instance"])
            self.assertEqual([r["matched"] for r in audit["before"]], [False, True])
            self.assertEqual([r["matched"] for r in audit["after"]], [True, True])
            usage = json.loads((run / "usage.json").read_text(encoding="utf-8"))
            self.assertEqual(usage["totals"]["input_tokens"], 7 * 13)
            events = (run / "events.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("fixture-local-only", events)
            self.assertNotIn("forbidden unique oracle", json.dumps(requests))
            self.assertFalse(next(e for e in map(json.loads, events.splitlines()) if e["kind"] == "tool_call")["ok"])
            # A second attempt cannot overwrite this candidate.
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(args)

    def test_deepseek_diagnosis_recovers_and_reaches_repair(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "package"
            game = package / "visible/game"
            game.mkdir(parents=True)
            (package / "manifest.json").write_text(json.dumps({"game_id": "doors", "mode": "bugfix",
                      "case_id": "one", "target_engine": "godot"}))
            (game.parent / "PROMPT.md").write_text("Repair door A and preserve door B.")
            (game / "project.godot").write_text("config_version=5\n")
            (game / "world.tscn").write_text("door_A=false\ndoor_B=true\n")
            read = action("read", path="game/world.tscn")
            probes = [{**read, "predictions": {"H1": "door_A=true", "H2": "door_A=false"}},
                      {**read, "predictions": {"instance": "door_A=false"}}]
            checks = [{**read, "purpose": "target", "expect": "door_A=true"},
                      {**read, "purpose": "regression", "expect": "door_B=true"}]
            plan = report(summary="H1: script; H2: instance", hypotheses=["H1", "H2"], probes=probes, checks=checks)
            invalid_check = report(**{**plan["report"], "checks": [{**read, "purpose": "target"}]})
            markup = "<\uFF5C\uFF5CDSML\uFF5C\uFF5C calls>read</\uFF5C\uFF5CDSML\uFF5C\uFF5C calls>"
            turns = [markup, "   ", json.dumps(action("read", path="game/malformed.tscn")) + "}",
                     invalid_check, json.dumps({**plan, "gaps": []}) + "}",
                     action("edit", path="game/world.tscn", old="door_A=false", new="door_A=true"),
                     report(summary="Edited the instance"), report(revise=False, summary="Verified")]
            run = root / "experiment"
            with scripted_gateway(turns) as (route, requests), redirect_stdout(io.StringIO()):
                args = ["swe-game", "--source", str(package), "--out", str(run), "--max-calls", "20",
                        "--reflection-policy", "linear", *route, "--provider", "deepseek"]
                self.assertEqual(main(args), 0)
            self.assertEqual(len(requests), len(turns))
            self.assertTrue(all(r["response_format"] == {"type": "json_object"} for r in requests))
            self.assertNotIn(markup, json.dumps(requests, ensure_ascii=False))
            self.assertIn('exactly the same IDs', requests[0]["messages"][0]["content"])
            receipt = json.loads((run / "experiment.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "submitted")
            candidate = Path(receipt["candidate"])
            self.assertEqual((candidate / "game/world.tscn").read_text(), "door_A=true\ndoor_B=true\n")
            audit = json.loads((run / "diagnosis_and_repair.json").read_text(encoding="utf-8"))
            self.assertEqual(audit["diagnosis"]["probes"], probes[:1])
            self.assertEqual(audit["diagnosis"]["checks"], checks)
            self.assertEqual(audit["localization"]["remaining"], ["H2"])
            self.assertEqual([r["matched"] for r in audit["before"]], [False, True])
            self.assertEqual([r["matched"] for r in audit["after"]], [True, True])
            usage = json.loads((run / "usage.json").read_text(encoding="utf-8"))
            self.assertEqual(usage["protocol"], {"rejected_replies": 4, "recovered_reports": 1,
                                                 "recovered_read_batches": 0, "discarded_probes": 1})
            events = [json.loads(line) for line in (run / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            errors = [r for r in events if r["kind"] == "protocol_error"]
            self.assertEqual([r["call"] for r in errors], [1, 2, 3, 4])
            self.assertIn("tool markup", errors[0]["reason"])
            self.assertIn("Empty model response", errors[1]["reason"])
            self.assertIn("expect", errors[3]["reason"])
            self.assertNotIn("game/malformed.tscn", [r["args"].get("path") for r in events if r["kind"] == "tool_call"])
            self.assertEqual(next(r for r in events if r["kind"] == "model_reply")["content"], markup)

    def test_exploration_exhaustion_still_leaves_time_for_review_and_an_edit(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "game"
            project.mkdir()
            (project / "doors.txt").write_text("door_A=closed\ndoor_B=open\n", encoding="utf-8")
            (project / "room.tscn").write_text(
                '[gd_scene format=3]\n[node name="Room" type="Node"]\nprocess_priority = 2\n',
                encoding="utf-8",
            )
            prompt = root / "bug.md"
            prompt.write_text("Open door A without closing door B.", encoding="utf-8")
            read = action("read", path="doors.txt")
            plan = report(hypotheses=["door wiring"], probes=[], checks=[
                {**read, "purpose": "target", "expect": "door_A"},
            ])
            unsafe_batch = json.dumps(read) + json.dumps(action("edit", path="doors.txt", old="door_B=open",
                                                                new="door_B=closed"))
            trace = action("trace_property", path="room.tscn", object=".", property="process_priority")
            read_batch = json.dumps(read) + json.dumps(trace)
            turns = [plan, unsafe_batch, read_batch, read, {"revise": True, "report": "No persisted fix"},
                     action("edit", path="doors.txt", old="door_A=closed", new="door_A=open"),
                     report(summary="Door A restored"), report(revise=False)]
            run = root / "run"
            with scripted_gateway(turns) as (route, requests), redirect_stdout(io.StringIO()):
                status = main(["project", "--source", str(project), "--task-prompt", str(prompt),
                               "--out", str(run), "--max-calls", "8", *route])
            self.assertEqual(status, 0)
            self.assertEqual(len(requests), 8)
            receipt = json.loads((run / "experiment.json").read_text(encoding="utf-8"))
            audit = json.loads((run / "diagnosis_and_repair.json").read_text(encoding="utf-8"))
            attempts = audit["reflection"]["attempts"]
            self.assertEqual(attempts[0]["route"], "persist_repair")
            self.assertEqual(attempts[0]["persisted_write_paths"], [])
            self.assertEqual(attempts[1]["persisted_write_paths"], ["doors.txt"])
            self.assertEqual(audit["reflection"]["selected_revision"], 1)
            self.assertEqual(receipt["verification"]["status"], "inconclusive")
            self.assertEqual(receipt["verification"]["restored_target_indices"], [])
            candidate = Path(receipt["candidate"])
            self.assertEqual((candidate / "doors.txt").read_text(), "door_A=open\ndoor_B=open\n")
            events = [json.loads(line) for line in (run / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(r["kind"] == "stage_incomplete" and r["stage"] == "repair" for r in events))
            self.assertEqual([r["call"] for r in events if r["kind"] == "read_batch_recovered"], [3])
            asset_read = next(r for r in events if r["kind"] == "tool_call" and r["tool"] == "trace_property")
            self.assertTrue(asset_read["ok"])
            self.assertEqual(json.loads(asset_read["output"])["declarations"][0]["value"], "2")
            self.assertEqual([r["args"]["new"] for r in events
                              if r["kind"] == "tool_call" and r["tool"] == "edit"], ["door_A=open"])
            handoff, _ = json.JSONDecoder().raw_decode(requests[5]["messages"][1]["content"])
            self.assertEqual(handoff["handoff"]["reflection_subgoal"]["subgoal"], "persist_repair")
            self.assertTrue(handoff["handoff"]["review"]["revise"])
            self.assertEqual(handoff["handoff"]["review"]["summary"], "No persisted fix")

    def test_swe_bugfix_keeps_an_unchanged_candidate_distinct_from_a_proven_repair(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "package"
            game = package / "visible/game"
            game.mkdir(parents=True)
            (package / "manifest.json").write_text(json.dumps({"game_id": "doors", "mode": "bugfix",
                      "case_id": "one", "target_engine": "godot"}))
            (game.parent / "PROMPT.md").write_text("Repair the visible game.", encoding="utf-8")
            (game.parent / "BUG_REPORT.md").write_text("Door A stays closed when used.", encoding="utf-8")
            (game / "project.godot").write_text("config_version=5\n", encoding="utf-8")
            (game / "doors.txt").write_text("door_A=closed\n", encoding="utf-8")
            read = action("read", path="game/doors.txt")
            plan = report(hypotheses=["door"], probes=[], checks=[{**read, "purpose": "target", "expect": "door_A"}])
            turns = [plan, action("edit", path="game/doors.txt", old="door_A", new="door_A"),
                     report(summary="Reported a repair"), report(revise=False)]
            run = root / "run"
            with scripted_gateway(turns) as (route, requests), redirect_stdout(io.StringIO()) as stdout:
                status = main(["swe-game", "--source", str(package), "--out", str(run),
                               "--max-calls", "4", *route])
            self.assertEqual(status, 0)
            self.assertIn("Verification: no_changes", stdout.getvalue())
            self.assertIn("Door A stays closed when used.", requests[0]["messages"][1]["content"])
            receipt = json.loads((run / "experiment.json").read_text(encoding="utf-8"))
            audit = json.loads((run / "diagnosis_and_repair.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "submitted")
            self.assertEqual(receipt["changed_files"], 0)
            self.assertEqual(receipt["verification"]["status"], "no_changes")
            self.assertIsNone(audit["reflection"]["selected_revision"])
            attempt = audit["reflection"]["attempts"][0]
            self.assertEqual(attempt["write_paths"], ["game/doors.txt"])
            self.assertEqual(attempt["persisted_write_paths"], [])

    def test_reproduction_retries_when_all_observations_precede_a_wait(self):
        initial = {"steps": [{"observe": "world_time"}, {"wait": 4}]}
        corrected = {"steps": [{"observe": "world_time"}, {"wait": 4}, {"observe": "world_time"}]}
        turns = iter([action("godot_replay", **initial), action("godot_replay", **corrected),
                      report(summary="Measured world time after a wait", hypotheses=["clock"], probes=[], checks=[])])
        requests = []

        def complete(messages, **_):
            requests.append(messages)
            return Reply(json.dumps(next(turns)), "fixture", {})

        def replay(_workspace, args, _seconds):
            rows = [{"step": index, "node": ".", "property": "world_time", "physics_tick": index * 2,
                     "value": index / 30} for index, step in enumerate(args["steps"]) if "observe" in step]
            return json.dumps({"observations": rows})

        modules = Modules()
        modules.tools["godot_replay"] = Tool("Replay a fixed number of physics frames", False, replay,
                                            native=True, replay_observed=observed_after_step)
        with TemporaryDirectory() as folder:
            workspace = Workspace(Path(folder))
            harness = Harness(SimpleNamespace(engine="godot", prompt="Measure the game clock"), workspace,
                              SimpleNamespace(complete=complete), modules, Limits(), Path(folder))
            harness.stage("diagnose", {}, 3, start_with_replay=["godot_replay"])
        self.assertIn("replay_guidance", requests[1][-1]["content"])
        self.assertNotIn("replay_guidance", requests[2][-1]["content"])
        self.assertEqual(harness.native_calls, 2)

    def test_independent_reproduction_reserves_a_native_call_before_the_report(self):
        read = action("read", path="contract.txt")
        trace = action("godot_replay", steps=[{"wait": 1}, {"observe": "is_open"}])
        turns = iter([read, read, read, trace, report(summary="Measured the open state", checks=[
            {"observation_id": 3, "sample": 0, "purpose": "target", "expect": True},
        ])])
        requests = []

        def complete(messages, **_):
            requests.append(messages)
            return Reply(json.dumps(next(turns)), "fixture", {})

        def replay(_workspace, _args, _seconds):
            return json.dumps({"observations": [{"step": 1, "node": ".", "property": "is_open",
                                                 "physics_tick": 1, "value": False}]})

        modules = Modules()
        modules.tools["godot_replay"] = Tool("Replay the interaction", False, replay, native=True,
                                            replay_observed=observed_after_step)
        modules.replay_tools.add("godot_replay")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "contract.txt").write_text("The door should open", encoding="utf-8")
            task = SimpleNamespace(engine="godot", prompt="Open the door")
            harness = Harness(task, Workspace(root), SimpleNamespace(complete=complete), modules, Limits(), root,
                              reflection_policy="replay-review")
            result = harness.stage("reproduce", {}, 5, reserve_replay=["godot_replay"])
        self.assertNotIn("Use one of these replay tools", requests[1][0]["content"])
        self.assertIn("Use one of these replay tools", requests[2][0]["content"])
        self.assertIn("requires a native replay action", requests[3][-1]["content"])
        self.assertEqual(result["replay_events"], [3])
        self.assertEqual(harness.native_calls, 1)

    def test_last_diagnosis_turn_preserves_valid_observations(self):
        untyped = {**action("read", path="scene.tscn"), "purpose": "target", "expect": "is_open = true"}
        invalid = {**untyped, "select": "$.observations[0].value"}
        valid = {**untyped, "purpose": "regression"}
        report_with_bad_check = {"hypotheses": ["scene override"], "probes": [], "checks": [invalid, valid]}
        with self.assertRaisesRegex(ValueError, "JSON pointer"):
            evidence.prepare_diagnosis(report_with_bad_check)
        cleaned, rejected = evidence.prepare_diagnosis(report_with_bad_check, last_report_turn=True)
        self.assertEqual(cleaned["checks"], [valid])
        self.assertEqual([item["index"] for item in rejected["checks"]], [0])
        with self.assertRaisesRegex(ValueError, "JSON pointer"):
            evidence.validate_checks([invalid])

    def test_probe_selection_and_inconclusive_results(self):
        h = ["a", "b", "c", "d"]
        def proposed(keys):
            return {"tool": "inspect", "args": {}, "predictions": dict(zip(h, keys))}
        weak, strong = proposed(["x", "x", "x", "y"]), proposed(["x", "x", "y", "y"])
        plan = {"hypotheses": h, "probes": [weak, strong], "checks": []}
        evidence.validate(plan)
        self.assertEqual(evidence.probe(plan, "adaptive", 1, lambda _: (True, "y"))["remaining"], ["c", "d"])
        self.assertEqual(evidence.probe(plan, "fixed", 1, lambda _: (True, "y"))["remaining"], ["d"])
        for result in ((False, "x"), (True, "x y"), (True, "?")):
            self.assertEqual(evidence.probe(plan, "adaptive", 2, lambda _: result)["remaining"], h)
        self.assertEqual(evidence.probe(plan, "off", 2, self.fail)["trace"], [])


if __name__ == "__main__":
    unittest.main()
