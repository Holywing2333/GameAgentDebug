"""Test whether a replay can isolate a change of starting phase from a change in tempo."""

import math


def _closed_excursion(motion):
    trace = motion.get("tick_value", [])
    if len(trace) < 5 or any(a[0] >= b[0] for a, b in zip(trace, trace[1:])):
        return None
    values = [v for _, v in trace]
    lo, hi = min(values), max(values)
    # The tolerance is relative to the observed excursion and must be larger
    # than the recording precision. Do not mistake jitter for a cycle.
    tol = (hi - lo) * 0.05
    if (tol < 0.001 or abs(values[-1] - values[0]) > tol
            or min(hi - values[0], values[0] - lo) > tol):
        return None
    return lo, hi, tol


def start_control(lead, motions):
    """Require a unique peer phase, inherited value and one observed physical cycle."""
    if len(lead["supported_controls"]) != 1:
        return None
    control, = lead["supported_controls"]
    if control.get("peer_count", 0) < 2 or control["value"] == lead["measured"]:
        return None
    defaults = lead.get("declaration", {}).get("defaults", [])
    if not defaults:
        return None
    try:
        if not all(math.isclose(float(row["value"]), control["value"]) for row in defaults):
            return None
    except (ValueError, KeyError, TypeError, OverflowError):
        return None
    tracks = [m for m in motions if (m["path"], m["node"]) == (lead["path"], lead["object"])]
    if len(tracks) != 1 or not _closed_excursion(tracks[0]):
        return None
    motion = tracks[0]
    hz = motion.get("ticks_per_second", 0)
    values = motion.get("values", {})
    key = lead["property"]
    # For unnamed controls, require a measured unit-cycle fraction from this
    # very object. A coincidental numeric field elsewhere is not an anchor.
    if "phase" not in key.casefold() and not (
            key in values and values[key] == lead["measured"] and 0 <= lead["measured"] <= 1
            and 0 <= control["value"] <= 1):
        return None
    periods = [v for k, v in values.items() if k != key and
               any(part in k.casefold().split("_") for part in ("period", "duration", "seconds"))]
    if len(periods) != 1 or hz <= 0 or not 0 < periods[0] < math.inf:
        return None
    elapsed = motion["tick_value"][-1][0] - motion["tick_value"][0][0]
    if not math.isclose(elapsed, periods[0] * hz, abs_tol=1.0):
        return None
    return {**control, "origin_test": {"cycle_seconds": periods[0], "cycle_ticks": elapsed}}


def changed_origin(old, new):
    """A start shift should change the launch end but preserve both limits and return time."""
    first, second = _closed_excursion(old), _closed_excursion(new)
    if not first or not second or old["axis"] != new["axis"]:
        return None
    lo, hi, tolerance = first
    if abs(second[0] - lo) > tolerance or abs(second[1] - hi) > tolerance:
        return None
    left, right = old["tick_value"], new["tick_value"]
    if [t for t,_ in left] != [t for t,_ in right] or abs(left[0][1] - right[0][1]) < hi - lo - 2*tolerance:
        return None
    return {"starts": [left[0][1], right[0][1]], "extents": [list(first[:2]), list(second[:2])],
            "return_ticks": left[-1][0] - left[0][0]}
