"""Review distinct progression leads in isolation, inside the ordinary repair journal."""

import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import re
from tempfile import TemporaryDirectory

from .contact_margin import measured_margin, peer_timing
from .cycle_origin import changed_origin, start_control
from .evidence_graph import request_key
from .objectives import Option, adjudicate
from .owner_trial import _assert_footprint
from .public_context import mechanic_passages
from .replay import samples, scene_path
from .scene_contrast import _motion, _span, same_point
from .staging import copy_tree
from .workspace import IGNORED, Workspace


def _effect(lead, spec, baseline, output, control=None):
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
        if not control:
            return None
        for left, right in zip(before, after, strict=True):
            if left["node"] == lead["sensor"] and left["property"] == "ray_hit":
                # Multiple platforms can share one collider. Match the selected world position as well.
                if (left.get("value") is False and right.get("value") is True
                        and right["node"] == left["node"] and right["property"] == left["property"]
                        and right.get("hit_node") == control["hit_node"]
                        and same_point(left.get("origin_world"), lead["sensor_world"])
                        and same_point(right.get("origin_world"), control["point"])):
                    return {"sensor_support": right["hit_node"], "tick": right["physics_tick"],
                            "point": right["origin_world"], "control_id": control["control_id"]}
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
    result = {"changed_trajectory": new}
    if control and "origin_test" in control:
        shift = changed_origin(old, new)
        if not shift:
            return None
        result["origin_shift"] = shift
    if control and "margin_model" in control:
        gain = measured_margin(old, new, control["margin_model"])
        if not gain:
            return None
        result["arrival_margin_ticks"] = gain
    if control and "reference_span_per_second" in control:
        rate = control["reference_span_per_second"]
        before_error = abs(_span(old) / lead["measured"] / rate - 1)
        after_error = abs(_span(new) / control["value"] / rate - 1)
        if after_error > 0.1 or after_error >= before_error:
            return None
        result["rate_error"] = [before_error, after_error]
    return result


def _trial(harness, lead, change, probe, control):
    spec, baseline = probe
    with TemporaryDirectory(prefix="scene-trial-") as folder:
        root = Path(folder) / "project"
        copy_tree(harness.workspace.root, root, omit_names=IGNORED)
        branch = Workspace(root, can_write=harness.task.writable)
        ok, result = harness.observe(change, writable=True, trial_workspace=branch)
        if not ok:
            return {"status": "rejected", "reason": result[:300]}
        ok, output = harness.observe(spec, trial_workspace=branch, operation_timeout=harness.remaining() / 2)
        effect = _effect(lead, spec, baseline, output, control) if ok else None
        if not effect:
            return {"status": "unconfirmed"}
        _assert_footprint(harness.workspace, branch, lead["path"])
        with branch.path(lead["path"]).open("rb") as stream:
            tested_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        # Reapply through the original version-bound editor so rollback and graph invalidation stay intact.
        ok, result = harness.observe(change, writable=True)
        if not ok:
            return {"status": "rejected", "reason": result[:300]}
        return {"status": "retained", "scope": "local", "candidate_role": "proposal",
                "local_effect": effect, "write_event": harness.observation_id,
                "tested_sha256": tested_digest}


def _requirements(harness):
    """Read the public progression document once for all pending instance decisions."""
    for ref in getattr(harness.task, "progression", ()):
        if not isinstance(ref, dict) or not isinstance(ref.get("document"), str):
            continue
        if getattr(harness.task, "benchmark", None) == "project":
            # The task prompt may live outside the candidate. Never look up
            # another workspace file just because it shares the prompt's name.
            return {"document": ref["document"], "origin": "task_prompt"}, list(
                enumerate(harness.task.prompt[:96000].splitlines(), 1))
        line = ref.get("line")
        start = max(1, line - 55) if type(line) is int else 1
        ok, output = harness.observe({"tool": "read", "args": {"path": ref["document"],
                                                               "start": start, "limit": 115}})
        if ok:
            rows = [(int(m[1]), m[2]) for row in output.splitlines() if (m := re.match(r"^(\d+): (.+)", row))]
            return {"document": ref["document"], "observation_id": harness.observation_id}, rows
        break
    return {}, []


def _single_hypothesis(lead, motions, source, *, guided=False):
    """A physical contrast gets one intervention. The reviewer can always abstain.

    Keep the raw discovery intact so later review can still see all alternatives.
    """
    controls = lead["supported_controls"]
    if "rate_match" in lead or "margin_option" in lead:
        # A clock from an unrelated actor can fit the excursion perfectly.
        # Expose competing priors; never turn a kinematic fit into a requirement.
        defaults = lead.get("declaration", {}).get("defaults", [])
        corroborated = []
        for row in controls:
            paths = set()
            for item in defaults:
                try:
                    if item.get("path") and float(item["value"]) == row["value"]:
                        paths.add(item["path"])
                except (ValueError, TypeError, KeyError, OverflowError):
                    continue
            if len(paths) >= 2 and row.get("peer_count", 0) > 0:
                corroborated.append({"control_id": row["control_id"], "sources": sorted(paths)})
        return {**lead, "trial_basis": {"corroborated_defaults": corroborated,
                "prediction": "Compare tolerance to arrival jitter, inherited timing and travel speed. "
                              "No sampled rate establishes a required arrival time. Choose one ID or abstain."}}
    windows = lead.get("windows", {})
    before = [row for row in controls if "before_takeoff" in row]
    if len(windows) != 1 or len(before) != 1:
        return lead
    name, duration = next(iter(windows.items()))
    script = "\n".join(line.split("#", 1)[0] for line in source.splitlines())
    if (not re.search(r"\bget_overlapping_bodies\s*\(", script)
            or not re.search(r"\b\w+\s*=\s*" + re.escape(name) + r"\b", script)):
        return lead
    carrier = before[0]["before_takeoff"]["approach_to"]
    for row in motions:
        if row["path"] != lead["path"] or row["node"] != carrier:
            continue
        values = row["tick_value"]
        hz = row.get("ticks_per_second", 0)
        if hz <= 0 or len(values) < 5:
            continue
        elapsed = (values[-1][0] - values[0][0]) / hz
        cycles = [v for key, v in row["values"].items() if key in ("period", "cycle_seconds", "cycle_duration")]
        if (len(cycles) != 1 or not 0 < elapsed <= duration or abs(elapsed - cycles[0]) > 1 / hz
                or abs(values[-1][1] - values[0][1]) > 0.05 * _span(row)):
            continue
        basis = {"prediction": "Contact before takeoff can survive one measured carrier cycle. Check the script or abstain.",
                 "observed_cycle_seconds": elapsed, "window_seconds": duration, "carrier": carrier}
        if guided:
            # A continuously refreshed timer starts counting down when the rider
            # leaves the trigger. Prefer the last verified stationary support on
            # the connected approach to minimize the unprotected walk.
            approach = before[0]["before_takeoff"]
            edge = [c for c in controls if "before_takeoff" not in c
                    and same_point(c.get("point"), approach.get("takeoff"))]
            if len(edge) == 1 and edge[0].get("hit_node"):
                before = [{**edge[0], "before_takeoff": {**approach, "point": edge[0]["point"]}}]
                basis.update(prediction="Minimize time from last supported contact to boarding. "
                                        "Confirm that contact refreshes the window or abstain.",
                             placement="supported_takeoff")
        return {**lead, "supported_controls": before, "trial_basis": basis}
    return lead


def _bounded_wait(lead, motions):
    """Replace unbounded tolerance maximization when independent peers agree."""
    if "margin_option" not in lead:
        return lead
    controls = lead["supported_controls"]
    model = next((c["margin_model"] for c in controls if "margin_model" in c), None)
    actor = next((m for m in motions if m["path"] == lead["path"] and m["node"] == lead["object"]), None)
    if not actor or not model:
        return lead
    proposal = peer_timing(actor, motions, model, lead["measured"])
    if not proposal:
        return lead
    existing = next((c for c in controls if c["value"] == proposal["value"]), None)
    if existing:
        key = existing["control_id"]
        controls = [{**c, **proposal} if c is existing else c for c in controls]
    else:
        key = max(c["control_id"] for c in controls) + 1
        controls = [*controls, {**proposal, "control_id": key, "peer_count": 0}]
    return {**lead, "supported_controls": controls, "bounded_wait": key}


def _interaction_options(lead):
    """Map engine measurements to competing objectives, without exposing choices to the reader."""
    controls = lead["supported_controls"]
    if len(controls) == 1 and "origin_test" in controls[0]:
        return [Option(controls[0]["control_id"], {"start_alignment": 1.0},
                       controls[0]["origin_test"]["cycle_seconds"])]
    if "margin_option" in lead:
        model = next((c["margin_model"] for c in controls if "margin_model" in c), None)
        if not model or lead["measured"] <= 0:
            return []
        options = []
        for control in controls:
            period, key = control["value"], control["control_id"]
            if period <= lead["measured"]:
                continue
            gains = {"landing_tolerance": model["original_ticks"] * (period / lead["measured"] - 1)}
            if "bounded_wait" in lead and key != lead["bounded_wait"]:
                gains = {}
            for match, objective in (("rate_match", "travel_speed"), ("motion_match", "synchrony")):
                if lead.get(match, {}).get("control_id") == key:
                    gains[objective] = 1.0
            if gains:
                options.append(Option(key, gains, period))
        return options
    basis = lead.get("trial_basis", {})
    if "sensor" in lead and isinstance(basis, dict) and "observed_cycle_seconds" in basis:
        return [Option(c["control_id"], {"ground_contact": 1.0}, basis["observed_cycle_seconds"])
                for c in controls if "before_takeoff" in c]
    return []


def _proposal(harness, lead, contrast, probe, requirement):
    script = lead.get("script")
    if not isinstance(script, str) or not script.startswith("res://") or not script.endswith(".gd"):
        return lead, None
    project = probe[0]["args"].get("project", ".")
    path = (PurePosixPath(project) / script.removeprefix("res://")).as_posix()
    ok, source = harness.observe({"tool": "read", "args": {"path": path, "limit": 180}})
    if not ok:
        return lead, None
    read_id = harness.observation_id
    guided = (getattr(harness, "guided_repair", False) and bool(requirement)
              and "interaction_objective" in harness.modules.roles)
    lead = _single_hypothesis(lead, contrast["motion"], source, guided=guided)
    if (requirement and "interaction_objective" in harness.modules.roles
            and (origin := start_control(lead, contrast["motion"]))):
        lead = {**lead, "supported_controls": [origin],
                "trial_basis": {"prediction": "Change the starting end only. Preserve travel limits and return time."}}
    # The carrier that links a trigger to its owner may use a different script.
    # Match its scene as well as its node path to avoid cross-scene collisions.
    carriers = {row["before_takeoff"]["approach_to"] for row in lead["supported_controls"]
                if "before_takeoff" in row}
    context = {"instance": lead, "script_excerpt": source[:5200], "script_read": read_id,
               "observed_motion": [row for row in contrast["motion"] if row["script"] == script
                                   or (row["path"] == lead["path"] and row["node"] in carriers)]}
    if requirement:
        context["public_mechanic"] = requirement
        if guided:
            lead = _bounded_wait(lead, contrast["motion"])
        options = _interaction_options(lead)
        if options:
            # Keep only observed facts. The constructor above, not the language
            # model, owns parameter values and the mapping from intents to edits.
            facts = {k:lead[k] for k in ("path", "object", "property", "observation_id", "sensor")
                     if k in lead}
            if "origin_test" in lead["supported_controls"][0]:
                facts.update(distinct_start_phase=True, common_peer_and_inherited_phase=True,
                             complete_cycle_observed=True, preserve_tempo_and_travel=True)
            elif "sensor" in lead:
                facts.update(sensor_supported=False, supported_approach=True,
                             cycle_fits_window=True)
            else:
                facts.update(shorter_cycle_than_peers=True, measured_reversal=True)
            # The script is a numbered read. Keep the behavior but omit exposed
            # authoring defaults from this role's context. Original reads remain
            # available to the editor and to the post-trial review.
            logic = "\n".join(line for line in source.splitlines()
                              if not re.search(r"@export\w*\b", line))
            question = {"mechanism": facts, "script_excerpt": logic[:5200], "script_read": read_id,
                        "public_mechanic": requirement}
            selected = adjudicate(harness, question, options)
            if selected is not None:
                return lead, selected
    return lead, harness.stage("scene_decision", context, 1, allow_incomplete=True)


def _selected_control(lead, decision):
    """Resolve the local ID on this lead only. A malformed ID cannot fall through to a literal."""
    if not decision or decision.get("decision", "trial") != "trial":
        return None
    if "control_id" in decision:
        choice = decision["control_id"]
        if type(choice) is not int:
            return None
        return next((row for row in lead.get("supported_controls", []) if row["control_id"] == choice), None)
    if "sensor" not in lead:
        return None
    # Accept legacy literal proposals only when they already select a measured point.
    literal = decision.get("value")
    match = re.fullmatch(r"Vector([23])\(([^()]+)\)", literal.strip()) if isinstance(literal, str) else None
    if match and len(literal) <= 150:
        try:
            components = [float(v) for v in match[2].split(",")]
        except ValueError:
            return None
        if len(components) == int(match[1]):
            return next((row for row in lead["supported_controls"]
                         if same_point(components, row["world_delta_from_owner"])), None)
    return None


def _candidate(lead, decision, control=None):
    if (not decision or decision.get("decision") != "trial" or not isinstance(decision.get("reason"), str)
            or not decision["reason"].strip()):
        return None
    if "control_id" in decision and control is None:
        return None
    if "trial_basis" in lead and control is None:
        return None
    if "sensor" in lead:
        if control is None:
            return None
        delta = control["world_delta_from_owner"]
        value = f"Vector{len(delta)}({', '.join(map(str, delta))})"
    else:
        value = control["value"] if control is not None else decision.get("value")
    if type(value) in (float, int):
        value = str(value)
    if not isinstance(value, str) or len(value) > 150:
        return None
    if "sensor" not in lead:
        measured_origin = control and "origin_test" in control
        if not measured_origin and not re.search(r"period|phase|duration|delay|cycle|speed|frequency", lead["property"], re.I):
            return None
        number = float(value)
        if not math.isfinite(number):
            return None
        if not min(lead["peer_values"]) <= number <= max(lead["peer_values"]):
            if (not control or not ({"reference_span_per_second", "margin_model", "origin_test"} & control.keys())
                    or control != _selected_control(lead, decision)):
                return None
    return {"tool": "set_observed_value", "args": {"path": lead["path"], "value": value,
                                                     "anchor": lead["declaration"]["anchor"]}}


def _eligible_leads(harness, contrast):
    tools = harness.modules.tools
    editor = tools.get("set_observed_value")
    if (not editor or not editor.writable or editor.contextual or not editor.single_destination
            or "set_observed_value" in harness.modules.disabled or "scene_decision" not in harness.modules.roles
            or not harness.modules.roles["repair"].writable):
        return {}
    # Prioritize independent observations over file names. A solitary actionable
    # lead can still be supported by several comparison actors.
    def support(row):
        motion = row.get("motion_match", {})
        peers = max((c.get("peer_count", 0) for c in row.get("supported_controls", [])), default=0)
        return len(set(motion.get("observations", ()))), peers

    leads = {}
    for row in sorted(contrast["leads"], key=support, reverse=True):
        if (row.get("declaration", {}).get("anchor") and row["observation_id"] in harness.contrast_probes
                and harness.task.writable(row["path"])):
            leads.setdefault(row["path"], row)
    return leads


def trial_slots(harness, contrast):
    count = len(_eligible_leads(harness, contrast))
    return min(count, 3)


def trial_contrasts(harness, contrast, allowance):
    """At most one judgment per asset. A later edit invalidates its earlier anchor."""
    leads = _eligible_leads(harness, contrast)
    if not leads or not harness.write_journal:
        return []
    checks = [request_key(row) for row in harness.frozen_checks if row["tool"] in harness.modules.replay_tools]
    reserve = len(set(checks)) if harness.reflection_policy.share_observations else len(checks)
    if getattr(harness, "guided_repair", False):
        reserve = max(reserve, harness.verification_reserve())
    results = []
    document, lines = _requirements(harness) if allowance > 0 else ({}, [])
    for path in list(leads)[:min(3, allowance)]:
        lead = leads[path]
        probe = harness.contrast_probes.get(lead["observation_id"])
        report = {key: lead[key] for key in ("path", "object", "property", "observation_id")}
        for key in ("motion_match", "rate_match", "margin_option"):
            if key in lead:
                report[key] = lead[key]
        try:
            limit = harness.limits.native_calls
            if limit is not None and limit - harness.native_calls <= reserve:
                # Do not pay for a model decision whose trial cannot execute.
                report.update(status="deferred", reason="remaining engine calls reserved for frozen checks")
                harness.log("scene_trial", **report)
                results.append(report)
                continue
            identities = [PurePosixPath(lead.get("script") or "").stem, lead["object"].rsplit("/", 1)[-1],
                          lead["property"], lead.get("sensor", "").rsplit("/", 1)[-1]]
            excerpts = mechanic_passages(lines, identities)
            if excerpts:
                report["public_mechanic"] = {**document, "passages": excerpts}
            lead, decision = _proposal(harness, lead, contrast, probe, report.get("public_mechanic"))
            if "trial_basis" in lead:
                report["trial_basis"] = lead["trial_basis"]
            report.update(decision=decision, status="deferred")
            control = _selected_control(lead, decision)
            change = _candidate(lead, decision, control)
            if control is not None:
                report["selected_control"] = control
            if change and (limit is None or limit - harness.native_calls > reserve):
                report.update(_trial(harness, lead, change, probe, control))
            elif change:
                report["reason"] = "remaining engine calls reserved for frozen checks"
            elif not decision:
                report["reason"] = "no decision received"
            elif decision.get("rejection"):
                report["reason"] = decision["rejection"]
            elif decision.get("decision") == "keep":
                report["reason"] = "reviewer retained the original declaration"
            else:
                report["reason"] = "proposal did not resolve to an admissible value for this declaration"
        except (ValueError, OSError, TypeError, KeyError, OverflowError) as exc:
            report.update(status="rejected", reason=str(exc)[:300])
        harness.log("scene_trial", **report)
        results.append(report)
    return results
