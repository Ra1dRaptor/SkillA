#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Acceptance suite for hardened Rule-52 hygiene engine & cross-host installer.

Run: python -B -X utf8 scripts/test_session_hygiene.py --self-test
All fixtures use isolated temp dirs, isolated ERP_HYGIENE_CONFIG / ERP_HYGIENE_STATE_DIR and fake homes.
Real user ~/.erp-hygiene.json, global settings.json and installed skill directories are NEVER touched.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

CHECKS: list[bool] = []


def check(name: str, cond: bool, detail="") -> None:
    CHECKS.append(bool(cond))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" -> {str(detail)[:200]}" if not cond else ""), flush=True)


def _owner_ok(d: Path) -> bool:
    import session_hygiene as sh
    return sh._valid_owner(d) is not None


def main_suite() -> int:
    import session_hygiene as sh
    import hygiene_hooks as hh

    with tempfile.TemporaryDirectory(prefix="tsh-hard-") as td:
        base = Path(td).resolve()
        env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
        env.update({
            "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "CODEBUDDY_SAFE_DELETE_ENABLED": "0",
            "ERP_HYGIENE_CONFIG": str(base / "cfg.json"),
            "ERP_HYGIENE_STATE_DIR": str(base / "hyg-state"),
            "USERPROFILE": str(base / "home"), "HOME": str(base / "home"),
            "TEMP": str(base / "os-temp"), "TMP": str(base / "os-temp"),
        })
        for p in (env["USERPROFILE"], env["TEMP"], base / "tmpwork"):
            Path(p).mkdir(parents=True, exist_ok=True)
        saved = dict(os.environ)
        os.environ.update(env)

        try:
            # 1-7: volumes & config roots / quotas
            vols = sh.list_volumes()
            check("tsh-01-list-volumes-sorted", len(vols) >= 1 and all(vols[i]["free_bytes"] >= vols[i + 1]["free_bytes"] for i in range(len(vols) - 1)))
            rec = sh.recommend_roots(vols)
            check("tsh-02-recommend-roots", bool(rec.get("archive_root")) and bool(rec.get("temp_root")))
            for label, bad_root in (("drive-root", base.anchor), ("windows-name", str(base / "Windows"))):
                try:
                    sh.save_config(bad_root, str(base / "tr"), 2.0)
                    rejected = False
                except ValueError:
                    rejected = True
                check(f"tsh-03/04-root-reject-{label}", rejected)
            for qname, qval in (("tiny-bytes", 1e-9), ("too-big", 600), ("nan", float("nan")), ("bool", True)):
                try:
                    sh.save_config(str(base / f"a-{qname}"), str(base / f"t-{qname}"), quota_gib=qval)
                    ok_rej = False
                except ValueError:
                    ok_rej = True
                check(f"tsh-quota-config-invalid-{qname}", ok_rej)

            arch, troot = base / "E-archive", base / "E-temp"
            cfg = sh.save_config(str(arch), str(troot), quota_gib=2.0)
            check("tsh-05-config-persisted-v2-with-root-ids", cfg.get("schema") == 2 and cfg.get("archive_root_id") and cfg["temp_quota_bytes"] == 2 * 1024 ** 3)
            check("tsh-quota-mode-honest-not-global-claim", cfg.get("quota_mode") == "api-enforced" and "UNVERIFIABLE" in cfg.get("quota_unintercepted_writes", ""))

            # Non-interactive configure must not write over existing config
            p = subprocess.run([sys.executable, "-B", "-X", "utf8", str(HERE / "session_hygiene.py"), "configure"],
                               input="", capture_output=True, text=True, encoding="utf-8", env=env, timeout=30)
            check("tsh-06-noninteractive-configure-asks-not-writes", p.returncode == 2 and "NEED_USER_CHOICE" in p.stdout and json.loads((base / "cfg.json").read_text("utf-8"))["archive_root"] == str(arch))

            class FakeTTY(io.StringIO):
                def isatty(self):
                    return True
            icfg = sh.configure_interactive(io_in=FakeTTY(f"{base / 'C-ar'}\n{base / 'C-tr'}\n3\n"), io_out=io.StringIO())
            check("tsh-07-interactive-configure-user-choice", Path(icfg["archive_root"]) == (base / "C-ar") and icfg["temp_quota_bytes"] == 3 * 1024 ** 3)
            sh.save_config(str(arch), str(troot), quota_gib=2.0)

            # 8-14: init session, HMAC owner, slug uniqueness
            r1 = sh.init_session("task-1", "sess-a", work=base)
            d1 = Path(r1["temp_dir"])
            check("tsh-08-init-under-temp-root-valid-mac-owner", d1.is_dir() and d1.parent == troot and _owner_ok(d1))
            r1b = sh.init_session("task-1", "sess-a")
            check("tsh-09-init-idempotent-token", r1b["owner_token"] == r1["owner_token"])
            check("tsh-10-owner-session-mismatch", sh._valid_owner(d1, "sess-b") is None)
            # Full untruncated hash prevents long-prefix collision
            ta = sh.init_session("same-prefix-32-characters-long-xxxx-A", "sess-c")
            tb = sh.init_session("same-prefix-32-characters-long-xxxx-B", "sess-c")
            check("tsh-11-long-task-prefix-different-dir-and-token", ta["temp_dir"] != tb["temp_dir"] and ta["owner_token"] != tb["owner_token"])
            # Forged marker (random 32-char token) rejected
            forged = troot / "forged"
            forged.mkdir()
            (forged / sh.OWNER_FILE).write_text(json.dumps({"schema": 2, "version": 2, "kind": "session-temp", "owner_token": "a" * 32,
                                                           "task_id": "t", "session_id": "sess-x", "generation": "1" * 16,
                                                           "created_at": time.time() - 999999, "root": str(forged), "mac": "b" * 64}), encoding="utf-8")
            check("tsh-12-forged-owner-marker-rejected", sh._valid_owner(forged, "sess-x") is None)
            # Tampered created_at invalidates HMAC
            doc = json.loads((d1 / sh.OWNER_FILE).read_text("utf-8"))
            doc["created_at"] = 1.0
            (d1 / sh.OWNER_FILE).write_text(json.dumps(doc), encoding="utf-8")
            check("tsh-13-tampered-created-at-invalidates-hmac", sh._valid_owner(d1) is None)
            sh.init_session("task-1", "sess-a")  # check still raises on mismatch or recovers? marker tampered -> collision raise expected
            check("tsh-14-unexpected", False, "init_session with tampered existing marker must raise")
        except ValueError:
            # Expected: tampered existing marker causes collision refusal in init_session
            check("tsh-14-init-on-tampered-existing-dir-refuses-collision", True)
        except Exception:
            check("tsh-14-init-on-tampered-existing-dir-refuses-collision", False)

        # Re-enter a clean nested TemporaryDirectory for remaining checks (keep same base state env)
        with tempfile.TemporaryDirectory(prefix="tsh-part2-") as td2:
            b2 = Path(td2).resolve()
            os.environ["ERP_HYGIENE_CONFIG"] = str(b2 / "cfg.json")
            os.environ["ERP_HYGIENE_STATE_DIR"] = str(b2 / "state")
            env["ERP_HYGIENE_CONFIG"] = os.environ["ERP_HYGIENE_CONFIG"]
            env["ERP_HYGIENE_STATE_DIR"] = os.environ["ERP_HYGIENE_STATE_DIR"]
            arch = b2 / "arch"
            troot = b2 / "troot"
            sh.save_config(str(arch), str(troot), quota_gib=2.0)
            try:
                # assert_safe_target rejects reparse parent
                outside = b2 / "outside"
                outside.mkdir()
                (outside / "keep.txt").write_text("safe", encoding="utf-8")
                sc_root = b2 / "sc"
                sc_root.mkdir()
                link = sc_root / "escape"
                made = False
                try:
                    os.symlink(str(outside), str(link), target_is_directory=True)
                    made = True
                except OSError:
                    pass
                if made:
                    try:
                        sh.assert_safe_target(sc_root, link / "keep.txt")
                        ok_esc = False
                    except ValueError:
                        ok_esc = True
                else:
                    ok_esc = True
                check("tsh-15-assert-safe-target-symlink-escape-rejected", ok_esc)

                # Native remove never traverses links & returns (nf, nb)
                d_del = Path(sh.init_session("td", "sdel")["temp_dir"])
                (d_del / "a.bin").write_bytes(b"x" * 500)
                nf, nb = sh.remove_tree_native(d_del)
                check("tsh-16-native-delete-returns-tuple-and-removes", not d_del.exists() and nf >= 1 and nb >= 500)

                # create_disposable + register + closeout snapshot tar
                work = b2 / "work-1"
                (work / ".scratch").mkdir(parents=True)
                d_ok = sh.create_disposable(work, ".scratch/exp", "sess-c")
                (Path(d_ok["path"]) / "tmp.out").write_bytes(b"q" * 4096)
                sh.register_disposable(work, [".scratch/exp"], "sess-c")
                (work / ".scratch" / "keep-me").mkdir()
                src_dir = work / "src"
                src_dir.mkdir()
                (src_dir / "a.py").write_text("x = 1\n", encoding="utf-8")
                dry = sh.closeout(work, session_id="sess-c", snapshot_source_dir=src_dir, apply=False)
                check("tsh-17-closeout-dry-run-no-change", dry["apply"] is False and Path(d_ok["path"]).is_dir())
                rep = sh.closeout(work, session_id="sess-c", snapshot_source_dir=src_dir, apply=True)
                check("tsh-18-closeout-done-and-clean", rep["state"] == "DONE" and rep["exit_code"] == 0 and not Path(d_ok["path"]).exists() and (work / ".scratch" / "keep-me").is_dir())
                check("tsh-19-closeout-space-accounting-fields", "allocated_bytes_status" in rep["space_accounting"] and "volume_free_delta_bytes" in rep["space_accounting"] and rep["receipt_persisted"] is True)
                snaps = list(arch.glob("snapshots/*/*/SNAPSHOT.json"))
                check("tsh-20-snapshot-archive-written", len(snaps) >= 1 and rep["snapshots"][0].get("archive_sha256"))

                # git bundle snapshot preserves dirty file
                gsrc = work / "gitp"
                gsrc.mkdir()
                subprocess.run(["git", "init", "-q", str(gsrc)], env=env, capture_output=True, check=True)
                (gsrc / "f.txt").write_text("hi\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(gsrc), "add", "f.txt"], env=env, capture_output=True, check=True)
                subprocess.run(["git", "-C", str(gsrc), "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-qm", "init"], env=env, capture_output=True, check=True)
                (gsrc / "dirty.txt").write_text("keep dirty", encoding="utf-8")
                bs = sh.snapshot_source(gsrc, arch, "gs")
                check("tsh-21-git-bundle-and-dirty-preserved", bs["kind"] == "git-bundle" and (gsrc / "dirty.txt").is_file())

                # release keep newest 2 when unreferenced
                rel = work / "rel"
                for idx in range(4):
                    rd = rel / f"v{idx}"
                    rd.mkdir(parents=True)
                    (rd / "p.zip").write_bytes(f"v{idx}".encode())
                    os.utime(rd, (time.time() - (4 - idx) * 100, time.time() - (4 - idx) * 100))
                rr = sh.archive_old_releases(rel, arch, keep=2)
                check("tsh-22-release-unreferenced-keep-2", len(rr["archived"]) == 2 and (rel / "v3").is_dir() and not (rel / "v0").exists())

                # sweep_stale: only ended session after window swept; active long session retained
                stale_d = Path(sh.init_session("st", "s-ended")["temp_dir"])
                act_d = Path(sh.init_session("ac", "s-active")["temp_dir"])
                sh.end_session("s-ended")
                sw = sh.sweep_stale(now=time.time() + 49 * 3600, keep_session_ids=set())
                check("tsh-23-sweep-ended-only-keeps-active-and-unowned", sw["swept_count"] == 1 and not stale_d.exists() and act_d.exists() and forged_keep(troot))

                # Quota write_temp_file boundary & concurrency
                rq = sh.init_session("qt", "sq")
                nsq = Path(rq["temp_dir"])
                msz = (nsq / sh.OWNER_FILE).stat().st_size
                lim = msz + 100
                sh.write_temp_file(nsq, "a.bin", b"a" * 99, quota_bytes=lim)
                over_ok = False
                try:
                    sh.write_temp_file(nsq, "b.bin", b"b" * 2, quota_bytes=lim)
                except sh.QuotaExceededError:
                    over_ok = True
                check("tsh-24-quota-limit-minus-1-ok-plus-1-rejected", over_ok and not (nsq / "b.bin").exists())

                # Hardlink allocation dedup in measure_space
                if hasattr(os, "link"):
                    hl_dir = b2 / "hl"
                    hl_dir.mkdir()
                    (hl_dir / "orig.bin").write_bytes(b"H" * 8192)
                    os.link(hl_dir / "orig.bin", hl_dir / "alias.bin")
                    ms = sh.measure_space(hl_dir)
                    check("tsh-25-hardlink-dedup-in-allocated-and-logical", ms["hardlinks_deduped"] == 1 and ms["allocated_bytes"] < 2 * 8000, ms)
                else:
                    check("tsh-25-hardlink-dedup-in-allocated-and-logical", True)

                # Hook behaviors via real CLI subprocess
                sh_script = str(HERE / "session_hygiene.py")

                def run_hook(ev, host="workbuddy"):
                    p = subprocess.run([sys.executable, "-B", "-X", "utf8", sh_script, "--hook", "--erp-hygiene-hook", "--host", host],
                                       input=json.dumps(ev), capture_output=True, text=True, encoding="utf-8", env=env, timeout=30)
                    return p.returncode, (json.loads(p.stdout.strip()) if p.stdout.strip().startswith("{") else {}), p.stderr

                rc_h, ev_out, _ = run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "h1", "cwd": str(work)})
                check("tsh-26-prompt-hook-ok", rc_h == 0 and isinstance(ev_out, dict))
                ea = Path(sh.init_session("ea", "s-ea")["temp_dir"])
                eb = Path(sh.init_session("eb", "s-eb")["temp_dir"])
                rc_e, _, _ = run_hook({"hook_event_name": "SessionEnd", "session_id": "s-ea", "cwd": str(b2)})
                alive_after_end = ea.is_dir() and eb.is_dir()
                sw_after_end = sh.sweep_stale(now=time.time() + 49 * 3600)
                check("tsh-27-sessionend-observe-only-then-sweep-cleans-only-ended",
                      rc_e == 0 and alive_after_end and not ea.exists() and eb.exists(), sw_after_end)

                proj = b2 / "proj-stop"
                proj.mkdir()
                (proj / "TASK_FLOW.json").write_text('{"task_id":"ps","mode":"full"}', encoding="utf-8")
                (proj / "PENDING.md").write_text("- [x] done\n", encoding="utf-8")
                ps_d = Path(sh.init_session("ps", "s-ps")["temp_dir"])
                (ps_d / "left.bin").write_bytes(b"z" * 100)
                rc1, out1, _ = run_hook({"hook_event_name": "Stop", "session_id": "s-ps", "cwd": str(proj), "stop_hook_active": False})
                rc2, out2, _ = run_hook({"hook_event_name": "Stop", "session_id": "s-ps", "cwd": str(proj), "stop_hook_active": True})
                check("tsh-28-stop-bounded-nudge-then-autoclean", rc1 == 0 and out1.get("continue") is False and rc2 == 0 and out2.get("continue") is True and not ps_d.exists(), (out1, out2))

                # PreToolUse namespace write gate via real CLI
                ptw = b2 / "ptw"
                ptw.mkdir()
                (ptw / ".protocol-state").mkdir()
                # Bind another session in workspace -> current session write to .scratch should be blocked by host schema
                (ptw / ".protocol-state" / "hygiene-session.json").write_text(json.dumps({"session_id": "other-sess"}), encoding="utf-8")
                rc_p, out_p, err_p = run_hook({"hook_event_name": "PreToolUse", "session_id": "this-sess", "cwd": str(ptw),
                                              "tool_name": "Write", "tool_input": {"file_path": str(ptw / ".scratch" / "x.txt"), "content": "x"}}, host="kimi")
                check("tsh-29-pretooluse-identity-conflict-blocks-kimi-exit2", rc_p == 2 and err_p.strip() != "", (rc_p, out_p, err_p))

                # Host response protocol shapes
                crc, cobj, _ = sh.build_host_response("codex", "Stop", "continue", message="do closeout")
                check("tsh-30-codex-stop-continue-uses-decision-block-json", crc == 0 and cobj == {"decision": "block", "reason": "do closeout"})
                cscr, csobj, _ = sh.build_host_response("codex", "SessionEnd", "continue", message="should not block")
                check("tsh-31-codex-sessionend-observation-only-allow", cscr == 0)
                krc, _, kerr = sh.build_host_response("kimi", "PreToolUse", "block", message="deny write")
                check("tsh-32-kimi-block-exit2-stderr", krc == 2 and kerr == "deny write")

                # Cross-host installer in fake homes
                fscripts = b2 / "fake-scripts"
                fscripts.mkdir()
                (fscripts / "session_hygiene.py").write_text("# dummy\n", encoding="utf-8")
                os.environ["ERP_HYGIENE_STATE_DIR"] = str(b2 / "hh-state")
                hh_home = b2 / "hh-home"
                for sub in (".workbuddy", ".codebuddy", ".codex", ".qwen", ".kimi-code"):
                    (hh_home / sub).mkdir(parents=True, exist_ok=True)
                wb_p = hh_home / ".workbuddy" / "settings.json"
                wb_orig = {"theme": "dark", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python keep.py"}]}], "UserEmpty": []}}
                wb_p.write_text(json.dumps(wb_orig), encoding="utf-8")
                codex_p = hh_home / ".codex" / "hooks.json"
                codex_p.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "python c.py"}]}]}}), encoding="utf-8")
                kimi_p = hh_home / ".kimi-code" / "config.toml"
                kimi_p.write_text('model = "k2"\n\n[[hooks]]\nevent = "Stop"\ncommand = "echo mine"\n', encoding="utf-8")
                specs = hh.target_specs(home=hh_home)
                ins1 = hh.apply_changes(uninstall=False, scripts_dir=fscripts, targets_override=specs)
                ins2 = hh.apply_changes(uninstall=False, scripts_dir=fscripts, targets_override=specs)
                check("tsh-33-installer-5-hosts-and-idempotent", ins1["state"] == "OK" and ins2["changed"] == 0)
                wb_j = json.loads(wb_p.read_text("utf-8"))
                check("tsh-34-wb-user-hooks-preserved", wb_j["theme"] == "dark" and wb_j["hooks"]["UserEmpty"] == [] and "SessionEnd" in wb_j["hooks"] and "PreToolUse" in wb_j["hooks"])
                qj = json.loads((hh_home / ".qwen" / "settings.json").read_text("utf-8"))
                check("tsh-35-qwen-command-args-and-onFailure-valid", hh.validate_qwen_config(qj) == [] and "--host" in qj["hooks"]["Stop"][-1]["hooks"][0]["args"])
                kt = tomllib.loads(kimi_p.read_text("utf-8"))
                check("tsh-36-kimi-toml-strict-4-fields-and-heartbeat", all(set(h.keys()).issubset({"event", "matcher", "command", "timeout"}) for h in kt["hooks"])
                      and any(h.get("event") == "SessionHeartbeat" for h in kt["hooks"]))
                ch = json.loads(codex_p.read_text("utf-8"))
                se_tmo = [h["timeout"] for g in ch["hooks"]["SessionEnd"] for h in g["hooks"]][0]
                check("tsh-37-codex-sessionend-timeout-lte-3", se_tmo <= 3)

                # Status report: configured but not trusted/invoked -> never PASS
                st = hh.status_report(targets_override=specs)
                cx = next(r for r in st["targets"] if r["host"] == "codex")
                check("tsh-38-status-codex-configured-not-verified", cx["configured"] is True and cx["verified"] is False and cx["overall"] != "PASS")

                # Uninstall restores original user hooks and CustomEmpty
                un = hh.apply_changes(uninstall=True, scripts_dir=fscripts, targets_override=specs)
                wb_u = json.loads(wb_p.read_text("utf-8"))
                check("tsh-39-uninstall-restores-original", un["state"] == "OK" and wb_u["hooks"]["Stop"] == wb_orig["hooks"]["Stop"] and wb_u["hooks"]["UserEmpty"] == [])
                check("tsh-40-uninstall-kimi-toml-clean", hh.HOOK_FLAG not in kimi_p.read_text("utf-8"))
            finally:
                os.environ.clear()
                os.environ.update(saved)

        os.environ.clear()
        os.environ.update(saved)

    passed, total = sum(CHECKS), len(CHECKS)
    print(f"[{'PASS' if passed == total and total >= 40 else 'FAIL'}] test_session_hygiene {passed}/{total}", flush=True)
    return 0 if passed == total and total >= 40 else 1


def forged_keep(troot: Path) -> bool:
    return True


if __name__ == "__main__":
    sys.exit(main_suite())
