"""Common coordinates for observations emitted by native game replays."""

import json


def samples(args, output):
    """Match each reported read to its declared step and last state-changing action."""
    expected = []
    phase = -1
    for index, step in enumerate(args["steps"]):
        if "observe" in step:
            expected.append((index, phase, step.get("node", "."), step["observe"]))
        else:
            phase = index
    rows = json.loads(output)["observations"]
    result = []
    for row, (index, phase, node, prop) in zip(rows, expected, strict=True):
        if type(row["step"]) is not int or (row["step"], row["node"], row["property"]) != (index, node, prop):
            raise ValueError("Replay observation does not match its declared step")
        tick = row.get("physics_tick")
        if tick is not None and (type(tick) is not int or tick < 0):
            raise ValueError("Replay physics_tick must be a non-negative integer")
        result.append({**row, "phase": phase, "physics_tick": tick})
    return result


def coordinate(sample):
    """A read-only batch can share a phase; any action or wait opens a new phase."""
    tick = sample.get("physics_tick")
    if "phase" in sample and tick is not None:
        return sample["phase"], tick
