"""Separate gameplay intent from proposal values and the local verification signal."""

from dataclasses import dataclass
import math


DESCRIPTIONS = {
    "start_alignment": "Test availability at the same elapsed time from a cycle start. Preserve tempo and travel.",
    "landing_tolerance": "Test catching or riding a moving support after waiting, allowing some error in arrival time.",
    "travel_speed": "Test a specified travel speed, only if the requirement prescribes one.",
    "synchrony": "Test a shared clock only when the rule requires simultaneous or synchronized events.",
    "ground_contact": "Test physical reach of a ground trigger the player must step on or overlap.",
    "keep": "No matching player action, deliberate exception, conflict with task scope, or insufficient evidence.",
}


@dataclass(frozen=True)
class Option:
    """A provider-neutral, local action ID and its predicted (not verified) effects."""

    control_id: int
    benefits: dict[str, float]
    duration: float | None = None


def choose(options, objective, max_seconds=None):
    """Select a unique maximizer. An unsupported objective or an unresolved tie abstains."""
    if not isinstance(objective, str) or objective == "keep":
        return None
    if max_seconds is not None and (type(max_seconds) not in (int, float)
                                    or not math.isfinite(max_seconds) or max_seconds <= 0):
        return None
    ranked = []
    for option in options:
        if max_seconds is not None and (option.duration is None or not 0 < option.duration <= max_seconds):
            continue
        benefit = option.benefits.get(objective)
        if benefit is not None and math.isfinite(benefit) and benefit > 0:
            ranked.append((benefit, option.control_id))
    ranked.sort(reverse=True)
    if not ranked or len(ranked) > 1 and math.isclose(ranked[0][0], ranked[1][0]):
        return None
    return ranked[0][1]


def adjudicate(harness, context, options):
    """Give the reader no proposed values or control IDs. Bind its answer to a public source."""
    passages = context.get("public_mechanic", {}).get("passages", [])
    lines = {item["line"] for item in passages if type(item.get("line")) is int}
    if not lines or not options or "interaction_objective" not in harness.modules.roles:
        return None
    objectives = sorted({key for opt in options for key in opt.benefits})
    # Only advertise objectives the adapter can evaluate on this observation.
    # A global catalogue used to prime decisions for other kinds of mechanisms.
    question = {**context, "objectives": {key: DESCRIPTIONS.get(key, key) for key in [*objectives, "keep"]}}
    answer = harness.stage("interaction_objective", question, 1, allow_incomplete=True)
    if not isinstance(answer, dict) or not isinstance(answer.get("reason"), str) or not answer["reason"].strip():
        return {"decision": "keep", "reason": "No grounded description of the transition."}
    objective, line = answer.get("objective"), answer.get("line")
    grounded = type(line) is int and line in lines
    picked = choose(options, objective, answer.get("max_seconds")) if grounded else None
    decision = {"decision": "trial" if picked is not None else "keep", "objective": objective,
                "line": line, "reason": answer["reason"][:1000], "grounded": grounded}
    if not grounded:
        decision["rejection"] = "source line outside the supplied rule excerpts"
    elif not isinstance(objective, str) or objective not in question["objectives"]:
        decision["rejection"] = "unsupported objective for this mechanism"
    elif picked is None and objective != "keep":
        decision["rejection"] = "no unique feasible intervention"
    if picked is not None:
        decision["control_id"] = picked
    harness.log("interaction_choice", objective=objective, source_line=line, grounded=grounded,
                max_seconds=answer.get("max_seconds"), selected=picked,
                alternatives=[vars(option) for option in options])
    return decision
