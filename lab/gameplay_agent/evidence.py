"""Pick read-only observations that separate proposed causes, then repeat frozen checks."""

import json
import math


MAX_CHECKS = 6


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _scalar(value):
    return value is None or type(value) in (bool, str) or _number(value)


def _interval(value):
    return (isinstance(value, dict) and bool(value) and value.keys() <= {"min", "max"}
            and all(_number(bound) for bound in value.values())
            and value.get("min", -math.inf) <= value.get("max", math.inf))


def replay_match(observed, expectation):
    """Match comparable gameplay readings, with optional inclusive numeric bounds."""
    if _number(observed):
        if _interval(expectation):
            return expectation.get("min", -math.inf) <= observed <= expectation.get("max", math.inf)
        if _number(expectation):
            return observed == expectation
    elif _scalar(observed) and type(observed) is type(expectation):
        return observed == expectation
    return None


def _signature(value):
    # Keep JSON false distinct from 0 and from the string "false".
    return json.dumps(value, sort_keys=True, allow_nan=False)


def _read_pointer(text, pointer):
    value = json.loads(text)
    for key in pointer[1:].split("/"):
        key = key.replace("~1", "/").replace("~0", "~")
        if isinstance(value, list):
            if not key.isdecimal():
                raise ValueError("Expected array offset")
            key = int(key)
        value = value[key]
    return value


def _matches(spec, values, ok, output, *, replay=False):
    if not ok:
        return None
    if "select" in spec:
        try:
            value = _read_pointer(output, spec["select"])
            if not _scalar(value):
                return None
            if replay or any(isinstance(expectation, dict) for expectation in values):
                matches = [(expected, replay_match(value, expected)) for expected in values]
                if all(matched is None for _, matched in matches):
                    return None
                return {_signature(expected) for expected, matched in matches if matched is True}
            selected = _signature(value)
        except (ValueError, KeyError, IndexError, TypeError):
            return None
        return {_signature(value) for value in values if _signature(value) == selected}
    # Absence of a literal outside a tool's result window is not a negative observation.
    if "[Output truncated" in output or "[truncated]" in output:
        return None
    return {_signature(value) for value in values if value in output}


def _excerpt(output, values):
    if len(output) <= 1800:
        return output
    for value in values:
        needle = value if isinstance(value, str) else _signature(value)
        pos = output.find(needle)
        if pos >= 0:
            start = max(0, pos - 500)
            return output[start:start+1800]
    return output[:1800]


def _validate_observation_list(items, group):
    if not isinstance(items, list) or len(items) > MAX_CHECKS:
        raise ValueError(f"Provide 0-{MAX_CHECKS} {group}")


def _validate_observations(items, group, hypotheses=None):
    _validate_observation_list(items, group)
    for spec in items:
        if not isinstance(spec, dict) or not isinstance(spec.get("tool"), str) or not isinstance(spec.get("args"), dict):
            raise ValueError(f"Each {group} entry needs tool and args")
        typed = "select" in spec
        if typed and (not isinstance(spec["select"], str) or not spec["select"].startswith("/")):
            raise ValueError("select must be a JSON pointer starting with /")
        if group == "checks":
            if spec.get("purpose") not in ("target", "regression") or "expect" not in spec:
                raise ValueError("Checks require purpose and expect")
            values = [spec["expect"]]
        else:
            predictions = spec.get("predictions")
            if not isinstance(predictions, dict) or set(predictions) != set(hypotheses):
                raise ValueError("Predict one literal for each named hypothesis")
            values = predictions.values()
        if typed and not all(_scalar(v) or (group == "checks" and _interval(v)) for v in values):
            raise ValueError("Typed reads need JSON scalar predictions or expectations, or ordered numeric check bounds")
        if not typed and not all(isinstance(v, str) and v.strip() for v in values):
            raise ValueError("Literal observations require nonempty strings")


def validate_checks(items):
    _validate_observations(items, "checks")


def _hypotheses(plan):
    hypotheses = plan.get("hypotheses")
    if not isinstance(hypotheses, list) or not 1 <= len(hypotheses) <= 6:
        raise ValueError("Provide 1-6 hypotheses")
    if not all(isinstance(h, str) and h.strip() for h in hypotheses) or len(set(hypotheses)) != len(hypotheses):
        raise ValueError("Hypotheses must be distinct names")
    return hypotheses


def validate(plan):
    hypotheses = _hypotheses(plan)
    _validate_observations(plan.get("probes"), "probes", hypotheses)
    validate_checks(plan.get("checks"))


def _usable_observations(specs, group, hypotheses=None):
    _validate_observation_list(specs, group)
    usable, rejected = [], []
    for index, spec in enumerate(specs):
        try:
            _validate_observations([spec], group, hypotheses)
        except ValueError as error:
            rejected.append({"index": index, "reason": str(error)})
        else:
            usable.append(spec)
    return usable, rejected


def prepare_diagnosis(plan, *, last_report_turn=False):
    """Retain valid parts of a model report, discarding invalid checks only on its last turn."""
    hypotheses = _hypotheses(plan)
    checks = plan.get("checks")
    if last_report_turn:
        checks, rejected_checks = _usable_observations(checks, "checks")
    else:
        validate_checks(checks)
        rejected_checks = []
    probes, rejected_probes = _usable_observations(plan.get("probes"), "probes", hypotheses)
    return {**plan, "checks": checks, "probes": probes}, {"checks": rejected_checks, "probes": rejected_probes}


def freeze_checks(developer, proposed):
    """Keep the developer's expected values when an observation is also proposed by the model."""
    def key(spec):
        target = ("select", spec["select"]) if "select" in spec else ("literal", spec["expect"])
        return (spec["tool"], json.dumps(spec["args"], sort_keys=True), target)

    frozen = list(developer)
    observed = {key(spec) for spec in frozen}
    for spec in proposed:
        if len(frozen) == MAX_CHECKS:
            break
        identity = key(spec)
        if identity not in observed:
            frozen.append(spec)
            observed.add(identity)
    return frozen


def restored_targets(before, after):
    """Identify unchanged check specifications that measured a failing target and now pass."""
    return [index for index, (initial, current) in enumerate(zip(before, after))
            if initial["check"] == current["check"] and initial["check"]["purpose"] == "target"
            and initial["matched"] is False and current["matched"] is True]


def verification(rows, *, before=()):
    """Summarize results and require a measured target transition for a verified repair."""
    totals = {}
    for purpose in ("target", "regression"):
        matches = [row["matched"] for row in rows if row["check"]["purpose"] == purpose]
        totals[purpose] = {"passed": matches.count(True), "failed": matches.count(False),
                           "unmeasured": matches.count(None)}
    restored = restored_targets(before, rows)
    status = "inconclusive"
    if any(row["matched"] is False for row in rows):
        status = "checks_failed"
    elif restored and all(row["matched"] is True for row in rows):
        status = "checks_passed"
    return {"status": status, "restored_target_indices": restored, **totals}


def probe(plan, policy, limit, observe):
    """Narrow the candidates using only observations that match one prediction signature."""
    remaining = list(plan["hypotheses"])
    pending = list(plan["probes"])
    trace = []
    while policy != "off" and pending and len(remaining) > 1 and len(trace) < limit:
        def separation(item):
            # Count unordered pairs that predict distinct values on this probe.
            # Recompute after each observation because the candidate set may shrink.
            values = [_signature(item["predictions"][h]) for h in remaining]
            return sum(a != b for i, a in enumerate(values) for b in values[i + 1:])

        spec = max(pending, key=separation) if policy == "adaptive" else pending[0]
        pending.remove(spec)
        if policy == "adaptive" and separation(spec) == 0:
            break
        ok, output = observe(spec)
        predictions = [spec["predictions"][h] for h in remaining]
        hits = _matches(spec, predictions, ok, output)
        # Multiple signatures or no signature is inconclusive. Never discard all hypotheses.
        if hits and len(hits) == 1:
            remaining = [h for h in remaining if _signature(spec["predictions"][h]) in hits]
        trace.append({"probe": spec, "ok": ok, "observation": _excerpt(output, predictions),
                      "matched": [json.loads(hit) for hit in sorted(hits or [])],
                      "remaining": list(remaining)})
    return {"remaining": remaining, "trace": trace}


def check(specs, observe, *, share_observations=False, typed_replays=()):
    """Evaluate frozen assertions against one candidate checkpoint."""
    results = []
    observations = {}
    for spec in specs:
        if share_observations:
            # Several properties can be asserted on the same replay. The cache
            # belongs to this batch, so no observation crosses a repair boundary.
            key = (spec["tool"], json.dumps(spec["args"], sort_keys=True))
            if key not in observations:
                observations[key] = observe(spec)
            ok, output = observations[key]
        else:
            ok, output = observe(spec)
        hits = _matches(spec, [spec["expect"]], ok, output, replay=spec["tool"] in typed_replays)
        results.append({"check": spec, "matched": bool(hits) if hits is not None else None,
                        "observation": _excerpt(output, [spec["expect"]])})
    return results
