#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""出包前硬门禁。任一项不合格即退出码 1，阻止打包。

用法：
    python scripts/prepack_check.py            # 检查当前技能目录
    python scripts/prepack_check.py --root <技能根>
    python scripts/prepack_check.py --self-test

检查六项：
  1. VERSION 首行 == SKILL.md 的 description / version / H1 三处标签
  2. references/*.md 全部被 SKILL.md 引用
  3. references/*.md 全部出现在 templates/AGENTS.block.md 路由表
  4. 引用了但文件不存在
  5. 所有 .md/.py/.sh 为 LF 换行（跨平台一致）
  6. 若存在 MANIFEST.json，其 SHA256 与实际文件一致

设计原则：只读、可重复、失败即非 0。不做自动修复——修复是人的决定。
"""

import argparse
import hashlib
import os
import subprocess
import json
import re
import sys
from pathlib import Path

SKIP_DIRS = {"__pycache__", ".git"}
TEXT_EXT = {".md", ".py", ".sh"}


def find_root(explicit):
    if explicit:
        return Path(explicit).expanduser().resolve()
    return Path(__file__).resolve().parents[1]


def check_version(root: Path) -> list:
    """VERSION 与 SKILL.md 三处标签一致。"""
    out = []
    vf = root / "VERSION"
    sk = root / "SKILL.md"
    if not vf.exists() or not sk.exists():
        return [("FAIL", "VERSION 或 SKILL.md 缺失")]
    ver = vf.read_text(encoding="utf-8").splitlines()[0].strip()
    txt = sk.read_text(encoding="utf-8")

    m_desc = re.search(r"^description:\s*严谨研发协议\s*(v[\d.]+(?:-[A-Za-z0-9.]+)?)", txt, re.M)
    m_ver = re.search(r'^[ \t]*version:\s*"?([\d.]+(?:-[A-Za-z0-9.]+)?)"?\s*$', txt, re.M)
    m_h1 = re.search(r"^#\s*严谨研发协议\s*(v[\d.]+(?:-[A-Za-z0-9.]+)?)", txt, re.M)

    desc = m_desc.group(1).lstrip("v") if m_desc else "?"
    fver = m_ver.group(1) if m_ver else "?"
    h1 = m_h1.group(1).lstrip("v") if m_h1 else "?"

    if desc == ver and fver == ver and h1 == ver:
        out.append(("PASS", f"版本四处一致：{ver}"))
    else:
        out.append(("FAIL", f"版本不一致 → VERSION={ver} description={desc} frontmatter={fver} H1={h1}"))
    return out


def check_routing(root: Path) -> list:
    """引用与路由闭合性。"""
    out = []
    ref_dir = root / "references"
    sk = root / "SKILL.md"
    tp = root / "templates" / "AGENTS.block.md"
    if not ref_dir.exists() or not sk.exists() or not tp.exists():
        return [("FAIL", "references/ 或 SKILL.md 或 templates/AGENTS.block.md 缺失")]

    actual = {p.name for p in ref_dir.glob("*.md")}
    cited = set(re.findall(r"references/([A-Za-z0-9_\-]+\.md)", sk.read_text(encoding="utf-8")))
    routed = set(re.findall(r"references/([A-Za-z0-9_\-]+\.md)", tp.read_text(encoding="utf-8")))

    out.append(("PASS" if actual == cited else "FAIL",
                f"细则被引用：{len(actual)} 个文件，未引用 {sorted(actual - cited) or '无'}"))
    out.append(("PASS" if actual == routed else "FAIL",
                f"细则被路由：{len(actual)} 个文件，未路由 {sorted(actual - routed) or '无'}"))
    out.append(("PASS" if not (cited - actual) else "FAIL",
                f"引用但无文件：{sorted(cited - actual) or '无'}"))
    out.append(("PASS" if not (routed - actual) else "FAIL",
                f"路由但无文件：{sorted(routed - actual) or '无'}"))
    return out


def check_section_refs(root: Path) -> list:
    """references 中「主文件 §N」指向的章节必须在 SKILL.md 真实存在。

    补此检查的原因：D9 曾因 execution-standard.md 写「§20 为摘要」而漏网——
    门禁只校验文件存在/被引用/被路由，不校验跨文件章节编号。
    """
    ref_dir = root / "references"
    sk = root / "SKILL.md"
    if not ref_dir.exists() or not sk.exists():
        return [("SKIP", "references/ 或 SKILL.md 缺失，跳过章节引用校验")]
    sections = set(re.findall(r"^##\s*(\d+)\.", sk.read_text(encoding="utf-8"), re.M))
    bad = []
    for p in sorted(ref_dir.glob("*.md")):
        hits = set(re.findall(r"主文件\s*§(\d+)", p.read_text(encoding="utf-8")))
        for num in sorted(hits, key=int):
            if num not in sections:
                bad.append(f"{p.name}→§{num}")
    return [("PASS" if not bad else "FAIL",
             f"章节引用：{'全部有效' if not bad else '指向不存在的章节 ' + str(bad)}")]


MAX_MAIN_LINES = 350


def check_size(root: Path) -> list:
    """主文件行数不得超过上限。

    为什么要查：§16 规定「超过 350 行必须先压缩」，但这条写规则已多次被违反
    （和「新增细则忘挂路由」同一类问题）。写规则不等于会遵守，必须靠门禁。
    """
    sk = root / "SKILL.md"
    if not sk.exists():
        return [("SKIP", "SKILL.md 缺失，跳过行数校验")]
    n = len(sk.read_text(encoding="utf-8").splitlines())
    if n > MAX_MAIN_LINES:
        return [("FAIL", f"主文件 {n} 行，超过上限 {MAX_MAIN_LINES}；先压缩既有内容或下沉细则，再新增")]
    return [("PASS", f"主文件行数：{n} / {MAX_MAIN_LINES}")]


def check_newline(root: Path) -> list:
    """全部文本文件为 LF。"""
    bad = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in TEXT_EXT:
            continue
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        b = p.read_bytes()
        if b"\r\n" in b:
            bad.append(p.relative_to(root).as_posix())
    return [("PASS" if not bad else "FAIL",
             f"换行符：{'全部 LF' if not bad else 'CRLF 文件 ' + str(bad)}")]


def check_manifest(root: Path) -> list:
    """MANIFEST 与实际文件一致。

    审核 F13 修复：原实现对空清单 `{"files":[]}` 会返回「全部一致」并放行。
    现要求：清单非空、路径唯一、路径不越界、每条哈希一致、无未声明文件。
    """
    mf = root / "MANIFEST.json"
    if not mf.exists():
        return [("SKIP", "无 MANIFEST.json，跳过哈希校验（技能源目录常见；发布 ZIP 必须有）")]
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
    except Exception as e:
        return [("FAIL", f"MANIFEST.json 解析失败：{e}")]

    entries = data.get("files")
    if not isinstance(entries, list) or not entries:
        return [("FAIL", "MANIFEST.files 为空或缺失——空清单不能证明任何完整性")]

    paths = [e.get("path", "") for e in entries if isinstance(e, dict)]
    if len(set(paths)) != len(paths):
        return [("FAIL", "MANIFEST 清单存在重复路径")]

    bad = []
    root_resolved = root.resolve()
    for item in entries:
        if not isinstance(item, dict):
            bad.append("非对象条目")
            continue
        rel = item.get("path", "")
        if not rel:
            bad.append("缺 path")
            continue
        fp = root / rel
        try:
            fp.resolve().relative_to(root_resolved)
        except ValueError:
            bad.append(rel + "(路径越界)")
            continue
        if not fp.exists():
            bad.append(rel + "(缺失)")
            continue
        h = hashlib.sha256(fp.read_bytes()).hexdigest()
        if h != item.get("sha256"):
            bad.append(rel + "(哈希不符)")

    actual = {q.relative_to(root).as_posix() for q in root.rglob("*")
              if q.is_file() and q.relative_to(root).as_posix() != "MANIFEST.json"
              and not any(k in q.relative_to(root).parts for k in ("__pycache__", ".local-changes", "personal", ".protocol-state", ".git"))
              and q.relative_to(root).as_posix() != "PRESERVED.json"}
    declared = {x for x in paths if x}
    undeclared = sorted(actual - declared)

    if bad:
        return [("FAIL", "MANIFEST 校验失败 " + str(len(bad)) + " 项：" + str(bad[:5]))]
    if undeclared:
        return [("FAIL", "有 " + str(len(undeclared)) + " 个文件未进清单：" + str(undeclared[:5]))]
    return [("PASS", "MANIFEST 哈希：" + str(len(entries)) + " 项全部一致，无未声明文件")]


# ---------------------------------------------------------------- S26 常驻层体量
# 审核裁决（06）建议先试行「常驻最多 8 条、1,000 字符」。
# 超过就说明主入口在承载本该按需分派的判据——把它移进 references，不要靠再压缩措辞硬塞。
RESIDENT_MAX_ITEMS = 8
RESIDENT_MAX_CHARS = 1000


def _resident_block(root: Path):
    """取入口模板里「常驻层」那一段的正文。找不到就返回 None（不判，标 UNVERIFIABLE）。"""
    f = root / "templates/AGENTS.block.md"
    if not f.exists():
        return None
    lines = f.read_text(encoding="utf-8").splitlines()
    start = None
    for i, ln in enumerate(lines):
        # 只认「标题行」为段起点；正文里提到「常驻层」三个字不算（否则会从段落中间切起）
        if ln.lstrip().startswith("#") and "常驻层" in ln and start is None:
            start = i
    if start is None:
        return None
    body = []
    for ln in lines[start + 1:]:
        if ln.strip().startswith("|") and "references/" in ln:
            break
        if ln.lstrip().startswith("#") and any(x.strip() for x in body):
            break
        body.append(ln)
    return "\n".join(body).strip()


def check_resident_size(root: Path) -> list:
    blk = _resident_block(root)
    if blk is None:
        return [("WARN", "常驻层：入口模板里找不到常驻层段，无法判定体量")]
    text = blk.strip()
    chars = len(text)
    items = len([l for l in text.splitlines()
                 if l.strip().startswith(("- ", "* ", "1.", "2.", "3.", "4.", "5.",
                                          "6.", "7.", "8.", "9."))])
    # D6：只报「被量段落」会让人以为整个入口就这么小。两个数必须并列：
    #   ① 被量的常驻段（本检查对象）
    #   ② 完整入口模板（宿主实际会注入的量）
    full_file = root / "templates/AGENTS.block.md"
    full_txt = full_file.read_text(encoding="utf-8") if full_file.exists() else ""
    full_chars = len(full_txt)
    full_lines = full_txt.count("\n") + 1 if full_txt else 0
    both = (f"常驻段 {items} 条 / {chars} 字符（上限 {RESIDENT_MAX_ITEMS} 条 / "
            f"{RESIDENT_MAX_CHARS} 字符）；完整入口模板 {full_lines} 行 / {full_chars} 字符"
            f"（两者均为模板计量；实发取回另行核验）")
    if chars <= RESIDENT_MAX_CHARS and items <= RESIDENT_MAX_ITEMS:
        return [("PASS", "常驻层体量：" + both)]
    over = []
    if items > RESIDENT_MAX_ITEMS:
        over.append(f"{items} 条 > {RESIDENT_MAX_ITEMS} 条")
    if chars > RESIDENT_MAX_CHARS:
        over.append(f"{chars} 字符 > {RESIDENT_MAX_CHARS} 字符")
    return [("FAIL", f"常驻层超编（{'；'.join(over)}）：把可按需分派的判据移到 references/，"
                     f"不要靠压缩措辞硬塞")]


# ---------------------------------------------------------------- S25 压行保行为
def rule_ids(root: Path) -> dict:
    """抽取「可被违反或被引用」的规则标识集合，用于压行前后的行为对账。

    口径：SKILL.md 的二级标题 + 所有 references/*.md 文件名 + 所有 scripts/*.py 文件名
          + 入口模板里的路由行目标。这些是「删掉就会少一个可验收行为」的最小集合。
    """
    sk = root / "SKILL.md"
    heads = []
    if sk.exists():
        for ln in sk.read_text(encoding="utf-8").splitlines():
            if ln.startswith("## "):
                heads.append(ln[3:].strip())
    refs = sorted(p.name for p in (root / "references").glob("*.md"))
    scripts = sorted(p.name for p in (root / "scripts").glob("*.py"))
    routing = []
    tb = root / "templates/AGENTS.block.md"
    if tb.exists():
        for ln in tb.read_text(encoding="utf-8").splitlines():
            if "references/" in ln:
                routing.extend(re.findall(r"references/([A-Za-z0-9_-]+\.md)", ln))
    return {"sections": heads, "references": refs, "scripts": scripts, "routing": sorted(set(routing))}


def check_behavior_baseline(root: Path) -> list:
    """若有 BEHAVIOR.baseline.json，则比对：少一个 ID 就是「压行丢了行为」。"""
    base = root / "BEHAVIOR.baseline.json"
    if not base.exists():
        return [("WARN", "行为基线未建立（无 BEHAVIOR.baseline.json）："
                         "本次压行无法证明「只改排版、没丢行为」")]
    try:
        old = json.loads(base.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        return [("FAIL", f"行为基线不是合法 JSON：{e}")]
    cur = rule_ids(root)
    lost = []
    for k in ("sections", "references", "scripts", "routing"):
        gone = sorted(set(old.get(k, [])) - set(cur.get(k, [])))
        if gone:
            lost.append(f"{k} 少 {len(gone)} 项：{gone[:5]}")
    if lost:
        return [("FAIL", "压行丢失既有行为/验收 ID —— " + "；".join(lost) +
                         "。压缩必须保住行为；语义改动需先补刻画样本再合入")]
    added = sum(len(set(cur.get(k, [])) - set(old.get(k, [])))
                for k in ("sections", "references", "scripts", "routing"))
    return [("PASS", f"行为对账：无丢失；新增 {added} 项")]


RULE_IDS = {f"M{i:02}" for i in range(1, 36)} | {f"Rule-{i}" for i in range(36, 56)}
REQUIRED_MACHINE = {"M03", "M04", "M10", "M11", "M19", "M22", "M23", "M25", "M26", "M27", "M30",
                    "Rule-36", "Rule-38", "Rule-39", "Rule-40", "Rule-42", "Rule-43", "Rule-44", "Rule-45", "Rule-46"}
MIN_MACHINE_SHARE = 30


def rule_metrics(root):
    from protocol_lib import state
    data=state.read_json(root/"templates/rule-register.json")
    if data.get("schema") not in (2, 3):
        raise ValueError("需要规则台账 schema 2 或 3")
    rows=data["rules"]
    if len(rows)!=len(RULE_IDS) or {row["id"] for row in rows}!=RULE_IDS:
        raise ValueError("规则台账缺项或重号")
    cards={r["id"] for r in state.read_json(root/"examples/wb-pilot/试验卡.json")}
    counts={"machine":0,"human":0,"host":0}
    machine=set()
    for row in rows:
        ident=row["id"]
        fields=("purpose","action","oracle","verification","applies_when","stage","evidence")
        if ident.startswith("Rule-") or data.get("schema") == 3:
            fields += ("positive","negative")
        if data.get("schema") == 3:
            if not isinstance(row.get("gates"), list) or not row["gates"]:
                raise ValueError("schema 3 规则缺多维 gates 数组 " + ident)
        if not all(isinstance(row.get(k),str) and row[k].strip() for k in fields):
            raise ValueError("缺验证条件 "+ident)
        if not isinstance(row.get("field_cards"),list) or set(row["field_cards"])-cards:
            raise ValueError("规则引用的现场卡缺失 "+ident)
        mode=row.get("mode")
        if mode not in counts:
            raise ValueError("验证分类须为 machine、human 或 host "+ident)
        counts[mode]+=1
        script=row.get("script")
        if script is not None and (not isinstance(script,str) or not re.fullmatch(r"[A-Za-z0-9_]+\.py",script)
                                   or not (root/"scripts"/script).is_file()):
            raise ValueError("引用检查器不存在或位置无效 "+ident)
        if mode=="machine":
            if not script or "--self-test" not in (root/"scripts"/script).read_text("utf-8"):
                raise ValueError("机器规则须引用具备自测入口的可执行检查器 "+ident)
            machine.add(ident)
    return {"counts":counts,"total":len(rows),"machine_share":counts["machine"]/len(rows),
            "minimum_percent":MIN_MACHINE_SHARE,"downgraded":sorted(REQUIRED_MACHINE-machine),
            "without_oracle":0}


def check_rule_executability(root):
    from entry_templates import entries
    try:
        metrics=rule_metrics(root)
        if metrics.get("total") == 55 and (root/"templates/rule-coverage-manifest.json").is_file():
            import rule_coverage
            cov_errs, cov_metrics = rule_coverage.validate_register_structure(root)
            if cov_errs:
                raise ValueError("多维规则覆盖清单不合规：" + "；".join(cov_errs[:5]))
        if any((root/"templates"/k).read_text("utf-8")!=v for k,v in entries(root).items()):
            raise ValueError("宿主入口与共同源不一致")
        counts=metrics["counts"]
        eligible=(counts["machine"]*100>=metrics["total"]*MIN_MACHINE_SHARE and not metrics["downgraded"])
        line=(f"规则台账 {metrics['total']} 条，machine {counts['machine']}，human {counts['human']}，host {counts['host']}。"
              f"machine 占比 {metrics['machine_share']:.2%}（下限 {MIN_MACHINE_SHARE}%），无判据 {metrics['without_oracle']}。")
        if metrics['downgraded']:
            line += " 既有机器判据降级 "+"、".join(metrics['downgraded'])
        return [("PASS" if eligible else "FAIL",line)]
    except (OSError,TypeError,ValueError,AttributeError,KeyError) as exc:
        return [("FAIL","规则台账或生成入口不可核对 "+str(exc))]


def check_behavior_runtime(root: Path) -> list:
    """D5：结构基线抓不到「语义反转」。

    审核反例：把「扣除退款」改成「忽略退款」，标题与文件都没变，结构对账 PASS。
    做法：直接跑验收器的反例集（105/135、对账单写成 135、M1 重复、入口 100 vs 70 等）。
    规则语义一旦反转，这些用例会立刻失败。
    """
    script = root / "scripts" / "accept.py"
    if not script.exists():
        return [("FAIL", "行为回归：缺 scripts/accept.py，无法跑反例集")]
    try:
        r = subprocess.run([sys.executable, "-B", "-X", "utf8", str(script), "--self-test"],
                           capture_output=True, encoding="utf-8", errors="strict", timeout=180)
    except Exception as e:
        return [("UNVERIFIABLE", f"行为回归无法执行：{type(e).__name__}: {e}")]
    out = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
    tail = out[-1] if out else "(无输出)"
    if r.returncode == 0 and out and tail.startswith(("[PASS]", "[SELF-TEST OK]", "→", "总计", "全部", "自测", "通过")):
        return [("PASS", f"行为回归（验收器反例集）：{tail[:90]}")]
    return [("FAIL", f"行为回归失败——规则语义可能已反转：{tail[:120]}")]


def cmd_snapshot(root: Path, out: Path) -> int:
    data = rule_ids(root)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8", newline="\n")
    n = sum(len(v) for v in data.values())
    print(f"行为基线已写：{out}（{n} 个标识）")
    return 0


def self_test() -> int:
    """阴性对照：故意造一个版本不一致的临时目录，必须报 FAIL。"""
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        r = Path(td)
        (r / "references").mkdir()
        (r / "templates").mkdir()
        (r / "VERSION").write_text("9.9.9\n", encoding="utf-8")
        (r / "SKILL.md").write_text(
            "---\ndescription: 严谨研发协议 v1.0.0，测试\nversion: 1.0.0\n---\n# 严谨研发协议 v1.0.0\n",
            encoding="utf-8")
        (r / "templates" / "AGENTS.block.md").write_text("无引用\n", encoding="utf-8")
        res = check_version(r)
        if not any(lv == "FAIL" for lv, _ in res):
            print("[SELF-TEST FAIL] 版本不一致未被检出，门禁不可信")
            return 1
        print("[SELF-TEST OK] 版本不一致被正确报为 FAIL")
    return 0


def check_rule_coverage_release(root: Path) -> tuple[bool, str]:
    """Release-only hard gate: run test_rule_coverage.py --json-out and verify 55/55 coverage, positive+negative.

    Fails if any rule's entry/test/fixture is missing, a negative test was not executed, coverage IDs are
    orphaned or duplicated, or rule-register and manifest digests disagree.
    Writes only to an external system-temp file (never mutates root).
    """
    script = root / "scripts" / "test_rule_coverage.py"
    if not script.is_file():
        return False, "缺 scripts/test_rule_coverage.py（全规则正反测试入口不存在）"
    import rule_coverage
    import tempfile
    with tempfile.TemporaryDirectory(prefix="erp-rc-gate-") as td:
        out_p = Path(td) / "rule-coverage-run.json"
        env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
        env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        try:
            proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(script), "--json-out", str(out_p)],
                                  cwd=str(root), env=env, capture_output=True, text=True, encoding="utf-8",
                                  timeout=240, check=False)
        except Exception as exc:
            return False, f"test_rule_coverage 运行异常：{type(exc).__name__}: {exc}"
        if proc.returncode != 0 or not out_p.is_file():
            tail = ((proc.stdout or "") + (proc.stderr or "")).strip()[-400:]
            return False, f"test_rule_coverage 退出码={proc.returncode} 未通过：{tail}"
        try:
            run_res = json.loads(out_p.read_text("utf-8"))
        except ValueError as exc:
            return False, f"test_rule_coverage --json-out 不是合法 JSON：{exc}"
    errs, metrics = rule_coverage.verify_with_run_results(root, run_res)
    if errs:
        return False, "55 条规则覆盖核验失败：" + "；".join(errs[:6])
    rates = metrics["layer_coverage_rates"]
    return True, (f"55/55 规则多维覆盖完整，正反测试实跑全过（run={run_res.get('passed')}/{run_res.get('total')}；"
                  f"machine 实测通过率 {rates['machine_verified_gates']}，human 结构绑定率 {rates['human_structured_binding_gates']}，"
                  f"host 协议实测率 {rates['host_protocol_tested_gates']}；host 真实未触发项保持 UNVERIFIABLE 不计 PASS）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=None)
    ap.add_argument("--release", action="store_true", help="校验解压后的发行件，强制要求清单与规则锁")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--snapshot", default="", help="导出行为基线到指定路径")
    args = ap.parse_args()

    if args.snapshot:
        return cmd_snapshot(find_root(args.root), Path(args.snapshot))

    if args.self_test:
        return self_test()

    root = find_root(args.root)
    print(f"技能根：{root}")
    print("-" * 56)

    results = []
    results += check_version(root)
    results += check_routing(root)
    results += check_section_refs(root)
    results += check_size(root)
    lines=(root/"SKILL.md").read_text("utf-8").splitlines() if (root/"SKILL.md").is_file() else []
    lines.extend(line for output in ("WORKBUDDY.txt","AGENTS.block.md")
                 if (root/"templates"/output).is_file()
                 for line in (root/"templates"/output).read_text("utf-8").splitlines())
    longest=max(map(len,lines),default=0)
    results.append(("PASS" if 0<longest<=300 else "FAIL",f"正文及入口最长行 {longest} / 300 字符"))
    results += check_newline(root)
    results += check_manifest(root)
    if args.release:
        import rule_lock
        code,note,_=rule_lock.verify(root)
        if code or not (root/"MANIFEST.json").is_file():
            results.append(("FAIL","成品基线或 MANIFEST 无法核对。"+note))
    results += check_resident_size(root)
    results += check_behavior_baseline(root)
    results += check_behavior_runtime(root)
    results += check_rule_executability(root)
    try:
        import skill_market
        _g, _m = skill_market.verify(root)
        _ok = _g[0][1] and _m[0][1]
        results.append(("PASS" if _ok else "FAIL",
                        "SKILL 头部同源：" + ("通用件仅参考验证器允许字段；市场版 8 字段+版本+正文同源" if _ok else (_g[0][2] if not _g[0][1] else _m[0][2]))))
    except Exception as exc:  # noqa: BLE001
        results.append(("FAIL", "SKILL 头部同源检查异常：" + str(exc)))
    try:
        import check_release_alignment
        _probs = check_release_alignment.check_alignment(root)
        results.append(("PASS" if not _probs else "FAIL",
                        "版本/六端对齐：" + ("当前入口与六端公开说明一致" if not _probs else "；".join(_probs[:3]))))
    except Exception as exc:  # noqa: BLE001
        results.append(("FAIL", "版本/六端对齐检查异常：" + str(exc)))
    if args.release and not any(level=="FAIL" for level,_ in results):
        for name in ("test_upgrade", "test_observability", "test_checklist", "dispatch_guard", "relay", "test_business380", "role_review", "workbench", "test_workbench_runtime", "test_collaboration",
                     "test_quality", "test_relay_receiver", "task_guard", "test_agents", "check_public", "test_router", "check_bundle", "test_first_run", "test_intent", "test_round4", "test_role_routing", "test_clarification_gate", "test_workspace_organizer", "test_repair_gate", "test_r29_states", "test_r31_hooks", "test_r33_entry", "test_r33_rounds", "skill_market", "check_release_alignment", "thinking_router", "probe_runner", "gate_kit", "hook_install", "test_r34_gates", "test_r34_handoff_hooks", "test_r35_core_gates", "test_r35_install_atomic", "test_r35_public_hygiene", "test_r35_stop_gates", "test_r36_rework_gates", "test_r37_closure_gates", "test_session_hygiene", "test_hygiene_redteam", "test_publish_hard_gates", "rule_coverage"):
            script=root/"scripts"/(name+".py")
            try:
                tested=subprocess.run([sys.executable,"-B","-X","utf8",str(script),"--self-test"], cwd=root,
                                      capture_output=True,encoding="utf-8",timeout=300,check=False)
                lines=(tested.stdout or tested.stderr).strip().splitlines()
                last=lines[-1][:180] if lines else "无自测输出"
                results.append(("PASS" if tested.returncode==0 and lines else "FAIL", f"{name} 自测 {last}"))
            except (OSError,subprocess.SubprocessError,UnicodeError) as exc:
                results.append(("FAIL",f"{name} 自测无法运行 {exc}"))

    if args.release and not any(level=="FAIL" for level,_ in results):
        bscript = root / "scripts" / "test_workbench_browser.py"
        if not bscript.is_file():
            results.append(("UNVERIFIABLE", "test_workbench_browser 脚本缺失，无法实测浏览器"))
        else:
            try:
                benv = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
                btested = subprocess.run([sys.executable, "-B", "-X", "utf8", str(bscript), "--self-test"],
                                         cwd=root, env=benv, capture_output=True, encoding="utf-8", timeout=180, check=False)
                blines = (btested.stdout or btested.stderr or "").strip().splitlines()
                blast = blines[-1][:180] if blines else "无自测输出"
                if btested.returncode == 0 and "R29-browser 24/24" in blast:
                    results.append(("PASS", f"test_workbench_browser 真实浏览器自测 {blast}"))
                elif btested.returncode == 3:
                    results.append(("UNVERIFIABLE", f"test_workbench_browser 未实测（UNVERIFIABLE） {blast}"))
                else:
                    results.append(("FAIL", f"test_workbench_browser 自测 rc={btested.returncode} {blast}"))
            except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
                results.append(("UNVERIFIABLE", f"test_workbench_browser 无法运行 {exc}"))

    if args.release and not any(level=="FAIL" for level,_ in results):
        bscript = root / "scripts" / "test_workbench_browser.py"
        if not bscript.is_file():
            results.append(("UNVERIFIABLE", "test_workbench_browser 脚本缺失，无法实测浏览器"))
        else:
            try:
                benv = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
                btested = subprocess.run([sys.executable, "-B", "-X", "utf8", str(bscript), "--self-test"],
                                         cwd=root, env=benv, capture_output=True, encoding="utf-8", timeout=180, check=False)
                blines = (btested.stdout or btested.stderr or "").strip().splitlines()
                blast = blines[-1][:180] if blines else "无自测输出"
                if btested.returncode == 0 and "R29-browser 24/24" in blast:
                    results.append(("PASS", f"test_workbench_browser 真实浏览器自测 {blast}"))
                elif btested.returncode == 3:
                    results.append(("UNVERIFIABLE", f"test_workbench_browser 未实测（UNVERIFIABLE） {blast}"))
                else:
                    results.append(("FAIL", f"test_workbench_browser 自测 rc={btested.returncode} {blast}"))
            except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
                results.append(("UNVERIFIABLE", f"test_workbench_browser 无法运行 {exc}"))

    if args.release and not any(level=="FAIL" for level,_ in results):
        try:
            cov_ok, cov_msg = check_rule_coverage_release(root)
            results.append(("PASS" if cov_ok else "FAIL", cov_msg))
        except Exception as exc:
            results.append(("FAIL", f"55 条规则覆盖发行门异常：{type(exc).__name__}: {exc}"))

    fails = 0
    for level, msg in results:
        print(f"[{level}] {msg}")
        if level in ("FAIL","UNVERIFIABLE") or (args.release and level=="SKIP"):
            fails += 1

    print("-" * 56)
    if fails:
        print(f"→ {fails} 项不合格，**不得出包**")
        return 1
    print("→ 发行件完整性通过（测试候选）" if args.release else "→ 源码门禁通过；发行件另用 --release 核对")
    return 0


if __name__ == "__main__":
    sys.exit(main())
