#!/usr/bin/env python3
"""Report lexical density and, for the installed skill, the executable rule register.

Use --file to inspect wording on its own. Use prepack_check.py --release for the release gate.
"""

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

HARD = ("必须", "不得", "禁止", "一律", "只能", "严禁", "不许", "不允许", "绝不")
MACH = ("scripts/", "检查器", "回执", "哈希", "sha", "check_", "accept.py",
        "可复算", "验收器", "判据", "门禁", "机器")
THEMES = ("归档", "验收", "证据", "自检", "HOLD", "停止", "收尾", "待办池", "续跑", "常驻")


def audit(text: str) -> dict:
    # 跳过 YAML frontmatter：那是元数据（description/version/license），不是模型要遵守的规则
    raw = text.splitlines()
    start = 0
    if raw and raw[0].strip() == "---":
        for k in range(1, len(raw)):
            if raw[k].strip() == "---":
                start = k + 1
                break
    lines = [(i + 1, l) for i, l in enumerate(raw[start:], start) if l.strip()]
    hard_lines = [(i, l) for i, l in lines if any(k in l for k in HARD)]
    mach_ids = {i for i, l in lines if any(k in l for k in MACH)}
    machine = [(i, l) for i, l in hard_lines if i in mach_ids]
    manual = [(i, l) for i, l in hard_lines if i not in mach_ids]

    widths = [(len(l), i) for i, l in lines]
    widest = max(widths) if widths else (0, 0)

    # 章节密度
    sec, dens = None, {}
    for i, l in lines:
        if l.startswith("## "):
            sec = l.strip("# ").strip()
            dens.setdefault(sec, [0, 0])
        if sec:
            dens[sec][1] += 1
            if any(k in l for k in HARD):
                dens[sec][0] += 1

    theme = {k: sum(1 for _, l in lines if k in l) for k in THEMES}

    return {
        "lines": len(lines),
        "chars": sum(len(l) for _, l in lines),
        "hard_words": sum(sum(l.count(k) for k in HARD) for _, l in lines),
        "hard_lines": len(hard_lines),
        "machine_lines": len(machine),
        "manual_lines": len(manual),
        "machine_ratio": round(len(machine) / max(1, len(hard_lines)), 3),
        "widest": {"chars": widest[0], "line": widest[1]},
        "over_200": [i for w, i in widths if w > 200],
        "densest": sorted(((h, t, s) for s, (h, t) in dens.items()), reverse=True)[:5],
        "themes": {k: v for k, v in sorted(theme.items(), key=lambda kv: -kv[1]) if v},
        "manual_items": [{"line": i, "text": l[:90]} for i, l in manual],
    }


def cmd_self_test() -> int:
    good = "## A\n- 必须做 X（scripts/x.py 检查）\n- 不得做 Y\n"
    rep = audit(good)
    bad = []
    if rep["hard_lines"] != 2:
        bad.append(f"硬要求行应 2，实际 {rep['hard_lines']}")
    if rep["machine_lines"] != 1:
        bad.append(f"有判据行应 1，实际 {rep['machine_lines']}")
    if rep["manual_lines"] != 1:
        bad.append(f"无判据行应 1，实际 {rep['manual_lines']}")
    if rep["machine_ratio"] != 0.5:
        bad.append(f"比例应 0.5，实际 {rep['machine_ratio']}")

    # 长行检测
    long_text = "- 必须" + "字" * 300 + "\n"
    if not audit(long_text)["over_200"]:
        bad.append("超长行未检出")

    # 空输入不崩
    e = audit("")
    if e["lines"] != 0 or e["widest"]["chars"] != 0:
        bad.append(f"空输入异常：{e['lines']}/{e['widest']}")
    if bad:
        for b in bad:
            print(f"[FAIL] {b}")
        return 1
    print("[PASS] 规则审计自测：硬要求分类 / 有判据比例 / 长行检出 / 空输入 全过")
    return 0


def render(rep):
    print(f"正文 {rep['lines']} 非空行，硬要求词命中 {rep['hard_lines']} 行，机器相关词共现 {rep['machine_lines']} 行。")
    print(f"文字共现比例 {rep['machine_ratio']:.0%}，最长行 {rep['widest']['chars']} 字符。")
    print("规则、验证者及正反判据见 templates/rule-register.json。现场遵守性用独立试验衡量。")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="规则文字共现统计")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--file", default="")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--max-manual", type=int, default=0,
                    help="未命中机器词的行数上限；超过则返回 1")
    ap.add_argument("--max-width", type=int, default=300,
                    help="单行字符上限；超过则返回 1")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args(argv)

    if a.self_test:
        return cmd_self_test()

    p = Path(a.file) if a.file else Path(a.root) / "SKILL.md"
    if not p.exists():
        print(f"[UNVERIFIABLE] 找不到 {p}")
        return 2
    rep = audit(p.read_text(encoding="utf-8"))
    rep["metric_kind"]="lexical_cooccurrence_only"

    if not a.file:
        from prepack_check import rule_metrics
        try:
            rep["rule_register"]=rule_metrics(Path(a.root))
        except (OSError,ValueError,TypeError,KeyError,AttributeError) as exc:
            rep["rule_register_error"]=str(exc)
    if a.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        render(rep)
        if "rule_register" in rep:
            register=rep["rule_register"]
            print(f"规则台账 {register['counts']}，machine 占比 {register['machine_share']:.2%}")
        elif "rule_register_error" in rep:
            print("规则台账待核 "+rep["rule_register_error"])

    bad = []
    if a.max_manual and rep["manual_lines"] > a.max_manual:
        bad.append(f"无判据硬要求 {rep['manual_lines']} > 上限 {a.max_manual}")
    if a.max_width and rep["widest"]["chars"] > a.max_width:
        bad.append(f"最长行 {rep['widest']['chars']} > 上限 {a.max_width}")
    if bad:
        print("\n[FAIL] " + "；".join(bad))
        return 1
    return 2 if "rule_register_error" in rep else 0


if __name__ == "__main__":
    sys.exit(main())
