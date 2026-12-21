"""Rule-37: mandatory pre-decision for concurrent sub-agents, write-set isolation, parent-only merge.

Flow for every complex task at the normal entry:
  1. Split acceptance items, dependencies and write sets from the user request.
  2. Record the current host's sub-agent capability, authorization, free slots and model credentials
     with ``--decide`` (decision=parallel|serial).  The decision is bound to the current PENDING
     task-item facts (task_id, item_id, goal, criterion, dependencies and writes); a substantive
     edit invalidates the old decision/wave/report/review and requires a new ``wave_id``.  Two or
     more independent, write-disjoint items with an available tool, authorization and at least two
     free slots MUST be parallel; a serial decision is accepted only with the matching factual
     reason code (single_task, hard_dependency, write_conflict, unauthorized, host_unavailable,
     slots_full) and evidence.  Saving tokens, credits, time or cost is never an accepted reason.
  3. ``--plan`` reserves mutually exclusive write paths under the recorded decision and enforces the
     effective slot cap min(host.max_slots, project limit, 4).  A plan larger than one wave is split
     automatically into sequential waves; strict dependencies stay in later waves, and every wave
     records its task/item/goal/criterion/dependencies/writes and remaining waves/items.
  4. ``--report`` / ``--review`` keep parent-only merge rights and verify the decision binding
     again; withdrawing a wave only closes scheduling and never authorises business writes.
     ``--observe`` validates real host start/finish events (host + tool_call_id) and records
     overlap, windows and peak.
"""
import argparse
import datetime as dt
import json
import re
import sys
import unicodedata
from pathlib import Path, PureWindowsPath

from protocol_lib import state

SCHEMA = 2
MAX_ACTIVE = 4
MAX_ITEMS = 256
MAX_PLAN_BRANCHES = 512
RESERVED = {'.protocol-state', '.git', '_work', 'pending.md', 'task_flow.json', 'contract.json', 'verify.json'}
REASON_CODES = ('single_task', 'hard_dependency', 'write_conflict', 'unauthorized', 'host_unavailable', 'slots_full')
REASON_HELP = ('single_task（只有一个可独立验收子任务）/ hard_dependency（子任务间严格依赖）/ '
               'write_conflict（写集冲突只能合并为一个写入者）/ unauthorized（未授权并发）/ '
               'host_unavailable（宿主无子 Agent 工具）/ slots_full（并发槽位已满或不足）')
# Never accept saving tokens/credits/time/cost as a reason to serialize or shrink necessary work.
SAVING_RE = re.compile(
    r'(?:省|节省|节约|少用|少花|压缩|缩减|降低|减少)\s*(?:token|tokens|积分|额度|credits?|费用|成本|时间|调用|开支)'
    r'|(?:token|tokens|积分|额度|credits?)\s*(?:不足|不够|紧张|有限|受限|嫌多|省)'
    r'|为了\s*(?:省|省钱|省时间|省积分|省token)'
    r'|性价比|成本不划算|开销太大', re.I)
UNKNOWN_VALUES = {'UNKNOWN', '未知', 'N/A', 'NA', '-'}


def required(value, label):
    if not isinstance(value, str) or not value.strip() or '\n' in value or '\r' in value:
        raise ValueError(f'{label} 缺失或格式无效')
    return value.strip()


def key(value):
    return unicodedata.normalize('NFKC', value).casefold()


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', value):
        raise ValueError('波次与分支 ID 只能包含小写英文、数字、下划线和连字符')
    if PureWindowsPath(value).is_reserved():
        raise ValueError('ID 为操作系统保留名')
    return value


def item_identifier(value):
    """Item/branch identifiers keep the original PENDING ID verbatim (including uppercase IN-*).

    Only the existing PENDING IDs or explicitly registered legacy IDs are accepted; lower-case
    aliases cannot silently replace a real PENDING identifier because decide/plan compare against
    the current PENDING rows.
    """
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,80}', value):
        raise ValueError('事项/分支 ID 须为现有字母、数字、下划线和连字符组成的编号（保留 IN-* 原始大小写）')
    if PureWindowsPath(value).is_reserved():
        raise ValueError('ID 为操作系统保留名')
    return value


def local(root, value, *, destination=False):
    """Require ordinary project-relative names on both Windows and POSIX."""
    raw = required(value, '路径').replace('\\', '/')
    parts = raw.split('/')
    if raw != value.replace('\\', '/') or PureWindowsPath(raw).drive:
        raise ValueError('仅支持当前工作区的规范相对路径')
    root = state.logical_path(root)
    child = root
    for part in parts:
        if (not part or part in {'.', '..'} or part.endswith((' ', '.')) or PureWindowsPath(part).is_reserved()
                or re.search(r'[\x00-\x1f:*?"<>|]', part)):
            raise ValueError('路径含不稳定的别名或非普通路径')
        child /= part
        physical = state.native_path(child)
        if physical.is_symlink() or (hasattr(physical, 'is_junction') and physical.is_junction()):
            raise ValueError('分支路径含链接，请使用真实文件的规范位置')
    resolved = state.logical_path(state.native_path(child).resolve())
    if not resolved.is_relative_to(root) or resolved == root:
        raise ValueError('路径越出本项目')
    rel = resolved.relative_to(root).as_posix()
    if destination and key(rel.split('/')[0]) in RESERVED:
        raise ValueError('分支只能提交业务候选，状态与合并由父级持有')
    file = state.native_path(resolved)
    if file.is_file() and file.stat().st_nlink > 1:
        raise ValueError('路径有硬链接别名，请先确定唯一受管位置')
    return rel


def conflicts(a, b):
    a, b = key(a), key(b)
    return a == b or a.startswith(b + '/') or b.startswith(a + '/')


def fingerprint(root, name):
    p = root / local(root, name)
    if p.is_file():
        return state.file_sha(p)
    if p.is_dir():
        return 'dir:' + state.inventory(p)
    if p.exists():
        raise ValueError('只允许普通文件或目录')
    return None


def source_hashes(root, paths):
    if not isinstance(paths, list) or not paths:
        raise ValueError('父级须指定核对的原件集合')
    result = {}
    for value in paths:
        rel = local(root, value)
        path = root / rel
        if not path.is_file() or not path.stat().st_size:
            raise ValueError('缺少可复核的原件或证据 ' + rel)
        result[rel] = state.file_sha(path)
    return result


def current_task(root):
    return required(state.read_json(root / 'TASK_FLOW.json')['task_id'], '任务 ID')


def identity(data, task_id):
    if data.get('task_id') != task_id:
        raise ValueError('任务 ID 与当前项目不一致')
    return identifier(data.get('wave_id'))


def load(root):
    path = root / '.protocol-state/dispatch.json'
    if not path.exists():
        return {'schema': SCHEMA, 'waves': {}, 'decisions': {}, 'observations': {}}
    ledger = state.read_json(path)
    if not isinstance(ledger, dict) or ledger.get('schema') not in (1, SCHEMA) or not isinstance(ledger.get('waves'), dict):
        raise ValueError('无法识别派遣记录')
    if ledger.get('schema') == 1:
        ledger = {'schema': SCHEMA, 'waves': ledger['waves'], 'decisions': {}, 'observations': {}}
    ledger.setdefault('decisions', {})
    ledger.setdefault('observations', {})
    if not isinstance(ledger['decisions'], dict) or not isinstance(ledger['observations'], dict):
        raise ValueError('无法识别并发判定或观测记录')
    return ledger


def active(ledger):
    """Waves that currently occupy concurrency slots (queued later waves do not)."""
    for wave in ledger['waves'].values():
        if not wave.get('review') and not wave.get('queued'):
            yield wave


def expired(wave):
    start = dt.datetime.fromisoformat(wave['created'])
    return (dt.datetime.now(dt.timezone.utc) - start).total_seconds() >= wave['timeout_s']


def slot_usage(ledger):
    return sum(len(wave['branches']) for wave in active(ledger))


def status(root, ledger=None):
    ledger = load(root) if ledger is None else ledger
    waves = []
    pending = 0
    for wave in ledger['waves'].values():
        if wave.get('review'):
            continue
        waiting = sorted(set(wave['branches']) - set(wave['reports']))
        if wave.get('queued'):
            state_name = 'QUEUED'
        else:
            pending += len(waiting)
            state_name = 'AWAIT_PARENT_REVIEW' if not waiting else (
                'SUSPENDED_CHECK_HOST' if expired(wave) else 'RESERVED')
        waves.append({'wave_id': wave['wave_id'], 'waiting': waiting, 'state': state_name})
    return {'open_waves': waves, 'reserved': pending, 'max_children': MAX_ACTIVE,
            'slots_in_use': slot_usage(ledger)}


def _item_list(root, raw):
    if not isinstance(raw, list) or not raw or len(raw) > MAX_ITEMS:
        raise ValueError(f'须先拆分验收项 items（1 至 {MAX_ITEMS} 项）')
    items, seen = [], set()
    for row in raw:
        if not isinstance(row, dict):
            raise ValueError('items 每项须为对象')
        iid = item_identifier(row.get('id'))
        if iid in seen:
            raise ValueError('子项编号重复 ' + iid)
        seen.add(iid)
        criterion = required(row.get('criterion'), '子项验收判据')
        if not isinstance(row.get('writes'), list):
            raise ValueError('子项 ' + iid + ' 缺写路径数组，只读请给 []')
        writes = [local(root, value, destination=True) for value in row['writes']]
        deps = row.get('depends_on', [])
        if not isinstance(deps, list) or not all(isinstance(d, str) and d.strip() for d in deps):
            raise ValueError('depends_on 须为子项 ID 数组')
        goal = row.get('goal')
        if goal is not None and (not isinstance(goal, str) or not goal.strip()):
            raise ValueError('子项 ' + iid + ' 的目标须为非空文本')
        items.append({'id': iid, 'goal': goal.strip() if isinstance(goal, str) else None,
                      'criterion': criterion, 'writes': sorted(writes),
                      'depends_on': sorted(set(d.strip() for d in deps))})
    ids = {it['id'] for it in items}
    for it in items:
        for dep in it['depends_on']:
            if dep not in ids or dep == it['id']:
                raise ValueError('子项 ' + it['id'] + ' 的依赖须指向其他已登记子项')
    # acyclic check (Kahn)
    indeg = {it['id']: len(it['depends_on']) for it in items}
    ready = [i for i, n in indeg.items() if n == 0]
    seen_order = 0
    while ready:
        cur = ready.pop()
        seen_order += 1
        for it in items:
            if cur in it['depends_on']:
                indeg[it['id']] -= 1
                if indeg[it['id']] == 0:
                    ready.append(it['id'])
    if seen_order != len(items):
        raise ValueError('子项依赖存在循环')
    return items


def _split_values(raw):
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(value).strip() for value in raw if str(value).strip()]
    text = str(raw).strip()
    if not text or text in ('无', '[]'):
        return []
    if text.startswith('['):
        value = json.loads(text)
        if not isinstance(value, list):
            raise ValueError('待办写集须为数组')
        return [str(item).strip() for item in value if str(item).strip()]
    return [part.strip() for part in re.split(r'[、,，;；\n]+', text) if part.strip()]


def task_items(root):
    """Canonical current task items from PENDING (id, goal, criterion, dependencies, writes)."""
    pending = root / 'PENDING.md'
    if not pending.is_file():
        return {}
    from check_pending import parse_items
    from protocol_lib import checklist
    result = {}
    for row in parse_items(pending.read_text('utf-8-sig')):
        ident = row.get('id')
        if not ident:
            first = (row.get('text') or '').split()
            if first and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,80}', first[0]):
                ident = first[0]
        if not ident or ident in result:
            raise ValueError('待办 ID 缺失或重复，无法绑定并发判定')
        writes = None
        writes_explicit = False
        for name in ('写集', '写入路径', '写入', '写路径'):
            value = checklist.field(row, name)
            if value is not None:
                writes = value
                writes_explicit = True
                break
        result[ident] = {'id': ident, 'goal': row.get('text', ''),
                         'criterion': checklist.field(row, '验收判据'),
                         'depends_on': sorted(set(checklist.dependencies(row))),
                         'writes': sorted(local(root, value, destination=True)
                                          for value in _split_values(writes)),
                         'writes_explicit': writes_explicit,
                         'done': bool(row.get('done'))}
    return result


def item_definition(item):
    return {'id': item['id'], 'goal': item.get('goal'), 'criterion': item['criterion'],
            'writes': sorted(item['writes']), 'depends_on': sorted(item['depends_on'])}


def items_fingerprint(items):
    return state.sha(state.canonical([item_definition(item) for item in items]))


def task_binding(root, items):
    """Bind a decision to the exact current PENDING definition of every declared item."""
    rows = task_items(root)
    bound = {}
    for item in items:
        row = rows.get(item['id'])
        bound[item['id']] = {'fingerprint': state.sha(state.canonical(row)) if row is not None else None,
                             'snapshot': row}
    return {'schema': 2, 'task_id': current_task(root), 'items_fingerprint': items_fingerprint(items),
            'task_items': bound}


def bind_decision_items(root, items):
    """Require every declared decision item to equal the current PENDING row (strict facts)."""
    rows = task_items(root)
    if not rows:
        raise ValueError('当前项目缺少 PENDING.md 任务事实，无法绑定并发判定')
    for item in items:
        ident = item['id']
        row = rows.get(ident)
        if row is None:
            raise ValueError('事项 ' + ident + ' 不在当前 PENDING 中（保留原始编号；不得使用小写别名或未登记编号）')
        if item.get('goal') is not None and item['goal'] != row.get('goal'):
            raise ValueError('事项 ' + ident + ' 的目标与当前 PENDING 不一致')
        item['goal'] = row.get('goal')
        if row.get('criterion') is None or item['criterion'] != row['criterion']:
            raise ValueError('事项 ' + ident + ' 的验收判据与当前 PENDING 不一致')
        if sorted(item['depends_on']) != sorted(row['depends_on']):
            raise ValueError('事项 ' + ident + ' 的依赖与当前 PENDING 不一致')
        if row.get('writes_explicit') and sorted(item['writes']) != sorted(row['writes']):
            raise ValueError('事项 ' + ident + ' 的写集与当前 PENDING 不一致（明确只读须为 []）')
    return items


def binding_problem(root, decision, ids=None):
    """Return a reason when a recorded decision no longer matches current task items."""
    items = decision.get('items') or []
    recorded = decision.get('task_binding')
    if not isinstance(recorded, dict) or recorded.get('schema') != 2:
        return '判定记录缺当前任务项指纹（旧判定不能覆盖当前待办）'
    if recorded.get('task_id') != current_task(root):
        return '判定记录的 task_id 与当前项目不一致'
    if recorded.get('items_fingerprint') != items_fingerprint(items):
        return '判定记录的项目定义摘要已变化'
    rows = task_items(root)
    if not rows:
        return '缺少当前 PENDING 任务事实'
    current = task_binding(root, items)
    declared = {it['id']: it for it in items}
    selected = list(ids) if ids is not None else [item['id'] for item in items]
    for ident in selected:
        rec = recorded.get('task_items', {}).get(ident)
        cur = current['task_items'].get(ident)
        if rec is None or cur is None:
            return '待办 ' + str(ident) + ' 缺当前判定指纹或不在当前 PENDING 中'
        if rec.get('fingerprint') != cur.get('fingerprint'):
            snap = rec.get('snapshot') or {}
            now = cur.get('snapshot') or {}
            if not now:
                return '待办 ' + str(ident) + ' 已不在当前 PENDING 中'
            for field, label in (('goal', '目标'), ('criterion', '验收判据'),
                                 ('depends_on', '依赖'), ('writes', '写集')):
                if snap.get(field) != now.get(field):
                    return '待办 ' + str(ident) + ' 的' + label + '已变化（与判定记录不一致）'
            return '待办 ' + str(ident) + ' 与判定记录不一致'
        row = cur.get('snapshot') or {}
        item = declared.get(ident)
        if not row or item is None:
            return '待办 ' + str(ident) + ' 缺当前 PENDING 事实'
        if item.get('goal') is not None and item.get('goal') != row.get('goal'):
            return '待办 ' + str(ident) + ' 的目标与当前 PENDING 不一致'
        if item.get('criterion') != row.get('criterion'):
            return '待办 ' + str(ident) + ' 的验收判据与当前 PENDING 不一致'
        if sorted(item.get('depends_on') or []) != sorted(row.get('depends_on') or []):
            return '待办 ' + str(ident) + ' 的依赖与当前 PENDING 不一致'
        if row.get('writes_explicit') and sorted(item.get('writes') or []) != sorted(row.get('writes') or []):
            return '待办 ' + str(ident) + ' 的写集与当前 PENDING 不一致'
    return None


def _host_block(data):
    host = data.get('host')
    if not isinstance(host, dict):
        raise ValueError('缺 host 登记：platform / subagent_tool / available / max_slots / evidence')
    platform = required(host.get('platform'), 'host.platform')
    tool = required(host.get('subagent_tool'), 'host.subagent_tool')
    available = host.get('available')
    if type(available) is not bool:
        raise ValueError('host.available 须为布尔值')
    slots = host.get('max_slots')
    if type(slots) is not int or not 0 <= slots <= 16:
        raise ValueError('host.max_slots 须为 0 至 16 的整数')
    if available and slots < 1:
        raise ValueError('宿主声明有子 Agent 工具但 max_slots < 1，请如实登记 available=false')
    evidence = host.get('evidence')
    if not isinstance(evidence, list) or not evidence or not all(isinstance(x, str) and x.strip() for x in evidence):
        raise ValueError('host.evidence 须为非空证据引用数组（宿主工具清单/会话事件等）')
    return {'platform': platform, 'subagent_tool': tool, 'available': available,
            'max_slots': min(slots, MAX_ACTIVE), 'declared_slots': slots,
            'evidence': [x.strip() for x in evidence]}


def _model_block(data):
    model = data.get('model')
    if not isinstance(model, dict):
        raise ValueError('缺 model 凭据登记：name / tier / evidence / verify')
    name = required(model.get('name'), '模型名称（未知写 UNKNOWN）')
    tier = required(model.get('tier'), '模型档位（未知写 UNKNOWN）')
    evidence = model.get('evidence', [])
    if not isinstance(evidence, list) or not all(isinstance(x, str) and x.strip() for x in evidence):
        raise ValueError('model.evidence 须为字符串数组')
    verify = model.get('verify', '')
    if not isinstance(verify, str):
        raise ValueError('model.verify 须为文本')
    name_unknown = name.upper() in UNKNOWN_VALUES
    tier_unknown = tier.upper() in UNKNOWN_VALUES
    unknown = name_unknown or tier_unknown
    if not evidence and not (name_unknown and tier_unknown):
        raise ValueError('模型名称或档位缺少当前宿主证据：无 evidence 时必须将 name 与 tier 都登记为 UNKNOWN 并填写可执行 verify 方法')
    if unknown and not verify.strip():
        raise ValueError('模型名称或档位未知时必须如实登记 UNKNOWN 并给实际核验方法 model.verify')
    if 'unknown' in model and model.get('unknown') is not unknown:
        raise ValueError('model.unknown 与名称/档位/证据事实不一致；无证据不得写 unknown=false')
    claimed_highest = ('最高' in name + tier) or ('highest' in (name + tier).lower()) or ('max' in tier.lower())
    if claimed_highest and not evidence:
        raise ValueError('声称最高档必须附宿主模型凭据 model.evidence，不能自报')
    return {'name': name, 'tier': tier, 'evidence': [x.strip() for x in evidence],
            'verify': verify.strip(), 'unknown': unknown}


def _auth_block(data):
    auth = data.get('authorization')
    if not isinstance(auth, dict):
        raise ValueError('缺 authorization 登记：parallel / source')
    if type(auth.get('parallel')) is not bool:
        raise ValueError('authorization.parallel 须为布尔值')
    source = required(auth.get('source'), '授权来源')
    evidence = auth.get('evidence', [])
    if not isinstance(evidence, list) or not all(isinstance(x, str) and x.strip() for x in evidence):
        raise ValueError('authorization.evidence 须为字符串数组')
    return {'parallel': auth['parallel'], 'source': source, 'evidence': [x.strip() for x in evidence]}


def independent_pairs(items):
    """Return (first_disjoint_pair, conflicting_pairs) among items with no pending dependency."""
    ready = [it for it in items if not it['depends_on']]
    first, clashes = None, []
    for i in range(len(ready)):
        for j in range(i + 1, len(ready)):
            clash = any(conflicts(w1, w2) for w1 in ready[i]['writes'] for w2 in ready[j]['writes'])
            if clash:
                clashes.append([ready[i]['id'], ready[j]['id']])
            elif first is None:
                first = [ready[i]['id'], ready[j]['id']]
    return first, clashes


def decide(root, ledger, data):
    task_id = current_task(root)
    wid = identity(data, task_id)
    request_hash = state.sha(state.canonical(data))
    existing = ledger['decisions'].get(wid)
    if existing and existing['request_hash'] != request_hash:
        raise ValueError('该波次已登记不同的并发判定，请另开波次编号')
    try:
        items = bind_decision_items(root, _item_list(root, data.get('items')))
    except ValueError as exc:
        raise ValueError('并发判定已失效，不能登记或复用旧判定：' + str(exc))
    if existing:
        problem = binding_problem(root, existing)
        if problem:
            raise ValueError('旧并发判定已失效，不能复用当前波次：' + problem + '；请使用新 wave_id 重新 --decide')
        return {'state': 'ALREADY_DECIDED', 'wave_id': wid, 'decision': existing['decision'],
                'reason_code': existing.get('reason_code'), 'facts': existing['facts']}
    host = _host_block(data)
    model = _model_block(data)
    auth = _auth_block(data)
    decision = data.get('decision')
    if decision not in ('parallel', 'serial'):
        raise ValueError('decision 须为 parallel 或 serial')
    evidence = data.get('evidence', [])
    if not isinstance(evidence, list) or not all(isinstance(x, str) and x.strip() for x in evidence):
        raise ValueError('evidence 须为字符串数组')
    pair, clashes = independent_pairs(items)
    has_dep = any(it['depends_on'] for it in items)
    slots_eff = host['max_slots']
    busy = slot_usage(ledger)
    free_slots = max(0, slots_eff - busy) if host['available'] else 0
    facts = {'item_count': len(items), 'has_dependencies': has_dep,
             'has_parallel_pair': pair is not None, 'parallel_pair': pair,
             'write_conflicts': clashes, 'host_available': host['available'],
             'authorized': auth['parallel'], 'slots_effective': slots_eff,
             'slots_in_use': busy, 'free_slots': free_slots}
    reason_code, reason = None, None
    if decision == 'parallel':
        if data.get('reason_code') not in (None, '', 'none'):
            raise ValueError('并行判定不需要串行原因 reason_code')
        if pair is None:
            raise ValueError('并行判定被拒：没有两个独立（无依赖）且写集互斥的子任务；请按事实串行并记录原因')
        if not host['available']:
            raise ValueError('并行判定被拒：宿主无可用子 Agent 工具，请串行并登记 host_unavailable')
        if not auth['parallel']:
            raise ValueError('并行判定被拒：当前未授权并发，请串行并登记 unauthorized')
        if slots_eff < 2 or free_slots < 2:
            raise ValueError('并行判定被拒：并发槽位不足（有效 %s / 空闲 %s），请等待回收或登记 slots_full 串行' % (slots_eff, free_slots))
        state_name = 'PARALLEL_GO'
    else:
        reason_code = data.get('reason_code')
        if reason_code not in REASON_CODES:
            raise ValueError('串行必须给合法 reason_code：' + REASON_HELP)
        reason = required(data.get('reason'), '串行实际理由')
        if SAVING_RE.search(reason + ' ' + json.dumps(data.get('evidence', []), ensure_ascii=False)):
            raise ValueError('无理由串行被拒：不得以节省 token/积分/额度/时间/费用作为串行或缩减必要工作的理由')
        if not evidence:
            raise ValueError('串行须给实际证据 evidence（至少一项可核事实或文件）')
        if not host['available']:
            expected = {'host_unavailable'}
        elif slots_eff < 2 or free_slots < 2:
            expected = {'slots_full', 'host_unavailable'}
        elif not auth['parallel']:
            expected = {'unauthorized'}
        elif pair is not None:
            raise ValueError('无理由串行被拒：检测到独立且写集互斥的子任务 ' + '、'.join(pair) +
                             '，宿主可用、已授权且有至少 2 个空闲槽位；必须主动并发，不得等用户提醒')
        elif len(items) == 1:
            expected = {'single_task'}
        elif has_dep:
            expected = {'hard_dependency'}
        elif clashes:
            expected = {'write_conflict'}
        else:
            expected = {'single_task'}
        if reason_code not in expected:
            raise ValueError('串行理由与任务事实不符：当前事实对应 ' + '/'.join(sorted(expected)) +
                             '，登记的是 ' + reason_code)
        state_name = 'SERIAL_OK'
    record = {'task_id': task_id, 'wave_id': wid, 'at': state.stamp(), 'parent': data.get('parent'),
              'items': items, 'host': host, 'model': model, 'authorization': auth,
              'decision': decision, 'reason_code': reason_code, 'reason': reason,
              'evidence': [x.strip() for x in evidence], 'facts': facts,
              'request_hash': request_hash, 'state': state_name,
              'task_binding': task_binding(root, items)}
    ledger['decisions'][wid] = record
    return {'state': state_name, 'wave_id': wid, 'decision': decision, 'reason_code': reason_code,
            'facts': facts, 'host': host, 'model': model,
            'next': ('按 --plan 登记分支并派出并发子 Agent（父级继续独立事项）' if decision == 'parallel'
                     else '按串行原因继续执行并保留 evidence')}


def _wave_decision(ledger, wave):
    return ledger['decisions'].get(wave.get('decision_id') or wave.get('wave_id'))


def accepted_dependencies(root, ledger):
    """Items accepted by a parent review that still matches the CURRENT task facts.

    A review made before a substantive PENDING revision (or any wave whose decision binding is
    stale) can no longer satisfy a new downstream dependency.
    """
    result = set()
    for wave in ledger['waves'].values():
        rv = wave.get('review') or {}
        if rv.get('state') != 'REVIEWED':
            continue
        dec = _wave_decision(ledger, wave)
        if dec is None or binding_problem(root, dec):
            continue
        for bid, rec in (wave.get('reports') or {}).items():
            if rec.get('met'):
                result.add(bid)
    return result


def activate_next(ledger, wave):
    """After a wave is accepted, make the next queued wave of the same plan launchable."""
    wids = wave.get('planned_waves') or []
    if not wave.get('group') or not wids:
        return
    try:
        idx = wids.index(wave['wave_id'])
    except ValueError:
        return
    if idx + 1 < len(wids):
        nxt = ledger['waves'].get(wids[idx + 1])
        if nxt and not nxt.get('review'):
            nxt['queued'] = False


def reserve(root, ledger, data):
    task_id = current_task(root)
    wid = identity(data, task_id)
    request_hash = state.sha(state.canonical(data))
    existing = ledger['waves'].get(wid)
    if existing:
        if existing['request_hash'] != request_hash or existing.get('review'):
            raise ValueError('波次编号已用，请为新派遣分配新编号')
        decision = _wave_decision(ledger, existing)
        if not decision:
            raise ValueError('波次缺对应并发判定，不能复用')
        problem = binding_problem(root, decision)
        if problem:
            raise ValueError('已登记波次已失效：' + problem + '；请使用新 wave_id 重新 --decide')
        check_parent(root, existing)
        return {'state': 'ALREADY_RESERVED', 'wave_id': wid, 'launch': False}
    decision_id = data.get('decision_id', wid)
    if not isinstance(decision_id, str) or not decision_id.strip():
        raise ValueError('decision_id 须为已登记的并发判定编号')
    decision_id = identifier(decision_id)
    decision = ledger['decisions'].get(decision_id)
    if not decision:
        raise ValueError('缺前置并发判定：先执行 dispatch_guard.py --decide 登记验收项/依赖/写集、宿主子 Agent 工具、授权、槽位与模型凭据')
    problem = binding_problem(root, decision)
    if problem:
        raise ValueError('前置并发判定已失效：' + problem + '；请使用新 wave_id 重新 --decide，不能复用旧 decision/wave')
    parent = required(data.get('parent'), '唯一合入者')
    branches = data.get('branches')
    if not isinstance(branches, list) or not branches:
        raise ValueError('没有待派遣的分支')
    if len(branches) > MAX_PLAN_BRANCHES:
        raise ValueError('单次派遣分支过多')
    requested_cap = data.get('limit', MAX_ACTIVE)
    timeout = data.get('timeout_s', 600)
    if type(requested_cap) is not int or not 1 <= requested_cap <= MAX_ACTIVE:
        raise ValueError('并发上限为 1 至 4')
    if type(timeout) is not int or timeout < 1:
        raise ValueError('超时为正整数秒')
    if decision['decision'] == 'serial' and len(branches) > 1:
        raise ValueError('前置判定为串行（' + str(decision.get('reason_code')) + '），不得并行派遣多支；事实变化请重新 --decide')
    if decision['decision'] == 'parallel':
        if data.get('single_reason'):
            raise ValueError('并行判定不得用 single_reason 降级为单支；若任务事实已变为可串行，请先按六类事实重新 --decide')
        if len(branches) < 2:
            raise ValueError('并发判定至少派遣两支当前可运行且写集互斥的分支；实际只能派一支时必须按真实事实重新 --decide 为 serial')
        if SAVING_RE.search(json.dumps(data, ensure_ascii=False)):
            raise ValueError('不得以节省 token/积分/额度/时间/费用或成本为由降级并发或缩减必要测试与取证')
    host = decision['host']
    slot_cap = min(requested_cap, host['max_slots'], MAX_ACTIVE)
    if not host['available'] or slot_cap < 1:
        raise ValueError('宿主无可用子 Agent 槽位，不能派遣分支')
    others = list(active(ledger))
    if any(w['parent'] != parent or w['task_id'] != task_id for w in others):
        raise ValueError('本项目已有另一父级持有未回收分支')
    if len(branches) == 1 and not others:
        required(data.get('single_reason'), '仅派一支的独立理由')
    sources = source_hashes(root, data.get('sources'))
    existing_branches = [b for wave in others for b in wave['branches'].values()]
    claims = [name for b in existing_branches for name in b['writes']]
    questions = {key(b['question']) for b in existing_branches}
    dec_items = {item['id']: item for item in decision['items']}
    accepted_known = accepted_dependencies(root, ledger)
    parsed = []
    seen_ids = set()
    for b in branches:
        if not isinstance(b, dict):
            raise ValueError('分支须为对象')
        bid = item_identifier(b.get('id'))
        if bid in seen_ids:
            raise ValueError('分支编号重复 ' + bid)
        seen_ids.add(bid)
        question = required(b.get('question'), '问题')
        criterion = required(b.get('criterion'), '验收判据')
        if key(question) in questions:
            raise ValueError('同一问题重复派遣')
        if bid not in dec_items:
            raise ValueError('分支 ' + bid + ' 未在前置并发判定的 items 中登记')
        item = dec_items[bid]
        if criterion != item['criterion']:
            raise ValueError('分支 ' + bid + ' 的验收判据与前置判定/当前待办不一致，请重新 --decide')
        if not isinstance(b.get('writes'), list):
            raise ValueError('缺写路径数组，只读请给 []')
        writes = sorted(local(root, value, destination=True) for value in b['writes'])
        if writes != sorted(item['writes']):
            raise ValueError('分支 ' + bid + ' 的写集与前置判定/当前待办不一致（明确只读须为 []），请重新 --decide')
        for rel in writes:
            if any(conflicts(rel, p) for p in claims):
                raise ValueError('写路径重叠 ' + rel)
        claims.extend(writes)
        questions.add(key(question))
        parsed.append({'id': bid, 'question': question, 'criterion': criterion, 'writes': writes,
                       'goal': item.get('goal'), 'depends_on': list(item.get('depends_on') or [])})
    # Split into legal waves of at most slot_cap branches.  Dependencies must be accepted already or
    # placed in an EARLIER wave, never the same wave.
    if len(parsed) <= slot_cap:
        unmet = [(b['id'], [d for d in b['depends_on'] if d not in accepted_known])
                 for b in parsed if any(d not in accepted_known for d in b['depends_on'])]
        if unmet:
            bid, deps = unmet[0]
            raise ValueError('分支 ' + bid + ' 的依赖 ' + '、'.join(deps) +
                             ' 尚未经父级复核验收，必须留在后续波次，不能进入当前波次')
        chunks = [parsed]
    else:
        remaining = list(parsed)
        accepted_now = set(accepted_known)
        chunks = []
        while remaining:
            ready_now = [b for b in remaining if all(d in accepted_now for d in b['depends_on'])]
            if not ready_now:
                b = remaining[0]
                unmet = [d for d in b['depends_on'] if d not in accepted_now]
                raise ValueError('分支 ' + b['id'] + ' 的依赖 ' + '、'.join(unmet) +
                                 ' 尚未经父级复核验收，不能进入当前波次或后续排程')
            chunk = ready_now[:slot_cap]
            chunks.append(chunk)
            accepted_now |= {b['id'] for b in chunk}
            done_ids = {b['id'] for b in chunk}
            remaining = [b for b in remaining if b['id'] not in done_ids]
    if status(root, ledger)['reserved'] + len(chunks[0]) > slot_cap:
        raise ValueError('未返回的分支加本次申请超过有效并发槽位 %d' % slot_cap)
    wids = [wid]
    for index in range(2, len(chunks) + 1):
        candidate = f'{wid}-{index}'
        identifier(candidate)
        if candidate in ledger['waves'] or candidate in ledger['decisions']:
            raise ValueError('分波编号已被占用 ' + candidate + '，请改用新波次编号')
        wids.append(candidate)
    request_hashes = {wid: request_hash}
    for w in wids[1:]:
        request_hashes[w] = state.sha(state.canonical([request_hash, w]))
    placed = set()
    first_branches = None
    for index, (chunk, wave_id) in enumerate(zip(chunks, wids), 1):
        chunk_ids = {b['id'] for b in chunk}
        accepted_map = {}
        targets = {}
        for b in chunk:
            rel_writes = list(b['writes'])
            staging = f'_work/{wave_id}/{b["id"]}' if rel_writes else None
            if staging and (root / local(root, staging)).exists():
                raise ValueError('候选目录已经占用，请改用新波次')
            accepted_map[b['id']] = {'question': b['question'], 'criterion': b['criterion'],
                                     'writes': rel_writes, 'staging': staging, 'item_id': b['id'],
                                     'goal': b.get('goal'), 'depends_on': list(b['depends_on']),
                                     'wave_id': wave_id}
            for rel in rel_writes:
                targets[rel] = fingerprint(root, rel)
        placed_so_far = placed | chunk_ids
        remaining_items = [it['id'] for it in decision['items']
                           if it['id'] not in placed_so_far]
        wave = {'task_id': task_id, 'wave_id': wave_id, 'parent': parent, 'sources': sources,
                'targets': targets, 'request_hash': request_hashes[wave_id], 'limit': slot_cap,
                'timeout_s': timeout, 'created': state.stamp(), 'branches': accepted_map,
                'reports': {}, 'decision': decision_id, 'decision_id': decision_id,
                'host': host, 'model': decision['model'],
                'group': wid, 'wave_index': index, 'wave_total': len(wids), 'planned_waves': list(wids),
                'queued': index > 1, 'queued_after': wids[index - 2] if index > 1 else None,
                'remaining_waves': list(wids[index:]), 'remaining_items': remaining_items,
                'total_items': len(decision['items'])}
        ledger['waves'][wave_id] = wave
        placed |= chunk_ids
        if index == 1:
            first_branches = accepted_map
    result = {'state': 'RESERVED', 'wave_id': wid, 'launch': True, 'branches': first_branches,
              'slots_effective': slot_cap, 'observed_parallelism': 'UNVERIFIABLE',
              'planned_waves': list(wids), 'queued_waves': list(wids[1:]),
              'remaining_waves': list(wids[1:]),
              'remaining_items': list(ledger['waves'][wid]['remaining_items']),
              'wave_index': 1, 'wave_total': len(wids)}
    return result


def check_parent(root, wave):
    if source_hashes(root, list(wave['sources'])) != wave['sources']:
        raise ValueError('父级原件已变化，请重新读取并派发新修订')
    for target, original in wave['targets'].items():
        if fingerprint(root, target) != original:
            raise ValueError('父级写目标已变化，请重读后重新合并 ' + target)


def staged(root, branch):
    if not branch['staging']:
        return {}
    prefix = local(root, branch['staging'])
    folder = root / prefix
    if not folder.exists():
        return {}
    result = {}
    for item in sorted(folder.rglob('*')):
        path = local(root, item.relative_to(root).as_posix())
        if item.is_file():
            rel = item.relative_to(folder).as_posix()
            if not any(rel == allowed or rel.startswith(allowed + '/') for allowed in branch['writes']):
                raise ValueError('候选含未登记的写入路径 ' + rel)
            result[path] = state.file_sha(item)
    return result


def report(root, wave, data, ledger=None):
    if ledger is not None:
        decision = _wave_decision(ledger, wave)
        if decision is None:
            raise ValueError('波次缺对应并发判定，不能回报')
        problem = binding_problem(root, decision)
        if problem:
            raise ValueError('并发判定已失效，旧波次不能继续回报或用于当前验收：' + problem +
                             '；请使用新 wave_id 重新 --decide')
        if wave.get('queued'):
            prev = ledger['waves'].get(wave.get('queued_after'))
            if not prev or (prev.get('review') or {}).get('state') != 'REVIEWED':
                raise ValueError('前序波次 ' + str(wave.get('queued_after')) +
                                 ' 尚未完成父级复核，当前排队波次不能回报')
    bid = item_identifier(data.get('branch_id'))
    if bid not in wave['branches']:
        raise ValueError('分支不在该波次中：' + bid)
    branch = wave['branches'][bid]
    if expired(wave) and bid not in wave['reports']:
        raise ValueError('超时分支已挂起，请核实宿主状态并重新派遣')
    if ledger is not None and branch.get('depends_on'):
        ok = accepted_dependencies(root, ledger)
        unmet = [d for d in branch['depends_on'] if d not in ok]
        if unmet:
            raise ValueError('分支 ' + bid + ' 的依赖 ' + '、'.join(unmet) +
                             ' 尚未经当前有效的父级复核验收，不能回报')
    claim = required(data.get('conclusion'), '结论')
    if type(data.get('met')) is not bool:
        raise ValueError('缺判据是否达成的布尔值')
    evidence = source_hashes(root, data.get('evidence'))
    files = staged(root, branch)
    if data['met']:
        for name in branch['writes']:
            expected = branch['staging'] + '/' + name
            if not any(p == expected or p.startswith(expected + '/') for p in files):
                raise ValueError('声明写入分支达标但缺少隔离候选 ' + name)
    record = {'conclusion': claim, 'met': data['met'], 'evidence': evidence, 'files': files}
    if bid in wave['reports'] and wave['reports'][bid] != record:
        raise ValueError('分支已有不同回报，请保留旧记录并另开修订')
    wave['reports'][bid] = record
    return {'state': 'AWAIT_PARENT_REVIEW', 'branch_id': bid, 'wave_id': wave['wave_id']}


def review(root, wave, data, ledger=None):
    if data.get('parent') != wave['parent']:
        raise ValueError('当前提交者与登记父级不符')
    decision = data.get('decision')
    note = required(data.get('note'), '父复核或收回原因')
    if decision == 'withdraw':
        event = required(data.get('host_event'), '宿主已停止分支的事件或未派发的观察编号')
        receipt = {'state': 'WITHDRAWN', 'note': note, 'host_event': event}
    elif decision == 'accept':
        dec = _wave_decision(ledger, wave) if ledger is not None else None
        if ledger is not None:
            if dec is None:
                raise ValueError('波次缺对应并发判定，不能通过父级复核')
            problem = binding_problem(root, dec)
            if problem:
                raise ValueError('波次所属并发判定已失效（当前待办目标/验收判据/依赖/写集已修订），旧回报不能通过父级复核：' + problem)
            if wave.get('queued'):
                prev = ledger['waves'].get(wave.get('queued_after'))
                if not prev or (prev.get('review') or {}).get('state') != 'REVIEWED':
                    raise ValueError('前序波次尚未完成父级复核，当前排队波次不能验收')
            ok = accepted_dependencies(root, ledger)
            for bid, branch in wave['branches'].items():
                unmet = [d for d in (branch.get('depends_on') or []) if d not in ok]
                if unmet:
                    raise ValueError('分支 ' + bid + ' 的依赖 ' + '、'.join(unmet) +
                                     ' 已失效或尚未验收，不能通过父级复核')
        if set(wave['branches']) != set(wave['reports']):
            raise ValueError('还有分支未返回，不能接受全部结果')
        check_parent(root, wave)
        if source_hashes(root, data.get('originals')) != wave['sources']:
            raise ValueError('父复核须回看冻结的全部原件')
        assessed = data.get('checks')
        if not isinstance(assessed, dict) or set(assessed) != set(wave['branches']):
            raise ValueError('父复核须逐支给出判据核对记录')
        for bid, rec in wave['reports'].items():
            required(assessed[bid], '父级逐支核对')
            if not rec['met'] or source_hashes(root, list(rec['evidence'])) != rec['evidence']:
                raise ValueError('分支未达标或证据发生变化 ' + bid)
            if staged(root, wave['branches'][bid]) != rec['files']:
                raise ValueError('候选在回报后发生变化 ' + bid)
        receipt = {'state': 'REVIEWED', 'note': note, 'checks': assessed, 'originals': wave['sources'],
                   'decision_id': wave.get('decision_id') or wave['wave_id']}
        if ledger is not None and dec is not None:
            receipt['binding_fingerprint'] = dec.get('task_binding', {}).get('items_fingerprint')
            receipt['binding_task_id'] = dec.get('task_binding', {}).get('task_id')
    else:
        raise ValueError('复核决定应为 accept 或 withdraw')
    wave['review'] = dict(receipt, at=state.stamp())
    return dict(receipt, wave_id=wave['wave_id'])


def update(root, operation, data):
    root = root.resolve()
    if not isinstance(data, dict):
        raise ValueError('入口需要一个 JSON 对象')
    with state.short_lock(root / '.protocol-state'):
        ledger = load(root)
        if operation == 'decide':
            result = decide(root, ledger, data)
        elif operation == 'plan':
            result = reserve(root, ledger, data)
        else:
            wid = identity(data, current_task(root))
            wave = ledger['waves'].get(wid)
            if wave is None:
                raise ValueError('尚未登记该波次：先用 --decide 与 --plan')
            if wave['task_id'] != data['task_id'] or wave.get('review'):
                raise ValueError('波次属于另一任务或已回收')
            if operation == 'report':
                result = report(root, wave, data, ledger)
            else:
                result = review(root, wave, data, ledger)
                if result.get('state') == 'REVIEWED':
                    activate_next(ledger, wave)
        state.atomic_file(root / '.protocol-state/dispatch.json', state.canonical(ledger))
    return result


def observe(root, log):
    """Check normalized, externally collected branch lifetimes. Never infer them from a plan."""
    with state.short_lock(root / '.protocol-state'):
        ledger = load(root)
        task_id = current_task(root)
        spans, seen, tools = {}, set(), {}
        with log.open(encoding='utf-8-sig') as f:
            for row in f:
                if not row.strip():
                    continue
                event = json.loads(row, object_pairs_hook=state.unique_pairs)
                wid = identity(event, task_id)
                wave = ledger['waves'][wid]
                bid = item_identifier(event.get('branch_id'))
                branch = wave['branches'][bid]
                eid = required(event.get('event_id'), '实际宿主事件 ID')
                host = required(event.get('host'), '宿主事件 host（来源端）')
                tool_call = required(event.get('tool_call_id'), '宿主事件 tool_call_id（真实调用凭据）')
                decision_host = (ledger['decisions'].get(wave.get('decision_id') or wid) or {}).get('host') or wave.get('host') or {}
                if decision_host.get('platform') and host != decision_host['platform']:
                    raise ValueError('事件 host 与前置判定登记的宿主平台不符：' + host)
                kind = event.get('event')
                pair = spans.setdefault((wid, bid), {})
                tool_owner = tools.get(tool_call)
                if wave['task_id'] != task_id or eid in seen or kind not in ('start', 'finish') or kind in pair \
                        or (tool_owner is not None and tool_owner != (wid, bid)):
                    raise ValueError('事件重复（event_id/tool_call_id）、任务不一致或事件类型无效')
                seen.add(eid)
                tools[tool_call] = (wid, bid)
                at = dt.datetime.fromisoformat(required(event.get('at'), '宿主时间').replace('Z', '+00:00'))
                if at.tzinfo is None:
                    raise ValueError('宿主时间缺时区')
                pair[kind] = {'at': at, 'tool_call_id': tool_call, 'host': host}
                if kind == 'finish':
                    writes = event.get('written')
                    if not isinstance(writes, list):
                        raise ValueError('结束事件缺实际写入路径集合')
                    for p in writes:
                        rel = local(root, p)
                        allowed = [branch['staging'] + '/' + name for name in branch['writes']]
                        if not any(rel == name or rel.startswith(name + '/') for name in allowed):
                            raise ValueError('宿主记录有分支越界写入 ' + rel)
        expected = {(wid, bid) for wid, _ in spans for bid in ledger['waves'][wid]['branches']}
        if not spans or set(spans) != expected or any(set(row) != {'start', 'finish'} for row in spans.values()):
            return {'state': 'UNVERIFIABLE', 'reason': '缺波次、分支或起止事件'}
        points = []
        for (wid, bid), interval in spans.items():
            if interval['start']['at'] >= interval['finish']['at']:
                raise ValueError('起止时间倒置或精度不足')
            points.extend([(interval['start']['at'], 1, wid, bid), (interval['finish']['at'], -1, wid, bid)])
        running = {}
        peak = 0
        for _, change, wid, bid in sorted(points):
            if change < 0:
                del running[wid, bid]
                continue
            running[wid, bid] = ledger['waves'][wid]['limit']
            peak = max(peak, len(running))
            if len(running) > min(MAX_ACTIVE, *running.values()):
                raise ValueError('宿主实测并发超过登记上限')
        state_name = 'OVERLAP' if peak > 1 else 'SERIAL'
        windows = {}
        by_wave = {}
        for (wid, bid), interval in sorted(spans.items()):
            row = {'start': interval['start']['at'].isoformat(), 'finish': interval['finish']['at'].isoformat(),
                   'tool_call_id': interval['start']['tool_call_id'], 'host': interval['start']['host']}
            windows[wid + '/' + bid] = row
            by_wave.setdefault(wid, {'events': {}})['events'][bid] = row
        result = {'state': state_name, 'peak': peak, 'branches': len(spans),
                  'input_sha256': state.file_sha(log), 'windows': windows}
        for wid, part in by_wave.items():
            ledger['observations'][wid] = {'state': state_name, 'peak': peak, 'at': state.stamp(),
                                            'input_sha256': result['input_sha256'], 'events': part['events']}
        state.atomic_file(root / '.protocol-state/dispatch.json', state.canonical(ledger))
        return result


def concurrency_view(root):
    """Fact-derived concurrency status for Workbench, HANDOFF and CLI.

    Dispatch lifecycle states are derived only from ledger decisions/waves/reports/review:
      DECIDED_PENDING_DISPATCH -> 已判定待派遣
      DISPATCHED_RUNNING       -> 已派遣或运行中
      AWAITING_REPORTS         -> 等待子 Agent 回报
      AWAITING_PARENT_REVIEW   -> 等待父级复核
      REVIEWED_RECLAIMED       -> 已复核回收
      WITHDRAWN                -> 已撤回
      QUEUED_WAITING           -> 已排队待前序验收（大清单分波）
    A decision without a planned wave can never read as dispatched, reviewed or complete.
    """
    try:
        ledger = load(root)
    except (OSError, ValueError):
        return {'available': False, 'state': 'UNAVAILABLE', 'state_code': 'UNAVAILABLE', 'state_label': '并发记录不可读',
                'decision': None, 'waves': [], 'model': None,
                'next': '缺并发记录或记录损坏：修复后重新执行 dispatch_guard.py --decide'}
    decisions = ledger.get('decisions') or {}
    latest = max(decisions.values(), key=lambda d: d.get('at', '')) if decisions else None
    waves = []
    wave_by_id = {}
    for wid, wave in (ledger.get('waves') or {}).items():
        obs = (ledger.get('observations') or {}).get(wid) or {}
        ev = obs.get('events') or {}
        branches = []
        for bid, b in wave.get('branches', {}).items():
            rec = (wave.get('reports') or {}).get(bid)
            span = ev.get(bid) or {}
            branches.append({'id': bid, 'item_id': b.get('item_id', bid), 'goal': b.get('goal'),
                             'question': b.get('question'), 'criterion': b.get('criterion'),
                             'depends_on': b.get('depends_on') or [],
                             'writes': b.get('writes'), 'staging': b.get('staging'),
                             'reported': rec is not None, 'met': (rec or {}).get('met'),
                             'start': span.get('start'), 'finish': span.get('finish'),
                             'tool_call_id': span.get('tool_call_id'), 'host': span.get('host')})
        review_rec = wave.get('review') or {}
        review_state = review_rec.get('state')
        reported = [b['id'] for b in branches if b['reported']]
        awaiting = [b['id'] for b in branches if not b['reported']]
        if review_state == 'REVIEWED':
            w_code, w_label = 'REVIEWED_RECLAIMED', '已复核回收'
            w_next = '已复核回收：按主清单继续下一项或下一波次'
        elif review_state == 'WITHDRAWN':
            w_code, w_label = 'WITHDRAWN', '已撤回'
            w_next = '已撤回：调度关闭但不代表业务判定完成；按当前事实重新 --decide 与 --plan'
        elif wave.get('queued'):
            w_code, w_label = 'QUEUED_WAITING', '已排队待前序验收'
            w_next = '已排队待前序验收：等待前序波次父级复核后派遣（当前不占槽位）'
        elif branches and len(reported) == len(branches):
            w_code, w_label = 'AWAITING_PARENT_REVIEW', '等待父级复核'
            w_next = '等待父级复核：父级逐支核对原件与证据后执行 --review accept 或 withdraw'
        elif reported:
            w_code, w_label = 'AWAITING_REPORTS', '等待子 Agent 回报'
            w_next = '等待子 Agent 回报：' + '、'.join(awaiting)
        else:
            w_code, w_label = 'DISPATCHED_RUNNING', '已派遣或运行中'
            w_next = '已派遣或运行中：等待子 Agent 回报与宿主起止事件（尚未回报）'
        row = {'wave_id': wid, 'parent': wave.get('parent'), 'limit': wave.get('limit'),
               'decision_id': wave.get('decision_id') or wid,
               'group': wave.get('group') or wid, 'wave_index': wave.get('wave_index', 1),
               'wave_total': wave.get('wave_total', 1), 'queued': bool(wave.get('queued')),
               'remaining_waves': wave.get('remaining_waves') or [],
               'remaining_items': wave.get('remaining_items') or [],
               'state': w_code, 'state_code': w_code, 'state_label': w_label, 'next': w_next,
               'branches': branches, 'reported': reported, 'awaiting': awaiting,
               'review': {'state': review_state, 'at': review_rec.get('at'),
                          'note': review_rec.get('note'), 'checks': review_rec.get('checks')},
               'observation': {'state': obs.get('state'), 'peak': obs.get('peak'), 'at': obs.get('at')}}
        waves.append(row)
        wave_by_id[wid] = row
    open_waves = [w for w in waves if w['review'].get('state') not in ('REVIEWED', 'WITHDRAWN')]
    reviewed = [w['wave_id'] for w in waves if w['review'].get('state') == 'REVIEWED']
    ordered = sorted(waves, key=lambda w: (w.get('group', ''), w.get('wave_index', 1)))
    current = next((w for w in ordered if w['review'].get('state') not in ('REVIEWED', 'WITHDRAWN')), None)
    progress = {'current_wave': current['wave_id'] if current else None,
                'current_state': current['state'] if current else None,
                'completed_waves': reviewed,
                'remaining_waves': [w['wave_id'] for w in ordered
                                    if w is not current and w['review'].get('state') not in ('REVIEWED', 'WITHDRAWN')],
                'total_waves': len(waves),
                'total_branches': sum(len(w['branches']) for w in waves),
                'reported_branches': sum(len(w['reported']) for w in waves)}
    if not latest:
        state_code, state_label = 'UNDECIDED', '尚无前置并发判定'
        nxt = '未做前置并发判定：先 --decide 登记验收项/依赖/写集、宿主能力、授权、槽位与模型凭据'
    else:
        group_waves = [w for w in ordered if w.get('decision_id') == latest.get('wave_id')]
        if group_waves:
            pending_waves = [w for w in group_waves if w['review'].get('state') not in ('REVIEWED', 'WITHDRAWN')]
            chosen = min(pending_waves, key=lambda w: w.get('wave_index', 1)) if pending_waves else \
                max(group_waves, key=lambda w: w.get('wave_index', 1))
            state_code, state_label, nxt = chosen['state'], chosen['state_label'], chosen['next']
        elif latest.get('decision') == 'parallel':
            state_code, state_label = 'DECIDED_PENDING_DISPATCH', '已判定待派遣'
            nxt = '已判定待派遣：执行 --plan 登记分支并派遣子 Agent（当前尚未派遣）'
        else:
            state_code, state_label = 'SERIAL_READY', '已判定串行'
            nxt = '按串行原因继续：' + str(latest.get('reason_code'))
    return {'available': True, 'state': state_code, 'state_code': state_code, 'state_label': state_label,
            'decision': latest, 'waves': waves, 'progress': progress,
            'open_waves': [w['wave_id'] for w in open_waves],
            'host': latest.get('host') if latest else None,
            'model': latest.get('model') if latest else None,
            'next': nxt}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path('.'))
    options = parser.add_mutually_exclusive_group(required=True)
    for flag in ('decide', 'plan', 'report', 'review', 'observe'):
        options.add_argument('--' + flag, type=Path)
    options.add_argument('--status', action='store_true')
    options.add_argument('--self-test', action='store_true')
    args = parser.parse_args()
    if args.self_test:
        from test_dispatch import self_test
        return self_test()
    root = args.root.resolve()
    try:
        if args.status:
            result = status(root)
            result['concurrency'] = concurrency_view(root)
            code = int(bool(result['open_waves']))
        elif args.observe:
            result = observe(root, args.observe)
            code = {'OVERLAP': 0, 'SERIAL': 1, 'UNVERIFIABLE': 2}[result['state']]
        else:
            option = next(k for k in ('decide', 'plan', 'report', 'review') if getattr(args, k))
            result = update(root, option, state.read_json(getattr(args, option)))
            code = 0
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
        result = {'state': 'REJECT', 'reason': str(exc)}
        code = 1
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == '__main__':
    sys.exit(main())
