#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全任务专业路线覆盖与入口路由自测（Rule-44 机器检查）。

检查新增的四条专业路线文件是否齐全、门禁编号是否完整、被 SKILL.md 引用、
在 templates/entry-policy.json 有路由，且入口模板与共同源逐字节同源。

用法：
    python scripts/test_router.py --self-test
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

FAMILIES = ("工程研发", "研究调研", "设计创作", "办公文档", "数据分析", "写作表达", "项目推进", "学习讲解")
GATES = {
    "task-router.md": ["TR1", "TR2", "TR3", "TR4", "TR5", "TR6"],
    "writing-line.md": ["W1", "W2", "W3", "W4", "W5"],
    "analysis-line.md": ["A1", "A2", "A3", "A4", "A5"],
    "public-release.md": ["PR1", "PR2", "PR3", "PR4", "PR5"],
    "clarify-first.md": ["CF1", "CF2", "CF3", "CF4", "CF5"],
    "many-hands-off.md": ["MH1", "MH2", "MH3", "MH4"],
    "anti-hallucination.md": ["AH1", "AH2", "AH3", "AH4", "AH5", "AH6"],
    "document-production.md": ["DOC1", "DOC2", "DOC3", "DOC4", "DOC5"],
    "file-organization.md": ["FO1", "FO2", "FO3", "FO4", "FO5"],
}
ROUTES = ("task-router", "writing-line", "analysis-line", "public-release",
          "clarify-first", "many-hands-off", "anti-hallucination",
          "document-production", "file-organization")


def evaluate(root: Path):
    """Return a sorted list of concrete gaps; empty list means coverage is complete."""
    gaps = []
    skill = (root / "SKILL.md").read_text(encoding="utf-8")
    refs = {}
    for name, gates in GATES.items():
        path = root / "references" / name
        if not path.is_file():
            gaps.append(f"缺 references/{name}")
            continue
        text = path.read_text(encoding="utf-8")
        refs[name] = text
        for gate in gates:
            if gate not in text:
                gaps.append(f"{name} 缺门禁 {gate}")
        if f"references/{name}" not in skill:
            gaps.append(f"SKILL.md 未引用 references/{name}")
    router = refs.get("task-router.md", "")
    for family in FAMILIES:
        if family not in router:
            gaps.append(f"task-router 缺任务主类 {family}")
    try:
        policy = json.loads((root / "templates/entry-policy.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"entry-policy.json 不可读：{exc}"]
    routes = policy.get("routes", {})
    for name in ROUTES:
        if name not in routes:
            gaps.append(f"entry-policy 缺路由 {name}")
    for name in routes:
        if not (root / "references" / (name + ".md")).is_file():
            gaps.append(f"路由指向不存在的 references/{name}.md")
    try:
        import entry_templates
        expected = entry_templates.entries(root)
        for filename, text in expected.items():
            actual = root / "templates" / filename
            if not actual.is_file() or actual.read_text(encoding="utf-8") != text:
                gaps.append(f"templates/{filename} 与共同源不一致")
    except Exception as exc:  # noqa: BLE001 - report exact generator failure
        gaps.append(f"入口生成器不可用：{type(exc).__name__}: {exc}")
    return sorted(gaps)


def self_test() -> int:
    gaps = evaluate(ROOT)
    if gaps:
        print("[FAIL] 全任务路线自测未通过：" + "；".join(gaps[:8]))
        return 1
    # 阴性对照：删去任务路线文件后，检查器必须报缺。
    with tempfile.TemporaryDirectory() as td:
        fake = Path(td) / "copy"
        import shutil
        shutil.copytree(ROOT, fake, ignore=shutil.ignore_patterns("__pycache__", "personal", ".git"))
        (fake / "references" / "task-router.md").unlink()
        negative = evaluate(fake)
        if not any("task-router" in gap for gap in negative):
            print("[FAIL] 阴性对照未被检出：缺 task-router 仍判通过")
            return 1
    print("[PASS] 全任务专业路线覆盖完整：8 类任务路线、4 条新细则、5 组门禁与入口同源；缺文件阴性对照被检出")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.parse_args()
    raise SystemExit(self_test())
