"""Timing tolerance of a moving support estimated from sampled positions.

This is a local proxy for the time uncertainty a rider can tolerate near
the center of a platform. It is not a collision test or a speed limit.
"""

import math
from statistics import median


def margin_ticks(trace, half_width):
    """Measure the time to move one half-width at the fastest observed segment."""
    pairs = list(zip(trace, trace[1:]))
    if not pairs or any(b[0] <= a[0] for a, b in pairs):
        return None
    peak = max(abs(b[1] - a[1]) / (b[0] - a[0]) for a, b in pairs)
    if not (0 < peak < math.inf and 0 < half_width < math.inf):
        return None
    return half_width / peak


def margin_option(actor, period, peers, control_id):
    """One bounded timing alternative on a regular, frame-aligned authoring grid.

    Use only for a fast cyclic support starting at a turning point. The original
    sampling horizon must be able to see the proposed outbound trip in full.
    """
    grid = sorted(set(peers))
    hz = actor.get("ticks_per_second", 0)
    if len(grid) < 3 or not 0 < period < grid[0] or not 0 < hz < math.inf:
        return None
    step = grid[1] - grid[0]
    if step > grid[0] or not all(math.isclose(y - x, step, abs_tol=1e-6)
                                 for x, y in zip(grid, grid[1:])):
        return None
    candidate = round(grid[-1] + step, 6)
    if not all(math.isfinite(n * hz) and math.isclose(n * hz, round(n * hz), abs_tol=1e-5)
               for n in [*grid, candidate]):
        return None
    axis = actor["axis"].split(".")[-1]
    dims = actor["deck"]["half"]
    if axis not in ("x", "z") or len(dims) <= "xyz".index(axis):
        return None
    width = dims["xyz".index(axis)]
    trace = actor["tick_value"]
    margin = margin_ticks(trace, width)
    if not margin:
        return None
    duration = (trace[-1][0] - trace[0][0]) / hz
    positions = [point[1] for point in trace]
    lo, hi = min(positions), max(positions)
    if (duration < candidate / 2 or hi - lo <= 2 * width
            or min(hi - positions[0], positions[0] - lo) > width
            or abs(positions[0] - positions[-1]) > width):
        return None
    # Require at least one additional physics tick over the slowest peer.
    if margin * step / period < 1:
        return None
    return {"control_id": control_id, "value": candidate, "peer_count": 0,
            "margin_model": {"half_width": width, "grid": grid, "original_ticks": margin,
                             "predicted_ticks": margin * candidate / period,
                             "extra_wait_bound_seconds": candidate - period}}


def measured_margin(old, new, model):
    """Disallow a larger apparent tolerance obtained by stopping or clipping a trip."""
    width = model["half_width"]
    left, right = old["tick_value"], new["tick_value"]
    before, after = margin_ticks(left, width), margin_ticks(right, width)
    if not before or not after or after < before + 1:
        return None
    if "target_ticks" in model and after < model["target_ticks"]:
        return None
    for endpoint in (min, max):
        if abs(endpoint(p[1] for p in left) - endpoint(p[1] for p in right)) > width:
            return None
    return [before, after]


def peer_timing(actor, peers, model, period):
    """Minimize wait subject to typical contact tolerance, on the observed timing grid.

    Horizontal axes are interchangeable only for equally wide supports using
    the same motion script. Count each external scene once. A predicted gain
    must still be checked against the replay of the edited instance.
    """
    grid = model["grid"]
    hz = actor["ticks_per_second"]
    width = model["half_width"]
    if (not actor.get("script") or len(grid) < 3 or not 0 < period < grid[0]
            or not 0 < hz < math.inf or not 0 < width < math.inf
            or not all(math.isfinite(t * hz) and math.isclose(t * hz, round(t * hz), abs_tol=1e-5)
                       for t in grid)):
        return None
    step = grid[1] - grid[0]
    if step <= 0 or not all(math.isclose(b - a, step, abs_tol=1e-6) for a, b in zip(grid, grid[1:])):
        return None
    scenes = {}
    for peer in peers:
        axis = peer.get("axis")
        if (not peer.get("path") or axis not in ("global_position.x", "global_position.z")
                or peer["path"] == actor["path"]
                or peer.get("script") != actor["script"] or peer.get("ticks_per_second") != hz):
            continue
        dims = peer.get("deck", {}).get("half", [])
        i = "xyz".index(axis[-1])
        if len(dims) <= i or not math.isclose(dims[i], width, rel_tol=1e-5):
            continue
        trace = peer.get("tick_value", [])
        if len(trace) < 5 or not all(math.isfinite(t) and math.isfinite(x) for t, x in trace):
            continue
        positions = [p[1] for p in trace]
        # Need a turn and a full-width trip, not a static or partial approach.
        if (max(positions) - min(positions) <= 2 * width or not (
                min(positions) < min(positions[0], positions[-1])
                or max(positions) > max(positions[0], positions[-1]))):
            continue
        ticks = margin_ticks(trace, width)
        if ticks:
            scenes.setdefault(peer["path"], []).append(ticks)
    if len(scenes) < 2:
        return None
    reference = [median(values) for values in scenes.values()]
    original = model["original_ticks"]
    if not 0 < original < min(reference):
        return None
    target = median(reference)
    minimum = period * max(target, original + 1) / original
    candidate = round(grid[0] + math.ceil((minimum - grid[0]) / step - 1e-8) * step, 6)
    if (not period < candidate <= grid[-1] or not math.isfinite(candidate * hz)
            or not math.isclose(candidate * hz, round(candidate * hz), abs_tol=1e-5)):
        return None
    return {"value": candidate, "margin_model": {
        **model, "target_ticks": target, "reference_ticks": reference,
        "predicted_ticks": original * candidate / period, "extra_wait_bound_seconds": candidate - period}}
