"""Plan or audit a matched exploration ablation locally. Never starts a solver."""

from collections import Counter
import argparse
import json
from pathlib import Path

from gameplay_agent.exploration import COMPONENTS

PAIRED_FIELDS = ("version", "agent_files", "plugins", "benchmark", "task", "visible_input", "prompt_sha256",
                 "engine", "provider", "model", "base_url", "api_format", "api_options", "limits",
                 "single", "review", "guided_repair", "reflection_policy", "probe_policy",
                 "graph_excluded_sources", "evidence_graph", "ownership", "disabled_tools", "tools",
                 "developer_checks", "godot_sha256", "godot_image", "component_trial_adapters",
                 "scene_trials", "scene_contrast_adapters", "practice_inputs")


def matrix():
    """Arguments to append to one frozen guided interaction command."""
    return {"full": [], **{"without_" + name: ["--without-exploration", name] for name in (*COMPONENTS, "all")}}


def _read(run, name):
    return json.loads((run / name).read_text(encoding="utf-8-sig"))


def metrics(run, receipt):
    enabled = set(receipt["exploration"]["enabled"])
    usage = _read(run, "usage.json")
    report = _read(run, "exploration.json") if enabled else {}
    counts = usage.get("exploration", {})
    if set(counts.get("enabled", [])) != enabled or counts != report.get("usage", {}):
        raise ValueError("Inconsistent active components")
    data = report.get("pre_edit", {})
    if (("edges" in data) != ("memory" in enabled)
            or ("predictions" in data) != ("prediction" in enabled)):
        raise ValueError("Unexpected transition records")
    events = [json.loads(line) for line in (run / "events.jsonl").read_bytes().splitlines() if line.strip()]
    visits = [e for e in events if e["kind"] == "route_observed"]
    launches = list(report.get("other_launches", []))
    if report.get("autonomous"):
        launches.append(report["autonomous"])
    plans = [p for local in launches for p in local["plans"]]
    issued = [e for e in events if e["kind"] == "autonomous_plan"]
    bindings = [e for e in events if e["kind"] == "goal_binding"]
    drafts = [e for e in events if e["kind"] == "goal_review"]
    episodes = [e for e in events if e["kind"] == "campaign_observed"]
    if episodes and not {"campaign", "planner", "controller", "strategist", "continuity"} <= enabled:
        raise ValueError("Unexpected player episode")
    if (drafts and "goal_recovery" not in enabled
            or any(p.get("milestones") for p in plans) and "milestones" not in enabled
            or any(p.get("timing") for p in plans) and "duration" not in enabled
            or any(p.get("documented_sequence") for p in plans) and "sequences" not in enabled):
        raise ValueError("Planning trace disagrees with the enabled components")
    scopes = [e for e in events if e["kind"] in ("survey_scope", "linked_scene_scope")]
    if (bindings and not {"goal_binding", "autonomy"} <= enabled or scopes and "scene_scope" not in enabled):
        raise ValueError("Goal or scene selection occurred with its component disabled")
    guards = sum(len(local["dynamics"].get("prerequisites", {})) for local in launches)
    links = sum(len(local["links"].get("observations", [])) for local in launches)
    if (len(issued) != len(plans) or len(plans) != counts.get("autonomous", {}).get("attempts", 0)
            or Counter(tuple(p["actions"]) for p in plans) != Counter(tuple(e["actions"]) for e in issued)
            or launches and "autonomy" not in enabled
            or any(local["graph"]["edges"] for local in launches) and "memory" not in enabled
            or any(p["confirmed_prefix"] for p in plans) and not {"memory", "planner"} <= enabled
            or any("alternatives" in p for p in plans) and not {"controller", "skills", "planner"} <= enabled
            or any(p["provenance"] for p in plans) and "search" not in enabled
            or guards and "effects" not in enabled
            or any(p["subgoals"] for p in plans) and "inverse" not in enabled
            or any(p.get("stage_gates") for p in plans) and "continuity" not in enabled
            or any("forecast" in p for p in plans) and "prediction" not in enabled
            or links and "grounding" not in enabled):
        raise ValueError("Autonomous play disagrees with the execution trace or component switches")
    diagnostics = [v for v in visits if v.get("diagnostic")]
    semantic = [e for e in events if e["kind"] == "semantic_review"]
    transfers = sum(e["kind"] == "exploration_handoff" for e in events)
    forecasts = [f for group in data.get("predictions", []) for f in group["forecasts"]]
    # The same input specification is counted once per actual engine invocation.
    native = sum(e["kind"] == "tool_call" and bool(e.get("native_call")) for e in events)
    calls = sum(e["kind"] == "model_request" for e in events)
    if native != usage["native_calls"] or calls != usage["calls"]:
        raise ValueError("Usage does not match recorded calls")
    if (counts.get("route_observations", 0) != len(visits)
            or len(diagnostics) > 1 or diagnostics and not {"planner", "controller"} <= enabled
            or counts.get("semantic_reviews", 0) != len(semantic)
            or "handoff" not in enabled and transfers
            or "controller" not in enabled and counts.get("local_retries")
            or not {"memory", "planner"} <= enabled and any(v["prefix_event"] is not None for v in visits)):
        raise ValueError("Observed behavior does not match the ablation")
    return dict(calls=calls, native_calls=native, tokens=usage["totals"],
                simulation=usage.get("measured_simulation"), observed_routes=len(visits),
                local_retries=counts.get("local_retries", 0),
                reused_prefixes=sum(v["prefix_event"] is not None for v in visits),
                diagnostic_approaches=len(diagnostics),
                autonomous_attempts=len(plans), autonomous_steps=counts.get("autonomous", {}).get("confirmed_steps", 0),
                targeted_plans=sum(bool(e.get("target")) for e in issued),
                campaign_changes=sum(e["changed"] for e in episodes),
                campaign_goals=len(episodes),
                campaign_frames=sum(e["result"]["frames"] for e in events if e["kind"] == "campaign_baseline"),
                campaign_same_inputs=sum(e["same_inputs"] for e in events if e["kind"] == "campaign_pair"),
                practice_segments=sum(e["segments"] for e in events if e["kind"] == "campaign_practice"),
                strategy_accepted=sum(e["proposed"] - len(e["declined"]) for e in drafts
                                      if e.get("stage") == "strategy"),
                role_goals_proposed=sum(e["proposed"] for e in drafts),
                role_goals_retained=sum(len(e["retained"]) for e in
                                        {d.get("stage_id"): d for d in drafts}.values()),
                milestones_proposed=sum(len(p.get("milestones", ())) for p in plans),
                milestones_dispatched=counts.get("autonomous", {}).get("milestones_dispatched", 0),
                milestones_measured=sum(len(p.get("milestone_hits", ())) for p in plans),
                measured_goal_depth=sum(local["mission"]["reached"] for local in launches),
                unbound_pairs_reserved=sum(e["kind"] == "input_pair_reserved" for e in events),
                identical_unbound_pairs=sum(e["kind"] == "exploratory_input_comparison"
                                             and e.get("action_stream") == "identical" for e in events),
                goal_bindings=sum(len(e["accepted"]) for e in bindings),
                declined_goals=sum(len(e["declined"]) for e in bindings),
                scene_selections=len(scopes),
                inverse_subgoals=sum(len(e.get("subgoals", ())) for e in issued),
                inverse_matches=counts.get("autonomous", {}).get("inverse_matches", 0),
                inverse_choices=counts.get("autonomous", {}).get("inverse_choices", 0),
                control_contrasts=counts.get("autonomous", {}).get("control_contrasts", 0),
                stage_witnesses=counts.get("autonomous", {}).get("stage_witnesses", 0),
                forecast_misses=counts.get("autonomous", {}).get("forecast_misses", 0),
                method_diagnostics=sum(e.get("kind") == "replay_origin" and e.get("mode") == "method_diagnostic"
                                       for e in events),
                learned_guards=guards, linked_effects=links,
                conditional_probes=sum("alternatives" in p for p in plans),
                stopped_probes=sum("probe_stop" in p for p in plans),
                mixed_trace_plans=sum(p["composed"] for p in plans),
                forecast_plans=sum(p["reason"] == "predicted_path" for p in plans),
                forecast_support=sum(bool(s["support"]) for p in plans for s in p.get("forecast", [])),
                multi_step_plans=sum(len(p["actions"]) > 1 for p in plans),
                proposed_routes_reached=sum(v["first_unmet"] is None and not v.get("diagnostic") for v in visits),
                prior_predictions=sum(f["prior_count"] > 0 for f in forecasts),
                positive_excess=sum(f["excess"] > 0 for f in forecasts),
                handoffs=transfers, semantic_reviews=len(semantic),
                local_verification=receipt.get("verification", {}).get("status"))


def compare(runs):
    """One task and repetition per invocation. A partial block remains visibly partial."""
    results, reference = {}, None
    for run in runs:
        receipt = _read(run, "experiment.json")
        settings = receipt["exploration"]
        excluded = settings["excluded"]
        profile = next((name for name, argv in matrix().items() if argv[1:] == excluded), None)
        if profile is None or profile in results:
            raise ValueError("Use one run for each standard ablation per task and repetition")
        expected = set() if excluded == ["all"] else set(COMPONENTS) - set(excluded)
        if set(settings["enabled"]) != expected or not settings["route_adapters"]:
            raise ValueError("This protocol requires a route-capable guided replay for every arm")
        fields = {k: receipt.get(k) for k in PAIRED_FIELDS}
        fields.update(dry_run=receipt["dry_run"], route_adapters=settings["route_adapters"])
        if reference is None:
            reference = fields
        drift = [k for k in fields if fields[k] != reference[k]]
        if drift:
            raise ValueError("Mismatched paired settings: " + ", ".join(drift))
        results[profile] = {"status": receipt["status"], "enabled": settings["enabled"]}
        if receipt["dry_run"]:
            if receipt["status"] != "prepared" or (run / "events.jsonl").exists():
                raise ValueError("Invalid dry-run receipt")
        else:
            results[profile].update(metrics(run, receipt))
    return {"arms": results, "missing": sorted(set(matrix()) - set(results))}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, nargs="*", help="Matched run folders. Omit for the arm matrix.")
    args = parser.parse_args()
    print(json.dumps(compare(args.runs) if args.runs else matrix(), ensure_ascii=False, indent=2))
