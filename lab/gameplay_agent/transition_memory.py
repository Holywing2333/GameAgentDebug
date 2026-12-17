"""Run-local state transitions witnessed by player input in one native replay.

This graph indexes observations for planning. It neither splices visits into
paths nor grants a measured state authority over a check.
"""

from collections import Counter, defaultdict
from copy import deepcopy
from hashlib import sha256
from itertools import groupby
import json

from .evidence import replay_match
from .replay import normalize_steps
from .transition_model import TransitionModel


def _id(*parts):
    # JSON distinguishes false, 0 and "0". IDs never depend on process hash seeds.
    encoded = json.dumps(parts, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(encoded.encode()).hexdigest()[:24]


def _stream(data):
    """Legacy adapters witness presses only. Never infer releases from the plan."""
    presses = data["input_events"]
    if "action_stream" not in data:
        return [dict(row, pressed=True) for row in presses]
    stream = data["action_stream"]
    # Negative steps restore an existing hold after a scene change.
    witnessed = [(row["step"], row["physics_tick"], row["actions"]) for row in stream
                 if row["pressed"] and row["step"] >= 0]
    if witnessed != [(row["step"], row["physics_tick"], row["actions"]) for row in presses]:
        return None
    return stream


def _facts(rows):
    # The passage of time is recorded on the edge, not a novel gameplay state.
    return [{key: row[key] for key in ("node", "property", "value", "observed", "hit_node")
             if key in row} for row in rows if row["property"] not in ("@physics_tick", "@game_seconds")]


def _trajectory(readback, revision):
    """Project one already adapter-aligned Readback without access to previous runs."""
    if readback.calibration or not readback.input_samples:
        return None
    args = readback.spec["args"]
    steps = normalize_steps(args["steps"])
    data = json.loads(readback.output)
    if (args.get("preflight") or any("call" in step for step in steps)
            or not data.get("input_events")):
        return None
    stream = _stream(data)
    if not stream:
        return None
    scope = dict(revision=revision, tool=readback.spec["tool"],
                 project=data.get("resolved_project", args.get("project", ".")),
                 launch=data.get("resolved_scene", args.get("scene")),
                 hz=data.get("replay_timing", {}).get("ticks_per_second"))
    initial = next(iter(readback.samples.values()))
    if initial["phase"] < 0:
        scope["initial_scene"] = initial.get("scene", scope["launch"])
        scope["initial_epoch"] = initial.get("scene_epoch", 0)
    states, edges, prefixes = {}, [], {}
    source = _id(scope, "launch")
    states[source] = {**scope, "kind": "launch"}
    held = set() if "action_stream" in data else None
    start_tick = cursor = 0
    last_step = -1
    path = source

    def checkpoint(item):
        row = item[1]
        return row["phase"], row["physics_tick"], row.get("scene", scope["launch"]), row.get("scene_epoch", 0)

    # Several consecutive property reads can sample the same physics instant.
    # Keep a single edge for that phase and a precise prefix per observation step.
    for (_, tick, scene, epoch), group in groupby(readback.samples.items(), checkpoint):
        points = dict(group)
        if type(tick) is not int or tick < start_tick:
            return None
        end = max(row["step"] for row in points.values())
        actions = []
        while cursor < len(stream):
            action = stream[cursor]
            if action["step"] > end or action["step"] < 0 and action["physics_tick"] > tick:
                break
            if not start_tick <= action["physics_tick"] <= tick:
                return None
            if held is not None:
                update = held.update if action["pressed"] else held.difference_update
                update(action["actions"])
            actions.append(action)
            cursor += 1
        skipped = [row["step"] for row in data.get("skipped_steps", ()) if last_step < row["step"] <= end]
        first = next(iter(points.values()))
        base = {**scope, "scene": scene, "epoch": epoch, "paused": first.get("paused"),
                "held": sorted(held) if held is not None else None}
        state = dict(base, facts=_facts(points.values()))
        target = _id(state)
        states[target] = state
        aligned = sorted(readback.input_samples.intersection(points))
        path = _id(path, actions, skipped, tick, base)
        if aligned:
            request = _id(steps[last_step+1:end+1])
            missed = [i for i in aligned if "until" in steps[points[i]["step"]] and points[i]["value"] is False]
            edges.append(dict(observation_id=readback.event, source=source, target=target, request=request,
                              samples=aligned, steps=[last_step+1, end], ticks=[start_tick, tick],
                              stream=actions, skipped_steps=skipped, unmet_until=missed))
            for i in aligned:
                stop = points[i]["step"] + 1
                result = _id(path, _facts(row for row in points.values() if row["step"] < stop))
                prefixes[i] = (stop, _id(scope, steps[:stop]), result)
        path = _id(path, target)
        source, start_tick, last_step = target, tick, end

    if edges:
        spec = {"tool": scope["tool"], "args": {**args, "steps": steps}}
        status = {"skipped_steps": len(data.get("skipped_steps", ()))}
        for reading in data["observations"]:
            step = steps[reading["step"]]
            if "proceed_if" in step and ("value" not in reading or
                    replay_match(reading["value"], step["proceed_if"]) is not True):
                status["blocked_at"] = reading["step"]
                break
        return states, edges, prefixes, spec, status


class TransitionMemory:
    """Independent switches for exact trajectory reuse and predictive ranking."""

    def __init__(self, *, graph=True, prediction=True):
        self.graph = graph
        self.prediction = prediction
        self._reset(0)

    def _reset(self, revision):
        self.revision = revision
        self.model = TransitionModel() if self.prediction else None
        self._states = {}
        self._edges = []
        self._specs = {}
        self._prefixes = {}
        self._outcomes = defaultdict(Counter)
        self._events = {}

    def observe(self, readback, revision=0):
        """Safe to index the same event twice. A write or rollback starts afresh."""
        if self.revision != revision:
            self._reset(revision)
        event = readback.event
        if not (self.graph or self.model) or event in self._events:
            return {}
        trajectory = _trajectory(readback, revision)
        if not trajectory:
            return {}
        states, edges, prefixes, spec, status = trajectory
        result = {"observation_id": event}
        if self.graph:
            self._states.update(states)
            self._edges.extend(edges)
            self._specs[event] = deepcopy(spec)
            self._prefixes[event] = prefixes
            # Multiple simultaneous fields in one read are one attempt.
            for _, script, outcome in set(prefixes.values()):
                self._outcomes[script][outcome] += 1
            result.update(**status, transitions=len(edges), last_sample=max(prefixes),
                          unmet_until=sum(len(row["unmet_until"]) for row in edges))
        if self.model:
            self.model.observe(event, edges)
            peak = max(self.model.forecasts[event], key=lambda row: row["excess"])
            result["excess"] = round(peak["excess"], 4)
            if peak["excess"]:
                result["unexpected_sample"] = peak["samples"][0]
        self._events[event] = result
        return self._summary(event)

    def prefix(self, event, sample=None):
        """One replay request from launch through an aligned sample, never a suffix."""
        entries = self._prefixes.get(event)
        if not entries or sample is not None and sample not in entries:
            return None
        stop, _, _ = entries[max(entries) if sample is None else sample]
        spec = self._specs[event]
        return deepcopy({"tool": spec["tool"], "args": {**spec["args"], "steps": spec["args"]["steps"][:stop]}})

    def _counts(self, event, sample=None):
        entries = self._prefixes.get(event)
        if not entries or sample is not None and sample not in entries:
            return 0, 0
        _, script, outcome = entries[max(entries) if sample is None else sample]
        counts = self._outcomes[script]
        return counts[outcome], counts.total()

    def reliability(self, event, sample=None):
        """Discount singletons. A repeatable unmet condition is still repeatable."""
        matching, attempts = self._counts(event, sample)
        return matching / (attempts + 1)

    def priorities(self):
        return self.model.priorities() if self.model else {}

    def _summary(self, event):
        row = self._events[event].copy()
        if self.graph:
            row["matching"], row["attempts"] = self._counts(event)
        return row

    def brief(self):
        if not self._events:
            return {}
        report = dict(revision=self.revision, replays=len(self._events),
                      recent=[self._summary(event) for event in list(self._events)[-3:]])
        if self.graph:
            report.update(states=len(self._states), transitions=len(self._edges))
        return report

    def export(self):
        """Audit by observation ID and normalized step, not by hypothetical paths."""
        report = dict(schema=1, revision=self.revision, graph=self.graph, prediction=self.prediction)
        if self.graph:
            routes = [{**self._summary(event), "spec": spec} for event, spec in self._specs.items()]
            report.update(states=self._states, edges=self._edges, routes=routes)
        if self.model:
            report["predictions"] = self.model.export()
        return deepcopy(report)
