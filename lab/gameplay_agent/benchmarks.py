"""Stage only the public handoff and collect one candidate for its original evaluator."""

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
from tempfile import TemporaryDirectory


class NoEditsError(ValueError):
    """The model completed a CraftBench attempt without a changed deliverable."""


def _json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _optional(path):
    return _json(path) if path.is_file() else {}


def _relative(value, *, allow_root=False):
    raw = str(value).replace("\\", "/")
    path = PurePosixPath(raw)
    if (not raw or path.is_absolute() or PureWindowsPath(raw).drive or ".." in path.parts
            or ":" in raw or (not path.parts and not allow_root)):
        raise ValueError(f"Expected a relative project path: {value!r}")
    return path.as_posix()


def _link(path):
    return path.is_symlink() or bool(getattr(path.lstat(), "st_reparse_tag", 0))


def _tree(root, *, omit=()):
    """Reject links instead of following them; preserve empty project directories."""
    if not root.is_dir() or _link(root):
        raise ValueError(f"Missing or linked input directory: {root}")

    def raise_error(error):
        raise error

    for parent, dirs, files in os.walk(root, onerror=raise_error):
        parent = Path(parent)
        dirs[:] = sorted(d for d in dirs if (parent / d).relative_to(root).as_posix() not in omit)
        for name in [*dirs, *sorted(files)]:
            entry = parent / name
            rel = entry.relative_to(root)
            if rel.as_posix() in omit:
                continue
            if _link(entry) or not (entry.is_dir() or entry.is_file()):
                raise ValueError(f"Unsupported link or special file in candidate material: {rel}")
            yield rel, entry


def _copy_tree(source, dest, omit=()):
    if dest.resolve().is_relative_to(source.resolve()):
        raise ValueError("Output must be outside the source tree")
    dest.mkdir(parents=True, exist_ok=False)
    for rel, entry in _tree(source, omit=omit):
        target = dest / rel
        if entry.is_dir():
            target.mkdir()
        else:
            shutil.copy2(entry, target)


@dataclass
class Task:
    benchmark: str
    workspace: Path
    prompt: str
    engine: str
    task_id: str
    metadata: dict
    # Only CraftBench limits file writes to a task-specific set. The baseline
    # also distinguishes pre-existing read-only files from new deliverables.
    original: set = field(default_factory=set, repr=False)
    allowed_files: set = field(default_factory=set, repr=False)
    new_roots: tuple = ()
    asset_roots: tuple = ()
    hashes: dict = field(default_factory=dict, repr=False)

    def writable(self, path):
        if not isinstance(path, (str, Path)):
            return False
        try:
            rel = _relative(path)
        except ValueError:
            return False
        if self.benchmark != "craftbench-ue":
            return True
        rel = rel.casefold()
        if rel in self.original:
            return rel in self.allowed_files
        roots = self.new_roots
        if rel.endswith((".uasset", ".umap")):
            roots += self.asset_roots
        return rel.startswith(roots)


def _swe(source, run):
    package = source.parent if source.name == "visible" else source
    if (source / "package").is_dir():
        package = source / "package"
    manifest = _json(package / "manifest.json")
    if manifest.get("blockers"):
        raise ValueError(f"Official SWE package declares blockers: {manifest['blockers']}")
    game, mode = manifest["game_id"], manifest["mode"]
    if mode not in ("brief", "gdd", "skeleton", "bugfix", "port"):
        raise ValueError(f"Unknown SWE-Game mode {mode!r}")
    case = manifest.get("case_id") or ""
    workspace = run / "workspace"
    _copy_tree(package / "visible", workspace)
    prompt = (workspace / "PROMPT.md").read_text(encoding="utf-8-sig")
    layout = {
        "brief": "Build the Godot project under game/. Write GDD.md and contractual tapes at workspace root.",
        "gdd": "Build the Godot project under game/. Write contractual tapes at workspace root.",
        "skeleton": "Complete the supplied skeleton/ project in place. Write contractual tapes at workspace root.",
        "bugfix": "Repair the supplied game/ project in place.",
        "port": "Edit the supplied target_unity/ project in place. Write ops.json and BUILD.md at workspace root.",
    }
    prompt += "\n\nHarness collection: " + layout[mode] + " The harness archives the resulting submission.\n"
    matrix = _optional(package.parent / "matrix" / "run.json")
    receipt = _optional(package.parent.parent.parent / "experiment.json")
    metadata = {"package": str(package), "scene": mode, "mode": mode, "game": game,
                "case_id": case, "engine_version": manifest.get("target_engine_version"),
                "revision": matrix.get("benchmark_commit") or receipt.get("evaluator_git_sha"),
                "benchmark_worktree_clean": matrix.get("benchmark_worktree_clean"),
                "task_data_revision": receipt.get("task_data_revision"),
                "visual_judge": matrix.get("visual_judge"), "release": receipt.get("release"),
                "agent_budget_seconds": (matrix.get("agent") or {}).get("timeout_s")}
    return Task("swe-game", workspace, prompt, manifest["target_engine"], case or game, metadata)


def _ce(source, run, sample):
    if sample is None:
        sample = source.parent if source.name == "input" else source
    definition = sample if sample.name == "sample.json" else sample / "sample.json"
    if not definition.is_file():
        raise ValueError("For staged CEGame input, provide --sample pointing to its official sample.json")
    info = _json(definition)
    inputs = info["input"]
    input_name = _relative(inputs["path"])
    input_rel = PurePosixPath(input_name)
    prompt_rel, project_rel = (PurePosixPath(_relative(inputs[k])).relative_to(input_rel)
                               for k in ("prompt", "starter_project"))
    visible = source if source.name == input_rel.name else source / input_name
    if not visible.is_dir():
        raise ValueError(f"CEGame input directory missing: {visible}")
    sample_id = info["sample_id"]
    engine = {"unreal engine": "unreal", "roblox studio": "roblox"}.get(
        info["engine"]["name"].lower(), info["engine"]["name"].lower())
    selector = f"{engine}/{sample_id}"
    receipt = _optional(visible.parent / "experiment.json")
    if receipt.get("task") and receipt["task"] not in (selector, sample_id):
        raise ValueError(f"CEGame run was staged for {receipt['task']}, requested {selector}")
    workspace = run / "input"
    _copy_tree(visible, workspace)
    project = workspace / project_rel
    if not project.exists():
        raise ValueError(f"Missing starter project: {project_rel}")
    prompt = (workspace / prompt_rel).read_text(encoding="utf-8-sig")
    native_place = None
    if engine == "roblox":
        submission = info.get("submission") or {}
        native_place = submission.get("native_place") or next(
            (p for p in submission.get("required", []) if p.lower().endswith(".rbxlx")), None)
        if native_place:
            native_place = PurePosixPath(_relative(native_place)).name
        prompt += ("\n\nThe harness accepts a complete returned directory at submission/ or a "
                   "complete ZIP at submission.zip. Include the required native Place in the "
                   "directory/archive, or put the exact named Place next to submission.zip. "
                   "Otherwise it submits the edited starter project directory.\n")
        if native_place:
            prompt += f"Required native Place filename: {native_place}\n"
    # Read the operator's release receipt only when it names this exact checkout.
    release = definition.parent.parent.parent.parent
    download = _optional(release.parent / "cegame-download-receipt.json")
    revision = download.get("revision") if str(release) + ".tar.gz" == download.get("source") else None
    metadata = {"sample": str(definition), "input_source": str(visible), "scene": engine,
                "starter_project": project_rel.as_posix(), "sample_version": info.get("sample_version"),
                "revision": revision, "engine_version": info["engine"].get("version"),
                "native_place": native_place,
                "evaluation_entry": info.get("evaluation", {}).get("entry"),
                "agent_budget_seconds": inputs.get("implementation_time_limit_seconds", 3600)}
    return Task("cegame-bench", workspace, prompt, engine, selector, metadata)


def _craft_manifest(source):
    if source.is_file() and source.name == "workspace_manifest.json":
        return source
    if (source / "workspace_manifest.json").is_file():
        return source / "workspace_manifest.json"
    parent = source / "prepare" if (source / "prepare").is_dir() else source
    manifests = list(parent.glob("*/workspace_manifest.json"))
    if len(manifests) != 1:
        raise ValueError("Select exactly one prepared CraftBench workspace_manifest.json")
    return manifests[0]


def _roots(preamble, marker):
    match = re.search(marker + r"\s*([^.]*)\.", preamble)
    if not match or match[1].strip() == "(none)":
        return ()
    return tuple(_relative(p.strip()).casefold().rstrip("/") + "/" for p in match[1].split(","))


def _craft(source, run):
    manifest = _craft_manifest(source)
    info = _json(manifest)
    project = Path(info["project_dir"])
    if not project.is_absolute():
        project = manifest.parent / project
    if not project.is_dir() or len(list(project.glob("*.uproject"))) != 1:
        raise ValueError("Prepared UE project is missing. Repeat the official single-task preflight.")
    prompt = (manifest.parent / "prompt.md").read_text(encoding="utf-8-sig")
    header = re.search(r"^# Task workspace \(([^)]+)\)", prompt, re.M)
    # Original run.py writes exactly these files next to each prepared handoff.
    receipt = next((_json(folder / "experiment.json") for folder in list(manifest.parents)[:4]
                    if (folder / "experiment.json").is_file()), {})
    selector = receipt.get("task") or (header[1] if header else None)
    if not selector:
        raise ValueError("CraftBench handoff has no task ID")
    if header and selector.split("/")[-1] != header[1]:
        raise ValueError("Task ID disagrees with the prepared prompt")
    workspace = run / "workspace"
    # Do not copy machine-specific build output, generated headers, logs or the
    # verifier stub added by the baseline's temporary editor build.
    omit = {"Binaries", "Intermediate", "Saved", "DerivedDataCache", ".git",
            "Source/CraftBenchTests", "AGENT_WRITABLE.json", "Tools"}
    _copy_tree(project, workspace, omit)
    prompt = prompt.replace(str(project), ".")
    preamble = prompt.split("\n# Task\n", 1)[0]
    writable = {_relative(item).casefold() for item in info["writable_files"]}
    source_roots = _roots(preamble, r"Create new files only under:")
    asset_roots = _roots(preamble, r"belong under:") + _roots(preamble, r"The root(?:s)? (?:is|are):")
    metadata = {"workspace_manifest": str(manifest), "project_source": str(project),
                "scene": selector.partition("/")[0] if "/" in selector else None,
                "task_spec": receipt.get("task_spec"), "revision": receipt.get("revision"),
                "runtime_revision": receipt.get("runtime_revision"),
                "agent_budget_seconds": receipt.get("agent_ceiling_s", 1200)}
    task = Task("craftbench-ue", workspace, prompt, "unreal", selector, metadata,
                allowed_files=writable, new_roots=source_roots, asset_roots=asset_roots)
    for rel, entry in _tree(workspace):
        if entry.is_file():
            name = rel.as_posix().casefold()
            task.original.add(name)
            if name in writable:
                with entry.open("rb") as stream:
                    task.hashes[name] = hashlib.file_digest(stream, "sha256").digest()
                entry.chmod(entry.stat().st_mode | stat.S_IWUSR)
    return task


def prepare(benchmark: str, source: Path, run: Path, *, sample: Path | None = None) -> Task:
    """Materialize the public input and bind the official task ID and write policy."""
    source = Path(source).resolve(strict=True)
    run = Path(run).resolve()
    if run.is_relative_to(source) or source.is_relative_to(run):
        raise ValueError("Run and input source must be disjoint paths")
    run.mkdir(parents=True, exist_ok=True)
    if benchmark == "swe-game":
        return _swe(source, run)
    if benchmark == "cegame-bench":
        return _ce(source, run, Path(sample).resolve() if sample else None)
    if benchmark == "craftbench-ue":
        return _craft(source, run)
    raise ValueError(f"Unknown benchmark: {benchmark}")


def prepare_project(source, run, prompt_file, engine=None):
    source = source.resolve(strict=True)
    workspace = run / "workspace"
    omit = {".git", ".hg", ".svn", ".godot", "Library", "Temp", "DerivedDataCache",
            "Intermediate", "Saved", "Binaries", "node_modules", "__pycache__", ".env"}
    prompt = prompt_file.read_text(encoding="utf-8-sig")
    if not prompt.strip():
        raise ValueError("The gameplay task prompt is empty")
    _copy_tree(source, workspace, omit)
    if not engine:
        if (workspace / "project.godot").is_file():
            engine = "godot"
        elif (workspace / "ProjectSettings").is_dir():
            engine = "unity"
        elif list(workspace.glob("*.uproject")):
            engine = "unreal"
        elif list(workspace.glob("*.project.json")):
            engine = "roblox"
        elif (workspace / "game.project").is_file():
            engine = "defold"
        else:
            engine = "generic"
    return Task("project", workspace, prompt, engine, source.name,
                {"project_source": str(source), "prompt": str(prompt_file.resolve()), "scene": "developer"})


def _collect_swe(task, out):
    root = task.workspace / "submission"
    if not root.is_dir():
        root = task.workspace
    if task.engine == "unity":
        def ready(p):
            return ((p / "Assets").is_dir() and (p / "Packages").is_dir()
                    and (p / "ProjectSettings/ProjectVersion.txt").is_file())
        extras = ("ops.json", "BUILD.md")
    else:
        def ready(p):
            return (p / "project.godot").is_file()
        extras = ("ops.json", "demos.json", "GDD.md")
    choices = [root] if ready(root) else sorted(p for p in root.iterdir() if p.is_dir() and ready(p))
    if len(choices) != 1:
        raise ValueError(f"Expected one {task.engine} submission project at the root or one level below")
    project = choices[0]
    out.mkdir()
    if task.engine == "unity":
        for name in ("Assets", "Packages", "ProjectSettings"):
            _copy_tree(project / name, out / name)
    else:
        # A project authored at the root of the visible handoff may use the
        # supplied assets directly. Keep assets, excluding task-only material
        # that would otherwise become Godot project resources.
        omit = set()
        if project == task.workspace:
            omit = {"PROMPT.md", "interface", "video", "statement.md", "DEMONSTRATIONS.md",
                    "SKELETON_TASK.md", "BUGFIX_TASK.md", "design", *extras}
        _copy_tree(project, out / "game", omit)
        levels = root / "gb_levels.json"
        if levels.is_file() and not (out / "game/gb_levels.json").exists():
            shutil.copy2(levels, out / "game/gb_levels.json")
        if (root / "design").is_dir():
            _copy_tree(root / "design", out / "design")
    for name in extras:
        for location in (root, project):
            if (location / name).is_file():
                shutil.copy2(location / name, out / name)
                break


def finalize(task: Task) -> Path:
    """Return the path expected by the original single-task evaluator."""
    # Validate the whole handoff again, including single-file sidecars that a
    # native authoring tool might have replaced with links.
    for _ in _tree(task.workspace):
        pass
    if task.benchmark == "project":
        return task.workspace
    if task.benchmark == "cegame-bench":
        project = task.workspace / task.metadata["starter_project"]
        if task.engine == "roblox":
            options = [p for p in (task.workspace / "submission.zip", task.workspace / "submission")
                       if p.exists()]
            if len(options) > 1:
                raise ValueError("Choose one Roblox delivery at submission/ or submission.zip")
            if options:
                delivery = options[0]
                if delivery.name == "submission":
                    if not delivery.is_dir():
                        raise ValueError("Roblox submission/ must be a directory")
                    return delivery
                if not delivery.is_file():
                    raise ValueError("Roblox submission.zip must be a file")
                bundle = task.workspace.parent / "roblox-delivery"
                bundle.mkdir()
                archived = bundle / delivery.name
                shutil.copy2(delivery, archived)
                place = task.metadata["native_place"]
                if place and (task.workspace / place).is_file():
                    shutil.copy2(task.workspace / place, bundle / place)
                task.metadata["candidate_bundle"] = str(bundle)
                return archived
        if not project.exists():
            raise ValueError("The CEGame project no longer exists")
        return project
    submission = task.workspace.parent / "submission"
    if submission.exists():
        raise FileExistsError(f"Candidate already archived: {submission}")
    with TemporaryDirectory(dir=submission.parent) as tmp:
        out = Path(tmp) / "submission"
        if task.benchmark == "swe-game":
            _collect_swe(task, out)
        else:
            out.mkdir()
            for rel, entry in _tree(task.workspace):
                if not entry.is_file() or not task.writable(rel):
                    continue
                with entry.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").digest()
                if digest == task.hashes.get(rel.as_posix().casefold()):
                    continue
                dest = out / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(entry, dest)
            if not any(out.iterdir()):
                raise NoEditsError("CraftBench candidate has no changed writable files")
        out.rename(submission)
    return submission
