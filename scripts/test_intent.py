#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""待分流意图与澄清答复自测（Rule-46 机器检查）。

覆盖两类已发生的隔离反例：
  P1-03A：口语/含糊/指代原话进入待分流后不得作为可执行项放行；独立已授权任务继续。
  P1-03B：收到/知道了/不知道/随便等非实质答复不得关闭必答口径问题；有效答案保留。

用法：
    python scripts/test_intent.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import relay  # noqa: E402
import task_guard  # noqa: E402
from protocol_lib import quality, state  # noqa: E402
ENV = {**os.environ, "CODEBUDDY_SAFE_DELETE_ENABLED": "0", "PYTHONUTF8": "1"}

FIXTURES = (
    ("engineering_vague", "现在一点保存就闪退，原来的记录得保住。"),
    ("research_vague", "这几个说法哪个靠谱？我想定明年的方案。"),
    ("design_vague", "这一页看着有点乱，给手机上的人用，月底要上。"),
    ("office_vague", "这两个账对不上，给总监开会时用，金额按已确认的，别动原件。"),
    ("analytics_vague", "这周掉得厉害，看看为啥，退款先别算。"),
    ("writing_vague", "这封信太硬了，给客户看，别承诺具体日期。"),
    ("project_vague", "下周评审，得让老板一眼看到卡在哪，采购没定的别写死。"),
    ("learning_vague", "这个式子我只会套，换一道题就不会了。"),
    ("english_vague", "The totals are off again. The board sees this Friday; leave the pending payments out."),
    ("code_mixed", "refund 先不算，表里要能一眼看到差额，原表别覆盖。"),
)


def cli(script, *args, cwd=None, stdin=None, timeout=45):
    return subprocess.run([sys.executable, "-B", "-X", "utf8", str(SCRIPTS / script), *map(str, args)],
                          cwd=str(cwd or ROOT), env=ENV, input=stdin, capture_output=True, text=True,
                          encoding="utf-8", timeout=timeout)


def expect(condition, message):
    if not condition:
        raise AssertionError(message)


def check_triage(base: Path):
    count = 0
    for key, phrase in FIXTURES:
        work = base / key
        work.mkdir()
        init = cli("task_guard.py", "--root", work, "--init", "test-intent", "--session-id", "fixture")
        expect(init.returncode == 0, f"{key} init 失败：" + init.stdout + init.stderr)
        submitted = cli("task_guard.py", "--root", work, "--submit", "--session-id", "fixture",
                        "--event-id", key, stdin=phrase)
        expect(submitted.returncode == 0, f"{key} submit 失败：" + submitted.stdout + submitted.stderr)
        event = json.loads(submitted.stdout)
        expect(event.get("kind") == "triage" and event.get("item_id"), f"{key} 未进入待分流：" + str(event))
        decision = task_guard.decision(work)
        expect(decision["decision"] != "CONTINUE", f"{key} 待分流被当成可执行：{decision}")
        expect(not decision.get("ready"), f"{key} ready 不应包含待分流：{decision}")
        expect(decision.get("triage") == [event["item_id"]] and decision.get("next") == "triage",
               f"{key} 未给出待分流下一步：{decision}")
        expect("不执行" in decision.get("reason", ""), f"{key} 缺少确认前不执行说明：{decision}")
        count += 1

    work = base / "controls"
    work.mkdir()
    expect(cli("task_guard.py", "--root", work, "--init", "test-intent", "--session-id", "fixture").returncode == 0,
           "对照 init 失败")
    for key, phrase, expected in (("status_only", "目前进度怎么样？", "status"), ("ack_only", "收到。", "context")):
        proc = cli("task_guard.py", "--root", work, "--submit", "--session-id", "fixture", "--event-id", key, stdin=phrase)
        event = json.loads(proc.stdout)
        expect(event.get("kind") == expected and event.get("item_id") is None,
               f"对照 {key} 分类错误：{event}")
        decision = task_guard.decision(work)
        expect(decision["decision"] == "WAIT" and "等待第一项输入" in decision.get("reason", ""),
               f"对照 {key} 不应生成可执行项：{decision}")
        count += 1

    # 混合输入：待分流项不阻塞独立已授权任务；解决后下一动作指向独立任务。
    mixed = base / "mixed"
    mixed.mkdir()
    cli("task_guard.py", "--root", mixed, "--init", "test-intent", "--session-id", "fixture")
    vague = json.loads(cli("task_guard.py", "--root", mixed, "--submit", "--session-id", "fixture",
                           "--event-id", "v1", stdin="这两个账对不上，先看看。").stdout)
    explicit = json.loads(cli("task_guard.py", "--root", mixed, "--submit", "--session-id", "fixture",
                              "--event-id", "e1", stdin="帮我生成对账表并核对差额，原表不要改。").stdout)
    expect(vague.get("kind") == "triage" and explicit.get("kind") == "task",
           f"混合输入分类错误：{vague.get('kind')} / {explicit.get('kind')}")
    decision = task_guard.decision(mixed)
    expect(decision["decision"] == "CONTINUE" and decision.get("next_id") == explicit["item_id"]
           and vague["item_id"] not in decision.get("ready", []) and vague["item_id"] in decision.get("triage", []),
           f"混合输入未保留独立任务并隔离待分流：{decision}")
    resolved = cli("task_guard.py", "--root", mixed, "--resolve", vague["item_id"], "--as", "context",
                   "--note", "用户随后给出明确对账任务，原话留作背景")
    expect(resolved.returncode == 0, "待分流转背景失败：" + resolved.stdout + resolved.stderr)
    decision = task_guard.decision(mixed)
    expect(decision["decision"] == "CONTINUE" and decision.get("next_id") == explicit["item_id"]
           and not decision.get("triage"), f"分流后状态错误：{decision}")
    count += 1
    return count


def check_clarify(base: Path):
    count = 0
    archive = base / "archive"
    work = base / "clarify-work"
    work.mkdir()
    (archive / "projects/fixture").mkdir(parents=True)
    (work / "TASK_FLOW.json").write_text(
        json.dumps({"mode": "full", "required": ["Q-01"], "task_id": "ambiguous", "session_id": "coordinator"}),
        encoding="utf-8")
    (work / "PENDING.md").write_text(
        "- [ ] Q-01 复核报表口径\n  - 验收判据：账期与对账原件口径一致\n  - 依赖：无\n  - 证据：\n", encoding="utf-8")
    project_base = relay.location(archive, "fixture", "ambiguous")
    plan = {
        "goal": "给审阅者能复算的账期报告", "producer": "workbuddy", "reviewer": "codex", "items": ["Q-01"],
        "artifacts": ["report.md"],
        "questions": [
            {"id": "period", "question": "是看11月还是12月？", "items": ["Q-01"], "why": "原件有两个月且使用者没选。"},
            {"id": "format", "question": "交付 Markdown 还是 CSV？", "items": ["Q-01"], "why": "输出格式影响可用性。"},
        ],
    }
    relay.quality_action(project_base, archive, "prepare", work, "codex", "coordinator", None, plan)
    before = task_guard.decision(work)
    expect(before["decision"] == "WAIT", "待答口径未阻塞：" + str(before))

    ack = cli("task_guard.py", "--root", work, "--submit", "--session-id", "coordinator", "--event-id", "ack-only",
              stdin="收到。")
    expect(json.loads(ack.stdout).get("kind") == "context", "确认语应仅记上下文")

    # 非实质答复逐个尝试，全部必须拒绝且不改变答案/待答状态。
    bad_answers = ("收到。", "知道了", "先做能做的", "我不知道", "嗯", "OK", "随便", "都行", "你定", "按上回那个", "是")
    for index, bad in enumerate(bad_answers):
        request = {"answers": [{"id": "period", "answer": bad, "source": f"用户消息 #{index + 2}"}]}
        try:
            relay.quality_action(project_base, archive, "clarify", work, "codex", "coordinator", None, request)
            raise AssertionError(f"非实质答复被接受：{bad!r}")
        except ValueError as exc:
            reason = str(exc)
        stored = quality.load(project_base)
        expect(stored["answers"] == {} and sorted(q["id"] for q in quality.unanswered(stored)) == ["format", "period"],
               f"拒绝 {bad!r} 后待答状态被改写：{stored['answers']}")
        expect(task_guard.decision(work)["decision"] == "WAIT", f"拒绝 {bad!r} 后决策不再是 WAIT")
        if bad == "按上回那个":
            expect("指代未展开" in reason, "指代答复拒绝原因不明确：" + reason)
        if bad == "收到。":
            expect("确认" in reason, "确认语拒绝原因不明确：" + reason)
    count += 1

    # 部分有效：先确认一个口径，其他仍待答；随后无效答复不抹掉已确认项。
    first = {"answers": [{"id": "period", "answer": "12月", "source": "用户消息 #20：看 12 月"}]}
    relay.quality_action(project_base, archive, "clarify", work, "codex", "coordinator", None, first)
    stored = quality.load(project_base)
    expect(stored["answers"].get("period", {}).get("answer") == "12月"
           and [q["id"] for q in quality.unanswered(stored)] == ["format"], "首个有效答案未保留或仍问已答项")
    try:
        relay.quality_action(project_base, archive, "clarify", work, "codex", "coordinator", None,
                             {"answers": [{"id": "format", "answer": "收到。", "source": "用户消息 #21"}]})
        raise AssertionError("第二个非实质答复被接受")
    except ValueError:
        pass
    stored = quality.load(project_base)
    expect(stored["answers"].get("period", {}).get("answer") == "12月"
           and [q["id"] for q in quality.unanswered(stored)] == ["format"], "无效答复改动了既有已答项")
    count += 1

    # 全部补齐后才进入可执行/继续。
    second = {"answers": [{"id": "format", "answer": "Markdown", "source": "用户消息 #22：Markdown"}]}
    relay.quality_action(project_base, archive, "clarify", work, "codex", "coordinator", None, second)
    stored = quality.load(project_base)
    expect(not quality.unanswered(stored) and task_guard.decision(work)["decision"] == "CONTINUE",
           "有效答复补齐后仍被阻塞：" + str(quality.unanswered(stored)))
    count += 1
    return count


def self_test():
    with tempfile.TemporaryDirectory(prefix="erp-intent-") as td:
        base = Path(td).resolve()
        count = check_triage(base) + check_clarify(base)
    print(f"[PASS] 待分流与澄清答复自测 {count}/{count} 通过：待分流不获执行、确认/不知道/指代不关闭问题、有效答案保留")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.parse_args()
    try:
        raise SystemExit(self_test())
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 待分流/澄清自测失败：{type(exc).__name__}: {exc}")
        raise SystemExit(1)
