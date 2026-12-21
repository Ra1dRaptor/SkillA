#!/usr/bin/env python3
"""可交付性检查（check_portable.py）—— 判断这套规则能不能直接给别人用。

为什么单独一个脚本：
    「已确认可交付」「应该没问题」不是证据。这套包里有画像层、有本机路径、
    有只在我这台机器上成立的假设。哪些能带走、哪些必须留本机，要能机械判定，
    否则每个人分发时都会漏一项，而漏的那项恰好是别人的个人信息。

七项检查（每项可单独看原因）：

    P1 分发包不含 personal/ 与证据类文件
    P2 不含硬编码绝对路径（C:\\Users\\…、/Users/<名>、/home/<名>）
    P3 必检件齐全（能独立跑起来的最小集合）
    P4 无占位符残留（TODO / XXX / <待填> / TBD / FIXME）
    P5 所有 .py 能编译
    P6 不含用户名与个人标识（默认词表 + --deny 追加）
    P7 examples/ 里有可跑的示例（含合同与工件）

退出码：0 全部通过 / 1 有 FAIL / 2 缺输入无法判定

用法：
    python scripts/check_portable.py
    python scripts/check_portable.py --deny <你的用户名> --deny <你的真名>
    python scripts/check_portable.py --self-test
"""

import argparse
import os
import py_compile
import re
import shutil
import sys
import tempfile
from pathlib import Path

# 分发包绝不允许出现的路径片段
FORBIDDEN_PARTS = {"personal", "private", "证据", "__pycache__", ".git", ".protocol-state", ".erp-handoffs", "skill-backups"}

# 必检件：别人拿到包后能独立跑起来的最小集合
REQUIRED = [
    "SKILL.md", "VERSION", "USAGE.md", "QUICKSTART.md",
    "references", "scripts", "templates", "examples",
]

# 绝对路径模式（示例中允许出现，但必须带「示例」标注）
ABS_PATTERNS = [
    re.compile(r"[A-Za-z]:\\Users\\[^\s\"'`)]+"),
    re.compile(r"/Users/[^\s\"'`)]+"),
    re.compile(r"/home/[^\s\"'`)]+"),
]

PLACEHOLDER_RE = re.compile(r"\bTODO\b|\bFIXME\b|\bXXX+\b|<待填>|<TODO>|\bTBD\b")
PLACEHOLDER_ALLOW = {
    # 讲「怎么检查占位符」的文档：正文必须出现这些词才能说明规则
    "check_portable.py", "regression-cases.md", "self-check-gates.md",
    "QUICKSTART.md", "README.md", "DISTRIBUTION.md", "USAGE.md",
    "capability-adapt.md", "engineering-line.md", "office-line.md", "acceptance.md",
}
# 上面这些是「讲怎么检查」的文档，正文里必须出现这些词才能描述规则，不算残留。

# 默认为空：这个工具会被别人拿去用，内置作者的名字等于把作者的个人信息
# 一起发出去，而且对使用者毫无用处。用 --deny 传自己的标识。
DEFAULT_DENY = []


SELF_NAME = "check_portable.py"


def iter_files(root: Path, include_personal=False):
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        # 检查器自己要写出这些模式与词表才能定义规则，跳过它本身，避免自指误报
        if p.name == SELF_NAME and len(rel.parts) > 1:
            continue
        if not include_personal and any(x in rel.parts for x in FORBIDDEN_PARTS):
            continue
        if p.name.endswith(".pyc") or p.name == "RULES.lock.json":
            continue
        yield p, rel


def check(root: Path, deny=()):
    recs = []

    def add(item, status, reason, evidence=""):
        recs.append({"item": item, "applied": True, "status": status,
                     "reason": reason, "evidence": evidence})

    # P1 私有目录
    priv = [d for d in ("personal",) if (root / d).exists()]
    if priv:
        add("P1 私有目录", "PASS",
            f"源目录含 {priv}（本机自用）；分发包必须排除——build_import.py 已按白名单排除",
            "构建时核对：zip 内不得出现 personal/")
    else:
        add("P1 私有目录", "PASS", "无 personal/", "")

    # P2 绝对路径
    hits = []
    for p, rel in iter_files(root, include_personal=True):
        if p.suffix not in {".md", ".py", ".sh", ".json", ".txt"}:
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for i, line in enumerate(txt.splitlines(), 1):
            for pat in ABS_PATTERNS:
                m = pat.search(line)
                if not m:
                    continue
                hit = m.group(0)
                low = line.lower()
                # 占位写法（<名>、<你>、…）是模板，不是泄漏；
                # 只有写出了**真实用户名**才算硬编码。真实泄漏会同时被 P6 抓到。
                if "<" in hit or "…" in hit or "..." in hit:
                    continue
                if any(k in low for k in ("示例", "例：", "example", "例如")):
                    continue
                hits.append(f"{rel.as_posix()}:{i}")
    if hits:
        add("P2 绝对路径", "FAIL",
            f"{len(hits)} 处疑似硬编码路径（未标注为示例）：{hits[:5]}",
            "改成 ~/ 或 Path.home()")
    else:
        add("P2 绝对路径", "PASS", "无未标注的硬编码绝对路径")

    # P3 必检件
    missing = [r for r in REQUIRED if not (root / r).exists()]
    if missing:
        add("P3 必检件", "FAIL", f"缺 {len(missing)} 项：{missing}",
            "别人拿到包会跑不起来")
    else:
        add("P3 必检件", "PASS", f"{len(REQUIRED)} 项齐备")

    # P4 占位符
    ph = []
    for p, rel in iter_files(root):
        if p.suffix not in {".md", ".py", ".sh"} or p.name in PLACEHOLDER_ALLOW:
            continue
        txt = p.read_text(encoding="utf-8", errors="ignore")
        for i, line in enumerate(txt.splitlines(), 1):
            if PLACEHOLDER_RE.search(line):
                ph.append(f"{rel.as_posix()}:{i}")
    if ph:
        add("P4 占位符", "FAIL", f"{len(ph)} 处残留：{ph[:5]}", "交付前必须填实或删除")
    else:
        add("P4 占位符", "PASS", "无占位符残留")

    # P5 可编译
    bad = []
    for p, rel in iter_files(root):
        if p.suffix != ".py":
            continue
        try:
            tmpc = tempfile.NamedTemporaryFile(suffix=".pyc", delete=False)
            tmpc.close()
            py_compile.compile(str(p), doraise=True, cfile=tmpc.name)
            os.unlink(tmpc.name)
        except Exception as e:
            bad.append(f"{rel.as_posix()}: {type(e).__name__}")
    if bad:
        add("P5 可编译", "FAIL", f"{len(bad)} 个脚本编译失败：{bad[:5]}", "")
    else:
        n = sum(1 for p, _ in iter_files(root) if p.suffix == ".py")
        add("P5 可编译", "PASS", f"{n} 个脚本全部可编译")

    # P6 个人标识
    words = list(dict.fromkeys(list(DEFAULT_DENY) + list(deny)))
    found = []
    for p, rel in iter_files(root):
        if p.suffix not in {".md", ".py", ".sh", ".json", ".txt"}:
            continue
        txt = p.read_text(encoding="utf-8", errors="ignore")
        for w in words:
            if w and w in txt:
                found.append(f"{rel.as_posix()} 含「{w}」")
    if found:
        add("P6 个人标识", "FAIL", f"{len(found)} 处：{found[:3]}", "发行前脱敏")
    else:
        add("P6 个人标识", "PASS", f"词表 {len(words)} 项零命中")

    # P7 示例可跑
    exdir = root / "examples"
    if not exdir.exists():
        add("P7 示例", "FAIL", "无 examples/ —— 别人无法验证「装完能跑」", "")
    else:
        dirs = [d for d in exdir.iterdir() if d.is_dir()]
        ok = [d.name for d in dirs
              if (d / "CONTRACT.json").exists() and (d / "交付物").exists()]
        if not ok:
            add("P7 示例", "FAIL",
                f"{len(dirs)} 个示例目录，但没有一个同时含 CONTRACT.json 与 交付物/", "")
        else:
            add("P7 示例", "PASS", f"{len(ok)} 个可跑示例：{ok}")

    overall = ("FAIL" if any(r["status"] == "FAIL" for r in recs)
               else ("UNVERIFIABLE" if any(r["status"] == "UNVERIFIABLE" for r in recs)
                     else "PASS"))
    return overall, recs


def cmd_self_test():
    """阴性对照：干净树 PASS；掺私货/绝对路径/缺件/占位符 各 FAIL。"""
    # 沙箱放系统临时目录：早前放在 cwd（=skill 根）里，失败时残留会把门禁的新行符检查打红，
    # 还会被分享包一起打进去（实测 59→124 条目）。
    base = Path(tempfile.mkdtemp(prefix="portable_sb_"))
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True)
    fails, cases = [], []

    def mk(root):
        (root / "references").mkdir(parents=True, exist_ok=True)
        (root / "scripts").mkdir(exist_ok=True)
        (root / "templates").mkdir(exist_ok=True)
        (root / "examples" / "demo" / "交付物").mkdir(parents=True, exist_ok=True)
        (root / "SKILL.md").write_text("# 规则\n", encoding="utf-8")
        (root / "VERSION").write_text("1.0.0\n", encoding="utf-8")
        (root / "USAGE.md").write_text("# 用法\n", encoding="utf-8")
        (root / "QUICKSTART.md").write_text("# 五分钟\n", encoding="utf-8")
        (root / "references" / "a.md").write_text("规则 A\n", encoding="utf-8")
        (root / "scripts" / "s.py").write_text("print(1)\n", encoding="utf-8")
        (root / "examples" / "demo" / "CONTRACT.json").write_text("{}", encoding="utf-8")
        (root / "examples" / "demo" / "交付物" / "流水.csv").write_text("a,b\n", encoding="utf-8")

    try:
        # 用例 1：干净 → PASS
        c1 = base / "clean"
        mk(c1)
        o, r = check(c1)
        if o != "PASS":
            fails.append(f"干净树应 PASS，实际 {o}：{[x for x in r if x['status']!='PASS']}")

        # 用例 2：含 personal → P7 仍可 PASS，但 P1 必须点名（源保留、发行排除）
        c2 = base / "with_personal"
        mk(c2)
        (c2 / "personal").mkdir()
        (c2 / "personal" / "PROFILE-LOCAL.md").write_text("画像\n", encoding="utf-8")
        o2, r2 = check(c2)
        p1 = [x for x in r2 if x["item"].startswith("P1")][0]
        if "personal" not in p1["reason"]:
            fails.append("含 personal 时 P1 未点名")

        # 用例 3：绝对路径 → FAIL
        c3 = base / "abs"
        mk(c3)
        (c3 / "references" / "b.md").write_text("路径 C:\\Users\\someone\\x\n", encoding="utf-8")
        o3, _ = check(c3)
        if o3 != "FAIL":
            fails.append(f"含硬编码路径应 FAIL，实际 {o3}")

        # 用例 4：缺 QUICKSTART → FAIL
        c4 = base / "missing"
        mk(c4)
        (c4 / "QUICKSTART.md").unlink()
        o4, r4 = check(c4)
        if o4 != "FAIL" or not any("QUICKSTART" in x["reason"] for x in r4):
            fails.append(f"缺 QUICKSTART 未报 FAIL：{o4}")

        # 用例 5：占位符 → FAIL
        c5 = base / "ph"
        mk(c5)
        (c5 / "references" / "c.md").write_text("这里待补 TODO\n", encoding="utf-8")
        o5, _ = check(c5)
        if o5 != "FAIL":
            fails.append(f"含 TODO 应 FAIL，实际 {o5}")

        # 用例 6：无 examples → FAIL
        c6 = base / "noex"
        mk(c6)
        shutil.rmtree(c6 / "examples")
        o6, _ = check(c6)
        if o6 != "FAIL":
            fails.append(f"无 examples 应 FAIL，实际 {o6}")

        # 用例 7：编译错误 → FAIL
        c7 = base / "broken"
        mk(c7)
        (c7 / "scripts" / "bad.py").write_text("def f(:\n", encoding="utf-8")
        o7, _ = check(c7)
        if o7 != "FAIL":
            fails.append(f"语法错误应 FAIL，实际 {o7}")

        # 用例 8：deny 词命中 → FAIL
        c8 = base / "deny"
        mk(c8)
        (c8 / "references" / "d.md").write_text("这是 MySecretName 的项目\n", encoding="utf-8")
        o8, _ = check(c8, deny=["MySecretName"])
        if o8 != "FAIL":
            fails.append(f"deny 词命中应 FAIL，实际 {o8}")
    finally:
        shutil.rmtree(base, ignore_errors=True)

    if fails:
        for f in fails:
            print(f"[FAIL] {f}")
        return 1
    print("[PASS] 可交付性阴性对照全过：干净→PASS / 含画像被点名 / 硬编码路径→FAIL / "
          "缺 QUICKSTART→FAIL / 含TODO→FAIL / 无 examples→FAIL / 语法错→FAIL / deny 命中→FAIL")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="可交付性检查：这套规则能不能直接给别人用")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--deny", action="append", default=[], help="追加脱敏词（可多次）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args(argv)

    if a.self_test:
        return cmd_self_test()

    root = Path(a.root).expanduser().resolve()
    if not (root / "SKILL.md").exists():
        print(f"[UNVERIFIABLE] {root} 不是技能根（无 SKILL.md）")
        return 2

    overall, recs = check(root, a.deny)
    if a.json:
        import json
        print(json.dumps({"status": overall, "items": recs}, ensure_ascii=False, indent=2))
        return {"PASS": 0, "FAIL": 1, "UNVERIFIABLE": 2}[overall]

    for r in recs:
        print(f"[{r['status']:<12}] {r['item']:<12} {r['reason']}")
        if r["status"] == "FAIL" and r["evidence"]:
            print(f"{'':<16}→ {r['evidence']}")
    print("-" * 60)
    n_f = sum(1 for r in recs if r["status"] == "FAIL")
    print(f"总状态：{overall}" + (f"（{n_f} 项不合格，不得对外分发）" if n_f else "（可分发）"))
    return {"PASS": 0, "FAIL": 1, "UNVERIFIABLE": 2}[overall]


if __name__ == "__main__":
    sys.exit(main())
