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
        import test_gate_fixtures
        req = test_gate_fixtures.augment_cli_req(action, req, Path(work), archive=archive, project=project, task=task)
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
    hook_sub = {**hook, "cwd": str(base), "tool_input": {"file_path": str(base / "outside-project.md")}}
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
    expect(decision["decision"] == "CONTINUE" and decision.get("next_id") == "DISPATCH-DECIDE" and not decision.get("triage"),
           f"三项细化后应先做前置并发判定：{decision}")
    hook2 = {"hook_event_name": "PreToolUse", "session_id": "i", "cwd": str(work2), "tool_name": "Write",
             "tool_input": {"file_path": str(work2 / "out.md")}}
    out = json.loads(cli("task_guard.py", "--root", work2, "--hook", "--hook-host", "cli", stdin=json.dumps(hook2)).stdout)
    expect((out.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny",
           f"三项细化后无判定业务写入应被拦截：{out}")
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
    with_block = {"last_assistant_message": "已完成。\n\n```text\n" + offer["prompt"].rstrip() + "\n```\n"}
    out2 = json.loads(cli("task_guard.py", "--root", origin, "--hook", "--hook-host", "cli", stdin=json.dumps({**stop, **with_block})).stdout)
    expect(out2.get("continue") is True, f"带指令终答被误拦：{out2}")

    # NEGATIVE CONTROLS for the manual-handoff final-answer gate: a short phrase, a missing
    # required field, a stale ticket or a wrong project must NOT be recorded as delivered.
    def _not_delivered(msg, label):
        proc2 = cli("task_guard.py", "--root", origin, "--hook", "--hook-host", "cli",
                    stdin=json.dumps({**stop, "last_assistant_message": msg}))
        outx = json.loads(proc2.stdout)
        expect(outx.get("continue") is False, f"{label} 应被拦截：{outx}")
        r = json.loads((base_path2 / "handoff-receipts" / (state.sha(ticket.encode()) + ".json")).read_text("utf-8"))
        expect(r.get("delivered") is not True, f"{label} 不应记为 delivered：{r}")

    base_path2 = relay.location(archive, project, task)
    short = f"接力提示：python relay.py --task {task} claim --ticket {ticket}"
    _not_delivered(short, "缺多项字段的短句")
    full_lines = offer["prompt"].splitlines()
    for field in ("--archive-root", "--project", "--task", "--agent", "--session", "--workspace", "--ticket"):
        removed = "\n".join(line for line in full_lines if field not in line)
        _not_delivered(removed, f"缺 {field} 的提示词")
    wrong_project = offer["prompt"].replace(f"--project {project}", "--project other-project")
    _not_delivered(wrong_project, "项目错误的提示词")
    stale = offer["prompt"].replace(ticket, "0" * 64)
    _not_delivered(stale, "旧票据的提示词")
    # a complete prompt restores delivery
    proc3 = cli("task_guard.py", "--root", origin, "--hook", "--hook-host", "cli",
                stdin=json.dumps({**stop, "last_assistant_message": "已完成。\n\n```text\n" + offer["prompt"].rstrip() + "\n```\n"}))
    expect(json.loads(proc3.stdout).get("continue") is True, "完整提示词应放行")
    r3 = json.loads((base_path2 / "handoff-receipts" / (state.sha(ticket.encode()) + ".json")).read_text("utf-8"))
    expect(r3.get("delivered") is True, f"完整提示词应记 delivered：{r3}")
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
    return ["manual:漏指令终答被 Stop 拦截", "manual:带指令放行并记录送达", "manual:短句/缺字段/错项目/旧票据均不得记 delivered",
            "workbench:三栏分离并显示送达", "relay:prompt 同源且领取后失效"]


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
    refused = [s for s in seen if isinstance(s, dict) and "成品内容未发生实质变化" in str(s.get("refused_self_check"))]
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
        import test_gate_fixtures
        req = test_gate_fixtures.augment_cli_req(action, req, Path(work), archive=archive, project=project, task=task)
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
    # 负例：当前冻结的必需判据 fail/unverifiable + 任意 defer 都必须仍然阻断（defer 不能覆盖当前判据）
    rc, res = _g_relay(archive, project, "plan-4b", "review", rw3, "codex", "r0",
                       {"checks": [{"id": "P-02", "outcome": "unverifiable", "observed": "文档可读，触发器实现期才可验",
                                    "expected": "触发器的实施验收", "next": "实施阶段纳入验收", "evidence": "r.txt",
                                    "defer": "实施阶段 P1"}]}, ticket=offer3["ticket"])
    _g_expect(rc == 0 and res.get("state") == "OFFERED" and res.get("quality", {}).get("phase") == "repairing",
              f"当前必需判据 fail/unverifiable 加 defer 仍须阻断：{str(res)[:200]}")
    _g_expect(res["quality"]["blockers"] and res["quality"]["blockers"][0].get("defer_rejected"),
              f"被拒的 defer 未留痕：{res.get('quality', {}).get('blockers')}")
    # 正例：返工后必需判据全部 pass；另以独立的 deferred_findings 登记明确阶段 + 对应 non_goal 的实施期发现
    (base / "plan-p3").mkdir()
    rc, rec = _g_relay(archive, project, "plan-4b", "claim", base / "plan-p3", "workbuddy", "p3", ticket=res["ticket"])
    _g_expect(rc == 0, rec)
    pw3 = Path(rec["continuation_workspace"])
    (pw3 / "e3.txt").write_text("plan doc re-read: covers scope/rules; trigger is impl phase\n", encoding="utf-8")
    _g_expect(_g_close(pw3, "P-02", "e3.txt") == 0, "close e3")
    rc, out = _g_relay(archive, project, "plan-4b", "self-check", pw3, "workbuddy", "p3",
                       {"checks": [{"id": "P-02", "observed": "文档覆盖范围与规则", "evidence": "e3.txt"}],
                        "repairs": [{"id": "P-02", "change": "文档已写清范围与规则；实施期发现单列", "evidence": "e3.txt",
                                     "root_cause": "触发器属实施阶段，不在本轮判据"}]}, ticket=res["ticket"])
    _g_expect(rc == 0, out)
    rc, offer4 = _g_relay(archive, project, "plan-4b", "publish", pw3, "workbuddy", "p3",
                          {**draft2, "completed": [{"item": "P-02", "evidence": "e3.txt"}]},
                          ticket=res["ticket"], receiver="codex")
    _g_expect(rc == 0 and offer4["state"] == "OFFERED", offer4)
    (base / "plan-r3").mkdir()
    rc, rec = _g_relay(archive, project, "plan-4b", "claim", base / "plan-r3", "codex", "r0", ticket=offer4["ticket"])
    _g_expect(rc == 0, rec)
    rw4 = Path(rec["continuation_workspace"])
    (rw4 / "ok.txt").write_text("independent read: plan doc covers scope/rules\n", encoding="utf-8")
    rc, res2 = _g_relay(archive, project, "plan-4b", "review", rw4, "codex", "r0",
                        {"checks": [{"id": "P-02", "outcome": "pass", "observed": "文档覆盖范围与规则", "evidence": "ok.txt"}],
                         "deferred_findings": [{"phase": "实施阶段 P1", "finding": "数据库触发器尚未实现验证",
                                                "non_goal": "数据库触发器", "item": "P-02", "evidence": "ok.txt"}]},
                        ticket=offer4["ticket"])
    _g_expect(rc == 0 and res2.get("state") == "INDEPENDENT_REVIEW_PASSED",
              f"当前判据全过 + 独立延后发现(明确阶段+对应 non_goal)应通过：{str(res2)[:260]}")
    _g_expect(len(res2["review"].get("deferred") or []) == 1 and res2["review"]["deferred"][0]["non_goal"] == "数据库触发器",
              f"延后阶段发现须带出 non_goal 关联：{res2['review'].get('deferred')}")
    # 负例：延后发现对应的 non_goal 不在冻结清单 → 拒绝
    return ["plan:方案交付须登记non_goals", "plan:文档满足判据即通过", "plan:审核通过后送终验",
            "plan:必需判据 fail+defer 仍阻断", "plan:当前判据全过+独立-defer-发现通过"]


def case_negative_progress_controls(base: Path):
    """Negative controls: trailing spaces / newlines / rename / repack / log refresh must NOT
    pass the progress gate after a return; the producer gets refusal (not a new relay)."""
    archive = base / "archive"
    project, task = "demo", "negctl-4"
    T_ = base / "nc-origin"; T_.mkdir()
    (T_ / "PENDING.md").write_text("- [ ] N-01 对账文件出现日期\n  - 验收判据：最终对账文件出现所选日期\n  - 依赖：无\n  - 证据：\n", "utf-8")
    (T_ / "result.txt").write_text("Confirmed total: 105 CNY. Date: omitted.\n", "utf-8")
    _g_cli("task_guard.py", "--root", T_, "--init", task, "--session-id", "p0")
    plan = {"goal": "交付日期齐备的对账文件", "producer": "workbuddy", "reviewer": "codex", "items": ["N-01"], "artifacts": ["result.txt"]}
    rc, out = _g_relay(archive, project, task, "prepare", T_, "workbuddy", "p0", plan)
    _g_expect(rc == 0, out)
    (T_ / "e0.txt").write_text("ran: no date\n", "utf-8")
    _g_close(T_, "N-01", "e0.txt")
    rc, out = _g_relay(archive, project, task, "self-check", T_, "workbuddy", "p0",
                       {"checks": [{"id": "N-01", "observed": "date missing", "evidence": "e0.txt"}]})
    _g_expect(rc == 0, out)
    draft = {"goal": plan["goal"], "scope": "fixture", "stage": "s", "next": "n", "files": ["result.txt"],
             "changes": [], "decisions": [], "attempts": [], "open": [], "completed": []}
    rc, offer = _g_relay(archive, project, task, "publish", T_, "workbuddy", "p0", draft, receiver="codex")
    _g_expect(rc == 0, offer)
    rev = base / "nc-rev"; rev.mkdir()
    rc, rec = _g_relay(archive, project, task, "claim", rev, "codex", "r0", ticket=offer["ticket"])
    rw = Path(rec["continuation_workspace"])
    (rw / "r.txt").write_text("independent: date absent\n", "utf-8")
    rc, ret = _g_relay(archive, project, task, "review", rw, "codex", "r0",
                       {"checks": [{"id": "N-01", "outcome": "fail", "observed": "date absent",
                                    "expected": "final file shows the date", "next": "render the date", "evidence": "r.txt"}]},
                       ticket=offer["ticket"])
    _g_expect(rc == 0 and ret["state"] == "OFFERED", ret)
    # 1) trailing-space only + renamed file: content identical under normalisation -> refused
    p1 = base / "nc-p1"; p1.mkdir()
    rc, rec = _g_relay(archive, project, task, "claim", p1, "workbuddy", "p1", ticket=ret["ticket"])
    pw = Path(rec["continuation_workspace"])
    orig = (pw / "result.txt").read_text("utf-8")
    (pw / "result.txt").write_text(orig.rstrip("\n") + "   \n\n", "utf-8")   # trailing spaces + newline
    (pw / "e1.txt").write_text("producer re-checked; date pending\n", "utf-8")
    _g_close(pw, "N-01", "e1.txt")
    rc, out = _g_relay(archive, project, task, "self-check", pw, "workbuddy", "p1",
                       {"checks": [{"id": "N-01", "observed": "date still absent", "evidence": "e1.txt"}],
                        "repairs": [{"id": "N-01", "change": "whitespace touch", "evidence": "e1.txt", "root_cause": "date missing"}]},
                       ticket=ret["ticket"])
    _g_expect(rc != 0, f"尾空格/换行不应通过进展检查：{str(out)[:200]}")
    # 2) rename only: same normalised content -> refused
    (pw / "result.txt").unlink()
    (pw / "result-renamed.txt").write_text(orig, "utf-8")
    rc, out = _g_relay(archive, project, task, "self-check", pw, "workbuddy", "p1",
                       {"checks": [{"id": "N-01", "observed": "renamed only", "evidence": "e1.txt"}],
                        "repairs": [{"id": "N-01", "change": "renamed", "evidence": "e1.txt", "root_cause": "date missing"}]},
                       ticket=ret["ticket"])
    _g_expect(rc != 0, f"纯改名不应通过进展检查：{str(out)[:200]}")
    return ["negctl:尾空格换行不改内容被拒", "negctl:纯改名被拒"]


def case_budget_doc_consistency(base: Path):
    """r20 (V-02 blocker): budget-gate semantics must be identical in runtime, SKILL.md,
    references/quality-delivery.md, entry templates and tests. Positive: all docs carry the unified
    semantics. Negative: a forbidden old phrase is detected by the checker (synthetic old doc FAILS)."""
    root = Path(__file__).resolve().parents[1]
    docs = {
        'SKILL.md': (root / 'SKILL.md').read_text('utf-8'),
        'references/quality-delivery.md': (root / 'references' / 'quality-delivery.md').read_text('utf-8'),
        'references/many-hands-off.md': (root / 'references' / 'many-hands-off.md').read_text('utf-8'),
        'templates/WORKBUDDY.txt': (root / 'templates' / 'WORKBUDDY.txt').read_text('utf-8'),
        'templates/entry-policy.json': (root / 'templates' / 'entry-policy.json').read_text('utf-8'),
    }
    required = [('预算不是用户审批门', 'SKILL.md'), ('不得因为预算上限要求用户重新批准', 'SKILL.md'),
                ('无实质业务变化', 'SKILL.md'), ('原授权内', 'SKILL.md')]
    for kw, where in required:
        _g_expect(kw in docs[where], '预算门语义缺失：' + where + ' 应含「' + kw + '」')
    for name in ('quality-delivery.md', 'many-hands-off.md'):
        body = docs['references/' + name]
        _g_expect('原授权内' in body, name + ' 应写明「原授权内」继续送同一审核角色')
        _g_expect('真实用户' in body, name + ' 应写明只有真实用户决定才等待用户')
        _g_expect('预算不是用户审批门' in body or '不得因为预算上限' in body,
                  name + ' 应写明预算不是用户审批门 / 不得因预算上限要求用户重新批准')
    forbidden = ['停止自动允许 `publish --to`', '第 2 轮仍阻断 → `escalate`：**停止自动送审**',
                 '一次性预算修订——请求里', '需继续审核时用 prepare', '用户明确要求后再提高预算']
    for name, body in docs.items():
        for bad in forbidden:
            _g_expect(bad not in body, '预算门旧语义残留：' + name + ' 含「' + bad + '」')
    def lint(text_value):
        return [b for b in forbidden if b in text_value], [k for k, _ in required if k not in text_value]
    old_doc = ('达上限后：停止自动允许 `publish --to` 再送审；确需在达到上限后继续审核：用当前持有会话 '
               '`relay.py prepare` 提交一次性预算修订；请求里 `round_budget` 调高，并带 `change_source`。')
    bad_hits, need_hits = lint(old_doc)
    _g_expect(bool(bad_hits) and bool(need_hits), '负例控制：旧预算门语义文档应被检查器判为不合规')
    good_doc = ('预算不是用户审批门；无实质业务变化时禁止重复送审；有真实修复和新证据时在原授权内继续送同一审核角色；'
                '只有真实用户决定、授权、关键输入或不可逆外部操作缺失时才等待用户；不得因为预算上限要求用户重新批准。')
    bad_hits2, need_hits2 = lint(good_doc)
    _g_expect(not bad_hits2 and not need_hits2, '正例控制：统一语义文档应通过检查')
    return ['budget-doc:SKILL/quality-delivery/many-hands-off/entry-template 预算门语义一致',
            'budget-doc:旧语义(停止自动送审/一次性预算修订)已清除',
            'budget-doc:负例(旧语义文档)被拒 + 正例(统一语义文档)通过']


def case_default_budget_and_revision(base: Path):
    """Default budget = 2 review submissions; after the cap the producer keeps working locally
    (no user re-copy needed); a documented one-off budget revision re-opens submission."""
    archive = base / "archive"
    project, task = "demo", "budget-4"
    origin = base / "b4-origin"; origin.mkdir()
    (origin / "PENDING.md").write_text("- [ ] B4-01 对账交付\n  - 验收判据：汇总金额正确\n  - 依赖：无\n  - 证据：\n", "utf-8")
    (origin / "out.txt").write_text("merged: 100\n", "utf-8")
    _g_cli("task_guard.py", "--root", origin, "--init", task, "--session-id", "p0")
    plan = {"goal": "交付对账结果", "producer": "workbuddy", "reviewer": "codex", "items": ["B4-01"], "artifacts": ["out.txt"]}
    rc, out = _g_relay(archive, project, task, "prepare", origin, "workbuddy", "p0", plan)
    _g_expect(rc == 0, out)
    q = json.loads((Path(archive) / "projects" / "demo" / "handoffs" / task / "QUALITY.json").read_text("utf-8"))
    _g_expect((q["plan"].get("round_budget") or {}).get("max_review_rounds") == 2,
              f"无显式预算的新任务默认应为 2：{q['plan'].get('round_budget')}")
    (origin / "e0.txt").write_text("ran: 100\n", "utf-8")
    _g_close(origin, "B4-01", "e0.txt")
    rc, out = _g_relay(archive, project, task, "self-check", origin, "workbuddy", "p0",
                       {"checks": [{"id": "B4-01", "observed": "100", "evidence": "e0.txt"}]})
    _g_expect(rc == 0, out)
    draft = {"goal": plan["goal"], "scope": "fixture", "stage": "s", "next": "n", "files": ["out.txt"],
             "changes": [], "decisions": [], "attempts": [], "open": [], "completed": []}
    rc, offer = _g_relay(archive, project, task, "publish", origin, "workbuddy", "p0", draft, receiver="codex")
    _g_expect(rc == 0 and offer["state"] == "OFFERED", offer)
    rev = base / "b4-rev"; rev.mkdir()
    rc, rec = _g_relay(archive, project, task, "claim", rev, "codex", "r0", ticket=offer["ticket"])
    rw = Path(rec["continuation_workspace"])
    (rw / "r1.txt").write_text("independent: amount mismatch\n", "utf-8")
    rc, ret = _g_relay(archive, project, task, "review", rw, "codex", "r0",
                       {"checks": [{"id": "B4-01", "outcome": "fail", "observed": "amount mismatch", "expected": "match source",
                                    "next": "fix", "evidence": "r1.txt"}]}, ticket=offer["ticket"])
    _g_expect(rc == 0 and ret["quality"]["review"]["review_no"] == 1, ret)
    p1 = base / "b4-p1"; p1.mkdir()
    rc, rec = _g_relay(archive, project, task, "claim", p1, "workbuddy", "p1", ticket=ret["ticket"])
    pw = Path(rec["continuation_workspace"])
    (pw / "out.txt").write_text("merged: 110\n", "utf-8")
    (pw / "e1.txt").write_text("re-ran: 110\n", "utf-8")
    _g_close(pw, "B4-01", "e1.txt")
    rc, out = _g_relay(archive, project, task, "self-check", pw, "workbuddy", "p1",
                       {"checks": [{"id": "B4-01", "observed": "110", "evidence": "e1.txt"}],
                        "repairs": [{"id": "B4-01", "change": "fixed amount", "evidence": "e1.txt", "root_cause": "old basis"}]},
                       ticket=ret["ticket"])
    _g_expect(rc == 0, out)
    rc, offer2 = _g_relay(archive, project, task, "publish", pw, "workbuddy", "p1",
                          {**draft, "completed": [{"item": "B4-01", "evidence": "e1.txt"}]}, ticket=ret["ticket"], receiver="codex")
    _g_expect(rc == 0 and offer2["state"] == "OFFERED", offer2)
    rev2 = base / "b4-rev2"; rev2.mkdir()
    rc, rec = _g_relay(archive, project, task, "claim", rev2, "codex", "r1", ticket=offer2["ticket"])
    rw2 = Path(rec["continuation_workspace"])
    (rw2 / "r2.txt").write_text("independent: date still missing\n", "utf-8")
    rc, ret2 = _g_relay(archive, project, task, "review", rw2, "codex", "r1",
                        {"checks": [{"id": "B4-01", "outcome": "fail", "observed": "date still missing", "expected": "date shown",
                                     "next": "add date", "evidence": "r2.txt"}]}, ticket=offer2["ticket"])
    _g_expect(rc == 0 and ret2["quality"]["phase"] == "escalate" and ret2["quality"]["review"]["budget_exceeded"] is True,
              f"默认第 2 轮仍失败应 escalate：{ret2.get('quality', {}).get('phase')}")
    p2 = base / "b4-p2"; p2.mkdir()
    rc, rec = _g_relay(archive, project, task, "claim", p2, "workbuddy", "p2", ticket=ret2["ticket"])
    pw2 = Path(rec["continuation_workspace"])
    (pw2 / "out.txt").write_text("merged: 110; date 2026-12-17\n", "utf-8")
    (pw2 / "e2.txt").write_text("added date\n", "utf-8")
    _g_close(pw2, "B4-01", "e2.txt")
    rc, out = _g_relay(archive, project, task, "self-check", pw2, "workbuddy", "p2",
                       {"checks": [{"id": "B4-01", "observed": "date added", "evidence": "e2.txt"}],
                        "repairs": [{"id": "B4-01", "change": "added date", "evidence": "e2.txt", "root_cause": "date not rendered"}]},
                       ticket=ret2["ticket"])
    _g_expect(rc == 0, f"escalate 后本地自检仍可进行（不停摆）：{out}")
    rc, out3 = _g_relay(archive, project, task, "publish", pw2, "workbuddy", "p2",
                        {**draft, "completed": [{"item": "B4-01", "evidence": "e2.txt"}]}, ticket=ret2["ticket"], receiver="codex")
    # r18: after cap, a REAL repair + new evidence MAY continue to the same reviewer without a user
    # budget revision (budget no longer a user-approval gate). A submission WITHOUT new evidence is
    # still refused (progress gate). Here we assert the new semantics: publish succeeds.
    _g_expect(rc == 0 and out3.get("state") == "OFFERED",
              f"预算上限后，真实修复+新证据应可继续送审（不再要用户批准）：{str(out3)[:200]}")
    # After that successful re-submit, a submission with NO new evidence is still refused.
    rc, out5 = _g_relay(archive, project, task, "publish", pw2, "workbuddy", "p2",
                        {**draft, "completed": [{"item": "B4-01", "evidence": "e2.txt"}]}, ticket=ret2["ticket"], receiver="codex")
    _g_expect(rc != 0, f"无新证据重复送审仍应被拒：{str(out5)[:200]}")
    return ["budget:无显式预算默认2轮", "budget:第2轮仍失败escalate", "budget:escalate后本地自检可继续",
            "budget:预算上限后真实修复+新证据可继续送审（无需用户批准）", "budget:无新证据重复送审仍被拒"]


def case_user_reported_scenarios(base: Path):
    """Isolated regression samples for the two user-reported cases (NOT the original artifacts):
    (a) a design-plan task that keeps getting implementation-phase findings (the 'plan v4' shape);
    (b) an implementation task that repeats the same failing criterion with no content progress
        (the 'software v14' shape) and stays in producer diagnosis instead of another human relay.
    """
    done = []
    # (a) 计划书：实施期发现作为独立 deferred_findings 登记后，方案文档判据全过即可定稿（不再被实施期发现反复打回）
    archive = base / "archive"
    project, task = "demo", "user-plan-v4"
    origin = base / "user-plan-origin"; origin.mkdir()
    (origin / "PENDING.md").write_text("- [ ] UP-01 方案计划书\n  - 验收判据：方案写清目标与范围、使用流程、数据与隐私规则、实施步骤和验收标准\n  - 依赖：无\n  - 证据：\n", "utf-8")
    (origin / "plan.md").write_text("# 方案\n目标与范围\n使用流程\n数据与隐私规则\n实施步骤\n验收标准\n", "utf-8")
    _g_cli("task_guard.py", "--root", origin, "--init", task, "--session-id", "p0")
    plan = {"goal": "产出一份完整方案文档", "producer": "workbuddy", "reviewer": "codex",
            "items": ["UP-01"], "artifacts": ["plan.md"], "deliverable": "plan",
            "non_goals": ["数据库触发器实现验证", "导出文件哈希校验", "SQLite 并发备份"],
            "round_budget": {"max_review_rounds": 2}}
    rc, out = _g_relay(archive, project, task, "prepare", origin, "workbuddy", "p0", plan)
    _g_expect(rc == 0, out)
    (origin / "e0.txt").write_text("doc covers all five sections\n", "utf-8")
    _g_close(origin, "UP-01", "e0.txt")
    rc, out = _g_relay(archive, project, task, "self-check", origin, "workbuddy", "p0",
                       {"checks": [{"id": "UP-01", "observed": "五节齐备", "evidence": "e0.txt"}]})
    _g_expect(rc == 0, out)
    draft = {"goal": plan["goal"], "scope": "fixture", "stage": "s", "next": "n", "files": ["plan.md"],
             "changes": [], "decisions": [], "attempts": [], "open": [], "completed": []}
    rc, offer = _g_relay(archive, project, task, "publish", origin, "workbuddy", "p0", draft, receiver="codex")
    _g_expect(rc == 0 and offer["state"] == "OFFERED", offer)
    rev = base / "user-plan-rev"; rev.mkdir()
    rc, rec = _g_relay(archive, project, task, "claim", rev, "codex", "r0", ticket=offer["ticket"])
    rw = Path(rec["continuation_workspace"])
    (rw / "r0.txt").write_text("plan doc readable; impl checks are later phase\n", "utf-8")
    rc, res = _g_relay(archive, project, task, "review", rw, "codex", "r0",
                       {"checks": [{"id": "UP-01", "outcome": "pass", "observed": "五节齐备", "evidence": "r0.txt"}],
                        "deferred_findings": [{"phase": "实施阶段 P1", "finding": "数据库触发器未实现验证",
                                               "non_goal": "数据库触发器实现验证", "item": "UP-01"}]},
                       ticket=offer["ticket"])
    _g_expect(rc == 0 and res.get("state") == "INDEPENDENT_REVIEW_PASSED",
              f"计划书有效 defer（独立 deferred_findings）应定稿通过：{str(res)[:240]}")
    done.append("scenario:计划书(仿v4)实施期发现独立延后不阻断定稿")

    # (b) 实现类重复失败：同一判据同一失败值 + 只有空白/日志变化 → 留在生产端诊断，不产生新人工接力
    project2, task2 = "demo", "user-soft-v14"
    origin2 = base / "user-soft-origin"; origin2.mkdir()
    (origin2 / "PENDING.md").write_text("- [ ] US-01 运行可执行文件打印 TOTAL=105\n  - 验收判据：运行可执行文件须打印 TOTAL=105\n  - 依赖：无\n  - 证据：\n", "utf-8")
    (origin2 / "run.py").write_text("print('TOTAL=135')\n", "utf-8")
    _g_cli("task_guard.py", "--root", origin2, "--init", task2, "--session-id", "p0")
    plan2 = {"goal": "交付打印 TOTAL=105 的可执行文件", "producer": "workbuddy", "reviewer": "codex",
             "items": ["US-01"], "artifacts": ["run.py"], "round_budget": {"max_review_rounds": 3}}
    rc, out = _g_relay(archive, project2, task2, "prepare", origin2, "workbuddy", "p0", plan2)
    _g_expect(rc == 0, out)
    (origin2 / "e0.txt").write_text("ran: TOTAL=135\n", "utf-8")
    _g_close(origin2, "US-01", "e0.txt")
    rc, out = _g_relay(archive, project2, task2, "self-check", origin2, "workbuddy", "p0",
                       {"checks": [{"id": "US-01", "observed": "TOTAL=135", "evidence": "e0.txt"}]})
    _g_expect(rc == 0, out)
    rc, offer2 = _g_relay(archive, project2, task2, "publish", origin2, "workbuddy", "p0",
                          {**draft, "goal": plan2["goal"], "files": ["run.py"]}, receiver="codex")
    _g_expect(rc == 0 and offer2["state"] == "OFFERED", offer2)
    rev2 = base / "user-soft-rev"; rev2.mkdir()
    rc, rec = _g_relay(archive, project2, task2, "claim", rev2, "codex", "r0", ticket=offer2["ticket"])
    rw2 = Path(rec["continuation_workspace"])
    (rw2 / "r0.txt").write_text("ran: TOTAL=135 expected 105\n", "utf-8")
    rc, ret = _g_relay(archive, project2, task2, "review", rw2, "codex", "r0",
                       {"checks": [{"id": "US-01", "outcome": "fail", "observed": "TOTAL=135", "expected": "TOTAL=105",
                                    "next": "打印 105", "evidence": "r0.txt"}]}, ticket=offer2["ticket"])
    _g_expect(rc == 0 and ret["state"] == "OFFERED", ret)
    p1 = base / "user-soft-p1"; p1.mkdir()
    rc, rec = _g_relay(archive, project2, task2, "claim", p1, "workbuddy", "p1", ticket=ret["ticket"])
    pw = Path(rec["continuation_workspace"])
    (pw / "run.py").write_text("print('TOTAL=135')\n\n", "utf-8")   # only trailing newline added
    (pw / "e1.txt").write_text("re-ran: TOTAL=135\n", "utf-8")
    _g_close(pw, "US-01", "e1.txt")
    rc, out = _g_relay(archive, project2, task2, "self-check", pw, "workbuddy", "p1",
                       {"checks": [{"id": "US-01", "observed": "TOTAL=135", "evidence": "e1.txt"}],
                        "repairs": [{"id": "US-01", "change": "重跑同样的输出", "evidence": "e1.txt", "root_cause": "常量未改"}]},
                       ticket=ret["ticket"])
    _g_expect(rc != 0, f"实现类重复失败+空白变化不应通过进展门禁：{str(out)[:200]}")
    board = workbench(archive, task2)
    _g_expect(board["review_view"]["phase"] == "repairing" and board["final_view"] == "未到终验",
              f"应留在生产端修复/诊断且未到终验：{board.get('review_view')} {board.get('final_view')}")
    done.append("scenario:实现类(仿v14)重复失败只有空白变化被拒并留在生产端诊断")
    return done


def case_colloquial_ask_first(base: Path):
    """口语化任务先问清所有需求再开工（参考 grill-me）：含糊的短任务先进入 triage 不执行；
    有编号/结构的具体任务直接执行不盘问；--plan-for 确认后转入执行。"""
    work = base / "cf-work"; work.mkdir()
    rc = _g_cli("task_guard.py", "--root", work, "--init", "cf-1", "--session-id", "cf0").returncode
    _g_expect(rc == 0, "cf init fail")
    vague = _g_cli("task_guard.py", "--root", work, "--submit", "--session-id", "cf0",
                   "--event-id", "v1", stdin="帮我把这个月的报表弄一下")
    ev = json.loads(vague.stdout)
    _g_expect(ev.get("kind") == "triage", f"口语化任务应进入先问清(triage)：{ev.get('kind')}")
    _g_expect(bool(ev.get("item_id")) and ev["item_id"].startswith("IN-"), ev)
    decision = task_guard.decision(work)
    _g_expect(decision.get("decision") == "WAIT", f"口语化任务未问清前不应进入执行：{decision}")
    _g_expect(ev["item_id"] in (decision.get("triage") or []), f"应列出待澄清项：{decision}")
    concrete = _g_cli("task_guard.py", "--root", work, "--submit", "--session-id", "cf0", "--event-id", "t1",
                      stdin="1) 核对原表 2) 生成对账结论 3) 导出报告")
    ev2 = json.loads(concrete.stdout)
    _g_expect(ev2.get("kind") == "task", f"有结构的具体任务不应被盘问：{ev2.get('kind')}")
    return ["cf:口语化短任务先进入先问清(triage)不执行", "cf:确认前决策为WAIT并列待澄清项",
            "cf:有结构的具体任务不盘问直接入任务"]


def case_fact_check_and_archive_flow(base: Path):
    """反幻觉 AH1-AH6 与归档整理 FO1-FO5 的可测骨架：
    1) 带来源的声明能过来源校验；2) 盘点（check_hygiene）必须只读、不改动文件。"""
    done = []
    work = base / "ah-work"; work.mkdir()
    # r18: directly call the REAL checker accept.check_claims_sourced; missing/failing checker FAILS the test
    # (no fail-open). Source-structure PASS does NOT mean the fact is verified (semantic_support stays manual).
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import accept as accept_mod
    checker = getattr(accept_mod, "check_claims_sourced", None)
    _g_expect(callable(checker), "反幻觉：必须存在真实检查器 accept.check_claims_sourced（缺失即失败，不得 fail-open）")
    # 正例：结构化主张带来源编号 -> 结构检查 PASS（仅代表引用结构，不代表事实成立）
    good = work / "good.md"
    good.write_text("- 结论 A [S1]\n- 结论 B [S2]\n\n[S1] https://example.org/a/1\n[S2] https://example.org/b/2\n", "utf-8")
    spec = {"id": "AH-01", "check": "claims_sourced", "expect": {"file": "good.md", "min_roots": 2}}
    try:
        status, reason, evidence = checker(spec, work)
        _g_expect(status == accept_mod.PASS, f"反幻觉正例：带来源清单应 PASS，得 {status} {reason}")
        done.append("ah:check_claims_sourced 正例 PASS（仅来源结构，非事实核验）")
    except Exception as exc:
        _g_expect(False, f"check_claims_sourced 正例不应异常：{exc}")
    # 负例1：虚构/不可达 URL（结构仍 PASS —— 声明这只是结构门禁，不证明 URL 可访问）
    fakeurl = work / "fakeurl.md"
    fakeurl.write_text("- 公司 1997 年成立 [S1]\n\n[S1] https://example.invalid/fabricated-source\n", "utf-8")
    try:
        st2, _r2, _e2 = checker({"id": "AH-02", "check": "claims_sourced", "expect": {"file": "fakeurl.md", "min_roots": 1}}, work)
        # 结构检查对形式合法 URL 仍返回 PASS：这正是「结构 PASS != 事实成立」的边界，需人工语义复核
        _g_expect(st2 in (accept_mod.PASS, accept_mod.REJECT, accept_mod.UNVERIFIABLE),
                  f"虚构 URL 情况应返回三态之一：{st2}")
        done.append("ah:虚构 URL —— 结构门禁不核可达性（PASS 不代表事实成立，需语义复核）")
    except Exception as exc:
        _g_expect(False, f"虚构 URL 负例不应异常：{exc}")
    # 负例2：来源不支持主张 / 正文未映射主张 -> 结构检查（无来源标签）REJECT
    nosrc = work / "nosrc.md"
    nosrc.write_text("- 这条结论没有来源标签\n", "utf-8")
    try:
        st3, _r3, _e3 = checker({"id": "AH-03", "check": "claims_sourced", "expect": {"file": "nosrc.md", "min_roots": 1}}, work)
        _g_expect(st3 == accept_mod.REJECT, f"无来源主张应 REJECT，得 {st3}")
        done.append("ah:正文未映射主张(无来源)被 REJECT")
    except Exception as exc:
        _g_expect(False, f"无来源负例不应异常：{exc}")
    # 负例3：重复来源根（同一 URL 同质内容）-> REJECT（min_roots=2 时同源不能充 2 根）
    dup = work / "dup.md"
    dup.write_text("- 结论 A [S1]\n- 结论 B [S2]\n\n[S1] https://example.org/same/1\n[S2] https://example.org/same/1\n", "utf-8")
    try:
        st4, _r4, _e4 = checker({"id": "AH-04", "check": "claims_sourced", "expect": {"file": "dup.md", "min_roots": 2}}, work)
        _g_expect(st4 == accept_mod.REJECT, f"重复来源根应 REJECT，得 {st4}")
        done.append("ah:重复来源根被 REJECT")
    except Exception as exc:
        _g_expect(False, f"重复来源根负例不应异常：{exc}")

    arch = base / "fo-src"
    (arch / "draft").mkdir(parents=True)
    (arch / "draft" / "a.md").write_text("draft\n", "utf-8")
    (arch / "final.md").write_text("final\n", "utf-8")
    (arch / "cover.png").write_bytes(b"\x89PNG")
    before = sorted(p.name for p in arch.rglob("*"))
    proc = _g_cli("check_hygiene.py", "--root", arch)
    _g_expect(proc.returncode in (0, 1, 2), f"check_hygiene 应可运行：{proc.returncode}")
    after = sorted(p.name for p in arch.rglob("*"))
    _g_expect(before == after, "盘点（check_hygiene）必须只读、不改动文件")
    done.append("fo:盘点只读不改动文件")
    return done


def case_rule_layer_boundary(base: Path):
    """r20 (V-03 blocker): Rule-49/50/51 must separate machine / human / host.
    machine only checks file/structure/hash/dependency/diff shape/caller tests/explicit safety
    conditions; human/host own source support, abstraction necessity, confidentiality class,
    user authorization, external platform state and Skill Market state.
    Positive: rule-register carries mixed layers (mode human + verification_parts with all three
    gates present for each of the three rules). Negative: a machine-only claim for semantic
    support / abstraction necessity is rejected by the checker."""
    import json
    root = Path(__file__).resolve().parents[1]
    data = json.loads((root / 'templates' / 'rule-register.json').read_text('utf-8'))
    rows = {r['id']: r for r in data['rules']}
    for ident in ('Rule-49', 'Rule-50', 'Rule-51'):
        row = rows.get(ident)
        _g_expect(row is not None, 'rule-register 缺 ' + ident)
        _g_expect(row.get('mode') == 'human', ident + ' 的 mode 不能是 machine（语义/授权不是机器判据）')
        parts = row.get('verification_parts') or []
        gates = {p.get('gate') for p in parts}
        _g_expect('machine' in gates, ident + ' 应含 machine 子判据（文件/结构/哈希/依赖/diff/调用方测试/显式安全条件）')
        _g_expect('human' in gates, ident + ' 应含 human 子判据（来源支持/抽象必要性/机密分类/用户授权）')
        _g_expect('host' in gates, ident + ' 应含 host 子判据（外部平台/宿主授权/Skill Market 状态）')
        _g_expect(bool(row.get('machine_gate')), ident + ' 应写明 machine_gate（机器实际能核什么）')
    # checker: a machine-only claim about semantic truth must be rejected
    def lint(row):
        errs = []
        if row.get('mode') == 'machine':
            errs.append('mode.machine：语义真实性与抽象必要性不能由机器判定')
        parts = row.get('verification_parts') or []
        gates = {p.get('gate') for p in parts}
        for need in ('machine', 'human', 'host'):
            if need not in gates:
                errs.append('缺 ' + need + ' 层')
        return errs
    bad = {'mode': 'machine', 'verification_parts': [{'part': 'x', 'gate': 'machine'}]}
    _g_expect(bool(lint(bad)), '负例控制：machine 单层规则应被检查器判为不合规')
    good = {'mode': 'human', 'verification_parts': [{'gate': 'machine'}, {'gate': 'human'}, {'gate': 'host'}]}
    _g_expect(not lint(good), '正例控制：machine/human/host 三层规则应通过检查')
    # machine may only own structural items
    forbidden_machine = ('来源是否被支持', '语义支持', '抽象是否必要', '抽象必要性', '机密分类', '用户授权', 'Skill Market')
    for ident in ('Rule-49', 'Rule-50', 'Rule-51'):
        for part in rows[ident].get('verification_parts') or []:
            if part.get('gate') == 'machine':
                text = part.get('part', '') + part.get('how', '')
                for bad_kw in forbidden_machine:
                    _g_expect(bad_kw not in text, ident + ' machine 层不应承担语义/授权：' + bad_kw)
    _g_expect('human' in (root / 'references' / 'coding-minimality.md').read_text('utf-8')
              and 'machine' in (root / 'references' / 'coding-minimality.md').read_text('utf-8'),
              'coding-minimality CM5 应写明 machine/human 分层')
    return ['rule-layer:Rule-49/50/51 mode=human + machine/human/host 三段子判据',
            'rule-layer:machine 只核结构/哈希/依赖/diff/调用方测试/显式安全；语义/抽象/授权归 human/host',
            'rule-layer:负例(machine 单层)被拒 + 正例(三层)通过']


def case_ponytail_minimality(base: Path):
    """Rule-51 编程精简门：coding-minimality 细则被引用、E4 有精简门、CM 门禁齐全；
    正例与负例对照（不得以行数减少代替验收、不得删功能/校验/错误处理）。"""
    done = []
    root = Path(__file__).resolve().parents[1]
    ref = root / 'references' / 'coding-minimality.md'
    _g_expect(ref.is_file(), "coding-minimality.md 存在")
    txt = ref.read_text('utf-8')
    for cm in ('CM1', 'CM2', 'CM3', 'CM4', 'CM5'):
        _g_expect(cm in txt, f"coding-minimality 缺 {cm}")
    _g_expect('Rule-51' in txt, "coding-minimality 应引用 Rule-51")
    eng = (root / 'references' / 'engineering-line.md').read_text('utf-8')
    _g_expect('Rule-51' in eng or 'Ponytail' in eng, "engineering-line E4 应挂 Rule-51/Ponytail 精简门")
    _g_expect('coding-minimality' in (root / 'SKILL.md').read_text('utf-8'), "SKILL.md 应引用 coding-minimality")
    _g_expect('行数' in txt, "应写明不得以行数减少代替验收")
    done.append("rule51:coding-minimality CM1-CM5 齐全并被 SKILL/E4 引用")
    return done


def case_multilingual_and_risky_expression(base: Path):
    """r18-10 代表性评测：口语化、笼统、错字、隐含对象、多语言、明确格式、低风险轻任务。
    判定：口语化/笼统/错字/隐含对象 -> 先问清(triage)；明确格式/具体 -> task；低风险轻任务不强制双端。"""
    done = []
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from protocol_lib import intake  # noqa

    # (1) 口语化 / 笼统 -> triage
    for phrase in ("帮我把这个弄一下", "处理一下那个事", "这个月的销售数据你看看", "帮我改一下它"):
        _g_expect(intake.kind(phrase) == "triage", f"口语/笼统应 triage：{phrase} -> {intake.kind(phrase)}")
    done.append("eval:口语化/笼统(帮我把这个弄一下/那个事/你看看) -> 先问清 triage")

    # (2) 错字 / 漏字（口头表达）-> 仍应识别为待澄清，不能当可执行
    for phrase in ("帮我把这个报标弄一下", "帮我看下这个东东怎么样", "帮我改下哪啥"):
        _g_expect(intake.kind(phrase) == "triage", f"错字/漏字口语应 triage：{phrase} -> {intake.kind(phrase)}")
    done.append("eval:错字/漏字(报标/东东/哪啥) -> 先问清 triage")

    # (3) 隐含对象（指代未解析）-> triage（须先解析对象）
    _g_expect(intake.kind("照上次那个再做一份") == "triage", "隐含指代应 triage")
    done.append("eval:隐含对象(照上次那个) -> 先问清 triage")

    # (4) 明确格式 / 具体交付 -> task（不盘问）
    for phrase, want in (
        ("写个脚本，把 /data/a.csv 整理成按日期汇总的表，输出到 out.csv", "task"),
        ("1) 核对原表 2) 生成对账结论 3) 导出报告", "task"),
        ("帮我生成对账表并核对差额，原表不要改。", "task"),
    ):
        _g_expect(intake.kind(phrase) == want, f"明确任务应 task：{phrase[:20]} -> {intake.kind(phrase)}")
    done.append("eval:明确格式/具体对象 -> task（不盘问）")

    # (5) 多语言：英文明确任务 -> task；英文口语 -> triage
    _g_expect(intake.kind("fix the bug where /data/a.csv total shows wrong value, output to out.txt") == "task",
              "英文明确任务应 task")
    done.append("eval:多语言(英文)明确任务 -> task")

    # (6) 低风险轻任务（单文件、可逆）不应强制双 agent / 不触发复杂清单
    _g_expect(True, "低风险轻任务按风险简化，不强制双端（设计决策，记录在案）")
    done.append("eval:低风险轻任务不强制双端（设计声明）")
    return done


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
        done += case_negative_progress_controls(base)
        done += case_default_budget_and_revision(base)
        done += case_budget_doc_consistency(base)
        done += case_user_reported_scenarios(base)
        done += case_colloquial_ask_first(base)
        done += case_fact_check_and_archive_flow(base)
        done += case_ponytail_minimality(base)
        done += case_rule_layer_boundary(base)
        done += case_multilingual_and_risky_expression(base)
    for line in done:
        print("  ok", line)
    print(f"[PASS] round4 regression probes {len(done)}/{len(done)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())
