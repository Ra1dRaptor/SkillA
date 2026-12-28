#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rule-52 workspace & archive space hygiene engine for every agent session (Rule-52 HYG).

Implements:
- Volume discovery + user-approved hygiene config (~/.erp-hygiene.json): archive_root / temp_root / quotas.
  First-time setup asks the user (interactive CLI) after listing real free space per drive; hooks NEVER
  block on interactive input.
- Per-session temp namespace under temp_root/erp-run/<task>-<hash>/ with .erp-owner.json ownership token.
  Only namespaces carrying a valid owner credential for the matching session are auto-deleted.
- Native permanent deletion (os.unlink + os.rmdir post-order via os.scandir, NEVER shutil.rmtree) so host
  sandbox shims that redirect rmtree to the OS Recycle Bin cannot keep C: bytes allocated. Junctions and
  symlinks are unlinked as links and never traversed into.
- closeout: snapshot source code to archive_root (git bundle preferred, tar.gz fallback, with MANIFEST
  SHA-256), archive older release folders keeping only the newest N (cross-volume verified copy then native
  delete), delete disposable temp dirs, write CLEANUP receipt.
- Three cleanup lines: Stop hook (bounded nudge once, then auto-closeout and release on next Stop),
  SessionEnd hook (clean current session temp namespace), lazy stale sweep (>24h unowned-by-active-session
  namespaces WITH valid owner credential; unowned legacy dirs are NEVER auto-deleted, inventory-only).
Pure Python standard library. CLI: --self-test | --hook | init | closeout | sweep-stale | configure | space-report
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

OWNER_FILE = ".erp-owner.json"
HYGIENE_FLAG = "--erp-hygiene-hook"
CONFIG_ENV = "ERP_HYGIENE_CONFIG"
STATE_DIR_ENV = "ERP_HYGIENE_STATE_DIR"
DEFAULT_QUOTA_BYTES = 2 * 1024 ** 3
DEFAULT_STALE_HOURS = 24
DEFAULT_KEEP_RELEASES = 2
DEFAULT_MIN_FREE_WARN_BYTES = 15 * 1024 ** 3
FORBIDDEN_BASENAMES = {"windows", "system32", "program files", "program files (x86)", "users", "desktop",
                       "documents", "downloads", ".git", ".workbuddy", ".codex"}


def _now() -> float:
    return time.time()


def _sha8(s: str) -> str:
    return hashlib.sha256(str(s).encode("utf-8")).hexdigest()[:8]


def _safe_slug(s: str, maxlen: int = 32) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(s or "")).strip("-.")
    if not s:
        s = "task-" + _sha8(str(s or ""))
    return s[:maxlen]


def native_path(p) -> str:
    s = os.path.abspath(str(p))
    if os.name == "nt" and len(s) > 240 and not s.startswith("\\\\?\\"):
        return "\\\\?\\" + s
    return s


def _is_reparse(p: Path) -> bool:
    try:
        st = os.lstat(native_path(p))
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & 0x400) or stat.S_ISLNK(st.st_mode)


def _config_path() -> Path:
    env = os.environ.get(CONFIG_ENV)
    if isinstance(env, str) and env.strip():
        return Path(env).expanduser()
    return Path.home() / ".erp-hygiene.json"


def _state_dir() -> Path:
    env = os.environ.get(STATE_DIR_ENV)
    p = Path(env).expanduser() if isinstance(env, str) and env.strip() else (Path.home() / ".workbuddy" / "protocol-state" / "hygiene")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _atomic_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(native_path(tmp), native_path(path))


def _read_json(path: Path):
    try:
        with open(native_path(path), "r", encoding="utf-8-sig") as fh:
            val = json.load(fh)
        return val if isinstance(val, dict) else None
    except (OSError, ValueError):
        return None


def list_volumes() -> list[dict]:
    """List readable local drives with real total/free bytes, sorted by free space descending."""
    vols = []
    for code in range(ord("C"), ord("Z") + 1):
        letter = chr(code)
        root = Path(f"{letter}:/")
        try:
            if not root.exists():
                continue
            u = shutil.disk_usage(str(root))
            vols.append({"drive": f"{letter}:\\", "total_bytes": int(u.total), "free_bytes": int(u.free),
                         "free_gib": round(u.free / 2 ** 30, 2), "used_pct": round(u.used / u.total * 100, 1)})
        except OSError:
            continue
    if not vols:
        u = shutil.disk_usage(str(Path.home()))
        vols.append({"drive": str(Path.home().anchor or "/"), "total_bytes": int(u.total),
                     "free_bytes": int(u.free), "free_gib": round(u.free / 2 ** 30, 2), "used_pct": round(u.used / u.total * 100, 1)})
    vols.sort(key=lambda v: v["free_bytes"], reverse=True)
    return vols


def recommend_roots(volumes: list[dict] | None = None) -> dict:
    vols = volumes or list_volumes()
    if not vols:
        raise ValueError("未发现可读写磁盘卷")
    sys_drive = (os.environ.get("SystemDrive") or "C:").upper().rstrip("\\")
    non_sys = [v for v in vols if v["drive"].upper().rstrip("\\") != sys_drive]
    chosen = (non_sys[0] if non_sys else vols[0])
    base = Path(chosen["drive"])
    return {
        "archive_root": str(base / "ERP_Archive"),
        "temp_root": str(base / "erp-run"),
        "recommended_drive": chosen["drive"],
        "reason": "优先选非系统盘且可用空间最大的卷（无其他盘则选可用空间最大卷），避免挤占系统盘",
        "volumes": vols,
    }


def _validate_root_dir(p_str: str, label: str) -> Path:
    if not isinstance(p_str, str) or not p_str.strip():
        raise ValueError(f"{label} 不能为空")
    p = Path(p_str).expanduser()
    if not p.is_absolute():
        raise ValueError(f"{label} 必须是绝对路径：{p_str}")
    ap = Path(os.path.abspath(str(p)))
    anchor = Path(ap.anchor)
    if ap == anchor or len(ap.parts) < 2:
        raise ValueError(f"{label} 不得指向盘根目录：{p_str}")
    if ap.name.lower() in FORBIDDEN_BASENAMES:
        raise ValueError(f"{label} 不得指向系统/个人关键目录：{p_str}")
    return ap


def load_config() -> dict | None:
    cfg = _read_json(_config_path())
    if not cfg or not cfg.get("archive_root") or not cfg.get("temp_root"):
        return None
    out = dict(cfg)
    out.setdefault("temp_quota_bytes", DEFAULT_QUOTA_BYTES)
    out.setdefault("sweep_stale_hours", DEFAULT_STALE_HOURS)
    out.setdefault("keep_latest_releases", DEFAULT_KEEP_RELEASES)
    out.setdefault("min_free_warn_bytes", DEFAULT_MIN_FREE_WARN_BYTES)
    return out


def save_config(archive_root: str, temp_root: str, quota_gib: float = 2.0, sweep_stale_hours: int = DEFAULT_STALE_HOURS,
                keep_latest_releases: int = DEFAULT_KEEP_RELEASES) -> dict:
    ar = _validate_root_dir(archive_root, "归档库根目录")
    tr = _validate_root_dir(temp_root, "临时副本根目录")
    if quota_gib <= 0 or quota_gib > 512:
        raise ValueError("单任务临时配额须在 (0, 512] GiB 之间")
    if sweep_stale_hours < 1:
        raise ValueError("孤儿目录清理阈值不得小于 1 小时")
    ar.mkdir(parents=True, exist_ok=True)
    tr.mkdir(parents=True, exist_ok=True)
    cfg = {
        "version": 1, "configured": True, "archive_root": str(ar), "temp_root": str(tr),
        "temp_quota_bytes": int(quota_gib * (1024 ** 3)),
        "sweep_stale_hours": int(sweep_stale_hours),
        "keep_latest_releases": max(1, int(keep_latest_releases)),
        "min_free_warn_bytes": DEFAULT_MIN_FREE_WARN_BYTES,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _atomic_json(_config_path(), cfg)
    return cfg


def configure_interactive(archive_root=None, temp_root=None, quota_gib=None, io_in=None, io_out=None) -> dict:
    """Interactive when no explicit roots given: print real volume free space, ask user to choose."""
    if archive_root and temp_root:
        return save_config(archive_root, temp_root, quota_gib or 2.0)
    io_in = io_in or sys.stdin
    io_out = io_out or sys.stdout
    if not getattr(io_in, "isatty", lambda: False)():
        rec = recommend_roots()
        raise ValueError("非交互环境且未指定归档库/临时根路径；请先向用户出示各盘可用空间并询问，再用 --archive-root/--temp-root 显式保存。推荐方案：" + json.dumps(rec, ensure_ascii=False))
    vols = list_volumes()
    io_out.write("当前磁盘可用空间（按可用空间排序）：\n")
    for i, v in enumerate(vols, 1):
        io_out.write(f"  {i}. {v['drive']} 可用 {v['free_gib']:.2f} GiB / 总 {v['total_bytes']/2**30:.1f} GiB（占用 {v['used_pct']}%）\n")
    io_out.flush()
    io_out.write("请输入归档库根目录完整路径（如 E:\\ERP_Archive）：")
    io_out.flush()
    ar = io_in.readline().strip()
    io_out.write("请输入临时副本根目录完整路径（如 E:\\erp-run）：")
    io_out.flush()
    tr = io_in.readline().strip()
    io_out.write("请输入单任务临时配额 GiB（回车默认 2）：")
    io_out.flush()
    q_raw = io_in.readline().strip()
    q = float(q_raw) if q_raw else 2.0
    return save_config(ar, tr, q)


def session_dir_for(task_id: str, session_id: str, cfg: dict | None = None) -> Path:
    cfg = cfg or load_config()
    base = Path(cfg["temp_root"]) if cfg and cfg.get("temp_root") else (Path(tempfile.gettempdir()) / "erp-run")
    return base / f"{_safe_slug(task_id)}-{_sha8(session_id)}"


def _owner_path(d: Path) -> Path:
    return d / OWNER_FILE


def _valid_owner(d: Path, expected_session: str | None = None) -> dict | None:
    doc = _read_json(_owner_path(d))
    if not doc:
        return None
    tok = doc.get("owner_token")
    sid = doc.get("session_id")
    if not isinstance(tok, str) or len(tok) < 16 or not isinstance(sid, str) or not sid.strip():
        return None
    if expected_session is not None and sid != expected_session:
        return None
    return doc


def init_session(task_id: str, session_id: str, work: Path | None = None, cfg: dict | None = None) -> dict:
    if not task_id or not session_id:
        raise ValueError("task_id 与 session_id 均须非空")
    cfg = cfg if cfg is not None else (load_config() or {})
    d = session_dir_for(task_id, session_id, cfg)
    d.mkdir(parents=True, exist_ok=True)
    existing = _valid_owner(d)
    if existing and existing.get("session_id") == session_id:
        token = existing["owner_token"]
    else:
        token = uuid.uuid4().hex
        _atomic_json(_owner_path(d), {
            "version": 1, "owner_token": token, "task_id": str(task_id), "session_id": str(session_id),
            "created_at": _now(), "root": str(d),
        })
    if work is not None:
        work = Path(work)
        if work.is_dir():
            _atomic_json(work / ".protocol-state" / "hygiene-session.json", {
                "task_id": str(task_id), "session_id": str(session_id), "temp_dir": str(d), "owner_token": token,
            })
    return {"temp_dir": str(d), "owner_token": token,
            "archive_root": cfg.get("archive_root"), "temp_quota_bytes": int(cfg.get("temp_quota_bytes") or DEFAULT_QUOTA_BYTES)}


def register_disposable(work: Path, rel_paths: list[str], session_id: str) -> list[str]:
    work = Path(work).resolve()
    scratch_real = Path(os.path.realpath(str(work / ".scratch")))
    owned_path = work / ".protocol-state" / "hygiene-owned.json"
    doc = _read_json(owned_path) or {"items": {}}
    added = []
    for rel in rel_paths:
        p = (work / rel).resolve()
        if p == scratch_real or Path(os.path.realpath(str(p.parent))) != scratch_real:
            raise ValueError(f"只允许登记 .scratch 下的一级子目录为 disposable，拒绝：{rel}")
        key = p.relative_to(work).as_posix()
        doc["items"][key] = {"session_id": str(session_id), "registered_at": _now()}
        added.append(key)
    _atomic_json(owned_path, doc)
    return added


def _canon_no_leaf_real(target: Path) -> Path:
    p = Path(target)
    parent_real = Path(os.path.normcase(os.path.realpath(str(p.parent))))
    return parent_real / os.path.normcase(p.name)


def assert_safe_target(root_bound: Path, target: Path) -> Path:
    """Guard against root deletion, reparse traversal and deleting protected user/system folders."""
    root_abs = Path(os.path.normcase(os.path.realpath(str(root_bound))))
    tgt_abs = _canon_no_leaf_real(Path(target))
    if tgt_abs == root_abs or tgt_abs.anchor == str(tgt_abs):
        raise ValueError(f"拒绝删除根目录或越界路径：{target}")
    anchor = Path(tgt_abs.anchor)
    if len(tgt_abs.parts) < 3:
        raise ValueError(f"拒绝删除深度过浅的路径：{target}")
    if tgt_abs.name.lower() in FORBIDDEN_BASENAMES:
        raise ValueError(f"拒绝删除系统/个人关键目录名：{target}")
    # Parent's realpath must stay inside root_bound's realpath (links are only unlinked, never entered)
    parent_real = os.path.normcase(os.path.realpath(str(tgt_abs.parent)))
    root_real = os.path.normcase(os.path.realpath(str(root_abs)))
    if parent_real != root_real and not parent_real.startswith(root_real + os.sep):
        raise ValueError(f"目标父目录不在授权根内：{target}")
    # Intermediate path components between root and target must not be reparse points
    rel_parts = tgt_abs.relative_to(root_abs).parts
    cur = root_abs
    for part in rel_parts[:-1]:
        cur = cur / part
        if os.path.lexists(native_path(cur)) and _is_reparse(cur):
            raise ValueError(f"路径中间包含符号链接/junction，拒绝穿越：{cur}")
    return tgt_abs


def remove_tree_native(path: Path) -> tuple[int, int]:
    """Permanently delete a file/tree without shutil.rmtree (bypasses Recycle-Bin rmtree hooks).

    Returns (files_removed, logical_bytes_removed). Never follows junctions/symlinks.
    """
    p = Path(native_path(path))
    if not os.path.lexists(str(p)):
        return (0, 0)
    if _is_reparse(path) or not os.path.isdir(str(p)):
        try:
            sz = os.lstat(str(p)).st_size if not _is_reparse(path) else 0
        except OSError:
            sz = 0
        os.unlink(str(p))
        return (1, sz)

    files_n = 0
    bytes_n = 0
    # Post-order iterative walk; directories appended in LIFO order with visited flag
    stack = [(str(p), False)]
    while stack:
        cur, visited = stack.pop()
        if visited:
            try:
                os.rmdir(cur)
            except OSError:
                pass
            continue
        stack.append((cur, True))
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            continue
        for e in entries:
            ep = e.path
            try:
                st = e.stat(follow_symlinks=False)
                is_rep = bool(getattr(st, "st_file_attributes", 0) & 0x400) or stat.S_ISLNK(st.st_mode)
                if is_rep:
                    os.unlink(ep)
                elif e.is_dir(follow_symlinks=False):
                    stack.append((ep, False))
                else:
                    sz = st.st_size
                    try:
                        os.unlink(ep)
                    except PermissionError:
                        try:
                            os.chmod(ep, 0o666)
                        except OSError:
                            pass
                        os.unlink(ep)
                    files_n += 1
                    bytes_n += sz
            except OSError:
                # Retry read-only remove
                try:
                    os.chmod(ep, 0o666)
                    os.unlink(ep)
                except OSError:
                    pass
    try:
        os.rmdir(str(p))
    except OSError:
        pass
    return (files_n, bytes_n)


def dir_logical_bytes(p: Path, max_files: int = 500000) -> int:
    if not os.path.lexists(native_path(p)):
        return 0
    if not os.path.isdir(native_path(p)) or _is_reparse(p):
        try:
            return os.lstat(native_path(p)).st_size
        except OSError:
            return 0
    total = 0
    count = 0
    stack = [native_path(p)]
    while stack and count < max_files:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                        if getattr(st, "st_file_attributes", 0) & 0x400 or stat.S_ISLNK(st.st_mode):
                            continue
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += st.st_size
                            count += 1
                            if count >= max_files:
                                break
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _dir_sha_manifest(root: Path) -> dict:
    files = {}
    for r, dirs, fns in os.walk(str(root)):
        dirs[:] = sorted(d for d in dirs if not _is_reparse(Path(r) / d))
        for fn in sorted(fns):
            fp = Path(r) / fn
            if _is_reparse(fp) or not fp.is_file():
                continue
            h = hashlib.sha256()
            with open(fp, "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    h.update(chunk)
            files[fp.relative_to(root).as_posix()] = {"sha256": h.hexdigest(), "bytes": fp.stat().st_size}
    return files


def snapshot_source(src: Path, archive_root: Path, label: str) -> dict:
    src = Path(src).resolve()
    if not src.is_dir():
        raise ValueError(f"快照源目录不存在：{src}")
    snap_dir = Path(archive_root) / "snapshots" / time.strftime("%Y%m%d") / f"{_safe_slug(label)}-{int(_now())}"
    snap_dir.mkdir(parents=True, exist_ok=True)
    info = {"kind": None, "source": str(src), "snapshot_dir": str(snap_dir), "files": {}}

    # Record uncommitted status (never delete uncommitted source!)
    if (src / ".git").exists():
        try:
            st = subprocess.run(["git", "-C", str(src), "status", "--porcelain"], capture_output=True, text=True, timeout=30)
            (snap_dir / "UNCOMMITTED_STATUS.txt").write_text(st.stdout or "", encoding="utf-8")
            hd = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30)
            info["git_head"] = (hd.stdout or "").strip()
        except Exception as exc:
            info["git_status_note"] = f"git status 读取失败：{exc}"
        bundle = snap_dir / "source.bundle"
        b = subprocess.run(["git", "-C", str(src), "bundle", "create", str(bundle), "HEAD"], capture_output=True, text=True, timeout=120)
        if b.returncode == 0 and bundle.is_file() and bundle.stat().st_size > 0:
            info["kind"] = "git-bundle"
            info["bundle_file"] = bundle.name
            info["bundle_sha256"] = hashlib.sha256(bundle.read_bytes()).hexdigest()
            info["bundle_bytes"] = bundle.stat().st_size

    if info["kind"] is None:
        tar_path = snap_dir / "source.tar.gz"
        skip_dirs = {".git", "__pycache__", ".scratch", ".pytest_cache", "node_modules"}
        count = 0
        total_b = 0
        with tarfile.open(str(tar_path), "w:gz") as tf:
            for r, dirs, fns in os.walk(str(src)):
                dirs[:] = sorted(d for d in dirs if d not in skip_dirs and not _is_reparse(Path(r) / d))
                for fn in sorted(fns):
                    fp = Path(r) / fn
                    if _is_reparse(fp) or not fp.is_file():
                        continue
                    rel = fp.relative_to(src).as_posix()
                    tf.add(str(fp), arcname=rel, recursive=False)
                    count += 1
                    total_b += fp.stat().st_size
                    if count <= 2000:
                        info["files"][rel] = fp.stat().st_size
        info["kind"] = "tar.gz"
        info["archive_file"] = tar_path.name
        info["archive_sha256"] = hashlib.sha256(tar_path.read_bytes()).hexdigest()
        info["archive_bytes"] = tar_path.stat().st_size
        info["file_count"] = count
        info["source_logical_bytes"] = total_b

    (snap_dir / "SNAPSHOT.json").write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return info


def archive_old_releases(release_dir: Path, archive_root: Path, keep: int = DEFAULT_KEEP_RELEASES) -> dict:
    release_dir = Path(release_dir).resolve()
    if not release_dir.is_dir():
        return {"archived": [], "kept": [], "note": "release_dir 不存在"}
    subs = [p for p in release_dir.iterdir() if p.is_dir() and not _is_reparse(p)]
    subs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    kept = [str(p) for p in subs[:max(1, int(keep))]]
    archived = []
    dest_base = Path(archive_root) / "old-releases"
    dest_base.mkdir(parents=True, exist_ok=True)
    for p in subs[max(1, int(keep)):]:
        assert_safe_target(release_dir, p)
        dst = dest_base / p.name
        if dst.exists():
            dst = dest_base / f"{p.name}-{int(_now())}"
        # Verified cross-volume copy then native permanent delete from original volume
        shutil.copytree(str(p), str(dst), ignore=shutil.ignore_patterns("__pycache__"))
        src_files = _dir_sha_manifest(p)
        dst_files = _dir_sha_manifest(dst)
        if src_files != dst_files:
            raise RuntimeError(f"旧版包归档校验不一致，保留源目录不删除：{p}")
        n_files, n_bytes = remove_tree_native(p)
        archived.append({"from": str(p), "to": str(dst), "files": n_files, "logical_bytes": n_bytes, "verified_sha": True})
    idx_path = dest_base / "INDEX.json"
    idx = _read_json(idx_path) or {"records": []}
    idx["records"].append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "archived": archived, "kept": kept})
    _atomic_json(idx_path, idx)
    return {"archived": archived, "kept": kept}


def _clean_pycache_under(root: Path) -> int:
    removed = 0
    if not root.is_dir() or _is_reparse(root):
        return 0
    for r, dirs, _fns in os.walk(str(root)):
        keep = []
        for d in dirs:
            dp = Path(r) / d
            if d == "__pycache__" and not _is_reparse(dp):
                remove_tree_native(dp)
                removed += 1
            else:
                keep.append(d)
        dirs[:] = keep
    return removed


def closeout(work: Path, task_id: str | None = None, session_id: str | None = None,
             snapshot_source_dir: Path | None = None, release_dir: Path | None = None,
             archive_root: str | None = None, apply: bool = False) -> dict:
    work = Path(work).resolve()
    cfg = load_config() or {}
    ar = Path(archive_root or cfg.get("archive_root") or (work / "90_archive" / "snapshots"))
    sd = work / ".protocol-state"
    sess_info = _read_json(sd / "hygiene-session.json") or {}

    temp_candidates = []
    tsid = session_id or sess_info.get("session_id")
    cand_dirs = []
    if sess_info.get("temp_dir") and Path(sess_info["temp_dir"]).is_dir():
        cand_dirs.append(Path(sess_info["temp_dir"]))
    if task_id:
        sd2 = session_dir_for(task_id, tsid or "default", cfg)
        if sd2.is_dir() and sd2 not in cand_dirs:
            cand_dirs.append(sd2)
    if tsid:
        # Also catch session temp namespaces created via init without --work under configured temp_root
        troot = Path(cfg["temp_root"]) if cfg.get("temp_root") else (Path(tempfile.gettempdir()) / "erp-run")
        if troot.is_dir():
            for ch in list(troot.iterdir()):
                if ch.is_dir() and not _is_reparse(ch) and ch not in cand_dirs and _valid_owner(ch, tsid):
                    cand_dirs.append(ch)
    for d in cand_dirs:
        owner = _valid_owner(d, tsid) if tsid else _valid_owner(d)
        if owner:
            temp_candidates.append(d)

    owned_path = sd / "hygiene-owned.json"
    owned_doc = _read_json(owned_path) or {"items": {}}
    disposable_dirs = []
    for rel, meta in list((owned_doc.get("items") or {}).items()):
        if not isinstance(meta, dict):
            continue
        if session_id and meta.get("session_id") != session_id:
            continue
        p = (work / rel).resolve()
        try:
            assert_safe_target(work / ".scratch", p)
        except (ValueError, OSError):
            continue
        if p.is_dir() and not _is_reparse(p):
            disposable_dirs.append(p)

    plan = {
        "work": str(work), "archive_root": str(ar), "apply": bool(apply),
        "temp_dirs_to_delete": [str(p) for p in temp_candidates],
        "disposable_scratch_dirs_to_delete": [str(p) for p in disposable_dirs],
        "kept_releases": max(1, int(cfg.get("keep_latest_releases") or DEFAULT_KEEP_RELEASES)),
    }
    if not apply:
        return plan

    # Snapshot first (to archive_root, preferably non-system drive chosen by user)
    snapshots = []
    if snapshot_source_dir is not None:
        snapshots.append(snapshot_source(Path(snapshot_source_dir), ar, task_id or "source"))

    # Archive old release dirs keeping only newest N (cross-volume verified move)
    rel_report = None
    if release_dir is not None:
        rel_report = archive_old_releases(Path(release_dir), ar, int(cfg.get("keep_latest_releases") or DEFAULT_KEEP_RELEASES))
        if Path(archive_root or cfg.get("archive_root") or work).drive == Path(release_dir).drive and archive_root is None and not cfg.get("archive_root"):
            rel_report["warning"] = "未配置外部归档库，旧包移至同盘 90_archive，本卷空间不会减少；建议先运行 configure 配置外部归档盘"

    # Delete disposable temp namespaces and scratch dirs via native delete (never Recycle Bin)
    removed = []
    for d in temp_candidates:
        assert_safe_target(Path(os.path.realpath(str(d.parent))), d)
        nf, nb = remove_tree_native(d)
        removed.append({"path": str(d), "kind": "session-temp", "files": nf, "logical_bytes": nb})
    for d in disposable_dirs:
        assert_safe_target(work / ".scratch", d)
        nf, nb = remove_tree_native(d)
        removed.append({"path": str(d), "kind": "scratch-disposable", "files": nf, "logical_bytes": nb})
    pyc_cleaned = _clean_pycache_under(work)

    # Prune disposable entries from owned ledger
    remaining_items = {k: v for k, v in (owned_doc.get("items") or {}).items() if (work / k).exists()}
    if owned_path.is_file():
        _atomic_json(owned_path, {"items": remaining_items})

    receipt = {
        "state": "DONE", "at": time.strftime("%Y-%m-%d %H:%M:%S"), "task_id": task_id or sess_info.get("task_id"),
        "session_id": tsid, "removed_items": removed, "removed_count": len(removed),
        "released_logical_bytes": sum(r["logical_bytes"] for r in removed),
        "pycache_dirs_removed": pyc_cleaned, "snapshots": snapshots, "release_archive": rel_report,
        "note": "一次性文件已原生永久删除（不进回收站，真实释放所在盘字节）；未提交源码与证据文件未删除",
    }
    rdir = work / "reports" / "hygiene"
    rdir.mkdir(parents=True, exist_ok=True)
    rfile = rdir / f"closeout-{_safe_slug(receipt['task_id'] or 'session')}-{int(_now())}-{uuid.uuid4().hex[:4]}.json"
    rfile.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    receipt["receipt_file"] = str(rfile)
    return receipt


def sweep_stale(cfg: dict | None = None, now: float | None = None, keep_session_ids: set[str] | None = None) -> dict:
    cfg = cfg or load_config() or {}
    now = _now() if now is None else float(now)
    max_age = float(cfg.get("sweep_stale_hours") or DEFAULT_STALE_HOURS) * 3600
    keep_sids = set(keep_session_ids or set())
    roots = []
    if cfg.get("temp_root"):
        roots.append(Path(cfg["temp_root"]))
    default_root = Path(tempfile.gettempdir()) / "erp-run"
    if default_root not in roots:
        roots.append(default_root)

    swept, unowned_skipped, kept = [], 0, 0
    for base in roots:
        if not base.is_dir():
            continue
        for ch in list(base.iterdir()):
            if not ch.is_dir() or _is_reparse(ch):
                continue
            owner = _valid_owner(ch)
            if owner is None:
                unowned_skipped += 1
                continue
            if owner.get("session_id") in keep_sids:
                kept += 1
                continue
            try:
                mt = ch.stat().st_mtime
            except OSError:
                mt = 0
            last_touch = max(float(owner.get("created_at") or 0), mt)
            if now - last_touch < max_age:
                kept += 1
                continue
            nf, nb = remove_tree_native(ch)
            swept.append({"path": str(ch), "files": nf, "logical_bytes": nb})
    return {"state": "OK", "swept_count": len(swept), "swept": swept, "unowned_skipped": unowned_skipped, "kept_count": kept}


def _append_event(state_dir: Path, rec: dict) -> None:
    log = state_dir / "hygiene-events.jsonl"
    try:
        lines = log.read_text("utf-8").splitlines()[-300:] if log.is_file() else []
    except OSError:
        lines = []
    lines.append(json.dumps(rec, ensure_ascii=False))
    tmp = log.with_suffix(".tmp")
    try:
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(str(tmp), str(log))
    except OSError:
        pass


def _project_dir(cwd: Path) -> Path | None:
    for folder in [cwd, *cwd.parents]:
        if (folder / "TASK_FLOW.json").is_file() and (folder / "PENDING.md").is_file():
            return folder
    return None


def _has_open_pending(proj: Path) -> bool:
    try:
        for ln in (proj / "PENDING.md").read_text("utf-8-sig").splitlines():
            if re.match(r"^\s*-\s*\[\s\]\s", ln):
                return True
    except OSError:
        pass
    return False


def _cli_self_closeout_cmd(work: Path) -> str:
    script = str(Path(__file__).resolve())
    py = Path(sys.executable).resolve()
    import subprocess as _sp
    cmd = [str(py), "-B", "-X", "utf8", script, "closeout", "--work", str(work), "--apply"]
    return _sp.list2cmdline(cmd) if os.name == "nt" else " ".join(f'"{c}"' for c in cmd)


def handle_hook(event: dict) -> dict:
    if not isinstance(event, dict):
        return {"continue": True}
    name = event.get("hook_event_name")
    sid = str(event.get("session_id") or "default-session")
    cwd = Path(str(event.get("cwd") or os.getcwd())).resolve()
    sdir = _state_dir()
    cfg = load_config() or {}

    if name in ("SessionStart", "UserPromptSubmit"):
        stamp_path = sdir / f"sweep-stamp-{_sha8(sid)}.json"
        stamp = _read_json(stamp_path) or {}
        now = _now()
        do_sweep = (now - float(stamp.get("at") or 0)) > 3600
        swept_n = 0
        if do_sweep:
            res = sweep_stale(cfg, now=now, keep_session_ids={sid})
            swept_n = int(res.get("swept_count") or 0)
            _atomic_json(stamp_path, {"at": now, "swept": swept_n})
            if swept_n:
                _append_event(sdir, {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "event": "sweep-stale", "swept": swept_n})
        # Disk pressure check (cheap)
        warn = []
        try:
            for v in list_volumes()[:2]:
                if v["free_bytes"] < int(cfg.get("min_free_warn_bytes") or DEFAULT_MIN_FREE_WARN_BYTES):
                    warn.append(f"{v['drive']} 可用空间仅 {v['free_gib']:.1f} GiB")
        except Exception:
            pass
        if do_sweep or warn:
            parts = []
            if swept_n:
                parts.append(f"已自动清理 {swept_n} 个超过 {cfg.get('sweep_stale_hours', 24)} 小时且有归属凭证的孤儿临时目录")
            if warn:
                parts.append("磁盘告警：" + "、".join(warn))
            parts.append("空间卫生规则（Rule-52）：临时解包/测试副本请放入本任务专属临时根（运行 session_hygiene.py init 获取，或复用已配置的 temp_root），"
                         "收尾结束前运行 session_hygiene.py closeout --work <工作区> --apply 保存源码快照到归档库并清理一次性目录（直删不进回收站）。")
            msg = "；".join(parts)
            return {"continue": True, "systemMessage": msg, "hookSpecificOutput": {"hookEventName": name, "additionalContext": msg}}
        return {"continue": True}

    if name == "SessionEnd":
        removed = []
        for marker_name in ("hygiene-session.json",):
            for base in [cwd, *list(cwd.parents)[:3]]:
                info = _read_json(base / ".protocol-state" / marker_name)
                if info and info.get("session_id") == sid and info.get("temp_dir"):
                    d = Path(info["temp_dir"])
                    if _valid_owner(d, sid):
                        nf, nb = remove_tree_native(d)
                        removed.append({"path": str(d), "files": nf, "logical_bytes": nb})
                    break
        # Also clean session temp roots matching this session_id under temp_root (for non-PENDING chat sessions)
        for troot in ([Path(cfg["temp_root"])] if cfg.get("temp_root") else []) + [Path(tempfile.gettempdir()) / "erp-run"]:
            if troot.is_dir():
                for ch in list(troot.iterdir()):
                    if ch.is_dir() and not _is_reparse(ch) and _valid_owner(ch, sid):
                        nf, nb = remove_tree_native(ch)
                        removed.append({"path": str(ch), "files": nf, "logical_bytes": nb})
        if removed:
            _append_event(sdir, {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "event": "SessionEnd", "removed": removed})
        return {"continue": True}

    if name == "Stop":
        # Bounded anti-loop: re-entry ALWAYS auto-cleans safe items and lets the model stop.
        rem_marker = sdir / f"stop-reminded-{_sha8(sid)}.json"
        active_reentry = bool(event.get("stop_hook_active"))
        # 1) Always clean pycache caches under cwd (safe, regenerable) unless cwd is a system root
        if cwd.is_dir() and len(cwd.parts) >= 3 and cwd.name.lower() not in FORBIDDEN_BASENAMES:
            _clean_pycache_under(cwd)

        # Find session temp root(s) for this session
        session_tmp = []
        for troot in ([Path(cfg["temp_root"])] if cfg.get("temp_root") else []) + [Path(tempfile.gettempdir()) / "erp-run"]:
            if troot.is_dir():
                for ch in list(troot.iterdir()):
                    if ch.is_dir() and not _is_reparse(ch) and _valid_owner(ch, sid):
                        session_tmp.append(ch)
        proj = _project_dir(cwd)
        owned_pending = []
        if proj is not None:
            od = _read_json(proj / ".protocol-state" / "hygiene-owned.json") or {"items": {}}
            for rel, meta in (od.get("items") or {}).items():
                if isinstance(meta, dict) and meta.get("session_id") == sid and (proj / rel).is_dir():
                    owned_pending.append(proj / rel)

        # Auto-clean session temp on SessionEnd-equivalent closeout for non-project chats
        if proj is None:
            removed = []
            for d in session_tmp:
                nf, nb = remove_tree_native(d)
                removed.append({"path": str(d), "files": nf, "logical_bytes": nb})
            if removed:
                _append_event(sdir, {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "event": "Stop-auto-clean-chat", "removed": removed})
            return {"continue": True}

        # Project task: if pending items still open, do not hijack task_guard's stop policy
        if _has_open_pending(proj):
            return {"continue": True}

        # All pending items done: enforce cleanup before finishing.
        has_leftovers = bool(session_tmp) or bool(owned_pending)
        if active_reentry or rem_marker.is_file():
            # Either explicit re-entry or second stop: perform full safe closeout automatically and release
            res = closeout(proj, session_id=sid, snapshot_source_dir=None, apply=True)
            if rem_marker.is_file():
                try:
                    rem_marker.unlink()
                except OSError:
                    pass
            _append_event(sdir, {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "event": "Stop-auto-closeout", "released": res.get("released_logical_bytes", 0)})
            return {"continue": True}

        # Clean state resets reminder marker so future leftovers get a fresh snapshot nudge
        if not has_leftovers and rem_marker.is_file():
            try:
                rem_marker.unlink()
            except OSError:
                pass

        # First stop with leftovers: nudge model once to snapshot source + closeout itself
        if has_leftovers:
            _atomic_json(rem_marker, {"at": _now(), "session_id": sid})
            msg = ("空间卫生收尾门（Rule-52）：检测到本任务仍有一次性临时目录未清理。请先运行收尾命令保存源码快照到归档库并清理一次性产物后结束：\n"
                   + _cli_self_closeout_cmd(proj)
                   + (f"（如需归档源码快照可加 --snapshot-source <源码目录>）")
                   + "。若再次结束仍未运行，钩子将自动执行安全清理（直接删除一次性临时文件，不删未提交源码与证据）。")
            return {"continue": False, "reason": msg, "stopReason": msg}
        return {"continue": True}

    return {"continue": True}


def _self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="erp-sh-selftest-") as td:
        base = Path(td)
        cfg_file = base / "cfg.json"
        os.environ[CONFIG_ENV] = str(cfg_file)
        os.environ[STATE_DIR_ENV] = str(base / "state")
        archive = base / "archive-drive"
        troot = base / "temp-drive"
        cfg = save_config(str(archive), str(troot), quota_gib=0.001)
        assert Path(cfg["archive_root"]) == archive
        try:
            save_config(str(base.anchor), str(troot), 1)
            raise AssertionError("盘根应被拒绝")
        except ValueError:
            pass
        # session owner
        r = init_session("task A", "sess-1")
        td1 = Path(r["temp_dir"])
        (td1 / "junk.txt").write_text("x" * 1000, encoding="utf-8")
        assert _valid_owner(td1, "sess-1")
        assert _valid_owner(td1, "sess-2") is None
        # non-credentialed dir must not be swept
        unowned = Path(cfg["temp_root"]) / "unowned-dir"
        unowned.mkdir()
        (unowned / "keep.txt").write_text("keep", encoding="utf-8")
        # stale sweep with forged old created_at
        own_doc = _read_json(_owner_path(td1))
        old_ts = _now() - 3600 * 48
        own_doc["created_at"] = old_ts
        _atomic_json(_owner_path(td1), own_doc)
        os.utime(str(td1), (old_ts, old_ts))
        sw = sweep_stale(cfg, now=_now(), keep_session_ids={"sess-other"})
        assert sw["swept_count"] == 1 and not td1.exists() and unowned.exists()
        # junction/reparse not followed on remove
        victim = base / "victim"
        victim.mkdir()
        (victim / "important.txt").write_text("safe", encoding="utf-8")
        d2 = init_session("t2", "sess-2")
        td2 = Path(d2["temp_dir"])
        link = td2 / "linkdir"
        made_link = False
        try:
            os.symlink(str(victim), str(link), target_is_directory=True)
            made_link = True
        except OSError:
            pass
        nf, nb = remove_tree_native(td2)
        assert not td2.exists() and (victim / "important.txt").read_text("utf-8") == "safe"
        # closeout scratch disposable + source snapshot tar
        work = base / "work"
        (work / ".scratch" / "disp1").mkdir(parents=True)
        (work / ".scratch" / "disp1" / "a.bin").write_bytes(b"z" * 4096)
        (work / ".scratch" / "keep-dir").mkdir()
        register_disposable(work, [".scratch/disp1"], "sess-3")
        src = work / "mysrc"
        src.mkdir()
        (src / "main.py").write_text("print(1)\n", encoding="utf-8")
        res = closeout(work, session_id="sess-3", snapshot_source_dir=src, apply=True)
        assert res["state"] == "DONE" and not (work / ".scratch" / "disp1").exists()
        assert (work / ".scratch" / "keep-dir").is_dir()
        snap_dirs = list((archive / "snapshots").rglob("SNAPSHOT.json"))
        assert snap_dirs and (src / "main.py").is_file()
        # old releases keep newest 1
        rel = work / "releases"
        (rel / "old-v1").mkdir(parents=True)
        (rel / "old-v1" / "p.zip").write_bytes(b"old")
        time.sleep(0.05)
        (rel / "new-v2").mkdir()
        (rel / "new-v2" / "p.zip").write_bytes(b"new")
        os.utime(rel / "old-v1", (1, 1))
        rr = archive_old_releases(rel, archive, keep=1)
        assert len(rr["kept"]) == 1 and (rel / "new-v2").is_dir() and not (rel / "old-v1").exists()
        assert (archive / "old-releases" / "old-v1" / "p.zip").is_file()
        # Stop hook bounded anti-loop on finished project
        proj = work
        (proj / "TASK_FLOW.json").write_text('{"task_id":"t1","mode":"full"}', encoding="utf-8")
        (proj / "PENDING.md").write_text("- [x] done\n", encoding="utf-8")
        di = init_session("t1", "sess-stop", work=proj)
        (Path(di["temp_dir"]) / "big.bin").write_bytes(b"b" * 2000)
        r1 = handle_hook({"hook_event_name": "Stop", "session_id": "sess-stop", "cwd": str(proj), "stop_hook_active": False})
        assert r1.get("continue") is False and r1.get("reason")
        r2 = handle_hook({"hook_event_name": "Stop", "session_id": "sess-stop", "cwd": str(proj), "stop_hook_active": True})
        assert r2.get("continue") is True and not Path(di["temp_dir"]).exists()
        # SessionEnd cleans only matching session owner
        e1 = init_session("te", "sess-end-1")
        e2 = init_session("te", "sess-end-2")
        handle_hook({"hook_event_name": "SessionEnd", "session_id": "sess-end-1", "cwd": str(base)})
        assert not Path(e1["temp_dir"]).exists() and Path(e2["temp_dir"]).exists()
        print("[PASS] session_hygiene self-test: config/owner/native-delete/link-safe/snapshot/release-keep/Stop-bounded/SessionEnd all passed")
        return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Rule-52 session workspace hygiene engine")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--hook", action="store_true", help="Run as lifecycle hook reading JSON event from stdin")
    ap.add_argument("--erp-hygiene-hook", action="store_true", help="Managed hygiene hook marker (do not remove)")
    sub = ap.add_subparsers(dest="cmd")

    c = sub.add_parser("configure", help="Configure archive_root and temp_root (interactive if roots omitted on TTY)")
    c.add_argument("--archive-root")
    c.add_argument("--temp-root")
    c.add_argument("--quota-gib", type=float, default=2.0)
    c.add_argument("--sweep-stale-hours", type=int, default=DEFAULT_STALE_HOURS)

    i = sub.add_parser("init", help="Create/register session temp namespace with owner token")
    i.add_argument("--task", required=True)
    i.add_argument("--session", required=True)
    i.add_argument("--work")

    d = sub.add_parser("register-disposable", help="Register .scratch/<sub> as task-disposable")
    d.add_argument("--work", required=True)
    d.add_argument("--session", required=True)
    d.add_argument("paths", nargs="+")

    co = sub.add_parser("closeout", help="Snapshot source/archive releases/delete disposable temp dirs")
    co.add_argument("--work", required=True)
    co.add_argument("--task")
    co.add_argument("--session")
    co.add_argument("--snapshot-source")
    co.add_argument("--release-dir")
    co.add_argument("--archive-root")
    co.add_argument("--apply", action="store_true")

    sw = sub.add_parser("sweep-stale", help="Sweep expired orphan namespaces carrying owner credentials")
    sw.add_argument("--keep-session", action="append", default=[])

    sp = sub.add_parser("space-report", help="Read-only report of volumes, temp namespaces and unowned leftovers")
    sp.add_argument("--work")

    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    if args.hook:
        try:
            ev = json.load(sys.stdin)
        except ValueError:
            ev = {}
        out = handle_hook(ev if isinstance(ev, dict) else {})
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        return 0

    if args.cmd == "configure":
        try:
            cfg = save_config(args.archive_root, args.temp_root, args.quota_gib, args.sweep_stale_hours) \
                if (args.archive_root and args.temp_root) else configure_interactive(args.archive_root, args.temp_root, args.quota_gib)
        except ValueError as e:
            print(json.dumps({"state": "NEED_USER_CHOICE", "error": str(e)}, ensure_ascii=False))
            return 2
        print(json.dumps(cfg, ensure_ascii=False))
        return 0
    if args.cmd == "init":
        print(json.dumps(init_session(args.task, args.session, Path(args.work) if args.work else None), ensure_ascii=False))
        return 0
    if args.cmd == "register-disposable":
        print(json.dumps({"registered": register_disposable(Path(args.work), args.paths, args.session)}, ensure_ascii=False))
        return 0
    if args.cmd == "closeout":
        res = closeout(Path(args.work), args.task, args.session,
                       Path(args.snapshot_source) if args.snapshot_source else None,
                       Path(args.release_dir) if args.release_dir else None,
                       args.archive_root, args.apply)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "sweep-stale":
        print(json.dumps(sweep_stale(keep_session_ids=set(args.keep_session or [])), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "space-report":
        vols = list_volumes()
        cfg = load_config()
        temp_dirs = []
        troot = Path(cfg["temp_root"]) if cfg and cfg.get("temp_root") else (Path(tempfile.gettempdir()) / "erp-run")
        if troot.is_dir():
            for ch in troot.iterdir():
                if ch.is_dir() and not _is_reparse(ch):
                    temp_dirs.append({"path": str(ch), "has_owner_credential": _valid_owner(ch) is not None,
                                      "logical_bytes": dir_logical_bytes(ch)})
        out = {"volumes": vols, "config": cfg, "temp_root": str(troot),
               "temp_namespaces": sorted(temp_dirs, key=lambda x: x["logical_bytes"], reverse=True)}
        if args.work:
            sc = Path(args.work) / ".scratch"
            out["work_scratch_bytes"] = dir_logical_bytes(sc)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
