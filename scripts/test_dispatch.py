"""Offline checks for Rule-37. Each probe has explicit acceptance and failure observations."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from protocol_lib import state


def self_test():
    script = Path(__file__).with_name('dispatch_guard.py').resolve()
    cases = []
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
            state.atomic_file(request, payload)
            cmd = control + ['--' + flag] + ([] if flag == 'status' else [str(request)])
            result = subprocess.run(cmd, capture_output=True, encoding='utf-8', timeout=20)
            actual = json.loads(result.stdout)
            matches = result.returncode == code and all(actual.get(k) == v for k, v in fields.items())
            cases.append(matches)
            print('[PASS]' if matches else '[FAIL]', name, 'exit', result.returncode,
                  actual.get('state', actual.get('reserved')), actual.get('reason', ''))

        for field in ('question', 'criterion', 'writes'):
            incomplete = {k: v for k, v in a.items() if k != field}
            check('B2-missing-' + field, 'plan', dict(plan, branches=[incomplete, b]), 1)
        check('B2-empty', 'plan', dict(plan, branches=[dict(a, criterion=' '), b]), 1)
        check('B4-repeat', 'plan', dict(plan, branches=[a, dict(b, question='CHECK PRICE')]), 1)
        check('B4-cap', 'plan', dict(plan, limit=5), 1)
        check('B4-too-many', 'plan', dict(plan, branches=[dict(b, id=f't{i}', question=f'Q{i}') for i in range(5)]), 1)
        for n, path in enumerate(('out/a.md', 'OUT/A.md', 'out', 'out/a.md/tmp', 'out\\a.md', '../out', 'out/a.md.', 'PENDING.md')):
            check(f'B3-overlap-{n}', 'plan', dict(plan, branches=[a, dict(b, writes=[path])]), 1)
        check('B1-single', 'plan', dict(plan, branches=[a]), 1)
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

        events = [dict(generic, event_id=str(i), branch_id=bid, event=kind, at=at(i),
                       written=['_work/day1/a/out/a.md'] if bid == 'a' else [])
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
            state.atomic_file(job, state.canonical(payload))
            jobs.append(subprocess.Popen(control + ['--plan', str(job)], stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        for job in jobs:
            job.communicate(timeout=20)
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
                                 event=action, at=stamp, written=[]))
        check('B7-observed-over-cap', 'observe', events + more, 1)
    print(f'Rule-37 {sum(cases)}/{len(cases)}')
    return int(not all(cases))


if __name__ == '__main__':
    sys.exit(self_test())
