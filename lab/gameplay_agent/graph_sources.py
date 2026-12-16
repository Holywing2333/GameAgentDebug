"""Translate observations from the existing tools into typed graph facts."""

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Callable

from .replay import normalize_steps, samples, scene_path


@dataclass(frozen=True)
class Extractor:
    """A local adapter for one read tool's output."""

    kind: str
    extract: Callable
    runtime: bool = False


def relative(workspace, path):
    return workspace.path(path).relative_to(workspace.root).as_posix()


def _asset(batch, path):
    return batch.node("asset", [path], path, path=path)


def _state(batch, scene, name, prop):
    actor = batch.node("instance", [scene, name], name, path=scene, object=name)
    state = batch.node("state", [scene, name, prop], f"{name}.{prop}", path=scene, object=name, property=prop)
    batch.link(state, "state_of", actor, cost=2, reverse=True)
    return state


def replay(workspace, args, output, batch):
    scene = relative(workspace, scene_path(args, output))
    metadata = json.loads(output)
    project = json.dumps({"resolved_project": metadata.get("resolved_project", args.get("project", "."))})
    batch.depends_on.add(scene)
    actions = {}
    last = None
    skipped = {entry["step"] for entry in metadata.get("skipped_steps", [])}
    for index, step in enumerate(normalize_steps(args["steps"])):
        if index in skipped:
            continue
        if "call" in step or "action" in step or "input" in step or "steer" in step:
            label = " + ".join(step["input"]) if "input" in step else step.get("call", step.get("action"))
            if "steer" in step:
                label = "steer"
            current = batch.node("action", [batch.event, index], label, step=index, object=step.get("node", "."),
                                 inputs=step.get("args", step.get("input", []))[:12], pressed=step.get("pressed"))
            batch.link(batch.root, "plays", current)
            batch.link(current, "follows", last)
            actions[index] = current
            last = current

    for index, row in enumerate(samples(args, output)):
        if "value" not in row:
            continue
        name, prop = row["node"], row["property"]
        observed_scene = scene
        if isinstance(row.get("scene"), str) and row["scene"].startswith("res://"):
            observed_scene = relative(workspace, scene_path({**args, "scene": row["scene"]}, project))
            batch.depends_on.add(observed_scene)
        state = _state(batch, observed_scene, name, prop)
        reading = batch.node("observation", [batch.event, index], f"{name}.{prop}",
                             path=observed_scene, object=name, property=prop, step=row["step"], value=row["value"],
                             phase=row["phase"], physics_tick=row["physics_tick"],
                             **{k: row[k] for k in ("checkpoint", "scene", "scene_epoch", "game_seconds") if k in row})
        batch.link(batch.root, "observed", reading)
        batch.link(reading, "measures", state)
        reference = row.get("node_reference")
        if reference is not None:
            other = batch.node("instance", [observed_scene, reference], reference, path=observed_scene, object=reference)
            batch.link(reading, "references_instance", other, cost=2)
        if (hit := row.get("hit_node")) is not None:
            collider = batch.node("instance", [observed_scene, hit], hit, path=observed_scene, object=hit)
            batch.link(reading, "collision_hit", collider, cost=2)
        action = actions.get(row["step"])
        if action is not None:
            batch.link(reading, "returned_by", action)
        else:
            preceding = next((actions[i] for i in reversed(actions) if i < row["step"]), None)
            batch.link(reading, "sampled_after", preceding)
        batch.selectors[f"/observations/{index}/value"] = reading


def _godot_guards(workspace, batch, scene, owner, prop, source, version):
    """Index direct assignments below a textual GDScript if guard."""
    file = workspace.path(source)
    if file.stat().st_size > 2 * 1024 * 1024:
        return
    raw = file.read_bytes()
    if hashlib.sha256(raw).hexdigest() != version:
        return
    lines = raw.decode("utf-8-sig").expandtabs(4).splitlines()
    condition = re.compile(r"^( +)if\s+([^#:]+):\s*(?:#.*)?$")
    assignment = re.compile(r"^([ ]*)(\w+)\s*=(?!=)")
    function = ""
    for i, line in enumerate(lines):
        method = re.match(r"^func\s+(\w+)\s*\(", line)
        if method:
            function = method[1]
        elif line and not line[0].isspace() and not line.startswith("#"):
            function = ""
        guard = condition.match(line)
        if not function or not guard or not re.search(rf"\b{re.escape(prop)}\b", guard[2]):
            continue
        cursor, indent = i + 1, None
        while cursor < len(lines):
            child = lines[cursor]
            cursor += 1
            if not child.strip() or child.lstrip().startswith("#"):
                continue
            level = len(child) - len(child.lstrip(" "))
            if level <= len(guard[1]):
                break
            if indent is None:
                indent = level
            write = assignment.match(child)
            if level != indent or not write or write[2] == prop:
                continue
            location = batch.node("guard_rule", [source, function, i+1], f"{function}: {guard[2].strip()}",
                                  path=source, function=function, line=i+1, version=version)
            batch.link(_state(batch, scene, owner, write[2]), "guarded_assignment", location, cost=5)
            batch.link(location, "mentions", _state(batch, scene, owner, prop))
            batch.link(location, "in_asset", _asset(batch, source))


def ownership(workspace, args, output, batch):
    path = relative(workspace, args["path"])
    owner = args["object"]
    if args.get("source_id") is not None:
        owner += "/" + args["source_id"]
    prop = args["property"]
    batch.depends_on.add(path)
    data = json.loads(output)
    for source in data.get("sources", {}):
        batch.depends_on.add(relative(workspace, source))
    if path.endswith(".tscn"):
        batch.watch_suffixes.add("project.godot")
    else:
        # A new or changed .meta can change Unity GUID resolution.
        batch.watch_suffixes.add(".meta")
    subject = _state(batch, path, owner, prop)
    batch.link(batch.root, "traces", subject)
    for source, version in data.get("sources", {}).items():
        if path.endswith(".tscn") and source.endswith(".gd"):
            # Static layout is a clue to the assignment site. Runtime checks
            # still decide whether a branch actually changed saved behavior.
            _godot_guards(workspace, batch, path, owner, prop, source, version)
    for index, row in enumerate(data["declarations"]):
        source = relative(workspace, row["path"])
        batch.depends_on.add(source)
        address = {key: row[key] for key in ("object", "property", "layer", "line", "version", "value")}
        if "anchor" in row:
            address["anchor"] = row["anchor"]
        declaration = batch.node("declaration", [source, row["object"], prop, row["line"]],
                                 f"{row['object']}.{prop}", path=source, **address)
        # Earlier layers in the native trace are closer to the instance.
        batch.link(subject, "declared_at", declaration, cost=1 + min(index, 5))
        batch.link(declaration, "in_asset", _asset(batch, source))
        batch.selectors[f"/declarations/{index}/value"] = declaration


def blueprint(workspace, args, output, batch):
    path = relative(workspace, args["path"])
    batch.depends_on.add(path)
    batch.link(batch.root, "inspects", _asset(batch, path))
    data = json.loads(output)
    if len(output) <= 20000 and isinstance(data, list):
        batch.material = output
    name = args.get("graph")
    if not name:
        for row in data:
            flow = batch.node("blueprint_graph", [path, row["name"]], row["name"], path=path, graph=row["name"])
            batch.link(batch.root, "lists_graph", flow)
        return

    def pin(node, port, direction, **data):
        return batch.node("pin", [path, name, node, port, direction], f"{node}.{port}", path=path,
                          graph=name, object=node, pin=port, direction=direction, **data)

    if "edge" in args:
        edge = args["edge"]
        if type(data.get("connected")) is bool:
            batch.material = json.dumps({"connected": data["connected"]})
        src = pin(edge["from_node"], edge["from_pin"], "out")
        dst = pin(edge["to_node"], edge["to_pin"], "in")
        batch.link(batch.root, "checks_source", src)
        batch.link(batch.root, "checks_destination", dst)
        if data["connected"] is True:
            batch.link(src, "wired_to", dst, reverse=True)
        batch.selectors["/connected"] = dst
        return

    for index, row in enumerate(data):
        node = row["id"]
        symbol = batch.node("blueprint_node", [path, name, node], row["title"], path=path, graph=name, object=node)
        batch.link(batch.root, "shows_node", symbol)
        for offset, (port, direction, value, links) in enumerate(row["pins"]):
            if direction not in ("in", "out"):
                continue
            endpoint = pin(node, port, direction, default=value)
            batch.link(symbol, "has_pin", endpoint, reverse=True)
            batch.selectors[f"/{index}/pins/{offset}/2"] = endpoint
            for position, link in enumerate(links):
                other = pin(link["node"], link["pin"], "in" if direction == "out" else "out")
                # Navigate both upstream and downstream while retaining native edge direction.
                src, dst = (endpoint, other) if direction == "out" else (other, endpoint)
                batch.link(src, "wired_to", dst, reverse=True)
                batch.selectors[f"/{index}/pins/{offset}/3/{position}/node"] = other
                batch.selectors[f"/{index}/pins/{offset}/3/{position}/pin"] = other


def location(workspace, args, output, batch):
    path = relative(workspace, args["path"])
    batch.depends_on.add(path)
    if batch.tool == "read":
        # The harness appends this marker after cutting an arbitrarily long result.
        # A partial final line must not become an exact edit anchor.
        batch.material = (output.removesuffix("\n[truncated]").rpartition("\n")[0]
                          if output.endswith("\n[truncated]") else output)[:20000]
    asset = _asset(batch, path)
    batch.link(batch.root, "inspects", asset)
    for line in output.splitlines()[:16]:
        match = re.match(r"(\d+):\s*(\S.*)", line)
        if match:
            node = batch.node("source_line", [path, match[1]], match[2][:100], path=path, line=int(match[1]))
            batch.link(asset, "shows_line", node)


EXTRACTORS = {
    "godot_replay": Extractor("runtime", replay, runtime=True),
    "ue_replay": Extractor("runtime", replay, runtime=True),
    "trace_property": Extractor("ownership", ownership),
    "bp_graph": Extractor("blueprint", blueprint),
    "inspect": Extractor("source", location),
    "read": Extractor("source", location),
}
