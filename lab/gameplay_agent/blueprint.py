"""Read and persist Blueprint graph edges using the installed UE 5.8 editor."""

import json
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from uuid import uuid4

from . import blueprint_plan, evidence
from .harness import Tool


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts/ue"
PATCH_FIELDS = {
    "add_nodes": {"id", "function"},
    "remove_links": {"from_node", "from_pin", "to_node", "to_pin"},
    "add_links": {"from_node", "from_pin", "to_node", "to_pin"},
}


def directed_edge_check(spec):
    """Only a typed query on a fully specified edge verifies that connection."""
    args = spec["args"]
    return (spec.get("select") == "/connected" and type(spec["expect"]) is bool
            and bool(args.get("graph")) and "node" not in args and "offset" not in args
            and isinstance(args.get("edge"), dict) and args["edge"].keys() == PATCH_FIELDS["add_links"])


class Blueprint:
    def __init__(self, root, run):
        self.editor = root / "Engine/Binaries/Win64/UnrealEditor-Cmd.exe"
        if not self.editor.is_file():
            raise ValueError("UE command-line editor missing under --ue-root")
        self.run = run
        self.graphs = {}
        self.catalog = blueprint_plan.FunctionCatalog(root)
        self.rejections = {}

    @staticmethod
    def _signature(asset):
        with asset.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").digest()

    def _graph_requires_engine(self, workspace, args):
        asset = workspace.path(args["path"])
        cached = self.graphs.get(asset)
        return cached is None or cached[0] != self._signature(asset)

    @staticmethod
    def _patch(value):
        if not isinstance(value, dict) or value.keys() - {"graph", *PATCH_FIELDS}:
            raise ValueError("Blueprint patch accepts graph, add_nodes, remove_links and add_links.")
        if not isinstance(value.get("graph"), str) or not value["graph"].strip():
            raise ValueError("Blueprint patch requires a graph name.")
        normalized = {"graph": value["graph"]}
        for operation, fields in PATCH_FIELDS.items():
            rows = value.get(operation, [])
            if not isinstance(rows, list) or any(
                not isinstance(row, dict) or not fields <= row.keys()
                or any(not isinstance(row[field], str) or not row[field].strip() for field in fields)
                for row in rows
            ):
                raise ValueError(f"Blueprint patch {operation} requires a list with {', '.join(sorted(fields))}.")
            normalized[operation] = rows
        return normalized

    def _prepare_edit(self, workspace, args):
        """Validate only against the graph for these exact bytes, even on retries."""
        asset = workspace.path(args["path"], writing=True)
        patch = self._patch(args.get("patch"))
        signature = self._signature(asset)
        cached = self.graphs.get(asset)
        current = cached[1] if cached and cached[0] == signature else None
        blueprint_plan.validate_patch(patch, current)
        request = hashlib.sha256(json.dumps(patch, sort_keys=True).encode()).digest()
        key = (asset, signature, request)
        if key in self.rejections:
            raise ValueError("Unchanged request already rejected on these asset bytes. " + self.rejections[key])
        return patch, key

    def _edit_requires_engine(self, workspace, args):
        patch, _ = self._prepare_edit(workspace, args)
        return any(patch[key] for key in PATCH_FIELDS)

    def review_edit(self, workspace, args):
        """An intentional disconnection is allowed. Prompt once for a path check."""
        try:
            patch, key = self._prepare_edit(workspace, args)
        except (KeyError, ValueError, OSError, TypeError):
            return None  # Return normal schema errors through the tool itself.
        asset, signature, _ = key
        cached = self.graphs.get(asset)
        if not cached or cached[0] != signature:
            return None
        pure = blueprint_plan.pure_aliases(patch, self.catalog)
        if pure:
            return key, ("These proposed functions appear to have no execution pins in the SDK: "
                         + json.dumps(pure, ensure_ascii=False)[:620]
                         + ". Feed their data outputs to the consuming operation. Route control only "
                         "through nodes with execution pins. Recheck the saved graph before a retry.")
        changes = blueprint_plan.shared_input_changes(patch, cached[1])
        if changes:
            return key, ("These outputs still reach the same operation. Replacing its data source changes "
                         "what ALL of them read, even without an explicit disconnection: "
                         + json.dumps(changes, ensure_ascii=False)[:650]
                         + ". Compare each path's required value and continuation with the branch analysis. "
                         "If only one path needs a different effect, keep the other path's inputs and "
                         "continuation intact and route the affected output to its own operation. "
                         "If a shared change is intended, confirm by repeating this edit.")
        cuts = blueprint_plan.execution_cuts(patch, cached[1])
        if cuts:
            return key, ("Check the proposed control flow and data links before saving. "
                         + json.dumps(cuts, ensure_ascii=False)[:720]
                         + ". For still_executed_without_input, omit the listed edge from remove_links "
                         "unless its input should revert to the default. Keep the data consumed by the "
                         "unchanged path. A new path may intentionally omit a continuation specific to "
                         "the other case. If this is the only warning and the omission is required, repeat "
                         "the same patch unchanged. Do not reconnect an effect that should be skipped.")

    @staticmethod
    def _connected(nodes, link):
        """Distinguish absent edges from misspelled pins and incomplete graph dumps."""
        if (not isinstance(link, dict) or link.keys() != PATCH_FIELDS["add_links"]
                or any(not isinstance(v, str) or not v.strip() for v in link.values())):
            raise ValueError("An edge needs from_node, from_pin, to_node and to_pin.")

        def points_at(side, direction, other):
            matches = [p for n in nodes if n["id"] == link[side + "_node"] for p in n["pins"]
                       if p["direction"] == direction and p["name"] == link[side + "_pin"]]
            if len(matches) != 1:
                raise ValueError("Expected one known " + direction + " pin on the specified node.")
            return any(row["node"] == link[other + "_node"] and row["pin"] == link[other + "_pin"]
                       for row in matches[0]["links"])

        connected = points_at("from", "out", "to")
        if connected != points_at("to", "in", "from"):
            raise ValueError("The two native endpoints disagree about the edge.")
        return connected

    @staticmethod
    def page(graph, args, catalog=None):
        selected = args.get("graph")
        if "edge" in args and (not selected or "node" in args or "offset" in args):
            raise ValueError("Supply path, graph and edge without node or offset for a connection check.")
        if not selected:
            return json.dumps([{"name": g["name"], "nodes": len(g["nodes"])} for g in graph["graphs"]])
        nodes = next((g["nodes"] for g in graph["graphs"] if g["name"] == selected), None)
        if nodes is None:
            raise ValueError("Graph not found")
        if "edge" in args:
            return json.dumps({"connected": Blueprint._connected(nodes, args["edge"])})
        offset = int(args.get("offset", 0))
        if offset < 0:
            raise ValueError("offset must be >= 0")
        if "node" in args:
            nodes = [n for n in nodes if n["id"] == args["node"]]
        # Keep the original four-element pin tuples and selector coordinates stable.
        result = []
        for node in nodes[offset:offset+6]:
            pins = node["pins"]
            row = {"id": node["id"], "title": node["title"], "pins": [
                [p["name"], p["direction"], p["value"], p["links"]] for p in pins]}
            if any("type" in p for p in pins):
                row["pin_types"] = [p.get("type") for p in pins]
            result.append(row)
        if result and offset+len(result) < len(nodes):
            result[0]["next_offset"] = offset+len(result)
        if result and not offset and "node" not in args and catalog is not None:
            planning = blueprint_plan.flow_hints(graph["graphs"], selected, catalog)
            if planning:
                result[0]["planning"] = planning
        payload = json.dumps(result, ensure_ascii=False)
        if len(payload) > 20000 and result and "planning" in result[0]:
            result[0].pop("planning")
            payload = json.dumps(result, ensure_ascii=False)
        if len(payload) > 20000:
            for row in result:
                row.pop("pin_types", None)
            payload = json.dumps(result, ensure_ascii=False)
        return payload

    def validate_check(self, workspace, spec):
        """Distinguish paged arrays from edge queries without another editor launch."""
        if "select" not in spec:
            return
        args, pointer = spec["args"], spec["select"]
        if "planning" in pointer.split("/"):
            raise ValueError("Planning hints are not verification. Check a saved edge or an observed pin.")
        hint = ("A graph page is an array, e.g. /0/title or /0/pins/0/0. For wiring use graph and "
                "edge:{from_node,from_pin,to_node,to_pin} without node or offset, select /connected, boolean expect.")
        if "edge" in args:
            if not directed_edge_check(spec):
                raise ValueError(hint)
        elif not pointer.split("/")[1].isdecimal():
            raise ValueError(hint)
        asset = workspace.path(args["path"])
        cached = self.graphs.get(asset)
        if not cached or cached[0] != self._signature(asset):
            return
        output = self.page(cached[1], args)
        try:
            value = evidence._read_pointer(output, pointer)
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            raise ValueError("No such value on the current page. " + hint) from exc
        matched = evidence.replay_match(value, spec["expect"])
        if matched is None:
            raise ValueError("Select a comparable scalar from the current page. " + hint)
        if ("edge" in args and spec.get("purpose") == "target" and spec["expect"] is False
                and matched is False):
            hints = blueprint_plan.flow_hints(cached[1]["graphs"], args["graph"], self.catalog)
            fork = blueprint_plan.data_on_shared_path(args["edge"], hints.get("convergent_exec", []))
            if fork:
                raise ValueError(f"The proposed target removes a data source shared by paths from {fork}. "
                                 "If it is still required on one path, target the affected execution edge "
                                 "and preserve the independent path. Check the intended effect of each output.")
        return matched

    def invoke(self, workspace, args, timeout, *, edit=False):
        asset = workspace.path(args["path"], writing=edit)
        relative = asset.relative_to(workspace.root)
        if "Content" not in relative.parts or relative.suffix.lower() != ".uasset":
            raise ValueError("Supply a Blueprint path under Content/")
        relative = Path(*relative.parts[relative.parts.index("Content"):])
        if not all(re.fullmatch(r"[\w-]+", part) for part in relative.with_suffix("").parts):
            raise ValueError("Invalid Unreal package name")
        normalized, edit_key = self._prepare_edit(workspace, args) if edit else (None, None)
        if normalized is not None and not any(normalized[key] for key in PATCH_FIELDS):
            return json.dumps({"graph": normalized["graph"], "added": [], "removed": []})
        signature = edit_key[1] if edit else self._signature(asset)
        cached = self.graphs.get(asset)
        if not edit and cached and cached[0] == signature:
            return self.page(cached[1], args, self.catalog)
        deadline = time.monotonic() + timeout
        scratch = self.run / "native" / uuid4().hex[:12]
        scratch.mkdir(parents=True)
        # Load only the selected asset into the established Blueprint-only editor project.
        with tempfile.TemporaryDirectory(dir=scratch) as temp:
            project = Path(temp) / "BlueprintEdit.uproject"
            project.write_text(json.dumps({"FileVersion": 3, "EngineAssociation": "5.8",
                "DisableEnginePluginsByDefault": True, "Plugins": [{"Name": p, "Enabled": True}
                for p in ("PythonScriptPlugin", "EditorScriptingUtilities")]}), encoding="utf-8")
            copied = project.parent / relative
            copied.parent.mkdir(parents=True)
            shutil.copyfile(asset, copied)
            ir, patch, edges = (scratch / name for name in ("graph.json", "patch.json", "edges.json"))
            env = {k: v for k, v in os.environ.items() if k.upper() in {
                "SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "LOCALAPPDATA", "APPDATA", "USERPROFILE",
                "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "COMSPEC", "PROCESSOR_ARCHITECTURE"}}
            env.update(CB_IR_ASSET="/Game/" + relative.with_suffix("").relative_to("Content").as_posix(),
                       CB_IR_OUT=str(ir), CB_AGENT_PATCH=str(patch), CB_AGENT_LINKS=str(edges), CB_IR_AUTORUN="1")

            def execute(script, expected):
                with (scratch / (script + ".log")).open("wb") as log:
                    try:
                        result = subprocess.run([str(self.editor), str(project), "-Unattended", "-NullRHI",
                            "-NoSplash", "-NoSound", "-NoP4", "-DDC-ForceMemoryCache", "-stdout",
                            f"-ExecutePythonScript={(SCRIPTS / script).as_posix()}"],
                            env=env, cwd=project.parent, timeout=max(0.01, min(180, deadline-time.monotonic())),
                            stdout=log, stderr=subprocess.STDOUT)
                    except subprocess.TimeoutExpired as exc:
                        raise ValueError("Blueprint editor timed out") from exc
                if edit and expected == edges and expected.is_file():
                    receipt = json.loads(expected.read_text(encoding="utf-8"))
                    if "error" in receipt:
                        reason = blueprint_plan.rejection_message(receipt["error"], normalized, self.catalog, order)
                        if receipt["error"]["kind"] in {"invalid_node", "function_unavailable", "node_missing",
                                                       "link_rejected"}:
                            self.rejections[edit_key] = reason
                        raise ValueError("Scratch edit discarded. " + reason)
                if result.returncode or not expected.is_file():
                    raise ValueError("Blueprint editor could not complete " + script + ". See native logs.")
                return json.loads(expected.read_text(encoding="utf-8"))

            if edit:
                current = cached[1] if cached and cached[0] == signature else None
                order = blueprint_plan.addition_order(normalized, current, self.catalog)
                scheduled = dict(normalized, add_links=[normalized["add_links"][i] for i in order])
                patch.write_text(json.dumps(scheduled), encoding="utf-8")
                receipt = execute("bp_apply_agent_patch.py", edges)
                if order != list(range(len(order))):
                    receipt["addition_order"] = order
            # Reopen the saved asset in a fresh editor process to verify persistent links.
            graph = execute("bp_ir_dump.py", ir)
            if edit:
                if not blueprint_plan.check_readback(graph, receipt):
                    reason = ("Reopened graph differs from requested links. Scratch edit discarded. "
                              + blueprint_plan.link_difference(graph, receipt))
                    self.rejections[edit_key] = reason
                    raise ValueError(reason)
                if cached and cached[0] == signature:
                    lost = blueprint_plan.lost_inputs(cached[1], graph, receipt)
                    if lost:
                        reason = ("Reopened Blueprint lost an existing data connection outside the patch. "
                                  "Scratch edit discarded. Inspect both endpoints: " + json.dumps(lost[:3]))
                        self.rejections[edit_key] = reason
                        raise ValueError(reason)
                aliases = receipt.get("aliases", {})
                if aliases:
                    written = {n["id"] for g in graph["graphs"] if g["name"] == normalized["graph"]
                               for n in g["nodes"]}
                    absent = [key for key, value in aliases.items() if value not in written]
                    if absent:
                        raise ValueError(f"New node aliases missing on reopen: {absent[:4]}. Scratch edit discarded.")
                    receipt["reopened_aliases"] = aliases
                if signature != self._signature(asset):
                    raise ValueError("Blueprint changed during the edit. Read the current graph and retry.")
                with tempfile.NamedTemporaryFile(dir=asset.parent, delete=False) as handle:
                    pending = Path(handle.name)
                try:
                    shutil.copyfile(copied, pending)
                    saved_signature = self._signature(pending)
                    pending.replace(asset)
                finally:
                    pending.unlink(missing_ok=True)
                self.graphs[asset] = (saved_signature, graph)
                return json.dumps(receipt)
            self.graphs[asset] = (signature, graph)
            return self.page(graph, args, self.catalog)

    def register(self, modules):
        if self.catalog.directory.is_dir():
            modules.tools["bp_functions"] = Tool(
                "args {query}. Search installed engine SDK declarations by name or category before adding "
                "a function. Use a string or an array of up to eight short queries. Multiple names can "
                "yield partial matches. likely_in and likely_out are SDK hints. Verify actual pins in the editor.",
                False, self.catalog.invoke, validate_check=self.catalog.reject_check)
        modules.tools["bp_graph"] = Tool(
            "args {path, graph?, node?, offset?}. Returns an array, up to six nodes with graph. "
            "Follow next_offset in row 0 for further pages. pin_types uses the same index as pins when available. "
            "Row 0 planning may show converging execution outputs and SDK paths inferred from existing "
            "node titles and pins across this asset. Check these hypotheses against the task. "
            "Node title /0/title, first pin name /0/pins/0/0. "
            "For an exact directed connection use {path,graph,edge:{from_node,from_pin,to_node,to_pin}}. "
            'Check the desired connection with select "/connected" and boolean expect. '
            "Pin names alone cannot distinguish a wired input from an unused one.",
            False, self.invoke, native=True, requires_engine=self._graph_requires_engine,
            require_target_selector=True, validate_check=self.validate_check, structural_predicate=directed_edge_check)
        modules.tools["bp_edit"] = Tool(
            "args {path, patch:{graph,add_nodes?,remove_links?,add_links?}}. Omitted operation lists are empty. "
            "Optional add_nodes uses [{id,function}]. Only add nodes that the actual gameplay fix needs. "
            "Links use from_node/from_pin/to_node/to_pin. Engine function example /Script/Engine.Class:Function. "
            "When correcting a destination pin, preserve the original source pin and upstream side effects. "
            "Reopens the saved asset to verify edges. New node IDs are aliases local to this patch. "
            "Use reopened_aliases for later edits.", True,
            lambda workspace, args, timeout: self.invoke(workspace, args, timeout, edit=True),
            native=True, single_destination=True, requires_engine=self._edit_requires_engine,
            review_edit=self.review_edit)
