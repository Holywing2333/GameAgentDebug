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


def _trusted(authority, index):
    """An exact structural check can protect a passing connection during editing."""
    return authority is None or authority[index] in ("hard", "behavior", "structure")


def _diagnostic_conflicts(previous, current, authority):
    return tuple(i for i, (a, b) in enumerate(zip(previous, current, strict=True))
                 if not _trusted(authority, i) and a["matched"] is True and b["matched"] is False)


def route_by_evidence(previous, current, authority=None):
    """Only a previously passing, trusted check may veto a candidate."""
    lost = tuple(i for i, (a, b) in enumerate(zip(previous, current, strict=True))
                 if _trusted(authority, i) and a["matched"] is True and b["matched"] is False)
    if lost:
        return Route("restore_passing_checks", lost, restore=True, defer_review=True)
    failed = tuple(i for i, row in enumerate(current) if _trusted(authority, i) and row["matched"] is False)
    conflicts = _diagnostic_conflicts(previous, current, authority)
    if conflicts:
        return Route("inspect_diagnostic_conflict", conflicts + failed)
    if failed:
        targets = tuple(i for i in failed if current[i]["check"]["purpose"] == "target")
        return Route("repair_target" if targets else "repair_regression", targets or failed, defer_review=True)
    missing = tuple(i for i, row in enumerate(current) if _trusted(authority, i) and row["matched"] is None)
    if missing or not current:
        return Route("inspect_unmeasured_checks", missing)
    return Route("review_candidate")


def _outcome(before, after, authority, guards, *, regression, local_effect):
    """Qualify the evidence for one workspace, independently of who edited it."""
    if regression:
        return "regression"
    restored = evidence.restored_targets(before, after)
    if (any(authority is None or authority[i] in ("hard", "behavior") for i in restored)
            and all(row["matched"] is True for i, row in enumerate(after) if _trusted(authority, i))
            and all(row["matched"] is True for row in guards)):
        return "verified"
    if local_effect or restored:
        return "local"
    return "unresolved"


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


POLICIES = {
    "linear": ReflectionPolicy(),
    "evidence": ReflectionPolicy(route_by_evidence, share_observations=True, restore_passing=True),
    "replay-review": ReflectionPolicy(route_by_evidence, share_observations=True, restore_passing=True,
                                     independent_reproduction=True, retain_measured_candidate=True),
}
POLICIES["interaction-review"] = replace(POLICIES["replay-review"], input_reproduction=True,
                                         compare_unbound_inputs=True, audit_progression=True)


def _attempt_budget(harness, revision):
    remaining = harness.limits.calls - harness.calls
    review = min(max(1, remaining // 5), max(0, remaining - 2)) if harness.review else 0
    if getattr(harness, "check_authority", None) is not None:
        # Reserve a read and a verdict. A resolved, low-risk candidate uses neither.
        review = min(review, 2)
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


def may_close_decision(harness):
    """Spend one otherwise stranded retry call, preserving verification and review."""
    review = getattr(harness, "decision_reserve", None)
    limits = harness.limits
    if review is None or limits.calls - harness.calls <= review:
        return False
    if limits.native_calls is not None:
        native_editor = any(tool.native and tool.writable and key not in harness.modules.disabled
                            for key, tool in harness.modules.tools.items())
        if limits.native_calls - harness.native_calls < harness.verification_reserve() + int(native_editor):
            return False
    # Price a full decision reply and keep room for a concise independent review.
    needed = limits.reply_tokens + review * min(512, limits.reply_tokens)
    return limits.output_tokens is None or limits.output_tokens - harness.output_charged >= needed


def review_followup(attempt, comparison, feedback):
    """A paired measurement can warrant more investigation, never a passing verdict."""
    return bool(
        attempt["outcome"] == "unresolved" and attempt["persisted_write_paths"]
        and not attempt["rolled_back"] and not attempt["repeated_candidate"]
        and comparison and comparison.get("candidate_revision") == attempt["revision"]
        and comparison.get("status") == "exploratory"
        and any(row.get("action_stream") == "identical" for row in comparison["observations"])
        and feedback and feedback.get("revise") is True
        and isinstance(feedback.get("summary"), str) and feedback["summary"].strip())


def _check_summary(rows, indices):
    return [{"check_index": i, "purpose": rows[i]["check"]["purpose"],
             "matched": rows[i]["matched"], "observation": rows[i]["observation"],
             **({"semantic": rows[i]["assessment"]["semantic"]}
                if "semantic" in rows[i].get("assessment", {}) else {}),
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
            "the restored candidate. Preserve earlier passing trusted checks."
            if restored else
            "These readings are from the saved candidate. Address measured failures and preserve "
            "passing trusted checks. For unavailable measurements, inspect independently before concluding."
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
    history = [{"revision": a["revision"], "parent": a["parent_revision"], "outcome": a["outcome"],
                "paths": a["persisted_write_paths"][:6], "rolled_back": a["rolled_back"],
                "failed": [i for i, v in enumerate(a["check_matches"]) if v is False],
                "unmeasured": [i for i, v in enumerate(a["check_matches"]) if v is None],
                "route": a["route"], "proposal": a["proposal"]} for a in attempts[-3:]]
    return {"prior_attempts": history, "instruction": (
        "Proposals are unverified reports. Compare their outcomes against the live candidate. "
        "For repeated failures, test a different plausible owner or causal mechanism before editing. "
        "Do not repeat a rolled-back edit without new discriminating evidence. Preserve passing behaviors.")}


def _stage_proposals(harness, state, allowance, setup):
    """Stage local hypotheses, leaving the general solver an edit and a report."""
    audit = state["diagnosis"].get("progression_audit", {})
    end = harness.calls + allowance - 2
    for tool, contrast in audit.get("scene_contrasts", {}).items():
        adapter = harness.interactions.get(tool)
        if adapter and adapter.trial_contrasts and harness.calls < end:
            trials = adapter.trial_contrasts(harness, contrast, end - harness.calls)
            if trials:
                state.setdefault("scene_trials", []).extend(trials)
    if setup:
        adapter = harness.interactions.get(setup["tool"])
        if adapter and adapter.trial_components and harness.calls < end:
            trials = adapter.trial_components(harness, state["diagnosis"], end - harness.calls)
            if trials:
                state["component_trials"] = trials


def repair(harness, state):
    """Run a bounded sequence of guarded repair attempts and retain the selected candidate."""
    policy = harness.reflection_policy
    specs = state["diagnosis"]["checks"]
    state["after"] = state["before"]
    selected = None  # The original visible project until a repair candidate is retained.
    focus = {}
    attempts = []
    followed_review = False
    seen_candidates = set()
    guided = getattr(harness, "guided_repair", False)
    authority = getattr(harness, "check_authority", None)
    adaptive = authority is not None
    outcome = "unresolved"
    if adaptive:
        focus["check_authority"] = authority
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
        protect = policy.restore_passing and (guard_available or setup is not None or bool(previous_guards)
                                             or (policy.compare_unbound_inputs and
                                                 bool(state["diagnosis"].get("reproduction", {}).get("observed_interaction")))
                                             or any(row["matched"] is True for row in previous)
                                             or bool(state["diagnosis"].get("progression_audit", {}).get("scene_contrasts")))
        graph = harness.graph
        checkpoint = graph.checkpoint() if graph is not None else None
        rejected_evidence = None
        storage = TemporaryDirectory(dir=harness.run, prefix="rollback-") if protect else nullcontext(None)
        with storage as folder:
            journal = WriteJournal(harness.workspace, Path(folder) if folder else None)
            harness.write_journal = journal
            try:
                initial_call = harness.calls
                if revision == 0 and policy.audit_progression and journal.can_restore:
                    _stage_proposals(harness, state, allowance, setup)
                remaining = allowance - (harness.calls - initial_call)
                context = _role_context(state, focus)
                if guided and harness.repair_failures:
                    context["prior_tool_failures"] = list(harness.repair_failures)
                if attempts and guided:
                    context["retry_guidance"] = _retry_context(attempts)
                # With no candidate or new evidence the adaptive loop cannot start a
                # revision. Let the first solver finish its decision in the same dialogue.
                harness.decision_reserve = reserve if guided and adaptive and revision == 0 else None
                patch = harness.stage("repair", context, remaining, allow_incomplete=True)
                recovered_decision = harness.calls - initial_call > allowance
            finally:
                harness.decision_reserve = None
                harness.write_journal = None
            after = harness.check(specs)
            harness.verification_pending = False
            harness.reserve_pair = False
            guard_results = harness.guard_results
            guard_failures = [row for row in guard_results if row["matched"] is False]
            changed = journal.changed_paths
            invalidated = {path for group in ("scene_trials", "component_trials")
                           for trial in state.get(group, [])
                           if trial["status"] == "retained"
                           for path in _changed_inputs(trial, journal) if path in changed}
            harness.log("candidate_checks", revision=revision, checks=after)
            if policy.choose is route_by_evidence:
                route = route_by_evidence(previous, after, authority)
            else:
                route = policy.choose(previous, after) if policy.choose else Route("review_candidate")
            conflicts = _diagnostic_conflicts(previous, after, authority)
            unconfirmed = state["diagnosis"].get("unconfirmed_guards", ())
            mismatches = tuple(i for i, row in enumerate(after) if i in unconfirmed and row["matched"] is False)
            missing = ()
            if policy.retain_measured_candidate and (parent is not None or adaptive):
                missing = tuple(i for i, (old, new) in enumerate(zip(previous, after, strict=True))
                                if _trusted(authority, i) and old["matched"] is True and new["matched"] is None)
            if guard_failures and policy.restore_passing:
                route = Route("restore_affected_instances", restore=True, defer_review=True)
            elif missing and not route.restore:
                route = Route("retain_measured_candidate", missing, restore=True, defer_review=True)
            elif (guided and mismatches and not conflicts and not route.restore
                  and (not route.focus or set(route.focus) <= set(mismatches))):
                route = Route("inspect_baseline_mismatch", mismatches)
            elif not changed and selected is None:
                route = Route("persist_repair")
            elif policy.choose and route.name == "review_candidate":
                proof = _outcome(state["before"], after, authority, guard_results, regression=False, local_effect=False)
                route = Route("review_verified_candidate" if proof == "verified"
                              else "inspect_unverified_candidate")
            # Rerun the original interaction while the journal can still undo
            # a broken build. An ordinary missing sample has no veto power.
            comparison = None
            if policy.compare_unbound_inputs and changed and not (route.restore and journal.can_restore):
                comparison = harness.compare_unbound_inputs(state["diagnosis"])
                if (comparison and comparison.get("failure") == "compilation"
                        and policy.restore_passing and journal.can_restore):
                    route = Route("restore_compile_failure", restore=True, defer_review=True)
            restored = bool(route.restore and journal.can_restore and changed)
            tested_version = graph.revision if graph is not None else None
            transitions = tuple(i for i, (a, b) in enumerate(zip(previous, after))
                                if a["matched"] is not b["matched"])
            indices = tuple(dict.fromkeys((*route.focus, *transitions)))
            changes, triggers = graph.compare_changes(checkpoint, indices) if graph is not None else ([], [])
            digests = {}
            for path in changed:
                digest = journal._digest(journal.workspace.path(path))
                digests[path] = digest.hex() if digest else None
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
            live = _live_trials(state, journal)
            tested_outcome = _outcome(state["before"], after, authority, guard_results,
                                      regression=bool(guard_failures or route.name in (
                                          "restore_passing_checks", "restore_compile_failure")),
                                      local_effect=bool(live and not restored))
            if not restored and (changed or selected is not None):
                outcome = tested_outcome
            elif not changed and selected is None:
                tested_outcome = "unresolved"

        if not restored and changed:
            selected = revision
            state.pop("exploratory_comparison", None)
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
        if adaptive and not restored and changed:
            # Candidate numbers count attempts from zero. The evidence graph has
            # its own revision sequence and may advance several times per attempt.
            focus["reflection_subgoal"].update(saved_edits=True, attempt_index_base=0,
                                               evidence_revision=tested_version)
        if route.name == "restore_compile_failure":
            focus["reflection_subgoal"]["rejected_replay"] = comparison
        if guided and not restored and changed:
            hints = [row for row in getattr(harness, "joint_conditions", ()) if row["path"] in changed]
            if hints:
                focus["reflection_subgoal"]["pre_edit_conditions"] = hints
        if adaptive:
            focus["check_authority"] = authority
            focus["reflection_subgoal"]["outcome"] = outcome
            comparisons = {}
            for i, (original, current) in enumerate(zip(state["before"], after, strict=True)):
                a, b = (r.get("assessment", {}).get("action_stream_sha256") for r in (original, current))
                if a and b:
                    comparisons[i] = "identical" if a == b else "different"
            if comparisons:
                focus["reflection_subgoal"]["input_stream_vs_baseline"] = comparisons
        if route.name == "inspect_diagnostic_conflict":
            focus["reflection_subgoal"]["instruction"] = (
                "A diagnostic reading changed. Its original value may reflect the defect. Check the public "
                "requirement and independently measure the affected behavior before suggesting a reversal. "
                "Do not optimize the candidate for this diagnostic threshold.")
        if route.name == "inspect_baseline_mismatch":
            focus["reflection_subgoal"]["instruction"] = (
                "These model-proposed guards did not pass on the untouched project. Check the original "
                "readings against the requested behavior. Do not edit to fit an ungrounded expectation.")
        if route.name == "persist_repair":
            focus["reflection_subgoal"]["instruction"] = (
                "The workspace still has its initial gameplay files. Use the strongest measured cause to make "
                "the smallest sufficient repair, then read it back. Report any unresolved blocker precisely."
            )
        if rejected_evidence is not None:
            focus["reflection_subgoal"]["rejected_evidence"] = rejected_evidence
        if changes:
            focus["reflection_subgoal"]["measured_changes"] = changes
        if triggers:
            focus["reflection_subgoal"]["trigger_changes"] = triggers
        if guard_failures:
            focus["reflection_subgoal"]["failed_peer_checks"] = _guard_summary(guard_failures)
        # A fixed check failure without a new observation or candidate cannot
        # justify another identical repair round. Real regressions remain actionable.
        actionable = bool(restored or guard_failures or any(
            _trusted(authority, i) and row["matched"] is False for i, row in enumerate(after)))
        can_retry = _can_revise(harness, revision)
        repeated = False
        if adaptive:
            # A rollback can send a later repair back to the same exact parent.
            # Compare readings as well as file bytes so new evidence still counts.
            signature = (parent, tuple(sorted(digests.items())),
                         tuple((r["matched"], str(r["observation"])) for r in [*after, *guard_results]))
            repeated = signature in seen_candidates
            seen_candidates.add(signature)
            can_retry = can_retry and not repeated and bool(changed or transitions) and actionable
        deferred = bool(harness.review and route.defer_review and can_retry)
        review_needed = (not adaptive or not repeated and bool(changed) and (
            outcome != "verified" or conflicts or len(changed) > 1 or restored))
        requested = bool(reserve and not deferred and review_needed)
        attempt = {"revision": revision, "parent_revision": parent, "retained_revision": selected,
                   "route": route.name, "focus_check_indices": route.focus, "write_paths": journal.paths,
                   "persisted_write_paths": changed, "repair_allowance": allowance, "review_allowance": reserve,
                   "check_matches": [row["matched"] for row in after], "rolled_back": restored,
                   "rollback_available": journal.can_restore, "review_deferred": deferred,
                   "review_requested": requested, "outcome": tested_outcome, "retained_outcome": outcome,
                   "diagnostic_conflicts": conflicts, "tested_files": digests, "repeated_candidate": repeated}
        if recovered_decision:
            attempt["decision_recovery"] = True
        if graph is not None:
            attempt.update(tested_evidence_revision=tested_version, retained_evidence_revision=graph.revision,
                           measured_changes=changes, trigger_changes=triggers)
        if adaptive and comparisons:
            attempt["input_stream_vs_baseline"] = comparisons
        if live:
            attempt["replayed_paths"] = sorted(live)
        if invalidated:
            attempt["changed_trial_inputs"] = sorted(invalidated)
        if guard_results:
            attempt["derived_regressions"] = _guard_summary(guard_results)
        if guided:
            attempt["proposal"] = str((patch or {}).get("summary", ""))[:260]
        attempts.append(attempt)
        harness.log("reflection_decision", **attempt)
        issues = (restored or selected is None or patch is None or bool(guard_failures)
                  or any(_trusted(authority, i) and row["matched"] is False for i, row in enumerate(after)))
        if harness.interactions:
            issues |= any(row["matched"] is None and row["check"]["purpose"] == "target" for row in after)
        investigate = False
        if deferred:
            harness.reflection_usage["deferred_reviews"] += 1
        elif requested:
            context = _role_context(state, focus)
            if adaptive:
                context.pop("repair", None)
                context["review_scope"] = (
                    "Independently inspect the changed paths and measurements. Seek a counterexample. "
                    "For each relevant untouched prerequisite, state whether its current definition "
                    "can still block the public outcome, and cite the observed line or missing evidence. "
                    "A repeated policy with different executed inputs cannot establish an identical-input effect.")
            if guided and harness.repair_failures:
                context["prior_tool_failures"] = list(harness.repair_failures)
            feedback = harness.stage("review", context, reserve, allow_incomplete=True)
            state["review"] = feedback if feedback is not None else {"status": "stage_incomplete"}
            issues |= feedback is None or bool(feedback["revise"])
            if feedback and feedback["revise"] and route.name != "persist_repair":
                focus["reflection_subgoal"]["subgoal"] = "address_review_findings"
                investigate = (guided and adaptive and not actionable and not followed_review
                               and review_followup(attempt, state.get("exploratory_comparison"), feedback))
                if investigate:
                    can_retry = True
                    focus["reflection_subgoal"]["instruction"] = (
                        "Use the independent review to test a different explanation. Check other prerequisites "
                        "of the same requested outcome. Confirm the relevant transition before interpreting "
                        "elapsed time or unchanged values. Keep supported changes. If evidence is insufficient, "
                        "identify the missing observation instead of making a speculative edit.")
        if not issues or not can_retry or not _can_revise(harness, revision):
            break
        reserve = harness.verification_reserve() if guided else 0
        retry_pair = investigate or route.name == "restore_compile_failure"
        if retry_pair:
            tokens = harness.limits.output_tokens
            if tokens is not None and tokens - harness.output_charged < min(512, harness.limits.reply_tokens):
                harness.log("retry_deferred", reason="insufficient output budget for paired replay")
                break
            if harness.limits.native_calls is not None:
                reserve += 1  # Leave room to repeat the paired observation after another edit.
        if reserve and harness.limits.native_calls - harness.native_calls < reserve:
            harness.log("retry_deferred", reserve=reserve, reason="insufficient native calls to verify another revision")
            break
        if retry_pair:
            harness.reserve_pair = True
        if investigate:
            followed_review = True
            attempt["review_followup"] = True
            harness.log("review_followup", revision=revision,
                        candidate_event=state["exploratory_comparison"]["candidate_event"],
                        reason="review requested investigation of an unresolved measured candidate")

    state["reflection"] = {"selected_revision": selected, "outcome": outcome,
                           "check_authority": authority, "attempts": attempts}
    return state
