"""One disposable engine per episode. Only named player inputs cross into the sandbox."""
from contextlib import contextmanager
import json
import os
import select
import subprocess
import time

from .godot import MAX_FRAMES, MAX_SEGMENTS, MAX_STEP_FRAMES, _spec


def _snapshots(process, deadline):
    buffer = b""
    while True:
        if not select.select([process.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
            raise TimeoutError("Player session expired")
        chunk = os.read(process.stdout.fileno(), 65536)
        if not chunk:
            raise RuntimeError("Godot closed the player session")
        buffer += chunk
        if len(buffer) > 2 ** 20:
            raise ValueError("Oversize scene observation")
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            if line.startswith((b"SCRIPT ERROR:", b"REPLAY ERROR:")):
                raise RuntimeError(line.decode(errors="replace"))
            if line.startswith(b"GAMEPLAY_LIVE="):
                yield json.loads(line.partition(b"=")[2])


class Player:
    def __init__(self, process, context, deadline, limit):
        self.process, self.context = process, context
        self.readings = _snapshots(process, deadline)
        self.deadline, self.limit = deadline, limit
        self.keys = set(context["declared_input_actions"])
        self.state = next(self.readings)
        self.tape = []
        self.transitions = list(self.state["transitions"])

    def step(self, keys, frames):
        if (
            not isinstance(keys, (list, tuple))
            or type(frames) is not int
            or not 0 < frames <= MAX_STEP_FRAMES
            or len(keys) > 4
            or not set(keys) <= self.keys
        ):
            raise ValueError("Invalid duration or control")
        end = self.state["physics_tick"] + frames
        if end > self.limit or time.monotonic() >= self.deadline:
            raise TimeoutError("Player episode budget exhausted")
        command = dict(input=list(keys), frames=frames)
        self.process.stdin.write(json.dumps(command).encode() + b"\n")
        self.process.stdin.flush()
        previous = self.state
        state = next(self.readings)
        events = [[e["physics_tick"], e["actions"], e["pressed"]] for e in state["stream"]]
        want = [[end - frames, list(keys), True], [end, list(keys), False]] if keys else []
        if state["physics_tick"] != end or events != want:
            raise RuntimeError("Native input stream differs from request")
        if state["scene_epoch"] == previous["scene_epoch"]:
            state["maps"] = previous["maps"]
        self.tape.append(command)
        self.transitions.extend(state["transitions"])
        self.state = state
        return state


@contextmanager
def episode(engine, workspace, timeout, *, frame_limit=MAX_FRAMES * MAX_SEGMENTS):
    context = engine.input_context(workspace)
    scene = context["main_scene"]
    _spec(dict(scene=scene, steps=[{"observe": "@scene"}]))
    project = engine._project(workspace, context["project"])
    deadline = time.monotonic() + timeout
    wire = json.dumps(dict(scene=scene, live=True))
    with engine.launch(project, wire, context["project_ticks_per_second"], interactive=True) as (cmd, name, env):
        with subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, bufsize=0
        ) as proc:
            try:
                yield Player(proc, context, deadline, frame_limit)
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    if name:
                        subprocess.run(["docker", "rm", "-f", name], timeout=8, check=False)
