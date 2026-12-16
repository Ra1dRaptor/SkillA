"""Summarise selected WorkBuddy desktop request metadata locally, without exposing prompts, replies or tool arguments."""
import argparse
import json
import re
import hashlib
from pathlib import Path


def inspect(path,first=1):
    turns=[]
    current=None
    with path.open(encoding="utf-8-sig") as file:
        for n,line in enumerate(file,1):
            if n<first:
                continue
            try:
                obj=json.loads(line)
            except ValueError:
                # A live writer may leave the last record temporarily incomplete.
                continue
            kind=obj.get("type")
            if kind=="message" and obj.get("role")=="user":
                current={"user_line":n,"time_ms":obj.get("timestamp"),"tool_calls":0,
                         "progress_messages":0,"messages_followed_by_tools":0,"last_reply_line":None,
                         "last_tool_line":None,"terminal_line":None,"stop_reason":None}
                turns.append(current)
            elif current is not None and current["terminal_line"] is None:
                if kind=="message" and obj.get("role")=="assistant":
                    current["progress_messages"]+=1
                    current["last_reply_line"]=n
                elif kind=="function_call":
                    current["tool_calls"]+=1
                    if (current["last_reply_line"] or 0)>(current["last_tool_line"] or 0):
                        current["messages_followed_by_tools"]+=1
                    current["last_tool_line"]=n
                elif kind=="acp-terminal-state":
                    raw=obj.get("stopReason")
                    reason=raw if raw in ("end_turn","max_tokens","max_turn_requests","refusal","cancelled","user_cancel","error") else "unknown"
                    current.update(terminal_line=n,terminal_time_ms=obj.get("timestamp"),stop_reason=reason)
    return turns


SKILL = 'engineering-research-protocol'
VERSION = re.compile(r'\d+\.\d+\.\d+')


def records(path, first=1):
    with path.open(encoding="utf-8-sig") as stream:
        for number,line in enumerate(stream,1):
            if number < first:
                continue
            try:
                row=json.loads(line)
            except ValueError:
                row=None
            yield number,row if isinstance(row,dict) else None


def request_of(row):
    provider=row.get("providerData")
    return row.get("generation_id") or (provider.get("conversationRequestId") if isinstance(provider,dict) else None)


def disk_version(root):
    version=(root/"VERSION").read_text("utf-8-sig").splitlines()[0].strip()
    if not VERSION.fullmatch(version):
        raise ValueError("版本号格式不明确")
    doc=(root/"SKILL.md").read_bytes()
    title=re.search(r"^# 严谨研发协议 v([0-9.]+)\s*$",doc.decode("utf-8-sig"),re.M)
    return {"version":version,"body_matches":bool(title and title[1]==version),
            "sha256":hashlib.sha256(doc).hexdigest(),"method":"本次工具读 VERSION 及 SKILL.md"}


def version_evidence(root=None, log=None, session=None, generation=None, first=1, delivery_log=None):
    """A transcript establishes tool retrieval. A receiver-side delivery stream establishes injection."""
    result={"disk":None,"retrieval":None,"injection":None,"invalid_records":0}
    if root:
        try:
            result["disk"]=disk_version(root)
        except (OSError,UnicodeError,ValueError,IndexError) as exc:
            result["disk_error"]=str(exc)
    calls={}
    if log and session:
        for n,row in records(log,first):
            if row is None:
                result["invalid_records"]+=1
                continue
            if (row.get("sessionId") or row.get("session_id"))!=session:
                continue
            gen=request_of(row)
            call_id=row.get("callId")
            if not isinstance(call_id,str) or not call_id:
                continue
            if row.get("type")=="function_call" and row.get("name")=="Skill":
                args=row.get("arguments")
                if isinstance(args,str):
                    try:
                        args=json.loads(args)
                    except ValueError:
                        continue
                if isinstance(args,dict) and args.get("skill")==SKILL:
                    calls[call_id]=(n,gen)
            elif row.get("type")=="function_call_result" and call_id in calls:
                call_line,request=calls.pop(call_id)
                if row.get("status")!="completed" or row.get("name") not in (None,"Skill"):
                    continue
                if (generation and (request or gen)!=generation) or (gen and request and gen!=request):
                    continue
                output=row.get("output")
                data=output.get("text") if isinstance(output,dict) else output
                if not isinstance(data,str):
                    continue
                versions=set(re.findall(r"严谨研发协议\s*v(\d+\.\d+\.\d+)",data))
                if len(versions)==1:
                    result["retrieval"]={"line":n,"call_line":call_line,"event_id":call_id,
                                         "version":versions.pop(),"generation":request or gen,"method":"Skill 工具返回"}
    if delivery_log and session and generation:
        events={}
        for n,row in records(delivery_log):
            if row is None:
                result["invalid_records"]+=1
                continue
            if ((row.get("sessionId") or row.get("session_id"))!=session or request_of(row)!=generation
                    or row.get("type")!="skill_injected" or row.get("skill")!=SKILL or row.get("status")!="delivered"):
                continue
            event_id,version=row.get("event_id"),row.get("version")
            if isinstance(event_id,str) and event_id.strip() and isinstance(version,str) and VERSION.fullmatch(version):
                events[(event_id,version)]={"line":n,"event_id":event_id,"version":version,
                                            "generation":generation,"method":"接收侧宿主投递事件"}
        if len({v for _,v in events})==1:
            result["injection"]=list(events.values())[-1]
        elif events:
            result["injection_error"]="同一请求的接收事件版本冲突，需核原始事件"
    disk,event,retrieval=(result[k] for k in ("disk","injection","retrieval"))
    result["current_injection_known"]=event is not None
    if event:
        result.update(level="L2",statement=f"宿主注入 v{event['version']}，事件 {event['event_id']}，请求 {generation}")
    elif disk or retrieval:
        if disk:
            detail="本次工具读 VERSION="+disk["version"]
        else:
            detail="有工具取回记录 v"+retrieval["version"]
        result.update(level="L1",statement=detail+"；本轮宿主注入未知")
    else:
        result.update(level="L0",statement="无核验，自报，当前注入版本未知")
    version_agrees=not disk or (disk["body_matches"] and all(
        item is None or item["version"]==disk["version"] for item in (event,retrieval)))
    result["mismatch"]=bool(result.get("injection_error")) or not version_agrees
    if result["mismatch"]:
        result["next"]="保留旧事件，重新取回当前正文，在新请求核对实际版本"
    return result


def first_action(path,session,generation):
    """Read adapter-confirmed writes in order. Unobservable shell writes stay unknown."""
    with path.open(encoding='utf-8-sig') as stream:
        for n,line in enumerate(stream,1):
            try:
                row=json.loads(line)
            except ValueError:
                return {'status':'UNVERIFIABLE','line':n,'reason':'存在无法解析的事件'}
            if not isinstance(row,dict) or row.get('session_id')!=session or row.get('generation_id')!=generation:
                continue
            if row.get('type')!='file_write' or row.get('status')!='committed':
                continue
            if not row.get('event_id') or not row.get('path'):
                return {'status':'UNVERIFIABLE','line':n}
            target=str(row['path']).replace('\\','/')
            if target.startswith('.protocol-state/intake/') or target=='TASK_FLOW.json':
                continue
            return {'status':'PASS' if target=='PENDING.md' else 'REJECT','event_id':row['event_id'],'line':n,
                    'reason':'第一个可见业务写入，另核清单内容与本轮 ID'}
    return {'status':'UNVERIFIABLE','reason':'缺本轮有序的已提交写入事件'}


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--log',type=Path)
    cli.add_argument('--from-line',type=int,default=1)
    cli.add_argument('--last',type=int,default=5)
    cli.add_argument('--version-evidence',action='store_true')
    cli.add_argument('--first-action',action='store_true')
    cli.add_argument('--skill-root',type=Path)
    cli.add_argument('--session-id')
    cli.add_argument('--generation-id')
    cli.add_argument('--host-delivery-log',type=Path,help='接收端产生并可核来源的投递事件文件')
    args=cli.parse_args()
    if args.last<1 or args.from_line<1:
        cli.error('行号、条数须大于零')
    if args.first_action:
        if not args.log or not args.session_id or not args.generation_id:
            cli.error('需要日志、会话与请求标识')
        check=first_action(args.log,args.session_id,args.generation_id)
        print(json.dumps(check,ensure_ascii=False))
        raise SystemExit({'PASS':0,'REJECT':1,'UNVERIFIABLE':2}[check['status']])
    if args.version_evidence:
        try:
            result=version_evidence(args.skill_root,args.log,args.session_id,args.generation_id,args.from_line,args.host_delivery_log)
        except (OSError,UnicodeError,ValueError) as exc:
            print(json.dumps({"level":"L0","reason":str(exc)},ensure_ascii=False))
            raise SystemExit(2) from None
        print(json.dumps(result,ensure_ascii=False,indent=2))
        raise SystemExit(1 if result['mismatch'] else 2 if result['level']=='L0' else 0)
    if not args.log:
        cli.error('请指定项目日志 --log')
    print(json.dumps(inspect(args.log,args.from_line)[-args.last:],ensure_ascii=False,indent=2))
