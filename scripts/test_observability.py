"""Regress version evidence, rule coverage, and the common archive's current record."""
import argparse
import json
import shutil
import tempfile
from pathlib import Path

import check_archive
import check_handoff
import prepack_check
import wb_trace
from protocol_lib import state


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    state.atomic_file(path, state.canonical(value))


def self_test(as_json=False):
    outcomes=[]

    def check(case, expected, actual):
        outcomes.append(dict(id=case, expected=expected, actual=actual, passed=expected==actual))

    with tempfile.TemporaryDirectory(prefix="erp-observations-") as temp:
        root=Path(temp)
        skill=root/"skill"
        skill.mkdir()
        (skill/"VERSION").write_text("3.8.0\n",encoding="utf-8")
        (skill/"SKILL.md").write_text("# 严谨研发协议 v3.8.0\n",encoding="utf-8")
        transcript=root/"transcript.jsonl"
        delivery=root/"delivery.jsonl"

        def rows(path, *values):
            path.write_bytes(b"\n".join(state.canonical(v) for v in values)+b"\n")

        alleged={"session_id":"s","generation_id":"g","type":"skill_injected","status":"delivered",
                 "skill":wb_trace.SKILL,"event_id":"E-001","version":"3.7.0"}
        rows(transcript,{"session_id":"s","type":"message","role":"assistant","content":"v3.8.0 L2"},alleged)
        check("P2-message-cannot-elevate","L0",wb_trace.version_evidence(log=transcript,session="s",generation="g")["level"])
        disk=wb_trace.version_evidence(skill,transcript,"s","g")
        check("P2-file-l1",["L1","3.8.0",False],[disk["level"],disk["disk"]["version"],disk["current_injection_known"]])
        call={"sessionId":"s","generation_id":"g","type":"function_call","name":"Skill","callId":"skill-1",
              "arguments":json.dumps({"skill":wb_trace.SKILL})}
        reply={"sessionId":"s","generation_id":"g","type":"function_call_result","callId":"skill-1","status":"completed",
               "output":{"text":"# 严谨研发协议 v3.7.0"}}
        rows(transcript,call,reply)
        result=wb_trace.version_evidence(skill,transcript,"s","g")
        check("P2-tool-result-is-l1",["L1","3.7.0",True],[result["level"],result["retrieval"]["version"],result["mismatch"]])
        rows(transcript,call,dict(reply,generation_id="past"))
        check("P2-mismatched-tool-request",None,wb_trace.version_evidence(skill,transcript,"s","g")["retrieval"])
        rows(delivery,alleged)
        result=wb_trace.version_evidence(skill,session="s",generation="g",delivery_log=delivery)
        check("P2-real-source-matching-request",["L2","E-001",True],[result["level"],result["injection"]["event_id"],result["mismatch"]])
        check("P2-no-cross-request-injection","L1",wb_trace.version_evidence(skill,session="s",generation="next",delivery_log=delivery)["level"])
        rows(delivery,dict(alleged,event_id=""))
        check("P2-missing-event-id","L0",wb_trace.version_evidence(session="s",generation="g",delivery_log=delivery)["level"])
        rows(delivery,alleged,dict(alleged,event_id="E-002",version="3.8.0"))
        result=wb_trace.version_evidence(skill,session="s",generation="g",delivery_log=delivery)
        check("P2-conflicting-injection",["L1",False,True],[result["level"],result["current_injection_known"],result["mismatch"]])
        disk_path=skill/"SKILL.md"
        disk_path.write_text("# 严谨研发协议 v3.6.8\n",encoding="utf-8")
        check("P2-disk-version-title-conflict",True,wb_trace.version_evidence(skill)["mismatch"])
        change={"session_id":"s","generation_id":"g","type":"file_write","status":"committed","event_id":"write-1"}
        rows(transcript,dict(change,path="PENDING.md"),dict(change,event_id="write-2",path="artifact.md"))
        check("A-order-positive","PASS",wb_trace.first_action(transcript,"s","g")["status"])
        rows(transcript,dict(change,path="artifact.md"),dict(change,event_id="write-2",path="PENDING.md"))
        check("A-order-late-checklist","REJECT",wb_trace.first_action(transcript,"s","g")["status"])
        check("A-order-missing-request","UNVERIFIABLE",wb_trace.first_action(transcript,"s","other")["status"])

        package=Path(__file__).resolve().parents[1]
        stage=root/"register"
        shutil.copytree(package/"templates",stage/"templates")
        shutil.copytree(package/"scripts",stage/"scripts",ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(package/"examples"/"wb-pilot",stage/"examples"/"wb-pilot")
        shutil.copyfile(package/"VERSION",stage/"VERSION")
        target=stage/"templates/rule-register.json"
        baseline=state.read_json(target)
        check("P5-26-of-55",[55,26,"PASS"],[prepack_check.rule_metrics(stage)["total"],prepack_check.rule_metrics(stage)["counts"]["machine"],prepack_check.check_rule_executability(stage)[0][0]])
        for case,change in (
                ("P5-missing-class",lambda data: data["rules"][0].pop("mode")),
                ("P5-phantom-checker",lambda data: data["rules"][-2].update(script="absent.py")),
                ("P5-downgrade",lambda data: [row.update(mode="human") for row in data["rules"] if row["mode"]=="machine"]),
                ("P5-missing-counterexample",lambda data: data["rules"][-1].pop("negative")),
                ("P5-no-placeholder-oracle",lambda data: data["rules"][-1].update(oracle=""))):
            data=json.loads(json.dumps(baseline))
            change(data)
            write(target,data)
            check(case,"FAIL",prepack_check.check_rule_executability(stage)[0][0])

        archive=root/"archive"
        archive.mkdir()
        write(archive/"task.json",{"task_id":"demo","status":"done"})
        (archive/"交接报告.md").write_text("summary\n",encoding="utf-8")
        files=[dict(path=p.name,sha256=state.file_sha(p)) for p in sorted(archive.iterdir())]
        write(archive/"MANIFEST.json",dict(schema=2,files=files))
        sums="\n".join(f"{row['sha256']}  {row['path']}" for row in files)
        sums+="\n"+state.file_sha(archive/"MANIFEST.json")+"  MANIFEST.json\n"
        (archive/"SHA256.txt").write_text(sums,encoding="utf-8")
        check("archive-real-digests","已证",check_archive.check_task(archive)[0])
        (archive/"SHA256.txt").write_text("a"*64+"  unknown.txt\n",encoding="utf-8")
        check("archive-decoy-hash","已证伪",check_archive.check_task(archive)[0])
        (archive/"SHA256.txt").write_text(sums,encoding="utf-8")
        (archive/"交接报告.md").write_text("changed",encoding="utf-8")
        check("archive-tamper","已证伪",check_archive.check_task(archive)[0])
        for folder,tid in (("trial-10","trial-10"),("trial-20","trial-20")):
            write(archive/folder/"task.json",{"task_id":tid})
            (archive/folder/"HANDOFF.md").write_text("status: in_progress\n",encoding="utf-8")
        check("handoff-no-prefix-match","task_id_miss",check_handoff.find_handoff(archive,"trial")[1])
        check("handoff-exact-id","trial-10",check_handoff.find_handoff(archive,"trial-10")[0].parent.name)
        check("handoff-no-mtime-guess","active_ambiguous",check_handoff.find_handoff(archive)[1])
    failed=[row for row in outcomes if not row["passed"]]
    if as_json:
        print(json.dumps({"cases":outcomes,"failed":failed},ensure_ascii=False,indent=2))
    else:
        for row in failed:
            print("[FAIL]",row)
        print(f"[{'FAIL' if failed else 'PASS'}] P2/P5/archive {len(outcomes)-len(failed)}/{len(outcomes)}")
    return int(bool(failed))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test",action="store_true")
    parser.add_argument("--json",action="store_true")
    raise SystemExit(self_test(parser.parse_args().json))
