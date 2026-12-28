"""Hand a reviewed checkpoint to another local agent through the existing project archive."""
import argparse
import os
import re
import shutil
import socket
import sys
import tempfile
from pathlib import Path

from dispatch_guard import concurrency_view, identifier, key, local, status
from install import archive_root
from protocol_lib import checklist, collaboration, finding_gate, quality, state, submit_gates, workbench_lifecycle

ANCHORS = ('PENDING.md', 'TASK_FLOW.json', 'HANDOFF.md', 'SESSION_LOG.md', 'CONTRACT.json', 'VERIFY.json')
REVIEW_NOTE = '.protocol-state/relay-review.json'
OUTGOING = '.protocol-state/relay-outgoing.json'
TEXT_FIELDS = ('goal', 'stage', 'scope', 'next')
DETAILS = {
    'changes': ('path', 'change', 'reason'),
    'decisions': ('choice', 'reason', 'basis'),
    'attempts': ('action', 'result', 'basis'),
    'completed': ('item', 'evidence'),
    'open': ('item', 'next', 'criterion', 'dependency'),
}


def _mirror_pending(base, work, agent, session):
    """Mirror the work-copy pending role routing to the archive root + anchor so workbench sees it."""
    pending = quality.load_pending_routing(work)
    if pending:
        state.atomic_file(base / quality.ROLE_ROUTING_PENDING, state.canonical(pending) + b'\n')
        try:
            from workbench import ANCHOR as _A
            state.atomic_file(Path(work) / _A, state.canonical({'base': str(base), 'agent': agent, 'session': session}))
        except (OSError, ImportError, ValueError):
            pass


def local_root(path):
    path = state.logical_path(state.native_path(path.expanduser().absolute()).resolve())
    if str(path).startswith(('\\\\', '//')):
        raise ValueError('接力需要当前机器可直接访问的本地盘')
    if os.name == 'nt':
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) not in (2, 3):
            raise ValueError('接力需要当前机器可直接访问的本地盘')
    return path


def location(archive, project, task):
    archive = local_root(archive)
    identifier(project)
    identifier(task)
    project_dir = archive / local(archive, f'projects/{project}')
    if not project_dir.is_dir():
        raise ValueError('共同归档里没有项目 ' + project + '；先由操作者运行 workbench.py --archive-root "' +
                         str(archive) + '" init --project ' + project + ' 初始化')
    return archive / local(archive, f'projects/{project}/handoffs/{task}')


def current(base):
    path=base/'CURRENT.json'
    if not path.is_file():
        return None
    record=state.read_json(path)
    if record['machine'] != [socket.gethostname(), str(Path.home().resolve())]:
        raise ValueError('记录来自其他机器或用户目录，须重新确认可访问范围')
    return record


def text(value, field):
    if not isinstance(value,str) or not value.strip():
        raise ValueError('缺接手字段 '+field)
    return value.strip()


def describe(work, draft, include=()):
    spec = {k:text(draft.get(k),k) for k in TEXT_FIELDS}
    for section,fields in DETAILS.items():
        rows=draft.get(section)
        if not isinstance(rows,list):
            raise ValueError('缺交接记录数组 '+section)
        spec[section]=[{k:text(row.get(k),section+'.'+k) for k in fields} for row in rows]
    listed=draft.get('files')
    if not isinstance(listed,list) or not listed:
        raise ValueError('至少给出一个实际交付物或原件')
    task_state = work / '.protocol-state'
    recorded_state=[]
    for portion in ('intake', 'audit'):
        folder=task_state/portion
        if folder.is_dir():
            local(work,folder.relative_to(work).as_posix())
            physical = state.native_path(work)
            recorded_state.extend(p.relative_to(physical).as_posix() for p in state.native_path(folder).rglob('*') if p.is_file())
    recorded_state.extend(name for name in ('.protocol-state/dispatch.json', REVIEW_NOTE) if (work/name).is_file())
    anchor_names=[name for name in ANCHORS if (work/name).is_file()]
    if 'TASK_FLOW.json' in anchor_names:
        flow=state.read_json(work/'TASK_FLOW.json')
        if flow.get('audit'):
            anchor_names.append(flow['audit']['path'])
    ledger=work/'ROLE-OBSERVATIONS.json'
    if ledger.is_file():
        from role_review import evaluate
        anchor_names.append(local(work,ledger.name))
        try:
            assessment=evaluate(ledger)
            anchor_names.extend(assessment.pop('evidence_paths'))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            assessment={'state':'UNVERIFIABLE','reason':'角色记录需复核，继续按当前分工处理业务。'}
        spec['role_assessment']=assessment
    names=sorted({local(work,name) for name in [*listed,*anchor_names,*recorded_state,*include]})
    if len({key(v) for v in names}) != len(names):
        raise ValueError('文件清单含大小写或规范名冲突')
    sources={}
    for name in names:
        path=state.native_path(work/name)
        if not path.is_file():
            raise ValueError('找不到清单中的普通文件 '+name)
        sources[name]={'bytes':path.stat().st_size,'sha256':state.file_sha(path)}
    removed = draft.get('removed_files')
    if removed is not None:
        if not isinstance(removed,list):
            raise ValueError('删除记录须列出项目相对路径')
        removed_names = sorted({local(work,name) for name in removed})
        if len(removed_names)!=len(removed) or any((work/name).exists() or name in sources for name in removed_names):
            raise ValueError('声明删除的文件仍存在、仍在快照中或重复')
        if removed_names:
            spec['removed_files'] = removed_names
    spec.update(files=sources,workspace=str(work))
    return spec


def report(record, spec):
    lines=['# 任务交接', '', 'status: '+('await_user_review' if record['state']=='AWAIT_USER_REVIEW' else 'in_progress'),
           '', '## 模型轨迹', '', record['owner']+'，会话 '+record['session'],
           '', '## 目标与原始要求', '', spec['goal'],
           '', '## 状态与下一步', '', spec['stage'], spec['next'],
           '', '## 权限与角色', '', spec['scope'], record['owner']+' → '+(record['receiver'] or '所有者阅览'),
           '', '## 定位', '', f"任务 ID {record['task']}，修订 {record['revision']}，原工作区 {spec['workspace']}"]
    titles={'changes':'文件改动','decisions':'已定决策及依据','attempts':'已经尝试及失败原因','completed':'已验收及证据','open':'待办和依赖'}
    for name,title in titles.items():
        lines+=['','## '+title,'']
        lines += ['- '+' ｜ '.join(row[field] for field in DETAILS[name]) for row in spec[name]] or ['当前无此类记录。']
    if 'workflow' in spec:
        plan = spec['workflow']
        lines += ['', '## 整个任务怎样才算完成', '']
        lines += ['- ' + item for item in plan['final_criteria']] or ['核对原待办及当前验收凭据。']
        if plan.get('round'):
            stage = plan['round']
            lines += ['', '## 本轮目标与验收', '', stage['label'] + ' · ' + stage['goal'],
                      '本轮验收方为' + ('用户。' if stage['review'] == 'user' else '协作端。')]
            lines += ['- ' + item for item in stage['criteria']]
    if spec.get('concurrency'):
        c = spec['concurrency']
        lines += ['', '## 并发判定与子 Agent 窗口', '']
        d = c.get('decision') or {}
        if d:
            lines.append(f"- 前置判定 {d.get('decision')} · 原因 {d.get('reason_code') or '—'} · {d.get('reason') or ''}")
            facts = d.get('facts') or {}
            if facts:
                lines.append(f"- 判定事实 条目{facts.get('item_count')} · 独立可并发 {facts.get('has_parallel_pair')} · 槽位{facts.get('slots_effective')} · 空闲{facts.get('free_slots')} · 冲突{facts.get('write_conflicts')}")
        host = c.get('host') or {}
        model = c.get('model') or {}
        if host:
            lines.append(f"- 宿主能力 {host.get('platform')} · 工具 {host.get('subagent_tool')} · 可用 {host.get('available')} · 槽位 {host.get('max_slots')} · 证据 {'；'.join(host.get('evidence') or [])}")
        if model:
            lines.append(f"- 模型凭据 {model.get('name')} · 档位 {model.get('tier')} · 证据 {'；'.join(model.get('evidence') or []) or '无'} · 核验方法 {model.get('verify') or '—'}")
        for w in c.get('waves', []):
            obs = w.get('observation') or {}
            rev = w.get('review') or {}
            lines.append(f"- 波次 {w.get('wave_id')} · 上限 {w.get('limit')} · 观测 {obs.get('state') or 'UNVERIFIABLE'} · 峰值 {obs.get('peak')} · 父复核 {rev.get('state') or '待复核'}")
            for b in w.get('branches', []):
                lines.append(f"  - 子 Agent {b.get('id')} · 写集 {'、'.join(b.get('writes') or []) or '只读'} · "
                             f"开始 {b.get('start') or 'UNVERIFIABLE'} · 结束 {b.get('finish') or 'UNVERIFIABLE'} · "
                             f"宿主事件 {b.get('tool_call_id') or '无'} · "
                             f"回报 {'达标' if b.get('met') else ('未达标' if b.get('reported') else '未回报')}")
            if rev.get('note'):
                lines.append('- 父复核意见 ' + str(rev['note']))
        if c.get('next'):
            lines.append('- 下一步 ' + str(c['next']))
    if spec.get('delivery_brief'):
        brief = spec['delivery_brief']
        plan = brief['plan']
        lines += ['', '## 共同交付计划', '', f"生产端 {plan['producer']} · 独立审核端 {plan['reviewer']}"]
        if plan.get('deliverable'):
            lines += [f"- 交付类型 · {'方案/计划书（文档定稿，不要求实施验收）' if plan['deliverable']=='plan' else '可运行实现'}"]
        lines += [f'- {ident} · {criterion}' for ident,criterion in sorted(plan['items'].items())]
        lines += [f'- 本轮不做（不阻塞定稿）· {item}' for item in (plan.get('non_goals') or [])]
        lines += [f"- 已澄清 {ident} · {answer['answer']} · {answer['source']}" for ident,answer in sorted(brief['answers'].items())]
        lines += [f'- 已采用假设 {assumption}' for assumption in plan['assumptions']]
    if spec.get('quality'):
        review = spec['quality'].get('review',{})
        lines += ['', '## 交付复核', '', spec['quality']['phase']]
        lines += [f"- {check['id']} · {check['criterion']} · {check['observation']} · {check['evidence']}"
                  for check in review.get('checks',[])]
        for item in review.get('deferred',[]):
            lines += [f"- 延后到「{item.get('deferred_to')}」验收（本轮不阻塞）· {item.get('id')} · {item.get('observation')}"]
    contract = (spec.get('quality') or {}).get('repair_contract') if isinstance(spec.get('quality'), dict) else None
    if contract and contract.get('issues'):
        lines += ['', '## 完整再送审契约', '']
        for issue in contract['issues']:
            lines.append(f"- {issue['repair_id']}（{issue['item']}）对象 {issue.get('object')} · 入口 {issue.get('entry')} · "
                         f"冻结实测 {issue.get('observed_value')} · 预期 {issue.get('expected')} · 验证 {issue.get('verification', {}).get('mode')}")
    if spec.get('pending_round_review'):
        lines += ['', '## 待重新验收', '', spec['pending_round_review']['round']['label'],
                  '修订完成后按原轮判据重新送用户验收。']
    if 'release_review' in spec:
        review = spec['release_review']
        lines+=['','## 发行复核记录','',review['reason'],'暂停修订 '+review['prior_ticket']]
    if 'returned_review' in spec:
        feedback=spec['returned_review']
        lines+=['','## 用户退回','',feedback['message'],'',
                '退回的修订摘要 '+feedback['ticket'], '重新验收 '+('、'.join(feedback['reopen']) or '业务合同')]
    if 'role_assessment' in spec:
        assessment=spec['role_assessment']
        lines+=['','## 既有交付的分工观察','',assessment['reason']]
        if assessment.get('suggested'):
            producer,reviewer=assessment['suggested']
            lines.append(f'建议生产端 {producer}，审核端 {reviewer}。')
    lines+=['','## 输入摘要与可核验文件','','- 快照摘要 '+record['ticket']]
    lines+=['- '+name+'  '+info['sha256'] for name,info in sorted(spec['files'].items())]
    return '\n'.join(lines)+'\n'


def _local_script(work):
    """Prefer the relay entry the operator actually used; fall back to this module."""
    try:
        candidate = Path(work).resolve()/'scripts'/'relay.py'
        if candidate.is_file():
            return candidate.as_posix()
    except (OSError, ValueError):
        pass
    return Path(__file__).resolve().as_posix()


def prompt(record, archive, work=None, receipt=None, spec=None):
    parts=[f'请在你自己的工作区接手 {record["project"]}/{record["task"]} 第 {record["revision"]} 版，当前接收角色为 {record["receiver"]}。',
           f'共同归档根为 {archive}，交接摘要为 {record["ticket"]}。',
           '使用与发布端相同或兼容的新版本 scripts/relay.py。待安装时使用发送端提供的本机脚本。',
           '先 claim，再读回执中的 local_snapshot 下的 HANDOFF.md 和 checkpoint.json；在 continuation_workspace 接续工作。',
           '把下面命令的脚本位置、会话标识和工作区换成你当前的实际值。']
    script = _local_script(work) if work is not None else '<relay.py 的本地路径>'
    scripts_dir = str(Path(script).parent)
    cmd=(f'python -B -X utf8 "{script}" --archive-root "{archive}" '
         f'--project {record["project"]} --task {record["task"]} claim '
         f'--agent {record["receiver"]} --session "<当前会话 ID>" --workspace "<接收端工作区>" '
         f'--ticket {record["ticket"]}')
    parts.extend(['',cmd,'',f'下一步：按原判据接续；{record.get("stage") or "继续原任务"}。'])
    if record.get('next'):
        parts.append('当前动作：'+record['next'])
    q = (spec or {}).get('quality') or {}
    phase = q.get('phase') or (record.get('quality_phase'))
    brief_plan = ((spec or {}).get('delivery_brief') or {}).get('plan') or {}
    deliv = brief_plan.get('deliverable', 'implementation')
    domain = brief_plan.get('domain', 'engineering')
    if phase in ('reviewing', 'closure_reviewing'):
        parts += ['',
                  '【审核端一次做全硬要求（防挤牙膏、防多轮来回）】',
                  '1. 独立复跑与查证全部冻结判据（审核证据文件不得与生产自检证据相同），禁止只看自检报告就放行或退回。',
                  f'2. 必须先按需调用专业思维：运行 python -B -X utf8 "{Path(scripts_dir) / "thinking_router.py"}" --stage review --task "<目标与判据>" --deliverable {deliv} --domain {domain} 查询必需方法 ID，逐条真实填写 review 请求顶层 thinking={{"applied":[{{"id","trigger","finding","decision_change"}}]}}（禁写「已思考」「符合预期」，缺必需 ID 或套话会被机器拒绝）。',
                  '3. 每条 fail/unverifiable 判据必须给出具体 expected（≥8字非套话）与 pass_test={"verify_by","positive","negative"}（各≥10字非套话：用什么命令/入口验、正例看到什么算过、反例什么必须拒）。',
                  '4. 有阻断退回时，review 请求还须带 scope_freeze_ack=true 与 resubmit_conditions（至少 1 条 ≥10 字的整体下次送审准入标准）：审核端承诺本次已一次找全阻断，生产端满足全部条件且无新回归即通过，不临时追加未冻结主观要求。第二轮起新出现的阻断须附 escape_note={"kind_reason","why_missed"} 解释上轮为何未发现。',
                  '5. 审核完成后无论通过还是退回，给用户的最终回复末尾必须原样附上工具返回 JSON 中 handoff_delivery.prompt 的完整代码块（若返回 owner_prompt 则向用户给出验收请求）；禁止只写「已审核/已退回」就结束。']
    elif phase in ('repairing', 'diagnose', 'escalate', 'converging'):
        parts += ['',
                  '【生产端返工一次修全硬要求（防二次退回）】',
                  '1. claim 后先读快照 REPAIR_CONTRACT.md 与 repair_contract：逐项按 pass_test（verify_by/positive/negative）一次修完全部子问题与同件关联项，定位根因，禁止只修一条就交。',
                  f'2. 修完必须先 self-check 再 publish --to：self-check 请求除全部判据 checks 与修复回执 repairs（change + 与原失败证据不同的新 evidence）外，必须带 thinking（先运行 python -B -X utf8 "{Path(scripts_dir) / "thinking_router.py"}" --stage self_check --task "<目标与本轮改动>" --deliverable {deliv} --domain {domain} 查必需 ID）与 hidden_audit（≥4 类攻击向量 probes、≥2 条 adversarial_objections 且 disposition 为 refuted/fixed、no_unresolved_defects=true；可用 probe_runner.py run 生成探针 run_id 后直接引用）。',
                  '3. self-check 通过后到 publish 之间不要改动任何工作区文件；半成品、只改日志/重命名/自报 after 都会被机器拒绝。返工轮交接 completed 写明本轮新变化（item+evidence）。',
                  '4. 人工接力时，给用户的最终回复末尾必须原样附上 publish 返回 JSON 的 handoff_delivery.prompt 完整代码块。']
    elif brief_plan:
        parts += ['',
                  '【生产端首次送审硬要求】',
                  f'完成全部冻结判据后先 self-check（带 thinking（stage=self_check，用 thinking_router.py 查询）与 hidden_audit（≥4 类攻击向量实测 + ≥2 条对抗异议及证据））再 publish --to {brief_plan.get("reviewer") or "审核端"}。未自审或半成品直接送审会被机器拒绝。',
                  '给用户的最终回复末尾必须原样附上 publish 返回 JSON 的 handoff_delivery.prompt 完整代码块。']
    else:
        parts += ['',
                  '【普通协作交棒硬要求】下次跨端 publish --to 前必须先在草稿带 handoff_check（verified 已完成证据、criteria_for_receiver 接手判据、thinking stage=handoff 记录）。',
                  '给用户的最终回复末尾必须原样附上 handoff_delivery.prompt 完整代码块，不能只写一句「请转交」。']
    parts.extend(['',
                  '依照原任务授权继续待办和验证。工作区产物保持原字节，面向外部的分发按该任务已有许可。',
                  '每次协作必须有实质进展：核对实际能力和角色，继续本端可做项；按需运行 python scripts/thinking_router.py 选择本阶段专业思维，全力一次做到位、减少来回。',
                  '全部业务验收齐备后以 --review 送人验收。提交成品与对应修订，你负责承接用户的通过或退回。'])
    if receipt:
        parts.extend(['', '领取后回读核对：']
                     + [f'- {line}' for line in receipt_lines()])
    return '\n'.join(parts)+'\n'


def receipt_lines():
    return ('snapshot=claim.local_snapshot（HANDOFF.md、checkpoint.json）',
            'workspace=claim.continuation_workspace',
            'script=' + _local_script(Path.cwd()),
            'ticket=' + '<claim.ticket>')


def _canonical_offer_text(base, head, spec):
    """Single canonical prompt generator for OFFERED tickets across all surfaces (R2-02).

    Structured return (handoff_delivery.prompt), handoff_block, and snapshot 复制给下一端.txt
    MUST be generated from the exact same (head, spec, stage, next, work, archive) inputs so the
    two user-facing copy sources are byte-identical and both pass Stop and manual precheck.
    """
    record = {**head, 'stage': spec.get('stage'), 'next': spec.get('next')}
    work = Path(head['workspace']) if head.get('workspace') else None
    return prompt(record, base.parents[3], work, spec=spec)


def handoff_block(base, ticket=None):
    """The single copyable block for exactly one current OFFERED ticket; None when stale/not offered.

    Every surface (Stop hook, workbench, relay inspect / prompt) renders this same text so the
    user never copies a prompt that belongs to another revision or a claimed/returned one."""
    head = current(base)
    if not head or head.get('state') != 'OFFERED':
        return None
    if ticket is not None and ticket != head['ticket']:
        return None
    try:
        spec = state.read_json(base/local(base, head['snapshot'] + '/checkpoint.json'))
        return _canonical_offer_text(base, head, spec)
    except (OSError, ValueError, TypeError, KeyError):
        record = {**head, 'stage': None, 'next': None}
        return prompt(record, base.parents[3])


def review_prompt(record):
    scope = '本轮' if record.get('review_scope') == 'round' else '全任务'
    continuation = '通过后继续下一轮。' if scope == '本轮' else '通过后登记全任务验收。'
    return (f'请验收 {record["project"]}/{record["task"]} 第 {record["revision"]} 版的{scope}结果。'
            f'回复「通过」或「不通过」即可。{continuation}退回可一并说明问题。')


def check_snapshot(folder, head):
    folder=state.logical_path(state.native_path(folder.absolute()).resolve())
    path=folder/local(folder,'checkpoint.json')
    spec=state.read_json(path)
    issued=spec['issued']
    bindings=('project','task','revision','receiver','parent_ticket','machine','return_to','review_scope')
    if (state.file_sha(path)!=head['ticket'] or any(head.get(k)!=issued.get(k) for k in bindings)
            or spec['task']!=head['task'] or spec['revision']!=head['revision']):
        raise ValueError('交接摘要与当前任务或修订不符')
    payload=folder/local(folder,'files')
    actual=set()
    physical_payload=state.native_path(payload)
    for p in physical_payload.rglob('*'):
        name=local(payload,p.relative_to(physical_payload).as_posix())
        if p.is_file():
            actual.add(name)
    if actual!=set(spec['files']):
        raise ValueError('交接文件集合与登记不符')
    for name,info in spec['files'].items():
        path=state.native_path(payload/local(payload,name))
        if path.stat().st_size!=info['bytes'] or state.file_sha(path)!=info['sha256']:
            raise ValueError('交接文件摘要不符 '+name)
    expected=report({**issued,'ticket':head['ticket']},spec).encode('utf-8')
    if state.native_path(folder/local(folder,'HANDOFF.md')).read_bytes()!=expected:
        raise ValueError('人读交接记录与可核验快照不一致')
    return spec


def pending_rows(work):
    from check_pending import parse_items
    queue = state.native_path(work/'PENDING.md')
    return parse_items(queue.read_text('utf-8-sig')) if queue.is_file() else []


def check_pending_lineage(previous, work, new_feedback=False, brief=None):
    required = {row['id'] for row in pending_rows(previous) if row['id']}
    missing = required - {row['id'] for row in pending_rows(work)}
    if missing:
        raise ValueError('接力不能删原有待办，缺 ' + ', '.join(sorted(missing)))
    for name in ('CONTRACT.json',) if new_feedback else ('CONTRACT.json', REVIEW_NOTE):
        prior = previous / name
        if prior.is_file() and (not (work/name).is_file() or state.file_sha(prior)!=state.file_sha(work/name)):
            if name=='CONTRACT.json' and brief:
                quality.verify_contract_revision(prior,work,brief)
            else:
                raise ValueError('交接须保留原验收合同和本轮反馈。范围修订须另留用户授权。')
    prior_flow = previous / 'TASK_FLOW.json'
    if prior_flow.is_file():
        earlier = state.read_json(prior_flow)
        later = state.read_json(work / 'TASK_FLOW.json')
        if (earlier.get('task_id') != later.get('task_id')
                or earlier.get('independent_review') and not later.get('independent_review')
                or set(earlier.get('required', [])) - set(later.get('required', []))):
            raise ValueError('任务身份及原有必需项须保留')
        for ident, event_key in earlier.get('checklists', {}).items():
            if later.get('checklists', {}).get(ident) != event_key:
                raise ValueError('原始验收清单须保留 ' + ident)
            name = local(previous, f'.protocol-state/intake/{event_key}.json')
            if state.file_sha(previous/name) != state.file_sha(work/local(work, name)):
                raise ValueError('原始验收清单事件已经变化 ' + ident)


def flow_of(work):
    path = work/'TASK_FLOW.json'
    return state.read_json(path) if path.is_file() else {}


def business_rows(work, flow):
    from protocol_lib import intake
    resolved = intake.verified_resolutions(work,flow) if flow.get('intake_resolutions') else set()
    return [row for row in pending_rows(work) if row['id'] not in resolved]


def row_proof(work, row):
    proof = checklist.row_evidence(row)
    digest = checklist.evidence(work,proof)
    claimed = checklist.field(row,'证据摘要')
    if claimed and digest!=claimed:
        raise ValueError('关闭后证据已经变化 '+row['id'])
    return proof,digest


def evidence_files(work, spec, rows):
    proofs = [row_proof(work,row)[0] for row in rows if row['done']]
    for item in spec['completed']:
        proof = item['evidence']
        checklist.evidence(work,proof)
        proofs.append(proof)
    return {checklist.evidence_reference(proof)[0].replace(chr(92),'/') for proof in proofs}


def submission_files(work, spec):
    from check_pending import release_check
    from task_guard import decision
    if spec['open']:
        raise ValueError('待办仍开放，须继续工作或显式接力')
    rows = pending_rows(work)
    contract = work / 'CONTRACT.json'
    if not rows and not contract.is_file():
        raise ValueError('送用户验收须有真实待办或冻结的业务合同')
    flow = flow_of(work)
    ids = {row['id'] for row in rows}
    if (None in ids or len(ids)!=len(rows) or set(flow.get('required',[]))-ids
            or any(not row['done'] or not row['has_evidence'] for row in rows)):
        raise ValueError('项目待办有缺项、开放项或未登记关闭证据')
    if flow.get('mode')=='full' or flow.get('audit') or flow.get('closed_audits'):
        eligibility = decision(work)
        if eligibility['decision']!='VERIFY':
            raise ValueError('任务执行门禁未通过 '+str(eligibility['reason']))
    if flow.get('checklists') and checklist.inspect(work,flow,rows,all_active=True)[0]:
        raise ValueError('复杂指派的验收清单仍未闭环')
    scoped = business_rows(work,flow)
    previous = state.read_json(work/REVIEW_NOTE)['previous_proofs'] if (work/REVIEW_NOTE).is_file() else {}
    for row in scoped:
        if row['id'] in previous and row_proof(work,row)[1]==previous[row['id']]:
            raise ValueError('退回项须用本次新复验证据关闭 '+row['id'])
    sources = evidence_files(work,spec,scoped) | audit_files(work,flow)
    if contract.is_file():
        rc, result = release_check(work, contract)
        if rc:
            raise ValueError('项目业务验收未通过 ' + str(result))
        for directory in ('交付物', '验收'):
            sources.update(p.relative_to(work).as_posix() for p in (work/directory).rglob('*')
                           if p.is_file() and p.name != '.current.lock')
    return sorted(sources)


def audit_files(work, flow):
    names = set()
    if flow.get('audit'):
        from audit_gate import DIRECTORY, scope_of
        scope, sha = scope_of(work)
        names.update(scope['sources'])
        folder = work/DIRECTORY/'events'
        for event in folder.glob('*.json'):
            row = state.read_json(work/local(work,event.relative_to(work).as_posix()))
            if row.get('scope_sha') == sha:
                if row.get('report'):
                    names.add(row['report'])
                names.update(row.get('inputs',{}))
        output = local(work,scope['package']['output'])
        if (work/output).is_file():
            names.add(output)
    for closed in flow.get('closed_audits',[]):
        receipt = work/local(work,'.protocol-state/audit/closed/'+closed['scope_sha']+'.json')
        output = local(work,closed['output'])
        if state.read_json(receipt).get('result')!=closed or state.file_sha(work/output)!=closed['package_sha256']:
            raise ValueError('已关闭审核的最终包或修订回执已变化')
        names.add(output)
    return names


def handoff_files(work, spec):
    flow = flow_of(work)
    return sorted(evidence_files(work,spec,business_rows(work,flow)) | audit_files(work,flow))


def result_for(base, head, spec):
    p_text = _canonical_offer_text(base, head, spec) if head['state'] == 'OFFERED' else None
    handoff_delivery = None
    if p_text:
        handoff_delivery = {
            'required_in_final_reply': True,
            'instruction': '给用户的最终回复末尾必须原样附上 prompt 的完整代码块（含 claim 命令、票据、判据与准出标准），禁止只写「已移交/已退回」。发送前可运行 task_guard.py --root <工作区> --check-handoff-reply <终答草稿.txt> 确认 delivered=true。',
            'prompt': p_text,
            'prompt_sha256': state.sha(p_text.encode('utf-8')),
        }
    owner_text = review_prompt(head) if head['state'] == 'AWAIT_USER_REVIEW' else None
    return {**head, 'archive_snapshot':str(base / head['snapshot']), 'stage':spec['stage'], 'next':spec['next'],
            'goal':spec['goal'], 'workflow':spec.get('workflow'), 'round_result':spec.get('round_result'),
            'quality':spec.get('quality'), 'delivery_brief':spec.get('delivery_brief'),
            'prompt':p_text, 'next_agent_prompt':p_text, 'handoff_delivery':handoff_delivery,
            'handoff':handoff_view(base,head),
            'owner_prompt':owner_text,
            'owner_review_delivery': ({'instruction': '请在最终回复中向用户呈现本次验收请求（用户回复「通过」或「不通过」即可）', 'prompt': owner_text}
                                      if owner_text else None)}


def handoff_view(base, head):
    """Delivery state of the copyable block for this ticket, from observed hook receipts only."""
    if not head or head.get('state') != 'OFFERED':
        return None
    path = base/'handoff-receipts'/(state.sha(head['ticket'].encode())+'.json')
    if not path.is_file():
        return {'ticket': head['ticket'], 'delivered': None, 'observed': None, 'note': '尚无终答观测；可从工作台复制本修订指令'}
    row = state.read_json(path)
    if row.get('ticket') != head['ticket']:
        return {'ticket': head['ticket'], 'delivered': None, 'observed': None, 'note': '回执属于其他修订，已忽略'}
    return {'ticket': head['ticket'], 'delivered': row.get('delivered'), 'observed': row.get('observed'),
            'blocked_attempts': row.get('blocked_attempts', 0), 'at': row.get('at'), 'note': row.get('note')}


def save_revision(base, archive, source, spec, issued, prior_events, verify_source=None, outgoing=None):
    spec = {**spec, 'task':issued['task'], 'revision':issued['revision'], 'issued':issued}
    content = state.canonical(spec)
    ticket = state.sha(content)
    dirname = f'r{issued["revision"]:04d}-{ticket[:16]}'
    result = {**issued, 'ticket':ticket, 'snapshot':'snapshots/'+dirname, 'review_events':prior_events}
    snapshots = base / 'snapshots'
    state.native_path(snapshots).mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.build-',dir=state.native_path(base)) as temp:
        stage = Path(temp)
        for name in spec['files']:
            target = stage / 'files' / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(state.native_path(source/name),target)
        state.atomic_file(stage/'checkpoint.json',content)
        state.atomic_file(stage/'HANDOFF.md',report(result,spec).encode('utf-8'))
        if issued['state'] == 'OFFERED':
            state.atomic_file(stage/'复制给下一端.txt', _canonical_offer_text(base, result, spec).encode('utf-8'))
        check_snapshot(stage,result)
        if verify_source:
            verify_source()
        stage.rename(state.native_path(snapshots/dirname))
    if outgoing is not None:
        link = {k:result[k] for k in ('project','task','session','ticket','snapshot','revision')}
        link['archive'] = str(archive)
        state.atomic_file(outgoing / OUTGOING,state.canonical(link))
    state.atomic_file(base/'CURRENT.json',state.canonical(result))
    return result_for(base,result,spec)


def hold_offer(base, agent, session, ticket, reason):
    """Pause an unclaimed dispatch before a release review, preserving its revision."""
    with state.short_lock(base):
        workbench_lifecycle.require_open(base)
        head = current(base)
        if not head or head['state'] not in ('OFFERED','OFFER_HELD'):
            raise ValueError('只有尚未领取的发出修订可以暂停')
        if (head['owner'],head['session'],head['ticket'])!=(agent,session,ticket):
            raise ValueError('只有当前发出会话可暂停该修订')
        check_snapshot(base/local(base,head['snapshot']),head)
        if head['state']=='OFFER_HELD':
            if head['hold_reason']!=reason:
                raise ValueError('该修订已有暂停原因，请沿用原记录完成复核')
            return head
        held = {**head,'state':'OFFER_HELD','hold_at':state.stamp(),'hold_reason':text(reason,'暂停原因')}
        state.atomic_file(base/'CURRENT.json',state.canonical(held))
        return held


def revise_frozen_criteria(workflow, old_spec, brief):
    if not workflow or not brief:
        return workflow
    previous = old_spec.get('delivery_brief',{}).get('plan',{}).get('items',{})
    current = brief['plan']['items']
    changes = {before:current[ident] for ident,before in previous.items()
               if brief.get('amendments') and ident in current and before!=current[ident]}
    carried = [changes.get(criterion,criterion) for criterion in workflow['final_criteria']]
    return {**workflow,'final_criteria':list(dict.fromkeys([*carried,*current.values()]))}


def review_plan(base, work, agent, session, receiver, draft, parent, old_spec, brief=None):
    declared = collaboration.normalize(draft.get('workflow'))
    checkpoint = collaboration.recorded_plan(base,agent,session,parent)
    staged = collaboration.normalize(checkpoint['workflow']) if checkpoint else None
    if staged and staged.get('round',{}).get('review') == 'user' and declared and declared.get('round') != staged['round']:
        raise ValueError('先用当前用户要求登记变更后的本轮验收计划')
    current_goal = text(draft.get('goal'), '目标')
    goal_amended = bool(brief and any(isinstance(a, dict) and a.get('kind') == 'goal_revision'
                                      for a in (brief.get('amendments') or [])))
    if checkpoint and checkpoint['goal'] != current_goal and not goal_amended:
        raise ValueError('本轮交接须沿用已登记的最终目标')
    plan = declared or staged
    inherited = revise_frozen_criteria(old_spec.get('workflow',{}),old_spec,brief)
    staged = revise_frozen_criteria(staged,old_spec,brief)
    if not plan:
        plan = {key:value for key,value in inherited.items() if key != 'round'}
    if plan:
        planned_criteria = collaboration.preserve_final(staged or {},inherited)
        plan = revise_frozen_criteria(plan,old_spec,brief)
        stable = collaboration.preserve_final(plan,{'final_criteria':planned_criteria})
        plan = {**plan,'final_criteria':stable}
        if receiver and receiver != agent and plan['need'] == 'solo':
            raise ValueError('跨端接力前更新本轮协作判断')
    stage = plan.get('round')
    if stage and not receiver and stage['review'] != 'user':
        raise ValueError('全任务送审由用户验收，请登记对应的本轮计划')
    requires_user = bool(stage and stage['review'] == 'user')
    returned = old_spec.get('returned_review',{})
    pending = old_spec.get('pending_round_review')
    if returned.get('review_scope') == 'round':
        pending = {'round':old_spec['workflow']['round'],'receiver':returned['next_receiver']}
    if pending:
        if not receiver or (requires_user and (stage != pending['round'] or receiver != pending['receiver'])):
            raise ValueError('按原判据重新提交被退回的本轮验收')
        if not requires_user and receiver == pending['receiver']:
            raise ValueError('经用户重新验收后才能交给该轮的下一接收端')
    if returned.get('review_scope') == 'final' and receiver and requires_user:
        raise ValueError('此反馈属于全任务验收，完成返工后重新送审全任务')
    result = None
    if stage:
        checkpoint = work / REVIEW_NOTE
        previous = state.read_json(checkpoint)['previous_proofs'] if checkpoint.is_file() else {}
        result = collaboration.check_round(work,stage,required=requires_user,previous=previous)
    return plan,result,None if requires_user else pending


EVIDENCE_PREFIX = 'reports/'


def progress_gate(base, work, draft, last, data):
    """Hard gate on *return* rounds: a handoff must show verifiable substantive progress.

    First submission (no earlier return) is not gated here: self-check already verified.
    When the previous snapshot was returned (phase repairing/diagnose), the producer must:
      1. list at least one item in draft.completed whose evidence resolves to an existing
         non-empty file inside the workspace (or file#L line reference);
      2. include at least one (item, evidence) pair not present in the previous snapshot's
         completed list (a real new record, not a restatement);
      3. if the frozen business signature is unchanged vs the returned self-check, the new
         completed item must reference a path that was not already a failed-evidence path,
         which is how a genuinely new proof is distinguished from reusing an old log.
    """
    if not last:
        return True
    q = last.get('quality') or {}
    if q.get('phase') not in ('repairing', 'diagnose'):
        return True
    completed = draft.get('completed') if isinstance(draft, dict) else None
    issues = []
    if not isinstance(completed, list) or not completed:
        raise ValueError('返工交棒缺 completed：请逐项列出本轮可核实质进展（item+evidence）；每次协作必须有实质进展，不允许无进展继续送审')
    for row in completed:
        if not isinstance(row, dict) or not str(row.get('item', '')).strip() or not str(row.get('evidence', '')).strip():
            issues.append('completed 每项须给 item 与可定位 evidence')
            continue
        ref = str(row['evidence']).strip()
        if not _evidence_resolvable(work, ref):
            issues.append('completed 的证据不可核：' + ref + '（应为工作区内存在的非空文件或 file#L行号）')
    if issues:
        raise ValueError('；'.join(issues))
    previous = {(str(r.get('item')), str(r.get('evidence'))) for r in (last.get('completed') or []) if isinstance(r, dict)}
    fresh = [r for r in completed if (str(r.get('item')), str(r.get('evidence'))) not in previous]
    if not fresh:
        raise ValueError('本轮 completed 与上一轮完全相同：没有可核的新进展，不允许继续送审；请先取得可验证的业务变化或新证据，再一次交棒')
    return True


def _evidence_resolvable(work, reference):
    """Existence check only: the file (or file#L line) must be inside the workspace and non-empty."""
    try:
        if not isinstance(reference, str) or not reference.strip():
            return False
        base_ref, *line = reference.split('#', 1)
        candidate = (Path(work) / base_ref.replace(chr(92), '/'))
        resolved = candidate.resolve()
        root = Path(work).resolve()
        if not resolved.is_relative_to(root) or not resolved.is_file() or resolved.stat().st_size == 0:
            return False
        if line:
            text_ref = line[0].strip()
            if not text_ref:
                return False
        return True
    except (OSError, ValueError):
        return False


def legacy_blocker_rounds(base, history, plan):
    """Count prior formal blocker revisions in the shared archive for legacy batches without batch_id."""
    if not isinstance(history, dict):
        return []
    blocker_ids = set()
    for row in list(history.get('blockers') or []) + list(history.get('prior_blockers') or []):
        if isinstance(row, dict) and isinstance(row.get('id'), str) and row['id']:
            blocker_ids.add(row['id'])
    rc = history.get('repair_contract') or {}
    for row in (rc.get('issues') or []) if isinstance(rc, dict) else []:
        if isinstance(row, dict) and isinstance(row.get('item'), str) and row['item']:
            blocker_ids.add(row['item'])
    if not blocker_ids:
        return []
    hits = []
    snaps = base / 'snapshots'
    if not snaps.is_dir():
        return []
    for folder in sorted(snaps.iterdir()):
        cp = folder / 'checkpoint.json'
        if not cp.is_file():
            continue
        try:
            spec = state.read_json(cp)
        except (OSError, ValueError):
            continue
        got = set()
        rr = spec.get('returned_review') or {}
        for row in ((rr.get('repair_contract') or {}).get('issues') or []):
            if isinstance(row, dict) and isinstance(row.get('item'), str):
                got.add(row['item'])
        q = spec.get('quality') or {}
        for row in ((q.get('review') or {}).get('blockers') or []):
            if isinstance(row, dict) and isinstance(row.get('id'), str):
                got.add(row['id'])
        for row in (q.get('blockers') or []):
            if isinstance(row, dict) and isinstance(row.get('id'), str):
                got.add(row['id'])
        hit = sorted(got & blocker_ids)
        if hit:
            hits.append({'revision': spec.get('revision'), 'checkpoint_sha256': state.file_sha(cp),
                         'blocker_ids': hit})
    return hits


def ensure_batch(base, data, history=None):
    """Resolve and persist the stable blocker batch; migrate legacy archives without batch_id."""
    if not isinstance(data, dict):
        return None
    batch = quality.normalize_batch(data.get('batch')) or quality.normalize_batch((history or {}).get('batch'))
    if batch:
        if quality.normalize_batch(data.get('batch')) != batch:
            data['batch'] = batch
            quality.store(base, data)
        return batch
    hits = legacy_blocker_rounds(base, history or {}, data.get('plan') or {})
    if len(hits) >= quality.MAX_BATCH_ROUNDS:
        blockers = sorted({b for hit in hits for b in hit['blocker_ids']})
        batch = quality.make_batch(base.name, blockers, len(hits), history=hits, kind='legacy-migration')
        data['batch'] = batch
        quality.store(base, data)
        return batch
    return quality.empty_batch()


def quality_candidate(base, data, work, agent, session, receiver, parent, draft, last, old):
    if not data:
        return None
    plan = data['plan']
    if draft['goal'].strip()!=plan['goal']:
        raise ValueError('沿用已登记的最终目标')
    if quality.unanswered(data):
        raise ValueError('先集中收齐必须由用户给出的事实或决定')
    if old is None and agent==data['coordinator'] and agent!=plan['producer'] and receiver==plan['producer']:
        if session!=data['session'] or str(work)!=data['workspace']:
            raise ValueError('初始实施交接须由本任务的协调端发布')
        quality.role_fit.require(quality.fit(data),'producer')
        return {'phase':'building','review_count':0}
    if agent==plan['producer'] and receiver==plan['reviewer']:
        quality.require_current(base,data,work,agent,session,parent,'producer')
        return quality.candidate(data,work,agent,session,parent,last,draft=draft,base=base)
    if agent==plan['reviewer'] and receiver==plan['producer'] and quality.amended_candidate(data,last):
        return {'phase':'building','amended_from':parent,'review_count':last['quality'].get('review_count',0)}
    if agent==plan['reviewer'] and receiver is None:
        return quality.verify_for_owner(base,data,work,agent,session,parent,last)
    raise ValueError('生产端自检后交约定审核端。审核端汇总返工或通过后送终验。')


def quality_action(base, archive, name, work, agent, session, ticket, request):
    with state.short_lock(base):
        workbench_lifecycle.require_open(base)
        head = current(base)
        data = quality.load(base)
        past = {}
        if head:
            self_owned_offer = (name=='self-check' and head['state'] in ('OFFERED','OFFER_HELD')
                                and (head.get('owner'),head.get('session'),head.get('ticket'))==(agent,session,ticket))
            if self_owned_offer:
                # publisher session may refresh its own not-yet-claimed candidate before receiver claims it
                past = check_snapshot(base/local(base,head['snapshot']),head)
            elif (head['state']!='ACTIVE' or (head['owner'],head['session'],head['ticket'])!=(agent,session,ticket)
                    or (head.get('continuation_workspace') and Path(head['continuation_workspace']).resolve()!=work)):
                raise ValueError('请在当前领取工作副本及持有会话操作')
            else:
                past = check_snapshot(base/local(base,head['snapshot']),head)
        elif ticket:
            raise ValueError('找不到当前票据')
        if name=='clarify' and isinstance(request.get('route_answers'), dict):
            _pending = quality.load_pending_routing(work)
            if _pending and quality.role_routing.needs_clarification(_pending.get('routing')):
                try:
                    result = quality.record_route_answers(work, request['route_answers'])
                finally:
                    _mirror_pending(base, work, agent, session)
                return result
        if name=='prepare':
            if flow_of(work).get('task_id')!=base.name:
                raise ValueError('请先登记同一任务的工作流和完整待办')
            if head and not data:
                raise ValueError('本任务已按原流程发布，保留原有验收方式')
            if not isinstance(request.get('goal'),str):
                raise ValueError('缺少任务最终目标')
            if data and not head and (agent,session,str(work))!=(data['coordinator'],data['session'],data['workspace']):
                raise ValueError('须由登记本任务的会话继续')
            try:
                prepared = quality.prepare(base,work,agent,session,request,published=bool(head))
            except ValueError:
                _mirror_pending(base, work, agent, session)
                raise
            from workbench import ANCHOR
            state.atomic_file(work/ANCHOR,state.canonical({'base':str(base),'agent':agent,'session':session}))
            _pm = quality.load_pending_routing(work)
            if not (_pm and quality.role_routing.needs_clarification(_pm.get('routing'))):
                _bp = base / quality.ROLE_ROUTING_PENDING
                if _bp.is_file():
                    try:
                        _bp.unlink()
                    except OSError:
                        pass
            return {**prepared,'role_fit':quality.role_fit.view(quality.fit(prepared))}
        if not data:
            raise ValueError('请先登记一次交付计划')
        if not head and (agent,session,str(work))!=(data['coordinator'],data['session'],data['workspace']):
            raise ValueError('须由登记本任务的会话继续')
        if head:
            base_files = Path(head['local_snapshot'])/'files' if head.get('local_snapshot') else base/local(base,head['snapshot'])/'files'
            check_pending_lineage(base_files,work,'returned_review' in past,data)
        if name=='clarify':
            if isinstance(request.get('route_answers'), dict) and quality.load_pending_routing(work):
                try:
                    result = quality.record_route_answers(work, request['route_answers'])
                finally:
                    _mirror_pending(base, work, agent, session)
                return result
            return quality.clarify(base,data,request)
        if name=='assign':
            assigned=quality.assign(base,data,work,agent,session,ticket,request,past)
            return quality.role_fit.view(quality.fit(assigned))
        if name=='review':
            # GATE-01 pre-validation BEFORE assign/store and before any review write:
            # open structured findings / unmapped report blockers exit non-zero without touching CURRENT.json or QUALITY.json.
            finding_gate.pre_review_validate(base, work, data['plan'], request, None)
        if 'configuration' in request and name in ('self-check','review'):
            duty='producer' if name=='self-check' else 'reviewer'
            if data['plan'][duty]!=agent:
                raise ValueError('只有该职责的当值会话能提交当前配置')
            def normalized(profile):
                if not isinstance(profile, dict):
                    return profile
                row = dict(profile)
                proof = row.get('evidence')
                if isinstance(proof, dict) and isinstance(proof.get('reference'), str):
                    row['evidence'] = proof['reference']
                row.setdefault('level', None)
                return row
            same = (normalized(data.get('role_runs',{}).get(duty,{}).get('profile'))
                    == normalized(request['configuration']))
            if self_owned_offer and same and past.get('quality',{}).get('phase')=='reviewing':
                # a publisher refreshing its own unclaimed candidate re-submits the same
                # configuration; keep the recorded producer run instead of re-registering
                runs = dict(data.get('role_runs',{}))
                runs[duty] = {'agent':agent,'session':session,'ticket':ticket,
                              'profile':data['role_runs'][duty]['profile']}
                data = {**data,'role_runs':runs}
                quality.store(base,data)
            else:
                data=quality.assign(base,data,work,agent,session,ticket,{'roles':{duty:request['configuration']},
                                    'source':'当前业务核验及会话配置证据'},past)
        if name=='self-check':
            ensure_batch(base,data,past.get('quality'))
            sc = quality.self_check(base,data,work,agent,session,ticket,request,past)
            return {**sc, 'next_guidance': {
                'next_action': 'self-check 已通过。不要停下问用户「要不要送审」：立即在同一授权内用 relay.py publish --to 送交约定审核端。',
                'after_publish': 'publish 返回后，最终回复末尾必须原样附上 handoff_delivery.prompt 完整代码块。',
                'thinking_applied': len((sc.get('thinking') or {}).get('applied') or []),
                'hidden_categories': (sc.get('hidden_audit') or {}).get('categories_covered') or [],
            }}
        if not head:
            raise ValueError('当前无已领取的审核候选')
        ensure_batch(base,data,past.get('quality'))
        result = quality.review(base,data,work,agent,session,ticket,past,request)
        if not result['blockers']:
            return {'state':'INDEPENDENT_CLOSURE_PASSED' if result.get('review_mode')=='closure' else 'INDEPENDENT_REVIEW_PASSED',
                    'review':result,
                    'next_guidance': '独立审核全部通过：继续执行 relay.py publish --review 提交用户终验，并在最终回复中向用户给出 owner_review_delivery.prompt 验收请求。'}
        data = quality.load(base)
        res = return_to_producer(base,archive,work,head,past,data,result)
        return {**res, 'next_guidance': {
            'mandatory_final_reply': '最终回复末尾必须原样附上本返回 JSON 中 handoff_delivery.prompt 的完整代码块（给生产端的完整接手提示词），禁止只写审核结论。',
            'resubmit_conditions': result.get('resubmit_conditions') or [],
        }}


def return_to_producer(base, archive, work, head, past, data, review):
    established = past['quality']
    plan = data['plan']
    affected = [item['id'] for item in review['blockers']]
    by_id = {item['id']:item for item in business_rows(work,flow_of(work))}
    reopen = checklist.downstream_items(by_id.values(),affected)
    previous = {ident:row_proof(work,by_id[ident])[1] for ident in reopen if by_id[ident]['done']}
    message = f"独立审核逐项完成，返工 {len(affected)} 项。按同一批问题逐项修改、复验后一次送审；"\
              f"本次审核覆盖全部 {len(review.get('checks',[]))} 项判据，下一轮只需复验受影响项。"
    contract = review.get('repair_contract') or {}
    if contract.get('issues'):
        message += ' 已生成完整再送审契约（REPAIR_CONTRACT.md / quality.repair_contract）：逐子问题绑定原失败入口、冻结实测、预期与正反例；缺一项、只改无关字段或假证据会被拒。'
    if review.get('repeat_diagnosis'):
        names = '、'.join(sorted(review['repeat_diagnosis']))
        message += f" 重复发现 {names} 的成品与业务证据无变化：在当前生产端诊断根因后再送审，不增加人工接棒。"
    if review.get('review_mode') == 'closure':
        message += ' 独立结案核验未通过：保留同批与生产工作，不生成普通退回轮次；继续修复、自检后再提交结案核验。'
    elif review.get('converging'):
        message += ' 同批关联阻断已达三轮（CONVERGING）：禁止第 4 次普通 publish --to；保留原任务与工作副本继续修复并自检，再按结构化独立结案核验（closure）提交当前候选与全部冻结判据。'
    note = {'decision':'return','review_scope':'internal','ticket':head['ticket'],'recorded_at':review['at'],
            'message':message,
            'repair_contract': contract or None,
            'review_mode': review.get('review_mode','ordinary'),
            'converging': bool(review.get('converging')),
            'batch': review.get('batch'), 'closure': review.get('closure'),
            'reopen':sorted(previous),'previous_proofs':previous}
    phase = ('converging' if review.get('converging') else
             'escalate' if review.get('budget_exceeded') else
             ('diagnose' if review.get('repeat_diagnosis') else 'repairing'))
    summary = {'phase':phase,'review':review,'self_check':established['self_check'],'signature':established['signature'],
               'repair_contract': contract or None,
               'review_mode': review.get('review_mode','ordinary'),
               'batch': review.get('batch'), 'batch_round': review.get('batch_round', 0),
               'converging': bool(review.get('converging')),
               'closure': review.get('closure') or (review.get('batch') or {}).get('closure'),
               'prior_review': established.get('review') or {},
               'business_signature':established.get('business_signature') or established.get('self_check',{}).get('business_signature') or review.get('business_signature'),
               'blockers':review['blockers'],'deferred':review.get('deferred',[]),
               'repeat_ids':review['repeat_ids'],'review_count':review['review_count'],
               'previous_repairs':established['self_check']['repairs'],
               'previous_artifacts':established['self_check'].get('normalized_artifacts') or established['self_check'].get('artifacts') or {},
               'known_issues':review.get('known_issues',[]),
               'prior_blockers':[{'id': item['id'], 'kind': item.get('kind','defect'), 'object': item.get('object'),
                                  'entry': item.get('entry'), 'expected': item.get('expected'),
                                  'observation': item.get('observation'), 'sub_issue': item.get('sub_issue'),
                                  'escape_note': item.get('escape_note'),
                                  'failed_evidence': item.get('failed_evidence'),
                                  'business_signature': review.get('business_signature')}
                                 for item in review['blockers']],
               'diagnosis': ({'ids': sorted(review['repeat_diagnosis']), 'at': review['at'],
                              'business_signature': review.get('business_signature'),
                              'action': '在当前生产端诊断同一缺陷的根因；成品或业务证据有实际变化后按原判据复验再送审。'}
                             if review.get('repeat_diagnosis') else None)}
    if review.get('repeat_diagnosis'):
        note['diagnose'] = sorted(review['repeat_diagnosis'])
    files = dict(past['files'])
    attachments = quality.evidence_paths(summary) - files.keys()
    for name in attachments:
        path = state.native_path(work/local(work,name))
        files[name] = {'bytes':path.stat().st_size,'sha256':state.file_sha(path)}
    for item in review['checks']:
        name = item['proof']['path']
        if files[name]['sha256']!=item['proof']['file_sha256']:
            raise ValueError('审核证据使用独立路径，保留原候选文件 '+name)
    issued = {**past['issued'],'revision':head['revision']+1,'state':'OFFERED','owner':review['agent'],
              'session':review['session'],'receiver':plan['producer'],'return_to':None,'review_scope':None,
              'parent_ticket':head['ticket'],'at':review['at']}
    stage = '按一份独立审核清单返工'
    next_action = '依次修复及复跑全部阻断项，自检通过后再送审。'
    if review.get('review_mode') == 'closure':
        stage = '收敛结案核验未通过：保留同批与生产工作（不生成普通退回轮次）'
        next_action = ('继续在当前工作副本修复、复验并自检；再次以结构化独立结案核验（closure）提交当前候选与全部冻结判据。'
                       '普通 publish --to 保持关闭，本轮不增加普通审核轮次。')
    elif review.get('converging'):
        stage = '同批关联阻断已达三轮：进入收敛处理 CONVERGING，禁止第四次普通送审'
        next_action = ('保留原任务与原授权，在同一工作副本联合定位根因并继续修复、复验与自检；'
                       '自检通过后以结构化独立结案核验（closure：mode=independent_closure + 当前候选摘要 + 全部冻结判据）提交同一独立审核端。'
                       '第四次普通 publish --to 已被硬拒绝；不请求用户重新下达任务。')
    elif review.get('budget_exceeded'):
        stage = '已达评审轮次预算：生产端在原工作副本继续诊断修复，有实质进展后再送审'
        next_action = ('已达本次协作约定的评审轮次上限（第 %s 轮）。生产端在原工作副本继续诊断、修复并留证；'
                       '取得真实修复与新证据后可在原授权内继续送同一独立审核端（无变化重复送审仍被拦）；'
                       '只有出现必须由用户决定、授权的新事项或缺少关键输入时才请用户处理。' % review.get('review_no'))
    elif review.get('repeat_diagnosis'):
        stage = '同一缺陷无业务进展，留在当前生产端诊断'
        next_action = ('先定位 ' + '、'.join(sorted(review['repeat_diagnosis'])) +
                       ' 的根因：在成品或业务证据上产生可验证变化，按原失败入口复验后再送审；不要只更新日志。')
    spec = {**past,'files':files,'workspace':str(work),'stage':stage,
            'next':next_action,
            'quality':summary,'returned_review':note}
    original = base/local(base,head['snapshot'])/'files'
    with tempfile.TemporaryDirectory(prefix='.repair-',dir=state.native_path(base)) as temp:
        staged = Path(temp)/'files'
        shutil.copytree(state.native_path(original),staged)
        for name in attachments:
            target = staged/name
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(state.native_path(work/name),target)
        if contract and contract.get('issues'):
            body = quality.repair_gate.contract_markdown(contract).encode('utf-8')
            target = staged / 'REPAIR_CONTRACT.md'
            target.write_bytes(body)
            files['REPAIR_CONTRACT.md'] = {'bytes': len(body), 'sha256': state.sha(body)}
        return save_revision(base,archive,staged,spec,issued,head.get('review_events',[]),outgoing=work)


def publish(base, archive, project, task, work, agent, session, receiver, draft, parent=None, return_to=None,
            replace_held=False):
    with state.short_lock(base):
        workbench_lifecycle.require_open(base)
        old = current(base)
        last = {}
        quality_data = quality.load(base)
        if old:
            expected = 'OFFER_HELD' if replace_held else 'ACTIVE'
            if old['state']!=expected or (old['owner'],old['session'],old['ticket'])!=(agent,session,parent):
                raise ValueError('此会话未持有当前修订的接手续写权')
            last = check_snapshot(base/local(base,old['snapshot']),old)
            if replace_held:
                if receiver != old['receiver']:
                    raise ValueError('复核替换须保留原领取端')
                checkpoint = base/local(base,old['snapshot'])
                if work.is_relative_to(checkpoint):
                    raise ValueError('复核替换须从独立可写工作区执行')
            else:
                checkpoint = Path(old['local_snapshot']).resolve()
                parent_work = Path(old['workspace']).resolve()
                if not work.is_relative_to(parent_work) or work.is_relative_to(checkpoint):
                    raise ValueError('本次发布须从领取端的独立可写工作区执行')
                check_snapshot(checkpoint,old)
            check_pending_lineage(checkpoint/'files',work,'returned_review' in last,quality_data)
            if last.get('returned_review'):
                if replace_held or work != Path(old['continuation_workspace']) or not (work/REVIEW_NOTE).is_file():
                    raise ValueError('退回后须在已重开待办的续接工作副本中继续')
                if state.read_json(work/REVIEW_NOTE) != last['returned_review']:
                    raise ValueError('用户退回意见或受影响范围已经变化')
        elif parent or replace_held:
            raise ValueError('找不到指定初始修订')
        if status(work)['open_waves']:
            raise ValueError('先回收已派分支并记录父级复核，再移交单提交权')
        if replace_held and old.get('round_feedback'):
            revised = collaboration.normalize(draft.get('workflow'))
            if not revised or revised.get('round') != last['workflow']['round']:
                raise ValueError('替换本轮已通过的修订须按原判据重新送用户验收')
        pending_routing = quality.load_pending_routing(work)
        if pending_routing and quality.role_routing.needs_clarification(pending_routing.get('routing')):
            raise ValueError('动态角色判定为 NEEDS_USER_CLARIFICATION：等待用户答复后才能发布或接力')
        flow_path=work/'TASK_FLOW.json'
        independent=flow_path.is_file() and state.read_json(flow_path).get('independent_review')
        if not quality_data and (independent or last.get('quality')):
            raise ValueError('本协作任务须先执行 relay.py prepare。发布依赖生产自检和独立审核。')
        assurance = quality_candidate(base,quality_data,work,agent,session,receiver,parent,draft,last,old)
        # GATE-01 pre-publish gate: ALL checks run before any snapshot/CURRENT.json/handoff receipt write.
        finding_gate.verify_publish_preflight(base, work, quality_data, assurance, receiver)
        if assurance:
            progress_gate(base, work, draft, last, quality_data)
            prior_phase = ((last.get('quality') or {}).get('phase') if isinstance(last, dict) else None)
            if last and prior_phase == 'escalate' and receiver:
                # Budget is no longer a user-approval gate. After the cap, a producer that took the
                # review blockers, made a REAL repair and recorded new evidence may keep submitting
                # to the same reviewer within the existing authorization. Unchanged re-submission
                # is still refused by repair_accepted / progress_gate. Only a real user decision,
                # authorization gap or missing key input may wait for the user.
                revised_cap = ((quality_data.get('plan') or {}).get('round_budget') or {}).get('max_review_rounds')
                reviewed = ((last.get('quality') or {}).get('review') or {}).get('review_no') or 0
                budget_revised = isinstance(revised_cap, int) and revised_cap > reviewed
                if not budget_revised and assurance.get('phase') not in ('reviewing','closure_reviewing'):
                    raise ValueError('已达评审轮次上限，但本轮没有通过实质进展检查（成品/证据无新变化）：不要无进展重复送审，留在生产端继续诊断修复；'
                                     '只有真实修复并留下可核新证据后，才可在原授权内继续送同一审核端。')
        if assurance and not draft.get('workflow'):
            brief = quality_data['plan']
            final = assurance['phase']=='verified'
            draft = {**draft,'workflow':{'need':'needed','reason':'生产与独立审核分别负责',
                     'final_criteria':list(brief['items'].values()),
                     'round':{'label':'提交最终成果' if final else '实施与自检交接','goal':draft['stage'],
                              'criteria':list(brief['items'].values()),'items':list(brief['items']),
                              'review':'user' if final else 'agent'}}}
        plan, round_result, pending_round = review_plan(base,work,agent,session,receiver,draft,parent,last,quality_data)
        round_review = bool(receiver and plan.get('round',{}).get('review') == 'user')
        review_scope = 'round' if round_review else 'final' if not receiver else None
        if assurance and round_review:
            raise ValueError('集中答复后的交付流程只在终验交用户')
        if receiver and return_to and not round_review:
            raise ValueError('只有送用户验收时才设置退回接收端')
        if assurance and not receiver:
            return_to = quality_data['plan']['producer']
        plain_hc = None
        handoff_extra = set()
        if assurance is None and receiver and receiver != agent:
            plain_hc = submit_gates.validate_plain_handoff(work, draft)
            handoff_extra = {row['evidence']['path'] for row in plain_hc['verified']}
        spec = describe(work,draft)
        goal_amended = bool(quality_data and any(isinstance(a, dict) and a.get('kind') == 'goal_revision'
                                                 for a in (quality_data.get('amendments') or [])))
        goal_changed = bool(old and last['goal'] != spec['goal'])
        scope_changed = bool(old and last['scope'] != spec['scope'])
        if (goal_changed or scope_changed) and not goal_amended:
            raise ValueError('交接须保留原始目标和授权，新变化在待办与决策中引用当前用户证据；目标/范围文本修订须先按 change_source 修订合同')
        if goal_amended and (goal_changed or scope_changed):
            last_amend = [a for a in (quality_data.get('amendments') or []) if isinstance(a, dict) and a.get('kind') == 'goal_revision'][-1]
            if last_amend.get('new_goal') != spec['goal']:
                raise ValueError('发布目标须等于合同最近一次 goal_revision 的 new_goal')
        if set(spec.get('removed_files',[])) - (set(last['files']) if old else set()):
            raise ValueError('删除记录须来自上一已校验的快照')
        requires_checks = not receiver or assurance and assurance['phase'] in ('reviewing','closure_reviewing')
        def collect_sources(described):
            files = submission_files(work,described) if requires_checks else handoff_files(work,described)
            files = set(files) | handoff_extra
            if assurance:
                files = set(files) | quality.evidence_paths(assurance)
                if assurance.get('amended_from'):
                    keep = set(last['files'])-set(described.get('removed_files',[]))
                    files.update(name for name in keep if state.native_path(work/name).is_file())
            return sorted(files)

        sources = collect_sources(spec)
        if assurance:
            files = quality.final_artifacts(work,quality_data['plan'],sources) if requires_checks else None
            if files is not None and files!=assurance['self_check']['binding']['artifacts']:
                raise ValueError('本次移交的成品范围与已自检成品不同')
        spec = describe(work,draft,sources)
        spec['concurrency'] = concurrency_view(work)
        if plain_hc is not None:
            spec['handoff_check'] = plain_hc
        if assurance and assurance.get('self_check') and agent==quality_data['plan']['producer']:
            recorded = (assurance['self_check'].get('workspace') or {}).get('map') or {}
            stale = [name for name in spec['files']
                     if recorded.get(name) != state.file_sha(state.native_path(work / name))]
            if stale:
                raise ValueError('提交前自审失效：以下将提交的文件在 self-check 后发生变化或未纳入自审'
                                 '（必须重新 self-check 全部判据通过才允许提交）：'
                                 + '、'.join(sorted(stale)[:6]))
        issued = {'project':project, 'task':task, 'revision':old['revision']+1 if old else 1,
                  'state':'AWAIT_USER_REVIEW' if review_scope else 'OFFERED', 'owner':agent, 'receiver':receiver,
                  'return_to':(return_to or agent) if review_scope else None,
                  'review_scope':review_scope,
                  'session':session, 'machine':[socket.gethostname(),str(Path.home().resolve())],
                  'parent_ticket':old['ticket'] if old else None, 'at':state.stamp()}

        def verify_source():
            saved = describe(work,draft,sources)
            collected = collect_sources(saved)
            if assurance:
                current_quality = quality_candidate(base,quality_data,work,agent,session,receiver,parent,draft,last,old)
                if current_quality != assurance:
                    raise ValueError('归档期间审核证据已变化')
                finding_gate.verify_publish_preflight(base, work, quality_data, current_quality, receiver)
            expected = {key:value for key,value in spec.items() if key not in ('release_review','workflow','round_result','pending_round_review','quality','delivery_brief','concurrency','handoff_check')}
            if saved != expected or concurrency_view(work) != spec.get('concurrency') or collected!=sources or review_plan(base,work,agent,session,receiver,draft,parent,last,quality_data) != (plan,round_result,pending_round):
                raise ValueError('归档期间源文件或本轮验收记录发生变化，请按当前工作状态重试')

        if assurance:
            spec['quality'] = assurance
            spec['delivery_brief'] = {**{k:quality_data[k] for k in ('plan','answers')},'assignment':quality.fit(quality_data),
                                      'role_routing': quality_data.get('role_routing')}
            if quality_data.get('amendments'):
                spec['delivery_brief']['amendments'] = quality_data['amendments']
        if plan:
            spec['workflow'] = plan
        if round_result:
            spec['round_result'] = round_result
        if pending_round:
            spec['pending_round_review'] = pending_round
        if replace_held:
            spec = {**spec,'release_review':{'at':old['hold_at'],'reason':old['hold_reason'],'prior_ticket':old['ticket']}}
        return save_revision(base,archive,work,spec,issued,old.get('review_events',[]) if old else [],verify_source,work)


ROUND_WORDS = r'(?:本轮|这一轮|这个阶段)'
FINAL_WORDS = r'(?:全任务|整个任务|最终交付|终验)'
APPROVAL = r'(?:验收通过|通过|approve|approved)'
RETURN = r'(?:不通过|退回|reject|request changes)'


def feedback_intent(message):
    """Recognize a clear decision from the full reply."""
    reply = message.strip()
    scopes = f'(?:{ROUND_WORDS}|{FINAL_WORDS})'
    ending = r'[。.!！]?'
    if re.fullmatch(fr'(?:可以[，, ]*)?(?:{scopes}|(?:这|本|当前)版)?{APPROVAL}{ending}',reply,re.I):
        return 'approve'
    if re.fullmatch(fr'{APPROVAL}{scopes}{ending}',reply,re.I):
        return 'approve'
    if re.match(fr'^(?:{scopes}|(?:这|本)版)?(?:验收)?{RETURN}(?:{scopes})?(?=$|[\s:：，,。.!！])',reply,re.I):
        return 'return'
    return None


def feedback_scope(message):
    """If the user names a review scope, only that scope can advance."""
    reply = re.sub(r'^可以[，, ]*','',message.strip())
    initial = re.split(r'[：:，,。.!！]',reply,maxsplit=1)[0].strip()
    for scope, words in (('round',ROUND_WORDS),('final',FINAL_WORDS)):
        if re.fullmatch(fr'(?:{words}(?:{APPROVAL}|{RETURN})|(?:{APPROVAL}|{RETURN}){words})',initial,re.I):
            return scope
    return None


def affected_items(work, selected):
    rows = {row['id']:row for row in business_rows(work,flow_of(work))}
    if selected is not None:
        if (not isinstance(selected,list) or not selected or any(not isinstance(ident,str) for ident in selected)
                or len(set(selected))!=len(selected) or set(selected)-rows.keys()):
            raise ValueError('退回只可重开该送审修订中的真实待办 ID')
    affected = checklist.downstream_items(rows.values(),selected if selected is not None else rows)
    return {ident:row_proof(work,rows[ident])[1] for ident in rows if ident in affected and rows[ident]['done']}


def feedback(base, archive, ticket, request):
    message = request.get('message')
    text(message,'用户反馈原文')
    event = text(request.get('event_id'),'当前用户消息的可定位标识')
    decision = request.get('decision')
    observed = feedback_intent(message)
    excerpt = request.get('decision_text')
    if request.get('review_ticket',ticket)!=ticket:
        raise ValueError('反馈所在会话的验收修订与指定票据不一致')
    if decision == 'approve':
        if observed != 'approve':
            raise ValueError('请依据完整的明确通过原文登记，或请用户在当前验收页点击通过')
    elif decision != 'return' or observed == 'approve' or (observed is None and (
            not isinstance(excerpt,str) or excerpt not in message or feedback_intent(excerpt) != 'return')):
        raise ValueError('用户验收决定须有可核对原文，普通确认和状态消息不关任务')
    if decision=='approve' and ('affected' in request or 'to' in request):
        raise ValueError('用户通过不能同时转派修订')
    record = {k:request[k] for k in ('decision','event_id','message','decision_text','affected','to') if k in request}
    record.update(ticket=ticket,event_id=event,provenance='user_message_recorded')
    digest = state.sha(state.canonical(record))
    with state.short_lock(base):
        workbench_lifecycle.require_open(base)
        head = current(base)
        if not head:
            raise ValueError('找不到已送达用户的验收修订')
        events = head.get('review_events',[])
        snapshot = base / local(base,head['snapshot'])
        spec = check_snapshot(snapshot,head)
        for prior in events:
            if prior['event_id']==event:
                if prior['digest']==digest and prior['result_revision']==head['revision']:
                    return {**result_for(base,head,spec),'feedback_result':'ALREADY_RECORDED'}
                raise ValueError('此用户消息已使用，不能用于其他验收修订')
        if head['state']!='AWAIT_USER_REVIEW' or head['ticket']!=ticket:
            raise ValueError('须对当前已送用户验收的准确修订记录决定')
        record['recorded_at'] = state.stamp()
        scope = head.get('review_scope') or 'final'
        named = feedback_scope(message)
        if named and named != scope:
            raise ValueError('回复中的验收范围与当前送审范围不同，请核对本轮或全任务')
        record['review_scope'] = scope
        accepted = decision=='approve'
        audit = {'event_id':event,'digest':digest,'result_revision':head['revision']+int(not accepted),'receipt':record}
        events = [*events,audit]
        if accepted:
            updated = {**head,'state':'OFFERED' if scope == 'round' else 'DONE','review_events':events}
            updated['round_feedback' if scope == 'round' else 'user_feedback'] = record
            state.atomic_file(base/'CURRENT.json',state.canonical(updated))
            return result_for(base,updated,spec)
        selection = request.get('affected')
        if scope == 'round':
            round_items = spec['workflow']['round']['items']
            if selection is not None and (not isinstance(selection,list) or any(item not in round_items for item in selection)):
                raise ValueError('本轮退回须指向本轮待办')
            selection = round_items if selection is None else selection
            record['next_receiver'] = head['receiver']
        record['previous_proofs'] = affected_items(snapshot/'files',selection)
        record['reopen'] = list(record['previous_proofs'])
        receiver = identifier(request.get('to') or head['return_to'])
        issued = {**spec['issued'],'state':'OFFERED','revision':head['revision']+1,'parent_ticket':ticket,
                  'receiver':receiver,'return_to':None,'review_scope':None,'at':record['recorded_at']}
        followup = {**spec,'returned_review':record,'stage':'修订用户退回的结果',
                    'next':'核对用户意见和已重开的验收项，修订、复验并重新送审。'}
        if spec.get('quality'):
            plan = spec['delivery_brief']['plan']
            if receiver!=plan['producer']:
                raise ValueError('终验退回给原生产端，保持独立核验')
            followup['quality'] = {**spec['quality'],'phase':'repairing','blockers':[], 'repeat_ids':[]}
        return save_revision(base,archive,snapshot/'files',followup,issued,events)


def reopen_for_feedback(work, record):
    path = state.native_path(work/'PENDING.md')
    if record['reopen']:
        raw = path.read_bytes()
        encoding = 'utf-8-sig' if raw.startswith(b'\xef\xbb\xbf') else 'utf-8'
        queue = checklist.reopen_items(raw.decode(encoding),record['reopen'])
        state.atomic_file(path,queue.encode(encoding))
    state.atomic_file(work/REVIEW_NOTE,state.canonical(record))


def seed_working_copy(work, snapshot, head, session):
    """Create a runnable copy once. Immutable inputs remain separate from ongoing edits."""
    relative=f'.erp-handoffs/{head["project"]}/{head["task"]}/work/{snapshot.name}'
    dest=work/local(work,relative)
    marker=dest/'RELAY.origin.json'
    identity={'project':head['project'],'task':head['task'],'ticket':head['ticket']}
    target = state.native_path(dest)
    if target.exists():
        if state.read_json(marker)!=identity:
            raise ValueError('接手工作副本位置已被其他任务占用')
        return dest
    target.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.work-',dir=target.parent) as temp:
        stage=Path(temp)/'workspace'
        shutil.copytree(state.native_path(snapshot/'files'),state.native_path(stage))
        if (stage/'RELAY.origin.json').exists():
            raise ValueError('交接件使用了接手系统的保留名称')
        plan=stage/'TASK_FLOW.json'
        if plan.is_file():
            data=state.read_json(plan)
            data.update(session_id=session,driver_session=session)
            data.pop('driver_generation',None)
            data.pop('bind_next',None)
            state.atomic_file(plan,state.canonical(data))
        spec = state.read_json(snapshot/'checkpoint.json')
        if spec.get('returned_review'):
            reopen_for_feedback(stage,spec['returned_review'])
            if plan.is_file():
                for ident in spec['returned_review']['reopen']:
                    data.get('blocked',{}).pop(ident,None)
                    data.get('progress',{}).pop(ident,None)
                    data.setdefault('next',{})[ident] = '按 relay-review.json 的用户意见修订并留下本版复验证据'
                state.atomic_file(plan,state.canonical(data))
        state.atomic_file(stage/'RELAY.origin.json',state.canonical(identity))
        stage.rename(target)
    return dest


def claim(base, work, agent, session, ticket):
    with state.short_lock(base):
        workbench_lifecycle.require_open(base)
        pending_snap = base/local(base, 'CURRENT.json')
        head = current(base)
        if head is None or head['ticket']!=ticket or head['receiver']!=agent:
            raise ValueError('旧提示词、错误接收端或任务尚未发出')
        original=base/local(base,head['snapshot'])
        spec=check_snapshot(original,head)
        dest=work / local(work, f'.erp-handoffs/{head["project"]}/{head["task"]}/{original.name}')
        if head['state']=='ACTIVE':
            if head['session']!=session or Path(head['local_snapshot'])!=dest:
                raise ValueError('该修订已由另一会话领取')
            check_snapshot(dest,head)
            seed_working_copy(work,dest,head,session)
            return {**result_for(base,head,spec),'claim':'RESUME_EXISTING'}
        if head['state']!='OFFERED':
            raise ValueError('该修订当前不可领取')
        if head.get('review_scope') == 'round':
            accepted = head.get('round_feedback',{})
            if accepted.get('review_scope') != 'round' or accepted.get('decision') != 'approve' or accepted.get('ticket') != ticket:
                raise ValueError('此轮缺少当前修订的用户通过凭据')
        target=state.native_path(dest)
        if not target.exists():
            target.parent.mkdir(parents=True,exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.copy-',dir=target.parent) as temp:
                staged=Path(temp)/'snapshot'
                shutil.copytree(state.native_path(original),state.native_path(staged))
                check_snapshot(staged,head)
                staged.rename(target)
        check_snapshot(dest,head)
        working=seed_working_copy(work,dest,head,session)
        from workbench import bind
        bind(working,base,agent,session,ticket,spec,'claim')
        record={**head,'state':'ACTIVE','owner':agent,'session':session,'workspace':str(work),
                'local_snapshot':str(dest),'continuation_workspace':str(working),'claimed_at':state.stamp()}
        state.atomic_file(base/'CURRENT.json',state.canonical(record))
        return {**result_for(base,record,spec),'claim':'NEW'}


def resume(base, work, agent, previous, session, ticket):
    """Move publication ownership to a user-selected replacement session."""
    with state.short_lock(base):
        workbench_lifecycle.require_open(base)
        head=current(base)
        if (head is None or head['state']!='ACTIVE' or head['ticket']!=ticket or head['owner']!=agent
                or Path(head['workspace']).resolve()!=work):
            raise ValueError('换模型须绑定当前任务、接收端及工作区')
        spec=check_snapshot(base/local(base,head['snapshot']),head)
        check_snapshot(Path(head['local_snapshot']),head)
        if head['session']==session and head.get('previous_session')==previous:
            return {**result_for(base,head,spec),'claim':'RESUME_EXISTING'}
        if head['session']!=previous or previous==session:
            raise ValueError('旧会话与当前持有人不符')
        working=Path(head['continuation_workspace'])
        plan=working/'TASK_FLOW.json'
        if plan.is_file():
            with state.short_lock(working/'.protocol-state'):
                data=state.read_json(plan)
                if data.get('session_id') not in (previous,session):
                    raise ValueError('续接副本工作流已另行绑定，请核对')
                data.update(session_id=session,driver_session=session)
                data.pop('driver_generation',None)
                state.atomic_file(plan,state.canonical(data))
        from workbench import bind
        previous_plan = collaboration.recorded_plan(base,agent,previous,ticket)
        bind(working,base,agent,session,ticket,spec,'resume',previous_plan)
        updated={**head,'session':session,'previous_session':previous,'resumed_at':state.stamp()}
        state.atomic_file(base/'CURRENT.json',state.canonical(updated))
        return {**result_for(base,updated,spec),'claim':'RESUMED'}


def inspect(base):
    # Use the atomic snapshot pointer. All referenced revisions are immutable by convention and checked on read.
    head=current(base)
    if not head:
        brief = quality.load(base)
        if brief:
            return {'state':'CLARIFICATION' if quality.unanswered(brief) else 'PREPARING',
                    'delivery_brief':brief,'quality':quality.view(brief,None,None,'IN_PROGRESS')}
        raise ValueError('找不到共同归档交接记录')
    snapshot=base/local(base,head['snapshot'])
    spec=check_snapshot(snapshot,head)
    if head['state']=='DONE' and (head.get('user_feedback',{}).get('decision')!='approve'
                                  or head['user_feedback'].get('ticket')!=head['ticket']):
        raise ValueError('关闭状态缺当前修订的用户通过记录')
    result = result_for(base,head,spec)
    result['handoff'] = handoff_view(base,head)
    brief = quality.load(base)
    if brief:
        result['quality_status'] = quality.view(brief,spec.get('quality'),head['ticket'],head['state'],base,head)
    lifecycle = workbench_lifecycle.view(head,workbench_lifecycle.history(base))
    if lifecycle['voided']:
        result.update(state='VOIDED', original_state=head['state'], prompt=None, owner_prompt=None,
                      lifecycle=lifecycle)
    return result


def outgoing_status(work, session, task_id):
    """Identify a deliberate wait for the same local queue and published revision."""
    from relay_receiver import delivery_status
    marker = work / OUTGOING
    if not marker.is_file():
        return None
    try:
        link = state.read_json(marker)
        if link['session']!=session or link['task']!=task_id:
            return None
        base = location(Path(link['archive']),link['project'],task_id)
        head = current(base)
        if head is None or head['revision']<link['revision']:
            return None
        spec_path = base / local(base,link['snapshot']+'/checkpoint.json')
        if state.file_sha(spec_path)!=link['ticket']:
            return None
        spec = state.read_json(spec_path)
        if spec['workspace']!=str(work) or spec['issued']['session']!=session:
            return None
        if head['revision']==link['revision'] and head['ticket']!=link['ticket']:
            return None
        if 'PENDING.md' in spec['files'] and state.file_sha(work/'PENDING.md')!=spec['files']['PENDING.md']['sha256']:
            return None
        if head['ticket']==link['ticket'] and head['state'] in ('AWAIT_USER_REVIEW','DONE'):
            return {'state':head['state'],'ticket':link['ticket'],'base':str(base)}
        if head['ticket']==link['ticket'] and head['state']=='OFFERED':
            return {'state':'OFFERED','ticket':head['ticket'],'base':str(base),
                    'revision':head.get('revision'),'receiver':head.get('receiver'),'session':session,
                    'delivery':delivery_status(base,head)}
        if spec['issued']['state']=='OFFERED' or head.get('round_feedback') or head['revision']>link['revision']:
            return {'state':'TRANSFERRED','ticket':link['ticket'],'base':str(base),
                    'revision':head.get('revision'),'receiver':head.get('receiver'),'session':session,
                    'delivery':delivery_status(base,head)}
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return None


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive-root')
    parser.add_argument('--project')
    parser.add_argument('--task')
    parser.add_argument('--self-test',action='store_true')
    sub=parser.add_subparsers(dest='action')
    writer=sub.add_parser('publish')
    getter=sub.add_parser('claim')
    successor=sub.add_parser('resume')
    sub.add_parser('inspect')
    sub.add_parser('prompt')
    pause=sub.add_parser('hold')
    for name in ('agent','session','ticket','reason'):
        pause.add_argument('--'+name,required=True)
    feedback_cmd = sub.add_parser('feedback')
    feedback_cmd.add_argument('--ticket',required=True)
    feedback_cmd.add_argument('--record',type=Path,required=True)
    quality_commands = ('prepare','clarify','assign','self-check','review')
    quality_parsers = []
    for name in quality_commands:
        quality_parser = sub.add_parser(name)
        quality_parser.add_argument('--request',type=Path,required=True)
        quality_parser.add_argument('--ticket')
        quality_parsers.append(quality_parser)
    for cmd in (writer,getter,successor,*quality_parsers):
        cmd.add_argument('--agent',required=True)
        cmd.add_argument('--session',required=True)
        cmd.add_argument('--workspace',type=Path,required=True)
    destination=writer.add_mutually_exclusive_group(required=True)
    destination.add_argument('--to')
    destination.add_argument('--review','--finish',dest='review',action='store_true')
    writer.add_argument('--return-to')
    writer.add_argument('--request',type=Path,required=True)
    writer.add_argument('--parent-ticket')
    writer.add_argument('--replace-held',action='store_true')
    getter.add_argument('--ticket',required=True)
    successor.add_argument('--ticket',required=True)
    successor.add_argument('--previous-session',required=True)
    args=parser.parse_args()
    if args.self_test:
        from test_relay import self_test
        return self_test()
    if not (args.project and args.task and args.action):
        parser.error('需要 --project、--task 及子命令')
    try:
        archive=local_root(archive_root(args.archive_root)[0])
        base=location(archive,args.project,args.task)
        if args.action=='inspect':
            result=inspect(base)
        elif args.action=='prompt':
            head=current(base)
            block=handoff_block(base,head['ticket'] if head else None)
            if not block:
                raise ValueError('当前没有可交接的待领取修订；旧票据、已领取或已退回修订不再生成提示')
            result={'state':head['state'],'revision':head['revision'],'ticket':head['ticket'],
                    'receiver':head['receiver'],'prompt':block,'handoff':inspect(base).get('handoff')}
        elif args.action=='hold':
            result=hold_offer(base,identifier(args.agent),args.session,args.ticket,args.reason)
        elif args.action=='feedback':
            result=feedback(base,archive,args.ticket,state.read_json(args.record))
        else:
            work=local_root(args.workspace)
            if not work.is_dir() or work==archive or work.is_relative_to(archive) or archive.is_relative_to(work):
                raise ValueError('接力需要独立于共同归档的现有工作区')
            agent=identifier(args.agent)
            session=text(args.session,'会话 ID')
            if args.action=='publish':
                receiver=identifier(args.to) if args.to else None
                result=publish(base,archive,args.project,args.task,work,agent,session,receiver,
                               state.read_json(args.request),args.parent_ticket,
                               identifier(args.return_to) if args.return_to else None,args.replace_held)
            elif args.action=='claim':
                result=claim(base,work,agent,session,args.ticket)
            elif args.action in quality_commands:
                result=quality_action(base,archive,args.action,work,agent,session,args.ticket,state.read_json(args.request))
            else:
                result=resume(base,work,agent,args.previous_session,session,args.ticket)
        print(state.canonical(result).decode('utf-8'))
        return 0
    except (ValueError, OSError, TypeError, KeyError, AttributeError) as exc:
        print(state.canonical({'state':'REJECT','reason':str(exc)}).decode('utf-8'))
        return 1


if __name__=='__main__':
    sys.exit(main())
