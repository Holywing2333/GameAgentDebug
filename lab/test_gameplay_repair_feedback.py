"""Offline checks for retry evidence, cross-file handoffs and native edit preflight."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gameplay_agent import blueprint_plan, evidence, role_handoff
from gameplay_agent.blueprint import Blueprint
from gameplay_agent.evidence_graph import EvidenceGraph
from gameplay_agent.graph_sources import EXTRACTORS
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.providers import Reply
from gameplay_agent.trajectory import project
from gameplay_agent.workspace import Workspace, WriteJournal


class RepairFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.game = self.root / "game"
        self.game.mkdir()
        self.ws = Workspace(self.game)
        self.graph = EvidenceGraph(EXTRACTORS)
        self.modules = Modules()
        self.modules.graph = self.graph
        task = SimpleNamespace(engine="custom", prompt="Enable motion", writable=lambda p: True)
        self.h = Harness(task, self.ws, None, self.modules, Limits(calls=16, native_calls=4), self.root,
                         guided_repair=True)
        self.file = self.game / "switch.cs"
        self.file.write_text("bool active = false;\n", encoding="utf-8")
        self.read = {"tool": "read", "args": {"path": self.file.name}}
        self.edit = {"tool": "edit", "args": {"path": self.file.name, "old": "false", "new": "true"}}

    def test_failed_or_noop_edit_does_not_flush_live_evidence(self):
        self.h.write_journal = WriteJournal(self.ws, None)
        self.assertTrue(self.h.observe(self.read)[0])
        saved = self.graph.checkpoint()
        for old, new, ok in [("missing", "true", False), ("false", "false", True)]:
            edit = {"tool": "edit", "args": dict(self.edit["args"], old=old, new=new)}
            self.assertEqual(self.h.observe(edit, writable=True)[0], ok)
            self.assertEqual(self.graph.checkpoint(), saved)
        self.assertTrue(self.h.observe(self.edit, writable=True)[0])
        self.assertFalse(self.graph.batches)
        self.assertEqual(self.graph.revision, 1)

    def test_last_decision_and_failure_context_do_not_require_a_graph(self):
        self.h.graph = None
        self.h.single = True
        requests = []
        responses = iter([dict(self.edit, args=dict(self.edit["args"], old="missing")), self.edit])

        def complete(messages, **kwargs):
            requests.append(messages)
            return Reply(json.dumps(next(responses)), "test", {})
        self.h.provider = SimpleNamespace(complete=complete)
        self.h.write_journal = WriteJournal(self.ws, None)
        self.h.stage("repair", {}, 2, allow_incomplete=True)
        self.assertEqual(self.h.calls, 2)
        self.assertIn("editor action", requests[-1][0]["content"])
        self.assertIn("blocker", requests[-1][0]["content"])
        self.assertIn("Stale edit", self.h.repair_failures[0]["reason"])
        self.assertEqual(self.h.write_journal.changed_paths, [self.file.name])
        self.assertTrue(any(r["kind"] == "repair_checkpoint" for r in project(self.root)["rows"]))

    def test_partial_write_invalidates_even_on_exception(self):
        self.h.observe(self.read)

        def broken(workspace, args, timeout):
            workspace.path(args["path"], writing=True).write_text("partial")
            raise ValueError("partial save")
        self.modules.tools["save"] = Tool("fixture", True, broken, single_destination=True)
        self.assertFalse(self.h.observe(dict(self.read, tool="save"), writable=True)[0])
        self.assertFalse(self.graph.batches)
        self.assertEqual(self.graph.revision, 1)

    def test_cross_file_cues_require_one_visible_declaration(self):
        for name, data in (("caller.cs", "device.Advance();"), ("motor.cs", "public void Advance() {}")):
            (self.game/name).write_text(data)
            self.h.observe({"tool": "read", "args": {"path": name}})
        view = role_handoff.collect(self.graph, {})
        cue, = view["possible_calls"]
        self.assertEqual(cue["called_at"], ["caller.cs", 1])
        self.assertEqual(cue["declared_at"], ["motor.cs", 1])
        self.assertEqual(cue["observation_ids"], [1, 2])
        (self.game/"other.cs").write_text("public void Advance() {}")
        self.h.observe({"tool": "read", "args": {"path": "other.cs"}})
        self.assertNotIn("possible_calls", role_handoff.collect(self.graph, {}))
        self.graph.invalidate("other.cs")
        self.graph.invalidate("motor.cs")
        self.assertNotIn("possible_calls", role_handoff.collect(self.graph, {}))

    def test_handoff_traces_conditional_carryover_only_on_current_observations(self):
        path = self.game/"sound.gd"
        path.write_text("""var volume := 1.0
func render(override_on: bool, fade: float):
    var actual = fade * scale if override_on else volume * scale
    if override_on:
        volume = fade
    output(actual)
""")
        self.h.observe({"tool": "read", "args": {"path": path.name}})
        packet = role_handoff.collect(self.graph, {})
        lead, = packet["state_carryover"]
        self.assertEqual((lead["condition"], lead["field"], lead["override"]), ("override_on", "volume", "fade"))
        self.assertIn("ordinary step", role_handoff.guidance(packet))
        self.assertEqual(role_handoff.provenance(packet)["state_carryover"], 1)
        self.assertEqual(lead["observation_ids"], [self.h.observation_id])
        self.graph.invalidate(path.name)
        self.assertNotIn("state_carryover", role_handoff.collect(self.graph, {}))

    def test_carryover_skips_incomplete_or_unrelated_writes(self):
        def inspect(text):
            source = {i: (line, 34) for i, line in enumerate(text.splitlines(), 1) if line != "unread"}
            return role_handoff._state_carryover({"audio.cpp": source}, {})
        code = "float v = duck ? gain : this->volume;\nif (duck) {\n    this->volume = gain;\n}"
        self.assertEqual(inspect(code)[0]["field"], "volume")
        for broken in [code.replace("if (duck)", "if (muted)"), code.replace("this->", ""),
                       code.replace("= gain;", "= reset;"), code.replace("\nif", "\nunread\nif"),
                       code.replace("this->volume;", "gain;")]:
            self.assertEqual(inspect(broken), [])

    def test_handoff_links_a_guarded_result_to_a_separate_writer(self):
        source = self.game / "meter.cs"
        source.write_text("""public int Value() {
    if (generation != seen) {
        reading = Compute();
    }
    return reading;
}
public void Publish() {
    seen = generation;
}
""")
        self.h.observe({"tool": "read", "args": {"path": source.name}})
        packet = role_handoff.collect(self.graph, {})
        flow, = packet["guard_dependencies"]
        self.assertEqual((flow["condition_field"], flow["returned_field"]), ("seen", "reading"))
        self.assertEqual((flow["reader"], flow["other_writer"]), ("Value", "Publish"))
        old = source.read_text().split("public void")[0]
        edit = dict(path=source.name, old=old, new=old.replace("reading =", "seen = generation;\n        reading ="))
        _, note = role_handoff.unchanged_guard(packet, edit)
        self.assertIn("Publish", note)
        self.assertIn("reading", note)
        inverse = old.replace("generation != seen", "seen == generation").replace(
            "reading = Compute();", "return reading;").replace("    }\n", "    }\n    reading = Compute();\n")
        warning = role_handoff.unchanged_guard(packet, dict(edit, new=inverse))
        self.assertIn("early return", warning[1])
        for corrected in (inverse.replace("return reading;", "return Compute();"),
                          inverse.replace("seen == generation", "seen == invalid"),
                          inverse.replace("return reading;", "reading = Compute();\n        return reading;")):
            self.assertIsNone(role_handoff.unchanged_guard(packet, dict(edit, new=corrected)))
        self.assertIsNone(role_handoff.unchanged_guard(packet, dict(edit, path="other.cs")))
        self.assertIsNone(role_handoff.unchanged_guard(packet, dict(edit, new=old.replace("return reading;", "return Compute();"))))
        self.assertIsNone(role_handoff.unchanged_guard({}, edit))
        self.assertIn(self.h.observation_id, role_handoff.provenance(packet)["observation_ids"])
        self.assertLessEqual(role_handoff.provenance(packet)["chars"], role_handoff.MAX_CHARS)
        self.graph.invalidate(source.name)
        self.assertNotIn("guard_dependencies", role_handoff.collect(self.graph, {}))
        self.h.observe({"tool": "read", "args": {"path": source.name, "limit": 2}})
        self.h.observe({"tool": "read", "args": {"path": source.name, "start": 4}})
        self.assertNotIn("guard_dependencies", role_handoff.collect(self.graph, {}))

    def test_source_target_must_describe_a_desired_postcondition(self):
        symptom = dict(self.read, purpose="target", expect="active = false")
        desired = dict(symptom, expect="active = true")
        guard = dict(self.read, purpose="regression", expect="bool active")
        self.assertIn("already passes", self.h._preflight_checks([symptom, guard])[0]["reason"])
        self.assertFalse(self.h._preflight_checks([desired, guard]))
        self.assertFalse(self.h._preflight_checks([symptom, desired, guard]))
        self.assertFalse(self.h.observation_id)
        self.assertEqual(self.file.read_text(), "bool active = false;\n")
        self.assertEqual(symptom["expect"], "active = false")

    def test_reconsider_only_untouched_cached_self_authored_targets(self):
        self.modules.tools["links"] = Tool("links", False, self.fail, native=True,
            validate_check=lambda ws, spec: spec["expect"] == (spec["args"]["edge"] == "left"))
        old = dict(tool="links", args={"edge":"left"}, select="/present", purpose="target", expect=True)
        neighbor = dict(old, args={"edge":"right"}, purpose="regression", expect=False)
        plan = dict(checks=[old, neighbor])
        self.h.review = True
        self.h.stage = lambda *a, **kw: {"changes":[{"id":"T1","expect":False,"reason":"Remove obsolete link"}]}
        self.h._review_check_intent(plan)
        self.assertEqual(plan["checks"], [dict(old, expect=False), neighbor])
        self.assertEqual(self.h.native_calls, 0)
        self.assertTrue(old["expect"])
        self.h.stage = self.fail
        self.h._review_check_intent(plan)
        plan["checks"] = [old, neighbor]
        self.h.developer_checks = [neighbor]
        self.h._review_check_intent(plan)
        self.assertEqual(plan["checks"], [old, neighbor])
        self.h.developer_checks = []
        for reply in ([{"id":"T1","expect":"false","reason":"Wrong type"}],
                      [{"id":"T2","expect":True,"reason":"Never alter a regression"}],
                      [{"id":"T1","expect":False}], [None]):
            self.h.stage = lambda *a, **kw: {"changes":reply}
            self.h._review_check_intent(plan)
            self.assertEqual(plan["checks"], [old, neighbor])
        plan["checks"].append(dict(old, purpose="regression"))
        self.h.stage = lambda *a, **kw: {"changes":[{"id":"T1","expect":False,"reason":"Conflicting check"}]}
        self.h._review_check_intent(plan)
        self.assertEqual(plan["checks"][0], old)

    def test_guard_alert_reads_the_live_graph_and_allows_confirmation(self):
        body = ("func total():\n    if revision != previous:\n        value = compute()\n    return value\n")
        src = self.game/"meter.gd"
        original = body + "func receive():\n    previous = revision\n"
        action = {"tool":"edit", "args":{"path":src.name, "old":body,
                  "new":body.replace("value = compute()", "previous = revision\n        value = compute()")}}
        for graph, single, count in [(True, False, 2), (True, True, 2), (False, False, 1)]:
            src.write_text(original)
            m = Modules()
            if graph:
                m.graph = EvidenceGraph(EXTRACTORS)
            task = SimpleNamespace(engine="custom", writable=lambda p: True, prompt="Refresh the total.")
            actions = iter([action]*count + [{"report":{"summary":"saved"}}])
            provider = SimpleNamespace(complete=lambda *a, **kw: Reply(json.dumps(next(actions)), "test", {}))
            h = Harness(task, self.ws, provider, m, Limits(), self.root, guided_repair=True, single=single)
            h.observe({"tool":"read", "args":{"path":src.name}})
            h.stage("repair", {}, 4, allow_incomplete=True)
            self.assertIn("previous = revision\n        value", src.read_text())
            self.assertEqual(h.calls, count+1)
            self.assertEqual(h.observation_id, 2)

    def test_guard_that_never_passed_does_not_define_the_next_edit(self):
        guard = dict(self.read, purpose="regression", expect="automatic movement")
        self.assertTrue(self.h._preflight_checks([guard]))
        self.assertFalse(self.h._preflight_checks([dict(guard, expect="bool active")]))
        self.h.limits.revisions = 0
        handoffs = []

        def stage(name, handoff, allowance, **kwargs):
            if name == "diagnose":
                return dict(summary="inactive", checks=[guard], hypotheses=[], probes=[])
            if name == "repair":
                self.assertTrue(self.h.observe(self.edit, writable=True)[0])
                return dict(summary="saved")
            handoffs.append(handoff)
            return dict(revise=False)
        self.h.stage = stage
        state = self.h.execute()
        self.assertEqual(state["diagnosis"]["unconfirmed_guards"], [0])
        self.assertEqual(handoffs[0]["reflection_subgoal"]["subgoal"], "inspect_baseline_mismatch")
        self.assertEqual(evidence.verification(state["after"], before=state["before"])["status"], "checks_failed")
        self.assertTrue(any("原版未确认" in item["reason"] for item in project(self.root)["summary"]["issues"]))

    def test_developer_check_cannot_be_demoted_by_an_agent(self):
        guard = dict(self.read, purpose="regression", expect="safety threshold")
        self.h.developer_checks = [guard]
        self.h.limits.revisions = 0

        def stage(name, handoff, allowance, **kwargs):
            if name == "diagnose":
                return dict(checks=[], hypotheses=[], probes=[], unconfirmed_guards=[0])
            if name == "repair":
                self.h.observe(self.edit, writable=True)
            return dict(revise=False)
        self.h.stage = stage
        state = self.h.execute()
        self.assertNotIn("unconfirmed_guards", state["diagnosis"])
        self.assertEqual(state["reflection"]["attempts"][0]["route"], "repair_regression")


class BlueprintPreflightTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        editor = self.root / "Engine/Binaries/Win64/UnrealEditor-Cmd.exe"
        editor.parent.mkdir(parents=True)
        editor.touch()
        self.bp = Blueprint(self.root, self.root)
        self.asset = self.root / "Content/Actor.uasset"
        self.asset.parent.mkdir()
        self.asset.write_bytes(b"original")
        self.link = dict(from_node="Button", from_pin="pressed", to_node="Light", to_pin="enable")
        a = dict(name="pressed", direction="out", value="", type={"type": "exec"}, links=[])
        b = dict(name="enable", direction="in", value="", type={"type": "exec"}, links=[])
        self.nodes = [dict(id="Button", title="Press", pins=[a]), dict(id="Light", title="Light", pins=[b])]
        self.snapshot = {"graphs": [dict(name="Logic", nodes=self.nodes)]}
        self.bp.graphs[self.asset] = self.bp._signature(self.asset), self.snapshot
        self.ws = Workspace(self.root)

    def args(self, **operations):
        return dict(path="Content/Actor.uasset", patch=dict(graph="Logic", **operations))

    def test_bad_link_rejected_before_native_budget_and_cache_expires(self):
        modules = Modules()
        self.bp.register(modules)
        task = SimpleNamespace(writable=lambda p: True)
        h = Harness(task, self.ws, None, modules, Limits(native_calls=1), self.root)
        with patch("gameplay_agent.blueprint.subprocess.run", side_effect=AssertionError("native call")):
            for args in [self.args(add_links=[dict(self.link, from_pin="wrong")]),
                         self.args(remove_links=[self.link]),
                         self.args(add_links=[dict(self.link, to_node="missing")])]:
                self.assertFalse(h.observe(dict(tool="bp_edit", args=args), writable=True)[0])
            self.nodes[1]["pins"][0]["type"] = {"type": "number"}
            args = self.args(add_links=[self.link])
            ok, out = h.observe(dict(tool="bp_edit", args=args), writable=True)
            self.assertFalse(ok)
            self.assertIn("Execution and data", out)
            self.assertEqual(h.native_calls, 0)
        self.asset.write_bytes(b"different")
        self.assertTrue(self.bp._edit_requires_engine(self.ws, args))

    def test_reopen_rejects_silent_data_loss_even_with_intact_execution(self):
        from copy import deepcopy
        self.nodes[0]["pins"][0]["links"] = [{"node": "Light", "pin": "enable"}]
        self.nodes[1]["pins"][0]["links"] = [{"node": "Button", "pin": "pressed"}]
        self.nodes[0]["pins"].append(dict(name="shade", direction="out", type={"type": "number"},
                                          links=[{"node": "Light", "pin": "strength"}]))
        self.nodes[1]["pins"].append(dict(name="strength", direction="in", type={"type": "number"},
                                          links=[{"node": "Button", "pin": "shade"}]))
        edge = ("Button", "shade", "Light", "strength")
        receipt = dict(graph="Logic", removed=[], added=[])
        after = deepcopy(self.snapshot)
        self.assertFalse(blueprint_plan.lost_inputs(self.snapshot, after, receipt))
        after["graphs"][0]["nodes"][1]["pins"][1]["links"].clear()
        self.assertEqual(blueprint_plan.lost_inputs(self.snapshot, after, receipt), [edge])
        self.assertFalse(blueprint_plan.lost_inputs(self.snapshot, after, dict(receipt, removed=[edge])))
        outlet, inlet = after["graphs"][0]["nodes"]
        outlet["pins"][1]["name"] = "new_source"
        inlet["pins"][1]["links"] = [{"node": "Button", "pin": "new_source"}]
        receipt["added"] = [["Button", "new_source", "Light", "strength"]]
        self.assertFalse(blueprint_plan.lost_inputs(self.snapshot, after, receipt))

    def test_new_node_pins_are_left_to_native_editor(self):
        node = {"id": "New", "function": "/Script/Engine.SampleLibrary:Rotate"}
        args = self.args(add_nodes=[node], add_links=[dict(self.link, to_node="New")])
        prepared, key = self.bp._prepare_edit(self.ws, args)
        self.assertEqual(prepared["add_nodes"][0], node)
        self.bp.rejections[key] = "function unavailable"
        with self.assertRaisesRegex(ValueError, "already rejected"):
            self.bp._prepare_edit(self.ws, args)
        self.asset.write_bytes(b"second")
        self.assertTrue(self.bp._edit_requires_engine(self.ws, args))
        with self.assertRaisesRegex(ValueError, "alias"):
            self.bp._prepare_edit(self.ws, self.args(add_nodes=[node, node]))

    def test_shared_destination_guards_request_review_without_changing_checks(self):
        args = {"path":"audio.uasset", "graph":"Fade", "edge":dict(self.link)}
        target = dict(tool="bp_graph", purpose="target", args=args, select="/connected", expect=False)
        related = dict(args, edge=dict(self.link, to_pin="disable"))
        guard = dict(target, purpose="regression", args=related, expect=True)
        warning, = role_handoff.linked_guards([target, guard])
        self.assertEqual(warning["index"], 1)
        self.assertIn("disable", warning["reason"])
        self.assertTrue(guard["expect"])
        for other in (dict(related, graph="Another"), dict(related, path="music.uasset"),
                      dict(related, edge=dict(self.link, to_node="Other", to_pin="gain")), args):
            self.assertFalse(list(role_handoff.linked_guards([target, dict(guard, args=other)])))

    def test_branch_context_uses_only_live_cached_pages_after_narrow_reads(self):
        pin = self.nodes[0]["pins"][0]
        pin["links"].append({"node":"Light", "pin":"enable"})
        self.nodes[0]["pins"].append(dict(pin, name="released"))
        m = Modules()
        self.bp.register(m)
        task = SimpleNamespace(engine="unreal", prompt="Check the lamp.", writable=lambda p:True,
                               allowed_files=("Content/Actor.uasset",))
        h = Harness(task, self.ws, None, m, Limits(), self.root, guided_repair=True)
        args = dict(path=task.allowed_files[0], graph="Logic", edge=self.link)
        h.diagnostic_observations.append(dict(tool="bp_graph", location=args))
        context = role_handoff.branch_context(h, [])
        self.assertEqual(context["planning"]["convergent_exec"][0]["from"], "Button")
        self.assertEqual(h.native_calls, 0)
        self.assertEqual(context["observation_id"], 1)
        self.asset.write_bytes(b"new version")
        self.assertIsNone(role_handoff.branch_context(h, [dict(tool="bp_graph", args=args)]))
        self.assertEqual(h.native_calls, 0)
        self.assertEqual(h.observation_id, 1)

    def test_preflight_graph_location_survives_withdrawn_assertion_but_expires_on_change(self):
        pin = self.nodes[0]["pins"][0]
        pin["links"] = [dict(node="Light", pin="enable")]
        self.nodes[0]["pins"].append(dict(pin, name="released"))
        self.nodes[1]["pins"][0]["links"] = [dict(node="Button", pin=k) for k in ("pressed","released")]
        self.bp.graphs.clear()
        def load(ws, args, timeout):
            self.bp.graphs[self.asset] = self.bp._signature(self.asset), self.snapshot
            return self.bp.page(self.snapshot, args, self.bp.catalog)
        task = SimpleNamespace(engine="unreal", prompt="Check light.", writable=lambda p: True,
                               allowed_files=("Content/Actor.uasset",))
        modules = Modules()
        with patch.object(self.bp, "invoke", side_effect=load):
            self.bp.register(modules)
        h = Harness(task, self.ws, None, modules, Limits(native_calls=4), self.root, guided_repair=True)
        args = dict(path=task.allowed_files[0], graph="Logic", edge=self.link)
        spec = dict(tool="bp_graph", args=args, purpose="target", select="/connected", expect=True)
        h._sample_structural_target([spec])
        self.assertEqual(h.diagnostic_observations[0]["location"], dict(path=args["path"], graph="Logic"))
        self.assertEqual(h.diagnostic_observations[0]["observation_id"], 1)
        self.assertEqual(role_handoff.branch_context(h, [])["observation_id"], 2)
        self.asset.write_bytes(b"new graph")
        self.assertIsNone(role_handoff.branch_context(h, []))
        self.assertEqual(h.native_calls, 1)

    def test_graph_diagnosis_without_a_live_location_gets_one_bounded_correction(self):
        modules = Modules()
        self.bp.register(modules)
        task = SimpleNamespace(engine="unreal", prompt="Check the lamp.", writable=lambda p:True,
                               allowed_files=("Content/Actor.uasset",))
        brief = json.dumps({"report":{"summary":"Two paths.", "hypotheses":["H1"], "checks":[], "probes":[]}})
        request = json.dumps({"tool":"bp_graph", "args":{"path":task.allowed_files[0], "graph":"Logic"}})
        for replies, native in [([brief, request, brief], 4), ([brief, brief], 4), ([brief], 2)]:
            responses = iter(replies)
            provider = SimpleNamespace(complete=lambda *a, **kw: Reply(next(responses), "test", {}))
            h = Harness(task, self.ws, provider, modules, Limits(native_calls=native), self.root,
                        guided_repair=True)
            plan = h.stage("diagnose", {}, 6)
            self.assertEqual(plan["checks"], [])
            self.assertEqual((h.calls, h.native_calls), (len(replies), 0))
            self.assertEqual(bool(h.diagnostic_observations), len(replies)==3)

    def test_branch_review_runs_the_role_with_structured_diagnosis(self):
        pin = self.nodes[0]["pins"][0]
        pin["links"].append({"node": "Light", "pin": "enable"})
        self.nodes[0]["pins"].append(dict(pin, name="released"))
        modules = Modules()
        self.bp.register(modules)
        task = SimpleNamespace(engine="unreal", prompt="Check the lamp.", writable=lambda p: True,
                               allowed_files=("Content/Actor.uasset",))
        provider = SimpleNamespace(complete=lambda *a, **kw: Reply(
            json.dumps(dict(report=dict(preserve="Keep the other input."))), "test", {}))
        args = dict(path=task.allowed_files[0], graph="Logic", edge=self.link)
        for graph, single in [(True, False), (True, True), (False, False)]:
            with self.subTest(graph=graph, single=single):
                modules.graph = EvidenceGraph(EXTRACTORS) if graph else None
                h = Harness(task, self.ws, provider, modules, Limits(), self.root,
                            single=single, guided_repair=True)
                h.diagnostic_observations.append(dict(tool="bp_graph", location=args))
                plan = {"checks": [], "summary": "An output reaches the wrong lamp."}
                h._review_branch(plan)
                self.assertEqual(plan["branch_analysis"]["proposal"]["preserve"], "Keep the other input.")
                self.assertEqual((h.calls, h.native_calls), (1, 0))

    def test_branch_review_retries_only_invalid_reports_and_only_with_budget(self):
        pin = self.nodes[0]["pins"][0]
        pin["links"].append({"node":"Light", "pin":"enable"})
        self.nodes[0]["pins"].append(dict(pin, name="released"))
        modules = Modules()
        self.bp.register(modules)
        task = SimpleNamespace(engine="unreal", prompt="Check the lamp.", writable=lambda p: True,
                               allowed_files=("Content/Actor.uasset",))
        args = dict(path=task.allowed_files[0], graph="Logic", edge=self.link)
        incomplete = '{"report":{"paths":["open"]}'
        valid = '{"report":{"preserve":"Button output"}}'
        for limit, tokens, second, calls, proposal in [(10, 13000, valid, 2, True),
                (6, 13000, valid, 1, False), (10, 3000, valid, 1, False),
                (10, 13000, incomplete, 2, False)]:
            answers = iter([incomplete, second])
            provider = SimpleNamespace(complete=lambda *a, **kw: Reply(
                next(answers), "test", {"completion_tokens":30}))
            h = Harness(task, self.ws, provider, modules, Limits(calls=limit, output_tokens=tokens),
                        self.root, guided_repair=True)
            h.diagnostic_observations.append(dict(tool="bp_graph", location=args))
            plan = {"checks": [], "summary":"An output reaches the wrong lamp."}
            h._review_branch(plan)
            self.assertEqual(bool(plan["branch_analysis"]["proposal"]), proposal)
            self.assertEqual((h.calls, h.native_calls, h.output_charged), (calls, 0, 30*calls))

    def test_unchanged_edges_are_reported_together_before_editor_launch(self):
        pin = self.nodes[0]["pins"][0]
        pin["links"].append({"node":"Light", "pin":"enable"})
        self.nodes[0]["pins"].append(dict(pin, name="another"))
        edges = [self.link, dict(self.link, from_pin="another")]
        with self.assertRaisesRegex(ValueError, "pressed.*another.*BOTH"):
            self.bp._prepare_edit(self.ws, self.args(remove_links=edges, add_links=edges))

    def test_diverted_operation_keeps_other_inputs_and_continuation(self):
        first = self.nodes[0]["pins"][0]
        first["links"] = [dict(node="Light", pin="enable")]
        self.nodes[0]["pins"].append(dict(first, name="release"))
        self.nodes[1]["pins"].extend([
            dict(first, name="then", links=[dict(node="Meter", pin="tick")]),
            dict(name="color", direction="in", type={"type": "number"},
                 links=[dict(node="Palette", pin="tint")])])
        self.nodes.extend([
            dict(id="Palette", pins=[dict(name="tint", direction="out", type={"type":"number"},
                                          links=[dict(node="Light", pin="color")])]),
            dict(id="Meter", pins=[dict(name="tick", direction="in", type={"type":"exec"}, links=[])])])
        data = dict(from_node="Palette", from_pin="tint", to_node="Light", to_pin="color")
        node = dict(id="New", function="/Script/Engine.Example:Activate")
        edges = [dict(self.link, to_node="New", to_pin="execute")]
        op = self.args(add_nodes=[node], remove_links=[self.link, data], add_links=edges)
        _, message = self.bp.review_edit(self.ws, op)
        self.assertIn("tint", message)
        self.assertIn("Meter", message)
        self.assertIn("color", self.bp.review_edit(self.ws, self.args(remove_links=[data]))[1])
        edges.append(dict(from_node="New", from_pin="then", to_node="Meter", to_pin="tick"))
        self.assertIsNone(self.bp.review_edit(self.ws, self.args(
            add_nodes=[node], remove_links=[self.link], add_links=edges)))
        edges.append(dict(data, from_node="New", from_pin="Output"))
        self.assertIsNone(self.bp.review_edit(self.ws, op))

    def test_implicit_input_replacement_warns_only_while_outputs_still_converge(self):
        pin = self.nodes[0]["pins"][0]
        pin["links"] = [dict(node="Light", pin="enable")]
        self.nodes[0]["pins"].append(dict(pin, name="release"))
        self.nodes[1]["pins"].append(dict(name="tone", direction="in", type={"type": "number"},
                                          links=[dict(node="Mixer", pin="dry")]))
        self.nodes.append(dict(id="Mixer", pins=[
            dict(name="dry", direction="out", type={"type":"number"}, links=[dict(node="Light", pin="tone")]),
            dict(name="wet", direction="out", type={"type":"number"}, links=[])]))
        change = dict(from_node="Mixer", from_pin="wet", to_node="Light", to_pin="tone")
        request = self.args(add_links=[change])
        _, message = self.bp.review_edit(self.ws, request)
        for fragment in ("release", "pressed", "tone", "dry", "wet"):
            self.assertIn(fragment, message)
        patch, _ = self.bp._prepare_edit(self.ws, request)
        self.assertEqual(patch["add_links"], [change])
        patch["remove_links"].append(self.link)
        self.assertFalse(blueprint_plan.shared_input_changes(patch, self.snapshot))
        patch["remove_links"].clear()
        patch["add_links"].append(dict(self.link, to_node="Other"))
        self.assertFalse(blueprint_plan.shared_input_changes(patch, self.snapshot))
        self.asset.write_bytes(b"edited elsewhere")
        self.assertIsNone(self.bp.review_edit(self.ws, request))

    def test_type_dependent_data_links_keep_endpoints_execution_slots_and_error_indices(self):
        from copy import deepcopy
        self.nodes[0]["pins"].append(dict(name="level", direction="out", type={"type":"integer"}, links=[]))
        functions = [dict(id=k, function="/Script/Engine.Example:"+k) for k in ("Filter", "Select")]
        entries = {n["function"]: dict(likely_in=["execute","Buffer","Scale","Base"],
                                       likely_out=["then","Result"]) for n in functions}
        self.bp.catalog.entries = entries
        edges = [dict(from_node="Filter", from_pin="Result", to_node="Select", to_pin="Base"),
                 dict(self.link, to_node="Select", to_pin="execute"),
                 dict(self.link, from_pin="level", to_node="Filter", to_pin="Scale"),
                 dict(self.link, from_pin="level", to_node="Select", to_pin="Scale"),
                 dict(from_node="Filter",from_pin="Result",to_node="Light",to_pin="new")]
        request = self.args(add_nodes=functions, add_links=edges)["patch"]
        original = deepcopy(request)
        def sequence(snapshot):
            return blueprint_plan.addition_order(request, snapshot, self.bp.catalog)
        self.assertEqual(sequence(self.snapshot), list(range(5)))
        entries[functions[0]["function"]]["specializes_on_connection"] = True
        self.assertEqual(sequence(None), list(range(5)))
        order = sequence(self.snapshot)
        self.assertEqual(order, [2,1,3,0,4])
        self.assertEqual(request, original)
        error = dict(kind="link_rejected", op="add_links", index=3, target_pins=[])
        message = blueprint_plan.rejection_message(error, request, self.bp.catalog, order)
        self.assertIn("add_links[0]", message)
        self.assertIn("Base", message)
        edges.append(dict(edges[3], to_pin="Base"))
        self.assertEqual(sequence(self.snapshot), list(range(6)))

    def test_unwired_side_effect_is_warned_once_and_a_real_reroute_is_allowed(self):
        pin = self.nodes[0]["pins"][0]
        pin["links"].append({"node": "Light", "pin": "enable"})
        other = dict(pin, name="released", links=[])
        self.nodes[0]["pins"].append(other)
        op = self.args(remove_links=[self.link])
        _, msg = self.bp.review_edit(self.ws, op)
        self.assertIn("Light", msg)
        self.assertIn("pressed", msg)
        self.nodes[0]["pins"].pop()
        self.nodes.append(dict(id="Backup", title="Other", pins=[dict(pin, links=[])]))
        redirected = self.args(remove_links=[self.link], add_links=[dict(self.link, from_node="Backup")])
        self.assertIsNone(self.bp.review_edit(self.ws, redirected))
        calls = []
        messages = iter([{"tool": "bp_edit", "args": op}]*2 + [{"report": {"summary": "intentional"}}])
        provider = SimpleNamespace(complete=lambda *a, **kw: Reply(json.dumps(next(messages)), "test", {}))
        task = SimpleNamespace(engine="unreal", writable=lambda p: True, prompt="Disable the light.")
        modules = Modules()
        with patch.object(self.bp, "invoke", side_effect=lambda *a, **kw: calls.append(1) or "{}"):
            self.bp.register(modules)
            h = Harness(task, self.ws, provider, modules, Limits(native_calls=3), self.root, guided_repair=True)
            h.stage("repair", {}, 4, allow_incomplete=True)
        self.assertEqual(calls, [1])
        self.assertEqual(h.native_calls, 1)
        self.asset.write_bytes(b"reloaded")
        self.assertIsNone(self.bp.review_edit(self.ws, op))

    def test_sdk_discovery_is_optional_and_cannot_verify_gameplay(self):
        folder = self.bp.catalog.directory
        self.assertFalse(folder.is_dir())
        folder.mkdir(parents=True)
        (folder/"Sample.h").write_text('''
            class USampleLibrary : public UBlueprintFunctionLibrary {
                // UFUNCTION(BlueprintCallable) static void Obsolete();
                UFUNCTION(BlueprintPure, meta=(DisplayName="Fix angle"), Category="Geometry")
                static ENGINE_API float WrapAngle(float x);
                static float Invisible(float x);
            };
        ''')
        catalog = self.bp.catalog
        self.assertEqual(catalog.search("angle geometry")[0]["function"], "/Script/Engine.SampleLibrary:WrapAngle")
        self.assertFalse(catalog.search("obsolete"))
        self.assertFalse(catalog.search("invisible"))
        with self.assertRaises(ValueError):
            catalog.reject_check(self.ws, {})
        error = dict(kind="link_rejected", op="add_links", index=0, source_pins=[["out", "ready"]])
        message = blueprint_plan.rejection_message(error, self.args(add_links=[self.link])["patch"], catalog)
        self.assertIn("add_links[0]", message)
        self.assertIn("ready", message)

    def test_combined_sdk_query_requires_exact_identifiers_when_strict_search_is_empty(self):
        catalog = self.bp.catalog
        catalog.entries = {k: {"function": k} for k in (
            "/Script/Engine.BlueprintAudioLibrary:Audio_Fade",
            "/Script/Engine.BlueprintAudioLibrary:Audio_Stop",
            "/Script/Engine.BlueprintVideoLibrary:Video_Stop")}
        expected = list(catalog.entries.values())[:2]
        for query in ("BlueprintAudioLibrary", "Audio_Fade Audio_Stop", "Audio Fade Stop",
                      "BlueprintAudioLibrary Audio_Fade Audio_Stop Unknown"):
            self.assertEqual(catalog.search(query), expected)
        self.assertFalse(catalog.search("Audy Stopp"))
        self.assertFalse(catalog.search("Stop OtherThing"))
        self.assertEqual(catalog.search("Audio_Fade Audio_Stop", 1), expected[:1])

    def test_sdk_query_array_interleaves_and_bounds_results(self):
        catalog = self.bp.catalog
        catalog.entries = {k: {"function": k} for k in (
            [f"/Script/Engine.Audio:Mix{i}" for i in range(15)] + ["/Script/Engine.Lighting:Pulse"])}
        def search(queries):
            return json.loads(catalog.invoke(None, dict(query=queries), 1))["matches"]
        results = search(["Mix", "Mix", "Pulse"])
        self.assertEqual(len(results), 10)
        self.assertEqual(len(set(r["function"] for r in results)), 10)
        self.assertEqual(results[1]["function"], "/Script/Engine.Lighting:Pulse")
        self.assertEqual(search(["Pulse"]), search("Pulse"))
        for invalid in ([], [None], ["Mix"]*9, ["", "Pulse"]):
            with self.assertRaises(ValueError):
                search(invalid)

    def test_types_and_paging_preserve_pin_coordinates(self):
        self.nodes.extend([dict(id=str(i), title="T", pins=[]) for i in range(6)])
        page = json.loads(self.bp.page(self.snapshot, {"graph": "Logic"}))
        self.assertEqual(page[0]["next_offset"], 6)
        self.assertEqual(page[0]["pin_types"], [{"type": "exec"}])
        self.assertEqual(page[0]["pins"][0], ["pressed", "out", "", []])
        self.assertNotIn("next_offset", json.loads(self.bp.page(self.snapshot, {"graph": "Logic", "offset": 6}))[0])

    def test_branch_and_function_hints_cannot_be_used_as_verification(self):
        folder = self.bp.catalog.directory
        folder.mkdir(parents=True)
        header = '''class UPalette : public UBlueprintFunctionLibrary {
          UFUNCTION(BlueprintPure, CustomThunk, meta=(DisplayName="Sample"))
          static bool SampleColor(const TArray<float>& Source, UPARAM(ref) int& Cursor, float& Result);
        };'''
        (folder/"Palette.h").write_text(header)
        def pin(name, direction, kind="number", links=()):
            return dict(name=name, direction=direction, type={"type": kind}, value="", links=list(links))
        op = dict(id="call", title="Sample", **{"class": "K2Node_CallFunction"},
                  pins=[pin("Source", "in"), pin("Cursor", "in"), pin("ReturnValue", "out"), pin("Result", "out")])
        next_pin = [{"node": "display", "pin": "execute"}]
        branch = dict(id="fork", title="Choice", pins=[pin(key, "out", "exec", next_pin) for key in ("a", "b")])
        display = dict(id="display", title="Display", pins=[
            pin("execute", "in", "exec"), pin("then", "out", "exec", [{"node":"log", "pin":"print"}]),
            pin("tone", "in", "number", [{"node":"knob", "pin":"position"}])])
        graphs = {"graphs": [dict(name="Drive", nodes=[branch, display]), dict(name="Read", nodes=[op])]}
        page = json.loads(self.bp.page(graphs, {"graph": "Drive"}, self.bp.catalog))
        hints = page[0]["planning"]
        self.assertEqual(hints["convergent_exec"][0]["outputs"], ["a", "b"])
        self.assertEqual(hints["convergent_exec"][0]["shared_input_sources"], [["tone", "knob", "position"]])
        self.assertEqual(hints["convergent_exec"][0]["execution_successors"], [["then", "log", "print"]])
        self.assertEqual(hints["sdk_shape_matches"][0]["candidate_function"], "/Script/Engine.Palette:SampleColor")
        self.assertEqual(hints["sdk_shape_matches"][0]["execution_pins"], [])
        self.assertEqual(hints["sdk_shape_matches"][0]["data_out"], ["ReturnValue", "Result"])
        data = dict(from_node="knob", from_pin="position", to_node="display", to_pin="tone")
        self.assertEqual(blueprint_plan.data_on_shared_path(data, hints["convergent_exec"]), "fork")
        self.assertIsNone(blueprint_plan.data_on_shared_path(dict(data, from_node="other"), hints["convergent_exec"]))
        lookup = dict(id="lookup", function="/Script/Engine.Palette:SampleColor")
        invalid = dict(self.link, to_node="lookup", to_pin="execute")
        warning = self.bp.review_edit(self.ws, self.args(add_nodes=[lookup], add_links=[invalid]))
        self.assertIn("no execution pins", warning[1])
        self.assertIn("Cursor", warning[1])
        self.assertEqual(blueprint_plan.pure_aliases(dict(add_nodes=[lookup], add_links=[data]),
                                                     self.bp.catalog), {})
        self.assertTrue(self.bp.catalog.search("sample")[0]["specializes_on_connection"])
        with self.assertRaisesRegex(ValueError, "Planning"):
            self.bp.validate_check(self.ws, {"args": {"graph": "Drive"}, "select": "/0/planning"})
        (folder/"Other.h").write_text(header.replace("UPalette", "UOther"))
        another = blueprint_plan.FunctionCatalog(folder.parents[5])
        self.assertEqual(len(another.search("sample")), 2)
        self.assertIsNone(another.match_node(op))


if __name__ == "__main__":
    unittest.main()
