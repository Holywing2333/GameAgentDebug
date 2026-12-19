"""Ground replay skills in declared player controls and an observed launch."""
from dataclasses import dataclass
import json
import math

from . import approach, behavior, evidence, temporal
from .godot import MAX_MONITORS, MAX_READS
from .replay import MAX_STEP_FRAMES, normalize_steps


def addresses(data):
    for node, fields in data.get("scene_properties", {}).items():
        for name in fields:
            yield f"{node}:{name}"


def scope(row):
    args = row.spec["args"]
    data = json.loads(row.output)
    return (row.spec["tool"], data.get("resolved_project", args.get("project", ".")),
            data.get("resolved_scene", args.get("scene")))


def reading_key(sample):
    name = sample["property"]
    return name if name == "@scene" else sample["node"] + ":" + name


def state_at(row, step):
    samples = [s for s in row.samples.values() if s["step"] == step]
    state = {reading_key(s): s["value"] for s in samples if "value" in s and s["property"] not in
             ("@game_seconds", "@physics_tick", "name") and s["property"] not in behavior.GEOMETRY}
    if samples and samples[0].get("scene"):
        state["@scene"] = samples[0]["scene"]
    return state


def _read(key):
    if key == "@scene":
        return {"observe": key}
    node, field = key.rsplit(":", 1)
    return {"node": node, "observe": field}


def learned_gate(value):
    """Only for inferred replay gates. Engine JSON rounds fractional values.

    Never apply this envelope to a public goal, explicit predicate or check.
    """
    if type(value) is float and not value.is_integer():
        error = max(1.0, abs(value)) * 1e-14
        return {"min": value-error, "max": value+error}
    return value


@dataclass
class Trial:
    spec: dict
    actions: list
    checkpoints: list
    boundaries: list

    def measurements(self, row):
        data = json.loads(row.output)
        fired = {e["step"] for e in data["input_events"]}
        skipped = {e["step"] for e in data.get("skipped_steps", [])}
        aligned = {row.samples[i]["step"] for i in row.input_samples or ()}
        controls = self.spec["args"]["steps"]
        before = state_at(row, 0)
        for action, (start, end), step in zip(self.actions, self.boundaries, self.checkpoints, strict=True):
            if step not in aligned or any(i in skipped for i in range(start, end)):
                break
            if any(("input" in controls[i] or "steer" in controls[i]) and i not in fired for i in range(start, end)):
                break
            after = state_at(row, step)
            if not before or not after:
                break
            yield before, action, after
            before = after

    def first_elapsed(self, row):
        ticks = {s["step"]: s["physics_tick"] for s in row.samples.values()
                 if s.get("physics_tick") is not None}
        if 0 in ticks and self.checkpoints[0] in ticks:
            return ticks[self.checkpoints[0]] - ticks[0]


class SkillBook:
    """The adapter owns mechanics. The search layer sees opaque IDs."""

    def __init__(self, tool, launch, keys, hz, fields, *, compound):
        self.tool, self.launch, self.hz = tool, launch, hz
        self.compound = compound
        self.fields = list(dict.fromkeys(fields))
        self.catalog = tuple(self.fields)
        self.observed = {"@scene": launch["scene"]}
        self.parameters = {}
        self.launch_samples = {}
        self.focus = []
        self.keys = keys
        self.duration_variants = {"hold:" + k for k in keys} if compound else set()
        self.tap_frames = max(1, round(hz/6))
        self.options = {key: [{"input": [key], "frames": self.tap_frames}] for key in keys}
        self.navigation = None
        self.interval = None
        self.learned = []
        self.arrivals = {}
        self.extensions = {}
        self.windows = {}
        self.autoloads = ()
        self.expanded = False
        self.resampled = {}
        self.scene_lead = None
        self.levels = ()
        self.sources = {}
        self.bindings = {}
        self.motion_tests = {}
        self.isolated_controls = set()

    def refocus(self, row):
        """End-to-end body motion may suggest new sensors, never a per-input effect."""
        if not self.expanded or self.resampled:
            return []
        motion = json.loads(row.output).get("body_motion", {})
        if not motion or motion.get("before_epoch") != motion.get("after_epoch"):
            return []
        after = motion.get("after", {})
        moved = [k for k, v in motion.get("before", {}).items()
                 if "position" in v and k in after and "position" in after[k]
                 and v["position"] != after[k]["position"]]
        if len(moved) != 1:
            return []
        keys = [moved[0]+":global_position."+axis for axis in "xy"]
        if all(k in self.fields for k in keys):
            return []
        keep = list(dict.fromkeys(self.focus + [k for k in self.fields if k.startswith("@autoload/")]))
        if len(keep) > 4:
            return []
        self.catalog = tuple(dict.fromkeys([*self.catalog, *keys]))
        self.fields = list(dict.fromkeys(keep + keys + self.fields))[:6]
        self.resampled = dict(observation_id=row.event, addresses=keys)
        return keys

    def include(self, book):
        self.catalog = tuple(dict.fromkeys([*self.catalog, *book.catalog]))
        self.observed.update(book.observed)

    def configure(self, contract, mission, hints, probes=()):
        self.focus = [g.signal for g in mission.goals if g.signal != "@scene"]
        self.focus.extend(p["signal"] for p in probes)
        words = set().union(*(behavior._words(contract.line(i)) for i in contract.goals))
        self.fields = list(self.catalog)
        self.fields.sort(key=lambda k: (self.expanded and k not in self.observed
                                        and k.rsplit(":", 1)[-1] not in hints
                                        and not k.endswith((":global_position.x", ":global_position.y")),
                                        not bool(behavior._words(k.rsplit(":", 1)[-1]) & words),
                                        bool(probes) and k.rsplit(":", 1)[-1].casefold() not in words,
                                        k.rsplit(":", 1)[-1] not in hints, not k.startswith(".:")))
        persistent = [k for k in self.fields if k.startswith("@autoload/") and k in self.observed][:2]
        self.fields = list(dict.fromkeys(self.focus + (persistent if self.expanded else []) + self.fields))[:6]
        if not self.compound:
            return
        duration = max((behavior.minimum_seconds(contract.line(i)) for i in contract.goals), default=0)
        if duration and 0 < duration * self.hz <= MAX_STEP_FRAMES:
            self.interval = math.ceil(duration * self.hz)
            self.options["wait:interval"] = [{"wait": self.interval}]
        for key in self.keys:
            self.options["hold:" + key] = [{"input": [key], "frames": self.hz}]
            if self.interval:
                self.options["sustain:" + key] = [{"input": [key], "frames": self.interval}]

    def recognize(self, steps):
        """A sequence with no intervening samples is one effect, not a set of independent causes."""
        if not steps or len(steps) > 12:
            return
        held, pressed = set(), False
        for step in steps:
            if set(step) == {"input", "frames"} and not held:
                if not set(step["input"]) <= set(self.keys):
                    return
                pressed = True
            elif "action" in step and step.keys() <= {"action", "pressed", "frames"} and step["action"] in self.keys:
                if step.get("pressed", True):
                    held.add(step["action"])
                    pressed = True
                elif step["action"] in held:
                    held.remove(step["action"])
                else:
                    return
            elif set(step) != {"wait"}:
                return
        if held or not pressed:
            return
        for name, option in self.options.items():
            if option == steps:
                return name
        if self.compound and len(self.learned) < 12:
            name = f"replay:{len(self.learned)}"
            self.learned.append(name)
            self.options[name] = steps
            return name

    def refresh(self, contract, context, rows):
        self.autoloads = context.get("autoloads", ())
        if self.compound and not self.navigation:
            proposal = approach.propose(contract, context, rows)
            if proposal:
                steps = proposal["steps"]
                self.navigation = "approach:" + steps[0]["steer"]["target"]
                self.options[self.navigation] = steps
        if rows:
            post = json.loads(rows[-1].output).get("after_steering", {})
            novel = [x for x in addresses(post) if x not in self.fields]
            self.fields.extend(novel[:max(0, 7-len(self.fields))])

    def controls(self, mission, *, use_prefix=True):
        result = list(self.keys)
        if self.navigation:
            result.insert(0, self.navigation)
        if self.compound:
            holds = ["hold:" + name for name in self.keys]
            if self.interval and mission.prefix and use_prefix:
                result = ["wait:interval", *result, *("sustain:" + k for k in self.keys), *holds]
            else:
                result.extend(holds)
            result.extend(self.learned)
        return result

    def feedback(self, trial, row, measured):
        """Remember when to change control modality, never infer task success."""
        if not self.navigation:
            return
        policy = self.options[self.navigation][0]["steer"]
        axes = set(policy["x"] + policy["y"])
        steering = {item["step"]: item for item in json.loads(row.output).get("steering", [])}
        for i, (before, action, after) in enumerate(measured):
            if action == self.navigation:
                result = steering.get(trial.boundaries[i][0], {})
                if result.get("reason") in ("within_tolerance", "motion_discontinuity", "scene_changed"):
                    self.arrivals[evidence._signature(after)] = {
                        "event": row.event, "reason": result["reason"],
                        "alternatives": [key for key in self.keys if key not in axes]}
                continue
            key = evidence._signature(before)
            arrival = self.arrivals.get(key)
            if not arrival or action not in arrival["alternatives"] or not self.interval:
                continue
            # Extend only an input with its own witnessed, non-positional effect.
            changed = sorted(k for k in before.keys() & after.keys()
                             if k != "@scene" and not k.endswith((".x", ".y", ".z"))
                             and evidence.replay_match(before[k], after[k]) is not True)
            if changed and before.get("@scene") == after.get("@scene"):
                self.extensions[key] = dict(event=row.event, action="sustain:" + action, changed=changed)

    def followups(self, state):
        key = evidence._signature(state)
        result = {}
        if arrival := self.arrivals.get(key):
            result.update(dict.fromkeys(arrival["alternatives"], 0.8))
        if extension := self.extensions.get(key):
            result[extension["action"]] = 1.2
        if window := self.windows.get(key):
            result[window["action"]] = 1.2
        return result

    def add_window(self, state, action, window):
        """Change only the duration of a single input, never the public success criteria."""
        original, = self.options[action]
        frames = window["frames"]
        if 0 < frames < original["frames"]:
            name = f"sample:{frames}:{action}"
            self.options[name] = [{**original, "frames": frames}]
            self.windows[evidence._signature(state)] = dict(window, action=name)

    def contextual_controls(self, state):
        key = evidence._signature(state)
        return [d[key]["action"] for d in (self.extensions, self.windows) if key in d]

    def instrument(self, trial, initial, entry, links):
        """Monitor delayed effects during a long input without splitting the press."""
        if not self.compound or not entry:
            return
        steps = trial.spec["args"]["steps"]
        start, end = trial.boundaries[-1]
        if not any(s.get("frames", s.get("wait", 0)) >= 2*self.hz and "steer" not in s
                   for s in steps[start:end]):
            return
        upstream = links.upstream(entry, self.autoloads)
        fields = temporal.select_monitors(self.fields, self.focus, initial, entry, upstream, MAX_MONITORS)
        if fields:
            trial.spec["args"]["monitor"] = fields

    def compile(self, actions, states, *, feedback, initial=None, alternatives=None, milestones=None, entry=None):
        group = {"observe": [".:@scene", *self.fields]}
        steps, checkpoints, boundaries = [group], [], []
        guards = []
        for key, value in (entry or {}).items():
            steps.append({**_read(key), "proceed_if": value})
            guards.append(key)
        for i, action in enumerate(actions):
            start = len(steps)
            steps.extend(self.options[action])
            boundaries.append((start, len(steps)))
            checkpoints.append(len(steps))
            steps.append(group)
            if not feedback or i == len(actions)-1:
                continue
            if milestones and i in milestones:
                if states[i] and "@scene" in states[i] and "@scene" not in milestones[i]:
                    steps.append({"observe": "@scene", "proceed_if": states[i]["@scene"]})
                    guards.append("@scene")
                for key, value in milestones[i].items():
                    steps.append({**_read(key), "proceed_if": value})
                    guards.append(key)
                continue
            if alternatives and i >= alternatives["start"]:
                # The next probe is allowed only while the measured context
                # still agrees with the one for which it was selected.
                for key, value in alternatives["while_unchanged"].items():
                    steps.append({**_read(key), "proceed_if": learned_gate(value)})
                    guards.append(key)
                continue
            if i >= len(states) or not states[i]:
                continue
            last = states[i-1] if i and states[i-1] else initial or {}
            expected = states[i]
            for key in ["@scene", *self.fields]:
                if key not in expected or key.endswith((".x", ".y")):
                    continue
                if key != "@scene" and key in last and evidence.replay_match(last[key], expected[key]) is True:
                    continue
                steps.append({**_read(key), "proceed_if": learned_gate(expected[key])})
                guards.append(key)
        # Spend the read budget on gates first. A single shared projection
        # keeps adjacent checkpoints comparable even on a long route.
        width = (MAX_READS - len(guards) - sum("until" in s for s in steps)) // (1 + len(actions))
        if len(group["observe"]) > width:
            priority = dict.fromkeys([*self.focus, *guards, *self.fields])
            group["observe"] = [".:@scene", *[k for k in priority if k != "@scene"][:max(0, width-1)]]
        args = dict(self.launch, steps=steps, allow_partial=True, sample_bodies=True)
        return Trial({"tool": self.tool, "args": args}, actions, checkpoints, boundaries)


def godot_skills(contract, context, rows, *, compound=True):
    if not rows:
        return
    tool, project, scene = scope(rows[-1])
    if not scene or project != context.get("project", "."):
        return
    same = [r for r in rows if scope(r) == (tool, project, scene)
            and not any("call" in s for s in normalize_steps(r.spec["args"]["steps"]))]
    records = [json.loads(r.output) for r in same]
    declared = next((r["input_actions"] for r in reversed(records) if r.get("input_actions")), [])
    offered = [k for k in context.get("declared_input_actions", []) if k in declared]
    expanded = context.get("expand_player_controls", False)
    keys = contract.player_actions(offered) if expanded else contract.documented_actions(offered)[:16]
    hz = context.get("project_ticks_per_second")
    if not keys or type(hz) is not int or hz < 1:
        return
    fields = [a for data in records for a in addresses(data)]
    fields.extend(reading_key(s) for r in same for s in r.samples.values()
                  if (s["property"].isidentifier() or expanded and "/" in s["property"])
                  and s["property"] != "name" and s.get("scene", scene) == scene)
    motion = {}
    for row, data in zip(same, records):
        if not row.calibration:
            continue
        actors = [m for m in data.get("scene_landmarks", ()) if m.get("class") in ("CharacterBody2D", "CharacterBody3D")]
        if len(actors) == 1:
            actor = actors[0]
            coords = actor.get("world_position", ())
            if len(coords) in (2, 3):
                # Compare strictly to the surveyed height. Godot's vertical
                # axis points down in 2D and up in 3D.
                field = actor["node"] + ":global_position.y"
                fields.append(field)
                test = ({"max": math.nextafter(coords[1], -math.inf)} if len(coords) == 2
                        else {"min": math.nextafter(coords[1], math.inf)})
                motion["rise"] = field, test
            break
    book = SkillBook(tool, dict(project=project, scene=scene), keys, hz, fields, compound=compound)
    book.levels = context.get("public_interface", {}).get("levels", ())
    book.sources = context.get("scene_resources", {})
    book.bindings = context.get("key_bindings", {})
    book.expanded = expanded
    book.motion_tests = motion
    if motion:
        # Ground relative proposals in the measured coordinate, not a configured spawn.
        book.observed[motion["rise"][0]] = coords[1]
    if compound:
        landmarks = (m for data in records for m in data.get("scene_landmarks", ()))
        book.isolated_controls = approach.calibration_keys(contract, keys, landmarks)
    # The survey reports inspector settings separately from live readings.
    # A measured change takes precedence over this initial classification.
    for row, data in zip(same, records):
        if row.calibration:
            for key, value in data.get("launch_readings", {}).items():
                if key in book.catalog:
                    book.launch_samples.setdefault(key, value)
                    book.observed.setdefault(key, value)
            for group in data.get("survey_targets", {}).values():
                if isinstance(group, list):
                    for item in group:
                        for field, value in item.get("values", {}).items():
                            book.parameters[item["node"] + ":" + field] = value
    for row in same:
        for sample in row.samples.values():
            if (sample.get("scene", scene) == scene and sample.get("value") is not None
                    and reading_key(sample) in book.catalog):
                book.observed.setdefault(reading_key(sample), sample["value"])
                key = reading_key(sample)
                if key in book.parameters and book.parameters[key] != sample["value"]:
                    del book.parameters[key]
                if sample.get("physics_tick") == 0 and not row.input_samples:
                    book.launch_samples.setdefault(reading_key(sample), sample["value"])
    return book
