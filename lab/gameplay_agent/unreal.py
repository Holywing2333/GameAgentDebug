"""Fixed-step playback in a fresh, trusted Unreal project copy."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from .harness import Tool
from .replay import observed_after_step, samples
from .staging import copy_tree
from .workspace import Workspace, IGNORED


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/ue/gameplay_replay.py"
SYMBOL = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
TAG = re.compile(r"[A-Za-z0-9_.-]{1,128}")
PACKAGE = re.compile(r"Content/(?:[\w-]+/)*[\w-]+\.umap")
GENERATED = {"DerivedDataCache", "Intermediate", "Saved"}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _tag(value):
    return isinstance(value, str) and TAG.fullmatch(value)


def _steps(rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 64 or not any("observe" in row for row in rows if isinstance(row, dict)):
        raise ValueError("Provide up to 64 steps including a property observation")
    waits = 0
    for step in rows:
        if not isinstance(step, dict):
            raise ValueError("Unreal replay steps are objects")
        if set(step) == {"wait"} and type(step["wait"]) is int and 1 <= step["wait"] <= 240:
            waits += step["wait"]
            continue
        field = "call" if "call" in step else "observe"
        member = step.get(field)
        allowed = {field, "node", "args"} if field == "call" else {field, "node"}
        if set(step) - allowed or not _tag(step.get("node")) or not isinstance(member, str) or not SYMBOL.fullmatch(member):
            raise ValueError("Use one public method or property on a uniquely tagged level actor")
        values = step.get("args", [])
        if not isinstance(values, list) or len(values) > 12 or any(
            type(value) not in (bool, int, float, str, type(None)) and
            not (isinstance(value, dict) and set(value) == {"actor"} and _tag(value["actor"]))
            for value in values
        ):
            raise ValueError("Supply scalar arguments or actor tag references")
    if waits > 1200:
        raise ValueError("The replay may wait at most 1200 frames")


class UnrealReplay:
    def __init__(self, root, run):
        self.editor = root / "Engine/Binaries/Win64/UnrealEditor-Cmd.exe"
        self.run = run
        if not self.editor.is_file() or not SCRIPT.is_file():
            raise ValueError("Unreal gameplay replay requires the Windows command-line editor and replay script")

    def _project(self, workspace, args, name):
        folder = args.get("project", ".")
        project = workspace.root if folder == "." else workspace.path(folder)
        scene = Workspace(project).path(args[name])
        scene_path = scene.relative_to(project).as_posix()
        descriptors = list(project.glob("*.uproject"))
        if not PACKAGE.fullmatch(scene_path) or not scene.is_file() or len(descriptors) != 1:
            raise ValueError("Select one .uproject and a visible Content/*.umap level")
        return project, descriptors[0].name, scene, scene_path

    def _execute(self, project, descriptor, scene, payload, timeout, *, promote=None):
        scratch = self.run / "native" / ("unreal-" + uuid4().hex[:12])
        scratch.mkdir(parents=True)
        request, result = scratch / "request.json", scratch / "result.json"
        wire = json.dumps({**payload, "package": "/Game/" + scene[8:-5]}, allow_nan=False)
        if len(wire) > 16384:
            raise ValueError("Unreal replay request exceeds 16 KiB")
        request.write_text(wire, encoding="utf-8")
        # A fresh editor project protects the original files from import, cache and map side effects.
        env = {key: val for key, val in os.environ.items() if key.upper() in {
            "SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "LOCALAPPDATA", "APPDATA", "USERPROFILE",
            "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "COMSPEC", "PROCESSOR_ARCHITECTURE"}}
        env.update(GAD_REPLAY_INPUT=str(request), GAD_REPLAY_OUTPUT=str(result))
        deadline = time.monotonic() + timeout
        with TemporaryDirectory(dir=scratch) as temp:
            copied = Path(temp) / "project"
            copy_tree(project, copied, omit=GENERATED, omit_names=IGNORED)
            command = [str(self.editor), str(copied / descriptor), "-Unattended", "-NullRHI",
                       "-NoSound", "-NoSplash", "-NoLiveCoding", "-NoP4", "-NoAssetRegistryCache",
                       "-DDC=NoShared", "-UseFixedTimeStep", "-FPS=60", "-StdOut", "-FullStdOutLogOutput",
                       f"-ExecutePythonScript={SCRIPT.as_posix()}"]
            log = scratch / "engine.log"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Unreal project staging exhausted the replay budget")
            try:
                with log.open("wb") as stream:
                    status = subprocess.run(command, cwd=copied, env=env, timeout=min(180, remaining),
                                            stdout=stream, stderr=subprocess.STDOUT).returncode
            except subprocess.TimeoutExpired:
                raise TimeoutError(f"Unreal editor timed out; see {log}") from None
            if status or not result.is_file():
                raise ValueError(f"Unreal editor produced no gameplay result; see {log}")
            data = json.loads(result.read_text(encoding="utf-8"))
            if "error" in data:
                raise ValueError(f"Unreal replay failed: {data['error'].splitlines()[-1]}")
            if promote is not None:
                promote(copied / scene)
            return data

    def replay(self, workspace, args, timeout):
        _steps(args["steps"])
        project, descriptor, _, scene = self._project(workspace, args, "scene")
        if args.keys() - {"project", "scene", "steps", "play_bridge"}:
            raise ValueError("Unexpected Unreal replay argument")
        bridge = args.get("play_bridge")
        if bridge is not None and (not isinstance(bridge, str) or not SYMBOL.fullmatch(bridge)):
            raise ValueError("The PIE bridge must name a trusted project editor class")
        result = self._execute(project, descriptor, scene, {"steps": args["steps"], "play_bridge": bridge}, timeout)
        output = json.dumps(result, ensure_ascii=False)
        samples(args, output)
        return output

    def edit(self, workspace, args, timeout):
        project, descriptor, _, scene = self._project(workspace, args, "path")
        asset = workspace.path(args["path"], writing=True)
        before, after = args["expect"], args["value"]
        if (args.keys() - {"path", "node", "property", "expect", "value"} or not _tag(args["node"])
                or not isinstance(args["property"], str) or not SYMBOL.fullmatch(args["property"])
                or type(before) not in (bool, int, float, str) or type(before) is not type(after) or before == after):
            raise ValueError("Supply one changed scalar property and its expected old value on a level actor")
        version = digest(asset)

        def promote(copy):
            if digest(asset) != version or digest(copy) == version:
                raise ValueError("The level is stale or the editor did not persist the property")
            workspace._save(asset, lambda dest: shutil.copyfile(copy, dest), replace=True)

        edit = {key: args[key] for key in ("node", "property", "expect", "value")}
        return json.dumps(self._execute(project, descriptor, scene, {"edit": edit}, timeout, promote=promote))

    def register(self, modules):
        modules.tools["ue_replay"] = Tool(
            'args {scene:"Content/Level.umap",steps:[{node:"player",call:"take_key"},'
            '{node:"player",call:"use_door",args:[{actor:"door_a"}]},{wait:1},'
            '{node:"door_a",observe:"is_open"}],play_bridge?}. Run trusted UE gameplay in a fresh fixed-step PIE world.',
            False, self.replay, native=True, replay_observed=observed_after_step)
        modules.tools["ue_set_level_value"] = Tool(
            'args {path:"Content/Level.umap",node:"unique_actor_tag",property:"opens_on_use",expect:false,value:true}. '
            'Change one serialized level actor property. Prefer verify_owner_edit when a replay can verify it.',
            True, self.edit, native=True, single_destination=True)
        modules.replay_tools.add("ue_replay")
        modules.trial_editors["ue_set_level_value"] = self.level_impact

    @staticmethod
    def level_impact(workspace, scene, args, peers):
        if workspace.path(scene) != workspace.path(args["path"]):
            raise ValueError("A level actor trial must change the level used by the frozen replay")
        return {"predicted_affected": [args["node"]] if args["node"] in peers else [],
                "shadowed": [], "unresolved": [], "basis": "single_level_actor"}
