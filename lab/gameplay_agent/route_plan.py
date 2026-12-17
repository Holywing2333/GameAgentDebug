"""Backward planning over proposed milestones. No file or engine access here."""

from dataclasses import dataclass
from itertools import groupby
import math

from . import evidence
from .behavior import minimum_seconds
from .replay import coordinate, normalize_steps, normalize_step


def guide(planner, controller):
    dependencies = '"requires":["entry"],' if planner else ''
    return (
        ' For multi-step play prefer args.route IN PLACE OF steps. Supply scene and '
        '"route":{"line":1,"goal":"end","milestones":{'
        '"entry":{"observe":"Actor:ready","expect":true,"try":["KEY","OTHER"],"frames":30},'
        '"end":{' + dependencies + '"observe":"result","expect":true,"options":[[{"wait":"interval"}]]}}}. '
        'Use a public rule line, real controls and scalar fields. Dispatch input before the first milestone. '
        'Each option is a list of control steps. Use "interval" only for a public minimum after entry. '
        + ('Use requires to trace prerequisites. ' if planner else 'List a linear route in order. ')
        + ('A missed prerequisite stops later inputs. For unknown controls "try":"public" tests documented, '
           'declared keys locally. ' if controller else
           'Only the first option runs. Check all prerequisites afterwards. ')
        + 'Milestones are hypotheses. Bind checks only to actual observation_id and sample.'
    )


@dataclass(frozen=True)
class Milestone:
    name: str
    predicate: dict
    options: tuple

    def step(self, terminal):
        read = {k: v for k, v in self.predicate.items() if k != "expect"}
        if not terminal:
            read["proceed_if"] = self.predicate["expect"]
        return read

    def matches(self, reading):
        test = self.predicate
        return (reading["node"] == test.get("node", ".") and reading["property"] == test["observe"]
                and evidence.replay_match(reading["value"], test["expect"]) is True)


def _order(table, goal, planner):
    """Only reachable ancestors contribute steps. The linear ablation uses supplied order."""
    if not planner:
        if any(entry.get("requires") for entry in table.values()) or list(table)[-1] != goal:
            raise ValueError("With planning off, omit requires and list only the route in order, goal last.")
        return list(table)
    active, result = set(), []

    def visit(name):
        if not isinstance(name, str) or name not in table or name in active:
            raise ValueError("Each prerequisite must name an existing milestone without a cycle.")
        if name in result:
            return
        active.add(name)
        parents = table[name].get("requires", [])
        if not isinstance(parents, list) or len(parents) > len(table):
            raise ValueError("requires must list prerequisite names.")
        for parent in parents:
            visit(parent)
        active.remove(name)
        result.append(name)
    visit(goal)
    return result


def _milestone(name, entry, interval, declared, public):
    if ("expect" not in entry or not isinstance(entry.get("observe"), str)
            or entry.keys() - {"node", "observe", "expect", "options", "requires", "try", "frames"}):
        raise ValueError("Specify one observable scalar, expect and control options at each milestone.")
    test = normalize_step({k: v for k, v in entry.items() if k in ("node", "observe", "expect")})
    if not (evidence._scalar(test["expect"]) or evidence._interval(test["expect"])):
        raise ValueError("Milestone expects a scalar or numeric interval.")
    options = entry.get("options")
    if "try" in entry:
        choices = entry["try"]
        if choices == "public":
            choices = public[:6]
            if not choices:
                raise ValueError("No documented control matches the project declarations. Supply explicit actions.")
        if (options is not None or not isinstance(choices, list)
                or any(not isinstance(key, str) or declared and key not in declared for key in choices)):
            raise ValueError("try lists individual declared input names instead of options.")
        options = [[{"input": [key], "frames": entry.get("frames")}] for key in choices]
    if not isinstance(options, list) or not 1 <= len(options) <= 6:
        raise ValueError("Supply 1-6 alternative lists of control steps per milestone.")
    compiled = []
    for option in options:
        if not isinstance(option, list) or not 1 <= len(option) <= 16:
            raise ValueError("Each option needs 1-16 player control steps.")
        steps = normalize_steps(option)
        for i, step in enumerate(steps):
            if (not step.keys() & {"action", "input", "wait", "steer"}
                    or step.keys() & {"observe", "call", "capture", "ray", "proceed_if"}):
                raise ValueError("Only control steps belong in options. Give the observation at milestone level.")
            for field in ("wait", "frames"):
                if step.get(field) == "interval":
                    if not interval:
                        raise ValueError("interval requires a public minimum, a preceding milestone and a known clock.")
                    step = dict(step, **{field: interval})
            steps[i] = step
        compiled.append(steps)
    return Milestone(name, test, tuple(compiled))


@dataclass(frozen=True)
class RoutePlan:
    line: int
    milestones: tuple

    @classmethod
    def build(cls, route, contract, context, planner=True):
        if not isinstance(route, dict) or route.keys() != {"line", "goal", "milestones"}:
            raise ValueError("route needs line, goal and milestones.")
        table, line = route["milestones"], route["line"]
        if (not isinstance(table, dict) or not 1 <= len(table) <= 10
                or not all(isinstance(k, str) and 0 < len(k) <= 48 and isinstance(v, dict)
                           for k, v in table.items()) or not contract.line(line).strip()):
            raise ValueError("Cite a public line and give 1-10 named milestones.")
        hz = context.get("project_ticks_per_second")
        seconds = minimum_seconds(contract.line(line))
        interval = (math.ceil(hz * seconds) if evidence._number(hz) and 0 < hz <= 10000
                    and math.isfinite(hz * seconds) else None)
        declared = context.get("declared_input_actions", ())
        public = contract.documented_actions(declared)
        order = _order(table, route["goal"], planner)
        return cls(line, tuple(_milestone(k, table[k], interval if i else None, declared, public)
                               for i, k in enumerate(order)))

    def progress(self, row, checkpoints):
        """Check one ordered, input-aligned trace. Never combine samples across attempts."""
        hits = []
        for goal, step in zip(self.milestones, checkpoints, strict=True):
            index = next((i for i in sorted(row.input_samples or ())
                          if row.samples[i]["step"] == step and goal.matches(row.samples[i])), None)
            if index is None:
                break
            hits.append(index)
        return hits

    def prefix(self, memory, readbacks, tool, args):
        """Reuse a measured path to prerequisites only, rechecking every gate on launch."""
        best, choice = (), None
        if not memory.graph or len(self.milestones) < 2:
            return None
        priorities = memory.priorities()
        for event, row in readbacks.items():
            if (row.spec["tool"] != tool or row.calibration or not row.input_samples
                    or any(row.spec["args"].get(k, ".") != args.get(k, ".") for k in ("project", "scene"))):
                continue
            gates = []
            original = normalize_steps(row.spec["args"]["steps"])

            def instant(i):
                sample = row.samples[i]
                return sample["step"], coordinate(sample)

            for (step, _), indices in groupby(sorted(row.input_samples), instant):
                if gates and step <= gates[-1]:
                    continue
                # A group is simultaneous. Each prerequisite needs a distinct
                # aligned slot, but column order does not imply causal order.
                available = list(indices)
                matched = []
                for goal in self.milestones[len(gates):-1]:
                    slot = next((i for i in available if goal.matches(row.samples[i])), None)
                    if slot is None:
                        break
                    available.remove(slot)
                    matched.append(slot)
                if not matched:
                    continue
                # A previously replayed group may already have explicit scalar
                # checkpoints. Use those readings, including any failure there.
                if isinstance(original[step].get("observe"), list):
                    following = original[step+1:step+1+len(matched)]
                    goals = self.milestones[len(gates):len(gates)+len(matched)]
                    if len(following) == len(goals) and all(
                            s in (g.step(False), g.step(True)) for s, g in zip(following, goals)):
                        continue
                i = matched[-1]
                path = memory.prefix(event, i)
                if not path:
                    break
                steps = path["args"]["steps"]
                if (any("ray" in s for s in steps) or "observe" not in steps[-1]
                        or any("proceed_if" in s and j not in gates for j, s in enumerate(steps[:-1]))):
                    break
                gates.extend([step] * len(matched))
                rank = (len(gates), memory.reliability(event, i), -row.samples[i]["physics_tick"],
                        priorities.get(event, 0), event)
                if rank > best:
                    best, choice = rank, (event, list(gates), steps)
                if len(gates) == len(self.milestones) - 1:
                    break
        return choice
