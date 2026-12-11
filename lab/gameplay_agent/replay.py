"""Common coordinates for observations emitted by native game replays."""

import json
from pathlib import PurePosixPath


def normalize_observe(step):
    """Keep a group of property reads within its original input step."""
    if step.get("action") == "observe" and "observe" in step and "pressed" not in step:
        # A redundant operation tag is distinct from an InputMap action with a pressed state.
        step = {field: value for field, value in step.items() if field != "action"}
    observe = step.get("observe")
    if isinstance(observe, dict):
        if step.keys() != {"observe"} or observe.keys() - {"node", "props"}:
            raise ValueError("Grouped observation objects accept props and an optional node.")
        step = {"observe": observe.get("props")}
        if "node" in observe:
            step["node"] = observe["node"]
        observe = step["observe"]
    fields = observe if isinstance(observe, list) else [observe]
    if any(isinstance(field, str) and ":" in field for field in fields):
        if not all(isinstance(field, str) and field.count(":") == 1 for field in fields):
            raise ValueError("Use a separate observation step for each node path.")
        addresses = [field.split(":", 1) for field in fields]
        nodes = {node.removeprefix("./") for node, _ in addresses}
        if len(nodes) != 1:
            raise ValueError("A grouped observation must name one scene-relative node.")
        node = nodes.pop()
        declared = step.get("node", node)
        if not isinstance(declared, str) or declared.removeprefix("./") != node:
            raise ValueError("The observation path must agree with its node field.")
        props = [prop for _, prop in addresses]
        step = {**step, "node": node, "observe": props if isinstance(observe, list) else props[0]}
    return step


def scene_path(args, output):
    """Resolve the workspace-relative scene used by a native replay."""
    scene = args["scene"]
    folder = args.get("project", ".")
    if scene.startswith("res://"):
        resolved = json.loads(output)
        folder = resolved.get("resolved_project", folder)
        scene = resolved.get("resolved_scene", scene).removeprefix("res://")
    return (PurePosixPath(folder.replace("\\", "/")) / scene).as_posix()


def samples(args, output):
    """Match each reported read to its declared step and last state-changing action."""
    expected = []
    phase = -1
    for index, raw_step in enumerate(args["steps"]):
        step = normalize_observe(raw_step)
        node = step.get("node", ".")
        if "observe" in step:
            members = step["observe"] if isinstance(step["observe"], list) else [step["observe"]]
            expected.extend((index, phase, node, member) for member in members)
        else:
            # A sampled script method still executes a call. Its return has the
            # coordinate of that action, including any other fields it returns.
            phase = index
            expected.extend((index, phase, node, f"{step['call']}(){pointer}")
                            for pointer in step.get("capture", ()))
    rows = json.loads(output)["observations"]
    result = []
    for row, (index, phase, node, prop) in zip(rows, expected, strict=True):
        if type(row["step"]) is not int or (row["step"], row["node"], row["property"]) != (index, node, prop):
            raise ValueError("Replay observation does not match its declared step")
        tick = row.get("physics_tick")
        if tick is not None and (type(tick) is not int or tick < 0):
            raise ValueError("Replay physics_tick must be a non-negative integer")
        if "value" not in row and (not isinstance(row.get("error"), str) or not row["error"]):
            raise ValueError("Replay observations must provide a value or report an unavailable read")
        reference = row.get("node_reference")
        if reference is not None and (not isinstance(reference, str) or reference != row.get("value")
                                      or not reference or reference.startswith("/") or ".." in reference.split("/")):
            raise ValueError("Replay references must name a node within the observed scene")
        result.append({**row, "phase": phase, "physics_tick": tick})
    return result


def coordinate(sample):
    """A read-only batch can share a phase; any action or wait opens a new phase."""
    tick = sample.get("physics_tick")
    if "phase" in sample and tick is not None:
        return sample["phase"], tick


def observed_after_step(args, output):
    """A replay with actions or waits needs a valid observation after one of them."""
    if all("observe" in step for step in args["steps"]):
        return True  # An initial-state check can be meaningful without a trigger.
    try:
        return any(row["phase"] >= 0 and "value" in row for row in samples(args, output))
    except (TypeError, ValueError, KeyError):
        return False
