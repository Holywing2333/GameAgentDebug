"""Closed-loop play on an unedited launch. No model calls or scoring authority."""
from collections import Counter
import json

from . import evidence, milestones, public_intent, skills, stage_control, strategy, temporal
from .behavior_links import BehaviorLinks
from .dynamics import Dynamics
from .path_search import PathSearch
from .replay import normalize_steps


def _different(source, destination):
    return [k for k in destination if k in source and evidence.replay_match(source[k], destination[k]) is not True]


class AutonomousPlay:
    """Keep one search and one dynamics model per project, launch and revision."""

    def __init__(self, features, contract, graph, book, goals, log):
        self.flags, self.contract, self.book, self.log = features, contract, book, log
        self.scope = (book.tool, book.launch["project"], book.launch["scene"])
        self.links = BehaviorLinks(graph if features.grounding else None)
        self.model = Dynamics(effects=features.effects, prediction=features.prediction)
        self.search = PathSearch(memory=features.memory, planner=features.planner, search=features.search)
        self.mission = strategy.Mission(contract, goals, book.fields)
        if features.milestones and features.goal_binding and not self.mission.goals and book.scene_lead:
            self.mission.goals = milestones.destinations(book.scene_lead, book.launch["scene"], book.levels, contract)
        self.objectives = (public_intent.experiments(contract, book)
                           if features.public_goals and features.goal_binding else [])
        if not self.mission.goals and self.objectives:
            self.mission.goals = [self.objectives[0].goal]
            self.log("public_goal_bound", scope=self.scope, mission=self.mission.brief())
        self.counter = None
        if features.relative_goals and features.goal_binding and not self.mission.goals:
            self.counter = milestones.counter_goal(contract, book.catalog)
            if self.counter:
                self.log("counter_proposed", **vars(self.counter))
                self._bind_counter(book.launch_samples)
        self._configure_goals()
        self.initial = {"@scene": book.launch["scene"]}
        self.initial.update({k: v for k, v in book.launch_samples.items() if k in book.fields})
        self.plans, self.seen = [], set()
        self.best = None
        self.pending_control = None
        self.remeasure = None
        self.contrasts = []
        self.stats = Counter()
        self.completed = False

    def _bind_counter(self, launch):
        if self.counter and (goal := self.counter.bind(launch)):
            self.mission.goals = [goal]
            self.counter = None
            self.log("counter_bound", origin=launch[goal.signal], mission=self.mission.brief())

    def _configure_goals(self):
        book = self.book
        remaining = self.mission.goals[self.mission.depth:]
        self.probes = []
        if (self.flags.milestones and self.flags.goal_binding
                and any(g.signal == "@scene" and not g.via for g in remaining)):
            self.probes = milestones.affordances(self.contract, book.keys, book.catalog)
            self.log("strategic_goals", scope=self.scope, mission=self.mission.brief(), probes=self.probes)
        focus = [{"signal": self.counter.signal}] if self.counter else self.probes
        book.configure(self.contract, self.mission, self.links.signals(), focus)
        self.sequences = (list(milestones.sequences(self.contract, book.keys, book.bindings))
                          if self.flags.sequences and self.probes else [])

    def retarget(self, goals):
        previous = self.mission
        self.counter = None
        self.mission = strategy.Mission(self.contract, goals, self.book.fields)
        if (self.flags.history and previous.depth
                and previous.goals[0].origin not in ("public_activity", "public_motion")):
            prefix = previous.goals[:previous.depth]
            # A revised control or citation does not undo an observed crossing.
            common = 0
            for old, new in zip(prefix, self.mission.goals):
                if old.signal != new.signal or evidence._signature(old.expect) != evidence._signature(new.expect):
                    break
                common += 1
            self.mission.goals = prefix + self.mission.goals[common:]
            self.mission.depth = previous.depth
            self.mission.hits, self.mission.witness = previous.hits, previous.witness
            self.mission.states, self.mission.prefix = previous.states, previous.prefix
        self._configure_goals()
        self.best = None
        self.completed = bool(self.mission.goals and self.mission.depth == len(self.mission.goals))
        self.pending_control = None
        self.remeasure = None
        self.log("autonomous_retarget", mission=self.mission.brief())

    def _learn(self, source, action, target, event):
        duration = sum(s.get("frames", s.get("wait", 0)) for s in self.book.options[action])
        self.search.observe(source, action, target, event, cost=1 + duration/self.book.hz)
        self.model.observe(source, action, target, event)
        self.links.observe(source, action, target, event)
        self.stats["measured_edges"] += 1

    def ingest(self, rows):
        """Model-driven replays may teach an exact skill with two measured endpoints."""
        for row in rows:
            if row.event in self.seen or row.calibration or not row.input_samples or skills.scope(row) != self.scope:
                continue
            self.seen.add(row.event)
            steps = normalize_steps(row.spec["args"]["steps"])
            if any("call" in s for s in steps):
                continue
            data = json.loads(row.output)
            fired = {e["step"] for e in data["input_events"]}
            skipped = {e["step"] for e in data.get("skipped_steps", [])}
            aligned = {row.samples[j]["step"] for j in row.input_samples}
            # An outstanding press can span samples. A tap while another key
            # is held must never teach the effect of the tap in isolation.
            checkpoints, held = [], set()
            for i, step in enumerate(steps):
                if "action" in step:
                    (held.add if step.get("pressed", True) else held.discard)(step["action"])
                if "observe" in step:
                    checkpoints.append((i, bool(held)))
            for (start, busy), (end, pending) in zip(checkpoints, checkpoints[1:]):
                if busy or pending or end not in aligned:
                    continue
                presses = {i for i in range(start+1, end)
                           if "input" in steps[i] or ("action" in steps[i] and steps[i].get("pressed", True))}
                if not presses or not presses <= fired or not skipped.isdisjoint(range(start, end+1)):
                    continue
                name = self.book.recognize(steps[start+1:end])
                if not name:
                    continue
                before, after = skills.state_at(row, start), skills.state_at(row, end)
                if before and after:
                    self._learn(before, name, after, row.event)
                    if start == 0:
                        self.initial = before

    def decide(self):
        if self.pending_control:
            return self._withhold()
        mission, book = self.mission, self.book
        use_prefix = self.flags.prefix_replay and self.flags.planner
        if mission.depth and not use_prefix:
            # No replay means a fresh attempt must establish every dependency.
            mission = strategy.Mission(self.contract, [], ())
            mission.goals = self.mission.goals
        prefix = mission.prefix if use_prefix else []
        history = mission.states if use_prefix else []
        state = history[-1] if history else self.initial
        target = mission.target()
        if not mission.goals and book.scene_lead:
            target = {book.scene_lead["signal"]: book.scene_lead["expect"]}
        actions = book.controls(mission, use_prefix=use_prefix)
        navigation = book.navigation and not any(book.navigation in p.get("executed", ()) for p in self.plans)
        # Compiling a fresh session requires no stored transitions.
        learn_controls = self.flags.planner and self.flags.controller and self.flags.skills
        stages = {}
        if self.flags.continuity and self.flags.goal_binding and learn_controls:
            stages = stage_control.options(mission, book)
            if (self.flags.history and mission.depth < len(mission.goals)
                    and mission.goals[mission.depth].matches(state)):
                stages = {}
        next_skill = stages.get(mission.depth)
        if next_skill and not prefix and self.flags.inverse:
            # The role proposed a means, not a permanent veto on exploration.
            # Re-open the choice only on a witnessed miss at the same origin.
            goal = mission.goals[mission.depth]
            if any(p.get("launch") == state and p["target"] == target and p.get("executed")
                   and p["executed"][0] == next_skill and p.get("measured")
                   and evidence.replay_match(p["measured"][0].get(goal.signal), goal.expect) is False
                   for p in self.plans):
                stages.pop(mission.depth)
                next_skill = None
        route, releases = None, {}
        proposal = milestones.Proposal([], [])
        inverse = self.flags.inverse and self.flags.planner
        if inverse and target:
            if self.flags.effects:
                proposal.candidates = self.links.candidates({**dict.fromkeys(book.fields), **state}, actions,
                                                            sources=book.sources.get(state.get("@scene")))
            if not next_skill and not any(c["signal"] in target for c in proposal.candidates):
                writers = public_intent.links(self.objectives, target, state, self.plans, self.contract, book)
                if not prefix and learn_controls and self.flags.duration and self.flags.continuity:
                    for writer in writers:
                        if frames := writer.get("hold_frames"):
                            key = stage_control.control(dict(action=writer["action"], frames=frames), book)
                            releases[key] = dict(control=writer["action"], goal=target)
                            writer["action"] = key
                            actions.append(key)
                proposal.candidates.extend(writers)
            if self.flags.milestones and not next_skill:
                estimate = (self.flags.duration and self.flags.continuity and learn_controls
                            and self.flags.prediction and not prefix)
                proposal = milestones.propose(target, state, proposal.candidates, self.probes, self.model,
                                               self.plans, book.options, estimate_duration=estimate)
                next_skill = proposal.calibration
                if not prefix and self.flags.continuity and learn_controls:
                    route = proposal.route(self.plans, target)
                    if route:
                        next_skill = stage_control.control(route[0], book)
        if next_skill and next_skill not in actions:
            actions.append(next_skill)

        def hints(current):
            # Unread but addressable guards have unknown values, never assumed true.
            fields = {**dict.fromkeys(book.fields), **current}
            advice = self.links.advice(fields, target, actions, follow=self.flags.inverse and self.flags.planner)
            if next_skill:
                advice[next_skill] = 1.5
            if self.remeasure and current == self.initial:
                advice[self.remeasure] = 2.
            if navigation and current == self.initial:
                advice[book.navigation] = 1.
            if learn_controls:
                for k, weight in book.followups(current).items():
                    advice[k] = max(weight, advice.get(k, 0))
            return advice

        options = dict(max_depth=max(1, 7-len(prefix)), duration_variants=book.duration_variants,
                       inverse=inverse, proposed=next_skill, candidates=proposal.candidates)
        if proposal.calibration or route:
            # Test the proposed sequence from its measured origin. The
            # controller supplies the guarded suffix after the first choice.
            options["max_depth"] = 1
        if learn_controls:
            options["contextual_controls"] = book.contextual_controls
        plan = self.search.choose(state, target, actions, self.model, hints, **options)
        if plan and not plan["actions"] and target:
            # A matching launch is not a witnessed goal. Seek a measured contrast.
            plan = self.search.choose(state, {}, actions, self.model, hints, **options)
        if not plan or not plan["actions"]:
            return
        # Advice is evaluated at the last searchable state. A gated suffix
        # has no predicted intermediate states until the engine executes it.
        current = plan["states"][-2] if len(plan["states"]) > 1 else state
        gates = stage_control.extend(plan, mission, stages, len(prefix))
        if self.flags.milestones and plan["subgoals"]:
            plan["milestones"] = [g for g in plan["subgoals"] if g["action"] in plan["actions"]
                                  and g["goal"] != target]
        if proposal.timing:
            plan["timing"] = proposal.timing
        if not prefix and not gates and self.flags.continuity and learn_controls:
            gates = stage_control.automatic(plan, route, self.sequences, book, releases)
            if gates:
                current = state
        controls = prefix + plan["actions"]
        states = history + plan["states"]
        advice = hints(current)
        if (not gates and self.flags.controller and self.flags.skills and plan["reason"] == "probe"
                and not advice and not plan["subgoals"] and controls[-1] in book.keys
                and (book.navigation or controls[-1] not in book.isolated_controls)
                and not any(s["kind"] == "forecast" for s in plan["predicted"][:-1])
                and (not states[-1] or states[-1] == current)):
            watch = {k: current[k] for k in ["@scene", *book.fields] if k in current}
            others = [a for a in self.search.untried(current, book.keys) if a != controls[-1]
                      and not self.model.predict(current, a)["blocked"]]
            extra = others[:min(3, max(0, 7-len(controls)))]
            if extra and any(k != "@scene" for k in watch):
                plan["alternatives"] = dict(start=len(controls)-1, while_unchanged=watch)
                controls.extend(extra)
                states.extend([None] * len(extra))
        if self.flags.continuity and self.flags.controller and use_prefix:
            for hit, goal in zip(mission.hits, mission.goals):
                if hit < len(prefix):
                    gates[hit] = {goal.signal: goal.expect}
        if gates:
            plan["stage_gates"] = gates
        entry = plan.get("entry_gate", {})
        if self.flags.history and 0 in gates and len(controls) > 1:
            # An already true switch must not release a dependent input.
            first = plan["milestones"][0]["goal"] if plan["reason"] == "milestone_route" else gates[0]
            entry.update({k: not v for k, v in first.items() if type(v) is bool})
            entry.update(plan.get("timing", {}).get("origin", {}))
            if entry:
                plan["entry_gate"] = entry
        plan["search_steps"] = len(plan["predicted"])
        trial = book.compile(controls, states, feedback=self.flags.controller, initial=self.initial,
                             alternatives=plan.get("alternatives"), milestones=gates, entry=entry)
        if learn_controls:
            book.instrument(trial, self.initial, current, self.links)
        plan.update(actions=controls, states=states, start=state, target=target,
                    confirmed_prefix=len(prefix), advice=advice)
        if plan["reason"] == "milestone_route":
            plan["inverse_choices"] = plan["milestones"][:1]
        elif plan["subgoals"] and plan["reason"] == "probe":
            plan["inverse_choices"] = [g for g in plan["subgoals"] if g["action"] == controls[len(prefix)]
                                       and all(k in state and evidence.replay_match(state[k], v) is True
                                               for k, v in g["requires"].items())]
        if self.remeasure and self.remeasure in controls:
            plan["sensor_probe"] = book.resampled
            self.remeasure = None
        if self.flags.prediction:
            # Conditional alternatives are not an unconditional rollout.
            end = plan["alternatives"]["start"]+1 if "alternatives" in plan else len(controls)
            if gates:
                end = min([end, *(k+1 for k in gates if k >= len(prefix))])
            plan["forecast"] = self.model.rollout(state, controls[len(prefix):end])
        return plan, trial

    def _withhold(self):
        """Repeat the measured setup. Spend an existing slot varying only the last press."""
        active, previous, measured = self.pending_control
        step = previous.boundaries[-1][0]
        args = active.spec["args"]
        steps = list(args["steps"])
        steps[step] = {"wait": steps[step]["frames"]}
        actions = [*previous.actions[:-1], "wait:interval"]
        trial = skills.Trial({**active.spec, "args": {**args, "steps": steps}},
                             actions, previous.checkpoints, previous.boundaries)
        states = [s for _, _, s in measured[:-1]] + [None]
        plan = dict(actions=actions, reason="withheld_input", provenance=[active.event],
                    subgoals=[], predicted=[], states=states, composed=False, start=self.initial,
                    target=self.mission.target(), confirmed_prefix=0, advice={}, expanded=0,
                    cost=sum(1 + sum(s.get("frames", s.get("wait", 0)) for s in self.book.options[a])
                             / self.book.hz for a in actions))
        if self.flags.prediction:
            plan["forecast"] = self.model.rollout(self.initial, actions)
        return plan, trial

    def record(self, plan, trial, row):
        self.seen.add(row.event)
        measured = list(trial.measurements(row))
        if self.flags.history and any(g.signal == "@scene" for g in self.mission.goals):
            measured = list(strategy.with_history(measured))
        actions, states = [], []
        for before, action, after in measured:
            self._learn(before, action, after, row.event)
            actions.append(action)
            states.append(after)
        if measured:
            self.initial = measured[0][0]
            self._bind_counter(self.initial)
        data = json.loads(row.output)
        plan.update(observation_id=row.event, launch=self.initial, first_elapsed=trial.first_elapsed(row),
                    measured=states, executed=actions,
                    dispatched=len(data.get("input_events", [])))
        if plan.get("milestones"):
            plan["milestone_hits"] = milestones.witnesses(plan, measured)
            self.stats["milestones_dispatched"] += sum(
                i < len(actions) and actions[i] == g["action"] if plan["reason"] == "milestone_route"
                else g["action"] in actions for i, g in enumerate(plan["milestones"]))
            self.stats["milestones_measured"] += len(plan["milestone_hits"])
        if data.get("steering"):
            plan["steering"] = data["steering"]
        if plan["reason"] == "withheld_input":
            active, previous, original = self.pending_control
            self.pending_control = None
            contrast = temporal.contrast(active, row, previous.boundaries[-1][0])
            source, action, _ = original[-1]
            if window := self.model.observation_window(source, action, contrast):
                self.book.add_window(source, action, window)
                contrast["proposed_window"] = window
            self.contrasts.append(contrast)
            self.log("autonomous_contrast", **contrast)
            # The passive control can teach dynamics, but cannot replace the
            # interaction as the route to reproduce or advance a player mission.
            self.stats["confirmed_steps"] += len(actions)
            self.stats["unmeasured"] += int(len(actions) != len(trial.actions))
            plan.update(changed=list(dict.fromkeys(k for before, _, after in measured
                                                   for k in _different(before, after))),
                        depth=self.mission.depth)
            return
        if self.flags.controller and self.flags.skills and self.flags.planner:
            self.book.feedback(trial, row, measured)
        if not states:
            if not plan["dispatched"]:
                self.search.failed(self.initial, trial.actions[0], row.event)
            self.log("autonomous_unmeasured", observation_id=row.event, actions=trial.actions,
                     dispatched=plan["dispatched"], skipped=len(data.get("skipped_steps", [])))
            if plan["confirmed_prefix"]:
                self.mission.update([], [], row.event, replaying=True)
            self.stats["unmeasured"] += 1
            return
        requested = set(trial.spec["args"]["steps"][0]["observe"]) | {"@scene"}
        stop = plan.get("alternatives", {}).get("start", len(trial.actions))
        drift = next((i for i, (expected, actual) in enumerate(zip(plan["states"][:stop], states))
                      if expected and any(k not in actual or
                                          evidence.replay_match(actual[k], skills.learned_gate(expected[k])) is not True
                                          for k in requested.intersection(expected))), None)
        if drift is not None:
            plan["drift"] = drift
            self.stats["forecast_misses"] += 1
            if len(actions) < len(trial.actions) or plan["reason"] in ("observed_path", "predicted_path"):
                self.search.failed(measured[drift][0], actions[drift], row.event)
        if len(actions) < len(trial.actions):
            self.stats["cutoffs"] += 1
            if len(actions) > stop:
                self.stats["probe_stops"] += 1
                plan["probe_stop"] = len(actions)-1
            elif drift is None and len(actions)-1 not in plan.get("stage_gates", {}):
                self.search.failed(states[-1], trial.actions[len(actions)], row.event)
        self.mission.update(actions, states, row.event, replaying=bool(plan["confirmed_prefix"]),
                            initial=self.initial if self.flags.history else None)
        self.completed = bool(self.mission.goals and self.mission.depth == len(self.mission.goals))
        if (self.flags.effects and self.flags.planner and self.flags.controller
                and not self.completed and not self.contrasts and len(measured) == len(trial.actions) > 1
                and actions[-1].startswith("sustain:") and data.get("monitors")
                and measured[-1][0].get("@scene") != states[-1].get("@scene")):
            self.pending_control = row, trial, measured
        changed = list(dict.fromkeys(k for before, _, after in measured for k in _different(before, after)))
        rank = (self.mission.depth, len(plan.get("milestone_hits", [])), len(changed), len(actions), row.event)
        if self.best is None or rank > self.best[0]:
            self.best = rank, row.event
        plan.update(changed=changed, depth=self.mission.depth)
        if (not changed and self.flags.affordances and self.flags.controller
                and not self.mission.depth and actions[0] in self.book.keys
                and (addresses := self.book.refocus(row))):
            # The new projection is not a known state. Reacquire its initial
            # values from the same launch before assigning an effect.
            self.initial = {k:v for k,v in self.initial.items() if k == "@scene" or k in self.book.fields}
            self.remeasure = actions[0]
            self.log("sensor_probe", observation_id=row.event, addresses=addresses, proposed=actions[0])
        self.stats["confirmed_steps"] += len(actions)
        self.stats["inverse_matches"] += sum(
            any(g["action"] == action and all(k in before and evidence.replay_match(before[k], v) is True
                                             for k, v in g["requires"].items())
                and all(k in after and evidence.replay_match(after[k], v) is True
                        and evidence.replay_match(before.get(k), v) is False for k, v in g["goal"].items())
                for g in plan["subgoals"] if g["basis"] != "control_contrast")
            for before, action, after in measured[plan["confirmed_prefix"]:])
        if plan.get("inverse_choices") and len(actions) > plan["confirmed_prefix"]:
            contrast = all(g.get("basis") == "control_contrast" for g in plan["inverse_choices"])
            self.stats["control_contrasts" if contrast else "inverse_choices"] += 1
        self.stats["stage_witnesses"] += sum(
            i < len(states) and all(k in states[i] and evidence.replay_match(states[i][k], v) is True
                                    and evidence.replay_match(measured[i][0].get(k), v) is False
                                    for k, v in (plan["milestones"][i]["goal"] if plan["reason"] == "milestone_route"
                                                 else gate).items())
            for i, gate in plan.get("stage_gates", {}).items())
        self.log("autonomous_observation", observation_id=row.event, measured=actions, changed=changed,
                 milestone_hits=plan.get("milestone_hits", []), hit_steps=self.mission.hits,
                 drift=drift, cut_off=len(actions) < len(trial.actions), goals_reached=self.mission.depth)

    def run(self, adapter, context, readbacks, execute, room, limit):
        def local_rows():
            return [r for r in readbacks.values() if skills.scope(r) == self.scope]

        self.ingest(local_rows())
        for index in range(limit):
            if self.completed:
                break
            if index >= 3 and not (self.mission.depth or self.plans[-1].get("changed")):
                break
            self.book.refresh(self.contract, context, local_rows())
            picked = self.decide()
            if not picked:
                break
            plan, trial = picked
            if index >= 3 and not (self.mission.depth or plan["reason"] in ("predicted_path", "milestone_route")):
                break
            if self.plans and self.plans[-1].get("measured") == [] and self.plans[-1]["actions"] == trial.actions:
                self.log("autonomous_deferred", reason="same_unmeasured_controls")
                break
            if not room(trial.spec):
                self.log("autonomous_deferred", reason="native_reserve", proposed=trial.actions)
                break
            try:
                valid = adapter.planned(trial.spec["args"])
            except ValueError as error:
                self.log("autonomous_deferred", reason=str(error)[:240])
                break
            if not valid:
                break
            self.log("autonomous_plan", actions=trial.actions, target=plan["target"], reason=plan["reason"],
                     provenance=plan["provenance"], subgoals=plan["subgoals"],
                     inverse_choices=plan.get("inverse_choices", []),
                     milestones=plan.get("milestones", []),
                     predicted=plan["states"], advice=plan["advice"], alternatives=plan.get("alternatives"),
                     stage_gates=plan.get("stage_gates", {}))
            self.plans.append(plan)
            self.stats["attempts"] += 1
            self.stats["multi_step"] += int(len(trial.actions) > 1)
            self.stats["supported_forecasts"] += sum(bool(v["support"] and v["confidence"])
                                                     for v in plan.get("forecast", ()))
            self.stats["regressions"] += len(plan["subgoals"])
            self.stats["milestones_proposed"] += len(plan.get("milestones", []))
            self.stats["composed"] += int(plan["composed"])
            feedback = execute(trial.spec, False)
            event = feedback.get("replay_readback", {}).get("observation_id")
            if event not in readbacks:
                if plan["reason"] == "withheld_input":
                    self.pending_control = None
                self.stats["unmeasured"] += 1
                self.log("autonomous_unmeasured", actions=trial.actions)
                break
            self.record(plan, trial, readbacks[event])
            if not self.flags.controller:
                break
        return self.brief(readbacks)

    def brief(self, readbacks):
        result = dict(mission=self.mission.brief(), attempts=len(self.plans),
                      instruction="Only real inputs and measurements can support a check. "
                                  "A reached planning goal is a hypothesis. Verify its public meaning.")
        if self.best:
            row = readbacks[self.best[1]]
            result.update(measured=row.brief(), replay=row.spec)
            conflicts = []
            for goal in self.mission.goals:
                values = [s["value"] for s in row.samples.values() if skills.reading_key(s) == goal.signal]
                if values and all(evidence.replay_match(v, goal.expect) is None for v in values):
                    conflicts.append(dict(line=goal.line, signal=goal.signal, observed=values[-1], expect=goal.expect))
            if conflicts:
                result["incompatible_goal_types"] = conflicts
        if not self.mission.goals and self.book.scene_lead:
            result["exploratory_destination"] = self.book.scene_lead
        if self.book.resampled:
            result["sensor_probe"] = self.book.resampled
        if self.plans:
            result["last_decision"] = {k: v for k, v in self.plans[-1].items()
                                       if k in ("reason", "actions", "executed", "changed", "drift", "observation_id",
                                                "dispatched", "steering", "milestones", "milestone_hits")}
            if self.best:
                best = next((p for p in self.plans if p.get("observation_id") == self.best[1]), {})
                if best.get("milestone_hits"):
                    result["intermediate_measurements"] = best["milestone_hits"]
        focus = self.mission.target()
        if not focus and self.mission.goals:
            last = self.mission.goals[-1]
            focus = {last.signal: last.expect}
        if links := self.links.brief(focus):
            result["source_leads"] = links
        if self.contrasts:
            result["withheld_input"] = self.contrasts[-1]
            if (executed := self.plans[-1].get("executed")) and executed[-1].startswith("sample:"):
                result["window_measurement"] = readbacks[self.plans[-1]["observation_id"]].brief()
            result["contrast_scope"] = ("Same setup with the final press withheld. A shared transition "
                                        "or motion drift alone cannot establish the input's effect. "
                                        "Measure the earliest missing change. Monitors are diagnostic only.")
        return result

    def export(self):
        return dict(scope=self.scope, revision=0, stats=dict(self.stats), mission=self.mission.brief(),
                    sensor_probe=self.book.resampled, exploratory_destination=self.book.scene_lead,
                    arrivals=list(self.book.arrivals.values()), extensions=list(self.book.extensions.values()),
                    contrasts=self.contrasts,
                    skills=self.book.options, graph=self.search.export(), dynamics=self.model.export(),
                    links=self.links.export(), plans=self.plans)
