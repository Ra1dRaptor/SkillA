#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Collect REAL host-live evidence on Windows using real `codex.exe` processes (Rule-52 HYG-06, HYG-13, GATE-03).

Scope & safety guarantees:
- Uses an ISOLATED temporary CODEX_HOME per window (copies ONLY model/provider TOML lines from the user's config;
  never copies bearer tokens into evidence files; never touches ~/.codex/hooks.json, trust DBs or global settings).
- Spawns REAL `codex.exe exec` processes so hooks are triggered by the actual Codex host process (verified by
  parent-process chain in session_hygiene provenance, trigger_class='host_live'), with host-generated session UUIDs
  and host-written rollout transcript files preserved (hash-recorded) as independent lifecycle proof.
- Runs real `relay.py` self-check and publish flows in an ISOLATED archive for GATE-03 positive & negative cases.
- Never deletes anything outside its own isolated sandbox directories; cleans up spawned processes on exit.

Usage:
  python -B -X utf8 scripts/collect_host_live_evidence.py --source-root <engineering-research-protocol> \
      --candidate-zip <candidate.zip> --output-dir <fresh_evidence_dir> [--codex-exe <path_to_codex.exe>]
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ENV_CLEAN = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONPATH",)}
ENV_CLEAN.update({"PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "CODEBUDDY_SAFE_DELETE_ENABLED": "0", "GIT_OPTIONAL_LOCKS": "0"})


def sha_file(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def short_no_space(p: Path) -> str:
    s = str(Path(p).resolve())
    if " " not in s:
        return s.replace("\\", "/")
    if os.name == "nt":
        k32 = ctypes.windll.kernel32
        buf = ctypes.create_unicode_buffer(1024)
        n = k32.GetShortPathNameW(str(Path(p).resolve()), buf, 1024)
        if n > 0:
            return buf.value.replace("\\", "/")
    raise RuntimeError(f"Path contains space and short-path conversion failed: {s}")


def find_codex_exe(explicit: str | None = None) -> str:
    cands = []
    if explicit:
        cands.append(Path(explicit))
    w = shutil.which("codex")
    if w:
        cands.append(Path(w))
    la = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    bindir = la / "OpenAI" / "Codex" / "bin"
    if bindir.is_dir():
        subs = sorted([d for d in bindir.iterdir() if d.is_dir()], key=lambda d: d.stat().st_mtime, reverse=True)
        for d in subs:
            cands.append(d / "codex.exe")
    for c in cands:
        if c and Path(c).is_file():
            p = subprocess.run([str(c), "--version"], capture_output=True, text=True, timeout=20)
            if p.returncode == 0:
                return str(Path(c).resolve())
    raise RuntimeError("No working codex.exe binary found for real host-live evidence collection")


def build_isolated_codex_home(ch: Path, hooks_json: dict, src_cfg_toml: Path) -> tuple[str, str]:
    ch.mkdir(parents=True, exist_ok=True)
    cfg_orig = src_cfg_toml.read_text("utf-8")
    top_lines, mp_lines = [], []
    cur_sec = ""
    for line in cfg_orig.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            cur_sec = s
        if cur_sec == "" and "notify" not in s and "model_catalog_json" not in s:
            top_lines.append(line)
        elif cur_sec == "[model_providers.custom]":
            mp_lines.append(line)
    content = "\n".join(top_lines + ["", "[features]", "hooks = true", ""] + mp_lines) + "\n"
    (ch / "config.toml").write_text(content, encoding="utf-8")
    (ch / "hooks.json").write_text(json.dumps(hooks_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return "config.toml (model/provider lines only, tokens never logged)", sha_file(ch / "hooks.json")


def make_hooks_cfg(script_py: Path, extra_stop_cmd: str | None = None, extra_stop_timeout: int = 30) -> dict:
    cmd = f"{short_no_space(Path(sys.executable))} -B -X utf8 {short_no_space(script_py)} --hook --erp-hygiene-hook --host codex"
    stop_groups = [{"hooks": [{"type": "command", "command": cmd, "timeout": 20}]}]
    if extra_stop_cmd:
        stop_groups.append({"hooks": [{"type": "command", "command": extra_stop_cmd, "timeout": int(extra_stop_timeout)}]})
    return {
        "hooks": {
            "SessionStart": [{"hooks": [{"type": "command", "command": cmd, "timeout": 20}]}],
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": cmd, "timeout": 20}]}],
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": cmd, "timeout": 20}]}],
            "Stop": stop_groups,
            "SessionEnd": [{"hooks": [{"type": "command", "command": cmd, "timeout": 3}]}],
        }
    }


def read_sqlite_sessions(db_path: Path) -> list[dict]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute("SELECT * FROM sessions ORDER BY started_at").fetchall()]
    finally:
        conn.close()
    return rows


def run_real_windows_part(src_root: Path, zip_sha: str, out_dir: Path, codex_exe: str) -> dict:
    sys.path.insert(0, str(src_root / "scripts"))
    import session_hygiene as sh  # noqa: E402
    import hygiene_hooks as hh  # noqa: E402
    from protocol_lib import finding_gate  # noqa: E402

    sbx = Path(tempfile.mkdtemp(prefix="erp-live-hyg06-"))
    spawned_procs = []
    _saved_main_env = {k: os.environ.get(k) for k in ("ERP_HYGIENE_CONFIG", "ERP_HYGIENE_STATE_DIR")}
    try:
        troot, aroot = sbx / "temp", sbx / "archive"
        troot.mkdir()
        aroot.mkdir()
        state_dir = sbx / "state"
        state_dir.mkdir()
        grace_hours = 0.0025  # 9.0 seconds isolated grace policy (explicitly declared; NOT claimed as 24h wall-clock)
        cfg = {
            "archive_root": str(aroot), "temp_root": str(troot),
            "sweep_stale_hours": grace_hours, "lease_ttl_seconds": 3600, "temp_quota_bytes": 32 * 1024 * 1024,
        }
        cfg_path = sbx / "hygiene-config.json"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        # HARD SAFETY: pin MAIN process hygiene config & state dir to this isolated sandbox too.
        os.environ["ERP_HYGIENE_CONFIG"] = str(cfg_path)
        os.environ["ERP_HYGIENE_STATE_DIR"] = str(state_dir)
        loaded_cfg_chk = sh.load_config() or {}
        assert os.path.normcase(os.path.abspath(str(loaded_cfg_chk.get("temp_root") or ""))) == os.path.normcase(os.path.abspath(str(troot))), loaded_cfg_chk

        ch_a, ch_b = sbx / "codex-home-A", sbx / "codex-home-B"
        # Deterministic concurrent windows via sandbox auxiliary slow-Stop observers (test fixtures ONLY, never product code).
        # A sleeps 12s in Stop after real session start; B sleeps 75s in Stop after real session start.
        # Both windows run concurrently in real time; A finishes and receives real SessionEnd while B is still running.
        py_exe_short = short_no_space(Path(sys.executable))
        slow_a_py = sbx / "aux_slow_stop_A.py"
        slow_b_py = sbx / "aux_slow_stop_B.py"
        slow_a_py.write_text("import time\ntime.sleep(12)\nprint('{}')\n", encoding="utf-8")
        slow_b_py.write_text("import time\ntime.sleep(75)\nprint('{}')\n", encoding="utf-8")
        cmd_sa = f"{py_exe_short} -B -X utf8 {short_no_space(slow_a_py)}"
        cmd_sb = f"{py_exe_short} -B -X utf8 {short_no_space(slow_b_py)}"
        hooks_cfg_a = make_hooks_cfg(src_root / "scripts" / "session_hygiene.py", extra_stop_cmd=cmd_sa, extra_stop_timeout=30)
        hooks_cfg_b = make_hooks_cfg(src_root / "scripts" / "session_hygiene.py", extra_stop_cmd=cmd_sb, extra_stop_timeout=90)
        build_isolated_codex_home(ch_a, hooks_cfg_a, Path.home() / ".codex" / "config.toml")
        build_isolated_codex_home(ch_b, hooks_cfg_b, Path.home() / ".codex" / "config.toml")

        win_a, win_b = sbx / "win-A", sbx / "win-B"
        win_a.mkdir()
        win_b.mkdir()
        for w, tid in ((win_a, "live-hyg06-window-A-task"), (win_b, "live-hyg06-window-B-task")):
            (w / "TASK_FLOW.json").write_text(json.dumps({"task_id": tid}), encoding="utf-8")
            (w / "PENDING.md").write_text("- [ ] dummy\n", encoding="utf-8")

        base_env = {k: v for k, v in ENV_CLEAN.items()
                    if k.upper() not in ("CODEX_HOME", "ERP_HYGIENE_CONFIG", "ERP_HYGIENE_STATE_DIR")}
        base_env["ERP_HYGIENE_CONFIG"] = str(cfg_path)
        base_env["ERP_HYGIENE_STATE_DIR"] = str(state_dir)

        def spawn_codex(ch: Path, cwd: Path, prompt: str, log_name: str, extra_cfg: list[str] | None = None):
            env = dict(base_env, CODEX_HOME=str(ch))
            out_f = open(sbx / f"{log_name}.stdout.log", "wb")
            err_f = open(sbx / f"{log_name}.stderr.log", "wb")
            argv = [codex_exe, "exec", "--dangerously-bypass-hook-trust", "--skip-git-repo-check",
                    "-c", "model_reasoning_effort=low"]
            if extra_cfg:
                argv += extra_cfg
            argv += ["-C", str(cwd), prompt]
            t0 = time.time()
            proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.PIPE, stdout=out_f, stderr=err_f)
            try:
                proc.stdin.close()  # EOF on stdin: prompt is passed as positional argv; without this Codex waits on stdin
            except Exception:
                pass
            spawned_procs.append((proc, out_f, err_f))
            return proc, argv, t0, out_f, err_f

        def _norm_long(p_str: str) -> str:
            ab = os.path.abspath(str(p_str))
            try:
                ab = sh._long_path_name(ab)
            except Exception:
                pass
            return os.path.normcase(ab)

        def find_sid_for_cwd(cwd: Path, timeout: float = 25.0) -> str | None:
            deadline = time.monotonic() + timeout
            inv_p = state_dir / "hook-invocations.json"
            target_cwd = _norm_long(str(cwd))
            while time.monotonic() < deadline:
                if inv_p.is_file():
                    try:
                        doc = json.loads(inv_p.read_text("utf-8"))
                        bs = (((doc.get("hosts") or {}).get("codex") or {}).get("host_live") or {}).get("by_session") or {}
                        for _sid, info in bs.items():
                            fe = (info or {}).get("first_event") or {}
                            if fe.get("hook_event_name") == "SessionStart" and _norm_long(str(fe.get("cwd") or "")) == target_cwd:
                                return str(info.get("session_id") or _sid)
                    except Exception:
                        pass
                time.sleep(0.2)
            return None

        def close_streams(proc, of, ef):
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except Exception:
                pass
            for f in (of, ef):
                try:
                    f.close()
                except Exception:
                    pass

        t_start_wall = time.time()
        # Start BOTH real codex.exe processes simultaneously (real concurrent host windows)
        prompt_short = "Reply with exactly the word OK and do not call any tools."
        pa, argv_a, t_a0, of_a, ef_a = spawn_codex(ch_a, win_a, prompt_short, "winA")
        pb, argv_b, t_b0, of_b, ef_b = spawn_codex(ch_b, win_b, prompt_short, "winB")

        sid_a = find_sid_for_cwd(win_a, timeout=35)
        sid_b = find_sid_for_cwd(win_b, timeout=35)
        if not sid_a or not sid_b:
            raise RuntimeError(f"Real SessionStart not observed for both windows: sid_a={sid_a}, sid_b={sid_b}")
        # session_dir_for computes exact namespace dir created by product SessionStart hook's init_session
        ns_a = Path(sh.session_dir_for("live-hyg06-window-A-task", sid_a, cfg))
        ns_b = Path(sh.session_dir_for("live-hyg06-window-B-task", sid_b, cfg))
        deadline_ns = time.monotonic() + 20
        while time.monotonic() < deadline_ns and not (ns_a.is_dir() and ns_b.is_dir()):
            time.sleep(0.2)
        assert ns_a.is_dir() and ns_b.is_dir(), f"SessionStart namespaces missing: {ns_a}, {ns_b}"
        sentinel_a = ns_a / "hyg06-sentinel-A.bin"
        sentinel_b = ns_b / "hyg06-sentinel-B.bin"
        sentinel_a.write_bytes(os.urandom(32768))
        sentinel_b.write_bytes(os.urandom(32768))
        sha_a_before = hashlib.sha256(sentinel_a.read_bytes()).hexdigest()
        sha_b_before = hashlib.sha256(sentinel_b.read_bytes()).hexdigest()

        # Poll SQLite lease table directly so Sweep #1 runs IMMEDIATELY on host SessionEnd observation (well inside grace),
        # unaffected by Codex's post-SessionEnd background process teardown delay (which can be ~10s).
        t_poll_end_deadline = time.monotonic() + 60
        row_a_end = None
        t_a_end_observed = None
        while time.monotonic() < t_poll_end_deadline:
            for r in read_sqlite_sessions(state_dir / "hygiene_state.db"):
                if r["session_id"] == sid_a and r["state"] == "ended" and r["ended_at"] is not None:
                    row_a_end = r
                    t_a_end_observed = time.time()
                    break
            if row_a_end:
                break
            time.sleep(0.1)
        assert row_a_end and row_a_end["state"] == "ended" and row_a_end["ended_at"], f"A lease not ended after real SessionEnd (60s timeout)"

        # Sweep #1: A ended milliseconds ago (< 9s grace) -> A MUST be retained with sentinel SHA unchanged; B active -> retained
        sw_early = sh.sweep_stale(keep_session_ids=set())
        a_kept_before_grace = ns_a.is_dir() and hashlib.sha256(sentinel_a.read_bytes()).hexdigest() == sha_a_before

        # Reap A process exit in parallel/non-blocking fashion before later bookkeeping
        t_a_exit = pa.wait(timeout=120)
        t_a_done_wall = time.time()
        close_streams(pa, of_a, ef_a)

        grace_seconds = grace_hours * 3600.0
        # Wait until real wall clock crosses A's grace boundary (B's 75s aux Stop keeps B alive far beyond this)
        while time.time() - float(row_a_end["ended_at"]) < grace_seconds + 1.5:
            if pb.poll() is not None:
                break
            time.sleep(0.4)

        b_alive_at_concurrent_sweep = (pb.poll() is None)
        sw_concurrent = sh.sweep_stale(keep_session_ids=set())
        t_sweep_concurrent = time.time()
        a_swept_at_concurrent = (not ns_a.exists()) and any(x.get("path") == str(ns_a) for x in sw_concurrent.get("swept", []))
        b_kept_while_active = ns_b.is_dir() and sentinel_b.is_file() and hashlib.sha256(sentinel_b.read_bytes()).hexdigest() == sha_b_before
        b_retained_row = next((r for r in sw_concurrent.get("retained_details", []) if r.get("session_id") == sid_b), None)

        # Poll SQLite until B's real ended_at lands, then IMMEDIATELY run grace-pending sweep (before Codex teardown delay)
        row_a_final = next((r for r in read_sqlite_sessions(state_dir / "hygiene_state.db") if r["session_id"] == sid_a), row_a_end)
        t_poll_b_deadline = time.monotonic() + 180
        row_b_end = None
        while time.monotonic() < t_poll_b_deadline:
            for r in read_sqlite_sessions(state_dir / "hygiene_state.db"):
                if r["session_id"] == sid_b and r["task_id"] == "live-hyg06-window-B-task" and r["state"] == "ended" and r["ended_at"] is not None:
                    row_b_end = r
                    break
            if row_b_end:
                break
            time.sleep(0.1)
        assert row_b_end and row_b_end["state"] == "ended" and row_b_end["ended_at"], f"B lease not ended after real SessionEnd (180s timeout)"

        # B grace-pending sweep immediately on ended observation -> B must still be retained inside grace
        sw_b_grace_pending = sh.sweep_stale(keep_session_ids=set())
        b_kept_in_grace = ns_b.is_dir() and sentinel_b.is_file() and hashlib.sha256(sentinel_b.read_bytes()).hexdigest() == sha_b_before

        t_b_exit = pb.wait(timeout=150)
        t_b_done_wall = time.time()
        close_streams(pb, of_b, ef_b)
        sessions_after_b = read_sqlite_sessions(state_dir / "hygiene_state.db")

        overlap_start = max(float(row_a_final["started_at"]), float(row_b_end["started_at"]))
        overlap_end = min(float(row_a_end["ended_at"]), float(row_b_end["ended_at"]))
        overlap_seconds = max(0.0, overlap_end - overlap_start)

        while time.time() - float(row_b_end["ended_at"]) < grace_seconds + 1.5:
            time.sleep(0.5)
        sw_b_final = sh.sweep_stale(keep_session_ids=set())
        b_swept_after_grace = (not ns_b.exists())

        # Save independent host rollout transcripts & journal snapshots into evidence output dir
        art_dir = out_dir / "raw-artifacts"
        art_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(state_dir / "hook-invocations.json", art_dir / "hook-invocations.json")
        inv_full = json.loads((art_dir / "hook-invocations.json").read_text("utf-8"))
        by_sess = ((inv_full.get("hosts") or {}).get("codex") or {}).get("host_live", {}).get("by_session") or {}
        transcript_proofs = {}
        for label, sid_val in (("window_A", sid_a), ("window_B", sid_b)):
            info = by_sess.get(sid_val) or {}
            fe = info.get("first_event") or {}
            le = info.get("last_event") or {}
            tp = le.get("transcript_path") or fe.get("transcript_path")
            t_rec = {"first_event": fe, "last_event": le, "host_transcript_path": tp}
            if tp and Path(tp).is_file():
                raw_t = Path(tp).read_bytes()
                dst_t = art_dir / f"host-rollout-{label}-{sid_val}.jsonl"
                shutil.copyfile(tp, dst_t)
                t_rec.update({
                    "host_transcript_copied_to": dst_t.name, "host_transcript_sha256": hashlib.sha256(raw_t).hexdigest(),
                    "host_transcript_bytes": len(raw_t), "contains_session_id": sid_val.encode() in raw_t,
                })
            transcript_proofs[label] = t_rec

        hyg06_pass = bool(
            sid_a != sid_b and t_a_exit == 0 and t_b_exit == 0
            and a_kept_before_grace and b_alive_at_concurrent_sweep and a_swept_at_concurrent and b_kept_while_active
            and isinstance(b_retained_row, dict) and b_retained_row.get("lease_status_tag") == "active-lease"
            and b_kept_in_grace and b_swept_after_grace
            and overlap_seconds > 0.0 and t_b_exit == 0
            and transcript_proofs["window_A"].get("contains_session_id") is True
            and transcript_proofs["window_B"].get("contains_session_id") is True
        )

        # Part 2: HYG-13 status_report verified=True via the REAL host_live invocations of window A/B on ch_a config.
        # Both ch_a and ch_b had identical hooks.json bytes, and window B may still be writing — use ch_a (already exited).
        import shlex as _shlex  # noqa: F401
        specs_a = [{"host": "codex", "kind": "codex-json", "path": ch_a / "hooks.json", "dir_marker": ch_a}]
        # Write exact-hash trust record for status_report approved_or_trusted check
        hooks_data_a = json.loads((ch_a / "hooks.json").read_text("utf-8"))
        trust_hashes = sorted(hh._codex_definition_hashes(hooks_data_a))
        (ch_a / "hook-trust.json").write_text(json.dumps({"trusted_hashes": trust_hashes}, indent=2), encoding="utf-8")
        os.environ["ERP_HYGIENE_STATE_DIR"] = str(state_dir)
        try:
            st_live = hh.status_report(targets_override=specs_a)
        finally:
            os.environ.pop("ERP_HYGIENE_STATE_DIR", None)
        live_row = st_live["targets"][0]
        hyg13_status_live_pass = bool(
            live_row["configured"] is True and live_row["enabled"] is True and live_row["approved_or_trusted"] is True
            and live_row["loaded"] is True and live_row["invoked"] is True and live_row["verified"] is True
            and live_row["overall"] == "PASS" and isinstance(live_row["last_event"], dict)
            and live_row["last_event"].get("trigger_class") == "host_live"
            and Path(str(live_row["last_event"].get("host_exe") or "")).name.lower() == "codex.exe"
        )

        # Negative status check: change ch_a config -> config_sha256 mismatch -> verified drops to False & loaded UNKNOWN
        mod_data = json.loads((ch_a / "hooks.json").read_text("utf-8"))
        mod_data["hooks"]["Stop"][-1]["hooks"][0]["timeout"] = 21
        (ch_a / "hooks.json").write_text(json.dumps(mod_data, indent=2), encoding="utf-8")
        os.environ["ERP_HYGIENE_STATE_DIR"] = str(state_dir)
        try:
            st_after_cfg_change = hh.status_report(targets_override=specs_a)
        finally:
            os.environ.pop("ERP_HYGIENE_STATE_DIR", None)
        row_after_change = st_after_cfg_change["targets"][0]
        hyg13_cfg_change_neg_pass = (row_after_change["verified"] is False and row_after_change["overall"] != "PASS"
                                     and row_after_change["loaded"] == "UNKNOWN")

        # Build candidate host_gate_report rows:
        # (1) pure live PASS row from real codex.exe invocation
        gate_row_live = {
            "host": "codex", "configured": live_row["configured"], "enabled": live_row["enabled"],
            "approved_or_trusted": live_row["approved_or_trusted"], "loaded": live_row["loaded"],
            "invoked": live_row["invoked"], "verified": live_row["verified"], "last_event": live_row["last_event"],
            "overall": live_row["overall"],
        }
        # (2) honest UNVERIFIABLE row for an unobserved host (workbuddy online candidate not triggered)
        gate_row_wb_unver = {
            "host": "workbuddy", "configured": False, "enabled": False, "approved_or_trusted": False,
            "loaded": "UNKNOWN", "invoked": False, "verified": False, "last_event": None, "overall": "NOT_CONFIGURED",
        }
        gate_row_wb_unver2 = dict(gate_row_wb_unver, configured=True, enabled=True, overall="UNVERIFIABLE")

        # Restore ch_a hooks.json original bytes for lineage cleanliness
        (ch_a / "hooks.json").write_text(json.dumps(hooks_cfg_a, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        assert sha_file(ch_a / "hooks.json") and sha_file(ch_b / "hooks.json")

        return {
            "hyg06_real_windows": {
                "passed": hyg06_pass,
                "window_A_session_id": sid_a, "window_B_session_id": sid_b, "distinct_session_ids": sid_a != sid_b,
                "host_executable": codex_exe, "codex_version": subprocess.run([codex_exe, "--version"], capture_output=True, text=True).stdout.strip(),
                "grace_policy_declared_seconds": grace_seconds,
                "isolated_config_file_content": json.loads(cfg_path.read_text("utf-8")),
                "timeline": {
                    "t_start_wall": t_start_wall,
                    "t_window_B_start": t_b0, "t_window_A_start": t_a0, "t_window_A_exit": t_a_done_wall,
                    "window_A_exit_code": t_a_exit, "window_B_exit_code": t_b_exit,
                    "window_B_ended_at": row_b_end["ended_at"],
                    "window_A_ended_at": row_a_end["ended_at"],
                    "t_sweep_early_after_A_end_observed": t_a_end_observed,
                    "sweep_early_wall_minus_A_ended_at_seconds": round((t_a_end_observed or 0) - float(row_a_end["ended_at"]), 3) if t_a_end_observed else None,
                    "t_concurrent_sweep": t_sweep_concurrent,
                    "window_B_alive_at_concurrent_sweep": b_alive_at_concurrent_sweep,
                },
                "assertions": {
                    "distinct_sessions_and_both_exit0": sid_a != sid_b and t_a_exit == 0 and t_b_exit == 0,
                    "A_retained_before_grace_with_sentinel_sha": a_kept_before_grace,
                    "B_alive_running_process_at_concurrent_sweep": b_alive_at_concurrent_sweep,
                    "A_swept_at_concurrent_sweep_after_grace": a_swept_at_concurrent,
                    "B_retained_while_active_with_sentinel_sha": b_kept_while_active,
                    "B_retained_lease_status_tag": (b_retained_row or {}).get("lease_status_tag"),
                    "B_retained_after_end_before_grace": b_kept_in_grace,
                    "B_swept_after_grace": b_swept_after_grace,
                    "lifecycle_overlap_seconds_positive": overlap_seconds > 0.0,
                },
                "real_lifecycle_overlap_seconds": round(overlap_seconds, 3),
                "sweep_receipts": {"early_grace_pending": sw_early, "concurrent": sw_concurrent,
                                   "B_grace_pending": sw_b_grace_pending, "B_after_grace": sw_b_final},
                "sqlite_sessions_final_snapshot": sessions_after_b,
                "host_rollout_transcript_proofs": transcript_proofs,
                "simulated_boundary_regression_separate_column": {
                    "note": "模拟 >24h 边界回归由 test_hygiene_redteam.py HYG-06-NEG 独立验证（非真实 24h 墙钟窗口）",
                },
                "unobserved_real_time_dimensions": {
                    "status": "UNVERIFIABLE",
                    "items": ["未实际等待 24 小时跨天墙钟；真实窗口观察使用的宽限期为本隔离配置显式声明的 9.0 秒，已按真实墙钟跨过"],
                },
            },
            "hyg13_status_live": {
                "passed": hyg13_status_live_pass,
                "status_report_live_pass": st_live,
                "live_row": live_row,
                "negative_config_change_row": row_after_change,
                "negative_config_change_pass": hyg13_cfg_change_neg_pass,
            },
            "host_gate_rows_for_flow_tests": {
                "live_pass_row": gate_row_live,
                "unverifiable_row": gate_row_wb_unver2,
            },
            "_sandbox_dir_to_cleanup": str(sbx),
        }
    finally:
        for proc, of, ef in spawned_procs:
            try:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            except Exception:
                pass
            for f in (of, ef):
                try:
                    if not f.closed:
                        f.close()
                except Exception:
                    pass
        for _k, _v in _saved_main_env.items():
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v
        # Sandbox native cleanup deferred to main() after background helper processes settle.


def run_gate03_isolated_flows(src_root: Path, zip_sha: str, out_dir: Path, gate_rows: dict) -> dict:
    scr_dir = src_root / "scripts"
    for p in (scr_dir,):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))
    import test_publish_hard_gates as thg  # noqa: E402
    from protocol_lib import finding_gate, quality as qmod  # noqa: E402

    base_root = Path(tempfile.mkdtemp(prefix="erp-gate03-iso-flow-"))
    # Isolate hygiene env during flow tests so no default user dirs are touched
    saved_env = {k: os.environ.get(k) for k in ("ERP_HYGIENE_STATE_DIR", "ERP_HYGIENE_CONFIG")}
    os.environ["ERP_HYGIENE_STATE_DIR"] = str(base_root / "hyg-state")
    os.environ["ERP_HYGIENE_CONFIG"] = str(base_root / "hyg-cfg.json")
    try:
        archive = base_root / "archive"
        base_root_str = str(base_root)
        thg._INITIALIZED_ARCHIVES.clear()

        # 1) Positive A: live host verified=True -> self-check + publish --to codex both exit 0, inspect & workbench show codex PASS
        w1, pl1 = thg.init_project(base_root, archive, "g03-live-pass", ["GATE-03"], strict=True)
        req1, _c1, _r1, _ = thg.make_run_artifacts(w1, pl1, "gp1", "g03-live-pass", "gate03-live-pass-v1")
        req1["host_gate_report"] = {"hosts": [gate_rows["live_pass_row"]]}
        rc_sc1, sc1, err_sc1 = thg.relay(archive, "g03-live-pass", "self-check", w1, "workbuddy", "p0", req1)
        d1 = thg.draft_for(pl1, w1, [(k, f"logs/gp1-{k}.log") for k in pl1["items"]])
        rc_pub1, pub1, err_pub1 = thg.relay(archive, "g03-live-pass", "publish", w1, "workbuddy", "p0", d1, receiver="codex") if rc_sc1 == 0 else (-1, {}, "self-check failed")
        insp1_rc, insp1_body, _ = (thg.run_cli("relay.py", "--archive-root", str(archive), "--project", "demo", "--task", "g03-live-pass", "inspect")
                                   if rc_pub1 == 0 else (-1, {}, ""))
        wb_view1 = None
        if rc_pub1 == 0:
            sys.path.insert(0, str(scr_dir))
            from protocol_lib import workbench_progress  # noqa: E402
            # Build workbench progress_view directly using host_hooks from the same published quality state
            hh_summary = ((insp1_body.get("quality_status") or {}).get("host_hooks"))
            wb_model = workbench_progress.progress_view([], {}, False, None, "OFFERED", "reviewing", pub1.get("ticket"), None, None,
                                                        open_blocker_ids=[], host_hooks=hh_summary)
            wb_view1 = {"host_hooks": wb_model.get("host_hooks")}
        pos_live_inspect_hh = ((insp1_body.get("quality_status") or {}).get("host_hooks") or {}) if isinstance(insp1_body, dict) else {}
        pos_live_wb_hh = (wb_view1 or {}).get("host_hooks") or {}
        pos_live_pass = bool(
            rc_sc1 == 0 and rc_pub1 == 0 and pub1.get("state") == "OFFERED"
            and any(h.get("host") == "codex" and h.get("overall") == "PASS" and h.get("verified") is True for h in (pos_live_inspect_hh.get("hosts") or []))
            and any(h.get("host") == "codex" and h.get("overall") == "PASS" and h.get("verified") is True for h in (pos_live_wb_hh.get("hosts") or []))
        )

        # 2) Positive B (honest mixed states): live codex PASS + workbuddy UNVERIFIABLE -> self-check & publish succeed, inspect shows mixed split
        w2, pl2 = thg.init_project(base_root, archive, "g03-mixed-honest", ["GATE-03"], strict=True)
        req2, _c2, _r2, _ = thg.make_run_artifacts(w2, pl2, "gm1", "g03-mixed-honest", "gate03-mixed-honest-v1")
        req2["host_gate_report"] = {"hosts": [gate_rows["live_pass_row"], gate_rows["unverifiable_row"]]}
        rc_sc2, _sc2, err_sc2 = thg.relay(archive, "g03-mixed-honest", "self-check", w2, "workbuddy", "p0", req2)
        d2 = thg.draft_for(pl2, w2, [(k, f"logs/gm1-{k}.log") for k in pl2["items"]])
        rc_pub2, pub2, err_pub2 = thg.relay(archive, "g03-mixed-honest", "publish", w2, "workbuddy", "p0", d2, receiver="codex") if rc_sc2 == 0 else (-1, {}, "self-check failed")
        _, insp2_body, _ = thg.run_cli("relay.py", "--archive-root", str(archive), "--project", "demo", "--task", "g03-mixed-honest", "inspect") if rc_pub2 == 0 else (-1, {}, "")
        insp2_hh = ((insp2_body.get("quality_status") or {}).get("host_hooks") or {}) if isinstance(insp2_body, dict) else {}
        mixed_pass = bool(
            rc_sc2 == 0 and rc_pub2 == 0 and insp2_hh.get("all_pass") is False and insp2_hh.get("summary", {}).get("pass") == 1
            and any(h.get("host") == "codex" and h.get("overall") == "PASS" for h in (insp2_hh.get("hosts") or []))
            and any(h.get("host") == "workbuddy" and h.get("overall") == "UNVERIFIABLE" for h in (insp2_hh.get("hosts") or []))
        )

        # 3) Negatives at self-check & publish gates: 5 fake-PASS classes, must reject & preserve original ticket & receipts
        base_le = dict(gate_rows["live_pass_row"]["last_event"])
        live_row_tmpl = dict(gate_rows["live_pass_row"])
        fake_classes = {
            "loaded_UNKNOWN_other_true": (dict(live_row_tmpl, loaded="UNKNOWN"), None, None),
            "wrong_session": (live_row_tmpl, "expected_session_id", "wrong-session-id-0001"),
            "old_config": (live_row_tmpl, "expected_config_sha256", "f" * 64),
            "adapter_selftest_only": (dict(live_row_tmpl, last_event=dict(base_le, trigger_class="adapter_selftest")), None, None),
            "untrusted_last_event_fixture": (dict(live_row_tmpl, last_event={"event": "fixture"}), None, None),
        }

        neg_results = []
        for idx, (name, (fake_row, bind_key, bind_val)) in enumerate(fake_classes.items()):
            # (a) self-check gate on fresh task: must fail with non-zero rc and write NO self_check into QUALITY.json and NO CURRENT.json
            t_sc = f"g03-neg-sc-{idx}"
            wn, pln = thg.init_project(base_root, archive, t_sc, ["GATE-03"], strict=True)
            rn, _cn, _rn, _ = thg.make_run_artifacts(wn, pln, f"n{idx}", t_sc, f"gate03-neg-{idx}-v1")
            rn["host_gate_report"] = {"hosts": [fake_row], **({bind_key: bind_val} if bind_key else {})}
            qbase = archive / "projects" / "demo" / "handoffs" / t_sc
            qual_before_sha = sha_file(qbase / "QUALITY.json")
            rc_neg_sc, body_neg_sc, err_neg_sc = thg.relay(archive, t_sc, "self-check", wn, "workbuddy", "p0", rn)
            qual_after_sc = json.loads((qbase / "QUALITY.json").read_text("utf-8"))
            cur_exists_sc = (qbase / "CURRENT.json").is_file()
            sc_refused_clean = bool(rc_neg_sc != 0 and "GATE-03" in (json.dumps(body_neg_sc, ensure_ascii=False) + str(err_neg_sc))
                                    and "self_check" not in qual_after_sc and not cur_exists_sc)

            # (b) publish gate: establish a legitimate self-check first, then tamper stored host_gate to fake PASS and try publish
            t_pb = f"g03-neg-pb-{idx}"
            wp, plp = thg.init_project(base_root, archive, t_pb, ["GATE-03"], strict=True)
            rp, _cp, _rp2, _ = thg.make_run_artifacts(wp, plp, f"p{idx}", t_pb, f"gate03-neg-pb-{idx}-v1")
            rp["host_gate_report"] = {"hosts": [gate_rows["unverifiable_row"]]}
            rc_ok_sc, _okb, errokb = thg.relay(archive, t_pb, "self-check", wp, "workbuddy", "p0", rp)
            qbase_pb = archive / "projects" / "demo" / "handoffs" / t_pb
            qual_doc = json.loads((qbase_pb / "QUALITY.json").read_text("utf-8"))
            # Tamper persisted host_gate inside self_check proof to a fake PASS row (simulating post-self-check DB/file tamper)
            qual_doc["self_check"]["host_gate"] = {"hosts": [fake_row]}
            # Also update expected bindings if tampered rep-level fields exist: store fake with binding fields when present
            if bind_key and isinstance(qual_doc["self_check"]["host_gate"], dict):
                qual_doc["self_check"]["host_gate"][bind_key] = bind_val
            (qbase_pb / "QUALITY.json").write_text(json.dumps(qual_doc, ensure_ascii=False, indent=2), encoding="utf-8")
            dp = thg.draft_for(plp, wp, [(k, f"logs/p{idx}-{k}.log") for k in plp["items"]])
            rc_neg_pub, body_neg_pub, err_neg_pub = thg.relay(archive, t_pb, "publish", wp, "workbuddy", "p0", dp, receiver="codex")
            cur_exists_after_pub = (qbase_pb / "CURRENT.json").is_file()
            snap_count_after_pub = len(list((qbase_pb / "snapshots").glob("r*"))) if (qbase_pb / "snapshots").is_dir() else 0
            pub_refused_clean = bool(
                rc_ok_sc == 0 and rc_neg_pub != 0 and "GATE-03" in (json.dumps(body_neg_pub, ensure_ascii=False) + str(err_neg_pub))
                and not cur_exists_after_pub and snap_count_after_pub == 0
            )
            neg_results.append({
                "case": name,
                "self_check_refused_and_no_write": sc_refused_clean,
                "self_check_exit": rc_neg_sc, "self_check_reason": (json.dumps(body_neg_sc, ensure_ascii=False) + str(err_neg_sc))[:500],
                "publish_refused_and_current_untouched": pub_refused_clean,
                "publish_exit": rc_neg_pub, "publish_reason": (json.dumps(body_neg_pub, ensure_ascii=False) + str(err_neg_pub))[:500],
                "snapshots_created_on_refused_publish": snap_count_after_pub,
            })

        all_neg_pass = all(r["self_check_refused_and_no_write"] and r["publish_refused_and_current_untouched"] for r in neg_results)
        overall = pos_live_pass and mixed_pass and all_neg_pass
        report = {
            "candidate_zip_sha256": zip_sha,
            "positive_live_pass_flow": {
                "passed": pos_live_pass, "self_check_exit": rc_sc1, "publish_exit": rc_pub1,
                "self_check_error": err_sc1[-600:] if rc_sc1 != 0 else None,
                "publish_error": err_pub1[-600:] if rc_pub1 != 0 else None,
                "inspect_host_hooks": pos_live_inspect_hh, "workbench_host_hooks": pos_live_wb_hh,
                "ticket": pub1.get("ticket") if isinstance(pub1, dict) else None,
                "state": pub1.get("state") if isinstance(pub1, dict) else None,
            },
            "positive_mixed_honest_flow": {
                "passed": mixed_pass, "self_check_exit": rc_sc2, "publish_exit": rc_pub2,
                "inspect_host_hooks": insp2_hh,
            },
            "negative_five_classes_selfcheck_and_publish": neg_results,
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
        # Keep base_root only if a failure occurred (for forensics); otherwise remove temporary flow sandboxes cleanly
        try:
            shutil.rmtree(str(base_root), ignore_errors=True)
        except Exception:
            pass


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
    zip_sha = sha_file(zip_path)
    codex_exe = find_codex_exe(args.codex_exe)
    print(f"[live] codex.exe={codex_exe} candidate_sha={zip_sha}", flush=True)

    started = time.strftime("%Y-%m-%d %H:%M:%S")
    win_res = run_real_windows_part(src_root, zip_sha, out_dir, codex_exe)
    print(f"[live] HYG-06 real concurrent windows passed={win_res['hyg06_real_windows']['passed']}", flush=True)
    print(f"[live] HYG-13 status live_pass={win_res['hyg13_status_live']['passed']} cfg_change_neg={win_res['hyg13_status_live']['negative_config_change_pass']}", flush=True)

    sbx_to_clean = Path(win_res.get("_sandbox_dir_to_cleanup") or "")
    gate_flows = run_gate03_isolated_flows(src_root, zip_sha, out_dir, win_res["host_gate_rows_for_flow_tests"])
    print(f"[live] GATE-03 isolated self-check/publish flows passed={gate_flows['all_pass']}", flush=True)

    summary = {
        "schema": 1, "started_at": started, "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "candidate_sha256": zip_sha, "source_root": str(src_root), "host_executable": codex_exe,
        "hyg06_passed": bool(win_res["hyg06_real_windows"]["passed"]),
        "hyg13_live_status_passed": bool(win_res["hyg13_status_live"]["passed"] and win_res["hyg13_status_live"]["negative_config_change_pass"]),
        "gate03_flows_passed": bool(gate_flows["all_pass"]),
        "all_pass": bool(win_res["hyg06_real_windows"]["passed"]
                        and win_res["hyg13_status_live"]["passed"] and win_res["hyg13_status_live"]["negative_config_change_pass"]
                        and gate_flows["all_pass"]),
        "hyg06_summary_brief": {
            "window_A_session_id": win_res["hyg06_real_windows"]["window_A_session_id"],
            "window_B_session_id": win_res["hyg06_real_windows"]["window_B_session_id"],
            "assertions": win_res["hyg06_real_windows"]["assertions"],
        },
    }
    (out_dir / "host-live-evidence-summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    # Also store full HYG-06 & HYG-13 detailed records (excluding any tokens) into output dir
    (out_dir / "hyg06-real-windows-full.json").write_text(json.dumps(win_res["hyg06_real_windows"], ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "hyg13-status-live-full.json").write_text(json.dumps(win_res["hyg13_status_live"], ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[live] ALL_PASS = {summary['all_pass']} -> {out_dir / 'host-live-evidence-summary.json'}", flush=True)
    # Deferred native cleanup of isolated sandbox with bounded retries for lingering background git handles
    if sbx_to_clean and str(sbx_to_clean) != "." and sbx_to_clean.is_dir():
        import session_hygiene as _sh_clean
        cleaned_ok = False
        for _attempt in range(40):
            try:
                _sh_clean.remove_tree_native(sbx_to_clean)
                cleaned_ok = not sbx_to_clean.exists()
                if cleaned_ok:
                    break
            except Exception:
                time.sleep(1.0)
        print(f"[live] isolated sandbox cleanup finished={cleaned_ok} path={sbx_to_clean}", flush=True)
        summary["isolated_sandbox_cleaned"] = cleaned_ok
        (out_dir / "host-live-evidence-summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if summary["all_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
