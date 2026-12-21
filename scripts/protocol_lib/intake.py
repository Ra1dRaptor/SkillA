"""Durable project-local intake. Recording an assignment never grants execution permissions."""
import re
import uuid
from . import checklist, state

STATUS = re.compile(r"(?:现在|目前|当前)?(?:任务)?(?:进度|状态)(?:如何|怎样|怎么样|到哪了|是什么|呢)?[？?。.!！]*|(?:做完了吗|怎么样了|做到哪了|(?:现在)?做到哪一步了|到哪一步了|看看进度|进度怎么样了|what(?:'s| is) the status)[？?。.!！]*",re.I)
PAUSE = re.compile(r"(?:请|现在)?(?:暂停(?:任务|工作)?|停一下|先停下|先暂停|停止(?:工作|任务)?|stop|pause)[。.!！ ]*",re.I)
RESUME = re.compile(r"(?:请|现在)?(?:继续(?:执行|工作|任务|跑|做)?|恢复(?:工作|任务|执行)?|resume|continue)[。.!！ ]*",re.I)
INFO = re.compile(r"(?:收到|知道了|谢谢|好的|明白|ok|thanks)[。.!！ ]*",re.I)
ACTION = re.compile(r"(?:需要|请|帮我|写|编写|统计|汇总|计算|做|弄|搞|修复|修好|排查|审核|核对|分析|检查|优化|补上|补一|添加|加入|新增|修改|调整|开发|实现|整改|整理|导出|生成|研究|读取|测试|调研|改成|改为|继续|处理|做一个|做一份|做一张|新建|起草|撰写|编译|重算|算出来|给出|出一份|给我做|给我生成|investigate|implement|fix|test|add|update|build|review|create|audit|draft|write|produce|reconcile)",re.I)
MATERIAL_SPLIT = re.compile(r"[，,。;；\s]*(?:原表别动|原件别动|别动原件|不要改原表|原样保留|原表不要改)[。.!！]*$")


def preview(text):
    if re.search(r"https?://\S+\?\S+|(?i:api.?key|bearer|token|password|secret)|密钥|密码|验证码|[\w.+-]+@[\w.-]+\.[\w.-]+|(?<!\d)1[3-9]\d{9}(?!\d)",text):
        return "本轮用户指派，按会话事件核对范围"
    short=" ".join(text.split()[:40])
    short=re.sub(r"(?i)[a-z]:[/\\]users[/\\][^/\\\s]+|/users/[^/\s]+","~",short)
    return short.replace(chr(96),"").replace("|"," ").replace("[","").replace("]","")[:120]


def kind(text):
    if re.match(r"^\s*(?:请|现在|请你)?(?:先)?(?:暂停(?:一下|任务|工作)?|停一下|停下来|停止工作|取消(?:这个|当前)?任务)(?:[，,。；;！!]|$)",text.strip(),re.I):
        return "cancel" if "取消" in text.split("，",1)[0] else "pause"
    if re.fullmatch(r"(?:请|帮我)?(?:说说|看看|查一下|告诉我)?(?:这个项目|这个任务|项目|任务)?(?:目前|现在|当前)?(?:的)?(?:进度|状态)(?:如何|怎样|怎么样|到哪里了|到哪了|呢)?[?？。！!]*",text.strip()):
        return "status"
    for pattern,tag in ((re.compile(r"(?:请|现在)?(?:取消(?:这[个项])?任务|cancel)[。.!！ ]*",re.I),"cancel"),(PAUSE,"pause"),(RESUME,"resume"),(STATUS,"status"),(INFO,"context")):
        if pattern.fullmatch(text.strip()):
            return tag
    if re.fullmatch(r"(?:请问|告诉我|帮我看下|现在|今天)?(?:现在)?(?:几点(?:钟)?了?|星期几|周几|天气(?:如何|怎么样)?|what time is it|what day is it)[?？。!！ ]*",text.strip(),re.I):
        return "context"
    # 口语请求只有剥离「原件保留」类约束后才能判为任务；含糊表达留待分流，由 plan_for 转入。
    material = MATERIAL_SPLIT.sub("", text.strip()).strip()
    if ACTION.search(material) or checklist.ALL.search(material) or checklist.BATCH.search(material):
        # 口语化（有动作词但没有可执行结构：无编号/多条交付项、无标点/换行分隔、未注明范围或交付格式）
        # 的任务先问清需求再开工，归入 triage；有结构（编号/分条/明确范围与格式）的仍直接执行。
        return "triage" if is_conversational(material) else "task"
    return "triage"


# ---- 口语化任务：先问清需求再开工 ----
# 设计参考 grill-me 的做法：沿决策树逐项拷问，能自己查的不问用户，一次集中问清缺项，确认前不动工。
# 判据：有动作词但缺少可执行结构（未编号、无分条、无明确范围/交付格式），即口语化。
VAGUE_MARKERS = re.compile(r"(?:帮忙|帮个忙|处理一下|弄一下|搞一下|弄个|搞个|随便|大概|差不多|之类的|什么的|那些|感觉|好像|应该|可能|方便的话|看看能不能|能不能帮|帮忙看|顺手|大概齐|大致|这个|那个)", re.I)
# 有具体交付动词 + 明确对象/结果/约束 = 可执行的任务描述，直接进入任务（不再盘问）。
# 只有「含糊动词 + 含糊对象」或带模糊限定词的口语短句才进入先问清流程。
CONCRETE_MARKERS = re.compile(r"(?:交付物|最终|范围|验收|判据|格式|输出|报告|清单|表格|代码|文件夹|文件|目录|接口|API|函数|模块|字段|单位|口径|版本|标准|要求|必须|不得|禁止|注意|边界|上限|下限|至少|不超过|第\s*\d+\s*条|共\s*\d+\s*项|对账|核对|差额|日志|纪要|总结|汇总|导出|生成|整理成|输出到|写入|保存到|支持|实现|做成|做成|包含|覆盖|不包含|\.\w{2,5}\b|https?://|/[\w.-]+/?)", re.I)
STRUCTURE_MARKERS = re.compile(r"(?:^\s*\d+[.、)）]|\n\s*\d+[.、)）]|[；;]|：|:)", re.M)


def is_conversational(text):
    """True when a task request is colloquial: vague words with no concrete deliverable.

    Concrete tasks (specific object + result + constraints, e.g. 「帮我生成对账表并核对差额，
    原表不要改」) are NOT interrogated even when they use 帮我/请. Colloquial requests
    (带模糊限定词、无明确交付物/约束) go to triage and wait for a consolidated clarification.
    """
    s = text.strip()
    if not s:
        return False
    if STRUCTURE_MARKERS.search(s):
        return False
    if CONCRETE_MARKERS.search(s):
        return False
    if VAGUE_MARKERS.search(s):
        return True
    # 无结构、无具体交付物、无模糊词的短口语：按口语化处理（先问清）。
    return len(s) <= 40


def clarify_questions(text, limit=5):
    """Build a decision-tree style list of必须由用户决定的问题 for a colloquial request.

    Returns [{id, question, why}] — each asks a real scope/decision point that cannot be
    answered from the materials. The model composes the final wording for the user; this
    gives the structured intake so the gate can require an answer before any work begins.
    """
    s = text.strip()
    out = []
    out.append({"id": "q-scope", "question": "这次具体要做到什么程度：只要结论/建议，还是要可直接使用的成品（文件、代码或表格）？", "why": "交付深度决定判据与工作量，不能凭猜测开工"})
    out.append({"id": "q-output", "question": "成品以什么形式交出（哪个文件/目录、什么格式、给谁看）？", "why": "交付物与读者是验收的前提"})
    if re.search(r"(?:上次|上回|之前|原来|那个|这个|它)", s):
        out.append({"id": "q-ref", "question": "你提到的那件事/项目具体指什么（名称、路径或范围）？", "why": "指代须先解析成具体对象才能确定范围"})
    if re.search(r"(?:报|查|找|搜|比|评|推荐|选|买|价格|多久|多少|哪天|什么时候|哪个)", s):
        out.append({"id": "q-source", "question": "依据什么来源/范围来查（原件、内部资料、公开信息或你指定渠道）？", "why": "来源与范围决定结论适用边界"})
    if re.search(r"(?:不许|不要|别|必须|只能|保留|不动|不能)", s):
        out.append({"id": "q-constraint", "question": "有你特别在意、不能违反的限制吗（例如原件不许改、特定格式或口径）？", "why": "约束若不确认会被当默认值处理"})
    if re.search(r"(?:做|开发|写|搭|建|加|改|修|实现|部署)", s) and not re.search(r"(?:只要|仅需|只需)", s):
        out.append({"id": "q-authority", "question": "开工后可以直接做可逆的本地改动，还是需要每一步先确认？", "why": "授权范围影响能否自动推进"})
    out.append({"id": "q-done", "question": "你看到什么就算这次做对了（可观察的验收标准）？", "why": "没有可测判据就无法验收"})
    return out[:limit]


def conditions(text):
    # Preserve explicitly distinct deliverables. Implicit dependencies are reviewed from the original message.
    numbered=re.split(r"(?:^|[\s，,。:：;；])\d+[.、)）](?!\d)\s*",text)
    parts=numbered[1:] if len(numbered)>2 else re.split(r"[，,;；]\s*(?:顺便|另外|并且还要|再(?=(?:加|做|给|出|修|生成|核对)))",text)
    if len(parts) < 3:
        verbs = re.split(r"(?:[，,、;；。]|\n)\s*(?:并且|并|还要|同时|再|顺便)?(?=测试|整理|生成|标[出注]?|导出|核对|制作|提交|开发|修复|打包|创建|保存|输出|检查|写入)",text)
        if len(verbs) >= 3:
            parts=verbs
    return [preview(s.strip()) for s in parts if s.strip()] if len(parts)>1 else []


def recover(root, plan):
    """Replay saved inputs in submission order while holding the project lock."""
    from check_pending import parse_items
    folder = root / ".protocol-state" / "intake"
    queue = root / "PENDING.md"
    text = queue.read_text("utf-8-sig") if queue.is_file() else ""
    rows = {r["id"]: r for r in parse_items(text)}
    original = state.canonical(plan)
    events = sorted((state.read_json(p) for p in folder.glob("*.json")), key=lambda e:(e.get("seq",0), e["at"], e["key"]))
    for event in events:
        revision = event.get("plan_revision")
        if event["task_id"] == plan["task_id"] and revision and revision["id"] not in plan.get("applied_plans",[]):
            migrate(root,event,revision)
            plan.setdefault("applied_plans",[]).append(revision["id"])
            rows = {r["id"]:r for r in parse_items(queue.read_text("utf-8-sig"))}
            for entry in event["checklist"]:
                plan.setdefault("next",{})[entry["id"]]=entry["goal"]
    appended = []
    for event in events:
        if event["task_id"] != plan["task_id"]:
            continue
        ident, tag = event.get("item_id"), event["kind"]
        if event.get("checklist"):
            plan.setdefault("checklists",{})[ident]=event["key"]
            for entry in event["checklist"]:
                row_id=entry["id"]
                if row_id not in rows:
                    appended.extend(checklist.markdown(event,entry))
                    rows[row_id]={}
                if row_id not in plan["required"]:
                    plan["required"].append(row_id)
                plan.setdefault("next",{}).setdefault(row_id,entry["goal"])
            plan.setdefault("criteria",{})[ident]=[r["criterion"] for r in event["checklist"]]
        elif ident:
            if ident not in rows:
                label = "新指派" if tag == "task" else "新输入待分流"
                appended.append(f"- [ ] {ident} {label} · {event['preview']}（来源事件 {event['key'][:12]}）")
                appended.extend("  - 验收条件 "+str(i)+". "+v for i,v in enumerate(event.get("criteria",[]),1))
                rows[ident] = {}
            if ident not in plan["required"]:
                plan["required"].append(ident)
            plan.setdefault("next", {}).setdefault(ident, event["preview"])
            if event.get("criteria"):
                plan.setdefault("criteria",{})[ident]=event["criteria"]
        seq = event.get("seq", 0)
        if seq <= plan.get("last_intake_seq", 0):
            continue
        if ident:
            plan["current_intake_id"]=ident
        if tag in ("task","triage","resume") and plan.get("intake_scope")=="project":
            plan["driver_session"] = event["session"]
            plan["driver_generation"] = event.get("generation")
        if tag in ("pause","cancel"):
            plan.update(stop_event="user_"+tag, event_evidence=event["key"])
        if tag == "resume" and plan.get("stop_event") in ("user_pause","user_cancel","host_terminated"):
            plan.pop("stop_event", None)
            plan.pop("event_evidence", None)
        plan["last_intake_seq"] = seq
    if appended:
        original_bytes=queue.read_bytes() if queue.is_file() else b""
        suffix=("\n"+"\n".join(appended)+"\n").encode("utf-8")
        state.atomic_file(queue,original_bytes+suffix)
    for event in events:
        if event["task_id"] == plan["task_id"] and event.get("resolution"):
            apply_resolution(root,plan,event)
    if state.canonical(plan) != original:
        state.atomic_file(root/"TASK_FLOW.json",state.canonical(plan))


def migrate(root,event,revision):
    queue=root/"PENDING.md"
    data=queue.read_bytes()
    previous=revision["before"].encode("utf-8")
    replacement="\n".join(line for row in event["checklist"] for line in checklist.markdown(event,row)).encode("utf-8")
    if data.count(previous)==1:
        state.atomic_file(queue,data.replace(previous,replacement,1))
    elif data.count(replacement)!=1:
        raise ValueError("本轮清单已有人工修改，请比对原件并恢复后再确认修订")


def plan_for(root,ident,items):
    """Replace an unstarted scaffold with independent, explicit conditions under the same intake ID."""
    from check_pending import parse_items
    with state.short_lock(root/".protocol-state"):
        flow=state.read_json(root/"TASK_FLOW.json")
        recover(root,flow)
        matches=[]
        for path in (root/".protocol-state"/"intake").glob("*.json"):
            event=state.read_json(path)
            if event.get("task_id")==flow["task_id"] and event.get("item_id")==ident:
                matches.append((path,event))
        if len(matches)!=1:
            raise ValueError("未唯一定位本项目的指派事件")
        path,event=matches[0]
        if event.get("resolution"):
            raise ValueError("已分流事件需另立新修订")
        old=event.get("checklist",[])
        pending_rows=parse_items((root/"PENDING.md").read_text("utf-8-sig"))
        in_progress=[r for r in pending_rows if r["id"] in {c["id"] for c in old} and r["done"]]
        oral=event.get("kind")=="triage" and not old and not in_progress
        already_task=event.get("kind")=="task"
        new=checklist.validate_plan(ident,items,1 if oral or already_task else max(3,len(old),len(event.get("criteria",[]))))
        if new==old:
            return new
        text=(root/"PENDING.md").read_bytes().decode("utf-8-sig")
        rows=parse_items(text)
        ids=[r["id"] for r in old] or [ident]
        affected=[r for r in rows if r["id"] in ids]
        if len(affected)!=len(ids) or any(r["done"] for r in affected):
            raise ValueError("已开始或缺项的清单须保留原件并新增修订")
        lines=text.splitlines(keepends=True)
        first=affected[0]["line"]-1
        if old:
            expected=[line for r in old for line in checklist.markdown(event,r)]
        else:
            label="新指派" if event["kind"]=="task" else "新输入待分流"
            expected=[f"- [ ] {ident} {label} · {event['preview']}（来源事件 {event['key'][:12]}）"]
            expected.extend("  - 验收条件 "+str(i)+". "+v for i,v in enumerate(event.get("criteria",[]),1))
        before="".join(lines[first:first+len(expected)]).rstrip("\r\n")
        if before.splitlines()!=expected:
            raise ValueError("清单内容已有手工变更，请保留原件并登记新的修订")
        event.update(checklist=new,plan_revision={"id":uuid.uuid4().hex,"before":before})
        if event["kind"]=="triage":
            event["kind"]="task"
            event["planned_from_triage"]=True
        state.atomic_file(path,state.canonical(event))
        recover(root,flow)
        return new



def submit(root, text, session, event_id, **intake_options):
    if not isinstance(text, str) or not text.strip() or not isinstance(session,str) or not session:
        raise ValueError("缺用户消息或会话标识")
    local = root / ".protocol-state"
    digest = state.sha(text.encode("utf-8"))
    with state.short_lock(local):
        plan = state.read_json(root/"TASK_FLOW.json")
        if plan.get("intake_scope") != "project" and plan.get("session_id") not in (None,session):
            raise ValueError("当前项目绑定了另一会话")
        recover(root,plan)
        stable = isinstance(event_id,str) and bool(event_id)
        key = state.sha(state.canonical([plan["task_id"],session,event_id if stable else uuid.uuid4().hex]))
        path = local/"intake"/(key+".json")
        if path.exists():
            event = state.read_json(path)
            if event["input_sha256"] != digest:
                raise ValueError("同一宿主事件收到不同输入")
            return event
        tag = kind(text)
        event = {"key":key,"task_id":plan["task_id"],"input_sha256":digest,"kind":tag,
                 "seq":plan.get("last_intake_seq",0)+1,"session":session,"stable_id":stable,
                 "criteria":conditions(text) if tag=="task" else [],"generation":event_id if stable else None,"at":state.stamp(),"preview":preview(text) if tag in ("task","triage") else tag,
                 "item_id":"IN-"+str(int(key[:18],16)) if tag in ("task","triage") else None}
        if event["item_id"]:
            event["checklist"]=checklist.make_rows(event["item_id"], text, event["criteria"], **intake_options)
            if event["checklist"]:
                event["kind"]="task"
        state.atomic_file(path,state.canonical(event))
        recover(root,plan)
        return event

def _resolution_suffix(event):
    disposition = event['resolution']
    return (f"（证据：分流记录 {event['key'][:12]} {disposition['kind']} "
            f"{disposition['target'] or ''}）")


def _resolution_record(event, plan, rows, ident):
    relation = event.get('resolution')
    if (not isinstance(relation,dict) or set(relation) != {'kind','target','note'}
            or relation['kind'] not in ('context','revision','duplicate')
            or not isinstance(relation['note'],str) or not relation['note'].strip()):
        raise ValueError('输入事件中的分流决定不完整 ' + ident)
    key = event.get('key')
    if (event.get('task_id') != plan['task_id'] or event.get('item_id') != ident
            or event.get('kind') not in ('task','triage') or event.get('checklist')
            or not isinstance(key,str) or not re.fullmatch('[0-9a-f]{64}',key)
            or ident != 'IN-' + str(int(key[:18],16)) or ident not in rows
            or ident not in plan.get('required',[]) or ident in plan.get('checklists',{})):
        raise ValueError('分流原件与当前任务、输入事件或待办不符 ' + ident)
    if event.get('stable_id'):
        expected = state.sha(state.canonical([plan['task_id'],event.get('session'),event.get('generation')]))
        if key != expected:
            raise ValueError('分流输入事件编号与宿主来源不符 ' + ident)
    target = relation['target']
    if (relation['kind']=='context' and target is not None) or (relation['kind']!='context' and
            (not isinstance(target,str) or target == ident or target not in rows
             or target in plan.get('intake_resolutions',{}))):
        raise ValueError('分流须关联当前任务中有效的原待办 ' + ident)
    return relation


def unresolved_triage(root, plan, open_ids=None):
    """Map still-unresolved triage inputs in this task to their recorded intake events."""
    folder = root / '.protocol-state' / 'intake'
    if not folder.is_dir():
        return {}
    found = {}
    for path in sorted(folder.glob('*.json')):
        event = state.read_json(path)
        ident = event.get('item_id')
        if (event.get('task_id') != plan.get('task_id') or event.get('kind') != 'triage'
                or not isinstance(ident, str) or event.get('resolution')):
            continue
        if open_ids is None or ident in open_ids:
            found[ident] = event
    return found


def verified_resolutions(root, flow):
    """Identify closed administrative rows whose original input and disposition still agree."""
    from check_pending import parse_items
    resolution = flow.get('intake_resolutions',{})
    if not isinstance(resolution,dict):
        raise ValueError('任务分流台账格式不符')
    if not resolution:
        return set()
    parsed = parse_items((root/'PENDING.md').read_text('utf-8-sig'))
    rows = {row['id']:row for row in parsed}
    if len(rows) != len(parsed) or None in rows:
        raise ValueError('无法核验分流，待办缺 ID 或重复')
    folder = root/'.protocol-state'/'intake'
    for ident, relation in resolution.items():
        if not re.fullmatch(r'IN-\d{1,22}', ident):
            raise ValueError('分流待办 ID 不可定位 ' + ident)
        prefix = f'{int(ident[3:]):018x}'
        originals = list(folder.glob(prefix+'*.json'))
        if len(originals) != 1:
            raise ValueError('未定位唯一的分流输入原件 ' + ident)
        event = state.read_json(originals[0])
        stored = _resolution_record(event,flow,rows,ident)
        row = rows[ident]
        if (originals[0].stem != event['key'] or stored != relation or not row['done']
                or f"（来源事件 {event['key'][:12]}）" not in row['text']
                or not row['text'].endswith(_resolution_suffix(event))):
            raise ValueError('分流原件、工作流及待办回执不一致 ' + ident)
    return set(resolution)


def _prior_evidence(root, rows, target):
    affected = checklist.downstream_items(rows.values(), {target})
    history = {}
    for ident in sorted(affected):
        row = rows[ident]
        proof = checklist.row_evidence(row)
        digest = checklist.field(row,'证据摘要')
        if proof and not digest:
            try:
                digest = checklist.evidence(root,proof)
            except (OSError,ValueError):
                digest = None
        history[ident] = {'closed':row['done'],'reference':proof,'sha256':digest}
    return history


def apply_resolution(root,plan,event):
    from check_pending import parse_items
    ident = event['item_id']
    queue = root/'PENDING.md'
    text = queue.read_bytes().decode('utf-8')
    rows = {row['id']:row for row in parse_items(text.lstrip('\ufeff'))}
    relation = _resolution_record(event,plan,rows,ident)
    target = relation['target']
    previous = plan.get('intake_resolutions',{}).get(ident)
    if previous is not None and previous != relation:
        raise ValueError('任务分流与已登记的原始决定冲突 ' + ident)
    row = rows[ident]
    suffix = _resolution_suffix(event)
    if not row['text'].endswith(suffix) or not row['done']:
        if previous is not None:
            raise ValueError('任务分流缺原始待办回执 ' + ident)
        lines = text.splitlines(keepends=True)
        index = row['line']-1
        line = lines[index]
        body = line.rstrip('\r\n')
        if not row['text'].endswith(suffix):
            body += suffix
        lines[index] = body.replace('[ ]','[x]',1) + line[len(line.rstrip('\r\n')):]
        revised = checklist.reopen_items(''.join(lines),event.get('reopened',{target:{}})) if relation['kind']=='revision' else ''.join(lines)
        state.atomic_file(queue,revised.encode('utf-8'))
    if previous is not None:
        return
    if relation['kind']=='revision':
        plan.setdefault('revisions',{}).setdefault(target,{})[ident] = relation['note']
        for reopened in event.get('reopened',{target:{}}):
            plan.get('blocked',{}).pop(reopened,None)
            plan.get('progress',{}).pop(reopened,None)
            plan.setdefault('next',{})[reopened] = relation['note']
    plan.setdefault('intake_resolutions',{})[ident] = relation


def resolve(root,ident,disposition,target,note):
    from check_pending import parse_items
    if disposition not in ('context','revision','duplicate') or not note.strip():
        raise ValueError('分流需给资料、修订或同一事项重送的依据')
    if (disposition != 'context') != bool(target):
        raise ValueError('修订/重送须关联现有待办，纯资料无目标')
    with state.short_lock(root/'.protocol-state'):
        plan = state.read_json(root/'TASK_FLOW.json')
        recover(root,plan)
        parsed = parse_items((root/'PENDING.md').read_text('utf-8-sig'))
        rows = {row['id']:row for row in parsed}
        if len(rows) != len(parsed) or None in rows:
            raise ValueError('待办 ID 缺失或重复，无法登记分流')
        data = {'kind':disposition,'target':target,'note':preview(note)}
        for path in (root/'.protocol-state'/'intake').glob('*.json'):
            event = state.read_json(path)
            if event['task_id'] != plan['task_id'] or event['item_id'] != ident:
                continue
            if event.get('checklist'):
                raise ValueError('已登记多个独立要求，按原事项核对证据或交用户裁定范围修订')
            if event.get('resolution'):
                if event['resolution'] != data:
                    raise ValueError('该事件已分流，请以新修订保留历史')
                return data
            event['resolution'] = data
            _resolution_record(event,plan,rows,ident)
            if disposition == 'revision':
                event['reopened'] = _prior_evidence(root,rows,target)
            state.atomic_file(path,state.canonical(event))
            recover(root,plan)
            return data
        raise ValueError('未找到本任务的输入事件')
