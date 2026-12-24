"""Verify one clarification, consolidated findings, repair and final approval."""
import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import relay
import task_guard
import test_gate_fixtures
import workbench
from protocol_lib import checklist, role_fit, state


def self_test():
    checked = 0

    def expect(condition, label):
        nonlocal checked
        if not condition:
            raise AssertionError(label)
        checked += 1

    def rejected(run, label):
        try:
            run()
        except ValueError:
            expect(True,label)
        else:
            raise AssertionError(label)

    with TemporaryDirectory(prefix='erp-quality-') as temporary:
        home = Path(temporary).resolve()
        archive, owner, producer, reviewer = (home/name for name in ('archive','coordinator','producer','reviewer'))
        for directory in (archive/'projects/demo',owner,producer,reviewer):
            directory.mkdir(parents=True)
        base = relay.location(archive,'demo','inventory')
        goal = 'Publish a complete reconciled report with figures and error examples'
        queue = ('- [ ] E-01 Verify balance\n  - 验收判据：Reconcile total at 105\n  - 依赖：无\n  - 证据：\n'
                 '- [ ] E-02 Verify detail\n  - 验收判据：Explain each source row and its date\n  - 依赖：无\n  - 证据：\n')
        (owner/'PENDING.md').write_text(queue,'utf-8')
        (owner/'input.txt').write_text('Input: confirmed 105 + pending 20; two rows.\n','utf-8')
        state.atomic_file(owner/'TASK_FLOW.json',state.canonical({'task_id':'inventory','mode':'full',
                          'session_id':'C','required':['E-01','E-02'],'independent_review':True}))
        plan = {'goal':goal,'producer':'workbuddy','reviewer':'codex','items':['E-01','E-02'],'artifacts':['result.txt'],
                'questions':[{'id':'input-period','question':'Which period is reconciled?','why':'Date not visible in source','items':['E-02']}],
                'assumptions':['Use existing output layout'],
                'round_budget':{'max_review_rounds':4,'note':'fixture: three review rounds + headroom for the final pass'}}
        for name, contents in {'production-config.txt':'real file-write and execute event from strong configuration',
                               'review-config.txt':'file-read and independent run event from entry configuration',
                               'review-alternate.txt':'independent reconciliation rerun and defect detection, equal task band',
                               'design-config.txt':'layout rendering capability was denied'}.items():
            (owner/name).write_text(contents,'utf-8')
        def observed(model, level, evidence_file, **capabilities):
            return {'model':model,'mode':'local','level':level,'evidence':evidence_file,'capabilities':capabilities}

        strong = observed('profile-a',3,'production-config.txt',write=True,run=True,read=True)
        weak = observed('profile-b',1,'review-config.txt',read=True,run=True,write=True)
        adequate = observed('profile-c',3,'review-alternate.txt',read=True,run=True)
        plan['assignment']={'review_mode':'judgment','rubric':'same task, comparable opportunities to detect reconciliation defects',
                            'roles':{'producer':{'needs':['write','run'],'observed':strong},
                                     'reviewer':{'needs':['read','run'],'observed':weak}}}
        default = {'goal':goal,'scope':'Local task, roles authorized','stage':'Reconciliation and acceptance','next':'Continue with the original scope',
                   'files':['input.txt'],'changes':[],'decisions':[],'attempts':[],'open':[],'completed':[]}

        def action(name, work, agent, session, request, ticket=None, attach_configuration=True):
            if name == 'self-check':
                request = test_gate_fixtures.augment_self_check(request, work=work, base=base)
            elif name == 'review':
                request = test_gate_fixtures.augment_review(request, work=work, base=base)
            if name in ('self-check','review') and attach_configuration:
                mode_file=f'actual-model-{session}.txt'
                (work/mode_file).write_text(f'Actual host mode for {agent} in {session}. Ticket {ticket} recommends same local tools.','utf-8')
                selected=strong if name=='self-check' else adequate
                request={**request,'configuration':{**selected,'evidence':mode_file}}
            return relay.quality_action(base,archive,name,work,agent,session,ticket,request)

        def publish(work, agent, session, receiver=None, request=default, ticket=None):
            # return rounds must log this round's substantive progress (a fresh completed entry)
            body = request
            last = relay.current(base)
            _spec = {}
            try:
                _spec = relay.check_snapshot(base / last['snapshot'], last) if last else {}
            except Exception:
                _spec = {}
            if last and ((_spec.get('quality') or {}).get('phase') or (last.get('quality') or {}).get('phase')) in ('repairing', 'diagnose'):
                prior = {(str(r.get('item')), str(r.get('evidence'))) for r in (_spec.get('completed') or last.get('completed') or []) if isinstance(r, dict)}
                existing = [r for r in request.get('completed', []) if isinstance(r, dict) and (str(r.get('item')), str(r.get('evidence'))) not in prior]
                if not existing:
                    rows = []
                    try:
                        cur = relay.current(base)
                        qpath = base / cur['snapshot'] / 'checkpoint.json'
                        checks = (relay.state.read_json(qpath).get('quality') or {}).get('self_check', {}).get('checks') or {}
                        for ident, row in checks.items():
                            ev = (row or {}).get('evidence')
                            ref = (ev or {}).get('reference') if isinstance(ev, dict) else None
                            if ref:
                                rows.append({'item': ident, 'evidence': ref})
                    except Exception:
                        rows = []
                    if not rows:
                        for cand in sorted(work.glob('*.txt')):
                            if cand.stat().st_size:
                                rows.append({'item': 'repair-record', 'evidence': cand.name})
                                break
                    if rows:
                        body = {**request, 'completed': rows[:1]}
            return relay.publish(base,archive,'demo','inventory',work,agent,session,receiver,body,ticket)

        def claim(work, agent, session, ticket):
            receipt = relay.claim(base,work,agent,session,ticket)
            return Path(receipt['continuation_workspace'])

        def produce(work, artifact, edition):
            (work/'result.txt').write_text(artifact,'utf-8')
            names = []
            for ident in plan['items']:
                name = f'{edition}-{ident}.log'
                (work/name).write_text(f'Production check of current output for {ident} in {edition}.\n','utf-8')
                checklist.close(work,ident,name)
                names.append({'id':ident,'observed':f'Checked actual {edition} output', 'evidence':name})
            return names

        def audit(work, findings, edition):
            rows = []
            for ident in plan['items']:
                name = f'{edition}-{ident}-audit.log'
                (work/name).write_text(f'Independent observation in {edition} for {ident}: '+findings.get(ident,'matches original')+'\n','utf-8')
                row = {'id':ident,'outcome':'fail' if ident in findings else 'pass',
                       'observed':findings.get(ident,'matches original'),'evidence':name}
                if ident in findings:
                    row.update(expected='output matches source plus date',next='repair the normal generation entry and compare')
                rows.append(row)
            return {'checks':rows}

        def repair_notes(checks):
            return [{'id':row['id'],'change':'Correction from original source and new normal-entry test',
                     'evidence':row['evidence']} for row in checks]

        rejected(lambda: publish(owner,'codex','C'), 'explicit independent-review task may not take the legacy release path')
        rejected(lambda: action('prepare',owner,'codex','C',dict(plan,items=['E-01'])),'shortened work list cannot be frozen')
        prepared = action('prepare',owner,'codex','C',plan)
        expect(prepared['role_fit']['status']=='MISMATCH' and '对调' in prepared['role_fit']['action'],
               'strong producer and weak judgment reviewer is warned before dispatch')
        expect(task_guard.decision(owner)['ready']==['E-01'], 'independent work continues while the clarification blocks its dependents')
        reproducible = {**plan['assignment'],'review_mode':'reproducible'}
        assessed = role_fit.view(role_fit.normalize(reproducible,plan,lambda path:{'reference':path}))
        expect(assessed['status']=='READY', 'reproducible review can use proven read/run capabilities with a lower task band')
        unknown = role_fit.view(role_fit.normalize({},plan,None))
        expect(unknown['status']=='UNKNOWN', 'unknown capability is not waved through as a verified fit')
        auxiliary = {**reproducible,'roles':{**reproducible['roles'],'design-check':{'agent':'dsh','needs':['render'],
                     'observed':observed('profile-d',None,'design-config.txt',render=False)}}}
        assessed = role_fit.view(role_fit.normalize(auxiliary,plan,lambda path:{'reference':path}))
        expect(assessed['status']=='MISMATCH' and 'render' in assessed['issues'][0], 'auxiliary task duties need actual tools too')
        status = workbench.read_task(base)
        expect(status['quality']['user_action']=='answer' and status['quality']['questions'][0]['id']=='input-period','single batch of real questions visible')
        rejected(lambda: publish(owner,'codex','C','workbuddy'),'unanswered user-only information blocks dependent delivery')
        response={'answers':[{'id':'input-period','answer':'December 2026','source':'owner message 102'}]}
        rejected(lambda: action('clarify',owner,'workbuddy','bad',response),'only bound coordinator records initial answer')
        action('clarify',owner,'codex','C',response)
        expect(workbench.read_task(base)['quality']['user_action'] is None,'agent proceeds after the one answer batch')
        setup = publish(owner,'codex','C','workbuddy')
        expect(setup['quality']['phase']=='building' and setup['delivery_brief']['answers']['input-period']['answer']=='December 2026',
               'producer receives answers with the brief, no additional user action')
        work = claim(producer,'workbuddy','P',setup['ticket'])
        (work/'review-alternate.txt').write_bytes((owner/'review-alternate.txt').read_bytes())
        rejected(lambda: publish(work,'workbuddy','P','codex',ticket=setup['ticket']),'send without self-check is rejected')
        checks = produce(work,'Total 110; only row A.', 'initial')
        rejected(lambda: action('self-check',work,'workbuddy','P',{'checks':checks[:1]},setup['ticket']),'self-check must cover all criteria')
        action('self-check',work,'workbuddy','P',{'checks':checks},setup['ticket'])
        expect(task_guard.verification_step(work,'P',{})['next_id']=='ROLE-FIT','normal Stop hook directs role correction instead of premature submission')
        rejected(lambda: publish(work,'workbuddy','P','codex',ticket=setup['ticket']),'known inadequate judgment review cannot be scheduled')
        rejected(lambda: action('assign',work,'codex','wrong',{'source':'unbound','roles':{'reviewer':adequate}},setup['ticket']),
                 'an unrelated session cannot reassign the task')
        fixed_roles=action('assign',work,'workbuddy','P',{'source':'existing authorized configuration with relevant evidence',
                           'roles':{'reviewer':adequate}},setup['ticket'])
        expect(fixed_roles['status']=='READY' and task_guard.verification_step(work,'P',{})['next_id']=='SELF-CHECK',
               'authorized correction uses the original task and self-check')
        (work/'result.txt').write_text('Total 110; only row A. Changed since self-check.','utf-8')
        rejected(lambda: publish(work,'workbuddy','P','codex',ticket=setup['ticket']),'changed artifact cannot reuse self-check')
        (work/'result.txt').write_text('Total 110; only row A.','utf-8')
        original_input = (work/'input.txt').read_bytes()
        (work/'input.txt').write_text('shipped input changed after self-check: the audit no longer covers it','utf-8')
        rejected(lambda: publish(work,'workbuddy','P','codex',ticket=setup['ticket']),
                 'shipped non-artifact file changed after self-check invalidates the self-audit gate')
        (work/'input.txt').write_bytes(original_input)
        offered = publish(work,'workbuddy','P','codex',ticket=setup['ticket'])
        expect(offered['state']=='OFFERED' and offered['quality']['phase']=='reviewing','qualified candidate sent to independent reviewer, no owner wait')
        work = claim(reviewer,'codex','R',offered['ticket'])
        rejected(lambda: publish(work,'codex','R',ticket=offered['ticket']),'user cannot get an unreviewed candidate')
        expect(task_guard.verification_step(work,'R',{})['next_id']=='INDEPENDENT-REVIEW',
               'candidate stops at the independent-review gate')
        stale = audit(work,{},'intended-reviewer-never-ran')
        rejected(lambda: action('review',work,'codex','R',stale,offered['ticket'],attach_configuration=False),
                 'forecast configuration cannot pass on behalf of a new claimed reviewer')
        workbench.activity(base,work,'codex','R','working',{'goal':goal,'stage':'独立审核','next':'核能力','model':'profile-fallback'},'fallback')
        rejected(lambda: action('review',work,'codex','R',stale,offered['ticket']),
                 'explicit current activity with another model invalidates the prior model')
        workbench.activity(base,work,'codex','R','working',{'goal':goal,'stage':'独立审核','next':'按判据复算','model':'profile-c'},'restored')
        changed_queue=queue.replace('Explain each source row and its date','Explain each source row, date and account ID')
        old_queue=(work/'PENDING.md').read_text('utf-8')
        (work/'PENDING.md').write_text(old_queue.replace('Explain each source row and its date',
                                                       'Explain each source row, date and account ID'),'utf-8')
        amended_plan={key:value for key,value in plan.items() if key!='assignment'}
        action('prepare',work,'codex','R',{**amended_plan,'change_source':'owner message 108, include account ID'},offered['ticket'])
        rejected(lambda: action('review',work,'codex','R',stale,offered['ticket']), 'a changed criterion invalidates the original candidate')
        supplement=publish(work,'codex','R','workbuddy',ticket=offered['ticket'])
        expect(supplement['task']=='inventory' and supplement['quality']['amended_from']==offered['ticket'],
               'late scope continues in the original task with its previous ticket')
        work=claim(producer,'workbuddy','P1B',supplement['ticket'])
        expect((work/'result.txt').is_file(), 'late scope preserves prior business files for the producer')
        (work/'PENDING.md').write_text(changed_queue,'utf-8')
        refreshed=produce(work,'Total 110; only row A. Account A1/2026.', 'changed')
        action('self-check',work,'workbuddy','P1B',{'checks':refreshed},supplement['ticket'])
        offered=publish(work,'workbuddy','P1B','codex',ticket=supplement['ticket'])
        work=claim(reviewer,'codex','R1B',offered['ticket'])
        queue=changed_queue
        findings = {'E-01':'Observed total 110 expected 105','E-02':'Date and second row absent'}
        report = audit(work,findings,'round-one')
        rejected(lambda: action('review',work,'codex','R1B',{'checks':report['checks'][:1]},offered['ticket']), 'review cannot drip-feed findings')
        consolidated = action('review',work,'codex','R1B',report,offered['ticket'])
        expect(consolidated['receiver']=='workbuddy' and consolidated['quality']['review']['review_count']==1, 'single internal return to original producer')
        expect([row['id'] for row in consolidated['quality']['blockers']]==plan['items'], 'all actual findings returned together')
        expect(workbench.read_task(base)['quality']['user_action'] is None, 'user is not asked to relay or approve repair')
        work = claim(producer,'workbuddy','P2',consolidated['ticket'])
        expect(all(not item['done'] for item in relay.pending_rows(work)),'all returned work reopened with same IDs')
        same = produce(work,'Total 110; only row A. Account A1/2026.', 'changed')
        rejected(lambda: action('self-check',work,'workbuddy','P2',{'checks':same,'repairs':repair_notes(same)},consolidated['ticket']),
                 'same artifact and evidence cannot repeat approval review')
        for row in same:
            path=work/row['evidence']; path.write_text('Intentionally wrong independent repair experiment.\n','utf-8')
        # The original proof digest is invalidated by reopening and a fresh close.
        (work/'PENDING.md').write_text(queue,'utf-8')
        changed=produce(work,'Total 105. Row A and B; date absent.', 'partial')
        rejected(lambda: action('self-check',work,'workbuddy','P2',{'checks':changed,'repairs':repair_notes(changed)[:1]},consolidated['ticket']),
                 'repair receipt covers all findings from the independent review')
        action('self-check',work,'workbuddy','P2',{'checks':changed,'repairs':repair_notes(changed)},consolidated['ticket'])
        offered=publish(work,'workbuddy','P2','codex',ticket=consolidated['ticket'])
        work=claim(reviewer,'codex','R2',offered['ticket'])
        consolidated=action('review',work,'codex','R2',audit(work,{'E-02':'Date absent after partial fix'},'round-two'),offered['ticket'])
        expect(consolidated['quality']['repeat_ids']==['E-02'],'a repeat is identified by its frozen criterion')
        work=claim(producer,'workbuddy','P3',consolidated['ticket'])
        (work/'PENDING.md').write_text(queue,'utf-8')
        final=produce(work,'December 2026: confirmed 105; pending 20. Both input rows identified.','fixed')
        repaired=repair_notes(final)
        rejected(lambda: action('self-check',work,'workbuddy','P3',{'checks':final,'repairs':repaired},consolidated['ticket']),
                 'repeat requires actual root-cause diagnosis')
        repaired[1]['root_cause']='Renderer ignored the reconciled period specified in the input brief'
        action('self-check',work,'workbuddy','P3',{'checks':final,'repairs':repaired},consolidated['ticket'])
        offered=publish(work,'workbuddy','P3','codex',ticket=consolidated['ticket'])
        work=claim(reviewer,'codex','R3',offered['ticket'])
        outcome = action('review',work,'codex','R3',audit(work,{},'round-three'),offered['ticket'])
        expect(outcome['state']=='INDEPENDENT_REVIEW_PASSED','complete independent pass is retained for final submission')
        expect(task_guard.verification_step(work,'R3',{})['next_id']=='USER-SUBMISSION',
               'only a reviewed candidate reaches final-submission guidance')
        (work/'changed-mode.txt').write_text('Independent review host fell back to a parse-only session.','utf-8')
        reverted=observed('profile-fallback',1,'changed-mode.txt',read=True,run=False)
        action('assign',work,'codex','R3',{'source':'real host mode change','roles':{'reviewer':reverted}},offered['ticket'])
        rejected(lambda: publish(work,'codex','R3',ticket=offered['ticket']),'wrong mode after review also invalidates the approval')
        (work/'restored-mode.txt').write_text('Comparable audit capability and authorized execution restored.','utf-8')
        restored=observed('profile-c',3,'restored-mode.txt',read=True,run=True)
        action('assign',work,'codex','R3',{'source':'authorized audit configuration restored','roles':{'reviewer':restored}},offered['ticket'])
        rejected(lambda: publish(work,'codex','R3',ticket=offered['ticket']),'restoring assignment does not revive stale review')
        outcome=action('review',work,'codex','R3',audit(work,{},'round-three-verified-mode'),offered['ticket'],attach_configuration=False)
        original = (work/'result.txt').read_bytes()
        (work/'result.txt').write_bytes(original+b'New unreviewed addition\n')
        rejected(lambda: publish(work,'codex','R3',ticket=offered['ticket']),'review blessing cannot follow mutated candidate')
        (work/'result.txt').write_bytes(original)
        done=publish(work,'codex','R3',ticket=offered['ticket'])
        shown=workbench.read_task(base)
        expect(done['state']=='AWAIT_USER_REVIEW' and done['review_scope']=='final' and shown['quality']['user_action']=='final',
               'the only ownership decision after clarification is the final result')
        expect(shown['quality']['coverage']=={'total':2,'checked':2} and done['quality']['review_count']==3,'workbench shows real scope and attempts')
        result=relay.feedback(base,archive,done['ticket'],{'event_id':'user-final','decision':'approve','message':'通过全任务'})
        expect(result['state']=='DONE' and workbench.read_task(base)['quality']['user_action'] is None, 'owner finishes exact final revision')
    print(f'[PASS] long-task quality workflow {checked}/{checked}')
    return 0


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test',action='store_true')
    parser.parse_args()
    raise SystemExit(self_test())
