"""Offline acceptance cases for the installed package. Operates only in an isolated temporary tree."""
import argparse
import concurrent.futures
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import accept
import approval_subject
import audit_gate
import check_pending
import rule_lock
import task_guard
from protocol_lib import business, intake, render, state

PACKAGE = Path(__file__).resolve().parents[1]
PY = [sys.executable,"-B","-X","utf8"]


class Suite:
    def __init__(self, base):
        self.base=base
        self.results=[]

    def case(self,name,expected,fn,observation):
        try:
            actual=fn()
            ok=actual==expected
        except Exception as exc:
            actual=f"{type(exc).__name__}: {exc}"
            ok=False
        self.results.append({"id":name,"assertion":observation,"expected":expected,"actual":actual,"pass":ok})

    def cli(self,script,root,*opts,stdin=None):
        return subprocess.run([*PY,str(PACKAGE/"scripts"/(script+".py")),"--root",str(root),*map(str,opts)],
                              input=stdin,capture_output=True,encoding="utf-8",errors="strict",timeout=90)

    def task(self,name):
        root=self.base/name
        root.mkdir()
        (root/"交付物").mkdir()
        return root

    def check(self,root,id,kind,exp):
        contract={"task_id":root.name,"revision":"1","required":[{"id":id,"check":kind,"expect":exp}]}
        dump(root/"CONTRACT.json",contract)
        return accept.evaluate_run(root,root/"CONTRACT.json",root/"交付物",root/"验收")["status"]


def dump(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    state.atomic_file(path,state.canonical(data))


def write(path,text):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(text,encoding="utf-8",newline="\n")


def denied(fn):
    try:
        fn()
    except (ValueError,KeyError,OSError):
        return True
    return False


def browser_case(s, root, spec, name, expected, check_ratio=False):
    status = s.check(root, "D-01", "contrast", spec)
    detail = state.latest(root/"验收")["results"][0]
    evidence=detail.get("evidence",{})
    samples=evidence.get("samples") or []
    ratio=samples[0].get("ratio") if samples and isinstance(samples[0],dict) else None
    missing=status=="UNVERIFIABLE" and evidence.get("reason_code")=="browser_unavailable"
    if missing:
        queries=[(name,expected)]
        if check_ratio:
            queries.append(("D3-ratio",2.323))
        for ident,want in queries:
            s.results.append({"id":ident,"assertion":"渲染目标需要实测样本","expected":want,
                              "actual":"UNVERIFIABLE","reason":detail["reason"],"pass":None})
        return
    s.case(name,expected,lambda:status,"本地浏览器实测，按目标段落验收"+("。"+detail["reason"] if status=="UNVERIFIABLE" else ""))
    if check_ratio:
        s.case("D3-ratio",2.323,lambda:round(ratio,3) if ratio is not None else "缺有效样本","目标段落最差比值")


def summarize(results, allow_missing_browser):
    unknown = [r["id"] for r in results if r["pass"] is None]
    failed = [r["id"] for r in results if r["pass"] is False]
    passed = sum(r["pass"] is True for r in results)
    if len(results)!=107 or len({r['id'] for r in results})!=107:
        failed.append('legacy-case-count')
    permitted = allow_missing_browser and set(unknown)<= {"D3","D3-ratio","D-browser-positive"}
    rc = 1 if failed else 2 if unknown and not permitted else 0
    return {"scope":"匿名离线夹具，真实宿主试次另计","python":sys.version.split()[0],"count":len(results),
            "pass":passed,"evaluated":len(results)-len(unknown),"failed":failed,"unverifiable":unknown,
            "allow_missing_browser":allow_missing_browser,"exit":rc,"cases":results}


def business_cases(s):
    root=s.base/"office"
    shutil.copytree(PACKAGE/"examples/office-reconciliation",root)
    art=root/"交付物"
    rep=art/"对账单.md"
    original=rep.read_text("utf-8")
    def run():
        return json.loads(s.cli("accept",root,"--json").stdout)["status"]
    s.case("O1","PASS",run,"默认报表读者字段与已确认流水 105 一致")
    for name,line,expected in [("O2","应付合计：135.00 元","REJECT"),
                               ("O3","上月合计：105.00 元\n本月应付合计：135.00 元","REJECT"),
                               ("O4","上月合计：95.00 元\n本月应付合计：105.00 元","PASS")]:
        write(rep,line)
        s.case(name,expected,run,line)
    write(rep,original)
    s.case("O5","PASS",run,"恢复收件人所见金额")
    strict=json.loads(s.cli("accept",root,"--require-frozen","--json").stdout)
    s.case("F1",["UNVERIFIABLE","UNVERIFIABLE",True],
           lambda:[strict["status"],state.latest(root/"验收")["status"],strict["run_id"]==state.latest(root/"验收")["run_id"]],
           "本次缺合同冻结，当前展示与新运行一致")
    s.case("F2",2,lambda:s.cli("accept",root,"--require-lock").returncode,"普通候选缺独立规则批准")
    s.case("L1",2,lambda:s.cli("rule_lock",PACKAGE,"--verify","--strict").returncode,"无接收方签名的规则锁严格待核")
    s.case("O6","PASS",run,"重新业务验收")
    s.case("G1",0,lambda:s.cli("check_pending",root,"--release","--json").returncode,"随包官方索引走通候选读取")
    backlog=root/"PENDING.md";saved=backlog.read_text("utf-8")
    write(backlog,saved+"\n- [x] AUDIT-01 全量要求（证据：早期日志）\n")
    s.case("G-unmapped",2,lambda:s.cli("check_pending",root,"--release").returncode,"批次合同漏掉全量要求，即使勾选也不接收")
    write(backlog,saved)
    old=state.latest(root/"验收")["run_id"]
    run()
    s.case("G2",2,lambda:s.cli("check_pending",root,"--release","--run-id",old).returncode,"历史运行号不能用于当前签收")
    write(rep,original+"新增文字")
    s.case("F-changed-art",2,lambda:s.cli("check_pending",root,"--release").returncode,"工件字节改变后旧回执失效")
    art.rename(root/"held")
    s.case("F-missing-art",[2,2],lambda:[s.cli("accept",root).returncode,s.cli("check_pending",root,"--release").returncode],"整个工件目录丢失")
    (root/"held").rename(art)
    write(rep,original)
    run()
    cont=state.read_json(root/"CONTRACT.json")
    dump(root/"CONTRACT.json",dict(cont,required_ids=["wrong"]))
    s.case("F-required-conflict",2,lambda:s.cli("accept",root).returncode,"两份必需 ID 集合冲突")
    dump(root/"CONTRACT.json",cont)
    state.start(root/"验收")
    s.case("F-interrupted",True,lambda:denied(lambda:state.latest(root/"验收")),"最新状态 RUNNING 时过往 PASS 不生效")
    older=state.start(root/"验收")
    newer=state.start(root/"验收")
    newer.update(status="REJECT",reason="最新")
    older.update(status="PASS",reason="迟到")
    s.case("F-concurrent",[True,False,"REJECT"],lambda:[state.finish(root/"验收",newer),state.finish(root/"验收",older),state.latest(root/"验收")["status"]],"先发后到运行不能覆盖较新尝试")
    general=s.task("cli"); code=general/"交付物"/"net.py"
    for name,body,opts,want in [
        ("E1","print(70)",{"expect_stdout_contains":"70"},"PASS"),
        ("E2","print(100)",{"expect_stdout_contains":"70"},"REJECT"),
        ("E3","print(170)",{"expect_stdout_contains":"70"},"REJECT"),
        ("E-stderr","import sys\nprint(170)\nprint(70,file=sys.stderr)",{"stdout_exact":"70"},"REJECT"),
        ("E-json","print('{\"net\":70}')",{"stdout_json":{"path":"net","equals":70}},"PASS"),
        ("E-json-type","print('{\"net\":\"70\"}')",{"stdout_json":{"path":"net","equals":70}},"REJECT")]:
        write(code,body+"\n")
        s.case(name,want,lambda:s.check(general,"E-01","tests_pass",dict(command=["python","-B","net.py"],**opts)),f"入口 stdout，合同 {opts}")
    drawing=s.task("design"); area=drawing/"交付物"
    css=area/"style.css"
    for id,color,res in [("D1","#000","PASS"),("D2","#aaa","REJECT")]:
        write(css,f"body {{color:{color};background:#fff;}}")
        s.case(id,res,lambda:s.check(drawing,"D-01","contrast",{"file":"style.css"}),"单一静态色样的阶段验收")
    write(css,"body {color:#000;background:#fff;} p {color:#aaa;}")
    s.case("D3-only-css","UNVERIFIABLE",lambda:s.check(drawing,"D-01","contrast",{"file":"style.css"}),"只有层叠 CSS 时须补页面")
    html=area/"screen.html"
    write(html,'<!doctype html><html><head><link rel="stylesheet" href="style.css"></head><body><p>Current total</p></body></html>')
    spec={"file":"screen.html","targets":["p"]}
    browser_case(s,drawing,spec,"D3","REJECT",check_ratio=True)
    write(css,"body {color:#000;background:#fff;} p {color:#000;}")
    browser_case(s,drawing,spec,"D-browser-positive","PASS")
    write(html,"<html><body><script>1</script><p>dynamic</p></body></html>")
    s.case("D-dynamic","UNVERIFIABLE",lambda:s.check(drawing,"D-01","contrast",spec),"动态应用须独立运行核验")
    research=s.task("research"); a=research/"交付物"
    write(a/"原件.md","本月读数 7")
    exp={"pairs":[{"source":"原件.md","claim":"报告.md","source_regex":r"读数 (\d+)","claim_regex":r"读数 (\d+)"}]}
    for ident,txt,want in [("R1","本月读数 7","PASS"),("R2","本月读数 9","REJECT"),("R3","上月读数 7，本月读数 9","REJECT")]:
        write(a/"报告.md",txt)
        s.case(ident,want,lambda:s.check(research,"R-01","values_match",exp),txt)
    write(a/"副本.md","本月读数 7")
    write(a/"结论.md","- 本月读数是 7 [S1] [S2]\n[S1] 原件.md\n[S2] 副本.md")
    s.case("R-copy","REJECT",lambda:s.check(research,"R-02","claims_sourced",{"min_roots":2}),"同内容两个文件不增加独立根")
    s.case("X1","REJECT",lambda:s.check(research,"X-01","files_present",{"files":["x.txt"]}),"缺实体文件")
    write(a/"x.txt","待补正文")
    s.case("X2","PASS",lambda:s.check(research,"X-01","files_present",{"files":["x.txt"]}),"仅齐备项满足，未签业务内容")
    proj=s.task("project"); a=proj/"交付物"
    mile={"file":"milestones.json","count":1,"ids":["M1"]}
    s.case("P1","UNVERIFIABLE",lambda:s.check(proj,"P-01","milestones",mile),"里程碑文件缺失")
    dump(a/"milestones.json",[{"id":"M1","status":"待复核"}])
    s.case("P2","REJECT",lambda:s.check(proj,"P-01","milestones",mile),"没有指定里程碑的批准")
    # Actual OOXML parts, including a reader-visible paragraph and a named cell.
    wd=art/"report.docx"
    with zipfile.ZipFile(wd,"w") as z:
        z.writestr("word/document.xml",f'<w:document xmlns:w="{business.WORD[1:-1]}"><w:body><w:p><w:r><w:t>上月应付：95 元</w:t></w:r></w:p><w:p><w:r><w:t>本月应付：105 元</w:t></w:r></w:p></w:body></w:document>')
    s.case("O-docx","105",lambda:str(business.tagged_amount(wd,{"label":"应付","period_label":"本月"})),"Word 正文唯一期间字段")
    book=art/"report.xlsx"
    with zipfile.ZipFile(book,"w") as z:
        z.writestr("xl/workbook.xml",f'<workbook xmlns="{business.SHEET[1:-1]}" xmlns:r="{business.RID[1:].split("}")[0]}"><sheets><sheet name="本月" r:id="id1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels",'<Relationships><Relationship Id="id1" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml",f'<worksheet xmlns="{business.SHEET[1:-1]}"><sheetData><row><c r="A1"><v>95</v></c><c r="B1"><v>105</v></c><c r="C1"><f>B1</f><v>105</v></c></row></sheetData></worksheet>')
    s.case("O-xlsx","105",lambda:str(business.tagged_amount(book,{"sheet":"本月","cell":"B1"})),"按工作表和目标单元格核数")
    s.case("O-formula",True,lambda:denied(lambda:business.sheet_value(book,"本月","C1")),"未经重算的缓存不签收")
    write(art/"scoped.csv","金额,状态,月份,币种\n100,已确认,12,CNY\n-5.01,已确认,12,CNY\n1000,已确认,11,CNY\n90,已确认,12,USD\n7,待确认,12,CNY\n")
    write(art/"report.md","上月应付：1000.00 元\n本月应付：94.99 元")
    s.case("O-refund","PASS",lambda:business.ledger({"expect":{"file":"scoped.csv","where":{"月份":"12","币种":"CNY"},"minor_units":2,"total":"94.99","period_label":"本月","deliverable":"report.md"}},art)[0],"按月份币种与确认状态排除，保留负数退款")


def flow_cases(s):
    root=s.base/"daily";root.mkdir()
    write(root/"PENDING.md","- [ ] **AUDIT-01 核查**\n  - 证据：已有审阅记录\n- [ ] **P0-02 等用户**\n")
    init=["--init","daily","--daily","--setup-wb-hooks"]
    s.case("W-init",0,lambda:s.cli("task_guard",root,*init).returncode,"真实 CLI 合并两个项目级 hooks")
    settings=root/".codebuddy/settings.local.json"
    data=state.read_json(settings);data["independent"]={"keep":True};dump(settings,data)
    once=state.file_sha(settings)
    s.case("W-init-idempotent",[0,True],lambda:[s.cli("task_guard",root,*init).returncode,state.file_sha(settings)==once],"再次接入保留无关配置和两个既有钩子")
    def deliver(prompt,sid="first",gen="1"):
        return task_guard.hook(root,{"hook_event_name":"UserPromptSubmit","prompt":prompt,"session_id":sid,"generation_id":gen,"cwd":str(root)},2)
    def count():
        return len(check_pending.parse_items((root/"PENDING.md").read_text("utf-8")))
    def stop(sid="first",gen=None):
        return task_guard.hook(root,{"hook_event_name":"Stop","session_id":sid,"generation_id":gen,"cwd":str(root)},2)
    note="把昨天生成的账单按项目拆开，顺便加一张退款汇总。"
    deliver(note)
    flow=state.read_json(root/"TASK_FLOW.json")
    ev=next((root/".protocol-state/intake").glob("*.json"));first=state.read_json(ev)["item_id"]
    s.case("W18-natural",[3,True,2],lambda:[count(),first in flow["required"],len(flow["criteria"][first])],"普通派单无需 pending，两项显式交付均记入")
    deliver(note)
    s.case("W18-replay",3,count,"同一 generation 重送仅一项")
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _:deliver("请复核明细",gen="same"),range(4)))
    s.case("W18-concurrent",4,count,"并发重复投递只入一次")
    deliver(note,gen="new")
    s.case("W18-distinct",5,count,"不同 generation 相同文字保留新指派")
    deliver("再加一个按月份导出的版本",sid="tomorrow",gen="day2")
    s.case("W18-cross-session",[6,True,False],lambda:[count(),stop("first","1")["continue"],stop("tomorrow","continued-generation")["continue"]],"跨会话接续，旧会话 Stop 不接管，续跑的新 generation 仍受检查")
    deliver(note,sid="first",gen="1")
    s.case("W18-late-replay","tomorrow",lambda:state.read_json(root/"TASK_FLOW.json")["driver_session"],"迟到重送不能夺回项目")
    deliver("这个项目现在进度怎么样？",sid="tomorrow",gen="status")
    s.case("W18-status",6,count,"状态问答零新事项")
    deliver("先暂停，明天继续",sid="tomorrow",gen="pause")
    s.case("W18-pause","WAIT",lambda:task_guard.decision(root)["decision"],"明确暂停独立于可做项")
    deliver("继续",sid="tomorrow",gen="resume")
    deliver("先暂停，明天继续",sid="tomorrow",gen="pause")
    s.case("W18-resume","CONTINUE",lambda:task_guard.decision(root)["decision"],"恢复后重送旧暂停不逆转新状态")
    tri=intake.submit(root,"昨天那张表第三列是含税的","tomorrow","context2")["item_id"]
    intake.resolve(root,tri,"context",None,"作为计算口径原件")
    s.case("W18-triage",True,lambda:next(r for r in check_pending.parse_items((root/"PENDING.md").read_text("utf-8")) if r["id"]==tri)["done"],"无关键词的资料待分流，有依据才关闭")
    text=(root/"PENDING.md").read_text("utf-8").replace("[ ] **AUDIT-01","[x] **AUDIT-01")
    write(root/"PENDING.md",text)
    rev=intake.submit(root,"修订原任务，必须包括退款","tomorrow","revision")["item_id"]
    intake.resolve(root,rev,"revision","AUDIT-01","按退款口径复验")
    s.case("W18-revision",False,lambda:next(r for r in check_pending.parse_items((root/"PENDING.md").read_text("utf-8")) if r["id"]=="AUDIT-01")["done"],"修订关联并重新打开原事项")
    lost=intake.submit(root,"再生成按部门的摘要","tomorrow","crash")["item_id"]
    text=(root/"PENDING.md").read_text("utf-8")
    write(root/"PENDING.md","\n".join(v for v in text.splitlines() if lost not in v)+"\n")
    flow=state.read_json(root/"TASK_FLOW.json");flow["required"].remove(lost);dump(root/"TASK_FLOW.json",flow)
    intake.submit(root,"再生成按部门的摘要","tomorrow","crash")
    s.case("W18-crash",[1,1],lambda:[sum(r["id"]==lost for r in check_pending.parse_items((root/"PENDING.md").read_text("utf-8"))),state.read_json(root/"TASK_FLOW.json")["required"].count(lost)],"事件落盘后中断，重放补齐队列及状态")
    s.case("W18-ambiguous-id",True,lambda:intake.submit(root,note,"tomorrow",None)["item_id"]!=intake.submit(root,note,"tomorrow",None)["item_id"],"无消息 ID 的两次投递保留待分流，避免吞掉真实派单")
    guard=s.base/"guard";guard.mkdir()
    ids=["P0-02","P0-03","P0-04","P2-04","AUDIT-01"]
    write(guard/"PENDING.md","\n".join(f"- [ ] **{i} 待做**\n  - 证据：匿名范围" for i in ids))
    s.cli("task_guard",guard,"--init","w17","--session-id","main")
    flow=state.read_json(guard/"TASK_FLOW.json")
    flow["blocked"]={i:{"kind":"user_presence","evidence":"需现场输入","reason":"等在场","resume_when":"到场"} for i in ids[:-1]}
    flow["progress"]={"AUDIT-01":{"file":"review.md"}};dump(guard/"TASK_FLOW.json",flow)
    dec=task_guard.decision(guard)
    event={"hook_event_name":"Stop","session_id":"main","cwd":str(guard)}
    def call():
        r=s.cli("task_guard",guard,"--hook",stdin=json.dumps(event))
        return json.loads(r.stdout)["continue"]
    s.case("W17",[4,"AUDIT-01",False],lambda:[len(dec["waiting"]),dec["next_id"],call()],"四项等人，一项可读，真正的钩子标准输入阻止当轮结束")
    s.case("W17-no-progress",[False,False],lambda:[call(),call()],"无新增业务证据时切换到诊断续跑，不能仅凭次数放行停止")
    write(guard/"review.md","已核第一个实际区段")
    s.case("W17-progress",False,call,"业务证据变化后继续")
    s.case("W17-wrong-directory",True,lambda:task_guard.hook(guard,dict(event,cwd=str(root)),2)["continue"],"其他项目没有接管当前会话")
    s.case("W17-user-cancel",True,lambda:task_guard.hook(guard,dict(event,stop_reason="user_cancel"),2)["continue"],"宿主明确用户中断得到尊重")
    write(guard/"PENDING.md","- [ ] **AUDIT-01 范围**")
    s.case("W17-missing-row",[False,False,True],lambda:[call(),call(),call()],"删除原始事项触发诊断续跑，有限升级且不签完成")


def audit_cases(s):
    mod=importlib.util.spec_from_file_location("setup_demo",PACKAGE/"examples/audit-release/setup_demo.py")
    fixture=importlib.util.module_from_spec(mod);mod.loader.exec_module(fixture)
    root=fixture.make(s.base/"audit")
    def review(root,name,a,b,note,report,findings,basis="current"):
        proof=audit_gate.observe(root,name,a,b,basis)
        return audit_gate.record_read(root,name,a,b,note,report,findings,proof["observation"],basis)
    original=(root/"episodes.py").read_text("utf-8").splitlines()
    write(root/"episodes.py","\n".join(original+["# synthetic coverage line "+str(i) for i in range(len(original)+1,301)])+"\n")
    write(root/"store.py","\n".join("# synthetic section "+str(i) for i in range(1,1320))+"\n")
    scope=state.read_json(root/"AUDIT_SCOPE.json")
    scope["sources"]["store.py"]=[[1200,1317]]
    scope["package"]["members"]["store.py"]="store.py"
    dump(root/"AUDIT_SCOPE.json",scope)
    pkg=(root/"package_demo.py").read_text("utf-8").replace('("sender.py","episodes.py")','("sender.py","episodes.py","store.py")')
    write(root/"package_demo.py",pkg)
    s.cli("task_guard",root,"--init","audit-demo","--daily","--setup-wb-hooks")
    audit_gate.attach(root,"AUDIT_SCOPE.json")
    intake.submit(root,"完整逐段审核，再修复所有问题并出最终包","field","one")
    text=(root/"PENDING.md").read_text("utf-8").replace("[ ]","[x]")
    write(root/"PENDING.md",text)
    write(root/"review.md","已核资格函数与返回值。\n已核两端账本条目。\n部分发送后把已发前缀也退回。\n修复只返回剩余后缀，错误输入留待上层校验。\n")
    review(root,"episodes.py",1,210,"已核资格函数与返回值。","review.md",{})
    saved_source=(root/"episodes.py").read_bytes()
    (root/"episodes.py").write_bytes(b"".join(saved_source.splitlines(keepends=True)[:210]))
    s.case("W19-deleted-tail",True,lambda:["episodes.py",211,300] in audit_gate.verdict(root)["baseline_missing"],"源文件缩短仍保留原始待审尾段")
    (root/"episodes.py").write_bytes(saved_source)
    s.case("W19-no-read",True,lambda:denied(lambda:audit_gate.record_read(root,"episodes.py",211,300,"已核资格函数与返回值。","review.md",{})),"没有读取凭据的文字自报不能增加覆盖")
    for a,b in ((1200,1200),(1317,1317)):
        review(root,"store.py",a,b,"已核两端账本条目。","review.md",{})
    source_len=len((root/"sender.py").read_bytes().splitlines())
    review(root,"sender.py",1,source_len,"部分发送后把已发前缀也退回。","review.md",{"BUG-01":"部分投递会重复发送前缀"})
    dec=task_guard.decision(root)
    s.case("W19-range",[["episodes.py",211,300],["store.py",1201,1316]],lambda:audit_gate.verdict(root)["missing"],"缺段从冻结范围重算，遗漏尾段和中间段都检出")
    s.case("W19-checked",["CONTINUE","AUDIT-01"],lambda:[dec["decision"],dec["next_id"]],"全部打勾且已有旧包，仍须实际续读")
    event={"hook_event_name":"Stop","session_id":"field","cwd":str(root),"generation_id":"one"}
    def checkpoint():
        return task_guard.hook(root,event,1)["continue"]
    checkpoint()
    review(root,"episodes.py",1,210,"已核资格函数与返回值。","review.md",{})
    s.case("W19-no-fake-progress",[False,"CONTINUE_DIAGNOSIS"],lambda:[checkpoint(),state.read_json(root/".protocol-state"/("stop-"+state.sha(b"field")[:20]+".json"))["outcome"]],"重记相同区间不能假装进度；仍有缺段时诊断并续跑")
    s.case("W19-show",[211,212],lambda:[row[0] for row in json.loads(s.cli("audit_gate",root,"show","--limit","2").stdout)["lines"]],"真实读取未覆盖源码的下一段")
    cmd=["python","package_demo.py","{package}"]
    s.case("W19-early-build",2,lambda:s.cli("audit_gate",root,"build","--",*cmd).returncode,"尚有缺段，构建入口不执行")
    review(root,"episodes.py",211,300,"已核资格函数与返回值。","review.md",{})
    review(root,"store.py",1201,1316,"已核两端账本条目。","review.md",{})
    s.case("W19-new-finding","FIX",lambda:audit_gate.verdict(root)["stage"],"覆盖清零但新发现仍阻断最终包")
    args=["BUG-01","--input","sender.py","--input","verify_sender.py","--expect","partial delivery: 2 remaining","--","python","verify_sender.py"]
    s.case("W19-before-fix-test",1,lambda:subprocess.run([*PY,"verify_sender.py"],cwd=root,capture_output=True).returncode,"实际部分投递回归在旧业务入口先失败")
    s.case("W19-negative-record",0,lambda:s.cli("audit_gate",root,"reproduce","--bad-exit","1",*args).returncode,"记录修前同一回归入口的预期故障状态")
    s.case("W19-unmodified",2,lambda:s.cli("audit_gate",root,"verify-fix",*args).returncode,"旧源文件和一般冒烟不能关闭发现")
    write(root/"sender.py",(root/"sender.py").read_text("utf-8").replace("return messages","return messages[delivered:]"))
    s.case("W19-reread","READ",lambda:audit_gate.verdict(root)["stage"],"刚修的代码让原区间摘要失效")
    review(root,"sender.py",1,source_len,"修复只返回剩余后缀，错误输入留待上层校验。","review.md",{})
    s.case("W19-fixed",0,lambda:s.cli("audit_gate",root,"verify-fix",*args).returncode,"回归命令实际跑通，所改业务文件与测试输入被绑定")
    s.case("W19-old-zip",True,lambda:denied(lambda:audit_gate.build(root,["python","-c","import shutil,sys;shutil.copyfile('previous.zip',sys.argv[1])","{package}"])),"改旧包文件名无法冒充审核后新包")
    final=s.cli("audit_gate",root,"build","--",*cmd)
    s.case("W19-final",[0,"READY"],lambda:[final.returncode,audit_gate.verdict(root)["stage"]],"从正常构建入口重出 ZIP 且逐成员核对后才就绪")
    good_package=(root/"dist/reviewed.zip").read_bytes()
    write(root/"dist/reviewed.zip","changed bytes")
    s.case("W19-changed-zip","BUILD",lambda:audit_gate.verdict(root)["stage"],"发布物被替换后旧就绪状态失效")
    dump(root/"AUDIT_SCOPE.json",dict(scope,sources={"episodes.py":[[1,210]]}))
    s.case("W19-shrink",True,lambda:denied(lambda:audit_gate.verdict(root)),"缩窄原始区间导致范围摘要不符")
    dump(root/"AUDIT_SCOPE.json",scope)
    (root/"dist/reviewed.zip").write_bytes(good_package)
    closed=audit_gate.close(root)
    s.case("W19-close",True,lambda:"audit" not in state.read_json(root/"TASK_FLOW.json") and closed["package_sha256"]==state.file_sha(root/"dist/reviewed.zip"),"已证修订归档，长期项目可处理之后的新任务")
    new_scope=dict(scope,revision="2",package=dict(scope["package"],output="dist/next.zip",previous_sha256=closed["package_sha256"]))
    write(root/"internal-check.py","print(1)\n")
    new_scope["sources"]={**new_scope["sources"],"internal-check.py":[]}
    dump(root/"next-scope.json",new_scope)
    s.case("W19-undisclosed-source",True,lambda:denied(lambda:audit_gate.attach(root,"next-scope.json")),"受审文件缺交付映射且没有非交付理由时拒绝登记")
    new_scope["review_only"]={"internal-check.py":"内部验证程序，有阅读证据，单独执行，不进业务产品包"}
    dump(root/"next-scope.json",new_scope);audit_gate.attach(root,"next-scope.json")
    s.case("W19-next-revision","READ",lambda:audit_gate.verdict(root)["stage"],"后续审核用新的修订，旧阅读和旧包不作新凭据")


def process_cases(s):
    root=s.task("overlap")
    entry=root/"交付物"/"entry.py"
    write(entry,"import time\nfrom pathlib import Path\np=Path('..')/'first.started'\ntry:\n p.touch(exist_ok=False)\nexcept FileExistsError:\n print(170)\nelse:\n limit=time.monotonic()+20\n while not (p.parent/'resume.first').exists() and time.monotonic()<limit:\n  time.sleep(.025)\n print(70)\n")
    dump(root/"CONTRACT.json",{"task_id":"overlap","revision":"1","required":[{"id":"E-01","check":"tests_pass","expect":{"command":["python","-B","entry.py"],"stdout_exact":"70"}}]})
    first=subprocess.Popen([*PY,str(PACKAGE/"scripts/accept.py"),"--root",str(root),"--json"],
                           stdout=subprocess.PIPE,stderr=subprocess.PIPE,encoding="utf-8")
    until=time.monotonic()+10
    while not (root/"first.started").exists() and time.monotonic()<until:
        time.sleep(.03)
    try:
        if not (root/"first.started").is_file():
            raise ValueError("第一条验收进程未到达试验屏障")
        later=s.cli("accept",root,"--json")
    finally:
        write(root/"resume.first","continue")
        stdout,_=first.communicate(timeout=25)
    last=json.loads(later.stdout)
    s.case("F-real-overlap",[2,False,1,"REJECT",True],lambda:[first.returncode,json.loads(stdout)["current"],later.returncode,
           state.latest(root/"验收")["status"],state.latest(root/"验收")["run_id"]==last["run_id"]],"两个并行验收进程逆序完成时只接收较新结果")
    cmd="import os,sys;from pathlib import Path;sys.path.insert(0,sys.argv[1]);from protocol_lib import state;state.start(Path(sys.argv[2]));os._exit(9)"
    ended=subprocess.run([*PY,"-c",cmd,str(PACKAGE/"scripts"),str(root/"验收")])
    s.case("F-real-interrupt",[9,True],lambda:[ended.returncode,denied(lambda:state.latest(root/"验收"))],"新进程写入 RUNNING 后突然退出，读者拒用旧回执")
    write(entry,"print(70)\n")
    s.case("F-recovery",0,lambda:s.cli("accept",root).returncode,"中断后重新验收恢复本次可读状态")


def scope_and_evaluation(s):
    import prepack_check
    maintenance=s.base/"maintenance";maintenance.mkdir()
    write(maintenance/"SKILL.md",("x\n"*350))
    s.case("M27-350","PASS",lambda:prepack_check.check_size(maintenance)[0][0],"主文件恰好 350 行")
    write(maintenance/"SKILL.md",("x\n"*351))
    s.case("M27-351","FAIL",lambda:prepack_check.check_size(maintenance)[0][0],"多一行触发维护门禁")
    repo=s.task("scope")
    dest=repo/"交付物"/"ok.txt";write(dest,"baseline")
    exp={"mode":"snapshot","snapshot":str(s.base/"independent-snapshot.json"),"allowed":["交付物/ok.txt"]}
    base_contract={"task_id":"scope","revision":"1","required":[{"id":"E-01","check":"diff_scope","expect":exp}]}
    dump(repo/"CONTRACT.json",base_contract)
    mapping={p.relative_to(repo).as_posix():state.file_sha(p) for p in repo.rglob("*") if p.is_file()}
    dump(s.base/"independent-snapshot.json",mapping)
    write(dest,"within scope")
    s.case("SC1",0,lambda:s.cli("accept",repo).returncode,"独立快照无需 diff_stat，许可路径通过")
    hidden=repo/"验收"/"extra-business.txt";write(hidden,"outside")
    s.case("SC-unrelated",1,lambda:s.cli("accept",repo).returncode,"验收目录里的额外业务文件也须检查")
    gitroot=s.task("git");a=gitroot/"交付物"
    def git(*argv):
        return subprocess.run(["git","-C",str(gitroot),*argv],capture_output=True,encoding="utf-8",check=True).stdout.strip()
    git("init","-q");git("config","user.name","Fixture");git("config","user.email","fixture@example.invalid")
    write(a/"ok.txt","original");git("add",".");git("commit","-qm","base")
    base=git("rev-parse","HEAD");write(a/"ok.txt","allowed");git("add",".");git("commit","-qm","allowed")
    rules={"expect":{"mode":"git","base":base,"allowed":["交付物/ok.txt"]}}
    s.case("SC-git-positive","PASS",lambda:business.diff_scope(rules,a)[0],"已提交的允许路径变化")
    write(gitroot/"other.txt","outside");git("add",".");git("commit","-qm","outside")
    s.case("SC-committed","REJECT",lambda:business.diff_scope(rules,a)[0],"干净工作树包含冻结点之后的越界提交")
    git("revert","--no-edit","HEAD")
    s.case("SC-reverted-commit","REJECT",lambda:business.diff_scope(rules,a)[0],"中途越界提交后恢复旧字节，历史范围仍保留证据")
    newbase=git("rev-parse","HEAD");write(a/"ok.txt","stage");git("add",".");write(a/"ok.txt","allowed")
    staged={"expect":{"mode":"git","base":newbase,"allowed":["other.txt"]}}
    s.case("SC-staged","REJECT",lambda:business.diff_scope(staged,a)[0],"工作文件内容恢复后仍需检查暂存区的越界改动")
    study=s.base/"study";dump(study/"cases.json",{"cases":[{"id":"known","kind":"office"},{"id":"missing","kind":"office"}]})
    good={"passed":True,"judged_by":"receiver","raw_status":"PASS","task":"对账","input":"本期净额","model":"fixture","version":"1","duration_s":1}
    ra=study/"runs/a/result.json"
    dump(ra,{"config":"A","cases":{"known":good,"missing":dict(good,passed=None)}})
    s.case("EV1",0,lambda:s.cli("eval_report",study).returncode,"默认文字报告可读")
    def metrics():
        return json.loads(s.cli("eval_report",study,"--json").stdout)["metrics"]
    s.case("EV2",[1,1,1.0],lambda:[metrics()["A"]["cases_valid"],metrics()["A"]["by_kind"]["office"]["cases_valid"],metrics()["A"]["by_kind"]["office"]["success_rate"]],"总体与分类分母只纳入有效试次")
    dump(ra,{"config":"A","cases":{"known":{"passed":True,"judged_by":"fixture","raw_status":"PASS"}}})
    s.case("EV3",0,lambda:metrics()["A"]["cases_valid"],"关键输入缺失计无效")
    opts={"host":"fixture","build":"2","repeat":1,"mode":"Craft","fixture_sha256":"a"*64,"rubric_sha256":"b"*64,"setup_sha256":"c"*64}
    dump(ra,dict(opts,config="A",cases={"known":good}))
    dump(study/"runs/b/result.json",dict(opts,config="B",cases={"known":dict(good,input="上期净额")}))
    s.case("EV-unmatched",[0,False],lambda:[metrics()["_pairing"]["paired_cases"],metrics()["_pairing"]["effect_claim_allowed"]],"同 case ID 但输入不同不配对")
    dump(study/"runs/b/result.json",dict(opts,config="B",cases={"known":good}))
    s.case("EV-paired",1,lambda:metrics()["_pairing"]["paired_cases"],"同条件成对试次可描述比较")


def signatures(s):
    if not (PACKAGE/"RULES.lock.json").is_file():
        s.case("formal-fixture-setup",True,lambda:False,"请从解压后的候选 ZIP 运行正式签收夹具")
        return
    root=s.base/"formal"
    shutil.copytree(PACKAGE/"examples/office-reconciliation",root)
    keydir=s.base/"receiver";keydir.mkdir()
    key=keydir/"temporary";signers=keydir/"signers";approvals=keydir/"issued";approvals.mkdir()
    ssh=shutil.which("ssh-keygen")
    if not ssh:
        raise ValueError("未安装 ssh-keygen，正式路径待目标环境测试")
    subprocess.run([ssh,"-q","-t","ed25519","-N","","-f",str(key)],capture_output=True,check=True)
    write(signers,"test-receiver "+(Path(str(key)+".pub")).read_text("utf-8").strip()+"\n")
    os.environ.update(ERP_ALLOWED_SIGNERS=str(signers),ERP_APPROVER="test-receiver",ERP_APPROVAL_DIR=str(approvals))
    def sign(kind,mile=None):
        obj=approval_subject.subject_for(kind,root,mile)
        p=approvals/(kind+"-"+state.sha(state.canonical(obj))+".json")
        dump(p,obj)
        subprocess.run([ssh,"-Y","sign","-f",str(key),"-n","engineering-research-protocol-v1",str(p)],capture_output=True,check=True)
        return Path(str(p)+".sig")
    def strict():
        return s.cli("accept",root,"--require-lock","--require-frozen").returncode
    rsig=sign("rule-release")
    s.case("formal-missing-freeze",2,strict,"已批准规则仍须冻结此任务合同")
    fsig=sign("contract-freeze")
    s.case("formal-prepared",0,strict,"使用隔离测试公钥核规则和合同并测成品")
    rid=state.latest(root/"验收")["run_id"]
    def release():
        return s.cli("check_pending",root,"--release","--formal","--run-id",rid).returncode
    s.case("formal-no-user-sign",2,release,"缺当次独立接收批准")
    sign("acceptance")
    s.case("formal-positive",0,release,"隔离接收方签正式对象，绑定运行号/合同/工件/规则")
    rsig.rename(keydir/"held-rules.sig")
    s.case("formal-rules-revoked",2,release,"撤走规则批准后不得沿用之前严格 PASS")
    (keydir/"held-rules.sig").rename(rsig)
    fsig.rename(keydir/"held-freeze.sig")
    s.case("formal-freeze-revoked",2,release,"撤走合同冻结后正式读取须复核")
    (keydir/"held-freeze.sig").rename(fsig)
    cont={"task_id":"milestone-demo","revision":"2","required":[{"id":"P-01","check":"milestones","expect":{"file":"milestones.json","ids":["M1"],"count":1}}]}
    dump(root/"CONTRACT.json",cont)
    dump(root/"交付物/milestones.json",[{"id":"M1","evidence":"proof.txt","verified_by":"test-receiver"}]);write(root/"交付物/proof.txt","signed revision")
    sign("milestone","M1")
    s.case("P-signed",0,lambda:s.cli("accept",root).returncode,"独立签名核对实际里程碑工件")
    write(root/"交付物/proof.txt","changed")
    s.case("P-replaced",2,lambda:s.cli("accept",root).returncode,"里程碑工件被替换需重新批准")


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--out",type=Path)
    cli.add_argument("--self-test",action="store_true")
    cli.add_argument("--allow-missing-browser",action="store_true",help="单列未取到样本的三个浏览器断言，其余项仍须全过")
    args=cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="erp-regression-",ignore_cleanup_errors=True) as td:
        root=Path(td).resolve()
        home=root/"trial-home";(home/"Desktop").mkdir(parents=True)
        temp=root/"runtime";temp.mkdir()
        env=dict(HOME=str(home),USERPROFILE=str(home),CODEX_HOME=str(home/".codex"),DSH_HOME=str(home/".dsh"),
                 TEMP=str(temp),TMP=str(temp),TMPDIR=str(temp),PYTHONDONTWRITEBYTECODE="1",PYTHONUTF8="1",PYTHONIOENCODING="utf-8",
                 AGENT_ARCHIVE_ROOT=str(home/"archive"))
        os.environ.update(env)
        for k in ("ERP_ALLOWED_SIGNERS","ERP_APPROVER","ERP_APPROVAL_DIR"):
            os.environ.pop(k,None)
        suite=Suite(root)
        for group in (business_cases,flow_cases,audit_cases,process_cases,scope_and_evaluation,signatures):
            try:
                group(suite)
            except Exception as ex:
                suite.case(group.__name__+"-unexpected","completed",lambda:str(ex),"测试组运行异常")
        report=summarize(suite.results,args.allow_missing_browser)
        if args.out:
            with args.out.open("x",encoding="utf-8") as f:
                json.dump(report,f,ensure_ascii=False,indent=2)
        for r in suite.results:
            if r["pass"] is None:
                print("[UNVERIFIABLE]",r["id"],r["reason"])
            elif not r["pass"]:
                print("[FAIL]",r["id"],"expected",r["expected"],"actual",r["actual"])
        print(f"offline {report['pass']}/{report['evaluated']}, total {report['count']}, "
              f"UNVERIFIABLE {len(report['unverifiable'])}, failed {report['failed']}")
        return report['exit']

if __name__=="__main__":
    raise SystemExit(main())
