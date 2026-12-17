"""Compile optional strategic milestones into one gated native player session.

An option is an experiment, not a measured transition. The search still selects
the first control. Downstream legs are conditional on actual engine readings.
"""
from hashlib import sha256
import json

from . import evidence, strategy
from .skills import _read


def options(mission, book):
    stages = {}
    for i, goal in enumerate(mission.goals):
        if not strategy.supported(goal.via, book.keys):
            continue
        if isinstance(goal.via, str):
            key = goal.via
        else:
            steps = [dict(s) for s in goal.via]
            # The final wait can finish early. Never shorten a specified press.
            if "wait" in steps[-1]:
                steps[-1]["until"] = {**_read(goal.signal), "expect": goal.expect}
            digest = sha256(json.dumps(steps, sort_keys=True).encode()).hexdigest()
            key = "sequence:" + digest[:16]
            book.options[key] = steps
        stages[i] = key
    return stages


def automatic(plan, proposal, sequences, history, target, book):
    """Bind a strategic proposal only after search selects the experiment."""
    if plan["reason"] != "probe":
        return {}
    if route := proposal.route(plan["actions"][0], history, target):
        return inferred(plan, route, book)
    if len(plan["actions"]) == 1:
        for probe in plan.get("milestones", ()):
            if probe["basis"] == "control_probe":
                for sequence in sequences:
                    if sequence["actions"][0] == probe["action"]:
                        return documented(plan, probe, sequence, book)
    return {}


def documented(plan, probe, sequence, book):
    """A documented continuation is conditional on observing the opening action's effect."""
    suffix = sequence["actions"][1:]
    plan["actions"].extend(suffix)
    plan["states"].extend([None] * len(suffix))
    plan["cost"] += sum(1 + book.options[k][0]["frames"]/book.hz for k in suffix)
    plan["documented_sequence"] = sequence
    return {0: probe["goal"]}


def inferred(plan, legs, book):
    """Compile a proposed causal chain as one conditional experiment."""
    controls, gates = [], {}
    for i, leg in enumerate(legs):
        key = leg["action"]
        if "frames" in leg:
            name = f"hold:{leg['frames']}:{key}"
            book.options[name] = [{"input": [key], "frames": leg["frames"]}]
            key = name
        controls.append(key)
        gates[i] = leg["goal"]
    plan.update(reason="milestone_route", actions=controls, states=[None] * len(controls),
                predicted=[], provenance=[], composed=False,
                cost=sum(1 + sum(s["frames"] for s in book.options[k])/book.hz for k in controls),
                milestones=[{**g, "action": k} for g, k in zip(legs, controls)])
    return gates


def extend(plan, mission, stages, offset):
    """Keep hypotheses separate from predictions. Return gates indexed by full action index."""
    index = mission.depth
    if (not plan["actions"] or index not in stages or plan["actions"][-1] != stages[index]
            or plan["reason"] != "probe"):
        return {}
    gates = {}
    while index in stages:
        goal = mission.goals[index]
        if index > mission.depth:
            plan["actions"].append(stages[index])
            plan["states"].append(None)
        gates[offset + len(plan["actions"])-1] = {goal.signal: goal.expect}
        # A second identical predicate is an event only after a witnessed
        # departure. Do not queue a suffix if the intervening gates leave
        # that signal unconstrained. Replan from the actual measurements.
        for prior in range(index-1, -1, -1):
            earlier = mission.goals[prior]
            if earlier.signal != goal.signal:
                continue
            if (isinstance(earlier.expect, dict)
                    or evidence.replay_match(earlier.expect, goal.expect) is not False):
                if any(g.signal == goal.signal and evidence._signature(g.expect) == evidence._signature(goal.expect)
                       for g in mission.goals[:index]):
                    return gates
            break
        index += 1
    return gates
