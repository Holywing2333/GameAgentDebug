"""Offline checks on source/transition joins. No game process, provider or evaluator."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gameplay_agent.behavior_links import BehaviorLinks
from gameplay_agent.evidence_graph import EvidenceGraph
from gameplay_agent.graph_sources import EXTRACTORS
from gameplay_agent.workspace import Workspace


SOURCE = """var connected := false
var spinning := false
var jammed := false
func update():
    if Input.is_action_just_pressed("connect"):
        connected = true
    if Input.is_action_pressed("rotate"):
        if connected and not jammed:
            spinning = true
"""
STATE = {"@scene": "res://lab.tscn", "Fan:connected": False, "Fan:jammed": False, "Fan:spinning": False}
GOAL = {"Fan:spinning": True}


class BehaviorLinkTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.ws = Workspace(root)
        self.graph = EvidenceGraph(EXTRACTORS)
        self.links = BehaviorLinks(self.graph)

    def read(self, event=1, path="fan.gd", source=SOURCE, start=1):
        (self.ws.root / path).write_text(source)
        page = "\n".join(f"{n}: {s}" for n, s in enumerate(source.splitlines(), start))
        self.graph.capture(self.ws, dict(tool="read", args={"path": path}), page, event)

    def test_monitor_requires_known_singleton_and_static_numeric_address(self):
        self.read(source="""var output := 0
var speed := 0
var offset := 0
func update():
    output = int(Meters.readings.get("flow", 0) * 2)
    speed = Meters.compute()
    offset = Meters.readings.get(dynamic_name, 0)
""")
        state = {".:output": 0, ".:speed": 0, ".:offset": 0}
        self.assertEqual(self.links.upstream(state, []), {})
        self.assertEqual(self.links.upstream(state, ["@autoload/Meters"]),
                         {".:output": "@autoload/Meters:readings/flow"})
        self.assertEqual(BehaviorLinks(None).upstream(state, ["@autoload/Meters"]), {})

    def test_gated_input_and_observed_effects_keep_independent_origins(self):
        self.read()
        self.assertEqual(set(self.links.signals()), {"connected", "spinning", "jammed"})
        available = ["rotate", "connect", "unrelated"]
        hints = self.links.advice(STATE, GOAL, available)
        self.assertGreater(hints["connect"], hints["rotate"])
        self.assertNotIn("unrelated", hints)
        self.assertTrue(all(0 <= n <= 1 for n in hints.values()))
        ready = {**STATE, "Fan:connected": True}
        moving = {**ready, "Fan:spinning": True}
        self.links.observe(STATE, "rotate", STATE, 2)
        self.links.observe(STATE, "connect", ready, 3)
        fresh = self.links.advice(ready, GOAL, available)
        self.assertEqual(set(fresh), {"rotate"})
        self.links.observe(ready, "rotate", moving, 4)
        self.assertGreater(self.links.advice(ready, GOAL, available)["rotate"], fresh["rotate"])
        self.assertEqual(self.links.advice(moving, GOAL, available), {})
        row = self.links.brief(GOAL)["links"][0]
        self.assertEqual((row["path"], row["input_line"], row["write_line"]), ("fan.gd", 7, 9))
        self.assertEqual((row["source_events"], row["owner"]), ([1], "unique_name_hint"))
        samples = [(s["observation_id"], s["change"], s["guard_snapshot"]) for s in row["observations"]]
        self.assertEqual(samples, [(2, "unchanged", "blocked"), (4, "changed", "consistent")])
        self.assertEqual(len(json.loads(json.dumps(self.links.export()))["observations"]), 3)
        self.assertNotIn("expect", row)

    def test_missing_sample_is_distinct_and_cross_scene_pairs_are_excluded(self):
        self.read()
        partial = STATE.copy()
        del partial["Fan:spinning"]
        self.links.observe(STATE, "rotate", partial, 2)
        self.links.observe(STATE, "rotate", {**STATE, "@scene": "res://other.tscn"}, 3)
        result, = self.links.export()["observations"]
        self.assertEqual((result["change"], result["observation_id"]), ("missing", 2))
        self.assertNotIn("after", result)
        self.assertNotIn("rotate", self.links.advice(STATE, GOAL, ["connect"]))

    def test_disabled_unseen_and_invalidated_source_give_no_attribution(self):
        (self.ws.root / "unread.gd").write_text(SOURCE)
        for links in (self.links, BehaviorLinks(None)):
            links.observe(STATE, "rotate", STATE, 2)
            self.assertEqual(links.signals(), [])
            self.assertEqual(links.brief(GOAL), {})
            self.assertEqual(links.advice(STATE, GOAL, ["rotate"]), {})
            self.assertEqual(links.export()["observations"], [])
        self.assertFalse(BehaviorLinks(None).export()["enabled"])
        self.read(event=3)
        self.assertEqual(self.links.brief(GOAL)["links"][0]["source_events"], [3])
        self.graph.invalidate("fan.gd")
        self.read(event=4)
        self.assertEqual(self.links.brief(GOAL), {})
        self.assertEqual(self.links.signals(), [])
        self.assertEqual(self.links.advice(STATE, GOAL, ["rotate"]), {})

    def test_ambiguous_receivers_need_explicit_ownership(self):
        self.read()
        (self.ws.root / "lab.tscn").touch()
        duplicate = {**STATE, "Drum:spinning": True}
        self.assertEqual(self.links.advice(duplicate, GOAL, ["rotate"]), {})
        self.links.observe(duplicate, "rotate", duplicate, 2)
        self.assertEqual(self.links.brief(GOAL), {})
        args = {"path": "lab.tscn", "object": "Fan", "property": "spinning"}
        declaration = dict(path="fan.gd", object="Fan", property="spinning", layer="script",
                           line=2, version="fixture", value=False)
        self.graph.capture(self.ws, dict(tool="trace_property", args=args),
                           json.dumps({"declarations": [declaration]}), 3)
        self.assertIn("rotate", self.links.advice(duplicate, GOAL, ["rotate"]))
        row, = self.links.brief(GOAL)["links"]
        self.assertEqual(row["key"], "Fan:spinning")
        self.assertEqual(row["owner"]["observation_id"], 3)

    def test_duplicate_sources_fragments_and_ungrounded_inputs(self):
        self.read()
        self.read(2, "other.gd")
        self.assertEqual(self.links.advice(STATE, GOAL, ["rotate", "connect"]), {})
        self.links.observe(STATE, "rotate", STATE, 3)
        self.assertEqual(self.links.brief(GOAL), {})
        self.read(4, "partial.gd", 'if Input.is_action_pressed("toggle"):\n')
        self.read(5, "partial.gd", "    active = true", start=3)
        self.read(6, "ambient.gd", """# if Input.is_action_pressed("flash"):
    lit = true
if not Input.is_action_pressed("arm"):
    armed = true
if Input.is_action_pressed("run") or service:
    started = true
""")
        self.assertEqual(set(self.links.signals()), {"spinning", "connected", "jammed"})

    def test_alternate_input_syntax_and_interval_goal(self):
        self.read(path="Counter.cs", source="""public int ticks;
public void Step() {
    if (Input.GetButtonDown("pulse") && !blocked) {
        this.ticks++;
    }
}""")
        state = {".:blocked": False, ".:ticks": 2}
        goal = {".:ticks": {"min": 3}}
        self.assertIn("pulse", self.links.advice(state, goal, ["pulse"]))
        self.assertFalse(self.links.advice({**state, ".:ticks": 3}, goal, ["pulse"]))

    def test_local_alias_and_hold_keep_distinct_outcomes(self):
        self.read(source="""func update():
    var struck := Input.is_action_pressed("ring")
    if struck and not muted: ringing = true
""")
        silent = {".:muted": False, ".:ringing": False}
        self.links.observe(silent, "ring", silent, 2)
        self.links.observe(silent, "hold:ring", {**silent, ".:ringing": True}, 3)
        self.links.observe(silent, "hold:ring", {**silent, ".:ringing": True}, 3)
        scores = self.links.advice(silent, {".:ringing": True}, ["ring", "hold:ring", "approach:ring"])
        self.assertGreater(scores["hold:ring"], scores["ring"])
        self.assertNotIn("approach:ring", scores)
        packet = self.links.export()
        self.assertEqual(packet["rules"][0]["input_line"], 2)
        self.assertEqual([s["action"] for s in packet["observations"]], ["ring", "hold:ring"])
        self.assertNotIn("struck", self.links.signals())

    def test_a_derived_signal_preserves_the_observed_calculation(self):
        self.read(source="var load := 0\nfunc refresh():\n    load = meter.reading * scale\n")
        self.links.observe({".:load": 2}, "turn", {".:load": 3}, 2)
        link, = self.links.brief({".:load": 5})["links"]
        self.assertEqual(link["statement"], "load = meter.reading * scale")
        self.assertEqual((link["write_line"], link["source_events"]), (3, [1]))
        self.graph.invalidate("fan.gd")
        self.assertFalse(self.links.brief({".:load": 5}))

    def test_only_same_receiver_guards_and_no_cross_scene_learned_priority(self):
        self.read()
        state = {**STATE, "Panel:connected": True}
        del state["Fan:connected"]
        self.links.observe(state, "rotate", state, 2)
        row, = self.links.export()["observations"]
        self.assertEqual(row["guard_snapshot"], "unknown")
        self.assertNotIn("connect", self.links.advice(state, GOAL, ["rotate", "connect"]))
        here = self.links.advice(state, GOAL, ["rotate"])
        another = self.links.advice({**state, "@scene": "res://other.tscn"}, GOAL, ["rotate"])
        self.assertGreater(another["rotate"], here["rotate"])


if __name__ == "__main__":
    unittest.main()
