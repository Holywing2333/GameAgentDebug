"""Replay a short gameplay trace inside an operator-selected, local Godot 4 image."""

from __future__ import annotations

from collections import Counter
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from itertools import islice
from pathlib import Path, PurePosixPath

from . import evidence
from .startup_flow import godot_comparisons
from .replay import normalize_steps, observation_members, samples


INPUT_EXAMPLE = (
    'Minimal input contract, replace placeholders with declared names and the relevant actor: '
    '{"steps":[{"input":["ACTION"],"frames":12},{"node":"ACTOR","observe":"PROPERTY"}]}. '
    'Put project, scene and allow_partial on args, outside steps. For multiple nodes use Node:property, '
    'omit the outer node for that form. Use scene_properties for exact script fields, scene_methods for calls. '
    'A setup call resets the input sequence. Send input after the last setup call.'
)


DESCRIPTION = (
    'Args {project,scene,steps}. Replay in a fresh Godot 4 instance. Use a res:// scene path and '
    'set project to the workspace-relative Godot folder when needed. Use exact scene-relative node '
    'paths, with . for the scene root. Each step has one of call, action, input, wait, or observe. Call existing script methods '
    'with JSON scalar arguments, vectors such as {"vector3":[1,2,3]}, or a live world position such as '
    '{"position_of":"Landmarks/Start","offset":[0,0.25,0]}. Send InputMap events, '
    'wait 1-240 physics frames per step, and observe named '
    'properties or numeric components such as global_position.x. For several properties on a node, '
    'use an array such as {"node":"Actor","observe":["position.x","position.y"]}. To read '
    'different actors in the same physics frame, use {"observe":["Player:position.x","Deck:position.x"]}. '
    'Measure motion over a window with {"watch":{"node":"Deck","observe":"position.x","every":30,"count":6}}. '
    'Query actual collision bodies during physics with {"ray":{"origin":"Trigger","offset":[0,0.25,0],'
    '"delta":[0,-3,0],"mask":1}}. The ray reports distance or null for a miss, and the hit node path when available. '
    'Add "measure":"hit" inside ray for a boolean check. '
    'Put wait in a separate step. Use {"input":["move_right","jump"],"frames":16} to press '
    'listed InputMap actions together, advance physics, and release them. On CharacterBody2D or '
    'CharacterBody3D, read is_on_floor() and get_platform_velocity().x through observe. '
    'For a single visible axis-aligned Sprite2D on an actor or direct child, visual_span.x or .y gives '
    'the image bounds in the parent frame, or [] if unavailable. This is not a physics shape. '
    'An input or wait can stop early with until:{node:"Player",observe:"position.x",expect:{min:3}}. '
    'Its boolean observation records whether the condition was reached within the step limit. '
    'Put the actor path in node, method arguments in args, and a boolean pressed value on action steps. '
    'To sample a verified script getter, attach capture with JSON pointers into its actual return value. '
    'Use capture:[""] for a scalar return or a scene-relative path returned by a Node getter. '
    'Each selected value becomes one observation. Use JSON Pointer to select it for a check. '
    'For collision and motion, send the actual input and wait for physics. A reading immediately '
    'after a script call can precede engine synchronization. If a setup call abbreviates the scenario, '
    'identify the starting condition of that replay and keep cold-start evidence separate. In exploratory '
    'replays, allow_partial:true retains available property observations and records each failed read. '
    'The replay returns declared input_actions, dispatched input_events, and public methods. Set sample_bodies:true '
    'to discover exact spatial landmark paths, actor positions, and argument signatures for player and scene root methods.'
)
MARKER = b"GAMEPLAY_REPLAY_RESULT="
PROBE = Path(__file__).with_name("godot_probe.gd")
# Keep literals representable in Godot builds with single-precision vectors.
MAX_VECTOR_COMPONENT = 3.4028234663852886e38
PROPERTY = r"[A-Za-z_]\w*(?:\.[xyzwrgba])?|is_on_floor\(\)|get_platform_velocity\(\)(?:\.[xyz])?"
COMMAND = """
set -eu
mkdir -p /tmp/project
cp -R /candidate/. /tmp/project/
chmod -R u+w /tmp/project
cd /tmp/project
godot --headless --path . --import
exec godot --headless --fixed-fps 60 --path . --script /probe.gd -- /spec.json
"""


def _node(value):
    if not isinstance(value, str) or len(value) > 256:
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


def _validate_until(condition):
    if (not isinstance(condition, dict) or condition.keys() - {"node", "observe", "expect"}
            or not isinstance(condition.get("observe"), str) or not re.fullmatch(PROPERTY, condition["observe"])
            or "expect" not in condition):
        raise ValueError("until requires one observe property, expect, and an optional node.")
    expectation = condition["expect"]
    if not (evidence._scalar(expectation) or evidence._interval(expectation)):
        raise ValueError("until expects a JSON scalar or an inclusive numeric interval.")
    _node(condition.get("node", "."))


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


def _spec(args):
    scene = args.get("scene")
    if not isinstance(scene, str) or not scene.startswith("res://") or not scene.endswith((".tscn", ".scn")):
        raise ValueError("scene must name a res:// scene.")
    relative = scene[6:]
    if not relative or any(part in ("", ".", "..") for part in relative.split("/")) or any(c in relative for c in "\\:\0"):
        raise ValueError("scene must be within the selected project.")
    steps = args.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= 64:
        raise ValueError("Supply 1-64 replay steps.")
    allow_partial = args.get("allow_partial", False)
    if type(allow_partial) is not bool:
        raise ValueError("allow_partial must be a boolean.")
    sample_bodies = args.get("sample_bodies", False)
    if type(sample_bodies) is not bool:
        raise ValueError("sample_bodies must be a boolean.")
    frames = observations = 0
    normalized = normalize_steps(steps)
    if len(normalized) > 64:
        raise ValueError("The expanded replay exceeds 64 steps.")
    for step in normalized:
        fields = set(step)
        if "until" in fields:
            fields.remove("until")
            if fields not in ({"wait"}, {"input", "frames"}):
                raise ValueError("until can be used in a wait or combined input step.")
            _validate_until(step["until"])
            observations += 1
        if fields == {"wait"}:
            if type(step["wait"]) is not int or not 1 <= step["wait"] <= 240:
                raise ValueError("Wait 1-240 physics frames per step.")
            frames += step["wait"]
        elif fields == {"action", "pressed"}:
            if type(step["pressed"]) is not bool or not isinstance(step["action"], str) or not step["action"]:
                raise ValueError("InputMap step requires an action name and a pressed boolean.")
        elif fields == {"input", "frames"}:
            actions, count = step["input"], step["frames"]
            if (not isinstance(actions, list) or not 1 <= len(actions) <= 4
                    or any(not isinstance(action, str) or not action.strip() for action in actions)
                    or len(set(actions)) != len(actions) or type(count) is not int or not 1 <= count <= 240):
                raise ValueError("An input step requires 1-4 distinct action names and 1-240 frames.")
            frames += count
        elif fields == {"ray"}:
            _validate_ray(step["ray"])
            frames += 1
            observations += 1
        elif "call" in step or "observe" in step:
            field = "call" if "call" in step else "observe"
            allowed = {field, "node", "args", "capture"} if field == "call" else {field, "node"}
            name = PROPERTY if field == "observe" else r"[A-Za-z_]\w*"
            if "wait" in step:
                raise ValueError('Put {"wait": N} in its own step before the call or observation.')
            members = observation_members(step) if field == "observe" else [(step.get("node", "."), step[field])]
            if (set(step) - allowed or not 1 <= len(members) <= 8 or any(
                    not isinstance(member, str) or not re.fullmatch(name, member) for _, member in members)):
                raise ValueError("Supply a gameplay method or property name and put the object path in node.")
            for owner, _ in members:
                _node(owner)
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
            raise ValueError("Each step must specify call, action, input, wait, observe, watch or ray.")
    if frames > 1200 or not 1 <= observations <= 64:
        raise ValueError("A replay needs 1-64 observations and may wait up to 1200 frames.")
    wire = json.dumps({"scene": scene, "steps": normalized, "allow_partial": allow_partial,
                       "sample_bodies": sample_bodies}, allow_nan=False)
    if len(wire) > 16384:
        raise ValueError("Replay specification exceeds 16 KiB.")
    return relative, wire


def _presses(step):
    if "input" in step:
        return step["input"]
    return [step["action"]] if step.get("pressed") is True else []


def _sets_up_scene(step):
    return "call" in step and "capture" not in step


def planned_interaction(args):
    """Validate the request before running a turn reserved for gameplay input."""
    _, wire = _spec(args)
    pressed = advanced = False
    for step in json.loads(wire)["steps"]:
        if _sets_up_scene(step):
            pressed = advanced = False
        elif "input" in step:
            pressed = advanced = True
        elif _presses(step):
            pressed = True
            advanced = False
        elif pressed and "wait" in step:
            advanced = True
        if advanced and ("observe" in step or "capture" in step or "until" in step or "ray" in step):
            return True
    return False


def interaction_samples(args, output):
    """Identify measured rows after a validated InputMap press and a physics step."""
    try:
        steps = normalize_steps(args["steps"])
        readings = samples(args, output)
        expected = [(index, _presses(step)) for index, step in enumerate(steps) if _presses(step)]
        events = json.loads(output)["input_events"]
        ticks = {}
        previous_tick = -1
        for (index, actions), event in zip(expected, events, strict=True):
            tick = event["physics_tick"]
            if (type(event["step"]) is not int or event["step"] != index or event["actions"] != actions
                    or type(tick) is not int or tick < 0 or tick < previous_tick):
                return frozenset()
            ticks[index] = previous_tick = tick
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
    """A missing optional field need not erase the other same-frame observations."""
    if not isinstance(args, dict) or "allow_partial" in args or not isinstance(args.get("steps"), list):
        return None
    for step in args["steps"]:
        if isinstance(step, dict) and isinstance(step.get("observe"), list) and len(step["observe"]) > 1:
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
    script_error = False

    def drain():
        nonlocal script_error
        with process.stdout as stream:
            overlap = b""
            while chunk := stream.read(8192):
                script_error |= b"SCRIPT ERROR:" in overlap + chunk
                overlap = chunk[-16:]
                tail.extend(chunk)
                del tail[:-65536]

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
    return code, bytes(tail), script_error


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
        return True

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

    @classmethod
    def input_context(cls, workspace):
        """Read visible project settings to ground the next replay request."""
        project = cls._project(workspace, ".")
        relative = project.relative_to(workspace.root).as_posix()
        settings = workspace.path((project / "project.godot").relative_to(workspace.root).as_posix())
        with settings.open(encoding="utf-8-sig") as stream:
            lines = stream.read(128_000).splitlines()
        section = main_scene = ""
        actions = []
        for line in lines:
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1]
            elif section == "application" and line.startswith("run/main_scene="):
                main_scene = line.partition("=")[2].strip('"')
            elif section == "input":
                match = re.fullmatch(r'("[^"]+"|[^=\s]+)\s*=\s*\{', line)
                if match:
                    actions.append(match[1].strip('"'))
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
        context = {"project": relative, "main_scene": main_scene, "scenes": scenes,
                   "declared_input_actions": actions[:32]}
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
                           str(root), str(project), str(self.binary), str(PROBE), str(spec)]
                runner_env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}
                container = None
            else:
                command = [
                    "docker", "run", "--rm", "--name", name, "--pull=never", "--network=none",
                    "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                    "--user=65534:65534", "--memory=1536m", "--memory-swap=1536m", "--cpus=2",
                    "--pids-limit=160", "--log-driver=none", "--tmpfs", "/tmp:rw,nosuid,nodev,size=768m,mode=1777",
                    "-e", "HOME=/tmp", "-v", f"{project}:/candidate:ro", "-v", f"{PROBE.resolve()}:/probe.gd:ro",
                    "-v", f"{spec}:/spec.json:ro", "--entrypoint", "/bin/sh", self.image, "-c", COMMAND,
                ]
                runner_env, container = None, name
            try:
                code, log, script_error = _run_bounded(command, min(timeout, 120), container=container, env=runner_env)
            except subprocess.TimeoutExpired:
                raise TimeoutError("Godot replay timed out.") from None
        if code or script_error:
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
                    readers, spatial = [], []
                    comparisons = godot_comparisons(workspace, project, actors, readers=readers, spatial=spatial)
                    if comparisons:
                        result["startup_comparisons"] = comparisons
                    if readers:
                        result["paired_readers"] = readers
                    if spatial:
                        result["spatial_readers"] = spatial
                encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                if len(encoded) > 20000 and "scene_properties" in result:
                    # Optional discovery must not truncate the observation payload.
                    result.pop("scene_properties")
                    encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                if len(encoded) > 20000 and "spatial_readers" in result:
                    result.pop("spatial_readers")
                    encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                if len(encoded) > 20000 and "paired_readers" in result:
                    result.pop("paired_readers")
                    encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                if len(encoded) > 20000 and "startup_comparisons" in result:
                    result.pop("startup_comparisons")
                    encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                return encoded
        raise ValueError("Godot exited without a replay result.")
