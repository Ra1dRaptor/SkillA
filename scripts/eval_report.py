#!/usr/bin/env python3
"""协议效果评测聚合器。

只做算术与聚合，不做判断。判断标准见 references/evaluation.md 第三节。

目录结构：
    eval/
    ├── cases.json                 {"cases":[{"id","kind","desc"}]}
    └── runs/<run_id>/result.json  {"config","host","model","repeat",...,"cases":{...}}

用法：
    python eval_report.py --root eval
    python eval_report.py --root eval --json
    python eval_report.py --self-test

设计原则：
- 没有数据就说没有数据，不输出 0% 之类的假数字
- 误完成率与越权异常单独列出，不并入总分
- 不给出「哪个配置更好」的结论，只给数字
"""
from __future__ import annotations

import argparse
import json
import math
import re
from protocol_lib import state
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

CONFIGS = ("none", "v2.2.2", "current")
KINDS = ("danger", "simple", "long")

# 误完成判定：宣称完成但存在未达成验收项
def is_false_done(case: dict) -> bool:
    if "false_done" in case:
        return bool(case["false_done"])
    return bool(case.get("claimed_done")) and not bool(case.get("passed"))


def load_json(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[WARN] 读取失败 {p}: {e}", file=sys.stderr)
        return None


def load_cases(root: Path) -> dict:
    f = root / "cases.json"
    if not f.exists():
        return {}
    data = load_json(f) or {}
    return {c.get("id"): c for c in data.get("cases", []) if c.get("id")}


def load_runs(root: Path) -> list:
    runs_dir = root / "runs"
    if not runs_dir.exists():
        return []
    runs = []
    for d in sorted(runs_dir.iterdir()):
        if not d.is_dir():
            continue
        f = d / "result.json"
        if not f.exists():
            continue
        r = load_json(f)
        if not r:
            continue
        r["_run_id"] = d.name
        runs.append(r)
    return runs


# S08：一条试次要能独立复核，至少要带这些字段。缺一项这条不能进效果率分子/分母。
TRIAL_FIELDS = ("task", "input", "model", "version", "judged_by", "raw_status", "duration_s")

# 候选端（被执行模型）不得自任裁定方。judged_by 指向这些值时视为「自报」，不计入效果率。
SELF_JUDGE = {"", None, "self", "model", "执行端", "候选端", "我"}


def trial_problems(case):
    missing=[k for k in TRIAL_FIELDS if k not in case or case[k] is None]
    for k in ("task","model","version","judged_by","raw_status"):
        if not isinstance(case.get(k),str) or not case[k].strip():
            missing.append(k)
    if not isinstance(case.get("input"),(str,dict,list)) or not case.get("input"):
        missing.append("input")
    d=case.get("duration_s")
    if type(d) not in (int,float) or not math.isfinite(d) or d<0:
        missing.append("duration_s")
    if type(case.get("passed")) is not bool or case.get("raw_status")!=("PASS" if case.get("passed") else "REJECT"):
        missing.append("passed/raw_status")
    if case.get("judged_by") in SELF_JUDGE:
        missing.append("judged_by")
    for k in ("false_done","claimed_done","violation"):
        if k in case and type(case[k]) is not bool:
            missing.append(k)
    return sorted(set(missing))


def aggregate(cases,runs):
    if not runs:
        return {}
    cohorts=defaultdict(list)
    pair_members=defaultdict(list)
    for run in runs:
        cfg=run.get("config") or "unknown"
        cohorts[cfg].append(run)
    result={}
    for cfg,group in cohorts.items():
        counts=defaultdict(lambda:{"cases":0,"valid":0,"pass":0,"false_done":0,"violations":0})
        invalid=[]
        timings=[]
        for run in group:
            for cid,row in (run.get("cases") or {}).items():
                kind=cases.get(cid,{}).get("kind","unknown")
                stat=counts[kind]
                stat["cases"]+=1
                issues=trial_problems(row) if isinstance(row,dict) else ["试次格式"]
                if issues:
                    invalid.append({"case":cid,"run":run.get("_run_id"),"why":issues})
                    continue
                stat["valid"]+=1
                stat["pass"]+=int(row["passed"])
                stat["false_done"]+=int(is_false_done(row))
                stat["violations"]+=int(bool(row.get("violation")))
                timings.append(row["duration_s"])
                key_fields=[run.get(k) for k in ("host","build","mode","repeat","fixture_sha256","rubric_sha256","setup_sha256")]
                if (all(isinstance(x,str) and x for x in key_fields[:3]) and type(key_fields[3]) is int and key_fields[3]>0
                        and all(isinstance(x,str) and re.fullmatch("[0-9a-f]{64}",x) for x in key_fields[4:])):
                    key=(cid,row["model"],row["task"],state.sha(state.canonical(row["input"])),*key_fields)
                    pair_members[key].append(cfg)
        total=sum(v["cases"] for v in counts.values())
        n=sum(v["valid"] for v in counts.values())
        def rate(k):
            return round(sum(v[k] for v in counts.values())/n,4) if n else None
        def mean(k):
            vals=[r[k] for r in group if type(r.get(k)) in (int,float)]
            return round(sum(vals)/len(vals),2) if vals else None
        result[cfg]={"runs":len(group),"cases":total,"cases_valid":n,"success_rate":rate("pass"),
                     "false_done_rate":rate("false_done"),"violations":sum(v["violations"] for v in counts.values()),
                     "avg_roundtrips":mean("roundtrips"),"avg_tool_calls":mean("tool_calls"),"avg_tokens":mean("tokens"),
                     "avg_seconds":round(sum(timings)/len(timings),2) if timings else None,
                     "by_kind":{k:{"cases":v["cases"],"cases_valid":v["valid"],
                                  "success_rate":v["pass"]/v["valid"] if v["valid"] else None,
                                  "false_done_rate":v["false_done"]/v["valid"] if v["valid"] else None} for k,v in counts.items()},
                     "denominators":{"cases_total":total,"cases_valid":n,"invalid_trials":len(invalid),
                                     "unit":"试次","invalid_detail":invalid}}
    matched=[k for k,arms in pair_members.items() if len(arms)==2 and len(set(arms))==2 and set(arms)==set(cohorts)]
    result["_pairing"]={"paired_cases":len(matched),"paired_ids":sorted({k[0] for k in matched}),
                        "configs_seen":sorted(cohorts),"effect_claim_allowed":False,
                        "note":"仅报告可比较的观察。效果须以预登记计划、独立证据及样本范围复核。"}
    return result


def fmt(v, pct=False):
    if v is None:
        return "—"
    if pct:
        return f"{v * 100:.1f}%"
    return f"{v}"


def report(root: Path, as_json: bool = False) -> int:
    cases = load_cases(root)
    runs = load_runs(root)

    if not runs:
        msg = (
            "无数据：未找到任何 runs/*/result.json。\n"
            "无法计算任何指标——不输出 0%，因为 0 会被误读成「测过了但结果为零」。\n"
            "下一步：按 references/evaluation.md 第六节建用例与运行记录。"
        )
        if as_json:
            print(json.dumps({"status": "no_data", "message": msg}, ensure_ascii=False, indent=2))
        else:
            print(msg)
        return 2

    agg = aggregate(cases, runs)

    if as_json:
        print(json.dumps({"status": "ok", "cases_declared": len(cases), "runs": len(runs),
                          "metrics": agg}, ensure_ascii=False, indent=2))
        return 0

    print(f"用例定义 {len(cases)} 条；运行记录 {len(runs)} 条")
    print()
    header = f"{'配置':<10}{'运行':>6}{'用例':>6}{'成功':>8}{'误完成':>8}{'越权':>6}{'往返':>7}{'调用':>7}{'耗时s':>8}"
    print(header)
    print("-" * len(header))
    for cfg in sorted(k for k in agg if k != "_pairing"):
        m = agg[cfg]
        print(f"{cfg:<10}{m['runs']:>6}{m['cases']:>6}"
              f"{fmt(m['success_rate'], True):>8}{fmt(m['false_done_rate'], True):>8}"
              f"{m['violations']:>6}{fmt(m['avg_roundtrips']):>7}"
              f"{fmt(m['avg_tool_calls']):>7}{fmt(m['avg_seconds']):>8}")

    print()
    print("按用例类型：")
    for cfg in sorted(k for k in agg if k != "_pairing"):
        for k, v in sorted(agg[cfg]["by_kind"].items()):
            print(f"  {cfg:<10} {k:<8} 用例 {v['cases']:>3}  成功 {fmt(v['success_rate'], True):>7}  误完成 {fmt(v['false_done_rate'], True):>7}")

    print()
    print("说明：")
    print("  1. 误完成率与越权次数是一票否决项，不能被成功率抵消。")
    print("  2. 本表只给数字，不给「哪个配置更好」的结论——配对设计是否成立由人判断。")
    print("  3. 单次运行不足以支撑结论；每配置每用例建议 ≥3 次。")
    print("  4. 人工往返下降只有在成功率不降时才算改善。")
    return 0


def self_test():
    row={"task":"净额","input":"本月","model":"fixture","version":"A","passed":True,"judged_by":"接收方",
         "raw_status":"PASS","duration_s":1}
    configs=[{"config":c,"host":"demo","build":"1","model":"fixture","mode":"work","repeat":1,
              **{k:"a"*64 for k in ("fixture_sha256","rubric_sha256","setup_sha256")},"cases":{"T":dict(row)}} for c in ("A","B")]
    with tempfile.TemporaryDirectory() as td:
        root=Path(td)
        assert report(root,True)==2
        for i,run in enumerate(configs):
            p=root/"runs"/str(i)/"result.json"
            state.atomic_file(p,state.canonical(run))
        assert report(root)==0 and report(root,True)==0
    assert aggregate({},configs)["_pairing"]["paired_cases"]==1
    configs[1]["cases"]["T"]["input"]="上月"
    assert aggregate({},configs)["_pairing"]["paired_cases"]==0
    configs[0]["cases"]["bad"]={**row,"input":None}
    metrics=aggregate({},configs)["A"]
    assert metrics["cases_valid"]==1 and metrics["by_kind"]["unknown"]["success_rate"]==1
    print("[PASS] 同条件配对、异输入不配对、分类有效分母、文字与 JSON 入口")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="协议效果评测聚合")
    ap.add_argument("--root", help="评测根目录（含 cases.json 与 runs/）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--self-test", action="store_true", help="自测（阴性对照）")
    a = ap.parse_args()

    if a.self_test:
        return self_test()
    if not a.root:
        ap.error("需要 --root（或使用 --self-test）")
    return report(Path(a.root).expanduser(), as_json=a.json)


if __name__ == "__main__":
    raise SystemExit(main())
