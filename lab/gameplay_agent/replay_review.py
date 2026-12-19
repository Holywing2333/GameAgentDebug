"""Pre-write QA contracts bound to native replays of the original project."""

import json
from dataclasses import dataclass
from itertools import combinations
from typing import Callable

from . import behavior, evidence, temporal
from .evidence_graph import replay_excerpt, request_key
from .replay import coordinate, samples, scene_path


def index_baseline(handoff):
    """Expose bulky scene surveys and source excerpts on demand, without changing the audit."""
    plan = handoff.get("diagnosis", {})
    audit = plan.get("progression_audit")
    if not audit:
        return handoff, {}
    archive = {}
    compact = audit.copy()
    for field in ("scene_discovery", "observations"):
        if field not in audit:
            continue
        rows = []
        for row in audit[field]:
            reading = row.get("discovery", row)
            event = reading["observation_id"]
            if len(json.dumps(row, ensure_ascii=False)) < 480:
                rows.append(row)
                continue
            archive[event] = row
            summary = {"observation_id": event, "tool": reading["tool"], "archived": True}
            if field == "scene_discovery":
                summary["scene"] = row["request"]["args"].get("scene")
            else:
                summary.update(location=row["location"], excerpt=row["excerpt"][:120])
            rows.append(summary)
        compact[field] = rows
    return {**handoff, "diagnosis": {**plan, "progression_audit": compact}}, archive


def _replay_scope(plan, reading, context):
    """Keep scene links for executed inputs, frozen requests and alternative branches."""
    tool = reading["tool"]
    run = plan["reproduction"].get("observed_interaction", {})
    scenes = {context.get("main_scene"), run.get("replay", {}).get("args", {}).get("scene"),
              reading.get("location", {}).get("scene")}
    for field in ("samples", "scene_events"):
        scenes.update(row.get("scene") for row in reading.get(field, ()))
    for field in ("checks", "probes"):
        for spec in plan.get(field, ()):
            scene = spec.get("args", {}).get("scene")
            if spec["tool"] == tool and isinstance(scene, str):
                scenes.add(scene)
    branches = plan.get("progression_audit", {}).get("scene_candidates", {}).get(tool, {})
    for field in ("observed_scope", "contrast_scope", "related_unmeasured"):
        scenes.update(branches.get(field, ()))
    return scenes


def compact_handoff(handoff, *, archive=None):
    """Shorten a repair or review prompt. Never change a check, sample, or stored plan."""
    plan = handoff.get("diagnosis", {})
    reproduction = plan.get("reproduction", {})
    run = reproduction.get("observed_interaction")
    rows = plan.get("runtime_observations", [])
    # A frozen failing target has bound event IDs instead of an exploratory run.
    reading = run["readback"] if run else next(
        (row for row in reversed(rows) if row["observation_id"] in reproduction.get("events", ())), None)
    if not reading:
        return handoff
    event, tool = reading["observation_id"], reading["tool"]
    compact = plan.copy()
    # A prior failure can cause the very same readback to appear a second time.
    if run and reading in plan.get("recorded_replays", ()):
        others = [row for row in plan["recorded_replays"] if row != reading]
        if others:
            compact["recorded_replays"] = others
        else:
            compact.pop("recorded_replays")
    # The last exploratory event need not be the one selected for retest.
    # Keep its measurements, move only its bulky scene inventory to the archive.
    if archive is not None and compact.get("recorded_replays"):
        retained = []
        for row in compact["recorded_replays"]:
            oid = row["observation_id"]
            reduced = {k: v for k, v in row.items() if k not in (
                "scene_landmarks", "scene_properties", "input_actions", "scene_methods", "setup_signatures")}
            if (oid != event and oid not in archive and not row.get("archived")
                    and len(json.dumps(row, ensure_ascii=False)) < 19500
                    and len(json.dumps(row))-len(json.dumps(reduced)) > 1200):
                archive[oid] = {"recorded_replay": row}
                row = {**reduced, "archived": True}
            retained.append(row)
        compact["recorded_replays"] = retained
    if archive is None or event in archive or reading.get("archived"):
        return {**handoff, "diagnosis": compact}

    contexts = reproduction.get("input_context", {})
    context = contexts.get(tool, {})
    scope = _replay_scope(plan, reading, context)
    focused = context.copy()
    if "scenes" in context:
        focused["scenes"] = [name for name in context["scenes"] if name in scope]
    if "scene_resources" in context:
        focused["scene_resources"] = {k: v for k, v in context["scene_resources"].items() if k in scope}
    preview = reading.copy()
    for field in ("scene_methods", "setup_signatures", "scene_properties", "scene_landmarks"):
        preview.pop(field, None)
    if reading.get("input_actions") == context.get("declared_input_actions"):
        preview.pop("input_actions", None)
    # Runtime excerpts are prefixes of the same engine response, sometimes cut mid-field.
    related = [row for row in rows if row["observation_id"] == event and row["tool"] == tool]
    record = {"input_context": {tool: context}, "runtime_observations": related}
    if run:
        record["observed_interaction"] = run
    # read_baseline returns ordinary tool text. Keep every field inline if retrieval would truncate it.
    if len(json.dumps({"pre_edit_only": True, "record": record}, ensure_ascii=False, separators=(",", ":"))) > 20000:
        return {**handoff, "diagnosis": compact}
    revised = reproduction.copy()
    if run:
        revised["observed_interaction"] = {**run, "readback": {**preview, "archived": True}}
    if focused != context:
        focused["full_catalog_observation_id"] = event
        revised["input_context"] = {**contexts, tool: focused}
    reduced = {**compact, "reproduction": revised}
    if run and related:
        reduced["runtime_observations"] = [row for row in rows if row not in related]
    if len(json.dumps(compact, ensure_ascii=False)) - len(json.dumps(reduced, ensure_ascii=False)) < 240:
        return {**handoff, "diagnosis": compact}
    archive[event] = record
    return {**handoff, "diagnosis": reduced}


@dataclass(frozen=True)
class InteractionReplay:
    """Adapter hooks for planning and proving a native gameplay input."""

    planned: Callable
    sample_indices: Callable
    context: Callable | None = None
    engine: str | None = None
    calibrate: Callable | None = None
    related_scenes: Callable | None = None
    discover_scene: Callable | None = None
    contrast_scenes: Callable | None = None
    trial_contrasts: Callable | None = None
    # Select a coherent comparison set without discarding other observations.
    contrast_scope: Callable | None = None
    # Optional count of eligible native trials, evaluated before localization.
    trial_slots: Callable | None = None
    input_example: str = ""
    # Return a request that also surveys the initial scene, or None for active input.
    survey_on_read: Callable | None = None
    # Optional passive recheck of the same fields, independent of player inputs.
    startup_readback: Callable | None = None
    # A separate diagnostic for isolated activation. Never used as an input check.
    transition_plan: Callable | None = None
    transition_summary: Callable | None = None
    # Optional isolated checks of competing component hypotheses on visible files.
    trial_components: Callable | None = None
    # Optional scene discovery during the first replay of a different scene.
    survey_on_launch: Callable | None = None
    # Independently measure a quantity and an associated current-state decision.
    reader_probe: Callable | None = None
    counter_uses: Callable | None = None
    exploratory_read: Callable | None = None
    spatial_probe: Callable | None = None
    # Accept player-only milestone steps with proceed_if and a measured cutoff.
    route_control: bool = False
    # Derive an optional diagnostic from public text and this adapter's own readbacks.
    approach_probe: Callable | None = None
    # Optional engine-specific factory for autonomous pre-edit experiments.
    skill_book: Callable | None = None
    # Optional passive comparison sites linked to assets already read on this run.
    linked_scenes: Callable | None = None
    # Optional prospective cost of investigating related launches, before a write.
    contrast_demand: Callable | None = None
    # Optional single-process player control. The host owns time and model budgets.
    episode: Callable | None = None


@dataclass(frozen=True)
class Readback:
    event: int
    spec: dict
    output: str
    samples: dict
    has_trigger: bool
    input_samples: frozenset[int] | None = None
    calibration: bool = False

    @classmethod
    def from_result(cls, event, spec, output, *, interaction=None, calibration=False):
        try:
            steps = spec["args"]["steps"]
            measured = {i: row for i, row in enumerate(samples(spec["args"], output))
                        if "value" in row and evidence._scalar(row["value"])}
        except (TypeError, ValueError, KeyError):
            return None
        if measured:
            confirmed = None if interaction is None else frozenset(
                interaction.sample_indices(spec["args"], output)).intersection(measured)
            return cls(event, spec, output, measured, any("observe" not in step for step in steps),
                       confirmed, calibration)

    def brief(self):
        meta = {"observation_id": self.event, "tool": self.spec["tool"]}
        if self.input_samples is not None:
            meta["input_sample_count"] = len(self.input_samples)
        if self.calibration:
            meta["calibration"] = True
        brief = replay_excerpt({"output": self.output, "replay_readback": meta}, limit=1800)
        if timeline := temporal.timeline(json.loads(self.output)):
            brief["timeline"] = timeline
        # Bindable rows come from validated replay samples, not arbitrary engine JSON.
        brief["samples"] = [row for row in brief["samples"] if row["sample"] in self.samples]
        if self.input_samples is not None:
            for row in brief["samples"]:
                row["after_input"] = row["sample"] in self.input_samples
        return brief

    def summary(self):
        indices = list(self.samples)
        if len(indices) > 8:
            indices = indices[:4] + indices[-4:]
            if self.input_samples:
                fired = sorted(self.input_samples)
                indices = sorted(set(indices[:2] + fired[:3] + fired[-3:]))
        fields = ("step", "physics_tick", "game_seconds", "scene", "scene_epoch", "node", "property", "value", "distance", "hit_node")
        output = json.loads(self.output)
        context = {key: output[key] for key in ("input_actions", "scene_methods", "body_motion",
                                               "scene_landmarks", "setup_signatures", "scene_properties",
                                               "startup_comparisons", "replay_timing", "scene_events") if key in output}
        summary = {"observation_id": self.event, "tool": self.spec["tool"], **context, "samples": [
            {"sample": i, **{field: self.samples[i][field] for field in (*fields, "checkpoint", "observed")
                             if field in self.samples[i]}} for i in indices
        ]}
        if self.input_samples is not None:
            summary["input_sample_count"] = len(self.input_samples)
            for row in summary["samples"]:
                row["after_input"] = row["sample"] in self.input_samples
        if self.calibration:
            summary["calibration"] = True
        if contrasts := monitor_contrasts(output.get("monitors", {})):
            summary["diagnostic_contrasts"] = contrasts
        if output.get("monitors"):
            summary["timeline"] = temporal.timeline(output)
        return summary


def recovery_context(context, readbacks):
    """Keep scene navigation once and distinguish executed input from a proposed route."""
    active = [r for r in readbacks.values() if r.input_samples and not r.calibration]
    if not active:
        return context
    diagnosis = context["diagnosis"].copy()
    previous = diagnosis["reproduction"].copy()
    # Keep the attempted plan for comparison with newly proposed controls.
    previous.pop("input_context", None)
    if run := previous.pop("observed_interaction", None):
        previous["previous_plan"] = run["replay"]
    diagnosis["reproduction"] = previous
    diagnosis.pop("recorded_replays", None)
    compact = {**context, "diagnosis": diagnosis, "recorded_replays": [r.brief() for r in active[-2:]]}
    # Never attribute motion, positions or transitions from calibration to a later route.
    last = active[-1].summary()
    keys = ("scene_landmarks", "scene_properties", "body_motion", "scene_methods", "scene_events")
    compact["scene_context"] = {k: last[k] for k in ("observation_id", *keys) if k in last}
    if "scene_landmarks" not in last:
        survey = next((r.summary() for r in reversed(readbacks.values())
                       if r.calibration and r.spec["tool"] == active[-1].spec["tool"]
                       and all(r.spec["args"].get(k) == active[-1].spec["args"].get(k)
                               for k in ("project", "scene"))), {})
        if survey.get("scene_landmarks"):
            compact["calibration_only"] = {k: survey[k] for k in ("observation_id", "scene_landmarks")}
    return compact


def monitor_contrasts(monitors):
    """Find a broken co-movement in sparse samples, without inferring causality.

    Never carry an old value forward to fill a missing point. The first
    observed difference is an upper bound on when the separation happened.
    """
    traces = {}
    for name, span in monitors.items():
        readings = [span.get("first"), span.get("first_change"), *span.get("recent", []), span.get("last")]
        traces[name] = {(r["scene_epoch"], r["physics_tick"]): r["value"] for r in readings
                        if r and "physics_tick" in r and "scene_epoch" in r and evidence._number(r.get("value"))}
    results = []
    for left, right in combinations(sorted(traces), 2):
        a, b = traces[left], traces[right]
        previous, distinct = None, set()
        for point in sorted(a.keys() & b.keys()):
            if previous and previous[0] != point[0]:
                distinct.clear()
            if a[point] == b[point]:
                distinct.add(a[point])
                previous = point
            elif len(distinct) >= 2:
                results.append({"signals": [left, right], "scene_epoch": point[0],
                                "last_equal_tick": previous[1], "last_equal_value": a[previous],
                                "different_by_tick": point[1], "values": [a[point], b[point]]})
                break
            else:
                distinct.clear()
        if len(results) == 4:
            break
    return results


def compact_result(output):
    """Shorten the model view only. Never renumber slots in the source JSON."""
    try:
        data = json.loads(output)
    except ValueError:
        return output[:8500]
    if not isinstance(data, dict) or not isinstance(data.get("observations"), list):
        return output[:8500]
    rows = data["observations"]
    view = {k: data[k] for k in ("input_actions", "replay_timing", "action_stream_sha256",
                                 "resolved_scene", "scene_events", "monitors", "skipped_steps") if k in data}
    view["dispatched"] = sorted({a for e in data.get("input_events", []) for a in e["actions"]})
    view["sample_count"] = len(rows)
    view["excerpt_by_original_slot"] = {
        i: {k: row[k] for k in ("node", "property", "value", "error", "physics_tick", "game_seconds", "scene")
            if k in row} for i, row in enumerate(rows) if i < 4 or i >= len(rows) - 12}
    if "body_motion" in data:
        view["body_motion"] = data["body_motion"]
    for key in ("body_motion", "scene_events", "skipped_steps", "monitors"):
        if len(json.dumps(view, ensure_ascii=False)) > 8500:
            view.pop(key, None)
    return json.dumps(view, ensure_ascii=False, separators=(",", ":"))


def input_comparison(before, after):
    """Same policy does not imply the same executed controls."""
    a, b = (json.loads(row.output).get("action_stream_sha256") for row in (before, after))
    if not a or not b:
        return "unrecorded"
    return "identical" if a == b else "different"


def compare_inputs(before, after):
    """Return comparable observations even when neither replay produced a target check."""
    if (before.calibration or after.calibration or request_key(before.spec) != request_key(after.spec)
            or not before.input_samples or not after.input_samples):
        return []
    if "scene" in before.spec["args"]:
        try:
            if scene_path(before.spec["args"], before.output) != scene_path(after.spec["args"], after.output):
                return []
        except (AttributeError, TypeError, ValueError):
            return []
    stream = input_comparison(before, after)
    rows = []
    for index in sorted(before.input_samples & after.input_samples):
        initial, candidate = before.samples[index], after.samples[index]
        position = coordinate(initial)
        match = evidence.replay_match(candidate["value"], initial["value"])
        is_ray = initial["property"] in ("ray_distance", "ray_hit")
        if is_ray:
            match = candidate["value"] == initial["value"] and candidate.get("hit_node") == initial.get("hit_node")
        if position is None or position != coordinate(candidate) or match is None:
            continue
        if ("node_reference" in initial) != ("node_reference" in candidate):
            continue  # Distinguish a node reference from an ordinary string.
        pair = {"sample": index, "step": initial["step"], "node": initial["node"],
                "property": initial["property"], "before": initial["value"], "after": candidate["value"],
                "before_tick": initial["physics_tick"], "after_tick": candidate["physics_tick"], "changed": not match}
        if is_ray:
            pair.update(before_hit=initial.get("hit_node"), after_hit=candidate.get("hit_node"))
        if stream != "unrecorded":
            pair["action_stream"] = stream
        rows.append(pair)
    # Surface changed rows without dropping their schema or pointer.
    return sorted(rows, key=lambda entry: not entry["changed"])[:8]


def input_evidence(readbacks):
    """Summarize pre-edit coverage without inferring success from an unrelated sample."""
    traces = []
    for row in readbacks.values():
        if row.calibration or row.input_samples is None:
            continue
        data = json.loads(row.output)
        actions = data.get("input_events", [])
        missing = next((x for x in data.get("observations", []) if isinstance(x, dict)
                        and "value" not in x), None)
        trace = dict(observation_id=row.event, dispatched=len(actions),
                     aligned_samples=len(row.input_samples))
        if missing is not None:
            trace["first_unavailable"] = {k: str(missing[k])[:160] for k in
                                          ("step", "node", "property", "error") if k in missing}
        if data.get("resolved_scene"):
            trace["resolved_scene"] = data["resolved_scene"]
        traces.append(trace)
    return traces


def _bound_check(row, readbacks, *, require_input):
    fields = {"observation_id", "sample", "purpose", "expect"}
    if (not isinstance(row, dict) or row.keys() - {"basis"} != fields or type(row["observation_id"]) is not int
            or type(row["sample"]) is not int):
        raise ValueError("A replay check needs an observation_id, sample, purpose and expected scalar.")
    readback = readbacks.get(row["observation_id"])
    if readback is None:
        raise ValueError("Choose an observation_id from a replay of the untouched project.")
    if row["sample"] not in readback.samples:
        raise ValueError("Choose a measured sample from that replay. Missing or non-scalar observations cannot bind.")
    if readback.calibration:
        raise ValueError("Calibration provides control and actor discovery. Run the reported interaction for a check.")
    if readback.samples[row["sample"]]["property"] in behavior.GEOMETRY:
        raise ValueError("Approach geometry is diagnostic. Sample the actual gameplay effect.")
    if row["purpose"] == "target":
        if require_input and row["sample"] not in (readback.input_samples or ()):
            raise ValueError("Choose a target sample taken after recorded gameplay input and a physics step.")
        if readback.has_trigger and readback.samples[row["sample"]]["phase"] < 0:
            raise ValueError("Choose a target sample taken after a step that can produce the reported outcome.")
    spec = {**readback.spec, "purpose": row["purpose"], "expect": row["expect"],
            "select": f"/observations/{row['sample']}/value"}
    if "basis" in row:
        behavior.validate_basis(row["basis"], row["sample"])
        spec["basis"] = row["basis"]
    evidence.validate_checks([spec])
    if evidence.replay_match(readback.samples[row["sample"]]["value"], row["expect"]) is None:
        raise ValueError("Use a compatible scalar or numeric interval for the measured replay value.")
    return spec, readback


def bind_report(rows, readbacks, *, allow_partial=False, require_input=False):
    if not isinstance(rows, list) or len(rows) > evidence.MAX_CHECKS:
        raise ValueError(f"Provide up to {evidence.MAX_CHECKS} replay checks.")
    checks, reused, discarded = [], {}, []
    for index, row in enumerate(rows):
        try:
            check, readback = _bound_check(row, readbacks, require_input=require_input)
        except ValueError as error:
            if not allow_partial:
                raise
            discarded.append({"index": index, "reason": str(error)})
            continue
        key = request_key(check)
        if key in reused and reused[key].event != readback.event:
            # Comparable checks must share one raw result for the same invocation.
            discarded.append({"index": index, "reason": "Conflicting baseline for the same replay."})
            continue
        checks.append(check)
        reused[key] = readback
    return checks, reused, discarded
