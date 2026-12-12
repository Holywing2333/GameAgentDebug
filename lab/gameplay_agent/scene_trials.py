"""Review distinct progression leads in isolation, inside the ordinary repair journal."""

import json
import math
from pathlib import Path, PurePosixPath
import re
from tempfile import TemporaryDirectory

from .owner_trial import _assert_footprint
from .replay import samples, scene_path
from .scene_contrast import _motion
from .staging import copy_tree
from .workspace import IGNORED, Workspace


def _effect(lead, spec, baseline, output):
    """Check only a local prediction. This result never enters the gameplay pass count."""
    args = spec["args"]
    if scene_path(args, output) != lead["path"] or scene_path(args, baseline) != lead["path"]:
        return None
    before, after = samples(args, baseline), samples(args, output)
    if any(left["physics_tick"] is None or left["physics_tick"] != right["physics_tick"]
           for left, right in zip(before, after, strict=True)):
        return None
    if "sensor" in lead:
        # Only the first ray follows the sensor directly. Other rays have offsets from its old location.
        allowed = {row["hit_node"] for row in lead["supported_controls"] if row.get("hit_node")}
        for left, right in zip(before, after, strict=True):
            if left["node"] == lead["sensor"] and left["property"] == "ray_hit":
                if left.get("value") is False and right.get("value") is True and right.get("hit_node") in allowed:
                    return {"sensor_support": right["hit_node"], "tick": right["physics_tick"]}
                return None
        return None
    actor = {"node": lead["object"]}
    old, new = _motion(actor, before), _motion(actor, after)
    if not old or not new or old["axis"] != new["axis"] or old == new:
        return None
    for left, right in zip(before, after, strict=True):
        if left["node"] != actor["node"] and left["property"].startswith("global_position."):
            if "value" not in left or left["value"] != right.get("value"):
                return None
    return {"changed_trajectory": new}


def _trial(harness, lead, change, probe):
    spec, baseline = probe
    with TemporaryDirectory(prefix="scene-trial-") as folder:
        root = Path(folder) / "project"
        copy_tree(harness.workspace.root, root, omit_names=IGNORED)
        branch = Workspace(root, can_write=harness.task.writable)
        ok, result = harness.observe(change, writable=True, trial_workspace=branch)
        if not ok:
            return {"status": "rejected", "reason": result[:300]}
        ok, output = harness.observe(spec, trial_workspace=branch, operation_timeout=harness.remaining() / 2)
        effect = _effect(lead, spec, baseline, output) if ok else None
        if not effect:
            return {"status": "unconfirmed"}
        _assert_footprint(harness.workspace, branch, lead["path"])
        # Reapply through the original version-bound editor so rollback and graph invalidation stay intact.
        ok, result = harness.observe(change, writable=True)
        if not ok:
            return {"status": "rejected", "reason": result[:300]}
        return {"status": "retained", "local_effect": effect, "write_event": harness.observation_id}


def _proposal(harness, lead, contrast, probe):
    script = lead.get("script")
    if not isinstance(script, str) or not script.startswith("res://") or not script.endswith(".gd"):
        return None
    project = probe[0]["args"].get("project", ".")
    path = (PurePosixPath(project) / script.removeprefix("res://")).as_posix()
    ok, source = harness.observe({"tool": "read", "args": {"path": path, "limit": 180}})
    if not ok:
        return None
    context = {"instance": lead, "script_excerpt": source[:5200], "script_read": harness.observation_id,
               "observed_motion": [row for row in contrast["motion"] if row["script"] == script]}
    return harness.stage("scene_decision", context, 1, allow_incomplete=True)


def _candidate(lead, decision):
    if (not decision or decision.get("decision") != "trial" or not isinstance(decision.get("reason"), str)
            or not decision["reason"].strip()):
        return None
    value = decision.get("value")
    if type(value) in (float, int):
        value = str(value)
    if not isinstance(value, str) or len(value) > 150:
        return None
    if "sensor" not in lead:
        if not re.search(r"period|phase|duration|delay|cycle|speed|frequency", lead["property"], re.I):
            return None
        number = float(value)
        if not math.isfinite(number) or not min(lead["peer_values"]) <= number <= max(lead["peer_values"]):
            return None
    return {"tool": "set_observed_value", "args": {"path": lead["path"], "value": value,
                                                     "anchor": lead["declaration"]["anchor"]}}


def trial_contrasts(harness, contrast, allowance):
    """At most one judgment per asset. A later edit invalidates its earlier anchor."""
    tools = harness.modules.tools
    editor = tools.get("set_observed_value")
    if (not editor or not editor.writable or editor.contextual or not editor.single_destination
            or "set_observed_value" in harness.modules.disabled or "scene_decision" not in harness.modules.roles
            or not harness.write_journal or not harness.modules.roles["repair"].writable):
        return []
    leads = {row["path"]: row for row in contrast["leads"] if row.get("declaration", {}).get("anchor")}
    if len(leads) < 2:
        return []
    reserve = sum(row["tool"] in harness.modules.replay_tools for row in harness.frozen_checks)
    results = []
    for path in sorted(leads)[:min(3, allowance)]:
        lead = leads[path]
        probe = harness.contrast_probes.get(lead["observation_id"])
        if probe is None or not harness.task.writable(path):
            continue
        report = {key: lead[key] for key in ("path", "object", "property", "observation_id")}
        try:
            decision = _proposal(harness, lead, contrast, probe)
            report.update(decision=decision, status="deferred")
            change = _candidate(lead, decision)
            limit = harness.limits.native_calls
            if change and (limit is None or limit - harness.native_calls > reserve):
                report.update(_trial(harness, lead, change, probe))
        except (ValueError, OSError, TypeError, KeyError, OverflowError) as exc:
            report.update(status="rejected", reason=str(exc)[:300])
        harness.log("scene_trial", **report)
        results.append(report)
    return results
