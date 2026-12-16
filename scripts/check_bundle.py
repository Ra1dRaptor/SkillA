#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公开分发组合检查：同一轮发布物一起脱敏、核对摘要与 Git 提交一致性。

检查对象：
  - 技能源树（可选基本文件/脱敏检查）
  - 安装 ZIP（解包到临时目录后执行 check_public 与清单校验）
  - 试用 ZIP（外层每个文本、内嵌安装 ZIP 的字节摘要、外层文件边界）
  - 拟发布公开说明 Markdown（不得含本机用户路径/会话 ID/凭据，必须列出两个 ZIP 的 SHA-256）
  - 可选 Git 仓库（工作区干净、tracked 文件与安装 ZIP 成员逐字节一致）

用法：
    python scripts/check_bundle.py --root <技能源> --install-zip <安装.zip> \
        --trial-zip <试用.zip> --notes <公开说明.md> [--git-repo <仓库目录>] [--version 4.0.0] [--json]
    python scripts/check_bundle.py --self-test
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import check_public  # noqa: E402

OUTER_REQUIRED = ("README.md", "QUICKSTART.md", "USAGE.md", "DISTRIBUTION.md", "CHANGELOG.md",
                  "CONTRIBUTING.md", "SECURITY.md", "SOURCES.md", "LICENSE",
                  "templates/WORKBUDDY.txt", "examples/wb-pilot/试验卡.json")
TEXT_EXT = {".md", ".txt", ".json", ".yml", ".yaml", ".csv", ".tsv", ".sh", ".py", ".js", ".css", ".html"}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_file(path: Path) -> str:
    return _sha(path.read_bytes())


def _members(zf: zipfile.ZipFile):
    names = zf.namelist()
    if len(names) != len(set(names)):
        raise ValueError("ZIP 含重复成员")
    for name in names:
        if not name or name.startswith(("/", "\\")) or "\\" in name:
            raise ValueError("ZIP 成员路径不规范：" + name)
        parts = PurePosixPath(name).parts
        if any(part in ("", ".", "..") or ":" in part for part in parts):
            raise ValueError("ZIP 成员越界或含盘符：" + name)
    return names


def _extract_to(zf: zipfile.ZipFile, dest: Path):
    dest = dest.resolve()
    for name in _members(zf):
        if name.endswith("/"):
            continue
        target = (dest / name).resolve()
        if not target.is_relative_to(dest):
            raise ValueError("ZIP 成员解包越界：" + name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(zf.read(name))


def _single_root(folder: Path, marker: str = "SKILL.md") -> Path:
    children = [p for p in folder.iterdir() if p.is_dir()]
    files = [p for p in folder.iterdir() if p.is_file()]
    if files or len(children) != 1:
        raise ValueError("安装 ZIP 解包后应为单一顶层目录，实际顶层文件数=%d 目录数=%d" % (len(files), len(children)))
    return children[0]


def _scan_outer_members(zf: zipfile.ZipFile):
    problems = []
    for name in _members(zf):
        if name.endswith("/"):
            continue
        parts = set(PurePosixPath(name).parts)
        if parts & check_public.FORBIDDEN_PARTS or PurePosixPath(name).name == "PROFILE-LOCAL.md":
            problems.append("trial-private:" + name)
            continue
        if PurePosixPath(name).suffix.lower() not in TEXT_EXT:
            continue
        try:
            text = zf.read(name).decode("utf-8")
        except UnicodeDecodeError:
            problems.append("trial-nonutf8:" + name)
            continue
        for leak in check_public.text_leaks(text, uuid=True):
            problems.append("trial-%s:%s" % (leak, name))
    return sorted(set(problems))


def check_bundle(root: Path, install_zip: Path, trial_zip: Path, notes: Path,
                 git_repo: Path | None = None, version: str | None = None):
    checks = []

    def add(name, ok, detail):
        checks.append({"name": name, "pass": bool(ok), "detail": detail})

    install_zip, trial_zip, notes = Path(install_zip), Path(trial_zip), Path(notes)
    root = Path(root).resolve() if root else None
    if root is not None:
        tree = check_public.evaluate(root)
        bad = [c["name"] + "(" + c["detail"] + ")" for c in tree if not c["pass"]]
        add("source-tree", not bad, "check_public PASS" if not bad else "；".join(bad[:4]))

    install_sha = _sha_file(install_zip) if install_zip.is_file() else None
    trial_sha = _sha_file(trial_zip) if trial_zip.is_file() else None
    add("artifact-presence", bool(install_sha and trial_sha and notes.is_file()),
        "安装ZIP=%s 试用ZIP=%s 说明=%s" % (install_sha, trial_sha, notes.exists()))

    install_members = {}
    install_prefix = ""
    if install_zip.is_file():
        try:
            with zipfile.ZipFile(install_zip) as zf:
                names = _members(zf)
                if zf.testzip():
                    raise ValueError("安装 ZIP CRC 校验失败")
                with tempfile.TemporaryDirectory(prefix="erp-bundle-") as td:
                    _extract_to(zf, Path(td))
                    skill_root = _single_root(Path(td))
                    install_prefix = skill_root.name
                    evaluated = check_public.evaluate(skill_root)
                    bad = [c["name"] + "(" + c["detail"] + ")" for c in evaluated if not c["pass"]]
                    if not (skill_root / "MANIFEST.json").is_file():
                        bad.append("缺少 MANIFEST.json")
                    if version and (skill_root / "VERSION").read_text("utf-8").splitlines()[0].strip() != version:
                        bad.append("VERSION 与指定版本不一致")
                    if not (skill_root / "RULES.lock.json").is_file():
                        bad.append("缺少 RULES.lock.json")
                    add("install-zip", not bad, "成员 %d，解包检查 PASS" % len(names) if not bad else "；".join(bad[:5]))
                    for name in names:
                        if not name.endswith("/"):
                            install_members[name[len(install_prefix) + 1:]] = _sha(zf.read(name))
        except Exception as exc:  # noqa: BLE001
            add("install-zip", False, "%s: %s" % (type(exc).__name__, exc))
    else:
        add("install-zip", False, "安装 ZIP 不存在")
        add("trial-zip", False, "因安装 ZIP 缺失跳过")
        add("notes", False, "因安装 ZIP 缺失跳过")
        if git_repo is not None:
            add("git-repo", False, "因安装 ZIP 缺失跳过")
        return checks

    if trial_zip.is_file():
        try:
            with zipfile.ZipFile(trial_zip) as zf:
                names = _members(zf)
                if zf.testzip():
                    raise ValueError("试用 ZIP CRC 校验失败")
                outer = set(names)
                missing = [name for name in OUTER_REQUIRED if name not in outer]
                missing += [name for name in ("engineering-research-protocol_v%s.zip" % version,) if version and name not in outer]
                problems = _scan_outer_members(zf)
                if missing:
                    problems.append("缺外层文件：" + "、".join(missing))
                inner_names = [n for n in names if n.lower().endswith(".zip")]
                if len(inner_names) != 1:
                    problems.append("应恰有一个内嵌安装 ZIP，实际 %d" % len(inner_names))
                else:
                    inner_bytes = zf.read(inner_names[0])
                    if _sha(inner_bytes) != install_sha:
                        problems.append("内嵌安装 ZIP 摘要与交付安装 ZIP 不同")
                    with tempfile.TemporaryDirectory(prefix="erp-inner-") as td:
                        inner_path = Path(td) / inner_names[0]
                        inner_path.write_bytes(inner_bytes)
                        with zipfile.ZipFile(inner_path) as inner:
                            _members(inner)
                            _extract_to(inner, Path(td) / "x")
                        inner_root = _single_root(Path(td) / "x")
                        inner_eval = check_public.evaluate(inner_root)
                        if not all(c["pass"] for c in inner_eval):
                            problems.append("内嵌安装 ZIP 的 check_public 未通过")
                add("trial-zip", not problems, "成员 %d，外层与内嵌检查 PASS" % len(names) if not problems else "；".join(problems[:6]))
        except Exception as exc:  # noqa: BLE001
            add("trial-zip", False, "%s: %s" % (type(exc).__name__, exc))
    else:
        add("trial-zip", False, "试用 ZIP 不存在")

    if notes.is_file():
        try:
            raw = notes.read_bytes()
            text = raw.decode("utf-8")
            problems = ["notes-" + leak for leak in check_public.text_leaks(text, uuid=True)]
            if b"\r\n" in raw:
                problems.append("notes-CRLF")
            low = text.casefold()
            for label, sha in (("install-sha256", install_sha), ("trial-sha256", trial_sha)):
                if sha and sha.casefold() not in low:
                    problems.append("notes 未列出 " + label)
            if version and ("v" + version) not in low:
                problems.append("notes 未写版本号 " + version)
            for word in ("安装", "支持", "限制", "反馈"):
                if word not in text:
                    problems.append("notes 缺章节关键词 " + word)
            add("notes", not problems, "公开说明 %d 字节，两项摘要与边界齐全" % len(raw) if not problems else "；".join(problems[:6]))
        except Exception as exc:  # noqa: BLE001
            add("notes", False, "%s: %s" % (type(exc).__name__, exc))
    else:
        add("notes", False, "公开说明不存在")

    if git_repo is not None:
        try:
            repo = Path(git_repo).resolve()
            if not (repo / ".git").exists():
                raise ValueError("目录不是 Git 仓库")
            status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True,
                                    text=True, encoding="utf-8", timeout=30)
            if status.returncode or status.stdout.strip():
                raise ValueError("Git 工作区不干净：" + status.stdout.strip()[:160])
            head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                                  text=True, encoding="utf-8", timeout=30)
            tracked = subprocess.run(["git", "-C", str(repo), "ls-files", "-z"], capture_output=True, timeout=30)
            paths = [p for p in tracked.stdout.decode("utf-8").split("\0") if p]
            problems = []
            if set(paths) != set(install_members):
                missing = sorted(set(install_members) - set(paths))
                extra = sorted(set(paths) - set(install_members))
                problems.append("Git tracked 与安装 ZIP 成员不一致：仅ZIP=%s 仅Git=%s" % (missing[:4], extra[:4]))
            else:
                for rel in paths:
                    if _sha((repo / rel).read_bytes()) != install_members[rel]:
                        problems.append("字节不同：" + rel)
                        if len(problems) >= 4:
                            break
            tag = subprocess.run(["git", "-C", str(repo), "tag", "--list", "v" + (version or "")], capture_output=True,
                                 text=True, encoding="utf-8", timeout=30)
            if version and not tag.stdout.strip():
                problems.append("缺 tag v" + version)
            add("git-repo", not problems, "HEAD %s，tracked %d，与安装 ZIP 逐字节一致" % (head.stdout.strip()[:12], len(paths))
                if not problems else "；".join(problems[:6]))
        except Exception as exc:  # noqa: BLE001
            add("git-repo", False, "%s: %s" % (type(exc).__name__, exc))
    return checks


def _fixture(root: Path):
    files = {
        "VERSION": "9.9.9\n", "SKILL.md": "# test\n", "LICENSE": "MIT\n", "README.md": "# readme\n",
        "QUICKSTART.md": "# start\n", "CONTRIBUTING.md": "# contrib\n", "SECURITY.md": "# security\n",
        "CHANGELOG.md": "# changes\n", "USAGE.md": "# usage\n", "DISTRIBUTION.md": "# dist\n",
        "SOURCES.md": "# sources\n", "templates/WORKBUDDY.txt": "works in all tasks\n",
        "examples/wb-pilot/试验卡.json": "[]\n",
        ".gitignore": "personal/\n.protocol-state/\n__pycache__/\n",
        ".github/workflows/ci.yml": "name: check\non: [push]\n",
    }
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _write_zip(path: Path, mapping):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in sorted(mapping.items()):
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o100644 << 16
            zf.writestr(info, data)


def _fixture_bundle(base: Path):
    src = base / "src"
    _fixture(src)
    install_map = {"engineering-research-protocol/" + p.relative_to(src).as_posix(): p.read_bytes()
                   for p in src.rglob("*") if p.is_file()}
    install_map["engineering-research-protocol/RULES.lock.json"] = b'{"version": "9.9.9", "files": {}}\n'
    manifest_files = [{"path": n.split("/", 1)[1], "bytes": len(d), "sha256": _sha(d)}
                      for n, d in sorted(install_map.items())]
    manifest = json.dumps({"schema": 2, "files": manifest_files}, ensure_ascii=False, indent=2) + "\n"
    install_map["engineering-research-protocol/MANIFEST.json"] = manifest.encode("utf-8")
    install_zip = base / "install.zip"
    _write_zip(install_zip, install_map)
    trial_map = {}
    for rel in OUTER_REQUIRED:
        trial_map[rel] = (src / rel).read_bytes()
    trial_map["engineering-research-protocol_v9.9.9.zip"] = install_zip.read_bytes()
    trial_zip = base / "trial.zip"
    _write_zip(trial_zip, trial_map)
    notes = base / "notes.md"
    notes.write_text(
        "# v9.9.9 测试说明\n\n安装：运行 python scripts/install.py --targets workbuddy。\n"
        "支持：临时夹具。已知限制：仅用于自测。反馈：通过测试渠道。\n\n"
        "安装包 SHA-256：%s\n试用包 SHA-256：%s\n" % (_sha_file(install_zip), _sha_file(trial_zip)),
        encoding="utf-8", newline="\n")
    return src, install_zip, trial_zip, notes


def self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="erp-bundle-test-") as td:
        base = Path(td).resolve()
        src, install_zip, trial_zip, notes = _fixture_bundle(base)
        checks = check_bundle(src, install_zip, trial_zip, notes, version="9.9.9")
        if not all(c["pass"] for c in checks):
            print("[FAIL] 合格分发组合被误报：" + "；".join("%s=%s" % (c["name"], c["detail"]) for c in checks if not c["pass"]))
            return 1
        # 负例 1：公开说明带本机用户路径
        bad_notes = base / "bad_notes.md"
        bad_notes.write_text(notes.read_text("utf-8") + "\n见 C:\\Users\\alice\\Desktop\\x\n", encoding="utf-8")
        if all(c["pass"] for c in check_bundle(src, install_zip, trial_zip, bad_notes, version="9.9.9")):
            print("[FAIL] 公开说明绝对路径未被检出")
            return 1
        # 负例 2：公开说明含会话 UUID
        session_notes = base / "session_notes.md"
        session_notes.write_text(notes.read_text("utf-8") + "\n会话 12345678-1234-1234-1234-1234567890ab\n",
                                 encoding="utf-8")
        if all(c["pass"] for c in check_bundle(src, install_zip, trial_zip, session_notes, version="9.9.9")):
            print("[FAIL] 公开说明会话 UUID 未被检出")
            return 1
        # 负例 3：试用 ZIP 外层多出私有目录
        with zipfile.ZipFile(trial_zip) as zf:
            tm = {n: zf.read(n) for n in zf.namelist()}
        tm_bad = dict(tm)
        tm_bad["personal/PROFILE-LOCAL.md"] = b"private"
        bad_trial = base / "bad_trial.zip"
        _write_zip(bad_trial, tm_bad)
        if all(c["pass"] for c in check_bundle(src, install_zip, bad_trial, notes, version="9.9.9")):
            print("[FAIL] 试用 ZIP 夹带私有目录未被检出")
            return 1
        # 负例 4：公开说明未列试用包摘要
        missing_sha = base / "missing_sha.md"
        missing_sha.write_text(notes.read_text("utf-8").replace(_sha_file(trial_zip), "0" * 64), encoding="utf-8")
        if all(c["pass"] for c in check_bundle(src, install_zip, trial_zip, missing_sha, version="9.9.9")):
            print("[FAIL] 公开说明错误摘要未被检出")
            return 1
        # 负例 5：内嵌安装 ZIP 与交付安装 ZIP 不同
        tm_bad2 = dict(tm)
        tm_bad2["engineering-research-protocol_v9.9.9.zip"] = install_zip.read_bytes() + b"x"
        bad_inner = base / "bad_inner.zip"
        _write_zip(bad_inner, tm_bad2)
        if all(c["pass"] for c in check_bundle(src, install_zip, bad_inner, notes, version="9.9.9")):
            print("[FAIL] 内嵌 ZIP 摘要不同未被检出")
            return 1
    print("[PASS] 公开分发组合检查通过：源树/安装ZIP/试用ZIP内外层/公开说明一致；路径、会话ID、私有文件与摘要负例均被拒")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=None)
    ap.add_argument("--install-zip", type=Path, default=None)
    ap.add_argument("--trial-zip", type=Path, default=None)
    ap.add_argument("--notes", type=Path, default=None)
    ap.add_argument("--git-repo", type=Path, default=None)
    ap.add_argument("--version", default=None)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    if not (args.install_zip and args.trial_zip and args.notes):
        ap.error("需要 --install-zip、--trial-zip、--notes（可选 --root/--git-repo/--version）")
    checks = check_bundle(args.root, args.install_zip, args.trial_zip, args.notes,
                          args.git_repo, args.version)
    ok = all(c["pass"] for c in checks)
    if args.json:
        print(json.dumps({"status": "PASS" if ok else "FAIL", "checks": checks}, ensure_ascii=False, indent=2))
    else:
        for c in checks:
            print(("PASS" if c["pass"] else "FAIL"), c["name"], "—", c["detail"])
        print("RESULT=" + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
