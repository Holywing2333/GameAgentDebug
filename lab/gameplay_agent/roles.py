"""Role contracts. Each stage can be replaced through a local Python plugin."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Role:
    instruction: str
    writable: bool = False


ROLES = {
    "diagnose": Role(
        "Localize the failed gameplay transition (input, state, observable effect). Inspect visible "
        "materials. Compare plausible persistent owners such as code, resource default, scene override, "
        "event wiring or data. When the requested behavior is missing, identify the implementation gap. Return a report "
        "with summary, hypotheses (1-6 distinct short strings), probes and checks. A probe is "
        '{"tool":name,"args":{},"predictions":{"hypothesis name":"unique literal in tool output"}}. '
        "Choose discriminating positive observations. A check is "
        '{"purpose":"target" or "regression","tool":name,"args":{},"expect":"literal"}; '
        "use stable, precise literals on the same public observation before/after repair. For JSON results use "
        'an additional "select" JSON pointer, e.g. "/observations/0/value", with scalar boolean, number or string '
        "expect/predictions. Prefer a failing target and an initially passing neighboring instance or route. "
        "Use runtime state when available. Trace serialized owners when a default and a local override could both "
        "explain a symptom. Carry their paths, object IDs and observed edit anchors into the handoff. "
        "Up to six probes/checks each. Use empty lists for unavailable probes. "
        "Give the repairer actual relative paths and evidence, including competing explanations."
    ),
    "repair": Role(
        "Resolve the reported gameplay problem in the candidate workspace. Inspect the handoff and measured "
        "evidence. Use tools to actually persist targeted changes at their owning layer. Use a verified "
        "property anchor or native graph edit when available. Preserve "
        "adjacent gameplay behavior and complete required deliverables. Use readback before finishing. "
        "Return a report with summary, changed paths, observed results and outstanding limitations.",
        writable=True,
    ),
    "review": Role(
        "Independently inspect the saved candidate, remaining causal ambiguities, target behavior, "
        "nearby regression risks and requested deliverables. Cite observed evidence. Return a report "
        'with summary and "revise" (JSON boolean). Request a revision for concrete defects.'
    ),
}
