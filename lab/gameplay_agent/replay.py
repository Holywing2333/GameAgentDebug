"""Common coordinates for observations emitted by native game replays."""

import json
from pathlib import PurePosixPath
import re

MAX_STEP_FRAMES = 7200


def normalize_read_address(value):
    """Only a reserved prefix distinguishes a singleton from a property component."""
    if isinstance(value, str):
        if value.startswith("@scene:"):
            return "." + value[len("@scene"):]
        if value.startswith("@autoload/") and ":" not in value:
            owner, separator, field = value.partition(".")
            if separator and re.fullmatch(r"@autoload/[A-Za-z_]\w*", owner) and field:
                return f"{owner}:{field}"
    return value


def observation_index(spec):
    """Return the slot selected by a native scalar check."""
    selector = spec.get("select")
    match = re.fullmatch(r"/observations/(0|[1-9]\d*)/value", selector) if isinstance(selector, str) else None
    return int(match[1]) if match else None


def observation_members(step):
    """Resolve each ordered property read to a scene-relative node path."""
    values = step["observe"]
    members = values if isinstance(values, list) else [values]
    result = []
    for member in members:
        if not isinstance(member, str):
            raise ValueError("Supply a gameplay property name.")
        node, separator, prop = member.partition(":")
        result.append((node, prop) if separator else (step.get("node", "."), member))
    return result


def _normalize_observe(step):
    """Keep a group of property reads within its original input step."""
    if step.get("action") == "observe" and "observe" in step and "pressed" not in step:
        # A redundant operation tag is distinct from an InputMap action with a pressed state.
        step = {field: value for field, value in step.items() if field != "action"}
    observe = step.get("observe")
    if isinstance(observe, list) and len(observe) == 1 and isinstance(observe[0], dict) and step.keys() == {"observe"}:
        observe = observe[0]
    if isinstance(observe, dict):
        names = observe.keys() & {"observe", "props"}
        if step.keys() != {"observe"} or len(names) != 1 or observe.keys() - {"node", *names}:
            raise ValueError("Grouped observation objects accept props and an optional node.")
        step = {"observe": observe[next(iter(names))]}
        if "node" in observe:
            step["node"] = observe["node"]
        observe = step["observe"]
    # @scene alone reads the current resource path. Only the address part
    # of @scene:field (or an explicit node) denotes the scene root.
    default_root = step.get("node") == "."
    if step.get("node") == "@scene":
        step = {**step, "node": "."}
    fields = [normalize_read_address(v) for v in (observe if isinstance(observe, list) else [observe])]
    if any(isinstance(field, str) and ":" in field for field in fields):
        # The scene path belongs to the running scene even when the other
        # members explicitly name different nodes. No step or sample is added.
        if "node" not in step or default_root:
            fields = [".:@scene" if field == "@scene" else field for field in fields]
        if not all(isinstance(field, str) and field.count(":") == 1 for field in fields):
            raise ValueError('Use a separate observation step for each node path or address every field, '
                             'e.g. {"observe":[".:field","@autoload/Name:field"]}.')
        addresses = [(node.removeprefix("./"), prop)
                     for node, prop in (field.split(":", 1) for field in fields)]
        # With every property explicitly addressed, "." is only the unused
        # default. Keep rejecting competing non-root paths and mixed forms.
        if default_root:
            step = {key: value for key, value in step.items() if key != "node"}
        nodes = {node for node, _ in addresses}
        if len(nodes) > 1:
            if "node" in step:
                raise ValueError("Omit node when a grouped observation addresses several scene nodes.")
            return {**step, "observe": [f"{node}:{prop}" for node, prop in addresses]}
        node = nodes.pop()
        declared = step.get("node", node)
        if not isinstance(declared, str) or declared.removeprefix("./") != node:
            raise ValueError("The observation path must agree with its node field.")
        props = [prop for _, prop in addresses]
        step = {**step, "node": node, "observe": props if isinstance(observe, list) else props[0]}
    return step


def normalize_step(step):
    """Normalize equivalent replay inputs before execution and evidence alignment."""
    if "observe" in step:
        return _normalize_observe(step)
    for key in ("until", "when"):
        condition = step.get(key)
        if (isinstance(condition, dict) and condition.keys() <= {"node", "observe", "expect"}
                and isinstance(condition.get("observe"), str)):
            step = {**step, key: _normalize_observe(condition)}
    call = step.get("call")
    if isinstance(call, dict):
        if step.keys() != {"call"} or call.keys() - {"node", "method", "args", "capture"} or "method" not in call:
            raise ValueError("A nested call requires method and accepts node, args and capture.")
        step = {**{field: value for field, value in call.items() if field != "method"}, "call": call["method"]}
    elif "method" in step:
        if "call" in step:
            # Two method-like names are ambiguous. Only an explicit path
            # can occupy the call slot in the split address/method form.
            if not isinstance(call, str) or (call != "." and "/" not in call):
                raise ValueError("Use node for the path and call for one method name.")
            owner = call.removeprefix("./")
            if step.get("node", owner) != owner:
                raise ValueError("The call path must agree with its node field.")
            step = {**step, "node": owner}
        step = {**{field: value for field, value in step.items() if field != "method"}, "call": step["method"]}
    if "call" in step:
        arguments = step.get("args")
        if isinstance(arguments, dict) and (
            arguments.keys() in ({"vector2"}, {"vector3"})
            or ("position_of" in arguments and arguments.keys() <= {"position_of", "offset"})
        ):
            return {**step, "args": [arguments]}
        return step
    action = step.get("action")
    if isinstance(action, dict):
        if (step.keys() != {"action"} or action.keys() - {"action", "pressed", "node", "frames"}
                or action.get("node", ".") != "."):
            raise ValueError("InputMap actions are global. Supply action and pressed.")
        return {field: value for field, value in action.items() if field != "node"}
    return step


def normalize_steps(steps):
    """Expand bounded periodic reads into the ordinary replay steps."""
    expanded = []
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("Each step is an object.")
        if "watch" not in step:
            expanded.append(normalize_step(step))
            continue
        watch = step["watch"]
        if (set(step) != {"watch"} or not isinstance(watch, dict)
                or watch.keys() - {"node", "observe", "every", "count"}
                or "observe" not in watch or type(watch.get("every")) is not int
                or not 1 <= watch["every"] <= MAX_STEP_FRAMES or type(watch.get("count")) is not int
                or not 2 <= watch["count"] <= 16):
            raise ValueError(f"watch needs observe, every (1-{MAX_STEP_FRAMES} frames), count (2-16), and an optional node.")
        observed = normalize_step({k: v for k, v in watch.items() if k in {"node", "observe"}})
        expanded.append(observed)
        for _ in range(watch["count"] - 1):
            expanded.extend(({"wait": watch["every"]}, observed))
    return expanded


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
    conditional_phases = set()
    for index, step in enumerate(normalize_steps(args["steps"])):
        node = step.get("node", ".")
        if "observe" in step:
            expected.extend((index, phase, owner, prop) for owner, prop in observation_members(step))
        else:
            # A sampled script method still executes a call. Its return has the
            # coordinate of that action, including any other fields it returns.
            phase = index
            expected.extend((index, phase, node, f"{step['call']}(){pointer}")
                            for pointer in step.get("capture", ()))
            if "ray" in step:
                expected.append((index, phase, step["ray"]["origin"], "ray_" + step["ray"].get("measure", "distance")))
            if "until" in step:
                condition = step["until"]
                conditional_phases.add(index)
                expected.append((index, phase, condition.get("node", "."), f"until({condition['observe']})"))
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
        hit = row.get("hit_node")
        if hit is not None and (prop not in ("ray_distance", "ray_hit") or not isinstance(hit, str) or not hit
                                or hit.startswith("/") or ".." in hit.split("/")):
            raise ValueError("A ray hit must reference a node within the observed scene")
        reading = {**row, "phase": phase, "physics_tick": tick}
        reading.pop("checkpoint", None)
        if phase in conditional_phases:
            if phase == index and "value" in row and type(row["value"]) is not bool:
                raise ValueError("A conditional checkpoint must report whether its condition was reached")
            reading["checkpoint"] = "condition_end"
        result.append(reading)
    return result


def coordinate(sample):
    """A read-only batch can share a phase; any action or wait opens a new phase."""
    tick = sample.get("physics_tick")
    if "phase" in sample and tick is not None:
        position = sample["phase"], sample.get("checkpoint", tick)
        # The same node address can refer to an entirely different actor after a scene switch.
        if "scene" in sample:
            return (*position, sample["scene"], sample.get("scene_epoch", 0))
        return position


def observed_after_step(args, output):
    """A replay with actions or waits needs a valid observation after one of them."""
    if all("observe" in step for step in args["steps"]):
        return True  # An initial-state check can be meaningful without a trigger.
    try:
        return any(row["phase"] >= 0 and "value" in row for row in samples(args, output))
    except (TypeError, ValueError, KeyError):
        return False
