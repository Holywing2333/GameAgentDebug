"""Propose one diagnostic 2D approach from public instructions and native motion."""

import json
import math
import re

from .evidence import _number
from .replay import MAX_STEP_FRAMES, normalize_steps


def _directions(actions):
    families = {}
    for action in actions:
        match = re.fullmatch(r"(.*?)(left|right|up|down)", action, re.I)
        if match:
            families.setdefault(match[1], {})[match[2].lower()] = action
    for group in families.values():
        if len(group) == 4:
            yield [group[k] for k in ("left", "right", "up", "down")]


def _point(value):
    if isinstance(value, str):
        try:
            value = list(map(float, value.strip("()").split(",")))
        except ValueError:
            return
    if isinstance(value, list) and len(value) == 2 and all(_number(v) for v in value):
        return value


def _motion(data, axes):
    body = data.get("body_motion", {})
    if body.get("before_epoch") != body.get("after_epoch"):
        return
    events = data.get("input_events", ())
    if len(events) != 1 or len(events[0]["actions"]) != 1:
        return
    key = events[0]["actions"][0]
    if key not in axes:
        return
    index = axes.index(key)
    axis, sign = index // 2, 1 if index % 2 else -1
    moving = []
    for node, origin in body.get("before", {}).items():
        start = _point(origin.get("position"))
        end = _point(body.get("after", {}).get(node, {}).get("position"))
        if start and end:
            travel = (end[axis] - start[axis]) * sign
            if travel > abs(end[1-axis] - start[1-axis]):
                moving.append((node, start, travel))
    if len(moving) == 1:
        return moving[0]


def _mentions(contract, path):
    # Require a movement verb with a named destination in the same clause.
    leaf = re.sub(r"([a-z])([A-Z])", r"\1 \2", path.rsplit("/", 1)[-1])
    terms = re.findall(r"[^\W\d_]+", leaf.lower())
    verbs = r"\b(?:enter|reach|approach|visit|touch|cross|follow|go to|walk to|move to|travel to|head to|navigate to|stand on)\b"
    for term in terms:
        if len(term) < 3:
            continue
        pattern = re.compile(verbs + r"(?:[\s-]+\w+){0,3}[\s-]+" + re.escape(term) + r"\b", re.I)
        for i, line in enumerate(contract.lines, 1):
            if i in contract.controls:
                continue
            if match := pattern.search(line):
                clause = re.split(r"[,.;|!?]", line[:match.start()])[-1]
                if not re.search(r"\b(?:never|not|avoid|don't|without|cannot|can't)\b", clause, re.I):
                    yield i, match.start()


def _destination(contract, landmarks, actor, start):
    targets = []
    for mark in landmarks:
        node = mark["node"]
        point = _point(mark.get("world_position"))
        if not point or node in (".", actor) or mark.get("visible") is False:
            continue
        distance = math.dist(start, point)
        if not distance or not math.isfinite(distance):
            continue
        for line, index in _mentions(contract, node):
            targets.append((line, index, distance, node))
    return min(targets, default=None)


def calibration_keys(contract, controls, landmarks):
    """A directional motion sample needs a single dispatch to identify its axis."""
    axes = {key for group in _directions(controls) for key in group}
    if axes and any(_point(m.get("world_position")) and any(_mentions(contract, m["node"]))
                    for m in landmarks):
        return axes
    return set()


def propose(contract, context, readbacks):
    """Never mix different projects, scene launches or assisted setup into this plan."""
    controls = contract.documented_actions(context.get("declared_input_actions", []))
    families = list(_directions(controls))
    if not families:
        return
    surveys = {}
    for row in readbacks:
        args = row.spec["args"]
        scope = (args.get("project", "."), args.get("scene"))
        if not scope[1] or any("call" in s for s in normalize_steps(args["steps"])):
            continue
        data = json.loads(row.output)
        if data.get("scene_landmarks"):
            surveys[scope] = row.event, data["scene_landmarks"]
        if not row.input_samples or row.calibration or scope not in surveys:
            continue
        survey, landmarks = surveys[scope]
        for axes in families:
            if not set(axes) <= set(data.get("input_actions", ())):
                continue
            motion = _motion(data, axes)
            if not motion:
                continue
            actor, start, travel = motion
            if not any(m["node"] == actor and m.get("visible", True) for m in landmarks):
                continue
            target = _destination(contract, landmarks, actor, start)
            if not target:
                continue
            line, _, distance, node = target
            ticks = data.get("replay_timing", {}).get("physics_ticks", 0)
            if not ticks or not math.isfinite(travel) or not math.isfinite(distance / travel):
                continue
            # A heuristic probe, capped by the normal per-step budget. Never a task threshold.
            frames = math.ceil(min(MAX_STEP_FRAMES, 2 * ticks * distance / travel))
            tolerance = min(distance / 4, max(1, travel / ticks))
            policy = dict(actor=actor, target=node, x=axes[:2], y=axes[2:], tolerance=tolerance)
            steps = [{"steer": policy, "frames": frames}, {"wait": 2}]
            milestone = {"observe": "@steer_gap", "expect": {"max": tolerance}, "options": [steps]}
            route = {"line": line, "goal": "approach", "milestones": {"approach": milestone}}
            launch = {k: args[k] for k in ("project", "scene") if k in args}
            return {"action": {"tool": row.spec["tool"], "args": {**launch, "route": route}},
                    "survey": survey, "motion": row.event, "line": line, "steps": steps}
