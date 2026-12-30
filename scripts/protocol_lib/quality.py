"""Freeze a delivery brief and bind independent review to verified production files."""
import hashlib
import os
import re
import sqlite3
from pathlib import Path

from dispatch_guard import identifier, key, local
from . import checklist, finding_gate, repair_gate, role_fit, role_routing, state, submit_gates, workbench_progress

FILE = 'QUALITY.json'
ROLE_ROUTING_PENDING = '.protocol-state/role-routing-pending.json'
ACK_REPLY = re.compile(r'^(?:收到|知道了?|好的?|好吧|行吧|可以吧|行|好|嗯+|哦+|谢谢|多谢|明白|了解|懂了|ok(?:ay)?|noted|got it|sure|thanks?|thx|可以)[。.!！,，、;；~～\s]*$', re.I)
NONANSWER_REPLY = re.compile(r'^(?:我|这个|这)?(?:也)?(?:不知道|不清楚|不确定|没想好|没想法|没意见|不懂|不晓得|随便|都行|都可以|看你|你定|你决定|你看着办|先做能做的|先做别的|先做其他|按你说的|按你的来|继续|先继续|先做|idk|dunno|whatever|up to you|no idea|anything|either)(?:吧|啊|呀|呢|哦|就行|就可以|算了)?[。.!！,，、;；~～\s]*$', re.I)
REFERRING_REPLY = re.compile(r'^(?:按|照|用|同)?(?:上回|上次|之前|前面|原来|老样子)(?:那个|那个就行|说的|选的|的)?[。.!！,，、;；~～\s]*$', re.I)
YESNO_REPLY = re.compile(r'^(?:是|是的|对|对的|要|需要|可以|行|好|好的|否|不是|不对|不要|不需要|不行|yes|no|y|n)[。.!！,，、;；~～\s]*$', re.I)
CHOICE_QUESTION = re.compile(r'(?:还是|哪一个|哪个|哪一份|哪份|哪个月|哪日|哪一种|哪种|多少|几月|几号|何时|什么时候|where|which|what|how much|how many|when|choose|prefer|\bor\b)', re.I)
PLACEHOLDER_SOURCE = {'ack-only', 'ack', 'unknown', 'test', 'none', 'n/a', 'na', '-', 'tbd', 'placeholder', 'todo'}
REFUSAL_ONLY = re.compile(r'^(?:不|不行|不可以|不同意|不接受|拒绝|不授权|不批准|不予授权|不给|不批|否|no|nope|deny|denied)(?:的|了|吧|啊)?[。.!！\s]*$', re.I)


ACK_TOKEN = re.compile(r'^(?:收到|知道|好|好吧|行吧|可以吧|行|嗯+|哦+|谢谢|多谢|明白|了解|懂|没问题|没问题了|ok(?:ay)?|noted|got it|sure|thanks?|thx|可以|对|是的|谢了|辛苦了|辛苦了您|thank you|roger|copy)(?:了|啊|呀|的|呢|哈|啦|嗷|哇|您|你)?$', re.I)
ACK_SEPARATOR = re.compile(r'[\s。.!！,，、;；~～/\\|·•…—\-]+')


def _ack_only(compact):
    """True when the whole reply is acknowledgment/pleasantry (any order, repeats, no separators)."""
    s = ACK_SEPARATOR.sub('', compact.strip())
    if not s or len(s) > 40:
        return False
    n = len(s)
    reachable = [False] * (n + 1)
    reachable[0] = True
    for i in range(n):
        if not reachable[i]:
            continue
        for j in range(i + 1, n + 1):
            if not reachable[j] and ACK_TOKEN.fullmatch(s[i:j]):
                reachable[j] = True
    return reachable[n]


def answer_problem(question, answer, source):
    """Return why a clarification reply is not usable, or None when it states an answer."""
    text_value = ' '.join(str(answer).split()).strip()
    compact = re.sub(r'[\s。.!！,，、;；~～]+$', '', text_value)
    source_value = ' '.join(str(source).split()).strip()
    if not source_value or source_value.casefold() in PLACEHOLDER_SOURCE:
        return '缺少可追溯答复来源（填写用户消息或原件位置）'
    if ACK_REPLY.fullmatch(compact) or _ack_only(compact):
        return '仅为确认/寒暄，没有回答问题'
    if NONANSWER_REPLY.fullmatch(compact):
        return '未给出选择、事实或明确的默认值委托；不知道不等于已确认'
    if REFUSAL_ONLY.fullmatch(compact):
        return '仅拒绝/否定而没有给出可用决定或值；该项仍保留待答'
    if REFERRING_REPLY.fullmatch(compact):
        return '指代未展开；请从唯一原件或历史消息解析出具体值并注明出处'
    if not re.search(r'[\w\u4e00-\u9fff]', compact):
        return '答复没有可核内容'
    if CHOICE_QUESTION.search(str(question)) and YESNO_REPLY.fullmatch(compact):
        return '该问题是选择/开放口径，不能只用泛化肯定词回答；请给具体选项或值'
    return None


def text(value, name):
    if not isinstance(value,str) or not value.strip():
        raise ValueError('缺少'+name)
    return value.strip()


def rows(value, name):
    if not isinstance(value,list) or any(not isinstance(row,dict) for row in value):
        raise ValueError(name+'须为记录数组')
    result = {text(row.get('id'),'事项 ID'):row for row in value}
    if len(result)!=len(value):
        raise ValueError(name+'的事项 ID 重复')
    return result


def distinct_text(value, name):
    if not isinstance(value,list):
        raise ValueError(name+'须为数组')
    values = [text(item,name) for item in value]
    if len(set(values))!=len(values):
        raise ValueError(name+'含重复项')
    return values


def load(base):
    path = state.native_path(base/local(base,FILE))
    if not path.is_file():
        return None
    value = state.read_json(path)
    if value.get('schema')!=1 or value.get('task')!=base.name:
        raise ValueError('交付计划与当前任务不一致')
    return value


def store(base, data):
    state.atomic_file(base/local(base,FILE),state.canonical(data)+b'\n')


def amendment_intake(work, task, session, added):
    verified = []
    for path in (work/'.protocol-state/intake').glob('*.json'):
        row = state.read_json(path)
        if row.get('task_id')!=task or row.get('session')!=session or not row.get('item_id'):
            continue
        items = {row['item_id'],*(entry['id'] for entry in row.get('checklist',[]))} & added
        if items and path.stem==row.get('key'):
            verified.append({'path':path.relative_to(work).as_posix(),'sha256':state.file_sha(path),'items':sorted(items)})
    return sorted(verified,key=lambda row:row['path'])


def verify_contract_revision(old_file, work, data):
    """Allow the authorized set of supplemental checks while retaining the frozen checks."""
    new_file = work/'CONTRACT.json'
    if not data or not data.get('amendments') or not new_file.is_file():
        raise ValueError('保留原合同，业务新增须关联同一任务的用户输入和合同修订')
    original, revised = state.read_json(old_file),state.read_json(new_file)
    fixed = [{k:v for k,v in value.items() if k not in ('required','revision')} for value in (original,revised)]
    old_checks, new_checks = (rows(value['required'],'合同判据') for value in (original,revised))
    if original['revision']==revised['revision'] or fixed[0]!=fixed[1] or any(new_checks.get(k)!=v for k,v in old_checks.items()):
        raise ValueError('合同修订须递进版本并保留原合同条件与已冻结检查')
    old_ids = {ident for row in old_checks.values() for ident in row.get('pending_ids',[row['id']])}
    extra_checks = [row for ident,row in new_checks.items() if ident not in old_checks]
    added = {ident for row in extra_checks for ident in distinct_text(row.get('pending_ids',[row['id']]),'合同待办')}
    consent = set()
    for amendment in data['amendments']:
        for event in amendment.get('intake',[]):
            path = state.runtime_file(work,event['path'])
            if not path.is_file() or state.file_sha(path)!=event['sha256']:
                continue
            consent.update(event['items'])
    if not added or added & old_ids or added - (consent & set(data['plan']['items'])):
        raise ValueError('合同新增检查须逐项映射本任务已登记的用户新派单')


def pending_routing_path(work):
    return Path(work) / ROLE_ROUTING_PENDING


def load_pending_routing(work):
    path = pending_routing_path(work)
    if path.is_file():
        try:
            return state.read_json(path)
        except (OSError, ValueError):
            return None
    return None


def store_pending_routing(work, routing, answers=None):
    payload = {'routing': role_routing.normalize(routing), 'answers': dict(answers or {}),
               'at': state.stamp()}
    state.atomic_file(pending_routing_path(work), state.canonical(payload) + b'\n')
    return payload


def clear_pending_routing(work):
    path = pending_routing_path(work)
    if path.is_file():
        path.unlink()
    return True


def record_route_answers(work, answers):
    """Accumulate real user answers for a pending NEEDS_USER_CLARIFICATION routing (r24).

    Each call may answer one or more ids; partial answers are persisted and a pending state lists
    the remaining ids. ACK/寒暄/refusal-only/irrelevant replies never close a question. Only when
    ALL clarification_ids have substantive answers does the routing resolve (roles may freeze).
    Returns {'state': 'ROLE_ROUTING_PARTIAL'|'ROLE_ROUTING_RESOLVED', 'answers', 'remaining', 'role_routing'}.
    """
    pending = load_pending_routing(work)
    if not pending or not role_routing.needs_clarification(pending.get('routing')):
        raise ValueError('当前没有等待用户澄清的动态角色判定')
    ids = [c for c in (pending['routing'].get('clarification_ids') or []) if isinstance(c, str) and c.strip()]
    if not isinstance(answers, dict) or not answers:
        raise ValueError('用户澄清答复须为 {待答ID: 答复原文}')
    merged = {**(pending.get('answers') or {})}
    rejected = []
    for k, v in answers.items():
        if k not in ids:
            rejected.append(f'{k}（不是当前登记的待答澄清 ID）')
            continue
        if not isinstance(v, str) or not v.strip():
            rejected.append(f'{k}（答复为空）')
            continue
        value = v.strip()
        problem = answer_problem('请给出明确选择或事实答复（不是泛化确认）', value, 'user-clarify-reply')
        if problem:
            rejected.append(f'{k}（{problem}）')
            continue
        merged[k] = value
    if rejected:
        raise ValueError('以下答复不能关闭待答澄清，原待答状态已保留：' + '；'.join(rejected))
    remaining = [i for i in ids if i not in merged]
    if remaining:
        store_pending_routing(work, pending['routing'], merged)
        return {'state': 'ROLE_ROUTING_PARTIAL', 'answers': merged, 'remaining': remaining,
                'clarification_ids': ids, 'role_routing': role_routing.normalize(pending['routing'])}
    resolved, missing = role_routing.resolve_with_answers(pending['routing'], merged)
    if missing:
        raise ValueError('仍有待答澄清项未收齐：' + '、'.join(missing))
    store_pending_routing(work, resolved, merged)
    return {'state': 'ROLE_ROUTING_RESOLVED', 'answers': merged, 'remaining': [],
            'clarification_ids': [], 'role_routing': resolved}


def clarify_role_routing(work, answers):
    """Strict wrapper: raises unless ALL clarification_ids are answered, then returns the resolved routing."""
    result = record_route_answers(work, answers)
    if result['state'] == 'ROLE_ROUTING_PARTIAL':
        raise ValueError('仍有待答澄清项未收齐：' + '、'.join(result['remaining']))
    return result['role_routing']


def routing_gate_text(work):
    pending = load_pending_routing(work)
    if pending and role_routing.needs_clarification(pending.get('routing')):
        return 'NEEDS_USER_CLARIFICATION：等待用户答复（' + '、'.join(pending['routing'].get('clarification_ids') or []) + '）'
    return None


def prepare(base, work, actor, session, request, published=False):
    pending = load_pending_routing(work)
    if pending and role_routing.needs_clarification(pending.get('routing')):
        # r24: an open clarification blocks contract creation/freezing no matter what the request says
        # (omitting role_routing or passing a pre-confirmed one cannot bypass the open questions).
        raise ValueError(role_routing.gate_problem(pending['routing']) +
                         '。待答状态保持：先用 relay.py clarify --request {"route_answers": {...}} 收齐全部澄清后再重新 prepare。')
    pending_resolved = bool(pending and not role_routing.needs_clarification(pending.get('routing')))
    routing = None
    if request.get('role_routing') is not None:
        routing = role_routing.normalize(request['role_routing'])
    elif pending_resolved:
        routing = role_routing.normalize(pending['routing'])
    elif 'role_routing' in request and request.get('role_routing') is None:
        routing = role_routing.decide(request)
    if routing is not None and role_routing.needs_clarification(routing):
        # clarification gate — do NOT create an executable production contract; keep waiting
        store_pending_routing(work, routing)
        raise ValueError(role_routing.gate_problem(routing) + '。已记录待澄清状态（未创建可执行合同、未写入 QUALITY.json）；'
                         '请用 relay.py clarify（或 quality.record_route_answers）收齐用户答复后重新 prepare。')
    if routing is None and pending and not role_routing.needs_clarification(pending.get('routing')):
        # answers were fully collected: the resolved routing now drives the frozen roles
        routing = role_routing.normalize(pending['routing'])
    if routing is not None and not role_routing.needs_clarification(routing):
        req_producer = request.get('producer')
        req_reviewer = request.get('reviewer')
        if req_producer and req_producer != routing.get('producer'):
            raise ValueError('role_routing.producer 与合同岗位冲突：请求 ' + str(req_producer) +
                             ' ≠ 角色判定 ' + str(routing.get('producer')) + '；合同冻结前须重新核实一致')
        if req_reviewer and req_reviewer != routing.get('reviewer'):
            raise ValueError('role_routing.reviewer 与合同岗位冲突：请求 ' + str(req_reviewer) +
                             ' ≠ 角色判定 ' + str(routing.get('reviewer')) + '；合同冻结前须重新核实一致')
        expected_receiver = role_routing.next_receiver(routing)
        if routing.get('receiver') and routing['receiver'] != expected_receiver:
            raise ValueError('role_routing.receiver 与接力角色冲突：' + str(routing.get('receiver')) +
                             ' ≠ ' + str(expected_receiver))
    if routing is not None and (not request.get('producer') or not request.get('reviewer')):
        request = {**request,
                   'producer': request.get('producer') or routing['producer'],
                   'reviewer': request.get('reviewer') or routing['reviewer']}
    producer, reviewer = (identifier(request.get(role)) for role in ('producer','reviewer'))
    if producer==reviewer:
        if routing is not None and routing.get('profile') == 'SINGLE_AGENT':
            raise ValueError('单端任务（SINGLE_AGENT）不走 prepare 双端质量合同；直接执行并自检')
        raise ValueError('产出与独立审核须由两个明确的角色负责')
    wanted = distinct_text(request.get('items'),'全任务验收项')
    names = [local(work,name) for name in distinct_text(request.get('artifacts'),'最终成品路径')]
    reserved = {'pending.md','task_flow.json','handoff.md','session_log.md','contract.json','verify.json','relay.origin.json'}
    if (not names or len(set(map(key,names))) != len(names)
            or any(key(name.split('/')[0]) in reserved or name.split('/')[0].startswith('.') for name in names)):
        raise ValueError('给出明确的业务成品路径，工作记录另存')
    queue, _, valid = workbench_progress.queue(work)
    frozen = {row['id']:row['criterion'] for row in queue}
    # wanted = 待办 ID 列表；frozen = {id: criterion}。必须比较 ID 集合（原实现误把 wanted 与判据文本比较），
    # 且每项判据非空。
    if not valid or not wanted or set(wanted)!=set(frozen) or any(not (frozen.get(ident) or '').strip() for ident in wanted):
        raise ValueError('先在原待办逐项登记全部验收判据，并列出全部业务待办 ID')
    questions = {}
    for ident,row in rows(request.get('questions',[]),'集中澄清').items():
        affected = distinct_text(row.get('items',[]),'待答影响的事项')
        if set(affected)-set(wanted):
            raise ValueError('待答问题须关联原待办 '+ident)
        questions[ident] = {'id':ident,'question':text(row.get('question'),'待澄清的问题'),
                            'why':text(row.get('why'),'需用户回答的原因'),'items':affected}
    plan = {'goal':text(request.get('goal'),'最终目标'),'producer':producer,'reviewer':reviewer,
            'owner': ((routing.get('owner') if routing is not None else None) or request.get('owner') or 'user'),
            'items':{ident:frozen[ident] for ident in wanted},'artifacts':names,'questions':questions,
            'assumptions':distinct_text(request.get('assumptions',[]),'可逆假设')}
    # Deliverable type + explicit non-goals: a plan/design document is finished when the document
    # covers it; implementation-level checks are a LATER phase and must not block it.
    deliverable = request.get('deliverable', 'implementation')
    if deliverable not in DELIVERABLES:
        raise ValueError('交付类型须为 plan（方案/计划书）或 implementation（可运行实现）')
    plan['deliverable'] = deliverable
    if request.get('strict_gates'):
        plan['strict_gates'] = True
    if deliverable == 'plan' and not isinstance(request.get('non_goals'), list):
        raise ValueError('方案类交付须登记 non_goals（本轮不做的实施项，它们不阻塞定稿）')
    if 'non_goals' in request:
        plan['non_goals'] = distinct_text(request.get('non_goals'), '本轮不做的实施项')
    budget = round_budget(request.get('round_budget'))
    if budget:
        plan['round_budget'] = budget
    previous = load(base)
    assignment = role_fit.normalize(request.get('assignment',{}),plan,lambda reference:evidence(work,reference))
    intake_tnorm = None
    if 'thinking' in request:
        if not isinstance(request.get('thinking'), dict):
            raise ValueError('prepare.thinking 若提供必须为 JSON 对象（dict），不能是字符串或其他类型；不需要时可省略 thinking 字段')
        itext = str(plan.get('goal') or '') + '；' + '；'.join(str(v) for v in (plan.get('items') or {}).values())
        intake_tnorm = submit_gates.validate_thinking('intake', itext, request['thinking'],
                                                     domain=plan.get('domain', 'engineering'),
                                                     deliverable=plan.get('deliverable', 'implementation'))
    if previous:
        original_assignment = fit(previous)
        if previous['plan']==plan:
            if 'assignment' in request and assignment!=original_assignment:
                raise ValueError('已登记的分工通过 assign 更新，保留当前判据')
            if intake_tnorm is not None and previous.get('intake_thinking') != intake_tnorm:
                updated_same = {**previous, 'intake_thinking': intake_tnorm}
                store(base, updated_same)
                return updated_same
            return previous
        original = previous['plan']
        # A one-off budget revision of an ALREADY frozen task (authorized by an explicit user
        # message) keeps goal / items / artifacts / roles and only changes round_budget. It must
        # carry change_source and is recorded in amendments for the audit trail.
        only_budget = (set(plan) - {'round_budget'}) == set(original) and all(
            plan.get(k) == original.get(k) for k in set(plan) - {'round_budget'}) and plan.get('round_budget') != original.get('round_budget')
        if only_budget:
            source = text(request.get('change_source'), '明确变更要求的用户消息或外部依赖证据')
            updated = {'schema':1,'task':base.name,'plan':plan,'answers':previous['answers'],
                       'started_at':previous['started_at'],'workspace':previous['workspace'],
                       'coordinator':previous['coordinator'],'session':previous['session'],
                       'assignment':previous['assignment']}
            updated['amendments'] = [*previous.get('amendments',[]),{'previous':original,'at':state.stamp(),
                                     'source':source,'intake':{},'kind':'budget_revision'}]
            if previous.get('assignment_history'):
                updated['assignment_history'] = previous['assignment_history']
            for extra in ('role_runs','review','self_check','role_routing','batch'):
                if extra in previous:
                    updated[extra] = previous[extra]
            if intake_tnorm is not None:
                updated['intake_thinking'] = intake_tnorm
            store(base,updated)
            return updated
        swapped = any(original[name]!=plan[name] for name in ('producer','reviewer'))
        goal_changed = original['goal'] != plan['goal']
        if goal_changed and not (isinstance(request.get('change_source'), str) and request['change_source'].strip()):
            raise ValueError('变更最终目标须带明确 change_source（用户新要求/授权原文）；否则沿用原任务目标')
        if published and swapped:
            raise ValueError('沿用原任务目标。已发布后在现有角色下调整实际模型配置。')
        if swapped and (not assignment['roles']['producer']['observed'] or not assignment['roles']['reviewer']['observed']):
            raise ValueError('调整未开工的角色时登记两端现有配置及能力证据')
        if not swapped and 'assignment' in request and assignment!=original_assignment:
            raise ValueError('业务范围修订与配置调整分别登记')
        updated = {'schema':1,'task':base.name,'plan':plan,'answers':{ident:answer for ident,answer in previous['answers'].items()
                   if original['questions'].get(ident)==questions.get(ident)},'started_at':previous['started_at'],
                   'workspace':previous['workspace'],'coordinator':previous['coordinator'],'session':previous['session'],
                   'assignment':assignment if swapped else original_assignment}
        added = set(plan['items'])-set(original['items'])
        events = amendment_intake(work,base.name,session,added)
        amendment_row = {'previous': original, 'at': state.stamp(),
                         'source': text(request.get('change_source'), '明确变更要求的用户消息或外部依赖证据'),
                         'intake': events}
        if goal_changed:
            amendment_row.update(kind='goal_revision', previous_goal=original['goal'], new_goal=plan['goal'])
        updated['amendments'] = [*previous.get('amendments', []), amendment_row]
        if previous.get('assignment_history'):
            updated['assignment_history'] = previous['assignment_history']
        for extra in ('role_runs','review','role_routing','batch'):
            if extra in previous:
                updated[extra] = previous[extra]
        if routing is not None:
            updated['role_routing'] = routing
        if intake_tnorm is not None:
            updated['intake_thinking'] = intake_tnorm
        store(base,updated)
        if routing is not None:
            clear_pending_routing(work)
        return updated
    data = {'schema':1,'task':base.name,'plan':plan,'answers':{},'started_at':state.stamp(),
            'workspace':str(work),'coordinator':actor,'session':session,'assignment':assignment}
    if routing is not None:
        data['role_routing'] = routing
    if intake_tnorm is not None:
        data['intake_thinking'] = intake_tnorm
    store(base,data)
    if routing is not None:
        clear_pending_routing(work)
    return data



def save_routing(base, routing):
    """Persist a routing decision (auto/user) without re-freezing the contract."""
    data = load(base)
    if not data:
        raise ValueError('尚未登记交付计划；先 prepare')
    data = {**data, 'role_routing': role_routing.normalize(routing)}
    store(base, data)
    return data


def routing_of(data):
    return data.get('role_routing') if isinstance(data, dict) else None


DEFAULT_MAX_REVIEW_ROUNDS = 2
MAX_BATCH_ROUNDS = 3
DELIVERABLES = ('plan', 'implementation')


def empty_batch():
    return {'batch_id': None, 'batch_round': 0, 'max_rounds': MAX_BATCH_ROUNDS, 'history': [],
            'closure': None, 'converging': False}


def normalize_batch(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get('batch_id'), str) or not raw['batch_id']:
        return None
    try:
        round_no = int(raw.get('batch_round', 0))
    except (TypeError, ValueError):
        round_no = 0
    history = [row for row in (raw.get('history') or []) if isinstance(row, dict)]
    return {'batch_id': raw['batch_id'], 'batch_round': round_no, 'max_rounds': MAX_BATCH_ROUNDS,
            'history': history, 'closure': raw.get('closure') if isinstance(raw.get('closure'), dict) else None,
            'converging': bool(raw.get('converging')) or round_no >= MAX_BATCH_ROUNDS,
            'first_blockers': raw.get('first_blockers')}


def make_batch(task, blocker_ids, round_no=0, *, history=None, kind='explicit'):
    ids = sorted({str(x) for x in (blocker_ids or []) if str(x).strip()})
    base = [task, ids]
    digest = state.sha(state.canonical(base))[:16]
    return {'batch_id': 'batch-' + digest, 'batch_round': int(round_no),
            'max_rounds': MAX_BATCH_ROUNDS, 'history': list(history or []),
            'closure': None, 'converging': int(round_no) >= MAX_BATCH_ROUNDS,
            'first_blockers': ids, 'kind': kind}


def resolve_batch(data, history=None):
    for source in (history, data):
        if isinstance(source, dict):
            found = normalize_batch(source.get('batch'))
            if found:
                return found
    return empty_batch()


def validate_closure_request(draft, plan, batch, signature):
    req = draft.get('closure') if isinstance(draft, dict) else None
    if not isinstance(req, dict):
        raise ValueError('同一批次阻断已达三轮（收敛状态 CONVERGING）：第 4 次普通 publish --to 被拒；'
                         '请提交结构化独立结案核验请求 closure（mode=independent_closure、batch_id、candidate_signature、frozen_items）')
    if req.get('mode') != 'independent_closure':
        raise ValueError('结案核验请求 closure.mode 须为 independent_closure')
    if req.get('batch_id') != batch.get('batch_id'):
        raise ValueError('结案核验绑定的 batch_id 与当前批次不符')
    if req.get('candidate_signature') != signature:
        raise ValueError('结案核验须绑定当前自检候选摘要 candidate_signature')
    frozen = req.get('frozen_items')
    if not isinstance(frozen, list) or sorted(frozen) != sorted(plan['items'].keys()):
        raise ValueError('结案核验须覆盖全部冻结判据 frozen_items')
    if req.get('reviewer') != plan.get('reviewer') or req.get('producer') != plan.get('producer'):
        raise ValueError('结案核验的审核端/生产端须与冻结合同一致')
    if plan.get('reviewer') == plan.get('producer'):
        raise ValueError('独立结案核验须由不同于生产端的独立审核角色完成')
    return {'mode': 'independent_closure', 'batch_id': batch['batch_id'],
            'candidate_signature': signature, 'frozen_items': sorted(frozen),
            'reviewer': plan['reviewer'], 'producer': plan['producer']}


def round_budget(raw):
    """Normalize the agreed review-round budget; default 2 (1 full review + 1 consolidated re-review).
    Reaching the budget stops automatic re-submission (no third human relay); the producer keeps
    diagnosing/reparing in its own work copy. It never stops an authorized task nor opens user
    wait unless a real user decision/authorization is the blocker."""
    if raw is None or raw == {}:
        return {'max_review_rounds': DEFAULT_MAX_REVIEW_ROUNDS,
                'note': '默认：1 轮独立审核 + 1 轮综合复审；达到后停止自动送审，生产端在原工作副本继续诊断修复，不请求用户重复复制'}
    if not isinstance(raw, dict) or type(raw.get('max_review_rounds')) is not int or raw['max_review_rounds'] < 1:
        raise ValueError('round_budget 须为 {max_review_rounds: 正整数, note: 可选说明}')
    note = raw.get('note')
    return {'max_review_rounds': raw['max_review_rounds'],
            'note': note if isinstance(note, str) and note.strip() else '用户约定的评审轮次上限'}


def unanswered(data):
    return [question for ident,question in data['plan']['questions'].items() if ident not in data['answers']]


def clarify(base, data, request):
    answer_rows = rows(request.get('answers'),'用户答复')
    if not answer_rows or set(answer_rows)-set(data['plan']['questions']):
        raise ValueError('答复须关联本轮预先登记的问题')
    answers = {}
    rejected = []
    for ident,row in answer_rows.items():
        value = text(row.get('answer'),'已核的答复')
        source = text(row.get('source'),'当前用户消息或原件位置')
        problem = answer_problem(data['plan']['questions'][ident].get('question',''), value, source)
        if problem:
            rejected.append(f'{ident}（{problem}）')
            continue
        answers[ident]={'answer':value,'source':source}
    if rejected:
        raise ValueError('以下答复不能关闭待答问题，原待答状态已保留：' + '；'.join(sorted(rejected)))
    for ident in set(answers)&set(data['answers']):
        if answers[ident]!=data['answers'][ident]:
            raise ValueError('已收到的答复有变化，请先登记用户修订及适用范围 '+ident)
    data = {**data,'answers':{**data['answers'],**answers}}
    store(base,data)
    return data


def evidence(work, reference):
    path, _ = checklist.evidence_reference(reference)
    name = local(work,path.replace(chr(92),'/'))
    return {'reference':reference,'path':name,'sha256':checklist.evidence(work,reference),
            'file_sha256':state.file_sha(work/name)}



def fit(data):
    return data.get('assignment') or role_fit.normalize({},data['plan'],None)


def recorded_model(base, work, actor, session, ticket):
    # An activity signal describes a session. It does not establish a task-specific capability level.
    marks = []
    for path in (base/'activity').glob('*.json'):
        row = state.read_json(path)
        if ((row.get('agent'),row.get('session'),row.get('binding_ticket'),row.get('workspace')) ==
                (actor,session,ticket,str(work)) and row.get('model') not in (None,'','未知','unknown')):
            marks.append(row)
    return max(marks,key=lambda row:row['at'])['model'] if marks else None


def require_current(base, data, work, actor, session, ticket, duty):
    assignment = fit(data)
    role_fit.require(assignment,duty)
    expected = assignment['roles'][duty]
    actual = data.get('role_runs',{}).get(duty,{})
    if any((expected['observed'],expected['needs'],expected['minimum'] is not None)):
        if ((actual.get('agent'),actual.get('session'),actual.get('ticket'))!=(actor,session,ticket)
                or actual.get('profile')!=expected['observed']):
            raise ValueError('当前领取会话缺少实际模型配置证据。用本轮配置与工具记录执行 assign 或随核验提交 configuration。')
        profile = expected['observed']
        pending = [need for need in expected['needs'] if profile['capabilities'].get(need) is not True]
        if pending or expected['minimum'] is not None and profile['level'] is None:
            raise ValueError('本职责的必需能力尚未核实 '+ '、'.join(pending or ['任务能力级别']))
        if (duty=='reviewer' and assignment['review_mode']=='judgment' and profile['level'] is None
                and assignment['roles']['producer']['observed'].get('level') is not None):
            raise ValueError('本轮存在可比的生产端能力证据，请核实当前审核端的同口径能力')
        proof = profile['evidence']
        if evidence(work,proof['reference'])!=proof:
            raise ValueError('本次模型配置证据已变化，请补当前原件并复验')
    model = recorded_model(base,work,actor,session,ticket)
    if model and expected['observed'] and model != expected['observed']['model']:
        raise ValueError('当前会话模型「'+model+'」与该职责已登记配置不一致，请更新当前配置后继续')


def assign(base, data, work, actor, session, ticket, request, past):
    previous = fit(data)
    updated = role_fit.update(previous,request.get('roles'),lambda reference:evidence(work,reference))
    reason = text(request.get('source'),'分工变更的当前依据及授权')
    if past.get('quality',{}).get('phase')=='reviewing' and 'producer' in request['roles']:
        raise ValueError('审核阶段保留原生产会话及成品的配置记录')
    runs = dict(data.get('role_runs',{}))
    for duty in request['roles']:
        selected = updated['roles'][duty]
        if selected['agent']!=actor:
            continue
        profile = selected['observed']
        run = {'agent':actor,'session':session,'ticket':ticket,'profile':profile}
        old = runs.get(duty,{})
        if old and (old['session'],old['ticket'])!=(session,ticket) and old['profile']['evidence']['sha256']==profile['evidence']['sha256']:
            raise ValueError('当前会话的分工证据须来自本次实际运行 '+duty)
        # Persist confirmed mismatches as well so that other entrypoints and the workbench see them.
        runs[duty] = run
    if updated!=previous or runs!=data.get('role_runs',{}):
        record = {'at':state.stamp(),'agent':actor,'session':session,'source':reason,'previous':previous}
        data = {**data,'assignment':updated,'role_runs':runs,'assignment_history':[*data.get('assignment_history',[]),record]}
        store(base,data)
    return data


def file_records(work, names):
    found = {}
    for candidate in names:
        name = local(work,candidate)
        path = state.native_path(work/name)
        if not path.is_file() or not path.stat().st_size:
            raise ValueError('缺少可核验的最终成品 '+name)
        found[name] = state.file_sha(path)
    return found


def current_result(work, plan):
    queue, _, valid = workbench_progress.queue(work)
    by_id = {row['id']:row for row in queue}
    if not valid or set(by_id)!=set(plan['items']):
        raise ValueError('验收待办范围有变，请从用户要求核对并登记适用判据')
    proofs = {}
    for ident, criterion in plan['items'].items():
        row = by_id.get(ident)
        if not row or criterion!=row.get('criterion') or not row['verified']:
            raise ValueError('任务尚未通过原冻结判据 '+ident)
        proofs[ident] = evidence(work,row['evidence'])
    return {'artifacts':file_records(work,plan['artifacts']),'proofs':proofs}


def final_artifacts(work, plan, included):
    """Include every file under the existing business delivery folder in the candidate."""
    found = set(plan['artifacts'])
    folder = state.native_path(work/'交付物')
    root = state.native_path(work)
    if folder.is_dir():
        found.update(path.relative_to(root).as_posix() for path in folder.rglob('*') if path.is_file())
    if included:
        found.update(name for name in included if name.startswith('交付物/'))
    return file_records(work,sorted(found))


def binding(work, plan, check_rows):
    result = current_result(work,plan)
    result['artifacts'] = final_artifacts(work,plan,())
    result['checks'] = {ident:evidence(work,row['evidence']['reference']) for ident,row in check_rows.items()}
    return result


MANIFEST_SKIP_DIRS = {'.git', '__pycache__', '.pytest_cache', '.scratch'}
MANIFEST_SKIP_FILES = {'.current.lock'}


def workspace_manifest(work):
    """Per-file SHA-256 map of every regular file in the producer workspace at self-check time.

    The binding above only covers plan artifacts, criterion proofs and check evidence. A
    submission also carries evidence/report/source files from the workspace, so a self-audit
    could otherwise be bypassed by editing a shipped non-artifact file after self-check.
    ``publish`` verifies every file it is about to ship against this map: any changed or
    newly added shipped file invalidates the self-audit and blocks submission until the
    producer reruns ``self-check`` over the whole frozen criteria set.
    """
    root = state.native_path(Path(work))
    mapping = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        kept = []
        for name in sorted(dirnames):
            full = os.path.join(dirpath, name)
            if name in MANIFEST_SKIP_DIRS or os.path.islink(full):
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            if name in MANIFEST_SKIP_FILES or name.endswith('.pyc'):
                continue
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue
            rel = os.path.relpath(full, root).replace(chr(92), '/')
            mapping[rel] = state.file_sha(Path(full))
    digest = state.sha(state.canonical(sorted(mapping.items())))
    return {'sha256': digest, 'files': len(mapping), 'map': mapping}


def signature(value):
    return state.sha(state.canonical([value['artifacts'],{ident:row['sha256'] for ident,row in value['proofs'].items()},
                                      {ident:row['sha256'] for ident,row in value['checks'].items()}]))


def business_signature(value):
    """Digest of business deliverables only (final artifacts bytes). Logs and closing evidence changes do NOT count."""
    return state.sha(state.canonical(value.get('artifacts') or {}))


def proof_signature(value):
    """Deliverables plus criterion evidence files; used for cycle bookkeeping, not 'business progress'."""
    return state.sha(state.canonical([value.get('artifacts') or {}, {ident:row['sha256'] for ident,row in (value.get('proofs') or {}).items()}]))


KINDS = ('defect', 'evidence')
ACCEPT_TERMS = {'defect': ('fail', '失败', '未通过', '不符合', '错误', '阻断'), 'evidence': ('unverifiable', '缺证', '证据不足', '无法核验')}
_WHITESPACE = re.compile(r'\s+')
_NORM_PUNCT = re.compile(r'[\s，,。.;；:：!?！？"\'“”‘’()（）\[\]{}/\\]+')


def _bigrams(text):
    s = _NORM_PUNCT.sub('', str(text).casefold())
    return {s[i:i+2] for i in range(len(s)-1)} if len(s) > 2 else ({s} if s else set())


def _same_issue(entry, row):
    """Whether a reviewer finding repeats a known blocker: same affected object/entry and failed criterion."""
    if not isinstance(row, dict):
        return False
    for key, other in (('object', 'object'), ('entry', 'entry'), ('expected', 'expected')):
        a, b = entry.get(key), row.get(key)
        if isinstance(a, str) and isinstance(b, str) and a.strip() and b.strip():
            na, nb = ' '.join(a.split()).casefold(), ' '.join(b.split()).casefold()
            if na == nb or (_bigrams(a) and _bigrams(b) and len(_bigrams(a) & _bigrams(b)) >= max(1, min(len(_bigrams(a)), len(_bigrams(b))) // 2)):
                return True
    for key in ('ids',):
        a = set(entry.get(key) or []) & set(row.get(key) or [])
        if a and len(a) >= max(1, min(len(entry.get(key) or []), len(row.get(key) or []))):
            return True
    obs_a, obs_b = entry.get('observation'), row.get('observation')
    exp_a, exp_b = entry.get('expected'), row.get('expected')
    if isinstance(obs_a, str) and isinstance(obs_b, str):
        for a, b in ((obs_a, obs_b), (exp_a, exp_b)):
            if not isinstance(a, str) or not isinstance(b, str):
                continue
            na, nb = _NORM_PUNCT.sub('', a.casefold()), _NORM_PUNCT.sub('', b.casefold())
            if len(na) >= 4 and len(nb) >= 4 and (na == nb or na in nb or nb in na):
                return True
            ga, gb = _bigrams(a), _bigrams(b)
            if ga and gb and len(ga & gb) / len(ga | gb) >= 0.45:
                return True
    return False


def _normalized_bytes(work, rel):
    """Canonical content digest of a deliverable for progress comparison: text files get
    whitespace normalised (trailing spaces, CRLF vs LF, BOM) and trailing newlines collapsed, so
    cosmetic edits (尾空格/换行/重打包/改名) cannot masquerade as business progress. Binary files
    are hashed as-is. Returns None when the file cannot be read."""
    path = state.native_path(Path(work) / rel)
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    return _normalized_digest(raw)


def _normalized_digest(raw):
    if b'\x00' in raw[:4096]:
        return hashlib.sha256(raw).hexdigest()
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return hashlib.sha256(raw).hexdigest()
    norm = text.replace('\r\n', '\n').replace('\r', '\n')
    norm = '\n'.join(line.rstrip() for line in norm.split('\n')).strip('\n')
    return hashlib.sha256(norm.encode('utf-8')).hexdigest()


def _artifact_content_changed(work, previous_artifacts, current_artifacts):
    """True when at least one deliverable's NORMALISED content changed (not just bytes/whitespace/
    rename/repack). `previous_artifacts` is the stored {path: raw_sha} map from the last accepted
    self-check; because the old raw bytes are gone from the work copy, the comparison uses the
    normalised digests recorded then (`previous_norm`, {path: norm_sha}) when available."""
    cur = dict(current_artifacts or {})
    if not previous_artifacts:
        return bool(cur)
    prev_norm = {}
    for rel, sha in previous_artifacts.items():
        if isinstance(sha, str) and sha.startswith('norm:'):
            prev_norm[sha[5:]] = rel
    if not prev_norm:
        # fall back: no normalised baseline recorded -> compare raw bytes
        return any(cur.get(rel) != sha for rel, sha in previous_artifacts.items()) or set(cur) - set(previous_artifacts)
    cur_norms = set()
    for rel in cur:
        n = _normalized_bytes(work, rel)
        if n is None:
            continue
        cur_norms.add(n)
    return not cur_norms <= set(prev_norm)


def repair_accepted(received, value, repairs, observations, work=None, previous_artifacts=None):
    """Decide whether a resubmission after a return actually responds to every blocker.

    Progress is judged per CRITERION, not per file digest:
      - bytes/whitespace/rename/repack/log changes alone are NOT progress (negative controls);
      - a defect is accepted only when the reviewer's previous failing observation is now
        comparable to a changed value or independent evidence (before/after on that criterion);
      - evidence-type blockers may keep the artifact when genuinely new proof is supplied;
      - when the same failing observation/evidence reappears unchanged, the task stays in
        producer diagnosis (no new human relay).
    NOTE: the machine only checks structure + comparable values; it does not understand arbitrary
    natural-language semantics. Subjective criteria rely on the reviewer's recorded rationale.
    """
    blockers = received.get('blockers', [])
    known = received.get('known_issues', [])
    previous_business = received.get('business_signature')
    current_business = business_signature(value)
    previous_artifacts = previous_artifacts if isinstance(previous_artifacts, dict) else {}
    content_changed = _artifact_content_changed(work, previous_artifacts, value.get('artifacts') or {}) if work is not None else (previous_business != current_business)
    accepted, refused, unchanged = set(), [], []
    for row in blockers:
        ident = row['id']
        change = repairs.get(ident)
        # criterion-level before/after recorded by the producer (best effort; may be absent)
        before = row.get('observed_value') if row.get('observed_value') is not None else (row.get('failed_evidence') or {}).get('sha256')
        after = None
        if isinstance(change, dict):
            after = change.get('after') if change.get('after') is not None else change.get('evidence', {}).get('sha256')
        if before is not None and after is not None and str(before) == str(after):
            unchanged.append({'id': ident, 'before': str(before), 'after': str(after)})
        if ident not in repairs:
            continue  # structural check reports the missing receipt separately
        kind = row.get('kind', 'defect')
        evidence_now = change['evidence']['sha256']
        failed_before = (row.get('failed_evidence') or {}).get('sha256')
        if failed_before and evidence_now == failed_before:
            refused.append(f'{ident} 的复验证据与上次失败时相同，没有可核的新结果')
            continue
        if kind == 'defect' and not content_changed:
            refused.append(f'{ident} 是已证实的业务缺陷，但成品内容未发生实质变化（仅字节/空白/日志/重命名/重打包）；请先在原失败入口修出可观察的业务变化再送审')
            continue
        # A repeated finding with the same observation and the same evidence value is not progress
        if before is not None and after is not None and str(before) == str(after):
            refused.append(f'{ident} 的失败观察与上次相同（{before}），未取得可核进展；留在生产端诊断，不要再次送审')
            continue
        accepted.add(ident)
    # A finding that repeats an earlier blocker or an open known issue while output content is
    # unchanged stays in producer diagnosis, not re-review.
    previous = {}
    for row in [*received.get('prior_blockers', []), *received.get('known_issues', [])]:
        if isinstance(row, dict):
            previous.setdefault(row.get('id'), row)
    repeated = []
    for row in blockers:
        if row['id'] in repairs:
            continue
        match = previous.get(row['id'])
        if match is None:
            match = next((entry for entry in [*received.get('prior_blockers', []), *received.get('known_issues', [])]
                          if isinstance(entry, dict) and (_same_issue(entry, row) or _same_issue(row, entry))), None)
        same_obs = isinstance(match, dict) and _same_issue(match, row) if match else False
        if match is not None and (not content_changed or same_obs):
            repeated.append({'id': row['id'], 'observation': row.get('observation'), 'expected': row.get('expected'),
                             'kind': row.get('kind', 'defect'), 'business_signature': current_business})
    return {'accepted': accepted, 'refused': refused, 'repeated_open': repeated,
            'business_changed': content_changed, 'business_signature': current_business,
            'unchanged': unchanged}


def all_checks(plan, request):
    checked = rows(request.get('checks'),'判据核对')
    if set(checked)!=set(plan['items']):
        missing = set(plan['items'])-set(checked)
        unexpected = set(checked)-set(plan['items'])
        raise ValueError('一次覆盖全部冻结判据。缺 '+ '、'.join(sorted(missing))+'；多 '+ '、'.join(sorted(unexpected)))
    return checked


def plan_sha(data):
    return state.sha(state.canonical([data['plan'],data['answers']]))


def _domain_of(plan):
    return plan.get('domain') if isinstance(plan.get('domain'), str) and plan.get('domain').strip() else 'engineering'


def _task_text(plan, history):
    rows = history.get('blockers') or history.get('prior_blockers') or []
    extra = '；'.join(str(b.get('observation') or b.get('expected') or '') for b in rows if isinstance(b, dict))
    base = str(plan.get('goal') or '') + '；' + '；'.join(str(v) for v in (plan.get('items') or {}).values())
    return base + ('；上轮问题：' + extra if extra else '')


def amended_candidate(data, snapshot):
    record = snapshot.get('quality',{})
    return record.get('phase')=='reviewing' and record['self_check']['plan_sha256']!=plan_sha(data)


def _thinking_context_for(plan, history, checks_map):
    """Deterministic (context_text, bound_paths) for thinking evidence relevance checks.

    Self-check and candidate() both compute this from (plan, past.quality, self_check checks),
    so publish pre-check recomputes the exact same relevance outcome as self-check.
    """
    ctx = _task_text(plan, history or {})
    obs_parts = [str(v['observed']) for v in (checks_map or {}).values()
                 if isinstance(v, dict) and v.get('observed')]
    if obs_parts:
        ctx = ctx + '；' + '；'.join(obs_parts)
    bpaths = {str(v['evidence']['path']).replace('\\', '/') for v in (checks_map or {}).values()
              if isinstance(v, dict) and isinstance(v.get('evidence'), dict) and v['evidence'].get('path')}
    bpaths.update(str(a).replace('\\', '/') for a in (plan.get('artifacts') or []) if isinstance(a, str))
    return ctx, bpaths


def _thinking_evidence_relevant(ev: dict, slice_text, line_no, item: dict, context_text: str, norm_bound: set) -> None:
    """R3-01: explicit thinking evidence must carry facts related to the claimed observation/item,
    not merely exist on disk (an existing room-calendar file must never serve as tally recompute proof)."""
    import re as _re
    ev_norm_path = ev['path'].replace('\\', '/')
    if slice_text is None:
        if ev_norm_path in norm_bound:
            return
        raise ValueError(
            f'thinking.applied 方法 {item.get("id")} 的显式证据 {item.get("evidence")} 非可读文本且未绑定为当前判据证据/成品，'
            f'无法核对其与所声明复算事实的归属关系'
        )
    body = slice_text.strip()
    claim = str(item.get('finding') or '')
    claim_nums = submit_gates.nums_of(claim)
    slice_nums = submit_gates.nums_of(body)
    anchor = claim + ' ' + (context_text or '')
    anchor_norm = anchor.replace('\\', '/')
    if ev_norm_path in norm_bound and body:
        return
    base_name = Path(ev['path']).name
    base_stem = Path(ev['path']).stem
    src_named = bool(base_name in anchor_norm or (len(base_stem) >= 3 and base_stem in anchor_norm))
    claim_compact = claim.replace(' ', '')
    line_cited = bool(
        line_no is not None and (
            ('首行' in claim and line_no == 1)
            or (f'第{line_no}行' in claim_compact)
        ) and (body in claim_nums or body in anchor_norm)
    )
    # Isolated bare scalar line (pure number / bare alphanumeric token without key=value, Chinese words
    # or spaces): a bare '6' could be a room capacity, seat number or unrelated count. It may ONLY serve
    # as an explicit source when the finding/context explicitly names its source file OR cites the exact
    # line ordinal together with the value.
    if _re.fullmatch(r'[A-Za-z0-9_.\-]{1,32}', body):
        if not (src_named or line_cited):
            raise ValueError(
                f'thinking.applied 方法 {item.get("id")} 的显式证据 {item.get("evidence")} 仅引用孤立标量 {body!r}，'
                f'且未在所声明事实中注明来源文件或对应行号与取值，无法排除房号/编号等同值异事干扰'
            )
    # 1) Explicit line citation pointing at an atomic scalar token with source named or line+value cited.
    if line_no is not None and _re.fullmatch(r'[A-Za-z0-9_.\-+=:/]{1,32}', body) and (src_named or line_cited):
        return
    # 2) Evidence slice contains a concrete number that the method finding itself cites.
    if slice_nums and claim_nums and (slice_nums & claim_nums):
        return
    # 3) Shares concrete observation value with claim/context AND semantic object tokens with finding.
    shared_ctx_nums = slice_nums & submit_gates.nums_of(anchor)
    shared_claim_tokens = ((submit_gates.bgs_of(body) & submit_gates.bgs_of(claim))
                           or (submit_gates.words_of(body) & submit_gates.words_of(claim)))
    if shared_ctx_nums and shared_claim_tokens:
        return
    # 4) Qualitative finding (no numeric literal in claim): semantic fact overlap with the finding.
    if not claim_nums and body and shared_claim_tokens:
        return
    # 5) File is one of the current check's own bound evidence / artifact files (already verified).
    if ev_norm_path in norm_bound and body:
        return
    raise ValueError(
        f'thinking.applied 方法 {item.get("id")} 的显式证据 {item.get("evidence")} 与所声明事实/验收项不符：'
        f'引用内容未包含该方法复算记录所述的数值或业务对象正证，拒绝仅凭文件存在与摘要一致记为证据来源'
    )


def _bind_thinking_evidence(work, thinking, context_text='', bound_paths=None):
    """Validate any explicit applied[].evidence file/line reference on disk right now and bind its hashes.
    Deterministic given (work bytes, thinking, context_text, bound_paths) so publish pre-check recomputes identically."""
    if not isinstance(thinking, dict):
        return thinking
    out = dict(thinking)
    norm_bound = {str(p).replace('\\', '/') for p in (bound_paths or ())}
    new_applied = []
    for item in (thinking.get('applied') or []):
        if not isinstance(item, dict):
            new_applied.append(item)
            continue
        it = dict(item)
        if 'evidence' in it and it.get('evidence') is not None:
            ev = submit_gates.evidence_ref(work, it['evidence'])
            _rel, line_no = checklist.evidence_reference(it['evidence'])
            fp = Path(work) / ev['path']
            slice_text = None
            try:
                raw_txt = fp.read_bytes().decode('utf-8-sig')
                if line_no is not None:
                    lines = raw_txt.splitlines()
                    slice_text = lines[line_no - 1].strip() if 1 <= line_no <= len(lines) else None
                else:
                    slice_text = raw_txt
            except (OSError, UnicodeDecodeError):
                slice_text = None
            _thinking_evidence_relevant(ev, slice_text, line_no, it, context_text or '', norm_bound)
            it['evidence'] = item['evidence']
            it['evidence_path'] = ev['path']
            it['evidence_sha256'] = ev['sha256']
            it['evidence_file_sha256'] = ev['file_sha256']
        new_applied.append(it)
    out['applied'] = new_applied
    return out


def self_check(base, data, work, actor, session, ticket, request, past):
    plan = data['plan']
    if actor!=plan['producer']:
        raise ValueError('本次由生产端完成自检')
    require_current(base,data,work,actor,session,ticket,'producer')
    if unanswered(data):
        raise ValueError('先集中收齐必须由用户给出的事实或决定')
    checks = {}
    for ident,row in all_checks(plan,request).items():
        if row.get('outcome','pass')!='pass':
            raise ValueError('先处理未通过的自检 '+ident)
        checks[ident] = {'observed':text(row.get('observed'),'自检实际结果'), 'evidence':evidence(work,row.get('evidence'))}
    received = past.get('quality',{})
    contract = received.get('repair_contract') or (received.get('returned_review') or {}).get('repair_contract') or {}
    value = binding(work,plan,checks)
    repairs = {}
    raw_receipts = request.get('repairs', [])
    if not isinstance(raw_receipts, list) or any(not isinstance(r, dict) for r in raw_receipts):
        raise ValueError('修复回执须为记录数组')
    observations = {}
    for _row in raw_receipts:
        _sub = _row.get('repair_id') or _row.get('sub_issue')
        _id = _sub or _row.get('id')
        if not isinstance(_id, str) or not _id.strip():
            raise ValueError('修复回执缺 id')
        if _id in observations:
            raise ValueError('修复回执的事项 ID 重复')
        _norm = {**_row, 'id': _id}
        if _sub:
            _norm['repair_id'] = _sub.strip()
            _norm.setdefault('item', _row.get('item') or _row.get('id'))
        observations[_id] = _norm
    raw_receipts = list(observations.values())
    previous_artifacts = received.get('previous_artifacts') or {}
    if received.get('phase')=='diagnose' and received.get('known_issues'):
        content_changed = _artifact_content_changed(work, previous_artifacts, value.get('artifacts') or {})
        diagnose_notes = request.get('diagnosis')
        if not content_changed:
            # an attempted diagnosis must state what changed why the previous diagnosis did not hold
            if not isinstance(diagnose_notes,dict) or not all(isinstance(diagnose_notes.get(k),str) and diagnose_notes[k].strip()
                                                               for k in ('cause','changed','next')):
                raise ValueError('上一轮同缺陷无业务内容变化（空白/换行/日志/重命名/重打包不算）；在诊断结果中写明 cause/changed/next，并在业务成品或证据上取得可验证变化后再送审')
            if diagnose_notes.get('changed') == received.get('last_diagnosis'):
                raise ValueError('诊断结论与上次相同且业务成品未变化，请换用不同诊断方法或提供能独立复算的新证据')
    for ident,row in observations.items():
        receipt = {'change':text(row.get('change'),'修复动作'), 'evidence':evidence(work,row.get('evidence'))}
        if row.get('repair_id'):
            receipt['repair_id'] = row['repair_id']
        if isinstance(row.get('item'), str) and row['item'].strip():
            receipt['item'] = row['item'].strip()
        if row.get('before') is not None:
            receipt['before'] = row['before']
        if row.get('after') is not None:
            receipt['after'] = row['after']
        repairs[ident] = receipt
    if received.get('phase') in ('repairing','diagnose','escalate','converging'):
        if signature(value)==received.get('signature'):
            raise ValueError('成品和自检证据与退回前相同，请先修复并从失败入口复验')
        blockers = {row['id'] for row in received.get('blockers',[])}
        contract_items = {issue.get('item') for issue in (contract.get('issues') or []) if isinstance(issue, dict)}
        def covers(ident):
            if ident in repairs:
                return True
            return any(r.get('item') == ident or str(r.get('id', '')).startswith(ident + '#') for r in raw_receipts)
        missing_receipts = sorted(i for i in blockers if not covers(i))
        if missing_receipts:
            raise ValueError('修复回执缺少本批阻断项 '+ '、'.join(missing_receipts))
        if contract and (contract.get('issues') or contract.get('condition_rules') or contract.get('resubmit_conditions')):
            enriched_receipts = []
            for rr in raw_receipts:
                er = dict(rr)
                try:
                    ev_now = evidence(work, rr.get('evidence'))
                    er['evidence_sha256'] = ev_now['sha256']
                    er['evidence_path'] = ev_now['path']
                    er['evidence_file_sha256'] = ev_now.get('file_sha256')
                except (ValueError, OSError, KeyError):
                    pass
                enriched_receipts.append(er)
            problems, _states = repair_gate.verify_contract(work, contract, enriched_receipts,
                                                             explicit_receipts=request.get('condition_receipts'))
            if problems:
                raise ValueError('完整再送审门拒绝：' + '；'.join(problems))
        # map item-level receipt rows onto blocker ids for the legacy per-criterion checks
        for ident in blockers:
            if ident not in repairs:
                row = next((r for r in raw_receipts if r.get('item') == ident or str(r.get('id', '')).startswith(ident + '#')), None)
                if row is not None:
                    repairs[ident] = {'change': text(row.get('change'), '修复动作'),
                                      'evidence': evidence(work, row.get('evidence')), 'repair_id': row['id']}
                    if row.get('before') is not None:
                        repairs[ident]['before'] = row['before']
                    if row.get('after') is not None:
                        repairs[ident]['after'] = row['after']
        verdict = repair_accepted(received, value, repairs, observations, work=work, previous_artifacts=previous_artifacts)
        if verdict['refused']:
            raise ValueError('；'.join(verdict['refused']))
        for ident in blockers:
            change = repairs[ident]
            obs_row = (observations.get(ident)
                       or next((observations[k] for k in observations if k.startswith(ident + '#')), None)
                       or next((r for r in raw_receipts if isinstance(r, dict) and (r.get('item') == ident or r.get('id') == ident)), {})
                       or {})
            root_cause = obs_row.get('root_cause')
            if ident not in received.get('repeat_ids',[]) and not root_cause:
                continue
            root_cause = text(root_cause,'重复问题的根因')
            evidence_now = change['evidence']['sha256']
            previous_fix = received.get('previous_repairs',{}).get(ident,{})
            if root_cause == previous_fix.get('root_cause') and evidence_now == previous_fix.get('evidence',{}).get('sha256'):
                raise ValueError('重复发现须重新定位根因并补充验证 '+ident)
            change['root_cause'] = root_cause
    norm_baseline = {}
    for rel in (value.get('artifacts') or {}):
        nd = _normalized_bytes(work, rel)
        if nd:
            norm_baseline[rel] = 'norm:' + nd
    deliverable_kind = plan.get('deliverable', 'implementation')
    _ctx_sc, _bpaths_sc = _thinking_context_for(plan, received, checks)
    thinking = _bind_thinking_evidence(work, submit_gates.validate_thinking('self_check', _task_text(plan, received), request.get('thinking'),
                                              domain=_domain_of(plan), deliverable=deliverable_kind),
                                       context_text=_ctx_sc, bound_paths=_bpaths_sc)
    hidden_audit = submit_gates.validate_hidden_audit(work, request, deliverable=deliverable_kind,
                                                    required_artifacts=plan.get('artifacts') or list(value.get('artifacts') or {}))
    _cond_problems, cond_details = repair_gate.verify_condition_rules(work, contract or {},
        receipts=raw_receipts, explicit_receipts=request.get('condition_receipts'))
    if _cond_problems:
        raise ValueError('冻结准入条件未满足：' + '；'.join(_cond_problems))
    # GATE-01 / GATE-03: finding ledger must be closed; strict per-item run receipts and host state validated.
    open_finding_ids = finding_gate.ledger_open_ids(work, data)
    if open_finding_ids:
        raise ValueError('finding_ledger 存在未关闭条目，禁止 self-check 通过：' + '、'.join(open_finding_ids))
    rr_norm = finding_gate.validate_run_receipts(work, plan, request, value.get('checks') or {}, value.get('artifacts') or {})
    host_norm = finding_gate.validate_host_gate_report(work, plan, request, artifact_shas=set((value.get('artifacts') or {}).values()))
    if request.get('scope_coverage') is not None:
        sc_cov = request['scope_coverage']
        if not isinstance(sc_cov, dict):
            raise ValueError('self-check scope_coverage 必须为对象')
        cov_ids = sc_cov.get('issue_ids') or sc_cov.get('required_issue_ids')
        if isinstance(cov_ids, list) and set(cov_ids) != set(plan['items']):
            raise ValueError('self-check scope_coverage issue_ids 与冻结 plan.items 集合不一致')
    result = {'agent':actor,'session':session,'ticket':ticket,'at':state.stamp(),'checks':checks,'binding':value,
              'batch': data.get('batch') or None,
              'workspace':workspace_manifest(work),
              'configuration':data.get('role_runs',{}).get('producer'),
              'plan_sha256':plan_sha(data),
              'thinking':thinking, 'hidden_audit':hidden_audit, 'condition_receipts':cond_details,
              'explicit_condition_receipts': (request.get('condition_receipts') if isinstance(request.get('condition_receipts'), list) else []),
              'signature':signature(value),'business_signature':business_signature(value),
              'proof_signature':proof_signature(value),'repairs':repairs,
              'artifacts':value.get('artifacts') or {},
              'normalized_artifacts':norm_baseline}
    if rr_norm is not None:
        result['run_receipts'] = rr_norm
    if host_norm is not None:
        result['host_gate'] = host_norm
    if received.get('phase')=='diagnose' and isinstance(request.get('diagnosis'),dict):
        result['diagnosis'] = {k: text(v,k) for k,v in request['diagnosis'].items() if isinstance(v,str) and v.strip()}
        result['after_diagnosis'] = True
    store(base,{**data,'self_check':result})
    return result


def candidate(data, work, actor, session, ticket, past, draft=None, base=None):
    if base is None:
        base = Path(work) / '.protocol-state' / 'quality-budget'
        base.mkdir(parents=True, exist_ok=True)
    role_fit.require(fit(data),'producer','reviewer')
    proof = data.get('self_check',{})
    if ((proof.get('agent'),proof.get('session'),proof.get('ticket'))!=(actor,session,ticket)
            or proof.get('configuration')!=data.get('role_runs',{}).get('producer')
            or proof.get('plan_sha256')!=plan_sha(data)):
        raise ValueError('本轮先执行 self-check，再以当前成品送独立审核')
    value = binding(work,data['plan'],proof['checks'])
    if value!=proof['binding']:
        raise ValueError('自检后成品或证据有变化，请从实际入口复验')
    workspace = proof.get('workspace')
    if not isinstance(workspace, dict) or not isinstance(workspace.get('map'), dict) or not workspace['map']:
        raise ValueError('自检记录缺少工作区文件摘要，请重新执行 self-check 全部判据通过后再提交')
    for item in proof['repairs'].values():
        expected = item['evidence']
        if evidence(work,expected['reference'])!=expected:
            raise ValueError('修复证据已变化，请复验后再提交')
    history = past.get('quality',{})
    _ctx_pub, _bpaths_pub = _thinking_context_for(data['plan'], history, proof.get('checks'))
    verified_thinking = _bind_thinking_evidence(work, submit_gates.validate_thinking('self_check', _task_text(data['plan'], history),
                                                       proof.get('thinking'), domain=_domain_of(data['plan']),
                                                       deliverable=data['plan'].get('deliverable', 'implementation')),
                                               context_text=_ctx_pub, bound_paths=_bpaths_pub)
    if verified_thinking != proof.get('thinking'):
        raise ValueError('self-check 思维调用记录与当前任务判据不符或被修改，请重新执行 self-check')
    submit_gates.verify_hidden_audit(work, proof.get('hidden_audit'))
    open_ledger_ids = finding_gate.ledger_open_ids(work, data)
    if open_ledger_ids:
        raise ValueError('GATE-01：finding_ledger 存在未关闭条目，拒绝发布：' + '、'.join(open_ledger_ids))
    finding_gate.verify_run_receipts_recompute(work, proof)
    art_shas_now = set(value.get('artifacts', {}).values())
    for _iid, _rec in (proof.get('run_receipts') or {}).items():
        if _rec.get('candidate_sha256') not in art_shas_now:
            raise ValueError(f'自检日志绑定的 candidate_sha256 不属于当前候选（复用旧候选日志）：{_iid}')
    if data['plan'].get('strict_gates') or 'GATE-03' in (data['plan'].get('items') or {}):
        hg_re = finding_gate.validate_host_gate_report(work, data['plan'], {'host_gate_report': proof.get('host_gate')},
                                                       artifact_shas=set(((proof.get('binding') or {}).get('artifacts') or proof.get('artifacts') or {}).values()))
        if hg_re != proof.get('host_gate'):
            raise ValueError('GATE-03 host_gate 自检记录与发布复核重算不一致')
    contract = history.get('repair_contract') or {}
    if contract and (contract.get('issues') or contract.get('condition_rules') or contract.get('resubmit_conditions')):
        receipts = []
        for rid, item in (proof.get('repairs') or {}).items():
            ev_d = item.get('evidence') if isinstance(item.get('evidence'), dict) else {}
            receipts.append({'repair_id': item.get('repair_id') or rid, 'id': item.get('item') or rid,
                             'sub_issue': item.get('repair_id'),
                             'after': item.get('after'), 'change': item.get('change'),
                             'evidence': ev_d.get('reference'), 'evidence_sha256': ev_d.get('sha256'),
                             'evidence_path': ev_d.get('path')})
        problems, _states = repair_gate.verify_contract(work, contract, receipts,
                                                        explicit_receipts=proof.get('explicit_condition_receipts'))
        if problems:
            raise ValueError('完整再送审门（发布前对同一候选摘要复核）拒绝：' + '；'.join(problems))
    if history.get('phase')=='diagnose' and history.get('blockers'):
        previous_business = history.get('business_signature')
        if previous_business == proof.get('business_signature') and not proof.get('after_diagnosis'):
            raise ValueError('同一缺陷的业务成品与业务证据没有变化，也未提交新的诊断结论；请先在其原失败入口取得可验证变化')
    batch = finding_gate.reconcile_batch_numbers(base, resolve_batch(data, history))
    converging = bool(batch.get('batch_id')) and bool(batch.get('converging')) and int(batch.get('batch_round', 0)) >= MAX_BATCH_ROUNDS
    review_mode = 'ordinary'
    closure_request = None
    if converging:
        # The fourth ordinary publish --to for a batch already blocked three times is refused.
        # Only a structured independent closure review bound to the current candidate may proceed.
        if not (isinstance(draft, dict) and isinstance(draft.get('closure'), dict)):
            raise ValueError('同一批次阻断已达三轮（CONVERGING）：第 4 次普通 publish --to 被硬拒绝；'
                             '须提交独立结案核验请求 closure（不增加普通审核轮次）')
        closure_request = validate_closure_request(draft, data['plan'], batch, proof['signature'])
        review_mode = 'closure'
    open_issue_ids = sorted({str(b.get('id')) for b in (history.get('blockers') or []) if isinstance(b, dict) and b.get('id')})
    persistent_budget = finding_gate.check_budget_for_publish(
        base, review_mode, proof['signature'], batch, proof, open_issue_ids)
    phase = 'closure_reviewing' if review_mode == 'closure' else 'reviewing'
    return {'phase':phase,'review_mode':review_mode,'closure_request':closure_request,
            'batch':batch,'self_check':proof,'signature':proof['signature'],'persistent_budget':persistent_budget,
            'business_signature':proof.get('business_signature'),
            'prior_blockers':history.get('blockers',[]),'prior_repeats':history.get('repeat_ids',[]),
            'prior_contract':history.get('repair_contract') or history.get('prior_contract') or None,
            'prior_known_issues':history.get('known_issues',[]),
            'review_count':history.get('review_count',0)}


def review(base, data, work, actor, session, ticket, past, request):
    plan = data['plan']
    candidate_record = past.get('quality',{})
    if actor!=plan['reviewer'] or candidate_record.get('phase') not in ('reviewing','closure_reviewing'):
        raise ValueError('先由约定审核端领取当前自检候选')
    assignment = fit(data)
    require_current(base,data,work,actor,session,ticket,'reviewer')
    proof = candidate_record['self_check']
    if (session==proof['session'] or proof['plan_sha256']!=plan_sha(data)
            or binding(work,plan,proof['checks'])!=proof['binding']):
        raise ValueError('独立审核须核对原候选成品、自检证据和不同会话')
    deliverable_kind = plan.get('deliverable', 'implementation')
    _rev_cm = {str(r.get('id')): {'observed': r.get('observed'),
                                  'evidence': {'path': str(r.get('evidence') or '').split('#', 1)[0].split(':', 1)[0].replace('\\', '/')}}
               for r in (request.get('checks') or []) if isinstance(r, dict) and r.get('id')}
    _ctx_rv, _bpaths_rv = _thinking_context_for(plan, candidate_record, _rev_cm)
    thinking = _bind_thinking_evidence(work, submit_gates.validate_thinking('review', _task_text(plan, candidate_record), request.get('thinking'),
                                              domain=_domain_of(plan), deliverable=deliverable_kind),
                                       context_text=_ctx_rv, bound_paths=_bpaths_rv)
    checks, blockers, deferred = [], [], []
    full = all_checks(plan,request)
    # GATE-01: structured findings + report static blockers validated BEFORE any store/CURRENT write.
    # Any open/unclosed extra finding or unmapped report blocker raises ValueError here (no ticket/CURRENT written).
    fg_val = finding_gate.pre_review_validate(base, work, plan, request, full)
    carried = set()
    all_ids = set(plan['items'])
    if set(full) != all_ids:
        missing = all_ids - set(full)
        unexpected = set(full) - all_ids
        raise ValueError('复审须覆盖未变项或给出新结果；一次覆盖全部冻结判据。缺 ' + '、'.join(sorted(missing)) +
                         '；多 ' + '、'.join(sorted(unexpected)))
    # After a return, a criterion that was not blocked and whose evidence file/digest is unchanged
    # may be carried from the prior reviewer result (traceable, same reviewer agent/session chain)
    # instead of being re-read; the reviewer may still supply a fresh result for it.
    previous_review = candidate_record.get('prior_review') or {}
    prior_review_checks = {row['id']: row for row in previous_review.get('checks', []) if isinstance(row, dict)}
    prior_blocked_ids = [row['id'] for row in candidate_record.get('prior_blockers', []) if row.get('kind', 'defect') == 'defect']
    prior_blocked_ids += [row['id'] for row in (candidate_record.get('known_issues') or []) if (row.get('status') or 'open') == 'open']
    same_reviewer = (previous_review.get('agent'), previous_review.get('session')) == (actor, session)
    if prior_review_checks and prior_blocked_ids and same_reviewer:
        for ident, old_row in prior_review_checks.items():
            if ident in prior_blocked_ids or ident in full:
                continue
            old_ev = old_row.get('evidence') or {}
            now_ev = proof['checks'][ident]['evidence']
            if old_row.get('outcome') == 'pass' and old_ev.get('sha256') == now_ev.get('sha256') and old_ev.get('file_sha256') == now_ev.get('file_sha256'):
                checks.append({**old_row, 'reused_from_revision': previous_review.get('candidate_ticket')})
                carried.add(ident)
    prior_ids = {row['id'] for row in candidate_record.get('prior_blockers',[])}
    prior_all_ids = set(prior_ids) | {str(r.get('id')) for r in (candidate_record.get('known_issues') or [])
                                    if isinstance(r, dict) and (r.get('status') or 'open') == 'open' and r.get('id')}
    prior_contract = (candidate_record.get('prior_contract') or candidate_record.get('repair_contract')
                      or (candidate_record.get('prior_review') or {}).get('repair_contract') or {})
    prior_issues_rows = [x for x in (prior_contract.get('issues') or []) if isinstance(x, dict)]
    prior_sub_ids = {str(x.get('sub_issue')).strip() for x in prior_issues_rows if x.get('sub_issue')}
    prior_sub_ids |= {str(x.get('sub_issue')).strip() for x in candidate_record.get('prior_blockers', [])
                      if isinstance(x, dict) and x.get('sub_issue')}
    prior_sub_ids |= {str(x.get('sub_issue')).strip() for x in (candidate_record.get('known_issues') or [])
                      if isinstance(x, dict) and x.get('sub_issue')}
    prior_rid_ids = {str(x.get('repair_id')).strip() for x in prior_issues_rows if x.get('repair_id')}
    review_count_before = int(candidate_record.get('review_count', 0) or 0)
    for ident,row in full.items():
        outcome = row.get('outcome')
        if outcome not in ('pass','fail','unverifiable'):
            raise ValueError('每一项须登记 pass、fail 或 unverifiable '+ident)
        audit = {'id':ident,'criterion':plan['items'][ident],'outcome':outcome,
                 'observation':text(row.get('observed'),'审核实际观察'),'proof':evidence(work,row.get('evidence'))}
        if audit['proof']['sha256']==proof['checks'][ident]['evidence']['sha256']:
            raise ValueError('审核引用本端复看或复跑的证据 '+ident)
        audit['evidence'] = audit['proof']['reference']
        if outcome!='pass':
            audit.update(expected=submit_gates.validate_expected(row.get('expected'), f'{ident} 的 expected（通过应看到的结果）'),
                         next=text(row.get('next'),'可执行的返工动作'))
            audit['pass_test'] = submit_gates.validate_pass_test(row, ident)
            sub_declared = row.get('sub_issue').strip() if isinstance(row.get('sub_issue'), str) and row['sub_issue'].strip() else None
            is_known_sub = bool(sub_declared) and (sub_declared in prior_sub_ids or sub_declared in prior_rid_ids)
            if not is_known_sub:
                is_new_item = ident not in prior_all_ids
                is_new_sub = bool(sub_declared)
                if (is_new_item or is_new_sub) and (review_count_before >= 1 or prior_contract):
                    audit['escape_note'] = submit_gates.validate_escape_note(row, ident)
            kind = row.get('kind')
            if kind is None:
                kind = 'evidence' if outcome == 'unverifiable' else 'defect'
            if kind not in KINDS:
                raise ValueError('阻断项 kind 须为 defect 或 evidence '+ident)
            audit['kind'] = kind
            audit['entry'] = text(row.get('entry'), '入口位置') if row.get('entry') else audit['proof']['path']
            audit['failed_evidence'] = {'path': audit['proof']['path'], 'sha256': audit['proof']['sha256'],
                                        'file_sha256': audit['proof'].get('file_sha256'),
                                        'reference': audit['proof'].get('reference')}
            if isinstance(row.get('object'), str) and row['object'].strip():
                audit['object'] = row['object'].strip()
            if row.get('observed_value') is not None and str(row.get('observed_value')).strip():
                audit['observed_value'] = row['observed_value']
            if isinstance(row.get('sub_issue'), str) and row['sub_issue'].strip():
                audit['sub_issue'] = row['sub_issue'].strip()
            if isinstance(row.get('probe'), dict):
                audit['probe'] = row['probe']
            # A frozen REQUIRED criterion that is fail/unverifiable always blocks. `defer` never
            # removes a current required finding; it only marks a finding the reviewer places in a
            # LATER phase (see the separate `deferred_findings` below, which requires an explicit
            # phase + a matching frozen non-goal and must not be attached to a failed criterion).
            defer = text(row['defer'], '延后验收项') if isinstance(row.get('defer'), str) and row['defer'].strip() else None
            if defer:
                # defer attached to a fail/unverifiable required criterion: keep it as a blocker and
                # record the attempted deferral for the audit trail, never move it out of blockers.
                audit['defer_attempted'] = defer
                audit['defer_rejected'] = '当前冻结的必需判据不允许用 defer 覆盖：该判据仍为阻断'
            blockers.append(audit)
        checks.append(audit)
    deferred = deferred_validations(plan, full, request)
    prior = {row['id'] for row in candidate_record.get('prior_blockers',[])}
    prior_known = {row['id']: row for row in candidate_record.get('known_issues',[]) if isinstance(row, dict)}
    # An issue found again without a fix (same object/observation) is folded into its stable
    # known number instead of multiplying blocker IDs; new findings get a new K-NN number.
    for audit in blockers:
        match = next((entry for key, entry in prior_known.items() if key != audit['id'] and _same_issue(entry, audit)), None)
        if match is not None:
            audit['id'] = match['id']
    known = dict(prior_known)
    for audit in blockers:
        entry = known.get(audit['id'], {**audit, 'status': 'open', 'business_signature': candidate_record.get('business_signature')})
        entry.update(observation=audit.get('observation'), expected=audit.get('expected'))
        known[audit['id']] = entry
    # A repeated blocking finding whose business output is unchanged is held for diagnosis in the
    # current producer instead of being sent through the same return loop again.
    repeated_block = {}
    for audit in blockers:
        old = next((r for r in candidate_record.get('prior_blockers',[]) if r.get('id')==audit['id']), None)
        if old is None:
            continue
        same_business = candidate_record.get('business_signature') == candidate_record.get('self_check',{}).get('business_signature')
        if same_business and _same_issue(old, audit):
            repeated_block[audit['id']] = {'id': audit['id'], 'attempt': int(old.get('repeat_count', 0))+1 if isinstance(old, dict) else 1}
            known[audit['id']]['diagnose'] = True
    missing_checks = set(plan['items']) - {row['id'] for row in checks}
    if missing_checks:
        raise ValueError('复审须覆盖未变项或给出新结果；缺 ' + '、'.join(sorted(missing_checks)))
    budget = (data.get('plan') or {}).get('round_budget') or {}
    review_no = candidate_record.get('review_count', 0) + 1
    cap = budget.get('max_review_rounds')
    if not isinstance(cap, int):
        cap = DEFAULT_MAX_REVIEW_ROUNDS
    # Budget constrains REPEATED HUMAN RELAYS, not an authorized production task. Once the
    # review count reaches the cap the producer keeps diagnosing/reparing in its own work copy;
    # automatic re-submission stops (no third manual exchange). Reaching the cap never stops the
    # task nor asks the user to copy prompts unless a real user decision is the blocker.
    b_exceeded = bool(blockers) and isinstance(cap, int) and review_no >= cap
    exit_info = submit_gates.build_review_exit(request, blockers)
    repair_contract = (repair_gate.build_contract(plan, blockers, work, candidate_record.get('signature'), review_no,
                                                  previous=prior_contract, exit_info=exit_info)
                       if blockers else None)
    # ---- three-round batch ledger (stable batch_id, one increment per failed ordinary review) ----
    batch = finding_gate.reconcile_batch_numbers(base, normalize_batch(candidate_record.get('batch')) or resolve_batch(data, {}) or empty_batch())
    review_mode = candidate_record.get('review_mode', 'ordinary')
    converging = False
    closure_result = None
    if blockers:
        blocker_ids = sorted({row['id'] for row in blockers})
        if not batch.get('batch_id'):
            batch = make_batch(base.name, blocker_ids, 0)
        if review_mode == 'closure':
            previous_closure = batch.get('closure') if isinstance(batch.get('closure'), dict) else {}
            st_clo = finding_gate.record_closure_review_attempt(base, False, candidate_record['signature'], blocker_ids)
            finding_gate.record_last_failed_closure_hashes(base, blockers)
            closure_result = {'status': 'failed', 'batch_id': batch['batch_id'],
                              'candidate_signature': candidate_record['signature'],
                              'review_no': review_no, 'at': state.stamp(),
                              'reviewer': actor, 'reviewer_session': session,
                              'blocker_ids': blocker_ids,
                              'attempt': max(int(previous_closure.get('attempt', 0)) + 1, int(st_clo['closure_attempts'])),
                              'failed_evidence_shas': {str(b['id']): (b.get('failed_evidence') or {}).get('file_sha256')
                                                       for b in blockers if isinstance(b, dict) and b.get('failed_evidence')},
                              'note': '独立结案核验未通过：保留同批与生产工作，不生成普通退回轮次'}
            batch['closure'] = closure_result
            batch['converging'] = True
            if st_clo.get('status') == 'escalated' or int(st_clo.get('closure_attempts') or 0) >= MAX_BATCH_ROUNDS:
                batch['escalated'] = True
            converging = True
        else:
            st_ord = finding_gate.record_ordinary_review_failure(base, candidate_record['signature'], blocker_ids)
            batch['batch_round'] = max(int(batch.get('batch_round', 0)) + 1, int(st_ord['ordinary_failures']))
            batch.setdefault('history', []).append({
                'round': batch['batch_round'], 'review_no': review_no,
                'candidate_signature': candidate_record['signature'], 'ticket': ticket,
                'blocker_ids': blocker_ids, 'at': state.stamp(),
                'reviewer': actor, 'reviewer_session': session})
            if batch['batch_round'] >= MAX_BATCH_ROUNDS:
                batch['converging'] = True
                converging = True
            elif batch['batch_round'] == 2:
                batch['joint_diagnosis'] = {'at': state.stamp(), 'blocker_ids': blocker_ids,
                                            'action': '第二轮仍未通过：先联合定位根因并冻结修复范围，再进入第三轮集中验证'}
    else:
        if review_mode == 'closure':
            previous_closure = batch.get('closure') if isinstance(batch.get('closure'), dict) else {}
            st_clo = finding_gate.record_closure_review_attempt(base, True, candidate_record['signature'], [])
            closure_result = {'status': 'passed', 'batch_id': batch.get('batch_id'),
                              'candidate_signature': candidate_record['signature'],
                              'review_no': review_no, 'at': state.stamp(),
                              'reviewer': actor, 'reviewer_session': session,
                              'attempt': max(int(previous_closure.get('attempt', 0)) + 1, int(st_clo['closure_attempts'])),
                              'checks': [{'id': row['id'], 'outcome': row['outcome']} for row in checks]}
            batch['closure'] = closure_result
            batch['converging'] = False
        else:
            batch['converging'] = bool(batch.get('batch_id')) and int(batch.get('batch_round', 0)) >= MAX_BATCH_ROUNDS
    result = {'agent':actor,'session':session,'candidate_ticket':ticket,'at':state.stamp(),
              'repair_contract': repair_contract,
              'thinking': thinking,
              'resubmit_conditions': ((repair_contract.get('resubmit_conditions') if repair_contract else exit_info['resubmit_conditions']) if blockers else []),
              'exit_contract': exit_info if blockers else None,
              'late_blocker_count': len(exit_info['late_blockers']),
              'assignment_sha256':role_fit.stamp(assignment),'configuration':data.get('role_runs',{}).get('reviewer'),
              'signature':candidate_record['signature'],'business_signature':candidate_record.get('business_signature'),
              'checks':checks,'blockers':blockers,'deferred':deferred,
              'budget_exceeded': b_exceeded, 'review_no': review_no, 'max_review_rounds': cap,
              'review_mode': review_mode, 'batch': batch, 'batch_round': batch.get('batch_round', 0),
              'converging': bool(converging), 'closure': closure_result,
              'findings': fg_val['findings'], 'report_sha256': fg_val['report_sha256'],
              'persistent_budget': finding_gate.get_budget_state(base),
              'reused_ids':sorted(carried),
              'repeat_ids':sorted(prior & {row['id'] for row in blockers}),
              'known_issues':[{'id': key, **{k: v for k, v in entry.items() if k != 'id'}} for key, entry in sorted(known.items())],
              'repeat_diagnosis':repeated_block or None,
              'review_count':candidate_record.get('review_count',0)+1}
    new_ledger = finding_gate.make_ledger(fg_val['findings'])
    if not blockers:
        store(base,{**data,'review':result,'batch':batch,'finding_ledger':new_ledger})
    else:
        # Persist batch/closure state on the task identity even when blockers are returned; a new
        # ticket, agent, model, budget revision or repack cannot reset the batch.
        store(base,{**data,'batch':batch,'finding_ledger':new_ledger})
    return result


def deferred_validations(plan, full, request):
    """Validate SEPARATE later-phase findings (`deferred_findings`), never overriding a required
    criterion. A finding is deferred only when the plan froze a matching non-goal AND names the
    later phase it belongs to; every accepted finding is attached to a frozen item so it can't
    be lost on sign-off. Required-criterion outcomes are not consulted here: pass stays pass,
    fail/unverifiable blocks regardless of any `defer` text on that row."""
    rows = request.get('deferred_findings') if isinstance(request, dict) else None
    if rows is None:
        return []
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise ValueError('deferred_findings 须为发现数组')
    non_goals = [n for n in (plan.get('non_goals') or []) if isinstance(n, str) and n.strip()]
    accepted = []
    for row in rows:
        phase = text(row.get('phase'), '延后阶段')
        finding = text(row.get('finding'), '延延后阶段发现')
        if not non_goals:
            raise ValueError('无已冻结 non_goals，不能登记延后阶段发现（deferred_findings）')
        related = row.get('non_goal') if isinstance(row.get('non_goal'), str) and row['non_goal'].strip() else None
        if related is None:
            raise ValueError('延后阶段发现须指明对应 non_goal（phase、finding、non_goal）')
        match = next((g for g in non_goals if related.strip() == g or related.strip() in g or g in related.strip()), None)
        if match is None:
            raise ValueError('延后阶段发现对应的 non_goal 不在已冻结清单：' + related)
        related_item = row.get('item') if isinstance(row.get('item'), str) and row['item'].strip() else None
        if related_item is None or related_item not in plan['items']:
            raise ValueError('延后阶段发现须关联一条冻结判据（item 字段）')
        accepted.append({'phase': phase, 'finding': finding, 'non_goal': match, 'item': related_item,
                         'status': 'deferred', 'deferred_to': phase,
                         'evidence': text(row.get('evidence'), '延后阶段发现证据') if isinstance(row.get('evidence'), str) and row['evidence'].strip() else None})
    return accepted


def deferred_view(result):
    """Deferred (later-phase) acceptance items recorded by the reviewer, never blocking."""
    rows = result.get('deferred') if isinstance(result, dict) else None
    if not isinstance(rows, list):
        return []
    return [{'id': r.get('id'), 'observation': r.get('observation'), 'expected': r.get('expected'),
             'deferred_to': r.get('deferred_to'), 'evidence': r.get('evidence')} for r in rows if isinstance(r, dict)]


def verify_for_owner(base, data, work, actor, session, ticket, spec):
    quality = spec.get('quality',{})
    result = data.get('review',{})
    if (quality.get('phase') not in ('reviewing','closure_reviewing') or actor!=data['plan']['reviewer'] or
            (result.get('agent'),result.get('session'),result.get('candidate_ticket'))!=(actor,session,ticket) or result.get('blockers')):
        raise ValueError('当前候选须由独立审核端按全部判据通过后才能送终验')
    batch = normalize_batch(data.get('batch')) or normalize_batch(quality.get('batch')) or empty_batch()
    if int(batch.get('batch_round', 0)) >= MAX_BATCH_ROUNDS:
        closure = result.get('closure') if isinstance(result.get('closure'), dict) else batch.get('closure')
        if not isinstance(closure, dict) or closure.get('status') != 'passed' or quality.get('phase') != 'closure_reviewing':
            raise ValueError('同批阻断已达三轮：须先取得绑定当前候选与全部冻结判据的独立结案核验通过证据，才能进入用户终验')
    if result.get('review_mode') == 'closure':
        closure = result.get('closure')
        if not isinstance(closure, dict) or closure.get('status') != 'passed' or closure.get('candidate_signature') != quality.get('signature'):
            raise ValueError('结案核验通过证据与当前候选摘要不一致')
    assignment = fit(data)
    require_current(base,data,work,actor,session,ticket,'reviewer')
    if result.get('assignment_sha256')!=role_fit.stamp(assignment):
        raise ValueError('审核所用模型配置已有变化，请以当前实际配置复核同一候选')
    # GATE-01 / GATE-03 final hard check before AWAIT_USER_REVIEW and phase=verified can be produced
    open_ledger_now = finding_gate.ledger_open_ids(work, data)
    if open_ledger_now:
        raise ValueError('GATE-01：存在未关闭的发现账本条目，禁止 publish --review 发布终验：' + '、'.join(open_ledger_now))
    for f_row in (result.get('findings') or []):
        if f_row.get('status') != 'closed':
            raise ValueError(f"GATE-01：发现 {f_row.get('id')} 未关闭，禁止发布用户终验")
        ok_c, why_c = finding_gate.is_finding_closed(work, f_row)
        if not ok_c:
            raise ValueError(f"GATE-01：finding {f_row.get('id')} 关闭证据复核未通过：{why_c}")
    if data['plan'].get('strict_gates') or 'GATE-03' in (data['plan'].get('items') or {}):
        finding_gate.validate_host_gate_report(work, data['plan'], {'host_gate_report': quality['self_check'].get('host_gate')},
                                               artifact_shas=set((quality['self_check'].get('artifacts') or {}).values()))
    if quality['self_check'].get('run_receipts'):
        finding_gate.verify_run_receipts_recompute(work, quality['self_check'])
    _pb_owner = finding_gate.get_budget_state(base)
    if str(_pb_owner.get('status')) == 'escalated' and not (result.get('closure') or {}).get('status') == 'passed':
        raise ValueError('GATE-02：批次处于 escalated（持久预算超限）且结案核验未通过，禁止发布用户终验')
    proof = quality['self_check']
    if (proof['plan_sha256']!=plan_sha(data)
            or binding(work,data['plan'],proof['checks'])!=proof['binding']):
        raise ValueError('审核后成品、判据或证据已变化，需回到生产复验')
    for row in result['checks']:
        if evidence(work,row['proof']['reference'])!=row['proof']:
            raise ValueError('审核证据已变化，请重新复核 '+row['id'])
    return {'phase':'verified','review_mode':result.get('review_mode','ordinary'),'batch':batch,
            'closure':batch.get('closure'),'self_check':proof,'signature':quality['signature'],'review':result,
            'review_count':result['review_count'],'blockers':[],'deferred':deferred_view(result),
            'findings':result.get('findings', []), 'host_gate':proof.get('host_gate'),
            'persistent_budget':_pb_owner}


def evidence_paths(result):
    own = result.get('self_check',{})
    reviewed = result.get('review',{})
    out = {row['path'] for row in own.get('binding',{}).get('proofs',{}).values()}
    out.update(own.get('binding',{}).get('artifacts',{}))
    out.update(row['evidence']['path'] for row in own.get('checks',{}).values())
    out.update(row['evidence']['path'] for row in own.get('repairs',{}).values())
    out.update(row['proof']['path'] for row in reviewed.get('checks',[]))
    out.update(own.get('hidden_audit', {}).get('evidence_paths', []) or [])
    out.update(r['evidence_path'] for r in ((own.get('thinking') or {}).get('applied') or []) + ((reviewed.get('thinking') or {}).get('applied') or [])
               if isinstance(r, dict) and r.get('evidence_path'))
    for d in (own.get('condition_receipts') or {}).values():
        if isinstance(d, dict):
            out.update(d.get('evidence_paths') or [])
    out.update(report['configuration']['profile']['evidence']['path'] for report in (own,reviewed) if report.get('configuration'))
    return out


def assignment_view(data, assignment, base, head):
    summary = role_fit.view(assignment)
    if not base or not head or head['state']!='ACTIVE':
        return summary
    actor, session, ticket = (head[key] for key in ('owner','session','ticket'))
    work = Path(head['continuation_workspace'])
    for row in summary['roles']:
        if row['agent']!=actor or row['role'] not in ('producer','reviewer'):
            continue
        role = row['role']
        expected = assignment['roles'][role]
        run = data.get('role_runs',{}).get(role,{})
        current_model = recorded_model(base,work,actor,session,ticket)
        if current_model and row['model'] and current_model!=row['model']:
            detail = f"{actor} 当前会话使用「{current_model}」，与登记的「{row['model']}」不一致"
            row.update(model=current_model,status='MISMATCH',issues=[*row['issues'],detail])
            summary['issues'].append(detail)
        elif (row['status']=='READY' and (expected['observed'],session,ticket)!=
              (run.get('profile'),run.get('session'),run.get('ticket'))):
            row.update(status='UNKNOWN',model=current_model or row['model'])
    if summary['issues']:
        summary.update(status='MISMATCH',action='核对当前会话和任务权限，优先在已授权范围内调整分工并继续。')
    elif any(row['status']=='UNKNOWN' for row in summary['roles']):
        summary.update(status='UNKNOWN',action='用当前会话的工具与业务记录核验分工。')
    return summary


def view(data, mark, ticket, task_status, base=None, head=None):
    if not data:
        return None
    waiting = unanswered(data)
    quality = mark or {}
    phase = 'intake' if waiting else quality.get('phase','building')
    report = quality.get('review',{})
    persisted = data.get('review',{})
    assignment = fit(data)
    assigned = assignment_view(data,assignment,base,head)
    view_work = Path(head.get('continuation_workspace') or data.get('workspace')) if head else Path(data.get('workspace') or '.')
    ledger_open = []
    if isinstance(data.get('finding_ledger'), dict):
        try:
            ledger_open = finding_gate.ledger_open_ids(view_work, data)
        except (ValueError, OSError):
            ledger_open = ['LEDGER-INTEGRITY-UNVERIFIABLE']
    report_blocker_ids = [str(r.get('id')) for r in (persisted.get('blockers') or []) if isinstance(r, dict) and r.get('id')]
    has_open_blockers = bool(ledger_open) or bool(report_blocker_ids)
    if (phase=='reviewing' and assigned['status']!='MISMATCH' and ticket==persisted.get('candidate_ticket') and not persisted.get('blockers')
            and persisted.get('assignment_sha256')==role_fit.stamp(assignment) and not has_open_blockers):
        phase, report = 'verified', persisted
    labels = {'intake':'等你答复','building':'生产与自检','reviewing':'独立审核','repairing':'按审核清单返工',
              'diagnose':'同缺陷无业务进展 · 留在当前生产端诊断',
              'escalate':'第二轮仍未通过 · 联合根因诊断与第三轮集中修复',
              'converging':'收敛处理（CONVERGING）· 同批三轮未闭环，禁止第四次普通送审',
              'closure_reviewing':'独立结案复核','verified':'独立审核已通过'}
    actions = {'intake':'集中回答下列问题，Agent 会继续原任务。','building':'执行剩余事项并核验实际成品。',
               'reviewing':'审核端对照原要求一次汇总所有查实的阻断项。','repairing':'生产端逐项修复并从原入口复验。',
               'diagnose':'同一缺陷的成品与业务证据未变化：在生产端定位根因并取得可验证变化，不要只刷新日志。',
               'escalate':'第二轮仍未通过：在同一任务内先联合定位根因并冻结修复边界，再进入第三轮集中修复与独立复核。',
               'converging':'同批三轮未通过：保留原任务与工作副本继续修复、自检；第四次普通 publish --to 已被硬拒绝，只能按结构化独立结案核验（closure）提交当前候选与全部冻结判据。',
               'closure_reviewing':'独立审核端核验当前候选与全部冻结判据并记录结案回执；失败不生成普通退回轮次。',
               'verified':'准备最终成果与用户验收。'}
    if phase == 'reviewing' and quality.get('review_mode') == 'closure':
        phase = 'closure_reviewing'
    batch = normalize_batch(quality.get('batch')) or normalize_batch(data.get('batch')) or empty_batch()
    if phase=='reviewing' and quality.get('self_check',{}).get('plan_sha256')!=plan_sha(data):
        actions['reviewing']='原范围已明确修订，沿用此任务将新判据交生产端复验。'
    user_action = 'answer' if waiting else 'final' if task_status=='AWAIT_USER_REVIEW' else None
    if task_status in ('DONE','VOIDED'):
        user_action = None
    checked = len(report.get('checks',[]))
    outstanding = quality.get('blockers',[]) or quality.get('prior_blockers',[])
    if phase == 'verified' and int(batch.get('batch_round', 0)) >= MAX_BATCH_ROUNDS:
        closure = report.get('closure') if isinstance(report.get('closure'), dict) else batch.get('closure')
        if not isinstance(closure, dict) or closure.get('status') != 'passed':
            phase = 'converging'
    if phase == 'verified' and (ledger_open or (persisted.get('blockers'))):
        phase = 'repairing'
    open_ids_all = sorted(set(ledger_open) | set(report_blocker_ids) | {
        str(b.get('id')) for b in outstanding if isinstance(b, dict) and b.get('id') and phase != 'verified'})
    pb_view = None
    if base is not None:
        try:
            pb_view = finding_gate.get_budget_state(base)
        except (OSError, sqlite3.Error, RuntimeError):
            pb_view = None
    hg_view = quality.get('host_gate') or persisted.get('host_gate') or (quality.get('self_check') or {}).get('host_gate')
    host_hooks_view = None
    if isinstance(hg_view, dict):
        hg_summary = hg_view.get('summary') or {}
        hg_hosts_detail = [
            {'host': h.get('host'), 'verified': h.get('verified'), 'overall': h.get('overall'),
             'loaded': h.get('loaded'), 'invoked': h.get('invoked'),
             'trial_session_id': h.get('trial_session_id')}
            for h in (hg_view.get('hosts') or []) if isinstance(h, dict)
        ]
        host_hooks_view = {'summary': hg_summary, 'all_pass': bool(hg_view.get('all_pass')),
                           'status': 'PASS' if hg_view.get('all_pass') else 'UNVERIFIABLE',
                           'trial_session_id': hg_view.get('trial_session_id'),
                           'hosts': hg_hosts_detail,
                           'unknown_or_unverified_present': not bool(hg_view.get('all_pass'))}
    if open_ids_all and phase == 'verified':
        phase = 'repairing'
    progress_label = '待返工/未验收（存在未关闭阻断）' if (open_ids_all and phase in ('repairing', 'diagnose', 'escalate', 'converging')) else labels[phase]
    return {'phase':phase,'progress_label':progress_label,'next':actions[phase],'question_count':len(waiting),
            'questions':waiting,'coverage':{'total':len(data['plan']['items']),'checked':checked},
            'blockers':outstanding if phase in ('repairing','diagnose','escalate','converging','closure_reviewing') else [],
            'open_blocker_ids':open_ids_all, 'open_blocker_count':len(open_ids_all),
            'host_hooks':host_hooks_view, 'persistent_budget':pb_view,
            'repeat_ids':quality.get('repeat_ids',[]),'user_action':user_action,
            'batch':batch,'batch_id':batch.get('batch_id'),'batch_round':int(batch.get('batch_round', 0)),
            'max_batch_rounds':MAX_BATCH_ROUNDS,'converging':bool(batch.get('converging')) or phase == 'converging',
            'closure':batch.get('closure') or report.get('closure'),
            'review_count':report.get('review_count',quality.get('review_count',0)),
            'deferred':deferred_view(report),
            'assignment':assigned}
