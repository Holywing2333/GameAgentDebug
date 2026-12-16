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
    span = pair.get("measure_span", False)
    names = [pair["field"], "position."+pair["axis"]]
    if span:
        names.append("visual_span."+pair["axis"])
    names.append(pair["method"]+"()")
    if len(rows) != len(names)*len(_TICKS):
        return
    samples = []
    for i, tick in enumerate(_TICKS):
        values = []
        extent = []
        for j, name in enumerate(names):
            row = rows[len(names)*i+j]
            if (row["step"] != 3*i+int(j==len(names)-1) or row["physics_tick"] != tick
                    or row["node"] != pair["node"] or row["property"] != name):
                return
            if span and j == 2:
                extent = row["value"]
                if not isinstance(extent, list) or (extent and (len(extent) != 2 or
                        not all(map(_number, extent)) or extent[1] <= extent[0])):
                    return
                continue
            if not _number(row["value"]):
                return
            values.append(row["value"])
        values.extend(extent)
        if samples and (len(samples[0]) != len(values)+1 or
                        not all(_close(x, y) for x, y in zip(samples[0][1:], values))):
            return
        samples.append([tick, *values])
    return samples


def restored(pair, after):
    before = pair["samples"]
    if not after or len(after) != len(before):
        return
    for (t, field, pos, old, *left), (tick, current, anchor, new, *right) in zip(before, after):
        if (tick != t or not _close(field, current) or not _close(pos, anchor)
                or _close(pos, old) or not _close(anchor, new) or len(left) != len(right)
                or not all(_close(a, b) for a, b in zip(left, right))):
            return
    return {"axis": pair["axis"], "previous_offset": before[0][3]-before[0][2],
            "unchanged_position": after[0][2], "samples": after}


def _threshold(harness, pair):
    """Resolve only a literal or a named constant declared by an unambiguous class."""
    line = pair["distance"][1]
    match = re.search(r"\)\s*(<=?)\s*([A-Za-z_]\w*(?:\.\w+)?|\d+(?:\.\d+)?)\s*:?\s*$", line)
    if not match:
        return
    comparison, ref = match.groups()
    if ref[0].isdigit():
        return float(ref), comparison, pair["distance"]
    if "search" in harness.modules.disabled or "search" in harness.modules.tools:
        return
    alias, _, key = ref.rpartition(".")
    project = harness.spatial_request["args"].get("project", ".")
    ok, result = harness.observe({"tool": "search", "args": {"path": project, "pattern": "*.gd",
                                "query": "const "+key, "limit": 10}})
    if not ok or "[Search byte" in result or "[Continue at" in result:
        return
    sites = []
    for hit in result.splitlines():
        parts = re.match(r"^([^:]+):(\d+): ", hit)
        if not parts:
            continue
        path = parts[1]
        if not alias and path != pair["caller"]:
            continue
        text = harness.workspace._text(harness.workspace.path(path))
        if alias and not re.search(r"(?m)^class_name\s+"+re.escape(alias)+r"\b", text):
            continue
        row = text.splitlines()[int(parts[2])-1].split("#", 1)[0].rstrip()
        scalar = re.fullmatch(r"const\s+"+re.escape(key)+r"\s*(?::\s*(?:float|int)?\s*)?=\s*(\d+(?:\.\d+)?)", row)
        if scalar:
            sites.append((float(scalar[1]), comparison, [path, int(parts[2]), row, harness.observation_id]))
    if len(sites) == 1:
        return sites[0]


def coverage(harness, pair, effect):
    """Project the caller's distance condition, independent of visual geometry.

    Report both interpretations. Positions below are mathematical examples, not
    player trajectories. Do not infer the collision shape from an image.
    """
    sample = pair["samples"][0]
    if len(sample) != 6:
        return
    _, _, center, original, left, right = sample
    info = _threshold(harness, pair)
    if not info or not _number(info[0]) or info[0] <= 0:
        return
    radius, comparison, source = info
    revised = effect["samples"][0][3]
    boundaries = sorted({left, right, original-radius, original+radius, revised-radius, revised+radius})
    examples = []
    for x, y in zip(boundaries, boundaries[1:]):
        point = (x+y)/2
        if _close(x, y):
            continue
        def matches(anchor):
            return abs(point-anchor) <= radius if comparison == "<=" else abs(point-anchor) < radius
        if matches(original) != matches(revised):
            examples.append({"coordinate": point, "inside_image_rectangle": left < point < right,
                             "original_condition": matches(original), "trial_condition": matches(revised)})
    return dict(measured_image_span=[left, right], measured_position=center, comparison=comparison,
                half_width=radius, threshold_source=source, original_interval=[original-radius, original+radius],
                trial_interval=[revised-radius, revised+radius], calculated_examples=examples,
                scope="Analytic predicate comparison only. Image rectangle does not establish the collision shape.")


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
                steps.append({"node": node, "observe": [pair["field"], "position."+pair["axis"],
                                                          "visual_span."+pair["axis"]]})
                steps.append({"node": node, "call": pair["method"], "capture": [""]})
                last = tick
            args = original["args"]
            spec = {"tool": original["tool"], "args": {"project": args.get("project", "."),
                    "scene": args["scene"], "steps": steps}}
            ok, output = harness.observe(spec, operation_timeout=harness.remaining()/4)
            pair = dict(pair, measure_span=True)
            samples = summarize(pair, output) if ok else None
            harness.log("spatial_sample", origin=event, observation_id=harness.observation_id,
                        pair=pair, samples=samples)
            if samples and all(not _close(row[2], row[3]) for row in samples):
                columns = ["physics_tick", pair["field"], "position."+pair["axis"], pair["method"]+"()"]
                if len(samples[0]) == 6:
                    columns.extend(("image_start", "image_end"))
                    if not _close((samples[0][4]+samples[0][5])/2, samples[0][2]):
                        # A displaced graphic is counterevidence for using the pivot.
                        return
                return spec, dict(pair, scene=args["scene"], origin=event, samples=samples,
                                  observation_id=harness.observation_id,
                                  local_position=samples[0][2], accessor_result=samples[0][3],
                                  columns=columns)
            return
        except (KeyError, TypeError, ValueError, OSError, RecursionError):
            return
