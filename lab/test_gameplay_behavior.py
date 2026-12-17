"""Offline checks on neutral tasks. Neither generation nor external scoring is used."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gameplay_agent import behavior, godot, replay_review
from gameplay_agent.harness import Harness, Limits, Modules, Tool
from gameplay_agent.providers import Reply
from gameplay_agent.workspace import Workspace


RULES = """## Controls
| Run | `pulse` |
| Cancel | `clear` |
## Goal
After 2 seconds the tally must reach at least 3."""
PLAN = {"tool": "play", "args": {"steps": [
    {"observe": "active"}, {"input": ["pulse"], "frames": 90}, {"observe": "tally"}]}}
BASIS = {"line": 5, "action": "pulse", "requires": [{"sample": 0, "expect": True}]}
TARGET = {"observation_id": 1, "sample": 1, "purpose": "target", "expect": {"min": 3}, "basis": BASIS}
ADAPTER = replay_review.InteractionReplay(godot.planned_interaction, godot.interaction_samples)


def recording(*, active=True, tally=1, tick=90, **fields):
    return json.dumps({
        "input_events": [{"step": 1, "actions": ["pulse"], "physics_tick": 0}],
        "input_actions": ["clear", "pulse", "debug"],
        "replay_timing": {"ticks_per_second": 30, "physics_ticks": tick, "game_seconds": tick / 30},
        "observations": [
            {"node": ".", "property": "active", "value": active, "physics_tick": 0, "step": 0},
            {"node": ".", "property": "tally", "value": tally, "physics_tick": tick, "step": 2}],
        **fields})


class PublicBehavior(unittest.TestCase):
    def setUp(self):
        self.contract = behavior.Contract.extract(RULES)
        self.trace = replay_review.Readback.from_result(1, PLAN, recording(), interaction=ADAPTER)
        checks, _, _ = replay_review.bind_report([TARGET], {1: self.trace}, require_input=True)
        self.spec = checks[0]

    def reason(self, output=None, **fields):
        return behavior.assess(self.contract, {**self.spec, **fields}, output or recording(), aligned=True)["reason"]

    def test_same_replay_start_and_duration(self):
        self.assertEqual(self.reason(), "observed_at_checkpoint")
        self.assertEqual(self.reason(recording(tick=59)), "too_early")
        self.assertEqual(self.reason(recording(tick=60)), "observed_at_checkpoint")
        self.assertEqual(self.reason(recording(active=False)), "prerequisite_not_reached")
        self.assertEqual(self.reason(recording(replay_timing={})), "unknown_clock")
        self.assertEqual(self.reason(basis={**BASIS, "requires": []}), "missing_clock_origin")
        paused = json.loads(recording())
        for row, seconds in zip(paused["observations"], [1.5, 3]):
            row["game_seconds"] = seconds
        self.assertEqual(self.reason(json.dumps(paused)), "too_early")
        paused["observations"][0].update(property="tally", game_seconds=0)
        self.assertEqual(self.reason(json.dumps(paused)), "dependent_clock_origin")

    def test_durations_and_omissions(self):
        for rule, duration in (("hold for 30 ms", .03), ("after 2.5 minutes", 150),
                               ("within 3 seconds", 0), ("持续至少4秒后", 4),
                               ("Wait for the full 7-second interval", 7)):
            self.assertEqual(behavior.minimum_seconds(rule), duration)
        coverage = self.contract.coverage({1: self.trace})
        self.assertEqual(coverage["documented_untried"], ["clear"])
        self.assertEqual(coverage["dispatched_actions"], ["pulse"])
        self.assertEqual(self.contract.brief()["rules"][0]["line"], 5)

    def test_sustained_press_is_not_a_tap_followed_by_idle_time(self):
        self.contract = behavior.Contract.extract(RULES.replace("After 2", "After holding the switch active for 2"))
        def check(events, end_seconds=None):
            stream = [{"physics_tick": t, "actions": ["pulse"], "pressed": flag} for t,flag in events]
            data = json.loads(recording(action_stream=stream))
            if end_seconds is not None:
                for point, seconds in zip(data["observations"], (0, end_seconds)):
                    point["game_seconds"] = seconds
            return self.reason(json.dumps(data))
        self.assertEqual(check([]), "hold_not_witnessed")
        self.assertEqual(check([(0, True), (1, False), (33, True)]), "hold_not_witnessed")
        self.assertEqual(check([(0, True), (60, False)]), "observed_at_checkpoint")
        self.assertEqual(check([(0, True), (60, False)], 2), "hold_not_witnessed")
        self.assertEqual(check([(0, True), (90, False)], 2), "observed_at_checkpoint")
        self.assertFalse(behavior._requires_hold("Hold a position for 5 s", "pulse"))
        self.assertTrue(behavior._requires_hold("Hold pulse for 5 s", "pulse"))
        self.contract = behavior.Contract.extract(RULES)
        self.assertEqual(check([(0, True), (1, False)]), "observed_at_checkpoint")

    def test_clock_fields_cannot_stand_in_for_entry_even_in_a_condition(self):
        for field in ("@physics_tick", "@game_seconds", "until(@physics_tick)", "until(@game_seconds)"):
            data = json.loads(recording())
            value = True if field.startswith("until") else 0
            data["observations"][0].update(property=field, value=value)
            basis = {**BASIS, "requires": [{"sample": 0, "expect": value}]}
            self.assertEqual(self.reason(json.dumps(data), basis=basis), "clock_without_state")
        data["observations"][0].update(property="until(tally)", value=True)
        self.assertEqual(self.reason(json.dumps(data)), "dependent_clock_origin")

    def test_recovery_removes_duplicates_without_changing_the_baseline(self):
        run = {"replay": PLAN, "readback": self.trace.summary()}
        previous = {"input_context": {"play": "declarations"}, "observed_interaction": run}
        context = {"diagnosis": {"reproduction": previous}, "input_context": previous["input_context"]}
        compact = replay_review.recovery_context(context, {1: self.trace})
        self.assertEqual(compact["diagnosis"]["reproduction"], {"previous_plan": PLAN})
        self.assertEqual(compact["recorded_replays"][0]["dispatched"], ["pulse"])
        self.assertTrue(compact["recorded_replays"][0]["samples"][-1]["after_input"])
        self.assertEqual(previous["observed_interaction"], run)
        self.assertIn("input_context", previous)

    def test_monitor_window_requires_an_uninterrupted_scene(self):
        span = {"first": {"physics_tick": 0, "scene_epoch": 1}, "changes": 1,
                "last": {"physics_tick": 90, "scene_epoch": 1}, "recent": [{"physics_tick": 12}]}
        data = json.loads(recording(monitors={"tally": span}))
        self.assertEqual(behavior.monitor_window(data)["quiet_tail_ticks"], 78)
        data["monitors"]["tally"]["last"]["scene_epoch"] = 2
        self.assertEqual(behavior.monitor_window(data), {})
        self.assertEqual(behavior.monitor_window(json.loads(recording(monitors={
            "tally": {**span, "first_error": {"error": "missing"}}}))), {})

    def test_quiet_monitors_offer_one_contrast_and_keep_latest_samples(self):
        still = {"first": {"physics_tick": 0, "scene_epoch": 1}, "changes": 0,
                 "last": {"physics_tick": 90, "scene_epoch": 1}, "recent": []}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "notes"
            path.write_text("context")
            plan = {**PLAN, "args": {**PLAN["args"], "scene": "res://test.tscn"}}
            probe = {**plan, "args": {**plan["args"], "monitor": ["active"]}}
            turns = iter([plan, probe, {"tool": "read", "args": {"path": path.name}},
                          {"report": {"checks": [dict(TARGET, observation_id=2)]}}])
            h = self.make_harness(root, turns, simulate=lambda *_: recording(monitors={"tally": still}))
            report = h.stage("reproduce", {}, 4, reserve_replay={"play"})
            self.assertEqual(report["replay_events"], [2])
            self.assertEqual(h.native_calls, 2)
            self.assertIn("different short input", self.messages[1][-1]["content"])
            self.assertNotIn("different short input", self.messages[2][-1]["content"])
            latest = json.loads(self.messages[-1][-1]["content"].splitlines()[-1])
            self.assertEqual(latest["latest_replay"]["observation_id"], 2)
            self.assertEqual(latest["latest_replay"]["samples"][-1]["sample"], 1)
            self.assertEqual(latest["coverage"]["separate_replays"][-1]["last_input_sample_tick"], 90)

    def test_short_recovery_probe_can_lead_to_a_timed_run_or_grounded_report(self):
        plan = {**PLAN, "args": {**PLAN["args"], "scene": "res://test.tscn"}}
        short = {"tool": "play", "args": {**plan["args"], "steps": [
            {"observe": "active"}, {"input": ["pulse"], "frames": 10}, {"observe": "tally"}]}}
        with TemporaryDirectory() as directory:
            ticks = iter([10, 90])
            turns = iter([short, plan, {"report": {"checks": [dict(TARGET, observation_id=2)]}}])
            h = self.make_harness(Path(directory), turns, simulate=lambda *_: recording(tick=next(ticks)))
            report = h.stage("reproduce", {"previous_gap": "no_bound_target"}, 3, reserve_replay={"play"})
            self.assertEqual(report["replay_events"], [2])
            prompt = self.messages[1][-1]["content"]
            self.assertIn("too short", prompt)
            self.assertIn('"nominal_ticks_after_entry":60', prompt)
            self.assertEqual(h.native_calls, 2)
            runs = h.contract.coverage(h.baseline_readbacks)["separate_replays"]
            self.assertIn("short_of_public_intervals", runs[0])
            self.assertNotIn("short_of_public_intervals", runs[1])

    def test_unobserved_assisted_unlinked_and_wrong_direction(self):
        self.assertEqual(self.reason(recording(input_events=[])), "required_input_missing")
        self.assertEqual(self.reason(args={"steps": [{"method": "configure"}]}), "assisted_setup")
        self.assertEqual(self.reason(basis={**BASIS, "line": 54}), "no_public_basis")
        self.assertEqual(self.reason(basis=None), "invalid_basis")
        for expectation in ({"max": 3}, {"min": 2}, 3, {"min": 999}):
            self.assertEqual(self.reason(expect=expectation), "unsupported_expectation")
        for condition in ({"sample": True, "expect": 1}, {"sample": 1, "expect": True},
                          {"sample": 0, "expect": {"max": False}}):
            with self.assertRaises(ValueError):
                behavior.validate_basis({**BASIS, "requires": [condition]}, 1)

    def test_same_policy_may_not_have_same_inputs(self):
        rows = [replay_review.Readback.from_result(i, PLAN, recording(action_stream_sha256=key),
                interaction=ADAPTER) for i, key in enumerate(("a", "b"))]
        self.assertEqual(replay_review.compare_inputs(*rows)[0]["action_stream"], "different")
        self.assertEqual(replay_review.compare_inputs(rows[0], rows[0])[0]["action_stream"], "identical")

    def test_diagnostic_contrast_requires_correlated_points_in_one_scene(self):
        def point(tick, value, epoch=0):
            return {"physics_tick": tick, "value": value, "scene_epoch": epoch}
        both = {"first": point(0, 1), "first_change": point(3, 2)}
        streams = {"gauge": {**both, "last": point(12, 4)}, "panel": {**both, "last": point(12, 3)}}
        contrast, = replay_review.monitor_contrasts(streams)
        self.assertEqual((contrast["last_equal_tick"], contrast["different_by_tick"]), (3, 12))
        streams["panel"]["last"] = point(11, 3)
        self.assertEqual(replay_review.monitor_contrasts(streams), [])
        for trace in streams.values():
            trace["last"].update(scene_epoch=1, physics_tick=12)
        self.assertEqual(replay_review.monitor_contrasts(streams), [])

    def test_condition_cannot_launder_model_threshold(self):
        data = json.loads(recording())
        data["observations"][1].update(value=False, property="until(tally)", step=1)
        args = {"steps": [{"observe": "active"}, {"input": ["pulse"], "frames": 90,
                           "until": {"observe": "tally", "expect": {"min": 200}}}]}
        self.assertEqual(self.reason(json.dumps(data), args=args, expect=True), "unsupported_expectation")
        args["steps"][1]["until"]["expect"] = {"min": 3}
        self.assertEqual(self.reason(json.dumps(data), args=args, expect=True), "observed_at_checkpoint")

    def test_scene_catalogue_by_shape_and_ambiguity(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            ws = Workspace(root)
            (root / "project.godot").write_text("[application]\n")
            catalogue = {"maps": ["res://harbor.tscn"], "numeric": {"time": "clock"},
                         "private": "omit this", "endings": {"unexpected": "not a scene"}}
            (root / "dock.json").write_text(json.dumps(catalogue))
            (root / "other.json").write_text('{"levels": [0, 1]}')
            ctx = godot.GodotReplay.input_context(ws)
            self.assertEqual(ctx["public_interface"], {"source": "dock.json", "levels": catalogue["maps"],
                                                       "numeric": catalogue["numeric"]})
            (root / "unrelated.json").write_text(json.dumps({"scenes": ["res://interior.tscn"]}))
            self.assertNotIn("public_interface", godot.GodotReplay.input_context(ws))

    def test_literal_direction_and_enums(self):
        for expect in (True, False):
            self.assertEqual(behavior._literal_link("gate must not open", {"property": "is_open"}, expect),
                             not expect)
            self.assertEqual(behavior._literal_link("gate must open without delay", {"property": "is_open"}, expect),
                             expect)
        self.assertFalse(behavior._literal_link("mode must be ready", {"property": "mode"}, "pending"))

    def test_normalized_control_tracks_actual_cycle_at_different_sample_counts(self):
        from gameplay_agent.cycle_origin import start_control, changed_origin
        from gameplay_agent.scene_trials import _candidate
        lead = {"path": "mill.tscn", "object": "gear", "property": "bias", "measured": .5,
                "declaration": {"defaults": [{"value": "0"}], "anchor": "version"}, "peer_values": [0, 0],
                "supported_controls": [{"control_id": 0, "value": 0, "peer_count": 2}]}
        for n in (5, 7, 11):
            track = {"path": lead["path"], "node": "gear", "values": {"bias": .5, "loop_seconds": 2},
                     "axis": "y", "ticks_per_second": 30,
                     "tick_value": [[i*60//(n-1), abs(i-(n-1)//2)] for i in range(n)]}
            control = start_control(lead, [track])
            self.assertIsNotNone(control)
            decision = {"decision": "trial", "control_id": 0, "reason": "test start only"}
            self.assertIsNotNone(_candidate(lead, decision, control))
            self.assertIsNone(_candidate(lead, decision, lead["supported_controls"][0]))
            self.assertIsNone(start_control(lead, [{**track, "ticks_per_second": 40}]))
            self.assertIsNone(changed_origin(track, track))

    def test_inverted_guard_must_preserve_operands_and_return(self):
        from gameplay_agent.role_handoff import _inverted_cache_hit
        for guard, changed in (("if last != current:", "if not (current != last):"),
                               ("if (last == current) {", "if (!(last == current)) {")):
            previous = ([guard], ["status = fresh"])
            self.assertTrue(_inverted_cache_hit(guard, previous, changed + "\n    return status", "status"))
            self.assertFalse(_inverted_cache_hit(guard, previous, changed + "\n    return fresh", "status"))

    def test_structural_page_is_not_a_directed_edge(self):
        from gameplay_agent.blueprint import directed_edge_check
        args = {"graph": "logic", "edge": dict(from_pin="out", to_pin="in", from_node="a", to_node="b")}
        self.assertTrue(directed_edge_check(dict(args=args, select="/connected", expect=True)))
        self.assertFalse(directed_edge_check(dict(args=args, select="/0/title", expect="Ready")))
        self.assertFalse(directed_edge_check(dict(args=args, select="/connected", expect=1)))

    def make_harness(self, root, turns, *, simulate=None):
        self.messages = []
        def complete(messages, **kwargs):
            self.messages.append(messages)
            return Reply(json.dumps(next(turns)), "local", {})
        modules = Modules()
        modules.replay_tools.add("play")
        modules.tools["play"] = Tool("local", False, simulate or (lambda *args: recording()), native=True,
                                     interaction=ADAPTER)
        task = SimpleNamespace(engine="mock", prompt=RULES, writable=lambda path: True)
        return Harness(task, Workspace(root), SimpleNamespace(complete=complete), modules,
                       Limits(calls=16, revisions=0), root, guided_repair=True, reflection_policy="interaction-review")

    def test_frozen_check_survives_lost_prerequisite_and_rejects_promotion(self):
        from gameplay_agent.owner_trial import _applicable
        with TemporaryDirectory() as directory:
            answers = iter((recording(), recording(active=False), recording(tally=4)))
            h = self.make_harness(Path(directory), iter([]), simulate=lambda *_: next(answers))
            h.frozen_checks = (self.spec,)
            rows = h.check([self.spec])
            self.assertEqual(rows[0]["assessment"]["authority"], "behavior")
            h.check_authority = ("behavior",)
            self.assertTrue(_applicable(h, 0, self.spec, recording(tally=3)))
            self.assertFalse(_applicable(h, 0, self.spec, recording(active=False, tally=3)))
            lost = h.check([self.spec])[0]
            self.assertIsNone(lost["matched"])
            self.assertEqual(lost["unmeasured_reason"], "prerequisite_not_reached")
            h.check_authority = ("diagnostic",)
            self.assertEqual(h.check([self.spec])[0]["assessment"]["authority"], "diagnostic")

    def test_long_response_and_end_to_end_repair(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "counter.txt"
            path.write_text("broken")
            turns = iter([
                {"report": {"hypotheses": ["writer"], "probes": [], "checks": [],
                            "runtime_observations": [{"observation_id": "untrusted-slot"}],
                            "recorded_replays": [{"value": "untrusted-slot"}],
                            "verification_gap": "untrusted-slot"}},
                PLAN, {"report": {"summary": "insufficient accumulation", "checks": [TARGET]}},
                {"tool": "edit", "args": {"path": path.name, "old": "broken", "new": "fixed"}},
                {"report": {"summary": "restored"}},
            ])
            h = self.make_harness(root, turns, simulate=lambda *_: recording(
                tally=3 if path.read_text() == "fixed" else 1, telemetry="x" * 22000))
            state = h.execute()
            self.assertNotIn("untrusted-slot", json.dumps(state["diagnosis"]))
            self.assertEqual(h.check_authority, ("behavior",))
            self.assertEqual((state["before"][0]["matched"], state["after"][0]["matched"]), (False, True))
            self.assertEqual(state["reflection"]["outcome"], "verified")
            self.assertEqual(h.native_calls, 2)
            self.assertEqual(h.usage()["measured_simulation"]["physics_ticks"], 180)
            self.assertIn("public_contract", self.messages[0][1]["content"])
            self.assertNotIn("x" * 500, str(self.messages))
            self.assertEqual(h.calls, 5)


if __name__ == "__main__":
    unittest.main()
