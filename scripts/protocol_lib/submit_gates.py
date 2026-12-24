"""Strict pre-submit / review exit gates: thinking record, hidden-issue hunt, pass tests.

Lives in its own module so quality.py stays small and focused. Never fabricates content for
the caller: every hypothesis, objection, finding and positive/negative standard must come from
the model, and every cited evidence file is verified on disk right now.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from . import checklist, state

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

HUNT_CATEGORIES = (
    'boundary',             # 空值/极值/异常类型/超长/编码与格式边界
    'failure_recovery',     # 报错路径/超时/重试/幂等/部分失败/中断恢复
    'state_concurrency',    # 状态一致性/并发写入/竞态/乱序/缓存与锁
    'compat_caller',        # 调用方契约/上下游兼容/旧配置与旧数据兼容
    'security_scope',       # 权限/注入/越权/路径越界/敏感信息/范围扩散
    'integration_flow',     # 真实入口端到端/跨模块联动/安装后实际路径
    'regression_side_effect',  # 相邻功能回归/顺手修改副作用/二阶影响
)
DOC_HUNT_CATEGORIES = (
    'ambiguity',                 # 歧义词/未定义术语/口径不一
    'missing_constraint',        # 遗漏约束/边界条件/异常场景
    'contradiction',             # 前后矛盾/目标与判据冲突
    'unverifiable_criterion',    # 判据无法客观验证或不可测
    'non_goal_scope',            # 越出本轮 non_goals/范围蔓延
    'downstream_execution_risk', # 下游照此执行会踩的坑/依赖未声明
    'assumption_gap',            # 未证实的隐含假设
    'audience_mismatch',         # 读者读不懂/交付格式不符
)
ESCAPE_KINDS = ('repair_regression', 'prior_untestable_now_verified', 'frozen_criterion_missed_initially')

_VAGUE_EXACT = re.compile(
    r'^(?:符合|满足|达到)(?:预期|要求|标准|规范|设计)(?:即可|就行)?$'
    r'|^(?:正常|正确|无误)(?:运行|工作|显示|输出|通过)?(?:即可|就行)?$'
    r'|^(?:修|改)(?:好|完)(?:了|即可|就行)?$'
    r'|^测试(?:通过|正常|无误)$'
    r'|^按(?:原|之前)?(?:要求|标准|规范)(?:修改|复验|检查|处理)?(?:即可)?$'
    r'|^重新?(?:测试|检查|验证|运行)(?:一下|即可)?$'
    r'|^(?:ok|okay|pass|passed|done|fixed|good|yes)[.!。!]*$',
    re.I,
)


def is_vague(value) -> bool:
    if not isinstance(value, str):
        return True
    compact = re.sub(r'\s+', '', value.strip())
    if not compact:
        return True
    return bool(_VAGUE_EXACT.fullmatch(compact))


def req_text(value, label: str, min_len: int, *, non_vague: bool = True) -> str:
    if not isinstance(value, str) or len(value.strip()) < min_len:
        raise ValueError(f'{label} 须为至少 {min_len} 字的具体说明（当前值={value!r}），不能写套话或空字符串')
    s = value.strip()
    if non_vague and is_vague(s):
        raise ValueError(f'{label} 太笼统（{s!r}）：必须写出可观察的具体标准/命令/数值/文件位置，例如「pytest tests/test_x.py 退出码 0 且输出含 105」')
    return s


def evidence_ref(work, reference) -> dict:
    path, _ = checklist.evidence_reference(reference)
    name = Path(path.replace('\\', '/')).as_posix()
    root = Path(work)
    return {'reference': reference, 'path': name,
            'sha256': checklist.evidence(root, reference),
            'file_sha256': state.file_sha(root / name)}


def validate_thinking(stage: str, text: str, record, domain: str = 'engineering',
                      deliverable: str = 'implementation') -> dict:
    try:
        import thinking_router
    except ImportError as exc:
        raise ValueError('缺少思维路由器 scripts/thinking_router.py，无法校验 thinking 记录: ' + str(exc))
    return thinking_router.validate_thinking(stage, text, record, domain=domain, deliverable=deliverable)


def _check_no_unresolved(request: dict) -> None:
    unresolved = request.get('unresolved_defects')
    if unresolved:
        raise ValueError('self-check 声明仍有 unresolved_defects 未解决缺陷，禁止送审：先修完并复验后再提交 self-check')
    audit = request.get('hidden_audit')
    if isinstance(audit, dict) and audit.get('no_unresolved_defects') is not True:
        raise ValueError('hidden_audit.no_unresolved_defects 必须为 true（确认没有已知未修复缺陷后才允许送审）')


def validate_hidden_audit(work, request: dict, deliverable: str = 'implementation') -> dict:
    """Validate producer hidden-issue hunt and adversarial self-review.

    Two evidence-backed modes (both bind to real files on disk right now):
      A. probe_run_id + probes:[{id/run_probe_id, hypothesis}] — uses logs produced by
         scripts/probe_runner.py run, verifies artifacts have not changed since probing.
      B. inline probes:[{category, hypothesis, method, evidence, observed, outcome}] —
         for deliverables inspected via files/logs (supports file#L line references).
    Plus >=2 adversarial objections with evidence and disposition refuted/fixed.
    """
    if not isinstance(request.get('hidden_audit'), dict):
        raise ValueError('self-check 缺少 hidden_audit（自审后的隐藏问题狩猎）：须按 ≥4 类攻击面向量做实测核查并留证据，'
                         '同时给出 ≥2 条对抗式异议及反驳/修复证据；先运行 scripts/gate_kit.py --stage self_check 查看模板，'
                         '或用 scripts/probe_runner.py 执行探针')
    audit = request['hidden_audit']
    _check_no_unresolved(request)
    is_doc = deliverable == 'plan'
    allowed = DOC_HUNT_CATEGORIES if is_doc else HUNT_CATEGORIES

    run_id = audit.get('probe_run_id')
    mode = 'probe_run' if run_id else 'manual_files'
    items = audit.get('probes')
    if not isinstance(items, list) or len(items) < 4:
        raise ValueError('hidden_audit.probes 至少 4 个不同攻击面向量的核查记录（不能只做正例就交）')

    norm_probes = []
    if mode == 'probe_run':
        import probe_runner
        run_doc, selected = probe_runner.verify_run(work, run_id, None)
        for row in items:
            if not isinstance(row, dict):
                raise ValueError('hidden_audit.probes 每项须为对象')
            pid = row.get('id') or row.get('run_probe_id')
            if not isinstance(pid, str) or pid not in selected:
                raise ValueError(f'hidden_audit.probes 引用了探针运行 {run_id} 中不存在的探针 id: {pid!r}')
            rec = selected[pid]
            cat = rec.get('category')
            if cat not in allowed:
                raise ValueError(f'探针 {pid} 的 category={cat!r} 不在允许攻击面类别内：{list(allowed)}')
            hyp = req_text(row.get('hypothesis'), f'探针 {pid} 的 hypothesis（猜想会出什么隐藏问题）', 12)
            log_ev = evidence_ref(work, rec['log'])
            norm_probes.append({'id': pid, 'category': cat, 'hypothesis': hyp,
                                'method': f"probe_runner {rec.get('mode')}: {rec.get('command') or 'manual'}",
                                'observed': f"实测通过（退出码/匹配条件符合声明），日志 {rec['log']}",
                                'outcome': 'clean', 'evidence': log_ev})
        covered = {p['category'] for p in norm_probes}
        if len(covered) < 4:
            raise ValueError(f'hidden_audit 引用的探针覆盖类别只有 {len(covered)} 类（{sorted(covered)}），须 ≥4 个不同攻击面类别')
    else:
        seen_cat = set()
        pairs = []
        for idx, row in enumerate(items):
            if not isinstance(row, dict):
                raise ValueError('hidden_audit.probes 每项须为对象')
            cat = row.get('category')
            if cat not in allowed:
                raise ValueError(f'hidden_audit.probes[{idx}] category={cat!r} 不在允许类别内：{list(allowed)}')
            seen_cat.add(cat)
            hyp = req_text(row.get('hypothesis'), f'{cat} 的 hypothesis', 12)
            method = req_text(row.get('method'), f'{cat} 的 method（实际怎么查的）', 8)
            observed = req_text(row.get('observed'), f'{cat} 的 observed（实际看到了什么）', 10)
            outcome = row.get('outcome', 'clean')
            if outcome not in ('clean', 'fixed'):
                raise ValueError(f'{cat} 的 outcome 只能是 clean 或 fixed：发现真实问题请先修复并复验为 clean/fixed 再送审')
            ev = evidence_ref(work, row.get('evidence'))
            entry = {'category': cat, 'hypothesis': hyp, 'method': method, 'observed': observed,
                     'outcome': outcome, 'evidence': ev}
            if outcome == 'fixed':
                entry['fix_note'] = req_text(row.get('fix_note'), f'{cat} 修复后复验说明 fix_note', 10)
            norm_probes.append(entry)
            pairs.append((ev['path'], ev['sha256']))
        if len(seen_cat) < 4:
            raise ValueError(f'hidden_audit.probes 只覆盖了 {len(seen_cat)} 个攻击面类别（{sorted(seen_cat)}），至少覆盖 4 个不同类别：{list(allowed)}')
        if len(set(pairs)) < min(3, len(norm_probes)):
            raise ValueError('hidden_audit 各探针证据全部指向同一份文件的同一内容，无法证明逐项实测；请用 probe_runner 逐探针生成独立日志，或引用 file#L行号 的具体证据行')

    hyps = [p['hypothesis'] for p in norm_probes]
    if len(set(hyps)) != len(hyps):
        raise ValueError('hidden_audit 各探针 hypothesis 存在完全重复：每个攻击面须写针对本任务的具体风险猜想，不能复制同一句')

    objs = audit.get('adversarial_objections')
    if not isinstance(objs, list) or len(objs) < 2:
        raise ValueError('hidden_audit.adversarial_objections 至少需要 2 条针对本交付的最强对抗异议（站在挑剔审核端角度挑刺），并给出证据')
    norm_objs = []
    for idx, ob in enumerate(objs):
        if not isinstance(ob, dict):
            raise ValueError('adversarial_objections 每项须为对象')
        objection = req_text(ob.get('objection'), f'adversarial_objections[{idx}].objection', 12)
        disp = ob.get('disposition')
        if disp not in ('refuted', 'fixed'):
            raise ValueError(f'adversarial_objections[{idx}].disposition 只能是 refuted（有证据反驳）或 fixed（已修复并复验），不能用「不重要」放过疑点')
        reason_label = '反驳依据理由' if disp == 'refuted' else '修复与复验说明'
        reason = req_text(ob.get('reason'), f'adversarial_objections[{idx}].reason（{reason_label}）', 10)
        ev = evidence_ref(work, ob.get('evidence'))
        norm_objs.append({'objection': objection, 'disposition': disp, 'reason': reason, 'evidence': ev})
    if len({o['objection'] for o in norm_objs}) != len(norm_objs):
        raise ValueError('adversarial_objections 的异议内容重复，请列出不同的最强攻击点')

    ev_paths = sorted({p['evidence']['path'] for p in norm_probes} | {o['evidence']['path'] for o in norm_objs})
    return {
        'mode': mode,
        'probe_run_id': run_id if mode == 'probe_run' else None,
        'probes': norm_probes,
        'adversarial_objections': norm_objs,
        'evidence_paths': ev_paths,
        'no_unresolved_defects': True,
        'categories_covered': sorted({p['category'] for p in norm_probes}),
    }


def verify_hidden_audit(work, record: dict) -> None:
    """Re-verify stored hidden audit on publish: no edited evidence, no changed probed artifacts."""
    if not isinstance(record, dict):
        raise ValueError('自检缺少 hidden_audit 记录，请重新执行 self-check')
    for row in list(record.get('probes') or []) + list(record.get('adversarial_objections') or []):
        ev = row.get('evidence') if isinstance(row, dict) else None
        if not isinstance(ev, dict):
            raise ValueError('hidden_audit 证据记录损坏，请重新 self-check')
        now = evidence_ref(work, ev['reference'])
        if now != ev:
            raise ValueError('自检后 hidden_audit 证据发生变化，请重新执行 self-check')
    if record.get('mode') == 'probe_run' and record.get('probe_run_id'):
        import probe_runner
        ids = [p.get('id') for p in (record.get('probes') or []) if p.get('id')]
        probe_runner.verify_run(work, record['probe_run_id'], ids)


def validate_expected(value, label: str = '通过应看到的结果') -> str:
    return req_text(value, label, 3)


def validate_pass_test(row: dict, ident: str) -> dict:
    pt = row.get('pass_test')
    if not isinstance(pt, dict):
        raise ValueError(f'审核非通过项 {ident} 缺少 pass_test（下次送审必须满足的准出判据）：'
                         '须写明 verify_by（怎么验/命令或入口）、positive（正例看到什么算过，含具体值/退出码/文件）、'
                         'negative（反例出现什么必须拒），不能只写「符合预期」')
    verify_by = req_text(pt.get('verify_by'), f'{ident}.pass_test.verify_by', 10)
    positive = req_text(pt.get('positive'), f'{ident}.pass_test.positive（正例通过标准）', 10)
    negative = req_text(pt.get('negative'), f'{ident}.pass_test.negative（反例拒绝标准）', 10)
    if positive == negative:
        raise ValueError(f'{ident}.pass_test 的正例与反例标准不能相同')
    scope = pt.get('scope')
    norm_scope = []
    if isinstance(scope, str) and scope.strip():
        norm_scope = [scope.strip()]
    elif isinstance(scope, list):
        norm_scope = [req_text(x, f'{ident}.pass_test.scope 项', 2) for x in scope]
    elif scope is not None:
        raise ValueError(f'{ident}.pass_test.scope 须为字符串或字符串数组')
    return {'verify_by': verify_by, 'positive': positive, 'negative': negative, 'scope': norm_scope}


def validate_escape_note(row: dict, ident: str) -> dict:
    note = row.get('escape_note')
    if not isinstance(note, dict):
        raise ValueError(f'复审新出现的阻断 {ident} 缺少 escape_note：须说明 {{kind_reason, why_missed}} '
                         f'（kind_reason 取值 {list(ESCAPE_KINDS)}，why_missed 解释为何上轮未指出，防止挤牙膏式分轮找问题）')
    kind_reason = note.get('kind_reason')
    if kind_reason not in ESCAPE_KINDS:
        raise ValueError(f'{ident}.escape_note.kind_reason 须为 {list(ESCAPE_KINDS)} 之一')
    why = req_text(note.get('why_missed'), f'{ident}.escape_note.why_missed', 12)
    return {'kind_reason': kind_reason, 'why_missed': why}


def build_review_exit(request: dict, blockers: list[dict]) -> dict:
    canonical = []
    for b in blockers:
        pt = b.get('pass_test') or {}
        canonical.append(f"[{b['id']}] 入口：{b.get('entry') or b.get('object') or '原失败入口'}；"
                         f"验证：{pt.get('verify_by')}；通过看到：{pt.get('positive')}；"
                         f"拒绝信号（反例）：{pt.get('negative')}")
    if not blockers:
        return {'resubmit_conditions': [], 'reviewer_conditions': [], 'scope_freeze_ack': True, 'late_blockers': []}
    if request.get('scope_freeze_ack') is not True:
        raise ValueError('退回须确认 scope_freeze_ack=true：审核端承诺本次已按全部冻结判据一次找全阻断；'
                         '生产端满足全部 resubmit_conditions 且未引入新回归即判通过，不再以未冻结主观偏好追加退回')
    extra = request.get('resubmit_conditions')
    if not isinstance(extra, list) or not extra or len(extra) > 30:
        raise ValueError('退回须在 resubmit_conditions 给出至少 1 条（至多 30 条）整体送审准入条件字符串，'
                         '例如「python -m unittest 全绿且新增用例覆盖 E-01/E-02 原失败入口」；除逐项判据外还要写清整体准出门槛')
    reviewer_conditions = [req_text(c, f'resubmit_conditions[{i}]', 10) for i, c in enumerate(extra)]
    merged = canonical + [c for c in reviewer_conditions if c not in canonical]
    late = [{'id': b['id'], **b['escape_note']} for b in blockers if isinstance(b.get('escape_note'), dict)]
    return {'resubmit_conditions': merged, 'reviewer_conditions': reviewer_conditions,
            'scope_freeze_ack': True, 'late_blockers': late}


def validate_plain_handoff(work, draft: dict) -> dict:
    """Gate for cross-agent `publish --to` that is NOT covered by a quality contract.

    Prevents blind handoff without self-check: requires concrete completed evidence, explicit
    acceptance criteria for receiver, and stage='handoff' thinking record.
    """
    hc = draft.get('handoff_check')
    if not isinstance(hc, dict):
        raise ValueError('跨端移交（非质量合同内审核）缺少 handoff_check：须先自审已做项再给接手端明确判据，'
                         '包含 verified[{item, evidence}]、criteria_for_receiver[具体判据]、thinking（stage=handoff 思维记录）；'
                         '纯中途工作接力也须列明已完成证据与下一步判据')
    verified = hc.get('verified')
    if not isinstance(verified, list) or not verified:
        raise ValueError('handoff_check.verified 至少给出 1 条 {item, evidence} 已完成且已自审的证据')
    norm_verified = []
    for i, row in enumerate(verified):
        if not isinstance(row, dict):
            raise ValueError('handoff_check.verified 项须为对象')
        norm_verified.append({'item': req_text(row.get('item'), 'handoff_check.verified.item', 2),
                              'evidence': evidence_ref(work, row.get('evidence'))})
    crits = hc.get('criteria_for_receiver')
    if not isinstance(crits, list) or not crits:
        raise ValueError('handoff_check.criteria_for_receiver 须给出至少 1 条接手端完成判据（达到什么标准算完成）')
    norm_crits = [req_text(c, f'criteria_for_receiver[{i}]', 10) for i, c in enumerate(crits)]
    goal_text = ' '.join(str(draft.get(k) or '') for k in ('goal', 'stage', 'next'))
    thinking = validate_thinking('handoff', goal_text, hc.get('thinking'))
    return {'verified': norm_verified, 'criteria_for_receiver': norm_crits, 'thinking': thinking}
