#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双份技能同步与哈希对账。

用法：
    python sync_skill.py                      # 用户级 -> SkillA 项目级
    python sync_skill.py --target <dir>       # 指定目标
    python sync_skill.py --check              # 只对账，不复制
    python sync_skill.py --self-test          # 先证明本脚本能报 FAIL

退出码：0 = 一致；1 = 不一致或错误。
"""

import argparse
import hashlib
import sys
from pathlib import Path

from protocol_lib import state, upgrade

SKILL_NAME = "engineering-research-protocol"
SRC = Path.home() / ".workbuddy" / "skills" / SKILL_NAME
DEFAULT_TARGET = Path.cwd() / ".workbuddy" / "skills" / SKILL_NAME
IGNORE = {"__pycache__", ".git", ".DS_Store", "Thumbs.db", "personal", ".local-changes", ".protocol-state", "PRESERVED.json", "验收"}
# personal/ 是本机画像层，绝不可随核心同步或进入工作区/跨端包（见审核 F02）


def walk(root: Path) -> dict:
    """Compare actual bytes in the same managed manifest used by the installer."""
    if not root.is_dir():
        return {}
    known=upgrade.managed(root)
    return {k:state.file_sha(root/k) if (root/k).is_file() else None for k in known}


def compare(src: dict, dst: dict) -> dict:
    src_keys, dst_keys = set(src), set(dst)
    return {
        "only_src": sorted(src_keys - dst_keys),
        "only_dst": sorted(dst_keys - src_keys),
        "diff": sorted(k for k in src_keys & dst_keys if src[k] != dst[k]),
        "same": sorted(k for k in src_keys & dst_keys if src[k] == dst[k]),
    }


def report(diff: dict) -> bool:
    ok = not (diff["only_src"] or diff["only_dst"] or diff["diff"])
    print(f"一致文件：{len(diff['same'])}")
    if diff["only_src"]:
        print(f"[FAIL] 仅源端存在（{len(diff['only_src'])}）：")
        for k in diff["only_src"]:
            print(f"  - {k}")
    if diff["only_dst"]:
        print(f"[FAIL] 仅目标端存在（{len(diff['only_dst'])}）：")
        for k in diff["only_dst"]:
            print(f"  - {k}")
    if diff["diff"]:
        print(f"[FAIL] 哈希不一致（{len(diff['diff'])}）：")
        for k in diff["diff"]:
            print(f"  - {k}")
    print("→ 对账通过" if ok else "→ 对账失败")
    return ok


def self_test() -> int:
    """构造必然不一致的输入，确认 report 会返回 False。"""
    fake = {"only_src": ["x"], "only_dst": [], "diff": [], "same": []}
    if report(fake) is not False:
        print("[SELF-TEST FAIL] 脚本无法识别差异，不可信")
        return 1
    print("[SELF-TEST OK] 脚本能报 FAIL")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", type=Path, default=DEFAULT_TARGET)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    if not SRC.exists():
        print(f"[FAIL] 源目录不存在：{SRC}")
        return 1

    if not args.check:
        import install
        target = args.target.resolve()
        with state.short_lock(upgrade.store_root(target)/'skill-installations'/target.name):
            upgrade.recover(target)
            if not install.check_dir(SRC,target)[0] or upgrade.legacy_dirs(target):
                ok,reason=install.install_dir(SRC,target,False)
                if not ok:
                    print('[FAIL]',reason)
                    return 1

    src = walk(SRC)
    dst = walk(args.target)
    print(f"源：{SRC}（{len(src)} 文件）")
    print(f"目标：{args.target}（{len(dst)} 文件）")
    return 0 if report(compare(src, dst)) else 1


if __name__ == "__main__":
    sys.exit(main())
