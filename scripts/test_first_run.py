#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新用户首次启动端到端自测（Rule-45 机器检查）。

从空白用户目录出发：初始化共同归档与首个项目 -> 工作台 status / 实际 HTTP 启动
-> 建立第一个任务 -> publish 出第一张票据 -> 另一工作区 claim 同一票据。
同时覆盖未初始化、非法/大小写别名、文件占位冲突与只读目录（POSIX）拒绝。

用法：
    python scripts/test_first_run.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
ENV = {**os.environ, "CODEBUDDY_SAFE_DELETE_ENABLED": "0", "PYTHONUTF8": "1"}


def run(script, *args, cwd=None, timeout=45):
    proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(SCRIPTS / script), *map(str, args)],
                          cwd=str(cwd or ROOT), env=ENV, capture_output=True, text=True,
                          encoding="utf-8", timeout=timeout)
    return proc


def expect(condition, message):
    if not condition:
        raise AssertionError(message)


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http_json(url, timeout=4):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read(4 * 1024 * 1024).decode("utf-8"))


def wait_http(url, deadline=10.0):
    end = time.monotonic() + deadline
    error = None
    while time.monotonic() < end:
        try:
            return http_json(url)
        except Exception as exc:  # noqa: BLE001 - poll a fresh local listener
            error = exc
            time.sleep(0.1)
    raise AssertionError(f"工作台 HTTP 未就绪：{url} ({error})")


def main_self_test():
    count = 0
    with tempfile.TemporaryDirectory(prefix="erp-first-run-") as td:
        base = Path(td).resolve()
        archive = base / "shared-archive"
        home = base / "new-user-home"
        home.mkdir()

        # 1) 空白归档未初始化：status 给出可执行指引而不是无法理解的失败
        before = run("workbench.py", "--archive-root", archive, "status", cwd=home)
        expect(before.returncode == 1 and "init --project" in before.stdout and "尚未初始化" in before.stdout,
               "空白归档未提示初始化命令：" + before.stdout + before.stderr)
        count += 1
        expect(not archive.exists(), "失败的 status 不应创建目录")

        # 2) 显式 init 只建目录，可重复执行且不覆盖已有文件
        made = run("workbench.py", "--archive-root", archive, "init", "--project", "demo", cwd=home)
        expect(made.returncode == 0, "init 失败：" + made.stdout + made.stderr)
        receipt = json.loads(made.stdout)
        expect(receipt["initialized"] is True and receipt["project"] == "demo"
               and (archive / "projects/demo/handoffs").is_dir()
               and (archive / "projects/demo/tasks").is_dir(), "init 目录结构不符：" + made.stdout)
        count += 1
        marker = archive / "projects/demo/keep.txt"
        marker.write_text("keep\n", encoding="utf-8")
        again = run("workbench.py", "--archive-root", archive, "init", "--project", "demo", cwd=home)
        expect(again.returncode == 0 and json.loads(again.stdout)["created"] == []
               and marker.read_text("utf-8") == "keep\n", "重复 init 非幂等或改动已有内容")
        count += 1

        # 3) 负例：大小写别名、越界项目名、文件占位冲突、POSIX 只读根
        project_names = set(os.listdir(archive / "projects"))
        for bad in ("Demo", "../demo", "demo name", "CON"):
            proc = run("workbench.py", "--archive-root", archive, "init", "--project", bad, cwd=home)
            expect(proc.returncode == 1, f"非法项目名 {bad!r} 未拒绝：" + proc.stdout)
            expect(set(os.listdir(archive / "projects")) == project_names, f"非法项目名创建了目录 {bad}")
        blocked = base / "blocked-archive"
        blocked.mkdir()
        (blocked / "projects").write_text("keep", encoding="utf-8")
        proc = run("workbench.py", "--archive-root", blocked, "init", "--project", "demo", cwd=home)
        expect(proc.returncode == 1 and (blocked / "projects").read_text("utf-8") == "keep",
               "文件占用时 init 未拒绝或覆盖了文件")
        count += 1
        if os.name != "nt":
            readonly = base / "readonly-archive"
            readonly.mkdir()
            readonly.chmod(0o555)
            try:
                proc = run("workbench.py", "--archive-root", readonly, "init", "--project", "demo", cwd=home)
                expect(proc.returncode == 1 and not (readonly / "projects").exists(), "只读归档根未被拒绝")
            finally:
                readonly.chmod(0o755)
            count += 1

        # 4) 初始化后 status 成功返回空任务列表
        listed = run("workbench.py", "--archive-root", archive, "status", cwd=home)
        expect(listed.returncode == 0 and json.loads(listed.stdout)["tasks"] == [],
               "初始化后 status 不是空列表：" + listed.stdout)
        count += 1

        # 5) 实际启动工作台 HTTP 服务（serve 可被测试进程控制），核 health 与任务列表
        port = free_port()
        server = subprocess.Popen([sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "workbench.py"),
                                   "--archive-root", str(archive), "serve", "--port", str(port), "--no-browser"],
                                  cwd=str(home), env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                  text=True, encoding="utf-8")
        try:
            health = wait_http(f"http://127.0.0.1:{port}/api/health")
            expect(health.get("service") == "engineering-research-protocol/workbench", "工作台 health 不符：" + str(health))
            expect(http_json(f"http://127.0.0.1:{port}/api/tasks")["tasks"] == [], "工作台初始任务列表不为空")
            count += 1

            # 6) 第一张协作任务：建立工作区与待办 -> publish 给 codex
            work = base / "work-wb"
            receiver = base / "work-codex"
            receiver2 = base / "work-codex-2"
            for path in (work, receiver, receiver2):
                path.mkdir()
            (work / "note.txt").write_text("first collaborative artifact\n", encoding="utf-8")
            (work / "PENDING.md").write_text(
                "# 项目待办\n\n- [ ] F-01 交付首份说明文件\n  - 验收判据：note.txt 存在且内容为可读纯文本\n  - 依赖：无\n  - 证据：note.txt\n",
                encoding="utf-8")
            init = run("task_guard.py", "--root", work, "--init", "first-task", "--session-id", "new-user", "--daily")
            expect(init.returncode == 0, "新任务 init 失败：" + init.stdout + init.stderr)
            closed = run("task_guard.py", "--root", work, "--close-item", "F-01", "--evidence", "note.txt")
            expect(closed.returncode == 0, "新任务关闭待办失败：" + closed.stdout + closed.stderr)
            request = {
                "goal": "让首次使用者在空白归档完成一次协作", "stage": "备好首份说明文件并提交",
                "scope": "本机隔离夹具；只写各自工作区与共同归档",
                "next": "codex 领取快照并确认可读", "files": ["note.txt"],
                "changes": [{"path": "note.txt", "change": "新增首份说明", "reason": "首跑交付物"}],
                "decisions": [], "attempts": [], "open": [],
                "completed": [{"item": "F-01", "evidence": "note.txt"}],
            }
            import test_gate_fixtures
            request = test_gate_fixtures.augment_plain_publish(request, work=work)
            req = work / "publish-request.json"
            req.write_text(json.dumps(request, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            published = run("relay.py", "--archive-root", archive, "--project", "demo", "--task", "first-task",
                            "publish", "--agent", "workbuddy", "--session", "new-user", "--workspace", work,
                            "--to", "codex", "--request", req, cwd=home)
            expect(published.returncode == 0, "首个 publish 失败：" + published.stdout + published.stderr)
            receipt = json.loads(published.stdout)
            ticket = receipt.get("ticket", "")
            expect(receipt.get("state") == "OFFERED" and receipt.get("receiver") == "codex" and len(ticket) == 64,
                   "首个 publish 票据不符：" + published.stdout[:400])
            expect((archive / "projects/demo/handoffs/first-task/CURRENT.json").is_file(), "共同归档未写入 CURRENT")
            count += 1

            live = http_json(f"http://127.0.0.1:{port}/api/tasks")
            expect(any(t["task"] == "first-task" and t["state"] == "OFFERED" for t in live["tasks"]),
                   "工作台未列出第一个 OFFERED 任务")
            count += 1

            # 7) 另一工作区领取同一票据；重复由另一会话领取会被拒
            claimed = run("relay.py", "--archive-root", archive, "--project", "demo", "--task", "first-task",
                          "claim", "--agent", "codex", "--session", "new-codex", "--workspace", receiver,
                          "--ticket", ticket, cwd=home)
            expect(claimed.returncode == 0, "首个 claim 失败：" + claimed.stdout + claimed.stderr)
            got = json.loads(claimed.stdout)
            expect(got.get("claim") == "NEW" and Path(got["continuation_workspace"]).is_dir(), "claim 未生成接续副本")
            expect((archive / "projects/demo/handoffs/first-task/CURRENT.json").is_file(), "claim 后缺 CURRENT")
            flow = json.loads((Path(got["continuation_workspace"]) / "TASK_FLOW.json").read_text("utf-8"))
            expect(flow.get("session_id") == "new-codex", "领取副本未绑定领取会话")
            expect(json.loads((archive / "projects/demo/handoffs/first-task/CURRENT.json").read_text("utf-8"))["state"] == "ACTIVE",
                   "claim 后任务未进入 ACTIVE")
            duplicate = run("relay.py", "--archive-root", archive, "--project", "demo", "--task", "first-task",
                            "claim", "--agent", "codex", "--session", "other-session", "--workspace", receiver2,
                            "--ticket", ticket, cwd=home)
            expect(duplicate.returncode == 1, "已领取票据被另一会话重复领取")
            count += 1
            live = http_json(f"http://127.0.0.1:{port}/api/tasks")
            expect(any(t["task"] == "first-task" and t["state"] == "ACTIVE" for t in live["tasks"]),
                   "工作台未反映领取后的 ACTIVE 状态")
            count += 1
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
    print(f"[PASS] 新用户空白归档首跑：init/status/serve/publish/claim {count}/{count} 通过；非法名、冲突与重复领取被拒")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.parse_args()
    try:
        raise SystemExit(main_self_test())
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 新用户首跑自测失败：{type(exc).__name__}: {exc}")
        raise SystemExit(1)
