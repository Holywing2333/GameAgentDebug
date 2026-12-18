"""Propose intermediate experiments. Nothing in this module can issue input or approve a check."""

from collections import Counter
from dataclasses import dataclass
import math
import re

from . import behavior, evidence
from .replay import MAX_STEP_FRAMES
from .strategy import Goal


@dataclass(frozen=True)
class CounterGoal:
    """The direction comes from the public rule. Only the engine supplies the origin."""
    line: int
    signal: str
    direction: int

    def bind(self, launch):
        value = launch.get(self.signal)
        if type(value) is int:
            bound = "min" if self.direction > 0 else "max"
            return Goal(self.line, self.signal, {bound: value + self.direction}, "public_counter")


def counter_goal(contract, fields):
    """Nominate one unambiguous integer counter to measure before selecting a bound."""
    choices = {}
    for i, line in enumerate(contract.lines, 1):
        if not contract.planning_line(i) or re.search(r"\b(?:never|not|without|avoid)\b|不要|禁止", line, re.I):
            continue
        for verb, phrase in re.findall(
                r"\b(increment|decrement|increase|decrease|raise|lower)\s+(?:the\s+)?"
                r"([\w -]{2,48}?)\s+(?:count|counter)\b", line, re.I):
            name = re.sub(r"[ -]+", "_", phrase.casefold())
            direction = 1 if verb.casefold() in ("increment", "increase", "raise") else -1
            for key in fields:
                if key.rpartition(":")[2].casefold() in (name, name+"_count", name+"_counter"):
                    choices.setdefault((key,direction), CounterGoal(i,key,direction))
    return next(iter(choices.values())) if len(choices) == 1 else None


def destinations(lead, launch, levels, contract):
    """Expand an explicitly repeated transition only along a declared ordered interface."""
    final = Goal(lead["line"], lead["signal"], lead["expect"], lead["origin"])
    rule = contract.planning_line(final.line)
    if (not levels or launch != levels[0] or len(levels) != len(set(levels))
            or final.expect in levels or not re.search(r"\b(every|each)\b|每次", rule, re.I)
            or not re.search(r"\b(advance|next|continue|progress)\b|继续|下一", rule, re.I)):
        return [final]
    stages = []
    for following in levels[1:]:
        stages.extend([final, Goal(final.line, "@scene", following, "public_sequence")])
    return stages + [final]


def affordances(contract, keys, fields):
    """Find discriminating public control/observable pairs, not mandatory route steps.

    Require a unique compound identifier and an independent task reference.
    A matching name is enough to propose a probe, never to infer its effect.
    """
    references = [(n, behavior._words(line)) for n, line in enumerate(contract.lines, 1)
                  if contract.planning_line(n) and (n in contract.goals or line.count("|") >= 3)
                  and not re.search(r"\b(?:never|avoid|not|without)\b|禁止|不要", line, re.I)]
    controls = [(key, behavior._words(key)) for key in keys]
    common = Counter(word for _, words in controls for word in words)
    pairs = []
    for signal in fields:
        words = behavior._words(signal.rpartition(":")[2])
        if not words.intersection({"open", "active", "enabled", "ready", "selected", "visible", "armed"}):
            continue
        for action, terms in controls:
            shared = words & terms
            distinctive = {w for w in shared if common[w] == 1}
            if len(shared) < 2 or not distinctive:
                continue
            line = next((n for n, text in references if text & distinctive), None)
            if line:
                pairs.append(dict(signal=signal, action=action, line=line))
    signals = Counter(p["signal"] for p in pairs)
    actions = Counter(p["action"] for p in pairs)
    return [p for p in pairs if actions[p["action"]] == signals[p["signal"]] == 1]


def probe_links(target, pairs, state, attempted):
    """Expose an optional measurement when the remote state has no known producer."""
    if set(target) != {"@scene"} or target["@scene"] == state.get("@scene"):
        return []
    links = []
    for pair in pairs:
        key, action = pair["signal"], pair["action"]
        if action in attempted or key in state and state[key] is not False:
            continue
        links.append(dict(signal="@scene", action=None, requires={key: True}, basis="public_probe",
                          line=pair["line"], source_events=[]))
        links.append(dict(**pair, requires={}, basis="control_probe", source_events=[]))
    return links


def sequences(contract, keys, bindings):
    """Parse a documented 'A, then B [with C]' instruction, with optional digit choices."""
    def resolve(name):
        return name if name in keys else bindings.get(name.upper())

    for line in contract.controls:
        text = contract.line(line)
        if re.search(r"\b(?:not|avoid|never|without|or press)\b|禁止|不要", text, re.I):
            continue
        match = re.search(r"`([^`]+)`\s*[,，]?\s*(?:then|接着|然后)\s*`([^`]+)`"
                          r"(?:\s*[-–至]\s*`(\d)`)?", text, re.I)
        if not match:
            continue
        first, item, end = match.groups()
        tail = re.findall(r"(?:\bwith\b|\bthen\b|再按|使用)\s*`([^`]+)`", text[match.end():], re.I)
        if end and not re.fullmatch(r"\d", item):
            continue
        choices = (str(n) for n in range(int(item), int(end)+1)) if end else [item]
        for choice in choices:
            controls = [resolve(s) for s in (first, choice, *tail)]
            if len(controls) <= 4 and all(c in keys for c in controls):
                yield dict(line=line, actions=controls)


def chain(target, links, state=None):
    """Order the unique writers of a conjunction, sharing common prerequisites."""
    state = state or {}
    path, visiting, planned = [], set(), {}

    def prepare(needs):
        # A bounded prerequisite may need two launch-aligned duration
        # samples. Schedule it before independent switches, in either order
        # of the source conjunction.
        for key, value in sorted(needs.items(), key=lambda kv: not isinstance(kv[1], dict)):
            if key in planned:
                if planned[key] != evidence._signature(value):
                    return False
                continue
            if key in state and evidence.replay_match(state[key], value) is True:
                continue
            writers = [r for r in links if r["signal"] == key and r.get("destination", value) == value]
            if len(writers) != 1 or key in visiting or len(planned) + len(visiting) >= 6:
                return False
            writer, = writers
            visiting.add(key)
            if not prepare(writer["requires"]):
                return False
            visiting.remove(key)
            planned[key] = evidence._signature(value)
            if writer["action"] is not None:
                path.append(dict(action=writer["action"], goal={key: value}, requires=writer["requires"],
                                 source_events=writer["source_events"]))
        return True

    return path if prepare(target) else []


def pace(legs, history, options, max_frames):
    """Infer a hold length only after two different measured durations agree on rate."""
    if len(legs) < 2:
        return
    first = legs[0]
    signal, bound = next(iter(first["goal"].items()))
    if not isinstance(bound, dict) or len(bound) != 1:
        return
    action = first["action"]
    longer = "hold:" + action
    if longer not in options:
        return
    samples = {}
    for attempt in history:
        executed = attempt.get("executed", [])
        if (not executed or executed[0] not in (action, longer) or attempt.get("confirmed_prefix")):
            continue
        start = attempt["launch"]
        end = attempt["measured"][0]
        a, b = start.get(signal), end.get(signal)
        if (not evidence._number(a) or not evidence._number(b) or a == b
                or start.get("@scene") != end.get("@scene")):
            return
        frames = attempt.get("first_elapsed")
        if not frames:
            return
        samples[attempt["observation_id"]] = (a, (b-a)/frames, frames)
    if not samples:
        return dict(calibrate=action, observations=[])
    direction, target = next(iter(bound.items()))
    origin, rate, _ = next(iter(samples.values()))
    if ((direction == "min") != (rate > 0) or evidence.replay_match(origin, bound) is not False
            or any(a != origin or not math.isclose(v, rate) for a, v, _ in samples.values())):
        return
    estimate = (target-origin) / rate
    if not math.isfinite(estimate):
        return
    frames = math.ceil(estimate)
    if frames <= max(s[2] for s in samples.values()):
        return
    if len(samples) == 1:
        return dict(calibrate=longer, observations=list(samples))
    if len({s[2] for s in samples.values()}) < 2 or frames > 3 * max_frames:
        return
    stages = []
    elapsed = 0
    while elapsed < frames:
        count = min(max_frames, frames - elapsed)
        elapsed += count
        expect = bound if elapsed == frames else {direction: origin + elapsed * rate}
        stages.append({**first, "frames": count, "goal": {signal: expect}})
    return dict(stages=stages + legs[1:], observations=list(samples), rate=rate, origin={signal: origin})


@dataclass
class Proposal:
    """A proposal can alter search order or supply conditional steps. It has no replay authority."""
    candidates: list
    legs: list
    timing: dict | None = None

    @property
    def calibration(self):
        return (self.timing or {}).get("calibrate")

    def route(self, history, target):
        if any(p.get("reason") == "milestone_route" and p["target"] == target for p in history):
            return
        if self.timing:
            return self.timing.get("stages")
        # For a single Boolean prerequisite keep the ordinary one-step
        # feedback loop. Bundle longer chains only when each gate is testable.
        if (len(self.legs) >= 3
                and all(type(next(iter(g["goal"].values()))) is bool for g in self.legs[:-1])):
            return self.legs


def propose(target, state, candidates, probes, model, plans, options, *, estimate_duration):
    legs = chain(target, candidates, state)
    if not legs and not model.producers(target, scope=state):
        attempted = {a for plan in plans for a in plan.get("executed", ())}
        candidates = [*candidates, *probe_links(target, probes, state, attempted)]
    timing = pace(legs, plans, options, MAX_STEP_FRAMES) if estimate_duration else None
    return Proposal(candidates, legs, timing)


def witnesses(plan, measured):
    """Count a milestone only on a measured crossing by its proposed input."""
    hits = []
    for i, (before, action, after) in enumerate(measured):
        for j, goal in enumerate(plan.get("milestones", ())):
            if plan["reason"] == "milestone_route" and j != i:
                continue
            if goal["action"] != action:
                continue
            if all(k in before and evidence.replay_match(before[k], v) is False
                   and k in after and evidence.replay_match(after[k], v) is True
                   for k, v in goal["goal"].items()):
                hits.append(dict(step=i, **goal))
    return hits
