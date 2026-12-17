"""Run-local sharing, evidence validity and guided repair permissions."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import unittest

from gameplay_agent import role_handoff
from gameplay_agent.edit_delta import EditGuard
from gameplay_agent.evidence_graph import EvidenceGraph
from gameplay_agent.graph_sources import EXTRACTORS
from gameplay_agent.harness import Harness, Modules, Limits
from gameplay_agent.providers import Reply
from gameplay_agent.workspace import Workspace, WriteJournal


class HandoffTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workspace = Workspace(self.root)
        self.graph = EvidenceGraph(EXTRACTORS)
        self.path = "lobby.gd"
        source = ["# intro"] * 37 + ["var mode = 1", "func read():", "    if mode != current:",
                                    "        return false", "func notify():", "    mode = current"]
        (self.root / self.path).write_text("\n".join(source), encoding="utf-8")

    def capture(self, event, **kwargs):
        args = {"path": self.path, **kwargs}
        self.graph.capture(self.workspace, {"tool": "read", "args": args},
                           self.workspace.run("read", args, writable=False), event)

    def test_partial_and_overlapping_reads(self):
        self.capture(1, start=38, limit=3)
        self.capture(2, start=40, limit=4)
        view = role_handoff.collect(self.graph, {})["source"][0]
        self.assertEqual(view["observation_ids"], [1, 2])
        self.assertEqual(view["numbered_lines"].count("40: "), 1)
        self.assertIn("40:     if mode", view["numbered_lines"])
        self.assertEqual(role_handoff.provenance(role_handoff.collect(self.graph, {}))["observation_ids"], [1, 2])
        self.assertNotIn("# intro", view["numbered_lines"])
        self.assertEqual(view["guard_index"], [{"name": "mode", "condition_lines": [40],
                                                "possible_writes": [38, 43]}])
        self.assertNotIn("numbered_lines", json.dumps(self.graph.export()))

    def test_candidate_edit_and_rollback(self):
        self.capture(1, start=38)
        saved = self.graph.checkpoint()
        before = role_handoff.collect(self.graph, {})
        self.graph.invalidate(self.path)
        self.assertFalse(role_handoff.collect(self.graph, {}))
        (self.root / self.path).write_text("wrong branch", encoding="utf-8")
        self.capture(2)
        self.assertIn("wrong branch", str(role_handoff.collect(self.graph, {})))
        self.graph.restore(saved)
        self.assertEqual(role_handoff.collect(self.graph, {}), before)
        self.graph.invalidate(None)
        self.assertEqual(role_handoff.collect(self.graph, {}), {})

    def test_group_inputs_precede_any_edit_and_multiline_payload_is_explicit(self):
        before = "    air = available()\n    charge = counter()\n    clutch = active()"
        text = before + "\n    if clutch and air > low and charge >= reserve:\n        launch()"
        (self.root / self.path).write_text(text, encoding="utf8")
        self.capture(2, start=1, limit=2)
        self.capture(3, start=3)
        packet = role_handoff.collect(self.graph, {})
        group, = packet["joint_conditions"]
        self.assertEqual([r["name"] for r in group["inputs"]], ["air", "charge", "clutch"])
        self.assertEqual(role_handoff.provenance(packet)["observation_ids"], [2, 3])
        edit = {"path": self.path, "old": before, "new": before.replace("available", "sample").replace("counter", "count")}
        hint = role_handoff.joint_condition(self.graph, edit)
        self.assertEqual(hint["edited_names"], ["air", "charge"])
        self.assertEqual([x["name"] for x in hint["other_possible_inputs"]], ["clutch"])
        self.assertEqual(hint["definitions"][0]["replacement"], "    air = sample()")
        self.assertNotIn("replacement", hint["definitions"][2])
        self.graph.invalidate(self.path)
        self.assertIsNone(role_handoff.joint_condition(self.graph, edit))
        self.assertNotIn("joint_conditions", role_handoff.collect(self.graph, {}))

    def test_group_focus_respects_an_unread_interval(self):
        source = "a = read()\nb = select()\nreset()\nif a && b:\n    launch()"
        (self.root / self.path).write_text(source, encoding="utf8")
        self.capture(1, limit=2)
        self.capture(2, start=4)
        self.assertNotIn("joint_conditions", role_handoff.collect(self.graph, {}))

    def test_graph_keeps_direction_and_deduplicates(self):
        graph_spec = {"tool": "bp_graph", "args": {"path": self.path, "graph": "Main"}}
        rows = [{"id": "Out", "title": "Emit", "pins": [
            ["fire", "out", "", [{"node": "Recv", "pin": "trigger"}]]]}]
        for number in (1, 2):
            self.graph.capture(self.workspace, graph_spec, json.dumps(rows), number)
        packet = role_handoff.collect(self.graph, {})
        self.assertEqual(packet["blueprint"][0]["observations"], [
            {"observation_id": 2, "graph": "Main", "nodes": rows}])

    def test_connected_and_disconnected_edges_survive_as_distinct_evidence(self):
        for event, pin, connected in ((1, "trigger", True), (2, "cancel", False)):
            edge = dict(from_node="A", from_pin="out", to_node="B", to_pin=pin)
            args = dict(path=self.path, graph="Flow", edge=edge)
            self.graph.capture(self.workspace, {"tool": "bp_graph", "args": args},
                               json.dumps({"connected": connected}), event)
        packet = role_handoff.collect(self.graph, {})
        rows = packet["blueprint"][0]["observations"]
        self.assertEqual({r["edge"]["to_pin"]: r["connected"] for r in rows},
                         {"trigger": True, "cancel": False})
        self.assertEqual(role_handoff.provenance(packet)["observation_ids"], [1, 2])

    def test_graph_guidance_requires_enabled_structural_reader_and_binary_scope(self):
        task = SimpleNamespace(allowed_files={"Content/Map.UASSET"})
        modules = Modules()
        self.assertFalse(role_handoff.graph_only(task, modules))
        modules.tools["bp_graph"] = SimpleNamespace(require_target_selector=True)
        self.assertTrue(role_handoff.graph_only(task, modules))
        task.allowed_files.add("Mover.cpp")
        self.assertFalse(role_handoff.graph_only(task, modules))
        task.allowed_files.remove("Mover.cpp")
        modules.disabled.add("bp_graph")
        self.assertFalse(role_handoff.graph_only(task, modules))

    def test_cap_and_priority(self):
        for i in range(8):
            args = {"path": f"src{i}.cpp"}
            (self.root / args["path"]).touch()
            lines = "\n".join(f"{n}: " + "x" * 135 for n in range(1, 101))
            self.graph.capture(self.workspace, {"tool": "read", "args": args}, lines, i+1)
        packet = role_handoff.collect(self.graph, {"summary": "inspect src0.cpp"})
        self.assertLessEqual(len(json.dumps(packet, ensure_ascii=False, separators=(",", ":"))),
                             role_handoff.MAX_CHARS)
        self.assertEqual(packet["source"][0]["path"], "src0.cpp")

    def make_harness(self, answer, *, single=False, guided=True):
        self.messages = []
        def complete(messages, **options):
            self.messages.append(messages)
            return Reply(json.dumps(answer), "local", {})
        modules = Modules()
        modules.graph = self.graph
        task = SimpleNamespace(engine="custom", prompt="Fix controller", writable=lambda path: True)
        return Harness(task, self.workspace, SimpleNamespace(complete=complete), modules, Limits(), self.root,
                       single=single, guided_repair=guided)

    def test_unshared_modes_and_blind_objective(self):
        self.capture(1)
        for name, single, guided in (("repair", True, True), ("repair", False, False),
                                     ("interaction_objective", False, True)):
            harness = self.make_harness({"report": {"summary": "done"}}, single=single, guided=guided)
            harness.stage(name, {}, 1, allow_incomplete=True)
            self.assertNotIn("role_evidence", self.messages[0][1]["content"])

    def test_guided_explicit_last_edit_and_fresh_review(self):
        self.capture(1)
        action = {"tool": "edit", "args": {"path": self.path, "old": "var mode = 1", "new": "var mode = 2"}}
        h = self.make_harness(action)
        h.write_journal = WriteJournal(self.workspace, None)
        h.stage("repair", {}, 1, allow_incomplete=True)
        self.assertIn("role_evidence", self.messages[0][1]["content"])
        self.assertNotIn("var mode = 1", (self.root/self.path).read_text(encoding="utf-8"))
        self.assertFalse(role_handoff.collect(self.graph, {}))
        h = self.make_harness(action)
        h.stage("review", {}, 1, allow_incomplete=True)
        self.assertNotIn("role_evidence", self.messages[0][1]["content"])
        self.assertIn("var mode = 2", (self.root/self.path).read_text(encoding="utf-8"))

    def test_late_edit_after_last_lookup(self):
        self.capture(1)
        action = {"tool": "edit", "args": {"path": self.path, "old": "var mode = 1", "new": "var mode = 2"}}
        replies = iter([{"tool": "read", "args": {"path": self.path}}, action])
        h = self.make_harness(None)
        h.provider.complete = lambda messages, **kwargs: Reply(json.dumps(next(replies)), "local", {})
        h.write_journal = WriteJournal(self.workspace, None)
        h.stage("repair", {}, 2, allow_incomplete=True)
        self.assertEqual(h.calls, 2)
        self.assertIn("var mode = 2", (self.root/self.path).read_text(encoding="utf-8"))

    def test_failed_write_does_not_lose_last_budgeted_edit(self):
        self.capture(1)
        def edit(old):
            return {"tool": "edit", "args": {"path": self.path, "old": old, "new": "var mode = 2"}}
        replies = iter([edit("not present"), edit("var mode = 1")])
        h = self.make_harness(None)
        h.provider.complete = lambda messages, **kwargs: Reply(json.dumps(next(replies)), "local", {})
        h.write_journal = WriteJournal(self.workspace, None)
        h.stage("repair", {}, 2, allow_incomplete=True)
        self.assertEqual(h.calls, 2)
        self.assertIn("var mode = 2", (self.root/self.path).read_text(encoding="utf-8"))

    def test_inverse_requires_an_explicit_repeat_not_an_automatic_revert(self):
        self.check_inverse(single=False)

    def test_single_gets_the_same_inverse_warning(self):
        self.check_inverse(single=True)

    def check_inverse(self, *, single):
        before, after = "var mode = 1", "var mode = 2"
        def replace(a, b):
            return {"tool": "edit", "args": {"path": self.path, "old": a, "new": b}}
        replies = iter([replace(before, after), replace(after, before), replace(after, before)])
        h = self.make_harness(None, single=single)
        seen = []
        def respond(messages, **kwargs):
            seen.append((self.root/self.path).read_text(encoding="utf-8"))
            return Reply(json.dumps(next(replies)), "local", {})
        h.provider.complete = respond
        h.write_journal = WriteJournal(self.workspace, None)
        h.stage("repair", {}, 3, allow_incomplete=True)
        self.assertIn(before, seen[0])
        self.assertIn(after, seen[1])
        self.assertIn(after, seen[2])
        self.assertIn(before, (self.root/self.path).read_text(encoding="utf-8"))
        trace = [json.loads(line) for line in (self.root/"events.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["observation_ids"] for row in trace if row["kind"] == "reverse_edit_warning"], [[1]])
        self.assertEqual(sum(row["kind"] == "tool_call" for row in trace), 2)
        self.assertEqual(h.calls, 3)

    def test_graph_guard_compares_observed_link_changes(self):
        def link(port):
            return {"from_node": "Signal", "from_pin": "go", "to_node": "Handler", "to_pin": port}
        def patch(left, right):
            return {"tool": "bp_edit", "args": {"path": "actor.uasset", "patch": {
                "graph": "Flow", "remove_links": [link(left)], "add_links": [link(right)]}}}
        guard = EditGuard()
        guard.record(patch("A", "B"), json.dumps({"graph": "Flow",
            "removed": [["Signal", "go", "Handler", "A"]], "added": [["Signal", "go", "Handler", "B"]]}), 8)
        self.assertIsNone(guard.check(patch("B", "C")))
        self.assertEqual(guard.check(patch("B", "A")), 8)
        self.assertIsNone(guard.check(patch("B", "A")))
        extra = patch("B", "A")
        extra["args"]["patch"]["add_nodes"] = [{"id": "N", "function": "Fn"}]
        self.assertIsNone(guard.check(extra))
        guard.record({"tool": "create", "args": {"path": "Other"}}, "ok", 9)
        self.assertIsNone(guard.check(patch("B", "A")))

    def test_trajectory_graph_activity_distinguishes_query_and_transfer(self):
        from gameplay_agent.trajectory import project
        events = [
            {"kind": "tool_start", "eid": 1, "tool": "query_evidence", "args": {}},
            {"kind": "tool_call", "eid": 2, "tool": "query_evidence", "ok": True, "parent": 1},
            {"kind": "tool_call", "eid": 3, "tool": "query_evidence", "ok": False, "output": "bad request"},
            {"kind": "role_evidence", "eid": 4, "observation_ids": [12], "chars": 64},
        ]
        (self.root/"events.jsonl").write_text("\n".join(map(json.dumps, events))+"\n", encoding="utf-8")
        view = project(self.root)
        self.assertEqual(view["summary"]["graph"], {"queries": 2, "successful_queries": 1,
                                                    "handoffs": 1, "chars": 64})


if __name__ == "__main__":
    unittest.main()
