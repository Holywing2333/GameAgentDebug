"""Exercise trace projection, attribution and guided repair without model or engine access."""

import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.providers import ProviderError, Reply
from gameplay_agent.replay_review import InteractionReplay, index_baseline
from gameplay_agent.trajectory import export, project, tokens
from gameplay_agent.workspace import Workspace
from test_gameplay_harness import action, report
from test_gameplay_godot import FIXTURE
from test_gameplay_reflection import run_case


class TrajectoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.game = self.root / "game"
        self.game.mkdir()
        (self.game / "rules.txt").write_text("A=closed\nB=open\n", encoding="utf-8")
        self.prompt = self.root / "task.txt"
        self.prompt.write_text("open A, preserve B", encoding="utf-8")

    def test_cli_rollback_input_reconstruction_and_observation_edges(self):
        run = self.root / "run"
        read = action("read", path="rules.txt")
        turns = [report(hypotheses=["local"], probes=[], checks=[
            {**read, "purpose": "target", "expect": "A=open"},
            {**read, "purpose": "regression", "expect": "B=open"}]),
            action("edit", path="rules.txt", old="A=closed\nB=open", new="A=open\nB=closed"),
            report(summary="incorrect shared edit"),
            action("edit", path="rules.txt", old="A=closed", new="A=open"),
            report(summary="scoped edit"), report(revise=False)]
        audit, usage, requests = run_case(self.game, self.prompt, run, "evidence", turns,
                                          "--guided-repair", "--trace-prompts")
        self.assertEqual(audit["reflection"]["selected_revision"], 1)
        handoff = json.JSONDecoder().raw_decode(requests[3]["messages"][1]["content"])[0]["handoff"]
        failed = handoff["retry_guidance"]["prior_attempts"][0]
        self.assertEqual(failed["failed"], [1])
        self.assertTrue(failed["rolled_back"])
        summary = json.loads((run / "trajectory.json").read_bytes())
        self.assertEqual(summary["totals"]["input"], usage["totals"]["input_tokens"])
        self.assertEqual(summary["totals"]["output"], usage["totals"]["output_tokens"])
        self.assertEqual(summary["tools"], 5)
        self.assertEqual(summary["stages"]["repair"]["calls"], 4)
        html = (run / "trajectory.html").read_text(encoding="utf-8")
        self.assertNotIn("fixture-local-only", html)
        data = project(run)
        rows = {r["id"]: r for r in data["rows"]}
        reads = []
        for r in rows.values():
            if r["kind"] == "model":
                self.assertEqual([data["messages"][key] for key in r["data"]["messages"]],
                                 requests[r["call"] - 1]["messages"])
            if r["kind"] == "tool":
                if r["label"] == "edit":
                    self.assertEqual(rows[r["parent"]]["kind"], "model")
                    self.assertEqual(r["call"], [2, 4][r["attempt"]])
                else:
                    self.assertEqual(r["stage"], "checks")
                    self.assertIsNone(r["call"])
            if r["kind"] == "check_results":
                i, j = r["data"]["observation_ids"]
                self.assertEqual(i, j)
                reads.append(i)
        self.assertEqual(len(set(reads)), 3)

    def test_projection_pairs_inverse_link_deltas_from_actual_results(self):
        a = ["switch", "out", "light", "on"]
        b = ["switch", "out", "light", "off"]
        c = ["switch", "other", "light", "off"]

        def write(removed, added, graph="G", path="a.asset", **extra):
            return dict(kind="tool_call", tool="bp_edit", args={"path": path, "patch": {}},
                        ok=True, output=json.dumps(dict(graph=graph, removed=removed, added=added)), **extra)

        events = [dict(kind="tool_start", tool="bp_edit", isolated=False),
                  write([a], [b, c], parent=1),
                  write([b, c], [a], graph="Other"),
                  write([b, c], [a], path="b.asset"),
                  write([b, c], [a], isolated=True),
                  write([], []), write([c, b], [a]), write([a], [b, c]),
                  dict(kind="reflection_decision", rolled_back=True, route="undo"),
                  write([b, c], [a]), write([["truncated"]], []), write([a], [b, c])]
        (self.root / "events.jsonl").write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
        data = project(self.root)
        rows = {r["id"]: r for r in data["rows"]}
        self.assertEqual(data["summary"]["reverse_edits"], 2)
        self.assertEqual(rows[1]["reversed_by"], 7)
        self.assertEqual((rows[7]["reverses"], rows[7]["reversed_by"]), (1, 8))
        self.assertEqual(rows[8]["reverses"], 7)
        self.assertEqual([item["id"] for item in data["summary"]["issues"]], [7, 8, 9])
        self.assertIn("连线", rows[7]["issue"])

    def test_text_pairs_respect_anchor_failures_and_branch_boundaries(self):
        def edit(old, new, start=3, ok=True):
            return dict(kind="tool_call", tool="edit", ok=ok, args=dict(
                path="settings.txt", start=start, old=old, new=new))
        events = [edit("a\r\n", "b"), edit("b", "a\n", start=4), edit("b", "a\n", ok=False),
                  edit("b", "a\n"), edit("x", "y"), edit("a\n", "b"),
                  dict(kind="reflection_decision", rolled_back=True, route="undo"), edit("b", "a\n")]
        (self.root / "events.jsonl").write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
        data = project(self.root)
        self.assertEqual(data["summary"]["reverse_edits"], 1)
        self.assertEqual(data["rows"][3]["reverses"], 1)
        self.assertIn("文本", data["rows"][3]["issue"])
        self.assertEqual(data["summary"]["tools"], 7)

    def test_protected_native_slot_under_identical_calls(self):
        plugin = self.root / "engine.py"
        plugin.write_text('''from gameplay_agent.harness import Tool
def register(modules):
    def run(ws, args, timeout):
        return ws.path("rules.txt").read_text()
    modules.tools["engine"] = Tool("read state", False, run, native=True)
''', encoding="utf-8")
        spec = action("engine")
        turns = [report(hypotheses=["local"], probes=[], checks=[
            {**spec, "purpose": "target", "expect": "A=open"},
            {**spec, "purpose": "regression", "expect": "B=open"}]),
            spec, action("edit", path="rules.txt", old="A=closed", new="A=open"),
            report(summary="scoped edit"), report(revise=False)]
        for guided in (False, True):
            run = self.root / str(guided)
            audit, usage, requests = run_case(self.game, self.prompt, run, "evidence", turns,
                                              "--plugin", str(plugin), "--max-native-calls", "2",
                                              "--max-revisions", "0", *(["--guided-repair"] if guided else []))
            self.assertEqual(usage["native_calls"], 2)
            self.assertEqual(usage["calls"], 5)
            self.assertEqual([r["matched"] for r in audit["after"]], [True, True] if guided else [None, None])
            data = project(run)
            self.assertEqual(data["messages"], {})
            self.assertEqual(data["summary"]["native"], 2)
            if guided:
                self.assertIn("Reserved 1 engine calls", requests[2]["messages"][-1]["content"])
                self.assertTrue(any(r["kind"] == "probe_deferred" for r in data["rows"]))

    @unittest.skipUnless(os.getenv("GAMEPLAY_TEST_LINUX_GODOT"), "needs isolated native Godot")
    def test_guided_native_pair_preserves_a_fresh_replay(self):
        door = self.root / "door"
        shutil.copytree(FIXTURE, door)
        scene = door / "world.tscn"
        anchor = '[node name="door_a" parent="." instance=ExtResource("2_gate")]'
        faulty = anchor + "\nopens_on_use = false"
        scene.write_text(scene.read_text(encoding="utf-8").replace(anchor, faulty), encoding="utf-8")
        replay = action("godot_replay", scene="res://world.tscn", steps=[
            {"call": "take_key", "args": ["player"]},
            *({"call": "use_door", "args": ["player", name]} for name in ("door_a", "door_b")),
            {"wait": 1}, {"observe": ["door_a:is_open", "door_b:is_open"]},
        ])
        turns = [report(hypotheses=["override"], probes=[], checks=[]), replay,
                 report(checks=[{"observation_id": 1, "sample": i, "purpose": purpose, "expect": True}
                                for i, purpose in enumerate(("target", "regression"))]),
                 replay, action("edit", path="world.tscn", old=faulty, new=anchor + "\nopens_on_use = true"),
                 report(summary="edit"), report(revise=False)]
        for guided in (False, True):
            run = self.root / str(guided)
            audit, usage, _ = run_case(door, self.prompt, run, "replay-review", turns,
                                       "--godot-bin", os.environ["GAMEPLAY_TEST_LINUX_GODOT"],
                                       "--max-native-calls", "2", "--max-revisions", "0",
                                       *(["--guided-repair"] if guided else []))
            self.assertEqual(usage["calls"], 7)
            self.assertEqual(usage["native_calls"], 2)
            self.assertEqual([r["matched"] for r in audit["before"]], [False, True])
            self.assertEqual([r["matched"] for r in audit["after"]], [True, True] if guided else [None, None])
            self.assertEqual(project(run)["summary"]["native"], 2)

    def test_nested_tool_and_failed_request(self):
        modules = Modules()

        def nested(h, args, timeout):
            return h.observe(action("read", path="rules.txt"))[1]

        modules.tools["nested"] = Tool("nested", False, nested, contextual=True)
        responses = iter([Reply(json.dumps(action("nested")), "local", {"completion_tokens": 4})])

        def complete(*args, **kwargs):
            response = next(responses, None)
            if response is None:
                raise ProviderError("offline")
            return response

        h = Harness(SimpleNamespace(engine="test", prompt="private task"), Workspace(self.game),
                    SimpleNamespace(complete=complete), modules, Limits(), self.root)
        with self.assertRaises(ProviderError):
            h.stage("diagnose", {}, 3)
        data = project(self.root)
        outer, inner = [r for r in data["rows"] if r["kind"] == "tool"]
        self.assertEqual(inner["parent"], outer["id"])
        self.assertEqual(outer["call"], 1)
        self.assertEqual(data["summary"]["calls"], 2)
        self.assertEqual(data["summary"]["known"], {"output": 1})
        self.assertTrue(any(i["reason"] == "offline" for i in data["summary"]["issues"]))
        self.assertNotIn("private task", (self.root / "events.jsonl").read_text(encoding="utf-8"))
        self.assertFalse(h.trace.context)

    def test_baseline_archive_is_scoped_and_does_not_modify_the_audit(self):
        record = {"observation_id": 4, "tool": "read", "location": {"path": "rules.txt"},
                  "excerpt": "x" * 600 + " pre-edit"}
        handoff = {"diagnosis": {"progression_audit": {"observations": [record]}}}
        projected, archive = index_baseline(handoff)
        self.assertNotIn("pre-edit", json.dumps(projected))
        self.assertIn("pre-edit", json.dumps(handoff))
        self.assertEqual(archive[4], record)
        turns = iter([action("read_baseline", observation_id=4), report(revise=False)])
        requests = []

        def complete(messages, **kwargs):
            requests.append(messages)
            return Reply(json.dumps(next(turns)), "local", {})

        h = Harness(SimpleNamespace(engine="test", prompt="task"), Workspace(self.game),
                    SimpleNamespace(complete=complete), Modules(), Limits(), self.root, guided_repair=True)
        h.stage("review", handoff, 2)
        self.assertIn("pre-edit", requests[1][-1]["content"])
        self.assertNotIn("read_baseline", h.modules.tools)

    def test_guided_replay_retries_bad_input_without_weakening_the_gate(self):
        from gameplay_agent.godot import INPUT_EXAMPLE, planned_interaction
        modules = Modules()
        modules.replay_tools.add("engine")
        modules.tools["engine"] = Tool("engine", False, self.fail, native=True, interaction=InteractionReplay(
            planned_interaction, self.fail, input_example=INPUT_EXAMPLE))
        passive = action("engine", scene="res://level.tscn", steps=[{"wait": 2}, {"observe": "name"}])
        turns = iter([action("read", path="rules.txt"), *([passive] * 4), report(checks=[])])
        requests = []

        def complete(messages, **kwargs):
            requests.append(messages)
            return Reply(json.dumps(next(turns)), "local", {})

        h = Harness(SimpleNamespace(engine="godot", prompt="task"), Workspace(self.game),
                    SimpleNamespace(complete=complete), modules, Limits(), self.root,
                    reflection_policy="interaction-review", guided_repair=True)
        h.stage("reproduce", {}, 6, reserve_replay={"engine"})
        self.assertIn(INPUT_EXAMPLE, requests[1][0]["content"])
        self.assertIn("Return a replay tool action now", requests[2][-1]["content"])
        self.assertEqual(h.native_calls, 0)
        self.assertEqual(h.protocol_usage["rejected_replies"], 4)

    def test_repeated_read_links_require_matching_revision_output_and_explicit_call(self):
        spec = dict(kind="tool_call", call=2, tool="read", args={"path": "rules.txt", "limit": 2},
                    output="A=closed", evidence_revision=0, ok=True)
        events = [spec, {**spec, "call": 3, "stage": "review", "args": {"limit": 2, "path": "rules.txt"}},
                  {**spec, "call": 4, "evidence_revision": 1}, {**spec, "call": None},
                  {**spec, "call": 5, "ok": False}, {**spec, "call": 6, "output": "changed"},
                  {**spec, "call": 7, "isolated": True}, {**spec, "call": 8, "evidence_revision": None}]
        (self.root / "events.jsonl").write_text("\n".join(map(json.dumps, events)))
        data = project(self.root)
        self.assertEqual(data["summary"]["repeated_reads"], 1)
        self.assertEqual(data["rows"][0]["same_reads"], [2])
        self.assertEqual(data["rows"][1]["same_read_as"], 1)
        self.assertEqual(data["summary"]["tools"], len(events))

    def test_legacy_incomplete_log_and_script_escaping(self):
        bad = "</script><script>alert(1)</script>"
        events = [{"kind": "model_request", "call": 1, "stage": "repair", "t": 0},
                  {"kind": "model_reply", "call": 1, "usage": {"prompt_tokens": 20,
                    "prompt_cache_hit_tokens": 17, "completion_tokens": 10,
                    "completion_tokens_details": {"reasoning_tokens": 8}}, "t": 1},
                  {"kind": "tool_call", "tool": "read", "output": bad, "ok": False, "t": 2}]
        (self.root / "events.jsonl").write_bytes(("\n".join(map(json.dumps, events)) + "\n{").encode())
        summary = export(self.root)
        self.assertEqual(summary["totals"], {"input": 20, "output": 10, "cached": 17, "reasoning": 8})
        self.assertEqual([i["line"] for i in summary["issues"]], [3, 4])
        self.assertIsNone(project(self.root)["rows"][1]["parent"])
        self.assertNotIn(bad, (self.root / "trajectory.html").read_text(encoding="utf-8"))
        self.assertIsNone(tokens({"output_tokens": False})["output"])
        self.assertEqual(tokens({"input_tokens_details": {"cached_tokens": 0}})["cached"], 0)
