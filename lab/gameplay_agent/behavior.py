"""Public requirements and measured prerequisites for guided input checks.

A candidate cannot manufacture its own acceptance criteria. Source references
are resolved once against the public, pre-edit text. A bound value can remain
useful to diagnosis even when it has no power to veto a change.
"""
from dataclasses import dataclass
import json
import math
from pathlib import PurePosixPath
import re

from . import evidence
from .replay import normalize_steps, observation_index

GEOMETRY = frozenset(("@steer_gap", "until(@steer_gap)"))

ROUTE = (
    " Use the public controls in the handoff. Work forward from the last reached milestone. "
    "Exercise the action that causes the reported effect and measure that effect, not just motion. "
    "Locate and test the entry condition before extending a route. Check whether the chosen action "
    "actually affects the actor or trigger. Time in the scene is not time in a later state. "
    "Plan a continuous sequence long enough for the stated interval, including setup and exit. "
    "An independent replay restarts the scene. Record start, prerequisite and outcome in one replay. "
    "For a missing transition, measure the condition immediately before it and the event that should follow. "
    "Do not insert a project method call in a player acceptance run.")
BINDING = (
    ' Include "basis" in each check, e.g. {"observation_id":17,"sample":3,"purpose":"target",'
    '"expect":true,"basis":{"line":8,"action":"activate","requires":[{"sample":0,"expect":true}]}}. '
    "Use a line from public_contract and copy exactly ONE dispatched action identifier from that same "
    "observation before the chosen sample. Do not add a description, duration or join action names. "
    "Never treat a still-pending intermediate result as the desired final outcome. Requires is optional, "
    "except a timed outcome must witness its clock origin as the first prerequisite. Cite the actual "
    "outcome, not a generic nearby sentence. For timed checks measure an independent start signal. "
    "Never promote incidental baseline numbers to regression "
    "requirements. A check without public evidence is diagnostic. Report missing evidence honestly.")


_DURATION = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*[- ]?\s*(milliseconds?|ms|seconds?|secs?|s|minutes?|mins?|秒|分钟)(?![a-z])", re.I)
_CONTROL = re.compile(r"\b(?:controls?|input actions?|key bindings?|commands?)\b|按键|操作说明|控制方式", re.I)
_OUTCOME = re.compile(r"\b(?:requires?|must|shall|should|after|when|complete|finish|until|expected|"
                      r"victory|failure|endings?|success|restarts?|retries|at least)\b|须|才能|完成|结束|之后", re.I)


def minimum_seconds(text):
    """Lower bound for explicitly timed requirements. Deadlines are not minima."""
    durations = []
    for m in _DURATION.finditer(text):
        prefix = text[:m.start()].casefold().rsplit(".", 1)[-1][-64:]
        if re.search(r"(?:within|at most|under|before|less than|up to|不超过)\s*$", prefix):
            continue
        if not re.search(r"\b(?:for|after|lasts?|survive|surviving|full|complete|at least|hold|wait)\b|持续|至少|经过", prefix):
            continue
        unit = m[2].lower()
        factor = .001 if unit.startswith(("millisecond", "ms")) else 60 if unit.startswith(("min", "分钟")) else 1
        durations.append(float(m[1]) * factor)
    return max(durations, default=0)


@dataclass(frozen=True)
class Contract:
    document: str
    lines: tuple
    controls: tuple
    goals: tuple
    planning: tuple = ()

    @classmethod
    def extract(cls, text, document="task"):
        controls, goals = [], []
        lines = tuple(text[:96000].splitlines())
        section = False
        for number, line in enumerate(lines, 1):
            if line.lstrip().startswith("#"):
                section = bool(_CONTROL.search(line))
                continue
            if not line.strip() or line.strip().strip("| -:") == "":
                continue
            if section:
                controls.append(number)
            elif _OUTCOME.search(line) or minimum_seconds(line) or len(lines) == 1:
                goals.append(number)
        return cls(document, lines, tuple(controls), tuple(goals))

    @classmethod
    def for_task(cls, task):
        # Resolve only the public document already staged by the benchmark adapter.
        if getattr(task, "benchmark", "") == "swe-game":
            path = task.workspace / "GAMEPLAY_REQUIREMENTS.md"
            if path.is_file() and path.resolve().is_relative_to(task.workspace.resolve()):
                rules = cls.extract(path.read_text(encoding="utf-8-sig"), path.name)
                issue = path.with_name("BUG_REPORT.md")
                if issue.is_file() and issue.resolve().is_relative_to(task.workspace.resolve()):
                    # Extra IDs are usable only by the planner. line() and the check binder
                    # continue to resolve the original public requirements unchanged.
                    lines = issue.read_text(encoding="utf-8-sig")[:12000].splitlines()
                    planning = tuple(line.strip() for line in lines if line.strip()
                                     and not line.lstrip().startswith("#"))[:12]
                    return cls(rules.document, rules.lines, rules.controls, rules.goals, planning)
                return rules
        return cls.extract(getattr(task, "prompt", ""))

    def brief(self):
        goals = sorted(self.goals, key=lambda i: (-minimum_seconds(self.lines[i-1]), i))[:8]
        return {"document": self.document,
                "controls": [self.lines[i-1][:240] for i in self.controls[:12]],
                "rules": [{"line": i, "text": self.lines[i-1][:460],
                           "minimum_seconds": minimum_seconds(self.lines[i-1])} for i in goals]}

    def line(self, n):
        return self.lines[n-1] if type(n) is int and 1 <= n <= len(self.lines) else ""

    def planning_rules(self):
        return [{"line": i, "text": line[:360]} for i, line in enumerate(self.planning, len(self.lines)+1)]

    def planning_line(self, n):
        if type(n) is int and len(self.lines) < n <= len(self.lines) + len(self.planning):
            return self.planning[n-len(self.lines)-1]
        line = self.line(n).strip()
        if n in self.controls or line.startswith("#") or not re.search(r"\w", line):
            return ""
        return line

    def documented_actions(self, offered):
        """Exact declared identifiers in public control order, with or without Markdown."""
        names = sorted({key for key in offered if isinstance(key, str) and key}, key=len, reverse=True)
        if not names:
            return []
        # Match the longest declared name at each position. An identifier such
        # as move_left or move-left does not document an action called move.
        key = re.compile(r"(?<![\w-])(?<!\w\.)(?:" + "|".join(map(re.escape, names)) + r")(?![\w-]|\.\w)")
        return list(dict.fromkeys(m[0] for i in self.controls for m in key.finditer(self.line(i))))

    def player_actions(self, offered):
        """Expand public shorthand only against the intersection of live and declared keys."""
        names = set(offered)
        found, variants = {}, {}
        identifier = r"[\w-]+(?:\.[\w-]+)*"
        for i in self.controls:
            for item in re.findall(rf"{identifier}(?:/{identifier})*", self.line(i)):
                first, *rest = item.split("/")
                if first not in names:
                    continue
                found[first] = None
                prefix = first[:max(first.rfind("_"), first.rfind("-"))+1]
                for suffix in rest:
                    matches = names.intersection({suffix, prefix + suffix})
                    if len(matches) == 1:
                        variants[matches.pop()] = None
        # Cover distinct controls before spending the first probe on every
        # direction of a single family.
        found.update(variants)
        # Technical sections can list exact player action IDs outside the controls table.
        for line in self.lines:
            for key in re.findall(r"`([\w.-]+)`", line):
                if key in names:
                    found[key] = None
        return list(found)

    def coverage(self, readbacks):
        """Expose omissions without equating an accepted press with a mechanic working."""
        offered, used, horizons = set(), set(), []
        minimums = [(i, t) for i in self.goals if (t := minimum_seconds(self.line(i))) > 0]
        for row in readbacks.values():
            data = json.loads(row.output)
            offered.update(data.get("input_actions", []))
            if row.calibration:
                continue
            actions = _actions(data, float("inf"))
            used.update(actions)
            timed = data.get("replay_timing", {})
            horizon = {"event": row.event, "game_seconds": timed.get("game_seconds"),
                       "dispatched": sorted(actions)[:16], "aligned_samples": len(row.input_samples or ())}
            horizon.update(_input_timeline(data))
            if row.input_samples:
                if minimums and horizon.get("released_tail_ticks", 0) * 2 > timed.get("physics_ticks", 0):
                    # An opportunity to check entry, never a verdict on a legitimate wait.
                    seen = {}
                    for sample in row.samples.values():
                        prop = sample["property"]
                        if prop in ("@game_seconds", "@physics_tick") or prop in GEOMETRY:
                            continue
                        key = (sample.get("scene_epoch"), sample["node"], prop)
                        seen.setdefault(key, set()).add((type(sample["value"]), sample["value"]))
                    if seen and not any(len(values) > 1 for values in seen.values()):
                        horizon["no_sampled_change_during_long_wait"] = True
                last = row.samples[max(row.input_samples)]
                horizon["last_input_sample_tick"] = last.get("physics_tick")
                # Only rule out intervals longer than the entire measured run. Sufficient
                # duration by itself says nothing about when an interaction started.
                seconds, hz = timed.get("game_seconds"), timed.get("ticks_per_second")
                if evidence._number(seconds):
                    short = [{"line": i, "minimum_seconds": t,
                              **({"nominal_ticks_after_entry": math.ceil(t*hz)}
                                 if evidence._number(hz) and 0 < hz <= 10000 and math.isfinite(t*hz) else {})}
                             for i, t in minimums if seconds + 1e-6 < t]
                    if short:
                        horizon["short_of_public_intervals"] = short[:4]
            if data.get("monitors"):
                horizon.update(monitor_window(data))
            horizons.append(horizon)
        return {"dispatched_actions": sorted(used)[:32],
                "documented_untried": [key for key in self.documented_actions(offered) if key not in used][:32],
                "separate_replays": horizons[-4:]}


def _input_timeline(data):
    """Union of actual holds on the physics clock. This cannot time a gameplay state."""
    timing = data.get("replay_timing", {})
    end = timing.get("physics_ticks")
    stream = data.get("action_stream")
    if type(end) is not int or end < 0 or not isinstance(stream, list) or not stream:
        return {}
    held, presses = set(), []
    active = previous = 0
    for edge in stream:
        if not isinstance(edge, dict):
            return {}
        tick, down, keys = edge.get("physics_tick"), edge.get("pressed"), edge.get("actions")
        if (type(tick) is not int or not previous <= tick <= end or type(down) is not bool
                or not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k for k in keys)):
            return {}
        if held:
            active += tick - previous
        if down:
            if edge.get("step") == -1:  # A scene resume restores an existing hold.
                if not held.issuperset(keys):
                    return {}
            else:
                presses.append((tick, keys))
            held.update(keys)
        elif held.issuperset(keys):
            held.difference_update(keys)
        else:
            return {}
        previous = tick
    # The adapter releases outstanding keys at replay end. Do not infer a
    # missing edge from the requested frames or the final observation.
    if held or ("input_events" in data and presses != [
            (e.get("physics_tick"), e.get("actions")) for e in data["input_events"]]):
        return {}
    result = {"input_held_ticks": active, "released_tail_ticks": end - previous}
    hz = timing.get("ticks_per_second")
    if evidence._number(hz) and 0 < hz <= 10000:
        result.update(nominal_input_held_seconds=round(active / hz, 6),
                      nominal_released_tail_seconds=round((end - previous) / hz, 6))
    return result


def monitor_window(data):
    """Report a shared quiet interval only for continuous monitors of a single scene."""
    end = data.get("replay_timing", {}).get("physics_ticks")
    spans = data.get("monitors", {})
    if type(end) is not int or not spans:
        return {}
    latest = 0
    for span in spans.values():
        first, last = span.get("first", {}), span.get("last", {})
        if ("first_error" in span or last.get("physics_tick") != end
                or first.get("scene_epoch") != last.get("scene_epoch")):
            return {}
        recent = span.get("recent") or []
        point = recent[-1] if recent else first
        tick = point.get("physics_tick")
        if type(tick) is not int or not 0 <= tick <= end or (span.get("changes") and not recent):
            return {}
        latest = max(latest, tick)
    return {"monitored_fields": list(spans)[:12], "end_tick": end, "quiet_tail_ticks": end - latest}


def _actions(output, tick):
    return {action for event in output.get("input_events", [])
            if event.get("physics_tick", 0) < tick for action in event.get("actions", [])}


def _words(value):
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", value).casefold()
    return set(re.findall(r"[a-z]{3,}|[\u4e00-\u9fff]+", text)) - {
        "the", "value", "true", "false", "res", "tscn", "until", "global", "position"}


def _literal_link(rule, sample, expect):
    """Require a connection beyond a line number. Never trust sample-derived thresholds."""
    subject = sample["property"]
    terms = _words(subject)
    if isinstance(expect, str):
        # A property name alone cannot justify an arbitrary enum or scene.
        terms = _words(PurePosixPath(expect).stem)
    if not terms.intersection(_words(rule)):
        return False
    if isinstance(expect, bool):
        clauses = [c for c in re.split(r"[,.!?;。！？]", rule.casefold()) if terms.intersection(_words(c))]
        polarities = {not bool(re.search(r"\b(?:not|never|false|cannot)\b|禁止|不得|不能", c))
                      for c in clauses}
        return polarities == {expect}
    if expect is None:
        return False
    # A duration in the citation cannot justify an unrelated counter threshold.
    bounds = expect if isinstance(expect, dict) else {"eq": expect} if evidence._number(expect) else {}
    if not bounds:
        return True
    # An explicit minimum is neither an upper bound nor a requirement for equality.
    values = set()
    for clause in re.split(r"[,.!?;。！？](?!\d)", _DURATION.sub(" ", rule)):
        if not terms.intersection(_words(clause)):
            continue
        for match in re.finditer(r"(?<![\w.])-?\d+(?:\.\d+)?(?!\w)", clause):
            prefix = clause[:match.start()].rstrip().lower()
            if re.search(r"(?:at least|no fewer than|minimum(?: of)?|>=|≥|至少)$", prefix):
                op = "min"
            elif re.search(r"(?:at most|no more than|maximum(?: of)?|<=|≤|至多)$", prefix):
                op = "max"
            elif re.search(r"(?:exactly|equals?|==|=|恰好|等于)$", prefix):
                op = "eq"
            else:
                continue
            values.add((op, float(match[0])))
    return all(pair in values for pair in bounds.items())


def _requires_hold(rule, action):
    """Only an explicit sustained control, not an instruction to hold a position."""
    control = rf"(?<!\w){re.escape(action)}(?!\w)|\b(?:button|key|input|switch|trigger|control)\b"
    for match in _DURATION.finditer(rule):
        clause = re.split(r"[.,!?。！？]", rule[:match.start()])[-1][-90:]
        hold = re.search(r"\bhold(?:ing)?\b|按住|长按", clause, re.I)
        if hold and (hold[0] in ("按住", "长按") or re.search(control, clause[hold.end():], re.I)
                     or re.fullmatch(r"\s*(?:for|for at least)?\s*", clause[hold.end():], re.I)):
            return True
    return False


def _held_for_interval(data, action, start, sample, duration, hz):
    """Use executed edges. A later press cannot fill an earlier gap."""
    origin = start["physics_tick"]
    if "game_seconds" in start and "game_seconds" in sample:
        # With a variable clock only a witnessed checkpoint can establish elapsed time.
        end = min(r["physics_tick"] for r in data["observations"]
                  if r.get("physics_tick") is not None and "game_seconds" in r
                  and origin <= r["physics_tick"] <= sample["physics_tick"]
                  and r["game_seconds"] - start["game_seconds"] + 1e-6 >= duration)
    else:
        end = origin + math.ceil(duration * hz - 1e-6)
    held = False
    for edge in data.get("action_stream", ()):
        if action not in edge["actions"]:
            continue
        tick = edge["physics_tick"]
        if tick <= origin:
            held = edge["pressed"] is True
        elif tick < end and not edge["pressed"]:
            return False
    return held


def assess(contract, spec, output, *, aligned, tool_ok=True):
    """Re-evaluate the same frozen checks on baseline *and* every candidate."""
    basis = spec.get("basis", {})
    line = basis.get("line") if isinstance(basis, dict) else None
    rule = contract.line(line)
    index = observation_index(spec)
    result = {"authority": "diagnostic", "line": line, "sample": index}

    def reject(reason):
        return {**result, "reason": reason}

    if not tool_ok:
        return reject("tool_error")
    if not aligned or index is None:
        return reject("unobserved")
    if "basis" in spec:
        try:
            validate_basis(basis, index)
        except ValueError:
            return reject("invalid_basis")
    data = json.loads(output)
    rows = data["observations"]
    sample = rows[index]
    tick = sample.get("physics_tick")
    if tick is None or "value" not in sample:
        return reject("unobserved")
    result.update(physics_tick=tick, property=sample["property"])
    prerequisites = basis.get("requires", [])
    # A steering hint is geometry, even when wrapped in a conditional wait.
    if any(rows[i].get("property") in GEOMETRY
           for i in [index, *(p["sample"] for p in prerequisites)]):
        return reject("diagnostic_geometry")
    if not rule:
        return reject("no_public_basis")
    steps = normalize_steps(spec["args"].get("steps", []))
    if any("call" in step for step in steps):
        return reject("assisted_setup")
    action = basis.get("action")
    if not action or action not in _actions(data, tick):
        return reject("required_input_missing")

    start = None
    for prerequisite in prerequisites:
        i = prerequisite["sample"]
        if not 0 <= i < index:
            return reject("invalid_prerequisite")
        point = rows[i]
        if "value" not in point or point.get("physics_tick") is None:
            return reject("unobserved_prerequisite")
        if point["physics_tick"] > tick or evidence.replay_match(point["value"], prerequisite["expect"]) is not True:
            return reject("prerequisite_not_reached")
        if start is None:
            start = point
    duration = minimum_seconds(rule)
    if duration:
        # No invented nominal frame rate. Start at a witnessed event when supplied.
        hz = data.get("replay_timing", {}).get("ticks_per_second") or data.get("survey_targets", {}).get("ticks_per_second")
        if "game_seconds" in sample and (start is None or "game_seconds" in start):
            elapsed = sample["game_seconds"] - (start["game_seconds"] if start else 0)
        elif hz:
            elapsed = (tick - (start["physics_tick"] if start else 0)) / hz
        else:
            return reject("unknown_clock")
        result.update(required_seconds=duration, elapsed_seconds=round(elapsed, 6))
        if elapsed + 1e-6 < duration:
            return reject("too_early")
        if start is None:
            return reject("missing_clock_origin")
        def signal(row):
            field = row["property"]
            return row.get("node"), field[6:-1] if field.startswith("until(") and field.endswith(")") else field

        if signal(start)[1] in ("@game_seconds", "@physics_tick"):
            return reject("clock_without_state")
        if signal(start) == signal(sample):
            return reject("dependent_clock_origin")
        if _requires_hold(rule, action) and not _held_for_interval(data, action, start, sample, duration, hz):
            return reject("hold_not_witnessed")
    expected = spec["expect"]
    if sample["property"].startswith("until(") and "until" in steps[sample["step"]]:
        # The Boolean reports a model-proposed condition. Validate the inner
        # predicate so an invented number cannot acquire veto power via until.
        if expected is not True:
            return reject("unsupported_expectation")
        condition = steps[sample["step"]]["until"]
        sample = {**sample, "property": condition["observe"]}
        expected = condition["expect"]
    if not _literal_link(rule, sample, expected):
        return reject("unsupported_expectation")
    return {**result, "authority": "behavior", "reason": "observed_at_checkpoint"}


def validate_basis(basis, index):
    if not isinstance(basis, dict) or basis.keys() - {"line", "action", "requires"}:
        raise ValueError("Use basis with line, action and optional requires.")
    if (type(basis.get("line")) is not int or basis["line"] < 1
            or not isinstance(basis.get("action"), str) or not basis["action"].strip()):
        raise ValueError("Cite a public line number and a recorded input action.")
    requires = basis.get("requires", [])
    if not isinstance(requires, list) or len(requires) > 8:
        raise ValueError("Use up to eight measured prerequisites.")
    for condition in requires:
        if (not isinstance(condition, dict) or set(condition) != {"sample", "expect"}
                or type(condition["sample"]) is not int or not 0 <= condition["sample"] < index
                or not (evidence._scalar(condition["expect"]) or evidence._interval(condition["expect"]))):
            raise ValueError("A prerequisite must bind an earlier sample and typed expectation.")


def check_state(authority, row):
    """A proved check may still be unmeasured in a later revision."""
    if row["matched"] is None:
        return "unobserved"
    if authority == "diagnostic":
        return "diagnostic"
    return "satisfied" if row["matched"] else "violated"
