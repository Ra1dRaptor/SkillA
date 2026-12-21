"""Exercise the real archive, dashboard HTTP routes and revision-bound feedback."""
import argparse
import json
import threading
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import relay
import workbench
from protocol_lib import state, workbench_progress


def self_test():
    checked = 0

    def expect(value, description):
        nonlocal checked
        if not value:
            raise AssertionError(description)
        checked += 1

    with TemporaryDirectory(prefix='erp-view-') as temp:
        root = Path(temp).resolve()
        archive = root/'archive'
        codex = root/'codex'
        wb = root/'workbuddy'
        for path in (archive/'projects/demo',codex,wb):
            path.mkdir(parents=True)
        evidence_root = root/'evidence-case'
        evidence_root.mkdir()
        (evidence_root/'trace.log').write_text('test entered actual business path\n', encoding='utf-8')
        (evidence_root/'PENDING.md').write_text('- [x] P-01 checked\n  - 证据：trace.log#L1\n'
            '- [x] P-02 optimistic check\n  - 证据：missing.log\n'
            '- [ ] P-03 integration\n  - 依赖：P-02\n  - 验收判据：checks real output\n', encoding='utf-8')
        state.atomic_file(evidence_root/'TASK_FLOW.json',state.canonical({'required':['P-01','P-02','P-03','P-04'],
            'next':{'P-03':'run pipeline verification'}}))
        rows,scope,valid = workbench_progress.queue(evidence_root)
        work = workbench_progress.summarize(rows,scope,valid)
        expect((work['verified'],work['total'],work['percent'],work['blocked'],work['awaiting_evidence'])==(1,4,25,2,2),
               'missing proof, frozen scope and incomplete dependency count separately')
        expect(rows[2]['criterion']=='checks real output' and rows[2]['next']=='run pipeline verification',
               'user sees expected result and exact next step')
        forecast = {'estimate':{'percent':60,'basis':'underlying stages','queue_signature':workbench_progress.signature(rows)},
                    'at':'2026-12-15T01:00:00+00:00'}
        expect(workbench_progress.summarize(rows,scope,valid,forecast)['estimated_percent']==60,
               'record-backed estimate is distinct from 25% completion')
        expect(workbench_progress.summarize(rows,scope,valid)['estimated_percent'] is None,
               'missing estimate is not synthesized')
        (evidence_root/'trace.log').write_text('\n', encoding='utf-8')
        changed,scope,valid = workbench_progress.queue(evidence_root)
        revoked=workbench_progress.summarize(changed,scope,valid,forecast)
        expect(revoked['percent']==0 and revoked['estimated_percent'] is None,
               'outdated estimate is invalidated by changed evidence')
        base = relay.location(archive,'demo','r1')
        (codex/'PENDING.md').write_text('- [x] E-01 check\n  - 证据：artifact.bin\n','utf-8')
        (codex/'artifact.bin').write_bytes(b'original fixture')
        record = {'goal':'Build a traceable deliverable','stage':'Design and evidence review','next':'Check normal path',
                  'window':'Codex audit window','changes':[{'path':'artifact.bin','change':'Initial build','reason':'Verify entry point'}],
                  'issues':['Missing initial receipt'],'estimate':{'percent':100,'basis':'closed whole fixture'}}
        first = workbench.activity(base,codex,'codex','C1','working',record,'e1')
        expect(workbench.activity(base,codex,'codex','C1','working',record,'e1')==first,'idempotent progress')
        workbench.activity(base,wb,'workbuddy','W1','working',dict(record,window='WB implementation window'),'e2')
        workbench.signal(codex,'C1','r1','cli','PreToolUse','sig')
        board = workbench.dashboard(archive)['tasks'][0]
        expect(board['state']=='IN_PROGRESS' and len(board['participants'])==2,'before relay shows both roles')
        expect(any(item.get('signal',{}).get('event_id')=='sig' for item in board['participants']),'received host signal surfaces')
        expect(len(board['timeline'])==2 and 'Missing initial receipt' in board['issues'],'latest notes and chronological observations')
        expect('dsh' in workbench.dashboard(archive)['agents'],'future host ID is reserved')
        expect(board['progress']['estimated_percent'] is None,'estimate requires an actual scope')
        draft = dict(record,scope='Same machine',files=['artifact.bin'],decisions=[],attempts=[],completed=[],open=[])
        candidate = relay.publish(base,archive,'demo','r1',codex,'codex','C1',None,draft,None,'workbuddy')
        board = workbench.dashboard(archive)['tasks'][0]
        expect(board['state']=='AWAIT_USER_REVIEW' and board['queue'][0]['done'],'candidate and actual queue are visible')
        server = ThreadingHTTPServer(('127.0.0.1',0),BaseHTTPRequestHandler)
        port = server.server_port
        server.RequestHandlerClass = workbench.handler(archive,port,'test-cookie')
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        conn = HTTPConnection('127.0.0.1',port,timeout=5)

        def call(path='/', method='GET', payload=None, **headers):
            body = state.canonical(payload) if payload is not None else None
            conn.request(method,path,body,{k.replace('_','-'):v for k,v in headers.items()})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()

        try:
            code,headers,html = call()
            expect(code==200 and b'/workbench.js' in html and 'SameSite=Strict' in headers['Set-Cookie'],'page assets and strict local cookie')
            for path in ('/workbench.css','/workbench.js','/api/tasks'):
                expect(call(path)[0]==200,'real HTTP asset or API '+path)
            expect(call('/private.txt')[0]==404,'no arbitrary workspace file serving')
            expect(call('/api/tasks',Host='other.example')[0]==403,'alternate host rejected')
            action={'project':'demo','task':'r1','ticket':candidate['ticket'],'event_id':'r1','decision':'return','note':'Review integration'}
            browser={'Cookie':'erp_session=test-cookie','Origin':f'http://127.0.0.1:{port}','X_ERP_User_Action':'feedback'}
            expect(call('/api/feedback','POST',action,**{**browser,'Origin':'http://other.example'})[0]==403,'cross origin cannot submit')
            expect(call('/api/feedback','POST',action,**{**browser,'Cookie':'invalid'})[0]==403,'missing session cannot submit')
            expect(call('/api/feedback','POST',dict(action,ticket='old'),**browser)[0]==409,'stale page cannot return latest artifact')
            code,_,body=call('/api/feedback','POST',action,**browser)
            returned=json.loads(body)
            expect(code==200 and returned['state']=='OFFERED' and returned['ticket'] in returned['prompt'],'user return generates valid WorkBuddy relay')
            shown=json.loads(call('/api/tasks')[2])['tasks'][0]
            expect(shown['returned']['message']=='不通过：Review integration' and shown['receiver']=='workbuddy','fresh GET shows decision and routing')
            check=relay.claim(base,wb,'workbuddy','W2',returned['ticket'])
            work=Path(check['continuation_workspace'])
            expect(not relay.pending_rows(work)[0]['done'],'dashboard action reopens actual queue in second agent')
            open_view=json.loads(call('/api/tasks')[2])['tasks'][0]
            expect(open_view['progress']['percent']==0,'active queue reads the bound reopened work copy')
            (work/'artifact.bin').write_bytes(b'revalidated altered fixture')
            (work/'PENDING.md').write_text('- [x] E-01 check\n  - 证据：artifact.bin\n','utf-8')
            resumed_view=json.loads(call('/api/tasks')[2])['tasks'][0]
            expect(resumed_view['progress']['percent']==100,'active queue reflects fresh proof before publication')
            candidate=relay.publish(base,archive,'demo','r1',work,'workbuddy','W2',None,draft,returned['ticket'])
            next_view=json.loads(call('/api/tasks')[2])['tasks'][0]
            expect(next_view['timeline'][0]['file_delta'] and next_view['state']=='AWAIT_USER_REVIEW','new revision has deterministic file deltas')
            artifact=next(row for row in next_view['timeline'][0]['file_delta'] if row['path']=='artifact.bin')
            expect(artifact['before_sha256']!=artifact['after_sha256'] and artifact['action']=='修改','both fingerprints anchor a changed file')
            approval=dict(action,ticket=candidate['ticket'],event_id='r2',decision='approve',note='')
            expect(call('/api/feedback','POST',approval,**browser)[0]==200,'owner can accept current version with one action')
            expect(json.loads(call('/api/tasks')[2])['tasks'][0]['state']=='DONE','approved version is live')
            expect(workbench.probe(archive,port),'launcher recognizes this archive and version')
            with patch('workbench.HTTPConnection.connect',side_effect=TimeoutError):
                expect(not workbench.probe(archive,port),'empty-loopback timeouts allow a cold start')
            try:
                workbench.probe(root,port)
            except ValueError:
                checked += 1
            else:
                raise AssertionError('launcher must reject a server for another archive')
            accepted_pointer = (base/'CURRENT.json').read_bytes()
            accepted_version = Path(candidate['archive_snapshot'])/'files/artifact.bin'
            accepted_bytes = accepted_version.read_bytes()
            accepted_view = workbench.read_task(base)
            archived = {'project':'demo','task':'r1','etag':accepted_view['lifecycle']['etag'],
                        'action':'void','event_id':'archive-r1','note':'Preserve this test outside the active list'}
            auth = {**browser,'X_ERP_User_Action':'task-lifecycle'}
            expect(call('/api/task-lifecycle','POST',archived,**{**auth,'Origin':'http://other.example'})[0]==403,
                   'cross origin cannot void a task')
            expect(call('/api/task-lifecycle','POST',archived,**browser)[0]==403,'feedback token is bound to its action')
            expect(call('/api/task-lifecycle','POST',dict(archived,task='missing'),**auth)[0]==409
                   and not (base.parent/'missing').exists(),'unknown task does not create an archive entry')
            code,_,payload=call('/api/task-lifecycle','POST',archived,**auth)
            disposition=json.loads(payload)
            expect(code==200 and disposition['voided'],'authorized workbench can void completed task')
            row=json.loads(call('/api/tasks')[2])['tasks'][0]
            expect(row['state']=='VOIDED' and row['original_state']=='DONE' and row['prompt'] is None
                   and row['timeline'][0]['kind']=='lifecycle','void preserves display history and usable identity')
            expect((base/'CURRENT.json').read_bytes()==accepted_pointer and accepted_version.read_bytes()==accepted_bytes,
                   'void preserves exact approval and archive artifact')
            expect(call('/api/task-lifecycle','POST',archived,**auth)[0]==200
                   and len(state.read_json(base/'TASK_LIFECYCLE.json')['events'])==1,'same void submission is idempotent')
            restore=dict(archived,action='restore',event_id='restore-r1')
            expect(call('/api/task-lifecycle','POST',restore,**auth)[0]==409,'stale page cannot reverse new disposition')
            expect(call('/api/feedback','POST',approval,**browser)[0]==409,'void task suspends relay feedback')
            restore.update(etag=disposition['etag'],note='')
            expect(call('/api/task-lifecycle','POST',restore,**auth)[0]==200 and relay.inspect(base)['state']=='DONE',
                   'restore returns exact prior state and user approval')
            expect(len(state.read_json(base/'TASK_LIFECYCLE.json')['events'])==2,'both user actions retain receipts')

            standalone=relay.location(archive,'demo','only-activity')
            workbench.activity(standalone,wb,'workbuddy','W2','working',record,'activity-only')
            mark = next((standalone/'activity').glob('*.json'))
            mark_bytes = mark.read_bytes()
            standalone_view=workbench.read_task(standalone)
            action=dict(archived,task='only-activity',etag=standalone_view['lifecycle']['etag'],event_id='void-activity')
            code,_,payload=call('/api/task-lifecycle','POST',action,**auth)
            expect(code==200 and workbench.read_task(standalone)['state']=='VOIDED','can void a test task that was never offered')
            expect(mark.read_bytes()==mark_bytes and not (standalone/'CURRENT.json').exists(),'trial work record stays intact')
            try:
                workbench.activity(standalone,wb,'workbuddy','W2','working',record,'late')
            except ValueError as exc:
                expect('作废' in str(exc),'void blocks later activity from reactivating the test')
            else:
                raise AssertionError('void allowed new activity')
            action.update(action='restore',etag=json.loads(payload)['etag'],event_id='restore-activity')
            expect(call('/api/task-lifecycle','POST',action,**auth)[0]==200
                   and workbench.read_task(standalone)['state']=='IN_PROGRESS','activity-only trial returns to prior state')
            holder=workbench.read_task(base)['participants']
            claim_scope=next(item for item in holder if item['session']=='W2')
            expect(claim_scope['host_scope']==str(wb),'recognizes an actual continuation marker after submission')
            unresolved={'workspace':str(wb/'.erp-handoffs/demo/r1/work/r0002-nonexistent')}
            workbench.relay_scope(base,unresolved,workbench.revisions(base,relay.current(base)))
            expect('host_scope' not in unresolved,'a path resembling a handoff grants no host scope')
        finally:
            conn.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
    print(f'[PASS] Workbench HTTP, live archive, owner feedback {checked}/{checked}')
    return 0


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test',action='store_true')
    parser.parse_args()
    raise SystemExit(self_test())
