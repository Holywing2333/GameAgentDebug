"""Compatibility for offline link checks. The agent uses blueprint_plan directly."""
from gameplay_agent.blueprint_plan import check_readback as _check


def check_readback(reopened: dict, edit: dict | list) -> bool:
    if isinstance(edit, list):
        return all(_check(reopened, {
            "graph": row["graph"],
            "added": [[row["from_node"], row["from_pin"], row["timeline"], row["new_pin"]]],
            "removed": [[row["from_node"], row["from_pin"], row["timeline"], row["old_pin"]]],
        }) for row in edit)
    return _check(reopened, edit)
