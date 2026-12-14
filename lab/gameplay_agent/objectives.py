"""Separate gameplay intent from proposal values and the local verification signal."""

from dataclasses import dataclass
import math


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
    question = {**context, "objectives": [*objectives, "keep"]}
    answer = harness.stage("interaction_objective", question, 1, allow_incomplete=True)
    if not isinstance(answer, dict) or not isinstance(answer.get("reason"), str) or not answer["reason"].strip():
        return {"decision": "keep", "reason": "No grounded description of the transition."}
    objective, line = answer.get("objective"), answer.get("line")
    grounded = type(line) is int and line in lines
    picked = choose(options, objective, answer.get("max_seconds")) if grounded else None
    decision = {"decision": "trial" if picked is not None else "keep", "objective": objective,
                "line": line, "reason": answer["reason"][:1000], "grounded": grounded}
    if picked is not None:
        decision["control_id"] = picked
    harness.log("interaction_choice", objective=objective, source_line=line, grounded=grounded,
                max_seconds=answer.get("max_seconds"), selected=picked,
                alternatives=[vars(option) for option in options])
    return decision
