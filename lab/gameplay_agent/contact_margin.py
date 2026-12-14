"""Timing tolerance of a moving support estimated from sampled positions.

This is a local proxy for the time uncertainty a rider can tolerate near
the center of a platform. It is not a collision test or a speed limit.
"""

import math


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
    for endpoint in (min, max):
        if abs(endpoint(p[1] for p in left) - endpoint(p[1] for p in right)) > width:
            return None
    return [before, after]
