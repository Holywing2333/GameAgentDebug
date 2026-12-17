"""Review already graded native checks without starting an engine or granting authority.

Only the public contract can establish a behavioral expectation. Prerequisites
are measured in the same replay, related outcomes stay separate, and code
locations are hypotheses based on currently retained reads.
"""
import json
from pathlib import PurePosixPath

from . import behavior, evidence
from .evidence_graph import request_key
from .replay import normalize_steps
from .role_handoff import ASSIGN, LINE


def _signal(point):
    prop = point["property"]
    return point["node"], prop[6:-1] if prop.startswith("until(") and prop.endswith(")") else prop


def _conflict(point, steps):
    """Use redundant native facts, never inferred relationships between counters."""
    prop = point["property"]
    if prop.startswith("until(") and "observed" in point:
        condition = steps[point["step"]]["until"]
        if evidence.replay_match(point["observed"], condition["expect"]) is not point["value"]:
            return "condition_readback_conflict"
    elif prop in ("@scene", "@paused", "@physics_tick", "@game_seconds") and prop[1:] in point:
        if evidence.replay_match(point[prop[1:]], point["value"]) is not True:
            return "native_stamp_conflict"
    elif prop == "ray_hit" and "distance" in point and "ray" in steps[point["step"]]:
        if (point["distance"] is not None) is not point["value"]:
            return "ray_readback_conflict"


def _sites(graph, index, event, signal, project):
    """Prefer owner/guard links, then observed writes to the same identifier."""
    if graph is None or event not in graph.batches:
        return []
    binding = graph.checks.get(index)
    if binding is None or binding.event != event or not binding.destination:
        return []
    sites = []
    for location in graph.locate(check_index=index, limit=4)["locations"]:
        path = location["evidence_path"]
        if location["kind"] not in ("guard_rule", "declaration") or not path:
            continue
        sites.append({**{k: location[k] for k in ("kind", "path", "line")},
                      "source_event": path[-1]["event"], "via": [edge["relation"] for edge in path]})
    if sites:
        return sites[:2]
    # Unlinked source matches are weak clues. Only read the active graph's
    # numbered material. Invalidation removes these reads on a file change.
    prop = signal[1]
    if not prop.isidentifier():
        return []
    for batch in reversed(graph.batches.values()):
        if batch.kind != "source" or not batch.material or len(batch.depends_on) != 1:
            continue
        path, = batch.depends_on
        if not PurePosixPath(path).is_relative_to(project):
            continue
        for text in batch.material.splitlines():
            line = LINE.match(text)
            if line and len(line[1]) <= 8 and prop in ASSIGN.findall(line[2].split("#")[0].split("//")[0]):
                sites.append({"kind": "name_only_write", "path": path, "line": int(line[1]),
                              "source_event": batch.event})
                if len(sites) == 2:
                    return sites
    return sites


def _compare(previous, grade, note):
    """Compare the same frozen predicate. A conditional policy can change its input stream."""
    prior = previous["assessment"]
    old = prior.get("semantic", {})
    a, b = prior.get("action_stream_sha256"), grade.get("action_stream_sha256")
    note["inputs"] = "unrecorded" if not a or not b else "identical" if a == b else "different"
    if old.get("observation_id") == note["observation_id"]:
        return "baseline_event_reused"
    # Scene-local paths can resolve to a different subject after a scene reload.
    # Global state and scene transitions themselves remain observable across epochs.
    owner, prop = note["signal"]
    if owner.startswith("@autoload/") or prop.startswith("@"):
        return
    for key in ("scene", "scene_epoch"):
        if key in old and key in note and old[key] != note[key]:
            return "scene_local_subject_changed"


def _inspect(row, output, previous, note):
    grade, spec = row["assessment"], row["check"]
    data = json.loads(output)
    readings = data["observations"]
    point = readings[grade["sample"]]
    note["signal"] = list(_signal(point))
    note.update({k: point[k] for k in ("scene", "scene_epoch", "physics_tick") if k in point})
    steps = normalize_steps(spec["args"]["steps"])
    # Two reads on the same tick can still straddle an input edge.
    note["phase"] = next((i for i in range(point["step"], -1, -1) if "observe" not in steps[i]), -1)
    conflict = _conflict(point, steps)
    origin = []
    for requirement in spec.get("basis", {}).get("requires", []):
        slot = requirement["sample"]
        entry = readings[slot]
        if ("value" not in entry or entry.get("physics_tick") is None
                or entry["physics_tick"] > point["physics_tick"]
                or evidence.replay_match(entry["value"], requirement["expect"]) is not True):
            note["missing_sample"] = slot
            break
        conflict = conflict or _conflict(entry, steps)
        if (entry["physics_tick"] < point["physics_tick"] and _signal(entry) != _signal(point)
                and _signal(entry)[1] not in ("@physics_tick", "@game_seconds")):
            origin.append(slot)
    if origin:
        note["prior_state_samples"] = origin
    if previous and grade["authority"] == "behavior":
        conflict = conflict or _compare(previous, grade, note)
    if conflict and row["matched"] is not None and grade["authority"] == "behavior":
        row.update(matched=None, unmeasured_reason=conflict)
        # Keep the frozen authority so the missing candidate evidence remains
        # visible to rollback and verification. An untrusted baseline cannot vote.
        if not previous:
            grade["authority"] = "diagnostic"
        grade.update(reason=conflict, state=behavior.check_state(grade["authority"], row))
        note["conflict"] = conflict
    return data.get("resolved_project", spec["args"].get("project", "."))


def _status(row, previous, note):
    grade = row["assessment"]
    if grade["reason"] in ("prerequisite_not_reached", "too_early", "hold_not_witnessed", "required_input_missing"):
        return "prerequisite_unmet"
    if row["matched"] is None or grade["authority"] != "behavior":
        return "insufficient_evidence"
    if not row["matched"]:
        return "transition_unmet_at_checkpoint" if note.get("prior_state_samples") else "violation_observed"
    if (previous and previous["matched"] is False and previous["assessment"]["authority"] == "behavior"
            and row["check"]["purpose"] == "target"):
        return "check_restored" if note["inputs"] == "identical" else "policy_check_now_passes"
    return "satisfied"


def _next_probe(findings):
    if any("conflict" in f for f in findings):
        return "Remeasure the same subject and its raw predicate in a fresh replay before comparing changes."
    if any(f["status"] == "prerequisite_unmet" for f in findings):
        return "Measure the earliest missing prerequisite and its triggering input before testing the outcome."
    if any(f["status"] == "insufficient_evidence" for f in findings):
        return "Bind the public outcome and its entry signal to one unassisted replay with dispatched input."
    if any(f.get("other_outcomes", {}).get("failed") and f["status"] in
           ("satisfied", "check_restored", "policy_check_now_passes") for f in findings):
        return "Trace where the measured outcomes diverge. One passing field cannot establish the entire rule."
    if any(f["status"] in ("transition_unmet_at_checkpoint", "violation_observed") for f in findings):
        return "Contrast the event and its resulting state before and after the trigger. Verify any candidate writer."
    if any(f["status"] == "policy_check_now_passes" for f in findings):
        return "Check executed controls before claiming the same input reproduced the repair."


def review(rows, outputs, event_ids, *, before=(), graph=None):
    """Run after grading and graph binding. Return bounded, event-addressed findings.

    A contradiction withdraws a measurement in place. Callers maintaining graph
    check bindings should refresh them after such a withdrawal.
    """
    findings, groups = [], {}
    for i, row in enumerate(rows):
        grade, spec = row.get("assessment", {}), row["check"]
        if "sample" not in grade or grade["authority"] == "hard":
            continue  # Only behavior.assess supplies a native replay sample.
        key = request_key(spec)
        ok, output = outputs[key]
        note = {"check_index": i, "observation_id": event_ids[key], "sample": grade["sample"]}
        previous = before[i] if i < len(before) and before[i]["check"] == spec else None
        if ok and "physics_tick" in grade:
            project = _inspect(row, output, previous, note)
        note.update(status=_status(row, previous, note), reason=grade["reason"])
        if grade["authority"] == "behavior" and row["matched"] is not None:
            if not row["matched"]:
                if sites := _sites(graph, i, note["observation_id"], note["signal"], project):
                    note["cause_candidates"] = sites
            group = (note["observation_id"], grade["line"], spec["basis"]["action"], note["phase"],
                     note.get("scene"), note.get("scene_epoch"), note["physics_tick"])
            groups.setdefault(group, []).append(note)
        grade["semantic"] = note
        findings.append(note)
    # Independent fields reporting on the same rule are separate predicates.
    # Do not assume equality between unrelated counters, or count an until
    # predicate and its underlying property as independent witnesses.
    for group in groups.values():
        for note in group:
            others = [f["check_index"] for f in group if f["signal"] != note["signal"]]
            if others:
                note["other_outcomes"] = {"passed": [i for i in others if rows[i]["matched"]],
                                          "failed": [i for i in others if not rows[i]["matched"]]}
    return {"findings": findings, "next_probe": _next_probe(findings)} if findings else {}
