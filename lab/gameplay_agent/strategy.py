"""Translate public objectives into revisable search goals, never into acceptance checks."""

from dataclasses import asdict, dataclass
import re

from . import behavior, evidence


GUIDANCE = (
    ' Include play_goals in the report, e.g. [{"line":2,"observe":"Node:field","expect":true}]. '
    'Start with the earliest measurable change required to reach the outcome, then later milestones. '
    'Use the actual observed scalar type or numeric {min,max}. Never substitute a boolean for a count. '
    'These guide local experiments only. '
    'If no public outcome maps to a known reading, give [] and identify the missing measurement. '
    'Distinguish observing an intermediate event from seeing the expected end state. '
    'Never infer success from a search goal.')


@dataclass(frozen=True)
class Goal:
    line: int
    signal: str
    expect: object
    origin: str

    def matches(self, state):
        return self.signal in state and evidence.replay_match(state[self.signal], self.expect) is True


def _address(name):
    if not isinstance(name, str) or not name or len(name) > 256:
        return None
    node, _, prop = name.rpartition(":")
    if name == "@scene":
        return name
    if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[xyzw])?", prop):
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
        if not key or not contract.line(line).strip() or line in contract.controls:
            continue
        if value is None or not (evidence._scalar(value) or evidence._interval(value)):
            continue
        goal = Goal(line, key, value, "role")
        if goal not in goals:
            goals.append(goal)
    return goals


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
            if len(hits) < len(self.goals) and self.goals[len(hits)].matches(state):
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
