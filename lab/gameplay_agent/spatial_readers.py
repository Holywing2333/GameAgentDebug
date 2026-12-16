"""Cross-check local positions against scalar origins used by another actor.

An arbitrary difference from a sprite pivot is not a defect. Only propose a
review when a sibling distance test and a second use both imply an origin,
and placement and the scalar independently project the same stored input.
"""
import ast
import hashlib
import json
import math
import re
from pathlib import PurePosixPath

from .paired_readers import _single_returns, _arithmetic
from .startup_flow import _number


_TICKS = (0, 1, 12)
_WRITE = re.compile(r"^(?:self\.)?position(?:\.([xyz]))?\s*([+\-*/]?=)(?!=)\s*(.*)")
_REF = r"[A-Za-z_]\w*"


def _lines(code):
    for i, line in enumerate(code.splitlines()[:4000], 1):
        text = line.split("#", 1)[0].strip()
        if text and len(text) <= 450:
            yield i, text


def _placements(code):
    writes = {}
    for line, text in _lines(code):
        if re.match(r"(?:self\.)?(?:global_position|transform|global_transform)(?:\.\w+)*\s*[-+*/]?=(?!=)", text):
            return {}
        m = _WRITE.match(text)
        if not m:
            continue
        try:
            expr = ast.parse(m[3], mode="eval").body
        except (SyntaxError, ValueError, RecursionError):
            return {}
        if m[2] != "=":
            return {}
        if m[1]:
            parts = [(m[1], expr)]
        elif (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and
              expr.func.id in ("Vector2", "Vector3") and len(expr.args) == int(expr.func.id[-1])):
            parts = zip("xyz", expr.args)
        else:
            return {}
        for axis, part in parts:
            writes[axis] = None if axis in writes else (part, [line, text])
    return {axis: item for axis, item in writes.items() if item}


def _uses(owner, refs, component, method, axis):
    """Resolve an absolute distance and, independently, mirrored bounds in one scope."""
    node = PurePosixPath(refs[component])
    call = re.escape(component + "." + method) + r"\(\s*\)"
    location = r"(?:self\.)?(" + _REF + r")\.position\." + axis
    origin = r"(?:self\.)?" + call
    distance = re.compile(r"\babsf?\(\s*(?:" + location + r"\s*-\s*" + origin + "|" +
                          origin + r"\s*-\s*" + location + r")\s*\)\s*<")
    alias = re.compile(r"var\s+(" + _REF + r")\s*:?\s*=\s*(?:self\.)?" + call + r"$")
    test, mirrored, pivot = None, [], None
    for n, line in _lines(owner):
        if '"' in line or "'" in line:
            continue
        if line.startswith("func "):
            pivot = None
        if m := distance.search(line):
            peer = refs.get(m[1] or m[2])
            if isinstance(peer, str) and peer != str(node) and PurePosixPath(peer).parent == node.parent:
                test = {"peer": peer, "distance": [n, line]}
        if m := alias.fullmatch(line):
            pivot = re.compile(r"\b"+re.escape(m[1])+r"\s*([+-])\s*("+_REF+r"(?:\."+_REF+r")*|\d+(?:\.\d+)?)(?=\s*[,)]|\s*$)")
            base, ends = [n, line], {}
        elif pivot:
            for m in pivot.finditer(line):
                ends[m[1], m[2]] = [n, line]
                if ("+", m[2]) in ends and ("-", m[2]) in ends:
                    mirrored = [base, ends["-", m[2]], ends["+", m[2]]]
    if test:
        return dict(test, mirrored=mirrored)


def _candidates(code, fields, owner, refs, component):
    placements = _placements(code)
    if not placements:
        return
    for name, (param, expr, number, old) in _single_returns(code):
        if param or any(isinstance(n, (ast.Add, ast.Sub, ast.Mod)) for n in ast.walk(expr)):
            # An explicit displacement can be part of the mechanic.
            continue
        inputs = {n.id for n in ast.walk(expr) if isinstance(n, ast.Name) and _number(fields.get(n.id))}
        if len(inputs) != 1 or not _arithmetic(expr, next(iter(inputs)), {"float"}):
            continue
        field = next(iter(inputs))
        for axis, (placement, location) in placements.items():
            if not any(isinstance(n, ast.Name) and n.id == field for n in ast.walk(placement)):
                continue
            uses = _uses(owner, refs, component, name, axis)
            if not uses:
                continue
            export = re.compile(r"""["']"""+axis+r"""["']\s*:\s*"""+re.escape(name)+r"\(\s*\)")
            projection = next(([n, text] for n, text in _lines(code) if export.search(text)), None)
            if not projection and not uses["mirrored"]:
                continue
            yield dict(axis=axis, field=field, method=name, line=number, old=old, placement=location,
                       projection=projection, **uses)


def _digest(code):
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def discover(actors, read_source):
    if not isinstance(actors, dict) or len(actors) > 64:
        return []
    pairs, seen = [], set()
    for actor in actors.values():
        if not isinstance(actor, dict) or not isinstance(actor.get("refs"), dict):
            continue
        refs = actor["refs"]
        if not 2 <= len(refs) <= 100:
            continue
        try:
            path, owner = read_source(actor["script"])
        except (KeyError, TypeError, OSError, ValueError):
            continue
        for key, node in refs.items():
            try:
                if not re.fullmatch(_REF, key) or (path, key, node) in seen or node not in actors:
                    continue
                seen.add((path, key, node))
                script, source = read_source(actors[node]["script"])
                for pair in _candidates(source, actors[node]["values"], owner, refs, key):
                    pairs.append(dict(pair, node=node, script=script, caller=path,
                                      caller_hash=_digest(owner), script_hash=_digest(source)))
                    if len(pairs) >= 3:
                        return pairs
            except (KeyError, TypeError, AttributeError, OSError, ValueError, RecursionError):
                continue
    return pairs


def proposal(ws, pair):
    for key in ("caller", "script"):
        if _digest(ws._text(ws.path(pair[key]))) != pair[key+"_hash"]:
            return
    axis = pair["axis"]
    if axis in ("x", "y", "z"):
        indent = pair["old"][:len(pair["old"])-len(pair["old"].lstrip())]
        return dict(path=pair["script"], start=pair["line"], old=pair["old"], new=indent+"return position."+axis)


def _close(x, y):
    return math.isclose(x, y, rel_tol=1e-6, abs_tol=1e-5)


def summarize(pair, output):
    rows = json.loads(output)["observations"]
    if len(rows) != 3*len(_TICKS):
        return
    samples = []
    for i, tick in enumerate(_TICKS):
        values = []
        for j, name in enumerate((pair["field"], "position."+pair["axis"], pair["method"]+"()")):
            row = rows[3*i+j]
            if (row["step"] != 3*i+int(j==2) or row["physics_tick"] != tick or row["node"] != pair["node"]
                    or row["property"] != name or not _number(row["value"])):
                return
            values.append(row["value"])
        if samples and not all(_close(x, y) for x, y in zip(samples[0][1:], values)):
            return
        samples.append([tick, *values])
    return samples


def restored(pair, after):
    before = pair["samples"]
    if not after or len(after) != len(before):
        return
    for (t, field, pos, old), (tick, current, anchor, new) in zip(before, after):
        if (tick != t or not _close(field, current) or not _close(pos, anchor)
                or _close(pos, old) or not _close(anchor, new)):
            return
    return {"axis": pair["axis"], "previous_offset": before[0][3]-before[0][2],
            "unchanged_position": after[0][2], "samples": after}


def probe(harness, original, pairs, event):
    limit = harness.limits.native_calls
    if (harness.remaining() < 20 or limit is not None and
            limit-harness.native_calls <= harness.verification_reserve()+2):
        return
    for pair in pairs[:3]:
        try:
            node = pair["node"]
            if (not node or ":" in node or node.startswith("/") or ".." in node.split("/")
                    or not harness.task.writable(pair["script"]) or not proposal(harness.workspace, pair)):
                continue
            steps, last = [], 0
            for tick in _TICKS:
                if tick:
                    steps.append({"wait": tick-last})
                steps.append({"node": node, "observe": [pair["field"], "position."+pair["axis"]]})
                steps.append({"node": node, "call": pair["method"], "capture": [""]})
                last = tick
            args = original["args"]
            spec = {"tool": original["tool"], "args": {"project": args.get("project", "."),
                    "scene": args["scene"], "steps": steps}}
            ok, output = harness.observe(spec, operation_timeout=harness.remaining()/4)
            samples = summarize(pair, output) if ok else None
            harness.log("spatial_sample", origin=event, observation_id=harness.observation_id,
                        pair=pair, samples=samples)
            if samples and all(not _close(row[2], row[3]) for row in samples):
                return spec, dict(pair, scene=args["scene"], origin=event, samples=samples,
                                  observation_id=harness.observation_id,
                                  local_position=samples[0][2], accessor_result=samples[0][3],
                                  columns=["physics_tick", pair["field"], "position."+pair["axis"], pair["method"]+"()"])
            return
        except (KeyError, TypeError, ValueError, OSError, RecursionError):
            return
