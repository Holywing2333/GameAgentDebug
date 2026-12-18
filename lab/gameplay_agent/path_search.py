"""Bounded search over observations and forward predictions within one launch scope.

An edge is evidence for a possible control, never a checkpoint to restore. Even
fully observed paths may combine different replays and must be executed afresh.
"""

from collections import defaultdict
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count
import math

from .evidence import _signature, replay_match


def _key(state):
    # JSON keeps false distinct from 0. Engine numeric 1 and 1.0 are comparable.
    return _signature({k: int(v) if type(v) is float and v.is_integer() else v for k, v in state.items()})


def _matches(state, goal):
    return all(k in state and replay_match(state[k], value) is True for k, value in goal.items())


def _regress(goal, actions, model, depth, *, scope=None, candidates=()):
    """Walk learned effect -> producer -> requirement links backwards, including alternatives."""
    visited, result = set(), []

    def visit(needs, left):
        for key, value in needs.items():
            target = {key: value}
            marker = _signature(target)
            if not left or marker in visited or len(visited) >= 64:
                continue
            visited.add(marker)
            measured = set(model.producers(target, scope=scope))
            # A writer tells us where to experiment, never what the result should be.
            hints = [r for r in candidates if r["signal"] == key and r["action"] not in measured
                     and r.get("destination", value) == value]
            for action in actions:
                if action in measured:
                    requires = model.prerequisites(action, scope=scope)
                    visit(requires, left - 1)
                    result.append(dict(action=action, requires=requires, goal=target, basis="measured"))
            if not measured and scope is not None:
                for action, value_before, events in model.predecessors(scope, key, value):
                    if action not in actions:
                        continue
                    requires = {**model.prerequisites(action, scope=scope), key: value_before}
                    visit(requires, left - 1)
                    result.append(dict(action=action, requires=requires, goal=target,
                                       basis="delta_hypothesis", observations=events))
            for item in hints:
                if item["action"] is None or item["action"] in actions:
                    visit(item["requires"], left - 1)
                    result.append(dict(action=item["action"], requires=item["requires"], goal=target,
                                       basis=item.get("basis", "writer_hypothesis"),
                                       **({"line": item["line"]} if "line" in item else {}),
                                       **({"control_line": item["control_line"]} if "control_line" in item else {}),
                                       source_events=item["source_events"]))

    visit(goal, depth)
    return result


@dataclass(frozen=True)
class _Path:
    state: dict
    steps: tuple = ()
    cost: float = 0.0
    forecast: bool = False

    def extend(self, action, step):
        return _Path(step["state"], (*self.steps, {**step, "action": action}),
                     self.cost + step["cost"], self.forecast or step["kind"] != "observed")

    def report(self, reason, subgoals, expanded):
        events = dict.fromkeys(e for step in self.steps if step["kind"] == "observed"
                               for e in step["evidence"])
        sources = [set(s["evidence"]) for s in self.steps if s["kind"] == "observed"]
        composed = bool(sources and not set.intersection(*sources))
        return dict(actions=[s["action"] for s in self.steps], reason=reason,
                    predicted=list(self.steps), states=[s["state"] for s in self.steps],
                    subgoals=subgoals, provenance=list(events), expanded=expanded, cost=self.cost,
                    composed=composed)


class PathSearch:
    """A caller supplies the allowed skills and owns all real control dispatches."""

    MAX_EXPANSIONS = 256

    def __init__(self, *, memory=True, planner=True, search=True):
        self.memory, self.planner = memory, planner
        self.search = search
        self.states = {}
        # (source, skill) -> destination -> {observation id: execution cost}
        self.edges = defaultdict(lambda: defaultdict(dict))
        self.tried = defaultdict(set)
        self.failures = {}

    def observe(self, before, action, after, event, cost=1.0):
        """Only actual readbacks enter this graph. A no-op is a measured outcome."""
        if not math.isfinite(cost) or cost <= 0:
            raise ValueError("Control cost must be positive and finite.")
        source = _key(before)
        self.tried[source].add(action)
        self.failures.pop((source, action), None)
        if self.memory:
            target = _key(after)
            self.states[source], self.states[target] = dict(before), dict(after)
            self.edges[source, action][target][event] = cost

    def failed(self, state, action, event):
        """A missing read is an execution exclusion, not evidence of a self-loop."""
        source = _key(state)
        self.tried[source].add(action)
        self.failures[source, action] = event

    def _observed(self, outcomes):
        # Charge the mean dispatch cost divided by the chance of this outcome.
        # Failed alternatives, including unchanged states, count in the denominator.
        attempts = sum(len(events) for events in outcomes.values())
        spent = sum(sum(events.values()) for events in outcomes.values())
        for target, events in outcomes.items():
            probability = len(events) / attempts
            yield dict(kind="observed", state=dict(self.states[target]), evidence=list(events),
                       support=len(events), confidence=probability, uncertainty=1 - probability,
                       cost=spent / len(events))

    @staticmethod
    def _forecast(state, action, model):
        row = model.predict(state, action) if model else {}
        confidence = row.get("confidence", 0)
        if confidence > 0 and row.get("support") and not row.get("blocked"):
            return {**row, "kind": "forecast", "cost": 1 / confidence}
        return {**row, "kind": "probe", "state": None, "confidence": 0, "cost": 1.0,
                "support": row.get("support", 0), "uncertainty": row.get("uncertainty", 1)}

    def untried(self, state, actions):
        tried = self.tried.get(_key(state), ())
        return [action for action in actions if action not in tried]

    def _frontier(self, path, action, step, goal, subgoals, advice, duration_variants, proposed):
        """Prefer ready producers, then under-explored states reached by real progress."""
        state = path.state
        relevant = [g for g in subgoals if g["action"] == action and not _matches(state, g["goal"])]
        ready = max((2 if g["basis"] in ("measured", "delta_hypothesis") else 1
                     for g in relevant if _matches(state, g["requires"])), default=int(action == proposed))
        attained = sum(_matches(state, {k: v}) for k, v in goal.items())
        progress = sum(_matches(state, g["goal"]) for g in subgoals)
        novelty = 1 / (1 + len(self.tried.get(_key(state), ())))
        # A hint is useful for cold starts, but repeatedly activating the same
        # skill should not starve other actions in newly discovered states.
        uses = sum(action in tried for tried in self.tried.values())
        gain = (1 + step["uncertainty"]) / (1 + uses)
        # Before exploring duration variants, try the inexpensive control
        # in this state. A no-op in a different state may now be enabled.
        variant = action in duration_variants and not advice.get(action)
        return (not step.get("blocked"), attained, not path.forecast, ready, progress,
                not variant, novelty + advice.get(action, 0), gain, -path.cost)

    def choose(self, start, goal, actions, model, advice, *, max_depth=6, duration_variants=(),
               contextual_controls=None, inverse=True, candidates=(), proposed=None):
        """Search real edges first, then supported forecasts. An unknown ends a probe.

        Keep a cost/depth frontier per state: a slightly more expensive short
        prefix can still leave enough actions to reach the goal within the cap.
        """
        actions = list(dict.fromkeys(actions))
        depth = max_depth if self.planner else min(1, max_depth)
        # A one-step calibration can still depend on a multi-stage goal.
        subgoals = (_regress(goal, actions, model, 6, scope=start, candidates=candidates)
                    if goal and model and self.planner and inverse else [])
        serial = count()
        queue = [(False, 0.0, next(serial), _Path(start))]
        reached = defaultdict(list)
        best, candidate = (), None
        expanded = 0
        while queue and expanded < self.MAX_EXPANSIONS:
            forecast, cost, _, path = heappop(queue)
            state = path.state
            if goal and _matches(state, goal):
                reason = "predicted_path" if forecast else "observed_path"
                return path.report(reason if self.planner else "single_step", subgoals, expanded)
            source = _key(state)
            size = len(path.steps)
            previous = reached[source, forecast]
            if size >= depth or any(d <= size and c <= cost for d, c in previous):
                continue
            previous.append((size, cost))
            expanded += 1
            # A guarded write can become enabled partway through a candidate path.
            hints = advice(state) if callable(advice) else advice
            allowed = actions
            if contextual_controls:
                allowed = dict.fromkeys([*actions, *contextual_controls(state)])
            for action in allowed:
                pair = source, action
                if pair in self.failures:
                    continue
                outcomes = self.edges.get(pair) if self.search else None
                if outcomes:
                    steps = self._observed(outcomes)
                else:
                    step = self._forecast(state, action, model)
                    active = subgoals if all(state.get(k) == start.get(k) for k in ("@scene", "@history")) else ()
                    writers = [r for r in active if r["action"] == action and r["basis"] == "writer_hypothesis"]
                    if writers and not any(_matches(state, r["requires"]) for r in writers):
                        # Never extend an imagined path through an untested source guard.
                        # Keep the input available for a real contrast.
                        step = {**step, "state": None, "kind": "probe", "confidence": 0.}
                    if action not in self.tried.get(source, ()):
                        rank = self._frontier(path, action, step, goal, active, hints, duration_variants, proposed)
                        if rank > best:
                            best, candidate = rank, path.extend(action, step)
                    steps = (step,)
                for step in steps:
                    if step["state"] is None or _key(step["state"]) == source:
                        continue
                    successor = path.extend(action, step)
                    heappush(queue, (successor.forecast, successor.cost, next(serial), successor))
        if candidate:
            return candidate.report("probe" if self.planner else "single_step", subgoals, expanded)

    def export(self):
        ids = {key: i for i, key in enumerate(self.states)}
        edges = []
        for (source, action), outcomes in self.edges.items():
            for step in self._observed(outcomes):
                target = ids[_key(step.pop("state"))]
                edges.append(dict(source=ids[source], target=target, action=action, **step))
        return dict(memory=self.memory, planner=self.planner, search=self.search, states=list(self.states.values()),
                    edges=edges, failures=[dict(source=ids.get(s), action=a, event=e)
                                           for (s, a), e in self.failures.items()])
