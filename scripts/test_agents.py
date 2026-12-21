#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""六端统一注册、安装路径解析与宿主入口的自测（Rule-42 机器检查）。

用法：
    python scripts/test_agents.py --self-test
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

from protocol_lib import agents as registry  # noqa: E402


def _expect(condition, message):
    if not condition:
        raise AssertionError(message)


def run_checks():
    checks = []
    canonical = registry.ids()
    _expect(canonical == ("workbuddy", "codex", "dsh", "doubao", "qwen", "kimi"),
            "六端顺序或成员错误：" + repr(canonical))
    checks.append("registry-six")

    labels = registry.labels()
    _expect(labels["doubao"] == "豆包工作" and labels["qwen"] == "通义千问" and labels["kimi"] == "Kimi",
            "新端中文标签缺失")
    _expect(registry.canonical("doubao-work") == "doubao" and registry.canonical("kimi-code") == "kimi"
            and registry.canonical("qwen-code") == "qwen", "别名解析失败")
    try:
        registry.canonical("unknown-agent")
        raise AssertionError("未知端未拒绝")
    except ValueError as exc:
        _expect("支持：" in str(exc), "未知端错误缺少可选列表")
    checks.append("aliases-and-errors")

    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        env = {
            "WORKBUDDY_HOME": str(base / "wb"),
            "CODEX_HOME": str(base / "codex"),
            "DSH_HOME": str(base / "dsh"),
            "QWEN_HOME": str(base / "qwen"),
            "KIMI_CODE_HOME": str(base / "kimi"),
            "DOUBAO_WORK_SKILLS_DIR": str(base / "doubao-skills"),
        }
        (base / "doubao-skills").mkdir()
        (base / "wb").mkdir()
        (base / "qwen").mkdir()
        with patch.dict(os.environ, env, clear=False):
            _expect(registry.root_path("workbuddy") == (base / "wb"), "WORKBUDDY_HOME 未生效")
            _expect(registry.entry_path("qwen") == (base / "qwen" / "QWEN.md"), "千问入口错误")
            _expect(registry.entry_path("kimi") == (base / "kimi" / "AGENTS.md"), "Kimi 入口错误")
            _expect(registry.skill_dir("doubao") == (base / "doubao-skills" / registry.SKILL_NAME),
                    "豆包技能目录错误")
            _expect(registry.payload_dir("qwen") == (base / "qwen" / "skills" / registry.SKILL_NAME),
                    "千问载荷目录错误")
            _expect(registry.is_configured("doubao") and registry.is_configured("qwen"), "显式配置未识别")
        checks.append("paths-and-env")

        # 豆包工作路径未配置或不存在时必须给出 UNVERIFIABLE，绝不猜测。
        clean = {key: value for key, value in os.environ.items() if key != "DOUBAO_WORK_SKILLS_DIR"}
        with patch.dict(os.environ, clean, clear=True):
            try:
                registry.skill_dir("doubao")
                raise AssertionError("豆包缺配置未报错")
            except registry.MissingConfiguration as exc:
                _expect("DOUBAO_WORK_SKILLS_DIR" in str(exc) or "--doubao-skills-dir" in str(exc),
                        "豆包缺配置提示不完整")
            env_missing_dir = {**clean, "DOUBAO_WORK_SKILLS_DIR": str(base / "does-not-exist")}
            with patch.dict(os.environ, env_missing_dir, clear=True):
                try:
                    registry.skill_dir("doubao")
                    raise AssertionError("豆包目录不存在未报错")
                except registry.MissingConfiguration as exc:
                    _expect("不存在" in str(exc), "豆包目录不存在提示缺失")
        checks.append("doubao-explicit-config")

        # 安装器端到端：workbuddy + 千问 + Kimi + 豆包工作，全部在本轮临时目录内。
        install = SCRIPTS / "install.py"
        base_env = {**clean, **env, "PYTHONUTF8": "1", "CODEBUDDY_SAFE_DELETE_ENABLED": "0"}
        for args, expect_code in (
            (["--targets", "workbuddy,qwen,kimi,doubao", "--dry-run"], 0),
            (["--targets", "workbuddy,qwen,kimi,doubao"], 0),
            (["--targets", "workbuddy,qwen,kimi,doubao", "--check"], 0),
        ):
            proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(install), *args],
                                   cwd=str(ROOT), env=base_env, capture_output=True, text=True,
                                   encoding="utf-8", timeout=120)
            _expect(proc.returncode == expect_code,
                    "安装阶段退出码异常 " + " ".join(args) + " → " + str(proc.returncode) + "\n" + proc.stdout + proc.stderr)
        version = (ROOT / "VERSION").read_text(encoding="utf-8").splitlines()[0].strip()
        _expect((base / "wb" / "skills" / registry.SKILL_NAME / "VERSION").read_text(encoding="utf-8").strip() == version,
                "WorkBuddy 目录未落盘")
        _expect((base / "doubao-skills" / registry.SKILL_NAME / "SKILL.md").is_file(), "豆包工作技能目录未落盘")
        qwen_text = (base / "qwen" / "QWEN.md").read_text(encoding="utf-8")
        kimi_text = (base / "kimi" / "AGENTS.md").read_text(encoding="utf-8")
        shared = (base / "wb" / "skills" / registry.SKILL_NAME).resolve().as_posix()
        _expect("BEGIN engineering-research-protocol" in qwen_text and shared in qwen_text,
                "千问 QWEN.md 未指向共享技能目录")
        _expect("BEGIN engineering-research-protocol" in kimi_text and shared in kimi_text,
                "Kimi AGENTS.md 未指向共享技能目录")
        checks.append("install-six-hosts")

        # 不带 workbuddy 时，各受管入口端自备 payload，互不依赖。
        fresh = base / "independent"
        for key, value in {"QWEN_HOME": fresh / "qwen", "KIMI_CODE_HOME": fresh / "kimi"}.items():
            env[key] = str(value)
        indep_env = {**clean, **env, "PYTHONUTF8": "1", "CODEBUDDY_SAFE_DELETE_ENABLED": "0"}
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(install), "--targets", "qwen,kimi"],
                              cwd=str(ROOT), env=indep_env, capture_output=True, text=True, encoding="utf-8", timeout=120)
        _expect(proc.returncode == 0, "独立两端安装失败\n" + proc.stdout + proc.stderr)
        payload = fresh / "qwen" / "skills" / registry.SKILL_NAME / "SKILL.md"
        _expect(payload.is_file(), "千问未落盘独立 payload")
        _expect(payload.parent.parent.parent.as_posix() in (fresh / "qwen" / "QWEN.md").read_text(encoding="utf-8"),
                "千问入口未引用独立 payload")
        checks.append("independent-block-hosts")

        # 未配置豆包路径时不得编造目标：显式请求必须返回 2/UNVERIFIABLE。
        no_doubao = {key: value for key, value in indep_env.items() if key != "DOUBAO_WORK_SKILLS_DIR"}
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(install), "--targets", "doubao", "--dry-run"],
                              cwd=str(ROOT), env=no_doubao, capture_output=True, text=True, encoding="utf-8", timeout=120)
        _expect(proc.returncode == 2 and "UNVERIFIABLE" in proc.stdout,
                "豆包未配置时的 UNVERIFIABLE 行为错误\n" + proc.stdout + proc.stderr)
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(install), "--targets", "not-a-host"],
                              cwd=str(ROOT), env=no_doubao, capture_output=True, text=True, encoding="utf-8", timeout=120)
        _expect(proc.returncode == 2 and "不支持的 agent" in proc.stderr,
                "未知目标未列出支持项\n" + proc.stdout + proc.stderr)
        checks.append("installer-rejections")

    # 协作链路与工作台必须共享同一注册表，而不是维护第二份名单。
    import relay_receiver
    import workbench
    _expect(tuple(relay_receiver.AGENTS) == canonical, "接收器仍维护独立 agent 名单")
    _expect(workbench.AGENTS == labels, "工作台 agent 标签未使用统一注册表")
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        for agent in canonical:
            _expect(relay_receiver.receiver_dir(base, agent).name == agent, "接收器目录缺失 " + agent)
        try:
            relay_receiver.receiver_dir(base, "other")
            raise AssertionError("接收器接受未知 agent")
        except ValueError:
            pass
    checks.append("receiver-and-workbench-registry")
    return checks


def self_test() -> int:
    try:
        checks = run_checks()
    except Exception as exc:  # noqa: BLE001 - report exact failure for self-test
        print(f"[FAIL] 六端自测失败：{type(exc).__name__}: {exc}")
        return 1
    print(f"[PASS] 六端统一注册与安装自测通过：{len(checks)} 组（" + "、".join(checks) + "）")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.parse_args()
    raise SystemExit(self_test())
