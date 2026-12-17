"""Translate public objectives into revisable search goals, never into acceptance checks."""

from dataclasses import asdict, dataclass
import re

from . import behavior, evidence
from .replay import MAX_STEP_FRAMES


GUIDANCE = (
    ' Include play_goals as a list of objects with line (public outcome line number), '
    'observe (one exact node:property address), and expect (desired scalar or numeric bounds). '
    'When goal_choices are present, copy an observe string exactly. Put explanations only in summary. '
    'Start with the earliest measurable change required to reach the outcome, then later milestones. '
    'Use the actual observed scalar type or numeric {min,max}. Never substitute a boolean for a count. '
    'These guide local experiments only. '
    'If no public outcome maps to a known reading, give [] and identify the missing measurement. '
    'Distinguish observing an intermediate event from seeing the expected end state. '
    'Never infer success from a search goal.')

STAGES = (
    ' For a history-dependent symptom describe up to six ordered changes in ONE fresh session, '
    'including the transition after the last prerequisite. Repeated events need an intervening change. '
    'Cite concrete rules or planning_only lines (not usable for checks), never a heading. '
    'Use discriminating values, not ranges containing the initial value. '
    'Optionally add via (one exact player control ID, or a list of up to eight steps of the form '
    '{"input":["ID"],"frames":12} or {"wait":30}) to a goal. It proposes how to reach that goal. '
    'The controller will test the result before continuing. Use only publicly documented controls. '
    'Do not supply methods, success flags or an independent launch for a later milestone.')


@dataclass(frozen=True)
class Goal:
    line: int
    signal: str
    expect: object
    origin: str
    via: object = None

    def matches(self, state):
        return self.signal in state and evidence.replay_match(state[self.signal], self.expect) is True


def _address(name):
    if not isinstance(name, str) or not name or len(name) > 256:
        return None
    node, _, prop = name.rpartition(":")
    if name == "@scene":
        return name
    if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[xyzw]|/[A-Za-z_]\w*)?", prop):
        return None
    if node and node != "." and any(s in ("", "..", ".") or "\\" in s or ":" in s for s in node.split("/")):
        return None
    return (node or ".") + ":" + prop


def proposed(contract, proposals):
    goals = []
    for item in proposals[:6] if isinstance(proposals, list) else ():
        if not isinstance(item, dict):
            continue
        line, value = item.get("line"), item.get("expect")
        key = _address(item.get("observe"))
        if not key or not contract.planning_line(line):
            continue
        if value is None or not (evidence._scalar(value) or evidence._interval(value)):
            continue
        goal = Goal(line, key, value, "role", item.get("via"))
        if (not goals or goals[-1].signal != key
                or evidence._signature(goals[-1].expect) != evidence._signature(value)):
            goals.append(goal)
    return goals


def supported(via, keys):
    if isinstance(via, str):
        return via in keys
    if not isinstance(via, list) or not 1 <= len(via) <= 8:
        return False
    for step in via:
        if not isinstance(step, dict) or set(step) not in ({"wait"}, {"input", "frames"}):
            return False
        frames = step.get("wait", step.get("frames"))
        if type(frames) is not int or not 1 <= frames <= MAX_STEP_FRAMES:
            return False
        if "input" in step:
            buttons = step["input"]
            if (not isinstance(buttons, list) or not 1 <= len(buttons) <= 4
                    or not all(isinstance(k, str) and k in keys for k in buttons)):
                return False
    return any("input" in step for step in via)


class Observables:
    """Local to a single launch. Discovery supplies names, live samples supply types."""

    def __init__(self, contract, fields, samples, keys=()):
        self.contract = contract
        self.keys = keys
        self.fields = set(fields) | {"@scene"}
        self.last = {k: v for k, v in samples.items()
                     if k in self.fields and v is not None and evidence._scalar(v)}

    def choices(self):
        words = set().union(*(behavior._words(self.contract.line(i)) for i in self.contract.goals))
        def priority(name):
            return (name not in self.last, not bool(behavior._words(name) & words), name)
        rows = []
        for name in sorted(self.fields, key=priority):
            if _address(name) != name:
                continue
            row = {"observe": name}
            if name in self.last:
                value = self.last[name]
                row["type"] = "number" if evidence._number(value) else "bool" if type(value) is bool else "string"
            rows.append(row)
            if len(rows) == 16:
                break
        return rows

    def bind(self, items):
        """No fuzzy field selection, type coercion or automatic expected values."""
        accepted, declined = [], []
        for index, item in enumerate(items[:6] if isinstance(items, list) else ()):
            raw = item.get("observe") if isinstance(item, dict) else None
            name = _address(raw)
            if isinstance(raw, str) and ":" not in raw and "." in raw:
                matches = {key for key in self.fields if key.replace(":", ".", 1) == raw or key == name}
                name = next(iter(matches)) if len(matches) == 1 else None
            if name not in self.fields:
                reason = "unobserved_address"
            elif not proposed(self.contract, [{**item, "observe": name}]):
                reason = "invalid_reference_or_expectation"
            elif name in self.last and evidence.replay_match(self.last[name], item["expect"]) is None:
                reason = "incompatible_type"
            elif (isinstance(item["expect"], dict) and name in self.last
                  and evidence.replay_match(self.last[name], item["expect"]) is True
                  and not any(g["observe"] == name for g in accepted)):
                reason = "range_already_satisfied"
            elif "via" in item and not supported(item["via"], self.keys):
                reason = "unsupported_player_sequence"
            else:
                via = {"via": item["via"]} if "via" in item else {}
                accepted.append(dict(observe=name, line=item["line"], expect=item["expect"], **via))
                continue
            declined.append({"index": index, "reason": reason})
            if any(isinstance(g, dict) and "via" in g for g in items[:6]):
                # Dropping a prerequisite must not authorize a later input.
                break
        return accepted, declined


def scene_lead(contract, interface):
    """An explicitly named public destination can guide a probe, never a check."""
    endings = interface.get("endings", {})
    if not isinstance(endings, dict) or not endings:
        return
    matches = {}
    # An ordinary project may supply the symptom directly in the task text.
    rules = contract.planning_rules() or ({"line": i, "text": contract.line(i)} for i in contract.goals)
    for rule in rules:
        text = rule["text"]
        if (not re.search(r"\b(?:must|should|shall|required)\b|应当|应该|必须", text, re.I)
                or re.search(r"\b(?:not|avoid|without|never)\b|不能|禁止|避免", text, re.I)):
            continue
        for name, destination in endings.items():
            if (isinstance(destination, str) and name and re.search(
                    r"(?<!\w)" + re.escape(name) + r"(?!\w)", text, re.I)):
                matches[destination] = rule["line"]
    if len(matches) == 1:
        destination, line = next(iter(matches.items()))
        return dict(line=line, signal="@scene", expect=destination, origin="public_probe_only")


def infer(contract, fields):
    """Only infer a tentative objective on a unique whole field name in an affirmative rule."""
    for i in contract.goals:
        text = contract.line(i)
        matches = []
        for address in fields:
            field = address.rsplit(":", 1)[-1]
            if len(field) < 3 or field.startswith("@"):
                continue
            name = re.escape(field).replace("_", r"[\s_]+")
            match = re.search(r"\b" + name + r"\b\s*(?:must|shall|should|will)?\s*"
                              r"(?:become|be|is|reach|=|:)?\s*(at least\s+|>=\s*)?"
                              r"(true|false|on|off|-?\d+(?:\.\d+)?)\b", text, re.I)
            if not match:
                continue
            value = match[2].lower()
            if value in ("true", "on", "false", "off"):
                expect = value in ("true", "on")
            else:
                expect = {"min": float(value)} if match[1] else float(value)
                if not (evidence._number(expect) or evidence._interval(expect)):
                    continue
            matches.append(Goal(i, address, expect, "public_text"))
        if len(matches) == 1:
            return matches
    return []


class Mission:
    """A stage can advance only via ordered samples from a single launch."""

    def __init__(self, contract, proposals, fields):
        self.goals = proposed(contract, proposals) or infer(contract, fields)
        self.depth = 0
        self.prefix = []
        self.states = []
        self.witness = None
        self.hits = []

    def target(self):
        if self.depth < len(self.goals):
            goal = self.goals[self.depth]
            return {goal.signal: goal.expect}
        return {}

    def update(self, actions, states, event, *, replaying=False):
        hits = []
        for index, state in enumerate(states):
            if len(hits) >= len(self.goals):
                break
            goal = self.goals[len(hits)]
            if not goal.matches(state):
                continue
            # A persistent value cannot witness a repeated event.
            earlier = [i for g, i in zip(self.goals, hits) if g.signal == goal.signal
                       and evidence._signature(g.expect) == evidence._signature(goal.expect)]
            if earlier and not any(goal.signal in s and evidence.replay_match(s[goal.signal], goal.expect) is False
                                   for s in states[earlier[-1]+1:index]):
                continue
            hits.append(index)
        # A replayed prefix that drifted must not keep its stale progress.
        if not replaying and len(hits) < self.depth and actions[:len(self.prefix)] != self.prefix:
            return
        if hits and (len(hits) != self.depth or hits[-1] <= len(self.prefix)-1):
            self.prefix = actions[:hits[-1]+1]
            self.states = states[:hits[-1]+1]
            self.witness, self.hits = event, hits
        elif not hits and self.depth:
            self.prefix, self.states, self.witness, self.hits = [], [], None, []
        self.depth = len(hits)

    def brief(self):
        return dict(goals=[asdict(g) for g in self.goals], reached=self.depth, active=self.target(),
                    observation_id=self.witness, hit_steps=self.hits, prefix=self.prefix)
