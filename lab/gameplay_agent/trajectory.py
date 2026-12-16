"""Offline projection of gameplay events. Rebuild or follow a run from lab/."""

import argparse
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets

from .edit_delta import observed_delta
from .trajectory_view import TEMPLATE


def _number(n):
    return n if type(n) is int and n >= 0 else None


def tokens(usage):
    """Cached and reasoning tokens are subsets, never additive."""
    usage = usage if isinstance(usage, dict) else {}
    inputs = usage.get("prompt_tokens_details") or usage.get("input_tokens_details")
    outputs = usage.get("completion_tokens_details") or usage.get("output_tokens_details")
    return {
        "input": _number(usage.get("prompt_tokens", usage.get("input_tokens"))),
        "output": _number(usage.get("completion_tokens", usage.get("output_tokens"))),
        "cached": _number(usage.get("prompt_cache_hit_tokens", (inputs or {}).get("cached_tokens")
                                    if isinstance(inputs, dict) else None)),
        "reasoning": _number(outputs.get("reasoning_tokens") if isinstance(outputs, dict) else None),
    }


def _events(run):
    path = run / "events.jsonl"
    if not path.is_file():
        return
    with path.open("rb") as stream:
        for line, raw in enumerate(stream, 1):
            try:
                event = json.loads(raw)
                if isinstance(event, dict) and isinstance(event.get("kind"), str):
                    yield line, event
                    continue
            except (ValueError, RecursionError):
                pass
            yield line, {"kind": "invalid_line", "reason": f"第 {line} 行不完整或损坏"}


def _issue(event):
    kind = event["kind"]
    if kind in ("protocol_error", "stage_incomplete", "span_error", "invalid_line",
                "diagnosis_fallback", "probe_deferred", "retry_deferred", "scene_contrast_unavailable"):
        return event.get("reason") or kind
    if kind == "tool_call":
        if event.get("ok") is False:
            return event.get("output") or "工具失败"
        if event.get("tool") == "verify_owner_edit":
            try:
                result = json.loads(event["output"])
                if isinstance(result, dict) and result.get("applied") is False:
                    return "隔离试改未采纳 · " + str(result.get("status"))
            except (KeyError, TypeError, ValueError):
                pass
    if kind == "baseline_guard_mismatch":
        return f"原版未确认的回归检查 {event.get('check_indices', [])}"
    if kind == "repair_checkpoint":
        return "进入修复阶段最后一次调用，尚无已保存的变更"
    if kind == "reverse_edit_warning":
        return "拟议修改将撤销上一笔写入，已暂停该次写入"
    if kind == "check_preflight" and event.get("issues"):
        return "验收条件需要复核 · " + str(event["issues"][0].get("reason", ""))
    if kind in ("scene_trial", "component_trial") and event.get("status") in (
            "rejected", "deferred", "inconclusive", "unconfirmed"):
        return event.get("reason") or event["status"]
    if kind == "model_reply" and event.get("finish_reason") in ("length", "max_output_tokens"):
        return "输出达到上限"
    if kind == "baseline_replan" and event.get("adopted") is False:
        return "复现未得到失败目标"
    if kind in ("behavior_retry", "unqualified_target"):
        rows = event.get("gaps") or event.get("assessments") or [{}]
        return "证据待补充 · " + rows[0].get("reason", "unobserved")
    if kind in ("replay_checks_skipped", "diagnostic_checks_skipped", "diagnostic_probes_skipped"):
        return "未采用部分检查或探针"
    if kind in ("baseline", "candidate_checks"):
        checks = [row for row in event.get("checks", [])
                  if row.get("assessment", {}).get("authority") != "diagnostic"]
        if kind == "baseline":
            targets = [r for r in checks if r["check"]["purpose"] == "target"]
            if not targets:
                return "未冻结目标检查，无法证明修复"
            if not any(r["matched"] is False for r in targets):
                return "基线未测得失败目标"
        else:
            failed = [i for i, row in enumerate(checks) if row["matched"] is False]
            missing = [i for i, row in enumerate(checks) if row["matched"] is None]
            if failed or missing:
                return f"失败 {failed} · 未测得 {missing}"
    if kind == "reflection_decision" and event.get("rolled_back"):
        return "已回滚 · " + event["route"]
    if kind == "reflection_decision" and event.get("diagnostic_conflicts"):
        return "诊断读数冲突，需独立核查"
    if kind == "reflection_decision" and event.get("route") == "persist_repair":
        return "未检测到持久化修改"
    if kind == "handoff" and event.get("stage") == "review" and event.get("report", {}).get("revise"):
        return "复核要求修改"


def _investigate(row, reason):
    """Point to the relevant decision boundary, without claiming a root cause."""
    kind = row["kind"]
    if "reverses" in row:
        return "reflection.py · repair", "对照上次改动与中间的验证读数。相反操作可能是有意撤回，不能据此认定整个资产已还原。"
    if kind == "baseline_guard_mismatch":
        return "harness.py · execute", "先核对原版读数和预期值，再判断候选版本是否导致新问题。"
    if kind == "repair_checkpoint":
        return "harness.py · _stage", "检查是否反复读取同一范围，核对最后一次调用是否留下改动或明确的阻塞原因。"
    if kind == "tool" and row["label"] == "bp_edit":
        return "blueprint.py · invoke", "先核对具体操作、函数路径和引脚方向。比较编辑前的资产与重新打开后的连接。"
    if kind == "check_preflight":
        return "harness.py · _preflight_checks", "核对目标在原版是否失败、保留项是否成立，以及后续报告是否仍有对应检查。"
    if kind == "protocol_error" and row["stage"] == "reproduce":
        return "replay_review.py · _bound_check", "核对原始输入、物理帧、样本编号和读数类型。标量、区间与数组不能互换。"
    if kind == "baseline" and not row["data"].get("checks"):
        return "harness.py · execute", "本轮没有冻结任何检查。查看诊断报告和预检反馈，区分持久化修改与独立验收。"
    if kind in ("behavior_retry", "unqualified_target"):
        return "behavior.py · assess", "核对公开依据、真实动作、前置事件和有效时长，缺测与行为失败分开处理。"
    if kind in ("baseline", "baseline_replan", "replay_checks_skipped"):
        return "harness.py · _reproduce", "先核对原工程是否实际执行了输入，再查提交的目标样本是否绑定到对应读数。"
    if kind == "candidate_checks":
        return "harness.py · check", "逐项比较基线、候选及缺测原因，确认复测使用同一输入和选择器。"
    if kind in ("reflection_decision", "retry_deferred", "handoff"):
        return "reflection.py · repair", "对照实改路径、复核意见和保留版本，区分被回滚的尝试与最终候选。"
    if kind == "probe_deferred" or "Native tool-call budget" in reason:
        return "harness.py · verification_reserve / _observe", "按时间轴检查最后几次引擎调用，核对探查、试改和复测各自占用。"
    if kind == "tool":
        return "harness.py · _observe", "查看工具参数、返回和上层调用。隔离试改还需核对是否实际晋升到工作区。"
    if kind == "scene_trial":
        return "scene_trials.py · trial_contrasts", "核对场景声明、试改前后读数及未采纳原因。"
    if kind == "invalid_line":
        return "trace.py · emit", "核对原始日志行。写入仍在进行时稍后刷新。"
    if kind == "run_error":
        return "run_gameplay_agent.py · run_cell", "检查实验状态和最后一个未完成的请求或工具。"
    return "harness.py · _stage", "核对同轮模型回复、允许的动作和结束原因，检查下一轮是否已纠正。"


def _link_repeated_reads(rows):
    """Index exact readbacks across roles without inferring that reuse was safe."""
    first = {}
    count = 0
    for row in rows:
        if row["kind"] != "tool" or row["call"] is None or row["data"].get("isolated"):
            continue
        result = row.get("result", row["data"])
        revision, tool = result.get("evidence_revision"), result.get("tool")
        if (type(revision) is not int or result.get("ok") is not True
                or tool not in ("read", "inspect", "search", "list", "check", "bp_graph")
                or not isinstance(result.get("args"), dict) or not isinstance(result.get("output"), str)):
            continue
        key = revision, tool, json.dumps(result["args"], sort_keys=True), result["output"]
        prior = first.setdefault(key, row)
        if prior is not row:
            row["same_read_as"] = prior["id"]
            prior.setdefault("same_reads", []).append(row["id"])
            count += 1
    return count


def _link_reverse_edits(rows, flag):
    """Pair consecutive inverse deltas on the same target within a retained branch."""
    latest = {}
    count = 0
    for row in rows:
        if row["kind"] == "reflection_decision" and row["data"].get("rolled_back"):
            latest.clear()
        if row["kind"] != "tool" or row["data"].get("isolated"):
            continue
        result = row.get("result", row["data"])
        if result.get("ok") is not True or result.get("isolated"):
            continue
        delta = observed_delta(result)
        if not delta:
            if result.get("tool") in ("create", "copy", "archive", "edit", "bp_edit"):
                latest.clear()
            continue
        target, before, after = delta
        if before == after:
            continue
        prior = latest.get(target)
        if prior and prior[:2] == (after, before):
            prev = prior[2]
            row["reverses"] = prev["id"]
            prev["reversed_by"] = row["id"]
            action = "连线变更" if target[0] == "graph" else "文本替换"
            flag(row, f"{action}与事件 {prev['id']} 方向相反")
            count += 1
        latest[target] = before, after, row
    return count


def project(run):
    try:
        receipt = json.loads((run / "experiment.json").read_bytes())
    except (OSError, ValueError):
        receipt = {}
    meta = {k: receipt[k] for k in (
        "task", "engine", "model", "status", "error", "started_utc", "verification", "limits", "single",
        "trace_prompts", "guided_repair", "reflection_policy", "changed_files", "version", "trace_version"
    ) if k in receipt}
    rows, calls, messages, issues = {}, {}, {}, []
    running = meta.get("status") in ("generating", "preparing", "prepared")
    last = 0

    def flag(row, reason):
        reason = str(reason)[:400]
        row["issue"] = reason
        source, hint = _investigate(row, reason)
        issues.append({"id": row["id"], "line": row["line"], "stage": row["stage"],
                       "call": row.get("call"), "attempt": row.get("attempt"), "reason": reason,
                       "inspect": source, "hint": hint})

    for line, e in _events(run):
        kind = e["kind"]
        if kind == "prompt_message":
            messages[e["key"]] = e["message"]
            continue
        start = e.get("t", last)
        last = max(last, start)
        # Only attach by a recorded edge. Historical tools without ids stay unassigned.
        target = None
        if kind == "model_reply":
            target = calls.get(e.get("call"))
        elif kind == "tool_call":
            target = e.get("parent")
        elif kind in ("phase_end", "stage_end"):
            target = e.get("span")
        row = rows.get(target)
        if row is not None:
            row.update(result=e, end=start)
        else:
            ident = e.get("eid", line)
            category = {"model_request": "model", "model_reply": "model", "tool_start": "tool",
                        "tool_call": "tool", "stage_start": "stage", "phase_start": "phase"}.get(kind, kind)
            parent = rows.get(e.get("parent"), {})
            label = e.get("tool") if category == "tool" else e.get("stage") if category == "stage" else (
                e.get("phase") if category == "phase" else category)
            row = {"id": ident, "line": line, "kind": category, "label": label, "data": e,
                   "stage": e.get("stage") or e.get("phase") or "harness", "attempt": e.get("attempt", e.get("revision")),
                   "call": e.get("call"), "parent": parent.get("id"), "start": start}
            if kind == "tool_call":
                row.update(start=max(0, start - e.get("seconds", 0)), end=start)
            elif kind not in ("stage_start", "phase_start", "tool_start", "model_request"):
                row["end"] = start
            rows[ident] = row
            if category == "model":
                calls[e["call"]] = ident
        if kind == "model_reply":
            row["tokens"] = tokens(e.get("usage"))
        if reason := _issue(e):
            flag(row, reason)

    stats, totals, known = {}, Counter(), Counter()
    for row in rows.values():
        if "end" not in row and not running:
            flag(row, "缺少结束事件")
        if row["kind"] != "model":
            continue
        group = stats.setdefault(row["stage"], Counter())
        group["calls"] += 1
        for key, count in row.get("tokens", {}).items():
            if count is not None:
                totals[key] += count
                known[key] += 1
                group[key] += count
                group[key + "_known"] += 1
    if meta.get("error") or meta.get("status") == "interrupted":
        ident = max(rows, default=0) + 1
        rows[ident] = {"id": ident, "line": None, "kind": "run_error", "label": meta["status"],
                       "stage": "harness", "start": last, "end": last, "data": meta}
        flag(rows[ident], meta.get("error", "实验中断"))
    reverse_edits = _link_reverse_edits(rows.values(), flag)
    issues.sort(key=lambda issue: issue["id"])
    queries = [row for row in rows.values() if row["kind"] == "tool" and row["label"] == "query_evidence"]
    transfers = [row["data"] for row in rows.values() if row["kind"] == "role_evidence"]
    graph = {"queries": len(queries),
             "successful_queries": sum(row.get("result", row["data"]).get("ok") is True for row in queries),
             "handoffs": len(transfers), "chars": sum(item.get("chars", 0) for item in transfers)}
    return {"run": run.name, "meta": meta, "rows": list(rows.values()), "messages": messages, "seconds": last,
            "summary": {"calls": len(calls), "totals": totals, "known": known, "stages": stats,
                        "tools": sum(r["kind"] == "tool" for r in rows.values()),
                        "repeated_reads": _link_repeated_reads(rows.values()),
                        "reverse_edits": reverse_edits, "graph": graph,
                        "native": sum(bool(r.get("result", r["data"]).get("native_call")) for r in rows.values()
                                      if r["kind"] == "tool"),
                        "issues": issues}}


def _html(data, live=False):
    payload = json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    return TEMPLATE.replace("__LIVE__", json.dumps(live)).replace("__PAYLOAD__", payload)


def export(run, output=None):
    data = project(run)
    output = output or run
    output.mkdir(parents=True, exist_ok=True)
    (output / "trajectory.html").write_text(_html(data), encoding="utf-8")
    (output / "trajectory.json").write_text(json.dumps({"meta": data["meta"], **data["summary"]},
                                                       ensure_ascii=False, indent=2), encoding="utf-8")
    return data["summary"]


def serve(run):
    """Serve only this projection on loopback. No workspace file routes or commands."""
    route = "/" + secrets.token_urlsafe(20) + "/"

    class View(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}" or self.path not in (route, route+"data"):
                self.send_error(404)
                return
            data = project(run)
            page = self.path == route
            body = (_html(data, True) if page else json.dumps(data, allow_nan=False)).encode()
            self.send_response(200)
            self.send_header("Content-Type", ("text/html" if page else "application/json") + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), View) as server:
        print(f"http://127.0.0.1:{server.server_port}{route}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("run", type=Path, help="Directory containing events.jsonl and experiment.json")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--watch", action="store_true", help="Display a live run on a private loopback URL")
    mode.add_argument("--out", type=Path, help="Write a snapshot elsewhere, leaving the run untouched")
    args = p.parse_args()
    if not any((args.run / name).is_file() for name in ("experiment.json", "events.jsonl")):
        p.error("Expected a gameplay agent run directory")
    if args.watch:
        serve(args.run)
    else:
        summary = export(args.run, args.out)
        print((args.out or args.run) / "trajectory.html", len(summary["issues"]), "issues")


if __name__ == "__main__":
    main()
