"""Observe the overlap of a warm-up counter and an effect timer in a disposable replay.

The opt-in adapter uses only existing component methods. No input is dispatched,
no field is patched and this diagnostic cannot satisfy a player-facing check.
"""

from collections import defaultdict
import json
import math
import re

from .startup_flow import _source_lines


_STEP = re.compile(r"(?:self\.)?([A-Za-z]\w*)\s*\+=\s*([A-Za-z]\w*)$")
_PUBLIC = re.compile(r"func\s+([A-Za-z]\w*)\s*\(\s*\)")
_TICKS = (0, 1, 4, 8, 16, 24, 32, 48, 64, 80, 96, 112, 128, 160, 192, 224, 240, 360, 480, 600)


def coupled_timers(source, owner, reference):
    """Find a common start, two parallel increments, and a gated scalar reader.

    A match justifies observation, never a particular phase convention.
    Ignore ambiguous dispatch, nested branches and incomplete patterns.
    """
    methods = defaultdict(list)
    public = set()
    headers = {}
    lines = source.splitlines()
    for (name, start, header), number, text in _source_lines(source):
        if _PUBLIC.match(header):
            public.add(name)
        headers[name] = start
        line = lines[number-1].expandtabs(4)
        methods[name].append((number, len(line)-len(line.lstrip()), text))
    if not 1 <= len(methods) <= 128:
        return
    calls = {m[1] for _, _, s in _source_lines(owner)
             if (m := re.fullmatch(r"(?:self\.)?"+re.escape(reference)+r"\.(\w+)\(\s*\)", s))}
    for method, body in methods.items():
        increments = [(n, level, m[1], m[2]) for n, level, text in body if (m := _STEP.fullmatch(text))]
        if len(increments) != 2:
            continue
        (n, deep, limited, dt), (m, shallow, clock, delta) = sorted(increments, key=lambda t: -t[1])
        if deep == shallow or dt != delta or limited == clock:
            continue
        tests = [text for i, level, text in body if level == shallow and i < n]
        if not tests or not re.match(r"if\s+(?:self\.)?"+limited+r"\s*<", tests[-1]):
            continue
        if any(text.startswith(("else:", "elif ")) for _, _, text in body):
            continue
        # Require a public, no-argument action actually invoked by the component's
        # owner and resetting both timers, not a guessed or adapter-supplied name.
        starts = []
        for name in sorted(public & calls):
            clears = set()
            for _, _, text in methods[name]:
                match = re.fullmatch(r"(?:self\.)?(\w+)\s*=\s*0(?:\.0+)?", text)
                if match:
                    clears.add(match[1])
            if {limited, clock} <= clears and any(re.fullmatch(r"(?:self\.)?\w+\s*=\s*true", t)
                                                 for _, _, t in methods[name]):
                starts.append(name)
        if len(starts) != 1:
            continue
        gates = {key for key in methods if any(t.startswith("return ") and re.search(r"\b"+limited+r"\b", t)
                                              for _, _, t in methods[key])}
        for key in sorted(public):
            block = methods[key]
            if not all(text.startswith(("if ", "return ")) for _, _, text in block):
                continue
            if not any(text.startswith("if ") and (re.search(r"\b"+limited+r"\b", text)
                       or any(re.search(r"\b"+g+r"\s*\(", text) for g in gates)) for _, _, text in block):
                continue
            if any(t.startswith("return ") and re.search(r"\b"+clock+r"\b", t) for _, _, t in block):
                return dict(action=starts[0], counters=[limited, clock], read=key,
                            source_lines=[headers[starts[0]], headers[method], n, m, headers[key]])


def plan(workspace, args, matches):
    """Derive calls from the same visible source as the observed component."""
    for item in matches:
        try:
            path, caller, node = item["script"], item["caller"], item["node"]
            if not node or ":" in node or node.startswith("/") or ".." in node.split("/"):
                continue
            if not all(p.endswith(".gd") for p in (path, caller)):
                continue
            source, owner = (workspace._text(workspace.path(p)) for p in (path, caller))
            site = owner.splitlines()[item["site"][0]-1].strip()
            reference = re.match(r"(?:self\.)?(\w+)\.\w+\(", site)
            if not reference or not site.startswith(item["site"][1]):
                continue
            match = coupled_timers(source, owner, reference[1])
            if not match:
                continue
            steps = [{"node": node, "call": match["action"]}]
            last = 0
            for tick in _TICKS:
                if tick:
                    steps.append({"wait": tick-last})
                steps.append({"node": node, "observe": match["counters"]})
                steps.append({"node": node, "call": match["read"], "capture": [""]})
                last = tick
            request = {"scene": args["scene"], "project": args.get("project", "."), "steps": steps}
            return request, dict(match, node=node, script=path, scene=args["scene"],
                                 counter_access=reference[1]+"."+match["counters"][1])
        except (IndexError, KeyError, OSError, TypeError, ValueError, AttributeError):
            continue


def external_uses(harness, info):
    """A clock exposed to another component is not a private preparation timer."""
    access = info.get("counter_access")
    if (not access or "search" in harness.modules.disabled or "search" in harness.modules.tools):
        return {"status": "unknown"}
    ok, result = harness.observe({"tool": "search", "args": {"query": access, "pattern": "*.gd", "limit": 8}})
    uses = []
    if ok:
        for row in result.splitlines():
            match = re.match(r"^([^:]+):(\d+): (.+)$", row)
            if (match and match[1] != info["script"] and
                    re.search(r"\b"+re.escape(access)+r"\b", match[3].split("#")[0])):
                uses.append(row[:300])
    status = "unknown" if not ok or "[Search byte" in result or "[Continue at" in result else "none_found"
    return {"status": "observed" if uses else status, "lines": uses[:5], "observation_id": harness.observation_id}


def summarize(data, output):
    """Retain observed samples bracketing changes. Do not interpolate transition times."""
    fields = data["counters"] + [data["read"]+"()"]
    try:
        rows = json.loads(output)["observations"]
        if len(rows) != len(_TICKS)*3:
            return
        trace = []
        for j, tick in enumerate(_TICKS):
            triplet = rows[3*j:3*j+3]
            if any(r["node"] != data["node"] or r["physics_tick"] != tick or r["property"] != key
                   or r["step"] != j*3+1+int(k == 2) for k, (r, key) in enumerate(zip(triplet, fields))):
                return
            a, b, value = (x["value"] for x in triplet)
            if any(type(x) not in (int, float) or not math.isfinite(x) for x in (a, b)):
                return
            if type(value) not in (bool, int, str, float) or len(str(value)) > 60:
                return
            trace.append([tick, round(a, 6), round(b, 6), value])
        changes = [i for i in range(1, len(trace)) if trace[i-1][3] != trace[i][3]]
        if not changes:
            return
        overlap = any(x[1] > trace[0][1] and x[2] > trace[0][2] for x in trace[1:changes[0]])
        indices = {0, 1} | {i-k for i in changes[:4] for k in (0, 1)}
        return {**data, "columns": ["physics_tick", *fields], "samples": [trace[i] for i in sorted(indices)],
                "both_advanced_before_first_change": overlap,
                "scope": "isolated component activation, no player input"}
    except (KeyError, ValueError, TypeError, OverflowError):
        return
