"""Review measured component discrepancies separately, then try one bounded edit at a time."""

import ast
import hashlib
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from . import paired_readers, spatial_readers
from .owner_trial import _assert_footprint
from .public_context import mechanic_passages
from .scene_trials import _requirements
from .staging import copy_tree
from .startup_flow import _METHOD, _number, _path
from .transition_window import coupled_timers
from .workspace import IGNORED, Workspace


def _binding(item, lines, call):
    """Map visible caller arguments to the receiver parameters by position, never by sample value."""
    number, header = item["receiver_method"]
    old = lines[number-1]
    method = _METHOD.match(old)
    if not method or old.strip() != header or not old.endswith(":"):
        return
    expr = ast.parse(call, mode="eval").body
    if not isinstance(expr, ast.Call) or not isinstance(expr.func, ast.Attribute) or expr.keywords:
        return
    params = [p.partition(":")[0].strip() for p in method[2].split(",")]
    if (method[1] != expr.func.attr or len(expr.args) != len(params)
            or len(set(params)) != len(params) or not all(p.isidentifier() for p in params)):
        return
    sources = {}
    for arg, name in zip(expr.args, params):
        parts = _path(arg)
        if parts:
            origin = ".".join(parts).removeprefix("self.")
            sources[origin] = name if origin not in sources else None
    body = []
    for line in lines[number:]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            break
        body.append(line)
    if not body:
        return
    indent = body[0][:-len(body[0].lstrip())]
    bindings = []
    for delta in item["differences"]:
        field = delta["field"]
        if (not field.isidentifier() or field.startswith("_")
                or not any(re.match(r"^(?:@export\s+)?var\s+"+field+r"\b", s) for s in lines)
                or any(re.match(r"\s*(?:var\s+|self\.)?"+field+r"\s*[:+*/-]?=(?!=)", s) for s in body)):
            return
        # Godot sorts dictionary keys in the wire format. Preserve the order of
        # the constructor arguments from the original declaration separately.
        keys = delta.get("input_order", list(delta["inputs"]))
        values = [sources.get(key) for key in keys]
        if not values or None in values or len(values) != len(set(values)):
            return
        assignment = values[0]
        if len(values) > 1:
            ctor = re.match(r"(Vector([234])i?)\s*\(", delta["earlier_write"][1])
            if not ctor or len(values) != int(ctor[2]):
                return
            assignment = ctor[1] + "(" + ", ".join(values) + ")"
        lhs = "self."+field if field in params else field
        bindings.append(indent+lhs+" = "+assignment)
    if bindings:
        return dict(path=item["script"], start=number, old=old, new="\n".join([old, *bindings]))


def _windows(sample):
    """Bounds on successive visible intervals, without treating sample ticks as event times."""
    rows = sample["samples"]
    changes = [(left[0], right[0], right[3]) for left, right in zip(rows, rows[1:]) if left[3] != right[3]]
    if len(changes) < 3 or changes[0][2] != changes[2][2]:
        return
    return [[b[0]-a[1], b[1]-a[0]] for a, b in zip(changes[:2], changes[1:3])]


def _schedule(item, lines, owner, call, baseline):
    """Consider sequencing only when the first visible interval is demonstrably shorter."""
    if not baseline or not baseline.get("both_advanced_before_first_change"):
        return
    bounds = _windows(baseline)
    if not bounds or bounds[0][1] >= bounds[1][0]:
        return
    ref = re.match(r"(?:self\.)?(\w+)\.\w+\(", call)
    if not ref:
        return
    now = coupled_timers("\n".join(lines), owner, ref[1])
    if not now or any(now[k] != baseline[k] for k in ("action", "read", "counters")):
        return
    _, _, first, second, _ = now["source_lines"]
    if second != first+1 or first < 2:
        return
    guard, capped, old = lines[first-2:second]
    outer, inner = (s[:-len(s.lstrip())] for s in (old, capped))
    if not outer or not inner.startswith(outer) or not guard.startswith(outer+"if "):
        return
    return dict(path=item["script"], start=second, old=old,
                new=outer+"else:\n"+inner+old.strip())


def _matches(item, output):
    rows = json.loads(output)["observations"]
    for delta in item["differences"]:
        hits = [r for r in rows if r.get("node") == item["node"] and r.get("property") == delta["field"]
                and r.get("step") == 0 and r.get("physics_tick") == 0]
        if len(hits) != 1:
            return
        value = hits[0].get("value")
        keys = delta.get("input_order", list(delta["inputs"]))
        expected = [delta["inputs"][key] for key in keys]
        if isinstance(value, str) and value.startswith("(") and value.endswith(")") and len(value) <= 160:
            value = [float(v) for v in value[1:-1].split(",")]
        observed = value if isinstance(value, list) else [value]
        if len(observed) != len(expected) or not all(
                _number(a) and _number(b) and math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-6)
                for a, b in zip(observed, expected)):
            return
    return {"matched_fields": [d["field"] for d in item["differences"]]}


def _consumers(owner, call, fields):
    """Include external readers of the component's saved state, not just its local methods."""
    match = re.match(r"(?:self\.)?(\w+)\.\w+\(", call)
    if not match:
        return []
    ref = re.compile(r"\b"+re.escape(match[1])+r"\.("+"|".join(map(re.escape, fields))+r")\b")
    hits = []
    for number, line in enumerate(owner.splitlines()[:4000], 1):
        if not line.lstrip().startswith("#") and ref.search(line):
            hits.append([number, line.strip()[:240]])
            if len(hits) == 6:
                break
    return hits


def _review(harness, context, passages, timing, slots):
    """Keep rule references distinct from line numbers in source and stack traces."""
    if slots < 1 or timing and not passages:
        return {"test": False, "reason": "Insufficient budget or public evidence"}, 0
    codes = {f"R{i+1}": p for i, p in enumerate(passages)}
    decision = dict(context, public_rules={k:p["excerpt"] for k, p in codes.items()})
    for turn in range(min(2, slots)):
        answer = harness.stage("component_decision", decision, 1, allow_incomplete=True) or {}
        if answer.get("test") is not True or not timing:
            return answer, turn+1
        key = answer.get("rule_id")
        if isinstance(key, str) and key in codes:
            return {**answer, "cited_rule": codes[key]}, turn+1
        decision["correction"] = ("Choose a public_rules key from "+", ".join(codes)+
                                  " for rule_id, or decline the experiment. Source line numbers are not rule IDs.")
    return {"test": False, "reason": "No valid public rule reference", "last_reply": answer}, turn+1


def _timing_effect(before, after):
    if not after or after["both_advanced_before_first_change"]:
        return
    old, new = _windows(before), _windows(after)
    if not old or not new or new[0][1] <= old[0][1] or max(x[0] for x in new) > min(x[1] for x in new):
        return
    def states(sample):
        rows = sample["samples"]
        return [rows[0][3]] + [b[3] for a, b in zip(rows, rows[1:]) if a[3] != b[3]]
    if states(before)[:4] == states(after)[:4]:
        return {"prior_interval_bounds": old, "tested_interval_bounds": new, "samples": after["samples"]}


def _reader_evidence(harness, item, output, spatial, passages):
    """Show discriminating results to the reviewer before authorizing a live write."""
    event = harness.observation_id
    if spatial:
        effect = spatial_readers.restored(item, spatial_readers.summarize(item, output))
        if effect:
            return dict(observation_id=event, effect=effect,
                        projected_coverage=spatial_readers.coverage(harness, item, effect))
        return
    after = paired_readers.summarize(item, output)
    supported = {}
    for i, passage in enumerate(passages):
        effect = paired_readers.restored(item, after, passage["excerpt"])
        if effect:
            supported[f"R{i+1}"] = effect
    if supported:
        changed = [dict(tick=t, scalar=v, before=a, trial=b)
                   for (t, v, a), (_, _, b) in zip(item["measurement"]["samples"], after["samples"])
                   if a != b]
        return dict(observation_id=event, distinct_numeric_matches=supported,
                    changed_readings=changed[:8], unchanged_scalar_samples=len(after["samples"]))


def _measure(harness, item, edit, timing, context, passages):
    path = item["script"]
    experiment = context["experiment"]
    spatial = experiment == "spatial_origin"
    reader = experiment == "shared_input"
    with TemporaryDirectory(prefix="component-trial-") as temp:
        root = Path(temp)/"copy"
        copy_tree(harness.workspace.root, root, omit_names=IGNORED)
        branch = Workspace(root, can_write=harness.task.writable)
        change = {"tool": "edit", "args": edit}
        ok, message = harness.observe(change, writable=True, trial_workspace=branch)
        if not ok:
            return {"status": "rejected", "reason": message[:220]}
        if spatial:
            replay = harness.spatial_request
        elif reader:
            replay = harness.reader_request
        else:
            replay = harness.transition_request[0] if timing else harness.startup_request
        ok, output = harness.observe(replay, trial_workspace=branch, operation_timeout=harness.remaining()/3)
        if not ok:
            return {"status": "unconfirmed", "reason": output[:220]}
        if spatial or reader:
            effect = _reader_evidence(harness, item, output, spatial, passages)
        elif timing:
            _, info, summarize = harness.transition_request
            effect = _timing_effect(timing, summarize(info, output))
        else:
            effect = _matches(item, output)
        if not effect:
            return {"status": "unconfirmed"}
        _assert_footprint(harness.workspace, branch, path)
        tested = hashlib.sha256(branch.path(path).read_bytes()).hexdigest()
        return {"status": "measured", "local_effect": effect, "tested_sha256": tested}


def _commit_trial(harness, item, edit, digest, report):
    path = item["script"]
    source = harness.workspace.path(path, writing=True)
    if hashlib.sha256(source.read_bytes()).digest() != digest:
        return {"status": "rejected", "reason": "Source changed during the isolated experiment."}
    if report["experiment"] == "spatial_origin" and spatial_readers.proposal(harness.workspace, item) != edit:
        return {"status": "rejected", "reason": "The caller or proposal changed during review."}
    # Preserve only the witnessed calls. Other edits in the caller stay independent.
    if "caller" in item:
        sites = [item["site"]] if "site" in item else [item["distance"], *item.get("mirrored", [])]
        lines = harness.workspace._text(harness.workspace.path(item["caller"])).splitlines()
        cleaned = [line.strip() for line in lines]
        refs = [cleaned[n-1] for n, text in sites if 0 < n <= len(lines)
                and cleaned[n-1].startswith(text) and cleaned.count(cleaned[n-1]) == 1]
        if refs:
            report["source_sites"] = {item["caller"]: refs}
    ok, output = harness.observe({"tool":"edit", "args":edit}, writable=True)
    if not ok:
        return {"status": "rejected", "reason": output[:200]}
    if hashlib.sha256(source.read_bytes()).hexdigest() != report["tested_sha256"]:
        return {"status": "superseded", "reason": "Saved content differs from the isolated trial."}
    return {"status": "retained", "scope": "local", "candidate_role": "proposal",
            "write_event": harness.observation_id}


def _decide(harness, item, edit, timing, digest, context, excerpts, report, allowance):
    # A binding or schedule can change lifecycle behavior. Review those first.
    # Pure reader candidates have a bounded observation-only replay, so the
    # same review call can inspect the counterexample on the disposable copy.
    measured_first = report["experiment"] in ("shared_input", "spatial_origin")
    report["proposed_edit"] = edit
    if measured_first:
        result = _measure(harness, item, edit, timing, context, excerpts)
        if result["status"] != "measured":
            report.update(result)
            return 0
        context["isolated_result"] = report["isolated_result"] = result["local_effect"]
        report["tested_sha256"] = result["tested_sha256"]
    choice, used = _review(harness, context, excerpts, bool(timing) or measured_first, allowance)
    report["decision"] = choice
    if choice.get("test") is not True:
        return used
    if not measured_first:
        report.update(_measure(harness, item, edit, timing, context, excerpts))
        if report["status"] != "measured":
            return used
    elif report["experiment"] == "shared_input":
        effect = report["isolated_result"]["distinct_numeric_matches"].get(choice["rule_id"])
        if not effect:
            report.update(status="unconfirmed", reason="The cited passage does not match this replay.")
            return used
        report["local_effect"] = effect
    else:
        report["local_effect"] = report["isolated_result"]["effect"]
    report.update(_commit_trial(harness, item, edit, digest, report))
    return used


def trial_components(harness, diagnosis, allowance):
    """Require a reviewer decision and matched replay for each intervention."""
    if (not harness.write_journal or not harness.write_journal.can_restore
            or "component_decision" not in harness.modules.roles or not harness.modules.roles["repair"].writable
            or any(t in harness.modules.disabled or t in harness.modules.tools for t in ("read", "edit"))):
        return []
    scene = harness.startup_request["args"]["scene"] if harness.startup_request else None
    items = [e for e in diagnosis.get("startup_comparisons", [])
             if e["scene"] == scene and e["observation_id"] == harness.startup_origin]
    tasks = [(item, None) for item in items]
    reader = diagnosis.get("reader_consistency")
    if reader and harness.reader_request:
        tasks.append((reader, None))
    origin = diagnosis.get("spatial_consistency")
    if origin and harness.spatial_request:
        tasks.append((origin, None))
    window = diagnosis.get("transition_window")
    if (window and harness.transition_request
            and window.get("counter_uses", {}).get("status", "none_found") == "none_found"):
        tasks += [(item, window) for item in items
                  if item["script"] == window["script"] and item["node"] == window["node"]]
    document, rules = _requirements(harness)
    reports = []
    for item, timing in tasks:
        limit = harness.limits.native_calls
        if (allowance < 1 or harness.remaining() < 15 or
                (limit is not None and limit-harness.native_calls <= max(1, harness.verification_reserve()))):
            harness.log("component_deferred", path=item["script"], slots=allowance,
                        free_native=None if limit is None else limit-harness.native_calls,
                        reserved_native=harness.verification_reserve())
            break
        path = item["script"]
        consistency = item is reader
        spatial = item is origin
        experiment = ("spatial_origin" if spatial else "shared_input" if consistency
                      else "activation" if timing else "binding")
        report = {"path": path, "node": item["node"], "observation_id": item["observation_id"],
                  "experiment": experiment, "status": "declined"}
        try:
            if not path.endswith(".gd") or not harness.task.writable(path):
                continue
            ws = harness.workspace
            source = ws.path(path, writing=True)
            digest = hashlib.sha256(source.read_bytes()).digest()
            lines = ws._text(source).splitlines()
            readers = []
            if spatial:
                edit = spatial_readers.proposal(ws, item)
            elif consistency:
                current = paired_readers.paired_readers("\n".join(lines), {item["field"]: 0})
                if not current or any(item.get(k) != v for k, v in current.items()):
                    continue
                edit = dict(path=path, start=item["line"], old=item["old"], new=item["new"])
            else:
                owner = ws._text(ws.path(item["caller"]))
                call = owner.splitlines()[item["site"][0]-1].strip()
                if call != item["site"][1]:
                    continue
                edit = _schedule(item, lines, owner, call, timing) if timing else _binding(item, lines, call)
                readers = _consumers(owner, call, [row["field"] for row in item["differences"]])
            if not edit:
                continue
            excerpts = mechanic_passages(rules, [Path(path).stem, item["node"].rsplit("/", 1)[-1]])
            if (timing or consistency or spatial) and not excerpts:
                continue
            ok, excerpt = harness.observe({"tool":"read", "args":{"path": path, "start": max(1, edit["start"]-75),
                                                                  "limit": 125}})
            if not ok:
                continue
            context = dict(experiment=report["experiment"], component=item, proposed_edit=edit,
                           source=excerpt[:7500], source_observation=harness.observation_id,
                           caller_field_uses=readers, public_document=document)
            if timing:
                context.update(timing=timing, first_two_interval_bounds_in_ticks=_windows(timing))
            allowance -= _decide(harness, item, edit, timing, digest, context, excerpts, report, allowance)
        except (OSError, ValueError, KeyError, TypeError, IndexError, SyntaxError, RecursionError, OverflowError) as exc:
            report.update(status="rejected", reason=str(exc)[:180])
        harness.log("component_trial", **report)
        reports.append(report)
    return reports
