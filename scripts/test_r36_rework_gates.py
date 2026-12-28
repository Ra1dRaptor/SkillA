#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R36 round-2 review hardening regression: R1-02, R1-03, R2-02..04, R3-01, R4-03, R4-05, R5-01.

All cases run in isolated temp directories with PYTHONPATH stripped; no Codex audit files needed.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
ENV = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
ENV.update({"PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})

import thinking_router  # noqa: E402
from protocol_lib import checklist, quality  # noqa: E402
from test_gate_fixtures import make_thinking  # noqa: E402

CHECKS = []


def check(name, ok, detail=""):
    CHECKS.append(bool(ok))
    print("[PASS]" if ok else "[FAIL]", name, str(detail)[:220], flush=True)


def run_cli(script, *args, cwd=None, env=None, timeout=120):
    p = subprocess.run([sys.executable, "-B", "-X", "utf8", str(SCRIPTS / script), *[str(a) for a in args]],
                       cwd=str(cwd or SCRIPTS.parent), env=env or ENV, capture_output=True, text=True,
                       encoding="utf-8", timeout=timeout)
    try:
        body = json.loads(p.stdout)
    except ValueError:
        body = {"raw": p.stdout, "err": p.stderr}
    return p.returncode, body, p.stdout, p.stderr


def make_th(stage, text=""):
    return make_thinking(stage, text)


def test_r1():
    import hook_install as hi

    def read(p):
        return json.loads(p.read_text("utf-8-sig"))

    def write(p, v):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(v, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    with tempfile.TemporaryDirectory(prefix="r36-r1-") as td:
        root = Path(td)
        sdir = SCRIPTS
        # R1-03 four lifecycle shapes
        outcomes = {}
        for mode in ("fresh-uninstall", "fresh-rebind-uninstall", "restore-null-after-edit", "rebind-after-edit"):
            settings = root / mode / "settings.json"
            if mode == "restore-null-after-edit":
                write(settings, {"theme": "first", "hooks": None})
            elif mode == "rebind-after-edit":
                write(settings, {"theme": "first", "hooks": {"Notification": []}})
            hi.install(settings, sdir)
            if mode in ("restore-null-after-edit", "rebind-after-edit"):
                cur = read(settings)
                cur["theme"] = "user addition"
                write(settings, cur)
            if "rebind" in mode:
                hi.install(settings, root / "updated-scripts")
            hi.uninstall(settings)
            outcomes[mode] = (settings.is_file(), read(settings) if settings.is_file() else None)
        f_ok = outcomes["fresh-uninstall"][0] is False
        fr_ok = outcomes["fresh-rebind-uninstall"][0] is False
        rn = outcomes["restore-null-after-edit"][1] or {}
        rn_ok = rn.get("theme") == "user addition" and "hooks" in rn and rn["hooks"] is None
        rb = outcomes["rebind-after-edit"][1] or {}
        rb_hooks = rb.get("hooks") or {}
        rb_erp = [h for g in rb_hooks.values() if isinstance(g, list) for gr in g if isinstance(gr, dict)
                  for h in (gr.get("hooks") or []) if isinstance(h, dict) and hi._is_ours(h)]
        rb_ok = rb.get("theme") == "user addition" and rb_hooks.get("Notification") == [] and not rb_erp
        check("R1-03-fresh-uninstall-removes-created-file", f_ok, outcomes["fresh-uninstall"][0])
        check("R1-03-fresh-rebind-uninstall-no-residual", fr_ok, outcomes["fresh-rebind-uninstall"][0])
        check("R1-03-null-hooks-restored-after-edit", rn_ok, rn)
        check("R1-03-rebind-after-edit-keeps-user-theme-and-notif-empty", rb_ok, rb)

        # CLI edit -> rebind -> uninstall -> check
        fx = root / "cli-rebind"
        fx.mkdir()
        repl = fx / "different-skill" / "scripts"
        repl.mkdir(parents=True)
        (repl / "hooks.py").write_text("# fixture\n", encoding="utf-8")
        st = fx / "settings.json"
        write(st, {"theme": "first", "hooks": {"Notification": []}})
        cli_base = ["--settings", str(st)]
        run_cli("hook_install.py", *cli_base, "--install", "--scripts-dir", str(sdir), cwd=fx)
        d = read(st)
        d["theme"] = "user edited preference"
        write(st, d)
        run_cli("hook_install.py", *cli_base, "--install", "--scripts-dir", str(repl), cwd=fx)
        rc_u, _, _, _ = run_cli("hook_install.py", *cli_base, "--uninstall", cwd=fx)
        rc_chk, _, _, _ = run_cli("hook_install.py", *cli_base, "--check", "--scripts-dir", str(sdir), cwd=fx)
        final_st = read(st)
        erp_left = [h for g in (final_st.get("hooks") or {}).values() if isinstance(g, list)
                    for gr in g if isinstance(gr, dict) for h in (gr.get("hooks") or [])
                    if isinstance(h, dict) and hi._is_ours(h)]
        check("R1-03-cli-edit-rebind-uninstall-check-clean",
              rc_u == 0 and not erp_left and final_st.get("theme") == "user edited preference" and rc_chk != 0,
              (rc_u, rc_chk, len(erp_left)))

        # R1-02 interleaved app save between first and second target write (install and uninstall)
        tx_ok = []
        for mode in ("install", "uninstall"):
            a, b = root / f"tx-{mode}" / "a" / "settings.json", root / f"tx-{mode}" / "b" / "settings.json"
            write(a, {"theme": "old", "hooks": {"Notification": []}})
            write(b, {"theme": "old", "hooks": {"Notification": []}})
            if mode == "uninstall":
                hi.install(a, sdir)
                hi.install(b, sdir)
            saved = []
            real_w = hi._write_atomic

            def write_with_app_save(target, payload):
                if Path(target) == a and not saved:
                    real_w(target, payload)
                    pending = read(b)
                    pending["theme"] = "user saved a new theme"
                    write(b, pending)
                    saved.append(True)
                    return
                real_w(target, payload)

            with patch.object(hi, "default_settings_paths", return_value=[a, b]), \
                 patch.object(hi, "default_settings_path", return_value=a), \
                 patch.object(hi, "_write_atomic", side_effect=write_with_app_save):
                getattr(hi, mode)(scripts_dir=sdir)
            tx_ok.append(bool(saved and read(b).get("theme") == "user saved a new theme"))
        check("R1-02-interleaved-app-save-preserves-theme-on-both-install-uninstall", all(tx_ok), tx_ok)


def _relay(archive, task, action, work, agent, session, req=None, ticket=None, receiver=None):
    args = ["--archive-root", str(archive), "--project", "demo", "--task", task, action,
            "--agent", agent, "--session", session, "--workspace", str(work)]
    if ticket:
        args += ["--parent-ticket" if action == "publish" else "--ticket", str(ticket)]
    if action == "publish" and receiver:
        args += ["--to", receiver]
    Path(work).mkdir(parents=True, exist_ok=True)
    if req is not None:
        rf = Path(work).parent / f"req-{action}-{hashlib.sha256(json.dumps(req, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:10]}.json"
        rf.write_text(json.dumps(req, ensure_ascii=False), encoding="utf-8")
        args += ["--request", str(rf)]
    return run_cli("relay.py", *args, cwd=work)


def _init_proj(base, archive, task, content, criterion):
    work = base / task
    work.mkdir(parents=True, exist_ok=True)
    (work / "PENDING.md").write_text(f"- [ ] E-01 对账输出\n  - 验收判据：{criterion}\n  - 依赖：无\n  - 证据：\n", encoding="utf-8", newline="\n")
    (work / "out.txt").write_text(content, encoding="utf-8", newline="\n")
    assert run_cli("task_guard.py", "--root", work, "--init", task, "--session-id", "p0", cwd=work)[0] == 0
    return work


def _close_item(work, ident, ev):
    return run_cli("task_guard.py", "--root", work, "--close-item", ident, "--evidence", ev, cwd=work)[0] == 0


def _draft(goal, ev, extra=None):
    d = {"goal": goal, "scope": "隔离验证", "stage": "修复复验完成", "next": "独立复算全部判据",
         "files": ["out.txt"], "changes": [], "decisions": [], "attempts": [],
         "completed": [{"item": "E-01", "evidence": ev}], "open": []}
    if extra:
        d.update(extra)
    return d


def _fenced(s):
    return "已完成。\n\n```text\n" + s.rstrip() + "\n```"


def test_r2():
    with tempfile.TemporaryDirectory(prefix="r36-r2-") as td:
        base = Path(td)
        archive = base / "archive"
        assert run_cli("workbench.py", "--archive-root", archive, "init", "--project", "demo")[0] == 0

        def make_offer(tag, session):
            w = base / f"w-{tag}"
            w.mkdir(parents=True)
            (w / "result.txt").write_text("A=2 B=3 total=5\n", encoding="utf-8")
            (w / "PENDING.md").write_text("- [ ] E-01 核对\n  - 验收判据：总数为5\n  - 依赖：无\n  - 证据：\n", encoding="utf-8")
            assert run_cli("task_guard.py", "--root", w, "--init", "t-" + tag, "--session-id", session, cwd=w)[0] == 0
            hc_th = make_th("handoff", "核对台账并交接")
            draft = _draft("核对台账并交接", "result.txt", {
                "files": ["result.txt"],
                "completed": [{"item": "核对原始台账合计为五项", "evidence": "result.txt"}],
            })
            draft["handoff_check"] = {
                "verified": [{"item": "核对原始台账合计为五项", "evidence": "result.txt"}],
                "criteria_for_receiver": ["读取 result.txt 核对合计五项与原件一致"], "thinking": hc_th,
            }
            pr = _relay(archive, "t-" + tag, "publish", w, "workbuddy", session, draft, receiver="codex")
            assert pr[0] == 0 and pr[1].get("state") == "OFFERED", pr[3] or pr[1]
            return {"work": w, "prompt": pr[1]["handoff_delivery"]["prompt"],
                    "ticket": pr[1]["ticket"], "session": session, "base_task": archive / "projects/demo/handoffs" / ("t-" + tag)}

        # R2-02 midline pseudo fence vs independent fence via hooks.py CLI and precheck
        off1 = make_offer("midline", "sess-mid")
        cwd1 = off1["work"] / "sub"
        cwd1.mkdir()

        def call_stop(off, cwd, text=None, rows=None, active=False):
            ev = {"hook_event_name": "Stop", "session_id": off["session"], "cwd": str(cwd),
                  "stop_hook_active": active, "stop_reason": "completed"}
            if text is not None:
                ev["last_assistant_message"] = text
            else:
                jl = cwd / f"tr-{len(list(cwd.glob('tr-*.jsonl')))}.jsonl"
                jl.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
                ev["transcript_path"] = str(jl)
            rc, body, out, err = run_cli("hooks.py", "--hook", "--erp-hook", "--hook-host", "ide", cwd=cwd, timeout=60) if False else (None, None, None, None)
            p = subprocess.run([sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "hooks.py"), "--hook", "--erp-hook", "--hook-host", "ide"],
                               input=json.dumps(ev, ensure_ascii=False), cwd=str(cwd), env=ENV,
                               capture_output=True, text=True, encoding="utf-8", timeout=60)
            body = json.loads(p.stdout.strip().splitlines()[-1])
            return p.returncode, body

        blk_mid = off1["prompt"]
        rc_mid, b_mid = call_stop(off1, cwd1, text="下面是复制提示 ```text\n" + blk_mid.rstrip() + "\n```")
        reply_f = cwd1 / "reply.txt"
        reply_f.write_text("下面是复制提示 ```text\n" + blk_mid.rstrip() + "\n```", encoding="utf-8")
        rc_pre_bad, _, _, _ = run_cli("task_guard.py", "--root", off1["work"], "--check-handoff-reply", reply_f, cwd=cwd1)
        rc_ex, b_ex = call_stop(off1, cwd1, text=_fenced(blk_mid))
        reply_f.write_text(_fenced(blk_mid), encoding="utf-8")
        rc_pre_ok, _, _, _ = run_cli("task_guard.py", "--root", off1["work"], "--check-handoff-reply", reply_f, cwd=cwd1)
        rec_files = list((off1["base_task"] / "handoff-receipts").glob("*.json"))
        rec_last = json.loads(rec_files[0].read_text("utf-8")) if rec_files else {}
        check("R2-02-midline-pseudo-fence-blocked-and-precheck-rc1",
              rc_mid == 2 and b_mid.get("continue") is False and rc_pre_bad == 1, (rc_mid, rc_pre_bad))
        check("R2-02-exact-fenced-allowed-and-receipt-delivered",
              rc_ex == 0 and b_ex.get("continue") is not False and rc_pre_ok == 0 and rec_last.get("delivered") is True,
              (rc_ex, rc_pre_ok, rec_last.get("delivered")))

        # R2-03 transcript final vs pre-tool draft
        off2 = make_offer("turn-final", "sess-turn")
        cwd2 = off2["work"] / "sub"
        cwd2.mkdir()
        user = {"type": "message", "role": "user", "id": "u1", "content": "请附提示"}
        tool = {"type": "message", "role": "tool", "id": "t1", "content": "工具回报"}
        a_pre = {"type": "message", "role": "assistant", "id": "a1",
                 "content": [{"type": "output_text", "text": "中途草稿。\n```text\n" + off2["prompt"] + "\n```"}]}
        a_fin_bad = {"type": "message", "role": "assistant", "id": "a2",
                     "content": [{"type": "output_text", "text": "最终回复漏块。"}]}
        a_fin_good = {"type": "message", "role": "assistant", "id": "a3",
                      "content": [{"type": "output_text", "text": "已完成。\n\n```text\n" + off2["prompt"] + "\n```"}]}
        rc_t1, _ = call_stop(off2, cwd2, rows=[user, a_pre, tool, a_fin_bad])
        off3 = make_offer("turn-good", "sess-turn-g")
        cwd3 = off3["work"] / "sub"
        cwd3.mkdir()
        rc_t2, _ = call_stop(off3, cwd3, rows=[user, a_pre, tool, {**a_fin_good, "content": [{"type": "output_text", "text": "已完成。\n\n```text\n" + off3["prompt"] + "\n```"}]}])
        rec_t3 = list((off3["base_task"] / "handoff-receipts").glob("*.json"))
        r_t3 = json.loads(rec_t3[0].read_text("utf-8")) if rec_t3 else {}
        check("R2-03-pre-tool-draft-blocked-and-final-with-block-allowed",
              rc_t1 == 2 and rc_t2 == 0 and r_t3.get("delivered") is True, (rc_t1, rc_t2, r_t3.get("delivered")))

        # R2-04 all state dirs blocked + unread transcript + host reentry bounded release + recovery
        off4 = make_offer("no-store", "sess-ns")
        cwd4 = off4["work"] / "sub"
        cwd4.mkdir()
        rec_dir = off4["base_task"] / "handoff-receipts"
        # remove any receipts dir created by offer, occupy with file
        if rec_dir.is_dir():
            shutil.rmtree(rec_dir)
        rec_dir.write_text("occupied", encoding="utf-8")
        st_dir = base / "st-occupied"
        st_dir.write_text("occupied", encoding="utf-8")
        env4 = dict(ENV)
        temp_dir = base / "temp4"
        temp_dir.mkdir()
        (temp_dir / "erp-hook-fallback-state").write_text("occupied", encoding="utf-8")
        env4.update({"ERP_HOOK_STATE_DIR": str(st_dir), "TEMP": str(temp_dir), "TMP": str(temp_dir)})
        rows_u = [{"type": "message", "role": "user", "id": "ul", "content": "请附提示"}]

        def stop_env4(active):
            ev = {"hook_event_name": "Stop", "session_id": "sess-ns", "cwd": str(cwd4),
                  "stop_hook_active": active, "stop_reason": "completed"}
            jl = cwd4 / ("u-" + str(active) + "-" + str(len(list(cwd4.glob('u-*.jsonl')))) + ".jsonl")
            jl.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows_u), encoding="utf-8")
            ev["transcript_path"] = str(jl)
            p = subprocess.run([sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "hooks.py"), "--hook", "--erp-hook", "--hook-host", "ide"],
                               input=json.dumps(ev, ensure_ascii=False), cwd=str(cwd4), env=env4,
                               capture_output=True, text=True, encoding="utf-8", timeout=60)
            body = json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else {}
            return p.returncode, body

        r1_, b1_ = stop_env4(False)
        r2_, b2_ = stop_env4(True)
        r3_, b3_ = stop_env4(True)
        check("R2-04-all-storage-unwritable-bounded-release-on-reentry",
              r1_ == 2 and b1_.get("continue") is False and r2_ == 0 and b2_.get("continue") is not False
              and r3_ == 0 and b3_.get("continue") is not False, (r1_, r2_, r3_))

        # Recover storage and send complete fenced prompt -> delivered True recorded
        rec_dir.unlink()
        rec_dir.mkdir()
        st_dir.unlink()
        st_dir.mkdir()
        (temp_dir / "erp-hook-fallback-state").unlink()
        r4_, b4_ = stop_env4_with_prompt(env4, off4, cwd4)
        recs4 = list(rec_dir.glob("*.json"))
        r_rec4 = json.loads(recs4[0].read_text("utf-8")) if recs4 else {}
        check("R2-04-after-storage-recovery-valid-prompt-records-delivered",
              r4_ == 0 and r_rec4.get("delivered") is True, (r4_, r_rec4.get("delivered")))


def stop_env4_with_prompt(env4, off4, cwd4):
    ev = {"hook_event_name": "Stop", "session_id": "sess-ns", "cwd": str(cwd4),
          "stop_hook_active": True, "stop_reason": "completed", "last_assistant_message": _fenced(off4["prompt"])}
    p = subprocess.run([sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "hooks.py"), "--hook", "--erp-hook", "--hook-host", "ide"],
                       input=json.dumps(ev, ensure_ascii=False), cwd=str(cwd4), env=env4,
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    return p.returncode, json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else {}


def _manual_ha(work, tag=""):
    rows = [
        ("boundary", "检查下标越界输入是否安全", "读取原始文件首尾两行核对下标", "三行输入求和得 6 无越界"),
        ("failure_recovery", "缺失文件是否给出明确错误", "主动读取不存在文件记录报错文本", "返回可定位缺失路径报错"),
        ("state_concurrency", "重复读取是否改变文件摘要", "连续两次读取文件比对SHA摘要", "两次文件字节哈希完全一致"),
        ("compat_caller", "输出字段命名是否保持兼容", "解析输出文本核对键名与数值类型", "键名仍为 total 数值为 6"),
    ]
    probes = []
    for i, (cat, hyp, meth, obs) in enumerate(rows):
        fn = f"man-{tag}-{i}.log"
        (work / fn).write_text(obs + "\n", encoding="utf-8", newline="\n")
        probes.append({"category": cat, "hypothesis": hyp, "method": meth, "observed": obs, "evidence": fn, "outcome": "clean"})
    return {"no_unresolved_defects": True, "probes": probes, "adversarial_objections": [
        {"objection": "合计可能重复计入某一行数值", "disposition": "refuted", "reason": "逐行读取原件核对唯一后相加确认未重复", "evidence": probes[0]["evidence"]},
        {"objection": "字段命名变化可能破坏下游读取", "disposition": "refuted", "reason": "实际输出键名与下游约定字段保持一致", "evidence": probes[3]["evidence"]},
    ]}


def test_r3_r4_r5():
    with tempfile.TemporaryDirectory(prefix="r36-r345-") as td:
        base = Path(td)
        archive = base / "archive"
        assert run_cli("workbench.py", "--archive-root", archive, "init", "--project", "demo")[0] == 0

        # R3-01 thinking evidence binding + change-after-self-check rejection on publish
        task = "r3-ev"
        work = _init_proj(base, archive, task, "total=6\n", "合计为6")
        (work / "original.txt").write_text("1\n2\n3\n", encoding="utf-8")
        plan = _relay(archive, task, "prepare", work, "workbuddy", "p0",
                      {"goal": "交付合计6", "producer": "workbuddy", "reviewer": "codex", "items": ["E-01"], "artifacts": ["out.txt"]})[1]["plan"]
        assert _close_item(work, "E-01", "out.txt")

        def sc_req(ev_ref=None):
            th = make_th("self_check", quality._task_text(plan, {}))
            th["applied"][0]["evidence"] = ev_ref or "original.txt#L1"
            th["applied"][0]["finding"] = "核对 original.txt 第 1 行取值 1 与清单合计 total=6 的明细来源一致"
            return {"checks": [{"id": "E-01", "observed": "核对 total=6", "evidence": "out.txt"}],
                    "thinking": th, "hidden_audit": _manual_ha(work, "a")}

        rc_ok, body_ok, _, err_ok = _relay(archive, task, "self-check", work, "workbuddy", "p0", sc_req())
        saved_th = (body_ok.get("thinking") or {}).get("applied", [{}])[0] if rc_ok == 0 else {}
        rc_miss, body_miss, _, _ = _relay(archive, task, "self-check", work, "workbuddy", "p0",
                                          sc_req("nonexistent-evidence.log#L1"))
        check("R3-01-valid-evidence-bound-and-missing-evidence-rejected",
              rc_ok == 0 and saved_th.get("evidence") == "original.txt#L1" and bool(saved_th.get("evidence_sha256"))
              and rc_miss == 1, (rc_ok, rc_miss, saved_th.get("evidence")))

        # Publish after changing the referenced evidence file must be refused
        assert _relay(archive, task, "self-check", work, "workbuddy", "p0", sc_req())[0] == 0
        (work / "original.txt").write_text("9\n9\n9\n", encoding="utf-8")
        rc_pub_tamper, body_pt, _, _ = _relay(archive, task, "publish", work, "workbuddy", "p0",
                                              _draft(plan["goal"], "out.txt"), ticket=None, receiver="codex")
        check("R3-01-tampered-thinking-evidence-blocks-publish", rc_pub_tamper == 1 and not body_pt.get("ticket"), (rc_pub_tamper, body_pt.get("state")))

        # R4-03 line-ending variants rejected, distinct lines accepted, wrong probe_run_ids type rejected
        task2 = "r4-dedup"
        work2 = _init_proj(base, archive, task2, "total=6\n", "合计为6")
        plan2 = _relay(archive, task2, "prepare", work2, "workbuddy", "p0",
                       {"goal": "交付合计6", "producer": "workbuddy", "reviewer": "codex", "items": ["E-01"], "artifacts": ["out.txt"]})[1]["plan"]
        assert _close_item(work2, "E-01", "out.txt")
        ha_v = _manual_ha(work2, "v")
        same = "同一句话观测：总数为 6 行一致。".encode("utf-8")
        for i, ending in enumerate((b"\n", b"\r\n", b"\n\n", b"\r\n\r\n")):
            (work2 / f"obs-{i}.log").write_bytes(same + ending)
            ha_v["probes"][i]["evidence"] = f"obs-{i}.log"
        rc_var, _, _, _ = _relay(archive, task2, "self-check", work2, "workbuddy", "p0",
                                 {"checks": [{"id": "E-01", "observed": "ok", "evidence": "out.txt"}],
                                  "thinking": make_th("self_check", quality._task_text(plan2, {})), "hidden_audit": ha_v})
        bad_type_ha = _manual_ha(work2, "bt")
        bad_type_ha["probe_run_ids"] = "single-run-str"
        rc_bt, _, _, _ = _relay(archive, task2, "self-check", work2, "workbuddy", "p0",
                                {"checks": [{"id": "E-01", "observed": "ok", "evidence": "out.txt"}],
                                 "thinking": make_th("self_check", quality._task_text(plan2, {})), "hidden_audit": bad_type_ha})
        check("R4-03-line-ending-variants-rejected-and-string-run-list-type-rejected", rc_var == 1 and rc_bt == 1, (rc_var, rc_bt))

        # R4-05 non-contract publish evidence relationship
        for idx, (proof_content, expected_rc) in enumerate((
            ("生产复算：原始三项 1、2、3 得到总数 6。\n", 0),
            ("会议室 A 当天不可预约，已找到第二个会议室。\n", 1),
            ("独立复核记录：参照 criterion.log 对三项 1+2+3 复算，总数 6 一致。\n", 0),
        )):
            t = f"r45-{idx}"
            w = base / f"w-{t}"
            w.mkdir(parents=True)
            (w / "out.txt").write_text("total=6\n", encoding="utf-8")
            (w / "criterion.log").write_text("生产复算：原始三项 1、2、3 得到总数 6。\n", encoding="utf-8")
            (w / "alt.log").write_text(proof_content, encoding="utf-8")
            (w / "PENDING.md").write_text("- [ ] E-01 合计\n  - 验收判据：合计为6\n  - 依赖：无\n  - 证据：\n", encoding="utf-8")
            assert run_cli("task_guard.py", "--root", w, "--init", t, "--session-id", "s" + str(idx), cwd=w)[0] == 0
            d = _draft("交付合计6", "criterion.log", {
                "goal": "交付合计6", "files": ["out.txt"],
                "completed": [{"item": "E-01", "evidence": "criterion.log"}],
            })
            d["handoff_check"] = {
                "verified": [{"item": "E-01", "evidence": "alt.log" if idx != 0 else "criterion.log"}],
                "criteria_for_receiver": ["读取 out.txt 核对 total 等于 6 与原件一致"],
                "thinking": make_th("handoff", "交接合计核对"),
            }
            rc_p, body_p, _, _ = _relay(archive, t, "publish", w, "workbuddy", "s" + str(idx), d, receiver="codex")
            check(f"R4-05-evidence-relationship-case-{idx}-expect-rc{expected_rc}",
                  (rc_p == 0 and body_p.get("state") == "OFFERED") if expected_rc == 0 else (rc_p == 1 and not body_p.get("ticket")),
                  (rc_p, body_p.get("state")))

        # R5-01 narrative section condition + receipts (self-check & publish)
        for does_match in (False, True):
            t = "r5-sign-" + ("yes" if does_match else "no")
            arch2 = base / ("arch-" + ("pos" if does_match else "neg"))
            assert run_cli("workbench.py", "--archive-root", arch2, "init", "--project", "demo")[0] == 0
            w0 = _init_proj(base / ("b-" + t), arch2, t, "total=100\ndate=2026/12/25\n", "核对金额日期和签收段")
            (w0 / "initial.log").write_text("初版斜杠日期。\n", encoding="utf-8")
            prep = _relay(arch2, t, "prepare", w0, "workbuddy", "p0",
                          {"goal": "交付合计日期与签收说明", "producer": "workbuddy", "reviewer": "codex", "items": ["E-01"], "artifacts": ["out.txt"]})
            assert prep[0] == 0, prep[1]
            pl = prep[1]["plan"]
            assert _close_item(w0, "E-01", "initial.log")
            sc0 = {"checks": [{"id": "E-01", "observed": "初版", "evidence": "initial.log"}],
                   "thinking": make_th("self_check", quality._task_text(pl, {})), "hidden_audit": _manual_ha(w0, "i")}
            assert _relay(arch2, t, "self-check", w0, "workbuddy", "p0", sc0)[0] == 0
            off = _relay(arch2, t, "publish", w0, "workbuddy", "p0", _draft(pl["goal"], "initial.log"), receiver="codex")
            assert off[0] == 0 and off[1].get("state") == "OFFERED", off[1]
            cl = _relay(arch2, t, "claim", base / ("rev-" + t), "codex", "r0", ticket=off[1]["ticket"])
            rw = Path(cl[1]["continuation_workspace"])
            (rw / "r-fail.log").write_text("独立实测斜杠日期不符。\n冻结失败记录。\n", encoding="utf-8")
            narrative = "核对报告结尾是否包含明确的「对账签收」小节。缺少对账签收小节时保留待验并拒绝送审。"
            always = "直接读取 out.txt，date 必须精确等于 2026-12-25，外观使用斜杠时拒绝再次送审。"
            rreq = {
                "checks": [{"id": "E-01", "sub_issue": "amt-date", "kind": "defect", "outcome": "fail",
                            "observed": "独立实测斜杠日期不符。", "expected": "total=105 且 date=2026-12-25 横杠格式", "next": "修正后独立复验",
                            "object": "out.txt", "entry": "读取 out.txt", "evidence": "r-fail.log#L1",
                            "pass_test": {"verify_by": "读取 out.txt 核对金额与日期字段值", "positive": "total=105 且 date=2026-12-25 横杠",
                                          "negative": "total 非 105 或 date 为斜杠格式或对账签收小节缺失时拒绝"}}],
                "thinking": make_th("review", quality._task_text(pl, cand_q(arch2, t))), "scope_freeze_ack": True,
                "resubmit_conditions": [always, narrative],
            }
            rev = _relay(arch2, t, "review", rw, "codex", "r0", rreq, ticket=off[1]["ticket"])
            assert rev[0] == 0 and rev[1].get("state") == "OFFERED", rev[1]
            contract = rev[1]["quality"]["repair_contract"]
            cl2 = _relay(arch2, t, "claim", base / ("p1-" + t), "workbuddy", "p1", ticket=rev[1]["ticket"])
            p1 = Path(cl2[1]["continuation_workspace"])
            (p1 / "pnew.log").write_text("返工副本重新清点待办。\n", encoding="utf-8")
            assert _close_item(p1, "E-01", "pnew.log")
            (p1 / "out.txt").write_text("total=105\ndate=2026-12-25\n" + ("\n对账签收\n核对人已按原件复算。\n" if does_match else ""), encoding="utf-8")
            (p1 / "recheck.log").write_text("核对当前 total=105、date=2026-12-25，对账签收节" + ("存在。\n" if does_match else "缺失。\n"), encoding="utf-8")
            rid_issue = contract["issues"][0]["repair_id"]
            sc1 = {"checks": [{"id": "E-01", "observed": "复验完成", "evidence": "recheck.log"}],
                   "thinking": make_th("self_check", quality._task_text(pl, cand_q(arch2, t))),
                   "hidden_audit": _manual_ha(p1, "f"),
                   "repairs": [{"id": "E-01", "item": "E-01", "repair_id": rid_issue,
                                "change": "修正金额日期并复验签收小节", "evidence": "recheck.log"}]}
            rc_s1, b_s1, _, _ = _relay(arch2, t, "self-check", p1, "workbuddy", "p1", sc1, ticket=rev[1]["ticket"])
            pub1 = _relay(arch2, t, "publish", p1, "workbuddy", "p1", _draft(pl["goal"], "recheck.log"), ticket=rev[1]["ticket"], receiver="codex")
            has_receipts = isinstance(b_s1.get("condition_receipts"), dict) and len(b_s1.get("condition_receipts")) > 0 if rc_s1 == 0 else False
            expected_rc = 0 if does_match else 1
            check(f"R5-01-narrative-section-match-{does_match}-expect-both-rc{expected_rc}",
                  rc_s1 == expected_rc and pub1[0] == expected_rc and (has_receipts if does_match else True),
                  (rc_s1, pub1[0], str(b_s1.get("reason"))[:120]))


def cand_q(archive, task):
    bt = archive / "projects/demo/handoffs" / task
    cur = json.loads((bt / "CURRENT.json").read_text("utf-8"))
    cp = json.loads((bt / cur["snapshot"] / "checkpoint.json").read_text("utf-8"))
    return cp.get("quality") or {}


def self_test():
    CHECKS.clear()
    test_r1()
    test_r2()
    test_r3_r4_r5()
    passed = sum(1 for x in CHECKS if x)
    total = len(CHECKS)
    print(f"R36-rework-gates {passed}/{total}", flush=True)
    if passed != total:
        print(f"FAILED: {total - passed} check(s) failed", flush=True)
        return 1
    print(f"[PASS] R36 round-2 nine-finding hardening gates {passed}/{total}", flush=True)
    return 0


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
