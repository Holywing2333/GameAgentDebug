"""Run the gameplay agent on a developer project or a prepared evaluation task."""

import argparse
from functools import partial
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
from getpass import getpass
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import subprocess
import sys
from uuid import uuid4

from gameplay_agent import __version__, evidence, exploration
from gameplay_agent.benchmarks import NoEditsError, prepare, finalize
from gameplay_agent.evidence_graph import DESCRIPTION as GRAPH_DESCRIPTION, EvidenceGraph
from gameplay_agent.harness import BudgetExceeded, Harness, Limits, Modules, Tool
from gameplay_agent.owner_trial import DESCRIPTION as TRIAL_DESCRIPTION, verify_owner_edit
from gameplay_agent.ownership import Ownership
from gameplay_agent.project import describe_changes, prepare_project
from gameplay_agent.providers import concise_provider, create_provider, ProviderError
from gameplay_agent.replay import observed_after_step
from gameplay_agent.replay_review import InteractionReplay
from gameplay_agent.workspace import Workspace
from calibrate import digest, save_json


BUILTIN_TOOLS = {line.partition("(")[0] for line in Workspace.describe(writable=True).splitlines()}
BUILTIN_READS = {line.partition("(")[0] for line in Workspace.describe(writable=False).splitlines()}


def fingerprint(path, *, file_hashes=None):
    """Hash names and bytes, independent of staging directory and modification time."""
    sha = hashlib.sha256()
    files = [path] if path.is_file() else sorted(
        (p for p in path.rglob("*") if p.is_file()), key=lambda p: p.relative_to(path).as_posix())
    count = 0
    for file in files:
        name = file.relative_to(path).as_posix() if path.is_dir() else file.name
        hashed = digest(file)
        if file_hashes is not None:
            file_hashes[name] = hashed
        sha.update(name.encode("utf-8") + b"\0" + bytes.fromhex(hashed))
        count += 1
    return {"sha256": sha.hexdigest(), "files": count}


def git_provenance(root, paths):
    """Bind the receipt to a revision and flag local edits to the hashed sources."""
    if not (root / ".git").exists():
        return None
    # Reading provenance should not refresh the index or prevent running an exported source tree.
    git = ["git", "--no-optional-locks", "-C", str(root)]
    try:
        commit = subprocess.check_output([*git, "rev-parse", "--verify", "HEAD"],
                                         stderr=subprocess.DEVNULL, timeout=5).decode("ascii").strip()
        status = subprocess.check_output(
            [*git, "status", "--porcelain=v1", "--untracked-files=all", "--", *paths],
            stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    return {"commit": commit, "source_dirty": bool(status.strip())}


def parser(*, project_only=False):
    description = "Diagnose and repair gameplay defects in a copy of your project." if project_only else __doc__
    p = argparse.ArgumentParser(description=description)
    p.add_argument("--version", action="version", version=f"GameAgentDebug {__version__}")
    if project_only:
        p.set_defaults(benchmark="project", sample=None)
    else:
        p.add_argument("benchmark", choices=("swe-game", "cegame-bench", "craftbench-ue", "project"))
        p.add_argument("--sample", type=Path, help="Official CEGame sample.json or its directory for a staged input")
    p.add_argument("--source", type=Path, required=True,
                   help="Root of the game project" if project_only else "Project root or prepared task input")
    p.add_argument("--task-prompt", type=Path, required=project_only, help="Text with reproduction and expected behavior")
    p.add_argument("--checks", type=Path, help="JSON list of developer-authored read-only checks for a project")
    p.add_argument("--engine", help="Engine label (default: detect from project files)")
    p.add_argument("--out", type=Path, help="New run directory (project default: outputs/gameagentdebug/<unique>)")
    p.add_argument("--dry-run", action="store_true", help="Prepare isolated candidate and record input digest without model calls")
    p.add_argument("--provider", default="deepseek", choices=("deepseek", "qwen", "openai", "gpt", "custom"))
    p.add_argument("--model", help="Exact model ID from the provider")
    p.add_argument("--base-url")
    p.add_argument("--key-env")
    p.add_argument("--api-format", choices=("chat", "chat-stream", "responses"), default="chat")
    p.add_argument("--api-options", type=Path, help="JSON file of sampling, reasoning and response format options")
    p.add_argument("--single", action="store_true", help="One role with shared conversation across stages")
    p.add_argument("--no-review", action="store_true")
    p.add_argument("--guided-repair", action="store_true",
                   help="Reserve verification calls and carry failed approaches into later repairs")
    p.add_argument("--practice-inputs", type=Path,
                   help="Local development only. Re-measure a JSON list of player inputs before planning.")
    p.add_argument("--trace-prompts", action="store_true",
                   help="Include exact model input messages in local logs and reports (may contain private source)")
    p.add_argument("--no-scene-contrast", action="store_true", help="Disable cross-scene motion and support probes")
    p.add_argument("--no-scene-trials", action="store_true", help="Keep the contrasts but skip isolated proposal trials")
    p.add_argument("--no-component-trials", action="store_true",
                   help="Keep component observations but skip proposals from the built-in component adapter")
    p.add_argument("--no-interaction-objectives", action="store_true",
                   help="Let scene reviewers select controls directly without a separate objective")
    p.add_argument("--probe-policy", default="adaptive", help="adaptive, fixed, off or a registered plugin policy")
    p.add_argument("--reflection-policy", default="evidence",
                   help="evidence, replay-review, interaction-review, linear or a registered reflection policy")
    p.add_argument("--no-evidence-graph", action="store_true", help="Disable evidence indexing and retrieval")
    p.add_argument("--without-exploration", choices=(*exploration.COMPONENTS, "all"), action="append",
                   default=[], help="Disable one guided exploration component. Repeat to combine exclusions.")
    p.add_argument("--graph-exclude-source", action="append", default=[],
                   help="Leave one evidence source out of the graph while keeping its tool enabled")
    p.add_argument("--max-probes", type=int, default=3)
    p.add_argument("--max-calls", type=int, default=48)
    p.add_argument("--max-revisions", type=int, default=1)
    p.add_argument("--reply-tokens", type=int, default=4096)
    p.add_argument("--output-token-budget", type=int, help="Aggregate completion token ceiling for all roles together")
    p.add_argument("--max-native-calls", type=int, help="Shared native engine tool-call limit, including frozen probes")
    p.add_argument("--no-ownership", action="store_true", help="Disable property ownership tracing and anchored scalar edits")
    p.add_argument("--disable-tool", action="append", default=[], help="Remove one named tool for this experiment")
    p.add_argument("--timeout", type=float, help="Total generation seconds (0 for no wall limit), default from task")
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--ue-root", type=Path, help="Enable native UE 5.8 Blueprint graph tools")
    p.add_argument("--ue-replay", action="store_true",
                   help="Enable gameplay replay in trusted, prebuilt Unreal project copies; requires --ue-root")
    godot = p.add_mutually_exclusive_group()
    godot.add_argument("--godot-image", help="Enable isolated gameplay replay using a preloaded Docker image")
    godot.add_argument("--godot-bin", type=Path, help="Godot Linux editor binary for replay in a private unshare namespace")
    p.add_argument("--plugin", action="append", type=Path, default=[], help="Local Python file exporting register(modules)")
    return p


def assemble(args, run):
    modules = Modules()
    if getattr(args, "practice_inputs", None):
        modules.practice_inputs = json.loads(args.practice_inputs.read_text(encoding="utf-8-sig"))
    modules.exploration = exploration.Features.select(getattr(args, "without_exploration", ()),
                                                      evidence_graph=not args.no_evidence_graph)
    if getattr(args, "no_interaction_objectives", False):
        modules.roles.pop("interaction_objective", None)
    if not args.no_ownership:
        Ownership().register(modules)
    if args.ue_root:
        from gameplay_agent.blueprint import Blueprint
        Blueprint(args.ue_root.resolve(), run).register(modules)
    if args.ue_replay:
        if not args.ue_root:
            raise ValueError("--ue-replay requires --ue-root")
        from gameplay_agent.unreal import UnrealReplay
        UnrealReplay(args.ue_root.resolve(), run).register(modules)
    if args.godot_image or args.godot_bin:
        from gameplay_agent.godot import (DESCRIPTION, INPUT_EXAMPLE, GodotReplay, calibrate_interaction,
                                        exploratory_read, interaction_samples, planned_interaction, startup_readback,
                                        survey_on_launch, survey_on_read)
        from gameplay_agent.scene_contrast import contrast_scenes, contrast_demand
        from gameplay_agent import approach, live_godot, paired_readers, skills, spatial_readers, transition_window
        from gameplay_agent.component_trials import trial_components
        from gameplay_agent.scene_trials import trial_contrasts, trial_slots
        replay = GodotReplay(args.godot_image, binary=args.godot_bin)
        modules.tools["godot_replay"] = Tool(
            DESCRIPTION, False, replay.run, native=True, requires_engine=replay.requires_engine,
            replay_observed=observed_after_step,
            interaction=InteractionReplay(planned_interaction, interaction_samples, replay.input_context,
                                          engine="godot", calibrate=calibrate_interaction, route_control=True,
                                          episode=partial(live_godot.episode, replay) if replay.binary else None,
                                          approach_probe=approach.propose, skill_book=skills.godot_skills,
                                          input_example=INPUT_EXAMPLE, survey_on_read=survey_on_read,
                                          startup_readback=startup_readback,
                                          survey_on_launch=survey_on_launch,
                                          transition_plan=transition_window.plan,
                                          transition_summary=transition_window.summarize,
                                          reader_probe=paired_readers.probe,
                                          spatial_probe=spatial_readers.probe,
                                          counter_uses=transition_window.external_uses,
                                          exploratory_read=exploratory_read,
                                          trial_components=None if args.no_component_trials else trial_components,
                                          related_scenes=replay.related_scenes, discover_scene=replay.discover_scene,
                                          contrast_scope=replay.contrast_scope,
                                          linked_scenes=replay.linked_scenes,
                                          trial_slots=trial_slots,
                                          contrast_demand=contrast_demand,
                                          contrast_scenes=None if args.no_scene_contrast else contrast_scenes,
                                          trial_contrasts=None if args.no_scene_trials else trial_contrasts))
        modules.replay_tools.add("godot_replay")
    for path in args.plugin:
        spec = importlib.util.spec_from_file_location("gameplay_ext_" + digest(path)[:16], path)
        if spec is None or spec.loader is None:
            raise ValueError(f"Invalid Python plugin: {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        module.register(modules)
    sources = {extractor.kind for extractor in modules.graph_extractors.values()}
    missing = set(args.graph_exclude_source) - sources
    if missing:
        raise ValueError(f"Unknown graph source(s): {sorted(missing)}. Available: {sorted(sources)}")
    if not args.no_evidence_graph:
        enabled = {name: extractor for name, extractor in modules.graph_extractors.items()
                   if extractor.kind not in args.graph_exclude_source}
        modules.graph = EvidenceGraph(enabled)
        modules.tools["query_evidence"] = Tool(GRAPH_DESCRIPTION, False, modules.graph.query)
    if args.probe_policy not in modules.policies:
        raise ValueError(f"Unknown probe policy {args.probe_policy!r}. Available: {', '.join(modules.policies)}")
    if args.reflection_policy not in modules.reflection_policies:
        raise ValueError(f"Unknown reflection policy {args.reflection_policy!r}. "
                         f"Available: {', '.join(modules.reflection_policies)}")
    modules.tools.setdefault("verify_owner_edit", Tool(TRIAL_DESCRIPTION, True, verify_owner_edit,
                                                        single_destination=True, contextual=True))
    unknown = set(args.disable_tool) - BUILTIN_TOOLS - modules.tools.keys()
    if unknown:
        raise ValueError(f"Unknown tool(s) to disable: {sorted(unknown)}")
    modules.disabled.update(args.disable_tool)
    if not (modules.replay_tools - modules.disabled and modules.trial_editors.keys() - modules.disabled):
        modules.disabled.add("verify_owner_edit")
    return modules


def read_developer_checks(path, modules):
    data = path.read_bytes()
    checks = json.loads(data.decode("utf-8-sig"))
    evidence.validate_checks(checks)
    reads = (BUILTIN_READS - modules.tools.keys()) | {name for name, tool in modules.tools.items() if not tool.writable}
    unavailable = {spec["tool"] for spec in checks} - (reads - modules.disabled)
    if unavailable:
        raise ValueError(f"Developer checks require enabled read-only tools: {sorted(unavailable)}")
    return checks, {"path": str(path.resolve()), "sha256": hashlib.sha256(data).hexdigest(), "count": len(checks)}


def run_cell(args):
    options = json.loads(args.api_options.read_text(encoding="utf-8-sig")) if args.api_options else {}
    if args.provider == "deepseek" and isinstance(options, dict):
        # The gameplay loop exchanges JSON; keep the generic provider usable by other callers.
        options.setdefault("response_format", {"type": "json_object"})
    provider = create_provider(args.provider, args.model, args.base_url, args.key_env,
                               api_format=args.api_format, options=options)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lab = Path(__file__).resolve().parent
    project = args.benchmark == "project"
    default_output = lab.parent / "outputs/gameagentdebug" if project else lab / "runs"
    run = (args.out or default_output / f"{stamp}-gameplay-{uuid4().hex[:8]}").resolve()
    if run.is_relative_to(args.source.resolve()):
        raise ValueError("--out must be outside the prepared source")
    run.mkdir(parents=True, exist_ok=False)
    print(f"Output: {run}", flush=True)
    receipt = {"agent": "gameplay-agent", "version": __version__, "benchmark": args.benchmark,
               "source": str(args.source.resolve()), "started_utc": stamp, "repeat": args.repeat,
               "dry_run": args.dry_run, **provider.metadata, "single": args.single,
               "review": not args.no_review, "probe_policy": args.probe_policy,
               "guided_repair": args.guided_repair, "trace_prompts": args.trace_prompts, "trace_version": 1,
               "reflection_policy": args.reflection_policy,
               "evidence_graph": not args.no_evidence_graph, "graph_excluded_sources": args.graph_exclude_source,
               "ownership": not args.no_ownership, "disabled_tools": args.disable_tool,
               "host": {"system": platform.system(), "release": platform.release(), "python": platform.python_version()},
               "godot_image": args.godot_image, "ue_root": str(args.ue_root) if args.ue_root else None,
               "ue_replay": args.ue_replay,
               "godot_bin": str(args.godot_bin.resolve()) if args.godot_bin else None,
               "status": "preparing", "candidate": None, "official_score": None}
    record = run / "experiment.json"
    save_json(record, receipt)
    harness = None
    generation_usage = None
    try:
        sources = [Path(__file__), lab / "calibrate.py", *sorted((lab / "gameplay_agent").glob("*.py")),
                   *sorted((lab / "gameplay_agent").glob("*.gd")), *sorted((lab / "gameplay_agent").glob("*.sh"))]
        if project and (lab.parent / "gameagentdebug.py").is_file():
            sources.append(lab.parent / "gameagentdebug.py")
        if args.ue_root:
            sources.extend(lab.parent / "scripts/ue" / name for name in
                           ("bp_ir_dump.py", "bp_apply_agent_patch.py"))
        if args.ue_replay:
            sources.append(lab.parent / "scripts/ue/gameplay_replay.py")
        receipt["agent_files"] = {f.relative_to(lab.parent).as_posix(): digest(f) for f in sources}
        receipt["agent_git"] = git_provenance(lab.parent, receipt["agent_files"])
        receipt["plugins"] = [{"path": str(f.resolve()), "sha256": digest(f)} for f in args.plugin]
        modules = assemble(args, run)
        if modules.practice_inputs:
            receipt["practice_inputs"] = dict(count=len(modules.practice_inputs), sha256=digest(args.practice_inputs))
        receipt["scene_contrast_adapters"] = sorted(name for name, tool in modules.tools.items()
                                                   if name not in modules.disabled and tool.interaction
                                                   and tool.interaction.contrast_scenes)
        receipt["scene_trials"] = bool(receipt["scene_contrast_adapters"] and not args.no_scene_trials
                                       and not args.no_ownership and args.reflection_policy == "interaction-review")
        receipt["component_trial_adapters"] = sorted(name for name, tool in modules.tools.items()
                                                     if name not in modules.disabled and tool.interaction
                                                     and tool.interaction.trial_components)
        developer_checks = []
        if args.checks:
            developer_checks, receipt["developer_checks"] = read_developer_checks(args.checks, modules)
        if modules.graph is not None:
            receipt["graph_extractors"] = {name: extractor.kind for name, extractor in modules.graph.extractors.items()}
        if project:
            task = prepare_project(args.source, run, args.task_prompt, args.engine,
                                   keep_unreal_binaries=args.ue_replay)
        else:
            task = prepare(args.benchmark, args.source.resolve(), run,
                           sample=args.sample.resolve() if args.sample else None)
        if args.godot_bin:
            receipt["godot_sha256"] = digest(args.godot_bin)
        if args.ue_root:
            receipt["ue_build"] = json.loads((args.ue_root / "Engine/Build/Build.version").read_text(encoding="utf-8-sig"))
        seconds = task.metadata.get("agent_budget_seconds")
        if seconds is None and task.metadata.get("mode") == "port":
            seconds = 7200
        if args.timeout is not None:
            seconds = args.timeout
        limits = Limits(args.max_calls, seconds or None, args.reply_tokens, args.max_probes, args.max_revisions,
                        args.output_token_budget, args.max_native_calls)
        bugfix_package = task.benchmark == "swe-game" and task.metadata.get("mode") == "bugfix"
        before_files = {} if (project or bugfix_package) and not args.dry_run else None
        receipt.update(task=task.task_id, engine=task.engine, task_metadata=task.metadata,
                       exploration={"excluded": args.without_exploration,
                                    "enabled": exploration.resolve(modules, task.engine, args.guided_repair,
                                                                   args.reflection_policy).enabled(),
                                    "route_adapters": sorted(k for k, v in modules.interaction_replays(task.engine).items()
                                                             if v.route_control)},
                       workspace=str(task.workspace), visible_input=fingerprint(task.workspace, file_hashes=before_files),
                       prompt_sha256=hashlib.sha256(task.prompt.encode("utf-8")).hexdigest(),
                       limits=asdict(limits), tools=sorted((BUILTIN_TOOLS | modules.tools.keys()) - modules.disabled),
                       status="prepared")
        save_json(record, receipt)
        if args.dry_run:
            return 0
        if sys.stdin.isatty() and not os.environ.get(provider.key_env):
            provider = replace(provider, api_key=getpass(f"{provider.key_env} ({provider.base_url}): "))
        concise = concise_provider(provider)
        if concise is not None:
            receipt["concise_api_options"] = concise.options
        workspace = Workspace(task.workspace, can_write=task.writable)
        harness = Harness(task, workspace, provider, modules, limits, run, single=args.single,
                          review=not args.no_review, policy=args.probe_policy,
                          reflection_policy=args.reflection_policy, developer_checks=developer_checks,
                          concise_provider=concise, trace_prompts=args.trace_prompts, guided_repair=args.guided_repair)
        receipt["status"] = "generating"
        save_json(record, receipt)
        state = harness.execute()
        save_json(run / "diagnosis_and_repair.json", state)
        if harness.graph is not None:
            save_json(run / "evidence_graph.json", harness.graph.export())
        generation_usage = harness.usage()
        candidate = finalize(task)
        bundle = Path(task.metadata.get("candidate_bundle", candidate))
        after_files = {} if before_files is not None else None
        candidate_digest = fingerprint(bundle, file_hashes=after_files)
        verified = [*state["after"], *state.get("derived_regressions", [])]
        receipt["verification"] = {**evidence.verification(verified, before=state["before"]),
                                   "review_requested_changes": state.get("review", {}).get("revise")}
        if harness.check_authority is not None:
            receipt["verification"]["check_authority"] = list(harness.check_authority)
            outcome = state.get("reflection", {}).get("outcome", "unresolved")
            receipt["verification"]["outcome"] = outcome
            receipt["verification"]["status"] = {
                "verified": "checks_passed", "local": "local_only", "unresolved": "inconclusive",
                "regression": "checks_failed"}[outcome]
        if before_files is not None:
            if bugfix_package and "game/project.godot" in before_files:
                # Compare the delivered game rather than the surrounding task material.
                before_files = {path: sha for path, sha in before_files.items() if path.startswith("game/")}
                after_files = {path: sha for path, sha in after_files.items() if path.startswith("game/")}
            elif bugfix_package:
                # Older staged layouts can use another directory name before collection.
                after_files = {}
                fingerprint(task.workspace, file_hashes=after_files)
            changes = describe_changes(before_files, after_files)
            save_json(run / "changes.json", changes)
            receipt["changed_files"] = len(changes["files"])
            if not changes["files"]:
                receipt["verification"]["status"] = "no_changes"
        receipt.update(status="submitted", candidate=str(candidate), candidate_digest=candidate_digest)
        print(f"Verification: {receipt['verification']['status']}")
        print(f"Candidate: {candidate}")
        return 0
    except KeyboardInterrupt:
        receipt["status"] = "interrupted"
        return 130
    except Exception as exc:
        status = "failed"
        if isinstance(exc, ProviderError):
            status = "provider_error"
        elif isinstance(exc, BudgetExceeded):
            status = "budget_exhausted"
        elif isinstance(exc, NoEditsError):
            status = "fail_no_edits"
        receipt.update(status=status, error=f"{type(exc).__name__}: {exc}")
        print(receipt["error"], file=sys.stderr)
        return 1
    finally:
        if harness:
            usage = generation_usage or harness.usage()
            if harness.explorer:
                save_json(run / "exploration.json", harness.explorer.export())
            save_json(run / "usage.json", usage)
            receipt["returned_models"] = sorted({turn["model"] for turn in harness.turns})
        receipt["finished_utc"] = datetime.now(timezone.utc).isoformat()
        save_json(record, receipt)
        if harness:
            try:
                from gameplay_agent.trajectory import export
                export(run)
                print(f"Trajectory: {run / 'trajectory.html'}")
            except Exception as exc:
                # A derived view must never change the experimental outcome.
                print(f"Trajectory export failed: {exc}", file=sys.stderr)


def main(argv=None, *, project_only=False):
    p = parser(project_only=project_only)
    args = p.parse_args(argv)
    if args.benchmark == "project" and not args.task_prompt:
        p.error("project requires --task-prompt")
    if args.benchmark != "project" and (args.engine or args.task_prompt or args.checks):
        p.error("--engine, --task-prompt and --checks apply only to project mode")
    if args.sample and args.benchmark != "cegame-bench":
        p.error("--sample applies only to cegame-bench")
    if args.model is None:
        if args.provider != "deepseek":
            p.error("--model is required when selecting another provider")
        args.model = "deepseek-flash"
    if (args.max_calls < (2 if args.no_review else 3) or args.reply_tokens < 1 or args.repeat < 1
            or args.max_revisions < 0 or not 0 <= args.max_probes <= 6
            or args.output_token_budget is not None and args.output_token_budget < 1
            or args.max_native_calls is not None and args.max_native_calls < 0
            or args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout < 0)):
        p.error("Invalid generation budget or repeat number")
    try:
        return run_cell(args)
    except (OSError, ValueError) as exc:
        p.exit(2, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
