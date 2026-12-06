"""Decode an individual model turn without interpreting native tool markup."""

import json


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
        if error.msg != "Extra data" or raw[error.pos:].strip() != "}":
            raise ValueError(f"Invalid JSON: {error.msg} at character {error.pos}.") from None
        action = json.loads(raw[:error.pos])
        if (not isinstance(action, dict) or not isinstance(action.get("report"), dict)
                or {"tool", "args"}.intersection(action)):
            raise ValueError("Unexpected content after JSON. Return one object.") from None
        # Recover only an unambiguously delimited report. A malformed tool action cannot write.
        recovered = True
    if not isinstance(action, dict):
        raise ValueError("Expected a JSON object")
    return action, recovered
