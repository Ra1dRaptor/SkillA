"""Read the declared task scope and distinguish completed checks from forecasts."""
from collections import Counter
from functools import lru_cache

from dispatch_guard import local
from . import checklist, intake, state


@lru_cache(maxsize=256)
def _inspect(root, proof, modified_ns, changed_ns, size):
    return checklist.evidence(root, proof)


def proof_status(work, row, manifest):
    proof = row['evidence']
    digest = row['evidence_digest']
    try:
        relative, line = checklist.evidence_reference(proof)
        name = local(work,relative.replace(chr(92),'/'))
        path = work / name
        attrs = path.stat()
        observed = _inspect(work, proof, attrs.st_mtime_ns, attrs.st_ctime_ns, attrs.st_size)
        if digest and digest!=observed:
            return '关闭后证据已改变'
        if manifest is not None:
            item = manifest.get(name)
            if not item:
                return '本修订缺对应证据文件'
            if item['bytes']!=attrs.st_size:
                return '证据文件大小与归档清单不符'
            fingerprint = observed if line is None else _inspect(work,name,attrs.st_mtime_ns,attrs.st_ctime_ns,attrs.st_size)
            if item['sha256']!=fingerprint:
                return '证据文件摘要与归档清单不符'
    except (OSError,ValueError,TypeError,KeyError):
        return '关闭证据缺失、空白、越界或无法读取'
    return None


def queue(work, manifest=None):
    from check_pending import parse_items
    work = work.resolve()
    path = work/'PENDING.md'
    flow_path = work/'TASK_FLOW.json'
    for name, candidate in (('PENDING.md',path),('TASK_FLOW.json',flow_path)):
        if manifest is not None and name in manifest:
            if state.file_sha(work/local(work,name))!=manifest[name]['sha256']:
                raise ValueError('归档待办或任务范围摘要已变化 '+name)
        elif manifest is not None and candidate.is_file():
            raise ValueError('归档出现未登记的待办或任务范围 '+name)
    flow = state.read_json(work/local(work,'TASK_FLOW.json')) if flow_path.is_file() else {}
    parsed = parse_items((work/local(work,'PENDING.md')).read_text('utf-8-sig')) if path.is_file() else []
    required = flow.get('required',[])
    if not isinstance(required,list) or any(not isinstance(ident,str) or not ident.strip() for ident in required):
        raise ValueError('任务必需范围格式不可核验')
    resolved = intake.verified_resolutions(work,flow) if flow.get('intake_resolutions') else set()
    required = [ident for ident in required if ident not in resolved]
    parsed = [row for row in parsed if row['id'] not in resolved]
    keys = Counter(row['id'] for row in parsed)
    invalid = len(set(required))!=len(required) or any(ident is None or count!=1 for ident,count in keys.items())
    all_rows = []
    for source in parsed:
        ident = source['id']
        dep = checklist.field(source,'依赖')
        row = {'id':ident, 'title':source['text'], 'done':source['done'],
               'criterion':checklist.field(source,'验收判据'),
               'dependencies':[] if not dep or dep=='无' else [item.strip() for item in dep.split('、') if item.strip()],
               'evidence':checklist.row_evidence(source),
               'evidence_digest':checklist.field(source,'证据摘要'),
               'next':flow.get('next',{}).get(ident), 'verified':False}
        if row['done']:
            reason = proof_status(work,row,manifest)
            if reason:
                row['evidence_issue'] = reason
            else:
                row['verified'] = True
        all_rows.append(row)
    for ident in required:
        if ident not in keys:
            all_rows.append({'id':ident,'title':ident+' · 已登记必需项，当前待办缺行','done':False,
                             'verified':False,'blocked_reason':'先恢复已登记的必需项',
                             'evidence_issue':'当前待办缺行','dependencies':[]})
    confirmed = set()
    candidates = [row for row in all_rows if row['verified']]
    while True:
        eligible = {row['id'] for row in candidates if set(row['dependencies'])<=confirmed}
        if eligible<=confirmed:
            break
        confirmed.update(eligible)
    for row in all_rows:
        if row['verified'] and row['id'] not in confirmed:
            row.update(verified=False,evidence_issue='依赖项尚无有效关闭证据')
        if not row['verified']:
            block = flow.get('blocked',{}).get(row['id'],{})
            missing = sorted(set(row['dependencies'])-confirmed)
            if block.get('reason'):
                row.update(blocked_reason=block['reason'],resume_when=block.get('resume_when'), blocker_evidence=block.get('evidence'))
            elif missing:
                row['blocked_reason'] = '等待前置项 '+ '、'.join(missing)
    scope = 'TASK_FLOW 必需项与当前待办的唯一 ID' if required else '当前 PENDING 的唯一 ID'
    if resolved:
        scope += f'（另有 {len(resolved)} 条分流回执）'
    if invalid:
        scope = '待办范围存在缺失或重复的 ID'
    return all_rows,scope,not invalid


def signature(rows):
    return state.sha(state.canonical([[row['id'],row.get('criterion'),row['verified']] for row in rows]))


def estimate(data):
    if data is None:
        return None
    if not isinstance(data,dict) or type(data.get('percent')) is not int or not 0<=data['percent']<=100:
        raise ValueError('预计完成度须为 0–100 的整数百分比')
    basis = data.get('basis')
    if not isinstance(basis,str) or not basis.strip():
        raise ValueError('预计完成度须有可解释的估算依据')
    return {'percent':data['percent'],'basis':basis.strip()}


def progress_view(rows, scope, valid, mark, current_state, phase, ticket, verified_ticket, user_feedback,
                  open_blocker_ids=None, host_hooks=None):
    """Three separate readings: production queue, independent review, and final acceptance."""
    progress = summarize(rows, scope, valid, mark)
    review = None
    if phase:
        if phase in ('repairing', 'diagnose') and current_state == 'OFFERED':
            label = '待返工 / 待领取'
        elif phase == 'reviewing':
            label = '独立审核中'
        elif phase == 'verified':
            label = '独立审核已通过'
        elif phase == 'intake':
            label = '等待用户答复'
        elif phase == 'building':
            label = '生产与自检'
        else:
            label = phase
        review = {'phase': phase, 'label': label}
    if current_state == 'DONE':
        final = '已最终验收'
    elif current_state == 'AWAIT_USER_REVIEW':
        final = '待用户终验'
    elif current_state in ('OFFERED', 'ACTIVE'):
        final = '未到终验'
    elif current_state == 'OFFER_HELD':
        final = '发行复核中'
    else:
        final = current_state
    if current_state in ('OFFERED', 'ACTIVE') and phase in ('repairing', 'diagnose'):
        progress['percent'] = None
        progress['estimated_percent'] = None
        progress['estimate_basis'] = '待返工：上一版的完成读数仅作历史，返工未领取前不再显示百分比'
        progress['stale'] = True
    # 全任务状态：生产待办覆盖 ≠ 全任务完成。生产 100% 且仍有审核阻断/终验未过时，全任务不能显示完成。
    done_flag = (current_state == 'DONE')
    blocking = bool(progress.get('blockers'))
    pct = progress.get('percent')
    if done_flag:
        task_status = '已最终验收'
    elif current_state == 'AWAIT_USER_REVIEW':
        task_status = '待用户终验'
    elif phase in ('repairing', 'diagnose', 'escalate'):
        task_status = '按审核清单返工'
    elif phase == 'reviewing':
        task_status = '独立审核中'
    elif phase == 'verified':
        task_status = '待用户终验'
    elif phase == 'intake':
        task_status = '待真实用户决定'
    elif phase == 'building' or current_state in ('OFFERED', 'ACTIVE', 'OFFER_HELD'):
        task_status = '生产中'
    else:
        task_status = '进行中'
    # 若生产覆盖度看起来是 100% 但审核仍有阻断，显式降级说明
    open_ids = sorted(set(str(x) for x in (open_blocker_ids or []) if str(x).strip()))
    if pct == 100 and blocking and not done_flag:
        task_status = '独立审核中（生产 100% 不代表全任务完成）'
    overall_pct = pct
    if not done_flag and open_ids:
        # GATE-01: open blockers>0 -> never overall 100%, never quality=verified, explicit 待返工/未验收 + exact IDs
        # (production queue `progress` legacy fields such as stale/percent=None during unclaimed repair are left untouched)
        overall_pct = min(pct if isinstance(pct, int) else 0, 99)
        task_status = '待返工/未验收'
    return {'progress': progress, 'review': review, 'final': final, 'task_state': task_status,
            'task_complete': done_flag and not open_ids, 'overall_percent': (100 if done_flag and not open_ids else overall_pct),
            'open_blocker_ids': open_ids, 'host_hooks': host_hooks}


def summarize(rows, scope, valid, mark=None):
    total = len(rows) if valid else 0
    verified = sum(row['verified'] for row in rows) if valid else 0
    percent = verified * 100 // total if total else None
    pending = total-verified
    blocked = sum(bool(row.get('blocked_reason')) for row in rows)
    awaiting = sum(bool(row.get('evidence_issue')) for row in rows)
    value = {'total':total,'verified':verified,'percent':percent,'estimated_percent':None,
             'estimate_basis':'待登记有依据的估算','estimate_at':None,'scope_basis':scope,
             'pending':pending,'blocked':blocked,'awaiting_evidence':awaiting}
    forecast = mark.get('estimate') if mark else None
    if forecast and percent is not None:
        if forecast['queue_signature']!=signature(rows):
            value['estimate_basis'] = '核验范围或已完成项已变化，等待更新估算'
        elif (forecast['percent']<percent or (pending and forecast['percent']==100)):
            value['estimate_basis'] = '旧估算与当前核验进度冲突，等待更新估算'
        else:
            value.update(estimated_percent=forecast['percent'],estimate_basis=forecast['basis'],estimate_at=mark['at'])
    return value
