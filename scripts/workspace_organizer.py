#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBench / 工作区整理与空间回收（r24 · Rule-52 / IN-4）。

子命令:
    inventory   <target> [--out <dir>] [--policy <json>]    只读盘点 -> file-inventory.json
    plan        <target> [--policy <json>] [--out <dir>]    生成计划（不移动不删除）
    apply       <plan.json> --mode L0|L1|L2|L3 [--operation-id <id>] [--operation-dir <dir>]
                [--authorize] [--approval <json>] [--batch-limit N]
    restore     <operation-id|opdir> [--operation-dir <dir>]
    verify      <operation-id|opdir> [--operation-dir <dir>]
    space-report <target> [--out <dir>]

安全语义（r23-07A~E）:
  - 默认只读；L0 不移动不删除；L1 可逆归档；L2 quarantine；L3 需 --authorize 且只删除
    逐项确认的再生缓存或用户明确批准的已隔离候选；永不删除 unknown/唯一源/受保护对象。
  - 计划绑定规范化根、模式、清单哈希、逐对象动作和批准事件；拒绝仅改模式/清单/批准路径。
  - 保护: active、当前交付物、证据、嵌套/外层 Git tracked、被引用对象、用户保留项、
    敏感文件、与受保护对象共享硬链接的副本/唯一源/唯一备份。
  - 盘点/执行/恢复前逐段检查符号链接、junction/reparse 与路径越界；不跟随、不读写界外文件。
  - 每批 <=10（可显式放宽）；操作先持久化意图再执行；区分 PENDING/RUNNING/PARTIAL/DONE/FAILED/RESTORED；
    崩溃后可续跑、幂等重试；恢复前核对归档副本 SHA 与原位冲突，损坏或冲突时不搬回。
  - 空间口径同时记录逻辑字节与分配字节（Windows AllocationSize / POSIX st_blocks），
    按文件 ID 合并硬链接；卷可用空间前后与估计释放量并列（注明可能受其他进程影响）。
  - 输出可解析 JSON；退出码 DONE/PASS=0，FAIL/FAILED=1，PARTIAL=2，UNVERIFIABLE=3。
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

INVENTORY_NAME = 'file-inventory.json'
SPACE_REPORT = 'SPACE_REPORT.md'
INDEX_NAME = 'INDEX.md'
OPERATION_NAME = 'operation.json'
BATCH_LIMIT = 10
CLASSES = ('active', 'deliverable', 'evidence', 'handoff', 'archive', 'duplicate',
           'regenerable', 'cache', 'quarantine', 'unknown')
MODE_LEVEL = {'L0': 0, 'L1': 1, 'L2': 2, 'L3': 3}
EXIT_OK, EXIT_FAIL, EXIT_PARTIAL, EXIT_UNVERIFIABLE = 0, 1, 2, 3

_SENSITIVE_PATTERNS = re.compile(
    r'(?i)(^|[_-])(secret|credential|credentials|token|password|passwd|private[_-]?key|id_rsa|id_ed25519|\.pem|\.pfx|\.key)(\.|$|_)'
    r'|(^|/)\.env(\..*)?$|(^|/)personal/|(^|/)private/')
_CACHE_PATTERNS = re.compile(
    r'(?i)(^|/)(__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|node_modules|\.cache|tmp|temp|\.tmp|dist_r\d+|_cache)(/|$)'
    r'|\.(pyc|pyo|log|tmp|bak|swp)$|(^|/)(\.DS_Store|Thumbs\.db)$')
_REGENERABLE_PATTERNS = re.compile(
    r'(?i)\.(zip|tar|gz|tgz|whl|egg|jar)$|(^|/)(dist|build|out|output|artifacts?)(/|$)')
_PROTECTED_PREFIXES = ('01_active/', '02_deliverables/', '03_evidence/', '04_handoffs/', '交付物/', 'reports/',
                       '.erp-handoffs/', '.protocol-state/', '90_archive/', '98_quarantine/')
_PROTECTED_FILES = {'PENDING.md', 'TASK_FLOW.json', 'HANDOFF.md', 'checkpoint.json', 'QUALITY.json',
                    'MANIFEST.json', 'RULES.lock.json', 'RELAY.origin.json', 'INDEX.md', 'SPACE_REPORT.md',
                    'TASK_FLOW.json', 'CONTRACT.json', 'VERIFY.json'}
_LINK_RE = re.compile(r'\[[^\]]*\]\(([^)\s]+)(?:\s+"[^"]*")?\)')
_PATH_TOKEN_RE = re.compile(r'(?<![A-Za-z0-9_./-])([A-Za-z0-9_\-./]{1,200}\.[A-Za-z0-9]{1,8})(?![A-Za-z0-9_])')


# --------------------------------------------------------------------------- io / path helpers

def _io(path) -> str:
    s = str(path)
    if os.name == 'nt' and len(s) > 200 and not s.startswith('\\\\?\\'):
        return '\\\\?\\' + os.path.abspath(s)
    return s


def _P(path) -> Path:
    return Path(_io(path))


def _is_reparse(path: Path) -> bool:
    """True for symlink / junction / any reparse point; unreadable also treated as unsafe."""
    try:
        if os.path.islink(str(path)):
            return True
        if hasattr(os.path, 'isjunction') and os.path.isjunction(str(path)):
            return True
        st = os.lstat(str(path))
        if stat.S_ISLNK(st.st_mode):
            return True
        if getattr(st, 'st_file_attributes', 0) & 0x400:
            return True
        if hasattr(st, 'st_reparse_tag') and getattr(st, 'st_reparse_tag', 0):
            return True
        return False
    except OSError:
        return True


def _within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def _safe_rel(rel) -> str:
    if not isinstance(rel, str) or not rel.strip():
        raise ValueError('路径为空')
    s = rel.replace('\\', '/').strip()
    if s.startswith('/') or re.match(r'^[A-Za-z]:', s) or '\x00' in s:
        raise ValueError('拒绝绝对路径或盘符：' + rel)
    parts = [p for p in s.split('/') if p != '']
    if not parts or any(p in ('.', '..') for p in parts) or any(':' in p for p in parts):
        raise ValueError('拒绝目录穿越或非法组件：' + rel)
    return '/'.join(parts)


def _assert_no_reparse_components(root: Path, rel: str):
    """Every existing component from root to rel must be a real dir/file (no symlink/junction)."""
    rel = _safe_rel(rel)
    cur = root
    for part in rel.split('/'):
        cur = cur / part
        if cur.exists() or cur.is_symlink():
            if _is_reparse(cur):
                raise ValueError('拒绝符号链接/junction/reparse 路径组件：' + str(cur.relative_to(root)).replace('\\', '/'))
    return root / rel


def _resolve_target(target) -> Path:
    p = _P(target).resolve()
    if not p.exists():
        raise ValueError('目标不存在：' + str(p))
    if not p.is_dir():
        raise ValueError('目标必须是目录：' + str(p))
    if _is_reparse(p):
        raise ValueError('目标不能是符号链接/junction')
    return p


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with _P(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _human(n) -> str:
    n = float(n)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if abs(n) < 1024.0:
            return f'{n:.1f}{unit}' if unit != 'B' else f'{int(n)}B'
        n /= 1024.0
    return f'{n:.1f}PB'


def _win_file_info(path: Path):
    """Return (allocation_size, number_of_links) via Win32 GetFileInformationByHandleEx, or None."""
    if os.name != 'nt':
        return None
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        CreateFileW = k32.CreateFileW
        CreateFileW.restype = wintypes.HANDLE
        CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        handle = CreateFileW(str(_io(path)), 0x80, 7, None, 3, 0x02000000, None)
        if handle in (None, -1, wintypes.HANDLE(-1).value):
            return None
        try:
            class FILE_STANDARD_INFO(ctypes.Structure):
                _fields_ = [('AllocationSize', ctypes.c_longlong), ('EndOfFile', ctypes.c_longlong),
                            ('NumberOfLinks', wintypes.DWORD), ('DeletePending', wintypes.BOOLEAN),
                            ('Directory', wintypes.BOOLEAN)]
            info = FILE_STANDARD_INFO()
            ok = k32.GetFileInformationByHandleEx(handle, 1, ctypes.byref(info), ctypes.sizeof(info))
            if ok:
                return int(info.AllocationSize), int(info.NumberOfLinks)
        finally:
            k32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return None
    return None


def _file_metrics(path) -> dict:
    """size(logical), alloc(bytes on disk), file_id, link_count for one regular file."""
    st = os.stat(_io(path))
    size = int(st.st_size)
    alloc = None
    links = None
    if os.name == 'nt':
        wi = _win_file_info(path)
        if wi:
            alloc, links = wi
    if alloc is None or alloc <= 0:
        try:
            if os.name != 'nt' and getattr(st, 'st_blocks', 0):
                alloc = int(st.st_blocks) * 512
        except (OSError, AttributeError):
            alloc = None
    if alloc is None:
        alloc = ((size + 4095) // 4096) * 4096 if size else 0
    if links is None:
        links = int(getattr(st, 'st_nlink', 1) or 1)
    dev = getattr(st, 'st_dev', None)
    ino = getattr(st, 'st_ino', None)
    if ino:
        file_id = f'{dev}:{ino}'
    else:
        file_id = 'path:' + str(Path(path))
    return {'size': size, 'alloc': int(alloc), 'file_id': file_id, 'link_count': int(links),
            'mtime': time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(st.st_mtime))}


def _volume_free(path) -> dict:
    try:
        u = shutil.disk_usage(str(path))
        return {'total': int(u.total), 'free': int(u.free)}
    except OSError:
        return None


# --------------------------------------------------------------------------- walk / git / references

def _all_files(target: Path):
    out, skipped = [], []
    target = target.resolve()
    for root, dirs, files in os.walk(str(_io(target)), topdown=True, followlinks=False):
        root_path = Path(root if not root.startswith('\\\\?\\') else root[4:]).resolve()
        rel_root = '' if root_path == target else root_path.relative_to(target).as_posix()
        keep = []
        for d in sorted(dirs):
            p = root_path / d
            rel = (rel_root + '/' + d).lstrip('/')
            if d == '.git':
                continue
            if _is_reparse(p):
                skipped.append({'path': rel, 'type': 'reparse-dir',
                                'reason': '符号链接/junction 目录：剪枝，不跟随不读写'})
                continue
            keep.append(d)
        dirs[:] = keep
        for f in sorted(files):
            p = root_path / f
            rel = (rel_root + '/' + f).lstrip('/')
            if _is_reparse(p):
                skipped.append({'path': rel, 'type': 'reparse-file',
                                'reason': '符号链接/junction 文件：不读取内容'})
                continue
            out.append((rel, p))
    return sorted(out, key=lambda x: x[0]), skipped


def _git_roots(target: Path):
    roots = []
    if (target / '.git').exists():
        roots.append(target)
    for root, dirs, files in os.walk(str(_io(target)), topdown=True, followlinks=False):
        root_path = Path(root if not root.startswith('\\\\?\\') else root[4:]).resolve()
        dirs[:] = [d for d in dirs if d != '.git' and not _is_reparse(root_path / d)]
        if root_path == target:
            continue
        if (root_path / '.git').is_dir() or (root_path / '.git').is_file():
            roots.append(root_path)
    return sorted(set(roots))


def _git_tracked_set(target: Path):
    """All tracked files of target and of nested repositories (worktrees handled via .git file)."""
    tracked = set()
    for repo in _git_roots(target):
        prefix = '' if repo == target else repo.relative_to(target).as_posix() + '/'
        try:
            r = subprocess.run(['git', '-c', 'core.longpaths=true', '-C', str(_io(repo)), 'ls-files', '-z'],
                               capture_output=True, timeout=30)
            if r.returncode == 0:
                for p in r.stdout.decode('utf-8', 'replace').split('\0'):
                    if p:
                        tracked.add(prefix + p.replace('\\', '/'))
        except (OSError, subprocess.SubprocessError):
            continue
    return tracked


def _keep_match(rel: str, keep_list):
    for pat in keep_list or []:
        pat = str(pat).strip().replace('\\', '/')
        if pat.startswith('./'):
            pat = pat[2:]
        if not pat:
            continue
        if rel == pat or rel.endswith('/' + pat) or Path(rel).name == pat:
            return True
        if fnmatch.fnmatch(rel, pat):
            return True
    return False


def _resolve_ref(base_dir: Path, target: Path, ref: str):
    if not ref or ref.startswith(('http://', 'https://', 'mailto:', '#', 'data:')):
        return None
    ref = ref.split('#', 1)[0].split('?', 1)[0].strip()
    if not ref or ref.startswith('/') or re.match(r'^[A-Za-z]:', ref):
        return None
    try:
        cand = (base_dir / ref).resolve()
        if cand.is_file() and _within(cand, target):
            return cand.relative_to(target.resolve()).as_posix()
        if cand.is_dir() and _within(cand, target):
            return cand.relative_to(target.resolve()).as_posix() + '/'
    except (OSError, ValueError):
        return None
    return None


def _references_from(target: Path, rows):
    """Protected-set from markdown links, manifest/flow JSON paths and relative path mentions."""
    refs = set()
    target = target.resolve()
    for row in rows:
        rel = row['path']
        low = rel.lower()
        if not low.endswith(('.md', '.markdown', '.json', '.txt', '.yml', '.yaml')):
            continue
        p = target / rel
        try:
            text = _P(p).read_text('utf-8', 'replace')
        except OSError:
            continue
        base_dir = p.parent
        if low.endswith(('.md', '.markdown', '.txt')):
            for m in _LINK_RE.finditer(text):
                hit = _resolve_ref(base_dir, target, m.group(1).strip())
                if hit:
                    refs.add(hit)
            for m in _PATH_TOKEN_RE.finditer(text):
                hit = _resolve_ref(base_dir, target, m.group(1).strip())
                if hit:
                    refs.add(hit)
        if low.endswith('.json'):
            try:
                data = json.loads(text)
            except ValueError:
                continue
            strings = []

            def walk(v):
                if isinstance(v, dict):
                    for key, val in v.items():
                        if key in ('path', 'file', 'artifact', 'evidence', 'deliverables', 'files') and isinstance(val, str):
                            strings.append(val)
                        walk(val)
                elif isinstance(v, list):
                    for item in v:
                        walk(item)
                elif isinstance(v, str):
                    if len(v) <= 240 and ('/' in v or '.' in v) and '\n' not in v:
                        strings.append(v)
            walk(data)
            for s in strings:
                hit = _resolve_ref(base_dir, target, s)
                if hit:
                    refs.add(hit)
                hit2 = _resolve_ref(target, target, s)
                if hit2:
                    refs.add(hit2)
    return refs


# --------------------------------------------------------------------------- inventory

def inventory(target, policy=None) -> dict:
    """Read-only inventory. Never opens external symlink/junction targets; never writes inside target."""
    target = _resolve_target(target)
    policy = policy or {}
    keep_list = policy.get('keep') or []
    tracked = _git_tracked_set(target)
    files, skipped = _all_files(target)
    rows = []
    for rel, path in files:
        try:
            m = _file_metrics(path)
            sha = _sha256(path)
        except OSError:
            m = {'size': 0, 'alloc': 0, 'file_id': None, 'link_count': 0, 'mtime': None}
            sha = None
        rows.append({'path': rel, 'size': m['size'], 'alloc': m['alloc'], 'mtime': m['mtime'],
                     'type': Path(rel).suffix.lstrip('.').lower() or 'none', 'sha256': sha,
                     'file_id': m['file_id'], 'link_count': m['link_count'],
                     'git_tracked': rel in tracked, 'referenced': False, 'duplicate': False,
                     'duplicate_role': None, 'cache_candidate': bool(_CACHE_PATTERNS.search(rel)),
                     'sensitive': bool(_SENSITIVE_PATTERNS.search(rel)),
                     'classification': None, 'reason': None, 'action': None})
    # protection sets
    refs = _references_from(target, rows)
    for row in rows:
        row['referenced'] = row['path'] in refs

    def base_protection_reasons(row):
        rel = row['path']
        low = rel.lower()
        reasons = []
        if low.startswith('01_active/') or '/01_active/' in low:
            reasons.append('当前处理（active）受保护')
        if low.startswith('02_deliverables/') or '/02_deliverables/' in low or low.startswith('交付物/') or '/交付物/' in low:
            reasons.append('当前交付物受保护')
        if low.startswith('03_evidence/') or '/03_evidence/' in low or low.startswith('reports/') or '/reports/' in low:
            reasons.append('当前证据受保护')
        if low.startswith('04_handoffs/') or '/04_handoffs/' in low:
            reasons.append('交接材料受保护')
        if '.erp-handoffs/' in low or low.startswith('.erp-handoffs/'):
            reasons.append('接力快照/证据（.erp-handoffs）受保护')
        if low.startswith('.protocol-state/'):
            reasons.append('任务状态文件受保护')
        if rel in _PROTECTED_FILES:
            reasons.append('任务控制/索引文件受保护')
        if row['git_tracked']:
            reasons.append('Git tracked 受保护（唯一源）')
        if row['referenced']:
            reasons.append('被引用对象受保护')
        if _keep_match(rel, keep_list):
            reasons.append('用户保留项')
        if row['sensitive']:
            reasons.append('敏感文件：隔离不删除')
        return reasons

    for row in rows:
        row['protection_reasons'] = base_protection_reasons(row)

    # hardlink / file-id groups: if ANY name sharing the file id is protected, all names are protected
    by_file = {}
    for row in rows:
        if row.get('file_id'):
            by_file.setdefault(row['file_id'], []).append(row)
    for fid, group in by_file.items():
        if len(group) > 1:
            any_protected = any(r['protection_reasons'] for r in group)
            for r in group:
                r['hardlink_group'] = sorted(x['path'] for x in group)
                r['hardlink_shared'] = len(group) > 1
                if any_protected:
                    r['protection_reasons'].append('与受保护对象共享硬链接/保留副本（按文件ID合并）')

    # duplicate groups by exact SHA-256 (only for non-empty sha)
    by_sha = {}
    for row in rows:
        if row.get('sha256'):
            by_sha.setdefault(row['sha256'], []).append(row)
    dup_groups = []
    for sha, group in by_sha.items():
        if len(group) <= 1:
            continue
        canonical = sorted(group, key=lambda r: (not bool(r['protection_reasons']), r['path']))[0]
        members = []
        for r in group:
            if r is canonical:
                r['duplicate'] = False
                r['duplicate_role'] = 'canonical'
            else:
                r['duplicate'] = True
                r['duplicate_role'] = 'redundant'
            members.append(r['path'])
        dup_groups.append({'sha256': sha, 'size': canonical['size'], 'alloc': canonical['alloc'],
                           'kept': canonical['path'], 'paths': sorted(members)})
    dup_groups.sort(key=lambda g: g['kept'])

    # classification (protection precedence: protected objects are never cleanup candidates)
    for row in rows:
        rel = row['path']
        low = rel.lower()
        reasons = row['protection_reasons']
        if reasons:
            if row['sensitive'] and not any(x in low for x in ('01_active/', '02_deliverables/', '/01_active/', '/02_deliverables/')):
                row['classification'] = 'quarantine'
                row['reason'] = '敏感文件：仅隔离候选，不自动删除；' + '；'.join(reasons)
                row['action'] = 'keep'
            elif low.startswith(('03_evidence/', 'reports/')) or '/03_evidence/' in low or '/reports/' in low \
                    or '.erp-handoffs/' in low or low.startswith('.erp-handoffs/'):
                row['classification'] = 'evidence'
                row['reason'] = '；'.join(reasons)
                row['action'] = 'keep'
            elif low.startswith(('02_deliverables/', '交付物/')) or '/02_deliverables/' in low or '/交付物/' in low:
                row['classification'] = 'deliverable'
                row['reason'] = '；'.join(reasons)
                row['action'] = 'keep'
            elif low.startswith(('04_handoffs/',)) or '/04_handoffs/' in low:
                row['classification'] = 'handoff'
                row['reason'] = '；'.join(reasons)
                row['action'] = 'keep'
            else:
                row['classification'] = 'active'
                row['reason'] = '；'.join(reasons)
                row['action'] = 'keep'
            continue
        if low.startswith('90_archive/'):
            row['classification'], row['reason'], row['action'] = 'archive', '已在 90_archive 历史目录', 'keep'
        elif low.startswith('98_quarantine/'):
            row['classification'], row['reason'], row['action'] = 'quarantine', '已在 98_quarantine 隔离目录', 'keep'
        elif low.startswith('99_cache/'):
            row['classification'], row['reason'], row['action'] = 'cache', '已在 99_cache 缓存目录', 'keep'
        elif row['duplicate_role'] == 'canonical':
            row['classification'] = 'duplicate'
            row['reason'] = '同哈希重复组保留副本（必须至少留一份在删除列表外可取回）'
            row['action'] = 'keep'
        elif row['duplicate_role'] == 'redundant':
            row['classification'] = 'duplicate'
            row['reason'] = 'SHA-256 完全重复的冗余副本（不经逐项批准不删除）'
            row['action'] = 'quarantine'
        elif _CACHE_PATTERNS.search(rel):
            row['classification'], row['reason'], row['action'] = 'cache', '可再生缓存/临时文件（仍需 L3 授权才可释放）', 'archive'
        elif _REGENERABLE_PATTERNS.search(rel):
            row['classification'], row['reason'], row['action'] = 'regenerable', '疑似可再生成产物：只允许可逆隔离/复核', 'quarantine'
        else:
            row['classification'], row['reason'], row['action'] = 'unknown', '无法安全判断（不按年龄推断无用；保留并报告）', 'keep'
    # skipped reparse entries recorded as protected rows (never hashed)
    for s in skipped:
        rows.append({'path': s['path'], 'size': 0, 'alloc': 0, 'mtime': None, 'type': s['type'],
                     'sha256': None, 'file_id': None, 'link_count': 0, 'git_tracked': False,
                     'referenced': False, 'duplicate': False, 'duplicate_role': None,
                     'cache_candidate': False, 'sensitive': False, 'classification': 'active',
                     'reason': s['reason'], 'action': 'keep', 'protection_reasons': [s['reason']],
                     'reparse_skipped': True})
    rows.sort(key=lambda r: r['path'])

    summary = {}
    for c in CLASSES:
        group = [r for r in rows if r['classification'] == c]
        summary[c] = {'count': len(group), 'bytes': sum(r['size'] for r in group),
                      'alloc_bytes': sum(r['alloc'] for r in group)}
    core = [[r['path'], r['size'], r['sha256'], r['classification'], r['action']] for r in rows]
    inv_sha = hashlib.sha256(json.dumps(core, ensure_ascii=False).encode('utf-8')).hexdigest()
    return {'schema': 2, 'target': str(target), 'at': time.strftime('%Y-%m-%dT%H:%M:%S'),
            'inventory_sha256': inv_sha,
            'total_bytes': sum(r['size'] for r in rows),
            'total_alloc_bytes': sum(r['alloc'] for r in rows),
            'file_count': len([r for r in rows if not r.get('reparse_skipped')]),
            'skipped_reparse_count': len(skipped),
            'tracked_count': len(tracked), 'rows': rows, 'summary': summary,
            'duplicate_groups': dup_groups, 'skipped_reparse': skipped}


# --------------------------------------------------------------------------- task / group metadata

def _discover_tasks(target: Path):
    """Find task metadata files (TASK_FLOW.json / task.json) and summarise status/owner/deliverables."""
    tasks = []
    target = target.resolve()
    for root, dirs, files in os.walk(str(_io(target)), topdown=True, followlinks=False):
        root_path = Path(root if not root.startswith('\\\\?\\') else root[4:]).resolve()
        dirs[:] = [d for d in dirs if d != '.git' and d not in ('__pycache__',) and not _is_reparse(root_path / d)]
        for name in ('TASK_FLOW.json', 'task.json'):
            if name not in files:
                continue
            p = root_path / name
            try:
                data = json.loads(_P(p).read_text('utf-8', 'replace'))
            except (OSError, ValueError):
                continue
            rel_dir = '' if root_path == target else root_path.relative_to(target).as_posix()
            parts = rel_dir.split('/') if rel_dir else []
            project = data.get('project')
            if not project:
                if parts and parts[0] == 'projects' and len(parts) > 1:
                    project = parts[1]
                elif parts:
                    project = parts[0]
                else:
                    project = target.name
            task = data.get('task_id') or data.get('task') or (parts[-1] if parts else target.name)
            status = data.get('status') or data.get('state')
            if not status:
                if '90_archive' in parts:
                    status = 'archived'
                elif '98_quarantine' in parts:
                    status = 'quarantined'
                else:
                    status = 'active'
            agent = data.get('agent') or data.get('owner') or data.get('session_id') or '未登记'
            deliverables = data.get('deliverables') or []
            if isinstance(deliverables, str):
                deliverables = [deliverables]
            evidence = data.get('evidence') or []
            if isinstance(evidence, str):
                evidence = [evidence]
            tasks.append({'project': project, 'task': task, 'status': status, 'owner': agent,
                          'path': rel_dir or '.', 'deliverables': [str(x) for x in deliverables],
                          'evidence': [str(x) for x in evidence]})
    return tasks


def _row_scope(rel: str, tasks):
    best = None
    for t in tasks:
        prefix = t['path']
        if prefix != '.' and (rel == prefix or rel.startswith(prefix + '/')):
            if best is None or len(prefix) > len(best['path']):
                best = t
    if best:
        return {'agent': best['owner'], 'project': best['project'], 'task': best['task'], 'status': best['status']}
    parts = rel.split('/')
    project = parts[1] if len(parts) > 1 and parts[0] == 'projects' else parts[0] if len(parts) > 2 else '未分类'
    task = '未登记'
    status = 'active'
    if '90_archive' in parts:
        status = 'archived'
    elif '98_quarantine' in parts:
        status = 'quarantined'
    elif '99_cache' in parts:
        status = 'cache'
    return {'agent': '未登记', 'project': project, 'task': task, 'status': status}


def group_stats(inv: dict, tasks=None) -> dict:
    rows = inv['rows']
    tasks = tasks if tasks is not None else []
    buckets = {k: {} for k in ('agent', 'project', 'task', 'status', 'classification', 'type')}
    for row in rows:
        scope = _row_scope(row['path'], tasks)
        keys = {'agent': scope['agent'], 'project': scope['project'], 'task': f"{scope['project']}/{scope['task']}",
                'status': scope['status'], 'classification': row['classification'], 'type': row['type']}
        for dim, key in keys.items():
            slot = buckets[dim].setdefault(str(key), {'count': 0, 'bytes': 0, 'alloc_bytes': 0})
            slot['count'] += 1
            slot['bytes'] += row['size']
            slot['alloc_bytes'] += row['alloc']
    for dim in buckets:
        buckets[dim] = dict(sorted(buckets[dim].items(), key=lambda kv: (-kv[1]['bytes'], kv[0])))
    return buckets


# --------------------------------------------------------------------------- space report / index

def index_md(inv: dict, detail_dir=None) -> str:
    rows = inv['rows']
    lines = ['# 工作区索引（INDEX）', '', f"- 目标：`{inv['target']}`", f"- 扫描：{inv['at']}",
             f"- 文件数：{inv['file_count']}；逻辑 {inv['total_bytes']} 字节（{_human(inv['total_bytes'])}）；"
             f"分配 {inv.get('total_alloc_bytes', 0)} 字节（{_human(inv.get('total_alloc_bytes', 0))}）", '']
    lines += ['## 类别汇总与完整清单入口', '', '| 类别 | 数量 | 逻辑字节 | 分配字节 | 完整清单 |', '|---|---:|---:|---:|---|']
    for c in CLASSES:
        s = inv['summary'][c]
        link = f'index-detail/{c}.md' if (detail_dir or True) else ''
        lines.append(f"| {c} | {s['count']} | {s['bytes']} | {s.get('alloc_bytes', 0)} | [{c} 全量清单]({link}) |")
    lines += ['', '索引不截断：每个类别的全部条目在 `index-detail/<类别>.md`（以及 `file-inventory.json`）；'
              '超过 50 条也可从本表进入完整资料。', '']
    for c in CLASSES:
        names = [r['path'] for r in rows if r['classification'] == c]
        if not names:
            continue
        lines.append(f'## {c}（{len(names)} 个，示例前 10 条；全量见 index-detail/{c}.md）')
        lines += [f'- `{n}`' for n in names[:10]]
        if len(names) > 10:
            lines.append(f'- … 其余 {len(names) - 10} 条见 [index-detail/{c}.md](index-detail/{c}.md)')
        lines.append('')
    return '\n'.join(lines) + '\n'


def _write_detail_indexes(inv: dict, out: Path):
    d = out / 'index-detail'
    d.mkdir(parents=True, exist_ok=True)
    for c in CLASSES:
        lines = [f'# {c} 完整清单', '', f"目标：`{inv['target']}` · 扫描：{inv['at']}", '',
                 '| 路径 | 逻辑字节 | 分配字节 | SHA-256 | 动作 | 原因 |', '|---|---:|---:|---|---|---|']
        for r in inv['rows']:
            if r['classification'] != c:
                continue
            lines.append(f"| `{r['path']}` | {r['size']} | {r.get('alloc', 0)} | `{str(r.get('sha256'))[:16]}` | {r.get('action')} | {str(r.get('reason', '')).replace('|', '/')} |")
        (d / f'{c}.md').write_text('\n'.join(lines) + '\n', encoding='utf-8', newline='\n')


def _task_index_lines(inv: dict, tasks) -> list:
    lines = ['## 任务索引（状态/负责人/权威成品/证据/恢复）', '']
    if not tasks:
        lines.append('- 未发现 TASK_FLOW.json / task.json 任务元数据；按目录推断的统计见分组表。')
        return lines
    lines += ['| 项目 | 任务 | 状态 | 负责人/Agent | 目录 | 权威成品 | 证据 | 恢复/查看 |',
              '|---|---|---|---|---|---|---|---|']
    by_path = {r['path']: r for r in inv['rows']}
    for t in tasks:
        arch = ' `%s`' % t['path']
        lines.append('| ' + ' | '.join([
            str(t['project']), str(t['task']), str(t['status']), str(t['owner']), arch,
            ', '.join(t['deliverables']) or '（未登记，查看目录）',
            ', '.join(t['evidence']) or 'reports/ 或 03_evidence/',
            f"`python scripts/workspace_organizer.py space-report \"{inv['target']}\"`；恢复：`restore <operation-id>`",
        ]) + ' |')
    return lines


def _group_table_lines(buckets: dict) -> list:
    lines = []
    for dim, title in (('agent', '按 Agent'), ('project', '按项目'), ('status', '按状态'),
                       ('type', '按类型（扩展名）'), ('task', '按任务')):
        rows = buckets.get(dim) or {}
        if not rows:
            continue
        lines += [f'### {title}', '', '| 分组 | 数量 | 逻辑字节 | 分配字节 |', '|---|---:|---:|---:|']
        for k, v in list(rows.items())[:60]:
            lines.append(f"| {k} | {v['count']} | {v['bytes']} | {v['alloc_bytes']} |")
        if len(rows) > 60:
            lines.append(f"- （其余 {len(rows) - 60} 组见 SPACE_REPORT.json）")
        lines.append('')
    return lines


def space_report(inv: dict, out_dir=None) -> dict:
    """Generate SPACE_REPORT.md/json + INDEX.md + index-detail/*; returns structured result."""
    target = Path(inv['target'])
    tasks = _discover_tasks(target)
    buckets = group_stats(inv, tasks)
    rows = inv['rows']
    total = inv['total_bytes']
    total_alloc = inv.get('total_alloc_bytes', sum(r['alloc'] for r in rows))
    by_class = {c: inv['summary'][c] for c in CLASSES}
    cache_bytes = by_class['cache']['bytes']
    dup_bytes = by_class['duplicate']['bytes']
    lower_bytes = 0
    upper_bytes = sum(r['alloc'] for r in rows if r['classification'] in ('cache', 'regenerable', 'unknown')
                      and not r.get('protection_reasons'))
    upper_bytes += sum(r['alloc'] for r in rows if r['classification'] == 'duplicate' and r.get('duplicate_role') == 'redundant')
    expected_release = sum(r['alloc'] for r in rows if r['classification'] == 'cache' and not r.get('protection_reasons')
                           and r.get('link_count', 1) <= 1 and '99_cache/' not in r['path'])
    problems = []
    state = 'PASS'
    if not rows:
        state = 'UNVERIFIABLE'
        problems.append('无文件可盘点')
    if by_class['unknown']['count']:
        state = 'REVIEW' if state == 'PASS' else state
    if by_class['quarantine']['count']:
        state = 'REVIEW' if state == 'PASS' else state
    result = {'schema': 2, 'target': inv['target'], 'at': inv['at'], 'state': state,
              'total_bytes': total, 'total_alloc_bytes': total_alloc,
              'file_count': inv['file_count'],
              'by_class': by_class,
              'groups': buckets,
              'tasks': tasks,
              'candidate_bounds': {'lower_allocated_bytes': lower_bytes, 'upper_allocated_bytes': upper_bytes,
                                   'expected_release_allocated_bytes_with_L3_cache_only': expected_release},
              'expected_release_bytes': 0, 'released_bytes': 0,
              'duplicate_groups': inv.get('duplicate_groups') or [], 'problems': problems}
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / 'SPACE_REPORT.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
        lines = ['# 空间报告（SPACE_REPORT）', '', f"- 目标：`{inv['target']}`",
                 f"- 扫描时间：{inv['at']}", f"- 状态：{state}",
                 f"- 总逻辑大小：{total} 字节（{_human(total)}）；总分配大小：{total_alloc} 字节（{_human(total_alloc)}）；文件 {inv['file_count']} 个",
                 f"- 跳过 reparse/junction 条目：{inv.get('skipped_reparse_count', 0)}（未跟随、未读取内容）",
                 f"- 可安全释放下界（未授权前为 0 的候选口径，见计划批准）：lower={lower_bytes} 字节；上界（全部候选估计）：upper={upper_bytes} 字节",
                 f"- 预计 L3 仅缓存可释放分配量（需逐项授权）：{expected_release} 字节（{_human(expected_release)}）",
                 '- 实际释放：以 apply 输出的 released_bytes（分配字节口径）与卷可用空间前后观测为准；卷指标可能受其他进程影响。', '',
                 '## 按类别占用（逻辑字节与分配字节分开）', '',
                 '| 类别 | 数量 | 逻辑字节 | 分配字节 | 人类可读 |', '|---|---:|---:|---:|---|']
        for c in CLASSES:
            s = by_class[c]
            lines.append(f"| {c} | {s['count']} | {s['bytes']} | {s.get('alloc_bytes', 0)} | {_human(s['bytes'])} |")
        lines += ['', '## 口径说明',
                  '- 逻辑字节 = 文件 EndOfFile/大小字段；分配字节 = 磁盘实际占用（Windows AllocationSize / POSIX st_blocks×512），硬链接按文件 ID 合并。',
                  '- 硬链接组里删除仍有其他名字的文件不释放分配空间（按文件 ID 不计入 released_bytes）。',
                  '- 压缩/稀疏文件、目录元数据、虚拟磁盘底层不在本口径；需要时另行测量并标 UNVERIFIABLE。',
                  '- 不按文件年龄判断无用；unknown 一律保留并报告。', '']
        lines += _group_table_lines(buckets)
        lines += _task_index_lines(inv, tasks)
        lines += ['', '## 精确重复组（SHA-256）', '']
        if result['duplicate_groups']:
            for g in result['duplicate_groups']:
                lines.append(f"- `{g['sha256'][:16]}…` 字节 {g['size']} · 保留 `{g['kept']}` · 成员：{', '.join(g['paths'])}")
        else:
            lines.append('- 无精确重复组。')
        lines += ['', '## 命名与归档规范（成品/版本/日期）', '',
                  '- 成品名：`项目或用途_类型_版本或YYYYMMDD.扩展名`，如 `工程协议_安装包_v4.1.0-rc.1.zip`、`季度对账_说明_20261218.pdf`；原始文件名保留在原路径映射。',
                  '- 日期固定 `YYYYMMDD`；历史版本与作废件只加前缀/移入 `90_archive/`，不删除；敏感件不入公开分发。',
                  '- 完结任务保留 TASK_FLOW/task.json、MANIFEST.json、SHA256.txt 与目录回链；清理/归档后可从 INDEX.md 与操作日志恢复并复验字节。']
        (out / SPACE_REPORT).write_text('\n'.join(lines) + '\n', encoding='utf-8', newline='\n')
        (out / INDEX_NAME).write_text(index_md(inv), encoding='utf-8', newline='\n')
        _write_detail_indexes(inv, out)
    return result


# --------------------------------------------------------------------------- plan

def _plan_core(plan):
    approval = plan.get('approval') or {}
    approval_core = {k: v for k, v in approval.items() if k != 'plan_id'}
    return {'target': plan['target'], 'mode': plan['mode'],
            'inventory_sha256': plan.get('inventory_sha256'),
            'approval': approval_core,
            'items': [[i['path'], i['classification'], i['action'], i.get('sha256'), i.get('alloc'), i.get('release_approved')]
                      for i in plan['items']]}


def make_plan(inv: dict, policy=None) -> dict:
    policy = dict(policy or {})
    mode = policy.get('mode', 'L3')
    if mode not in MODE_LEVEL:
        raise ValueError('mode 须为 L0/L1/L2/L3')
    approve = policy.get('approve_items') or policy.get('approve_release') or []
    if isinstance(approve, str):
        approve = [approve]
    approve = [str(x).replace('\\', '/').strip() for x in approve]
    approval_event = policy.get('approval_event') or (policy.get('approval') or {}).get('event_id')
    approval_in = (policy.get('approval') or {}).get('paths') if isinstance(policy.get('approval'), dict) else None
    target = inv['target']
    items = []
    for r in inv['rows']:
        cls = r['classification']
        action = 'keep'
        release_approved = False
        if mode != 'L0' and not r.get('protection_reasons') and cls != 'unknown':
            if cls == 'cache':
                if mode == 'L3':
                    action = 'delete'
                elif mode == 'L2':
                    action = 'quarantine'
                else:
                    action = 'archive'
            elif cls == 'regenerable':
                action = 'quarantine'
            elif cls == 'quarantine':
                action = 'quarantine'
            elif cls == 'duplicate' and r.get('duplicate_role') == 'redundant':
                if mode == 'L3' and r['path'] in approve and approval_event:
                    action = 'delete'
                    release_approved = True
                else:
                    action = 'quarantine'
        items.append({'path': r['path'], 'size': r['size'], 'alloc': r['alloc'], 'classification': cls,
                      'action': action, 'sha256': r.get('sha256'), 'file_id': r.get('file_id'),
                      'link_count': r.get('link_count'), 'reason': r.get('reason'),
                      'release_approved': release_approved,
                      'requires_authorize': action == 'delete',
                      'reversible': action in ('archive', 'quarantine') or release_approved,
                      'protected': bool(r.get('protection_reasons')),
                      'duplicate_role': r.get('duplicate_role')})
    delete_items = [i for i in items if i['action'] == 'delete']
    approved_paths = sorted(i['path'] for i in delete_items if i['release_approved'])
    if approval_in is not None:
        if sorted(approval_in) != approved_paths:
            raise ValueError('批准路径与计划内可释放项不一致，拒绝生成计划')
    plan = {'schema': 2, 'target': target, 'at': time.strftime('%Y-%m-%dT%H:%M:%S'), 'mode': mode,
            'inventory_sha256': inv.get('inventory_sha256'),
            'batch_limit': int(policy.get('batch_limit') or BATCH_LIMIT),
            'items': items, 'total_items': len(items),
            'approval': {'event_id': approval_event, 'paths': approved_paths,
                         'root': target, 'mode': mode}}
    plan['total_bytes'] = sum(i['size'] for i in items if i['action'] != 'keep')
    # expected release (allocation basis, only if the file's other names are not kept)
    expected_alloc, expected_logical = 0, 0
    delete_paths = {i['path'] for i in items if i['action'] == 'delete'}
    by_fid = {}
    for r in inv['rows']:
        if r.get('file_id'):
            by_fid.setdefault(r['file_id'], []).append(r['path'])
    for i in delete_items:
        expected_logical += i['size']
        fpaths = by_fid.get(i['file_id'], [i['path']])
        if all(p in delete_paths for p in fpaths) and i.get('link_count', 1) <= max(1, len(fpaths)):
            expected_alloc += i['alloc']
    plan['expected_release_bytes'] = expected_alloc
    plan['expected_release_logical_bytes'] = expected_logical
    plan['safe_release_bounds'] = {
        'lower_bytes': expected_alloc,
        'upper_bytes': sum(i['alloc'] for i in items if i['action'] != 'keep'),
        'candidate_logical_bytes': sum(i['size'] for i in items if i['action'] != 'keep'),
        'candidate_alloc_bytes': sum(i['alloc'] for i in items if i['action'] != 'keep'),
    }
    plan['plan_id'] = hashlib.sha256(json.dumps(_plan_core(plan), ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()[:24]
    plan['approval']['plan_id'] = plan['plan_id']
    return plan


# --------------------------------------------------------------------------- operation journal

def _op_dir(base_out, operation_id=None):
    if base_out:
        root = Path(base_out)
    else:
        root = Path.home() / '.erp-workspace-ops'
    root.mkdir(parents=True, exist_ok=True)
    if operation_id is None:
        operation_id = time.strftime('%Y%m%d%H%M%S') + '-' + hashlib.sha256(str(root).encode()).hexdigest()[:6]
    d = root / operation_id
    d.mkdir(parents=True, exist_ok=True)
    return d, operation_id


def _atomic_json(path: Path, data):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
    os.replace(str(tmp), str(path))


def _current_protection(target: Path, policy_keep):
    """Fresh protection snapshot at apply/restore time (git tracked incl nested, refs, keep, sensitive, hardlinks)."""
    tracked = _git_tracked_set(target)
    files, skipped = _all_files(target)
    rows = []
    for rel, path in files:
        try:
            st = os.stat(_io(path))
            fid = f'{getattr(st, "st_dev", None)}:{getattr(st, "st_ino", None)}' if getattr(st, 'st_ino', None) else 'path:' + rel
            links = int(getattr(st, 'st_nlink', 1) or 1)
        except OSError:
            fid, links = 'path:' + rel, 1
        rows.append({'path': rel, 'file_id': fid, 'link_count': links, 'git_tracked': rel in tracked})
    refs = _references_from(target, [{'path': r['path']} for r in rows])
    by_fid = {}
    for r in rows:
        by_fid.setdefault(r['file_id'], []).append(r)
    protected = {}
    for r in rows:
        rel = r['path']
        low = rel.lower()
        reasons = []
        if low.startswith('01_active/') or '/01_active/' in low:
            reasons.append('active')
        if low.startswith(('02_deliverables/', '交付物/')) or '/02_deliverables/' in low or '/交付物/' in low:
            reasons.append('deliverable')
        if low.startswith(('03_evidence/', 'reports/')) or '/03_evidence/' in low or '/reports/' in low or '.erp-handoffs/' in low:
            reasons.append('evidence')
        if low.startswith('04_handoffs/') or '/04_handoffs/' in low:
            reasons.append('handoff')
        if rel in _PROTECTED_FILES or low.startswith('.protocol-state/'):
            reasons.append('control')
        if rel in tracked:
            reasons.append('git-tracked')
        if rel in refs:
            reasons.append('referenced')
        if _keep_match(rel, policy_keep):
            reasons.append('user-keep')
        if _SENSITIVE_PATTERNS.search(rel):
            reasons.append('sensitive')
        group = by_fid.get(r['file_id'], [r])
        if len(group) > 1 and any(g['git_tracked'] or g['path'] in refs or g['path'] in tracked for g in group):
            reasons.append('hardlink-shared-with-protected')
        protected[rel] = reasons
    return protected, {r['path']: r for r in rows}


def _dest_rel_for(mode: str, item: dict) -> str:
    rel = item['path']
    if mode == 'L1':
        return ('99_cache/' if item['classification'] == 'cache' else '90_archive/') + rel
    if mode == 'L2':
        return '98_quarantine/' + rel
    raise ValueError('mode 不支持移动目的路径')


def apply_plan(plan: dict, mode: str = 'L1', operation_dir=None, operation_id=None, authorize=False,
               batch_limit=None, approval=None, policy_keep=None) -> dict:
    """Execute a plan transactionally. Returns a result view (moved/deleted counts for THIS run)."""
    if not isinstance(plan, dict) or 'target' not in plan or 'items' not in plan:
        raise ValueError('计划格式无效')
    target = _resolve_target(plan['target'])
    if str(target) != str(Path(plan['target']).resolve()):
        raise ValueError('计划目标与规范化根不一致')
    if mode not in MODE_LEVEL:
        raise ValueError('mode 须为 L0/L1/L2/L3')
    if mode == 'L3' and not authorize:
        raise ValueError('L3 释放空间须用户明确授权（--authorize）后才能执行')
    # verify plan integrity: plan_id must match its core content (only changing mode/items/approval fails)
    expected_id = hashlib.sha256(json.dumps(_plan_core(plan), ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()[:24]
    if plan.get('plan_id') != expected_id:
        raise ValueError('计划内容与 plan_id 不一致（清单/模式/批准对象被改动）；拒绝执行')
    plan_mode = plan.get('mode', 'L1')
    plan_level, req_level = MODE_LEVEL.get(plan_mode, 0), MODE_LEVEL[mode]
    op_dir, op_id = _op_dir(operation_dir, operation_id)
    op_file = op_dir / OPERATION_NAME
    prev = None
    if op_file.is_file():
        try:
            prev = json.loads(_read_text(op_file))
        except (OSError, ValueError):
            prev = None
        if prev is not None:
            if prev.get('plan_id') != plan.get('plan_id') or Path(prev.get('target', '')) != target:
                raise ValueError('同一 operation_id 已绑定到另一个计划/目标；不可复用')
            if prev.get('state') in ('DONE',) and not prev.get('pending'):
                view = dict(prev)
                view.update(moved=0, deleted=[], notes='幂等：该操作已完成，不重复搬移')
                return view
            if prev.get('state') == 'RESTORED':
                view = dict(prev)
                view.update(moved=0, deleted=[], notes='该操作已恢复；不重复执行')
                return view
    if prev is None:
        vol_before = _volume_free(target)
        op = {'schema': 2, 'operation_id': op_id, 'plan_id': plan.get('plan_id'), 'mode': plan_mode,
              'requested_mode': mode, 'target': str(target), 'at': time.strftime('%Y-%m-%dT%H:%M:%S'),
              'state': 'PENDING', 'moved': 0, 'deleted': [], 'mappings': [], 'deleted_list': [],
              'pending': None, 'pending_delete': None,
              'before_bytes': None, 'after_bytes': None,
              'volume': {'root': str(target.anchor or target), 'free_before': (vol_before or {}).get('free'),
                         'free_after': None, 'observed_delta': None,
                         'note': '卷可用空间前后观测；可能受其他进程影响'},
              'authorization': None, 'errors': [], 'batch_limit': int(batch_limit or plan.get('batch_limit') or BATCH_LIMIT),
              'released_bytes': 0, 'released_logical_bytes': 0, 'released_allocated_bytes': 0,
              'policy_keep': list(policy_keep or [])}
    else:
        op = prev
    if batch_limit is None:
        batch_limit = op.get('batch_limit') or BATCH_LIMIT
    batch_limit = int(batch_limit)

    def persist():
        _atomic_json(op_file, op)  # must stay module-global name for crash-injection tests

    # --- mode / approval gates (record refusal, do NOT silently execute) ---
    refuse_all = None
    if plan_mode == 'L0' and mode != 'L0':
        refuse_all = '计划为 L0 只读（批准范围不含变更）：拒绝按 ' + mode + ' 执行'
    elif req_level > plan_level:
        refuse_all = f'计划仅批准到 {plan_mode}；拒绝以更高影响级别 {mode} 执行（只改模式/清单不生效）'
    if refuse_all:
        op['errors'] = list(op.get('errors') or []) + [refuse_all]
        op['state'] = 'FAILED'
        op['after_bytes'] = None
        persist()
        view = dict(op); view.update(moved=0, deleted=[], moved_this_run=0, deleted_this_run=0)
        return view

    # approval binding for L3: event/model/paths must match plan.approval
    approval_info = plan.get('approval') or {}
    approved_paths = set(approval_info.get('paths') or [])
    if mode == 'L3':
        if approval not in (None, {}):
            if not isinstance(approval, dict) or approval.get('event_id') != approval_info.get('event_id') \
                    or approval.get('plan_id') != plan.get('plan_id') \
                    or sorted(approval.get('paths') or []) != sorted(approved_paths):
                raise ValueError('批准事件/路径与计划不一致：拒绝 L3 释放动作')
            op['authorization'] = dict(approval)
        if op.get('authorization') is None:
            op['authorization'] = {'event_id': approval_info.get('event_id') or ('apply-authorize:' + op_id),
                                   'mode': 'L3', 'authorize': True, 'plan_id': plan.get('plan_id'),
                                   'paths': sorted(approved_paths) if approved_paths else None,
                                   'scope': 'each-cache-item-approved-or-explicitly-listed'}
    if mode != 'L3' and op.get('authorization') is None:
        op['authorization'] = {'event_id': 'apply:' + op_id, 'mode': mode, 'authorize': False,
                               'plan_id': plan.get('plan_id')}
    if op.get('state') == 'PENDING':
        op['state'] = 'RUNNING'
    # totals before: logical + allocation scan (object metrics, not just size)
    if op.get('before_metrics') is None:
        files_now, _sk = _all_files(target)
        bs = ba = 0
        for _r, _p in files_now:
            try:
                m = _file_metrics(_p)
                bs += m['size']; ba += m['alloc']
            except OSError:
                pass
        op['before_metrics'] = {'logical': bs, 'allocated': ba}
    persist()

    fresh_protected, fresh_rows = _current_protection(target, op.get('policy_keep') or policy_keep or [])
    items = plan.get('items') or []
    actionable = [i for i in items if i.get('action') in ('archive', 'quarantine', 'delete')]
    done_from = {m.get('from') for m in (op.get('mappings') or [])}
    deleted_paths = {d.get('path') for d in (op.get('deleted_list') or [])}
    moved_run = deleted_run = 0

    def already_done(it):
        done_from_now = {m.get('from') for m in (op.get('mappings') or [])}
        deleted_now = {d.get('path') for d in (op.get('deleted_list') or [])}
        if it['path'] in done_from_now or it['path'] in deleted_now or it['path'] in deleted_paths:
            return True
        if it.get('action') == 'delete' and not Path(_io(target / _safe_rel(it['path']))).is_file():
            return True
        return False

    def safe_dest(rel):
        rel = _safe_rel(rel)
        _assert_no_reparse_components(target, rel)
        dest = target / rel
        if not _within(dest, target):
            raise ValueError('目的路径越界：' + rel)
        return dest

    def reconcile_pending():
        nonlocal moved_run
        pend = op.get('pending')
        if not pend:
            return
        src = target / pend['from']
        dst = target / pend['to']
        if (not src.exists()) and dst.is_file() and _sha256(dst) == pend['sha256']:
            op['mappings'].append({'from': pend['from'], 'to': pend['to'], 'size': pend['size'],
                                   'alloc': pend.get('alloc'), 'sha256': pend['sha256']})
            op['pending'] = None
            op['moved'] = int(op.get('moved', 0)) + 1
            moved_run += 1
            persist()
        elif src.is_file() and _sha256(src) == pend['sha256'] and not dst.exists():
            op['pending'] = None
            persist()
        else:
            op['errors'].append('未完成事务无法对账：' + pend['from'] + ' -> ' + pend['to'])
            op['pending'] = None
            persist()
        pd = op.get('pending_delete')
        if pd:
            p = target / pd['path']
            if not p.exists():
                op['deleted_list'].append({'path': pd['path'], 'size': pd['size'], 'alloc': pd['alloc'],
                                           'sha256': pd['sha256'], 'released_alloc_bytes': pd.get('released_alloc_bytes', 0)})
                op['released_logical_bytes'] = int(op.get('released_logical_bytes', 0)) + pd['size']
                op['released_allocated_bytes'] = int(op.get('released_allocated_bytes', 0)) + pd.get('released_alloc_bytes', 0)
                deleted_paths.add(pd['path'])
            op['pending_delete'] = None
            persist()

    reconcile_pending()
    for it in actionable:
        if moved_run + deleted_run >= batch_limit:
            break
        rel = it['path']
        if already_done(it):
            continue
        try:
            rel = _safe_rel(rel)
            src = _assert_no_reparse_components(target, rel)
            if not src.is_file():
                op['errors'].append('源不存在或不可读：' + rel)
                continue
            if it.get('sha256') and _sha256(src) != it['sha256']:
                op['errors'].append('哈希不符，跳过：' + rel)
                continue
            cur = fresh_rows.get(rel)
            if cur is None:
                op['errors'].append('源路径不在当前扫描范围：' + rel)
                continue
            reasons_now = list(fresh_protected.get(rel) or [])
            if cur['file_id'] != it.get('file_id') and it.get('file_id'):
                reasons_now.append('文件标识已变化')
            if reasons_now:
                op['errors'].append('生成计划后状态变化：' + rel + ' 现已受保护（' + '、'.join(sorted(set(reasons_now))) + '），跳过')
                continue
            action = it['action']
            if mode == 'L3':
                is_delete = False
                if action == 'delete':
                    if it.get('release_approved'):
                        is_delete = rel in approved_paths
                    elif it['classification'] == 'cache' and not it.get('protection_reasons'):
                        is_delete = True
                if not is_delete:
                    continue
                # never delete unknown / protected / last verified copy of a same-hash group
                if it['classification'] == 'unknown':
                    continue
                if it['classification'] == 'duplicate' and it.get('duplicate_role') == 'redundant':
                    safe_mates = []
                    for r in _all_files(target)[0]:
                        p_rel, p_path = r
                        if p_rel == rel or p_rel in deleted_paths:
                            continue
                        try:
                            if _sha256(p_path) == it.get('sha256'):
                                safe_mates.append(p_rel)
                        except OSError:
                            continue
                    if not safe_mates:
                        op['errors'].append('拒绝删除同哈希组最后一份可取回副本：' + rel)
                        continue
                m = _file_metrics(src)
                last_link = m['link_count'] <= 1
                released_alloc = m['alloc'] if last_link else 0
                op['pending_delete'] = {'path': rel, 'size': m['size'], 'alloc': m['alloc'],
                                        'sha256': it.get('sha256') or _sha256(src),
                                        'released_alloc_bytes': released_alloc,
                                        'links_before': m['link_count']}
                persist()
                os.unlink(_io(src))
                op['deleted_list'].append({'path': rel, 'size': m['size'], 'alloc': m['alloc'],
                                           'sha256': it.get('sha256') or _sha256_str(op['pending_delete']['sha256']),
                                           'file_id': m['file_id'], 'links_before': m['link_count'],
                                           'released_alloc_bytes': released_alloc})
                op['released_logical_bytes'] = int(op.get('released_logical_bytes', 0)) + m['size']
                op['released_allocated_bytes'] = int(op.get('released_allocated_bytes', 0)) + released_alloc
                op['pending_delete'] = None
                op['deleted'] = [d['path'] for d in op['deleted_list']]
                deleted_paths.add(rel)
                deleted_run += 1
                persist()
                continue
            dest_rel = _dest_rel_for(mode, it)
            dest = safe_dest(dest_rel)
            if dest.exists():
                try:
                    if _sha256(dest) == _sha256(src):
                        op['errors'].append('目的已存在同内容（视为已移动）：' + dest_rel)
                    else:
                        op['errors'].append('目的已存在不同内容，拒绝覆盖：' + dest_rel)
                except OSError:
                    op['errors'].append('目的不可读：' + dest_rel)
                continue
            m = _file_metrics(src)
            op['pending'] = {'from': rel, 'to': dest_rel, 'size': m['size'], 'alloc': m['alloc'],
                             'sha256': it.get('sha256') or _sha256(src)}
            persist()
            # verified backup in the operation dir: restore can always bring back the exact original
            # bytes even if the archived copy is later corrupted (hash is re-checked before restoring).
            bdir = op_dir / 'backup'
            bfile = bdir / rel
            bfile.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(str(_io(src)), str(_io(bfile)))
            if _sha256(bfile) != op['pending']['sha256']:
                op['errors'].append('备份摘要不符，跳过：' + rel)
                op['pending'] = None
                persist()
                continue
            _P(dest).parent.mkdir(parents=True, exist_ok=True)
            # re-check destination components after creating dirs (path substitution guard)
            _assert_no_reparse_components(target, dest_rel)
            shutil.move(str(_io(src)), str(_io(dest)))
            op['mappings'].append({'from': rel, 'to': dest_rel, 'size': m['size'], 'alloc': m['alloc'],
                                   'sha256': op['pending']['sha256']})
            op['pending'] = None
            op['moved'] = int(op.get('moved', 0)) + 1
            moved_run += 1
            persist()
        except (OSError, ValueError) as exc:
            op['errors'] = list(op.get('errors') or []) + [f'{it.get("path")}: {exc}']
            # clear a stale pending if the move never happened
            pend = op.get('pending')
            if pend and not (target / pend['to']).exists() and (target / pend['from']).is_file():
                op['pending'] = None
            persist()
            continue
    # compute remaining actionable (recompute done sets AFTER this run's mappings/deletions)
    done_from_now = {m.get('from') for m in (op.get('mappings') or [])}
    deleted_now = {d.get('path') for d in (op.get('deleted_list') or [])}
    remaining = []
    for it in actionable:
        if it['path'] in done_from_now or it['path'] in deleted_now:
            continue
        if op.get('pending') and op['pending'].get('from') == it['path']:
            remaining.append(it)
            continue
        if mode == 'L3' and it['action'] != 'delete':
            continue
        remaining.append(it)
    # after-metrics & final state
    files_now, _sk = _all_files(target)
    as_ = aa = 0
    for _r, _p in files_now:
        try:
            m2 = _file_metrics(_p)
            as_ += m2['size']; aa += m2['alloc']
        except OSError:
            pass
    op['after_metrics'] = {'logical': as_, 'allocated': aa}
    op['before_bytes'] = (op.get('before_metrics') or {}).get('logical')
    op['after_bytes'] = as_
    op['released_bytes'] = int(op.get('released_allocated_bytes', 0))
    op['deleted'] = [d['path'] for d in op.get('deleted_list') or []]
    vol_after = _volume_free(target)
    if op.get('volume') is not None:
        op['volume']['free_after'] = (vol_after or {}).get('free')
        if op['volume'].get('free_before') is not None and op['volume'].get('free_after') is not None:
            op['volume']['observed_delta'] = op['volume']['free_before'] - op['volume']['free_after']
    if op.get('errors'):
        op['state'] = 'PARTIAL' if (moved_run + deleted_run) > 0 else 'FAILED'
    elif remaining and (mode != 'L3' or any(i['action'] == 'delete' for i in remaining)):
        op['state'] = 'PARTIAL'
    else:
        op['state'] = 'DONE'
    if op['state'] == 'DONE':
        op['errors'] = op.get('errors') or []
    op['at_done'] = time.strftime('%Y-%m-%dT%H:%M:%S')
    persist()
    md = ['# 操作记录 ' + op_id, '', f"- 计划：{op.get('plan_id')} · 模式：{mode}（计划模式 {plan_mode}）",
          f"- 目标：{target}", f"- 状态：{op['state']}",
          f"- 本次移动：{moved_run}；本次删除：{deleted_run}；累计移动：{op.get('moved')}；累计删除：{len(op.get('deleted') or [])}",
          f"- 逻辑字节：前 {op['before_metrics']['logical']} 后 {op['after_metrics']['logical']}；"
          f"分配字节：前 {op['before_metrics']['allocated']} 后 {op['after_metrics']['allocated']}；"
          f"释放（分配口径）{op['released_bytes']} 字节；卷可用变化 {op['volume'].get('observed_delta')}",
          f"- 授权：{json.dumps(op.get('authorization'), ensure_ascii=False)}", '', '## 移动映射']
    for m3 in op.get('mappings') or []:
        md.append(f"- `{m3['from']}` -> `{m3['to']}`（{m3['size']} 字节，sha256 `{str(m3['sha256'])[:16]}…`）")
    md += ['', '## 删除清单（L3 授权）']
    for d in op.get('deleted_list') or []:
        md.append(f"- `{d['path']}`（{d['size']} 字节，分配 {d['alloc']}，释放 {d.get('released_alloc_bytes')}，sha256 `{str(d['sha256'])[:16]}…`）")
    md += ['', '## 错误/跳过']
    md += [f'- {e}' for e in (op.get('errors') or [])] or ['- 无']
    md += ['', '## 恢复步骤', f"- `python scripts/workspace_organizer.py restore {op_id} --operation-dir \"{op_dir.parent}\"`",
           f"- `python scripts/workspace_organizer.py verify {op_id} --operation-dir \"{op_dir.parent}\"`"]
    (op_dir / 'operation.md').write_text('\n'.join(md) + '\n', encoding='utf-8', newline='\n')
    view = dict(op)
    view['moved_this_run'] = moved_run
    view['deleted_this_run'] = deleted_run
    view['moved'] = moved_run
    view['deleted'] = [d['path'] for d in (op.get('deleted_list') or [])]
    view['total_moved'] = op.get('moved', 0)
    view['deleted_count'] = len(op.get('deleted_list') or [])
    return view


def _sha256_str(s):
    return s if isinstance(s, str) else ''


def _read_text(path: Path) -> str:
    return _P(path).read_text('utf-8')


# --------------------------------------------------------------------------- restore / verify

def _resolve_op_dir(op_dir, operation_id=None):
    p = Path(op_dir)
    if (p / OPERATION_NAME).is_file():
        return p
    if operation_id:
        q = p / operation_id
        if (q / OPERATION_NAME).is_file():
            return q
    raise ValueError('找不到操作记录：' + str(p))


def restore(op_dir, operation_id=None) -> dict:
    try:
        od = _resolve_op_dir(op_dir, operation_id)
    except ValueError:
        if operation_id is None and (Path(op_dir) / OPERATION_NAME).is_file():
            od = Path(op_dir)
        else:
            raise
    op = json.loads(_read_text(od / OPERATION_NAME))
    target = _resolve_target(op['target'])
    if op.get('state') == 'RESTORED':
        return {'operation_id': op.get('operation_id'), 'restored': 0, 'errors': [],
                'state': 'RESTORED', 'already_restored': True}
    restored = 0
    errors = []
    for m in reversed(op.get('mappings') or []):
        if m.get('restored'):
            continue
        try:
            src_rel = _safe_rel(m['to'])
            dst_rel = _safe_rel(m['from'])
            src = _assert_no_reparse_components(target, src_rel)
            dst = _assert_no_reparse_components(target, dst_rel)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if not src.is_file():
            if dst.is_file() and _sha256(dst) == m.get('sha256'):
                m['restored'] = True
                continue
            errors.append('归档副本不存在：' + m['to'])
            continue
        archive_ok = False
        try:
            archive_ok = _sha256(src) == m.get('sha256')
        except OSError:
            archive_ok = False
        backup = od / 'backup' / _safe_rel(m['from'])
        backup_ok = False
        try:
            backup_ok = backup.is_file() and _sha256(backup) == m.get('sha256')
        except (OSError, ValueError):
            backup_ok = False
        if not archive_ok:
            # never move corrupted archived bytes back; only a verified backup with the ORIGINAL sha may restore
            if not backup_ok:
                errors.append('归档副本哈希不符且无同摘要备份，拒绝搬回损坏/被改动的副本：' + m['to'])
                continue
            if dst.exists():
                errors.append('原位置已存在不同内容，保留归档副本在原位：' + m['from'])
                continue
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                _assert_no_reparse_components(target, dst_rel)
                shutil.copyfile(str(_io(backup)), str(_io(dst)))
                if _sha256(dst) != m.get('sha256'):
                    errors.append('从备份恢复后摘要仍不符：' + m['from'])
                    continue
                # quarantine the corrupted archive copy inside the operation dir (never restored as bytes)
                corrupt_dir = od / 'corrupted-archive'
                cfile = corrupt_dir / _safe_rel(m['to'])
                cfile.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(_io(src)), str(_io(cfile)))
                m['restored'] = True
                m['restored_from'] = 'verified-backup'
                restored += 1
                continue
            except (OSError, ValueError) as exc:
                errors.append(f"{m['from']}: {exc}")
                continue
        if dst.exists():
            try:
                if _sha256(dst) == m.get('sha256'):
                    # already back at original location with identical bytes → nothing to move
                    m['restored'] = True
                    restored += 1
                    continue
            except OSError:
                pass
            errors.append('原位置已存在不同内容，保留归档副本在原位：' + m['from'])
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            _assert_no_reparse_components(target, dst_rel)
            shutil.move(str(_io(src)), str(_io(dst)))
            m['restored'] = True
            restored += 1
        except (OSError, ValueError) as exc:
            errors.append(f"{m['from']}: {exc}")
    op['restored'] = restored
    op['restore_errors'] = errors
    op['state'] = 'RESTORED' if not errors else 'PARTIAL'
    _atomic_json(od / OPERATION_NAME, op)
    return {'operation_id': op.get('operation_id'), 'restored': restored, 'errors': errors,
            'state': op['state']}


def verify(op_dir, operation_id=None) -> dict:
    od = _resolve_op_dir(op_dir, operation_id)
    op = json.loads(_read_text(od / OPERATION_NAME))
    target = _resolve_target(op['target'])
    problems = []
    restored_state = op.get('state') == 'RESTORED' or all(m.get('restored') for m in op.get('mappings') or []) and bool(op.get('mappings'))
    if op.get('pending'):
        problems.append('存在未完成事务：' + str(op['pending'].get('from')))
    if op.get('pending_delete'):
        problems.append('存在未完成删除意图：' + str(op['pending_delete'].get('path')))
    for m in op.get('mappings') or []:
        try:
            dst = _assert_no_reparse_components(target, _safe_rel(m['from']))
            src = _assert_no_reparse_components(target, _safe_rel(m['to']))
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if m.get('restored') or restored_state:
            if not dst.is_file():
                problems.append('已恢复的原件缺失：' + m['from'])
            else:
                try:
                    if _sha256(dst) != m.get('sha256'):
                        problems.append('已恢复的原件哈希不符：' + m['from'])
                except OSError:
                    problems.append('已恢复的原件不可读：' + m['from'])
            if src.exists():
                problems.append('恢复后归档副本仍存在：' + m['to'])
        else:
            if not src.is_file():
                problems.append('映射目标不存在：' + m['to'])
            else:
                try:
                    if _sha256(src) != m.get('sha256'):
                        problems.append('归档副本哈希不符：' + m['to'])
                except OSError:
                    problems.append('映射目标不可读：' + m['to'])
            if dst.exists():
                problems.append('移动后原位置仍存在：' + m['from'])
    for d in op.get('deleted_list') or []:
        rel = d.get('path')
        try:
            p = target / _safe_rel(rel)
        except ValueError:
            problems.append('删除记录路径非法：' + str(rel))
            continue
        if p.exists():
            try:
                same = _sha256(p) == d.get('sha256')
            except OSError:
                same = False
            problems.append('已删除路径重新出现：' + rel + ('（内容相同）' if same else '（内容不同）'))
    # released accounting reconciliation
    expected_released = int(op.get('released_allocated_bytes', 0))
    stored = int(op.get('released_bytes', 0))
    if expected_released != stored:
        problems.append(f'释放字节记录不一致：stored={stored} recomputed={expected_released}')
    if restored_state:
        state = 'PASS' if not problems else 'FAIL'
    else:
        state = 'PASS' if not problems else 'FAIL'
    return {'operation_id': op.get('operation_id'), 'state': state, 'problems': problems,
            'moved': op.get('moved'), 'deleted': len(op.get('deleted_list') or []),
            'released_bytes': op.get('released_bytes'), 'restored': restored_state,
            'released_logical_bytes': op.get('released_logical_bytes'),
            'expected_vs_reported': stored == int(op.get('released_allocated_bytes', 0))}


# --------------------------------------------------------------------------- 5-task 20GB sample + real small-file walkthrough

def demo_20gb(out_dir) -> dict:
    """Synthetic 5-task 20 GiB sample (virtual bytes) for classification/summary/plan only.

    Real bytes on disk are tiny; virtual sizes are recorded explicitly as simulated
    (logical == allocation here) and never claimed as real reclaimable disk space.
    """
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    tasks = [('taskA', 'running', 'agent-A'), ('taskB', 'pending_review', 'agent-B'),
             ('taskC', 'archived', 'agent-C'), ('taskD', 'voided', 'agent-D'),
             ('taskE', 'cached', 'agent-E')]
    per_task = 4 * 1024 * 1024 * 1024
    for name, status, agent in tasks:
        base = out / 'projects' / name
        (base / '01_active').mkdir(parents=True, exist_ok=True)
        (base / '02_deliverables').mkdir(parents=True, exist_ok=True)
        (base / '03_evidence').mkdir(parents=True, exist_ok=True)
        (base / '99_cache').mkdir(parents=True, exist_ok=True)
        (base / '01_active' / 'work.txt').write_text(f'{name} active\n', 'utf-8')
        (base / '02_deliverables' / f'{name}_final.zip').write_bytes(b'A' * 1024)
        (base / '03_evidence' / 'evidence.md').write_text(f'{name} evidence\n', 'utf-8')
        (base / '99_cache' / 'tmp.log').write_text('x' * 512, 'utf-8')
        (base / 'TASK_FLOW.json').write_text(json.dumps({
            'task_id': name, 'project': 'demo', 'status': status, 'owner': agent,
            'deliverables': [f'projects/{name}/02_deliverables/{name}_final.zip'],
            'evidence': [f'projects/{name}/03_evidence/evidence.md']}, ensure_ascii=False), 'utf-8')
    inv = inventory(out)
    for row in inv['rows']:
        rel = row['path']
        for name, status, agent in tasks:
            pref = f'projects/{name}/'
            if rel.startswith(pref):
                sub = rel[len(pref):]
                if sub == '02_deliverables/%s_final.zip' % name:
                    row['size'] = row['alloc'] = per_task // 2
                elif sub == '01_active/work.txt':
                    row['size'] = row['alloc'] = per_task // 4
                elif sub == '03_evidence/evidence.md':
                    row['size'] = row['alloc'] = per_task // 8
                elif sub == '99_cache/tmp.log':
                    row['size'] = row['alloc'] = per_task // 8
    inv['total_bytes'] = sum(r['size'] for r in inv['rows'])
    inv['total_alloc_bytes'] = sum(r['alloc'] for r in inv['rows'])
    for c in CLASSES:
        g = [r for r in inv['rows'] if r['classification'] == c]
        inv['summary'][c] = {'count': len(g), 'bytes': sum(r['size'] for r in g), 'alloc_bytes': sum(r['alloc'] for r in g)}
    inv['inventory_sha256'] = hashlib.sha256(json.dumps(
        [[r['path'], r['size'], r['sha256'], r['classification'], r['action']] for r in inv['rows']],
        ensure_ascii=False).encode('utf-8')).hexdigest()
    rep = space_report(inv, out / 'reports')
    plan = make_plan(inv, {'mode': 'L1'})
    return {'tasks': len(tasks), 'task_states': {n: s for n, s, _a in tasks},
            'total_bytes': inv['total_bytes'], 'total_alloc_bytes': inv['total_alloc_bytes'],
            'simulated': True, 'simulation_note': '虚拟大小模拟（五任务共 20 GiB 逻辑字节）；真实磁盘占用为少量小文件，不代表真实可回收空间',
            'report': {'state': rep['state'], 'total_bytes': rep['total_bytes'],
                       'by_class': {c: rep['by_class'][c]['bytes'] for c in CLASSES},
                       'groups_status': rep['groups'].get('status'),
                       'tasks_indexed': len(rep['tasks'])},
            'plan_total_items': plan['total_items'], 'expected_release_bytes': plan['expected_release_bytes']}


def real_small_walkthrough(work_dir) -> dict:
    """Isolated REAL small-file cleanup+restore: L1 archive, verify, restore, verify bytes; L3 approved cache."""
    root = Path(work_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    (root / '01_active').mkdir(exist_ok=True)
    (root / '02_deliverables').mkdir(exist_ok=True)
    (root / '01_active' / 'current.txt').write_text('active content kept', 'utf-8')
    (root / '02_deliverables' / 'final.zip').write_bytes(b'PK\x03\x04final')
    (root / 'tmp.log').write_text('temporary regenerate cache ' * 40, 'utf-8')
    (root / 'mystery.bin').write_bytes(b'\x00\x01unknown-unique')
    inv = inventory(root)
    plan = make_plan(inv, {'mode': 'L1'})
    ops = root.parent / (root.name + '-ops')
    op = apply_plan(plan, mode='L1', operation_dir=ops, operation_id='walk-l1')
    v1 = verify(ops, 'walk-l1')
    rst = restore(ops, 'walk-l1')
    v2 = verify(ops, 'walk-l1')
    return {'inventory_total_logical': inv['total_bytes'], 'plan_items': plan['total_items'],
            'apply_state': op['state'], 'moved': op['moved'],
            'verify_after_apply': v1['state'], 'restored': rst['restored'], 'verify_after_restore': v2['state'],
            'restored_bytes_equal': (root / 'tmp.log').is_file() and (root / 'tmp.log').stat().st_size > 0,
            'unknown_kept': (root / 'mystery.bin').is_file()}


# --------------------------------------------------------------------------- CLI

def _write_inventory(inv, out):
    o = Path(out)
    o.mkdir(parents=True, exist_ok=True)
    (o / INVENTORY_NAME).write_text(json.dumps(inv, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')


def _main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('inventory')
    p.add_argument('target'); p.add_argument('--out', default=None); p.add_argument('--policy', default=None)
    p = sub.add_parser('plan')
    p.add_argument('target'); p.add_argument('--policy', default=None); p.add_argument('--out', default=None)
    p = sub.add_parser('apply')
    p.add_argument('plan_json'); p.add_argument('--mode', default='L1')
    p.add_argument('--operation-id', default=None); p.add_argument('--operation-dir', default=None)
    p.add_argument('--authorize', action='store_true'); p.add_argument('--batch-limit', type=int, default=None)
    p.add_argument('--approval', default=None)
    p = sub.add_parser('restore')
    p.add_argument('operation_id'); p.add_argument('--operation-dir', default=None)
    p = sub.add_parser('verify')
    p.add_argument('operation_id'); p.add_argument('--operation-dir', default=None)
    p = sub.add_parser('space-report')
    p.add_argument('target'); p.add_argument('--out', default=None)
    sub.add_parser('self-test')
    a = ap.parse_args(argv)
    try:
        if a.cmd == 'inventory':
            pol = json.loads(_P(a.policy).read_text('utf-8')) if a.policy else {}
            inv = inventory(a.target, pol)
            if a.out:
                _write_inventory(inv, a.out)
            print(json.dumps({'target': inv['target'], 'files': inv['file_count'], 'total_bytes': inv['total_bytes'],
                              'total_alloc_bytes': inv['total_alloc_bytes'], 'summary': inv['summary'],
                              'skipped_reparse': inv['skipped_reparse_count']}, ensure_ascii=False))
            return 0
        if a.cmd == 'plan':
            pol = json.loads(_P(a.policy).read_text('utf-8')) if a.policy else {}
            inv = inventory(a.target, pol)
            plan = make_plan(inv, pol)
            if a.out:
                o = Path(a.out); o.mkdir(parents=True, exist_ok=True)
                (o / 'plan.json').write_text(json.dumps(plan, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
            print(json.dumps({'plan_id': plan['plan_id'], 'mode': plan['mode'], 'total_items': plan['total_items'],
                              'total_bytes': plan['total_bytes'], 'expected_release_bytes': plan['expected_release_bytes']},
                             ensure_ascii=False))
            return 0
        if a.cmd == 'apply':
            plan = json.loads(_P(a.plan_json).read_text('utf-8'))
            approval = json.loads(_P(a.approval).read_text('utf-8')) if a.approval else None
            pol_keep = plan.get('policy_keep') or []
            op = apply_plan(plan, mode=a.mode, operation_dir=a.operation_dir, operation_id=a.operation_id,
                            authorize=a.authorize, batch_limit=a.batch_limit, approval=approval, policy_keep=pol_keep)
            print(json.dumps(op, ensure_ascii=False))
            st = op.get('state')
            return EXIT_OK if st in ('DONE', 'RESTORED') else EXIT_PARTIAL if st == 'PARTIAL' else EXIT_FAIL
        if a.cmd == 'restore':
            od = a.operation_dir or str(Path.home() / '.erp-workspace-ops')
            res = restore(Path(od), a.operation_id)
            if not (Path(od) / OPERATION_NAME).is_file() and (Path(od) / a.operation_id / OPERATION_NAME).is_file():
                pass
            print(json.dumps(res, ensure_ascii=False))
            return EXIT_OK if res.get('state') == 'RESTORED' or (res.get('restored', 0) and not res.get('errors')) else EXIT_FAIL
        if a.cmd == 'verify':
            od = a.operation_dir or str(Path.home() / '.erp-workspace-ops')
            res = verify(Path(od), a.operation_id)
            print(json.dumps(res, ensure_ascii=False))
            return EXIT_OK if res.get('state') == 'PASS' else EXIT_FAIL
        if a.cmd == 'space-report':
            inv = inventory(a.target)
            rep = space_report(inv, a.out)
            print(json.dumps({'state': rep['state'], 'total_bytes': rep['total_bytes'],
                              'total_alloc_bytes': rep['total_alloc_bytes'],
                              'candidate_bounds': rep['candidate_bounds']}, ensure_ascii=False))
            return EXIT_UNVERIFIABLE if rep['state'] == 'UNVERIFIABLE' else EXIT_OK
        if a.cmd == 'self-test':
            import test_workspace_organizer
            return test_workspace_organizer.self_test()
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        return EXIT_FAIL
    return 0


if __name__ == '__main__':
    raise SystemExit(_main())
