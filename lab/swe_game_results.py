"""Export complete task ledgers from a pinned SWE-Game run without scoring it again."""

import argparse
from collections import Counter
import csv
import json
import os
from pathlib import Path
from statistics import mean
import subprocess
import sys


REPO = Path(r"F:\gb\data\SWE-Game-full")
EVALUATOR = "a1de4d63f750bcc70cbccc8aca0ad672ef189cca"
REVISION = "329698d3e2c8d26fc322014ad6b141529c010629"
COUNTS = {"brief": 41, "gdd": 41, "skeleton": 41, "bugfix": 82, "port": 41}
REGISTRIES = {"brief": "2026-09-19.mode1-vlm1", "gdd": "2026-09-19.mode2-vlm1",
              "skeleton": "2026-09-19.mode3-vlm1", "bugfix": "2026-09-15.mode4-redesign1",
              "port": "2026-10.mode5-evidence-five-visual1"}
CONSTRUCTION = {"brief", "gdd", "skeleton"}
CATEGORIES = {
    "mechanics": "mechanics_requirements", "content": "content_realization",
    "playability": "causal_demonstration", "design": "authored_design",
    "scaffold": "scaffold_completion", "vlm": "visual_experience",
}
PORT = ("mechanics", "playability", "structure", "visual", "stability")
REPAIR = {"restoration": "repair_credit", "retained_routes": "regression_factor",
          "preservation_contracts": "regression_mean", "validity_gates": "gates"}
COMPONENTS = {"brief": ("mechanics", "content", "playability", "design", "vlm"),
              "gdd": ("mechanics", "content", "playability", "vlm"),
              "skeleton": ("mechanics", "content", "playability", "scaffold", "vlm"),
              "bugfix": tuple(REPAIR), "port": PORT}
COUNTS_FIELDS = ("target_assertions_restored", "target_assertions_total",
                 "target_routes_restored", "target_routes_total", "preserved_passing", "preserved_total")
USAGE_FIELDS = ("budget_s", "wall_s", "turns", "cost_usd", "tokens_in", "tokens_out")
SEGMENT_PROTOCOL = ("benchmark", "release", "mode", "model", "provider", "base_url", "auth", "dry_run",
                    "visual_judge", "brief_design", "evaluator_git_sha", "task_data_revision",
                    "runtime_profile", "harness", "official_harness")


def load(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def published_tasks(repo):
    data = load(repo / "data/task-data.json")
    games = [row["id"] for row in load(repo / "catalog.json")]
    if data.get("revision") != REVISION or set(games) != set(data["games"]):
        raise ValueError("SWE-Game catalog or data revision differs from the pinned release")
    tasks = {mode: [(game, case) for game in games for case in
                    (data["games"][game]["cases"] if mode == "bugfix" else [None])]
             for mode in COUNTS}
    if any(len(rows) != COUNTS[mode] or len(set(rows)) != len(rows) for mode, rows in tasks.items()):
        raise ValueError("The published task list no longer matches the pinned release")
    return tasks


def select_tasks(repo, game, mode, case):
    selected = [(g, c) for g, c in published_tasks(repo)[mode]
                if game in (g, "all") and (case is None or c == case)]
    if not selected:
        raise ValueError(f"No published tasks for {mode}/{game}/{case or ''}")
    return selected


def write_json(path, value):
    pending = path.with_suffix(path.suffix + ".tmp")
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pending.replace(path)


def usage_for(cell):
    usage = load(cell / "agent/usage.json")
    request = load(cell / "agent/request.json")
    state = load(cell / "state.json")
    totals = usage.get("totals") or {}
    turns = usage.get("per_turn")
    tokens_in = totals.get("input_tokens")
    cache_read = totals.get("cache_read_input_tokens")
    cache_write = totals.get("cache_creation_input_tokens")
    # Claude's input_tokens excludes cache reads and writes. For other backends
    # keep the official counters until their usage schema defines the total.
    paper_tokens_in = None
    if usage.get("backend") == "claude" and isinstance(tokens_in, int):
        paper_tokens_in = tokens_in + (cache_read or 0) + (cache_write or 0)
    events = cell / "agent/events.jsonl"
    tool_calls = None
    if events.is_file():
        with events.open(encoding="utf-8") as handle:
            try:
                tool_calls = sum(json.loads(line).get("kind") == "tool_call" for line in handle if line.strip())
            except json.JSONDecodeError:
                # A live process can leave a partially written final event.
                pass
    cost = usage.get("cost")
    if isinstance(cost, dict):
        cost = next((cost[k] for k in ("usd", "cost_usd", "total_usd", "total")
                     if isinstance(cost.get(k), (int, float))), None)
    return {"budget_s": request.get("timeout_s"), "wall_s": (state.get("durations_s") or {}).get("agent"),
            "turns": len(turns) if isinstance(turns, list) else None,
            "cost_usd": cost if isinstance(cost, (int, float)) else None,
            "tokens_in": tokens_in, "tokens_out": totals.get("output_tokens"),
            "cache_read_input_tokens": cache_read, "cache_creation_input_tokens": cache_write,
            "paper_tokens_in": paper_tokens_in, "tool_calls": tool_calls}


def metric_row(card, mode):
    weighted = card.get("weighted_total") or {}
    strict = card.get("strict") or {}
    row = {"official_report_total_100": weighted.get("score"),
           "score_status": weighted.get("status"), "score_scope": card.get("score_scope"),
           "registry_version": card.get("registry_version"), "ranking_eligible": card.get("ranking_eligible"),
           "ranking_note": card.get("ranking_note"),
           "resolved": card.get("resolved", strict.get("resolved")),
           "strict_status": strict.get("status"), "failed_required_items": strict.get("failed_required_items"),
           "not_measured_required_items": strict.get("not_measured_required_items"),
           "measured_weight_share": card.get("measured_weight_share"),
           "headline_ceiling": weighted.get("headline_ceiling"),
           "unmeasured": weighted.get("unmeasured"), "visual_protocol": card.get("visual_protocol"),
           "evaluation_status": card.get("evaluation_status"),
           "candidate_failures": card.get("candidate_failures"),
           "evaluator_failures": card.get("evaluator_failures")}
    for category in card.get("categories") or []:
        for criterion in category.get("criteria") or []:
            for source in criterion.get("sources") or []:
                if source.get("kind") == "ocard":
                    row[source["id"]] = source.get("point")
    if mode in CONSTRUCTION:
        objective = card.get("objective_total") or {}
        visual = card.get("visual_total") or {}
        categories = {category["id"]: category for category in card.get("categories") or []}
        row.update(objective_points_85=objective.get("score"), objective_status=objective.get("status"),
                   vlm_points_15=visual.get("score"), assessment_status=card.get("assessment_status"),
                   brief_design=card.get("brief_design"))
        for key in COMPONENTS[mode]:
            category = categories.get(CATEGORIES[key]) or {}
            row[key] = (category.get("score") or {}).get("score")
            row[f"{key}_weight"] = category.get("weight_in_total")
    elif mode == "bugfix":
        product = weighted.get("composition") or {}
        detail = product.get("repair_detail")
        row.update({key: product.get(field) for key, field in REPAIR.items()})
        if isinstance(detail, dict):
            row.update({key: detail.get(key) for key in COUNTS_FIELDS})
        row.update(repair_formula=product.get("formula"), failed_gates=product.get("failed_gates"),
                   edit_radius=product.get("edit_radius"))
    else:
        evidence = card.get("evidence_score") or {}
        row.update(environment_class=evidence.get("environment_class"),
                   paper_compatible=card.get("paper_compatible"), official_total=card.get("official_total"),
                   runtime_verified=evidence.get("runtime_verified"), score_mode=card.get("score_mode"))
        for key in PORT:
            component = (card.get("components") or {}).get(key) or {}
            row[key], row[f"{key}_weight"] = component.get("score"), component.get("weight")
    return row


def case_row(run, receipt, game, case, native_summary):
    mode, model = receipt["mode"], receipt["model"]
    harness = receipt.get("official_harness", "claude")
    name = "__".join([game, mode, harness, model.replace("/", "_"), *([case] if case else [])])
    cell = run / "cells" / name
    manifest = load(cell / "package/manifest.json")
    base_path, visual_path = cell / "evaluation/report.json", cell / "evaluation-visual/report.json"
    report, visual = load(base_path), load(visual_path)
    state = load(cell / "state.json")
    mode5_state = load(cell / "mode5-state.json")
    for saved in (manifest, report, visual):
        if saved and (saved.get("game_id"), saved.get("mode")) != (game, mode):
            raise ValueError(f"Game or mode mismatch in {cell}")
    if manifest and case and manifest.get("case_id") != case:
        raise ValueError(f"Bug Repair case mismatch in {cell}")
    base_card, visual_card = report.get("scorecard") or {}, visual.get("scorecard") or {}
    if visual and (mode not in CONSTRUCTION or not base_card or not visual.get("visual_rescore")
                   or visual_card.get("registry_version") != base_card.get("registry_version")):
        raise ValueError(f"Visual report does not match the objective registry in {cell}")
    row = {"run_id": run.name, "game": game, "mode": mode, "case_id": case,
           "model": model, "harness": harness, "provider": receipt.get("provider"),
           "api_base": receipt.get("base_url"), "dry_run": receipt.get("dry_run"),
           "evaluator_git_sha": EVALUATOR, "task_data_revision": REVISION,
           "brief_design_requested": receipt.get("brief_design"),
           "package_ready": bool(manifest), "submission_present": (cell / "submission").is_dir(),
           "agent_usage_present": (cell / "agent/usage.json").is_file(),
           "worker_status": state.get("status") or mode5_state.get("phase"),
           "worker_detail": state.get("detail") or mode5_state.get("failure"),
           "cell": name, "objective_report": str(base_path) if report else None,
           "visual_report": str(visual_path) if visual else None,
           "agent_usage": str(cell / "agent/usage.json") if (cell / "agent/usage.json").is_file() else None}
    row.update(usage_for(cell))
    native = native_summary.get((game, case)) or {}
    row.update({key: native[key] for key in USAGE_FIELDS if native.get(key) is not None})
    card = visual_card or base_card
    row.update(metric_row(card, mode))
    if mode == "bugfix":
        protocol = load(cell / "matrix/summary.json").get("protocol") or {}
        row["formal_eligible"] = protocol.get("formal_eligible")
        row["benchmark_worktree_clean"] = protocol.get("benchmark_worktree_clean")
    if card and row["resolved"] is None:
        row["resolved"] = (visual or report).get("resolved")
    total = row["official_report_total_100"]
    if row["worker_status"] == "package_blocked":
        status = "package_blocked"
    elif card and (row["registry_version"] != REGISTRIES[mode]
                   or (mode == "brief" and row.get("brief_design") is not True)):
        status = "scoring_protocol_mismatch"
    elif card and total is not None and not card.get("evaluation_incomplete") and (
        mode != "port" or card.get("ranking_eligible") is True
    ):
        status = "scored"
    elif card and row.get("assessment_status") == "objective_only":
        status = "waiting_visual"
    elif card:
        status = "evaluation_incomplete"
    elif report:
        status = "missing_scorecard"
    elif row["submission_present"]:
        status = "missing_evaluation"
    elif manifest:
        status = "package_only" if receipt.get("dry_run") else "missing_submission"
    else:
        status = "not_staged"
    row.update(status=status, total=total if status == "scored" else None)
    return row


def aggregate(rows, mode):
    scores = [row for row in rows if row["status"] == "scored"]
    ranked = [row["total"] for row in scores if row["resolved"] is True and row["ranking_eligible"] is True]
    registries = sorted({row["registry_version"] for row in scores if row["registry_version"]})
    fields = [*COMPONENTS[mode], "total"]
    designs = {row.get("brief_design") for row in scores}
    compatible = len(registries) == 1 and len(designs) <= 1
    complete = len(scores) == len(rows) and compatible
    resource_fields = ("paper_tokens_in", "tokens_out", "tool_calls", "wall_s", "cost_usd")
    resources = {key: [row[key] for row in rows if row.get(key) is not None] for key in resource_fields}
    return {"mode": mode, "planned": len(rows), "published_mode_size": COUNTS[mode],
            "packages_ready": sum(row["package_ready"] for row in rows),
            "submissions_present": sum(row["submission_present"] for row in rows),
            "objective_reports": sum(bool(row["objective_report"]) for row in rows),
            "scored": len(scores), "complete_selected_set": complete,
            "complete_public_mode": complete and len(rows) == COUNTS[mode],
            "registries": registries, "statuses": dict(Counter(row["status"] for row in rows)),
            "strict_resolved": sum(row["resolved"] is True for row in scores),
            "ranked_cases": len(ranked),
            "ranked_total_mean": mean(ranked) if ranked and compatible and mode != "port" else None,
            "covered_total_mean": mean(row["total"] for row in scores) if scores and compatible else None,
            "resources": {key: {"observed": len(values), "mean": mean(values) if values else None}
                          for key, values in resources.items()},
            "selected_set_means": {key: mean(row[key] for row in scores)
                                   if complete and all(row.get(key) is not None for row in scores) else None
                                   for key in fields}}


def collect(run, repo=REPO, segments=()):
    receipt = load(run / "experiment.json")
    if receipt.get("benchmark") != "swe-game" or Path(receipt.get("release", "")) != repo:
        raise ValueError("Select a run from the pinned full SWE-Game release")
    native_run = load(run / "run.json")
    if native_run.get("evaluator_git_sha", EVALUATOR) != EVALUATOR:
        raise ValueError("Run used a different SWE-Game evaluator commit")
    mode = receipt["mode"]
    tasks = select_tasks(repo, receipt["game"], mode, receipt.get("case_id"))
    native = {(row.get("game"), row.get("case_id") or None): row
              for row in load(run / "summary.json").get("rows", [])}
    by_task = {(game, case): case_row(run, receipt, game, case, native) for game, case in tasks}
    path = run / "analysis"
    segment_index = path / "segment-runs.json"
    prior_segments = (Path(item) for item in load(segment_index).get("runs", ()))
    included_segments = tuple(dict.fromkeys((*prior_segments, *segments)))
    additional_tasks = set()
    for segment in included_segments:
        segment_receipt = load(segment / "experiment.json")
        segment_native_run = load(segment / "run.json")
        if (any(segment_receipt.get(key) != receipt.get(key) for key in SEGMENT_PROTOCOL)
                or segment_native_run.get("evaluator_git_sha", EVALUATOR) != EVALUATOR):
            raise ValueError(f"SWE-Game segment used a different experiment configuration: {segment}")
        task = (segment_receipt.get("game"), segment_receipt.get("case_id"))
        if task not in by_task:
            raise ValueError(f"SWE-Game segment does not identify one case in the cohort: {segment}")
        previous = by_task[task]
        if previous["submission_present"] or previous["objective_report"] or task in additional_tasks:
            raise ValueError(f"SWE-Game case has multiple attempts in the same cohort: {task}")
        segment_native = load(segment / "summary.json").get("rows", [])
        segment_summaries = {(row.get("game"), row.get("case_id") or None): row for row in segment_native}
        by_task[task] = case_row(segment, segment_receipt, *task, segment_summaries)
        additional_tasks.add(task)
    rows = list(by_task.values())
    summary = aggregate(rows, mode)
    if mode == "bugfix":
        formal_scored = sum(row["status"] == "scored" and row["formal_eligible"] is True for row in rows)
        summary["formal_scored"] = formal_scored
        summary["runtime_profile"] = receipt.get("runtime_profile")
        summary["complete_public_mode"] = (summary["complete_public_mode"]
                                           and formal_scored == len(rows)
                                           and receipt.get("runtime_profile") == "SWE-Game-Ubuntu-24.04")
    summary.update(run_id=run.name, model=receipt["model"], provider=receipt.get("provider"),
                   dry_run=receipt.get("dry_run"), brief_design=receipt.get("brief_design"),
                   visual_judge=load(run / "visual-judge.json") or None,
                   evaluator_git_sha=EVALUATOR, task_data_revision=REVISION,
                   official_run_status=native_run.get("execution_status"),
                   paused=receipt.get("exit_code") == 130,
                   runner_exit_code=receipt.get("exit_code"),
                   runner_log=str(run / "runner.log") if (run / "runner.log").is_file() else None)
    path.mkdir(exist_ok=True)
    if segments:
        write_json(segment_index, {"runs": [str(segment) for segment in included_segments]})
    write_json(path / "cases.json", rows)
    write_json(path / "coverage.json", summary)
    fields = list(dict.fromkeys(key for row in rows for key in row))
    pending = path / "cases.csv.tmp"
    with pending.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list, bool))
                             else value for key, value in row.items()})
    pending.replace(path / "cases.csv")
    print(f"SWE-Game {mode}: {summary['packages_ready']}/{summary['planned']} packages, "
          f"{summary['scored']}/{summary['planned']} scored. {path}", flush=True)
    return summary


def update_workbook(run):
    dependencies = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node"
    node = dependencies / "bin/node.exe"
    book = REPO.parents[1] / "out/分基准工作簿/SWE-Game-试跑与统计.xlsx"
    updater = Path(__file__).with_name("update_swe_workbook.mjs")
    if node.is_file() and book.is_file():
        env = {**os.environ, "NODE_PATH": str(dependencies / "node_modules")}
        try:
            subprocess.run([str(node), str(updater), str(book), str(run / "analysis/coverage.json")],
                           env=env, check=True)
            return True
        except (OSError, subprocess.CalledProcessError):
            pass
    print("Workbook update pending; scores are saved. See the manual update command in the SWE-Game guide.",
          file=sys.stderr)
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--include-run", type=Path, action="append", default=[],
                        help="Include a matching single-case run in this cohort")
    parser.add_argument("--workbook", action="store_true", help="Refresh the existing Excel workbook after export")
    args = parser.parse_args()
    try:
        run = args.run.resolve()
        summary = collect(run, segments=[path.resolve() for path in args.include_run])
        if args.workbook:
            if summary["dry_run"]:
                parser.error("Only live runs can be entered in the score workbook")
            if not update_workbook(run):
                parser.exit(1)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(2, f"SWE-Game results: {error}\n")


if __name__ == "__main__":
    main()
