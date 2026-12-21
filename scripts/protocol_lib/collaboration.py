"""Keep final task conditions, individual round conditions and reviews distinct."""
from . import state, workbench_progress


def words(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('协作计划缺' + label)
    return value.strip()


def entries(value, label):
    if not isinstance(value, list):
        raise ValueError(label + '须为数组')
    result = [words(item, label) for item in value]
    if len(result) != len(set(result)):
        raise ValueError(label + '含重复项')
    return result


def normalize(value):
    """An omitted plan remains readable for older workspaces."""
    if value is None:
        return None
    if not isinstance(value, dict) or value.get('need') not in ('needed', 'solo', 'unknown'):
        raise ValueError('协作需求须为 needed、solo 或 unknown')
    result = {'need': value['need'], 'reason': words(value.get('reason'), '协作判断依据'),
              'final_criteria': entries(value.get('final_criteria', []), '全任务完成条件')}
    stage = value.get('round')
    if stage is None:
        return result
    if not isinstance(stage, dict) or stage.get('review') not in ('agent', 'user'):
        raise ValueError('本轮验收方须为 agent 或 user')
    criteria = entries(stage.get('criteria'), '本轮完成条件')
    items = entries(stage.get('items'), '本轮待办 ID')
    if not criteria or len(criteria) != len(items):
        raise ValueError('本轮每项完成条件须与一条待办 ID 对应')
    result['round'] = {'label': words(stage.get('label'), '本轮名称'), 'goal': words(stage.get('goal'), '本轮目标'),
                       'criteria': criteria, 'items': items, 'review': stage['review']}
    return result


def activity_plans(base):
    for path in (base/'activity').glob('*.json'):
        if path.is_symlink():
            continue
        try:
            event = state.read_json(path)
        except (OSError,ValueError):
            continue
        if event.get('workflow'):
            yield event


def recorded_plan(base, agent, session, ticket):
    """Use the publishing session's latest plan bound to this round."""
    records = (event for event in activity_plans(base)
               if (event['agent'],event['session'],event.get('binding_ticket')) == (agent,session,ticket))
    return max(records,key=lambda event:event['at'],default=None)


def preserve_final(current, baseline):
    """Carry forward the original criteria. Additional checklist requirements may extend them."""
    previous = baseline.get('final_criteria',[])
    criteria = current.get('final_criteria') or previous
    if not set(previous).issubset(criteria):
        raise ValueError('须保留已登记的全任务完成条件。新增用户要求请继续登记在本任务。')
    return list(dict.fromkeys([*previous,*criteria]))


def measured(stage, rows):
    known = {row['id']: row for row in rows}
    items = stage['items']
    missing = [ident for ident in items if ident not in known]
    verified = [ident for ident in items if ident in known and known[ident]['verified']]
    return {'total': len(items), 'verified': len(verified), 'missing': missing}


def check_round(root, stage, *, required, previous):
    rows, _, valid = workbench_progress.queue(root)
    evidence = measured(stage, rows)
    if not valid or evidence['missing']:
        raise ValueError('本轮待办未正确登记 ' + '、'.join(evidence['missing']))
    if required and evidence['verified'] != evidence['total']:
        raise ValueError('本轮待办和实体证据全部核验后可送用户')
    if required and previous:
        from . import checklist
        for row in rows:
            ident = row['id']
            if ident in stage['items'] and ident in previous and checklist.evidence(root,row['evidence']) == previous[ident]:
                raise ValueError('退回项须用本次新复验证据关闭 ' + ident)
    return evidence


def is_complete(result):
    return bool(result and result['total'] and result['verified'] == result['total'])


def review_records(head):
    """Read current and historical votes without relying on text in a chat reply."""
    if not head:
        return []
    votes = [event['receipt'] for event in head.get('review_events',[]) if 'receipt' in event]
    latest = head.get('user_feedback')
    if latest and all(vote['event_id'] != latest['event_id'] for vote in votes):
        votes.append(latest)
    return votes


def round_state(frame, votes):
    stage = frame.get('workflow',{}).get('round')
    if frame.get('returned_review'):
        return 'returned'
    if frame['issued']['state'] == 'AWAIT_USER_REVIEW':
        vote = next((vote for vote in votes if vote['ticket'] == frame['ticket']), None)
        if vote:
            return 'complete' if vote['decision'] == 'approve' else 'returned'
        return 'awaiting_user'
    if stage and is_complete(frame.get('round_result')):
        return 'complete'
    return 'transferred'


def branch_activity(work, task_id):
    """A registered sub-agent result is evidence of collaboration on this task."""
    from dispatch_guard import load
    waves = [wave for wave in load(work)['waves'].values() if wave.get('task_id') == task_id]
    if any(wave.get('reports') for wave in waves):
        return 'reported'
    if any(not wave.get('review') for wave in waves):
        return 'reserved'
    return None


def view(head, frames, mark, rows, status, participants, branches):
    frame = frames[-1] if frames else None
    recorded = mark.get('workflow',{}) if mark else {}
    inherited = frame.get('workflow',{}) if frame else {}
    need = recorded.get('need') or inherited.get('need') or 'unknown'
    reason = recorded.get('reason') or inherited.get('reason') or ''
    planned_handoff = any(revision['receiver'] and revision['receiver'] != revision['agent'] for revision in frames)
    shared = len({item['agent'] for item in participants}) > 1 or branches == 'reported'
    if need == 'unknown' and (shared or planned_handoff or branches == 'reserved'):
        need, reason = 'needed', '已有分工记录或交接安排。'
    if status == 'VOIDED':
        collaboration, final = 'paused', 'voided'
    elif status == 'DONE':
        collaboration, final = ('completed' if shared else 'solo' if need == 'solo' else 'unknown'), 'done'
    else:
        if status in ('OFFERED', 'OFFER_HELD') or (need == 'needed' and not shared):
            collaboration = 'awaiting'
        elif shared:
            collaboration = 'collaborating'
        else:
            collaboration = 'solo' if need == 'solo' else 'unknown'
        final = 'working'
    review_scope = None
    if status == 'AWAIT_USER_REVIEW':
        review_scope = head.get('review_scope') or 'final'
        if review_scope == 'final':
            final = 'awaiting_user'
    active = status in ('ACTIVE', 'IN_PROGRESS')
    stage = recorded.get('round') if active else inherited.get('round')
    checked = None
    if active:
        stage_status = 'working' if stage else 'returned' if frame and frame.get('returned_review') else 'unknown'
        if not stage and stage_status == 'returned':
            stage = inherited.get('round')
        if stage:
            checked = measured(stage,rows)
    elif frame and status != 'OFFER_HELD':
        stage_status = round_state(frame,review_records(head))
        checked = frame.get('round_result')
    else:
        stage_status = 'unknown'
    if not stage:
        stage = {'label': '本轮' if active else '最近一轮', 'goal': '', 'items': [], 'criteria': [],
                 'review': 'user' if review_scope or status == 'DONE' else 'agent' if status == 'OFFERED' else 'unknown'}
    criteria = recorded.get('final_criteria') or inherited.get('final_criteria')
    if not criteria:
        criteria = list(dict.fromkeys(row['criterion'] for row in rows if row.get('criterion')))
    return {'need':need,'reason':reason,'state':collaboration,'final_criteria':criteria,'final_state':final,
            'round':{**stage,'state':stage_status,'result':checked},'review_scope':review_scope}
