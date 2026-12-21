"""Exercise Rule 36 against fresh project directories and actual CLI/hook inputs."""
import argparse
import json
import os
import shlex
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile

from protocol_lib import checklist, intake, state
import check_pending
import task_guard


def exercise(root):
    results=[]

    def assert_case(name,actual,expected):
        results.append({"case":name,"actual":actual,"expected":expected,"pass":actual==expected})

    def invoke(script,*opts,stdin=''):
        cmd=[sys.executable,'-B','-X','utf8',str(Path(__file__).parent/(script+'.py')),'--root',str(root),*opts]
        return subprocess.run(cmd,input=stdin,encoding='utf-8',capture_output=True,timeout=25)

    def gate(*opts):
        return invoke('check_pending','--require-checklist',*opts).returncode

    def tool(name,dest):
        ev={'hook_event_name':'PreToolUse','session_id':'fixture','cwd':str(root),'tool_name':name,'tool_input':{'file_path':dest}}
        return json.loads(invoke('task_guard','--hook',stdin=json.dumps(ev)).stdout)

    queue=root/'PENDING.md'
    assert_case('A01-absent',gate(),2)
    queue.write_text('- [x] OLD-01 已交付（证据：previous.md）\n',encoding='utf-8')
    assert_case('A02-init',invoke('task_guard','--init','checklist','--daily','--setup-wb-hooks').returncode,0)
    assert_case('A03-previous',gate(),2)
    light=intake.submit(root,'现在几点了？','fixture','light')
    assert_case('A04-light',[light['item_id'],len(check_pending.parse_items(queue.read_text('utf-8')))],[None,1])
    ev={'hook_event_name':'UserPromptSubmit','session_id':'fixture','generation_id':'first','cwd':str(root),
        'prompt':'把30份合同按条款要点整理成表并标风险'}
    response=json.loads(invoke('task_guard','--hook',stdin=json.dumps(ev)).stdout)
    flow=state.read_json(root/'TASK_FLOW.json')
    ident=flow['current_intake_id']
    rows=check_pending.parse_items(queue.read_text('utf-8'))[1:]
    ids=[r['id'] for r in rows]
    assert_case('A05-natural',[len(rows),ident in response['hookSpecificOutput']['additionalContext'],
                all(checklist.field(r,'验收判据') and checklist.field(r,'依赖') for r in rows)],[3,True,True])
    assert_case('A06-open',gate(),1)
    assert_case('A07-preflight',gate('--before-work'),0)
    assert_case('A08-replay',task_guard.hook(root,ev,2)['continue'],True)
    saved=queue.read_text('utf-8')
    assert_case('A09-idempotent',len(check_pending.parse_items(saved)),4)
    queue.write_text(saved.replace('验收判据：','说明：',1),encoding='utf-8')
    assert_case('A10-no-criterion',gate('--before-work'),1)
    assert_case('A11-business-write',tool('Write','result.md')['hookSpecificOutput']['permissionDecision'],'deny')
    assert_case('A12-repair-permitted',tool('Edit','PENDING.md').get('continue'),True)
    queue.write_text(saved.replace('[ ]','[x]'),encoding='utf-8')
    assert_case('A13-empty-evidence',gate(),1)
    assert_case('A14-stop',task_guard.hook(root,dict(ev,hook_event_name='Stop'),2)['continue'],False)
    queue.write_text(saved,encoding='utf-8')
    explicit=[{'goal':'提取各合同标题','criterion':'每份原件均对应标题和页码','depends_on':[]},
              {'goal':'归并合同风险','criterion':'风险定位到原文条款和源文件','depends_on':[1]},
              {'goal':'核合同附件','criterion':'附表签署情况有逐项标注','depends_on':[1,2]}]
    assert_case('A15-plan',invoke('task_guard','--plan-for',ident,stdin=json.dumps(explicit)).returncode,0)
    assert_case('A16-incomplete-plan',invoke('task_guard','--plan-for',ident,stdin='[{"goal":"x"}]').returncode,2)
    assert_case('A17-context-block',task_guard.decision(root)['ready'],[ident])
    proof=root/'review.md'
    proof.write_text('   \n',encoding='utf-8')
    for label,ref in [('A18-blank',''),('A19-missing','missing.md'),('A20-traversal','../outside.md'),('A21-self','PENDING.md'),('A22-whitespace','review.md')]:
        assert_case(label,invoke('task_guard','--close-item',ident,'--evidence',ref).returncode,1)
    proof.write_text('每份合同标题均与原件对应\n风险第5条位置一致\n附件页码完整\n',encoding='utf-8')
    assert_case('A23-bad-line',invoke('task_guard','--close-item',ident,'--evidence','review.md#L9').returncode,1)
    assert_case('A24-dependency',invoke('task_guard','--close-item',ids[1],'--evidence','review.md#L2').returncode,1)
    for idx,item in enumerate(ids,1):
        assert_case(f'A25-close-{idx}',invoke('task_guard','--close-item',item,'--evidence',f'review.md#L{idx}').returncode,0)
    assert_case('A26-all-done',gate(),0)
    output=root/'交付物';output.mkdir();(output/'test.md').write_text('verified output',encoding='utf-8')
    contract={'task_id':'checklist','revision':'1','required':[{'id':'O-01','pending_ids':['OLD-01',*ids],'check':'files_present','expect':{'files':['test.md']}}]}
    state.atomic_file(root/'CONTRACT.json',state.canonical(contract))
    assert_case('A27-accept',invoke('accept').returncode,0)
    assert_case('A28-release',gate('--release'),0)
    import dispatch_guard
    clean_queue = queue.read_text('utf-8')
    queue.write_text(clean_queue.rstrip('\n') + '\n'
                     + '- [x] a-01 核对 a-01\n  - 验收判据：对应数字一致\n  - 依赖：无\n  - 写集：无\n  - 证据：已关闭\n'
                     + '- [x] b-01 核对 b-01\n  - 验收判据：对应数字一致\n  - 依赖：无\n  - 写集：无\n  - 证据：已关闭\n', encoding='utf-8')
    base={'task_id':'checklist','wave_id':'01'}
    parent=dict(base,parent='owner')
    branches=[{'id':name,'question':'核对 '+name,'criterion':'对应数字一致','writes':[]} for name in ('a-01','b-01')]
    dispatch_guard.update(root,'decide',{'task_id':'checklist','wave_id':'01','parent':'owner',
        'items':[{'id':b['id'],'criterion':b['criterion'],'writes':[],'depends_on':[]} for b in branches],
        'host':{'platform':'fixture-host','subagent_tool':'Agent','available':True,'max_slots':4,'evidence':['fixture host tools']},
        'model':{'name':'fixture-model','tier':'fixture-tier','evidence':['fixture session'],'verify':''},
        'authorization':{'parallel':True,'source':'fixture authorization','evidence':['fixture prompt']},
        'decision':'parallel','evidence':['review.md']})
    dispatch_guard.update(root,'plan',dict(parent,sources=['review.md'],branches=branches))
    assert_case('AB01-unreturned',task_guard.decision(root)['next_id'],'DISPATCH')
    assert_case('AB02-release-unreturned',gate('--release'),1)
    for b in branches:
        dispatch_guard.update(root,'report',dict(base,branch_id=b['id'],conclusion='核对无差异',met=True,evidence=['review.md']))
    assert_case('AB03-await-review',task_guard.decision(root)['open_waves'][0]['state'],'AWAIT_PARENT_REVIEW')
    assert_case('AB04-release-no-parent',gate('--release'),1)
    intake.submit(root,'暂停','fixture','pause')
    assert_case('AB05-pause',task_guard.decision(root)['decision'],'WAIT')
    intake.submit(root,'继续','fixture','resume')
    dispatch_guard.update(root,'review',dict(parent,decision='accept',note='已核原件',originals=['review.md'],checks={'a-01':'数字已核','b-01':'字段已核'}))
    queue.write_text(clean_queue, encoding='utf-8')
    assert_case('AB06-reviewed',gate('--release'),0)
    proof.write_text('第一条已篡改\n风险第5条位置一致\n附件页码完整\n',encoding='utf-8')
    assert_case('A29-drift',gate(),1)
    assert_case('A30-release-drift',invoke('check_pending','--release').returncode,1)
    second=intake.submit(root,'请生成所有转账凭据','tomorrow','second')
    assert_case('A31-fresh-event',[second['item_id']!=ident,len(second['checklist'])],[True,3])
    txt=queue.read_text('utf-8');queue.write_text(txt.replace(second['item_id']+'-3','OTHER-03',1),encoding='utf-8')
    assert_case('A32-missing-row',gate(),2)
    queue.write_text(txt,encoding='utf-8')
    assert_case('A33-new-parent',gate('--before-work'),0)
    assert_case('A34-unrelated-rejected',gate('--intake-id','IN-99999'),2)
    event=intake.submit(root,'更新两个文件的日期','tomorrow','two')
    assert_case('A35-two-files',len(event['checklist']),3)
    event=intake.submit(root,'生成汇总表，核对发票，导出报告','tomorrow','three')
    assert_case('A36-deliverables',len(event['checklist']),3)
    event=intake.submit(root,'修复日期字段','tomorrow','small')
    assert_case('A37-small',len(event['checklist']),0)
    assert_case('A38-old-cannot-replace-new',gate(),2)
    assert_case('A39-promote',invoke('task_guard','--plan-for',event['item_id'],stdin=json.dumps(explicit)).returncode,0)
    assert_case('A40-explicit-preflight',gate('--before-work'),0)
    assert_case('A41-lossless-original',queue.read_text('utf-8').startswith('- [x] OLD-01 已交付'),True)
    # An IDE setting is opt-in. Test its different Stop signal on stdin/stdout and stderr.
    assert_case('H01-ide-setup',invoke('task_guard','--setup-wb-hooks','--hook-host','ide').returncode,0)
    for host,name in (('cli','settings.local.json'),('ide','settings.json')):
        cfg=state.read_json(root/'.codebuddy'/name)['hooks']
        assert_case('H02-three-'+host,sorted(cfg),['PreToolUse','Stop','UserPromptSubmit'])
        command=cfg['Stop'][0]['hooks'][0]['command']
        assert_case('H03-option-'+host,'--hook-host '+host in command,True)
        pin=task_guard.project_pin(root,host)
        opts=['--hook','--hook-host',host,'--project-pin',pin]
        submit={'session_id':host+'-ready','hook_event_name':'UserPromptSubmit','cwd':str(root),'prompt':'审核所有资料'}
        stop={'session_id':submit['session_id'],'hook_event_name':'Stop'}
        def run_event(obj):
            return invoke('task_guard',*opts,stdin=json.dumps(obj))
        assert_case('H04-unbound-'+host,json.loads(run_event(stop).stdout)['continue'],True)
        assert_case('H05-submit-'+host,run_event(submit).returncode,0)
        signal=run_event(stop)
        signal_body=json.loads(signal.stdout)
        assert_case('H06-reentry-'+host,[signal.returncode,signal_body['continue'],bool(signal.stderr),
                    bool(signal_body.get('stopReason' if host=='ide' else 'reason'))],
                    [2 if host=='ide' else 0,False,host=='ide',True])
        assert_case('H07-wrong-cwd-'+host,json.loads(run_event(dict(stop,cwd=str(root.parent))).stdout)['continue'],True)
        assert_case('H08-wrong-sid-'+host,json.loads(run_event(dict(stop,session_id='unbound')).stdout)['continue'],True)
        assert_case('H09-no-pin-'+host,task_guard.hook(root,stop,2)['continue'],True)
        assert_case('H10-cancel-'+host,run_event(dict(stop,stop_reason='cancelled')).returncode,0)
        if host=='cli':
            git=shutil.which('git')
            bash=(Path(git).resolve().parents[1]/'bin/bash.exe') if git and os.name=='nt' else None
            executable=str(bash) if bash and bash.exists() else shutil.which('bash') if os.name!='nt' else None
            if executable:
                dispatched=subprocess.run([executable,'--noprofile','--norc','-c',command],input=json.dumps(stop),
                                         encoding='utf-8',capture_output=True,timeout=20,cwd=root)
                assert_case('H11-git-bash',[dispatched.returncode,json.loads(dispatched.stdout)['continue']],[0,False])
            else:
                assert_case('H11-posix-parse-only',shlex.split(command)[6],root.as_posix())
    return results


def closure_regressions(root):
    import relay
    import workbench
    results = []

    def check(case, actual, expected):
        results.append({'case':case,'actual':actual,'expected':expected,'pass':actual==expected})

    def rejection(action):
        try:
            action()
        except (OSError,ValueError):
            return True
        return False

    def fixture(leaf, content, ids):
        work = root/leaf
        work.mkdir()
        plan = {'task_id':leaf,'mode':'full','required':ids,'session_id':'fixture',
                'blocked':{},'next':{},'progress':{}}
        state.atomic_file(work/'TASK_FLOW.json',state.canonical(plan))
        (work/'PENDING.md').write_text(content,encoding='utf-8')
        (work/'proof.txt').write_text('Normal entry, expected output matched\nIndependent unit rerun passed\n',encoding='utf-8')
        return work

    work = fixture('revision-flow','# 待办\n',[])
    criteria = [
        {'goal':'校验计算入口','criterion':'固定夹具满足约定的正常调用','depends_on':[]},
        {'goal':'验证下游汇总','criterion':'原文件与输出汇总逐行一致','depends_on':[1]},
        {'goal':'单独验证本地归档','criterion':'交接原件和摘要同时存在','depends_on':[]},
    ]
    original = intake.submit(work,'请核对所有工作','fixture','assignment',plan=criteria)
    first, dependent, independent = [item['id'] for item in original['checklist']]
    for ident in (first,dependent,independent):
        checklist.close(work,ident,'proof.txt#L1')
    duplicate = intake.submit(work,'延用现有事项','fixture','duplicate')
    intake.resolve(work,duplicate['item_id'],'duplicate',first,'同一事项重送')
    flow = state.read_json(work/'TASK_FLOW.json')
    check('C01-valid-disposition',intake.verified_resolutions(work,flow)=={duplicate['item_id']},True)
    bogus = {**flow,'intake_resolutions':{duplicate['item_id']:{'kind':'context','target':None,'note':'不同决定'}}}
    check('C02-altered-disposition',rejection(lambda:intake.verified_resolutions(work,bogus)),True)
    stale = {**flow,'task_id':'another-task'}
    check('C03-old-task-disposition',rejection(lambda:intake.verified_resolutions(work,stale)),True)
    intake_path = work/'.protocol-state/intake'/(duplicate['key']+'.json')
    before = intake_path.read_bytes()
    intake_path.unlink()
    check('C04-missing-disposition-event',rejection(lambda:intake.verified_resolutions(work,flow)),True)
    state.atomic_file(intake_path,before)
    edit = intake.submit(work,'改成新口径','fixture','revision')
    intake.resolve(work,edit['item_id'],'revision',first,'按用户提供的新口径重新验证')
    path = work/'.protocol-state/intake'/(edit['key']+'.json')
    reopened = state.read_json(path)['reopened']
    expected_digest = checklist.evidence(work,'proof.txt#L1')
    check('C05-original-proof-traced',reopened[first],{'closed':True,'reference':'proof.txt#L1','sha256':expected_digest})
    queue = {row['id']:row for row in relay.pending_rows(work)}
    check('C06-dependent-reopened',[queue[first]['done'],queue[dependent]['done'],queue[independent]['done']],[False,False,True])
    check('C07-old-active-proof-cleared',[(checklist.row_evidence(queue[item]),checklist.field(queue[item],'证据摘要'))
             for item in (first,dependent)],[(None,None),(None,None)])
    check('C08-reclose-dependency-order',rejection(lambda:checklist.close(work,dependent,'proof.txt#L2')),True)
    checklist.close(work,first,'proof.txt#L2')
    checklist.close(work,dependent,'proof.txt#L2')
    intake.resolve(work,edit['item_id'],'revision',first,'按用户提供的新口径重新验证')
    flow = state.read_json(work/'TASK_FLOW.json')
    check('C09-repeat-resolution-keeps-proof',checklist.check(work,all_active=True)[0],0)
    check('C10-source-dispositions-kept',intake.verified_resolutions(work,flow)=={duplicate['item_id'],edit['item_id']},True)
    check('C11-new-proof-digest',checklist.field(relay.pending_rows(work)[0],'证据摘要'),checklist.evidence(work,'proof.txt#L2'))

    content = ('- [ ] W-01 执行隔离安装\n  - 验收判据：版本和规则锁与交付清单一致\n  - 依赖：无\n  - 证据：\n'
               '- [ ] W-02 核对实际安装结果\n  - 验收判据：入口唯一并有本会话回读\n  - 依赖：W-01\n  - 证据：\n')
    work = fixture('plain-flow',content,['W-01','W-02'])
    event = {'hook_event_name':'Stop','session_id':'fixture','cwd':str(work)}
    check('C12-frozen-dependency-order',rejection(lambda:checklist.close(work,'W-02','proof.txt')),True)
    check('C13-frozen-proof-required',rejection(lambda:checklist.close(work,'W-01','missing.txt')),True)
    check('C14-frozen-close',checklist.close(work,'W-01','proof.txt#L1')['closed'],'W-01')
    log = work/'proof.txt'
    original_bytes = log.read_bytes()
    log.write_text('Changed dependency evidence\n',encoding='utf-8')
    check('C15-frozen-dependency-proof-drift',rejection(lambda:checklist.close(work,'W-02','proof.txt')),True)
    state.atomic_file(log,original_bytes)
    check('C16-frozen-close-with-dependency',checklist.close(work,'W-02','proof.txt#L2')['remaining'],0)
    check('C17-no-contract-valid-return',task_guard.hook(work,event,2)['continue'],True)
    log.write_text('Changed ordinary task evidence\n',encoding='utf-8')
    stopped = task_guard.hook(work,event,2)
    check('C18-no-contract-evidence-drift',[stopped['continue'],'W-01' in stopped['reason']],[False,True])
    state.atomic_file(log,original_bytes)
    inline = check_pending.parse_items('- [x] AUDIT-01 已复验（证据：proof.txt#L1）\n')[0]
    check('C19-legacy-inline-proof',checklist.row_evidence(inline),'proof.txt#L1')
    repeated = check_pending.parse_items('- [x] AUDIT-01 已复验\n  - 证据：proof.txt#L1\n  - evidence: proof.txt#L2\n')[0]
    check('C20-duplicate-evidence',checklist.row_evidence(repeated),None)

    archive = root/'archive'
    (archive/'projects/pilot').mkdir(parents=True)
    base = relay.location(archive,'pilot','plain-flow')
    draft = {'goal':'现场升级复核','stage':'逐项验收完成','scope':'本机试验','next':'提交用户确认',
             'files':['proof.txt'],'changes':[],'decisions':[],'attempts':[],'completed':[],'open':[]}
    workbench.activity(base,work,'workbuddy','fixture','checkpoint',draft,'acceptance-start')
    stopped = task_guard.hook(work,event,2)
    check('C21-registered-no-contract-submit',[stopped['continue'],'publish --review' in stopped['reason']],[False,True])
    offer = relay.publish(base,archive,'pilot','plain-flow',work,'workbuddy','fixture',None,draft)
    check('C22-actual-review-wait',task_guard.hook(work,event,2)['continue'],True)
    pin = task_guard.project_pin(work,'cli')
    feedback = dict(event,hook_event_name='UserPromptSubmit',prompt='通过',generation_id='user-approval')
    task_guard.hook(work,feedback,2,pin=pin)
    awaiting = task_guard.hook(work,{'hook_event_name':'Stop','session_id':'fixture'},2,pin=pin)
    check('C23-host-approval-stop-binding',[awaiting['continue'],offer['ticket'] in awaiting['reason']],[False,True])
    paused = dict(event,stop_reason='user_pause')
    check('C24-pause-before-processing-decision',task_guard.hook(work,paused,2)['continue'],True)
    return results


def self_test(as_json=False):
    with tempfile.TemporaryDirectory(prefix='checklist-') as td:
        root=Path(td).resolve()/"项目 含空格"
        root.mkdir()
        records=exercise(root) + closure_regressions(root)
    failed=[r for r in records if not r['pass']]
    if as_json:
        print(json.dumps({'count':len(records),'cases':records,'failed':failed},ensure_ascii=False))
    else:
        for row in failed:
            print('[FAIL]',row)
        print(f"[{'FAIL' if failed else 'PASS'}] Rule-36 {len(records)-len(failed)}/{len(records)}")
    return int(bool(failed))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test',action='store_true')
    parser.add_argument('--json',action='store_true')
    args=parser.parse_args()
    return self_test(args.json)


if __name__=='__main__':
    raise SystemExit(main())
