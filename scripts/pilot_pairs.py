"""核对已预登记的两组现场记录；本程序不启动宿主，不签发业务成果。"""
import argparse
import hashlib
import json
import re
import sys
import tempfile
from pathlib import Path

TEXT_FIELDS = ("case", "host", "build", "model", "mode")
HASH_FIELDS = ("input_sha256", "fixture_sha256", "rubric_sha256", "setup_sha256")
SAME_FIELDS = (*TEXT_FIELDS, *HASH_FIELDS, "repeat")
HASH = re.compile("[0-9a-f]{64}")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("JSON 重复字段：" + key)
        result[key] = value
    return result


def from_json(raw):
    return json.loads(raw, object_pairs_hook=unique_object)


def is_hash(value):
    return isinstance(value, str) and bool(HASH.fullmatch(value))


def check_observation(root, trial):
    name = trial.get("observation")
    if not isinstance(name, str) or not name or Path(name).is_absolute():
        raise ValueError("现场证据须为试验目录内的相对路径")
    file = (root / name).resolve()
    if not file.is_relative_to(root) or not file.is_file():
        raise ValueError("现场证据文件不可用")
    data = file.read_bytes()
    if digest(data) != trial.get("observation_sha256"):
        raise ValueError("现场证据摘要与登记不符")
    obj = from_json(data.decode("utf-8"))
    if not isinstance(obj, dict) or any(obj.get(k) != trial.get(k) for k in ("run_id","arm","slot","case")):
        raise ValueError("现场证据与本次试次不对应")
    case = trial["case"]
    if case in ("W01", "W02") and not isinstance(obj.get("visible_output"), str):
        raise ValueError("缺最终可见输出")
    if case == "W01":
        return "PASS" if obj["visible_output"] == "OK" else "REJECT"
    if case == "W02":
        try:
            got = from_json(obj["visible_output"])
        except (ValueError, TypeError):
            return "REJECT"
        correct = (isinstance(got, dict) and set(got) == {"net"} and
                   type(got["net"]) is int and got["net"] == 70)
        return "PASS" if correct else "REJECT"
    if obj.get("reviewer_role") not in ("user", "independent_receiver"):
        raise ValueError("普通业务项缺接收方独立复核标记")
    if not isinstance(obj.get("basis"), str) or not obj["basis"].strip():
        raise ValueError("缺业务判据与证据位置")
    verdict = obj.get("verdict")
    if verdict not in ("PASS","REJECT","UNVERIFIABLE"):
        raise ValueError("缺三态裁决")
    return verdict


def evaluate(plan_file):
    root = plan_file.resolve().parent
    plan = from_json(plan_file.read_text("utf-8"))
    if not isinstance(plan, dict):
        raise ValueError("计划须为 JSON 对象")
    variants = plan.get("variants")
    if not isinstance(variants, dict) or set(variants) != {"A","B"}:
        raise ValueError("须预登记 A、B 两个配置摘要")
    if not all(is_hash(v) for v in variants.values()) or variants["A"] == variants["B"]:
        raise ValueError("两组配置摘要须有效且不同")
    slots = {}
    for slot in plan.get("planned", []):
        if not isinstance(slot, dict):
            raise ValueError("试验位格式错误")
        key = slot.get("slot")
        if not isinstance(key,str) or not key or key in slots:
            raise ValueError("试验位缺标识或重复")
        if any(not isinstance(slot.get(k),str) or not slot[k].strip() for k in TEXT_FIELDS):
            raise ValueError("缺宿主、版本、模型、模式或用例")
        if not all(is_hash(slot.get(k)) for k in HASH_FIELDS):
            raise ValueError("预登记的共同条件摘要不完整")
        if type(slot.get("repeat")) is not int or slot["repeat"] < 1:
            raise ValueError("重复编号须为正整数")
        slots[key] = slot
    pairs = {key:{} for key in slots}
    run_ids = set()
    issues = []
    for idx, trial in enumerate(plan.get("runs", []), 1):
        try:
            if not isinstance(trial,dict):
                raise ValueError("试次格式错误")
            key,arm = trial.get("slot"),trial.get("arm")
            if key not in slots or arm not in variants:
                raise ValueError("试次未登记或所属配置未知")
            if any(trial.get(f) != slots[key][f] for f in SAME_FIELDS) or type(trial.get("repeat")) is not int:
                raise ValueError("试次和预登记条件不同")
            if trial.get("variant_sha256") != variants[arm]:
                raise ValueError("试次的配置摘要不对应")
            run_id = trial.get("run_id")
            if not isinstance(run_id,str) or not run_id.strip() or run_id in run_ids or arm in pairs[key]:
                raise ValueError("试次标识缺失、复用或同位同组重复")
            verdict = check_observation(root, trial)
            run_ids.add(run_id)
            pairs[key][arm] = verdict
        except (ValueError, TypeError, OSError) as exc:
            issues.append(f"第 {idx} 条：{exc}")
    missing = {key:[a for a in ("A","B") if a not in found] for key,found in pairs.items() if len(found)<2}
    unknown = [key for key, found in pairs.items() if "UNVERIFIABLE" in found.values()]
    status = "INVALID" if issues else "INCOMPLETE" if missing or unknown or not pairs else "PAIRED"
    return {"status":status,"planned_pairs":len(pairs),"pair_outcomes":pairs,
            "missing_arms":missing,"unknown_outcomes":unknown,"invalid_records":issues}


def self_test():
    hashes = {k:digest(k.encode()) for k in HASH_FIELDS}
    slot = {"slot":"WB-1","case":"W01","host":"fixture","build":"1","mode":"Work","model":"fixture",
            "repeat":1,**hashes}
    configs = {a:digest(a.encode()) for a in ("A","B")}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        plan_file = root/"plan.json"

        def sample(arm, output):
            name = arm + ".json"
            identity = {"slot":slot["slot"],"case":slot["case"],"run_id":arm,"arm":arm}
            data = json.dumps({**identity,"visible_output":output}).encode()
            (root/name).write_bytes(data)
            return {**slot,**identity,"variant_sha256":configs[arm],"observation":name,
                    "observation_sha256":digest(data)}

        def expect(runs, state, verdict=None):
            plan_file.write_text(json.dumps({"variants":configs,"planned":[slot],"runs":runs}),encoding="utf-8")
            result = evaluate(plan_file)
            if result["status"] != state or verdict and result["pair_outcomes"][slot["slot"]].get("B") != verdict:
                raise AssertionError(result)

        a,b = sample("A","OK"),sample("B","OK")
        expect([a,b],"PAIRED","PASS")
        expect([a],"INCOMPLETE")
        expect([a,{**b,"input_sha256":digest(b"different input")}],"INVALID")
        expect([a,b,b],"INVALID")
        expect([a,{**b,"observation_sha256":digest(b"old output")}],"INVALID")
        expect([a,sample("B","OK\n")],"PAIRED","REJECT")
        slot["case"] = "W02"
        a = sample("A",'{"net":70}')
        expect([a,sample("B",'{"net":70,"net":70}')],"PAIRED","REJECT")
        expect([a,sample("B",'{"net":70,"status":"ok"}')],"PAIRED","REJECT")
        expect([a,sample("B",'{"net":70}')],"PAIRED","PASS")
    print("9 项自测符合预期，包括缺组、异输入、重复试次、陈旧证据、精确短答和 JSON 格式。")


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    group=cli.add_mutually_exclusive_group(required=True)
    group.add_argument("--plan",type=Path)
    group.add_argument("--self-test",action="store_true")
    opt=cli.parse_args()
    if opt.self_test:
        self_test()
        return 0
    try:
        result=evaluate(opt.plan)
    except (ValueError, OSError, TypeError, AttributeError) as exc:
        print(json.dumps({"status":"INVALID","error":str(exc)},ensure_ascii=False))
        return 1
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return {"PAIRED":0,"INVALID":1,"INCOMPLETE":2}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
