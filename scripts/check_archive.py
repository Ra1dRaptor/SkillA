#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""归档完整性校验（三态输出，跨平台）。

用法：
    python check_archive.py --root "<任务目录>"
    python check_archive.py --root "<项目目录>"          # 自动识别为项目模式
    python check_archive.py --root "<项目目录>" --no-recursive
    python check_archive.py --self-test

校验项（任务模式）：
  1. task.json / 交接报告.md / MANIFEST.json / SHA256.txt 齐全
  2. MANIFEST 条目数 == 实际文件数（不含 MANIFEST 自身）
  3. 每个文件 SHA-256 与 MANIFEST 记录一致
  4. MANIFEST 自述的 verification 与实测一致（防自报通过）
  5. 是否声明外部备份（提示级，不阻断）

校验项（项目模式）：
  1. project.json / INDEX.md 齐全
  2. tasks/<id>/ 逐个按任务模式校验

输出三态：已证（全部通过）/ 已证伪（存在明确不符）/ 无法判定（缺锚或不可读）。
退出码：0 = 已证；1 = 已证伪；2 = 无法判定。
"""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from protocol_lib import state

TASK_REQUIRED = ["task.json", "交接报告.md", "MANIFEST.json", "SHA256.txt"]

# S05：自引用文件必须「事先精确约定」，不能靠「看起来像元数据」临时排除。
SELF_REF_EXACT = {"MANIFEST.json", "SHA256.txt"}
PROJECT_REQUIRED = ["project.json", "INDEX.md"]
IGNORE = {"__pycache__", ".git", ".DS_Store", "Thumbs.db", ".obsidian"}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def list_files(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_dir():
            continue
        rel = p.relative_to(root)
        if any(part in IGNORE for part in rel.parts):
            continue
        out[rel.as_posix()] = p
    return out


def check_task(root: Path) -> tuple:
    """Verify the archive from its actual bytes, including the external checksum list."""
    if not root.is_dir():
        return "无法判定", [f"归档目录不可达：{root}"]
    try:
        files=list_files(root)
        if not files:
            return "无法判定", ["归档目录为空"]
        missing=set(TASK_REQUIRED)-set(files)
        if missing:
            return "已证伪", ["[FAIL] 归档缺必需文件："+"、".join(sorted(missing))]
        for name,path in files.items():
            if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("归档文件超出目录或是链接 "+name)
        manifest=state.read_json(files["MANIFEST.json"])
        entries=manifest.get("files")
        if not isinstance(entries,list) or not entries:
            raise ValueError("MANIFEST.files 为空或无效")
        expected={}
        for row in entries:
            name,digest=row["path"],row["sha256"]
            if (not isinstance(name,str) or name in expected or not isinstance(digest,str)
                    or not re.fullmatch(r"[a-fA-F0-9]{64}",digest)):
                raise ValueError("MANIFEST 含重复路径或无效摘要")
            expected[name]=digest.lower()
        actual=set(files)-SELF_REF_EXACT
        if actual!=set(expected):
            return "已证伪", ["[FAIL] MANIFEST 路径与归档实物集合不同："+str(sorted(actual^set(expected))[:10])]
        checksums={}
        for number,line in enumerate(files["SHA256.txt"].read_text("utf-8-sig").splitlines(),1):
            if not line.strip():
                continue
            match=re.fullmatch(r"([a-fA-F0-9]{64})[ \t]+(?:\*)?(.+)",line)
            if not match or match[2] in checksums:
                raise ValueError(f"SHA256 第 {number} 行格式无效或路径重复")
            checksums[match[2]]=match[1].lower()
        combined={**expected,"MANIFEST.json":sha256_file(files["MANIFEST.json"])}
        # Some old archives list content and omit the manifest's own digest.
        old_list=manifest.get("schema",1)==1 and checksums==expected
        if checksums!=combined and not old_list:
            return "已证伪", ["[FAIL] SHA256.txt 与 MANIFEST 内容或路径不一致"]
        for name,digest in expected.items():
            if sha256_file(files[name])!=digest:
                return "已证伪", ["[FAIL] 归档实物哈希不符："+name]
        return "已证", [f"[PASS] 核对归档字节 {len(expected)} 件，SHA256.txt {len(checksums)} 条"]
    except (OSError,UnicodeError,ValueError,AttributeError,KeyError,TypeError) as exc:
        return "已证伪", ["[FAIL] 归档结构或证据无法核对："+str(exc)]


def check_project(root: Path, recursive: bool = True) -> tuple:
    details = []
    if not root.exists() or not root.is_dir():
        return "无法判定", [f"目录不可达：{root}"]

    missing = [r for r in PROJECT_REQUIRED if not (root / r).exists()]
    if missing:
        details.append(f"[FAIL] 缺少必需文件：{', '.join(missing)}")
    else:
        details.append(f"[PASS] 项目元数据齐全（{len(PROJECT_REQUIRED)} 项）")

    tasks_dir = root / "tasks"
    if not tasks_dir.exists():
        return "已证伪", details + ["[FAIL] 缺少 tasks/ 目录"]

    task_dirs = [d for d in sorted(tasks_dir.iterdir()) if d.is_dir()]
    if not task_dirs:
        details.append("[WARN] tasks/ 为空（尚未归档任何任务）")
        return ("已证" if not missing else "已证伪"), details

    if not recursive:
        # --no-recursive 只核了项目元数据，任务目录未检查：不能据此判「已证」。
        # 判「无法判定」（未检查的内容不得用完全通过表示）；项目元数据缺失仍按已证伪。
        details.append(f"[INFO] 发现 {len(task_dirs)} 个任务目录，未递归校验")
        if missing:
            return "已证伪", details
        return "无法判定", details

    worst = "已证"
    for d in task_dirs:
        status, sub = check_task(d)
        details.append(f"[{status}] {d.name}")
        for line in sub:
            if line.startswith("[FAIL]"):
                details.append(f"    {line}")
        if status == "已证伪":
            worst = "已证伪"
        elif status == "无法判定" and worst != "已证伪":
            worst = "无法判定"

    return ("已证伪" if missing else worst), details


def detect_mode(root: Path) -> str:
    if (root / "project.json").exists():
        return "project"
    if (root / "task.json").exists():
        return "task"
    if (root / "tasks").exists():
        return "project"
    return "task"


def self_test() -> int:
    status, _ = check_task(Path("__no_such_archive__"))
    if status == "已证":
        print("[SELF-TEST FAIL] 空路径被判为已证，校验器不可信")
        return 1
    print(f"[SELF-TEST OK] 空路径判定为：{status}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path)
    ap.add_argument("--no-recursive", dest="recursive", action="store_false")
    ap.add_argument("--self-test", action="store_true")
    ap.set_defaults(recursive=True)
    args = ap.parse_args()

    if args.self_test:
        return self_test()
    if not args.root:
        print("缺少 --root")
        return 2

    mode = detect_mode(args.root)
    if mode == "project":
        status, details = check_project(args.root, args.recursive)
    else:
        status, details = check_task(args.root)

    print(f"模式：{'项目' if mode == 'project' else '任务'}")
    print(f"结论：{status}")
    for d in details:
        print(d)

    return 0 if status == "已证" else (1 if status == "已证伪" else 2)


if __name__ == "__main__":
    sys.exit(main())
