#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Safely merge or remove protocol global hooks in WorkBuddy / CodeBuddy user settings files.

Only hook entries whose command contains both ``--erp-hook`` and ``hooks.py`` are managed by
this installer. All other hooks, matchers, events and top-level settings are left untouched.
Pure standard library. When ``settings_path`` is omitted, targets WorkBuddy desktop's user
settings (~/.workbuddy/settings.json) and CodeBuddy CLI's (~/.codebuddy/settings.json);
passing an explicit ``settings_path`` touches only that file.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

PRETOOL_MATCHER = '^(Write|Edit|MultiEdit|NotebookEdit|NotebookWrite|Task|Agent|write_to_file|replace_in_file|task)$'
EVENTS = ('Stop', 'PreToolUse')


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


def _is_ours(hook) -> bool:
    return (isinstance(hook, dict) and isinstance(hook.get('command'), str)
            and '--erp-hook' in hook['command'] and 'hooks.py' in hook['command'])


def _target_groups(scripts_dir: Path) -> dict:
    cmd = _hook_command(scripts_dir)
    return {
        'Stop': [{'hooks': [{'type': 'command', 'command': cmd, 'timeout': 30}]}],
        'PreToolUse': [{'matcher': PRETOOL_MATCHER,
                        'hooks': [{'type': 'command', 'command': cmd, 'timeout': 30}]}],
    }


def _load(path: Path):
    """Return (data_or_None, raw_bytes_or_None). Raise ValueError on invalid existing file."""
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


def _write_atomic(path: Path, raw: bytes) -> None:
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


def _backup(path: Path, raw: bytes) -> Path:
    digest = hashlib.sha256(raw).hexdigest()[:16]
    backup = path.parent / f'settings-backup-{digest}.json'
    if not backup.exists():
        _write_atomic(backup, raw)
    return backup


def _strip_ours(hooks: dict, drop_empty_events: bool) -> dict:
    import copy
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
            if filtered or not had_ours:
                g = dict(group)
                if 'hooks' in g or filtered:
                    g['hooks'] = filtered
                kept_groups.append(g)
        if kept_groups or not drop_empty_events:
            result[name] = kept_groups
        else:
            result.pop(name, None)
    return result


def _preflight_paths(paths: list[Path]) -> None:
    """Validate every target settings file before writing any of them (avoid partial installs)."""
    for p in paths:
        _load(p)


def install(settings_path=None, scripts_dir=None, dry_run=False) -> dict:
    if settings_path is not None:
        return _install_one(Path(settings_path), scripts_dir, dry_run)
    paths = default_settings_paths()
    _preflight_paths(paths)
    results = [_install_one(p, scripts_dir, dry_run) for p in paths]
    return _aggregate(results, default_settings_path(), mode='install')


def uninstall(settings_path=None, scripts_dir=None, dry_run=False) -> dict:
    if settings_path is not None:
        return _uninstall_one(Path(settings_path), scripts_dir, dry_run)
    paths = default_settings_paths()
    _preflight_paths(paths)
    results = [_uninstall_one(p, scripts_dir, dry_run) for p in paths]
    return _aggregate(results, default_settings_path(), mode='uninstall')


def status(settings_path=None, scripts_dir=None) -> dict:
    if settings_path is not None:
        return _status_one(Path(settings_path), scripts_dir)
    results = [_status_one(p, scripts_dir) for p in default_settings_paths()]
    present = []
    for ev in EVENTS:
        if all(ev in r.get('events', []) for r in results):
            present.append(ev)
    return {
        'installed': bool(results) and all(r['installed'] for r in results),
        'events': present,
        'path': results[0]['path'] if results else str(default_settings_path()),
        'paths': {r['path']: r for r in results},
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


def _install_one(path: Path, scripts_dir=None, dry_run=False) -> dict:
    sdir = Path(scripts_dir) if scripts_dir is not None else Path(__file__).resolve().parent
    data, raw = _load(path)
    import copy
    base = copy.deepcopy(data) if data is not None else {}
    hooks = _strip_ours(base.get('hooks') or {}, drop_empty_events=True)
    targets = _target_groups(sdir)
    for name in EVENTS:
        groups = hooks.get(name, [])
        hooks[name] = [*groups, *targets[name]]
    new_data = dict(base)
    new_data['hooks'] = hooks
    changed = new_data != data
    state = 'unchanged' if not changed else ('dry-run' if dry_run else 'installed')
    backup_path = None
    if changed and not dry_run:
        if raw is not None:
            backup_path = str(_backup(path, raw))
        payload = (json.dumps(new_data, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        _write_atomic(path, payload)
    return {'state': state, 'changed': changed, 'path': str(path),
            'events': list(EVENTS), 'backup': backup_path}


def _uninstall_one(path: Path, scripts_dir=None, dry_run=False) -> dict:
    if not path.exists():
        return {'state': 'absent', 'changed': False, 'path': str(path), 'events': []}
    data, raw = _load(path)
    import copy
    base = copy.deepcopy(data) if data is not None else {}
    old_hooks = base.get('hooks') or {}
    had_ours = any(_is_ours(h) for g in old_hooks.values() if isinstance(g, list)
                   for grp in g if isinstance(grp, dict)
                   for h in (grp.get('hooks') or []) if isinstance(grp.get('hooks'), list))
    new_hooks = _strip_ours(old_hooks, drop_empty_events=True)
    new_data = dict(base)
    if new_hooks:
        new_data['hooks'] = new_hooks
    else:
        new_data.pop('hooks', None)
    changed = new_data != data
    backup_path = None
    state = 'unchanged'
    if had_ours and changed:
        if dry_run:
            state = 'dry-run'
        else:
            if raw is not None:
                backup_path = str(_backup(path, raw))
            payload = (json.dumps(new_data, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
            _write_atomic(path, payload)
            state = 'uninstalled'
    return {'state': state, 'changed': changed, 'path': str(path), 'backup': backup_path}


def _status_one(path: Path, scripts_dir=None) -> dict:
    sdir = Path(scripts_dir) if scripts_dir is not None else Path(__file__).resolve().parent
    present = []
    exact = True
    try:
        data, _ = _load(path)
    except ValueError:
        data = None
    if data is None:
        exact = False
    hooks = (data or {}).get('hooks') or {}
    targets = _target_groups(sdir)
    for name in EVENTS:
        groups = hooks.get(name) if isinstance(hooks, dict) else None
        cmds = [h.get('command') for g in (groups if isinstance(groups, list) else [])
                if isinstance(g, dict) and isinstance(g.get('hooks'), list)
                for h in g['hooks'] if _is_ours(h)]
        if cmds:
            present.append(name)
        expected = targets[name][0]['hooks'][0]['command']
        if expected not in cmds:
            exact = False
    return {'installed': bool(exact and len(present) == len(EVENTS)),
            'events': present, 'path': str(path)}


def _self_test() -> int:
    with tempfile.TemporaryDirectory(prefix='erp-hook-install-') as td:
        base = Path(td)
        settings = base / 'cfg' / 'settings.json'
        scripts_a = base / 'scripts-a'
        scripts_b = base / 'scripts-b'
        scripts_a.mkdir()
        scripts_b.mkdir()

        # 1. fresh install into non-existent directory
        r1 = install(settings, scripts_a)
        assert r1['state'] == 'installed' and settings.is_file()
        first_bytes = settings.read_bytes()
        st1 = status(settings, scripts_a)
        assert st1['installed'] is True and st1['events'] == ['Stop', 'PreToolUse'], st1
        backups_after_first = sorted(p.name for p in settings.parent.glob('settings-backup-*.json'))
        assert backups_after_first == [], backups_after_first

        # 2. idempotent repeat install
        r2 = install(settings, scripts_a)
        assert r2['state'] == 'unchanged' and settings.read_bytes() == first_bytes
        assert sorted(p.name for p in settings.parent.glob('settings-backup-*.json')) == []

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
        assert dr['state'] == 'dry-run'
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
        globals()['default_settings_paths'] = lambda: [wb_cfg, cb_cfg]
        try:
            dr_m = install(scripts_dir=scripts_a, dry_run=True)
            assert dr_m['state'] == 'dry-run' and dr_m['changed'] is True
            assert '--erp-hook' not in wb_cfg.read_text('utf-8')

            r_m1 = install(scripts_dir=scripts_a)
            assert r_m1['state'] == 'installed' and len(r_m1['paths']) == 2, r_m1
            st_m = status(scripts_dir=scripts_a)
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
            # status() on corrupted target reports installed=False without raising
            st_bad = status(scripts_dir=scripts_a)
            assert st_bad['installed'] is False
        finally:
            globals()['default_settings_paths'] = orig_defaults

    print('[PASS] hook_install 全新安装、幂等、自定义保留、路径替换、卸载还原、坏JSON保护、dry_run、双用户目录默认自检通过')
    return 0


def main(argv=None) -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--install', action='store_true', help='合并安装协议全局 hook')
    cli.add_argument('--uninstall', action='store_true', help='移除协议管理的 hook 项')
    cli.add_argument('--status', action='store_true', help='查看安装状态')
    cli.add_argument('--check', action='store_true', help='检查当前 scripts_dir 是否已安装，未安装退出码 1')
    cli.add_argument('--settings', type=Path, help='自定义 settings.json 路径（默认同时处理 ~/.workbuddy/settings.json 与 ~/.codebuddy/settings.json）')
    cli.add_argument('--scripts-dir', type=Path, help='hooks.py 所在目录（默认本脚本目录）')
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
            st = status(args.settings, args.scripts_dir)
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return 0 if st['installed'] else 1
        st = status(args.settings, args.scripts_dir)
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
