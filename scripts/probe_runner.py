#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run real verification probes and bind their results to exact deliverable hashes.

Security & evidence contract (R4-SEC-01 / R4-01 / R4-02 / R4-04):
- Probes are explicitly authorized local code runs. Command probes execute with ``shell=False``
  using an explicit argv list (or a Windows CommandLineToArgvW-parsed command string) by default;
  ``shell=True`` requests are refused unless the caller passes explicit ``allow_shell`` / ``--allow-shell``.
- Host safety environment switches (e.g. CODEBUDDY_SAFE_DELETE_ENABLED) are preserved untouched.
- All ledger, spec and log paths resolve strictly inside ``--workspace``; nothing is written to disk
  until every probe spec has been validated.
- Manual probes bind to the original evidence file's full SHA-256 (and selected slice SHA-256),
  so editing or deleting the cited original invalidates the run on both sender and receiver.
- ``run.json`` and ``spec.json`` are stored inside ``reports/probes/<run_id>/`` and ``verify`` checks
  relative paths + content hashes rather than requiring the original absolute work directory, so an
  isolated receiver copy can independently re-verify the archived run.

Usage:
  python scripts/probe_runner.py run --workspace <dir> --spec <spec.json> [--allow-shell]
  python scripts/probe_runner.py verify --workspace <dir> --run-id <id>
  python scripts/probe_runner.py --self-test
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from protocol_lib import checklist, state  # noqa: E402

RUN_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{3,63}$')
PROBE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
MAX_LOG_BYTES = 40000


def _work_root(work) -> Path:
    root = Path(work).resolve()
    if not root.is_dir():
        raise ValueError('工作区目录不存在: ' + str(work))
    return root


def _resolve_inside(root: Path, rel: str, label: str) -> Path:
    clean = str(rel).replace('\\', '/')
    if not clean or clean.startswith('/') or re.match(r'^[A-Za-z]:', clean):
        raise ValueError(f'{label} 须为工作区相对路径（拒绝绝对路径/盘符）: {rel}')
    target = (root / clean).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise ValueError(f'{label} 路径越出工作区: {rel}')
    return target


def _rel_file(work: Path, rel, label: str) -> str:
    if not isinstance(rel, str) or not rel.strip():
        raise ValueError(label + ' 须为工作区相对文件路径')
    dest = _resolve_inside(work, rel.strip(), label)
    if not dest.is_file():
        raise ValueError(f'{label} 文件不存在: {rel}')
    return dest.relative_to(work).as_posix()


def _clean_env() -> dict:
    """Build probe environment WITHOUT disabling host safety switches (R4-SEC-01)."""
    env = dict(os.environ)
    pp = env.get('PYTHONPATH', '')
    if pp:
        env.pop('PYTHONPATH', None)
    env['PYTHONUTF8'] = '1'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    # Never touch CODEBUDDY_SAFE_DELETE_ENABLED / safety-review / sandbox policy variables.
    return env


def _split_argv(command: str) -> list[str]:
    """Split a command string into an argv list without invoking a shell."""
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        argc = ctypes.c_int(0)
        shell32 = ctypes.windll.shell32
        kernel32 = ctypes.windll.kernel32
        shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
        shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel32.LocalFree.restype = wintypes.HLOCAL
        ptr = shell32.CommandLineToArgvW(command, ctypes.byref(argc))
        if not ptr:
            raise ValueError('命令行参数解析失败（CommandLineToArgvW 返回空）')
        try:
            argv = [ptr[i] for i in range(argc.value)]
        finally:
            kernel32.LocalFree(ptr)
    else:
        argv = shlex.split(command, posix=True)
    argv = [str(a) for a in argv if isinstance(a, str) and a != '']
    if not argv:
        raise ValueError('探针命令解析后为空，拒绝启动子进程')
    return argv


def _terms(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return [x for x in value if x]
    raise ValueError('contains / not_contains 须为字符串或字符串数组')


def _validate_argv(item: dict, pid: str) -> list[str]:
    raw_argv = item.get('argv')
    if raw_argv is not None:
        if not isinstance(raw_argv, list) or not raw_argv or any(not isinstance(x, str) or not x for x in raw_argv):
            raise ValueError(f'探针 {pid} argv 须为非空字符串数组')
        return list(raw_argv)
    command = item.get('command')
    if not isinstance(command, str) or not command.strip():
        raise ValueError(f'探针 {pid} 缺少要真实执行的 command 或 argv')
    return _split_argv(command)


def run_probes(work, spec: dict, allow_shell: bool = False) -> dict:
    root = _work_root(work)
    if not isinstance(spec, dict):
        raise ValueError('探针 spec 须为 JSON 对象')
    raw_artifacts = spec.get('artifacts')
    if not isinstance(raw_artifacts, list) or not raw_artifacts:
        raise ValueError('spec.artifacts 必须列出本次被测的业务成品/改动文件相对路径（非空数组），用于绑定探针与成品版本')
    artifacts = {}
    for rel in raw_artifacts:
        name = _rel_file(root, rel, '被测成品')
        artifacts[name] = state.file_sha(root / name)
    raw_probes = spec.get('probes')
    if not isinstance(raw_probes, list) or not raw_probes:
        raise ValueError('spec.probes 至少包含一个探针')

    run_id = spec.get('run_id') or ('pr-' + uuid.uuid4().hex[:16])
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ValueError('run_id 须为 4-64 位以字母/数字开头的字母、数字、下划线或连字符')
    run_dir = _resolve_inside(root, f'reports/probes/{run_id}', '探针运行目录')
    if run_dir.exists():
        raise ValueError('探针运行目录已存在，运行记录不可覆盖；请生成新的 run_id 重新运行')

    timeout_default = spec.get('timeout', 120)
    if not isinstance(timeout_default, int) or not (1 <= timeout_default <= 600):
        raise ValueError('timeout 须为 1-600 秒整数')

    staged = []
    seen_ids = set()
    records = []
    for index, item in enumerate(raw_probes):
        if not isinstance(item, dict):
            raise ValueError('每个探针须为 JSON 对象')
        pid = item.get('id') or f'probe-{index + 1}'
        if not isinstance(pid, str) or not PROBE_ID_RE.fullmatch(pid) or pid in seen_ids:
            raise ValueError('探针 id 须为唯一的字母/数字/下划线/连字符标识: ' + str(pid))
        seen_ids.add(pid)
        category = item.get('category')
        if not isinstance(category, str) or not category.strip():
            raise ValueError(f'探针 {pid} 缺少 category（攻击面类别）')
        category = category.strip()
        mode = item.get('mode', 'command')
        log_rel = f'reports/probes/{run_id}/{pid}.log'
        log_dest = _resolve_inside(root, log_rel, f'探针 {pid} 日志')
        if log_dest.parent != run_dir:
            raise ValueError(f'探针 {pid} 日志路径解析异常，拒绝写入')
        started = time.monotonic()
        record_extra = {}
        if mode == 'manual':
            ev_ref = item.get('evidence')
            ev_path, line_no = checklist.evidence_reference(ev_ref)
            ev_rel = _rel_file(root, ev_path, f'探针 {pid} 手工核查证据')
            ev_full_sha = state.file_sha(_resolve_inside(root, ev_rel, '手工核查证据'))
            ev_slice_sha = checklist.evidence(root, ev_ref)
            observed = item.get('observed')
            if not isinstance(observed, str) or len(observed.strip()) < 6:
                raise ValueError(f'探针 {pid} manual 模式须给出 ≥6 字的具体实测观察 observed')
            body = (f'probe_id: {pid}\ncategory: {category}\nmode: manual\nevidence: {ev_rel}\n'
                    f'evidence_file_sha256: {ev_full_sha}\nevidence_line: {line_no}\n'
                    f'evidence_slice_sha256: {ev_slice_sha}\nobserved: {observed.strip()}\n').encode('utf-8')
            ok = True
            exit_code = None
            expected_exit = None
            command = None
            record_extra = {
                'evidence_path': ev_rel, 'evidence_ref': ev_ref, 'evidence_line': line_no,
                'evidence_file_sha256': ev_full_sha, 'evidence_slice_sha256': ev_slice_sha,
                'observed': observed.strip(),
            }
        elif mode == 'command':
            use_shell = bool(item.get('shell') or item.get('allow_shell') or spec.get('shell'))
            if use_shell and not allow_shell:
                raise ValueError(f'探针 {pid} 请求 shell 执行，但未获显式运行授权（--allow-shell）；默认只允许无 shell 的参数表执行')
            argv = None if use_shell else _validate_argv(item, pid)
            command = item.get('command') if use_shell else argv
            expected_exit = item.get('expected_exit', 0)
            if not isinstance(expected_exit, int):
                raise ValueError(f'探针 {pid} expected_exit 须为整数退出码')
            timeout = item.get('timeout', timeout_default)
            if not isinstance(timeout, int) or not (1 <= timeout <= 600):
                raise ValueError(f'探针 {pid} timeout 须为 1-600 秒整数')
            must_have = _terms(item.get('contains'))
            must_not = _terms(item.get('not_contains'))
            timed_out = False
            try:
                proc = subprocess.run(command, shell=use_shell, cwd=str(root), env=_clean_env(),
                                      capture_output=True, text=True, encoding='utf-8',
                                      errors='replace', timeout=timeout)
                code = proc.returncode
                out, err = proc.stdout or '', proc.stderr or ''
            except (OSError, subprocess.SubprocessError) as exc:
                timed_out = isinstance(exc, subprocess.TimeoutExpired)
                code = -9 if timed_out else -1
                if timed_out:
                    raw_o = exc.stdout or b''
                    raw_e = exc.stderr or b''
                    out = raw_o.decode('utf-8', 'replace') if isinstance(raw_o, bytes) else str(raw_o)
                    err = raw_e.decode('utf-8', 'replace') if isinstance(raw_e, bytes) else str(raw_e)
                    err += '\n[TIMEOUT]'
                else:
                    out, err = '', str(exc)
            combined = out + '\n' + err
            ok = (not timed_out and code == expected_exit
                  and all(t in combined for t in must_have)
                  and not any(t in combined for t in must_not))
            body = (f'probe_id: {pid}\ncategory: {category}\nmode: command\nshell: {use_shell}\n'
                    f'argv/command: {command}\n'
                    f'exit_code: {code}\nexpected_exit: {expected_exit}\ncontains: {must_have}\n'
                    f'not_contains: {must_not}\nok: {ok}\n\n--- STDOUT ---\n{out}\n\n--- STDERR ---\n{err}\n'
                    ).encode('utf-8', 'replace')[:MAX_LOG_BYTES]
            exit_code = code
            record_extra = {'shell': use_shell, 'argv': argv if isinstance(argv, list) else None}
        else:
            raise ValueError(f'探针 {pid} mode 只能是 command 或 manual')

        duration_ms = int((time.monotonic() - started) * 1000)
        staged.append((log_dest, body))
        rec = {
            'id': pid, 'category': category, 'mode': mode,
            'command': (command if isinstance(command, str) else None),
            'exit_code': exit_code, 'expected_exit': expected_exit, 'ok': bool(ok),
            'duration_ms': duration_ms, 'log': log_rel,
            'log_sha256': state.sha(body),
        }
        rec.update(record_extra)
        records.append(rec)

    spec_payload = {**spec, 'run_id': run_id}
    spec_bytes = state.canonical(spec_payload) + b'\n'
    run_dir.mkdir(parents=True, exist_ok=False)
    state.atomic_file(run_dir / 'spec.json', spec_bytes)
    for path, body in staged:
        state.atomic_file(path, body)
    doc = {
        'schema': 2,
        'run_id': run_id,
        'workspace': str(root),
        'origin_workspace': str(root),
        'at': state.stamp(),
        'spec_file': f'reports/probes/{run_id}/spec.json',
        'spec_sha256': state.sha(spec_bytes),
        'artifacts': artifacts,
        'all_ok': all(r['ok'] for r in records),
        'probes': records,
    }
    state.atomic_file(run_dir / 'run.json', state.canonical(doc) + b'\n')
    return doc


def load_run(work, run_id: str) -> dict:
    root = _work_root(work)
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ValueError('非法 probe_run_id（禁止路径字符）')
    run_dir = _resolve_inside(root, f'reports/probes/{run_id}', '探针运行目录')
    path = _resolve_inside(root, f'reports/probes/{run_id}/run.json', '探针运行台账')
    if not path.is_file():
        raise ValueError('找不到探针运行记录 ' + run_id + '；请先运行 scripts/probe_runner.py run 或确认快照含 run.json')
    doc = state.read_json(path)
    if not isinstance(doc, dict) or doc.get('run_id') != run_id or not isinstance(doc.get('probes'), list):
        raise ValueError('探针运行记录格式损坏 ' + run_id)
    return doc


def verify_run(work, run_id: str, probe_ids=None) -> tuple[dict, dict]:
    """Verify run binding to THIS workspace's relative files, spec, logs and manual originals.

    Does not require the original absolute workspace path so an archived run can be verified
    inside the receiver's continuation copy (R4-04).
    """
    root = _work_root(work)
    doc = load_run(root, run_id)
    run_dir = _resolve_inside(root, f'reports/probes/{run_id}', '探针运行目录')

    # Verify frozen spec.json if recorded (R4-04: run ledger + spec must be present together)
    spec_rel = doc.get('spec_file') or f'reports/probes/{run_id}/spec.json'
    if doc.get('spec_sha256'):
        spec_dest = _resolve_inside(root, spec_rel, '探针 spec 判据文件')
        if not spec_dest.is_file():
            raise ValueError(f'探针运行 {run_id} 缺少 spec 判据文件 {spec_rel}，无法确认探针条件未被改动')
        if state.file_sha(spec_dest) != doc['spec_sha256']:
            raise ValueError(f'探针运行 {run_id} 的 spec.json 哈希与台账记录不符（探针判据被改动）')

    artifacts = doc.get('artifacts')
    if not isinstance(artifacts, dict) or not artifacts:
        raise ValueError('探针运行记录缺少绑定成品 artifacts')
    for rel, sha in artifacts.items():
        clean = _rel_file(root, rel, '探针绑定成品')
        now = state.file_sha(_resolve_inside(root, clean, '探针绑定成品'))
        if now != sha:
            raise ValueError(f'探针运行后成品文件已被修改（{clean}）：旧探针结果不能证明当前版本，请对当前成品重跑探针')
    by_id = {p.get('id'): p for p in doc['probes'] if isinstance(p, dict) and p.get('id')}
    wanted = list(probe_ids) if probe_ids is not None else list(by_id)
    if not wanted:
        raise ValueError('探针运行记录没有任何可用探针')
    selected = {}
    for pid in wanted:
        p = by_id.get(pid)
        if p is None:
            raise ValueError(f'探针运行记录中不存在探针 id: {pid}')
        if p.get('ok') is not True:
            raise ValueError(f'探针 {pid} 实测未通过（ok=false），先解决问题并重跑探针再送审')
        clean_log = _rel_file(root, p.get('log'), f'探针 {pid} 日志')
        if state.file_sha(_resolve_inside(root, clean_log, '探针日志')) != p.get('log_sha256'):
            raise ValueError(f'探针 {pid} 日志文件在运行后被修改（哈希不符），请重跑探针')
        if p.get('mode') == 'manual':
            # R4-02: re-check original manual evidence full-file hash (and selected slice if line-bound)
            ev_rel_raw = p.get('evidence_path')
            if not ev_rel_raw or p.get('evidence_file_sha256') is None:
                raise ValueError(f'手工探针 {pid} 缺少原始证据路径或整文件哈希绑定（旧格式台账不可复算），请重跑探针')
            clean_ev = _rel_file(root, ev_rel_raw, f'手工探针 {pid} 原证据')
            cur_full = state.file_sha(_resolve_inside(root, clean_ev, '手工探针原证据'))
            if cur_full != p.get('evidence_file_sha256'):
                raise ValueError(f'手工探针 {pid} 引用的原证据 {clean_ev} 在探针后已被修改或删除（整文件哈希不符），旧手工探针作废，请重跑')
            if p.get('evidence_line') is not None and p.get('evidence_slice_sha256'):
                cur_slice = checklist.evidence(root, p.get('evidence_ref'))
                if cur_slice != p.get('evidence_slice_sha256'):
                    raise ValueError(f'手工探针 {pid} 引用的原证据行 {ev_rel_raw} 指定区段已变化，旧手工探针作废')
        selected[pid] = p
    return doc, selected


def self_test() -> int:
    import tempfile
    from unittest.mock import patch
    with tempfile.TemporaryDirectory(prefix='erp-probe-') as td:
        work = Path(td).resolve()
        (work / 'out.txt').write_text('value=OK\n', encoding='utf-8')
        (work / 'notes.md').write_text('manual inspection notes for callers\n', encoding='utf-8')
        spec = {
            'artifacts': ['out.txt'],
            'probes': [
                {'id': 'p1', 'category': 'boundary', 'command': f'"{sys.executable}" -c "print(\'OK-1\')"', 'contains': 'OK-1'},
                {'id': 'p2', 'category': 'failure_recovery',
                 'command': f'"{sys.executable}" -c "import sys; sys.exit(3)"', 'expected_exit': 3},
                {'id': 'p3', 'category': 'compat_caller', 'mode': 'manual', 'evidence': 'notes.md',
                 'observed': '核对了两个调用方签名均匹配'},
            ],
        }
        doc = run_probes(work, spec)
        assert doc['all_ok'] and len(doc['probes']) == 3
        _run, sel = verify_run(work, doc['run_id'], ['p1', 'p2', 'p3'])
        assert len(sel) == 3
        # R4-SEC-01: shell metacharacters in command string are NOT interpreted as shell operators
        inj_out = work / 'injected.txt'
        inj = run_probes(work, {'artifacts': ['out.txt'], 'run_id': 'inj-check', 'probes': [
            {'id': 'inj', 'category': 'security_scope', 'command': 'python -c "print(123)" > injected.txt', 'expected_exit': 0}
        ]})
        # Without shell, argv is ['python', '-c', 'print(123)', '>', 'injected.txt'] -> print ignores extra argv, no file created via shell redirect
        assert not inj_out.exists(), '探针未经 shell 执行时不允许 shell 重定向写出文件'
        # shell=True without allow_shell is refused before any run directory is created
        try:
            run_probes(work, {'artifacts': ['out.txt'], 'run_id': 'shell-denied', 'probes': [
                {'id': 'sh', 'category': 'boundary', 'shell': True, 'command': 'echo hi > s.txt', 'contains': 'hi'}]})
        except ValueError:
            pass
        else:
            raise AssertionError('未授权 shell 探针未被拒绝')
        assert not (work / 'reports' / 'probes' / 'shell-denied').exists(), '被拒 shell 探针不得产生目录或写入'
        # R4-SEC-01: CODEBUDDY_SAFE_DELETE_ENABLED preserved in child env
        env_before = os.environ.get('CODEBUDDY_SAFE_DELETE_ENABLED')
        with patch.dict(os.environ, {'CODEBUDDY_SAFE_DELETE_ENABLED': '1'}):
            with patch('subprocess.run') as m_run:
                m_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout='ok', stderr='')
                run_probes(work, {'artifacts': ['out.txt'], 'run_id': 'env-check', 'probes': [
                    {'id': 'e1', 'category': 'boundary', 'argv': ['python', '-c', 'print(1)'], 'contains': 'ok'}]})
                assert m_run.called
                _, kwargs = m_run.call_args
                assert kwargs.get('shell') is False
                assert kwargs['env'].get('CODEBUDDY_SAFE_DELETE_ENABLED') == '1', '安全删除开关被探针篡改'
        # Negative: artifact changed after probing
        (work / 'out.txt').write_text('value=CHANGED\n', encoding='utf-8')
        try:
            verify_run(work, doc['run_id'])
        except ValueError:
            pass
        else:
            raise AssertionError('修改成品后探针绑定未被拒绝')
        (work / 'out.txt').write_text('value=OK\n', encoding='utf-8')
        verify_run(work, doc['run_id'])
        # R4-02: manual original evidence edited -> verify_run rejects
        (work / 'notes.md').write_text('edited original manual evidence content\n', encoding='utf-8')
        try:
            verify_run(work, doc['run_id'], ['p3'])
        except ValueError:
            pass
        else:
            raise AssertionError('修改手工原证据后手工探针绑定未被拒绝')
        # Negative: failed probe cannot pass verification
        bad = run_probes(work, {'artifacts': ['out.txt'], 'probes': [
            {'id': 'bad', 'category': 'boundary', 'command': f'"{sys.executable}" -c "print(\'boom\')"', 'contains': 'NEVER'}]})
        assert not bad['all_ok']
        try:
            verify_run(work, bad['run_id'])
        except ValueError:
            pass
        else:
            raise AssertionError('失败探针被错误放行')
        # R4-04: receiver copy in a different absolute directory can verify archived run
        with tempfile.TemporaryDirectory(prefix='erp-probe-recv-') as td2:
            recv = Path(td2).resolve()
            import shutil
            shutil.copytree(work / 'reports' / 'probes' / doc['run_id'], recv / 'reports' / 'probes' / doc['run_id'])
            shutil.copyfile(work / 'out.txt', recv / 'out.txt')
            shutil.copyfile(work / 'notes.md', recv / 'notes.md')
            # restore original notes.md content on both
            orig_notes = 'manual inspection notes for callers\n'
            (work / 'notes.md').write_text(orig_notes, encoding='utf-8')
            (recv / 'notes.md').write_text(orig_notes, encoding='utf-8')
            verify_run(recv, doc['run_id'], ['p1', 'p3'])
        # Negative: run_id traversal and overwrite
        for rid in ('../escape', '..', 'ab', '-bad'):
            try:
                load_run(work, rid)
            except ValueError:
                pass
            else:
                raise AssertionError('run_id 路径穿越未被拒绝')
        try:
            run_probes(work, {**spec, 'run_id': doc['run_id']})
        except ValueError:
            pass
        else:
            raise AssertionError('覆盖已有探针运行被允许')
    print('[PASS] probe_runner 自测通过：无shell参数表执行/安全环境保留/授权shell拒绝、成品与手工原证据绑定、接收副本跨目录复算、日志/越界/覆盖防护')
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest='action')
    r = sub.add_parser('run')
    r.add_argument('--workspace', required=True)
    r.add_argument('--spec', type=Path, required=True)
    r.add_argument('--allow-shell', action='store_true', help='显式授权探针使用 shell 执行（默认拒绝）')
    v = sub.add_parser('verify')
    v.add_argument('--workspace', required=True)
    v.add_argument('--run-id', required=True)
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    try:
        if args.action == 'run':
            result = run_probes(args.workspace, state.read_json(args.spec), allow_shell=bool(args.allow_shell))
            print(state.canonical(result).decode('utf-8'))
            return 0 if result['all_ok'] else 1
        if args.action == 'verify':
            doc, sel = verify_run(args.workspace, args.run_id)
            print(state.canonical({'ok': True, 'run_id': doc['run_id'], 'probes': sorted(sel)}).decode('utf-8'))
            return 0
        ap.print_help()
        return 2
    except (ValueError, OSError, KeyError, TypeError) as exc:
        print(state.canonical({'state': 'REJECT', 'reason': str(exc)}).decode('utf-8'))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
