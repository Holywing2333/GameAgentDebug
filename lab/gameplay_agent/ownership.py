"""Resolve serialized property declarations, then edit one previously observed owner."""

from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import PurePosixPath
import re

from .harness import Tool


SCALAR = re.compile(r'(?:true|false|[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?|"(?:[^"\\\r\n]|\\.)*")')
NUMBER = re.compile(r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?')
GODOT_COMPONENTS = {"Vector2": 2, "Vector3": 3, "Vector4": 4, "Transform2D": 6, "Transform3D": 12}
GODOT_LITERAL = re.compile(r'(Vector[234]|Transform[23]D)\(([^()\r\n]*)\)')
ATTRIBUTE = re.compile(r'(\w+)="([^"]*)"')
GODOT_SECTION = re.compile(r'^\[(\w+)\b(.*)\]\s*$')
UNITY_DOC = re.compile(r'^--- !u!(\d+) &(-?\d+)(?: stripped)?\s*$')
GUID = re.compile(r'\bguid:\s*([0-9a-fA-F]{32})\b')
FILE_ID = re.compile(r'\bfileID:\s*(-?\d+)\b')


def _godot_name_key(name):
    return name.casefold().replace("_", "").replace("-", "").replace(" ", "")


def _godot_object_hints(node, sections, resources):
    """Rank serialized instance paths without selecting an owner for a write."""
    leaf = node.rsplit("/", 1)[-1]
    key = _godot_name_key(leaf)
    if not key:
        return []
    tiers = [[], [], [], []]
    for name, (instance, _) in sections.items():
        candidate = name.rsplit("/", 1)[-1]
        candidate_key = _godot_name_key(candidate)
        if candidate.casefold() == leaf.casefold():
            tier = 0
        elif candidate_key == key:
            tier = 1
        elif candidate_key.startswith(key) and candidate_key[len(key):].isdecimal():
            tier = 2
        elif _godot_name_key(PurePosixPath(resources.get(instance) or "").stem) == key:
            tier = 3
        else:
            continue
        tiers[tier].append(name)
    return next((sorted(tier)[:4] for tier in tiers if tier), [])


def editable_type(path, value):
    if SCALAR.fullmatch(value):
        return "scalar"
    literal = GODOT_LITERAL.fullmatch(value) if path.endswith(".tscn") else None
    if literal is not None:
        kind = literal[1]
        components = [part.strip() for part in literal[2].split(",")]
        if len(components) == GODOT_COMPONENTS[kind] and all(
            NUMBER.fullmatch(part) and math.isfinite(float(part)) for part in components
        ):
            return kind
    return None


@dataclass
class Source:
    path: str
    version: str
    lines: list


class Ownership:
    """Record serialized property declarations and resolve edits against those observations."""

    def __init__(self):
        self.observed = {}

    @staticmethod
    def source(ws, path):
        file = ws.path(path)
        if not file.is_file() or file.stat().st_size > 2 * 1024 * 1024:
            raise ValueError("Trace needs a UTF-8 serialized file up to 2 MiB")
        data = file.read_bytes()
        return Source(file.relative_to(ws.root).as_posix(), hashlib.sha256(data).hexdigest(),
                      data.decode("utf-8-sig").splitlines())

    def declaration(self, source, owner, prop, level, line, match):
        value = match["value"]
        record = {"path": source.path, "object": owner, "property": prop, "layer": level,
                  "line": line + 1, "version": source.version, "value": value}
        if editable_type(source.path, value):
            # Bind the edit token to the owner, property and file bytes observed this run.
            anchor = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()[:24]
            self.observed[anchor] = (record.copy(), match.span("value"))
            record["anchor"] = anchor
        return record

    def godot(self, ws, path, node, prop, seen, rows, notes, load):
        if (path, node) in seen or len(seen) >= 16:
            notes.append("Scene inheritance cycle or depth limit")
            return
        seen.add((path, node))
        source = load(path)
        resources, sections = {}, {}
        current = None
        for i, line in enumerate(source.lines):
            header = GODOT_SECTION.match(line)
            if header:
                current = None
                fields = dict(ATTRIBUTE.findall(header[2]))
                if header[1] == "ext_resource":
                    resources[fields.get("id")] = fields.get("path")
                if header[1] == "node":
                    parent = fields.get("parent")
                    name = "." if parent is None else str(PurePosixPath(parent) / fields["name"])
                    instance = re.search(r'\binstance=ExtResource\("([^"]+)"\)', header[2])
                    current = (instance[1] if instance else "", [])
                    sections[name] = current
            elif current is not None:
                current[1].append(i)
        project = ws.path(path).parent
        while project != ws.root and not (project / "project.godot").is_file():
            project = project.parent

        def resource(ref):
            uri = resources.get(ref)
            if not uri or not uri.startswith("res://") or not (project / "project.godot").is_file():
                return None
            rel = project.relative_to(ws.root) / uri[6:]
            return ws.path(rel.as_posix()).relative_to(ws.root).as_posix()

        entry = sections.get(node)
        if entry:
            script = ""
            for i in entry[1]:
                match = re.fullmatch(rf"{re.escape(prop)}\s*=\s*(?P<value>.+?)\s*", source.lines[i])
                if match:
                    layer = "scene_instance" if entry[0] or node != "." else "scene_default"
                    rows.append(self.declaration(source, node, prop, layer, i, match))
                binding = re.fullmatch(r'script\s*=\s*ExtResource\("([^"]+)"\)\s*', source.lines[i])
                if binding:
                    script = binding[1]
            script_path = resource(script)
            if script_path and script_path.endswith(".gd"):
                script_source = load(script_path)
                for i, line in enumerate(script_source.lines):
                    match = re.fullmatch(rf"(?:@export\w*(?:\([^\n]*\))?\s+)?var\s+{re.escape(prop)}"
                                         rf"(?:\s*:\s*\w+)?\s*:?=\s*(?P<value>{SCALAR.pattern})\s*(?:#.*)?", line)
                    if match:
                        rows.append(self.declaration(script_source, "script", prop, "script_default", i, match))
        # Children inherited from another scene may have no local section.
        for name in sorted(sections, key=len, reverse=True):
            if name != "." and node != name and not node.startswith(name + "/"):
                continue
            ref = sections[name][0]
            if not ref:
                continue
            parent_path = resource(ref)
            if parent_path and parent_path.endswith(".tscn"):
                nested = "." if node == name else node if name == "." else node[len(name)+1:]
                self.godot(ws, parent_path, nested, prop, seen, rows, notes, load)
            else:
                notes.append("Instanced scene is not an external text scene")
            break
        if entry is None and not rows:
            paths = _godot_object_hints(node, sections, resources)
            if paths:
                notes.append("Use a full node path from the scene root. Matches include " + ", ".join(paths))

    def unity(self, ws, path, object_id, prop, target, rows, notes, seen, load):
        if (path, object_id) in seen or len(seen) >= 12:
            notes.append("Prefab cycle or depth limit")
            return
        seen.add((path, object_id))
        source = load(path)
        docs = [(m[1], m[2], i) for i, line in enumerate(source.lines) if (m := UNITY_DOC.match(line))]
        doc = next((i for i, (_, key, _) in enumerate(docs) if key == object_id), None)
        if doc is None:
            notes.append("Local fileID absent from text serialization")
            return
        kind, _, start = docs[doc]
        end = docs[doc+1][2] if doc+1 < len(docs) else len(source.lines)
        upstream = None
        if kind == "1001":  # PrefabInstance -> source object's local fileID
            if target is None:
                raise ValueError("A PrefabInstance trace needs source_id, the source component's fileID")
            active_target = active_property = False
            source_guid = override_guid = None
            for i in range(start+1, end):
                line = source.lines[i]
                text = line.strip()
                if text.startswith("- target:"):
                    key, guid = FILE_ID.search(text), GUID.search(text)
                    active_target = bool(key and key[1] == target and guid)
                    override_guid = guid[1] if guid else None
                    active_property = False
                elif text.startswith("propertyPath:"):
                    active_property = text.partition(":")[2].strip() == prop
                elif active_target and active_property and text.startswith("value:"):
                    match = re.fullmatch(r"\s*value:\s*(?P<value>.*?)\s*", line)
                    rows.append(self.declaration(source, object_id + "/" + target, prop, "prefab_override", i, match))
                    upstream = (override_guid, target)
                elif text.startswith("m_SourcePrefab:"):
                    guid = GUID.search(text)
                    source_guid = guid[1] if guid else None
            upstream = upstream or (source_guid, target)
        else:
            for i in range(start+1, end):
                text = source.lines[i]
                match = re.fullmatch(rf"  {re.escape(prop)}:\s*(?P<value>.*?)\s*", text)
                if match:
                    rows.append(self.declaration(source, object_id, prop, "serialized_component", i, match))
                if text.startswith("  m_CorrespondingSourceObject:"):
                    guid, key = GUID.search(text), FILE_ID.search(text)
                    if guid and key:
                        upstream = (guid[1], key[1])
        if upstream and upstream[0]:
            guid, key = upstream
            hits = ws.run("search", {"query": "guid: " + guid, "pattern": "*.meta", "limit": 10}, writable=False)
            refs = re.findall(r"^(.+\.prefab)\.meta:\d+: guid: " + guid + r"\s*$", hits, flags=re.M)
            if len(refs) == 1:
                self.unity(ws, refs[0], key, prop, None, rows, notes, seen, load)
            else:
                notes.append("Source prefab unresolved for GUID " + guid + " fileID " + key)

    def trace(self, ws, args, timeout):
        path, owner, prop = args["path"], args["object"], args["property"]
        if not isinstance(prop, str) or not re.fullmatch(r"[\w.\[\]/]+", prop):
            raise ValueError("Supply a serialized property name")
        if not isinstance(owner, str) or not owner or len(owner) > 512:
            raise ValueError("Supply a Godot node path or a Unity local fileID string")
        rows, notes, sources = [], [], {}

        def load(relative):
            source = self.source(ws, relative)
            sources[source.path] = source.version
            return source

        if path.endswith(".tscn"):
            self.godot(ws, path, owner, prop, set(), rows, notes, load)
        elif path.endswith((".unity", ".prefab", ".asset")):
            self.unity(ws, path, owner, prop, args.get("source_id"), rows, notes, set(), load)
        else:
            raise ValueError("Trace supports Godot text scenes and Unity text serialization")
        return json.dumps({"declarations": rows, "notes": notes, "sources": sources},
                          ensure_ascii=False, separators=(",", ":"))

    def edit(self, ws, args, timeout):
        """Check the observed version before replacing one declaration and reading it back."""
        record, (start, end) = self.observed.get(args["anchor"], (None, (0, 0)))
        value = args["value"]
        if not record or record["path"] != args["path"]:
            raise ValueError("Anchor must come from trace_property on this exact owner path")
        source = self.source(ws, record["path"])
        if source.version != record["version"]:
            raise ValueError("Asset changed since inspection; trace it again")
        old_type = editable_type(source.path, record["value"])
        new_type = editable_type(source.path, value) if isinstance(value, str) else None
        if new_type is None or old_type != new_type:
            raise ValueError("Use a serialized scalar or keep the observed Godot vector or transform type and dimension")
        i = record["line"] - 1
        old = source.lines[i]
        new = old[:start] + value + old[end:]
        ws.run("edit", {"path": source.path, "old": old, "new": new, "start": i+1}, writable=True)
        saved = self.source(ws, source.path)
        if saved.lines[i] != new:
            raise ValueError("Property readback differs from requested value")
        return json.dumps({"path": source.path, "object": record["object"], "property": record["property"],
                           "before": record["value"], "after": value, "version": saved.version})

    def impact(self, ws, scene, args, peers):
        record, _ = self.observed.get(args["anchor"], (None, None))
        if record is None or record["path"] != args["path"]:
            raise ValueError("Use an anchor returned by trace_property")
        if self.source(ws, record["path"]).version != record["version"]:
            raise ValueError("Asset changed since inspection; trace it again")
        affected, shadowed, unresolved = [], [], []
        for node in peers:
            trace = json.loads(self.trace(ws, {"path": scene, "object": node, "property": record["property"]}, 0))
            owners = trace["declarations"]
            if not owners or trace["notes"]:
                unresolved.append(node)
            elif owners[0].get("anchor") == args["anchor"]:
                affected.append(node)
            elif any(owner.get("anchor") == args["anchor"] for owner in owners[1:]):
                shadowed.append(node)
        return {"predicted_affected": affected, "shadowed": shadowed, "unresolved": unresolved,
                "basis": "serialized_precedence"}

    def register(self, modules):
        modules.tools["trace_property"] = Tool(
            'args {path,object,property,source_id?}. Trace persistent declarations in Godot .tscn (object "." or '
            'full path relative to the scene root, such as Devices/MovingPlatform) and Unity text assets '
            '(object = local fileID string; for PrefabInstance also '
            'source_id = source component fileID string). Returns native owners and version-bound edit anchors for '
            'scalars and Godot scene vectors and transforms. Use bounded text edit for other forms without an anchor. '
            'These are serialized values; verify live behavior separately.', False, self.trace)
        modules.tools["set_observed_value"] = Tool(
            "args {path,anchor,value}. Set one exact declaration from trace_property. Copy its path and anchor, "
            "supply value as serialized text. Keep the vector or transform type and dimension. Retrace stale observations.",
            True, self.edit, single_destination=True)
        modules.trial_editors["set_observed_value"] = self.impact
