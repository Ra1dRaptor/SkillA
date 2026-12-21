# -*- coding: utf-8 -*-
"""r20: dynamic role auto-routing (SINGLE_AGENT / producer / reviewer / coordinator / specialists).

No Agent name is bound to a role.  Any Agent may serve any role; the selection depends only on
the task's risk, goal, deliverables, capabilities, permissions, tools and independence needs.

Decision is *stored* so downstream tools (relay/workbench/review) can read it instead of guessing.
Stored keys:
  producer, reviewer, coordinator, specialists, receiver, owner, selection_mode,
  selection_reason, role_evidence, clarification_ids
"""
from __future__ import annotations

from . import state

PROFILES = ('SINGLE_AGENT', 'NEEDS_USER_CLARIFICATION')
SELECTION_MODES = ('auto', 'user_specified', 'hybrid')
# what the user must decide / authorize is the ONLY thing that triggers a user question
CLARIFY_GAPS = {
    'final_acceptance': '缺少最终验收权',
    'external_release': '缺少外部发布或不可逆动作授权',
    'cost': '用户必须决定费用',
    'platform': '用户必须决定平台',
    'privacy': '用户必须决定隐私',
    'risk_preference': '用户必须决定风险偏好',
    'missing_input': '缺少关键输入',
    'reviewer_unavailable': '审核能力不足且没有可替代 Agent',
}


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def _str_list(value):
    if value is None:
        return []
    if not isinstance(value, list) or any(not _nonempty(v) for v in value):
        raise ValueError('role_routing 的 %s 须为字符串数组' % 'list')
    return list(value)


def _agent(value, name):
    if not _nonempty(value):
        raise ValueError('role_routing 缺 %s' % name)
    return value.strip()


def _agent_list(value, name):
    if value is None:
        return []
    if not isinstance(value, list) or any(not _nonempty(v) for v in value):
        raise ValueError('role_routing.%s 须为字符串数组' % name)
    return [v.strip() for v in value]


def _evidence(value):
    """role_evidence may be a list of {path, note} / {path} / str references."""
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ValueError('role_evidence 须为字符串或记录数组')
    out = []
    for item in value:
        if isinstance(item, str) and item.strip():
            out.append({'path': item.strip()})
        elif isinstance(item, dict):
            path = item.get('path') or item.get('evidence') or item.get('reference')
            if not _nonempty(path):
                raise ValueError('role_evidence 记录缺 path')
            row = {'path': path.strip()}
            if _nonempty(item.get('note')):
                row['note'] = item['note'].strip()
            out.append(row)
        else:
            raise ValueError('role_evidence 记录格式无效')
    return out


def normalize(raw):
    """Validate a routing decision; raises ValueError for an internally inconsistent decision."""
    if not isinstance(raw, dict):
        raise ValueError('动态角色判定须为对象')
    selection_mode = raw.get('selection_mode') or 'auto'
    if selection_mode not in SELECTION_MODES:
        raise ValueError('selection_mode 须为 auto / user_specified / hybrid')
    producer = _agent(raw.get('producer'), 'producer')
    reviewer = _agent(raw.get('reviewer'), 'reviewer')
    coordinator = raw.get('coordinator')
    if coordinator is not None and not _nonempty(coordinator):
        raise ValueError('role_routing.coordinator 须为非空字符串或 null')
    specialists = _agent_list(raw.get('specialists'), 'specialists')
    receiver = raw.get('receiver')
    if receiver is not None and not _nonempty(receiver):
        raise ValueError('role_routing.receiver 须为非空字符串或 null')
    owner = raw.get('owner')
    if owner is not None and not _nonempty(owner):
        raise ValueError('role_routing.owner 须为非空字符串或 null')
    # Consistency: if there is no reviewer, it is single-agent (producer == reviewer == owner).
    profile = raw.get('profile')
    if profile is not None:
        if profile not in ('AUTO', 'SINGLE_AGENT', 'PRODUCER_REVIEWER', 'NEEDS_USER_CLARIFICATION'):
            raise ValueError('profile 须为 AUTO/SINGLE_AGENT/PRODUCER_REVIEWER/NEEDS_USER_CLARIFICATION')
    reason = raw.get('selection_reason')
    if not _nonempty(reason):
        raise ValueError('缺 selection_reason（为何这样分工）')
    evidence = _evidence(raw.get('role_evidence'))
    clar = _str_list(raw.get('clarification_ids') or [])
    return {
        'producer': producer,
        'reviewer': reviewer,
        'coordinator': coordinator.strip() if isinstance(coordinator, str) and coordinator.strip() else None,
        'specialists': specialists,
        'receiver': receiver.strip() if isinstance(receiver, str) and receiver.strip() else None,
        'owner': owner.strip() if isinstance(owner, str) and owner.strip() else None,
        'selection_mode': selection_mode,
        'selection_reason': reason.strip(),
        'role_evidence': evidence,
        'clarification_ids': clar,
        'profile': profile,
    }


def decide(request):
    """Decide the routing from task facts.  Returns a normalized routing dict.

    Input (request) may carry explicit overrides from user/clarification:
      - same_agent, complexity, risk, needs_independent_review
      - reviewer_required, coordinator_required, specialist_required
      - producer_candidate, reviewer_candidate, coordinator_candidate, specialist_candidates
      - user_choice (explicit role assignment), api_available / tool_available
      - gaps: list of keys from CLARIFY_GAPS; clarification_ids
      - evidence: list of references (task risk / goal / deliverables / capability / permission)
      - selection_reason: caller-provided reason (optional)
    """
    if not isinstance(request, dict):
        raise ValueError('动态角色判定输入须为对象')
    evidence = _evidence(request.get('evidence') or request.get('role_evidence'))
    clar = _str_list(request.get('clarification_ids') or [])
    gaps = request.get('gaps') or []
    if not isinstance(gaps, list) or any(g not in CLARIFY_GAPS for g in gaps):
        raise ValueError('gaps 只接受：' + '、'.join(CLARIFY_GAPS))
    user_choice = request.get('user_choice') or {}
    if user_choice:
        selection_mode = 'user_specified'
    elif request.get('choice_source') == 'user':
        selection_mode = 'user_specified'
    else:
        selection_mode = 'auto'

    def pick(explicit, default):
        return explicit if _nonempty(explicit) else default

    producer_candidate = pick(user_choice.get('producer'), pick(request.get('producer_candidate'), request.get('agent') or 'producer'))
    reviewer_candidate = pick(user_choice.get('reviewer'), pick(request.get('reviewer_candidate'), request.get('agent') or 'producer'))
    coordinator_candidate = pick(user_choice.get('coordinator'), pick(request.get('coordinator_candidate'), producer_candidate))
    specialist_candidates = _agent_list(
        user_choice.get('specialists') or request.get('specialist_candidates') or request.get('specialists'), 'specialists')

    complexity = request.get('complexity') or 'medium'
    risk = request.get('risk') or 'medium'
    if complexity not in ('trivial', 'low', 'medium', 'high'):
        raise ValueError('complexity 须为 trivial/low/medium/high')
    if risk not in ('low', 'medium', 'high'):
        raise ValueError('risk 须为 low/medium/high')
    needs_independent = bool(request.get('needs_independent_review', False))
    reviewer_required = bool(request.get('reviewer_required', False))
    coordinator_required = bool(request.get('coordinator_required', False))
    specialist_required = bool(request.get('specialist_required', False))

    # profile decision
    if gaps:
        profile = 'NEEDS_USER_CLARIFICATION'
        reason = '等待用户一次澄清/授权：' + '；'.join(CLARIFY_GAPS[g] for g in gaps)
        return normalize({
            'producer': producer_candidate, 'reviewer': reviewer_candidate,
            'coordinator': coordinator_candidate if coordinator_required else None,
            'specialists': specialist_candidates, 'receiver': None, 'owner': None,
            'selection_mode': selection_mode, 'selection_reason': reason,
            'role_evidence': evidence, 'clarification_ids': clar, 'profile': profile,
        })

    independent_needed = needs_independent or reviewer_required or risk == 'high' or complexity in ('high',) or specialist_required
    if complexity == 'trivial' and not needs_independent and not reviewer_required and not coordinator_required and not specialist_required:
        # Single agent: one agent does the work, is its own reviewer/owner.
        profile = 'SINGLE_AGENT'
        reason = '轻任务：单端可完成并自检，无需独立审核端或协调端'
        return normalize({
            'producer': producer_candidate, 'reviewer': producer_candidate,
            'coordinator': None, 'specialists': [], 'receiver': producer_candidate, 'owner': producer_candidate,
            'selection_mode': selection_mode, 'selection_reason': request.get('selection_reason') or reason,
            'role_evidence': evidence, 'clarification_ids': clar, 'profile': profile,
        })
    if not independent_needed:
        # medium/low complexity without review need -> single agent still viable
        profile = 'SINGLE_AGENT'
        reason = '当前复杂度与风险不需要独立审核端；单端自检即可交付'
        return normalize({
            'producer': producer_candidate, 'reviewer': producer_candidate,
            'coordinator': coordinator_candidate if coordinator_required else None,
            'specialists': specialist_candidates, 'receiver': producer_candidate, 'owner': producer_candidate,
            'selection_mode': selection_mode, 'selection_reason': request.get('selection_reason') or reason,
            'role_evidence': evidence, 'clarification_ids': clar, 'profile': profile,
        })

    # producer + reviewer (independent review needed)
    if reviewer_candidate == producer_candidate:
        # cannot review itself; a second (different) agent is required
        alternate = request.get('reviewer_candidate_alt') or request.get('reviewer_candidate')
        if alternate and alternate != producer_candidate:
            reviewer_candidate = alternate
        else:
            raise ValueError('需要独立审核但审核端与生产端为同一 Agent；请提供可替代的审核端或由用户指定')
    profile = 'PRODUCER_REVIEWER'
    receiver = reviewer_candidate  # next receiver = reviewer (contract reviewer)
    # final acceptance belongs to the human user (contract owner); an Agent only submits/reviews
    owner = request.get('owner_candidate') or 'user'
    reason = request.get('selection_reason') or (
        '复杂/高风险任务需要独立审核：生产端 %s，审核端 %s' % (producer_candidate, reviewer_candidate))
    return normalize({
        'producer': producer_candidate, 'reviewer': reviewer_candidate,
        'coordinator': coordinator_candidate if coordinator_required else None,
        'specialists': specialist_candidates,
        'receiver': receiver, 'owner': owner,
        'selection_mode': selection_mode, 'selection_reason': reason,
        'role_evidence': evidence, 'clarification_ids': clar, 'profile': profile,
    })



def needs_clarification(routing):
    """True when the routing decision says the task must wait for the user before any contract/execution."""
    return isinstance(routing, dict) and routing.get('profile') == 'NEEDS_USER_CLARIFICATION'


def gate_problem(routing):
    """Return the gate problem text when the routing blocks contract creation/execution, else None."""
    if not needs_clarification(routing):
        return None
    ids = [c for c in (routing.get('clarification_ids') or []) if isinstance(c, str) and c.strip()]
    reason = (routing.get('selection_reason') or '').strip() or '角色路由要求用户澄清'
    tail = '；待答问题 ID：' + '、'.join(ids) if ids else ''
    return ('动态角色判定为 NEEDS_USER_CLARIFICATION（等待用户一次性澄清/授权后再冻结角色与合同）。'
            + reason + tail)


def resolve_with_answers(routing, answers):
    """After user answers are complete, decide whether the role set can be frozen.

    routing: original NEEDS_USER_CLARIFICATION routing (carries clarification_ids).
    answers: mapping id -> user answer/source (non-empty values).
    Returns (frozen_routing, missing_ids).  frozen_routing is a normalized routing with profile
    PRODUCER_REVIEWER or SINGLE_AGENT (never NEEDS_USER_CLARIFICATION) and the chosen
    producer/reviewer/receiver/owner.  Raises ValueError when a required answer is missing.
    """
    if not needs_clarification(routing):
        raise ValueError('当前 routing 不是 NEEDS_USER_CLARIFICATION，无需走澄清放行')
    ids = [c for c in (routing.get('clarification_ids') or []) if isinstance(c, str) and c.strip()]
    if not isinstance(answers, dict):
        raise ValueError('用户答复须为 {id: answer}')
    missing = [i for i in ids if not (isinstance(answers.get(i), str) and answers.get(i).strip())]
    if missing:
        raise ValueError('仍有待答澄清项未收齐：' + '、'.join(missing) + '；不得冻结角色/合同')
    chosen = {}
    for i in ids:
        chosen[i] = answers[i].strip()
    # The answers may carry explicit role choices (e.g. "producer=agentA") or free text.
    # If the caller supplies role_choice, honor it; otherwise keep the routing candidates, but
    # a reviewer must differ from producer for independent review.
    producer = routing.get('producer') or 'producer'
    reviewer = routing.get('reviewer') or producer
    owner = routing.get('owner') or 'user'
    receiver = routing.get('receiver') or reviewer
    reason = (routing.get('selection_reason') or '') + '；用户已答复：' + '；'.join(
        f'{i}={chosen[i][:60]}' for i in ids)
    proof = list(routing.get('role_evidence') or [])
    return normalize({
        'profile': routing.get('profile') if routing.get('profile') != 'NEEDS_USER_CLARIFICATION' else 'PRODUCER_REVIEWER',
        'producer': producer, 'reviewer': reviewer,
        'coordinator': routing.get('coordinator'), 'specialists': routing.get('specialists') or [],
        'receiver': receiver, 'owner': owner,
        'selection_mode': routing.get('selection_mode') or 'auto',
        'selection_reason': reason,
        'role_evidence': proof,
        'clarification_ids': [],
    }), []

def next_receiver(routing):
    """Where a publish goes: reviewer when independent review exists, else producer/self."""
    base = routing.get('profile') == 'SINGLE_AGENT'
    if base:
        return routing.get('receiver') or routing.get('producer')
    return routing.get('reviewer')


def final_owner(routing):
    return routing.get('owner') or routing.get('reviewer') or routing.get('producer')


def summary(routing):
    """Small read-only view for workbench / reports."""
    return {
        'profile': routing.get('profile'),
        'producer': routing.get('producer'),
        'reviewer': routing.get('reviewer'),
        'coordinator': routing.get('coordinator'),
        'specialists': routing.get('specialists') or [],
        'receiver': routing.get('receiver'),
        'owner': routing.get('owner'),
        'selection_mode': routing.get('selection_mode'),
        'selection_reason': routing.get('selection_reason'),
        'clarification_ids': routing.get('clarification_ids') or [],
    }
