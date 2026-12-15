"""Compare observed edits and proposed inverses within a single repair attempt."""

import json


def observed_delta(result):
    """Observed text replacements or reported link changes, not whole-asset identity."""
    args = result.get("args")
    if not isinstance(args, dict) or not isinstance(args.get("path"), str) or not args["path"]:
        return
    path = args["path"].replace("\\", "/")
    if result.get("tool") == "edit":
        old, new, start = (args.get(k) for k in ("old", "new", "start"))
        if (isinstance(old, str) and isinstance(new, str) and old and new
                and (start is None or type(start) is int)):
            return ("text", path, start), old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
    elif result.get("tool") == "bp_edit":
        try:
            changes = json.loads(result["output"])
        except (KeyError, ValueError, TypeError, RecursionError):
            return
        if not isinstance(changes, dict) or not isinstance(changes.get("graph"), str) or not changes["graph"]:
            return
        sides = []
        for name in ("removed", "added"):
            links = changes.get(name)
            if not isinstance(links, list) or not all(
                    isinstance(edge, list) and len(edge) == 4 and all(isinstance(p, str) and p for p in edge)
                    for edge in links):
                return
            sides.append(tuple(sorted(map(tuple, links))))
        return ("graph", path, changes["graph"]), *sides


def proposed_delta(spec):
    """Only recognize plain substitutions or pure rewiring. No implied edits."""
    args = spec.get("args")
    if not isinstance(args, dict):
        return
    if spec.get("tool") == "edit":
        return observed_delta(spec)
    if spec.get("tool") != "bp_edit":
        return
    patch = args.get("patch")
    if (not isinstance(patch, dict) or not isinstance(patch.get("graph"), str) or patch.get("add_nodes")
            or patch.keys() - {"graph", "add_nodes", "add_links", "remove_links"}):
        return
    fields = ("from_node", "from_pin", "to_node", "to_pin")
    change = {"graph": patch.get("graph")}
    for key, name in (("add_links", "added"), ("remove_links", "removed")):
        links = patch.get(key, [])
        if not isinstance(links, list) or not all(isinstance(link, dict) for link in links):
            return
        if any(not isinstance(link.get(field), str) for link in links for field in fields):
            return
        change[name] = [[link.get(k) for k in fields] for link in links]
    return observed_delta({**spec, "output": json.dumps(change)})


class EditGuard:
    """Prompt once before immediately undoing a confirmed change in the same stage."""

    def __init__(self):
        self.last = None
        self.pending = None

    def record(self, spec, output, observation):
        self.pending = self.last = None
        if proposed_delta(spec) is None:
            return
        delta = observed_delta({**spec, "output": output})
        if delta and delta[1] != delta[2]:
            self.last = (delta, observation)

    def check(self, spec):
        if self.last is None:
            return
        (target, before, after), observation = self.last
        if proposed_delta(spec) != (target, after, before):
            self.pending = None
            return
        if self.pending == observation:
            self.pending = None
            return
        self.pending = observation
        return observation
