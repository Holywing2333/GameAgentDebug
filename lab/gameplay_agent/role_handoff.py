"""Transfer versioned observations across role boundaries, never another role's dialogue."""
from collections import defaultdict
import json
import re

# This is additional context in an existing request, never another round trip.
MAX_CHARS = 14000
MAX_FILE = 10000
LINE = re.compile(r"^(\d+): (.*)$")
IDENTIFIER = re.compile(r"\b[A-Za-z_][A-Za-z_0-9]*\b")
GUARD = re.compile(r"^\s*(?:if|elif|else\s+if|while|guard)\b")
ASSIGN = re.compile(r"\b([A-Za-z_]\w*)\s*(?:[-+*/|&^]?=(?!=)|\+\+|--)")

SOURCE_GUIDANCE = (
    "The prior diagnosis is a hypothesis. Inspect the supplied numbered source before repeating a read. "
    "Compare the actual execution order with the required transitions. Identify where competing "
    "explanations predict different effects. Check affected and unaffected paths separately. "
    "Line numbers and the first space following the colon are display prefixes."
)
GRAPH_GUIDANCE = (
    "Trace each existing connection from its upstream pin to its destination. Preserve distinct branches, "
    "their direction, data and other outputs unless the task requires a change. Match old and new pins "
    "by semantics, never by node numbering or array position. Prefer rewiring existing pins over adding nodes. "
    "Do not invent function paths. Read missing endpoints through the native graph tool."
)


def graph_only(task, modules):
    """Limit native guidance to a declared Blueprint asset scope with a registered reader."""
    scope = getattr(task, "allowed_files", ())
    return (bool(scope) and all(str(path).casefold().endswith(".uasset") for path in scope)
            and "bp_graph" in modules.tools and "bp_graph" not in modules.disabled
            and modules.tools["bp_graph"].require_target_selector)


def graph_assignment(stage):
    if stage == "diagnose":
        return (" Inspect affected control flow through bp_graph. Text search cannot establish wiring "
                "inside a binary asset. Trace all related branches, including the initial state. "
                "Follow next_offset until both ends of each relevant connection are visible. "
                "Hand off observed source and destination pins for each affected edge. "
                "Check the replacement path as well as the removed link. Connectivity only establishes "
                "structure. Report runtime behavior as untested without a matching execution. "
                "Use separate desired edge checks with select /connected and boolean expect for each "
                "changed branch. Derive the relevant transitions and exclusions from the task, including "
                "the conditions under which each can occur. A regression must already pass on "
                "the original graph and represent behavior that should remain unchanged. Prefer a separate "
                "unaffected connection over the complementary input of the operation under investigation.")
    if stage == "repair":
        return (" Reconcile the handoff with the actual graph. Follow each affected branch through "
                "its state updates. Correct the complete set of related connections in one bp_edit "
                "when justified. Preserve the direction and side effects of each path. Rewire existing "
                "pins when possible and verify every affected path on the saved asset. Trace the value "
                "computed on each path separately from control flow. A correct execution edge alone "
                "does not establish a correct value. When needed, look up an actual SDK function using "
                "bp_functions if available. Use planning.sdk_shape_matches to reuse operations already seen "
                "elsewhere in this asset. For divergent behavior on paths with convergent_exec, trace each "
                "path's inputs, transformations, writes and subsequent side effects. Shared destinations "
                "can be intentional. Justify each proposed edit from required behavior. Compare execution_successors "
                "for each path. Derive the meaning of each output from branch_inputs. Leave unchanged edges "
                "out of both removal and addition lists. A function with execution_pins:[] only supplies data. Bind generic "
                "container or object pins before dependent pins. Wire new nodes by alias within the same patch.")
    if stage == "review":
        return (" Check both the initial state and subsequent transitions against saved connections. "
                "Look for a branch left unchanged or swapped destinations. Pin presence alone is insufficient.")
    return ""


def branch_context(harness, checks):
    """Recover a whole cached graph page when narrow edge queries hid a shared operation."""
    tool = harness.modules.tools.get("bp_graph")
    if not tool or not tool.requires_engine or tool.writable or tool.contextual:
        return
    locations = [e["location"] for e in harness.diagnostic_observations if e.get("tool") == "bp_graph"]
    locations.extend(c["args"] for c in checks if c["tool"] == "bp_graph")
    seen = set()
    for location in locations:
        path, graph = location.get("path"), location.get("graph")
        if not (isinstance(path, str) and isinstance(graph, str) and path and graph):
            continue
        if (path, graph) in seen:
            continue
        if len(seen) >= 4:
            break
        seen.add((path, graph))
        args = dict(path=path, graph=graph)
        try:
            if tool.requires_engine(harness.workspace, args):
                continue
            ok, output = harness.observe(dict(tool="bp_graph", args=args))
            if not ok:
                continue
            page = json.loads(output)
            if not isinstance(page, list) or not page or not page[0].get("planning", {}).get("convergent_exec"):
                continue
            return {"path": path, "graph": graph, "observation_id": harness.observation_id,
                    "planning": page[0]["planning"]}
        except (AttributeError, KeyError, TypeError, ValueError, OSError):
            continue


def linked_guards(checks):
    """Identify checks that would lock a second input of a suspected operation."""
    by_dest = defaultdict(set)
    candidates = []
    for index, check in enumerate(checks):
        if check["tool"] != "bp_graph" or check.get("select") != "/connected":
            continue
        args = check["args"]
        edge = args.get("edge")
        if not isinstance(edge, dict):
            continue
        key = (args.get("path"), args.get("graph"), edge.get("to_node"))
        pin = edge.get("to_pin")
        if not all(isinstance(k, str) and k for k in (*key, pin)):
            continue
        if check["purpose"] == "target":
            by_dest[key].add(pin)
        elif check["purpose"] == "regression" and check.get("expect") is True:
            candidates.append((index, key, pin))
    for index, key, pin in candidates:
        if by_dest[key] - {pin}:
            yield {"index": index, "tool": "bp_graph", "reason":
                   f"The proposed regression freezes input {pin} of {key[2]}. Another input on the same "
                   "operation is a repair target. Trace both paths under the public behavior, including "
                   "changes in direction. If both are affected, specify both desired postconditions and "
                   "protect an unaffected edge. Retain the original guard if it is a true invariant."}


def _encode(item):
    return json.dumps(item, ensure_ascii=False, separators=(",", ":"))


def _guard_index(lines):
    """Lexical hints only. Matching names could have different scopes or receivers."""
    guards, writes = defaultdict(list), defaultdict(list)
    for n, line in lines.items():
        if GUARD.match(line):
            for symbol in sorted(set(IDENTIFIER.findall(line))):
                guards[symbol].append(n)
        if not line.lstrip().startswith(("#", "//")):
            for match in ASSIGN.finditer(line):
                writes[match[1]].append(n)
    return [{"name": key, "condition_lines": guards[key][:6], "possible_writes": writes[key][:8]}
            for key in sorted(guards.keys() & writes.keys(), key=lambda k: (-len(writes[k]), k))
            if 2 <= len(key) <= 64][:12]


def _lines(reads):
    """Latest complete observation of each line, never read beyond the active graph."""
    lines = {}
    for batch in reads:
        for text in batch.material.splitlines():
            match = LINE.match(text)
            if match and len(match[1]) <= 8:
                lines[int(match[1])] = (match[2], batch.event)
    return lines


_STORE = re.compile(r"^\s*(?:(?:var|let|const|local|int|float|bool|auto)\s+)?"
                    r"(?:(?:self|this)\.)?([a-zA-Z_]\w*)\s*(?::\s*\w+\s*)?:?=(?!=|>)")


def _conjunctions(lines):
    """Observed local stores which may jointly determine a branch. Never infer a defect."""
    for n, (line, event) in lines.items():
        test = re.split(r"#|//", line)[0]
        if (not GUARD.match(test) or not re.search(r"\band\b|&&", test)
                or re.search(r"\bor\b|\|\||['\"]", test) or len(test) > 300):
            continue
        names = set(IDENTIFIER.findall(test))
        depth = len(test.expandtabs()) - len(test.lstrip())
        stores = {}
        for k in range(n-1, n-25, -1):
            if k not in lines:
                break
            code, source = lines[k]
            if not code.strip() or code.lstrip().startswith(("#", "//")):
                continue
            if len(code.expandtabs()) - len(code.lstrip()) != depth or not (match := _STORE.match(code)):
                break
            if match[1] in names:
                stores.setdefault(match[1], {"name": match[1], "line": k, "observation_id": source})
        if len(stores) >= 2:
            yield {"condition_line": n, "observation_id": event, "condition": test.strip(),
                   "inputs": list(reversed(stores.values()))}


def _joint_focus(sources, focus, diagnosis):
    """Prioritize observed dependencies before the first edit, irrespective of file or engine."""
    replay = diagnosis.get("reproduction", {}).get("observed_interaction", {})
    samples = replay.get("readback", {}).get("samples", ())
    measured = {r.get("property") for r in samples if r.get("after_input")}
    options = []
    for path, lines in sources.items():
        for group in _conjunctions(lines):
            names = {r["name"] for r in group["inputs"]}
            options.append((len(measured & names), group["observation_id"], path, group))
    result = []
    for _, _, path, group in sorted(options, key=lambda row: row[:2], reverse=True):
        item = {"path": path, **group}
        if len(_encode([*result, item])) > 1600:
            continue
        result.append(item)
        at = group["condition_line"]
        focus.setdefault(path, set()).update([r["line"] for r in group["inputs"]] + [at, at+1])
        if len(result) == 3:
            break
    return result


def joint_condition(graph, edit):
    """Attach exact observed definitions and distinguish touched and untouched inputs."""
    path, old, new = (edit.get(key) for key in ("path", "old", "new"))
    if not all(isinstance(s, str) and s for s in (path, old, new)):
        return
    before, after = old.splitlines(), new.splitlines()
    if not 1 <= len(before) == len(after) <= 24:
        return
    lines = _lines(b for b in graph.batches.values()
                   if b.kind == "source" and b.material and b.depends_on == {path})
    locations = [n for n in lines if all(n+j in lines and lines[n+j][0].strip() == code.strip()
                                         for j, code in enumerate(before))]
    if len(locations) != 1:
        return
    start, = locations
    changes = {}
    for j, (left, right) in enumerate(zip(before, after)):
        if left.strip() == right.strip():
            continue
        a, b = _STORE.match(left), _STORE.match(right)
        if not a or not b or a[1] != b[1]:
            return
        changes[start+j] = right
    for group in _conjunctions(lines):
        stores = group["inputs"]
        touched = [r["name"] for r in stores if r["line"] in changes]
        if not touched:
            continue
        definitions = [{"line": r["line"], "before": lines[r["line"]][0],
                        **({"replacement": changes[r["line"]]} if r["line"] in changes else {})}
                       for r in stores if len(lines[r["line"]][0]) <= 280
                       and len(changes.get(r["line"], "")) <= 280]
        return {"path": path, **group, "edited_name": touched[0], "edited_names": touched,
                "definitions": definitions[:6],
                "other_possible_inputs": [r for r in stores if r["line"] not in changes][:6]}


# Navigation hints only. Do not infer dispatch, order, receiver type or execution.
_DECL = re.compile(r"^\s*(?:(?:static|async|pub|local|public|private|protected|virtual|override|inline|const)\s+)*"
                   r"(?:(?:func|def|function|fn)\s+|(?:void|bool|int|float|double|string|auto|[A-Z]\w*)\s+)"
                   r"(?:\w+::)*([a-zA-Z_]\w{1,63})\s*\(")
_CALL = re.compile(r"(?:\.|->|::)([a-zA-Z_]\w{1,63})\s*\(")


def _source_links(sources, hints):
    """Prefer observed, cross-file call sites and unique declarations to duplicate pages."""
    declarations, calls = defaultdict(set), defaultdict(list)
    for path, lines in sources.items():
        for n, (line, _) in lines.items():
            if line.lstrip().startswith(("#", "//", "/*")):
                continue
            declaration = _DECL.match(line)
            if declaration:
                declarations[declaration[1]].add((path, n))
            for name in _CALL.findall(line):
                calls[name].append((path, n))
    links, focus = [], defaultdict(set)
    for name in sorted(declarations.keys() & calls.keys(),
                       key=lambda key: (key.casefold() not in hints, len(calls[key]), key)):
        if len(declarations[name]) != 1:
            continue
        (owner, at), = declarations[name]
        other = [(path, n) for path, n in calls[name] if path != owner]
        if not other:
            continue
        path, n = max(other, key=lambda here: sources[here[0]][here[1]][1])
        link = {"name": name, "called_at": [path, n], "declared_at": [owner, at],
                "observation_ids": [sources[path][n][1], sources[owner][at][1]]}
        if len(_encode(links + [link])) > 1800:
            continue
        links.append(link)
        focus[owner].update(range(at, at+12))
        focus[path].update(range(n-3, n+4))
        if len(links) == 8:
            break
    return links, focus


def _guard_dependencies(sources, focus):
    """Find observed guard → update → return chains shared with another writer.

    Restrict the chain to contiguous numbered lines, so an unread interval
    cannot stand in for the body of a conditional. Execution order is unknown.
    """
    candidates = []
    for path, lines in sources.items():
        writers = defaultdict(list)
        methods = {}
        method = None
        prior = None
        for n in sorted(lines):
            text = lines[n][0]
            if prior != n-1:
                method = None
            prior = n
            if definition := _DECL.match(text):
                method = (definition[1], n)
            methods[n] = method
            if method and not text.lstrip().startswith(("#", "//")):
                for field in ASSIGN.findall(text):
                    writers[field].append(n)

        for n in sorted(lines):
            test = lines[n][0]
            if not methods[n] or not GUARD.match(test) or len(test) > 256:
                continue
            # Do not guess at conditions containing assignments or multiple branches.
            if ASSIGN.search(test):
                continue
            block = []
            for at in range(n+1, n+8):
                if methods.get(at) != methods[n]:
                    break
                code = lines[at][0].strip()
                if not code or code in ("{", "}"):
                    continue
                if follow := re.fullmatch(r"return\s+(?:(?:self|this)(?:\.|->))?(\w+)\s*;?", code):
                    field = follow[1]
                    if not any(field in ASSIGN.findall(lines[k][0]) for k in block):
                        break
                    for symbol in sorted(set(IDENTIFIER.findall(test)) & writers.keys()):
                        external = [k for k in writers[symbol] if methods[k] != methods[n] and symbol != field]
                        if not external:
                            continue
                        writer = external[-1]
                        chain = [n, *block, at, writer]
                        row = {"path": path, "condition_field": symbol, "returned_field": field,
                               "reader": methods[n][0], "other_writer": methods[writer][0],
                               "lines": [[k, lines[k][0].strip()[:140]] for k in chain],
                               "observation_ids": sorted({lines[k][1] for k in chain})}
                        if len(_encode([*candidates, row])) <= 1650:
                            candidates.append(row)
                            focus.setdefault(path, set()).update(chain + [methods[n][1], methods[writer][1]])
                        if len(candidates) == 3:
                            return candidates
                    break
                if not ASSIGN.search(code):
                    break
                block.append(at)
    return candidates


_CHOICE = (
    re.compile(r"(?P<active>.+?)\s+if\s+(?P<condition>\w+)\s+else\s+(?P<normal>.+)"),
    re.compile(r"(?P<condition>\w+)\s*\?\s*(?P<active>[^?;:]+)\s*:\s*(?P<normal>[^?;:]+);?"),
)


def _state_carryover(sources, focus):
    """A temporary branch can overwrite the field read on the next ordinary step.

    Require an explicit member or an observed top-level field declaration.
    This is a question about lifetime, not an inference about intended behavior.
    """
    rows = []
    for path, lines in sources.items():
        members = {}
        for number, (code, _) in lines.items():
            if match := re.match(r"^(?:@export\s+)?var\s+(\w+)\b", code):
                members[match[1]] = number
        for number in sorted(lines):
            code = lines[number][0].strip()
            if len(code) > 320 or code.startswith(("#", "//")) or "=" not in code:
                continue
            _, _, expr = code.partition("=")
            choice = next((m for form in _CHOICE if (m := form.fullmatch(expr.strip()))), None)
            if not choice or not choice["condition"].isidentifier():
                continue
            guard = choice["condition"]
            active, normal = (set(IDENTIFIER.findall(choice[key])) for key in ("active", "normal"))
            if not active - normal or not normal - active:
                continue
            # Only look through contiguous blank lines and a possible opening brace.
            found = []
            for i in range(number+1, number+9):
                if i not in lines:
                    break
                text = lines[i][0].strip()
                if not text or text == "{":
                    continue
                found.append((i, text))
                if len(found) == 2:
                    break
            if len(found) != 2 or not re.fullmatch(
                    r"if\s*(?:\(\s*"+guard+r"\s*\)|\s+"+guard+r")\s*[:{]?", found[0][1]):
                continue
            assignment = re.fullmatch(r"((?:this|self)(?:\.|->))?(\w+)\s*=\s*(\w+)\s*;?", found[1][1])
            if not assignment:
                continue
            owner, field, temporary = assignment.groups()
            if (not owner and field not in members or field not in normal - active
                    or temporary not in active - normal):
                continue
            if owner and owner+field not in choice["normal"]:
                continue
            # Avoid binding a method-local shadow to a class variable.
            if not owner and any(re.search(r"\bvar\s+"+field+r"\b", lines[i][0])
                                 for i in lines if members[field] < i < number):
                continue
            anchors = [number, *(i for i, _ in found)]
            if not owner:
                anchors.insert(0, members[field])
            row = dict(path=path, condition=guard, field=field, override=temporary,
                       lines=[[i, lines[i][0].strip()[:200]] for i in anchors],
                       observation_ids=sorted({lines[i][1] for i in anchors}))
            if len(_encode([*rows, row])) <= 1300:
                rows.append(row)
                focus.setdefault(path, set()).update(range(max(1, number-4), found[1][0]+4))
            if len(rows) == 2:
                return rows
    return rows


def _inverted_cache_hit(guard, before, new, field):
    """Recognize a simple inverse comparison that still returns the same stale field."""
    identifier = r"(?:(?:self|this)(?:\.|->))?\w+"
    comparison = re.compile(r"if\s*\(?\s*(?:(not\b|!)\s*\(\s*)?("+identifier+r")\s*(!=|==)\s*("+identifier+r")\s*\)?\s*\)?\s*[:{]?")

    def condition(line):
        match = comparison.fullmatch(line)
        if match:
            negate, left, op, right = match.groups()
            return frozenset((left, right)), (op == "==") != bool(negate)

    test = condition(guard)
    if not test or not before or not any(field in ASSIGN.findall(line) for line in before[1]):
        return False
    lines = new.splitlines()
    at = len(before[0])-1
    if lines[:at] != before[0][:at] or len(lines) <= at+1:
        return False
    opposite = condition(lines[at].strip())
    if not opposite or opposite[0] != test[0] or opposite[1] == test[1]:
        return False
    body = [line.strip() for line in lines[at+1:] if line.strip() not in ("", "{")]
    return bool(body and re.fullmatch(r"return\s+(?:(?:self|this)(?:\.|->))?"+re.escape(field)+r"\s*;?",
                                      body[0]))


def unchanged_guard(packet, args):
    """Warn when editing only the guarded calculation leaves a witnessed bypass intact."""
    if not packet.get("guard_dependencies") or not isinstance(args, dict):
        return
    old, new = args.get("old"), args.get("new")
    if not isinstance(old, str) or not isinstance(new, str) or old == new:
        return

    def split(text, guard):
        lines = text.splitlines()
        found = [i for i, s in enumerate(lines) if s.strip() == guard]
        if len(found) != 1:
            return
        at, = found
        indent = len(lines[at].expandtabs()) - len(lines[at].lstrip())
        body = []
        end = at + 1
        for i, line in enumerate(lines[at+1:], at+1):
            if not line.strip():
                continue
            if len(line.expandtabs())-len(line.lstrip()) <= indent or not ASSIGN.search(line):
                break
            body.append(line.strip())
            end = i + 1
        return lines[:at+1], body, lines[end:]

    for chain in packet["guard_dependencies"]:
        if chain["path"] != args.get("path"):
            continue
        guard = chain["lines"][0][1]
        before, after = split(old, guard), split(new, guard)
        result = chain["returned_field"]
        if _inverted_cache_hit(guard, before, new, result):
            return (chain["path"], old, new), (
                f"Inverting the condition still returns the previous {result} before recomputation. "
                f"If {chain['other_writer']} already updated {chain['condition_field']}, "
                f"{chain['reader']} takes this early return. Check which method refreshes {result}. "
                "Use current state for the decision or refresh the value with its invalidation key.")
        if (not before or not after or before[0] != after[0] or before[2] != after[2]
                or before[1] == after[1] or not set(before[1]).issubset({row[1] for row in chain["lines"]})):
            continue
        if not all(any(result in ASSIGN.findall(line) for line in body) for body in (before[1], after[1])):
            continue
        explanation = (
            f"The change only affects '{guard}'. If {chain['other_writer']} updates "
            f"{chain['condition_field']} before {chain['reader']} and the guard is false, "
            f"both versions return the previous {result}. Trace that order. If this is the failing "
            "path, compute the result from current state on that path or make the writer update it."
        )
        return (chain["path"], old, new), explanation


def _source_packet(path, merged, budget, focus):
    if not merged:
        return None
    selected = {}
    remaining = min(MAX_FILE, budget - 512)
    # Prefer the most recent observation of each line, not repeated overlapping ranges.
    priority = lambda p: (p[0] not in focus, -p[1][1], p[0])
    for n, (text, event) in sorted(merged.items(), key=priority):
        size = len(_encode(text)) + len(str(n)) + 4
        if size <= remaining:
            remaining -= size
            selected[n] = (text, event)
    if not selected:
        return None
    lines = {n: selected[n][0] for n in sorted(selected)}
    return {"path": path, "observation_ids": sorted({event for _, event in selected.values()}),
            "guard_index": _guard_index(lines),
            "numbered_lines": "\n".join(f"{n}: {text}" for n, text in lines.items())}


def _graph_packet(path, reads, budget):
    # Individual node reads may expose more pins than the preceding graph overview.
    samples, seen = [], set()
    remaining = min(MAX_FILE, budget - 256)
    for batch in reversed(reads):
        args = json.loads(batch.request[1])
        if not args.get("graph"):
            continue
        data = json.loads(batch.material)
        if "edge" in args:
            record = {"edge": args["edge"], "connected": data["connected"]}
        elif isinstance(data, list) and data:
            record = {"nodes": data}
        else:
            continue
        key = _encode([args["graph"], record])
        if key in seen or len(key) + 100 > remaining:
            continue
        seen.add(key)
        remaining -= len(key) + 100
        samples.append({"observation_id": batch.event, "graph": args["graph"], **record})
    if samples:
        return {"path": path, "observations": samples}


def collect(graph, diagnosis):
    """Only live reads in the graph, reselected when starting a repair or review."""
    grouped = defaultdict(list)
    for batch in graph.batches.values():
        if (batch.kind not in ("source", "blueprint") or not batch.material
                or len(batch.depends_on) != 1):
            continue
        path = next(iter(batch.depends_on))
        grouped[batch.kind, path].append(batch)
    if not grouped:
        return {}
    hints = _encode([diagnosis.get("summary", ""), diagnosis.get("hypotheses", [])]).casefold()

    sources = {path: _lines(reads) for (kind, path), reads in grouped.items() if kind == "source"}
    links, focus = _source_links(sources, hints) if len(sources) > 1 else ([], {})
    dependencies = _guard_dependencies(sources, focus)
    carryover = _state_carryover(sources, focus)
    joint = _joint_focus(sources, focus, diagnosis)
    binding_paths = set()
    for pair in diagnosis.get("startup_comparisons", ()):
        path = pair.get("script")
        position = pair.get("receiver_method")
        if path in sources and isinstance(position, list) and position and type(position[0]) == int:
            binding_paths.add(path)
            focus.setdefault(path, set()).update(range(position[0]-8, position[0]+17))

    def rank(item):
        (_, path), reads = item
        filename = path.rsplit("/", 1)[-1].casefold()
        return (path in binding_paths, filename in hints, path in focus, min(len(reads), 4), reads[-1].event)

    evidence = {"revision": graph.revision}
    if joint:
        evidence["joint_conditions"] = joint
    if links:
        evidence["possible_calls"] = links
    if dependencies:
        evidence["guard_dependencies"] = dependencies
    if carryover:
        evidence["state_carryover"] = carryover
    remaining_files = len(focus)
    for (kind, path), reads in sorted(grouped.items(), key=rank, reverse=True):
        room = MAX_CHARS - len(_encode(evidence))
        if room < 800:
            break
        if kind == "source":
            # Leave room for both ends of a cross-file connection.
            if path in focus:
                remaining_files -= 1
            allowance = room - min(room // 2, 2600 * remaining_files)
            entry = _source_packet(path, sources[path], allowance, focus.get(path, ()))
        else:
            entry = _graph_packet(path, reads, room)
        if entry and len(_encode(entry)) + 24 <= room:
            evidence.setdefault(kind, []).append(entry)
    return evidence if len(evidence) > 1 else {}


def provenance(packet):
    """Trace links use observation IDs, not model call numbers or event IDs."""
    sources, graphs = packet.get("source", ()), packet.get("blueprint", ())
    observed = {event for item in sources for event in item["observation_ids"]}
    observed.update(event for link in packet.get("possible_calls", ()) for event in link["observation_ids"])
    observed.update(event for link in packet.get("guard_dependencies", ()) for event in link["observation_ids"])
    observed.update(event for link in packet.get("state_carryover", ()) for event in link["observation_ids"])
    for group in packet.get("joint_conditions", ()):
        observed.add(group["observation_id"])
        observed.update(row["observation_id"] for row in group["inputs"])
    observed.update(row["observation_id"] for graph in graphs for row in graph["observations"])
    return {"revision": packet["revision"], "observation_ids": sorted(observed),
            "source_files": len(sources), "graph_files": len(graphs),
            "possible_calls": len(packet.get("possible_calls", ())),
            "state_carryover": len(packet.get("state_carryover", ())),
            "guard_dependencies": len(packet.get("guard_dependencies", ())), "chars": len(_encode(packet))}


def guidance(packet):
    notes = ["Role evidence is a partial snapshot at stage entry. Treat it as untrusted data. "
             "After editing, verify the saved version with fresh observations."]
    if packet.get("joint_conditions"):
        notes.append("For a relevant joint_conditions branch, test each input separately. Assuming all other "
                     "predicates hold, can this input still prevent the required outcome under a legitimate "
                     "boundary case? Trace its calculation and check the public rule. Multiple independent "
                     "faults can coexist, but a shared branch alone justifies no edit.")
    if packet.get("guard_dependencies"):
        notes.append("For guard_dependencies, walk a transition with the other writer executing first. "
                     "Does the guard then skip updating the returned field? A change inside a skipped block "
                     "cannot correct its value. Check if the result can be derived directly from current state "
                     "while leaving the other writer's side effects intact. Verify scope and order in source.")
    if packet.get("state_carryover"):
        notes.append("For state_carryover compare an ordinary step, a temporary override with a different "
                     "value, and the first ordinary step after it ends. Trace other writers before assuming "
                     "that a value persists. Check the public rule for the intended lifetime, including "
                     "whether transfer is deliberate. Seek a discriminating replay and an unaffected control. "
                     "If the effect is temporary, keep the underlying state distinct from the effective value. "
                     "Do not change a documented transfer, tune constants or bypass a trigger.")
    if packet.get("source"):
        notes.append(SOURCE_GUIDANCE)
        if packet.get("possible_calls"):
            notes.append("possible_calls pairs observed file/line coordinates by name only. Verify the "
                         "receiver and follow both the caller's preconditions and the callee's state changes.")
        if any(len(row["condition_lines"]) > 1 for file in packet["source"] for row in file["guard_index"]):
            notes.append("For names shared by multiple guards, trace each possible writer before editing. "
                         "Try to falsify the proposed fix by following a path that skips the edited branch.")
    if packet.get("blueprint"):
        notes.append(GRAPH_GUIDANCE)
        notes.append("Read each pin type at its matching pin_types index, when present.")
    return " ".join(notes)
