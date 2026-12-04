"""Run first-stage, model-free qualification and retain the official evidence."""

from __future__ import annotations

import argparse
import csv
import getpass
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from uuid import uuid4


LAB = Path(__file__).resolve().parent
PLAN = LAB / "plan.json"
RUNS = LAB / "runs"
SCRATCH = LAB / "tmp"


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save_json(path: Path, data: dict) -> None:
    staging = path.with_suffix(".tmp")
    staging.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    staging.replace(path)


def digest(path: Path) -> str:
    sha256 = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            sha256.update(chunk)
    return sha256.hexdigest()


def new_attempt(task: str, leg: str) -> tuple[Path, dict]:
    now = datetime.now(timezone.utc)
    run = RUNS / f"{now:%y%m%d-%H%M%S}-{task}-{leg}-{uuid4().hex[:5]}"
    run.mkdir(parents=True)
    record = {
        "schema_version": 1,
        "phase": "qualification",
        "run_id": run.name,
        "started_utc": now.isoformat(),
        "task": task,
        "leg": leg,
        "plan_sha256": digest(PLAN),
        "launcher_sha256": digest(Path(__file__)),
        "host": {
            "system": platform.system(),
            "version": platform.version(),
            "machine": platform.machine(),
            "account_sha256": hashlib.sha256(getpass.getuser().encode()).hexdigest(),
        },
        "status": "running",
    }
    save_json(run / "attempt.json", record)
    return run, record


def finish(run: Path, record: dict, status: str, reason: str) -> int:
    record.update(
        status=status,
        reason=reason,
        finished_utc=datetime.now(timezone.utc).isoformat(),
    )
    save_json(run / "attempt.json", record)
    print(f"{status}: {reason}\n{run / 'attempt.json'}", flush=True)
    return 0 if status in {"ready", "matched"} else 1


def run_logged(command: list[str], log: Path, cwd: Path, env: dict) -> int:
    print(f"Running {command[0]} -> {log}", flush=True)
    with log.open("wb") as stream:
        return subprocess.run(
            command, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT, check=False
        ).returncode


def local_environment() -> dict:
    SCRATCH.mkdir(exist_ok=True)
    return {
        **os.environ,
        "TEMP": str(SCRATCH),
        "TMP": str(SCRATCH),
        "TMPDIR": str(SCRATCH),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }


def checkout_revision(repo: Path, env: dict) -> str:
    executable = ["git", "-c", f"safe.directory={repo.as_posix()}", "-C", str(repo)]
    common = {"env": env, "text": True, "encoding": "utf-8", "capture_output": True, "check": True}
    if subprocess.run([*executable, "status", "--porcelain"], **common).stdout.strip():
        raise ValueError(f"working tree is dirty: {repo}")
    return subprocess.run([*executable, "rev-parse", "HEAD"], **common).stdout.strip()


def ue_inputs(plan: dict, ue_root: Path, env: dict) -> tuple[Path, dict]:
    repo = (LAB / plan["repository"]).resolve(strict=True)
    if os.name == "nt":
        # CraftBench pipes git archive into tar -x. Windows system tar otherwise opens a tape device.
        env["TAPE"] = "-"
    # Pass the same process-local trust setting to Git children inside run_task.py.
    index = int(env.get("GIT_CONFIG_COUNT", "0"))
    env[f"GIT_CONFIG_KEY_{index}"] = "safe.directory"
    env[f"GIT_CONFIG_VALUE_{index}"] = repo.as_posix()
    env["GIT_CONFIG_COUNT"] = str(index + 1)
    revision = checkout_revision(repo, env)
    if revision != plan["revision"]:
        raise ValueError(f"CraftBench HEAD {revision} does not match the plan")
    build_file = ue_root / "Engine/Build/Build.version"
    build = load_json(build_file)
    version = ".".join(str(build[key]) for key in ("MajorVersion", "MinorVersion", "PatchVersion"))
    if version != plan["version"] or build["Changelist"] != plan["changelist"]:
        raise ValueError(f"Unexpected UE build {version} CL {build['Changelist']}")
    (ue_root / "Engine/Binaries/Win64/UnrealEditor-Cmd.exe").resolve(strict=True)
    # Lock grading-relevant choices even when the caller uses a different shell profile.
    env.update(
        CB_UE_ROOT=str(ue_root),
        CRAFTBENCH_L1_MAX_PARALLEL=str(plan["build_parallelism"]),
        CRAFTBENCH_SUBSTRATE_FROM_LIVE="0",
        CB_FULL_SUBSTRATE="0",
        CB_WARM_CACHE="0",
    )
    return repo, {
        "repository_revision": revision,
        "engine_version": version,
        "engine_changelist": build["Changelist"],
        "build_version_sha256": digest(build_file),
        "build_parallelism": plan["build_parallelism"],
        "substrate_source": "git-head",
        "cache_mode": "cold",
        "tar": shutil.which("tar", path=env["PATH"]),
        "tar_archive": env.get("TAPE"),
        "scratch_free_bytes_start": shutil.disk_usage(SCRATCH).free,
    }


def check_assets(repo: Path, ue_root: Path, run: Path, env: dict) -> int:
    return run_logged(
        [sys.executable, "-B", str(repo / "tools/scripts/bootstrap_substrate.py"),
         "--check", "--ue-root", str(ue_root)],
        run / "substrate-check.log", repo, env,
    )


def preflight(plan: dict, ue_root: Path) -> int:
    run, record = new_attempt("host", "preflight")
    env = local_environment()
    try:
        repo, record["environment"] = ue_inputs(plan["ue"], ue_root, env)
        for name, command in (
            ("wsl", ["wsl.exe", "--list", "--verbose"]),
            ("docker", ["docker", "version", "--format", "{{.Server.Version}}"]),
        ):
            if shutil.which(command[0]):
                record[f"{name}_probe_exit"] = run_logged(command, run / f"{name}.log", LAB, env)
        asset_exit = check_assets(repo, ue_root, run, env)
        record["substrate_check_exit"] = asset_exit
        return finish(run, record, "ready" if asset_exit == 0 else "blocked",
                      "UE input checks completed; runtime qualification is separate")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        return finish(run, record, "blocked", str(exc))


def classify_ue(record: dict, report: dict, exit_code: int, l2_log: str) -> tuple[str, str]:
    if (report.get("task_id") != record["upstream_task_id"]
            or report.get("ue_version") != record["environment"]["engine_version"]
            or report.get("substrate_revision") != record["environment"]["repository_revision"]
            or report.get("substrate_source") != "git-head"):
        return "not_matched", "official report provenance does not match the locked run"
    layers = report.get("layers", {})
    if set(layers) != {"L1", "L2"} or layers["L1"].get("status") != "pass":
        return "not_matched", "declared L1/L2 gates did not complete with a passing L1"
    status = layers["L2"].get("status")
    if record["leg"] == "reference" and exit_code == 0 and status == report.get("overall") == "pass":
        return "matched", "reference passes L1 and L2"
    assertion = record.get("expected_named_failure")
    if (record["leg"] == "empty" and exit_code == 1
            and status == report.get("overall") == "fail" and assertion and assertion in l2_log):
        return "matched", "empty submission fails at the official named gameplay assertion"
    return "not_matched", "official outcome did not match the qualification leg"


def run_ue(plan: dict, ue_root: Path, task_key: str, leg: str) -> int:
    task = plan["tasks"][task_key]
    if leg not in task["legs"]:
        raise ValueError(f"{task_key} has no {leg} leg")
    run, record = new_attempt(task_key, leg)
    env = local_environment()
    try:
        repo, record["environment"] = ue_inputs(plan, ue_root, env)
        task_dir = repo / "tasks" / task["basket"] / task["id"]
        spec = task_dir / "task.md"
        verifier = repo / "tools/verify-single/run_task.py"
        matrix = task_dir / "discrimination/MATRIX.md"
        substrate = repo / "UE-projects" / task["substrate"]
        inputs = [spec, verifier, matrix, substrate / "AGENT_WRITABLE.json"]
        for folder in ("Content/Tasks", "Content/Maps", "Source/CraftBenchTests/Tasks"):
            inputs.extend(sorted((substrate / folder / task["id"]).rglob("*")))
        record["upstream_task_id"] = task["id"]
        record["input_sha256"] = {
            p.relative_to(repo).as_posix(): digest(p) for p in inputs if p.is_file()
        }
        if leg == "empty":
            # These pinned repair matrices use one backtick-delimited literal for the empty row.
            cells = next((line.split("|") for line in matrix.read_text(encoding="utf-8").splitlines()
                          if line.startswith("| empty |")), [])
            expected_cell = cells[4].strip() if len(cells) > 4 else ""
            if not (expected_cell.startswith("`") and expected_cell.endswith("`")):
                raise ValueError("official matrix does not define an exact named empty failure")
            record["expected_named_failure"] = expected_cell[1:-1]
            submission = run / "empty"
            submission.mkdir()
        else:
            submission = task_dir / "reference"
        record["submission_sha256"] = {
            p.relative_to(submission).as_posix(): digest(p)
            for p in sorted(submission.rglob("*")) if p.is_file()
        }
        if leg == "reference" and not record["submission_sha256"]:
            raise ValueError("official reference payload is empty")
        if check_assets(repo, ue_root, run, env) != 0:
            return finish(run, record, "blocked", "template content failed the official check")
        # The official verifier owns and cleans its temp workdir; keep logs separately.
        out = run / "official"
        command = [
            sys.executable, "-B", str(verifier), "--task", str(spec),
            "--submission", str(submission), "--harness", "filesystem",
            "--ue-root", str(ue_root), "--out-dir", str(out),
        ]
        record["command"] = command
        save_json(run / "attempt.json", record)
        exit_code = run_logged(command, run / "verifier.log", repo, env)
        record["exit_code"] = exit_code
        raw = out / "report.json"
        if not raw.is_file():
            return finish(run, record, "blocked", "the official verifier produced no report")
        report = load_json(raw)
        layer_log = out / "l2_pie.log"
        record["official_report"] = raw.relative_to(run).as_posix()
        record["actual"] = {
            "overall": report.get("overall"),
            "layers": {k: v.get("status") for k, v in report.get("layers", {}).items()},
            "duration_seconds": report.get("duration_seconds"),
            "staging": report.get("content_staging", {}).get("mode"),
        }
        l2_log = layer_log.read_text(encoding="utf-8-sig", errors="replace") if layer_log.exists() else ""
        return finish(run, record, *classify_ue(record, report, exit_code, l2_log))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        return finish(run, record, "blocked", str(exc))


def verify_swe_archive(plan: dict, repo: Path, receipt_path: Path) -> dict:
    receipt = load_json(receipt_path)
    revision = plan["revision"]
    archive_url = f"https://codeload.github.com/Charly-chan/SWE-Game/zip/{revision}"
    if (receipt["source"] != archive_url or receipt["official_revision"] != revision
            or receipt["dataset_revision"] != plan["dataset_revision"]):
        raise ValueError("SWE-Game source receipt does not match the locked release")
    archive = receipt_path.parent / receipt["source_archive"]
    if digest(archive) != receipt["source_archive_sha256"]:
        raise ValueError("SWE-Game release archive changed after staging")
    for name, sha256 in receipt["files"].items():
        path = (repo / name).resolve(strict=True)
        if not path.is_relative_to(repo) or digest(path) != sha256:
            raise ValueError(f"SWE-Game extracted source changed: {name}")
    return receipt


def classify_swe(plan: dict, row: dict, report: dict | None, exit_code: int) -> tuple[str, str]:
    if (row.get("game_id"), row.get("mode"), row.get("case_id")) != (
            plan["game"], plan["mode"], plan["case_id"]):
        return "not_matched", "official matrix row does not match the locked case"
    if row.get("status") != "completed":
        return "blocked", f"{row.get('status')}: {row.get('detail') or 'no evaluation report'}"
    if not report or report.get("resolved") is None:
        return "blocked", "the official evaluator did not measure resolution"
    scorecard = report.get("scorecard") or {}
    score = (scorecard.get("weighted_total") or {}).get("score")
    if score is None:
        return "blocked", f"official score unavailable: {row.get('headline_status') or 'unmeasured'}"
    expected_resolved = plan["expected_resolved"]
    if (exit_code == 1 and report.get("resolved") is expected_resolved
            and row.get("resolved", "").lower() == str(expected_resolved).lower()
            and scorecard.get("registry_version") == plan["registry"]
            and score == plan["expected_score"]
            and float(row.get("headline_score") or "nan") == score):
        return "matched", "official no-op has the documented measured result"
    return "not_matched", "the measured no-op did not match the documented result"


def run_swe(plan: dict, repo: Path, receipt_path: Path | None) -> int:
    run, record = new_attempt("swe-canopy", "empty")
    record["environment"] = dict(plan)
    env = local_environment()
    try:
        if platform.system() != "Linux" or platform.machine() not in {"x86_64", "AMD64"}:
            raise ValueError("the SWE-Game qualification requires Linux x86-64 and unshare")
        # Linux temporary files must support open-file truncation after unlink.
        env.update(TEMP="/tmp", TMP="/tmp", TMPDIR="/tmp")
        record["environment"]["linux"] = platform.freedesktop_os_release().get("PRETTY_NAME")
        receipt = None
        if receipt_path:
            receipt = verify_swe_archive(plan, repo, receipt_path)
            record["environment"]["source_kind"] = "release-archive"
            record["environment"]["source_archive_sha256"] = receipt["source_archive_sha256"]
        else:
            if checkout_revision(repo, env) != plan["revision"]:
                raise ValueError("SWE-Game HEAD does not match the selected official evaluator commit")
            record["environment"]["source_kind"] = "git"
        inventory = repo / "data/task-data.json"
        if plan["dataset_revision"] not in inventory.read_text(encoding="utf-8"):
            raise ValueError("task-data.json does not contain the locked dataset revision")
        evaluator = repo / "eval/evalsys"
        python = Path(env.get("GB_PYTHON", str(repo / ".venv/bin/python3"))).absolute()
        if not python.is_file():
            raise ValueError("SWE-Game's official setup has not created its Python environment")
        godot = shutil.which(env.get("GODOT_BIN", "/opt/godot451-bin/godot"))
        if not godot:
            raise ValueError("Godot 4.5.1 is missing from the official setup location")
        version_log = run / "godot-version.log"
        if run_logged([godot, "--version"], version_log, repo, env):
            raise ValueError("Godot version probe failed")
        version = version_log.read_text(encoding="utf-8").strip()
        if not (version == plan["engine_version"] or version.startswith(plan["engine_version"] + ".")):
            raise ValueError(f"Unexpected Godot version {version}")
        env["GODOT_BIN"] = str(Path(godot).resolve())
        record["environment"]["observed_engine_version"] = version
        record["environment"]["godot_binary_sha256"] = digest(Path(env["GODOT_BIN"]))
        if receipt and record["environment"]["godot_binary_sha256"] != receipt["godot_linux_binary_sha256"]:
            raise ValueError("Godot binary differs from the hash in the release receipt")
        probe = ["unshare", "--user", "--map-root-user", "--mount", "true"]
        if run_logged(probe, run / "unshare.log", evaluator, env):
            raise ValueError("unshare namespace preflight failed")
        out = run / "official"
        command = [
            str(python), "bin/bench", "run-task-matrix", "--out", str(out),
            "--mode", plan["mode"], "--game", plan["game"], "--case-id", plan["case_id"],
            "--agent-backend", "command", "--agent-command", "true", "--agent-timeout", "60",
            "--agent-sandbox", plan["sandbox"], "--engine", "auto", "--visual-judge", "none",
        ]
        record.update(command=command, task_inventory_sha256=digest(inventory))
        save_json(run / "attempt.json", record)
        record["exit_code"] = run_logged(command, run / "matrix.log", evaluator, env)
        summary = out / "summary.csv"
        if not summary.is_file():
            return finish(run, record, "blocked", "the official matrix produced no summary")
        with summary.open(encoding="utf-8-sig", newline="") as file:
            rows = list(csv.DictReader(file))
        record["actual"] = rows
        if len(rows) != 1:
            return finish(run, record, "not_matched", "expected exactly one selected case")
        row = rows[0]
        raw = out / "runs" / plan["game"] / plan["mode"] / plan["case_id"] / "evaluation/report.json"
        report = None
        if raw.is_file():
            record["official_report"] = raw.relative_to(run).as_posix()
            report = load_json(raw)
        return finish(run, record, *classify_swe(plan, row, report, record["exit_code"]))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        return finish(run, record, "blocked", str(exc))


def status(plan: dict) -> int:
    compatible_legs: dict[str, dict[str, set[str]]] = {}
    plan_sha256 = digest(PLAN)
    for path in sorted(RUNS.glob("*/attempt.json")):
        data = load_json(path)
        print(f"{data['run_id']}  {data['status']}  {data.get('reason', '')}")
        if data["status"] != "matched" or data["task"] not in plan["ue"]["tasks"]:
            continue
        if data["plan_sha256"] != plan_sha256:
            continue
        environment = {
            key: value for key, value in data["environment"].items()
            if key != "scratch_free_bytes_start"
        }
        configuration = json.dumps([
            data.get("launcher_sha256"), data["host"], environment, data["input_sha256"],
        ], sort_keys=True)
        compatible_legs.setdefault(data["task"], {}).setdefault(configuration, set()).add(data["leg"])
    print("\nUE qualification under the current plan:")
    for task, description in plan["ue"]["tasks"].items():
        required = set(description["legs"])
        qualified = any(required <= legs for legs in compatible_legs.get(task, {}).values())
        print(f"{task}  {'qualified' if qualified else 'pending'}")
    return 0


def main() -> int:
    plan = load_json(PLAN)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ue-root", type=Path, default=Path(plan["ue"]["default_root"]))
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("preflight")
    sub.add_parser("status")
    ue = sub.add_parser("run-ue")
    ue.add_argument("task", choices=plan["ue"]["tasks"])
    ue.add_argument("leg", choices=["empty", "reference"])
    swe = sub.add_parser("run-swe")
    swe.add_argument("repository", type=Path)
    swe.add_argument("--source-receipt", type=Path, help="verify an official commit archive and extracted files")
    swe.add_argument("--evaluator-revision", help="pin an upstream evaluator fix with the same task data")
    args = parser.parse_args()
    if args.action == "preflight":
        return preflight(plan, args.ue_root.resolve())
    if args.action == "run-ue":
        return run_ue(plan["ue"], args.ue_root.resolve(), args.task, args.leg)
    if args.action == "run-swe":
        swe_plan = plan["swe_game"]
        if args.evaluator_revision:
            if not re.fullmatch(r"[0-9a-f]{40}", args.evaluator_revision):
                swe.error("--evaluator-revision requires a full Git SHA")
            swe_plan = {**swe_plan, "base_release_revision": swe_plan["revision"],
                        "revision": args.evaluator_revision}
        return run_swe(swe_plan, args.repository.resolve(), args.source_receipt)
    return status(plan)


if __name__ == "__main__":
    raise SystemExit(main())
