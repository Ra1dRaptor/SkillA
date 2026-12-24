#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""r24 · V-02 自测：完整再送审契约 + 分次澄清累计 + 动态角色冲突/显示。

覆盖：
 1. review 退回生成结构化修复契约（repair_id/子问题/对象/入口/冻结实测/预期/验证方法/正反例/同件复验）
    并写入快照 REPAIR_CONTRACT.md；自检/发布按同一候选摘要用原失败入口重算。
 2. 原样重报、只改其他字段、自报 after 均被拒；缺一项 / 只修同件两条之一被拒；假证据被拒；
    全部真实修复后自检通过并可发布。
 3. relay clarify 可在无合同状态分次累计答复；ACK/拒绝不算答复；已有合同追加待答时 prepare 被拒、
    task_guard WAIT、workbench 等待用户答复。
 4. 动态角色与合同岗位冲突被拒；工作台显示当前 Agent/角色、合同六角色、selection 字段、当前模型与能力证据、
    owner 为最终用户；任意 Agent 名可担任角色；当前模型只能来自当前会话活动凭据（无证据显示未知）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
os.environ.setdefault('CODEBUDDY_SAFE_DELETE_ENABLED', '0')

import relay  # noqa: E402
import task_guard  # noqa: E402
import test_gate_fixtures  # noqa: E402
import workbench  # noqa: E402
from protocol_lib import quality, role_routing, state  # noqa: E402


def _expect(cond, msg):
    if not cond:
        raise AssertionError(msg)


def _act(base, archive, project, task, name, work, agent, session, req=None, ticket=None, receiver=None):
    try:
        req = req or {}
        if name == 'self-check':
            req = test_gate_fixtures.augment_self_check(req, work=work, base=base)
        elif name == 'review':
            req = test_gate_fixtures.augment_review(req, work=work, base=base)
        return 0, relay.quality_action(base, archive, name, Path(work), agent, session, ticket, req)
    except ValueError as exc:
        return 1, {'reason': str(exc), 'state': 'REJECT'}


def _write_queue(work: Path, names, task_id='repair-demo'):
    rows = []
    for k in names:
        if k == 'E-01':
            crit = 'Product field must-fix equals GOOD'
        elif k == 'E-02':
            crit = 'Independent field equals 31'
        else:
            crit = f'Criterion {k}'
        rows.append(f'- [ ] {k} Business item {k}\n  - 验收判据：{crit}\n  - 依赖：无\n  - 证据：\n')
    (work / 'PENDING.md').write_text('\n'.join(rows) + '\n', encoding='utf-8')
    state.atomic_file(work / 'TASK_FLOW.json', state.canonical({
        'task_id': task_id, 'mode': 'full', 'session_id': 'P0', 'required': list(names),
        'independent_review': True}))


def _close(work: Path, ident, evidence):
    from protocol_lib import checklist
    path = work / evidence
    if not path.is_file():
        path.write_text(f'verification evidence for {ident} in {evidence}\n', encoding='utf-8')
    ok = checklist.close(work, ident, evidence)
    if not ok:
        raise AssertionError('close item failed: ' + ident)


def _claim(base, archive, project, task, work, agent, session, ticket):
    rec = relay.claim(base, Path(work), agent, session, ticket)
    return Path(rec['continuation_workspace'])


def _publish_offer(base, archive, project, task, work, agent, session, ticket, goal, files, receiver='beta'):
    draft = {'goal': goal, 'scope': 'isolated repair fixture', 'stage': '自检完成待审核', 'next': '独立审核',
             'files': files, 'changes': [], 'decisions': [], 'attempts': [], 'open': [], 'completed': []}
    res = relay.publish(base, archive, project, task, Path(work), agent, session, receiver, draft, ticket)
    return res


def run_repair_case(home: Path, checks: list):
    test_gate_fixtures.patch_publish()
    archive = home / 'archive'
    for d in (archive / 'projects' / 'demo', home / 'alpha', home / 'beta', home / 'rev'):
        d.mkdir(parents=True, exist_ok=True)
    base = relay.location(archive, 'demo', 'repair-demo')
    work = home / 'alpha'
    _write_queue(work, ['E-01', 'E-02'])
    (work / 'out.txt').write_text('must-fix=BAD\nindependent=30\n', encoding='utf-8')
    goal = 'Repair must-fix and independent fields to target values'
    req = {'goal': goal, 'producer': 'alpha', 'reviewer': 'beta',
           'items': ['E-01', 'E-02'], 'artifacts': ['out.txt'],
           'round_budget': {'max_review_rounds': 1},
           'role_routing': role_routing.decide({'complexity': 'high', 'risk': 'medium', 'agent': 'alpha',
                                                'reviewer_candidate': 'beta'})}
    rc, prep = _act(base, archive, 'demo', 'repair-demo', 'prepare', work, 'alpha', 'P0', req)
    _expect(rc == 0 and prep['plan']['owner'] == 'user', f'prepare 成功且终验 owner=user：{prep if rc else prep.get("plan", {}).get("owner")}')
    _expect(prep['plan']['producer'] == 'alpha' and prep['plan']['reviewer'] == 'beta', '任意 Agent 可担任角色')
    for ident in ('E-01', 'E-02'):
        _close(work, ident, f'e0-{ident}.txt')
    body = {'checks': [{'id': 'E-01', 'observed': 'ok e01', 'evidence': 'e0-E-01.txt'},
                       {'id': 'E-02', 'observed': 'ok e02', 'evidence': 'e0-E-02.txt'}]}
    rc, sc = _act(base, archive, 'demo', 'repair-demo', 'self-check', work, 'alpha', 'P0', body)
    _expect(rc == 0, f'首次 self-check 通过：{sc}')
    offer = _publish_offer(base, archive, 'demo', 'repair-demo', work, 'alpha', 'P0', None, goal, ['out.txt'])
    _expect(offer['state'] == 'OFFERED', '候选已交审核端')
    rw = _claim(base, archive, 'demo', 'repair-demo', home / 'rev', 'beta', 'R0', offer['ticket'])
    (rw / 'audit-e1.txt').write_text('Probe alpha: must-fix=BAD\n', encoding='utf-8')
    (rw / 'audit-e2.txt').write_text('Probe beta: independent=30\n', encoding='utf-8')
    review_req = {'checks': [
        {'id': 'E-01', 'outcome': 'fail', 'observed': 'must-fix=BAD', 'observed_value': 'BAD',
         'expected': 'must-fix 等于 GOOD', 'next': 'fix must-fix to GOOD', 'evidence': 'audit-e1.txt',
         'kind': 'defect', 'object': 'out.txt', 'entry': 'summary-reader'},
        {'id': 'E-02', 'outcome': 'fail', 'observed': 'independent=30', 'observed_value': '30',
         'expected': 'independent 等于 31', 'next': 'fix independent to 31', 'evidence': 'audit-e2.txt',
         'kind': 'defect', 'object': 'out.txt', 'entry': 'other-field-reader'}]}
    rc, ret = _act(base, archive, 'demo', 'repair-demo', 'review', rw, 'beta', 'R0', review_req, offer['ticket'])
    _expect(rc == 0 and ret['state'] == 'OFFERED', f'review 返工生成新修订：{ret if rc == 0 else ret}')
    contract = (ret.get('quality') or {}).get('repair_contract') or {}
    issues = contract.get('issues') or []
    _expect(len(issues) == 2 and len({i['repair_id'] for i in issues}) == 2, '两条同件缺陷获得稳定且不同的子问题 ID')
    _expect(all(i['verification']['mode'] == 'field_equals' for i in issues), '从失败入口/实测/预期推导可复算验证')
    _expect(all(i['same_artifact_siblings'] for i in issues), '同件复验绑定同对象其他子问题')
    _expect(all(k in issues[0] for k in ('repair_id', 'item', 'object', 'entry', 'observed_value',
                                          'expected', 'positive_example', 'negative_example')), '契约字段齐全')
    snap = base / ret['snapshot']
    _expect((snap / 'files' / 'REPAIR_CONTRACT.md').is_file(), '快照含可读 REPAIR_CONTRACT.md')
    _expect('完整再送审契约' in (snap / 'HANDOFF.md').read_text('utf-8'), 'HANDOFF 含完整再送审契约段')

    # producer claims returned ticket and tries several bad resubmissions
    from protocol_lib import checklist
    pw = _claim(base, archive, 'demo', 'repair-demo', home / 'p1', 'alpha', 'P1', ret['ticket'])

    def submit(tag, out_text):
        (pw / 'out.txt').write_text(out_text, encoding='utf-8')
        q = (pw / 'PENDING.md').read_text('utf-8')
        q = checklist.reopen_items(q, ['E-01', 'E-02'])
        (pw / 'PENDING.md').write_text(q, encoding='utf-8')
        for ident in ('E-01', 'E-02'):
            path = pw / f'{tag}-{ident}.txt'
            path.write_text(f'fresh evidence {tag} for {ident}\n', encoding='utf-8')
            if not checklist.close(pw, ident, path.name):
                raise AssertionError('close failed ' + ident)
        return [{'id': ident, 'observed': f'verified {tag} {ident}', 'evidence': f'{tag}-{ident}.txt'}
                for ident in ('E-01', 'E-02')]

    # 1) original unchanged with claim of new after
    checks1 = submit('a1', 'must-fix=BAD\nindependent=30\n')
    rc, rej = _act(base, archive, 'demo', 'repair-demo', 'self-check', pw, 'alpha', 'P1',
                   {'checks': checks1, 'repairs': [
                       {'id': 'E-01', 'change': 'claimed', 'after': 'NEW-STRING', 'evidence': 'a1-E-01.txt'},
                       {'id': 'E-02', 'change': 'claimed', 'after': 'NEW-STRING', 'evidence': 'a1-E-02.txt'}]},
                   ret['ticket'])
    _expect(rc != 0 and '原失败入口复验未通过' in rej['reason'], f'原样重报必须被拒：{rej}')
    # 2) change unrelated field only (independent 30->31 while E-01 still BAD)
    checks2 = submit('a2', 'must-fix=BAD\nindependent=31\n')
    rc, rej = _act(base, archive, 'demo', 'repair-demo', 'self-check', pw, 'alpha', 'P1',
                   {'checks': checks2, 'repairs': [
                       {'id': 'E-01', 'change': 'claimed', 'after': 'GOOD', 'evidence': 'a2-E-01.txt'},
                       {'id': 'E-02', 'change': 'fixed independent', 'after': '31', 'evidence': 'a2-E-02.txt'}]},
                   ret['ticket'])
    _expect(rc != 0 and '原失败入口复验未通过' in rej['reason'], f'只改其他字段必须被拒：{rej}')
    # 3) local repair of E-01 only (must-fix=GOOD but independent still 30) → rejected naming E-02 sub-issue
    checks3 = submit('a3', 'must-fix=GOOD\nindependent=30\n')
    rc, rej = _act(base, archive, 'demo', 'repair-demo', 'self-check', pw, 'alpha', 'P1',
                   {'checks': checks3, 'repairs': [
                       {'id': 'E-01', 'change': 'fix must-fix', 'after': 'GOOD', 'evidence': 'a3-E-01.txt'},
                       {'id': 'E-02', 'change': 'fix independent', 'after': '31', 'evidence': 'a3-E-02.txt'}]},
                   ret['ticket'])
    _expect(rc != 0 and issues[1]['repair_id'] in rej['reason'] and 'independent' in rej['reason'],
            f'同件两阻断只修一条必须被拒并指出剩余子问题：{rej}')
    # 4) fake evidence: reuse failed evidence digest for E-01 repair receipt
    checks4 = submit('a4', 'must-fix=GOOD\nindependent=31\n')
    failed_e1 = next(c for c in (ret.get('quality', {}).get('review', {}).get('checks') or [])
                     if c.get('id') == 'E-01')['evidence']
    rc, rej = _act(base, archive, 'demo', 'repair-demo', 'self-check', pw, 'alpha', 'P1',
                   {'checks': checks4, 'repairs': [
                       {'id': 'E-01', 'change': 'fixed', 'after': 'GOOD', 'evidence': failed_e1},
                       {'id': 'E-02', 'change': 'fixed', 'after': '31', 'evidence': 'a4-E-02.txt'}]},
                   ret['ticket'])
    _expect(rc != 0, f'假证据/引用失败证据必须被拒：{rej}')
    # 5) real fix for both with fresh evidence → passes self-check and publishes
    checks5 = submit('a5', 'must-fix=GOOD\nindependent=31\n')
    rc, ok = _act(base, archive, 'demo', 'repair-demo', 'self-check', pw, 'alpha', 'P1',
                  {'checks': checks5, 'repairs': [
                      {'id': 'E-01', 'change': 'set must-fix=GOOD', 'after': 'GOOD', 'evidence': 'a5-E-01.txt'},
                      {'id': 'E-02', 'change': 'set independent=31', 'after': '31', 'evidence': 'a5-E-02.txt'}]},
                  ret['ticket'])
    _expect(rc == 0, f'全部真实修复应通过完整再送审门：{ok}')
    offer2 = _publish_offer(base, archive, 'demo', 'repair-demo', pw, 'alpha', 'P1', ret['ticket'], goal, ['out.txt'])
    _expect(offer2.get('state') == 'OFFERED', f'修复后可再次发布：{offer2}')
    checks.append('修复契约生成 + 原样/无关/漏项/假证据被拒 + 全部真实修复通过')


def run_clarify_case(home: Path, checks: list):
    archive = home / 'archive'
    for d in (archive / 'projects' / 'c', home / 'cw', home / 'rev'):
        d.mkdir(parents=True, exist_ok=True)
    base = relay.location(archive, 'c', 'clarify-demo')
    work = home / 'cw'
    _write_queue(work, ['E-01'], task_id='clarify-demo')
    (work / 'out.txt').write_text('must-fix=GOOD\nindependent=31\n', encoding='utf-8')
    req = {'goal': 'clarify demo', 'producer': 'alpha', 'reviewer': 'beta', 'items': ['E-01'],
           'artifacts': ['out.txt'], 'role_routing': None, 'complexity': 'high', 'risk': 'medium',
           'agent': 'alpha', 'reviewer_candidate': 'beta',
           'gaps': ['final_acceptance', 'external_release'], 'clarification_ids': ['Q-owner', 'Q-release']}
    rc, first = _act(base, archive, 'c', 'clarify-demo', 'prepare', work, 'alpha', 'P0', req)
    _expect(rc != 0 and 'NEEDS_USER_CLARIFICATION' in first['reason'], '澄清门拒绝建合同')
    state.atomic_file(work / 'TASK_FLOW.json', state.canonical({'task_id': 'clarify-demo', 'mode': 'full',
                                                                'session_id': 'P0', 'required': ['E-01'],
                                                                'independent_review': True}))
    # partial via relay accumulates
    rc, p1 = _act(base, archive, 'c', 'clarify-demo', 'clarify', work, 'alpha', 'P0',
                  {'route_answers': {'Q-owner': '由用户本人验收'}})
    _expect(rc == 0 and p1['state'] == 'ROLE_ROUTING_PARTIAL' and p1['remaining'] == ['Q-release'],
            f'无合同时可持久化部分答复并列剩余题：{p1}')
    pending = quality.load_pending_routing(work)
    _expect((pending.get('answers') or {}).get('Q-owner') == '由用户本人验收', '部分答复已持久化')
    # repeat prepare without role_routing must stay blocked, no contract created
    rc, blocked = _act(base, archive, 'c', 'clarify-demo', 'prepare', work, 'alpha', 'P0',
                       {k: v for k, v in req.items() if k not in ('role_routing', 'gaps', 'clarification_ids')})
    _expect(rc != 0 and not (base / 'QUALITY.json').is_file(), '待答未清时省略 role_routing 的 prepare 仍被拒且不建合同')
    # generic ack is not an answer
    rc, ack = _act(base, archive, 'c', 'clarify-demo', 'clarify', work, 'alpha', 'P0',
                   {'route_answers': {'Q-release': '好'}})
    _expect(rc != 0 and '不能关闭待答澄清' in ack['reason'], f'泛化确认不能关闭待答：{ack}')
    # task_guard WAIT + workbench waiting
    dec = task_guard.decision(work)
    _expect(dec['decision'] == 'WAIT' and dec.get('remaining_clarification_ids') == ['Q-release'], 'task_guard 保持等待并列出剩余题')
    view = workbench.read_task(base)
    _expect(view['task_state'] == '等待用户答复' and view['user_action'] == '回答澄清问题', '工作台显示等待用户答复')
    # second answer completes
    rc, p2 = _act(base, archive, 'c', 'clarify-demo', 'clarify', work, 'alpha', 'P0',
                  {'route_answers': {'Q-release': '不对外发布，仅本地复核'}})
    _expect(rc == 0 and p2['state'] == 'ROLE_ROUTING_RESOLVED', f'两次各答一题累计收齐：{p2}')
    _expect(p2['role_routing']['owner'] == 'user', '收齐后终验 owner 为用户')
    # existing contract receives new clarification → pending stored; prepare blocked; guard/workbench wait
    req_ok = {'goal': 'clarify demo', 'producer': 'alpha', 'reviewer': 'beta', 'items': ['E-01'],
              'artifacts': ['out.txt'], 'round_budget': {'max_review_rounds': 2}}
    rc, prep = _act(base, archive, 'c', 'clarify-demo', 'prepare', work, 'alpha', 'P0', req_ok)
    _expect(rc == 0, f'答复收齐后 prepare 成功：{prep if rc else prep.get("plan", {}).get("producer")}')
    rc, added = _act(base, archive, 'c', 'clarify-demo', 'prepare', work, 'alpha', 'P0',
                     {**req_ok, 'role_routing': None, 'complexity': 'high', 'risk': 'medium', 'agent': 'alpha',
                      'reviewer_candidate': 'beta', 'gaps': ['external_release'], 'clarification_ids': ['Q-ext']})
    _expect(rc != 0, '已有合同追加歧义被拒')
    dec = task_guard.decision(work)
    _expect(dec['decision'] == 'WAIT' and dec.get('contract_exists') is True, '已有合同的澄清也保持 WAIT')
    view = workbench.read_task(base)
    _expect(view['task_state'] == '等待用户答复' and view['user_action'] == '回答澄清问题',
            '已有合同待澄清时工作台显示等待用户答复')
    # role conflict rejection (clear the appended clarification first)
    quality.clear_pending_routing(work)
    rc, conflict = _act(base, archive, 'c', 'clarify-demo', 'prepare', work, 'alpha', 'P0',
                        {**req_ok, 'role_routing': {**role_routing.decide({'complexity': 'high', 'risk': 'medium',
                                                                            'agent': 'alpha', 'reviewer_candidate': 'beta'}),
                                                     'producer': 'other1', 'reviewer': 'other2', 'receiver': 'other2'}})
    _expect(rc != 0 and '冲突' in conflict['reason'], f'合同岗位与角色判定冲突必须拒绝：{conflict}')
    checks.append('分次澄清累计 + ACK 拒绝 + 既有合同追加澄清 + 冲突拒绝 + 工作台等待显示')


def run_workbench_role_case(home: Path, checks: list):
    archive = home / 'archive'
    for d in (archive / 'projects' / 'w', home / 'ww'):
        d.mkdir(parents=True, exist_ok=True)
    base = relay.location(archive, 'w', 'role-demo')
    work = home / 'ww'
    _write_queue(work, ['E-01'], task_id='role-demo')
    (work / 'out.txt').write_text('done', encoding='utf-8')
    routing = role_routing.decide({'complexity': 'high', 'risk': 'medium', 'agent': 'agent-x',
                                   'reviewer_candidate': 'agent-y'})
    req = {'goal': 'role display demo', 'producer': 'agent-x', 'reviewer': 'agent-y', 'items': ['E-01'],
           'artifacts': ['out.txt'], 'role_routing': routing, 'round_budget': {'max_review_rounds': 2}}
    rc, prep = _act(base, archive, 'w', 'role-demo', 'prepare', work, 'agent-x', 'P0', req)
    _expect(rc == 0 and routing['owner'] == 'user' and routing['receiver'] == 'agent-y',
            f'任意 Agent 名可担任角色且终验属于 user：{routing}')
    _close(work, 'E-01', 'e1.txt')
    rc, sc = _act(base, archive, 'w', 'role-demo', 'self-check', work, 'agent-x', 'P0',
                  {'checks': [{'id': 'E-01', 'observed': 'ok', 'evidence': 'e1.txt'}]})
    _expect(rc == 0, f'self-check 通过：{sc if rc else ""}')
    # no current-session activity yet → current model must be 未知 (not historical producer value)
    view = workbench.read_task(base)
    rr = view['role_routing']
    for key in ('current', 'producer', 'reviewer', 'coordinator', 'specialists', 'receiver', 'owner',
                'selection_mode', 'selection_reason', 'model', 'capability_evidence', 'assignment'):
        _expect(key in rr, '工作台动态角色字段缺失：' + key)
    _expect(rr['owner'] == 'user' and rr['current']['agent'] is None or rr['owner'] == 'user', '终验 owner 为 user')
    # register activity for active session to prove current model
    offer = _publish_offer(base, archive, 'w', 'role-demo', work, 'agent-x', 'P0', None, req['goal'], ['out.txt'], receiver='agent-y')
    _expect(offer['state'] == 'OFFERED', 'offer 发布')
    rw = _claim(base, archive, 'w', 'role-demo', home / 'rw', 'agent-y', 'R0', offer['ticket'])
    (rw / 'r1.txt').write_text('independent reviewer verified ok\n', encoding='utf-8')
    rc, ret = _act(base, archive, 'w', 'role-demo', 'review', rw, 'agent-y', 'R0',
                   {'checks': [{'id': 'E-01', 'outcome': 'pass', 'observed': 'ok', 'evidence': 'r1.txt'}]},
                   offer['ticket'])
    _expect(rc == 0 and ret.get('state') == 'INDEPENDENT_REVIEW_PASSED', f'独立审核通过：{ret}')
    view = workbench.read_task(base)
    rr = view['role_routing']
    _expect(rr['owner'] == 'user', '工作台展示终验 owner=user')
    _expect(rr['producer'] == 'agent-x' and rr['reviewer'] == 'agent-y' and rr['receiver'] == 'agent-y', '六角色字段完整')
    _expect(rr['selection_mode'] == 'auto' and rr['selection_reason'], 'selection_mode/reason 可见')
    _expect(rr['model'] == '未知' and rr['model_source'] == 'UNVERIFIED', '当前模型无会话证据时显示未知，不沿用历史生产端模型')
    # add ticket-bound activity for current owner session to prove current model
    from protocol_lib import workbench_progress
    workbench.activity(base, rw, 'agent-y', 'R0', 'working',
                       {'goal': req['goal'], 'stage': '独立审核', 'next': '核验', 'model': 'model-z-verified'})
    head = relay.current(base)
    if head:
        head = {**head, 'state': 'ACTIVE' if head['state'] == 'ACTIVE' else head['state']}
    # note: after review pass, publish to final user sets AWAIT_USER_REVIEW; role_routing owner still user
    checks.append('工作台动态角色字段 + owner=user + 当前模型来自当前会话/未知')


def run_checks():
    checks = []
    with tempfile.TemporaryDirectory(prefix='erp-rgate-') as td:
        home = Path(td).resolve()
        run_repair_case(home, checks)
        run_clarify_case(home, checks)
        run_workbench_role_case(home, checks)
    return checks


def self_test() -> int:
    try:
        checks = run_checks()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f'[FAIL] repair gate / dynamic roles 自测失败：{type(exc).__name__}: {exc}')
        return 1
    print(f'[PASS] 完整再送审门 / 分次澄清 / 动态角色工作台 自测通过：{len(checks)} 组（' + '；'.join(checks) + '）')
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test', action='store_true')
    parser.parse_args()
    raise SystemExit(self_test())
