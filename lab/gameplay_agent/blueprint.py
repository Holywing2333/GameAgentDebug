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

from craftbench_blueprint import check_readback
from .harness import Tool


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts/ue"


class Blueprint:
    def __init__(self, root, run):
        self.editor = root / "Engine/Binaries/Win64/UnrealEditor-Cmd.exe"
        if not self.editor.is_file():
            raise ValueError("UE command-line editor missing under --ue-root")
        self.run = run
        self.graphs = {}

    @staticmethod
    def page(graph, args):
        selected = args.get("graph")
        if not selected:
            return json.dumps([{"name": g["name"], "nodes": len(g["nodes"])} for g in graph["graphs"]])
        nodes = next((g["nodes"] for g in graph["graphs"] if g["name"] == selected), None)
        if nodes is None:
            raise ValueError("Graph not found")
        offset = int(args.get("offset", 0))
        if offset < 0:
            raise ValueError("offset must be >= 0")
        if "node" in args:
            nodes = [n for n in nodes if n["id"] == args["node"]]
        return json.dumps([{"id": n["id"], "title": n["title"], "pins": [
            [p["name"], p["direction"], p["value"], p["links"]] for p in n["pins"]]}
            for n in nodes[offset:offset+6]], ensure_ascii=False)

    def invoke(self, workspace, args, timeout, *, edit=False):
        asset = workspace.path(args["path"], writing=edit)
        relative = asset.relative_to(workspace.root)
        if "Content" not in relative.parts or relative.suffix.lower() != ".uasset":
            raise ValueError("Supply a Blueprint path under Content/")
        relative = Path(*relative.parts[relative.parts.index("Content"):])
        if not all(re.fullmatch(r"[\w-]+", part) for part in relative.with_suffix("").parts):
            raise ValueError("Invalid Unreal package name")
        with asset.open("rb") as stream:
            signature = hashlib.file_digest(stream, "sha256").digest()
        cached = self.graphs.get(asset)
        if not edit and cached and cached[0] == signature:
            return self.page(cached[1], args)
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
                if result.returncode or not expected.is_file():
                    raise ValueError("Blueprint editor could not complete " + script + ". See native logs.")
                return json.loads(expected.read_text(encoding="utf-8"))

            if edit:
                patch.write_text(json.dumps(args["patch"]), encoding="utf-8")
                receipt = execute("bp_apply_agent_patch.py", edges)
            # Reopen the saved asset in a fresh editor process to verify persistent links.
            graph = execute("bp_ir_dump.py", ir)
            if edit:
                if not check_readback(graph, receipt):
                    raise ValueError("Reopened Blueprint graph differs from requested links")
                with tempfile.NamedTemporaryFile(dir=asset.parent, delete=False) as handle:
                    pending = Path(handle.name)
                try:
                    shutil.copyfile(copied, pending)
                    with pending.open("rb") as stream:
                        saved_signature = hashlib.file_digest(stream, "sha256").digest()
                    pending.replace(asset)
                finally:
                    pending.unlink(missing_ok=True)
                self.graphs[asset] = (saved_signature, graph)
                return json.dumps(receipt)
            self.graphs[asset] = (signature, graph)
            return self.page(graph, args)

    def register(self, modules):
        modules.tools["bp_graph"] = Tool("args {path, graph?, node?, offset?}. List graphs or six nodes with pins and links.",
                                         False, self.invoke, native=True)
        modules.tools["bp_edit"] = Tool(
            "args {path, patch:{graph,add_nodes:[{id,function}],remove_links:[...],add_links:[...]}}. "
            "Links use from_node/from_pin/to_node/to_pin. Engine function example /Script/Engine.Class:Function. "
            "Reopens the saved asset to verify edges.", True,
            lambda workspace, args, timeout: self.invoke(workspace, args, timeout, edit=True),
            native=True, single_destination=True)
