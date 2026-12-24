"""Exercise round handoffs and the separate completion of a collaborative task."""
import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import relay
import workbench
from protocol_lib import state


def self_test():
    import test_gate_fixtures
    test_gate_fixtures.patch_publish()
    count = 0

    def check(value, label):
        nonlocal count
        if not value:
            raise AssertionError(label)
        count += 1

    def rejects(call, label):
        try:
            call()
        except ValueError:
            check(True,label)
        else:
            raise AssertionError(label)

    with TemporaryDirectory() as place:
        root = Path(place).resolve()
        archive, first, second, third = (root / name for name in ('archive','codex','workbuddy','dsh'))
        for path in (archive/'projects/demo',first,second,third):
            path.mkdir(parents=True)
        base = relay.location(archive,'demo','rules')
        (first/'selection.txt').write_text('Compare both candidates and record expected observations.\n', 'utf-8')
        queue = ('- [x] E-01 Compare options\n  - 验收判据：Compare both outputs\n  - 证据：selection.txt\n'
                 '- [ ] E-02 Final delivery\n  - 依赖：E-01\n  - 验收判据：Final output checked from its entry\n')
        (first/'PENDING.md').write_text(queue,'utf-8')
        workflow = {'need':'needed','reason':'An independent specialist must prepare final output',
                    'final_criteria':['Reconciled final file plus error checks'],
                    'round':{'label':'Approve direction','goal':'Confirm option to build',
                             'criteria':['Both feasible options and tradeoffs visible'],'items':['E-01'],'review':'user'}}
        request = {'goal':'Deliver the complete reviewed result','stage':'Direction ready','scope':'Local files only',
                   'next':'Prepare and verify final output','files':['selection.txt'],'changes':[],'decisions':[],
                   'attempts':[],'completed':[],'open':[],'workflow':workflow}
        workbench.activity(base,first,'codex','C1','working',request,'first-round')
        active = workbench.read_task(base)
        check(active['goal']==request['goal'] and active['workflow']['round']['goal']=='Confirm option to build',
              'task goal and round goal are independently visible')
        check(active['workflow']['state']=='awaiting' and active['workflow']['round']['state']=='working',
              'need is recorded separately from actual participation')
        no_user = {**request,'workflow':{**workflow,'round':{**workflow['round'],'review':'agent'}}}
        rejects(lambda: relay.publish(base,archive,'demo','rules',first,'codex','C1','workbuddy',no_user),
                'publish cannot quietly bypass a declared user gate')
        rejects(lambda: workbench.activity(base,first,'codex','C1','working',no_user,'rewrite-plan'),
                'a follow-up progress record cannot silently drop an existing review gate')
        (first/'PENDING.md').write_text(queue.replace('[x] E-01','[ ] E-01'),'utf-8')
        rejects(lambda: relay.publish(base,archive,'demo','rules',first,'codex','C1','workbuddy',request),
                'unfinished round evidence cannot reach user approval')
        (first/'PENDING.md').write_text(queue,'utf-8')
        handoff = {k:v for k,v in request.items() if k != 'workflow'}
        offered = relay.publish(base,archive,'demo','rules',first,'codex','C1','workbuddy',handoff)
        view = workbench.read_task(base)
        check(offered['state']=='AWAIT_USER_REVIEW' and offered['review_scope']=='round' and not offered['prompt'],
              'CLI inherits the recorded round gate and does not reveal a premature handoff')
        check(not (Path(offered['archive_snapshot'])/'复制给下一端.txt').exists(), 'no premature recipient instructions saved')
        check(view['workflow']['round']['state']=='awaiting_user' and view['workflow']['final_state']=='working',
              'round approval request does not turn into a final review')
        check(view['progress']['verified']==1 and view['progress']['total']==2,'later task is still open')
        rejects(lambda: relay.claim(base,second,'workbuddy','W1',offered['ticket']),'receiver cannot claim before user approval')
        rejects(lambda: relay.feedback(base,archive,offered['ticket'],{'event_id':'bad','decision':'return',
                'message':'退回','affected':['E-02']}),'round return cannot target another round')
        rejects(lambda: relay.feedback(base,archive,offered['ticket'],{'event_id':'wrong-scope','decision':'approve',
                'message':'可以，全任务通过'}),'explicit final language cannot pass a round')
        rejects(lambda: relay.feedback(base,archive,offered['ticket'],{'event_id':'negation','decision':'approve',
                'message':'结果有错，当前不能通过','decision_text':'通过'}),'negative full reply cannot be approved by cutting a phrase')
        returned = relay.feedback(base,archive,offered['ticket'],{'event_id':'r1','decision':'return','message':'退回：请给可复算依据'})
        check(returned['state']=='OFFERED' and returned['receiver']=='codex', 'round return routes to the responsible party')
        check(next(row for row in workbench.read_task(base)['timeline'] if row['ticket']==offered['ticket'] and row['kind']=='revision')['round_status']=='returned',
              'rejected round remains identifiable in history')
        repair = relay.claim(base,first,'codex','C1',returned['ticket'])
        work = Path(repair['continuation_workspace'])
        rows = relay.pending_rows(work)
        check(not any(row['done'] for row in rows) and len(rows)==2,'only affected work reopens and remaining items survive')
        record = state.read_json(work/relay.REVIEW_NOTE)
        check(record['reopen']==['E-01'], 'the original next round is unaffected')
        (work/'PENDING.md').write_text(queue,'utf-8')
        rejects(lambda: relay.publish(base,archive,'demo','rules',work,'codex','C1','workbuddy',request,returned['ticket']),
                'same proof cannot pass a rejected round')
        rejects(lambda: relay.publish(base,archive,'demo','rules',work,'codex','C1','workbuddy',no_user,returned['ticket']),
                'repair cannot drop the existing user gate')
        (work/'selection.txt').write_text('Both outputs independently measured, with source rows and units.\n','utf-8')
        updated = relay.publish(base,archive,'demo','rules',work,'codex','C1','workbuddy',request,returned['ticket'])
        rejects(lambda: relay.feedback(base,archive,offered['ticket'],{'event_id':'stale','decision':'approve','message':'通过'}),
                'the stale approval cannot apply to the updated round')
        vote={'event_id':'pass-round','decision':'approve','message':'通过本轮'}
        approved = relay.feedback(base,archive,updated['ticket'],vote)
        check(approved['state']=='OFFERED' and approved['ticket']==updated['ticket'] and approved['prompt'],
              'pass opens the exact candidate to the intended receiver')
        check('user_feedback' not in approved and approved['round_feedback']['review_scope']=='round',
              'round approval never creates final acceptance')
        check(relay.feedback(base,archive,updated['ticket'],vote)['feedback_result']=='ALREADY_RECORDED',
              'retry cannot approve a different round or change state')
        rendering = workbench.read_task(base)
        check(rendering['workflow']['round']['state']=='complete' and rendering['workflow']['final_state']=='working',
              'the workbench clearly distinguishes the two completion levels')
        received = relay.claim(base,second,'workbuddy','W1',approved['ticket'])
        target = Path(received['continuation_workspace'])
        after = workbench.read_task(base)
        check(after['workflow']['state']=='collaborating' and after['workflow']['round']['state']=='unknown',
              'claim does not copy previous round completion into the recipient’s new work')
        automated = {**workflow,'round':{'label':'Independent review','goal':'Prepare the checked final chart',
                                       'criteria':['Final chart and negative control'],'items':['E-02'],'review':'agent'}}
        workbench.activity(base,target,'workbuddy','W1','working',{**request,'workflow':automated},'build')
        check(workbench.read_task(base)['workflow']['round']['review']=='agent','routine round calls for agent review')
        (target/'final.txt').write_text('Final output was verified with expected input and negative control.\n','utf-8')
        (target/'PENDING.md').write_text(queue.replace('[ ] E-02','[x] E-02')+'  - 证据：final.txt\n','utf-8')
        next_offer = relay.publish(base,archive,'demo','rules',target,'workbuddy','W1','dsh',
                                   {**request,'workflow':automated,'files':['final.txt']},approved['ticket'])
        check(next_offer['state']=='OFFERED' and next_offer['review_scope'] is None,'routine review hands off without an owner vote')
        verify = relay.claim(base,third,'dsh','D1',next_offer['ticket'])
        destination = Path(verify['continuation_workspace'])
        final_review={**automated,'round':{**automated['round'],'label':'Final delivery','review':'user'}}
        target_request={**request,'workflow':final_review,'files':['final.txt']}
        workbench.activity(base,destination,'dsh','D1','working',target_request,'final-stage')
        weakened={**target_request,'workflow':{**final_review,'final_criteria':['Ignore the original result']}}
        rejects(lambda: workbench.activity(base,destination,'dsh','D1','working',weakened,'weakened'),
                'activity cannot rewrite the already published final criteria')
        rejects(lambda: relay.publish(base,archive,'demo','rules',destination,'dsh','D1',None,weakened,next_offer['ticket']),
                'publication cannot rewrite the already published final criteria')
        relay.resume(base,third,'dsh','D1','D2',next_offer['ticket'])
        check(workbench.read_task(base)['workflow']['round']['label']=='Final delivery',
              'resuming with another session carries the current review plan')
        final = relay.publish(base,archive,'demo','rules',destination,'dsh','D2',None,
                              {k:v for k,v in target_request.items() if k!='workflow'},next_offer['ticket'])
        view = workbench.read_task(base)
        check(final['review_scope']=='final' and view['workflow']['final_state']=='awaiting_user' and view['progress']['percent']==100,
              'all business checks and final owner acceptance are distinct')
        check(any(item.get('stage')=='本轮用户验收' and item.get('message')=='通过本轮' for item in view['timeline']),
              'historic round approval survives later handoffs')
        rejects(lambda: relay.feedback(base,archive,final['ticket'],vote), 'prior round vote is not a final approval')
        done = relay.feedback(base,archive,final['ticket'],{**vote,'event_id':'pass-final','message':'通过全任务'})
        check(done['state']=='DONE' and workbench.read_task(base)['workflow']['final_state']=='done','only final approval completes the task')

        solo = relay.location(archive,'demo','solo')
        workbench.activity(solo,first,'codex','C1','working',
                           {**request,'workflow':{'need':'solo','reason':'One report and no dependent roles'}},'solo')
        check(workbench.read_task(solo)['workflow']['state']=='solo','ordinary work may stay single-agent')
        ordinary = relay.location(archive,'demo','legacy')
        workbench.activity(ordinary,first,'codex','C1','working',handoff,'legacy')
        legacy = workbench.read_task(ordinary)['workflow']
        check(legacy['need']=='unknown' and legacy['round']['state']=='unknown' and legacy['final_criteria'],
              'legacy tasks retain real criteria and unknown round metadata')
        from dispatch_guard import update
        (first/'TASK_FLOW.json').write_bytes(state.canonical({'task_id':'branch-demo'}))
        (first/'PENDING.md').write_text(
            '- [ ] a 目标a\n  - 验收判据：Evidence identifies exact rows\n  - 依赖：无\n  - 写集：无\n'
            '- [ ] b 目标b\n  - 验收判据：Totals reconcile\n  - 依赖：无\n  - 写集：无\n', encoding='utf-8')
        branch = relay.location(archive,'demo','branch-demo')
        update(first,'decide',{'task_id':'branch-demo','wave_id':'checks','parent':'codex',
            'items':[{'id':'a','criterion':'Evidence identifies exact rows','writes':[],'depends_on':[]},
                     {'id':'b','criterion':'Totals reconcile','writes':[],'depends_on':[]}],
            'host':{'platform':'fixture-host','subagent_tool':'Agent','available':True,'max_slots':4,'evidence':['fixture host tools']},
            'model':{'name':'fixture-model','tier':'fixture-tier','evidence':['fixture session'],'verify':''},
            'authorization':{'parallel':True,'source':'fixture authorization','evidence':['fixture prompt']},
            'decision':'parallel','evidence':['selection.txt']})
        update(first,'plan',{'task_id':'branch-demo','wave_id':'checks','parent':'codex',
                             'branches':[{'id':'a','question':'Check rows','criterion':'Evidence identifies exact rows','writes':[]},
                                         {'id':'b','question':'Check totals','criterion':'Totals reconcile','writes':[]}],
                             'sources':['selection.txt']})
        workbench.activity(branch,first,'codex','C1','working',handoff,'branches-reserved')
        check(workbench.read_task(branch)['workflow']['state']=='awaiting','same-host reservation is not active collaboration')
        update(first,'report',{'task_id':'branch-demo','wave_id':'checks','branch_id':'a',
                               'conclusion':'Observed independently','met':True,'evidence':['selection.txt']})
        workbench.activity(branch,first,'codex','C1','working',handoff,'branches-returned')
        check(workbench.read_task(branch)['workflow']['state']=='collaborating','a same-host subagent report counts as collaboration')
    print(f'[PASS] collaboration workflow {count}/{count}')
    return 0


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test',action='store_true')
    parser.parse_args()
    raise SystemExit(self_test())
