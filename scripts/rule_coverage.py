#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rule coverage manifest builder & verifier for all 55 rules (HYG-15, Rule-36..55, M01-M35).

Enforcement layers are multi-dimensional (`gates[]` in rule-register schema 3): a rule may carry
machine + human + host gates simultaneously (e.g. Rule-52). A single `mode` never represents a mixed rule.
Layer coverages are reported SEPARATELY and never summed into 100%:
- machine gates require REAL executed positive and negative test results (executed=True, passed=True);
- human gates report structured review binding (rationale/authority/boundary test) separately from semantic
  human judgement (which is never claimed machine-verified);
- host gates report protocol test coverage separately from live host runtime verification; missing host
  runtime receipts are UNVERIFIABLE and never counted as host PASS or machine PASS.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
from pathlib import Path

RULE_IDS = {f"M{i:02d}" for i in range(1, 36)} | {f"Rule-{i}" for i in range(36, 56)}
LAYERS = ("machine", "human", "host")
GATE_REQUIRED = ("gate", "dimension", "entry", "entry_script", "failure_behavior", "decision_authority",
                 "positive_test_id", "negative_test_id", "test_file")
ROW_EXTRA_REQUIRED = ("positive", "negative", "failure_behavior", "decision_authority")


def _canon(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha(obj) -> str:
    return hashlib.sha256(_canon(obj)).hexdigest()


def row_digest(row: dict) -> str:
    payload = {
        "id": row["id"], "trigger": row["applies_when"], "policy_outcome": row["oracle"],
        "layers": [g["gate"] for g in row["gates"]], "gates": row["gates"],
        "decision_authority": row["decision_authority"], "entry": row["entry"],
        "failure_behavior": row["failure_behavior"], "positive_test_id": row["gates"][0]["positive_test_id"],
    }
    return _sha(payload)


def manifest_row_from_register(row: dict) -> dict:
    layers = sorted({g["gate"] for g in row["gates"]}, key=lambda x: LAYERS.index(x))
    # Rule-level positive/negative test IDs: machine gate IDs if present, else primary gate IDs
    mg = next((g for g in row["gates"] if g["gate"] == "machine"), row["gates"][0])
    host_profiles = []
    for g in row["gates"]:
        for hp in (g.get("host_profiles") or []):
            if hp not in host_profiles:
                host_profiles.append(hp)
    return {
        "id": row["id"],
        "trigger": row["applies_when"],
        "policy_outcome": row["oracle"],
        "enforcement_layers": layers,
        "decision_authority": row["decision_authority"],
        "entry": row["entry"],
        "failure_behavior": row["failure_behavior"],
        "positive_test_id": mg["positive_test_id"],
        "negative_test_id": mg["negative_test_id"],
        "evidence_digest": row_digest(row),
        "host_profiles": host_profiles or ["workbuddy"],
        "gates": json.loads(json.dumps(row["gates"], ensure_ascii=False)),
        "human_review_bound_only": any(g["gate"] == "human" for g in row["gates"]),
        "host_live_status": "UNVERIFIABLE（除带真实宿主触发日志的 host receipt 外，host 运行时状态不计入 PASS）"
        if "host" in layers else "N/A（不含 host 层判据）",
    }


def build_manifest(root: Path) -> dict:
    root = Path(root)
    data = json.loads((root / "templates/rule-register.json").read_text("utf-8"))
    rows = [manifest_row_from_register(r) for r in data["rules"]]
    rows.sort(key=lambda r: (0 if r["id"].startswith("M") else 1, int(r["id"].split("-")[1]) if "-" in r["id"] else int(r["id"][1:])))
    # Keep canonical M01..M35 then Rule-36..Rule-55 order
    def sort_key(r):
        i = r["id"]
        return (0, int(i[1:])) if i.startswith("M") else (1, int(i.split("-")[1]))
    rows.sort(key=sort_key)
    return {"schema": 1, "total_rules": len(rows), "layer_semantics": "multi-label non-additive",
            "rules": rows, "manifest_sha256": _sha(rows)}


def _symbol_in_script(scripts_dir: Path, script_name: str, entry: str) -> tuple[bool, str]:
    p = scripts_dir / script_name
    if not p.is_file():
        return False, f"入口脚本不存在：scripts/{script_name}"
    if "::" in entry:
        sym = entry.split("::", 1)[1].strip()
        sym = sym.split("(")[0].strip()
        if sym and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", sym):
            txt = p.read_text("utf-8", errors="replace")
            if not re.search(rf"(?:def\s+{re.escape(sym)}\b|{re.escape(sym)}\s*[=:(])", txt):
                return False, f"入口符号 {sym} 在 scripts/{script_name} 中不存在"
    return True, ""


def validate_register_structure(root: Path) -> tuple[list[str], dict]:
    """Static structural verification of rule-register + rule-coverage-manifest. Returns (errors, metrics)."""
    root = Path(root)
    errors = []
    metrics = {}
    try:
        data = json.loads((root / "templates/rule-register.json").read_text("utf-8"))
    except Exception as exc:
        return [f"rule-register.json 不可读：{exc}"], {}

    if data.get("schema") != 3:
        errors.append("rule-register.json schema 必须为 3（多维 gates[] 台账）")
    rows = data.get("rules") or []
    ids = [r.get("id") for r in rows]
    if len(rows) != 55 or set(ids) != RULE_IDS or len(set(ids)) != len(ids):
        errors.append("规则台账必须为恰好 55 条 M01–M35 + Rule-36–55 且无重号")

    layer_gate_counts = {k: 0 for k in LAYERS}
    machine_rules, human_rules, host_rules = set(), set(), set()
    machine_gates_with_testids = 0

    for row in rows:
        rid = str(row.get("id") or "?")
        base_fields = ("purpose", "action", "oracle", "verification", "applies_when", "stage", "evidence") + ROW_EXTRA_REQUIRED
        for k in base_fields:
            if not isinstance(row.get(k), str) or not row[k].strip():
                errors.append(f"{rid} 缺必填字段或为空：{k}")
        if row.get("legacy_unmapped") or str(row.get("migration_status") or "") == "legacy_unmapped":
            errors.append(f"{rid} 仍为 legacy_unmapped，禁止 release PASS")
        if not isinstance(row.get("field_cards"), list):
            errors.append(f"{rid} field_cards 必须为列表")
        mode = row.get("mode")
        if mode not in LAYERS:
            errors.append(f"{rid} mode 非法：{mode}")
        script = row.get("script")
        if script is not None:
            if not isinstance(script, str) or not re.fullmatch(r"[A-Za-z0-9_]+\.py", script) or not (root / "scripts" / script).is_file():
                errors.append(f"{rid} 引用 script 不存在或位置非法：{script}")

        gates = row.get("gates")
        if not isinstance(gates, list) or not gates:
            errors.append(f"{rid} gates 必须为非空数组（多维门）")
            continue
        gtypes = []
        seen_pt, seen_nt = set(), set()
        for g in gates:
            if not isinstance(g, dict):
                errors.append(f"{rid} gate 条目非对象")
                continue
            for k in GATE_REQUIRED:
                if k not in g or (isinstance(g.get(k), str) and not g[k].strip()):
                    errors.append(f"{rid} gate 缺必填字段：{k}")
            gtype = g.get("gate")
            if gtype not in LAYERS:
                errors.append(f"{rid} gate.gate 非法：{gtype}")
                continue
            if gtype not in gtypes:
                gtypes.append(gtype)
            layer_gate_counts[gtype] += 1
            if gtype == "machine":
                machine_rules.add(rid)
                machine_gates_with_testids += 1
            elif gtype == "human":
                human_rules.add(rid)
                if not str(g.get("human_review_rationale") or "").strip():
                    errors.append(f"{rid} human gate 缺 human_review_rationale（须写明人工裁决理由与机器边界）")
            elif gtype == "host":
                host_rules.add(rid)
                if not isinstance(g.get("host_profiles"), list) or not g["host_profiles"]:
                    errors.append(f"{rid} host gate 缺非空 host_profiles 列表")
                if "UNVERIFIABLE" not in str(g.get("unverified_policy") or ""):
                    errors.append(f"{rid} host gate 缺 unverified_policy=UNVERIFIABLE 声明")

            pt, nt = g.get("positive_test_id"), g.get("negative_test_id")
            if pt and (pt in seen_pt):
                errors.append(f"{rid} 重复 positive_test_id：{pt}")
            if nt and (nt in seen_nt):
                errors.append(f"{rid} 重复 negative_test_id：{nt}")
            seen_pt.add(pt)
            seen_nt.add(nt)

            escript = g.get("entry_script")
            e = g.get("entry")
            tfile = g.get("test_file")
            if isinstance(escript, str) and escript and isinstance(e, str):
                ok_s, msg_s = _symbol_in_script(root / "scripts", escript, e)
                if not ok_s:
                    errors.append(f"{rid} {gtype}: {msg_s}")
            else:
                errors.append(f"{rid} {gtype}: entry_script/entry 非法")
            if isinstance(tfile, str) and tfile:
                tp = root / "scripts" / tfile
                if not tp.is_file():
                    errors.append(f"{rid} 测试文件不存在：{tfile}")
                else:
                    tsrc = tp.read_text("utf-8", errors="replace")
                    if isinstance(pt, str) and pt not in tsrc:
                        errors.append(f"{rid} positive_test_id={pt} 未在 {tfile} 中出现（孤儿测试 ID）")
                    if isinstance(nt, str) and nt not in tsrc:
                        errors.append(f"{rid} negative_test_id={nt} 未在 {tfile} 中出现（孤儿测试 ID）")
        # Mixed gates must not be represented by a single mode
        if "machine" in gtypes and mode == "human" and rid == "Rule-52":
            errors.append("Rule-52 为混合规则，gates 应完整包含 machine/human/host")
        if rid == "Rule-52" and set(gtypes) != {"machine", "human", "host"}:
            errors.append("Rule-52 gates 必须同时含 machine、human、host 三层（禁止单一层冒充混合规则）")

    # Manifest cross-check
    mpath = root / "templates/rule-coverage-manifest.json"
    if not mpath.is_file():
        errors.append("缺少 templates/rule-coverage-manifest.json")
    else:
        try:
            m = json.loads(mpath.read_text("utf-8"))
            mrows = m.get("rules") or []
            mids = [r.get("id") for r in mrows]
            if len(mids) != len(set(mids)):
                errors.append("rule-coverage-manifest.json 存在重复覆盖 ID")
            if set(mids) != RULE_IDS:
                orphans = set(mids) - RULE_IDS
                missing = RULE_IDS - set(mids)
                errors.append(f"覆盖清单与 55 条规则集合不符（孤儿 ID={sorted(orphans)}；缺失 ID={sorted(missing)}）")
            reg_by_id = {r["id"]: r for r in rows}
            expected_rows = {r["id"]: manifest_row_from_register(r) for r in rows}
            for mr in mrows:
                mid = mr.get("id")
                if mid not in expected_rows:
                    continue
                exp = expected_rows[mid]
                if mr.get("evidence_digest") != exp["evidence_digest"]:
                    errors.append(f"覆盖清单 {mid} evidence_digest 与 rule-register 不一致（台账改了未同步 manifest）")
                for k in ("trigger", "policy_outcome", "decision_authority", "entry", "failure_behavior"):
                    if mr.get(k) != exp[k]:
                        errors.append(f"覆盖清单 {mid} 字段 {k} 与台账不一致")
            if m.get("manifest_sha256"):
                expect_msha = _sha(mrows)
                if m.get("manifest_sha256") != expect_msha:
                    errors.append("rule-coverage-manifest.json 自身 manifest_sha256 校验失败（文件被篡改）")
        except Exception as exc:
            errors.append(f"rule-coverage-manifest.json 解析失败：{exc}")

    metrics = {
        "total_rules": len(rows),
        "mode_counts": {k: sum(1 for r in rows if r.get("mode") == k) for k in LAYERS},
        "layer_gate_counts": layer_gate_counts,
        "rules_with_layer": {"machine": len(machine_rules), "human": len(human_rules), "host": len(host_rules)},
        "layer_overlap_note": "多层规则同时计入各层，三层计数之和可大于 55，不可相加当总覆盖率",
        "machine_layer_count_in_gates": machine_gates_with_testids,
    }
    return errors, metrics


def verify_with_run_results(root: Path, run_results: dict) -> tuple[list[str], dict]:
    """Verify release coverage with REAL executed test results from test_rule_coverage.py --json-out."""
    errors, metrics = validate_register_structure(root)
    if not isinstance(run_results, dict) or not isinstance(run_results.get("results"), dict):
        return errors + ["缺少 test_rule_coverage 运行结果 results 字典"], metrics
    results = run_results["results"]
    data = json.loads((Path(root) / "templates/rule-register.json").read_text("utf-8"))

    machine_total = machine_ok = 0
    human_total = human_bound_ok = 0
    host_total = host_proto_ok = 0

    for row in data["rules"]:
        for g in row["gates"]:
            pt, nt = g["positive_test_id"], g["negative_test_id"]
            pr = results.get(pt)
            nr = results.get(nt)
            for tag, tid, rec in (("positive", pt, pr), ("negative", nt, nr)):
                if not isinstance(rec, dict):
                    errors.append(f"规则 {row['id']} {g['gate']} 的 {tag} 测试 {tid} 未执行（运行结果缺该 ID）")
                    continue
                if rec.get("executed") is not True:
                    errors.append(f"规则 {row['id']} {tag} 测试 {tid} executed != True")
                if rec.get("passed") is not True or rec.get("exit_code") != 0:
                    errors.append(f"规则 {row['id']} {tag} 测试 {tid} 未通过：exit={rec.get('exit_code')} detail={str(rec.get('detail'))[:120]}")
            gt = g["gate"]
            both_ok = (isinstance(pr, dict) and pr.get("executed") and pr.get("passed")
                       and isinstance(nr, dict) and nr.get("executed") and nr.get("passed"))
            if gt == "machine":
                machine_total += 1
                machine_ok += int(both_ok)
            elif gt == "human":
                human_total += 1
                human_bound_ok += int(both_ok and bool(g.get("human_review_rationale")))
            elif gt == "host":
                host_total += 1
                host_proto_ok += int(both_ok)

    rates = {
        "machine_verified_ratio": round(machine_ok / machine_total, 6) if machine_total else None,
        "machine_verified_gates": f"{machine_ok}/{machine_total}",
        "human_structured_binding_ratio": round(human_bound_ok / human_total, 6) if human_total else None,
        "human_structured_binding_gates": f"{human_bound_ok}/{human_total}（注意：仅代表结构/边界绑定与人工理由已登记，不代表机器判定语义成立）",
        "host_protocol_tested_ratio": round(host_proto_ok / host_total, 6) if host_total else None,
        "host_protocol_tested_gates": f"{host_proto_ok}/{host_total}（隔离协议实测比例；真实宿主未触发的运行态仍标 UNVERIFIABLE）",
        "host_live_runtime_unverifiable_policy": "任何 host 层真实运行态若无宿主真实事件日志一律 UNVERIFIABLE，绝不折算成 machine PASS 或 human PASS",
    }
    metrics["layer_coverage_rates"] = rates
    metrics["coverage_complete"] = not errors and machine_ok == machine_total
    return errors, metrics


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Verify 55-rule multi-layer coverage manifest")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    ap.add_argument("--run-results", help="test_rule_coverage --json-out 生成的运行结果 JSON")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        import tempfile
        root = Path(args.root)
        with tempfile.TemporaryDirectory(prefix="rc-selftest-") as td:
            # Build a minimal stage copy of templates needed
            st = Path(td)
            (st / "templates").mkdir()
            (st / "examples/wb-pilot").mkdir(parents=True)
            (st / "scripts").mkdir()
            for fn in ("rule-register.json", "rule-coverage-manifest.json"):
                (st / "templates" / fn).write_bytes((root / "templates" / fn).read_bytes())
            shutil.copyfile(root / "examples/wb-pilot/试验卡.json", st / "examples/wb-pilot/试验卡.json")
            # Link needed scripts via copy of referenced small scripts (or run validate on real root for positive)
            pos_err, pos_m = validate_register_structure(root)
            assert pos_err == [], pos_err[:5]
            # Negative 1: tamper manifest ID -> orphan error
            bad = json.loads((st / "templates/rule-coverage-manifest.json").read_text("utf-8"))
            bad["rules"][0]["id"] = "ORPHAN-99"
            bad["manifest_sha256"] = _sha(bad["rules"])
            (st / "templates/rule-coverage-manifest.json").write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
            # Also link scripts referenced by register into stage so only manifest fails
            import shutil as _sh
            reg = json.loads((st / "templates/rule-register.json").read_text("utf-8"))
            linked = set()
            for r in reg["rules"]:
                if r.get("script"):
                    linked.add(r["script"])
                for g in r["gates"]:
                    linked.add(g["entry_script"])
                    linked.add(g["test_file"])
            for s in linked:
                sp = root / "scripts" / s
                if sp.is_file() and not (st / "scripts" / s).is_file():
                    (st / "scripts" / s).parent.mkdir(parents=True, exist_ok=True)
                    _sh.copyfile(sp, st / "scripts" / s)
            neg_err, _ = validate_register_structure(st)
            assert any("孤儿" in e or "不符" in e for e in neg_err), neg_err[:3]
        print("[PASS] rule_coverage self-test: manifest match positive + orphan/tamper negative passed")
        return 0
    run_results = json.loads(Path(args.run_results).read_text("utf-8")) if args.run_results else None
    if run_results:
        errs, m = verify_with_run_results(args.root, run_results)
    else:
        errs, m = validate_register_structure(args.root)
    print(json.dumps({"pass": not errs, "errors": errs[:30], "metrics": m}, ensure_ascii=False, indent=2))
    return 0 if not errs else 1


if __name__ == "__main__":
    import shutil
    raise SystemExit(main())
