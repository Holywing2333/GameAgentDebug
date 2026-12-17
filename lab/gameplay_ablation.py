"""Plan a three- or four-arm study or summarize a *previously verified* ledger, offline.

No provider, candidate generation, game engine, or evaluator is invoked. A trusted
collector must check the input seal, faulty control and candidate provenance first.
"""
import argparse
import csv
import json
import math
from pathlib import Path
import re
import statistics
import sys

from gameplay_agent_results import digest, read_official

PLAN = json.loads(Path(__file__).with_name("three_arm.json").read_bytes())
GRAPH_PLAN = json.loads(Path(__file__).with_name("four_arm.json").read_bytes())
# v2 used C for the API baseline. Keep its ledger separate from v3.
LEGACY_GRAPH_PLAN = dict(GRAPH_PLAN, protocol="gameplay-rsr-graph-v2",
                         groups=dict(zip("ABCD", (GRAPH_PLAN["groups"][k] for k in "ABDC"))))
STUDIES = {"three": PLAN, "four": GRAPH_PLAN, "four-v2": LEGACY_GRAPH_PLAN}
ARMS = tuple(PLAN["groups"])
ENVIRONMENTS = PLAN["order"]
ROUNDS = PLAN["rounds"]


def schedule(plan=PLAN, retain_api=()):
    """Rotate new generations within rounds. Position zero means an archived API run."""
    kept = set(retain_api)
    api, = (a for a, group in plan["groups"].items() if group["mode"] == "api")
    require(not kept or len(plan["groups"]) == 4, "Archived API runs require the four-arm study")
    require(kept <= set(plan["order"]), "Unknown archived environment")
    for i, env in enumerate(plan["order"]):
        arms = tuple(a for a in plan["groups"] if a != api or env not in kept)
        for r in range(1, plan["rounds"] + 1):
            offset = (r - 1 + i) % len(arms)
            sequence = arms[offset:] + arms[:offset]
            if env in kept:
                sequence += (api,)
            for pos, arm in enumerate(sequence, 1):
                yield (plan["protocol"], env, plan["environments"][env], r,
                       0 if pos > len(arms) else pos, arm, plan["groups"][arm]["mode"])


def require(test, message):
    if not test:
        raise ValueError(message)


def checked_file(root, row, field):
    file = (root / row[field]).resolve()
    require(file.is_relative_to(root.resolve()) and file.is_file(), f"Invalid {field} path")
    require(digest(file) == row[field + "_sha256"], f"Changed {field}")
    return file


def effort(events, *, graph_disabled=False):
    """Count completed tool receipts per entered repair attempt, including retries."""
    attempts = steps = 0
    for number, event in enumerate(events, 1):
        require(event["eid"] == number, "Non-contiguous events")
        if graph_disabled:
            require(not (event["kind"] == "transition_observed" and "transitions" in event)
                    and not (event["kind"] == "route_observed" and event.get("prefix_event") is not None),
                    "Transition memory in the no-graph arm")
            require(event["kind"] != "role_evidence" and not (
                event["kind"] == "tool_call" and event.get("tool") == "query_evidence" and event.get("ok")
            ), "Graph event in the no-graph arm")
        if event["kind"] == "attempt_start":
            require(event["revision"] == attempts, "Invalid attempt order")
            attempts += 1
        elif attempts and event["kind"] == "tool_call" and event.get("attempt") is not None:
            require(event["attempt"] == attempts - 1, "Tool outside the current attempt")
            steps += 1
    return attempts, steps


def verdict(row, root, plan=PLAN):
    """None denotes an unmeasured run and prevents closing that paired block."""
    if row["status"] == "infrastructure":
        return None
    if row["status"] == "model_failed":
        require(bool(row.get("reason")), "Unexplained delivery failure")
        return False
    require(row["status"] == "scored", "Unexpected status")
    secs = row["generation_seconds"]
    require(type(secs) in (int, float) and math.isfinite(secs) and secs >= 0, "Missing duration")
    benchmark = plan["environments"][row["environment"]]
    raw, official, _ = read_official(checked_file(root, row, "report"), benchmark)
    if not official["valid_score"]:
        return None
    metrics, identity = official["metrics"], official["identity"]
    if benchmark == "swe-game":
        require(identity.get("mode") == "bugfix" and identity.get("case_id") == row["task"],
                "Wrong bug repair task")
        require(bool(row["candidate"]) and raw.get("submission") == row["candidate"],
                "Wrong candidate path")
        result = metrics.get("resolved")
        if type(result) is not bool:
            return None
    else:
        require(identity["task_id"] == row["task"] and raw["submission_sha"] == row["candidate"],
                "Wrong UE task or submission")
        result = metrics["overall"] == "pass"
    return result and secs <= plan["generation_seconds"]


def summarize(rows, root, plan=PLAN, retain_api=()):
    arms = tuple(plan["groups"])
    rounds = plan["rounds"]
    slots = {(env, r, arm): (pos, mode) for _, env, _, r, pos, arm, mode in schedule(plan, retain_api)}
    seen, trials, seals, tasks = set(), {}, {}, {}
    for row in rows:
        env, r, arm = row["environment"], row["round"], row["arm"]
        key = (env, r, arm)
        require(type(r) is int and key in slots,
                f"Unknown slot {key}")
        require(key not in trials, f"Duplicate slot {key}")
        require(row["protocol"] == plan["protocol"] and row["model"] == plan["model"],
                "Different protocol or model")
        pos, mode = slots[key]
        if len(arms) == 4:
            require(row.get("retained") is (pos == 0), f"Incorrect archive flag for {key}")
            require(row.get("mode") == mode and type(row.get("position")) is int and row["position"] == pos,
                    f"Incorrect study mode or position for {key}")
            if mode == "no_graph":
                require(not row.get("queries") and not row.get("transfers"), "Disabled graph was used")
        run = row["trial_id"]
        require(isinstance(run, str) and run.strip() and run not in seen, "Missing or reused trial ID")
        seen.add(run)
        seal = row["seal_sha256"]
        require(re.fullmatch("[0-9a-f]{64}", seal) and seals.setdefault(env, seal) == seal,
                f"Inconsistent environment seal for {env}")
        require(row["task"] and tasks.setdefault(env, row["task"]) == row["task"], "Task changed")
        require(len(set(tasks.values())) == len(tasks), "Task repeated under another environment")
        success = verdict(row, root, plan)
        counts = None
        if mode != "api" and success is not None and row.get("trace_complete") is True:
            path = checked_file(root, row, "events")
            with path.open(encoding="utf-8") as stream:
                events = (json.loads(line) for line in stream)
                counts = effort(events, graph_disabled=mode == "no_graph")
        trials[key] = success, counts

    result = {}
    for env in plan["order"]:
        paired = [r for r in range(1, rounds + 1)
                  if all(trials.get((env, r, arm), (None,))[0] is not None for arm in arms)]
        groups = {}
        for arm in arms:
            items = [trials[env, r, arm] for r in paired]
            valid = [numbers for ok, numbers in items if numbers is not None]
            completed = sum(ok for ok, _ in items)
            episodes = sum(e for e, _ in valid)
            steps = sum(s for _, s in valid)
            groups[arm] = {
                "successes": completed if paired else None, "n": len(paired),
                "RSR_percent": 100 * completed / rounds if len(paired) == rounds else None,
                "traces": len(valid) if plan["groups"][arm]["mode"] != "api" else None,
                "AE": episodes / len(valid) if valid else None,
                "AS": steps / episodes if episodes else None,
            }
        result[env] = {"paired_rounds": paired, "groups": groups}
    macro = {}
    for arm in arms:
        rates = [e["groups"][arm]["RSR_percent"] for e in result.values()]
        macro[arm] = statistics.mean(rates) if None not in rates else None
    return {"protocol": plan["protocol"], "slots_received": len(trials),
            "environments": result, "macro_RSR_percent": macro}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--plan", action="store_true", help="Print scheduled slots as CSV")
    actions.add_argument("--summary", type=Path, metavar="LEDGER.jsonl", help="Read verified records only")
    parser.add_argument("--study", choices=tuple(STUDIES), default="three")
    parser.add_argument("--retain-api", nargs="+", metavar="ENV", default=(),
                        help="Use previously verified API runs for these environments (four-arm only)")
    args = parser.parse_args()
    plan = STUDIES[args.study]
    if args.retain_api and (args.study == "three" or not set(args.retain_api) <= set(plan["order"])):
        parser.error("--retain-api requires a four-arm study and valid environment IDs")
    if args.plan:
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(("protocol", "environment", "benchmark", "round", "position", "arm", "mode"))
        writer.writerows(schedule(plan, args.retain_api))
    else:
        path = args.summary
        with path.open(encoding="utf-8-sig") as stream:
            summary = summarize((json.loads(line) for line in stream if line.strip()), path.parent,
                                plan, args.retain_api)
        print(json.dumps(summary, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
