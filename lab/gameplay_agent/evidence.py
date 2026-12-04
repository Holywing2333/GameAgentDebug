"""Pick read-only observations that separate proposed causes, then repeat frozen checks."""

import json
import math


def _scalar(value):
    return value is None or type(value) in (bool, str, int) or (type(value) is float and math.isfinite(value))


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


def _matches(spec, values, ok, output):
    if not ok:
        return None
    if "select" in spec:
        try:
            value = _read_pointer(output, spec["select"])
            if not _scalar(value):
                return None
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


def validate(plan):
    hypotheses = plan.get("hypotheses")
    if not isinstance(hypotheses, list) or not 1 <= len(hypotheses) <= 6:
        raise ValueError("Provide 1-6 hypotheses")
    if not all(isinstance(h, str) and h.strip() for h in hypotheses) or len(set(hypotheses)) != len(hypotheses):
        raise ValueError("Hypotheses must be distinct names")
    for group in ("probes", "checks"):
        items = plan.get(group)
        if not isinstance(items, list) or len(items) > 6:
            raise ValueError(f"Provide 0-6 {group}")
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
            if typed and not all(_scalar(v) for v in values):
                raise ValueError("Typed predictions and expectations must be JSON scalars")
            if not typed and not all(isinstance(v, str) and v.strip() for v in values):
                raise ValueError("Literal observations require nonempty strings")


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


def check(specs, observe, *, share_observations=False):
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
        hits = _matches(spec, [spec["expect"]], ok, output)
        results.append({"check": spec, "matched": bool(hits) if hits is not None else None,
                        "observation": _excerpt(output, [spec["expect"]])})
    return results
