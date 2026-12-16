"""Contrast a displayed quantity and a threshold decision over a shared input.

Consider direct returns and a single, non-escaping local. A shifted input can be intentional. A
disagreement is evidence for a review, never permission to change a predicate.
"""

import ast
import json
import math
import re

from .startup_flow import _number


_HEADER = re.compile(r"func\s+([a-zA-Z]\w*)\(\s*(?:(\w+)\s*(?::\s*float)?)?\s*\)\s*(?:->\s*\w+\s*)?:$")
_MATH = {"sin", "cos", "tan", "abs", "absf", "sqrt", "floor", "ceil", "clamp", "clampf", "minf", "maxf",
         "fposmod", "fmod", "lerp", "lerpf", "pow", "deg_to_rad", "rad_to_deg"}
_TICKS = (0, 5, 11, 18, 26, 35, 45, 56, 68, 81, 95, 110, 126, 143, 161, 180, 200, 221, 243, 266, 290)


def _single_returns(source):
    """Resolve an optional single-use local without losing its source coordinates."""
    bodies = {}
    current = None
    for number, line in enumerate(source.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            header = _HEADER.fullmatch(line.strip())
            current = header[1] if header else None
            if current:
                bodies.setdefault(current, []).append((header[2], number))
        elif current:
            bodies[current].append((line, number))
    for name, body in bodies.items():
        if len(body) not in (2, 3):
            continue
        param = body[0][0]
        line, num = body[-1]
        if not line or not line.strip().startswith("return ") or len(line) > 300 or not line.isascii() or "#" in line:
            continue
        try:
            expr = ast.parse(line.strip()[7:].strip(), mode="eval").body
            if len(body) == 3:
                assignment, at = body[1]
                if not assignment or not assignment.isascii() or len(assignment) > 300 or "#" in assignment:
                    continue
                local = re.fullmatch(r"\s+var\s+(\w+)\s*(?::\s*\w*\s*)?=\s*(.+)", assignment)
                if not local or local[1] == param:
                    continue
                rhs = ast.parse(local[2], mode="eval").body
                if not (isinstance(expr, ast.Compare) and isinstance(expr.left, ast.Name)
                        and expr.left.id == local[1] and _unary(rhs)):
                    continue
                if any(isinstance(n, ast.Name) and n.id == local[1] for n in ast.walk(rhs)):
                    continue
                expr.left = rhs
                line, num = assignment, at
        except (SyntaxError, RecursionError, ValueError):
            continue
        yield name, (param, expr, num, line)


def _unary(expr):
    return (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)
            and len(expr.args) == 1 and not expr.keywords)


def _arithmetic(expr, param, functions):
    nodes = list(ast.walk(expr))
    forms = (ast.BinOp, ast.UnaryOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.USub, ast.UAdd,
             ast.Name, ast.Constant, ast.Load, ast.Attribute, ast.Call)
    for node in nodes:
        if not isinstance(node, forms):
            return False
        if isinstance(node, ast.Call) and (not isinstance(node.func, ast.Name) or node.func.id not in functions):
            return False
        if isinstance(node, ast.Constant) and not _number(node.value):
            return False
        if isinstance(node, ast.Attribute) and not (isinstance(node.value, ast.Name) and node.attr.isupper()):
            return False
    return any(isinstance(n, ast.Name) and n.id == param for n in nodes)


def paired_readers(source, fields):
    """Resolve two public accessors delegating to pure functions of the same field."""
    methods = dict(_single_returns(source))
    wrappers = {}
    for name, (param, expr, _, _) in methods.items():
        if (param is None and _unary(expr) and isinstance(expr.args[0], ast.Name)
                and _number(fields.get(expr.args[0].id))):
            wrappers[(expr.func.id, expr.args[0].id)] = name
    for (predicate, field), check in wrappers.items():
        if predicate not in methods:
            continue
        param, expr, number, line = methods[predicate]
        if (not param or not isinstance(expr, ast.Compare) or len(expr.ops) != 1
                or not isinstance(expr.ops[0], (ast.Lt, ast.LtE, ast.Gt, ast.GtE))
                or not isinstance(expr.comparators[0], (ast.Constant, ast.Name, ast.Attribute))):
            continue
        value = expr.left
        magnitude = _unary(value) and value.func.id in {"abs", "absf"}
        call = value.args[0] if magnitude else value
        if not _unary(call) or call.func.id not in methods:
            continue
        read = wrappers.get((call.func.id, field))
        variable, formula, _, _ = methods[call.func.id]
        transform = call.args[0]
        if (not read or read == check or not variable or not _arithmetic(formula, variable, _MATH)
                or not isinstance(transform, ast.BinOp) or not _arithmetic(transform, param, set())):
            continue
        start = (line.index(line.strip()[7:].strip()) if line.lstrip().startswith("return ")
                 else re.search(r"=\s*", line).end())
        left, right = start + transform.col_offset, start + transform.end_col_offset
        return {"field": field, "quantity": read, "decision": check, "absolute": magnitude,
                "lower": isinstance(expr.ops[0], (ast.Lt, ast.LtE)), "line": number,
                "inclusive": isinstance(expr.ops[0], (ast.LtE, ast.GtE)),
                "old": line, "new": line[:left] + param + line[right:]}


def plan(workspace, args, pair):
    node, path = pair["node"], pair["script"]
    source = workspace._text(workspace.path(path))
    current = paired_readers(source, {pair["field"]: 0})
    if (not current or any(pair.get(k) != v for k, v in current.items()) or not node
            or ":" in node or node.startswith("/") or ".." in node.split("/")):
        return
    steps = []
    last = 0
    for tick in _TICKS:
        if tick:
            steps.append({"wait": tick-last})
        for method in (pair["quantity"], pair["decision"]):
            steps.append({"node": node, "call": method, "capture": [""]})
        last = tick
    return {"project": args.get("project", "."), "scene": args["scene"], "steps": steps}


def summarize(pair, output):
    """A single threshold requires the observed classes to be separable in order."""
    rows = json.loads(output)["observations"]
    if len(rows) != 2 * len(_TICKS):
        return
    samples, low, high = [], [], []
    for i, tick in enumerate(_TICKS):
        left, right = rows[2*i:2*i+2]
        for j, (row, method) in enumerate(zip((left, right), (pair["quantity"], pair["decision"]))):
            if (row.get("step") != i*3+j or row.get("physics_tick") != tick or row.get("node") != pair["node"]
                    or row.get("property") != method+"()"):
                return
        value, flag = left.get("value"), right.get("value")
        if not _number(value) or type(flag) is not bool:
            return
        samples.append([tick, value, flag])
        (low if flag == pair["lower"] else high).append(abs(value) if pair["absolute"] else value)
    if min(len(low), len(high)) < 2:
        return
    return {"samples": samples, "separation": min(high) - max(low),
            "expected_low_max": max(low), "expected_high_min": min(high)}


def restored(pair, after, rule):
    before = pair["measurement"]
    if not after or before["separation"] >= -1e-6 or after["separation"] <= 1e-6:
        return
    changed = []
    for left, right in zip(before["samples"], after["samples"], strict=True):
        if left[0] != right[0] or not math.isclose(left[1], right[1], rel_tol=1e-6, abs_tol=1e-6):
            return
        if left[2] != right[2]:
            changed.append(left[0])
    # Require a unique numerical boundary in the cited passage explaining
    # every classification. A change in ordering alone is insufficient.
    numbers = re.findall(r"(?<![\w.×])[-+]?\d+(?:\.\d+)?(?![\d×])", rule[:480])
    left, right = after["expected_low_max"], after["expected_high_min"]
    possible = {float(n) for n in numbers if len(n) <= 24}
    if pair["lower"] == pair["inclusive"]:
        eligible = [n for n in possible if left <= n < right]
    else:
        eligible = [n for n in possible if left < n <= right]
    if changed and len(eligible) == 1:
        return {"changed_decision_ticks": changed, "separation": after["separation"],
                "public_boundary": eligible[0], "expected_low_max": left, "expected_high_min": right}


def probe(harness, original, pairs, event):
    """One bounded read-only probe. Reserve the subsequent trial and verification."""
    limit = harness.limits.native_calls
    if (harness.remaining() < 20 or limit is not None
            and limit - harness.native_calls <= harness.verification_reserve()+2):
        return
    for pair in pairs[:3]:
        try:
            args = plan(harness.workspace, original["args"], pair)
            if not args or not harness.task.writable(pair["script"]):
                continue
            spec = {"tool": original["tool"], "args": args}
            ok, output = harness.observe(spec, operation_timeout=harness.remaining()/4)
            sample = summarize(pair, output) if ok else None
            harness.log("reader_sample", origin=event, observation_id=harness.observation_id,
                        pair=pair, measurement=sample)
            if sample and sample["separation"] < -1e-6:
                item = dict(pair, scene=args["scene"], observation_id=harness.observation_id, origin=event,
                            measurement=sample, columns=["physics_tick", pair["quantity"], pair["decision"]])
                return spec, item
            return
        except (KeyError, TypeError, OSError, ValueError, RecursionError):
            return
