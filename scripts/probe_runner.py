#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run real verification probes and bind their results to exact deliverable hashes.

Why this exists: a model writing `"observed": "pass"` in a self-check is only self-report.
This runner actually executes the declared probe commands (or records a manual inspection
against a real evidence file), writes one immutable log per probe, and records the SHA-256 of
the business artifacts at probe time. quality.self_check / quality.candidate later re-check
that those artifacts have NOT changed since the probes ran.

Usage:
  python scripts/probe_runner.py run --workspace <dir> --spec <spec.json>
  python scripts/probe_runner.py verify --workspace <dir> --run-id <id>
  python scripts/probe_runner.py --self-test

spec.json example:
{
  "artifacts": ["out.txt"],
  "probes": [
    {"id": "p-boundary", "category": "boundary", "command": "python -c \"print('OK')\"", "contains": "OK"},
    {"id": "p-bad", "category": "failure_recovery", "command": "python -c \"import sys; sys.exit(2)\"", "expected_exit": 2},
    {"id": "p-doc", "category": "compat_caller", "mode": "manual", "evidence": "notes.md", "observed": "逐项核对调用方兼容"}
  ]
}
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from protocol_lib import checklist, state  # noqa: E402

RUN_ID_RE = re.compile(r'^[A-Za-z0-9_-]{4,64}$')
PROBE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
MAX_LOG_BYTES = 40000


def _work_root(work) -> Path:
    root = Path(work).resolve()
    if not root.is_dir():
        raise ValueError('工作区目录不存在: ' + str(work))
    return root


def _rel_file(work: Path, rel, label: str) -> str:
    if not isinstance(rel, str) or not rel.strip():
        raise ValueError(label + ' 须为工作区相对文件路径')
    clean = rel.strip().replace('\\', '/')
    try:
        dest = state.runtime_file(work, clean)
    except ValueError:
        raise ValueError(f'{label} 路径越出工作区: {rel}')
    if not dest.is_file():
        raise ValueError(f'{label} 文件不存在: {clean}')
    return dest.relative_to(work).as_posix()


def _clean_env() -> dict:
    env = dict(os.environ)
    pp = env.get('PYTHONPATH', '')
    if 'sandbox-center-runtime-kit' in pp.replace('/', '\\'):
        env.pop('PYTHONPATH', None)
    env['PYTHONUTF8'] = '1'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['CODEBUDDY_SAFE_DELETE_ENABLED'] = '0'
    return env


def _terms(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return [x for x in value if x]
    raise ValueError('contains / not_contains 须为字符串或字符串数组')


def run_probes(work, spec: dict) -> dict:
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
        raise ValueError('run_id 只能包含 4-64 位字母、数字、下划线或连字符')
    run_dir = root / 'reports' / 'probes' / run_id
    if run_dir.exists():
        raise ValueError('探针运行目录已存在，运行记录不可覆盖；请生成新的 run_id 重新运行')

    timeout_default = spec.get('timeout', 120)
    if not isinstance(timeout_default, int) or not (1 <= timeout_default <= 600):
        raise ValueError('timeout 须为 1-600 秒整数')

    staged_logs = []
    seen_ids = set()
    records = []
    for index, item in enumerate(raw_probes):
        if not isinstance(item, dict):
            raise ValueError('每个探针须为 JSON 对象')
        pid = item.get('id') or f'probe-{index + 1}'
        if not isinstance(pid, str) or not PROBE_ID_RE.fullmatch(pid) or pid in seen_ids:
            raise ValueError('探针 id 须为唯一的小写字母/数字/下划线/连字符标识: ' + str(pid))
        seen_ids.add(pid)
        category = item.get('category')
        if not isinstance(category, str) or not category.strip():
            raise ValueError(f'探针 {pid} 缺少 category（攻击面类别）')
        category = category.strip()
        mode = item.get('mode', 'command')
        log_rel = f'reports/probes/{run_id}/{pid}.log'
        started = time.monotonic()
        if mode == 'manual':
            ev_ref = item.get('evidence')
            ev_path, _line = checklist.evidence_reference(ev_ref)
            ev_rel = _rel_file(root, ev_path, f'探针 {pid} 手工核查证据')
            ev_sha = checklist.evidence(root, ev_ref)
            observed = item.get('observed')
            if not isinstance(observed, str) or len(observed.strip()) < 6:
                raise ValueError(f'探针 {pid} manual 模式须给出 ≥6 字的具体实测观察 observed')
            body = (f'probe_id: {pid}\ncategory: {category}\nmode: manual\nevidence: {ev_rel}\n'
                    f'evidence_sha256: {ev_sha}\nobserved: {observed.strip()}\n').encode('utf-8')
            ok = True
            exit_code = None
            expected_exit = None
            command = None
        elif mode == 'command':
            command = item.get('command')
            if not isinstance(command, str) or not command.strip():
                raise ValueError(f'探针 {pid} 缺少要真实执行的 command')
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
                proc = subprocess.run(command, shell=True, cwd=str(root), env=_clean_env(),
                                      capture_output=True, text=True, encoding='utf-8',
                                      errors='replace', timeout=timeout)
                code = proc.returncode
                out, err = proc.stdout or '', proc.stderr or ''
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                code = -9
                out = exc.stdout.decode('utf-8', 'replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
                err = (exc.stderr.decode('utf-8', 'replace') if isinstance(exc.stderr, bytes) else (exc.stderr or '')) + '\n[TIMEOUT]'
            combined = out + '\n' + err
            ok = (not timed_out and code == expected_exit
                  and all(t in combined for t in must_have)
                  and not any(t in combined for t in must_not))
            body = (f'probe_id: {pid}\ncategory: {category}\nmode: command\ncommand: {command}\n'
                    f'exit_code: {code}\nexpected_exit: {expected_exit}\ncontains: {must_have}\n'
                    f'not_contains: {must_not}\nok: {ok}\n\n--- STDOUT ---\n{out}\n\n--- STDERR ---\n{err}\n'
                    ).encode('utf-8', 'replace')[:MAX_LOG_BYTES]
            exit_code = code
        else:
            raise ValueError(f'探针 {pid} mode 只能是 command 或 manual')

        duration_ms = int((time.monotonic() - started) * 1000)
        staged_logs.append((run_dir / f'{pid}.log', body))
        records.append({
            'id': pid, 'category': category, 'mode': mode, 'command': command,
            'exit_code': exit_code, 'expected_exit': expected_exit, 'ok': bool(ok),
            'duration_ms': duration_ms, 'log': log_rel,
            'log_sha256': state.sha(body),
        })

    run_dir.mkdir(parents=True, exist_ok=False)
    for path, body in staged_logs:
        state.atomic_file(path, body)
    doc = {
        'schema': 1,
        'run_id': run_id,
        'workspace': str(root),
        'at': state.stamp(),
        'spec_sha256': state.sha(state.canonical({**spec, 'run_id': run_id})),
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
    path = root / 'reports' / 'probes' / run_id / 'run.json'
    if not path.is_file():
        raise ValueError('找不到探针运行记录 ' + run_id + '；请先运行 scripts/probe_runner.py run')
    doc = state.read_json(path)
    if not isinstance(doc, dict) or doc.get('run_id') != run_id or not isinstance(doc.get('probes'), list):
        raise ValueError('探针运行记录格式损坏 ' + run_id)
    return doc


def verify_run(work, run_id: str, probe_ids=None) -> tuple[dict, dict]:
    """Verify run binding to THIS workspace, unchanged artifacts and untampered logs.

    Returns (run_doc, {probe_id: probe_record}) for the requested probe_ids (or all when None).
    """
    root = _work_root(work)
    doc = load_run(root, run_id)
    if os.path.normcase(str(Path(doc.get('workspace', '')).resolve())) != os.path.normcase(str(root)):
        raise ValueError('探针运行记录的工作区与当前工作区不一致，请在当前工作区重跑探针')
    artifacts = doc.get('artifacts')
    if not isinstance(artifacts, dict) or not artifacts:
        raise ValueError('探针运行记录缺少绑定成品 artifacts')
    for rel, sha in artifacts.items():
        clean = _rel_file(root, rel, '探针绑定成品')
        now = state.file_sha(root / clean)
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
        log_rel = p.get('log')
        clean_log = _rel_file(root, log_rel, f'探针 {pid} 日志')
        if state.file_sha(root / clean_log) != p.get('log_sha256'):
            raise ValueError(f'探针 {pid} 日志文件在运行后被修改（哈希不符），请重跑探针')
        selected[pid] = p
    return doc, selected


def self_test() -> int:
    import tempfile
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
        # Negative: run_id traversal and overwrite
        for rid in ('../escape', '..'):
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
    print('[PASS] probe_runner 自测通过：真实命令执行/退出码与 contains 判定、手工证据记录、成品修改绑定拦截、日志/越界/覆盖防护')
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest='action')
    r = sub.add_parser('run')
    r.add_argument('--workspace', required=True)
    r.add_argument('--spec', type=Path, required=True)
    v = sub.add_parser('verify')
    v.add_argument('--workspace', required=True)
    v.add_argument('--run-id', required=True)
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    try:
        if args.action == 'run':
            result = run_probes(args.workspace, state.read_json(args.spec))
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
