#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""All-55-rule multi-layer positive & negative coverage test suite (test_rule_coverage).

Every positive_test_id / negative_test_id in templates/rule-register.json (schema 3) and
templates/rule-coverage-manifest.json is an explicit key in TESTS below mapped to a real callable
that executes the gate's declared entry symbol (resolved from entry_script + entry).
No test uses static "return True" stubs: positives assert real PASS behavior on real functions,
negatives assert real rejection (ValueError / REJECT / fail status / raised error).

Runner guarantees:
- Each test runs in its own freshly created temp directory under system temp and restores os.environ
  afterwards so isolated state never leaks across tests.
- Records executed=True, passed, exit_code (0 on pass, 1 on failure), detail and timestamps.
- `--json-out <file>` writes the full results JSON atomically for prepack --release and audit manifests.
- `--self-test` exits 0 only when 100% of registered tests executed and passed.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import importlib
import json
import os
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def _expect_raises(exc_types, fn_call, *args, **kwargs):
    try:
        fn_call(*args, **kwargs)
    except exc_types as exc:
        return f"rejected as expected ({type(exc).__name__}): {str(exc)[:120]}"
    except Exception as exc:
        # Other unexpected exception type is still a failure of the negative test's contract
        raise AssertionError(f"负例抛出了预期外异常类型 {type(exc).__name__}: {exc}") from exc
    raise AssertionError(f"负例未被拒绝（调用 {getattr(fn_call, '__name__', fn_call)} 正常返回）")


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Scenario implementations (each explicitly invokes ctx['fn'] = declared entry symbol)
# ---------------------------------------------------------------------------

def sc_accept_contract(ctx, pol):
    fn = ctx["fn"]
    art = ctx["tmp"] / "art"
    art.mkdir()
    if pol == "pos":
        (art / "结论.md").write_text("- 结论 A [S1]\n- 结论 B [S2]\n\n[S1] https://example.org/a/1\n[S2] https://example.net/b/2\n", encoding="utf-8")
        c = {"task_id": "T", "line": "R", "required": [{"id": "R1", "check": "claims_sourced", "expect": {"file": "结论.md", "min_roots": 2}}]}
        overall, res, summ = fn(c, art)
        assert overall == "PASS", (overall, res)
        return f"run_contract PASS ({summ})"
    else:
        (art / "结论.md").write_text("- 这条结论没有来源标签\n", encoding="utf-8")
        c = {"task_id": "T", "line": "R", "required": [{"id": "R1", "check": "claims_sourced", "expect": {"file": "结论.md", "min_roots": 1}}]}
        overall, res, summ = fn(c, art)
        assert overall == "REJECT", (overall, res)
        return f"unsourced claim REJECT ({summ})"


def sc_accept_claims(ctx, pol):
    fn = ctx["fn"]
    art = ctx["tmp"]
    if pol == "pos":
        (art / "g.md").write_text("- A [S1]\n- B [S2]\n\n[S1] https://example.org/1\n[S2] https://other.net/2\n", encoding="utf-8")
        st, why, _ = fn({"id": "C1", "check": "claims_sourced", "expect": {"file": "g.md", "min_roots": 2}}, art)
        assert st == "PASS", (st, why)
        return f"status={st}"
    else:
        (art / "b.md").write_text("- 无来源断言\n", encoding="utf-8")
        st, why, _ = fn({"id": "C2", "check": "claims_sourced", "expect": {"file": "b.md", "min_roots": 1}}, art)
        assert st == "REJECT", (st, why)
        return f"status={st} reason={why}"


def _make_task_archive(base: Path) -> Path:
    d = base / "task-arch"
    d.mkdir(parents=True, exist_ok=True)
    (d / "task.json").write_text('{"task_id":"t1","status":"done"}\n', encoding="utf-8")
    (d / "交接报告.md").write_text("# 交接报告\n已完成并通过核验。\n", encoding="utf-8")
    files = [{"path": n, "sha256": _sha256(d / n)} for n in ("task.json", "交接报告.md")]
    (d / "MANIFEST.json").write_text(json.dumps({"schema": 1, "files": files}, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [f"{_sha256(d / n)}  {n}" for n in ("task.json", "交接报告.md")]
    lines.append(f"{_sha256(d / 'MANIFEST.json')}  MANIFEST.json")
    (d / "SHA256.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return d


def sc_archive_task(ctx, pol):
    fn = ctx["fn"]
    d = _make_task_archive(ctx["tmp"])
    if pol == "pos":
        st, details = fn(d)
        assert st == "已证", (st, details)
        return f"verdict={st}: {details[0][:60]}"
    else:
        (d / "task.json").write_text('{"task_id":"t1","status":"TAMPERED"}\n', encoding="utf-8")
        st, details = fn(d)
        assert st == "已证伪", (st, details)
        return f"tampered archive verdict={st}"


def _write_p(rows_text: str, required):
    work = ctx_work_dir()
    return work


def sc_pending_queue(ctx, pol):
    from protocol_lib import checklist
    fn = ctx["fn"]
    w = ctx["tmp"] / "work"
    w.mkdir(parents=True)
    (w / "ev.txt").write_text("verified result body\n", encoding="utf-8")
    dig = checklist.evidence(w, "ev.txt")
    if pol == "pos":
        (w / "TASK_FLOW.json").write_text(json.dumps({"task_id": "t", "required": ["T-01"], "criteria": {"T-01": ["判据甲"]}}, ensure_ascii=False), encoding="utf-8")
        (w / "PENDING.md").write_text(
            f"- [x] T-01 事项\n  - 证据：ev.txt\n  - 证据摘要：{dig}\n  - 验收判据：判据甲\n  - 依赖：无\n", encoding="utf-8")
        rows, scope, valid = fn(w)
        assert valid and len(rows) == 1 and rows[0]["verified"] is True, (valid, rows)
        return "queue valid=True verified=True"
    else:
        (w / "TASK_FLOW.json").write_text(json.dumps({"task_id": "t", "required": ["T-01"], "criteria": {"T-01": ["判据甲"]}}, ensure_ascii=False), encoding="utf-8")
        (w / "PENDING.md").write_text(
            f"- [x] T-01 事项一\n  - 证据：ev.txt\n  - 证据摘要：{dig}\n  - 验收判据：判据甲\n  - 依赖：无\n"
            f"- [x] T-01 事项二\n  - 证据：ev.txt\n  - 证据摘要：{dig}\n  - 验收判据：判据甲\n  - 依赖：无\n", encoding="utf-8")
        rows, scope, valid = fn(w)
        assert valid is False, (valid, scope)
        return f"duplicate IDs -> valid={valid} ({scope})"


def sc_pending_progress(ctx, pol):
    fn = ctx["fn"]
    rows = [{"id": f"r{i}", "verified": i < 3} for i in range(5)]
    if pol == "pos":
        v = fn(rows, "scope", True)
        assert v["percent"] == 60, v
        return "3/5 -> 60%"
    else:
        v = fn(rows, "scope", False)
        assert v["percent"] is None, v
        return "valid=False -> percent=None"


def sc_prepack_rules(ctx, pol):
    fn = ctx["fn"]
    if pol == "pos":
        m = fn(ctx["root"])
        assert m["total"] == 55 and m["counts"]["machine"] >= 26, m
        extra = ""
        if ctx["rule_id"] == "M27":
            n = len((ctx["root"] / "SKILL.md").read_text("utf-8").splitlines())
            assert n <= 350, n
            extra = f", SKILL.md lines={n}<=350"
        return f"total={m['total']} machine={m['counts']['machine']}{extra}"
    else:
        st = ctx["tmp"] / "stage"
        (st / "templates").mkdir(parents=True)
        (st / "examples/wb-pilot").mkdir(parents=True)
        reg = json.loads((ctx["root"] / "templates/rule-register.json").read_text("utf-8"))
        reg["rules"][0]["script"] = "does_not_exist_xyz_999.py"
        reg["rules"][0]["mode"] = "machine"
        (st / "templates/rule-register.json").write_text(json.dumps(reg, ensure_ascii=False), encoding="utf-8")
        shutil.copyfile(ctx["root"] / "examples/wb-pilot/试验卡.json", st / "examples/wb-pilot/试验卡.json")
        if ctx["rule_id"] == "M27":
            (st / "SKILL.md").write_text("x\n" * 351, encoding="utf-8")
            assert len((st / "SKILL.md").read_text("utf-8").splitlines()) > 350
        msg = _expect_raises(ValueError, fn, st)
        return msg


def sc_relay_lineage(ctx, pol):
    import relay
    fn = ctx["fn"]
    prev = ctx["tmp"] / "prev"
    work = ctx["tmp"] / "work"
    for d in (prev, work):
        d.mkdir(parents=True)
        (d / "PENDING.md").write_text("- [ ] T-01 事项\n  - 证据：待登记\n  - 验收判据：判据\n  - 依赖：无\n", encoding="utf-8")
        (d / "TASK_FLOW.json").write_text(json.dumps({"task_id": "t", "required": ["T-01"], "checklists": {}}), encoding="utf-8")
    if pol == "pos":
        fn(prev, work, False, None)
        assert relay.feedback_intent("全任务验收通过") == "approve"
        return "identical lineage accepted"
    else:
        (work / "TASK_FLOW.json").write_text(json.dumps({"task_id": "t", "required": [], "checklists": {}}), encoding="utf-8")
        return _expect_raises(ValueError, fn, prev, work, False, None)


def sc_portable_check(ctx, pol):
    fn = ctx["fn"]
    if pol == "pos":
        status, recs = fn(ctx["root"])
        assert status == "PASS" and isinstance(recs, list) and recs, (status, recs[:2])
        return f"portable check PASS ({len(recs)} items)"
    else:
        bad = ctx["tmp"] / "bad"
        bad.mkdir()
        (bad / "SKILL.md").write_text("---\nname: x\ndescription: y\n---\n", encoding="utf-8")
        status, recs = fn(bad)
        assert status == "FAIL", (status, recs[:2])
        return f"missing required files -> {status}"


def sc_build_keep(ctx, pol):
    fn = ctx["fn"]
    if pol == "pos":
        assert fn(ctx["root"] / "SKILL.md", ctx["root"]) is True
        assert fn(ctx["root"] / "scripts" / "accept.py", ctx["root"]) is True
        return "public skill files allowed in package"
    else:
        assert fn(ctx["root"] / "personal" / "profile.md", ctx["root"]) is False
        assert fn(ctx["root"] / "keys" / "id.key", ctx["root"]) is False
        return "personal/ and .key files excluded (keep=False)"


def _make_tg_proj(ctx, open_item=True, missing_required=False):
    root = ctx["tmp"] / "tgproj"
    root.mkdir(parents=True)
    req = ["T-01"] if not missing_required else ["T-01", "T-02"]
    flow = {"schema": 1, "task_id": "tg-1", "mode": "full", "required": req,
            "criteria": {"T-01": ["完成 T-01 并验证"]}, "next": {"T-01": "执行 T-01"},
            "checklists": {}, "blocked": {}, "progress": {}}
    (root / "TASK_FLOW.json").write_text(json.dumps(flow, ensure_ascii=False), encoding="utf-8")
    mark = " " if open_item else "x"
    (root / "PENDING.md").write_text(
        f"- [{mark}] T-01 执行 T-01\n  - 证据：{'待登记' if open_item else 'ev.txt'}\n"
        + ("  - 证据摘要：x\n" if not open_item else "")
        + "  - 验收判据：完成 T-01 并验证\n  - 依赖：无\n", encoding="utf-8")
    if not open_item:
        (root / "ev.txt").write_text("done evidence\n", encoding="utf-8")
    return root


def sc_taskguard_decision(ctx, pol):
    fn = ctx["fn"]
    if pol == "pos":
        root = _make_tg_proj(ctx, open_item=True)
        d = fn(root)
        assert d["decision"] == "CONTINUE", d
        return f"open authorized item -> CONTINUE next_id={d.get('next_id')}"
    else:
        root = _make_tg_proj(ctx, open_item=True, missing_required=True)
        return _expect_raises(ValueError, fn, root)


def sc_hygiene_machine(ctx, pol):
    import session_hygiene as sh
    fn = ctx["fn"]
    tmp = ctx["tmp"]
    sh.save_config(str(tmp / "arch"), str(tmp / "troot"), quota_gib=2.0)
    r = sh.init_session("task-hy", "sess-hy")
    ns = Path(r["temp_dir"])
    if pol == "pos":
        out = fn(ns, "sub/out.bin", b"payload-123", expected_session="sess-hy")
        assert out["ok"] and (ns / "sub" / "out.bin").is_file(), out
        return f"authorized write_temp_file ok ({out['namespace_total_bytes']} bytes <= limit)"
    else:
        marker_sz = os.lstat(str(ns / sh.OWNER_FILE)).st_size
        small_lim = marker_sz + 50
        msg = _expect_raises(sh.QuotaExceededError, fn, ns, "over.bin", b"x" * 200,
                             expected_session="sess-hy", quota_bytes=small_lim)
        assert not (ns / "over.bin").exists()
        # Also verify forged owner is rejected
        forged = Path(sh.load_config()["temp_root"]) / "forged-ns"
        forged.mkdir()
        sh._atomic_json(forged / sh.OWNER_FILE, {"schema": 2, "version": 2, "owner_token": "z" * 32,
                                                "task_id": "t", "session_id": "sess-hy", "generation": "g" * 16,
                                                "created_at": sh._now() - 1e6, "root": str(forged), "mac": "0" * 64})
        assert sh._valid_owner(forged, "sess-hy") is None
        return msg + "; forged owner rejected"


def sc_hygiene_human(ctx, pol):
    import session_hygiene as sh
    fn = ctx["fn"]
    tmp = ctx["tmp"]
    if pol == "pos":
        cfg = fn(str(tmp / "arch"), str(tmp / "troot"), quota_gib=2.0)
        assert Path(cfg["temp_root"]) == tmp / "troot", cfg
        import io as _io

        class _NT:
            def __init__(self):
                self.b = _io.StringIO("")
                self.o = _io.StringIO("")
            def readline(self):
                return self.b.readline()
            def isatty(self):
                return False

        nt = _NT()
        msg = _expect_raises(ValueError, sh.configure_interactive, None, None, None, nt, nt.o)
        return "explicit user roots saved; non-interactive auto-pick refused (" + msg[-60:] + ")"
    else:
        m1 = _expect_raises(ValueError, fn, str(tmp / "Windows"), str(tmp / "tr1"), 1)
        m2 = _expect_raises(ValueError, fn, str(tmp / "arch-ok"), str(tmp / "tr2"), 0.0000001)
        return f"junction/forbidden root rejected & 1-byte quota rejected ({m2[-50:]})"


def sc_hygiene_host(ctx, pol):
    import hygiene_hooks as hh
    fn = ctx["fn"]
    home = ctx["tmp"] / "home"
    qdir = home / ".qwen"
    qdir.mkdir(parents=True)
    item = hh._json_hook_item(ctx["root"] / "scripts" / "session_hygiene.py", "args", host="qwen", event="Stop")
    doc = {"disableAllHooks": True, "hooks": {"Stop": [{"hooks": [item]}]}}
    qp = qdir / "settings.json"
    qp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    specs = [{"host": "qwen", "kind": "qwen-json", "path": qp, "dir_marker": qdir}]
    st = fn(targets_override=specs)
    row = st["targets"][0]
    if pol == "pos":
        for k in ("configured", "enabled", "approved_or_trusted", "loaded", "invoked", "verified", "last_event"):
            assert k in row, k
        assert row["configured"] is True and row["verified"] is False and st["overall_verified_pass"] is False, row
        return f"7 state fields present; verified={row['verified']} overall={row['overall']}"
    else:
        assert row["enabled"] is False and row["overall"] != "PASS" and row["active"] is False, row
        return f"Qwen disableAllHooks=true -> enabled={row['enabled']}, overall={row['overall']} (not PASS)"


def sc_router_thinking(ctx, pol):
    fn = ctx["fn"]
    task = "修复 Python 句柄锁导致删除失败并补充并发测试"
    req = ctx["mod"].required_methods("self_check", task, deliverable="implementation", domain="engineering")
    if pol == "pos":
        applied = [{"id": m["id"], "trigger": f"自检阶段需要核验第{idx+1}类风险信号时触发",
                    "finding": f"实测发现第{idx+1}项具体根因：输入文件第{idx+3}行参数缺失导致子进程返回码为 {2+idx}，影响产物完整性判定",
                    "decision_change": f"据此修改第{idx+1}项校验分支逻辑，并新增独立负例测试用例编号 {10+idx} 与失败退出断言"}
                   for idx, m in enumerate(req)]
        r = fn("self_check", task, {"applied": applied}, domain="engineering", deliverable="implementation")
        assert len(r["applied"]) == len(req), r
        return f"valid thinking accepted ({len(r['applied'])} methods)"
    else:
        bad = {"applied": [{"id": req[0]["id"], "trigger": "前", "finding": "已思考", "decision_change": "符合预期"}]}
        return _expect_raises(ValueError, fn, "self_check", task, bad, domain="engineering", deliverable="implementation")


def sc_pass_test_check(ctx, pol):
    fn = ctx["fn"]
    if pol == "pos":
        good = {"pass_test": {"verify_by": "python scripts/accept.py --root work 复跑验收",
                             "positive": "原始三项求和得到 6 且退出码为 0",
                             "negative": "缺少一项或结果为 7 时返回非零退出码"}}
        r = fn(good, "T-1")
        assert isinstance(r, dict) and r, r
        return "non-boilerplate pass_test accepted"
    else:
        bad = {"pass_test": {"verify_by": "看看", "positive": "符合预期", "negative": "符合预期"}}
        return _expect_raises(ValueError, fn, bad, "T-2")


def sc_expected_check(ctx, pol):
    fn = ctx["fn"]
    if pol == "pos":
        s = fn("输出文件必须包含唯一一行 total=6 且退出码为 0", "x")
        assert "total=6" in s
        return f"expected accepted: {s}"
    else:
        return _expect_raises(ValueError, fn, "符合预期", "x")


def sc_answer_problem(ctx, pol):
    fn = ctx["fn"]
    q = "本轮计算口径与授权范围是什么？"
    if pol == "pos":
        r = fn(q, "需要完成预算表导出并验证合计为120元", "user")
        assert r is None, r
        return "concrete factual answer accepted"
    else:
        r1 = fn(q, "收到", "user")
        r2 = fn(q, "不知道", "user")
        assert r1 and r2 and len(r1) >= 4 and len(r2) >= 4, (r1, r2)
        return f"ACK rejected ({r1}); unknown rejected ({r2})"


def sc_quality_contract(ctx, pol):
    fn = ctx["fn"]
    if pol == "pos":
        r = fn(None)
        assert isinstance(r.get("max_review_rounds"), int) and r["max_review_rounds"] >= 1, r
        return f"default round budget = {r['max_review_rounds']}"
    else:
        return _expect_raises(ValueError, fn, {"max_review_rounds": 0})


def sc_finding_publish_gate(ctx, pol):
    fn = ctx["fn"]
    w = ctx["tmp"] / "work"
    w.mkdir(parents=True)
    if pol == "pos":
        (w / "res.log").write_text("resolution verified exit=0\n", encoding="utf-8")
        plan = {"items": {"T-01": "criterion T-01"}}
        req = {"findings": [{"id": "F-01", "finding": "导出缺少日期字段", "severity": "blocker", "status": "closed",
                            "disposition": "fixed", "root_cause": "字段映射遗漏日期列导致导出文件无日期值",
                            "resolution_evidence": "res.log", "verify_command": "python verify.py --check", "exit_code": 0}],
               "scope_coverage": {"issue_ids": ["T-01"]}}
        out = fn(None, w, plan, req, {"T-01": {"outcome": "pass"}})
        assert out["open_findings_count"] == 0 and out["closed_findings_count"] == 1, out
        return "closed finding with verified resolution evidence accepted"
    else:
        # Exact r10 regression: 21 checks all pass + 5 unplanned open blockers in findings (and via report)
        plan21 = {"items": {f"R-{i}": f"crit {i}" for i in range(21)}}
        checks21 = {k: {"outcome": "pass"} for k in plan21["items"]}
        req5 = {"findings": [{"id": f"HYG-0{i}", "finding": f"第{i}项空间卫生阻断未修复", "severity": "blocker", "status": "open"}
                             for i in range(1, 6)]}
        msg = _expect_raises(ValueError, fn, None, w, plan21, req5, checks21)
        # Also static report text blocker with NO findings must be rejected
        req_rep = {"report_text": "# 审核报告\n\n- HYG-06: BLOCKER 发现未关闭\n\n结论：未通过\n"}
        _expect_raises(ValueError, fn, None, w, plan21, req_rep, checks21)
        return msg + " (also static report HYG-06 blocker rejected)"


def sc_budget_store(ctx, pol):
    import finding_gate as fg  # fallback
    from protocol_lib import finding_gate
    fn = ctx["fn"]
    base = ctx["tmp"] / "task-base"
    base.mkdir()
    if pol == "pos":
        st = fn(base, "closure", "sig-fresh-1",
                {"batch_id": "batch-t1", "batch_round": 3, "closure": None}, {}, [], None)
        assert st["remaining_closure_attempts"] == 3 and st["max_closure_attempts"] == 3, st
        return f"1st closure allowed, remaining from state = {st['remaining_closure_attempts']}"
    else:
        for i in range(3):
            finding_gate.record_closure_review_attempt(base, False, f"sig-failed-{i}", ["HYG-01"])
        st_before = finding_gate.get_budget_state(base)
        assert st_before["closure_attempts"] == 3 and st_before["remaining_closure_attempts"] == 0, st_before
        # Try 4th closure after changing ticket/agent/session/repack signature (new candidate sig)
        msg = _expect_raises(ValueError, fn, base, "closure", "sig-4th-completely-new",
                             {"batch_id": "batch-OTHER-RENAMED", "batch_round": 0,
                              "closure": {"status": "failed", "attempt": 0}}, {}, [], None)
        st_after = finding_gate.get_budget_state(base)
        assert st_after["closure_attempts"] == 3, st_after
        return msg


def sc_role_fit_match(ctx, pol):
    fn = ctx["fn"]
    plan = {"producer": "workbuddy", "reviewer": "codex"}
    if pol == "pos":
        r = fn({"roles": {"producer": {"agent": "workbuddy"}, "reviewer": {"agent": "codex"}}}, plan, None)
        assert "roles" in r and r["roles"], r
        return "matching role assignment normalized"
    else:
        return _expect_raises(ValueError, fn, {"roles": {"producer": {"agent": "dsh"}, "reviewer": {"agent": "codex"}}}, plan, None)


def sc_agents_reg(ctx, pol):
    fn = ctx["fn"]
    if pol == "pos":
        assert fn("workbuddy") == "workbuddy" and len(ctx["mod"].ids()) == 6
        return f"canonical workbuddy + {len(ctx['mod'].ids())} hosts registered"
    else:
        return _expect_raises(ValueError, fn, "no-such-host-zzz-999")


def sc_public_leaks(ctx, pol):
    fn = ctx["fn"]
    if pol == "pos":
        leaks = fn("公开说明：使用相对路径 scripts/accept.py 与占位说明")
        assert leaks == [], leaks
        return "clean public text has no leaks"
    else:
        leaks = fn("配置位于 C:\\Users\\RaidRaptor\\private\\secret.txt")
        assert leaks and "absolute-user-path" in leaks, leaks
        return f"leak categories detected: {leaks}"


def sc_router_entries(ctx, pol):
    fn = ctx["fn"]
    if pol == "pos":
        ent = fn(ctx["root"])
        assert isinstance(ent, dict) and ent, type(ent)
        mismatches = [k for k, v in ent.items() if (ctx["root"] / "templates" / k).is_file()
                      and (ctx["root"] / "templates" / k).read_text("utf-8") != v]
        assert not mismatches, mismatches[:3]
        return f"{len(ent)} generated entry templates match on-disk templates"
    else:
        st = ctx["tmp"] / "stage"
        shutil.copytree(ctx["root"] / "templates", st / "templates")
        pol_file = st / "templates" / "entry-policy.json"
        assert pol_file.is_file()
        pol_file.unlink()
        ok = False
        try:
            fn(st)
        except (OSError, ValueError, KeyError):
            ok = True
        assert ok, "entries() did not fail when entry-policy.json missing"
        return "entries() fails closed when entry-policy.json missing"


def sc_workbench_init(ctx, pol):
    fn = ctx["fn"]
    arch = ctx["tmp"] / "arch"
    if pol == "pos":
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = fn(["--archive-root", str(arch), "init", "--project", "demo1"])
        assert rc == 0 and (arch / "projects" / "demo1" / "handoffs").is_dir(), (rc, buf.getvalue()[:200])
        return "workbench init demo1 exit 0 and project directories created"
    else:
        ok = False
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                rc = fn(["--archive-root", str(arch), "init", "--project", "Bad Name!"])
            if isinstance(rc, int) and rc != 0:
                ok = True
        except SystemExit as exc:
            ok = exc.code not in (0, None)
        except ValueError:
            ok = True
        assert ok, "invalid project name not rejected by workbench init"
        return "invalid project name rejected by workbench init"


def sc_intake_triage(ctx, pol):
    fn = ctx["fn"]
    if pol == "pos":
        k = fn("请运行 python scripts/accept.py 并将退出码与结果写入 reports/out.json")
        assert k == "task", k
        return f"concrete structured task kind={k}"
    else:
        k = fn("帮我看看这个怎么样")
        qs = ctx["mod"].clarify_questions("帮我看看这个怎么样")
        assert k == "triage" and len(qs) >= 1, (k, qs)
        return f"vague input kind={k} with {len(qs)} clarification questions (not executable)"


def sc_workspace_inventory(ctx, pol):
    fn = ctx["fn"]
    t = ctx["tmp"] / "tgt"
    t.mkdir()
    (t / "a.log").write_text("original log content", encoding="utf-8")
    if pol == "pos":
        inv = fn(t)
        assert inv["file_count"] >= 1 and (t / "a.log").read_text("utf-8") == "original log content", inv["file_count"]
        return f"read-only inventory file_count={inv['file_count']} source unchanged"
    else:
        inv = fn(t)
        plan = ctx["mod"].make_plan(inv)
        msg = _expect_raises(ValueError, ctx["mod"].apply_plan, plan, mode="L3",
                             operation_dir=ctx["tmp"] / "ops", authorize=False)
        assert (t / "a.log").exists()
        return msg + "; source a.log still exists"


def sc_checklist_close(ctx, pol):
    from protocol_lib import checklist
    fn = ctx["fn"]
    def mkroot(name):
        r = ctx["tmp"] / name
        r.mkdir(parents=True)
        (r / "TASK_FLOW.json").write_text(json.dumps({"schema": 1, "task_id": "cl-1", "mode": "full",
                                                     "required": ["T-01"], "checklists": {}}), encoding="utf-8")
        (r / "PENDING.md").write_text(
            "- [ ] T-01 事项\n  - 证据：待登记\n  - 验收判据：运行验证脚本退出码为 0\n  - 依赖：无\n", encoding="utf-8")
        (r / "ev.txt").write_text("proof content\n", encoding="utf-8")
        return r
    if pol == "pos":
        r = mkroot("pos")
        out = fn(r, "T-01", "ev.txt")
        assert out.get("closed") == "T-01" and "- [x] T-01" in (r / "PENDING.md").read_text("utf-8"), out
        return "checklist.close with real evidence succeeds and marks [x]"
    else:
        r = mkroot("neg")
        m1 = _expect_raises(ValueError, fn, r, "T-01", "missing-evidence-file.txt")
        assert "- [ ] T-01" in (r / "PENDING.md").read_text("utf-8")
        fn(r, "T-01", "ev.txt")  # close legitimately
        (r / "ev2.txt").write_text("different changed proof\n", encoding="utf-8")
        m2 = _expect_raises(ValueError, fn, r, "T-01", "ev2.txt")
        return m1 + " | already-closed tamper rejected: " + m2[-80:]


def sc_dispatch_conflicts(ctx, pol):
    fn = ctx["fn"]
    if pol == "pos":
        assert fn("src/a.py", "src/b.py") is False
        return "disjoint write sets no conflict -> False"
    else:
        assert fn("src/a.py", "src") is True and fn("src/a/b.py", "src/a") is True
        return "overlapping write set detected -> conflict True (serial required)"


def sc_workbench_progress_gate(ctx, pol):
    fn = ctx["fn"]
    rows = [{"id": "T-01", "verified": True}]
    if pol == "pos":
        v = fn(rows, "scope", True, None, "DONE", "verified", "t1", None, None, open_blocker_ids=[])
        assert v["task_complete"] is True and v["overall_percent"] == 100, v
        return f"done without blockers -> task_complete=True overall={v['overall_percent']}%"
    else:
        v = fn(rows, "scope", True, None, "AWAIT_USER_REVIEW", "verified", "t1", None, None, open_blocker_ids=["HYG-01"])
        assert v["task_complete"] is False and v["overall_percent"] < 100 and v["task_state"] == "待返工/未验收" and v["open_blocker_ids"] == ["HYG-01"], v
        return f"open HYG-01 despite PENDING 100% -> overall={v['overall_percent']}% state={v['task_state']}"


def sc_receiver_cmd(ctx, pol):
    fn = ctx["fn"]
    if pol == "pos":
        out = fn([sys.executable, "-B", "-X", "utf8", "-c", "pass"])
        assert isinstance(out, list) and Path(out[0]).is_absolute(), out
        return f"absolute executable argv approved: {out[0]}"
    else:
        m1 = _expect_raises(ValueError, fn, ["python", "-c", "pass"])
        m2 = _expect_raises(ValueError, fn, [sys.executable, "bad\0arg"])
        return f"relative command rejected & NUL byte arg rejected ({m2[-40:]})"


def sc_host_unknown_gate(ctx, pol):
    fn = ctx["fn"]
    w = ctx["tmp"]
    base_host = {"host": "codex", "configured": True, "enabled": True, "approved_or_trusted": "UNKNOWN",
                 "loaded": "UNKNOWN", "invoked": False, "verified": False, "last_event": None, "overall": "UNVERIFIABLE"}
    if pol == "pos":
        out = fn(w, {"strict_gates": False, "items": {}}, {"host_gate_report": {"hosts": [base_host]}})
        assert out["summary"]["unverifiable"] == 1 and out["all_pass"] is False, out
        return "UNKNOWN host states reported UNVERIFIABLE (not counted PASS)"
    else:
        bad = dict(base_host, verified=True, overall="PASS")
        return _expect_raises(ValueError, fn, w, {"items": {}}, {"host_gate_report": {"hosts": [bad]}})


SCENARIOS = {
    "accept_contract": sc_accept_contract,
    "accept_claims": sc_accept_claims,
    "archive_task": sc_archive_task,
    "pending_queue": sc_pending_queue,
    "pending_progress": sc_pending_progress,
    "prepack_rules": sc_prepack_rules,
    "relay_lineage": sc_relay_lineage,
    "portable_check": sc_portable_check,
    "build_keep": sc_build_keep,
    "taskguard_decision": sc_taskguard_decision,
    "hygiene_machine": sc_hygiene_machine,
    "hygiene_human": sc_hygiene_human,
    "hygiene_host": sc_hygiene_host,
    "router_thinking": sc_router_thinking,
    "pass_test_check": sc_pass_test_check,
    "expected_check": sc_expected_check,
    "answer_problem": sc_answer_problem,
    "quality_contract": sc_quality_contract,
    "finding_publish_gate": sc_finding_publish_gate,
    "budget_store": sc_budget_store,
    "role_fit_match": sc_role_fit_match,
    "agents_reg": sc_agents_reg,
    "public_leaks": sc_public_leaks,
    "router_entries": sc_router_entries,
    "workbench_init": sc_workbench_init,
    "intake_triage": sc_intake_triage,
    "workspace_inventory": sc_workspace_inventory,
    "checklist_close": sc_checklist_close,
    "dispatch_conflicts": sc_dispatch_conflicts,
    "workbench_progress_gate": sc_workbench_progress_gate,
    "receiver_cmd": sc_receiver_cmd,
    "host_unknown_gate": sc_host_unknown_gate,
}


def _resolve_entry(entry_script: str, entry: str):
    mod_name = entry_script.replace("\\", "/").removesuffix(".py").replace("/", ".")
    mod = importlib.import_module(mod_name)
    sym = entry.split("::", 1)[1] if "::" in entry else entry
    fn = getattr(mod, sym, None)
    if not callable(fn):
        raise ValueError(f"声明的入口符号不可调用：{entry_script}::{sym}")
    return mod, fn


def _make_case_runner(rule_id, layer, entry_script, entry_script_symbol, pol, scenario_key):
    scen_fn = SCENARIOS[scenario_key]

    def runner():
        with tempfile.TemporaryDirectory(prefix=f"rc-{pol}-") as td:
            ctx = {
                "root": ROOT, "tmp": Path(td).resolve(), "rule_id": rule_id, "layer": layer,
            }
            mod, fn = _resolve_entry(entry_script, f"scripts/{entry_script}::{entry_script_symbol}")
            ctx["mod"] = mod
            ctx["fn"] = fn
            return scen_fn(ctx, pol)

    return runner


TESTS = {
    "M01-H-POS": _make_case_runner("M01", "human", "accept.py", "check_claims_sourced", "pos", "accept_claims"),
    "M01-H-NEG": _make_case_runner("M01", "human", "accept.py", "check_claims_sourced", "neg", "accept_claims"),
    "M02-H-POS": _make_case_runner("M02", "human", "protocol_lib/quality.py", "answer_problem", "pos", "answer_problem"),
    "M02-H-NEG": _make_case_runner("M02", "human", "protocol_lib/quality.py", "answer_problem", "neg", "answer_problem"),
    "M03-M-POS": _make_case_runner("M03", "machine", "accept.py", "run_contract", "pos", "accept_contract"),
    "M03-M-NEG": _make_case_runner("M03", "machine", "accept.py", "run_contract", "neg", "accept_contract"),
    "M04-M-POS": _make_case_runner("M04", "machine", "check_archive.py", "check_task", "pos", "archive_task"),
    "M04-M-NEG": _make_case_runner("M04", "machine", "check_archive.py", "check_task", "neg", "archive_task"),
    "M05-X-POS": _make_case_runner("M05", "host", "relay_receiver.py", "approved_command", "pos", "receiver_cmd"),
    "M05-X-NEG": _make_case_runner("M05", "host", "relay_receiver.py", "approved_command", "neg", "receiver_cmd"),
    "M06-X-POS": _make_case_runner("M06", "host", "protocol_lib/role_fit.py", "normalize", "pos", "role_fit_match"),
    "M06-X-NEG": _make_case_runner("M06", "host", "protocol_lib/role_fit.py", "normalize", "neg", "role_fit_match"),
    "M07-H-POS": _make_case_runner("M07", "human", "protocol_lib/quality.py", "answer_problem", "pos", "answer_problem"),
    "M07-H-NEG": _make_case_runner("M07", "human", "protocol_lib/quality.py", "answer_problem", "neg", "answer_problem"),
    "M08-H-POS": _make_case_runner("M08", "human", "protocol_lib/checklist.py", "close", "pos", "checklist_close"),
    "M08-H-NEG": _make_case_runner("M08", "human", "protocol_lib/checklist.py", "close", "neg", "checklist_close"),
    "M09-M-POS": _make_case_runner("M09", "machine", "accept.py", "run_contract", "pos", "accept_contract"),
    "M09-M-NEG": _make_case_runner("M09", "machine", "accept.py", "run_contract", "neg", "accept_contract"),
    "M09-H-POS": _make_case_runner("M09", "human", "accept.py", "run_contract", "pos", "accept_contract"),
    "M09-H-NEG": _make_case_runner("M09", "human", "accept.py", "run_contract", "neg", "accept_contract"),
    "M10-M-POS": _make_case_runner("M10", "machine", "check_archive.py", "check_task", "pos", "archive_task"),
    "M10-M-NEG": _make_case_runner("M10", "machine", "check_archive.py", "check_task", "neg", "archive_task"),
    "M11-M-POS": _make_case_runner("M11", "machine", "protocol_lib/workbench_progress.py", "queue", "pos", "pending_queue"),
    "M11-M-NEG": _make_case_runner("M11", "machine", "protocol_lib/workbench_progress.py", "queue", "neg", "pending_queue"),
    "M12-H-POS": _make_case_runner("M12", "human", "protocol_lib/quality.py", "answer_problem", "pos", "answer_problem"),
    "M12-H-NEG": _make_case_runner("M12", "human", "protocol_lib/quality.py", "answer_problem", "neg", "answer_problem"),
    "M13-H-POS": _make_case_runner("M13", "human", "protocol_lib/submit_gates.py", "validate_pass_test", "pos", "pass_test_check"),
    "M13-H-NEG": _make_case_runner("M13", "human", "protocol_lib/submit_gates.py", "validate_pass_test", "neg", "pass_test_check"),
    "M14-H-POS": _make_case_runner("M14", "human", "protocol_lib/quality.py", "answer_problem", "pos", "answer_problem"),
    "M14-H-NEG": _make_case_runner("M14", "human", "protocol_lib/quality.py", "answer_problem", "neg", "answer_problem"),
    "M15-H-POS": _make_case_runner("M15", "human", "protocol_lib/quality.py", "answer_problem", "pos", "answer_problem"),
    "M15-H-NEG": _make_case_runner("M15", "human", "protocol_lib/quality.py", "answer_problem", "neg", "answer_problem"),
    "M16-X-POS": _make_case_runner("M16", "host", "session_hygiene.py", "write_temp_file", "pos", "hygiene_machine"),
    "M16-X-NEG": _make_case_runner("M16", "host", "session_hygiene.py", "write_temp_file", "neg", "hygiene_machine"),
    "M17-X-POS": _make_case_runner("M17", "host", "relay_receiver.py", "approved_command", "pos", "receiver_cmd"),
    "M17-X-NEG": _make_case_runner("M17", "host", "relay_receiver.py", "approved_command", "neg", "receiver_cmd"),
    "M18-X-POS": _make_case_runner("M18", "host", "relay_receiver.py", "approved_command", "pos", "receiver_cmd"),
    "M18-X-NEG": _make_case_runner("M18", "host", "relay_receiver.py", "approved_command", "neg", "receiver_cmd"),
    "M19-M-POS": _make_case_runner("M19", "machine", "accept.py", "run_contract", "pos", "accept_contract"),
    "M19-M-NEG": _make_case_runner("M19", "machine", "accept.py", "run_contract", "neg", "accept_contract"),
    "M20-H-POS": _make_case_runner("M20", "human", "protocol_lib/submit_gates.py", "validate_pass_test", "pos", "pass_test_check"),
    "M20-H-NEG": _make_case_runner("M20", "human", "protocol_lib/submit_gates.py", "validate_pass_test", "neg", "pass_test_check"),
    "M21-M-POS": _make_case_runner("M21", "machine", "protocol_lib/workbench_progress.py", "summarize", "pos", "pending_progress"),
    "M21-M-NEG": _make_case_runner("M21", "machine", "protocol_lib/workbench_progress.py", "summarize", "neg", "pending_progress"),
    "M21-X-POS": _make_case_runner("M21", "host", "protocol_lib/workbench_progress.py", "summarize", "pos", "pending_progress"),
    "M21-X-NEG": _make_case_runner("M21", "host", "protocol_lib/workbench_progress.py", "summarize", "neg", "pending_progress"),
    "M22-M-POS": _make_case_runner("M22", "machine", "prepack_check.py", "rule_metrics", "pos", "prepack_rules"),
    "M22-M-NEG": _make_case_runner("M22", "machine", "prepack_check.py", "rule_metrics", "neg", "prepack_rules"),
    "M23-M-POS": _make_case_runner("M23", "machine", "protocol_lib/workbench_progress.py", "queue", "pos", "pending_queue"),
    "M23-M-NEG": _make_case_runner("M23", "machine", "protocol_lib/workbench_progress.py", "queue", "neg", "pending_queue"),
    "M24-H-POS": _make_case_runner("M24", "human", "check_archive.py", "check_task", "pos", "archive_task"),
    "M24-H-NEG": _make_case_runner("M24", "human", "check_archive.py", "check_task", "neg", "archive_task"),
    "M25-M-POS": _make_case_runner("M25", "machine", "relay.py", "check_pending_lineage", "pos", "relay_lineage"),
    "M25-M-NEG": _make_case_runner("M25", "machine", "relay.py", "check_pending_lineage", "neg", "relay_lineage"),
    "M26-M-POS": _make_case_runner("M26", "machine", "check_portable.py", "check", "pos", "portable_check"),
    "M26-M-NEG": _make_case_runner("M26", "machine", "check_portable.py", "check", "neg", "portable_check"),
    "M27-M-POS": _make_case_runner("M27", "machine", "prepack_check.py", "rule_metrics", "pos", "prepack_rules"),
    "M27-M-NEG": _make_case_runner("M27", "machine", "prepack_check.py", "rule_metrics", "neg", "prepack_rules"),
    "M28-H-POS": _make_case_runner("M28", "human", "protocol_lib/quality.py", "answer_problem", "pos", "answer_problem"),
    "M28-H-NEG": _make_case_runner("M28", "human", "protocol_lib/quality.py", "answer_problem", "neg", "answer_problem"),
    "M29-X-POS": _make_case_runner("M29", "host", "relay.py", "check_pending_lineage", "pos", "relay_lineage"),
    "M29-X-NEG": _make_case_runner("M29", "host", "relay.py", "check_pending_lineage", "neg", "relay_lineage"),
    "M30-M-POS": _make_case_runner("M30", "machine", "build_import.py", "keep", "pos", "build_keep"),
    "M30-M-NEG": _make_case_runner("M30", "machine", "build_import.py", "keep", "neg", "build_keep"),
    "M31-X-POS": _make_case_runner("M31", "host", "relay_receiver.py", "approved_command", "pos", "receiver_cmd"),
    "M31-X-NEG": _make_case_runner("M31", "host", "relay_receiver.py", "approved_command", "neg", "receiver_cmd"),
    "M32-H-POS": _make_case_runner("M32", "human", "protocol_lib/checklist.py", "close", "pos", "checklist_close"),
    "M32-H-NEG": _make_case_runner("M32", "human", "protocol_lib/checklist.py", "close", "neg", "checklist_close"),
    "M33-X-POS": _make_case_runner("M33", "host", "task_guard.py", "decision", "pos", "taskguard_decision"),
    "M33-X-NEG": _make_case_runner("M33", "host", "task_guard.py", "decision", "neg", "taskguard_decision"),
    "M34-X-POS": _make_case_runner("M34", "host", "task_guard.py", "decision", "pos", "taskguard_decision"),
    "M34-X-NEG": _make_case_runner("M34", "host", "task_guard.py", "decision", "neg", "taskguard_decision"),
    "M35-X-POS": _make_case_runner("M35", "host", "task_guard.py", "decision", "pos", "taskguard_decision"),
    "M35-X-NEG": _make_case_runner("M35", "host", "task_guard.py", "decision", "neg", "taskguard_decision"),
    "Rule-36-M-POS": _make_case_runner("Rule-36", "machine", "protocol_lib/checklist.py", "close", "pos", "checklist_close"),
    "Rule-36-M-NEG": _make_case_runner("Rule-36", "machine", "protocol_lib/checklist.py", "close", "neg", "checklist_close"),
    "Rule-37-X-POS": _make_case_runner("Rule-37", "host", "dispatch_guard.py", "conflicts", "pos", "dispatch_conflicts"),
    "Rule-37-X-NEG": _make_case_runner("Rule-37", "host", "dispatch_guard.py", "conflicts", "neg", "dispatch_conflicts"),
    "Rule-38-M-POS": _make_case_runner("Rule-38", "machine", "protocol_lib/quality.py", "round_budget", "pos", "quality_contract"),
    "Rule-38-M-NEG": _make_case_runner("Rule-38", "machine", "protocol_lib/quality.py", "round_budget", "neg", "quality_contract"),
    "Rule-39-M-POS": _make_case_runner("Rule-39", "machine", "protocol_lib/finding_gate.py", "pre_review_validate", "pos", "finding_publish_gate"),
    "Rule-39-M-NEG": _make_case_runner("Rule-39", "machine", "protocol_lib/finding_gate.py", "pre_review_validate", "neg", "finding_publish_gate"),
    "Rule-40-M-POS": _make_case_runner("Rule-40", "machine", "protocol_lib/role_fit.py", "normalize", "pos", "role_fit_match"),
    "Rule-40-M-NEG": _make_case_runner("Rule-40", "machine", "protocol_lib/role_fit.py", "normalize", "neg", "role_fit_match"),
    "Rule-41-X-POS": _make_case_runner("Rule-41", "host", "relay_receiver.py", "approved_command", "pos", "receiver_cmd"),
    "Rule-41-X-NEG": _make_case_runner("Rule-41", "host", "relay_receiver.py", "approved_command", "neg", "receiver_cmd"),
    "Rule-42-M-POS": _make_case_runner("Rule-42", "machine", "protocol_lib/agents.py", "canonical", "pos", "agents_reg"),
    "Rule-42-M-NEG": _make_case_runner("Rule-42", "machine", "protocol_lib/agents.py", "canonical", "neg", "agents_reg"),
    "Rule-43-M-POS": _make_case_runner("Rule-43", "machine", "check_public.py", "text_leaks", "pos", "public_leaks"),
    "Rule-43-M-NEG": _make_case_runner("Rule-43", "machine", "check_public.py", "text_leaks", "neg", "public_leaks"),
    "Rule-44-M-POS": _make_case_runner("Rule-44", "machine", "entry_templates.py", "entries", "pos", "router_entries"),
    "Rule-44-M-NEG": _make_case_runner("Rule-44", "machine", "entry_templates.py", "entries", "neg", "router_entries"),
    "Rule-45-M-POS": _make_case_runner("Rule-45", "machine", "workbench.py", "main", "pos", "workbench_init"),
    "Rule-45-M-NEG": _make_case_runner("Rule-45", "machine", "workbench.py", "main", "neg", "workbench_init"),
    "Rule-46-M-POS": _make_case_runner("Rule-46", "machine", "protocol_lib/intake.py", "kind", "pos", "intake_triage"),
    "Rule-46-M-NEG": _make_case_runner("Rule-46", "machine", "protocol_lib/intake.py", "kind", "neg", "intake_triage"),
    "Rule-47-M-POS": _make_case_runner("Rule-47", "machine", "protocol_lib/workbench_progress.py", "progress_view", "pos", "workbench_progress_gate"),
    "Rule-47-M-NEG": _make_case_runner("Rule-47", "machine", "protocol_lib/workbench_progress.py", "progress_view", "neg", "workbench_progress_gate"),
    "Rule-48-M-POS": _make_case_runner("Rule-48", "machine", "protocol_lib/intake.py", "kind", "pos", "intake_triage"),
    "Rule-48-M-NEG": _make_case_runner("Rule-48", "machine", "protocol_lib/intake.py", "kind", "neg", "intake_triage"),
    "Rule-49-M-POS": _make_case_runner("Rule-49", "machine", "accept.py", "check_claims_sourced", "pos", "accept_claims"),
    "Rule-49-M-NEG": _make_case_runner("Rule-49", "machine", "accept.py", "check_claims_sourced", "neg", "accept_claims"),
    "Rule-49-H-POS": _make_case_runner("Rule-49", "human", "protocol_lib/submit_gates.py", "validate_pass_test", "pos", "pass_test_check"),
    "Rule-49-H-NEG": _make_case_runner("Rule-49", "human", "protocol_lib/submit_gates.py", "validate_pass_test", "neg", "pass_test_check"),
    "Rule-49-X-POS": _make_case_runner("Rule-49", "host", "protocol_lib/finding_gate.py", "validate_host_gate_report", "pos", "host_unknown_gate"),
    "Rule-49-X-NEG": _make_case_runner("Rule-49", "host", "protocol_lib/finding_gate.py", "validate_host_gate_report", "neg", "host_unknown_gate"),
    "Rule-50-M-POS": _make_case_runner("Rule-50", "machine", "workspace_organizer.py", "inventory", "pos", "workspace_inventory"),
    "Rule-50-M-NEG": _make_case_runner("Rule-50", "machine", "workspace_organizer.py", "inventory", "neg", "workspace_inventory"),
    "Rule-50-H-POS": _make_case_runner("Rule-50", "human", "protocol_lib/submit_gates.py", "validate_pass_test", "pos", "pass_test_check"),
    "Rule-50-H-NEG": _make_case_runner("Rule-50", "human", "protocol_lib/submit_gates.py", "validate_pass_test", "neg", "pass_test_check"),
    "Rule-50-X-POS": _make_case_runner("Rule-50", "host", "protocol_lib/finding_gate.py", "validate_host_gate_report", "pos", "host_unknown_gate"),
    "Rule-50-X-NEG": _make_case_runner("Rule-50", "host", "protocol_lib/finding_gate.py", "validate_host_gate_report", "neg", "host_unknown_gate"),
    "Rule-51-M-POS": _make_case_runner("Rule-51", "machine", "entry_templates.py", "entries", "pos", "router_entries"),
    "Rule-51-M-NEG": _make_case_runner("Rule-51", "machine", "entry_templates.py", "entries", "neg", "router_entries"),
    "Rule-51-H-POS": _make_case_runner("Rule-51", "human", "protocol_lib/submit_gates.py", "validate_pass_test", "pos", "pass_test_check"),
    "Rule-51-H-NEG": _make_case_runner("Rule-51", "human", "protocol_lib/submit_gates.py", "validate_pass_test", "neg", "pass_test_check"),
    "Rule-51-X-POS": _make_case_runner("Rule-51", "host", "protocol_lib/finding_gate.py", "validate_host_gate_report", "pos", "host_unknown_gate"),
    "Rule-51-X-NEG": _make_case_runner("Rule-51", "host", "protocol_lib/finding_gate.py", "validate_host_gate_report", "neg", "host_unknown_gate"),
    "Rule-52-M-POS": _make_case_runner("Rule-52", "machine", "session_hygiene.py", "write_temp_file", "pos", "hygiene_machine"),
    "Rule-52-M-NEG": _make_case_runner("Rule-52", "machine", "session_hygiene.py", "write_temp_file", "neg", "hygiene_machine"),
    "Rule-52-H-POS": _make_case_runner("Rule-52", "human", "session_hygiene.py", "save_config", "pos", "hygiene_human"),
    "Rule-52-H-NEG": _make_case_runner("Rule-52", "human", "session_hygiene.py", "save_config", "neg", "hygiene_human"),
    "Rule-52-X-POS": _make_case_runner("Rule-52", "host", "hygiene_hooks.py", "status_report", "pos", "hygiene_host"),
    "Rule-52-X-NEG": _make_case_runner("Rule-52", "host", "hygiene_hooks.py", "status_report", "neg", "hygiene_host"),
    "Rule-53-M-POS": _make_case_runner("Rule-53", "machine", "thinking_router.py", "validate_thinking", "pos", "router_thinking"),
    "Rule-53-M-NEG": _make_case_runner("Rule-53", "machine", "thinking_router.py", "validate_thinking", "neg", "router_thinking"),
    "Rule-53-H-POS": _make_case_runner("Rule-53", "human", "thinking_router.py", "validate_thinking", "pos", "router_thinking"),
    "Rule-53-H-NEG": _make_case_runner("Rule-53", "human", "thinking_router.py", "validate_thinking", "neg", "router_thinking"),
    "Rule-54-M-POS": _make_case_runner("Rule-54", "machine", "protocol_lib/finding_gate.py", "pre_review_validate", "pos", "finding_publish_gate"),
    "Rule-54-M-NEG": _make_case_runner("Rule-54", "machine", "protocol_lib/finding_gate.py", "pre_review_validate", "neg", "finding_publish_gate"),
    "Rule-54-H-POS": _make_case_runner("Rule-54", "human", "protocol_lib/submit_gates.py", "validate_pass_test", "pos", "pass_test_check"),
    "Rule-54-H-NEG": _make_case_runner("Rule-54", "human", "protocol_lib/submit_gates.py", "validate_pass_test", "neg", "pass_test_check"),
    "Rule-55-M-POS": _make_case_runner("Rule-55", "machine", "protocol_lib/submit_gates.py", "validate_pass_test", "pos", "pass_test_check"),
    "Rule-55-M-NEG": _make_case_runner("Rule-55", "machine", "protocol_lib/submit_gates.py", "validate_pass_test", "neg", "pass_test_check"),
    "Rule-55-H-POS": _make_case_runner("Rule-55", "human", "protocol_lib/submit_gates.py", "validate_pass_test", "pos", "pass_test_check"),
    "Rule-55-H-NEG": _make_case_runner("Rule-55", "human", "protocol_lib/submit_gates.py", "validate_pass_test", "neg", "pass_test_check"),
    "Rule-55-X-POS": _make_case_runner("Rule-55", "host", "protocol_lib/finding_gate.py", "validate_host_gate_report", "pos", "host_unknown_gate"),
    "Rule-55-X-NEG": _make_case_runner("Rule-55", "host", "protocol_lib/finding_gate.py", "validate_host_gate_report", "neg", "host_unknown_gate"),
}

def run_all(out_path=None) -> dict:
    results = {}
    for tid in sorted(TESTS.keys()):
        fn = TESTS[tid]
        saved_env = dict(os.environ)
        started = time.strftime("%Y-%m-%dT%H:%M:%S")
        t0 = time.monotonic()
        try:
            detail = fn()
            passed = True
            rc = 0
        except Exception as exc:
            passed = False
            rc = 1
            detail = f"{type(exc).__name__}: {exc}\n" + traceback.format_exc(limit=3)
        finally:
            os.environ.clear()
            os.environ.update(saved_env)
        dt_ms = int((time.monotonic() - t0) * 1000)
        results[tid] = {
            "executed": True, "passed": passed, "exit_code": rc,
            "detail": str(detail)[:600], "started": started, "duration_ms": dt_ms,
        }
        print(f"[{'PASS' if passed else 'FAIL'}] {tid} ({dt_ms}ms)" + ("" if passed else f" -> {str(detail)[:200]}"), flush=True)
    total = len(results)
    passed_n = sum(1 for r in results.values() if r["passed"])
    report = {"schema": 1, "total": total, "passed": passed_n, "failed": total - passed_n,
              "all_pass": passed_n == total and total > 0, "results": results}
    if out_path:
        out_p = Path(out_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_p.with_name(out_p.name + f".tmp-{os.getpid()}")
        tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        os.replace(str(tmp), str(out_p))
    return report


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    out_p = None
    if "--json-out" in args:
        i = args.index("--json-out")
        out_p = args[i + 1]
    report = run_all(out_p)
    print(f"[{'PASS' if report['all_pass'] else 'FAIL'}] test_rule_coverage {report['passed']}/{report['total']}", flush=True)
    return 0 if report["all_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
