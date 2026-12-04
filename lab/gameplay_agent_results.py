"""Read official single-task reports and compare matching scoring protocols."""

import argparse
import hashlib
import json
import math
from pathlib import Path

from swe_game_results import REGISTRIES, metric_row


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def craft_submission_sha(root):
    """Use the original CraftBench overlay hashing contract."""
    if not root.is_dir():
        raise ValueError(f"CraftBench overlay is unavailable: {root}")
    sha = hashlib.sha256()
    for file in sorted(p for p in root.rglob("*") if p.is_file()):
        name = file.relative_to(root).as_posix().encode("utf-8")
        sha.update(len(name).to_bytes(4, "big") + name + b"\x00")
        with file.open("rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                sha.update(chunk)
    return sha.hexdigest()


def numeric(value):
    return type(value) in (int, float) and math.isfinite(value)


def swe(report):
    card, mode = report["scorecard"], report["mode"]
    metrics = metric_row(card, mode)
    case = (card.get("difficulty_evidence") or {}).get("case_id")
    if mode == "bugfix" and not case:
        raise ValueError("Bug Repair report is missing its case ID")
    identity = {"mode": mode, "game": report["game_id"], "case_id": case}
    protocol = {
        "registry": card["registry_version"], "report_schema": report.get("report_schema"),
        "godot_version": (report.get("engine") or {}).get("godot_version"),
        "visual_protocol": card.get("visual_protocol"),
        "witness_protocol": report.get("witness_protocol"), "score_scope": metrics.get("score_scope"),
        "brief_design": metrics.get("brief_design"), "score_mode": metrics.get("score_mode"),
    }
    total = metrics["official_report_total_100"]
    valid = (metrics["score_status"] == "complete" and metrics["registry_version"] == REGISTRIES[mode]
             and not card.get("evaluation_incomplete") and report.get("comparable") is not False and numeric(total))
    return identity, protocol, valid, metrics, {"total_100": total}


def cegame(report):
    identity = {"sample_id": report["sample_id"], "sample_version": report["sample_version"]}
    dims = report["dimensions"]
    protocol = {"evaluator_version": report["evaluator_version"], "schema": report["schema_version"],
                "max_score": report["max_score"],
                "dimension_maxima": {key: val["max_score"] for key, val in dims.items()}}
    scores = {key: val.get("score") if val.get("status") == "complete" else None for key, val in dims.items()}
    first_five = [scores.get(f"D{i}") for i in range(1, 6)]
    scores["F_90"] = sum(first_five) if all(map(numeric, first_five)) else None
    scores["O_100"] = report.get("final_score")
    valid = report["evaluation_valid"] is True and numeric(scores["O_100"])
    metrics = {**scores, "classification": report["classification"],
               "coverage_status": report.get("coverage_status"), "dimensions": dims}
    return identity, protocol, valid, metrics, scores


def craft(report):
    identity = {"task_id": report["task_id"]}
    layers = report["layers"]
    protocol = {key: report[key] for key in ("substrate_revision", "substrate_source", "ue_version")}
    overall = report["overall"]
    valid = (overall in ("pass", "fail") and protocol["substrate_source"] == "git-head"
             and report["submission_sha"] != "rejected"
             and not any(layer.get("build_tool_never_ran") or layer.get("editor_never_started")
                         or layer.get("harness_precondition") for layer in layers.values()))
    metrics = {"overall": overall, "layers": {key: layer["status"] for key, layer in layers.items()},
               "submission_sha": report["submission_sha"]}
    return identity, protocol, valid, metrics, {"passed": int(overall == "pass")}


READERS = {"swe-game": swe, "cegame-bench": cegame, "craftbench-ue": craft}


def read_official(path, benchmark):
    raw = load(path)
    identity, protocol, valid, metrics, comparable = READERS[benchmark](raw)
    row = {"report": str(path.resolve()), "report_sha256": digest(path), "identity": identity,
           "scoring_protocol": protocol, "valid_score": valid, "metrics": metrics}
    return raw, row, comparable


def verify_generation(run, raw, identity):
    if run.get("status") != "submitted" or not run.get("candidate"):
        raise ValueError("Generation did not produce a candidate")
    task = run["task"].split("/")[-1]
    benchmark = run["benchmark"]
    metadata = run["task_metadata"]
    if benchmark == "swe-game":
        expected = {key: metadata.get(key) for key in identity}
        expected["case_id"] = expected["case_id"] or None
        if identity != expected or raw.get("submission") != run["candidate"]:
            raise ValueError("SWE-Game report does not match the generated task and submission")
    elif benchmark == "cegame-bench":
        if identity != {"sample_id": task, "sample_version": metadata["sample_version"]}:
            raise ValueError("CEGame report does not match the generated sample version")
    elif identity["task_id"] != task or raw["submission_sha"] != craft_submission_sha(Path(run["candidate"])):
        raise ValueError("CraftBench report does not match the generated task and overlay hash")


def compare(run_dir, report_path, baseline_path=None):
    receipt_path = run_dir / "experiment.json"
    receipt = load(receipt_path)
    benchmark = receipt["benchmark"]
    raw, current, values = read_official(report_path, benchmark)
    verify_generation(receipt, raw, current["identity"])
    result = {"benchmark": benchmark, "generation": str(receipt_path.resolve()),
              "generation_sha256": digest(receipt_path), "candidate": receipt["candidate"],
              "usage": str((run_dir / "usage.json").resolve()) if (run_dir / "usage.json").is_file() else None,
              "agent": current}
    if baseline_path:
        _, baseline, baseline_values = read_official(baseline_path, benchmark)
        if current["identity"] != baseline["identity"]:
            raise ValueError("The official reports are for different tasks")
        if current["scoring_protocol"] != baseline["scoring_protocol"]:
            raise ValueError("The official reports use different scoring protocols")
        result["baseline"] = baseline
        result["deltas"] = {}
        if current["valid_score"] and baseline["valid_score"]:
            result["deltas"] = {key: value - baseline_values[key] for key, value in values.items()
                                if numeric(value) and numeric(baseline_values.get(key))}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True, help="Agent generation directory")
    parser.add_argument("--report", type=Path, required=True, help="Original evaluator report.json or score.json")
    parser.add_argument("--baseline-report", type=Path, help="Original evaluator report for the same task")
    parser.add_argument("--out", type=Path, help="New JSON file, otherwise stdout")
    args = parser.parse_args()
    try:
        value = json.dumps(compare(args.run, args.report, args.baseline_report), indent=2, ensure_ascii=False) + "\n"
        if args.out:
            with args.out.open("x", encoding="utf-8") as stream:
                stream.write(value)
        else:
            print(value, end="")
    except (KeyError, AttributeError, TypeError, OSError, ValueError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
