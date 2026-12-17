"""Run-local, observational hypotheses for planning. No check or acceptance authority."""

from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass

from .evidence import _number, _scalar, replay_match


def _facts(state):
    # Durations, run identities and diagnostic geometry cannot unlock a skill.
    ignored = {"@physics_tick", "@game_seconds", "@steer_gap", "until(@steer_gap)", "@scene_epoch"}
    return {k: v for k, v in state.items() if k.rsplit(":", 1)[-1] not in ignored
            and (":" in k or not k.startswith("@") or k in ("@scene", "@paused", "@history"))}


def _value(v):
    # False, 0 and "0" are different readings. Integral and real numbers compare numerically.
    return ("number" if _number(v) else type(v).__name__, v)


def _scope(state):
    return (_value(state["@scene"]), state.get("@history")) if "@scene" in state else None


@dataclass(frozen=True)
class _Observation:
    event: int
    before: dict
    after: dict
    measured: dict
    changes: dict

    @classmethod
    def make(cls, event, before, after):
        before, after = _facts(before), _facts(after)
        # The same path can address a different object after a scene change.
        keys = before.keys() & after.keys()
        if _scope(before) != _scope(after):
            keys = {k for k in keys if k == "@scene" or k.startswith("@autoload/")}
        measured = {k: after[k] for k in sorted(keys)}
        changes = {k: v for k, v in measured.items() if _value(before[k]) != _value(v)}
        return cls(event, before, after, measured, changes)


def _contrasts(rows):
    """Infer necessary conditions only from single-factor contrasts on the same outcome."""
    claims = {}
    for positive in rows:
        if not positive.changes:
            continue
        candidates = set(positive.changes)
        pairs = []
        for other in rows:
            if other.before.keys() != positive.before.keys() or _scope(other.before) != _scope(positive.before):
                continue
            differences = [k for k, v in positive.before.items() if _value(v) != _value(other.before[k])]
            if not differences:
                # Repeated identical contexts that disagree could hide a latent condition.
                candidates.difference_update({k for k, v in positive.changes.items()
                                              if k in other.measured and _value(other.measured[k]) != _value(v)})
            elif len(differences) == 1:
                pairs.append((differences[0], other))
        for key, negative in pairs:
            # A different branch of the skill can be useful too. Do not make
            # a condition global when a real effect was seen without it.
            expected = positive.before[key]
            if any(r.changes and key in r.before and _value(r.before[key]) != _value(expected) for r in rows):
                continue
            for outcome in sorted(candidates):
                if outcome == key or outcome not in negative.measured or outcome in negative.changes:
                    continue
                claim = claims.setdefault(key, {"value": expected, "contrasts": []})
                claim["contrasts"].append({"field": outcome, "changed_event": positive.event,
                                           "unchanged_event": negative.event})
    return claims


def _deltas(rows):
    """A constant displacement needs two different origins in independent replays."""
    evidence = defaultdict(list)
    for row in rows:
        for key, end in row.measured.items():
            start = row.before[key]
            if _number(start) and _number(end):
                evidence[key].append((row.event, start, end - start))
    return {k: (points[0][2], {p[0] for p in points}) for k, points in evidence.items()
            if len({p[0] for p in points}) > 1 and len({p[1] for p in points}) > 1
            and len({p[2] for p in points}) == 1 and points[0][2] and _number(points[0][2])}


def _forecasts(state, rows):
    """Vote only on fields measured on both sides. Keep tied results unresolved."""
    by_field = defaultdict(list)
    deltas = _deltas(rows)
    for index, row in enumerate(rows):
        overlap = state.keys() & row.before.keys()
        same = {k for k in overlap if _value(state[k]) == _value(row.before[k])}
        scale = max(len(state), len(row.before))
        for k, observed in row.measured.items():
            if k not in overlap:
                continue
            if k in same:
                value, similarity = observed, len(same) / scale
            elif k in deltas and _number(state[k]) and _number(row.before[k]) and _number(observed):
                value = state[k] + deltas[k][0]
                if not _number(value):
                    continue
                similarity = (len(same) + .5) / scale
            else:
                continue
            by_field[k].append((similarity, index, row.event, value))

    for key, candidates in by_field.items():
        similarity = max(c[0] for c in candidates)
        nearest = [c for c in candidates if c[0] == similarity]
        # Multiple samples in one replay share one vote.
        events = Counter(c[2] for c in nearest)
        votes = Counter()
        for _, _, event, outcome in nearest:
            votes[_value(outcome)] += 1 / events[event]
        winner, mass = votes.most_common(1)[0]
        share = min(1., mass / len(events))
        witnesses = {i for _, i, _, v in nearest if _value(v) == winner}
        confidence = similarity * max(0.0, 2*share - 1) * len(events) / (len(events) + 1)
        sources = set(events)
        if key in deltas and any(_value(rows[i].before[key]) != _value(state[key]) for i in witnesses):
            sources.update(deltas[key][1])
        yield key, winner[1], witnesses, sources, confidence, 1 - share


class Dynamics:
    """Create one instance per task and source revision. All inference is read-only."""

    def __init__(self, *, effects=True, prediction=True):
        self.effects = effects
        self.prediction = prediction
        self._rows = defaultdict(list)
        self._seen = set()
        self._claims = {}

    def observe(self, before, action, after, event):
        if not (self.effects or self.prediction):
            return
        if not all(_scalar(value) for state in (before, after) for value in state.values()):
            raise ValueError("Dynamics requires finite JSON scalars.")
        row = _Observation.make(event, before, after)
        signature = (event, action, *(frozenset((k, _value(v)) for k, v in s.items())
                                      for s in (row.before, row.after)))
        if not row.measured or signature in self._seen:
            return
        self._seen.add(signature)
        self._rows[action].append(row)
        self._claims.pop(action, None)

    def _conditions(self, action):
        if not self.effects:
            return {}
        if action not in self._claims:
            self._claims[action] = _contrasts(self._rows.get(action, ()))
        return self._claims[action]

    def prerequisites(self, action, *, scope=None):
        if scope is not None and self.effects:
            rows = [r for r in self._rows.get(action, ()) if _scope(r.before) == _scope(scope)]
            return {k: c["value"] for k, c in _contrasts(rows).items()}
        return {k: c["value"] for k, c in self._conditions(action).items()}

    def producers(self, goal, *, scope=None):
        """Prefer the most goal fields achieved together, then independent observations."""
        if not self.effects:
            return []
        ranked = []
        for action, rows in self._rows.items():
            hits = {}
            for row in rows:
                if scope is not None and _scope(row.before) != _scope(scope):
                    continue
                n = sum(k in goal and replay_match(v, goal[k]) is True
                        and replay_match(row.before[k], goal[k]) is not True for k, v in row.changes.items())
                if n:
                    hits[row.event] = max(n, hits.get(row.event, 0))
            if hits:
                ranked.append((-max(hits.values()), -len(hits), action))
        return [action for _, _, action in sorted(ranked)]

    def predecessors(self, state, signal, expected):
        """Invert a stable measured change to propose one earlier reading.

        Work only inside the same scene and direction of progress. The forward
        model must independently support each rollout before it can be used.
        """
        if not self.effects or not self.prediction or not _number(state.get(signal)):
            return
        origin = state[signal]
        if isinstance(expected, dict):
            if replay_match(origin, expected) is not False:
                return
            expected = expected.get("min") if origin < expected.get("min", origin) else expected.get("max")
        if not _number(expected):
            return
        for action, samples in self._rows.items():
            rows = [r for r in samples if _scope(r.before) == _scope(state) == _scope(r.after)]
            shift = _deltas(rows).get(signal)
            if not shift:
                continue
            delta, events = shift
            prior = expected - delta
            if (not _number(prior) or (expected-origin)*delta <= 0 or (prior-origin)*delta < 0
                    or signal in self.prerequisites(action, scope=state)):
                continue
            yield action, prior, sorted(events)

    def predict(self, state, action):
        source = _facts(state)
        rows = [r for r in self._rows.get(action, ()) if _scope(r.before) == _scope(source)]
        claims = self._conditions(action)
        if len(rows) != len(self._rows.get(action, ())):
            claims = _contrasts(rows) if self.effects else {}
        requires = {k: c["value"] for k, c in claims.items()}
        missing = sorted(requires.keys() - source.keys())
        blocked = any(k in source and _value(source[k]) != _value(v) for k, v in requires.items())
        result = dict(action=action, state=dict(state), effects={}, requires=requires, blocked=blocked,
                      unknown_requires=missing, confidence=0., uncertainty=1., disagreement=0.,
                      support=0, evidence=[], requirement_evidence=sorted({
                          p[k] for c in claims.values() for p in c["contrasts"]
                          for k in ("changed_event", "unchanged_event")}))
        if not self.prediction or not rows:
            return result
        forecasts = list(_forecasts(source, rows))
        varying = {k for r in rows for k in r.changes}
        # A static scene name cannot certify an unobserved gameplay outcome.
        relevant = [f for f in forecasts if f[0] in varying or not varying and f[0] not in ("@scene","@history")]
        if not relevant:
            return result
        events = set().union(*(f[3] for f in relevant))
        confidence = min(f[4] for f in relevant)
        changes = {}
        joint = set(range(len(rows)))
        for key, value, witnesses, _, certainty, _ in relevant:
            if certainty > 1e-12:
                joint &= witnesses
                if _value(value) != _value(source[key]):
                    changes[key] = value
        # Do not splice disjoint outcomes into an invented joint transition.
        if not joint or missing or (blocked and changes):
            changes = {}
            confidence = 0.
        successor = dict(state)
        if "@scene" in changes:
            successor = {k: v for k, v in state.items() if k.startswith("@autoload/")}
            histories = {r.after.get("@history") for r in rows if r.after.get("@scene") == changes["@scene"]}
            if len(histories) == 1 and None not in histories:
                successor["@history"] = histories.pop()
        successor.update(changes)
        result.update(state=successor, effects=changes, confidence=confidence, uncertainty=1 - confidence,
                      support=len(events), evidence=sorted(events), disagreement=max(f[5] for f in relevant))
        return result

    def observation_window(self, state, action, contrast):
        """Plan a shorter measurement if the forecast loses a local signal at a boundary."""
        if not self.effects or not self.prediction or contrast.get("status") != "observed":
            return
        forecast = self.predict(state, action)
        if (forecast["blocked"] or not forecast["confidence"] or "@scene" not in forecast["effects"]
                or contrast["active"] not in forecast["evidence"]):
            return
        options = []
        for key, difference in contrast["first_changes"].items():
            point = difference["active"]
            if not point or key not in state or key in forecast["state"]:
                continue
            tick = point["physics_tick"]
            if contrast["input_tick"] < tick < difference["through_tick"]:
                options.append((tick, key))
        if options:
            tick, key = min(options)
            return dict(signal=key, frames=tick-contrast["input_tick"]+1,
                        forecast_scene=forecast["effects"]["@scene"], confidence=forecast["confidence"],
                        evidence=[contrast["active"], contrast["control"]])

    def rollout(self, state, actions):
        path, confidence = [], 1.
        for action in actions:
            step = self.predict(state, action)
            confidence *= 0. if step["blocked"] else step["confidence"]
            step["path_confidence"] = confidence
            path.append(step)
            state = step["state"]
        return path

    def export(self):
        """Report witnessed transitions and the paired events behind each hypothesis."""
        report = {"effects": self.effects, "prediction": self.prediction, "observations": []}
        for action, rows in self._rows.items():
            report["observations"].extend(dict(event=r.event, action=action, before=dict(r.before),
                                               after=dict(r.after)) for r in rows)
        if self.effects:
            report["prerequisites"] = {a: deepcopy(self._conditions(a)) for a in self._rows if self._conditions(a)}
            report["effects_by_event"] = [dict(event=r.event, action=a, changes=dict(r.changes))
                                          for a, rows in self._rows.items() for r in rows if r.changes]
        return report
