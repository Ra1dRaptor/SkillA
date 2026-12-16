#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检查 HANDOFF.md 的存在性、完整性与新鲜度。

为什么需要这个脚本：
  skill 里写了「每轮必须输出 HANDOFF 状态行」，但那依赖模型自觉。
  本脚本把「有没有写、写得全不全、多久没更新」变成可查的事实——
  用户随时能检查，模型也可以调用它来生成状态行，而不是凭印象说「已更新」。

用法：
    python check_handoff.py                       # 查当前工作目录
    python check_handoff.py --root <目录>
    python check_handoff.py --json                # 机器可读输出
    python check_handoff.py --self-test           # 阴性对照

退出码：
    0 = 存在且完整且新鲜
    1 = 存在但有缺项或已过期
    2 = 不存在
"""

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

# 八项必填（模板里的编号：0 模型轨迹 / 1 目标 / 2 状态 / 3 决策 / 4 改动 / 5 下一步 / 6 坑 / 7 约束 / 8 偏好）
# S17：八项描述「做到哪」不够，还要能「证明接手的是哪一件、能做什么、下一步做什么」。
# 缺这几项时，同名任务会接错、权限会被假设、下一动作会重复已验工作。
BINDING_REQUIRED = {
    "B1": ["任务 ID", "任务ID", "task_id", "task id"],
    "B2": ["输入摘要", "工件摘要", "输入及工件"],
    "B3": ["已验收"],
    "B4": ["权限"],
    "B5": ["角色"],
}

REQUIRED = {
    "0": ["模型轨迹", "轨迹表"],
    "1": ["目标"],
    "2": ["状态"],
    "3": ["已定决策", "决策"],
    "4": ["文件改动", "改动"],
    "5": ["下一步"],
    "6": ["已知坑", "坑"],
    "7": ["约束"],
}

# 「新鲜」阈值：超过这个小时数视为过期
STALE_HOURS = 24


def find_handoff(root: Path, task_id: str = ""):
    """找 HANDOFF.md。

    审核 F10：不能只按 mtime 选——同项目里已结束但更晚的任务会被误选。
    优先顺序：
      1. 指定 task_id 的路径匹配
      2. 根目录 HANDOFF.md（单一活动任务的常见布局）
      3. tasks/*/HANDOFF.md 中 status=in_progress 的
      4. 缺唯一归属时返回待核，由任务 ID 定位
    """
    cands = []
    direct = root / "HANDOFF.md"
    if direct.exists():
        cands.append(direct)
    for pat in ("*/HANDOFF.md", "tasks/*/HANDOFF.md"):
        cands.extend(root.glob(pat))

    if not cands:
        return None, "none"

    if task_id:
        import json
        tid=task_id.strip()
        groups=[]
        for candidate in cands:
            metadata=candidate.parent/"task.json"
            if metadata.is_file():
                try:
                    recorded=json.loads(metadata.read_text("utf-8-sig"))
                except (OSError,ValueError):
                    continue
                identifiers={str(recorded.get(k,"")) for k in ("id","task_id","slug")}
                if tid in identifiers:
                    groups.append(candidate)
            elif candidate.parent.name==tid or re.sub(r"^\d{8}-\d{4}_","",candidate.parent.name)==tid:
                groups.append(candidate)
        if len(groups)==1:
            return groups[0], "task_id"
        return None, "task_id_ambiguous" if groups else "task_id_miss"
    if direct.exists():
        return direct, "root"
    actives=[]
    for candidate in cands:
        try:
            content=candidate.read_text(encoding="utf-8-sig")
        except (OSError,UnicodeError):
            continue
        if re.search(r"status\s*[:：]\s*in_progress",content,re.I):
            actives.append(candidate)
    if len(actives)==1:
        return actives[0], "active_unique"
    return None,"active_ambiguous" if len(actives)>1 else "no_active_task"


def check(root: Path, task_id: str = "") -> dict:
    hp, how = find_handoff(root, task_id)
    now = datetime.now()

    if hp is None:
        return {
            "status": "none",
            "path": None,
            "message": "项目有多个可能的任务，请用 --task-id 核当前记录。" if "ambiguous" in how else "当前任务缺匹配的 HANDOFF，请核实际任务 ID。",
            "ok": False,
            "exit": 2,
        }

    text = hp.read_text(encoding="utf-8")
    mtime = datetime.fromtimestamp(hp.stat().st_mtime)
    age_h = (now - mtime).total_seconds() / 3600

    # 缺项检查（审核 F09：不能只搜关键词，必须有实质正文）
    missing = []
    lines = text.splitlines()
    for num, aliases in REQUIRED.items():
        # 先在小节标题里找；只有找不到标题时才回落到正文。
        # 否则正文里出现「状态」「改动」这类词就会被当成小节，导致「仅标题无内容」误报
        # （实测：目标段正文含「状态」二字，第 2 项被误判缺失）。
        hit_idx = None
        for i, line in enumerate(lines):
            if line.lstrip().startswith("#") and any(a in line for a in aliases):
                hit_idx = i
                break
        if hit_idx is None:
            for i, line in enumerate(lines):
                if any(a in line for a in aliases):
                    hit_idx = i
                    break
        if hit_idx is None:
            missing.append(f"第 {num} 项（{'/'.join(aliases)}）")
            continue
        # 标题行之后至少有一行非空、非标题的正文
        body = []
        for line in lines[hit_idx + 1:hit_idx + 12]:
            s = line.strip()
            if s and not s.startswith("#"):
                body.append(s)
            if s.startswith("#"):
                break
        if not body:
            missing.append(f"第 {num} 项（{'/'.join(aliases)}，仅标题无内容）")

    # 绑定项检查（S17）
    bind_missing = []
    for num, aliases in BINDING_REQUIRED.items():
        if not any(a in text for a in aliases):
            bind_missing.append(f"{num}（{'/'.join(aliases[:2])}）")
    if bind_missing:
        missing.append("绑定项缺 " + "、".join(bind_missing) +
                       "——交接未绑定任务/输入摘要/已验收项/权限/角色，接手方只能靠猜")

    # status 字段（审核 F09：未写即不合格，不是「无影响」）
    m = re.search(r"status\s*[:：]\s*([A-Za-z_]+)", text, re.I)
    status = m.group(1).strip() if m else ""
    status_bad = status not in ("in_progress", "done")
    if status_bad:
        missing.append("status 字段（必须是 in_progress 或 done，当前：" + (status or "未写") + "）")

    stale = age_h > STALE_HOURS

    ok = (not missing) and (not stale)
    if missing:
        msg = f"存在但缺 {len(missing)} 项：{', '.join(missing)}"
    elif stale:
        msg = f"存在但已 {age_h:.1f} 小时未更新（阈值 {STALE_HOURS}h），先补写当前状态再继续"
    else:
        msg = "存在且完整且新鲜"

    return {
        "status": "ok" if ok else "incomplete",
        "selected_by": how,
        "path": str(hp),
        "status_field": status,
        "age_hours": round(age_h, 1),
        "stale": stale,
        "missing": missing,
        "bind_missing": bind_missing,
        "message": (msg + "；⚠ 选择依据为 mtime 回落，可能不是当前活动任务，建议用 --task-id 指定")
                   if how == "mtime_fallback" else msg,
        "ok": ok,
        "exit": 0 if ok else 1,
    }


def state_line(r: dict) -> str:
    """生成与 skill 状态行一致的片段。"""
    if r["status"] == "none":
        return "HANDOFF: 无"
    if not r["ok"]:
        return f"HANDOFF: 已读但需处理（{r['message']}）"
    return f"HANDOFF: 已读在 {r.get('status_field', '?')} 阶段"


def self_test() -> int:
    """阴性对照：造一个缺项的 HANDOFF，必须判为 incomplete。"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        r = Path(td)
        # 故意只写目标，缺其余七项
        (r / "HANDOFF.md").write_text("# 任务交接快照\n\n## 1. 目标\n做点事\n", encoding="utf-8")
        res = check(r)
        if res["ok"]:
            print("[SELF-TEST FAIL] 缺项 HANDOFF 被判为 ok，检查器不可信")
            return 1
        if not res["missing"]:
            print("[SELF-TEST FAIL] 未识别出缺项")
            return 1
        # S17 阴性对照：八项齐全但无绑定信息 → 仍判不合格
        full = """# 任务交接快照

status: in_progress

## 0. 模型轨迹
M1 做了 A

## 1. 目标
做 B

## 2. 状态
在 C

## 3. 已定决策
用 D（可推翻）

## 4. 文件改动
改 E

## 5. 下一步
做 F

## 6. 已知坑
G 会炸

## 7. 约束
风格 H
"""
        (r / "HANDOFF.md").write_text(full, encoding="utf-8")
        res2 = check(r)
        if res2["ok"]:
            print("[SELF-TEST FAIL] 八项齐全但缺绑定信息，被判为 ok")
            return 1
        if not res2.get("bind_missing"):
            print("[SELF-TEST FAIL] 未报出 bind_missing")
            return 1
        if not any("绑定项缺" in m for m in res2["missing"]):
            print("[SELF-TEST FAIL] missing 里没有绑定项说明")
            return 1

        # 补齐绑定信息后必须转 ok
        full2 = full + """
## 任务 ID
T-20261209-001

## 输入摘要
输入 I 的 sha256 前 16 位 abcd1234

## 已验收
V1 已验收（证据：验收/RECEIPT.md）

## 权限
A1 可逆写；A2/A3 需确认

## 角色
本端=开发，审核端=Codex 只读
"""
        (r / "HANDOFF.md").write_text(full2, encoding="utf-8")
        res3 = check(r)
        if not res3["ok"]:
            print(f"[SELF-TEST FAIL] 补齐绑定后仍不合格：{res3['missing']}")
            return 1

        print(f"[SELF-TEST OK] 缺项被正确识别：{len(res['missing'])} 项；"
              f"缺绑定信息→incomplete；补齐绑定→ok")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--task-id", default="", help="指定任务 ID，避免按 mtime 误选")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    root = Path(args.root).expanduser().resolve()
    r = check(root, args.task_id)

    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        print(f"检查根：{root}")
        print("-" * 56)
        if r["path"]:
            print(f"路径：{r['path']}")
            print(f"状态字段：{r.get('status_field')}")
            print(f"距上次更新：{r.get('age_hours')} 小时")
        print(f"结论：{r['message']}")
        print("-" * 56)
        print(f"状态行片段：{state_line(r)}")

    return r["exit"]


if __name__ == "__main__":
    sys.exit(main())
