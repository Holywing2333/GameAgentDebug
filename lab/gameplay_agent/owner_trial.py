"""Verify an asset declaration by changing it in an isolated replay candidate."""

import filecmp
import hashlib
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from . import behavior
from .evidence import replay_match
from .evidence_graph import request_key
from .replay import coordinate, observation_index, samples, scene_path
from .staging import copy_tree, tree
from .workspace import IGNORED, Workspace


DESCRIPTION = (
    'args {check_index,path,change:{tool:"set_observed_value" or "ue_set_level_value",args:{path,...}}}. '
    'Run a trusted failed target on a separate candidate, try one declared edit and replay again. '
    'Promote the verified file only if the aligned target passes and previously passing or observed peer '
    'checks are preserved. The original source and rejected files are untouched.'
)


def _trusted(harness, index):
    authority = getattr(harness, "check_authority", None)
    return authority is None or authority[index] in ("hard", "behavior")


def _applicable(harness, index, spec, output):
    if not harness.target_measured(spec, output):
        return False
    contract = getattr(harness, "contract", None)
    if contract and harness.check_authority[index] == "behavior" and spec["tool"] in harness.interactions:
        return behavior.assess(contract, spec, output, aligned=True)["authority"] == "behavior"
    return True


def opportunities(harness, rows):
    """Report what can be checked before an agent supplies a specific versioned edit."""
    registry = harness.modules
    enabled = "verify_owner_edit" in registry.tools and "verify_owner_edit" not in registry.disabled
    editors = sorted(name for name in registry.trial_editors if name not in registry.disabled
                     and (tool := registry.tools.get(name)) and tool.writable
                     and tool.single_destination and not tool.contextual)
    reserve = harness.verification_reserve()
    free = (None if harness.limits.native_calls is None
            else harness.limits.native_calls - harness.native_calls - reserve)
    candidates = []
    for i, row in enumerate(rows):
        spec = row["check"]
        name = spec["tool"]
        if (row["matched"] is not False or spec["purpose"] != "target" or not _trusted(harness, i)
                or observation_index(spec) is None or name not in registry.replay_tools
                or name in registry.disabled or name not in registry.tools):
            continue
        replay = registry.tools[name]
        if replay.contextual or replay.writable:
            continue
        affordable = [key for key in editors if free is None or
                      2 * int(replay.native) + int(registry.tools[key].native) <= free]
        candidates.append(dict(check_index=i, affordable_editors=affordable))
    return dict(enabled=enabled, editors=editors, reserved_native=reserve, free_native=free,
                failed_samples=candidates)


def _digest(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _guard(spec, row):
    return {"check": spec, "coordinate": coordinate(row)}


def _guard_result(guard, rows):
    spec = guard["check"]
    index = observation_index(spec)
    if (rows is None or index is None or index >= len(rows) or guard["coordinate"] is None
            or "value" not in rows[index] or coordinate(rows[index]) != guard["coordinate"]):
        return {"check": spec, "matched": None, "observation": "No aligned sample"}
    value = rows[index]["value"]
    return {"check": spec, "matched": replay_match(value, spec["expect"]), "observation": value}


def measure_guards(guards, outputs, observe):
    """Read derived checks from the native result already used by frozen checks."""
    readings, results = {}, []
    for guard in guards:
        spec = guard["check"]
        key = request_key(spec)
        if key not in readings:
            ok, output = outputs[key] if key in outputs else observe(spec)
            try:
                readings[key] = samples(spec["args"], output) if ok else None
            except (ValueError, TypeError, KeyError):
                readings[key] = None
        results.append(_guard_result(guard, readings[key]))
    return results


def _protect(harness, spec, before, target):
    key = request_key(spec)
    related = [(i, row) for i, row in enumerate(harness.frozen_checks) if request_key(row) == key]
    # A diagnostic threshold must not re-enter as an inferred peer constraint.
    covered = {observation_index(row) for _, row in related}
    guards = [guard for (request, _), guard in harness.guards.items() if request == key]
    for i, row in related:
        if not _trusted(harness, i):
            continue
        index = observation_index(row)
        if (index is not None and index < len(before) and "value" in before[index]
                and replay_match(before[index]["value"], row["expect"]) is True):
            guards.append(_guard(row, before[index]))
    derived = []
    for index, row in enumerate(before):
        if (index in covered or (key, index) in harness.guards or row["node"] == target["node"]
                or row["property"] != target["property"] or coordinate(row) != coordinate(target)
                or "value" not in row or type(row["value"]) not in (bool, int, float, str, type(None))):
            continue
        check = {**spec, "select": f"/observations/{index}/value", "purpose": "regression", "expect": row["value"]}
        derived.append(_guard(check, row))
    return guards, derived


def _assert_footprint(workspace, branch, changed):
    def files(root):
        return {relative.as_posix(): path for relative, path in tree(root, omit_names=IGNORED) if path.is_file()}

    old, new = files(workspace.root), files(branch.root)
    if old.keys() != new.keys():
        raise ValueError("The trial changed the set of candidate files")
    changed_paths = [path for path in old if not filecmp.cmp(old[path], new[path], shallow=False)]
    if changed_paths != [changed]:
        raise ValueError("The trial must change only the declared persistent asset")


def verify_owner_edit(harness, args, _timeout):
    """Test a registered one-declaration editor, then atomically promote its bytes."""
    index, change = args["check_index"], args["change"]
    tool = change["tool"]
    editor = harness.modules.tools.get(tool)
    if (type(index) is not int or not 0 <= index < len(harness.frozen_checks)
            or tool not in harness.modules.trial_editors or tool in harness.modules.disabled
            or not editor or not editor.writable or not editor.single_destination or editor.contextual):
        raise ValueError("Select a frozen target and an enabled single-declaration trial editor")
    spec = harness.frozen_checks[index]
    if not _trusted(harness, index):
        raise ValueError("A diagnostic observation cannot authorize promotion of an owner edit")
    target_index = observation_index(spec)
    replay_tool = harness.modules.tools.get(spec["tool"])
    if (spec["tool"] not in harness.modules.replay_tools or spec["tool"] in harness.modules.disabled
            or not replay_tool or replay_tool.writable or replay_tool.contextual
            or spec["purpose"] != "target" or target_index is None):
        raise ValueError("The target must select a scalar from an enabled native replay")
    limit = harness.limits.native_calls
    cost = 2 * int(replay_tool.native) + int(editor.native)
    if limit is not None and limit - harness.native_calls < cost + harness.verification_reserve():
        raise ValueError("The native budget cannot cover both sides of this trial and reserved checks")
    workspace = harness.workspace
    asset = workspace.path(args["path"], writing=True)
    if asset != workspace.path(change["args"]["path"]):
        raise ValueError("The trial must address the declared destination")
    path = asset.relative_to(workspace.root).as_posix()
    version = _digest(asset)
    receipt = {"check_index": index, "path": path, "asset_before": version, "applied": False}

    def replay(project):
        ok, output = harness.observe(spec, trial_workspace=project)
        if not ok:
            raise ValueError(output)
        return output

    with TemporaryDirectory(dir=harness.run, prefix="owner-trial-") as temp:
        root = Path(temp) / "candidate"
        copy_tree(workspace.root, root, omit_names=IGNORED)
        branch = Workspace(root, can_write=harness.task.writable)
        before_output = replay(branch)
        before = samples(spec["args"], before_output)
        if target_index >= len(before):
            raise ValueError("The selected target index is outside the replay result")
        target = before[target_index]
        if (target["physics_tick"] is None or "value" not in target
                or not _applicable(harness, index, spec, before_output)
                or replay_match(target["value"], spec["expect"]) is not False):
            return json.dumps({**receipt, "status": "inconclusive", "reason": "Target was not measured failing at a known tick"})
        guard_specs, derived = _protect(harness, spec, before, target)
        if any(_guard_result(guard, before)["matched"] is not True for guard in guard_specs):
            return json.dumps({**receipt, "status": "inconclusive", "reason": "A previously protected reading was not reproduced"})
        scene = scene_path(spec["args"], before_output)
        peers = sorted({row["node"] for row in before if row["property"] == target["property"]
                        and coordinate(row) == coordinate(target)})
        impact = harness.modules.trial_editors[tool](workspace, scene, change["args"], peers)
        ok, output = harness.observe(change, writable=True, trial_workspace=branch)
        if not ok:
            raise ValueError(output)
        after_output = replay(branch)
        if scene_path(spec["args"], after_output) != scene:
            return json.dumps({**receipt, "status": "inconclusive", "reason": "The replay resolved a different scene"})
        after = samples(spec["args"], after_output)
        observed = after[target_index] if target_index < len(after) else None
        guard_results = [_guard_result(guard, after) for guard in [*guard_specs, *derived]]
        receipt.update(impact=impact, before=target, after=observed, regression_checks=[
            {"select": row["check"]["select"], "expect": row["check"]["expect"],
             "matched": row["matched"], "observation": row["observation"]} for row in guard_results
        ])
        target_match = replay_match(observed["value"], spec["expect"]) if observed and "value" in observed else None
        if (target_match is None or coordinate(target) != coordinate(observed)
                or not _applicable(harness, index, spec, after_output)
                or any(row["matched"] is None for row in guard_results)):
            return json.dumps({**receipt, "status": "inconclusive"})
        if not target_match or any(row["matched"] is False for row in guard_results):
            return json.dumps({**receipt, "status": "rejected"})

        _assert_footprint(workspace, branch, path)
        if _digest(asset) != version:
            raise ValueError("The candidate asset changed during the trial")
        verified = branch.path(path)
        harness.remaining()
        harness.record_write(path, single_destination=True)
        workspace._save(asset, lambda destination: shutil.copyfile(verified, destination), replace=True)
        for guard in derived:
            harness.guards[(request_key(spec), observation_index(guard["check"]))] = guard
        receipt.update(status="verified", applied=True, asset_after=_digest(asset),
                       derived_regressions=len(derived))
        return json.dumps(receipt)
