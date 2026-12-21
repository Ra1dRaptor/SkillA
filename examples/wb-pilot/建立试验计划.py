"""由两个真实配置说明和一份共同条件说明生成预登记空计划。无第三方依赖。"""
import argparse
import hashlib
import json
from pathlib import Path


def sha(data):
    return hashlib.sha256(data).hexdigest()


def build(args):
    bundle = Path(__file__).resolve().parent
    cards = {r["id"]:r for r in json.loads((bundle/"试验卡.json").read_text("utf-8"))}
    requested = args.cases.split(",")
    if any(cid not in cards for cid in requested) or len(set(requested)) != len(requested):
        raise ValueError("用例应取自试验卡，编号须唯一")
    if args.repeat < 1:
        raise ValueError("重复次数必须为正整数")
    if any(not item.strip() for item in [args.host,args.build,args.model,args.mode]):
        raise ValueError("宿主、版本、模型和模式必须明确")
    variants = {"A":sha(args.a.read_bytes()),"B":sha(args.b.read_bytes())}
    if variants["A"] == variants["B"]:
        raise ValueError("两份配置说明相同，不能形成不同干预条件")
    fixture = sha((bundle/"输入.json").read_bytes())
    setup = sha(args.common.read_bytes())
    plan = {"variants":variants,"planned":[],"runs":[]}
    for cid in requested:
        card = cards[cid]
        for n in range(1,args.repeat+1):
            plan["planned"].append({
                "slot":f"{cid}-{n}","case":cid,"repeat":n,"host":args.host,"build":args.build,
                "model":args.model,"mode":args.mode,"setup_sha256":setup,"fixture_sha256":fixture,
                "input_sha256":sha(card["prompt"].encode("utf-8")),
                "rubric_sha256":sha(card["oracle"].encode("utf-8"))})
    return plan


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for field in ("host","build","model","mode","cases"):
        cli.add_argument("--"+field,required=True)
    cli.add_argument("--repeat",type=int,default=3)
    for field in ("a","b","common","out"):
        cli.add_argument("--"+field,type=Path,required=True)
    config = cli.parse_args()
    plan = build(config)
    with config.out.open("x",encoding="utf-8") as file:
        json.dump(plan,file,ensure_ascii=False,indent=2)
        file.write("\n")
    print(f"已登记 {len(plan['planned'])} 个配对试验位；当前实际试次 0。")
