"""Local task dashboard backed by existing handoff and project evidence."""
import argparse
import json
import os
import subprocess
import secrets
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.client import HTTPConnection, HTTPException
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import relay
from relay_receiver import delivery_status
from workbench_runtime import observe
from dispatch_guard import concurrency_view, identifier, local
from install import archive_root
from protocol_lib import agents as agent_registry, collaboration, quality, state, workbench_lifecycle, workbench_progress

ANCHOR = '.protocol-state/workbench.json'
PHASES = {'working', 'checkpoint', 'blocked', 'idle'}
AGENTS = agent_registry.labels()
BODY_LIMIT = 32 * 1024
SERVICE = 'engineering-research-protocol/workbench'


def activity(base, work, agent, session, phase, record, event_id=None):
    if phase not in PHASES:
        raise ValueError('活动状态无效')
    if not work.is_dir():
        raise ValueError('工作区须已存在')
    project, task = base.parents[1].name, base.name
    spec = {key:relay.text(record.get(key),key) for key in ('goal','stage','next')}
    plan = collaboration.normalize(record.get('workflow'))
    if plan:
        spec['workflow'] = plan
    for group, fields in relay.DETAILS.items():
        rows = record.get(group, [])
        if not isinstance(rows,list):
            raise ValueError('记录须给数组 '+group)
        spec[group] = [{key:relay.text(row.get(key),key) for key in fields} for row in rows]
    issues = record.get('issues',[])
    if not isinstance(issues,list):
        raise ValueError('问题须给数组')
    spec['issues'] = [relay.text(issue,'问题') for issue in issues]
    rows, scope, valid = workbench_progress.queue(work)
    spec.update(queue=rows, scope_basis=scope, scope_valid=valid)
    branches=collaboration.branch_activity(work,task)
    if branches:
        spec['branch_activity']=branches
    forecast = workbench_progress.estimate(record.get('estimate'))
    if forecast is not None:
        spec['estimate'] = {**forecast,'queue_signature':workbench_progress.signature(rows)}
    event_id = event_id or secrets.token_hex(16)
    file_id = state.sha(state.canonical([agent,session,event_id]))
    event = {**spec,'kind':'activity','project':project,'task':task,'agent':agent,'session':session,
             'phase':phase,'workspace':str(work),'window':record.get('window') or None,'event_id':event_id}
    for key in ('window','role','model'):
        if record.get(key):
            event[key] = relay.text(record[key],key)
    with state.short_lock(base):
        workbench_lifecycle.require_open(base)
        head = relay.current(base)
        path = base/'activity'/(file_id+'.json')
        if head:
            event['binding_ticket'] = head['ticket']
        if plan:
            frozen = (state.read_json(base/local(base,head['snapshot']+'/checkpoint.json')) if head
                      else min(collaboration.activity_plans(base),key=lambda item:item['at'],default={}))
            if frozen and frozen['goal'] != spec['goal']:
                raise ValueError('请继续使用该任务已登记的最终目标')
            bound = collaboration.recorded_plan(base,agent,session,event.get('binding_ticket'))
            initial = frozen.get('workflow',{})
            earlier = bound['workflow'] if bound else {}
            if earlier.get('round',{}).get('review') == 'user' and plan.get('round') != earlier['round']:
                raise ValueError('本轮已登记用户验收，请保留本轮目标、判据和验收方')
            old_criteria = collaboration.preserve_final(earlier,initial)
            event['workflow'] = {**plan,'final_criteria':collaboration.preserve_final(plan,{'final_criteria':old_criteria})}
        if path.is_file():
            prior = state.read_json(path)
            if {k:v for k,v in prior.items() if k!='at'} != event:
                raise ValueError('同一进展事件已经登记不同内容，请另存更新')
            event = prior
        else:
            event['at'] = state.stamp()
            state.atomic_file(path,state.canonical(event))
        state.atomic_file(work/ANCHOR,state.canonical({'base':str(base),'agent':agent,'session':session}))
    return event


def bind(work, base, agent, session, ticket, spec, kind, previous_plan=None):
    """A claimed or resumed session gets its own visible record under the relay lock."""
    event_id = state.sha(state.canonical([kind,agent,session,ticket]))
    path = base/'activity'/(event_id+'.json')
    if not path.is_file():
        rows, scope, valid = workbench_progress.queue(work)
        event = {'kind':'activity','at':state.stamp(),'agent':agent,'session':session,'event_id':event_id,
                 'goal':spec['goal'],'stage':('领取 · ' if kind=='claim' else '续接 · ')+spec['stage'],
                 'next':spec['next'],'workspace':str(work),'phase':'working',
                 'queue':rows,'scope_basis':scope,'scope_valid':valid,'binding_ticket':ticket}
        if previous_plan:
            event['workflow'] = previous_plan['workflow']
            event['next'] = previous_plan['next']
        state.atomic_file(path,state.canonical(event))
    state.atomic_file(work/ANCHOR,state.canonical({'base':str(base),'agent':agent,'session':session}))


def signal(work, session, task, host, name, event_id):
    """Record an actual hook observation for a known session, without capturing its input."""
    marker = work/ANCHOR
    if not marker.is_file():
        return
    try:
        data = state.read_json(marker)
        base = Path(data['base'])
        if data['session']!=session or base.name!=task or base.parent.name!='handoffs':
            return
        agent = identifier(data['agent'])
        value = {'agent':agent,'session':session,'at':state.stamp(),'host':host,'event':name,'event_id':event_id}
        dest = base/'signals'/(state.sha(state.canonical([agent,session]))+'.json')
        state.atomic_file(dest,state.canonical(value))
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        # Dashboard telemetry cannot block any actual business work or the host Stop gate.
        return


def revisions(base, head):
    by_ticket = {}
    for file in (base/'snapshots').glob('r*/checkpoint.json'):
        path = base/local(base,file.relative_to(base).as_posix())
        ticket = state.file_sha(path)
        if not path.parent.name.endswith('-'+ticket[:16]):
            continue
        spec = state.read_json(path)
        item = spec['issued']
        if item['task']==base.name and item['project']==base.parents[1].name:
            by_ticket[ticket] = (spec,path.parent)
    result = []
    ticket = head['ticket'] if head else None
    while ticket:
        if ticket not in by_ticket:
            raise ValueError('共同归档的修订链缺少快照 '+ticket)
        spec, folder = by_ticket.pop(ticket)
        item = spec['issued']
        result.append({**spec,'kind':'revision','at':item['at'],'agent':item['owner'],
                       'session':item['session'],'receiver':item['receiver'],'archive':str(folder),'ticket':ticket,
                       'parent_ticket':item['parent_ticket']})
        ticket = item['parent_ticket']
    ordered = list(reversed(result))
    previous = {}
    previous_rev = None
    for revision in ordered:
        files = revision['files']
        removed = set(revision.get('removed_files',[]))
        changes = []
        for name in sorted(set(files)|set(previous)):
            before, after = previous.get(name), files.get(name)
            if before==after:
                continue
            action = ('新增' if before is None else '修改' if after is not None else
                      '已删除' if name in removed else '本修订未采集')
            changes.append({'path':name,'action':action,'before_sha256':before and before['sha256'],
                            'after_sha256':after and after['sha256'],'from_revision':previous_rev,
                            'to_revision':revision['revision']})
        revision['file_delta'] = changes
        previous, previous_rev = files, revision['revision']
    return ordered


def live_work(head):
    workspace = Path(head['continuation_workspace']).resolve()
    root = Path(head['workspace']).resolve()
    if not workspace.is_relative_to(root):
        raise ValueError('当前工作副本路径不符合接力绑定')
    marker = state.read_json(workspace/local(workspace,'RELAY.origin.json'))
    if marker != {key:head[key] for key in ('project','task','ticket')}:
        raise ValueError('当前工作副本身份与接力修订不同')
    return workspace


def _marks(base, kind):
    records = []
    for file in sorted((base/kind).glob('*.json')):
        try:
            records.append(state.read_json(base/local(base,file.relative_to(base).as_posix())))
        except (OSError,ValueError,KeyError,TypeError):
            continue
    return records


def relay_scope(base, participant, frames):
    """Link a continuation copy to its registered host root using its relay origin."""
    value = participant.get('workspace')
    if not value:
        return
    workspace = Path(value)
    if '.erp-handoffs' not in workspace.parts:
        return
    try:
        origin = state.read_json(workspace / local(workspace.resolve(), 'RELAY.origin.json'))
        if origin['project'] != base.parents[1].name or origin['task'] != base.name:
            return
        frame = next((item for item in frames if item['ticket'] == origin['ticket']), None)
        if frame is None:
            return
        suffix = Path('.erp-handoffs', origin['project'], origin['task'], 'work', Path(frame['archive']).name)
        if Path(*workspace.parts[-len(suffix.parts):]) == suffix:
            participant['host_scope'] = str(workspace.parents[len(suffix.parts)-1])
    except (OSError, ValueError, TypeError, KeyError):
        return



def role_routing_view(brief, head, marks=None):
    """r24: complete dynamic-role view for the workbench: current agent/role, contract roles,
    selection fields, and CURRENT model/capability evidence. Historical assigned models are kept
    separate; an unverified current model is '未知' (never a stale producer value)."""
    routing = (brief or {}).get('role_routing') if isinstance(brief, dict) else None
    r = routing if isinstance(routing, dict) else {}
    pending = bool(r.get('profile') == 'NEEDS_USER_CLARIFICATION')
    assignment = None
    model = '未知'
    capability_evidence = None
    historical = {}
    current_agent = (head or {}).get('owner') or (head or {}).get('receiver')
    current_role = None
    if brief:
        try:
            a = quality.fit(brief)
            roles = {d: (a.get('roles', {}).get(d) or {}) for d in ('producer', 'reviewer')}
            obs = (roles.get('producer', {}).get('observed') or {})
            obs_r = (roles.get('reviewer', {}).get('observed') or {})
            assignment = {
                'producer': {'agent': roles.get('producer', {}).get('agent'), 'model': obs.get('model'),
                             'level': obs.get('level'), 'evidence': (obs.get('evidence') or {}).get('reference')},
                'reviewer': {'agent': roles.get('reviewer', {}).get('agent'), 'model': obs_r.get('model'),
                             'level': obs_r.get('level'), 'evidence': (obs_r.get('evidence') or {}).get('reference')},
            }
            historical = {'producer': obs.get('model'), 'reviewer': obs_r.get('model')}
        except (ValueError, TypeError, KeyError, AttributeError):
            assignment = None
    plan = (brief or {}).get('plan') if isinstance(brief, dict) else {}
    plan = plan if isinstance(plan, dict) else {}
    if current_agent:
        if current_agent == plan.get('producer'):
            current_role = 'producer'
        elif current_agent == plan.get('reviewer'):
            current_role = 'reviewer'
        elif current_agent == plan.get('coordinator'):
            current_role = 'coordinator'
    # current session model comes ONLY from an activity receipt bound to the current actor/session/ticket
    cur_model = None
    if marks and head and head.get('state') in ('ACTIVE', 'OFFER_HELD'):
        for mark in sorted(marks or [], key=lambda m: m.get('at', '')):
            if (mark.get('agent'), mark.get('session')) != (head.get('owner'), head.get('session')):
                continue
            if head.get('ticket') and mark.get('binding_ticket') not in (None, head.get('ticket')):
                continue
            if mark.get('model') not in (None, '', '未知', 'unknown'):
                cur_model = mark.get('model')
    if cur_model:
        model = cur_model
    if assignment:
        for duty in ('producer', 'reviewer'):
            row = assignment.get(duty) or {}
            if row.get('agent') == current_agent:
                capability_evidence = row.get('evidence')
                if cur_model and row.get('model') == cur_model:
                    model = cur_model
    owner = r.get('owner') or plan.get('owner') or 'user'
    return {
        'profile': r.get('profile'),
        'producer': r.get('producer') or plan.get('producer'),
        'reviewer': r.get('reviewer') or plan.get('reviewer'),
        'coordinator': r.get('coordinator'),
        'specialists': r.get('specialists') or [],
        'receiver': r.get('receiver'),
        'owner': owner,
        'selection_mode': r.get('selection_mode'),
        'selection_reason': r.get('selection_reason'),
        'role_evidence': r.get('role_evidence') or [],
        'clarification_ids': r.get('clarification_ids') or [],
        'pending': pending,
        'assignment': assignment,
        'model': model,
        'current_model': model,
        'model_source': ('current-session-activity' if cur_model else 'UNVERIFIED'),
        'historical_models': historical,
        'capability_evidence': capability_evidence,
        'current': {'agent': current_agent, 'role': current_role,
                    'receiver': (head or {}).get('receiver'),
                    'state': (head or {}).get('state'),
                    'session': (head or {}).get('session'),
                    'ticket': (head or {}).get('ticket')},
    }

def read_task(base):
    head = relay.current(base)
    events = workbench_lifecycle.history(base)
    lifecycle = workbench_lifecycle.view(head,events)
    frames = revisions(base,head)
    marks = _marks(base,'activity')
    brief = quality.load(base)
    # r22: pending NEEDS_USER_CLARIFICATION (no QUALITY contract yet) -> 显示等待用户答复
    # The pending file lives in the work copy; locate it via the workbench ANCHOR marker if present.
    pending_candidates = [base / quality.ROLE_ROUTING_PENDING]
    anchor_path = base / ANCHOR
    if anchor_path.is_file():
        try:
            anchor = state.read_json(anchor_path)
            if isinstance(anchor.get('workspace'), str):
                pending_candidates.insert(0, Path(anchor['workspace']) / quality.ROLE_ROUTING_PENDING)
            elif isinstance(anchor.get('work'), str):
                pending_candidates.insert(0, Path(anchor['work']) / quality.ROLE_ROUTING_PENDING)
        except (OSError, ValueError):
            pass
    pending_payload = None
    for pending_file in pending_candidates:
        if pending_file.is_file():
            try:
                pending_payload = state.read_json(pending_file)
                break
            except (OSError, ValueError):
                continue
    if pending_payload is not None:
        if pending_payload and quality.role_routing.needs_clarification(pending_payload.get('routing')):
            r = pending_payload['routing']
            answers_got = (pending_payload.get('answers') or {})
            remaining_ids = [i for i in (r.get('clarification_ids') or []) if i not in answers_got]
            return {'project': base.parents[1].name, 'task': base.name, 'archive': str(base),
                    'goal': (brief['plan']['goal'] if brief else r.get('selection_reason')),
                    'workflow': {'need': 'needed', 'reason': '等待用户澄清后再冻结角色与合同'},
                    'quality': {'phase': 'intake', 'progress_label': '等待用户答复', 'next': '收齐澄清答复后再冻结 producer/reviewer/receiver/owner',
                                'question_count': len(r.get('clarification_ids') or []), 'questions': r.get('clarification_ids') or [],
                                'coverage': {'total': 0, 'checked': 0}, 'blockers': [], 'user_action': 'answer'},
                    'delivery': None, 'state': 'WAITING_CLARIFICATION', 'original_state': 'WAITING_CLARIFICATION',
                    'stage': '等待用户答复（NEEDS_USER_CLARIFICATION）', 'next': '收齐澄清答复后再冻结角色与合同',
                    'lifecycle': lifecycle, 'revision': head['revision'] if head else None,
                    'ticket': head['ticket'] if head else None, 'owner': None, 'owner_session': None,
                    'receiver': None, 'wait_role': 'user', 'updated': pending_payload.get('at'),
                    'participants': [], 'timeline': [], 'progress': {'result': None, 'verified': 0, 'total': 0},
                    'queue': [], 'open': [], 'issues': ['等待用户澄清：' + '、'.join(r.get('clarification_ids') or [])],
                    'candidate': None, 'candidate_files': {}, 'latest_delivery': None, 'returned': None,
                    'prompt': None, 'handoff': None, 'projections': [],
                    'review_view': {'label': '尚未开始', 'phase': 'intake'}, 'final_view': None,
                    'task_state': '等待用户答复', 'task_complete': False,
                    'who': '等待用户答复', 'user_action': '回答澄清问题',
                    'role_routing': role_routing_view({'role_routing': r}, head),
                    'role_pending': {'clarification_ids': r.get('clarification_ids') or [],
                                     'remaining': remaining_ids,
                                     'answers_received': sorted(answers_got.keys()),
                                     'selection_reason': r.get('selection_reason') or '',
                                     'contract_exists': bool(brief)},
                    'wait_state': 'NEEDS_USER_CLARIFICATION'}
    if brief and not head and not marks:
        plan = brief['plan']
        waiting = quality.unanswered(brief)
        marks = [{'kind':'planning','at':brief['started_at'],'agent':brief['coordinator'],'session':brief['session'],
                  'workspace':brief['workspace'],'goal':plan['goal'],'stage':'集中澄清' if waiting else '交付准备',
                  'next':'答复后继续原任务' if waiting else '按交付计划实施',
                  'workflow':{'need':'needed','reason':'生产与独立审核分别负责','final_criteria':list(plan['items'].values())}}]
    signals = _marks(base,'signals')
    votes = collaboration.review_records(head)
    for frame in frames:
        frame['round_status'] = collaboration.round_state(frame,votes)
    vote_entries = [{'kind':'feedback','at':vote['recorded_at'],'event_id':vote['event_id'],
                     'stage':'本轮用户验收' if vote.get('review_scope') == 'round' else '全任务用户验收',
                     'message':vote['message'],'ticket':vote['ticket']} for vote in votes]
    pauses = [{'kind':'hold','at':frame['release_review']['at'],'stage':'发行复核暂停领取',
               'message':frame['release_review']['reason'],'agent':frame['agent'],'session':frame['session']}
              for frame in frames if frame.get('release_review')]
    timeline = sorted([*frames,*marks,*pauses],key=lambda item:item['at'],reverse=True)
    if not timeline:
        return None
    latest = timeline[0]
    timeline.extend(vote_entries)
    if head and head.get('state')=='OFFER_HELD':
        timeline.insert(0,{'kind':'hold','at':head['hold_at'],'stage':'发行复核暂停领取',
                           'message':head['hold_reason'],'agent':head['owner'],'session':head['session']})
    participants = {}
    for event in sorted([*frames,*marks],key=lambda item:item['at']):
        agent, session = event['agent'], event['session']
        value = participants.setdefault((agent,session),{'agent':agent,'session':session,'first_at':event['at']})
        for key in ('window','role','model','phase','binding_ticket'):
            if event.get(key):
                value[key] = event[key]
        value.update(at=event['at'],stage=event['stage'],workspace=event['workspace'])
    current_frame = frames[-1] if frames else None
    active = bool(head and head['state']=='ACTIVE')
    held = bool(head and head['state']=='OFFER_HELD')
    if active:
        holder = participants.setdefault((head['owner'],head['session']),{'agent':head['owner'],'session':head['session']})
        holder.update(workspace=head['continuation_workspace'],binding_ticket=head['ticket'])
        claimed = head.get('resumed_at') or head.get('claimed_at')
        if not holder.get('at') or (claimed and holder['at']<claimed):
            holder.update(at=claimed,stage=current_frame['stage'])
    for participant in participants.values():
        relay_scope(base,participant,frames)
    for item in signals:
        target = participants.get((item['agent'],item['session']))
        if target:
            target['signal'] = item
    active_agent = head['owner'] if active or held else latest.get('agent') if not head else None
    active_session = head['session'] if active or held else latest.get('session') if not head else None
    current_mark = next((item for item in timeline if item['kind']=='activity' and item['agent']==active_agent
                         and item['session']==active_session and (not head or item.get('binding_ticket') == head['ticket'])),None)
    plan_mark = current_mark
    if current_mark and not current_mark.get('workflow'):
        plan_mark = next((item for item in timeline if item['kind']=='activity' and item.get('workflow')
                          and item['agent']==active_agent and item['session']==active_session
                          and item.get('binding_ticket') == current_mark.get('binding_ticket')),current_mark)
    summary = current_mark or current_frame or latest
    stage = summary['stage']
    next_action = summary['next']
    issues = list(summary.get('issues',[]))
    branch_work = None
    if active:
        try:
            working=live_work(head)
            rows, scope, valid = workbench_progress.queue(working)
            branch_work = working
        except (OSError,ValueError,TypeError,KeyError) as exc:
            rows, scope, valid = workbench_progress.queue(Path(current_frame['archive'])/'files',current_frame['files'])
            scope = '当前可写队列未核实，使用上次归档 · '+scope
            issues.append(str(exc))
    elif current_frame:
        branch_work = Path(current_frame['archive'])/'files'
        rows, scope, valid = workbench_progress.queue(branch_work,current_frame['files'])
        if held:
            if current_mark and current_mark.get('binding_ticket')==head['ticket'] and current_mark['at']>=head['hold_at']:
                rows, scope, valid = current_mark['queue'],current_mark['scope_basis'],current_mark['scope_valid']
            else:
                stage, next_action = '待复核后重新发布', head['hold_reason']
            issues.insert(0,head['hold_reason'])
    elif current_mark:
        rows = current_mark.get('queue',[])
        scope, valid = current_mark.get('scope_basis','最近登记的待办（缺核验）'),current_mark.get('scope_valid',False)
    else:
        rows, scope, valid = [],'尚无已登记待办',False
    forecast = current_mark if current_mark and current_mark.get('estimate') else next(
        (item for item in timeline if item['kind']=='activity' and item.get('estimate')
         and (item.get('binding_ticket') in (head['ticket'],head.get('parent_ticket')) if head else True)),None)
    ready = [row for row in rows if not row['verified'] and not row.get('blocked_reason')]
    if active and ready and ready[0].get('next'):
        next_action = ready[0]['next']
    candidate = current_frame if head and head['state'] in ('AWAIT_USER_REVIEW','DONE') else None
    if head and head['state']=='DONE':
        stage, next_action = '用户已验收', '已归档验收修订'
    if head and head['state']=='AWAIT_USER_REVIEW':
        next_action = ('等待你验收本轮成果，通过后接续' if head.get('review_scope') == 'round'
                       else '等待所有者确认当前候选工件')
    for event in events:
        action = '作废任务' if event['action']=='void' else '恢复任务'
        timeline.append({'kind':'lifecycle','at':event['at'],'stage':action,'event_id':event['event_id'],
                         'message':event['note'],'ticket':event['ticket']})
    timeline.sort(key=lambda item:item['at'],reverse=True)
    updated = max([timeline[0]['at'],*(item['at'] for item in signals),
                   *(item['at'] for item in participants.values() if item.get('at'))])
    current_state = head['state'] if head else 'IN_PROGRESS'
    original_state = current_state
    if lifecycle['voided']:
        current_state = 'VOIDED'
        stage = '任务已作废'
        next_action = '如需继续，请在已作废列表恢复任务。'
    branches = summary.get('branch_activity')
    if branch_work:
        try:
            branches = collaboration.branch_activity(branch_work,base.name)
        except (OSError,TypeError,ValueError,KeyError):
            issues.append('并发记录待核。')
    delivery_quality = quality.view(brief,current_frame.get('quality') if current_frame else None,head['ticket'] if head else None,current_state,base,head)
    views = workbench_progress.progress_view(rows, scope, valid, forecast, current_state,
                                             delivery_quality.get('phase') if delivery_quality else None,
                                             head['ticket'] if head else None, None,
                                             head.get('user_feedback') if head else None,
                                             open_blocker_ids=(delivery_quality or {}).get('open_blocker_ids'),
                                             host_hooks=(delivery_quality or {}).get('host_hooks'))
    progress = views['progress']
    review_view = views['review']
    final_view = views['final']
    task_state = views.get('task_state')
    task_complete = views.get('task_complete', False)
    delivery = delivery_status(base,head) if head else None
    workflow = collaboration.view(head,frames,plan_mark or (latest if brief and not head else None),rows,current_state,participants.values(),branches)
    handoff = relay.handoff_view(base, head) if head else None
    handoff_block = relay.handoff_block(base, head['ticket']) if head and current_state == 'OFFERED' else None
    # Projection of a return onto the unclaimed revision: what to redo and which items are affected.
    projections = []
    for frame in frames[-3:]:
        note = frame.get('returned_review') or {}
        if note.get('decision') == 'return' and note.get('reopen'):
            projections.append({'revision': frame.get('revision'), 'reopen': note['reopen'],
                                'message': note.get('message')})
    if not head or current_state not in ('OFFERED',):
        projections = []
    elif current_frame.get('returned_review'):
        projections = [{'revision': current_frame.get('revision'),
                        'reopen': current_frame['returned_review'].get('reopen', []),
                        'message': current_frame['returned_review'].get('message', '')}]
    roles = (workflow or {}).get('roles') or []
    if current_state == 'OFFERED' and head:
        who = f'待 {AGENTS.get(head["receiver"], head["receiver"])} 领取'
    elif current_state == 'ACTIVE' and head:
        who = f'{AGENTS.get(head["owner"], head["owner"])} 处理中'
    elif current_state == 'AWAIT_USER_REVIEW':
        who = '等待用户终验'
    elif current_state == 'DONE':
        who = '已验收'
    else:
        who = next((AGENTS.get(owner, owner) for owner in roles), None)
    user_action = None
    if current_state == 'AWAIT_USER_REVIEW':
        user_action = '通过或退回终验'
    elif delivery_quality and delivery_quality.get('phase') == 'intake':
        user_action = '答复澄清问题'
    elif current_state == 'OFFERED':
        user_action = '转发接力指令' if (delivery or {}).get('mode') != 'receiver_ready' else '无需操作'
    elif current_state == 'ACTIVE':
        user_action = '无需操作'
    if brief:
        workflow['final_criteria'] = list(brief['plan']['items'].values())
    if not current_frame:
        initial = next((item for item in reversed(timeline) if item.get('workflow')),None)
        final_goal = (initial or latest)['goal']
    else:
        final_goal = current_frame['goal']
    role_view = role_routing_view(brief, head, marks)
    conc_source = branch_work or (Path(current_frame['archive'])/'files' if current_frame else None)
    if conc_source and Path(conc_source).is_dir():
        concurrency = concurrency_view(conc_source)
    else:
        concurrency = {'available': False, 'decision': None, 'waves': [], 'model': None,
                       'next': '尚无并发记录：复杂任务先在项目运行 dispatch_guard.py --decide'}
    role_view['current'] = {'agent': active_agent, 'role': role_view['current'].get('role'),
                            'receiver': head['receiver'] if head else None,
                            'state': current_state, 'who': who}
    return {'project':base.parents[1].name,'task':base.name,'archive':str(base),
            'goal':brief['plan']['goal'] if brief else final_goal,'workflow':workflow,'quality':delivery_quality,'delivery':delivery,
            'role_routing': role_view, 'current_agent': active_agent,
            'concurrency': concurrency,
            'current_role': ('reviewer' if brief and brief.get('plan',{}).get('reviewer') == active_agent and brief.get('plan',{}).get('producer') != active_agent
                             else 'producer' if brief and brief.get('plan',{}).get('producer') == active_agent else None),
            'role_pending': None, 'wait_state': None,
            'state':current_state,'original_state':original_state,'stage':stage,'next':next_action,
            'lifecycle':lifecycle,
            'revision':head['revision'] if head else None,'ticket':head['ticket'] if head else None,
            'owner':active_agent,'owner_session':active_session,'receiver':head['receiver'] if head else None,
            'wait_role':'user' if current_state=='AWAIT_USER_REVIEW' else None,
            'updated':updated,'participants':list(participants.values()),'timeline':timeline,'progress':progress,
            'queue':rows,'open':summary.get('open',[]),'issues':issues,
            'candidate':candidate['archive'] if candidate else None,'candidate_files':candidate['files'] if candidate else {},
            'latest_delivery':{'revision':current_frame['revision'],'path':current_frame['archive'],'ticket':current_frame['ticket']} if current_frame else None,
            'returned':current_frame.get('returned_review') if current_frame else None,
            'prompt':handoff_block,
            'handoff':handoff, 'projections':projections,
            'review_view':review_view, 'final_view':final_view, 'task_state':task_state, 'task_complete':task_complete,
            'who':who, 'user_action':user_action}


def init_archive(archive, project):
    """Create an operator-approved archive root and first project; never overwrites files."""
    project = identifier(project)
    archive = relay.local_root(Path(archive))
    if archive.exists() and not archive.is_dir():
        raise ValueError('共同归档根被同名文件占用：' + str(archive))
    project_dir = archive / 'projects' / project
    targets = (archive, archive / 'projects', project_dir, project_dir / 'handoffs', project_dir / 'tasks')
    for path in targets:
        if path.exists() and not path.is_dir():
            raise ValueError('目标被同名文件占用：' + str(path))
    created = []
    for path in targets:
        if not path.exists():
            path.mkdir(parents=True)
            created.append(path.relative_to(archive).as_posix() if path != archive else '.')
    return {'schema': 1, 'archive_root': str(archive), 'project': project,
            'handoffs': str(project_dir / 'handoffs'), 'tasks': str(project_dir / 'tasks'),
            'created': created, 'initialized': True}


def dashboard(archive):
    tasks, unreadable = [], []
    for base in sorted((archive/'projects').glob('*/handoffs/*')):
        if not base.is_dir():
            continue
        try:
            resolved = relay.location(archive,base.parents[1].name,base.name)
            if resolved != base:
                continue
            task = read_task(base)
            if task:
                tasks.append(task)
        except (OSError, ValueError, AttributeError, TypeError, KeyError) as exc:
            unreadable.append({'task':base.name,'reason':str(exc)})
    for task in tasks:
        observations = observe(task['participants'])
        running = []
        owner = task['owner'],task['owner_session']
        for item in task['participants']:
            identity = item['agent'],item['session']
            view = observations.get(identity)
            if view is None:
                continue
            item['runtime'] = view
            current_role = (identity==owner or (task['state']=='ACTIVE' and item.get('phase')=='working'
                                                 and item.get('binding_ticket')==task['ticket']) or
                            task['state']=='IN_PROGRESS' and item.get('phase')=='working')
            if view['status']=='running' and current_role and task['state']!='VOIDED':
                running.append({**view,'agent':item['agent'],'session':item['session'],
                                'title':view.get('title') or item.get('window'),'primary':identity==owner})
        task['active_windows'] = running
    space = None
    for cand in (archive / 'SPACE_REPORT.json', archive / 'reports' / 'SPACE_REPORT.json'):
        if cand.is_file():
            try:
                space = state.read_json(cand)
            except (OSError, ValueError):
                space = None
            if space:
                space['_source'] = str(cand)
            break
    return {'tasks':sorted(tasks,key=lambda task:task['updated'],reverse=True),
            'agents':AGENTS,'at':state.stamp(),'unreadable':unreadable,
            'space_report': space}


def version():
    return (Path(__file__).resolve().parents[1]/'VERSION').read_text('utf-8').splitlines()[0]


def change_task(base, request):
    if not base.is_dir():
        raise ValueError('未找到已登记的任务')
    with state.short_lock(base):
        head = relay.current(base)
        if head is None and not quality.load(base) and not any((base/'activity').glob('*.json')):
            raise ValueError('未找到已登记的任务')
        return workbench_lifecycle.change(base,head,request)


def handler(archive, port, token):
    host = f'127.0.0.1:{port}'
    origin = 'http://' + host
    assets = Path(__file__).resolve().parents[1]/'templates'
    health = {'service':SERVICE,'version':version(),'archive':str(archive),'pid':os.getpid()}
    routes = {'/':('workbench.html','text/html'),'/workbench.css':('workbench.css','text/css'),
              '/workbench.js':('workbench.js','application/javascript')}

    class DashboardRequest(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def send_data(self, code, data, kind='application/json', cookie=False):
            self.send_response(code)
            self.send_header('Content-Type',kind+'; charset=utf-8')
            self.send_header('Cache-Control','no-store')
            self.send_header('Content-Security-Policy',"default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('Content-Length',str(len(data)))
            if cookie:
                self.send_header('Set-Cookie','erp_session='+token+'; HttpOnly; SameSite=Strict; Path=/')
            self.end_headers()
            self.wfile.write(data)

        def fail(self, status, reason):
            self.send_data(status,state.canonical({'error':reason}))

        def authorized(self):
            return self.headers.get('Host')==host and (self.headers.get('Sec-Fetch-Site') in (None,'same-origin','none'))

        def do_GET(self):
            if not self.authorized():
                self.fail(403,'此任务工作台只接受本机访问')
                return
            path = urllib.parse.urlsplit(self.path).path
            if path in routes:
                filename, kind = routes[path]
                self.send_data(200,(assets/filename).read_bytes(),kind,cookie=path=='/')
            elif path=='/api/health':
                self.send_data(200,state.canonical(health))
            elif path=='/api/tasks':
                self.send_data(200,state.canonical(dashboard(archive)))
            else:
                self.fail(404,'无此页面')

        def do_POST(self):
            self.connection.settimeout(5)
            try:
                size = int(self.headers.get('Content-Length','0'))
                body = self.rfile.read(size) if 0<size<=BODY_LIMIT else b''
                cookie = SimpleCookie(self.headers.get('Cookie','')).get('erp_session')
            except (ValueError, OSError, CookieError):
                self.fail(400,'反馈格式无效')
                return
            actions = {'/api/feedback':'feedback','/api/task-lifecycle':'task-lifecycle'}
            action = actions.get(self.path)
            if action is None:
                self.fail(404,'无此操作')
                return
            if (not self.authorized() or self.headers.get('Origin')!=origin
                    or cookie is None or cookie.value!=token
                    or self.headers.get('X-ERP-User-Action')!=action):
                self.fail(403,'请从当前本机工作台操作')
                return
            try:
                if not body:
                    raise ValueError('请求为空或超过 32 KB')
                data = json.loads(body,object_pairs_hook=state.unique_pairs)
                base = relay.location(archive,data['project'],data['task'])
                if action == 'task-lifecycle':
                    self.send_data(200,state.canonical(change_task(base,data)))
                    return
                decision = data['decision']
                if decision not in ('approve','return'):
                    raise ValueError('请选择通过或退回')
                note = data.get('note','')
                if not isinstance(note,str):
                    raise ValueError('反馈说明须为文字')
                message = '通过' if decision=='approve' else '不通过'
                if note.strip():
                    if decision=='approve':
                        raise ValueError('请通过任务会话附加批准说明')
                    message += '：'+note
                request = {'event_id':'workbench-'+relay.text(data['event_id'],'用户操作 ID'),
                           'decision':decision,'message':message}
                value = relay.feedback(base,archive,data['ticket'],request)
                self.send_data(200,state.canonical(value))
            except (OSError,ValueError,TypeError,AttributeError,KeyError) as exc:
                self.fail(409,str(exc))
    return DashboardRequest


def serve(archive, port, launch=True):
    token = secrets.token_urlsafe(24)
    with ThreadingHTTPServer(('127.0.0.1',port),BaseHTTPRequestHandler) as server:
        port = server.server_port
        server.RequestHandlerClass = handler(archive,port,token)
        url = f'http://127.0.0.1:{port}/'
        print(url,flush=True)
        if launch:
            threading.Thread(target=webbrowser.open,args=(url,),daemon=True).start()
        server.serve_forever()


def probe(archive, port):
    connection = HTTPConnection('127.0.0.1',port,timeout=0.6)
    try:
        try:
            connection.connect()
        except (ConnectionRefusedError,TimeoutError):
            # Some Windows environments time out instead of refusing when the port has no listener.
            return False
        connection.request('GET','/api/health')
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f'端口 {port} 已有服务，请先关闭旧工作台或换用端口。')
        actual = json.loads(response.read(4096))
        if (actual.get('service')!=SERVICE or actual.get('version')!=version()
                or Path(actual.get('archive',''))!=archive):
            raise ValueError(f'端口 {port} 已有不同版本或不同归档的工作台。')
        return True
    except (HTTPException,TimeoutError,AttributeError,json.JSONDecodeError) as exc:
        raise ValueError(f'端口 {port} 的工作台无法核验，请检查本机服务。') from exc
    finally:
        connection.close()


def open_workbench(archive, port, launch=True):
    if not 1 <= port <= 65535:
        raise ValueError('端口须在 1 到 65535 之间。')
    if not probe(archive,port):
        args = [sys.executable,'-B','-X','utf8',str(Path(__file__).resolve()),'--archive-root',str(archive),
                'serve','--port',str(port),'--no-browser']
        options = ({'creationflags':subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
                   if os.name=='nt' else {'start_new_session':True})
        service = subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL,**options)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if probe(archive,port):
                break
            time.sleep(0.15)
        else:
            if service.poll() is None:
                service.terminate()
            raise ValueError('工作台未能启动。请核对本机归档和端口。')
    url = f'http://127.0.0.1:{port}/'
    if launch and not webbrowser.open(url):
        raise ValueError('工作台已启动，请在浏览器打开 '+url)
    return url


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive-root')
    parser.add_argument('--self-test',action='store_true')
    actions = parser.add_subparsers(dest='action')
    init = actions.add_parser('init', help='初始化本机共同归档根目录与首个项目（只建目录，不生成任务）')
    init.add_argument('--project', required=True, help='项目 ID：小写字母、数字、下划线或连字符')
    server = actions.add_parser('serve')
    server.add_argument('--port',type=int,default=8769)
    server.add_argument('--no-browser',action='store_true')
    starter = actions.add_parser('open')
    starter.add_argument('--port',type=int,default=8769)
    starter.add_argument('--no-browser',action='store_true')
    actions.add_parser('status')
    mark = actions.add_parser('record')
    for option in ('project','task','agent','session','workspace','request'):
        mark.add_argument('--'+option,required=True)
    mark.add_argument('--phase',choices=sorted(PHASES),default='working')
    mark.add_argument('--event-id')
    args = parser.parse_args(argv)
    if args.self_test:
        from test_workbench import self_test
        return self_test()
    try:
        archive = relay.local_root(archive_root(args.archive_root)[0])
        if args.action == 'init':
            print(state.canonical(init_archive(archive, args.project)).decode('utf-8'))
            return 0
        if not (archive / 'projects').is_dir():
            raise ValueError('共同归档尚未初始化：先运行 workbench.py --archive-root "' + str(archive) +
                             '" init --project <项目名>')
        if args.action=='serve':
            serve(archive,args.port,not args.no_browser)
            return 0
        if args.action=='open':
            url = open_workbench(archive,args.port,not args.no_browser)
            if sys.stdout is not None:
                print(url)
            return 0
        if args.action=='status':
            value = dashboard(archive)
        elif args.action=='record':
            base = relay.location(archive,args.project,args.task)
            work = relay.local_root(Path(args.workspace))
            if work.is_relative_to(archive) or archive.is_relative_to(work):
                raise ValueError('工作区和共同归档须分别指定')
            value = activity(base,work,identifier(args.agent),relay.text(args.session,'会话 ID'),args.phase,
                             state.read_json(args.request),args.event_id)
        else:
            parser.error('需要 record、status、open 或 serve')
        print(state.canonical(value).decode('utf-8'))
        return 0
    except (OSError,ValueError,TypeError,AttributeError,KeyError) as exc:
        if args.action=='open' and os.name=='nt' and sys.stdout is None:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None,str(exc),'研发协作工作台',0x10)
        else:
            print(state.canonical({'error':str(exc)}).decode('utf-8'))
        return 1
    except KeyboardInterrupt:
        return 0


if __name__=='__main__':
    sys.exit(main())
