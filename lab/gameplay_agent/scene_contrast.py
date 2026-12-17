"""Cross-check Godot motion and spatial prerequisites with passive, budgeted replays."""

from collections import Counter, defaultdict
import json
import math

from .contact_margin import margin_option
from .replay import samples, scene_path


def _difference(point, origin):
    return [round(value - base, 5) for value, base in zip(point, origin, strict=True)]


def same_point(measured, expected):
    """Allow only engine float and serialization rounding at the target position."""
    return (isinstance(measured, list) and isinstance(expected, list)
            and len(measured) == len(expected) and len(measured) in (2, 3)
            and all(type(a) in (float, int) and type(b) in (float, int)
                    and math.isfinite(a) and math.isfinite(b)
                    and math.isclose(a, b, abs_tol=1e-4, rel_tol=2e-7)
                    for a, b in zip(measured, expected)))


def _run_up(sensor, movers):
    """Look behind a narrow takeoff ledge for contact before a player leaves the floor."""
    surfaces = sensor["surfaces"]
    if len(surfaces) != 2 or not all("half" in row for row in surfaces):
        return None
    ledge, floor = surfaces
    front, back = ledge["point"], floor["point"]
    horizontal = (0, 2) if len(front) == 3 else (0,)
    axis = max(horizontal, key=lambda i: abs(front[i] - back[i]))
    span = front[axis] - back[axis]
    if abs(span) > ledge["half"][axis] + floor["half"][axis] + 1e-5:
        return None  # A gap between surfaces prevents inferring a continuous approach.
    if abs(span) <= floor["half"][axis] or floor["half"][axis] <= ledge["half"][axis]:
        return None
    point = list(front)
    point[axis] = (front[axis] + back[axis]) / 2
    if any(abs(point[i] - back[i]) >= floor["half"][i] for i in horizontal):
        return None
    for actor in movers:
        deck = actor.get("deck")
        if not deck or len(deck["point"]) != len(point):
            continue
        middle = deck["point"]
        if (middle[axis] - front[axis]) * span <= 0 or (sensor["origin"][axis] - middle[axis]) * span <= 0:
            continue
        if any(abs(front[i] - middle[i]) > deck["half"][i] for i in horizontal if i != axis):
            continue
        return {"point": point, "approach_to": actor["node"], "takeoff": front, "floor": back}


def _connects_heights(surface, sensor, motions, readings):
    """Require an observed vertical transfer, allowing one sample of timing uncertainty."""
    actor = surface["approach_to"]
    for motion in motions:
        if motion["node"] != actor or motion["axis"] != "global_position.y":
            continue
        for axis in motion["axes"].replace("y", ""):
            lateral = [row.get("value") for row in readings
                       if row["node"] == actor and row["property"] == f"global_position.{axis}"]
            if len(lateral) != len(motion["tick_value"]) or any(type(v) not in (int, float) for v in lateral):
                return False
            if max(lateral) - min(lateral) > 1e-4:
                return False
        heights = [y + motion["deck"]["offset_y"] for _, y in motion["tick_value"]]
        step = max(abs(a - b) for a, b in zip(heights, heights[1:]))
        low, high = sorted([sensor["origin"][1], sensor["world"][1]])
        return (high > low and max(heights) - min(heights) >= high - low - step
                and min(heights) <= low + step and max(heights) >= high - step)
    return False


def _probe_steps(targets):
    steps = [{"wait": 2}]
    for sensor in targets["sensors"]:
        world = sensor["world"]
        # Use a short local ray and the same elevation and direction at each control.
        delta = [0, 32] if len(world) == 2 else [0, -1, 0]
        for point in [world, *(surface["point"] for surface in sensor["surfaces"])]:
            offset = _difference(point, world)
            offset[1] -= delta[1] / 2
            steps.append({"ray": {"origin": sensor["node"], "measure": "hit", "offset": offset, "delta": delta}})
    movers = targets["movers"]
    if movers:
        fields = [f"{actor['node']}:global_position.{axis}" for actor in movers for axis in actor["axes"]]
        # Sample optional rhythm references inside the same replay, after
        # reserving all observations for the primary actors and support rays.
        slots = max(0, (64 - (len(steps) - 1)) // 9 - len(fields))
        fields.extend(f"{item['node']}:global_position.{item['axis']}"
                      for item in targets.get("scene_clocks", [])[:slots])
        durations = [value for actor in movers for key, value in actor["values"].items()
                     if key in ("period", "cycle_seconds", "cycle_duration") and 0 < value <= 60]
        interval = max(durations, default=2) * targets["ticks_per_second"] / 8
        steps.append({"watch": {"observe": fields, "every": max(1, min(140, math.ceil(interval))), "count": 9}})
    return steps


def _motion(actor, readings):
    """Report the dominant measured axis only, retaining the physical ticks for comparison."""
    traces = defaultdict(list)
    for row in readings:
        value = row.get("value")
        if (row["node"] == actor["node"] and row["physics_tick"] is not None
                and type(value) in (float, int) and math.isfinite(value)):
            traces[row["property"]].append([row["physics_tick"], round(value, 4)])
    best = None
    span = 0
    for field, series in traces.items():
        values = [value for _, value in series]
        extent = max(values) - min(values)
        if len(series) >= 5 and extent > span:
            best = {"axis": field, "tick_value": series}
            span = extent
    return best


def _motion_matches(subject, other):
    """Compare like mechanisms across scenes. Opposite travel directions can share a cadence."""
    axis = subject.get("axis")
    if (axis not in {"global_position.x", "global_position.y", "global_position.z"}
            or other.get("axis") != axis or other["path"] == subject["path"]):
        return False
    if not same_point(subject.get("deck", {}).get("half"), other.get("deck", {}).get("half")):
        return False
    spans = []
    for item in (subject, other):
        trace = item.get("tick_value", [])
        if len(trace) < 5 or any(b[0] <= a[0] for a, b in zip(trace, trace[1:])):
            return False
        values = [value for _, value in trace]
        if not all(math.isfinite(value) for value in values):
            return False
        # A partial monotone sweep cannot establish a comparable excursion.
        if not (min(values) < min(values[0], values[-1]) or max(values) > max(values[0], values[-1])):
            return False
        spans.append(max(values) - min(values))
    return min(spans) > 0 and max(spans) <= 2 * min(spans)


def _span(motion):
    values = [v for _, v in motion["tick_value"]]
    return max(values) - min(values)


def _rate_control(subject, key, analogues, controls):
    """A shorter track may need a shorter cycle even with the same mechanism.

    Use displacement per cycle as a proxy for the velocity scale, not a
    playback speed measurement. Only offer a value actually present locally.
    """
    original = subject["values"][key]
    peer = analogues[0][1]
    if min(peer, original) <= 0:
        return None
    rates = [_span(row) / period for row, period in analogues]
    if not rates or min(rates) <= 0 or max(rates) > 1.1 * min(rates):
        return None
    rate = sum(rates) / len(rates)
    span = _span(subject)
    error = lambda duration: abs((span / duration) / rate - 1)
    existing = min(error(t) for t in [original, peer, *(row["value"] for row in controls if row["value"] > 0)])
    possible = {}
    for clock in subject.get("scene_clocks", []):
        value = clock["values"].get(key)
        if (clock["axis"] != subject["axis"] or type(value) not in (int, float)
                or not min(original, peer) < value < max(original, peer)):
            continue
        if error(value) <= 0.05 and error(value) < existing / 2:
            possible.setdefault(value, []).append(clock["node"])
    if len(possible) != 1:
        return None
    duration, sources = possible.popitem()
    return {"control_id": len(controls), "value": duration, "peer_count": 0, "scene_sources": sources,
            "reference_span_per_second": rate, "relative_error": round(error(duration), 5)}


def _peer_outliers(motions):
    """A scalar is isolated only if its nearest peer is farther away than all peers' spread."""
    groups = defaultdict(list)
    for motion in motions:
        for key, value in motion["values"].items():
            if motion["script"] and type(value) in (int, float) and math.isfinite(value):
                groups[motion["script"], key].append((motion, value))
    for (_, key), group in groups.items():
        if len(group) < 3 or len({row["path"] for row, _ in group}) < 2:
            continue
        for index, (motion, value) in enumerate(group):
            peers = [other for slot, (_, other) in enumerate(group) if slot != index]
            gap = min(abs(value - other) for other in peers)
            spread = max(peers) - min(peers)
            if gap > spread and not math.isclose(gap, spread, abs_tol=1e-7):
                # Present a measured value once even when several independent actors support it.
                counts = Counter(peers)
                controls = [{"control_id": i, "value": number, "peer_count": counts[number]}
                            for i, number in enumerate(sorted(counts))]
                # Detection uses the whole script family. Selecting a period for
                # a moving deck needs a more specific control than a shared default.
                match = {}
                if key in ("period", "cycle_seconds", "cycle_duration"):
                    analogues = [(row, number) for row, number in group
                                 if row is not motion and _motion_matches(motion, row)]
                    if analogues and len({number for _, number in analogues}) == 1:
                        number = analogues[0][1]
                        match = {"motion_match": {
                            "axis": motion["axis"], "deck_half": motion["deck"]["half"],
                            "control_id": next(c["control_id"] for c in controls if c["value"] == number),
                            "observations": [row["observation_id"] for row, _ in analogues],
                            "basis": "same script, axis and collision dimensions, comparable measured excursion"}}
                        if calibrated := _rate_control(motion, key, analogues, controls):
                            controls.append(calibrated)
                            match["rate_match"] = {"control_id": calibrated["control_id"],
                                "basis": "same-scene clock preserves the comparable mechanism's travel per second"}
                        if wider := margin_option(motion, value, peers, len(controls)):
                            controls.append(wider)
                            match["margin_option"] = {"control_id": wider["control_id"],
                                "basis": "One inferred step beyond the observed grid to tolerate arrival jitter. "
                                         "A longer wait may violate deadlines. Not an observed authoring value."}
                yield {"path": motion["path"], "object": motion["node"], "property": key, "script": motion["script"],
                       "measured": value, "peer_values": peers, "observation_id": motion["observation_id"],
                       "supported_controls": controls, **match,
                       "evidence": "isolated scalar on moving instances sharing the same script"}


def _occupied(point, solids):
    """Reject a center inside a solid extending through the ground plane."""
    horizontal = (0, 2) if len(point) == 3 else (0,)
    return any(len(row["point"]) == len(point) and
               all(abs(point[i] - row["point"][i]) < row["half"][i] for i in horizontal)
               for row in solids)


def _support_contrasts(sensors, readings, source, motions):
    rays = iter(row for row in readings if row["property"] == "ray_hit")
    for sensor in sensors:
        observed = next(rays)
        supported = []
        for surface in sensor["surfaces"]:
            control = next(rays)
            if _occupied(surface["point"], sensor.get("solids", [])):
                continue
            if "approach_to" in surface and not _connects_heights(surface, sensor, motions, readings):
                continue
            if (control.get("value") is True and control.get("hit_node")
                    and same_point(control.get("origin_world"), sensor["world"])):
                supported.append({"control_id": len(supported), "point": surface["point"], "hit_node": control["hit_node"],
                                  "world_delta_from_owner": _difference(surface["point"], sensor["origin"])})
                if "approach_to" in surface:
                    supported[-1]["before_takeoff"] = surface
        if observed.get("value") is False and supported and same_point(observed.get("origin_world"), sensor["world"]):
            yield {**source, "object": sensor["owner"], "property": sensor["property"], "script": sensor.get("script"),
                   "sensor": sensor["node"], "sensor_world": sensor["world"], "owner_world": sensor["origin"],
                   "supported_controls": supported, "windows": sensor.get("windows", {}),
                   "evidence": "vertical ray missed at sensor and hit at same-elevation controls near owner"}


def _targets(discovery):
    targets = json.loads(discovery.output).get("survey_targets")
    if targets and (targets["movers"] or targets["sensors"]):
        return targets


def contrast_demand(discoveries, missing):
    """Price a measurement and one possible isolated trial per comparable site."""
    comparable = sum(bool(_targets(d)) for d in discoveries)
    if comparable:
        sites = comparable + missing
        return dict(measurements=sites, trials=sites)


def contrast_scenes(discoveries, replay, trace):
    """Group pre-write discovery results. Only the harness can execute a probe or read a declaration."""
    motions, leads = [], []
    for discovery in discoveries:
        targets = _targets(discovery)
        if not targets:
            continue
        for sensor in targets["sensors"]:
            if approach := _run_up(sensor, targets["movers"]):
                sensor["surfaces"].insert(0, approach)
        args = {**discovery.spec["args"], "sample_bodies": False, "steps": _probe_steps(targets)}
        event, output = replay(args)
        if not output:
            continue
        try:
            readings = samples(args, output)
            source = {"path": scene_path(args, output), "observation_id": event, "discovery_id": discovery.event}
        except (ValueError, KeyError, TypeError):
            continue
        local = []
        clocks = []
        for clock in targets.get("scene_clocks", []):
            if series := _motion(clock, readings):
                if series["axis"] == "global_position." + clock["axis"]:
                    clocks.append({"node": clock["node"], "axis": series["axis"], "values": clock["values"]})
        for actor in targets["movers"]:
            if series := _motion(actor, readings):
                local.append({**source, **actor, **series, "scene_clocks": clocks,
                              "ticks_per_second": targets["ticks_per_second"]})
        motions.extend(local)
        leads.extend(_support_contrasts(targets["sensors"], readings, source, local))
    leads.extend(_peer_outliers(motions))
    for lead in leads[:6]:
        owner = {key: lead[key] for key in ("path", "object", "property")}
        if binding := trace(owner):
            lead["declaration"] = binding
    if motions or leads:
        return {"leads": leads[:6], "motion": motions, "scope": "passive baseline, verify with gameplay input"}
