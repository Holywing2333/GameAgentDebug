"""Route repair subgoals using observations on saved candidates."""

from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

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
    return Route("review_verified_candidate")


@dataclass(frozen=True)
class ReflectionPolicy:
    """Choose a route from (previous_checks, current_checks), or use the linear loop."""

    choose: Callable[..., Route] | None = None
    share_observations: bool = False
    restore_passing: bool = False


POLICIES = {
    "linear": ReflectionPolicy(),
    "evidence": ReflectionPolicy(route_by_evidence, share_observations=True, restore_passing=True),
}


def _linear(harness, state, specs):
    """The v0.1 repair and review loop used for ablations."""
    for revision in range(harness.limits.revisions + 1):
        remaining = harness.limits.calls - harness.calls
        reserve = max(2, remaining // 5) if harness.review else 0
        state["repair"] = harness.stage("repair", state, max(1, remaining - reserve))
        after = harness.check(specs)
        state["after"] = after
        if harness.guard_results:
            state["derived_regressions"] = harness.guard_results
        harness.log("candidate_checks", revision=revision, checks=after)
        issues = any(row["matched"] is False for row in [*after, *harness.guard_results])
        if harness.review:
            state["review"] = harness.stage("review", state, max(1, min(reserve, harness.limits.calls-harness.calls)))
            issues |= state["review"]["revise"]
        if (not issues or revision == harness.limits.revisions
                or harness.limits.calls - harness.calls < (2 if harness.review else 1)):
            break
    return state


def _can_revise(harness, revision):
    # A useful retry needs room for a tool action, a report and, when enabled, a final review.
    limits = harness.limits
    return (revision < limits.revisions and limits.calls - harness.calls >= (3 if harness.review else 2)
            and (limits.output_tokens is None or harness.output_charged < limits.output_tokens))


def _check_summary(rows, indices):
    return [{"check_index": i, "purpose": rows[i]["check"]["purpose"],
             "matched": rows[i]["matched"], "observation": rows[i]["observation"]} for i in indices]


def _role_context(state, focus):
    # Check definitions appear once in diagnosis.checks. Repeating long replay
    # specifications for every result would bloat the repair and review prompts.
    summaries = {
        stage: _check_summary(state[stage], range(len(state[stage]))) for stage in ("before", "after")
    }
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
            "The workspace is back at the preceding candidate. Use the failed readings from the "
            "rejected attempt to select a different, localized repair. The after summaries describe "
            "the restored candidate. Preserve earlier passing checks."
            if restored else
            "These readings are from the saved candidate. Address measured failures and preserve "
            "passing checks. For unavailable measurements, inspect independently before concluding."
        ),
    }


def repair(harness, state):
    """Run a bounded sequence of guarded repair attempts and retain the selected candidate."""
    policy = harness.reflection_policy
    specs = state["diagnosis"]["checks"]
    if policy.choose is None:
        return _linear(harness, state, specs)

    state["after"] = state["before"]
    selected = None  # The original visible project until a repair candidate is retained.
    focus = {}
    attempts = []
    for revision in range(harness.limits.revisions + 1):
        previous, parent = state["after"], selected
        previous_guards = harness.guards.copy()
        previous_guard_results = harness.guard_results
        remaining = harness.limits.calls - harness.calls
        reserve = min(max(1, remaining // 5), max(1, remaining - 2)) if harness.review else 0
        guard_available = ("verify_owner_edit" in harness.modules.tools
                           and "verify_owner_edit" not in harness.modules.disabled)
        protect = policy.restore_passing and (guard_available or bool(previous_guards)
                                             or any(row["matched"] is True for row in previous))
        graph = harness.graph
        checkpoint = graph.checkpoint() if graph is not None else None
        rejected_evidence = None
        storage = TemporaryDirectory(dir=harness.run, prefix="rollback-") if protect else nullcontext(None)
        with storage as folder:
            journal = WriteJournal(harness.workspace, Path(folder) if folder else None)
            harness.write_journal = journal
            try:
                patch = harness.stage("repair", _role_context(state, focus), max(1, remaining-reserve))
            finally:
                harness.write_journal = None
            after = harness.check(specs)
            guard_results = harness.guard_results
            guard_failures = [row for row in guard_results if row["matched"] is False]
            harness.log("candidate_checks", revision=revision, checks=after)
            route = policy.choose(previous, after)
            if guard_failures:
                route = Route("restore_affected_instances", restore=True, defer_review=True)
            elif route.name == "review_verified_candidate" and any(row["matched"] is None for row in guard_results):
                route = Route("inspect_unmeasured_affected_instances")
            restored = bool(route.restore and journal.can_restore and journal.paths)
            tested_version = graph.revision if graph is not None else None
            changes = graph.changes(checkpoint, route.focus) if graph is not None else []
            if restored:
                if checkpoint is not None:
                    rejected_evidence = graph.focus(route.focus, historical=True)
                journal.restore()
                if checkpoint is not None:
                    graph.restore(checkpoint)
                harness.guards = previous_guards
                harness.guard_results = previous_guard_results
                harness.reflection_usage["rollbacks"] += 1

        if not restored:
            selected = revision
            state.update(repair=patch, after=after)
            if guard_results:
                state["derived_regressions"] = guard_results
            state.pop("review", None)

        # Give the next role the observed failure and concrete write set, while
        # the ordinary handoff describes the candidate currently on disk.
        focus = {"reflection_subgoal": _handoff(route, after, journal.paths, restored, selected)}
        if rejected_evidence is not None:
            focus["reflection_subgoal"]["rejected_evidence"] = rejected_evidence
        if changes:
            focus["reflection_subgoal"]["measured_changes"] = changes
        if guard_failures:
            focus["reflection_subgoal"]["failed_peer_checks"] = _guard_summary(guard_failures)
        deferred = bool(harness.review and route.defer_review and _can_revise(harness, revision))
        attempt = {"revision": revision, "parent_revision": parent, "retained_revision": selected,
                   "route": route.name, "focus_check_indices": route.focus, "write_paths": journal.paths,
                   "check_matches": [row["matched"] for row in after], "rolled_back": restored,
                   "rollback_available": journal.can_restore, "review_deferred": deferred}
        if graph is not None:
            attempt.update(tested_evidence_revision=tested_version, retained_evidence_revision=graph.revision,
                           measured_changes=changes)
        if guard_results:
            attempt["derived_regressions"] = _guard_summary(guard_results)
        attempts.append(attempt)
        harness.log("reflection_decision", **attempt)
        issues = restored or bool(guard_failures) or any(row["matched"] is False for row in after)
        if deferred:
            harness.reflection_usage["deferred_reviews"] += 1
        elif harness.review:
            allowance = max(1, min(reserve, harness.limits.calls-harness.calls))
            state["review"] = harness.stage("review", _role_context(state, focus), allowance)
            issues |= state["review"]["revise"]
            if state["review"]["revise"] and not route.defer_review:
                focus["reflection_subgoal"]["subgoal"] = "address_review_findings"
        if not issues or not _can_revise(harness, revision):
            break

    state["reflection"] = {"selected_revision": selected, "attempts": attempts}
    return state
