"""Replay a short gameplay trace inside an operator-selected, local Godot 4 image."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path, PurePosixPath


DESCRIPTION = (
    'godot_replay {project:".",scene:"res://world.tscn",steps:[{call:"take_key",node:".",'
    'args:["player"]},{action:"interact",pressed:true},{wait:2},{observe:"is_open",node:"door_c"}]}. '
    'Replay in a fresh Godot 4 instance. Nodes are relative to the scene root. Call script methods '
    'with JSON scalar arguments, send InputMap events, wait physics frames, observe named properties.'
)
MARKER = b"GAMEPLAY_REPLAY_RESULT="
PROBE = Path(__file__).with_name("godot_probe.gd")
COMMAND = """
set -eu
mkdir -p /tmp/project
cp -R /candidate/. /tmp/project/
chmod -R u+w /tmp/project
cd /tmp/project
godot --headless --path . --import
exec godot --headless --fixed-fps 60 --path . --script /probe.gd -- /spec.json
"""


def _node(value):
    if not isinstance(value, str) or len(value) > 256:
        raise ValueError("Use a relative node path.")
    if value != "." and any(not part or part in (".", "..") or ":" in part or "\\" in part
                            for part in value.split("/")):
        raise ValueError("Use a relative node path within the scene.")
    return value


def _spec(args):
    scene = args.get("scene")
    if not isinstance(scene, str) or not scene.startswith("res://") or not scene.endswith((".tscn", ".scn")):
        raise ValueError("scene must name a res:// scene.")
    relative = scene[6:]
    if not relative or any(part in ("", ".", "..") for part in relative.split("/")) or any(c in relative for c in "\\:\0"):
        raise ValueError("scene must be within the selected project.")
    steps = args.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= 64:
        raise ValueError("Supply 1-64 replay steps.")
    frames = 0
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("Each step is an object.")
        if set(step) == {"wait"}:
            if type(step["wait"]) is not int or not 1 <= step["wait"] <= 240:
                raise ValueError("Wait 1-240 physics frames per step.")
            frames += step["wait"]
        elif set(step) == {"action", "pressed"}:
            if type(step["pressed"]) is not bool or not isinstance(step["action"], str) or not step["action"]:
                raise ValueError("InputMap step requires an action name and a pressed boolean.")
        elif "call" in step or "observe" in step:
            field = "call" if "call" in step else "observe"
            allowed = {field, "node", "args"} if field == "call" else {field, "node"}
            if set(step) - allowed or not isinstance(step[field], str) or not re.fullmatch(r"[A-Za-z_]\w*", step[field]):
                raise ValueError("Supply a gameplay method or property name.")
            _node(step.get("node", "."))
            values = step.get("args", [])
            if not isinstance(values, list) or len(values) > 12 or any(isinstance(v, (dict, list)) for v in values):
                raise ValueError("Use up to 12 scalar method arguments.")
        else:
            raise ValueError("Each step must specify call, action, wait or observe.")
    if frames > 1200 or not any("observe" in step for step in steps):
        raise ValueError("A replay needs an observation and may wait up to 1200 frames.")
    wire = json.dumps({"scene": scene, "steps": steps}, allow_nan=False)
    if len(wire) > 16384:
        raise ValueError("Replay specification exceeds 16 KiB.")
    return relative, wire


def _run_bounded(command, timeout, *, container=None, env=None):
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    tail = bytearray()
    script_error = False

    def drain():
        nonlocal script_error
        with process.stdout as stream:
            overlap = b""
            while chunk := stream.read(8192):
                script_error |= b"SCRIPT ERROR:" in overlap + chunk
                overlap = chunk[-16:]
                tail.extend(chunk)
                del tail[:-65536]

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        code = process.wait(timeout=timeout)
    except BaseException:
        process.kill()
        process.wait()
        # Killing the local docker client alone can leave its container running.
        try:
            if container:
                subprocess.run(["docker", "rm", "-f", container], timeout=8, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, check=False)
        finally:
            reader.join(timeout=1)
        raise
    reader.join()
    return code, bytes(tail), script_error


class GodotReplay:
    def __init__(self, image: str | None = None, *, binary: Path | None = None):
        if binary:
            if not sys.platform.startswith("linux") or not shutil.which("unshare"):
                raise ValueError("--godot-bin uses Linux user namespaces; run it inside Linux or WSL")
            binary = binary.resolve(strict=True)
            if not binary.is_file() or not os.access(binary, os.X_OK):
                raise ValueError("Supply the executable Godot editor binary")
        elif not isinstance(image, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./:@_-]{0,254}", image):
            raise ValueError("Supply a local Docker image name or digest.")
        self.image = image
        self.binary = binary

    def run(self, workspace, args: dict, timeout: float) -> str:
        relative, wire = _spec(args)
        folder = args.get("project", ".")
        project = workspace.root if folder == "." else workspace.path(folder)
        project = Path(project).resolve(strict=True)
        marker = (project / "project.godot").resolve(strict=True)
        scene = project.joinpath(*PurePosixPath(relative).parts).resolve(strict=True)
        if not (marker.is_file() and marker.is_relative_to(project) and scene.is_file() and scene.is_relative_to(project)):
            raise ValueError("Select a visible Godot project containing the requested scene.")
        if not timeout > 0:
            raise TimeoutError("Godot replay budget expired.")
        name = "gameplay-probe-" + uuid.uuid4().hex
        with tempfile.TemporaryDirectory(prefix="gameplay-replay-") as folder:
            spec = Path(folder) / "spec.json"
            spec.write_text(wire, encoding="utf-8")
            # Readable by the unprivileged user in the Linux container.
            if os.name != "nt":
                spec.chmod(0o644)
            if self.binary:
                root = Path(folder) / "root"
                root.mkdir()
                command = ["unshare", "--user", "--map-root-user", "--mount", "--net", "--pid", "--fork",
                           "--kill-child", "--propagation", "private", "sh", str(PROBE.with_name("godot_namespace.sh")),
                           str(root), str(project), str(self.binary), str(PROBE), str(spec)]
                runner_env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}
                container = None
            else:
                command = [
                    "docker", "run", "--rm", "--name", name, "--pull=never", "--network=none",
                    "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                    "--user=65534:65534", "--memory=1536m", "--memory-swap=1536m", "--cpus=2",
                    "--pids-limit=160", "--log-driver=none", "--tmpfs", "/tmp:rw,nosuid,nodev,size=768m,mode=1777",
                    "-e", "HOME=/tmp", "-v", f"{project}:/candidate:ro", "-v", f"{PROBE.resolve()}:/probe.gd:ro",
                    "-v", f"{spec}:/spec.json:ro", "--entrypoint", "/bin/sh", self.image, "-c", COMMAND,
                ]
                runner_env, container = None, name
            try:
                code, log, script_error = _run_bounded(command, min(timeout, 120), container=container, env=runner_env)
            except subprocess.TimeoutExpired:
                raise TimeoutError("Godot replay timed out.") from None
        if code or script_error:
            raise ValueError("Godot replay failed: " + log[-2400:].decode("utf-8", "replace").strip())
        for line in reversed(log.splitlines()):
            if line.startswith(MARKER):
                result = json.loads(line[len(MARKER):])
                if not isinstance(result, dict) or not isinstance(result.get("observations"), list):
                    break
                return json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        raise ValueError("Godot exited without a replay result.")
