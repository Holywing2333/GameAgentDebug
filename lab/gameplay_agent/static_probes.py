"""Static observations of engine-native serialization. These checks never execute project code."""

from __future__ import annotations

import ast
import json
import re
import xml.etree.ElementTree as ET


GODOT = {".tscn", ".tres"}
UNITY = {".unity", ".prefab", ".asset", ".controller", ".anim"}
JSON = {".json", ".uproject", ".uplugin", ".asmdef", ".inputactions"}
XML = {".xml", ".rbxmx", ".rbxlx", ".csproj"}
DEFOLD = {".collection", ".go", ".gui", ".factory", ".collectionproxy", ".sprite", ".atlas"}
SOURCE = {".gd", ".gdshader", ".cs", ".h", ".hpp", ".cpp", ".lua", ".luau",
          ".script", ".gui_script", ".py", ".ts", ".js"}

SYMBOL = re.compile(
    r"(?:^|\s)(?:class_name|extends|class|enum|func|signal|const|var|def|function|local function|"
    r"UCLASS|UPROPERTY|UFUNCTION|USTRUCT|public|private|protected|override|virtual|"
    r"@export|@onready|on_input|on_message|init|final|update)\b|(?:\w+::\w+)\s*\(|"
    r"\.(?:connect|emit|Connect|FireServer|FireClient|AddDynamic|BindAction)\s*\("
)
HEADER = re.compile(r"^\[(\w+)\b")
FIELD = re.compile(r'(\w+)\s*=\s*"((?:\\.|[^"\\])*)"')
ASSIGN = re.compile(r"^([\w./:-]+)\s*=\s*(.+)")
DEFINITION = re.compile(r"\[(sub_resource|ext_resource)\b")
REFERENCE = re.compile(r'\b(ExtResource|SubResource)\s*\(\s*"([^"]+)"\s*\)')


def inspect(file, body):
    suffix = file.suffix.lower()
    owner = ""
    for i, line in enumerate(body.splitlines(), 1):
        text = line.strip()
        if suffix in GODOT:
            if HEADER.match(text):
                attrs = dict(FIELD.findall(text))
                if text.startswith("[node "):
                    parent = attrs.get("parent", ".").rstrip("/")
                    owner = f"{parent}/{attrs.get('name', '?')}"
                else:
                    owner = attrs.get("id", "")
                yield i, text[:600]
            elif owner and ASSIGN.match(text):
                yield i, f"{owner} :: {text[:440]}"
        elif suffix in UNITY:
            if text.startswith("--- !u!"):
                owner = text
                yield i, text
            elif re.search(r"^(?:m_Name|m_GameObject|m_Script|m_SourcePrefab|m_CorrespondingSourceObject|"
                           r"propertyPath|value|target|m_Father|m_Enabled):|\bguid:", text):
                yield i, f"{owner} :: {text[:480]}"
        elif suffix in DEFOLD:
            if re.search(r"\b(?:id|name|component|prototype|collection|material|tile_set|script):|"
                         r"^(?:instances|embedded_instances|components|nodes)\s*\{", text):
                yield i, text[:600]
        elif suffix in JSON or file.name.casefold() in {"project.godot", "game.project"} or suffix == ".ini":
            if text and not text.startswith(("#", ";")):
                yield i, text[:600]
        elif suffix in XML:
            if re.search(r"<(?:Item\b|(?:\w+)\s+name=|ProjectReference|Compile\b)", text):
                yield i, text[:600]
        elif suffix in SOURCE and SYMBOL.search(text):
            yield i, text[:600]


def _project_root(workspace, file, marker):
    parent = file.parent
    while True:
        name = (parent / marker).relative_to(workspace.root).as_posix()
        if workspace.path(name).is_file():
            return parent
        if parent == workspace.root:
            return None
        parent = parent.parent


def _file_exists(workspace, folder, rel):
    prefix = folder.relative_to(workspace.root).as_posix()
    name = rel if prefix == "." else prefix + "/" + rel
    try:
        return workspace.path(name).exists()
    except ValueError:
        return False


def _godot(workspace, file, body):
    ids = set()
    errors = []
    references = []
    root = _project_root(workspace, file, "project.godot")
    header = "[gd_scene" if file.suffix.lower() == ".tscn" else "[gd_resource"
    if not body.lstrip().startswith(header):
        errors.append("missing " + header + " header")
    for i, line in enumerate(body.splitlines(), 1):
        decl = DEFINITION.match(line.strip())
        if decl:
            attrs = dict(FIELD.findall(line))
            kind = "ExtResource" if decl[1] == "ext_resource" else "SubResource"
            identity = (kind, attrs.get("id"))
            if not identity[1] or identity in ids:
                errors.append(f"L{i} missing or duplicate {kind} id")
            ids.add(identity)
            uri = attrs.get("path", "")
            if root and uri.startswith("res://") and not _file_exists(workspace, root, uri[6:]):
                errors.append(f"L{i} missing resource {uri}")
        elif not line.lstrip().startswith((";", "#")):
            references.extend((i, match.groups()) for match in REFERENCE.finditer(line))
    for i, identity in references:
        if identity not in ids:
            errors.append(f"L{i} undefined {identity[0]} {identity[1]}")
    scope = "Godot text resource IDs"
    if root:
        scope += " and local res:// declarations"
    return scope, errors


def _rojo(workspace, file, data):
    tree = data.get("tree") if isinstance(data, dict) else None
    if not isinstance(tree, dict):
        return ["Rojo project needs a tree object"]
    errors = []
    stack = [("tree", tree)]
    while stack:
        owner, node = stack.pop()
        for key, value in node.items():
            if key == "$path":
                optional = isinstance(value, dict) and "optional" in value
                path = value["optional"] if optional else value
                if not isinstance(path, str) or not path:
                    errors.append(f"invalid $path in {owner}")
                elif not optional and not _file_exists(workspace, file.parent, path.removeprefix("./")):
                    errors.append(f"missing $path {path} in {owner}")
            elif not key.startswith("$") and isinstance(value, dict):
                stack.append((owner + "/" + key, value))
    return errors


def check(workspace, file, body):
    suffix = file.suffix.lower()
    scope = suffix
    errors = []
    if suffix in GODOT:
        scope, errors = _godot(workspace, file, body)
    elif suffix in JSON:
        scope = "JSON syntax"
        try:
            data = json.loads(body)
            if file.name.endswith(".project.json"):
                scope += " and Rojo $path bindings"
                errors = _rojo(workspace, file, data)
        except json.JSONDecodeError as exc:
            errors.append(f"L{exc.lineno} C{exc.colno} {exc.msg}")
    elif suffix in UNITY:
        scope = "Unity text serialization document anchors"
        ids = re.findall(r"(?m)^--- !u!\d+ &(-?\d+)(?: stripped)?\s*$", body)
        if not ids:
            errors.append("no Unity text serialization document headers found")
        if len(ids) != len(set(ids)):
            errors.append("duplicate local fileID declaration")
    elif suffix in XML:
        scope = "XML well-formedness"
        try:
            ET.fromstring(body)
        except ET.ParseError as exc:
            errors.append(str(exc))
    elif suffix == ".py":
        scope = "Python syntax"
        try:
            ast.parse(body)
        except SyntaxError as exc:
            errors.append(f"L{exc.lineno} {exc.msg}")
    elif suffix in DEFOLD:
        scope = "Defold literal resource bindings"
        root = _project_root(workspace, file, "game.project")
        if root is None:
            raise ValueError("Could not locate game.project for resource bindings")
        # Embedded instance data encodes quoted text inside protobuf string literals.
        for i, line in enumerate(body.splitlines(), 1):
            for rel in re.findall(r'\b(?:prototype|collection|component|script|material|tile_set):\s*"/([^"]+)"',
                                  line.replace('\\"', '"')):
                if not rel.startswith("builtins/") and not _file_exists(workspace, root, rel):
                    errors.append(f"L{i} missing /{rel}")
    else:
        raise ValueError("No static parser for this format; inspect or read its declarations")
    status = "FAIL" if errors else "PASS"
    return "\n".join([f"{status} static: {scope}"] + errors[:50])
