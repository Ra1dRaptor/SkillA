"""Verify real local worker processes, claimant exclusion and resumable handoffs."""
import argparse
from contextlib import ExitStack
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from protocol_lib import checklist, state, workbench_lifecycle
import relay
import relay_receiver

DRAFT = {'goal': 'Carry the original fixture into the next local stage', 'stage': 'Receive and validate',
         'scope': 'This isolated task and workspace', 'next': 'Verify the byte-preserved artifact',
         'files': ['original.bin'], 'open': [], 'changes': [], 'decisions': [], 'attempts': [], 'completed': []}
ORIGINAL = b'fixture\r\n\x00\xff\r\n'

QUALITY_ITEMS = ('E-01', 'E-02')


def quality_child(data, work, snapshot):
    checkpoint = state.read_json(snapshot/'checkpoint.json')
    assert data['quality_route']['phase'] == checkpoint['quality']['phase']
    assert 'HANDOFF.md' in data['prompt'] and '共同归档' in data['prompt']
    plan = checkpoint['delivery_brief']['plan']
    route = data['quality_route']
    artifact = work/'result.txt'
    draft = {**DRAFT, 'stage':'Validated fixture pass', 'files':['original.bin','result.txt']}
    commands = data['commands']

    def run(command, filename, request):
        import test_gate_fixtures
        base_dir = Path(data['local_snapshot']).parent.parent
        request = test_gate_fixtures.augment_cli_req(command.split()[0], request, work, base=base_dir)
        state.atomic_file(work/filename, state.canonical(request))
        result = subprocess.run(commands[command], cwd=work, capture_output=True, timeout=15)
        if result.returncode:
            raise AssertionError(result.stdout.decode('utf-8','replace')+result.stderr.decode('utf-8','replace'))
        return json.loads(result.stdout)

    if route['role']=='producer':
        assert data['owner']==plan['producer']
        assert 'self-check' in data['prompt']
        repairing = route['phase']=='repairing'
        artifact.write_text('Reconciled 105; date present' if repairing else 'Reconciled 105; date omitted', 'utf-8')
        evidence = [{'id':row['id'],'evidence':checklist.row_evidence(row)} for row in relay.pending_rows(work) if row['done']]
        for ident in QUALITY_ITEMS:
            if any(row['id']==ident for row in evidence):
                continue
            path = f'production-{data["revision"]}-{ident}.log'
            (work/path).write_text(f'Fixture production check {ident} revision {data["revision"]}.\n','utf-8')
            checklist.close(work,ident,path)
            evidence.append({'id':ident,'evidence':path})
        checks = [{**row,'observed':'Rechecked current fixture output'} for row in evidence]
        repairs = [{'id':row['id'],'change':'Restored date in the normal artifact','evidence':row['evidence']}
                   for row in checks if row['id']=='E-02' and repairing]
        run('self-check','quality-request.json',{'checks':checks, 'repairs':repairs})
        body = dict(draft)
        if repairing:
            body['completed'] = [{'item': row['id'], 'evidence': row['evidence']} for row in checks[:1]]
        assert run('publish','handoff-request.json',body)['state']=='OFFERED'
    else:
        assert data['owner']==plan['reviewer']
        assert 'INDEPENDENT_REVIEW_PASSED' in data['prompt'] and 'publish --review' in data['prompt']
        failed = 'date omitted' in artifact.read_text('utf-8')
        checks = []
        for ident in QUALITY_ITEMS:
            path = f'audit-{data["revision"]}-{ident}.log'
            is_missing = failed and ident=='E-02'
            actual = 'Date omitted' if is_missing else 'Normal entry matched requested field'
            (work/path).write_text(f'Independent fixture review {ident}: {actual}.\n','utf-8')
            row = {'id':ident,'outcome':'fail' if is_missing else 'pass','observed':actual,'evidence':path}
            if is_missing:
                row.update(expected='Date from original input present', next='Restore the date and verify from the normal entry')
            checks.append(row)
        result = run('review','quality-request.json',{'checks':checks})
        if failed:
            assert result['state']=='OFFERED' and result['receiver']==plan['producer']
        else:
            assert result['state']=='INDEPENDENT_REVIEW_PASSED'
            assert run('publish --review','handoff-request.json',draft)['state']=='AWAIT_USER_REVIEW'
    return 0


def child(action):
    data = json.load(sys.stdin)
    assert 'command' not in data and data['schema'] == 1
    work = Path(data['workspace'])
    snapshot = Path(data['local_snapshot'])
    assert work == state.logical_path(Path.cwd().resolve())
    assert (work / 'original.bin').read_bytes() == (snapshot / 'files' / 'original.bin').read_bytes() == ORIGINAL
    if action=='quality':
        return quality_child(data,work,snapshot)
    marker = work/'effects.log'
    with marker.open('ab') as stream:
        stream.write((action + '\n').encode())
    if action == 'fail':
        print('controlled nonzero exit', flush=True)
        return 17
    if action == 'hang':
        time.sleep(30)
        return 0
    if action == 'return':
        archive = Path(data['archive_root'])
        project, task, ticket = data['project'], data['task'], data['ticket']
        agent = data['owner']
        other = 'workbuddy' if agent == 'codex' else 'codex'
        draft = {**DRAFT, 'stage':'Published by isolated child', 'files':['original.bin','effects.log']}
        import test_gate_fixtures
        draft = test_gate_fixtures.augment_plain_publish(draft, work=work)
        base = relay.location(archive, project, task)
        relay.publish(base, archive, project, task, work, agent, data['session'], other, draft, ticket)
    return 0


def self_test():
    import test_gate_fixtures
    test_gate_fixtures.patch_publish()
    count = 0

    def check(value, label):
        nonlocal count
        if not value:
            raise AssertionError(label)
        count += 1

    def rejected(fn, *args):
        try:
            fn(*args)
        except (ValueError, RuntimeError):
            return True
        return False

    with tempfile.TemporaryDirectory(prefix='erp-receiver-') as temp:
        workspace = state.logical_path(Path(temp).resolve())
        archive = workspace / 'archive'
        codex, wb = (workspace / host for host in ('codex','workbuddy'))
        for folder in (archive/'projects/demo', codex, wb):
            folder.mkdir(parents=True)
        (codex/'original.bin').write_bytes(ORIGINAL)
        (wb/'original.bin').write_bytes(ORIGINAL)
        program = Path(relay_receiver.__file__).resolve()
        executable = str(Path(sys.executable).resolve())
        source = str(Path(__file__).resolve())

        def offer(task, owner='codex', to='workbuddy'):
            base = relay.location(archive, 'demo', task)
            sender = codex if owner == 'codex' else wb
            result = relay.publish(base, archive, 'demo', task, sender, owner, f'sender-{task}', to, DRAFT)
            return base, result

        def command(task, to, work, action, *options, once=True):
            argv = [executable, '-B', '-X', 'utf8', source, '--fixture-child', action]
            return [executable, '-B', '-X', 'utf8', str(program), '--archive-root', str(archive), '--project', 'demo',
                    '--task', task, '--agent', to, '--workspace', str(work), '--adapter', 'stdin-json',
                    '--command-json', json.dumps(argv), '--idle-timeout', '4', *(['--once'] if once else []), *options]

        def run(task, to, work, action, *options):
            try:
                result = subprocess.run(command(task, to, work, action, *options), capture_output=True, timeout=60)
            except subprocess.TimeoutExpired as exc:
                raise AssertionError(f'receiver action {action} timed out after {exc.timeout}s for {task}/{to}') from exc
            return result.returncode, json.loads(result.stdout)

        def listener_diag(children):
            rows = []
            for index, (proc, output) in enumerate(children):
                try:
                    output.seek(0)
                    text = output.read().decode('utf-8', 'replace')
                    output.seek(0)
                except Exception as exc:  # noqa: BLE001 - diagnostic only
                    text = f'<output unreadable: {exc}>'
                rows.append({'role': ('workbuddy', 'codex')[index] if index < 2 else str(index),
                             'exit': proc.poll(), 'output': text[-1200:]})
            return rows

        def quality_diag(base_path, children=None):
            head = relay.current(base_path) or {}
            receivers = {}
            folder = base_path / 'receivers'
            if folder.is_dir():
                for path in sorted(folder.glob('*/status.json')):
                    try:
                        row = state.read_json(path)
                        receivers[path.parent.name] = {k: row.get(k) for k in ('state', 'ticket', 'heartbeat_at',
                                                                                 'last_error', 'details', 'adapter')}
                    except Exception as exc:  # noqa: BLE001
                        receivers[path.parent.name] = {'error': str(exc)}
            payload = {'current': {k: head.get(k) for k in ('state', 'revision', 'owner', 'session', 'receiver',
                                                             'ticket', 'local_snapshot', 'continuation_workspace')},
                       'delivery': relay_receiver.delivery_status(base_path),
                       'receivers': receivers}
            if children is not None:
                payload['listeners'] = listener_diag(children)
            return payload

        def require(value, label, base_path=None, children=None):
            nonlocal count
            if not value:
                detail = '' if base_path is None else ' | ' + json.dumps(quality_diag(base_path, children), ensure_ascii=False)[:3500]
                raise AssertionError(label + detail)
            count += 1

        base, head = offer('success')
        check(relay_receiver.delivery_status(base, head)['mode'] == 'manual', 'manual copy with receiver never started')
        ticket = head['ticket']
        code, receipt = run('success', 'workbuddy', wb, 'return', '--expect-ticket', ticket, '--from-agent', 'codex')
        next_head = relay.current(base)
        check(code == 0 and receipt['state'] == 'ADVANCED', 'WorkBuddy-protocol receiver advanced via independent process')
        check(next_head['receiver'] == 'codex' and next_head['parent_ticket'] == ticket, 'live archive has correct next revision')
        check(Path(receipt['logs']['stdout']).is_file(), 'stdout stays in receiving workspace')
        code, second = run('success', 'codex', codex, 'return', '--from-agent', 'workbuddy')
        check(code == 0 and second['state'] == 'ADVANCED' and relay.current(base)['revision'] == 3,
              'other receiving role independently advances the same task')
        check(run('success', 'workbuddy', wb, 'return', '--retry-ticket', ticket)[0] == 1,
              'superseded ticket cannot be recovered')

        base, initial = offer('wrong-role')
        ticket = initial['ticket']
        code, mismatch = run('wrong-role','codex',codex,'return','--expect-ticket',ticket)
        check(code==1 and mismatch['state']=='ROLE_MISMATCH' and relay.current(base)['state']=='OFFERED',
              'configured wrong role leaves the right receiver free to claim')
        code, matched = run('wrong-role','workbuddy',wb,'return','--expect-ticket',ticket)
        check(code==0 and matched['state']=='ADVANCED','correct receiver resumes the same unchanged offer')

        owner = workspace/'quality-owner'
        owner.mkdir()
        (owner/'original.bin').write_bytes(ORIGINAL)
        queue = ''.join(f'- [ ] {ident} Verify original input\n  - 验收判据：Check actual output {ident}\n'
                        '  - 依赖：无\n  - 证据：\n' for ident in QUALITY_ITEMS)
        (owner/'PENDING.md').write_text(queue,'utf-8')
        flow = {'task_id':'quality', 'mode':'full', 'required':list(QUALITY_ITEMS)}
        state.atomic_file(owner/'TASK_FLOW.json',state.canonical(flow))
        base = relay.location(archive,'demo','quality')
        plan = {'goal':DRAFT['goal'],'producer':'workbuddy','reviewer':'codex',
                'items':list(QUALITY_ITEMS),'artifacts':['result.txt']}
        relay.quality_action(base,archive,'prepare',owner,'codex','initial-review',None,plan)
        first = relay.publish(base,archive,'demo','quality',owner,'codex','initial-review','workbuddy',DRAFT)
        check(first['quality']['phase']=='building','quality task starts with the frozen producer role')
        with ExitStack() as resources:
            children = []
            for role, folder in (('workbuddy',wb),('codex',codex)):
                output = resources.enter_context(tempfile.TemporaryFile())
                listener = resources.enter_context(subprocess.Popen(
                    command('quality',role,folder,'quality','--idle-timeout','90',once=False), stdout=output, stderr=output))
                children.append((listener,output))
            # r20-stability: under CI load the 5-stage quality handoff can exceed the old 45s window;
            # wait up to 110s and record a phase trace so a timeout shows the real reason, never a silent fail.
            deadline = time.monotonic()+110
            _trace = []
            while time.monotonic()<deadline:
                final = relay.current(base)
                _trace.append((final.get('revision'), final.get('state'),
                               (final.get('quality') or {}).get('phase')))
                if final['state']=='AWAIT_USER_REVIEW' or any(item.poll() is not None for item,_ in children):
                    break
                time.sleep(.05)
            if final['state']!='AWAIT_USER_REVIEW':
                raise AssertionError('persistent receivers did not reach user review in 110s: '
                                     + json.dumps({'final': {k: final.get(k) for k in ('revision','state','owner','receiver')},
                                                   'quality_phase': (final.get('quality') or {}).get('phase'),
                                                   'trace_tail': _trace[-8:]}, ensure_ascii=False))
            require(final['state']=='AWAIT_USER_REVIEW' and final['revision']==5,
                    'two persistent receivers advance without copying until the user review point', base, children)
            records = []
            for path in sorted((base/'snapshots').glob('r*/checkpoint.json')):
                spec = state.read_json(path)
                issued = {**spec['issued'],'ticket':state.file_sha(path)}
                records.append(relay.check_snapshot(path.parent,issued))
            require([record['quality']['phase'] for record in records] ==
                    ['building','reviewing','repairing','reviewing','verified'],
                    'separate worker processes cover real self-check, review, automatic return, repair and final submission',
                    base, children)
            require(records[2]['quality']['blockers'][0]['id']=='E-02' and all(item.poll() is None for item,_ in children),
                    'one consolidated return and both listeners wait for the real owner', base, children)
            require(relay.feedback(base,archive,final['ticket'],{'event_id':'fixture-owner','decision':'approve',
                                                                 'message':'通过全任务'})['state']=='DONE',
                    'explicit final approval closes the machine-verified revision', base, children)
            for listener,output in children:
                try:
                    code = listener.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    require(False, 'persistent receiver exits after project closure', base, children)
                require(code == 0, 'persistent receiver exits after project closure', base, children)
                output.seek(0)
                raw = output.read()
                output.seek(0)
                require(json.loads(raw)=={'state':'STOPPED','dispatched':2},
                        'each role automatically executed two rounds', base, children)

        bad_base = relay.location(archive,'demo','bad-role')
        bad_base.mkdir(parents=True)
        spec = relay.check_snapshot(base/first['snapshot'],first)
        issue = {**spec['issued'],'receiver':'codex','task':'bad-role'}
        contradictory = relay.save_revision(bad_base,archive,base/first['snapshot']/'files',spec,issue,[])
        code, failure = run('bad-role','codex',codex,'quality','--expect-ticket',contradictory['ticket'])
        check(code==1 and failure['state']=='ROLE_MISMATCH' and relay.current(bad_base)['state']=='OFFERED',
              'contradictory frozen role never acquires claim rights or starts a worker')

        base, head = offer('resume')
        ticket = head['ticket']
        code, receipt = run('resume', 'workbuddy', wb, 'fail')
        active = relay.current(base)
        continuation = Path(active['continuation_workspace'])
        check(code == 1 and receipt['state'] == 'PROCESS_FAILED' and receipt['exit_code'] == 17,
              'launch success and process failure have separate receipts')
        check(continuation.joinpath('effects.log').read_bytes() == b'fail\n', 'existing work remains in continuation')
        check(relay_receiver.delivery_status(base, active)['mode'] == 'receiver_unavailable', 'failure visible in workbench')
        code, still = run('resume', 'workbuddy', wb, 'return')
        check(code == 1 and still['state'] == 'NEEDS_FOLLOWUP' and continuation.joinpath('effects.log').read_bytes() == b'fail\n',
              'restarting listener does not run same ticket again')
        code, recovery = run('resume', 'workbuddy', wb, 'return', '--retry-ticket', ticket)
        check(code == 0 and recovery['attempt'] == 2 and recovery['session'] == receipt['session'],
              'explicit same-ticket recovery preserves claim and attempt number')
        check(continuation.joinpath('effects.log').read_bytes() == b'fail\nreturn\n', 'retry finishes from earlier local work')
        history = Path(receipt['logs']['stdout']).parent
        check(state.read_json(history/f'{ticket}-1.receipt.json')['exit_code'] == 17
              and state.read_json(history/f'{ticket}-2.receipt.json')['state'] == 'ADVANCED',
              'each process attempt keeps its outcome after recovery')

        base, head = offer('held')
        relay.hold_offer(base,'codex','sender-held',head['ticket'],'release review')
        settings = (archive,'demo','held','workbuddy',wb,'stdin-json',[executable,'--version'])
        rx = relay_receiver.Receiver(*settings)
        check(not rx.eligible(relay.current(base)), 'held offers stay unavailable')
        check(relay_receiver.delivery_status(base)['mode'] == 'manual', 'held offer does not advertise readiness')
        check(rejected(relay_receiver.Receiver, *settings[:-1], ['relative.exe']), 'archive cannot supply the executable')

        base, head = offer('tampered')
        snap = Path(head['archive_snapshot'])/'files/original.bin'
        snap.write_bytes(b'tampered')
        code, receipt = run('tampered', 'workbuddy', wb, 'return')
        check(code == 1 and receipt['state'] == 'FAILED' and relay.current(base)['state'] == 'OFFERED',
              'tampered snapshots never reach worker execution')

        base, head = offer('inflight')
        with tempfile.TemporaryFile() as launch_log:
            with subprocess.Popen(command('inflight','workbuddy',wb,'hang','--run-timeout','12'),
                                  stdout=launch_log, stderr=launch_log) as running:
                deadline=time.monotonic()+15
                view = {}
                while time.monotonic()<deadline:
                    view = relay_receiver.delivery_status(base)
                    if view.get('state') == 'running':
                        break
                    time.sleep(.05)
                check(view.get('mode')=='receiver_ready' and view.get('state')=='running', 'live heartbeat recognizes active receiver')
                code, denied = run('inflight', 'workbuddy', wb, 'return')
                check(code==1 and denied['state']=='REJECT', 'second independent receiver loses the task and role lock')
                check(running.wait(timeout=25)==1, 'bounded receiver timeout exits')
                launch_log.seek(0)
                receipt=json.load(launch_log)
                check(receipt['state']=='TIMEOUT','timeout has a structured recovery receipt')
                check(relay.current(base)['state']=='ACTIVE','timeout preserves continuation claim')

        base, head = offer('voided')
        lifecycle = workbench_lifecycle.view(relay.current(base),[])
        with state.short_lock(base):
            workbench_lifecycle.change(base, relay.current(base), {'action':'void','event_id':'user1','etag':lifecycle['etag']})
        code, receipt = run('voided','workbuddy',wb,'return')
        check(code==0 and receipt['state']=='STOPPED' and relay.current(base)['state']=='OFFERED', 'voided tasks cannot auto-claim')

        check(relay_receiver.discovered_session(io.BytesIO(b'{"type":"thread.started","thread_id":"host-id"}\n'),'codex')=='host-id',
              'Codex public JSON thread events identify the launched host session')
        check(relay_receiver.discovered_session(io.BytesIO(b'{"type":"system","subtype":"init","session_id":"host-id"}\n'),
                                                'workbuddy')=='host-id','WorkBuddy public stream events identify the launched host session')
        native_codex = relay_receiver.runner_arguments('codex',[executable],archive/'projects/demo/handoffs/success')
        native_wb = relay_receiver.runner_arguments('workbuddy',[executable],archive)
        check('--dangerously-bypass-approvals-and-sandbox' not in native_codex and native_codex[-1]=='-',
              'Codex adapter builds bounded native stdin invocation')
        check('-p' in native_wb and '--dangerously-skip-permissions' not in native_wb, 'WorkBuddy adapter retains host permissions')
    print(f'[PASS] local automatic relay receiver {count}/{count}')
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test', action='store_true')
    parser.add_argument('--fixture-child', choices=('return','fail','hang','quality'))
    args = parser.parse_args()
    sys.exit(child(args.fixture_child) if args.fixture_child else self_test())
