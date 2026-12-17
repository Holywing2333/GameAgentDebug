"""Candidate-scoped evidence journal and bounded lookup of editable locations."""

from dataclasses import asdict, dataclass
import hashlib
import heapq
import json
import os

from . import evidence
from .graph_sources import relative
from .protocol import decode_action
from .replay import coordinate


DESCRIPTION = (
    'args {check_index?,observation_id?,path?,object?,property?,limit?}. Returns up to four locations. '
    'Follow recorded gameplay evidence to '
    'serialized owners, Blueprint pins, or source lines. Use a frozen check index, observation ID, or visible asset path '
    'and its native object ID. Populate the graph with read/inspect, trace_property, bp_graph, and '
    'native replays such as godot_replay or ue_replay when available. Querying runs no engine. '
    'Returned locations are candidates to verify.'
)
MAX_BATCHES = 96
MAX_NODES = 320
MAX_VISITED = 160
MAX_DEPTH = 6
CANDIDATE_KINDS = {"declaration", "guard_rule", "pin", "source_line"}


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def request_key(spec):
    """Ignore which field a check selects when identifying its tool invocation."""
    return (spec["tool"], _encode(spec["args"]))


class _SourceHistory:
    """Share a bounded window of active numbered reads across the dialogue."""

    def __init__(self):
        self.remaining = 7600
        self.shown = {}

    def page(self, batch, *, latest, batched):
        # A read batch may have ended in the middle of a line. Never restore
        # additional lines the role did not receive, even from the same event.
        text = batch.material
        if batched and len(text) > 5000:
            text = text[:5000].rpartition("\n")[0]
        header, _, body = text.partition("\n")
        if not header.startswith("[") or not header.endswith(" lines]"):
            return None
        path, = batch.depends_on
        shown = self.shown.setdefault((batch.revision, path), {})
        lines = body.splitlines()
        if latest:
            shown.update(dict.fromkeys(lines, batch.event))
            return None
        # Walk newest first. For long pages retain the body and tail rather
        # than repeatedly paying for declarations at the start of the file.
        covered = {shown[line] for line in lines if line in shown}
        kept = []
        room = min(self.remaining, 4400) - len(_encode(header))
        for line in reversed(lines):
            if line in shown:
                continue
            cost = len(_encode(line))
            if cost > room:
                break
            room -= cost
            kept.append(line)
            shown[line] = batch.event
        result = {}
        if kept:
            result["excerpt"] = "\n".join([header, *reversed(kept)])
            self.remaining -= len(_encode(result["excerpt"]))
        if covered:
            result["also_in_events"] = sorted(covered)
        if len(kept) < len(lines):
            result["partial"] = True
        return result


def replay_excerpt(row, *, limit=1250, saved=None):
    """Retain measured replay facts with their original slots, never planned inputs."""
    def mapping(value):
        return value if isinstance(value, dict) else {}

    def rows(value):
        return value if isinstance(value, list) else []

    meta = mapping(row.get("replay_readback"))
    try:
        data = mapping(json.loads(row.get("output", "")))
    except (TypeError, ValueError):  # Batch clipping can split the JSON.
        data = {}
    saved = saved or {}
    timing = mapping(data.get("replay_timing")) or mapping(meta.get("replay_timing"))
    brief = {k: v for k, v in saved.items() if k != "samples"}
    brief.update({k: meta[k] for k in ("observation_id", "tool", "calibration", "input_sample_count")
                  if meta.get(k) is not None and evidence._scalar(meta[k])})
    for key in ("physics_ticks", "ticks_per_second", "game_seconds"):
        if evidence._number(timing.get(key)):
            brief["end_tick" if key == "physics_ticks" else key] = timing[key]
    # Declared actions and cumulative coverage include keys never pressed in this replay.
    actions = data.get("dispatched")
    if isinstance(data.get("input_events"), list):
        actions = [a for event in data["input_events"] for a in rows(mapping(event).get("actions"))]
    if isinstance(actions, list):
        brief["dispatched"] = []
        for name in sorted({a for a in actions if isinstance(a, str) and a}):
            if len(_encode([*brief["dispatched"], name])) > min(240, limit // 3):
                brief["more_actions"] = True
                break
            brief["dispatched"].append(name)

    by_slot = {r["sample"]: r for r in saved.get("samples", [])}
    by_slot.update({int(i): mapping(r) for i, r in mapping(data.get("excerpt_by_original_slot")).items()
                    if i.isdecimal() and len(i) <= 10})
    by_slot.update((i, mapping(r)) for i, r in enumerate(rows(data.get("observations"))))
    for sample in rows(meta.get("samples")):
        i = mapping(sample).get("sample")
        if type(i) is int and i >= 0 and "value" in sample:
            by_slot[i] = sample
    slots = sorted(i for i, r in by_slot.items() if "error" not in r and
                   (("value" in r and evidence._scalar(r["value"])) or r.get("detail_omitted")))
    if slots and type(tick := by_slot[slots[-1]].get("physics_tick")) is int:
        brief["last_observed_tick"] = tick
        if brief.get("end_tick", tick) > tick:
            brief["unobserved_tail_ticks"] = brief["end_tick"] - tick
    if any("error" in r for r in by_slot.values()):
        brief["partial_observations"] = True
    if not brief and not slots:
        return {}
    if "evidence_event" in row:
        brief.setdefault("observation_id", row["evidence_event"])
    brief["samples"] = []
    fields = ("step", "node", "property", "physics_tick", "game_seconds", "scene_epoch", "value",
              "after_input", "observed", "checkpoint", "detail_omitted")
    for i in reversed(slots[-8:]):
        item = {"sample": i, **{k: by_slot[i][k] for k in fields if k in by_slot[i]}}
        room = limit - len(_encode(brief)) - 1
        if len(_encode(item)) > limit // 2 or (not brief["samples"] and len(_encode(item)) > room):
            # Never present a clipped value or address as a measured literal.
            item = {"sample": i, "physics_tick": item.get("physics_tick"), "detail_omitted": True}
        if len(_encode(item)) > room:
            break
        brief["samples"].insert(0, item)
    return brief


def compact_arguments(handoff):
    """Deduplicate replay arguments in model handoffs and keep the audit lossless."""
    plan = handoff.get("diagnosis")
    # Advisory roles can receive only a diagnostic summary. They have no
    # requests to compact. A previously compacted handoff is already complete.
    if not isinstance(plan, dict) or "tool_requests" in plan or not ("checks" in plan or "probes" in plan):
        return handoff, 0
    requests, refs = [], {}
    shortened = plan.copy()
    for name in ("checks", "probes"):
        if name not in plan:
            continue
        rows = []
        for spec in plan[name]:
            key = request_key(spec)
            if key not in refs:
                refs[key] = len(requests)
                requests.append({"tool": spec["tool"], "args": spec["args"]})
            rows.append({k: v for k, v in spec.items() if k != "args"} | {"args_ref": refs[key]})
        shortened[name] = rows
    shortened["tool_requests"] = requests
    saved = len(_encode(plan)) - len(_encode(shortened))
    return ({**handoff, "diagnosis": shortened}, saved) if saved > 0 else (handoff, 0)


def _preview(value, depth=0):
    if isinstance(value, str):
        return value[:512]
    if depth >= 2 and isinstance(value, (dict, list)):
        return str(type(value).__name__)
    if isinstance(value, dict):
        return {key[:80]: _preview(item, depth + 1) for key, item in list(value.items())[:12]}
    if isinstance(value, list):
        return [_preview(item, depth + 1) for item in value[:12]]
    return value


@dataclass(frozen=True)
class Node:
    id: str
    kind: str
    label: str
    data: dict


@dataclass(frozen=True)
class Link:
    src: str
    relation: str
    dst: str
    event: int
    cost: int = 1
    reverse: bool = False


class Batch:
    """Collected facts from one logged observation. Adapters fill it before retention."""

    def __init__(self, event, request, revision, source):
        self.event, self.request, self.revision = event, request, revision
        self.tool = request[0]
        self.kind, self.runtime = source.kind, source.runtime
        self.nodes, self.links, self.selectors = {}, [], {}
        self.depends_on, self.watch_suffixes = set(), set()
        # Local material disappears together with the observation on invalidation.
        # Keep it out of graph exports and compact query results.
        self.material = None
        self.recorded_replay = None
        self.partial = False
        self.root = self.node("tool_result", [event], self.tool, observed_revision=revision)

    def node(self, kind, identity, label, **data):
        key = hashlib.sha256(_encode([kind, *identity]).encode()).hexdigest()[:24]
        if key not in self.nodes and len(self.nodes) >= MAX_NODES:
            self.partial = True
            return None
        props = self.nodes[key].data.copy() if key in self.nodes else {}
        props.update({k: _preview(v) for k, v in data.items()})
        self.nodes[key] = Node(key, kind, label[:160], props)
        return key

    def link(self, src, relation, dst, *, cost=1, reverse=False):
        if src and dst and len(self.links) < MAX_NODES * 2:
            self.links.append(Link(src, relation, dst, self.event, cost, reverse))


@dataclass(frozen=True)
class Check:
    index: int
    event: int | None
    destination: str | None
    purpose: str
    matched: bool | None
    expect: object

    @property
    def id(self):
        return f"check-{self.index}"


@dataclass(frozen=True)
class Checkpoint:
    revision: int
    batches: dict
    checks: dict


class EvidenceGraph:
    def __init__(self, extractors):
        self.extractors = extractors.copy()
        self.revision = self._serial = 0
        self.batches, self.checks = {}, {}
        self.counts = {"indexed_reads": 0, "unparsed_reads": 0, "queries": 0, "restores": 0,
                       "shared_argument_chars": 0, "compacted_result_chars": 0}

    def capture(self, workspace, spec, output, event):
        source = self.extractors.get(spec["tool"])
        if source is None:
            return
        batch = Batch(event, request_key(spec), self.revision, source)
        try:
            source.extract(workspace, spec["args"], output, batch)
            if source.runtime and len(output) > 5000:
                # Preserve a bounded summary before batch clipping can split the JSON.
                batch.recorded_replay = replay_excerpt({"output": output, "evidence_event": event,
                                                       "replay_readback": {"tool": batch.tool}}, limit=900)
        except (TypeError, ValueError, KeyError, IndexError, AttributeError, OSError, RecursionError):
            self.counts["unparsed_reads"] += 1
            return
        self.batches[event] = batch
        self.counts["indexed_reads"] += 1
        if len(self.batches) > MAX_BATCHES:
            needed = {check.event for check in self.checks.values()}
            self.batches.pop(next(key for key in self.batches if key not in needed))

    def bind_checks(self, rows, event_ids):
        self.checks.clear()
        for index, row in enumerate(rows):
            spec = row["check"]
            event = event_ids.get(request_key(spec))
            batch = self.batches.get(event)
            destination = None
            if batch is not None:
                destination = batch.selectors.get(spec.get("select")) or batch.root
            self.checks[index] = Check(index, event, destination, spec["purpose"], row["matched"],
                                       _preview(spec["expect"]))

    def invalidate(self, path):
        """After an authorized write begins, behavior must be measured again."""
        self._serial += 1
        self.revision = self._serial
        self.checks.clear()
        if path is None:  # Extension with an unknown write footprint.
            self.batches.clear()
            return
        name = os.path.normcase(path)
        self.batches = {
            event: batch for event, batch in self.batches.items()
            if not batch.runtime and all(name != os.path.normcase(dep) for dep in batch.depends_on)
            and not any(path.casefold().endswith(suffix) for suffix in batch.watch_suffixes)
        }

    def checkpoint(self):
        return Checkpoint(self.revision, self.batches.copy(), self.checks.copy())

    def restore(self, checkpoint):
        """Reactivate evidence only after the workspace restored those exact bytes."""
        self.revision = checkpoint.revision
        self.batches = checkpoint.batches.copy()
        self.checks = checkpoint.checks.copy()
        self.counts["restores"] += 1

    def compact_history(self, history):
        """Retain the latest result and trade old listings for distinct lines of live code."""
        sources = _SourceHistory()

        def excerpt(row, spec, *, batched):
            if not isinstance(row, dict):
                return row
            tool = spec.get("tool") if isinstance(spec, dict) else None
            if type(row.get("evidence_event")) is not int:
                if not latest and tool == "list" and row.get("ok") and len(row.get("output", "")) > 600:
                    lines = row["output"].splitlines()
                    return {"ok": True, "partial": True,
                            "excerpt": "\n".join([lines[0][:220], "...", lines[-1][-220:]])}
                return row
            batch = self.batches.get(row["evidence_event"])
            base = {k: row[k] for k in ("ok", "evidence_event", "observed_revision") if k in row}
            if batch is None and (tool == "read" or row.get("observed_revision") != self.revision):
                return {**base, "inactive": True}
            if batch and batch.kind == "source" and batch.material and len(batch.depends_on) == 1:
                page = sources.page(batch, latest=latest, batched=batched)
                if page is not None:
                    return {**base, **page}
            if latest or "output" not in row:
                return row
            threshold = 1000 if batched else 2000
            if "replay_readback" in row or (batch and batch.runtime):
                if len(_encode(row)) <= threshold:
                    return row
                brief = replay_excerpt(row, limit=min(1250, threshold - 100),
                                       saved=batch.recorded_replay if batch else None)
                if brief:
                    return {**base, "replay_readback": brief}
            if not isinstance(row["output"], str) or len(row["output"]) <= threshold:
                return row
            return {**base, "excerpt": row["output"][:400]}

        for i in range(len(history)-1, 0, -2):
            latest = i == len(history)-1
            message = history[i]
            content = message.get("content", "")
            if not content.startswith("{"):
                continue
            try:
                result = json.loads(content)
            except json.JSONDecodeError:
                continue
            try:
                action, _ = decode_action(history[i-1].get("content", ""))
            except ValueError:
                action = {}
            if isinstance(result.get("reads"), list):
                specs = action.get("reads", [])
                rows = result["reads"].copy()
                for j in reversed(range(len(rows))):
                    spec = specs[j] if isinstance(specs, list) and j < len(specs) else {}
                    rows[j] = excerpt(rows[j], spec, batched=True)
                compact = {**result, "reads": rows}
            else:
                compact = excerpt(result, action, batched=False)
            if compact == result:
                continue
            summary = _encode(compact)
            self.counts["compacted_result_chars"] += max(0, len(content) - len(summary))
            message["content"] = summary

    def compare_changes(self, checkpoint, indices):
        """Separate the exact checked sample from the first divergence on its subject."""
        first, triggers = [], []
        for index in indices:
            old_check, new_check = checkpoint.checks.get(index), self.checks.get(index)
            if old_check is None or new_check is None:
                continue
            old = checkpoint.batches.get(old_check.event)
            new = self.batches.get(new_check.event)
            if old is None or new is None or old.request != new.request or not new.runtime:
                continue
            focus = new.nodes.get(new_check.destination)
            if focus is None or focus.kind != "observation":
                continue

            # Selectors follow replay order, including repeated reads of the same
            # property in one step. Never attribute a later change to this check.
            earliest = None
            for selector, key in new.selectors.items():
                left, right = old.nodes.get(old.selectors.get(selector)), new.nodes.get(key)
                if left and right and left.kind == right.kind == "observation":
                    a, b = left.data, right.data
                    if (a["object"] == b["object"] == focus.data["object"]
                            and a["path"] == b["path"] == focus.data["path"]
                            and a["step"] == b["step"] and a["property"] == b["property"]
                            and coordinate(a) is not None and coordinate(a) == coordinate(b)
                            and _encode(a["value"]) != _encode(b["value"])):
                        delta = {"check_index": index, "object": b["object"], "step": b["step"],
                                 "property": b["property"], "before": a["value"], "after": b["value"],
                                 "before_event": old.event, "after_event": new.event, "select": selector,
                                 "before_tick": a["physics_tick"], "after_tick": b["physics_tick"]}
                        earliest = earliest or delta
                        if key == new_check.destination and left.id == old_check.destination:
                            triggers.append(delta)
                if key == new_check.destination:
                    break
            if earliest:
                first.append(earliest)
        return first, triggers

    def changes(self, checkpoint, indices):
        """Return the earliest aligned change for callers requesting only context."""
        return self.compare_changes(checkpoint, indices)[0]

    def _view(self):
        nodes, links = {}, []
        for batch in self.batches.values():
            for key, node in batch.nodes.items():
                if key in nodes:
                    node = Node(key, node.kind, node.label, nodes[key].data | node.data)
                nodes[key] = node
            links.extend(batch.links)
        for check in self.checks.values():
            nodes[check.id] = Node(check.id, "check", f"{check.purpose} check {check.index}",
                                   {"matched": check.matched, "expect": check.expect, "check_index": check.index})
            if check.destination in nodes:
                links.append(Link(check.id, "reads", check.destination, check.event))
        return nodes, links

    def _contrast(self, check, nodes):
        """Compare siblings observed in the same replay phase and relative engine tick."""
        target = nodes.get(check.destination) if check else None
        if not target or target.kind != "observation" or check.matched is not False:
            return [], 0
        batch = self.batches.get(check.event)
        if not batch:
            return [], 0
        values = {}
        for node in batch.nodes.values():
            if node.kind == "observation":
                values.setdefault((node.data["object"], node.data["property"]), []).append(node)
        result, incomparable = [], 0
        left = target.data["object"]
        for peer in self.checks.values():
            right = nodes.get(peer.destination)
            if (peer.event != check.event or peer.matched is not True or _encode(peer.expect) != _encode(check.expect)
                    or not right or right.kind != "observation" or right.data["property"] != target.data["property"]
                    or right.data["object"] == left):
                continue
            point = coordinate(target.data)
            if point is None or coordinate(right.data) != point:
                incomparable += 1
                continue
            for (actor, prop), observations in values.items():
                others = values.get((right.data["object"], prop), [])
                if actor != left or prop == target.data["property"] or not others:
                    continue
                here = [row for row in observations if coordinate(row.data) == point]
                there = [row for row in others if coordinate(row.data) == point]
                if len(here) != 1 or len(there) != 1:
                    incomparable += 1
                    continue
                a, b = here[0], there[0]
                if _encode(a.data["value"]) == _encode(b.data["value"]):
                    continue
                result.append({"event": check.event, "path": a.data["path"], "property": prop,
                               "failing": {key: a.data[key] for key in ("object", "step", "value")},
                               "passing": {key: b.data[key] for key in ("object", "step", "value")}})
                if len(result) == 3:
                    return result, incomparable
        return result, incomparable

    @staticmethod
    def _walk(roots, links):
        adjacent = {}
        for link in links:
            adjacent.setdefault(link.src, []).append((link.dst, link))
            if link.reverse:
                adjacent.setdefault(link.dst, []).append((link.src, link))
        pending = [(0, 0, node) for node in roots]
        heapq.heapify(pending)
        distances = {node: (0, 0) for node in roots}
        parents = {}
        visited = set()
        while pending and len(visited) < MAX_VISITED:
            cost, depth, node = heapq.heappop(pending)
            if node in visited or distances[node] != (cost, depth):
                continue
            visited.add(node)
            if depth == MAX_DEPTH:
                continue
            for other, link in adjacent.get(node, []):
                distance = (cost + link.cost, depth + 1)
                if other not in distances or distance < distances[other]:
                    distances[other] = distance
                    parents[other] = (node, link)
                    heapq.heappush(pending, (*distance, other))
        return visited, distances, parents

    def _seeds(self, nodes, check_index, event, path, owner, prop):
        if check_index is not None:
            found = self.checks.get(check_index)
            return ([found.id], found) if found else ([], None)
        if event is not None:
            batch = self.batches.get(event)
            return ([batch.root] if batch else []), None
        if path is not None:
            roots = [
                node.id for node in nodes.values() if node.data.get("path") == path
                and (owner is None or node.data.get("object") == owner)
                and (prop is None or node.data.get("property") == prop)
            ]
            return roots[:12], None
        failed = next((check for check in self.checks.values() if check.matched is False), None)
        if failed is not None:
            return [failed.id], failed
        last = next(reversed(self.batches.values()), None)
        return ([last.root] if last else []), None

    def locate(self, *, check_index=None, event=None, path=None, owner=None, prop=None, limit=3):
        nodes, links = self._view()
        roots, check = self._seeds(nodes, check_index, event, path, owner, prop)
        contrasts, incomparable = self._contrast(check, nodes)
        differences = {(row["path"], row["failing"]["object"], row["property"]) for row in contrasts}
        visited, distances, parents = self._walk(roots, links)
        paths = []
        for key in visited:
            location = nodes[key]
            if location.kind not in CANDIDATE_KINDS:
                continue
            support, cursor, has_contrast = [], key, False
            while cursor in parents:
                previous, link = parents[cursor]
                src, dst = nodes[link.src], nodes[link.dst]
                s = nodes[previous].data
                has_contrast |= (s.get("path"), s.get("object"), s.get("property")) in differences
                support.append({"from": src.label, "relation": link.relation, "to": dst.label, "event": link.event})
                cursor = previous
            rank = distances[key][0] - (2 if has_contrast else 0)
            paths.append((rank, key, {"kind": location.kind, **location.data,
                                      "evidence_path": list(reversed(support))}))
        result = {"revision": self.revision, "check_index": check.index if check else check_index,
                  "matched": check.matched if check else None, "contrast": contrasts,
                  "locations": [row for _, _, row in sorted(paths)[:limit]],
                  "partial": len(visited) >= MAX_VISITED or any(b.partial for b in self.batches.values())}
        if incomparable:
            result["incomparable_pairs"] = incomparable
        if event is not None:
            result.update(observation_id=event, observation_available=event in self.batches)
        known_owners = {link.src for link in links if link.relation == "declared_at"}
        for node in nodes.values():
            data = node.data
            if (node.kind == "state" and node.id not in known_owners
                    and (data["path"], data["object"], data["property"]) in differences):
                result["untraced_property"] = data
                break
        return result

    def query(self, workspace, args, timeout):
        unknown = args.keys() - {"check_index", "observation_id", "path", "object", "property", "limit"}
        if unknown:
            raise ValueError(f"Unexpected query fields: {sorted(unknown)}")
        index, event, limit = args.get("check_index"), args.get("observation_id"), args.get("limit", 3)
        if any(type(value) is not int or value < 0 for value in (index, event) if value is not None):
            raise ValueError("check_index and observation_id require non-negative integers")
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        limit = min(limit, 4)
        if any(not isinstance(args[k], str) for k in ("path", "object", "property") if k in args):
            raise ValueError("path, object and property must be strings")
        if "path" not in args and ("object" in args or "property" in args):
            raise ValueError("object and property filters require a path")
        if sum((index is not None, event is not None, "path" in args)) > 1:
            raise ValueError("Use one query root: check_index, observation_id, or path")
        scope = relative(workspace, args["path"]) if "path" in args else None
        self.counts["queries"] += 1
        result = self.locate(check_index=index, event=event, path=scope, owner=args.get("object"),
                             prop=args.get("property"), limit=limit)
        return _encode(result)

    def focus(self, indices=(), *, historical=False):
        if not indices:
            indices = [check.index for check in self.checks.values() if check.matched is False]
        result = {"revision": self.revision, "checks": []}
        if historical:
            result["historical"] = True
        for index in indices[:2]:
            found = self.locate(check_index=index, limit=2)
            for row in found["locations"]:
                row.pop("evidence_path")
                if historical:
                    row.pop("anchor", None)
                    row.pop("version", None)
            result["checks"].append(found)
        return result

    def recent_reads(self, context=""):
        """Carry small readbacks from active facts even before a check is bound."""
        node_types = {"runtime": "observation", "ownership": "declaration", "blueprint": "blueprint_node"}
        recent = {}
        source_paths = set()
        for batch in reversed(self.batches.values()):
            if batch.kind == "source" and context and len(source_paths) < 2:
                path = next(iter(batch.depends_on), None)
                if path and path in context and path not in source_paths:
                    lines = [{**row.data, "text": row.label} for row in batch.nodes.values()
                             if row.kind == "source_line"][:6]
                    if lines:
                        source_paths.add(path)
                        recent[("source", path)] = {"observation_id": batch.event, "tool": batch.tool,
                                                    "observed_revision": batch.revision, "facts": lines}
                continue
            if batch.kind not in node_types:
                continue
            facts = [row.data for row in batch.nodes.values() if row.kind == node_types[batch.kind]]
            if not facts:
                continue
            key, sample = batch.kind, facts[:4]
            if batch.runtime:
                # Preserve both same-tick readings and replays spanning physics ticks.
                ticks = {row["physics_tick"] for row in facts if row.get("physics_tick") is not None}
                key = (batch.kind, len(ticks) > 1)
                if len(facts) > 4:
                    sample = facts[:2] + facts[-2:]
            if key not in recent:
                recent[key] = {"observation_id": batch.event, "tool": batch.tool,
                               "observed_revision": batch.revision, "facts": sample}
        return list(recent.values())

    def export(self):
        nodes, links = self._view()
        origins = [{"event": b.event, "tool": b.tool, "source": b.kind, "observed_revision": b.revision,
                    "depends_on": sorted(b.depends_on)} for b in self.batches.values()]
        return {"schema": 1, "revision": self.revision, "origins": origins,
                "nodes": [asdict(node) for node in nodes.values()], "links": [asdict(link) for link in links],
                "checks": [asdict(check) for check in self.checks.values()]}
