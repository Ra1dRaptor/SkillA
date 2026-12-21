#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""归档卫生体检（只读，不移动任何文件）。

用法：
    python check_hygiene.py
    python check_hygiene.py --desktop ~/Desktop --archive-root ~/Desktop/项目归档
    python check_hygiene.py --json
    python check_hygiene.py --self-test

检查项：
  1. 归档根是否存在且结构完整（projects/ + INDEX.md）
  2. 归档根是否唯一：桌面同级是否存在第二个疑似归档目录
  3. 桌面根是否散落长期产物（文档/压缩包/数据文件）
  4. 新旧结构并存：projects/ 之外是否还有项目级旧目录
  5. 任务目录是否缺必需文件

输出：问题清单 + 建议去向。退出码 0=干净，1=有问题，2=无法判定。
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

# 桌面根允许保留的扩展名（快捷方式、程序、系统文件）
ALLOW_EXT = {".lnk", ".url", ".exe", ".msi", ".ini", ".app", ".dmg", ".command"}
# 视为「长期产物」的扩展名：不应停留在桌面根
ARTIFACT_EXT = {
    ".md", ".txt", ".csv", ".xlsx", ".xls", ".docx", ".doc", ".pptx", ".ppt",
    ".pdf", ".zip", ".7z", ".rar", ".tar", ".gz", ".png", ".jpg", ".jpeg",
    ".svg", ".json", ".yaml", ".yml", ".py", ".sh", ".html",
}
ARCHIVE_HINTS = ("归档", "archive", "backup", "备份")
TASK_REQUIRED = ["task.json", "交接报告.md", "MANIFEST.json", "SHA256.txt"]


def archive_root(explicit):
    if explicit:
        return Path(os.path.expanduser(explicit)).resolve()
    env = os.environ.get("AGENT_ARCHIVE_ROOT")
    if env:
        return Path(os.path.expanduser(env)).resolve()
    return Path.home() / "Desktop" / "项目归档"


def check_archive_root(root: Path) -> list:
    issues = []
    if not root.exists():
        return [{"level": "ERROR", "item": str(root), "detail": "归档根不存在"}]

    projects = root / "projects"
    if not projects.exists():
        issues.append({"level": "WARN", "item": str(projects), "detail": "缺少 projects/ 目录"})
    if not (root / "INDEX.md").exists():
        issues.append({"level": "WARN", "item": str(root / "INDEX.md"), "detail": "缺少总索引 INDEX.md"})

    if projects.exists():
        for proj in sorted(p for p in projects.iterdir() if p.is_dir()):
            if not (proj / "project.json").exists():
                issues.append({"level": "WARN", "item": str(proj), "detail": "项目缺 project.json"})
            tasks = proj / "tasks"
            if not tasks.exists():
                continue
            for t in sorted(d for d in tasks.iterdir() if d.is_dir()):
                missing = [r for r in TASK_REQUIRED if not (t / r).exists()]
                if missing:
                    issues.append({
                        "level": "WARN", "item": str(t),
                        "detail": f"任务缺必需文件：{', '.join(missing)}",
                    })
    return issues


def check_root_uniqueness(desktop: Path, root: Path) -> list:
    """检查桌面同级是否有第二个疑似归档目录，以及旧结构并存。"""
    issues = []
    if not desktop.exists():
        return issues
    for d in sorted(p for p in desktop.iterdir() if p.is_dir()):
        if d.resolve() == root.resolve():
            continue
        name = d.name.lower()
        if any(h in name for h in ARCHIVE_HINTS):
            issues.append({
                "level": "WARN", "item": str(d),
                "detail": "疑似第二个归档根（归档根应唯一）；确认后应合并或改名",
            })
    # 新旧结构并存：projects/ 之外的顶层项目级目录
    if root.exists():
        for d in sorted(p for p in root.iterdir() if p.is_dir()):
            if d.name in {"projects", "agent-config", "_scratch"}:
                continue
            if (d / "MANIFEST.json").exists() or (d / "task.json").exists() or list(d.glob("*/MANIFEST.json")):
                issues.append({
                    "level": "WARN", "item": str(d),
                    "detail": "旧结构归档（不在 projects/ 下）；建议冻结并在 INDEX 标注，不再新增",
                })
    return issues


def check_desktop(desktop: Path, root: Path, grace_days: float = 7) -> list:
    """桌面根散落产物。只读，不移动。

    宽限：≤ grace_days 天的视为「待取用交付包」（INFO）；超期才报 WARN。
    理由：交付包需要一个人能直接取用的位置，强制当天清走不现实。
    """
    issues = []
    if not desktop.exists():
        return issues
    now = time.time()
    for p in sorted(desktop.iterdir()):
        if p.name.startswith("."):
            continue
        if p.is_dir():
            continue
        ext = p.suffix.lower()
        if ext in ALLOW_EXT:
            continue
        if ext in ARTIFACT_EXT:
            st = p.stat()
            age = (now - st.st_mtime) / 86400
            if age <= grace_days:
                issues.append({
                    "level": "INFO", "item": str(p),
                    "detail": f"待取用交付包（{st.st_size} 字节，{age:.1f} 天）；{grace_days:.0f} 天内应移入归档或清理",
                })
            else:
                issues.append({
                    "level": "WARN", "item": str(p),
                    "detail": f"桌面根超期产物（{st.st_size} 字节，已 {age:.1f} 天）；应移入归档或 _scratch/",
                })
    return issues


def run(desktop: Path, root: Path) -> list:
    issues = []
    # 审核 F30：桌面不存在时不能静默当作「干净」，要报不可验证
    if not desktop.exists():
        issues.append({
            "level": "UNVERIFIABLE",
            "item": str(desktop),
            "detail": "桌面目录不存在或不可访问；无法检查散落产物（不等于未发现问题）",
        })
    issues += check_archive_root(root)
    issues += check_root_uniqueness(desktop, root)
    issues += check_desktop(desktop, root)
    return issues


# WARN / UNVERIFIABLE 不转换为 PASS：它们需要复核或无法判定，绝不冒充满分。
LEVEL_STATUS = {"ERROR": "FAIL", "WARN": "REVIEW", "UNVERIFIABLE": "UNVERIFIABLE", "INFO": "PASS"}


def normalize(issues: list) -> list:
    """统一成 {item, applied, status, reason, evidence}（S22）。status 取 PASS/REVIEW/FAIL/UNVERIFIABLE。"""
    out = []
    for i in issues:
        lvl = i.get("level", "WARN")
        out.append({
            "item": i.get("item", "?"),
            "applied": True,
            "level": lvl,
            "status": LEVEL_STATUS.get(lvl, "REVIEW"),
            "reason": i.get("detail", ""),
            "evidence": i.get("path", "") or "见 detail",
        })
    return out


def overall_status(recs: list) -> str:
    """FAIL > UNVERIFIABLE > REVIEW > PASS。任一 WARN 即 REVIEW，任一 UNVERIFIABLE 为 UNVERIFIABLE。"""
    st = {r["status"] for r in recs}
    if "FAIL" in st:
        return "FAIL"
    if "UNVERIFIABLE" in st:
        return "UNVERIFIABLE"
    if "REVIEW" in st:
        return "REVIEW"
    return "PASS"


# 退出码与 overall_status 一一对应：PASS=0，REVIEW/FAIL=1，UNVERIFIABLE=2。
EXIT_CODE = {"PASS": 0, "REVIEW": 1, "FAIL": 1, "UNVERIFIABLE": 2}


def self_test() -> int:
    """空目录必须报 ERROR，不能报干净。"""
    fake = Path("__no_such_desktop__")
    issues = run(fake, fake / "项目归档")
    if not issues:
        print("[SELF-TEST FAIL] 空环境被判为干净，体检器不可信")
        return 1
    print(f"[SELF-TEST OK] 空环境报出 {len(issues)} 项")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--desktop", default=str(Path.home() / "Desktop"))
    ap.add_argument("--archive-root", default=None)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--inventory", default=None, help="只读盘点目标目录，输出 file-inventory.json（Rule-52）")
    ap.add_argument("--space-report", default=None, help="只读生成 SPACE_REPORT.md 与 JSON（Rule-52）")
    ap.add_argument("--out", default=None, help="--inventory/--space-report 输出目录")
    args = ap.parse_args()

    if args.self_test:
        return self_test()
    if args.inventory or args.space_report:
        # r22 Rule-52: 只读盘点/空间报告（不移动、不删除）
        try:
            import workspace_organizer as wo
        except ImportError:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import workspace_organizer as wo
        target = args.inventory or args.space_report
        out = args.out or "."
        if args.inventory:
            inv = wo.inventory(target)
            Path(out).mkdir(parents=True, exist_ok=True)
            Path(out, wo.INVENTORY_NAME).write_text(json.dumps(inv, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps({"state": "PASS", "inventory": str(Path(out, wo.INVENTORY_NAME)),
                              "files": inv["file_count"], "total_bytes": inv["total_bytes"]}, ensure_ascii=False))
            return 0
        inv = wo.inventory(target)
        rep = wo.space_report(inv, out)
        state = rep.get("state", "PASS")
        print(json.dumps({"state": state, "report": str(Path(out, wo.SPACE_REPORT)),
                          "total_bytes": rep["total_bytes"], "expected_release_bytes": rep["expected_release_bytes"]},
                         ensure_ascii=False))
        return {"PASS": 0, "REVIEW": 1, "UNVERIFIABLE": 2, "FAIL": 1}.get(state, 1)

    desktop = Path(os.path.expanduser(args.desktop)).resolve()
    root = archive_root(args.archive_root)
    issues = run(desktop, root)

    recs = normalize(issues)
    overall = overall_status(recs)
    exit_code = EXIT_CODE[overall]

    if args.json:
        print(json.dumps({"status": overall, "exit": exit_code,
                          "desktop": str(desktop), "archive_root": str(root),
                          "items": recs, "issues": issues},
                         ensure_ascii=False, indent=2))
    else:
        print(f"桌面：{desktop}")
        print(f"归档根：{root}")
        print("-" * 50)
        if not issues:
            print("→ 未发现问题")
        else:
            warn = sum(1 for i in issues if i["level"] == "WARN")
            err = sum(1 for i in issues if i["level"] == "ERROR")
            info = sum(1 for i in issues if i["level"] == "INFO")
            for i in issues:
                print(f"[{i['level']}] {i['item']}")
                print(f"        {i['detail']}")
            print("-" * 50)
            print(f"→ {err} 错误 / {warn} 告警 / {info} 提示（只读检查，未移动任何文件）")

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
