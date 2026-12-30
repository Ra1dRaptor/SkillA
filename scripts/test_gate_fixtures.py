"""TEST-ONLY fixture builders for existing regression suites under the stricter gates.

Never imported by production code (relay.py / quality.py / submit_gates.py never import this).
Only fills ABSENT fields so explicit negative tests can pass None / empty values and still fail.
Pass request/draft key `_no_gate_fixture: True` to skip all auto-filling for that call.
"""
from __future__ import annotations

import uuid
from pathlib import Path


def _router():
    import thinking_router
    return thinking_router


def _context_from_base(base):
    from protocol_lib import quality, state
    base = Path(base)
    plan, history = {}, {}
    qfile = base / 'QUALITY.json'
    if qfile.is_file():
        plan = (state.read_json(qfile).get('plan') or {})
    cur_file = base / 'CURRENT.json'
    if cur_file.is_file():
        cur = state.read_json(cur_file)
        snap = cur.get('snapshot')
        cp = base / snap / 'checkpoint.json' if snap else None
        if cp and cp.is_file():
            history = state.read_json(cp).get('quality') or {}
    domain = plan.get('domain') if isinstance(plan.get('domain'), str) else 'engineering'
    deliv = plan.get('deliverable', 'implementation')
    text = quality._task_text(plan, history) if plan else ''
    return text, domain, deliv


def _resolve_base(work, base=None, archive=None, project=None, task=None):
    if base is not None:
        return Path(base)
    if archive and project and task:
        return Path(archive) / 'projects' / str(project) / 'handoffs' / str(task)
    return None


def make_thinking(stage: str, text: str, domain: str = 'engineering', deliverable: str = 'implementation') -> dict:
    tr = _router()
    methods = tr.required_methods(stage, text, domain=domain, deliverable=deliverable)
    applied = []
    brief = ' '.join(str(text or '').split())[:40] or stage
    for m in methods:
        mid = m['id']
        steps = tr.METHODS[mid].get('steps') or ['按判据执行具体核查']
        applied.append({
            'id': mid,
            'trigger': f'{stage} 阶段针对任务特征触发 {mid}',
            'finding': f'在任务「{brief}」下用 {m["name"]} 分析得到：{tr.METHODS[mid].get("summary", "")[:45]}（关注点 {mid}）',
            'decision_change': f'据此对 {mid} 落实动作：{str(steps[0])[:45]}，并纳入本轮必跑验证清单（{m["id"]}）',
        })
    return {'applied': applied}


def augment_self_check(req: dict, work=None, plan_text: str = '', deliverable: str = 'implementation',
                       domain: str = 'engineering', base=None, archive=None, project=None, task=None) -> dict:
    req = dict(req)
    if req.pop('_no_gate_fixture', False):
        return req
    b = _resolve_base(work, base, archive, project, task)
    text, dom, deliv = ('', domain, deliverable)
    if b is not None:
        text, dom, deliv = _context_from_base(b)
    if plan_text:
        text = (text + '；' if text else '') + plan_text
    deliverable = deliv
    domain = dom
    work = Path(work) if work is not None else None
    if 'thinking' not in req:
        req['thinking'] = make_thinking('self_check', text, domain=domain, deliverable=deliverable)
    if 'hidden_audit' not in req and work is not None:
        is_doc = deliverable == 'plan'
        cats = (['ambiguity', 'missing_constraint', 'unverifiable_criterion', 'assumption_gap']
                if is_doc else ['boundary', 'failure_recovery', 'state_concurrency', 'compat_caller'])
        out_dir = work / 'reports' / 'fixture-audit'
        out_dir.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex[:8]
        probes = []
        ev_list = []
        for c in cats:
            fname = f'audit-{token}-{c}.log'
            content = f'{c} real fixture probe {token}: executed invalid/edge case check for current files; result expected.\n'
            (out_dir / fname).write_text(content, encoding='utf-8', newline='\n')
            rel = f'reports/fixture-audit/{fname}'
            ev_list.append(rel)
            probes.append({
                'category': c,
                'hypothesis': f'若 {c} 条件触发，当前交付可能出现与目标不符的异常（批次 {token}）',
                'method': f'按 {c} 构造非 happy-path 输入并从真实入口核对结果（{token}）',
                'evidence': rel,
                'observed': f'{c} 实测探针命令退出码为 0，非法/边界输入按断言拒绝且未产生意外文件，日志 {rel} 含 result expected（样本 {token}）',
                'outcome': 'clean',
            })
        obj1_ev, obj2_ev = ev_list[0], ev_list[1]
        req['hidden_audit'] = {
            'probes': probes,
            'adversarial_objections': [
                {'objection': f'对抗异议甲：边界或非法输入是否会让结果静默出错而不报错（{token}）',
                 'disposition': 'refuted', 'reason': f'已用非法与空输入实测反驳，入口拒绝且不产出错误文件（{token}）', 'evidence': obj1_ev},
                {'objection': f'对抗异议乙：重复调用或旧格式输入是否破坏兼容与幂等（{token}）',
                 'disposition': 'fixed', 'reason': f'已复核幂等与兼容分支并复跑调用方回归用例（{token}）', 'evidence': obj2_ev},
            ],
            'no_unresolved_defects': True,
        }
    return req


def augment_review(req: dict, plan_text: str = '', deliverable: str = 'implementation', domain: str = 'engineering',
                   base=None, archive=None, project=None, task=None, work=None) -> dict:
    req = dict(req)
    if req.pop('_no_gate_fixture', False):
        return req
    b = _resolve_base(work, base, archive, project, task)
    text, dom, deliv = (plan_text, domain, deliverable)
    if b is not None:
        ctext, dom, deliv = _context_from_base(b)
        text = ctext or plan_text
    if 'thinking' not in req:
        req['thinking'] = make_thinking('review', text, domain=dom, deliverable=deliv)
    checks = req.get('checks')
    if isinstance(checks, dict):
        req['checks'] = {ident: _augment_review_row(ident, row) for ident, row in checks.items()}
    elif isinstance(checks, list):
        req['checks'] = [_augment_review_row(r.get('id') if isinstance(r, dict) else '?', r) if isinstance(r, dict) else r
                         for r in checks]
    if 'scope_freeze_ack' not in req:
        req['scope_freeze_ack'] = True
    if 'resubmit_conditions' not in req:
        req['resubmit_conditions'] = ['全部修复项按各自 pass_test 在原失败入口复验通过，且全量回归测试命令退出码为 0']
    return req


def _augment_review_row(ident, row):
    row = dict(row)
    if row.get('outcome') in ('fail', 'unverifiable'):
        if 'pass_test' not in row:
            row['pass_test'] = {
                'verify_by': f'在原失败入口对 {ident} 执行复验脚本并比对目标字段与原始输入（审核批次标记）',
                'positive': f'{ident} 目标字段实测值等于合同预期值且复验命令退出码为 0',
                'negative': f'{ident} 仍为原失败实测值或复验命令非零退出，或仅改无关字段未修目标项',
            }
        if 'escape_note' not in row:
            row['escape_note'] = {
                'kind_reason': 'prior_untestable_now_verified',
                'why_missed': f'上一轮该项证据不完整无法独立判定，本轮补齐复验入口后确认仍不符 {ident}',
            }
    return row


def augment_plain_publish(draft: dict, work=None, plan_text: str = '') -> dict:
    draft = dict(draft)
    if draft.pop('_no_gate_fixture', False):
        return draft
    if 'handoff_check' not in draft and work is not None:
        text = plan_text or ' '.join(str(draft.get(k) or '') for k in ('goal', 'stage', 'next'))
        comp = [c for c in (draft.get('completed') or [])
                if isinstance(c, dict) and c.get('item') and isinstance(c.get('evidence'), str)]
        if comp:
            verified = [{'item': str(comp[0]['item']), 'evidence': str(comp[0]['evidence'])}]
        else:
            out_dir = Path(work) / 'reports'
            out_dir.mkdir(parents=True, exist_ok=True)
            ev = out_dir / f'handoff-check-{uuid.uuid4().hex[:8]}.txt'
            ev.write_text('plain handoff self-check evidence for completed scope\n', encoding='utf-8', newline='\n')
            rel = ev.relative_to(Path(work)).as_posix()
            verified = [{'item': '已完成交接范围内工作并自审', 'evidence': rel}]
        draft['handoff_check'] = {
            'verified': verified,
            'criteria_for_receiver': ['接手端按原冻结判据逐项核对并运行对应验证命令退出码为 0'],
            'thinking': make_thinking('handoff', text),
        }
    return draft


def patch_publish():
    import relay
    if getattr(relay.publish, '_erp_fixture_wrapped', False):
        return
    orig = relay.publish

    def wrapped(base, archive, project, task, work, agent, session, receiver, draft, *args, **kwargs):
        draft = augment_plain_publish(draft, work=work)
        return orig(base, archive, project, task, work, agent, session, receiver, draft, *args, **kwargs)

    wrapped._erp_fixture_wrapped = True
    relay.publish = wrapped


def augment_cli_req(action, req, work, archive=None, project=None, task=None, base=None):
    if req is None or not isinstance(req, dict):
        return req
    if action in ('self-check', 'self_check'):
        return augment_self_check(req, work=work, base=base, archive=archive, project=project, task=task)
    if action == 'review':
        return augment_review(req, base=base, archive=archive, project=project, task=task, work=work)
    if action == 'publish':
        return augment_plain_publish(req, work=work)
    return req
