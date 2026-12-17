"""Revision-bound role evidence. No acceptance or scoring decisions live here."""
from hashlib import sha256
import json

from .replay import normalize_steps
from .replay_review import Readback


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class ReplayLedger:
    def __init__(self):
        self.records = {}
        self.original = {}

    def record(self, event, revision, spec, output, adapter):
        row = Readback.from_result(event, spec, output, interaction=adapter)
        if row is None:
            return
        data = json.loads(output)
        methods = [s["call"] for s in normalize_steps(spec["args"]["steps"]) if "call" in s]
        kind = "method_diagnostic" if methods else "input_sampled" if row.input_samples else "survey"
        stream = data.get("action_stream")
        identity = digest([spec, data.get("resolved_project"), data.get("resolved_scene"),
                           data.get("replay_timing", {}).get("ticks_per_second"), stream])
        receipt = dict(observation_id=event, revision=revision, mode=kind,
                       phase="baseline" if revision == 0 else "edited", request_stream_sha256=identity)
        if methods:
            receipt["calls"] = methods[:6]
        if stream and row.input_samples and not methods:
            if revision == 0:
                self.original[identity] = event
            elif identity in self.original:
                receipt["matching_baseline_input"] = self.original[identity]
        samples = list(row.samples.values())
        indices = list(dict.fromkeys([0, *range(max(0,len(samples)-7), len(samples))]))
        receipt["samples"] = [{k: v[:140] if isinstance(v, str) else v
                               for k, v in samples[i].items() if k in ("physics_tick","node","property","value")}
                              for i in indices]
        self.records[event] = receipt
        return {k:v for k,v in receipt.items() if k != "samples"}

    def brief(self, revision):
        result = []
        seen = set()
        for entry in reversed(self.records.values()):
            if entry["revision"] not in (0, revision) or entry["mode"] == "survey":
                continue
            key = entry["revision"], entry["mode"]
            if key in seen:
                continue
            seen.add(key)
            result.append(entry)
        return result
