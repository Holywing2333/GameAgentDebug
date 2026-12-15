"""Plan a three-arm comparison or summarize a *previously verified* ledger, offline.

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
ARMS = tuple(PLAN["groups"])
ENVIRONMENTS = PLAN["order"]
ROUNDS = PLAN["rounds"]


def schedule():
    """Cyclic within an environment; balance positions over the six environments."""
    for i, env in enumerate(ENVIRONMENTS):
        for r in range(1, ROUNDS + 1):
            offset = (r - 1 + i) % len(ARMS)
            for pos, arm in enumerate(ARMS[offset:] + ARMS[:offset], 1):
                yield (PLAN["protocol"], env, PLAN["environments"][env], r, pos, arm,
                       PLAN["groups"][arm]["mode"])


def require(test, message):
    if not test:
        raise ValueError(message)


def checked_file(root, row, field):
    file = (root / row[field]).resolve()
    require(file.is_relative_to(root.resolve()) and file.is_file(), f"Invalid {field} path")
    require(digest(file) == row[field + "_sha256"], f"Changed {field}")
    return file


def effort(events):
    """Count completed tool receipts per entered repair attempt, including retries."""
    attempts = steps = 0
    for number, event in enumerate(events, 1):
        require(event["eid"] == number, "Non-contiguous events")
        if event["kind"] == "attempt_start":
            require(event["revision"] == attempts, "Invalid attempt order")
            attempts += 1
        elif attempts and event["kind"] == "tool_call" and event.get("attempt") is not None:
            require(event["attempt"] == attempts - 1, "Tool outside the current attempt")
            steps += 1
    return attempts, steps


def verdict(row, root):
    """None denotes an unmeasured run and prevents closing that paired block."""
    if row["status"] == "infrastructure":
        return None
    if row["status"] == "model_failed":
        require(bool(row.get("reason")), "Unexplained delivery failure")
        return False
    require(row["status"] == "scored", "Unexpected status")
    secs = row["generation_seconds"]
    require(type(secs) in (int, float) and math.isfinite(secs) and secs >= 0, "Missing duration")
    benchmark = PLAN["environments"][row["environment"]]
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
    return result and secs <= PLAN["generation_seconds"]


def summarize(rows, root):
    seen, trials, seals, tasks = set(), {}, {}, {}
    for row in rows:
        env, r, arm = row["environment"], row["round"], row["arm"]
        key = (env, r, arm)
        require(env in ENVIRONMENTS and arm in ARMS and type(r) is int and 1 <= r <= ROUNDS,
                f"Unknown slot {key}")
        require(key not in trials, f"Duplicate slot {key}")
        require(row["protocol"] == PLAN["protocol"] and row["model"] == PLAN["model"],
                "Different protocol or model")
        run = row["trial_id"]
        require(isinstance(run, str) and run.strip() and run not in seen, "Missing or reused trial ID")
        seen.add(run)
        seal = row["seal_sha256"]
        require(re.fullmatch("[0-9a-f]{64}", seal) and seals.setdefault(env, seal) == seal,
                f"Inconsistent environment seal for {env}")
        require(row["task"] and tasks.setdefault(env, row["task"]) == row["task"], "Task changed")
        require(len(set(tasks.values())) == len(tasks), "Task repeated under another environment")
        success = verdict(row, root)
        counts = None
        if arm != "C" and success is not None and row.get("trace_complete") is True:
            path = checked_file(root, row, "events")
            with path.open(encoding="utf-8") as stream:
                counts = effort(json.loads(line) for line in stream)
        trials[key] = success, counts

    result = {}
    for env in ENVIRONMENTS:
        paired = [r for r in range(1, ROUNDS + 1)
                  if all(trials.get((env, r, arm), (None,))[0] is not None for arm in ARMS)]
        groups = {}
        for arm in ARMS:
            items = [trials[env, r, arm] for r in paired]
            valid = [numbers for ok, numbers in items if numbers is not None]
            completed = sum(ok for ok, _ in items)
            episodes = sum(e for e, _ in valid)
            steps = sum(s for _, s in valid)
            groups[arm] = {
                "successes": completed if paired else None, "n": len(paired),
                "RSR_percent": 100 * completed / ROUNDS if len(paired) == ROUNDS else None,
                "traces": len(valid) if arm != "C" else None,
                "AE": episodes / len(valid) if valid else None,
                "AS": steps / episodes if episodes else None,
            }
        result[env] = {"paired_rounds": paired, "groups": groups}
    macro = {}
    for arm in ARMS:
        rates = [e["groups"][arm]["RSR_percent"] for e in result.values()]
        macro[arm] = statistics.mean(rates) if None not in rates else None
    return {"protocol": PLAN["protocol"], "slots_received": len(trials),
            "environments": result, "macro_RSR_percent": macro}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--plan", action="store_true", help="Print scheduled slots as CSV")
    actions.add_argument("--summary", type=Path, metavar="LEDGER.jsonl", help="Read verified records only")
    args = parser.parse_args()
    if args.plan:
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(("protocol", "environment", "benchmark", "round", "position", "arm", "mode"))
        writer.writerows(schedule())
    else:
        path = args.summary
        with path.open(encoding="utf-8-sig") as stream:
            summary = summarize((json.loads(line) for line in stream if line.strip()), path.parent)
        print(json.dumps(summary, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
