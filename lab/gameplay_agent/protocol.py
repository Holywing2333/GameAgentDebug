"""Decode an individual model turn without interpreting native tool markup."""

import json
import re


MAX_READ_BATCH = 3


def report_body(action, stage):
    """Accept a plain-language handoff with an explicit review decision."""
    body = action.get("report")
    if (stage in ("repair", "review") and isinstance(body, str) and body.strip()
            and action.keys() <= {"report", "revise"}):
        # Only accept a unique, explicit decision on its own final line.
        # Never derive a vote from the sentiment of a review or a quoted example.
        text = body.rstrip()
        summary, _, tail = text.rpartition("\n")
        flag = re.fullmatch(r"revise:\s*(true|false)", tail.strip())
        if (stage == "review" and flag and summary.strip()
                and not re.search(r"(?im)^\s*revise\s*:", summary)):
            vote = flag[1] == "true"
            if "revise" in action and action["revise"] is not vote:
                raise ValueError("Conflicting review decisions. Return one boolean revise.")
            return {"summary": summary.rstrip(), "revise": vote}
        body = {"summary": body}
    if (stage == "review" and isinstance(body, dict) and "revise" in body
            and "revise" in action and body["revise"] is not action["revise"]):
        raise ValueError("Conflicting review decisions. Return one boolean revise.")
    if (stage == "review" and isinstance(body, dict) and "revise" not in body
            and action.keys() <= {"report", "revise"} and type(action.get("revise")) is bool):
        body = {**body, "revise": action["revise"]}
    return body


def _adjacent_objects(first, suffix):
    """Normalize a bounded sequence of complete objects for read-batch validation."""
    decoder = json.JSONDecoder()
    objects = [first]
    while suffix and len(objects) < MAX_READ_BATCH:
        item, end = decoder.raw_decode(suffix)
        objects.append(item)
        suffix = suffix[end:].strip()
    if suffix:
        raise ValueError("Too many adjacent JSON objects")
    return {"reads": objects}


def decode_action(content):
    raw = content.strip()
    if raw.startswith("```") and raw.endswith("```"):
        raw = raw.split("\n", 1)[-1][:-3].strip()
    if not raw:
        raise ValueError("Empty model response. Return one JSON tool action or report.")
    if raw.startswith("<｜｜DSML｜｜"):
        raise ValueError("DeepSeek returned tool markup. Return one JSON object using the listed tool names.")
    recovered = False
    try:
        action = json.loads(raw)
    except json.JSONDecodeError as error:
        if error.msg != "Extra data":
            raise ValueError(f"Invalid JSON: {error.msg} at character {error.pos}.") from None
        suffix = raw[error.pos:].strip()
        action = json.loads(raw[:error.pos])
        if suffix.startswith("{"):
            action = _adjacent_objects(action, suffix)
        elif (suffix != "}" or not isinstance(action, dict) or not isinstance(action.get("report"), dict)
              or {"tool", "args"}.intersection(action)):
            raise ValueError(f"Invalid JSON: {error.msg} at character {error.pos}.") from None
        # The harness validates the entire recovered batch against its read-only tools.
        recovered = True
    if not isinstance(action, dict):
        raise ValueError("Expected a JSON object")
    return action, recovered
