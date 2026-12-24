# -*- coding: utf-8 -*-
"""r24: complete resubmission contract (修复再送审契约) + frozen-entry re-verification.

When an independent review returns blockers, the producer must repair EVERY registered
item / sub-issue and re-verify it through the ORIGINAL failing entry (not by editing a
self-reported `after`).  This module turns review blockers into a structured contract and
re-evaluates the CURRENT candidate on disk; quality.self_check / candidate call it so an
unchanged, unrelated, partially-fixed or fake-evidence resubmission is rejected.

Sub-issue identity is stable: plan item + kind + object + entry + frozen observation hash,
so multiple defects on the same artifact can never substitute for one another.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from . import state

_FIELD_OBS = re.compile(r'([A-Za-z_][\w.\-]{0,63})\s*(?:=|:|：|＝)\s*["\'`]?([^\s,，;；|"\'`]+)')
_FIELD_PAT = {
}


def _field_pattern(field: str):
    key = field
    if key not in _FIELD_PAT:
        _FIELD_PAT[key] = re.compile(r'(?<![A-Za-z0-9_.\-])' + re.escape(field) +
                                     r'\s*(?:=|:|：|＝)\s*["\'`]?([^\s,，;；|"\'`]+)')
    return _FIELD_PAT[key]


def _expected_for(field: str, expected: str):
    pat = re.compile(re.escape(field) +
                     r'\s*(?:等于|应为|须为|需要为|必须为|改为|为|＝|=|:|：|must\s+be|equals?)\s*["\'`“]?([^\s,，。.;；|"\'`”]+)')
    m = pat.search(expected or '')
    if not m:
        return None
    return m.group(1).strip('`"\'“”')


def derive_verification(plan, row, work):
    """Build a machine-verifiable spec from the review finding (object/entry/observed/expected)."""
    probe = row.get('probe')
    obj = row.get('object') if isinstance(row.get('object'), str) and row.get('object').strip() else ''
    entry = row.get('entry') if isinstance(row.get('entry'), str) else ''
    if isinstance(probe, dict) and probe.get('mode') in ('field_equals', 'contains', 'regex'):
        spec = dict(probe)
        spec.setdefault('object', obj)
        spec.setdefault('entry', entry)
        return spec
    obs = str(row.get('observation') or '')
    expected = str(row.get('expected') or '')
    observed_value = row.get('observed_value')
    field = None
    val = None
    m = _FIELD_OBS.search(obs)
    if m:
        field, val = m.group(1), m.group(2).strip('`"\'')
    if field is None and observed_value is not None:
        # observation is a bare value; try to recover the field from expected/observed text
        for cand in (obs, expected):
            mm = _FIELD_OBS.search(cand)
            if mm:
                field, val = mm.group(1), mm.group(2).strip('`"\'')
                break
    if field:
        ev = _expected_for(field, expected)
        if ev is None and observed_value is not None and obs:
            # generic form: "field 等于 VALUE"
            mm = re.search(r'([A-Za-z_][\w.\-]{0,63})\s*(?:等于|应为|须为|为)\s*([^\s，,。.;；]+)', expected)
            if mm and mm.group(1) == field:
                ev = mm.group(2).strip('`"\'')
        if ev is not None and str(ev) != str(observed_value if observed_value is not None else val):
            return {'mode': 'field_equals', 'object': obj or (plan.get('artifacts') or [''])[0],
                    'field': field, 'observed_value': None if observed_value is None else str(observed_value),
                    'expected_value': str(ev), 'entry': entry}
    if observed_value is not None and expected:
        mm = re.search(r'([A-Za-z_][\w.\-]{0,63})\s*(?:等于|应为|须为|为|＝|=)\s*["\'`“]?([^\s,，。.;；|"\'`”]+)', expected)
        if mm:
            return {'mode': 'field_equals', 'object': obj or (plan.get('artifacts') or [''])[0],
                    'field': mm.group(1), 'observed_value': str(observed_value),
                    'expected_value': mm.group(2).strip('`"\'“”'), 'entry': entry}
    return {'mode': 'semantic', 'object': obj or (plan.get('artifacts') or [''])[0],
            'entry': entry, 'observed_value': None if observed_value is None else str(observed_value)}


def build_contract(plan, blockers, work, candidate_signature, review_no, previous=None, exit_info=None):
    """Create the complete resubmission contract for one review return."""
    issues = []
    for row in blockers:
        if not isinstance(row, dict):
            continue
        item = row.get('id')
        kind = row.get('kind', 'defect')
        obj = row.get('object') if isinstance(row.get('object'), str) and row.get('object').strip() else ''
        entry = row.get('entry') if isinstance(row.get('entry'), str) else ''
        obs = str(row.get('observation') or '')
        observed_value = row.get('observed_value')
        sub = row.get('sub_issue') if isinstance(row.get('sub_issue'), str) and row.get('sub_issue').strip() else None
        pt = row.get('pass_test') if isinstance(row.get('pass_test'), dict) else {}
        key = '|'.join([str(item), str(kind), obj, entry,
                        str(observed_value) if observed_value is not None else obs])
        rid = sub or (str(item) + '#' + hashlib.sha256(key.encode('utf-8')).hexdigest()[:8])
        verification = derive_verification(plan, row, work)
        if pt.get('verify_by'):
            verification['verify_by'] = pt['verify_by']
        target = verification.get('object') or obj
        original_sha = None
        if target:
            try:
                original_sha = state.file_sha(state.native_path(Path(work) / target))
            except (OSError, ValueError):
                original_sha = None
        fail_ev = row.get('failed_evidence') if isinstance(row.get('failed_evidence'), dict) else {}
        issues.append({
            'repair_id': rid,
            'item': item,
            'kind': kind,
            'object': target or obj,
            'entry': entry or 'evidence',
            'observation': obs,
            'observed_value': None if observed_value is None else str(observed_value),
            'expected': row.get('expected') or '',
            'next': row.get('next') or '',
            'pass_test': pt or None,
            'failed_evidence_sha256': fail_ev.get('sha256'),
            'failed_evidence_path': fail_ev.get('path'),
            'criterion': row.get('criterion') or (plan.get('items') or {}).get(item, ''),
            'original_artifact_sha256': original_sha,
            'original_candidate_signature': candidate_signature,
            'verification': verification,
            'evidence_type': 'defect-artifact-change' if kind == 'defect' else 'evidence-new-proof',
            'positive_example': (pt.get('positive') if pt.get('positive') else
                                 ('当前候选经原失败入口实测等于预期值 ' + str(verification.get('expected_value'))
                                  if verification.get('mode') == 'field_equals'
                                  else '按原失败入口复验并提交新的可定位证据')),
            'negative_example': ((pt.get('negative') if pt.get('negative') else
                                  ('仍为冻结失败实测值 ' + str(observed_value) if observed_value is not None
                                   else '同一失败观察或同一旧证据原样复报'))) + ' / 只改其他字段或重命名重打包',
            'reverify_items': sorted({item}),
        })
    for issue in issues:
        issue['same_artifact_siblings'] = sorted(
            x['repair_id'] for x in issues
            if x['repair_id'] != issue['repair_id'] and x.get('object') and x.get('object') == issue.get('object'))
    exit_info = exit_info if isinstance(exit_info, dict) else {}
    conditions = exit_info.get('resubmit_conditions')
    if not conditions:
        conditions = [f"[{i['item']}] 验证：{(i.get('pass_test') or {}).get('verify_by') or i.get('entry')}；"
                      f"通过看到：{i['positive_example']}；拒绝信号：{i['negative_example']}" for i in issues]
    return {'schema': 1, 'review_no': review_no, 'candidate_signature': candidate_signature,
            'required_items': sorted({i['item'] for i in issues if i.get('item')}),
            'resubmit_conditions': list(conditions),
            'scope_freeze_ack': bool(exit_info.get('scope_freeze_ack', True)),
            'issues': issues}


def evaluate_issue(work, issue):
    """Re-run the frozen entry against the CURRENT candidate. Returns (state, observed)."""
    spec = issue.get('verification') or {}
    mode = spec.get('mode')
    if mode == 'semantic':
        return 'semantic', None
    obj = spec.get('object') or issue.get('object') or ''
    if not isinstance(obj, str) or not obj.strip():
        return 'semantic', None
    root = Path(work).resolve()
    try:
        target = (root / obj.replace('\\', '/')).resolve()
        if not target.is_relative_to(root):
            return 'fail', 'object-outside-work'
        if not target.is_file():
            return 'fail', 'object-missing'
        content = target.read_text('utf-8', 'replace')
    except (OSError, ValueError):
        return 'fail', 'object-unreadable'
    if mode == 'field_equals':
        field = str(spec.get('field') or '')
        found = _field_pattern(field).findall(content)
        observed = found[-1].strip() if found else None
        return ('pass' if observed == str(spec.get('expected_value')) else 'fail'), observed
    if mode == 'contains':
        token = str(spec.get('token') or spec.get('expected_value') or '')
        ok = bool(token) and token in content
        return ('pass' if ok else 'fail'), ok
    if mode == 'regex':
        pattern = spec.get('pattern')
        ok = bool(pattern) and re.search(pattern, content, re.M) is not None
        return ('pass' if ok else 'fail'), ok
    return 'semantic', None


def verify_contract(work, contract, receipts):
    """Verify every registered sub-issue against the current candidate through frozen entries.

    receipts: list of producer repair rows from the self-check request. Returns (problems, states).
    """
    issues = (contract or {}).get('issues') or []
    problems = []
    states = {}
    for issue in issues:
        rid = issue.get('repair_id')
        item = issue.get('item')
        receipt = None
        for row in receipts or []:
            if not isinstance(row, dict):
                continue
            if row.get('repair_id') == rid or row.get('sub_issue') == rid:
                receipt = row
                break
        if receipt is None:
            for row in receipts or []:
                if isinstance(row, dict) and row.get('id') == item:
                    receipt = row
                    break
        if receipt is None:
            problems.append(f"缺少修复回执：{rid}（判据 {item}）")
            states[rid] = 'missing-receipt'
            continue
        state_now, observed = evaluate_issue(work, issue)
        states[rid] = state_now
        spec = issue.get('verification') or {}
        if state_now == 'fail':
            problems.append(
                f"{rid} 原失败入口复验未通过：{spec.get('object')} 的 {spec.get('field', spec.get('token', ''))} "
                f"当前实测={observed!r}，必须为 {spec.get('expected_value')!r}；仅改其他字段/重打包/自报 after 不算修复")
        if state_now == 'semantic':
            ev_sha = receipt.get('evidence_sha256')
            ev_path = receipt.get('evidence_path')
            old_sha = issue.get('failed_evidence_sha256')
            old_path = issue.get('failed_evidence_path')
            if old_sha and ev_sha and old_sha == ev_sha and (not old_path or ev_path == old_path):
                problems.append(f"{rid} 复验证据与审核冻结的失败证据完全相同（未重新实测）：须从原失败入口产生新证据")
            if not receipt.get('change') or len(str(receipt.get('change')).strip()) < 6:
                problems.append(f"{rid} 缺少具体的语义/非字段修复说明 change（不能空泛写已修复）")
        before = issue.get('observed_value')
        after = receipt.get('after')
        if before is not None and after is not None and str(after) == str(before):
            problems.append(f"{rid} 回执 after 与冻结失败值相同（{before}），未取得可核变化")
    return problems, states


def contract_markdown(contract):
    lines = ['# 完整再送审契约（REPAIR CONTRACT）', '',
             f"- schema: {contract.get('schema')}",
             f"- review_no: {contract.get('review_no')}",
             f"- 冻结候选摘要: {contract.get('candidate_signature')}",
             "- 要求: 逐项修复以下全部子问题；自检与发布都会用原失败入口在当前候选上重新实测；",
             "  只改其他字段/重命名/重打包/更新日志/自报 after、缺一项或假证据一律被拒。", '',
             '| 子问题 ID | 判据 | 类型 | 对象 | 原失败入口 | 冻结实测 | 预期 | 验证方法 | 受影响同件复验 |',
             '|---|---|---|---|---|---|---|---|---|']
    for i in contract.get('issues', []):
        v = i.get('verification') or {}
        method = (f"{v.get('mode')}: {v.get('object')} 的 {v.get('field')} = {v.get('expected_value')}"
                  if v.get('mode') == 'field_equals' else
                  (f"{v.get('mode')}: {v['verify_by']}" if v.get('verify_by') else
                   f"{v.get('mode')}: {v.get('object')} {v.get('token', '')}".strip()))
        lines.append('| ' + ' | '.join(str(x).replace('|', '\\|') for x in (
            i.get('repair_id'), i.get('item'), i.get('kind'), i.get('object'), i.get('entry'),
            i.get('observed_value') if i.get('observed_value') is not None else i.get('observation'),
            i.get('expected'), method, ', '.join(i.get('same_artifact_siblings') or []) or '无')) + ' |')
    lines += ['', '## 逐项正反例与证据类型', '']
    for i in contract.get('issues', []):
        lines += [f"- `{i.get('repair_id')}`（{i.get('item')} · {i.get('evidence_type')}）",
                  f"  - 原失败入口: {i.get('entry')} · 对象: {i.get('object')} · 原成品摘要: {i.get('original_artifact_sha256')}",
                  f"  - 预期: {i.get('expected')}",
                  f"  - 验证怎么做: {(i.get('pass_test') or {}).get('verify_by') or i.get('next')}",
                  f"  - 正例: {i.get('positive_example')}",
                  f"  - 反例（必须被拒）: {i.get('negative_example')}"]
    conditions = contract.get('resubmit_conditions') or []
    if conditions:
        lines += ['', '## 下次送审准入标准（全部满足且未引入新回归才允许送审）', '']
        lines += [f'{idx}. {cond}' for idx, cond in enumerate(conditions, 1)]
        lines += ['', '> 审核端已承诺 scope_freeze_ack：满足以上全部条件且未引入新回归即判通过，不再临时追加未冻结主观要求。']
    return '\n'.join(lines) + '\n'


def repair_signature(contract):
    return state.sha(state.canonical(contract)) if contract else None
