"""r33 three-round batch closure runtime: batch_id, batch_round, converging, closure review gates."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
ENV = {**os.environ, 'CODEBUDDY_SAFE_DELETE_ENABLED': '0', 'PYTHONUTF8': '1'}
CHECKS = []


def check(name, ok, detail=''):
    CHECKS.append(bool(ok))
    print('[PASS]' if ok else '[FAIL]', name, str(detail)[:260])


def cli(script, *args, stdin=None):
    return subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / script), *map(str, args)],
                          cwd=str(ROOT), env=ENV, input=stdin, capture_output=True, text=True,
                          encoding='utf-8', timeout=90)


def relay(archive, task, action, work, agent, session, req=None, ticket=None, receiver=None,
          review=False, return_to=None):
    args = ['--archive-root', archive, '--project', 'demo', '--task', task, action,
            '--agent', agent, '--session', session, '--workspace', work]
    if ticket:
        args += ['--parent-ticket' if action == 'publish' else '--ticket', ticket]
    if action == 'publish':
        args += ['--to', receiver] if receiver else (['--review'] if review else [])
        if return_to:
            args += ['--return-to', return_to]
    if req is not None:
        import test_gate_fixtures
        req = test_gate_fixtures.augment_cli_req(action, req, work, archive=archive, project='demo', task=task)
        cfg = Path(work) / ('req-' + action + '.json')
        cfg.write_text(json.dumps(req, ensure_ascii=False), encoding='utf-8')
        args += ['--request', cfg]
    proc = cli('relay.py', *args)
    try:
        return proc.returncode, json.loads(proc.stdout)
    except ValueError:
        return proc.returncode, {'raw': proc.stdout, 'err': proc.stderr}


def close_item(work, ident, evidence):
    return cli('task_guard.py', '--root', work, '--close-item', ident, '--evidence', evidence).returncode


def self_test():
    with tempfile.TemporaryDirectory(prefix='r33-rounds-') as td:
        base = Path(td).resolve()
        archive = base / 'archive'
        check('init-archive', cli('workbench.py', '--archive-root', archive, 'init', '--project', 'demo').returncode == 0)
        task = 'round3-4'
        origin = base / 'origin'; origin.mkdir()
        (origin / 'PENDING.md').write_text(
            '- [ ] R33-01 对账交付\n  - 验收判据：汇总金额可复算且含日期\n  - 依赖：无\n  - 证据：\n', encoding='utf-8')
        (origin / 'out.txt').write_text('merged: 100\n', encoding='utf-8')
        check('init-task', cli('task_guard.py', '--root', origin, '--init', task, '--session-id', 'p0').returncode == 0)
        plan = {'goal': '交付对账结果', 'producer': 'workbuddy', 'reviewer': 'codex',
                'items': ['R33-01'], 'artifacts': ['out.txt']}
        rc, out = relay(archive, task, 'prepare', origin, 'workbuddy', 'p0', plan)
        check('prepare-default-budget', rc == 0 and out['plan']['round_budget']['max_review_rounds'] == 2, out)
        def claim_at(name, agent, session, ticket):
            folder = base / name
            folder.mkdir(exist_ok=True)
            return relay(archive, task, 'claim', folder, agent, session, ticket=ticket)

        q0 = json.loads((archive / 'projects/demo/handoffs' / task / 'QUALITY.json').read_text('utf-8'))
        plan_full = q0['plan']
        draft = {'goal': plan['goal'], 'scope': 'isolated fixture', 'stage': 's', 'next': 'n',
                 'files': ['out.txt'], 'changes': [], 'decisions': [], 'attempts': [], 'open': [], 'completed': []}

        def producer_round(tag, content, ev_name, repairs, ticket):
            (origin / 'out.txt').write_text(content, encoding='utf-8')
            (origin / ev_name).write_text('verified: ' + content, encoding='utf-8')
            if close_item(origin, 'R33-01', ev_name) != 0:
                raise RuntimeError('close failed')
            rc, sc = relay(archive, task, 'self-check', origin, 'workbuddy', 'p0',
                           {'checks': [{'id': 'R33-01', 'observed': content.strip(), 'evidence': ev_name}],
                            'repairs': repairs}, ticket=ticket)
            if rc != 0:
                return rc, sc
            return relay(archive, task, 'publish', origin, 'workbuddy', 'p0',
                         {**draft, 'completed': [{'item': 'R33-01', 'evidence': ev_name}]},
                         ticket=ticket, receiver='codex')

        # Round 1: fail
        (origin / 'out.txt').write_text('merged: 100\n', encoding='utf-8')
        (origin / 'e0.txt').write_text('ran: 100\n', encoding='utf-8')
        close_item(origin, 'R33-01', 'e0.txt')
        rc, sc = relay(archive, task, 'self-check', origin, 'workbuddy', 'p0',
                       {'checks': [{'id': 'R33-01', 'observed': '100', 'evidence': 'e0.txt'}]})
        check('R0-selfcheck', rc == 0, sc)
        rc, offer1 = relay(archive, task, 'publish', origin, 'workbuddy', 'p0', draft, receiver='codex')
        check('R0-offer', rc == 0 and offer1['state'] == 'OFFERED', offer1)

        def reviewer_fail(offer, n, extra_draft=None):
            rev = base / f'rev{n}'; rev.mkdir(exist_ok=True)
            rc, rec = relay(archive, task, 'claim', rev, 'codex', 'r0', ticket=offer['ticket'])
            if rc != 0:
                return rc, rec
            rw = Path(rec['continuation_workspace'])
            (rw / f'r{n}.txt').write_text(f'independent read round {n}: amount/date missing\n', encoding='utf-8')
            return relay(archive, task, 'review', rw, 'codex', 'r0',
                         {'checks': [{'id': 'R33-01', 'outcome': 'fail', 'observed': f'round {n} mismatch',
                                      'expected': 'amount and date match source', 'next': 'fix amount/date',
                                      'evidence': f'r{n}.txt'}]}, ticket=offer['ticket'])

        rc, ret1 = reviewer_fail(offer1, 1)
        q1 = ret1.get('quality', {})
        b1 = q1.get('batch', {})
        check('R1-return-batch1', rc == 0 and q1.get('phase') == 'repairing' and q1.get('batch_round') == 1
              and b1.get('batch_id') and len(b1.get('history', [])) == 1, (q1.get('phase'), q1.get('batch_round')))
        batch_id = b1.get('batch_id')
        check('R1-return-ticket-offered', ret1.get('state') == 'OFFERED' and ret1.get('receiver') == 'workbuddy', ret1.get('state'))

        # Round 2: fail after real repair; reaches default budget -> escalate, batch_round 2
        rc, rec = claim_at('p1', 'workbuddy', 'p1', ticket=ret1['ticket'])
        check('R1-claim', rc == 0, rec)
        pw = Path(rec['continuation_workspace'])
        (pw / 'out.txt').write_text('merged: 110\n', encoding='utf-8')
        (pw / 'e1.txt').write_text('verified: merged: 110\n', encoding='utf-8')
        rc_c = cli('task_guard.py', '--root', pw, '--close-item', 'R33-01', '--evidence', 'e1.txt').returncode
        check('R1-close-in-continuation', rc_c == 0)
        rc, sc = relay(archive, task, 'self-check', pw, 'workbuddy', 'p1',
                       {'checks': [{'id': 'R33-01', 'observed': 'merged: 110', 'evidence': 'e1.txt'}],
                        'repairs': [{'id': 'R33-01', 'change': 'fixed amount', 'evidence': 'e1.txt', 'root_cause': 'old basis'}]},
                       ticket=ret1['ticket'])
        check('R1-second-selfcheck', rc == 0, sc)
        rc, offer2 = relay(archive, task, 'publish', pw, 'workbuddy', 'p1',
                           {**draft, 'completed': [{'item': 'R33-01', 'evidence': 'e1.txt'}]},
                           ticket=ret1['ticket'], receiver='codex')
        check('R1-second-offer', rc == 0 and offer2.get('state') == 'OFFERED', offer2)
        rc, ret2 = reviewer_fail(offer2, 2)
        q2 = ret2.get('quality', {})
        check('R2-return-escalate-batch2',
              rc == 0 and q2.get('phase') == 'escalate' and q2.get('batch_round') == 2
              and q2['batch']['batch_id'] == batch_id and len(q2['batch']['history']) == 2, (q2.get('phase'), q2.get('batch_round')))

        # ticket/model/budget changes cannot reset the batch
        rc, rec = claim_at('p2', 'workbuddy', 'p2', ticket=ret2['ticket'])
        check('R2-claim', rc == 0, rec)
        pw = Path(rec['continuation_workspace'])
        revised_plan = {'goal': plan['goal'], 'producer': plan['producer'], 'reviewer': plan['reviewer'],
                        'items': list(plan['items']), 'artifacts': list(plan['artifacts']),
                        'round_budget': {'max_review_rounds': 5, 'note': 'owner allowed extra verification'},
                        'change_source': 'owner message: raise budget for migration test'}
        rc, prep = relay(archive, task, 'prepare', pw, 'workbuddy', 'p2', revised_plan, ticket=ret2['ticket'])
        data_after = json.loads((archive / 'projects/demo/handoffs' / task / 'QUALITY.json').read_text('utf-8'))
        check('R2-budget-change-keeps-batch',
              rc == 0 and data_after.get('batch', {}).get('batch_id') == batch_id
              and data_after['batch'].get('batch_round') == 2, (rc, prep.get('reason'), data_after.get('batch')))
        # Round 3: fail -> CONVERGING
        (pw / 'out.txt').write_text('merged: 120\n', encoding='utf-8')
        (pw / 'e2.txt').write_text('verified: merged: 120\n', encoding='utf-8')
        close_item(pw, 'R33-01', 'e2.txt')
        rc, sc = relay(archive, task, 'self-check', pw, 'workbuddy', 'p2',
                       {'checks': [{'id': 'R33-01', 'observed': 'merged: 120', 'evidence': 'e2.txt'}],
                        'repairs': [{'id': 'R33-01', 'change': 'added amount', 'evidence': 'e2.txt', 'root_cause': 'amount rule'}]},
                       ticket=ret2['ticket'])
        check('R2-selfcheck', rc == 0, sc)
        rc, offer3 = relay(archive, task, 'publish', pw, 'workbuddy', 'p2',
                           {**draft, 'completed': [{'item': 'R33-01', 'evidence': 'e2.txt'}]},
                           ticket=ret2['ticket'], receiver='codex')
        check('R2-third-offer', rc == 0 and offer3.get('state') == 'OFFERED', offer3)
        rc, ret3 = reviewer_fail(offer3, 3)
        q3 = ret3.get('quality', {})
        check('R3-return-converging',
              rc == 0 and q3.get('phase') == 'converging' and q3.get('converging') is True
              and q3.get('batch_round') == 3 and q3['batch']['batch_id'] == batch_id
              and len(q3['batch']['history']) == 3, (q3.get('phase'), q3.get('batch_round')))
        check('R3-state-not-completed', ret3.get('state') != 'AWAIT_USER_REVIEW' and ret3.get('state') == 'OFFERED')

        # producer claims converging return; ordinary 4th publish is hard-rejected
        rc, rec = claim_at('p3', 'workbuddy', 'p3', ticket=ret3['ticket'])
        check('R3-claim', rc == 0, rec)
        pw = Path(rec['continuation_workspace'])
        (pw / 'out.txt').write_text('merged: 130; date 2026-12-21\n', encoding='utf-8')
        (pw / 'e3.txt').write_text('verified: merged: 130; date 2026-12-21\n', encoding='utf-8')
        close_item(pw, 'R33-01', 'e3.txt')
        rc, sc = relay(archive, task, 'self-check', pw, 'workbuddy', 'p3',
                       {'checks': [{'id': 'R33-01', 'observed': 'merged: 130; date 2026-12-21', 'evidence': 'e3.txt'}],
                        'repairs': [{'id': 'R33-01', 'change': 'added date', 'evidence': 'e3.txt', 'root_cause': 'date rule'}]},
                       ticket=ret3['ticket'])
        check('R3-selfcheck', rc == 0, sc)
        rc, rej = relay(archive, task, 'publish', pw, 'workbuddy', 'p3',
                        {**draft, 'completed': [{'item': 'R33-01', 'evidence': 'e3.txt'}]},
                        ticket=ret3['ticket'], receiver='codex')
        check('R4-ordinary-publish-hard-rejected',
              rc == 1 and '收敛' in str(rej) or 'CONVERGING' in str(rej) or '第 4 次' in str(rej), rej)
        sig = sc.get('signature')
        good_closure = {'mode': 'independent_closure', 'batch_id': batch_id, 'candidate_signature': sig,
                        'frozen_items': ['R33-01'], 'reviewer': 'codex', 'producer': 'workbuddy'}
        for label, bad in [
            ('mode', {**good_closure, 'mode': 'ordinary'}),
            ('batch', {**good_closure, 'batch_id': 'batch-wrong'}),
            ('signature', {**good_closure, 'candidate_signature': '0' * 64}),
            ('items', {**good_closure, 'frozen_items': []}),
            ('role', {**good_closure, 'reviewer': 'workbuddy'}),
        ]:
            rc, out = relay(archive, task, 'publish', pw, 'workbuddy', 'p3',
                            {**draft, 'closure': bad}, ticket=ret3['ticket'], receiver='codex')
            check('R4-bad-closure-' + label, rc == 1, out)
        rc, offerc = relay(archive, task, 'publish', pw, 'workbuddy', 'p3',
                           {**draft, 'completed': [{'item': 'R33-01', 'evidence': 'e3.txt'}],
                            'closure': good_closure}, ticket=ret3['ticket'], receiver='codex')
        check('R4-closure-offer', rc == 0 and offerc.get('state') == 'OFFERED'
              and offerc.get('quality', {}).get('phase') == 'closure_reviewing'
              and offerc['quality'].get('review_mode') == 'closure', (rc, offerc.get('state'), (offerc.get('quality') or {}).get('phase')))

        # closure failure: no ordinary return round, stays converging, batch_round unchanged
        rc, rec = claim_at('revc1', 'codex', 'rc1', ticket=offerc['ticket'])
        rwc = Path(rec['continuation_workspace'])
        (rwc / 'rc1.txt').write_text('closure audit: date still missing on receipt\n', encoding='utf-8')
        rc, cfail = relay(archive, task, 'review', rwc, 'codex', 'rc1',
                          {'checks': [{'id': 'R33-01', 'outcome': 'fail', 'observed': 'date still missing',
                                       'expected': 'date visible', 'next': 'add date', 'evidence': 'rc1.txt'}]},
                          ticket=offerc['ticket'])
        qf = cfail.get('quality', {})
        check('R5-closure-fail-stays-converging',
              rc == 0 and qf.get('phase') == 'converging' and qf.get('batch_round') == 3
              and qf['batch']['closure']['status'] == 'failed' and len(qf['batch']['history']) == 3, (qf.get('phase'), qf.get('batch_round')))
        rc, rec = claim_at('p4', 'workbuddy', 'p4', ticket=cfail['ticket'])
        pw4 = Path(rec['continuation_workspace'])
        (pw4 / 'out.txt').write_text('merged: 130; date 2026-12-21; verified receipt\n', encoding='utf-8')
        (pw4 / 'e4.txt').write_text('verified receipt with date\n', encoding='utf-8')
        close_item(pw4, 'R33-01', 'e4.txt')
        rc, sc4 = relay(archive, task, 'self-check', pw4, 'workbuddy', 'p4',
                        {'checks': [{'id': 'R33-01', 'observed': 'receipt shows 2026-12-21', 'evidence': 'e4.txt'}],
                         'repairs': [{'id': 'R33-01', 'change': 'receipt date added', 'evidence': 'e4.txt', 'root_cause': 'date not rendered'}]},
                        ticket=cfail['ticket'])
        check('R5-selfcheck-after-closure-fail', rc == 0, sc4)
        rc, rej2 = relay(archive, task, 'publish', pw4, 'workbuddy', 'p4',
                         {**draft, 'completed': [{'item': 'R33-01', 'evidence': 'e4.txt'}]},
                         ticket=cfail['ticket'], receiver='codex')
        check('R5-ordinary-still-rejected', rc == 1, rej2)
        closure2 = {**good_closure, 'candidate_signature': sc4.get('signature')}
        rc, offerc2 = relay(archive, task, 'publish', pw4, 'workbuddy', 'p4',
                            {**draft, 'completed': [{'item': 'R33-01', 'evidence': 'e4.txt'}],
                             'closure': closure2}, ticket=cfail['ticket'], receiver='codex')
        check('R5-closure-offer-2', rc == 0 and offerc2.get('state') == 'OFFERED', offerc2)
        rc, rec = claim_at('revc2', 'codex', 'rc2', ticket=offerc2['ticket'])
        rwc2 = Path(rec['continuation_workspace'])
        (rwc2 / 'rc2.txt').write_text('closure audit: all frozen criteria now pass\n', encoding='utf-8')
        rc, cpass = relay(archive, task, 'review', rwc2, 'codex', 'rc2',
                          {'checks': [{'id': 'R33-01', 'outcome': 'pass',
                                       'observed': 'amount and date match source; receipt verified',
                                       'evidence': 'rc2.txt'}]}, ticket=offerc2['ticket'])
        check('R6-closure-passed',
              rc == 0 and cpass.get('state') == 'INDEPENDENT_CLOSURE_PASSED'
              and cpass['review']['closure']['status'] == 'passed'
              and cpass['review']['batch_round'] == 3, (cpass.get('state'), (cpass.get('review') or {}).get('closure')))
        # final acceptance publish by independent reviewer is allowed after closure passed
        cfg = rwc2 / 'final.json'
        cfg.write_text(json.dumps({**draft, 'goal': plan['goal'], 'stage': '终验', 'next': '送用户终验',
                                   'completed': [{'item': 'R33-01', 'evidence': 'e4.txt'}]}, ensure_ascii=False), encoding='utf-8')
        proc = cli('relay.py', '--archive-root', archive, '--project', 'demo', '--task', task, 'publish',
                   '--agent', 'codex', '--session', 'rc2', '--workspace', str(rwc2),
                   '--parent-ticket', offerc2['ticket'], '--review', '--return-to', 'workbuddy',
                   '--request', str(cfg))
        try:
            fin = json.loads(proc.stdout)
        except ValueError:
            fin = {'raw': proc.stdout, 'err': proc.stderr}
        check('R6-final-user-review-allowed',
              proc.returncode == 0 and fin.get('state') in ('AWAIT_USER_REVIEW', 'OFFERED'), fin)
    print('R33-rounds %d/%d' % (sum(CHECKS), len(CHECKS)))
    return 0 if all(CHECKS) else 1


if __name__ == '__main__':
    sys.exit(self_test())
