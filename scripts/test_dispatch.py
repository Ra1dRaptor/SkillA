"""Offline checks for Rule-37: pre-decision gate, dispatch, write isolation, parent review, host observation."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from protocol_lib import state


def _pending_block(it):
    writes = '、'.join(it.get('writes') or [])
    return ['- [ ] %s %s' % (it['id'], it.get('goal') or ('目标 ' + it['id'])),
            '  - 验收判据：' + it['criterion'],
            '  - 依赖：' + ('、'.join(it.get('depends_on') or []) or '无'),
            '  - 写集：' + (writes or '无')]


def _write_pending(root, items, merge=False):
    path = Path(root) / 'PENDING.md'
    lines = []
    present = set()
    if merge and path.is_file():
        current = path.read_text('utf-8').splitlines()
        keep = False
        for line in current:
            if line.startswith('- [ ] '):
                block_id = line[6:].split(' ', 1)[0]
                keep = block_id not in {it['id'] for it in items}
                if keep:
                    present.add(block_id)
            if keep:
                lines.append(line)
    for it in items:
        if it['id'] in present:
            continue
        lines.extend(_pending_block(it))
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _run(control, request, flag, data, payload=None):
    if payload is None:
        payload = b'\n'.join(state.canonical(r) for r in data) if flag == 'observe' else state.canonical(data)
    state.atomic_file(request, payload)
    result = subprocess.run(control + ['--' + flag] + ([] if flag == 'status' else [str(request)]),
                            capture_output=True, encoding='utf-8', timeout=30)
    return result.returncode, json.loads(result.stdout)


def self_test():
    script = Path(__file__).with_name('dispatch_guard.py').resolve()
    cases = []
    host_ok = {'platform': 'fixture-host', 'subagent_tool': 'Agent', 'available': True, 'max_slots': 4,
               'evidence': ['host tool list: Agent / subagent fixture']}
    model_ok = {'name': 'fixture-model', 'tier': 'fixture-tier', 'evidence': ['fixture session model record'],
                'verify': ''}
    auth_ok = {'parallel': True, 'source': 'fixture task authorization', 'evidence': ['fixture prompt']}

    def _clash(a, b):
        a = a.replace('\\', '/').lower().rstrip('/')
        b = b.replace('\\', '/').lower().rstrip('/')
        return a == b or a.startswith(b + '/') or b.startswith(a + '/')

    def auto_decision(data):
        branches = data.get('branches') or []
        if not branches:
            return None
        items = []
        for b in branches:
            if not isinstance(b, dict) or not isinstance(b.get('id'), str) or not b['id']:
                return None
            criterion = b.get('criterion')
            writes = b.get('writes')
            if not isinstance(criterion, str) or not criterion.strip() or not isinstance(writes, list):
                return None
            for w in writes:
                if not isinstance(w, str) or '\\' in w or w.startswith(('/', '..')) or w.endswith('.') or w.split('/')[0].lower() in ('pending.md', 'out' if w != 'out' else ''):
                    if w == 'out':
                        continue
            items.append({'id': b['id'], 'criterion': criterion.strip(), 'writes': writes,
                          'depends_on': b.get('depends_on') or []})
        deps = any(it['depends_on'] for it in items)
        clash = any(_clash(w1, w2) for i, it in enumerate(items) for jt in items[i + 1:]
                    for w1 in it['writes'] for w2 in jt['writes'])
        payload = {'task_id': data.get('task_id', 'demo'), 'wave_id': data.get('wave_id'),
                   'items': items, 'host': dict(host_ok), 'model': dict(model_ok),
                   'authorization': dict(auth_ok), 'evidence': ['price.csv']}
        if len(items) >= 2 and not deps and not clash:
            payload['decision'] = 'parallel'
        else:
            payload['decision'] = 'serial'
            payload['reason_code'] = 'single_task' if len(items) <= 1 else ('hard_dependency' if deps else 'write_conflict')
            payload['reason'] = 'fixture: acceptance items cannot run concurrently'
        # do not pollute the main wave with intentionally malformed path cases
        if any(not isinstance(w, str) or not w or w.startswith(('.', '/', '~')) or '\\' in w
               or w.endswith('.') or any(ord(c) > 127 for c in w) for it in items for w in it['writes']):
            return None
        return payload

    with tempfile.TemporaryDirectory(prefix='dispatch-test-') as tmp:
        root = Path(tmp).resolve()
        source = root / 'price.csv'
        source.write_bytes(b'price,days\n37,8\n')
        state.atomic_file(root / 'TASK_FLOW.json', state.canonical({'task_id': 'demo'}))
        control = [sys.executable, '-B', '-X', 'utf8', str(script), '--root', str(root)]
        request = root / 'input.json'
        generic = {'task_id': 'demo', 'wave_id': 'day1'}
        parent = dict(generic, parent='owner')
        a = {'id': 'a', 'question': 'Check price', 'criterion': 'Exact unit amount', 'writes': ['out/a.md']}
        b = {'id': 'b', 'question': 'Check period', 'criterion': 'Delivery days from original', 'writes': []}
        plan = dict(parent, sources=['price.csv'], branches=[a, b])

        def check(name, flag, data, code=0, **fields):
            if flag == 'observe':
                payload = b'\n'.join(state.canonical(r) for r in data)
            else:
                payload = state.canonical(data)
            if flag == 'decide':
                _write_pending(root, data.get('items') or [], merge=True)
            if flag == 'plan':
                auto = auto_decision(data)
                if auto is not None:
                    _write_pending(root, auto.get('items') or [], merge=True)
                    state.atomic_file(request, state.canonical(auto))
                    subprocess.run(control + ['--decide', str(request)], capture_output=True, encoding='utf-8', timeout=30)
            result_code, actual = _run(control, request, flag, data, payload)
            matches = result_code == code and all(actual.get(k) == v for k, v in fields.items())
            cases.append(matches)
            print('[PASS]' if matches else '[FAIL]', name, 'exit', result_code,
                  actual.get('state', actual.get('reserved')), actual.get('reason', ''))

        for field in ('question', 'criterion', 'writes'):
            incomplete = {k: v for k, v in a.items() if k != field}
            check('B2-missing-' + field, 'plan', dict(plan, branches=[incomplete, b]), 1)
        check('B2-empty', 'plan', dict(plan, branches=[dict(a, criterion=' '), b]), 1)
        check('B4-repeat', 'plan', dict(plan, branches=[a, dict(b, question='CHECK PRICE')]), 1)
        check('B4-cap', 'plan', dict(plan, limit=5), 1)
        check('B4-too-many-invalid-id', 'plan', dict(plan, wave_id='many', branches=[dict(b, id=('bad id' if i == 0 else f't{i}'), question=f'Q{i}') for i in range(5)]), 1)
        for n, path in enumerate(('out/a.md', 'OUT/A.md', 'out', 'out/a.md/tmp', 'out\\a.md', '../out', 'out/a.md.', 'PENDING.md')):
            check(f'B3-overlap-{n}', 'plan', dict(plan, wave_id=f'ov{n}', branches=[a, dict(b, writes=[path])]), 1)
        check('B1-single', 'plan', dict(plan, wave_id='single', branches=[a]), 1)
        check('B3-main', 'plan', plan, launch=True, observed_parallelism='UNVERIFIABLE')
        check('B4-retry', 'plan', plan, launch=False)
        check('B4-more', 'plan', dict(plan, wave_id='day2', branches=[dict(b, id=f't{i}', question=f'Q{i}') for i in range(3)]), 1)
        check('B3-parent', 'plan', dict(plan, wave_id='day2', parent='other'), 1)
        check('B4-count', 'status', {}, 1, reserved=2)
        check('B3-existing', 'plan', dict(plan, wave_id='day2', branches=[dict(a, question='new scope')]), 1)
        review = dict(parent, decision='accept', originals=['price.csv'], note='Original matches both results',
                      checks={'a': 'Price 37', 'b': 'Delivery 8 days'})
        check('B5-premature', 'review', review, 1)
        report = dict(generic, branch_id='a', conclusion='price is 37', met=True, evidence=['price.csv'])
        check('B3-no-candidate', 'report', report, 1)
        folder = root / '_work/day1/a/out'
        folder.mkdir(parents=True)
        write = folder / 'a.md'
        write.write_bytes(b'37')
        extra = folder / 'disallowed.md'
        extra.write_bytes(b'not allowed')
        check('B3-out-of-scope', 'report', report, 1)
        extra.rename(root / 'extra.txt')
        check('B5-no-evidence', 'report', dict(report, evidence=[]), 1)
        check('B5-missing-file', 'report', dict(report, evidence=['missing.txt']), 1)
        check('B5-wrong-task', 'report', dict(report, task_id='another'), 1)
        check('B5-write', 'report', report)
        check('B5-readonly', 'report', dict(report, branch_id='b', conclusion='delivery 8 days'))
        check('B5-unchecked', 'review', dict(review, originals=[]), 1)
        check('B5-owner', 'review', dict(review, parent='unknown'), 1)
        original = source.read_bytes()
        source.write_bytes(b'changed')
        check('B5-source-changed', 'review', review, 1)
        source.write_bytes(original)
        write.write_bytes(b'38')
        check('B5-candidate-changed', 'review', review, 1)
        write.write_bytes(b'37')
        (root / 'out').mkdir()
        (root / 'out/a.md').write_bytes(b'external parent edit')
        check('B5-target-changed', 'review', review, 1)
        (root / 'out/a.md').rename(root / 'previous.txt')
        check('B5-reviewed', 'review', review, state='REVIEWED')
        check('B5-late', 'report', report, 1)
        check('B5-ready', 'status', {}, 0, reserved=0)

        def at(i):
            return f'2026-01-01T00:00:{i:02}+00:00'

        events = [dict(generic, event_id=str(i), branch_id=bid, event=kind, at=at(i), host='fixture-host',
                       tool_call_id=f'host-call-{i}', written=['_work/day1/a/out/a.md'] if bid == 'a' else [])
                  for i, (bid, kind) in enumerate([('a', 'start'), ('b', 'start'), ('a', 'finish'), ('b', 'finish')])]
        check('B7-overlap', 'observe', events, peak=2, state='OVERLAP')
        check('B7-missing', 'observe', events[:-1], 2, state='UNVERIFIABLE')
        check('B7-no-write', 'observe', events[:3] + [dict(events[3], written=['out/a.md'])], 1)
        events[1]['at'] = at(2)
        check('B7-serial', 'observe', events, 1, state='SERIAL', peak=1)

        jobs = []
        for i in (1, 2):
            job = root / f'parallel{i}.json'
            payload = dict(plan, wave_id=f'parallel{i}', single_reason='Only one branch left in this request',
                           branches=[dict(a, question=f'Independent {i}')])
            dec = {'task_id': 'demo', 'wave_id': f'parallel{i}',
                   'items': [{'id': 'a', 'criterion': 'Exact unit amount', 'writes': ['out/a.md'], 'depends_on': []}],
                   'host': dict(host_ok), 'model': dict(model_ok), 'authorization': dict(auth_ok),
                   'decision': 'serial', 'reason_code': 'single_task', 'reason': 'fixture single branch',
                   'evidence': ['price.csv']}
            _write_pending(root, dec['items'])
            state.atomic_file(root / f'decide{i}.json', state.canonical(dec))
            subprocess.run(control + ['--decide', str(root / f'decide{i}.json')], capture_output=True, encoding='utf-8', timeout=30)
            state.atomic_file(job, state.canonical(payload))
            jobs.append(subprocess.Popen(control + ['--plan', str(job)], stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        for job in jobs:
            job.communicate(timeout=30)
        codes = sorted(job.returncode for job in jobs)
        cases.append(codes == [0, 1])
        print('[PASS]' if cases[-1] else '[FAIL]', 'B3-concurrent-reservations', codes)
        ledger_file = root / '.protocol-state/dispatch.json'
        ledger = state.read_json(ledger_file)
        wid = next(wid for wid in ledger['waves'] if wid.startswith('parallel'))
        ledger['waves'][wid]['created'] = '2000-01-01T00:00:00+00:00'
        state.atomic_file(ledger_file, state.canonical(ledger))
        check('B4-expired', 'report', dict(report, wave_id=wid), 1)
        cancel = dict(parent, wave_id=wid, decision='withdraw', note='The host stopped the old branch')
        check('B4-cancel-without-event', 'review', cancel, 1)
        check('B4-cancel', 'review', dict(cancel, host_event='fixture-stop-001'), state='WITHDRAWN')
        four = [dict(b, id=f'r{i}', question=f'Question {i}') for i in range(4)]
        check('B4-exact-four', 'plan', dict(plan, wave_id='four', branches=four), launch=True)
        check('B4-four-reserved', 'status', {}, 1, reserved=4)
        check('B4-fifth', 'plan', dict(plan, wave_id='fifth', branches=[a], single_reason='remaining'), 1)
        more = []
        for i in range(4):
            for action, stamp in [('start', at(0)), ('finish', at(5))]:
                more.append(dict(generic, event_id=f'r{i}-{action}', branch_id=f'r{i}', wave_id='four',
                                 event=action, at=stamp, host='fixture-host', tool_call_id=f'host-more-{i}-{action}',
                                 written=[]))
        check('B7-observed-over-cap', 'observe', events + more, 1)

    # ---- r27: mandatory pre-decision gate (fresh project) ----
    with tempfile.TemporaryDirectory(prefix='predecide-test-') as tmp2:
        root = Path(tmp2).resolve()
        (root / 'price.csv').write_bytes(b'price,days\n37,8\n')
        state.atomic_file(root / 'TASK_FLOW.json', state.canonical({'task_id': 'demo'}))
        control = [sys.executable, '-B', '-X', 'utf8', str(script), '--root', str(root)]
        request = root / 'input.json'
        counter = [0]

        def dec(**kw):
            counter[0] += 1
            payload = {'task_id': 'demo', 'wave_id': kw.pop('wave_id', f'dw{counter[0]}'),
                       'items': [{'id': 'a', 'criterion': 'A exact', 'writes': ['out/a.md'], 'depends_on': []},
                                 {'id': 'b', 'criterion': 'B exact', 'writes': ['out/b.md'], 'depends_on': []},
                                 {'id': 'c', 'criterion': 'C exact', 'writes': ['out/c.md'], 'depends_on': []}],
                       'host': dict(host_ok), 'model': dict(model_ok), 'authorization': dict(auth_ok),
                       'evidence': ['price.csv'], 'decision': 'parallel'}
            for k, v in kw.items():
                payload[k] = v
            return payload

        def check(name, flag, data, code=0, **fields):
            if flag == 'decide' and isinstance(data.get('items'), list):
                _write_pending(root, data['items'])
            rc, actual = _run(control, request, flag, data)
            matches = rc == code and all(actual.get(k) == v for k, v in fields.items())
            cases.append(matches)
            print('[PASS]' if matches else '[FAIL]', name, 'exit', rc,
                  actual.get('state', actual.get('reserved')), actual.get('reason', ''))
            return rc, actual

        def plan_for(payload):
            d = {'task_id': 'demo', 'wave_id': payload['wave_id'], 'parent': 'owner', 'sources': ['price.csv'],
                 'branches': [{'id': it['id'], 'question': 'Q ' + it['id'], 'criterion': it['criterion'],
                               'writes': it['writes']} for it in payload['items']]}
            return d

        check('D-parallel-three', 'decide', dec(decision='parallel'), state='PARALLEL_GO')
        items_dep = [{'id': 'a', 'criterion': 'A exact', 'writes': ['out/a.md'], 'depends_on': []},
                     {'id': 'b', 'criterion': 'B exact', 'writes': ['out/b.md'], 'depends_on': ['a']}]
        check('D-dependency-serial-ok', 'decide',
              dec(items=items_dep, decision='serial', reason_code='hard_dependency',
                  reason='B depends on A output; cannot run concurrently', evidence=['price.csv']), state='SERIAL_OK')
        items_same = [{'id': 'a', 'criterion': 'A exact', 'writes': ['out/x.md'], 'depends_on': []},
                      {'id': 'b', 'criterion': 'B exact', 'writes': ['out/x.md'], 'depends_on': []}]
        check('D-write-conflict-serial-ok', 'decide',
              dec(items=items_same, decision='serial', reason_code='write_conflict',
                  reason='Both items must write out/x.md; one writer only', evidence=['price.csv']), state='SERIAL_OK')
        host_down = dict(host_ok, available=False, max_slots=0, subagent_tool='none',
                         evidence=['host tool list: no subagent tool in this host'])
        check('D-host-unavailable', 'decide',
              dec(host=host_down, decision='serial', reason_code='host_unavailable',
                  reason='Current host exposes no sub-agent tool in this session', evidence=['host tool list']), state='SERIAL_OK')
        auth_no = dict(auth_ok, parallel=False, source='user requested single-threaded execution')
        check('D-unauthorized', 'decide',
              dec(authorization=auth_no, decision='serial', reason_code='unauthorized',
                  reason='User restricted this task to single-agent execution', evidence=['user message']), state='SERIAL_OK')
        host_one = dict(host_ok, max_slots=1)
        check('D-slots-one', 'decide',
              dec(host=host_one, decision='serial', reason_code='slots_full',
                  reason='Host provides only one sub-agent slot', evidence=['host tool list']), state='SERIAL_OK',
              reason_code='slots_full')
        check('D-serial-no-reason', 'decide',
              dec(decision='serial', reason_code='single_task', reason='prefer doing it alone',
                  evidence=['price.csv']), 1)
        check('D-serial-saving-token', 'decide',
              dec(decision='serial', reason_code='hard_dependency', reason='为了省 token 先串行处理',
                  evidence=['price.csv']), 1)
        check('D-serial-saving-credits', 'decide',
              dec(decision='serial', reason_code='hard_dependency', reason='节省积分，减少调用次数',
                  evidence=['price.csv']), 1)
        check('D-serial-missing-evidence', 'decide',
              dec(items=[{'id': 'a', 'criterion': 'A exact', 'writes': ['out/a.md'], 'depends_on': []}],
                  decision='serial', reason_code='single_task', reason='Only one item', evidence=[]), 1)
        model_unknown = {'name': 'UNKNOWN', 'tier': 'UNKNOWN', 'evidence': [], 'verify': ''}
        check('D-model-unknown-no-verify', 'decide', dec(model=model_unknown), 1)
        model_verified = {'name': 'UNKNOWN', 'tier': 'UNKNOWN', 'evidence': [],
                          'verify': '在 WorkBuddy 模型选择器核对当前会话模型名与档位并截图留证'}
        check('D-model-unknown-with-verify', 'decide', dec(model=model_verified), state='PARALLEL_GO')
        highest = {'name': 'best-model', 'tier': '最高档', 'evidence': [], 'verify': ''}
        check('D-highest-claim-no-evidence', 'decide', dec(model=highest), 1)
        check('D-host-missing-evidence', 'decide', dec(host=dict(host_ok, evidence=[])), 1)

        # plan without decision -> rejected
        base_items = [{'id': 'a', 'criterion': 'A exact', 'writes': ['out/a.md'], 'depends_on': []},
                      {'id': 'b', 'criterion': 'B exact', 'writes': ['out/b.md'], 'depends_on': []}]
        nodec_plan = {'task_id': 'demo', 'wave_id': 'nodec', 'parent': 'owner', 'sources': ['price.csv'],
                      'branches': [{'id': 'a', 'question': 'QA', 'criterion': 'A exact', 'writes': ['out/a.md']},
                                   {'id': 'b', 'question': 'QB', 'criterion': 'B exact', 'writes': ['out/b.md']}]}
        check('P-no-decision', 'plan', nodec_plan, 1)

        # parallel decision for 3 items with host slots 2: 3-branch plan over-slot rejected, 2-branch accepted
        host_two = dict(host_ok, max_slots=2)
        p3 = dec(wave_id='slotwave', items=[{'id': 'a', 'criterion': 'A exact', 'writes': ['out/a.md'], 'depends_on': []},
                                            {'id': 'b', 'criterion': 'B exact', 'writes': ['out/b.md'], 'depends_on': []},
                                            {'id': 'c', 'criterion': 'C exact', 'writes': ['out/c.md'], 'depends_on': []}],
                  host=host_two, decision='parallel')
        check('D-parallel-three-slots-two', 'decide', p3, state='PARALLEL_GO')
        # r33: over-cap plans are split into legal sequential waves (first wave respects the slot cap)
        check('P-slot-two-autosplit', 'plan', plan_for(p3), launch=True, wave_total=2, wave_index=1)
        # slots now fully occupied by active wave -> another 2 independent items must be slots_full serial
        full_items = [{'id': 'a', 'criterion': 'A exact', 'writes': ['out/d.md'], 'depends_on': []},
                      {'id': 'b', 'criterion': 'B exact', 'writes': ['out/e.md'], 'depends_on': []}]
        check('D-slots-full-active', 'decide',
              dec(wave_id='waitwave', items=full_items, host=host_two, decision='serial', reason_code='slots_full',
                  reason='Both host slots are occupied by the active wave; wait for release',
                  evidence=['dispatch status']), state='SERIAL_OK', reason_code='slots_full')
        # branch writes/criteria must match the pre-decision
        mm = dec(wave_id='mm', items=[{'id': 'a', 'criterion': 'A exact', 'writes': ['out/a.md'], 'depends_on': []}],
                 decision='serial', reason_code='single_task', reason='Only one acceptance item', evidence=['price.csv'])
        check('D-single-serial-ok', 'decide', mm, state='SERIAL_OK')
        mismatch = {'task_id': 'demo', 'wave_id': 'mm', 'parent': 'owner', 'sources': ['price.csv'],
                    'branches': [{'id': 'a', 'question': 'QA', 'criterion': 'A exact', 'writes': ['out/z.md']}]}
        check('P-write-mismatch', 'plan', mismatch, 1)
        serial_two = {'task_id': 'demo', 'wave_id': 'mm', 'parent': 'owner', 'sources': ['price.csv'],
                      'branches': [{'id': 'a', 'question': 'QA', 'criterion': 'A exact', 'writes': ['out/a.md']},
                                   {'id': 'b', 'question': 'QB', 'criterion': 'B exact', 'writes': ['out/b.md']}]}
        check('P-serial-decision-two-branches', 'plan', serial_two, 1)

        # real host-style observe for slotwave: overlap accepted, forged or insufficient events rejected
        def at(i):
            return f'2026-01-01T00:10:{i:02}+00:00'

        base = {'task_id': 'demo', 'wave_id': 'slotwave', 'host': 'fixture-host'}
        good = [dict(base, event_id='e1', branch_id='a', event='start', at=at(0), tool_call_id='host-call-a', written=[]),
                dict(base, event_id='e2', branch_id='b', event='start', at=at(1), tool_call_id='host-call-b', written=[]),
                dict(base, event_id='e3', branch_id='a', event='finish', at=at(3), tool_call_id='host-call-a',
                     written=['_work/slotwave/a/out/a.md']),
                dict(base, event_id='e4', branch_id='b', event='finish', at=at(4), tool_call_id='host-call-b',
                     written=['_work/slotwave/b/out/b.md'])]
        check('O-overlap-real-shaped', 'observe', good, peak=2, state='OVERLAP')
        bad_missing = [dict(good[0], host='')] + good[1:]
        check('O-forged-missing-host', 'observe', bad_missing, 1)
        bad_tool = [good[0], dict(good[1], tool_call_id='')] + good[2:]
        check('O-forged-missing-tool-id', 'observe', bad_tool, 1)
        bad_dup = [good[0], dict(good[1], tool_call_id='host-call-a')] + good[2:]
        check('O-forged-duplicate-tool-id', 'observe', bad_dup, 1)
        bad_wrong_host = [dict(good[0], host='other-host')] + good[1:]
        check('O-forged-wrong-host', 'observe', bad_wrong_host, 1)
        check('O-incomplete', 'observe', good[:-1], 2, state='UNVERIFIABLE')
    # ---- r29: V-02 six-state view + V-03 evidence/downgrade/dependency/task_guard gates ----
    with tempfile.TemporaryDirectory(prefix='r29-gates-') as tmp3:
        root = Path(tmp3).resolve()
        (root / 'price.csv').write_bytes(b'price,days\n37,8\n')
        state.atomic_file(root / 'TASK_FLOW.json', state.canonical({'task_id': 'demo'}))
        control = [sys.executable, '-B', '-X', 'utf8', str(script), '--root', str(root)]
        request = root / 'input.json'
        host_r = {'platform': 'fixture-host', 'subagent_tool': 'Agent', 'available': True, 'max_slots': 4,
                  'evidence': ['host tool list: Agent fixture']}
        model_r = {'name': 'fixture-model', 'tier': 'fixture-tier', 'evidence': ['fixture model record'], 'verify': ''}
        auth_r = {'parallel': True, 'source': 'fixture authorization', 'evidence': ['fixture prompt']}
        items_r = [{'id': 'a', 'criterion': 'A exact', 'writes': ['out/a.md'], 'depends_on': []},
                   {'id': 'b', 'criterion': 'B exact', 'writes': ['out/b.md'], 'depends_on': []},
                   {'id': 'c', 'criterion': 'C exact', 'writes': ['out/c.md'], 'depends_on': []}]

        def run_r(flag, data, code=0, **fields):
            if flag == 'decide' and isinstance(data.get('items'), list):
                _write_pending(root, data['items'])
            payload = b'\n'.join(state.canonical(r) for r in data) if flag == 'observe' else state.canonical(data)
            rc, actual = _run(control, request, flag, data, payload)
            ok = rc == code and all(actual.get(k) == v for k, v in fields.items())
            cases.append(ok)
            print('[PASS]' if ok else '[FAIL]', 'R29-' + flag, 'exit', rc,
                  actual.get('state'), actual.get('reason', '')[:100])
            return actual

        def dec_r(wid, **kw):
            payload = {'task_id': 'demo', 'wave_id': wid, 'items': items_r, 'host': dict(host_r),
                       'model': dict(model_r), 'authorization': dict(auth_r), 'decision': 'parallel',
                       'evidence': ['price.csv']}
            payload.update(kw)
            return payload

        # model credential negatives / unknown facts
        run_r('decide', dec_r('m1', model={'name': 'fixture-model', 'tier': 'fixture-tier', 'evidence': [], 'verify': ''}), 1)
        run_r('decide', dec_r('m2', model={'name': 'fixture-model', 'tier': 'UNKNOWN', 'evidence': [], 'verify': '在宿主模型选择器核对'}), 1)
        run_r('decide', dec_r('m3', model={'name': 'UNKNOWN', 'tier': 'UNKNOWN', 'evidence': [], 'verify': '在宿主模型选择器核对', 'unknown': False}), 1)
        md = run_r('decide', dec_r('m4', model={'name': 'UNKNOWN', 'tier': 'UNKNOWN', 'evidence': [], 'verify': '在宿主模型选择器核对模型名与档位'}))
        cases.append(md.get('model', {}).get('unknown') is True)
        print('[PASS]' if cases[-1] else '[FAIL]', 'R29-model-unknown-true')

        # PARALLEL_GO cannot be downgraded to one branch by single_reason/saving excuses
        run_r('decide', dec_r('down1'))
        plan_base = {'task_id': 'demo', 'wave_id': 'down1', 'parent': 'owner', 'sources': ['price.csv']}
        branch_a = {'id': 'a', 'question': 'QA', 'criterion': 'A exact', 'writes': ['out/a.md']}
        run_r('plan', dict(plan_base, branches=[branch_a], single_reason='Only one branch remains'), 1)
        run_r('plan', dict(plan_base, branches=[branch_a], single_reason='节省 token 先串行'), 1)
        run_r('plan', dict(plan_base, branches=[dict(branch_a, criterion='changed')]), 1)

        # dependency gate: f depends_on d cannot be in the same wave before parent accepts d
        dep_items = [{'id': 'd', 'criterion': 'D exact', 'writes': ['out/d.md'], 'depends_on': []},
                     {'id': 'e', 'criterion': 'E exact', 'writes': ['out/e.md'], 'depends_on': []},
                     {'id': 'f', 'criterion': 'F exact', 'writes': ['out/f.md'], 'depends_on': ['d']}]
        run_r('decide', dec_r('dep1', items=dep_items))
        bd = {'id': 'd', 'question': 'QD', 'criterion': 'D exact', 'writes': ['out/d.md']}
        be = {'id': 'e', 'question': 'QE', 'criterion': 'E exact', 'writes': ['out/e.md']}
        bf = {'id': 'f', 'question': 'QF', 'criterion': 'F exact', 'writes': ['out/f.md']}
        plan_dep = {'task_id': 'demo', 'wave_id': 'dep1', 'parent': 'owner', 'sources': ['price.csv']}
        run_r('plan', dict(plan_dep, branches=[bd, be, bf]), 1)
        ok = run_r('plan', dict(plan_dep, branches=[bd, be]), launch=True)
        cases.append(ok.get('state') == 'RESERVED')
        print('[PASS]' if cases[-1] else '[FAIL]', 'R29-dependency-satisfied')
    # ---- r29: task_guard normal entry + PreToolUse dispatch gate ----
    with tempfile.TemporaryDirectory(prefix='r29-taskguard-') as tmp4:
        root = Path(tmp4).resolve()
        import task_guard
        flow = root / 'flow'
        flow.mkdir()
        (flow / 'PENDING.md').write_text(''.join(
            '- [ ] %s %s\n  - 验收判据：%s exact\n  - 依赖：无\n  - 写集：out.md\n' % (ident, label, ident)
            for ident, label in (('a-01', '独立验收A'), ('b-01', '独立验收B'), ('c-01', '独立验收C'))), encoding='utf-8')
        state.atomic_file(flow / 'TASK_FLOW.json', state.canonical({
            'task_id': 'flowdemo', 'mode': 'full', 'session_id': 'fixture',
            'required': ['a-01', 'b-01', 'c-01']}))
        evt = {'hook_event_name': 'PreToolUse', 'session_id': 'fixture', 'cwd': str(flow),
               'tool_name': 'Write', 'tool_input': {'file_path': 'out.md'}}
        decision_view = task_guard.decision(flow)
        ok1 = decision_view.get('next_id') == 'DISPATCH-DECIDE'
        resp = task_guard.hook(flow, evt, 2)
        ok2 = (resp.get('hookSpecificOutput') or {}).get('permissionDecision') == 'deny'
        for label, ok in [('R29-entry-requires-decide', ok1), ('R29-hook-denies-no-decision', ok2)]:
            cases.append(ok)
            print('[PASS]' if ok else '[FAIL]', label, decision_view.get('next_id'), resp.get('hookSpecificOutput', {}).get('permissionDecision'))
        dec = {'task_id': 'flowdemo', 'wave_id': 'serial1',
               'items': [{'id': ident, 'criterion': ident + ' exact', 'writes': ['out.md'], 'depends_on': []}
                         for ident in ('a-01', 'b-01', 'c-01')],
               'host': dict(host_ok), 'model': dict(model_ok), 'authorization': dict(auth_ok),
               'decision': 'serial', 'reason_code': 'write_conflict',
               'reason': 'All three acceptance items must write the same output file', 'evidence': ['PENDING.md']}
        state.atomic_file(flow / 'serial.json', state.canonical(dec))
        control_flow = [sys.executable, '-B', '-X', 'utf8', str(script), '--root', str(flow)]
        outcome = subprocess.run(control_flow + ['--decide', str(flow / 'serial.json')],
                                 capture_output=True, encoding='utf-8', timeout=30)
        ok3 = outcome.returncode == 0
        resp2 = task_guard.hook(flow, evt, 2)
        ok4 = resp2.get('continue') is True
        for label, ok in [('R29-serial-decision-accepted', ok3), ('R29-hook-allows-factual-serial', ok4)]:
            cases.append(ok)
            print('[PASS]' if ok else '[FAIL]', label, outcome.returncode, resp2.get('continue'))
        single = root / 'single'
        single.mkdir()
        (single / 'PENDING.md').write_text('- [ ] S-01 单任务验收\n', encoding='utf-8')
        state.atomic_file(single / 'TASK_FLOW.json', state.canonical({
            'task_id': 'singlelight', 'mode': 'full', 'session_id': 'fixture', 'required': ['S-01']}))
        resp3 = task_guard.hook(single, dict(evt, cwd=str(single)), 2)
        ok5 = resp3.get('continue') is True
        cases.append(ok5)
        print('[PASS]' if ok5 else '[FAIL]', 'R29-light-single-task-allowed', resp3.get('continue'))
    print(f'Rule-37 {sum(cases)}/{len(cases)}')
    return int(not all(cases))


if __name__ == '__main__':
    sys.exit(self_test())
