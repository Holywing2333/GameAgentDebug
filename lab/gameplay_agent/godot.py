"""Compile and replay a bounded gameplay route inside an isolated Godot 4 instance."""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from itertools import islice, takewhile
from pathlib import Path, PurePosixPath

from . import evidence
from .startup_flow import godot_comparisons
from .replay import MAX_STEP_FRAMES, normalize_read_address, normalize_steps, observation_members, samples


MAX_FRAMES = 14400
MAX_SEGMENTS = 4
MAX_STEPS = MAX_READS = 64
MAX_SPEC = 16384
MAX_WALL = 120
MAX_MONITORS = 4
MAX_STEERS = 4
MAX_RESULT_BYTES = 64 * 1024
LIMITS = dict(step_frames=MAX_STEP_FRAMES, total_frames=MAX_FRAMES, expanded_steps=MAX_STEPS,
              gated_segments=MAX_SEGMENTS, gated_total_frames=MAX_SEGMENTS * MAX_FRAMES,
              observations=MAX_READS, spec_bytes=MAX_SPEC, wall_seconds=MAX_WALL, monitors=MAX_MONITORS,
              steer_steps=MAX_STEERS, result_bytes=MAX_RESULT_BYTES)


INPUT_EXAMPLE = (
    'Minimal input contract, replace placeholders with declared names and the relevant actor: '
    '{"steps":[{"input":["ACTION"],"frames":12},{"node":"ACTOR","observe":"PROPERTY"}]}. '
    'Put project, scene and allow_partial on args, outside steps. For multiple nodes use Node:property, '
    'omit the outer node for that form. Use scene_properties for exact script fields, scene_methods for calls. '
    'Keep setup calls in separate diagnostic runs. '
    'Use one continuous route through prerequisites. Match time windows to measured ticks_per_second. '
    'Check the effects of actions, not just their dispatch. A deadline before the required event is inconclusive.'
)


SINGLETON_EXAMPLE = 'For a declared singleton use {"observe":"@autoload/Name:field"}.'
DESCRIPTION = (
    'Args {project,scene,steps}. Replay in a fresh Godot 4 instance. Use a res:// scene path and '
    'set project to the workspace-relative Godot folder when needed. Use exact scene-relative node '
    'paths, with . for the scene root. Read a root field with {"observe":"FIELD"}. '
    'Diagnostic script calls use {"node":"Actor","call":"METHOD","args":[]}. Pass JSON scalar '
    'arguments, vectors such as {"vector3":[1,2,3]}, or a live world position such as '
    '{"position_of":"Landmarks/Start","offset":[0,0.25,0]}. Send InputMap events, '
    f'wait or input 1-{MAX_STEP_FRAMES} physics frames per step, up to {MAX_FRAMES} frames per replay. '
    f'For longer player-only sessions separate up to {MAX_SEGMENTS} segments of at most {MAX_FRAMES} '
    'frames by scalar proceed_if milestone checks. Other limits apply to the entire run: '
    f'{MAX_STEPS} expanded steps, {MAX_READS} observations, {MAX_SPEC} bytes and {MAX_WALL}s wall limit. '
    'Set preflight:true for a static budget and action check without engine execution. Observe named '
    'properties or numeric components such as global_position.x. For several properties on a node, '
    'use an array such as {"node":"Actor","observe":["position.x","position.y"]}. To read '
    'different actors in the same physics frame, use {"observe":["Player:position.x","Deck:position.x"]}. '
    'Measure motion over a window with {"watch":{"node":"Deck","observe":"position.x","every":30,"count":6}}. '
    'Query actual collision bodies during physics with {"ray":{"origin":"Trigger","offset":[0,0.25,0],'
    '"delta":[0,-3,0],"mask":1}}. The ray reports distance or null for a miss, and the hit node path when available. '
    'Add "measure":"hit" inside ray for a boolean check. '
    'Wait with {"wait":30} alone. Use {"input":["move_right","jump"],"frames":16} to press '
    'listed InputMap actions together, advance physics, and release them. On CharacterBody2D or '
    'CharacterBody3D, read is_on_floor() and get_platform_velocity().x through observe. '
    'For a single visible axis-aligned Sprite2D on an actor or direct child, visual_span.x or .y gives '
    'the image bounds in the parent frame, or [] if unavailable. This is not a physics shape. '
    'Hold across steps with {"action":"run","pressed":true,"frames":12} until {"action":"run","pressed":false}. '
    'Optional frames on action advance physics after that press or release. '
    'Root observations @scene (res:// path), @physics_tick, @paused and @game_seconds (unpaused scaled physics '
    f'time, not a script timer) follow scene changes. {SINGLETON_EXAMPLE} '
    'For a Dictionary field read a scalar with observe:"field/key". '
    'Optional top-level monitor:["count","Player:health"] summarizes state changes without adding observation slots. '
    'An input or wait can stop early with until:{node:"Player",observe:"position.x",expect:{min:3}}. '
    'Its boolean observation records whether the condition was reached within the step limit. '
    'An input or wait may also use when with the same condition grammar to skip a step if unmet. '
    'For direct 2D approach use {"steer":{"actor":"Avatar","target":"Marker","x":["left","right"],'
    '"y":["up","down"],"tolerance":3},"frames":180} and then observe. Supply exact visible Node2D paths '
    f'and InputMap keys in negative/positive order. Up to {MAX_STEERS} such steps, no pathfinding. A steering stop alone '
    'does not prove contact. Compare action_stream_sha256 before claiming identical inputs. '
    'Put the actor path in node, method arguments in args, and a boolean pressed value on action steps. '
    'To sample a verified script getter, attach capture with JSON pointers into its actual return value. '
    'Use capture:[""] for a scalar return or a scene-relative path returned by a Node getter. '
    'Each selected value becomes one observation. Use JSON Pointer to select it for a check. '
    'For collision and motion, send the actual input and wait for physics. A reading immediately '
    'after a script call can precede engine synchronization. If a setup call abbreviates the scenario, '
    'identify the starting condition of that replay and keep cold-start evidence separate. In exploratory '
    'replays, allow_partial:true retains available property observations and records each failed read. '
    'Use body_motion before/after on input runs to compare actual movement with scene_landmarks. '
    'A matching path across different scene epochs need not be the same actor. Set sample_bodies:true '
    'to discover exact spatial landmark paths, actor positions, and argument signatures for player and scene root methods.'
)
MARKER = b"GAMEPLAY_REPLAY_RESULT="
PROBE = Path(__file__).with_name("godot_probe.gd")
# Keep literals representable in Godot builds with single-precision vectors.
MAX_VECTOR_COMPONENT = 3.4028234663852886e38
PROPERTY = r"[A-Za-z_]\w*(?:\.[xyzwrgba]|/[A-Za-z_]\w*)?|is_on_floor\(\)|get_platform_velocity\(\)(?:\.[xyz])?|@(?:scene|physics_tick|paused|game_seconds|steer_gap)"
COMMAND = """
set -eu
mkdir -p /tmp/project
cp -R /candidate/. /tmp/project/
chmod -R u+w /tmp/project
cd /tmp/project
godot --headless --path . --import
exec godot --headless --fixed-fps "$1" --path . --script /probe.gd -- /spec.json
"""


def _node(value):
    if not isinstance(value, str) or len(value) > 256 or "\0" in value:
        raise ValueError("Use a relative node path.")
    if value != "." and any(not part or part in (".", "..") or ":" in part or "\\" in part
                            for part in value.split("/")):
        raise ValueError("Use a relative node path within the scene.")
    return value


def _vector_components(components, count):
    return (isinstance(components, list) and len(components) == count
            and all(type(component) in (int, float) and abs(component) <= MAX_VECTOR_COMPONENT
                    for component in components))


def _method_arg(value):
    if not isinstance(value, dict):
        return value is None or type(value) in (bool, int, float, str)
    if "position_of" in value and value.keys() <= {"position_of", "offset"}:
        _node(value["position_of"])
        return "offset" not in value or any(_vector_components(value["offset"], size) for size in (2, 3))
    for field, size in (("vector2", 2), ("vector3", 3)):
        if value.keys() == {field}:
            return _vector_components(value[field], size)
    return False


def _read_address(node, field):
    _node(node)
    if node.startswith("@") and not re.fullmatch(r"@autoload/[A-Za-z_]\w*", node):
        raise ValueError(SINGLETON_EXAMPLE)
    if field.startswith("@") and node != ".":
        raise ValueError("Replay clock and scene readings use the root node.")


def _validate_condition(condition):
    if (not isinstance(condition, dict) or condition.keys() - {"node", "observe", "expect"}
            or not isinstance(condition.get("observe"), str) or not re.fullmatch(PROPERTY, condition["observe"])
            or "expect" not in condition):
        raise ValueError("until/when requires one observe property, expect, and an optional node.")
    expectation = condition["expect"]
    if not (evidence._scalar(expectation) or evidence._interval(expectation)):
        raise ValueError("until/when expects a JSON scalar or an inclusive numeric interval.")
    _read_address(condition.get("node", "."), condition["observe"])


def _validate_ray(ray):
    if (not isinstance(ray, dict) or ray.keys() - {"origin", "delta", "offset", "mask", "measure"}
            or not any(_vector_components(ray.get("delta"), size) for size in (2, 3))
            or not any(ray["delta"])):
        raise ValueError("ray needs origin and a nonzero finite 2D or 3D delta.")
    _node(ray.get("origin"))
    if "offset" in ray and not _vector_components(ray["offset"], len(ray["delta"])):
        raise ValueError("The ray offset and delta must have the same dimension.")
    if "mask" in ray and (type(ray["mask"]) is not int or not 1 <= ray["mask"] <= 0xFFFFFFFF):
        raise ValueError("The collision mask must be a nonzero unsigned 32-bit integer.")
    if ray.get("measure", "distance") not in ("distance", "hit"):
        raise ValueError("The ray measure must be distance or hit.")


def _axes(control):
    if (not isinstance(control, dict) or control.keys() != {"actor", "target", "x", "y", "tolerance"}
            or type(control["tolerance"]) not in (int, float) or not 0 < control["tolerance"] <= MAX_VECTOR_COMPONENT):
        raise ValueError("steer requires actor, target, x and y action pairs and a positive tolerance.")
    for path in ("actor", "target"):
        _node(control[path])
    for axis in ("x", "y"):
        if not isinstance(control[axis], list) or len(control[axis]) != 2:
            raise ValueError("Each steer axis needs two actions in negative, positive order.")
    return control["x"] + control["y"]


def _compile(args):
    scene = args.get("scene")
    if not isinstance(scene, str) or not scene.startswith("res://") or not scene.endswith((".tscn", ".scn")):
        raise ValueError("scene must name a res:// scene.")
    relative = scene[6:]
    if not relative or any(part in ("", ".", "..") for part in relative.split("/")) or any(c in relative for c in "\\:\0"):
        raise ValueError("scene must be within the selected project.")
    steps = args.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise ValueError(f"Supply 1-{MAX_STEPS} replay steps.")
    if type(args.get("preflight", False)) is not bool:
        raise ValueError("preflight must be a boolean.")
    monitor = args.get("monitor", [])
    if not isinstance(monitor, list) or len(monitor) > MAX_MONITORS:
        raise ValueError(f"monitor accepts up to {MAX_MONITORS} property addresses.")
    monitor = [normalize_read_address(item) for item in monitor]
    for owner, prop in observation_members({"observe": monitor}):
        if not re.fullmatch(PROPERTY, prop):
            raise ValueError("monitor requires a property or Node:property.")
        _read_address(owner, prop)
    allow_partial = args.get("allow_partial", False)
    if type(allow_partial) is not bool:
        raise ValueError("allow_partial must be a boolean.")
    sample_bodies = args.get("sample_bodies", False)
    if type(sample_bodies) is not bool:
        raise ValueError("sample_bodies must be a boolean.")
    frames = observations = steers = 0
    held = set()
    normalized = normalize_steps(steps)
    if len(normalized) > MAX_STEPS:
        raise ValueError(f"The expanded replay exceeds {MAX_STEPS} steps.")
    for step in normalized:
        fields = set(step) - {"until", "when"}
        if "wait" in fields and "frames" in fields:
            choices = [f'{{"wait":{n}}}' for n in (step["wait"], step["frames"])
                       if type(n) is int and 1 <= n <= MAX_STEP_FRAMES]
            raise ValueError('Supply one duration without frames. Use a separate wait step such as '
                             + (" or ".join(dict.fromkeys(choices)) or '{"wait":30}') + ".")
        for key in step.keys() & {"when", "until"}:
            if fields not in ({"wait"}, {"input", "frames"}) and not (key == "when" and fields == {"steer", "frames"}):
                raise ValueError(f"{key} requires a wait or input step; steer only accepts when.")
            _validate_condition(step[key])
            observations += int(key == "until")
        if fields == {"wait"}:
            if type(step["wait"]) is not int or not 1 <= step["wait"] <= MAX_STEP_FRAMES:
                raise ValueError(f"Wait 1-{MAX_STEP_FRAMES} physics frames per step.")
            frames += step["wait"]
        elif fields in ({"action", "pressed"}, {"action", "pressed", "frames"}):
            if type(step["pressed"]) is not bool or not isinstance(step["action"], str) or not step["action"].strip():
                raise ValueError("InputMap step requires an action name and a pressed boolean.")
            if "frames" in step:
                if type(step["frames"]) is not int or not 1 <= step["frames"] <= MAX_STEP_FRAMES:
                    raise ValueError(f"After an action, advance 1-{MAX_STEP_FRAMES} frames or omit frames.")
                frames += step["frames"]
            if step["pressed"]:
                held.add(step["action"])
            else:
                held.discard(step["action"])
        elif fields in ({"input", "frames"}, {"steer", "frames"}):
            actions, count = _presses(step), step["frames"]
            if (not isinstance(actions, list) or not 1 <= len(actions) <= 4
                    or any(not isinstance(action, str) or not action.strip() for action in actions)
                    or len(set(actions)) != len(actions) or type(count) is not int or not 1 <= count <= MAX_STEP_FRAMES):
                raise ValueError(f"An input step requires 1-4 distinct action names and 1-{MAX_STEP_FRAMES} frames.")
            if held.intersection(actions):
                raise ValueError("Release a held action before using it in input or steer.")
            if "steer" in step:
                steers += 1
                if steers > MAX_STEERS:
                    raise ValueError(f"A route accepts up to {MAX_STEERS} steering steps.")
            frames += count
        elif fields == {"ray"}:
            _validate_ray(step["ray"])
            frames += 1
            observations += 1
        elif "call" in step or "observe" in step:
            field = "call" if "call" in step else "observe"
            allowed = {field, "node", "args", "capture"} if field == "call" else {field, "node", "proceed_if"}
            if "proceed_if" in step:
                _validate_condition({"node": step.get("node", "."), "observe": step[field],
                                     "expect": step["proceed_if"]})
            name = PROPERTY if field == "observe" else r"[A-Za-z_]\w*"
            if "wait" in step:
                raise ValueError('Put {"wait": N} in its own step before the call or observation.')
            members = observation_members(step) if field == "observe" else [(step.get("node", "."), step[field])]
            if (set(step) - allowed or not 1 <= len(members) <= 8 or any(
                    not isinstance(member, str) or not re.fullmatch(name, member) for _, member in members)):
                hint = " " + SINGLETON_EXAMPLE if field == "observe" else ""
                raise ValueError("Supply a gameplay method or property name and put the object path in node." + hint)
            for owner, prop in members:
                if field == "observe":
                    _read_address(owner, prop)
                elif _node(owner).startswith("@"):
                    raise ValueError("Call a script on a scene-relative node. Singleton addresses are read-only.")
            values = step.get("args", [])
            if not isinstance(values, list) or len(values) > 12 or not all(_method_arg(v) for v in values):
                raise ValueError("Use up to 12 method arguments: scalars, finite vectors or scene-relative position references.")
            if "capture" in step:
                pointers = step["capture"]
                if (not isinstance(pointers, list) or not 1 <= len(pointers) <= 8 or any(
                        not isinstance(pointer, str) or len(pointer) > 128
                        or not re.fullmatch(r"(?:/(?:[^/~\x00-\x1f]|~[01])*)*", pointer) for pointer in pointers
                ) or len(set(pointers)) != len(pointers)):
                    raise ValueError("capture needs 1-8 distinct JSON pointers into the method result.")
                observations += len(pointers)
            elif field == "observe":
                observations += len(members)
        else:
            raise ValueError("Each step must specify call, action, input, wait, steer, observe, watch or ray.")
    if (any("proceed_if" in step for step in normalized)
            and any("call" in step or "ray" in step for step in normalized)):
        raise ValueError("A gated route uses player controls and scalar observations only.")
    if frames > MAX_FRAMES:
        # Extend only continuous player sessions. Never reset the engine, the
        # read budget, the wall clock or the dispatch stream at a checkpoint.
        segments = [0]
        for step in normalized:
            if not set(step).intersection({"observe", "wait", "input", "steer"}):
                raise ValueError("Long sessions require player-only segments.")
            segments[-1] += step.get("frames", step.get("wait", 0))
            if "proceed_if" in step and segments[-1]:
                segments.append(0)
        if (len(segments) - int(not segments[-1]) > MAX_SEGMENTS or max(segments) > MAX_FRAMES
                or not any(_presses(s) for s in normalized)):
            raise ValueError(f"Use up to {MAX_SEGMENTS} gated player segments of {MAX_FRAMES} frames each.")
    if not 1 <= observations <= MAX_READS:
        raise ValueError(f"Planned {observations} observations, {frames} frames. "
                         f"Use 1-{MAX_READS} observations and at most {MAX_FRAMES} frames.")
    wire = json.dumps({"scene": scene, "steps": normalized, "allow_partial": allow_partial,
                       "sample_bodies": sample_bodies, "monitor": monitor}, allow_nan=False)
    if len(wire) > MAX_SPEC:
        raise ValueError(f"Replay specification exceeds {MAX_SPEC} bytes.")
    return relative, wire, dict(total_frames=frames, expanded_steps=len(normalized),
                                observations=observations, spec_bytes=len(wire), monitors=len(monitor), steer_steps=steers)


def _spec(args):
    return _compile(args)[:2]


def replay_plan(args, ticks_per_second=60):
    """Report upper bounds before allocating a native call. The project clock can change at runtime."""
    _, _, cost = _compile(args)
    limits = dict(LIMITS, total_frames=MAX_FRAMES * (MAX_SEGMENTS if cost["total_frames"] > MAX_FRAMES else 1))
    return {"planned": cost, "room": {k: limits[k] - v for k, v in cost.items()},
            "ticks_per_second": ticks_per_second,
            "nominal_seconds": round(cost["total_frames"] / ticks_per_second, 4)}


def _presses(step):
    if "steer" in step:
        return _axes(step["steer"])
    if "input" in step:
        return step["input"]
    return [step["action"]] if step.get("pressed") is True else []


def _sets_up_scene(step):
    return "call" in step and "capture" not in step


def planned_interaction(args):
    """Validate the request before running a turn reserved for gameplay input."""
    if args.get("preflight"):
        return False
    _, wire = _spec(args)
    pressed = advanced = False
    for step in json.loads(wire)["steps"]:
        if _sets_up_scene(step):
            pressed = advanced = False
        elif "input" in step or "steer" in step:
            pressed = advanced = True
        elif _presses(step):
            pressed = True
            advanced = "frames" in step
        elif pressed and ("wait" in step or "action" in step and "frames" in step):
            advanced = True
        if advanced and ("observe" in step or "capture" in step or "until" in step or "ray" in step):
            return True
    return False


def interaction_samples(args, output):
    """Identify measured rows after a validated InputMap press and a physics step."""
    try:
        steps = normalize_steps(args["steps"])
        readings = samples(args, output)
        result = json.loads(output)
        skipped = {row["step"] for row in result.get("skipped_steps", [])}
        # A failed milestone suppresses the complete suffix. Independently
        # reconstruct the cutoff from the actual value, never from a claimed ID.
        gated = set()
        for sample in readings:
            spec = steps[sample["step"]]
            if "proceed_if" in spec and ("value" not in sample or
                    evidence.replay_match(sample["value"], spec["proceed_if"]) is not True):
                gated = set(range(sample["step"] + 1, len(steps)))
                break
        if (not gated <= skipped or any(r["step"] in gated and "value" in r for r in readings)
                or not skipped - gated <= {i for i, step in enumerate(steps) if "when" in step}):
            return frozenset()
        expected = {i: _presses(step) for i, step in enumerate(steps) if i not in skipped and _presses(step)}
        pending = {i for i in expected if "steer" not in steps[i]}
        ticks = {}
        previous_step = previous_tick = -1
        for event in result["input_events"]:
            index, tick, actions = event["step"], event["physics_tick"], event["actions"]
            if (type(index) is not int or index not in expected or index < previous_step
                    or type(tick) is not int or tick < 0 or tick < previous_tick):
                return frozenset()
            if "steer" in steps[index]:
                if not isinstance(actions, list) or not actions or not set(actions) <= set(expected[index]):
                    return frozenset()
            elif actions != expected[index] or index not in pending:
                return frozenset()
            pending.discard(index)
            ticks[index] = previous_tick = tick
            previous_step = index
        if pending:
            return frozenset()
    except (KeyError, TypeError, ValueError):
        return frozenset()
    setup_steps = [index for index, step in enumerate(steps) if _sets_up_scene(step)]
    measured = []
    for index, row in enumerate(readings):
        if "value" not in row or row["physics_tick"] is None:
            continue
        last_setup = max((i for i in setup_steps if i < row["step"]), default=-1)
        last_input = max((step for step in ticks if last_setup < step <= row["step"]), default=-1)
        if last_input >= 0 and ticks[last_input] < row["physics_tick"]:
            measured.append(index)
    return frozenset(measured)


def survey_on_read(args):
    """Attach startup data to a passive observation without altering any step."""
    if not isinstance(args, dict) or args.get("sample_bodies", True) is not True:
        return None
    steps = args.get("steps")
    if not isinstance(steps, list) or not steps or len(steps) > 8:
        return None
    if not all(isinstance(s, dict) and (set(s) == {"wait"} or
               "observe" in s and set(s) <= {"observe", "node"}) for s in steps):
        return None
    if not any("observe" in s for s in steps):
        return None
    return {**args, "sample_bodies": True}


def exploratory_read(args):
    """Retain partial reads and sample the last declared group at the end of an input route."""
    if not isinstance(args, dict) or args.get("preflight") or not isinstance(args.get("steps"), list):
        return None
    steps = args["steps"]
    if not 1 <= len(steps) <= MAX_STEPS:
        return None
    # Only in exploration, expand the ordinary scene-root default alongside
    # explicit singleton reads. Keep every slot and reject competing owners.
    expanded = list(steps)
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or step.get("node", ".") != ".":
            continue
        group = step.get("observe")
        if not isinstance(group, list) or not all(isinstance(v, str) for v in group):
            continue
        fields = [normalize_read_address(v) for v in group]
        if (any(":" not in v for v in fields) and any(":" in v for v in fields)
                and all(v.startswith("@autoload/") if ":" in v else re.fullmatch(PROPERTY, v) for v in fields)):
            expanded[index] = {**step, "observe": [v if ":" in v else ".:" + v for v in fields]}
    if expanded != steps:
        adjusted = {**args, "steps": expanded}
        return exploratory_read(adjusted) or adjusted
    if (isinstance(steps[-1], dict) and "until" not in steps[-1]
            and steps[-1].keys() & {"input", "wait", "steer", "action"}):
        try:
            route = normalize_steps(steps)
            group = next((s for s in reversed(route) if "observe" in s), None)
            if group and ("wait" in route[-1] or "frames" in route[-1]) and any(_presses(s) for s in route):
                # Preserve the original steps and selectors. Append a read only
                # when it fits the same native bounds as the submitted route.
                candidate = {"allow_partial": True, **args, "steps": [*steps, group]}
                _compile(candidate)
                return candidate
        except (TypeError, ValueError):
            return None
    if "allow_partial" not in args and any(isinstance(s, dict) and isinstance(s.get("observe"), list)
                                            and len(s["observe"]) > 1 for s in steps):
        return {**args, "allow_partial": True}
    return None


def survey_on_launch(args):
    """Changing from a component scene to its enclosing level needs a fresh context.

    Keep every action and sample in place. Explicit sampling preferences win.
    """
    if (not isinstance(args, dict) or "sample_bodies" in args or not isinstance(args.get("scene"), str)
            or not isinstance(args.get("steps"), list) or not args["steps"]):
        return None
    return {**args, "sample_bodies": True}


def startup_readback(args, comparisons):
    """Read saved component state at scene start. Never replay setters or arbitrary methods."""
    fields = []
    for item in comparisons:
        node = item.get("node")
        if not isinstance(node, str) or not node or ":" in node or node.startswith("/") or ".." in node.split("/"):
            continue
        for diff in item["differences"]:
            field = diff["field"]
            if isinstance(field, str) and field.isidentifier() and not field.startswith("_"):
                fields.append(node + ":" + field)
    if fields:
        return {"project": args.get("project", "."), "scene": args["scene"], "allow_partial": True,
                "steps": [{"observe": list(dict.fromkeys(fields))[:12]}]}


def calibrate_interaction(args, context, symptom):
    """Exercise one input explicitly named in the public report, near the scene start."""
    _, wire = _spec(args)
    steps = json.loads(wire)["steps"]
    if any("wait" not in step and "observe" not in step for step in steps):
        return None
    if args.get("project", ".") not in (".", context.get("project")):
        return None
    named_actions = [action for action in dict.fromkeys(context.get("declared_input_actions", ()))
                     if re.search(rf"(?<!\w){re.escape(action)}(?!\w)", symptom, re.IGNORECASE)]
    if len(named_actions) != 1:
        # A selected scene is enough to inspect its live interface, never enough
        # to guess an action. A calibration cannot be bound as a gameplay target.
        if args["scene"] in context.get("scenes", ()):
            return GodotReplay.discover_scene(context, [args["scene"]])
        return None
    read = next(step for step in steps if "observe" in step)
    return {**args, "steps": [{"wait": 2}, read, {"input": named_actions, "frames": 12}, read],
            "allow_partial": True, "sample_bodies": True}


def _run_bounded(command, timeout, *, container=None, env=None):
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    tail = bytearray()
    diagnostic = bytearray()

    def drain():
        with process.stdout as stream:
            line_start, location = True, False
            # A later survey can exceed the entire tail. Keep the first
            # engine diagnostic and its source location independently.
            while chunk := stream.readline(8192):
                if not diagnostic and line_start and chunk.startswith(b"SCRIPT ERROR:"):
                    diagnostic.extend(chunk[:1700])
                    location = True
                elif location:
                    if chunk.lstrip().startswith(b"at:"):
                        diagnostic.extend(chunk[:700])
                    location = False
                line_start = chunk.endswith(b"\n")
                tail.extend(chunk)
                # Optional surveys are reduced only after parsing a complete native result.
                del tail[:-4 * MAX_RESULT_BYTES]

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        code = process.wait(timeout=timeout)
    except BaseException:
        process.kill()
        process.wait()
        # Killing the local docker client alone can leave its container running.
        try:
            if container:
                subprocess.run(["docker", "rm", "-f", container], timeout=8, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, check=False)
        finally:
            reader.join(timeout=1)
        raise
    reader.join()
    return code, bytes(diagnostic or tail), bool(diagnostic)


class GodotReplay:
    def __init__(self, image: str | None = None, *, binary: Path | None = None):
        if binary:
            if not sys.platform.startswith("linux") or not shutil.which("unshare"):
                raise ValueError("--godot-bin uses Linux user namespaces; run it inside Linux or WSL")
            binary = binary.resolve(strict=True)
            if not binary.is_file() or not os.access(binary, os.X_OK):
                raise ValueError("Supply the executable Godot editor binary")
        elif not isinstance(image, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./:@_-]{0,254}", image):
            raise ValueError("Supply a local Docker image name or digest.")
        self.image = image
        self.binary = binary

    @staticmethod
    def requires_engine(_workspace, args):
        _spec(args)
        return not args.get("preflight")

    @staticmethod
    def _project(workspace, folder):
        if folder != ".":
            return workspace.path(folder)
        if (workspace.root / "project.godot").is_file():
            return workspace.root
        projects = []
        for child in workspace.root.iterdir():
            try:
                project = workspace.path(child.name)
            except ValueError:
                continue
            if (project / "project.godot").is_file():
                projects.append(project)
        if len(projects) != 1:
            raise ValueError("Select a workspace-relative folder containing project.godot.")
        return projects[0]

    @staticmethod
    def _settings(settings):
        with settings.open(encoding="utf-8-sig") as stream:
            lines = stream.read(128_000).splitlines()
        section = main_scene = ""
        actions, autoloads = [], []
        bindings = defaultdict(set)
        ticks = 60
        for line in lines:
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1]
            elif section == "application" and line.startswith("run/main_scene="):
                main_scene = line.partition("=")[2].strip('"')
            elif section == "physics" and (m := re.fullmatch(r"common/physics_ticks_per_second\s*=\s*(\d{1,4})", line)):
                ticks = int(m[1]) or ticks
            elif section == "autoload" and (m := re.match(r"([A-Za-z_]\w*)\s*=", line)):
                autoloads.append("@autoload/" + m[1])
            elif section == "input":
                match = re.match(r'("[^"]+"|[^=\s]+)\s*=\s*\{', line)
                if match:
                    actions.append(match[1].strip('"'))
                if actions:
                    for event in re.findall(r"Object\(InputEventKey,([^)]*)\)", line):
                        if re.search(r'"(?:ctrl|shift|alt|meta)_pressed":\s*true', event):
                            continue
                        for code in re.findall(r'"(?:physical_)?keycode":\s*(\d{1,3})\b', event):
                            if chr(int(code)).isascii() and chr(int(code)).isalnum():
                                bindings[chr(int(code)).upper()].add(actions[-1])
        return {"main_scene": main_scene, "declared_input_actions": actions[:32], "autoloads": autoloads[:24],
                "key_bindings": {k: next(iter(v)) for k, v in bindings.items() if len(v) == 1},
                "project_ticks_per_second": ticks, "clock_source": "project.godot or default; confirm replay_timing",
                "replay_limits": LIMITS.copy()}

    @staticmethod
    def _scene_manifest(workspace, project):
        """Recognize a small visible scene catalogue by shape, independent of its filename."""
        def scene(value):
            return isinstance(value, str) and value.startswith("res://") and value.endswith((".tscn", ".scn"))

        manifests = []
        root_files = takewhile(lambda p: p.parent == project, workspace._files(project))
        files = (p for p in root_files if p.suffix == ".json")
        for path in islice(files, 12):
            if path.stat().st_size > 64000:
                continue
            try:
                info = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, RecursionError):
                continue
            if not isinstance(info, dict):
                continue
            groups = [info.get(key) for key in ("levels", "scenes", "maps")]
            levels = [group for group in groups if isinstance(group, list) and group and all(map(scene, group))]
            if len(levels) != 1:
                continue
            visible = {"source": path.name, "levels": levels[0]}
            for key, valid in (("endings", scene), ("numeric", lambda v: isinstance(v, str) and v.isidentifier())):
                table = info.get(key)
                if isinstance(table, dict) and all(valid(v) for v in table.values()):
                    visible[key] = table
            if len(json.dumps(visible)) <= 2048:
                manifests.append(visible)
        return manifests[0] if len(manifests) == 1 else None

    @classmethod
    def input_context(cls, workspace):
        """Read visible project settings to ground the next replay request."""
        project = cls._project(workspace, ".")
        relative = project.relative_to(workspace.root).as_posix()
        settings = workspace.path((project / "project.godot").relative_to(workspace.root).as_posix())
        context = cls._settings(settings)
        # A public game interface provides addresses, not the meaning or units of a field.
        if interface := cls._scene_manifest(workspace, project):
            context["public_interface"] = interface
        files = (path for path in workspace._files(project) if path.suffix in {".tscn", ".scn"})
        resources, scenes, room = {}, [], 4096
        for path in islice(files, 32):
            uri = "res://" + path.relative_to(project).as_posix()
            scenes.append(uri)
            if path.suffix != ".tscn" or room <= 0:
                continue
            try:
                with path.open(encoding="utf-8-sig") as stream:
                    text = stream.read(64000)
            except (OSError, UnicodeError):
                continue
            refs = re.findall(r'"res://([^"\\\r\n]{1,150}\.(?:json|cfg|csv|tres|res|gd))"', text)
            if refs:
                names = list(dict.fromkeys(str(PurePosixPath(relative) / p) for p in refs))[:8]
                size = len(json.dumps({uri: names}))
                if size <= room:
                    resources[uri] = names
                    room -= size
        context.update(project=relative, scenes=scenes)
        if resources:
            context["scene_resources"] = resources
        return context

    @staticmethod
    def _family(uri):
        path = PurePosixPath(uri.removeprefix("res://"))
        match = re.fullmatch(r"(.*[^0-9])[0-9]+", path.stem)
        return (path.parent, match[1]) if match else None

    @classmethod
    def related_scenes(cls, context, observed):
        """Find authored siblings of a named, numbered scene using visible paths."""
        families = {key for uri in observed if (key := cls._family(uri)) is not None}
        names = context.get("scenes", ())
        return [uri for uri in names if uri not in observed and cls._family(uri) in families][:6]

    @classmethod
    def _shared_controller(cls, workspace, context, direct, references):
        """Find one richer host of a shared root script in unnumbered campaigns.

        Only use explicitly instantiated scenes. Require one unambiguous
        controller and a strict superset of the seen component resources.
        """
        project = PurePosixPath(context.get("project", "."))
        controllers = {}
        for uri in context.get("scenes", ())[:32]:
            if not uri.startswith("res://") or not uri.endswith(".tscn"):
                continue
            path = str(project / uri[6:])
            try:
                with workspace.path(path).open(encoding="utf-8-sig") as stream:
                    lines = stream.read(128000).splitlines()
            except (OSError, ValueError):
                continue
            links, instances, root, count = {}, set(), None, 0
            for line in lines:
                if line.startswith("[ext_resource "):
                    attrs = dict(re.findall(r'(\w+)="([^"]+)"', line))
                    if "id" in attrs and "path" in attrs:
                        links[attrs["id"]] = (attrs.get("type"), attrs["path"])
                elif line.startswith("[node "):
                    count += 1
                    link = re.search(r'\binstance=ExtResource\("([^"]+)"\)', line)
                    if link and link[1] in links and links[link[1]][0] == "PackedScene":
                        instances.add(links[link[1]][1])
                elif count == 1 and (m := re.fullmatch(r'script\s*=\s*ExtResource\("([^"]+)"\)', line)):
                    if m[1] in links and links[m[1]][0] == "Script":
                        root = links[m[1]][1]
            if root and instances:
                controllers.setdefault(root, {})[uri] = instances
        groups = []
        for root, family in controllers.items():
            if len(family) < 2:
                continue
            seen = set(family).intersection(direct)
            baseline = set().union(*(family[uri] for uri in seen)) if seen else direct
            if not seen and not baseline and str(project / root.removeprefix("res://")) not in references:
                continue
            options = [uri for uri, components in family.items() if baseline < components]
            if options:
                groups.append(max(options, key=lambda uri: len(family[uri])))
        return groups if len(groups) == 1 else []

    @classmethod
    def contrast_scope(cls, workspace, context, observed, references):
        """Choose related playable scenes before spending the three comparison slots.

        Opening a reusable component in isolation is useful for diagnosis, but its
        default transform and clock are not independent level observations.
        """
        names = context.get("scenes", ())
        project = PurePosixPath(context.get("project", "."))
        paths = {str(project / uri.removeprefix("res://")): uri for uri in names}
        direct = set(names).intersection(observed)
        reads = {paths.get(path, path) for path in references}.intersection(names)
        groups = {}
        for uri in names:
            if key := cls._family(uri):
                groups.setdefault(key, set()).add(uri)
        families = {frozenset(group): (len(group & direct), len(group & reads))
                    for group in groups.values() if len(group) > 1}
        if not families:
            return cls._shared_controller(workspace, context, direct or reads, references)
        best = max(families.values())
        if best == (0, 0):
            # Only infer parents through an actual PackedScene instance, never
            # from similarity between a component name and a level name.
            components = direct | reads
            if not components:
                return []
            hosts = set()
            for path, uri in paths.items():
                if not uri.endswith(".tscn") or not any(uri in group for group in families):
                    continue
                try:
                    with workspace.path(path).open(encoding="utf-8-sig") as stream:
                        lines = stream.read(128_000).splitlines()
                except (OSError, ValueError):
                    continue
                ids = set()
                for line in lines:
                    if line.startswith("[ext_resource "):
                        fields = dict(re.findall(r'(\w+)="([^"]+)"', line))
                        if (fields.get("type") == "PackedScene" and fields.get("path") in components
                                and fields.get("id")):
                            ids.add(fields["id"])
                    elif line.startswith("[node "):
                        link = re.search(r'\binstance=ExtResource\("([^"]+)"\)', line)
                        if link and link[1] in ids:
                            hosts.add(uri)
                            break
            families = {group: (0, len(group & hosts)) for group in families}
            best = max(families.values())
            reads = hosts
        winners = [group for group, rank in families.items() if rank == best]
        if len(winners) != 1 or best == (0, 0):
            return []
        order = [uri for uri in names if uri in winners[0]]
        return sorted(order, key=lambda uri: (uri not in direct, uri not in reads))[:3]

    @staticmethod
    def linked_scenes(workspace, context, references):
        """Rank authored launch sites by actual dependencies, keeping ties as experiments.

        A common dependency alone cannot distinguish a scene. Count a nested
        script only through a real PackedScene instance in the visible source.
        """
        catalog = context.get("scene_resources", {})
        project = PurePosixPath(context.get("project", "."))
        declared = context.get("public_interface", {}).get("levels", ())
        names = list(dict.fromkeys(uri for uri in (declared or catalog)
                                   if uri in context.get("scenes", ()) and uri.endswith(".tscn")))
        if not references or not names:
            return []
        seen = set(references)
        support = {}
        for uri in names[:32]:
            local = str(project / uri.removeprefix("res://"))
            try:
                with workspace.path(local).open(encoding="utf-8-sig") as stream:
                    lines = stream.read(128000).splitlines()
            except (ValueError, OSError):
                continue
            links = {}
            assets = set(catalog.get(uri, ())) | {uri, local}
            for line in lines:
                if line.startswith("[ext_resource "):
                    fields = dict(re.findall(r'(\w+)="([^"]+)"', line))
                    if fields.get("type") == "PackedScene" and fields.get("id") and fields.get("path"):
                        links[fields["id"]] = fields["path"]
                elif line.startswith("[node "):
                    match = re.search(r'\binstance=ExtResource\("([^"]+)"\)', line)
                    if match and (child := links.get(match[1])):
                        assets.update((child, str(project / child.removeprefix("res://"))))
                        assets.update(catalog.get(child, ()))
            support[uri] = assets & seen
        if not support:
            return []
        common = set.intersection(*support.values()) if len(support) > 1 else set()
        best = max(len(items - common) for items in support.values())
        if not best:
            return []
        ranked = [uri for uri, items in support.items() if len(items - common) == best]
        # No catalog order is evidence of a correct answer. An oversized tie
        # cannot be compared fairly with the bounded number of survey slots.
        return ranked if len(ranked) <= 3 else []

    @staticmethod
    def discover_scene(context, references):
        """Build a passive native request when public observations identify one scene."""
        project = context.get("project")
        if project is None:
            return None
        scenes = {str(PurePosixPath(project) / uri.removeprefix("res://")): uri
                  for uri in context.get("scenes", ())}
        known = set(scenes.values())
        paths = [scenes.get(path, path) for path in references]
        ranking = Counter(path for path in paths if path in known).most_common(2)
        if not ranking or (len(ranking) == 2 and ranking[0][1] == ranking[1][1]):
            # Resolve a tie only through references in actual scene resources.
            admissible = known.intersection(paths) if ranking else known
            support = {uri: len(set(refs).intersection(paths))
                       for uri, refs in context.get("scene_resources", {}).items() if uri in admissible}
            winners = [uri for uri, count in support.items() if count and count == max(support.values())]
            if len(winners) != 1:
                return None
            selected = winners[0]
        else:
            selected = ranking[0][0]
        return {"project": project, "scene": selected, "sample_bodies": True,
                "allow_partial": True, "steps": [{"wait": 2}, {"observe": "name"}]}

    @contextmanager
    def launch(self, project, wire, ticks, *, interactive=False):
        """Share the same read-only project and network-free sandbox for both drivers."""
        # One process frame per physics step for common project rates. Do not change physics FPS or time scale.
        fps = str(min(ticks, 240))
        name = "gameplay-probe-" + uuid.uuid4().hex
        with tempfile.TemporaryDirectory(prefix="gameplay-replay-") as temp:
            spec = Path(temp) / "spec.json"
            spec.write_text(wire, encoding="utf-8")
            # Readable by the unprivileged user in the Linux container.
            if os.name != "nt":
                spec.chmod(0o644)
            if self.binary:
                root = Path(temp) / "root"
                root.mkdir()
                command = ["unshare", "--user", "--map-root-user", "--mount", "--net", "--pid", "--fork",
                           "--kill-child", "--propagation", "private", "sh", str(PROBE.with_name("godot_namespace.sh")),
                           str(root), str(project), str(self.binary), str(PROBE), str(spec), fps]
                runner_env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}
                container = None
            else:
                command = [
                    "docker", "run", "--rm", "--name", name, "--pull=never", "--network=none",
                    "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                    "--user=65534:65534", "--memory=1536m", "--memory-swap=1536m", "--cpus=2",
                    "--pids-limit=160", "--log-driver=none", "--tmpfs", "/tmp:rw,nosuid,nodev,size=768m,mode=1777",
                    "-e", "HOME=/tmp", "-v", f"{project}:/candidate:ro", "-v", f"{PROBE.resolve()}:/probe.gd:ro",
                    "-v", f"{spec}:/spec.json:ro", "--entrypoint", "/bin/sh", self.image, "-c", COMMAND, "replay", fps,
                ]
                runner_env, container = None, name
            if interactive and container:
                command.insert(2, "-i")
            yield command, container, runner_env

    def run(self, workspace, args: dict, timeout: float) -> str:
        relative, wire = _spec(args)
        folder = args.get("project", ".")
        project = self._project(workspace, folder)
        marker = (project / "project.godot").resolve()
        scene = project.joinpath(*PurePosixPath(relative).parts).resolve()
        if not (marker.is_file() and marker.is_relative_to(project) and scene.is_relative_to(project)):
            raise ValueError("Select a visible Godot project containing the requested scene.")
        resolved_scene = None
        if not scene.is_file():
            matches = [candidate for candidate in workspace._files(project) if candidate.name == scene.name]
            if len(matches) != 1:
                hints = ", ".join(f"res://{path.relative_to(project).as_posix()}" for path in matches[:4])
                raise ValueError("Select an exact res:// scene." + (f" Matching names: {hints}" if hints else ""))
            # Repair a mistaken directory only when visible project files identify one scene.
            resolved_scene = "res://" + matches[0].relative_to(project).as_posix()
            spec = json.loads(wire)
            spec["scene"] = resolved_scene
            wire = json.dumps(spec, allow_nan=False)
        if not timeout > 0:
            raise TimeoutError("Godot replay budget expired.")
        settings = self._settings(marker)
        ticks = settings["project_ticks_per_second"]
        wall_budget = min(timeout, MAX_WALL)
        if args.get("preflight"):
            actions = set(settings["declared_input_actions"])
            requested = {a for step in json.loads(wire)["steps"]
                         for a in ([step["action"]] if "action" in step else _presses(step))}
            return json.dumps({"preflight": True, **settings, **replay_plan(args, ticks),
                               "unconfirmed_actions": sorted(requested - actions), "wall_budget": wall_budget})
        start = time.monotonic()
        with self.launch(project, wire, ticks) as (command, container, runner_env):
            try:
                code, log, script_error = _run_bounded(command, wall_budget, container=container, env=runner_env)
            except subprocess.TimeoutExpired:
                raise TimeoutError("Godot replay timed out.") from None
        if code or script_error:
            # Only a compiler diagnostic with a project source location
            # establishes a failed build. Runtime and probe errors differ.
            if script_error and (issue := re.search(
                    rb"(?m)^(SCRIPT ERROR: (?:Parse|Compile) Error: [^\r\n]+)\r?\n"
                    rb"[ \t]*at: GDScript::\w+ \((res://[^\r\n]+:\d+)\)", log)):
                detail = (issue[2] + b"\n" + issue[1]).decode("utf-8", "replace")
                raise ValueError("Replay compilation failed: " + detail)
            # Import progress can bury the concise error that the next tool call needs.
            error = next((line.removeprefix(b"REPLAY ERROR: ") for line in reversed(log.splitlines())
                          if line.startswith(b"REPLAY ERROR: ")), log[-2400:])
            raise ValueError("Godot replay failed: " + error.decode("utf-8", "replace").strip())
        for line in reversed(log.splitlines()):
            if line.startswith(MARKER):
                result = json.loads(line[len(MARKER):])
                if not isinstance(result, dict) or not isinstance(result.get("observations"), list):
                    break
                result.pop("resolved_project", None)
                result.pop("resolved_scene", None)
                if "replay_timing" in result:
                    elapsed = time.monotonic() - start
                    result["replay_timing"].update(elapsed_wall_seconds=round(elapsed, 4),
                                                   wall_remaining=max(0, round(wall_budget - elapsed, 4)))
                    inputs = [[row["physics_tick"], row["pressed"], row["actions"]] for row in result["action_stream"]]
                    result["action_stream_sha256"] = hashlib.sha256(json.dumps(inputs).encode()).hexdigest()
                if folder == "." and project != workspace.root:
                    result["resolved_project"] = project.relative_to(workspace.root).as_posix()
                if resolved_scene is not None:
                    result["resolved_scene"] = resolved_scene
                if args.get("allow_partial") and not any("value" in row for row in result["observations"]):
                    first = next((row.get("error") for row in result["observations"] if row.get("error")), None)
                    # An unavailable property or node must not erase the live scene
                    # context that can ground the next action.
                    if not args.get("sample_bodies") or not result.get("scene_landmarks"):
                        raise ValueError("Godot replay produced no observations." + (f" {first}" if first else ""))
                    result["discovery_only"] = True
                actors = result.pop("_startup_state", None)
                if actors and args.get("sample_bodies"):
                    # Expose only the scalar fields already advertised by the launch survey.
                    # These initial values are planning hints, never numbered replay samples.
                    if not result.get("input_events") and not any("call" in s for s in args["steps"]):
                        result["launch_readings"] = {
                            node + ":" + key: value
                            for node, keys in result.get("scene_properties", {}).items()
                            for key, value in actors.get(node, {}).get("values", {}).items()
                            if key in keys and type(value) in (bool, int, float)}
                    readers, spatial = [], []
                    comparisons = godot_comparisons(workspace, project, actors, readers=readers, spatial=spatial)
                    if comparisons:
                        result["startup_comparisons"] = comparisons
                    if readers:
                        result["paired_readers"] = readers
                    if spatial:
                        result["spatial_readers"] = spatial
                def encode():
                    return json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

                encoded = encode()
                for key in ("launch_readings", "scene_properties", "spatial_readers", "paired_readers", "startup_comparisons",
                            "setup_signatures", "scene_landmarks", "survey_targets", "scene_methods", "body_motion",
                            "after_steering"):
                    if len(encoded.encode("utf-8")) <= MAX_RESULT_BYTES:
                        break
                    if key in result:
                        del result[key]
                        encoded = encode()
                if len(encoded.encode("utf-8")) > MAX_RESULT_BYTES:
                    raise ValueError("Replay readings exceed 64 KiB. Request fewer fields or shorter paths.")
                return encoded
        raise ValueError("Godot exited without a replay result.")
