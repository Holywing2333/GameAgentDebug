"""Abstract player experiments into local change hypotheses. No absolute input tape is retained."""
from collections import Counter, defaultdict
import math

from . import behavior, evidence, navigation


def changes(before, after):
    """A disappearing node is meaningful only when both scans cover the same scene."""
    if before["scene_epoch"] != after["scene_epoch"]:
        return {"@scene": after["scene"]}
    delta = {}
    for path, node in before["nodes"].items():
        present = after["nodes"].get(path)
        if present is None:
            delta[path + ":@present"] = False
            continue
        for field, old in node.items():
            value = present.get(field)
            if evidence._scalar(old) and value is not None and value != old:
                delta[path + ":" + field] = value
    return delta


def _actor(start, end):
    moved = {}
    for name, node in start["nodes"].items():
        dest = end["nodes"].get(name, {}).get("@xy")
        if dest and "@xy" in node:
            moved[name] = math.dist(dest, node["@xy"])
    return max(moved, key=moved.get, default=None)


def _transfer(start, end, changes_after):
    """Turn measured movement into an approach to a visible neighbour, not a coordinate."""
    actor = _actor(start, end)
    if not actor:
        return
    src = start["nodes"][actor]["@xy"]
    dest = end["nodes"][actor]["@xy"]
    candidates = []
    for path, node in end["nodes"].items():
        if path == actor or "@xy" not in node or len(node) < 2:
            continue
        distance = math.dist(node["@xy"], dest)
        if distance < math.dist(node["@xy"], src):
            relevant = any(key.startswith(path + ":") for key in changes_after)
            candidates.append((not relevant, distance, path))
    if candidates:
        _, distance, path = min(candidates)
        offset = [a - b for a, b in zip(dest, end["nodes"][path]["@xy"])]
        return actor, path, offset


def induce(episode, tape):
    """Read back a calibration run and group adjacent controls by measured effect."""
    axes = set(navigation.directions(episode.keys))
    events = []
    for item in tape:
        keys, frames = item["input"], item["frames"]
        start = episode.state
        end = episode.step(keys, frames)
        kind = "wait" if not keys else "motion" if set(keys) <= axes else "button"
        if events and kind == events[-1][0] and kind != "button" and not events[-1][2]["transitions"]:
            events[-1][2] = end
        else:
            events.append([kind, start, end, keys])
    effects = Counter(key for _, a, b, _ in events for key in changes(a, b))
    common = {k for k, n in effects.items() if n > len(events) / 2}
    for i, (kind, start, end, keys) in enumerate(events):
        changed = changes(start, end)
        short = {k: v for k, v in changed.items() if k not in common}
        before = start["nodes"]
        delta = {}
        for k, v in short.items():
            name, _, field = k.rpartition(":")
            init = before.get(name, {}).get(field)
            if evidence._number(init) and evidence._number(v):
                delta[k] = round(v - init, 3)
        approach = None
        if kind == "motion":
            later = next((b for k, a, b, _ in events[i + 1 :] if k == "wait"), end)
            approach = _transfer(start, end, {**short, **changes(end, later)})
        yield dict(
            kind=kind,
            scene=start["scene"],
            keys=keys,
            approach=approach,
            elapsed=end["physics_tick"] - start["physics_tick"],
            effects=short,
            delta=delta,
            before={
                k: before[k.rpartition(":")[0]].get(k.rpartition(":")[2])
                for k in short
                if ":" in k and not k.startswith("@")
            },
        )


def lessons(records):
    """Summarize a sparse action model, without level order, action sequences or rewards."""
    observations = defaultdict(list)
    for r in records:
        if r["kind"] != "button":
            continue
        key = "+".join(r["keys"])
        if "@scene" in r["effects"]:
            continue
        row = {}
        for name, value in r["effects"].items():
            if name in r["delta"]:
                if name.startswith(".:"):
                    row[name] = {"delta": r["delta"][name]}
            elif isinstance(value, str) and value:
                row[name] = value
        if row and row not in observations[key]:
            observations[key].append(row)
    return {k: v[:3] for k, v in sorted(observations.items())}


def fragments(records):
    """Split on settling intervals. Keep a relative offset, never a destination coordinate."""
    part = []
    for row in records:
        part.append(row)
        if row["kind"] != "wait" and "@scene" not in row["effects"]:
            continue
        yield part
        part = []


def options(records, view, state):
    """Expose testable effects. Keep actual commands on the controller side."""
    available = set(state["nodes"])
    alias = {v: k for k, v in view.paths.items()}
    cards, ops = {}, {}
    for i, part in enumerate(fragments(records)):
        commands, effects, guards = [], {}, {}
        actor = None
        for row in part:
            if row["kind"] == "motion":
                if not row["approach"]:
                    break
                actor, path, offset = row["approach"]
                if actor not in available or path not in available:
                    break
                commands.append(("approach", path, offset))
            elif row["kind"] == "button":
                if "@scene" in row["effects"] or len(row["keys"]) != 1:
                    break
                commands.append(["hold", row["keys"][0], row["elapsed"]])
            else:
                commands.append(row["elapsed"])
            for key, value in row["effects"].items():
                path, _, field = key.rpartition(":")
                if key == "@scene":
                    effects[key] = value
                elif path in available and not alias[path].startswith("@") and "/" not in alias[path]:
                    short = alias[path] + ":" + field
                    if field == "@present" or type(value) is bool or path == "." or field in row["delta"]:
                        effects[short] = value
                    if isinstance(value, str) and 0 < len(value) < 36:
                        effects[short] = value
                    if path == ".":
                        guards.setdefault(short, row["before"][key])
        else:
            token = f"S{i+1}"
            effects = {k: v for k, v in effects.items() if k not in guards or guards[k] != v}
            if effects and any(not isinstance(c, int) for c in commands):
                cards[token] = dict(
                    start=guards,
                    measured=effects,
                    duration=sum(r["elapsed"] for r in part),
                    controls=dict(Counter(r["keys"][0] for r in part if r["kind"] == "button")),
                )
                ops[token] = (actor, commands)
    return cards, ops


def pathways(records, view, state, destination):
    """Regress a transition through visible activation and preparation effects.

    Adjacent events nominate hypotheses only. Failed attempts can supply a
    competing producer if they changed the same object using the same control.
    """
    cards, ops = options(records, view, state)
    names = {v: k for k, v in view.paths.items()}
    reached, previous = {}, {}
    proposals = []
    origins = {}
    for i, part in enumerate(fragments(records)):
        token = f"S{i+1}"
        if token not in cards:
            reached = {}
            continue
        prev = dict(reached)
        effects = cards[token]["measured"]
        origins[token] = part[0]["scene"]
        target = next((names[c[1]] for c in ops[token][1] if isinstance(c, tuple)), None)
        switches = [key for key, (value, _) in prev.items() if value is True and key.rpartition(":")[0] == target]
        if destination and effects.get("@scene") == destination and switches:
            gate = switches[0]
            proposals.append((token, gate, prev[gate][1]))
        # A prior measured increase or switch supplies an attainable intermediate
        # target. Ignore incidental pulses that have returned to their old value.
        for key, value in effects.items():
            reached[key] = value, token
        if "@scene" in effects:
            reached = {}
        timers = part[-1]["effects"]
        for full, value in timers.items():
            node, _, prop = full.rpartition(":")
            if node in names and (value is True or node == "." and part[-1]["delta"].get(full, 0) > 0):
                name = names[node] + ":" + prop
                if name in effects:
                    previous.setdefault(token, []).append((name, value))
    routes = []
    oscillating = {k for card in cards.values() for k, v in card["measured"].items() if v is False}
    for exit_op, gate, producer in proposals:
        for via in cards:
            if via != producer:
                shared = set(cards[via]["controls"]) & set(cards[producer]["controls"])
                related = set(cards[via]["measured"]) & set(cards[producer]["measured"])
                if not shared or not any(k.endswith(":@present") for k in related):
                    continue
            chain = [(exit_op, "@scene", destination), (via, gate, True)]
            # Regress the changed entry values of an option through the
            # measured outputs of earlier options on that launch.
            pending = via
            while pending:
                requirements = cards[pending]["start"]
                pending = next(
                    (
                        op
                        for op in reversed(list(previous))
                        if origins[op] == origins[via]
                        and int(op[1:]) < int(pending[1:])
                        and any(
                            cards[op]["measured"].get(key) == goal and goal is not None
                            for key, goal in requirements.items()
                        )
                    ),
                    None,
                )
                if pending:
                    key, value = max(
                        previous[pending],
                        key=lambda item: (
                            item[0].startswith(".:"),
                            item[0] not in oscillating,
                            len({origins[k] for k, c in cards.items() if c["measured"].get(item[0]) == item[1]}),
                        ),
                    )
                    chain.append((pending, key, value))
            chain.reverse()
            routes.append(dict(steps=chain, source_match=origins[via] == state["scene"], partial=via != producer))
    return routes, cards, ops


def reinforce(route, cards, records, contract, keys):
    """Backchain a depleted counter to a measured producer, then to its cost.

    Propose one additional batch of the demonstrated size. Never infer
    affordability or production from a label: both require a live read.
    """
    if not route["partial"]:
        return
    parts = {f"S{i+1}": part for i, part in enumerate(fragments(records))}
    for index in reversed(range(1, len(route["steps"]) - 1)):
        current, following = [cards[s[0]] for s in route["steps"][index : index + 2]]
        depleted = {
            key
            for key, start in following["start"].items()
            if evidence._number(start)
            and evidence._number(following["measured"].get(key))
            and following["measured"][key] < start
        }
        for row in parts[route["steps"][index][0]]:
            if row["kind"] != "button":
                continue
            action = row["keys"][0]
            count = current["controls"][action]
            gains = [key for key in depleted if row["delta"].get(key, 0) > 0]
            costs = [key for key, n in row["delta"].items() if key.startswith(".:") and n < 0]
            if count < 2 or len(gains) != 1 or len(costs) != 1 or gains[0] not in current["start"]:
                continue
            resource, output = costs[0], gains[0]
            cost = -row["delta"][resource]
            reserve = cost * 2 * count
            if reserve <= current["start"][resource]:
                continue
            # Find an untested operation whose documented mechanic mentions the deficit.
            unused = keys - {k for r in records for k in r["keys"]}
            candidates = {}
            for line, text in enumerate(contract.lines, 1):
                words = behavior._words(text)
                if (
                    text.count("|") < 3
                    or not contract.planning_line(line)
                    or not words & behavior._words(resource)
                ):
                    continue
                subject = behavior._words(text.strip().strip("|").split("|")[0])
                for key in unused:
                    if any(w.startswith(stem) for stem in behavior._words(key) for w in subject):
                        candidates.setdefault(key, line)
            if len(candidates) == 1:
                support, line = next(iter(candidates.items()))
                return dict(
                    index=index,
                    line=line,
                    resource=resource,
                    load=cost * count,
                    margin=cost,
                    support=support,
                    output=output,
                    amount=current["start"][output] + count * row["delta"][output],
                    action=action,
                    count=count,
                    settle=current["duration"],
                )
