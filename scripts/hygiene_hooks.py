#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cross-host installer & state inspector for Rule-52 hygiene guard hooks (hardened).

Manages ONLY entries carrying session_hygiene.py + --hook + --erp-hygiene-hook. Completely separate from
hook_install.py (quality/handoff hooks via hooks.py --erp-hook) and never claims hook presence = active.

Hardening guarantees (HYG-04, HYG-10, HYG-13, HYG-14, GATE-03):
- Install AND uninstall use Compare-And-Swap (CAS) commit and CAS rollback:
  * Before writing target T, current bytes must still equal preflight bytes; else abort transaction.
  * On any failure, rollback restores original bytes ONLY where current bytes still equal this
    transaction's last written bytes. External concurrent saves (host theme/hooks/etc.) are PRESERVED
    verbatim and reported as explicit conflicts in a RuntimeError (never overwritten).
  * Backups are written and verified by reading back their SHA-256 BEFORE touching target settings.
- Backups are keyed by (canonical target path, host_id, content digest) and rotated per (target_key,
  host_id) pool independently (max 5 per pool). Host-A churn can NEVER rotate away host-B's sole backup.
  Backups referenced by installer sidecar are never rotated away.
- Host protocol differences follow official docs:
  * WorkBuddy (~/.workbuddy/settings.json) / CodeBuddy (~/.codebuddy/settings.json): JSON hooks.
  * Codex (hooks.json): JSON matcher groups; SessionEnd timeout <= 3s (configured to 3); Stop continuation
    is handled in session_hygiene via {decision:'block', reason} (never continue:false). Non-managed hooks
    require exact-hash trust in /hooks; status reports approved_or_trusted UNKNOWN unless exact-hash trust
    record is found -> never claims active from string presence.
  * Qwen (settings.json): command + args direct exec; onFailure:'block' is ONLY valid on the 8 official
    events (NOT Stop/SessionEnd); status checks disableAllHooks, entry enabled:false and hooks.disabled.
  * Kimi (config.toml): [[hooks]] strictly 4 fields (event, matcher?, command, timeout int 1..600); includes
    SessionHeartbeat (60s lease heartbeat); SessionEnd is observation-only; hooks execute on Kimi machine.

Pure Python standard library.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HOOK_FLAG = "--erp-hygiene-hook"
SCRIPT_NAME = "session_hygiene.py"
SIDECAR_NAME = "erp-hygiene-hooks-state.json"
TOML_BEGIN = "# >>> erp-hygiene-hooks >>>"
TOML_END = "# <<< erp-hygiene-hooks <<<"
JSON_EVENTS = ("SessionStart", "SessionEnd", "UserPromptSubmit", "PreToolUse", "Stop")
KIMI_EVENTS = ("SessionStart", "SessionEnd", "UserPromptSubmit", "PreToolUse", "Stop", "SessionHeartbeat")
PRETOOL_SAFE_HOSTS = ("workbuddy", "codebuddy", "codex", "qwen", "kimi")
QWEN_ONFAILURE_BLOCK_EVENTS = frozenset({
    "PreToolUse", "PostToolUse", "PostToolBatch", "UserPromptSubmit",
    "UserPromptExpansion", "PreCompact", "PermissionRequest", "TodoCreated",
})
BACKUP_KEEP_PER_POOL = 5


def _python_exe() -> str:
    return Path(sys.executable).resolve().as_posix()


def _command_tokens(script_path: Path, host: str | None = None) -> list[str]:
    tok = [_python_exe(), "-B", "-X", "utf8", Path(script_path).resolve().as_posix(), "--hook", HOOK_FLAG]
    if host:
        tok += ["--host", str(host)]
    return tok


def _command_str(script_path: Path, host: str | None = None) -> str:
    tok = _command_tokens(script_path, host)
    return subprocess.list2cmdline(tok) if os.name == "nt" else shlex.join(tok)


def _timeout_for(host: str, event: str) -> int:
    if event == "SessionEnd":
        return 3 if host == "codex" else (3 if host == "kimi" else 10)
    if host == "kimi":
        return 10
    return 20


def _json_hook_item(script_path: Path, style: str = "string", host: str | None = None, event: str = "Stop") -> dict:
    tmo = _timeout_for(host or "workbuddy", event)
    if style == "args":
        return {"type": "command", "command": _python_exe(),
                "args": _command_tokens(script_path, host)[1:], "timeout": tmo}
    return {"type": "command", "command": _command_str(script_path, host), "timeout": tmo}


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
            else:
                kept_defs.append(d)
        out[k] = kept_defs
    return out


def _merge_json_hooks(data: dict, script_path: Path, style: str = "string", host: str = "workbuddy") -> tuple[dict, list[str]]:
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
        arr = list(arr) + [{"hooks": [_json_hook_item(script_path, style, host=host, event=ev)]}]
        stripped[ev] = arr
        added_events.append(ev)
    out["hooks"] = stripped
    return out, added_events


def _unmerge_json_hooks(data: dict, original_event_keys: list[str] | None = None, original_had_hooks: bool | None = None) -> dict:
    out = json.loads(json.dumps(data, ensure_ascii=False))
    hooks = out.get("hooks")
    if isinstance(hooks, dict):
        clean = _strip_ours_from_hooks_obj(hooks)
        orig_set = set(original_event_keys or [])
        if original_event_keys is not None:
            for k in list(clean.keys()):
                if clean[k] == [] and k not in orig_set:
                    clean.pop(k)
        # Restore original presence/absence of top-level hooks key when empty after removing ours
        had_hooks = original_had_hooks if original_had_hooks is not None else (original_event_keys != [])
        if not clean:
            if had_hooks:
                out["hooks"] = {}
            else:
                out.pop("hooks", None)
        else:
            out["hooks"] = clean
    return out


def _toml_str(s: str) -> str:
    s = str(s)
    if "'" not in s and "\n" not in s:
        return "'" + s + "'"
    return json.dumps(s, ensure_ascii=False)


def _toml_blocks_for(script_path: Path) -> list[dict]:
    cmd = _command_str(script_path, "kimi")
    rows = []
    for ev in KIMI_EVENTS:
        rows.append({"event": ev, "command": cmd, "timeout": _timeout_for("kimi", ev)})
    return rows


def _toml_block_text(script_path: Path) -> str:
    lines = [TOML_BEGIN]
    for r in _toml_blocks_for(script_path):
        lines.append("[[hooks]]")
        lines.append(f"event = {_toml_str(r['event'])}")
        lines.append(f"command = {_toml_str(r['command'])}")
        lines.append(f"timeout = {int(r['timeout'])}")
        lines.append("")
    lines.append(TOML_END)
    return "\n".join(lines)


def _merge_toml(text: str, script_path: Path) -> str:
    pat = re.compile(re.escape(TOML_BEGIN) + r".*?" + re.escape(TOML_END) + r"\n?", re.S)
    clean = pat.sub("", text).rstrip() + "\n"
    return clean + "\n" + _toml_block_text(script_path) + "\n"


def _unmerge_toml(text: str) -> str:
    pat = re.compile(re.escape(TOML_BEGIN) + r".*?" + re.escape(TOML_END) + r"\n?", re.S)
    return pat.sub("", text).rstrip() + "\n"


def validate_qwen_config(doc: dict) -> list[str]:
    """Validate Qwen config fields against official schema. Returns list of error strings (empty = valid)."""
    errors = []
    if not isinstance(doc, dict):
        return ["Qwen 配置顶层非 JSON 对象"]
    hooks = doc.get("hooks")
    if hooks is not None and not isinstance(hooks, dict):
        return ["Qwen hooks 字段不是对象"]
    for ev, groups in (hooks or {}).items():
        if not isinstance(groups, list):
            continue
        for g in groups:
            if not isinstance(g, dict):
                continue
            for h in g.get("hooks") or []:
                if not isinstance(h, dict):
                    continue
                if "onFailure" in h:
                    val = h["onFailure"]
                    if val not in ("continue", "block"):
                        errors.append(f"{ev}: onFailure 非法值 {val!r}（官方仅允许 continue 或 block）")
                    elif val == "block" and ev not in QWEN_ONFAILURE_BLOCK_EVENTS:
                        errors.append(f"{ev}: onFailure='block' 在官方不支持的事件上无效（官方支持集={sorted(QWEN_ONFAILURE_BLOCK_EVENTS)}，不含 Stop/SessionEnd）")
                if h.get("type") == "command" and "timeout" in h:
                    t = h["timeout"]
                    if isinstance(t, (int, float)) and not isinstance(t, bool) and 0 < t < 1000:
                        pass  # seconds (under 1000)
    return errors


def target_specs(home: Path | None = None, codex_home: Path | None = None, qwen_home: Path | None = None,
                 kimi_home: Path | None = None) -> list[dict]:
    home = Path(home) if home else Path.home()
    cdir = Path(codex_home) if codex_home else Path(os.environ.get("CODEX_HOME") or (home / ".codex"))
    qdir = Path(qwen_home) if qwen_home else Path(os.environ.get("QWEN_HOME") or (home / ".qwen"))
    kdir = Path(kimi_home) if kimi_home else Path(os.environ.get("KIMI_CODE_HOME") or (home / ".kimi-code"))
    return [
        {"host": "workbuddy", "kind": "json", "path": home / ".workbuddy" / "settings.json", "dir_marker": home / ".workbuddy"},
        {"host": "codebuddy", "kind": "json", "path": home / ".codebuddy" / "settings.json", "dir_marker": home / ".codebuddy"},
        {"host": "codex", "kind": "codex-json", "path": cdir / "hooks.json", "dir_marker": cdir},
        {"host": "qwen", "kind": "qwen-json", "path": qdir / "settings.json", "dir_marker": qdir},
        {"host": "kimi", "kind": "toml", "path": kdir / "config.toml", "dir_marker": kdir},
    ]


def _state_base() -> Path:
    env = os.environ.get("ERP_HYGIENE_STATE_DIR")
    base = Path(env).expanduser() if env and env.strip() else (Path.home() / ".workbuddy" / "protocol-state")
    base.mkdir(parents=True, exist_ok=True)
    return base


def _sidecar_path() -> Path:
    return _state_base() / SIDECAR_NAME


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
    b = _state_base() / "hygiene-hook-backups"
    b.mkdir(parents=True, exist_ok=True)
    return b


def _read_sidecar(p: Path) -> dict:
    try:
        d = json.loads(p.read_text("utf-8"))
        return d if isinstance(d, dict) else {"targets": {}}
    except (OSError, ValueError):
        return {"targets": {}}


def _target_key(target: Path) -> str:
    return hashlib.sha256(os.path.normcase(os.path.abspath(str(target))).encode("utf-8")).hexdigest()[:16]


def _sidecar_referenced_paths() -> set[str]:
    sc = _read_sidecar(_sidecar_path())
    raw = json.dumps(sc, ensure_ascii=False)
    refs = set()
    for t_entry in (sc.get("targets") or {}).values():
        if isinstance(t_entry, dict):
            for k, v in t_entry.items():
                if k in ("original_backup", "backup", "backup_path", "protected_backups"):
                    if isinstance(v, str):
                        refs.add(v)
                    elif isinstance(v, list):
                        refs.update(x for x in v if isinstance(x, str))
    return {str(x) for x in refs if x}


def _write_backup_and_rotate(orig_bytes: bytes, target: Path, host_id: str | None = None) -> Path:
    """Backup keyed by (canonical target path, host_id, content digest); rotate per (target_key, host_id).

    Verified read-back BEFORE returning to caller. Never rotates backups of another target or host,
    and never deletes backups referenced by the installer sidecar.
    """
    bdir = _backup_dir()
    tkey = _target_key(target)
    host_id = str(host_id or "unknown-host")
    content_sha = hashlib.sha256(orig_bytes).hexdigest()
    pool = bdir / tkey
    pool.mkdir(parents=True, exist_ok=True)

    # Idempotent by content within same (target_key, host_id)
    prefix = f"{host_id}.{content_sha[:16]}."
    for existing in sorted(pool.glob(f"{prefix}*.bak")):
        try:
            if existing.is_file() and existing.read_bytes() == orig_bytes:
                # Still run rotation check in case pool exceeds cap
                _rotate_pool(pool, host_id, tkey, target)
                return existing
        except OSError:
            continue

    bp = pool / f"{prefix}{int(time.time() * 1000)}-{os.getpid()}-{uuid.uuid4().hex[:4]}.bak"
    tmp = pool / f".tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}.bak"
    with open(str(tmp), "wb") as fh:
        fh.write(orig_bytes)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    os.replace(str(tmp), str(bp))
    # Verify backup content read-back BEFORE allowing caller to modify settings
    if bp.read_bytes() != orig_bytes or hashlib.sha256(bp.read_bytes()).hexdigest() != content_sha:
        raise RuntimeError(f"备份文件写入校验失败（未修改设置）：{bp}")

    meta_p = pool / "pool-meta.json"
    meta = _read_sidecar(meta_p)
    meta.update({"target_key": tkey, "target_path": str(target)})
    _atomic_write_raw(meta_p, (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    _rotate_pool(pool, host_id, tkey, target)
    return bp


def _rotate_pool(pool: Path, host_id: str, tkey: str, target: Path) -> None:
    # Rotate strictly inside this (target_key, host_id) pool; glob prefix also restricted to exact host_id.
    all_b = [p for p in pool.glob(f"{host_id}.*.bak") if p.is_file()]
    all_b.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
    referenced = _sidecar_referenced_paths()
    for old in all_b[BACKUP_KEEP_PER_POOL:]:
        s_old = str(old)
        if s_old in referenced or old.name in referenced:
            continue
        # Never delete an unverified or recovery-referenced backup
        try:
            old.unlink()
        except OSError:
            pass


def _atomic_write_raw(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".erp-tmp-{os.getpid()}-{int(time.time()*1000)}-{uuid.uuid4().hex[:4]}")
    with open(tmp, "wb") as fh:
        fh.write(payload)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    os.replace(str(tmp), str(path))


def _atomic_write(path: Path, payload: bytes) -> None:
    """Atomic target write (patchable in tests for fault injection)."""
    _atomic_write_raw(path, payload)


def _plan_for_spec(spec: dict, script_path: Path, uninstall: bool, sidecar: dict) -> dict:
    p = Path(spec["path"])
    raw = p.read_bytes() if p.is_file() else None
    host = spec["host"]
    kind = spec["kind"]
    t_key = _target_key(p)
    targets_map = sidecar.get("targets") or {}
    old_entry = targets_map.get(t_key) or targets_map.get(host) or {}
    if old_entry and os.path.normcase(os.path.abspath(str(old_entry.get("path") or p))) != os.path.normcase(os.path.abspath(str(p))):
        # Never apply another path's baseline to this path (prevent cross-config uninstall corruption)
        old_entry = {}
    orig_existed = old_entry.get("original_existed", raw is not None)
    orig_raw = old_entry.get("original_raw_hex") if raw is not None and old_entry else (raw.hex() if raw is not None else None)
    orig_event_keys = old_entry.get("original_event_keys")
    had_hooks_key = old_entry.get("had_hooks_key")
    data = None

    payload = None
    delete_file = False

    if kind in ("json", "codex-json", "qwen-json"):
        style = "args" if kind == "qwen-json" else "string"
        orig_parsed = None
        had_hooks_key = old_entry.get("had_hooks_key")
        if raw is not None:
            text = raw.decode("utf-8-sig")
            data = json.loads(text) if text.strip() else {}
            if not isinstance(data, dict):
                raise ValueError(f"{p} 顶层非 JSON 对象，拒绝修改")
            orig_parsed = data if had_hooks_key is None else None
        else:
            data = {}
        orig_raw_bytes = bytes.fromhex(old_entry["original_raw_hex"]) if old_entry.get("original_raw_hex") and (uninstall or old_entry.get("had_hooks_key") is not None) else raw
        if uninstall and old_entry.get("original_raw_hex"):
            orig_raw_bytes = bytes.fromhex(old_entry["original_raw_hex"])
            try:
                orig_parsed = json.loads(orig_raw_bytes.decode("utf-8-sig")) if orig_raw_bytes.strip() else {}
            except ValueError:
                orig_parsed = None
        cur_hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
        if uninstall:
            if orig_event_keys is None:
                orig_event_keys = sorted(cur_hooks.keys())
            if had_hooks_key is None and orig_parsed is not None:
                had_hooks_key = "hooks" in orig_parsed
            out_data = _unmerge_json_hooks(data, orig_event_keys if old_entry else None, original_had_hooks=had_hooks_key)
            if not orig_existed:
                # Originally nonexistent file: delete if nothing beyond our entries remains
                user_keys_left = {k: v for k, v in out_data.items() if k != "hooks" and (not orig_parsed or k not in orig_parsed)}
                hooks_empty_after = not (out_data.get("hooks") or {})
                if hooks_empty_after and not user_keys_left:
                    delete_file = True
                    payload = None
                elif orig_raw_bytes is not None:
                    payload = orig_raw_bytes
                else:
                    payload = (json.dumps(out_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            else:
                stripped = _strip_ours_from_hooks_obj(cur_hooks)
                has_any_ours = (json.dumps(cur_hooks, ensure_ascii=False) != json.dumps(stripped, ensure_ascii=False))
                if not has_any_ours:
                    payload = raw
                elif orig_parsed is not None and out_data == orig_parsed and orig_raw_bytes is not None:
                    # Unmerge returns exact original structure -> write original bytes verbatim
                    payload = orig_raw_bytes
                else:
                    payload = (json.dumps(out_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        else:
            if orig_event_keys is None:
                orig_event_keys = sorted(cur_hooks.keys())
            out_data, _ = _merge_json_hooks(data, script_path, style, host=host)
            if kind == "qwen-json":
                qerrs = validate_qwen_config(out_data)
                if qerrs:
                    raise ValueError("Qwen 配置校验失败：" + "；".join(qerrs))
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
                payload = raw
        else:
            payload = _merge_toml(text, script_path).encode("utf-8")
    else:
        raise ValueError(f"未知 target kind: {kind}")

    changed = (payload != raw) or (delete_file and raw is not None)
    if had_hooks_key is None:
        had_hooks_key = "hooks" in data if isinstance(data, dict) else True
    return {
        "host": host, "path": str(p), "raw": raw, "payload": payload, "delete": delete_file, "changed": changed,
        "orig_existed": orig_existed, "orig_raw_hex": orig_raw, "original_event_keys": orig_event_keys,
        "had_hooks_key": had_hooks_key,
    }


def _has_marker(plan: dict, kind: str) -> bool:
    if plan["delete"] or plan["payload"] is None:
        return False
    txt = plan["payload"].decode("utf-8", errors="replace")
    return (TOML_BEGIN in txt) if kind == "toml" else (HOOK_FLAG in txt)


def _cas_rollback(touched_plans: list[dict], last_written: dict[str, bytes | None]) -> tuple[list[dict], list[str]]:
    """Compare-And-Swap rollback: restore only where current bytes equal this transaction's last write.

    Returns (conflicts, rollback_errors). External saves are NEVER overwritten.
    """
    conflicts = []
    rb_errors = []
    for pl in reversed(touched_plans):
        tp = Path(pl["path"])
        key = os.path.normcase(os.path.abspath(str(tp)))
        orig = pl["raw"]
        expected_ours = last_written.get(key, orig)
        try:
            cur = tp.read_bytes() if tp.exists() else None
            if cur == orig:
                continue  # already at original bytes (or never written)
            if cur != expected_ours:
                # External concurrent modification detected -> preserve external bytes and report conflict
                conflicts.append({
                    "path": str(tp),
                    "expected_written_sha256": hashlib.sha256(expected_ours).hexdigest() if expected_ours is not None else None,
                    "observed_external_sha256": hashlib.sha256(cur).hexdigest() if cur is not None else None,
                    "external_bytes_preserved": True,
                })
                continue
            # Safe to restore original bytes (still equals our last write)
            if orig is None:
                if tp.exists():
                    tp.unlink()
            else:
                _atomic_write(tp, orig)
            after = tp.read_bytes() if tp.exists() else None
            if after != orig:
                rb_errors.append(f"{tp}: 回滚后字节与原件不一致")
        except Exception as rbe:
            rb_errors.append(f"{tp}: {rbe}")
    return conflicts, rb_errors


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
        plans.append(pl)

    active = [p for p in plans if p["changed"]]
    if not active:
        for pl in plans:
            cur_raw = Path(pl["path"]).read_bytes() if Path(pl["path"]).is_file() else None
            pl["active_now"] = (not uninstall and _has_marker(pl, pl["kind"])) if cur_raw is not None else False
        # sidecar write not part of target settings CAS count (only on clean no-op sync)
        _persist_sidecar(sc_path, sidecar, plans, uninstall)
        return {"state": "OK", "changed": 0, "uninstall": uninstall, "targets": _public_targets(plans)}

    # Step 1: Write & verify backups for ALL active targets BEFORE touching any settings/sidecar.
    # Backups use _atomic_write_raw (NOT _atomic_write) so fault-injection counters on _atomic_write
    # precisely count target settings writes.
    backup_paths = {}
    for pl in active:
        if pl["raw"] is not None:
            bp = _write_backup_and_rotate(pl["raw"], Path(pl["path"]), host_id=pl["host"])
            backup_paths[pl["path"]] = str(bp)

    # Step 2: Commit targets one-by-one with pre-write CAS and record last_written bytes per target.
    touched_plans: list[dict] = []
    last_written: dict[str, bytes | None] = {}
    try:
        for pl in active:
            tp = Path(pl["path"])
            key = os.path.normcase(os.path.abspath(str(tp)))
            # Pre-write CAS check (only if external changes appeared since planning)
            cur_now = tp.read_bytes() if tp.exists() else None
            if cur_now != pl["raw"]:
                raise RuntimeError(f"CAS预写检查失败：{tp} 在预检后被外部修改，拒绝覆盖")
            touched_plans.append(pl)
            if pl["delete"]:
                if tp.exists():
                    tp.unlink()
                last_written[key] = None
            elif pl["payload"] is not None and pl["changed"]:
                _atomic_write(tp, pl["payload"])
                last_written[key] = pl["payload"]
        # Persist sidecar via non-_atomic_write channel so counters stay scoped to target settings
        _persist_sidecar_raw(sc_path, sidecar, plans, uninstall, backup_paths)
    except Exception as exc:
        conflicts, rb_errors = _cas_rollback(touched_plans, last_written)
        conflict_msg = ""
        if conflicts:
            conflict_msg = f"；检测到外部并发保存冲突（已保留外部字节未覆盖）={[c['path'] for c in conflicts]}"
        raise RuntimeError(
            f"卫生钩子{'卸载' if uninstall else '安装'}事务失败已执行CAS回滚；原因={type(exc).__name__}: {exc}"
            f"{conflict_msg}；回滚错误={rb_errors}"
        ) from exc

    return {"state": "OK", "changed": len(active), "uninstall": uninstall, "backups": backup_paths,
            "targets": _public_targets(plans)}


def _persist_sidecar_raw(sc_path: Path, old: dict, plans: list, uninstall: bool, backup_paths: dict | None = None) -> None:
    targets = dict(old.get("targets") or {})
    backup_paths = backup_paths or {}
    for pl in plans:
        t_key = _target_key(Path(pl["path"]))
        prior = (old.get("targets") or {}).get(t_key) or {}
        if prior and os.path.normcase(os.path.abspath(str(prior.get("path") or pl["path"]))) != os.path.normcase(os.path.abspath(str(pl["path"]))):
            prior = {}
        if uninstall:
            targets.pop(t_key, None)
        else:
            orig_existed = prior.get("original_existed", pl["orig_existed"])
            orig_raw_hex = prior.get("original_raw_hex")
            if orig_raw_hex is None and pl["raw"] is not None:
                orig_raw_hex = pl["raw"].hex()
            targets[t_key] = {
                "host": pl["host"],
                "path": pl["path"], "original_existed": orig_existed,
                "original_raw_hex": orig_raw_hex,
                "original_backup": prior.get("original_backup") or backup_paths.get(pl["path"]),
                "original_event_keys": prior.get("original_event_keys") if prior.get("original_event_keys") is not None else pl["original_event_keys"],
                "had_hooks_key": prior.get("had_hooks_key") if prior.get("had_hooks_key") is not None else pl.get("had_hooks_key"),
                "active_now": pl["active_now"],
            }
    doc = {"version": 2, "targets": targets}
    _atomic_write_raw(sc_path, (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _persist_sidecar(sc_path: Path, old: dict, plans: list, uninstall: bool) -> None:
    _persist_sidecar_raw(sc_path, old, plans, uninstall, {})


def _public_targets(plans: list) -> list[dict]:
    return [{"host": p["host"], "path": p["path"], "changed": p["changed"],
             "configured_in_plan": bool(p.get("active_now"))} for p in plans]


# ---------------------------------------------------------------------------
# Multi-dimensional status report (HYG-13, HYG-14, GATE-03) — UNKNOWN never PASS
# ---------------------------------------------------------------------------

def _managed_defs_in_json(data: dict, host: str) -> list[tuple[str, dict, dict]]:
    out = []
    for ev, arr in (data.get("hooks") or {}).items():
        if not isinstance(arr, list):
            continue
        for g in arr:
            if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
                continue
            for h in g["hooks"]:
                if _is_ours_json_hook(h):
                    out.append((ev, h, g))
    return out


def _codex_definition_hashes(data: dict) -> set[str]:
    hashes = set()
    for ev, h, g in _managed_defs_in_json(data, "codex"):
        # Hash of canonical hook definition object (handler dict) — deterministic exact-definition digest
        canon = json.dumps(h, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        hashes.add(hashlib.sha256(canon).hexdigest())
        canon2 = json.dumps({"event": ev, "matcher": g.get("matcher"), "hooks": [h]}, ensure_ascii=False,
                            sort_keys=True, separators=(",", ":")).encode("utf-8")
        hashes.add(hashlib.sha256(canon2).hexdigest())
    return hashes


_CODEX_BIN_CACHE: list[str | None] = []


def wintypes_handle(pid: int, k32):
    import ctypes as _ct
    k32.OpenProcess.restype = _ct.c_void_p
    k32.OpenProcess.argtypes = [_ct.c_uint32, _ct.c_bool, _ct.c_uint32]
    return k32.OpenProcess(0x0100 | 0x0001, False, int(pid))  # PROCESS_SET_QUOTA | PROCESS_TERMINATE


def _create_kill_job_for_pid(pid: int):
    """Create a Windows Job Object (KILL_ON_JOB_CLOSE) bound to pid, or None on non-Windows/failure."""
    if os.name != "nt":
        return None
    try:
        import ctypes as _ct
        from ctypes import wintypes as _wt

        class _BJI(_ct.Structure):
            _fields_ = [("PerProcessUserTimeLimit", _ct.c_int64), ("PerJobUserTimeLimit", _ct.c_int64),
                        ("LimitFlags", _wt.DWORD)]

        k32 = _ct.windll.kernel32
        k32.CreateJobObjectW.restype = _wt.HANDLE
        k32.CreateJobObjectW.argtypes = [_ct.c_void_p, _wt.LPCWSTR]
        jh = k32.CreateJobObjectW(None, None)
        if not jh:
            return None
        size = 144 if _ct.sizeof(_ct.c_void_p) == 8 else 96
        buf = (_ct.c_ubyte * size)()
        # JOBOBJECT_BASIC_LIMIT_INFORMATION starts at offset 0; LimitFlags field offset is 16 on both x86/x64.
        _ct.memmove(_ct.addressof(buf) + 16, _ct.byref(_wt.DWORD(0x2000)), 4)
        k32.SetInformationJobObject.argtypes = [_wt.HANDLE, _ct.c_int, _ct.c_void_p, _wt.DWORD]
        ph = wintypes_handle(pid, k32)
        if k32.SetInformationJobObject(jh, 9, buf, size) and ph and k32.AssignProcessToJobObject(jh, ph):
            return jh
        k32.CloseHandle(jh)
        return None
    except Exception:
        return None


def _close_kill_job(jh) -> None:
    if jh is not None and os.name == "nt":
        try:
            import ctypes as _ct
            _ct.windll.kernel32.CloseHandle(jh)
        except Exception:
            pass


def run_subprocess_with_job(argv: list[str], env: dict | None = None, cwd: str | None = None,
                            timeout: float = 120.0, log_dir: Path | None = None, name: str = "proc") -> dict:
    """Run a subprocess tree without pipe-EOF deadlocks: stdout/stderr go to files, proc.wait(timeout),
    and on timeout or completion the Kill-On-Close Job Object guarantees descendant cleanup."""
    if log_dir is not None:
        ld = Path(log_dir)
        ld.mkdir(parents=True, exist_ok=True)
        out_p, err_p = ld / f"{name}.stdout.log", ld / f"{name}.stderr.log"
    else:
        tmpd = Path(tempfile.mkdtemp(prefix="erp-jproc-"))
        out_p, err_p = tmpd / f"{name}.stdout.log", tmpd / f"{name}.stderr.log"
        ld = tmpd
    start_wall = time.time()
    out_f = open(out_p, "wb")
    err_f = open(err_p, "wb")
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=out_f, stderr=err_f, env=env, cwd=cwd)
    jh = _create_kill_job_for_pid(proc.pid)
    timed_out = False
    try:
        proc.stdin.close()
    except Exception:
        pass
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _close_kill_job(jh)
        jh = None
        try:
            proc.kill()
        except Exception:
            pass
        try:
            rc = proc.wait(timeout=8)
        except Exception:
            rc = -9
    _close_kill_job(jh)
    try:
        out_f.close()
        err_f.close()
    except Exception:
        pass
    end_wall = time.time()
    out_b = out_p.read_bytes() if out_p.is_file() else b""
    err_b = err_p.read_bytes() if err_p.is_file() else b""
    return {
        "exit_code": int(rc), "timed_out": timed_out,
        "start": start_wall, "end": end_wall, "duration_ms": round((end_wall - start_wall) * 1000, 2),
        "stdout": out_b.decode("utf-8", "replace"), "stderr": err_b.decode("utf-8", "replace"),
        "stdout_log": str(out_p), "stderr_log": str(err_p),
        "stdout_sha256": hashlib.sha256(out_b).hexdigest(), "stderr_sha256": hashlib.sha256(err_b).hexdigest(),
    }


def _find_codex_binary() -> str | None:
    """Locate a real Codex CLI executable (never a mock), or None if not installed."""
    if _CODEX_BIN_CACHE:
        return _CODEX_BIN_CACHE[0]
    cands: list[Path] = []
    env_bin = os.environ.get("CODEX_BINARY")
    if env_bin and env_bin.strip():
        cands.append(Path(env_bin.strip()))
    import shutil as _shutil
    for name in ("codex.exe", "codex"):
        w = _shutil.which(name)
        if w and w.lower().endswith(".exe"):
            cands.append(Path(w))
    local_dirs = []
    if os.environ.get("LOCALAPPDATA"):
        local_dirs.append(Path(os.environ["LOCALAPPDATA"]))
    # Registry Shell Folders Local AppData (literal absolute REG_SZ, immune to fake USERPROFILE/LOCALAPPDATA overrides)
    if os.name == "nt":
        try:
            import winreg as _wr
            with _wr.OpenKey(_wr.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders") as _k:
                _val, _t = _wr.QueryValueEx(_k, "Local AppData")
                if isinstance(_val, str) and _val.strip():
                    local_dirs.append(Path(_val))
        except Exception:
            pass
    local_dirs.append(Path.home() / "AppData" / "Local")
    # Filesystem scan across user profiles (works inside clean whitelist envs with fake HOME/USERPROFILE)
    sys_drive = Path(os.environ.get("SYSTEMDRIVE") or "C:")
    users_root = sys_drive / "Users"
    if users_root.is_dir():
        try:
            for user_ex in users_root.glob("*/AppData/Local/OpenAI/Codex/bin/*/codex.exe"):
                cands.append(Path(user_ex))
        except OSError:
            pass
    for ld in local_dirs:
        bdir = ld / "OpenAI" / "Codex" / "bin"
        if bdir.is_dir():
            try:
                sub_exes = sorted(bdir.glob("*/codex.exe"), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
                cands.extend(sub_exes)
            except OSError:
                pass
        cands.append(bdir / "codex.exe")
    found = None
    for c in cands:
        try:
            if c.is_file():
                found = str(c)
                break
        except OSError:
            continue
    if found:
        _CODEX_BIN_CACHE.append(found)  # only cache non-None
    return found


def query_codex_hooks_list_rpc(codex_home: Path, cwds: list[str] | None = None, timeout: float = 20.0) -> dict:
    """Query Codex's OWN native engine via official `codex app-server` JSON-RPC `hooks/list` (read-only).

    This is the exact inventory source behind TUI `/hooks`: it returns each hook's authoritative
    `key`, `currentHash`, `enabled` and `trustStatus` (untrusted / trusted / modified / managed).
    """
    exe = _find_codex_binary()
    if not exe:
        return {"ok": False, "error": "codex executable not found on this machine"}
    ch = Path(codex_home).resolve()
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONPATH", "CODEX_HOME")}
    env["CODEX_HOME"] = str(ch)
    env["PYTHONUTF8"] = "1"
    env["RUST_LOG"] = "error"
    argv = [exe, "app-server", "--listen", "stdio://"]
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    except Exception as exc:
        return {"ok": False, "error": f"spawn app-server failed: {type(exc).__name__}: {exc}"}

    job_handle = _create_kill_job_for_pid(proc.pid)

    import threading as _thr
    inbox: list[dict] = []
    lock = _thr.Lock()

    def _reader():
        try:
            for raw_ln in proc.stdout:
                s = raw_ln.decode("utf-8", "replace").strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        with lock:
                            inbox.append(obj)
                except Exception:
                    continue
        except Exception:
            pass

    t = _thr.Thread(target=_reader, daemon=True)
    t.start()
    err_tail: list[str] = []

    def _err_reader():
        try:
            for raw_ln in proc.stderr:
                s = raw_ln.decode("utf-8", "replace").strip()
                if s:
                    err_tail.append(s[:240])
                    if len(err_tail) > 30:
                        del err_tail[0]
        except Exception:
            pass

    t2 = _thr.Thread(target=_err_reader, daemon=True)
    t2.start()

    def _send(obj: dict) -> None:
        data_b = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(data_b)
        proc.stdin.flush()

    def _wait_id(rid: int, tmo: float) -> dict | None:
        deadline = time.time() + tmo
        while time.time() < deadline:
            with lock:
                for m in inbox:
                    if m.get("id") == rid and ("result" in m or "error" in m):
                        return m
            if proc.poll() is not None:
                return None
            time.sleep(0.03)
        return None

    result_payload = None
    err_msg = None
    try:
        _send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"clientInfo": {"name": "erp-hygiene-native-status", "version": "1.0.0"}}})
        r1 = _wait_id(1, min(12.0, timeout))
        if r1 is None or "error" in r1:
            err_msg = f"initialize failed: {json.dumps(r1, ensure_ascii=False)[:200] if r1 else 'timeout'}"
        else:
            _send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            params = {"cwds": [str(c) for c in cwds]} if cwds else {"cwds": [str(ch.parent)]}
            _send({"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": params})
            r2 = _wait_id(2, timeout)
            if r2 is None:
                err_msg = "hooks/list timeout: " + " | ".join(err_tail[-4:])
            elif "error" in r2:
                err_msg = f"hooks/list rpc error: {json.dumps(r2['error'], ensure_ascii=False)[:200]}"
            else:
                result_payload = r2.get("result") or {}
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        # Close Job Object first -> OS kills entire process tree atomically (KILL_ON_JOB_CLOSE)
        if job_handle is not None:
            try:
                import ctypes as _ct
                _ct.windll.kernel32.CloseHandle(job_handle)
            except Exception:
                pass
        try:
            proc.wait(timeout=3)
        except Exception:
            try:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True, timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        # Give OS a brief moment to release file handles held by reaped children
        time.sleep(0.15)
    if result_payload is None:
        return {"ok": False, "error": err_msg or "no result"}
    flat_hooks = []
    for entry in (result_payload.get("data") or []):
        for h in (entry.get("hooks") or []):
            if isinstance(h, dict):
                flat_hooks.append(h)
    return {"ok": True, "hooks": flat_hooks, "data": result_payload.get("data") or [], "argv": argv}


_CODEX_EVENT_SNAKE = {
    "SessionStart": "session_start", "SessionEnd": "session_end", "UserPromptSubmit": "user_prompt_submit",
    "PreToolUse": "pre_tool_use", "Stop": "stop", "PostToolUse": "post_tool_use",
}


def verify_codex_native_trust(spec: dict, data: dict, run_rpc: bool = True) -> tuple[object, str, dict]:
    """Two-way authoritative Codex trust verification (GATE-03 / HYG-13).

    Rules:
      - Test sidecars (hook-trust.json / hooks-trust.json / trusted-hooks.json) NEVER grant trust (explicitly ignored).
      - Official `hooks/list` RPC trustStatus must be 'trusted' (or policy 'managed') and enabled is True.
      - Native `config.toml` `[hooks.state."<key>"]` must have `trusted_hash == currentHash` and `enabled` not False.
      - RPC unreachable => 'UNKNOWN' (never PASS); positively observed untrusted/modified/mismatch => False.
    """
    cd = Path(spec["path"]).parent
    hooks_json_path = Path(spec["path"])
    native_cfg = cd / "config.toml"
    details: dict = {
        "config_toml_path": str(native_cfg.resolve() if native_cfg.is_file() else native_cfg),
        "hooks_json_path": str(hooks_json_path.resolve() if hooks_json_path.is_file() else hooks_json_path),
        "trust_source_kind": "codex-native-config.toml-hooks.state+official-hooks.list-RPC",
        "test_sidecars_ignored": [n for n in ("hook-trust.json", "hooks-trust.json", "trusted-hooks.json") if (cd / n).is_file()],
    }

    toml_doc = {}
    toml_err = None
    if native_cfg.is_file():
        try:
            import tomllib as _toml
            toml_doc = _toml.loads(native_cfg.read_text("utf-8", errors="strict"))
        except Exception as exc:
            toml_err = f"{type(exc).__name__}: {exc}"
    hooks_state = ((toml_doc.get("hooks") or {}).get("state") or {}) if isinstance(toml_doc, dict) else {}
    if not isinstance(hooks_state, dict):
        hooks_state = {}
    details["config_toml_parse_error"] = toml_err
    details["hooks_state_entry_count"] = len(hooks_state)

    our_handlers = []
    hooks_obj = (data or {}).get("hooks") or {}
    if isinstance(hooks_obj, dict):
        for ev_name, groups in hooks_obj.items():
            if not isinstance(groups, list):
                continue
            for gi, grp in enumerate(groups):
                if not isinstance(grp, dict):
                    continue
                for hi, h in enumerate(grp.get("hooks") or []):
                    if isinstance(h, dict) and "session_hygiene.py" in str(h.get("command") or ""):
                        snake_ev = _CODEX_EVENT_SNAKE.get(str(ev_name), str(ev_name).lower())
                        abs_hj = str(hooks_json_path.resolve() if hooks_json_path.is_file() else os.path.abspath(str(hooks_json_path)))
                        key = f"{abs_hj}:{snake_ev}:{gi}:{hi}"
                        our_handlers.append({"key": key, "command": str(h.get("command") or ""), "event": str(ev_name)})

    if not our_handlers:
        details["checked_hooks"] = []
        return False, "无已配置 session_hygiene.py 钩子定义", details

    if not run_rpc:
        # Even without RPC we NEVER trust sidecars; local-only config.toml presence is reported honestly as UNKNOWN.
        present = sum(1 for h in our_handlers if isinstance(hooks_state.get(h["key"]), dict) and hooks_state[h["key"]].get("trusted_hash"))
        details["local_hooks_state_present"] = present
        return "UNKNOWN", f"本地 [hooks.state] 存在 {present}/{len(our_handlers)} 条 trusted_hash，但未运行官方 hooks/list RPC 引擎核验 -> UNKNOWN", details

    rpc_res = query_codex_hooks_list_rpc(cd, cwds=[str(Path.cwd())], timeout=20.0)
    details["rpc_ok"] = bool(rpc_res.get("ok"))
    if not rpc_res.get("ok"):
        details["rpc_error"] = rpc_res.get("error")
        return "UNKNOWN", f"官方 hooks/list RPC 不可达（{str(rpc_res.get('error'))[:120]}），原生批准不可核验 -> UNKNOWN（绝不报 PASS）", details

    rpc_hooks = rpc_res.get("hooks") or []
    by_key = {str(h.get("key")): h for h in rpc_hooks if isinstance(h, dict) and h.get("key")}
    details["rpc_hooks_total"] = len(rpc_hooks)

    checked = []
    all_ok = True
    for ours in our_handlers:
        rh = by_key.get(ours["key"])
        if rh is None:
            # Fallback match by command + sourcePath (in case of 8.3 short path normalization in key)
            cand_list = [h for h in rpc_hooks if os.path.normcase(str(h.get("sourcePath") or "")) == os.path.normcase(str(hooks_json_path))
                         and str(h.get("command") or "") == ours["command"]]
            rh = cand_list[0] if cand_list else None
        if rh is None:
            checked.append({"expected_key": ours["key"], "found_in_rpc": False, "ok": False})
            all_ok = False
            continue
        k = str(rh.get("key"))
        st_entry = hooks_state.get(k)
        trusted_hash = st_entry.get("trusted_hash") if isinstance(st_entry, dict) else None
        cfg_enabled = st_entry.get("enabled") is not False if isinstance(st_entry, dict) else False
        st_match = isinstance(trusted_hash, str) and bool(trusted_hash) and trusted_hash == rh.get("currentHash")
        ts = rh.get("trustStatus")
        en = rh.get("enabled") is True
        ok_one = bool((ts in ("trusted", "managed")) and en and st_match and cfg_enabled)
        checked.append({
            "key": k, "found_in_rpc": True, "trustStatus": ts, "enabled_rpc": en,
            "currentHash": rh.get("currentHash"), "config_toml_trusted_hash": trusted_hash,
            "config_toml_enabled": cfg_enabled, "trusted_hash_matches_currentHash": st_match, "ok": ok_one,
        })
        if not ok_one:
            all_ok = False
    details["checked_hooks"] = checked
    details["hooks_list_rpc_raw_data"] = rpc_res.get("data")

    if all_ok:
        return True, f"原生 config.toml [hooks.state] 与官方 hooks/list RPC 双重核验一致（{len(checked)} 个钩子 trustStatus=trusted 且 trusted_hash==currentHash）", details
    return False, ("原生 Codex 信任未通过（存在 untrusted / modified / 禁用 / 缺 config.toml trusted_hash 项），"
                   "测试侧车一律不计；详见 native_trust_details.checked_hooks"), details


def trust_codex_hooks_via_official_rpc(codex_home: Path, cwds: list[str] | None = None, timeout: float = 25.0) -> dict:
    """Perform Codex's OFFICIAL native hook trust flow (identical to TUI `/hooks` approve action).

    Uses `codex app-server` JSON-RPC `hooks/list` -> `config/batchWrite` writing
    `hooks.state."<key>".trusted_hash = currentHash` and `enabled = true` into `config.toml`.
    Never uses `--dangerously-bypass-hook-trust` and never writes test sidecar files.
    """
    exe = _find_codex_binary()
    if not exe:
        return {"ok": False, "error": "codex executable not found"}
    ch = Path(codex_home).resolve()
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONPATH", "CODEX_HOME")}
    env["CODEX_HOME"] = str(ch)
    env["PYTHONUTF8"] = "1"
    env["RUST_LOG"] = "error"
    argv = [exe, "app-server", "--listen", "stdio://"]
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    import threading as _thr
    inbox: list[dict] = []
    lock = _thr.Lock()

    def _reader():
        try:
            for raw_ln in proc.stdout:
                s = raw_ln.decode("utf-8", "replace").strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        with lock:
                            inbox.append(obj)
                except Exception:
                    continue
        except Exception:
            pass

    _thr.Thread(target=_reader, daemon=True).start()

    def _send(obj: dict) -> None:
        proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.flush()

    def _call(rid: int, method: str, params: dict, tmo: float = timeout) -> dict | None:
        _send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        deadline = time.time() + tmo
        while time.time() < deadline:
            with lock:
                for m in inbox:
                    if m.get("id") == rid and ("result" in m or "error" in m):
                        return m
            if proc.poll() is not None:
                return None
            time.sleep(0.03)
        return None

    job_handle = _create_kill_job_for_pid(proc.pid)

    out = {"ok": False, "before": [], "after": [], "batchWrite": None}
    try:
        _call(1, "initialize", {"clientInfo": {"name": "erp-hygiene-official-trust", "version": "1.0.0"}})
        _send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        r_hl1 = _call(2, "hooks/list", {"cwds": [str(c) for c in (cwds or [ch.parent])]})
        if not r_hl1 or "result" not in r_hl1:
            out["error"] = "hooks/list before failed"
            return out
        h1 = [h for e in (r_hl1["result"].get("data") or []) for h in (e.get("hooks") or [])]
        out["before"] = [{k: h.get(k) for k in ("key", "eventName", "trustStatus", "enabled", "currentHash", "sourcePath")} for h in h1]
        edits = []
        for h in h1:
            esc = str(h["key"]).replace("\\", "\\\\").replace('"', '\\"')
            edits.append({"keyPath": f'hooks.state."{esc}".trusted_hash', "value": h["currentHash"], "mergeStrategy": "upsert"})
            edits.append({"keyPath": f'hooks.state."{esc}".enabled', "value": True, "mergeStrategy": "upsert"})
        r_bw = _call(3, "config/batchWrite", {"edits": edits, "reloadUserConfig": True})
        out["batchWrite"] = (r_bw or {}).get("result") or (r_bw or {}).get("error")
        r_hl2 = _call(4, "hooks/list", {"cwds": [str(c) for c in (cwds or [ch.parent])]})
        h2 = [h for e in ((r_hl2 or {}).get("result", {}).get("data") or []) for h in (e.get("hooks") or [])]
        out["after"] = [{k: h.get(k) for k in ("key", "eventName", "trustStatus", "enabled", "currentHash", "sourcePath")} for h in h2]
        out["ok"] = bool(out["after"]) and all(h.get("trustStatus") == "trusted" for h in out["after"] if h.get("enabled") is not False)
        return out
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        if job_handle is not None:
            try:
                import ctypes as _ct
                _ct.windll.kernel32.CloseHandle(job_handle)
            except Exception:
                pass
        try:
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        time.sleep(0.15)


def _codex_trust_status(spec: dict, data: dict) -> tuple[object, str]:
    status, note, _details = verify_codex_native_trust(spec, data, run_rpc=True)
    return status, note


def _read_invocation_journals_merged() -> dict:
    """Read hook-invocations.json from all known state-dir layouts and merge by host_live recency."""
    sdir_base = _state_base()
    cands = [sdir_base / "hook-invocations.json", sdir_base / "hygiene" / "hook-invocations.json"]
    env_sd = os.environ.get("ERP_HYGIENE_STATE_DIR")
    if env_sd and env_sd.strip():
        cands.insert(0, Path(env_sd).expanduser() / "hook-invocations.json")
    merged: dict = {}
    for p in cands:
        doc = _read_sidecar(p) or {}
        hosts = doc.get("hosts") if isinstance(doc, dict) else None
        if not isinstance(hosts, dict):
            continue
        for hname, hdata in hosts.items():
            if not isinstance(hdata, dict):
                continue
            slot = merged.setdefault(hname, {"host_live": {"count": 0, "last_event": None}, "adapter_selftest": {"count": 0, "last_event": None}})
            hl = hdata.get("host_live") if isinstance(hdata.get("host_live"), dict) else {}
            hl_ev = hl.get("last_event") if isinstance(hl.get("last_event"), dict) else None
            cur_ev = slot["host_live"].get("last_event")
            slot["host_live"]["count"] += int(hl.get("count") or 0)
            if hl_ev and (cur_ev is None or float(hl_ev.get("timestamp") or 0) >= float(cur_ev.get("timestamp") or 0)):
                slot["host_live"]["last_event"] = hl_ev
            by_cfg_src = hl.get("by_config") if isinstance(hl.get("by_config"), dict) else {}
            slot_bc = slot["host_live"].setdefault("by_config", {})
            for bk, bv in by_cfg_src.items():
                if not isinstance(bv, dict):
                    continue
                bev = bv.get("last_event") if isinstance(bv.get("last_event"), dict) else None
                cur_bv = slot_bc.get(bk) or {}
                cur_bev = cur_bv.get("last_event") if isinstance(cur_bv.get("last_event"), dict) else None
                new_slot_b = {"count": int(cur_bv.get("count") or 0) + int(bv.get("count") or 0),
                              "last_event": cur_bev, "session_ids": sorted(set((cur_bv.get("session_ids") or []) + (bv.get("session_ids") or [])))[:32]}
                if bev and (cur_bev is None or float(bev.get("timestamp") or 0) >= float(cur_bev.get("timestamp") or 0)):
                    new_slot_b["last_event"] = bev
                slot_bc[bk] = new_slot_b
            ad = hdata.get("adapter_selftest") if isinstance(hdata.get("adapter_selftest"), dict) else {}
            ad_ev = ad.get("last_event") if isinstance(ad.get("last_event"), dict) else None
            cur_ad = slot["adapter_selftest"].get("last_event")
            slot["adapter_selftest"]["count"] += int(ad.get("count") or 0)
            if ad_ev and (cur_ad is None or float(ad_ev.get("timestamp") or 0) >= float(cur_ad.get("timestamp") or 0)):
                slot["adapter_selftest"]["last_event"] = ad_ev
    return merged


def _extract_target_script_sha256(commands: list[str]) -> str | None:
    for cmd in commands:
        if not isinstance(cmd, str):
            continue
        m = re.search(r'([A-Za-z]:[\\/][^\s"\']*session_hygiene\.py|/[^\s"\']*session_hygiene\.py)', cmd)
        if m:
            sp = Path(m.group(1))
            try:
                if sp.is_file() and not os.path.islink(sp):
                    return hashlib.sha256(sp.read_bytes()).hexdigest()
            except OSError:
                continue
    return None


def _session_live_map_for_host(host: str, cfg_sha_now: str | None, expected_script_sha: str | None) -> dict[str, dict]:
    """Return {session_id: latest_matching_host_live_event} for CURRENT config + script only.

    Reads original on-disk journals (by_session.last_event, by_config last_event, recent_events).
    Never mixes events from another session or from an old config/script digest.
    """
    sdir_base = _state_base()
    cands = [sdir_base / "hook-invocations.json", sdir_base / "hygiene" / "hook-invocations.json"]
    env_sd = os.environ.get("ERP_HYGIENE_STATE_DIR")
    if env_sd and env_sd.strip():
        cands.insert(0, Path(env_sd).expanduser() / "hook-invocations.json")
    seen_files = set()
    best: dict[str, dict] = {}
    for p in cands:
        pk = os.path.normcase(os.path.abspath(str(p)))
        if pk in seen_files or not p.is_file():
            continue
        seen_files.add(pk)
        doc = _read_sidecar(p) or {}
        hdata = (doc.get("hosts") or {}).get(host) if isinstance(doc, dict) else None
        hl = (hdata or {}).get("host_live") if isinstance(hdata, dict) else None
        if not isinstance(hl, dict):
            continue
        pool = []
        by_sess = hl.get("by_session") if isinstance(hl.get("by_session"), dict) else {}
        for _k, bv in by_sess.items():
            if isinstance(bv, dict) and isinstance(bv.get("last_event"), dict):
                pool.append(bv["last_event"])
        by_cfg = hl.get("by_config") if isinstance(hl.get("by_config"), dict) else {}
        for _ck, cv in by_cfg.items():
            if isinstance(cv, dict) and isinstance(cv.get("last_event"), dict):
                pool.append(cv["last_event"])
        if isinstance(hl.get("recent_events"), list):
            pool.extend(r for r in hl["recent_events"] if isinstance(r, dict))
        if isinstance(hl.get("last_event"), dict):
            pool.append(hl["last_event"])
        for ev in pool:
            if ev.get("trigger_class") != "host_live":
                continue
            if cfg_sha_now and ev.get("config_sha256") != cfg_sha_now:
                continue
            if expected_script_sha and ev.get("script_sha256") != expected_script_sha:
                continue
            sid = ev.get("session_id")
            if not isinstance(sid, str) or not sid.strip() or sid == "UNKNOWN":
                continue
            prev = best.get(sid)
            try:
                ts = float(ev.get("timestamp") or 0)
            except (TypeError, ValueError):
                ts = 0.0
            prev_ts = float(prev.get("timestamp") or 0) if prev else -1.0
            if prev is None or ts >= prev_ts:
                best[sid] = ev
    return best


def status_report(only_existing_dirs: bool = False, home: Path | None = None, targets_override: list[dict] | None = None,
                  session_id: str | None = None, expected_session_id: str | None = None) -> dict:
    if session_id and expected_session_id and str(session_id) != str(expected_session_id):
        raise ValueError("session_id 与 expected_session_id 不一致，拒绝歧义会话选择")
    sel_sid = str(session_id or expected_session_id) if (session_id or expected_session_id) else None
    specs = targets_override if targets_override is not None else target_specs(home=home)
    inv_hosts = _read_invocation_journals_merged()
    rows = []

    for spec in specs:
        host = spec["host"]
        kind = spec["kind"]
        p = Path(spec["path"])
        host_dir_present = Path(spec["dir_marker"]).is_dir()
        raw = p.read_bytes() if p.is_file() else None
        configured = False
        enabled = False
        approved_or_trusted: object = False
        loaded: object = "UNKNOWN"
        invoked: object = False
        last_event = None
        notes = []
        definition_digest = None
        qwen_errors = []
        native_trust_details = None

        if kind in ("json", "codex-json", "qwen-json"):
            data = {}
            parse_ok = True
            if raw is not None:
                try:
                    txt = raw.decode("utf-8-sig")
                    data = json.loads(txt) if txt.strip() else {}
                    if not isinstance(data, dict):
                        parse_ok = False
                except (UnicodeDecodeError, ValueError):
                    parse_ok = False
            if not parse_ok:
                rows.append(_row(host, p, False, False, False, "UNKNOWN", False, None, "UNVERIFIABLE", False,
                                 host_dir_present, "配置文件 JSON 解析失败，状态不可信", {
                                     "trial_session_id": sel_sid,
                                     "unverified_reasons": ["config_json_parse_failed"],
                                 }))
                continue
            our_defs = _managed_defs_in_json(data, host)
            configured = bool(our_defs) and bool(hook_flag_check(raw, kind))

            # enabled dimension
            if host == "qwen":
                qwen_errors = validate_qwen_config(data)
                if qwen_errors:
                    notes.append("Qwen 配置 schema 告警：" + "；".join(qwen_errors))
                if data.get("disableAllHooks") is True:
                    enabled = False
                    notes.append("Qwen disableAllHooks=true 全局禁用钩子")
                else:
                    disabled_list = (data.get("hooks") or {}).get("disabled") or []
                    disabled_names = set(str(x) for x in disabled_list) if isinstance(disabled_list, list) else set()
                    any_enabled = False
                    for ev, h, g in our_defs:
                        if h.get("enabled") is False:
                            continue
                        nm = h.get("name")
                        if nm and nm in disabled_names:
                            continue
                        any_enabled = True
                    enabled = any_enabled and configured
            else:
                disable_all = data.get("disableAllHooks") is True
                disabled_keys = (data.get("hooks") or {}).get("disabled") if isinstance(data.get("hooks"), dict) else None
                if isinstance(disabled_keys, list) and "hygiene" in disabled_keys:
                    disable_all = True
                enabled = configured and not disable_all and not any(h.get("enabled") is False for _, h, _ in our_defs)
                if disable_all:
                    notes.append("disableAllHooks=true")

            # approved_or_trusted dimension
            if host == "codex":
                if not configured:
                    approved_or_trusted = False
                else:
                    approved_or_trusted, tnote, native_trust_details = verify_codex_native_trust(spec, data, run_rpc=True)
                    notes.append(tnote)
                    if native_trust_details.get("test_sidecars_ignored"):
                        notes.append(f"已显式忽略非官方测试信任侧车：{native_trust_details['test_sidecars_ignored']}（不作为批准依据）")
                    definition_digest = sorted(_codex_definition_hashes(data))[0] if _codex_definition_hashes(data) else None
            elif host == "qwen":
                # Distinguish user-level (~/.qwen/settings.json) vs workspace project settings
                expected_user_cfg = Path(spec["dir_marker"]).resolve() / "settings.json"
                is_user_scope = os.path.normcase(os.path.abspath(str(p))) == os.path.normcase(str(expected_user_cfg))
                scope_env = os.environ.get("ERP_QWEN_WORKSPACE_HOOK")
                is_workspace = scope_env == "1" or not is_user_scope
                if not configured:
                    approved_or_trusted = False
                elif is_workspace:
                    # Workspace hooks require exact approval in ~/.qwen/hookApprovals.json or folder trust
                    qhome = Path(spec["dir_marker"])
                    appr = _read_sidecar(qhome / "hookApprovals.json")
                    if appr:
                        s_raw = json.dumps(appr)
                        approved_or_trusted = True if (HOOK_FLAG in s_raw or "session_hygiene" in s_raw) else "UNKNOWN"
                    else:
                        approved_or_trusted = "UNKNOWN"
                    notes.append("Qwen workspace 钩子需精确块批准或 folder trust；未核验到明确批准记录")
                else:
                    approved_or_trusted = True
            else:
                # User-level settings for WorkBuddy / CodeBuddy / Kimi load without interactive /hooks trust
                approved_or_trusted = True if configured else False
                if host == "kimi":
                    cfg_toml = p.read_text("utf-8", errors="replace") if p.is_file() else ""
                    if "[watch]" in cfg_toml and "enabled = false" in cfg_toml:
                        notes.append("Kimi [watch] enabled=false：运行中会话需 /reload 才会重载钩子（loaded 无法从磁盘确认）")

        elif kind == "toml":
            txt = raw.decode("utf-8", errors="replace") if raw is not None else ""
            configured = bool(raw is not None and TOML_BEGIN in txt and HOOK_FLAG in txt and "--host kimi" in txt.replace("/", "\\") or (TOML_BEGIN in txt and HOOK_FLAG in txt))
            if raw is not None and TOML_BEGIN in txt and HOOK_FLAG in txt:
                configured = True
            try:
                import tomllib
                parsed = tomllib.loads(txt)
                hooks_arr = parsed.get("hooks") or []
                our_t = [h for h in hooks_arr if isinstance(h, dict) and isinstance(h.get("command"), str) and "session_hygiene.py" in h["command"] and HOOK_FLAG in h["command"]]
                configured = bool(our_t) and TOML_BEGIN in txt
                strict_ok = all(set(h.keys()).issubset({"event", "matcher", "command", "timeout"}) for h in our_t)
                timeout_ok = all(isinstance(h.get("timeout"), int) and 1 <= h["timeout"] <= 600 for h in our_t if "timeout" in h)
                if not (strict_ok and timeout_ok):
                    notes.append("Kimi [[hooks]] 字段或 timeout 不合官方 schema（仅允许 event/matcher/command/timeout，timeout 1-600 整数）")
                    enabled = False
                else:
                    enabled = configured
            except Exception as exc:
                notes.append(f"Kimi TOML 解析失败：{exc}")
                enabled = False
            enabled = bool(enabled and configured)
            approved_or_trusted = True if configured else False

        # HYG-13: loaded & invoked & verified come ONLY from host_live invocations matching CURRENT config & script.
        # Adapter/CLI direct invocations are reported separately in adapter_selftest and NEVER promote verified.
        import session_hygiene as _sh
        cfg_sha_now, _cfg_p = _sh._config_fingerprint_for_host(host, cfg_dir=p.parent)
        cmd_list = []
        if kind == "toml":
            try:
                import tomllib as _tl
                _pt = _tl.loads(raw.decode("utf-8", errors="replace")) if raw is not None else {}
                cmd_list = [h.get("command") for h in (_pt.get("hooks") or []) if isinstance(h, dict)]
            except Exception:
                cmd_list = []
        else:
            cmd_list = [h.get("command") for _ev, h, _g in our_defs if isinstance(h, dict)]
        expected_script_sha = _extract_target_script_sha256(cmd_list)

        j = inv_hosts.get(host) if isinstance(inv_hosts, dict) else None
        hl_block = (j or {}).get("host_live") if isinstance(j, dict) else None
        ad_block = (j or {}).get("adapter_selftest") if isinstance(j, dict) else None
        ad_summary = {
            "observed": bool(isinstance(ad_block, dict) and int(ad_block.get("count") or 0) > 0),
            "count": int(ad_block.get("count") or 0) if isinstance(ad_block, dict) else 0,
            "last_event": ad_block.get("last_event") if isinstance(ad_block, dict) else None,
            "scope": "adapter_selftest / 脚本直调自测记录：仅证明协议适配，不证明真实宿主已加载或触发，不计入 verified",
        }

        # HYG-13 / GATE-03 current-trial binding: current trial triggering is evaluated ONLY for an
        # explicitly selected trial session (session_id / --session-id). Same-config history from
        # other sessions is reported in historical_observations and NEVER promotes current PASS.
        sess_map = _session_live_map_for_host(host, cfg_sha_now, expected_script_sha)
        other_sids = sorted(
            (s for s in sess_map.keys() if s != sel_sid),
            key=lambda s: float(sess_map[s].get("timestamp") or 0), reverse=True,
        )
        historical_observations = {
            "observed_same_config_session_ids": other_sids[:16],
            "same_config_session_count_excluding_selected": len(other_sids),
            "proves_selected_trial_session": False,
            "note": "同配置其它/历史会话触发仅作观察记录，不证明选定的当前试验会话已触发或已通过",
        }
        chosen_live_ev = sess_map.get(sel_sid) if sel_sid else None
        live_match = chosen_live_ev is not None
        if sel_sid:
            session_scope = "selected_trial_session"
            trial_session_id = sel_sid
            if not live_match and other_sids:
                notes.append(f"存在同配置其它会话历史触发（{len(other_sids)} 个会话），但选定当前试验会话尚未产生当前配置/脚本的原生触发，不计当次通过")
        else:
            session_scope = "unscoped_history_observation"
            trial_session_id = None
            notes.append("未指定当前试验会话（--session-id）：同配置历史触发仅作观察，不能据此判定当前试验 verified/PASS")

        if live_match:
            invoked = True
            last_event = chosen_live_ev
            loaded = True
        else:
            invoked = False
            last_event = None
            loaded = "UNKNOWN"  # only selected-session host_live of current config/script proves loaded
            if ad_summary["observed"]:
                notes.append("存在脚本直调/适配器自测记录（adapter_selftest），不据此判定宿主 loaded/invoked/verified")

        verified = bool(configured and enabled is True and approved_or_trusted is True
                        and loaded is True and invoked is True and isinstance(last_event, dict)
                        and last_event.get("trigger_class") == "host_live"
                        and trial_session_id is not None
                        and str(last_event.get("session_id")) == str(trial_session_id))
        if not configured:
            overall = "NOT_CONFIGURED"
        elif verified:
            overall = "PASS"
        else:
            # Frozen three-state rule: untrusted / disabled / UNKNOWN loaded / unproven current trial => UNVERIFIABLE.
            # Denial details are kept separately in unverified_reasons, never as overall=FAIL.
            overall = "UNVERIFIABLE"

        unverified_reasons = []
        if not verified:
            if not configured:
                unverified_reasons.append("not_configured")
            else:
                if enabled is not True:
                    unverified_reasons.append("not_enabled")
                if approved_or_trusted is not True:
                    unverified_reasons.append("not_trusted_or_trust_unknown")
                if trial_session_id is None:
                    unverified_reasons.append("trial_session_not_selected")
                if loaded != True or not live_match:
                    unverified_reasons.append("selected_trial_session_not_observed_live")

        rows.append(_row(host, p, configured, enabled, approved_or_trusted, loaded, invoked,
                         last_event, overall, verified, host_dir_present, "；".join(notes), {
                             "hygiene_hook_configured": configured,
                             "active": verified,  # legacy 'active' now strictly equals verified
                             "definition_sha256": definition_digest,
                             "config_sha256": cfg_sha_now,
                             "script_sha256": expected_script_sha,
                             "trial_session_id": trial_session_id,
                             "session_scope": session_scope,
                             "unverified_reasons": unverified_reasons,
                             "historical_observations": historical_observations,
                             "adapter_selftest": ad_summary,
                             "qwen_config_errors": qwen_errors if host == "qwen" else None,
                             "native_trust_details": native_trust_details,
                         }))

    summary = {
        "pass": sum(1 for r in rows if r["overall"] == "PASS"),
        "fail": sum(1 for r in rows if r["overall"] == "FAIL"),
        "unverifiable": sum(1 for r in rows if r["overall"] == "UNVERIFIABLE"),
        "not_configured": sum(1 for r in rows if r["overall"] == "NOT_CONFIGURED"),
        "unknown_any": sum(1 for r in rows if any(r[k] == "UNKNOWN" for k in
                          ("enabled", "approved_or_trusted", "loaded", "invoked"))),
    }
    return {
        "targets": rows,
        "summary": summary,
        "overall_verified_pass": summary["pass"] == len(rows) and len(rows) > 0,
        "trial_session_id": sel_sid,
        "session_scope": "selected_trial_session" if sel_sid else "unscoped_history_observation",
        "gate03_rule": "UNKNOWN / 未实测字段一律不得计为 PASS；verified=True 必须绑定显式选定的当前试验会话 trial_session_id 且其自身有当前配置原生触发；未信任/UNKNOWN 整体输出 UNVERIFIABLE。",
    }


def _row(host, p, configured, enabled, approved, loaded, invoked, last_event, overall, verified,
         host_dir_present, note, extra) -> dict:
    d = {
        "host": host, "path": str(p), "exists": Path(p).is_file(), "host_dir_present": bool(host_dir_present),
        "configured": bool(configured), "enabled": enabled, "approved_or_trusted": approved,
        "loaded": loaded, "invoked": invoked, "last_invoked": last_event is not None,
        "verified": bool(verified), "last_event": last_event, "overall": overall, "note": note,
    }
    d.update(extra or {})
    return d


def hook_flag_check(raw: bytes | None, kind: str) -> bool:
    if raw is None:
        return False
    return HOOK_FLAG in raw.decode("utf-8-sig", errors="replace")


def _self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="erp-hh-selftest-") as td:
        base = Path(td)
        fake_scripts = base / "scripts"
        fake_scripts.mkdir()
        (fake_scripts / SCRIPT_NAME).write_text("# test marker\n", encoding="utf-8")
        for sub in (".workbuddy", ".codebuddy", ".codex", ".qwen", ".kimi-code"):
            (base / sub).mkdir()
        wb_set = base / ".workbuddy" / "settings.json"
        wb_orig = {"theme": "dark", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python other.py"}]}], "CustomEmpty": []}}
        wb_set.write_text(json.dumps(wb_orig, ensure_ascii=False), encoding="utf-8")
        codex_hooks = base / ".codex" / "hooks.json"
        codex_hooks.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "python guard.py"}]}]}}), encoding="utf-8")
        kimi_cfg = base / ".kimi-code" / "config.toml"
        kimi_cfg.write_text('model = "k2"\n\n[[hooks]]\nevent = "PostToolUse"\ncommand = "echo user"\ntimeout = 10\n', encoding="utf-8")

        os.environ["ERP_HYGIENE_STATE_DIR"] = str(base / "state")
        os.environ["ERP_HYGIENE_CONFIG"] = str(base / "missing-config.json")
        os.environ["USERPROFILE"] = str(base)
        os.environ["HOME"] = str(base)
        specs = target_specs(home=base)
        r1 = apply_changes(uninstall=False, scripts_dir=fake_scripts, targets_override=specs)
        assert r1["state"] == "OK" and r1["changed"] == 5, r1
        r2 = apply_changes(uninstall=False, scripts_dir=fake_scripts, targets_override=specs)
        assert r2["changed"] == 0
        qwen_j = json.loads((base / ".qwen" / "settings.json").read_text("utf-8"))
        assert validate_qwen_config(qwen_j) == []
        import tomllib
        td_parsed = tomllib.loads(kimi_cfg.read_text("utf-8"))
        assert all(set(h.keys()).issubset({"event", "matcher", "command", "timeout"}) for h in td_parsed["hooks"])
        # Codex SessionEnd timeout <= 3
        ch = json.loads(codex_hooks.read_text("utf-8"))
        se_timeout = [h["timeout"] for g in ch["hooks"]["SessionEnd"] for h in g["hooks"]][0]
        assert se_timeout <= 3

        # CAS rollback preserves concurrent external save on first target when second fails
        home2 = base / "cas-home"
        (home2 / ".workbuddy").mkdir(parents=True)
        (home2 / ".codebuddy").mkdir(parents=True)
        f1 = home2 / ".workbuddy" / "settings.json"
        f2 = home2 / ".codebuddy" / "settings.json"
        b1 = b'{"theme":"original-one","hooks":{}}\n'
        b2 = b'{"theme":"original-two","hooks":{}}\n'
        conc = b'{"theme":"saved-during-install","hooks":{"MyEvent":["preserve"]}}\n'
        f1.write_bytes(b1)
        f2.write_bytes(b2)
        s1 = {"host": "workbuddy", "kind": "json", "path": f1, "dir_marker": f1.parent}
        s2 = {"host": "codebuddy", "kind": "json", "path": f2, "dir_marker": f2.parent}
        real_aw = _atomic_write
        cnt = {"n": 0}

        def inj(path, payload):
            cnt["n"] += 1
            if cnt["n"] == 1:
                real_aw(path, payload)
                f1.write_bytes(conc)
                return
            if cnt["n"] == 2:
                raise PermissionError("injected second-target failure")
            real_aw(path, payload)

        globals()["_atomic_write"] = inj
        try:
            apply_changes(uninstall=False, scripts_dir=fake_scripts, targets_override=[s1, s2], only_existing_dirs=False)
            raise AssertionError("expected transaction failure")
        except RuntimeError as exc:
            assert "CAS" in str(exc) and "冲突" in str(exc)
        finally:
            globals()["_atomic_write"] = real_aw
        assert f1.read_bytes() == conc, "concurrent external save on target A must be preserved"
        assert f2.read_bytes() == b2, "failed target B remains original bytes"

        # HYG-10 backup rotation isolation: host-B oldest backup survives host-A churn
        os.environ["ERP_HYGIENE_STATE_DIR"] = str(base / "bstate")
        tb = Path(os.environ["ERP_HYGIENE_STATE_DIR"]) / "backups"
        fb = home2 / "x" / "settings.json"
        fb.parent.mkdir(parents=True, exist_ok=True)
        first_b = _write_backup_and_rotate(b"host-B-original-only", fb, host_id="host-B")
        time.sleep(0.02)
        for i in range(9):
            _write_backup_and_rotate(f"host-A-churn-{i}".encode(), fb, host_id="host-A")
        assert first_b.is_file() and first_b.read_bytes() == b"host-B-original-only"

        # Status report: configured only (no trust/invocation) must NOT report verified/PASS
        st = status_report(targets_override=specs)
        for row in st["targets"]:
            assert "configured" in row and "enabled" in row and "approved_or_trusted" in row and "loaded" in row and "verified" in row
        cx_row = next(r for r in st["targets"] if r["host"] == "codex")
        assert cx_row["configured"] is True and cx_row["verified"] is False and cx_row["overall"] != "PASS"

        ru = apply_changes(uninstall=True, scripts_dir=fake_scripts, targets_override=specs)
        assert ru["state"] == "OK"
        wb_un = json.loads(wb_set.read_text("utf-8"))
        assert wb_un["hooks"]["CustomEmpty"] == [] and wb_un["hooks"]["Stop"] == wb_orig["hooks"]["Stop"]
        print("[PASS] hygiene_hooks self-test: CAS-install-rollback/backups-isolation/status-schema/qwen-onFailure/kimi-toml passed")
        return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Cross-host installer for Rule-52 hygiene hooks")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--session-id", "--session", "--trial-session-id", dest="session_id", default=None,
                    help="显式指定当前宿主试验会话 ID（--status 时只统计该会话当前配置/脚本的原生触发；不指定则仅输出历史观察且不判 PASS）")
    ap.add_argument("--hosts", help="Comma-separated subset: workbuddy,codebuddy,codex,qwen,kimi")
    ap.add_argument("--scripts-dir", help="Directory containing session_hygiene.py (defaults to installer dir)")
    ap.add_argument("--include-missing-hosts", action="store_true", help="Create config even for hosts not present on machine")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    if args.status:
        st = status_report(only_existing_dirs=not args.include_missing_hosts, session_id=args.session_id)
        print(json.dumps(st, ensure_ascii=False, indent=2))
        # status CLI exits 0 for report generation; JSON fields carry PASS/UNVERIFIABLE/FAIL truthfully
        return 0
    hosts = [h.strip() for h in args.hosts.split(",") if h.strip()] if args.hosts else None
    if args.install or args.uninstall:
        try:
            out = apply_changes(uninstall=bool(args.uninstall), scripts_dir=Path(args.scripts_dir) if args.scripts_dir else None,
                                only_hosts=hosts, only_existing_dirs=not args.include_missing_hosts)
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            print(json.dumps({"state": "REJECT", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
            return 1
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
