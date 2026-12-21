"""r31 V-03: parent-workspace hook routing and decision-to-task fingerprint binding."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from protocol_lib import state

SCRIPTS = Path(__file__).resolve().parent
CHECKS = []


def check(name, ok, detail=''):
    CHECKS.append(bool(ok))
    print('[PASS]' if ok else '[FAIL]', name, detail)


def run(script, *args, stdin='', cwd=None):
    return subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / script), *args],
                          input=stdin, capture_output=True, text=True, encoding='utf-8',
                          cwd=str(cwd or SCRIPTS), timeout=60)


def project(root, rows):
    root.mkdir(parents=True)
    proc = run('task_guard.py', '--root', str(root), '--init', root.name, '--session-id', 's')
    if proc.returncode != 0:
        raise RuntimeError(proc.stdout + proc.stderr)
    plan = state.read_json(root / 'TASK_FLOW.json')
    plan.update(required=[row['id'] for row in rows], session_id='s', mode='full')
    state.atomic_file(root / 'TASK_FLOW.json', state.canonical(plan))
    lines = []
    for row in rows:
        lines.append('- [ ] %s %s' % (row['id'], row['goal']))
        lines.append('  - 验收判据：' + row['criterion'])
        lines.append('  - 依赖：' + ('、'.join(row.get('depends_on') or []) or '无'))
        lines.append('  - 写集：' + '、'.join(row.get('writes') or []))
    (root / 'PENDING.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def event(cwd, dest):
    return {'hook_event_name': 'PreToolUse', 'session_id': 's', 'cwd': str(cwd),
            'tool_name': 'Write', 'tool_input': {'file_path': str(dest)}}


def decision(root, wid, rows, kind):
    payload = {'task_id': root.name, 'wave_id': wid,
               'items': [{'id': row['id'], 'criterion': row['criterion'], 'writes': row['writes'],
                          'depends_on': row.get('depends_on') or []} for row in rows],
               'host': {'platform': 'fixture-host', 'subagent_tool': 'Agent', 'available': True,
                        'max_slots': 4, 'evidence': ['host tool list']},
               'model': {'name': 'fixture-model', 'tier': 'fixture-tier',
                         'evidence': ['fixture model record'], 'verify': ''},
               'authorization': {'parallel': True, 'source': 'fixture authorization',
                                 'evidence': ['fixture prompt']},
               'decision': kind, 'evidence': ['PENDING.md']}
    if kind == 'serial':
        payload.update(reason_code='write_conflict', reason='All acceptance items write one shared output')
    path = root / (wid + '.json')
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return path, payload


def configured_hook_command():
    proc = run('hooks.py', '--cli')
    config = json.loads(proc.stdout)
    return config['hooks']['PreToolUse'][0]['hooks'][0]['command']


def wrapper(command, cwd, payload):
    proc = subprocess.run(command, shell=True, input=json.dumps(payload), capture_output=True,
                          text=True, encoding='utf-8', cwd=str(cwd), timeout=60)
    try:
        return proc.returncode, json.loads(proc.stdout), proc.stderr
    except ValueError:
        return proc.returncode, {'raw': proc.stdout}, proc.stderr


def direct(root, payload):
    proc = run('task_guard.py', '--root', str(root), '--hook', '--hook-host', 'cli',
               stdin=json.dumps(payload))
    return proc.returncode, json.loads(proc.stdout), proc.stderr


def denied(out):
    return (out.get('hookSpecificOutput') or {}).get('permissionDecision') == 'deny'


def reason(out):
    return (out.get('hookSpecificOutput') or {}).get('permissionDecisionReason', '')


def self_test():
    with tempfile.TemporaryDirectory(prefix='r31-hooks-') as temp:
        base = Path(temp).resolve()
        ws = base / 'workspace'
        ws.mkdir()
        command = configured_hook_command()

        complex_rows = [
            {'id': 'a-01', 'goal': '目标A', 'criterion': 'A exact', 'writes': ['out/a.md']},
            {'id': 'b-01', 'goal': '目标B', 'criterion': 'B exact', 'writes': ['out/b.md']},
            {'id': 'c-01', 'goal': '目标C', 'criterion': 'C exact', 'writes': ['out/c.md']},
        ]
        complex_root = ws / 'complex'
        project(complex_root, complex_rows)
        single_root = ws / 'single'
        project(single_root, [{'id': 's-01', 'goal': '单任务', 'criterion': 'S exact', 'writes': ['out/s.md']}])

        # parent cwd + absolute/relative targets route to the child project and deny without decision
        for label, dest in [('absolute', complex_root / 'out/a.md'), ('relative', 'complex/out/a.md')]:
            rc, out, err = wrapper(command, ws, event(ws, dest))
            check('parent-%s-no-decision-deny' % label, rc == 0 and denied(out) and 'DISPATCH-DECIDE' in reason(out),
                  reason(out)[:160] or err[:120])
        rc, out, err = direct(complex_root, event(complex_root, complex_root / 'out/a.md'))
        check('project-root-no-decision-deny', rc == 0 and denied(out) and 'DISPATCH-DECIDE' in reason(out), reason(out)[:160])
        rc, out, err = wrapper(command, ws, event(ws, single_root / 'out/s.md'))
        check('parent-single-task-allow', rc == 0 and out.get('continue') is True, str(out)[:160])

        # exact valid serial decision remains reusable through the parent wrapper
        serial_rows = [
            {'id': 'a-01', 'goal': '目标A', 'criterion': 'A exact', 'writes': ['out/shared.md']},
            {'id': 'b-01', 'goal': '目标B', 'criterion': 'B exact', 'writes': ['out/shared.md']},
            {'id': 'c-01', 'goal': '目标C', 'criterion': 'C exact', 'writes': ['out/shared.md']},
        ]
        serial_root = ws / 'serial'
        project(serial_root, serial_rows)
        dec_path, dec_payload = decision(serial_root, 'w1', serial_rows, 'serial')
        proc = run('dispatch_guard.py', '--root', str(serial_root), '--decide', str(dec_path))
        check('serial-decision-recorded', proc.returncode == 0, proc.stdout[-160:])
        for label, dest in [('absolute', serial_root / 'out/shared.md'), ('relative', 'serial/out/shared.md')]:
            rc, out, err = wrapper(command, ws, event(ws, dest))
            check('parent-%s-valid-serial-allow' % label, rc == 0 and out.get('continue') is True, str(out)[:160])

        # parallel decision without plan must point to DISPATCH-PLAN
        parallel_root = ws / 'parallel'
        project(parallel_root, complex_rows)
        p_path, p_payload = decision(parallel_root, 'w1', complex_rows, 'parallel')
        proc = run('dispatch_guard.py', '--root', str(parallel_root), '--decide', str(p_path))
        check('parallel-decision-recorded', proc.returncode == 0, proc.stdout[-160:])
        rc, out, err = wrapper(command, ws, event(ws, parallel_root / 'out/a.md'))
        check('parent-parallel-no-plan-deny', rc == 0 and denied(out) and 'DISPATCH-PLAN' in reason(out), reason(out)[:180])

        # stale decision after substantive PENDING revisions
        stale_root = ws / 'stale'
        project(stale_root, serial_rows)
        s_path, s_payload = decision(stale_root, 'w1', serial_rows, 'serial')
        proc = run('dispatch_guard.py', '--root', str(stale_root), '--decide', str(s_path))
        check('stale-fixture-decision-recorded', proc.returncode == 0, proc.stdout[-160:])
        rc, out, err = wrapper(command, ws, event(ws, stale_root / 'out/shared.md'))
        check('stale-fixture-initial-allow', rc == 0 and out.get('continue') is True, str(out)[:160])
        pending = stale_root / 'PENDING.md'
        original = pending.read_text('utf-8')
        mutations = [
            ('goal', '目标B', '目标B修订'),
            ('criterion', 'B exact', 'B exact revised'),
            ('dependency', '  - 依赖：无\n  - 写集：out/shared.md', '  - 依赖：a-01\n  - 写集：out/shared.md'),
            ('writes', '  - 写集：out/shared.md', '  - 写集：out/b.md'),
        ]
        for label, old, new in mutations:
            pending.write_text(original.replace(old, new, 1), encoding='utf-8')
            rc, out, err = wrapper(command, ws, event(ws, stale_root / 'out/shared.md'))
            check('stale-%s-deny' % label, rc == 0 and denied(out) and 'DISPATCH-DECIDE' in reason(out), reason(out)[:180])
            normal = run('task_guard.py', '--root', str(stale_root))
            normal_out = json.loads(normal.stdout)
            check('stale-%s-normal-entry-dispatch-decide' % label,
                  normal.returncode == 0 and normal_out.get('next_id') == 'DISPATCH-DECIDE',
                  str(normal_out)[:180])
            proc = run('dispatch_guard.py', '--root', str(stale_root), '--decide', str(s_path))
            check('stale-%s-old-decision-not-reused' % label, proc.returncode == 1 and '失效' in proc.stdout, proc.stdout[-180:])
            plan = {'task_id': stale_root.name, 'wave_id': 'w1', 'parent': 'owner', 'sources': ['PENDING.md'],
                    'branches': [{'id': 'a-01', 'question': 'QA', 'criterion': 'A exact', 'writes': ['out/shared.md']}],
                    'single_reason': 'fixture'}
            plan_path = stale_root / 'plan.json'
            plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding='utf-8')
            proc = run('dispatch_guard.py', '--root', str(stale_root), '--plan', str(plan_path))
            check('stale-%s-old-wave-not-reused' % label, proc.returncode == 1 and '失效' in proc.stdout, proc.stdout[-180:])
            pending.write_text(original, encoding='utf-8')
        pending.write_text(original, encoding='utf-8')
        rc, out, err = wrapper(command, ws, event(ws, stale_root / 'out/shared.md'))
        check('unchanged-decision-reusable', rc == 0 and out.get('continue') is True, str(out)[:160])

    passed = sum(CHECKS)
    total = len(CHECKS)
    print('R31-hooks %d/%d' % (passed, total))
    return 0 if passed == total else 1


if __name__ == '__main__':
    sys.exit(self_test())
