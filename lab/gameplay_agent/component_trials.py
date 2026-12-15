"""Review measured component discrepancies separately, then try one bounded edit at a time."""

import ast
import hashlib
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory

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


def _trial(harness, item, edit, timing, digest):
    path = item["script"]
    dest = harness.workspace.path(path, writing=True)
    with TemporaryDirectory(prefix="component-trial-") as temp:
        root = Path(temp)/"copy"
        copy_tree(harness.workspace.root, root, omit_names=IGNORED)
        branch = Workspace(root, can_write=harness.task.writable)
        change = {"tool": "edit", "args": edit}
        ok, message = harness.observe(change, writable=True, trial_workspace=branch)
        if not ok:
            return {"status": "rejected", "reason": message[:220]}
        replay = harness.transition_request[0] if timing else harness.startup_request
        ok, output = harness.observe(replay, trial_workspace=branch, operation_timeout=harness.remaining()/3)
        if not ok:
            return {"status": "unconfirmed", "reason": output[:220]}
        if timing:
            _, info, summarize = harness.transition_request
            effect = _timing_effect(timing, summarize(info, output))
        else:
            effect = _matches(item, output)
        if not effect:
            return {"status": "unconfirmed"}
        _assert_footprint(harness.workspace, branch, path)
        if hashlib.sha256(dest.read_bytes()).digest() != digest:
            return {"status": "rejected", "reason": "Source changed during the isolated experiment."}
        tested = hashlib.sha256(branch.path(path).read_bytes()).hexdigest()
        ok, output = harness.observe(change, writable=True)
        if not ok:
            return {"status": "rejected", "reason": output[:200]}
        return {"status": "retained", "local_effect": effect, "tested_sha256": tested,
                "write_event": harness.observation_id}


def trial_components(harness, diagnosis, allowance):
    """Require a reviewer decision and matched replay for each intervention."""
    if (not harness.write_journal or not harness.write_journal.can_restore
            or "component_decision" not in harness.modules.roles or not harness.modules.roles["repair"].writable
            or any(t in harness.modules.disabled or t in harness.modules.tools for t in ("read", "edit"))):
        return []
    scene = harness.startup_request["args"]["scene"]
    items = [e for e in diagnosis.get("startup_comparisons", [])
             if e["scene"] == scene and e["observation_id"] == harness.startup_origin]
    tasks = [(item, None) for item in items]
    window = diagnosis.get("transition_window")
    if window and harness.transition_request:
        tasks += [(item, window) for item in items
                  if item["script"] == window["script"] and item["node"] == window["node"]]
    document, rules = _requirements(harness)
    reports = []
    for item, timing in tasks:
        limit = harness.limits.native_calls
        if (allowance < 1 or harness.remaining() < 15 or
                (limit is not None and limit-harness.native_calls <= harness.verification_reserve()+1)):
            break
        path = item["script"]
        report = {"path": path, "node": item["node"], "observation_id": item["observation_id"],
                  "experiment": "activation" if timing else "binding", "status": "declined"}
        try:
            if not path.endswith(".gd") or not harness.task.writable(path):
                continue
            ws = harness.workspace
            source = ws.path(path, writing=True)
            digest = hashlib.sha256(source.read_bytes()).digest()
            lines = ws._text(source).splitlines()
            owner = ws._text(ws.path(item["caller"]))
            call = owner.splitlines()[item["site"][0]-1].strip()
            if call != item["site"][1]:
                continue
            edit = _schedule(item, lines, owner, call, timing) if timing else _binding(item, lines, call)
            if not edit:
                continue
            excerpts = mechanic_passages(rules, [Path(path).stem, item["node"].rsplit("/", 1)[-1]])
            if timing and not excerpts:
                continue
            ok, excerpt = harness.observe({"tool":"read", "args":{"path": path, "start": max(1, edit["start"]-75),
                                                                  "limit": 125}})
            if not ok:
                continue
            context = dict(experiment=report["experiment"], component=item, proposed_edit=edit,
                           source=excerpt[:7500], source_observation=harness.observation_id,
                           public_rule={**document, "passages": excerpts})
            if timing:
                context.update(timing=timing, first_two_interval_bounds_in_ticks=_windows(timing))
            allowance -= 1
            choice = harness.stage("component_decision", context, 1, allow_incomplete=True) or {}
            report.update(decision=choice, proposed_edit=edit)
            if choice.get("test") is True and (not timing or type(choice.get("line")) is int
                    and any(x["line"] == choice["line"] for x in excerpts)):
                report.update(_trial(harness, item, edit, timing, digest))
        except (OSError, ValueError, KeyError, TypeError, IndexError, SyntaxError, RecursionError, OverflowError) as exc:
            report.update(status="rejected", reason=str(exc)[:180])
        harness.log("component_trial", **report)
        reports.append(report)
    return reports
