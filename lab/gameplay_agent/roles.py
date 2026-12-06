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
        "event wiring or data. When the requested behavior is missing, identify the implementation gap. "
        'Return a JSON report such as {"report":{"summary":"H1 script condition, H2 scene override",'
        '"hypotheses":["H1","H2"],"probes":[{"tool":"read","args":{"path":"scene.tscn"},'
        '"predictions":{"H1":"door_a_locked = false","H2":"door_a_locked = true"}}],'
        '"checks":[{"purpose":"target","tool":"read","args":{"path":"scene.tscn"},"expect":"door_a_locked = false"},'
        '{"purpose":"regression","tool":"read","args":{"path":"scene.tscn"},"expect":"door_b_locked = true"}]}}. '
        "Keep hypotheses as 1-6 short IDs alone and explain them in summary. A probe uses exactly the same IDs. "
        "Choose discriminating positive observations. Omit a probe if any prediction is unavailable. "
        "Give each check a target or regression purpose and "
        "use exact, observable values from the same public observation before and after repair. Presence of an "
        "asset, node, or class is evidence of a gameplay fault only when missing structure is the reported symptom. "
        "Probe predictions must be actual returned values or literal substrings. For JSON results use "
        'an additional "select" JSON pointer, e.g. "/observations/0/value", with scalar boolean, number or string '
        "expect/predictions. Prefer a failing target and an initially passing neighboring instance or route. "
        "When an engine replay is available, reproduce a small part of the failing input and outcome early. "
        "Use a nearby passing mechanic as a control. Trace serialized owners when a default and a local override could both "
        "explain a symptom. Carry their paths, object IDs and observed edit anchors into the handoff. "
        "Up to six probes/checks each. Use empty lists for unavailable probes. "
        "Give the repairer actual relative paths and evidence, including competing explanations."
    ),
    "repair": Role(
        "Resolve the reported gameplay problem in the candidate workspace. Inspect the handoff and measured "
        "evidence. Once an observed mechanism explains the symptom, persist one tightly scoped change and measure "
        "it in the candidate. Spend the remaining turns on the failing gameplay path and a nearby control. Use a verified "
        "property anchor or native graph edit when available. Preserve "
        "adjacent gameplay behavior and complete required deliverables. Use readback before finishing. "
        "Return a report with summary, changed paths, observed results and outstanding limitations.",
        writable=True,
    ),
    "review": Role(
        "Independently inspect the saved candidate, remaining causal ambiguities, target behavior, "
        "nearby regression risks and requested deliverables. Confirm an actual saved change and use before/after "
        "evidence to assess its behavior. For an unchanged candidate, give the next repairer a concrete causal test. "
        "Cite observed evidence. Return a report "
        'with summary and "revise" (JSON boolean). Request a revision for concrete defects.'
    ),
}
