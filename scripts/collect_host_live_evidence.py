#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Collect host-live evidence for GATE-03 / HYG-13 using OFFICIAL Codex native trust flow.

Hard rules enforced by this collector (no fake trust, no bypass, no sidecar spoofing, no plaintext secrets):
1. NEVER passes --dangerously-bypass-hook-trust to codex.exe. Hook execution happens ONLY after official
   `config/batchWrite` trust writes native `config.toml` `[hooks.state."<key>"].trusted_hash` and `hooks/list`
   RPC reports `trustStatus == "trusted"`.
2. Test sidecars (`hook-trust.json` etc.) are ONLY created transiently as negative controls to prove
   `status_report` IGNORES them, then removed immediately.
3. Isolated `config.toml` never contains plaintext API tokens or auth headers: real provider credentials are
   read into memory from `~/.codex/config.toml` at runtime and injected into child process env via official
   `env_key` / `env_http_headers` variable names only.
4. Every verified=True row carries `evidence_source` (original on-disk journal, executed script, candidate ZIP
   and rollout transcript + immutable rollout copy) so self-check, publish and inspect independently re-read
   and re-verify them against the CURRENT candidate artifact.

Usage:
  python -B -X utf8 scripts/collect_host_live_evidence.py --source-root <engineering-research-protocol> \
      --candidate-zip <candidate.zip> --output-dir <evidence_dir>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import hygiene_hooks as hh  # noqa: E402
import session_hygiene as sh  # noqa: E402
from protocol_lib import finding_gate  # noqa: E402


def sha_file(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def space_free_python() -> str:
    la = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Local")
    wb_root = Path(la).resolve().parent.parent / ".workbuddy" / "binaries" / "python"
    cands = [Path(sys.executable)]
    if wb_root.is_dir():
        cands.extend(sorted(wb_root.glob("versions/*/python.exe"), reverse=True))
    for c in cands:
        cs = str(c)
        if os.path.isfile(cs) and " " not in cs and "WindowsApps" not in cs:
            return cs.replace("\\", "/")
    return str(sys.executable).replace("\\", "/")


def secret_free_codex_env(ch: Path, state_d: Path, temp_root: Path, archive_root: Path, extra_env: dict | None = None) -> dict:
    real_cfg_p = Path.home() / ".codex" / "config.toml"
    real_cfg = tomllib.loads(real_cfg_p.read_text("utf-8")) if real_cfg_p.is_file() else {}
    mp = ((real_cfg.get("model_providers") or {}).get("custom") or {})
    model = str(real_cfg.get("model") or "gpt-6.2-sol")
    base_url = str(mp.get("base_url") or "https://api.openai.com/v1")
    wire_api = str(mp.get("wire_api") or "responses")
    ch.mkdir(parents=True, exist_ok=True)
    temp_root.mkdir(parents=True, exist_ok=True)
    archive_root.mkdir(parents=True, exist_ok=True)

    env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
    env["CODEX_HOME"] = str(ch.resolve())
    env["ERP_HYGIENE_STATE_DIR"] = str(state_d.resolve())
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
    env["RUST_LOG"] = "error"

    bearer_line = ""
    hdr_lines = ""
    if mp.get("experimental_bearer_token"):
        env["ERP_CX_T_BEARER"] = str(mp["experimental_bearer_token"])
        bearer_line = 'env_key = "ERP_CX_T_BEARER"\n'
    hh_map = mp.get("http_headers") or {}
    if isinstance(hh_map, dict) and hh_map.get("x-openai-actor-authorization"):
        env["ERP_CX_T_ACTOR"] = str(hh_map["x-openai-actor-authorization"])
        hdr_lines = 'env_http_headers = { "x-openai-actor-authorization" = "ERP_CX_T_ACTOR" }\n'
    conf_txt = (
        f'model_provider = "custom"\nmodel = "{model}"\nweb_search = "disabled"\n'
        f'sandbox_mode = "danger-full-access"\napproval_policy = "never"\nmodel_reasoning_effort = "low"\n\n'
        f'[features]\nhooks = true\n\n'
        f'[model_providers.custom]\nname = "isolated-native-trust"\nbase_url = "{base_url}"\nwire_api = "{wire_api}"\n'
        f'requires_openai_auth = false\n{bearer_line}{hdr_lines}'
    )
    (ch / "config.toml").write_text(conf_txt, encoding="utf-8")
    hyg_cfg = {
        "schema": 2, "configured": True, "temp_root": str(temp_root), "archive_root": str(archive_root),
        "sweep_stale_hours": 24, "lease_ttl_seconds": 86400, "temp_quota_bytes": 2 * 1024 ** 3,
    }
    cfg_p = ch / "erp-hygiene-config.json"
    cfg_p.write_text(json.dumps(hyg_cfg, indent=2), encoding="utf-8")
    env["ERP_HYGIENE_CONFIG"] = str(cfg_p)
    if extra_env:
        env.update(extra_env)
    return env


def write_codex_hooks(ch: Path, script_py: Path) -> Path:
    py_fwd = space_free_python()
    sp_fwd = str(script_py).replace("\\", "/")
    cmd = f"{py_fwd} -B -X utf8 {sp_fwd} --hook --erp-hygiene-hook --host codex"
    doc = {
        "hooks": {
            "SessionStart": [{"hooks": [{"type": "command", "command": cmd, "timeout": 15}]}],
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": cmd, "timeout": 15}]}],
            "Stop": [{"hooks": [{"type": "command", "command": cmd, "timeout": 15}]}],
            "SessionEnd": [{"hooks": [{"type": "command", "command": cmd, "timeout": 3}]}],
        }
    }
    hj = ch / "hooks.json"
    hj.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return hj


def build_evidence_source(row: dict, candidate_zip_path: Path, out_dir: Path) -> dict:
    """Assemble evidence_source from a real status_report row + on-disk originals (immutable copies for audit)."""
    le = row.get("last_event") or {}
    out_dir.mkdir(parents=True, exist_ok=True)
    src_cfg_file = Path(row.get("path") or "hooks.json")
    hh_mod_dir = src_cfg_file.resolve().parent
    hooks_json = str(Path(row.get("path")).resolve()) if row.get("path") else None
    config_file = str(hh_mod_dir / "config.toml") if row["host"] == "codex" else str(hh_mod_dir / "settings.json")
    state_dir_env = os.environ.get("ERP_HYGIENE_STATE_DIR")
    journal_p = (Path(state_dir_env) if state_dir_env else (Path.home() / ".workbuddy" / "protocol-state" / "hygiene")) / "hook-invocations.json"

    script_py = None
    hj_p = Path(hooks_json) if hooks_json else None
    if hj_p and hj_p.is_file():
        hj_doc = json.loads(hj_p.read_text("utf-8"))
        for _ev, groups in (hj_doc.get("hooks") or {}).items():
            for g in (groups or []):
                for h in (g.get("hooks") or []):
                    m = re.search(r"([A-Za-z]:[\\/][^\s\"']*session_hygiene\.py)", str(h.get("command") or ""))
                    if m:
                        script_py = str(Path(m.group(1)))
                        break
            if script_py:
                break

    es = {
        "journal_path": str(journal_p),
        "script_path": script_py,
        "candidate_zip_path": str(Path(candidate_zip_path).resolve()),
        "candidate_sha256": sha_file(candidate_zip_path),
        "config_toml_path": config_file,
    }
    tsid = row.get("trial_session_id") or (le.get("session_id") if isinstance(le, dict) else None)
    if tsid:
        es["trial_session_id"] = str(tsid)
    if hooks_json:
        es["hooks_json_path"] = hooks_json
    tp = le.get("transcript_path")
    if isinstance(tp, str) and tp.strip() and Path(tp).is_file():
        es["rollout_transcript_path"] = str(Path(tp).resolve())
        h_name = str(row["host"])
        seq_n = len(list(out_dir.glob(f"rollout-{h_name}-*.jsonl")))
        copy_name = f"rollout-{h_name}-{str(le.get('session_id'))[:16]}-{seq_n}.jsonl"
        copy_p = out_dir / copy_name
        shutil.copyfile(tp, copy_p)
        es["rollout_copy_path"] = str(copy_p.resolve())
        es["rollout_transcript_sha256"] = sha_file(copy_p)
    return es


def make_zip_plan_artifacts(work: Path, plan: dict, tag: str, zip_path: Path) -> tuple[dict, list, str]:
    """Build strict self-check request whose single plan artifact (out.txt) contains exact candidate ZIP bytes."""
    import test_publish_hard_gates as thg
    from check_pending import parse_items as _pi
    from protocol_lib import checklist as _cl
    p_pend = Path(work) / "PENDING.md"
    txt = p_pend.read_text("utf-8")
    done_ids = [r["id"] for r in _pi(txt) if r.get("done") and r["id"] in plan["items"]]
    if done_ids:
        p_pend.write_text(_cl.reopen_items(txt, done_ids), encoding="utf-8", newline="\n")
    shutil.copyfile(zip_path, Path(work) / "out.txt")
    cand_sha = sha_file(work / "out.txt")
    checks, run_receipts = [], []
    for iid in plan["items"]:
        log_rel = f"logs/{tag}-{iid}.log"
        log_p = work / log_rel
        log_p.parent.mkdir(parents=True, exist_ok=True)
        log_p.write_text(
            f"RUN LOG for {iid} tag={tag}\nargv: python verify.py --item {iid}\n"
            f"candidate_sha256: {cand_sha}\nexit_code: 0\nstdout: positive=verified negative=rejected (exit=1)\n",
            encoding="utf-8", newline="\n",
        )
        log_sha = sha_file(log_p)
        checks.append({"id": iid, "observed": f"{tag} verified {iid} positive=verified negative=rejected exit=0", "evidence": log_rel})
        run_receipts.append({
            "item": iid, "argv": ["python", "verify.py", "--item", iid], "exit_code": 0, "negative_exit_code": 1,
            "expected": f"{iid} 实测正向通过且命令退出码为 0",
            "negative": f"{iid} 负例破坏输入退出非零 exit=1 已拒绝",
            "log_path": log_rel, "log_sha256": log_sha, "candidate_sha256": cand_sha,
        })
        rc_ci, body_ci, err_ci = thg.run_cli("task_guard.py", "--root", str(work), "--close-item", iid, "--evidence", log_rel)
        assert rc_ci == 0, f"close-item {iid} failed: {body_ci} {err_ci}"
    hg_unv = {"hosts": [{"host": "codex", "configured": True, "enabled": True, "approved_or_trusted": False,
                         "loaded": False, "invoked": False, "verified": False, "last_event": None, "overall": "UNVERIFIABLE"}]}
    req = {"checks": checks, "run_receipts": run_receipts, "host_gate_report": hg_unv}
    req = thg.gate_fix.augment_self_check(req, work=work, plan_text=str(plan.get("goal") or ""))
    return req, checks, cand_sha


def bind_row_to_project(row: dict, work_dir: Path, tag: str) -> dict:
    r = dict(row)
    es = dict(r.get("evidence_source") or {})
    es["candidate_zip_path"] = str((work_dir / "out.txt").resolve())
    es["candidate_sha256"] = sha_file(work_dir / "out.txt")
    if r.get("verified") is True and isinstance(r.get("last_event"), dict):
        tsid = r.get("trial_session_id") or r["last_event"].get("session_id")
        r["trial_session_id"] = tsid
        es["trial_session_id"] = tsid
    elif r.get("trial_session_id"):
        es["trial_session_id"] = r["trial_session_id"]
    if es.get("rollout_transcript_path"):
        src_copy = Path(es.get("rollout_copy_path") or es["rollout_transcript_path"])
        if src_copy.is_file():
            dst_copy = work_dir / f"rollout-copy-{tag}.jsonl"
            if not dst_copy.is_file():
                shutil.copyfile(src_copy, dst_copy)
            es["rollout_copy_path"] = str(dst_copy.resolve())
            es["rollout_transcript_sha256"] = sha_file(dst_copy)
    r["evidence_source"] = es
    return r


def build_negative_row(case_name: str, live_row: dict, work_dir: Path, zip_path: Path, tag: str) -> tuple[dict, dict]:
    """Return (negative_host_row, extra_rep_level_fields) explicitly tailored per attack class."""
    base = bind_row_to_project(live_row, work_dir, tag)
    le = dict(base["last_event"])
    es = dict(base["evidence_source"])
    extra: dict = {}
    if case_name == "loaded_UNKNOWN_other_true":
        return dict(base, loaded="UNKNOWN"), extra
    if case_name == "wrong_session_binding":
        extra["expected_session_id"] = "sess-DOES-NOT-MATCH-ORIGINAL-0000"
        return base, extra
    if case_name == "old_config_binding":
        extra["expected_config_sha256"] = "f" * 64
        return base, extra
    if case_name == "adapter_selftest_last_event":
        return dict(base, last_event=dict(le, trigger_class="adapter_selftest")), extra
    if case_name == "untrusted_fixture_last_event":
        return dict(base, last_event={"event": "fixture"}), extra
    if case_name == "test_sidecar_journal_not_original":
        # Journal path points to a non-journal file (e.g. config.toml) -> not parseable as hook-invocations journal
        es["journal_path"] = es["config_toml_path"]
        return dict(base, evidence_source=es), extra
    if case_name == "wrong_candidate_sha_binding":
        # Build a DIFFERENT valid candidate ZIP containing the same script (only ZIP comment differs) -> SHA differs from current artifact
        other_zip = work_dir / f"old-candidate-{tag}.zip"
        with zipfile.ZipFile(str(zip_path)) as zin, zipfile.ZipFile(str(other_zip), "w") as zout:
            for info in zin.infolist():
                zout.writestr(info, zin.read(info.filename))
            zout.comment = b"stale-candidate-repack"
        es["candidate_zip_path"] = str(other_zip.resolve())
        es["candidate_sha256"] = sha_file(other_zip)
        return dict(base, evidence_source=es), extra
    if case_name == "missing_evidence_source":
        r = {k: v for k, v in base.items() if k != "evidence_source"}
        return r, extra
    raise ValueError(f"unknown negative case {case_name}")


def run_gate03_isolated_flows(src_root: Path, zip_path: Path, out_dir: Path, live_row: dict, unverifiable_row: dict) -> dict:
    scr_dir = src_root / "scripts"
    if str(scr_dir) not in sys.path:
        sys.path.insert(0, str(scr_dir))
    import test_publish_hard_gates as thg

    base_root = Path(tempfile.mkdtemp(prefix="erp-gate03-native-flows-"))
    saved_env = {k: os.environ.get(k) for k in ("ERP_HYGIENE_STATE_DIR", "ERP_HYGIENE_CONFIG")}
    os.environ["ERP_HYGIENE_STATE_DIR"] = str(base_root / "hyg-state")
    os.environ["ERP_HYGIENE_CONFIG"] = str(base_root / "hyg-cfg.json")
    zip_sha = sha_file(zip_path)
    try:
        archive = base_root / "archive"
        thg._INITIALIZED_ARCHIVES.clear()

        # 1) Positive A: native-trust live PASS row bound to trial_session_id -> self-check + publish -> inspect & workbench sync
        live_tsid = live_row.get("trial_session_id") or (live_row.get("last_event") or {}).get("session_id")
        w1, pl1 = thg.init_project(base_root, archive, "g03-native-live", ["GATE-03"], strict=True)
        req1, _, _ = make_zip_plan_artifacts(w1, pl1, "gp1", zip_path)
        req1["host_gate_report"] = {"hosts": [bind_row_to_project(live_row, w1, "p1")], "trial_session_id": live_tsid}
        rc_sc1, b_sc1, e_sc1 = thg.relay(archive, "g03-native-live", "self-check", w1, "workbuddy", "p0", req1)
        d1 = thg.draft_for(pl1, w1, [(k, f"logs/gp1-{k}.log") for k in pl1["items"]])
        rc_pub1, pub1, e_pub1 = thg.relay(archive, "g03-native-live", "publish", w1, "workbuddy", "p0", d1, receiver="codex") if rc_sc1 == 0 else (-1, {}, "self-check failed")
        _, insp1_body, _ = thg.run_cli("relay.py", "--archive-root", str(archive), "--project", "demo", "--task", "g03-native-live", "inspect") if rc_pub1 == 0 else (-1, {}, "")
        hh_insp1 = ((insp1_body.get("quality_status") or {}).get("host_hooks") or {}) if isinstance(insp1_body, dict) else {}
        from protocol_lib import workbench_progress
        wb_model1 = workbench_progress.progress_view([], {}, False, None, "OFFERED", "reviewing", pub1.get("ticket"), None, None,
                                                     open_blocker_ids=[], host_hooks=hh_insp1) if rc_pub1 == 0 else {}
        wb_hh1 = (wb_model1 or {}).get("host_hooks") or {}
        pos_live_pass = bool(
            rc_sc1 == 0 and rc_pub1 == 0 and pub1.get("state") == "OFFERED"
            and any(h.get("host") == "codex" and h.get("overall") == "PASS" and h.get("verified") is True for h in (hh_insp1.get("hosts") or []))
            and any(h.get("host") == "codex" and h.get("overall") == "PASS" and h.get("verified") is True for h in (wb_hh1.get("hosts") or []))
            and hh_insp1.get("trial_session_id") == live_tsid
            and any(h.get("trial_session_id") == live_tsid for h in (hh_insp1.get("hosts") or []))
            and hh_insp1.get("summary", {}).get("pass") == 1
        )

        # 2) Positive B: mixed honest split (codex PASS + workbuddy UNVERIFIABLE) bound to same current trial envelope
        w2, pl2 = thg.init_project(base_root, archive, "g03-native-mixed", ["GATE-03"], strict=True)
        req2, _, _ = make_zip_plan_artifacts(w2, pl2, "gm1", zip_path)
        row_w2 = dict(unverifiable_row, host="workbuddy", overall="UNVERIFIABLE", verified=False, trial_session_id=live_tsid)
        req2["host_gate_report"] = {"hosts": [bind_row_to_project(live_row, w2, "p2"), row_w2], "trial_session_id": live_tsid}
        rc_sc2, b_sc2, e_sc2 = thg.relay(archive, "g03-native-mixed", "self-check", w2, "workbuddy", "p0", req2)
        d2 = thg.draft_for(pl2, w2, [(k, f"logs/gm1-{k}.log") for k in pl2["items"]])
        rc_pub2, pub2, e_pub2 = thg.relay(archive, "g03-native-mixed", "publish", w2, "workbuddy", "p0", d2, receiver="codex") if rc_sc2 == 0 else (-1, {}, "self-check failed")
        _, insp2_body, _ = thg.run_cli("relay.py", "--archive-root", str(archive), "--project", "demo", "--task", "g03-native-mixed", "inspect") if rc_pub2 == 0 else (-1, {}, "")
        hh_insp2 = ((insp2_body.get("quality_status") or {}).get("host_hooks") or {}) if isinstance(insp2_body, dict) else {}
        mixed_pass = bool(
            rc_sc2 == 0 and rc_pub2 == 0 and hh_insp2.get("all_pass") is False and hh_insp2.get("summary", {}).get("pass") == 1
            and any(h.get("host") == "codex" and h.get("overall") == "PASS" for h in (hh_insp2.get("hosts") or []))
            and any(h.get("host") == "workbuddy" and h.get("overall") == "UNVERIFIABLE" for h in (hh_insp2.get("hosts") or []))
        )

        # 3) Negatives at self-check & publish gates: 8 untrusted/mismatch classes rejected cleanly, zero writes
        neg_names = [
            "loaded_UNKNOWN_other_true", "wrong_session_binding", "old_config_binding",
            "adapter_selftest_last_event", "untrusted_fixture_last_event",
            "test_sidecar_journal_not_original", "wrong_candidate_sha_binding", "missing_evidence_source",
        ]
        neg_results = []
        for idx, name in enumerate(neg_names):
            t_sc = f"g03n-sc-{idx}"
            wn, pln = thg.init_project(base_root, archive, t_sc, ["GATE-03"], strict=True)
            rn, _, _ = make_zip_plan_artifacts(wn, pln, f"n{idx}", zip_path)
            fr_sc, extra_sc = build_negative_row(name, live_row, wn, zip_path, f"sc{idx}")
            rn["host_gate_report"] = {"hosts": [fr_sc], **extra_sc}
            qbase = archive / "projects" / "demo" / "handoffs" / t_sc
            rc_neg_sc, b_neg_sc, e_neg_sc = thg.relay(archive, t_sc, "self-check", wn, "workbuddy", "p0", rn)
            qual_after_sc = json.loads((qbase / "QUALITY.json").read_text("utf-8"))
            msg_sc = json.dumps(b_neg_sc, ensure_ascii=False) + str(e_neg_sc)
            sc_refused_clean = bool(rc_neg_sc != 0 and "GATE-03" in msg_sc
                                    and "self_check" not in qual_after_sc and not (qbase / "CURRENT.json").is_file())

            # Publish gate: first establish a legitimate self-check, then tamper stored host_gate to fake row and publish
            t_pb = f"g03n-pb-{idx}"
            wp, plp = thg.init_project(base_root, archive, t_pb, ["GATE-03"], strict=True)
            rp, _, _ = make_zip_plan_artifacts(wp, plp, f"p{idx}", zip_path)
            rp["host_gate_report"] = {"hosts": [dict(row_w2)], "trial_session_id": live_tsid}
            rc_ok_sc, _okb, e_okb = thg.relay(archive, t_pb, "self-check", wp, "workbuddy", "p0", rp)
            qbase_pb = archive / "projects" / "demo" / "handoffs" / t_pb
            qual_doc = json.loads((qbase_pb / "QUALITY.json").read_text("utf-8"))
            fr_pb, extra_pb = build_negative_row(name, live_row, wp, zip_path, f"pb{idx}")
            stored_fake = {"hosts": [fr_pb], "summary": {"pass": 1}, "all_pass": True}
            stored_fake.update(extra_pb)
            qual_doc["self_check"]["host_gate"] = stored_fake
            (qbase_pb / "QUALITY.json").write_text(json.dumps(qual_doc, ensure_ascii=False, indent=2), encoding="utf-8")
            dp = thg.draft_for(plp, wp, [(k, f"logs/p{idx}-{k}.log") for k in plp["items"]])
            rc_neg_pub, b_neg_pub, e_neg_pub = thg.relay(archive, t_pb, "publish", wp, "workbuddy", "p0", dp, receiver="codex")
            cur_exists_after_pub = (qbase_pb / "CURRENT.json").is_file()
            snap_count_after_pub = len(list((qbase_pb / "snapshots").glob("r*"))) if (qbase_pb / "snapshots").is_dir() else 0
            msg_pub = json.dumps(b_neg_pub, ensure_ascii=False) + str(e_neg_pub)
            pub_refused_clean = bool(
                rc_ok_sc == 0 and rc_neg_pub != 0 and "GATE-03" in msg_pub
                and not cur_exists_after_pub and snap_count_after_pub == 0
            )
            neg_results.append({
                "case": name,
                "self_check_refused_and_no_write": sc_refused_clean,
                "self_check_exit": rc_neg_sc, "self_check_reason": msg_sc[:450],
                "publish_refused_and_current_untouched": pub_refused_clean,
                "publish_exit": rc_neg_pub, "publish_reason": msg_pub[:450],
                "snapshots_created_on_refused_publish": snap_count_after_pub,
            })

        all_neg_pass = all(r["self_check_refused_and_no_write"] and r["publish_refused_and_current_untouched"] for r in neg_results)

        # 4) Additional current-trial-envelope & UNVERIFIABLE-tristate negatives at BOTH self-check and publish gates
        def _extra_fake_bundle(case_key, wdir, tag):
            """Return (bad_row, bad_top_extra) for stored/report forgery tests."""
            br = bind_row_to_project(live_row, wdir, tag)
            if case_key == "verified_true_missing_trial_session_id":
                r = {k: v for k, v in br.items() if k != "trial_session_id"}
                es = {k: v for k, v in (r.get("evidence_source") or {}).items() if k != "trial_session_id"}
                r["evidence_source"] = es
                return r, {"trial_session_id": None}
            if case_key == "history_session_A_event_bound_to_trial_session_B":
                fake_sid = "trial-session-B-selected-but-never-triggered"
                r = dict(br, trial_session_id=fake_sid)
                r["evidence_source"] = dict(r.get("evidence_source") or {}, trial_session_id=fake_sid)
                return r, {}
            if case_key == "row_and_top_trial_session_id_conflict":
                return dict(br, trial_session_id="row-trial-id-X"), {"trial_session_id": "top-trial-id-Y"}
            if case_key == "configured_untrusted_overall_FAIL_label":
                return ({"host": "codex", "configured": True, "enabled": True, "approved_or_trusted": False,
                         "loaded": "UNKNOWN", "invoked": False, "verified": False, "last_event": None, "overall": "FAIL"}, {})
            if case_key == "untrusted_report_with_FAIL_only_claiming_UNVERIFIABLE":  # contradictory verified True + UNVERIFIABLE
                return dict(br, verified=True, overall="UNVERIFIABLE"), {}
            raise ValueError(case_key)

        extra_names = [
            "verified_true_missing_trial_session_id",
            "history_session_A_event_bound_to_trial_session_B",
            "row_and_top_trial_session_id_conflict",
            "configured_untrusted_overall_FAIL_label",
            "untrusted_report_with_FAIL_only_claiming_UNVERIFIABLE",
        ]
        extra_neg_results = []
        for j, ename in enumerate(extra_names):
            ts_t = f"g03x-sc-{j}"
            wxt, plxt = thg.init_project(base_root, archive, ts_t, ["GATE-03"], strict=True)
            rxt, _, _ = make_zip_plan_artifacts(wxt, plxt, f"x{j}", zip_path)
            fr_x, ex_top = _extra_fake_bundle(ename, wxt, f"xsc{j}")
            rep_obj = {"hosts": [fr_x]}
            for k, v in ex_top.items():
                if v is not None:
                    rep_obj[k] = v
            rxt["host_gate_report"] = rep_obj
            qbase_x = archive / "projects" / "demo" / "handoffs" / ts_t
            rc_xsc, b_xsc, e_xsc = thg.relay(archive, ts_t, "self-check", wxt, "workbuddy", "p0", rxt)
            q_after_xsc = json.loads((qbase_x / "QUALITY.json").read_text("utf-8"))
            msg_xsc = json.dumps(b_xsc, ensure_ascii=False) + str(e_xsc)
            x_sc_ok = bool(rc_xsc != 0 and "GATE-03" in msg_xsc
                           and "self_check" not in q_after_xsc and not (qbase_x / "CURRENT.json").is_file())

            tp_t = f"g03x-pb-{j}"
            wxp, plxp = thg.init_project(base_root, archive, tp_t, ["GATE-03"], strict=True)
            rxp, _, _ = make_zip_plan_artifacts(wxp, plxp, f"xp{j}", zip_path)
            rxp["host_gate_report"] = {"hosts": [dict(row_w2)], "trial_session_id": live_tsid}
            rc_xok, _bxok, ex_ok_err = thg.relay(archive, tp_t, "self-check", wxp, "workbuddy", "p0", rxp)
            qb_xp = archive / "projects" / "demo" / "handoffs" / tp_t
            qd_xp = json.loads((qb_xp / "QUALITY.json").read_text("utf-8"))
            fr_xp, _ = _extra_fake_bundle(ename, wxp, f"xp{j}")
            stored_x = {"hosts": [fr_xp], "summary": {"pass": 1}, "all_pass": True}
            if fr_xp.get("trial_session_id"):
                stored_x["trial_session_id"] = fr_xp["trial_session_id"]
            if ename == "row_and_top_trial_session_id_conflict":
                stored_x["trial_session_id"] = "top-trial-id-Y"
            qd_xp["self_check"]["host_gate"] = stored_x
            (qb_xp / "QUALITY.json").write_text(json.dumps(qd_xp, ensure_ascii=False, indent=2), encoding="utf-8")
            dp_x = thg.draft_for(plxp, wxp, [(k, f"logs/xp{j}-{k}.log") for k in plxp["items"]])
            rc_xpub, b_xpub, e_xpub = thg.relay(archive, tp_t, "publish", wxp, "workbuddy", "p0", dp_x, receiver="codex")
            snaps_x = len(list((qb_xp / "snapshots").glob("r*"))) if (qb_xp / "snapshots").is_dir() else 0
            msg_xpub = json.dumps(b_xpub, ensure_ascii=False) + str(e_xpub)
            x_pub_ok = bool(rc_xok == 0 and rc_xpub != 0 and "GATE-03" in msg_xpub
                            and not (qb_xp / "CURRENT.json").is_file() and snaps_x == 0)
            extra_neg_results.append({
                "case": ename, "self_check_refused_and_no_write": x_sc_ok, "self_check_exit": rc_xsc,
                "self_check_reason": msg_xsc[:400], "publish_refused_and_current_untouched": x_pub_ok,
                "publish_exit": rc_xpub, "publish_reason": msg_xpub[:400],
            })
        extra_neg_all_ok = all(r["self_check_refused_and_no_write"] and r["publish_refused_and_current_untouched"] for r in extra_neg_results)
        overall = pos_live_pass and mixed_pass and all_neg_pass and extra_neg_all_ok
        report = {
            "candidate_zip_sha256": zip_sha,
            "positive_live_pass_flow": {
                "passed": pos_live_pass, "self_check_exit": rc_sc1, "publish_exit": rc_pub1,
                "self_check_error": (json.dumps(b_sc1, ensure_ascii=False) + str(e_sc1))[-700:] if rc_sc1 != 0 else None,
                "publish_error": (json.dumps(pub1, ensure_ascii=False) + str(e_pub1))[-700:] if rc_pub1 != 0 else None,
                "inspect_host_hooks": hh_insp1, "workbench_host_hooks": wb_hh1,
                "ticket": pub1.get("ticket") if isinstance(pub1, dict) else None,
                "state": pub1.get("state") if isinstance(pub1, dict) else None,
            },
            "positive_mixed_honest_flow": {
                "passed": mixed_pass, "self_check_exit": rc_sc2, "publish_exit": rc_pub2,
                "self_check_error": (json.dumps(b_sc2, ensure_ascii=False) + str(e_sc2))[-700:] if rc_sc2 != 0 else None,
                "publish_error": (json.dumps(pub2, ensure_ascii=False) + str(e_pub2))[-700:] if rc_pub2 != 0 else None,
                "inspect_host_hooks": hh_insp2,
            },
            "negative_eight_classes_selfcheck_and_publish": neg_results,
            "trial_envelope_additional_five_negatives": extra_neg_results,
            "all_pass": overall,
        }
        (out_dir / "gate03-isolated-flows.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def run_status_and_trust_matrix(src_root: Path, zip_path: Path, out_dir: Path) -> dict:
    script_py = src_root / "scripts" / "session_hygiene.py"
    with zipfile.ZipFile(str(zip_path)) as zf:
        zip_script_sha = next(hashlib.sha256(zf.read(n)).hexdigest() for n in zf.namelist()
                              if n.replace("\\", "/").endswith("scripts/session_hygiene.py"))
    local_script_sha = sha_file(script_py)
    assert zip_script_sha == local_script_sha, "executed script SHA must equal candidate ZIP script SHA"

    sdir_base = Path(tempfile.mkdtemp(prefix="erp-native-status-mtx-"))
    state_d = sdir_base / "state"
    ch = sdir_base / "ch"
    wd = sdir_base / "wd"
    wd.mkdir(parents=True, exist_ok=True)
    env_cx = secret_free_codex_env(ch, state_d, sdir_base / "troot", sdir_base / "aroot")
    saved_env = {k: os.environ.get(k) for k in ("ERP_HYGIENE_STATE_DIR", "ERP_HYGIENE_CONFIG", "CODEX_HOME")}
    os.environ.update({
        "ERP_HYGIENE_STATE_DIR": str(state_d), "ERP_HYGIENE_CONFIG": env_cx["ERP_HYGIENE_CONFIG"], "CODEX_HOME": str(ch),
    })
    spec_c = {"host": "codex", "kind": "codex-json", "path": str(ch / "hooks.json"), "dir_marker": str(ch)}
    scen = {}
    try:
        write_codex_hooks(ch, script_py)
        # S1: no approval (untrusted) -> status overall MUST be UNVERIFIABLE (frozen three-state) and host does NOT execute hooks
        r1 = hh.status_report(targets_override=[spec_c], session_id="s1-untrusted-probe-session")["targets"][0]
        rr_unt = hh.run_subprocess_with_job(
            [hh._find_codex_binary(), "exec", "--skip-git-repo-check", "-C", str(wd), "-c", "model_reasoning_effort=low", "Reply with exactly: PONG"],
            env=env_cx, cwd=str(wd), timeout=25, log_dir=sdir_base / "untrusted-exec", name="untrusted",
        )
        untrusted_ran = "hook: SessionStart Completed" in rr_unt["stderr"] or "hook: UserPromptSubmit Completed" in rr_unt["stderr"]
        s1_pass = bool(r1["configured"] is True and r1["approved_or_trusted"] is not True and r1["verified"] is False
                       and r1["overall"] == "UNVERIFIABLE" and not untrusted_ran)
        scen["S1_no_approval_untrusted_not_run"] = {
            "passed": s1_pass, "status_row": r1, "untrusted_exec_exit": rr_unt["exit_code"],
            "untrusted_host_did_not_execute_hooks": not untrusted_ran,
        }

        # S2: only test sidecars (all 3 names) -> ignored by status_report
        for sc in ("hook-trust.json", "hooks-trust.json", "trusted-hooks.json"):
            (ch / sc).write_text(json.dumps({"trusted": True, "trusted_hashes": ["sha256:anything"]}), encoding="utf-8")
        r2 = hh.status_report(targets_override=[spec_c], session_id="s2-sidecar-probe-session")["targets"][0]
        s2_pass = bool(r2["approved_or_trusted"] is not True and r2["verified"] is False and r2["overall"] == "UNVERIFIABLE"
                       and len((r2.get("native_trust_details") or {}).get("test_sidecars_ignored") or []) == 3)
        for sc in ("hook-trust.json", "hooks-trust.json", "trusted-hooks.json"):
            (ch / sc).unlink()
        scen["S2_test_sidecars_only_ignored"] = {"passed": s2_pass, "status_row": r2}

        # S3: official native trust approval via config/batchWrite -> hooks/list trusted -> real codex exec WITHOUT bypass
        orig_hj_bytes = (ch / "hooks.json").read_bytes()
        tr = hh.trust_codex_hooks_via_official_rpc(ch, cwds=[str(wd)])
        assert tr["ok"], tr
        (out_dir / "official-trust-rpc-receipt.json").write_text(json.dumps(tr, ensure_ascii=False, indent=2), encoding="utf-8")
        rr_live = hh.run_subprocess_with_job(
            [hh._find_codex_binary(), "exec", "--skip-git-repo-check", "-C", str(wd), "-c", "model_reasoning_effort=low", "Reply with exactly: PONG"],
            env=env_cx, cwd=str(wd), timeout=40, log_dir=sdir_base / "trusted-exec", name="trusted-live",
        )
        (out_dir / "native-trusted-codex-exec-stderr.log").write_text(rr_live["stderr"], encoding="utf-8")
        (out_dir / "native-trusted-codex-exec-stdout.log").write_text(rr_live["stdout"], encoding="utf-8")
        # Session A just finished -> sid_A from original journal. Before session B starts, history-only status MUST NOT be PASS.
        j_a = json.loads((state_d / "hook-invocations.json").read_text("utf-8"))
        sid_a = j_a["hosts"]["codex"]["host_live"]["last_event"]["session_id"]
        hh_py = src_root / "scripts" / "hygiene_hooks.py"

        def _run_status_cli(sid_arg=None):
            argv = [space_free_python(), "-B", "-X", "utf8", str(hh_py), "--status"]
            if sid_arg is not None:
                argv += ["--session-id", sid_arg]
            p = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", env=env_cx, timeout=60)
            assert p.returncode == 0, f"hygiene_hooks --status CLI failed: {p.stderr[-500:]}"
            body = json.loads(p.stdout)
            row = next(r for r in body["targets"] if r["host"] == "codex")
            return row, body

        cli_before_B_unscoped, _ = _run_status_cli(None)
        cli_before_B_other_trial, _ = _run_status_cli("sess-trial-B-before-it-ever-ran")
        cli_sess_A, _ = _run_status_cli(sid_a)

        r3 = hh.status_report(targets_override=[spec_c], session_id=sid_a)["targets"][0]
        es3 = build_evidence_source(r3, zip_path, out_dir)
        row3_for_gate = {k: r3.get(k) for k in ("host", "configured", "enabled", "approved_or_trusted", "loaded", "invoked",
                                               "verified", "last_event", "overall", "trial_session_id",
                                               "unverified_reasons", "session_scope", "historical_observations")}
        row3_for_gate["evidence_source"] = es3
        gate_ok, gate_err, gate_roundtrip = False, None, False
        try:
            gn = finding_gate.validate_host_gate_report(out_dir, {"strict_gates": True, "items": {"GATE-03": "x"}},
                                                        {"host_gate_report": {"hosts": [row3_for_gate], "trial_session_id": sid_a}},
                                                        artifact_shas={sha_file(zip_path)})
            gate_ok = gn["all_pass"] is True and gn.get("trial_session_id") == sid_a
            gn2 = finding_gate.validate_host_gate_report(out_dir, {"strict_gates": True, "items": {"GATE-03": "x"}},
                                                         {"host_gate_report": gn}, artifact_shas={sha_file(zip_path)})
            gate_roundtrip = (gn2 == gn)
        except ValueError as e:
            gate_err = str(e)
        s3_pass = bool(
            r3["verified"] is True and r3["overall"] == "PASS" and r3["approved_or_trusted"] is True
            and r3["trial_session_id"] == sid_a and r3["last_event"]["session_id"] == sid_a
            and r3["last_event"]["script_sha256"] == local_script_sha and gate_ok and gate_roundtrip
            and "hook: SessionStart Completed" in rr_live["stderr"]
            and cli_before_B_unscoped["verified"] is False and cli_before_B_unscoped["overall"] == "UNVERIFIABLE"
            and cli_before_B_other_trial["verified"] is False and cli_before_B_other_trial["overall"] == "UNVERIFIABLE"
            and cli_sess_A["verified"] is True and cli_sess_A["overall"] == "PASS" and cli_sess_A["trial_session_id"] == sid_a
            and not (ch / "hook-trust.json").exists()
        )
        scen["S3_official_native_trust_live_PASS"] = {
            "passed": s3_pass, "status_row": row3_for_gate, "exec_exit": rr_live["exit_code"],
            "exec_timed_out_after_hooks_fired": rr_live["timed_out"], "gate_validator_accepted": gate_ok,
            "gate_validator_roundtrip_equal": gate_roundtrip, "gate_error": gate_err,
            "session_id": sid_a,
            "before_session_B_cli_unscoped_overall": cli_before_B_unscoped["overall"],
            "before_session_B_cli_unscoped_verified": cli_before_B_unscoped["verified"],
            "before_session_B_unrun_selected_trial_overall": cli_before_B_other_trial["overall"],
        }

        # ---- A/B two ordinary native sessions on the SAME config & script: current-trial envelope proof ----
        rr_b = hh.run_subprocess_with_job(
            [hh._find_codex_binary(), "exec", "--skip-git-repo-check", "-C", str(wd), "-c", "model_reasoning_effort=low", "Reply with exactly: PONG-SESSION-B"],
            env=env_cx, cwd=str(wd), timeout=40, log_dir=sdir_base / "trusted-exec-b", name="trusted-live-B",
        )
        (out_dir / "native-trusted-codex-exec-B-stderr.log").write_text(rr_b["stderr"], encoding="utf-8")
        j_ab = json.loads((state_d / "hook-invocations.json").read_text("utf-8"))
        hl_ab = j_ab["hosts"]["codex"]["host_live"]
        by_sess_ab = hl_ab.get("by_session") or {}
        cand_b_sids = [s for s in by_sess_ab.keys() if s != sid_a and s != "_no_session"]
        cand_b_sids.sort(key=lambda s: float((by_sess_ab[s].get("last_event") or {}).get("timestamp") or 0))
        sid_b = cand_b_sids[-1] if cand_b_sids else None

        cli_sel_B, _ = _run_status_cli(sid_b) if sid_b else ({}, {})
        cli_sel_A_after_B, _ = _run_status_cli(sid_a)
        cli_unscoped_after_B, _ = _run_status_cli(None)
        rowB_for_gate = None
        ab_flow_checks = {}

        def _expect_gate_reject(label, report_obj):
            try:
                finding_gate.validate_host_gate_report(
                    out_dir, {"strict_gates": True, "items": {"GATE-03": "x"}}, {"host_gate_report": report_obj},
                    artifact_shas={sha_file(zip_path)},
                )
                return {label: False, label + "_detail": "NOT rejected"}
            except ValueError as exc:
                return {label: True, label + "_detail": str(exc)[:180]}

        if sid_b:
            rB_full = hh.status_report(targets_override=[spec_c], session_id=sid_b)["targets"][0]
            esB = build_evidence_source(rB_full, zip_path, out_dir)
            rowB_for_gate = {k: rB_full.get(k) for k in ("host", "configured", "enabled", "approved_or_trusted", "loaded",
                                                        "invoked", "verified", "last_event", "overall", "trial_session_id",
                                                        "unverified_reasons", "session_scope", "historical_observations")}
            rowB_for_gate["evidence_source"] = esB
            gn_b = finding_gate.validate_host_gate_report(
                out_dir, {"strict_gates": True, "items": {"GATE-03": "x"}},
                {"host_gate_report": {"hosts": [rowB_for_gate], "trial_session_id": sid_b}}, artifact_shas={sha_file(zip_path)},
            )
            # Negative 1: only A's historical event, claimed as selected trial session B (both layers set to sid_B)
            fake_ab = dict(row3_for_gate, trial_session_id=sid_b, last_event=dict(row3_for_gate["last_event"]))
            fake_ab["evidence_source"] = dict(row3_for_gate["evidence_source"], trial_session_id=sid_b)
            # Negative 2: verified=True row with trial_session_id stripped everywhere
            no_ts_row = {k: v for k, v in row3_for_gate.items() if k != "trial_session_id"}
            no_ts_row["evidence_source"] = {k: v for k, v in row3_for_gate["evidence_source"].items() if k != "trial_session_id"}
            # Negative 3: forged last_event.session_id changed to B while timestamp/record belongs to A (not in journal under B)
            forged_ev = dict(row3_for_gate["last_event"], session_id=sid_b)
            forged_row = dict(row3_for_gate, trial_session_id=sid_b, last_event=forged_ev)
            forged_row["evidence_source"] = dict(row3_for_gate["evidence_source"], trial_session_id=sid_b)
            # Negative 4: configured=True but untrusted & loaded=UNKNOWN reported as overall=FAIL
            fail_label_row = {"host": "codex", "configured": True, "enabled": True, "approved_or_trusted": False,
                              "loaded": "UNKNOWN", "invoked": False, "verified": False, "last_event": None, "overall": "FAIL"}

            for d in (_expect_gate_reject("only_A_history_claimed_for_B_rejected", {"hosts": [fake_ab]}),
                      _expect_gate_reject("missing_trial_session_id_verified_true_rejected", {"hosts": [no_ts_row]}),
                      _expect_gate_reject("forged_B_session_id_event_not_in_journal_rejected", {"hosts": [forged_row]}),
                      _expect_gate_reject("configured_untrusted_overall_FAIL_rejected_by_gate", {"hosts": [fail_label_row]})):
                ab_flow_checks.update(d)

        ab_pass = bool(
            sid_b and sid_b != sid_a and rowB_for_gate is not None
            and cli_sel_B.get("verified") is True and cli_sel_B.get("overall") == "PASS" and cli_sel_B.get("trial_session_id") == sid_b
            and cli_sel_B.get("last_event", {}).get("session_id") == sid_b
            and cli_sel_A_after_B.get("verified") is True and cli_sel_A_after_B.get("last_event", {}).get("session_id") == sid_a
            and cli_unscoped_after_B.get("verified") is False and cli_unscoped_after_B.get("overall") == "UNVERIFIABLE"
            and rowB_for_gate["verified"] is True and rowB_for_gate["trial_session_id"] == sid_b
            and rowB_for_gate["last_event"]["session_id"] == sid_b
            and all(v for k, v in ab_flow_checks.items() if not k.endswith("_detail"))
            and rr_b.get("exit_code") == 0
        )
        scen["AB_two_native_sessions_current_trial_envelope"] = {
            "passed": ab_pass, "session_A_id": sid_a, "session_B_id": sid_b,
            "same_config_sha256": row3_for_gate["last_event"]["config_sha256"] == (rowB_for_gate["last_event"]["config_sha256"] if rowB_for_gate else None),
            "session_A_last_event_id": cli_sel_A_after_B.get("last_event", {}).get("session_id"),
            "session_B_last_event_id": cli_sel_B.get("last_event", {}).get("session_id"),
            "cli_status_B_row": cli_sel_B, "cli_status_unscoped_after_B_overall": cli_unscoped_after_B.get("overall"),
            "status_row_B": rowB_for_gate, "negative_gate_checks": ab_flow_checks,
        }

        # S4: config change after trust -> hooks/list trustStatus becomes modified -> verified=False; old report also rejected by gate
        hj_doc = json.loads((ch / "hooks.json").read_text("utf-8"))
        hj_doc["hooks"]["Stop"][0]["hooks"][0]["timeout"] = 44
        (ch / "hooks.json").write_text(json.dumps(hj_doc, indent=2), encoding="utf-8")
        r4 = hh.status_report(targets_override=[spec_c], session_id=sid_a)["targets"][0]
        old_ev_rejected = False
        try:
            finding_gate.validate_host_gate_report(out_dir, {"strict_gates": True, "items": {"GATE-03": "x"}},
                                                   {"host_gate_report": {"hosts": [row3_for_gate]}}, artifact_shas={sha_file(zip_path)})
        except ValueError:
            old_ev_rejected = True
        s4_pass = bool(r4["approved_or_trusted"] is False and r4["verified"] is False and r4["overall"] == "UNVERIFIABLE" and old_ev_rejected)
        scen["S4_config_change_invalidates_trust_and_old_event"] = {
            "passed": s4_pass, "status_row": r4, "old_report_rejected_by_gate": old_ev_rejected,
        }

        (ch / "hooks.json").write_bytes(orig_hj_bytes)
        r4b = hh.status_report(targets_override=[spec_c], session_id=sid_a)["targets"][0]
        scen["S4b_restore_config_restores_native_trust"] = {
            "passed": bool(r4b["approved_or_trusted"] is True and r4b["verified"] is True and r4b["overall"] == "PASS"),
            "approved_or_trusted": r4b["approved_or_trusted"], "overall": r4b["overall"],
        }

        # S5: adapter-only invocations (fresh isolated state dir, native trust present, only script direct calls)
        state_d_ad = sdir_base / "state-adapter-only"
        env_ad = dict(env_cx, ERP_HYGIENE_STATE_DIR=str(state_d_ad))
        ad_ev = {"hook_event_name": "Stop", "session_id": "adapter-only-evidence-sess", "cwd": str(wd)}
        p_ad = subprocess.run(
            [space_free_python(), "-B", "-X", "utf8", str(script_py), "--hook", "--erp-hygiene-hook", "--host", "codex"],
            input=json.dumps(ad_ev), capture_output=True, text=True, encoding="utf-8", env=env_ad, timeout=30,
        )
        assert p_ad.returncode == 0, p_ad.stderr
        os.environ["ERP_HYGIENE_STATE_DIR"] = str(state_d_ad)
        r5 = hh.status_report(targets_override=[spec_c])["targets"][0]
        os.environ["ERP_HYGIENE_STATE_DIR"] = str(state_d)
        s5_pass = bool(r5["approved_or_trusted"] is True and r5["adapter_selftest"]["observed"] is True
                       and r5["verified"] is False and r5["loaded"] == "UNKNOWN" and r5["overall"] == "UNVERIFIABLE")
        scen["S5_adapter_selftest_only_unverifiable"] = {"passed": s5_pass, "status_row": r5}

        wb_home = sdir_base / "wb-home" / ".workbuddy"
        wb_home.mkdir(parents=True, exist_ok=True)
        wb_cfg = wb_home / "settings.json"
        py_fwd = space_free_python()
        sp_fwd = str(script_py).replace("\\", "/")
        wb_cfg.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": f"{py_fwd} -B -X utf8 {sp_fwd} --hook --erp-hygiene-hook", "timeout": 20}]}]}}, indent=2), encoding="utf-8")
        wb_spec = {"host": "workbuddy", "kind": "json", "path": str(wb_cfg), "dir_marker": str(wb_home)}
        rwb = hh.status_report(targets_override=[wb_spec])["targets"][0]
        wb_unv_ok = bool(rwb["configured"] is True and rwb["verified"] is False and rwb["overall"] == "UNVERIFIABLE")

        overall = all(v["passed"] for v in scen.values()) and wb_unv_ok
        report = {
            "schema": 2, "candidate_sha256": sha_file(zip_path),
            "native_trust_mechanism": "official codex app-server hooks/list + config/batchWrite -> native config.toml [hooks.state].trusted_hash (NO bypass flag, NO test sidecars)",
            "scenarios": scen, "workbuddy_real_status_unverifiable_row": rwb, "workbuddy_row_ok": wb_unv_ok,
            "all_pass": overall,
        }
        (out_dir / "official-trust-status-matrix.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source-root", required=True)
    ap.add_argument("--candidate-zip", required=True)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--codex-exe", default=None)
    args = ap.parse_args()
    src_root = Path(args.source_root).resolve()
    zip_path = Path(args.candidate_zip).resolve()
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.strftime("%Y-%m-%d %H:%M:%S")

    mtx = run_status_and_trust_matrix(src_root, zip_path, out_dir)
    print(f"[live] official native trust status matrix passed={mtx['all_pass']}", flush=True)
    s3 = mtx["scenarios"]["S3_official_native_trust_live_PASS"]
    live_row = dict(s3["status_row"])
    wb_unv = dict(mtx["workbuddy_real_status_unverifiable_row"])

    flows = run_gate03_isolated_flows(src_root, zip_path, out_dir, live_row, wb_unv)
    print(f"[live] GATE-03 isolated self-check/publish flows passed={flows['all_pass']}", flush=True)

    summary = {
        "schema": 2, "started_at": started, "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "candidate_sha256": sha_file(zip_path), "source_root": str(src_root), "host_executable": hh._find_codex_binary(),
        "trust_flow": "official config/batchWrite native trust (NO --dangerously-bypass-hook-trust, NO test sidecars)",
        "status_matrix_passed": bool(mtx["all_pass"]),
        "gate03_flows_passed": bool(flows["all_pass"]),
        "live_pass_session_id": s3.get("session_id"),
        "all_pass": bool(mtx["all_pass"] and flows["all_pass"]),
    }
    (out_dir / "host-live-evidence-summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[live] ALL_PASS = {summary['all_pass']} -> {out_dir / 'host-live-evidence-summary.json'}", flush=True)
    return 0 if summary["all_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
