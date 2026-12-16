"""Verify declared manual review coverage, re-tests and the ZIP built after both gates."""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path

from protocol_lib import checklist, state

DIRECTORY = ".protocol-state/audit"


def scope_of(root):
    flow = state.read_json(root / "TASK_FLOW.json")
    config = flow["audit"]
    scope = state.read_json(state.runtime_file(root, config["path"]))
    if scope.get("task_id") != flow["task_id"] or state.sha(state.canonical(scope)) != config["sha256"]:
        raise ValueError("审核范围与登记版本不符，请由任务所有者核对范围变更")
    return scope, config["sha256"]


def range_spec(root, scope, snapshots=None, clamp=False):
    sources = scope["sources"]
    if not isinstance(sources,dict) or not sources:
        raise ValueError("审核范围为空")
    work = {}
    for name, intervals in sources.items():
        if snapshots is None:
            raw=state.runtime_file(root,name).read_bytes()
        else:
            raw=state.native_path(root/DIRECTORY/"baseline"/snapshots[name]).read_bytes()
            if state.sha(raw)!=snapshots[name]:
                raise ValueError("冻结的原始文件内容不匹配 "+name)
        data=raw.splitlines(keepends=True)
        if not data or not isinstance(intervals,list):
            raise ValueError("源码为空或区间结构无效 "+name)
        ranges = intervals or [[1,len(data)]]
        if clamp and intervals:
            ranges=[[a,min(b,len(data))] for a,b in intervals if a<=len(data)]
        if any(not isinstance(v,list) or len(v)!=2 or not all(type(k) is int for k in v)
               or not 1<=v[0]<=v[1]<=len(data) for v in ranges):
            raise ValueError("区间须按实际文本的闭区间登记 "+name)
        work[name] = (data,ranges)
    return work


def attach(root, relative):
    with state.short_lock(root/".protocol-state"):
        flow = state.read_json(root/"TASK_FLOW.json")
        scope = state.read_json(state.runtime_file(root,relative))
        if scope.get("task_id")!=flow["task_id"] or not scope.get("revision"):
            raise ValueError("任务 ID 或范围修订不符")
        range_spec(root,scope)
        pkg = scope["package"]
        members=pkg.get("members")
        review_only=scope.get("review_only",{})
        if (not isinstance(members,dict) or not members or not isinstance(review_only,dict)
                or not all(isinstance(v,str) and v.strip() for v in review_only.values())
                or set(members)&set(review_only) or not set(review_only)<=set(scope["sources"])
                or set(scope["sources"])-set(members)!=set(review_only)):
            raise ValueError("逐文件声明最终 ZIP 成员；仅审阅的非交付源须另列范围和理由")
        if len(set(pkg["members"].values()))!=len(pkg["members"]):
            raise ValueError("最终包的成员映射重复")
        if not re.fullmatch(r"[0-9a-f]{64}",pkg.get("previous_sha256","")):
            raise ValueError("须登记当前旧包的 SHA-256 作为对照")
        for path in [*pkg["members"],pkg["output"]]:
            state.runtime_file(root,path)
        if not pkg["output"].lower().endswith(".zip"):
            raise ValueError("本检查器支持 ZIP 格式")
        ids = (scope["audit_id"],scope["package_id"])
        from check_pending import parse_items
        known={r["id"] for r in parse_items((root/"PENDING.md").read_text("utf-8-sig"))}
        if ids[0]==ids[1] or any(i not in known for i in ids):
            raise ValueError("审核和最终包须分别关联有效待办")
        for ident in ids:
            if ident not in flow["required"]:
                flow["required"].append(ident)
        cfg = {"path":relative,"sha256":state.sha(state.canonical(scope))}
        if any(r["scope_sha"]==cfg["sha256"] for r in flow.get("closed_audits",[])):
            raise ValueError("该审核修订已归档。后续新审核请登记新的修订号与目标包")
        if flow.get("audit"):
            if flow["audit"].get("sha256")!=cfg["sha256"] or flow["audit"].get("path")!=relative:
                raise ValueError("已有冻结范围。另登记修订与新任务状态，保留原证据")
            return flow["audit"]
        cfg["snapshots"]={}
        for name in scope["sources"]:
            raw=state.runtime_file(root,name).read_bytes()
            digest=state.sha(raw)
            cfg["snapshots"][name]=digest
            state.atomic_file(root/DIRECTORY/"baseline"/digest,raw)
        queue=root/"PENDING.md"
        content=queue.read_bytes().decode("utf-8")
        lines=content.splitlines(keepends=True)
        for row in parse_items(content.lstrip("\ufeff")):
            if row["id"] in ids and row["done"]:
                index=row["line"]-1
                lines[index]=re.sub(r"\[[xX]\]", "[ ]", lines[index],count=1)
        if "".join(lines)!=content:
            state.atomic_file(queue,"".join(lines).encode("utf-8"))
        flow["audit"]=cfg
        state.atomic_file(root/"TASK_FLOW.json",state.canonical(flow))
        return cfg


def segment_digest(data, a, b):
    return state.sha(b"".join(data[a-1:b]))


def save_event(root,kind,data):
    event = {"kind":kind,"at":state.stamp(),**data}
    state.atomic_file(root/DIRECTORY/"events"/(uuid.uuid4().hex+".json"),state.canonical(event))
    return event


def artifact(root,path):
    p=state.runtime_file(root,path)
    if not p.is_file() or not p.stat().st_size:
        raise ValueError("缺实体证据 "+path)
    return state.file_sha(p)


def observed_source(root,scope,name,basis):
    if basis not in ("baseline","current"):
        raise ValueError("未知审阅对象")
    snapshots=state.read_json(root/"TASK_FLOW.json")["audit"]["snapshots"] if basis=="baseline" else None
    return range_spec(root,scope,snapshots,clamp=basis=="current")[name]


def observe(root,name,start,end,basis="current"):
    scope,scope_sha=scope_of(root)
    data,ranges=observed_source(root,scope,name,basis)
    if not any(a<=start<=end<=b for a,b in ranges):
        raise ValueError("请求读取的区间越出冻结范围")
    proof=dict(scope_sha=scope_sha,basis=basis,source=name,start=start,end=end,digest=segment_digest(data,start,end))
    token=uuid.uuid4().hex
    lines=[[i,data[i-1].decode("utf-8-sig").rstrip("\r\n")] for i in range(start,end+1)]
    state.atomic_file(root/DIRECTORY/"observations"/(token+".json"),state.canonical(proof))
    return {**proof,"lines":lines,"observation":token}


def record_read(root,name,start,end,note,report,findings,observation=None,basis="current"):
    scope,scope_sha=scope_of(root)
    data,ranges=observed_source(root,scope,name,basis)
    if not isinstance(observation,str) or not re.fullmatch("[0-9a-f]{32}",observation):
        raise ValueError("缺 show 实际输出末尾的本段读取凭据")
    expected=dict(scope_sha=scope_sha,basis=basis,source=name,start=start,end=end,digest=segment_digest(data,start,end))
    if state.read_json(root/DIRECTORY/"observations"/(observation+".json"))!=expected:
        raise ValueError("读取凭据与文件版本或区间不符")
    if not any(a<=start<=end<=b for a,b in ranges) or not note.strip():
        raise ValueError("所读区间不在冻结范围或缺阅读结论")
    path=state.runtime_file(root,report)
    if note not in path.read_text("utf-8-sig"):
        raise ValueError("逐段结论未在指定审核文档找到")
    if not isinstance(findings,dict) or any(not re.fullmatch(r"[A-Za-z0-9_-]+",k) or not isinstance(v,str) or not v.strip() for k,v in findings.items()):
        raise ValueError("发现需提供唯一 ID 与问题描述")
    return save_event(root,"review",dict(scope_sha=scope_sha,source=name,start=start,end=end,
                 digest=segment_digest(data,start,end),report=report,note=note,basis=basis,observation=observation,findings=findings,
                 finding_baseline={p:artifact(root,p) for p in set(scope["sources"])|set(scope["package"]["members"])} if findings else {}))


def verdict(root):
    flow = state.read_json(root / "TASK_FLOW.json")
    if "audit" not in flow:
        closed = flow.get("closed_audits") or []
        if closed:
            last = closed[-1]
            return {"stage": "CLOSED", "next_id": None,
                    "next": "本轮审核已关闭；如需继续请由授权端另开修订或新一轮审核。",
                    "missing": [], "basis": "current", "baseline_missing": [],
                    "open_findings": [], "findings": [],
                    "audit_sha256": last.get("audit_sha256"), "package_verified": True,
                    "closed": True, "closed_audit": last}
        raise ValueError("当前任务未登记审核范围（尚未 attach）")
    scope,scope_sha=scope_of(root)
    sources={"current":range_spec(root,scope,clamp=True),
             "baseline":range_spec(root,scope,flow["audit"]["snapshots"])}
    coverage={basis:{k:set() for k in source} for basis,source in sources.items()}
    issues={}
    verified={}
    events=[]
    folder=root/DIRECTORY
    for path in sorted((folder/"events").glob("*.json")):
        row=state.read_json(path)
        if row["scope_sha"]!=scope_sha:
            continue
        events.append(state.sha(state.canonical(row)))
        if row["kind"]=="review":
            name,a,b=row["source"],row["start"],row["end"]
            for k,v in row["findings"].items():
                if k in issues and issues[k]["description"]!=v:
                    raise ValueError("同一发现 ID 的描述不同 "+k)
                entry=issues.setdefault(k,{"description":v,"initial":{}})
                entry["initial"].setdefault(name,[]).append([a,b,row["digest"]])
            report=state.runtime_file(root,row["report"])
            token=row.get("observation","")
            if not re.fullmatch(r"[0-9a-f]{32}",token):
                continue
            proof=state.read_json(folder/"observations"/(token+".json"))
            if proof!={k:row[k] for k in ("scope_sha","basis","source","start","end","digest")}:
                continue
            if report.is_file() and row["note"] in report.read_text("utf-8-sig"):
                for basis,source in sources.items():
                    data=source[name][0]
                    if b<=len(data) and segment_digest(data,a,b)==row["digest"]:
                        coverage[basis][name].update(range(a,b+1))
        elif row["kind"]=="fix":
            if row["exit"]==0 and all(artifact(root,k)==v for k,v in row["inputs"].items()):
                verified[row["finding"]]=row
    gaps={"current":[],"baseline":[]}
    for basis,source in sources.items():
        for name,(_,ranges) in source.items():
            for a,b in ranges:
                begin=None
                for i in range(a,b+2):
                    if i<=b and i not in coverage[basis][name]:
                        if begin is None:
                            begin=i
                    elif begin is not None:
                        gaps[basis].append([name,begin,i-1])
                        begin=None
    basis="current" if gaps["current"] else "baseline"
    missing=gaps[basis]
    open_ids=sorted(set(issues)-set(verified))
    members=scope["package"]["members"]
    manifest={name:artifact(root,name) for name in members}
    key=state.sha(state.canonical([scope_sha,sorted(events),manifest]))
    output=state.runtime_file(root,scope["package"]["output"])
    receipt=folder/"package.json"
    packaged=False
    if receipt.is_file() and output.is_file():
        record=state.read_json(receipt)
        packaged=record["audit_sha256"]==key and state.file_sha(output)==record["package_sha256"]
    if missing:
        name,a,b=missing[0]
        step,ident,reason="READ",scope["audit_id"],f"实际读取 {basis} 版 {name} {a}–{b}，将分段结论和发现写入审核记录。"
    elif open_ids:
        step,ident,reason="FIX",scope["audit_id"],"修复并复验 "+open_ids[0]
    elif not packaged:
        step,ident,reason="BUILD",scope["package_id"],"审核和发现闭环后按已授权入口重建新 ZIP，核对成员与当前修订。"
    else:
        step,ident,reason="READY",None,"覆盖、已登记发现和审核后新包均有本次证据。"
    return {"stage":step,"next_id":ident,"next":reason,"missing":missing,"basis":basis,"baseline_missing":gaps["baseline"],"open_findings":open_ids,
            "findings":sorted(issues),"audit_sha256":key,"package_verified":packaged}


def run(argv,root):
    if not argv:
        raise ValueError("缺已批准的正常入口命令")
    args=list(argv)
    if args[0] in ("python","python3","{python}"):
        args[0]=sys.executable
    return subprocess.run(args,cwd=root,capture_output=True,timeout=600)


def reproduce(root,ident,inputs,expected,argv,bad_exit,bad_stdout,bad_stderr):
    scope,sha=scope_of(root)
    if ident not in verdict(root)["findings"] or not inputs or (bad_exit==0 and bad_stdout==expected):
        raise ValueError("反例须是已登记发现，并给出与正确结果不同的观察")
    before={p:artifact(root,p) for p in inputs}
    if not any(Path(arg).as_posix() in before for arg in argv):
        raise ValueError("反例须从登记的测试或业务入口运行")
    response=run(argv,root)
    stdout=response.stdout.decode("utf-8",errors="strict").rstrip("\r\n")
    stderr=response.stderr.decode("utf-8",errors="strict").rstrip("\r\n")
    if (response.returncode,stdout,stderr)!=(bad_exit,bad_stdout,bad_stderr) or before!={p:artifact(root,p) for p in inputs}:
        raise ValueError("实际故障表现与已登记反例不符")
    return save_event(root,"reproduction",dict(scope_sha=sha,finding=ident,inputs=before,
              command=argv,expected=expected,exit=response.returncode,stdout_sha256=state.sha(response.stdout),
              stderr_sha256=state.sha(response.stderr)))


def verify_fix(root,ident,inputs,expected,argv):
    scope,scope_sha=scope_of(root)
    if ident not in verdict(root)["findings"] or not inputs or not expected.strip():
        raise ValueError("未知发现、未绑定修复与测试文件或缺业务预期")
    before={p:artifact(root,p) for p in inputs}
    observations=sorted((state.read_json(p) for p in (root/DIRECTORY/"events").glob("*.json")),key=lambda row:row["at"])
    baseline=next(row["finding_baseline"] for row in observations if row.get("scope_sha")==scope_sha and ident in row.get("findings",{}))
    if not any(p in baseline and before[p]!=baseline[p] for p in before):
        raise ValueError("未看到与首次发现基线不同的修复文件，请先修复或提交独立复核")
    repairable=set(scope["sources"])|set(scope["package"]["members"])
    if scope.get("require_counterexample"):
        eligible=[r for r in observations if r.get("kind")=="reproduction" and r.get("scope_sha")==scope_sha and r["finding"]==ident
                  and r["command"]==argv and r["expected"]==expected and set(r["inputs"])==set(before)]
        if not any(all(h==before[p] for p,h in r["inputs"].items() if p not in repairable)
                   and any(h!=before[p] for p,h in r["inputs"].items() if p in repairable) for r in eligible):
            raise ValueError("缺同一回归入口、预期和测试夹具的故障复现凭据")
    if not set(before).intersection(repairable):
        raise ValueError("回归须绑定至少一个已冻结的业务文件")
    if not argv or not any(Path(arg).as_posix() in before for arg in argv):
        raise ValueError("回归命令须从登记的实际测试或业务入口运行")
    result=run(argv,root)
    actual=result.stdout.decode("utf-8",errors="strict").rstrip("\r\n")
    if result.returncode or actual!=expected or before!={p:artifact(root,p) for p in inputs}:
        raise ValueError(f"回归或输入稳定性不符，exit={result.returncode}，stdout={actual[-500:]}")
    return save_event(root,"fix",dict(scope_sha=scope_sha,finding=ident,inputs=before,
                     command=argv,stdout_sha256=state.sha(result.stdout),expected=expected,exit=result.returncode))


def build(root,argv):
    scope,_=scope_of(root)
    before=verdict(root)
    if before["stage"]=="READY":
        return before
    if before["stage"]!="BUILD":
        raise ValueError(before["next"])
    if "{package}" not in argv:
        raise ValueError("构建命令须以独立参数 {package} 接收全新的 ZIP 目标")
    pkg=scope["package"]
    dest=state.runtime_file(root,pkg["output"])
    if dest.exists():
        raise ValueError("目标位置已存在未绑定的新包，请保存旧件并使用新输出位置")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as td:
        temp=Path(td)/dest.name
        result=run([str(temp) if v=="{package}" else v for v in argv],root)
        if result.returncode or not temp.is_file():
            raise ValueError("构建失败或新包未出现在指定位置")
        digest=state.file_sha(temp)
        if digest==pkg["previous_sha256"]:
            raise ValueError("新包与旧包内容相同")
        with zipfile.ZipFile(temp) as z:
            names=z.namelist()
            for name in names:
                parts=Path(name.replace("\\","/")).parts
                if any(k in (".protocol-state",".git","..") for k in parts) or name.startswith(("/","\\")) or re.match(r"[A-Za-z]:",name) or name.replace("\\","/").endswith(".codebuddy/settings.local.json"):
                    raise ValueError("ZIP 含未授权的运行记录、私有项目设置或越界成员")
            if len(set(names))!=len(names) or z.testzip():
                raise ValueError("ZIP 含重复成员或损坏成员")
            for rel,member in pkg["members"].items():
                if state.sha(z.read(member))!=artifact(root,rel):
                    raise ValueError("包内成员与当前审核后的文件不一致 "+member)
        with state.short_lock(root/".protocol-state"):
            if verdict(root)["audit_sha256"]!=before["audit_sha256"]:
                raise ValueError("构建中审核或业务文件已变化")
            rec=dict(audit_sha256=before["audit_sha256"],package_sha256=digest,command=argv,at=state.stamp())
            # Publish evidence before the file. Recovery can rebuild if linking is interrupted.
            state.atomic_file(root/DIRECTORY/"package.json",state.canonical(rec))
            os.link(temp,dest)
    return verdict(root)


def close(root):
    from check_pending import parse_items
    with state.short_lock(root/".protocol-state"):
        current=verdict(root)
        if current["stage"]!="READY":
            raise ValueError(current["next"])
        scope,scope_sha=scope_of(root)
        flow=state.read_json(root/"TASK_FLOW.json")
        rec=state.read_json(root/DIRECTORY/"package.json")
        closed={"scope_sha":scope_sha,"revision":scope["revision"],"audit_id":scope["audit_id"],
                "package_id":scope["package_id"],"output":scope["package"]["output"],
                "package_sha256":rec["package_sha256"],"audit_sha256":current["audit_sha256"]}
        snapshot=root/DIRECTORY/"closed"/(scope_sha+".json")
        state.atomic_file(snapshot,state.canonical({"scope":scope,"configuration":flow["audit"],"receipt":rec,"result":closed}))
        queue=root/"PENDING.md"
        text=queue.read_bytes().decode("utf-8")
        rows={r["id"]:r for r in parse_items(text.lstrip("\ufeff"))}
        lines=text.splitlines(keepends=True)
        proof = snapshot.relative_to(root).as_posix()
        digest = state.file_sha(snapshot)
        selected = [rows[ident] for ident in (scope['audit_id'],scope['package_id'])]
        for row in sorted(selected,key=lambda item:item['line'],reverse=True):
            index = row['line']-1
            lines[index] = checklist.INLINE_PROOF.sub('',lines[index].replace('[ ]','[x]',1))
            checklist.write_item_evidence(lines,row,proof,digest)
        state.atomic_file(queue,"".join(lines).encode("utf-8"))
        flow.setdefault("closed_audits",[]).append(closed)
        flow.pop("audit")
        state.atomic_file(root/"TASK_FLOW.json",state.canonical(flow))
        return closed


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root",type=Path,default=Path("."))
    sub=cli.add_subparsers(dest="action",required=True)
    sub.add_parser("attach").add_argument("scope",help="已获授权的项目相对 JSON")
    sub.add_parser("status")
    sub.add_parser("close",help="验证就绪后关闭本轮审核，保存回执，允许以后另开修订")
    show=sub.add_parser("show")
    show.add_argument("--limit",type=int,default=120,help="读取下一缺段的最多行数")
    show.add_argument("--source")
    show.add_argument("--start",type=int)
    show.add_argument("--end",type=int)
    show.add_argument("--basis",choices=("current","baseline"),default="current")
    read=sub.add_parser("read")
    read.add_argument("source")
    read.add_argument("start",type=int)
    read.add_argument("end",type=int)
    read.add_argument("--observation",required=True,help="对应 show 输出末尾的读取凭据")
    read.add_argument("--basis",choices=("current","baseline"),default="current")
    read.add_argument("--report",required=True)
    read.add_argument("--note",required=True)
    read.add_argument("--findings",default="{}",help="发现 ID 与描述的 JSON 对象")
    for action in ("reproduce","verify-fix"):
        fix=sub.add_parser(action)
        fix.add_argument("id")
        fix.add_argument("--input",action="append",required=True)
        fix.add_argument("--expect",required=True,help="正确预期的完整 stdout")
        fix.add_argument("command",nargs="*")
        if action=="reproduce":
            fix.add_argument("--bad-exit",type=int,required=True)
            fix.add_argument("--bad-stdout",default="")
            fix.add_argument("--bad-stderr",default="")
    sub.add_parser("build").add_argument("command",nargs=argparse.REMAINDER)
    argv=sys.argv[1:]
    command=None
    if "--" in argv:
        cut=argv.index("--")
        command=argv[cut+1:]
        argv=argv[:cut]
    args=cli.parse_args(argv)
    root=args.root.resolve()
    try:
        if args.action=="attach":
            result=attach(root,args.scope)
        elif args.action=="close":
            result=close(root)
        elif args.action=="status":
            result=verdict(root)
        elif args.action=="show":
            status=verdict(root)
            if args.source and args.start is not None and args.end is not None:
                result=observe(root,args.source,args.start,args.end,args.basis)
            else:
                if not status["missing"] or args.limit<1 or any(v is not None for v in (args.source,args.start,args.end)):
                    raise ValueError("没有待读区间或读取参数不完整")
                name,a,b=status["missing"][0]
                result=observe(root,name,a,min(b,a+args.limit-1),status["basis"])
        elif args.action=="read":
            with state.short_lock(root/".protocol-state"):
                result=record_read(root,args.source,args.start,args.end,args.note,args.report,json.loads(args.findings),args.observation,args.basis)
        elif args.action=="reproduce":
            result=reproduce(root,args.id,args.input,args.expect,command or args.command,args.bad_exit,args.bad_stdout,args.bad_stderr)
        elif args.action=="verify-fix":
            result=verify_fix(root,args.id,args.input,args.expect,command or args.command)
        else:
            result=build(root,command or args.command)
        print(json.dumps(result,ensure_ascii=False))
        return 0
    except (OSError,ValueError,TypeError,KeyError,zipfile.BadZipFile,subprocess.SubprocessError) as err:
        print(json.dumps({"status":"UNVERIFIABLE","reason":str(err)},ensure_ascii=False))
        return 2

if __name__=="__main__":
    raise SystemExit(main())
