"""Feedback control over native player replays. Each attempt is a fresh execution."""

from dataclasses import dataclass
import json


@dataclass(frozen=True)
class Trial:
    spec: dict
    checkpoints: list
    prefix_event: int | None
    choices: list


class Controller:
    """Choose one option per milestone, branch only at the earliest missed one."""

    def __init__(self, plan, tool, args, memory, readbacks, *, planning, feedback):
        self.plan = plan
        self.tool = tool
        self.args = args
        self.feedback = feedback
        self.prefix = plan.prefix(memory, readbacks, tool, args) if planning else None
        self.choices = [0] * len(plan.milestones)
        self.visits = []
        self.measured = set()
        if planning and feedback and memory.graph:
            # Prefer untried controls at this exact gate, from this launch. A
            # measured failure can still be retried when all options were tried.
            for event, row in readbacks.items():
                if row.spec["tool"] != tool or any(
                        row.spec["args"].get(k, ".") != args.get(k, ".") for k in ("project", "scene")):
                    continue
                for i in row.input_samples or ():
                    path = memory.prefix(event, i)
                    if path:
                        self.measured.add(_key(path["args"]["steps"]))

    def propose(self):
        source, gates, prefix = self.prefix or (None, [], [])
        checkpoints, steps = [], []
        for index, step in enumerate(prefix):
            # Keep every grouped read. Recheck each matched field in its own
            # slot at this same physics instant, before any further controls.
            count = gates.count(index)
            if not count or isinstance(step["observe"], list):
                steps.append(step)
            for _ in range(count):
                goal = self.plan.milestones[len(checkpoints)]
                checkpoints.append(len(steps))
                steps.append(goal.step(not self.feedback))
        choices = [None] * len(checkpoints)
        for i in range(len(checkpoints), len(self.plan.milestones)):
            goal = self.plan.milestones[i]
            gate = goal.step(not self.feedback or i == len(self.plan.milestones) - 1)
            if self.measured and not self.visits and len(goal.options) > 1:
                self.choices[i] = next((k for k, option in enumerate(goal.options)
                                        if _key([*steps, *option, gate]) not in self.measured), 0)
            choices.append(self.choices[i])
            steps.extend(goal.options[self.choices[i]])
            checkpoints.append(len(steps))
            steps.append(gate)
        args = {**self.args, "steps": steps, "allow_partial": True}
        return Trial({"tool": self.tool, "args": args}, checkpoints, source, choices)

    def validate(self, planned):
        """Check the whole plan and the first milestone before charging the engine."""
        trial = self.propose()
        args = trial.spec["args"]
        try:
            if planned(args) and planned({**args, "steps": args["steps"][:trial.checkpoints[0] + 1]}):
                return trial
            raise ValueError("Dispatch player input and advance physics before the first milestone.")
        except ValueError:
            if not self.prefix:
                raise
            # A previously valid prefix may now exceed the total frame bound
            # or leave a key held that conflicts with the proposed suffix.
            self.prefix = None
            return self.validate(planned)

    def update(self, trial, row):
        hits = self.plan.progress(row, trial.checkpoints)
        depth, goals = len(hits), self.plan.milestones
        reached = depth == len(goals)
        missed = None if reached else goals[depth].name
        point = None if reached else next((i for i in row.input_samples or ()
                                            if row.samples[i]["step"] == trial.checkpoints[depth]), None)
        visit = dict(observation_id=row.event, line=self.plan.line, prefix_event=trial.prefix_event,
                     order=[g.name for g in goals], choices=trial.choices, satisfied_samples=hits,
                     first_unmet=missed, unmet_sample=point, depth=depth)
        self.visits.append(visit)
        # Missing evidence needs a new address or measurement, not more button presses.
        if reached or not self.feedback or point is None:
            return False
        if trial.choices[depth] is None:
            # A previously witnessed gate drifted. Keep only its predecessors.
            stop = trial.checkpoints[depth - 1] + 1 if depth else 0
            self.prefix = ((trial.prefix_event, trial.checkpoints[:depth], trial.spec["args"]["steps"][:stop])
                           if depth else None)
            self.choices[depth] = 0
        else:
            self.choices[depth] += 1
        # Do not retry the failed operation just because it was supplied twice.
        start = trial.checkpoints[depth - 1] + 1 if depth else 0
        # Preserving a group adds reads before its gate, never a new control.
        failed = [s for s in trial.spec["args"]["steps"][start:trial.checkpoints[depth]]
                  if "observe" not in s]
        while self.choices[depth] < len(goals[depth].options):
            if goals[depth].options[self.choices[depth]] != failed:
                return True
            self.choices[depth] += 1
        return False


def _key(steps):
    # A gate is tested after its read. When the sample exists, adding a gate
    # there cannot make the inputs leading to this sample an untried option.
    trace = [{k: v for k, v in step.items() if k != "proceed_if"} for step in steps]
    return json.dumps(trace, sort_keys=True, separators=(",", ":"))
