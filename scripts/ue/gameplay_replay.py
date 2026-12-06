"""Unreal Editor entry point for project-local replay and level property editing."""

import json
import os
from pathlib import Path
import traceback

import unreal


def finish(result):
    Path(os.environ["GAD_REPLAY_OUTPUT"]).write_text(json.dumps(result), encoding="utf-8")
    unreal.EditorPythonScripting.set_keep_python_script_alive(False)
    unreal.SystemLibrary.quit_editor()


def actor(world, tag):
    matches = unreal.GameplayStatics.get_all_actors_with_tag(world, tag)
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one actor with tag {tag!r}; found {len(matches)}")
    return matches[0]


def scalar(value):
    if value is None or type(value) in (bool, int, float, str):
        return value
    raise ValueError("Select a scalar Unreal property")


class Replay:
    def __init__(self, steps, bridge_name):
        self.steps, self.reads = steps, []
        self.index = 0
        self.origin = self.wait_until = None
        self.editor = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
        if bridge_name:
            bridge = getattr(unreal, bridge_name)
            self.start_play, self.end_play = bridge.start_replay, bridge.end_replay
        else:
            level = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
            if level is None:
                raise ValueError("This editor has no Level Editor subsystem; supply a project PIE bridge")
            self.start_play, self.end_play = level.editor_play_simulate, level.editor_request_end_play
        self.started = False
        unreal.EditorPythonScripting.set_keep_python_script_alive(True)
        self.callback = unreal.register_slate_post_tick_callback(self.advance)

    def advance(self, _delta):
        try:
            self.tick()
        except Exception:
            self.stop({"error": traceback.format_exc()})

    def stop(self, result):
        unreal.unregister_slate_post_tick_callback(self.callback)
        if self.started:
            self.end_play()
        finish(result)

    def tick(self):
        if not self.started:
            self.start_play()
            self.started = True
            return
        world = self.editor.get_game_world()
        if not world or unreal.GameplayStatics.get_world_delta_seconds(world) <= 0:
            return
        clock = unreal.GameplayStatics.get_time_seconds(world)
        if self.origin is None:
            self.origin = clock
        tick = round((clock - self.origin) * 60)
        if self.wait_until is not None and tick < self.wait_until:
            return
        while self.index < len(self.steps):
            step = self.steps[self.index]
            index = self.index
            self.index += 1
            if "wait" in step:
                self.wait_until = tick + step["wait"]
                return
            target = actor(world, step["node"])
            if "UEDPIE_" not in target.get_path_name():
                raise ValueError("The replay did not reach a Play In Editor actor")
            if "call" in step:
                arguments = [actor(world, value["actor"]) if isinstance(value, dict) else value
                             for value in step.get("args", [])]
                getattr(target, step["call"])(*arguments)
            else:
                self.reads.append({"step": index, "node": step["node"], "property": step["observe"],
                                   "physics_tick": tick, "value": scalar(target.get_editor_property(step["observe"]))})
        self.stop({"observations": self.reads, "mode": "PIE"})


def main():
    spec = json.loads(Path(os.environ["GAD_REPLAY_INPUT"]).read_text(encoding="utf-8"))
    maps = unreal.EditorLoadingAndSavingUtils
    world = maps.load_map(spec["package"])
    if not world:
        raise ValueError("Could not load the selected gameplay level")
    if "steps" in spec:
        Replay(spec["steps"], spec.get("play_bridge"))
        return
    edit = spec["edit"]
    obj = actor(world, edit["node"])
    before = scalar(obj.get_editor_property(edit["property"]))
    if type(before) is not type(edit["expect"]) or before != edit["expect"]:
        raise ValueError("The saved actor property does not match the expected value")
    obj.set_editor_property(edit["property"], edit["value"])
    if scalar(obj.get_editor_property(edit["property"])) != edit["value"] or not maps.save_map(world, spec["package"]):
        raise ValueError("The level did not save the requested property")
    finish({"before": before, "after": edit["value"], "actor": obj.get_path_name()})


try:
    main()
except Exception:
    finish({"error": traceback.format_exc()})
