"""Hard machine release & finding-closure gates (HYG-16, HYG-17, GATE-01, GATE-02, GATE-03).

Design principles:
- Structured findings and scope_coverage are first-class review inputs. Any open / unclosed /
  UNVERIFIABLE / unmapped-blocker finding or report-static blocker signal causes rejection (ValueError)
  BEFORE any QUALITY.json review result, snapshot, CURRENT.json or handoff receipt is written.
- Review reports can be generated deterministically from structured JSON with an embedded content hash;
  static scans catch unmapped BLOCKER / FAIL / UNVERIFIABLE / 未通过 / 待修复 signals (including 2-line split
  text) so a report cannot hide blockers outside structured findings.
- Finding ledger entries are NOT trusted by their `status` string alone: closed status is re-verified on
  every publish against actual resolution evidence files inside work and their recorded SHA-256 digests.
- Persistent review/closure budgets live in an ACID SQLite ledger inside base/.protocol-state (outside
  immutable snapshots) with BEGIN IMMEDIATE write transactions. Ticket/session/agent/version/repack/hold/
  replace-held/plan-text changes cannot reset counters. Counters are reconciled monotonically with any
  QUALITY.json/snapshot batch values (tampering JSON downward never lowers the DB high-water mark).
- Host hook states separate configured / enabled / approved_or_trusted / loaded / invoked / verified /
  last_event. verified=True with any UNKNOWN sub-state is rejected; UNKNOWN is reported UNVERIFIABLE.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

from protocol_lib import state

MAX_ROUNDS = 3
MAX_CLOSURE_ATTEMPTS = 3

NON_BLOCKING_SEVERITIES = {"info", "informational", "note", "notes", "suggestion", "nit", "nitpick"}
CLOSED_STATUS = {"closed", "resolved", "fixed", "verified-fixed"}
CLOSED_DISPOSITION = {"fixed", "resolved", "closed", "refuted", "verified-fixed"}
BLOCKING_SEVERITIES = {"blocker", "critical", "high", "medium", "fail", "failed", "defect", "evidence", "unverifiable", "error"}


def _sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _canon(obj) -> bytes:
    return state.canonical(obj)


def _norm_text(s) -> str:
    return " ".join(str(s or "").split()).strip()


def _safe_work_file(work: Path, ref: str) -> Path:
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError("证据路径不能为空")
    raw = ref.split("#", 1)[0].strip()
    p = (Path(work) / raw.replace("\\", "/")).resolve()
    root = Path(work).resolve()
    if p != root and root not in p.parents:
        raise ValueError(f"证据文件越出工作区：{ref}")
    if not p.is_file() or p.stat().st_size == 0:
        raise ValueError(f"证据文件不存在或为空：{ref}")
    return p


# ---------------------------------------------------------------------------
# Structured findings normalization and resolution proof re-verification
# ---------------------------------------------------------------------------

def _extract_raw_findings(request: dict) -> list:
    if not isinstance(request, dict):
        return []
    out = []
    for key in ("findings", "extra_findings"):
        v = request.get(key)
        if v is None:
            continue
        if not isinstance(v, list):
            raise ValueError(f"{key} 必须为数组")
        out.extend(v)
    sc = request.get("scope_coverage")
    if isinstance(sc, dict) and sc.get("findings") is not None:
        if not isinstance(sc["findings"], list):
            raise ValueError("scope_coverage.findings 必须为数组")
        out.extend(sc["findings"])
    return out


def is_finding_closed(work: Path, entry: dict) -> tuple[bool, str]:
    """Re-verify closure from actual on-disk resolution evidence (never trust status text alone)."""
    sev = str(entry.get("severity") or "blocker").lower()
    disp = str(entry.get("disposition") or "").lower()
    st = str(entry.get("status") or "").lower()
    if sev in NON_BLOCKING_SEVERITIES and st in ("closed", "resolved", "informational", "dismissed"):
        return True, ""
    claim_closed = st in CLOSED_STATUS or disp in CLOSED_DISPOSITION
    if not claim_closed:
        return False, f"状态未关闭（status={st!r}, disposition={disp!r}）"
    if not _norm_text(entry.get("root_cause")) or len(_norm_text(entry.get("root_cause"))) < 4:
        return False, "closed finding 缺少具体 root_cause（根因）"
    res = entry.get("resolution") if isinstance(entry.get("resolution"), dict) else {}
    ref = (res.get("evidence") if isinstance(res.get("evidence"), str) else None) or entry.get("resolution_evidence") \
        or (entry.get("evidence") if isinstance(entry.get("evidence"), str) and not entry.get("_evidence_is_failure") else None)
    if disp == "refuted":
        ref = res.get("evidence") if isinstance(res.get("evidence"), str) else (entry.get("refutation_evidence") or ref)
    if not ref:
        return False, "closed finding 缺少 resolution_evidence 证据文件引用"
    try:
        fp = _safe_work_file(work, ref)
    except ValueError as exc:
        return False, f"resolution 证据不可核：{exc}"
    actual_sha = state.file_sha(fp)
    declared_sha = res.get("evidence_file_sha256") or entry.get("resolution_sha256") or entry.get("resolution_evidence_sha256")
    if declared_sha and str(declared_sha) != actual_sha:
        return False, f"resolution 证据 SHA-256 与声明不符（证据已过期或被替换）：声明 {declared_sha} 实测 {actual_sha}"
    cmd = res.get("verify_command") or entry.get("verify_command")
    if not cmd or not str(cmd).strip():
        return False, "closed finding 缺少复验命令 verify_command"
    rc_val = res.get("exit_code", entry.get("exit_code", 0))
    if isinstance(rc_val, bool) or not isinstance(rc_val, int) or rc_val != 0:
        return False, f"resolution 复验 exit_code 非 0：{rc_val!r}"
    return True, ""


def normalize_finding(work: Path, plan: dict, raw, idx: int) -> dict:
    if not isinstance(raw, dict):
        raw = {"finding": str(raw), "severity": "blocker", "status": "open"}
    fid = str(raw.get("id") or raw.get("finding_id") or raw.get("sub_issue") or "").strip()
    desc = _norm_text(raw.get("finding") or raw.get("description") or raw.get("title") or raw.get("observation") or "")
    if not fid:
        fid = "F-" + hashlib.sha256(_canon({"desc": desc, "idx_hint": raw.get("item") or ""})).hexdigest()[:12]
    sev = str(raw.get("severity") or raw.get("kind") or "blocker").lower().strip()
    st = str(raw.get("status") or "").strip().lower()
    disp = str(raw.get("disposition") or "").strip().lower()

    res_raw = raw.get("resolution") if isinstance(raw.get("resolution"), dict) else {}
    res_ev = res_raw.get("evidence") if isinstance(res_raw.get("evidence"), str) else (
        raw.get("resolution_evidence") if isinstance(raw.get("resolution_evidence"), str) else None)

    # Evidence digest of the ORIGINAL finding (from file if given, else canonical finding payload)
    orig_ev_digest = ""
    orig_ref = raw.get("evidence") if isinstance(raw.get("evidence"), str) else None
    if orig_ref and not raw.get("resolution_evidence") == orig_ref:
        try:
            orig_ev_digest = state.file_sha(_safe_work_file(work, orig_ref))
        except ValueError:
            orig_ev_digest = ""
    if not orig_ev_digest:
        orig_ev_digest = hashlib.sha256(_canon({"id": fid, "finding": desc, "severity": sev})).hexdigest()

    item = raw.get("item") if isinstance(raw.get("item"), str) and raw.get("item") in (plan.get("items") or {}) else (
        fid if fid in (plan.get("items") or {}) else None)

    pt = raw.get("pass_test") if isinstance(raw.get("pass_test"), dict) else {}
    entry = {
        "id": fid,
        "finding": desc or fid,
        "severity": sev,
        "status": st or ("open" if sev in BLOCKING_SEVERITIES or sev not in NON_BLOCKING_SEVERITIES else "open"),
        "disposition": disp or ("open" if not st else st),
        "item": item,
        "root_cause": _norm_text(raw.get("root_cause")),
        "required_gate_ids": [str(x) for x in (raw.get("required_gate_ids") or [fid])],
        "expected": _norm_text(raw.get("expected")),
        "positive": _norm_text(raw.get("positive") or pt.get("positive")),
        "negative": _norm_text(raw.get("negative") or pt.get("negative")),
        "verify_command": _norm_text(raw.get("verify_command") or raw.get("verify_by") or pt.get("verify_by")),
        "original_evidence_digest": orig_ev_digest,
        "original_evidence_ref": orig_ref,
        "resolution": {
            "evidence": res_ev,
            "evidence_file_sha256": res_raw.get("evidence_file_sha256") or raw.get("resolution_sha256"),
            "verify_command": res_raw.get("verify_command") or raw.get("resolution_verify_command") or raw.get("verify_command"),
            "exit_code": res_raw.get("exit_code", raw.get("resolution_exit_code", raw.get("exit_code", 0))),
        },
        "resolution_sha256": raw.get("resolution_sha256") or res_raw.get("evidence_file_sha256"),
        "resolution_evidence": res_ev,
    }
    # If status explicitly open / fail / unverifiable, force open even if disposition omitted
    if st in ("open", "fail", "failed", "unverifiable", "pending") or disp in ("open", "pending", "fail", "failed", "unverifiable"):
        entry["status"] = "open"
        entry["disposition"] = "open"
    # Keep top-level evidence_sha keys readable for is_finding_closed
    entry["evidence_sha256"] = None
    ok_closed, why = is_finding_closed(work, entry)
    # A non-blocking severity (info/note) with no resolution claim is still non-blocking
    if sev in NON_BLOCKING_SEVERITIES and (st in CLOSED_STATUS or st in ("informational", "dismissed") or disp in CLOSED_DISPOSITION):
        ok_closed = True
        why = ""
    if ok_closed:
        entry["status"] = "closed"
        # Bind verified resolution file digest from disk for downstream re-verification
        try:
            fp = _safe_work_file(work, res_ev)
            entry["resolution"]["evidence_file_sha256"] = state.file_sha(fp)
            entry["resolution_sha256"] = entry["resolution"]["evidence_file_sha256"]
        except ValueError:
            pass
    else:
        entry["status"] = "open"
        entry["open_reason"] = why or raw.get("open_reason") or "未关闭的发现"
        # For open findings, preserve any declared resolution_evidence only as reference (never marks closed)
    # Strip internal helper keys not meant for canonical ledger comparison
    entry.pop("evidence_sha256", None)
    return entry


# ---------------------------------------------------------------------------
# Report generation from structured JSON + static blocker scan (no hidden text blockers)
# ---------------------------------------------------------------------------

REPORT_HASH_PREFIX = "<!-- structured-review-sha256: "
BLOCKER_LINE_RE = re.compile(r"(?i)(?:\bBLOCKER\b|\bUNVERIFIABLE\b|\bREJECTED\b|\bFAIL\b|未通过|待修复|open\s+blocker)")
ID_IN_LINE_RE = re.compile(r"\b(?:HYG-\d{2,3}|GATE-\d{2,3}|R\d+-\d+(?:-SEC-\d+)?|K-\d{1,4}|F-[0-9a-f]{12}|M\d{2})\b")


def generate_review_report(structured: dict) -> str:
    """Deterministically render a markdown review report from structured JSON with hash footer."""
    payload_hash = _sha256_bytes(_canon(structured))
    lines = [
        "# 独立审核结构化报告（由 finding_gate.generate_review_report 生成）",
        "",
        f"- 审核编号 review_no: {structured.get('review_no', 0)}",
        f"- 审核模式 review_mode: {structured.get('review_mode', 'ordinary')}",
        f"- 批次 batch_id: {structured.get('batch_id') or 'none'}",
        f"- 判据总数 items_total: {structured.get('items_total', 0)}",
        f"- 未关闭阻断数 open_blockers: {len(structured.get('open_blockers') or [])}",
        f"- 未关闭发现 open_blockers: {len(structured.get('open_blockers') or [])} 项",
        "",
        "## 判据逐项结果",
    ]
    for row in structured.get("checks") or []:
        outcome = str(row.get("outcome") or "").upper()
        lines.append(f"- [{'PASS' if outcome == 'PASS' else 'BLOCKER'}] {row.get('id')} outcome={row.get('outcome')} — {row.get('observed') or row.get('observation') or ''}")
    if structured.get("open_blockers"):
        lines.extend(["", "## 结构化阻断与开放发现"])
        for b in structured["open_blockers"]:
            bid = b.get("id") if isinstance(b, dict) else str(b)
            desc = (b.get("observation") or b.get("finding") or b.get("expected") or "") if isinstance(b, dict) else ""
            lines.append(f"- [BLOCKER] {bid} — {desc}")
    if structured.get("findings"):
        lines.extend(["", "## 结构化发现账本"])
        for f in structured["findings"]:
            st = "CLOSED" if f.get("status") == "closed" else "BLOCKER"
            lines.append(f"- [{st}] {f.get('id')} status={f.get('status')} — {f.get('finding', '')[:200]}")
    lines.extend(["", f"{REPORT_HASH_PREFIX}{payload_hash} -->", ""])
    return "\n".join(lines)


def _is_report_blocker_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    low = s.lower()
    # Exclude explicit zero-blocker summary lines and template label lines
    zero_markers = ('"blockers": []', "'blockers': []", "open_blockers: 0", "open_blockers=0",
                    "open blockers: 0", "open_blockers: 0", "未关闭阻断数: 0", "未关闭阻断数:0",
                    "0 项阻断", "阻断数 0", "blockers=0")
    if any(m in low for m in zero_markers):
        return False
    if s.startswith("- [PASS]") or s.startswith("- PASS"):
        return False
    # Pass_test negative-case expectation text is specification, not a review finding
    if ("负例" in s or "negative" in low or "拒绝信号" in s or "pass_test" in low) and ("预期" in s or "expected" in low or "应拒绝" in s or "拒绝" in s):
        # Still flag if explicitly marked as finding/blocker
        if "- [BLOCKER]" not in s and "[BLOCKER]" not in s and not low.startswith("blocker"):
            return False
    # Lines like `negative: ...未通过...` are criteria specs, not open findings
    if re.match(r"^(?:-\s*)?(?:negative|负例|pass_test|negative_case)\s*[:：]", s, re.I):
        return False
    return bool(BLOCKER_LINE_RE.search(s))


def scan_report_blockers(text: str) -> list[dict]:
    if not isinstance(text, str) or not text.strip():
        return []
    raw_lines = text.splitlines()
    # Also collapse line breaks inside words like 未\n通过 by checking joined sliding window
    signals = []
    seen = set()

    def add_signal(sample: str, extra_text: str = ""):
        s_clean = _norm_text(sample)[:300]
        comb = sample + "\n" + extra_text
        ids = sorted(set(ID_IN_LINE_RE.findall(comb)))
        key = (s_clean, tuple(ids))
        if key not in seen:
            seen.add(key)
            signals.append({"text": s_clean, "ids": ids})

    for i, ln in enumerate(raw_lines):
        if _is_report_blocker_line(ln):
            add_signal(ln, raw_lines[i + 1] if i + 1 < len(raw_lines) else "")
        # Catch split keyword across adjacent lines (e.g. 'BLOCK' + 'ER', '未' + '通过', 'HYG-05' on prev line + 'BLOCKER' on next)
        if i + 1 < len(raw_lines):
            nxt = raw_lines[i + 1]
            joined = ln.strip() + nxt.strip()
            if re.search(r"(?i)(?<![A-Za-z_])(?:BLOCKER|UNVERIFIABLE|REJECTED|FAIL)(?![A-Za-z_])|未通过|待修复", joined) and not _is_report_blocker_line(ln):
                if not any(x in nxt for x in ("pass_test", "negative", "负例", "预期")):
                    add_signal(ln.strip() + " " + nxt.strip())
            # Catch ID on previous line and blocker marker on this line
            if ID_IN_LINE_RE.search(ln) and re.search(r"(?i)^\s*(?:[-*]\s*)?(?:BLOCKER|FAIL|UNVERIFIABLE)\b|^\s*未通过|^\s*待修复", nxt):
                add_signal(ln.strip() + " " + nxt.strip())
    return signals


def _read_report_texts(work: Path, request: dict) -> list[tuple[str, str | None, str | None]]:
    """Return list of (label, text, file_sha256) from request report fields."""
    found = []
    for k in ("report_text", "final_report_text", "review_report_text"):
        v = request.get(k)
        if isinstance(v, str) and v.strip():
            found.append((k, v, hashlib.sha256(v.encode("utf-8")).hexdigest()))
    for k in ("report_path", "report_file", "final_report"):
        v = request.get(k)
        if isinstance(v, str) and v.strip():
            fp = _safe_work_file(work, v)
            raw = fp.read_bytes()
            found.append((k, raw.decode("utf-8-sig", errors="replace"), _sha256_bytes(raw)))
    if isinstance(request.get("report"), str) and request["report"].strip():
        s = request["report"]
        cand = (Path(work) / s).resolve()
        if ("\n" not in s and len(s) < 260 and cand.is_file()):
            raw = cand.read_bytes()
            found.append(("report(file)", raw.decode("utf-8-sig", errors="replace"), _sha256_bytes(raw)))
        else:
            found.append(("report", s, hashlib.sha256(s.encode("utf-8")).hexdigest()))
    return found


def pre_review_validate(base: Path | None, work: Path, plan: dict, request: dict, checks_map: dict | None) -> dict:
    """Validate structured findings + scope_coverage + report consistency BEFORE any state write.

    Raises ValueError on any open/unclosed/unverifiable extra finding, missing scope field mapping,
    or unmapped static blocker text in the report.
    """
    if not isinstance(request, dict):
        raise ValueError("review/self-check 请求必须是 JSON 对象")
    raw_findings = _extract_raw_findings(request)
    norm_findings = [normalize_finding(work, plan, raw, i) for i, raw in enumerate(raw_findings)]
    # Duplicate IDs in findings are rejected (no ambiguous two rows for same stable finding ID)
    seen_ids = set()
    for f in norm_findings:
        if f["id"] in seen_ids:
            raise ValueError(f"结构化 findings 中存在重复 ID：{f['id']}")
        seen_ids.add(f["id"])

    # scope_coverage consistency
    sc = request.get("scope_coverage")
    coverage_ids = None
    if sc is not None:
        if not isinstance(sc, dict):
            raise ValueError("scope_coverage 必须为对象")
        for k in ("issue_ids", "required_issue_ids", "coverage_ids"):
            if k in sc and sc[k] is not None:
                if not isinstance(sc[k], list) or any(not isinstance(x, str) for x in sc[k]):
                    raise ValueError(f"scope_coverage.{k} 必须为字符串数组")
                ids_set = set(sc[k])
                if len(sc[k]) != len(ids_set):
                    raise ValueError(f"scope_coverage.{k} 存在重复 ID")
                coverage_ids = ids_set
        bc = sc.get("open_blocker_count", sc.get("blocker_count"))
        if isinstance(bc, int) and not isinstance(bc, bool) and bc < 0:
            raise ValueError("scope_coverage.blocker_count 不能为负")

    open_extra = [f for f in norm_findings if f["status"] != "closed"]
    report_texts = _read_report_texts(work, request)
    report_blocker_signals = []
    for label, text, sha in report_texts:
        if isinstance(request.get("report_sha256"), str) and label != "report_text":
            if request["report_sha256"] != sha:
                raise ValueError(f"审核报告文件 sha256 与请求 report_sha256 不符：{label}")
        sigs = scan_report_blockers(text)
        # Verify structured hash footer if present (tamper-evident report binding)
        if REPORT_HASH_PREFIX in text:
            m = re.search(re.escape(REPORT_HASH_PREFIX) + r"([0-9a-f]{64})", text)
            # Allow review request's own payload to be checked against structure when reviewer supplies structured_core
            if request.get("structured_report") and m:
                exp_hash = _sha256_bytes(_canon(request["structured_report"]))
                if m.group(1) != exp_hash:
                    raise ValueError("报告内嵌 structured-review-sha256 与结构化审核数据不匹配（报告被改写过）")
        report_blocker_signals.extend([(label, s) for s in sigs])

    norm_by_id = {f["id"]: f for f in norm_findings}
    report_unmapped = []
    for label, s in report_blocker_signals:
        ids_in_line = s["ids"]
        # If every ID on this line belongs to a closed structured finding AND line does not say open/unresolved now...
        # Be strict: a line explicitly saying BLOCKER/未通过/待修复 about an ID is a report-level blocker claim.
        if not ids_in_line:
            report_unmapped.append(f"{label}: {s['text']}")
        else:
            missing_or_closed = []
            for rid in ids_in_line:
                # IDs may be criterion IDs that also failed in checks_map (already in checks blockers if outcome != pass)
                if checks_map and rid in checks_map and checks_map[rid].get("outcome", "pass") != "pass":
                    continue
                if rid not in norm_by_id or norm_by_id[rid]["status"] != "closed":
                    missing_or_closed.append(rid)
            if missing_or_closed:
                report_unmapped.append(f"{label}（关联 {','.join(missing_or_closed)}）: {s['text']}")

    # scope_coverage open_blocker_count > len(open_extra) means there are undisclosed blockers
    sc_bc_problem = None
    if isinstance(sc, dict):
        bc = sc.get("open_blocker_count", sc.get("blocker_count"))
        if isinstance(bc, int) and not isinstance(bc, bool) and bc != len(open_extra) and bc != 0:
            sc_bc_problem = f"scope_coverage 声明未关闭阻断数 {bc} 与可识别未关闭 findings 数 {len(open_extra)} 不一致"

    problems = []
    if open_extra:
        problems.append("存在未关闭的结构化阻断发现（GATE-01）：" + "、".join(
            f"{f['id']}({f['open_reason'][:40]})" for f in open_extra))
    if report_unmapped:
        problems.append("审核报告文本包含未映射/未关闭的结构化阻断信号（禁止报告藏阻断或拆分报告规避）："
                        + "；".join(report_unmapped[:6]))
    if sc_bc_problem:
        problems.append(sc_bc_problem)
    if coverage_ids is not None:
        plan_ids = set(plan.get("items") or {})
        finding_ids = {f["id"] for f in norm_findings if f.get("item") is None}
        # Coverage issue set must at least cover all planned items; extra unmapped finding IDs must appear in coverage too
        if not plan_ids.issubset(coverage_ids):
            problems.append("scope_coverage 覆盖集合缺少已冻结计划项：" + "、".join(sorted(plan_ids - coverage_ids)))
        unknown_in_cov = coverage_ids - plan_ids - seen_ids - {f["id"] for f in open_extra}
        if unknown_in_cov:
            problems.append("scope_coverage 出现未在 findings/计划登记的孤儿 ID：" + "、".join(sorted(unknown_in_cov)))

    if problems:
        raise ValueError("审核发现准出硬门拒绝（在写入 QUALITY 通过态与 CURRENT 前拦截）：" + " || ".join(problems))

    return {
        "findings": norm_findings,
        "closed_findings_count": len(norm_findings),
        "open_findings_count": 0,
        "report_sha256": report_texts[0][2] if report_texts else None,
        "report_blocker_signal_count": len(report_blocker_signals),
    }


# ---------------------------------------------------------------------------
# Finding ledger verification at self-check / publish / view time
# ---------------------------------------------------------------------------

def ledger_open_ids(work: Path, data: dict, plan: dict | None = None) -> list[str]:
    """Re-verify persisted finding ledger on disk; tampered status strings cannot close entries."""
    ledger = (data or {}).get("finding_ledger")
    if not isinstance(ledger, dict):
        return []
    entries = ledger.get("entries") or []
    if not isinstance(entries, list):
        raise ValueError("finding_ledger.entries 格式损坏")
    # Integrity digest over entries when recorded
    if ledger.get("entries_sha256"):
        if _sha256_bytes(_canon(entries)) != ledger["entries_sha256"]:
            raise ValueError("finding_ledger 完整性摘要与条目不符（台账被篡改）")
    open_ids = []
    for e in entries:
        if not isinstance(e, dict):
            raise ValueError("finding_ledger 存在非对象条目")
        sev = str(e.get("severity") or "blocker").lower()
        st = str(e.get("status") or "open").lower()
        if st == "closed" or sev in NON_BLOCKING_SEVERITIES:
            ok_closed, why = is_finding_closed(work, e)
            if not ok_closed:
                raise ValueError(f"finding_ledger 中 {e.get('id')} 声明 closed 但磁盘证据复核未通过：{why}")
        else:
            open_ids.append(str(e.get("id")))
    return sorted(set(open_ids))


def make_ledger(findings: list[dict]) -> dict:
    entries = json.loads(json.dumps(findings, ensure_ascii=False))
    return {"version": 1, "entries": entries, "entries_sha256": _sha256_bytes(_canon(entries))}


# ---------------------------------------------------------------------------
# Strict per-item run receipts for self-check / candidate (plan.strict_gates or run_receipts supplied)
# ---------------------------------------------------------------------------

def validate_run_receipts(work: Path, plan: dict, request: dict, checks_evidence: dict, binding_artifacts: dict) -> dict | None:
    strict = bool(plan.get("strict_gates"))
    rr = request.get("run_receipts")
    if rr is None and not strict:
        return None
    if not isinstance(rr, list) or not rr:
        raise ValueError("strict_gates 自检要求 run_receipts 逐项真实运行回执数组")
    by_item = {}
    for row in rr:
        if not isinstance(row, dict) or not isinstance(row.get("item"), str) or not row["item"].strip():
            raise ValueError("run_receipts 每项必须含非空 item ID")
        iid = row["item"].strip()
        if iid in by_item:
            raise ValueError(f"run_receipts 中 item {iid} 重复")
        by_item[iid] = row
    plan_ids = set(plan["items"])
    if set(by_item) != plan_ids:
        missing = plan_ids - set(by_item)
        extra = set(by_item) - plan_ids
        raise ValueError(f"run_receipts 与冻结 issue 集合不一致（缺 {sorted(missing)}；多 {sorted(extra)}）")

    artifact_shas = set((binding_artifacts or {}).values())
    norm_out = {}
    boiler = {"符合预期", "已验证", "通过", "pass", "ok", "无问题"}
    for iid in sorted(plan_ids):
        r = by_item[iid]
        # argv / command
        argv = r.get("argv", r.get("command"))
        if isinstance(argv, str):
            argv_ok = len(argv.strip()) >= 4
        elif isinstance(argv, list):
            argv_ok = bool(argv) and all(isinstance(x, str) and x for x in argv)
        else:
            argv_ok = False
        if not argv_ok:
            raise ValueError(f"run_receipts[{iid}] 缺少可定位真实命令 argv/command")
        rc = r.get("exit_code")
        if isinstance(rc, bool) or not isinstance(rc, int) or rc != 0:
            raise ValueError(f"run_receipts[{iid}] exit_code 必须为整数 0（实测 {rc!r}），未通过项禁止提交")
        neg_exit = r.get("negative_exit_code")
        neg_obs = _norm_text(r.get("negative_observed") or r.get("negative"))
        if (neg_exit is None or isinstance(neg_exit, bool) or not isinstance(neg_exit, int) or neg_exit == 0) and len(neg_obs) < 10:
            raise ValueError(f"run_receipts[{iid}] 缺少非零 negative_exit_code 或 ≥10 字 negative_observed 阴性结果记录")
        exp = _norm_text(r.get("expected"))
        if len(exp) < 8 or exp.lower() in boiler:
            raise ValueError(f"run_receipts[{iid}] expected 过短或为套话")
        log_rel = str(r.get("log_path") or "").replace("\\", "/").strip()
        log_path = _safe_work_file(work, log_rel)
        log_bytes = log_path.read_bytes()
        log_sha = _sha256_bytes(log_bytes)
        if r.get("log_sha256") != log_sha:
            raise ValueError(f"run_receipts[{iid}] log_sha256 与实际日志文件不符（日志过期或被修改）：声明 {r.get('log_sha256')} 实测 {log_sha}")
        if len(log_bytes) < 20:
            raise ValueError(f"run_receipts[{iid}] 日志内容过短，不像真实运行输出")
        cand_sha = r.get("candidate_sha256")
        if not cand_sha or cand_sha not in artifact_shas:
            raise ValueError(f"run_receipts[{iid}] candidate_sha256 未绑定当前自检候选成品（复用旧候选日志被拒）")
        # checks[i].evidence must bind this log (either same file or a JSON/text containing its sha256/path)
        c_ev = (checks_evidence.get(iid) or {})
        c_path = c_ev.get("path")
        log_rel_posix = Path(log_rel).as_posix()
        if c_path and c_path != log_rel_posix:
            c_text = ""
            try:
                c_text = (Path(work) / c_path).read_text("utf-8", errors="replace")
            except OSError:
                pass
            if log_sha not in c_text and log_rel_posix not in c_text.replace("\\", "/"):
                raise ValueError(f"run_receipts[{iid}] checks 证据 {c_path} 未绑定运行日志 {log_rel_posix} 或其摘要（拒绝只绑定文字总结）")
        norm_out[iid] = {
            "argv": argv, "exit_code": rc, "negative_exit_code": neg_exit, "negative_observed": neg_obs,
            "expected": exp, "log_path": log_rel_posix, "log_sha256": log_sha, "candidate_sha256": cand_sha,
        }
    return norm_out


def verify_run_receipts_recompute(work: Path, proof: dict) -> None:
    receipts = proof.get("run_receipts")
    if not receipts:
        return
    for iid, rec in receipts.items():
        lp = Path(work) / rec["log_path"]
        if not lp.is_file() or _sha256_bytes(lp.read_bytes()) != rec["log_sha256"]:
            raise ValueError(f"自检后运行日志发生变化：{rec['log_path']}（{iid}）")
        ev_d = (proof.get("binding", {}).get("checks", {}).get(iid) or {})
        if ev_d.get("path") and not (Path(work) / ev_d["path"]).is_file():
            raise ValueError(f"自检证据缺失：{iid}")


# ---------------------------------------------------------------------------
# Host gate report validation (GATE-03)
# ---------------------------------------------------------------------------

HOST_REQUIRED_KEYS = ("configured", "enabled", "approved_or_trusted", "loaded", "invoked", "verified", "last_event")


_GATE03_VALID_EVENTS = {
    "SessionStart", "SessionEnd", "UserPromptSubmit", "PreToolUse", "PostToolUse",
    "Stop", "SessionHeartbeat", "PermissionRequest",
}
_GATE03_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")


def _is_hex64(v) -> bool:
    return isinstance(v, str) and bool(_GATE03_HEX64.match(v))


def _validate_trusted_live_event(last_event, host_name: str, h: dict, rep: dict, request_or_proof: dict) -> None:
    """Strictly verify last_event provenance for verified=True claims (GATE-03)."""
    if not isinstance(last_event, dict) or not last_event:
        raise ValueError(f"GATE-03 host {host_name} verified=True 但 last_event 不是非空对象")
    if any(v == "UNKNOWN" for v in last_event.values()):
        raise ValueError(f"GATE-03 host {host_name} last_event 含 UNKNOWN 字段，不可信")
    if last_event.get("trigger_class") != "host_live":
        raise ValueError(
            f"GATE-03 host {host_name} verified=True 但 last_event.trigger_class={last_event.get('trigger_class')!r}："
            "仅接受真实宿主进程触发（trigger_class='host_live'），adapter_selftest/脚本直调/fixture 一律不得标 PASS"
        )
    ev_nm = last_event.get("hook_event_name") or last_event.get("event_name") or last_event.get("event")
    if not isinstance(ev_nm, str) or ev_nm not in _GATE03_VALID_EVENTS:
        raise ValueError(f"GATE-03 host {host_name} last_event 事件名 {ev_nm!r} 非法或为 fixture，拒绝")
    sid = last_event.get("session_id")
    if not isinstance(sid, str) or not sid.strip() or sid == "UNKNOWN":
        raise ValueError(f"GATE-03 host {host_name} last_event 缺少真实宿主 session_id")
    if not _is_hex64(last_event.get("config_sha256")) or not _is_hex64(last_event.get("script_sha256")):
        raise ValueError(f"GATE-03 host {host_name} last_event 缺少有效 config_sha256 / script_sha256 绑定摘要")
    ts_val = last_event.get("timestamp", last_event.get("at"))
    if ts_val is None or ts_val == "" or ts_val == "UNKNOWN":
        raise ValueError(f"GATE-03 host {host_name} last_event 缺少时间戳")
    le_host = last_event.get("host")
    if le_host is not None and str(le_host) != str(host_name):
        raise ValueError(f"GATE-03 host {host_name} last_event 的 host={le_host} 与本行宿主不符（跨宿主冒用）")
    for key in ("config_sha256", "script_sha256", "session_id"):
        if key in h and h.get(key) is not None and str(h.get(key)) != str(last_event.get(key)):
            raise ValueError(f"GATE-03 host {host_name} 行级 {key} 与 last_event.{key} 不一致")
    # Bind to current session / config / script when caller explicitly declares expected values.
    expected_bindings = {}
    for src in (rep, request_or_proof):
        if isinstance(src, dict):
            for k in ("expected_session_id", "expected_config_sha256", "expected_script_sha256"):
                if src.get(k):
                    expected_bindings[k] = str(src[k])
    if expected_bindings.get("expected_session_id") and sid != expected_bindings["expected_session_id"]:
        raise ValueError(f"GATE-03 host {host_name} last_event.session_id 与当前期望会话不符（错误会话事件）")
    if expected_bindings.get("expected_config_sha256") and last_event.get("config_sha256") != expected_bindings["expected_config_sha256"]:
        raise ValueError(f"GATE-03 host {host_name} last_event.config_sha256 与当前配置摘要不符（旧配置触发）")
    if expected_bindings.get("expected_script_sha256") and last_event.get("script_sha256") != expected_bindings["expected_script_sha256"]:
        raise ValueError(f"GATE-03 host {host_name} last_event.script_sha256 与当前脚本定义不符")


def _fs_read_bytes(p: Path) -> bytes:
    """Read file bytes using Windows extended-length path when needed."""
    s = str(p)
    if os.name == "nt" and len(s) > 240 and not s.startswith("\\\\?\\"):
        s = "\\\\?\\" + os.path.abspath(s)
    return Path(s).read_bytes() if not s.startswith("\\\\?\\") else open(s, "rb").read()


def _resolve_evidence_fs_path(work: Path, raw_path, field_name: str) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError(f"GATE-03 evidence_source 缺少有效路径字段 {field_name}")
    rp = Path(raw_path.strip())
    fp = rp if rp.is_absolute() else (Path(work) / rp)
    try:
        _fs_read_bytes(fp)  # existence + readability probe via native/long path
    except OSError as exc:
        raise ValueError(f"GATE-03 evidence_source.{field_name} 磁盘原文件不存在或不可读（{fp}）：{exc}") from exc
    return fp


def _load_scripts_sibling_module(mod_name: str):
    """Load a sibling top-level script (session_hygiene / hygiene_hooks) from this package's scripts dir."""
    import importlib.util
    key = f"_erp_gate_{mod_name}_{id(_fs_read_bytes)}"
    sp = Path(__file__).resolve().parents[1] / f"{mod_name}.py"
    spec = importlib.util.spec_from_file_location(mod_name, str(sp))
    mod = importlib.util.module_from_spec(spec)
    # Ensure dataclass/module globals work and internal imports of session_hygiene resolve to the same module
    import sys as _sys
    if mod_name == "hygiene_hooks" and "session_hygiene" not in _sys.modules:
        _load_scripts_sibling_module("session_hygiene")
    _sys.modules.setdefault(mod_name, mod)
    spec.loader.exec_module(mod)
    return mod


def _verify_host_evidence_sources(work: Path, host_name: str, h: dict, artifact_shas: set | None,
                                  trial_sid: str | None = None) -> dict:
    """Independently re-read ORIGINAL on-disk sources for a verified=True host row (GATE-03).

    Never trusts self-reported booleans in the report alone:
      1. journal_path: exact last_event must exist as a host_live record in the original journal on disk;
      2. script_path: executed script file SHA-256 == last_event.script_sha256 AND equals the byte content
         of scripts/session_hygiene.py inside candidate_zip_path;
      3. candidate_zip_path: SHA-256 == evidence_source.candidate_sha256 AND (when artifact_shas given)
         belongs to the CURRENT self-check/publish candidate artifact digests;
      4. rollout_transcript_path (Codex): host-written rollout file on disk contains this exact session_id;
         immutable rollout_copy_path (if given) SHA-256 matches recorded rollout_transcript_sha256;
      5. Codex native trust: live config.toml [hooks.state] + official hooks/list RPC must still verify
         trustStatus=trusted and current config_sha256 must equal last_event.config_sha256 (no stale config).
    """
    le = h.get("last_event") or {}
    if trial_sid and str(le.get("session_id")) != str(trial_sid):
        raise ValueError(
            f"GATE-03 host {host_name} 选定试验会话 trial_session_id={str(trial_sid)[:16]}… 与 last_event.session_id"
            f"={str(le.get('session_id'))[:16]}… 不一致（拒绝用其它/历史会话事件冒充当前试验）"
        )
    es = h.get("evidence_source")
    if not isinstance(es, dict):
        raise ValueError(f"GATE-03 host {host_name} verified=True 但缺少 evidence_source 原始来源路径对象（禁止仅凭报告自报通过）")

    j_path = _resolve_evidence_fs_path(work, es.get("journal_path"), "journal_path")
    try:
        jdoc = json.loads(_fs_read_bytes(j_path).decode("utf-8-sig"))
    except Exception as exc:
        raise ValueError(f"GATE-03 host {host_name} 原始调用日志 JSON 解析失败：{exc}") from exc
    jhl = (((jdoc.get("hosts") or {}).get(host_name) or {}).get("host_live") or {})
    pool = []
    if isinstance(jhl.get("recent_events"), list):
        pool.extend(r for r in jhl["recent_events"] if isinstance(r, dict))
    if isinstance(jhl.get("last_event"), dict):
        pool.append(jhl["last_event"])
    by_cfg = jhl.get("by_config") or {}
    cfg_k = f"{le.get('config_sha256')}:{le.get('script_sha256')}"
    if isinstance(by_cfg.get(cfg_k), dict) and isinstance(by_cfg[cfg_k].get("last_event"), dict):
        pool.append(by_cfg[cfg_k]["last_event"])

    def _same_record(rec: dict) -> bool:
        if rec.get("trigger_class") != "host_live":
            return False
        if str(rec.get("session_id")) != str(le.get("session_id")):
            return False
        ev_a = rec.get("hook_event_name") or rec.get("event_name")
        ev_b = le.get("hook_event_name") or le.get("event_name")
        if str(ev_a) != str(ev_b):
            return False
        if rec.get("script_sha256") != le.get("script_sha256") or rec.get("config_sha256") != le.get("config_sha256"):
            return False
        try:
            return abs(float(rec.get("timestamp")) - float(le.get("timestamp"))) < 1e-3
        except (TypeError, ValueError):
            return False

    if not any(_same_record(r) for r in pool):
        raise ValueError(
            f"GATE-03 host {host_name} 报告的 last_event（session={str(le.get('session_id'))[:12]}…）在原始磁盘日志 "
            f"{j_path} 的 host_live 台账中找不到逐字段对应记录（拒绝自报 JSON 冒充原始回执）"
        )

    script_path = _resolve_evidence_fs_path(work, es.get("script_path"), "script_path")
    script_disk_sha = hashlib.sha256(_fs_read_bytes(script_path)).hexdigest()
    if script_disk_sha != le.get("script_sha256"):
        raise ValueError(f"GATE-03 host {host_name} 当前脚本文件 SHA({script_disk_sha[:16]}…) 与触发时 script_sha256({str(le.get('script_sha256'))[:16]}…) 不一致")

    cz_path = _resolve_evidence_fs_path(work, es.get("candidate_zip_path"), "candidate_zip_path")
    import zipfile
    cz_bytes = _fs_read_bytes(cz_path)
    cand_zip_sha = hashlib.sha256(cz_bytes).hexdigest()
    if es.get("candidate_sha256") and str(es.get("candidate_sha256")) != cand_zip_sha:
        raise ValueError(f"GATE-03 host {host_name} evidence_source.candidate_sha256 与候选 ZIP 文件实际 SHA 不符")
    if artifact_shas and cand_zip_sha not in artifact_shas:
        raise ValueError(f"GATE-03 host {host_name} 绑定候选 ZIP SHA({cand_zip_sha[:16]}…) 不属于当前自检/发布候选成品（旧候选触发不可计入本次通过）")
    try:
        with zipfile.ZipFile(str(cz_path)) as zf:
            names = [n for n in zf.namelist() if n.replace("\\", "/").endswith("scripts/session_hygiene.py")]
            if not names:
                raise ValueError("候选 ZIP 内未找到 scripts/session_hygiene.py")
            zip_script_sha = hashlib.sha256(zf.read(names[0])).hexdigest()
    except zipfile.BadZipFile as exc:
        raise ValueError(f"GATE-03 candidate_zip_path 不是有效 ZIP：{cz_path}") from exc
    if zip_script_sha != script_disk_sha or zip_script_sha != le.get("script_sha256"):
        raise ValueError(
            f"GATE-03 host {host_name} 触发执行的脚本与当前候选 ZIP 内脚本字节不一致"
            f"（zip内={zip_script_sha[:12]}… disk={script_disk_sha[:12]}… event={str(le.get('script_sha256'))[:12]}…）"
        )

    rollout_sha_recorded = None
    rollout_t_path = es.get("rollout_transcript_path")
    if host_name == "codex" and (not isinstance(rollout_t_path, str) or not rollout_t_path.strip()):
        raise ValueError("GATE-03 host codex verified=True 必须提供 rollout_transcript_path 宿主原生会话原件路径供回读")
    if isinstance(rollout_t_path, str) and rollout_t_path.strip():
        rt_path = _resolve_evidence_fs_path(work, rollout_t_path, "rollout_transcript_path")
        rt_bytes = _fs_read_bytes(rt_path)
        if str(le.get("session_id")).encode("utf-8") not in rt_bytes:
            raise ValueError(f"GATE-03 host {host_name} rollout 原文件中未检索到 session_id（非本会话宿主原始记录）：{rt_path}")
        if es.get("rollout_copy_path"):
            rc_path = _resolve_evidence_fs_path(work, es.get("rollout_copy_path"), "rollout_copy_path")
            rc_bytes = _fs_read_bytes(rc_path)
            rollout_sha_recorded = hashlib.sha256(rc_bytes).hexdigest()
            if es.get("rollout_transcript_sha256") and es["rollout_transcript_sha256"] != rollout_sha_recorded:
                raise ValueError(f"GATE-03 host {host_name} rollout_copy_path 摘要与采集时记录的宿主原件 SHA 不符")
        else:
            rollout_sha_recorded = hashlib.sha256(rt_bytes).hexdigest()

    config_toml_path = es.get("config_toml_path") or es.get("config_file_path")
    if config_toml_path:
        _resolve_evidence_fs_path(work, config_toml_path, "config_toml_path")

    if host_name == "codex":
        hooks_json_path = es.get("hooks_json_path")
        if not isinstance(hooks_json_path, str) or not hooks_json_path.strip():
            raise ValueError("GATE-03 host codex verified=True 缺少 hooks_json_path 以核验原生信任与配置摘要")
        hj_path = _resolve_evidence_fs_path(work, hooks_json_path, "hooks_json_path")
        cfg_dir = hj_path.parent
        _resolve_evidence_fs_path(work, str(cfg_dir / "config.toml"), "config.toml(native trust source)")

        sh_mod = _load_scripts_sibling_module("session_hygiene")
        hh_mod = _load_scripts_sibling_module("hygiene_hooks")
        cur_cfg_sha, _ = sh_mod._config_fingerprint_for_host("codex", cfg_dir=cfg_dir)
        if cur_cfg_sha != le.get("config_sha256"):
            raise ValueError(
                f"GATE-03 host codex 当前配置联合摘要({str(cur_cfg_sha)[:12]}…)与触发时 config_sha256"
                f"({str(le.get('config_sha256'))[:12]}…)不一致——旧配置/已改配置触发不得计入通过统计"
            )
        try:
            hdata = json.loads(_fs_read_bytes(hj_path).decode("utf-8-sig"))
        except Exception as exc:
            raise ValueError(f"GATE-03 host codex hooks.json 解析失败：{exc}") from exc
        native_status, native_note, native_details = hh_mod.verify_codex_native_trust(
            {"path": str(hj_path), "host": "codex"}, hdata, run_rpc=True
        )
        if native_status is not True:
            raise ValueError(f"GATE-03 host codex 原生信任实时回读未通过（native={native_status!r}）：{native_note}")

    # Enforce on-disk journal actually contains a host_live event from THIS selected trial session
    # matching current config & script (not merely some other session's event).
    if trial_sid:
        sess_events_in_journal = [
            r for r in pool
            if r.get("trigger_class") == "host_live"
            and str(r.get("session_id")) == str(trial_sid)
            and r.get("config_sha256") == le.get("config_sha256")
            and r.get("script_sha256") == le.get("script_sha256")
        ]
        if not sess_events_in_journal:
            raise ValueError(
                f"GATE-03 host {host_name} 原始磁盘日志中不存在选定当前试验会话（session_id={str(trial_sid)[:16]}…）"
                "在当前配置与脚本下的 host_live 触发记录（只有其它/历史会话事件不得判当前通过）"
            )

    norm_es = {
        "journal_path": str(es["journal_path"]),
        "script_path": str(es["script_path"]),
        "candidate_zip_path": str(es["candidate_zip_path"]),
        "candidate_sha256": cand_zip_sha,
        "config_toml_path": config_toml_path if isinstance(config_toml_path, str) else None,
        "trial_session_id": str(trial_sid) if trial_sid else None,
    }
    if isinstance(es.get("hooks_json_path"), str):
        norm_es["hooks_json_path"] = es["hooks_json_path"]
    if isinstance(rollout_t_path, str) and rollout_t_path.strip():
        norm_es["rollout_transcript_path"] = rollout_t_path
        norm_es["rollout_transcript_sha256"] = rollout_sha_recorded
    if isinstance(es.get("rollout_copy_path"), str):
        norm_es["rollout_copy_path"] = es["rollout_copy_path"]
    return norm_es


def validate_host_gate_report(work: Path, plan: dict, request_or_proof: dict, artifact_shas: set | None = None) -> dict | None:
    strict = bool(plan.get("strict_gates"))
    need = strict or "GATE-03" in (plan.get("items") or {}) or "host_gate_report" in request_or_proof or "host_gate" in request_or_proof
    if not need:
        return None
    rep = request_or_proof.get("host_gate_report", request_or_proof.get("host_gate"))
    if isinstance(rep, str):
        fp = _safe_work_file(work, rep)
        rep = json.loads(fp.read_text("utf-8-sig"))
    if not isinstance(rep, dict):
        raise ValueError("GATE-03 缺少 host_gate_report 对象或有效 JSON 文件路径")
    hosts = rep.get("hosts") or rep.get("targets")
    if not isinstance(hosts, list) or not hosts:
        raise ValueError("GATE-03 host_gate_report.hosts/targets 必须为非空数组")
    eff_artifact_shas = artifact_shas if artifact_shas else None
    rep_trial_top = rep.get("trial_session_id")
    req_trial_ext = request_or_proof.get("expected_session_id")

    summary = {"pass": 0, "fail": 0, "unverifiable": 0, "not_configured": 0}
    norm_hosts = []
    all_row_trial_sids = set()
    for h in hosts:
        if not isinstance(h, dict) or not isinstance(h.get("host"), str) or not h.get("host").strip():
            raise ValueError("GATE-03 host 条目必须为含 host 名的对象")
        missing = [k for k in HOST_REQUIRED_KEYS if k not in h]
        if missing:
            raise ValueError(f"GATE-03 host {h.get('host')} 缺少分态字段：{missing}")
        ver = h.get("verified")
        if not isinstance(ver, bool):
            raise ValueError(f"GATE-03 host {h['host']} verified 必须为布尔值")
        ov = h.get("overall")
        raw_es_for_sid = h.get("evidence_source") if isinstance(h.get("evidence_source"), dict) else {}
        sid_sources = [
            x for x in (h.get("trial_session_id"), raw_es_for_sid.get("trial_session_id"), rep_trial_top)
            if isinstance(x, str) and x.strip()
        ]
        if len({str(x) for x in sid_sources}) > 1:
            raise ValueError(
                f"GATE-03 host {h['host']} 当前试验会话标识 trial_session_id 在行/证据源/报告顶层之间冲突不一致：{sorted(set(sid_sources))}"
            )
        trial_sid = str(sid_sources[0]) if sid_sources else None
        if trial_sid:
            all_row_trial_sids.add(trial_sid)
        if trial_sid and req_trial_ext and str(req_trial_ext) != trial_sid:
            raise ValueError(
                f"GATE-03 host {h['host']} 报告 trial_session_id 与外部 expected_session_id 不一致（会话身份冲突）"
            )
        if ver:
            bad = [k for k in ("configured", "enabled", "approved_or_trusted", "loaded", "invoked") if h.get(k) is not True]
            if bad:
                raise ValueError(
                    f"GATE-03 host {h['host']} verified=True 但子状态 {bad} 非 True（UNKNOWN/False 一律不得标为宿主通过）"
                )
            if ov != "PASS":
                raise ValueError(f"GATE-03 host {h['host']} verified=True 但 overall={ov!r} 非 'PASS'，状态自相矛盾拒绝")
            if not trial_sid or trial_sid == "UNKNOWN":
                raise ValueError(
                    f"GATE-03 host {h['host']} verified=True 但缺少非空 trial_session_id："
                    "必须显式绑定本次选定的当前宿主试验会话，未绑定会话的历史触发不可计通过"
                )
            if not isinstance(h.get("last_event"), dict) or str(h["last_event"].get("session_id")) != str(trial_sid):
                raise ValueError(
                    f"GATE-03 host {h['host']} verified=True 但 last_event.session_id 与选定的 trial_session_id 不一致"
                )
            _validate_trusted_live_event(h.get("last_event"), h["host"], h, rep, request_or_proof)
            es_norm = _verify_host_evidence_sources(work, h["host"], h, eff_artifact_shas, trial_sid=trial_sid)
        else:
            if ov == "PASS":
                raise ValueError(f"GATE-03 host {h['host']} overall=PASS 但 verified=False")
            # Frozen three-state rule: configured=True + verified=False (untrusted / disabled / UNKNOWN / unproven
            # current trial session) must be overall=UNVERIFIABLE; FAIL is NOT accepted at the release gate.
            if h.get("configured") is True:
                if ov != "UNVERIFIABLE":
                    raise ValueError(
                        f"GATE-03 host {h['host']} configured=True 且 verified=False 时 overall 必须为 UNVERIFIABLE"
                        f"（收到 {ov!r}；未信任/UNKNOWN/当次未触发不得标 FAIL，否定原因请用 unverified_reasons 单列）"
                    )
            else:
                if ov not in ("UNVERIFIABLE", "NOT_CONFIGURED"):
                    raise ValueError(
                        f"GATE-03 host {h['host']} configured=False 时 overall 必须为 NOT_CONFIGURED 或 UNVERIFIABLE（收到 {ov!r}）"
                    )
            raw_es = h.get("evidence_source")
            es_norm = json.loads(json.dumps(raw_es, ensure_ascii=False, sort_keys=True)) if isinstance(raw_es, dict) else None
        if ov is not None and str(ov).lower() in summary:
            summary[str(ov).lower()] += 1
        row_norm = {k: h.get(k) for k in ("host", "configured", "enabled", "approved_or_trusted", "loaded", "invoked", "verified", "last_event", "overall")}
        row_norm["trial_session_id"] = trial_sid
        row_norm["evidence_source"] = es_norm
        if isinstance(h.get("unverified_reasons"), list):
            row_norm["unverified_reasons"] = json.loads(json.dumps(h["unverified_reasons"], ensure_ascii=False))
        if isinstance(h.get("session_scope"), str):
            row_norm["session_scope"] = h["session_scope"]
        if isinstance(h.get("historical_observations"), dict):
            row_norm["historical_observations"] = json.loads(json.dumps(h["historical_observations"], ensure_ascii=False, sort_keys=True))
        norm_hosts.append(row_norm)

    eff_rep_trial = None
    if isinstance(rep_trial_top, str) and rep_trial_top.strip():
        eff_rep_trial = rep_trial_top
    elif len(all_row_trial_sids) == 1:
        eff_rep_trial = next(iter(all_row_trial_sids))

    # Cross-check top-level summary consistency with normalized per-row (verified, overall) pairs
    if summary["pass"] != sum(1 for r in norm_hosts if r["verified"] is True and r["overall"] == "PASS"):
        raise ValueError("GATE-03 内部统计错误：pass 计数与 verified=True 且 overall=PASS 的行数不一致")

    return {
        "hosts": norm_hosts,
        "summary": summary,
        "all_pass": summary["pass"] == len(norm_hosts) and len(norm_hosts) > 0,
        "trial_session_id": eff_rep_trial,
    }


# ---------------------------------------------------------------------------
# Persistent SQLite budget ledger (HYG-17, GATE-02) — ACID, never reset by ticket/session/agent/repack
# ---------------------------------------------------------------------------

def _budget_db_path(base: Path) -> Path:
    d = Path(base) / ".protocol-state"
    d.mkdir(parents=True, exist_ok=True)
    return d / "publish-budget.db"


_BUDGET_INIT_LOCK = threading.Lock()
_BUDGET_INITIALIZED = set()


def _budget_conn(base: Path) -> sqlite3.Connection:
    import threading as _th  # noqa: F401
    db_s = str(_budget_db_path(base))
    # Fast path: already initialized in this process — only set busy_timeout (no DDL, no mode switch)
    if db_s in _BUDGET_INITIALIZED:
        conn = sqlite3.connect(db_s, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        return conn
    last_exc = None
    for attempt in range(30):
        conn = None
        try:
            conn = sqlite3.connect(db_s, timeout=30.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            # busy_timeout MUST be set BEFORE journal_mode / DDL statements
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS budget_state (
                    scope_key TEXT PRIMARY KEY,
                    generation INTEGER NOT NULL DEFAULT 1,
                    batch_id TEXT,
                    ordinary_failures INTEGER NOT NULL DEFAULT 0,
                    closure_attempts INTEGER NOT NULL DEFAULT 0,
                    closure_failures INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active',
                    max_rounds INTEGER NOT NULL DEFAULT 3,
                    max_closure_attempts INTEGER NOT NULL DEFAULT 3,
                    last_failed_closure_sig TEXT,
                    last_failed_evidence_shas TEXT,
                    owner_auth_sha256 TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS attempt_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    candidate_sig TEXT,
                    at TEXT NOT NULL,
                    detail TEXT
                )
                """
            )
            with _BUDGET_INIT_LOCK:
                _BUDGET_INITIALIZED.add(db_s)
            return conn
        except sqlite3.OperationalError as exc:
            last_exc = exc
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                time.sleep(min(0.5, 0.02 * (attempt + 1)))
                continue
            raise
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            raise
    raise sqlite3.OperationalError(f"无法初始化预算数据库（重试后仍锁定）：{last_exc}")


def _scope_key(base: Path) -> str:
    return hashlib.sha256(os.path.normcase(os.path.abspath(str(base))).encode("utf-8")).hexdigest()[:32]


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"


def _row_to_state(row) -> dict:
    ord_f = int(row["ordinary_failures"])
    clo_a = int(row["closure_attempts"])
    clo_f = int(row["closure_failures"])
    max_r = int(row["max_rounds"])
    max_c = int(row["max_closure_attempts"])
    return {
        "scope_key": row["scope_key"], "generation": int(row["generation"]),
        "batch_id": row["batch_id"],
        "ordinary_failures": ord_f, "closure_attempts": clo_a, "closure_failures": clo_f,
        "total_failed_rounds": ord_f + clo_f,
        "max_rounds": max_r, "max_closure_attempts": max_c,
        "remaining_rounds": max(0, max_r - ord_f),
        "remaining_closure_attempts": max(0, max_c - clo_a),
        "status": row["status"], "updated_at": row["updated_at"],
        "last_failed_closure_sig": row["last_failed_closure_sig"],
        "owner_authorized": row["owner_auth_sha256"] is not None,
    }


def get_budget_state(base: Path) -> dict:
    conn = _budget_conn(base)
    try:
        conn.execute("BEGIN IMMEDIATE")
        key = _scope_key(base)
        row = conn.execute("SELECT * FROM budget_state WHERE scope_key=?", (key,)).fetchone()
        if not row:
            conn.execute(
                "INSERT INTO budget_state(scope_key, generation, batch_id, ordinary_failures, closure_attempts, closure_failures, status, max_rounds, max_closure_attempts, updated_at) "
                "VALUES(?,1,NULL,0,0,0,'active',?, ?, ?)",
                (key, MAX_ROUNDS, MAX_CLOSURE_ATTEMPTS, _now_iso()),
            )
            row = conn.execute("SELECT * FROM budget_state WHERE scope_key=?", (key,)).fetchone()
        conn.commit()
        return _row_to_state(row)
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def _update_budget_row(base: Path, fn) -> dict:
    conn = _budget_conn(base)
    try:
        conn.execute("BEGIN IMMEDIATE")
        key = _scope_key(base)
        row = conn.execute("SELECT * FROM budget_state WHERE scope_key=?", (key,)).fetchone()
        if not row:
            conn.execute(
                "INSERT INTO budget_state(scope_key, generation, batch_id, status, max_rounds, max_closure_attempts, updated_at) VALUES(?,1,?,'active',3,3,?)",
                (key, _scope_key(base), _now_iso()),
            )
            row = conn.execute("SELECT * FROM budget_state WHERE scope_key=?", (key,)).fetchone()
        result = fn(conn, row)
        conn.commit()
        return result
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def reconcile_batch_numbers(base: Path, batch: dict | None) -> dict:
    """Monotonically merge batch counters with persistent SQLite high-water marks (tamper-proof reset)."""
    st = get_budget_state(base)
    b = json.loads(json.dumps(batch, ensure_ascii=False)) if isinstance(batch, dict) else {
        "batch_id": None, "batch_round": 0, "history": [], "closure": None, "converging": False,
    }
    db_ord = int(st["ordinary_failures"])
    db_clo = int(st["closure_attempts"])
    b_ord = int(b.get("batch_round") or 0)
    if b_ord < db_ord:
        b["batch_round"] = db_ord
    # Keep closure.attempt consistent with persistent closure_attempts high-water
    prev_clo = b.get("closure") if isinstance(b.get("closure"), dict) else {}
    prev_attempt = int(prev_clo.get("attempt") or 0)
    eff_attempt = max(prev_attempt, db_clo)
    if prev_clo or eff_attempt > 0:
        nc = dict(prev_clo) if prev_clo else {"batch_id": b.get("batch_id"), "status": "failed" if st["closure_failures"] > 0 else "pending"}
        nc["attempt"] = eff_attempt
        b["closure"] = nc
    if db_ord >= MAX_ROUNDS:
        b["converging"] = True
    b["persistent_budget"] = {
        "ordinary_failures": db_ord, "closure_attempts": db_clo, "closure_failures": st["closure_failures"],
        "total_failed_rounds": st["total_failed_rounds"], "max_rounds": MAX_ROUNDS,
        "max_closure_attempts": MAX_CLOSURE_ATTEMPTS, "remaining_rounds": max(0, MAX_ROUNDS - b.get("batch_round", 0)),
        "remaining_closure_attempts": max(0, MAX_CLOSURE_ATTEMPTS - eff_attempt),
        "status": st["status"],
    }
    return b


def record_ordinary_review_failure(base: Path, candidate_sig: str, blocker_ids: list[str]) -> dict:
    def _fn(conn, row):
        new_ord = int(row["ordinary_failures"]) + 1
        status = "converging" if new_ord >= MAX_ROUNDS else "active"
        now = _now_iso()
        conn.execute("UPDATE budget_state SET ordinary_failures=?, status=CASE WHEN status='escalated' THEN status ELSE ? END, updated_at=? WHERE scope_key=?",
                     (new_ord, status, now, row["scope_key"]))
        conn.execute("INSERT INTO attempt_events(scope_key, generation, kind, candidate_sig, at, detail) VALUES(?,?,?,?,?,?)",
                     (row["scope_key"], row["generation"], "ordinary-fail", candidate_sig, now, json.dumps(blocker_ids)))
        r2 = conn.execute("SELECT * FROM budget_state WHERE scope_key=?", (row["scope_key"],)).fetchone()
        return _row_to_state(r2)
    return _update_budget_row(base, _fn)


def record_closure_review_attempt(base: Path, passed: bool, candidate_sig: str, blocker_ids: list[str] | None = None) -> dict:
    def _fn(conn, row):
        clo_a = int(row["closure_attempts"]) + 1
        clo_f = int(row["closure_failures"]) + (0 if passed else 1)
        if passed:
            status = "closure-passed"
        elif clo_a >= MAX_CLOSURE_ATTEMPTS:
            status = "escalated"
        else:
            status = "converging"
        now = _now_iso()
        last_shas = None
        conn.execute(
            "UPDATE budget_state SET closure_attempts=?, closure_failures=?, status=?, last_failed_closure_sig=CASE WHEN ? THEN last_failed_closure_sig ELSE ? END, updated_at=? WHERE scope_key=?",
            (clo_a, clo_f, status, 1 if passed else 0, candidate_sig, now, row["scope_key"]),
        )
        conn.execute("INSERT INTO attempt_events(scope_key, generation, kind, candidate_sig, at, detail) VALUES(?,?,?,?,?,?)",
                     (row["scope_key"], row["generation"], "closure-pass" if passed else "closure-fail",
                      candidate_sig, now, json.dumps(blocker_ids or [])))
        r2 = conn.execute("SELECT * FROM budget_state WHERE scope_key=?", (row["scope_key"],)).fetchone()
        return _row_to_state(r2)
    return _update_budget_row(base, _fn)


def authorize_owner_new_batch(base: Path, user_message_evidence_file: Path, scope_note: str) -> dict:
    """Record a verifiable owner authorization event for a NEW batch generation (the ONLY budget reset)."""
    p = Path(user_message_evidence_file)
    if not p.is_file() or p.stat().st_size == 0 or len(_norm_text(scope_note)) < 10:
        raise ValueError("新批次授权须给非空用户消息/范围修订证据文件与 ≥10 字范围说明")
    sha = state.file_sha(p)
    note = _norm_text(scope_note)

    def _fn(conn, row):
        gen = int(row["generation"]) + 1
        new_bid = "batch-" + hashlib.sha256(f"{row['scope_key']}|{gen}|{sha}|{note}".encode("utf-8")).hexdigest()[:16]
        now = _now_iso()
        conn.execute(
            "UPDATE budget_state SET generation=?, batch_id=?, ordinary_failures=0, closure_attempts=0, closure_failures=0, status='active', last_failed_closure_sig=NULL, owner_auth_sha256=?, updated_at=? WHERE scope_key=?",
            (gen, new_bid, sha, now, row["scope_key"]),
        )
        conn.execute("INSERT INTO attempt_events(scope_key, generation, kind, candidate_sig, at, detail) VALUES(?,?,?,?,?,?)",
                     (row["scope_key"], gen, "owner-new-batch", sha, now, note))
        r2 = conn.execute("SELECT * FROM budget_state WHERE scope_key=?", (row["scope_key"],)).fetchone()
        st = _row_to_state(r2)
        # Persist verifiable authorization receipt under base/.protocol-state
        auth_dir = Path(base) / ".protocol-state" / "owner-authorizations"
        auth_dir.mkdir(parents=True, exist_ok=True)
        (auth_dir / f"gen-{gen}-{new_bid}.json").write_text(
            json.dumps({"generation": gen, "batch_id": new_bid, "owner_evidence_sha256": sha, "scope_note": note, "at": now},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        return st
    return _update_budget_row(base, _fn)


def check_budget_for_publish(base: Path, review_mode: str, candidate_sig: str, batch_snap: dict | None,
                             proof: dict, open_issue_ids: list[str], failed_closure_snap: dict | None = None) -> dict:
    """Enforce persistent ordinary=3 and closure=3 budgets BEFORE snapshot/CURRENT is written.

    Runs inside SQLite BEGIN IMMEDIATE so concurrent publish processes serialize on the budget row.
    Raises ValueError on violation (caller exits non-zero without writing snapshot/CURRENT).
    """
    def _fn(conn, row):
        key = row["scope_key"]
        # Monotonic reconciliation with snapshot batch numbers (never allow lower numbers from tampered JSON)
        snap_ord = int((batch_snap or {}).get("batch_round") or 0)
        prev_clo = (batch_snap or {}).get("closure") if isinstance((batch_snap or {}).get("closure"), dict) else {}
        snap_clo_att = int((prev_clo or {}).get("attempt") or 0)
        ord_used = max(int(row["ordinary_failures"]), snap_ord)
        clo_used = max(int(row["closure_attempts"]), snap_clo_att)

        if ord_used != int(row["ordinary_failures"]) or clo_used != int(row["closure_attempts"]):
            conn.execute("UPDATE budget_state SET ordinary_failures=?, closure_attempts=?, updated_at=? WHERE scope_key=?",
                         (ord_used, clo_used, _now_iso(), key))

        # Closure budget cap: attempt 4 refused
        if review_mode == "closure":
            if clo_used >= MAX_CLOSURE_ATTEMPTS:
                raise ValueError(
                    f"GATE-02/HYG-17：持久 closure 尝试预算已耗尽（closure_attempts={clo_used} >= max_closure_attempts={MAX_CLOSURE_ATTEMPTS}），"
                    "拒绝第 4 次结案送审（换 ticket/session/agent/version/repack/hold/replace-held 均不能清零）。"
                    "生产端可继续内部诊断；如需新批次须由 owner 提供可核授权事件创建新 batchID。"
                )
            # Failed closure attempt requires real candidate/evidence change + updated evidence per known open issue
            prev_fail_sig = row["last_failed_closure_sig"]
            prev_status = str(prev_clo.get("status") or "")
            if prev_status == "failed" or (prev_fail_sig and clo_used >= 1):
                eff_prev_sig = prev_fail_sig or prev_clo.get("candidate_signature")
                if eff_prev_sig and eff_prev_sig == candidate_sig:
                    raise ValueError("上一次 closure 失败后候选摘要 candidate_signature 未发生实际变化，拒绝无进展重复送审")
                # Every known open issue must have updated evidence content vs previous failure (when open IDs given)
                if open_issue_ids:
                    checks_ev = (proof.get("checks") or {})
                    unchanged = []
                    for oid in open_issue_ids:
                        ev_d = (checks_ev.get(oid) or {}).get("evidence") or {}
                        # Compare current check evidence file sha with any recorded failed_evidence sha in prior closure blockers
                        failed_shas = {}
                        if row["last_failed_evidence_shas"]:
                            try:
                                failed_shas = json.loads(row["last_failed_evidence_shas"]) or {}
                            except ValueError:
                                failed_shas = {}
                        failed_shas.update(prev_clo.get("failed_evidence_shas") or {})
                        prev_fsha = failed_shas.get(oid)
                        cur_fsha = ev_d.get("file_sha256")
                        if prev_fsha and cur_fsha and prev_fsha == cur_fsha:
                            unchanged.append(oid)
                    if unchanged:
                        raise ValueError("已知阻断项证据内容未更新（仅改路径/文字说明/换票不算新证据）：" + "、".join(unchanged[:6]))
        else:
            # Ordinary publish: bottom-level gate ALSO refuses 4th ordinary submission directly.
            # Never rely solely on quality.candidate CONVERGING wrapper: direct callers of check_budget_for_publish
            # with review_mode='ordinary' and ord_used >= MAX_ROUNDS must fail closed.
            if ord_used >= MAX_ROUNDS:
                raise ValueError(
                    f"GATE-02/HYG-17：持久普通审核失败轮数预算已耗尽（ord_used={ord_used} >= max_rounds={MAX_ROUNDS}），"
                    "底层发布预算门直接拒绝第 4 次普通送审（换 ticket/session/version/repack、篡改 batch_round 或直接调用底层入口均不可绕过）。"
                    "须改用独立结案核验 closure（受 max_closure_attempts=3 约束）或 owner 显式授权的新 batchID。"
                )

        r2 = conn.execute("SELECT * FROM budget_state WHERE scope_key=?", (key,)).fetchone()
        st = _row_to_state(r2)
        return st

    st = _update_budget_row(base, _fn)
    return st


def verify_publish_preflight(base: Path, work: Path, data: dict, assurance: dict | None, receiver) -> None:
    """Run immediately before publish snapshot/CURRENT writes (and re-run inside verify_source).

    Any failure raises -> publish exits non-zero before CURRENT.json / handoff receipts / snapshots change.
    """
    if not data:
        return
    work = Path(work)
    open_ids = ledger_open_ids(work, data)
    if open_ids:
        raise ValueError('GATE-01 发布前硬门：finding_ledger 存在未关闭条目：' + '、'.join(open_ids))
    plan = data.get('plan') or {}
    if not assurance:
        # Non-quality plain handoff: still refuse if PENDING has open items or finding_ledger exists open (checked above)
        return
    sc = assurance.get('self_check') or {}
    proof_data = {**sc, 'binding': sc.get('binding') or {}}
    verify_run_receipts_recompute(work, proof_data)
    art_shas = set((proof_data.get('artifacts') or {}).values())
    for iid, rec in (sc.get('run_receipts') or {}).items():
        if rec.get('candidate_sha256') not in art_shas:
            raise ValueError(f'GATE-01 发布前硬门：{iid} 运行日志绑定的是旧候选 SHA（复用旧日志被拒）')
    if plan.get('strict_gates') or 'GATE-03' in (plan.get('items') or {}):
        hg = assurance.get('host_gate') or sc.get('host_gate')
        if not hg:
            raise ValueError('GATE-03 发布前硬门：缺少 host_gate 状态报告')
        hg_val = validate_host_gate_report(work, plan, {'host_gate_report': hg}, artifact_shas=art_shas)
        if hg_val != hg:
            raise ValueError('GATE-03 发布前硬门：host_gate 来源复核重算结果与自检记录不一致（自检后来源/配置/信任已变化）')
        if hg_val.get('summary', {}).get('pass', 0) < 0:
            raise ValueError('GATE-03 host_gate 汇总异常')
    # Reviewer -> owner final publish: extra check that review has zero blockers and zero non-pass checks
    if assurance.get('phase') == 'verified' and receiver is None:
        rev = assurance.get('review') or {}
        if rev.get('blockers'):
            raise ValueError('GATE-01：review.blockers 非空，禁止 publish --review')
        non_pass = [c.get('id') for c in (rev.get('checks') or []) if c.get('outcome') != 'pass']
        if non_pass:
            raise ValueError('GATE-01：存在非 pass 判据，禁止 verified 发布：' + '、'.join(str(x) for x in non_pass))


def record_last_failed_closure_hashes(base: Path, blockers: list[dict]) -> None:
    shas = {}
    for b in blockers:
        fe = b.get("failed_evidence") or {}
        if b.get("id") and fe.get("file_sha256"):
            shas[str(b["id"])] = fe["file_sha256"]
    raw = json.dumps(shas, ensure_ascii=False)

    def _fn(conn, row):
        conn.execute("UPDATE budget_state SET last_failed_evidence_shas=?, updated_at=? WHERE scope_key=?",
                     (raw, _now_iso(), row["scope_key"]))
        return True
    _update_budget_row(base, _fn)
