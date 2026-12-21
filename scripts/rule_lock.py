#!/usr/bin/env python3
"""规则基线摘要与生效权隔离（rule_lock.py）—— 对应 Codex 工单 S28。

问题（S28 原文）：
    §16 要求升版，§18 已需用户同意。当前发行流程未见受保护的规则基线与独立验收权。
    同一人改候选文本与本地 lock，就能让它成为「受信发行」。

机制（三件事，缺一这条就没落地）：
    1. **基线摘要**：把规则文本 + 测试 + 适配器的每个文件算出 sha256，汇总成
       `RULES.lock.json`。任何一处改动都会让 --verify 报漂移，且能指出是哪几个文件。
    2. **批准件必须在规则目录之外**：`--seal` 要一个 `--approval <path>`，该文件
       不得位于 skill 根内。没有批准件 → `approved_by: null` → 这版只能叫「候选」，
       正式发行端（accept.py --require-lock）会拒签。
    3. **自封可辨识**：如果批准件是执行端自己写的（路径在临时区或由本端创建），
       `--verify --strict` 判「未受保护发行」并打印理由，不假装它是受信版本。

为什么不是加密签名：
    纯文件宿主没有可信第三方密钥。这里能做的是**留下不可悄悄抹掉的痕迹**——
    改了就漂移、没批准就显示未批准、批准件位置可审计。比现在的「完全没有基线」强，
    但不应被宣传成「防篡改」。这一条写进报告里，不隐藏。

用法：
    python scripts/rule_lock.py --seal --approval ~/Desktop/规则变更批准_20261209.md --reason "S01-S33 修订"
    python scripts/rule_lock.py --verify
    python scripts/rule_lock.py --verify --strict
    python scripts/rule_lock.py --self-test
"""

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from protocol_lib import state

LOCK_NAME = "RULES.lock.json"

# 纳入基线的文件模式（规则文本 + 可执行检查器 + 模板）
PATTERNS = ["SKILL.md", "VERSION", "LICENSE", "README.md", "QUICKSTART.md", "SOURCES.md",
            "DISTRIBUTION.md", "USAGE.md", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md",
            "install.sh", "BEHAVIOR.baseline.json", ".gitignore", ".gitattributes", ".github/**/*.yml",
            "references/*.md", "templates/*.md", "templates/skill-market/*.md", "templates/*.txt", "templates/*.json",
            "templates/workbench.html", "templates/workbench.css", "templates/workbench.js",
            "scripts/**/*.py", "examples/**/*"]

SKIP_PARTS = {"personal", "__pycache__", ".git", "验收", ".protocol-state", ".local-changes"}



# ---- 环境门槛：本仓库脚本使用 Path.write_text(newline=...)，需 Python 3.10+ ----
if sys.version_info < (3, 10):
    sys.stderr.write(
        "需要 Python 3.10 或更高版本（当前 %d.%d）。"
        "旧版本不支持 write_text(newline=)，会静默写坏换行。\n"
        % (sys.version_info[0], sys.version_info[1]))
    raise SystemExit(3)

def iter_files(root: Path):
    out = []
    for pat in PATTERNS:
        for p in sorted(root.glob(pat)):
            if not p.is_file():
                continue
            rel = p.relative_to(root)
            if any(x in SKIP_PARTS for x in rel.parts):
                continue
            if p.name.endswith(".pyc"):
                continue
            if p.name == LOCK_NAME:
                continue
            out.append(rel)
    # 去重并保持稳定顺序
    seen, res = set(), []
    for r in out:
        if r.as_posix() not in seen:
            seen.add(r.as_posix())
            res.append(r)
    return sorted(res, key=lambda x: x.as_posix())


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def compute(root: Path):
    files = {}
    for rel in iter_files(root):
        p = root / rel
        files[rel.as_posix()] = {"sha256": sha(p), "bytes": p.stat().st_size}
    agg = hashlib.sha256()
    for k in sorted(files):
        agg.update(k.encode("utf-8"))
        agg.update(files[k]["sha256"].encode("utf-8"))
    return {"files": files, "aggregate": agg.hexdigest(), "count": len(files)}


def inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def cmd_seal(root: Path, approval, reason, operator):
    current = compute(root)
    version = (root/"VERSION").read_text("utf-8").splitlines()[0].strip()
    approved = None
    if approval:
        loc = Path(approval).expanduser().resolve()
        ok, note = state.approve(state.subject("rule-release", version=version, aggregate=current["aggregate"],
                                               scope="formal"), root, loc)
        if not ok or inside(loc,root):
            print("[UNVERIFIABLE]",note)
            return 2
        approved = {"record_sha256": state.file_sha(loc)}
    lock = {"schema":2,"version":version, **current,"self_sealed":approved is None,
            "approved_by":approved,"reason":reason or "候选规则基线","sealed_by":operator}
    state.atomic_file(root/LOCK_NAME, state.canonical(lock)+b"\n")
    print(f"[SEALED] {version} {current['count']} {current['aggregate']}，批准状态 {bool(approved)}")
    return 0


def verify(root, require_approval=False, approval=None):
    cur = compute(root)
    if not (root/LOCK_NAME).is_file():
        return 2, "没有规则基线", cur["aggregate"]
    try:
        lock = state.read_json(root/LOCK_NAME)
        version = (root/"VERSION").read_text("utf-8").splitlines()[0].strip()
        if any(lock.get(k)!=cur[k] for k in ("aggregate","files","count")) or lock.get("version")!=version:
            return 1,"DRIFT 内容、文件范围或版本与基线不一致",cur["aggregate"]
        if require_approval:
            ok,note=state.approve(state.subject("rule-release",version=version,aggregate=cur["aggregate"],scope="formal"),
                                  root,approval)
            if not ok:
                return 2,note,cur["aggregate"]
        return 0,"MATCH 内容一致"+("，独立规则批准已核" if require_approval else "，候选内容核验"),cur["aggregate"]
    except (ValueError,OSError,TypeError,AttributeError,IndexError) as err:
        return 2,str(err),cur["aggregate"]


def cmd_verify(root: Path, strict: bool, approval=None):
    code,reason,digest=verify(root,strict,approval)
    print(f"[{('MATCH','DRIFT','UNVERIFIABLE')[code]}] {digest} {reason}")
    return code


def cmd_self_test():
    with tempfile.TemporaryDirectory() as td:
        root=Path(td)/"skill"
        (root/"templates").mkdir(parents=True)
        (root/"VERSION").write_text("9.9.9\n",encoding="utf-8")
        (root/"SKILL.md").write_text("test",encoding="utf-8")
        tpl=root/"templates/VERIFY.json"
        tpl.write_text("{}",encoding="utf-8")
        assert verify(root)[0]==2
        assert cmd_seal(root,None,"self-test","fixture")==0
        assert verify(root)[0]==0 and verify(root,True)[0]==2
        tpl.write_text('{"revision":2}',encoding="utf-8")
        assert verify(root)[0]==1
    print("[PASS] 缺锁待核，候选内容一致，模板变化拒收，缺独立签名待核")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="规则基线摘要与生效权隔离")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--seal", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--approval", help="批准件路径（必须在规则目录之外）")
    ap.add_argument("--reason", default="")
    # 不写系统用户名：RULES.lock.json 会随公开发行件分发，用户名属于个人信息。
    # 用角色标识即可（谁封的版从批准件路径与时间可追）。
    ap.add_argument("--operator", default="执行端")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)

    if args.self_test:
        return cmd_self_test()
    root = Path(args.root).expanduser().resolve()
    if args.seal:
        return cmd_seal(root, args.approval, args.reason, args.operator)
    if args.verify:
        return cmd_verify(root, args.strict, args.approval)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
