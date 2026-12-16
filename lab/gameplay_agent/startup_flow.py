"""Match measured component fields to candidate input bindings.

A call site describes possible flow, never proof that a branch executed. The
adapter supplies visible actor references and a read-only source resolver.
"""
from __future__ import annotations

import ast
import math
import re
from pathlib import PurePosixPath

_METHOD = re.compile(r"^\s*func\s+(\w+)\s*\(([^)]*)\)")
_ASSIGN = re.compile(r"^\s*(?:self\.)?(\w+)\s*=(?!=)\s*(.*)")
_READY = {"_enter_tree", "_ready", "_init"}


def _number(x):
    return type(x) in (int, float) and abs(x) <= 2**53 and math.isfinite(x)


def differences(bindings, fields):
    """Compare numeric scalars or explicitly ordered components. Never coerce bools."""
    out = []
    for field, pairs in bindings.items():
        actual = fields.get(field)
        if not isinstance(actual, list):
            actual = [actual]
        if not pairs or len(pairs) != len(actual):
            continue
        expected = [v for _, v in pairs]
        if all(_number(v) for v in actual + expected) and not all(
                math.isclose(x, y, rel_tol=1e-6, abs_tol=1e-6) for x, y in zip(actual, expected)):
            row = {"field": field, "measured": actual, "inputs": dict(pairs)}
            if len(pairs) > 1:
                row["input_order"] = [key for key, _ in pairs]
            out.append(row)
    return out


def _path(expr):
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and len(expr.args) == 1:
        if expr.func.id in {"int", "float"} and not expr.keywords:
            return _path(expr.args[0])
    if isinstance(expr, ast.Attribute):
        parent = _path(expr.value)
        return parent + [expr.attr] if parent else None
    if isinstance(expr, ast.Name):
        return [expr.id]
    return None


def _source_lines(code):
    """Small subset of GDScript. Skip dynamic dispatch and complex expressions."""
    current = None
    for line, text in enumerate(code.splitlines()[:4000], 1):
        if len(text) > 512 or not text.strip() or text.lstrip().startswith("#"):
            continue
        if not text[0].isspace():
            match = _METHOD.match(text)
            current = (match[1], line, text.strip()) if match else None
        elif current:
            yield current, line, text.strip()


def _calls(owner, code):
    for (method, _, _), line, text in _source_lines(code):
        if method not in _READY or not re.match(r"(?:self\.)?\w+\.\w+\(", text):
            continue
        try:
            expr = ast.parse(text, mode="eval").body
        except (SyntaxError, ValueError, RecursionError):
            continue
        if not isinstance(expr, ast.Call) or not isinstance(expr.func, ast.Attribute):
            continue
        ref = _path(expr.func.value)
        if not ref or (len(ref) != 1 and ref[:-1] != ["self"]):
            continue
        dest = owner.get("refs", {}).get(ref[-1])
        if not dest:
            continue
        values, ambiguous = {}, set()
        for arg in expr.args:
            parts = _path(arg)
            if not parts or len(parts) < 2:
                continue
            if parts[0] == "self":
                parts = parts[1:]
            value = owner.get("values", {})
            for key in parts:
                value = value.get(key) if isinstance(value, dict) else None
            if _number(value):
                if parts[-1] in values:
                    ambiguous.add(parts[-1])
                values[parts[-1]] = (".".join(parts), value)
        values = {k: v for k, v in values.items() if k not in ambiguous}
        if values:
            yield dest, expr.func.attr, values, line, text


def _receiver(code, method, values, fields):
    # Restrict inferred matches to fields initialized by the receiver's lifecycle.
    # Fields assigned by the invoked method may be intentional transformations.
    writes, assigned, signature = {}, set(), None
    for (func, start, header), line, text in _source_lines(code):
        m = _ASSIGN.match(text)
        if func == method:
            signature = [start, header[:180]]
            if m:
                assigned.add(m[1])
        if func in _READY and m:
            writes[m[1]] = (line, m[2])
    if not signature:
        return None
    bindings = {}
    for field, (line, rhs) in writes.items():
        if field in assigned or field not in fields:
            continue
        if field in values:
            bindings[field] = [values[field]]
        elif isinstance(fields[field], list) and re.match(r"Vector[234]i?\(", rhs):
            keys = re.findall(r"""\.get\(\s*["'](\w+)["']|\.(\w+)\b(?!\s*\()""", rhs)
            names = [a or b for a, b in keys]
            if names and len(set(names)) == len(names) and all(k in values for k in names):
                bindings[field] = [values[k] for k in names]
    diff = differences(bindings, fields)
    if diff:
        for row in diff:
            row["earlier_write"] = list(writes[row["field"]])
        return {"receiver_method": signature, "differences": diff[:6]}


def startup_comparisons(actors, read_source):
    """Extract compact, advisory observations from one launch, without evaluating source."""
    if not isinstance(actors, dict) or len(actors) > 64:
        return []
    rows = []
    cache = {}

    def resolve(actor):
        path = actor["script"]
        if path not in cache:
            cache[path] = read_source(path)
        return cache[path]

    for name, owner in actors.items():
        if not isinstance(owner, dict) or not owner.get("refs") or not owner.get("values"):
            continue
        try:
            caller, code = resolve(owner)
            for dest, method, inputs, line, text in _calls(owner, code):
                receiver = actors.get(dest)
                if not receiver:
                    continue
                script, receiver_code = resolve(receiver)
                summary = _receiver(receiver_code, method, inputs, receiver.get("values", {}))
                if summary:
                    rows.append({"caller": caller, "site": [line, text[:240]], "owner_node": name,
                                 "node": dest, "script": script, **summary})
                if len(rows) == 6:
                    return rows
        except (KeyError, TypeError, AttributeError, OSError, ValueError, RecursionError):
            continue
    return rows


def godot_comparisons(workspace, project, actors, *, readers=None, spatial=None):
    def read_source(resource):
        if not isinstance(resource, str) or not resource.startswith("res://") or len(resource) > 300:
            raise ValueError("Invalid script resource")
        name = PurePosixPath(resource[6:])
        if name.is_absolute() or ".." in name.parts or "\\" in resource or ":" in resource[6:] or name.suffix != ".gd":
            raise ValueError("Invalid script resource")
        rel = (project / name).relative_to(workspace.root).as_posix()
        path = workspace.path(rel)
        if not path.is_relative_to(project):
            raise ValueError("Script outside project")
        return rel, workspace._text(path)
    if spatial is not None:
        from .spatial_readers import discover
        spatial.extend(discover(actors, read_source))
    if readers is not None and isinstance(actors, dict) and len(actors) <= 64:
        from .paired_readers import paired_readers
        seen = set()
        for node, actor in actors.items():
            try:
                path = actor["script"]
                if path in seen:
                    continue
                seen.add(path)
                script, code = read_source(path)
                pair = paired_readers(code, actor["values"])
                if pair:
                    readers.append(dict(pair, node=node, script=script))
                    if len(readers) == 3:
                        break
            except (KeyError, TypeError, AttributeError, OSError, ValueError, RecursionError):
                continue
    return startup_comparisons(actors, read_source)
