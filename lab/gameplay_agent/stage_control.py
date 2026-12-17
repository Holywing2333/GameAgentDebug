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
