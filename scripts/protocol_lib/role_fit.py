"""Check task-specific duties against configurations already observed during work."""
from dispatch_guard import identifier
from . import state


def normalize(raw, plan, evidence, previous=None):
    if not isinstance(raw, dict):
        raise ValueError('分工记录须为对象')
    review_mode = raw.get('review_mode', 'judgment')
    if review_mode not in ('judgment', 'reproducible'):
        raise ValueError('审核类型须为 judgment 或 reproducible')
    rubric = raw.get('rubric', '')
    if not isinstance(rubric, str):
        raise ValueError('填可比的本任务能力口径')
    requested = raw.get('roles', {})
    if not isinstance(requested, dict):
        raise ValueError('roles 须按职责登记')
    roles = {}
    for duty in sorted({'producer', 'reviewer', *requested}):
        identifier(duty)
        row = requested.get(duty, {})
        if not isinstance(row, dict):
            raise ValueError('分工项须为对象')
        owner = plan.get(duty) if duty in ('producer', 'reviewer') else identifier(row.get('agent'))
        if row.get('agent', owner) != owner:
            raise ValueError('分工记录与实际接力角色不一致 '+duty)
        needs = row.get('needs', [])
        if not isinstance(needs, list) or any(not isinstance(item, str) or not item.strip() for item in needs):
            raise ValueError('列出该职责实际需要的能力和权限 '+duty)
        minimum = row.get('minimum')
        if minimum is not None and (type(minimum) is not int or minimum not in (1, 2, 3) or not rubric.strip()):
            raise ValueError('能力下限须在共同口径下填 1、2 或 3 '+duty)
        before = previous['roles'].get(duty, {}) if previous else {}
        observed = row.get('observed')
        if observed is None:
            facts = before.get('observed', {})
        else:
            if not isinstance(observed, dict) or not all(isinstance(observed.get(field), str) and observed[field].strip()
                                                        for field in ('model', 'mode')):
                raise ValueError('登记实际模型和宿主模式 '+duty)
            level = observed.get('level')
            if level is not None and (type(level) is not int or level not in (1, 2, 3) or not rubric.strip()):
                raise ValueError('有共同任务口径时才给能力级别 1、2 或 3 '+duty)
            capabilities = observed.get('capabilities', {})
            if not isinstance(capabilities, dict) or any(not name.strip() or type(has) is not bool for name, has in capabilities.items()):
                raise ValueError('能力只填有当前依据的 true 或 false '+duty)
            facts = {'model':observed['model'], 'mode':observed['mode'], 'level':level,
                     'capabilities':capabilities, 'evidence':evidence(observed.get('evidence'))}
            if before.get('observed') and before['observed']['evidence']==facts['evidence'] and before['observed']!=facts:
                raise ValueError('更新模型或能力结论时登记本次可查的新依据 '+duty)
        roles[duty] = {'agent':owner, 'needs':sorted(set(needs)), 'minimum':minimum, 'observed':facts}
    assignment = {'review_mode':review_mode, 'rubric':rubric.strip(), 'roles':roles}
    if previous:
        if set(roles)!=set(previous['roles']) or any(assignment[k]!=previous[k] for k in ('review_mode', 'rubric')):
            raise ValueError('保留已登记的职责和能力口径')
        for duty,row in roles.items():
            before = previous['roles'][duty]
            if any(row[key]!=before[key] for key in ('agent', 'needs', 'minimum')):
                raise ValueError('更新实际配置时保留已议定的职责和准入条件 '+duty)
    return assignment



def update(previous, changes, evidence):
    roles = previous['roles']
    if not isinstance(changes,dict) or not changes or not set(changes)<=set(roles):
        raise ValueError('只更新已登记职责的实际配置')
    if any(not isinstance(profile,dict) for profile in changes.values()):
        raise ValueError('配置变更须附当前依据')
    request = {duty:{**row,'observed':changes.get(duty)} for duty,row in roles.items()}
    plan = {duty:roles[duty]['agent'] for duty in ('producer','reviewer')}
    return normalize({**previous,'roles':request},plan,evidence,previous)


def problems(row, profile):
    capabilities = profile.get('capabilities', {})
    missing = ['缺少已要求的能力或权限「'+need+'」' for need in row['needs'] if capabilities.get(need) is False]
    if row['minimum'] is not None and profile.get('level') is not None and profile['level'] < row['minimum']:
        missing.append('实测能力档低于本职责要求')
    return missing


def view(assignment):
    roles = assignment['roles']
    producer, reviewer = (roles[duty]['observed'] for duty in ('producer', 'reviewer'))
    review_needs_judgment = assignment['review_mode']=='judgment'
    producer_level, reviewer_level = producer.get('level'), reviewer.get('level')
    descending = review_needs_judgment and None not in (producer_level, reviewer_level) and reviewer_level < producer_level
    summary, issues = [], []
    for duty,row in roles.items():
        profile = row['observed']
        errors = problems(row,profile)
        if duty=='reviewer' and descending:
            errors.append('本轮需要专业判断。审核端已核能力低于生产端')
        unverified = (not profile or any(need not in profile['capabilities'] for need in row['needs'])
                      or row['minimum'] is not None and profile['level'] is None
                      or duty=='reviewer' and review_needs_judgment and None in (producer_level, reviewer_level))
        summary.append({'role':duty,'agent':row['agent'],'model':profile.get('model'),'mode':profile.get('mode'),
                        'level':profile.get('level'),'evidence':profile.get('evidence',{}).get('reference'),
                        'status':'MISMATCH' if errors else 'UNKNOWN' if unverified else 'READY','issues':errors})
        issues.extend(f"{row['agent']}（{duty}）{error}" for error in errors)
    action = '继续本任务。用现有证据确认待核的能力。'
    if issues:
        action = '当前端优先在已授权配置内补足对应能力，继续可独立工作。需要用户选择新配置或授权时集中说明。'
        if (descending and all(need in reviewer['capabilities'] and reviewer['capabilities'][need]
                              for need in roles['producer']['needs'])
                and all(need in producer['capabilities'] and producer['capabilities'][need]
                        for need in roles['reviewer']['needs'])
                and not problems(roles['producer'],reviewer) and not problems(roles['reviewer'],producer)):
            action = '动工前可按授权对调两端。已有产出时保留成品，由另一位具备能力的审核端接续。'
    # r18: 能力未知时给具体补核方法；审核端偏弱时给任务级警示与风险适配提示
    next_steps = []
    for row in summary:
        if row['status'] == 'UNKNOWN':
            next_steps.append(f"{row['role']}（{row['agent']}）能力等级未知：用本任务同类真实工作记录（任务名/输出/复核结论）核 1–3 级后再判是否适配")
    if descending:
        next_steps.append('审核端已核能力低于生产端：优先换用能力更强或具独立复核证据的审核端；无法更换时标注「本次独立审核降级」，高风险判断由更强端复判')
    if any('模型' in x for x in issues):
        next_steps.append('按本轮实际模型调用事件核对 model；无法取得事件时标 UNKNOWN，不凭模型名判断能力')
    return {'status':'MISMATCH' if issues else 'UNKNOWN' if any(row['status']=='UNKNOWN' for row in summary) else 'READY',
            'roles':summary,'issues':issues,'action':action,'next_steps':next_steps}


def require(assignment, *duties):
    summary = view(assignment)
    affected = [row for row in summary['roles'] if row['role'] in duties and row['status']=='MISMATCH']
    if affected:
        details = '；'.join(row['agent']+' '+ '、'.join(row['issues']) for row in affected)
        raise ValueError('分工需要调整。'+details+'。'+summary['action'])


def stamp(assignment):
    return state.sha(state.canonical({duty:assignment['roles'][duty] for duty in ('producer','reviewer')}))
