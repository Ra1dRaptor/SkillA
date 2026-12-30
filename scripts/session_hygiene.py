#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rule-52 workspace & archive space hygiene engine (hardened r10-hardening edition).

Security model (never relies on prompt nudges or hook blocking as sole barrier):
- Root paths (archive_root / temp_root) are validated component-by-component WITHOUT following reparse
  points. On Windows every existing component is opened with FILE_FLAG_OPEN_REPARSE_POINT and verified
  via GetFileInformationByHandle (volume serial + file index) and GetFinalPathNameByHandleW. Identity
  (volume, file_id, final_path) is pinned in config v2 and re-verified before every apply operation.
- Ownership (.erp-owner.json schema 2) is authenticated by HMAC-SHA256 with a key held outside user
  workspaces (state dir) AND mirrored in an ACID SQLite issuance ledger binding canonical root path,
  task_id, session_id, generation and live (volume, file_id). Forged/copied/tampered/old-schema markers
  are rejected by _valid_owner.
- Session lifecycle uses a persistent SQLite registry (active / ended, lease_expires_at, last_heartbeat).
  Stale sweep only deletes namespaces whose session has a trustworthy `ended` record past the stale
  grace window; missing SessionEnd, disabled hooks, expired leases or state conflicts are RETAINED and
  reported as unobservable (never guessed dead from directory mtime).
- Namespace directory identity uses full untruncated (task_id, session_id) SHA-256 digest (24 hex chars),
  never a truncated slug alone; collisions with mismatching owner identity raise ValueError.
- Disposable .scratch entries can only be created through create_disposable (never retroactively claim
  pre-existing non-empty directories via register_disposable). Both .scratch root and child identities
  are pinned and re-checked with no-follow handles at closeout (reparse swap refuses deletion).
- Deletion reports per-item intent/result/error/existence and returns DONE (exit 0) only when all intended
  removals succeeded, no residuals remain and the receipt file was atomically persisted and read back.
  Otherwise PARTIAL (exit 2) or FAILED (exit 1). Native unlink/rmdir errors are never swallowed.
- Space accounting separates logical bytes, allocated bytes (NTFS AllocationSize via
  GetFileInformationByHandleEx(FileStandardInfo) or POSIX st_blocks, deduplicated by volume+file_id for
  hardlinks) and per-volume free-byte deltas; unverifiable allocation is reported as UNVERIFIABLE.
- Quota: write_temp_file enforces atomic cross-process quota inside SQLite BEGIN IMMEDIATE transactions
  for our managed write entry; un-interceptable host shell writes are explicitly reported UNVERIFIABLE
  (config records quota_mode honestly and never claims a global hard write barrier).
- Host hook protocols (workbuddy, codebuddy, codex, kimi, qwen) are adapted per official documentation:
  Codex Stop continuation uses decision=block JSON, SessionEnd timeout<=3s; Kimi blocks via exit 2 + stderr
  or hookSpecificOutput.permissionDecision=deny, SessionEnd is observation-only, fail-open on error, and
  remote-environment sessions never trigger local auto-deletion; Qwen uses command+args, onFailure:block
  is only set on the 8 officially supported events, and Stop/SessionEnd follow Qwen output rules.

Pure Python standard library. CLI: --self-test | --hook [--host H] [--event E] | init | end-session |
create-disposable | register-disposable | closeout | sweep-stale | configure | write-temp | space-report
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import struct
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
MIN_QUOTA_BYTES = 1 * 1024 ** 2       # 1 MiB minimum: 1-byte quotas are nonsense configuration
MAX_QUOTA_BYTES = 512 * 1024 ** 3     # 512 GiB maximum
MIN_LEASE_TTL_SECONDS = 3600
DEFAULT_STALE_HOURS = 24
DEFAULT_KEEP_RELEASES = 2
DEFAULT_MIN_FREE_WARN_BYTES = 15 * 1024 ** 3
OWNER_SCHEMA = 2
FORBIDDEN_BASENAMES = {"windows", "system32", "program files", "program files (x86)", "users", "desktop",
                       "documents", "downloads", ".git", ".workbuddy", ".codex"}
REPARSE_ATTR = 0x400

QWEN_ONFAILURE_BLOCK_EVENTS = frozenset({
    "PreToolUse", "PostToolUse", "PostToolBatch", "UserPromptSubmit",
    "UserPromptExpansion", "PreCompact", "PermissionRequest", "TodoCreated",
})
HOST_PROFILES = {
    "workbuddy": {
        "config_path": "~/.workbuddy/settings.json", "format": "json-settings-hooks",
        "input_fields": ["hook_event_name", "session_id", "cwd", "transcript_path", "last_assistant_message", "stop_hook_active", "tool_name", "tool_input"],
        "output_schema": "stdout JSON {continue, reason?, stopReason?, systemMessage?, hookSpecificOutput?} at exit 0",
        "block_exit_code": 0, "error_semantics": "continue:true on internal error (fail-open for hygiene hook)",
        "timeout_seconds": 20, "session_end_timeout_max": 30, "session_end_blocking": False,
        "blocking_events": ["PreToolUse", "UserPromptSubmit", "Stop"],
        "approval_required": "user-level settings loaded directly (WorkBuddy Desktop 5.13.2 reads ~/.workbuddy/settings.json)",
        "execution_location": "local host machine",
        "verified_live_status": "User-level Stop hook verified on WorkBuddy 5.13.2 in prior session; SessionEnd/UserPromptSubmit live trigger in new isolated session NOT verified in this round -> UNVERIFIABLE",
    },
    "codebuddy": {
        "config_path": "~/.codebuddy/settings.json", "format": "json-settings-hooks",
        "input_fields": ["hook_event_name", "session_id", "cwd", "transcript_path", "tool_name", "tool_input"],
        "output_schema": "stdout JSON {continue, reason?} at exit 0",
        "block_exit_code": 0, "error_semantics": "continue:true on internal error",
        "timeout_seconds": 20, "session_end_timeout_max": 30, "session_end_blocking": False,
        "blocking_events": ["PreToolUse", "UserPromptSubmit", "Stop"],
        "approval_required": "user-level settings", "execution_location": "local host machine",
        "verified_live_status": "Not live-verified in this round -> UNVERIFIABLE",
    },
    "codex": {
        "config_path": "$CODEX_HOME/hooks.json or ~/.codex/hooks.json", "format": "codex-hooks-json",
        "input_fields": ["session_id", "transcript_path", "cwd", "hook_event_name", "model", "turn_id", "stop_hook_active", "last_assistant_message", "reason"],
        "output_schema": "exit 0 with valid JSON on stdout: Stop continuation {decision:'block', reason}; context {hookSpecificOutput:{hookEventName, additionalContext}}; PreToolUse deny {hookSpecificOutput:{hookEventName:'PreToolUse', permissionDecision:'deny', permissionDecisionReason}}; exit 2 + stderr also blocks. Plain text on Stop exit 0 is INVALID; continue:false STOPS hook run (does NOT continue turn)",
        "block_exit_code": 2, "error_semantics": "hook failure reported, normal processing continues (SessionEnd/PostToolUse non-blocking); fail-open for safety barrier purposes",
        "timeout_seconds": 20, "session_end_timeout_max": 3, "session_end_default_timeout": 1, "session_end_blocking": False,
        "blocking_events": ["PreToolUse", "PermissionRequest", "UserPromptSubmit", "Stop"],
        "approval_required": "exact hook definition hash must be reviewed and trusted via /hooks (non-managed hooks skipped until trusted; hash change invalidates prior trust)",
        "execution_location": "local host machine",
        "verified_live_status": "Live /hooks trust and trigger NOT verified in this round -> UNVERIFIABLE",
    },
    "kimi": {
        "config_path": "~/.kimi-code/config.toml", "format": "toml-hooks-4-fields",
        "input_fields": ["hook_event_name", "session_id", "session_title", "client_type", "cwd", "agent_id", "turn_id", "step", "response_text", "transcript_path", "stop_hook_active"],
        "output_schema": "exit 0 = allow (stdout optional JSON hookSpecificOutput: permissionDecision/permissionDecisionReason/additionalContext); exit 2 = block (reason on stderr); other non-zero / timeout / crash = allow (fail-open). Stop block continues turn on a new continuation turn (block ignored when stop_hook_active=true to prevent loops)",
        "block_exit_code": 2, "error_semantics": "fail-open (error/timeout/crash always allows operation)",
        "timeout_seconds": 10, "timeout_min": 1, "timeout_max": 600, "session_end_timeout_max": 30, "session_end_blocking": False,
        "blocking_events": ["PreToolUse", "Stop", "UserPromptSubmit"],
        "approval_required": "user-level ~/.kimi-code/config.toml (or local plugins); [watch] enabled=false or KIMI_CODE_WATCH=false requires /reload for running sessions",
        "execution_location": "machine running Kimi Code (remote-environment sessions run hooks on Kimi local machine, NOT target host)",
        "verified_live_status": "Not live-verified in this round; protocol shape unit-tested against official docs -> UNVERIFIABLE for live runtime",
    },
    "qwen": {
        "config_path": "~/.qwen/settings.json", "format": "qwen-json-command-args",
        "input_fields": ["hook_event_name", "session_id", "cwd", "tool_name", "tool_input", "reason", "stop_hook_active"],
        "output_schema": "exit 0 + stdout JSON controls behavior (decision:'block'/'deny' or hookSpecificOutput.permissionDecision:'deny' on blockable events; continue:false ends turn without blocking; additionalContext via hookSpecificOutput). exit 2 = blocking error (stderr to model). exit other = failure (default continue; onFailure:'block' only on PreToolUse, PostToolUse, PostToolBatch, UserPromptSubmit, UserPromptExpansion, PreCompact, PermissionRequest, TodoCreated)",
        "block_exit_code": 2, "error_semantics": "default fail-open (continue) unless onFailure='block' on its 8 supported synchronous command/http events (NOT Stop, NOT SessionEnd)",
        "timeout_seconds": 20, "session_end_timeout_max": 30, "session_end_blocking": False,
        "blocking_events": ["PreToolUse", "PermissionRequest", "UserPromptSubmit", "Stop"],
        "approval_required": "disableAllHooks=true disables all; enabled:false or hooks.disabled (name/hookKey) disables entry; workspace hooks need exact approval (~/.qwen/hookApprovals.json) or folder trust; user-level settings load without workspace approval unless disableAllHooks set",
        "execution_location": "local host machine",
        "verified_live_status": "Not live-verified in this round -> UNVERIFIABLE",
    },
}


class QuotaExceededError(ValueError):
    """Raised when write_temp_file refuses a write that would exceed the namespace quota."""


class TransactionIdentityError(RuntimeError):
    """Raised when a protected directory/root identity changed between registration and apply."""


# ---------------------------------------------------------------------------
# Basic helpers, native paths, Windows no-follow handle identity
# ---------------------------------------------------------------------------

def _now() -> float:
    return time.time()


def _canon_json(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha8(s: str) -> str:
    return hashlib.sha256(str(s).encode("utf-8")).hexdigest()[:8]


def _safe_slug(s: str, maxlen: int = 32) -> str:
    raw = str(s or "")
    s2 = re.sub(r"[^A-Za-z0-9_.-]+", "-", raw).strip("-.")
    if not s2:
        s2 = "task-" + _sha8(raw)
    if len(s2) > maxlen:
        s2 = s2[:max(4, maxlen - 9)].rstrip("-.") + "-" + _sha8(raw)[:8]
    return s2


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
    return bool(attrs & REPARSE_ATTR) or stat.S_ISLNK(st.st_mode)


# Module-level dedicated WinDLL instance and single Structure types: NEVER mutate shared
# ctypes.windll.kernel32 FuncPtr argtypes inside functions (writing shared argtypes per call with
# per-call local Structure classes causes cross-thread type mismatch under concurrent calls).
_K32_SAFE = None
_BY_HANDLE_INFO_T = None
_PROC_ENTRY32W_T = None
if os.name == "nt":
    import ctypes as _ct_w
    from ctypes import wintypes as _wt_w

    class _WinFiletimeT(_ct_w.Structure):
        _fields_ = [("dwLowDateTime", _wt_w.DWORD), ("dwHighDateTime", _wt_w.DWORD)]

    class _ByHandleInfoStruct(_ct_w.Structure):
        _fields_ = [
            ("dwFileAttributes", _wt_w.DWORD),
            ("ftCreationTime", _WinFiletimeT), ("ftLastAccessTime", _WinFiletimeT), ("ftLastWriteTime", _WinFiletimeT),
            ("dwVolumeSerialNumber", _wt_w.DWORD), ("nFileSizeHigh", _wt_w.DWORD), ("nFileSizeLow", _wt_w.DWORD),
            ("nNumberOfLinks", _wt_w.DWORD), ("nFileIndexHigh", _wt_w.DWORD), ("nFileIndexLow", _wt_w.DWORD),
        ]

    class _ProcEntry32WStruct(_ct_w.Structure):
        _fields_ = [
            ("dwSize", _wt_w.DWORD), ("cntUsage", _wt_w.DWORD),
            ("th32ProcessID", _wt_w.DWORD), ("th32DefaultHeapID", _ct_w.c_size_t),
            ("th32ModuleID", _wt_w.DWORD), ("cntThreads", _wt_w.DWORD),
            ("th32ParentProcessID", _wt_w.DWORD), ("pcPriClassBase", _wt_w.LONG),
            ("dwFlags", _wt_w.DWORD), ("szExeFile", _wt_w.WCHAR * 260),
        ]

    _BY_HANDLE_INFO_T = _ByHandleInfoStruct
    _PROC_ENTRY32W_T = _ProcEntry32WStruct
    _K32_SAFE = _ct_w.WinDLL("kernel32", use_last_error=True)
    _K32_SAFE.CreateFileW.restype = _wt_w.HANDLE
    _K32_SAFE.CreateFileW.argtypes = [_wt_w.LPCWSTR, _wt_w.DWORD, _wt_w.DWORD, _wt_w.LPVOID,
                                     _wt_w.DWORD, _wt_w.DWORD, _wt_w.HANDLE]
    _K32_SAFE.GetFileInformationByHandle.argtypes = [_wt_w.HANDLE, _ct_w.POINTER(_ByHandleInfoStruct)]
    _K32_SAFE.GetFileInformationByHandle.restype = _wt_w.BOOL
    _K32_SAFE.GetFileInformationByHandleEx.argtypes = [_wt_w.HANDLE, _ct_w.c_int, _wt_w.LPVOID, _wt_w.DWORD]
    _K32_SAFE.GetFileInformationByHandleEx.restype = _wt_w.BOOL
    _K32_SAFE.GetFinalPathNameByHandleW.argtypes = [_wt_w.HANDLE, _wt_w.LPWSTR, _wt_w.DWORD, _wt_w.DWORD]
    _K32_SAFE.GetFinalPathNameByHandleW.restype = _wt_w.DWORD
    _K32_SAFE.CloseHandle.argtypes = [_wt_w.HANDLE]
    _K32_SAFE.CloseHandle.restype = _wt_w.BOOL
    _K32_SAFE.CreateToolhelp32Snapshot.argtypes = [_wt_w.DWORD, _wt_w.DWORD]
    _K32_SAFE.CreateToolhelp32Snapshot.restype = _wt_w.HANDLE
    _K32_SAFE.Process32FirstW.argtypes = [_wt_w.HANDLE, _ct_w.POINTER(_ProcEntry32WStruct)]
    _K32_SAFE.Process32FirstW.restype = _wt_w.BOOL
    _K32_SAFE.Process32NextW.argtypes = [_wt_w.HANDLE, _ct_w.POINTER(_ProcEntry32WStruct)]
    _K32_SAFE.Process32NextW.restype = _wt_w.BOOL
    _K32_SAFE.OpenProcess.argtypes = [_wt_w.DWORD, _wt_w.BOOL, _wt_w.DWORD]
    _K32_SAFE.OpenProcess.restype = _wt_w.HANDLE
    _K32_SAFE.QueryFullProcessImageNameW.argtypes = [_wt_w.HANDLE, _wt_w.DWORD, _wt_w.LPWSTR, _ct_w.POINTER(_wt_w.DWORD)]
    _K32_SAFE.QueryFullProcessImageNameW.restype = _wt_w.BOOL


def _win_handle_identity(p: Path):
    """Open path WITHOUT following reparse points; return (volume_serial, file_id, final_path, is_reparse, is_dir)."""
    import ctypes
    from ctypes import wintypes
    k32 = _K32_SAFE
    BY_HANDLE_FILE_INFORMATION = _BY_HANDLE_INFO_T
    FILE_SHARE_READ = 0x1
    FILE_SHARE_WRITE = 0x2
    FILE_SHARE_DELETE = 0x4
    OPEN_EXISTING = 3
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    FILE_READ_ATTRIBUTES = 0x80

    flags = FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT
    h = k32.CreateFileW(native_path(p), FILE_READ_ATTRIBUTES,
                        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                        None, OPEN_EXISTING, flags, None)
    invalid = wintypes.HANDLE(-1).value
    if h in (None, invalid):
        h = k32.CreateFileW(native_path(p), 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                            None, OPEN_EXISTING, flags, None)
    if h in (None, invalid):
        raise OSError(f"无法以 no-follow 句柄打开路径：{p} (winerror={ctypes.get_last_error()})")
    try:
        info = BY_HANDLE_FILE_INFORMATION()
        if not k32.GetFileInformationByHandle(h, ctypes.byref(info)):
            raise OSError(f"GetFileInformationByHandle 失败：{p}")
        buf = ctypes.create_unicode_buffer(1024)
        n = k32.GetFinalPathNameByHandleW(h, buf, 1024, 0)
        final = buf.value if 0 < n < 1024 else os.path.abspath(str(p))
        if final.startswith("\\\\?\\UNC\\"):
            final = "\\\\" + final[8:]
        elif final.startswith("\\\\?\\"):
            final = final[4:]
        vol = int(info.dwVolumeSerialNumber)
        fid = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
        is_rep = bool(info.dwFileAttributes & REPARSE_ATTR)
        is_dir = bool(info.dwFileAttributes & 0x10)
        return vol, fid, final, is_rep, is_dir
    finally:
        k32.CloseHandle(h)


def _handle_identity(p: Path) -> dict:
    """Cross-platform no-follow identity {volume, file_id, final_path, is_reparse}."""
    if os.name == "nt":
        vol, fid, final, is_rep, _ = _win_handle_identity(p)
        return {"volume": str(vol), "file_id": str(fid), "final_path": os.path.normcase(final), "is_reparse": bool(is_rep)}
    st = os.lstat(native_path(p))
    is_rep = stat.S_ISLNK(st.st_mode)
    return {"volume": str(st.st_dev), "file_id": str(st.st_ino),
            "final_path": os.path.normcase(os.path.abspath(str(p)) if is_rep else os.path.realpath(str(p))),
            "is_reparse": bool(is_rep)}


def _identity_matches(p: Path, expected: dict) -> tuple[bool, str]:
    if not expected or not os.path.lexists(native_path(p)):
        return False, "路径不存在"
    try:
        cur = _handle_identity(p)
    except OSError as exc:
        return False, f"无法打开no-follow句柄：{exc}"
    if cur["is_reparse"]:
        return False, "对象自身为 reparse/symlink/junction"
    if str(cur["volume"]) != str(expected.get("volume")) or str(cur["file_id"]) != str(expected.get("file_id")):
        return False, "fileID/volume 与登记时不一致（目录已被替换）"
    if expected.get("final_path") and cur["final_path"] != os.path.normcase(str(expected["final_path"])):
        return False, f"final_path 改变（{cur['final_path']} != {expected.get('final_path')}）"
    return True, ""


def _long_path_name(s: str) -> str:
    """Expand 8.3 short path components WITHOUT resolving junctions/symlinks."""
    if os.name != "nt":
        return str(s)
    import ctypes
    k32 = ctypes.windll.kernel32
    buf = ctypes.create_unicode_buffer(1024)
    n = k32.GetLongPathNameW(native_path(s), buf, 1024)
    if 0 < n < 1024:
        val = buf.value
        if val.startswith("\\\\?\\"):
            val = val[4:]
        return val
    return str(s)


def _check_path_no_reparse(p: Path, must_exist: bool = False) -> Path:
    """Check EVERY component of p from anchor to leaf via no-follow identity (no realpath before check)."""
    ap = Path(os.path.abspath(str(p)))
    anchor = Path(ap.anchor)
    if str(ap.anchor).startswith("\\\\"):
        raise ValueError(f"拒绝 UNC/网络路径作为受管根：{p}")
    rel = ap.relative_to(anchor).parts
    cur = anchor
    for part in rel:
        cur = cur / part
        if os.path.lexists(native_path(cur)):
            ident = _handle_identity(cur)
            if ident["is_reparse"]:
                raise ValueError(f"路径组件包含 reparse/junction/symlink，拒绝：{cur}")
            fp = os.path.normcase(_long_path_name(ident["final_path"]))
            expected_fp = os.path.normcase(_long_path_name(os.path.abspath(str(cur))))
            if fp != expected_fp:
                raise ValueError(f"路径组件真实 final_path 与预期不符（存在别名/重定向）：{cur} -> {fp}")
        elif must_exist:
            raise ValueError(f"路径组件不存在：{cur}")
    return ap


def _ensure_dir_no_reparse(ap: Path) -> dict:
    ap = _check_path_no_reparse(ap, must_exist=False)
    missing = []
    cur = ap
    while not os.path.lexists(native_path(cur)):
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    if missing:
        _check_path_no_reparse(cur, must_exist=True)
    for target in reversed(missing):
        try:
            os.mkdir(native_path(target))
        except FileExistsError:
            pass
        ident = _handle_identity(target)
        if ident["is_reparse"]:
            raise ValueError(f"新建目录立即被替换为 reparse：{target}")
    final_ident = _handle_identity(ap)
    if final_ident["is_reparse"]:
        raise ValueError(f"目录为 reparse：{ap}")
    return {k: v for k, v in final_ident.items() if k != "is_reparse"}


def _same_identity(a: dict, b: dict) -> bool:
    return bool(a and b and str(a.get("volume")) == str(b.get("volume"))
                and str(a.get("file_id")) == str(b.get("file_id"))
                and a.get("final_path") == b.get("final_path"))


def _paths_overlap(a: Path, b: Path) -> bool:
    na = os.path.normcase(os.path.abspath(str(a)))
    nb = os.path.normcase(os.path.abspath(str(b)))
    return na == nb or na.startswith(nb + os.sep) or nb.startswith(na + os.sep)


# ---------------------------------------------------------------------------
# State dir, SQLite state DB (ACID transactions, write serialization) and HMAC key
# ---------------------------------------------------------------------------

def _config_path() -> Path:
    env = os.environ.get(CONFIG_ENV)
    if isinstance(env, str) and env.strip():
        return Path(env).expanduser()
    return Path.home() / ".erp-hygiene.json"


def _state_dir(create: bool = True) -> Path:
    env = os.environ.get(STATE_DIR_ENV)
    p = Path(env).expanduser() if isinstance(env, str) and env.strip() else (Path.home() / ".workbuddy" / "protocol-state" / "hygiene")
    if create:
        p.mkdir(parents=True, exist_ok=True)
    return p


def _mac_key() -> bytes:
    key_file = _state_dir() / "owner-mac.key"
    if key_file.is_file():
        raw = key_file.read_bytes()
        if len(raw) >= 32:
            return raw
    raw = os.urandom(32)
    _state_dir().mkdir(parents=True, exist_ok=True)
    tmp = key_file.with_name(key_file.name + f".tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    tmp.write_bytes(raw)
    try:
        os.chmod(str(tmp), 0o600)
    except OSError:
        pass
    try:
        os.replace(str(tmp), str(key_file))
    except OSError:
        if key_file.is_file() and len(key_file.read_bytes()) >= 32:
            return key_file.read_bytes()
        raise
    if key_file.is_file():
        return key_file.read_bytes()
    return raw


def _sign_payload(payload: dict) -> str:
    return hmac.new(_mac_key(), _canon_json(payload), hashlib.sha256).hexdigest()


def _db_path() -> Path:
    return _state_dir() / "hygiene_state.db"


import threading as _threading
_DB_INIT_LOCK = _threading.Lock()
_DB_INITIALIZED = set()


def _connect_db() -> sqlite3.Connection:
    db_s = str(_db_path())
    if db_s in _DB_INITIALIZED:
        conn = sqlite3.connect(db_s, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        return conn
    last_exc = None
    for attempt in range(30):
        conn = None
        try:
            conn = sqlite3.connect(db_s, timeout=30.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            _init_schema(conn)
            with _DB_INIT_LOCK:
                _DB_INITIALIZED.add(db_s)
            return conn
        except sqlite3.OperationalError as exc:
            last_exc = exc
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                time.sleep(min(0.5, 0.02 * (attempt + 1)))
                continue
            raise
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            raise
    raise sqlite3.OperationalError(f"无法初始化卫生状态数据库（重试后仍锁定）：{last_exc}")


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS namespaces (
            owner_token TEXT PRIMARY KEY,
            mac TEXT NOT NULL,
            task_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            norm_root TEXT NOT NULL,
            volume TEXT NOT NULL,
            file_id TEXT NOT NULL,
            final_path TEXT NOT NULL,
            generation TEXT NOT NULL,
            created_at REAL NOT NULL,
            quota_bytes INTEGER NOT NULL,
            kind TEXT NOT NULL DEFAULT 'session-temp'
        );
        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            host TEXT NOT NULL DEFAULT 'unknown',
            state TEXT NOT NULL,
            started_at REAL NOT NULL,
            last_heartbeat REAL NOT NULL,
            lease_expires_at REAL NOT NULL,
            lease_ttl REAL NOT NULL,
            ended_at REAL,
            workspace TEXT,
            PRIMARY KEY (session_id, task_id)
        );
        CREATE TABLE IF NOT EXISTS disposable (
            norm_path TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            task_id TEXT,
            scratch_vol TEXT NOT NULL,
            scratch_fid TEXT NOT NULL,
            scratch_fp TEXT NOT NULL,
            child_vol TEXT NOT NULL,
            child_fid TEXT NOT NULL,
            child_fp TEXT NOT NULL,
            mac TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        """
    )
    # HYG-06 lifecycle generation binding: sessions row records the exact namespace generation
    # of the active lifecycle incarnation so sweep_stale can CAS-check it before removal.
    _scols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    if "namespace_generation" not in _scols:
        conn.execute("ALTER TABLE sessions ADD COLUMN namespace_generation TEXT")


def _atomic_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_bytes(path, raw)


def _atomic_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    with open(str(tmp), "wb") as fh:
        fh.write(payload)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    # Windows CRT readers hold file handles WITHOUT FILE_SHARE_DELETE; a concurrent reader opening the
    # target file for a few microseconds can cause os.replace to raise WinError 5/32 transiently.
    # Reusing the SAME fsync'd tmp payload and retrying ONLY transient PermissionError preserves atomicity
    # and content byte-identity; persistent permission denial still raises after bounded retries.
    for _att in range(10):
        try:
            os.replace(native_path(tmp), native_path(path))
            break
        except PermissionError as _pe:
            if _att >= 9:
                raise
            time.sleep(min(0.2, 0.03 * (_att + 1)))


def _read_json(path: Path):
    try:
        with open(native_path(path), "r", encoding="utf-8-sig") as fh:
            val = json.load(fh)
        return val if isinstance(val, dict) else None
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Volumes and config (HYG-09: per-segment reparse check + pinned identity)
# ---------------------------------------------------------------------------

def list_volumes() -> list[dict]:
    vols = []
    if os.name == "nt":
        import string
        candidates = [f"{c}:/" for c in string.ascii_uppercase]
    else:
        candidates = ["/"]
    for r in candidates:
        root = Path(r)
        try:
            if not root.exists():
                continue
            u = shutil.disk_usage(str(root))
            vols.append({"drive": f"{r[0]}:\\" if os.name == "nt" else "/", "total_bytes": int(u.total),
                         "free_bytes": int(u.free), "free_gib": round(u.free / 2 ** 30, 2),
                         "used_pct": round(u.used / u.total * 100, 1)})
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
    chosen = non_sys[0] if non_sys else vols[0]
    base = Path(chosen["drive"])
    return {
        "archive_root": str(base / "ERP_Archive"),
        "temp_root": str(base / "erp-run"),
        "recommended_drive": chosen["drive"],
        "reason": "优先选非系统盘且可用空间最大的卷（无其他盘则选可用空间最大卷），避免挤占系统盘",
        "volumes": vols,
    }


def _validate_quota_bytes(quota_bytes) -> int:
    if isinstance(quota_bytes, bool) or not isinstance(quota_bytes, int):
        raise ValueError("temp_quota_bytes 必须为整数")
    if quota_bytes < MIN_QUOTA_BYTES or quota_bytes > MAX_QUOTA_BYTES:
        raise ValueError(f"temp_quota_bytes 必须在 [{MIN_QUOTA_BYTES} (1 MiB), {MAX_QUOTA_BYTES} (512 GiB)] 字节之间，实测={quota_bytes}")
    return quota_bytes


def _validate_root_dir(p_str: str, label: str) -> Path:
    if not isinstance(p_str, str) or not p_str.strip():
        raise ValueError(f"{label} 不能为空")
    raw = p_str.strip()
    if raw.startswith("\\\\") or raw.startswith("//"):
        raise ValueError(f"{label} 不支持 UNC/网络重定向路径：{p_str}")
    p = Path(raw).expanduser()
    if not p.is_absolute():
        raise ValueError(f"{label} 必须是绝对路径：{p_str}")
    ap = Path(os.path.abspath(str(p)))
    anchor = Path(ap.anchor)
    if ap == anchor or len(ap.parts) < 2:
        raise ValueError(f"{label} 不得指向盘根目录：{p_str}")
    if ap.name.lower() in FORBIDDEN_BASENAMES:
        raise ValueError(f"{label} 不得指向系统/个人关键目录：{p_str}")
    _check_path_no_reparse(ap, must_exist=False)
    return ap


def _verify_config_roots(cfg: dict, create_missing: bool = False) -> tuple[Path, Path]:
    if not cfg or not cfg.get("archive_root") or not cfg.get("temp_root"):
        raise ValueError("缺少 archive_root/temp_root 配置")
    ar = _validate_root_dir(cfg["archive_root"], "归档库根目录")
    tr = _validate_root_dir(cfg["temp_root"], "临时副本根目录")
    if _paths_overlap(ar, tr):
        raise ValueError(f"archive_root 与 temp_root 不得相同或互相包含：{ar} vs {tr}")
    if create_missing:
        ar_id = _ensure_dir_no_reparse(ar)
        tr_id = _ensure_dir_no_reparse(tr)
    else:
        ar_id = _handle_identity(ar) if ar.exists() else None
        tr_id = _handle_identity(tr) if tr.exists() else None
        if ar_id and ar_id.get("is_reparse"):
            raise ValueError("archive_root 为 reparse")
        if tr_id and tr_id.get("is_reparse"):
            raise ValueError("temp_root 为 reparse")
    for label, path, cur_id, saved_key in (("archive_root", ar, ar_id, "archive_root_id"),
                                           ("temp_root", tr, tr_id, "temp_root_id")):
        saved = cfg.get(saved_key)
        if saved and cur_id:
            cur_clean = {k: v for k, v in cur_id.items() if k != "is_reparse"}
            if not _same_identity(cur_clean, saved):
                raise ValueError(f"{label} 身份在配置保存后发生改变（fileID/volume/finalPath 不符），拒绝 apply：{path}")
    return ar, tr


def load_config() -> dict | None:
    cfg = _read_json(_config_path())
    if not cfg or not cfg.get("archive_root") or not cfg.get("temp_root"):
        return None
    out = dict(cfg)
    out.setdefault("temp_quota_bytes", DEFAULT_QUOTA_BYTES)
    out.setdefault("sweep_stale_hours", DEFAULT_STALE_HOURS)
    out.setdefault("keep_latest_releases", DEFAULT_KEEP_RELEASES)
    out.setdefault("min_free_warn_bytes", DEFAULT_MIN_FREE_WARN_BYTES)
    out.setdefault("quota_mode", "api-enforced")
    return out


def save_config(archive_root: str, temp_root: str, quota_gib: float = 2.0, sweep_stale_hours: int = DEFAULT_STALE_HOURS,
                keep_latest_releases: int = DEFAULT_KEEP_RELEASES, temp_quota_bytes: int | None = None) -> dict:
    ar = _validate_root_dir(archive_root, "归档库根目录")
    tr = _validate_root_dir(temp_root, "临时副本根目录")
    if _paths_overlap(ar, tr):
        raise ValueError("archive_root 与 temp_root 不得相同或互相包含")
    if temp_quota_bytes is not None:
        qb = _validate_quota_bytes(temp_quota_bytes)
    else:
        if isinstance(quota_gib, bool) or not isinstance(quota_gib, (int, float)) or not math.isfinite(float(quota_gib)):
            raise ValueError("quota_gib 必须为有限数值")
        qb = _validate_quota_bytes(int(round(float(quota_gib) * (1024 ** 3))))
    if isinstance(sweep_stale_hours, bool) or not isinstance(sweep_stale_hours, (int, float)) or sweep_stale_hours < 1 or sweep_stale_hours > 24 * 365:
        raise ValueError("孤儿目录清理阈值 sweep_stale_hours 须在 [1, 8760] 小时之间")
    if isinstance(keep_latest_releases, bool) or not isinstance(keep_latest_releases, int) or keep_latest_releases < 1 or keep_latest_releases > 100:
        raise ValueError("keep_latest_releases 须在 [1, 100] 之间")
    ar_id = _ensure_dir_no_reparse(ar)
    tr_id = _ensure_dir_no_reparse(tr)
    cfg = {
        "version": 2, "schema": 2, "configured": True, "archive_root": str(ar), "temp_root": str(tr),
        "archive_root_id": ar_id, "temp_root_id": tr_id,
        "temp_quota_bytes": qb,
        "quota_mode": "api-enforced",
        "quota_enforced_entry": "session_hygiene.write_temp_file / CLI write-temp (SQLite BEGIN IMMEDIATE atomic cross-process limit)",
        "quota_unintercepted_writes": "UNVERIFIABLE（宿主 shell/第三方工具直接写入不走本引擎写入口时不声称已强制拦截；PreToolUse 可拦截写工具做辅助核验但宿主 fail-open 时不作唯一安全层）",
        "sweep_stale_hours": int(sweep_stale_hours),
        "lease_ttl_seconds": max(MIN_LEASE_TTL_SECONDS, int(sweep_stale_hours) * 3600),
        "keep_latest_releases": int(keep_latest_releases),
        "min_free_warn_bytes": DEFAULT_MIN_FREE_WARN_BYTES,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _atomic_json(_config_path(), cfg)
    return cfg


def configure_interactive(archive_root=None, temp_root=None, quota_gib=None, io_in=None, io_out=None) -> dict:
    if archive_root and temp_root:
        return save_config(archive_root, temp_root, quota_gib if quota_gib is not None else 2.0)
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


# ---------------------------------------------------------------------------
# Session registry (lease / heartbeat / ended) and HMAC owner credentials
# ---------------------------------------------------------------------------

def _session_dir_name(task_id: str, session_id: str) -> str:
    """Full untruncated SHA-256 (64 hex chars) of canonical [task_id, session_id]; never truncated."""
    return hashlib.sha256(_canon_json([str(task_id), str(session_id)])).hexdigest()


def session_dir_for(task_id: str, session_id: str, cfg: dict | None = None) -> Path:
    cfg = cfg if cfg is not None else load_config()
    base = Path(cfg["temp_root"]) if cfg and cfg.get("temp_root") else (Path(tempfile.gettempdir()) / "erp-run")
    return base / _session_dir_name(task_id, session_id)


def _owner_path(d: Path) -> Path:
    return d / OWNER_FILE


def _namespace_ledger_row(token: str) -> dict | None:
    conn = _connect_db()
    try:
        row = conn.execute("SELECT * FROM namespaces WHERE owner_token=?", (str(token),)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _valid_owner(d: Path, expected_session: str | None = None) -> dict | None:
    doc = _read_json(_owner_path(d))
    if not isinstance(doc, dict):
        return None
    if doc.get("schema") != OWNER_SCHEMA or doc.get("version") != OWNER_SCHEMA:
        return None
    tok = doc.get("owner_token")
    sid = doc.get("session_id")
    tid = doc.get("task_id")
    mac = doc.get("mac")
    gen = doc.get("generation")
    if not all(isinstance(x, str) and x for x in (tok, sid, tid, mac, gen)):
        return None
    if not isinstance(mac, str) or len(mac) != 64 or len(tok) != 32:
        return None
    if expected_session is not None and sid != expected_session:
        return None
    unsigned = {k: v for k, v in doc.items() if k != "mac"}
    try:
        expected_mac = _sign_payload(unsigned)
    except OSError:
        return None
    if not hmac.compare_digest(expected_mac, mac):
        return None
    try:
        live = _handle_identity(d)
    except OSError:
        return None
    if live.get("is_reparse"):
        return None
    norm_root = os.path.normcase(os.path.abspath(str(d)))
    if doc.get("root") != norm_root:
        return None
    if str(live["volume"]) != str(doc.get("root_volume")) or str(live["file_id"]) != str(doc.get("root_file_id")):
        return None
    row = _namespace_ledger_row(tok)
    if not row:
        return None
    if (row["mac"] != mac or row["task_id"] != tid or row["session_id"] != sid
            or row["generation"] != gen or row["norm_root"] != norm_root
            or str(row["volume"]) != str(live["volume"]) or str(row["file_id"]) != str(live["file_id"])):
        return None
    return doc


def _register_lease(conn: sqlite3.Connection, session_id: str, task_id: str, host: str, workspace: str | None, lease_ttl: float, now: float) -> None:
    row = conn.execute("SELECT state, lease_ttl FROM sessions WHERE session_id=? AND task_id=?", (session_id, task_id)).fetchone()
    if row and row["state"] == "ended":
        return
    if row:
        conn.execute("UPDATE sessions SET last_heartbeat=?, lease_expires_at=?, lease_ttl=? WHERE session_id=? AND task_id=?",
                     (now, now + lease_ttl, lease_ttl, session_id, task_id))
    else:
        conn.execute(
            "INSERT INTO sessions(session_id, task_id, host, state, started_at, last_heartbeat, lease_expires_at, lease_ttl, ended_at, workspace) "
            "VALUES(?,?,?,'active',?,?,?,?,NULL,?)",
            (session_id, task_id, host or "unknown", now, now, now + lease_ttl, lease_ttl, workspace),
        )


def heartbeat(session_id: str, task_id: str | None = None, host: str = "unknown", workspace: Path | None = None) -> bool:
    now = _now()
    cfg = load_config() or {}
    ttl = float(cfg.get("lease_ttl_seconds") or max(MIN_LEASE_TTL_SECONDS, float(cfg.get("sweep_stale_hours") or DEFAULT_STALE_HOURS) * 3600))
    conn = _connect_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if task_id:
            _register_lease(conn, str(session_id), str(task_id), host, str(workspace) if workspace else None, ttl, now)
            ok = True
        else:
            rows = conn.execute("SELECT task_id, state FROM sessions WHERE session_id=?", (str(session_id),)).fetchall()
            active_rows = [r for r in rows if r["state"] != "ended"]
            for r in active_rows:
                conn.execute("UPDATE sessions SET last_heartbeat=?, lease_expires_at=?, host=? WHERE session_id=? AND task_id=?",
                             (now, now + ttl, host or "unknown", str(session_id), r["task_id"]))
            ok = bool(active_rows)
        conn.commit()
        return ok
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def end_session(session_id: str, task_id: str | None = None) -> dict:
    now = _now()
    with _lifecycle_lock():
        conn = _connect_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if task_id:
                cur = conn.execute("UPDATE sessions SET state='ended', ended_at=? WHERE session_id=? AND task_id=?",
                                   (now, str(session_id), str(task_id)))
                n = cur.rowcount
            else:
                cur = conn.execute("UPDATE sessions SET state='ended', ended_at=? WHERE session_id=? AND state!='ended'",
                                   (now, str(session_id)))
                n = cur.rowcount
            conn.commit()
            return {"session_id": session_id, "task_id": task_id, "ended_count": n, "ended_at": now}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def init_session(task_id: str, session_id: str, work: Path | None = None, cfg: dict | None = None, host: str = "unknown") -> dict:
    if not isinstance(task_id, str) or not task_id.strip() or not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("task_id 与 session_id 均须非空字符串")
    if cfg is None:
        cfg = load_config() or {}
    if cfg.get("archive_root") and cfg.get("temp_root"):
        _verify_config_roots(cfg, create_missing=True)
        troot = Path(cfg["temp_root"])
    else:
        troot = Path(cfg.get("temp_root") or (Path(tempfile.gettempdir()) / "erp-run"))
        _ensure_dir_no_reparse(troot)
    quota_bytes = _validate_quota_bytes(int(cfg.get("temp_quota_bytes") or DEFAULT_QUOTA_BYTES))
    lease_ttl = float(cfg.get("lease_ttl_seconds") or max(MIN_LEASE_TTL_SECONDS, float(cfg.get("sweep_stale_hours") or DEFAULT_STALE_HOURS) * 3600))

    d = session_dir_for(task_id, session_id, {**cfg, "temp_root": str(troot)})
    now = _now()
    norm_root = os.path.normcase(os.path.abspath(str(d)))

    revived_from_ended = False
    prev_generation = None
    with _lifecycle_lock():
        conn = _connect_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if os.path.lexists(native_path(d)):
                if _is_reparse(d):
                    raise ValueError(f"命名空间目录为 reparse，拒绝重用：{d}")
                existing = _valid_owner(d, session_id)
                if not existing or existing.get("task_id") != task_id or existing.get("session_id") != session_id:
                    raise ValueError(f"命名空间碰撞或目录非本任务持有，拒绝重用：{d} (expected task={task_id}, session={session_id})")
                token = existing["owner_token"]
                generation = existing["generation"]
                is_new = False
            else:
                os.mkdir(native_path(d))
                ident = _handle_identity(d)
                if ident["is_reparse"]:
                    raise ValueError("新建命名空间目录为 reparse")
                token = uuid.uuid4().hex
                generation = uuid.uuid4().hex[:16]
                created_at = now
                unsigned = {
                    "schema": OWNER_SCHEMA, "version": OWNER_SCHEMA, "kind": "session-temp",
                    "owner_token": token, "task_id": str(task_id), "session_id": str(session_id),
                    "generation": generation, "created_at": created_at,
                    "root": norm_root, "root_final_path": ident["final_path"],
                    "root_volume": str(ident["volume"]), "root_file_id": str(ident["file_id"]),
                    "quota_bytes": quota_bytes,
                }
                owner_doc = {**unsigned, "mac": _sign_payload(unsigned)}
                _atomic_json(_owner_path(d), owner_doc)
                if _read_json(_owner_path(d)) != owner_doc:
                    raise RuntimeError("owner marker 写后读回不一致")
                conn.execute(
                    "INSERT INTO namespaces(owner_token, mac, task_id, session_id, norm_root, volume, file_id, final_path, generation, created_at, quota_bytes, kind) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (token, owner_doc["mac"], str(task_id), str(session_id), norm_root, str(ident["volume"]),
                     str(ident["file_id"]), ident["final_path"], generation, created_at, quota_bytes, "session-temp"),
                )
                is_new = True
            # Explicit init/rebind revives a previously ended lease into a NEW active lifecycle incarnation.
            # Under the shared lifecycle fence: rotate generation (owner_doc + namespaces ledger atomically
            # in this connection before commit) and bind sessions.namespace_generation to the new generation.
            srow = conn.execute("SELECT state FROM sessions WHERE session_id=? AND task_id=?",
                                (str(session_id), str(task_id))).fetchone()
            if (not is_new) and srow and srow["state"] == "ended":
                revived_from_ended = True
                prev_generation = generation
                generation = uuid.uuid4().hex[:16]
                id_now = _handle_identity(d)
                unsigned = {
                    "schema": OWNER_SCHEMA, "version": OWNER_SCHEMA, "kind": "session-temp",
                    "owner_token": token, "task_id": str(task_id), "session_id": str(session_id),
                    "generation": generation, "created_at": existing.get("created_at", now),
                    "root": norm_root, "root_final_path": id_now["final_path"],
                    "root_volume": str(id_now["volume"]), "root_file_id": str(id_now["file_id"]),
                    "quota_bytes": int(existing.get("quota_bytes") or quota_bytes),
                }
                owner_doc = {**unsigned, "mac": _sign_payload(unsigned)}
                _atomic_json(_owner_path(d), owner_doc)
                if _read_json(_owner_path(d)) != owner_doc:
                    raise RuntimeError("续接复活 owner marker 写后读回不一致")
                # Same-connection UPDATE so pre-commit reads on this conn see consistent namespace_generation;
                # no cross-connection _valid_owner() call is made until after commit.
                conn.execute(
                    "UPDATE namespaces SET generation=?, mac=?, final_path=? WHERE owner_token=?",
                    (generation, owner_doc["mac"], id_now["final_path"], token),
                )
            conn.execute(
                "UPDATE sessions SET state='active', ended_at=NULL, last_heartbeat=?, lease_expires_at=?, lease_ttl=?, namespace_generation=? "
                "WHERE session_id=? AND task_id=? AND state='ended'",
                (now, now + lease_ttl, lease_ttl, generation, str(session_id), str(task_id)),
            )
            _register_lease(conn, str(session_id), str(task_id), host, str(work) if work else None, lease_ttl, now)
            # AFTER _register_lease (which INSERTs a brand-new row when missing) so both new and revived rows get generation
            conn.execute(
                "UPDATE sessions SET namespace_generation=? WHERE session_id=? AND task_id=?",
                (generation, str(session_id), str(task_id)),
            )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    if work is not None:
        w = Path(os.path.abspath(str(work)))
        w.mkdir(parents=True, exist_ok=True)
        _atomic_json(w / ".protocol-state" / "hygiene-session.json", {
            "schema": OWNER_SCHEMA, "task_id": str(task_id), "session_id": str(session_id),
            "temp_dir": str(d), "namespace_norm_root": norm_root,
            "work_root": os.path.normcase(os.path.abspath(str(w))), "bound_at": now,
        })
    return {
        "temp_dir": str(d), "owner_token": token, "generation": generation, "is_new": is_new,
        "archive_root": cfg.get("archive_root"), "temp_quota_bytes": quota_bytes,
        "quota_mode": "api-enforced (write_temp_file); unintercepted host writes UNVERIFIABLE",
        "revived_from_ended": bool(revived_from_ended), "previous_generation": prev_generation,
    }


# ---------------------------------------------------------------------------
# Disposable .scratch management (HYG-01 + HYG-11: no retroactive claim, pinned handles)
# ---------------------------------------------------------------------------

def _normalize_scratch_rel(rel: str) -> str:
    s = str(rel).replace("\\", "/").strip().strip("/")
    if s.startswith(".scratch/"):
        sub = s[len(".scratch/"):]
    else:
        sub = s
    if not sub or "/" in sub or sub in (".", "..") or sub.lower() in FORBIDDEN_BASENAMES:
        raise ValueError(f"只允许 .scratch 下的一级子目录名（无分隔符/非系统目录）：{rel}")
    return f".scratch/{sub}"


def create_disposable(work: Path, rel_path: str, session_id: str, task_id: str | None = None) -> dict:
    """Create a NEW disposable directory under work/.scratch with pinned handle identity."""
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("session_id 必须非空")
    work_abs = Path(os.path.abspath(str(work)))
    eff_task = str(task_id).strip() if (task_id is not None and str(task_id).strip()) else (work_abs.name or "scratch-disposable")
    key = _normalize_scratch_rel(rel_path)
    child_name = key.split("/", 1)[1]
    scratch = work_abs / ".scratch"
    _ensure_dir_no_reparse(work_abs)
    scratch_ident = _ensure_dir_no_reparse(scratch)
    child = scratch / child_name
    now = _now()

    if os.path.lexists(native_path(child)):
        if _is_reparse(child):
            raise ValueError(f"目标已存在且为 reparse：{child}")
        row = _disposable_ledger_row(os.path.normcase(os.path.abspath(str(child))))
        if row and row["session_id"] == session_id:
            meta = {
                "session_id": row["session_id"], "task_id": row["task_id"], "created_at": row["created_at"],
                "mac": row["mac"],
                "scratch_root_id": {"volume": row["scratch_vol"], "file_id": row["scratch_fid"], "final_path": row["scratch_fp"]},
                "child_id": {"volume": row["child_vol"], "file_id": row["child_fid"], "final_path": row["child_fp"]},
            }
            live_ok, _why = _verify_disposable_entry(work_abs, key, session_id, meta)
            if live_ok:
                return {"rel": key, "path": str(child), "already_owned": True}
        raise ValueError(f"拒绝登记或占用预存非空/未归属目录（本函数只创建本session全新目录）：{child}")

    os.mkdir(native_path(child))
    try:
        child_ident = _handle_identity(child)
        if child_ident["is_reparse"]:
            raise TransactionIdentityError("新建子目录为 reparse")
        mac_doc_base = _disposable_mac_payload(key, session_id, eff_task, now, scratch_ident, child_ident)
        entry_mac = _sign_payload(mac_doc_base)
        token = uuid.uuid4().hex
        unsigned_owner = {
            "schema": OWNER_SCHEMA, "version": OWNER_SCHEMA, "kind": "scratch-disposable",
            "owner_token": token, "task_id": eff_task, "session_id": str(session_id),
            "generation": uuid.uuid4().hex[:16], "created_at": now,
            "root": os.path.normcase(os.path.abspath(str(child))),
            "root_final_path": child_ident["final_path"],
            "root_volume": str(child_ident["volume"]), "root_file_id": str(child_ident["file_id"]),
            "quota_bytes": DEFAULT_QUOTA_BYTES, "disposable_mac": entry_mac,
        }
        owner_doc = {**unsigned_owner, "mac": _sign_payload(unsigned_owner)}
        _atomic_json(_owner_path(child), owner_doc)

        conn = _connect_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR REPLACE INTO disposable(norm_path, session_id, task_id, scratch_vol, scratch_fid, scratch_fp, child_vol, child_fid, child_fp, mac, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (os.path.normcase(os.path.abspath(str(child))), str(session_id), eff_task,
                 str(scratch_ident["volume"]), str(scratch_ident["file_id"]), scratch_ident["final_path"],
                 str(child_ident["volume"]), str(child_ident["file_id"]), child_ident["final_path"], entry_mac, now),
            )
            conn.execute(
                "INSERT OR REPLACE INTO namespaces(owner_token, mac, task_id, session_id, norm_root, volume, file_id, final_path, generation, created_at, quota_bytes, kind) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (token, owner_doc["mac"], eff_task, str(session_id), os.path.normcase(os.path.abspath(str(child))),
                 str(child_ident["volume"]), str(child_ident["file_id"]), child_ident["final_path"],
                 owner_doc["generation"], now, DEFAULT_QUOTA_BYTES, "scratch-disposable"),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        owned_path = work_abs / ".protocol-state" / "hygiene-owned.json"
        doc = _read_json(owned_path) or {"schema": 2, "items": {}}
        doc.setdefault("schema", 2)
        doc.setdefault("items", {})[key] = {
            "session_id": str(session_id), "task_id": eff_task, "created_at": now,
            "scratch_root_id": scratch_ident, "child_id": child_ident, "mac": entry_mac,
        }
        _atomic_json(owned_path, doc)
        return {"rel": key, "path": str(child), "already_owned": False, "mac": entry_mac}
    except Exception:
        try:
            if child.exists():
                for f in list(os.scandir(native_path(child))):
                    if f.name == OWNER_FILE:
                        os.unlink(native_path(Path(child) / OWNER_FILE))
                if not list(os.scandir(native_path(child))):
                    os.rmdir(native_path(child))
        except OSError:
            pass
        raise


def _disposable_ledger_row(norm_path: str) -> dict | None:
    conn = _connect_db()
    try:
        row = conn.execute("SELECT * FROM disposable WHERE norm_path=?", (norm_path,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _pin_id(d: dict) -> dict:
    """Canonical identity dict for HMAC payload (fixed key set regardless of source dict extras)."""
    return {
        "volume": str(d["volume"]), "file_id": str(d["file_id"]),
        "final_path": str(d["final_path"]), "is_reparse": bool(d.get("is_reparse", False)),
    }


def _disposable_mac_payload(key: str, session_id: str, task_id: str, created_at, srid: dict, cid: dict) -> dict:
    """Canonical signed payload binding rel, task/session, created_at and pinned root/child identities."""
    return {
        "schema": 2, "kind": "scratch-disposable", "session_id": str(session_id),
        "task_id": str(task_id or ""), "rel": key, "created_at": float(created_at),
        "scratch_root_id": _pin_id(srid), "child_id": _pin_id(cid),
    }


def _verify_disposable_mac(entry_mac, key: str, sid: str, tid: str, created_at, srid: dict, cid: dict) -> bool:
    if not isinstance(entry_mac, str) or len(entry_mac) != 64 or created_at is None:
        return False
    try:
        expected = _sign_payload(_disposable_mac_payload(key, sid, tid, created_at, srid, cid))
    except (OSError, KeyError, TypeError, ValueError):
        return False
    return hmac.compare_digest(expected, entry_mac)


def _verify_disposable_entry(work_abs: Path, key: str, expected_session: str | None, meta: dict) -> tuple[bool, str]:
    """Cryptographic + ledger + handle-identity verification for a disposable directory.

    Never trusts SQLite `disposable` row or hygiene-owned.json fields by themselves:
    requires valid HMAC of entry `mac`, matching `disposable` row, matching HMAC-signed
    `.erp-owner.json` (schema/HMAC + namespaces ledger) and live no-follow handle identities.
    """
    if not isinstance(meta, dict):
        return False, "元数据非对象"
    sid = meta.get("session_id")
    if not sid or (expected_session is not None and sid != expected_session):
        return False, "session_id 不匹配"
    scratch = work_abs / ".scratch"
    child = scratch / key.split("/", 1)[1]
    srid = meta.get("scratch_root_id")
    cid = meta.get("child_id")
    if not isinstance(srid, dict) or not isinstance(cid, dict):
        return False, "缺少根/子目录身份记录"
    if any(srid.get(k) is None or cid.get(k) is None for k in ("volume", "file_id", "final_path")):
        return False, "根/子目录身份字段不全"
    ok_root, why_root = _identity_matches(scratch, srid)
    if not ok_root:
        return False, f".scratch 根身份已变化或含 reparse：{why_root}"
    try:
        work_ident = _handle_identity(work_abs)
    except OSError as exc:
        return False, f"work 句柄打开失败：{exc}"
    if os.path.normcase(srid["final_path"]) != os.path.normcase(os.path.join(work_ident["final_path"], ".scratch")):
        return False, ".scratch final_path 不在当前 work 目录下（存在链接重定向）"
    ok_child, why_child = _identity_matches(child, cid)
    if not ok_child:
        return False, f"子目录身份已变化或含 reparse：{why_child}"
    if os.path.normcase(os.path.join(srid["final_path"], os.path.basename(child))) != os.path.normcase(cid["final_path"]):
        return False, "子目录 final_path 不是 .scratch 根的直接子目录"

    norm_p = os.path.normcase(os.path.abspath(str(child)))
    row = _disposable_ledger_row(norm_p)
    if not row:
        return False, "独立 SQLite disposable 台账无签发记录"
    if (str(row["session_id"]) != str(sid) or str(row["scratch_fid"]) != str(srid["file_id"])
            or str(row["scratch_vol"]) != str(srid["volume"]) or str(row["child_fid"]) != str(cid["file_id"])
            or str(row["child_vol"]) != str(cid["volume"])):
        return False, "SQLite disposable 台账身份与登记不一致"
    if str(row.get("scratch_fp") or "") != str(srid["final_path"]) or str(row.get("child_fp") or "") != str(cid["final_path"]):
        return False, "SQLite disposable 台账 final_path 与身份记录不一致"
    if row.get("mac") != meta.get("mac") or str(row.get("task_id") or "") != str(meta.get("task_id") or ""):
        return False, "登记记录与 disposable 台账的 mac/task_id 不一致"
    if meta.get("created_at") is None or float(row["created_at"]) != float(meta["created_at"]):
        return False, "登记记录与 disposable 台账的 created_at 不一致"

    # Cryptographic HMAC check on entry mac AND on .erp-owner.json (plus namespaces ledger inside _valid_owner).
    if not _verify_disposable_mac(meta.get("mac"), key, str(sid), str(row["task_id"] or ""), row["created_at"], srid, cid):
        return False, "disposable_mac HMAC 校验失败（台账或 owned 记录被篡改/伪造）"
    odoc = _valid_owner(child, str(sid))
    if not odoc or odoc.get("kind") != "scratch-disposable":
        return False, ".erp-owner.json 缺失或 schema/HMAC/台账校验未通过（kind 非 scratch-disposable）"
    if (odoc.get("disposable_mac") != meta.get("mac") or str(odoc.get("task_id") or "") != str(row["task_id"] or "")
            or str(odoc.get("root_file_id")) != str(cid["file_id"]) or str(odoc.get("root_volume")) != str(cid["volume"])
            or odoc.get("root") != norm_p):
        return False, ".erp-owner.json 绑定字段与 disposable 登记不一致"
    return True, ""


def register_disposable(work: Path, rel_paths: list[str], session_id: str) -> list[str]:
    """Register disposable dirs — ONLY ones cryptographically proven created by this session."""
    work_abs = Path(os.path.abspath(str(work)))
    if not isinstance(rel_paths, list) or not rel_paths:
        raise ValueError("rel_paths 必须为非空数组")
    scratch = work_abs / ".scratch"
    if not scratch.is_dir() or _is_reparse(scratch):
        raise ValueError(".scratch 不存在或为 reparse，拒绝登记")
    added = []
    for rel in rel_paths:
        key = _normalize_scratch_rel(rel)
        child = work_abs / key
        norm_p = os.path.normcase(os.path.abspath(str(child)))
        row = _disposable_ledger_row(norm_p)
        if not row or str(row["session_id"]) != str(session_id):
            raise ValueError(f"拒绝追认非本 session 通过 create_disposable 创建的目录（预存目录/他人 session 目录）：{rel}")
        meta_check = {
            "session_id": row["session_id"], "task_id": row["task_id"], "created_at": row["created_at"],
            "mac": row["mac"],
            "scratch_root_id": {"volume": row["scratch_vol"], "file_id": row["scratch_fid"], "final_path": row["scratch_fp"]},
            "child_id": {"volume": row["child_vol"], "file_id": row["child_fid"], "final_path": row["child_fp"]},
        }
        ok, why = _verify_disposable_entry(work_abs, key, session_id, meta_check)
        if not ok:
            raise ValueError(f"目录凭证/HMAC/身份或归属校验失败（{rel}）：{why}")
        owned_path = work_abs / ".protocol-state" / "hygiene-owned.json"
        doc = _read_json(owned_path) or {"schema": 2, "items": {}}
        doc.setdefault("items", {})[key] = meta_check
        _atomic_json(owned_path, doc)
        added.append(key)
    return added


# ---------------------------------------------------------------------------
# Native deletion (never swallow errors) and real space accounting (HYG-12, HYG-19)
# ---------------------------------------------------------------------------

def _win_allocated_and_links(p: Path) -> tuple[int, int]:
    """Return (allocation_size_bytes, number_of_links) via GetFileInformationByHandleEx(FileStandardInfo)."""
    import ctypes
    from ctypes import wintypes
    k32 = _K32_SAFE
    FILE_SHARE_READ = 0x1
    FILE_SHARE_WRITE = 0x2
    FILE_SHARE_DELETE = 0x4
    OPEN_EXISTING = 3
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000

    h = k32.CreateFileW(native_path(p), 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                        None, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, None)
    invalid = wintypes.HANDLE(-1).value
    if h in (None, invalid):
        raise OSError(f"CreateFileW for allocation info failed (winerror={ctypes.get_last_error()})")
    try:
        buf = ctypes.create_string_buffer(32)
        if not k32.GetFileInformationByHandleEx(h, 1, buf, 32):
            raise OSError(f"GetFileInformationByHandleEx failed (winerror={ctypes.get_last_error()})")
        alloc, _eof, links, _del, _dir = struct.unpack_from("<QQIBB", buf.raw[:22], 0)
        return int(alloc), int(links)
    finally:
        k32.CloseHandle(h)


FILE_ATTRIBUTE_SPARSE_FILE = 0x0200
FILE_ATTRIBUTE_COMPRESSED = 0x0800


def measure_space(path: Path, seen_ids: set | None = None, file_records: list | None = None) -> dict:
    """Measure logical and allocated bytes deduplicating hardlinks by (volume, file_id).

    Sparse (0x200) and compressed (0x800) files are marked UNVERIFIABLE for allocation release
    because NTFS AllocationSize on sparse/compressed data does not equal physically reclaimed bytes.
    When `file_records` list is supplied, per-path link records (key/ab/links/path) are appended for
    every link (including deduplicated ones) so closeout can verify true physical release via
    remaining-link counting after deletion.
    """
    p = Path(path)
    if not os.path.lexists(native_path(p)):
        return {"exists": False, "logical_bytes": 0, "allocated_bytes": 0, "allocated_status": "OK",
                "files": 0, "hardlinks_deduped": 0, "unverifiable_reason": None}
    logical = 0
    allocated = 0
    files = 0
    hardlinks = 0
    alloc_ok = True
    reason = None
    seen = seen_ids if seen_ids is not None else set()
    targets = []
    if _is_reparse(p):
        st = os.lstat(native_path(p))
        return {"exists": True, "logical_bytes": int(st.st_size), "allocated_bytes": None,
                "allocated_status": "UNVERIFIABLE_REPARSE", "files": 1, "hardlinks_deduped": 0,
                "unverifiable_reason": "reparse-point"}
    if os.path.isfile(native_path(p)) or not os.path.isdir(native_path(p)):
        targets = [str(p)]
    else:
        stack = [native_path(p)]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for e in it:
                        try:
                            st = e.stat(follow_symlinks=False)
                            if getattr(st, "st_file_attributes", 0) & REPARSE_ATTR or stat.S_ISLNK(st.st_mode):
                                continue
                            if e.is_dir(follow_symlinks=False):
                                stack.append(e.path)
                            else:
                                targets.append(e.path)
                        except OSError:
                            alloc_ok = False
                            reason = reason or "scan-error"
            except OSError:
                alloc_ok = False
                reason = reason or "scan-error"
    for tp in targets:
        try:
            st = os.lstat(native_path(tp))
            logical += int(st.st_size)
            files += 1
            attrs = int(getattr(st, "st_file_attributes", 0) or 0)
            if attrs & (FILE_ATTRIBUTE_SPARSE_FILE | FILE_ATTRIBUTE_COMPRESSED):
                alloc_ok = False
                reason = "sparse-or-compressed"
                if file_records is not None:
                    file_records.append({"path": os.path.normcase(os.path.abspath(str(tp))), "ab": None,
                                         "links": None, "special": "sparse-or-compressed", "key": None})
                continue
            if os.name == "nt":
                ident = _handle_identity(Path(tp))
                key = (ident["volume"], ident["file_id"])
                ab, links_n = _win_allocated_and_links(Path(tp))
            else:
                key = (int(st.st_dev), int(st.st_ino))
                blocks = getattr(st, "st_blocks", None)
                if blocks is None:
                    raise OSError("st_blocks unavailable")
                ab = int(blocks) * 512
                links_n = int(getattr(st, "st_nlink", 1) or 1)
            if file_records is not None:
                file_records.append({"path": os.path.normcase(os.path.abspath(str(tp))), "ab": int(ab),
                                     "links": int(links_n), "special": None, "key": list(key)})
            if key in seen:
                hardlinks += 1
                continue
            seen.add(key)
            allocated += int(ab)
        except OSError:
            alloc_ok = False
            reason = reason or "allocation-query-failed"
    return {
        "exists": True, "logical_bytes": logical,
        "allocated_bytes": allocated if alloc_ok else None,
        "allocated_status": "OK" if alloc_ok else "UNVERIFIABLE",
        "files": files, "hardlinks_deduped": hardlinks,
        "unverifiable_reason": (None if alloc_ok else (reason or "unverifiable")),
    }


def dir_logical_bytes(p: Path, max_files: int = 500000) -> int:
    return measure_space(p)["logical_bytes"]


def _volume_free_map(paths: list[Path]) -> dict:
    drives = set()
    for p in paths:
        ap = Path(os.path.abspath(str(p)))
        drives.add(str(ap.anchor or "/"))
    out = {}
    for d in sorted(drives):
        try:
            out[d] = int(shutil.disk_usage(d).free)
        except OSError:
            out[d] = None
    return out


def remove_tree_report(path: Path) -> dict:
    """Permanently delete file/tree natively WITHOUT swallowing failures."""
    p = Path(native_path(path))
    report = {"path": str(path), "ok": False, "files_removed": 0, "logical_bytes_removed": 0,
              "errors": [], "exists_after": None}
    if not os.path.lexists(str(p)):
        report.update(ok=True, exists_after=False)
        return report
    if _is_reparse(Path(str(path))) or not os.path.isdir(str(p)):
        try:
            st = os.lstat(str(p))
            is_rep = _is_reparse(Path(str(p)))
            sz = st.st_size
            try:
                os.unlink(str(p))
            except OSError:
                if is_rep and stat.S_ISDIR(st.st_mode):
                    os.rmdir(str(p))
                else:
                    raise
            report["files_removed"] = 1
            report["logical_bytes_removed"] = 0 if is_rep else int(sz)
        except OSError as exc:
            report["errors"].append({"path": str(p), "op": "unlink", "error": f"{type(exc).__name__}: {exc}"})
        report["exists_after"] = os.path.lexists(str(p))
        report["ok"] = (not report["errors"]) and (not report["exists_after"])
        return report

    root_str_p = str(p)
    owner_marker_norm = os.path.normcase(os.path.join(root_str_p, OWNER_FILE))
    stack = [(str(p), False)]
    while stack:
        cur, visited = stack.pop()
        if visited:
            try:
                os.rmdir(cur)
            except OSError as exc:
                if getattr(exc, "winerror", None) != 2 and getattr(exc, "errno", None) != 2:
                    report["errors"].append({"path": cur, "op": "rmdir", "error": f"{type(exc).__name__}: {exc}"})
            continue
        if cur != root_str_p:
            stack.append((cur, True))
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError as exc:
            report["errors"].append({"path": cur, "op": "scandir", "error": f"{type(exc).__name__}: {exc}"})
            continue
        for e in entries:
            if cur == root_str_p and os.path.normcase(e.path) == owner_marker_norm:
                # Defer owner credential marker to the VERY LAST payload deletion (only if zero errors)
                continue
            ep = e.path
            try:
                st = e.stat(follow_symlinks=False)
                is_rep = bool(getattr(st, "st_file_attributes", 0) & REPARSE_ATTR) or stat.S_ISLNK(st.st_mode)
                if is_rep:
                    removed_link = False
                    for op in (lambda: os.unlink(ep), lambda: os.rmdir(ep)):
                        try:
                            op()
                            removed_link = True
                            break
                        except OSError:
                            continue
                    if not removed_link:
                        report["errors"].append({"path": ep, "op": "unlink-reparse", "error": "无法移除 reparse 链接本身"})
                    continue
                if e.is_dir(follow_symlinks=False):
                    stack.append((ep, False))
                else:
                    sz = int(st.st_size)
                    try:
                        os.unlink(ep)
                    except PermissionError:
                        _unlinked = False
                        _last_pe = None
                        for _ua in range(6):
                            time.sleep(0.04 * (_ua + 1))
                            try:
                                os.unlink(ep)
                                _unlinked = True
                                break
                            except PermissionError as _pe2:
                                _last_pe = _pe2
                            except OSError:
                                break
                        if _unlinked:
                            report["files_removed"] += 1
                            report["logical_bytes_removed"] += sz
                            continue
                        try:
                            os.chmod(ep, 0o600)
                            os.unlink(ep)
                        except OSError as exc2:
                            report["errors"].append({"path": ep, "op": "unlink", "error": f"{type(exc2).__name__}: {exc2}"})
                            continue
                    except OSError as exc:
                        report["errors"].append({"path": ep, "op": "unlink", "error": f"{type(exc).__name__}: {exc}"})
                        continue
                    report["files_removed"] += 1
                    report["logical_bytes_removed"] += sz
            except OSError as exc:
                report["errors"].append({"path": ep, "op": "stat/unlink", "error": f"{type(exc).__name__}: {exc}"})
    if not report["errors"] and os.path.lexists(owner_marker_norm):
        try:
            os.unlink(owner_marker_norm)
            report["files_removed"] += 1
        except OSError as exc:
            report["errors"].append({"path": owner_marker_norm, "op": "unlink-owner-marker-last", "error": f"{type(exc).__name__}: {exc}"})
    try:
        os.rmdir(str(p))
    except OSError as exc:
        if getattr(exc, "winerror", None) != 2 and getattr(exc, "errno", None) != 2:
            report["errors"].append({"path": str(p), "op": "rmdir-root", "error": f"{type(exc).__name__}: {exc}"})
    report["exists_after"] = os.path.lexists(str(p))
    if report["exists_after"] and not any(e.get("path") == str(p) for e in report["errors"]):
        report["errors"].append({"path": str(p), "op": "verify-absent", "error": "根目录在删除流程后仍然存在"})
    report["ok"] = (not report["errors"]) and (not report["exists_after"])
    return report


def remove_tree_native(path: Path) -> tuple[int, int]:
    """Native delete returning (files_removed, logical_bytes); RAISES RuntimeError on any failure/residue."""
    rep = remove_tree_report(path)
    if not rep["ok"]:
        raise RuntimeError(f"原生删除未完成（残留={rep['exists_after']}）：错误={rep['errors'][:5]}")
    return rep["files_removed"], rep["logical_bytes_removed"]


# ---------------------------------------------------------------------------
# Safe source snapshot & active-protected release archiving (HYG-03, HYG-05)
# ---------------------------------------------------------------------------

def _dir_sha_manifest(root: Path) -> dict:
    """No-follow SHA-256 manifest; refuses any reparse point anywhere inside root."""
    root_abs = Path(os.path.abspath(str(root)))
    files = {}
    stack = [root_abs]
    while stack:
        cur = stack.pop()
        try:
            entries = list(os.scandir(native_path(cur)))
        except OSError as exc:
            raise RuntimeError(f"无法扫描目录 {cur}：{exc}")
        for e in entries:
            ep = Path(e.path)
            st = e.stat(follow_symlinks=False)
            if getattr(st, "st_file_attributes", 0) & REPARSE_ATTR or stat.S_ISLNK(st.st_mode):
                raise ValueError(f"目录内含 junction/symlink/reparse 点，拒绝递归复制：{ep}")
            if e.is_dir(follow_symlinks=False):
                stack.append(ep)
            else:
                h = hashlib.sha256()
                with open(native_path(ep), "rb") as fh:
                    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                        h.update(chunk)
                files[ep.relative_to(root_abs).as_posix()] = {"sha256": h.hexdigest(), "bytes": st.st_size}
    return dict(sorted(files.items()))


def _safe_copy_tree_staging(src: Path, dst_parent: Path, dst_name: str) -> tuple[Path, dict]:
    """Pre-scan src (no-follow) BEFORE any write, copy into unique staging in dst_parent, verify SHA, atomic rename."""
    src_abs = Path(os.path.abspath(str(src)))
    _check_path_no_reparse(src_abs, must_exist=True)
    if not src_abs.is_dir():
        raise ValueError(f"源目录不存在：{src_abs}")
    src_manifest = _dir_sha_manifest(src_abs)
    dst_parent_abs = Path(os.path.abspath(str(dst_parent)))
    _ensure_dir_no_reparse(dst_parent_abs)
    final_dst = dst_parent_abs / dst_name
    if os.path.lexists(native_path(final_dst)):
        raise ValueError(f"归档目标已存在，拒绝覆盖：{final_dst}")
    staging = dst_parent_abs / f".staging-{os.getpid()}-{uuid.uuid4().hex[:10]}"
    try:
        staging.mkdir()
        for rel, meta in src_manifest.items():
            s = src_abs / rel
            d = staging / rel
            d.parent.mkdir(parents=True, exist_ok=True)
            if _is_reparse(s) or _is_reparse(s.parent):
                raise ValueError(f"复制期间源路径出现 reparse：{s}")
            with open(native_path(s), "rb") as rf, open(native_path(d), "wb") as wf:
                shutil.copyfileobj(rf, wf, length=1024 * 1024)
            if d.stat().st_size != meta["bytes"]:
                raise RuntimeError(f"复制字节数不一致：{rel}")
        staging_manifest = _dir_sha_manifest(staging)
        if staging_manifest != src_manifest:
            raise RuntimeError("staging 副本与源目录 SHA-256 清单不一致")
        os.rename(native_path(staging), native_path(final_dst))
        if _dir_sha_manifest(final_dst) != src_manifest:
            raise RuntimeError("原子提交后目标 SHA-256 清单不一致")
        return final_dst, src_manifest
    except Exception:
        if os.path.lexists(native_path(staging)):
            remove_tree_report(staging)
        if os.path.lexists(native_path(final_dst)):
            remove_tree_report(final_dst)
        raise


def snapshot_source(src: Path, archive_root: Path, label: str) -> dict:
    src_abs = Path(os.path.abspath(str(src)))
    _check_path_no_reparse(src_abs, must_exist=True)
    if not src_abs.is_dir():
        raise ValueError(f"快照源目录不存在：{src}")
    ar = _validate_root_dir(str(archive_root), "归档库根目录")
    _ensure_dir_no_reparse(ar)
    snap_base = ar / "snapshots" / time.strftime("%Y%m%d")
    _ensure_dir_no_reparse(snap_base)
    snap_dir = snap_base / f"{_safe_slug(label, 24)}-{int(_now())}-{uuid.uuid4().hex[:6]}"
    snap_dir.mkdir()
    info = {"kind": None, "source": str(src_abs), "snapshot_dir": str(snap_dir), "files": {}}

    if (src_abs / ".git").exists():
        env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
        st = subprocess.run(["git", "-C", str(src_abs), "status", "--porcelain"], capture_output=True, text=True, timeout=30, env=env)
        (snap_dir / "UNCOMMITTED_STATUS.txt").write_text(st.stdout or "", encoding="utf-8")
        hd = subprocess.run(["git", "-C", str(src_abs), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30, env=env)
        info["git_head"] = (hd.stdout or "").strip()
        bundle = snap_dir / "source.bundle"
        b = subprocess.run(["git", "-C", str(src_abs), "bundle", "create", str(bundle), "HEAD"], capture_output=True, text=True, timeout=120, env=env)
        if b.returncode == 0 and bundle.is_file() and bundle.stat().st_size > 0:
            info["kind"] = "git-bundle"
            info["bundle_file"] = bundle.name
            info["bundle_sha256"] = hashlib.sha256(bundle.read_bytes()).hexdigest()
            info["bundle_bytes"] = bundle.stat().st_size

    if info["kind"] is None:
        manifest = _dir_sha_manifest(src_abs)
        skip_dirs = {".git", "__pycache__", ".pytest_cache", "node_modules"}
        tar_path = snap_dir / "source.tar.gz"
        count = 0
        total_b = 0
        with tarfile.open(str(tar_path), "w:gz") as tf:
            for rel in sorted(manifest.keys()):
                parts = rel.split("/")
                if parts[0] in skip_dirs or any(p == "__pycache__" for p in parts[:-1]):
                    continue
                fp = src_abs / rel
                tf.add(str(fp), arcname=rel, recursive=False)
                count += 1
                total_b += int(manifest[rel]["bytes"])
                if count <= 2000:
                    info["files"][rel] = manifest[rel]["bytes"]
        info["kind"] = "tar.gz"
        info["archive_file"] = tar_path.name
        info["archive_sha256"] = hashlib.sha256(tar_path.read_bytes()).hexdigest()
        info["archive_bytes"] = tar_path.stat().st_size
        info["file_count"] = count
        info["source_logical_bytes"] = total_b

    _atomic_json(snap_dir / "SNAPSHOT.json", info)
    return info


ACTIVE_STATES = {"active", "reviewing", "closure_reviewing", "await_user_review", "awaiting_user_review",
                 "offered", "offer_held", "building", "repairing", "diagnose", "escalate", "converging"}


_REF_NAMES = ("CURRENT.json", "QUALITY.json", "TASK_FLOW.json", "HANDOFF.md", "MANIFEST.json",
              "PENDING.md", "REPAIR_CONTRACT.md", "delivery-brief.json", "checkpoint.json")
_RELAY_OUTGOING_RELS = (".protocol-state/relay-outgoing.json", "relay-outgoing.json", ".erp-handoffs/relay-outgoing.json")


def _expand_outgoing_search_roots(work: Path | None, search_roots: list[Path]) -> list[Path]:
    """Resolve official relay outgoing pointers (including .protocol-state/relay-outgoing.json) to task bases and snapshots."""
    roots = list(search_roots)
    seen_roots = {os.path.normcase(os.path.abspath(str(r))) for r in roots}
    if work is None:
        return roots
    work_abs = Path(os.path.abspath(str(work)))
    for rel_link in _RELAY_OUTGOING_RELS:
        link = _read_json(work_abs / rel_link)
        if not isinstance(link, dict):
            continue
        # The outgoing record file itself is a reference artifact that must also be hashed for CAS.
        candidates_p = [work_abs / rel_link]
        for k in ("base", "archive"):
            if isinstance(link.get(k), str) and link[k].strip():
                p = Path(link[k])
                if p.is_absolute():
                    roots.append(p)
                    candidates_p.append(p)
        # Follow task CURRENT.json snapshot pointer explicitly so nested snapshot dirs are included.
        if isinstance(link.get("base"), str) and link["base"].strip():
            bdir = Path(link["base"])
            cur = _read_json(bdir / "CURRENT.json")
            if isinstance(cur, dict) and isinstance(cur.get("snapshot"), str) and cur["snapshot"].strip():
                snap_dir = (bdir / cur["snapshot"]).resolve() if not Path(cur["snapshot"]).is_absolute() else Path(cur["snapshot"])
                roots.append(snap_dir)
                roots.append(snap_dir / "files")
            roots.append(bdir / "files")
    # Add candidate release_dir's own directory parent records if any CURRENT.json files directly point into them
    dedup = []
    seen_n = set()
    for r in roots:
        k = os.path.normcase(os.path.abspath(str(r)))
        if k not in seen_n:
            seen_n.add(k)
            dedup.append(r)
    return dedup


def _iter_reference_files(search_roots: list[Path]) -> list[Path]:
    out = []
    seen = set()
    for root in search_roots:
        try:
            r = Path(os.path.abspath(str(root)))
            if not r.exists():
                continue
            candidates = []
            if r.is_file():
                candidates = [r]
            elif r.is_dir() and not _is_reparse(r):
                base_depth = len(r.parts)
                for dirpath, dirnames, filenames in os.walk(native_path(r), followlinks=False):
                    dp = Path(dirpath)
                    if len(dp.parts) - base_depth >= 3:
                        dirnames[:] = []
                    dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__", ".scratch", "snapshots", "files", "old-releases", "90_archive")]
                    for fn in filenames:
                        if fn in _REF_NAMES or fn.endswith("-manifest.json") or fn == "relay-outgoing.json":
                            candidates.append(dp / fn)
            for fp in candidates:
                key = os.path.normcase(os.path.abspath(str(fp)))
                if key not in seen:
                    seen.add(key)
                    out.append(fp)
        except OSError:
            continue
    return out


def _collect_reference_payload(search_roots: list[Path], extra_references: list[str] | None = None) -> tuple[list[str], dict, list[str]]:
    """Return (active_texts, file_digests_dict, normalized_referenced_path_strings)."""
    texts: list[str] = []
    digest: dict[str, str] = {}
    norm_paths: set[str] = set()
    for fp in _iter_reference_files(search_roots):
        key = os.path.normcase(os.path.abspath(str(fp)))
        try:
            if fp.stat().st_size > 8 * 1024 * 1024:
                continue
            raw_b = fp.read_bytes()
        except OSError:
            digest[key] = "UNREADABLE"
            continue
        raw = raw_b.decode("utf-8-sig", errors="replace")
        low = raw.lower()
        has_active_state = any(f'"state": "{s}"' in low or f'"state":"{s}"' in low or s in low for s in ACTIVE_STATES)
        if fp.name in _REF_NAMES or fp.name == "relay-outgoing.json" or has_active_state:
            texts.append(raw)
            digest[key] = hashlib.sha256(raw_b).hexdigest()
        # Extract absolute Windows/POSIX-looking paths from both JSON values and raw text tokens.
        strings_to_check: list[str] = []

        def _collect_str(o):
            if isinstance(o, str):
                strings_to_check.append(o)
            elif isinstance(o, dict):
                for v in o.values():
                    _collect_str(v)
            elif isinstance(o, list):
                for v in o:
                    _collect_str(v)

        try:
            _collect_str(json.loads(raw))
        except Exception:
            pass
        strings_to_check.extend(re.findall(r'[A-Za-z]:[\\/][^\s"\'<>|，。；,]+', raw))
        for s in strings_to_check:
            s_clean = s.strip().rstrip(")\\]")
            if not s_clean or len(s_clean) < 4:
                continue
            if re.match(r'^[A-Za-z]:[\\/]', s_clean) or s_clean.startswith("\\\\"):
                try:
                    np = os.path.normcase(os.path.abspath(s_clean)).replace("/", "\\")
                    norm_paths.add(np)
                    norm_paths.add(np.replace("\\", "/").lower())
                except OSError:
                    pass
    for t in (extra_references or []):
        if isinstance(t, str):
            texts.append(t)
            norm_paths.add(t.replace("/", "\\").lower())
            for m in re.findall(r'[A-Za-z]:[\\/][^\s"\'<>|，。；,]+', t):
                try:
                    np = os.path.normcase(os.path.abspath(m)).replace("/", "\\")
                    norm_paths.add(np)
                    norm_paths.add(np.replace("\\", "/").lower())
                except OSError:
                    pass
    extra_sha = hashlib.sha256(json.dumps(extra_references or [], ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    digest["__extra_sha__"] = extra_sha
    digest["__norm_paths_sha__"] = hashlib.sha256("\n".join(sorted(norm_paths)).encode("utf-8")).hexdigest()
    return texts, digest, sorted(norm_paths)


def _collect_active_release_references(search_roots: list[Path], extra_references: list[str] | None = None) -> list[str]:
    texts, _dg, _np = _collect_reference_payload(search_roots, extra_references)
    return texts


def _collect_referenced_paths(search_roots: list[Path], extra_references: list[str] | None = None) -> list[str]:
    _tx, _dg, np = _collect_reference_payload(search_roots, extra_references)
    return np


def _is_release_referenced(p: Path, active_texts: list[str], active_paths: list[str] | None = None) -> bool:
    name = p.name
    absp = os.path.normcase(os.path.abspath(str(p)))
    absfwd = absp.replace("\\", "/")
    np_bslash = absp.replace("/", "\\")
    np_fwd = absfwd.lower()
    if active_paths:
        for rp in active_paths:
            rl = str(rp).lower().replace("/", "\\")
            if rl == np_bslash.lower() or rl.startswith(np_bslash.lower() + "\\"):
                return True
    for t in active_texts:
        tl_low = t.replace("\\", "/").lower()
        if (name and (name.lower() in tl_low)) or (np_bslash.lower() in t.lower()) or (np_fwd in tl_low):
            return True
    return False


def _reference_files_digest(search_roots: list[Path], extra_references: list[str] | None = None) -> dict:
    """Hash every active-state reference file plus resolved normalized path set to detect mid-commit edits."""
    _texts, digest, _paths = _collect_reference_payload(search_roots, extra_references)
    files = {k: v for k, v in digest.items() if not k.startswith("__")}
    return {"files": files, "extra_sha": digest.get("__extra_sha__"), "paths_sha": digest.get("__norm_paths_sha__")}


class _ArchiveRotationLock:
    """Cross-process advisory lock serializing archive_old_releases commit loops on the same archive_root."""

    def __init__(self, ar: Path):
        self.ar = Path(ar)
        self.lock_file = self.ar / ".erp-archive-rotation.lock"
        self.fh = None

    def __enter__(self):
        _ensure_dir_no_reparse(self.ar)
        self.fh = open(native_path(self.lock_file), "a+b")
        if os.name == "nt":
            import msvcrt
            self.fh.seek(0, os.SEEK_END)
            if self.fh.tell() < 1:
                self.fh.write(b"0")
                self.fh.flush()
            deadline = time.monotonic() + 20.0
            while True:
                try:
                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        self.fh.close()
                        self.fh = None
                        raise RuntimeError("获取归档轮换互斥锁超时（20s），拒绝在未串行保护下轮换")
                    time.sleep(0.05)
        else:
            import fcntl
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.fh is not None:
            try:
                if os.name == "nt":
                    import msvcrt
                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self.fh.close()
            except OSError:
                pass
            self.fh = None


def archive_old_releases(release_dir: Path, archive_root: Path, keep: int = DEFAULT_KEEP_RELEASES,
                         work: Path | None = None, active_references: list[str] | None = None) -> dict:
    release_dir_abs = Path(os.path.abspath(str(release_dir)))
    _check_path_no_reparse(release_dir_abs, must_exist=True)
    ar = Path(os.path.abspath(str(archive_root)))
    if not release_dir_abs.is_dir():
        return {"archived": [], "kept": [], "protected_active": [], "state": "OK", "note": "release_dir 不存在"}
    if _paths_overlap(release_dir_abs, ar):
        raise ValueError("release_dir 与 archive_root 不得重叠")

    search_roots = [release_dir_abs.parent, release_dir_abs]
    if work is not None:
        search_roots.append(Path(work))
    search_roots = _expand_outgoing_search_roots(work, search_roots)
    active_texts, _init_dg, active_paths = _collect_reference_payload(search_roots, active_references)

    subs = []
    for p in release_dir_abs.iterdir():
        if _is_reparse(p):
            subs.append((p, False))
        elif p.is_dir():
            subs.append((p, True))
    subs.sort(key=lambda item: item[0].stat().st_mtime, reverse=True)

    keep_n = max(1, int(keep))
    protected_active = []
    eligible_old = []
    kept = []
    for p, normal in subs:
        reasons = []
        if not normal:
            reasons.append("reparse entry protected")
        if _is_release_referenced(p, active_texts, active_paths):
            reasons.append("被活动状态/任务流/官方出站CURRENT指针/交接/清单文本引用")
        if reasons:
            protected_active.append(str(p))
            kept.append(str(p))
        else:
            eligible_old.append(p)

    remaining_keep = max(0, keep_n - len(protected_active))
    for p in eligible_old[:remaining_keep]:
        kept.append(str(p))

    archived = []
    failed_archive = []
    race_deferred = []
    dest_base = ar / "old-releases"
    protected_set = set(protected_active)
    kept_set = set(kept)

    def _remove_staged_copy(dst_final):
        if dst_final is not None and os.path.lexists(native_path(dst_final)):
            cl = remove_tree_report(dst_final)
            return bool(cl.get("ok") and not cl.get("exists_after")), cl.get("errors") or []
        return True, []

    with _ArchiveRotationLock(ar):
        for p in eligible_old[remaining_keep:]:
            dst_final = None
            try:
                assert_safe_target(release_dir_abs, p)
                src_manifest = _dir_sha_manifest(p)  # pre-scan rejects junction/symlink BEFORE any archive bytes written
                pre_digest = _reference_files_digest(search_roots, active_references)
                dst_name = p.name
                if os.path.lexists(native_path(dest_base / dst_name)):
                    dst_name = f"{p.name}-arch-{int(_now())}-{uuid.uuid4().hex[:6]}"
                dst_final, manifest = _safe_copy_tree_staging(p, dest_base, dst_name)

                # CAS recheck 1: right after staging copy verification, BEFORE any source mutation
                search_roots_mid = _expand_outgoing_search_roots(work, search_roots)
                mid_texts, mid_dg, mid_paths = _collect_reference_payload(search_roots_mid, active_references)
                mid_digest = _reference_files_digest(search_roots_mid, active_references)
                if _is_release_referenced(p, mid_texts, mid_paths) or mid_digest != pre_digest:
                    removed_ok, cerr = _remove_staged_copy(dst_final)
                    dst_final = None if removed_ok else dst_final
                    kept_set.add(str(p))
                    if _is_release_referenced(p, mid_texts, mid_paths):
                        protected_set.add(str(p))
                    race_deferred.append({
                        "path": str(p), "stage": "post-staging-pre-source-cas",
                        "reason": "staging 核验后、源目录改动前二次读取活动引用：发现新增引用/状态文件变化（引用竞态），已撤销本次归档副本并保留源原路径",
                        "staged_copy_removed": removed_ok, "source_preserved": p.exists(),
                    })
                    if not removed_ok:
                        failed_archive.append({"path": str(p), "error": f"竞态中止后清理已生成归档副本不完全：{cerr[:2]}", "source_preserved": p.exists()})
                    continue
                if manifest != src_manifest or _dir_sha_manifest(p) != src_manifest:
                    removed_ok, cerr = _remove_staged_copy(dst_final)
                    failed_archive.append({"path": str(p), "error": "源目录在归档复制期间发生变化（源清单 CAS 不一致），已取消归档并保留源",
                                           "source_preserved": p.exists(), "staged_copy_removed": removed_ok})
                    kept_set.add(str(p))
                    continue

                # CAS recheck 2: immediately before native source removal
                search_roots_rm = _expand_outgoing_search_roots(work, search_roots)
                pre_rm_texts, _rm_dg, pre_rm_paths = _collect_reference_payload(search_roots_rm, active_references)
                if _is_release_referenced(p, pre_rm_texts, pre_rm_paths):
                    removed_ok, cerr = _remove_staged_copy(dst_final)
                    kept_set.add(str(p))
                    protected_set.add(str(p))
                    race_deferred.append({
                        "path": str(p), "stage": "immediate-pre-remove-recheck",
                        "reason": "源目录移除前最后一次读取活动引用命中该包：保留原路径并清理未提交归档副本",
                        "staged_copy_removed": removed_ok, "source_preserved": p.exists(),
                    })
                    continue

                rep = remove_tree_report(p)

                # Post-remove CAS verification + compensation: if a reference appeared DURING removal, restore source from verified copy
                search_roots_post = _expand_outgoing_search_roots(work, search_roots)
                post_texts, _po_dg, post_paths = _collect_reference_payload(search_roots_post, active_references)
                if _is_release_referenced(p, post_texts, post_paths):
                    restored_ok = False
                    restore_err = None
                    try:
                        if os.path.lexists(native_path(p)):
                            rp = remove_tree_report(p)
                            if not rp.get("ok"):
                                raise RuntimeError(f"补偿恢复前清理残留源目录失败：{rp.get('errors')[:2]}")
                        restored_dst, _m = _safe_copy_tree_staging(dst_final, p.parent, p.name)
                        restored_ok = (_dir_sha_manifest(restored_dst) == src_manifest)
                    except Exception as r_exc:
                        restore_err = f"{type(r_exc).__name__}: {r_exc}"
                    backup_left = None
                    if restored_ok and os.path.lexists(native_path(dst_final)):
                        _remove_staged_copy(dst_final)
                    else:
                        backup_left = str(dst_final) if dst_final and os.path.lexists(native_path(dst_final)) else None
                    kept_set.add(str(p))
                    protected_set.add(str(p))
                    race_deferred.append({
                        "path": str(p), "stage": "post-remove-compensation",
                        "reason": "删除源期间新增 ACTIVE/AWAIT_USER_REVIEW 等引用，已从预核验副本补偿恢复源目录与原路径",
                        "source_restored": restored_ok, "source_manifest_matches": restored_ok,
                        "restore_error": restore_err, "verified_backup_left_for_recovery": backup_left,
                    })
                    if not restored_ok:
                        failed_archive.append({"path": str(p), "error": f"竞态补偿恢复未完全成功：{restore_err}", "complete_verified_backup": backup_left})
                    continue

                if rep["ok"] and not rep["exists_after"] and not os.path.lexists(native_path(p)):
                    archived.append({
                        "from": str(p), "to": str(dst_final), "files": rep["files_removed"],
                        "logical_bytes": rep["logical_bytes_removed"], "verified_sha": True,
                        "manifest_files": len(manifest), "cas_recheck_passed": True,
                    })
                    kept_set.discard(str(p))
                else:
                    failed_archive.append({"path": str(p),
                                           "error": f"归档副本已校验但源目录移除未完全成功：{rep['errors'][:3]}",
                                           "source_preserved": p.exists(), "complete_verified_backup": str(dst_final)})
                    kept_set.add(str(p))
            except Exception as exc:
                leftover_note = None
                if dst_final is not None and os.path.lexists(native_path(dst_final)):
                    removed_ok, _ce = _remove_staged_copy(dst_final)
                    if not removed_ok:
                        leftover_note = str(dst_final)
                err_item = {"path": str(p), "error": f"{type(exc).__name__}: {exc}", "source_preserved": p.exists()}
                if leftover_note:
                    err_item["unremoved_staged_copy"] = leftover_note
                failed_archive.append(err_item)
                kept_set.add(str(p))

    kept = sorted(kept_set)
    protected_active = sorted(protected_set)
    archived.sort(key=lambda x: x["from"])
    race_deferred.sort(key=lambda x: x["path"])
    if archived:
        idx_path = dest_base / "INDEX.json"
        idx = _read_json(idx_path) or {"records": []}
        idx["records"].append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "archived": archived, "kept": kept,
                               "protected_active": protected_active, "race_deferred": race_deferred})
        _atomic_json(idx_path, idx)
    out = {"archived": archived, "kept": kept, "protected_active": protected_active, "race_deferred": race_deferred}
    if failed_archive:
        out["state"] = "PARTIAL"
        out["failed"] = failed_archive
    else:
        out["state"] = "OK"
    return out


def assert_safe_target(root_bound: Path, target: Path) -> Path:
    """Lexical + no-follow component containment check (NO realpath-then-compare bypass)."""
    root_abs = Path(os.path.abspath(str(root_bound)))
    tgt_abs = Path(os.path.abspath(str(target)))
    if _is_reparse(root_abs):
        raise ValueError(f"授权根为 reparse，拒绝操作：{root_abs}")
    if tgt_abs == root_abs or len(tgt_abs.parts) < 3 or tgt_abs == Path(tgt_abs.anchor):
        raise ValueError(f"拒绝删除根目录或过浅路径：{target}")
    if tgt_abs.name.lower() in FORBIDDEN_BASENAMES:
        raise ValueError(f"拒绝操作系统/个人关键目录名：{target}")
    try:
        tgt_abs.relative_to(root_abs)
    except ValueError:
        raise ValueError(f"目标不在授权根内：{target}")
    rel = tgt_abs.relative_to(root_abs)
    cur = root_abs
    for part in rel.parts[:-1]:
        cur = cur / part
        if os.path.lexists(native_path(cur)) and _is_reparse(cur):
            raise ValueError(f"目标中间组件含 reparse，拒绝穿越：{cur}")
    if os.path.lexists(native_path(tgt_abs)) and _is_reparse(tgt_abs):
        raise ValueError(f"目标自身为 reparse（不跟随，拒绝作为目录负载删除）：{tgt_abs}")
    return tgt_abs


def _clean_pycache_under(root: Path) -> tuple[int, list[dict]]:
    removed = 0
    errs = []
    if not root.is_dir() or _is_reparse(root):
        return 0, errs
    for r, dirs, _fns in os.walk(str(root), followlinks=False):
        keep = []
        for d in dirs:
            dp = Path(r) / d
            if d == "__pycache__" and not _is_reparse(dp):
                rep = remove_tree_report(dp)
                if rep["ok"]:
                    removed += 1
                else:
                    errs.extend(rep["errors"])
            else:
                keep.append(d)
        dirs[:] = keep
    return removed, errs


# ---------------------------------------------------------------------------
# closeout & sweep (HYG-06, HYG-12, HYG-19)
# ---------------------------------------------------------------------------

def closeout(work: Path, task_id: str | None = None, session_id: str | None = None,
             snapshot_source_dir: Path | None = None, release_dir: Path | None = None,
             archive_root: str | None = None, apply: bool = False) -> dict:
    work_abs = Path(os.path.abspath(str(work)))
    cfg = load_config() or {}
    sd = work_abs / ".protocol-state"
    sess_info = _read_json(sd / "hygiene-session.json") or {}
    raw_tsid = session_id or sess_info.get("session_id")
    tsid = str(raw_tsid).strip() if raw_tsid is not None and str(raw_tsid).strip() else None
    sess_task = sess_info.get("task_id") if isinstance(sess_info.get("task_id"), str) and sess_info.get("task_id").strip() else None
    sess_task = str(sess_task).strip() if sess_task else None

    owned_path = sd / "hygiene-owned.json"
    owned_doc = _read_json(owned_path) or {"schema": 2, "items": {}}

    # HYG-07: resolve a single, unambiguous effective task selection domain.
    bind_errors: list[str] = []
    explicit_task = str(task_id).strip() if task_id is not None and str(task_id).strip() else None
    eff_task = None
    if explicit_task and sess_task and explicit_task != sess_task:
        bind_errors.append(f"显式 task_id={explicit_task} 与工作区绑定任务 {sess_task} 不一致，拒绝收尾")
    if explicit_task:
        eff_task = explicit_task
    elif sess_task:
        eff_task = sess_task
    else:
        # Pure disposable-only workspace without init_session binding: only infer a task when ALL
        # disposable entries of THIS session belong to exactly ONE task; multi-task ambiguity is refused.
        same_sess_tasks = {
            str(m.get("task_id")) for _k, m in (owned_doc.get("items") or {}).items()
            if isinstance(m, dict) and (tsid is None or m.get("session_id") == tsid) and m.get("task_id")
        }
        if tsid and len(same_sess_tasks) == 1:
            eff_task = next(iter(same_sess_tasks))
        else:
            bind_errors.append("缺少唯一有效任务绑定（未传 task_id 且无单一任务的工作区/disposable 归属），拒绝收尾以防跨任务误删")

    if not tsid:
        bind_errors.append("缺少有效 session_id 绑定，拒绝收尾")
    eff_task = str(eff_task) if eff_task else None

    temp_candidates: list[Path] = []
    seen_temp = set()
    disp_candidates = []
    cand_dirs = []
    if sess_info.get("temp_dir") and sess_task and sess_task == eff_task:
        cand_dirs.append(Path(sess_info["temp_dir"]))
    if eff_task and tsid:
        cand_dirs.append(session_dir_for(eff_task, tsid, cfg))
    troot = Path(cfg["temp_root"]) if cfg.get("temp_root") else (Path(tempfile.gettempdir()) / "erp-run")
    if tsid and eff_task and troot.is_dir() and not _is_reparse(troot):
        for ch in list(troot.iterdir()):
            if ch.is_dir() and not _is_reparse(ch):
                cand_dirs.append(ch)
    if tsid and eff_task and not bind_errors:
        for d in cand_dirs:
            try:
                key = os.path.normcase(os.path.abspath(str(d)))
                if key in seen_temp:
                    continue
                owner = _valid_owner(d, tsid)
                if owner and owner.get("kind") == "session-temp" and str(owner.get("task_id")) == str(eff_task):
                    assert_safe_target(d.parent, d)
                    seen_temp.add(key)
                    temp_candidates.append(d)
            except (ValueError, OSError):
                continue

        # Recover half-deleted namespaces strictly matching BOTH session_id AND effective task_id.
        try:
            conn = _connect_db()
            rows = conn.execute("SELECT * FROM namespaces WHERE session_id=? AND task_id=? AND kind='session-temp'",
                                (str(tsid), str(eff_task))).fetchall()
            conn.close()
            for r in rows:
                cand_d = Path(r["norm_root"])
                key = os.path.normcase(os.path.abspath(str(cand_d)))
                if key in seen_temp or not os.path.lexists(native_path(cand_d)):
                    continue
                try:
                    ident = _handle_identity(cand_d)
                    if ident.get("is_reparse") or str(ident["volume"]) != str(r["volume"]) or str(ident["file_id"]) != str(r["file_id"]):
                        continue
                    assert_safe_target(cand_d.parent, cand_d)
                    seen_temp.add(key)
                    temp_candidates.append(cand_d)
                except (OSError, ValueError):
                    continue
        except sqlite3.Error:
            pass

        for rel, meta in sorted((owned_doc.get("items") or {}).items()):
            if not isinstance(meta, dict):
                continue
            if meta.get("session_id") != tsid or str(meta.get("task_id") or "") != str(eff_task):
                continue
            try:
                norm_rel = _normalize_scratch_rel(rel)
            except ValueError:
                continue
            disp_candidates.append((norm_rel, meta))

    if archive_root:
        ar = Path(os.path.abspath(str(archive_root)))
        _check_path_no_reparse(ar.parent, must_exist=True)
    else:
        ar = Path(cfg["archive_root"]) if cfg.get("archive_root") else (work_abs / "90_archive" / "snapshots")
    if cfg.get("archive_root") and cfg.get("temp_root"):
        _verify_config_roots(cfg, create_missing=apply)

    plan = {
        "work": str(work_abs), "archive_root": str(ar), "apply": bool(apply),
        "task_id": eff_task, "session_id": tsid, "selection_task_id": eff_task,
        "temp_dirs_to_delete": [str(p) for p in temp_candidates],
        "disposable_scratch_dirs_to_delete": [rel for rel, _ in disp_candidates],
        "kept_releases": max(1, int(cfg.get("keep_latest_releases") or DEFAULT_KEEP_RELEASES)),
    }
    if bind_errors:
        plan.update({"state": "FAILED", "exit_code": 1, "state_reason": "task-binding-refused",
                     "errors": bind_errors, "removed_items": [], "removed_count": 0,
                     "note": "任务/会话绑定缺失或不一致，已拒绝收尾且未删除任何目录"})
        return plan
    if not apply:
        return plan

    root_id_errors = []
    try:
        if cfg.get("archive_root") and cfg.get("temp_root"):
            _verify_config_roots(cfg, create_missing=True)
    except Exception as exc:
        root_id_errors.append(str(exc))
    try:
        _ensure_dir_no_reparse(ar)
    except Exception as exc:
        root_id_errors.append(f"归档根创建/身份核验失败：{exc}")

    tracked_volumes = _volume_free_map([work_abs, troot, ar] + temp_candidates + [work_abs / r for r, _ in disp_candidates])
    snapshots = []
    snapshot_errors = []
    if snapshot_source_dir is not None and not root_id_errors:
        try:
            snapshots.append(snapshot_source(Path(snapshot_source_dir), ar, eff_task or "source"))
        except Exception as exc:
            snapshot_errors.append(f"{type(exc).__name__}: {exc}")

    rel_report = None
    release_errors = []
    if release_dir is not None and not root_id_errors:
        try:
            rel_report = archive_old_releases(Path(release_dir), ar, int(cfg.get("keep_latest_releases") or DEFAULT_KEEP_RELEASES),
                                              work=work_abs)
            if rel_report.get("state") == "PARTIAL":
                release_errors.extend(f.get("error", "") for f in rel_report.get("failed", []))
        except Exception as exc:
            release_errors.append(f"{type(exc).__name__}: {exc}")

    removed = []
    failed_items = []
    allocated_before_total = 0
    allocated_all_verified = True
    logical_before_total = 0
    shared_alloc_seen = set()  # receipt-level (volume, file_id) hardlink dedup set shared across ALL dirs
    hardlinks_deduped_total = 0
    file_records: list = []

    # Pre-measure ALL planned targets before any deletion so cross-directory hardlinks are counted on the same snapshot.
    pre_space_by_key: dict[str, dict] = {}
    for d in temp_candidates:
        sb = measure_space(d, seen_ids=shared_alloc_seen, file_records=file_records)
        pre_space_by_key[os.path.normcase(os.path.abspath(str(d)))] = sb
        hardlinks_deduped_total += int(sb.get("hardlinks_deduped") or 0)
        logical_before_total += sb["logical_bytes"]
        if sb["allocated_status"] != "OK" or sb["allocated_bytes"] is None:
            allocated_all_verified = False
        else:
            allocated_before_total += sb["allocated_bytes"]
    disp_pre: list[tuple[str, dict, Path, dict, bool]] = []
    for rel, meta in disp_candidates:
        child = work_abs / ".scratch" / rel.split("/", 1)[1]
        ok_ver, why_ver = _verify_disposable_entry(work_abs, rel, tsid, meta)
        if not os.path.lexists(native_path(child)):
            disp_pre.append((rel, meta, child, {}, ok_ver))
            continue
        if not ok_ver:
            disp_pre.append((rel, meta, child, {}, False))
            continue
        sb = measure_space(child, seen_ids=shared_alloc_seen, file_records=file_records)
        pre_space_by_key[os.path.normcase(os.path.abspath(str(child)))] = sb
        disp_pre.append((rel, meta, child, sb, True))

    removed_norm_roots = []
    for d in temp_candidates:
        space_before = pre_space_by_key.get(os.path.normcase(os.path.abspath(str(d)))) or measure_space(d)
        try:
            assert_safe_target(d.parent, d)
            rep = remove_tree_report(d)
        except Exception as exc:
            rep = {"ok": False, "exists_after": d.exists(), "errors": [{"path": str(d), "error": f"{type(exc).__name__}: {exc}"}]}
        if rep["ok"] and not rep["exists_after"] and not os.path.lexists(native_path(d)):
            removed.append({"path": str(d), "kind": "session-temp", "files": rep["files_removed"],
                            "logical_bytes": space_before["logical_bytes"],
                            "allocated_bytes": space_before["allocated_bytes"] if space_before["allocated_status"] == "OK" else None})
            removed_norm_roots.append(os.path.normcase(os.path.abspath(str(d))))
        else:
            failed_items.append({"path": str(d), "kind": "session-temp", "exists_after": bool(rep["exists_after"]),
                                 "errors": rep["errors"]})

    if removed_norm_roots:
        try:
            conn = _connect_db()
            conn.executemany("DELETE FROM namespaces WHERE norm_root=?", [(r,) for r in removed_norm_roots])
            conn.commit()
            conn.close()
        except sqlite3.Error:
            pass

    pruned_keys = set()
    for rel, meta, child, space_before, ok_ver in disp_pre:
        if not os.path.lexists(native_path(child)):
            if ok_ver:
                pruned_keys.add(rel)
            continue
        if not ok_ver or not space_before:
            ok_v2, why_v2 = _verify_disposable_entry(work_abs, rel, tsid, meta)
            failed_items.append({"path": str(child), "kind": "scratch-disposable", "exists_after": True,
                                 "errors": [{"path": str(child), "op": "identity-verify", "error": why_v2 if not ok_v2 else "pre-measure skipped"}]})
            continue
        hardlinks_deduped_total += int(space_before.get("hardlinks_deduped") or 0)
        logical_before_total += space_before["logical_bytes"]
        if space_before["allocated_status"] != "OK" or space_before["allocated_bytes"] is None:
            allocated_all_verified = False
        else:
            allocated_before_total += space_before["allocated_bytes"]
        try:
            assert_safe_target(work_abs / ".scratch", child)
            rep = remove_tree_report(child)
        except Exception as exc:
            rep = {"ok": False, "exists_after": child.exists(), "errors": [{"path": str(child), "error": f"{type(exc).__name__}: {exc}"}]}
        if rep["ok"] and not rep["exists_after"] and not os.path.lexists(native_path(child)):
            removed.append({"path": str(child), "kind": "scratch-disposable", "files": rep["files_removed"],
                            "logical_bytes": space_before["logical_bytes"],
                            "allocated_bytes": space_before["allocated_bytes"] if space_before["allocated_status"] == "OK" else None})
            pruned_keys.add(rel)
        else:
            failed_items.append({"path": str(child), "kind": "scratch-disposable", "exists_after": bool(rep["exists_after"]),
                                 "errors": rep["errors"]})

    # Residual audit over EVERY intended target: never allow DONE while any intended target still exists on disk.
    intended_all = [str(d) for d in temp_candidates] + [str(work_abs / ".scratch" / rel.split("/", 1)[1]) for rel, _ in disp_candidates]
    failed_paths = {f.get("path") for f in failed_items}
    for ip in intended_all:
        if os.path.lexists(native_path(ip)) and ip not in failed_paths:
            # Only flag those still owned by us (disposable candidates filtered earlier when not ok_ver already recorded;
            # temp candidates & ok_ver disposable entries are all ours by verified identity)
            for d in temp_candidates:
                if str(d) == ip:
                    failed_items.append({"path": ip, "kind": "residual-audit", "exists_after": True,
                                         "errors": [{"path": ip, "op": "residual-audit", "error": "计划删除的目标目录在收尾后仍存在"}]})
            for rel, meta in disp_candidates:
                if str(work_abs / ".scratch" / rel.split("/", 1)[1]) == ip and tsid in (None, meta.get("session_id")):
                    ok_v, _w = _verify_disposable_entry(work_abs, rel, tsid, meta)
                    if ok_v or str(work_abs / rel) == ip:
                        failed_items.append({"path": ip, "kind": "residual-audit", "exists_after": True,
                                             "errors": [{"path": ip, "op": "residual-audit", "error": "计划删除的已登记目标在收尾后仍存在"}]})

    pyc_cleaned, pyc_errors = _clean_pycache_under(work_abs)
    all_errors = root_id_errors + snapshot_errors + release_errors + list(pyc_errors)

    if owned_path.is_file():
        remaining_items = {k: v for k, v in (owned_doc.get("items") or {}).items() if k not in pruned_keys}
        try:
            _atomic_json(owned_path, {"schema": 2, "items": remaining_items})
        except Exception as exc:
            all_errors.append(f"hygiene-owned.json 台账更新失败：{exc}")

    vol_free_after_pre_receipt = _volume_free_map([work_abs, troot, ar] + temp_candidates + [work_abs / r for r, _ in disp_candidates])
    volume_deltas = {}
    for drv, fb in tracked_volumes.items():
        fa = vol_free_after_pre_receipt.get(drv)
        volume_deltas[drv] = (fa - fb) if (fb is not None and fa is not None) else None

    has_failure = bool(failed_items) or bool(all_errors)
    if has_failure:
        state_name = "PARTIAL" if removed else "FAILED"
        exit_code = 2 if state_name == "PARTIAL" else 1
    else:
        state_name = "DONE"
        exit_code = 0

    # HYG-19 physical release verification: an inode's allocation is reclaimed ONLY when its link count drops to 0.
    inode_groups: dict = {}
    has_special_unverifiable = False
    for rec in file_records:
        if rec.get("special") or rec.get("key") is None or rec.get("ab") is None:
            has_special_unverifiable = True
            continue
        k = tuple(rec["key"])
        g = inode_groups.setdefault(k, {"ab": int(rec["ab"]), "links": int(rec.get("links") or 1), "paths": set()})
        g["paths"].add(rec["path"])
    released_alloc_verified = 0
    retained_surviving_alloc = 0
    surviving_hardlinks = []
    for k, g in inode_groups.items():
        deleted_paths = {p for p in g["paths"] if not os.path.lexists(native_path(p))}
        deleted_cnt = len(deleted_paths)
        if deleted_cnt <= 0:
            continue
        remaining_links = int(g["links"]) - deleted_cnt
        if remaining_links <= 0:
            released_alloc_verified += g["ab"]
        else:
            retained_surviving_alloc += g["ab"]
            surviving_hardlinks.append({"volume": k[0], "file_id": k[1], "allocation_bytes_still_in_use": g["ab"],
                                        "links_before": g["links"], "links_deleted_in_scope": deleted_cnt,
                                        "remaining_links": remaining_links})

    alloc_status_final = "OK" if (allocated_all_verified and not has_special_unverifiable) else "UNVERIFIABLE"
    allocated_released_final = released_alloc_verified if alloc_status_final == "OK" else None

    receipt = {
        "state": state_name, "exit_code": exit_code, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "task_id": eff_task, "session_id": tsid, "selection_task_id": eff_task,
        "removed_items": removed, "removed_count": len(removed), "failed_items": failed_items,
        "errors": all_errors,
        "logical_bytes_before": logical_before_total,
        "released_logical_bytes": sum(int(r["logical_bytes"]) for r in removed),
        "space_accounting": {
            "allocated_bytes_before": allocated_before_total if alloc_status_final == "OK" else None,
            "allocated_bytes_status": alloc_status_final,
            "allocated_bytes_released_for_removed": allocated_released_final,
            "unreleased_surviving_hardlink_alloc_bytes": retained_surviving_alloc if alloc_status_final == "OK" else None,
            "surviving_hardlinks_outside_scope": surviving_hardlinks,
            "hardlink_dedup_scope": "receipt-global (volume,file_id) across all measured namespaces/directories; release credited only when OS link count reaches zero",
            "hardlinks_deduped_across_dirs": hardlinks_deduped_total,
            "volume_free_before": tracked_volumes,
            "volume_free_after_pre_receipt": vol_free_after_pre_receipt,
            "volume_free_delta_bytes": volume_deltas,
            "note": "released_logical_bytes 仅为逻辑字节口径，不等于磁盘分配释放量；分配量按 receipt 级共享 (volume,file_id) 跨目录 hardlink 去重，不可核验时标 UNVERIFIABLE",
        },
        "pycache_dirs_removed": pyc_cleaned, "snapshots": snapshots, "release_archive": rel_report,
        "note": "仅返回 DONE 当所有计划目标实测消失、无残留错误且回执原子写盘读回一致；失败项保留可重试。",
    }

    receipt_ok = False
    receipt_err = None
    rfile = None
    receipt_sha = None
    try:
        rdir = work_abs / "reports" / "hygiene"
        rdir.mkdir(parents=True, exist_ok=True)
        slug = _safe_slug(eff_task or "session", 24)
        rfile = rdir / f"closeout-{slug}-{int(_now())}-{uuid.uuid4().hex[:8]}.json"
        tmp = rfile.with_name(rfile.name + f".tmp-{os.getpid()}")
        payload = (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        with open(str(tmp), "wb") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(str(tmp), str(rfile))
        on_disk = rfile.read_bytes()
        parsed_back = json.loads(on_disk.decode("utf-8"))
        if parsed_back != receipt:
            raise RuntimeError("receipt 写后读回内容不一致")
        receipt_sha = hashlib.sha256(on_disk).hexdigest()
        receipt_ok = True
    except Exception as exc:
        receipt_err = f"{type(exc).__name__}: {exc}"

    if not receipt_ok:
        receipt["state"] = "FAILED"
        receipt["exit_code"] = 1
        receipt["receipt_persisted"] = False
        receipt["receipt_error"] = receipt_err
    else:
        receipt["receipt_persisted"] = True
        receipt["receipt_file"] = str(rfile)
        receipt["receipt_sha256"] = receipt_sha
        receipt["receipt_sha256_note"] = "sha256 of persisted receipt file bytes (computed before adding receipt_file/receipt_sha256 fields)"
    return receipt


def sweep_stale(cfg: dict | None = None, now: float | None = None, keep_session_ids: set[str] | None = None) -> dict:
    cfg = cfg if cfg is not None else (load_config() or {})
    now_arg_supplied = now is not None
    now = _now() if now is None else float(now)
    max_age = float(cfg.get("sweep_stale_hours") or DEFAULT_STALE_HOURS) * 3600
    keep_sids = {str(s) for s in (keep_session_ids or set())}

    if cfg.get("temp_root") and cfg.get("archive_root"):
        _verify_config_roots(cfg, create_missing=False)
    roots = []
    if cfg.get("temp_root"):
        roots.append(Path(cfg["temp_root"]))
    default_root = Path(tempfile.gettempdir()) / "erp-run"
    if default_root not in roots:
        roots.append(default_root)

    swept, failed_sweeps = [], []
    unowned_skipped, kept = 0, 0
    kept_details = []
    lifecycle_receipts = []
    receipt_log_path = _state_dir() / "sweep-lifecycle-receipts.jsonl"
    norm_key = lambda p: os.path.normcase(os.path.abspath(str(p)))

    def _classify_retained(row, ch, sid, tid, extra_reason=None, tag_override=None):
        nonlocal kept
        kept += 1
        if extra_reason:
            reason, tag = extra_reason, (tag_override or "lifecycle-recheck-retained")
        elif row and row["state"] == "active" and now < float(row["lease_expires_at"]):
            reason, tag = "session still active / lease valid", "active-lease"
        elif row and row["state"] == "ended":
            reason, tag = "session ended but grace period not yet elapsed -> retained", "ended-grace-pending"
        elif row and row["state"] == "active":
            reason, tag = "lease expired without trustworthy SessionEnd (lease-expired-unobservable) -> retained", "lease-expired-unobservable"
        else:
            reason, tag = "no trustworthy SessionEnd receipt or lease state unobservable -> retained", "no-trustworthy-ended"
        kept_details.append({"path": str(ch), "session_id": sid, "task_id": tid, "reason": reason,
                             "lease_status_tag": tag})

    for base in roots:
        if not base.is_dir() or _is_reparse(base):
            continue
        for ch in list(base.iterdir()):
            if not ch.is_dir() or _is_reparse(ch):
                continue
            owner = _valid_owner(ch)
            if owner is None or owner.get("kind") != "session-temp":
                unowned_skipped += 1
                continue
            sid = str(owner.get("session_id"))
            tid = str(owner.get("task_id"))
            if sid in keep_sids:
                kept += 1
                kept_details.append({"path": str(ch), "session_id": sid, "reason": "in explicit keep_session_ids"})
                continue
            conn0 = _connect_db()
            try:
                row0 = conn0.execute("SELECT state, ended_at, lease_expires_at FROM sessions WHERE session_id=? AND task_id=?",
                                     (sid, tid)).fetchone()
            finally:
                conn0.close()
            # Non-eligible candidates are retained immediately without entering the removal critical section.
            if not (row0 and row0["state"] == "ended" and row0["ended_at"] is not None
                    and (now - float(row0["ended_at"])) >= max_age):
                _classify_retained(row0, ch, sid, tid)
                continue

            # HYG-06 critical section: shared cross-process lifecycle fence shared with init_session/end_session.
            # State, ended_at CAS, namespace generation, owner HMAC ledger and directory file identity are ALL
            # re-verified INSIDE the fence right before physical removal, and removal runs under the fence.
            with _lifecycle_lock():
                owner2 = _valid_owner(ch, sid)
                if (owner2 is None or owner2.get("kind") != "session-temp"
                        or owner2.get("generation") != owner.get("generation")
                        or owner2.get("owner_token") != owner.get("owner_token")):
                    _classify_retained(row0, ch, sid, tid,
                                       extra_reason="namespace owner/generation/identity changed before commit -> retained")
                    continue
                conn = _connect_db()
                in_tx = False
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    in_tx = True
                    row = conn.execute(
                        "SELECT state, ended_at, lease_expires_at, namespace_generation FROM sessions WHERE session_id=? AND task_id=?",
                        (sid, tid)).fetchone()
                    still_ended_same_incarnation = bool(
                        row and row["state"] == "ended" and row["ended_at"] is not None
                        and float(row["ended_at"]) == float(row0["ended_at"])
                        and (now - float(row["ended_at"])) >= max_age
                        and (row["namespace_generation"] is None
                             or str(row["namespace_generation"]) == str(owner2["generation"]))
                    )
                    if not still_ended_same_incarnation:
                        conn.rollback()
                        in_tx = False
                        _classify_retained(row, ch, sid, tid,
                                           extra_reason="ended state/generation invalidated at commit time (concurrent renewal/revival) -> retained")
                        continue
                    space_before = measure_space(ch)
                    rep = remove_tree_report(ch)
                    if rep["ok"] and not rep["exists_after"]:
                        conn.execute("DELETE FROM namespaces WHERE norm_root=?", (norm_key(ch),))
                        conn.commit()
                        in_tx = False
                        life_ev = {
                            "session_id": sid, "task_id": tid,
                            "state_verified_in_commit_tx": "ended",
                            "initial_scan_ended_at": float(row0["ended_at"]),
                            "commit_rechecked_ended_at": float(row["ended_at"]),
                            "generation_verified": str(owner2["generation"]),
                            "root_volume": str(owner2.get("root_volume")),
                            "root_file_id": str(owner2.get("root_file_id")),
                            "grace_seconds_configured": max_age,
                            "ended_age_seconds_at_sweep": float(now - float(row["ended_at"])),
                            "sweep_reference_time": now,
                            "now_arg_supplied": now_arg_supplied,
                            "clock_basis": "explicit_now_parameter_or_patched_clock" if now_arg_supplied else "system_now_call",
                            "lock_protocol": "shared-lifecycle-fence(lifecycle.fence.lock)+BEGIN-IMMEDIATE-recheck",
                        }
                        swept.append({"path": str(ch), "files": rep["files_removed"],
                                      "logical_bytes": space_before["logical_bytes"],
                                      "allocated_bytes": space_before["allocated_bytes"] if space_before["allocated_status"] == "OK" else None,
                                      "lifecycle_evidence": life_ev})
                        lifecycle_receipts.append(life_ev)
                    else:
                        conn.rollback()
                        in_tx = False
                        failed_sweeps.append({"path": str(ch), "errors": rep["errors"]})
                except Exception as exc:
                    if in_tx:
                        try:
                            conn.rollback()
                        except sqlite3.Error:
                            pass
                    failed_sweeps.append({"path": str(ch), "errors": [f"{type(exc).__name__}: {exc}"]})
                finally:
                    conn.close()

    receipt_log_written = False
    if lifecycle_receipts:
        try:
            receipt_log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(str(receipt_log_path), "a", encoding="utf-8") as fh:
                for rec in lifecycle_receipts:
                    fh.write(json.dumps({"recorded_at": _now(), **rec}, ensure_ascii=False) + "\n")
            receipt_log_written = True
        except OSError:
            receipt_log_written = False

    out = {
        "state": "OK" if not failed_sweeps else "PARTIAL",
        "swept_count": len(swept), "swept": swept,
        "unowned_skipped": unowned_skipped, "kept_count": kept,
        "retained_details": kept_details, "retained_unobservable_count": sum(
            1 for r in kept_details if r.get("lease_status_tag") in ("lease-expired-unobservable", "no-trustworthy-ended")),
        "grace_seconds_configured": max_age,
        "lifecycle_lock_protocol": "shared-lifecycle-fence(lifecycle.fence.lock)+BEGIN-IMMEDIATE-recheck",
        "lifecycle_receipts_persisted": receipt_log_written,
        "lifecycle_receipt_file": str(receipt_log_path) if receipt_log_written else None,
    }
    if failed_sweeps:
        out["failed"] = failed_sweeps
    return out


# ---------------------------------------------------------------------------
# Atomic quota-enforced write API (HYG-08)
# ---------------------------------------------------------------------------

def write_temp_file(namespace_dir: Path, rel_path: str, data, expected_session: str | None = None,
                    quota_bytes: int | None = None) -> dict:
    """Atomically write a file inside a valid owned namespace with cross-process quota enforcement."""
    ns = Path(os.path.abspath(str(namespace_dir)))
    owner = _valid_owner(ns, expected_session)
    if not owner or owner.get("kind") != "session-temp":
        raise ValueError("目标不是具备有效 HMAC+台账凭证的已初始化命名空间，拒绝限额写入")
    if isinstance(data, str):
        payload = data.encode("utf-8")
    elif isinstance(data, (bytes, bytearray)):
        payload = bytes(data)
    else:
        raise ValueError("data 须为 bytes 或 str")
    limit = int(quota_bytes if quota_bytes is not None else owner.get("quota_bytes") or DEFAULT_QUOTA_BYTES)
    if limit <= 0:
        raise ValueError("限额必须为正整数")
    rel = str(rel_path).replace("\\", "/").strip()
    if not rel or rel.startswith("/") or ":" in rel or any(part in ("", ".", "..") for part in rel.split("/")) or rel == OWNER_FILE:
        raise ValueError(f"非法命名空间内相对路径：{rel_path}")
    target = ns / rel
    conn = _connect_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        owner_in = _valid_owner(ns, expected_session)
        if not owner_in:
            raise ValueError("事务内复核命名空间凭证失效")
        if limit > int(owner_in.get("quota_bytes") or DEFAULT_QUOTA_BYTES):
            raise ValueError("调用方指定 quota_bytes 不得超过命名空间初始化配额（防止自我放宽限额）")
        cur_p = ns
        for part in rel.split("/")[:-1]:
            cur_p = cur_p / part
            if os.path.lexists(native_path(cur_p)):
                if _is_reparse(cur_p):
                    raise ValueError(f"写入路径含 reparse：{cur_p}")
            else:
                os.mkdir(native_path(cur_p))
        cur_total = measure_space(ns)["logical_bytes"]
        old_size = int(os.lstat(native_path(target)).st_size) if os.path.lexists(native_path(target)) and os.path.isfile(native_path(target)) else 0
        projected = cur_total - old_size + len(payload)
        if projected > limit:
            raise QuotaExceededError(f"QUOTA_EXCEEDED: 当前命名空间逻辑字节 {cur_total}，替换后预计 {projected}，超过限额 {limit}；未写入任何字节")
        _atomic_bytes(target, payload)
        conn.commit()
        return {"ok": True, "path": str(target), "written_bytes": len(payload),
                "namespace_total_bytes": projected, "limit_bytes": limit}
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Host protocol adapter (HYG-14) and hook lifecycle (HYG-06, HYG-13, HYG-18)
# ---------------------------------------------------------------------------

def _context_output(host: str, event_name: str, msg: str) -> tuple[int, dict, str]:
    if host in ("workbuddy", "codebuddy"):
        return 0, {"continue": True, "systemMessage": msg,
                   "hookSpecificOutput": {"hookEventName": event_name, "additionalContext": msg}}, ""
    if host == "codex":
        return 0, {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": msg}}, ""
    if host == "kimi":
        if event_name in ("SessionStart", "UserPromptSubmit", "PostToolBatch"):
            return 0, {"hookSpecificOutput": {"additionalContext": msg}}, ""
        return 0, {}, ""
    if host == "qwen":
        return 0, {"continue": True, "hookSpecificOutput": {"hookEventName": event_name, "additionalContext": msg}}, ""
    return 0, {"continue": True}, ""


def build_host_response(host: str, event_name: str, action: str, message: str = "", context_msg: str | None = None) -> tuple[int, dict, str]:
    """Return (exit_code, stdout_obj, stderr_text) matching exact official host protocol."""
    host = host if host in HOST_PROFILES else "workbuddy"
    profile = HOST_PROFILES[host]
    is_observation_only = event_name not in profile["blocking_events"]

    if action in ("allow", "context") or is_observation_only or action not in ("block", "continue"):
        msg = context_msg if context_msg is not None else (message if action == "context" else None)
        if msg:
            return _context_output(host, event_name, msg)
        if host in ("workbuddy", "codebuddy", "qwen"):
            return 0, {"continue": True}, ""
        return 0, {}, ""

    if host in ("workbuddy", "codebuddy"):
        if event_name == "Stop" and action == "continue":
            return 0, {"continue": False, "reason": message, "stopReason": message}, ""
        if event_name == "PreToolUse":
            return 0, {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": message}}, ""
        return 0, {"continue": False, "reason": message, "stopReason": message}, ""
    if host == "codex":
        if event_name == "Stop":
            return 0, {"decision": "block", "reason": message}, ""
        if event_name == "PreToolUse":
            return 0, {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": message}}, ""
        return 2, {}, message
    if host == "kimi":
        return 2, {}, message
    if host == "qwen":
        return 2, {}, message
    return 0, {"continue": True}, ""


def _process_ancestor_chain(max_depth: int = 10) -> list[dict]:
    """Walk Windows Toolhelp32 parent-PID chain from this process without external dependencies."""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes
    k32 = _K32_SAFE
    PROCESSENTRY32W = _PROC_ENTRY32W_T
    TH32CS_SNAPPROCESS = 0x00000002

    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    invalid = wintypes.HANDLE(-1).value
    if snap in (None, invalid):
        return []
    pmap = {}
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if k32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                pmap[int(pe.th32ProcessID)] = (int(pe.th32ParentProcessID), str(pe.szExeFile))
                pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
                if not k32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        k32.CloseHandle(snap)

    def _image_path(pid: int) -> str:
        try:
            hp = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not hp:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(1024)
                sz = wintypes.DWORD(1024)
                if k32.QueryFullProcessImageNameW(hp, 0, buf, ctypes.byref(sz)):
                    return buf.value
            finally:
                k32.CloseHandle(hp)
        except Exception:
            pass
        return ""

    chain = []
    cur = os.getpid()
    visited = set()
    for _ in range(max_depth):
        if cur in visited or cur not in pmap or cur <= 0:
            break
        visited.add(cur)
        ppid, name = pmap[cur]
        chain.append({"pid": cur, "ppid": ppid, "name": name, "exe": _image_path(cur)})
        if ppid <= 0 or ppid == cur:
            break
        cur = ppid
    return chain


_HOST_EXE_EXACT = {
    "codex": {"codex.exe"},
    "workbuddy": {"workbuddy-app.exe", "workbuddy.exe"},
    "codebuddy": {"codebuddy.exe"},
    "kimi": {"kimi.exe", "kimi-cli.exe", "kimi-code.exe"},
    "qwen": {"qwen.exe", "qwen-cli.exe"},
}


def _config_fingerprint_for_host(host: str, cfg_dir: Path | None = None) -> tuple[str | None, str | None]:
    """Return (combined config sha256, primary config path) for a host's hook configuration sources."""
    try:
        paths = []
        if cfg_dir is not None:
            cdir = Path(cfg_dir)
            if host == "codex":
                paths = [cdir / "hooks.json", cdir / "config.toml"]
            elif host == "kimi":
                paths = [cdir / "config.toml"]
            else:
                paths = [cdir / "settings.json"]
        elif host == "codex":
            chome = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
            paths = [chome / "hooks.json", chome / "config.toml"]
        elif host == "workbuddy":
            paths = [Path.home() / ".workbuddy" / "settings.json"]
        elif host == "codebuddy":
            paths = [Path.home() / ".codebuddy" / "settings.json"]
        elif host == "qwen":
            qhome = Path(os.environ.get("QWEN_HOME") or (Path.home() / ".qwen"))
            paths = [qhome / "settings.json"]
        elif host == "kimi":
            khome = Path(os.environ.get("KIMI_CODE_HOME") or (Path.home() / ".kimi-code"))
            paths = [khome / "config.toml"]
        buf = b""
        primary = None
        for p in paths:
            if p.is_file() and not _is_reparse(p):
                b = p.read_bytes()
                if primary is None:
                    primary = str(p)
                buf += str(p.name).encode("utf-8") + b"\x00" + hashlib.sha256(b).digest() + b"\x00"
        if not buf:
            return None, None
        return hashlib.sha256(buf).hexdigest(), primary
    except OSError:
        return None, None


_NATIVE_HOOK_SHELLS = {"cmd.exe", "powershell.exe", "pwsh.exe"}


def _classify_trigger_from_chain(chain: list, host: str) -> tuple[str, dict | None, int | None]:
    """Strictly classify host_live ONLY when the host binary spawned this hook directly (0 hops) or via ONE native shell (1 hop).

    This prevents test runners (python.exe/bash.exe scripts running inside a WorkBuddy or Codex desktop session) from
    being misclassified as host_live merely because the host application sits several layers above the test runner.
    """
    expected_names = _HOST_EXE_EXACT.get(host, set())
    if not expected_names or not isinstance(chain, list) or len(chain) < 2:
        return "adapter_selftest", None, None
    nm1 = str(chain[1].get("name") or "").lower()
    # 0 hops: parent process IS the host executable itself
    if nm1 in expected_names:
        return "host_live", chain[1], 0
    # 1 hop: parent is a native command shell spawned directly by the host executable
    if nm1 in _NATIVE_HOOK_SHELLS and len(chain) >= 3:
        nm2 = str(chain[2].get("name") or "").lower()
        if nm2 in expected_names:
            return "host_live", chain[2], 1
    return "adapter_selftest", None, None


def _capture_invocation_provenance(host: str, event: dict) -> dict:
    chain = _process_ancestor_chain()
    trigger_class, matched, hops = _classify_trigger_from_chain(chain, host)
    cfg_sha, cfg_path = _config_fingerprint_for_host(host)
    script_path = Path(os.path.abspath(str(Path(__file__).resolve())))
    try:
        script_sha = hashlib.sha256(script_path.read_bytes()).hexdigest()
    except OSError:
        script_sha = None
    host_build = None
    if matched and matched.get("exe"):
        try:
            st = os.stat(matched["exe"])
            host_build = hashlib.sha256(f"{st.st_size}:{int(st.st_mtime)}:{matched['exe']}".encode("utf-8")).hexdigest()[:16]
        except OSError:
            host_build = None
    return {
        "trigger_class": trigger_class,
        "host_spawn_hop": hops,
        "host": host,
        "host_pid": matched["pid"] if matched else None,
        "host_exe": (matched.get("exe") or matched.get("name")) if matched else None,
        "host_build": host_build,
        "process_chain_names": [e["name"] for e in chain],
        "script_path": str(script_path),
        "script_sha256": script_sha,
        "config_sha256": cfg_sha,
        "config_path": cfg_path,
    }


import contextlib as _contextlib


_FLOCK_REGISTRY_LOCK = _threading.Lock()
_FLOCK_REGISTRY: dict[str, dict] = {}


def _flock_state_for(lock_path: Path) -> dict:
    key = os.path.normcase(os.path.abspath(str(lock_path)))
    with _FLOCK_REGISTRY_LOCK:
        st = _FLOCK_REGISTRY.get(key)
        if st is None:
            st = {"rlock": _threading.RLock(), "depth": 0, "fh": None}
            _FLOCK_REGISTRY[key] = st
        return st


def _os_lock_acquire(fh, lock_path: Path, timeout_s: float) -> None:
    if os.name == "nt":
        import msvcrt
        fh.seek(0, os.SEEK_END)
        if fh.tell() < 1:
            fh.write(b"0")
            fh.flush()
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"获取互斥文件锁超时：{lock_path}")
                time.sleep(0.03)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)


def _os_lock_release(fh) -> None:
    if os.name == "nt":
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@_contextlib.contextmanager
def _exclusive_file_lock(lock_path: Path, timeout_s: float = 20.0):
    """Two-level mutual exclusion: in-process per-path RLock + cross-process OS file lock.

    Why two levels: Windows LockFile / msvcrt.locking locks are owned by the PROCESS, so two
    threads in the same process opening separate handles would BOTH succeed on msvcrt.locking.
    The per-path RLock serializes threads of this process, and the depth/owner tracking makes
    re-entry by the SAME thread reuse the outer OS lock without double-locking. OS file lock
    serializes across different processes.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    st = _flock_state_for(lock_path)
    rlock = st["rlock"]
    if not rlock.acquire(timeout=timeout_s):
        raise TimeoutError(f"获取进程内锁超时：{lock_path}")
    entered_outer = False
    try:
        if st["depth"] == 0:
            fh = open(str(lock_path), "a+b")
            try:
                _os_lock_acquire(fh, lock_path, timeout_s)
            except Exception:
                fh.close()
                raise
            st["fh"] = fh
            st["depth"] = 1
            entered_outer = True
        else:
            st["depth"] += 1
        try:
            yield st["fh"]
        finally:
            st["depth"] -= 1
            if st["depth"] == 0 and st["fh"] is not None:
                fh0 = st["fh"]
                st["fh"] = None
                try:
                    _os_lock_release(fh0)
                except OSError:
                    pass
                fh0.close()
    finally:
        rlock.release()


@_contextlib.contextmanager
def _lifecycle_lock(timeout_s: float = 60.0):
    """HYG-06 shared lifecycle serialization fence (in-process RLock + cross-process file lock).

    Both explicit renewal/revival (init_session), end transitions (end_session) and stale
    removal (sweep_stale's recheck + physical removal critical section) MUST hold this exact
    same fence, so an ended lease observed during pre-scan cannot be revived into an active
    session and then deleted by an in-flight sweep. Reentrant within the same thread/process.
    """
    with _exclusive_file_lock(_state_dir() / "lifecycle.fence.lock", timeout_s=timeout_s) as fh:
        yield fh


def _journal_invocation(host: str, event: dict) -> None:
    try:
        with _exclusive_file_lock(_state_dir() / "hook-invocations.lock", timeout_s=20.0):
            sdir = _state_dir()
            inv_path = sdir / "hook-invocations.json"
            doc = _read_json(inv_path) or {"hosts": {}}
            if not isinstance(doc.get("hosts"), dict):
                doc["hosts"] = {}
            h = doc.setdefault("hosts", {}).setdefault(host, {})
            prov = _capture_invocation_provenance(host, event)
            ev_name = str(event.get("hook_event_name") or event.get("event") or "")
            now_ts = _now()
            base_rec = {
                **prov,
                "event_name": ev_name,
                "hook_event_name": ev_name,
                "session_id": str(event.get("session_id") or ""),
                "cwd": str(event.get("cwd") or ""),
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "timestamp": now_ts,
            }
            if isinstance(event.get("transcript_path"), str) and event.get("transcript_path").strip():
                base_rec["transcript_path"] = event["transcript_path"]
            if isinstance(event.get("model"), str) and event.get("model").strip():
                base_rec["model"] = event["model"]
            if isinstance(event.get("turn_id"), str) and event.get("turn_id").strip():
                base_rec["turn_id"] = event["turn_id"]

            h["invoked_count"] = int(h.get("invoked_count") or 0) + 1
            h["last_invoked_at"] = now_ts
            if prov["trigger_class"] == "host_live":
                hl = h.setdefault("host_live", {"count": 0, "by_session": {}})
                hl["count"] = int(hl.get("count") or 0) + 1
                hl["last_event"] = base_rec
                hl["last_invoked_at"] = now_ts
                cfg_key = f"{base_rec.get('config_sha256')}:{base_rec.get('script_sha256')}"
                bc = hl.setdefault("by_config", {}).setdefault(cfg_key, {"count": 0, "last_event": None, "session_ids": []})
                bc["count"] = int(bc.get("count") or 0) + 1
                bc["last_event"] = base_rec
                if base_rec["session_id"] and base_rec["session_id"] not in bc["session_ids"]:
                    bc["session_ids"] = (bc["session_ids"] + [base_rec["session_id"]])[-32:]
                re_list = hl.setdefault("recent_events", [])
                re_list.append(base_rec)
                if len(re_list) > 128:
                    hl["recent_events"] = re_list[-128:]
                sid_key = base_rec["session_id"] or "_no_session"
                bs = hl.setdefault("by_session", {}).setdefault(sid_key, {"events": []})
                bs["session_id"] = base_rec["session_id"]
                bs["first_event"] = bs.get("first_event") or base_rec
                bs["last_event"] = base_rec
                bs.setdefault("events", []).append({"event": ev_name, "at": now_ts, "timestamp": now_ts})
                if len(bs["events"]) > 64:
                    bs["events"] = bs["events"][-64:]
                h["last_event"] = base_rec
            else:
                ad = h.setdefault("adapter_selftest", {"count": 0})
                ad["count"] = int(ad.get("count") or 0) + 1
                ad["last_event"] = base_rec
                h["adapter_last_event"] = base_rec
            _atomic_json(inv_path, doc)
    except Exception:
        pass


def _append_event(state_dir: Path, rec: dict) -> None:
    log = state_dir / "hygiene-events.jsonl"
    try:
        lines = log.read_text("utf-8").splitlines()[-300:] if log.is_file() else []
    except OSError:
        lines = []
    lines.append(json.dumps(rec, ensure_ascii=False))
    try:
        tmp = log.with_suffix(".tmp")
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


def _extract_write_target_paths(tool_name: str, tool_input: dict) -> list[str]:
    out = []
    if isinstance(tool_input, dict):
        for k in ("file_path", "path", "notebook_path", "filename", "target_file"):
            if isinstance(tool_input.get(k), str) and tool_input[k].strip():
                out.append(tool_input[k].strip())
        if isinstance(tool_input.get("edits"), list):
            for e in tool_input["edits"]:
                if isinstance(e, dict) and isinstance(e.get("file_path"), str):
                    out.append(e["file_path"])
        cmd = tool_input.get("command") if isinstance(tool_input.get("command"), str) else (
            tool_input.get("cmd") if isinstance(tool_input.get("cmd"), str) else None)
        if cmd:
            for m in re.finditer(r'"([^"\r\n]+)"|\'([^\'\r\n]+)\'', cmd):
                token = m.group(1) or m.group(2)
                if re.match(r"^[A-Za-z]:[\\/]", token) or token.startswith("/"):
                    out.append(token)
    return out


def _task_id_for_work(work_dir: Path | None) -> str:
    if work_dir is not None:
        flow = _read_json(work_dir / "TASK_FLOW.json")
        if flow and isinstance(flow.get("task_id"), str) and flow["task_id"].strip():
            return flow["task_id"]
    return work_dir.name if work_dir else "chat-work"


def evaluate_pretooluse_namespace(event: dict, cfg: dict, cwd: Path, sid: str) -> tuple[str, str]:
    """Pre-write namespace & workspace identity gate for managed paths. Returns (decision, reason)."""
    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else (
        event.get("parameters") if isinstance(event.get("parameters"), dict) else {})
    tool_name = str(event.get("tool_name") or event.get("tool") or "")
    raw_paths = _extract_write_target_paths(tool_name, tool_input)
    if not raw_paths:
        return "allow", ""
    troot = Path(cfg["temp_root"]) if cfg.get("temp_root") else (Path(tempfile.gettempdir()) / "erp-run")
    troot_norm = os.path.normcase(os.path.abspath(str(troot)))
    scratch_norm = os.path.normcase(os.path.abspath(str(cwd / ".scratch")))

    managed_targets = []
    for rp in raw_paths:
        try:
            ap = os.path.normcase(os.path.abspath(rp if os.path.isabs(rp) else str(cwd / rp)))
        except (OSError, ValueError):
            continue
        in_temp = ap == troot_norm or ap.startswith(troot_norm + os.sep)
        in_scratch = ap == scratch_norm or ap.startswith(scratch_norm + os.sep)
        if in_temp or in_scratch:
            managed_targets.append(ap)

    if not managed_targets:
        return "allow", ""

    bind_info = _read_json(cwd / ".protocol-state" / "hygiene-session.json")
    if bind_info and bind_info.get("session_id") and str(bind_info["session_id"]) != sid:
        return "block", f"工作区已绑定到另一 session_id={bind_info['session_id']}，当前 session={sid} 拒绝写入受管临时路径（HYG-18 身份冲突）"

    # HYG-18 hard rule: NEVER auto-init / auto-register an unbound session on PreToolUse write.
    # Session must ALREADY be explicitly bound (init_session / `init` CLI) with a cryptographically valid namespace.
    if (not isinstance(bind_info, dict) or str(bind_info.get("session_id") or "") != str(sid)
            or not bind_info.get("temp_dir")):
        return "block", ("未注册的受管临时写入：工作区无当前 session_id 的已初始化 namespace 绑定"
                         "（.protocol-state/hygiene-session.json 缺失、伪造或未绑定本 session）；"
                         "禁止 PreToolUse 自动追认注册，请先显式执行 session_hygiene.py init 建立绑定")

    ns_dir = Path(str(bind_info["temp_dir"]))
    try:
        ns_abs = Path(os.path.abspath(str(ns_dir)))
        # Bound namespace must live under the configured temp_root (or configured default) and have valid HMAC owner.
        troot_abs = Path(os.path.abspath(str(troot)))
        if not (os.path.normcase(str(ns_abs)).startswith(os.path.normcase(str(troot_abs)) + os.sep)):
            return "block", f"绑定 temp_dir 不在受管临时根内（拒绝可疑绑定）：{ns_abs}"
        odoc = _valid_owner(ns_abs, sid)
        if not odoc or odoc.get("kind") != "session-temp":
            return "block", f"绑定命名空间缺少有效 HMAC/台账 owner 凭证或 session 不符（拒绝伪造绑定写入）：{ns_abs}"
    except Exception as exc:
        return "block", f"受管临时命名空间凭证核验失败（拒绝未认证临时写入）：{type(exc).__name__}: {exc}"

    ns_norm = os.path.normcase(os.path.abspath(str(ns_abs)))

    # HYG-18: bind FOUR dimensions simultaneously — current authoritative task, session, workspace and lease.
    bound_task = str(bind_info.get("task_id") or odoc.get("task_id") or "").strip()
    odoc_task = str(odoc.get("task_id") or "").strip()
    if not bound_task or bound_task != odoc_task:
        return "block", f"绑定任务与 owner 凭证任务不一致（bound={bound_task}, owner={odoc_task}），须显式 init 重绑"

    # Authoritative current task from TASK_FLOW.json (nearest enclosing task dir or cwd TASK_FLOW.json).
    auth_task = None
    flow_p = cwd / "TASK_FLOW.json"
    if not flow_p.is_file():
        pdir = _project_dir(cwd)
        if pdir is not None:
            flow_p = pdir / "TASK_FLOW.json"
    if flow_p.is_file() and not _is_reparse(flow_p):
        flow_doc = _read_json(flow_p)
        if isinstance(flow_doc, dict) and isinstance(flow_doc.get("task_id"), str) and flow_doc["task_id"].strip():
            auth_task = flow_doc["task_id"].strip()
    if auth_task and auth_task != bound_task:
        return "block", (f"当前正式任务已变更为 {auth_task}，而工作区绑定凭证属于旧任务 {bound_task}；"
                         f"同会话不得沿用旧任务命名空间（HYG-18），请先显式执行 session_hygiene.py init --task {auth_task} 重绑")

    # Workspace identity check: binding must belong to this workspace directory.
    bind_root = str(bind_info.get("work_root") or "")
    if bind_root:
        cwd_norm = os.path.normcase(os.path.abspath(str(cwd)))
        if os.path.normcase(bind_root) != cwd_norm:
            return "block", f"绑定工作区 {bind_root} 与当前事件工作区 {cwd_norm} 不一致，请在工作区内显式重绑"

    # Lease must be active (not ended) AND not expired in SQLite session registry for (session_id, task_id).
    # Exact-expiry boundary: now >= lease_expires_at is EXPIRED (expiry-1s allows, exact-expiry and expiry+1s block).
    try:
        conn_l = _connect_db()
        lrow = conn_l.execute("SELECT state, lease_expires_at FROM sessions WHERE session_id=? AND task_id=?",
                              (str(sid), str(bound_task))).fetchone()
        conn_l.close()
        if lrow is None or lrow["state"] != "active":
            return "block", f"当前 (session={sid}, task={bound_task}) 在 SQLite 租约表中不存在或非 active 状态，请显式 init 重绑"
        try:
            exp_l = float(lrow["lease_expires_at"])
        except (TypeError, ValueError):
            return "block", f"租约 lease_expires_at 缺失或不可解析（租约有效性无法确认，拒绝受管写入）：{lrow['lease_expires_at']!r}"
        now_l = _now()
        if now_l >= exp_l:
            return "block", (f"命名空间租约已到期（当前时钟 {now_l:.3f} >= lease_expires_at {exp_l:.3f}）："
                             f"PreToolUse 写前租约核验未通过，请先通过真实 SessionStart/UserPromptSubmit 事件续租或显式执行 session_hygiene.py init 续期")
    except sqlite3.Error as exc:
        return "block", f"无法核验 SQLite 租约状态（拒绝未确认写入）：{exc}"

    # Writes into temp_root must target ONLY the currently bound namespace of THIS (task, session).
    for mt in managed_targets:
        if mt == troot_norm or mt.startswith(troot_norm + os.sep):
            if mt == ns_norm or mt.startswith(ns_norm + os.sep):
                continue
            return "block", f"拒绝写入不在当前绑定任务命名空间内的受管临时目录（拒绝沿用同 session 旧任务/其它 namespace）：{mt}"

    try:
        content = None
        if isinstance(tool_input.get("content"), str):
            content = tool_input["content"].encode("utf-8")
        elif isinstance(tool_input.get("new_string"), str):
            content = tool_input["new_string"].encode("utf-8")
        if content is not None:
            lim = int(odoc.get("quota_bytes") or DEFAULT_QUOTA_BYTES)
            cur = measure_space(ns_abs)["logical_bytes"]
            if cur + len(content) > lim:
                return "block", f"受管临时命名空间配额不足：当前 {cur} + 预计写入 {len(content)} > 限额 {lim}"
    except Exception as exc:
        return "block", f"受管临时写入配额核验失败（拒绝未核验临时写入）：{type(exc).__name__}: {exc}"
    return "allow", ""


def process_hook_event(event: dict, host: str = "workbuddy") -> tuple[int, dict, str, str]:
    """Core hook logic returning (exit_code, stdout_obj, stderr_text, internal_status_note)."""
    host = host if host in HOST_PROFILES else "workbuddy"
    if not isinstance(event, dict):
        return build_host_response(host, "Stop", "allow") + ("invalid-event",)
    name = str(event.get("hook_event_name") or event.get("event") or "")
    if not name:
        return build_host_response(host, "Stop", "allow") + ("missing-event-name",)
    sid = str(event.get("session_id") or "default-session")
    cwd = Path(str(event.get("cwd") or os.getcwd()))
    cwd_abs = Path(os.path.abspath(str(cwd)))
    sdir = _state_dir()
    cfg = load_config() or {}

    env_kind = str(event.get("environment_kind") or event.get("env_type") or "").lower()
    is_remote_session = bool(event.get("remote") is True or event.get("is_remote") is True
                             or env_kind in ("remote", "ssh", "sandbox-remote")
                             or isinstance(event.get("environment"), dict) and event["environment"].get("type") == "remote")
    if is_remote_session and name in ("SessionEnd", "Stop", "SessionStart", "UserPromptSubmit"):
        _journal_invocation(host, event)
        ctx = None if name in ("SessionEnd", "Stop") else "远程会话：本机卫生钩子已禁用自动删除并保留目录（钩子运行在执行机而非远端目标）"
        rc, obj, err = build_host_response(host, name, "allow", context_msg=ctx)
        return rc, obj, err, "remote-preserved"

    _journal_invocation(host, event)

    if name == "SessionEnd":
        # HYG-14 hard rule: SessionEnd is advisory OBSERVE-ONLY on BOTH local and remote.
        # It records trustworthy ended lifecycle in SQLite lease registry only and NEVER deletes files.
        # Physical cleanup happens exclusively via explicit authorized closeout or sweep_stale after grace expiry.
        ended_info = {}
        bind_info_se = _read_json(cwd_abs / ".protocol-state" / "hygiene-session.json")
        se_task = None
        if isinstance(bind_info_se, dict) and str(bind_info_se.get("session_id") or "") == sid:
            se_task = str(bind_info_se.get("task_id") or "") or None
        try:
            ended_info = end_session(sid, se_task)
        except sqlite3.Error as exc:
            ended_info = {"error": f"{type(exc).__name__}: {exc}"}
        _append_event(sdir, {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"), "event": "SessionEnd", "host": host,
            "session_id": sid, "task_id": se_task, "mode": "observe-only", "cleanup_performed": False,
            "ended_recorded": bool(ended_info.get("ended_count") is not None),
        })
        rc, obj, err = build_host_response(host, name, "allow")
        return rc, obj, err, "session-end-observe-only"

    if name in ("SessionStart", "UserPromptSubmit", "SessionHeartbeat"):
        if name == "SessionStart" and cfg.get("temp_root"):
            try:
                # SessionStart registers lease AND creates the owned namespace for the host-supplied real session_id.
                # Never touches UserPromptSubmit rebinding (task change still requires explicit rebind via HYG-18).
                init_session(_task_id_for_work(cwd_abs), sid, work=cwd_abs, cfg=cfg, host=host)
            except Exception:
                pass
        try:
            heartbeat(sid, _task_id_for_work(_project_dir(cwd_abs)) if _project_dir(cwd_abs) else None,
                      host=host, workspace=cwd_abs)
        except sqlite3.Error:
            pass
        if name == "SessionHeartbeat":
            return build_host_response(host, name, "allow") + ("heartbeat",)
        stamp_path = sdir / f"sweep-stamp-{_sha8(sid)}.json"
        stamp = _read_json(stamp_path) or {}
        now = _now()
        do_sweep = (now - float(stamp.get("at") or 0)) > 3600
        swept_n = 0
        if do_sweep and cfg.get("temp_root"):
            try:
                res = sweep_stale(cfg, now=now, keep_session_ids={sid})
                swept_n = int(res.get("swept_count") or 0)
                _atomic_json(stamp_path, {"at": now, "swept": swept_n})
            except Exception:
                swept_n = 0
        warn = []
        try:
            for v in list_volumes()[:2]:
                if v["free_bytes"] < int(cfg.get("min_free_warn_bytes") or DEFAULT_MIN_FREE_WARN_BYTES):
                    warn.append(f"{v['drive']} 可用空间仅 {v['free_gib']:.1f} GiB")
        except Exception:
            pass
        ctx = None
        if do_sweep or warn:
            parts = []
            if swept_n:
                parts.append(f"已按可信 ended 记录清理 {swept_n} 个超期孤儿临时目录（无 SessionEnd 会话一律保留）")
            if warn:
                parts.append("磁盘告警：" + "、".join(warn))
            parts.append("空间卫生（Rule-52）：临时副本使用 session_hygiene.py init/write-temp 受管写入，收尾运行 closeout --apply。")
            ctx = "；".join(parts)
        rc, obj, err = build_host_response(host, name, "context" if ctx else "allow", context_msg=ctx)
        return rc, obj, err, "lifecycle-start"

    if name == "PreToolUse":
        # HYG-18: PreToolUse is a pure read-only lease/identity gate. It NEVER renews/extends lease_expires_at:
        # otherwise a rejected expired-lease write would immediately renew the lease and allow the model's retry!
        # Lease registration/renewal happens ONLY on real lifecycle events (SessionStart/UserPromptSubmit/SessionHeartbeat)
        # or explicit `session_hygiene.py init` re-registration.
        decision, reason = evaluate_pretooluse_namespace(event, cfg, cwd_abs, sid)
        if decision == "block":
            rc, obj, err = build_host_response(host, "PreToolUse", "block", message=reason)
            return rc, obj, err, "pretooluse-blocked"
        rc, obj, err = build_host_response(host, "PreToolUse", "allow")
        return rc, obj, err, "pretooluse-allow"

    if name == "Stop":
        session_tmp = []
        proj = _project_dir(cwd_abs)
        bind_st = _read_json(cwd_abs / ".protocol-state" / "hygiene-session.json") or {}
        stop_task = None
        if isinstance(bind_st, dict) and str(bind_st.get("session_id") or "") == sid and bind_st.get("task_id"):
            stop_task = str(bind_st["task_id"])
        elif proj is not None:
            tf_doc = _read_json(proj / "TASK_FLOW.json") or {}
            if isinstance(tf_doc, dict) and tf_doc.get("task_id"):
                stop_task = str(tf_doc["task_id"])
        troot = Path(cfg["temp_root"]) if cfg.get("temp_root") else (Path(tempfile.gettempdir()) / "erp-run")
        if troot.is_dir() and not _is_reparse(troot):
            for ch in list(troot.iterdir()):
                if ch.is_dir() and not _is_reparse(ch):
                    ow = _valid_owner(ch, sid)
                    if ow and (stop_task is None or str(ow.get("task_id")) == str(stop_task)):
                        session_tmp.append(ch)
        owned_pending = []
        if proj is not None:
            od = _read_json(proj / ".protocol-state" / "hygiene-owned.json") or {"items": {}}
            for rel, meta in (od.get("items") or {}).items():
                if isinstance(meta, dict) and meta.get("session_id") == sid and (stop_task is None or str(meta.get("task_id") or "") == str(stop_task)):
                    try:
                        norm_rel = _normalize_scratch_rel(rel)
                    except ValueError:
                        continue
                    ok_v, _ = _verify_disposable_entry(proj, norm_rel, sid, meta)
                    if ok_v:
                        owned_pending.append(norm_rel)

        if proj is None:
            for d in session_tmp:
                try:
                    assert_safe_target(d.parent, d)
                    remove_tree_report(d)
                except Exception:
                    pass
            rc, obj, err = build_host_response(host, "Stop", "allow")
            return rc, obj, err, "chat-stop-cleaned"

        if _has_open_pending(proj):
            rc, obj, err = build_host_response(host, "Stop", "allow")
            return rc, obj, err, "open-pending-allow"

        has_leftovers = bool(session_tmp) or bool(owned_pending)
        active_reentry = bool(event.get("stop_hook_active"))
        rem_marker = sdir / f"stop-reminded-{_sha8(sid)}.json"
        if active_reentry or rem_marker.is_file():
            res = closeout(proj, task_id=stop_task, session_id=sid, apply=True)
            try:
                if rem_marker.is_file():
                    rem_marker.unlink()
            except OSError:
                pass
            if res.get("state") != "DONE" and host in ("workbuddy", "codebuddy"):
                rc, obj, err = build_host_response(host, "Stop", "allow")
                obj["systemMessage"] = f"空间卫生收尾部分未完成（{res.get('state')}），残留目录已保留供手动重试，不无限拦截会话。"
                return rc, obj, err, "stop-closeout-partial-release"
            rc, obj, err = build_host_response(host, "Stop", "allow")
            return rc, obj, err, "stop-auto-closeout"

        if not has_leftovers and rem_marker.is_file():
            try:
                rem_marker.unlink()
            except OSError:
                pass

        if has_leftovers:
            _atomic_json(rem_marker, {"at": _now(), "session_id": sid})
            script = Path(__file__).resolve()
            msg = ("空间卫生收尾门（Rule-52）：本任务仍有一次性受管临时目录未清理。请先执行收尾快照与清理后再结束：\n"
                   f'"{sys.executable}" -B -X utf8 "{script}" closeout --work "{proj}" --apply\n'
                   "（如需归档源码快照可加 --snapshot-source <源码目录>）。若再次结束仍未运行，钩子将自动执行安全清理并放行。")
            rc, obj, err = build_host_response(host, "Stop", "continue", message=msg)
            return rc, obj, err, "stop-nudge"
        rc, obj, err = build_host_response(host, "Stop", "allow")
        return rc, obj, err, "stop-clean"


def handle_hook(event: dict, host: str = "workbuddy") -> dict:
    """Dict view of the host response (WB shape when host='workbuddy')."""
    rc, obj, err, _note = process_hook_event(event, host=host)
    if rc == 2:
        out = dict(obj) if isinstance(obj, dict) else {}
        out.setdefault("exit_code", 2)
        out.setdefault("reason", err)
        return out
    out = dict(obj) if isinstance(obj, dict) else {}
    if out == {} and host in ("workbuddy", "codebuddy"):
        return {"continue": True}
    return out


def _self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="erp-sh-selftest-") as td:
        base = Path(td)
        os.environ[CONFIG_ENV] = str(base / "cfg.json")
        os.environ[STATE_DIR_ENV] = str(base / "state")
        archive = base / "archive-drive"
        troot = base / "temp-drive"
        cfg = save_config(str(archive), str(troot), quota_gib=0.01)
        assert Path(cfg["archive_root"]) == archive
        try:
            save_config(str(archive), str(troot), quota_gib=0.000000001)
            raise AssertionError("1-byte quota must be rejected")
        except ValueError:
            pass
        r = init_session("task A", "sess-1")
        td1 = Path(r["temp_dir"])
        (td1 / "junk.txt").write_text("x" * 100, encoding="utf-8")
        assert _valid_owner(td1, "sess-1") is not None
        assert _valid_owner(td1, "sess-2") is None
        fake = Path(cfg["temp_root"]) / "fake"
        fake.mkdir()
        _atomic_json(_owner_path(fake), {"schema": 2, "version": 2, "kind": "session-temp",
                                        "owner_token": "a" * 32, "task_id": "t", "session_id": "s",
                                        "generation": "g" * 16, "created_at": _now() - 999999,
                                        "root": os.path.normcase(str(fake)), "mac": "b" * 64})
        assert _valid_owner(fake) is None
        old = Path(cfg["temp_root"]) / "old1"
        old.mkdir()
        _atomic_json(_owner_path(old), {"version": 1, "owner_token": "c" * 32, "task_id": "t", "session_id": "s",
                                       "created_at": _now() - 999999})
        assert _valid_owner(old) is None
        sw0 = sweep_stale(cfg, now=_now() + 3600 * 48, keep_session_ids=set())
        assert td1.exists(), "active session without SessionEnd must be retained"
        end_session("sess-1")
        sw = sweep_stale(cfg, now=_now() + 3600 * 48)
        assert sw["swept_count"] == 1 and not td1.exists() and fake.exists() and old.exists()

        work = base / "work"
        victim = work / ".scratch" / "older-active-task"
        victim.mkdir(parents=True)
        sentinel = victim / "user.txt"
        sentinel.write_text("precious", encoding="utf-8")
        try:
            register_disposable(work, [".scratch/older-active-task"], "sess-3")
            raise AssertionError("pre-existing scratch must be rejected")
        except ValueError:
            pass
        res_pre = closeout(work, session_id="sess-3", apply=True)
        assert res_pre["state"] == "DONE" and sentinel.read_text("utf-8") == "precious"

        d_ok = create_disposable(work, ".scratch/fresh-disp", "sess-3")
        (Path(d_ok["path"]) / "tmp.bin").write_bytes(b"q" * 100)
        register_disposable(work, [".scratch/fresh-disp"], "sess-3")
        res_ok = closeout(work, session_id="sess-3", apply=True)
        assert res_ok["state"] == "DONE" and res_ok["exit_code"] == 0 and not Path(d_ok["path"]).exists()

        r_q = init_session("qt", "sess-q")
        ns_q = Path(r_q["temp_dir"])
        marker_sz = os.lstat(native_path(ns_q / OWNER_FILE)).st_size
        test_lim = marker_sz + 100
        write_temp_file(ns_q, "a.bin", b"a" * 99, quota_bytes=test_lim)
        try:
            write_temp_file(ns_q, "b.bin", b"b" * 2, quota_bytes=test_lim)
            raise AssertionError("over-quota write must be rejected")
        except QuotaExceededError:
            pass
        assert not (ns_q / "b.bin").exists()

        assert "allocated_bytes" in measure_space(work) and "volume_free_delta_bytes" in res_ok["space_accounting"]

        crc, cobj, cerr = build_host_response("codex", "Stop", "continue", message="clean")
        assert crc == 0 and cobj.get("decision") == "block" and cobj.get("reason") == "clean"
        krc, kobj, kerr = build_host_response("kimi", "Stop", "continue", message="clean")
        assert krc == 2 and kerr == "clean"
        ksrc, ksobj, kserr = build_host_response("kimi", "SessionEnd", "block", message="clean")
        assert ksrc == 0
        print("[PASS] session_hygiene self-test: roots/HMAC-owner/session-lease/disposable/quota-space/host-protocol all passed")
        return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Rule-52 session workspace hygiene engine (hardened)")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--hook", action="store_true", help="Run as lifecycle hook reading JSON event from stdin")
    ap.add_argument("--erp-hygiene-hook", action="store_true", help="Managed hygiene hook marker (do not remove)")
    ap.add_argument("--host", default=None, help="Host profile for --hook (workbuddy, codebuddy, codex, kimi, qwen)")
    ap.add_argument("--event", default=None, help="Fallback hook_event_name when host omits it on stdin")
    sub = ap.add_subparsers(dest="cmd")

    c = sub.add_parser("configure", help="Configure archive_root and temp_root")
    c.add_argument("--archive-root")
    c.add_argument("--temp-root")
    c.add_argument("--quota-gib", type=float, default=2.0)
    c.add_argument("--sweep-stale-hours", type=int, default=DEFAULT_STALE_HOURS)

    i = sub.add_parser("init", help="Create/register session temp namespace with owner token and active lease")
    i.add_argument("--task", required=True)
    i.add_argument("--session", required=True)
    i.add_argument("--work")
    i.add_argument("--host", default="unknown")

    es = sub.add_parser("end-session", help="Record trustworthy session ended receipt")
    es.add_argument("--session", required=True)
    es.add_argument("--task")

    cd = sub.add_parser("create-disposable", help="Create a NEW session-owned .scratch disposable directory")
    cd.add_argument("--work", required=True)
    cd.add_argument("--session", required=True)
    cd.add_argument("--task")
    cd.add_argument("path")

    d = sub.add_parser("register-disposable", help="Verify/register only session-created .scratch directories")
    d.add_argument("--work", required=True)
    d.add_argument("--session", required=True)
    d.add_argument("paths", nargs="+")

    co = sub.add_parser("closeout", help="Snapshot source/archive releases/delete owned disposable temp dirs")
    co.add_argument("--work", required=True)
    co.add_argument("--task")
    co.add_argument("--session")
    co.add_argument("--snapshot-source")
    co.add_argument("--release-dir")
    co.add_argument("--archive-root")
    co.add_argument("--apply", action="store_true")

    sw = sub.add_parser("sweep-stale", help="Sweep only ended-credentialled stale namespaces")
    sw.add_argument("--keep-session", action="append", default=[])

    wt = sub.add_parser("write-temp", help="Write file into an owned namespace enforcing quota atomically")
    wt.add_argument("--dir", required=True)
    wt.add_argument("--rel", required=True)
    wt.add_argument("--session")
    wt.add_argument("--file", help="Read bytes from file instead of stdin")

    sp = sub.add_parser("space-report", help="Read-only report of volumes, temp namespaces and unowned leftovers")
    sp.add_argument("--work")

    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    if args.hook:
        try:
            raw = sys.stdin.read()
            ev = json.loads(raw) if raw.strip() else {}
        except ValueError:
            ev = {}
        if not isinstance(ev, dict):
            ev = {}
        if args.event and not ev.get("hook_event_name"):
            ev["hook_event_name"] = args.event
        host = args.host or os.environ.get("ERP_HYGIENE_HOST") or "workbuddy"
        try:
            rc, obj, err, _note = process_hook_event(ev, host=host)
        except Exception as exc:
            rc, obj, err, _note = build_host_response(host, str(ev.get("hook_event_name") or ""), "allow")
            err = ""
            try:
                _append_event(_state_dir(), {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "event": "hook-error-failopen",
                                             "host": host, "error": f"{type(exc).__name__}: {exc}"})
            except Exception:
                pass
        if obj is not None and len(obj) > 0:
            sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        if err:
            sys.stderr.write(str(err) + ("\n" if not str(err).endswith("\n") else ""))
        sys.stdout.flush()
        sys.stderr.flush()
        return int(rc)

    try:
        if args.cmd == "configure":
            try:
                if args.archive_root and args.temp_root:
                    cfg = save_config(args.archive_root, args.temp_root, args.quota_gib, args.sweep_stale_hours)
                else:
                    cfg = configure_interactive(args.archive_root, args.temp_root, args.quota_gib)
            except ValueError as e:
                print(json.dumps({"state": "NEED_USER_CHOICE", "error": str(e)}, ensure_ascii=False))
                return 2
            print(json.dumps(cfg, ensure_ascii=False))
            return 0
        if args.cmd == "init":
            print(json.dumps(init_session(args.task, args.session, Path(args.work) if args.work else None, host=args.host), ensure_ascii=False))
            return 0
        if args.cmd == "end-session":
            print(json.dumps(end_session(args.session, args.task), ensure_ascii=False))
            return 0
        if args.cmd == "create-disposable":
            print(json.dumps(create_disposable(Path(args.work), args.path, args.session, args.task), ensure_ascii=False))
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
            return int(res.get("exit_code") or 0)
        if args.cmd == "sweep-stale":
            res = sweep_stale(keep_session_ids=set(args.keep_session or []))
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("state") == "OK" else 1
        if args.cmd == "write-temp":
            raw = Path(args.file).read_bytes() if args.file else sys.stdin.buffer.read()
            res = write_temp_file(Path(args.dir), args.rel, raw, expected_session=args.session)
            print(json.dumps(res, ensure_ascii=False))
            return 0
        if args.cmd == "space-report":
            vols = list_volumes()
            cfg = load_config()
            temp_dirs = []
            troot = Path(cfg["temp_root"]) if cfg and cfg.get("temp_root") else (Path(tempfile.gettempdir()) / "erp-run")
            if troot.is_dir():
                for ch in troot.iterdir():
                    if ch.is_dir() and not _is_reparse(ch):
                        ms = measure_space(ch)
                        temp_dirs.append({"path": str(ch), "has_valid_owner_credential": _valid_owner(ch) is not None,
                                          "logical_bytes": ms["logical_bytes"],
                                          "allocated_bytes": ms["allocated_bytes"] if ms["allocated_status"] == "OK" else None,
                                          "allocated_status": ms["allocated_status"]})
            out = {"volumes": vols, "config": cfg, "temp_root": str(troot), "host_profiles": HOST_PROFILES,
                   "temp_namespaces": sorted(temp_dirs, key=lambda x: x["logical_bytes"], reverse=True)}
            if args.work:
                sc = Path(args.work) / ".scratch"
                out["work_scratch_logical_bytes"] = dir_logical_bytes(sc)
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
    except QuotaExceededError as exc:
        print(json.dumps({"state": "QUOTA_EXCEEDED", "error": str(exc)}, ensure_ascii=False))
        return 3
    except (ValueError, OSError, RuntimeError) as exc:
        print(json.dumps({"state": "REJECT", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1

    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
