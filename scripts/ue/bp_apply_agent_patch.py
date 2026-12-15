"""Apply one model-selected graph patch to a scratch copy and return typed diagnostics."""

import json
import os
from pathlib import Path

import unreal


patch = json.loads(Path(os.environ["CB_AGENT_PATCH"]).read_text(encoding="utf-8"))
result = Path(os.environ["CB_AGENT_LINKS"])
asset = unreal.EditorAssetLibrary.load_asset(os.environ["CB_IR_ASSET"])
lib = unreal.BlueprintEditorLibrary
pins = unreal.BlueprintGraphPinLibrary
graph = lib.find_graph(asset, patch["graph"])


def reject(kind, **fields):
    # The parent never publishes a failed scratch copy. Keep the machine-readable
    # reason separate from engine stdout, which can include private filesystem paths.
    result.write_text(json.dumps({"error": {"kind": kind, **fields}}), encoding="utf-8")
    raise ValueError(f"Blueprint operation rejected: {kind}")


if graph is None:
    reject("graph_missing")
editor = unreal.BlueprintGraphEditor.get_graph_editor(graph)
nodes = {str(node.get_name()): node for node in editor.list_all_nodes()}
aliases = {}
for index, new in enumerate(patch["add_nodes"]):
    if new["id"] in nodes or not new["function"].startswith("/Script/Engine."):
        reject("invalid_node", index=index)
    node = editor.add_call_function_node(new["function"])
    if node is None:
        reject("function_unavailable", index=index)
    nodes[new["id"]] = node
    aliases[new["id"]] = str(node.get_name())


def available(node):
    rows = []
    for pin in list(lib.list_all_pins(node))[:20]:
        direction = str(pins.get_pin_direction(pin))
        side = "in" if "EGPD_INPUT" in direction else "out" if "EGPD_OUTPUT" in direction else "?"
        rows.append([side, str(pins.get_pin_name(pin))[:80]])
    return rows


def edit_link(op, index, link, connect):
    source = nodes.get(link["from_node"])
    target = nodes.get(link["to_node"])
    if source is None or target is None:
        reject("node_missing", op=op, index=index)
    try:
        output = lib.find_output_pin(source, link["from_pin"])
        input_pin = lib.find_input_pin(target, link["to_pin"])
        success = connect(output, input_pin)
    except Exception:
        success = False
    if not success:
        reject("link_rejected", op=op, index=index,
               source_pins=available(source), target_pins=available(target))
    return [str(source.get_name()), link["from_pin"], str(target.get_name()), link["to_pin"]]


removed = [edit_link("remove_links", i, link, pins.break_single_pin_link)
           for i, link in enumerate(patch["remove_links"])]
added = [edit_link("add_links", i, link, pins.try_create_connection)
         for i, link in enumerate(patch["add_links"])]
lib.compile_blueprint(asset)
if not unreal.EditorAssetLibrary.save_loaded_asset(asset, False):
    raise RuntimeError("Could not save candidate Blueprint")
result.write_text(json.dumps({
    "graph": patch["graph"], "added": added, "removed": removed, "aliases": aliases,
}) + "\n", encoding="utf-8")
