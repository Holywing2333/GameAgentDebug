# -*- coding: utf-8 -*-
"""Gate-1 probe: dump a Unreal Blueprint graph into the normalized intermediate
representation (IR) of patent claim 1 / step 1, then check whether the IR by
itself exposes the two structural defect families we care about.

UE 5.8 API route (established by bp_api_probe{,2,3}.py):
  * UBlueprint.UbergraphPages / UEdGraph.Nodes are protected -- not readable.
  * BlueprintEditorLibrary.list_graph_names / find_graph  -> graphs
  * BlueprintGraphEditor.get_graph_editor(graph)          -> a *instance* whose
    methods (list_all_nodes, add_*_node, remove_nodes) operate on that graph.
  * BlueprintEditorLibrary.list_all_pins(node)            -> pins
  * BlueprintGraphPinLibrary.list_connected_pins(pin)     -> links (edges)

Run inside the editor (PythonScriptPlugin):
    UnrealEditor-Cmd.exe <uproject> -ExecutePythonScript="<this file>" \\
        -unattended -nosplash -nullrhi -DDC-ForceMemoryCache

Environment:
    CB_IR_ASSET   asset path, default /Game/Tasks/gp-door-hitch-fix-bp/BP_Door
    CB_IR_OUT     output json path
    CB_IR_QUIT    set to 1 to quit the editor when done
"""
import unreal, hashlib, json, os, tempfile

ASSET = os.environ.get("CB_IR_ASSET", "/Game/Tasks/gp-door-hitch-fix-bp/BP_Door")
OUT = os.environ.get("CB_IR_OUT", os.path.join(tempfile.gettempdir(), "cb_bp_ir.json"))

BEL = unreal.BlueprintEditorLibrary
BGE = unreal.BlueprintGraphEditor
BPL = unreal.BlueprintGraphPinLibrary

EXEC = "exec"


def call(fn, *args, **kw):
    """Best-effort call; returns (ok, value)."""
    try:
        return True, fn(*args, **kw)
    except Exception:
        return False, None


def txt(v):
    try:
        return str(v)
    except Exception:
        return "?"


def short(v):
    """UE object/struct reprs are noisy; keep the tail that identifies the value."""
    t = txt(v)
    if "'" in t and t.count("'") >= 2:
        t = t.split("'")[-2]
    return t.split(".")[-1] if t.startswith("/") else t


def pin_type(pin):
    ok, schema = call(BPL.get_pin_type_as_json_schema, pin)
    if ok and schema:
        try:
            return json.loads(schema)
        except Exception:
            return {"schema": txt(schema)}
    ok, disp = call(BPL.get_pin_type_display_string, pin)
    return {"display": txt(disp) if ok else "?"}


def pin_direction(pin):
    ok, d = call(BPL.get_pin_direction, pin)
    if not ok:
        return "?"
    t = txt(d)
    if "EGPD_INPUT" in t:
        return "in"
    if "EGPD_OUTPUT" in t:
        return "out"
    if "EGPD_MAX" in t:
        return "max"
    return t


def is_exec(pin):
    t = pin_type(pin)
    blob = json.dumps(t, ensure_ascii=False).lower()
    return EXEC in blob


def collect_graph(graph, graph_name):
    ok, editor = call(BGE.get_graph_editor, graph)
    if not ok or editor is None:
        return {"name": graph_name, "error": "get_graph_editor failed", "nodes": []}

    ok, nodes = call(editor.list_all_nodes)
    nodes = list(nodes) if ok and nodes else []

    out_nodes = []
    for n in nodes:
        name = txt(n.get_name())
        _, title = call(BEL.get_node_title, n)
        _, category = call(BEL.get_node_category, n)
        _, pins = call(BEL.list_all_pins, n)
        pins = list(pins) if pins else []

        out_pins = []
        for p in pins:
            ok, pname = call(BPL.get_pin_name, p)
            pname = txt(pname) if ok else "?"
            pdir = pin_direction(p)
            ok, value = call(BPL.get_pin_value, p)
            value = txt(value) if ok else ""
            _, linked = call(BPL.list_connected_pins, p)
            links = []
            for lp in (list(linked) if linked else []):
                _, owner = call(BPL.get_owning_node, lp)
                _, lname = call(BPL.get_pin_name, lp)
                links.append({
                    "node": txt(owner.get_name()) if owner is not None else "?",
                    "pin": txt(lname) if lname is not None else "?",
                })
            links.sort(key=lambda d: (d["node"], d["pin"]))
            out_pins.append({
                "name": pname,
                "direction": pdir,
                "type": pin_type(p),
                "value": value,
                "links": links,
            })
            # drop the proxy now; holding every pin alive across the whole graph is
            # what makes the editor's working set climb on large assets
            del p
        out_pins.sort(key=lambda d: (d["direction"], d["name"]))
        del pins

        out_nodes.append({
            "id": name,
            "class": txt(n.get_class().get_name()) if hasattr(n, "get_class") else "?",
            "title": txt(title) if title is not None else "",
            "category": txt(category) if category is not None else "",
            "pins": out_pins,
        })
        del n

    del nodes
    out_nodes.sort(key=lambda d: (d["class"], d["id"]))
    return {"name": graph_name, "nodes": out_nodes, "node_count": len(out_nodes)}


ENGINE_HINTS = ("BeginPlay", "Tick", "EndPlay", "Overlap", "Hit", "Destroyed",
                "Construct", "Destruct", "Possessed", "UnPossessed", "AnyDamage",
                "ActorBegin", "ActorEnd")


def analyse(ir):
    exec_multi = []
    lifecycle = []
    n_nodes = n_pins = n_links = n_exec = 0

    for g in ir["graphs"]:
        for n in g.get("nodes", []):
            n_nodes += 1
            title = (n.get("title") or "") + " " + (n.get("id") or "")
            if any(h in title for h in ENGINE_HINTS):
                lifecycle.append({"graph": g["name"], "node": n["id"],
                                  "title": n.get("title", "")})
            by_node = {}
            for p in n.get("pins", []):
                n_pins += 1
                # NOTE: operate on the IR dict, not on a live pin object -- the
                # live-object helpers cannot see dicts and silently return False.
                if EXEC not in json.dumps(p.get("type", {}), ensure_ascii=False).lower():
                    continue
                for lk in p.get("links", []):
                    n_links += 1
                    n_exec += 1
                    by_node.setdefault(lk["node"], []).append(p["name"])
            for target, srcpins in by_node.items():
                if len(srcpins) >= 2:
                    exec_multi.append({
                        "graph": g["name"],
                        "from_node": n["id"],
                        "from_title": n.get("title", ""),
                        "to_node": target,
                        "exec_pins": sorted(srcpins),
                    })

    return {
        "graphs": len(ir["graphs"]),
        "nodes": n_nodes,
        "pins": n_pins,
        "links": n_links,
        "exec_edges": n_exec,
        "lifecycle_hooks": lifecycle,
        "D1_exec_multi_target": exec_multi,
    }


def canonical(ir):
    """Position- and locale-free form: the part that must survive a round trip.

    get_node_title / get_node_category return localized text (we observed
    "事件BeginPlay" and "数学|旋转"), and layout coordinates are non-semantic, so
    both are excluded -- otherwise two semantically identical assets would produce
    different IR, violating step 1's uniqueness requirement.
    """
    out = []
    for g in ir["graphs"]:
        for n in g.get("nodes", []):
            pins = []
            for p in n.get("pins", []):
                pins.append({
                    "name": p["name"],
                    "direction": p["direction"],
                    "type": p["type"],
                    "value": p["value"],
                    "links": sorted((lk["node"], lk["pin"]) for lk in p["links"]),
                })
            pins.sort(key=lambda d: (d["direction"], d["name"]))
            out.append({"class": n["class"], "pins": pins})
    out.sort(key=lambda d: (d["class"], json.dumps(d["pins"], sort_keys=True,
                                                   ensure_ascii=False)))
    return json.dumps(out, sort_keys=True, ensure_ascii=False)


def main():
    report = {"asset": ASSET, "ok": False, "api": "BlueprintGraphEditor/UE5.8"}

    bp = unreal.EditorAssetLibrary.load_asset(ASSET)
    if bp is None:
        report["error"] = "load_asset returned None"
        _write(OUT + ".report.json", report)
        print("CB_IR FAIL load_asset(%s) -> None" % ASSET)
        return

    report["class"] = txt(bp.get_class().get_name())

    ok, names = call(BEL.list_graph_names, bp)
    names = list(names) if ok and names else []
    report["graph_names"] = [txt(x) for x in names]

    graphs = []
    for gname in names:
        ok, g = call(BEL.find_graph, bp, gname)
        if not ok or g is None:
            graphs.append({"name": txt(gname), "error": "find_graph failed", "nodes": []})
            continue
        graphs.append(collect_graph(g, txt(gname)))

    ir = {
        "schema": "bp-ir/1",
        "asset": ASSET,
        "blueprint_class": report["class"],
        "graphs": graphs,
    }
    ir["analysis"] = analyse(ir)
    ir["digest"] = hashlib.sha256(canonical(ir).encode("utf-8")).hexdigest()

    _write(OUT, ir)
    report["ok"] = True
    report["out"] = OUT
    report["analysis"] = ir["analysis"]
    _write(OUT + ".report.json", report)

    a = ir["analysis"]
    print("CB_IR OK asset=%s graphs=%d nodes=%d pins=%d links=%d exec=%d D1=%d"
          % (ASSET, a["graphs"], a["nodes"], a["pins"], a["links"],
             a["exec_edges"], len(a["D1_exec_multi_target"])))
    print("CB_IR OUT %s" % OUT)


def _write(path, obj):
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2, ensure_ascii=False, sort_keys=True, default=str)
    except Exception as exc:
        print("CB_IR write failed %s: %s" % (path, exc))


if os.environ.get("CB_IR_AUTORUN", "1") == "1":
    main()

if os.environ.get("CB_IR_QUIT") == "1":
    print("CB_IR QUIT")
    unreal.SystemLibrary.quit_editor()
