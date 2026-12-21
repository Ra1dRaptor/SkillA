#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""待办池检查：`PENDING.md` 剩余项是否为 0 —— 两种模式。

模式 1 · 统计（legacy，向后兼容）
    python check_pending.py --root <项目根>
    只数 `- [ ]` / `- [x]`。这是「工作指引」级别的判据，用于日常推进与汇报。

模式 2 · 发布（release，对应 Codex S02/S16）
    python check_pending.py --root . --release --contract CONTRACT.json --verifications VERIFY.json
    这条路才允许出具「完工回执」。它不看勾选，看**独立合同要求的 ID 集 + 每项的验证结果**。

为什么必须分两种（S02 原文）：
    本轮五线各一对「齐全与有错」工件，原检查器十次均退出 0。
    勾选只证明「执行端认为做完了」，不证明「业务结果对」。所以发布模式要：
      · 必需 ID 集来自冻结合同，不由执行端现写
      · 每项要有验证结果，且验证回执必须是 PASS
      · 缺项 / ID 重复 / 只剩表头 / 消项（直接删除而非勾选）各给具体失败原因
      · 明确授权的空任务才允许空合同

退出码：0 可出完工回执 / 1 不可 / 2 缺输入无法判定
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

from protocol_lib import checklist, state
import rule_lock

ITEM_RE = re.compile(r"^\s*[-*+]\s*\[(?P<mark>[ xX])\]\s*(?P<body>.*)$")
PRIO_RE = re.compile(r"\bP(?P<n>[0-2])\b")
# 池项 ID：P0-01 / P1-12 / S-03 这类；取每行第一段形如 ID 的 token
# B2：审核反例 G02——示例用 O-01/O-02，旧正则只认 P0/S/F/G 前缀，导致发布端解析不到。
# 统一为「1–3 个字母 + 连字符 + 数字」，并保留 P001 这类无连字符写法。
ID_RE = re.compile(r"(?<![A-Za-z0-9_-])([A-Za-z][A-Za-z0-9_]*(?:-[A-Za-z0-9_]+)*-\d+|[Pp]\d{3,})(?![A-Za-z0-9_-])")
HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s")


# ------------------------------------------------------------ 统计模式（legacy）

# ---- 环境门槛：本仓库脚本使用 Path.write_text(newline=...)，需 Python 3.10+ ----
if sys.version_info < (3, 10):
    sys.stderr.write(
        "需要 Python 3.10 或更高版本（当前 %d.%d）。"
        "旧版本不支持 write_text(newline=)，会静默写坏换行。\n"
        % (sys.version_info[0], sys.version_info[1]))
    raise SystemExit(3)

def parse(text: str) -> dict:
    opened, done, no_evidence = [], [], []
    for row in parse_items(text):
        pm=PRIO_RE.search(row["text"])
        item={"prio":f"P{pm['n']}" if pm else "P?", "text":row["text"]}
        if row["done"]:
            done.append(item)
            if not row["has_evidence"]:
                no_evidence.append(item)
        else:
            opened.append(item)
    return {"open":opened,"done":done,"done_without_evidence":no_evidence}


def summarize(st: dict) -> dict:
    def count(items, prio):
        return sum(1 for i in items if i["prio"] == prio)

    return {
        "remaining": len(st["open"]),
        "done": len(st["done"]),
        "p0": count(st["open"], "P0"),
        "p1": count(st["open"], "P1"),
        "p2": count(st["open"], "P2"),
        "unprioritized": count(st["open"], "P?"),
        "done_without_evidence": len(st["done_without_evidence"]),
    }


def check(root: Path) -> tuple:
    f = root / "PENDING.md"
    if not f.exists():
        return 2, {"error": "PENDING.md 不存在", "hint": "先建池，再谈全量完成"}
    st = parse(f.read_text(encoding="utf-8-sig"))
    s = summarize(st)
    s["open_items"] = [f"{i['prio']} {i['text'][:80]}" for i in st["open"]]
    s["done_without_evidence_items"] = [f"{i['prio']} {i['text'][:80]}" for i in st["done_without_evidence"]]
    code = 0 if s["remaining"] == 0 and not s["done_without_evidence"] else 1
    return code, s


# ------------------------------------------------------------ 发布模式（release）
def parse_items(text):
    items=[]
    fenced=False
    for lineno,line in enumerate(text.splitlines(),1):
        if line.lstrip().startswith((chr(96)*3,"~~~")):
            fenced=not fenced
            continue
        if fenced or line.lstrip().startswith(">"):
            continue
        m=ITEM_RE.match(line)
        if m:
            body=m["body"].strip()
            idm=ID_RE.search(body)
            items.append({"line":lineno,"id":idm[1] if idm else None,"done":m["mark"].lower()=="x",
                          "text":body,"notes":[],"has_evidence":False})
        elif items and line[:1].isspace():
            items[-1]["notes"].append(line.strip())
    for row in items:
        all_text="\n".join([row["text"],*row["notes"]])
        proof=re.search(r"(?:证据|实测|关闭依据|验收记录|evidence)[：:][ \t]*([^\n）)]+)",all_text,re.I)
        value=proof[1].strip(" \t`*") if proof else ""
        row["has_evidence"]=bool(value and not checklist.EMPTY.fullmatch(value))
        if not proof:
            row["has_evidence"]=bool(re.search(r"(?:见|写入|依据)[ \t]*`?[ \t]*(?:docs/|reports/|evidence/|验收/)\S+",all_text))
    return items


def _load_json(p: Path):
    if not p.exists():
        return None, f"文件不存在：{p}"
    try:
        return json.loads(p.read_text(encoding="utf-8")), None
    except json.JSONDecodeError as e:
        return None, f"{p.name} 不是合法 JSON：{e}"


def _fp_artifacts(art):
    return state.inventory(art)


def _fp_contract(contract):
    return state.sha(state.canonical(contract))






def release_check(root, contract_path, verify_path=None, formal=False, run_id=None, out=None, artifacts=None, explicit_verify=False):
    from accept import load_contract, formal_quality
    directory=Path(out).resolve() if out else root/"验收"
    art=Path(artifacts).resolve() if artifacts else root/"交付物"
    try:
        c,err=load_contract(contract_path)
        if err:
            raise ValueError(err)
        flow=None
        from task_guard import pending_reviews
        waves=pending_reviews(root)
        if waves:
            return 1,{"error":"尚有子任务或父级复核未关闭","open_waves":waves}
        if (root/"TASK_FLOW.json").is_file():
            flow=state.read_json(root/"TASK_FLOW.json")
            if flow.get("checklists"):
                rc,detail=checklist.check(root,all_active=True)
                if rc:
                    return rc,detail
            for closed in flow.get("closed_audits",[]):
                saved=state.read_json(root/".protocol-state"/"audit"/"closed"/(closed["scope_sha"]+".json"))
                if saved.get("result")!=closed or state.file_sha(state.runtime_file(root,closed["output"]))!=closed["package_sha256"]:
                    raise ValueError("已关闭审核的最终包或修订回执已变更")
            from task_guard import decision
            if decision(root)["decision"]!="VERIFY":
                raise ValueError("项目仍有可执行事项、暂停或尚未完成审核/修复/最终包门禁")
        receipt=state.latest(directory)
        if run_id and receipt.get("run_id")!=run_id:
            raise ValueError("当前运行与请求运行号不一致")
        if receipt["status"]!="PASS":
            return (1 if receipt["status"]=="REJECT" else 2),{"error":receipt["status"],"reason":receipt.get("reason")}
        ids=[i["id"] for i in c["required"]]
        items=parse_items((root/"PENDING.md").read_text("utf-8-sig"))
        by_id={i["id"]:i for i in items}
        pending_ids=[]
        for req in c["required"]:
            linked=req.get("pending_ids",[req["id"]])
            if not isinstance(linked,list) or not linked or not all(isinstance(v,str) and v for v in linked):
                raise ValueError("合同待办映射无效")
            pending_ids.extend(linked)
        missing=[i for i in pending_ids if i not in by_id]
        resolved=set((flow or {}).get("intake_resolutions",{}))
        unbound=(set(by_id)-resolved)-set(pending_ids)
        if unbound:
            raise ValueError("全量候选与正式签收须覆盖可执行待办，合同未映射："+", ".join(sorted(str(i) for i in unbound)))
        if flow and c["task_id"]!=flow["task_id"]:
            raise ValueError("业务合同与项目工作流的任务 ID 不同")
        failures=[i["text"] for i in items if not i["done"] or not i["id"] or not i["has_evidence"]]
        if missing or failures or len(by_id)!=len(items):
            return 1,{"error":"待办尚未完整关闭","absent":missing,"failures":failures,"required":len(ids),"closed":0}
        code_root=Path(__file__).resolve().parents[1]
        actual_rules=rule_lock.compute(code_root)["aggregate"]
        if (receipt.get("contract_sha256")!=_fp_contract(c) or receipt.get("artifacts_sha256")!=_fp_artifacts(art)
                or receipt.get("rules_sha256")!=actual_rules or receipt.get("task_id")!=c["task_id"]
                or Path(receipt["artifacts_root"]).resolve()!=art.resolve()):
            raise ValueError("本次合同、规则或工件字节与当前回执不一致")
        rows=receipt.get("results",[])
        if [r["id"] for r in rows]!=ids or any(r["status"]!="PASS" for r in rows):
            raise ValueError("当前运行未逐项通过冻结的必需集合")
        if verify_path and (explicit_verify or Path(verify_path).exists()):
            idx=state.read_json(verify_path)
            if idx.get("task_id")!=c["task_id"] or (idx.get("run_id") and idx["run_id"]!=receipt["run_id"]):
                raise ValueError("验证索引的任务或运行号不一致")
            indexed=idx.get("items")
            if not isinstance(indexed,dict) or set(indexed)!=set(ids):
                raise ValueError("验证索引与必需项集合不一致")
            for i in ids:
                rec=indexed[i]
                target=(root / rec.get("receipt","")).resolve()
                if rec.get("verified") is not True or target not in (directory/"CURRENT.json",directory/"CURRENT.md"):
                    raise ValueError("模板或历史索引须指向本次 CURRENT.json，请重验生成新索引")
        if formal:
            if not run_id or not receipt.get("frozen") or not receipt.get("rule_approved"):
                raise ValueError("正式签收需要指定运行号，并先执行规则批准与合同冻结双重核验")
            code,why,_=rule_lock.verify(code_root,True)
            if code:
                raise ValueError(why)
            frozen,why=state.approve(state.subject("contract-freeze",task_id=c["task_id"],revision=c["revision"],contract_sha256=_fp_contract(c)),root)
            if not frozen:
                raise ValueError(why)
            formal_quality(c,rows)
            approved,note=state.approve(state.subject("acceptance",task_id=c["task_id"],revision=c["revision"],
                                        run_id=run_id,contract_sha256=_fp_contract(c),artifacts_sha256=receipt["artifacts_sha256"],
                                        rules_sha256=actual_rules),root)
            if not approved:
                raise ValueError(note)
        if pending_reviews(root):
            raise ValueError("签收期间出现未复核的派遣")
        if state.latest(directory)["run_id"]!=receipt["run_id"]:
            raise ValueError("签收期间出现新运行")
        return 0,{"result":"独立接收方签收" if formal else "候选逐项核验齐备","level":"formal" if formal else "candidate",
                  "run_id":receipt["run_id"],"required":len(ids),"closed":len(ids),"failures":[]}
    except Exception as exc:
        return 2,{"error":"UNVERIFIABLE","reason":str(exc)}


# ------------------------------------------------------------ 渲染
def render(code: int, s: dict, path: Path | None = None) -> None:
    if code == 2:
        print(f"[UNVERIFIABLE] {s.get('error')}；{s.get('hint', '')}")
        if s.get("detail"):
            print(f"  细节：{s['detail']}")
        return
    head = f"待办池：{path}" if path else "待办池"
    print(head)
    print("-" * 48)
    print(f"剩余 {s['remaining']} 项（P0 {s['p0']} / P1 {s['p1']} / P2 {s['p2']} / 未分级 {s['unprioritized']}）")
    print(f"已关闭 {s['done']} 项" + (f"，其中 {s['done_without_evidence']} 项未写证据（不计为已关闭）" if s['done_without_evidence'] else ""))
    if s["done_without_evidence"]:
        print("证据不足的勾选需补可核依据，再做全量判断。")
    if s["remaining"]:
        print()
        print("未完成项：")
        for x in s["open_items"][:20]:
            print("  - " + x)
        if s["remaining"] > 20:
            print(f"  …其余 {s['remaining'] - 20} 项略（读文件看全量）")
        print()
        print("判定：剩余 > 0——**不得报全量完成，也不得结束回复**，继续做第一项。")
    elif not s["done_without_evidence"]:
        print()
        print("判定：剩余 0——统计口径清零。**这不等于业务完成**，"
              "出完工回执须走 --release 模式（合同 + 逐项验证回执）。")


def render_release(code,d):
    print(f"[{('PASS','REJECT','UNVERIFIABLE')[code]}] "+json.dumps(d,ensure_ascii=False))


# ------------------------------------------------------------ 自测
def self_test():
    from accept import evaluate_run
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        root=Path(td)
        art=root/"交付物"
        art.mkdir()
        (art/"文件").write_text("完整内容",encoding="utf-8")
        c={"task_id":"fixture","required":[{"id":"AUDIT-01","check":"files_present","expect":{"files":["文件"]}}]}
        cp=root/"CONTRACT.json"
        state.atomic_file(cp,state.canonical(c))
        pend=root/"PENDING.md"
        pend.write_text("- [x] AUDIT-01 证据：文件\n",encoding="utf-8")
        r=evaluate_run(root,cp,art,root/"验收")
        assert r["status"]=="PASS" and release_check(root,cp)[0]==0
        assert release_check(root,cp,formal=True,run_id=r["run_id"])[0]==2
        pend.write_text("- [ ] AUDIT-01 未核\n",encoding="utf-8")
        assert release_check(root,cp)[0]==1
        pend.write_text("- [x] AUDIT-01 证据：文件\n",encoding="utf-8")
        (art/"文件").write_text("另一份内容",encoding="utf-8")
        assert release_check(root,cp)[0]==2
    print("[PASS] 长 ID、当前回执、未闭项、工件变化与正式签核边界")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="待办池清零检查（统计 / 发布两种模式）")
    ap.add_argument("--root", help="项目根（含 PENDING.md）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--require-checklist",action="store_true",help="核当前派单独立要求、依赖和实体证据")
    ap.add_argument("--intake-id",help="明确要核对的 IN-… 指派，默认最近业务派单")
    ap.add_argument("--before-work",action="store_true",help="只校验清单结构及已有勾选，不要求所有项已完成")
    ap.add_argument("--release", action="store_true", help="发布模式：读合同与逐项验证")
    ap.add_argument("--contract", help="合同路径（默认 <root>/CONTRACT.json）")
    ap.add_argument("--verifications", help="验证结果路径（默认 <root>/VERIFY.json）")
    ap.add_argument("--formal", action="store_true", help="需要接收端对本次工件的独立签名")
    ap.add_argument("--run-id", help="调用方预期的本次验收运行号")
    ap.add_argument("--artifacts", help="本次成品目录")
    ap.add_argument("--out", help="本次验收目录")
    a = ap.parse_args()

    if a.self_test:
        return self_test()
    if not a.root:
        ap.error("需要 --root（或使用 --self-test）")

    root = Path(a.root).expanduser().resolve()
    if (a.intake_id or a.before_work) and not a.require_checklist:
        ap.error("--intake-id 和 --before-work 需与 --require-checklist 一起用")
    if a.before_work and (a.release or a.formal):
        ap.error("开工前置检查不能作发布签收")
    if a.require_checklist:
        code,d=checklist.check(root,intake_id=a.intake_id,before_work=a.before_work)
        if code or not a.release:
            print(json.dumps({"exit":code,**d},ensure_ascii=False) if a.json else
                  f"[{('PASS','REJECT','UNVERIFIABLE')[code]}] "+json.dumps(d,ensure_ascii=False))
            return code

    if a.release:
        cp = Path(a.contract) if a.contract else root / "CONTRACT.json"
        vp = Path(a.verifications) if a.verifications else root / "VERIFY.json"
        code, d = release_check(root.resolve(), cp, vp, a.formal, a.run_id, a.out, a.artifacts, bool(a.verifications))
        if a.json:
            print(json.dumps({"exit": code, **d}, ensure_ascii=False, indent=2))
        else:
            render_release(code, d)
        return code

    code, s = check(root)
    if a.json:
        print(json.dumps({"exit": code, **s}, ensure_ascii=False, indent=2))
    else:
        render(code, s, root / "PENDING.md")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
