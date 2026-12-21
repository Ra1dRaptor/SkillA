#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会话日志：记录与检查「每一轮是否真的执行了规则」。

解决的问题：同一窗口换模型时，有的模型遵守规则、有的老忘，行为不一致。
把「遵守」变成文件里的记录，就可以用数据判定，而不是凭印象。

用法：
    python session_log.py --root <项目> --tail 20        # 看最近 20 条
    python session_log.py --root <项目> --gap-check 6     # 最近 6 小时有无断档
    python session_log.py --root <项目> --stats           # 按模型统计
    python session_log.py --root <项目> --append "时间|模型|skill|HANDOFF|档位|动作"
    python session_log.py --self-test

日志文件：<项目>/SESSION_LOG.md
"""

import argparse
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

LOG_NAME = "SESSION_LOG.md"
HEADER = """# 会话日志

> 每次回复结束追加一行。六列：时间 | 模型 | skill 版本 | HANDOFF 状态 | 档位 | 本次动作
> 用途：换模型时判断上一轮是谁、做了什么、有没有断档。

| 时间 | 模型 | skill | HANDOFF | 档位 | 动作 |
|---|---|---|---|---|---|
"""

ROW_RE = re.compile(
    r"^\|\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|"
    r"\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]*?)\s*(?:\|\s*([^|]*?)\s*)?\|"
)
# 第 7 列为可选「任务/会话标识」：宿主能提供时写入，用于把不同任务的行分开统计。
# 旧日志只有 6 列 → task 记为 (未标)，报告里只能声明「观测范围」，不能定位换窗。


def ensure_log(root: Path) -> Path:
    p = root / LOG_NAME
    if not p.exists():
        p.write_text(HEADER, encoding="utf-8", newline="\n")
    return p


def parse(root: Path) -> list:
    # 读路径绝不创建文件（审核 F08：--tail 在空目录会产生副作用）
    p = root / LOG_NAME
    if not p.exists():
        return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        m = ROW_RE.match(line)
        if not m:
            continue
        ts_s, model, skill, handoff, level, action, task = m.groups()
        try:
            ts = datetime.strptime(ts_s, "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        rows.append({
            "time": ts,
            "model": model.strip(),
            "skill": skill.strip(),
            "handoff": handoff.strip(),
            "level": level.strip(),
            "action": action.strip(),
            "task": (task or "").strip() or "(未标)",
        })
    rows.sort(key=lambda r: r["time"])
    return rows


def cmd_tail(root: Path, n: int) -> int:
    rows = parse(root)
    if not rows:
        print("日志为空。若本次涉及文件改动，说明没记录——先补。")
        return 2
    print(f"最近 {min(n, len(rows))} 条（共 {len(rows)}）：")
    print("-" * 90)
    for r in rows[-n:]:
        print(f"{r['time']:%m-%d %H:%M}  {r['model']:<12} v{r['skill']:<7} {r['handoff']:<12} {r['level']:<4} {r['action']}")
    return 0


def cmd_gap_check(root: Path, hours: float) -> int:
    """检查最近 N 小时内的记录连续性。"""
    rows = parse(root)
    if not rows:
        print("日志为空：最近这段时间没有任何记录，判定为断档。")
        return 1

    now = datetime.now()
    cutoff = now - timedelta(hours=hours)
    recent = [r for r in rows if r["time"] >= cutoff]

    if not recent:
        last = rows[-1]["time"]
        print(f"最近 {hours} 小时无记录。最后一条在 {last:%Y-%m-%d %H:%M}"
              f"（{(now - last).total_seconds() / 3600:.1f} 小时前）")
        print("判定：断档。断档期间的工作没有留下记录。")
        return 1

    # 相邻间隔
    gaps = []
    for a, b in zip(recent, recent[1:]):
        delta_h = (b["time"] - a["time"]).total_seconds() / 3600
        if delta_h > 2.0:
            gaps.append((a["time"], b["time"], delta_h))

    print(f"最近 {hours} 小时：{len(recent)} 条记录")
    print(f"首条 {recent[0]['time']:%m-%d %H:%M}  末条 {recent[-1]['time']:%m-%d %H:%M}")

    if gaps:
        print(f"\n发现 {len(gaps)} 处间隔 >2 小时：")
        for a, b, h in gaps:
            print(f"  {a:%m-%d %H:%M} → {b:%m-%d %H:%M}  空档 {h:.1f} 小时")
        print("\n判定：存在断档，空档区间的工作未被记录。")
        return 1

    print("判定：连续，无断档。")
    return 0


def cmd_stats(root: Path) -> int:
    rows = parse(root)
    if not rows:
        print("日志为空。")
        return 2

    by_model = defaultdict(list)
    for r in rows:
        by_model[r["model"]].append(r)

    print(f"总记录 {len(rows)} 条，跨 {len(by_model)} 个模型")
    print("-" * 90)
    print(f"{'模型':<14} {'条数':>6} {'首次':>12} {'末次':>12} {'最大间隔(h)':>12}")
    for model, rs in sorted(by_model.items(), key=lambda kv: -len(kv[1])):
        gaps = [(b["time"] - a["time"]).total_seconds() / 3600
                for a, b in zip(rs, rs[1:])]
        max_gap = max(gaps) if gaps else 0.0
        print(f"{model:<14} {len(rs):>6} {rs[0]['time']:%m-%d %H:%M} {rs[-1]['time']:%m-%d %H:%M} {max_gap:>12.1f}")

    print("\n最大间隔越大，说明该模型在长任务里越容易断。")
    return 0


def cmd_append(root: Path, payload: str) -> int:
    parts = [x.strip() for x in payload.split("|")]
    if len(parts) != 6:
        print("格式错误：需要 6 段，用 | 分隔：时间|模型|skill|HANDOFF|档位|动作")
        return 2
    ts_s, model, skill, handoff, level, action = parts
    # 时间容错：支持 HH:MM / MM-DD HH:MM / YYYY-MM-DD HH:MM
    if re.fullmatch(r"\d{2}:\d{2}", ts_s):
        ts_s = datetime.now().strftime("%Y-%m-%d ") + ts_s
    elif re.fullmatch(r"\d{2}-\d{2} \d{2}:\d{2}", ts_s):
        ts_s = datetime.now().strftime("%Y-") + ts_s
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", ts_s):
        print(f"时间格式无法识别：{ts_s}（需要 HH:MM / MM-DD HH:MM / YYYY-MM-DD HH:MM）")
        return 2
    p = ensure_log(root)
    with p.open("a", encoding="utf-8", newline="\n") as f:
        f.write(f"| {ts_s} | {model} | {skill} | {handoff} | {level} | {action} |\n")
    print(f"已追加：{ts_s} | {model} | {action}")
    return 0


def self_test() -> int:
    """阴性对照：造一个断档日志，必须检出。"""
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        p = ensure_log(root)
        # 造两条间隔 10 小时的记录（今天早些时候）
        now = datetime.now()
        a = now - timedelta(hours=10)
        b = a + timedelta(hours=10)
        with p.open("a", encoding="utf-8") as f:
            f.write(f"| {a:%Y-%m-%d %H:%M} | M1 | 1.8.0 | 已读 | L2 | x |\n")
            f.write(f"| {b:%Y-%m-%d %H:%M} | M2 | 1.8.0 | 已读 | L2 | y |\n")
        rows = parse(root)
        if len(rows) != 2:
            print(f"[SELF-TEST FAIL] 解析失败，只读到 {len(rows)} 条")
            return 1
        gaps = [(y["time"] - x["time"]).total_seconds() / 3600 for x, y in zip(rows, rows[1:])]
        if not gaps or max(gaps) < 9:
            print("[SELF-TEST FAIL] 未识别出 10 小时断档")
            return 1
        # —— S07 阴性对照：A→B→A 必须报两次转变 ——
        root2 = root / "v"
        root2.mkdir()
        px = ensure_log(root2)
        with px.open("a", encoding="utf-8") as f:
            f.write("| 2026-12-09 01:00 | M1 | 3.1.0 | 无 | L2 | x | T1 |\n")
            f.write("| 2026-12-09 01:10 | M1 | 3.2.0 | 无 | L2 | 升级 | T1 |\n")
            f.write("| 2026-12-09 01:20 | M1 | 3.1.0 | 无 | L2 | 回退 | T1 |\n")
        r2 = parse(root2)
        if len(r2) != 3 or r2[0]["task"] != "T1":
            print(f"[SELF-TEST FAIL] 第 7 列任务未解析：{[(x['skill'], x['task']) for x in r2]}")
            return 1
        trans = 0
        prev = None
        for x in r2:
            if prev is not None and x["skill"] != prev:
                trans += 1
            prev = x["skill"]
        if trans != 2:
            print(f"[SELF-TEST FAIL] A→B→A 应报 2 次转变，实际 {trans}")
            return 1

        # —— S07：两个任务各自稳定，不得合并判为「同窗漂移」 ——
        root3 = root / "v2"
        root3.mkdir()
        p3 = ensure_log(root3)
        with p3.open("a", encoding="utf-8") as f:
            f.write("| 2026-12-09 02:00 | M1 | 3.3.0 | 无 | L2 | x | A |\n")
            f.write("| 2026-12-09 02:05 | M2 | 3.4.0 | 无 | L2 | y | B |\n")
        r3 = parse(root3)
        grouped = defaultdict(list)
        for x in r3:
            grouped[x["task"]].append(x["skill"])
        if set(map(tuple, grouped.values())) != {("3.3.0",), ("3.4.0",)}:
            print(f"[SELF-TEST FAIL] 跨任务被误合并：{dict(grouped)}")
            return 1

        print("[SELF-TEST OK] 10 小时断档被正确识别；A→B→A 报 2 次转变；"
              "跨任务不误判同窗")
    return 0


def cmd_versions(root: Path) -> int:
    """报告 skill 版本在本窗口内的**每一次转变**，按任务分组。

    为什么要重写（Codex S07）：
        旧版只列「每个版本首次出现」，A→B→A 只报 A、B 两个版本，两次变更被压成一次，
        换窗与回退都看不见。不同任务各自合法的两条日志也会被误判为同窗漂移。

    现在的判据：
        · 每次「上一行版本 ≠ 本行版本」记一次转变（含回退）
        · 按 task 分组，跨任务不合并
        · 旧日志无 task 列 → 单组 (未标)，报告只能声明「观测范围」而不是「同一窗口」
    """
    rows = parse(root)
    if not rows:
        print("无记录")
        return 2

    groups = defaultdict(list)
    for i, r in enumerate(rows, 1):
        groups[r["task"]].append((i, r))

    total_changes = 0
    multi_task = len(groups) > 1
    print(f"共 {len(rows)} 条记录，{len(groups)} 个任务标识")
    print()

    for task, items in groups.items():
        versions, changes = [], []
        prev = None
        for i, r in items:
            v = (r.get("skill") or "").strip() or "(未记)"
            if v not in versions:
                versions.append(v)
            if prev is not None and v != prev[0]:
                changes.append({"round": i, "time": r["time"].strftime("%m-%d %H:%M"),
                                "from": prev[0], "to": v, "model": r["model"],
                                "approved": ("批准" in r["action"]) or ("同意" in r["action"])})
            prev = (v, i)
        total_changes += len(changes)

        print(f"[任务] {task}")
        print(f"  记录 {len(items)} 条｜版本 {len(versions)} 个：{', '.join(versions)}")
        if changes:
            print(f"  版本转变 {len(changes)} 次：")
            for c in changes:
                ap = "（action 内含批准字样）" if c["approved"] else "（未见批准字样）"
                print(f"    第 {c['round']} 轮 {c['time']}  {c['from']} → {c['to']}  "
                      f"{c['model']}{ap}")
        else:
            print("  版本转变 0 次")
        if task == "(未标)":
            print("  注意：该组无任务标识，只能说明「观测到的范围」，"
                  "不能断言这些轮次属于同一窗口。")
        print()

    if total_changes:
        print("判定：本窗口内规则发生过变化 —— 每次变化都必须在当轮回复里声明"
              "「规则 vX → vY」，否则前后轮次按不同规则执行，用户无法解释行为差异"
              "（见 cross-model-standard §5.5）。")
    elif multi_task:
        print("判定：无转变；各任务版本各自稳定。")
    else:
        print("判定：无转变，规则版本全程一致。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    ap.add_argument("--tail", type=int, default=0)
    ap.add_argument("--gap-check", type=float, default=0)
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--versions", action="store_true")
    ap.add_argument("--append", default="")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    root = Path(args.root).expanduser().resolve()
    if not root.exists():
        print(f"[FAIL] 目录不存在：{root}")
        return 2

    if args.append:
        return cmd_append(root, args.append)
    if args.stats:
        return cmd_stats(root)
    if args.versions:
        return cmd_versions(root)
    if args.gap_check:
        return cmd_gap_check(root, args.gap_check)
    if args.tail:
        return cmd_tail(root, args.tail)

    # 默认：最近 10 条
    return cmd_tail(root, 10)


if __name__ == "__main__":
    sys.exit(main())
