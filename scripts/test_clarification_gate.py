#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""r22 task 2: end-to-end clarification gate regression (NEEDS_USER_CLARIFICATION).

Covers:
- quality.prepare refuses to create an executable contract; QUALITY.json is NOT written; pending stored.
- relay quality_action prepare refuses; publish/claim refused while pending.
- task_guard decision returns WAIT (waiting user clarification) and ready=[].
- workbench.read_task shows waiting-for-user-answer state (user_action=answer, role_pending ids).
- After all user answers are supplied (clarify role_routing), the gate opens: prepare succeeds and
  producer/reviewer/receiver/owner freeze; negative control: partial answers still blocked.

用法：
    python scripts/test_clarification_gate.py --self-test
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
import workbench  # noqa: E402
from protocol_lib import quality, role_routing, state  # noqa: E402


def _expect(cond, msg):
    if not cond:
        raise AssertionError(msg)


def _plan(work: Path) -> dict:
    # TASK_FLOW + PENDING fixture
    (work / 'PENDING.md').write_text(
        '- [ ] E-01 Build export\n  - 验收判据：Export file exists with required columns\n  - 依赖：无\n  - 证据：\n', 'utf-8')
    state.atomic_file(work / 'TASK_FLOW.json', state.canonical({
        'task_id': 'hygiene-demo', 'mode': 'full', 'session_id': 'C',
        'required': ['E-01'], 'independent_review': True}))
    return {
        'goal': 'Build export with required columns',
        'producer': 'alpha', 'reviewer': 'beta',
        'items': ['E-01'], 'artifacts': ['result.txt'],
        'questions': [], 'assumptions': ['default layout'],
        'role_routing': None,   # trigger decide()
        'complexity': 'high', 'risk': 'medium',
        'agent': 'alpha', 'reviewer_candidate': 'beta',
        'gaps': ['final_acceptance', 'external_release'],
        'clarification_ids': ['Q-accept', 'Q-release'],
    }


def run_checks():
    checks = []

    # --- 1) decide -> NEEDS_USER_CLARIFICATION stored by prepare; NO contract ---
    with tempfile.TemporaryDirectory(prefix='erp-gate-') as td:
        home = Path(td).resolve()
        archive = home / 'archive'
        for d in (archive / 'projects/demo', home / 'owner', home / 'alpha', home / 'beta'):
            d.mkdir(parents=True)
        base = relay.location(archive, 'demo', 'hygiene-demo')
        flow_work = home / 'alpha'
        req = _plan(flow_work)
        routing_expected = role_routing.decide(req)
        _expect(routing_expected['profile'] == 'NEEDS_USER_CLARIFICATION', '前置：decide 应返回 NEEDS_USER_CLARIFICATION')

        # quality.prepare must refuse and NOT write QUALITY.json
        raised = False
        try:
            quality.prepare(base, flow_work, 'alpha', 'S1', req)
        except ValueError as exc:
            raised = True
            _expect('NEEDS_USER_CLARIFICATION' in str(exc), '拒绝原因须包含 NEEDS_USER_CLARIFICATION: ' + str(exc)[:120])
        _expect(raised, 'quality.prepare 在 NEEDS_USER_CLARIFICATION 时不得创建可执行合同')
        _expect(not (base / 'QUALITY.json').is_file(), 'quality.prepare 拒绝后不得写入 QUALITY.json')
        pending = quality.load_pending_routing(flow_work)
        _expect(pending and pending['routing']['clarification_ids'] == ['Q-accept', 'Q-release'],
                '待澄清状态与 clarification_ids 应保留')
        checks.append('prepare-needs-clarification-refused-no-contract')

        # relay quality_action prepare refuses too
        raised = False
        try:
            relay.quality_action(base, archive, 'prepare', flow_work, 'alpha', 'S1', None, req)
        except ValueError as exc:
            raised = 'NEEDS_USER_CLARIFICATION' in str(exc)
        _expect(raised, 'relay prepare 在等待澄清时必须拒绝')
        _expect(not (base / 'QUALITY.json').is_file(), 'relay prepare 拒绝后无合同')
        checks.append('relay-prepare-refused')

        # relay publish refused while pending (no contract / pending gate)
        draft = {'goal': req['goal'], 'scope': 'demo', 'stage': 's', 'next': 'n', 'files': ['result.txt'],
                 'changes': [], 'decisions': [], 'attempts': [], 'open': [], 'completed': []}
        raised = False
        try:
            relay.publish(base, archive, 'demo', 'hygiene-demo', flow_work, 'alpha', 'S1', 'beta', draft)
        except ValueError:
            raised = True
        _expect(raised, 'relay publish 在等待澄清/无合同时必须拒绝')
        checks.append('relay-publish-refused')

        # relay claim refused while no OFFERED (nothing published)
        raised = False
        try:
            relay.claim(base, home / 'beta', 'beta', 'R1', 'no-ticket')
        except ValueError:
            raised = True
        _expect(raised, 'relay claim 在等待澄清/无票据时必须拒绝')
        checks.append('relay-claim-refused')

        # task_guard WAIT
        dec = task_guard.decision(flow_work)
        _expect(dec.get('decision') == 'WAIT' and dec.get('clarification_ids') == ['Q-accept', 'Q-release'],
                'task_guard 应保持等待澄清并列出 clarification_ids：' + json.dumps(dec, ensure_ascii=False)[:200])
        checks.append('task_guard-wait')

        # workbench 等待用户答复
        view = workbench.read_task(base)
        _expect(view is not None and view.get('task_state') == '等待用户答复' and view.get('user_action') == '回答澄清问题',
                'workbench 应显示等待用户答复：' + json.dumps(view, ensure_ascii=False)[:200] if view else 'None')
        _expect(view.get('wait_state') == 'NEEDS_USER_CLARIFICATION' and view.get('role_pending', {}).get('clarification_ids') == ['Q-accept', 'Q-release'],
                'workbench 应带 wait_state 与 clarification_ids')
        checks.append('workbench-waiting-user-answer')

        # partial answers still blocked
        raised = False
        try:
            quality.clarify_role_routing(flow_work, {'Q-accept': '用户本人终验'})
        except ValueError as exc:
            raised = 'Q-release' in str(exc)
        _expect(raised, '部分答复不得放行（仍缺 Q-release）')
        checks.append('partial-answers-still-blocked')
        _expect(quality.load_pending_routing(flow_work)['routing']['profile'] == 'NEEDS_USER_CLARIFICATION',
                '部分答复后仍保持 NEEDS_USER_CLARIFICATION')

        # complete answers -> gate opens -> prepare succeeds and freezes roles
        resolved = quality.clarify_role_routing(flow_work, {'Q-accept': '用户本人终验', 'Q-release': '已授权发布'})
        _expect(resolved['profile'] != 'NEEDS_USER_CLARIFICATION', '答复收齐后 profile 应不再是 NEEDS_USER_CLARIFICATION')
        _expect(resolved['producer'] and resolved['reviewer'] and resolved['receiver'] and resolved['owner'],
                '答复收齐后 producer/reviewer/receiver/owner 应冻结')
        checks.append('complete-answers-gate-opens')

        req2 = {k: v for k, v in req.items() if k not in ('gaps', 'clarification_ids', 'complexity', 'risk',
                                                          'agent', 'reviewer_candidate')}
        req2['producer'] = resolved['producer']; req2['reviewer'] = resolved['reviewer']
        data = quality.prepare(base, flow_work, 'alpha', 'S1', req2)
        _expect((base / 'QUALITY.json').is_file() and data['plan']['producer'] == resolved['producer']
                and data['plan']['reviewer'] == resolved['reviewer'], '答复收齐后 prepare 应成功并冻结角色')
        checks.append('prepare-succeeds-after-answers')
        # pending flag cleared
        pending_after = quality.load_pending_routing(flow_work)
        _expect(not pending_after or not role_routing.needs_clarification(pending_after.get('routing')),
                '合同建立后 pending 应清除/不再阻断')
        checks.append('pending-cleared-after-contract')

    return checks


def self_test() -> int:
    try:
        checks = run_checks()
    except Exception as exc:  # noqa: BLE001
        print(f'[FAIL] clarification gate 自测失败：{type(exc).__name__}: {exc}')
        return 1
    print(f'[PASS] 动态角色端到端澄清门自测通过：{len(checks)} 项（' + '、'.join(checks) + '）')
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test', action='store_true')
    parser.parse_args()
    raise SystemExit(self_test())
