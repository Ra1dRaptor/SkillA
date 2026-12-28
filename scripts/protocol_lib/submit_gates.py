"""Strict pre-submit / review exit gates: thinking record, hidden-issue hunt, pass tests.

Lives in its own module so quality.py stays small and focused. Never fabricates content for
the caller: every hypothesis, objection, finding and positive/negative standard must come from
the model, and every cited evidence file is verified on disk right now.
"""
from __future__ import annotations

import re
import sys
import unicodedata
from pathlib import Path

from . import checklist, state

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

HUNT_CATEGORIES = (
    'boundary',
    'failure_recovery',
    'state_concurrency',
    'compat_caller',
    'security_scope',
    'integration_flow',
    'regression_side_effect',
)
DOC_HUNT_CATEGORIES = (
    'ambiguity',
    'missing_constraint',
    'contradiction',
    'unverifiable_criterion',
    'non_goal_scope',
    'downstream_execution_risk',
    'assumption_gap',
    'audience_mismatch',
)
ESCAPE_KINDS = ('repair_regression', 'prior_untestable_now_verified', 'frozen_criterion_missed_initially')

_VAGUE_EXACT = re.compile(
    r'^(?:符合|满足|达到)(?:预期|要求|标准|规范|设计)(?:即可|就行)?$'
    r'|^(?:正常|正确|无误)(?:运行|工作|显示|输出|通过)?(?:即可|就行)?$'
    r'|^(?:修|改)(?:好|完)(?:了|即可|就行)?$'
    r'|^测试(?:通过|正常|无误)$'
    r'|^按(?:原|之前|既有)?(?:要求|标准|规范)(?:修改|复验|检查|处理)?(?:即可)?$'
    r'|^重新?(?:测试|检查|验证|运行)(?:一下|即可)?$'
    r'|^(?:ok|okay|pass|passed|done|fixed|good|yes)[.!。!]*$',
    re.I,
)
_VAGUE_PHRASE_RE = re.compile(
    r'(一切符合预期|符合预期|符合要求|满足要求|一切正常|达到了?之前要求|之前要求的标准|'
    r'标准即可|正常检查即可|按要求确认|按既有要求|确认一切|结果全部符合预期)'
)
_METHOD_WORD_RE = re.compile(r'(复算|核对|验证|运行|检查|读取|测试|比对|执行|解析|计算|相加|统计|校验|对照)')
_OBSERVABLE_RE = re.compile(r'(等于|=|退出码|均为|一致|包含|匹配|无异常|\d+|[一二三四五六七八九十])')
_FILE_NAME_RE = re.compile(r'[A-Za-z0-9_\-./\\]+\.[A-Za-z0-9]{1,5}')


def _canon_norm(value: str) -> str:
    s = unicodedata.normalize('NFKC', str(value or '')).lower()
    return re.sub(r'[^0-9a-zA-Z\u4e00-\u9fff]+', '', s)


def _has_concrete_observable(text: str) -> bool:
    s = str(text or '')
    return bool(re.search(r'\d', s) or '=' in s or _FILE_NAME_RE.search(s) or '`' in s)


def _looks_vague_padded(text: str) -> bool:
    s = str(text or '').strip()
    if not s:
        return True
    if _VAGUE_EXACT.fullmatch(re.sub(r'\s+', '', unicodedata.normalize('NFKC', s))):
        return True
    if _VAGUE_PHRASE_RE.search(s) and not _has_concrete_observable(s):
        return True
    return False


def is_vague(value) -> bool:
    if not isinstance(value, str):
        return True
    compact = re.sub(r'\s+', '', unicodedata.normalize('NFKC', value).strip())
    if not compact:
        return True
    return bool(_VAGUE_EXACT.fullmatch(compact)) or _looks_vague_padded(value)


def req_text(value, label: str, min_len: int, *, non_vague: bool = True) -> str:
    if not isinstance(value, str) or len(value.strip()) < min_len:
        raise ValueError(f'{label} 须为至少 {min_len} 字的具体说明（当前值={value!r}），不能写套话或空字符串')
    s = value.strip()
    if non_vague and is_vague(s):
        raise ValueError(f'{label} 太笼统（{s!r}）：必须写出可观察的具体标准/命令/数值/文件位置，例如「pytest tests/test_x.py 退出码 0 且输出含 105」')
    return s


def _canonical_obs_sha(work, reference) -> str:
    """Content hash of the cited slice/file normalised for line endings, blank lines and whitespace."""
    rel, line_no = checklist.evidence_reference(reference)
    dest = Path(work) / rel
    raw = dest.read_bytes()
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return 'bin:' + state.file_sha(dest)
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    if line_no is not None:
        lines = text.split('\n')
        snippet = lines[line_no - 1] if 0 < line_no <= len(lines) else ''
    else:
        snippet = text
    norm = re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', snippet)).strip()
    return state.sha(norm.encode('utf-8'))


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


def _check_artifact_coverage(run_docs: list[dict], required_artifacts) -> list[str]:
    req_arts = sorted({str(r).replace('\\', '/').strip() for r in (required_artifacts or [])
                       if isinstance(r, str) and r.strip()})
    if not req_arts:
        return []
    covered = set()
    for rd in run_docs:
        covered.update((rd.get('artifacts') or {}).keys())
    missing = [r for r in req_arts if r not in covered]
    if missing:
        raise ValueError(
            f'探针绑定成品未覆盖全部冻结交付物，缺失产物：{missing}（本次探针运行清单只覆盖 {sorted(covered)}）；'
            f'必须用 probe_runner.py run 把这些冻结成品一并列入 spec.artifacts 重跑探针后再自检')
    return req_arts


def validate_hidden_audit(work, request: dict, deliverable: str = 'implementation',
                          required_artifacts=None) -> dict:
    """Validate producer hidden-issue hunt and adversarial self-review (R4-01/02/03)."""
    if not isinstance(request.get('hidden_audit'), dict):
        raise ValueError('self-check 缺少 hidden_audit（自审后的隐藏问题狩猎）：须按 ≥4 类攻击面向量做实测核查并留证据，'
                         '同时给出 ≥2 条对抗式异议及反驳/修复证据；先运行 scripts/gate_kit.py --stage self_check 查看模板，'
                         '或用 scripts/probe_runner.py 执行探针')
    audit = request['hidden_audit']
    _check_no_unresolved(request)
    is_doc = deliverable == 'plan'
    allowed = DOC_HUNT_CATEGORIES if is_doc else HUNT_CATEGORIES

    single_id = audit.get('probe_run_id')
    multi_ids = audit.get('probe_run_ids')
    if 'probe_run_id' in audit and single_id is not None and not isinstance(single_id, str):
        raise ValueError(f'hidden_audit.probe_run_id 必须是字符串，实际类型为 {type(single_id).__name__}')
    if 'probe_run_ids' in audit and multi_ids is not None and not isinstance(multi_ids, list):
        raise ValueError(f'hidden_audit.probe_run_ids 必须是字符串数组（list），不能是 {type(multi_ids).__name__}（单个运行 ID 请用 probe_run_id 字段）')
    run_ids = []
    if isinstance(single_id, str) and single_id.strip():
        run_ids.append(single_id.strip())
    if isinstance(multi_ids, list):
        for rid in multi_ids:
            if isinstance(rid, str) and rid.strip() and rid.strip() not in run_ids:
                run_ids.append(rid.strip())
    mode = 'probe_run' if run_ids else 'manual_files'
    items = audit.get('probes')
    if not isinstance(items, list) or len(items) < 4:
        raise ValueError('hidden_audit.probes 至少 4 个不同攻击面向量的核查记录（不能只做正例就交）')

    norm_probes = []
    ledger_paths = []
    extra_evidence_files = []
    covered_artifacts = set()
    req_arts = sorted({str(r).replace('\\', '/').strip() for r in (required_artifacts or [])
                       if isinstance(r, str) and r.strip()})

    if mode == 'probe_run':
        import probe_runner
        run_docs = []
        available = {}
        for rid in run_ids:
            run_doc, all_sel = probe_runner.verify_run(work, rid, None)
            run_docs.append(run_doc)
            covered_artifacts.update((run_doc.get('artifacts') or {}).keys())
            for pid in (p.get('id') for p in (run_doc.get('probes') or []) if isinstance(p, dict)):
                if pid in all_sel:
                    available[pid] = all_sel[pid]
            for sub in ('run.json', 'spec.json'):
                rel_l = f'reports/probes/{rid}/{sub}'
                lp = Path(work) / rel_l
                if not lp.is_file():
                    raise ValueError(f'探针运行台账文件缺失: {rel_l}（快照与自检必须同时保留 run.json 与 spec.json）')
                ledger_paths.append(rel_l)
        req_arts_checked = _check_artifact_coverage(run_docs, req_arts)
        for row in items:
            if not isinstance(row, dict):
                raise ValueError('hidden_audit.probes 每项须为对象')
            pid = row.get('id') or row.get('run_probe_id')
            if not isinstance(pid, str) or pid not in available:
                raise ValueError(f'hidden_audit.probes 引用了探针运行 {run_ids} 中不存在或未通过复验的探针 id: {pid!r}')
            rec = available[pid]
            cat = rec.get('category')
            if cat not in allowed:
                raise ValueError(f'探针 {pid} 的 category={cat!r} 不在允许攻击面类别内：{list(allowed)}')
            hyp = req_text(row.get('hypothesis'), f'探针 {pid} 的 hypothesis（猜想会出什么隐藏问题）', 12)
            log_ev = evidence_ref(work, rec['log'])
            method_label = (f"probe_runner {rec.get('mode')}: {rec.get('argv') or rec.get('command') or rec.get('evidence_path')}"
                            if rec.get('mode') == 'manual' else f"probe_runner {rec.get('mode')}: {rec.get('argv') or rec.get('command')}")
            obs_text = (f"手工原证据 {rec.get('evidence_path')}（绑定整文件 SHA-256）实测通过：{rec.get('observed')}"
                        if rec.get('mode') == 'manual'
                        else f"实测通过（退出码 {rec.get('exit_code')} 符合预期 {rec.get('expected_exit')}），日志 {rec['log']}")
            norm_probes.append({'id': pid, 'category': cat, 'hypothesis': hyp,
                                'method': method_label, 'observed': obs_text,
                                'outcome': 'clean', 'evidence': log_ev})
            if rec.get('mode') == 'manual' and rec.get('evidence_path'):
                orig_ev = evidence_ref(work, rec['evidence_path'])
                extra_evidence_files.append(orig_ev['path'])
        covered = {p['category'] for p in norm_probes}
        if len(covered) < 4:
            raise ValueError(f'hidden_audit 引用的探针覆盖类别只有 {len(covered)} 类（{sorted(covered)}），须 ≥4 个不同攻击面类别')
    else:
        seen_cat = set()
        refs = []
        content_shas = []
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
            refs.append(ev['reference'])
            # R4-03: diversity is judged by normalised actual cited content (line-ending / trailing blank
            # normalised, slice for #L otherwise whole text) — NOT filename or raw byte line-endings.
            content_shas.append(_canonical_obs_sha(work, row.get('evidence')))
        if len(seen_cat) < 4:
            raise ValueError(f'hidden_audit.probes 只覆盖了 {len(seen_cat)} 个攻击面类别（{sorted(seen_cat)}），至少覆盖 4 个不同类别：{list(allowed)}')
        if len(set(refs)) < len(refs):
            raise ValueError('hidden_audit 多个攻击面重复引用完全相同的证据位置（同一文件同一行）：请为各类提供各自可定位的实测观测')
        if len(set(content_shas)) < 4:
            raise ValueError(
                f'hidden_audit 手工证据实际内容去重后只有 {len(set(content_shas))} 种不同观测（要求 ≥4 种不同观测证据）：'
                f'仅改文件名、换行或复制成多份相同文件不算独立实测；同一日志可用 file#L行号 引用不同观测行')

    hyps = [p['hypothesis'] for p in norm_probes]
    if len({_canon_norm(h) for h in hyps}) != len(hyps):
        raise ValueError('hidden_audit 各探针 hypothesis 存在重复：每个攻击面须写针对本任务的具体风险猜想，不能复制同一句')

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
    if len({_canon_norm(o['objection']) for o in norm_objs}) != len(norm_objs):
        raise ValueError('adversarial_objections 的异议内容重复，请列出不同的最强攻击点')

    ledger_hashes = {}
    for rel_l in sorted(set(ledger_paths)):
        ledger_hashes[rel_l] = state.file_sha(Path(work) / rel_l)

    ev_paths = sorted(
        {p['evidence']['path'] for p in norm_probes}
        | {o['evidence']['path'] for o in norm_objs}
        | set(ledger_hashes.keys())
        | set(extra_evidence_files)
    )
    return {
        'mode': mode,
        'probe_run_id': run_ids[0] if run_ids else None,
        'probe_run_ids': run_ids,
        'probes': norm_probes,
        'adversarial_objections': norm_objs,
        'evidence_paths': ev_paths,
        'ledger_hashes': ledger_hashes,
        'covered_artifacts': sorted(covered_artifacts),
        'required_artifacts': req_arts,
        'no_unresolved_defects': True,
        'categories_covered': sorted({p['category'] for p in norm_probes}),
    }


def verify_hidden_audit(work, record: dict) -> None:
    """Re-verify stored hidden audit on publish: no edited evidence, ledger/spec or probed/manual files."""
    if not isinstance(record, dict):
        raise ValueError('自检缺少 hidden_audit 记录，请重新执行 self-check')
    for row in list(record.get('probes') or []) + list(record.get('adversarial_objections') or []):
        ev = row.get('evidence') if isinstance(row, dict) else None
        if not isinstance(ev, dict):
            raise ValueError('hidden_audit 证据记录损坏，请重新 self-check')
        now = evidence_ref(work, ev['reference'])
        if now != ev:
            raise ValueError('自检后 hidden_audit 证据发生变化，请重新执行 self-check')
    for rel_l, h in (record.get('ledger_hashes') or {}).items():
        p = Path(work) / rel_l
        if not p.is_file() or state.file_sha(p) != h:
            raise ValueError(f'自检后探针运行台账或 spec 文件变化/缺失（{rel_l}），请重跑探针并重新 self-check')
    if record.get('mode') == 'probe_run':
        run_ids = list(record.get('probe_run_ids') or [])
        if not run_ids and record.get('probe_run_id'):
            run_ids = [record['probe_run_id']]
        if not run_ids:
            raise ValueError('自检缺少 probe_run_id 绑定记录，请重新 self-check')
        import probe_runner
        run_docs = []
        for rid in run_ids:
            rd, _sel = probe_runner.verify_run(work, rid, None)
            run_docs.append(rd)
        req_arts = record.get('required_artifacts') or []
        if req_arts:
            covered = set()
            for rd in run_docs:
                covered.update((rd.get('artifacts') or {}).keys())
            missing = [r for r in req_arts if r not in covered]
            if missing:
                raise ValueError(f'发布复核：探针成品绑定未覆盖冻结交付物 {missing}，请重新自检')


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
    for label, s in (('verify_by', verify_by), ('positive', positive), ('negative', negative)):
        if len(_canon_norm(s)) < 8 or _looks_vague_padded(s):
            raise ValueError(
                f'{ident}.pass_test.{label} 是加前后缀/标点的泛化套话（{s!r}）：必须写具体验证命令/入口与可观察数值/退出码/文件结果')
    if _canon_norm(positive) == _canon_norm(negative):
        raise ValueError(f'{ident}.pass_test 的正例与反例标准规范化后实质相同（只差标点/空白），必须给出可区分的观察结果')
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
    if _looks_vague_padded(why):
        raise ValueError(f'{ident}.escape_note.why_missed 过于笼统，须具体说明上轮为什么未发现该子问题')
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


_STOP_TOKENS = frozenset({'已经', '完成', '这个', '那个', '进行', '结果', '文件', '本次', '相关', '核对'})


def _read_text_or_none(path: Path):
    try:
        return path.read_bytes().decode('utf-8-sig')
    except (OSError, UnicodeDecodeError):
        return None


def _content_tokens(text: str) -> set:
    s = str(text or '').lower()
    toks = set(re.findall(r'[a-z_][a-z0-9_]{1,}', s))
    toks.update(re.findall(r'\d+(?:\.\d+)?', s))
    for run in re.findall(r'[\u4e00-\u9fff]{2,}', s):
        for i in range(len(run) - 1):
            bg = run[i:i + 2]
            if bg not in _STOP_TOKENS:
                toks.add(bg)
    return toks


_GENERIC_BG = frozenset({'已经', '完成', '这个', '那个', '进行', '结果', '文件', '本次', '相关', '核对',
                         '记录', '检查', '确认', '工作', '要求', '交接', '独立'})


def nums_of(text: str) -> set:
    return set(re.findall(r'\d+(?:\.\d+)?', str(text or '')))


def bgs_of(text: str) -> set:
    out = set()
    for run in re.findall(r'[\u4e00-\u9fff]{2,}', str(text or '')):
        for i in range(len(run) - 1):
            bg = run[i:i + 2]
            if bg not in _STOP_TOKENS and bg not in _GENERIC_BG:
                out.add(bg)
    return out


def words_of(text: str) -> set:
    return set(re.findall(r'[a-z_][a-z0-9_]{2,}', str(text or '').lower()))


_MEASURE_WORDS = frozenset({'项', '人', '名', '个', '条', '台', '件', '元', '批', '组', '张', '份', '次', '天', '页', '吨', '米', '章'})


def _num_measure_units(num: str, text: str) -> set:
    """Measure words immediately following a standalone number (e.g. '6 项' -> {'项'}, 'total=6' -> set())."""
    units = set()
    for m in re.finditer(r'(?<![\d.])' + re.escape(str(num)) + r'\s*([^\s\dA-Za-z=])?', str(text or '')):
        u = m.group(1)
        if u in _MEASURE_WORDS:
            units.add(u)
    return units


def kvs_of(text: str) -> set:
    return {(m.group(1).lower(), m.group(2).strip('`"\''))
            for m in re.finditer(r'([A-Za-z_][A-Za-z0-9_.\-]{0,31})\s*=\s*([^\s,，;；|]+)', str(text or ''))}


def _assert_verified_evidence_related(work, item_clean: str, ev: dict, comp_records: list, idx: int) -> None:
    """R4-05: bind each verified item to an unambiguous completed item and verify fact equivalence.

    - Item correspondence: exact/normalized name, bounded ID token, or meaningful description overlap.
      Unmatchable descriptions are rejected rather than silently skipping evidence verification.
    - Evidence equivalence: direct completed proof (same path / identical bytes / canonical same text),
      OR independent proof sharing BOTH a business-subject anchor AND a verified-value anchor.
      A single isolated number (e.g. '6' in training attendance vs 6 items) or a bare mention of the
      original filename inside an unrelated attachment is NEVER sufficient.
    - When draft.completed carries no evidence baseline (comp_records empty), there is no completed
      record to cross-check against; plain existence/readability was already verified by evidence_ref.
    """
    if not comp_records:
        return
    exact_matches, id_matches, fuzzy_matches = [], [], []
    item_id_like = bool(re.fullmatch(r'[A-Za-z][A-Za-z0-9_\-]{0,31}', item_clean))
    for ci, cev in comp_records:
        ci_s = str(ci or '').strip()
        if not ci_s:
            continue
        exact = ci_s == item_clean or (_canon_norm(ci_s) and _canon_norm(ci_s) == _canon_norm(item_clean))
        ci_id_like = bool(re.fullmatch(r'[A-Za-z][A-Za-z0-9_\-]{0,31}', ci_s))
        id_hit = bool(
            (item_id_like and re.search(r'(?<![A-Za-z0-9])' + re.escape(item_clean) + r'(?![A-Za-z0-9])', ci_s))
            or (ci_id_like and re.search(r'(?<![A-Za-z0-9])' + re.escape(ci_s) + r'(?![A-Za-z0-9])', item_clean))
        )
        if exact:
            exact_matches.append((ci_s, cev))
        elif id_hit:
            id_matches.append((ci_s, cev))
    if exact_matches:
        matches = exact_matches
    elif id_matches:
        matches = id_matches
    else:
        for ci, cev in comp_records:
            ci_s = str(ci or '').strip()
            if not ci_s:
                continue
            shared_bg = bgs_of(item_clean) & bgs_of(ci_s)
            shared_w = words_of(item_clean) & words_of(ci_s)
            if len(shared_bg) >= 2 or (len(shared_bg) >= 1 and len(shared_w) >= 1):
                fuzzy_matches.append((ci_s, cev))
        matches = fuzzy_matches
    distinct_items = {ci_s for ci_s, _ in matches}
    if len(distinct_items) > 1:
        raise ValueError(
            f'handoff_check.verified[{idx}].item={item_clean!r} 对应存在歧义，同时命中多个已完成事项 {sorted(distinct_items)}：'
            f'须改用唯一的已完成事项编号或完整原文消除歧义'
        )
    if not matches:
        raise ValueError(
            f'handoff_check.verified[{idx}].item={item_clean!r} 无法无歧义对应到 draft.completed 中已登记的完成事项：'
            f'须使用已登记事项编号/原文，或提供能明确对应同一完成事项的 ID 或描述'
        )
    ev_text = _read_text_or_none(Path(work) / ev['path'])
    for _ci, cev in matches:
        if not isinstance(cev, dict):
            continue
        if ev.get('path') == cev.get('path') or ev.get('file_sha256') == cev.get('file_sha256'):
            return
        c_text = _read_text_or_none(Path(work) / cev['path'])
        if ev_text is None or c_text is None:
            continue
        ev_norm = re.sub(r'\s+', ' ', ev_text).strip()
        c_norm = re.sub(r'\s+', ' ', c_text).strip()
        if ev_norm and ev_norm == c_norm:
            return
        subj_text = str(_ci) + ' ' + (c_text or '')
        shared_nums = nums_of(ev_text) & nums_of(c_text)
        shared_kvs = kvs_of(ev_text) & kvs_of(c_text)
        shared_subj_bg = bgs_of(ev_text) & bgs_of(subj_text)
        shared_subj_w = words_of(ev_text) & (words_of(subj_text) | words_of(item_clean))
        subject_ok = (len(shared_subj_bg) >= 2
                      or (len(shared_subj_bg) >= 1 and (bool(shared_subj_w) or len(shared_nums) >= 2)))
        # Filter out shared numbers that carry conflicting business measure words (e.g. '6 项' vs '6 人')
        clean_nums = set()
        for n in shared_nums:
            uc = _num_measure_units(n, c_text)
            ue = _num_measure_units(n, ev_text)
            if uc and ue and uc.isdisjoint(ue):
                continue
            clean_nums.add(n)
        if nums_of(c_text) or nums_of(ev_text):
            value_ok = bool(
                len(clean_nums) >= 3
                or (len(clean_nums) >= 2 and (len(shared_subj_bg) >= 2 or bool(shared_subj_w)))
                or (bool(shared_kvs) and len(clean_nums) >= 1)
            )
        else:
            value_ok = len(shared_subj_bg) >= 3
        if subject_ok and value_ok:
            return
    raise ValueError(
        f'handoff_check.verified[{idx}] 的证据 {ev.get("path")} 与已完成事项 {item_clean!r} 不相干或未关联同一验收对象：'
        f'须引用该事项在 completed 中登记的完成证据原件，或提供同时具备同一业务对象锚点与可核数值/观测正证的独立等价证据'
    )


def validate_plain_handoff(work, draft: dict) -> dict:
    """Gate for cross-agent `publish --to` outside a quality contract (R4-05)."""
    hc = draft.get('handoff_check')
    if not isinstance(hc, dict):
        raise ValueError('跨端移交（非质量合同内审核）缺少 handoff_check：须先自审已做项再给接手端明确判据，'
                         '包含 verified[{item, evidence}]、criteria_for_receiver[具体判据]、thinking（stage=handoff 思维记录）；'
                         '纯中途工作接力也须列明已完成证据与下一步判据')
    verified = hc.get('verified')
    if not isinstance(verified, list) or not verified:
        raise ValueError('handoff_check.verified 至少给出 1 条 {item, evidence} 已完成且已自审的证据')
    comp_items = {str(c.get('item')).strip() for c in (draft.get('completed') or [])
                  if isinstance(c, dict) and c.get('item') is not None and str(c.get('item')).strip()}
    slogan_items = {'已完成', '完成', '已做完', '做好了', '搞定了', '已完成事项', 'done', 'ok', '通过'}
    norm_verified = []
    for i, row in enumerate(verified):
        if not isinstance(row, dict):
            raise ValueError('handoff_check.verified 项须为对象')
        item_s = row.get('item')
        if not isinstance(item_s, str) or not item_s.strip() or item_s.strip().lower() in slogan_items or _canon_norm(item_s) in {_canon_norm(s) for s in slogan_items} or _looks_vague_padded(item_s):
            raise ValueError(f'handoff_check.verified[{i}].item 过于空泛（{item_s!r}）：须写具体完成事项（事项 ID 或「对什么对象完成了什么可核结果」），不能只写「已完成」')
        item_clean = item_s.strip()
        is_item_id = bool(re.fullmatch(r'[A-Za-z][A-Za-z0-9_\-]{0,63}', item_clean))
        if is_item_id and comp_items:
            if item_clean not in comp_items:
                raise ValueError(f'handoff_check.verified[{i}].item={item_clean!r} 未出现在 draft.completed 已登记事项中，不能把未完成或无关编号算作已完成证据')
        elif len(item_clean) < 6:
            raise ValueError(f'handoff_check.verified[{i}].item={item_clean!r} 过短且非已登记事项编号，请写明具体完成内容')
        ev = evidence_ref(work, row.get('evidence'))
        comp_recs = []
        for c in (draft.get('completed') or []):
            if isinstance(c, dict) and c.get('item') and c.get('evidence'):
                try:
                    comp_recs.append((c.get('item'), evidence_ref(work, c.get('evidence'))))
                except (ValueError, OSError):
                    continue
        _assert_verified_evidence_related(work, item_clean, ev, comp_recs, i)
        norm_verified.append({'item': item_clean, 'evidence': ev})
    crits = hc.get('criteria_for_receiver')
    if not isinstance(crits, list) or not crits:
        raise ValueError('handoff_check.criteria_for_receiver 须给出至少 1 条接手端完成判据（达到什么标准算完成）')
    norm_crits = []
    for i, c in enumerate(crits):
        c_s = req_text(c, f'criteria_for_receiver[{i}]', 10)
        if _looks_vague_padded(c_s) or not _METHOD_WORD_RE.search(c_s) or not _OBSERVABLE_RE.search(c_s):
            raise ValueError(
                f'criteria_for_receiver[{i}] 须写清「对象 + 验证方式 + 可观察结果」（当前={c_s!r}）：'
                f'要有核对/复算/运行/检查等方法与数值/退出码/字段一致等可观察结果，不能写「确认达到之前标准即可」')
        norm_crits.append(c_s)
    goal_text = ' '.join(str(draft.get(k) or '') for k in ('goal', 'stage', 'next'))
    thinking = validate_thinking('handoff', goal_text, hc.get('thinking'))
    return {'verified': norm_verified, 'criteria_for_receiver': norm_crits, 'thinking': thinking}
