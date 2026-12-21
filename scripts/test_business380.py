"""Offline five-line tests for the v3.8 acceptance checks. No user approval is issued."""
import argparse
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import accept
from protocol_lib import state


def exercise(art):
    records = []

    def write(name, text):
        (art / name).write_text(text, encoding="utf-8", newline="\n")

    def probe(case, check, expect, expected, *, objective=None, formal=False):
        contract = {"task_id":"demo", "revision":"one", "required":[{"id":"B-01", "check":check, "expect":expect}]}
        if objective:
            contract["objective"] = objective
        observed, rows, _ = accept.run_contract(contract, art)
        note = rows[0]["reason"]
        if formal and observed == "PASS":
            try:
                accept.formal_quality(contract, rows)
            except ValueError as error:
                observed, note = "UNVERIFIABLE", str(error)
        records.append({"case":case, "expected":expected, "actual":observed, "reason":note})

    ledger = {"file":"原始.csv", "deliverable":"账单.md", "total":"105", "display_unit":"元", "period_label":"本月"}
    write("原始.csv", "金额,状态\n105,已确认\n")
    for case, text, result in [
        ("O-unit", "本月应付合计：105 万元", "UNVERIFIABLE"),
        ("O-comparison", "上月应付：50 元，本月应付：105 元", "PASS"),
        ("O-wrong-period", "本月应付：50 元，上月应付：105 元", "REJECT"),
        ("O-ambiguous", "本月应付：105 元，本月应付：50 元", "UNVERIFIABLE"),
    ]:
        write("账单.md",text)
        probe(case,"ledger_total",ledger,result)
    write("账单.md","本月应付：105 元")
    write("原始.csv","金额,金额,状态\n205,105,已确认\n")
    probe("O-duplicate-header","ledger_total",ledger,"UNVERIFIABLE")
    write("原始.csv","金额,状态\n105,已确认,1\n")
    probe("O-shifted-row","ledger_total",ledger,"UNVERIFIABLE")
    write("原始.csv","金额,状态\n105,已确认\n")
    write("账单.json",json.dumps({"period":"上月","unit":"元","sum":105},ensure_ascii=False))
    structured = dict(ledger,deliverable="账单.json",deliverable_field="sum",period_field="period",unit_field="unit")
    probe("O-json-period","ledger_total",structured,"UNVERIFIABLE")
    write("账单.json",json.dumps({"period":"本月","unit":"元","sum":105},ensure_ascii=False))
    probe("O-json-positive","ledger_total",structured,"PASS")

    write("A.md","原件1")
    write("B.md","原件2")
    write("报告.md","- 收入是 105 [S1]\n- 收入是 105 [S2]\n[S1] A.md\n[S2] B.md")
    citations = {"file":"报告.md","min_roots":2}
    probe("R-duplicate-claim","claims_sourced",citations,"REJECT")
    write("报告.md","- 收入是 105 [S1] [S2]\n[S1] A.md\n[S2] B.md")
    probe("R-independent","claims_sourced",citations,"PASS")
    probe("R-under-count","claims_sourced",dict(citations,min_claims=2),"REJECT")
    write("B.md","原件1")
    probe("R-alias-copy","claims_sourced",dict(citations,upstream={"S1":"first","S2":"second"}),"REJECT")
    write("报告.md","- 收入是 105 [S1]\n[S1] A.md")
    write("A.md","")
    probe("R-empty-original","claims_sourced",{"file":"报告.md"},"UNVERIFIABLE")
    write("报告.md","- 数值见表 [S1] [S2]\n[S1] https://example.org/report?utm_source=a\n[S2] https://EXAMPLE.org/report/#table")
    probe("R-same-url","claims_sourced",citations,"REJECT")
    write("A.md","本期读数 7，上期读数 9")
    write("报告.md","本期读数 7")
    pair = dict(source="A.md",claim="报告.md",source_regex=r"读数 (\d+)",claim_regex=r"读数 (\d+)",period="本期")
    probe("R-multiple-periods","values_match",{"pairs":[pair]},"PASS")
    write("A.md","本期读数 7")
    write("报告.md","本期读数 7.9")
    probe("R-decimal-prefix","values_match",{"pairs":[pair]},"UNVERIFIABLE")
    probe("R-self-reference","values_match",{"pairs":[dict(pair,claim="A.md")]},"UNVERIFIABLE")
    probe("R-explicit-decimal","values_match",{"pairs":[dict(pair,claim_regex=r"读数 (\d+\.\d+)")]},"REJECT")

    write("entry.py","print(70)\n")
    exact = {"command":["python","-B","entry.py"],"stdout_exact":"70","entrypoint":"entry.py"}
    probe("E-real-entry","tests_pass",exact,"PASS",formal=True)
    probe("E-wrong-entry","tests_pass",dict(exact,entrypoint="other.py"),"REJECT")
    probe("E-inline-formal","tests_pass",{"command":["python","-c","print(70)"],"stdout_exact":"70"},"UNVERIFIABLE",formal=True)
    write("entry.py",'print(\'{"net":70,"bad":NaN}\')\n')
    structured = {"command":["python","entry.py"],"stdout_json":{"path":"net","equals":70}}
    probe("E-illegal-json","tests_pass",structured,"REJECT")
    write("entry.py",'print(\'{"net":70,"net":70}\')\n')
    probe("E-duplicate-json","tests_pass",structured,"REJECT")
    write("entry.py",'print(\'{"net":70}\')\n')
    probe("E-structured-positive","tests_pass",structured,"PASS",formal=True)

    # One controlled verification stub isolates the record checks. The signature integration
    # is tested separately by the v3.7 regression suite with throwaway receiver credentials.
    milestone = {"ids":["M1"],"count":1}
    with patch.object(state,"approve",return_value=(True,"fixture")), patch.dict(os.environ, ERP_APPROVER="receiver"):
        for name, owner, content, status, want in [
            ("P-wrong-owner","wrong","accepted","verified","REJECT"),
            ("P-empty-evidence","receiver","","verified","REJECT"),
            ("P-pending-status","receiver","accepted","pending","REJECT"),
            ("P-receiver","receiver","accepted","verified","PASS"),
        ]:
            write("里程碑.json",json.dumps([dict(id="M1",verified_by=owner,evidence="proof.txt",status=status)]))
            write("proof.txt",content)
            probe(name,"milestones",milestone,want,formal=True)
    palette = {"fg":"#000","bg":"#fff"}
    probe("D-unbound-swatch","contrast",palette,"UNVERIFIABLE")
    probe("D-palette","contrast",palette,"PASS",objective="palette")
    probe("D-palette-low","contrast",dict(palette,fg="#aaa"),"REJECT",objective="palette")
    snapshot = art.parent / "snapshot.json"
    snapshot.write_text("{}",encoding="utf-8")
    compare = {"mode":"snapshot", "snapshot":str(snapshot), "allowed":[art.name+"/"]}
    probe("F-snapshot-unbound", "diff_scope", compare, "UNVERIFIABLE", formal=True)
    compare["snapshot_sha256"] = state.file_sha(snapshot)
    probe("F-snapshot-bound", "diff_scope", compare, "PASS", formal=True)
    snapshot.write_text("{ }",encoding="utf-8")
    probe("F-snapshot-changed", "diff_scope", compare, "UNVERIFIABLE", formal=True)
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test",action="store_true",help="运行隔离夹具")
    parser.add_argument("--json",action="store_true",help="打印每条输入期望、实际结果和依据")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="erp-business-") as directory:
        art = Path(directory).resolve() / "delivery"
        art.mkdir()
        rows = exercise(art)
    failures = [r["case"] for r in rows if r["expected"]!=r["actual"]]
    if args.json:
        print(json.dumps({"cases":rows,"failed":failures},ensure_ascii=False,indent=2))
    else:
        print(f"five-line {len(rows)-len(failures)}/{len(rows)}, failed: {failures}")
    return int(bool(failures))


if __name__=="__main__":
    raise SystemExit(main())
