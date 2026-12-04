"""Write an official Blueprint repair into a copy and score its overlay."""

import argparse
from pathlib import Path
import shutil
import subprocess
import sys

from calibrate import LAB, PLAN, check_assets, classify_ue, digest, finish, load_json
from calibrate import local_environment, new_attempt, run_logged, save_json, ue_inputs


TASKS = {
    "ue-door": ("BP_Door.uasset", "bp_resume_timeline.py"),
    "ue-inventory": ("BP_InventoryComponent.uasset", "bp_accumulate_inventory.py"),
}


def check_readback(reopened: dict, edit: dict | list) -> bool:
    edges = {
        (graph["name"], node["id"], pin["name"], target["node"], target["pin"])
        for graph in reopened["graphs"] for node in graph["nodes"]
        for pin in node["pins"] if pin["direction"] == "out" for target in pin["links"]
    }
    if isinstance(edit, list):
        added = [(row["graph"], row["from_node"], row["from_pin"], row["timeline"], row["new_pin"])
                 for row in edit]
        removed = [(row["graph"], row["from_node"], row["from_pin"], row["timeline"], row["old_pin"])
                   for row in edit]
    else:
        added = [(edit["graph"], *link) for link in edit["added"]]
        removed = [(edit["graph"], *link) for link in edit["removed"]]
    return set(added) <= edges and edges.isdisjoint(removed)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", nargs="?", choices=TASKS, default="ue-door")
    args = parser.parse_args()
    filename, writer = TASKS[args.task]
    run, record = new_attempt(args.task, "candidate")
    record["phase"] = "external_tool_pilot"
    env = local_environment()
    try:
        plan = load_json(PLAN)["ue"]
        root = Path(plan["default_root"]).resolve()
        repo, record["environment"] = ue_inputs(plan, root, env)
        task = plan["tasks"][args.task]
        spec = repo / "tasks" / task["basket"] / task["id"] / "task.md"
        relative = Path("Content/Tasks") / task["id"] / filename
        baseline = repo / "UE-projects" / task["substrate"] / relative
        work = run / "edit"
        copied = work / relative
        copied.parent.mkdir(parents=True)
        shutil.copyfile(baseline, copied)
        project = work / "BlueprintEdit.uproject"
        save_json(project, {"FileVersion": 3, "EngineAssociation": "5.8", "DisableEnginePluginsByDefault": True,
                            "Plugins": [{"Name": name, "Enabled": True}
                                        for name in ("PythonScriptPlugin", "EditorScriptingUtilities")]})
        scripts = LAB.parent / "scripts/ue"
        editor = root / "Engine/Binaries/Win64/UnrealEditor-Cmd.exe"
        flags = ["-Unattended", "-NullRHI", "-NoSplash", "-NoSound", "-NoP4", "-StdOut", "-FullStdOutLogOutput"]
        evidence = run / "edges.json"
        asset_path = "/Game/" + relative.with_suffix("").as_posix().removeprefix("Content/")
        env.update(CB_IR_ASSET=asset_path, CB_DOOR_EDITS=str(evidence), CB_INVENTORY_EDITS=str(evidence),
                   CB_IR_OUT=str(run / "reopened.json"), CB_IR_AUTORUN="1")
        record.update(upstream_task_id=task["id"], initial_sha256=digest(baseline),
                      input_sha256={path.name: digest(path) for path in (spec, scripts / writer,
                                                                       scripts / "bp_ir_dump.py")})
        save_json(run / "attempt.json", record)
        for script, log, result in ((writer, "edit.log", evidence),
                                    ("bp_ir_dump.py", "reopen.log", run / "reopened.json")):
            command = [str(editor), str(project), *flags, f"-ExecutePythonScript={(scripts / script).as_posix()}"]
            with (run / log).open("wb") as stream:
                code = subprocess.run(command, cwd=work, env=env, stdout=stream, stderr=subprocess.STDOUT,
                                      timeout=120).returncode
            if code or not result.is_file():
                return finish(run, record, "blocked", f"Unreal did not complete {script}")
        if not check_readback(load_json(run / "reopened.json"), load_json(evidence)):
            return finish(run, record, "not_matched", "Reopened Blueprint does not contain the saved links")
        submission = run / "submission"
        (submission / relative).parent.mkdir(parents=True)
        shutil.copyfile(copied, submission / relative)
        record["submission_sha256"] = {relative.as_posix(): digest(submission / relative)}
        if check_assets(repo, root, run, env):
            return finish(run, record, "blocked", "Official template content check failed")
        out = run / "official"
        command = [sys.executable, "-B", str(repo / "tools/verify-single/run_task.py"), "--task", str(spec),
                   "--submission", str(submission), "--harness", "filesystem", "--ue-root", str(root),
                   "--out-dir", str(out)]
        record["command"] = command
        save_json(run / "attempt.json", record)
        code = run_logged(command, run / "verifier.log", repo, env)
        report = load_json(out / "report.json")
        status, reason = classify_ue({**record, "leg": "reference"}, report, code, "")
        record["official_report"] = "official/report.json"
        return finish(run, record, status, "authored candidate passes official L1 and L2" if status == "matched" else reason)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return finish(run, record, "blocked", str(error))


if __name__ == "__main__":
    raise SystemExit(main())
