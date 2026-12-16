"""Offline checks for the native graph editor. UE remains the final authority."""

from functools import cached_property
import json
import re


def check_readback(reopened: dict, edit: dict) -> bool:
    """Compare only the editor receipt with links read from the reopened asset."""
    edges = {
        (graph["name"], node["id"], pin["name"], target["node"], target["pin"])
        for graph in reopened["graphs"] for node in graph["nodes"]
        for pin in node["pins"] if pin["direction"] == "out" for target in pin["links"]
    }
    added = {(edit["graph"], *link) for link in edit["added"]}
    removed = {(edit["graph"], *link) for link in edit["removed"]}
    return added <= edges and edges.isdisjoint(removed)


# Index declarations in the operator's installed SDK only. Never follow paths
# supplied by the model and never treat an SDK match as a live Blueprint pin.
_LIBRARY = re.compile(r"\bclass\s+(?:\w+_API\s+)?U(\w+)\s*(?:final\s*)?:\s*public\s+UBlueprintFunctionLibrary\b")
_FUNCTION = re.compile(r"\bUFUNCTION\s*\(([^;{}]{1,1800}?)\)\s*static\s+([^;{}(]{1,240}?)\b(\w+)\s*\(")
_FUNCTION_PATH = re.compile(r"/Script/Engine\.\w+:\w+")


def _signature(meta, result, parameters):
    """SDK declaration hints only. Custom thunks may specialize pins after connection."""
    if not result.strip() or len(parameters) > 1200 or any(ch in parameters for ch in "{};\n#"):
        return {}
    flat = re.sub(r"UPARAM\(\s*ref\s*\)", "__input_ref ", parameters)
    flat = re.sub(r"UPARAM\([^()]*\)", "", flat)
    for _ in range(3):
        flat = re.sub(r"<[^<>]*>|\([^()]*\)", "", flat)
    if any(ch in flat for ch in "<>()"):
        return {}
    inputs, outputs = [], []
    for decl in flat.split(",") if flat.strip() else ():
        decl = decl.split("=", 1)[0].strip()
        match = re.search(r"\b(\w+)$", decl)
        if not match:
            return {}
        output = "&" in decl and "const" not in decl and "__input_ref" not in decl
        (outputs if output else inputs).append(match[1])
    if result.split()[-1] != "void":
        outputs.append("ReturnValue")
    if "BlueprintPure" not in meta or re.search(r"\bBlueprintPure\s*=\s*false\b", meta, re.I):
        inputs.insert(0, "execute")
        outputs.insert(0, "then")
    info = {"likely_in": inputs, "likely_out": outputs}
    if "CustomThunk" in meta:
        info["specializes_on_connection"] = True
    return info


class FunctionCatalog:
    def __init__(self, root):
        self.directory = root / "Engine/Source/Runtime/Engine/Classes/Kismet"

    @cached_property
    def entries(self):
        result = {}
        for file in sorted(self.directory.glob("*.h"))[:96]:
            try:
                if file.is_symlink() or file.stat().st_size > 2_000_000:
                    continue
                text = file.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError):
                continue
            text = re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)
            owners = list(_LIBRARY.finditer(text))
            if len(owners) != 1:
                continue
            for match in _FUNCTION.finditer(text, owners[0].end()):
                meta, result_type, name = match.groups()
                if not re.search(r"\bBlueprint(?:Pure|Callable)\b", meta):
                    continue
                if re.search(r"\b(?:BlueprintInternalUseOnly|DeprecatedFunction)\b", meta):
                    continue
                path = f"/Script/Engine.{owners[0][1]}:{name}"
                row = {"function": path}
                for field in ("DisplayName", "Category", "Keywords"):
                    value = re.search(r'\b' + field + r'\s*=\s*"([^"\n]{1,90})"', meta)
                    if value:
                        row[field] = value[1]
                if params := re.match(r"([^;{}]{0,1200}?)\)\s*(;|\{)", text[match.end():match.end()+1205]):
                    row.update(_signature(meta, result_type, " ".join(params[1].split())))
                result[path] = row
        return result

    def search(self, query, limit=10):
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 120:
            raise ValueError("Supply a short SDK name, keyword or category.")
        tokens = re.findall(r"[^\W_]+", query.casefold())
        if not tokens:
            raise ValueError("Use words from an SDK function or category.")
        matches = []
        for path, row in self.entries.items():
            name = path.partition(":")[2].casefold()
            owner = path.split(".", 1)[1].partition(":")[0].casefold()
            terms = " ".join((owner, name,
                              row.get("DisplayName", "").casefold(), row.get("Category", "").casefold(),
                              row.get("Keywords", "").casefold()))
            if all(t in terms for t in tokens):
                exact = query.casefold() in (name, row.get("DisplayName", "").casefold())
                matches.append(((not exact, len(name), path), row))
        if matches:
            return [row for _, row in sorted(matches)[:limit]]
        # Multiple SDK declarations are often requested in a single turn.
        # Fall back only to exact identifiers or owner-qualified short names.
        words = set(re.findall(r"\w+", query.casefold()))
        group = []
        for path, row in self.entries.items():
            owner, name = path.split(".", 1)[1].casefold().split(":")
            short = owner.removeprefix("blueprint").removesuffix("library")
            qualified = bool({owner, short} & words)
            if name in words or (qualified and name.rsplit("_", 1)[-1] in words):
                group.append((name not in words, path, row))
        return [row for _, _, row in sorted(group)[:limit]] if len(words) > 1 else []

    @cached_property
    def by_shape(self):
        shapes = {}
        for row in self.entries.values():
            if "likely_in" not in row:
                continue
            shape = (tuple(sorted(row["likely_in"])), tuple(sorted(row["likely_out"])))
            shapes.setdefault(shape, []).append(row)
        return shapes

    def match_node(self, node):
        """Suggest a function only on a unique title AND directed pin match."""
        title = node.get("title", "").casefold()
        if not title:
            return None
        shape = tuple(tuple(sorted(p["name"] for p in node["pins"] if p["direction"] == side))
                      for side in ("in", "out"))
        matches = [row for row in self.by_shape.get(shape, ())
                   if title in {row.get("DisplayName", "").casefold(),
                                row["function"].partition(":")[2].casefold()}]
        return matches[0]["function"] if len(matches) == 1 else None

    def invoke(self, workspace, args, timeout):
        if set(args) != {"query"}:
            raise ValueError("bp_functions accepts only query.")
        query = args["query"]
        if isinstance(query, list):
            if not 1 <= len(query) <= 8 or not all(isinstance(q, str) for q in query):
                raise ValueError("Supply one SDK query or an array of up to eight short queries.")
            # Interleave answers to avoid starving later queries, bounding the combined output.
            rows = [self.search(q) for q in query]
            combined = {}
            for index in range(10):
                for group in rows:
                    if index < len(group):
                        combined.setdefault(group[index]["function"], group[index])
            matches = list(combined.values())[:10]
        else:
            matches = self.search(query)
        return json.dumps({"source": "SDK declarations", "matches": matches})

    @staticmethod
    def reject_check(workspace, spec):
        raise ValueError("A function catalog cannot verify a candidate. Check its actual saved connections.")

    def unresolved(self, function):
        # Offer plausible declarations, never silently select one.
        query = function.rsplit(":", 1)[-1].rsplit(".", 1)[-1]
        options = self.search(query, 4) if re.fullmatch(r"\w{1,120}", query) else []
        suffix = " SDK candidates: " + ", ".join(r["function"] for r in options) if options else ""
        return f"Could not add function {function[:180]}. Verify its exact SDK path and signature.{suffix}"


def _shared_effect(node):
    """Actual incoming data and immediate control successors of a common operation."""
    shared, successors = [], []
    for pin in node["pins"]:
        kind = _kind(pin)
        if kind == "exec" and pin["direction"] == "out":
            dest = successors
        elif kind and kind != "exec" and pin["direction"] == "in":
            dest = shared
        else:
            continue
        for partner in pin["links"][:8]:
            if len(dest) < 8:
                dest.append([pin["name"], partner["node"], partner["pin"]])
    info = {}
    if shared:
        info["shared_input_sources"] = shared
    if successors:
        info["execution_successors"] = successors
    return info


def flow_hints(graphs, active, catalog):
    """Show converging execution paths and reusable operations found inside an asset."""
    hints = {}
    branches, shapes = [], []
    for graph in graphs[:40]:
        local = {node["id"]: node for node in graph.get("nodes", [])} if graph["name"] == active else {}
        for node in graph.get("nodes", [])[:100]:
            if graph["name"] == active:
                endpoints = {}
                for pin in node["pins"]:
                    if pin["direction"] == "out" and _kind(pin) == "exec":
                        for target in pin["links"]:
                            endpoints.setdefault((target["node"], target["pin"]), []).append(pin["name"])
                for target, pins in endpoints.items():
                    if len(set(pins)) > 1 and len(branches) < 5:
                        effect = _shared_effect(local[target[0]]) if target[0] in local else {}
                        sources = _shared_effect(node).get("shared_input_sources", [])
                        if sources:
                            effect["branch_inputs"] = sources
                        branches.append({"from": node["id"], "outputs": pins, "same_destination": target, **effect})
            if node.get("class") != "K2Node_CallFunction" or len(shapes) >= 10:
                continue
            if path := catalog.match_node(node):
                shape = {"graph": graph["name"], "id": node["id"], "title": node["title"],
                         "candidate_function": path}
                if len(node["pins"]) <= 16 and all(_kind(p) for p in node["pins"]):
                    shape["execution_pins"] = [p["name"] for p in node["pins"] if _kind(p) == "exec"]
                    for side in ("in", "out"):
                        shape["data_"+side] = [p["name"] for p in node["pins"]
                                               if p["direction"] == side and _kind(p) != "exec"]
                shapes.append(shape)
    if branches:
        hints["convergent_exec"] = branches[:5]
    if shapes:
        hints["sdk_shape_matches"] = shapes
    return hints


def data_on_shared_path(edge, branches):
    """The same data link may be needed on the unaffected side of the fork."""
    for branch in branches:
        if branch["same_destination"][0] != edge["to_node"]:
            continue
        triple = [edge["to_pin"], edge["from_node"], edge["from_pin"]]
        if triple in branch.get("shared_input_sources", []):
            return branch["from"]


def shared_input_changes(patch, current):
    """An implicit input replacement can affect every path into a shared operation."""
    if not patch["add_links"]:
        return []
    graph = next((g for g in current["graphs"] if g["name"] == patch["graph"]), None)
    if not graph or graph.get("error"):
        return []
    fields = ("from_node", "from_pin", "to_node", "to_pin")
    added = {tuple(link[k] for k in fields) for link in patch["add_links"]}
    removed = {tuple(link[k] for k in fields) for link in patch["remove_links"]}
    # An exec output can be rerouted implicitly when a new destination is connected.
    diverted = {e[:2] for e in added}
    nodes = {node["id"]: node for node in graph["nodes"]}
    changes = []
    for node in nodes.values():
        destinations = {}
        for pin in node["pins"]:
            if pin["direction"] != "out" or _kind(pin) != "exec":
                continue
            origin = (node["id"], pin["name"])
            for peer in pin["links"]:
                target = (peer["node"], peer["pin"])
                if origin not in diverted and origin + target not in removed:
                    destinations.setdefault(target, set()).add(pin["name"])
        for (operation, _), outputs in destinations.items():
            if len(outputs) < 2 or operation not in nodes:
                continue
            for inlet, upstream, output in _shared_effect(nodes[operation]).get("shared_input_sources", []):
                sources = sorted(e[:2] for e in added if e[2:] == (operation, inlet) and e[:2] != (upstream, output))
                if sources:
                    changes.append(dict(fork=node["id"], outputs=sorted(outputs)[:6], input=[operation, inlet],
                                        original=[upstream, output], proposed=sources[0]))
                    if len(changes) == 4:
                        return changes
    return changes


def pure_aliases(patch, catalog):
    """Flag probable control edges on pure SDK functions, without assuming their runtime type."""
    if not patch["add_nodes"] or not patch["add_links"]:
        return {}
    declared = {n["id"]: catalog.entries.get(n["function"], {}) for n in patch["add_nodes"]}
    conflicts = {}
    for i, edge in enumerate(patch["add_links"]):
        for side, pin, direction in (("to", "execute", "likely_in"), ("from", "then", "likely_out")):
            name = edge[side+"_node"]
            info = declared.get(name, {})
            if (edge[side+"_pin"] == pin and direction in info and pin not in info[direction]
                    and "execute" not in info.get("likely_in", [])):
                conflicts[name] = {"link": i, "data_in": info.get("likely_in"), "data_out": info.get("likely_out")}
    return conflicts


def execution_cuts(patch, current):
    """Describe potential side-effect loss using only explicit, previously wired exec pins."""
    if not current or not patch["remove_links"]:
        return {}
    graph = next((g for g in current["graphs"] if g["name"] == patch["graph"]), None)
    if not graph or graph.get("error"):
        return {}
    edges, branches = set(), set()
    for node in graph["nodes"]:
        outputs = {p["name"]: p for p in node["pins"] if p["direction"] == "out" and _kind(p) == "exec"}
        if len(outputs) > 1:
            branches.add(node["id"])
        for pin, p in outputs.items():
            edges.update((node["id"], pin, peer["node"], peer["pin"]) for peer in p["links"])
    fields = ("from_node", "from_pin", "to_node", "to_pin")
    removed = {tuple(link[k] for k in fields) for link in patch["remove_links"]} & edges
    added = {tuple(link[k] for k in fields) for link in patch["add_links"]}
    after = (edges - removed) | added
    # A connection to a data input does not preserve execution. Do not flag nodes
    # where another execution pin is still connected.
    inputs = {(node["id"], p["name"]) for node in graph["nodes"] for p in node["pins"]
              if p["direction"] == "in" and _kind(p) == "exec"}
    live = {e[2] for e in after if e[2:] in inputs}
    lost = sorted({e[2] for e in removed if e[2:] in inputs} - live)
    detached = sorted({e[:2] for e in removed if e[0] in branches} - {e[:2] for e in after})
    result = {}
    if lost:
        result["no_remaining_execution_input"] = lost[:6]
    if detached:
        result["unused_branch_output"] = detached[:6]
    # A connected operation can still be broken if its data pins silently
    # revert to defaults. Account for replacements on the same destination.
    data = set()
    for node in graph["nodes"]:
        for pin in node["pins"]:
            if pin["direction"] == "in" and _kind(pin) not in (None, "", "exec"):
                data.update((other["node"], other["pin"], node["id"], pin["name"])
                            for other in pin["links"])
    dropped = {tuple(link[k] for k in fields) for link in patch["remove_links"]} & data
    connected = {e[2:] for e in (data - dropped) | added}
    lost_data = sorted(e for e in dropped if e[2] in live and e[2:] not in connected)
    if lost_data:
        result["still_executed_without_input"] = lost_data[:6]
    aliases = {n["id"] for n in patch["add_nodes"]}
    # If ONE path is diverted into a new operation, a shared continuation
    # may remain reachable only via the original side of the fork.
    missing = []
    for old in sorted(removed):
        if old[0] not in branches or old[2] not in live:
            continue
        successors = [e[2:] for e in sorted(edges) if e[0] == old[2] and e in after]
        diverted = {e[2] for e in added if e[:2] == old[:2] and e[2] in aliases}
        for alias in sorted(diverted):
            if successors and not any(e[0] == alias for e in added):
                missing.append([alias, successors[:3]])
    if missing:
        result["new_path_stops_before_existing_continuation"] = missing[:4]
    return result


def _endpoint(nodes, link, side, direction, new_ids):
    node, name = link[side + "_node"], link[side + "_pin"]
    if node in new_ids:
        return None  # The editor assigns pins on creation.
    if node not in nodes:
        raise ValueError(f"Unknown node {node}. Read the graph, including later pages, before editing.")
    pins = [p for p in nodes[node]["pins"] if p["direction"] == direction]
    matches = [p for p in pins if p["name"] == name]
    if len(matches) != 1:
        choices = ", ".join(p["name"] for p in pins[:16])
        raise ValueError(f"Expected a unique {direction} pin {node}.{name}. Observed {direction} pins: {choices}")
    return matches[0]


def _kind(pin):
    schema = pin.get("type") if pin is not None else None
    return schema.get("type") if isinstance(schema, dict) else None


def validate_patch(patch, current=None):
    """Reject provably impossible operations before spending a native call."""
    new_ids = set()
    for node in patch["add_nodes"]:
        if node["id"] in new_ids:
            raise ValueError(f"Repeated node alias {node['id']}. Use distinct aliases in one edit.")
        new_ids.add(node["id"])
        if len(node["function"]) > 256 or not _FUNCTION_PATH.fullmatch(node["function"]):
            raise ValueError("Expected an SDK path /Script/Engine.Class:Function, not a display title.")
    if current is None:
        return
    graph = next((g for g in current["graphs"] if g["name"] == patch["graph"]), None)
    if graph is None:
        raise ValueError("Unknown graph. Read bp_graph without graph to list available names.")
    if graph.get("error"):
        return
    nodes = {n["id"]: n for n in graph["nodes"]}
    overlap = sorted(new_ids.intersection(nodes))
    if overlap:
        raise ValueError(f"New node alias already exists: {overlap[0]}. Use a distinct alias.")
    removed = set()
    conflicts = []
    for op in ("remove_links", "add_links"):
        for index, edge in enumerate(patch[op]):
            try:
                aliases = new_ids if op == "add_links" else set()
                a = _endpoint(nodes, edge, "from", "out", aliases)
                b = _endpoint(nodes, edge, "to", "in", aliases)
                if a is None or b is None:
                    continue
                kinds = {_kind(a), _kind(b)}
                if "exec" in kinds and kinds.intersection({"integer", "number", "boolean", "string", "array", "object"}):
                    raise ValueError("Execution and data pins cannot be linked. Trace the two paths separately.")
                key = tuple(edge[k] for k in ("from_node", "from_pin", "to_node", "to_pin"))
                if op == "remove_links":
                    if key in removed or not any(t["node"] == key[2] and t["pin"] == key[3] for t in a["links"]):
                        raise ValueError(f"The saved graph has no removable link {key}. Recheck the current endpoints.")
                    removed.add(key)
                elif key in removed:
                    conflicts.append((index, key))
            except ValueError as exc:
                raise ValueError(f"{op}[{index}] {exc}") from exc
    if conflicts:
        raise ValueError(f"Contradictory readback at add_links indices and endpoints {conflicts[:5]}. "
                         "These links are both removed and added. Omit unchanged edges from BOTH lists. "
                         "Only disconnect the endpoints whose final connection should actually disappear.")


def addition_order(patch, current, catalog):
    """Bind concrete inputs before interconnecting new type-dependent operations.

    Only permute data requests into new nodes. Preserve the request's indices for
    diagnostics, and leave ambiguous, competing or executable links in place.
    """
    links = patch["add_links"]
    order = list(range(len(links)))
    if not current or not patch["add_nodes"] or len(links) < 2:
        return order
    graph = next((g for g in current["graphs"] if g["name"] == patch["graph"]), None)
    if not graph or graph.get("error"):
        return order
    sdk = {n["id"]: catalog.entries.get(n["function"], {}) for n in patch["add_nodes"]}
    if not any(row.get("specializes_on_connection") for row in sdk.values()):
        return order
    typed = {(node["id"], p["name"]) for node in graph["nodes"] for p in node["pins"]
             if p["direction"] == "out" and _kind(p) in
             ("integer", "number", "boolean", "string", "array", "object")}
    seen, anchors, internal = set(), [], []
    for i, edge in enumerate(links):
        dest, pin = edge["to_node"], edge["to_pin"]
        if pin == "execute" or pin not in sdk.get(dest, {}).get("likely_in", ()):
            continue
        if (dest, pin) in seen:
            return order
        seen.add((dest, pin))
        src, output = edge["from_node"], edge["from_pin"]
        if (src, output) in typed:
            anchors.append(i)
        elif output != "then" and output in sdk.get(src, {}).get("likely_out", ()):
            internal.append(i)
    for index, request in zip(sorted(anchors + internal), anchors + internal):
        order[index] = request
    return order


def rejection_message(error, patch, catalog, addition_order=None):
    kind = error["kind"]
    if kind == "graph_missing":
        return "Graph not found. Use bp_graph to list the asset's graphs."
    if kind in {"function_unavailable", "invalid_node"}:
        new = patch["add_nodes"][error["index"]]
        if kind == "function_unavailable":
            return catalog.unresolved(new["function"])
        return f"Invalid node alias or function declaration: {new['id'][:100]}."
    if kind in {"node_missing", "link_rejected"}:
        op, index = error["op"], error["index"]
        if op == "add_links" and addition_order is not None:
            index = addition_order[index]
        link = patch[op][index]
        info = {field: error[field] for field in ("source_pins", "target_pins") if field in error}
        return (f"{op}[{index}] {kind}: {json.dumps(link, ensure_ascii=False)[:300]}. "
                f"Check pin names, direction and types. {json.dumps(info, ensure_ascii=False)[:700]}")
    return "Blueprint operation failed. Reinspect the saved graph."


def lost_inputs(original, reopened, receipt):
    """Check both ends of previously connected data inputs on a reopened graph.

    A new connection to the same input may legitimately replace the old one.
    Only protect links present on both ends of the original native read.
    """
    def edges(asset):
        outgoing, data_in = set(), set()
        for graph in asset["graphs"]:
            if graph["name"] != receipt["graph"] or graph.get("error"):
                continue
            for node in graph["nodes"]:
                for pin in node["pins"]:
                    if pin["direction"] == "out":
                        outgoing.update((node["id"], pin["name"], t["node"], t["pin"])
                                        for t in pin["links"])
                    elif pin["direction"] == "in" and _kind(pin) not in (None, "", "exec"):
                        data_in.update((t["node"], t["pin"], node["id"], pin["name"])
                                       for t in pin["links"])
        return outgoing & data_in

    old = edges(original)
    saved = edges(reopened)
    removed = {tuple(e) for e in receipt["removed"]}
    replaced = {e[2:] for e in saved & {tuple(e) for e in receipt["added"]}}
    return sorted(e for e in old - removed - saved if e[2:] not in replaced)


def link_difference(graph, receipt):
    """Describe a failed reopen using only the requested endpoints."""
    saved = {(node["id"], p["name"], t["node"], t["pin"])
             for g in graph["graphs"] if g["name"] == receipt["graph"] for node in g["nodes"]
             for p in node["pins"] if p["direction"] == "out" for t in p["links"]}
    missing = [e for e in receipt["added"] if tuple(e) not in saved]
    present = [e for e in receipt["removed"] if tuple(e) in saved]
    return json.dumps({"missing_added": missing[:3], "still_connected": present[:3]}, ensure_ascii=False)
