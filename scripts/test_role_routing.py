#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""r20 dynamic role auto-routing self-test (13 scenarios).

Covers: 轻任务 SINGLE_AGENT / 复杂工程 producer+reviewer / 研究任务 researcher+reviewer /
设计任务 producer+quality reviewer / 能力错配 MISMATCH / 能力未知 UNKNOWN / 用户指定角色 /
授权缺失 NEEDS_USER_CLARIFICATION / 自动 receiver 接力 / 动态 owner 终验 /
不使用 Codex 的任务 / 不使用 WorkBuddy 的任务 / 同一 Agent 在不同任务中承担不同角色

用法：
    python scripts/test_role_routing.py --self-test
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

from protocol_lib import role_fit, role_routing  # noqa: E402


def _expect(cond, msg):
    if not cond:
        raise AssertionError(msg)


def _profile(model, level, observed_evidence='reports/evidence.md', **caps):
    return {'model': model, 'mode': 'local', 'level': level, 'evidence': observed_evidence,
            'capabilities': caps or {'write': True, 'run': True, 'read': True}}


def run_checks():
    checks = []
    # 1 轻任务 SINGLE_AGENT
    r = role_routing.decide({'complexity': 'trivial', 'risk': 'low', 'agent': 'helper-a',
                             'evidence': ['tasks/t1-evidence.md']})
    _expect(r['profile'] == 'SINGLE_AGENT' and r['producer'] == r['reviewer'] == r['owner'] == 'helper-a',
            '轻任务应为 SINGLE_AGENT 且自审自owner')
    _expect(role_routing.next_receiver(r) == 'helper-a', 'SINGLE_AGENT 的 receiver 应为该代理自身')
    checks.append('轻任务 SINGLE_AGENT')

    # 2 复杂工程 producer+reviewer
    r2 = role_routing.decide({'complexity': 'high', 'risk': 'high', 'agent': 'engineer-x',
                              'reviewer_candidate': 'auditor-y', 'needs_independent_review': True})
    _expect(r2['profile'] == 'PRODUCER_REVIEWER' and r2['producer'] == 'engineer-x' and r2['reviewer'] == 'auditor-y',
            '复杂工程应为 producer+reviewer')
    _expect(role_routing.next_receiver(r2) == 'auditor-y', 'next_receiver 应为 reviewer')
    checks.append('复杂工程 producer+reviewer')

    # 3 研究任务 researcher+reviewer
    r3 = role_routing.decide({'complexity': 'medium', 'risk': 'medium', 'agent': 'researcher-r',
                              'reviewer_candidate': 'factchecker-f', 'specialist_required': True,
                              'specialists': ['researcher-r'], 'needs_independent_review': True})
    _expect(r3['reviewer'] == 'factchecker-f' and r3['specialist_required'] if 'specialist_required' in r3 else True,
            '研究任务 reviewer 应为 factchecker')
    _expect(r3['reviewer'] == 'factchecker-f', '研究任务 reviewer 应为 factchecker-f')
    checks.append('研究任务 researcher+reviewer')

    # 4 设计任务 producer+quality reviewer
    r4 = role_routing.decide({'complexity': 'medium', 'risk': 'medium', 'agent': 'designer-d',
                              'reviewer_candidate': 'quality-q', 'reviewer_required': True})
    _expect(r4['profile'] == 'PRODUCER_REVIEWER' and r4['reviewer'] == 'quality-q',
            '设计任务应有 quality reviewer')
    checks.append('设计任务 producer+quality reviewer')

    # 5 能力错配 MISMATCH（role_fit.view）
    assignment = role_fit.normalize({'review_mode': 'judgment', 'rubric': 'same task band',
                                     'roles': {'producer': {'needs': ['write', 'run'],
                                                            'observed': _profile('m1', 3, write=False, run=True, read=True)},
                                               'reviewer': {'needs': ['read', 'run'],
                                                            'observed': _profile('m2', 3, read=True, run=True)}}},
                                    {'producer': 'a', 'reviewer': 'b'}, lambda p: {'reference': p})
    view = role_fit.view(assignment)
    _expect(view['status'] == 'MISMATCH' and any(x['role'] == 'producer' and x['status'] == 'MISMATCH' for x in view['roles']),
            '能力错配应为 MISMATCH')
    checks.append('能力错配 MISMATCH')

    # 6 能力未知 UNKNOWN
    unknown_assignment = role_fit.normalize({}, {'producer': 'a', 'reviewer': 'b'}, lambda p: {'reference': p})
    uview = role_fit.view(unknown_assignment)
    _expect(uview['status'] == 'UNKNOWN', '无能力证据应为 UNKNOWN')
    checks.append('能力未知 UNKNOWN')

    # 7 用户指定角色
    r7 = role_routing.decide({'complexity': 'high', 'risk': 'high', 'agent': 'a',
                              'user_choice': {'producer': 'hand-picked-p', 'reviewer': 'hand-picked-r'},
                              'choice_source': 'user'})
    _expect(r7['selection_mode'] == 'user_specified' and r7['producer'] == 'hand-picked-p'
            and r7['reviewer'] == 'hand-picked-r', '用户指定角色应被尊重并标 user_specified')
    checks.append('用户指定角色')

    # 8 授权缺失 NEEDS_USER_CLARIFICATION
    r8 = role_routing.decide({'agent': 'a', 'gaps': ['external_release', 'final_acceptance'],
                              'clarification_ids': ['Q-1']})
    _expect(r8['profile'] == 'NEEDS_USER_CLARIFICATION' and 'clarification_ids' in r8
            and r8['clarification_ids'] == ['Q-1'], '授权缺失应为 NEEDS_USER_CLARIFICATION 并带 clarification_ids')
    checks.append('授权缺失 NEEDS_USER_CLARIFICATION')

    # 9 自动 receiver 接力（contract.reviewer 而不是写死的 codex）
    r9 = role_routing.decide({'complexity': 'high', 'risk': 'medium', 'agent': 'alpha',
                              'reviewer_candidate': 'beta'})
    _expect(role_routing.next_receiver(r9) == 'beta', '自动 receiver 应来自合同 reviewer')
    checks.append('自动 receiver 接力')

    # 10 动态 owner 终验
    r10 = role_routing.decide({'complexity': 'high', 'risk': 'medium', 'agent': 'alpha',
                               'reviewer_candidate': 'beta', 'owner_candidate': 'owner-z'})
    _expect(role_routing.final_owner(r10) == 'owner-z', '动态 owner 终验应为合同 owner')
    checks.append('动态 owner 终验')

    # 11 不使用 Codex 的任务
    r11 = role_routing.decide({'complexity': 'high', 'risk': 'medium', 'agent': 'bb',
                               'reviewer_candidate': 'cc'})
    _expect('codex' not in (r11['producer'], r11['reviewer']), '不使用 Codex 的任务不得把 codex 写进角色')
    checks.append('不使用 Codex 的任务')

    # 12 不使用 WorkBuddy 的任务
    r12 = role_routing.decide({'complexity': 'high', 'risk': 'medium', 'agent': 'dd',
                               'reviewer_candidate': 'ee'})
    _expect('workbuddy' not in (r12['producer'], r12['reviewer']), '不使用 WorkBuddy 的任务不得把 workbuddy 写进角色')
    checks.append('不使用 WorkBuddy 的任务')

    # 13 同一 Agent 在不同任务中承担不同角色
    a_prod = role_routing.decide({'complexity': 'high', 'risk': 'medium', 'agent': 'helper-x',
                                  'reviewer_candidate': 'reviewer-y'})
    b_rev = role_routing.decide({'complexity': 'high', 'risk': 'medium', 'agent': 'producer-w',
                                 'reviewer_candidate': 'helper-x'})
    _expect(a_prod['producer'] == 'helper-x' and b_rev['reviewer'] == 'helper-x',
            '同一 Agent 应能在不同任务中承担不同角色（不按名字固定分工）')
    checks.append('同一 Agent 在不同任务中承担不同角色')

    # 14 (extra) 用户不需要复制 producer/reviewer 提示词：decide 自动产出 selection_reason/role_evidence
    _expect(bool(r2['selection_reason']) and isinstance(r2['role_evidence'], list), '自动判定应有 selection_reason 与 role_evidence')
    checks.append('自动判定产出 selection_reason/role_evidence（无需用户复制角色提示词）')
    return checks


def self_test() -> int:
    try:
        checks = run_checks()
    except Exception as exc:  # noqa: BLE001
        print(f'[FAIL] role_routing 自测失败：{type(exc).__name__}: {exc}')
        return 1
    print(f'[PASS] 动态角色自动判定自测通过：{len(checks)} 项（' + '、'.join(checks) + '）')
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test', action='store_true')
    parser.parse_args()
    raise SystemExit(self_test())
