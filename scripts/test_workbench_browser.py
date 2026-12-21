"""r29 V-02 real browser innerText regression for six ledger-derived concurrency states."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import relay
import workbench
import dispatch_guard
from protocol_lib import state

NODE_HELPER = r"""
const [wsUrl, expr] = process.argv.slice(2);
const ws = new WebSocket(wsUrl);
const timer = setTimeout(() => { console.error('timeout'); process.exit(2); }, 15000);
ws.onopen = () => ws.send(JSON.stringify({id:1, method:'Runtime.evaluate',
  params:{expression: expr, returnByValue:true, awaitPromise:true}}));
ws.onmessage = (ev) => {
  const msg = JSON.parse(ev.data);
  if (msg.id !== 1) return;
  clearTimeout(timer);
  const result = msg.result && msg.result.result ? msg.result.result.value : msg;
  process.stdout.write(JSON.stringify(result === undefined ? null : result));
  ws.close();
};
ws.onerror = () => { console.error('ws-error'); process.exit(3); };
"""


def free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def find_edge():
    for candidate in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    raise RuntimeError("Edge/Chrome executable not found")


def cdp_eval(node, helper, ws_url, expression):
    result = subprocess.run([node, str(helper), ws_url, expression],
                            capture_output=True, encoding="utf-8", timeout=30)
    if result.returncode != 0:
        raise RuntimeError("CDP evaluate failed: " + result.stderr.strip())
    return json.loads(result.stdout)


def wait_target(debug_port, timeout=15):
    deadline = time.time() + timeout
    url = "http://127.0.0.1:%d/json" % debug_port
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                targets = json.loads(response.read().decode("utf-8"))
            pages = [row for row in targets if row.get("type") == "page" and row.get("webSocketDebuggerUrl")]
            if pages:
                return pages[0]["webSocketDebuggerUrl"]
        except Exception:
            pass
        time.sleep(0.15)
    raise RuntimeError("Edge CDP target did not appear")


def self_test():
    checked = 0
    failures = []

    def expect(ok, desc, detail=""):
        nonlocal checked
        checked += 1
        if not ok:
            failures.append(desc + (" :: " + str(detail) if detail else ""))
        print("[PASS]" if ok else "[FAIL]", desc, detail)

    node = os.environ.get("CODEBUDDY_NODE_BIN") or "node"
    edge = find_edge()
    with tempfile.TemporaryDirectory(prefix="r29-browser-", ignore_cleanup_errors=True) as temp:
        root = Path(temp).resolve()
        archive = root / "archive"
        codex = root / "codex"
        wb = root / "workbuddy"
        for path in (archive / "projects/demo", codex, wb):
            path.mkdir(parents=True)
        base = relay.location(archive, "demo", "r1")
        (codex / "PENDING.md").write_text("- [x] E-01 check\n  - 证据：artifact.bin\n", encoding="utf-8")
        (codex / "artifact.bin").write_bytes(b"original fixture")
        record = {"goal": "Build a traceable deliverable", "stage": "Evidence review", "next": "Check",
                  "window": "Codex window", "changes": [], "issues": [],
                  "estimate": {"percent": 100, "basis": "fixture"}}
        workbench.activity(base, codex, "codex", "C1", "working", record, "e1")
        draft = dict(record, scope="Same machine", files=["artifact.bin"], decisions=[], attempts=[],
                     completed=[], open=[])
        candidate = relay.publish(base, archive, "demo", "r1", codex, "codex", "C1", "workbuddy",
                                  draft, None, None)
        claimed = relay.claim(base, wb, "workbuddy", "W2", candidate["ticket"])
        work = Path(claimed["continuation_workspace"])
        (work / "TASK_FLOW.json").write_text(state.canonical(
            {"task_id": "browser-demo", "mode": "full", "required": ["E-01"],
             "session_id": "C1"}).decode("utf-8"), encoding="utf-8")
        (work / "price.csv").write_bytes(b"price,days\n37,8\n")
        (work / "PENDING.md").write_text("".join(
            "- [ ] %s 目标%s\n  - 验收判据：%s exact\n  - 依赖：无\n  - 写集：out/%s.md\n" % (k, k, k, k)
            for k in ("a", "b", "c", "d")), encoding="utf-8")

        def decide(wid, ids, writes):
            items = [{"id": ident, "criterion": ident + " exact", "writes": [writes[ident]],
                      "depends_on": []} for ident in ids]
            dispatch_guard.update(work, "decide", {
                "task_id": "browser-demo", "wave_id": wid, "items": items,
                "host": {"platform": "fixture-host", "subagent_tool": "Agent", "available": True,
                         "max_slots": 4, "evidence": ["host tool list"]},
                "model": {"name": "fixture-model", "tier": "fixture-tier",
                          "evidence": ["model record"], "verify": ""},
                "authorization": {"parallel": True, "source": "fixture", "evidence": ["prompt"]},
                "decision": "parallel", "evidence": ["price.csv"]})

        def plan(wid, ids, writes):
            branches = [{"id": ident, "question": "Q " + ident, "criterion": ident + " exact",
                         "writes": [writes[ident]]} for ident in ids]
            dispatch_guard.update(work, "plan", {
                "task_id": "browser-demo", "wave_id": wid, "parent": "owner",
                "sources": ["price.csv"], "branches": branches})

        def report(wid, bid, write):
            rel = "_work/%s/%s/%s" % (wid, bid, write)
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_bytes(b"ok-" + bid.encode())
            dispatch_guard.update(work, "report", {
                "task_id": "browser-demo", "wave_id": wid, "branch_id": bid,
                "conclusion": bid + " done", "met": True, "evidence": ["price.csv"]})

        server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        port = server.server_port
        server.RequestHandlerClass = workbench.handler(archive, port, "test-cookie")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        helper = root / "cdp_eval.mjs"
        helper.write_text(NODE_HELPER, encoding="utf-8")
        debug_port = free_port()
        profile = root / "edge-profile"
        edge_proc = subprocess.Popen(
            [edge, "--headless=new", "--disable-gpu", "--no-first-run",
             "--no-default-browser-check", "--remote-allow-origins=*",
             "--user-data-dir=" + str(profile), "--remote-debugging-port=" + str(debug_port),
             "--window-size=1400,1200", "http://127.0.0.1:%d/" % port],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            ws_url = wait_target(debug_port)
            api_url = "http://127.0.0.1:%d/api/tasks" % port

            def api_view():
                with urllib.request.urlopen(api_url, timeout=5) as response:
                    data = json.loads(response.read().decode("utf-8"))
                task = next(row for row in data["tasks"] if row.get("task") == "r1")
                return task.get("concurrency") or {}

            def check_state(code):
                expected = dispatch_guard.concurrency_view(work)
                api = api_view()
                expect(expected.get("state") == code, code + "-model-state",
                       (expected.get("state"), expected.get("state_label")))
                expect(api == expected, code + "-api-equals-model",
                       (api.get("state"), api.get("state_label")))
                cdp_eval(node, helper, ws_url, "location.reload()")
                text = ""
                deadline = time.time() + 12
                while time.time() < deadline:
                    time.sleep(0.25)
                    try:
                        value = cdp_eval(node, helper, ws_url, "document.body.innerText")
                    except Exception:
                        continue
                    if isinstance(value, str):
                        text = value
                        if expected.get("state_label") in text and expected.get("next") in text:
                            break
                expect(expected.get("state_label") in text, code + "-browser-state-label",
                       expected.get("state_label"))
                expect(expected.get("next") in text, code + "-browser-next", expected.get("next"))

            w1 = {"a": "out/a.md", "b": "out/b.md"}
            decide("w", ["a", "b"], w1)
            check_state("DECIDED_PENDING_DISPATCH")
            plan("w", ["a", "b"], w1)
            check_state("DISPATCHED_RUNNING")
            report("w", "a", "out/a.md")
            check_state("AWAITING_REPORTS")
            report("w", "b", "out/b.md")
            check_state("AWAITING_PARENT_REVIEW")
            dispatch_guard.update(work, "review", {
                "task_id": "browser-demo", "wave_id": "w", "parent": "owner",
                "decision": "accept", "note": "parent verified both",
                "originals": ["price.csv"], "checks": {"a": "a exact", "b": "b exact"}})
            check_state("REVIEWED_RECLAIMED")
            w2 = {"c": "out/c.md", "d": "out/d.md"}
            decide("w2", ["c", "d"], w2)
            plan("w2", ["c", "d"], w2)
            dispatch_guard.update(work, "review", {
                "task_id": "browser-demo", "wave_id": "w2", "parent": "owner",
                "decision": "withdraw", "note": "host stopped before work",
                "host_event": "host-stop-1"})
            check_state("WITHDRAWN")
        finally:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
            try:
                subprocess.run(["taskkill", "/PID", str(edge_proc.pid), "/T", "/F"],
                               capture_output=True, timeout=10)
                edge_proc.wait(timeout=5)
            except Exception:
                try:
                    edge_proc.kill()
                except Exception:
                    pass
            try:
                thread.join(timeout=3)
            except Exception:
                pass
    passed = checked - len(failures)
    print("R29-browser %d/%d" % (passed, checked))
    for item in failures:
        print("[FAIL-DETAIL]", item)
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(self_test())







