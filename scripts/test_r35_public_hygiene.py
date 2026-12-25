#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R35 public hygiene & browser handoff contract regression (R6-01 / R6-02).

用法：
    python scripts/test_r35_public_hygiene.py --self-test [--zip <release.zip>]
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_public
from protocol_lib import submit_gates
import test_gate_fixtures
import test_workbench_browser

HYGIENE_CHECKS = ("no-private-state", "no-absolute-user-paths", "no-secrets", "no-internal-session-ids")


def _clean_env():
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def scan_zip_uuids(zip_path: Path) -> list[str]:
    """Return members of a ZIP containing non-whitelist UUIDs."""
    bad = []
    with zipfile.ZipFile(zip_path) as zf:
        for name in zf.namelist():
            if name.endswith("/"):
                continue
            raw = zf.read(name)
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if check_public.non_synthetic_uuids(text):
                bad.append(name)
    return sorted(bad)


def run_cli_check(tree: Path):
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "check_public.py"), "--root", str(tree)],
        cwd=str(tree), env=_clean_env(), capture_output=True, encoding="utf-8", timeout=60,
        check=False)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def check_r6_01_positive(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory(prefix="r35-pub-pos-") as td:
        base = Path(td) / "clean"
        check_public._mini_tree(base)
        (base / "scripts").mkdir(exist_ok=True)
        placeholders = sorted(check_public.SYNTHETIC_FIXTURE_UUIDS)
        (base / "scripts/test_whitelist.py").write_text(
            "IDS = " + repr(placeholders) + "\n", encoding="utf-8", newline="\n")
        results = check_public.evaluate(base)
        failed = [c["name"] for c in results if not c["pass"]]
        if failed:
            failures.append("干净合成树（含白名单 UUID 的 .py）被误报: " + ",".join(failed))
        rc, out = run_cli_check(base)
        if rc != 0 or "RESULT=PASS" not in out:
            failures.append(f"干净合成树 check_public CLI 未全过: rc={rc}, tail={out[-200:]!r}")

    # 当前候选源树卫生项（不含依赖构建时生成的 MANIFEST 项）必须全过
    candidate_root = SCRIPTS.parent
    cand_checks = {c["name"]: c["pass"] for c in check_public.evaluate(candidate_root)
                   if c["name"] in HYGIENE_CHECKS}
    bad_hygiene = sorted(k for k, ok in cand_checks.items() if not ok)
    if bad_hygiene or len(cand_checks) != len(HYGIENE_CHECKS):
        failures.append(f"候选源树 {candidate_root} 卫生项未过: {bad_hygiene}")

    # 候选源树所有文本文件独立遍历复算，确认白名单外无 UUID 字面量
    stray = []
    for rel, path in check_public._iter_files(candidate_root):
        if path.suffix.lower() not in check_public.TEXT_SUFFIXES and path.suffix:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if check_public.non_synthetic_uuids(text):
            stray.append(rel)
    if stray:
        failures.append("候选源树独立遍历发现非白名单 UUID: " + ",".join(stray[:8]))

    zip_arg = os.environ.get("PUBLIC_ZIP") or os.environ.get("ERP_PUBLIC_ZIP")
    if zip_arg and Path(zip_arg).is_file():
        bad_members = scan_zip_uuids(Path(zip_arg))
        if bad_members:
            failures.append(f"ZIP {zip_arg} 含非白名单 UUID 成员: {bad_members[:8]}")


def check_r6_01_negative(failures: list[str]) -> None:
    targets = (
        ("scripts/test_dummy.py", "测试脚本不得豁免 UUID 扫描"),
        ("config.json", "JSON 配置不得漏扫 UUID"),
        ("templates/x.html", "HTML 模板不得漏扫 UUID"),
        ("README.md", "Markdown 文档不得漏扫 UUID"),
    )
    with tempfile.TemporaryDirectory(prefix="r35-pub-neg-") as td:
        root = Path(td)
        for idx, (rel, why) in enumerate(targets):
            tree = root / f"case{idx}"
            check_public._mini_tree(tree)
            injected = str(uuid.uuid4())  # 运行时随机生成，源码不保留非白名单完整 UUID 字面量
            target = tree / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f'UUID_VALUE = "{injected}"\n', encoding="utf-8", newline="\n")
            rc, out = run_cli_check(tree)
            if rc == 0 or "RESULT=FAIL" not in out or "no-internal-session-ids" not in out:
                failures.append(f"{rel} 注入非白名单 UUID 未被拦截（{why}）: rc={rc}, tail={out[-200:]!r}")
            elif Path(rel).name not in out and rel not in out:
                failures.append(f"{rel} 注入后输出未定位对应文件: tail={out[-300:]!r}")

        # 真实历史会话标识的前缀子串也不得残留在 check_public.py 源码中
        src = (SCRIPTS / "check_public.py").read_text(encoding="utf-8")
        forbidden_prefix = "4186" + "52ff"
        if forbidden_prefix in src or check_public.non_synthetic_uuids(src):
            failures.append("check_public.py 源码仍含真实会话标识子串或非白名单 UUID 字面量")


def check_r6_02_contract_and_unverifiable(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory(prefix="r35-browser-contract-") as td:
        work = Path(td)
        (work / "artifact.bin").write_bytes(b"fixture evidence")
        goal = "Build a traceable deliverable"
        stage = "Evidence review"
        nxt = "Check"
        text = " ".join((goal, stage, nxt))
        draft = {"goal": goal, "stage": stage, "next": nxt, "completed": []}

        # 1) 缺 handoff_check 的非合同交棒必须被直接验证器拒绝
        rejected = False
        try:
            submit_gates.validate_plain_handoff(work, dict(draft))
        except ValueError:
            rejected = True
        if not rejected:
            failures.append("缺少 handoff_check 的非合同交棒未被 submit_gates.validate_plain_handoff 拒绝")

        # 2) 浏览器测试夹具使用的 handoff_check 结构符合当前与收紧后的契约字段
        hc = {
            "verified": [{"item": "核对 artifact.bin 原始数据台账记录", "evidence": "artifact.bin"}],
            "criteria_for_receiver": ["打开工作台核对六个并发状态标签与接口模型状态一致"],
            "thinking": test_gate_fixtures.make_thinking("handoff", text),
        }
        try:
            submit_gates.validate_plain_handoff(work, dict(draft, handoff_check=hc))
        except Exception as exc:
            failures.append(f"浏览器夹具 handoff_check 未通过验证器: {type(exc).__name__}: {exc}")

    # 3) monkeypatch find_edge -> None，确认 self_test() 返回 3 且输出 UNVERIFIABLE（不冒充实测）
    browser_mod = test_workbench_browser
    orig_find_edge = browser_mod.find_edge
    buf = io.StringIO()
    try:
        browser_mod.find_edge = lambda: None
        with contextlib.redirect_stdout(buf):
            rc = browser_mod.self_test()
    finally:
        browser_mod.find_edge = orig_find_edge
    out = buf.getvalue()
    lines = out.strip().splitlines()
    if rc != 3 or "UNVERIFIABLE" not in out or not lines or not lines[-1].startswith("RESULT=UNVERIFIABLE"):
        failures.append(f"find_edge=None 时未返回 UNVERIFIABLE(rc=3): rc={rc}, out={out[-200:]!r}")

    src_browser = (SCRIPTS / "test_workbench_browser.py").read_text(encoding="utf-8")
    if "handoff_check" not in src_browser or "UNVERIFIABLE_RC" not in src_browser:
        failures.append("test_workbench_browser.py 源码缺少 handoff_check 或 UNVERIFIABLE_RC 契约")


def self_test(extra_zip: Path | None = None) -> int:
    failures: list[str] = []
    check_r6_01_positive(failures)
    check_r6_01_negative(failures)
    check_r6_02_contract_and_unverifiable(failures)
    if extra_zip is not None:
        if not extra_zip.is_file():
            failures.append(f"指定 ZIP 不存在: {extra_zip}")
        else:
            bad = scan_zip_uuids(extra_zip)
            if bad:
                failures.append(f"指定 ZIP 含非白名单 UUID 成员: {bad[:8]}")
            else:
                print(f"[PASS] ZIP 独立遍历无非白名单 UUID: {extra_zip}")
    if failures:
        for item in failures:
            print("[FAIL]", item)
        print("[FAIL] R35 public hygiene self-test 未通过")
        return 1
    print("[PASS] R6-01 干净树与白名单正例通过，.py/.json/.html/.md 注入非白名单 UUID 均被 CLI 拒绝并定位")
    print("[PASS] R6-02 缺 handoff_check 交棒被拒，夹具 handoff_check 过验证，find_edge 缺失返回 UNVERIFIABLE(rc=3)")
    print("[PASS] R35 public hygiene self-test 全部通过（R6-01 公开卫生 + R6-02 浏览器契约与 UNVERIFIABLE 语义）")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--zip", type=Path, default=None)
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test(args.zip)
    if args.zip is not None:
        bad = scan_zip_uuids(args.zip)
        for name in bad:
            print("[FAIL] non-whitelist UUID in", name)
        print("RESULT=" + ("PASS" if not bad else "FAIL"))
        return 0 if not bad else 1
    ap.error("需要 --self-test 或 --zip")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
