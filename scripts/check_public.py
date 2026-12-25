#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公开发行脱敏与 GitHub 就绪检查（Rule-43 机器检查）。

对解包后的发行树或待推送的 GitHub 仓库目录做只读检查：
  - 必备公开文件齐全（版本、许可证、README、入门、贡献、安全、变更、CI、.gitignore）
  - 不得含 personal/ 私人画像、本机状态、缓存、备份、秘密文件
  - 文本不得泄露绝对用户目录或常见令牌/私钥
  - 有 MANIFEST.json 时复用清单一致性检查

用法：
    python scripts/check_public.py --root <发行树>
    python scripts/check_public.py --root <发行树> --json
    python scripts/check_public.py --self-test
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
REQUIRED = (
    "VERSION", "SKILL.md", "LICENSE", "README.md", "QUICKSTART.md",
    "CONTRIBUTING.md", "SECURITY.md", "CHANGELOG.md", ".gitignore",
    ".github/workflows/ci.yml",
)
FORBIDDEN_PARTS = {"personal", ".protocol-state", "__pycache__", ".local-changes",
                   ".erp-handoffs", "skill-backups", "private", ".portable_sandbox"}
FORBIDDEN_NAMES = {"PRESERVED.json", ".env", "credentials.json", "id_rsa", "id_ed25519"}
FORBIDDEN_SUFFIXES = (".pyc", ".pem", ".key", ".pfx")
FORBIDDEN_PREFIXES = (".stage-", ".old-", ".bak-", "AGENTS.md.bak", "AGENTS.md.tmp")
TEXT_SUFFIXES = {".md", ".py", ".js", ".mjs", ".cjs", ".json", ".txt", ".css", ".html", ".htm",
                 ".yml", ".yaml", ".sh", ".toml", ".tsv", ".csv", ".cfg", ".ini", ".xml", ".svg",
                 ".gitignore"}
ABS_USER = re.compile(r"(?:[A-Za-z]:(?:\\Users\\|/Users/)(?!<|…|\*|~)[A-Za-z0-9._-]+[/\\]|/(?:Users|home)/(?!<|…|\*|~)[A-Za-z0-9._-]+/)")
INTERNAL_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
# Explicit synthetic placeholder UUIDs used by deterministic fixtures. No real session id
# may appear in this set; every other UUID literal in text files is treated as private.
SYNTHETIC_FIXTURE_UUIDS = frozenset({
    "12345678-1234-1234-1234-1234567890ab",
    "99999999-9999-9999-9999-1234567890ab",
    "abcdef00-abcd-abcd-abcd-1234567890ab",
    "00000000-0000-4000-8000-000000000001",
    "00000000-0000-4000-8000-000000000264",
})


def non_synthetic_uuids(text: str) -> list[str]:
    """Return sorted unique lowercase UUID literals not in SYNTHETIC_FIXTURE_UUIDS."""
    return sorted({m.group(0).lower() for m in INTERNAL_UUID.finditer(text)
                   if m.group(0).lower() not in SYNTHETIC_FIXTURE_UUIDS})
SECRET_PATTERNS = (
    ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("sk-token", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    ("github-token", re.compile(r"ghp_[A-Za-z0-9]{20,}")),
    ("aws-key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("bearer", re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{20,}")),
)


def text_leaks(text: str, *, uuid: bool = False):
    """Return sorted leak categories found in one text payload."""
    found = []
    if ABS_USER.search(text):
        found.append("absolute-user-path")
    for label, pattern in SECRET_PATTERNS:
        if pattern.search(text):
            found.append(label)
    if uuid and INTERNAL_UUID.search(text):
        found.append("internal-session-id")
    return sorted(set(found))


def _iter_files(root: Path):
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if ".git" in rel.parts:
            continue
        if path.is_file():
            yield rel.as_posix(), path



# ---- WorkBuddy Skill Market required frontmatter (per open.workbuddy.cn/docs/skill) ----
MARKET_REQUIRED = ("name", "display_name", "display_name_en", "description",
                   "description_zh", "description_en", "version", "author")


def parse_frontmatter(text: str):
    """Minimal YAML-like frontmatter parser: returns dict or raises ValueError on invalid."""
    if not text.startswith("---"):
        raise ValueError("SKILL.md 缺 frontmatter")
    end = text.find("\n---", 3)
    if end < 0:
        raise ValueError("frontmatter 未闭合")
    body = text[3:end]
    data = {}
    for line in body.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            raise ValueError("frontmatter 行无效：" + line[:40])
        k, v = line.split(":", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k == "metadata":
            continue  # nested block handled separately
        if not k:
            raise ValueError("frontmatter 缺键名")
        data[k] = v
    return data


def check_market_metadata(root: Path):
    """Return list of (ok, detail) about WorkBuddy Skill Market metadata in SKILL.md."""
    sk = root / "SKILL.md"
    if not sk.is_file():
        return [(False, "缺 SKILL.md")]
    try:
        fm = parse_frontmatter(sk.read_text("utf-8"))
    except Exception as exc:  # noqa: BLE001
        return [(False, f"frontmatter 非法：{exc}")]
    missing = [k for k in MARKET_REQUIRED if not str(fm.get(k, "")).strip()]
    if missing:
        return [(False, "缺市场必填字段：" + "、".join(missing))]
    # name must be consistent with description / SKILL name
    return [(True, "WorkBuddy Skill Market 必填字段齐全：" + "、".join(MARKET_REQUIRED))]

def evaluate(root: Path):
    checks = []

    def add(name, ok, detail):
        checks.append({"name": name, "pass": bool(ok), "detail": detail})

    root = root.resolve()
    if not root.is_dir():
        add("root", False, "目标目录不存在")
        return checks

    missing = [name for name in REQUIRED if not (root / name).is_file()]
    add("required-files", not missing, "齐全" if not missing else "缺少 " + "、".join(missing))

    gitignore = root / ".gitignore"
    if gitignore.is_file():
        text = gitignore.read_text(encoding="utf-8", errors="replace")
        lacks = [item for item in ("personal", ".protocol-state") if item not in text]
        add("gitignore-private", not lacks, "已排除私人画像与运行状态" if not lacks else "未排除 " + "、".join(lacks))
    else:
        add("gitignore-private", False, "无 .gitignore")

    forbidden = []
    secrets = []
    paths = []
    internal_ids = []
    for rel, path in _iter_files(root):
        parts = set(rel.split("/"))
        name = path.name
        if parts & FORBIDDEN_PARTS or name in FORBIDDEN_NAMES or name.endswith(FORBIDDEN_SUFFIXES) \
                or name.startswith(FORBIDDEN_PREFIXES) or rel.startswith("个人/") or name == "PROFILE-LOCAL.md":
            forbidden.append(rel)
            continue
        suffix = path.suffix.lower()
        if suffix not in TEXT_SUFFIXES and name not in ("MANIFEST.json", ".gitignore") and suffix != "":
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if ABS_USER.search(text):
            paths.append(rel)
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(text):
                secrets.append(f"{rel}({label})")
        if non_synthetic_uuids(text):
            internal_ids.append(rel)
    add("no-private-state", not forbidden, "无私人画像/状态/备份" if not forbidden else "发现 " + "、".join(forbidden[:8]))
    add("no-absolute-user-paths", not paths, "无本机用户绝对路径" if not paths else "发现 " + "、".join(paths[:8]))
    add("no-secrets", not secrets, "无凭据模式" if not secrets else "发现 " + "、".join(secrets[:8]))
    add("no-internal-session-ids", not internal_ids,
        "无会话 UUID/内部标识" if not internal_ids else
        "发现非白名单 UUID 文件（共 %d 个）：%s" % (len(internal_ids), "、".join(internal_ids[:20])))

    manifest = root / "MANIFEST.json"
    if manifest.is_file():
        try:
            if str(SCRIPTS) not in sys.path:
                sys.path.insert(0, str(SCRIPTS))
            import prepack_check
            result = prepack_check.check_manifest(root)
            failed = [msg for level, msg in result if level == "FAIL"]
            add("manifest", not failed, "清单哈希一致" if not failed else "；".join(failed[:3]))
        except Exception as exc:  # noqa: BLE001
            add("manifest", False, f"清单校验异常：{type(exc).__name__}: {exc}")
    else:
        add("manifest", True, "无 MANIFEST.json（源码/仓库树可接受；发行 ZIP 须有）")

    try:
        from skill_market import verify as verify_skill_headers
        g_checks, m_checks = verify_skill_headers(root)
        for name, ok, detail in g_checks + m_checks:
            add(name, ok, detail)
    except Exception as exc:  # noqa: BLE001
        add("skill-frontmatter", False, f"通用 Agent Skills 头部检查异常：{type(exc).__name__}: {exc}")
        add("market-metadata", False, f"市场元数据检查异常：{type(exc).__name__}: {exc}")
    return checks


def _mini_tree(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    files = {
        "VERSION": "9.9.9\n",
        "SKILL.md": "---\nname: test-skill\ndescription: 测试技能 v9.9.9\nlicense: MIT\nmetadata:\n  display_name: 测试技能\n  display_name_en: Test Skill\n  description_zh: 测试技能中文\n  description_en: Test Skill English\n  version: \"9.9.9\"\n  author: Test Author\n---\n# test\n",
        "templates/skill-market/SKILL.md": "---\nname: test-skill\ndisplay_name: 测试技能\ndisplay_name_en: Test Skill\ndescription: 测试技能 v9.9.9\ndescription_zh: 测试技能中文\ndescription_en: Test Skill English\nversion: \"9.9.9\"\nauthor: Test Author\n---\n# test\n",
        "LICENSE": "MIT\n",
        "README.md": "readme\n", "QUICKSTART.md": "start\n", "CONTRIBUTING.md": "contrib\n",
        "SECURITY.md": "security\n", "CHANGELOG.md": "changes\n",
        ".gitignore": "personal/\n.protocol-state/\n__pycache__/\n",
        ".github/workflows/ci.yml": "name: check\non: [push]\n",
    }
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def self_test() -> int:
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        good = base / "good"
        _mini_tree(good)
        failures = [c["name"] for c in evaluate(good) if not c["pass"]]
        if failures:
            print("[FAIL] 合格发行树被误报：" + "、".join(failures))
            return 1
        cases = []
        noauthor = base / "noauthor"
        _mini_tree(noauthor)
        _sk = noauthor / "templates" / "skill-market" / "SKILL.md"
        _sk.write_text(_sk.read_text("utf-8").replace("author: Test Author\n", ""), encoding="utf-8")
        if any(c["name"] == "market-metadata" and c["pass"] for c in evaluate(noauthor)):
            print("[FAIL] missing author not caught by market-metadata")
            return 1
        # 负例：通用 SKILL.md 顶层出现参考验证器不允许的扩展字段
        extrafield = base / "extrafield"
        _mini_tree(extrafield)
        _gen = extrafield / "SKILL.md"
        _gen.write_text(_gen.read_text("utf-8").replace("license: MIT\n", "license: MIT\nauthor: FlatAuthor\n"), encoding="utf-8")
        if any(c["name"] == "skill-frontmatter" and c["pass"] for c in evaluate(extrafield)):
            print("[FAIL] non-allowlisted top-level field not caught by skill-frontmatter")
            return 1
        # 负例：市场版正文被改动（非同一正文来源）
        tampered = base / "tampered_market"
        _mini_tree(tampered)
        _mk = tampered / "templates" / "skill-market" / "SKILL.md"
        _mk.write_text(_mk.read_text("utf-8") + "\n额外改动的正文\n", encoding="utf-8")
        if any(c["name"] == "market-metadata" and c["pass"] for c in evaluate(tampered)):
            print("[FAIL] tampered market body not caught")
            return 1
        private = base / "private"
        _mini_tree(private)
        (private / "personal").mkdir()
        (private / "personal/PROFILE-LOCAL.md").write_text("secret", encoding="utf-8")
        cases.append(("private-profile", private))
        path_leak = base / "path_leak"
        _mini_tree(path_leak)
        (path_leak / "notes.md").write_text("see C:\\Users\\alice\\docs\\a.md\n", encoding="utf-8")
        cases.append(("absolute-path", path_leak))
        secret = base / "secret"
        _mini_tree(secret)
        (secret / "config.py").write_text('KEY = "ghp_' + "a" * 24 + '"\n', encoding="utf-8")
        cases.append(("credential", secret))
        missing = base / "missing"
        _mini_tree(missing)
        (missing / "LICENSE").unlink()
        cases.append(("missing-license", missing))
        # 负例 UUID 在运行时拼接构造，源码内绝不保留非白名单完整 UUID 字面量或真实会话标识子串
        uuid_md = "-".join(("cafebabe", "1234", "4abc", "8def", "0123456789ab"))
        uuid_py = "-".join(("11111111", "2222", "4333", "8444", "555555555555"))
        uuid_json = "-".join(("aaaaaaaa", "bbbb", "4ccc", "8ddd", "eeeeeeeeeeee"))
        uuid_html = "-".join(("1234abcd", "5678", "49ab", "8cde", "f0123456789a"))
        uuid_txt = "-".join(("87654321", "4321", "4cba", "9abc", "defedcba9876"))
        session_leak = base / "session_leak"
        _mini_tree(session_leak)
        (session_leak / "NOTES.md").write_text("session " + uuid_md + "\n", encoding="utf-8")
        cases.append(("session-uuid", session_leak))
        py_leak = base / "py_leak"
        _mini_tree(py_leak)
        (py_leak / "scripts").mkdir(exist_ok=True)
        (py_leak / "scripts/test_injected_session.py").write_text(
            'SESSION = "' + uuid_py + '"\n', encoding="utf-8")
        cases.append(("session-uuid-py-test-script", py_leak))
        json_leak = base / "json_leak"
        _mini_tree(json_leak)
        (json_leak / "templates").mkdir(exist_ok=True)
        (json_leak / "templates/fixture.json").write_text(
            json.dumps({"session_id": uuid_json}), encoding="utf-8")
        cases.append(("session-uuid-json-template", json_leak))
        html_leak = base / "html_leak"
        _mini_tree(html_leak)
        (html_leak / "templates/workbench-preview.html").write_text(
            "<html><body>" + uuid_html + "</body></html>\n", encoding="utf-8")
        cases.append(("session-uuid-html-template", html_leak))
        txt_leak = base / "txt_leak"
        _mini_tree(txt_leak)
        (txt_leak / "templates/notes.txt").write_text("note " + uuid_txt + "\n", encoding="utf-8")
        cases.append(("session-uuid-txt-template", txt_leak))

        uuid_cases = {"session-uuid", "session-uuid-py-test-script", "session-uuid-json-template",
                      "session-uuid-html-template", "session-uuid-txt-template"}
        for label, tree in cases:
            result = evaluate(tree)
            if all(c["pass"] for c in result):
                print(f"[FAIL] 负例 {label} 未检出")
                return 1
            if label == "private-profile" and not any(
                    c["name"] == "no-private-state" and not c["pass"] for c in result):
                print("[FAIL] 私人画像未被 no-private-state 检出")
                return 1
            if label in uuid_cases:
                if not any(c["name"] == "no-internal-session-ids" and not c["pass"] for c in result):
                    print(f"[FAIL] 负例 {label} 未被 no-internal-session-ids 检出")
                    return 1
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = main(["--root", str(tree)])
                out = buf.getvalue()
                if rc == 0 or "RESULT=FAIL" not in out or "test_injected_session.py" not in out and label.endswith("py-test-script"):
                    print(f"[FAIL] 负例 {label} CLI 未返回非零退出码或未定位文件：rc={rc}")
                    return 1

        # 正例：白名单内的合成占位 UUID 写入测试 .py 与 .json 不误报
        synthetic_ok = base / "synthetic_ok"
        _mini_tree(synthetic_ok)
        (synthetic_ok / "scripts").mkdir(exist_ok=True)
        placeholders = sorted(SYNTHETIC_FIXTURE_UUIDS)
        (synthetic_ok / "scripts/test_fixture_ids.py").write_text(
            "IDS = " + repr(placeholders) + "\n", encoding="utf-8")
        (synthetic_ok / "templates").mkdir(exist_ok=True)
        (synthetic_ok / "templates/ids.json").write_text(
            json.dumps({"ids": placeholders}), encoding="utf-8")
        synth_fail = [c["name"] for c in evaluate(synthetic_ok) if not c["pass"]]
        if synth_fail:
            print("[FAIL] 白名单合成 UUID 被误报：" + "、".join(synth_fail))
            return 1

        # 源码自身卫生：不含历史真实会话标识子串，也不含任何非白名单完整 UUID
        src_text = Path(__file__).read_text(encoding="utf-8")
        prefix = "4186" + "52ff"
        if prefix in src_text or non_synthetic_uuids(src_text):
            print("[FAIL] check_public.py 源码自身含敏感 UUID 或子串")
            return 1
    print("[PASS] 公开发行检查阴性对照通过：合格树与白名单合成 UUID 通过；私人画像、绝对路径、凭据、缺许可证及 .md/.py/.json/.html/.txt 非白名单 UUID 均被拒")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=None)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    if args.root is None:
        ap.error("需要 --root 或 --self-test")
    checks = evaluate(args.root)
    ok = all(c["pass"] for c in checks)
    if args.json:
        print(json.dumps({"status": "PASS" if ok else "FAIL", "root": str(args.root.resolve()), "checks": checks},
                         ensure_ascii=False, indent=2))
    else:
        for c in checks:
            print(("PASS" if c["pass"] else "FAIL"), c["name"], "—", c["detail"])
        print("RESULT=" + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
