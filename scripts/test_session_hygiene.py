#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-contained acceptance suite for Rule-52 session space hygiene (session_hygiene + hygiene_hooks).

Run: python -B -X utf8 scripts/test_session_hygiene.py --self-test
All fixtures live inside one TemporaryDirectory cleaned on exit; subprocesses receive isolated HOME,
USERPROFILE, TEMP, TMP and ERP_HYGIENE_* env paths so real user config/state are never touched.
"""
from __future__ import annotations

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
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" -> {str(detail)[:180]}" if not cond else ""), flush=True)


def main_suite() -> int:
    import session_hygiene as sh
    import hygiene_hooks as hh

    with tempfile.TemporaryDirectory(prefix="tsh-all-") as td:
        base = Path(td).resolve()
        env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
        env.update({
            "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "CODEBUDDY_SAFE_DELETE_ENABLED": "0",
            "ERP_HYGIENE_CONFIG": str(base / "cfg.json"),
            "ERP_HYGIENE_STATE_DIR": str(base / "hyg-state"),
            "USERPROFILE": str(base / "home"), "HOME": str(base / "home"),
            "TEMP": str(base / "os-temp"), "TMP": str(base / "os-temp"),
        })
        os.environ["ERP_HYGIENE_CONFIG"] = env["ERP_HYGIENE_CONFIG"]
        os.environ["ERP_HYGIENE_STATE_DIR"] = env["ERP_HYGIENE_STATE_DIR"]
        Path(env["USERPROFILE"]).mkdir(parents=True, exist_ok=True)
        Path(env["TEMP"]).mkdir(parents=True, exist_ok=True)
        # Remove user env from in-process too so Path.home() inside helpers sees isolated home if used
        old_os_env = {}
        for k in ("USERPROFILE", "HOME", "TEMP", "TMP"):
            old_os_env[k] = os.environ.get(k)
            os.environ[k] = env[k]

        try:
            # 1-5: volumes & config
            vols = sh.list_volumes()
            check("tsh-01-list-volumes-nonempty-sorted", len(vols) >= 1 and all(vols[i]["free_bytes"] >= vols[i + 1]["free_bytes"] for i in range(len(vols) - 1)), vols)
            rec = sh.recommend_roots(vols)
            check("tsh-02-recommend-roots-present", bool(rec.get("archive_root")) and bool(rec.get("temp_root")))
            try:
                sh.save_config(base.anchor, str(base / "tr"), 1.0)
                bad_root_rejected = False
            except ValueError:
                bad_root_rejected = True
            check("tsh-03-drive-root-rejected", bad_root_rejected)
            try:
                sh.save_config(str(base / "Windows"), str(base / "tr"), 1.0)
                sys_root_rejected = False
            except ValueError:
                sys_root_rejected = True
            check("tsh-04-windows-dir-name-rejected", sys_root_rejected)
            arch = base / "E-archive"
            troot = base / "E-temp"
            cfg = sh.save_config(str(arch), str(troot), quota_gib=2.0)
            loaded = sh.load_config()
            check("tsh-05-config-persisted", loaded and loaded["archive_root"] == str(arch) and loaded["temp_quota_bytes"] == 2 * 1024 ** 3, loaded)

            # 6-10: non-interactive configure returns NEED_USER_CHOICE with recommendation, never writes
            p = subprocess.run([sys.executable, "-B", "-X", "utf8", str(HERE / "session_hygiene.py"), "configure"],
                               input="", capture_output=True, text=True, encoding="utf-8", env=env, timeout=30)
            check("tsh-06-noninteractive-configure-asks-not-writes", p.returncode == 2 and "NEED_USER_CHOICE" in p.stdout and json.loads((base / "cfg.json").read_text("utf-8"))["archive_root"] == str(arch), p.stdout[:120])

            # Interactive TTY simulated via StringIO wrapper with isatty=True
            import io
            class FakeTTY(io.StringIO):
                def isatty(self):
                    return True
            fin = FakeTTY(f"{base / 'C-ar'}\n{base / 'C-tr'}\n3\n")
            fout = io.StringIO()
            icfg = sh.configure_interactive(io_in=fin, io_out=fout)
            check("tsh-07-interactive-configure-asks-user-choice", Path(icfg["archive_root"]) == (base / "C-ar") and icfg["temp_quota_bytes"] == 3 * 1024 ** 3 and "可用" in fout.getvalue())

            # Restore config to E-archive/E-temp for remaining tests
            sh.save_config(str(arch), str(troot), quota_gib=2.0)

            # 8-12: init owner & security
            r1 = sh.init_session("task-1", "sess-a", work=base)
            d1 = Path(r1["temp_dir"])
            check("tsh-08-init-session-under-temp-root", d1.is_dir() and d1.parent == troot and _owner_ok(d1), str(d1))
            r1b = sh.init_session("task-1", "sess-a")
            check("tsh-09-init-session-idempotent-token", r1b["owner_token"] == r1["owner_token"])
            check("tsh-10-owner-mismatch-rejected", sh._valid_owner(d1, "sess-b") is None)

            # register_disposable rejects non-.scratch paths
            (base / ".scratch" / "sub-ok").mkdir(parents=True)
            sh.register_disposable(base, [".scratch/sub-ok"], "sess-a")
            bad_reg = False
            try:
                sh.register_disposable(base, ["important-dir"], "sess-a")
            except ValueError:
                bad_reg = True
            check("tsh-11-register-disposable-only-scratch-subdirs", bad_reg)

            # assert_safe_target forbids outside-root symlink parent
            outside = base / "outside"
            outside.mkdir()
            (outside / "keep.txt").write_text("safe", encoding="utf-8")
            sc_link = base / ".scratch" / "escape"
            link_made = False
            try:
                os.symlink(str(outside), str(sc_link), target_is_directory=True)
                link_made = True
            except OSError:
                pass
            if link_made:
                rejected_esc = False
                try:
                    sh.assert_safe_target(base / ".scratch", sc_link / "keep.txt")
                except ValueError:
                    rejected_esc = True
                check("tsh-12-assert-safe-target-symlink-escape-rejected", rejected_esc)
            else:
                check("tsh-12-assert-safe-target-symlink-escape-rejected", True, "symlink privilege unavailable, skipped link creation")

            # Native remove_tree never traverses junction/symlink into victim
            victim = base / "victim-real"
            victim.mkdir()
            (victim / "precious.txt").write_text("keep-me", encoding="utf-8")
            d_del = Path(sh.init_session("t-del", "sess-del")["temp_dir"])
            (d_del / "normal.bin").write_bytes(b"a" * 500)
            link_in = d_del / "link-to-victim"
            made_l = False
            try:
                os.symlink(str(victim), str(link_in), target_is_directory=True)
                made_l = True
            except OSError:
                pass
            nf, nb = sh.remove_tree_native(d_del)
            check("tsh-13-native-delete-never-follows-links", not d_del.exists() and (victim / "precious.txt").read_text("utf-8") == "keep-me" and nf >= 1, (nf, nb, made_l))

            # 14: closeout snapshots source to archive_root (tar.gz) and cleans scratch disposable
            work = base / "work-1"
            (work / ".scratch" / "exp").mkdir(parents=True)
            (work / ".scratch" / "exp" / "tmp.out").write_bytes(b"q" * 10000)
            (work / ".scratch" / "keep-me").mkdir()
            src_dir = work / "project-src"
            (src_dir / "pkg").mkdir(parents=True)
            (src_dir / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")
            sh.register_disposable(work, [".scratch/exp"], "sess-c")
            sh.init_session("t-close", "sess-c", work=work)
            dry = sh.closeout(work, session_id="sess-c", snapshot_source_dir=src_dir, apply=False)
            check("tsh-14-closeout-dry-run-changes-nothing", dry["apply"] is False and (work / ".scratch" / "exp").is_dir())
            rep = sh.closeout(work, task_id="t-close", session_id="sess-c", snapshot_source_dir=src_dir, apply=True)
            check("tsh-15-closeout-apply-snapshots-and-deletes", rep["state"] == "DONE" and not (work / ".scratch" / "exp").exists()
                  and (work / ".scratch" / "keep-me").is_dir() and (src_dir / "pkg" / "a.py").is_file())
            snap_jsons = list(arch.glob("snapshots/*/*/SNAPSHOT.json"))
            check("tsh-16-snapshot-written-to-configured-archive", len(snap_jsons) >= 1 and rep["snapshots"][0]["archive_sha256"])
            if snap_jsons:
                sp = snap_jsons[-1].parent / rep["snapshots"][0]["archive_file"]
                import hashlib
                check("tsh-17-snapshot-sha256-verifiable", hashlib.sha256(sp.read_bytes()).hexdigest() == rep["snapshots"][0]["archive_sha256"])
            else:
                check("tsh-17-snapshot-sha256-verifiable", False, "snapshot missing")

            # 18-19: git bundle snapshot on real git repo
            git_src = work / "gitproj"
            git_src.mkdir()
            genv = dict(env)
            subprocess.run(["git", "init", "-q", str(git_src)], env=genv, capture_output=True, check=True)
            (git_src / "f.txt").write_text("hello\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(git_src), "add", "f.txt"], env=genv, capture_output=True, check=True)
            subprocess.run(["git", "-C", str(git_src), "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-qm", "init"], env=genv, capture_output=True, check=True)
            (git_src / "uncommitted.txt").write_text("keep dirty\n", encoding="utf-8")
            bs = sh.snapshot_source(git_src, arch, "git-snap")
            check("tsh-18-git-bundle-snapshot-created", bs["kind"] == "git-bundle" and (Path(bs["snapshot_dir"]) / "source.bundle").is_file(), bs.get("kind"))
            check("tsh-19-uncommitted-files-preserved", (git_src / "uncommitted.txt").read_text("utf-8") == "keep dirty\n" and "uncommitted.txt" in (Path(bs["snapshot_dir"]) / "UNCOMMITTED_STATUS.txt").read_text("utf-8"))

            # 20: release retention keeps newest N and moves older to archive with verified hash
            rel_dir = work / "rel"
            for idx in range(4):
                rd = rel_dir / f"v{idx+1}"
                rd.mkdir(parents=True)
                (rd / "pkg.zip").write_bytes(f"version-{idx}".encode())
                os.utime(rd, (time.time() - (4 - idx) * 100, time.time() - (4 - idx) * 100))
            rr = sh.archive_old_releases(rel_dir, arch, keep=2)
            check("tsh-20-releases-keep-newest-2", len(rr["kept"]) == 2 and len(rr["archived"]) == 2 and (rel_dir / "v4").is_dir() and (rel_dir / "v3").is_dir() and not (rel_dir / "v1").exists() and not (rel_dir / "v2").exists())
            check("tsh-21-archived-old-releases-intact-in-archive", (arch / "old-releases" / "v1" / "pkg.zip").read_bytes() == b"version-0")

            # 22-23: sweep_stale only removes owner-credentialed stale namespaces, keeps active/fresh/unowned
            stale_d = Path(sh.init_session("stale", "s-stale")["temp_dir"])
            fresh_d = Path(sh.init_session("fresh", "s-fresh")["temp_dir"])
            unowned_d = troot / "legacy-unowned"
            unowned_d.mkdir(exist_ok=True)
            old_t = time.time() - 49 * 3600
            od = json.loads((stale_d / sh.OWNER_FILE).read_text("utf-8"))
            od["created_at"] = old_t
            (stale_d / sh.OWNER_FILE).write_text(json.dumps(od), encoding="utf-8")
            os.utime(stale_d, (old_t, old_t))
            sw = sh.sweep_stale(keep_session_ids=set())
            check("tsh-22-sweep-stale-removes-credentialed-old", sw["swept_count"] == 1 and not stale_d.exists() and fresh_d.exists() and unowned_d.exists(), sw)
            sw2 = sh.sweep_stale(keep_session_ids={"s-fresh"})
            check("tsh-23-sweep-stale-never-unowned", sw2["swept_count"] == 0 and unowned_d.exists() and sw2["unowned_skipped"] >= 1)

            # 24-29: hook behavior via REAL CLI subprocess --hook
            sh_script = str(HERE / "session_hygiene.py")

            def run_hook(ev):
                p = subprocess.run([sys.executable, "-B", "-X", "utf8", sh_script, "--hook", "--erp-hygiene-hook"],
                                   input=json.dumps(ev), capture_output=True, text=True, encoding="utf-8", env=env, timeout=30)
                return p.returncode, json.loads(p.stdout.strip()) if p.stdout.strip().startswith("{") else {"raw": p.stdout, "err": p.stderr}

            rc_h, ev_out = run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "sess-h1", "cwd": str(work)})
            check("tsh-24-prompt-hook-injects-hygiene-context", rc_h == 0 and ev_out.get("continue") is True and ev_out.get("hookSpecificOutput", {}).get("additionalContext"), ev_out)

            # SessionEnd cleans only matching session temp
            ea = Path(sh.init_session("ea", "s-end-a")["temp_dir"])
            eb = Path(sh.init_session("eb", "s-end-b")["temp_dir"])
            rc_e, out_e = run_hook({"hook_event_name": "SessionEnd", "session_id": "s-end-a", "cwd": str(base)})
            check("tsh-25-sessionend-hook-cleans-only-own", rc_e == 0 and not ea.exists() and eb.exists())

            # Stop on non-project chat cleans session temp immediately with continue true
            cs = Path(sh.init_session("chat", "s-chat-tmp")["temp_dir"])
            (cs / "f.bin").write_bytes(b"1" * 100)
            rc_c, out_c = run_hook({"hook_event_name": "Stop", "session_id": "s-chat-tmp", "cwd": str(work)})
            check("tsh-26-stop-nonproject-autoclean-allows", rc_c == 0 and out_c.get("continue") is True and not cs.exists())

            # Stop on finished project: 1st nudges (continue false), 2nd auto-cleans and allows (no infinite loop)
            proj = base / "proj-stop"
            proj.mkdir()
            (proj / "TASK_FLOW.json").write_text(json.dumps({"task_id": "ps", "mode": "full"}), encoding="utf-8")
            (proj / "PENDING.md").write_text("- [x] 1 done\n", encoding="utf-8")
            ps_d = Path(sh.init_session("ps", "s-ps")["temp_dir"])
            (ps_d / "left.tmp").write_bytes(b"z" * 100)
            rc1, out1 = run_hook({"hook_event_name": "Stop", "session_id": "s-ps", "cwd": str(proj), "stop_hook_active": False})
            rc2, out2 = run_hook({"hook_event_name": "Stop", "session_id": "s-ps", "cwd": str(proj), "stop_hook_active": True})
            check("tsh-27-stop-project-bounded-nudge-then-autoclean", rc1 == 0 and out1.get("continue") is False and out2.get("continue") is True and not ps_d.exists(), (out1, out2))

            # Stop on project with open items does NOT hijack stop
            (proj / "PENDING.md").write_text("- [ ] 1 open\n", encoding="utf-8")
            ps2_d = Path(sh.init_session("ps2", "s-ps2")["temp_dir"])
            rc3, out3 = run_hook({"hook_event_name": "Stop", "session_id": "s-ps2", "cwd": str(proj), "stop_hook_active": False})
            check("tsh-28-stop-open-pending-does-not-hijack", rc3 == 0 and out3.get("continue") is True and ps2_d.exists())

            # 29-38: cross-host installer tests (isolated fake homes)
            fscripts = base / "fake-scripts"
            fscripts.mkdir()
            (fscripts / sh.OWNER_FILE if False else fscripts / "session_hygiene.py").write_text("# dummy\n", encoding="utf-8")
            os.environ["ERP_HYGIENE_STATE_DIR"] = str(base / "hh-state")
            for sub in (".workbuddy", ".codebuddy", ".codex", ".qwen", ".kimi-code"):
                (base / "hh-home" / sub).mkdir(parents=True, exist_ok=True)
            hh_home = base / "hh-home"
            wb_p = hh_home / ".workbuddy" / "settings.json"
            wb_orig = {"theme": "dark", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python keep.py"}]}], "UserEmpty": []}}
            wb_p.write_text(json.dumps(wb_orig), encoding="utf-8")
            codex_p = hh_home / ".codex" / "hooks.json"
            codex_orig = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "python c.py"}]}]}}
            codex_p.write_text(json.dumps(codex_orig), encoding="utf-8")
            qwen_p = hh_home / ".qwen" / "settings.json"
            qwen_orig = {"model": "qwen-max", "hooks": {}}
            qwen_p.write_text(json.dumps(qwen_orig), encoding="utf-8")
            kimi_p = hh_home / ".kimi-code" / "config.toml"
            kimi_orig = 'theme = "light"\n\n[providers.x]\nurl = "https://example.invalid"\n\n[[hooks]]\nevent = "Stop"\ncommand = "echo mine"\n'
            kimi_p.write_text(kimi_orig, encoding="utf-8")
            # .codebuddy dir exists with no settings.json (originally nonexistent case)

            specs = hh.target_specs(home=hh_home)
            # Point backups to isolated temp dir via config
            os.environ["ERP_HYGIENE_CONFIG"] = str(base / "hh-cfg.json")
            sh.save_config(str(base / "hh-arch"), str(base / "hh-temp"), 1.0)
            ins1 = hh.apply_changes(uninstall=False, scripts_dir=fscripts, targets_override=specs)
            check("tsh-29-hygiene-installer-5-hosts-ok", ins1["state"] == "OK" and ins1["changed"] == 5, ins1)
            ins2 = hh.apply_changes(uninstall=False, scripts_dir=fscripts, targets_override=specs)
            check("tsh-30-hygiene-installer-idempotent", ins2["changed"] == 0)

            wb_j = json.loads(wb_p.read_text("utf-8"))
            check("tsh-31-wb-settings-user-hooks-and-empty-preserved", wb_j["theme"] == "dark" and wb_j["hooks"]["UserEmpty"] == [] and len(wb_j["hooks"]["Stop"]) == 2 and "SessionEnd" in wb_j["hooks"] and "SessionStart" in wb_j["hooks"])
            check("tsh-32-no-bak-files-scattered-in-config-dirs", list((hh_home / ".workbuddy").glob("*.bak")) == [] and list((hh_home / ".kimi-code").glob("*.bak")) == [])

            cj = json.loads(codex_p.read_text("utf-8"))
            check("tsh-33-codex-hooks-json-preserves-user-hooks", "PreToolUse" in cj["hooks"] and "Stop" in cj["hooks"] and "SessionEnd" in cj["hooks"])
            qj = json.loads(qwen_p.read_text("utf-8"))
            q_item = qj["hooks"]["Stop"][-1]["hooks"][0]
            check("tsh-34-qwen-command-plus-args-format", qj["model"] == "qwen-max" and q_item.get("command") and "--erp-hygiene-hook" in q_item.get("args", []), q_item)

            kt_parsed = tomllib.loads(kimi_p.read_text("utf-8"))
            kimi_hooks = kt_parsed["hooks"]
            check("tsh-35-kimi-toml-valid-and-strict-fields", kt_parsed["theme"] == "light" and kt_parsed["providers"]["x"]["url"] == "https://example.invalid"
                  and all(set(h.keys()).issubset({"event", "matcher", "command", "timeout"}) for h in kimi_hooks) and len(kimi_hooks) == 5, kimi_hooks)
            # Ensure quality hook script is NOT touched or impersonated (no hooks.py --erp-hook added)
            all_wb_cmds = json.dumps(wb_j["hooks"])
            check("tsh-36-hygiene-hook-never-masquerades-quality-hook", "--erp-hook\"" not in all_wb_cmds.replace("--erp-hygiene-hook", ""))

            # Backup rotation max 5 copies per basename in archive backups dir
            for i in range(8):
                wb_j["custom_counter"] = i
                wb_p.write_text(json.dumps(wb_j), encoding="utf-8")
                # change payload hash by different script flag content? write backup directly via internal helper for rotation test
                hh._write_backup_and_rotate(f"content-{i}".encode(), wb_p)
            bdir = hh._backup_dir()
            bfiles = list(bdir.glob("settings.json.*.bak"))
            check("tsh-37-backup-rotation-max-5-in-dedicated-dir", len(bfiles) <= 5 and os.path.realpath(str(bdir)) == os.path.realpath(str(base / "hh-arch" / "installer-backups")), (bdir, len(bfiles)))

            # Uninstall restores user configs and does not touch quality hooks
            un = hh.apply_changes(uninstall=True, scripts_dir=fscripts, targets_override=specs)
            wb_after_u = json.loads(wb_p.read_text("utf-8"))
            check("tsh-38-hygiene-uninstall-restores-user-config", un["state"] == "OK" and wb_after_u["hooks"]["Stop"] == wb_orig["hooks"]["Stop"]
                  and wb_after_u["hooks"]["UserEmpty"] == [] and "SessionEnd" not in wb_after_u["hooks"] and hh.HOOK_FLAG not in kimi_p.read_text("utf-8"))

            # Non-target host dirs are not created by default (e.g. .qwen absent on another machine)
            only_wb_dir = base / "only-wb-home"
            (only_wb_dir / ".workbuddy").mkdir(parents=True)
            specs_only = hh.target_specs(home=only_wb_dir)
            hh.apply_changes(uninstall=False, scripts_dir=fscripts, only_existing_dirs=True, targets_override=specs_only)
            check("tsh-39-installer-skips-absent-host-dirs-by-default", (only_wb_dir / ".workbuddy" / "settings.json").is_file() and not (only_wb_dir / ".qwen").exists() and not (only_wb_dir / ".codex").exists())

            # Inventory / space-report is read-only on unowned temp dirs
            before_unowned = list(unowned_d.iterdir())
            import contextlib, io as _io
            with contextlib.redirect_stdout(_io.StringIO()):
                rep_code = sh.main(["space-report"])
            check("tsh-40-space-report-readonly-keeps-unowned", rep_code == 0 and unowned_d.is_dir() and list(unowned_d.iterdir()) == before_unowned)

        finally:
            for k, v in old_os_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            for k in ("ERP_HYGIENE_CONFIG", "ERP_HYGIENE_STATE_DIR"):
                os.environ.pop(k, None)

    passed, total = sum(CHECKS), len(CHECKS)
    print(f"[{'PASS' if passed == total and total >= 26 else 'FAIL'}] test_session_hygiene {passed}/{total}", flush=True)
    return 0 if passed == total and total >= 26 else 1


def _owner_ok(d: Path) -> bool:
    import session_hygiene as sh
    return sh._valid_owner(d) is not None


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(main_suite())
    sys.exit(main_suite())
