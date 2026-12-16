"""Reserve non-overlapping child work and verify reports before a single parent merges them."""
import argparse
import datetime as dt
import json
import re
import sys
import unicodedata
from pathlib import Path, PureWindowsPath

from protocol_lib import state

MAX_ACTIVE = 4
RESERVED = {'.protocol-state', '.git', '_work', 'pending.md', 'task_flow.json', 'contract.json', 'verify.json'}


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
    ledger = state.read_json(path) if path.exists() else {'schema': 1, 'waves': {}}
    if ledger.get('schema') != 1 or not isinstance(ledger.get('waves'), dict):
        raise ValueError('无法识别派遣记录')
    return ledger


def active(ledger):
    for wave in ledger['waves'].values():
        if not wave.get('review'):
            yield wave


def expired(wave):
    start = dt.datetime.fromisoformat(wave['created'])
    return (dt.datetime.now(dt.timezone.utc) - start).total_seconds() >= wave['timeout_s']


def status(root, ledger=None):
    ledger = load(root) if ledger is None else ledger
    waves = []
    pending = 0
    for wave in active(ledger):
        waiting = sorted(set(wave['branches']) - set(wave['reports']))
        pending += len(waiting)
        state_name = 'AWAIT_PARENT_REVIEW'
        if waiting:
            state_name = 'SUSPENDED_CHECK_HOST' if expired(wave) else 'RESERVED'
        waves.append({'wave_id': wave['wave_id'], 'waiting': waiting, 'state': state_name})
    return {'open_waves': waves, 'reserved': pending, 'max_children': MAX_ACTIVE}


def reserve(root, ledger, data):
    task_id = current_task(root)
    wid = identity(data, task_id)
    request_hash = state.sha(state.canonical(data))
    existing = ledger['waves'].get(wid)
    if existing:
        if existing['request_hash'] != request_hash or existing.get('review'):
            raise ValueError('波次编号已用，请为新派遣分配新编号')
        check_parent(root, existing)
        return {'state': 'ALREADY_RESERVED', 'wave_id': wid, 'launch': False}
    parent = required(data.get('parent'), '唯一合入者')
    branches = data.get('branches')
    if not isinstance(branches, list) or not branches:
        raise ValueError('没有待派遣的分支')
    cap = data.get('limit', MAX_ACTIVE)
    timeout = data.get('timeout_s', 600)
    if type(cap) is not int or not 1 <= cap <= MAX_ACTIVE or type(timeout) is not int or timeout < 1:
        raise ValueError('并发上限为 1 至 4，超时为正整数秒')
    others = list(active(ledger))
    if any(w['parent'] != parent or w['task_id'] != task_id for w in others):
        raise ValueError('本项目已有另一父级持有未回收分支')
    cap = min([cap] + [w['limit'] for w in others])
    if status(root, ledger)['reserved'] + len(branches) > cap:
        raise ValueError('未返回的分支加本次申请超过并发上限')
    if len(branches) == 1 and not others:
        required(data.get('single_reason'), '仅派一支的独立理由')
    sources = source_hashes(root, data.get('sources'))
    existing_branches = [b for wave in others for b in wave['branches'].values()]
    claims = [name for b in existing_branches for name in b['writes']]
    questions = {key(b['question']) for b in existing_branches}
    accepted = {}
    targets = {}
    for b in branches:
        bid = identifier(b.get('id'))
        question = required(b.get('question'), '问题')
        criterion = required(b.get('criterion'), '验收判据')
        if bid in accepted or key(question) in questions:
            raise ValueError('分支编号重复或同一问题重复派遣')
        questions.add(key(question))
        if not isinstance(b.get('writes'), list):
            raise ValueError('缺写路径数组，只读请给 []')
        writes = []
        for value in b['writes']:
            rel = local(root, value, destination=True)
            if any(conflicts(rel, p) for p in claims):
                raise ValueError('写路径重叠 ' + rel)
            claims.append(rel)
            writes.append(rel)
            targets[rel] = fingerprint(root, rel)
        staging = f'_work/{wid}/{bid}'
        if (root / local(root, staging)).exists():
            raise ValueError('候选目录已经占用，请改用新波次')
        accepted[bid] = {'question': question, 'criterion': criterion, 'writes': writes,
                         'staging': staging if writes else None}
    wave = {'task_id': task_id, 'wave_id': wid, 'parent': parent, 'sources': sources, 'targets': targets,
            'request_hash': request_hash, 'limit': cap, 'timeout_s': timeout, 'created': state.stamp(),
            'branches': accepted, 'reports': {}}
    ledger['waves'][wid] = wave
    return {'state': 'RESERVED', 'wave_id': wid, 'launch': True, 'branches': accepted,
            'observed_parallelism': 'UNVERIFIABLE'}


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
    result = {}
    for item in sorted(folder.rglob('*')):
        path = local(root, item.relative_to(root).as_posix())
        if item.is_file():
            rel = item.relative_to(folder).as_posix()
            if not any(rel == allowed or rel.startswith(allowed + '/') for allowed in branch['writes']):
                raise ValueError('候选含未登记的写入路径 ' + rel)
            result[path] = state.file_sha(item)
    return result


def report(root, wave, data):
    bid = identifier(data.get('branch_id'))
    branch = wave['branches'][bid]
    if expired(wave) and bid not in wave['reports']:
        raise ValueError('超时分支已挂起，请核实宿主状态并重新派遣')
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


def review(root, wave, data):
    if data.get('parent') != wave['parent']:
        raise ValueError('当前提交者与登记父级不符')
    decision = data.get('decision')
    note = required(data.get('note'), '父复核或收回原因')
    if decision == 'withdraw':
        event = required(data.get('host_event'), '宿主已停止分支的事件或未派发的观察编号')
        receipt = {'state': 'WITHDRAWN', 'note': note, 'host_event': event}
    elif decision == 'accept':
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
        receipt = {'state': 'REVIEWED', 'note': note, 'checks': assessed, 'originals': wave['sources']}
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
        if operation == 'plan':
            result = reserve(root, ledger, data)
        else:
            wid = identity(data, current_task(root))
            wave = ledger['waves'][wid]
            if wave['task_id'] != data['task_id'] or wave.get('review'):
                raise ValueError('波次属于另一任务或已回收')
            result = {'report': report, 'review': review}[operation](root, wave, data)
        state.atomic_file(root / '.protocol-state/dispatch.json', state.canonical(ledger))
    return result


def observe(root, log):
    """Check normalized, externally collected branch lifetimes. Never infer them from a plan."""
    ledger = load(root)
    task_id = current_task(root)
    spans = {}
    seen = set()
    with log.open(encoding='utf-8-sig') as f:
        for row in f:
            event = json.loads(row, object_pairs_hook=state.unique_pairs)
            wid = identity(event, task_id)
            wave = ledger['waves'][wid]
            bid = identifier(event.get('branch_id'))
            branch = wave['branches'][bid]
            eid = required(event.get('event_id'), '实际宿主事件 ID')
            kind = event.get('event')
            pair = spans.setdefault((wid, bid), {})
            if wave['task_id'] != task_id or eid in seen or kind not in ('start', 'finish') or kind in pair:
                raise ValueError('事件重复、任务不一致或事件类型无效')
            seen.add(eid)
            at = dt.datetime.fromisoformat(required(event.get('at'), '宿主时间').replace('Z', '+00:00'))
            if at.tzinfo is None:
                raise ValueError('宿主时间缺时区')
            pair[kind] = at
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
        if interval['start'] >= interval['finish']:
            raise ValueError('起止时间倒置或精度不足')
        points.extend([(interval['start'], 1, wid, bid), (interval['finish'], -1, wid, bid)])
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
    return {'state': 'OVERLAP' if peak > 1 else 'SERIAL', 'peak': peak,
            'branches': len(spans), 'input_sha256': state.file_sha(log)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path('.'))
    options = parser.add_mutually_exclusive_group(required=True)
    for flag in ('plan', 'report', 'review', 'observe'):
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
            code = int(bool(result['open_waves']))
        elif args.observe:
            result = observe(root, args.observe)
            code = {'OVERLAP': 0, 'SERIAL': 1, 'UNVERIFIABLE': 2}[result['state']]
        else:
            option = next(k for k in ('plan', 'report', 'review') if getattr(args, k))
            result = update(root, option, state.read_json(getattr(args, option)))
            code = 0
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
        result = {'state': 'REJECT', 'reason': str(exc)}
        code = 1
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == '__main__':
    sys.exit(main())
