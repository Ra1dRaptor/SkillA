#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cross-host installer for the Rule-52 hygiene guard hooks (session_hygiene.py).

Completely separate from hook_install.py (which manages quality/handoff hooks via hooks.py --erp-hook):
this installer only touches entries carrying session_hygiene.py + --hook + --erp-hygiene-hook.
Supported hosts:
- workbuddy: ~/.workbuddy/settings.json (hooks: SessionStart, SessionEnd, UserPromptSubmit, Stop)
- codebuddy: ~/.codebuddy/settings.json (same JSON hooks schema)
- codex:     $CODEX_HOME/hooks.json or ~/.codex/hooks.json (Codex official hooks.json format)
- qwen:      ~/.qwen/settings.json (Qwen official hooks format with command + args direct exec)
- kimi:      ~/.kimi-code/config.toml (Kimi official [[hooks]] blocks: ONLY event/command/timeout [+matcher],
             managed inside # >>> erp-hygiene-hooks >>> ... # <<< erp-hygiene-hooks <<< markers so all other
             TOML config and user [[hooks]] are preserved byte-for-byte).

Writes are transactional with full in-memory rollback on any failure. Backups are stored in a dedicated
backup folder (under configured archive_root/installer-backups when available, else
~/.workbuddy/protocol-state/hygiene-hook-backups), NEVER scattering .bak files next to user config files,
and deduplicated/rotated to at most 5 historical copies per target.
Pure Python standard library.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOOK_FLAG = "--erp-hygiene-hook"
SCRIPT_NAME = "session_hygiene.py"
SIDECAR_NAME = "erp-hygiene-hooks-state.json"
TOML_BEGIN = "# >>> erp-hygiene-hooks >>>"
TOML_END = "# <<< erp-hygiene-hooks <<<"
JSON_EVENTS = ("SessionStart", "SessionEnd", "UserPromptSubmit", "Stop")
PRETOOL_SAFE_HOSTS = ("workbuddy", "codebuddy", "codex", "qwen", "kimi")


def _python_exe() -> str:
    return Path(sys.executable).resolve().as_posix()


def _command_str(script_path: Path) -> str:
    cmd = [_python_exe(), "-B", "-X", "utf8", Path(script_path).resolve().as_posix(), "--hook", HOOK_FLAG]
    return subprocess.list2cmdline(cmd) if os.name == "nt" else shlex.join(cmd)


def _json_hook_item(script_path: Path, style: str = "string") -> dict:
    if style == "args":
        # Qwen official args direct-exec (no shell parsing on Windows)
        return {"type": "command", "command": _python_exe(),
                "args": ["-B", "-X", "utf8", Path(script_path).resolve().as_posix(), "--hook", HOOK_FLAG],
                "timeout": 20}
    return {"type": "command", "command": _command_str(script_path), "timeout": 20}


def _split_tokens(command: str) -> list[str]:
    if not isinstance(command, str) or not command.strip():
        return []
    try:
        toks = shlex.split(command, posix=False)
    except ValueError:
        return []
    return [t[1:-1] if (len(t) >= 2 and t.startswith('"') and t.endswith('"')) else t for t in toks]


def _is_hygiene_command(command) -> bool:
    toks = _split_tokens(command) if isinstance(command, str) else []
    if not toks:
        return False
    exe = toks[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if not re.match(r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$", exe):
        return False
    scripts = [t.replace("\\", "/").rsplit("/", 1)[-1].lower() for t in toks if t.lower().endswith(".py")]
    if SCRIPT_NAME not in scripts:
        return False
    return "--hook" in toks and HOOK_FLAG in toks


def _is_ours_json_hook(h: dict) -> bool:
    if not isinstance(h, dict):
        return False
    if _is_hygiene_command(h.get("command")):
        return True
    args = h.get("args")
    if isinstance(args, list) and any(isinstance(a, str) and a.endswith(SCRIPT_NAME) for a in args) and HOOK_FLAG in args:
        return True
    return False


def _strip_ours_from_hooks_obj(hooks: dict) -> dict:
    out = {}
    for k, v in (hooks or {}).items():
        if not isinstance(v, list):
            out[k] = v
            continue
        kept_defs = []
        for d in v:
            if not isinstance(d, dict):
                kept_defs.append(d)
                continue
            hs = d.get("hooks")
            if isinstance(hs, list):
                kept_hs = [x for x in hs if not _is_ours_json_hook(x)]
                if kept_hs:
                    nd = dict(d)
                    nd["hooks"] = kept_hs
                    kept_defs.append(nd)
                # drop definition if it becomes empty and ONLY contained our hooks (or was an empty wrapper)
            else:
                kept_defs.append(d)
        out[k] = kept_defs
    return out


def _merge_json_hooks(data: dict, script_path: Path, style: str = "string") -> tuple[dict, list[str]]:
    if not isinstance(data, dict):
        raise ValueError("配置文件顶层必须是 JSON 对象")
    out = json.loads(json.dumps(data, ensure_ascii=False))
    existing_hooks = out.get("hooks")
    if existing_hooks is not None and not isinstance(existing_hooks, dict):
        raise ValueError("配置 hooks 字段不是对象，拒绝覆盖用户配置")
    base_hooks = existing_hooks if isinstance(existing_hooks, dict) else {}
    stripped = _strip_ours_from_hooks_obj(base_hooks)
    added_events = []
    for ev in JSON_EVENTS:
        arr = stripped.get(ev)
        if not isinstance(arr, list):
            arr = []
        arr = list(arr) + [{"hooks": [_json_hook_item(script_path, style)]}]
        stripped[ev] = arr
        added_events.append(ev)
    out["hooks"] = stripped
    return out, added_events


def _unmerge_json_hooks(data: dict, original_event_keys: list[str] | None = None) -> dict:
    out = json.loads(json.dumps(data, ensure_ascii=False))
    hooks = out.get("hooks")
    if isinstance(hooks, dict):
        clean = _strip_ours_from_hooks_obj(hooks)
        orig_set = set(original_event_keys or [])
        for k in list(clean.keys()):
            if clean[k] == [] and k not in orig_set:
                clean.pop(k)
        if not clean and "hooks" in out:
            # preserve original top-level hooks shape if user originally had hooks={} or omitted
            if original_event_keys == [] or isinstance(hooks, dict):
                if "hooks" in out and not hooks and original_event_keys is not None:
                    out["hooks"] = hooks
                else:
                    out["hooks"] = clean
                    if not clean and original_event_keys is None:
                        out.pop("hooks")
        else:
            out["hooks"] = clean
    return out


def _toml_str(s: str) -> str:
    s = str(s)
    if "'" not in s and "\n" not in s:
        return "'" + s + "'"
    return json.dumps(s, ensure_ascii=False)


def _toml_blocks_for(script_path: Path) -> list[dict]:
    cmd = _command_str(script_path)
    rows = []
    for ev in JSON_EVENTS:
        r = {"event": ev, "command": cmd, "timeout": 20}
        rows.append(r)
    return rows


def _toml_block_text(script_path: Path) -> str:
    lines = [TOML_BEGIN]
    for r in _toml_blocks_for(script_path):
        # Kimi official schema: [[hooks]] only allows event, matcher, command, timeout (extra keys fail load)
        lines.append("[[hooks]]")
        lines.append(f"event = {_toml_str(r['event'])}")
        lines.append(f"command = {_toml_str(r['command'])}")
        lines.append(f"timeout = {r['timeout']}")
        lines.append("")
    lines.append(TOML_END)
    return "\n".join(lines)


def _merge_toml(text: str, script_path: Path) -> str:
    pat = re.compile(re.escape(TOML_BEGIN) + r".*?" + re.escape(TOML_END) + r"\n?", re.S)
    clean = pat.sub("", text).rstrip() + "\n"
    return clean + "\n" + _toml_block_text(script_path) + "\n"


def _unmerge_toml(text: str) -> str:
    pat = re.compile(re.escape(TOML_BEGIN) + r".*?" + re.escape(TOML_END) + r"\n?", re.S)
    clean = pat.sub("", text).rstrip() + "\n"
    return clean


def target_specs(home: Path | None = None, codex_home: Path | None = None, qwen_home: Path | None = None,
                 kimi_home: Path | None = None) -> list[dict]:
    home = Path(home) if home else Path.home()
    specs = [
        {"host": "workbuddy", "kind": "json", "path": home / ".workbuddy" / "settings.json",
         "dir_marker": home / ".workbuddy"},
        {"host": "codebuddy", "kind": "json", "path": home / ".codebuddy" / "settings.json",
         "dir_marker": home / ".codebuddy"},
        {"host": "codex", "kind": "codex-json",
         "path": (Path(codex_home) if codex_home else Path(os.environ.get("CODEX_HOME") or (home / ".codex"))) / "hooks.json",
         "dir_marker": (Path(codex_home) if codex_home else Path(os.environ.get("CODEX_HOME") or (home / ".codex")))},
        {"host": "qwen", "kind": "qwen-json",
         "path": (Path(qwen_home) if qwen_home else Path(os.environ.get("QWEN_HOME") or (home / ".qwen"))) / "settings.json",
         "dir_marker": (Path(qwen_home) if qwen_home else Path(os.environ.get("QWEN_HOME") or (home / ".qwen")))},
        {"host": "kimi", "kind": "toml",
         "path": (Path(kimi_home) if kimi_home else Path(os.environ.get("KIMI_CODE_HOME") or (home / ".kimi-code"))) / "config.toml",
         "dir_marker": (Path(kimi_home) if kimi_home else Path(os.environ.get("KIMI_CODE_HOME") or (home / ".kimi-code")))},
    ]
    return specs


def _sidecar_path() -> Path:
    env = os.environ.get("ERP_HYGIENE_STATE_DIR")
    base = Path(env).expanduser() if env and env.strip() else (Path.home() / ".workbuddy" / "protocol-state")
    base.mkdir(parents=True, exist_ok=True)
    return base / SIDECAR_NAME


def _backup_dir() -> Path:
    try:
        import session_hygiene
        cfg = session_hygiene.load_config() or {}
        if cfg.get("archive_root"):
            b = Path(cfg["archive_root"]) / "installer-backups"
            b.mkdir(parents=True, exist_ok=True)
            return b
    except Exception:
        pass
    env = os.environ.get("ERP_HYGIENE_STATE_DIR")
    base = Path(env).expanduser() if env and env.strip() else (Path.home() / ".workbuddy" / "protocol-state")
    b = base / "hygiene-hook-backups"
    b.mkdir(parents=True, exist_ok=True)
    return b


def _write_backup_and_rotate(orig_bytes: bytes, target: Path) -> Path:
    bdir = _backup_dir()
    sha = hashlib.sha256(orig_bytes).hexdigest()[:10]
    fname = f"{target.name}.{sha}.{int(time.time())}.bak"
    bp = bdir / fname
    # Deduplicate by content: do not create another backup if identical content already backed up
    existing_same = [p for p in bdir.glob(f"{target.name}.*.bak") if p.is_file() and p.read_bytes() == orig_bytes]
    if existing_same:
        return existing_same[0]
    tmp = bdir / f".tmp-{os.getpid()}.bak"
    tmp.write_bytes(orig_bytes)
    os.replace(str(tmp), str(bp))
    # Rotate: keep newest 5 backups for this target basename
    all_b = [p for p in bdir.glob(f"{target.name}.*.bak") if p.is_file()]
    all_b.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for old in all_b[5:]:
        try:
            old.unlink()
        except OSError:
            pass
    return bp


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".erp-tmp-{os.getpid()}-{int(time.time()*1000)}")
    with open(tmp, "wb") as fh:
        fh.write(payload)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    os.replace(str(tmp), str(path))


def _plan_for_spec(spec: dict, script_path: Path, uninstall: bool, sidecar: dict) -> dict:
    p = Path(spec["path"])
    raw = p.read_bytes() if p.is_file() else None
    host = spec["host"]
    kind = spec["kind"]
    old_entry = (sidecar.get("targets") or {}).get(host) or {}
    orig_existed = old_entry.get("original_existed", raw is not None)
    orig_raw = old_entry.get("original_raw_hex") if raw is not None and old_entry else (raw.hex() if raw is not None else None)
    orig_event_keys = old_entry.get("original_event_keys")

    payload = None
    delete_file = False
    event_keys = orig_event_keys

    if kind in ("json", "codex-json", "qwen-json"):
        style = "args" if kind == "qwen-json" else "string"
        if raw is not None:
            text = raw.decode("utf-8-sig")
            if text.strip():
                data = json.loads(text)
            else:
                data = {}
            if not isinstance(data, dict):
                raise ValueError(f"{p} 顶层非 JSON 对象，拒绝修改")
        else:
            data = {}
        cur_hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
        if uninstall:
            if orig_event_keys is None:
                orig_event_keys = sorted(cur_hooks.keys())
                # record which keys contained our hooks originally at install time only
            out_data = _unmerge_json_hooks(data, orig_event_keys if old_entry else None)
            if raw is None:
                out_data = _unmerge_json_hooks(out_data, None)
                # if originally nonexistent and now empty JSON -> delete
                if not out_data.get("hooks"):
                    if not orig_existed:
                        delete_file = True
                        payload = None
                    else:
                        payload = raw
            else:
                # Keep original bytes if no managed entries remain and user did not change file
                stripped = _strip_ours_from_hooks_obj(cur_hooks)
                has_any_ours = (json.dumps(cur_hooks, ensure_ascii=False) != json.dumps(stripped, ensure_ascii=False))
                if not has_any_ours:
                    payload = raw  # byte-identical preserve
                else:
                    if not orig_existed and orig_event_keys == [] and not stripped:
                        delete_file = True
                        payload = None
                    else:
                        payload = (json.dumps(out_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        else:
            if orig_event_keys is None:
                orig_event_keys = sorted(cur_hooks.keys())
            out_data, _ = _merge_json_hooks(data, script_path, style)
            payload = (json.dumps(out_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    elif kind == "toml":
        text = raw.decode("utf-8") if raw is not None else ""
        if uninstall:
            stripped = _unmerge_toml(text)
            if TOML_BEGIN in text:
                if not orig_existed and not stripped.strip():
                    delete_file = True
                    payload = None
                else:
                    payload = stripped.encode("utf-8")
            else:
                payload = raw  # not ours present -> leave byte-identical
        else:
            payload = _merge_toml(text, script_path).encode("utf-8")
    else:
        raise ValueError(f"未知 target kind: {kind}")

    changed = (payload != raw) or (delete_file and raw is not None)
    return {
        "host": host, "path": str(p), "raw": raw, "payload": payload, "delete": delete_file, "changed": changed,
        "orig_existed": orig_existed, "orig_raw_hex": orig_raw, "original_event_keys": orig_event_keys,
        "active_now": (not uninstall and (TOML_BEGIN in (payload.decode("utf-8") if (payload and kind == "toml") else "") if kind == "toml" else (HOOK_FLAG in (payload.decode("utf-8") if payload else "")))) if not uninstall else False,
    }


def _has_marker(plan: dict, kind: str) -> bool:
    if plan["delete"] or plan["payload"] is None:
        return False
    txt = plan["payload"].decode("utf-8", errors="replace")
    return (TOML_BEGIN in txt) if kind == "toml" else (HOOK_FLAG in txt)


def apply_changes(uninstall: bool = False, scripts_dir: Path | None = None, only_hosts: list[str] | None = None,
                  only_existing_dirs: bool = True, targets_override: list[dict] | None = None) -> dict:
    scripts_dir = Path(scripts_dir or Path(__file__).resolve().parent)
    script_path = scripts_dir / SCRIPT_NAME
    if not uninstall and not script_path.is_file():
        raise FileNotFoundError(f"缺少 {script_path}")

    sc_path = _sidecar_path()
    sidecar = _read_sidecar(sc_path)
    specs = targets_override if targets_override is not None else target_specs()
    plans = []
    for spec in specs:
        if only_hosts and spec["host"] not in only_hosts:
            continue
        if only_existing_dirs and spec.get("dir_marker") and not Path(spec["dir_marker"]).is_dir():
            continue
        pl = _plan_for_spec(spec, script_path, uninstall, sidecar)
        pl["kind"] = spec["kind"]
        pl["active_now"] = (not uninstall and _has_marker(pl, spec["kind"]))
        pl["original_event_keys"] = pl["original_event_keys"]
        plans.append(pl)

    active = [p for p in plans if p["changed"]]
    if not active:
        # Refresh sidecar active_now flags even if nothing to write
        for pl in plans:
            cur_raw = Path(pl["path"]).read_bytes() if Path(pl["path"]).is_file() else None
            pl["active_now"] = (not uninstall and _has_marker(pl, pl["kind"])) if cur_raw is not None else False
        _persist_sidecar(sc_path, sidecar, plans, uninstall)
        return {"state": "OK", "changed": 0, "uninstall": uninstall, "targets": _public_targets(plans)}

    # Backups before any write
    backup_paths = {}
    for pl in active:
        if pl["raw"] is not None:
            backup_paths[pl["path"]] = str(_write_backup_and_rotate(pl["raw"], Path(pl["path"])))

    written = []
    try:
        for pl in active:
            tp = Path(pl["path"])
            if pl["delete"]:
                if tp.exists():
                    tp.unlink()
            elif pl["payload"] is not None and pl["changed"]:
                _atomic_write(tp, pl["payload"])
            written.append(tp)
        _persist_sidecar(sc_path, sidecar, plans, uninstall)
    except Exception as exc:
        # Rollback all targets to exact pre-transaction bytes
        rb_errors = []
        for pl in plans:
            tp = Path(pl["path"])
            orig = pl["raw"]
            try:
                cur = tp.read_bytes() if tp.exists() else None
                if cur == orig:
                    continue
                if orig is None:
                    if tp.exists():
                        tp.unlink()
                else:
                    _atomic_write(tp, orig)
            except Exception as rbe:
                rb_errors.append(f"{tp}: {rbe}")
        raise RuntimeError(f"卫生钩子安装事务失败已回滚；原因={exc}；回滚错误={rb_errors}") from exc

    return {"state": "OK", "changed": len(written), "uninstall": uninstall, "backups": backup_paths,
            "targets": _public_targets(plans)}


def _read_sidecar(p: Path) -> dict:
    try:
        d = json.loads(p.read_text("utf-8"))
        return d if isinstance(d, dict) else {"targets": {}}
    except (OSError, ValueError):
        return {"targets": {}}


def _persist_sidecar(sc_path: Path, old: dict, plans: list, uninstall: bool) -> None:
    targets = dict(old.get("targets") or {})
    for pl in plans:
        if uninstall:
            targets.pop(pl["host"], None)
        else:
            targets[pl["host"]] = {
                "path": pl["path"], "original_existed": pl["orig_existed"],
                "original_raw_hex": pl["orig_raw_hex"] if not pl["changed"] and old.get("targets", {}).get(pl["host"], {}).get("original_raw_hex") else (pl["raw"].hex() if pl["raw"] is not None else None),
                "original_event_keys": pl["original_event_keys"],
                "active_now": pl["active_now"],
            }
            # Never overwrite stored original baseline once recorded
            prior = (old.get("targets") or {}).get(pl["host"])
            if prior and prior.get("original_raw_hex") is not None:
                targets[pl["host"]]["original_existed"] = prior.get("original_existed", True)
                targets[pl["host"]]["original_raw_hex"] = prior["original_raw_hex"]
                if prior.get("original_event_keys") is not None:
                    targets[pl["host"]]["original_event_keys"] = prior["original_event_keys"]
    _atomic_write(sc_path, (json.dumps({"version": 1, "targets": targets}, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _public_targets(plans: list) -> list[dict]:
    return [{"host": p["host"], "path": p["path"], "changed": p["changed"], "active_now": p.get("active_now", False)} for p in plans]


def status_report(only_existing_dirs: bool = False) -> dict:
    sidecar = _read_sidecar(_sidecar_path())
    rows = []
    for spec in target_specs():
        p = Path(spec["path"])
        raw = p.read_bytes() if p.is_file() else None
        active = False
        if raw is not None:
            txt = raw.decode("utf-8-sig", errors="replace")
            active = (TOML_BEGIN in txt) if spec["kind"] == "toml" else (HOOK_FLAG in txt)
        rows.append({"host": spec["host"], "path": str(p), "exists": p.is_file(), "host_dir_present": Path(spec["dir_marker"]).is_dir(),
                     "hygiene_hook_configured": active,
                     "note": ("Codex 非托管钩子需在 Codex 内执行 /hooks 审查并设为信任后才实际运行" if spec["host"] == "codex" and active else "")})
    return {"targets": rows, "codex_trust_note": "Codex hooks.json 若未在 /hooks 中标记信任将被宿主跳过执行，请以 Codex 实测触发为准，未实测标 UNVERIFIABLE"}


def _self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="erp-hh-selftest-") as td:
        base = Path(td)
        fake_scripts = base / "scripts"
        fake_scripts.mkdir()
        (fake_scripts / SCRIPT_NAME).write_text("# test marker\n", encoding="utf-8")
        # Prepare fake homes
        for sub in (".workbuddy", ".codebuddy", ".codex", ".qwen", ".kimi-code"):
            (base / sub).mkdir()
        # User pre-existing settings & hooks to preserve
        wb_set = base / ".workbuddy" / "settings.json"
        wb_orig = {"theme": "dark", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python other.py"}]}], "CustomEmpty": []}}
        wb_set.write_text(json.dumps(wb_orig, ensure_ascii=False), encoding="utf-8")
        codex_hooks = base / ".codex" / "hooks.json"
        codex_orig = {"description": "user hooks", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "python guard.py"}]}]}}
        codex_hooks.write_text(json.dumps(codex_orig, ensure_ascii=False), encoding="utf-8")
        kimi_cfg = base / ".kimi-code" / "config.toml"
        kimi_orig = 'model = "k2"\n\n[[hooks]]\nevent = "PostToolUse"\ncommand = "echo user"\ntimeout = 10\n'
        kimi_cfg.write_text(kimi_orig, encoding="utf-8")

        os.environ["ERP_HYGIENE_STATE_DIR"] = str(base / "state")
        os.environ["ERP_HYGIENE_CONFIG"] = str(base / "nonexistent-cfg.json")
        specs = target_specs(home=base)
        r1 = apply_changes(uninstall=False, scripts_dir=fake_scripts, targets_override=specs)
        assert r1["state"] == "OK" and r1["changed"] == 5
        # Idempotent re-install -> changed == 0
        r2 = apply_changes(uninstall=False, scripts_dir=fake_scripts, targets_override=specs)
        assert r2["changed"] == 0
        wb_after = json.loads(wb_set.read_text("utf-8"))
        assert wb_after["theme"] == "dark" and "CustomEmpty" in wb_after["hooks"] and wb_after["hooks"]["CustomEmpty"] == []
        assert len(wb_after["hooks"]["Stop"]) == 2
        assert "SessionEnd" in wb_after["hooks"] and "SessionStart" in wb_after["hooks"]
        assert "Stop" in json.loads(codex_hooks.read_text("utf-8"))["hooks"] and "PreToolUse" in json.loads(codex_hooks.read_text("utf-8"))["hooks"]
        qwen_j = json.loads((base / ".qwen" / "settings.json").read_text("utf-8"))
        assert qwen_j["hooks"]["Stop"][0]["hooks"][0].get("args") and "--erp-hygiene-hook" in qwen_j["hooks"]["Stop"][0]["hooks"][0]["args"]
        kt = kimi_cfg.read_text("utf-8")
        assert kt.startswith(kimi_orig) and TOML_BEGIN in kt
        # Verify TOML parse via tomllib and strict 4 fields per [[hooks]]
        import tomllib
        td_parsed = tomllib.loads(kt)
        assert td_parsed["model"] == "k2"
        for h in td_parsed["hooks"]:
            assert set(h.keys()).issubset({"event", "matcher", "command", "timeout"}), h
        # Backups are NOT placed in target directories
        assert list((base / ".workbuddy").glob("*.bak")) == []
        # Transaction rollback on injected failure
        bad_spec = {"host": "bad", "kind": "json", "path": str(base / "bad" / "settings.json"), "dir_marker": str(base / "bad")}
        Path(bad_spec["dir_marker"]).mkdir()
        orig_bad = b'{"keep":1}'
        Path(bad_spec["path"]).write_bytes(orig_bad)
        # Inject failure by making a later target invalid JSON so planning raises before any write
        bad2 = dict(bad_spec, host="bad2", path=str(base / ".codex" / "broken.json"))
        Path(bad2["path"]).write_text("[1,2,3]", encoding="utf-8")
        wb_before_rb = wb_set.read_bytes()
        try:
            apply_changes(uninstall=False, scripts_dir=fake_scripts, targets_override=[dict(bad_spec, host="workbuddy"), bad2])
            raise AssertionError("should fail planning on non-object JSON")
        except ValueError:
            pass
        assert wb_set.read_bytes() == wb_before_rb and Path(bad_spec["path"]).read_bytes() == orig_bad
        # Uninstall restores user hooks & preserves CustomEmpty, removes ours everywhere
        ru = apply_changes(uninstall=True, scripts_dir=fake_scripts, targets_override=specs)
        assert ru["state"] == "OK"
        wb_un = json.loads(wb_set.read_text("utf-8"))
        assert wb_un["hooks"]["CustomEmpty"] == [] and wb_un["hooks"]["Stop"] == wb_orig["hooks"]["Stop"]
        assert "SessionEnd" not in wb_un["hooks"]
        assert HOOK_FLAG not in kimi_cfg.read_text("utf-8") and "echo user" in kimi_cfg.read_text("utf-8")
        assert json.loads(codex_hooks.read_text("utf-8"))["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "python guard.py"
        print("[PASS] hygiene_hooks self-test: 5-host merge/preserve/idempotent/args/toml-schema/backup/rollback/uninstall all passed")
        return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Cross-host installer for Rule-52 hygiene hooks")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--hosts", help="Comma-separated subset: workbuddy,codebuddy,codex,qwen,kimi")
    ap.add_argument("--scripts-dir", help="Directory containing session_hygiene.py (defaults to installer dir)")
    ap.add_argument("--include-missing-hosts", action="store_true", help="Create config even for hosts not present on machine")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    if args.status:
        print(json.dumps(status_report(), ensure_ascii=False, indent=2))
        return 0
    hosts = [h.strip() for h in args.hosts.split(",") if h.strip()] if args.hosts else None
    if args.install or args.uninstall:
        out = apply_changes(uninstall=bool(args.uninstall), scripts_dir=Path(args.scripts_dir) if args.scripts_dir else None,
                            only_hosts=hosts, only_existing_dirs=not args.include_missing_hosts)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
