"""Check the next authorised work item and optionally respond to WorkBuddy Code's Stop hook."""
import argparse
import json
import sys
import os
import shlex
import subprocess
import tempfile
import uuid
from pathlib import Path

from check_pending import parse_items
from protocol_lib import checklist, finding_gate, intake, quality, state


def pending_reviews(root):
    if not (root/".protocol-state"/"dispatch.json").is_file():
        return []
    import dispatch_guard
    return dispatch_guard.status(root)["open_waves"]


def workable_open_ids(root, plan, open_ids):
    """Open acceptance items that are not waiting on user/triage blocks."""
    blocked = plan.get("blocked") or {}
    triage = set(intake.unresolved_triage(root, plan, set(open_ids)))
    result = []
    for ident in open_ids:
        if ident in triage:
            continue
        block = blocked.get(ident) or {}
        if block.get("kind") in ("user_decision", "user_presence", "permission", "external_input"):
            continue
        result.append(ident)
    return result


def actionable_open(root, plan, lines=None):
    """Open items that are currently actionable (same facts as decision() for CLI and hooks)."""
    if lines is None:
        lines = parse_items((root / "PENDING.md").read_text("utf-8-sig"))
    open_items = [row for row in lines if not row["done"]]
    triage = intake.unresolved_triage(root, plan, {row["id"] for row in open_items})
    blocks = plan.get("blocked") or {}
    waiting, ready = [], []
    for item in open_items:
        ident = item["id"]
        if ident in triage:
            continue
        block = blocks.get(ident) or {}
        if (block.get("kind") in ("user_decision", "user_presence", "permission", "external_input")
                and all(isinstance(block.get(k), str) and block[k].strip()
                        for k in ("reason", "evidence", "resume_when"))):
            waiting.append(ident)
        else:
            ready.append(item)
    completed = {row["id"] for row in lines if row["done"]}
    can_start = [row for row in ready if checklist.dependencies(row) <= completed]
    return open_items, set(triage), waiting, can_start


def dispatch_gate(root, plan, open_ids):
    """r31/r33: complex tasks need a current, PENDING-bound covering decision before writes."""
    if plan.get("mode") != "full" or len(open_ids) < 2:
        return None
    path = root / ".protocol-state" / "dispatch.json"
    if not path.is_file():
        return {"required": True, "action": "DISPATCH-DECIDE",
                "reason": "尚未登记前置并发判定 --decide（复杂任务有 %d 个可执行业务验收项）" % len(open_ids)}
    import dispatch_guard
    try:
        ledger = dispatch_guard.load(root)
    except (OSError, ValueError) as exc:
        return {"required": True, "action": "DISPATCH-DECIDE", "reason": "并发判定记录不可读：" + str(exc)}
    decisions = [d for d in (ledger.get("decisions") or {}).values()
                 if d.get("task_id") == plan.get("task_id")]
    covering = []
    stale = []
    for decision in decisions:
        ids = {item.get("id") for item in decision.get("items", [])}
        if set(open_ids).issubset(ids):
            problem = dispatch_guard.binding_problem(root, decision)
            if problem:
                stale.append(problem)
            else:
                covering.append(decision)
    if not covering:
        reason = ("并发判定已失效：" + stale[0] + "；必须使用新 wave_id 重新 --decide"
                  if stale else "没有覆盖当前可执行业务验收项的前置并发判定 --decide")
        return {"required": True, "action": "DISPATCH-DECIDE", "reason": reason}
    latest = max(covering, key=lambda d: (d.get("at", ""), d.get("wave_id", "")))
    waves = [w for w in (ledger.get("waves") or {}).values()
             if (w.get("decision_id") or w.get("wave_id")) == latest.get("wave_id")]
    if latest.get("decision") == "parallel":
        if not waves:
            return {"required": True, "action": "DISPATCH-PLAN", "decision": latest,
                    "reason": "已判定并发（PARALLEL_GO）但尚未登记派遣波次 --plan"}
        live = [w for w in waves if (w.get("review") or {}).get("state") != "WITHDRAWN"]
        if not live:
            return {"required": True, "action": "DISPATCH-DECIDE", "decision": latest, "withdrawn": True,
                    "reason": "波次已撤回（仅关闭调度，不代表业务判定完成）：按当前事实重新 --decide 与 --plan"}
    return {"required": False, "decision": latest, "waves": waves,
            "wave": waves[0] if waves else None, "ledger": ledger}


def decision(root):
    with state.short_lock(root/".protocol-state"):
        plan=state.read_json(root/"TASK_FLOW.json")
        intake.recover(root,plan)
    if not isinstance(plan.get("task_id"),str) or not plan["task_id"] or plan.get("mode")!="full":
        raise ValueError("未登记全量任务")
    if plan.get("stop_event") in ("user_pause","user_cancel","host_terminated"):
        if not plan.get("event_evidence"):
            raise ValueError("停止事件缺可定位证据")
        return {"decision":"WAIT","reason":plan["stop_event"],"task_id":plan["task_id"]}
    lines=parse_items((root/"PENDING.md").read_text("utf-8-sig"))
    if not lines and not plan.get("required") and not pending_reviews(root):
        return {"task_id":plan["task_id"],"decision":"WAIT","reason":"已登记项目，等待第一项输入"}
    if any(not x["id"] for x in lines) or len({x["id"] for x in lines})!=len(lines):
        raise ValueError("待办为空、缺 ID 或重复，无法判全量完成")
    original=plan.get("required")
    if not isinstance(original,list) or (not original and lines) or len(original)!=len(set(original)) or not set(original).issubset({x["id"] for x in lines}):
        raise ValueError("冻结的原始必需项与待办不对应")
    intake.verified_resolutions(root,plan)
    open_items=[x for x in lines if not x["done"]]
    blocks=dict(plan.get("blocked",{}))
    base=relay_base(root,plan.get('session_id'),plan['task_id'])
    brief=quality.load(base) if base else None
    questions=quality.unanswered(brief) if brief else []
    pending_role_routing=quality.load_pending_routing(root)
    if pending_role_routing and quality.role_routing.needs_clarification(pending_role_routing.get('routing')):
        ids=pending_role_routing['routing'].get('clarification_ids') or []
        answers=pending_role_routing.get('answers') or {}
        remaining=[i for i in ids if i not in answers]
        return {"task_id":plan["task_id"],"decision":"WAIT","waiting":["ROLE_ROUTING_CLARIFICATION"],
                "clarification_ids":ids,"remaining_clarification_ids":remaining,"answers_received":sorted(answers.keys()),
                "role_routing_pending":True,"contract_exists":bool(brief),
                "reason":"动态角色判定为 NEEDS_USER_CLARIFICATION：等待用户一次性澄清/授权后再冻结或追加角色与合同（待答：" + "、".join(remaining or ids) + "）。",
                "resume_when":"收齐用户答复后调用 relay.py clarify，route_answers 传 {id: answer}，再重新 prepare"}
    for question in questions:
        affected=checklist.downstream_items(lines,question.get('items',[]))
        for ident in affected:
            blocks[ident]={'kind':'user_decision','reason':question['why'],
                           'evidence':str(base / quality.FILE)+'#'+question['id'],
                           'resume_when':'收齐此项用户答复后执行 relay.py clarify'}
    waiting=[]
    ready=[]
    triage_map = intake.unresolved_triage(root, plan, {item['id'] for item in open_items})
    triage = set(triage_map)
    for ident in triage:
        blocks[ident]={'kind':'triage','reason':'待分流输入先核语境与已有原件；确认后可在同一输入事件用 --plan-for 转为可执行业务待办。',
                       'evidence':'TASK_FLOW.json#intake-'+ident,'resume_when':'确认范围后用 task_guard.py --plan-for '+ident+' 细化'}
    for item in open_items:
        block=blocks.get(item["id"],{})
        if item["id"] in triage:
            continue
        if (block.get("kind") in ("user_decision","user_presence","permission","external_input")
                and all(isinstance(block.get(k),str) and block[k].strip() for k in ("reason","evidence","resume_when"))):
            waiting.append(item["id"])
        else:
            ready.append(item)
    audit_progress=None
    if plan.get("audit"):
        from audit_gate import scope_of, verdict
        audit=verdict(root)
        audit_progress=state.sha(state.canonical([audit["stage"],audit["missing"],audit["open_findings"]]))
        if audit["stage"]!="READY":
            ident=audit["next_id"]
            if ident not in waiting:
                return {"task_id":plan["task_id"],"decision":"CONTINUE","open":len(open_items),"waiting":waiting,
                        "ready":[ident],"next_id":ident,"next":audit["next"],"reason":audit["next"],
                        "audit_progress":audit_progress,"stage":audit["stage"]}
            if audit["stage"] in ("READ","FIX"):
                spec,_=scope_of(root)
                ready=[i for i in ready if i["id"]!=spec["package_id"]]
    if plan.get("checklists"):
        rc,detail=checklist.inspect(root,plan,lines,all_active=True,before_work=True)
        if rc:
            return {"task_id":plan["task_id"],"decision":"CONTINUE","ready":["CHECKLIST"],"next_id":"CHECKLIST",
                    "reason":"先修复清单或补实测证据。"+str(detail.get("failures") or detail.get("error"))}
    completed={r["id"] for r in lines if r["done"]}
    can_start=[]
    for candidate in ready:
        if checklist.dependencies(candidate) <= completed:
            can_start.append(candidate)
    if ready and not can_start and not waiting:
        raise ValueError("待办依赖缺失或循环，请对照原始要求")
    ready=can_start
    triage_ids=sorted(triage)
    result={"task_id":plan["task_id"],"open":len(open_items),"waiting":waiting,"ready":[i["id"] for i in ready]}
    if triage_ids:
        result["triage"]=triage_ids
    if len(ready) >= 2:
        gate = dispatch_gate(root, plan, [i["id"] for i in ready])
        if gate and gate.get("required"):
            action = gate.get("action") or "DISPATCH-DECIDE"
            if action == "DISPATCH-PLAN":
                return {**result, "decision":"CONTINUE", "ready":["DISPATCH-PLAN"],
                        "next_id":"DISPATCH-PLAN",
                        "next":"执行 dispatch_guard.py --plan 登记分支并派遣子 Agent",
                        "reason":"已判定为并发（PARALLEL_GO）但尚未登记派遣波次；先 --plan，不能直接执行为已回收。",
                        "dispatch_required":True}
            return {**result, "decision":"CONTINUE", "ready":["DISPATCH-DECIDE"],
                    "next_id":"DISPATCH-DECIDE",
                    "next":("已撤回仅关闭调度，不代表业务判定完成：按当前事实重新执行 dispatch_guard.py --decide 与 --plan"
                            if gate.get("withdrawn") else
                            "先执行 dispatch_guard.py --decide 登记验收项/依赖/写集、宿主能力、授权、槽位与模型凭据"),
                    "reason":gate.get("reason") or
                            f"复杂任务有 {len(ready)} 个可执行业务验收项，业务写入前必须先完成前置并发判定；至少两个独立互斥子项且宿主/授权/槽位可用时自动并发，不得直接执行首项。",
                    "dispatch_required":True}
    if ready:
        item=ready[0]
        next_step=plan.get("next",{}).get(item["id"],item["text"])
        extra=" 待分流项先核语境或集中澄清，不当作已授权执行。" if triage_ids else ""
        return {**result,"decision":"CONTINUE","next_id":item["id"],"next":next_step,
                "reason":f"仍有已授权可执行项 {item['id']}。现在执行 {next_step} 并保存业务证据。"+extra}
    waves=pending_reviews(root)
    if waves:
        reviewable=[w for w in waves if w["state"]=="AWAIT_PARENT_REVIEW"]
        wave=(reviewable or waves)[0]
        action=("请父级逐支核对原件、证据和判据。" if reviewable else "请核对分支状态，收取实际结果或按真实事件回收挂起分支。")
        return {**result,"decision":"CONTINUE","next_id":"DISPATCH","ready":["DISPATCH"],"open_waves":waves,
                "reason":f"派遣 {wave['wave_id']} 尚未完成父级复核。"+action}
    if waiting or triage_ids:
        deps = {i: blocks[i] for i in [*waiting, *triage_ids]}
        payload = {**result,"decision":"WAIT","reason":"剩余项逐项有外部依赖或待分流","dependencies":deps}
        if triage_ids:
            payload["next"] = "triage"
            payload["reason"] = ("待分流输入先核语境、已有原件与可纠正的成品判据；确认后用 --plan-for 在同一输入事件转为可执行业务待办。"
                                 "已授权且可独立执行的事项照常继续；确认前不执行业务写入。"
                                 + ("另有外部依赖项：" + "、".join(waiting) + "。" if waiting else ""))
        return payload
    if questions:
        return {**result,"decision":"WAIT","questions":questions,
                "reason":"已处理可独立进行的事项。集中答复后沿用原任务。"}
    # GATE-01 consistency: PENDING all checked is NOT sufficient when structured finding ledger still has open items
    # or (for strict_gates contracts) PENDING issue set differs from frozen plan.items set.
    if brief and isinstance(brief.get('plan'), dict):
        open_q = []
        try:
            open_q = finding_gate.ledger_open_ids(root, brief)
        except ValueError as exc:
            return {**result, "decision": "CONTINUE", "open": len(open_items), "open_finding_ids": ["LEDGER-UNVERIFIABLE"],
                    "next_id": "QUALITY-FINDINGS", "ready": ["QUALITY-FINDINGS"],
                    "reason": f"finding_ledger 台账完整性未通过核验，禁止转入验收：{exc}"}
        strict_plan = bool(brief['plan'].get('strict_gates'))
        plan_ids = set((brief['plan'].get('items') or {}).keys())
        line_ids = {r['id'] for r in lines}
        if open_q or (strict_plan and line_ids != plan_ids):
            miss_p = sorted(plan_ids - line_ids) if strict_plan else []
            extra_p = sorted(line_ids - plan_ids) if strict_plan else []
            msg_parts = []
            if open_q:
                msg_parts.append("结构化发现账本存在未关闭阻断 ID：" + "、".join(open_q))
            if miss_p:
                msg_parts.append("PENDING 缺少冻结判据 ID：" + "、".join(miss_p))
            if extra_p:
                msg_parts.append("PENDING 多出未登记冻结判据 ID：" + "、".join(extra_p))
            return {**result, "decision": "CONTINUE", "open": len(open_items) or len(open_q),
                    "open_finding_ids": sorted(set(open_q) | set(miss_p)),
                    "next_id": "QUALITY-FINDINGS", "ready": ["QUALITY-FINDINGS"],
                    "reason": "待返工/未验收（GATE-01 待办与发现闭环未齐）：" + "；".join(msg_parts)}
    return {**result,"decision":"VERIFY","reason":"待办已核齐，转本次成品验收。完成状态由接收端给出。"}


def superseded(root,plan,sid,generation):
    if plan.get("driver_session")!=sid:
        return True
    if not generation or generation==plan.get("driver_generation"):
        return False
    key=state.sha(state.canonical([plan["task_id"],sid,generation]))
    return (root/".protocol-state"/"intake"/(key+".json")).is_file()


WRITE_TOOLS=("Write","Edit","MultiEdit","NotebookEdit","NotebookWrite","Task","Agent",
             "write_to_file","replace_in_file","task")


def project_pin(root,host):
    return state.sha(state.canonical([os.path.normcase(str(root.resolve())),host,Path(__file__).resolve().as_posix()]))


def session_file(root,host,session):
    key=state.sha(state.canonical([host,session]))
    return root/".protocol-state"/"hook-bindings"/(key+".json")


def pre_tool(root,plan,event):
    if event.get("tool_name") not in WRITE_TOOLS:
        return {"continue":True}
    inputs=event.get("tool_input") or {}
    dest=inputs.get("file_path") or inputs.get("path")
    if dest and (root/str(dest)).resolve() in (root/"PENDING.md",root/"TASK_FLOW.json"):
        return {"continue":True}
    lines=parse_items((root/"PENDING.md").read_text("utf-8-sig"))
    open_ids={r["id"] for r in lines if not r["done"]}
    triage=set(intake.unresolved_triage(root,plan,open_ids))
    if triage and open_ids<=triage:
        hint=("待分流输入 "+"、".join(sorted(triage))+
              " 先核语境与已有原件；确认后在同一输入事件用 task_guard.py --plan-for 转为可执行待办，再写入业务文件。")
        return {"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":hint}}
    _open, _triage, _waiting, ready_items = actionable_open(root, plan, lines)
    action_ids = [row["id"] for row in ready_items]
    if len(action_ids) >= 2:
        gate=dispatch_gate(root,plan,action_ids)
        if gate and gate.get("required"):
            action = gate.get("action") or "DISPATCH-DECIDE"
            if action == "DISPATCH-PLAN":
                hint="已判定并发（PARALLEL_GO）但尚未登记派遣波次：先进入 DISPATCH-PLAN，执行 dispatch_guard.py --plan 登记分支并派出子 Agent，再写入业务文件。"
            else:
                hint=("复杂任务当前有 "+str(len(action_ids))+" 个可执行业务验收项，但"+gate.get("reason","未登记前置并发判定")+
                      "。业务写入前先进入 DISPATCH-DECIDE：执行 dispatch_guard.py --decide 登记验收项/依赖/写集、宿主子 Agent 工具、授权、空闲槽位和模型凭据；"
                      "至少两个独立互斥子项且宿主/授权/槽位可用时自动并发，按事实串行须记录合法理由与证据。")
            return {"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":hint}}
    if not plan.get("checklists"):
        return {"continue":True}
    code,info=checklist.check(root,all_active=True,before_work=True)
    if code:
        return {"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny",
                "permissionDecisionReason":"请先修复原始清单或已勾选项的证据。"+str(info.get('failures') or info.get('error'))}}
    return {"continue":True}


def relay_base(root, session, task):
    from relay import location
    from workbench import ANCHOR
    marker = root / ANCHOR
    if not marker.is_file():
        return None
    data = state.read_json(marker)
    base = Path(data['base']).resolve()
    if data['session'] != session or base.name != task or base.parent.name != 'handoffs':
        return None
    return base if base.is_dir() and base == location(base.parents[3],base.parents[1].name,task) else None


def collaboration_step(base, session, item):
    from relay import check_snapshot, current
    brief=quality.load(base)
    route, message='USER-SUBMISSION','业务门禁已齐。用 relay.py publish --review 提交本次修订。'
    if brief:
        head=current(base)
        if quality.unanswered(brief):
            return {**item,'decision':'WAIT','reason':'集中收齐必要答案后继续，不重复派发。'}
        plan=brief['plan']
        actor=head['owner'] if head else brief['coordinator']
        if (head and head['session']!=session) or (not head and brief['session']!=session):
            return {**item,'decision':'WAIT','reason':'已由同一任务的当前持有会话接续。'}
        duty='reviewer' if head and actor==plan['reviewer'] else 'producer'
        assessment=quality.assignment_view(brief,quality.fit(brief),base,head)
        mismatch=next((row for row in assessment['roles'] if row['role']==duty and row['status']=='MISMATCH'),None)
        if mismatch:
            route, message='ROLE-FIT','核验实际分工并用 relay.py assign 更新配置。'+'、'.join(mismatch['issues'])+'。'+assessment['action']
        elif not head and actor!=plan['producer']:
            route, message='PRODUCTION-HANDOFF','用 relay.py publish --to 将全量目标和澄清结论交已授权生产端。'
        elif duty=='producer':
            reviewer=next(row for row in assessment['roles'] if row['role']=='reviewer')
            if reviewer['status']=='MISMATCH':
                route, message='ROLE-FIT','送审前调整审核配置。'+'、'.join(reviewer['issues'])+'。'+assessment['action']
            else:
                route, message='SELF-CHECK','用 relay.py self-check 逐项核对当前成品，通过后用 publish --to 交独立审核端。'
        else:
            spec=check_snapshot(base / head['snapshot'],head)
            summary=quality.view(brief,spec.get('quality'),head['ticket'],head['state'])
            if summary['phase']=='diagnose':
                route, message='DIAGNOSE','同一缺陷的成品与业务证据未变化，审核已退回且未增加人工接棒；请在当前生产端定位根因并取得可验证变化后再送审。'
            elif summary['phase']=='converging':
                route, message='CONVERGENCE','同一批阻断已达三轮上限，进入收敛状态：在原工作副本继续修复并自审，再以独立结案核验路径提交（普通 publish --to 被拒）。'
            elif summary['phase']=='closure_reviewing':
                route, message='INDEPENDENT-REVIEW','收敛结案核验：从原件独立复算当前候选的全量冻结判据，用 relay.py review 记录结案回执。'
            elif summary['phase']!='verified':
                route, message='INDEPENDENT-REVIEW','从原件独立核全量判据，一次执行 relay.py review。阻断项由工具汇总退回。'
    return {**item,'decision':'CONTINUE','next_id':route,'ready':[route],'reason':message}


def verification_step(root, session, item):
    plan = state.read_json(root/'TASK_FLOW.json')
    contract = root/'CONTRACT.json'
    if contract.is_file():
        from check_pending import release_check
        code, detail = release_check(root,contract,root/'VERIFY.json')
        if code:
            reason = detail.get('reason') or detail.get('error') or detail.get('failures') or detail
            return {**item,'decision':'CONTINUE','next_id':'VERIFY','ready':['VERIFY'],
                    'reason':f'完成本次业务合同验收。先核对 {reason}。'}
    else:
        for closed in plan.get('closed_audits',[]):
            receipt = state.runtime_file(root,'.protocol-state/audit/closed/'+closed['scope_sha']+'.json')
            artifact = state.runtime_file(root,closed['output'])
            if (not receipt.is_file() or not artifact.is_file() or state.read_json(receipt).get('result') != closed
                    or state.file_sha(artifact) != closed['package_sha256']):
                ident = closed['package_id']
                return {**item,'decision':'CONTINUE','next_id':ident,'ready':[ident],
                        'reason':'审核关闭回执或最终包与已验版本不符，核对原件，必要时登记新修订。'}
        resolved = intake.verified_resolutions(root,plan)
        for row in parse_items((root/'PENDING.md').read_text('utf-8-sig')):
            if row['id'] in resolved:
                continue
            try:
                digest = checklist.evidence(root,checklist.row_evidence(row))
                saved = checklist.field(row,'证据摘要')
                if saved and digest != saved:
                    raise ValueError('关闭后证据已变化')
            except (OSError,ValueError) as exc:
                ident = row['id']
                return {**item,'decision':'CONTINUE','next_id':ident,'ready':[ident],
                        'reason':f'复验 {ident} 并登记本次可复核证据。{exc}。'}
    base=relay_base(root,session,plan['task_id'])
    if base and (not plan.get('independent_review') or quality.load(base)):
        return collaboration_step(base,session,item)
    if plan.get('independent_review'):
        return {**item,'decision':'CONTINUE','next_id':'QUALITY-PLAN','ready':['QUALITY-PLAN'],
                'reason':'本任务要求独立审核交付，先用 relay.py prepare 登记原待办、分工和成品。'}
    return item


def hook(root,event,max_retries,host="cli",pin=None):
    if not isinstance(event,dict):
        return {"continue":True}
    name=event.get("hook_event_name")
    if name=="Stop":
        pre=stop_handoff_precheck(root,event)
        if pre is not None:
            return pre
    if name not in ("Stop","UserPromptSubmit","PreToolUse") or not (root/"TASK_FLOW.json").is_file():
        return {"continue":True}
    plan=state.read_json(root/"TASK_FLOW.json")
    sid=event.get("session_id")
    if not isinstance(sid,str) or not sid.strip():
        return {"continue":True}
    if pin is not None and pin!=project_pin(root,host):
        return {"continue":True}
    supplied=event.get("cwd")
    if supplied:
        if not isinstance(supplied,str) or not Path(supplied).is_absolute() or Path(supplied).resolve()!=root.resolve():
            return {"continue":True}
    else:
        # Some CLI Stop payloads omit cwd. Require an earlier exact-root submission
        # with this project's generated wrapper and this same host session.
        bound=session_file(root,host,sid)
        if (name!="Stop" or not pin or not bound.is_file() or
                state.read_json(bound)!={"pin":pin,"task_id":plan["task_id"],"session":sid}):
            return {"continue":True}
    if name=="UserPromptSubmit" and not plan.get("session_id") and plan.get("bind_next") and supplied:
        with state.short_lock(root/".protocol-state"):
            plan=state.read_json(root/"TASK_FLOW.json")
            if not plan.get("session_id"):
                plan["session_id"]=sid
                plan.pop("bind_next",None)
                state.atomic_file(root/"TASK_FLOW.json",state.canonical(plan))
    daily=plan.get("intake_scope")=="project"
    if daily and name=="Stop" and superseded(root,plan,sid,event.get("generation_id")):
        return {"continue":True}
    if not daily and plan.get("session_id")!=sid:
        return {"continue":True}
    from workbench import signal
    signal(root,sid,plan['task_id'],host,name,event.get('generation_id') or event.get('message_id'))
    if name=="PreToolUse":
        return pre_tool(root,plan,event)
    from relay import feedback_intent, outgoing_status
    relay_state=outgoing_status(root,sid,plan['task_id'])
    if name=="UserPromptSubmit":
        message=event.get('prompt')
        vote=feedback_intent(message) if isinstance(message,str) else None
        if vote and relay_state and relay_state['state']=='AWAIT_USER_REVIEW':
            event_id=event.get('generation_id') or event.get('message_id') or 'hook-'+uuid.uuid4().hex
            draft={'decision':vote,'event_id':str(event_id),'message':message,'review_ticket':relay_state['ticket']}
            name_hash=state.sha(state.canonical([sid,event_id]))
            path=root/'.protocol-state'/'relay-user-events'/(name_hash+'.json')
            if path.is_file() and state.read_json(path) != draft:
                raise ValueError('同一宿主验收事件收到不同决定')
            state.atomic_file(path,state.canonical(draft))
            if pin:
                state.atomic_file(session_file(root,host,sid),state.canonical({'pin':pin,'task_id':plan['task_id'],'session':sid}))
            return {"continue":True,"hookSpecificOutput":{"hookEventName":name,"additionalContext":
                    f"这是当前送审修订的用户验收决定。用 relay.py feedback --ticket {relay_state['ticket']} "
                    f"--record \"{path}\" 登记。退回时可核实受影响待办和接收端再提交。"}}
        recorded=intake.submit(root,event.get("prompt"),sid,event.get("generation_id") or event.get("message_id"))
        if pin:
            binding={"pin":pin,"task_id":plan["task_id"],"session":sid}
            state.atomic_file(session_file(root,host,sid),state.canonical(binding))
        if recorded.get("kind") == "triage" and recorded.get("item_id"):
            note = (f"本轮输入已登记待分流 {recorded['item_id']}：先核语境与已有原件，给出可纠正的成品理解；"
                    "需要用户决定时集中澄清，确认前不把原话当作已授权执行命令，也不执行业务写入。已授权且可独立执行的事项照常继续。")
        elif recorded["item_id"]:
            note=(f"本轮输入已登记 {recorded['item_id']}。提取目标、验收条件及与原任务的关系，继续已授权工作。")
        else:
            note=(f"本轮输入已按 {recorded['kind']} 记录。")
        if recorded.get("checklist"):
            note+=f" 已先登记 {len(recorded['checklist'])} 项，按原件核对目标与验收判据，必要时用 --plan-for {recorded['item_id']} 细化。"
        return {"continue":True,"hookSpecificOutput":{"hookEventName":name,"additionalContext":note}}
    if event.get("stop_reason") in ("user_cancel","user_pause","cancelled","aborted"):
        return {"continue":True}
    if plan.get("event_evidence") and plan.get("stop_event") in ("user_pause","user_cancel","host_terminated"):
        return {"continue":True}
    if relay_state:
        drafts=root/'.protocol-state'/'relay-user-events'
        pending=next((p for p in drafts.glob('*.json')
                      if state.read_json(p).get('review_ticket')==relay_state['ticket']),None)
        if relay_state['state']=='OFFERED' and (relay_state.get('delivery') or {}).get('mode')!='receiver_ready':
            handoff=handoff_state(root,relay_state,event)
            if handoff is not None:
                return handoff
        if relay_state['state']!='AWAIT_USER_REVIEW' or pending is None:
            return {"continue":True}
        item={"decision":"CONTINUE","next_id":"USER-REVIEW","ready":["USER-REVIEW"],
              "reason":f"先登记当前用户验收决定，执行 relay.py feedback --ticket {relay_state['ticket']} --record {pending}。"}
    else:
        item=decision(root)
        base=relay_base(root,sid,plan['task_id'])
        brief=quality.load(base) if base else None
        if brief and not quality.unanswered(brief) and item['decision'] in ('CONTINUE','VERIFY'):
            from relay import current, check_snapshot
            head=current(base)
            if not head and brief['coordinator']!=brief['plan']['producer']:
                item=collaboration_step(base,sid,item)
            elif head and head['state']=='ACTIVE' and head['session']==sid and head['owner']==brief['plan']['reviewer']:
                spec=check_snapshot(base/head['snapshot'],head)
                if quality.amended_candidate(brief,spec):
                    item={**item,'decision':'CONTINUE','next_id':'REVISED-SCOPE','ready':['REVISED-SCOPE'],
                          'reason':'已有明确的新范围。用 relay.py publish --to 交原生产端补齐新判据，保留原任务和工件。'}
    where=root/".protocol-state"
    filename=where/("stop-"+state.sha(sid.encode())[:20]+".json")
    if item["decision"]=="VERIFY":
        item=verification_step(root,sid,item)
    if item["decision"]!="CONTINUE":
        with state.short_lock(where):
            state.atomic_file(filename,state.canonical(item))
        return {"continue":True}
    checkpoint=plan.get("progress",{}).get(item["next_id"],{})
    progress=None
    if not item.get("audit_progress") and isinstance(checkpoint,dict) and checkpoint.get("file"):
        evidence=state.runtime_file(root,checkpoint["file"])
        if evidence.is_file():
            progress=state.file_sha(evidence)
    signature=state.sha(state.canonical([plan["task_id"],item["ready"],item.get("audit_progress"),progress]))
    with state.short_lock(where):
        newest=state.read_json(root/"TASK_FLOW.json")
        if daily and superseded(root,newest,sid,event.get("generation_id")):
            return {"continue":True}
        if newest.get("stop_event") in ("user_pause","user_cancel","host_terminated"):
            return {"continue":True}
        old=state.read_json(filename) if filename.is_file() else {}
        attempts=old.get("attempts",0)+1 if old.get("signature")==signature else 1
        diagnose=attempts>max_retries
        trace={**item,"at":state.stamp(),"session_hash":state.sha(sid.encode()),
               "generation_hash":state.sha(str(event.get("generation_id","")).encode()),"attempts":attempts,"signature":signature,
               "outcome":"CONTINUE_DIAGNOSIS" if diagnose else "REQUEST_CONTINUATION"}
        state.atomic_file(filename,state.canonical(trace))
        log=where/"stop-events"/(state.sha(state.canonical([sid,trace["at"]]))+".json")
        state.atomic_file(log,state.canonical(trace))
    if diagnose:
        return {"continue":False,"reason":f"连续 {attempts} 次停止请求未见覆盖或业务证据增加。先核对本次工具输出、权限和游标；可读时直接读取下一未覆盖段或执行下一验证。{item['reason']} 有真实外部依赖时按事项登记依据与恢复条件。"}
    return {"continue":False,"reason":item["reason"]+" 不重复汇报已出包的批次。其他等待用户的项独立保留。"}


_HANDOFF_FIELDS = ('--archive-root', '--project', '--task', '--agent', '--session', '--workspace', '--ticket')


def handoff_block_required_fields(block):
    """Fields the copyable handoff prompt must contain for the current ticket."""
    return [f for f in _HANDOFF_FIELDS if f in block]


_FENCED_BLOCK_RE = None


def _norm_handoff_block(value):
    """Canonical comparison form: normalise CRLF/CR, drop blank edges and trailing spaces."""
    value = value.replace('\r\n', '\n').replace('\r', '\n').strip()
    return '\n'.join(line.rstrip() for line in value.split('\n'))


def _fenced_bodies(text):
    global _FENCED_BLOCK_RE
    import re as _re
    if _FENCED_BLOCK_RE is None:
        # Fence opener must start at its own line (up to 3 leading spaces), closing fence on its own
        # line with matching backtick count. Inline pseudo-fences like `正文 ```text` never match.
        _FENCED_BLOCK_RE = _re.compile(r'^[ \t]{0,3}(`{3,})[^\r\n`]*\r?\n([\s\S]*?)^[ \t]{0,3}\1[ \t]*(?:\r?\n|\Z)', _re.M)
    return [m.group(2) for m in _FENCED_BLOCK_RE.finditer(text)]


def handoff_text_complete(text, block, ticket):
    """R2-02: True ONLY when one fenced code block in the final reply equals the COMPLETE
    handoff block generated for THIS ticket (only line-ending / trailing-space normalisation).

    Plain unfenced prompt text, a bare claim shell command line, scattered flags, an older or
    wrong ticket, partial excerpts, or an unrelated code block never count as delivery.
    Used identically by Stop precheck, handoff_state and --check-handoff-reply."""
    if not isinstance(text, str) or not isinstance(block, str) or not block.strip():
        return False
    if not isinstance(ticket, str) or not ticket or ticket not in block:
        return False
    expected = _norm_handoff_block(block)
    if not expected or ticket not in expected:
        return False
    for body in _fenced_bodies(text):
        if _norm_handoff_block(body) == expected:
            return True
    return False


def _field_value(text, marker):
    """Extract the value that follows `--marker value` (next whitespace/quote-delimited token)."""
    import re as _re
    m = _re.search(_re.escape(marker) + r'\s+"?([^\s"]+)"?', text)
    return m[1] if m else None


def _assistant_text_from_obj(obj):
    """Extract assistant text blocks from one parsed transcript JSON object."""
    if not isinstance(obj, dict):
        return None
    content = None
    if obj.get('type') == 'assistant' and isinstance(obj.get('message'), dict):
        content = obj['message'].get('content')
    elif obj.get('role') == 'assistant':
        content = obj.get('content')
    if isinstance(content, str):
        return content if content.strip() else None
    if isinstance(content, list):
        parts = [blk['text'] for blk in content
                 if isinstance(blk, dict) and blk.get('type') in ('text', 'output_text')
                 and isinstance(blk.get('text'), str)]
        text = '\n'.join(parts)
        return text if text.strip() else None
    payload = obj.get('payload')
    if isinstance(payload, dict) and payload is not obj:
        return _assistant_text_from_obj(payload)
    return None


def _row_session_id(obj):
    if not isinstance(obj, dict):
        return None
    for key in ('sessionId', 'session_id'):
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _user_content_text(obj):
    content = obj.get('content')
    if content is None and isinstance(obj.get('message'), dict):
        content = obj['message'].get('content')
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return ' '.join(blk.get('text', '') for blk in content
                        if isinstance(blk, dict) and isinstance(blk.get('text'), str)).strip()
    return ''


def _is_user_boundary_row(obj):
    """A real user turn boundary (not hook-injected meta / Stop feedback reminders)."""
    if not isinstance(obj, dict):
        return False
    nested = obj.get('message') if isinstance(obj.get('message'), dict) else {}
    is_user = (obj.get('role') == 'user' or obj.get('type') == 'user'
               or nested.get('role') == 'user')
    if not is_user:
        payload = obj.get('payload')
        if isinstance(payload, dict):
            return _is_user_boundary_row(payload)
        return False
    pdata = obj.get('providerData') if isinstance(obj.get('providerData'), dict) else {}
    if obj.get('isMeta') is True or nested.get('isMeta') is True or pdata.get('isMeta') is True:
        return False
    if _user_content_text(obj).startswith('Stop hook feedback:'):
        return False
    return True


def _row_message_id(obj):
    if not isinstance(obj, dict):
        return None
    for key in ('id',):
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    nested = obj.get('message') if isinstance(obj.get('message'), dict) else {}
    value = nested.get('id')
    return value.strip() if isinstance(value, str) and value.strip() else None


def _is_tool_boundary_row(obj):
    if not isinstance(obj, dict):
        return False
    nested = obj.get('message') if isinstance(obj.get('message'), dict) else {}
    r_role = obj.get('role') or nested.get('role')
    t_type = str(obj.get('type') or nested.get('type') or '')
    if r_role in ('tool', 'function') or t_type in ('function_call', 'function_call_result',
                                                     'function_call_output', 'tool_result', 'tool_use'):
        return True
    content = obj.get('content') if obj.get('content') is not None else nested.get('content')
    if isinstance(content, list) and content and all(
            isinstance(blk, dict) and blk.get('type') in ('tool_use', 'tool_result', 'tool_call')
            for blk in content):
        return True
    payload = obj.get('payload')
    if isinstance(payload, dict) and payload is not obj:
        return _is_tool_boundary_row(payload)
    return False


def _is_tool_result_row(obj):
    """True when a tool has ALREADY returned its result (so a subsequent assistant reply is due),
    as opposed to a bare tool/function_call invocation with no result yet."""
    if not isinstance(obj, dict):
        return False
    nested = obj.get('message') if isinstance(obj.get('message'), dict) else {}
    r_role = obj.get('role') or nested.get('role')
    t_type = str(obj.get('type') or nested.get('type') or '')
    if r_role in ('tool', 'function') or t_type in ('function_call_result', 'function_call_output', 'tool_result'):
        return True
    content = obj.get('content') if obj.get('content') is not None else nested.get('content')
    if isinstance(content, list) and any(isinstance(blk, dict) and blk.get('type') == 'tool_result' for blk in content):
        return True
    payload = obj.get('payload')
    if isinstance(payload, dict) and payload is not obj:
        return _is_tool_result_row(payload)
    return False


def _line_fence_marker_count(text):
    import re as _re
    return len(_re.findall(r'^[ \t]{0,3}`{3,}', str(text or ''), _re.M))


def extract_assistant_text(event):
    """Extract THIS turn's FINAL assistant message text for a Stop event (R2-03).

    1. Prefer host-supplied last_assistant_message / assistant_message.
    2. Otherwise read JSONL transcript rows: only rows AFTER the last real user boundary belong
       to the current turn. Anchor on the last assistant message carrying visible text, but ONLY
       if no tool/function boundary sits after it (preview followed by a tool result with no final
       reply yet -> return None, never count the preview). When walking backwards to merge chunk
       blocks of that final message, stop at any tool/user boundary OR any different message id
       (adjacent preview from a different assistant message id must not be merged in).
    """
    if not isinstance(event, dict):
        return None
    for key in ('last_assistant_message', 'assistant_message'):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return value
    tp = event.get('transcript_path')
    if not isinstance(tp, str) or not tp.strip():
        return None
    path = Path(tp).expanduser()
    try:
        if not path.is_file():
            return None
        raw = path.read_text(encoding='utf-8-sig', errors='replace')
    except OSError:
        return None
    lines = raw.splitlines()[-5000:]
    objs = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            objs.append(obj)
    sid = event.get('session_id')
    if isinstance(sid, str) and sid.strip() and objs:
        objs = [o for o in objs if _row_session_id(o) in (None, sid)]
    if objs:
        last_user_idx = -1
        for idx, obj in enumerate(objs):
            if _is_user_boundary_row(obj):
                last_user_idx = idx
        scope = objs[last_user_idx + 1:] if last_user_idx >= 0 else objs
        last_a_idx = -1
        for idx in range(len(scope) - 1, -1, -1):
            if _assistant_text_from_obj(scope[idx]):
                last_a_idx = idx
                break
        collected = []
        if last_a_idx >= 0:
            # If a tool RESULT (or another user boundary) follows the last visible assistant text,
            # the final assistant reply has not been written yet -> unobserved, not delivered.
            # A bare function_call without its result yet does not prove a later final answer landed.
            for tail in scope[last_a_idx + 1:]:
                if _is_user_boundary_row(tail) or _is_tool_result_row(tail):
                    return None
            anchor_mid = _row_message_id(scope[last_a_idx])
            combined_text = ''
            for j in range(last_a_idx, -1, -1):
                oj = scope[j]
                if _is_user_boundary_row(oj) or _is_tool_boundary_row(oj):
                    break
                tj = _assistant_text_from_obj(oj)
                if not tj:
                    # Bookkeeping rows (reasoning / context-usage / snapshots) carry no reply text.
                    continue
                oj_mid = _row_message_id(oj)
                if collected and anchor_mid is not None and oj_mid is not None and oj_mid != anchor_mid:
                    # Different assistant message id: only continue merging while an open code fence
                    # from the streamed block is still unbalanced (odd fence-marker line count, i.e.
                    # this final message holds the closing fence of a block opened in the prior chunk).
                    # Once fences balance, never absorb an earlier message's self-contained fence.
                    if _line_fence_marker_count(combined_text) % 2 == 0:
                        break
                    # The preceding chunk itself must be an open/unclosed fragment (odd fence-marker
                    # count). A prior message that already closed its own fence block must NEVER be
                    # absorbed just because the final message has an unrelated unclosed code fence.
                    if _line_fence_marker_count(tj) % 2 == 0:
                        break
                collected.append(tj)
                combined_text = '\n'.join(reversed(collected))
        if collected:
            return '\n'.join(reversed(collected))
        # No readable final assistant reply in the current turn: never fall back to earlier drafts.
        if last_user_idx >= 0 or scope:
            return None
    # Plain-text transcript fallback (e.g. exported .txt or non-JSONL log).
    if not objs or path.suffix.lower() == '.txt':
        import re as _re
        matches = list(_re.finditer(r'(?:^|\n)\s*(?:role\s*[:=]\s*["\']?assistant|assistant\s*[:：])\s*', raw, _re.I))
        if matches:
            tail = raw[matches[-1].end():].strip()
            return tail[-4000:] if tail else None
        paragraphs = [p.strip() for p in raw.split('\n\n') if p.strip()]
        if paragraphs:
            return paragraphs[-1][-4000:]
    return None


def _handoff_base_from_dir(folder):
    """Resolve relay base_path from workbench.json or relay-outgoing.json in folder."""
    folder = Path(folder)
    anchor = folder / '.protocol-state' / 'workbench.json'
    if anchor.is_file():
        try:
            info = state.read_json(anchor)
            if info.get('base'):
                return Path(info['base'])
        except (OSError, ValueError, TypeError, KeyError):
            pass
    outgoing = folder / '.protocol-state' / 'relay-outgoing.json'
    if outgoing.is_file():
        try:
            link = state.read_json(outgoing)
            return Path(link['archive']) / 'projects' / link['project'] / 'handoffs' / link['task']
        except (OSError, ValueError, TypeError, KeyError):
            pass
    return None


_GENERIC_HANDOFF_RE = None
_GENERIC_HANDOFF_PATTERNS = None


def _generic_patterns():
    global _GENERIC_HANDOFF_RE, _GENERIC_HANDOFF_PATTERNS
    import re as _re
    if _GENERIC_HANDOFF_PATTERNS is None:
        _GENERIC_HANDOFF_RE = (
            r'(?:复制给|转交给|转发给|粘贴给|发给|交给|递给|传送给|转交至|发送至)\s*'
            r'(?:审核端|审核(?:智能体|代理)?|Codex|reviewer|review\s+agent|'
            r'下一个(?:模型|agent|端|代理|智能体)|下一端)'
        )
        _GENERIC_HANDOFF_PATTERNS = [
            _re.compile(_GENERIC_HANDOFF_RE, _re.I),
            _re.compile(
                r'(?:把|将)\s*(?!〔QUOTE〕)[^。；！？\n]{1,80}?'
                r'(?:复制|转交|转发|粘贴|发送|交付)\s*(?:给|到|至)?\s*'
                r'(?:审核端|Codex|reviewer|review\s+agent|审核员)', _re.I),
            _re.compile(
                r'\b(?:copy|forward|send|pass\s+on|hand\s+over|paste|deliver)\b'
                r'[^\n。；！？]{0,80}?\bto\s+'
                r'(?:the\s+)?(?:review\s+agent\s+)?'
                r'(?:Codex|reviewer|review\s+agent|next\s+(?:agent|model|reviewer))\b', _re.I),
        ]
    return _GENERIC_HANDOFF_PATTERNS


def _is_complete_generic_block(body):
    """A generic code block counts as a real handoff prompt ONLY with:
    >=300 chars, an affirmative criterion label, a concrete file/artifact filename anchor,
    and an executable verification action (not a mere layout filler mentioning '任务')."""
    import re as _re
    if len(body.strip()) < 300:
        return False
    label_ok = False
    for line in body.splitlines():
        m = _re.search(r'验收判据|判据\s*[:：]|验收标准|验收条件|acceptance\s+criteria', line, _re.I)
        if m and not _re.search(r'不包含|不含|没有|缺少', line[:m.start()]):
            label_ok = True
            break
    if not label_ok:
        return False
    if not _re.search(r'[\w\-./\\]+\.(?:txt|md|json|py|csv|log|zip|html|ya?ml)\b', body, _re.I):
        return False
    return bool(_re.search(r'复算|核对|验证|运行测试|退出码|一致|相加|比对|核验|verify|recompute', body, _re.I))


def generic_handoff_check(root, event):
    """Guard for plain chats asking the user to forward a handoff prompt without a real block.

    R2-01: CN split verb-object, CN->audience separated verbs, English & mixed phrasing;
    quotes (incl. multiline/nested/unclosed CJK) replaced by a placeholder token; clause-scoped
    negation (any object length, turn reset at 但) while 特别/分别/识别 are not negation.
    R2-04: at most 1 block per identical text and at most 3 blocks per session for generic
    handoff; state write failure falls back to tempdir state, then stop_hook_active guard.
    """
    text = extract_assistant_text(event)
    if not isinstance(text, str) or not text.strip():
        return None
    if 'relay.py' in text and all(f in text for f in _HANDOFF_FIELDS) and 'claim' in text:
        return None
    probe = _strip_quoted_spans(text)
    import re as _re
    if len(text) <= 120 or not _has_unnegated_handoff(probe, _GENERIC_HANDOFF_RE, _re):
        return None
    if any(_is_complete_generic_block(body) for body in _fenced_bodies(text)):
        return None

    session_part = str(event.get('session_id') or 'default-session')
    text_sha = state.sha(text.encode('utf-8'))
    msg = ("终答要求用户转交内容给另一个 agent/审核端，但未提供完整可一键复制的交接提示词代码块。"
           "请补齐：1) 共享锚点（票据或归档目录/项目/任务）；2) 冻结判据与准出标准；"
           "3) 已完成事项与证据文件路径；4) 放在 ``` 代码块中的完整提示词（不少于 300 字符，"
           "含任务目标、验收判据标签、证据文件名与验证动作），再结束本轮。")
    folder = _writable_state_dir('generic-handoff')
    if folder is None:
        if event.get('stop_hook_active'):
            return {"continue": True, "systemMessage":
                    "交接提示词提醒因状态目录不可写已提示过一次；请补齐完整交接代码块（本次防循环放行，不代表已交付）。"}
        return {"continue": False, "reason": msg, "stopReason": msg}

    path = folder / ('generic-handoff-session-' + state.sha(session_part.encode('utf-8'))[:20] + '.json')
    try:
        rec = state.read_json(path) if path.is_file() else {}
        if not isinstance(rec, dict):
            rec = {}
    except (OSError, ValueError):
        rec = {}
    shas = list(rec.get('blocked_text_shas') or [])[-32:]
    count = int(rec.get('session_blocks') or 0)
    if text_sha in shas or count >= 3:
        return {"continue": True, "systemMessage":
                f"交棒提示词问题此前已提示（本会话累计提示 {count} 次）；本次防重入放行且不计为已交付，"
                "请尽快在原处补齐带证据文件名与验收判据的完整交接代码块。"}
    new_rec = {'at': state.stamp(), 'session_id': session_part,
               'session_blocks': count + 1, 'blocked_text_shas': shas + [text_sha],
               'last_text_sha256': text_sha}
    saved = False
    try:
        state.atomic_file(path, state.canonical(new_rec))
        saved = True
    except OSError:
        saved = False
    if not saved and event.get('stop_hook_active'):
        return {"continue": True, "systemMessage":
                "交接提示词状态未能持久化；防循环放行本次重入，请补齐完整交接代码块（不代表已交付）。"}
    return {"continue": False, "reason": msg, "stopReason": msg}


def _generic_handoff_state_dir():
    import os as _os
    custom = _os.environ.get('ERP_HOOK_STATE_DIR')
    if isinstance(custom, str) and custom.strip():
        return Path(custom).resolve() / 'generic-handoff'
    return Path(tempfile.gettempdir()) / 'erp-hook-generic-state'


def _writable_state_dir(subdir_name='generic-handoff'):
    """Return a verified writable hook-state folder; fall back to tempfile.gettempdir()."""
    import os as _os
    custom = _os.environ.get('ERP_HOOK_STATE_DIR')
    if isinstance(custom, str) and custom.strip():
        try:
            primary = Path(custom).resolve() / subdir_name
        except OSError:
            primary = Path(tempfile.gettempdir()) / 'erp-hook-primary' / subdir_name
    else:
        primary = Path(tempfile.gettempdir()) / 'erp-hook-generic-state' / subdir_name
    fallback = (Path(tempfile.gettempdir()) / 'erp-hook-fallback-state'
                / state.sha(str(primary).encode('utf-8'))[:16] / subdir_name)
    for cand in (primary, fallback):
        try:
            cand.mkdir(parents=True, exist_ok=True)
            probe = cand / ('.probe-' + uuid.uuid4().hex)
            state.atomic_file(probe, b'ok')
            try:
                probe.unlink()
            except OSError:
                pass
            return cand
        except OSError:
            continue
    return None


def _strip_quoted_spans(text: str) -> str:
    """Replace fenced code, backtick spans, and quoted spans with a 〔QUOTE〕 placeholder token.

    Supports nested 「…『…』…」 and Chinese curly quotes, ASCII '...' / "..." across newlines,
    and unclosed CJK openers (“ 「 『) stripped to end of text. Keeping 〔QUOTE〕 preserves syntax
    so `把〔QUOTE〕后面的接力内容发给 Codex 前…` is recognised as referring to a quoted phrase."""
    import re as _re
    s = _re.sub(r'```[^\n`]*\n[\s\S]*?(?:```|$)', ' ', text)
    s = _re.sub(r'`[^`]*`', '〔QUOTE〕', s)
    pairs = {'“': '”', '「': '」', '『': '』', '‘': '’'}
    closers = set(pairs.values())
    out = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch in pairs:
            stack = [pairs[ch]]
            j = i + 1
            while j < n and stack:
                cj = s[j]
                if cj in pairs:
                    stack.append(pairs[cj])
                elif cj in closers and cj == stack[-1]:
                    stack.pop()
                j += 1
            out.append('〔QUOTE〕')
            i = j
            continue
        out.append(ch)
        i += 1
    s = ''.join(out)
    s = _re.sub(r'"[^"]*"', '〔QUOTE〕', s)
    s = _re.sub(r"(?<![A-Za-z0-9])'[^']*'(?![A-Za-z0-9])", '〔QUOTE〕', s)
    return s


def _has_unnegated_handoff(probe: str, pattern=None, _re=None) -> bool:
    import re as _re
    neg_re = _re.compile(
        r'(?:千万不要|千万别|不要|请勿|切勿|禁止|避免|无需|不用|不可|不得|不准|切忌|'
        r'(?<![特分识级辨性别个])别(?![的])|勿)'
    )
    for pat in _generic_patterns():
        for m in pat.finditer(probe):
            clause = _re.split(r'[，。；：！？,;!?:\n]', probe[:m.start()])[-1]
            clause = _re.split(r'但|然而|不过|而是|改为', clause)[-1]
            # `把〔QUOTE〕后面的接力内容…` refers to a quoted wording, not forwarding content.
            if _re.search(r'(?:把|将)\s*〔QUOTE〕', clause):
                continue
            if '〔QUOTE〕' in clause and _re.search(r'讨论|示例|规范|措辞|术语|模板|写法|引文|引用', clause):
                continue
            if neg_re.search(clause):
                continue
            return True
    return False


def stop_handoff_precheck(root, event):
    """Pre-TASK_FLOW Stop check driven by relay-outgoing.json (or generic handoff text).

    Only handles markers belonging to event['session_id'] (or recent marker when session_id
    is absent) so one session is never blocked by another session's handoff.
    """
    if not isinstance(event, dict) or event.get('hook_event_name') != 'Stop':
        return None
    if event.get('stop_reason') in ('user_cancel', 'user_pause', 'cancelled', 'aborted'):
        return None
    root = Path(root).resolve()
    seeds = [root]
    cwd = event.get('cwd')
    if isinstance(cwd, str) and cwd.strip() and Path(cwd).is_absolute():
        try:
            cpath = Path(cwd).resolve()
            if cpath not in seeds:
                seeds.append(cpath)
        except OSError:
            pass
    dirs = []
    for seed in seeds:
        if not seed.exists():
            continue
        for cand in [seed, *list(seed.parents)[:5]]:
            if cand not in dirs and cand.is_dir():
                dirs.append(cand)
    markers = []
    for d in dirs:
        m = d / '.protocol-state' / 'relay-outgoing.json'
        if m.is_file():
            try:
                key = m.resolve()
                if all(key != old[0] for old in markers):
                    markers.append((key, d, m.stat().st_mtime))
            except OSError:
                continue
    markers.sort(key=lambda row: row[2], reverse=True)
    sid = event.get('session_id')
    sid = sid if isinstance(sid, str) and sid.strip() else None
    matched = []
    for _, d, _mtime in markers:
        try:
            link = state.read_json(d / '.protocol-state' / 'relay-outgoing.json')
        except (OSError, ValueError):
            continue
        if not isinstance(link, dict):
            continue
        if sid is not None:
            if link.get('session') == sid:
                matched.append((d, link))
        elif link.get('session'):
            matched.append((d, link))
            break
    from relay import handoff_block
    for d, link in matched:
        try:
            base_path = Path(link['archive']) / 'projects' / link['project'] / 'handoffs' / link['task']
            link_ticket = link['ticket']
        except (KeyError, TypeError):
            continue
        if not (base_path / 'CURRENT.json').is_file():
            continue
        head_ticket = link_ticket
        revision = link.get('revision')
        block = handoff_block(base_path, link_ticket)
        if not block:
            try:
                head = state.read_json(base_path / 'CURRENT.json')
            except (OSError, ValueError):
                continue
            if (head.get('state') == 'OFFERED'
                    and (link.get('session') == sid or head.get('session') == sid or sid is None)):
                block = handoff_block(base_path)
                if block:
                    head_ticket = head['ticket']
                    revision = head.get('revision', revision)
        if not block:
            continue
        relay_state = {'ticket': head_ticket, 'revision': revision}
        result = handoff_state(d, relay_state, event, _base_path=base_path)
        if result is not None:
            return result
        # Delivered (or nothing left to hand off): let normal hook logic run.
        return None
    return generic_handoff_check(root, event)


def handoff_state(root, relay_state, event, _base_path=None):
    """Manual handoff Stop gate for a real OFFERED ticket (R2-02 / R2-03 / R2-04).

    Delivered <=> handoff_text_complete (one fenced code block equal to current handoff_block).
    Anti-loop (never marks delivered=True on release):
      - identical previously-blocked text for this ticket -> release immediately (any active flag);
      - stop_hook_active reentry capped at 3 distinct blocks per ticket, absolute cap 16;
      - unread transcript blocks once then releases with delivered=False, observed=False;
      - receipt write failure falls back to hook-state counter (tempdir fallback), never crashes.
    """
    from relay import handoff_block
    root = Path(root)
    ticket = relay_state['ticket']
    base_path = Path(_base_path) if _base_path is not None else _handoff_base_from_dir(root)
    if base_path is None:
        return None
    block = handoff_block(base_path, ticket)
    if not block:
        return None
    text = extract_assistant_text(event)
    delivered = handoff_text_complete(text, block, ticket) if isinstance(text, str) else False
    path = base_path / 'handoff-receipts' / (state.sha(ticket.encode()) + '.json')
    loop_dir = _writable_state_dir('handoff-loop')
    sid_key = str(event.get('session_id') or 'no-session')
    loop_path = (loop_dir / (state.sha(ticket.encode())[:20] + '-' + state.sha(sid_key.encode())[:12] + '.json')
                 if loop_dir is not None else None)

    def _load(p):
        if p is None:
            return {}
        try:
            row = state.read_json(p) if p.is_file() else {}
            return row if isinstance(row, dict) else {}
        except (OSError, ValueError):
            return {}

    before = _load(path)
    loop_before = _load(loop_path)
    prior_shas = []
    for src in (before, loop_before):
        for sha_val in (src.get('blocked_text_shas') or []):
            if isinstance(sha_val, str) and sha_val not in prior_shas:
                prior_shas.append(sha_val)
        last_sha = src.get('last_blocked_text_sha')
        if isinstance(last_sha, str) and last_sha not in prior_shas:
            prior_shas.append(last_sha)
    attempts = max(int(before.get('blocked_attempts') or 0), int(loop_before.get('blocked_attempts') or 0))
    unread = max(int(before.get('unread_stop_count') or 0), int(loop_before.get('unread_stop_count') or 0))
    record = {'ticket': ticket, 'revision': relay_state.get('revision'), 'at': state.stamp(),
              'observed': isinstance(text, str) and bool(text.strip()), 'delivered': delivered,
              'assistant_text_sha256': state.sha(text.encode('utf-8')) if isinstance(text, str) else None,
              'expected_sha256': state.sha(block.encode('utf-8')),
              'blocked_attempts': attempts}
    if before.get('first_delivered_at'):
        record['first_delivered_at'] = before['first_delivered_at']
    if unread:
        record['unread_stop_count'] = unread
    if prior_shas:
        record['blocked_text_shas'] = prior_shas[-32:]

    def _save(rec):
        data = state.canonical(rec)
        ok_any = False
        for target in (path, loop_path):
            if target is None:
                continue
            try:
                state.atomic_file(target, data)
                ok_any = True
            except OSError:
                pass
        return ok_any

    if delivered:
        if not before.get('delivered'):
            record['first_delivered_at'] = state.stamp()
        record['note'] = '终答已在代码块中原样附上当前票据完整接力提示词'
        _save(record)
        return None

    if not isinstance(text, str) or not text.strip():
        record['observed'] = False
        if event.get('stop_hook_active') is True:
            record['note'] = '宿主已标记 stop_hook_active 重入但当前轮正文仍不可读；有界放行且 delivered 保持 False（不依赖可写存储计数）'
            _save(record)
            return {"continue": True, "systemMessage":
                    f"宿主已处于重入轮（stop_hook_active=true），当前轮仍未读到可核验的终答正文；为防止死循环本次有界放行，"
                    f"本票据 {ticket} 的回执仍为 delivered=False（未记为已交付）。恢复动作：确认 transcript 写入后运行 relay.py prompt "
                    f"取得当前票据完整提示词，将其原样放入 ```text 围栏代码块后再结束本轮；回执目录恢复可写且附上完整围栏提示词后，"
                    f"门禁会自动复验并记录 delivered=true。"}
        if unread >= 1 or attempts >= 3:
            record['note'] = '宿主未提供可读终答文本；已提示后防死循环放行（未交付）'
            _save(record)
            return {"continue": True, "systemMessage":
                    f"仍未能读取本票据 {ticket} 的当前轮终答正文，已停止重复拦截（未记为已交付）。"
                    "请手动附上 relay.py prompt 的完整代码块。"}
        record['unread_stop_count'] = unread + 1
        record['blocked_attempts'] = attempts + 1
        record['note'] = '当前轮次无可读终答正文（不复用上一轮正文），已要求附上完整接力提示词代码块'
        _save(record)
        msg = (f'未能读取当前轮次的终答正文，无法核验当前票据 {ticket} 是否已在围栏代码块中附上完整接力提示词'
               '（上一轮的回复不能作为本轮交付证据）。请把下面这段原样放在 ```text 围栏代码块中附在终答里再结束：\n\n'
               '```text\n' + block.rstrip() + '\n```')
        return {"continue": False, "reason": msg, "stopReason": msg}

    text_sha = state.sha(text.encode('utf-8'))
    reentrant = bool(event.get('stop_hook_active'))
    release_msg = (f"当前终答仍未附本票据 {ticket} 的完整围栏接力提示词（防重入上限放行，本次未记为已交付）。"
                   "请直接运行 relay.py prompt 并将输出原样放入 ```text 围栏代码块后重新发送。")
    # Hosts sending explicit stop_hook_active (true/false) participate in same-text anti-loop;
    # legacy callers omitting the field are treated as independent single-shot Stop checks until
    # explicit reentry or the absolute cap (preserves multi-variant negative control suites).
    same_text_release = text_sha in prior_shas and (reentrant or 'stop_hook_active' in event)
    if same_text_release or (reentrant and attempts >= 3) or attempts >= 16:
        record['note'] = '同一未交付文本重复或达到重入上限；防死循环放行（delivered 保持 False）'
        _save(record)
        return {"continue": True, "systemMessage": release_msg}

    record['blocked_attempts'] = attempts + 1
    record['last_blocked_text_sha'] = text_sha
    record['blocked_text_shas'] = (prior_shas + [text_sha])[-32:]
    record['note'] = '终答未在围栏代码块中原样附上当前票据完整接力提示词，宿主已拦截'
    saved = _save(record)
    if not saved and reentrant:
        record['note'] = '回执与计数状态均不可写；stop_hook_active 重入防循环放行（未交付）'
        return {"continue": True, "systemMessage": release_msg}
    msg = (f"终答尚未在围栏代码块中原样附上绑定本次票据 {ticket} 的完整接力提示词（第 {attempts + 1} 次提示）。"
           "请把下面这段原样放在 ```text 围栏代码块中再结束本轮：\n\n```text\n" + block.rstrip() + '\n```')
    return {"continue": False, "reason": msg, "stopReason": msg}


def hook_failure(root,event,max_retries,error):
    if not isinstance(event,dict) or not isinstance(event.get("cwd"),str) or not event.get("cwd") or Path(event["cwd"]).resolve()!=root:
        return {"continue":True,"reason":"项目或会话无法绑定，终态未获核验"}
    name=event.get("hook_event_name")
    note="任务状态核对失败："+str(error)
    if name=="PreToolUse":
        return {"hookSpecificOutput":{"hookEventName":name,"permissionDecision":"deny","permissionDecisionReason":note}}
    if name=="UserPromptSubmit":
        return {"continue":True,"hookSpecificOutput":{"hookEventName":name,
                "additionalContext":note+"。在首次业务变更前核对项目状态并补记本轮用户指派。"}}
    if name!="Stop" or event.get("stop_reason") in ("user_cancel","user_pause","cancelled","aborted"):
        return {"continue":True}
    folder=root/".protocol-state"
    key=state.sha(str(event.get("session_id","")).encode())[:20]
    path=folder/("stop-error-"+key+".json")
    try:
        with state.short_lock(folder):
            previous=state.read_json(path) if path.exists() else {}
            count=previous.get("attempts",0)+1 if previous.get("reason")==note else 1
            state.atomic_file(path,state.canonical({"at":state.stamp(),"reason":note,"attempts":count,
                        "outcome":"REQUEST_DIAGNOSIS" if count<=max_retries else "ESCALATE_STATE_ERROR"}))
    except (OSError,ValueError):
        return {"continue":True,"reason":"无法写本地诊断记录，项目仍未验收。核对已授权的文件访问。"}
    return {"continue":count>max_retries,"reason":note+"。核对原始待办和任务文件后继续；未获完成验收。"}


def hook_config(root, host="cli"):
    root=root.resolve()
    cmd=[Path(sys.executable).resolve().as_posix(),"-B","-X","utf8",Path(__file__).resolve().as_posix(),
         "--root",root.as_posix(),"--hook","--hook-host",host,"--project-pin",project_pin(root,host)]
    # CLI command hooks on Windows are interpreted by Git Bash. IDE uses its own launcher.
    invoke=subprocess.list2cmdline(cmd) if host=="ide" and os.name=="nt" else shlex.join(cmd)
    hooks={name:[{"hooks":[{"type":"command","command":invoke}]}] for name in ("UserPromptSubmit","Stop","PreToolUse")}
    hooks["PreToolUse"][0]["matcher"]="^("+"|".join(WRITE_TOOLS)+")$"
    return {"hooks":hooks}


def configure_local_hooks(root,host="cli"):
    if not (root/"TASK_FLOW.json").is_file():
        raise ValueError("先初始化已授权的项目范围")
    settings=root/".codebuddy"/("settings.json" if host=="ide" else "settings.local.json")
    wanted=hook_config(root,host)["hooks"]
    legacy=[sys.executable,"-B","-X","utf8",str(Path(__file__).resolve()),"--root",str(root),"--hook"]
    old_command=subprocess.list2cmdline(legacy) if os.name=="nt" else shlex.join(legacy)
    with state.short_lock(root/".protocol-state"):
        data=state.read_json(settings) if settings.is_file() else {}
        hooks=data.setdefault("hooks",{})
        changed=False
        for name,subset in wanted.items():
            group=hooks.setdefault(name,[])
            if not isinstance(group,list):
                raise ValueError("已有项目 hooks 格式不符，请保留原配置并核对")
            commands=[v.get("command","") for g in group for v in g.get("hooks",[]) if isinstance(v,dict)]
            command=subset[0]["hooks"][0]["command"]
            if command in commands:
                continue
            if host=="cli" and old_command in commands and commands.count(old_command)==1:
                for item in group:
                    for prior in item.get("hooks",[]):
                        if prior.get("command")==old_command:
                            prior["command"]=command
                changed=True
                continue
            if any("task_guard.py" in s and "--hook" in s for s in commands):
                raise ValueError("已有不同版本或路径的任务钩子，请确认要替换的原入口")
            group.extend(subset)
            changed=True
        if changed:
            if settings.is_file():
                backup=root/".protocol-state"/("settings.local."+uuid.uuid4().hex+".bak")
                state.atomic_file(backup,settings.read_bytes())
                print("原项目配置备份",backup)
            state.atomic_file(settings,state.canonical(data)+b"\n")
    print("项目钩子配置",settings,"已写入" if changed else "已一致","；触发与续跑请在当前宿主实测")
    return 0


def self_test():
    with tempfile.TemporaryDirectory() as td:
        root=Path(td)
        pending=root/"PENDING.md"
        pending.write_text("- [ ] P0-02 等用户在场\n- [ ] P0-03 等用户在场\n- [ ] P0-04 等用户在场\n- [ ] P2-04 等用户看样本\n- [ ] AUDIT-01 剩余源码区间逐段核对\n",encoding="utf-8")
        ids=["P0-02","P0-03","P0-04","P2-04","AUDIT-01"]
        plan={"task_id":"synthetic-audit","mode":"full","required":ids,"session_id":"fixture",
              "blocked":{k:{"kind":"user_presence","reason":"需参与","evidence":"试验者冻结的范围","resume_when":"用户到场"} for k in ids[:-1]},
              "progress":{"AUDIT-01":{"file":"audit-progress.md"}}}
        state.atomic_file(root/"TASK_FLOW.json",state.canonical(plan))
        ev={"hook_event_name":"Stop","session_id":"fixture","cwd":str(root)}
        assert decision(root)["next_id"]=="AUDIT-01" and len(decision(root)["waiting"])==4
        assert hook(root,dict(ev,session_id="another"),2)["continue"]
        assert not hook(root,ev,2)["continue"] and not hook(root,ev,2)["continue"]
        assert not hook(root,ev,2)["continue"]
        diag=state.read_json(root/".protocol-state"/("stop-"+state.sha(b"fixture")[:20]+".json"))
        assert diag["outcome"]=="CONTINUE_DIAGNOSIS"
        (root/"audit-progress.md").write_text("read first interval",encoding="utf-8")
        assert not hook(root,ev,2)["continue"]
        pending.write_text(pending.read_text("utf-8").replace("[ ] AUD","[x] AUD"),encoding="utf-8")
        assert decision(root)["decision"]=="WAIT" and hook(root,ev,2)["continue"]
        plan["stop_event"]="user_pause"
        plan["event_evidence"]="fixture pause"
        state.atomic_file(root/"TASK_FLOW.json",state.canonical(plan))
        assert hook(root,ev,2)["continue"]
    print("[PASS] 四项等用户、一项可读仍继续；暂停、错会话、无进展及恢复分别处理")
    return 0


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root",default=".")
    cli.add_argument("--hook",action="store_true")
    cli.add_argument("--check-handoff-reply",type=Path,help="自检终答文本文件是否已包含当前 OFFERED 票据完整接力提示词")
    cli.add_argument("--hook-host",choices=("cli","ide"),default="cli",help="CLI 本地设置或 IDE 项目设置与停止反馈协议")
    cli.add_argument("--project-pin",help=argparse.SUPPRESS)
    cli.add_argument("--max-retries",type=int,default=2,help="同一无进展签名达到阈值后改为诊断并续跑；客观状态错误有限重试")
    cli.add_argument("--self-test",action="store_true")
    cli.add_argument("--init",metavar="TASK_ID",help="为当前已授权全量任务初始化，保留已有记录")
    cli.add_argument("--session-id")
    cli.add_argument("--require-independent-review",action="store_true",help="把当前任务锁定到生产自检、独立审核、用户终验")
    cli.add_argument("--submit",action="store_true",help="在无原生提交钩子时从 stdin 登记本轮用户授权任务摘要")
    cli.add_argument("--require-checklist",action="store_true",help="已知复杂指派，在提交同时登记清单")
    cli.add_argument("--deliverables",type=int,default=0,help="本次可独立验收的交付项数")
    cli.add_argument("--write-count",type=int,default=0,help="本次预计写入的业务文件或目录数")
    cli.add_argument("--plan-for",metavar="IN_ID",help="从 stdin 将未动工的指派细化为三项或以上的验收清单")
    cli.add_argument("--plan-file",type=Path,help="含 goal、criterion、depends_on 的 UTF-8 JSON 数组")
    cli.add_argument("--close-item",metavar="ID",help="校验业务证据并关闭指定事项")
    cli.add_argument("--evidence",help="项目相对文件或 file#L行号")
    cli.add_argument("--daily",action="store_true",help="持续接收此精确项目目录内主会话的新派单，不必每日重新登记")
    cli.add_argument("--event-id",help="宿主消息/生成 ID，重送幂等")
    cli.add_argument("--resolve",metavar="IN_ID",help="分流已登记的用户输入")
    cli.add_argument("--as",dest="disposition",choices=("context","revision","duplicate"))
    cli.add_argument("--target",help="修订或重送关联的原待办 ID")
    cli.add_argument("--note",default="",help="分流的可核理由")
    cli.add_argument("--inspect",action="store_true",help="只读列出现有待办 ID，不启动项目或改变状态")
    cli.add_argument("--bind-next",action="store_true",help="仅在本项目的下一次 Stop 事件绑定新会话")
    cli.add_argument("--setup-wb-hooks",action="store_true",help="保留项目其余设置，登记三个本地钩子")
    cli.add_argument("--print-wb-hook",action="store_true",help="生成项目级提交、写入前与停止配置片段，供 WB 在支持的宿主安装")
    args=cli.parse_args()
    if args.self_test:
        return self_test()
    if not 1<=args.max_retries<=10:
        cli.error("--max-retries 应为 1 至 10")
    root=Path(args.root).resolve()
    if args.check_handoff_reply is not None:
        from relay import handoff_block
        try:
            reply_text=args.check_handoff_reply.read_text(encoding="utf-8-sig")
        except OSError as exc:
            print(json.dumps({"delivered":False,"ticket":None,"expected_block":None,"hint":str(exc)},ensure_ascii=False))
            return 1
        base_path=None
        link=None
        for cand in [root,*list(root.parents)[:5]]:
            marker=cand/'.protocol-state'/'relay-outgoing.json'
            if marker.is_file():
                try:
                    link=state.read_json(marker)
                    base_path=Path(link['archive'])/'projects'/link['project']/'handoffs'/link['task']
                    break
                except (OSError,ValueError,TypeError,KeyError):
                    continue
        if base_path is None:
            for cand in [root,*list(root.parents)[:5]]:
                cand_base=_handoff_base_from_dir(cand)
                if cand_base is not None:
                    base_path=cand_base
                    break
        block=handoff_block(base_path) if base_path is not None else None
        ticket=None
        if base_path is not None and block:
            try:
                ticket=state.read_json(base_path/'CURRENT.json')['ticket']
            except (OSError,ValueError,TypeError,KeyError):
                ticket=None
        ok=bool(ticket and block and handoff_text_complete(reply_text,block,ticket))
        hint=("终答已含当前票据完整接力提示词" if ok else
              "终答缺少当前票据完整接力提示词，请把 expected_block 原样附在终答末尾" if block else
              "未找到当前 OFFERED 接力票据（relay-outgoing.json 不存在或该修订已被领取）")
        print(json.dumps({"delivered":ok,"ticket":ticket,"expected_block":block,"hint":hint},ensure_ascii=False))
        return 0 if ok else 1
    if args.inspect:
        rows=parse_items((root/"PENDING.md").read_text("utf-8-sig"))
        print(json.dumps({"total":len(rows),"open":[r["id"] for r in rows if not r["done"]]},ensure_ascii=False))
        return 0
    if args.resolve:
        print(json.dumps(intake.resolve(root,args.resolve,args.disposition,args.target,args.note),ensure_ascii=False))
        return 0
    if args.require_independent_review:
        if not args.session_id or not (root/'TASK_FLOW.json').is_file():
            cli.error('先登记当前任务及会话，再标记独立审核交付')
        with state.short_lock(root/'.protocol-state'):
            flow = state.read_json(root/'TASK_FLOW.json')
            if args.session_id not in (flow.get('session_id'),flow.get('driver_session')):
                cli.error('仅当前任务会话可登记独立审核交付')
            state.atomic_file(root/'TASK_FLOW.json',state.canonical({**flow,'independent_review':True}))
        if not args.submit:
            print(json.dumps({'task_id':flow['task_id'],'independent_review':True},ensure_ascii=False))
            return 0
    if args.submit or args.plan_for or args.close_item:
        try:
            plan=state.read_json(args.plan_file) if args.plan_file else None
            if args.close_item:
                data=checklist.close(root,args.close_item,args.evidence or "")
            elif args.plan_for:
                if plan is None:
                    plan=json.load(sys.stdin,object_pairs_hook=state.unique_pairs)
                data=intake.plan_for(root,args.plan_for,plan)
            else:
                data=intake.submit(root,sys.stdin.read(),args.session_id or "manual",args.event_id,
                    deliverables=args.deliverables,write_count=args.write_count,force=args.require_checklist,plan=plan)
        except (OSError,ValueError,TypeError,AttributeError,KeyError) as exc:
            print(json.dumps({"error":str(exc)},ensure_ascii=False))
            return 1 if args.close_item else 2
        print(json.dumps(data,ensure_ascii=False))
        return 0
    if args.print_wb_hook:
        print(json.dumps(hook_config(root,args.hook_host),ensure_ascii=False,indent=2))
        return 0
    if args.init:
        queue=root/"PENDING.md"
        if not queue.exists():
            with queue.open("x",encoding="utf-8") as f:
                f.write("# 项目待办\n")
        items=parse_items(queue.read_text("utf-8-sig"))
        ids=[i["id"] for i in items]
        if not all(ids) or len(set(ids))!=len(ids):
            cli.error("先为待办逐项登记唯一 ID")
        plan={"schema":1,"task_id":args.init,"mode":"full","required":ids,"blocked":{},"next":{},"progress":{}}
        if args.daily:
            plan["intake_scope"]="project"
        elif args.session_id:
            plan["session_id"]=args.session_id
        elif args.bind_next:
            plan["bind_next"]=True
        try:
            with (root/"TASK_FLOW.json").open("x",encoding="utf-8") as f:
                json.dump(plan,f,ensure_ascii=False,indent=2)
        except FileExistsError:
            existing=state.read_json(root/"TASK_FLOW.json")
            if existing.get("task_id")!=args.init or (args.daily and existing.get("intake_scope")!="project"):
                cli.error("已有不同的项目状态，请核对任务及范围，保留原有状态")
        print("已登记",len(ids),"项")
        return configure_local_hooks(root,args.hook_host) if args.setup_wb_hooks else 0
    if args.setup_wb_hooks:
        return configure_local_hooks(root,args.hook_host)
    event={}
    try:
        if args.hook:
            event=json.load(sys.stdin)
        result=hook(root,event,args.max_retries,args.hook_host,args.project_pin) if args.hook else decision(root)
    except (OSError,KeyError,ValueError,TypeError,AttributeError) as exc:
        result={"decision":"UNVERIFIABLE","reason":str(exc)}
        if args.hook:
            result=hook_failure(root,event,args.max_retries,exc)
            print(str(exc),file=sys.stderr)
    if (args.hook and args.hook_host=="ide" and isinstance(event,dict)
            and event.get("hook_event_name")=="Stop" and result.get("continue") is False):
        reason=result.get("reason") or result.get("stopReason") or "终答缺少完整接力提示词"
        print(json.dumps({"continue":False,"stopReason":reason,"reason":reason},ensure_ascii=False))
        print(reason,file=sys.stderr)
        return 2
    print(json.dumps(result,ensure_ascii=False))
    return 0 if args.hook or result["decision"]!="UNVERIFIABLE" else 2


if __name__=="__main__":
    raise SystemExit(main())
