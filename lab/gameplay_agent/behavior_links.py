"""Join action observations to live source reads. Hints have no check authority."""

from collections import defaultdict
import re

from .evidence import _signature, replay_match
from .role_handoff import _lines


# Only a direct, named input and simple boolean conjunctions can suggest an
# enabling action. Do not infer how to satisfy arbitrary code or read the RHS
# as a desired property value.
_PRESS = re.compile(
    r"""(?:Input|event)\.(?:is_action_(?:just_)?pressed|IsAction(?:Just)?Pressed|GetButton(?:Down)?)"""
    r"""\s*\(\s*&?["']([^"']{1,96})["']\s*\)""")
_FIELD = r"(?:(?:this|self)\.)?([A-Za-z_]\w*)"
_TEST = re.compile(r"(?:(not\s+|!)\s*)?" + _FIELD + r"(?:\s*(==|!=)\s*(true|false))?")
_BOUND = re.compile(_FIELD + r"\s*(>=|<=|==)\s*(-?\d+(?:\.\d+)?)")
_SCENE = re.compile(r"""get_tree\(\)\.change_scene_to_file(?:\.call_deferred)?\(\s*["'](res://[^"']+)["']\s*\)""")
_WRITE = re.compile(_FIELD + r"\s*(?:[-+*/|&^]?=(?!=|>)|\+\+|--)")
_DECLARE = re.compile(r"(?:(?:@\w+|public|private|protected|static|export)\s+)*"
                      r"(?:var|bool|int|float|string|double)\s+(\w+)")
_CONDITION = re.compile(r"(?:if|elif|else\s+if)\b(.*)")


def _condition(text, line, aliases):
    """Refuse disjunctions, negated input, nested expressions and unknown receivers."""
    text = text.strip().rstrip(":{").strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    conditions = []
    for term in re.split(r"\band\b|&&", text):
        term = term.strip()
        if trigger := _PRESS.fullmatch(term):
            conditions.append({"action": trigger[1], "line": line})
        elif term in aliases:
            conditions.append({**aliases[term], "tested_at": line})
        elif bound := _BOUND.fullmatch(term):
            number = float(bound[3])
            if not -float("inf") < number < float("inf"):
                return []
            value = {">=": {"min": number}, "<=": {"max": number}, "==": number}[bound[2]]
            conditions.append({"field": bound[1], "line": line, "requires": value})
        elif (test := _TEST.fullmatch(term)) and test[2] not in {"true", "false"}:
            required = test[4] != "false"
            if test[3] == "!=":
                required = not required
            conditions.append({"field": test[2], "line": line, "requires": required != bool(test[1])})
        else:
            return []
    return conditions


def _source(path, lines, declarations):
    """Indentation is a lexical lead. Never connect separated read fragments."""
    stack = []
    previous = None
    local = set()
    aliases = {}
    for n in sorted(lines):
        text = lines[n][0].expandtabs(4)
        code = re.split(r"#|(?<!:)//", text.strip(), 1)[0].strip()
        if previous != n - 1:
            stack.clear()
            local.clear()
            aliases.clear()
        previous = n
        if not code or code == "{":
            continue
        depth = len(text) - len(text.lstrip())
        while stack and depth <= stack[-1][0]:
            stack.pop()
        if not depth:
            local.clear()
            aliases.clear()
        if declaration := _DECLARE.match(code):
            if depth and code.startswith("var "):
                local.add(declaration[1])
                if trigger := _PRESS.fullmatch(code.partition("=")[2].strip().rstrip(";")):
                    aliases[declaration[1]] = dict(action=trigger[1], line=n)
            else:
                declarations[declaration[1]].add(path)
            continue
        if guard := _CONDITION.fullmatch(code):
            test, _, inline = guard[1].partition(":")
            stack.append((depth, _condition(test, n, aliases)))
            if not inline.strip():
                continue
            code = inline.strip()
        destination = _SCENE.fullmatch(code)
        write = _WRITE.match(code)
        if write:
            aliases.pop(write[1], None)
        if (not write and not destination) or (write and write[1] in local) or any(not c for _, c in stack):
            continue
        field = "@scene" if destination else write[1]
        clauses = [part for _, clause in stack for part in clause]
        if write and (direct := _PRESS.fullmatch(code[write.end():].strip().rstrip(";"))):
            clauses.append({"action": direct[1], "line": n})
        inputs = [c for c in clauses if "action" in c]
        guards = [c for c in clauses if "field" in c]
        if write and not clauses and path in declarations.get(field, ()):
            # A displayed value may be derived from a different component. Preserve
            # its read dependencies as locations to inspect, never as an input rule.
            rhs = re.sub(r"""["'][^"']*["']""", "", code[write.end():])
            refs = list(dict.fromkeys(re.findall(r"\b[A-Za-z_]\w*(?:\.\w+)+", rhs)))
            if refs:
                yield dict(path=path, field=field, write_line=n, guards=[], reads=refs[:6],
                           source_events=[lines[n][1]])
        if not clauses or len(inputs) > 1 or any(g["field"] in local for g in guards):
            continue
        declarations[field].add(path)
        origin = {n, *(c["line"] for c in clauses)}
        origin.update(c["tested_at"] for c in inputs if "tested_at" in c)
        yield dict(path=path, field=field, write_line=n, guards=guards,
                   source_events=sorted({lines[i][1] for i in origin}),
                   **({"destination": destination[1]} if destination else {}),
                   **({"action": inputs[0]["action"], "input_line": inputs[0]["line"]} if inputs else {}))


def _goal(goal):
    return {key: value for key, value in goal.items() if ":" in key or not key.startswith("@")}


def _same(a, b):
    return isinstance(a, bool) == isinstance(b, bool) and a == b


class BehaviorLinks:
    """Evidence over the untouched revision only. No files or other runs are opened."""

    def __init__(self, graph):
        self.graph = graph
        self._signature = None
        self._seen = {}
        self._addresses = defaultdict(set)

    def _active(self):
        if self.graph is None or self.graph.revision != 0:
            return False
        batches = [b for b in self.graph.batches.values()
                   if b.revision == 0 and b.kind in ("source", "ownership")]
        signature = tuple(b.event for b in batches)
        if signature == self._signature:
            return True
        reads = defaultdict(list)
        self._owners = {}
        for batch in batches:
            if batch.kind == "source" and batch.material and len(batch.depends_on) == 1:
                reads[next(iter(batch.depends_on))].append(batch)
            elif batch.kind == "ownership":
                for edge in batch.links:
                    if edge.relation == "declared_at":
                        subject = batch.nodes[edge.src].data
                        address = subject["object"] + ":" + subject["property"]
                        target = batch.nodes[edge.dst].data
                        self._owners[target["path"], address] = dict(
                            observation_id=batch.event, line=target["line"], scene=subject["path"])
        self._paths = defaultdict(set)
        self._rules = []
        for path, pages in reads.items():
            lines = _lines(pages)
            for rule in _source(path, lines, self._paths):
                # Keep the actual expression. A bare attribute name loses
                # arithmetic and local operands that can change its meaning.
                rule["statement"] = lines[rule["write_line"]][0].strip()[:280]
                self._rules.append(rule)
        self._cached = None
        self._signature = signature
        return True

    def observe(self, before: dict, action: str, after: dict, event: int):
        if self._active() and before.get("@scene") == after.get("@scene"):
            key = (event, action, _signature(before), _signature(after))
            self._addresses[before.get("@scene")].update(before.keys() | after.keys())
            self._cached = None
            self._seen[key] = (event, action, before.copy(), after.copy())

    def signals(self) -> list[str]:
        if not self._active():
            return []
        names = [g["field"] for r in self._rules for g in r["guards"]]
        return list(dict.fromkeys(names + [r["field"] for r in self._rules]))

    def upstream(self, state, autoloads):
        """Suggest one readable operand per displayed scalar, never call game code."""
        if not self._active():
            return {}
        result = {}
        for rule in self._joined(state, state.get("@scene")):
            for ref in rule.get("reads", ()):
                owner, _, field = ref.partition(".")
                if "@autoload/" + owner not in autoloads:
                    continue
                if field.endswith(".get"):
                    # Only a literal dictionary key. Do not guess dynamic indices.
                    key = re.search(re.escape(ref) + r"""\(\s*["']([A-Za-z_]\w*)["']\s*[,)]""",
                                    rule["statement"])
                    if not key or not field[:-4].isidentifier():
                        continue
                    field = field[:-4] + "/" + key[1]
                elif not field.isidentifier() or re.search(re.escape(ref) + r"\s*\(", rule["statement"]):
                    continue
                result.setdefault(rule["key"], f"@autoload/{owner}:{field}")
        return result

    def _address(self, path, field, keys, scene):
        """Name-only hints require uniqueness on both sides of the join."""
        known = keys.keys() | self._addresses.get(scene, set())
        candidates = [k for k in known if k.rpartition(":")[2] == field]
        exact = []
        for key in candidates:
            if owner := self._owners.get((path, key)):
                if not scene or (isinstance(scene, str) and
                                 ("/" + owner["scene"]).endswith("/" + scene.removeprefix("res://"))):
                    exact.append(key)
        if len(exact) == 1 and exact[0] in keys:
            return exact[0]
        if len(candidates) == 1 and candidates[0] in keys and self._paths.get(field, {path}) == {path}:
            if not any(k == candidates[0] or (p == path and k.rpartition(":")[2] == field)
                       for p, k in self._owners):
                return candidates[0]

    def _joined(self, keys, scene):
        for rule in self._rules:
            path = rule["path"]
            address = "@scene" if "destination" in rule else self._address(path, rule["field"], keys, scene)
            if not address:
                continue
            blocked, missing, guards = False, False, []
            for guard in rule["guards"]:
                key = self._address(path, guard["field"], keys, scene)
                if key and address != "@scene" and key.rpartition(":")[0] != address.rpartition(":")[0]:
                    key = None  # A local guard cannot read another receiver by bare name.
                value = keys.get(key)
                match = replay_match(value, guard["requires"])
                if match is None:
                    missing = True
                elif not match:
                    blocked = True
                guards.append({**guard, "key": key, **({"before": value} if key in keys else {})})
            readiness = "blocked" if blocked else "unknown" if missing else "consistent"
            yield dict(**{k: v for k, v in rule.items() if k != "guards"}, key=address,
                       owner=self._owners.get((path, address), "unique_name_hint"),
                       guards=guards, guard_snapshot=readiness)

    def _observations(self):
        if self._cached is None:
            self._cached = []
            for event, action, before, after in self._seen.values():
                keys = dict.fromkeys(after)
                keys.update(before)
                for rule in self._joined(keys, before.get("@scene")):
                    key = rule["key"]
                    if "action" in rule and action not in (rule["action"], "hold:" + rule["action"]):
                        continue
                    change = "missing"
                    if key in before and key in after:
                        change = "unchanged" if _same(before[key], after[key]) else "changed"
                    entry = dict(observation_id=event, action=action, scene=before.get("@scene"),
                                 change=change, **{k: rule[k] for k in
                                 ("path", "write_line", "key", "guard_snapshot", "guards")})
                    if key in before:
                        entry["before"] = before[key]
                    if key in after:
                        entry["after"] = after[key]
                    self._cached.append(entry)
        return self._cached

    @staticmethod
    def _focus(rules, goals):
        """Walk backwards through literal guards, without inventing a forward route."""
        direct = [r for r in rules if not goals or r["key"] in goals]
        focused = direct.copy()
        for row in focused:
            for guard in row["guards"]:
                if replay_match(guard.get("before"), guard["requires"]) is True:
                    continue
                for source in rules:
                    if (source["path"] == row["path"] and source["key"] == guard["key"]
                            and source not in focused):
                        focused.append(source)
        return focused

    def candidates(self, fields, actions, *, sources=None):
        """Possible writers with resolvable guards, never asserted effects or desired values."""
        if not self._active():
            return []
        candidates = []
        for row in self._joined(fields, fields.get("@scene")):
            if sources and row["path"] not in sources:
                continue
            if row.get("action") not in actions and not ("destination" in row and "action" not in row):
                continue
            if not all(g["key"] for g in row["guards"]):
                continue
            candidates.append(dict(signal=row["key"], action=row.get("action"),
                                   requires={g["key"]: g["requires"] for g in row["guards"]},
                                   **({"destination": row["destination"]} if "destination" in row else {}),
                                   source_events=row["source_events"]))
        return candidates

    def advice(self, state: dict, goal: dict, actions: list[str], *, follow=True) -> dict[str, float]:
        if not self._active():
            return {}
        goals = _goal(goal)
        if goal and not goals:
            return {}
        pending = {key: v for key, v in goals.items()
                   if key not in state or replay_match(state[key], v) is not True}
        if goals and not pending:
            return {}
        scene = state.get("@scene")
        rules = list(self._joined({**dict.fromkeys(goals), **state}, scene))
        available = set(actions)
        scores = {}
        direct = [r for r in rules if not pending or r["key"] in pending]
        for row in self._focus(rules, pending) if follow else direct:
            if "action" not in row:
                continue
            # A held press uses the same control but has its own measured effects.
            for skill in (row["action"], "hold:" + row["action"]):
                if skill not in available:
                    continue
                score = {"consistent": 0.7, "blocked": 0.1, "unknown": 0.35}[row["guard_snapshot"]]
                for sample in reversed(self._observations()):
                    if (sample["action"] == skill and sample["key"] == row["key"]
                            and sample["path"] == row["path"] and sample["scene"] == scene
                            and sample["write_line"] == row["write_line"] and sample["guards"] == row["guards"]
                            and sample["change"] != "missing"):
                        score *= 0.5 if sample["change"] == "unchanged" else 1.25
                        break
                scores[skill] = max(scores.get(skill, 0.0), score)
        return scores

    def brief(self, goal: dict) -> dict:
        if not self._active() or not self._rules:
            return {}
        goals = _goal(goal)
        rows = []
        for rule in self._rules:
            matches = [s for s in self._observations()
                       if s["path"] == rule["path"] and s["write_line"] == rule["write_line"]]
            if not matches:
                continue
            sample = matches[-1]
            evidence = []
            for change in ("unchanged", "changed", "missing"):
                latest = next((s for s in reversed(matches) if s["change"] == change
                               and s["key"] == sample["key"] and s["scene"] == sample["scene"]), None)
                if latest:
                    evidence.append({k: v for k, v in latest.items() if k not in ("key", "path", "write_line")})
            rows.append({**rule, "key": sample["key"], "guards": sample["guards"],
                         "owner": self._owners.get((rule["path"], sample["key"]), "unique_name_hint"),
                         "observations": evidence})
        if not rows:
            return {}
        rows.sort(key=lambda r: r["observations"][0]["change"] != "unchanged")
        relevant = self._focus(rows, goals) or rows
        return {"links": relevant[:4], "scope": "Pre-edit lexical leads and sampled effects only. "
                "A guard snapshot cannot prove execution. Recheck the receiver and outcome."}

    def export(self) -> dict:
        active = self._active()
        return dict(schema=1, enabled=active, revision=0, rules=self._rules if active else [],
                    owners=[dict(path=p, key=k, **v) for (p, k), v in self._owners.items()] if active else [],
                    observations=self._observations() if active else [])
