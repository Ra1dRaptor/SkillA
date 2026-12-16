#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 4 修订回归探针（Rule-47 机器检查）：协作减负、意图转入业务与工作台读数。

覆盖第 3 版独立审核确认的阻断与 P2：
  V-02 手动 OFFERED 终答缺接力指令时 Stop 拦截并给同票据文本；工作台分开生产待办/独立审核/最终验收；
       返工未领取不显示上版 100% 并投影重开项。
  V-03 口语待分流可经 --plan-for 的同一输入事件转为可执行待办（单/多项）；空清单下写文件被拒；
       「收到，谢谢。」等组合确认语被拒；仅刷新日志的同成品送审被拦截并进入诊断阶段。
  WorkBuddy 工作区级 hook 包装器对子目录中的待办项目给出相同判断。

用法：
    python -B -X utf8 scripts/test_round4.py --self-test
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import relay  # noqa: E402
import task_guard  # noqa: E402
from protocol_lib import quality, state  # noqa: E402

ENV = {**os.environ, "CODEBUDDY_SAFE_DELETE_ENABLED": "0", "PYTHONUTF8": "1"}


def expect(condition, message):
    if not condition:
        raise AssertionError(message)


def cli(script, *args, cwd=None, stdin=None, timeout=60):
    return subprocess.run([sys.executable, "-B", "-X", "utf8", str(SCRIPTS / script), *map(str, args)],
                          cwd=str(cwd or ROOT), env=ENV, input=stdin, capture_output=True, text=True,
                          encoding="utf-8", timeout=timeout)


def relay_call(archive, project, task, action, work, agent, session, req=None, ticket=None, receiver=None, review=False):
    args = ["--archive-root", archive, "--project", project, "--task", task, action, "--agent", agent,
            "--session", session, "--workspace", work]
    if ticket:
        args += ["--parent-ticket" if action == "publish" else "--ticket", ticket]
    if action == "publish":
        args += ["--to", receiver] if receiver else (["--review"] if review else [])
    if req is not None:
        cfg = work / ("request-" + action + ".json")
        cfg.write_text(json.dumps(req, ensure_ascii=False), encoding="utf-8")
        args += ["--request", cfg]
    proc = cli("relay.py", *args)
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        out = {"raw": proc.stdout, "err": proc.stderr}
    return proc.returncode, out


def workbench(archive, task):
    proc = cli("workbench.py", "--archive-root", archive, "status")
    expect(proc.returncode == 0, proc.stdout + proc.stderr)
    return next(row for row in json.loads(proc.stdout)["tasks"] if row["task"] == task)


def case_triage_flow(base: Path):
    archive = base / "archive"
    expect(cli("workbench.py", "--archive-root", archive, "init", "--project", "demo").returncode == 0, "init")
    work = base / "speech"
    work.mkdir()
    expect(cli("task_guard.py", "--root", work, "--init", "intent-test-4", "--session-id", "i").returncode == 0, "guard init")
    sample = "这两份账对不上，给总监开会时用，待确认款先不算，原表别动。"
    proc = cli("task_guard.py", "--root", work, "--submit", "--session-id", "i", "--event-id", "oral-source", stdin=sample)
    event = json.loads(proc.stdout)
    expect(event["kind"] == "triage" and event["item_id"], f"口语应进入待分流：{event}")
    key = event["item_id"]
    decision = task_guard.decision(work)
    expect(decision["decision"] == "WAIT" and decision["ready"] == [] and decision["triage"] == [key], decision)
    # PreToolUse: empty checklist triage project blocks business writes
    hook = {"hook_event_name": "PreToolUse", "session_id": "i", "cwd": str(work), "tool_name": "Write",
            "tool_input": {"file_path": str(work / "output.md")}}
    proc = cli("task_guard.py", "--root", work, "--hook", "--hook-host", "cli", stdin=json.dumps(hook))
    out = json.loads(proc.stdout)
    expect(out.get("hookSpecificOutput", {}).get("permissionDecision") == "deny", f"空清单待分流未拦截写入：{out}")
    # workspace-level wrapper used by WorkBuddy Craft (cwd = parent workspace, project nested)
    hook_sub = {**hook, "cwd": str(base)}
    proc = cli("hooks.py", "--hook", "--hook-host", "ide", stdin=json.dumps(hook_sub), cwd=base)
    out = json.loads(proc.stdout)
    # /archive has no TASK_FLOW/PENDING -> no project -> allow
    expect(out.get("continue") is True, "非项目目录不应拦截")
    ws = base / "ws-level"
    nested = ws / "work"
    nested.mkdir(parents=True)
    expect(cli("task_guard.py", "--root", nested, "--init", "work", "--session-id", "i").returncode == 0, "nested init")
    ev = json.loads(cli("task_guard.py", "--root", nested, "--submit", "--session-id", "i", "--event-id", "n1",
                        stdin="这几个说法哪个靠谱？我想定明年的方案。").stdout)
    expect(ev.get("kind") == "triage", ev)
    hook_nested = {"hook_event_name": "PreToolUse", "session_id": "i", "cwd": str(ws),
                   "tool_name": "Write", "tool_input": {"file_path": str(nested / "x.md")}}
    proc = cli("hooks.py", "--hook", "--hook-host", "ide", stdin=json.dumps(hook_nested), cwd=ws)
    out = json.loads(proc.stdout)
    expect(out.get("hookSpecificOutput", {}).get("permissionDecision") == "deny",
           f"工作区级包装器未对子目录待分流拦截：{out} {proc.stderr[:200]}")
    # after the triage event is planned as a task, the same write is allowed through the wrapper
    pn = nested / "n.json"
    pn.write_text(json.dumps([{"goal": "新建对账报告", "criterion": "已确认金额可复算", "depends_on": []}], ensure_ascii=False), encoding="utf-8")
    proc = cli("task_guard.py", "--root", nested, "--plan-for", ev["item_id"], "--plan-file", pn)
    expect(proc.returncode == 0, f"嵌套项目细化失败：{proc.stdout}{proc.stderr}")
    out = json.loads(cli("hooks.py", "--hook", "--hook-host", "ide", stdin=json.dumps(hook_nested), cwd=ws).stdout)
    expect(out.get("continue") is True, f"转入任务后包装器仍拦截：{out}")
    # single deliverable plan converts same event to task
    single = [{"goal": "新建对账报告", "criterion": "已确认金额可复算，待确认款排除，原表不动", "depends_on": []}]
    p = work / "single.json"
    p.write_text(json.dumps(single, ensure_ascii=False), encoding="utf-8")
    proc = cli("task_guard.py", "--root", work, "--plan-for", key, "--plan-file", p)
    expect(proc.returncode == 0, f"单交付项细化失败：{proc.stdout}{proc.stderr}")
    decision = task_guard.decision(work)
    expect(decision["decision"] == "CONTINUE" and decision.get("next_id") == key, f"细化后首项仍待分流：{decision}")
    # three items converts and primary is executable immediately
    work2 = base / "speech3"
    work2.mkdir()
    cli("task_guard.py", "--root", work2, "--init", "intent3", "--session-id", "i")
    key2 = json.loads(cli("task_guard.py", "--root", work2, "--submit", "--session-id", "i", "--event-id", "o2",
                          stdin=sample).stdout)["item_id"]
    triple = single + [{"goal": "核原表", "criterion": "原表字节不变", "depends_on": []},
                       {"goal": "核待确认口径", "criterion": "从确认列排除待确认", "depends_on": []}]
    p2 = work2 / "triple.json"
    p2.write_text(json.dumps(triple, ensure_ascii=False), encoding="utf-8")
    proc = cli("task_guard.py", "--root", work2, "--plan-for", key2, "--plan-file", p2)
    expect(proc.returncode == 0, f"三项细化失败：{proc.stdout}{proc.stderr}")
    decision = task_guard.decision(work2)
    expect(decision["decision"] == "CONTINUE" and decision.get("next_id") == key2 and not decision.get("triage"),
           f"三项细化后首项仍在待分流：{decision}")
    hook2 = {"hook_event_name": "PreToolUse", "session_id": "i", "cwd": str(work2), "tool_name": "Write",
             "tool_input": {"file_path": str(work2 / "out.md")}}
    out = json.loads(cli("task_guard.py", "--root", work2, "--hook", "--hook-host", "cli", stdin=json.dumps(hook2)).stdout)
    expect(out.get("continue") is True, f"转入任务后写入仍被拦截：{out}")
    return ["triage:待分流与写入前拦截", "triage:单/多项细化后首项可执行", "hooks:工作区级包装器"]


def case_ack_variants(base: Path):
    archive = base / "archive"
    work = base / "clarify"
    work.mkdir()
    (work / "PENDING.md").write_text("- [ ] Q-01 复核报表口径\n  - 验收判据：账期与对账原件口径一致\n  - 依赖：无\n  - 证据：\n", encoding="utf-8")
    expect(cli("task_guard.py", "--root", work, "--init", "ack-test", "--session-id", "q").returncode == 0, "init")
    plan = {"goal": "给审阅者能复算的账期报告", "producer": "workbuddy", "reviewer": "codex", "items": ["Q-01"],
            "artifacts": ["report.md"],
            "questions": [{"id": "month", "question": "是看 11 月还是 12 月？", "items": ["Q-01"], "why": "原件两期均有"}]}
    rc, _ = relay_call(archive, "demo", "ack-test", "prepare", work, "workbuddy", "q", plan)
    expect(rc == 0, "prepare")
    bad_variants = ("收到。", "收到，谢谢。", "谢谢，收到", "好的，明白了", "嗯嗯，辛苦了", "OK, thanks!", "知道了，谢谢您", "收到收到", "好的好的谢谢")
    for index, bad in enumerate(bad_variants):
        req = {"answers": [{"id": "month", "answer": bad, "source": f"用户消息 #{index + 1}"}]}
        rc, out = relay_call(archive, "demo", "ack-test", "clarify", work, "workbuddy", "q", req)
        expect(rc != 0, f"组合确认语被接受：{bad!r} -> {out}")
    data = quality.load(relay.location(archive, "demo", "ack-test"))
    expect(data["answers"] == {} and [q["id"] for q in quality.unanswered(data)] == ["month"], "拒绝后仍待答")
    for good in ("12 月", "12月，因为总监看全年", "用11月的口径"):
        rc, out = relay_call(archive, "demo", "ack-test", "clarify", work, "workbuddy", "q",
                             {"answers": [{"id": "month", "answer": good, "source": "用户消息 #9"}]})
        expect(rc == 0, f"有效答复被拒：{good} -> {out}")
        break
    return ["ack:组合确认语全部被拒", "ack:有效月份被接受"]


def case_manual_offer(base: Path):
    archive = base / "archive"
    project, task = "demo", "manual-offer"
    origin = base / "origin"
    origin.mkdir()
    report = "result.txt"
    (origin / report).write_text("Confirmed total: 105 CNY.\n", encoding="utf-8")
    (origin / "PENDING.md").write_text("- [ ] R-01 对账文件\n  - 验收判据：对账总额与原件一致\n  - 依赖：无\n  - 证据：\n", encoding="utf-8")
    expect(cli("task_guard.py", "--root", origin, "--init", task, "--session-id", "p0").returncode == 0, "init")
    plan = {"goal": "交付对账文件", "producer": "workbuddy", "reviewer": "codex", "items": ["R-01"], "artifacts": [report]}
    rc, _ = relay_call(archive, project, task, "prepare", origin, "workbuddy", "p0", plan)
    expect(rc == 0, "prepare")
    draft = {"goal": plan["goal"], "scope": "isolated fixture", "stage": "自检完成，待独立审核", "next": "核对总额",
             "files": [report], "changes": [], "decisions": [], "attempts": [], "completed": [], "open": []}
    (origin / "check.txt").write_text("Producer ran the script and confirmed the total is 105.\n", encoding="utf-8")
    rc, _ = cli_done(origin, "R-01", "check.txt")
    expect(rc == 0, "close item")
    rc, out = relay_call(archive, project, task, "self-check", origin, "workbuddy", "p0",
                         {"checks": [{"id": "R-01", "observed": "105 与原件一致", "evidence": "check.txt"}]})
    expect(rc == 0, f"self-check: {out}")
    rc, offer = relay_call(archive, project, task, "publish", origin, "workbuddy", "p0", draft, receiver="codex")
    expect(rc == 0 and offer["state"] == "OFFERED", f"publish: {offer}")
    ticket = offer["ticket"]
    # arrange an anchor so the Stop hook finds the relay base (configure_local_hooks also creates one)
    expect(cli("task_guard.py", "--root", origin, "--setup-wb-hooks", "--hook-host", "cli").returncode == 0, "hooks")
    stop = {"hook_event_name": "Stop", "session_id": "p0", "cwd": str(origin),
            "last_assistant_message": "已完成，等待审核。"}
    proc = cli("task_guard.py", "--root", origin, "--hook", "--hook-host", "cli", stdin=json.dumps(stop))
    out = json.loads(proc.stdout)
    expect(out.get("continue") is False and ticket in out.get("reason", ""), f"漏指令终答未被拦截：{out}")
    # with the block present the Stop is allowed and receipt records delivery
    with_block = {"last_assistant_message": "已完成。\n\n" + offer["prompt"]}
    out2 = json.loads(cli("task_guard.py", "--root", origin, "--hook", "--hook-host", "cli", stdin=json.dumps({**stop, **with_block})).stdout)
    expect(out2.get("continue") is True, f"带指令终答被误拦：{out2}")
    base_path = relay.location(archive, project, task)
    receipt = json.loads((base_path / "handoff-receipts" / (state.sha(ticket.encode()) + ".json")).read_text("utf-8"))
    expect(receipt.get("delivered") is True and receipt.get("ticket") == ticket, f"送达回执缺失：{receipt}")
    # workbench: prompt and handoff state visible; 0-based task still not user-review
    view = workbench(archive, task)
    expect(view["state"] == "OFFERED" and view["prompt"] == offer["prompt"], "工作台提示词与发审同源")
    expect(view["handoff"] and view["handoff"].get("delivered") is True, f"工作台未显示送达：{view.get('handoff')}")
    expect(view["final_view"] == "未到终验" and view["review_view"]["phase"] == "reviewing", (view.get("final_view"), view.get("review_view")))
    # relay prompt command returns same block; stale/claimed tickets refused
    proc = cli("relay.py", "--archive-root", archive, "--project", project, "--task", task, "prompt")
    expect(proc.returncode == 0 and json.loads(proc.stdout)["prompt"] == offer["prompt"], "relay prompt 同源")
    reviewer = base / "reviewer"
    reviewer.mkdir()
    rc, claimed = relay_call(archive, project, task, "claim", reviewer, "codex", "r0", ticket=ticket)
    expect(rc == 0, f"claim: {claimed}")
    proc = cli("relay.py", "--archive-root", archive, "--project", project, "--task", task, "prompt")
    expect(proc.returncode != 0, "已领取修订不应再生成接力指令")
    return ["manual:漏指令终答被 Stop 拦截", "manual:带指令放行并记录送达", "workbench:三栏分离并显示送达", "relay:prompt 同源且领取后失效"]


def cli_done(work: Path, ident: str, evidence: str):
    proc = cli("task_guard.py", "--root", work, "--close-item", ident, "--evidence", evidence)
    return proc.returncode, proc.stdout


def case_no_progress(base: Path):
    archive = base / "archive"
    project, task = "demo", "no-change-4"
    origin = base / "producer4"
    origin.mkdir()
    report = "result.txt"
    fixed = b"Confirmed total: 105 CNY. Reporting date: omitted.\n"
    (origin / report).write_bytes(fixed)
    asset_sha = hashlib.sha256(fixed).hexdigest()
    (origin / "PENDING.md").write_text("- [ ] R-01 最终对账文件出现所选日期\n  - 验收判据：最终对账文件出现所选日期\n  - 依赖：无\n  - 证据：\n", encoding="utf-8")
    expect(cli("task_guard.py", "--root", origin, "--init", task, "--session-id", "p0").returncode == 0, "init")
    plan = {"goal": "交付一份日期齐备的对账文件", "producer": "workbuddy", "reviewer": "codex", "items": ["R-01"], "artifacts": [report]}
    rc, _ = relay_call(archive, project, task, "prepare", origin, "workbuddy", "p0", plan)
    expect(rc == 0, "prepare")
    draft = {"goal": plan["goal"], "scope": "isolated fixture", "stage": "自检完成待审核", "next": "出现日期",
             "files": [report], "changes": [], "decisions": [], "attempts": [], "completed": [], "open": []}
    previous = None
    production = origin
    seen = []
    for turn in range(4):
        if previous:
            (base / f"wb-claim-{turn}").mkdir(exist_ok=True)
            rc, rec = relay_call(archive, project, task, "claim", base / f"wb-claim-{turn}", "workbuddy", f"p{turn + 1}", ticket=previous["ticket"])
            expect(rc == 0, f"claim producer turn {turn}: {rec}")
            production = Path(rec["continuation_workspace"])
            expect((production / report).read_bytes() == fixed, "业务成品应保持同字节")
        ev = f"log-{turn}.txt"
        (production / ev).write_text(f"Run number {turn}: opened the file; producer claims the date is present.\n", encoding="utf-8")
        rc, _ = cli_done(production, "R-01", ev)
        expect(rc == 0, "close item")
        req = {"checks": [{"id": "R-01", "observed": "Producer says the date comparison is done.", "evidence": ev}]}
        if previous:
            req["repairs"] = [{"id": "R-01", "change": "Repeated the same file-open check", "evidence": ev, "root_cause": "Date field is omitted."}]
        rc, out = relay_call(archive, project, task, "self-check", production, "workbuddy", f"p{turn + 1}" if previous else "p0", req, ticket=previous["ticket"] if previous else None)
        if rc != 0:
            print("  self-check refused at turn", turn, ":", out.get("reason", "")[:120])
            if seen and isinstance(seen[-1], dict):
                seen[-1]["refused_self_check"] = out.get("reason", "")[:120]
            else:
                seen.append({"turn": turn, "refused_self_check": out.get("reason", "")[:120]})
            break
        this_draft = dict(draft)
        if previous:
            this_draft["completed"] = [{"item": "R-01", "evidence": ev}]
        rc, offer = relay_call(archive, project, task, "publish", production, "workbuddy", f"p{turn + 1}" if previous else "p0", this_draft, ticket=previous["ticket"] if previous else None, receiver="codex")
        expect(rc == 0, f"publish turn {turn}: {offer}")
        (base / f"cx-claim-{turn}").mkdir(exist_ok=True)
        rc, rec = relay_call(archive, project, task, "claim", base / f"cx-claim-{turn}", "codex", f"r{turn}", ticket=offer["ticket"])
        expect(rc == 0, f"claim reviewer: {rec}")
        rwork = Path(rec["continuation_workspace"])
        rev_ev = f"read-{turn}.txt"
        (rwork / rev_ev).write_text(f"Independent read {turn}: raw file still omits the date.\n", encoding="utf-8")
        decision = {"id": "R-01", "outcome": "fail", "observed": "Date omitted in final artifact.",
                    "expected": "Reporting date appears in final artifact.", "next": "Render the selected date and open the actual file.",
                    "evidence": rev_ev}
        rc, returned = relay_call(archive, project, task, "review", rwork, "codex", f"r{turn}", {"checks": [decision]}, ticket=offer["ticket"])
        expect(rc == 0, f"review: {returned}")
        board = workbench(archive, task)
        seen.append({"turn": turn, "candidate": offer["revision"], "returned": returned["revision"],
                     "phase": returned.get("quality", {}).get("phase"), "repeat_ids": returned.get("quality", {}).get("repeat_ids"),
                     "board_phase": board["review_view"]["phase"] if board.get("review_view") else None,
                     "board_percent": board["progress"].get("percent"), "estimate": board["progress"].get("estimated_percent"),
                     "board_stale": board["progress"].get("stale")})
        previous = returned
        expect(board["progress"].get("percent") is None and board["progress"].get("stale") is True,
               f"返工未领取时仍显示百分比：{board['progress']}")
        expect(board["progress"].get("estimated_percent") is None, f"预计偏高：{board['progress']}")
        expect(board["review_view"]["phase"] in ("repairing", "diagnose"), board["review_view"])
        if board["review_view"]["phase"] == "diagnose":
            # relay prompt gives current ticket; the next producer sending the same log content is refused
            (base / f"wb-claim-{turn + 1}").mkdir(exist_ok=True)
            rc2, rec2 = relay_call(archive, project, task, "claim", base / f"wb-claim-{turn + 1}", "workbuddy", f"p{turn + 1}", ticket=previous["ticket"])
            expect(rc2 == 0, rec2)
            prod2 = Path(rec2["continuation_workspace"])
            (prod2 / "same-log.txt").write_text(f"Run number {turn}: opened the file; producer claims the date is present.\n", encoding="utf-8")
            rc3, d3 = cli_done(prod2, "R-01", "same-log.txt")
            expect(rc3 == 0, d3)
            rc4, out4 = relay_call(archive, project, task, "self-check", prod2, "workbuddy", f"p{turn + 1}",
                                   {"checks": [{"id": "R-01", "observed": "Producer says the date comparison is done.", "evidence": "same-log.txt"}],
                                    "repairs": [{"id": "R-01", "change": "Repeated the same file-open check", "evidence": "same-log.txt", "root_cause": "Date field is omitted."}]},
                                   ticket=previous["ticket"])
            expect(rc4 != 0, f"诊断阶段后同内容日志仍被接受自检：{out4}")
            seen[-1]["diagnose_refused_self_check"] = out4.get("reason", "")[:100]
            break
    # Expect: with the narrowed business signature, the very first return round is already refused
    # when only logs change (stronger than diagnose). diagnose is also accepted if hit.
    diag = [s for s in seen if isinstance(s, dict) and s.get("phase") in ("diagnose", "escalate")]
    refused = [s for s in seen if isinstance(s, dict) and "成品（artifacts）字节未变化" in str(s.get("refused_self_check"))]
    expect(diag or refused, f"无业务进展未被拦截：{seen}")
    return ["noprogress:" + json.dumps(seen, ensure_ascii=False)]


def _g_expect(cond, msg):
    if not cond:
        raise AssertionError(msg)


def _g_cli(script, *args, cwd=None, stdin=None, timeout=60):
    return subprocess.run([sys.executable, "-B", "-X", "utf8", str(SCRIPTS / script), *map(str, args)],
                          cwd=str(cwd or ROOT), env=ENV, input=stdin, capture_output=True, text=True,
                          encoding="utf-8", timeout=timeout)


def _g_relay(archive, project, task, action, work, agent, session, req=None, ticket=None, receiver=None):
    args = ["--archive-root", archive, "--project", project, "--task", task, action, "--agent", agent,
            "--session", session, "--workspace", work]
    if ticket:
        args += ["--parent-ticket" if action == "publish" else "--ticket", ticket]
    if action == "publish":
        args += ["--to", receiver] if receiver else ["--review"]
    if req is not None:
        cfg = work / ("gate-request-" + action + ".json")
        cfg.write_text(json.dumps(req, ensure_ascii=False), encoding="utf-8")
        args += ["--request", cfg]
    proc = _g_cli("relay.py", *args)
    try:
        return proc.returncode, json.loads(proc.stdout)
    except ValueError:
        return proc.returncode, {"raw": proc.stdout, "err": proc.stderr}


def _g_close(work, ident, evidence):
    return _g_cli("task_guard.py", "--root", work, "--close-item", ident, "--evidence", evidence).returncode


def case_substantive_gate(base):
    """Hard gate: return rounds need fresh resolvable completed; log-only change refused."""
    archive = base / "archive"
    project, task = "demo", "gate-4"
    _g_expect(_g_cli("workbench.py", "--archive-root", archive, "init", "--project", "demo").returncode == 0, "init")
    origin = base / "gate-origin"; origin.mkdir()
    (origin / "PENDING.md").write_text("- [ ] G-01 对账交付\n  - 验收判据：汇总金额正确\n  - 依赖：无\n  - 证据：\n", encoding="utf-8")
    (origin / "out.txt").write_text("merged: 100\n", encoding="utf-8")
    _g_cli("task_guard.py", "--root", origin, "--init", task, "--session-id", "p0")
    plan = {"goal": "交付对账结果", "producer": "workbuddy", "reviewer": "codex", "items": ["G-01"], "artifacts": ["out.txt"]}
    rc, out = _g_relay(archive, project, task, "prepare", origin, "workbuddy", "p0", plan)
    _g_expect(rc == 0, out)
    (origin / "e0.txt").write_text("producer ran the summary: 100\n", encoding="utf-8")
    _g_expect(_g_close(origin, "G-01", "e0.txt") == 0, "close e0")
    rc, out = _g_relay(archive, project, task, "self-check", origin, "workbuddy", "p0",
                          {"checks": [{"id": "G-01", "observed": "汇总 100 与原件一致", "evidence": "e0.txt"}]})
    _g_expect(rc == 0, out)
    draft = {"goal": plan["goal"], "scope": "isolated fixture", "stage": "自检完成待审核", "next": "核对金额",
             "files": ["out.txt"], "changes": [], "decisions": [], "attempts": [], "open": [], "completed": []}
    rc, offer = _g_relay(archive, project, task, "publish", origin, "workbuddy", "p0", draft, receiver="codex")
    _g_expect(rc == 0 and offer["state"] == "OFFERED", f"首轮送审不应被拦：{offer}")
    rev = base / "gate-rev"; rev.mkdir()
    rc, rec = _g_relay(archive, project, task, "claim", rev, "codex", "r0", ticket=offer["ticket"])
    _g_expect(rc == 0, rec)
    rw = Path(rec["continuation_workspace"])
    (rw / "r0.txt").write_text("independent read: number did not match\n", encoding="utf-8")
    rc, ret = _g_relay(archive, project, task, "review", rw, "codex", "r0",
                          {"checks": [{"id": "G-01", "outcome": "fail", "observed": "金额不符", "expected": "与原件一致",
                                       "next": "修正计算并复验", "evidence": "r0.txt"}]}, ticket=offer["ticket"])
    _g_expect(rc == 0 and ret["state"] == "OFFERED" and ret["quality"]["phase"] == "repairing", (rc, ret))
    (base / "gate-p1").mkdir()
    rc, rec = _g_relay(archive, project, task, "claim", base / "gate-p1", "workbuddy", "p1", ticket=ret["ticket"])
    _g_expect(rc == 0, rec)
    pw = Path(rec["continuation_workspace"])
    (pw / "out.txt").write_text("merged: 110\n", encoding="utf-8")
    (pw / "e1.txt").write_text("re-ran summary: 110\n", encoding="utf-8")
    _g_expect(_g_close(pw, "G-01", "e1.txt") == 0, "close e1")
    rc, out = _g_relay(archive, project, task, "self-check", pw, "workbuddy", "p1",
                          {"checks": [{"id": "G-01", "observed": "110 与修正后原件一致", "evidence": "e1.txt"}],
                           "repairs": [{"id": "G-01", "change": "修正金额并重算", "evidence": "e1.txt", "root_cause": "按旧口径取值"}]},
                          ticket=ret["ticket"])
    _g_expect(rc == 0, f"有变化的返工自检应通过：{out}")
    rc, out = _g_relay(archive, project, task, "publish", pw, "workbuddy", "p1",
                          {**draft, "completed": []}, ticket=ret["ticket"], receiver="codex")
    _g_expect(rc != 0 and "completed" in str(out), f"返工轮缺 completed 应被拒绝：{out}")
    rc, out = _g_relay(archive, project, task, "publish", pw, "workbuddy", "p1",
                          {**draft, "completed": [{"item": "G-01", "evidence": "no-such-file.txt"}]}, ticket=ret["ticket"], receiver="codex")
    _g_expect(rc != 0, f"不可核的完成后证据应被拒绝：{out}")
    rc, offer2 = _g_relay(archive, project, task, "publish", pw, "workbuddy", "p1",
                             {**draft, "completed": [{"item": "G-01", "evidence": "e1.txt"}]}, ticket=ret["ticket"], receiver="codex")
    _g_expect(rc == 0 and offer2["state"] == "OFFERED", f"带可核 completed 的返工送审应通过：{offer2}")
    (base / "gate-r2").mkdir()
    rc, rec = _g_relay(archive, project, task, "claim", base / "gate-r2", "codex", "r1", ticket=offer2["ticket"])
    rw2 = Path(rec["continuation_workspace"])
    (rw2 / "r1.txt").write_text("independent read: date still omitted\n", encoding="utf-8")
    rc, ret2 = _g_relay(archive, project, task, "review", rw2, "codex", "r1",
                           {"checks": [{"id": "G-01", "outcome": "fail", "observed": "日期仍缺", "expected": "有日期",
                                        "next": "补日期", "evidence": "r1.txt"}]}, ticket=offer2["ticket"])
    _g_expect(rc == 0 and ret2["state"] == "OFFERED", ret2)
    (base / "gate-p2").mkdir()
    rc, rec = _g_relay(archive, project, task, "claim", base / "gate-p2", "workbuddy", "p2", ticket=ret2["ticket"])
    pw2 = Path(rec["continuation_workspace"])
    (pw2 / "e2.txt").write_text("producer re-ran summary: 110\n", encoding="utf-8")
    _g_expect(_g_close(pw2, "G-01", "e2.txt") == 0, "close e2")
    rc, out = _g_relay(archive, project, task, "self-check", pw2, "workbuddy", "p2",
                          {"checks": [{"id": "G-01", "observed": "又是 110", "evidence": "e2.txt"}],
                           "repairs": [{"id": "G-01", "change": "重跑汇总", "evidence": "e2.txt", "root_cause": "日期缺失"}]},
                          ticket=ret2["ticket"])
    _g_expect(rc != 0, f"同成品仅换日志自检应被拒绝：{out}")
    return ["gate:返工轮缺completed被拒", "gate:伪证据被拒", "gate:有可核进展通过", "gate:同成品仅日志自检被硬拦截"]



def case_plan_deliverable(base):
    """A plan/design document is finished when the document covers it: reviewer findings that
    belong to a LATER implementation phase are recorded as deferred and must NOT block sign-off."""
    archive = base / "archive"
    project, task = "demo", "plan-4"
    _g_expect(_g_cli("workbench.py", "--archive-root", archive, "init", "--project", "demo").returncode == 0, "init")
    origin = base / "plan-origin"; origin.mkdir()
    (origin / "PENDING.md").write_text("- [ ] P-01 方案计划书\n  - 验收判据：文档写清范围、数据规则与实施步骤\n  - 依赖：无\n  - 证据：\n", encoding="utf-8")
    (origin / "plan.md").write_text("# 方案\n范围/数据规则/实施步骤\n", encoding="utf-8")
    _g_cli("task_guard.py", "--root", origin, "--init", task, "--session-id", "p0")
    plan = {"goal": "产出一份完整方案文档", "producer": "workbuddy", "reviewer": "codex",
            "items": ["P-01"], "artifacts": ["plan.md"], "deliverable": "plan",
            "non_goals": ["数据库触发器行为", "导出文件哈希校验", "SQLite 并发备份"],
            "round_budget": {"max_review_rounds": 2}}
    rc, out = _g_relay(archive, project, task, "prepare", origin, "workbuddy", "p0", plan)
    _g_expect(rc == 0, f"方案类交付登记应通过：{out}")
    # 缺 non_goals 的方案类交付必须被拒（防止再次把实施项混进定稿门槛）
    bad = {**plan, "goal": "另一份方案"}
    bad.pop("non_goals")
    rc, out = _g_relay(archive, project, task, "prepare", origin, "workbuddy", "p0", bad)
    _g_expect(rc != 0 and "non_goals" in str(out), f"方案类交付缺 non_goals 应被拒：{out}")
    (origin / "e0.txt").write_text("producer self-check: doc covers all criteria\n", encoding="utf-8")
    _g_expect(_g_close(origin, "P-01", "e0.txt") == 0, "close e0")
    rc, out = _g_relay(archive, project, task, "self-check", origin, "workbuddy", "p0",
                          {"checks": [{"id": "P-01", "observed": "文档覆盖范围/数据规则/实施步骤", "evidence": "e0.txt"}]})
    _g_expect(rc == 0, out)
    draft = {"goal": plan["goal"], "scope": "isolated fixture", "stage": "方案定稿待审核", "next": "核文档",
             "files": ["plan.md"], "changes": [], "decisions": [], "attempts": [], "open": [], "completed": []}
    rc, offer = _g_relay(archive, project, task, "publish", origin, "workbuddy", "p0", draft, receiver="codex")
    _g_expect(rc == 0 and offer["state"] == "OFFERED", f"方案送审应通过：{offer}")
    rev = base / "plan-rev"; rev.mkdir()
    rc, rec = _g_relay(archive, project, task, "claim", rev, "codex", "r0", ticket=offer["ticket"])
    _g_expect(rc == 0, rec)
    rw = Path(rec["continuation_workspace"])
    (rw / "r0.txt").write_text("independent read: plan covers criteria; DB trigger unchecked\n", encoding="utf-8")
    rc, passed = _g_relay(archive, project, task, "review", rw, "codex", "r0",
                             {"checks": [{"id": "P-01", "outcome": "pass", "observed": "文档覆盖全部判据",
                                          "evidence": "r0.txt"}]}, ticket=offer["ticket"])
    _g_expect(rc == 0 and passed.get("state") == "INDEPENDENT_REVIEW_PASSED", f"方案文档满足判据应直接通过：{passed}")
    # 审核通过后由审核端送用户终验（--review），不再套返工循环
    args = ["--archive-root", archive, "--project", project, "--task", task, "publish", "--agent", "codex",
            "--session", "r0", "--workspace", rw, "--parent-ticket", offer["ticket"], "--review",
            "--return-to", "workbuddy"]
    cfg = rw / "plan-final.json"
    cfg.write_text(json.dumps({**draft, "goal": plan["goal"], "stage": "方案定稿", "next": "送终验"}, ensure_ascii=False), encoding="utf-8")
    proc = _g_cli("relay.py", *args, "--request", cfg)
    passed2 = json.loads(proc.stdout)
    _g_expect(proc.returncode == 0 and passed2.get("state") in ("AWAIT_USER_REVIEW", "OFFERED"),
              f"审核通过后应可送终验：{passed2}")
    # 延后验收项：审核端把实施期发现标 defer 后，不得阻断定稿（进入 deferred 而不是 blockers）
    origin2 = base / "plan-origin2"; origin2.mkdir()
    (origin2 / "PENDING.md").write_text("- [ ] P-02 方案计划书二版\n  - 验收判据：文档写清范围与规则\n  - 依赖：无\n  - 证据：\n", encoding="utf-8")
    (origin2 / "plan2.md").write_text("# 方案二版\n", encoding="utf-8")
    _g_cli("task_guard.py", "--root", origin2, "--init", "plan-4b", "--session-id", "p0")
    plan2 = {"goal": "产出方案文档二版", "producer": "workbuddy", "reviewer": "codex",
             "items": ["P-02"], "artifacts": ["plan2.md"], "deliverable": "plan",
             "non_goals": ["数据库触发器"], "round_budget": {"max_review_rounds": 2}}
    rc, out = _g_relay(archive, project, "plan-4b", "prepare", origin2, "workbuddy", "p0", plan2)
    _g_expect(rc == 0, out)
    (origin2 / "e.txt").write_text("self-check done\n", encoding="utf-8")
    _g_expect(_g_close(origin2, "P-02", "e.txt") == 0, "close p-02")
    rc, out = _g_relay(archive, project, "plan-4b", "self-check", origin2, "workbuddy", "p0",
                          {"checks": [{"id": "P-02", "observed": "文档覆盖范围与规则", "evidence": "e.txt"}]})
    _g_expect(rc == 0, out)
    draft2 = {**draft, "goal": plan2["goal"], "files": ["plan2.md"]}
    rc, offer3 = _g_relay(archive, project, "plan-4b", "publish", origin2, "workbuddy", "p0", draft2, receiver="codex")
    _g_expect(rc == 0 and offer3["state"] == "OFFERED", offer3)
    rev2 = base / "plan-rev2"; rev2.mkdir()
    rc, rec = _g_relay(archive, project, "plan-4b", "claim", rev2, "codex", "r0", ticket=offer3["ticket"])
    rw3 = Path(rec["continuation_workspace"])
    (rw3 / "r.txt").write_text("implementation-level finding: trigger untested\n", encoding="utf-8")
    rc, res = _g_relay(archive, project, "plan-4b", "review", rw3, "codex", "r0",
                       {"checks": [{"id": "P-02", "outcome": "unverifiable", "observed": "文档可读，触发器实现期才可验",
                                    "expected": "触发器的实施验收", "next": "实施阶段纳入验收", "evidence": "r.txt",
                                    "defer": "实施阶段 P1"}]}, ticket=offer3["ticket"])
    _g_expect(rc == 0 and res.get("state") == "INDEPENDENT_REVIEW_PASSED",
              f"标 defer 的实施期发现不应阻断方案定稿：{res}")
    return ["plan:方案交付须登记non_goals", "plan:文档满足判据即通过", "plan:审核通过后送终验",
            "plan:defer 发现不阻断定稿"]


def self_test():
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        done = []
        done += case_triage_flow(base)
        done += case_ack_variants(base)
        done += case_manual_offer(base)
        done += case_no_progress(base)
        done += case_substantive_gate(base)
        done += case_plan_deliverable(base)
    for line in done:
        print("  ok", line)
    print(f"[PASS] round4 regression probes {len(done)}/{len(done)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())
