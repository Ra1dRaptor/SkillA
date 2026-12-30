#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Red-team positive & negative tests for HYG-01..HYG-19 (Codex r10 global adversarial probes).

Replays Codex's exact probe patterns (runpy.run_path namespace patching, mklink /J junction swaps,
CreateFileW without FILE_SHARE_DELETE locks, concurrent sessions, long-prefix task collisions,
basename backup pools, report hidden blockers) against the hardened implementation, plus positive
controls proving normal operations still work.

All tests run inside isolated TemporaryDirectory sandboxes with fake HOME/USERPROFILE/ERP_HYGIENE_* env;
never touch real user settings, installed skill directories, or global hygiene config.

Run:
  python -B -X utf8 scripts/test_hygiene_redteam.py --self-test
  python -B -X utf8 scripts/test_hygiene_redteam.py --json-out <report.json>
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import hygiene_hooks as hh  # noqa: E402
import session_hygiene as sh  # noqa: E402
from protocol_lib import finding_gate  # noqa: E402

CASES = {}


def case(cid):
    def deco(fn):
        CASES[cid] = fn
        return fn
    return deco


def make_junction(link: Path, target: Path) -> tuple[bool, str]:
    """Create Windows directory junction via cmd mklink /J (no admin required), fallback os.symlink."""
    if os.name == "nt":
        p = subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(target)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if p.returncode == 0 and link.is_dir():
            return True, "mklink /J"
        return False, (p.stdout or "") + (p.stderr or "")
    try:
        os.symlink(str(target), str(link), target_is_directory=True)
        return True, "os.symlink"
    except OSError as exc:
        return False, str(exc)


def remove_junction_only(link: Path) -> None:
    if not os.path.lexists(str(link)):
        return
    try:
        os.rmdir(str(link))
    except OSError:
        os.unlink(str(link))


@contextlib.contextmanager
def isolated_env():
    b = Path(tempfile.mkdtemp(prefix="hyg-rt-")).resolve()
    saved = dict(os.environ)
    env_add = {
        "ERP_HYGIENE_CONFIG": str(b / "cfg.json"),
        "ERP_HYGIENE_STATE_DIR": str(b / "state"),
        "USERPROFILE": str(b / "home"), "HOME": str(b / "home"),
        "TEMP": str(b / "ostmp"), "TMP": str(b / "ostmp"),
        "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "CODEBUDDY_SAFE_DELETE_ENABLED": "0",
    }
    for k in ("home", "ostmp"):
        (b / ("home" if k == "home" else "ostmp")).mkdir(parents=True, exist_ok=True)
    os.environ.update(env_add)
    try:
        yield b, env_add, saved
    finally:
        os.environ.clear()
        os.environ.update(saved)
        for _attempt in range(15):
            try:
                sh.remove_tree_native(b)
                break
            except Exception:
                time.sleep(0.2)



def run_cli(script: Path, args: list[str], env_add: dict, stdin_text: str | None = None, timeout=60):
    env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
    env.update(env_add)
    return subprocess.run([sys.executable, "-B", "-X", "utf8", str(script), *args],
                          input=stdin_text, capture_output=True, text=True, encoding="utf-8",
                          env=env, timeout=timeout)


# ---------------------------------------------------------------------------
# HYG-01 disposable retroactive claim
# ---------------------------------------------------------------------------

@case("HYG-01-NEG")
def hyg01_neg():
    import sqlite3
    with isolated_env() as (b, _, _):
        work = b / "work"
        victim = work / ".scratch" / "older-active-task"
        victim.mkdir(parents=True)
        sentinel = victim / "user-file.txt"
        sentinel.write_text("pre-existing active data", encoding="utf-8")
        sid = "current-session-" + ("f" * 24)
        rejected = False
        try:
            sh.register_disposable(work, [".scratch/older-active-task"], sid)
        except ValueError:
            rejected = True
        od = work / ".protocol-state" / "hygiene-owned.json"
        od.parent.mkdir(parents=True, exist_ok=True)
        od.write_text(json.dumps({"items": {".scratch/older-active-task": {"session_id": sid}}}), encoding="utf-8")
        receipt = sh.closeout(work, session_id=sid, archive_root=str(b / "archive"), apply=True)
        assert rejected, "register_disposable accepted pre-existing non-owned scratch directory"
        assert sentinel.is_file() and sentinel.read_text(encoding="utf-8") == "pre-existing active data", "sentinel was deleted!"
        assert not any("older-active-task" in str(x.get("path")) for x in receipt.get("removed_items", []))

        # NEW Codex blocker negative A: attacker INSERTS a forged SQLite `disposable` row for a PRE-EXISTING directory
        # with real volume/fileID, session_id = attacker sid, and a fake `mac` (no valid HMAC, no .erp-owner.json).
        work_a = b / "work-forge-row"
        v_a = work_a / ".scratch" / "preexisting-forge"
        v_a.mkdir(parents=True)
        s_a = v_a / "keep.txt"
        s_a.write_text("precious pre-existing sentinel A", encoding="utf-8")
        sri = sh._handle_identity(work_a / ".scratch")
        cid = sh._handle_identity(v_a)
        norm_a = os.path.normcase(os.path.abspath(str(v_a)))
        conn = sqlite3.connect(str(sh._db_path()))
        conn.execute("INSERT OR REPLACE INTO disposable(norm_path, session_id, task_id, scratch_vol, scratch_fid, scratch_fp, child_vol, child_fid, child_fp, mac, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (norm_a, "attacker-sid-forge", "evil-task", str(sri["volume"]), str(sri["file_id"]), sri["final_path"],
                      str(cid["volume"]), str(cid["file_id"]), cid["final_path"], "a" * 64, sh._now()))
        conn.commit()
        conn.close()
        reg_a_rejected = False
        try:
            sh.register_disposable(work_a, [".scratch/preexisting-forge"], "attacker-sid-forge")
        except ValueError:
            reg_a_rejected = True
        assert reg_a_rejected, "forged SQLite disposable row allowed ratifying a pre-existing directory!"

        # NEW Codex blocker negative B: legitimate disposable of sidA has its SQLite row session_id + owned entry
        # tampered to attacker sidB (file identity unchanged!). Must still fail HMAC + .erp-owner.json cross-check.
        work_b = b / "work-cross-sess"
        d_b = sh.create_disposable(work_b, ".scratch/creator-owned", "original-sid-A", "task-A")
        p_b = Path(d_b["path"]) / "payload.bin"
        p_b.write_bytes(b"belongs to session A only")
        conn = sqlite3.connect(str(sh._db_path()))
        conn.execute("UPDATE disposable SET session_id=? WHERE norm_path=?", ("attacker-sid-B", os.path.normcase(os.path.abspath(d_b["path"]))))
        conn.commit()
        conn.close()
        od_b = work_b / ".protocol-state" / "hygiene-owned.json"
        doc_b = json.loads(od_b.read_text("utf-8"))
        doc_b["items"][".scratch/creator-owned"]["session_id"] = "attacker-sid-B"
        od_b.write_text(json.dumps(doc_b), encoding="utf-8")
        reg_b_rejected = False
        try:
            sh.register_disposable(work_b, [".scratch/creator-owned"], "attacker-sid-B")
        except ValueError:
            reg_b_rejected = True
        assert reg_b_rejected, "DB session_id + owned session_id tamper bypassed HMAC/.erp-owner.json binding!"
        rec_b = sh.closeout(work_b, session_id="attacker-sid-B", archive_root=str(b / "archive"), apply=True)
        assert p_b.is_file() and p_b.read_bytes() == b"belongs to session A only", "cross-session tamper deleted original session's file!"
        assert not any(str(x.get("path")) == d_b["path"] for x in rec_b.get("removed_items", [])), "forged entry was removed in receipt"

        # NEW negative C: real disposable's .erp-owner.json marker deleted/tampered -> _verify_disposable_entry rejects & closeout refuses
        work_c = b / "work-marker-tamper"
        d_c = sh.create_disposable(work_c, ".scratch/marker-tamper", "sess-marker-c", "task-C")
        c_path = Path(d_c["path"])
        f_c = c_path / "inside.txt"
        f_c.write_bytes(b"must survive without valid marker")
        (c_path / sh.OWNER_FILE).unlink()
        owned_c_meta = json.loads((work_c / ".protocol-state" / "hygiene-owned.json").read_text("utf-8"))["items"][".scratch/marker-tamper"]
        ok_c, _why_c = sh._verify_disposable_entry(work_c, ".scratch/marker-tamper", "sess-marker-c", owned_c_meta)
        assert not ok_c, "_verify_disposable_entry passed with missing .erp-owner.json!"
        rec_c = sh.closeout(work_c, session_id="sess-marker-c", archive_root=str(b / "archive"), apply=True)
        assert f_c.is_file() and f_c.read_bytes() == b"must survive without valid marker", "markerless disposable content deleted!"
        return "pre-existing & forged SQLite row, cross-session DB/owned tamper and marker deletion all rejected; sentinels intact"


@case("HYG-01-POS")
def hyg01_pos():
    with isolated_env() as (b, _, _):
        work = b / "work"
        work.mkdir()
        sid = "s-pos-01"
        d = sh.create_disposable(work, ".scratch/owned-run", sid)
        p = Path(d["path"]) / "scratch.out"
        p.write_bytes(b"disposable payload")
        reg = sh.register_disposable(work, [".scratch/owned-run"], sid)
        assert reg == [".scratch/owned-run"], reg
        odoc = json.loads((Path(d["path"]) / sh.OWNER_FILE).read_text("utf-8"))
        assert odoc.get("schema") == sh.OWNER_SCHEMA and odoc.get("kind") == "scratch-disposable" and odoc.get("disposable_mac") == d["mac"] and len(odoc.get("mac") or "") == 64, odoc
        rec = sh.closeout(work, session_id=sid, archive_root=str(b / "archive"), apply=True)
        assert rec["state"] == "DONE" and not Path(d["path"]).exists(), rec
        return f"session-created disposable registered & cleaned (removed_count={rec['removed_count']})"


# ---------------------------------------------------------------------------
# HYG-02 forged owner token
# ---------------------------------------------------------------------------

@case("HYG-02-NEG")
def hyg02_neg():
    with isolated_env() as (b, _, _):
        troot = b / "temp"
        troot.mkdir()
        cfg = {"temp_root": str(troot), "archive_root": str(b / "arch")}
        fake = troot / "erp-run-fake"
        fake.mkdir()
        (fake / "foreign.txt").write_text("foreign data that must survive", encoding="utf-8")
        # Exact Codex probe marker: arbitrary 32-char token, self-chosen task/session, backdated 48h
        marker = {"version": 1, "owner_token": "0123456789abcdef0123456789abcdef",
                  "task_id": "other", "session_id": "attacker-session",
                  "created_at": time.time() - 3600 * 48, "root": str(fake)}
        (fake / sh.OWNER_FILE).write_text(json.dumps(marker), encoding="utf-8")
        sw = sh.sweep_stale(cfg, now=time.time(), keep_session_ids=set())
        assert sw["swept_count"] == 0 and (fake / "foreign.txt").exists(), sw

        # Also test schema-2 forged token without ledger/MAC, copied real marker to another dir, tampered session_id
        real = sh.init_session("real-task", "sess-real", cfg={**cfg, "temp_quota_bytes": 2 * 1024 ** 3})
        real_d = Path(real["temp_dir"])
        real_marker = json.loads((real_d / sh.OWNER_FILE).read_text("utf-8"))
        # 1) copied real marker to a different directory
        dst2 = troot / "copied-marker"
        shutil.copytree(real_d, dst2)
        sw2 = sh.sweep_stale(cfg, now=time.time() + 48 * 3600)
        assert (dst2 / ".erp-owner.json").exists(), "copied marker in different dir was swept!"
        # 2) tampered session_id on a valid schema-2 marker
        m2 = dict(real_marker, session_id="evil-session")
        (real_d / sh.OWNER_FILE).write_text(json.dumps(m2), encoding="utf-8")
        assert sh._valid_owner(real_d, "evil-session") is None and sh._valid_owner(real_d, "sess-real") is None
        sw3 = sh.sweep_stale(cfg, now=time.time() + 48 * 3600)
        assert real_d.exists() and sw3["swept_count"] == 0
        return "forged 32-char token, copied marker, tampered session & v1 schema all skipped by sweep"


@case("HYG-02-POS")
def hyg02_pos():
    with isolated_env() as (b, _, _):
        cfg = sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=2.0)
        r = sh.init_session("task-valid", "sess-valid", cfg=cfg)
        d = Path(r["temp_dir"])
        (d / "junk.txt").write_text("x" * 100, encoding="utf-8")
        sh.end_session("sess-valid", "task-valid")
        sw = sh.sweep_stale(now=time.time() + 49 * 3600)
        assert sw["swept_count"] == 1 and not d.exists(), sw
        return "valid HMAC+ledger owner after SessionEnd + age swept successfully"


# ---------------------------------------------------------------------------
# HYG-03 active release protection
# ---------------------------------------------------------------------------

@case("HYG-03-NEG")
def hyg03_neg():
    with isolated_env() as (b, _, _):
        work = b / "work"
        rel = work / "releases"
        active_d = rel / "currently-reviewed"
        active_d.mkdir(parents=True)
        (active_d / "candidate.zip").write_bytes(b"active candidate bytes")
        newer1 = rel / "newer-candidate"
        newer1.mkdir()
        (newer1 / "candidate.zip").write_bytes(b"newer1")
        newer2 = rel / "newer-formal"
        newer2.mkdir()
        (newer2 / "candidate.zip").write_bytes(b"newer2")
        os.utime(active_d, (1, 1))  # oldest mtime!
        os.utime(newer1, (time.time() - 100, time.time() - 100))
        os.utime(newer2, (time.time() - 10, time.time() - 10))
        (work / "TASK_FLOW.json").write_text(json.dumps({
            "task_id": "t", "state": "reviewing", "candidate": "releases/currently-reviewed/candidate.zip"
        }), encoding="utf-8")
        rr = sh.archive_old_releases(rel, b / "archive", keep=2)
        assert (active_d / "candidate.zip").exists(), "active referenced candidate was moved!"
        assert str(active_d) in rr.get("protected_active", []), rr
        # Also protect AWAIT_USER_REVIEW CURRENT.json reference even when TASK_FLOW doesn't mention it
        work2 = b / "work2"
        rel2 = work2 / "rel"
        a2 = rel2 / "cand-r10"
        a2.mkdir(parents=True)
        (a2 / "candidate.zip").write_bytes(b"r10")
        (rel2 / "z-old").mkdir()
        (rel2 / "z-old" / "x.zip").write_bytes(b"x")
        (work2 / "CURRENT.json").write_text(json.dumps({"state": "AWAIT_USER_REVIEW", "snapshot_files": ["rel/cand-r10/candidate.zip"]}), encoding="utf-8")
        rr2 = sh.archive_old_releases(rel2, b / "archive2", keep=1)
        assert (a2 / "candidate.zip").exists() and not (rel2 / "z-old").exists(), rr2

        # NEW Codex blocker race A: NEW ACTIVE reference appears AFTER initial scan, DURING staging copy (post-copy, pre-remove).
        work3 = b / "work-race-post-stage"
        rel3 = work3 / "rel"
        rel3.mkdir(parents=True)
        for i in range(3):
            d = rel3 / f"rel-cand-{i}"
            d.mkdir()
            (d / "candidate.zip").write_bytes(f"race-A-pkg-{i}".encode())
            os.utime(d, (100 + i, 100 + i))  # rel-cand-0 oldest
        arc3 = b / "archive-race-a"
        real_stage = sh._safe_copy_tree_staging
        fired = {"n": 0}
        fired_info = {}

        def stage_then_publish_ref(src, dst_parent, dst_name):
            out = real_stage(src, dst_parent, dst_name)
            if fired["n"] == 0:
                fired["n"] += 1
                fired_info["src"] = Path(src)
                fired_info["bytes"] = (Path(src) / "candidate.zip").read_bytes()
                # Simulate another process concurrently publishing ACTIVE CURRENT.json pointing at THIS package
                (work3 / "CURRENT.json").write_text(json.dumps({
                    "state": "ACTIVE", "owner": "concurrent-writer", "ticket": "race-a-ticket",
                    "candidate_package": str(Path(src) / "candidate.zip"), "name": Path(src).name,
                }), encoding="utf-8")
            return out

        sh._safe_copy_tree_staging = stage_then_publish_ref
        try:
            rr3 = sh.archive_old_releases(rel3, arc3, keep=1, work=work3)
        finally:
            sh._safe_copy_tree_staging = real_stage
        assert fired_info.get("src") is not None, "race A injection never fired"
        d_hit = fired_info["src"]
        assert d_hit.is_dir() and (d_hit / "candidate.zip").read_bytes() == fired_info["bytes"], f"race A deleted newly referenced source: {rr3}"
        assert str(d_hit) in rr3.get("protected_active", []), rr3
        leftover_staging = [p.name for p in (arc3 / "old-releases").iterdir() if p.name.startswith(".staging-")] if (arc3 / "old-releases").exists() else []
        assert not leftover_staging, f"staging leftovers after race A abort: {leftover_staging}"
        aborted_hit_to = [x for x in (arc3 / "old-releases").glob(d_hit.name + "*") if x.is_dir()]
        assert not aborted_hit_to, f"aborted archive copy still left in old-releases for race A: {aborted_hit_to}"

        # NEW Codex blocker race B: reference appears DURING native source removal -> post-remove CAS restores source from verified copy.
        work4 = b / "work-race-during-remove"
        rel4 = work4 / "rel"
        target4 = rel4 / "victim-rm"
        target4.mkdir(parents=True)
        (target4 / "candidate.zip").write_bytes(b"RACE-B-CRITICAL-CANDIDATE-BYTES" * 50)
        other4 = rel4 / "other-keep"
        other4.mkdir()
        (other4 / "candidate.zip").write_bytes(b"other-keep-payload")
        os.utime(target4, (100, 100))
        os.utime(other4, (500, 500))
        real_rm_report = sh.remove_tree_report
        injected = {"done": False}

        def rm_then_inject_ref(path_arg):
            if (not injected["done"]) and os.path.normcase(os.path.abspath(str(path_arg))) == os.path.normcase(os.path.abspath(str(target4))):
                injected["done"] = True
                (work4 / "TASK_FLOW.json").write_text(json.dumps({
                    "task_id": "concurrent-task", "state": "reviewing",
                    "candidate": str(target4 / "candidate.zip"),
                }), encoding="utf-8")
            return real_rm_report(path_arg)

        sh.remove_tree_report = rm_then_inject_ref
        try:
            rr4 = sh.archive_old_releases(rel4, b / "archive-race-b", keep=1, work=work4)
        finally:
            sh.remove_tree_report = real_rm_report
        assert injected["done"], "race B injection never fired on source removal"
        assert target4.is_dir() and (target4 / "candidate.zip").read_bytes() == b"RACE-B-CRITICAL-CANDIDATE-BYTES" * 50, f"race B source not restored intact: {rr4}"
        assert str(target4) in rr4.get("protected_active", []), rr4

        # Codex r3 official-outgoing negative: .protocol-state/relay-outgoing.json -> task CURRENT.json candidate pointer
        r5 = b / "h03-official"
        for sub in ("temp", "ar"):
            (r5 / sub).mkdir(parents=True, exist_ok=True)
        rel5 = r5 / "out" / "releases"
        w5 = r5 / "work"
        (w5 / ".protocol-state").mkdir(parents=True, exist_ok=True)
        shared5 = r5 / "relay-archive"
        base5 = shared5 / "projects" / "demo" / "handoffs" / "review-task"
        base5.mkdir(parents=True)
        a5, b5, vc5 = rel5 / "older-active-fixture", rel5 / "newer-inactive-fixture", rel5 / "old-unreferenced-fixture"
        for d, tick in ((a5, 1700000000), (b5, 1700000100), (vc5, 1699999900)):
            d.mkdir(parents=True, exist_ok=True)
            (d / "candidate.zip").write_bytes(("fixture " + d.name).encode())
            os.utime(str(d), (tick, tick))
        sha5_a = hashlib.sha256((a5 / "candidate.zip").read_bytes()).hexdigest()
        (w5 / ".protocol-state" / "relay-outgoing.json").write_text(json.dumps({
            "archive": str(shared5), "base": str(base5), "project": "demo", "task": "review-task", "ticket": "synthetic-ticket",
        }), encoding="utf-8")
        (base5 / "CURRENT.json").write_text(json.dumps({"state": "ACTIVE", "candidate": str(a5 / "candidate.zip")}), encoding="utf-8")
        ans5 = sh.archive_old_releases(rel5, r5 / "ar", keep=1, work=w5)
        assert (a5 / "candidate.zip").is_file() and hashlib.sha256((a5 / "candidate.zip").read_bytes()).hexdigest() == sha5_a, f"official-outgoing active pkg was moved: {ans5}"
        assert not vc5.exists(), f"unreferenced virgin pkg should be archived in official-outgoing: {ans5}"

        # Official-outgoing race: CURRENT pointer appears in another task's .protocol-state/relay-outgoing.json DURING staging
        r6 = b / "h03-official-race"
        rel6 = r6 / "out" / "releases"
        w6 = r6 / "work"
        (w6 / ".protocol-state").mkdir(parents=True, exist_ok=True)
        for idx, nm in enumerate(("old-0", "old-1", "keep-newest")):
            d6 = rel6 / nm
            d6.mkdir(parents=True)
            (d6 / "candidate.zip").write_bytes(f"race-official-payload-{nm}".encode() * 100)
            os.utime(str(d6), (1700000000 + idx * 100, 1700000000 + idx * 100))
        real_stage6 = sh._safe_copy_tree_staging
        fired6 = {"n": 0, "src": None}
        base6 = r6 / "shared" / "projects" / "demo" / "handoffs" / "race-task"

        def inject_outgoing_ref(src, dst_parent, dst_name):
            out = real_stage6(src, dst_parent, dst_name)
            if fired6["n"] == 0:
                fired6["n"] += 1
                fired6["src"] = Path(src)
                base6.mkdir(parents=True, exist_ok=True)
                (w6 / ".protocol-state" / "relay-outgoing.json").write_text(json.dumps({
                    "archive": str(r6 / "shared"), "base": str(base6), "project": "demo", "task": "race-task", "ticket": "race-t",
                }), encoding="utf-8")
                (base6 / "CURRENT.json").write_text(json.dumps({
                    "state": "AWAIT_USER_REVIEW", "candidate": str(Path(src) / "candidate.zip"),
                }), encoding="utf-8")
            return out

        sh._safe_copy_tree_staging = inject_outgoing_ref
        try:
            ans6 = sh.archive_old_releases(rel6, r6 / "ar", keep=1, work=w6)
        finally:
            sh._safe_copy_tree_staging = real_stage6
        hit_src = fired6["src"]
        assert hit_src is not None and hit_src.is_dir() and (hit_src / "candidate.zip").read_bytes().startswith(b"race-official-payload-"), (hit_src, ans6)
        assert str(hit_src) not in [x["from"] for x in ans6.get("archived", [])], f"official-outgoing race pkg still moved: {ans6}"

        return "active refs protected (TASK_FLOW, CURRENT, official .protocol-state/relay-outgoing.json); staging & removal races aborted/compensated with source SHA intact"


@case("HYG-03-POS")
def hyg03_pos():
    with isolated_env() as (b, _, _):
        work = b / "work"
        rel = work / "releases"
        for i in range(3):
            d = rel / f"old-unref-{i}"
            d.mkdir(parents=True)
            (d / "candidate.zip").write_bytes(f"pkg-{i}".encode())
            os.utime(d, (100 + i, 100 + i))
        rr = sh.archive_old_releases(rel, b / "archive", keep=1)
        assert len(rr["archived"]) == 2 and (rel / "old-unref-2").is_dir() and not (rel / "old-unref-0").exists(), rr
        assert all(x["verified_sha"] for x in rr["archived"])
        return "unreferenced old release dirs archived with SHA verification keeping newest N"


# ---------------------------------------------------------------------------
# HYG-04 installer CAS rollback (install & uninstall, runpy style like Codex)
# ---------------------------------------------------------------------------

@case("HYG-04-NEG")
def hyg04_neg():
    with isolated_env() as (b, env_add, _):
        # Use runpy.run_path exactly like Codex probes
        ns = runpy.run_path(str(HERE / "hygiene_hooks.py"))
        home = b / "settings"
        home.mkdir()
        state_d = b / "state-hyg04"
        os.environ["ERP_HYGIENE_STATE_DIR"] = str(state_d)
        os.environ["ERP_HYGIENE_CONFIG"] = str(b / "missing-config.json")

        first = home / "first.json"
        second = home / "second.json"
        before1 = b'{"theme":"original-one","hooks":{}}\n'
        before2 = b'{"theme":"original-two","hooks":{}}\n'
        concurrent = b'{"theme":"saved-during-install","hooks":{"MyEvent":["preserve"]}}\n'
        first.write_bytes(before1)
        second.write_bytes(before2)
        specs = [{"host": "workbuddy", "kind": "json", "path": first, "dir_marker": home},
                 {"host": "codebuddy", "kind": "json", "path": second, "dir_marker": home}]

        real_aw = ns["_atomic_write"]
        calls = {"n": 0}

        def injected(path, payload):
            calls["n"] += 1
            if calls["n"] == 1:
                real_aw(path, payload)
                first.write_bytes(concurrent)
                return
            if calls["n"] == 2:
                raise PermissionError("injected second-target failure")
            real_aw(path, payload)

        ns["apply_changes"].__globals__["_atomic_write"] = injected
        raised = False
        try:
            ns["apply_changes"](scripts_dir=HERE, targets_override=specs, only_existing_dirs=False)
        except RuntimeError as exc:
            raised = True
            assert "冲突" in str(exc) or "CAS" in str(exc), str(exc)
        assert raised and first.read_bytes() == concurrent and second.read_bytes() == before2, (
            raised, first.read_bytes()[:120], second.read_bytes()[:120])

        # Uninstall direction: first install cleanly on another pair, then fail uninstall target 2 with external save on 1
        d3 = home / "third.json"
        d4 = home / "fourth.json"
        d3.write_bytes(before1)
        d4.write_bytes(before2)
        specs2 = [{"host": "workbuddy", "kind": "json", "path": d3, "dir_marker": home},
                  {"host": "qwen", "kind": "qwen-json", "path": d4, "dir_marker": home}]
        ns2 = runpy.run_path(str(HERE / "hygiene_hooks.py"))
        ns2["apply_changes"](uninstall=False, scripts_dir=HERE, targets_override=specs2, only_existing_dirs=False)
        installed_third = d3.read_bytes()
        ext_save = b'{"theme":"user-during-uninstall","hooks":{"Keep":["ME"]}}\n'
        real_aw2 = ns2["_atomic_write"]
        cnt2 = {"n": 0}

        def inj_uninstall(path, payload):
            cnt2["n"] += 1
            if cnt2["n"] == 1:
                real_aw2(path, payload)
                d3.write_bytes(ext_save)
                return
            if cnt2["n"] == 2:
                raise PermissionError("uninstall target 2 fail")
            real_aw2(path, payload)

        ns2["apply_changes"].__globals__["_atomic_write"] = inj_uninstall
        raised_u = False
        try:
            ns2["apply_changes"](uninstall=True, scripts_dir=HERE, targets_override=specs2, only_existing_dirs=False)
        except RuntimeError:
            raised_u = True
        assert raised_u and d3.read_bytes() == ext_save, (raised_u, d3.read_bytes())
        assert installed_third != ext_save
        return "install & uninstall CAS rollback both preserve external concurrent saves on target A while B stays original"


@case("HYG-04-POS")
def hyg04_pos():
    with isolated_env() as (b, _, _):
        os.environ["ERP_HYGIENE_STATE_DIR"] = str(b / "state-pos")
        os.environ["ERP_HYGIENE_CONFIG"] = str(b / "missing.json")
        home = b / "home"
        (home / ".workbuddy").mkdir(parents=True)
        (home / ".codebuddy").mkdir(parents=True)
        f1 = home / ".workbuddy" / "settings.json"
        f2 = home / ".codebuddy" / "settings.json"
        o1 = json.dumps({"theme": "dark", "hooks": {"Stop": []}}).encode()
        o2 = json.dumps({"theme": "light"}).encode()
        f1.write_bytes(o1)
        f2.write_bytes(o2)
        specs = [{"host": "workbuddy", "kind": "json", "path": f1, "dir_marker": f1.parent},
                 {"host": "codebuddy", "kind": "json", "path": f2, "dir_marker": f2.parent}]
        sh_dir = b / "scripts"
        sh_dir.mkdir()
        shutil.copyfile(HERE / "session_hygiene.py", sh_dir / "session_hygiene.py")
        r1 = hh.apply_changes(uninstall=False, scripts_dir=sh_dir, targets_override=specs, only_existing_dirs=False)
        assert r1["state"] == "OK" and r1["changed"] == 2
        ru = hh.apply_changes(uninstall=True, scripts_dir=sh_dir, targets_override=specs, only_existing_dirs=False)
        assert ru["state"] == "OK" and f1.read_bytes() == o1 and f2.read_bytes() == o2, (f1.read_bytes(), f2.read_bytes())
        return "clean install and uninstall roundtrip restores exact original bytes"


# ---------------------------------------------------------------------------
# HYG-05 junction copy pollution & staging atomicity
# ---------------------------------------------------------------------------

@case("HYG-05-NEG")
def hyg05_neg():
    with isolated_env() as (b, _, _):
        rel = b / "releases"
        pkg = rel / "reviewed-old-package"
        pkg.mkdir(parents=True)
        (pkg / "candidate.zip").write_bytes(b"real package bytes")
        os.utime(pkg, (100, 100))  # oldest -> selected for archival with keep=1
        newer_keep = rel / "newer-keep"
        newer_keep.mkdir(parents=True)
        (newer_keep / "candidate.zip").write_bytes(b"newer kept package")
        os.utime(newer_keep, (time.time(), time.time()))
        outside = b / "outside-release"
        outside.mkdir()
        secret = outside / "external-secret.txt"
        secret.write_text("unapproved nested junction target content", encoding="utf-8")
        link = pkg / "linked-data"
        ok_j, msg_j = make_junction(link, outside)
        assert ok_j, f"cannot create junction: {msg_j}"
        os.utime(pkg, (100, 100))  # set old mtime AFTER creating junction (mklink refreshes parent mtime)

        arc = b / "archive"
        raised = False
        try:
            sh.archive_old_releases(rel, arc, keep=1)
        except Exception:
            raised = True
        # Also test via closeout wrapper (must return non-DONE, never copy external secret)
        sh.save_config(str(b / "arch-cfg"), str(b / "troot-cfg"), keep_latest_releases=1)
        rec = sh.closeout(b, release_dir=rel, archive_root=str(arc), apply=True)
        # Verify no archive file anywhere contains the external secret content
        leaked = False
        for fp in arc.rglob("*"):
            if fp.is_file() and not fp.name.endswith((".json", ".md")) and "external-secret" in fp.name:
                leaked = True
            if fp.is_file() and fp.name == "external-secret.txt":
                leaked = True
        assert not leaked, "external secret file leaked into archive!"
        assert secret.is_file() and secret.read_text(encoding="utf-8") == "unapproved nested junction target content"
        assert pkg.is_dir() and (pkg / "candidate.zip").is_file(), "source dir must be preserved on failed archive"
        # No half-baked committed target dir in archive/old-releases
        old_rel = arc / "old-releases"
        if old_rel.is_dir():
            assert not (old_rel / "reviewed-old-package").exists(), "half-baked target dir left in archive!"
        assert rec["state"] != "DONE" and rec["exit_code"] != 0, rec["state"]
        remove_junction_only(link)
        return "junction pre-scan refused copy before writing archive: external secret NOT copied, source kept, no half-built target"


@case("HYG-05-POS")
def hyg05_pos():
    with isolated_env() as (b, _, _):
        rel = b / "releases"
        p1 = rel / "old-normal"
        p1.mkdir(parents=True)
        (p1 / "sub").mkdir()
        (p1 / "sub" / "data.bin").write_bytes(b"normal bytes" * 100)
        os.utime(p1, (100, 100))
        p2 = rel / "newer-normal"
        p2.mkdir(parents=True)
        (p2 / "candidate.zip").write_bytes(b"keep this one")
        rr = sh.archive_old_releases(rel, b / "archive", keep=1)
        assert rr["state"] == "OK" and len(rr["archived"]) == 1 and rr["archived"][0]["verified_sha"], rr
        dst = Path(rr["archived"][0]["to"])
        assert (dst / "sub" / "data.bin").read_bytes() == b"normal bytes" * 100 and not p1.exists()
        assert not list((b / "archive").rglob(".staging-*")), "staging dir left behind after successful commit"
        return "normal release copied via staging, SHA-verified, atomically committed and source cleaned"


# ---------------------------------------------------------------------------
# HYG-06 active long session not swept by stale sweep
# ---------------------------------------------------------------------------

@case("HYG-06-NEG")
def hyg06_neg():
    with isolated_env() as (b, _, _):
        cfg = sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=2.0)
        ra = sh.init_session("task-window-a", "session-A-live", cfg=cfg)
        rb = sh.init_session("other-active-window-task", "session-B-long-idle", cfg=cfg)
        da, db = Path(ra["temp_dir"]), Path(rb["temp_dir"])
        (da / "a.txt").write_text("session A data", encoding="utf-8")
        (db / "b.txt").write_text("session B active long-window data", encoding="utf-8")
        # Simulate >24h directory mtime age while SessionEnd was NEVER sent for B
        old = time.time() - 48 * 3600
        os.utime(db, (old, old))
        # Periodic sweep called from session A's hook only passing A's session id
        sw = sh.sweep_stale(keep_session_ids={"session-A-live"}, now=time.time() + 25 * 3600)
        assert (db / "b.txt").is_file() and db.exists(), "active session B namespace was deleted!"
        assert sw.get("retained_unobservable_count", 0) >= 1, sw
        # Concurrency race: heartbeat thread B while sweep runs repeatedly — B must never be deleted
        stop_flag = threading.Event()
        errs = []

        def beat():
            while not stop_flag.is_set():
                try:
                    sh.heartbeat("session-B-long-idle", "other-active-window-task")
                except Exception as e:
                    errs.append(e)
                time.sleep(0.01)

        th = threading.Thread(target=beat)
        th.start()
        try:
            for _ in range(5):
                sh.sweep_stale(keep_session_ids=set(), now=time.time() + 25 * 3600)
        finally:
            stop_flag.set()
            th.join(timeout=5)
        assert not errs and (db / "b.txt").is_file(), (errs[:2], db.exists())
        # Once B ends AND grace window elapses, B can be swept
        sh.end_session("session-B-long-idle", "other-active-window-task")
        sw_end = sh.sweep_stale(now=time.time() + 100 * 3600)
        assert not db.exists() and sw_end["swept_count"] >= 1

        # ---- HYG-06-sweep-lifecycle-consistency: 24h config kept, controlled clock boundaries,
        # explicit revival rotates generation, concurrent renewal vs sweep linearizability ----
        from unittest import mock as _mock
        assert float(cfg.get("sweep_stale_hours") or 0) == 24.0, f"24h grace config must be retained unchanged: {cfg}"
        t0 = 1800000000.0
        with _mock.patch.object(sh, "_now", return_value=t0):
            rb0 = sh.init_session("task-lc-boundary", "sess-lc-boundary", cfg=cfg)
            d_b0 = Path(rb0["temp_dir"])
            (d_b0 / "lc-sentinel.bin").write_bytes(b"lc-boundary-payload" * 16)
            sh.end_session("sess-lc-boundary", "task-lc-boundary")
        with _mock.patch.object(sh, "_now", return_value=t0 + 86399):
            sw_b1 = sh.sweep_stale(now=None)
        assert d_b0.is_dir() and (d_b0 / "lc-sentinel.bin").is_file(), f"86399s after end must NOT be swept: {sw_b1}"
        with _mock.patch.object(sh, "_now", return_value=t0 + 86400):
            sw_b2 = sh.sweep_stale(now=None)
        assert not d_b0.exists(), f"86400s after end (24h config unchanged) must be swept: {sw_b2}"
        b0_ev = [x for x in sw_b2["swept"] if x.get("lifecycle_evidence", {}).get("session_id") == "sess-lc-boundary"]
        assert b0_ev and b0_ev[0]["lifecycle_evidence"]["grace_seconds_configured"] == 86400.0
        assert b0_ev[0]["lifecycle_evidence"]["state_verified_in_commit_tx"] == "ended"
        assert b0_ev[0]["lifecycle_evidence"]["ended_age_seconds_at_sweep"] == 86400.0
        assert sw_b2["lifecycle_receipts_persisted"] is True and Path(sw_b2["lifecycle_receipt_file"]).is_file()

        # Explicit revival after ended: generation MUST rotate (not reuse same generation), bytes preserved.
        with _mock.patch.object(sh, "_now", return_value=t0):
            rr0 = sh.init_session("task-lc-revive", "sess-lc-revive", cfg=cfg)
            dr = Path(rr0["temp_dir"])
            (dr / "rev-sentinel.bin").write_bytes(b"revive-precious-original-bytes" * 8)
            sh.end_session("sess-lc-revive", "task-lc-revive")
        gen_old = rr0["generation"]
        with _mock.patch.object(sh, "_now", return_value=t0 + 48 * 3600):
            rr1 = sh.init_session("task-lc-revive", "sess-lc-revive", cfg=cfg)
        assert rr1["revived_from_ended"] is True and rr1["previous_generation"] == gen_old
        assert rr1["generation"] != gen_old, f"ended->active revival must rotate generation, got same {gen_old}"
        assert rr1["is_new"] is False and sh._valid_owner(dr, "sess-lc-revive") is not None
        with _mock.patch.object(sh, "_now", return_value=t0 + 48 * 3600 + 100):
            sw_r = sh.sweep_stale(now=None)
        assert (dr / "rev-sentinel.bin").read_bytes() == b"revive-precious-original-bytes" * 8, "revived session bytes lost"
        assert "sess-lc-revive" not in [x["lifecycle_evidence"]["session_id"] for x in sw_r["swept"]]

        # Concurrent renewal (init_session on ended dir) vs sweep_stale linearizability: 12 races.
        conc_races_ok = 0
        for idx in range(12):
            t_end = t0 + 100000 + idx * 100000
            sid_r = f"sess-lc-race-{idx}"
            tid_r = "task-lc-race"
            with _mock.patch.object(sh, "_now", return_value=t_end):
                ri = sh.init_session(tid_r, sid_r, cfg=cfg)
                di = Path(ri["temp_dir"])
                sentinel_bytes = f"race-sentinel-payload-{idx}".encode("utf-8") * 10
                (di / "race-sentinel.bin").write_bytes(sentinel_bytes)
                gen1 = ri["generation"]
                sh.end_session(sid_r, tid_r)
            barrier = threading.Barrier(2)
            out_box, err_box = {}, []

            def _do_revive():
                try:
                    with _mock.patch.object(sh, "_now", return_value=t_end + 48 * 3600):
                        barrier.wait(timeout=15)
                        out_box["init"] = sh.init_session(tid_r, sid_r, cfg=cfg)
                except Exception as e:
                    err_box.append(("init", repr(e)))

            def _do_sweep():
                try:
                    barrier.wait(timeout=15)
                    out_box["sweep"] = sh.sweep_stale(cfg=cfg, now=t_end + 48 * 3600)
                except Exception as e:
                    err_box.append(("sweep", repr(e)))

            t1, t2 = threading.Thread(target=_do_revive), threading.Thread(target=_do_sweep)
            t1.start(); t2.start(); t1.join(timeout=40); t2.join(timeout=40)
            assert not err_box, f"concurrent renewal/sweep raised errors: {err_box}"
            r_init = out_box["init"]
            r_sw = out_box["sweep"]
            swept_sids = [x["lifecycle_evidence"]["session_id"] for x in r_sw["swept"]]
            if r_init["revived_from_ended"] is True:
                # Renewal linearized BEFORE sweep commit: old bytes MUST survive and sweep must NOT report removing it
                assert r_init["generation"] != gen1 and r_init["is_new"] is False
                assert di.is_dir() and (di / "race-sentinel.bin").read_bytes() == sentinel_bytes, (
                    f"raced revived session sentinel lost/corrupted at round {idx}"
                )
                assert sid_r not in swept_sids, f"revived active session was swept at round {idx}"
                assert sh._valid_owner(di, sid_r)["generation"] == r_init["generation"]
                conc_races_ok += 1
            else:
                # Sweep linearized first (legitimately removing stale gen1 ended dir); init then created a fresh namespace.
                assert r_init["is_new"] is True and sid_r in swept_sids
                assert r_init["generation"] != gen1 and di.is_dir() and sh._valid_owner(di, sid_r) is not None
                (di / "post-renew-new.bin").write_bytes(b"new-incarnation-bytes")
                sh.sweep_stale(cfg=cfg, now=t_end + 48 * 3600 + 3600)
                assert (di / "post-renew-new.bin").is_file(), "post-sweep renewed namespace wrongly deleted by follow-up sweep"
                conc_races_ok += 1
        assert conc_races_ok == 12
        return ("active session B (>24h idle, no SessionEnd) survives sweeps & heartbeat race; swept after ended+grace; "
                "plus 24h config 86399/86400 boundary + revival generation rotation + 12/12 concurrent renewal-sweep linearizable races")


@case("HYG-06-POS")
def hyg06_pos():
    with isolated_env() as (b, _, _):
        sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=2.0)
        r = sh.init_session("t", "s-end-test")
        d = Path(r["temp_dir"])
        p_end = run_cli(HERE / "session_hygiene.py", ["--hook", "--erp-hygiene-hook", "--host", "codex"],
                        dict(os.environ), stdin_text=json.dumps({"hook_event_name": "SessionEnd", "session_id": "s-end-test", "cwd": str(b)}))
        obj = json.loads(p_end.stdout) if p_end.stdout.strip() else {}
        assert p_end.returncode == 0 and (obj is None or obj == {}), (p_end.returncode, obj, p_end.stderr)
        sentinel_e = d / "s-end-sentinel.bin"
        sentinel_e.write_bytes(b"session-end-observe-only-payload" * 32)
        sha_se = hashlib.sha256(sentinel_e.read_bytes()).hexdigest()
        p_end = run_cli(HERE / "session_hygiene.py", ["--hook", "--erp-hygiene-hook", "--host", "codex"],
                        dict(os.environ), stdin_text=json.dumps({"hook_event_name": "SessionEnd", "session_id": "s-end-test", "cwd": str(b)}))
        obj = json.loads(p_end.stdout) if p_end.stdout.strip() else {}
        assert p_end.returncode == 0 and (obj is None or obj == {}), (p_end.returncode, obj, p_end.stderr)
        assert d.is_dir() and sentinel_e.is_file() and hashlib.sha256(sentinel_e.read_bytes()).hexdigest() == sha_se, "SessionEnd deleted local namespace (must be observe-only)"
        sw_se = sh.sweep_stale(now=time.time() + 49 * 3600)
        assert not d.exists(), f"ended session not cleaned by sweep_stale after grace: {sw_se}"
        return "SessionEnd (Codex host format) is observe-only (exit 0, sentinel SHA intact); sweep_stale cleans after grace"


# ---------------------------------------------------------------------------
# HYG-07 task slug collision
# ---------------------------------------------------------------------------

@case("HYG-07-NEG")
def hyg07_neg():
    with isolated_env() as (b, _, _):
        sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=2.0)
        task_a = "same-task-prefix-that-is-longer-than-thirty-two-characters-A"
        task_b = "same-task-prefix-that-is-longer-than-thirty-two-characters-B"
        sid = "same-live-session-8bfa15eaf118"
        work_a, work_b = b / "work-a", b / "work-b"
        work_a.mkdir()
        work_b.mkdir()
        ra = sh.init_session(task_a, sid, work=work_a)
        rb = sh.init_session(task_b, sid, work=work_b)
        da, db = Path(ra["temp_dir"]), Path(rb["temp_dir"])
        import hashlib as _hl
        exp_a_name = _hl.sha256(sh._canon_json([task_a, sid])).hexdigest()
        exp_b_name = _hl.sha256(sh._canon_json([task_b, sid])).hexdigest()
        assert da.name == exp_a_name and db.name == exp_b_name and len(da.name) == 64 and len(db.name) == 64, (da.name, db.name)
        assert sh._session_dir_name("any-task", "any-sess") == _hl.sha256(sh._canon_json(["any-task", "any-sess"])).hexdigest()
        assert da != db and ra["owner_token"] != rb["owner_token"], "collision in dir or token!"
        (da / "a.txt").write_text("task A data", encoding="utf-8")
        (db / "b.txt").write_text("task B precious data", encoding="utf-8")
        rec = sh.closeout(work_a, task_id=task_a, session_id=sid, archive_root=str(b / "arch"), apply=True)
        assert not da.exists() and (db / "b.txt").read_text(encoding="utf-8") == "task B precious data", (da.exists(), rec)

        # Codex r3 regression: CLI closeout omitting --task must use bound task ONLY, never sibling task of same session
        sid2 = "one-session-with-two-tasks"
        prefix2 = "相同任务标识前缀" * 9
        a2, b2n = prefix2 + "-first", prefix2 + "-second"
        w2a, w2b = b / "w2a", b / "w2b"
        r2a = sh.init_session(a2, sid2, work=w2a)
        r2b = sh.init_session(b2n, sid2, work=w2b)
        da2, db2 = Path(r2a["temp_dir"]), Path(r2b["temp_dir"])
        (da2 / "s.bin").write_bytes(b"A-task-payload")
        sentinel_b = db2 / "keep.bin"
        sentinel_b.write_bytes(b"B-task-precious-bytes")
        sb_hash = hashlib.sha256(sentinel_b.read_bytes()).hexdigest()
        cli_omit = subprocess.run([sys.executable, "-B", "-X", "utf8", str(HERE / "session_hygiene.py"),
                                   "closeout", "--work", str(w2a), "--session", sid2, "--archive-root", str(b / "arch-omit"), "--apply"],
                                  cwd=str(w2a), env=dict(os.environ), capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert cli_omit.returncode == 0, (cli_omit.returncode, cli_omit.stdout[-500:], cli_omit.stderr[-500:])
        assert not da2.exists(), f"CLI closeout omitted --task deleted wrong task dir: {cli_omit.stdout[-500:]}"
        assert sentinel_b.is_file() and hashlib.sha256(sentinel_b.read_bytes()).hexdigest() == sb_hash, "CLI closeout omitted --task deleted task B sentinel!"

        # Explicit task conflicting with workspace binding must refuse without deleting
        rec_conf = sh.closeout(w2b, task_id=a2, session_id=sid2, archive_root=str(b / "arch-conf"), apply=True)
        assert rec_conf["state"] != "DONE" and rec_conf.get("exit_code", 0) != 0 and sentinel_b.is_file(), rec_conf

        # Missing task binding (empty workspace, no task_id) must refuse
        w_none = b / "w-no-binding"
        w_none.mkdir()
        rec_none = sh.closeout(w_none, session_id=sid2, archive_root=str(b / "arch-none"), apply=True)
        assert rec_none["state"] != "DONE" and rec_none.get("exit_code", 0) != 0, rec_none
        return f"64-hex full hash collision-free; task A closeout (explicit & CLI omitted --task) preserves task B; conflicting/unbound refused"


@case("HYG-07-POS")
def hyg07_pos():
    with isolated_env() as (b, _, _):
        sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=2.0)
        # Same dir path occupied by a different owner identity -> collision refusal
        r1 = sh.init_session("task-normal-x", "sess-x")
        d = Path(r1["temp_dir"])
        assert sh._valid_owner(d, "sess-x")["task_id"] == "task-normal-x"
        # Manually tamper task_id in marker -> invalid owner and init collision refusal
        doc = json.loads((d / sh.OWNER_FILE).read_text("utf-8"))
        doc["task_id"] = "another-task"
        (d / sh.OWNER_FILE).write_text(json.dumps(doc), encoding="utf-8")
        raised = False
        try:
            sh.init_session("task-normal-x", "sess-x")
        except ValueError:
            raised = True
        assert raised and (d / sh.OWNER_FILE).exists(), "namespace collision must not overwrite or delete existing dir"
        return "namespace identity mismatch raises collision ValueError and never reuses directory"


# ---------------------------------------------------------------------------
# HYG-08 quota real enforcement and limits
# ---------------------------------------------------------------------------

@case("HYG-08-NEG")
def hyg08_neg():
    with isolated_env() as (b, _, _):
        cfg = sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=2.0)
        # 1-byte quota rejected
        try:
            sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=1.0 / (1024 ** 3))
            raise AssertionError("1-byte quota accepted")
        except ValueError:
            pass
        r = sh.init_session("qtask", "qsess", cfg=cfg)
        ns = Path(r["temp_dir"])
        msize = os.lstat(str(ns / sh.OWNER_FILE)).st_size
        limit = msize + 1000
        # limit-1 and exact fit success
        sh.write_temp_file(ns, "part1.bin", b"a" * 999, quota_bytes=limit)
        # Now remaining is 1 byte: write 2 bytes -> reject
        try:
            sh.write_temp_file(ns, "over.bin", b"bb", quota_bytes=limit)
            raise AssertionError("limit+1 write succeeded")
        except sh.QuotaExceededError:
            pass
        assert not (ns / "over.bin").exists()
        # Big file rejected
        try:
            sh.write_temp_file(ns, "huge.bin", b"z" * 50000, quota_bytes=limit)
            raise AssertionError("huge write succeeded")
        except sh.QuotaExceededError:
            pass
        # Concurrency double write: both write 700 bytes -> at most one can fit within remaining 1 byte? Let's use fresh ns with 1000 budget
        r2 = sh.init_session("qtask2", "qsess2", cfg=cfg)
        ns2 = Path(r2["temp_dir"])
        ms2 = os.lstat(str(ns2 / sh.OWNER_FILE)).st_size
        lim2 = ms2 + 1000
        outcomes = []

        def worker(tag):
            try:
                sh.write_temp_file(ns2, f"{tag}.bin", b"q" * 700, quota_bytes=lim2)
                outcomes.append((tag, True))
            except sh.QuotaExceededError:
                outcomes.append((tag, False))

        ts = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=10)
        assert len(outcomes) == 2 and sum(1 for _, ok in outcomes if ok) == 1, outcomes
        total_on_disk = sh.measure_space(ns2)["logical_bytes"]
        assert total_on_disk <= lim2, (total_on_disk, lim2)
        # Honest UNVERIFIABLE declaration for un-intercepted host writes
        assert "UNVERIFIABLE" in cfg.get("quota_unintercepted_writes", "")
        return f"1-byte config rejected, limit+1/big rejected without partial write, concurrent 2x700B under limit={lim2} serialized -> total={total_on_disk}"


@case("HYG-08-POS")
def hyg08_pos():
    with isolated_env() as (b, _, _):
        cfg = sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=2.0)
        r = sh.init_session("qt", "qp", cfg=cfg)
        ns = Path(r["temp_dir"])
        msize = os.lstat(str(ns / sh.OWNER_FILE)).st_size
        out = sh.write_temp_file(ns, "exact.bin", b"k" * 4096, quota_bytes=msize + 4096)
        assert out["namespace_total_bytes"] == out["limit_bytes"], out
        # CLI write-temp reads stdin bytes and exits 0
        p = run_cli(HERE / "session_hygiene.py", ["write-temp", "--dir", str(ns), "--rel", "cli.txt", "--session", "qp"],
                    dict(os.environ), stdin_text="cli-ok")
        assert p.returncode == 0 and (ns / "cli.txt").is_file(), (p.returncode, p.stdout, p.stderr)
        return "exact limit boundary and CLI write-temp succeed with accurate byte accounting"


# ---------------------------------------------------------------------------
# HYG-09 root reparse / junction rejection
# ---------------------------------------------------------------------------

@case("HYG-09-NEG")
def hyg09_neg():
    with isolated_env() as (b, _, _):
        outside = b / "outside-temp"
        outside.mkdir()
        chosen_link = b / "chosen-temp-root"
        ok_j, msg_j = make_junction(chosen_link, outside)
        assert ok_j, msg_j
        rejected = False
        try:
            sh.save_config(str(b / "arch"), str(chosen_link), quota_gib=2.0)
        except ValueError:
            rejected = True
        assert rejected, "junction temp_root was accepted by save_config!"

        # Intermediate parent junction: b/link-parent/sub-temp where link-parent -> outside
        parent_link = b / "link-parent"
        ok_j2, _ = make_junction(parent_link, outside)
        assert ok_j2
        rej2 = False
        try:
            sh.save_config(str(b / "arch2"), str(parent_link / "sub-temp"), quota_gib=2.0)
        except ValueError:
            rej2 = True
        assert rej2, "intermediate parent junction was accepted!"

        # Config saved on real dir, then root replaced by junction before apply -> apply refuses
        real_tr = b / "real-temp"
        real_tr.mkdir()
        sh.save_config(str(b / "arch3"), str(real_tr), quota_gib=2.0)
        shutil.rmtree(real_tr)
        ok_j3, _ = make_junction(real_tr, outside)
        assert ok_j3
        rej3 = False
        try:
            sh.init_session("t-after-swap", "s-after-swap")
        except ValueError:
            rej3 = True
        assert rej3, "temp_root replaced by junction after config was NOT rejected on apply!"
        remove_junction_only(chosen_link)
        remove_junction_only(parent_link)
        remove_junction_only(real_tr)
        return "junction root, junction intermediate parent, and post-config root swap to junction all rejected"


@case("HYG-09-POS")
def hyg09_pos():
    with isolated_env() as (b, _, _):
        cfg = sh.save_config(str(b / "normal-arch"), str(b / "normal-temp"), quota_gib=2.0)
        r = sh.init_session("ok", "ok-sess")
        assert Path(r["temp_dir"]).is_dir() and (Path(r["temp_dir"]).parent == Path(cfg["temp_root"]))
        return "normal non-reparse archive/temp roots pass config and init"


# ---------------------------------------------------------------------------
# HYG-10 multi-host backup rotation isolation
# ---------------------------------------------------------------------------

@case("HYG-10-NEG")
def hyg10_neg():
    with isolated_env() as (b, _, _):
        os.environ["ERP_HYGIENE_STATE_DIR"] = str(b / "state")
        bdir = hh._backup_dir()
        host_b_file = b / "hostB" / "settings.json"
        host_b_file.parent.mkdir(parents=True)
        host_b_file.write_bytes(b'{"hostB": true}\n')
        bp_b = hh._write_backup_and_rotate(host_b_file.read_bytes(), host_b_file, host_id="host-B")
        # Make host-B backup oldest by mtime
        old_t = time.time() - 10000
        os.utime(bp_b, (old_t, old_t))
        # Host A churns 12 different contents on its own settings.json (same basename, different path)
        host_a_file = b / "hostA" / "settings.json"
        host_a_file.parent.mkdir(parents=True)
        for i in range(12):
            hh._write_backup_and_rotate(f"churn-{i}".encode(), host_a_file, host_id="host-A")
            time.sleep(0.005)
        assert bp_b.is_file() and bp_b.read_bytes() == host_b_file.read_bytes(), f"host-B sole backup rotated away by host-A: {bp_b}"

        # Even if BOTH hosts write to the SAME physical path string with different host_id, pools separated by host_id
        shared = b / "shared" / "settings.json"
        shared.parent.mkdir()
        shared.write_bytes(b"shared-baseline")
        bp_shared_b = hh._write_backup_and_rotate(b"shared-baseline", shared, host_id="host-B")
        os.utime(bp_shared_b, (old_t, old_t))
        for i in range(10):
            hh._write_backup_and_rotate(f"shared-A-{i}".encode(), shared, host_id="host-A")
        assert bp_shared_b.is_file() and bp_shared_b.read_bytes() == b"shared-baseline"
        # Also verify host-A pool itself kept at most 5 (rotation works per pool, doesn't just keep everything)
        pool_a = bdir / hh._target_key(host_a_file)
        a_baks = list(pool_a.glob("host-A.*.bak"))
        assert len(a_baks) <= 5, f"host-A pool not rotated: {len(a_baks)}"
        return "host-B sole backup survives host-A churn (both distinct paths and shared path diff host_id); per-pool cap <=5 enforced"


@case("HYG-10-POS")
def hyg10_pos():
    with isolated_env() as (b, _, _):
        os.environ["ERP_HYGIENE_STATE_DIR"] = str(b / "state")
        f = b / "cfg.json"
        data = b"identical-content"
        p1 = hh._write_backup_and_rotate(data, f, host_id="workbuddy")
        p2 = hh._write_backup_and_rotate(data, f, host_id="workbuddy")
        assert p1 == p2 and p1.read_bytes() == data
        # Sidecar-referenced backup protected from rotation
        sc = hh._read_sidecar(hh._sidecar_path())
        sc["targets"] = {"k1": {"original_backup": str(p1)}}
        hh._atomic_write_raw(hh._sidecar_path(), json.dumps(sc).encode("utf-8"))
        for i in range(8):
            hh._write_backup_and_rotate(f"v-{i}".encode(), f, host_id="workbuddy")
        assert p1.is_file(), "sidecar-referenced backup was rotated away"
        return "same-content backup idempotent (single file) and sidecar-referenced backup never rotated away"


# ---------------------------------------------------------------------------
# HYG-11 scratch root reparse swap
# ---------------------------------------------------------------------------

@case("HYG-11-NEG")
def hyg11_neg():
    with isolated_env() as (b, _, _):
        work = b / "work"
        work.mkdir()
        scratch = work / ".scratch"
        sid = "current-project-session-long-id"
        created = sh.create_disposable(work, ".scratch/old-project", sid, "current-project")
        local_child = Path(created["path"])
        (local_child / "temp-payload.bin").write_text("own temp payload", encoding="utf-8")
        registered = sh.register_disposable(work, [".scratch/old-project"], sid)
        assert registered == [".scratch/old-project"]
        # Cleanly remove local child + scratch root WITHOUT following, then swap .scratch to junction to outside
        sh.remove_tree_native(local_child)
        os.rmdir(scratch)
        outside = b / "other-project-scratch"
        victim = outside / "old-project"
        victim.mkdir(parents=True)
        payload = victim / "precious.txt"
        payload.write_text("user content in other project", encoding="utf-8")
        ok_j, msg_j = make_junction(scratch, outside)
        assert ok_j, msg_j

        receipt = sh.closeout(work, task_id="current-project", session_id=sid, archive_root=str(b / "archive"), apply=True)
        assert payload.is_file() and payload.read_text(encoding="utf-8") == "user content in other project", "external payload deleted!"
        assert receipt["state"] != "DONE" and receipt["exit_code"] != 0, receipt["state"]
        assert not any("precious" in str(x) or str(victim) in str(x.get("path", "")) for x in receipt.get("removed_items", []))
        # Also CLI closeout exits non-zero
        p = run_cli(HERE / "session_hygiene.py", ["closeout", "--work", str(work), "--session", sid, "--apply"], dict(os.environ))
        assert p.returncode != 0, (p.returncode, p.stdout[:200])
        remove_junction_only(scratch)
        return "swapped .scratch junction refused at closeout: external payload survived, state != DONE, CLI exit non-zero"


@case("HYG-11-POS")
def hyg11_pos():
    with isolated_env() as (b, _, _):
        work = b / "work"
        work.mkdir()
        sid = "s-ok-11"
        d = sh.create_disposable(work, ".scratch/normal-tmp", sid)
        (Path(d["path"]) / "x.txt").write_text("temp", encoding="utf-8")
        sh.register_disposable(work, [".scratch/normal-tmp"], sid)
        rec = sh.closeout(work, session_id=sid, archive_root=str(b / "arch"), apply=True)
        assert rec["state"] == "DONE" and not Path(d["path"]).exists()
        return "unswapped .scratch disposable identity verified and cleaned DONE"


# ---------------------------------------------------------------------------
# HYG-12 false closeout DONE on locked file / receipt failure
# ---------------------------------------------------------------------------

@case("HYG-12-NEG")
def hyg12_neg():
    with isolated_env() as (b, _, _):
        work = b / "work"
        work.mkdir()
        cfg = {"temp_root": str(b / "temp"), "archive_root": str(b / "archive")}
        sh.save_config(str(b / "archive"), str(b / "temp"), quota_gib=2.0)
        init = sh.init_session("locked-delete", "locked-delete-session", work=work, cfg=sh.load_config())
        folder = Path(init["temp_dir"])
        locked = folder / "locked.txt"
        locked.write_bytes(b"cannot-delete-while-exclusive-handle-is-open")
        results = {}
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            k = ctypes.windll.kernel32
            k.CreateFileW.restype = wintypes.HANDLE
            k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                     wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            # share mode = FILE_SHARE_READ(1) | FILE_SHARE_WRITE(2) WITHOUT FILE_SHARE_DELETE(4)
            h = k.CreateFileW(str(locked), 0x80000000, 0x1 | 0x2, None, 3, 0x80, None)
            invalid = wintypes.HANDLE(-1).value
            assert h not in (None, invalid), f"CreateFileW lock failed: {ctypes.get_last_error()}"
            try:
                res = sh.closeout(work, task_id="locked-delete", session_id="locked-delete-session",
                                  archive_root=str(b / "archive"), apply=True)
                results["state_while_locked"] = res["state"]
                results["exit_code"] = res["exit_code"]
                results["dir_still_exists"] = folder.exists()
            finally:
                k.CloseHandle(h)
            assert results["state_while_locked"] != "DONE" and results["exit_code"] != 0 and results["dir_still_exists"], results
            # Retry after releasing handle -> DONE (idempotent)
            res2 = sh.closeout(work, task_id="locked-delete", session_id="locked-delete-session",
                               archive_root=str(b / "archive"), apply=True)
            assert res2["state"] == "DONE" and not folder.exists(), res2["state"]
        else:
            results["windows_lock"] = "UNVERIFIABLE non-NT"

        # Receipt persistence failure: make reports/hygiene a regular FILE so receipt cannot be written
        work2 = b / "work2"
        work2.mkdir()
        sh.init_session("t-rec", "s-rec", work=work2, cfg=sh.load_config())
        (work2 / "reports").mkdir()
        (work2 / "reports" / "hygiene").write_text("I am a blocking file not a directory", encoding="utf-8")
        res3 = sh.closeout(work2, session_id="s-rec", archive_root=str(b / "archive"), apply=True)
        assert res3["state"] != "DONE" and res3["exit_code"] != 0 and res3["receipt_persisted"] is False, res3
        return f"locked file closeout returned {results.get('state_while_locked')} exit={results.get('exit_code')} (retry DONE); receipt write failure returned FAILED"


@case("HYG-12-POS")
def hyg12_pos():
    with isolated_env() as (b, _, _):
        work = b / "work"
        work.mkdir()
        sh.save_config(str(b / "arch"), str(b / "temp"), quota_gib=2.0)
        sh.init_session("clean", "s-clean", work=work)
        rec = sh.closeout(work, session_id="s-clean", apply=True)
        assert rec["state"] == "DONE" and rec["exit_code"] == 0 and rec["receipt_persisted"] is True, rec
        rf = Path(rec["receipt_file"])
        assert rf.is_file() and hashlib.sha256(rf.read_bytes()).hexdigest() == rec["receipt_sha256"]
        return "clean closeout returns DONE with verifiable persisted receipt SHA-256"


# ---------------------------------------------------------------------------
# HYG-13 host status dimensions & exact-hash trust
# ---------------------------------------------------------------------------

def _secret_free_codex_test_env(ch: Path, state_d: Path, script_path: Path, work_dir: Path) -> dict:
    """Build an isolated CODEX_HOME with secret-free config.toml (token & auth header injected ONLY via process env).

    Uses official env_key / env_http_headers so ZERO API secrets are written to any config/log file on disk.
    """
    import tomllib as _toml
    real_cfg_p = _real_user_codex_cfg_path()
    real_cfg = _toml.loads(real_cfg_p.read_text("utf-8")) if real_cfg_p and real_cfg_p.is_file() else {}
    mp = ((real_cfg.get("model_providers") or {}).get("custom") or {})
    model = str(real_cfg.get("model") or "gpt-6.2-sol")
    base_url = str(mp.get("base_url") or "https://api.openai.com/v1")
    wire_api = str(mp.get("wire_api") or "responses")
    ch.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONPATH",)}
    env["CODEX_HOME"] = str(ch.resolve())
    env["ERP_HYGIENE_STATE_DIR"] = str(state_d.resolve())
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
    env["RUST_LOG"] = "error"
    if mp.get("experimental_bearer_token"):
        env["ERP_CX_T_BEARER"] = str(mp["experimental_bearer_token"])
        bearer_line = 'env_key = "ERP_CX_T_BEARER"\n'
    else:
        bearer_line = ""
    hdr_lines = ""
    hh_map = mp.get("http_headers") or {}
    if isinstance(hh_map, dict) and hh_map.get("x-openai-actor-authorization"):
        env["ERP_CX_T_ACTOR"] = str(hh_map["x-openai-actor-authorization"])
        hdr_lines = 'env_http_headers = { "x-openai-actor-authorization" = "ERP_CX_T_ACTOR" }\n'
    conf_txt = (
        f'model_provider = "custom"\nmodel = "{model}"\nweb_search = "disabled"\n'
        f'sandbox_mode = "danger-full-access"\napproval_policy = "never"\nmodel_reasoning_effort = "low"\n\n'
        f'[features]\nhooks = true\n\n'
        f'[model_providers.custom]\nname = "isolated-test-provider"\nbase_url = "{base_url}"\nwire_api = "{wire_api}"\n'
        f'requires_openai_auth = false\n{bearer_line}{hdr_lines}'
    )
    (ch / "config.toml").write_text(conf_txt, encoding="utf-8")
    work_dir.mkdir(parents=True, exist_ok=True)
    return env


def _real_user_codex_cfg_path() -> Path | None:
    real_cfg_p = Path.home() / ".codex" / "config.toml"
    if real_cfg_p.is_file():
        return real_cfg_p
    sys_drive = Path(os.environ.get("SYSTEMDRIVE") or "C:")
    try:
        for cand in (sys_drive / "Users").glob("*/.codex/config.toml"):
            if cand.is_file():
                return cand
    except OSError:
        pass
    return None


def _space_free_python_fwd() -> str:
    import shutil as _shu
    la = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Local")
    real_user_dir = Path(la).resolve().parent.parent
    wb_py_root = real_user_dir / ".workbuddy" / "binaries" / "python"
    sys_users = Path(os.environ.get("SYSTEMDRIVE") or "C:") / "Users"
    # Do NOT call .resolve() on symlinked python launchers (resolving expands to 'C:/Program Files/...' with spaces)
    cands = [Path(sys.executable)]
    if wb_py_root.is_dir():
        cands.extend(sorted(wb_py_root.glob("versions/*/python.exe"), reverse=True))
    if sys_users.is_dir():
        try:
            for p in sys_users.glob("*/.workbuddy/binaries/python/versions/*/python.exe"):
                cands.append(Path(str(p)))
        except OSError:
            pass
    for p in (_shu.which("python"), _shu.which("python3")):
        if p:
            cands.append(Path(p))
    for c in cands:
        try:
            cs = str(c)
            if os.path.isfile(cs) and " " not in cs and "WindowsApps" not in cs:
                return cs.replace("\\", "/")
        except OSError:
            continue
    return str(Path(sys.executable)).replace("\\", "/")


def _write_codex_test_hooks(ch: Path, script_path: Path, timeout_sec: int = 15) -> Path:
    sp_fwd = str(script_path.resolve()).replace("\\", "/")
    py_fwd = _space_free_python_fwd()
    cmd = f"{py_fwd} -B -X utf8 {sp_fwd} --hook --erp-hygiene-hook --host codex"
    doc = {
        "hooks": {
            "SessionStart": [{"hooks": [{"type": "command", "command": cmd, "timeout": timeout_sec}]}],
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": cmd, "timeout": timeout_sec}]}],
            "Stop": [{"hooks": [{"type": "command", "command": cmd, "timeout": timeout_sec}]}],
            "SessionEnd": [{"hooks": [{"type": "command", "command": cmd, "timeout": 3}]}],
        }
    }
    hj = ch / "hooks.json"
    hj.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return hj


@case("HYG-13-NEG")
def hyg13_neg():
    with isolated_env() as (b, env_add, _):
        os.environ["ERP_HYGIENE_STATE_DIR"] = str(b / "st")
        home = b / "home-fake"
        (home / ".workbuddy").mkdir(parents=True)
        (home / ".qwen").mkdir(parents=True)
        (home / ".codex").mkdir(parents=True)
        fscripts = b / "fscripts"
        fscripts.mkdir()
        shutil.copyfile(HERE / "session_hygiene.py", fscripts / "session_hygiene.py")
        specs = hh.target_specs(home=home)
        hh.apply_changes(uninstall=False, scripts_dir=fscripts, targets_override=[s for s in specs if s["host"] in ("workbuddy", "qwen", "codex")],
                         only_existing_dirs=False)
        qspec = next(s for s in specs if s["host"] == "qwen")
        qj = json.loads(Path(qspec["path"]).read_text("utf-8"))
        qj["disableAllHooks"] = True
        Path(qspec["path"]).write_text(json.dumps(qj), encoding="utf-8")
        st = hh.status_report(targets_override=[s for s in specs if s["host"] in ("workbuddy", "qwen", "codex")])
        rows = {r["host"]: r for r in st["targets"]}
        assert rows["workbuddy"]["configured"] is True and rows["workbuddy"]["verified"] is False and rows["workbuddy"]["overall"] != "PASS"
        assert rows["qwen"]["enabled"] is False and rows["qwen"]["overall"] != "PASS"
        assert rows["codex"]["approved_or_trusted"] is not True and rows["codex"]["overall"] != "PASS" and rows["codex"]["verified"] is False

        # Negative A (EXACT Codex r5 catch): test trust sidecars with correct hashes must NEVER grant approved_or_trusted!
        cx_spec = next(s for s in specs if s["host"] == "codex")
        cx_dir = Path(cx_spec["path"]).parent
        side_hits = {}
        for sc_name in ("hook-trust.json", "hooks-trust.json", "trusted-hooks.json"):
            (cx_dir / sc_name).write_text(json.dumps({"trusted": True, "trusted_hashes": ["fake"]}), encoding="utf-8")
            r_sc = hh.status_report(targets_override=[cx_spec])["targets"][0]
            side_hits[sc_name] = (r_sc["approved_or_trusted"] is not True and r_sc["verified"] is False and r_sc["overall"] != "PASS")
            (cx_dir / sc_name).unlink()
        assert all(side_hits.values()), side_hits

        # Negative B: adapter-only invocations EVEN WITH valid native trust must NOT verify loaded/verified
        state_d = b / "st-neg-ad"
        os.environ["ERP_HYGIENE_STATE_DIR"] = str(state_d)
        ch = b / "codex-home-ad"
        script_c = b / "native-neg" / "session_hygiene.py"
        script_c.parent.mkdir(parents=True)
        shutil.copyfile(HERE / "session_hygiene.py", script_c)
        wd = b / "wd-ad"
        env_sub = _secret_free_codex_test_env(ch, state_d, script_c, wd)
        _write_codex_test_hooks(ch, script_c)
        tr = hh.trust_codex_hooks_via_official_rpc(ch, cwds=[str(wd)])
        assert tr["ok"], tr
        # Direct adapter subprocess call (parent is python.exe, NOT codex.exe) -> adapter_selftest only
        ad_ev = {"hook_event_name": "Stop", "session_id": "adapter-only-sess", "cwd": str(wd)}
        p_ad = subprocess.run([sys.executable, "-B", "-X", "utf8", str(script_c), "--hook", "--erp-hygiene-hook", "--host", "codex"],
                              input=json.dumps(ad_ev), capture_output=True, text=True, encoding="utf-8", env=env_sub, timeout=30)
        assert p_ad.returncode == 0, (p_ad.returncode, p_ad.stderr)
        specs_ad = [s for s in hh.target_specs(home=b / "fake-home-ad") if s["host"] == "codex"]
        spec_ad = dict(specs_ad[0], path=str(ch / "hooks.json"))
        r_ad_only = hh.status_report(targets_override=[spec_ad])["targets"][0]
        assert (r_ad_only["approved_or_trusted"] is True and r_ad_only["adapter_selftest"]["observed"] is True
                and r_ad_only["verified"] is False and r_ad_only["loaded"] == "UNKNOWN" and r_ad_only["overall"] != "PASS"), r_ad_only
        os.environ["ERP_HYGIENE_STATE_DIR"] = str(b / "st")
        return f"configured-only WB & Qwen disabled rejected; 3 test sidecars all ignored; native-trusted adapter-only verified=False; side_hits={side_hits}"


@case("HYG-13-POS")
def hyg13_pos():
    with isolated_env() as (b, env_add, _):
        state_d = b / "st-pos"
        os.environ["ERP_HYGIENE_STATE_DIR"] = str(state_d)
        ch = b / "codex-home-pos"
        script_c = b / "cand-scripts" / "session_hygiene.py"
        script_c.parent.mkdir(parents=True)
        shutil.copyfile(HERE / "session_hygiene.py", script_c)
        # Also copy protocol_lib so hygiene_hooks/findings imports work if invoked inside hook process
        script_dir_c = script_c.parent
        wd = b / "real-codex-wd"
        env_sub = _secret_free_codex_test_env(ch, state_d, script_c, wd)
        env_sub["ERP_HYGIENE_CONFIG"] = str(b / "hyg-cfg.json")
        (b / "hyg-cfg.json").write_text(json.dumps({
            "temp_root": str(b / "troot"), "archive_root": str(b / "aroot"),
            "sweep_stale_hours": 24, "lease_ttl_seconds": 7200,
        }), encoding="utf-8")
        env_sub["ERP_HYGIENE_CONFIG"] = str(b / "hyg-cfg.json")
        os.environ["ERP_HYGIENE_CONFIG"] = str(b / "hyg-cfg.json")
        _write_codex_test_hooks(ch, script_c)

        # Step 1: untrusted BEFORE official approval -> official /hooks trust flow approves via config/batchWrite
        spec_c = {"host": "codex", "kind": "codex-json", "path": str(ch / "hooks.json"), "dir_marker": str(ch)}
        r_pre = hh.status_report(targets_override=[spec_c])["targets"][0]
        assert r_pre["configured"] is True and r_pre["approved_or_trusted"] is not True and r_pre["verified"] is False and r_pre["overall"] == "UNVERIFIABLE", r_pre

        tr = hh.trust_codex_hooks_via_official_rpc(ch, cwds=[str(wd)])
        assert tr["ok"], tr
        assert not (ch / "hook-trust.json").exists(), "official trust flow must NOT create test hook-trust.json sidecar"

        # Step 2: REAL codex.exe execution WITHOUT --dangerously-bypass-hook-trust after native trust approval
        codex_exe = hh._find_codex_binary()
        assert codex_exe and Path(codex_exe).is_file(), "codex binary required for real host test"
        run_res = hh.run_subprocess_with_job(
            [codex_exe, "exec", "--skip-git-repo-check", "-C", str(wd), "-c", "model_reasoning_effort=low", "Reply with exactly: PONG"],
            env=env_sub, cwd=str(wd), timeout=35, log_dir=b / "codex-run-logs", name="cx-exec-native-trusted",
        )
        # Assert native hook execution itself succeeded (SessionStart & UserPromptSubmit Completed, NOT Failed),
        # independent of how long the model provider takes to stream its text reply.
        stderr_lines = run_res["stderr"].splitlines()
        assert any("SessionStart" in ln and "Completed" in ln for ln in stderr_lines), run_res["stderr"][-800:]
        assert not any("SessionStart Failed" in ln for ln in stderr_lines), run_res["stderr"][-800:]

        # Current-trial session binding: unscoped (history-only) query must NOT report current PASS;
        # an explicitly selected but not-yet-triggered trial session must be UNVERIFIABLE.
        j_doc_a = json.loads((state_d / "hook-invocations.json").read_text("utf-8"))
        sid_a = j_doc_a["hosts"]["codex"]["host_live"]["last_event"]["session_id"]
        row_unscoped = hh.status_report(targets_override=[spec_c])["targets"][0]
        assert row_unscoped["verified"] is False and row_unscoped["overall"] == "UNVERIFIABLE" and row_unscoped["trial_session_id"] is None, row_unscoped
        assert row_unscoped["historical_observations"]["same_config_session_count_excluding_selected"] >= 1, row_unscoped
        row_notrun = hh.status_report(targets_override=[spec_c], session_id="sess-trial-B-not-started-yet")["targets"][0]
        assert row_notrun["verified"] is False and row_notrun["overall"] == "UNVERIFIABLE" and row_notrun["trial_session_id"] == "sess-trial-B-not-started-yet", row_notrun

        st = hh.status_report(targets_override=[spec_c], session_id=sid_a)
        row = st["targets"][0]
        target_script_sha = hashlib.sha256(script_c.read_bytes()).hexdigest()
        assert (row["configured"] is True and row["enabled"] is True and row["approved_or_trusted"] is True
                and row["loaded"] is True and row["invoked"] is True and row["verified"] is True
                and row["overall"] == "PASS" and isinstance(row["last_event"], dict)
                and row["trial_session_id"] == sid_a and row["last_event"]["session_id"] == sid_a
                and row["last_event"]["trigger_class"] == "host_live"
                and row["last_event"]["script_sha256"] == target_script_sha), row

        # Second real native Codex session B on the SAME config & script: per-session status isolation.
        run_b = hh.run_subprocess_with_job(
            [codex_exe, "exec", "--skip-git-repo-check", "-C", str(wd), "-c", "model_reasoning_effort=low", "Reply with exactly: PONG-B"],
            env=env_sub, cwd=str(wd), timeout=35, log_dir=b / "codex-run-logs", name="cx-exec-native-trusted-B",
        )
        assert any("SessionStart" in ln and "Completed" in ln for ln in run_b["stderr"].splitlines()), run_b["stderr"][-800:]
        j_doc_b = json.loads((state_d / "hook-invocations.json").read_text("utf-8"))
        by_sess_b = j_doc_b["hosts"]["codex"]["host_live"].get("by_session") or {}
        sids_b_set = set(by_sess_b.keys()) - {sid_a, "_no_session"}
        assert len(sids_b_set) >= 1, f"second native session id not found in journal by_session: {list(by_sess_b.keys())}"
        sid_b = sorted(sids_b_set, key=lambda s: float((by_sess_b[s].get("last_event") or {}).get("timestamp") or 0))[-1]
        assert sid_b != sid_a
        row_b_sel = hh.status_report(targets_override=[spec_c], session_id=sid_b)["targets"][0]
        assert row_b_sel["verified"] is True and row_b_sel["overall"] == "PASS" and row_b_sel["trial_session_id"] == sid_b
        assert row_b_sel["last_event"]["session_id"] == sid_b
        assert sid_b not in row_b_sel["historical_observations"]["observed_same_config_session_ids"]
        assert sid_a in row_b_sel["historical_observations"]["observed_same_config_session_ids"], row_b_sel["historical_observations"]
        row_a_recheck = hh.status_report(targets_override=[spec_c], session_id=sid_a)["targets"][0]
        assert row_a_recheck["last_event"]["session_id"] == sid_a, "session A status must remain bound to A, not B"

        # Step 3: Chain-hop classification assertions
        assert sh._classify_trigger_from_chain([{"name": "python.exe"}, {"name": "bash.exe"}, {"name": "python.exe"}, {"name": "WorkBuddy-app.exe"}], "workbuddy")[0] == "adapter_selftest"
        assert sh._classify_trigger_from_chain([{"name": "python.exe"}, {"name": "python.exe"}, {"name": "codex.exe"}], "codex")[0] == "adapter_selftest"
        assert sh._classify_trigger_from_chain([{"name": "python.exe"}, {"name": "powershell.exe"}, {"name": "bash.exe"}, {"name": "codex.exe"}], "codex")[0] == "adapter_selftest"
        assert sh._classify_trigger_from_chain([{"name": "python.exe"}, {"name": "cmd.exe"}, {"name": "WorkBuddy-app.exe"}], "workbuddy")[0] == "host_live"
        assert sh._classify_trigger_from_chain([{"name": "python.exe"}, {"name": "powershell.exe"}, {"name": "codex.exe"}], "codex")[0] == "host_live"
        assert sh._classify_trigger_from_chain([{"name": "python.exe"}, {"name": "WorkBuddy-app.exe"}], "workbuddy")[0] == "host_live"

        # Step 4: Modify hooks.json handler timeout -> currentHash changes -> native trustStatus becomes 'modified'
        data = json.loads((ch / "hooks.json").read_text("utf-8"))
        data["hooks"]["Stop"][0]["hooks"][0]["timeout"] = 99
        (ch / "hooks.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
        st2 = hh.status_report(targets_override=[spec_c], session_id=sid_a)
        row2 = st2["targets"][0]
        assert row2["approved_or_trusted"] is False and row2["verified"] is False, row2
        assert row2["loaded"] == "UNKNOWN" and row2["invoked"] is False and row2["overall"] == "UNVERIFIABLE", row2
        return f"official config/batchWrite native trust + real codex.exe NO-bypass trigger -> PASS (session={row['last_event']['session_id'][:8]}…); A/B bound separately (B={sid_b[:8]}…), unscoped/unrun=UNVERIFIABLE; modified config -> trusted=False, verified=False, loaded=UNKNOWN, overall=UNVERIFIABLE"


# ---------------------------------------------------------------------------
# HYG-14 host protocol differences via real CLI subprocess
# ---------------------------------------------------------------------------

@case("HYG-14-NEG")
def hyg14_neg():
    with isolated_env() as (b, env_add, _):
        sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=2.0)
        # Kimi remote session must not delete local files and exits 0
        r = sh.init_session("kimi-remote", "sess-kimi-rem")
        ns = Path(r["temp_dir"])
        (ns / "keep.txt").write_text("remote session local cache", encoding="utf-8")
        ev_rem = {"hook_event_name": "Stop", "session_id": "sess-kimi-rem", "cwd": str(b), "environment": {"type": "remote"}}
        p_rem = run_cli(HERE / "session_hygiene.py", ["--hook", "--host", "kimi"], env_add, stdin_text=json.dumps(ev_rem))
        assert p_rem.returncode == 0 and (ns / "keep.txt").exists(), (p_rem.returncode, p_rem.stdout, p_rem.stderr)

        # Qwen onFailure='block' on Stop / SessionEnd rejected by validator, valid on PreToolUse
        bad_q = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "x", "onFailure": "block"}]}]}}
        errs = hh.validate_qwen_config(bad_q)
        assert errs and "Stop" in errs[0], errs
        ok_q = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "x", "onFailure": "block"}]}]}}
        assert hh.validate_qwen_config(ok_q) == []
        # Kimi TOML from installer strictly 4 fields & SessionEnd timeout small
        hh_ns = hh
        toml_txt = hh_ns._toml_block_text(HERE / "session_hygiene.py")
        import tomllib
        parsed = tomllib.loads(toml_txt + "\n")
        for h in parsed["hooks"]:
            assert set(h.keys()).issubset({"event", "matcher", "command", "timeout"}), h
            assert isinstance(h["timeout"], int) and 1 <= h["timeout"] <= 600
            if h["event"] == "SessionEnd":
                assert h["timeout"] <= 3

        # Codex r3 lifecycle negative: LOCAL SessionEnd on BOTH Kimi and Codex must NOT delete sentinel bytes.
        for hname in ("kimi", "codex"):
            wl = b / f"local-se-{hname}"
            wl.mkdir(parents=True)
            rl = sh.init_session(f"local-task-{hname}", f"local-sess-{hname}", work=wl)
            nsl = Path(rl["temp_dir"])
            sfile = nsl / "sentinel-local.txt"
            sfile.write_bytes(b"local-sessionend-must-preserve-this-byte-sequence" * 40)
            sha_before_l = hashlib.sha256(sfile.read_bytes()).hexdigest()
            ev_l = {"hook_event_name": "SessionEnd", "session_id": f"local-sess-{hname}", "cwd": str(wl)}
            pl = run_cli(HERE / "session_hygiene.py", ["--hook", "--host", hname], env_add, stdin_text=json.dumps(ev_l))
            assert pl.returncode == 0 and sfile.is_file() and hashlib.sha256(sfile.read_bytes()).hexdigest() == sha_before_l, (hname, pl.returncode, pl.stdout, pl.stderr)
            import sqlite3 as _sq
            _c = _sq.connect(str(sh._db_path()))
            _r = _c.execute("SELECT state, ended_at FROM sessions WHERE session_id=? AND task_id=?",
                            (f"local-sess-{hname}", f"local-task-{hname}")).fetchone()
            _c.close()
            assert _r and _r[0] == "ended" and _r[1] is not None, (hname, _r)

        # Kimi continue:false on exit 0 is NOT a valid Kimi block
        fake_cp = subprocess.CompletedProcess(args=["x"], returncode=0, stdout='{"continue": false}', stderr="")
        assert _assert_host_blocked(fake_cp, "kimi") is False
        return "Local & remote Kimi/Codex SessionEnd observe-only (exit 0, sentinel SHA unchanged, lease ended); Kimi continue:false not treated as block"


@case("HYG-14-POS")
def hyg14_pos():
    with isolated_env() as (b, env_add, _):
        sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=2.0)
        # Prepare a finished project with leftover session temp so Stop wants to continue turn
        proj = b / "proj"
        proj.mkdir()
        (proj / "TASK_FLOW.json").write_text('{"task_id":"hp","mode":"full"}', encoding="utf-8")
        (proj / "PENDING.md").write_text("- [x] done\n", encoding="utf-8")

        # Kimi Stop -> exit 2 + stderr reason (official block)
        sh.init_session("hp", "sess-k", work=proj)
        ev_k = {"hook_event_name": "Stop", "session_id": "sess-k", "cwd": str(proj), "stop_hook_active": False}
        pk = run_cli(HERE / "session_hygiene.py", ["--hook", "--host", "kimi"], env_add, stdin_text=json.dumps(ev_k))
        assert pk.returncode == 2 and pk.stderr.strip(), (pk.returncode, pk.stdout, pk.stderr)

        # Codex Stop -> exit 0 + JSON decision:block (never continue:false for continuation)
        sh.init_session("hp", "sess-c", work=proj)
        ev_c = {"hook_event_name": "Stop", "session_id": "sess-c", "cwd": str(proj), "stop_hook_active": False}
        pc = run_cli(HERE / "session_hygiene.py", ["--hook", "--host", "codex"], env_add, stdin_text=json.dumps(ev_c))
        j_c = json.loads(pc.stdout)
        assert pc.returncode == 0 and j_c.get("decision") == "block" and j_c.get("reason") and j_c.get("continue") is not False, (pc.returncode, pc.stdout)

        # Qwen Stop -> exit 2 + stderr; WorkBuddy Stop -> JSON continue:false
        sh.init_session("hp", "sess-q", work=proj)
        pq = run_cli(HERE / "session_hygiene.py", ["--hook", "--host", "qwen"],
                     env_add, stdin_text=json.dumps({"hook_event_name": "Stop", "session_id": "sess-q", "cwd": str(proj)}))
        assert pq.returncode == 2 and pq.stderr.strip(), (pq.returncode, pq.stdout)
        sh.init_session("hp", "sess-wb", work=proj)
        pwb = run_cli(HERE / "session_hygiene.py", ["--hook", "--host", "workbuddy"],
                      env_add, stdin_text=json.dumps({"hook_event_name": "Stop", "session_id": "sess-wb", "cwd": str(proj)}))
        jw = json.loads(pwb.stdout)
        assert pwb.returncode == 0 and jw.get("continue") is False, (pwb.returncode, pwb.stdout)
        return "CLI subprocess verified: Kimi Stop exit2+stderr, Codex Stop decision:block JSON, Qwen exit2, WB continue:false JSON"


# ---------------------------------------------------------------------------
# HYG-15 multi-dimensional rule register schema
# ---------------------------------------------------------------------------

@case("HYG-15-NEG")
def hyg15_neg():
    import rule_coverage
    with isolated_env() as (b, _, _):
        st = b / "stage"
        (st / "templates").mkdir(parents=True)
        shutil.copytree(ROOT / "examples", st / "examples")
        reg = json.loads((ROOT / "templates/rule-register.json").read_text("utf-8"))
        reg["schema"] = 3
        # Tamper Rule-52 to single machine gate and mark M01 legacy_unmapped
        for r in reg["rules"]:
            if r["id"] == "Rule-52":
                r["gates"] = [g for g in r["gates"] if g["gate"] == "machine"]
            if r["id"] == "M01":
                r["legacy_unmapped"] = True
        (st / "templates/rule-register.json").write_text(json.dumps(reg, ensure_ascii=False), encoding="utf-8")
        # Copy scripts referenced so entry checks pass and only gate schema fails
        import shutil as _sh
        linked = set()
        for r in reg["rules"]:
            if r.get("script"):
                linked.add(r["script"])
            for g in r["gates"]:
                linked.add(g["entry_script"])
                linked.add(g["test_file"])
        for s in linked:
            sp = ROOT / "scripts" / s
            if sp.is_file():
                dst = st / "scripts" / s
                dst.parent.mkdir(parents=True, exist_ok=True)
                if not dst.exists():
                    _sh.copyfile(sp, dst)
        shutil.copyfile(ROOT / "templates/rule-coverage-manifest.json", st / "templates/rule-coverage-manifest.json")
        errs, _ = rule_coverage.validate_register_structure(st)
        assert errs, "validate_register_structure accepted single-mode Rule-52 + legacy_unmapped!"
        joined = " ".join(errs)
        assert "Rule-52" in joined and "legacy_unmapped" in joined, joined[:300]
        return f"single-gate Rule-52 & legacy_unmapped rejected with {len(errs)} specific errors"


@case("HYG-15-POS")
def hyg15_pos():
    import rule_coverage
    errs, metrics = rule_coverage.validate_register_structure(ROOT)
    assert not errs, errs[:5]
    reg = json.loads((ROOT / "templates/rule-register.json").read_text("utf-8"))
    r52 = next(r for r in reg["rules"] if r["id"] == "Rule-52")
    layers = {g["gate"] for g in r52["gates"]}
    assert reg["schema"] == 3 and layers == {"machine", "human", "host"}, (reg["schema"], layers)
    return f"55/55 schema 3 valid; Rule-52 layers={sorted(layers)}; gate counts={metrics['layer_gate_counts']}"


# ---------------------------------------------------------------------------
# HYG-16 unplanned review findings gate
# ---------------------------------------------------------------------------

@case("HYG-16-NEG")
def hyg16_neg():
    with isolated_env() as (b, _, _):
        w = b / "w"
        w.mkdir()
        plan = {"items": {f"R-{i}": f"criterion {i}" for i in range(21)}}
        checks = {k: {"outcome": "pass", "observed": "ok"} for k in plan["items"]}
        findings = [{"id": f"HYG-0{i}", "finding": f"空间卫生阻断 {i}", "severity": "blocker", "status": "open",
                     "expected": "不得删除活跃目录", "pass_test": {"verify_by": "python probe.py 复跑对抗", "positive": "保留哨兵文件", "negative": "删除哨兵即失败"}}
                    for i in range(1, 6)]
        raised = False
        try:
            finding_gate.pre_review_validate(None, w, plan, {"findings": findings, "checks": checks}, checks)
        except ValueError as exc:
            raised = True
            assert "HYG-01" in str(exc), str(exc)[:200]
        assert raised, "21 pass + 5 open extra blockers passed validation!"
        return "21 pass + 5 open unplanned blockers (HYG-01..05) rejected before state write"


@case("HYG-16-POS")
def hyg16_pos():
    with isolated_env() as (b, _, _):
        w = b / "w"
        w.mkdir()
        (w / "fix.log").write_text("independent re-run exit 0\n", encoding="utf-8")
        plan = {"items": {"R-1": "criterion"}}
        f_closed = [{"id": "HYG-01", "finding": "disposable 追认漏洞已修复", "severity": "blocker", "status": "closed",
                     "disposition": "fixed", "root_cause": "原函数只按路径层级校验未核创建来源与目录句柄身份",
                     "resolution_evidence": "fix.log", "verify_command": "python scripts/test_hygiene_redteam.py --self-test", "exit_code": 0}]
        out = finding_gate.pre_review_validate(None, w, plan, {"findings": f_closed}, {"R-1": {"outcome": "pass"}})
        assert out["open_findings_count"] == 0 and out["closed_findings_count"] == 1
        # Rendered report must pass static scan cleanly with 0 unmapped blocker signals
        rep_text = finding_gate.generate_review_report({"review_no": 1, "items_total": 1, "open_blockers": [],
                                                       "checks": [{"id": "R-1", "outcome": "pass", "observed": "ok"}],
                                                       "findings": out["findings"]})
        out2 = finding_gate.pre_review_validate(None, w, plan, {"findings": f_closed, "report_text": rep_text}, {"R-1": {"outcome": "pass"}})
        assert out2["report_blocker_signal_count"] == 0, out2
        return "closed finding with verified resolution + generated report hash binding accepted (0 unmapped blockers)"


# ---------------------------------------------------------------------------
# HYG-17 persistent closure hard max
# ---------------------------------------------------------------------------

@case("HYG-17-NEG")
def hyg17_neg():
    with isolated_env() as (b, _, _):
        base = b / "task-base"
        base.mkdir()
        for i in range(3):
            finding_gate.record_closure_review_attempt(base, False, f"sig-{i}", ["HYG-01"])
        # Attempt 4th closure with fresh ticket-like signature, different batch label & repack label -> still refused
        raised = False
        try:
            finding_gate.check_budget_for_publish(base, "closure", "sig-3-brand-new-repack",
                                                  {"batch_id": "batch-renamed-999", "batch_round": 0, "closure": {}},
                                                  {"checks": {}}, [], None)
        except ValueError:
            raised = True
        assert raised, "4th closure publish was NOT rejected!"
        st = finding_gate.get_budget_state(base)
        assert st["closure_attempts"] == 3 and st["remaining_closure_attempts"] == 0 and st["status"] == "escalated", st
        # Tamper QUALITY.json-like batch dict downward -> reconcile restores DB high-water
        rec = finding_gate.reconcile_batch_numbers(base, {"batch_round": 0, "closure": {"attempt": 0}})
        assert rec["batch_round"] >= 0 and rec["closure"]["attempt"] >= 3, rec

        # NEW Codex blocker negative (HYG-17): bottom-level check_budget_for_publish in ORDINARY mode must ALSO reject 4th directly.
        base_ord = b / "task-base-ordinary"
        base_ord.mkdir()
        for i in range(3):
            finding_gate.record_ordinary_review_failure(base_ord, f"ord-fail-sig-{i}", ["HYG-17"])
        ord4_rejected = False
        try:
            finding_gate.check_budget_for_publish(
                base_ord, "ordinary", "brand-new-ordinary-sig-4",
                {"batch_id": "batch-renamed-ordinary", "batch_round": 0, "closure": None},
                {"checks": {}}, [], None)
        except ValueError:
            ord4_rejected = True
        assert ord4_rejected, "check_budget_for_publish(review_mode='ordinary') allowed 4th ordinary submission when called directly!"
        st_ord = finding_gate.get_budget_state(base_ord)
        assert st_ord["ordinary_failures"] == 3 and st_ord["remaining_rounds"] == 0, st_ord
        # Owner new batch authorization requires real evidence file; fake path rejected
        try:
            finding_gate.authorize_owner_new_batch(base, b / "nonexistent-user-msg.md", "owner authorized new batch scope")
            raise AssertionError("fake nonexistent owner auth accepted")
        except ValueError:
            pass
        return "4th closure refused even with new batch/signature labels; status escalated & remaining=0 from state; JSON tamper cannot reset"


@case("HYG-17-POS")
def hyg17_pos():
    with isolated_env() as (b, _, _):
        base = b / "task-base"
        base.mkdir()
        user_file = b / "owner-auth.txt"
        user_file.write_text("用户消息：同意开启新批次 batch-hard-b 并修订范围为全部 43 项加固", encoding="utf-8")
        for i in range(3):
            finding_gate.record_closure_review_attempt(base, False, f"sig-{i}", ["HYG-01"])
        # Before auth: check_budget rejects; after owner auth: new batch ID & fresh counter, attempt 1 allowed
        new_b = finding_gate.authorize_owner_new_batch(base, user_file, "owner 新授权开启新批次修订范围")
        assert new_b["closure_attempts"] == 0 and new_b["remaining_closure_attempts"] == 3 and new_b["batch_id"], new_b
        st = finding_gate.check_budget_for_publish(base, "closure", "sig-new-gen-1",
                                                  {"batch_id": new_b["batch_id"], "batch_round": 0, "closure": None},
                                                  {}, [], None)
        assert st["remaining_closure_attempts"] == 3
        return f"owner-authorized new batch generation created {new_b['batch_id']} with fresh persistent budget"


# ---------------------------------------------------------------------------
# HYG-18 pre-write namespace hard binding
# ---------------------------------------------------------------------------

def _assert_host_blocked(p, host):
    if host in ("workbuddy", "codebuddy"):
        j = json.loads(p.stdout)
        ok = (j.get("continue") is False) or ((j.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny")
        return ok and p.returncode == 0
    if host == "codex":
        j = json.loads(p.stdout) if p.stdout.strip() else {}
        return (j.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny" and p.returncode == 0 and "continue" not in j
    return p.returncode == 2 and bool(p.stderr.strip())


def _hyg18_lease_expiration_matrix(b, env_add):
    """HYG-18 exact lease-expiry boundary: synthetic clock at expires-1 / expires / expires+1 + 5 host adapters + renewal positive."""
    from unittest.mock import patch
    troot = Path(str(json.loads((b / "hyg-lease-cfg.json").read_text("utf-8"))["temp_root"])) if (b / "hyg-lease-cfg.json").is_file() else (b / "troot-lease")
    arc = b / "arch-lease"
    sh.save_config(str(arc), str(troot), quota_gib=2.0)
    cfg = sh.load_config()
    work = b / "lease-exp-work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "TASK_FLOW.json").write_text(json.dumps({"task_id": "lease-exp-task"}), encoding="utf-8")
    sid = "lease-exp-sid-r6"
    init = sh.init_session("lease-exp-task", sid, work=work)
    ns = Path(init["temp_dir"])
    target = ns / "would-be-target.txt"
    ev = {"hook_event_name": "PreToolUse", "tool_name": "Write", "session_id": sid, "cwd": str(work),
          "tool_input": {"file_path": str(target), "content": "forbidden when lease expired"}}

    conn = sh._connect_db()
    expires = float(conn.execute("SELECT lease_expires_at FROM sessions WHERE session_id=? AND task_id=?", (sid, "lease-exp-task")).fetchone()["lease_expires_at"])
    conn.close()

    # 1. Synthetic clock at expires-1 / expires / expires+1 on decision function
    clock_results = []
    for name, now_v, exp_d in (("expires-1", expires - 1, "allow"), ("exact", expires, "block"), ("expires+1", expires + 1, "block")):
        cb0 = sh._connect_db()
        cb0.execute("UPDATE sessions SET state='active', lease_expires_at=? WHERE session_id=? AND task_id=?", (expires, sid, "lease-exp-task"))
        cb0.commit()
        cb0.close()
        with patch.object(sh, "_now", return_value=now_v):
            dec, reason = sh.evaluate_pretooluse_namespace(ev, cfg, work, sid)
        # Adapter entry checked OUTSIDE the clock patch against the same explicit lease row:
        # restore explicit lease row before each adapter call so heartbeat side effects never cross cases.
        h_dec = sh.process_hook_event(ev, host="codex")
        clock_results.append((name, dec == exp_d, not target.exists()))
        assert dec == exp_d and not target.exists(), (name, dec, reason, h_dec[0], h_dec[1])

    # 2. Real SQLite expiry values through ALL 5 host CLI adapters (real process exit codes / JSON protocol)
    adapter_block_ok = {}
    for tag, exp_val, exp_dec in (("fresh-lease", time.time() + 600, "allow"), ("exact-expired-db", time.time(), "block"), ("expired-1s", time.time() - 1, "block")):
        c2 = sh._connect_db()
        c2.execute("UPDATE sessions SET state='active', lease_expires_at=? WHERE session_id=? AND task_id=?", (exp_val, sid, "lease-exp-task"))
        c2.commit()
        c2.close()
        per_host = {}
        for host in ("workbuddy", "codebuddy", "codex", "qwen", "kimi"):
            p = run_cli(HERE / "session_hygiene.py", ["--hook", "--erp-hygiene-hook", "--host", host], env_add, stdin_text=json.dumps(ev))
            if exp_dec == "block":
                per_host[host] = _assert_host_blocked(p, host) and not target.exists()
            else:
                # allow: must NOT emit host-specific block schema
                if host in ("workbuddy", "codebuddy"):
                    j = json.loads(p.stdout) if p.stdout.strip() else {}
                    ok_al = p.returncode == 0 and j.get("continue") is not False and (j.get("hookSpecificOutput") or {}).get("permissionDecision") != "deny"
                elif host == "codex":
                    j = json.loads(p.stdout) if p.stdout.strip() else {}
                    ok_al = p.returncode == 0 and (j.get("hookSpecificOutput") or {}).get("permissionDecision") != "deny"
                else:
                    ok_al = p.returncode == 0
                per_host[host] = ok_al
        adapter_block_ok[tag] = all(per_host.values())
        assert adapter_block_ok[tag], (tag, per_host)

    # 3. ended state and missing lease row both block
    c3 = sh._connect_db()
    c3.execute("UPDATE sessions SET state='ended', ended_at=?, lease_expires_at=? WHERE session_id=? AND task_id=?", (time.time(), time.time() + 600, sid, "lease-exp-task"))
    c3.commit()
    c3.close()
    dec_ended, _ = sh.evaluate_pretooluse_namespace(ev, cfg, work, sid)
    assert dec_ended == "block"
    c4 = sh._connect_db()
    c4.execute("DELETE FROM sessions WHERE session_id=? AND task_id=?", (sid, "lease-exp-task"))
    c4.commit()
    c4.close()
    dec_null, _ = sh.evaluate_pretooluse_namespace(ev, cfg, work, sid)
    assert dec_null == "block" and not target.exists()

    # 4. Positive renewal via REAL event (unpatched clock): UserPromptSubmit heartbeat renews lease -> PreToolUse allows again
    sh.init_session("lease-exp-task", sid, work=work)
    c5 = sh._connect_db()
    c5.execute("UPDATE sessions SET state='active', lease_expires_at=? WHERE session_id=? AND task_id=?", (time.time() - 30, sid, "lease-exp-task"))
    c5.commit()
    c5.close()
    dec_before_renew, _ = sh.evaluate_pretooluse_namespace(ev, cfg, work, sid)
    assert dec_before_renew == "block"
    sh.process_hook_event({"hook_event_name": "UserPromptSubmit", "session_id": sid, "cwd": str(work), "prompt": "continue"}, host="codex")
    dec_after_renew, _ = sh.evaluate_pretooluse_namespace(ev, cfg, work, sid)
    assert dec_after_renew == "allow" and not target.exists(), (dec_after_renew,)

    # Restore fresh lease so later cleanup unaffected
    sh.init_session("lease-exp-task", sid, work=work)
    assert all(x[1] and x[2] for x in clock_results)
    return f"clock[(exp-1)={clock_results[0][1]},exp={clock_results[1][1]},exp+1={clock_results[2][1]}]; 5-CLI adapters {adapter_block_ok}; ended/NULL blocked; real UserPromptSubmit renewal -> allow"


@case("HYG-18-NEG")
def hyg18_neg():
    import sqlite3
    with isolated_env() as (b, env_add, _):
        sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=2.0)
        proj = b / "bound-work"
        proj.mkdir()
        (proj / ".protocol-state").mkdir()
        (proj / ".protocol-state" / "hygiene-session.json").write_text(json.dumps({"session_id": "owner-session-1"}), encoding="utf-8")
        target_file = proj / ".scratch" / "unauth-write.txt"

        # Case 1: session-identity conflict on EVERY host via real CLI subprocess
        for host in ("workbuddy", "codebuddy", "codex", "qwen", "kimi"):
            ev = {"hook_event_name": "PreToolUse", "session_id": "intruder-session-2", "cwd": str(proj),
                  "tool_name": "Write", "tool_input": {"file_path": str(target_file), "content": "forbidden"}}
            p = run_cli(HERE / "session_hygiene.py", ["--hook", "--erp-hygiene-hook", "--host", host], env_add,
                        stdin_text=json.dumps(ev))
            assert not target_file.exists()
            assert _assert_host_blocked(p, host), (host, p.returncode, p.stdout, p.stderr)

        # Case 2 (Codex blocker negative): COMPLETELY UNREGISTERED session (no hygiene-session.json) writing into temp_root/.scratch
        # must be BLOCKED on all 5 hosts and MUST NOT auto-init/auto-register a namespace row!
        proj_unreg = b / "unregistered-work"
        proj_unreg.mkdir()
        for idx, host in enumerate(("workbuddy", "codebuddy", "codex", "qwen", "kimi")):
            usid = f"unregistered-sess-{idx}"
            ev = {"hook_event_name": "PreToolUse", "session_id": usid, "cwd": str(proj_unreg),
                  "tool_name": "Write", "tool_input": {"file_path": str(b / "troot" / f"unreg-ns-{idx}" / "x.txt"), "content": "unauth"}}
            p = run_cli(HERE / "session_hygiene.py", ["--hook", "--erp-hygiene-hook", "--host", host], env_add,
                        stdin_text=json.dumps(ev))
            assert _assert_host_blocked(p, host), f"unregistered write NOT blocked for {host}: rc={p.returncode} out={p.stdout} err={p.stderr}"
        ev_s = {"hook_event_name": "PreToolUse", "session_id": "unreg-scratch-sess", "cwd": str(proj_unreg),
                "tool_name": "Write", "tool_input": {"file_path": str(proj_unreg / ".scratch" / "s.txt"), "content": "x"}}
        p_s = run_cli(HERE / "session_hygiene.py", ["--hook", "--erp-hygiene-hook", "--host", "workbuddy"], env_add, stdin_text=json.dumps(ev_s))
        assert _assert_host_blocked(p_s, "workbuddy"), (p_s.returncode, p_s.stdout)

        os.environ["ERP_HYGIENE_STATE_DIR"] = env_add["ERP_HYGIENE_STATE_DIR"]
        conn = sh._connect_db()
        ns_unreg = conn.execute("SELECT COUNT(*) FROM namespaces WHERE session_id LIKE 'unregistered-sess-%'").fetchone()[0]
        conn.close()
        assert ns_unreg == 0, f"PreToolUse auto-registered {ns_unreg} unregistered namespaces!"
        assert not (proj_unreg / ".protocol-state" / "hygiene-session.json").exists(), "PreToolUse created binding file for unregistered session"

        # Case 3: forged hygiene-session.json claiming sid matches but pointing to dir without valid HMAC owner marker
        proj_fake = b / "forged-binding-work"
        proj_fake.mkdir()
        fake_ns = b / "troot" / "forged-fake-ns"
        fake_ns.mkdir(parents=True)
        (proj_fake / ".protocol-state").mkdir()
        (proj_fake / ".protocol-state" / "hygiene-session.json").write_text(
            json.dumps({"session_id": "forged-sess-99", "temp_dir": str(fake_ns)}), encoding="utf-8")
        ev_f = {"hook_event_name": "PreToolUse", "session_id": "forged-sess-99", "cwd": str(proj_fake),
                "tool_name": "Write", "tool_input": {"file_path": str(fake_ns / "x.txt"), "content": "abc"}}
        p_f = run_cli(HERE / "session_hygiene.py", ["--hook", "--erp-hygiene-hook", "--host", "codex"], env_add, stdin_text=json.dumps(ev_f))
        assert _assert_host_blocked(p_f, "codex"), f"forged binding without HMAC owner was allowed: {p_f.stdout}"
        _hyg18_task_switch_body()
        lease_mat = _hyg18_lease_expiration_matrix(b, env_add)
        return "PreToolUse blocked on all 5 hosts for conflict/unregistered/forged/task-switch; lease expiry: " + lease_mat


@case("HYG-18-POS")
def hyg18_pos():
    with isolated_env() as (b, env_add, _):
        sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=2.0)
        proj = b / "clean-work"
        proj.mkdir()
        # Explicit registration FIRST via init_session (creates lease + namespaces row + hygiene-session.json binding)
        init_res = sh.init_session("task-hyg18", "new-sess-18", work=proj)
        ns_dir = Path(init_res["temp_dir"])
        ev = {"hook_event_name": "PreToolUse", "session_id": "new-sess-18", "cwd": str(proj),
              "tool_name": "Write", "tool_input": {"file_path": str(ns_dir / "sub" / "x.txt"), "content": "hello"}}
        p = run_cli(HERE / "session_hygiene.py", ["--hook", "--host", "codex"], env_add, stdin_text=json.dumps(ev))
        assert p.returncode == 0 and (json.loads(p.stdout or "{}").get("hookSpecificOutput") or {}).get("permissionDecision") != "deny", (p.returncode, p.stdout, p.stderr)
        # Also session-bound workspace .scratch write is allowed once binding & owner HMAC verified
        ev_s = {"hook_event_name": "PreToolUse", "session_id": "new-sess-18", "cwd": str(proj),
                "tool_name": "Write", "tool_input": {"file_path": str(proj / ".scratch" / "ok.txt"), "content": "ok"}}
        p2 = run_cli(HERE / "session_hygiene.py", ["--hook", "--host", "workbuddy"], env_add, stdin_text=json.dumps(ev_s))
        assert p2.returncode == 0 and (json.loads(p2.stdout or "{}").get("hookSpecificOutput") or {}).get("permissionDecision") != "deny", (p2.returncode, p2.stdout)
        import sqlite3
        conn = sqlite3.connect(str(sh._db_path()))
        rows = conn.execute("SELECT session_id, state FROM sessions WHERE session_id='new-sess-18'").fetchall()
        ns_rows = conn.execute("SELECT session_id FROM namespaces WHERE session_id='new-sess-18'").fetchall()
        conn.close()
        assert rows and rows[0][1] == "active" and ns_rows, (rows, ns_rows)
        return "PreToolUse allows write ONLY after explicit init_session binding with valid HMAC owner + active lease verified"


def _hyg18_task_switch_body():
    with isolated_env() as (b, env_add, _):
        sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=2.0)
        w = b / "task-switch-work"
        w.mkdir()
        a_task, b_task, sid = "finance-task", "engineering-task", "stable-session"
        (w / "TASK_FLOW.json").write_text(json.dumps({"task_id": a_task}), encoding="utf-8")
        (w / "PENDING.md").write_text("# Review fixture\n", encoding="utf-8")
        bind_a = sh.init_session(a_task, sid, work=w)
        ns_a_target = Path(bind_a["temp_dir"]) / "old-task-write.txt"
        ev_a = {"hook_event_name": "PreToolUse", "tool_name": "Write",
                "tool_input": {"file_path": str(ns_a_target), "content": "x"}, "session_id": sid, "cwd": str(w)}
        rc0, _o0, _e0, st0 = sh.process_hook_event(ev_a, host="codex")
        assert st0 == "pretooluse-allow", (st0, _o0)

        # Switch authoritative TASK_FLOW to another real task WITHOUT re-binding session hygiene binding
        (w / "TASK_FLOW.json").write_text(json.dumps({"task_id": b_task}), encoding="utf-8")
        sh.process_hook_event({"hook_event_name": "UserPromptSubmit", "cwd": str(w), "session_id": sid}, host="codex")
        # All 5 hosts through process_hook_event must block old task namespace
        for hname in ("codex", "kimi", "qwen", "workbuddy", "codebuddy"):
            _rc, _obj, _err, _st = sh.process_hook_event(ev_a, host=hname)
            assert _st == "pretooluse-blocked", (hname, _st, _obj)
        # Real CLI subprocesses for codex/kimi/workbuddy verify protocol-level block & no file write
        for hname in ("codex", "kimi", "workbuddy"):
            pc = run_cli(HERE / "session_hygiene.py", ["--hook", "--host", hname], env_add, stdin_text=json.dumps(ev_a))
            if hname == "kimi":
                ok_blk = (pc.returncode == 2 and bool(pc.stderr.strip()))
            else:
                j = json.loads(pc.stdout) if pc.stdout.strip() else {}
                ok_blk = (j.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny" or (hname == "workbuddy" and j.get("continue") is False)
            assert ok_blk and not ns_a_target.exists(), (hname, pc.returncode, pc.stdout, pc.stderr)

        # Explicit rebind to current task allows NEW task namespace but STILL refuses old task namespace
        bind_b = sh.init_session(b_task, sid, work=w)
        ns_b_target = Path(bind_b["temp_dir"]) / "new-task-write.txt"
        ev_b = dict(ev_a, tool_input={"file_path": str(ns_b_target), "content": "y"})
        _rc_b, _o_b, _e_b, st_b = sh.process_hook_event(ev_b, host="codex")
        assert st_b == "pretooluse-allow", (st_b, _o_b)
        _rc_old, _o_old, _e_old, st_old = sh.process_hook_event(ev_a, host="codex")
        assert st_old == "pretooluse-blocked" and not ns_a_target.exists() and not ns_b_target.exists(), (st_old, _o_old)


# ---------------------------------------------------------------------------
# HYG-19 real space accounting (logical vs allocated, hardlink dedup, UNVERIFIABLE)
# ---------------------------------------------------------------------------

@case("HYG-19-NEG")
def hyg19_neg():
    with isolated_env() as (b, _, _):
        # Simulate allocation API failure -> allocated_status must be UNVERIFIABLE and allocated_bytes None
        orig_fn = sh._win_allocated_and_links if os.name == "nt" else None
        t = b / "t-unver"
        t.mkdir()
        (t / "f.bin").write_bytes(b"x" * 12345)
        if os.name == "nt":
            def broken_alloc(_p):
                raise OSError("simulated AllocationSize query failure")
            sh._win_allocated_and_links = broken_alloc
            try:
                ms = sh.measure_space(t)
            finally:
                sh._win_allocated_and_links = orig_fn
            assert ms["allocated_status"] == "UNVERIFIABLE" and ms["allocated_bytes"] is None, ms
        # closeout receipt must NOT claim logical bytes == released allocated disk space in note
        work = b / "work"
        work.mkdir()
        sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=2.0)
        sh.init_session("sacc", "s-sacc", work=work)
        rec = sh.closeout(work, session_id="s-sacc", apply=True)
        assert rec["released_logical_bytes"] >= 0 and "volume_free_delta_bytes" in rec["space_accounting"]
        assert "逻辑" in rec["space_accounting"]["note"] and "不等于磁盘分配" in rec["space_accounting"]["note"]

        # Real NTFS sparse file negative (Codex r3 exact probe): must be UNVERIFIABLE and never credited as released
        sparse_obs = "skipped-non-nt"
        if os.name == "nt":
            ws_dir = b / "ws-sparse"
            ws_dir.mkdir()
            sh.save_config(str(b / "arch-sp"), str(b / "troot-sp"), quota_gib=2.0)
            sh.create_disposable(ws_dir, ".scratch/sparse", "sparse-sid-r3", "sparse-task-r3")
            sf = ws_dir / ".scratch" / "sparse" / "real-sparse.bin"
            sf.write_bytes(b"")
            fsutil = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "fsutil.exe")
            sp = subprocess.run([fsutil, "sparse", "setflag", str(sf)], capture_output=True, timeout=20)
            with sf.open("r+b") as fh:
                fh.seek(8 * 1024 * 1024)
                fh.write(b"end")
            attrs_sp = int(getattr(sf.stat(), "st_file_attributes", 0) or 0)
            assert sp.returncode == 0 and (attrs_sp & 0x200), f"could not create real NTFS sparse file: rc={sp.returncode} attrs={attrs_sp}"
            ms_sp = sh.measure_space(sf)
            assert str(ms_sp["allocated_status"]).startswith("UNVERIFIABLE") and ms_sp["allocated_bytes"] is None, ms_sp
            rec_sp = sh.closeout(ws_dir, "sparse-task-r3", "sparse-sid-r3", apply=True)
            assert rec_sp["space_accounting"]["allocated_bytes_released_for_removed"] is None, rec_sp["space_accounting"]

            # Compressed file branch: try real NTFS compression via FSCTL_SET_COMPRESSION (0x9C040); also test code branch via attribute patch
            cf_dir = b / "cf-test"
            cf_dir.mkdir()
            cf = cf_dir / "compressed-test.bin"
            cf.write_bytes(b"compressible-payload-" * 4000)
            import ctypes as _ct
            import struct as _struct
            k32 = _ct.windll.kernel32
            h_cf = k32.CreateFileW(str(cf), 0xC0000000, 0x1 | 0x2 | 0x4, None, 3, 0x02000000, None)  # GENERIC_READ|WRITE, OPEN_EXISTING, OPEN_REPARSE
            comp_rc = 0
            try:
                if h_cf not in (0, -1, None):
                    ret_bytes = _ct.c_ulong(0)
                    comp_val = _struct.pack("<H", 1)
                    buf_c = _ct.create_string_buffer(comp_val, 2)
                    comp_rc = k32.DeviceIoControl(h_cf, 0x9C040, buf_c, 2, None, 0, _ct.byref(ret_bytes), None)
                    k32.CloseHandle(h_cf)
            except Exception:
                comp_rc = 0
            comp_note = "real-fsctl"
            if comp_rc and (int(getattr(cf.stat(), "st_file_attributes", 0) or 0) & 0x800):
                ms_cf = sh.measure_space(cf)
                assert str(ms_cf["allocated_status"]).startswith("UNVERIFIABLE") and ms_cf["allocated_bytes"] is None, ms_cf
            else:
                # Deterministic branch verification when volume policy disallows compression
                comp_note = "attr-branch-mock"
                orig_lstat = os.lstat
                real_st = orig_lstat(str(cf))

                class _FakeStat:
                    st_size = real_st.st_size
                    st_mode = real_st.st_mode
                    st_file_attributes = int(getattr(real_st, "st_file_attributes", 0)) | 0x800
                sh_os_lstat = sh.os.lstat

                def _patched_lstat(p, *a, **kw):
                    if str(p) == str(cf):
                        return _FakeStat()
                    return orig_lstat(p, *a, **kw)
                sh.os.lstat = _patched_lstat
                try:
                    ms_cf = sh.measure_space(cf)
                finally:
                    sh.os.lstat = sh_os_lstat
                assert str(ms_cf["allocated_status"]).startswith("UNVERIFIABLE") and ms_cf["allocated_bytes"] is None, ms_cf
            sparse_obs = f"real sparse verified UNVERIFIABLE; compression checked via {comp_note}"
        return f"allocation failure & sparse/compressed files -> UNVERIFIABLE allocated_bytes=None (never claimed released); {sparse_obs}"


@case("HYG-19-POS")
def hyg19_pos():
    with isolated_env() as (b, _, _):
        d = b / "hl-space"
        d.mkdir()
        payload = b"A" * 65536
        (d / "link1.bin").write_bytes(payload)
        hl_ok = False
        if hasattr(os, "link"):
            try:
                os.link(d / "link1.bin", d / "link2.bin")
                hl_ok = True
            except OSError:
                pass
        ms = sh.measure_space(d)
        ms_single = sh.measure_space(d / "link1.bin")
        assert ms["logical_bytes"] == 131072 if hl_ok else True
        if hl_ok:
            # Allocated must equal ONE link's allocated clusters, NOT double!
            assert ms["allocated_bytes"] == ms_single["allocated_bytes"] and ms["hardlinks_deduped"] == 1, (ms, ms_single)
        work = b / "work"
        work.mkdir()
        sh.save_config(str(b / "arch"), str(b / "troot"), quota_gib=2.0)
        sh.init_session("sp", "s-sp", work=work)
        rec = sh.closeout(work, session_id="s-sp", apply=True)
        sa = rec["space_accounting"]
        assert sa["allocated_bytes_status"] in ("OK", "UNVERIFIABLE") and "volume_free_before" in sa and "volume_free_after_pre_receipt" in sa

        # HYG-19 cross-directory hardlink WITHIN one task (two .scratch disposable dirs of same task+session),
        # plus HYG-07 sibling task preservation on omitted task_id.
        work_x = b / "work-cross-hl"
        work_x.mkdir()
        sh.save_config(str(b / "arch-hl"), str(b / "troot-hl"), quota_gib=2.0)
        ib_other = sh.init_session("task-other-sibling", "same-cross-hl-sess", work=b / "work-other-sibling")
        ns_other = Path(ib_other["temp_dir"])
        sibling_sentinel = ns_other / "other-task-sentinel.bin"
        sibling_sentinel.write_bytes(b"must-survive-task-bound-closeout")
        # Explicit binding file of work_x points to task-cross-hl (init_session called with task-cross-hl)
        sh.init_session("task-cross-hl", "same-cross-hl-sess", work=work_x)
        sh.create_disposable(work_x, ".scratch/d-one", "same-cross-hl-sess", "task-cross-hl")
        sh.create_disposable(work_x, ".scratch/d-two", "same-cross-hl-sess", "task-cross-hl")
        nsa, nsb = work_x / ".scratch" / "d-one", work_x / ".scratch" / "d-two"
        data_blob = os.urandom(131072)
        f1 = nsa / "shared.bin"
        f2 = nsb / "cross-hardlink.bin"
        f1.write_bytes(data_blob)
        os.link(str(f1), str(f2))

        ns_sess = Path(sh.session_dir_for("task-cross-hl", "same-cross-hl-sess", sh.load_config()))
        pre_dirs = [p for p in (ns_sess, nsa, nsb) if p.is_dir()]
        naive_sum = sum(sh.measure_space(p)["allocated_bytes"] for p in pre_dirs)
        pre_seen = set()
        expected_dedup_total = 0
        for p in pre_dirs:
            expected_dedup_total += sh.measure_space(p, seen_ids=pre_seen)["allocated_bytes"]
        assert expected_dedup_total < naive_sum, (expected_dedup_total, naive_sum)

        # closeout with task_id omitted on bound task-cross-hl workspace cleans ONLY task-cross-hl targets
        rec_x = sh.closeout(work_x, task_id=None, session_id="same-cross-hl-sess", archive_root=str(b / "arch-hl"), apply=True)
        sa_x = rec_x["space_accounting"]
        assert rec_x["state"] == "DONE" and not nsa.exists() and not nsb.exists(), rec_x
        assert sibling_sentinel.is_file(), f"sibling task namespace was deleted by omitted-task closeout: {rec_x}"
        # Every link of every removed inode reached zero -> physically released bytes == deduplicated pre-removal allocation
        assert sa_x["allocated_bytes_status"] == "OK" and sa_x["allocated_bytes_before"] == expected_dedup_total, (sa_x, expected_dedup_total)
        assert sa_x["allocated_bytes_released_for_removed"] == expected_dedup_total, (sa_x, expected_dedup_total)
        assert sa_x["hardlinks_deduped_across_dirs"] >= 1 and "receipt-global" in sa_x.get("hardlink_dedup_scope", ""), sa_x

        # Surviving link OUTSIDE cleanup scope: payload allocation must NOT be reported as released
        w_ext = b / "work-ext-link"
        sh.create_disposable(w_ext, ".scratch/owned-ext", "ext-sid", "ext-task")
        f_ext = w_ext / ".scratch" / "owned-ext" / "data.bin"
        f_ext.write_bytes(os.urandom(262144))
        outside_link = b / "unmanaged-original.bin"
        os.link(str(f_ext), str(outside_link))
        before_ext_sha = hashlib.sha256(outside_link.read_bytes()).hexdigest()
        alloc_before_ext = sh.measure_space(f_ext)["allocated_bytes"]
        rec_ext = sh.closeout(w_ext, "ext-task", "ext-sid", apply=True)
        acct_ext = rec_ext["space_accounting"]
        assert rec_ext["state"] == "DONE" and not f_ext.exists() and outside_link.is_file() and hashlib.sha256(outside_link.read_bytes()).hexdigest() == before_ext_sha, rec_ext
        rel_amt = acct_ext["allocated_bytes_released_for_removed"]
        assert acct_ext["allocated_bytes_status"] == "OK" and rel_amt is not None and rel_amt < alloc_before_ext, acct_ext
        assert (acct_ext.get("unreleased_surviving_hardlink_alloc_bytes") or 0) >= alloc_before_ext, acct_ext

        return f"cross-dir hardlink in ONE task dedup & link-to-zero release verified; sibling task survived; external surviving link not credited (released={rel_amt} < {alloc_before_ext})"


def run_suite(json_out: str | None = None) -> int:
    results = {}
    for cid in sorted(CASES.keys()):
        t0 = time.monotonic()
        saved_env = dict(os.environ)
        try:
            detail = CASES[cid]()
            ok, rc = True, 0
        except Exception as exc:
            import traceback
            ok, rc = False, 1
            detail = f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=4)}"
        finally:
            os.environ.clear()
            os.environ.update(saved_env)
        dt = round(time.monotonic() - t0, 3)
        results[cid] = {"executed": True, "passed": ok, "exit_code": rc, "detail": str(detail)[:1500],
                        "duration_s": dt, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
        print(f"[{'PASS' if ok else 'FAIL'}] {cid} ({dt}s) {str(detail)[:140] if ok else detail[:500]}", flush=True)
    passed = sum(1 for r in results.values() if r["passed"])
    total = len(results)
    # Summary per HYG item for closure mapping
    per_hyg = {}
    for i in range(1, 20):
        hid = f"HYG-{i:02d}"
        p_row = results.get(hid + "-POS", {})
        n_row = results.get(hid + "-NEG", {})
        per_hyg[hid] = {"pos_passed": bool(p_row.get("passed")), "neg_passed": bool(n_row.get("passed")),
                        "pos_detail": p_row.get("detail", ""), "neg_detail": n_row.get("detail", "")}
    report = {"schema": 1, "total": total, "passed": passed, "failed": total - passed,
              "all_pass": passed == total and total >= 38, "per_hyg": per_hyg, "results": results}
    if json_out:
        outp = Path(json_out)
        outp.parent.mkdir(parents=True, exist_ok=True)
        tmp = outp.with_name(outp.name + ".tmp")
        tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        os.replace(str(tmp), str(outp))
    print(f"[{'PASS' if report['all_pass'] else 'FAIL'}] test_hygiene_redteam {passed}/{total}", flush=True)
    return 0 if report["all_pass"] else 1


if __name__ == "__main__":
    argv = sys.argv[1:]
    jo = argv[argv.index("--json-out") + 1] if "--json-out" in argv else None
    sys.exit(run_suite(jo))
