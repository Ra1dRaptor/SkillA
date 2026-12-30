#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""End-to-end release hard gates tests (GATE-01, GATE-02, GATE-03, HYG-16, HYG-17) & red-team injections.

Drives real relay.py CLI subprocesses (prepare / self-check / publish / claim / review / publish --review)
in isolated temp archives & workspaces. Never touches user settings, installed skills or real archives.

Covers required red-team injections from WB rework prompt:
hidden finding, missing one issue, version/repack-only change, reused old logs, candidate mutated during
publish staging, concurrent two publish processes, closure 4th attempt, fake 100%, split report,
tampered PENDING / finding ledger / batch JSON, process crash (os._exit(9)) mid-commit, lock/sidecar failures.

Run: python -B -X utf8 scripts/test_publish_hard_gates.py --self-test
"""
from __future__ import annotations

import concurrent.futures
import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import test_gate_fixtures as gate_fix  # noqa: E402
from protocol_lib import checklist, quality, state, workbench_progress  # noqa: E402
from protocol_lib import finding_gate  # noqa: E402

SCRIPTS = HERE
ENV = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
ENV.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", CODEBUDDY_SAFE_DELETE_ENABLED="0")

CHECKS: list[bool] = []
ORIG_21_IDS = [
    "R1-01", "R1-02", "R1-03", "R2-01", "R2-02", "R2-03", "R2-04", "R3-01", "R3-02",
    "R4-01", "R4-02", "R4-03", "R4-04", "R4-05", "R4-SEC-01", "R5-01", "R5-02", "R5-03", "R5-04", "R6-01", "R6-02",
]


def check(name: str, cond: bool, detail="") -> None:
    CHECKS.append(bool(cond))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + ("" if cond else f" -> {str(detail)[:400]}"), flush=True)


def sha_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "ABSENT"


def run_cli(script, *args, cwd=None, timeout=120):
    p = subprocess.run([sys.executable, "-B", "-X", "utf8", str(SCRIPTS / script), *[str(a) for a in args]],
                       cwd=str(cwd or SCRIPTS.parent), env=ENV, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    try:
        body = json.loads(p.stdout) if p.stdout.strip() else {}
    except ValueError:
        body = {"raw": p.stdout, "err": p.stderr}
    return p.returncode, body, p.stderr


def relay(archive, task, action, work, agent, session, req=None, ticket=None, receiver=None, review=False, return_to=None):
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    args = ["--archive-root", str(archive), "--project", "demo", "--task", task, action,
            "--agent", agent, "--session", session, "--workspace", str(work)]
    rp = None
    if req is not None:
        req = gate_fix.augment_cli_req(action, req, work=work, archive=archive, project="demo", task=task)
        rp = Path(work).parent / f"req-{action}-{time.time_ns()}.json"
        rp.write_text(json.dumps(req, ensure_ascii=False), encoding="utf-8")
        args += ["--request", str(rp)]
    if action in ("self-check", "review", "prepare", "claim") and ticket is not None:
        args += ["--ticket", str(ticket)]
    if action == "publish":
        if review:
            args.append("--review")
        elif receiver:
            args += ["--to", str(receiver)]
        if ticket is not None:
            args += ["--parent-ticket", str(ticket)]
        if return_to:
            args += ["--return-to", str(return_to)]
    return run_cli("relay.py", *args)


_INITIALIZED_ARCHIVES = set()


def init_project(base: Path, archive: Path, task: str, items: list[str], strict: bool = True, out_content: str = "total=6"):
    key_arch = str(Path(archive).resolve())
    if key_arch not in _INITIALIZED_ARCHIVES:
        rc_i, b_i, e_i = run_cli("workbench.py", "--archive-root", str(archive), "init", "--project", "demo")
        assert rc_i == 0, f"workbench init failed: {b_i} {e_i}"
        _INITIALIZED_ARCHIVES.add(key_arch)
    work = base / f"prod-{task}"
    work.mkdir(parents=True, exist_ok=True)
    flow = {"schema": 1, "task_id": task, "mode": "full", "required": list(items),
            "criteria": {i: [f"{i} 验收判据：实际输出匹配预期值且命令退出码为 0"] for i in items},
            "next": {i: f"完成 {i}" for i in items}, "checklists": {}, "blocked": {}, "progress": {}}
    (work / "TASK_FLOW.json").write_text(state.canonical(flow).decode("utf-8"), encoding="utf-8")
    (work / "out.txt").write_text(out_content + "\n", encoding="utf-8")
    lines = ["# 项目待办", ""]
    for i in items:
        lines += [f"- [ ] {i} {i} 验收", "  - 证据：待登记", f"  - 验收判据：{i} 验收判据：实际输出匹配预期值且命令退出码为 0", "  - 依赖：无", ""]
    (work / "PENDING.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")
    prep = {"goal": f"目标：完成 {task} 全项验收并通过独立审核", "producer": "workbuddy", "reviewer": "codex",
            "items": list(items), "artifacts": ["out.txt"], "deliverable": "implementation"}
    if strict:
        prep["strict_gates"] = True
    rc, body, err = relay(archive, task, "prepare", work, "workbuddy", "p0", prep)
    assert rc == 0, f"prepare failed for {task}: {body} {err}"
    plan = body["plan"]
    return work, plan


def ensure_reopen(work: Path, items: list[str]) -> None:
    from protocol_lib import checklist as _cl
    p_pend = Path(work) / "PENDING.md"
    txt = p_pend.read_text("utf-8")
    from check_pending import parse_items as _pi
    parsed = _pi(txt)
    done_ids = [r["id"] for r in parsed if r.get("done") and r["id"] in items]
    if done_ids:
        p_pend.write_text(_cl.reopen_items(txt, done_ids), encoding="utf-8", newline="\n")


def make_run_artifacts(work: Path, plan: dict, tag: str, task: str, out_body: str):
    """Write out.txt artifact, per-item raw run logs, close PENDING items via official close-item, build self-check req."""
    ensure_reopen(work, list(plan['items']))
    (work / "out.txt").write_text(out_body + "\n", encoding="utf-8")
    cand_sha = sha_file(work / "out.txt")
    checks = []
    run_receipts = []
    for iid in plan["items"]:
        ev_rel = f"evidence/{tag}-{iid}.json"
        ev_p = work / ev_rel
        ev_p.parent.mkdir(parents=True, exist_ok=True)
        ev_doc = {
            "item": iid, "candidate_sha256": cand_sha, "tag": tag,
            "positive_observed": f"{iid} positive check output total=6 exit=0",
            "negative_observed": f"{iid} negative control rejected invalid input exit=1",
            "log_sha256_note": "log file is the evidence file itself (checks evidence == run log)",
        }
        ev_p.write_text(json.dumps(ev_doc, ensure_ascii=False) + "\n", encoding="utf-8")
        log_rel = f"logs/{tag}-{iid}.log"
        log_p = work / log_rel
        log_p.parent.mkdir(parents=True, exist_ok=True)
        log_p.write_text(
            f"RUN LOG for {iid} tag={tag}\nargv: python verify.py --item {iid} --tag {tag}\n"
            f"candidate_sha256: {cand_sha}\nexit_code: 0\nstdout: verified {iid} positive=total6 negative=rejected_invalid (exit=1)\n",
            encoding="utf-8", newline="\n")
        log_sha = sha_file(log_p)
        checks.append({"id": iid, "observed": f"{tag} verified {iid} matches expected total=6 (exit=0)", "evidence": log_rel})
        run_receipts.append({
            "item": iid, "argv": ["python", "verify.py", "--item", iid, "--tag", tag],
            "exit_code": 0, "negative_exit_code": 1, "expected": f"{iid} 实测输出 total=6 且命令退出码为 0",
            "negative": f"输入破坏时退出非零（实测 negative_exit_code=1 并拒绝）",
            "log_path": log_rel, "log_sha256": log_sha, "candidate_sha256": cand_sha,
        })
        rc_ci, body_ci, err_ci = run_cli("task_guard.py", "--root", str(work), "--close-item", iid, "--evidence", log_rel)
        assert rc_ci == 0, f"close-item {iid} failed: {body_ci} {err_ci}"
    host_report = {
        "hosts": [{"host": "codex", "configured": True, "enabled": True, "approved_or_trusted": False,
                   "loaded": False, "invoked": False, "verified": False, "last_event": None, "overall": "UNVERIFIABLE"}]
    }
    req = {"checks": checks, "run_receipts": run_receipts, "host_gate_report": host_report}
    req = gate_fix.augment_self_check(req, work=work, plan_text=str(plan.get("goal") or ""))
    return req, checks, run_receipts, cand_sha


def close_all_with_evidence(work: Path, items: list[str], tag: str, content_prefix: str) -> list[str]:
    ensure_reopen(work, items)
    logs = []
    for i in items:
        rel = f"evidence/{tag}-{i}.log"
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"{content_prefix} {i} {tag}: verified positive & negative exit=0\n", encoding="utf-8")
        rc, b, e = run_cli("task_guard.py", "--root", str(work), "--close-item", i, "--evidence", rel)
        assert rc == 0, (i, b, e)
        logs.append(rel)
    return logs


def simple_sc_request(work: Path, plan: dict, logs: list[str], tag: str):
    checks = [{"id": i, "observed": f"{tag} 实测 {i} 通过 (exit=0)", "evidence": log_rel} for i, log_rel in zip(plan["items"], logs)]
    req = {"checks": checks}
    return gate_fix.augment_self_check(req, work=work, plan_text=str(plan.get("goal") or ""))


def draft_for(plan, work: Path, completed_items, stage="送交独立审核", next_text="按全部冻结判据独立复核"):
    comp = [{"item": it, "evidence": ev} for it, ev in completed_items]
    return {
        "goal": plan["goal"], "scope": "全部冻结判据范围内交付物与证据", "stage": stage, "next": next_text,
        "changes": [{"path": "out.txt", "change": "更新交付产物至本轮复验版本", "reason": "按冻结判据修复并复验"}],
        "decisions": [], "attempts": [], "completed": comp, "open": [],
        "files": ["out.txt"],
    }


def reviewer_rows(plan, work: Path, tag: str, fail_ids=()):
    rows = []
    for i in plan["items"]:
        rel = f"review-ev/{tag}-{i}.txt"
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        is_fail = i in fail_ids
        p.write_text(f"reviewer independent audit {tag} {i}: {'FAIL observed missing value' if is_fail else 'PASS verified total=6'}\n",
                     encoding="utf-8")
        row = {"id": i, "outcome": "fail" if is_fail else "pass",
               "observed": f"{tag} 审核实测 {'不符：值仍为 5' if is_fail else '通过：输出 total=6 且命令退出码 0'}",
               "evidence": rel}
        if is_fail:
            row.update(expected=f"{i} 输出必须为 total=6 且复验命令退出码为 0",
                       next=f"修正 {i} 的输出计算并在原入口复验",
                       pass_test={"verify_by": f"python verify.py --item {i} 读取输出核对数值",
                                  "positive": f"{i} 输出 total=6 且命令退出码为 0",
                                  "negative": f"{i} 输出非 6 或缺失时返回非零退出码拒绝"})
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Test 1: exact r10 regression — 21 pass + 5 extra blockers -> no CURRENT write / no owner ticket
# ---------------------------------------------------------------------------

def test_exact_r10_and_findings_closure():
    with tempfile.TemporaryDirectory(prefix="pg-r10-") as td:
        b = Path(td).resolve()
        archive = b / "archive"
        task = "r10-exact-replay"
        work, plan = init_project(b, archive, task, ORIG_21_IDS, strict=False)
        logs = close_all_with_evidence(work, ORIG_21_IDS, "t1", "producer pass verified total=6")
        sc_req = simple_sc_request(work, plan, logs, "t1")
        rc, sc, _ = relay(archive, task, "self-check", work, "workbuddy", "p0", sc_req)
        assert rc == 0, sc
        d = draft_for(plan, work, list(zip(ORIG_21_IDS, logs)))
        rc, off, _ = relay(archive, task, "publish", work, "workbuddy", "p0", d, receiver="codex")
        assert rc == 0 and off["state"] == "OFFERED", off

        base_task = archive / "projects/demo/handoffs" / task
        cur_path = base_task / "CURRENT.json"

        rc, cl, _ = relay(archive, task, "claim", b / "rev-claim", "codex", "c1", ticket=off["ticket"])
        assert rc == 0, cl
        rw = Path(cl["continuation_workspace"])

        cur_before = sha_file(cur_path)
        snaps_before = len(list((base_task / "snapshots").iterdir()))

        # Case A: 21 pass + 5 open findings -> review rc=1 BEFORE CURRENT write, no ticket
        f5 = [{"id": f"HYG-0{i}", "finding": f"计划外空间阻断 {i}", "severity": "blocker", "status": "open"} for i in range(1, 6)]
        req_a = {"checks": reviewer_rows(plan, rw, "ra", fail_ids=()), "findings": f5}
        req_a = gate_fix.augment_review(req_a, plan_text=plan["goal"], work=rw)
        rc_a, body_a, _ = relay(archive, task, "review", rw, "codex", "c1", req_a, ticket=off["ticket"])
        cur_mid = sha_file(cur_path)
        snaps_mid = len(list((base_task / "snapshots").iterdir()))

        # Case B: 21 pass + report text containing extra blockers -> review rc=1, CURRENT unchanged
        req_b = {"checks": reviewer_rows(plan, rw, "rb", fail_ids=()),
                 "report_text": "# 复审报告\n\n21 项判据 PASS。\n\n额外发现：\n- HYG-01: BLOCKER 既存目录可追认删除\n- HYG-02: BLOCKER token 可伪造\n\n结论：未通过\n"}
        req_b = gate_fix.augment_review(req_b, plan_text=plan["goal"], work=rw)
        rc_b, _, _ = relay(archive, task, "review", rw, "codex", "c1", req_b, ticket=off["ticket"])
        # Also reviewer cannot call publish --review directly to produce owner ticket while review not clean
        d_rev = draft_for(plan, rw, [(i, r["evidence"]) for i, r in zip(ORIG_21_IDS, reviewer_rows(plan, rw, "rd", fail_ids=()))])
        rc_pub_rev, body_pub_rev, _ = relay(archive, task, "publish", rw, "codex", "c1", d_rev, review=True)
        cur_after_all = sha_file(cur_path)

        check("gate01-r10-exact-21pass-plus-5extra-blockers-rejected-before-CURRENT",
              rc_a == 1 and rc_b == 1 and cur_before == cur_mid == cur_after_all and snaps_before == snaps_mid
              and body_pub_rev.get("state") != "AWAIT_USER_REVIEW",
              f"rc_a={rc_a} rc_b={rc_b} pub_rev={rc_pub_rev} cur_same={cur_before == cur_after_all}")

        # Case C: all findings closed with real resolution evidence -> normal review pass + publish --review
        res_files = []
        f_closed = []
        for i in range(1, 6):
            rel = f"res/hyg-0{i}.log"
            (rw / rel).parent.mkdir(parents=True, exist_ok=True)
            (rw / rel).write_text(f"HYG-0{i} resolved re-verification exit=0 verified\n", encoding="utf-8")
            f_closed.append({"id": f"HYG-0{i}", "finding": f"阻断 {i} 已修复", "severity": "blocker", "status": "closed",
                             "disposition": "fixed", "root_cause": f"定位到第{i}项归属校验根因并补齐句柄身份核验",
                             "resolution_evidence": rel, "verify_command": f"python verify.py --item HYG-0{i}", "exit_code": 0})
        req_c = {"checks": reviewer_rows(plan, rw, "rc", fail_ids=()), "findings": f_closed}
        req_c = gate_fix.augment_review(req_c, plan_text=plan["goal"], work=rw)
        rc_c, body_c, _ = relay(archive, task, "review", rw, "codex", "c1", req_c, ticket=off["ticket"])

        # Tamper resolution evidence after review -> publish --review MUST reject
        (rw / "res/hyg-01.log").write_text("TAMPERED AFTER REVIEW\n", encoding="utf-8")
        d_ok = draft_for(plan, rw, [(i, row["evidence"]) for i, row in enumerate(reviewer_rows(plan, rw, "rc", fail_ids=()))] if False else
                         [(it["id"], it["proof"]["path"]) for it in body_c.get("review", {}).get("checks", [])] if body_c.get("review") else [(i, f"review-ev/rc-{i}.txt") for i in ORIG_21_IDS])
        # Use actual review checks from returned body if present (quality_action returns {'state':..., 'review': result})
        rev_obj = body_c.get("review") if isinstance(body_c.get("review"), dict) else None
        if rev_obj:
            d_ok = draft_for(plan, rw, [(c["id"], c["proof"]["reference"]) for c in rev_obj["checks"]],
                             stage="终验", next_text="送用户终验")
        rc_tam, body_tam, _ = relay(archive, task, "publish", rw, "codex", "c1", d_ok, ticket=off["ticket"], review=True)

        # Restore exact bytes of resolution evidence, then publish --review passes
        # (Since publish failed on tamper, restore content to pass binding check)
        (rw / "res/hyg-01.log").write_text("HYG-01 resolved re-verification exit=0 verified\n", encoding="utf-8")
        # Note review proof sha256 in QUALITY is checked via is_finding_closed (file_sha256 matches stored resolution evidence sha -> restored exact content matches!)
        rc_good, body_good, _ = relay(archive, task, "publish", rw, "codex", "c1", d_ok, ticket=off["ticket"], review=True)
        check("gate01-findings-closed-verified-and-tampered-resolution-blocks-owner-publish",
              rc_c == 0 and body_c.get("state") == "INDEPENDENT_REVIEW_PASSED"
              and rc_tam == 1 and body_tam.get("state") != "AWAIT_USER_REVIEW"
              and rc_good == 0 and body_good.get("state") == "AWAIT_USER_REVIEW",
              f"rc_c={rc_c} st_c={body_c.get('state')} rc_tam={rc_tam} rc_good={rc_good} good={str(body_good)[:160]}")


# ---------------------------------------------------------------------------
# Test 2: strict_gates run_receipts / PENDING / candidate drift / staging mutation
# ---------------------------------------------------------------------------

def test_strict_selfcheck_and_publish_drift():
    with tempfile.TemporaryDirectory(prefix="pg-strict-") as td:
        b = Path(td).resolve()
        archive = b / "archive"
        task = "strict-gates-01"
        items = ["T-01", "T-02"]
        work, plan = init_project(b, archive, task, items, strict=True, out_content="total=6")

        # 1) run_receipts missing one item -> self-check rc=1
        req_ok, checks, receipts, cand_sha = make_run_artifacts(work, plan, "s1", task, "total=6 run1")
        bad_missing = {**req_ok, "run_receipts": receipts[:1]}
        rc_m, _, _ = relay(archive, task, "self-check", work, "workbuddy", "p0", bad_missing)
        # Restore receipts baseline then test stale log_sha256 & old candidate_sha256
        bad_log = copy.deepcopy(req_ok)
        bad_log["run_receipts"][0]["log_sha256"] = "0" * 64
        rc_l, _, _ = relay(archive, task, "self-check", work, "workbuddy", "p0", bad_log)
        bad_cand = copy.deepcopy(req_ok)
        bad_cand["run_receipts"][0]["candidate_sha256"] = "9" * 64
        rc_c, _, _ = relay(archive, task, "self-check", work, "workbuddy", "p0", bad_cand)
        # Non-zero exit_code receipt rejected
        bad_rc = copy.deepcopy(req_ok)
        bad_rc["run_receipts"][0]["exit_code"] = 1
        rc_e, _, _ = relay(archive, task, "self-check", work, "workbuddy", "p0", bad_rc)
        # Valid self-check passes
        rc_ok, sc, _ = relay(archive, task, "self-check", work, "workbuddy", "p0", req_ok)
        check("gate01-strict-run-receipts-positives-and-negatives",
              rc_m == 1 and rc_l == 1 and rc_c == 1 and rc_e == 1 and rc_ok == 0,
              f"m={rc_m} l={rc_l} c={rc_c} e={rc_e} ok={rc_ok}")

        # Tamper PENDING.md after self-check (add extra open item row) -> publish rejected
        pending_orig = (work / "PENDING.md").read_bytes()
        d = draft_for(plan, work, [(i, c["evidence"]) for i, c in zip(items, checks)])
        (work / "PENDING.md").write_text((work / "PENDING.md").read_text("utf-8") +
                                         "- [ ] T-99 额外未登记待办\n  - 证据：待登记\n  - 验收判据：额外判据\n  - 依赖：无\n", encoding="utf-8")
        rc_p_tamp, body_p_tamp, _ = relay(archive, task, "publish", work, "workbuddy", "p0", d, receiver="codex")
        (work / "PENDING.md").write_bytes(pending_orig)
        # Also task_guard.decision must not return VERIFY with extra PENDING row (verified above by publish failure)
        rc_p_ok, off, _ = relay(archive, task, "publish", work, "workbuddy", "p0", d, receiver="codex")
        check("gate01-tampered-pending-blocks-publish-then-clean-passes",
              rc_p_tamp == 1 and body_p_tamp.get("state") != "OFFERED" and rc_p_ok == 0 and off["state"] == "OFFERED",
              f"tamper={rc_p_tamp} ok={rc_p_ok}")

        # Candidate drift between self-check and a fresh OFFERED candidate:
        task2 = "strict-drift-2"
        work2, plan2 = init_project(b, archive, task2, ["T-01"], strict=True, out_content="v1")
        req2, checks2, _, _ = make_run_artifacts(work2, plan2, "s1", task2, "v1 total=6")
        rc_sc2, _, _ = relay(archive, task2, "self-check", work2, "workbuddy", "p0", req2)
        d2 = draft_for(plan2, work2, [("T-01", checks2[0]["evidence"])])
        # Modify artifact out.txt after self-check -> publish rejected
        (work2 / "out.txt").write_text("v1 total=6 MODIFIED AFTER SELFCHECK\n", encoding="utf-8")
        rc_drift, body_drift, _ = relay(archive, task2, "publish", work2, "workbuddy", "p0", d2, receiver="codex")
        base2_task = archive / "projects/demo/handoffs" / task2
        no_current_created = not (base2_task / "CURRENT.json").exists() or json.loads((base2_task / "CURRENT.json").read_text("utf-8")).get("state") not in ("OFFERED", "AWAIT_USER_REVIEW")

        # In-process staging mutation injection: modify out.txt DURING save_revision stage copy (before verify_source)
        sys.path.insert(0, str(SCRIPTS))
        import relay as relay_mod
        (work2 / "out.txt").write_text("v1 total=6\n", encoding="utf-8")
        rc_sc3, sc3, _ = relay(archive, task2, "self-check", work2, "workbuddy", "p0", make_run_artifacts(work2, plan2, "s3", task2, "v1 total=6")[0])
        req3 = make_run_artifacts(work2, plan2, "s4", task2, "v1 total=6")[0]
        relay(archive, task2, "self-check", work2, "workbuddy", "p0", req3)
        d3 = draft_for(plan2, work2, [("T-01", f"logs/s4-T-01.log")])
        cur3_before = sha_file(base2_task / "CURRENT.json") if (base2_task / "CURRENT.json").exists() else "ABSENT"
        snaps_before = set(p.name for p in (base2_task / "snapshots").iterdir()) if (base2_task / "snapshots").is_dir() else set()

        real_copy = relay_mod.shutil.copyfile
        injected_flag = {"done": False}

        def evil_copy(src, dst, *a, **kw):
            r = real_copy(src, dst, *a, **kw)
            if not injected_flag["done"] and Path(src).name == "out.txt":
                injected_flag["done"] = True
                # External mutation of workspace source during staging commit
                (work2 / "out.txt").write_text("CORRUPTED DURING PUBLISH STAGING\n", encoding="utf-8")
            return r

        relay_mod.shutil.copyfile = evil_copy
        try:
            caught = None
            try:
                relay_mod.publish((base2_task), archive, "demo", task2, work2, "workbuddy", "p0", "codex", d3, None)
            except Exception as exc:
                caught = exc
        finally:
            relay_mod.shutil.copyfile = real_copy
        cur3_after = sha_file(base2_task / "CURRENT.json") if (base2_task / "CURRENT.json").exists() else "ABSENT"
        snaps_after = set(p.name for p in (base2_task / "snapshots").iterdir()) if (base2_task / "snapshots").is_dir() else set()

        check("gate01-candidate-drift-and-staging-mutation-abort-before-snapshot-and-CURRENT",
              rc_drift == 1 and caught is not None and injected_flag["done"] and cur3_before == cur3_after and snaps_before == snaps_after,
              f"drift_rc={rc_drift} stage_caught={type(caught).__name__ if caught else None} injected={injected_flag['done']} cur_same={cur3_before == cur3_after} snaps_same={snaps_before == snaps_after}")


# ---------------------------------------------------------------------------
# Test 3: GATE-02 / HYG-17 — 3 persistent closure attempts, 4th rejected, no reset
# ---------------------------------------------------------------------------

def test_closure_budget_persistent_and_race():
    with tempfile.TemporaryDirectory(prefix="pg-budget-") as td:
        b = Path(td).resolve()
        archive = b / "archive"
        task = "budget-persist-3"
        work, plan = init_project(b, archive, task, ["T-01"], strict=False, out_content="v0")

        def prod_submit_and_review_fail(sess_p, sess_c, prev_ticket, tag, closure=False):
            nonlocal work
            if prev_ticket is None:
                sess_p = "p0"
            if prev_ticket is not None:
                rc_c, cl, _ = relay(archive, task, "claim", b / f"claim-{tag}", "workbuddy", sess_p, ticket=prev_ticket)
                assert rc_c == 0, cl
                work = Path(cl["continuation_workspace"])
            (work / "out.txt").write_text(f"{tag} business result value={100 + len(tag)} output={tag}\n", encoding="utf-8")
            close_all_with_evidence(work, ["T-01"], tag, f"producer {tag} value {tag}")
            sc_req = simple_sc_request(work, plan, [f"evidence/{tag}-T-01.log"], tag)
            if prev_ticket is not None:
                sc_req["repairs"] = [{"id": "T-01", "item": "T-01", "change": f"repaired in {tag}", "root_cause": f"root cause fixed {tag}",
                                      "evidence": f"evidence/{tag}-T-01.log"}]
            # Use plan.items keys properly
            item_key = list(plan["items"].keys())[0] if isinstance(plan["items"], dict) else "T-01"
            # Align repair item id with plan key
            for r in sc_req.get("repairs", []):
                r["id"] = item_key
                r["item"] = item_key
            rc_sc, sc, _ = relay(archive, task, "self-check", work, "workbuddy", sess_p, sc_req, ticket=prev_ticket)
            assert rc_sc == 0, f"self-check failed {tag}: {sc}"
            dk = draft_for(plan, work, [(item_key, f"evidence/{tag}-{item_key}.log")],
                           stage=f"{tag} 送审", next_text="复核")
            if closure:
                batch_id = quality.resolve_batch(quality.load(archive / "projects/demo/handoffs" / task), {})["batch_id"]
                dk["closure"] = {"mode": "independent_closure", "batch_id": batch_id,
                                 "candidate_signature": sc["signature"],
                                 "frozen_items": sorted(plan["items"].keys()),
                                 "reviewer": "codex", "producer": "workbuddy"}
            rc_pub, off, _ = relay(archive, task, "publish", work, "workbuddy", sess_p, dk, ticket=prev_ticket, receiver="codex")
            assert rc_pub == 0 and off["state"] == "OFFERED", f"publish failed {tag}: {off}"
            rc_cl, c_cl, _ = relay(archive, task, "claim", b / f"rev-{tag}", "codex", sess_c, ticket=off["ticket"])
            assert rc_cl == 0, c_cl
            rw = Path(c_cl["continuation_workspace"])
            # Always fail T-01
            rev_req = {"checks": reviewer_rows({"items": [item_key]}, rw, f"rev-{tag}", fail_ids=(item_key,))}
            rev_req = gate_fix.augment_review(rev_req, plan_text=plan["goal"], work=rw)
            rc_rv, rv_body, _ = relay(archive, task, "review", rw, "codex", sess_c, rev_req, ticket=off["ticket"])
            assert rc_rv == 0 and rv_body.get("state") == "OFFERED", f"review fail expected return ticket {tag}: {rv_body}"
            return rv_body["ticket"], rv_body

        # 3 ordinary failures -> batch_round 3 converging (tickets/sessions all different across rounds!)
        t_ret, _ = prod_submit_and_review_fail("p-r1", "c-r1", None, "r1", closure=False)
        t_ret, _ = prod_submit_and_review_fail("p-r2", "c-r2", t_ret, "r2", closure=False)
        t_ret, r3_body = prod_submit_and_review_fail("p-r3", "c-r3", t_ret, "r3", closure=False)
        # After 3rd ordinary failure: claim to work copy for closure attempts
        base_task = archive / "projects/demo/handoffs" / task
        cur = json.loads((base_task / "CURRENT.json").read_text("utf-8"))
        bstate = finding_gate.get_budget_state(base_task)
        q_after3 = json.loads((base_task / "QUALITY.json").read_text("utf-8"))

        # 3 closure failures (attempts 1, 2, 3 — each with fresh candidate/evidence)
        t_ret = t_ret  # return ticket from ordinary round 3 held by workbuddy on claim
        t_prev = t_ret
        for cidx in range(1, 4):
            # producer claims previous return ticket
            sess_p = f"p-cl-{cidx}"
            rc_cl, clp, _ = relay(archive, task, "claim", b / f"pclaim-{cidx}", "workbuddy", sess_p, ticket=t_prev)
            assert rc_cl == 0, clp
            work = Path(clp["continuation_workspace"])
            close_all_with_evidence(work, ["T-01"], f"cl{cidx}", f"closure fix {cidx} new artifact")
            (work / "out.txt").write_text(f"closure fix {cidx} business value\n", encoding="utf-8")
            close_all_with_evidence(work, ["T-01"], f"cl{cidx}b", f"closure fix {cidx} b evidence")
            close_all_with_evidence(work, ["T-01"], f"cl{cidx}final", f"closure fix {cidx} final evidence")
            log_rel = f"evidence/cl{cidx}final-T-01.log"
            sc_req = simple_sc_request(work, plan, [log_rel], f"cl{cidx}")
            sc_req["repairs"] = [{"id": "T-01", "item": "T-01", "change": f"closure fix {cidx} real content", "root_cause": f"rc-{cidx} 根因迭代",
                                  "evidence": log_rel}]
            rc_sc, sc, _ = relay(archive, task, "self-check", work, "workbuddy", sess_p, sc_req, ticket=t_prev)
            assert rc_sc == 0, f"closure self-check {cidx} failed: {sc}"
            batch_id = (json.loads((base_task / "QUALITY.json").read_text("utf-8")).get("batch") or {}).get("batch_id")
            dk = draft_for(plan, work, [("T-01", log_rel)], stage=f"closure {cidx}", next_text="结案复核")
            dk["closure"] = {"mode": "independent_closure", "batch_id": batch_id, "candidate_signature": sc["signature"],
                             "frozen_items": ["T-01"], "reviewer": "codex", "producer": "workbuddy"}
            rc_pub, offc, _ = relay(archive, task, "publish", work, "workbuddy", sess_p, dk, ticket=t_prev, receiver="codex")
            assert rc_pub == 0 and offc["state"] == "OFFERED", f"closure publish {cidx} must be allowed (attempt {cidx} of 3): {offc}"
            rc_rcl, rcl, _ = relay(archive, task, "claim", b / f"rc-{cidx}", "codex", f"c-cl-{cidx}", ticket=offc["ticket"])
            assert rc_rcl == 0, rcl
            rw = Path(rcl["continuation_workspace"])
            rev_req = {"checks": reviewer_rows({"items": ["T-01"]}, rw, f"crc-{cidx}", fail_ids=("T-01",))}
            rev_req = gate_fix.augment_review(rev_req, plan_text=plan["goal"], work=rw)
            rc_rv, rvb, _ = relay(archive, task, "review", rw, "codex", f"c-cl-{cidx}", rev_req, ticket=offc["ticket"])
            assert rc_rv == 0 and rvb.get("state") == "OFFERED", f"closure review fail {cidx} must return to producer: {rvb}"
            t_prev = rvb["ticket"]

        # Now 3 closure attempts have failed: budget must be escalated, remaining=0, and 4th closure publish REJECTED before CURRENT write
        bst_after = finding_gate.get_budget_state(base_task)
        # Producer claims and prepares a genuine changed candidate + self-check (internal diagnosis still allowed)
        rc_cl4, cl4, _ = relay(archive, task, "claim", b / "pclaim-4", "workbuddy", "p-cl-4", ticket=t_prev)
        assert rc_cl4 == 0, cl4
        work4 = Path(cl4["continuation_workspace"])
        (work4 / "out.txt").write_text("closure 4 new candidate content completely different\n", encoding="utf-8")
        from protocol_lib import checklist as _cl4
        (work4 / "PENDING.md").write_text(_cl4.reopen_items((work4 / "PENDING.md").read_text("utf-8"), ["T-01"]), encoding="utf-8")
        close_all_with_evidence(work4, ["T-01"], "cl4", "closure 4 new evidence")
        sc_req4 = simple_sc_request(work4, plan, ["evidence/cl4-T-01.log"], "cl4")
        sc_req4["repairs"] = [{"id": "T-01", "item": "T-01", "change": "closure 4 new fix", "root_cause": "rc-4 new root cause",
                               "evidence": "evidence/cl4-T-01.log"}]
        rc_sc4, sc4, _ = relay(archive, task, "self-check", work4, "workbuddy", "p-cl-4", sc_req4, ticket=t_prev)
        cur_before4 = sha_file(base_task / "CURRENT.json")
        snaps_before4 = sorted(p.name for p in (base_task / "snapshots").iterdir())
        batch_id_now = (json.loads((base_task / "QUALITY.json").read_text("utf-8")).get("batch") or {}).get("batch_id")
        # Also tamper QUALITY.json batch downward to 0 to try resetting persistent budget!
        qdoc = json.loads((base_task / "QUALITY.json").read_text("utf-8"))
        qdoc["batch"]["batch_round"] = 0
        qdoc["batch"]["closure"]["attempt"] = 0
        (base_task / "QUALITY.json").write_text(json.dumps(qdoc, ensure_ascii=False), encoding="utf-8")

        dk4 = draft_for(plan, work4, [("T-01", "evidence/cl4-T-01.log")], stage="closure 4 attempt", next_text="结案")
        dk4["closure"] = {"mode": "independent_closure", "batch_id": batch_id_now, "candidate_signature": sc4.get("signature"),
                          "frozen_items": ["T-01"], "reviewer": "codex", "producer": "workbuddy"}
        rc_4th, body_4th, _ = relay(archive, task, "publish", work4, "workbuddy", "p-cl-4", dk4, ticket=t_prev, receiver="codex")
        cur_after4 = sha_file(base_task / "CURRENT.json")
        snaps_after4 = sorted(p.name for p in (base_task / "snapshots").iterdir())

        # Relay inspect must report open blockers / non-verified and persistent remaining closure attempts == 0
        rc_ins, ins_body, _ = run_cli("relay.py", "--archive-root", str(archive), "--project", "demo", "--task", task, "inspect")

        check("gate02-hyg17-3-closure-attempts-then-4th-hard-rejected-no-current-or-snapshot-write",
              bst_after["closure_attempts"] == 3 and bst_after["remaining_closure_attempts"] == 0 and bst_after["status"] == "escalated"
              and rc_sc4 == 0 and rc_4th == 1 and cur_before4 == cur_after4 and snaps_before4 == snaps_after4,
              f"bst={bst_after['closure_attempts']}/{bst_after['status']} sc4={rc_sc4} rc4={rc_4th} cur_same={cur_before4 == cur_after4}")

        # Concurrent two publish processes on the SAME held fresh ticket: exactly one succeeds, other rejected, CURRENT valid
        with tempfile.TemporaryDirectory(prefix="pg-race-") as td2:
            b2 = Path(td2).resolve()
            arch2 = b2 / "arch"
            task2 = "race-two-publish"
            w2, pl2 = init_project(b2, arch2, task2, ["T-01"], strict=False)
            logs2 = close_all_with_evidence(w2, ["T-01"], "t1", "race content")
            sc2 = simple_sc_request(w2, pl2, logs2, "t1")
            rc_sc, _, _ = relay(arch2, task2, "self-check", w2, "workbuddy", "p0", sc2)
            assert rc_sc == 0
            d2 = draft_for(pl2, w2, [("T-01", logs2[0])])

            def run_one_pub(idx):
                return relay(arch2, task2, "publish", w2, "workbuddy", "p0", d2, receiver="codex")

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                f1 = ex.submit(run_one_pub, 0)
                f2 = ex.submit(run_one_pub, 1)
                r_1, r_2 = f1.result(), f2.result()
            rc_ins2, ins2, _ = run_cli("relay.py", "--archive-root", str(arch2), "--project", "demo", "--task", task2, "inspect")
            ok_race = ((r_1[0] == 0) != (r_2[0] == 0)) and rc_ins2 == 0 and ins2.get("state") == "OFFERED"

            # SQLite atomic counter under 4 concurrent threads (no lost increments)
            bdb_dir = b2 / "budget-unit-base"
            bdb_dir.mkdir()

            def bump(k):
                for j in range(10):
                    finding_gate.record_ordinary_review_failure(bdb_dir, f"cand-{k}-{j}", ["X-1"])
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                list(ex.map(bump, range(4)))
            st_db = finding_gate.get_budget_state(bdb_dir)

            check("gate02-concurrent-two-publish-exactly-one-wins-and-sqlite-counter-atomic",
                  ok_race and st_db["ordinary_failures"] == 40, f"rcs={(r_1[0], r_2[0])} inspect={rc_ins2} st={ins2.get('state')} db_ord={st_db['ordinary_failures']}")

            # Bottom-level ordinary budget gate must directly refuse a 4th ordinary submission (HYG-17 / GATE-02)
            bdb_ord4 = b2 / "budget-ord4-direct"
            bdb_ord4.mkdir()
            for k in range(3):
                finding_gate.record_ordinary_review_failure(bdb_ord4, f"ord-{k}", ["HYG-17"])
            ord4_direct_rejected = False
            try:
                finding_gate.check_budget_for_publish(bdb_ord4, "ordinary", "ord-4-brand-new",
                                                      {"batch_id": "batch-fake-reset", "batch_round": 0, "closure": None},
                                                      {"checks": {}}, [])
            except ValueError:
                ord4_direct_rejected = True
            check("gate02-hyg17-ordinary-4th-refused-at-bottom-budget-gate",
                  ord4_direct_rejected and finding_gate.get_budget_state(bdb_ord4)["ordinary_failures"] == 3,
                  f"ord4_direct_rejected={ord4_direct_rejected}")


# ---------------------------------------------------------------------------
# Test 4: GATE-03 host states, fake 100%, crash os._exit(9), report split, ledger tamper
# ---------------------------------------------------------------------------

def test_host_gate_fake100_crash_and_tamper():
    # 1) GATE-03 host report validation
    w_tmp = Path(tempfile.mkdtemp(prefix="pg-g3-"))
    bad_hg = {"hosts": [{"host": "qwen", "configured": True, "enabled": True, "approved_or_trusted": "UNKNOWN",
                        "loaded": "UNKNOWN", "invoked": False, "verified": True, "last_event": None, "overall": "PASS"}]}
    ok_g3 = False
    try:
        finding_gate.validate_host_gate_report(w_tmp, {"strict_gates": True, "items": {"GATE-03": "x"}}, {"host_gate_report": bad_hg})
    except ValueError:
        ok_g3 = True
    # Valid UNVERIFIABLE report accepted
    good_hg = {"hosts": [dict(bad_hg["hosts"][0], verified=False, overall="UNVERIFIABLE")]}
    out_g3 = finding_gate.validate_host_gate_report(w_tmp, {"strict_gates": True, "items": {}}, {"host_gate_report": good_hg})
    check("gate03-host-unknown-cannot-be-verified-pass", ok_g3 and out_g3["all_pass"] is False and out_g3["summary"]["unverifiable"] == 1, out_g3)

    # GATE-03 minimal-delta & provenance matrix: every verified=True claim missing ANY required truth/provenance must raise
    def _refuses(h_row, extra_proof=None):
        try:
            res = finding_gate.validate_host_gate_report(w_tmp, {"strict_gates": True, "items": {"GATE-03": "x"}}, {"host_gate_report": {"hosts": [h_row], **(extra_proof or {})}})
            return (not res["all_pass"]), f"not-rejected all_pass={res['all_pass']}"
        except ValueError as e:
            return True, str(e)[:90]

    valid_le = {
        "trigger_class": "host_live", "host": "codex", "hook_event_name": "Stop", "event_name": "Stop",
        "session_id": "sess-live-current-1", "at": "2026-12-30 05:00:00", "timestamp": 1798600000.0,
        "config_sha256": "a" * 64, "script_sha256": "b" * 64,
    }
    base_live_row = {"host": "codex", "configured": True, "enabled": True, "approved_or_trusted": True,
                     "loaded": True, "invoked": True, "verified": True, "last_event": valid_le, "overall": "PASS"}
    scenarios_g3 = {
        "loaded_UNKNOWN": (dict(base_live_row, loaded="UNKNOWN"), {}),
        "fixture_last_event": (dict(base_live_row, last_event={"event": "fixture"}), {}),
        "adapter_selftest_last_event": (dict(base_live_row, last_event=dict(valid_le, trigger_class="adapter_selftest")), {}),
        "missing_config_sha": (dict(base_live_row, last_event={k: v for k, v in valid_le.items() if k != "config_sha256"}), {}),
        "wrong_session": (base_live_row, {"expected_session_id": "sess-DIFFERENT"}),
        "old_config": (base_live_row, {"expected_config_sha256": "c" * 64}),
        "overall_not_pass": (dict(base_live_row, overall="UNVERIFIABLE"), {}),
    }
    sc_results = {k: _refuses(v[0], v[1]) for k, v in scenarios_g3.items()}

    # Real on-disk evidence bundle for a verified host row: journal + executed script + candidate ZIP containing identical script.
    # Non-codex host 'workbuddy' used here for fast deterministic unit matrix (Codex native RPC trust covered in redteam & live probes).
    scripts_d = w_tmp / "pkg" / "scripts"
    scripts_d.mkdir(parents=True)
    s_src = Path(__file__).resolve().parent / "session_hygiene.py"
    s_dst = scripts_d / "session_hygiene.py"
    s_dst.write_bytes(s_src.read_bytes())
    import zipfile as _zf
    zip_p = w_tmp / "candidate.zip"
    with _zf.ZipFile(str(zip_p), "w") as zf:
        zf.write(str(s_dst), "engineering-research-protocol/scripts/session_hygiene.py")
    zip_sha = hashlib.sha256(zip_p.read_bytes()).hexdigest()
    le_wb = {
        "trigger_class": "host_live", "host": "workbuddy", "hook_event_name": "Stop", "event_name": "Stop",
        "session_id": "sess-wb-real-bundle-1", "at": "2026-12-30 19:00:00", "timestamp": 1798600000.5,
        "config_sha256": "a" * 64, "script_sha256": hashlib.sha256(s_dst.read_bytes()).hexdigest(), "host_pid": 4242,
    }
    j_p = w_tmp / "journal.json"
    j_p.write_text(json.dumps({"hosts": {"workbuddy": {"host_live": {"count": 1, "last_event": le_wb, "recent_events": [le_wb]}}}}), encoding="utf-8")
    cfg_file = w_tmp / "settings.json"
    cfg_file.write_text("{}", encoding="utf-8")
    es_real = {"journal_path": str(j_p), "script_path": str(s_dst), "candidate_zip_path": str(zip_p),
               "candidate_sha256": zip_sha, "config_toml_path": str(cfg_file), "trial_session_id": le_wb["session_id"]}
    row_real = {"host": "workbuddy", "configured": True, "enabled": True, "approved_or_trusted": True,
                "loaded": True, "invoked": True, "verified": True, "last_event": le_wb, "overall": "PASS",
                "trial_session_id": le_wb["session_id"], "evidence_source": es_real}
    plan_g3 = {"strict_gates": True, "items": {"GATE-03": "x"}}
    ok_live, live_res = False, None
    roundtrip_ok = False
    try:
        live_res = finding_gate.validate_host_gate_report(w_tmp, plan_g3, {"host_gate_report": {"hosts": [row_real]}}, artifact_shas={zip_sha})
        rt_res = finding_gate.validate_host_gate_report(w_tmp, plan_g3, {"host_gate_report": live_res}, artifact_shas={zip_sha})
        ok_live = live_res["all_pass"] is True and live_res["summary"]["pass"] == 1
        roundtrip_ok = (rt_res == live_res)
    except ValueError:
        ok_live = False

    # New independent-source negative matrix (all must be rejected by real file/journal/ZIP re-verification)
    es_neg_checks = {}
    for label, mod_fn in [
        ("missing_evidence_source", lambda: {k: v for k, v in row_real.items() if k != "evidence_source"}),
        ("session_not_in_journal", lambda: dict(row_real, last_event=dict(le_wb, session_id="sess-NOT-IN-JOURNAL"))),
        ("wrong_script_sha_in_event", lambda: dict(row_real, last_event=dict(le_wb, script_sha256="c" * 64))),
        ("sidecar_only_no_journal_match", lambda: dict(row_real, evidence_source=dict(es_real, journal_path=str(cfg_file)))),
    ]:
        es_neg_checks[label] = _refuses(mod_fn())[0]
    # Old candidate binding: pass artifact_shas not containing this candidate ZIP
    try:
        finding_gate.validate_host_gate_report(w_tmp, plan_g3, {"host_gate_report": {"hosts": [row_real]}}, artifact_shas={"0" * 64})
        es_neg_checks["old_candidate_binding"] = False
    except ValueError:
        es_neg_checks["old_candidate_binding"] = True
    # Journal on disk modified AFTER report -> event removed -> re-validation must reject
    j_orig = j_p.read_bytes()
    j_p.write_text(json.dumps({"hosts": {"workbuddy": {"host_live": {"count": 0, "last_event": None, "recent_events": []}}}}), encoding="utf-8")
    es_neg_checks["journal_tampered_after_report"] = _refuses(row_real)[0]
    j_p.write_bytes(j_orig)

    check("gate03-minimal-delta-and-fake-last-event-rejected-live-accepted",
          all(v[0] for v in sc_results.values()) and ok_live and roundtrip_ok and all(es_neg_checks.values()),
          {"schema_neg": sc_results, "live_ok": ok_live, "roundtrip_ok": roundtrip_ok, "source_neg": es_neg_checks})

    # HYG-13 / GATE-03 current-trial envelope & frozen UNVERIFIABLE tristate (Codex rev7 closure additions)
    row_no_ts = {k: v for k, v in row_real.items() if k != "trial_session_id"}
    row_no_ts["evidence_source"] = {k: v for k, v in es_real.items() if k != "trial_session_id"}
    trial_checks = {
        "missing_trial_session_id_rejected": _refuses(row_no_ts)[0],
        "history_only_A_claimed_as_trial_B_rejected": _refuses(dict(row_real, trial_session_id="sess-trial-B-not-run"))[0],
        "row_vs_report_trial_id_conflict_rejected": _refuses(dict(row_real, trial_session_id=le_wb["session_id"]),
                                                             {"trial_session_id": "other-trial-top-id"})[0],
        "forged_event_session_for_trial_B_not_in_journal_rejected": _refuses(
            dict(row_real, trial_session_id="sess-wb-trial-B-new", last_event=dict(le_wb, session_id="sess-wb-trial-B-new")))[0],
        "configured_untrusted_overall_FAIL_rejected_by_release_gate": _refuses(
            {"host": "codex", "configured": True, "enabled": True, "approved_or_trusted": False, "loaded": "UNKNOWN",
             "invoked": False, "verified": False, "last_event": None, "overall": "FAIL"})[0],
        "configured_untrusted_UNVERIFIABLE_accepted": (
            finding_gate.validate_host_gate_report(
                w_tmp, {"strict_gates": True, "items": {"GATE-03": "x"}},
                {"host_gate_report": {"hosts": [{"host": "codex", "configured": True, "enabled": True,
                                                "approved_or_trusted": False, "loaded": "UNKNOWN", "invoked": False,
                                                "verified": False, "last_event": None, "overall": "UNVERIFIABLE"}]}}
            )["summary"]["unverifiable"] == 1
        ),
    }
    check("gate03-current-trial-session-binding-and-unverifiable-tristate",
          all(trial_checks.values()), trial_checks)
    shutil.rmtree(w_tmp, ignore_errors=True)

    # 2) Fake 100% + open finding ledger across quality.view, progress_view, task_guard.decision
    with tempfile.TemporaryDirectory(prefix="pg-fake100-") as td:
        b = Path(td).resolve()
        # task_guard.decision & quality.view on a strict task with all PENDING [x] but open finding_ledger
        root = b / "work"
        root.mkdir()
        (root / "TASK_FLOW.json").write_text(json.dumps({"task_id": "t", "mode": "full", "required": ["T-01"], "checklists": {}}), encoding="utf-8")
        (root / "ev.txt").write_text("evidence body\n", encoding="utf-8")
        dig = checklist.evidence(root, "ev.txt")
        (root / "PENDING.md").write_text(
            f"- [x] T-01 事项\n  - 证据：ev.txt\n  - 证据摘要：{dig}\n  - 验收判据：判据甲\n  - 依赖：无\n", encoding="utf-8")
        f_open = {"id": "F-OPEN", "severity": "blocker", "status": "open", "finding": "未关闭阻断"}
        open_ids = finding_gate.ledger_open_ids(root, {"finding_ledger": finding_gate.make_ledger([f_open])})
        qview = quality.view(
            {"plan": {"items": {"T-01": "判据甲"}, "questions": {}}, "finding_ledger": finding_gate.make_ledger([f_open])},
            {"phase": "verified", "review": {"checks": [{"id": "T-01", "outcome": "pass"}], "candidate_ticket": "tk", "blockers": []},
             "quality": {"phase": "verified"}},
            "tk", "AWAIT_USER_REVIEW")

        rows = [{"id": "T-01", "verified": True, "done": True}]
        pv = workbench_progress.progress_view(rows, "scope", True, None, "AWAIT_USER_REVIEW", "verified", "tk", None, None,
                                              open_blocker_ids=["F-OPEN"])
        # task_guard.decision with brief on base: create base QUALITY via quality.store
        from workbench import ANCHOR as WB_ANCHOR
        fake_arch = b / "fake-arch"
        base_fake = fake_arch / "projects" / "demo" / "handoffs" / "t"
        base_fake.mkdir(parents=True)
        quality.store(base_fake, {"schema": 1, "task": base_fake.name,
                                  "plan": {"items": {"T-01": "判据甲"}, "strict_gates": True, "questions": {}, "goal": "g"},
                                  "finding_ledger": finding_gate.make_ledger([f_open]), "answers": {},
                                  "coordinator": "workbuddy", "session": "s1", "workspace": str(root)})
        flow = json.loads((root / "TASK_FLOW.json").read_text("utf-8"))
        flow["session_id"] = "s1"
        (root / "TASK_FLOW.json").write_text(json.dumps(flow), encoding="utf-8")
        (root / WB_ANCHOR).parent.mkdir(parents=True, exist_ok=True)
        (root / WB_ANCHOR).write_text(json.dumps({"base": str(base_fake), "agent": "workbuddy", "session": "s1"}), encoding="utf-8")
        import task_guard as tg_mod
        d_guard = tg_mod.decision(root)
        check("gate01-fake-100-blocked-across-view-progress-and-task_guard",
              open_ids == ["F-OPEN"] and qview["phase"] != "verified" and pv["overall_percent"] < 100 and pv["task_complete"] is False
              and pv["task_state"] == "待返工/未验收" and d_guard["decision"] != "VERIFY",
              f"qview={qview['phase']} pv={pv['overall_percent']}/{pv['task_state']} guard={d_guard['decision']}")

        # 3) Tamper finding_ledger status in QUALITY.json without real evidence -> ledger_open_ids raises ValueError (fail-closed)
        good_l = finding_gate.make_ledger([f_open])
        good_l["entries"][0]["status"] = "closed"
        tamper_rejected = False
        try:
            finding_gate.ledger_open_ids(root, {"finding_ledger": good_l})
        except ValueError:
            tamper_rejected = True
        check("gate01-tampered-finding-ledger-status-digest-rejected", tamper_rejected)

        # 4) Process crash (os._exit(9)) DURING save_revision after stage build, before CURRENT.json write
        #    Spawn a real child Python process to hard-exit inside save_revision; OS lock must release & CURRENT stay intact.
        archive = b / "arch-crash"
        task = "crash-test"
        pw, pl = init_project(b, archive, task, ["T-01"], strict=False)
        lg = close_all_with_evidence(pw, ["T-01"], "t1", "pre-crash")
        relay(archive, task, "self-check", pw, "workbuddy", "p0", simple_sc_request(pw, pl, lg, "t1"))
        d = draft_for(pl, pw, [("T-01", lg[0])])
        rc_off, off, _ = relay(archive, task, "publish", pw, "workbuddy", "p0", d, receiver="codex")
        assert rc_off == 0, off
        base_task = archive / "projects/demo/handoffs" / task
        cur_before = sha_file(base_task / "CURRENT.json")

        child_code = (
            "import sys, os\n"
            f"sys.path.insert(0, {str(HERE)!r})\n"
            "import relay, state\n"
            "orig = relay.save_revision\n"
            "def crash_save(*a, **kw):\n"
            "    # Simulate process hard-crash right inside staging before snapshot rename / CURRENT write\n"
            "    os._exit(9)\n"
            "relay.save_revision = crash_save\n"
            f"relay.publish(relay.location(relay.archive_root({str(archive)!r}), 'demo', {task!r}),"
            f"              relay.archive_root({str(archive)!r}), 'demo', {task!r}, Path({str(pw)!r}), 'workbuddy', 'p0', 'codex', {json.dumps(d)!r})\n"
        )
        # Need `from pathlib import Path` in child code
        child_code = "from pathlib import Path\n" + child_code
        env_c = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
        env_c.update(ENV)
        # Run child: first publish succeeded already so CURRENT state is OFFERED not ACTIVE -> publish would reject early!
        # Instead test crash during a fresh initial publish on task 'crash-test-2'
        pw2, pl2 = init_project(b, archive, "crash-test-2", ["T-01"], strict=False)
        lg2 = close_all_with_evidence(pw2, ["T-01"], "t1", "pre-crash-2")
        relay(archive, "crash-test-2", "self-check", pw2, "workbuddy", "p0", simple_sc_request(pw2, pl2, lg2, "t1"))
        d2 = draft_for(pl2, pw2, [("T-01", lg2[0])])
        base_task2 = archive / "projects/demo/handoffs" / "crash-test-2"
        cur2_before = sha_file(base_task2 / "CURRENT.json")
        child_code2 = (
            "from pathlib import Path\nimport sys, os\n"
            f"sys.path.insert(0, {str(HERE)!r})\n"
            "import relay\n"
            "def crash_save(*a, **kw):\n"
            "    os._exit(9)\n"
            "relay.save_revision = crash_save\n"
            f"arch = relay.local_root(relay.archive_root({str(archive)!r})[0])\n"
            f"base = relay.location(arch, 'demo', 'crash-test-2')\n"
            f"relay.publish(base, arch, 'demo', 'crash-test-2', Path({str(pw2)!r}), 'workbuddy', 'p0', 'codex', {d2!r})\n"
        )
        pc = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", child_code2], env=env_c, timeout=60)
        cur2_after = sha_file(base_task2 / "CURRENT.json")
        # Immediately run inspect in a new process to prove lock was auto-released and archive not wedged
        rc_ins, ins_b, _ = run_cli("relay.py", "--archive-root", str(archive), "--project", "demo", "--task", "crash-test-2", "inspect", timeout=20)
        check("gate01-hard-process-crash-os_exit9-before-CURRENT-leaves-archive-consistent-and-unlocked",
              pc.returncode == 9 and cur2_before == cur2_after and rc_ins == 0 and cur2_after == "ABSENT",
              f"child_rc={pc.returncode} cur_same={cur2_before == cur2_after} inspect_rc={rc_ins}")

        # 5) Split report across lines + split across findings/report -> rejected
        w_sp = b / "w-sp"
        w_sp.mkdir()
        sp_cases = [
            {"report_text": "审核结论\nHYG-07\nBLOCKER\n- 未\n通过\n"},
            {"findings": [{"id": "HYG-01", "finding": "a", "status": "closed", "severity": "blocker",
                           "root_cause": "r", "resolution_evidence": "ev.txt", "verify_command": "python v.py", "exit_code": 0}],
             "report_text": "隐藏的另一条：HYG-02 待修复\n"},
        ]
        (w_sp / "ev.txt").write_text("resolution ok\n", encoding="utf-8")
        sp_ok = 0
        for sc_req in sp_cases:
            try:
                finding_gate.pre_review_validate(None, w_sp, {"items": {"R-1": "c"}}, sc_req, {"R-1": {"outcome": "pass"}})
            except ValueError:
                sp_ok += 1
        check("gate01-split-report-across-lines-and-across-findings-rejected", sp_ok == 2, f"rejected {sp_ok}/2")


def main() -> int:
    import shutil  # noqa: F401
    test_exact_r10_and_findings_closure()
    test_strict_selfcheck_and_publish_drift()
    test_closure_budget_persistent_and_race()
    test_host_gate_fake100_crash_and_tamper()
    passed, total = sum(CHECKS), len(CHECKS)
    print(f"[{'PASS' if passed == total and total > 0 else 'FAIL'}] test_publish_hard_gates {passed}/{total}", flush=True)
    return 0 if passed == total and total > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
