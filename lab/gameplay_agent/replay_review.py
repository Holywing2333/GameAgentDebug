"""Pre-write QA contracts bound to native replays of the original project."""

import json
from dataclasses import dataclass

from . import evidence
from .evidence_graph import request_key
from .replay import samples


@dataclass(frozen=True)
class Readback:
    event: int
    spec: dict
    output: str
    samples: dict
    has_trigger: bool

    @classmethod
    def from_result(cls, event, spec, output):
        try:
            steps = spec["args"]["steps"]
            measured = {i: row for i, row in enumerate(samples(spec["args"], output))
                        if "value" in row and evidence._scalar(row["value"])}
        except (TypeError, ValueError, KeyError):
            return None
        if measured:
            return cls(event, spec, output, measured, any("observe" not in step for step in steps))

    def summary(self):
        indices = list(self.samples)
        if len(indices) > 8:
            indices = indices[:4] + indices[-4:]
        fields = ("step", "physics_tick", "node", "property", "value")
        output = json.loads(self.output)
        context = {key: output[key] for key in ("input_actions", "scene_methods") if key in output}
        return {"observation_id": self.event, "tool": self.spec["tool"], **context, "samples": [
            {"sample": i, **{field: self.samples[i][field] for field in fields}} for i in indices
        ]}


def _bound_check(row, readbacks):
    fields = {"observation_id", "sample", "purpose", "expect"}
    if (not isinstance(row, dict) or row.keys() != fields or type(row["observation_id"]) is not int
            or type(row["sample"]) is not int):
        raise ValueError("A replay check needs an observation_id, sample, purpose and expected scalar.")
    readback = readbacks.get(row["observation_id"])
    if readback is None or row["sample"] not in readback.samples:
        raise ValueError("Choose a measured sample from a replay of the untouched project.")
    if row["purpose"] == "target" and readback.has_trigger and readback.samples[row["sample"]]["phase"] < 0:
        raise ValueError("Choose a target sample taken after a step that can produce the reported outcome.")
    spec = {**readback.spec, "purpose": row["purpose"], "expect": row["expect"],
            "select": f"/observations/{row['sample']}/value"}
    evidence.validate_checks([spec])
    if evidence.replay_match(readback.samples[row["sample"]]["value"], row["expect"]) is None:
        raise ValueError("Use a compatible scalar or numeric interval for the measured replay value.")
    return spec, readback


def bind_report(rows, readbacks, *, allow_partial=False):
    if not isinstance(rows, list) or len(rows) > evidence.MAX_CHECKS:
        raise ValueError(f"Provide up to {evidence.MAX_CHECKS} replay checks.")
    checks, reused, discarded = [], {}, []
    for index, row in enumerate(rows):
        try:
            check, readback = _bound_check(row, readbacks)
        except ValueError as error:
            if not allow_partial:
                raise
            discarded.append({"index": index, "reason": str(error)})
            continue
        key = request_key(check)
        if key in reused and reused[key].event != readback.event:
            # Comparable checks must share one raw result for the same invocation.
            discarded.append({"index": index, "reason": "Conflicting baseline for the same replay."})
            continue
        checks.append(check)
        reused[key] = readback
    return checks, reused, discarded
