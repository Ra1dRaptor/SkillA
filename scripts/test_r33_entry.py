"""r33 V-03 end-to-end checks from real CLI / generated hooks on PENDING + TASK_FLOW fixtures."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
CHECKS = []


def check(name, ok, detail=''):
    CHECKS.append(bool(ok))
    print('[PASS]' if ok else '[FAIL]', name, str(detail)[:220])


def run(script, *args, stdin='', cwd=None):
    return subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / script), *map(str, args)],
                          input=stdin, capture_output=True, text=True, encoding='utf-8',
                          cwd=str(cwd or SCRIPTS), timeout=90)


def jrun(script, *args, stdin='', cwd=None):
    proc = run(script, *args, stdin=stdin, cwd=cwd)
    try:
        return proc.returncode, json.loads(proc.stdout), proc.stderr
    except ValueError:
        return proc.returncode, {'raw': proc.stdout, 'stderr': proc.stderr}, proc.stderr


def write_pending(root, rows):
    lines = []
    for row in rows:
        lines.append('- [ ] %s %s' % (row['id'], row['goal']))
        lines.append('  - 验收判据：' + row['criterion'])
        lines.append('  - 依赖：' + ('、'.join(row.get('depends_on') or []) or '无'))
        lines.append('  - 写集：' + ('、'.join(row.get('writes') or []) or row.get('writes_text', '无')))
    (root / 'PENDING.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def init_project(root, task_id=None, rows=None, daily=True):
    root.mkdir(parents=True, exist_ok=True)
    args = ['--root', str(root), '--init', task_id or root.name]
    if daily:
        args.append('--daily')
    proc = run('task_guard.py', *args)
    if proc.returncode != 0:
        raise RuntimeError(proc.stdout + proc.stderr)
    (root / 'source.txt').write_text('A=2; B=4; C=6\n', encoding='utf-8')
    if rows is not None:
        write_pending(root, rows)
        flow = json.loads((root / 'TASK_FLOW.json').read_text('utf-8-sig'))
        flow.update(required=[row['id'] for row in rows], mode='full')
        (root / 'TASK_FLOW.json').write_text(json.dumps(flow, ensure_ascii=False), encoding='utf-8')


def rows3(prefix='a', n=3, writes=True):
    out = []
    for i in range(1, n + 1):
        ident = f'{prefix}-{i:02d}'
        out.append({'id': ident, 'goal': f'目标 {ident}', 'criterion': f'{ident} 判据',
                    'depends_on': [], 'writes': [f'out/{ident}.md'] if writes else []})
    return out


def decision_payload(root, wid, rows, decision='parallel', **extra):
    payload = {'task_id': json.loads((root / 'TASK_FLOW.json').read_text('utf-8-sig'))['task_id'],
               'wave_id': wid, 'parent': 'owner',
               'items': [{'id': r['id'], 'criterion': r['criterion'],
                          'depends_on': r.get('depends_on') or [], 'writes': r.get('writes') or []}
                         for r in rows],
               'host': {'platform': 'fixture-host', 'subagent_tool': 'Agent', 'available': True,
                        'max_slots': 4, 'evidence': ['host tool list: Agent']},
               'model': {'name': 'fixture-model', 'tier': 'fixture-tier',
                         'evidence': ['fixture model record'], 'verify': ''},
               'authorization': {'parallel': True, 'source': 'fixture authorization', 'evidence': ['prompt']},
               'decision': decision, 'evidence': ['source.txt']}
    if decision == 'serial':
        payload.update(reason_code=extra.pop('reason_code', 'write_conflict'),
                       reason=extra.pop('serial_reason', 'All selected acceptance items must write one shared output'))
    payload.update(extra)
    return payload


def decide(root, wid, rows, decision='parallel', **extra):
    path = root / (wid + '.decide.json')
    payload = decision_payload(root, wid, rows, decision, **extra)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return jrun('dispatch_guard.py', '--root', str(root), '--decide', str(path))


def plan(root, wid, rows, **extra):
    payload = {'task_id': json.loads((root / 'TASK_FLOW.json').read_text('utf-8-sig'))['task_id'],
               'wave_id': wid, 'parent': 'owner', 'sources': ['source.txt'],
               'branches': [{'id': r['id'], 'question': r.get('goal') or ('问题 ' + r['id']), 'criterion': r['criterion'],
                             'writes': r.get('writes') or []} for r in rows],
               'limit': 4}
    payload.update(extra)
    path = root / (wid + '.plan.json')
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return jrun('dispatch_guard.py', '--root', str(root), '--plan', str(path))


def report(root, wid, row, writes=True, evidence=True):
    if writes:
        for rel in row.get('writes') or []:
            folder = root / '_work' / wid / row['id']
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(row['id'] + ' done against source\n', encoding='utf-8')
    payload = {'task_id': json.loads((root / 'TASK_FLOW.json').read_text('utf-8-sig'))['task_id'],
               'wave_id': wid, 'branch_id': row['id'], 'conclusion': row['id'] + ' 已核对',
               'met': True, 'evidence': ['source.txt'] if evidence else []}
    path = root / f'{wid}-{row["id"]}.report.json'
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return jrun('dispatch_guard.py', '--root', str(root), '--report', str(path))


def accept(root, wid, rows, decision='accept', **extra):
    payload = {'task_id': json.loads((root / 'TASK_FLOW.json').read_text('utf-8-sig'))['task_id'],
               'wave_id': wid, 'parent': 'owner', 'decision': decision,
               'note': '父级逐支核对原件与候选', 'originals': ['source.txt'],
               'checks': {r['id']: r['criterion'] for r in rows}}
    if decision == 'withdraw':
        payload.update(note='宿主无运行分支，按实际事件收回', host_event='fixture-no-workers', **extra)
        payload.pop('originals', None)
        payload.pop('checks', None)
    payload.update(extra)
    path = root / f'{wid}.review.json'
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return jrun('dispatch_guard.py', '--root', str(root), '--review', str(path))


def event(cwd, dest, session='fixture'):
    return {'hook_event_name': 'PreToolUse', 'session_id': session, 'cwd': str(cwd),
            'tool_name': 'Write', 'tool_input': {'file_path': str(dest)}}


def hook_cmd():
    code, out, err = jrun('hooks.py', '--cli')
    if code != 0:
        raise RuntimeError(str(err))
    return out['hooks']['PreToolUse'][0]['hooks'][0]['command']


def wrapper(command, cwd, ev):
    proc = subprocess.run(command, shell=True, input=json.dumps(ev), capture_output=True,
                          text=True, encoding='utf-8', cwd=str(cwd), timeout=90)
    try:
        return proc.returncode, json.loads(proc.stdout), proc.stderr
    except ValueError:
        return proc.returncode, {'raw': proc.stdout}, proc.stderr


def denied(out):
    return (out.get('hookSpecificOutput') or {}).get('permissionDecision') == 'deny'


def reason(out):
    return (out.get('hookSpecificOutput') or {}).get('permissionDecisionReason', '')


def self_test():
    with tempfile.TemporaryDirectory(prefix='r33-entry-') as temp:
        base = Path(temp).resolve()
        command = hook_cmd()
        cn = {k: v for k, v in enumerate([])}

        # ---------- A. normal intake IN-* IDs used verbatim end-to-end ----------
        project = base / 'intake-real'
        init_project(project)
        parts = [{'goal': '核对价格', 'criterion': '价格逐项可复算', 'depends_on': []},
                 {'goal': '核对条款', 'criterion': '条款要点对应原文', 'depends_on': []},
                 {'goal': '核对排期', 'criterion': '里程碑与负责人齐全', 'depends_on': []}]
        plan_file = project / 'checklist.json'
        plan_file.write_text(json.dumps(parts, ensure_ascii=False), encoding='utf-8')
        code, submitted, err = jrun('task_guard.py', '--root', str(project), '--submit', '--session-id', 'fixture',
                                    '--event-id', 'r33-intake', '--require-checklist', '--deliverables', '3',
                                    '--write-count', '3', '--plan-file', str(plan_file),
                                    stdin='请核对价格、条款和排期，各输出一份可验收结果。')
        ids = [row['id'] for row in submitted.get('checklist', [])]
        check('A1-submit-creates-uppercase-IN', code == 0 and len(ids) == 3 and all(i.startswith('IN-') for i in ids), ids)
        check('A2-pending-keeps-original-ids', all(i in (project / 'PENDING.md').read_text('utf-8') for i in ids), ids)
        rows_in = []
        for i, row in enumerate(submitted['checklist'], 1):
            rows_in.append({'id': row['id'], 'criterion': row['criterion'],
                            'depends_on': row.get('depends_on') or [], 'writes': [f'out/r{i}.md']})
        code, out, err = decide(project, 'w1', rows_in)
        check('A3-decide-original-IN-ids', code == 0 and out.get('state') == 'PARALLEL_GO', out)
        bad_lower = [{**r, 'id': r['id'].lower()} for r in rows_in]
        code, out, err = decide(project, 'w2', bad_lower)
        check('A4-lowercase-alias-rejected', code == 1 and 'PENDING' in out.get('reason', ''), out)
        code, out, err = plan(project, 'w1', rows_in)
        check('A5-plan-original-IN-ids', code == 0 and out.get('state') == 'RESERVED', out)
        check('A6-wave-records-same-IN-ids', set(out.get('branches', {})) == set(ids), list(out.get('branches', {})))
        for row in rows_in:
            code, out, err = report(project, 'w1', row)
            check('A7-report-' + row['id'], code == 0, out)
        code, out, err = accept(project, 'w1', rows_in)
        check('A8-review-accept-same-ids', code == 0 and out.get('state') == 'REVIEWED', out)
        ledger = json.loads((project / '.protocol-state' / 'dispatch.json').read_text('utf-8'))
        dec = ledger['decisions']['w1']
        wave = ledger['waves']['w1']
        check('A9-ledger-same-ids',
              {i['id'] for i in dec['items']} == set(ids) and set(wave['branches']) == set(ids)
              and set(wave['reports']) == set(ids)
              and set(wave['review']['checks']) == set(ids),
              (list(wave['branches']), list(wave['reports'])))

        # ---------- B. 33 items: register all, legal wave splitting, coverage ----------
        big_rows = []
        for i in range(1, 34):
            ident = f'q-{i:02d}'
            big_rows.append({'id': ident, 'goal': f'核对第{i}份报价单', 'criterion': f'第{i}份金额可复算',
                             'depends_on': [], 'writes': [f'out/{ident}.md']})
        big = base / 'big-33'
        init_project(big, rows=big_rows)
        code, out, err = jrun('task_guard.py', '--root', str(big))
        check('B1-33-entry-asks-decide', code == 0 and out.get('next_id') == 'DISPATCH-DECIDE', out)
        code, out, err = decide(big, 'd1', big_rows)
        check('B2-decide-33-items', code == 0 and out.get('state') == 'PARALLEL_GO' and out['facts']['item_count'] == 33, out)
        code, out, err = plan(big, 'd1', big_rows)
        check('B3-plan-33-autosplit',
              code == 0 and out.get('state') == 'RESERVED' and out.get('wave_total') == 9
              and len(out.get('branches', {})) == 4 and len(out.get('planned_waves', [])) == 9, out)
        ledger = json.loads((big / '.protocol-state' / 'dispatch.json').read_text('utf-8'))
        wids = out['planned_waves']
        all_items = []
        shape = True
        for idx, wid in enumerate(wids, 1):
            w = ledger['waves'][wid]
            shape &= (w['task_id'] == 'big-33' and w['wave_index'] == idx and w['wave_total'] == 9
                      and len(w['branches']) <= 4 and len(w['branches']) >= 1)
            for bid, b in w['branches'].items():
                shape = bool(shape and b['item_id'] == bid and b['goal'] and b['criterion']
                             and isinstance(b['depends_on'], list) and isinstance(b['writes'], list) and b['writes'])
                all_items.append(bid)
            shape &= ('remaining_waves' in w and 'remaining_items' in w)
        check('B4-wave-records-complete-fields', shape, [list(ledger['waves'][w]['branches']) for w in wids][:3])
        check('B5-all-33-covered-once', sorted(all_items) == sorted(r['id'] for r in big_rows), len(all_items))
        code, out, err = report(big, wids[1], big_rows[4])
        check('B6-queued-wave-report-rejected', code == 1 and '前序波次' in out.get('reason', ''), out)
        completed = []
        for wid in wids:
            w = ledger['waves'][wid]
            branch_rows = [r for r in big_rows if r['id'] in w['branches']]
            for r in branch_rows:
                code, out, err = report(big, wid, r)
                if code != 0:
                    check('B7-report-' + wid + '-' + r['id'], False, out)
                    break
            code, out, err = accept(big, wid, branch_rows)
            completed.append(code == 0 and out.get('state') == 'REVIEWED')
        check('B7-all-9-waves-reviewed', all(completed) and len(completed) == 9, completed)
        ledger = json.loads((big / '.protocol-state' / 'dispatch.json').read_text('utf-8'))
        reviewed_branches = sum(len(ledger['waves'][w]['branches']) for w in wids
                                if ledger['waves'][w].get('review', {}).get('state') == 'REVIEWED')
        check('B8-33-items-all-reviewed', reviewed_branches == 33, reviewed_branches)
        code, out, err = jrun('dispatch_guard.py', '--root', str(big), '--status')
        conc = out.get('concurrency', {})
        prog = conc.get('progress', {})
        check('B9-progress-shows-waves',
              len(prog.get('completed_waves', [])) == 9 and prog.get('current_wave') is None
              and conc.get('state') == 'REVIEWED_RECLAIMED', prog)

        # strict dependency cannot share a wave; stays in later wave; slot cap honoured when host=2
        dep_rows = [
            {'id': 's-01', 'goal': '目标1', 'criterion': 'c1', 'depends_on': [], 'writes': ['out/s1.md']},
            {'id': 's-02', 'goal': '目标2', 'criterion': 'c2', 'depends_on': [], 'writes': ['out/s2.md']},
            {'id': 's-03', 'goal': '目标3', 'criterion': 'c3', 'depends_on': [], 'writes': ['out/s3.md']},
            {'id': 's-04', 'goal': '目标4', 'criterion': 'c4', 'depends_on': [], 'writes': ['out/s4.md']},
            {'id': 's-05', 'goal': '目标5', 'criterion': 'c5', 'depends_on': ['s-01'], 'writes': ['out/s5.md']},
            {'id': 's-06', 'goal': '目标6', 'criterion': 'c6', 'depends_on': ['s-02'], 'writes': ['out/s6.md']},
        ]
        dep = base / 'dep-split'
        init_project(dep, rows=dep_rows)
        host2 = {'platform': 'fixture-host', 'subagent_tool': 'Agent', 'available': True,
                 'max_slots': 2, 'evidence': ['host tool list: Agent']}
        code, out, err = decide(dep, 'e1', dep_rows, host=host2)
        check('B10-decide-deps', code == 0, out)
        code, out, err = plan(dep, 'e1', dep_rows)
        check('B11-dep-split-cap2', code == 0 and out.get('wave_total') == 3
              and set(out.get('branches', {})) == {'s-01', 's-02'}, out)
        ledger = json.loads((dep / '.protocol-state' / 'dispatch.json').read_text('utf-8'))
        w1, w2, w3 = out['planned_waves']
        check('B12-strict-dep-in-later-wave',
              's-05' not in ledger['waves'][w1]['branches']
              and ('s-05' in ledger['waves'][w2]['branches'] or 's-05' in ledger['waves'][w3]['branches']), list(ledger['waves'][w2]['branches']))
        # explicit single-wave plan with unmet dependency is rejected
        dep2 = base / 'dep-reject'
        init_project(dep2, rows=dep_rows)
        decide(dep2, 'e1', dep_rows)
        sub = [dep_rows[0], dep_rows[4]]
        code, out, err = plan(dep2, 'e1', sub)
        check('B13-unmet-dependency-same-wave-rejected', code == 1 and '后续波次' in out.get('reason', ''), out)
        # dependency edit rejects (same as C)

        # ---------- C. decide binds task_id/item_id/goal/criterion/deps/writes ----------
        crows = [
            {'id': 'a-01', 'goal': '目标 A', 'criterion': 'A 判据', 'depends_on': [], 'writes': ['out/a.md']},
            {'id': 'b-01', 'goal': '目标 B', 'criterion': 'B 判据', 'depends_on': ['a-01'], 'writes': ['out/b.md']},
        ]
        bind = base / 'binding'
        init_project(bind, rows=crows)
        base_payload = decision_payload(bind, 'b0', crows)
        for label, mutate in [
            ('task-id', lambda p: p.update(task_id='another-task')),
            ('item-id', lambda p: p['items'][0].update(id='a-99')),
            ('goal', lambda p: p['items'][0].update(goal='旧目标 A')),
            ('criterion', lambda p: p['items'][0].update(criterion='旧判据')),
            ('deps', lambda p: p['items'][1].update(depends_on=[])),
            ('writes', lambda p: p['items'][0].update(writes=['out/z.md'])),
        ]:
            payload = json.loads(json.dumps(base_payload))
            mutate(payload)
            path = bind / ('bad-' + label + '.json')
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            code, out, err = jrun('dispatch_guard.py', '--root', str(bind), '--decide', str(path))
            check('C-decide-reject-' + label, code == 1, out)
        # control: matching facts with explicit serial reason (hard dependency) accepted
        code, out, err = decide(bind, 'b1', crows, decision='serial', reason_code='hard_dependency', serial_reason='b-01 depends on a-01 output; cannot run concurrently')
        check('C-decide-serial-hard-dependency', code == 0 and out.get('state') == 'SERIAL_OK', out)

        # ---------- D/E. revise PENDING after decide/plan/report -> everything stale ----------
        est = base / 'stale-chain'
        init_project(est, rows=rows3('k', 3))
        brows = rows3('k', 3)
        code, out, err = decide(est, 'w1', brows)
        check('D1-decide', code == 0, out)
        code, out, err = plan(est, 'w1', brows[:2])
        check('D2-plan', code == 0, out)
        code, out, err = report(est, 'w1', brows[0])
        check('D3-report', code == 0, out)
        pending_file = est / 'PENDING.md'
        original_pending = pending_file.read_text('utf-8')
        mutations = [
            ('goal', '目标 k-01', '目标 k-01 修订'),
            ('criterion', 'k-01 判据', 'k-01 新判据'),
            ('dependency', '  - 依赖：无\n  - 写集：out/k-01.md', '  - 依赖：k-02\n  - 写集：out/k-01.md'),
            ('writes', '  - 写集：out/k-01.md', '  - 写集：out/changed.md'),
        ]
        for label, old, new in mutations:
            pending_file.write_text(original_pending.replace(old, new, 1), encoding='utf-8')
            rc, out, err = wrapper(command, base, event(base, est / 'out/k-01.md'))
            check('E1-hook-deny-' + label, rc == 0 and denied(out) and 'DISPATCH-DECIDE' in reason(out), reason(out)[:150])
            rc, out, err = jrun('task_guard.py', '--root', str(est))
            check('E2-cli-deny-' + label, rc == 0 and out.get('next_id') == 'DISPATCH-DECIDE', out)
            code, out, err = decide(est, 'w1', brows)
            check('E3-old-decide-rejected-' + label, code == 1 and '失效' in out.get('reason', ''), out)
            code, out, err = plan(est, 'w1', brows[:2])
            check('E4-old-plan-rejected-' + label, code == 1 and '失效' in out.get('reason', ''), out)
            code, out, err = report(est, 'w1', brows[0])
            check('E5-old-report-rejected-' + label, code == 1 and '失效' in out.get('reason', ''), out)
            code, out, err = accept(est, 'w1', brows[:2])
            check('E6-old-accept-rejected-' + label, code == 1 and '失效' in out.get('reason', ''), out)
            pending_file.write_text(original_pending, encoding='utf-8')
            ledger = json.loads((est / '.protocol-state' / 'dispatch.json').read_text('utf-8'))
            check('E7-old-report-kept-as-history-' + label,
                  brows[0]['id'] in ledger['waves']['w1']['reports'], list(ledger['waves']['w1']['reports']))
        # no substantive change: valid decision/wave still accepted
        code, out, err = report(est, 'w1', brows[1])
        check('E8-report-second', code == 0, out)
        code, out, err = accept(est, 'w1', brows[:2])
        check('E9-unchanged-wave-reviewable', code == 0 and out.get('state') == 'REVIEWED', out)

        # old reviewed receipt from before a revision cannot satisfy a new dependency
        old_rows = [
            {'id': 'r-01', 'goal': '目标 r1', 'criterion': 'r1 判据', 'depends_on': [], 'writes': ['out/r1.md']},
            {'id': 'r-02', 'goal': '目标 r2', 'criterion': 'r2 判据', 'depends_on': [], 'writes': ['out/r2.md']},
            {'id': 'r-03', 'goal': '目标 r3', 'criterion': 'r3 判据', 'depends_on': ['r-01'], 'writes': ['out/r3.md']},
        ]
        old = base / 'old-dep'
        init_project(old, rows=old_rows)
        decide(old, 'w1', old_rows)
        plan(old, 'w1', old_rows[:2])
        report(old, 'w1', old_rows[0])
        report(old, 'w1', old_rows[1])
        code, out, err = accept(old, 'w1', old_rows[:2])
        check('F1-old-receipt-reviewed', code == 0, out)
        revised = json.loads(json.dumps(old_rows))
        revised[0]['criterion'] = 'r1 新判据'
        write_pending(old, revised)
        flow = json.loads((old / 'TASK_FLOW.json').read_text('utf-8-sig'))
        flow['required'] = [r['id'] for r in revised]
        (old / 'TASK_FLOW.json').write_text(json.dumps(flow, ensure_ascii=False), encoding='utf-8')
        code, out, err = decide(old, 'w2', revised)
        check('F2-new-decision-after-revision', code == 0, out)
        code, out, err = plan(old, 'w2', revised[1:])
        check('F3-old-reviewed-receipt-not-downstream', code == 1 and 'r-01' in out.get('reason', ''), out)

        # ---------- G. withdraw closed scheduling, not business authorisation ----------
        wd_rows = rows3('w', 2)
        wd = base / 'withdrawn'
        init_project(wd, rows=wd_rows)
        decide(wd, 'w1', wd_rows)
        plan(wd, 'w1', wd_rows)
        code, out, err = accept(wd, 'w1', [], decision='withdraw')
        check('G1-withdraw-unstarted', code == 0 and out.get('state') == 'WITHDRAWN', out)
        rc, out, err = wrapper(command, base, event(base, wd / 'out/w-01.md'))
        check('G2-hook-denies-after-withdraw', rc == 0 and denied(out) and 'DISPATCH-DECIDE' in reason(out), reason(out)[:150])
        rc, out, err = jrun('task_guard.py', '--root', str(wd))
        check('G3-cli-after-withdraw', rc == 0 and out.get('next_id') == 'DISPATCH-DECIDE', out)
        code, out, err = plan(wd, 'w1', wd_rows)
        check('G4-reuse-withdrawn-wave-rejected', code == 1, out)
        code, out, err = decide(wd, 'w2', wd_rows)
        check('G5-redecide-new-wave', code == 0, out)
        code, out, err = plan(wd, 'w2', wd_rows)
        check('G6-plan-new-wave', code == 0, out)
        report(wd, 'w2', wd_rows[0]); report(wd, 'w2', wd_rows[1])
        code, out, err = accept(wd, 'w2', wd_rows)
        check('G7-new-wave-reviewed', code == 0 and out.get('state') == 'REVIEWED', out)
        ledger = json.loads((wd / '.protocol-state' / 'dispatch.json').read_text('utf-8'))
        check('G8-withdrawn-history-kept', ledger['waves']['w1']['review']['state'] == 'WITHDRAWN', ledger['waves']['w1']['review'])

        # ---------- H. parent workspace routing / folder name != task_id / continuation copy ----------
        parent = base / 'ws'
        parent.mkdir()
        child = parent / 'business work'
        proj_rows = rows3('m', 3)
        init_project(child, task_id='document-review', rows=proj_rows)
        for label, dest in [('abs', child / 'out/m-01.md'), ('rel', 'business work/out/m-01.md')]:
            rc, out, err = wrapper(command, parent, event(parent, dest))
            check('H1-parent-%s-no-decision' % label,
                  rc == 0 and denied(out) and 'DISPATCH-DECIDE' in reason(out), reason(out)[:120] or err[:120])
        rc, out, err = jrun('task_guard.py', '--root', str(child), '--hook', '--hook-host', 'ide',
                            stdin=json.dumps(event(child, child / 'out/m-01.md')))
        check('H2-project-root-hook-parity', rc == 0 and denied(out) and 'DISPATCH-DECIDE' in reason(out), out)
        decide(child, 'w1', proj_rows)
        rc, out, err = wrapper(command, parent, event(parent, child / 'out/m-01.md'))
        check('H3-parent-parallel-no-plan', rc == 0 and denied(out) and 'DISPATCH-PLAN' in reason(out), reason(out)[:140])
        plan(child, 'w1', proj_rows)
        rc, out, err = wrapper(command, parent, event(parent, child / 'out/m-01.md'))
        check('H4-parent-planned-allow', rc == 0 and out.get('continue') is True, str(out)[:160])
        # continuation copy inherits task_id unrelated to folder name
        cont = parent / 'work' / 'r0033-ee0d6705'
        init_project(cont, task_id='protocol-v400', rows=rows3('n', 2))
        rc, out, err = wrapper(command, parent, event(parent, cont / 'out/n-01.md'))
        check('H5-continuation-copy-deny', rc == 0 and denied(out) and 'DISPATCH-DECIDE' in reason(out), reason(out)[:140])
        # a second sibling project stays independent: a decision in one does not unlock the other
        sibling = parent / 'sibling-task'
        init_project(sibling, rows=rows3('p', 2))
        sib_rows = [{'id': 'p-01', 'goal': '目标 p1', 'criterion': 'p1 判据', 'depends_on': [], 'writes': ['out/shared.md']},
                    {'id': 'p-02', 'goal': '目标 p2', 'criterion': 'p2 判据', 'depends_on': [], 'writes': ['out/shared.md']}]
        write_pending(sibling, sib_rows)
        code, out, err = decide(sibling, 's1', sib_rows, decision='serial')
        check('H6-sibling-serial-decision', code == 0, out)
        rc, out, err = wrapper(command, parent, event(parent, cont / 'out/n-01.md'))
        check('H7-sibling-decision-does-not-unlock-other', rc == 0 and denied(out), reason(out)[:120])
        # valid serial / single task continue through parent wrapper
        ser_rows = [{'id': 'x-01', 'goal': '目标 x1', 'criterion': 'x1 判据', 'depends_on': [],
                     'writes': ['out/shared.md']},
                    {'id': 'x-02', 'goal': '目标 x2', 'criterion': 'x2 判据', 'depends_on': [],
                     'writes': ['out/shared.md']}]
        ser = parent / 'serial-proj'
        init_project(ser, rows=ser_rows)
        code, out, err = decide(ser, 's1', ser_rows, decision='serial')
        check('H8-serial-decision-recorded', code == 0, out)
        rc, out, err = wrapper(command, parent, event(parent, ser / 'out/shared.md'))
        check('H9-parent-serial-allow', rc == 0 and out.get('continue') is True, str(out)[:140])
        single = parent / 'single-proj'
        init_project(single, rows=rows3('u', 1))
        rc, out, err = wrapper(command, parent, event(parent, single / 'out/u-01.md'))
        check('H10-parent-single-allow', rc == 0 and out.get('continue') is True, str(out)[:140])

    print('R33-entry %d/%d' % (sum(CHECKS), len(CHECKS)))
    return 0 if all(CHECKS) else 1


if __name__ == '__main__':
    sys.exit(self_test())
