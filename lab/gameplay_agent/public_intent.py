"""Map documented interaction rules to testable, launch-local hypotheses.

These links are available to the reverse search only. A control label supplies
neither a measured transition nor authority to decide a repair.
"""
from dataclasses import dataclass
import math
import re

from . import behavior, evidence
from .replay import MAX_STEP_FRAMES
from .strategy import Goal


def grouped_controls(lines, bindings):
    """Resolve parallel lists in a public control table, leaving ambiguous rows unbound."""
    categories, verbs = {}, {}
    for line in lines:
        columns = [s.strip() for s in line.strip().strip("|").split("|")]
        if len(columns) < 3:
            continue
        label, keys, description = columns[:3]
        span = re.fullmatch(r"(\d+)\s*[-–]\s*(\d+)", keys.replace("`", ""))
        if span:
            start, stop = map(int, span.groups())
            options = re.split(r",\s*(?:or |and )?", description.rstrip("."))
            if len(options) == stop - start + 1 and len(options) > 1:
                options[0] = options[0].partition(" ")[-1] or options[0]
                if all(str(i) in bindings for i in range(start, stop + 1)):
                    categories.update({str(i): text for i, text in enumerate(options, start)})
        labels = [s.strip() for s in label.split("/")]
        taps = re.findall(r"`([^`]+)`", keys)
        if len(labels) == len(taps) > 1 and all(t in bindings for t in taps):
            verbs.update(zip(taps, labels))
    return categories, verbs


def effect_key(rule, verbs):
    """Only a unique named verb in the cited mechanic can specify the shared action."""
    title = rule.strip().strip("|").split("|")[0].casefold()
    matches = [k for k, v in verbs.items() if re.search(r"(?<!\w)" + re.escape(v.casefold()) + r"(?!\w)", title)]
    return matches[0] if len(matches) == 1 else None


@dataclass(frozen=True)
class Experiment:
    goal: Goal
    action: str
    control_line: int
    hold_frames: int = 0

    def writer(self):
        return dict(signal=self.goal.signal, action=self.action, requires={}, basis="public_control",
                    line=self.goal.line, control_line=self.control_line, source_events=[], hold_frames=self.hold_frames)

    def spec(self):
        return dict(line=self.goal.line, observe=self.goal.signal, expect=self.goal.expect)


def _verbs(prop):
    """Match an activity to its verb without fuzzy matching node addresses."""
    if not prop.isalpha() or not prop.endswith(("ing", "ed")):
        return set()
    root = prop.removesuffix("ing") if prop.endswith("ing") else prop[:-2]
    forms = {root, root + "e", prop}
    if len(root) >= 3 and root[-1] == root[-2]:
        forms.add(root[:-1])
    return forms


def _rows(contract):
    for number, text in enumerate(contract.lines, 1):
        if not contract.planning_line(number) or "|" not in text:
            continue
        cols = [part.strip() for part in text.strip().strip("|").split("|")]
        if len(cols) >= 3:
            yield number, cols[:3]


def _activity(book, label, instruction, rule):
    # A transition needs both a positive instruction and an independent rule.
    words = behavior._words(instruction)
    rule_words = behavior._words(rule)
    candidates = []
    for addr in book.catalog:
        if addr in book.parameters:
            continue
        node, _, prop = addr.rpartition(":")
        forms = _verbs(prop.lower())
        if not (forms & words and forms & rule_words):
            continue
        if addr in book.observed and book.observed[addr] is not False:
            continue
        related = behavior._words(node) & behavior._words(label)
        candidates.append((bool(related), addr))
    if candidates:
        best = max(weight for weight, _ in candidates)
        matches = [a for weight, a in candidates if weight == best]
        if len(matches) == 1:
            return matches[0], True


def controls(contract, book):
    """Single-control player operations excluding session management."""
    for i in contract.controls:
        cols = contract.line(i).strip().strip("|").split("|")
        if len(cols) < 3:
            continue
        label, keys, effect = cols[:3]
        # Keep an affirmative effect separate from a negative guard ("only
        # when ... is not ..."). A guarded operation remains a trial.
        effect = re.split(r"\b(?:only when|provided that|unless)\b", effect, maxsplit=1, flags=re.I)[0]
        matches = set(re.findall(r"[\w.-]+", keys)).intersection(book.keys)
        if (len(matches) != 1 or re.search(r"\b(?:not|never|disable|cancel|avoid)\b", effect, re.I)
                or behavior._words(label) & {"pause", "quit", "restart", "reset", "menu"}):
            continue
        action, = matches
        yield i, action, label, effect


def _hold(effect, trigger, hz):
    """A documented hold followed by release, with the same interval in both rules."""
    if not re.search(r"\bhold\b.+\brelease\b", trigger, re.I):
        return 0
    seconds = behavior.minimum_seconds(trigger)
    if seconds != behavior.minimum_seconds(effect) or not 0 < seconds <= MAX_STEP_FRAMES / hz:
        return 0
    return math.ceil(seconds * hz)


def experiments(contract, book):
    """Join unique control IDs to public triggers, independently of source access."""
    issue = behavior._words(" ".join(contract.planning))
    options = {}
    rules = list(_rows(contract))
    for i, action, label, effect in controls(contract, book):
        words = behavior._words(label)
        upward = words & {"jump", "ascend", "rise", "leap"}
        if upward and "rise" in book.motion_tests:
            for rule in contract.planning_rules():
                if upward & behavior._words(rule["text"]):
                    signal, value = book.motion_tests["rise"]
                    goal = Goal(rule["line"], signal, value, "public_motion")
                    options[signal, action] = (2, Experiment(goal, action, i))
                    break
        for n, (mechanic, condition, response) in rules:
            if re.search(r"\b(?:never|not|avoid|disable|cancel)\b", response, re.I):
                continue
            trigger = behavior._words(condition)
            same_verb = bool(words & behavior._words(mechanic))
            button = action.rsplit("_", 1)[-1].lower()
            if not (same_verb or button in trigger and trigger & {"press","hold","tap","use"}):
                continue
            if result := _activity(book, label, effect, mechanic + " " + response):
                signal, value = result
                relevance = int(bool(issue & (words | behavior._words(mechanic))))
                goal = Goal(n, signal, value, "public_activity")
                options[signal, action] = (relevance, Experiment(goal, action, i, _hold(effect, condition, book.hz)))
    return [x for _, x in sorted(options.values(), key=lambda item: -item[0])]


def links(options, target, state, history, contract, book):
    """If a documented input failed from this origin, isolate a peer control."""
    writers = [x.writer() for x in options if x.goal.signal in target
               and evidence._signature(target[x.goal.signal]) == evidence._signature(x.goal.expect)
               and not x.goal.matches(state)]
    if not writers:
        return []
    key, value = next(iter(target.items()))
    misses = {q.get("release_control", q["executed"][0]): q["observation_id"] for q in history
              if q.get("executed") and q["target"] == target and q["launch"] == state
              and evidence.replay_match(q["measured"][0].get(key), value) is False}
    if any(w["action"] not in misses for w in writers):
        return [w for w in writers if w["action"] not in misses]
    # A contrast is a competing explanation, not a claimed effect.
    return [dict(signal=key, action=k, control_line=i, requires={}, basis="control_contrast",
                 source_events=list(misses.values()))
            for i, k, _, _ in controls(contract, book) if k not in misses]
