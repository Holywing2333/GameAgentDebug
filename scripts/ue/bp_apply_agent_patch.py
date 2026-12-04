"""Apply a model-selected node and link patch to one task Blueprint."""

import json
import os
from pathlib import Path

import unreal


patch = json.loads(Path(os.environ["CB_AGENT_PATCH"]).read_text(encoding="utf-8"))
asset = unreal.EditorAssetLibrary.load_asset(os.environ["CB_IR_ASSET"])
lib = unreal.BlueprintEditorLibrary
pins = unreal.BlueprintGraphPinLibrary
graph = lib.find_graph(asset, patch["graph"])
editor = unreal.BlueprintGraphEditor.get_graph_editor(graph)
nodes = {str(node.get_name()): node for node in editor.list_all_nodes()}
for new in patch["add_nodes"]:
    if new["id"] in nodes or not new["function"].startswith("/Script/Engine."):
        raise ValueError(f"Invalid node declaration: {new}")
    node = editor.add_call_function_node(new["function"])
    if node is None:
        raise ValueError(f"Could not add function {new['function']}")
    nodes[new["id"]] = node


def edit_link(link, connect):
    source = nodes[link["from_node"]]
    target = nodes[link["to_node"]]
    output = lib.find_output_pin(source, link["from_pin"])
    input_pin = lib.find_input_pin(target, link["to_pin"])
    if not connect(output, input_pin):
        raise ValueError(f"Unreal rejected link operation: {link}")
    return [str(source.get_name()), link["from_pin"], str(target.get_name()), link["to_pin"]]


removed = [edit_link(link, pins.break_single_pin_link) for link in patch["remove_links"]]
added = [edit_link(link, pins.try_create_connection) for link in patch["add_links"]]
lib.compile_blueprint(asset)
if not unreal.EditorAssetLibrary.save_loaded_asset(asset, False):
    raise RuntimeError("Could not save candidate Blueprint")
Path(os.environ["CB_AGENT_LINKS"]).write_text(json.dumps({
    "graph": patch["graph"], "added": added, "removed": removed,
}) + "\n", encoding="utf-8")
