#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键体检：把 skill 的 6 个检查串起来，输出一段结论。

解决的问题：检查分散在 6 个脚本里，实际没人会每次跑 6 次。

用法：
    python health_check.py --project <项目目录>
    python health_check.py --project <项目目录> --skill <skill目录>
    python health_check.py --self-test

检查项：
  1. skill 结构（prepack_check）      ← 版本/引用/路由/章节/换行
  2. 交接文件（check_handoff）        ← HANDOFF 存在/完整/新鲜
  3. 会话日志（session_log）          ← 最近 6 小时有无断档
  4. 项目状态（project_status）        ← 版本线/未完成项/归档滞后
  5. 桌面卫生（check_hygiene）        ← 桌面遗留与归档分裂
  6. 归档校验（check_archive）        ← 仅当项目有 tasks/ 时

退出码：
  0 = 全过（可含 WARN）
  1 = 有 FAIL
  2 = 参数或环境错误
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent


def run(script: str, args: list, timeout: int = 120) -> tuple:
    """跑一个检查脚本，返回 (退出码, 输出文本)。"""
    cmd = [sys.executable, str(SCRIPT_DIR / script)] + args
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"超时（>{timeout}s）"
    except Exception as e:
        return 125, f"执行失败：{e}"


def first_line_with(text: str, keys: tuple) -> str:
    for line in text.splitlines():
        if any(k in line for k in keys):
            return line.strip()
    return ""


def check_all(project: Path, skill: Path) -> list:
    results = []

    # 1 skill 结构
    code, out = run("prepack_check.py", ["--root", str(skill)])
    results.append({
        "name": "skill 结构",
        "required": True,
        "level": "PASS" if code == 0 else "FAIL",
        "detail": "结构与规则台账检查通过" if code == 0 else first_line_with(out, ("[FAIL]", "不合格")),
        "hint": "" if code == 0 else "跑 prepack_check.py 看完整输出",
    })

    # 1.5 可交付性（S30：能不能给别人用，必须可机械判定）
    code_p, out_p = run("check_portable.py", ["--root", str(skill)])
    results.append({
        "name": "可交付性",
        "required": True,
        "level": "PASS" if code_p == 0 else ("UNVERIFIABLE" if code_p == 2 else "FAIL"),
        "detail": "七项检查全过（可分发）" if code_p == 0 else first_line_with(out_p, ("[FAIL]", "总状态")),
        "hint": "" if code_p == 0 else "跑 check_portable.py 看逐项原因",
    })

    # 2 交接文件
    code, out = run("check_handoff.py", ["--root", str(project)])
    if code == 0:
        lvl, det = "PASS", first_line_with(out, ("结论：",))
    elif code == 2:
        # S22：缺必要输入 = 不可判定，不是「检查失败」。
        # 报 FAIL 会把「没东西可查」和「查了不通过」混成一件事，用户无法区分该补材料还是该修问题。
        lvl, det = "UNVERIFIABLE", "HANDOFF 不存在（缺输入，无法判定）"
    else:
        lvl, det = "WARN", first_line_with(out, ("结论：",))
    results.append({
        "name": "交接文件",
        "required": True,
        "level": lvl,
        "detail": det.replace("结论：", ""),
        "hint": "本次若涉及改文件，先建 HANDOFF" if lvl == "UNVERIFIABLE" else "",
    })

    # 3 会话日志
    code, out = run("session_log.py", ["--root", str(project), "--gap-check", "6"])
    if code == 0:
        lvl, det = "PASS", "最近 6 小时连续"
    elif code == 1:
        lvl, det = "WARN", first_line_with(out, ("判定：", "无记录", "空档"))
    else:
        lvl, det = "WARN", "日志为空或不可读"
    results.append({
        "name": "会话日志",
        "required": False,
        "level": lvl,
        "detail": det.replace("判定：", ""),
        "hint": "断档期间的工作没有记录" if lvl == "WARN" else "",
    })

    # 4 项目状态
    if (project / "tasks").exists():
        code, out = run("project_status.py", ["--root", str(project)])
        lvl = "PASS" if code == 0 else "WARN"
        detail = "无异常" if code == 0 else first_line_with(out, ("⚠",))
        results.append({
            "name": "项目状态",
            "required": False,
            "level": lvl,
            "detail": detail,
            "hint": "跑 project_status.py 看完整简报" if lvl != "PASS" else "",
        })
    else:
        results.append({"name": "项目状态", "level": "SKIP", "detail": "无 tasks/ 目录", "hint": ""})

    # 5 桌面卫生
    code, out = run("check_hygiene.py", [])
    lvl = "PASS" if code == 0 else "WARN"
    results.append({
        "name": "桌面卫生",
        "required": False,
        "level": lvl,
        "detail": first_line_with(out, ("→",)) or ("无遗留" if code == 0 else "有告警"),
        "hint": "",
    })

    # 6 归档校验（有 tasks/ 才跑）
    if (project / "tasks").exists():
        code, out = run("check_archive.py", ["--root", str(project)])
        # 必查项：0=已证 / 1=已证伪 / 2=无法判定 / 其他=执行异常
        if code == 0:
            lvl, det = "PASS", "已证"
        elif code == 1:
            lvl, det = "FAIL", "已证伪（哈希/条目/必备文件不符）"
        elif code == 2:
            lvl, det = "UNVERIFIABLE", "无法判定（缺锚或不可达）"
        else:
            lvl, det = "FAIL", f"检查器执行失败（exit={code}）"
        results.append({
            "name": "归档校验",
            "required": True,
            "level": lvl,
            "detail": det,
            "hint": "跑 check_archive.py 看完整输出" if lvl != "PASS" else "",
        })

    return results


def normalize(results: list) -> list:
    """把各项统一成 {item, applied, status, reason, evidence}。

    S22 要求「统一命令行文本、JSON 和退出码，每项列 applied、status、reason 和证据」。
    这里做一次归一，文本与 JSON 都从同一份规范记录渲染，避免两种输出各说各话。
    """
    out = []
    for r in results:
        lvl = r.get("level", "UNVERIFIABLE")
        applied = bool(r.get("required", False))
        # E2：审核反例——必检项 WARN（如交接明显缺字段）被映射为 PASS，总体仍 PASS/exit 0。
        # 必检项不允许「告警但通过」：WARN 对必检项等于「未知」，必须向上传递。
        if lvl == "WARN":
            status = "UNVERIFIABLE" if applied else "PASS"
        else:
            status = {"PASS": "PASS", "FAIL": "FAIL",
                      "SKIP": "UNVERIFIABLE", "UNVERIFIABLE": "UNVERIFIABLE"}.get(lvl, "UNVERIFIABLE")
        out.append({
            "item": r.get("name", "?"),
            "applied": bool(r.get("required", False)),
            "level": lvl,
            "status": status,
            "reason": r.get("detail", ""),
            "evidence": r.get("hint", "") or "无附加证据",
        })
    return out


def overall_status(recs: list) -> str:
    if any(r["status"] == "FAIL" for r in recs):
        return "FAIL"
    if any(r["status"] == "UNVERIFIABLE" for r in recs if r["applied"]):
        return "UNVERIFIABLE"
    return "PASS"


def render(results: list) -> tuple:
    lines = ["═══ 体检报告 ═══", ""]
    fails, warns, unverified = [], [], []

    # S22：分类必须与 normalize() 同口径，否则文本与 JSON 会给出相反结论。
    # 旧版把「必查项 WARN」算成不合格，而 JSON 分支把它算 PASS —— 同一份结果两种结论。
    for rec in normalize(results):
        r = next(x for x in results if x.get("name") == rec["item"])
        tag = "必查" if rec["applied"] else "可选"
        lines.append(f"[{rec['level']:<12}] {rec['item']:<8} ({tag}) {rec['reason']}")
        if r.get("hint"):
            lines.append(f"                       → {r['hint']}")
        if rec["status"] == "FAIL":
            fails.append(rec["item"])
        elif rec["status"] == "UNVERIFIABLE" and rec["applied"]:
            unverified.append(rec["item"])
        elif rec["level"] == "WARN":
            warns.append(rec["item"]) 

    lines.append("")
    lines.append("─" * 56)

    if fails:
        lines.append(f"结论：{len(fails)} 项必查不合格（{', '.join(fails)}），不得出包/继续")
    elif unverified:
        lines.append(f"结论：{len(unverified)} 项必查无法判定（{', '.join(unverified)}），不得视为通过")
    elif warns:
        lines.append(f"结论：必查项全过，{len(warns)} 项可选告警（{', '.join(warns)}）")
    else:
        lines.append("结论：全部通过")

    return "\n".join(lines), fails, warns, unverified


def self_test() -> int:
    """阴性对照：造一个空项目，HANDOFF 必须报 FAIL。"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        proj = Path(td)
        skill = SCRIPT_DIR.parent
        code, out = run("check_handoff.py", ["--root", str(proj)])
        if code != 2:
            print(f"[SELF-TEST FAIL] 空项目的 HANDOFF 检查返回 {code}，预期 2")
            return 1
        # S22 阴性对照：三种输入 × 两种输出，状态必须一致
        cases = {}

        # 输入 1：空目录（缺 HANDOFF）
        recs1 = normalize(check_all(proj, skill))
        cases["空目录"] = (overall_status(recs1), [r["status"] for r in recs1])

        # 输入 2：缺归档根（hygiene 视角，用脚本自身退出码）
        # 输入 3：正常输入下 prepack 必须 PASS（skill 自身是有效样本）
        code_pp, _ = run("prepack_check.py", ["--root", str(skill)])
        if code_pp != 0:
            print("[SELF-TEST FAIL] 有效 skill 上 prepack 未通过，体检器基准样本不可信")
            return 1

        s, _ = cases["空目录"]
        if s != "UNVERIFIABLE":
            print(f"[SELF-TEST FAIL] 空目录应判 UNVERIFIABLE，实际 {s}")
            return 1
        # 文本分支与 JSON 分支必须给出同一总状态
        text, fails, warns, unv = render(check_all(proj, skill))
        text_status = "FAIL" if fails else ("UNVERIFIABLE" if unv else "PASS")
        if text_status != s:
            print(f"[SELF-TEST FAIL] 文本判 {text_status}／规范记录判 {s}，两种输出分裂")
            return 1

        print("[SELF-TEST OK] 空项目被正确识别为缺少 HANDOFF；"
              "缺输入判 UNVERIFIABLE（非 FAIL）；文本与 JSON 总状态一致")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default=".")
    ap.add_argument("--skill", default=str(SCRIPT_DIR.parent))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    project = Path(args.project).expanduser().resolve()
    skill = Path(args.skill).expanduser().resolve()

    if not project.exists():
        print(f"[FAIL] 项目目录不存在：{project}")
        return 2
    if not (skill / "SKILL.md").exists():
        print(f"[FAIL] skill 目录无效：{skill}")
        return 2

    results = check_all(project, skill)

    # S22：文本、JSON、退出码必须同源。三者都从 normalize() 的规范记录派生，
    # 否则「文本说无法判定、JSON 说失败」这种分裂会让用户无法判断该补材料还是该修问题。
    recs = normalize(results)
    overall = overall_status(recs)
    exit_code = {"PASS": 0, "FAIL": 1, "UNVERIFIABLE": 2}[overall]

    if args.json:
        print(json.dumps({"status": overall, "exit": exit_code, "items": recs},
                         ensure_ascii=False, indent=2))
        return exit_code

    text, fails, warns, unverified = render(results)
    print(text)
    print(f"总状态：{overall}（退出码 {exit_code}）")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
