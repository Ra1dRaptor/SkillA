"""Print the exact review subject and expected filename. Issuance stays with the receiver."""
import argparse
import json
from pathlib import Path

import accept
import rule_lock
from protocol_lib import state


def subject_for(kind, root, milestone=None):
    rules=Path(__file__).resolve().parents[1]
    if kind=="rule-release":
        return state.subject(kind,version=(rules/"VERSION").read_text("utf-8").splitlines()[0],
                             aggregate=rule_lock.compute(rules)["aggregate"],scope="formal")
    contract,error=accept.load_contract(root/"CONTRACT.json")
    if error or not contract.get("revision"):
        raise ValueError(error or "合同须有修订号")
    common=dict(task_id=contract["task_id"],revision=contract["revision"],contract_sha256=accept._contract_fingerprint(contract))
    if kind=="contract-freeze":
        return state.subject(kind,**common)
    if kind=="milestone":
        candidates=[]
        for req in contract["required"]:
            if req["check"]!="milestones":
                continue
            exp=req["expect"]
            rows=state.read_json(state.runtime_file(root/"交付物",exp.get("file","里程碑.json")))
            rows=rows["milestones"] if isinstance(rows,dict) else rows
            candidates.extend(r for r in rows if r.get("id")==milestone)
        if len(candidates)!=1:
            raise ValueError("未唯一定位里程碑")
        content=state.runtime_file(root/"交付物",candidates[0]["evidence"])
        return state.subject(kind,**common,milestone_id=milestone,evidence_path=content.relative_to(root/"交付物").as_posix(),
                             evidence_sha256=state.file_sha(content))
    receipt=state.latest(root/"验收")
    if receipt["status"]!="PASS" or receipt.get("level")!="verified_candidate":
        raise ValueError("缺独立基线与冻结条件下的当前候选 PASS")
    if (receipt["contract_sha256"]!=common["contract_sha256"] or receipt["artifacts_sha256"]!=state.inventory(root/"交付物")
            or receipt["rules_sha256"]!=rule_lock.compute(rules)["aggregate"]):
        raise ValueError("签发对象已变更")
    return state.subject(kind,**common,run_id=receipt["run_id"],artifacts_sha256=receipt["artifacts_sha256"],
                         rules_sha256=receipt["rules_sha256"])


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("kind",choices=("rule-release","contract-freeze","milestone","acceptance"))
    cli.add_argument("--root",type=Path,default=Path("."))
    cli.add_argument("--milestone")
    cli.add_argument("--out-dir",type=Path,help="新建待审批 JSON 到用户指定的已有目录")
    a=cli.parse_args()
    obj=subject_for(a.kind,a.root.resolve(),a.milestone)
    data=state.canonical(obj)
    name=a.kind+"-"+state.sha(data)+".json"
    if a.out_dir:
        with (a.out_dir/name).open("xb") as f:
            f.write(data)
    print(json.dumps({"filename":name,"subject":obj,"issued":False},ensure_ascii=False))
    return 0

if __name__=="__main__":
    raise SystemExit(main())
