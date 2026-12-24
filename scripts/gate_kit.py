#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Print the exact request skeleton + required thinking IDs for self-check / review / handoff.

Anti-copy design: skeletons contain EMPTY strings and false attestation flags by default so
an untouched copy-paste is rejected by runtime gates. The model must actually think and fill
real evidence. This tool never fabricates thinking or audit answers.

Usage:
  python scripts/gate_kit.py --stage self_check [--goal "目标与判据"] [--domain engineering] [--deliverable implementation]
  python scripts/gate_kit.py --stage review
  python scripts/gate_kit.py --stage handoff
  python scripts/gate_kit.py --self-test
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(HERE / 'protocol_lib') not in sys.path:
    sys.path.insert(0, str(HERE))

from protocol_lib import submit_gates  # noqa: E402


def build_kit(stage: str, goal: str = '', domain: str = 'engineering', deliverable: str = 'implementation') -> dict:
    norm_stage = {'self-check': 'self_check', 'self_check': 'self_check', 'review': 'review',
                  'handoff': 'handoff', 'prepare': 'intake', 'intake': 'intake'}.get(stage, stage)
    router_stage = {'self_check': 'self_check', 'review': 'review', 'handoff': 'handoff', 'intake': 'intake'}[norm_stage]
    req_methods = []
    try:
        import thinking_router
        req_methods = thinking_router.required_methods(router_stage, goal, domain=domain, deliverable=deliverable)
    except ImportError:
        pass
    thinking_skeleton = {
        'applied': [{'id': m['id'], 'trigger': '', 'finding': '', 'decision_change': ''} for m in req_methods]
    }
    base = {
        'stage': router_stage,
        'thinking_required': [{'id': m['id'], 'name': m['name'], 'question': m['question']} for m in req_methods],
        'thinking_command': f'python -B -X utf8 scripts/thinking_router.py --stage {router_stage} --task "{goal or "<目标与判据>"}" --domain {domain} --deliverable {deliverable}',
        'playbook': 'references/thinking-playbook.md',
        'thinking_skeleton': thinking_skeleton,
    }
    if norm_stage == 'self_check':
        cats = list(submit_gates.DOC_HUNT_CATEGORIES[:5] if deliverable == 'plan' else submit_gates.HUNT_CATEGORIES[:5])
        base['request_skeleton'] = {
            'checks': [{'id': '<判据ID，须覆盖全部冻结判据>', 'outcome': 'pass', 'observed': '', 'evidence': ''}],
            'thinking': thinking_skeleton,
            'hidden_audit': {
                'probes': [{'category': c, 'hypothesis': '', 'method': '', 'evidence': '', 'observed': '', 'outcome': 'clean'} for c in cats],
                'adversarial_objections': [
                    {'objection': '', 'disposition': 'refuted', 'reason': '', 'evidence': ''},
                    {'objection': '', 'disposition': 'fixed', 'reason': '', 'evidence': ''},
                ],
                'no_unresolved_defects': False,
            },
        }
        base['how_to_fill'] = [
            '推荐先用 probe_runner 真实跑探针：写好 spec.json（artifacts 列业务成品、probes 给 ≥4 个不同 category 的 command 与预期退出码/输出），运行 python scripts/probe_runner.py run --workspace <工作区> --spec <spec.json>；再把 hidden_audit 写成 {"probe_run_id": "<返回的 run_id>", "probes": [{"id": "<探针id>", "hypothesis": "..."}, ...4个以上不同类别], "adversarial_objections": [...], "no_unresolved_defects": true}。',
            '也可走 manual_files 模式（如骨架）：每个 probe 给真实 evidence 文件或 file#L行号，no_unresolved_defects 必须改为 true，adversarial_objections 各填 disposition（refuted/fixed）+ reason + evidence。',
            'self-check 通过后到 publish --to 之间不要改任何工作区文件；publish 后把返回 JSON 里 handoff_delivery.prompt 原样贴进最终回复代码块。',
        ]
    elif norm_stage == 'review':
        base['request_skeleton'] = {
            'checks': [{'id': '<每个冻结判据ID>', 'outcome': 'pass|fail|unverifiable', 'observed': '', 'expected': '', 'next': '', 'evidence': '',
                        'pass_test': {'verify_by': '', 'positive': '', 'negative': ''}}],
            'thinking': thinking_skeleton,
            'resubmit_conditions': [],
            'scope_freeze_ack': False,
        }
        base['how_to_fill'] = [
            '非 pass 项必须有 expected（非套话）与 pass_test（verify_by/positive/negative 各≥10字非套话，positive≠negative）。',
            '复审（第2轮起）新出现的阻断还须给 escape_note={"kind_reason":"repair_regression|prior_untestable_now_verified|frozen_criterion_missed_initially","why_missed":"..."}。',
            '有阻断退回时，把 scope_freeze_ack 改为 true（承诺满足全部 resubmit_conditions 且无新回归即通过，不临时追加未冻结要求），并在 resubmit_conditions 写出整体送审准入标准。',
            '审核证据文件不得与生产端自检证据文件相同；一次 review 找全全部阻断，禁止挤牙膏。',
            '退回后最终回复末尾必须原样附上返回 JSON 中 handoff_delivery.prompt 代码块。',
        ]
    else:
        base['request_skeleton'] = ({'handoff_check': {'verified': [{'item': '', 'evidence': ''}],
                                                        'criteria_for_receiver': [],
                                                        'thinking': thinking_skeleton}}
                                    if norm_stage == 'handoff' else {'thinking': thinking_skeleton})
        base['how_to_fill'] = ['thinking 每项填真实 trigger/finding(≥14字)/decision_change(≥10字)，缺必需 id 或写套话会被拒。',
                               '跨端 publish --to 草稿放 handoff_check；最终回复原样附 handoff_delivery.prompt。']
    return base


def self_test() -> int:
    for st in ('self_check', 'review', 'handoff', 'intake'):
        k = build_kit(st, '示例任务：核对金额与日期')
        # Anti-copy property: skeletons must NOT pass real gates untouched.
        rejected = False
        try:
            submit_gates.validate_thinking(k['stage'], '示例任务：核对金额与日期', k['thinking_skeleton'])
        except ValueError:
            rejected = True
        assert rejected, f'{st} 空骨架竟然通过了 thinking 校验'
    k = build_kit('self_check', '实现导出接口')
    assert len(k['request_skeleton']['hidden_audit']['probes']) >= 4
    print('[PASS] gate_kit 自测通过：各阶段骨架齐全，未填空骨架被硬门拒绝（防照抄模板）')
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--stage', default='self_check')
    ap.add_argument('--goal', default='')
    ap.add_argument('--domain', default='engineering')
    ap.add_argument('--deliverable', default='implementation')
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    print(json.dumps(build_kit(args.stage, args.goal, args.domain, args.deliverable), ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
