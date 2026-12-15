"""Offline checks for the native graph editor. UE remains the final authority."""

from functools import cached_property
import json
import re


# Index declarations in the operator's installed SDK only. Never follow paths
# supplied by the model and never treat an SDK match as a live Blueprint pin.
_LIBRARY = re.compile(r"\bclass\s+(?:\w+_API\s+)?U(\w+)\s*(?:final\s*)?:\s*public\s+UBlueprintFunctionLibrary\b")
_FUNCTION = re.compile(r"\bUFUNCTION\s*\(([^;{}]{1,1800}?)\)\s*static\s+([^;{}(]{1,240}?)\b(\w+)\s*\(")
_FUNCTION_PATH = re.compile(r"/Script/Engine\.\w+:\w+")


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
                meta, _, name = match.groups()
                if not re.search(r"\bBlueprint(?:Pure|Callable)\b", meta):
                    continue
                if re.search(r"\b(?:BlueprintInternalUseOnly|DeprecatedFunction)\b", meta):
                    continue
                path = f"/Script/Engine.{owners[0][1]}:{name}"
                row = {"function": path}
                for field in ("DisplayName", "Category"):
                    value = re.search(r'\b' + field + r'\s*=\s*"([^"\n]{1,90})"', meta)
                    if value:
                        row[field] = value[1]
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
            terms = " ".join((owner.removeprefix("blueprint").removesuffix("library"), name,
                              row.get("DisplayName", "").casefold(), row.get("Category", "").casefold()))
            if all(t in terms for t in tokens):
                exact = query.casefold() in (name, row.get("DisplayName", "").casefold())
                matches.append(((not exact, len(name), path), row))
        return [row for _, row in sorted(matches)[:limit]]

    def invoke(self, workspace, args, timeout):
        if set(args) != {"query"}:
            raise ValueError("bp_functions accepts only query.")
        return json.dumps({"source": "SDK declarations", "matches": self.search(args["query"])})

    @staticmethod
    def reject_check(workspace, spec):
        raise ValueError("A function catalog cannot verify a candidate. Check its actual saved connections.")

    def unresolved(self, function):
        # Offer plausible declarations, never silently select one.
        query = function.rsplit(":", 1)[-1].rsplit(".", 1)[-1]
        options = self.search(query, 4) if re.fullmatch(r"\w{1,120}", query) else []
        suffix = " SDK candidates: " + ", ".join(r["function"] for r in options) if options else ""
        return f"Could not add function {function[:180]}. Verify its exact SDK path and signature.{suffix}"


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
                    raise ValueError(f"Contradictory readback: {key} is both removed and added.")
            except ValueError as exc:
                raise ValueError(f"{op}[{index}] {exc}") from exc


def rejection_message(error, patch, catalog):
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
        link = patch[op][index]
        info = {field: error[field] for field in ("source_pins", "target_pins") if field in error}
        return (f"{op}[{index}] {kind}: {json.dumps(link, ensure_ascii=False)[:300]}. "
                f"Check pin names, direction and types. {json.dumps(info, ensure_ascii=False)[:700]}")
    return "Blueprint operation failed. Reinspect the saved graph."


def link_difference(graph, receipt):
    """Describe a failed reopen using only the requested endpoints."""
    saved = {(node["id"], p["name"], t["node"], t["pin"])
             for g in graph["graphs"] if g["name"] == receipt["graph"] for node in g["nodes"]
             for p in node["pins"] if p["direction"] == "out" for t in p["links"]}
    missing = [e for e in receipt["added"] if tuple(e) not in saved]
    present = [e for e in receipt["removed"] if tuple(e) in saved]
    return json.dumps({"missing_added": missing[:3], "still_connected": present[:3]}, ensure_ascii=False)
