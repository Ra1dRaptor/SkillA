# -*- coding: utf-8 -*-
"""Complete resubmission contract + frozen-entry & frozen-condition re-verification (R5-01/02/03).

When an independent review returns blockers, the producer must repair EVERY registered
sub-issue AND satisfy every frozen resubmit condition on the CURRENT candidate through the
ORIGINAL failing entry. Unclosed prior conditions and their machine rules carry forward across
rounds until independently closed.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from . import state

_FIELD_OBS = re.compile(r'([A-Za-z_][\w.\-]{0,63})\s*(?:=|:|：|＝)\s*["\'`]?([^\s,，;；|"\'`]+)')
_FIELD_PAT = {}
_FILE_MENTION_RE = re.compile(r'(?<![\w./\\-])([A-Za-z0-9_][\w./\\-]*\.(?:txt|md|json|csv|log|py|yaml|yml|toml))(?![\w.])')
_KV_EQUALS_RE = re.compile(
    r'(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_\-]{0,31})\s*(?:必须精确等于|必须等于|精确等于|须等于|等于|应为|须为|必须为|需要为)\s*["\'`“]?([^\s,，。；|"\'`“”]+)'
)
_KV_LITERAL_RE = re.compile(r'(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_\-]{0,31})=([^\s,，。；|"\'`“”]+)')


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


def _clean_rel(p) -> str:
    return str(p or '').split('#', 1)[0].strip().replace('\\', '/')


def _safe_work_file(work, rel):
    root = Path(work).resolve()
    target = (root / str(rel).replace('\\', '/')).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise ValueError(f'文件不存在或越出工作区: {rel}')
    return target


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
        for cand in (obs, expected):
            mm = _FIELD_OBS.search(cand)
            if mm:
                field, val = mm.group(1), mm.group(2).strip('`"\'')
                break
    if field:
        ev = _expected_for(field, expected)
        if ev is None and observed_value is not None and obs:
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


def derive_condition_rules(work, issues, reviewer_conditions, prior_rules=None):
    """Freeze machine-checkable rules from explicit resubmit_conditions strings (R5-01).

    Only unambiguous field/value conditions on a named or unique issue object become file rules;
    broader narrative conditions stay listed in resubmit_conditions and are tracked via
    condition_receipts. Prior unclosed rules are carried forward and never silently dropped.
    """
    rules = []
    seen_keys = set()
    for pr in (prior_rules or []):
        if isinstance(pr, dict) and pr.get('condition_id'):
            k = (pr.get('condition_id'), pr.get('kind'), pr.get('object'), pr.get('field'))
            if k not in seen_keys:
                seen_keys.add(k)
                rules.append(dict(pr))

    issue_objects = sorted({str(i.get('object')).strip() for i in (issues or [])
                            if isinstance(i, dict) and i.get('object') and str(i.get('object')).strip()})
    for cond in (reviewer_conditions or []):
        if not isinstance(cond, str) or not cond.strip():
            continue
        cond_s = cond.strip()
        cid = 'cond-' + hashlib.sha256(cond_s.encode('utf-8')).hexdigest()[:10]
        mentioned = []
        for m in _FILE_MENTION_RE.findall(cond_s):
            clean = m.replace('\\', '/')
            if clean not in mentioned:
                mentioned.append(clean)
        if mentioned:
            targets = mentioned
        elif len(issue_objects) == 1:
            targets = issue_objects
        else:
            targets = []

        extracted = []
        for m in _KV_EQUALS_RE.finditer(cond_s):
            fld = m.group(1)
            val = m.group(2).strip('`"\'“”').rstrip('.')
            if fld and val:
                extracted.append(('field_equals', fld, val, '唯一一行' in cond_s))
        for m in _KV_LITERAL_RE.finditer(cond_s):
            fld, val = m.group(1), m.group(2).strip('`"\'“”').rstrip('.')
            if fld and val and not any(e[1] == fld for e in extracted):
                extracted.append(('field_equals', fld, val, '唯一一行' in cond_s))

        for obj in targets:
            for kind, fld, val, uniq in extracted:
                k = (cid, kind, obj, fld)
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                rules.append({
                    'condition_id': cid, 'condition_text': cond_s, 'kind': kind,
                    'object': obj, 'field': fld, 'expected_value': val, 'unique_line': bool(uniq),
                    'origin': 'machine-file-rule',
                })
    return rules


def _extract_condition_keywords(cond_text: str) -> list[str]:
    quoted = re.findall(r'「([^」\n]{2,20})」', cond_text) + re.findall(r'“([^”\n]{2,20})”', cond_text)
    out = []
    for q in quoted:
        q_s = q.strip()
        if q_s and q_s not in out:
            out.append(q_s)
    if not out:
        for m in re.findall(r'([\u4e00-\u9fffA-Za-z0-9]{2,12}?)小节', cond_text):
            m_clean = re.sub(r'^(?:包含明确的|明确|包含|缺少|必需|核对|检查|是否|没有|无|的)+', '', m).strip()
            if 2 <= len(m_clean) <= 10 and m_clean not in out:
                out.append(m_clean)
    return out


_NEG_CLAUSE_MARKERS = (
    '未收到', '未提供', '未附', '未交', '未提交', '未上传', '未整理', '尚未', '暂无', '尚无',
    '缺失', '缺少', '未满足', '不满足', '未包含', '未完成', '待补', '待提供', '未核验', '未核对',
    '没有', '无单据', '无凭证', '无原件', '无记录',
)
_NEG_CLEAN_PHRASES = (
    '无缺失', '未缺失', '不再缺失', '已无缺失', '不再缺少', '无遗漏', '零缺失', '全部齐备', '全部收到',
)


def _strip_negated_phrases(text: str) -> str:
    s = str(text or '')
    for ph in _NEG_CLEAN_PHRASES:
        s = s.replace(ph, '')
    return s


def _clause_is_negated(clause: str) -> bool:
    s = _strip_negated_phrases(clause)
    if any(mk in s for mk in _NEG_CLAUSE_MARKERS):
        return True
    # Patterns like '单据：无' / '单据=缺' / '单据为未收到' where negation follows the noun label
    if re.search(r'(?:单据|凭证|原件|小节|材料)\s*[:：=]?\s*(?:无\b|没有|缺|未)', s):
        return True
    return False


def _neg_admission_found(text: str, kws: list) -> str | None:
    clean = _strip_negated_phrases(text)
    markers = ('缺失', '缺少', '未满足', '不满足', '未包含', '未提供', '暂无', '尚无', '尚未',
               '未整理', '未完成', '未收到', '未附', '待补')
    for kw in kws:
        kw_e = re.escape(kw)
        m = re.search(kw_e + r'[^\n。]{0,12}(?:' + '|'.join(markers) + r')', clean)
        if m and '不再' not in m.group(0):
            return m.group(0)
        m2 = re.search(r'(?:暂无|尚无|缺少|缺失)\s*[^\n。]{0,6}' + kw_e, clean)
        if m2:
            return m2.group(0)
    return None


def _section_body_unmet(text: str, kw: str) -> str | None:
    """Check the body lines under a matched section heading for explicit unmet self-admission."""
    pat = re.compile(
        r'^(?:#{1,6}\s*)?(?:[一二三四五六七八九十百\d]+[、.．)]\s*)?'
        r'(?:【\s*' + re.escape(kw) + r'\s*】|' + re.escape(kw) + r')'
        r'(?:\s*(?:（[^）]{1,30}）|\([^)]{1,30}\)))?\s*$'
    )
    md_head_re = re.compile(r'^#{1,6}\s+\S')
    lines = text.splitlines()
    body_markers = ('暂无', '尚无', '尚未', '未整理', '未完成', '未收到', '未提供', '未满足', '缺失', '缺少', '待补', '待验')
    for idx, ln in enumerate(lines):
        s = ln.strip()
        if not s or '附注' in s or '备注' in s or not pat.fullmatch(s):
            continue
        body_after = []
        for rest in lines[idx + 1:]:
            rs = rest.strip()
            if md_head_re.match(rs):
                break
            if rs:
                body_after.append(rs)
        if body_after:
            body_txt = _strip_negated_phrases('\n'.join(body_after))
            for mk in body_markers:
                if mk in body_txt and '不再' not in body_txt[max(0, body_txt.find(mk) - 2):body_txt.find(mk)]:
                    return mk
    return None


def _has_real_section(text: str, kw: str) -> bool:
    """True only for an actual section heading matching kw (with non-empty body content).

    A footnote/prose sentence that merely mentions the keyword (e.g. '附注。下期再整理对账签收材料。')
    or a bare empty heading stub is NOT a real section.
    """
    pat = re.compile(
        r'^(?:#{1,6}\s*)?(?:[一二三四五六七八九十百\d]+[、.．)]\s*)?'
        r'(?:【\s*' + re.escape(kw) + r'\s*】|' + re.escape(kw) + r')'
        r'(?:\s*(?:（[^）]{1,30}）|\([^)]{1,30}\)))?\s*$'
    )
    md_head_re = re.compile(r'^#{1,6}\s+\S')
    lines = text.splitlines()
    for idx, ln in enumerate(lines):
        s = ln.strip()
        if not s or '附注' in s or '备注' in s:
            continue
        if not pat.fullmatch(s):
            continue
        body_after = []
        for rest in lines[idx + 1:]:
            rs = rest.strip()
            if md_head_re.match(rs):
                break
            if rs:
                body_after.append(rs)
        if body_after:
            return True
    return False


_ENUM_STOP_CHARS = ('应', '须', '均', '各', '全部')


def _extract_enumerated_entities(cond_text: str) -> tuple[list[str], str]:
    """Extract an explicit >=3-item documentary entity list (e.g. '东店、西店和南店') and its proof noun.

    Only activates for conditions requiring documentary proof nouns ('单据' or '凭证') for an explicit
    multi-item enumeration — generic process conditions never enter this check.
    """
    noun = '单据' if '单据' in cond_text else ('凭证' if '凭证' in cond_text else '')
    if not noun or '、' not in cond_text:
        return [], ''
    out = []
    for group in re.findall(r'[\u4e00-\u9fff]{1,30}(?:、[\u4e00-\u9fff]{1,20})+', cond_text):
        pieces = []
        for seg in group.split('、'):
            for sub in re.split(r'[和与及]', seg):
                p = re.split(r'[的（(\s]', sub)[0]
                p = re.sub(r'^.*?(?:明确列出|列出|包括|包含|涵盖|核对|检查)', '', p).strip()
                if 2 <= len(p) <= 6 and not any(ch in p for ch in _ENUM_STOP_CHARS):
                    pieces.append(p)
        # Keep maximal coherent suffix-sharing subset (>=3 entities sharing the same final noun char)
        by_tail: dict[str, list[str]] = {}
        for p in pieces:
            by_tail.setdefault(p[-1], []).append(p)
        for tail, group_items in by_tail.items():
            uniq = list(dict.fromkeys(group_items))
            if len(uniq) >= 3:
                for u in uniq:
                    if u not in out:
                        out.append(u)
    ok_list = out if len(out) >= 3 else []
    return ok_list, (noun if ok_list else '')


def _entity_proof_observed(text: str, entity: str, noun: str) -> bool:
    # Only count a clause that names BOTH the entity and the proof noun in the same clause and is
    # NOT negated. Cross-clause windows are never used (so '东店无单据，西店单据西一' never credits 东店).
    for line in (text or '').splitlines():
        if entity not in line:
            continue
        for clause in re.split(r'[，,。；;\n]', line):
            if entity in clause and noun in clause and not _clause_is_negated(clause):
                return True
    return False


def verify_condition_rules(work, contract, receipts=None, explicit_receipts=None) -> tuple[list[str], dict]:
    """Evaluate frozen machine condition rules AND per-condition evidence-bound receipts on current files."""
    problems = []
    details = {}
    rules = (contract or {}).get('condition_rules') or []
    rule_obs_by_text: dict[str, list] = {}
    for idx, rule in enumerate(rules):
        cid = str(rule.get('condition_id') or f'cond-{idx}')
        obj = rule.get('object') or ''
        fld = str(rule.get('field') or '')
        expected = str(rule.get('expected_value') or '')
        text = str(rule.get('condition_text') or '')
        obs = None
        ok = False
        try:
            target = _safe_work_file(work, obj)
            content = target.read_text('utf-8', 'replace')
            found = _field_pattern(fld).findall(content)
            obs = found[-1].strip() if found else None
            ok = obs == expected
            if rule.get('unique_line'):
                matched_lines = [ln for ln in content.splitlines()
                                 if re.search(r'(?<![A-Za-z0-9_])' + re.escape(fld) + r'\s*=', ln)]
                ok = ok and len(matched_lines) == 1
        except (OSError, ValueError) as exc:
            obs = f'UNREADABLE({exc})'
            ok = False
        details[f'{cid}#{idx}'] = {
            'condition_id': cid, 'object': obj, 'field': fld, 'expected_value': expected,
            'observed_value': obs, 'passed': bool(ok), 'condition_text': text,
            'mode': rule.get('kind', 'field_equals'),
        }
        rule_obs_by_text.setdefault(text, []).append({'field': fld, 'observed': obs, 'expected': expected, 'passed': bool(ok)})
        if not ok:
            problems.append(
                f'冻结准入条件未满足 [{cid}]（条件原文：{text}）：当前文件 {obj} 的字段 {fld} 实测={obs!r}，'
                f'必须为 {expected!r}' + ('且为唯一一行' if rule.get('unique_line') else '')
            )

    art_paths = []
    for a in ((contract or {}).get('artifacts') or []):
        if isinstance(a, str) and a.strip() and a.replace('\\', '/').strip() not in art_paths:
            art_paths.append(a.replace('\\', '/').strip())
    ev_paths = []
    for r in (receipts or []):
        if isinstance(r, dict):
            rel_p, _full_s = _receipt_full_evidence(work, r)
            if rel_p and rel_p not in ev_paths:
                ev_paths.append(rel_p)
    all_bound = []
    for p in (ev_paths + art_paths):
        if p not in all_bound:
            all_bound.append(p)
    bound_shas = {}
    for p in all_bound:
        try:
            fp = _safe_work_file(work, p)
            if fp.is_file():
                bound_shas[p] = state.file_sha(fp)
        except (OSError, ValueError):
            pass
    art_shas = {a: bound_shas[a] for a in art_paths if a in bound_shas}

    def _explicit_unmet_for(cond_text, idx_all):
        seq = []
        if isinstance(explicit_receipts, list):
            seq = [x for x in explicit_receipts if isinstance(x, dict)]
        if seq:
            for pos, erow in enumerate(seq):
                if (erow.get('condition_text') == cond_text
                        or (erow.get('index') is not None and erow.get('index') == idx_all)
                        or (len(seq) > idx_all and pos == idx_all and 'condition_text' not in erow and 'index' not in erow)):
                    st_val = erow.get('status')
                    if (erow.get('passed') is False
                            or st_val in ('fail', 'unmet', 'missing', 'unverified', 'pending', 'unknown')):
                        return True
        return False

    ruled_texts = {str(r.get('condition_text') or '') for r in rules}
    rev_conds = [c.strip() for c in ((contract or {}).get('reviewer_conditions') or []) if isinstance(c, str) and c.strip()]
    all_conds = []
    for c in rev_conds + [x for x in ((contract or {}).get('resubmit_conditions') or []) if isinstance(x, str) and x.strip()]:
        if c not in all_conds:
            all_conds.append(c)

    narr_idx = 0
    for idx_all, cond_text in enumerate(all_conds):
        cid_n = 'overall-' + hashlib.sha256(cond_text.encode('utf-8')).hexdigest()[:10]
        if cond_text in ruled_texts:
            obs_list = rule_obs_by_text.get(cond_text, [])
            details[f'{cid_n}-rule-covered'] = {
                'condition_id': cid_n, 'condition_text': cond_text, 'mode': 'covered-by-machine-rule',
                'passed': bool(obs_list) and all(x['passed'] for x in obs_list),
                'observed_values': obs_list,
                'evidence_paths': sorted(bound_shas.keys())[:8], 'bound_artifact_shas': art_shas,
            }
            continue
        is_item_canonical = bool(re.match(r'^\[[^\]]+\]\s*入口[:：]', cond_text))
        kws = [] if is_item_canonical else _extract_condition_keywords(cond_text)
        is_section = bool(kws) and bool(re.search(r'小节|章节|包含|必需|结尾', cond_text))
        entities, ent_noun = ([], '') if is_item_canonical else _extract_enumerated_entities(cond_text)
        ok = True
        notes = []
        observed_detail = {}
        text_arts = []
        for a in art_paths:
            try:
                t_a = _safe_work_file(work, a).read_text('utf-8')
                text_arts.append((a, t_a))
            except (OSError, UnicodeDecodeError, ValueError):
                continue
        ev_texts = {}
        for ep in ev_paths:
            try:
                ev_texts[ep] = _safe_work_file(work, ep).read_text('utf-8')
            except (OSError, UnicodeDecodeError, ValueError):
                continue
        if is_section:
            sec_found = {kw: [a for a, t in text_arts if _has_real_section(t, kw)] for kw in kws}
            observed_detail['section_locations'] = sec_found
            if not text_arts:
                ok = False
                notes.append('无可读取的当前文本交付产物用于核验必需小节（保持待验，不得视为已满足）')
            else:
                missing_sec = []
                for kw in kws:
                    if not sec_found.get(kw):
                        missing_sec.append(kw)
                        continue
                    body_hit = None
                    for _a, t_a in text_arts:
                        body_hit = _section_body_unmet(t_a, kw)
                        if body_hit:
                            break
                    if body_hit:
                        ok = False
                        notes.append(f'必需小节「{kw}」正文自述未满足（含 {body_hit!r}）')
                        missing_sec.append(kw)
                missing_only = [kw for kw in missing_sec if not sec_found.get(kw)]
                if missing_only:
                    ok = False
                    notes.append('当前文本交付产物缺少要求的小节真实标题/正文（仅提及不算小节）：' + ','.join(missing_only))
            for ep, t_ev in ev_texts.items():
                if not str(ep).lower().endswith(('.log', '.txt')):
                    continue
                hit = _neg_admission_found(t_ev, kws)
                if hit:
                    ok = False
                    notes.append(f'本轮复验证据 {ep} 自述未满足（{hit}）')
                    break
            if ok:
                for _a, t_a in text_arts:
                    hit_a = _neg_admission_found(t_a, kws)
                    if hit_a:
                        ok = False
                        notes.append(f'交付产物 {_a} 自述小节未满足（{hit_a}）')
                        break
        if entities:
            per_ent = {}
            missing_ev, missing_art = [], []
            for ent in entities:
                in_ev = any(_entity_proof_observed(t_ev, ent, ent_noun) for ep, t_ev in ev_texts.items()
                            if str(ep).lower().endswith(('.log', '.txt', '.md', '.csv', '.json')))
                in_art = any(_entity_proof_observed(t_a, ent, ent_noun) for _a, t_a in text_arts)
                per_ent[ent] = {'in_evidence': bool(in_ev), 'in_artifact': bool(in_art), 'proof_noun': ent_noun}
                if not in_ev:
                    missing_ev.append(ent)
                if text_arts and not in_art:
                    missing_art.append(ent)
            observed_detail['entity_proof_observations'] = per_ent
            if missing_ev:
                ok = False
                notes.append(f'本轮复验证据缺少以下必需主体的实际{ent_noun}正证（仅通用摘要或部分主体不满足）：' + '、'.join(missing_ev))
            if missing_art:
                ok = False
                notes.append('交付产物未列出以下必需主体的单据/记录：' + '、'.join(missing_art))
        if _explicit_unmet_for(cond_text, idx_all):
            ok = False
            notes.append('显式条件回执标记该条件未满足或仍处于未核/待验状态')
        ev_used = sorted(bound_shas.keys()) if (is_section or entities) else sorted(ev_texts.keys())
        detail = {
            'condition_id': cid_n, 'condition_text': cond_text,
            'mode': ('narrative-section' if is_section else
                     'entity-proof' if entities else
                     'issue-gate-covered' if is_item_canonical else 'overall-evidence-bound'),
            'passed': bool(ok), 'checked_keywords': kws if is_section else [],
            **observed_detail,
            'evidence_paths': ev_used[:12], 'bound_artifact_shas': art_shas,
            'bound_evidence_shas': {p: bound_shas[p] for p in ev_used[:12] if p in bound_shas},
            'note': ('；'.join(notes) if notes else
                     f'逐条件实测通过：绑定证据 {len(ev_used)} 份与当前候选成品哈希已核' if ok else '条件未通过'),
        }
        details[f'{cid_n}#{narr_idx}'] = detail
        narr_idx += 1
        if not ok:
            problems.append(
                f'冻结准入条件未满足（整体/叙述条件：{cond_text[:90]}）：' + '；'.join(notes)
                + '；全部当前准入条件必须有满足条件的新证据和回执才可自检与送审'
            )
    return problems, details


def build_contract(plan, blockers, work, candidate_signature, review_no, previous=None, exit_info=None):
    """Create the complete resubmission contract for one review return."""
    previous = previous if isinstance(previous, dict) else {}
    exit_info = exit_info if isinstance(exit_info, dict) else {}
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
        f_path = _clean_rel(fail_ev.get('path'))
        f_full_sha = fail_ev.get('file_sha256')
        if not f_full_sha and f_path:
            try:
                f_full_sha = state.file_sha(_safe_work_file(work, f_path))
            except (OSError, ValueError):
                f_full_sha = None
        issues.append({
            'repair_id': rid,
            'sub_issue': sub,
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
            'failed_evidence_slice_sha256': fail_ev.get('sha256'),
            'failed_evidence_full_sha256': f_full_sha,
            'failed_evidence_path': f_path,
            'criterion': row.get('criterion') or (plan.get('items') or {}).get(item, ''),
            'original_artifact_sha256': original_sha,
            'original_candidate_signature': candidate_signature,
            'verification': verification,
            'escape_note': row.get('escape_note') if isinstance(row.get('escape_note'), dict) else None,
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

    prior_conditions = [str(c) for c in (previous.get('resubmit_conditions') or []) if isinstance(c, str) and c.strip()]
    new_conditions = [str(c) for c in (exit_info.get('resubmit_conditions') or []) if isinstance(c, str) and c.strip()]
    if not new_conditions:
        new_conditions = [f"[{i['item']}] 验证：{(i.get('pass_test') or {}).get('verify_by') or i.get('entry')}；"
                          f"通过看到：{i['positive_example']}；拒绝信号：{i['negative_example']}" for i in issues]
    merged_conditions = list(prior_conditions)
    for c in new_conditions:
        if c not in merged_conditions:
            merged_conditions.append(c)

    reviewer_conditions = [str(c) for c in (exit_info.get('reviewer_conditions') or []) if isinstance(c, str) and c.strip()]
    condition_rules = derive_condition_rules(work, issues, reviewer_conditions,
                                             prior_rules=previous.get('condition_rules') or [])
    return {'schema': 1, 'review_no': review_no, 'candidate_signature': candidate_signature,
            'artifacts': list(plan.get('artifacts') or []),
            'required_items': sorted({i['item'] for i in issues if i.get('item')}),
            'resubmit_conditions': merged_conditions,
            'reviewer_conditions': reviewer_conditions,
            'condition_rules': condition_rules,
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


def _receipt_full_evidence(work, receipt) -> tuple[str | None, str | None]:
    """Return (clean_rel_path, whole_file_sha256_on_disk) for a receipt evidence reference."""
    ev_p = receipt.get('evidence_path')
    if not isinstance(ev_p, str) or not ev_p.strip():
        ev = receipt.get('evidence')
        if isinstance(ev, dict):
            ev_p = ev.get('path') or ev.get('reference')
        elif isinstance(ev, str):
            ev_p = ev
    clean = _clean_rel(ev_p)
    if not clean:
        return None, None
    try:
        full_sha = state.file_sha(_safe_work_file(work, clean))
        rel_norm = Path(clean).as_posix()
        return rel_norm, full_sha
    except (OSError, ValueError):
        return clean, None


def verify_contract(work, contract, receipts, explicit_receipts=None):
    """Verify every registered sub-issue and frozen condition against CURRENT candidate.

    Returns (problems, states) — 2-tuple kept stable for existing callers.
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

        # R5-02: full-file hash and underlying path binding for ALL issues (semantic and field)
        rel_now, full_now = _receipt_full_evidence(work, receipt)
        frozen_full = issue.get('failed_evidence_full_sha256') or issue.get('failed_evidence_sha256')
        frozen_path = _clean_rel(issue.get('failed_evidence_path'))
        slice_now = receipt.get('evidence_sha256')
        frozen_slice = issue.get('failed_evidence_slice_sha256') or issue.get('failed_evidence_sha256')
        if full_now is None:
            problems.append(f"{rid} 复验证据文件不存在或不可读：{rel_now or receipt.get('evidence')!r}")
        else:
            if frozen_full and full_now == frozen_full:
                problems.append(
                    f"{rid} 复验证据与原失败证据整文件内容完全相同（原文件、重命名副本或 #L行引用变体均算复用旧证据），"
                    f"须从原失败入口对当前候选重新实测生成新证据")
            if frozen_path and rel_now == frozen_path and frozen_slice and slice_now == frozen_slice:
                problems.append(f"{rid} 复验证据仍引用同一失败文件的同一内容片段，请提交绑定当前成品的新运行证据")

        if state_now == 'semantic' and (not receipt.get('change') or len(str(receipt.get('change')).strip()) < 6):
            problems.append(f"{rid} 缺少具体的语义/非字段修复说明 change（不能空泛写已修复）")
        before = issue.get('observed_value')
        after = receipt.get('after')
        if before is not None and after is not None and str(after) == str(before):
            problems.append(f"{rid} 回执 after 与冻结失败值相同（{before}），未取得可核变化")

    cond_problems, _cond_details = verify_condition_rules(work, contract, receipts=receipts,
                                                            explicit_receipts=explicit_receipts)
    problems.extend(cond_problems)
    return problems, states


def contract_markdown(contract):
    lines = ['# 完整再送审契约（REPAIR CONTRACT）', '',
             f"- schema: {contract.get('schema')}",
             f"- review_no: {contract.get('review_no')}",
             f"- 冻结候选摘要: {contract.get('candidate_signature')}",
             "- 要求: 逐项修复以下全部子问题并满足全部冻结准入条件；自检与发布都会在当前候选上重新实测；",
             "  只改其他字段/重命名/重打包/更新日志/复用旧失败证据、缺一项或假证据一律被拒。", '',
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
        if isinstance(i.get('escape_note'), dict):
            en = i['escape_note']
            lines.append(f"  - 新增子问题来源说明（escape_note）: {en.get('kind_reason')} — {en.get('why_missed')}")
    conditions = contract.get('resubmit_conditions') or []
    if conditions:
        lines += ['', '## 下次送审准入标准（全部满足且未引入新回归才允许送审）', '']
        lines += [f'{idx}. {cond}' for idx, cond in enumerate(conditions, 1)]
        lines += ['', '> 审核端已承诺 scope_freeze_ack：满足以上全部条件且未引入新回归即判通过，不再临时追加未冻结主观要求。']
    rules = contract.get('condition_rules') or []
    if rules:
        lines += ['', '## 机器强制复算的冻结条件（自检与发布都会实测当前文件）', '']
        for r in rules:
            lines.append(f"- `{r.get('condition_id')}`：{r.get('object')} 的 `{r.get('field')}` 必须等于 `{r.get('expected_value')}`"
                         + ('（唯一一行）' if r.get('unique_line') else '') + f" — 来源：{r.get('condition_text')}")
    return '\n'.join(lines) + '\n'


def repair_signature(contract):
    return state.sha(state.canonical(contract)) if contract else None
