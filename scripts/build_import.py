#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成可直接导入的制品。

产出两种形态：
    --form skill     zip 根下即技能目录 <技能名>/SKILL.md ...（用于「添加技能 → 上传」）
    --form bundle    外层带 README / 指令 / 人设样例（用于发给他人）

用法：
    python build_import.py --out ./交付物                 # 默认 skill 形态
    python build_import.py --out ./交付物 --form bundle
    python build_import.py --self-test

排除项：personal/（本机画像）、__pycache__、.git、*.bak-*、.stage-*、.old-*、*.tmp-*

VERSION 会被裁剪为「当前版本 + 组件 + 维护」，去掉完整变更历史
（变更记录里含开发环境细节，不适合随包分发）。

诚实声明：制品按技能目录结构组织，形态正确性可静态校验；
「宿主是否接受该形态」需要宿主界面实测，本脚本不声称已验证。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import time
import zipfile
from pathlib import Path

NAME = "engineering-research-protocol"
# 自测沙箱目录绝不可进发行件：它们是 --self-test 的临时产物，
# 里面含伪造的 personal/ 与证据文件，混进去会让「公开发行件含私有文件」变成假警报，
# 更糟的是可能真的把测试数据发出去。
EXCLUDE_DIRS = {"personal", "private", "__pycache__", ".git", ".protocol-state", ".erp-handoffs", "skill-backups", "证据",
                ".portable_sandbox", ".ruleselftest_sandbox", "验收",
                # 安装时备份「本地改过的受管文件」用，属本机数据，不得进发行件
                ".local-changes"}
EXCLUDE_PREFIX = (".stage-", ".old-", ".bak-", "AGENTS.md.bak", "AGENTS.md.tmp")
EXCLUDE_SUFFIX = (".pyc", ".DS_Store", "Thumbs.db")
# 安装产物：记录目标端被保留/备份了哪些本机文件，含本机路径，不得进发行件
EXCLUDE_NAMES = {"PRESERVED.json"}
REQUIRED = ("SKILL.md", "VERSION", "templates/AGENTS.block.md")



# ---- 环境门槛：本仓库脚本使用 Path.write_text(newline=...)，需 Python 3.10+ ----
if sys.version_info < (3, 10):
    sys.stderr.write(
        "需要 Python 3.10 或更高版本（当前 %d.%d）。"
        "旧版本不支持 write_text(newline=)，会静默写坏换行。\n"
        % (sys.version_info[0], sys.version_info[1]))
    raise SystemExit(3)

def skill_root() -> Path:
    return Path(__file__).resolve().parent.parent


def version(root: Path) -> str:
    return (root / "VERSION").read_text(encoding="utf-8").splitlines()[0].strip()


def keep(p: Path, base: Path) -> bool:
    rel = p.relative_to(base)
    if any(part.casefold() in EXCLUDE_DIRS for part in rel.parts):
        return False
    if any(rel.name.startswith(pre) for pre in EXCLUDE_PREFIX):
        return False
    if rel.name in EXCLUDE_NAMES or rel.name.casefold() in {".env",".credentials.yaml","id_ed25519","id_rsa"} or rel.suffix.casefold() in {".pem",".pfx",".key"}:
        return False
    if any(rel.name == suf or rel.name.endswith(suf) for suf in EXCLUDE_SUFFIX):
        return False
    return True


def trimmed_version(root, form):
    return version(root)+"\n"


def build(root: Path, out_dir: Path, form: str) -> Path:
    from protocol_lib import state
    import rule_lock
    if any(not (root/p).is_file() for p in REQUIRED):
        raise SystemExit("[FAIL] 源缺少必需文件")
    out_dir.mkdir(parents=True,exist_ok=True)
    ver=version(root)
    output=out_dir/f"{NAME}_v{ver}.zip"
    with tempfile.TemporaryDirectory(dir=out_dir) as tmp:
        stage=Path(tmp)/NAME
        stage.mkdir()
        for rel in rule_lock.iter_files(root):
            if not keep(root/rel,root):
                continue
            source=root/rel
            if source.is_symlink() or not source.resolve().is_relative_to(root.resolve()):
                raise ValueError("发行成员属于链接或在技能目录之外 "+rel.as_posix())
            (stage/rel).parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(source,stage/rel)
        (stage/"VERSION").write_text(trimmed_version(root,form),encoding="utf-8",newline="\n")
        if not list((stage/"scripts").glob("*.py")) or not list((stage/"references").glob("*.md")):
            raise SystemExit("缺规则细则或运行程序")
        cur=rule_lock.compute(stage)
        lock={"schema":2,"version":ver,**cur,"approved_by":None,"self_sealed":True,"reason":"可安装测试候选"}
        state.atomic_file(stage/rule_lock.LOCK_NAME,state.canonical(lock)+b"\n")
        files=[{"path":p.relative_to(stage).as_posix(),"bytes":p.stat().st_size,"sha256":state.file_sha(p)}
               for p in sorted(stage.rglob("*")) if p.is_file()]
        state.atomic_file(stage/"MANIFEST.json",state.canonical({"schema":2,"version":ver,"files":files})+b"\n")
        zip_tmp=Path(tmp)/"release.zip"
        expected={}
        with zipfile.ZipFile(zip_tmp,"w") as z:
            for p in sorted(stage.rglob("*")):
                if not p.is_file():
                    continue
                name=p.relative_to(stage.parent).as_posix()
                data=p.read_bytes()
                info=zipfile.ZipInfo(name,(1980,1,1,0,0,0))
                info.create_system=3
                info.external_attr=(0o100755 if p.suffix==".sh" else 0o100644)<<16
                z.writestr(info,data,compress_type=zipfile.ZIP_DEFLATED,compresslevel=9)
                expected[name]=state.sha(data)
        with zipfile.ZipFile(zip_tmp) as z:
            if len(z.namelist())!=len(expected) or set(z.namelist())!=set(expected) or z.testzip():
                raise SystemExit("ZIP 成员或 CRC 不符")
            if any(state.sha(z.read(n))!=h for n,h in expected.items()):
                raise SystemExit("ZIP 成员摘要不符")
        if output.exists() and state.file_sha(output)!=state.file_sha(zip_tmp):
            raise SystemExit("目标已有不同内容的版本包，请改用新的目标目录")
        if not output.exists():
            zip_tmp.replace(output)
    print(f"候选安装包 {output.name}\nSHA256 {state.file_sha(output)}\n成员 {len(expected)}，规则基线 {cur['aggregate']}")
    return output


def self_test() -> int:
    with tempfile.TemporaryDirectory() as td:
        t = Path(td)
        src = t / "src"
        (src / "references").mkdir(parents=True)
        (src / "scripts").mkdir(parents=True)
        (src / "templates").mkdir(parents=True)
        (src / "SKILL.md").write_text("x", encoding="utf-8")
        (src / "VERSION").write_text("9.9.9\n\n## 变更记录\n\n内部细节\n", encoding="utf-8")
        (src / "references" / "a.md").write_text("a", encoding="utf-8")
        (src / "scripts" / "b.py").write_text("# b", encoding="utf-8")
        (src / "templates" / "AGENTS.block.md").write_text("blk", encoding="utf-8")
        # 应被排除
        (src / "personal").mkdir()
        (src / "personal" / "PROFILE-LOCAL.md").write_text("secret", encoding="utf-8")

        out = build(src, t / "out", "skill")
        with zipfile.ZipFile(out) as z:
            names = z.namelist()
            ver = z.read(f"{NAME}/VERSION").decode("utf-8")
            leaked = [n for n in names if "personal" in n]

        fails = []
        if leaked:
            fails.append(f"personal 泄漏：{leaked}")
        if f"{NAME}/SKILL.md" not in names:
            fails.append("根下缺 SKILL.md")
        if "内部细节" in ver:
            fails.append("VERSION 未裁剪")
        if ver.splitlines()[0] != "9.9.9":
            fails.append("VERSION 首行版本号丢失")

        # 负极：缺件必须报错
        (src / "templates" / "AGENTS.block.md").unlink()
        try:
            build(src, t / "out2", "skill")
            fails.append("缺件未报错")
        except SystemExit:
            pass

    if fails:
        print("[SELF-TEST FAIL] " + "；".join(fails))
        return 1
    print("[SELF-TEST OK] personal 被排除、VERSION 已裁剪、缺件被拒")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="./交付物")
    ap.add_argument("--form", choices=("skill", "bundle"), default="skill")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()

    root = skill_root()
    out_dir = Path(a.out).expanduser().resolve()

    if a.form == "bundle":
        install_zip=build(root,out_dir,"skill")
        output=out_dir/(NAME+"_trial_v"+version(root)+".zip")
        members={install_zip.name:install_zip.read_bytes()}
        for name in ("README.md","QUICKSTART.md","USAGE.md","DISTRIBUTION.md","CHANGELOG.md",
                     "CONTRIBUTING.md","SECURITY.md","SOURCES.md","LICENSE","templates/WORKBUDDY.txt",
                     "examples/wb-pilot/试验卡.json"):
            members[name]=(root/name).read_bytes()
        with tempfile.TemporaryDirectory(dir=out_dir) as td:
            temp=Path(td)/"trial.zip"
            with zipfile.ZipFile(temp,"w") as z:
                for name,data in sorted(members.items()):
                    info=zipfile.ZipInfo(name,(1980,1,1,0,0,0))
                    info.create_system=3
                    info.external_attr=0o100644<<16
                    z.writestr(info,data,compress_type=zipfile.ZIP_DEFLATED)
            with zipfile.ZipFile(temp) as z:
                if z.testzip() or any(z.read(name)!=data for name,data in members.items()):
                    raise SystemExit("外层试用包重读失败")
            if output.exists() and output.read_bytes()!=temp.read_bytes():
                raise SystemExit("同名试用包内容不同，请选新目录")
            if not output.exists():
                temp.replace(output)
        print("可分享的通用试用包",output.name)
        return 0

    build(root, out_dir, "skill")
    return 0


if __name__ == "__main__":
    sys.exit(main())
