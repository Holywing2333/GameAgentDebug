"""Metamorphic checks with anonymous instruments and delayed printing."""
import unittest
import json
from types import SimpleNamespace as NS
from unittest.mock import patch

from gameplay_agent import agenda, production, exploration, public_intent
from gameplay_agent.throughput import Balance, Receipt


def printer(price=4, delay=24, capacity=8):
    controls = set("buy add load run finish left right up down".split())
    bank = dict(ink=13, taken=1, space=capacity, printed=False, **{"@xy": [1, 0]})
    nodes = {".": bank, "head": {"@xy": [1, 0]}, "port": {"@xy": [1, 0]}, "A": {"model": "P", "@xy": [1, 0]}}
    p = NS(
        keys=controls,
        tape=[],
        state=dict(
            scene="paper",
            scene_epoch=1,
            nodes=nodes,
            maps={"table": {"step": 1, "centres": [[1, 0]]}},
            physics_tick=0,
        ),
        context={"project_ticks_per_second": 10},
    )
    queued = []

    def step(keys, n):
        p.tape.append((keys, n))
        s = p.state
        nodes = s["nodes"]
        bank = nodes["."]
        s["physics_tick"] += n
        t = s["physics_tick"]
        if "buy" in keys:
            assert bank["ink"] >= price and bank["taken"] < bank["space"]
            bank["ink"] -= price
            bank["taken"] += 1
            queued.append(t + delay)
        if "load" in keys:
            bank["ink"] += 3
        if "add" in keys:
            bank["space"] += 3
        while queued and t >= queued[0]:
            queued.pop(0)
            nodes[str(len(nodes))] = dict(nodes["A"])
        if "run" in keys:
            assert not queued
            bank["printed"] = True
        if "finish" in keys and bank["printed"]:
            s.update(scene="done", scene_epoch=2)

    p.step = step
    recipe = dict(
        rule=1, used="taken", limit="space", make=["buy"], expand=["add"], refill=["load"], members={"model": "P"}
    )
    plan = dict(
        actor="head",
        floor="table",
        recipe=recipe,
        work=dict(rule=2, test=".:printed", expect=True, orders=[["run"]]),
        finish=dict(rule=3, at="port", keys=["finish"]),
    )
    return p, plan


class ProductionTests(unittest.TestCase):
    def test_same_panel_transfers_one_tap_but_never_imputes_the_next_scene(self):
        for transfer in (True, False):
            route = ["sheet", "panel", "scan", "panel", "store"]
            p = NS(
                tape=[],
                keys={"next"},
                transitions=[dict(scene=route[0])],
                context=dict(
                    project_ticks_per_second=60,
                    scenes=route,
                    public_interface={"levels": ["sheet", "scan", "store"]},
                ),
                state=dict(scene=route[0], scene_epoch=0, physics_tick=0, nodes={".": {}}, maps={}),
            )

            def step(keys, n):
                p.tape.append((keys, n))
                actual = route[len(p.tape)] if len(p.tape) < 4 else "scan"
                p.state.update(scene=actual, scene_epoch=len(p.tape), physics_tick=len(p.tape) * n)
                p.transitions.append(dict(scene=actual))

            p.step = step
            requests = []

            def decide(messages):
                dest = json.loads(messages[1]["content"])["feedback"]["next_scene"]
                requests.append(dest)
                return dict(steps=[dict(rule=1, test="@scene", expect=dest, do=["next", 60])])

            contract = NS(
                lines=["advance"], planning=[], goals=[1], controls=[], planning_line=lambda i: "advance"
            )
            with patch.object(agenda, "route", return_value=route):
                result = agenda.play(p, contract, decide, 6, lambda *a, **k: None, transfer=transfer)
            self.assertEqual(len(requests), 3 if transfer else 4)
            self.assertTrue(result["diverged"])
            self.assertEqual(result["observed"][-1], "scan")
            self.assertEqual(result["next_requested"], ["store"])

    def test_control_lists_need_an_unambiguous_verb(self):
        table = [
            "| Select | `7`–`8` | Choose cart, or crane. |",
            "| Cut / Fold / Stack | `A`, `B`, `C` | Apply to selection. |",
        ]
        categories, verbs = public_intent.grouped_controls(table, set("78ABC"))
        self.assertEqual(categories, {"7": "cart", "8": "crane"})
        self.assertEqual(public_intent.effect_key("| Fold paper | press a key |", verbs), "B")
        for title in ["| Unfold |", "| Cut and fold |", "| Carry | fold |"]:
            self.assertIsNone(public_intent.effect_key(title, verbs))
        self.assertEqual(public_intent.grouped_controls(table, {"7", "B"}), ({}, {}))

    def test_ambiguous_field_names_and_local_groups(self):
        nodes = {
            "panel": {"ink": 50, "used": 3, "limit": 7, "lit": True},
            "one": {"model": "P", "level": 4},
            "two": {"model": "P", "level": 8},
        }
        groups, accounts = production.inventory(nodes)
        self.assertEqual(groups, [dict(properties={"model": "P"}, count=2)])
        self.assertEqual(accounts, {"panel": {"ink": 50, "used": 3, "limit": 7}})
        nodes["other"] = dict(nodes["panel"])
        with self.assertRaises(ValueError):
            production.account(nodes, dict(used="used", limit="limit"))

    def test_capacity_can_bind_before_the_first_purchase(self):
        p, plan = printer(capacity=1)
        self.execute(p, plan)
        self.assertEqual(p.tape[0][0], ["add"])

    def test_deposits_are_not_spent_before_arrival_and_preserve_a_replacement(self):
        p, plan = printer(capacity=2)
        bank = p.state["nodes"]["."]
        old = p.step
        collecting = False
        paid = []

        def step(keys, n):
            nonlocal collecting
            if keys == ["load"]:
                collecting = True
                keys = []
            if collecting and n == 10:
                bank["ink"] += 3
            if keys == ["run"]:
                paid.append(bank["ink"])
            old(keys, n)

        p.step = step
        goals = self.execute(p, plan)
        self.assertGreaterEqual(paid[0], 4)
        self.assertTrue(any(g["goal"]["id"].startswith("replacement") for g in goals))

    def execute(self, p, plan, inverse=True):
        log = []
        c = production.Production(
            plan, p, agenda.View(p.state), "done", {1, 2, 3}, lambda kind, **data: log.append((kind, data))
        )
        c.run(inverse)
        return [v for k, v in log if k == "observed"]

    def test_price_and_delivery_change_dispatched_inputs(self):
        for price, delay, expected in [(4, 22, 3), (6, 22, 2), (6, 64, 2)]:
            p, plan = printer(price, delay)
            goals = self.execute(p, plan)
            self.assertEqual(p.state["scene"], "done")
            self.assertEqual(sum("buy" in keys for keys, _ in p.tape), expected)
            self.assertTrue(all(v["changed"] for v in goals))
            idx = next(i for i, (k, n) in enumerate(p.tape) if "run" in k)
            self.assertGreaterEqual(sum(n for _, n in p.tape[:idx]), delay + 3 * expected)

    def test_only_a_binding_limit_triggers_expansion(self):
        p, plan = printer(capacity=2)
        self.execute(p, plan)
        self.assertEqual(
            [k[0] for k, n in p.tape if k], ["buy", "add", "load", "buy", "buy", "buy", "run", "finish"]
        )

    def test_inverse_ablation_and_already_ready(self):
        p, plan = printer()
        with self.assertRaisesRegex(ValueError, "finish"):
            self.execute(p, plan, False)
        self.assertEqual([k for k, n in p.tape if k], [["finish"]])
        p, plan = printer()
        p.state["nodes"]["."]["printed"] = True
        self.execute(p, plan)
        self.assertEqual(p.tape, [(["finish"], 3)])
        self.assertTrue(exploration.Features.select(["practice"], evidence_graph=False).production)
        self.assertFalse(exploration.Features.select(["production"]).production)

    def test_stock_vector_and_slot_cost(self):
        b = Balance((21, 11), 5, 7)
        price = Receipt.measure(Balance((24, 16), 3, 7), b)
        self.assertEqual(price.deficit(b, 3), (0, 4))
        self.assertEqual(price.plan(b), ("reserve", 1))
        self.assertEqual(price.plan(Balance((2, 20), 3, 7), income=(0, 1)), ("release", 0))
        self.assertEqual(price.plan(Balance((2, 20), 3, 7), income=(1, 0)), ("replenish", 2))
        with self.assertRaises(ValueError):
            Receipt.measure(b, b)

    def test_validate_before_touching_controls(self):
        for key, value in [("make", ["arbitrary"]), ("used", ".:unknown"), ("members", {"model": "absent"})]:
            p, plan = printer()
            plan["recipe"][key] = value
            with self.assertRaises(ValueError):
                self.execute(p, plan)
            self.assertFalse(p.tape)

    def test_joint_order_rebinds_to_current_account_and_forgets_on_restart(self):
        for price, transfer in [(4, True), (6, False)]:
            p, _ = printer(price=price)
            p.context.update(
                key_bindings={"P": "buy", "R": "run", "S": "finish"},
                public_interface={"levels": ["paper", "roll"]},
            )
            p.keys.update(["select", "assist"])
            p.transitions = [dict(scene="paper")]
            old = p.step
            # Keep the finish transition observable until the next decision.
            def scene_step(keys, n):
                if keys == ["add"] and p.state["scene"] == "done":
                    p.state.update(scene="roll", scene_epoch=3)
                    p.state["nodes"] = printer()[0].state["nodes"]
                    p.state["nodes"]["."]["ink"] = 7
                    p.transitions.append(dict(scene="roll"))
                    p.tape.append((keys, n))
                    return
                old(keys, n)
                if p.state["scene"] == "done":
                    p.transitions.append(dict(scene="done"))

            p.step = scene_step
            p.context["scenes"] = ["done", "roll"]
            contract = NS(
                lines=["print until ready"],
                goals=[1],
                planning=[],
                planning_line=lambda i: "print",
                controls=[],
                line=lambda i: "print until ready",
            )
            calls = []

            def decide(messages):
                data = json.loads(messages[1]["content"])
                calls.append(messages[0]["content"])
                if calls[-1] == production.OFFER:
                    self.assertEqual(data["next_scene"], "done")
                    return dict(
                        production=dict(
                            strategy="use plotters",
                            actor="head",
                            floor="table",
                            recipe=dict(rule=1, used="taken", limit="space", members={"model": "P"}),
                            work=dict(rule=1, sites=[]),
                            finish=dict(rule=1, at=".", field="printed", expect=True),
                        )
                    )
                if calls[-1] == production.CONTROLS:
                    return dict(make=["P"], teams=["select", "assist"], effect="R", finish=["S"])
                return dict(steps=[dict(rule=1, test="@scene", expect="roll", do=["add"])])

            with patch.object(agenda, "route", return_value=["paper", "done", "roll", "done"]):
                result = agenda.play(p, contract, decide, 4, lambda *a, **kw: None, transfer=transfer)
            self.assertTrue(result["complete"])
            self.assertEqual(calls.count(production.OFFER), 1 if transfer else 2)
            self.assertEqual(sum(k == ["buy"] for k, n in p.tape), 13 // price + 7 // price)
            self.assertEqual(
                [k[0] for k, n in p.tape if k and k[0] in ("select", "assist", "run")],
                ["select", "run", "assist", "run"] * 2,
            )
