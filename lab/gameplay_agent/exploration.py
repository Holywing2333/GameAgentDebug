"""Run-local coordination of optional exploration components on the untouched project."""

from collections import Counter
from dataclasses import asdict, dataclass, fields, replace
import json

from . import behavior, public_intent, semantic_review, skills, strategy
from .autonomy import AutonomousPlay
from .replay import normalize_steps
from .route_control import Controller
from .route_plan import guide, RoutePlan
from .transition_memory import TransitionMemory


@dataclass(frozen=True)
class Features:
    memory: bool = True
    planner: bool = True
    controller: bool = True
    prediction: bool = True
    semantics: bool = True
    handoff: bool = True
    autonomy: bool = True
    search: bool = True
    effects: bool = True
    skills: bool = True
    grounding: bool = True
    scene_scope: bool = True
    goal_binding: bool = True
    affordances: bool = True
    inverse: bool = True
    continuity: bool = True
    adaptive_budget: bool = True
    goal_recovery: bool = True
    milestones: bool = True
    history: bool = True
    duration: bool = True
    paired_replay: bool = True
    sequences: bool = True
    actionability: bool = True
    relative_goals: bool = True
    contrast_budget: bool = True
    public_goals: bool = True
    prefix_replay: bool = True
    early_probe: bool = True
    strategist: bool = True
    campaign: bool = True
    practice: bool = True
    reinforcement: bool = True
    production: bool = True

    @classmethod
    def select(cls, disabled=(), *, evidence_graph=True):
        excluded = set(disabled)
        if not evidence_graph:
            excluded.update(("memory", "grounding"))
        return cls(**{key: key not in excluded and "all" not in excluded for key in COMPONENTS})

    def available(self, adapters):
        if not adapters:
            return Features.select(["all"])
        if any(a.route_control and a.skill_book for a in adapters.values()):
            return self
        manual = replace(self, autonomy=False, search=False, effects=False, skills=False, grounding=False,
                         scene_scope=False, goal_binding=False, affordances=False, inverse=False,
                         continuity=False, adaptive_budget=False, goal_recovery=False, milestones=False,
                         history=False, duration=False, paired_replay=False, sequences=False, actionability=False,
                         relative_goals=False, contrast_budget=False, public_goals=False, prefix_replay=False,
                         early_probe=False, strategist=False, campaign=False, practice=False, reinforcement=False,
                         production=False)
        if any(a.route_control for a in adapters.values()):
            return manual
        return replace(manual, planner=False, controller=False)

    def enabled(self):
        return [key for key, value in asdict(self).items() if value]


COMPONENTS = tuple(f.name for f in fields(Features))


def resolve(modules, engine, guided, policy):
    if guided and modules.reflection_policies[policy].input_reproduction:
        return modules.exploration.available(modules.interaction_replays(engine))
    return Features.select(["all"])


class Exploration:
    """Read-only observers and native actions share one caller-owned budget."""

    def __init__(self, features, contract, log):
        self.features, self.contract, self.log = features, contract, log
        self.memory = TransitionMemory(graph=features.memory, prediction=features.prediction)
        self.baseline = ()
        self.attempts = {}
        self.retries = 0
        self.reviews = []
        self.routes = []
        self.approach = None
        self.player = self.snapshot = self.play_summary = None
        self.players = {}
        self.anchors = {}
        self.draft = None
        self.sealed = False

    def launches(self, adapters, contexts, readbacks):
        """The strategic handoff and action selector must refer to the same launch."""
        for tool, context in contexts.items():
            adapter = adapters.get(tool)
            if not adapter or not adapter.skill_book or not adapter.route_control:
                continue
            rows = [r for r in readbacks.values() if r.spec["tool"] == tool]
            active = self.player
            if (self.features.history and active and active.plans and active.scope[0] == tool and not active.completed
                    and (active.mission.goals or active.book.scene_lead)):
                # A separate launch is diagnostic. Keep the original campaign.
                rows = [r for r in rows if skills.scope(r) == active.scope]
            elif self.features.continuity and tool in self.anchors:
                anchor = self.anchors[tool]
                if rows and getattr(rows[-1], "calibration", False) and anchor in rows:
                    anchor = next((r for r in reversed(rows) if not r.calibration and r.input_samples), anchor)
                    rows = [r for r in rows if r is not anchor] + [anchor]
            if self.features.affordances:
                context = {**context, "expand_player_controls": True}
            book = adapter.skill_book(self.contract, context, rows, compound=self.features.skills)
            if not book:
                continue
            if self.features.goal_binding:
                book.scene_lead = strategy.scene_lead(self.contract, context.get("public_interface", {}))
            scope = tool, book.launch["project"], book.launch["scene"]
            if rows:
                self.anchors[tool] = rows[-1]
            yield scope, adapter, context, book

    def _catalog(self, book, context):
        settings = book.parameters if self.features.actionability else None
        return strategy.Observables(self.contract, book.catalog, book.observed, book.keys,
                                    context.get("scenes", ()), settings, tap_frames=book.tap_frames)

    def goal_catalog(self, adapters, contexts, readbacks):
        if self.features.autonomy and self.features.goal_binding:
            for scope, _, context, book in self.launches(adapters, contexts, readbacks):
                scenes = context.get("scenes", ())
                choices = self._catalog(book, context)
                suggested = public_intent.experiments(self.contract, book) if self.features.public_goals else []
                options = [dict(choice=i, goal=x.spec(), control_line=x.control_line, control=x.action,
                                **({"hold_frames": x.hold_frames} if x.hold_frames else {}))
                           for i, x in enumerate(suggested[:6], 1)]
                indexes = dict.fromkeys([x.goal.line for x in suggested]
                                        + [r["line"] for r in self.contract.planning_rules()]
                                        + list(self.contract.goals))
                rules = [{"line": i, "text": text[:170]} for i in indexes
                         if (text := self.contract.planning_line(i))]
                if self.features.goal_recovery:
                    self.draft = strategy.GoalDraft(scope, choices, options)
                return {"goal_scope": list(scope), "goal_choices": choices.choices(),
                        "control_rules": [self.contract.line(i)[:220] for i in self.contract.controls[:16]],
                        "goal_rules": rules[:20], "goal_options": options if self.features.goal_recovery else [],
                        "scene_choices": scenes,
                        "catalog_observations": [r.event for r in readbacks.values()
                                                 if hasattr(r, "event") and skills.scope(r) == scope],
                        "player_controls": book.keys}
        return {}

    def play(self, adapters, handoff, graph, readbacks, execute, room, *, preview=False):
        if self.sealed or not self.features.autonomy:
            return
        diagnosis = handoff.get("diagnosis", {})
        audit = diagnosis.get("progression_audit", {})
        for scope, adapter, context, book in self.launches(adapters, handoff.get("input_context", {}), readbacks):
            updated = audit.get("play_goals")
            if self.features.goal_binding and audit.get("goal_scope") and tuple(audit["goal_scope"]) != scope:
                updated = None
            goals = diagnosis.get("play_goals")
            if self.features.goal_binding:
                catalog = self._catalog(book, context)
                if diagnosis.get("goal_scope") and tuple(diagnosis["goal_scope"]) != scope:
                    goals = None
                updated, refused = catalog.bind(updated)
                goals, rejected = catalog.bind(goals)
            goals = updated or goals
            if scope not in self.players:
                self.players[scope] = AutonomousPlay(self.features, self.contract, graph, book, goals, self.log)
            self.player = self.players[scope]
            self.player.book.include(book)
            mission = self.player.mission
            revision = strategy.proposed(self.contract, goals)
            # An early public hypothesis may be replaced by the first role
            # report. Selecting the same experiment preserves its measurement.
            provisional = mission.goals and mission.goals[0].origin != "role"
            if (updated or provisional) and revision and not mission.same_steps(revision):
                self.player.retarget(goals)
            if self.features.goal_binding:
                self.log("goal_binding", scope=scope, accepted=goals, declined=refused + rejected,
                         effective=self.player.mission.brief(), preview=preview)
            limit = 5 if self.features.adaptive_budget and self.player.mission.goals else 3
            self.play_summary = self.player.run(adapter, context, readbacks, execute, room, limit=1 if preview else limit)
            return self.play_summary

    def seal_play(self, readbacks):
        if self.player and not self.sealed:
            self.play_summary = self.player.brief(readbacks)
            self.snapshot = self._launches()
        self.sealed = True

    def _launches(self):
        return {"autonomous": self.player.export() if self.player else None,
                "other_launches": [p.export() for p in self.players.values() if p is not self.player]}

    def guidance(self, adapters):
        if not (self.features.planner or self.features.controller):
            return ""
        enabled = [tool for tool, adapter in adapters.items() if adapter.route_control]
        if not enabled:
            return ""
        message = guide(self.features.planner, self.features.controller)
        return " Route-capable tools: " + ", ".join(enabled) + "." + message

    def observe(self, row, revision):
        summary = self.memory.observe(row, revision)
        if summary:
            self.log("transition_observed", **summary)
        return summary

    @staticmethod
    def action_choices(row):
        """Event-local identifiers for the actual dispatches, including their first tick."""
        if row.calibration or not row.input_samples:
            return []
        first = {}
        for event in json.loads(row.output).get("input_events", []):
            for action in event["actions"]:
                first.setdefault(action, event["physics_tick"])
        return [{"action_id": i, "action": key, "first_tick": first[key]}
                for i, key in enumerate(list(first)[:24])]

    def resolve_actions(self, checks, readbacks):
        """An explicit local ID avoids transcribing controls. Do not infer missing actions."""
        if not self.features.handoff or not isinstance(checks, list):
            return checks
        resolved = []
        for check in checks:
            basis = check.get("basis") if isinstance(check, dict) else None
            if isinstance(basis, dict) and "action_id" in basis and "action" not in basis:
                event, index = check.get("observation_id"), basis["action_id"]
                row = readbacks.get(event) if type(event) is int else None
                choices = self.action_choices(row) if row else []
                if type(index) is int and 0 <= index < len(choices):
                    basis = basis.copy()
                    basis["action"] = choices[basis.pop("action_id")]["action"]
                    check = {**check, "basis": basis}
                    self.log("dispatch_binding", observation_id=event, action_id=index, action=basis["action"])
            resolved.append(check)
        return resolved

    def review(self, rows, outputs, event_ids, graph):
        if self.features.semantics:
            report = semantic_review.review(rows, outputs, event_ids, before=self.baseline, graph=graph)
            if report:
                if graph is not None and any("conflict" in f for f in report["findings"]):
                    graph.bind_checks(rows, event_ids)
                self.reviews.append(report)
                self.log("semantic_review", **report)

    def _rank(self, row):
        """Select a diagnostic replay, never a passing score. Ignore proposed numbers."""
        signals = {row.samples[i]["property"] for i in row.input_samples} - {
            "@game_seconds", "@physics_tick"} - behavior.GEOMETRY
        rules = [self.contract.line(i) for i in self.contract.goals]
        relevant = any(behavior._words(prop) & behavior._words(rule) for prop in signals for rule in rules)
        horizon = max((behavior.minimum_seconds(rule) for rule in rules), default=0)
        # A long launch alone gives no preference. Reward a possible interval
        # only between distinct input-aligned readings in this same execution.
        observed = [row.samples[i] for i in sorted(row.input_samples)
                    if row.samples[i]["property"] in signals and "game_seconds" in row.samples[i]]
        timed = bool(horizon and any(
            (a["node"], a["property"]) != (b["node"], b["property"])
            and b["game_seconds"] - a["game_seconds"] + 1e-6 >= horizon
            for i, a in enumerate(observed) for b in observed[i+1:]))
        return (relevant, bool(signals), timed, self.memory.reliability(row.event),
                self.memory.priorities().get(row.event, 0), row.event)

    def unconfirmed_probe(self, event):
        """An autonomous sample without witnessed progress is an optional comparison."""
        for player in self.players.values():
            for plan in player.plans:
                if plan.get("observation_id") == event:
                    return not (plan.get("depth") or plan.get("milestone_hits"))
        return False

    def preferred(self, readbacks):
        # Depth is comparable only within one plan. Extra proposed checkpoints
        # cannot outrank another route with a public outcome.
        active = {r.event: r for r in readbacks.values() if r.input_samples and not r.calibration and
                  any(r.samples[i]["property"] not in behavior.GEOMETRY for i in r.input_samples) and
                  not any("call" in step for step in normalize_steps(r.spec["args"]["steps"]))}
        for actor in self.players.values():
            for pair in actor.contrasts:
                active.pop(pair["control"], None)
        if self.features.paired_replay and self.player:
            if self.player.mission.witness in active:
                return active[self.player.mission.witness]
            for plan in reversed(self.player.plans):
                if plan.get("milestone_hits") and plan["observation_id"] in active:
                    return active[plan["observation_id"]]
        for route in self.routes:
            visits = [v for v in route["visits"] if v["observation_id"] in active]
            depth = max((v["depth"] for v in visits), default=0)
            for v in visits:
                if v["depth"] < depth:
                    active.pop(v["observation_id"])
        return max(active.values(), key=self._rank, default=None)

    def handoff(self, readbacks):
        if not self.features.handoff:
            return {}
        result = {}
        if brief := self.memory.brief():
            result["transitions"] = brief
        if self.approach:
            result["diagnostic_approach"] = self.approach
        if self.play_summary:
            result["autonomous_play"] = self.play_summary
        if best := self.preferred(readbacks):
            result["pre_edit_event"] = best.event
            if best.event in self.attempts:
                result["milestones"] = self.attempts[best.event]
            result["guidance"] = ("Use the first unmet prerequisite to plan the next measurement. "
                                  "Reproduce from launch. Repetition, surprise and reaching a proposed "
                                  "milestone cannot establish correctness.")
        if self.reviews:
            review = self.reviews[-1]
            result["probe"] = review["next_probe"]
            result["statuses"] = [f["status"] for f in review["findings"]]
        return result

    def recover_approach(self, adapters, contexts, readbacks, execute, room):
        """At most one extra native probe. It cannot satisfy the player's replay obligation."""
        if self.routes or not (self.features.planner and self.features.controller):
            return
        for tool, context in contexts.items():
            adapter = adapters.get(tool)
            if not adapter or not adapter.route_control or not adapter.approach_probe:
                continue
            rows = [r for r in readbacks.values() if r.spec["tool"] == tool]
            proposal = adapter.approach_probe(self.contract, context, rows)
            if not proposal:
                continue
            action = proposal.pop("action")
            if not room(action):
                self.log("approach_deferred", reason="native_reserve")
                return
            self.log("approach_proposed", tool=tool, **proposal)
            try:
                feedback = self.run_route(action, context, adapter, readbacks, execute, room, diagnostic=True)
            except ValueError as error:
                self.log("approach_deferred", reason=str(error)[:300])
                return
            event = feedback.get("replay_readback", {}).get("observation_id")
            if event not in readbacks:
                self.log("approach_unmeasured", tool=tool)
                return
            row = readbacks[event]
            data = json.loads(row.output)
            after = data.get("after_steering", {})
            before = json.loads(readbacks[proposal["survey"]].output)
            previous = {item["node"] for item in before["scene_landmarks"]}
            appeared = [item["node"] for item in after.get("scene_landmarks", [])
                        if item["node"] not in previous]
            self.approach = dict(**proposal, tool=tool, observation_id=event,
                                 launch={k: row.spec["args"][k] for k in ("project", "scene") if k in row.spec["args"]},
                                 steering=data.get("steering"), motion_after=data.get("body_motion", {}).get("after"),
                                 scene_after=after.get("scene"), new_nodes=appeared[:8],
                                 properties_after=after.get("scene_properties", {}),
                                 input_aligned=bool(row.input_samples), gap=row.samples[0]["value"],
                                 instruction="This is a geometry probe only. Reuse or vary the steps from launch. "
                                             "Measure an independent state change before testing a later outcome.")
            self.log("approach_observed", **self.approach)
            return self.approach

    def run_route(self, action, context, adapter, readbacks, execute, room, *, diagnostic=False):
        if not adapter.route_control or not (self.features.planner or self.features.controller):
            raise ValueError("Use ordinary replay steps for this tool.")
        args = action["args"].copy()
        route = args.pop("route")
        if args.keys() - {"scene", "project", "monitor", "sample_bodies", "allow_partial"}:
            raise ValueError("Use route in place of steps on a replay. Omit preflight and setup calls.")
        plan = RoutePlan.build(route, self.contract, context, self.features.planner)
        if not diagnostic and plan.milestones[-1].predicate["observe"] in behavior.GEOMETRY:
            raise ValueError("Approach geometry is diagnostic. Choose a gameplay outcome for the route goal.")
        tool = action["tool"]
        driver = Controller(plan, tool, args, self.memory, readbacks,
                            planning=self.features.planner, feedback=self.features.controller)
        self.routes.append({"tool": tool, "args": args, "route": route, "visits": driver.visits,
                            "diagnostic": diagnostic})
        previous, feedback = [], {}
        for attempt in range(3):
            try:
                trial = driver.validate(adapter.planned)
            except ValueError as exc:
                if not previous:
                    raise
                feedback["branch_stopped"] = str(exc)[:320]
                break
            if trial.spec in previous or not room(trial.spec):
                if not feedback:
                    raise ValueError("No spare engine calls for exploration. Preserve checks and report the gap.")
                break
            previous.append(trial.spec)
            if attempt:
                self.retries += 1
            feedback = execute(trial.spec, False)
            event = feedback.get("replay_readback", {}).get("observation_id")
            if event not in readbacks:
                break
            retry = driver.update(trial, readbacks[event])
            if diagnostic:
                driver.visits[-1]["diagnostic"] = True
            self.attempts[event] = driver.visits[-1]
            self.log("route_observed", **driver.visits[-1])
            if diagnostic or not retry:
                break
        feedback["route_visits"] = list(driver.visits)
        if driver.visits:
            best = self.preferred({v["observation_id"]: readbacks[v["observation_id"]] for v in driver.visits})
            if not best:
                return feedback
            if best.event != driver.visits[-1]["observation_id"] or not feedback.get("ok"):
                feedback["earlier_replay"] = best.brief()
        return feedback

    def usage(self):
        totals = Counter()
        for player in self.players.values():
            totals.update(player.stats)
        return {"enabled": self.features.enabled(), "route_requests": len(self.routes),
                "autonomous": dict(totals),
                "route_observations": len(self.attempts), "local_retries": self.retries,
                "semantic_reviews": len(self.reviews), "memory": self.memory.brief()}

    def export(self):
        return {"schema": 2, "usage": self.usage(), "pre_edit": self.memory.export(), "approach": self.approach,
                **(self.snapshot or self._launches()),
                "routes": self.routes, "reviews": self.reviews}
