"""Time-local evidence from a native rollout. Never used to grade an assertion."""
import json

from . import evidence


def select_monitors(fields, focus, before, entry, upstream, limit):
    """Prefer requested and stable numeric channels over a changing motion channel."""
    keys = [k for k in fields if k in entry and evidence._scalar(entry[k])]
    keys.sort(key=lambda k: (k not in focus, k not in before or
                             evidence.replay_match(before[k], entry[k]) is not True,
                             not evidence._number(entry[k])))
    chosen = [k for k in keys if k in focus]
    # Pair one derived channel with its source. Keep space for independent outcomes.
    for key in keys:
        if key in upstream:
            chosen.extend((key, upstream[key]))
            break
    return list(dict.fromkeys(chosen + keys))[:limit]


def timeline(data):
    """Expose actual boundaries before terminal samples. Gaps stay unmeasured."""
    events = data.get("scene_events", [])
    result = {}
    if len(events) > 1:
        result["transitions"] = [{k: e[k] for k in ("scene", "scene_epoch", "physics_tick", "game_seconds")
                                  if k in e} for e in events[1:5]]
        if len(events) > 5:
            result["omitted"] = len(events)-5
    channels = {}
    for name, span in data.get("monitors", {}).items():
        points = [span.get("first"), span.get("first_change"), *span.get("recent", ()), span.get("last")]
        readings = {}
        for p in points:
            if p and "physics_tick" in p and "scene_epoch" in p and "value" in p and evidence._scalar(p["value"]):
                readings[p["physics_tick"], p["scene_epoch"]] = p["value"]
        if readings:
            channels[name] = [[tick, epoch, v] for (tick, epoch), v in sorted(readings.items())]
    if channels:
        result["diagnostic_tick_epoch_value"] = channels
    return result


def comparison(before, after, stream):
    """Called only after checking the same replay spec and aligned samples."""
    left, right = (timeline(json.loads(r.output)) for r in (before, after))
    if not (left or right):
        return {}
    pair = dict(stream=stream, before=left, after=right)
    # A matched scene boundary may occur earlier even if both end samples are equal.
    if stream == "identical":
        for a, b in zip(left.get("transitions", ()), right.get("transitions", ())):
            if a != b:
                pair["first_transition_difference"] = {"before": a, "after": b}
                break
    return pair


def contrast(active, control, step):
    """A withheld final input needs matching clocks, entry state and executed prefix."""
    result = dict(active=active.event, control=control.event, status="unmatched")
    a, b = (json.loads(r.output) for r in (active, control))
    steps = active.spec["args"]["steps"]
    if not (0 <= step < len(steps) and set(steps[step]) == {"input", "frames"}):
        return result
    replaced = [*steps[:step], {"wait": steps[step]["frames"]}, *steps[step+1:]]
    if control.spec != {**active.spec, "args": {**active.spec["args"], "steps": replaced}}:
        return result

    def prefix(data):
        return [x for x in data["action_stream"] if x["step"] < step]

    if not a.get("action_stream") or not b.get("action_stream") or prefix(a) != prefix(b):
        return result
    press = next((e for e in a["action_stream"] if e["step"] == step and e["pressed"]), None)
    if not press or any(e["step"] == step for e in b["action_stream"]):
        return result

    def entry(row):
        return {i: s for i, s in row.samples.items() if i in row.input_samples and s["step"] < step}

    if not active.input_samples or not control.input_samples or not entry(active):
        return result
    if evidence._signature(entry(active)) != evidence._signature(entry(control)):
        return result
    for key in ("physics_ticks", "ticks_per_second"):
        if key not in a["replay_timing"] or a["replay_timing"][key] != b["replay_timing"].get(key):
            return result
    spans = [timeline(data) for data in (a, b)]
    left, right = (s.get("diagnostic_tick_epoch_value", {}) for s in spans)
    # Compare change events within the common scene window. Two constant
    # signals with different last sample times are not different outcomes.
    start = press["physics_tick"]
    earlier = [[e for e in d.get("scene_events", []) if e["physics_tick"] < start] for d in (a, b)]
    if earlier[0] != earlier[1]:
        return result
    end = min([a["replay_timing"]["physics_ticks"]] +
              [e["physics_tick"]-1 for d in (a, b) for e in d.get("scene_events", [])[1:]
               if e["physics_tick"] >= start])
    changes, compared = {}, []
    for key in sorted(left.keys() & right.keys()):
        u, v = (d["monitors"][key] for d in (a, b))
        stop = min(end, *(s["last"]["physics_tick"] for s in (u, v)),
                   *(s["first_error"]["physics_tick"]-1 for s in (u, v) if "first_error" in s))
        if (stop <= start or evidence._signature(u["first"]) != evidence._signature(v["first"])
                or u["first"]["physics_tick"] > start):
            continue
        x, y = (s.get("first_change") for s in (u, v))
        if any(p and p["physics_tick"] < start for p in (x, y)):
            continue
        compared.append(key)
        x, y = (p if p and p["physics_tick"] <= stop else None for p in (x, y))
        if evidence._signature(x) != evidence._signature(y):
            changes[key] = dict(active=x, withheld=y, through_tick=stop)
    if not compared:
        return result
    result.update(status="observed", compared=compared, input_tick=start,
                  first_changes=changes,
                  active_transitions=spans[0].get("transitions", []),
                  withheld_transitions=spans[1].get("transitions", []))
    return result
