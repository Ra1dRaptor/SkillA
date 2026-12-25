#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R1-01 / R1-02 / R1-03 安装器持久绑定、双配置事务回滚与原配置保真回归测试。

用法：
    python -B -X utf8 scripts/test_r35_install_atomic.py --self-test

所有子进程均使用临时隔离 HOME/USERPROFILE/TEMP；模块调用只传显式路径或临时 patch
default_settings_paths，绝不读写真实 ~/.workbuddy 或 ~/.codebuddy 配置。
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import hook_install as hi  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail='') -> None:
    CHECKS.append((name, bool(ok), str(detail)))
    print('[PASS]' if ok else '[FAIL]', name, str(detail)[:220], flush=True)


def snapshot_files(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob('*')) if p.is_file()}


def event_items(data: dict, event: str) -> list:
    hooks = data.get('hooks') or {}
    groups = hooks.get(event) if isinstance(hooks, dict) else []
    out = []
    for g in groups if isinstance(groups, list) else []:
        if isinstance(g, dict) and isinstance(g.get('hooks'), list):
            out.extend(h for h in g['hooks'] if isinstance(h, dict))
    return out


def commands(data: dict, event: str) -> list[str]:
    return [h['command'] for h in event_items(data, event) if isinstance(h.get('command'), str)]


def managed_count(data: dict, event: str) -> int:
    return sum(1 for h in event_items(data, event) if hi._is_ours(h))


def isolated_env(home_dir: Path) -> dict:
    env = os.environ.copy()
    env.pop('PYTHONPATH', None)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['PYTHONUTF8'] = '1'
    for k in ('HOME', 'USERPROFILE'):
        env[k] = str(home_dir)
    tmp = home_dir / 'temp'
    tmp.mkdir(parents=True, exist_ok=True)
    for k in ('TEMP', 'TMP', 'TMPDIR'):
        env[k] = str(tmp)
    for k in ('WORKBUDDY_HOME', 'CODEBUDDY_CONFIG_DIR', 'WORKBUDDY_CONFIG_DIR', 'AGENT_ARCHIVE_ROOT'):
        env.pop(k, None)
    return env


def run_cmd(cmd, env, cwd=None):
    return subprocess.run(cmd, env=env, cwd=str(cwd or env['HOME']), capture_output=True,
                          encoding='utf-8', timeout=90)


def test_r101_cli(base: Path) -> None:
    skill_root = HERE.parent
    extract = base / 'extraction' / 'engineering-research-protocol'
    ignore = shutil.ignore_patterns('__pycache__', '*.pyc', '.git', 'personal', '.local-changes',
                                    '.protocol-state', '_work')
    shutil.copytree(skill_root, extract, ignore=ignore)
    # Avoid frozen manifest/lock hashes from unrelated working-tree edits in the caller's checkout.
    for marker in ('MANIFEST.json', 'RULES.lock.json'):
        (extract / marker).unlink(missing_ok=True)

    home = (base / 'r1-home').resolve()
    archive = base / 'r1-archive'
    archive.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    env = isolated_env(home)
    base_cmd = [sys.executable, '-B', '-X', 'utf8']
    opts = [*base_cmd, str(extract / 'scripts/install.py'), '--targets', 'workbuddy',
            '--archive-root', str(archive)]
    stable_scripts = home / '.workbuddy' / 'skills' / 'engineering-research-protocol' / 'scripts'
    wb_settings = home / '.workbuddy' / 'settings.json'
    cb_settings = home / '.codebuddy' / 'settings.json'

    plain = run_cmd(opts, env)
    check('r101-skill-only-install', plain.returncode == 0, f'rc={plain.returncode} {plain.stdout[-160:]}')

    missing = run_cmd([*opts, '--check', '--install-hooks'], env)
    check('r101-combined-check-missing-hooks-fails',
          missing.returncode != 0 and '[UNVERIFIABLE]' in missing.stdout,
          f'rc={missing.returncode}')

    dry = run_cmd([*opts, '--dry-run', '--install-hooks'], env)
    dry_has_hooks = (wb_settings.exists() and '--erp-hook' in wb_settings.read_text('utf-8')) or (
        cb_settings.exists() and '--erp-hook' in cb_settings.read_text('utf-8'))
    check('r101-dry-run-readonly', dry.returncode == 0 and not dry_has_hooks,
          f'rc={dry.returncode} wrote_hooks={dry_has_hooks}')

    combined = run_cmd([*opts, '--install-hooks'], env)
    check('r101-combined-install', combined.returncode == 0, f'rc={combined.returncode}')

    wanted = hi._hook_command(stable_scripts)
    exact_persistent = True
    for sp in (wb_settings, cb_settings):
        data = json.loads(sp.read_bytes().decode('utf-8-sig'))
        for ev in hi.EVENTS:
            cmds = commands(data, ev)
            if cmds.count(wanted) != 1 or managed_count(data, ev) != 1:
                exact_persistent = False
    stable_check = run_cmd([*base_cmd, str(stable_scripts / 'hook_install.py'), '--check'], env)
    comb_check = run_cmd([*opts, '--check', '--install-hooks'], env)
    check('r101-persistent-binding-and-agreeing-checks',
          exact_persistent and (stable_scripts / 'hooks.py').is_file()
          and stable_check.returncode == 0 and comb_check.returncode == 0
          and '[PASS] 用户级 Stop hook 状态' in comb_check.stdout,
          f'stable_rc={stable_check.returncode} comb_rc={comb_check.returncode} exact={exact_persistent}')

    # Extraction removal must not break persistent hook scripts or installed checks.
    moved_extract = base / 'extraction-removed'
    shutil.move(str(extract), str(moved_extract))
    try:
        stable_after_move = run_cmd([*base_cmd, str(stable_scripts / 'hook_install.py'), '--check'], env)
    finally:
        shutil.move(str(moved_extract), str(extract))
    check('r101-persistent-script-independent-of-extraction', stable_after_move.returncode == 0)

    # Negative matrix: each defect must make combined check non-zero and name file + event.
    orig_wb = wb_settings.read_bytes()
    orig_cb = cb_settings.read_bytes()

    def expect_bad(label: str, settings_file: Path, mutate, token: str, restore: bool = True):
        wb_settings.write_bytes(orig_wb)
        cb_settings.write_bytes(orig_cb)
        mutate(settings_file)
        proc = run_cmd([*opts, '--check', '--install-hooks'], env)
        ok = (proc.returncode != 0 and str(settings_file) in proc.stdout and token in proc.stdout
              and '[PASS] 用户级 Stop hook 状态' not in proc.stdout)
        check(label, ok, f'rc={proc.returncode} has_file={str(settings_file) in proc.stdout}')
        if restore:
            wb_settings.write_bytes(orig_wb)
            cb_settings.write_bytes(orig_cb)

    def wrong_matcher(_p):
        d = json.loads(orig_cb.decode('utf-8-sig'))
        for grp in d['hooks']['PreToolUse']:
            if any(hi._is_ours(h) for h in grp.get('hooks', [])):
                grp['matcher'] = '^Read$'
        cb_settings.write_text(json.dumps(d, ensure_ascii=False), encoding='utf-8')

    def dup_stop(_p):
        d = json.loads(orig_wb.decode('utf-8-sig'))
        our_group = next(g for g in d['hooks']['Stop'] if any(hi._is_ours(h) for h in g['hooks']))
        d['hooks']['Stop'].append(copy.deepcopy(our_group))
        wb_settings.write_text(json.dumps(d, ensure_ascii=False), encoding='utf-8')

    def missing_pre(_p):
        d = json.loads(orig_wb.decode('utf-8-sig'))
        d['hooks']['PreToolUse'] = [g for g in d['hooks']['PreToolUse']
                                    if not any(hi._is_ours(h) for h in g.get('hooks', []))]
        wb_settings.write_text(json.dumps(d, ensure_ascii=False), encoding='utf-8')

    temp_sdir = base / 'temp-extract-scripts'
    temp_sdir.mkdir(exist_ok=True)
    (temp_sdir / 'hooks.py').write_text('# temp\n', encoding='utf-8', newline='\n')

    def temp_binding(_p):
        d = json.loads(orig_cb.decode('utf-8-sig'))
        temp_cmd = hi._hook_command(temp_sdir)
        for g in d['hooks']['Stop']:
            for h in g.get('hooks', []):
                if hi._is_ours(h):
                    h['command'] = temp_cmd
        cb_settings.write_text(json.dumps(d, ensure_ascii=False), encoding='utf-8')

    expect_bad('r101-neg-wrong-matcher', cb_settings, wrong_matcher, 'PreToolUse')
    expect_bad('r101-neg-duplicate-stop', wb_settings, dup_stop, 'Stop')
    expect_bad('r101-neg-missing-pretooluse', wb_settings, missing_pre, 'PreToolUse')
    expect_bad('r101-neg-temp-binding', cb_settings, temp_binding, 'Stop')

    # Target script missing on disk -> check fails, then restored cleanly.
    hooks_py = stable_scripts / 'hooks.py'
    moved_hooks = stable_scripts / 'hooks.py.hidden-test'
    hooks_py.rename(moved_hooks)
    try:
        missing_script_check = run_cmd([*opts, '--check', '--install-hooks'], env)
        stable_missing = run_cmd([*base_cmd, str(stable_scripts / 'hook_install.py'), '--check'], env)
    finally:
        moved_hooks.rename(hooks_py)
    check('r101-neg-target-script-missing',
          missing_script_check.returncode != 0 and stable_missing.returncode != 0
          and str(wb_settings) in missing_script_check.stdout,
          f'comb_rc={missing_script_check.returncode} stable_rc={stable_missing.returncode}')


def test_r102_atomic(base: Path) -> None:
    root = base / 'r1-02'
    root.mkdir(parents=True, exist_ok=True)
    sdir = root / 'scripts-src'
    sdir.mkdir(exist_ok=True)
    payloads = [('broken-json', b'{"missingValue":'), ('top-level-array', b'[]'),
                ('hooks-array', b'{"hooks": []}'), ('event-non-array', b'{"hooks":{"Notification":{}}}')]
    for mode in ('install', 'uninstall'):
        for name, raw in payloads:
            for bad_first in (False, True):
                case = root / f'{mode}-{name}-{bad_first}'
                a = case / 'desktop/settings.json'
                b = case / 'cli/settings.json'
                a.parent.mkdir(parents=True, exist_ok=True)
                b.parent.mkdir(parents=True, exist_ok=True)
                a.write_bytes(b'{"keep":1,"hooks":{"Notification":[]}}\n')
                if mode == 'uninstall':
                    hi.install(a, sdir)
                b.write_bytes(raw)
                before = snapshot_files(case)
                settings = [b, a] if bad_first else [a, b]
                with patch.object(hi, 'default_settings_paths', return_value=settings), \
                        patch.object(hi, 'default_settings_path', return_value=settings[0]):
                    exc_name = None
                    try:
                        getattr(hi, mode)(scripts_dir=sdir)
                    except Exception as exc:
                        exc_name = type(exc).__name__
                after = snapshot_files(case)
                check(f'r102-{mode}-{name}-bad-{"first" if bad_first else "second"}',
                      exc_name == 'ValueError' and before == after, f'exc={exc_name}')

        for fail_label, extra_patch in (('recoverable', {}), ('rollback-failure', {'rollback': True})):
            case = root / f'{mode}-io-{fail_label}'
            a = case / 'desktop/settings.json'
            b = case / 'cli/settings.json'
            for p in (a, b):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b'{"keep":2}\n')
                if mode == 'uninstall':
                    hi.install(p, sdir)
            before = snapshot_files(case)
            real_write = hi._write_atomic

            def write_fail(path, payload):
                if Path(path) == b:
                    raise PermissionError('controlled second settings replace failure')
                real_write(path, payload)

            from contextlib import ExitStack
            real_atomic = hi._atomic_replace
            a_write_count = {'n': 0}

            def flaky_atomic(path, raw):
                if Path(path) == a:
                    a_write_count['n'] += 1
                    if a_write_count['n'] >= 2:
                        raise OSError('simulated rollback io error on first target')
                real_atomic(path, raw)

            with ExitStack() as stack:
                stack.enter_context(patch.object(hi, 'default_settings_paths', return_value=[a, b]))
                stack.enter_context(patch.object(hi, 'default_settings_path', return_value=a))
                stack.enter_context(patch.object(hi, '_write_atomic', side_effect=write_fail))
                if extra_patch.get('rollback'):
                    stack.enter_context(patch.object(hi, '_atomic_replace', side_effect=flaky_atomic))
                exc_type = None
                msg = ''
                try:
                    getattr(hi, mode)(scripts_dir=sdir)
                except Exception as exc:
                    exc_type = type(exc).__name__
                    msg = str(exc)
            after = snapshot_files(case)
            if fail_label == 'recoverable':
                check(f'r102-{mode}-second-io-error-rollback', exc_type == 'PermissionError' and before == after,
                      f'exc={exc_type} same={before == after}')
            else:
                rec_path = None
                marker = '恢复记录路径='
                if marker in msg:
                    rec_path = msg.split(marker, 1)[1].split()[0].strip()
                rec_file = Path(rec_path) if rec_path else None
                rec_ok = rec_file is not None and rec_file.is_file()
                rec_data = json.loads(rec_file.read_text('utf-8')) if rec_ok else {}
                check(f'r102-{mode}-rollback-failure-reports-recovery',
                      exc_type == 'RuntimeError' and '部分落盘' in msg and rec_ok
                      and isinstance(rec_data.get('partial_files'), list) and rec_data.get('originals'),
                      f'exc={exc_type} rec={rec_file}')
                if rec_file is not None:
                    shutil.rmtree(rec_file.parent, ignore_errors=True)

    # Race check: target modified between preflight and commit is refused without clobbering.
    race_dir = root / 'race'
    race_dir.mkdir(exist_ok=True)
    ra = race_dir / 'a/settings.json'
    rb = race_dir / 'b/settings.json'
    ra.parent.mkdir(exist_ok=True)
    rb.parent.mkdir(exist_ok=True)
    ra.write_bytes(b'{"v":1}\n')
    rb.write_bytes(b'{"v":2}\n')
    real_plan = hi._plan_install

    def plan_then_external_edit(path, scripts_dir=None, dry_run=False):
        plan = real_plan(path, scripts_dir, dry_run)
        if Path(path) == rb:
            rb.write_bytes(b'{"v":999,"external":true}\n')
        return plan

    with patch.object(hi, 'default_settings_paths', return_value=[ra, rb]), \
            patch.object(hi, 'default_settings_path', return_value=ra), \
            patch.object(hi, '_plan_install', side_effect=plan_then_external_edit):
        exc_type = None
        try:
            hi.install(scripts_dir=sdir)
        except Exception as exc:
            exc_type = type(exc).__name__
    check('r102-preflight-to-commit-race-guard',
          exc_type == 'ValueError' and ra.read_bytes() == b'{"v":1}\n' and json.loads(rb.read_text())['external'] is True,
          f'exc={exc_type}')


def test_r103_preservation(base: Path) -> None:
    root = base / 'r1-03'
    sdir_a = root / 'scripts A'
    sdir_b = root / 'scripts B'
    sdir_a.mkdir(parents=True, exist_ok=True)
    sdir_b.mkdir(parents=True, exist_ok=True)
    configs = [
        ('no-hooks', {'a': 1, 'z': {'b': [1, 2]}}),
        ('empty-hooks', {'hooks': {}, 'a': 2}),
        ('null-hooks', {'hooks': None, 'a': 3}),
        ('empty-notification', {'hooks': {'Notification': []}, 'theme': '蓝'}),
        ('empty-group', {'hooks': {'CustomEvent': [], 'Stop': []}, 'theme': 't'}),
    ]
    for name, cfg in configs:
        for style in ('indent-lf', 'compact-crlf-bom'):
            raw = ((json.dumps(cfg, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
                   if style == 'indent-lf'
                   else b'\xef\xbb\xbf' + (json.dumps(cfg, ensure_ascii=False, separators=(',', ':')) + '\r\n').encode('utf-8'))
            case = root / f'{name}-{style}'
            p = case / 'settings.json'
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
            hi.install(p, sdir_a)
            d1 = json.loads(p.read_bytes().decode('utf-8-sig'))
            preserved_during_install = True
            if isinstance(cfg.get('hooks'), dict):
                for ev, groups in cfg['hooks'].items():
                    if ev not in hi.EVENTS and d1['hooks'].get(ev) != groups:
                        preserved_during_install = False
            inv = snapshot_files(case)
            again = hi.install(p, sdir_a)
            idem_ok = again['state'] == 'unchanged' and snapshot_files(case) == inv
            hi.install(p, sdir_b)
            hi.uninstall(p)
            exact = p.read_bytes() == raw
            sidecar_gone = not hi._sidecar_path(p).exists()
            check(f'r103-{name}-{style}', preserved_during_install and idem_ok and exact and sidecar_gone,
                  f'pres={preserved_during_install} idem={idem_ok} exact={exact} sidecar_gone={sidecar_gone}')

    # User edits after install must survive uninstall semantically; managed items must be gone.
    p = root / 'user-edits/settings.json'
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({'theme': 'dark', 'hooks': {'Notification': []}}, ensure_ascii=False), encoding='utf-8')
    hi.install(p, sdir_a)
    cur = json.loads(p.read_text('utf-8'))
    cur['theme'] = 'light'
    cur['newUserKey'] = {'nested': [1, '二', True]}
    cur['hooks']['PostToolUse'] = []
    custom_cmds = ['echo Documentation mentions --erp-hook and hooks.py',
                   'python custom.py --erp-hook', 'python hooks.py --my-settings']
    cur['hooks']['Stop'][0]['hooks'].extend({'type': 'command', 'command': c} for c in custom_cmds)
    p.write_text(json.dumps(cur, ensure_ascii=False) + '\n', encoding='utf-8', newline='\n')
    hi.uninstall(p)
    after = json.loads(p.read_text('utf-8'))
    leftover_managed = sum(1 for ev in after.get('hooks', {}) for h in event_items(after, ev) if hi._is_ours(h))
    user_cmds_after = commands(after, 'Stop')
    check('r103-post-install-edits-preserved',
          after['theme'] == 'light' and after['newUserKey'] == {'nested': [1, '二', True]}
          and after['hooks']['PostToolUse'] == [] and after['hooks']['Notification'] == []
          and all(c in user_cmds_after for c in custom_cmds) and leftover_managed == 0,
          f'leftover={leftover_managed}')

    # Sidecar files are never written into the package source tree.
    stray_in_scripts = list(HERE.glob('.erp-hook-state-*'))
    check('r103-no-sidecar-in-package-scripts', not stray_in_scripts, [str(x) for x in stray_in_scripts])


def self_test() -> int:
    CHECKS.clear()
    with tempfile.TemporaryDirectory(prefix='erp-test-r35-install-') as td:
        base = Path(td).resolve()
        test_r101_cli(base)
        test_r102_atomic(base)
        test_r103_preservation(base)
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    total = len(CHECKS)
    print(f'R35-install-atomic assertions {passed}/{total}', flush=True)
    if passed != total:
        print('FAILED:', [name for name, ok, _ in CHECKS if not ok], flush=True)
        return 1
    print(f'[PASS] R35 安装持久绑定/双目标事务回滚/原配置保真回归 {passed}/{total}', flush=True)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--self-test', action='store_true', help='运行自检测试')
    args = ap.parse_args(argv)
    return self_test()


if __name__ == '__main__':
    raise SystemExit(main())
