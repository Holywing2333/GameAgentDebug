"""Route repair subgoals using observations on saved candidates."""

from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

from . import evidence
from .workspace import WriteJournal


@dataclass(frozen=True)
class Route:
    name: str
    focus: tuple[int, ...] = ()
    restore: bool = False
    defer_review: bool = False


def route_by_evidence(previous, current):
    """Choose the next subgoal from matching frozen check slots."""
    lost = tuple(i for i, (a, b) in enumerate(zip(previous, current, strict=True))
                 if a["matched"] is True and b["matched"] is False)
    if lost:
        return Route("restore_passing_checks", lost, restore=True, defer_review=True)
    failed = tuple(i for i, row in enumerate(current) if row["matched"] is False)
    if failed:
        targets = tuple(i for i in failed if current[i]["check"]["purpose"] == "target")
        return Route("repair_target" if targets else "repair_regression", targets or failed, defer_review=True)
    missing = tuple(i for i, row in enumerate(current) if row["matched"] is None)
    if missing or not current:
        return Route("inspect_unmeasured_checks", missing)
    return Route("review_candidate")


@dataclass(frozen=True)
class ReflectionPolicy:
    """Choose a route from (previous_checks, current_checks), or use the linear loop."""

    choose: Callable[..., Route] | None = None
    share_observations: bool = False
    restore_passing: bool = False
    independent_reproduction: bool = False
    retain_measured_candidate: bool = False
    input_reproduction: bool = False
    compare_unbound_inputs: bool = False
    audit_progression: bool = False
    protect_local_trials: bool = False


POLICIES = {
    "linear": ReflectionPolicy(),
    "evidence": ReflectionPolicy(route_by_evidence, share_observations=True, restore_passing=True),
    "replay-review": ReflectionPolicy(route_by_evidence, share_observations=True, restore_passing=True,
                                     independent_reproduction=True, retain_measured_candidate=True),
}
POLICIES["interaction-review"] = replace(POLICIES["replay-review"], input_reproduction=True,
                                         compare_unbound_inputs=True, audit_progression=True,
                                         protect_local_trials=True)


def _attempt_budget(harness, revision):
    remaining = harness.limits.calls - harness.calls
    review = min(max(1, remaining // 5), max(0, remaining - 2)) if harness.review else 0
    repair = remaining - review
    # Leave a later pass room for an actual edit, a report and an optional review.
    minimum_retry = 2 + int(harness.review)
    if revision < harness.limits.revisions and repair >= 2 + minimum_retry:
        repair -= min(repair - 2, max(minimum_retry, remaining // 3))
    return repair, review


def _can_revise(harness, revision):
    # A useful retry needs room for a tool action, a report and, when enabled, a final review.
    limits = harness.limits
    return (revision < limits.revisions and limits.calls - harness.calls >= (3 if harness.review else 2)
            and (limits.output_tokens is None or harness.output_charged < limits.output_tokens))


def _check_summary(rows, indices):
    return [{"check_index": i, "purpose": rows[i]["check"]["purpose"],
             "matched": rows[i]["matched"], "observation": rows[i]["observation"],
             **({"unmeasured_reason": rows[i]["unmeasured_reason"]} if "unmeasured_reason" in rows[i] else {})}
            for i in indices]


def _role_context(state, focus):
    # Check definitions appear once in diagnosis.checks. Repeating long replay
    # specifications for every result would bloat the repair and review prompts.
    summaries = {
        stage: _check_summary(state[stage], range(len(state[stage]))) for stage in ("before", "after")
    }
    for initial, current in zip(summaries["before"], summaries["after"], strict=True):
        if initial == current:
            current.pop("observation")
            current["same_as_before"] = True
    if state.get("derived_regressions"):
        summaries["derived_regressions"] = _guard_summary(state["derived_regressions"])
    return {**state, **summaries, **focus}


def _guard_summary(rows):
    return [{"select": row["check"]["select"], "expect": row["check"]["expect"],
             "matched": row["matched"], "observation": row["observation"]} for row in rows]


def _handoff(route, after, paths, restored, candidate_revision):
    return {
        "subgoal": route.name,
        "candidate_revision": candidate_revision,
        "attempt_rolled_back": restored,
        "attempt_write_paths": paths,
        "focus": _check_summary(after, route.focus),
        "instruction": (
            "The workspace is back at the preceding candidate. Use the affected readings from the "
            "rejected attempt to select a different, localized repair. The after summaries describe "
            "the restored candidate. Preserve earlier passing checks."
            if restored else
            "These readings are from the saved candidate. Address measured failures and preserve "
            "passing checks. For unavailable measurements, inspect independently before concluding."
        ),
    }


def _changed_inputs(trial, journal):
    """Detect a later edit to a measured caller without locking the whole file."""
    affected = []
    for path, sites in trial.get("source_sites", {}).items():
        try:
            ws = journal.workspace
            lines = [line.strip() for line in ws._text(ws.path(path)).splitlines()]
            if any(lines.count(site) != 1 for site in sites):
                affected.append(path)
        except (OSError, ValueError):
            affected.append(path)
    return affected


def _live_trials(state, journal):
    """Never credit a later edit with an observation from different bytes."""
    live = set()
    for trial in state.get("scene_trials", []) + state.get("component_trials", []):
        if trial["status"] != "retained" or not trial.get("tested_sha256"):
            continue
        path = trial["path"]
        digest = journal._digest(journal.workspace.path(path))
        if digest and digest.hex() == trial["tested_sha256"] and not _changed_inputs(trial, journal):
            live.add(path)
        else:
            trial["status"] = "superseded"
    return live


def _retry_context(attempts):
    """Remember unsuccessful approaches even when the workspace has been restored."""
    history = [{"revision": a["revision"], "parent": a["parent_revision"],
                "paths": a["persisted_write_paths"][:6], "rolled_back": a["rolled_back"],
                "failed": [i for i, v in enumerate(a["check_matches"]) if v is False],
                "unmeasured": [i for i, v in enumerate(a["check_matches"]) if v is None],
                "route": a["route"], "proposal": a["proposal"]} for a in attempts[-3:]]
    return {"prior_attempts": history, "instruction": (
        "Proposals are unverified reports. Compare their outcomes against the live candidate. "
        "For repeated failures, test a different plausible owner or causal mechanism before editing. "
        "Do not repeat a rolled-back edit without new discriminating evidence. Preserve passing behaviors.")}


def _trial_candidate(audit, state, journal, *, can_continue=False):
    # Snapshot a partial batch only if the normal repair turn can still run.
    # A missing decision elsewhere should not invalidate two observed assets.
    leads = [lead["path"] for group in audit.get("scene_contrasts", {}).values()
             for lead in group.get("leads", [])]
    if not journal.can_restore:
        return None
    components = state.get("component_trials", [])
    if components:
        # Keep the measured revision available before the next general repair.
        # Earlier edits to the same script may have been superseded already.
        leads.extend(row["script"] for row in state["diagnosis"].get("startup_comparisons", []))
        for key in ("reader_consistency", "spatial_consistency"):
            if reader := state["diagnosis"].get(key):
                leads.append(reader["script"])
        leads = sorted(set(leads))
    if len(leads) < 2 or len(set(leads)) != len(leads):
        return None
    live = _live_trials(state, journal)
    if not live or not live.issubset(leads) or live != set(journal.changed_paths):
        return None
    pending = (bool(set(leads) - live) or any(row["matched"] is False for row in state["before"])
               or any(row["status"] in {"declined", "rejected", "unconfirmed"} for row in components))
    if pending and not can_continue:
        return None
    return {"summary": "Saved the independently replayed edits together for checks and review.",
            "changed_paths": sorted(live), "pending_repair": pending,
            "unresolved_paths": sorted(set(leads) - live),
            "observed_results": [str(row["local_effect"]) for row in state.get("scene_trials", []) + components
                                 if row["status"] == "retained"],
            "outstanding_limitations": ["Local effects do not establish end-to-end progression."]}


def repair(harness, state):
    """Run a bounded sequence of guarded repair attempts and retain the selected candidate."""
    policy = harness.reflection_policy
    specs = state["diagnosis"]["checks"]
    state["after"] = state["before"]
    selected = None  # The original visible project until a repair candidate is retained.
    focus = {}
    attempts = []
    supported = set()
    guided = getattr(harness, "guided_repair", False)
    for revision in range(harness.limits.revisions + 1):
        harness.log("attempt_start", revision=revision, parent_revision=selected)
        harness.verification_pending = True
        previous, parent = state["after"], selected
        previous_guards = harness.guards.copy()
        previous_guard_results = harness.guard_results
        allowance, reserve = _attempt_budget(harness, revision)
        guard_available = ("verify_owner_edit" in harness.modules.tools
                           and "verify_owner_edit" not in harness.modules.disabled)
        setup = getattr(harness, "startup_request", None) if guided and policy.audit_progression else None
        if not setup and guided and policy.audit_progression:
            setup = getattr(harness, "reader_request", None) or getattr(harness, "spatial_request", None)
        protect = policy.restore_passing and (guard_available or setup is not None or bool(previous_guards) or bool(supported)
                                             or any(row["matched"] is True for row in previous))
        graph = harness.graph
        checkpoint = graph.checkpoint() if graph is not None else None
        rejected_evidence = None
        storage = TemporaryDirectory(dir=harness.run, prefix="rollback-") if protect else nullcontext(None)
        with storage as folder:
            journal = WriteJournal(harness.workspace, Path(folder) if folder else None)
            harness.write_journal = journal
            try:
                audit = state["diagnosis"].get("progression_audit", {})
                initial_call = harness.calls
                if revision == 0 and policy.audit_progression and journal.can_restore:
                    for tool, contrast in audit.get("scene_contrasts", {}).items():
                        adapter = harness.interactions.get(tool)
                        slots = allowance - (harness.calls - initial_call) - 2
                        if adapter and adapter.trial_contrasts and slots > 0:
                            trials = adapter.trial_contrasts(harness, contrast, slots)
                            if trials:
                                state.setdefault("scene_trials", []).extend(trials)
                    if setup:
                        adapter = harness.interactions.get(setup["tool"])
                        slots = allowance - (harness.calls - initial_call) - 2
                        if adapter and adapter.trial_components and slots > 0:
                            trials = adapter.trial_components(harness, state["diagnosis"], slots)
                            if trials:
                                state["component_trials"] = trials
                remaining = allowance - (harness.calls - initial_call)
                batch = (_trial_candidate(audit, state, journal, can_continue=_can_revise(harness, revision))
                         if revision == 0 and policy.protect_local_trials and harness.review else None)
                context = _role_context(state, focus)
                if guided and harness.repair_failures:
                    context["prior_tool_failures"] = list(harness.repair_failures)
                if attempts and guided:
                    context["retry_guidance"] = _retry_context(attempts)
                    if supported and all(row["matched"] is True for row in previous):
                        context["protected_paths"] = sorted(supported)
                        context["retry_guidance"]["instruction"] += (
                            " All frozen checks already pass. Rewriting protected_paths cannot improve "
                            "a frozen check and will cause rollback. Investigate independent failures elsewhere.")
                patch = batch or harness.stage("repair", context, remaining, allow_incomplete=True)
            finally:
                harness.write_journal = None
            after = harness.check(specs)
            harness.verification_pending = False
            guard_results = harness.guard_results
            guard_failures = [row for row in guard_results if row["matched"] is False]
            changed = journal.changed_paths
            invalidated = {path for group in ("scene_trials", "component_trials")
                           for trial in state.get(group, [])
                           if trial["status"] == "retained" and trial["path"] in supported
                           for path in _changed_inputs(trial, journal) if path in changed}
            harness.log("candidate_checks", revision=revision, checks=after)
            route = policy.choose(previous, after) if policy.choose else Route("review_candidate")
            if (guided and route.name == "repair_regression" and route.focus
                    and set(route.focus) <= set(state["diagnosis"].get("unconfirmed_guards", ()))):
                # Preserve the failed checks, but ask for independent evidence before
                # spending the next revision on an invariant that never held.
                route = Route("inspect_baseline_mismatch", route.focus)
            missing = ()
            if policy.retain_measured_candidate and parent is not None:
                missing = tuple(i for i, (old, new) in enumerate(zip(previous, after, strict=True))
                                if old["matched"] is True and new["matched"] is None)
            if guard_failures and policy.restore_passing:
                route = Route("restore_affected_instances", restore=True, defer_review=True)
            elif missing and not route.restore:
                route = Route("retain_measured_candidate", missing, restore=True, defer_review=True)
            elif batch and batch["pending_repair"] and not route.restore:
                route = Route("complete_partial_repair", route.focus, defer_review=True)
            elif (not route.restore and journal.can_restore and (supported.intersection(changed) or invalidated)
                  and not any(a["matched"] is not True and b["matched"] is True
                              for a, b in zip(previous, after, strict=True))):
                # Compare whole transactions. A hybrid of the two revisions has
                # never been checked. A tied review alone cannot displace a trial.
                route = Route("retain_replayed_edits", restore=True, defer_review=True)
            elif not changed and selected is None:
                route = Route("persist_repair")
            elif policy.choose and route.name == "review_candidate":
                proof = evidence.verification([*after, *guard_results], before=state["before"])
                route = Route("review_verified_candidate" if proof["status"] == "checks_passed"
                              else "inspect_unverified_candidate")
            restored = bool(route.restore and journal.can_restore and changed)
            tested_version = graph.revision if graph is not None else None
            changes = graph.changes(checkpoint, route.focus) if graph is not None else []
            if restored:
                if checkpoint is not None:
                    rejected_evidence = graph.focus(route.focus, historical=True)
                journal.restore()
                if revision == 0:
                    for key in ("scene_trials", "component_trials"):
                        for trial in state.get(key, []):
                            if trial["status"] == "retained":
                                trial["status"] = "rolled_back"
                if checkpoint is not None:
                    graph.restore(checkpoint)
                harness.guards = previous_guards
                harness.guard_results = previous_guard_results
                harness.reflection_usage["rollbacks"] += 1
            if policy.protect_local_trials:
                supported = _live_trials(state, journal)

        if not restored and changed:
            selected = revision
            state.pop("exploratory_comparison", None)
            if policy.compare_unbound_inputs:
                comparison = harness.compare_unbound_inputs(state["diagnosis"])
                if comparison is not None:
                    state["exploratory_comparison"] = {**comparison, "candidate_revision": selected}
            state.pop("startup_review", None)
            if guided and getattr(harness, "startup_request", None):
                if observed := harness.recheck_startup():
                    state["startup_review"] = {**observed, "candidate_revision": selected}
        if not restored:
            state["after"] = after
            if changed or selected is None:
                state["repair"] = patch if patch is not None else {"status": "stage_incomplete"}
                state.pop("review", None)
            if guard_results:
                state["derived_regressions"] = guard_results
            else:
                state.pop("derived_regressions", None)

        # Give the next role the observed failure and concrete write set, while
        # the ordinary handoff describes the candidate currently on disk.
        focus = {"reflection_subgoal": _handoff(route, after, changed, restored, selected)}
        if route.name == "complete_partial_repair":
            focus["reflection_subgoal"]["instruction"] = (
                "Inspect unresolved paths and measured failures. Do not change unrelated properties of "
                "already replayed assets without a discriminating check. Abstain if no further edit is justified.")
        if route.name == "inspect_baseline_mismatch":
            focus["reflection_subgoal"]["instruction"] = (
                "These model-proposed guards did not pass on the untouched project. Check the original "
                "readings against the requested behavior. Do not edit to fit an ungrounded expectation.")
        if route.name == "persist_repair":
            focus["reflection_subgoal"]["instruction"] = (
                "The workspace still has its initial gameplay files. Use the strongest measured cause to make "
                "one small persistent repair, then read it back. Report any unresolved blocker precisely."
            )
        if rejected_evidence is not None:
            focus["reflection_subgoal"]["rejected_evidence"] = rejected_evidence
        if changes:
            focus["reflection_subgoal"]["measured_changes"] = changes
        if guard_failures:
            focus["reflection_subgoal"]["failed_peer_checks"] = _guard_summary(guard_failures)
        deferred = bool(harness.review and route.defer_review and _can_revise(harness, revision))
        attempt = {"revision": revision, "parent_revision": parent, "retained_revision": selected,
                   "route": route.name, "focus_check_indices": route.focus, "write_paths": journal.paths,
                   "persisted_write_paths": changed, "repair_allowance": allowance, "review_allowance": reserve,
                   "check_matches": [row["matched"] for row in after], "rolled_back": restored,
                   "rollback_available": journal.can_restore, "review_deferred": deferred}
        if graph is not None:
            attempt.update(tested_evidence_revision=tested_version, retained_evidence_revision=graph.revision,
                           measured_changes=changes)
        if batch or supported:
            attempt.update(trial_batch=bool(batch), replayed_paths=sorted(supported))
        if invalidated:
            attempt["changed_trial_inputs"] = sorted(invalidated)
        if guard_results:
            attempt["derived_regressions"] = _guard_summary(guard_results)
        if guided:
            attempt["proposal"] = str((patch or {}).get("summary", ""))[:260]
        attempts.append(attempt)
        harness.log("reflection_decision", **attempt)
        issues = (restored or selected is None or patch is None or bool(guard_failures)
                  or route.name == "complete_partial_repair"
                  or any(row["matched"] is False for row in after))
        if harness.interactions:
            issues |= any(row["matched"] is None and row["check"]["purpose"] == "target" for row in after)
        if deferred:
            harness.reflection_usage["deferred_reviews"] += 1
        elif reserve:
            context = _role_context(state, focus)
            if guided and harness.repair_failures:
                context["prior_tool_failures"] = list(harness.repair_failures)
            feedback = harness.stage("review", context, reserve, allow_incomplete=True)
            state["review"] = feedback if feedback is not None else {"status": "stage_incomplete"}
            issues |= feedback is None or bool(feedback["revise"])
            if feedback and feedback["revise"] and route.name != "persist_repair":
                focus["reflection_subgoal"]["subgoal"] = "address_review_findings"
        if not issues or not _can_revise(harness, revision):
            break
        reserve = harness.verification_reserve() if guided else 0
        if reserve and harness.limits.native_calls - harness.native_calls < reserve:
            harness.log("retry_deferred", reserve=reserve, reason="insufficient native calls to verify another revision")
            break

    state["reflection"] = {"selected_revision": selected, "attempts": attempts}
    return state
