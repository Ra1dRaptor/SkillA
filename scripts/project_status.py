#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""项目状态一键检查：给接手者一份「现在到底在哪」的简报。

适用：跑了很久、任务目录很多的长期项目。新模型接手时先跑这个，
不用翻几十个目录。

用法：
    python project_status.py --root <项目目录>
    python project_status.py --root <项目目录> --json
    python project_status.py --self-test

输出内容：
  1. 版本线（从最早到最新的 version 字段）
  2. 最新任务与状态
  3. 未完成项汇总（open_items 并集）
  4. 归档版本目录 vs 实际最新版本（是否滞后）
  5. 异常清单（缺 task.json、status 值不统一、标题为空）
"""

import argparse
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

# status 的标准枚举（超出这个范围的视为非标准，需要归并）
# 任务生命周期（模板强制两值）+ 交付状态（历史遗留，逐步归并）
STANDARD_STATUS = {
    # 生命周期：模板 status 字段
    "in_progress", "done",
    # 交付状态：历史任务里出现的值，保留兼容但不再推荐
    "delivered", "partial", "partial_delivered",
    "partial_delivered_no_package", "delivered_pending_test",
    "delivered_pending_approval", "awaiting_approval",
    "candidate_pending_acceptance", "blocked", "aborted",
}


def scan(project_root: Path) -> dict:
    tasks_dir = project_root / "tasks"
    if not tasks_dir.exists():
        # 常见误用：指向了开发工作空间而不是归档项目根
        hint = ""
        if (project_root / "VERSION.txt").exists() or (project_root / "CHANGELOG.md").exists():
            hint = "（该目录看起来是开发工作空间，本工具用于归档项目根；改查 archive 或直接用 VERSION.txt）"
        return {"error": "未找到 tasks 目录：" + str(tasks_dir) + hint}

    records = []
    missing_json = []
    empty_title = []

    for d in sorted(p for p in tasks_dir.iterdir() if p.is_dir()):
        tj = d / "task.json"
        if not tj.exists():
            missing_json.append(d.name)
            continue
        try:
            j = json.loads(tj.read_text(encoding="utf-8"))
        except Exception as e:
            missing_json.append(f"{d.name}（解析失败：{e}）")
            continue
        title = (j.get("title") or "").strip()
        if not title:
            empty_title.append(d.name)
        records.append({
            "id": d.name,
            "title": title,
            "status": j.get("status"),
            "version": j.get("version"),
            "open_items": j.get("open_items") or [],
            "derived_from": j.get("derived_from"),
            "path": str(d),
        })

    # 版本线：只取形如 x.y.z 的版本
    ver_re = re.compile(r"^v?(\d+\.\d+\.\d+)$")
    versions = []
    for r in records:
        v = (r["version"] or "").strip()
        v = v.split()[0] if v else ""
        m = ver_re.match(v)
        if m:
            versions.append((r["id"], m.group(1)))

    # 未完成项并集（只取最近 10 个仍有 open_items 的）
    open_map = {}
    for r in records[-15:]:
        for item in r["open_items"]:
            open_map.setdefault(str(item), []).append(r["id"])

    # 产品真源版本：优先 VERSION.txt，其次 project.json，最后 00_当前版本 目录名
    product_ver = None
    product_src = None
    vf = project_root / "VERSION.txt"
    if vf.exists():
        m = re.search(r"(\d+\.\d+\.\d+)", vf.read_text(encoding="utf-8", errors="ignore"))
        if m:
            product_ver, product_src = m.group(1), "VERSION.txt"
    if not product_ver:
        pj = project_root / "project.json"
        if pj.exists():
            try:
                j = json.loads(pj.read_text(encoding="utf-8"))
                cv = str(j.get("current_version") or "")
                m = re.search(r"(\d+\.\d+\.\d+)", cv)
                if m:
                    product_ver, product_src = m.group(1), "project.json"
            except Exception:
                pass

    # 归档版本目录
    archived = sorted([p.name for p in project_root.iterdir()
                       if p.is_dir() and p.name.startswith("00_当前版本")])
    archived_ver = None
    if archived:
        m = re.search(r"v?(\d+\.\d+\.\d+)", archived[-1])
        archived_ver = m.group(1) if m else None
    if not product_ver and archived_ver:
        product_ver, product_src = archived_ver, "00_当前版本目录名"

    # 任务记录里的最高版本（只表示「曾针对哪个版本做事」，不等于产品当前版本）
    max_task_ver = None
    if versions:
        def key(v):
            return tuple(int(x) for x in v[1].split("."))
        max_task_ver = max(versions, key=key)[1]
    latest_ver = product_ver or max_task_ver

    # status 统计
    status_counter = Counter(r["status"] for r in records)
    nonstandard = {k: v for k, v in status_counter.items()
                   if k not in STANDARD_STATUS}

    return {
        "project": project_root.name,
        "task_dirs": len([p for p in tasks_dir.iterdir() if p.is_dir()]),
        "tasks_with_json": len(records),
        "missing_json": missing_json,
        "empty_title": empty_title,
        "version_first": versions[0] if versions else None,
        "version_last": versions[-1] if versions else None,
        "latest_task": records[-1] if records else None,
        "recent_tasks": records[-5:],
        "open_items": open_map,
        "archived_dir": archived[-1] if archived else None,
        "archived_ver": archived_ver,
        "latest_ver": latest_ver,
        "product_ver": product_ver,
        "product_ver_source": product_src,
        "max_task_ver": max_task_ver,
        # 滞后只在产品真源独立于目录名时才有意义（否则是拿目录名跟自己比）
        "archived_lagging": bool(
            archived_ver and product_ver
            and product_src != "00_当前版本目录名"
            and archived_ver != product_ver
        ),
        "status_counter": dict(status_counter),
        "nonstandard_status": nonstandard,
    }


def report(r: dict) -> str:
    if "error" in r:
        return f"[FAIL] {r['error']}"

    lines = []
    lines.append(f"═══ {r['project']} 状态总览 ═══")
    lines.append("")
    lines.append(f"任务目录：{r['task_dirs']} 个（有元数据 {r['tasks_with_json']} 个）")
    if r["version_first"] and r["version_last"]:
        lines.append(f"版本线：v{r['version_first'][1]} → v{r['version_last'][1]}"
                     f"（共 {r['version_first'][0]} … {r['version_last'][0]}）")
    lines.append("")

    lt = r["latest_task"]
    if lt:
        lines.append("最新任务：")
        lines.append(f"  {lt['id']}")
        lines.append(f"  标题：{lt['title'] or '（空）'}")
        lines.append(f"  状态：{lt['status'] or '（未写）'}  版本：{lt['version'] or '（未写）'}")
        lines.append("")

    if r["open_items"]:
        lines.append(f"未完成项：{len(r['open_items'])} 项")
        for k, v in r["open_items"].items():
            lines.append(f"  - {k}  （来自 {v[-1]}）")
        lines.append("")
    else:
        lines.append("未完成项：无")
        lines.append("")

    if r.get("product_ver"):
        lines.append(f"产品真源版本：v{r['product_ver']}（来源：{r.get('product_ver_source')}）")
    else:
        lines.append("产品真源版本：未找到 VERSION.txt / project.json，按任务记录推断")
    if r.get("max_task_ver") and r.get("product_ver") and r["max_task_ver"] != r["product_ver"]:
        lines.append(f"  ⚠ 任务记录里有 v{r['max_task_ver']}，与产品真源 v{r['product_ver']} 不一致——"
                     f"可能是审核旧版、分支版本或真源未更新，需人工确认")
    lines.append("")
    lines.append("归档版本目录：")
    lines.append(f"  {r['archived_dir'] or '（无）'}")
    if r["archived_lagging"]:
        lines.append(f"  ⚠ 滞后：归档停在 v{r['archived_ver']}，产品真源 v{r['product_ver']}")
    lines.append("")

    issues = []
    if r["missing_json"]:
        issues.append(f"{len(r['missing_json'])} 个任务目录缺 task.json：{', '.join(r['missing_json'][:5])}")
    if r["empty_title"]:
        issues.append(f"{len(r['empty_title'])} 个任务标题为空：{', '.join(r['empty_title'][:5])}")
    if r["nonstandard_status"]:
        issues.append(f"status 非标准值 {len(r['nonstandard_status'])} 种：{r['nonstandard_status']}")
    if r["archived_lagging"]:
        issues.append("归档版本目录与实际版本不一致")

    if issues:
        lines.append("异常：")
        for i in issues:
            lines.append(f"  ⚠ {i}")
    else:
        lines.append("异常：无")

    return "\n".join(lines)


def self_test() -> int:
    """阴性对照：造一个版本滞后的项目，必须报滞后。"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "tasks" / "20260101-0000_a").mkdir(parents=True)
        (root / "tasks" / "20260101-0000_a" / "task.json").write_text(
            json.dumps({"title": "a", "status": "done", "version": "9.9.9"}), encoding="utf-8")
        (root / "00_当前版本_v1.0.0").mkdir()
        (root / "VERSION.txt").write_text("version = 9.9.9\n", encoding="utf-8")
        r = scan(root)
        if not r["archived_lagging"]:
            print("[SELF-TEST FAIL] 版本滞后未被检出")
            return 1
        # 再验一次：无 VERSION.txt 时不应误报滞后
        (root / "VERSION.txt").unlink()
        r2 = scan(root)
        if r2["archived_lagging"]:
            print("[SELF-TEST FAIL] 无真源时误报滞后")
            return 1
        print("[SELF-TEST OK] 版本滞后被正确检出，无真源时不误报")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    root = Path(args.root).expanduser().resolve()
    r = scan(root)

    if "error" in r:
        print(f"[FAIL] {r['error']}")
        return 2

    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2, default=str))
    else:
        print(report(r))

    issues = bool(r["missing_json"] or r["empty_title"] or r["nonstandard_status"] or r["archived_lagging"])
    return 1 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
