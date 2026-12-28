#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Safely merge or remove protocol global hooks in WorkBuddy / CodeBuddy user settings files.

Managed entries are identified by command argv shape (python executable + hooks.py script
+ explicit ``--hook`` and ``--erp-hook`` flags), never by loose substring mention. All other
hooks, matchers, events (including user ``[]`` empty events) and top-level settings are kept.
When ``settings_path`` is omitted, targets WorkBuddy desktop's user settings
(~/.workbuddy/settings.json) and CodeBuddy CLI's (~/.codebuddy/settings.json); passing an
explicit ``settings_path`` touches only that file.

Multi-target transactions plan both files fully in memory first (JSON, shapes, merge result),
then write settings, backups and small state sidecars with rollback on any failure. If a file
was not edited by the user after install, uninstall restores the exact original bytes (BOM,
line endings, key order, original ``hooks`` null/absent/empty shape); if the user edited the
settings afterwards, uninstall only reverses the managed ERP entries and preserves user edits.
Pure standard library.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

PRETOOL_MATCHER = '^(Write|Edit|MultiEdit|NotebookEdit|NotebookWrite|Task|Agent|write_to_file|replace_in_file|task)$'
EVENTS = ('Stop', 'PreToolUse')
_PYTHON_EXE_RE = re.compile(r'^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$', re.IGNORECASE)


def default_settings_path() -> Path:
    """Primary user settings file for WorkBuddy desktop (5.x sets CODEBUDDY_CONFIG_DIR=~/.workbuddy)."""
    return Path.home() / '.workbuddy' / 'settings.json'


def default_settings_paths() -> list[Path]:
    """All user-level settings files used by WorkBuddy desktop and CodeBuddy CLI."""
    candidates = [Path.home() / '.workbuddy' / 'settings.json', Path.home() / '.codebuddy' / 'settings.json']
    out = []
    for p in candidates:
        if p not in out:
            out.append(p)
    return out


def _hook_command(scripts_dir: Path) -> str:
    scripts_dir = Path(scripts_dir).resolve()
    cmd = [Path(sys.executable).resolve().as_posix(), '-B', '-X', 'utf8',
           (scripts_dir / 'hooks.py').as_posix(), '--hook', '--erp-hook', '--hook-host', 'ide']
    return subprocess.list2cmdline(cmd) if os.name == 'nt' else shlex.join(cmd)


def _split_command(command: str) -> list[str]:
    if not isinstance(command, str) or not command.strip():
        return []
    try:
        raw_tokens = shlex.split(command, posix=False)
    except ValueError:
        return []
    tokens = []
    for tok in raw_tokens:
        if len(tok) >= 2 and tok.startswith('"') and tok.endswith('"'):
            tok = tok[1:-1]
        tokens.append(tok)
    return tokens


def _command_script_info(command: str):
    """Return (script_index, script_token, tail_flags) for a python hooks.py invocation, else None."""
    tokens = _split_command(command)
    if not tokens:
        return None
    exe_name = tokens[0].replace('\\', '/').rsplit('/', 1)[-1]
    if not _PYTHON_EXE_RE.match(exe_name):
        return None
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in ('-X', '-W'):
            i += 2
            continue
        if tok.startswith('-'):
            i += 1
            continue
        script_name = tok.replace('\\', '/').rsplit('/', 1)[-1]
        if script_name.lower() != 'hooks.py':
            return None
        tail = tokens[i + 1:]
        return i, tok, tail
    return None


def _is_ours(hook) -> bool:
    if not isinstance(hook, dict) or not isinstance(hook.get('command'), str):
        return False
    info = _command_script_info(hook['command'])
    if info is None:
        return False
    _idx, _script, tail = info
    return '--erp-hook' in tail and '--hook' in tail


def _script_path_from_command(command: str) -> Path | None:
    info = _command_script_info(command)
    if info is None:
        return None
    return Path(info[1])


def _target_groups(scripts_dir: Path) -> dict:
    cmd = _hook_command(scripts_dir)
    return {
        'Stop': [{'hooks': [{'type': 'command', 'command': cmd, 'timeout': 30}]}],
        'PreToolUse': [{'matcher': PRETOOL_MATCHER,
                        'hooks': [{'type': 'command', 'command': cmd, 'timeout': 30}]}],
    }


def _load(path: Path):
    """Return (data_or_None, raw_bytes_or_None). Raise ValueError on invalid existing file."""
    path = Path(path)
    if not path.exists():
        return None, None
    raw = path.read_bytes()
    try:
        text = raw.decode('utf-8-sig')
        data = json.loads(text)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f'settings.json 不是合法 UTF-8 JSON，拒绝覆盖：{path}（{exc}）')
    if not isinstance(data, dict):
        raise ValueError(f'settings.json 顶层必须是对象（dict），拒绝覆盖：{path}')
    if 'hooks' in data and data['hooks'] is not None and not isinstance(data['hooks'], dict):
        raise ValueError(f'settings.json 的 hooks 字段必须是对象，拒绝覆盖：{path}')
    return data, raw


def _atomic_replace(path: Path, raw: bytes) -> None:
    """Low-level atomic byte replacement; also used by rollback (not patched via _write_atomic)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix='.settings-', suffix='.tmp')
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _write_atomic(path: Path, raw: bytes) -> None:
    _atomic_replace(Path(path), raw)


def _backup(path: Path, raw: bytes) -> Path:
    digest = hashlib.sha256(raw).hexdigest()[:16]
    backup = path.parent / f'settings-backup-{digest}.json'
    if not backup.exists():
        _write_atomic(backup, raw)
    return backup


def _sha256_hex(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sidecar_path(path: Path) -> Path:
    path = Path(path)
    return path.parent / f'.erp-hook-state-{path.stem}.json'


def _load_sidecar(sidecar: Path):
    sidecar = Path(sidecar)
    if not sidecar.is_file():
        return None, None
    raw = sidecar.read_bytes()
    try:
        data = json.loads(raw.decode('utf-8-sig'))
    except (UnicodeDecodeError, ValueError):
        return None, raw
    return (data if isinstance(data, dict) else None), raw


def _hooks_shape(data: dict) -> str:
    if 'hooks' not in data:
        return 'absent'
    if data['hooks'] is None:
        return 'null'
    if isinstance(data['hooks'], dict) and not data['hooks']:
        return 'empty_dict'
    return 'object'


def _format_json(data: dict, reference_raw: bytes | None) -> bytes:
    bom = bool(reference_raw and reference_raw.startswith(b'\xef\xbb\xbf'))
    newline = '\r\n' if (reference_raw and b'\r\n' in reference_raw) else '\n'
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if newline != '\n':
        text = text.replace('\n', newline)
    out = text.encode('utf-8')
    return (b'\xef\xbb\xbf' + out) if bom else out


def _strip_ours(hooks: dict, drop_empty_events: bool = False) -> dict:
    if hooks is None:
        return {}
    if not isinstance(hooks, dict):
        raise ValueError('hooks 必须是对象，拒绝修改')
    result = copy.deepcopy(hooks)
    for name in list(result.keys()):
        groups = result[name]
        if not isinstance(groups, list):
            raise ValueError(f'hooks.{name} 必须是数组，拒绝修改')
        kept_groups = []
        for group in groups:
            if not isinstance(group, dict):
                kept_groups.append(group)
                continue
            items = group.get('hooks')
            if not isinstance(items, list):
                kept_groups.append(group)
                continue
            had_ours = any(_is_ours(h) for h in items)
            filtered = [h for h in items if not _is_ours(h)]
            # Only drop a group that became empty solely because our managed hooks were removed.
            # Pre-existing empty groups and empty user events are never removed unless asked.
            if filtered or not had_ours:
                g = dict(group)
                if 'hooks' in g or filtered:
                    g['hooks'] = filtered
                kept_groups.append(g)
        if drop_empty_events and not kept_groups:
            result.pop(name, None)
        else:
            result[name] = kept_groups
    return result


def _preflight_paths(paths: list[Path]) -> None:
    """Validate every target settings file and event-array shape before any disk writes."""
    for p in paths:
        data, _ = _load(Path(p))
        if data is not None:
            _strip_ours(data.get('hooks') or {}, drop_empty_events=False)


def _empty_plan(path: Path, state: str) -> dict:
    return {
        'path': Path(path), 'preflight_raw': None, 'sidecar_old_raw': None,
        'settings_write': False, 'settings_payload': None, 'settings_delete': False,
        'mode': 'uninstall', 'scripts_dir': None,
        'backup_path': None, 'backup_payload': None,
        'sidecar_path': _sidecar_path(path), 'sidecar_write': False, 'sidecar_payload': None,
        'sidecar_delete': False,
        'result': {'state': state, 'changed': False, 'path': str(path),
                   'events': [], 'backup': None},
    }


def _plan_install(path: Path, scripts_dir=None, dry_run=False) -> dict:
    path = Path(path)
    sdir = Path(scripts_dir) if scripts_dir is not None else Path(__file__).resolve().parent
    data, raw = _load(path)
    base = copy.deepcopy(data) if data is not None else {}
    hooks = _strip_ours(base.get('hooks') or {}, drop_empty_events=False)
    targets = _target_groups(sdir)
    for name in EVENTS:
        groups = hooks.get(name, [])
        if not isinstance(groups, list):
            raise ValueError(f'hooks.{name} 必须是数组，拒绝修改')
        hooks[name] = [*groups, *targets[name]]
    new_data = dict(base)
    new_data['hooks'] = hooks
    changed = new_data != data

    sidecar_path = _sidecar_path(path)
    sidecar_old, sidecar_old_raw = _load_sidecar(sidecar_path)
    plan = {
        'path': path, 'preflight_raw': raw, 'sidecar_old_raw': sidecar_old_raw,
        'settings_write': False, 'settings_payload': None, 'settings_delete': False,
        'mode': 'install', 'scripts_dir': str(sdir),
        'backup_path': None, 'backup_payload': None,
        'sidecar_path': sidecar_path, 'sidecar_write': False, 'sidecar_payload': None,
        'sidecar_delete': False,
        'result': {'state': 'dry-run' if dry_run and changed else ('unchanged' if not changed else 'installed'),
                   'changed': changed, 'path': str(path), 'events': list(EVENTS), 'backup': None},
    }
    if not changed:
        return plan

    payload = _format_json(new_data, raw)
    result_backup = None
    if not dry_run:
        backup_path = None
        if raw is not None:
            backup_path = path.parent / f'settings-backup-{_sha256_hex(raw)[:16]}.json'
            plan['backup_path'] = backup_path
            plan['backup_payload'] = raw
            result_backup = str(backup_path)

        orig_backup_str = None
        orig_shape = _hooks_shape(data or {})
        # Carry over the pristine baseline only while this file is still the exact output of our
        # previous install; otherwise treat the current content as the user's new baseline.
        if (sidecar_old and raw is not None
                and sidecar_old.get('last_written_sha256') == _sha256_hex(raw)):
            orig_backup_str = (str(sidecar_old['original_backup'])
                               if sidecar_old.get('original_backup') else None)
            orig_shape = str(sidecar_old.get('original_hooks_shape') or orig_shape)

        orig_existed = (raw is not None)
        orig_shape = _hooks_shape(data or {})
        orig_event_names = sorted((data.get('hooks') or {}).keys()) if isinstance((data or {}).get('hooks'), dict) else []
        pristine_backup = str(backup_path) if backup_path else None
        orig_backup_sha = _sha256_hex(raw) if raw is not None else None
        cur_is_clean_of_erp = (data is not None and (data.get('hooks') is None
                               or (isinstance(data.get('hooks'), dict)
                                   and _strip_ours(data.get('hooks') or {}, drop_empty_events=False) == (data.get('hooks') or {}))))
        user_replaced_clean = (sidecar_old is not None and raw is not None and cur_is_clean_of_erp
                               and sidecar_old.get('last_written_sha256') != _sha256_hex(raw))
        if sidecar_old and 'original_existed' in sidecar_old and not user_replaced_clean:
            orig_existed = bool(sidecar_old.get('original_existed'))
            pristine_backup = sidecar_old.get('original_backup') or None
            if pristine_backup:
                orig_backup_sha = sidecar_old.get('original_backup_sha256') or orig_backup_sha
            else:
                orig_backup_sha = None
            orig_shape = str(sidecar_old.get('original_hooks_shape') or orig_shape)
            names_old = sidecar_old.get('original_event_names')
            if isinstance(names_old, list):
                orig_event_names = [str(x) for x in names_old]
        elif sidecar_old and sidecar_old.get('last_written_sha256') == _sha256_hex(raw):
            pristine_backup = sidecar_old.get('original_backup') or pristine_backup
            orig_shape = str(sidecar_old.get('original_hooks_shape') or orig_shape)
        if sidecar_old is None or user_replaced_clean:
            baseline_dirty = False
        elif sidecar_old.get('last_written_sha256') != _sha256_hex(raw):
            # User edited settings between our previous install and this rebind/upgrade: mark dirty so
            # uninstall never blindly restores pre-edit original bytes over their edit.
            baseline_dirty = True
        else:
            baseline_dirty = bool(sidecar_old.get('baseline_dirty', False))
        meta = {
            'version': 1,
            'original_existed': bool(orig_existed),
            'original_backup': pristine_backup if orig_existed else None,
            'original_backup_sha256': orig_backup_sha if orig_existed else None,
            'original_hooks_shape': orig_shape,
            'original_event_names': orig_event_names,
            'baseline_dirty': bool(baseline_dirty),
            'last_written_sha256': _sha256_hex(payload),
        }
        plan['settings_write'] = True
        plan['settings_payload'] = payload
        plan['sidecar_write'] = True
        plan['sidecar_payload'] = (json.dumps(meta, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    plan['result']['backup'] = result_backup
    return plan


def _verified_backup_raw(sidecar, backup_file: Path):
    """Return verified original backup bytes, or None when missing, tampered, or unbound.

    A valid-JSON backup edited after install must never substitute arbitrary settings: its bytes
    must match the content-hash encoded in its filename (when present) and the SHA-256 recorded in
    the install sidecar, parse to a settings dict, and contain no managed ERP hooks.
    """
    backup_file = Path(backup_file)
    try:
        if not backup_file.is_file():
            return None
        cand = backup_file.read_bytes()
        cand_sha = _sha256_hex(cand)
        m = re.fullmatch(r'settings-backup-([0-9a-f]{16})\.json', backup_file.name)
        if m and cand_sha[:16] != m.group(1):
            return None
        exp_sha = sidecar.get('original_backup_sha256') if isinstance(sidecar, dict) else None
        if isinstance(exp_sha, str) and exp_sha and cand_sha != exp_sha:
            return None
        parsed = json.loads(cand.decode('utf-8-sig'))
        if not isinstance(parsed, dict):
            return None
        if 'hooks' in parsed and parsed['hooks'] is not None and not isinstance(parsed['hooks'], dict):
            return None
        if isinstance(parsed.get('hooks'), dict):
            if _strip_ours(parsed.get('hooks') or {}, drop_empty_events=False) != (parsed.get('hooks') or {}):
                return None
        return cand
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _orig_event_names(path: Path, sidecar, old_hooks: dict) -> list:
    if isinstance(sidecar, dict) and isinstance(sidecar.get('original_event_names'), list):
        return [str(x) for x in sidecar['original_event_names']]
    if isinstance(sidecar, dict) and sidecar.get('original_backup'):
        try:
            bdata = json.loads(Path(str(sidecar['original_backup'])).read_bytes().decode('utf-8-sig'))
            if isinstance(bdata, dict) and isinstance(bdata.get('hooks'), dict):
                return sorted(bdata['hooks'].keys())
        except (OSError, UnicodeDecodeError, ValueError):
            pass
    return list(old_hooks.keys()) if not sidecar else []


def _semantic_uninstall_data(data: dict, stripped: dict, sidecar) -> dict:
    """Semantic reverse-merge after user edits: strip managed hooks, keep user edits/empty events, restore original hooks shape."""
    base = dict(data)
    raw_hooks = base.get('hooks') if isinstance(base.get('hooks'), dict) else {}
    orig_events = _orig_event_names(Path('.'), sidecar, raw_hooks)
    events_with_ours = set()
    for name, groups in raw_hooks.items():
        if isinstance(groups, list) and any(
            isinstance(g, dict) and isinstance(g.get('hooks'), list) and any(_is_ours(h) for h in g['hooks'])
            for g in groups
        ):
            events_with_ours.add(name)
    new_hooks = {}
    for name, groups in (stripped or {}).items():
        # Keep non-empty remaining groups, pure user-only events (even empty []), or events present before install.
        if groups or name not in events_with_ours or name in orig_events:
            new_hooks[name] = groups
    shape = sidecar.get('original_hooks_shape') if isinstance(sidecar, dict) else None
    if new_hooks:
        base['hooks'] = new_hooks
    elif shape == 'null':
        base['hooks'] = None
    elif shape in ('empty_dict', 'object'):
        base['hooks'] = new_hooks
    else:
        base.pop('hooks', None)
    return base


def _plan_uninstall(path: Path, dry_run=False) -> dict:
    path = Path(path)
    if not path.exists():
        return _empty_plan(path, 'absent')
    data, raw = _load(path)
    base = copy.deepcopy(data)
    old_hooks_raw = base.get('hooks')
    old_hooks = old_hooks_raw if isinstance(old_hooks_raw, dict) else {}
    # Always validate all event shapes (e.g. Notification must be an array) before any writes.
    stripped = _strip_ours(old_hooks, drop_empty_events=False)
    had_ours = stripped != old_hooks

    sidecar_path = _sidecar_path(path)
    sidecar, sidecar_old_raw = _load_sidecar(sidecar_path)
    plan = {
        'path': path, 'preflight_raw': raw, 'sidecar_old_raw': sidecar_old_raw,
        'settings_write': False, 'settings_payload': None, 'settings_delete': False,
        'mode': 'uninstall', 'scripts_dir': None,
        'backup_path': None, 'backup_payload': None,
        'sidecar_path': sidecar_path, 'sidecar_write': False, 'sidecar_payload': None,
        'sidecar_delete': False,
        'result': {'state': 'unchanged', 'changed': False, 'path': str(path), 'events': [],
                   'backup': (sidecar or {}).get('original_backup') if isinstance(sidecar, dict) else None},
    }
    if not had_ours and sidecar is None:
        return plan

    orig_existed = True
    if isinstance(sidecar, dict) and 'original_existed' in sidecar:
        orig_existed = bool(sidecar.get('original_existed'))

    unchanged_since_install = bool(
        sidecar and sidecar.get('last_written_sha256') and sidecar.get('last_written_sha256') == _sha256_hex(raw)
    )
    target_raw = None
    target_delete = False
    exact_restore = False
    if unchanged_since_install and not (isinstance(sidecar, dict) and sidecar.get('baseline_dirty')):
        if not orig_existed:
            # We created settings.json from nothing and user never edited it afterwards: remove it entirely.
            target_delete = True
            exact_restore = True
        elif sidecar.get('original_backup'):
            cand = _verified_backup_raw(sidecar, Path(str(sidecar['original_backup'])))
            if cand is not None:
                target_raw = cand
                exact_restore = True

    if not exact_restore:
        new_data = _semantic_uninstall_data(data, stripped, sidecar)
        if not orig_existed and not new_data:
            target_delete = True
        else:
            target_raw = raw if new_data == data else _format_json(new_data, raw)

    plan['settings_write'] = (not target_delete and target_raw != raw)
    plan['settings_delete'] = target_delete
    plan['settings_payload'] = target_raw
    plan['sidecar_delete'] = True
    plan['result']['state'] = 'dry-run' if dry_run else 'uninstalled'
    plan['result']['changed'] = True
    if dry_run:
        plan['settings_write'] = False
        plan['settings_delete'] = False
        plan['sidecar_delete'] = False
        plan['result']['backup'] = None
    return plan


def _remerge_install_payload(cur_raw, scripts_dir) -> bytes:
    """Re-merge ERP managed hooks onto CURRENT settings bytes (preserving concurrent user edits)."""
    data = None
    if cur_raw is not None:
        data = json.loads(cur_raw.decode('utf-8-sig'))
        if not isinstance(data, dict):
            raise ValueError('settings.json 顶层必须是 JSON 对象')
    base = copy.deepcopy(data) if data is not None else {}
    hooks = _strip_ours(base.get('hooks') or {}, drop_empty_events=False)
    targets = _target_groups(Path(scripts_dir) if scripts_dir is not None else Path(__file__).resolve().parent)
    for name in EVENTS:
        groups = hooks.get(name, [])
        if not isinstance(groups, list):
            raise ValueError(f'hooks.{name} 必须是数组，拒绝修改')
        hooks[name] = [*groups, *targets[name]]
    new_data = dict(base)
    new_data['hooks'] = hooks
    return _format_json(new_data, cur_raw)


def _remerge_uninstall_outcome(path: Path, cur_raw, plan) -> tuple[bytes | None, bool]:
    """Recompute uninstall output from CURRENT settings bytes (preserving concurrent user edits)."""
    sidecar, _ = _load_sidecar(Path(path).parent / ('.erp-hook-state-' + Path(path).stem + '.json'))
    if sidecar is None:
        sidecar = {}
    orig_existed = bool(sidecar.get('original_existed', True))
    data = json.loads(cur_raw.decode('utf-8-sig')) if cur_raw is not None else {}
    if not isinstance(data, dict):
        raise ValueError('settings.json 顶层必须是 JSON 对象')
    old_hooks = data.get('hooks') if isinstance(data.get('hooks'), dict) else {}
    stripped = _strip_ours(old_hooks, drop_empty_events=False)
    new_data = _semantic_uninstall_data(data, stripped, sidecar)
    if not orig_existed and not new_data:
        return None, True
    target_raw = cur_raw if new_data == data else _format_json(new_data, cur_raw)
    return target_raw, False


def _commit_plans(plans: list[dict]) -> None:
    """Write settings -> backups -> sidecars atomically per file with conflict-safe CAS rollback.

    Rollback only restores a target when its current bytes still equal what THIS transaction last
    wrote to it. External saves (before or after our write) are never overwritten; they are reported
    explicitly as conflicts with non-zero/exception failure.
    """
    active = [p for p in plans if (p['settings_write'] or p.get('settings_delete') or p['backup_path'] is not None
                                   or p['sidecar_write'] or p['sidecar_delete'])]
    if not active:
        return

    touched = set()
    for p in active:
        if p['settings_write'] or p.get('settings_delete'):
            touched.add(Path(p['path']))
        if p['backup_path'] is not None and p['backup_payload'] is not None:
            touched.add(Path(p['backup_path']))
        if p['sidecar_write'] or p['sidecar_delete']:
            touched.add(Path(p['sidecar_path']))
    ordered = sorted(touched, key=lambda x: str(x))
    saved = {tp: (tp.read_bytes() if tp.exists() else None) for tp in ordered}
    our_writes: dict[Path, bytes | None] = {}

    def _ensure_saved(tp: Path) -> None:
        tp = Path(tp)
        if tp not in saved:
            saved[tp] = tp.read_bytes() if tp.exists() else None

    def _tracked_write(tp: Path, payload: bytes) -> None:
        tp = Path(tp)
        _ensure_saved(tp)
        _write_atomic(tp, payload)
        our_writes[tp] = payload

    def _tracked_unlink(tp: Path) -> None:
        tp = Path(tp)
        _ensure_saved(tp)
        if tp.exists():
            tp.unlink()
        our_writes[tp] = None

    # Optimistic concurrency guard: refuse to overwrite edits saved after preflight planning.
    for p in active:
        target = Path(p['path'])
        cur = target.read_bytes() if target.exists() else None
        if cur != p['preflight_raw']:
            raise ValueError(f'settings.json 在预检后被外部修改，拒绝覆盖：{target}')
        sc = Path(p['sidecar_path'])
        cur_sc = sc.read_bytes() if sc.exists() else None
        if cur_sc != p['sidecar_old_raw']:
            raise ValueError(f'hook 安装状态文件在预检后被外部修改，拒绝覆盖：{sc}')

    last_known = {Path(p['path']): p['preflight_raw'] for p in active}
    try:
        # 1) settings first (patched _write_atomic failure on a later target lands here and rolls back).
        for p in active:
            target = Path(p['path'])
            cur_now = target.read_bytes() if target.exists() else None
            if cur_now != last_known.get(target):
                if p.get('mode') == 'install':
                    new_payload = _remerge_install_payload(cur_now, p.get('scripts_dir'))
                    p['settings_payload'] = new_payload
                    p['settings_write'] = True
                    p['settings_delete'] = False
                    # The external save succeeded and became the pre-install baseline for our merge.
                    # Rebuild sidecar baseline and content-hash backup from cur_now so a later uninstall
                    # preserves the app's saved values/new file instead of restoring pre-save bytes.
                    cur_data = json.loads(cur_now.decode('utf-8-sig')) if cur_now is not None else None
                    cur_hooks = (cur_data or {}).get('hooks')
                    cur_clean_of_erp = (cur_data is None or cur_hooks is None or
                                        (isinstance(cur_hooks, dict) and
                                         _strip_ours(cur_hooks, drop_empty_events=False) == cur_hooks))
                    bp_now = None
                    if cur_now is not None:
                        bp_now = target.parent / f'settings-backup-{_sha256_hex(cur_now)[:16]}.json'
                        p['backup_path'] = bp_now
                        p['backup_payload'] = cur_now
                        p['result']['backup'] = str(bp_now)
                    try:
                        sc_doc = json.loads(p['sidecar_payload'].decode('utf-8')) if p.get('sidecar_payload') else {}
                        if not isinstance(sc_doc, dict):
                            sc_doc = {}
                    except (ValueError, UnicodeDecodeError):
                        sc_doc = {}
                    sc_doc.update({
                        'version': 1,
                        'original_existed': bool(cur_now is not None),
                        'original_backup': str(bp_now) if bp_now is not None else None,
                        'original_backup_sha256': _sha256_hex(cur_now) if cur_now is not None else None,
                        'original_hooks_shape': _hooks_shape(cur_data or {}),
                        'original_event_names': sorted(cur_hooks.keys()) if isinstance(cur_hooks, dict) else [],
                        'baseline_dirty': False if cur_clean_of_erp else True,
                        'last_written_sha256': _sha256_hex(new_payload),
                    })
                    p['sidecar_payload'] = (json.dumps(sc_doc, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
                    p['sidecar_write'] = True
                    p['sidecar_delete'] = False
                else:
                    t_raw, t_del = _remerge_uninstall_outcome(target, cur_now, p)
                    p['settings_payload'] = t_raw
                    p['settings_delete'] = bool(t_del)
                    p['settings_write'] = (not t_del and t_raw != cur_now)
                    if p.get('sidecar_write') and p.get('sidecar_payload') is not None:
                        try:
                            sc_doc = json.loads(p['sidecar_payload'].decode('utf-8'))
                            sc_doc['last_written_sha256'] = _sha256_hex(p['settings_payload']) if p['settings_payload'] is not None else None
                            p['sidecar_payload'] = (json.dumps(sc_doc, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
                        except (ValueError, UnicodeDecodeError):
                            pass
            last_known[target] = cur_now
            if p['settings_write']:
                _tracked_write(target, p['settings_payload'])
                last_known[target] = p['settings_payload']
            elif p.get('settings_delete'):
                cur_before_del = target.read_bytes() if target.exists() else None
                if cur_before_del != last_known.get(target):
                    raise ValueError(f'settings.json 在卸载删除前被外部修改，拒绝删除：{target}')
                _tracked_unlink(target)
                last_known[target] = None
        # 2) immutable content-hash backups (create only; never overwrite different existing bytes)
        for p in active:
            bp = p['backup_path']
            if bp is not None and p['backup_payload'] is not None:
                bp = Path(bp)
                _ensure_saved(bp)
                if not bp.exists():
                    _tracked_write(bp, p['backup_payload'])
                elif bp.read_bytes() != p['backup_payload']:
                    raise ValueError(f'备份文件内容与哈希不一致：{bp}')
        # 3) state sidecars (create/update or delete on uninstall)
        for p in active:
            sc = Path(p['sidecar_path'])
            if p['sidecar_delete']:
                _tracked_unlink(sc)
            elif p['sidecar_write'] and p['sidecar_payload'] is not None:
                if not sc.exists() or sc.read_bytes() != p['sidecar_payload']:
                    _tracked_write(sc, p['sidecar_payload'])
    except Exception as exc:
        rollback_errors = []
        conflicts = []
        ordered_all = sorted(saved.keys(), key=lambda x: str(x))
        for tp in reversed(ordered_all):
            orig = saved[tp]
            cur = tp.read_bytes() if tp.exists() else None
            if cur == orig:
                continue
            # Only roll back bytes still in our exact post-write state; external saves stay untouched.
            if tp not in our_writes or cur != our_writes[tp]:
                conflicts.append(str(tp))
                continue
            try:
                if orig is None:
                    if tp.exists():
                        tp.unlink()
                else:
                    _atomic_replace(tp, orig)
            except Exception as rb_exc:
                rollback_errors.append(f'{tp}: {rb_exc}')
        partial = []
        for tp in ordered_all:
            orig = saved[tp]
            cur = tp.read_bytes() if tp.exists() else None
            if cur != orig:
                partial.append(str(tp))
        conflict_set = set(conflicts)
        hard_partial = [name for name in partial if name not in conflict_set]
        if rollback_errors or hard_partial:
            rec_dir = Path(tempfile.mkdtemp(prefix='erp-hook-recovery-'))
            originals_dir = rec_dir / 'originals'
            originals_dir.mkdir(parents=True, exist_ok=True)
            original_records = []
            for tp in ordered_all:
                orig = saved[tp]
                saved_copy = None
                if orig is not None:
                    dst = originals_dir / f'{hashlib.sha256(str(tp).encode("utf-8")).hexdigest()[:16]}-{tp.name}'
                    dst.write_bytes(orig)
                    saved_copy = str(dst)
                original_records.append({'path': str(tp), 'existed_before': orig is not None,
                                         'sha256_before': _sha256_hex(orig) if orig is not None else None,
                                         'saved_original_copy': saved_copy})
            rec_file = rec_dir / 'recovery.json'
            rec_file.write_text(json.dumps({
                'cause': f'{type(exc).__name__}: {exc}',
                'partial_files': partial, 'rollback_errors': rollback_errors,
                'external_conflicts_preserved': conflicts,
                'originals': original_records,
            }, ensure_ascii=False, indent=2), encoding='utf-8', newline='\n')
            raise RuntimeError(
                f'配置事务部分落盘且回滚未完全恢复；部分落盘文件清单={partial}；'
                f'回滚错误={rollback_errors}；外部并发修改保留文件={conflicts}；恢复记录路径={rec_file}'
            ) from exc
        if conflicts:
            raise RuntimeError(
                f'配置事务中断且检测到外部并发保存冲突（外部保存字节已原样保留、未回滚外部写入；'
                f'本事务自身未受外部改动的写入已恢复）：冲突文件={conflicts}；原始错误={type(exc).__name__}: {exc}'
            ) from exc
        raise


def _install_one(path: Path, scripts_dir=None, dry_run=False) -> dict:
    plan = _plan_install(Path(path), scripts_dir, dry_run)
    if not dry_run:
        _commit_plans([plan])
    return plan['result']


def _uninstall_one(path: Path, scripts_dir=None, dry_run=False) -> dict:
    plan = _plan_uninstall(Path(path), dry_run)
    if not dry_run:
        _commit_plans([plan])
    return plan['result']


def install(settings_path=None, scripts_dir=None, dry_run=False) -> dict:
    if settings_path is not None:
        return _install_one(Path(settings_path), scripts_dir, dry_run)
    paths = [Path(p) for p in default_settings_paths()]
    # Full in-memory plans for every target before any write (R1-02).
    plans = [_plan_install(p, scripts_dir, dry_run) for p in paths]
    if not dry_run:
        _commit_plans(plans)
    return _aggregate([p['result'] for p in plans], Path(default_settings_path()), mode='install')


def uninstall(settings_path=None, scripts_dir=None, dry_run=False) -> dict:
    if settings_path is not None:
        return _uninstall_one(Path(settings_path), scripts_dir, dry_run)
    paths = [Path(p) for p in default_settings_paths()]
    plans = [_plan_uninstall(p, dry_run) for p in paths]
    if not dry_run:
        _commit_plans(plans)
    return _aggregate([p['result'] for p in plans], Path(default_settings_path()), mode='uninstall')


def status(settings_path=None, scripts_dir=None, require_script_exists=False) -> dict:
    if settings_path is not None:
        return _status_one(Path(settings_path), scripts_dir, require_script_exists)
    results = [_status_one(p, scripts_dir, require_script_exists) for p in default_settings_paths()]
    present = []
    for ev in EVENTS:
        if results and all(ev in r.get('events', []) for r in results):
            present.append(ev)
    return {
        'installed': bool(results) and all(r['installed'] for r in results),
        'events': present,
        'path': results[0]['path'] if results else str(default_settings_path()),
        'paths': {r['path']: r for r in results},
        'issues': [issue for r in results for issue in r.get('issues', [])],
    }


def _aggregate(results: list[dict], primary: Path, mode: str) -> dict:
    changed = any(r.get('changed') for r in results)
    any_changed_non_dry = any(r['state'] in ('installed', 'uninstalled') for r in results)
    any_dry = any(r['state'] == 'dry-run' for r in results)
    if mode == 'install':
        if any_changed_non_dry:
            state = 'installed'
        elif changed and any_dry:
            state = 'dry-run'
        else:
            state = 'unchanged'
        events = list(EVENTS)
    else:
        if any_changed_non_dry:
            state = 'uninstalled'
        elif changed and any_dry:
            state = 'dry-run'
        elif all(r['state'] == 'absent' for r in results):
            state = 'absent'
        else:
            state = 'unchanged'
        events = []
    backup = next((r.get('backup') for r in results if r.get('backup')), None)
    return {
        'state': state, 'changed': changed, 'path': str(primary),
        'paths': [r['path'] for r in results], 'events': events,
        'backup': backup, 'results': results,
    }


def _status_one(path: Path, scripts_dir=None, require_script_exists=False) -> dict:
    path = Path(path)
    sdir = Path(scripts_dir).resolve() if scripts_dir is not None else Path(__file__).resolve().parent
    present = []
    issues = []
    data = None
    try:
        data, _ = _load(path)
    except (ValueError, OSError):
        data = None
    if data is None:
        issues.append('settings 文件缺失或格式非法')
    hooks = (data or {}).get('hooks')
    if hooks is None:
        hooks = {}
    elif not isinstance(hooks, dict):
        issues.append('hooks 字段不是对象')
        hooks = {}
    targets = _target_groups(sdir)
    expected = _hook_command(sdir)

    for name in EVENTS:
        groups = hooks.get(name)
        if not isinstance(groups, list):
            issues.append(f'{name}: 事件缺失或不是数组')
            continue
        managed = [(grp, h) for grp in groups if isinstance(grp, dict)
                   for h in (grp.get('hooks') if isinstance(grp.get('hooks'), list) else [])
                   if _is_ours(h)]
        if managed:
            present.append(name)
        if len(managed) == 0:
            issues.append(f'{name}: 缺少受管 hook 项')
            continue
        if len(managed) != 1:
            issues.append(f'{name}: 受管 hook 项数量为 {len(managed)}（应为唯一 1 项）')
        for grp, item in managed:
            if item.get('command') != expected:
                issues.append(f'{name}: 受管命令未指向期望的持久脚本 {targets[name][0]["hooks"][0]["command"]}')
            if item.get('type', 'command') != 'command':
                issues.append(f'{name}: 受管 hook type 不是 command')
            if name == 'PreToolUse' and grp.get('matcher') != PRETOOL_MATCHER:
                issues.append(f'{name}: PreToolUse matcher 应为 {PRETOOL_MATCHER}，实际为 {grp.get("matcher")!r}')
            if require_script_exists:
                cmd_script = _script_path_from_command(item.get('command'))
                if cmd_script is None or not cmd_script.is_file():
                    issues.append(f'{name}: 受管命令指向的 hooks.py 脚本不存在（{cmd_script}）')

    if require_script_exists and not (sdir / 'hooks.py').is_file():
        issues.append(f'目标 scripts_dir 下 hooks.py 不存在：{sdir / "hooks.py"}')

    return {'installed': bool(not issues and len(present) == len(EVENTS)),
            'events': present, 'path': str(path), 'issues': issues}


def _self_test() -> int:
    with tempfile.TemporaryDirectory(prefix='erp-hook-install-') as td:
        base = Path(td)
        settings = base / 'cfg' / 'settings.json'
        scripts_a = base / 'scripts-a'
        scripts_b = base / 'scripts-b'
        scripts_a.mkdir()
        scripts_b.mkdir()
        (scripts_a / 'hooks.py').write_text('# a\n', encoding='utf-8', newline='\n')
        (scripts_b / 'hooks.py').write_text('# b\n', encoding='utf-8', newline='\n')

        # 1. fresh install into non-existent directory
        r1 = install(settings, scripts_a)
        assert r1['state'] == 'installed' and settings.is_file()
        first_bytes = settings.read_bytes()
        st1 = status(settings, scripts_a, require_script_exists=True)
        assert st1['installed'] is True and st1['events'] == ['Stop', 'PreToolUse'], st1
        backups_after_first = sorted(p.name for p in settings.parent.glob('settings-backup-*.json'))
        assert backups_after_first == [], backups_after_first

        # 2. idempotent repeat install (byte and directory inventory identical)
        inv1 = {p.name: p.read_bytes() for p in settings.parent.iterdir() if p.is_file()}
        r2 = install(settings, scripts_a)
        inv2 = {p.name: p.read_bytes() for p in settings.parent.iterdir() if p.is_file()}
        assert r2['state'] == 'unchanged' and settings.read_bytes() == first_bytes and inv1 == inv2

        # 3. preserve existing user hooks and custom keys; uninstall restores them
        user_cfg = {
            'theme': 'dark',
            'permissions': {'allow': ['Bash']},
            'hooks': {
                'Stop': [{'matcher': '*', 'hooks': [{'type': 'command', 'command': 'echo user-stop', 'timeout': 5}]}],
                'PreToolUse': [{'matcher': '^Bash$', 'hooks': [{'type': 'command', 'command': 'echo user-pre'}]}],
                'Notification': [{'hooks': [{'type': 'command', 'command': 'echo notify'}]}],
            },
        }
        settings.write_text(json.dumps(user_cfg, ensure_ascii=False, indent=2), encoding='utf-8')
        user_bytes = settings.read_bytes()
        install(settings, scripts_a)
        merged = json.loads(settings.read_text('utf-8'))
        assert merged['theme'] == 'dark' and merged['permissions'] == {'allow': ['Bash']}
        stop_cmds = [h['command'] for g in merged['hooks']['Stop'] for h in g['hooks']]
        assert 'echo user-stop' in stop_cmds and any('--erp-hook' in c for c in stop_cmds)
        backups = list(settings.parent.glob('settings-backup-*.json'))
        assert len(backups) == 1 and backups[0].read_bytes() == user_bytes

        # path change reinstall replaces old erp entries instead of accumulating
        scripts_c = base / 'scripts-c'
        scripts_c.mkdir()
        (scripts_c / 'hooks.py').write_text('# c\n', encoding='utf-8', newline='\n')
        install(settings, scripts_c)
        after_move = json.loads(settings.read_text('utf-8'))
        erp_cmds = [h['command'] for g in after_move['hooks']['Stop'] for h in g['hooks'] if _is_ours(h)]
        assert len(erp_cmds) == 1 and (scripts_c.resolve() / 'hooks.py').as_posix() in erp_cmds[0], erp_cmds
        assert 'echo user-stop' in [h['command'] for g in after_move['hooks']['Stop'] for h in g['hooks']]

        u1 = uninstall(settings, scripts_c)
        assert u1['state'] == 'uninstalled'
        restored = json.loads(settings.read_text('utf-8'))
        assert restored == user_cfg, f'uninstall 未完整还原用户项: {restored}'
        u2 = uninstall(settings, scripts_c)
        assert u2['state'] == 'unchanged' and settings.read_bytes() != b''
        assert not _is_ours({'command': 'x'}) and not _is_ours({})

        # 3b. exact ownership: both words in prose/custom script names must never be treated as ours
        for cmd in ('python custom.py --erp-hook', 'python hooks.py --my-settings',
                    'echo Documentation mentions --erp-hook and hooks.py'):
            assert not _is_ours({'type': 'command', 'command': cmd}), cmd
        assert _is_ours({'command': _hook_command(scripts_a)})

        # 3c. R1-03 shapes, BOM/CRLF byte fidelity, and user post-install edits preserved on uninstall
        for label, cfg in (('no-hooks', {'a': 1}),
                           ('empty-hooks', {'hooks': {}, 'a': 2}),
                           ('null-hooks', {'hooks': None, 'a': 3}),
                           ('empty-event', {'hooks': {'Notification': []}, 'a': 4})):
            p = base / label / 'settings.json'
            p.parent.mkdir(parents=True, exist_ok=True)
            for raw in ((json.dumps(cfg, ensure_ascii=False, indent=2) + '\n').encode('utf-8'),
                        b'\xef\xbb\xbf' + (json.dumps(cfg, ensure_ascii=False, separators=(',', ':')) + '\r\n').encode('utf-8')):
                p.write_bytes(raw)
                install(p, scripts_a)
                uninstall(p)
                assert p.read_bytes() == raw, label

        edited = base / 'edited' / 'settings.json'
        edited.parent.mkdir(parents=True, exist_ok=True)
        edited.write_bytes(b'{"hooks":{"Notification":[]},"theme":"light"}\n')
        install(edited, scripts_a)
        edited_data = json.loads(edited.read_text('utf-8'))
        edited_data['theme'] = 'solarized'
        edited_data['hooks']['PostToolUse'] = []
        edited_data['hooks']['Stop'][0]['hooks'].append({'type': 'command', 'command': 'echo hooks.py --erp-hook'})
        edited.write_text(json.dumps(edited_data, ensure_ascii=False) + '\n', encoding='utf-8')
        uninstall(edited)
        after_edit_un = json.loads(edited.read_text('utf-8'))
        assert after_edit_un['theme'] == 'solarized'
        assert after_edit_un['hooks']['Notification'] == []
        assert after_edit_un['hooks']['PostToolUse'] == []
        assert any(h.get('command') == 'echo hooks.py --erp-hook' for g in after_edit_un['hooks']['Stop'] for h in g['hooks'])
        assert not any(_is_ours(h) for g in after_edit_un['hooks']['Stop'] for h in g['hooks'])

        # 4. bad JSON and non-dict root must never be overwritten
        bad = base / 'bad' / 'settings.json'
        bad.parent.mkdir()
        bad.write_bytes(b'{"hooks": [broken')
        bad_bytes = bad.read_bytes()
        for op in (install, uninstall):
            try:
                op(bad, scripts_a)
                raise AssertionError('bad JSON should raise ValueError')
            except ValueError:
                pass
            assert bad.read_bytes() == bad_bytes
        bad.write_bytes(b'[1, 2, 3]')
        try:
            install(bad, scripts_a)
            raise AssertionError('non-dict JSON should raise ValueError')
        except ValueError:
            pass
        assert bad.read_bytes() == b'[1, 2, 3]'

        # 5. dry_run never writes file or backups
        dry_target = base / 'dry' / 'settings.json'
        dr = install(dry_target, scripts_a, dry_run=True)
        assert dr['state'] == 'dry-run' and dr['backup'] is None
        assert not dry_target.exists()
        dry_target.parent.mkdir()
        dry_target.write_bytes(user_bytes)
        install(dry_target, scripts_a)
        before_dry_u = dry_target.read_bytes()
        backup_count_before = len(list(dry_target.parent.glob('settings-backup-*.json')))
        du = uninstall(dry_target, scripts_a, dry_run=True)
        assert du['state'] == 'dry-run' and dry_target.read_bytes() == before_dry_u
        assert len(list(dry_target.parent.glob('settings-backup-*.json'))) == backup_count_before
        dry_only = base / 'dry2' / 'settings.json'
        dry_only.parent.mkdir()
        dry_only.write_bytes(user_bytes)
        before_raw = dry_only.read_bytes()
        uninstall(dry_only, scripts_a, dry_run=True)
        assert dry_only.read_bytes() == before_raw

        # 6. default multi-target mode writes ~/.workbuddy and ~/.codebuddy, keeps other keys, cleans on uninstall
        wb_cfg = base / 'wb-home' / '.workbuddy' / 'settings.json'
        cb_cfg = base / 'wb-home' / '.codebuddy' / 'settings.json'
        wb_cfg.parent.mkdir(parents=True)
        cb_cfg.parent.mkdir(parents=True)
        wb_cfg.write_text(json.dumps({'sandbox': {'enabled': True}, 'enabledPlugins': {'a': True}}, ensure_ascii=False), encoding='utf-8')
        cb_cfg.write_text(json.dumps({'theme': 'dark'}, ensure_ascii=False), encoding='utf-8')
        orig_defaults = default_settings_paths
        orig_primary = default_settings_path
        globals()['default_settings_paths'] = lambda: [wb_cfg, cb_cfg]
        globals()['default_settings_path'] = lambda: wb_cfg
        try:
            dr_m = install(scripts_dir=scripts_a, dry_run=True)
            assert dr_m['state'] == 'dry-run' and dr_m['changed'] is True
            assert '--erp-hook' not in wb_cfg.read_text('utf-8')

            r_m1 = install(scripts_dir=scripts_a)
            assert r_m1['state'] == 'installed' and len(r_m1['paths']) == 2, r_m1
            st_m = status(scripts_dir=scripts_a, require_script_exists=True)
            assert st_m['installed'] is True and st_m['path'] == str(wb_cfg), st_m
            for cfg_p, must_have in ((wb_cfg, ('sandbox', 'enabledPlugins')), (cb_cfg, ('theme',))):
                d = json.loads(cfg_p.read_text('utf-8'))
                for k in must_have:
                    assert k in d
                for name in EVENTS:
                    cmds = [h['command'] for g in d['hooks'][name] for h in g['hooks'] if _is_ours(h)]
                    assert len(cmds) == 1, cmds

            r_m2 = install(scripts_dir=scripts_a)
            assert r_m2['state'] == 'unchanged' and r_m2['changed'] is False
            u_m = uninstall(scripts_dir=scripts_a)
            assert u_m['state'] == 'uninstalled' and u_m['changed'] is True, u_m
            assert json.loads(wb_cfg.read_text('utf-8')) == {'sandbox': {'enabled': True}, 'enabledPlugins': {'a': True}}
            assert json.loads(cb_cfg.read_text('utf-8')) == {'theme': 'dark'}

            # R1-02: event non-array on 2nd target blocks BOTH install and uninstall with zero inventory change
            bad_evt_dir = base / 'dual-shape'
            a2 = bad_evt_dir / 'desktop' / 'settings.json'
            b2 = bad_evt_dir / 'cli' / 'settings.json'
            a2.parent.mkdir(parents=True)
            b2.parent.mkdir(parents=True)
            a2.write_text('{"hooks":{"Stop":[]}}\n', encoding='utf-8', newline='\n')
            b2.write_text('{"hooks":{"Notification":{}}}\n', encoding='utf-8', newline='\n')
            for mode in ('install', 'uninstall'):
                inv_before = {str(p.relative_to(bad_evt_dir)): p.read_bytes() for p in bad_evt_dir.rglob('*') if p.is_file()}
                globals()['default_settings_paths'] = lambda: [a2, b2]
                try:
                    globals()[mode](scripts_dir=scripts_a)
                    raise AssertionError('event non-array should raise ValueError')
                except ValueError:
                    pass
                inv_after = {str(p.relative_to(bad_evt_dir)): p.read_bytes() for p in bad_evt_dir.rglob('*') if p.is_file()}
                assert inv_before == inv_after, mode
            globals()['default_settings_paths'] = lambda: [wb_cfg, cb_cfg]

            # R1-02: second settings _write_atomic PermissionError rolls back first settings exactly
            real_write = _write_atomic
            orig_a = wb_cfg.read_bytes()
            orig_b = cb_cfg.read_bytes()
            inv_dir_before = {str(p.relative_to(base)): p.read_bytes() for p in base.rglob('*') if p.is_file()}

            def fail_on_cb(path, payload):
                if Path(path) == cb_cfg:
                    raise PermissionError('simulated second write failure')
                real_write(path, payload)

            globals()['_write_atomic'] = fail_on_cb
            try:
                install(scripts_dir=scripts_a)
                raise AssertionError('expected PermissionError')
            except PermissionError:
                pass
            finally:
                globals()['_write_atomic'] = real_write
            inv_dir_after = {str(p.relative_to(base)): p.read_bytes() for p in base.rglob('*') if p.is_file()}
            assert wb_cfg.read_bytes() == orig_a and cb_cfg.read_bytes() == orig_b
            assert inv_dir_before == inv_dir_after

            # Preflight atomicity: one corrupted target must block ALL writes (no partial install/uninstall)
            cb_cfg.write_bytes(b'{"hooks": broken')
            wb_before_bad = wb_cfg.read_bytes()
            cb_before_bad = cb_cfg.read_bytes()
            for op in (install, uninstall):
                try:
                    op(scripts_dir=scripts_a)
                    raise AssertionError('preflight should reject corrupted sibling settings')
                except ValueError:
                    pass
            assert wb_cfg.read_bytes() == wb_before_bad and cb_cfg.read_bytes() == cb_before_bad
            st_bad = status(scripts_dir=scripts_a)
            assert st_bad['installed'] is False

            # R1-01: status detects wrong matcher and duplicate managed item
            cb_cfg.write_text('{"theme":"dark"}\n', encoding='utf-8', newline='\n')
            install(wb_cfg, scripts_a)
            d = json.loads(wb_cfg.read_text('utf-8'))
            d['hooks']['PreToolUse'][0]['matcher'] = '^Read$'
            wb_cfg.write_text(json.dumps(d, ensure_ascii=False), encoding='utf-8')
            assert status(wb_cfg, scripts_a)['installed'] is False
            d['hooks']['PreToolUse'][0]['matcher'] = PRETOOL_MATCHER
            d['hooks']['Stop'].append(copy.deepcopy(d['hooks']['Stop'][-1]))
            wb_cfg.write_text(json.dumps(d, ensure_ascii=False), encoding='utf-8')
            assert status(wb_cfg, scripts_a)['installed'] is False
        finally:
            globals()['default_settings_paths'] = orig_defaults
            globals()['default_settings_path'] = orig_primary

    print('[PASS] hook_install 全新安装、幂等、自定义保留、路径替换、卸载逐字节还原、用户装后编辑保护、精确归属、双目标预检与写入回滚自检通过')
    return 0


def main(argv=None) -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--install', action='store_true', help='合并安装协议全局 hook')
    cli.add_argument('--uninstall', action='store_true', help='移除协议管理的 hook 项')
    cli.add_argument('--status', action='store_true', help='查看安装状态')
    cli.add_argument('--check', action='store_true', help='检查当前 scripts_dir 是否已安装且指向持久脚本，未安装退出码 1')
    cli.add_argument('--settings', type=Path, help='自定义 settings.json 路径（默认同时处理 ~/.workbuddy/settings.json 与 ~/.codebuddy/settings.json）')
    cli.add_argument('--scripts-dir', type=Path, help='hooks.py 所在目录（默认本脚本目录；从解包源调用安装时请传持久技能目录 scripts）')
    cli.add_argument('--dry-run', action='store_true', help='只计算结果，不落盘、不备份')
    cli.add_argument('--self-test', action='store_true', help='运行安装器自检')
    args = cli.parse_args(argv)
    if args.self_test:
        return _self_test()
    try:
        if args.install:
            print(json.dumps(install(args.settings, args.scripts_dir, args.dry_run), ensure_ascii=False, indent=2))
            return 0
        if args.uninstall:
            print(json.dumps(uninstall(args.settings, args.scripts_dir, args.dry_run), ensure_ascii=False, indent=2))
            return 0
        if args.check:
            st = status(args.settings, args.scripts_dir, require_script_exists=True)
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return 0 if st['installed'] else 1
        st = status(args.settings, args.scripts_dir)
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
