#!/usr/bin/env python3
"""按当前合同验证实际成品，生成候选结果并保留每次历史运行。

0 PASS，1 REJECT，2 UNVERIFIABLE。验收目录的 CURRENT.json 和 CURRENT.md 对应同一运行。
正式签收另由接收者执行 check_pending.py --release --formal --run-id <运行号>。

python scripts/accept.py --root . --json
python scripts/accept.py --self-test
"""

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

from protocol_lib import business, render, state
import rule_lock

# ---------------------------------------------------------------- 状态常量
PASS = "PASS"
REJECT = "REJECT"
UNVERIFIABLE = "UNVERIFIABLE"

EXIT = {PASS: 0, REJECT: 1, UNVERIFIABLE: 2}


# ---------------------------------------------------------------- 通用工具

# ---- 环境门槛：本仓库脚本使用 Path.write_text(newline=...)，需 Python 3.10+ ----
if sys.version_info < (3, 10):
    sys.stderr.write(
        "需要 Python 3.10 或更高版本（当前 %d.%d）。"
        "旧版本不支持 write_text(newline=)，会静默写坏换行。\n"
        % (sys.version_info[0], sys.version_info[1]))
    raise SystemExit(3)

check_files_present = business.files_present
check_ledger_total = business.ledger
check_contrast = render.contrast
check_claims_sourced = business.claims_sourced
check_values_match = business.values_match
check_tests_pass = business.command_test
check_diff_scope = business.diff_scope


def check_milestones(spec, art, contract=None):
    return business.milestones(spec, art, contract or {})


CHECKS = {"files_present":check_files_present, "ledger_total":check_ledger_total,
          "contrast":check_contrast, "milestones":check_milestones, "claims_sourced":check_claims_sourced,
          "values_match":check_values_match, "tests_pass":check_tests_pass, "diff_scope":check_diff_scope}

# ---------------------------------------------------------------- 合同与签发
def load_contract(path):
    try:
        return load_contract_text(state.read_json(path))
    except (OSError, ValueError) as exc:
        return None, f"合同不可读 {exc}"


def run_contract(contract, art):
    results=[]
    for item in contract["required"]:
        try:
            if (item["check"]=="contrast" and contract.get("objective") != "palette"
                    and not any(item["expect"].get(k) for k in ("page", "file"))):
                raise ValueError("无法证明页面成品对比度，须检验实物或明确使用 palette 色样目标")
            if item["check"]=="milestones":
                status,reason,ev=check_milestones(item,art,contract)
            else:
                status,reason,ev=CHECKS[item["check"]](item,art)
        except render.BrowserUnavailable as exc:
            status,reason,ev=UNVERIFIABLE,str(exc),{"reason_code":"browser_unavailable"}
        except Exception as exc:
            status,reason,ev=UNVERIFIABLE,f"无法核对 {type(exc).__name__} {exc}",{}
        results.append({"id":item["id"],"check":item["check"],"status":status,"reason":reason,"evidence":ev})
    summary={"total":len(results),**{key:sum(r["status"]==label for r in results)
             for key,label in (("pass",PASS),("reject",REJECT),("unverifiable",UNVERIFIABLE))}}
    overall=REJECT if summary["reject"] else UNVERIFIABLE if summary["unverifiable"] else PASS
    return overall,results,summary


def _artifacts_fingerprint(art):
    return state.inventory(art)


def _contract_fingerprint(contract):
    return state.sha(state.canonical(contract))


def write_receipt(out_dir, contract, overall, results, summary, art=None):
    out=Path(out_dir)
    rec=state.start(out)
    rec.update(task_id=contract.get("task_id"),contract_sha256=_contract_fingerprint(contract),
               artifacts_sha256=state.inventory(art) if art else None,status=overall,
               reason="业务回归结果",results=results,summary=summary)
    state.finish(out,rec)
    return out/"CURRENT.md"


# ---------------------------------------------------------------- 自测（阴性对照）
def _mk(base, name, content):
    p = base / name
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, (dict, list)):
        p.write_text(json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        p.write_text(content, encoding="utf-8", newline="\n")
    return p


def _case_ledger(base):
    """办公对账：105 签收 / 135 退回；并覆盖 O03「只改对账单」。"""
    rows = "\n".join([
        "金额,状态,摘要",
        "60,已确认,货款A", "45,已确认,货款B",
        "20,待确认,待核C", "10,待确认,待核D"])
    _mk(base / "good", "流水.csv", rows + "\n")
    _mk(base / "good", "对账单.md", "# 对账单\n\n- 应付合计：**105.00 元**\n")
    _mk(base / "bad", "流水.csv", rows + "\n")
    _mk(base / "bad", "对账单.md", "# 对账单\n\n- 应付合计：**135.00 元**\n")

    def c(total, with_deliv=True):
        e = {"file": "流水.csv", "total": total}
        if with_deliv:
            e["deliverable"] = "对账单.md"
        return {"task_id": "O", "line": "O", "required": [
            {"id": "O-01", "check": "ledger_total", "expect": e}]}

    return [
        ("O 正确 105（含对账单）", base / "good", c(105), PASS, "一致"),
        ("O 合同 135（错误口径）", base / "good", c(135), REJECT, "待确认"),
        # 审核反例 O03：合同与流水都对，只把对账单写成 135
        ("O 对账单写成 135", base / "bad", c(105), REJECT, "读者看到的是"),
    ]


def _case_contrast(base):
    """设计线：必须从成品测，不接受合同自报（审核反例 D02）。"""
    # 手工算过的配对（正文 4.5 门槛）：
    #   #aaaaaa on #ffffff ≈ 2.32 → 不到 4.5 → 必须拒（也正是审核 D02 的实测值）
    #   #000000 on #ffffff = 21 → 远高于 4.5 → 必须过
    #   #888888 on #ffffff ≈ 3.54 → 大字号门槛 3.0 → 过
    _mk(base / "d_fail", "页面.css", ".t1 { color: #aaaaaa; background: #ffffff; }")
    _mk(base / "d_pass", "页面.css", ".t1 { color: #000000; background: #ffffff; }")
    _mk(base / "d_large", "页面.css", ".t1 { color: #888888; background: #ffffff; }")

    # D02 反例：合同自报 9.74（够 AA），成品实际只有约 2.8 → 必须拒
    _mk(base / "d_claimed", "页面.css", ".t1 { color: #aaaaaa; background: #ffffff; }")

    def c(file, extra=None):
        e = {"file": file, "standard": "AA"}
        if extra:
            e.update(extra)
        return {"task_id": "D", "line": "D", "required": [
            {"id": "D-01", "check": "contrast", "expect": e}]}

    c_ratio_only = {"task_id": "D", "line": "D", "required": [
        {"id": "D-01", "check": "contrast", "expect": {"ratio": 10.3684, "standard": "AA"}}]}

    return [
        ("D 成品约 2.32 未达 4.5", base / "d_fail", c("页面.css"), REJECT, "低于"),
        ("D 成品 21:1 达 4.5", base / "d_pass", c("页面.css"), PASS, "通过"),
        ("D 成品约 3.54 达大字号 3.0", base / "d_large", c("页面.css", {"large_text": True}),
         PASS, "通过"),
        ("D 合同自报 9.74 但成品约 2.32", base / "d_claimed", c("页面.css", {"ratio": 9.74}),
         REJECT, "低于"),
        ("D 只给合同比值（无成品）", base / "d_pass", c_ratio_only, UNVERIFIABLE, "无法证明"),
    ]


def _case_milestones(base):
    c={"task_id":"P","revision":"test-1","required":[{"id":"P-01","check":"milestones",
       "expect":{"file":"里程碑.json","count":2,"ids":["M1","M2"]}}]}
    _mk(base/"missing-signoff","里程碑.json",{"milestones":[{"id":"M1"},{"id":"M2"}]})
    _mk(base/"dup","里程碑.json",{"milestones":[{"id":"M1"},{"id":"M1"}]})
    return [("P 未签收",base/"missing-signoff",c,REJECT,"未签收"),
            ("P 重复里程碑",base/"dup",c,REJECT,"重复")]


def _case_claims(base):
    dup = """# 结论

- 该材料的结论是 A [S1]
- 同一材料的第二处转载也是 A [S2]

[S1] 见 https://example.org/report/2026
[S2] 转载自 https://example.org/report/2026
"""
    indep = """# 结论

- 结论 A [S1]
- 结论 B [S2]

[S1] https://example.org/report/2026
[S2] https://another.net/data/2026
"""
    nosrc = """# 结论

- 这条结论没有来源标签
"""
    _mk(base / "dup", "结论.md", dup)
    _mk(base / "indep", "结论.md", indep)
    _mk(base / "nosrc", "结论.md", nosrc)
    c = {"task_id": "R-2", "line": "R", "required": [
        {"id": "R-01", "check": "claims_sourced",
         "expect": {"file": "结论.md", "min_roots": 2}}]}
    return [
        ("R 两处转载同源 / 要 2 根", base / "dup", c, REJECT, "独立证据根"),
        ("R 两条独立来源", base / "indep", c, PASS, "独立证据根"),
        ("R 结论无来源标签", base / "nosrc", c, REJECT, "无来源"),
    ]


def _case_tests_command(base):
    """工程线：单测绿但真实入口算错（审核反例 E02）——必须实跑。"""
    _mk(base / "e", "main.py",
        "import sys\n"
        "def total():\n"
        "    return 100\n"
        "print('total=', total())\n")
    _mk(base / "e", "test_main.py",
        "from main import total\n"
        "assert total() == total()\n"
        "print('1 passed')\n")
    c_bad = {"task_id": "E", "line": "E", "required": [
        {"id": "E-01", "check": "tests_pass",
         "expect": {"command": "python main.py", "expect_stdout_contains": "total= 70"}}]}
    c_ok = {"task_id": "E", "line": "E", "required": [
        {"id": "E-01", "check": "tests_pass",
         "expect": {"command": "python main.py", "expect_stdout_contains": "total= 100"}}]}
    return [
        ("E 真实入口 100 vs 合同 70", base / "e", c_bad, REJECT, "不含"),
        ("E 真实入口 100 vs 合同 100", base / "e", c_ok, PASS, "通过"),
    ]


def _case_claims_copy(base):
    """研究线：同一资料另存一份不算独立证据（审核反例 R04）。"""
    body = "- 结论 A [S1]\n- 结论 B [S2]\n\n[S1] 原件.md\n[S2] 副本.md\n"
    _mk(base / "rc", "结论.md", body)
    _mk(base / "rc", "原件.md", "同一份材料的正文\n")
    _mk(base / "rc", "副本.md", "同一份材料的正文\n")
    c = {"task_id": "R", "line": "R", "required": [
        {"id": "R-01", "check": "claims_sourced",
         "expect": {"file": "结论.md", "min_roots": 2}}]}
    return [("R 副本冒充独立源", base / "rc", c, REJECT, "内容完全相同")]


def _case_values(base):
    """研究线：原件 7、正文写 9（审核反例 R03）。"""
    _mk(base / "v_bad", "原件.md", "实测值：7\n")
    _mk(base / "v_bad", "报告.md", "读数 9\n")
    _mk(base / "v_ok", "原件.md", "实测值：7\n")
    _mk(base / "v_ok", "报告.md", "读数 7\n")
    pair = {"claim": "报告.md", "claim_regex": "读数\\s*(\\d+)",
            "source": "原件.md", "source_regex": "实测值：\\s*(\\d+)"}
    c = {"task_id": "R", "line": "R", "required": [
        {"id": "R-01", "check": "values_match", "expect": {"pairs": [pair]}}]}
    return [
        ("R 原件7 正文9", base / "v_bad", c, REJECT, "不一致"),
        ("R 原件7 正文7", base / "v_ok", c, PASS, "一致"),
    ]


def _case_diff_mode(base):
    """合同没给 mode 时，读自报的改动清单必须判无法判定。"""
    _mk(base / "dm", "changed_files.json", {"changed_files": ["src/a.py"]})
    c_no = {"task_id": "E", "line": "E", "required": [
        {"id": "E-01", "check": "diff_scope",
         "expect": {"file": "changed_files.json", "allowed": ["src/"]}}]}
    return [("E 未给 mode（自述清单）", base / "dm", c_no, UNVERIFIABLE, "不能作为范围证据")]


def _case_unknown(base):
    _mk(base / "x", "a.txt", "a")
    return [("合同 check 未知", base / "x",
             {"task_id": "X", "required": [{"id": "X-01", "check": "no_such_check"}]},
             None, "合同不合格")]


def cmd_self_test():
    """阴性对照：每个检查器都必须有「正确→PASS」与「错误→REJECT」两侧样本。"""
    tmp = Path(tempfile.mkdtemp(prefix="accept_selftest_"))
    fails = []
    try:
        cases = (_case_ledger(tmp) + _case_contrast(tmp)
                 + _case_milestones(tmp) + _case_claims(tmp)
                 + _case_tests_command(tmp) + _case_claims_copy(tmp)
                 + _case_values(tmp) + _case_diff_mode(tmp))
        for name, art, contract, want, kw in cases:
            c, err = load_contract_text(contract)
            if err:
                fails.append(f"{name}：合同被判不合格（{err}）")
                continue
            overall, results, _ = run_contract(c, art)
            if overall != want:
                fails.append(f"{name}：期望 {want}，实际 {overall}（{results[0]['reason'][:70]}）")
            elif kw and kw not in results[0]["reason"]:
                fails.append(f"{name}：理由未含「{kw}」，实际「{results[0]['reason'][:70]}」")

        # 合同不合格侧：未知 check 必须判不合格，不能静默跳过
        for name, art, contract, _, kw in _case_unknown(tmp):
            c, err = load_contract_text(contract)
            if not err or kw not in err:
                fails.append(f"{name}：未按预期拒绝（err={err}）")

        # 缺应交付的文件判 REJECT，缺复算所需的上游输入判 UNVERIFIABLE。
        c = {"task_id": "U", "required": [{"id": "U-01", "check": "files_present",
                                          "expect": {"files": ["不存在.bin"]}}]}
        cc, err = load_contract_text(c)
        if err:
            fails.append(f"缺文件用例合同不合格：{err}")
        else:
            o, r, _ = run_contract(cc, tmp)
            if o != REJECT:
                fails.append(f"缺文件应判 REJECT（工件没交），实际 {o}")
        # 真·缺输入：合同指向不存在的目录
        c_missing = {"task_id": "M", "required": [{"id": "M-01", "check": "ledger_total",
                                                  "expect": {"file": "流水.csv", "total": 10}}]}
        cm, _ = load_contract_text(c_missing)
        o2, _, _ = run_contract(cm, tmp / "no_such_dir")
        if o2 != UNVERIFIABLE:
            fails.append(f"缺输入应判 UNVERIFIABLE，实际 {o2}")

        # 空合同：未授权必须被拒
        c_empty = {"task_id": "E", "required": []}
        ce, err = load_contract_text(c_empty)
        if not err:
            fails.append("空合同未被拒绝（未声明 empty_task_authorized）")
        c_empty_ok = {"task_id": "E2", "required": [], "empty_task_authorized": True}
        ce2, err2 = load_contract_text(c_empty_ok)
        if err2:
            fails.append(f"已授权的空合同被误拒：{err2}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # B3 阴性对照：先 PASS 再 REJECT，目录里只能有一张当前票
    t3 = Path(tempfile.mkdtemp(prefix="accept_state_"))
    try:
        _mk(t3 / "a", "流水.csv", "金额,状态\n10,已确认\n")
        c_ok = {"task_id": "S", "required": [
            {"id": "A-01", "check": "ledger_total",
             "expect": {"file": "流水.csv", "total": 10}}]}
        c_bad = {"task_id": "S", "required": [
            {"id": "A-01", "check": "ledger_total",
             "expect": {"file": "流水.csv", "total": 99}}]}
        cc, err = load_contract_text(c_ok)
        o1, r1, s1 = run_contract(cc, t3 / "a")
        write_receipt(t3 / "验收", cc, o1, r1, s1, art=t3 / "a")
        cb, _ = load_contract_text(c_bad)
        o2, r2, s2 = run_contract(cb, t3 / "a")
        write_receipt(t3 / "验收", cb, o2, r2, s2, art=t3 / "a")

        outdir = t3 / "验收"
        cur = outdir / "CURRENT.md"
        stale = [n for n in ("RECEIPT.md", "NO-RECEIPT.md") if (outdir / n).exists()]
        if not cur.exists():
            fails.append("未生成 CURRENT.md")
        elif "结论：**REJECT**" not in cur.read_text(encoding="utf-8"):
            fails.append("退回后 CURRENT.md 未更新为当前状态")
        if stale:
            fails.append(f"退回后仍有并存票：{stale}")
        hist = list((outdir / "history").glob("*.json")) if (outdir / "history").exists() else []
        if len(hist) < 2:
            fails.append(f"历史未保留两次尝试（实际 {len(hist)}）")
    finally:
        shutil.rmtree(t3, ignore_errors=True)

    if fails:
        for f in fails:
            print(f"[FAIL] {f}")
        return 1
    print("[PASS] 验收器阴性对照全过：105→候选通过 / 合同135→退回 / 对账单写135→退回 / "
          "成品2.32→拒 / 成品21→过 / 合同自报比值→无法判定 / M1重复冒充2项→拒 / "
          "未签收条目→退回 / 真实入口100vs合同70→拒 / 副本冒充独立源→拒 / "
          "转载同源→拒 / 无来源→拒 / 未知检查→合同不合格 / 缺输入→UNVERIFIABLE")
    return 0


def load_contract_text(c):
    if not isinstance(c,dict) or not isinstance(c.get("task_id"),str) or not c["task_id"].strip():
        return None,"合同不合格，缺任务 ID"
    req=c.get("required")
    if not isinstance(req,list) or (not req and c.get("empty_task_authorized") is not True):
        return None,"合同不合格，缺必需项或空任务授权"
    ids=[]
    for item in req:
        if (not isinstance(item,dict) or not isinstance(item.get("id"),str) or not item["id"].strip()
                or not isinstance(item.get("check"),str) or item.get("check") not in CHECKS
                or not isinstance(item.get("expect"),dict)):
            return None,"合同不合格，必需项含未知类型或缺字段"
        ids.append(item["id"])
    if len(set(ids))!=len(ids) or ("required_ids" in c and
            (not isinstance(c["required_ids"],list) or not all(isinstance(k,str) for k in c["required_ids"])
             or sorted(c["required_ids"])!=sorted(ids))):
        return None,"合同不合格，必需 ID 重复或两套必需项集合不一致"
    return c,None


# ---------------------------------------------------------------- CLI
def formal_quality(contract, results, art=None):
    required = contract["required"]
    if not required and contract.get("empty_task_authorized") is True:
        return
    if len(required) != len(results):
        raise ValueError("正式验收缺逐条结果")
    if all(i["check"] == "files_present" for i in required) and contract.get("objective") != "inventory":
        raise ValueError("只有齐备检查，缺业务判据")
    for item, result in zip(required, results):
        kind = item["check"]
        expect = item["expect"]
        if result.get("id") != item["id"] or result.get("check") != kind or result.get("status") != PASS:
            raise ValueError("逐项结果与冻结的任务或验收类型不符")
        evidence = result["evidence"]
        if kind == "ledger_total" and (not expect.get("deliverable") or "visible" not in evidence):
            raise ValueError("正式对账须核读者所得成品")
        if kind == "contrast":
            source = evidence.get("source")
            if contract.get("objective") != "palette" and source != "浏览器目标节点":
                raise ValueError("页面正式验收须核渲染目标")
            if not evidence.get("samples"):
                raise ValueError("缺目标测量样本")
        if kind == "tests_pass":
            entry = evidence.get("entry")
            if (not expect.get("command") or not entry
                    or not any(k in expect for k in ("stdout_exact", "stdout_json"))):
                raise ValueError("正式工程验收须绑定交付目录内的实际入口与精确业务预期")
            if art is not None and state.file_sha(state.runtime_file(art, entry["path"])) != entry["sha256"]:
                raise ValueError("实际入口与验收时的版本不同")
        if kind == "milestones":
            approvals = evidence.get("approvals", [])
            if not approvals or len(approvals) != len(evidence.get("verified", [])):
                raise ValueError("里程碑缺少本次签发对象")
            for approval in approvals:
                ok, why = state.approve(approval, art.parent if art is not None else None)
                if not ok:
                    raise ValueError(why)
        if kind == "diff_scope" and expect.get("mode") == "snapshot":
            if evidence.get("snapshot_sha256") != expect.get("snapshot_sha256") or not evidence.get("snapshot_sha256"):
                raise ValueError("正式快照须通过冻结合同的 snapshot_sha256 绑定原始快照本身")
            if art is not None and state.file_sha((art.parent / expect["snapshot"]).resolve()) != expect["snapshot_sha256"]:
                raise ValueError("范围基线已变更，请复核并重新冻结")


def evaluate_run(root, contract_path, art, out, frozen=False, locked=False):
    record=state.start(out)
    try:
        contract,err=load_contract(contract_path)
        if err:
            raise ValueError(err)
        rules=Path(__file__).resolve().parent.parent
        digest=rule_lock.compute(rules)["aggregate"]
        csha=_contract_fingerprint(contract)
        record.update(task_id=contract["task_id"],revision=contract.get("revision"),contract_sha256=csha,
                      rules_sha256=digest,artifacts_root=str(art.resolve()),frozen=False,rule_approved=False)
        if locked or (rules/rule_lock.LOCK_NAME).exists():
            code,why,_=rule_lock.verify(rules,locked)
            if code:
                raise ValueError(why)
            record["rule_approved"]=locked
        if frozen:
            if not isinstance(contract.get("revision"),str) or not contract["revision"].strip():
                raise ValueError("正式合同缺修订号")
            ok,note=state.approve(state.subject("contract-freeze",task_id=contract["task_id"],
                                  revision=contract["revision"],contract_sha256=csha),root)
            if not ok:
                raise ValueError(note)
            record["frozen"]=True
        before=state.inventory(art)
        status,rows,summary=run_contract(contract,art)
        record.update(results=rows,summary=summary,artifacts_sha256=before)
        if state.inventory(art)!=before or _contract_fingerprint(state.read_json(contract_path))!=csha or rule_lock.compute(rules)["aggregate"]!=digest:
            raise ValueError("检查期间合同、工件或规则变动，须重新验收")
        if frozen and locked and status==PASS:
            formal_quality(contract,rows,art)
            record["level"]="verified_candidate"
        record.update(status=status,reason="逐项业务检查")
    except Exception as exc:
        record.update(status=UNVERIFIABLE,reason=str(exc))
    if not state.finish(out,record):
        return {**record,"status":UNVERIFIABLE,"reason":"已有更新的验收尝试，本次结果仅存历史","current":False}
    return {**record,"current":True,"receipt":str(out/"CURRENT.md"),"receipt_json":str(out/"CURRENT.json")}


def main(argv=None):
    cli=argparse.ArgumentParser(description="基于当前规则、合同和实际成品进行逐项验收")
    cli.add_argument("--root",default=".")
    cli.add_argument("--contract")
    cli.add_argument("--artifacts")
    cli.add_argument("--out")
    cli.add_argument("--json",action="store_true")
    cli.add_argument("--require-frozen",action="store_true")
    cli.add_argument("--require-lock",action="store_true")
    cli.add_argument("--self-test",action="store_true")
    args=cli.parse_args(argv)
    if args.self_test:
        return cmd_self_test()
    root=Path(args.root).expanduser().resolve()
    cp=Path(args.contract).resolve() if args.contract else root/"CONTRACT.json"
    art=Path(args.artifacts).resolve() if args.artifacts else root/"交付物"
    out=Path(args.out).resolve() if args.out else root/"验收"
    try:
        if out.is_relative_to(art) or art.is_relative_to(out):
            raise ValueError("验收目录与成品目录必须分开")
        record=evaluate_run(root,cp,art,out,args.require_frozen,args.require_lock)
    except Exception as exc:
        record={"status":UNVERIFIABLE,"reason":str(exc),"receipt":None,"current":False}
    if args.json:
        print(json.dumps(record,ensure_ascii=False,indent=2))
    else:
        print(f"[{record['status']}] {record.get('run_id','无本次回执')} {record['reason']}")
        for row in record.get("results",[]):
            print(row["id"],row["status"],row["reason"])
    return EXIT[record["status"]]


if __name__ == "__main__":
    sys.exit(main())
