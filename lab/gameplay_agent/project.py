"""Prepare a private candidate for a developer's own gameplay project."""

from dataclasses import dataclass
from pathlib import Path

from .public_context import progression_sections
from .staging import copy_tree, relative_path


OMIT_NAMES = {".git", ".hg", ".svn", ".godot", "node_modules", "__pycache__", ".env"}
ENGINE_OUTPUT = {
    "unity": {"Library", "Temp"},
    "unreal": {"DerivedDataCache", "Intermediate", "Saved", "Binaries"},
}


@dataclass
class ProjectTask:
    workspace: Path
    prompt: str
    engine: str
    task_id: str
    metadata: dict
    benchmark: str = "project"
    progression: tuple = ()

    @staticmethod
    def writable(path):
        if not isinstance(path, (str, Path)):
            return False
        try:
            relative_path(path)
        except ValueError:
            return False
        return True


def detect_engine(source):
    if (source / "project.godot").is_file():
        return "godot"
    if (source / "ProjectSettings/ProjectVersion.txt").is_file() or (
        (source / "ProjectSettings").is_dir() and (source / "Assets").is_dir()
    ):
        return "unity"
    if any(p.is_file() for p in source.glob("*.uproject")):
        return "unreal"
    if any(p.is_file() for p in source.glob("*.project.json")):
        return "roblox"
    if (source / "game.project").is_file():
        return "defold"
    return "generic"


def prepare_project(source, run, prompt_file, engine=None, *, keep_unreal_binaries=False):
    source = source.resolve(strict=True)
    workspace = run / "workspace"
    prompt = prompt_file.read_text(encoding="utf-8-sig")
    if not prompt.strip():
        raise ValueError("The gameplay task prompt is empty")
    engine = engine.strip().casefold() if engine else detect_engine(source)
    if not engine:
        raise ValueError("The engine label cannot be blank")
    # A folder such as Binaries or Library can contain real inputs in another
    # engine. Apply engine-specific exclusions only at this project's root.
    generated = set(ENGINE_OUTPUT.get(engine, ()))
    if engine == "unreal" and keep_unreal_binaries:
        generated.discard("Binaries")
    copy_tree(source, workspace, generated, omit_names=OMIT_NAMES)
    return ProjectTask(workspace, prompt, engine, source.name,
                       {"project_source": str(source), "prompt": str(prompt_file.resolve()),
                        "scene": "developer", "agent_budget_seconds": 1200},
                       progression=progression_sections(prompt, prompt_file.name))


def describe_changes(before, after):
    """Summarize actual candidate bytes, independently of the model's edit report."""
    files = []
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        change = "added" if old is None else "removed" if new is None else "modified"
        files.append({"path": path, "change": change, "before_sha256": old, "after_sha256": new})
    return {"schema": 1, "basis": "staged project before repair", "files": files}
