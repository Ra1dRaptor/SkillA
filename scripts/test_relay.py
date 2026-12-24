"""Regression checks for the local handoff protocol, using only isolated workspaces."""
import argparse
import concurrent.futures
import subprocess
import sys
import tempfile
from pathlib import Path

import relay
from protocol_lib import state


def self_test():
    import test_gate_fixtures
    test_gate_fixtures.patch_publish()
    count = 0

    def check(result, title):
        nonlocal count
        count += 1
        if not result:
            raise AssertionError(title)

    def rejected(fn, *args):
        try:
            fn(*args)
        except (ValueError, OSError, KeyError):
            return True
        return False

    from task_guard import hook
    temp_root = state.native_path(Path(tempfile.gettempdir()).resolve())
    with tempfile.TemporaryDirectory(dir=temp_root) as temp:
        root=state.logical_path(Path(temp).resolve())
        archive=root/'archive'
        codex, wb, third=(root/p for p in ('codex','wb','review'))
        for folder in (archive/'projects/demo', codex, wb, third):
            folder.mkdir(parents=True)
        base=relay.location(archive,'demo','e1')
        blob=b'Name A, local private original\r\n\xff\xfe\x00\x80\n'
        (codex/'contract.bin').write_bytes(blob)
        (codex/'PENDING.md').write_text('- [ ] E-01 implement\n',encoding='utf-8')
        (codex/'TASK_FLOW.json').write_bytes(state.canonical({'task_id':'e1','session_id':'s1','required':['E-01']}))
        log=codex/'.protocol-state/intake/original.json'
        log.parent.mkdir(parents=True)
        log.write_bytes(b'{"source":"recorded input"}')
        draft={'goal':'Preserve this request exactly','stage':'E2','scope':'Local development and audit',
               'next':'Implement the decision and rerun acceptance', 'files':['contract.bin'],
               'changes':[{'path':'contract.bin','change':'Added the input','reason':'Keep evidence'}],
               'decisions':[{'choice':'Use the verified input','reason':'Traceable','basis':'contract.bin'}],
               'attempts':[{'action':'Compare empty input','result':'Rejected','basis':'contract.bin'}],
               'completed':[{'item':'Selected method','evidence':'contract.bin'}],
               'open':[{'item':'E-01','next':'Implement','criterion':'Acceptance passes','dependency':'none'}]}
        initial=relay.publish(base,archive,'demo','e1',codex,'codex','s1','workbuddy',draft)
        snapshot=Path(initial['archive_snapshot'])
        check(initial['state']=='OFFERED' and initial['ticket'] in initial['prompt'],'offer and prompt use a common ticket')
        check((snapshot/'files/contract.bin').read_bytes()==blob,'private ordinary file is copied byte-for-byte')
        check((snapshot/'files/PENDING.md').exists(),'existing project anchors are captured')
        check('Compare empty input' in (snapshot/'HANDOFF.md').read_text('utf-8'),'human-readable failures retained')
        check(rejected(relay.claim,base,wb,'codex','s1',initial['ticket']),'wrong recipient')
        check(rejected(relay.claim,base,wb,'workbuddy','s1','0'*64),'wrong ticket')
        check(rejected(relay.publish,base,archive,'demo','e1',codex,'codex','s1','workbuddy',draft),'two simultaneous senders')
        (snapshot/'files/contract.bin').write_bytes(blob+b'x')
        check(rejected(relay.claim,base,wb,'workbuddy','s2',initial['ticket']),'tampered shared file')
        (snapshot/'files/contract.bin').write_bytes(blob)
        summary=relay.inspect(base)
        check(summary['ticket']==initial['ticket'] and summary['prompt']==initial['prompt'],'re-open prompt after interruption')
        calls=[]
        for session in ('s2','s3'):
            calls.append([sys.executable,'-B','-X','utf8',relay.__file__,'--archive-root',str(archive),'--project','demo',
                          '--task','e1','claim','--agent','workbuddy','--workspace',str(wb),'--session',session,'--ticket',initial['ticket']])
        def command(argv):
            return subprocess.run(argv,capture_output=True,text=True,encoding='utf-8',timeout=30)
        with concurrent.futures.ThreadPoolExecutor() as pool:
            result=list(pool.map(command,calls))
        check(sorted(r.returncode for r in result)==[0,1],'two processes may not both claim')
        head=relay.current(base)
        session=head['session']
        check(Path(head['local_snapshot'],'files','contract.bin').read_bytes()==blob,'local copy is complete')
        working=Path(head['continuation_workspace'])
        check(state.read_json(working/'TASK_FLOW.json')['session_id']==session,'continuation flow binds to claiming session')
        check((working/'.protocol-state/intake/original.json').read_bytes()==log.read_bytes(),'prior assignment is retained byte-for-byte')
        (working/'local-changes.txt').write_text('ongoing work',encoding='utf-8')
        check(relay.claim(base,wb,'workbuddy',session,initial['ticket'])['claim']=='RESUME_EXISTING','same session retry is idempotent')
        check(rejected(relay.resume,base,wb,'workbuddy','other','s4',initial['ticket']),'incorrect previous session')
        resumed=relay.resume(base,wb,'workbuddy',session,'s4',initial['ticket'])
        check(resumed['claim']=='RESUMED','same-agent model switch resumes current checkpoint')
        check(state.read_json(working/'TASK_FLOW.json')['session_id']=='s4','new model binds to same working copy')
        check((working/'local-changes.txt').read_text('utf-8')=='ongoing work','retry and model switch retain local changes')
        check(rejected(relay.claim,base,wb,'workbuddy',session,initial['ticket']),'replaced session loses the claim')
        check(relay.resume(base,wb,'workbuddy',session,'s4',initial['ticket'])['claim']=='RESUME_EXISTING','same resume retry is idempotent')
        session='s4'
        unchanged=wb/'PENDING.md';unchanged.write_text('workbench notes',encoding='utf-8')
        check(unchanged.read_text('utf-8')=='workbench notes','existing workspace entry preserved')
        check(rejected(relay.publish,base,archive,'demo','e1',wb,'workbuddy',session,'codex',draft,head['ticket']),'prior task IDs cannot be dropped between hops')
        unchanged.write_text('- [ ] E-01 continue\n',encoding='utf-8')
        (wb/'contract.bin').write_bytes(blob)
        check(rejected(relay.publish,base,archive,'demo','e1',working,'workbuddy',session,None,draft,head['ticket']),'open work cannot mark complete')
        check(rejected(relay.publish,base,archive,'demo','e1',working,'workbuddy',session,'codex',dict(draft,scope='External publish'),head['ticket']),'handoff cannot expand authorization')
        check(rejected(relay.publish,base,archive,'demo','e1',working,'workbuddy',session,'codex',dict(draft,goal='New goal'),head['ticket']),'original objective is retained')
        check(rejected(relay.publish,base,archive,'demo','e1',third,'workbuddy',session,'codex',draft,head['ticket']), 'different workspace cannot publish the claimed task')
        queue = working/'PENDING.md'
        original = ('- [x] E-01 delivered\n  - 证据：contract.bin\n'
                    '- [x] E-02 integration\n  - 依赖：E-01\n  - 证据：test.log\n'
                    '- [x] E-03 unaffected\n  - 证据：contract.bin\n')
        queue.write_text(original,encoding='utf-8')
        (working/'test.log').write_text('First integration verified against fixture',encoding='utf-8')
        followup=relay.publish(base,archive,'demo','e1',working,'workbuddy',session,'codex',
                               dict(draft,stage='E5',files=['contract.bin']),head['ticket'])
        check(followup['revision']==2 and followup['parent_ticket']==initial['ticket'],'successor revision bound to predecessor')
        check(rejected(relay.claim,base,wb,'workbuddy',session,initial['ticket']),'old prompt cannot reopen new work')
        accepted=relay.claim(base,third,'codex','different-model',followup['ticket'])
        check(accepted['revision']==2 and Path(accepted['local_snapshot'],'files/contract.bin').read_bytes()==blob,'round trip across two role environments')
        check(Path(accepted['continuation_workspace'],'test.log').is_file(),'handoff carries closure evidence omitted from draft file list')
        review_work=Path(accepted['continuation_workspace'])
        queue=review_work/'PENDING.md'
        queue.write_text(original.replace('[x] E-01','[ ] E-01'),encoding='utf-8')
        closed=dict(draft,open=[])
        check(rejected(relay.publish,base,archive,'demo','e1',review_work,'codex','different-model',None,closed,accepted['ticket']),'pending queue overrides optimistic human status')
        queue.write_text(original.replace('test.log','missing.bin'),encoding='utf-8')
        check(rejected(relay.publish,base,archive,'demo','e1',review_work,'codex','different-model',None,closed,accepted['ticket']),'nonexistent closure proof is rejected')
        queue.write_text(original,encoding='utf-8')
        submission=relay.publish(base,archive,'demo','e1',review_work,'codex','different-model',None,closed,
                                 accepted['ticket'],'workbuddy')
        candidate=Path(submission['archive_snapshot'])
        check(submission['revision']==3 and relay.inspect(base)['state']=='AWAIT_USER_REVIEW','technical closure needs human acceptance')
        check(submission['prompt'] is None and '不通过' in submission['owner_prompt'],'candidate asks only for a decision')
        check((candidate/'files/test.log').is_file(),'closure evidence included even if omitted from draft files')
        check(rejected(relay.claim,base,wb,'workbuddy',session,submission['ticket']),'review snapshot cannot be claimed for writing')
        check(relay.outgoing_status(review_work,'different-model','e1')['state']=='AWAIT_USER_REVIEW','same task can pause for real owner dependency')
        check(relay.outgoing_status(review_work,'wrong-session','e1') is None,'unrelated session cannot wait under old marker')
        check(hook(review_work,{'hook_event_name':'Stop','session_id':'different-model','cwd':str(review_work)},2)=={'continue':True},'host stop honors actual owner wait')
        change={'event_id':'user-1','decision':'return','message':'不通过：修订实现后重新验证集成','affected':['E-01']}
        hook_event={'hook_event_name':'UserPromptSubmit','session_id':'different-model','cwd':str(review_work),
                    'generation_id':change['event_id'],'prompt':change['message']}
        check('feedback --ticket' in hook(review_work,hook_event,2)['hookSpecificOutput']['additionalContext'],'user reply is routed to feedback without new intake')
        check(queue.read_text('utf-8')==original and len(list((review_work/'.protocol-state/relay-user-events').glob('*.json')))==1,'hook retains the literal decision and original queue')
        check(rejected(relay.feedback,base,archive,submission['ticket'],dict(change,decision='approve')),'negative reply cannot approve')
        check(rejected(relay.feedback,base,archive,submission['ticket'],dict(change,affected=['E-99'])),'no arbitrary new pending IDs')
        approval={'event_id':'user-2','decision':'approve','message':'通过'}
        check(rejected(relay.feedback,base,archive,accepted['ticket'],approval),'user reply must bind to current candidate')
        check(rejected(relay.feedback,base,archive,submission['ticket'],dict(approval,message='收到，看一下')),'acknowledgment is not a decision')
        returned=relay.feedback(base,archive,submission['ticket'],change)
        check(returned['revision']==4 and returned['receiver']=='workbuddy' and returned['ticket'] in returned['prompt'],'configured producer can be reached from a single user rejection')
        check(relay.feedback(base,archive,submission['ticket'],change)['feedback_result']=='ALREADY_RECORDED','duplicate rejection does not multiply work')
        check(rejected(relay.feedback,base,archive,submission['ticket'],approval),'old candidate cannot be approved after return')
        check((candidate/'files/PENDING.md').read_text('utf-8')==original,'old review is immutable')
        repaired=relay.claim(base,wb,'workbuddy','repair-model',returned['ticket'])
        fix=Path(repaired['continuation_workspace'])
        pending=fix/'PENDING.md'
        rows=relay.pending_rows(fix)
        check([(row['id'],row['done']) for row in rows]==[('E-01',False),('E-02',False),('E-03',True)],'affected and dependent items reopen, valid independent evidence stays')
        check(state.read_json(fix/relay.REVIEW_NOTE)['message']==change['message'],'producer sees original feedback')
        check(relay.check_snapshot(Path(repaired['local_snapshot']),repaired)['goal']==draft['goal'],'original goal and unmodified inputs are retained')
        check(rejected(relay.publish,base,archive,'demo','e1',fix,'workbuddy','repair-model',None,closed,returned['ticket']),'user return cannot skip work')
        pending.write_text(original,encoding='utf-8')
        check(rejected(relay.publish,base,archive,'demo','e1',fix,'workbuddy','repair-model',None,closed,returned['ticket']),'old evidence used for reopened tasks is rejected')
        (fix/'contract.bin').write_bytes(blob+b'\nverified update')
        (fix/'test.log').write_text('Reverified with updated implementation and error input',encoding='utf-8')
        audited=relay.publish(base,archive,'demo','e1',fix,'workbuddy','repair-model','codex',
                              dict(closed,files=['contract.bin','test.log']),returned['ticket'])
        ready=relay.claim(base,third,'codex','audit-again',audited['ticket'])
        second=relay.publish(base,archive,'demo','e1',Path(ready['continuation_workspace']),
                             'codex','audit-again',None,closed,audited['ticket'],'workbuddy')
        check(second['revision']==6 and second['state']=='AWAIT_USER_REVIEW','fix and independent review lead to a new owner candidate')
        check(rejected(relay.feedback,base,archive,second['ticket'],dict(approval,event_id=change['event_id'])),'old user event cannot be reused on new candidate')
        generic=relay.feedback(base,archive,second['ticket'],{'event_id':'user-3','decision':'return','message':'不通过'})
        third_pass=relay.claim(base,wb,'workbuddy','owner-recheck',generic['ticket'])
        third_root=Path(third_pass['continuation_workspace'])
        check(not any(row['done'] for row in relay.pending_rows(third_root)),'bare rejection reopens all prior project criteria')
        (third_root/'fresh.log').write_text('Rechecked all three criteria, including integration with changed input',encoding='utf-8')
        (third_root/'PENDING.md').write_text(original.replace('证据：contract.bin','证据：fresh.log').replace('证据：test.log','证据：fresh.log'),encoding='utf-8')
        last=relay.publish(base,archive,'demo','e1',third_root,'workbuddy','owner-recheck',None,closed,generic['ticket'])
        final=relay.feedback(base,archive,last['ticket'],approval)
        check(final['state']=='DONE' and relay.inspect(base)['user_feedback']['ticket']==last['ticket'],'only explicit user acceptance closes the reviewed artifact')
        check(relay.feedback(base,archive,last['ticket'],approval)['feedback_result']=='ALREADY_RECORDED','same approval can be recorded without duplicate transition')
        check(final['prompt'] is None and final['owner_prompt'] is None,'finished task requires no relay or further approval prompt')
        hold_base=relay.location(archive,'demo','e2')
        (codex/'old-file.txt').write_text('frozen evidence of old member',encoding='utf-8')
        hold_draft=dict(draft,files=['contract.bin','old-file.txt'])
        sent=relay.publish(hold_base,archive,'demo','e2',codex,'codex','c2','workbuddy',hold_draft)
        check(rejected(relay.hold_offer,hold_base,'workbuddy','x',sent['ticket'],'need review'),'wrong sender cannot pause')
        stopped=relay.hold_offer(hold_base,'codex','c2',sent['ticket'],'need review')
        check(stopped['state']=='OFFER_HELD' and relay.inspect(hold_base)['prompt'] is None,'preproduction hold hides old offer')
        check(rejected(relay.claim,hold_base,wb,'workbuddy','w2',sent['ticket']),'preproduction hold prevents claiming')
        (codex/'old-file.txt').unlink()
        revised_draft=dict(draft,removed_files=['old-file.txt'])
        check(rejected(relay.publish,hold_base,archive,'demo','e2',codex,'codex','c2','dsh',revised_draft,sent['ticket'],None,True),
              'pause cannot switch receiving agent')
        replacement=relay.publish(hold_base,archive,'demo','e2',codex,'codex','c2','workbuddy',revised_draft,sent['ticket'],None,True)
        check(replacement['revision']==2 and replacement['parent_ticket']==sent['ticket'],'replacement preserves prior revision')
        check(rejected(relay.claim,hold_base,wb,'workbuddy','w2',sent['ticket']),'old paused ticket is superseded')
        check(relay.claim(hold_base,wb,'workbuddy','w2',replacement['ticket'])['state']=='ACTIVE','fresh release can be claimed')
        from audit_gate import attach, build, close, observe, record_read, verdict
        review_root=root/'audit'; review_root.mkdir()
        review_base=relay.location(archive,'demo','audit')
        source=review_root/'feature.txt'; source.write_text('first line\nsecond line\n',encoding='utf-8')
        (review_root/'earlier.log').write_text('Previous patch has green tests',encoding='utf-8')
        queue=review_root/'PENDING.md'
        initial_queue='- [ ] AUDIT-01 审阅\n- [ ] PKG-01 重打包\n'
        queue.write_text(initial_queue,encoding='utf-8')
        (review_root/'TASK_FLOW.json').write_bytes(state.canonical({'task_id':'audit','mode':'full','required':['AUDIT-01','PKG-01']}))
        scope={'task_id':'audit','revision':'r1','sources':{'feature.txt':[[1,2]]},
               'audit_id':'AUDIT-01','package_id':'PKG-01','package':{'output':'dist/next.zip',
               'previous_sha256':'0'*64,'members':{'feature.txt':'feature.txt'}}}
        (review_root/'AUDIT_SCOPE.json').write_bytes(state.canonical(scope))
        attach(review_root,'AUDIT_SCOPE.json')
        queue.write_text('- [x] AUDIT-01 审阅\n  - 证据：earlier.log\n- [x] PKG-01 重打包\n  - 证据：earlier.log\n',encoding='utf-8')
        audit_ready=dict(closed,files=['feature.txt'],completed=[])
        check(verdict(review_root)['stage']=='READ' and rejected(relay.publish,review_base,archive,'demo','audit',review_root,
              'codex','review-session',None,audit_ready),'uncontracted audit cannot submit with previous batch evidence')
        observation=observe(review_root,'feature.txt',1,2)
        note='Read both lines from this revision'
        (review_root/'review.md').write_text(note,encoding='utf-8')
        record_read(review_root,'feature.txt',1,2,note,'review.md',{},observation['observation'])
        check(verdict(review_root)['stage']=='BUILD' and rejected(relay.publish,review_base,archive,'demo','audit',review_root,
              'codex','review-session',None,audit_ready),'uncontracted audit cannot submit before its current package')
        package_command=['python','-c',"import sys,zipfile; z=zipfile.ZipFile(sys.argv[1],'w'); z.write('feature.txt'); z.close()",'{package}']
        check(build(review_root,package_command)['stage']=='READY','actual audit build binds fresh ZIP to current evidence')
        queue.write_text(initial_queue,encoding='utf-8')
        close(review_root)
        check(verdict(review_root)['stage']=='CLOSED' and verdict(review_root).get('closed') is True,
              'audit status after close returns CLOSED instead of crashing')
        shipped=relay.publish(review_base,archive,'demo','audit',review_root,'codex','review-session',None,audit_ready)
        audit_snapshot=Path(shipped['archive_snapshot'])/'files'
        check((audit_snapshot/'dist/next.zip').is_file(),'actual audit inline receipt and fresh package reach owner review')
        check((audit_snapshot/'.protocol-state/audit/closed').is_dir(),'closed audit receipt is retained')
        deep_task='review-with-long-windows-checkpoint-paths'
        deep_base=relay.location(archive,'demo',deep_task)
        deep_scope='nested-fixture-'+'x'*48+'/retained-current-report-and-artifact/'+('长路径夹具'*7)+'.txt'
        path=state.native_path(codex/deep_scope)
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text('An evidence stream under a long path',encoding='utf-8')
        draft_deep=dict(draft,files=['contract.bin',deep_scope])
        deep=relay.publish(deep_base,archive,'demo',deep_task,codex,'codex','deep-c','workbuddy',draft_deep)
        receiving=relay.claim(deep_base,wb,'workbuddy','deep-w',deep['ticket'])
        transferred=state.native_path(Path(receiving['continuation_workspace'])/deep_scope)
        check(transferred.read_bytes()==path.read_bytes(),'deep Windows fixture reaches normal prepare, archive and claim')
        check(len(str(state.logical_path(transferred)))>248,'deep fixture exercises extended-path IO')
        check(rejected(relay.location,archive,'demo','../escape'),'only the existing archive project may receive work')
        check(rejected(relay.describe,third,dict(closed,files=['../outside'])),'transfer boundary enforced')
        check(Path(initial['archive_snapshot']).exists(),'prior revision remains accessible')
    print(f'[PASS] Local relay {count}/{count}')
    return 0


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test',action='store_true')
    parser.parse_args()
    raise SystemExit(self_test())
