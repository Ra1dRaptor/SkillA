"""Rule 36. Per-assignment checklist and evidence checks in the existing pending queue."""
import re
from pathlib import Path

from . import state

ALL = re.compile(r"全部|所有|一次性|都做了|批量|全量|全套|完整(?:审核|审阅|排查)|\b(?:all|batch|every)\b", re.I)
BATCH = re.compile(r"(?:[3-9]|[1-9]\d+|[三四五六七八九十百千万])\s*(?:份|家|篇|张|组|个(?:文件|供应商|项目|模块))")
WRITES = re.compile(r"(?:写入|生成|改动|修改|导出|创建|更新|输出|新建|编写|保存).{0,10}(?:[2-9]|[1-9]\d+|[两二三四五六七八九十])\s*个?(?:文件|目录|文档|表格|脚本)")
EMPTY = re.compile(r"^(?:无|暂无|待补(?:充)?|待填(?:写)?|待核|空|null|none|n/?a|ok|pass|已完成|完成|已检查|未验证|[.。？?—…_/-]+|<[^>]+>)$", re.I)


def make_rows(ident, text, criteria, *, deliverables=0, write_count=0, force=False, plan=None):
    """Inferred stages are minimum checks. Explicit task conditions supersede generic stages."""
    if any(type(n) is not int or n < 0 for n in (deliverables, write_count)):
        raise ValueError("文件数和交付项数须为非负整数")
    count = max(len(criteria), deliverables)
    if plan is not None:
        return validate_plan(ident, plan, max(3, count))
    named_writes=(re.search(r"写入|生成|改动|修改|导出|创建|更新|输出|新建|编写|保存|edit|write|create",text,re.I)
                  and len(set(re.findall(r"[\w./-]+\.[a-zA-Z]{1,8}\b",text)))>=2)
    if not (force or write_count >= 2 or count >= 3 or ALL.search(text) or BATCH.search(text) or WRITES.search(text) or named_writes):
        return []
    if re.search(r"合同|contract",text,re.I) and (BATCH.search(text) or ALL.search(text)) and not criteria:
        goals=[("登记全部合同和原始位置","来源清单与实际收到的合同逐份对应，漏件单列"),
               ("整理条款与原文定位","每个提取字段在原文中有可复核的位置，缺项明确标注"),
               ("核对风险和交付表","每条风险有条款依据，最终表中的合同与来源清单交叉核对无遗漏")]
    elif count >= 3 and len(criteria) >= count:
        goals = [(goal, "核对该项实际产出与原始要求，记录预期、实测、差异及复查位置") for goal in criteria]
    else:
        goals = [("核对原始范围与输入", "原件、交付范围及缺项有逐项对应的记录"),
                 ("按本轮指派逐项实施", "每个约定交付物均有可读取的实际成品及来源"),
                 ("从实际入口核对全量结果", "逐项复测预期与实际结果，缺项和失败均已处理")]
        if len(criteria) == 2:
            goals[1:] = [(goal, "对应交付物有可复核的实物及与该要求逐项比对的结论") for goal in criteria]
            goals.append(("复验两项交付", "从最终交付入口核对两项结果和差异"))
    if len(goals) < count:
        raise ValueError("已知交付项数大于可识别分项，请用 --plan-file 指定逐项目标与判据")
    return [{"id": ident if i == 0 else f"{ident}-{i+1}", "goal":goal, "criterion":criterion,
             "depends_on":[]} for i,(goal,criterion) in enumerate(goals)]


def validate_plan(ident, plan, minimum=3):
    if not isinstance(plan, list) or len(plan) < minimum:
        raise ValueError(f"此轮清单至少需 {minimum} 项，每项给 goal、criterion 和 depends_on")
    rows = []
    goals = set()
    for i,item in enumerate(plan):
        if not isinstance(item,dict):
            raise ValueError("每个交付项应为对象")
        fields = [item.get(k) for k in ("goal","criterion")]
        if any(not isinstance(s,str) or not s.strip() or EMPTY.fullmatch(s.strip()) or len(s.splitlines())!=1 for s in fields):
            raise ValueError("目标或验收判据缺失、空白或含占位词")
        goal,criterion = [s.strip() for s in fields]
        if goal==criterion or goal in goals:
            raise ValueError("重复目标或判据照抄目标")
        goals.add(goal)
        deps = item.get("depends_on")
        if not isinstance(deps,list) or any(type(n) is not int or n<1 or n>i for n in deps):
            raise ValueError("依赖为已列项的一基索引数组，无依赖使用 []")
        rows.append({"id":ident if i==0 else f"{ident}-{i+1}","goal":goal,"criterion":criterion,
                     "depends_on":[rows[n-1]["id"] for n in deps]})
    return rows


def markdown(event,row):
    ident = row["id"]
    title = row["goal"]
    if ident==event["item_id"]:
        title += " · "+event["preview"]
    return [f"- [ ] {ident} {title}",f"  - 验收判据：{row['criterion']}",
            "  - 依赖："+("、".join(row["depends_on"]) or "无"),"  - 证据：",f"  - 输入事件：{event['key']}"]


def _field_values(row, label):
    pattern = re.compile(r'^\s*(?:[-*+]\s*)?' + label + r'\s*[：:]\s*(.*?)\s*$', re.I)
    return [match[1] for line in row['notes'] if (match := pattern.fullmatch(line))]


def field(row, label):
    values = _field_values(row,label)
    return values[0] if len(values)==1 else None


INLINE_PROOF = re.compile(r'（\s*(?:证据|evidence)\s*[：:]\s*([^）]+)）|\(\s*(?:证据|evidence)\s*[：:]\s*([^)]+)\)',re.I)


def row_evidence(row):
    """Read one proof reference. The caller verifies its project-local file or line."""
    values = _field_values(row, '(?:证据|evidence)')
    if values:
        return values[0] if len(values) == 1 and values[0] else None
    matches = [((match[1] or match[2]).strip()) for match in INLINE_PROOF.finditer(row['text'])]
    return matches[0] if len(matches) == 1 else None


def evidence_reference(value):
    if not isinstance(value,str):
        raise ValueError("证据字段缺失或重复")
    value=value.strip().strip('`').strip()
    if not value or EMPTY.fullmatch(value):
        raise ValueError("证据为空或仅为占位词")
    match=re.fullmatch(r"(.+?)(?:#L|:)(\d+)",value)
    rel=match[1] if match else value
    if '..' in Path(rel.replace('\\','/')).parts or Path(rel).drive or ':' in rel:
        raise ValueError("请引用项目内的实际文件或日志行")
    return rel, int(match[2]) if match else None


def evidence(root, value):
    """Read a concrete project-relative file or a specified nonblank line of one."""
    rel, line_number=evidence_reference(value)
    dest=state.runtime_file(root,rel)
    relative=dest.relative_to(root.resolve()).as_posix().casefold()
    if (relative in ('pending.md','task_flow.json','.protocol-state/relay-review.json')
            or relative.startswith(('.protocol-state/intake/','.protocol-state/relay-user-events/'))):
        raise ValueError("待办、用户意见或输入事件不能充当本项的业务证据")
    if not dest.is_file() or not dest.stat().st_size:
        raise ValueError("证据文件不存在或为空")
    if line_number is not None:
        with dest.open(encoding='utf-8-sig') as f:
            content=next((line.strip() for n,line in enumerate(f,1) if n==line_number), '')
        if not content or EMPTY.fullmatch(content):
            raise ValueError("日志行不存在、空白或仅为占位词")
        return state.sha(content.encode("utf-8"))
    elif dest.suffix.lower() in {'.txt','.md','.json','.log','.csv','.jsonl'}:
        with dest.open(encoding='utf-8-sig') as f:
            if not any(line.strip() and not EMPTY.fullmatch(line.strip()) for line in f):
                raise ValueError("文本证据为空或只有占位词")
    else:
        with dest.open('rb') as f:
            if not any(block.strip() for block in iter(lambda:f.read(8192),b'')):
                raise ValueError("业务证据只含空白")
    return state.file_sha(dest)


def inspect(root, flow, rows, *, intake_id=None, before_work=False, all_active=False):
    """Check existing rows without re-creating missing evidence or intake records."""
    assignments=flow.get("checklists",{})
    active=intake_id or flow.get("current_intake_id")
    selected=list(assignments) if all_active else [active]
    if not selected or any(i not in assignments for i in selected):
        return 2,{"error":"当前指派缺对应清单，请核对输入事件并先列出逐项判据"}
    by_id={r["id"]:r for r in rows}
    if None in by_id or len(by_id)!=len(rows):
        return 1,{"error":"待办 ID 缺失或重复"}
    errors=[]
    opened=[]
    listed=[]
    for intake_id in selected:
        key=assignments[intake_id]
        if not isinstance(key,str) or not re.fullmatch('[0-9a-f]{64}',key):
            return 2,{"error":"无法定位清单原始事件"}
        event=state.read_json(root/'.protocol-state'/'intake'/(key+'.json'))
        items=event.get('checklist',[])
        oral = event.get('planned_from_triage') and event.get('kind') == 'task'
        if (event.get('task_id')!=flow.get('task_id') or event.get('key')!=key or event.get('item_id')!=intake_id
                or (len(items)<3 and not oral) or not items or len({i['id'] for i in items})!=len(items)):
            return 2,{"error":"清单事件与项目、任务或要求数量不匹配"}
        for spec in items:
            ident=spec['id']
            row=by_id.get(ident)
            if not row or ident not in flow['required']:
                return 2,{"error":"本轮清单缺登记条目 "+ident}
            listed.append(ident)
            dep_text='、'.join(spec['depends_on']) or '无'
            if (field(row,'输入事件')!=key or field(row,'验收判据')!=spec['criterion'] or not spec['criterion'].strip()
                    or field(row,'依赖')!=dep_text or spec['goal'] not in row['text']):
                errors.append(ident+' 的来源、目标、判据或依赖与登记不符')
            proof=field(row,'(?:证据|evidence)')
            if proof is None:
                errors.append(ident+' 缺唯一证据字段')
            if not row['done']:
                opened.append(ident)
                continue
            if any(not by_id.get(d,{}).get('done') for d in spec['depends_on']):
                errors.append(ident+' 的依赖尚未关闭')
            try:
                actual=evidence(root,proof)
                digest=field(row,'证据摘要')
                if digest and digest!=actual:
                    raise ValueError('关闭后证据已变化，核对本次修订再重验')
            except (ValueError,OSError) as exc:
                errors.append(f'{ident} {exc}')
    code=int(bool(errors or (opened and not before_work)))
    return code,{'checklist_ids':listed,'open':opened,'failures':errors,'mode':'preflight' if before_work else 'closure',
                 'first_action':'需核对宿主事件顺序'}


def check(root, *, intake_id=None, before_work=False, all_active=False):
    from check_pending import parse_items
    try:
        flow=state.read_json(root/'TASK_FLOW.json')
        text=(root/'PENDING.md').read_text('utf-8-sig')
        return inspect(root,flow,parse_items(text),intake_id=intake_id,before_work=before_work,all_active=all_active)
    except (KeyError,AttributeError,TypeError,ValueError,OSError) as exc:
        return 2,{'error':'清单缺失或无法核对','reason':str(exc)}


def dependencies(row):
    value = field(row, '依赖')
    return {item.strip() for item in value.split('、')} if value and value != '无' else set()


def downstream_items(rows, selected):
    """Include all items that directly or transitively depend on a selected item."""
    affected = set(selected)
    while True:
        downstream = {row['id'] for row in rows if affected & dependencies(row)}
        if downstream <= affected:
            return affected
        affected.update(downstream)


def write_item_evidence(lines, row, proof='', digest=None):
    from check_pending import ITEM_RE
    index = row['line'] - 1
    end = '\r\n' if lines[index].endswith('\r\n') else '\n'
    if not lines[index].endswith(end):
        lines[index] += end
    boundary = index + 1
    while boundary < len(lines):
        line = lines[boundary]
        if line.strip() and (not line[:1].isspace() or ITEM_RE.match(line)):
            break
        boundary += 1
    pattern = r'^\s*(?:[-*+]\s*)?(?:证据摘要|证据|evidence)\s*[：:]'
    remaining = [line for line in lines[index+1:boundary] if not re.match(pattern,line,re.I)]
    evidence_lines = ['  - 证据：' + proof + end]
    if digest is not None:
        evidence_lines.append('  - 证据摘要：' + digest + end)
    lines[index+1:boundary] = [*evidence_lines, *remaining]


def reopen_items(text, selected):
    """Reset active evidence fields while retaining the original queue's other text."""
    from check_pending import parse_items
    lines = text.splitlines(keepends=True)
    selected = set(selected)
    rows = [row for row in parse_items(text.lstrip('\ufeff')) if row['id'] in selected]
    if len(rows) != len(selected) or {row['id'] for row in rows} != selected:
        raise ValueError('重开范围须与现有待办逐项对应')
    for row in reversed(rows):
        index = row['line'] - 1
        lines[index] = INLINE_PROOF.sub('',re.sub(r'\[[xX]\]', '[ ]', lines[index], count=1))
        write_item_evidence(lines,row)
    return ''.join(lines)


def close(root, ident, proof):
    """Close a frozen task after checking the declared criterion, dependencies and proof."""
    from check_pending import parse_items
    if len(proof.splitlines()) != 1 or proof.strip() != proof:
        raise ValueError('请给单个项目内的证据路径或路径#L行号')
    with state.short_lock(root / '.protocol-state'):
        flow = state.read_json(root / 'TASK_FLOW.json')
        path = root / 'PENDING.md'
        raw = path.read_bytes()
        text = raw.decode('utf-8-sig')
        parsed = parse_items(text)
        rows = {row['id']:row for row in parsed}
        if len(rows) != len(parsed) or None in rows:
            raise ValueError('待办 ID 缺失或重复')
        if ident not in rows or ident not in flow.get('required', []):
            raise ValueError('未定位在本项目登记的待办')
        if ident in flow.get('intake_resolutions', {}):
            raise ValueError('分流记录通过输入事件核验')
        owner = next((i for i in flow.get('checklists', {}) if ident == i or ident.startswith(i + '-')), None)
        row = rows[ident]
        if owner:
            key = flow['checklists'][owner]
            if not isinstance(key,str) or not re.fullmatch('[0-9a-f]{64}',key):
                raise ValueError('无法定位清单原始事件')
            event = state.read_json(root / '.protocol-state/intake' / (key + '.json'))
            if ident not in (item['id'] for item in event['checklist']):
                raise ValueError('只允许关闭本轮已登记的任务')
        else:
            criterion = field(row,'验收判据')
            dependency = field(row,'依赖')
            if (not criterion or EMPTY.fullmatch(criterion) or not dependency
                    or field(row,'(?:证据|evidence)') is None):
                raise ValueError('冻结的普通待办须给唯一的验收判据、依赖和证据字段，无依赖填无')
        for dependency in sorted(dependencies(row)):
            previous_row = rows.get(dependency)
            if dependency == ident or not previous_row or not previous_row['done']:
                raise ValueError('本待办的依赖尚未关闭 ' + dependency)
            prior_digest = field(previous_row,'证据摘要')
            if prior_digest and evidence(root,row_evidence(previous_row)) != prior_digest:
                raise ValueError('依赖项的证据已经变化 ' + dependency)
            if not prior_digest:
                evidence(root,row_evidence(previous_row))
        digest = evidence(root,proof)
        if row['done']:
            previous = field(row,'(?:证据|evidence)')
            previous_digest = field(row,'证据摘要')
            if previous != proof or previous_digest and previous_digest != digest:
                raise ValueError('已关闭的任务须显式重开或新增修订')
        lines = text.splitlines(keepends=True)
        index = row['line'] - 1
        lines[index] = lines[index].replace('[ ]','[x]',1)
        write_item_evidence(lines,row,proof,digest)
        proposed = ''.join(lines)
        if owner:
            rc, report = inspect(root,flow,parse_items(proposed),intake_id=owner,before_work=True)
            if rc:
                raise ValueError(str(report))
            remaining = len(report['open'])
        else:
            remaining = sum(not item['done'] for item in parsed) - int(not row['done'])
        encoding = 'utf-8-sig' if raw.startswith(b'\xef\xbb\xbf') else 'utf-8'
        state.atomic_file(path,proposed.encode(encoding))
        return {'closed':ident,'evidence':proof,'remaining':remaining}
