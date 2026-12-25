#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""r34 handoff Stop hook / transcript extraction / global hook installer regression probes.

Usage:
    python -B -X utf8 scripts/test_r34_handoff_hooks.py --self-test

Runs entirely against an isolated snapshot of <WORK>/scripts copied to a temp dir with the
staging scripts (task_guard.py, hooks.py, hook_install.py, test_r34_handoff_hooks.py) overlaid.
Never writes to the main worktree or ~/.codebuddy / ~/.workbuddy.
"""
from __future__ import annotations

import importlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILES = ('task_guard.py', 'hooks.py', 'hook_install.py', 'test_r34_handoff_hooks.py')
CHECKS = []


def check(name, ok, detail=''):
    CHECKS.append(bool(ok))
    print('[PASS]' if ok else '[FAIL]', name, str(detail)[:200], flush=True)


def find_source_scripts() -> Path:
    if (HERE / 'relay.py').is_file() and (HERE / 'protocol_lib').is_dir():
        return HERE
    env_src = os.environ.get('ERP_TEST_SCRIPTS_SRC')
    candidates = []
    if env_src:
        candidates.append(Path(env_src))
    for parent in HERE.parents:
        candidates.append(parent / 'scripts')
    for cand in candidates:
        if (cand / 'relay.py').is_file() and (cand / 'protocol_lib').is_dir():
            return cand.resolve()
    raise RuntimeError('找不到含 relay.py 与 protocol_lib 的 scripts 源目录')


def clean_env():
    env = dict(os.environ)
    env.pop('PYTHONPATH', None)
    env['PYTHONUTF8'] = '1'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['CODEBUDDY_SAFE_DELETE_ENABLED'] = '0'
    return env


def make_wb_row(text, mid='m1'):
    return {'id': mid, 'type': 'message', 'role': 'assistant',
            'content': [{'type': 'output_text', 'text': text}]}


def write_jsonl(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
    return path


def make_offer(relay, state, base_dir: Path, task='manual-r34', session='sess-A'):
    archive = (base_dir / 'archive').resolve()
    work = (base_dir / 'producer').resolve()
    work.mkdir(parents=True, exist_ok=True)
    report = 'result.txt'
    (work / report).write_text('Confirmed total: 105 CNY.\n', encoding='utf-8')
    base = archive / 'projects' / 'demo' / 'handoffs' / task
    base.mkdir(parents=True, exist_ok=True)
    draft = {'goal': '交付对账文件并说明口径', 'stage': '自检完成，待独立审核', 'scope': 'isolated fixture',
             'next': '核对总额 105', 'files': [report], 'changes': [], 'decisions': [], 'attempts': [],
             'completed': [], 'open': []}
    spec = relay.describe(work, draft)
    issued = {'project': 'demo', 'task': task, 'revision': 1, 'state': 'OFFERED',
              'owner': 'workbuddy', 'receiver': 'codex', 'return_to': 'workbuddy',
              'review_scope': 'task', 'session': session, 'workspace': str(work),
              'machine': [socket.gethostname(), str(Path.home().resolve())],
              'parent_ticket': None, 'at': state.stamp()}
    offer = relay.save_revision(base, archive, work, spec, issued, [], outgoing=work)
    block = relay.handoff_block(base, offer['ticket'])
    assert block and block == offer['prompt'], 'handoff_block 与 publish prompt 不一致'
    return {'archive': archive, 'work': work, 'base': base, 'session': session,
            'ticket': offer['ticket'], 'revision': offer['revision'], 'block': block}


def run_regressions(iso_scripts: Path, src_scripts: Path, base: Path, run_py):
    """Merged tree check: run legacy hook/relay suites in full repo root and require rc == 0."""
    results = {}
    repo_root = src_scripts.parent
    for script in ("test_round4.py", "test_r31_hooks.py", "test_r33_entry.py"):
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(repo_root / "scripts" / script), "--self-test"],
                              cwd=str(repo_root), env=clean_env(), capture_output=True, text=True,
                              encoding="utf-8", timeout=900)
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        last = lines[-1] if lines else ""
        rc = proc.returncode
        detail = f"rc={rc} last={last} err={proc.stderr[-200:]}"
        results[script] = {"current_snapshot_rc": rc, "current_last_line": last}
        check("regression-" + script, rc == 0, detail)
        print(f"[REGRESSION] {script} {detail}", flush=True)
    return results


def self_test() -> int:
    src_scripts = find_source_scripts()
    CHECKS.clear()
    with tempfile.TemporaryDirectory(prefix='r34-handoff-') as td:
        base = Path(td).resolve()
        os.environ['ERP_HOOK_STATE_DIR'] = str(base / 'hook-state-isolated')
        iso_root = base / 'iso'
        iso_scripts = iso_root / 'scripts'
        shutil.copytree(src_scripts, iso_scripts,
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.tmp'))
        for name in FILES:
            src = HERE / name
            if src.is_file():
                shutil.copyfile(src, iso_scripts / name)

        def run_py(script, *args, cwd=None, stdin=None, timeout=180, shell=False):
            env = clean_env()
            if shell:
                return subprocess.run(str(script), shell=True, input=stdin, capture_output=True,
                                      text=True, encoding='utf-8', cwd=str(cwd or iso_root),
                                      env=env, timeout=timeout)
            return subprocess.run([sys.executable, '-B', '-X', 'utf8', str(iso_scripts / script),
                                   *map(str, args)], input=stdin, capture_output=True, text=True,
                                  encoding='utf-8', cwd=str(cwd or iso_root), env=env, timeout=timeout)

        # Ensure imports come from iso snapshot, never staging or main worktree.
        sys.path.insert(0, str(iso_scripts))
        for mod in list(sys.modules):
            if mod in ('task_guard', 'hooks', 'hook_install', 'relay'):
                del sys.modules[mod]
        tg = importlib.import_module('task_guard')
        hk = importlib.import_module('hooks')
        hi = importlib.import_module('hook_install')
        relay = importlib.import_module('relay')
        from protocol_lib import state
        assert Path(tg.__file__).resolve().is_relative_to(iso_scripts.resolve())
        assert Path(relay.__file__).resolve().is_relative_to(iso_scripts.resolve())

        # 1. extract_assistant_text formats and priority
        t1_dir = base / 'transcripts'
        wb_file = write_jsonl(t1_dir / 'wb.jsonl', [
            make_wb_row('第一条 assistant 回复', 'm0'),
            {'id': 'u1', 'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '继续'}]},
            {'id': 'm2', 'type': 'message', 'role': 'assistant',
             'content': [{'type': 'output_text', 'text': '最终第一段\n'},
                         {'type': 'reasoning', 'text': '内部推理不应出现'},
                         {'type': 'tool_use', 'name': 'x', 'input': {}},
                         {'type': 'output_text', 'text': '最终第二段'}]},
            {'id': 'r3', 'type': 'reasoning', 'content': [{'type': 'reasoning', 'text': '事后思考'}]},
            {'id': 'f4', 'type': 'function_call', 'name': 'noop'},
        ])
        text = tg.extract_assistant_text({'transcript_path': str(wb_file)})
        check('extract-wb-jsonl-tail-skip-reasoning',
              text is not None and '最终第一段' in text and '最终第二段' in text and '内部推理' not in text,
              text)
        claude_file = write_jsonl(t1_dir / 'claude.jsonl', [
            {'type': 'user', 'message': {'role': 'user', 'content': '收到'}},
            {'type': 'assistant', 'message': {'role': 'assistant',
             'content': [{'type': 'thinking', 'thinking': 'hidden'},
                         {'type': 'text', 'text': 'Claude 嵌套终答内容'}]}},
        ])
        check('extract-claude-nested',
              tg.extract_assistant_text({'transcript_path': str(claude_file)}) == 'Claude 嵌套终答内容')
        stale_claude_file = write_jsonl(t1_dir / 'claude-stale.jsonl', [
            {'type': 'assistant', 'message': {'role': 'assistant', 'content': '上一轮助手回复'}},
            {'type': 'user', 'message': {'role': 'user', 'content': '新指令'}},
        ])
        check('extract-turn-boundary-excludes-prior-assistant',
              tg.extract_assistant_text({'transcript_path': str(stale_claude_file)}) is None)
        str_file = write_jsonl(t1_dir / 'str.jsonl', [
            {'type': 'message', 'role': 'assistant', 'content': '纯字符串终答'},
        ])
        check('extract-content-plain-string',
              tg.extract_assistant_text({'transcript_path': str(str_file)}) == '纯字符串终答')
        check('extract-last-assistant-priority',
              tg.extract_assistant_text({'last_assistant_message': '字段优先',
                                         'transcript_path': str(wb_file)}) == '字段优先')
        check('extract-missing-file-none',
              tg.extract_assistant_text({'transcript_path': str(t1_dir / 'nope.jsonl')}) is None)
        txt_file = t1_dir / 'export.txt'
        txt_file.write_text('前言\n\nrole=assistant\n这是 txt 兜底终答段落', encoding='utf-8')
        check('extract-txt-fallback',
              '这是 txt 兜底终答段落' in (tg.extract_assistant_text({'transcript_path': str(txt_file)}) or ''))

        # 2. No TASK_FLOW.json root with only relay-outgoing.json -> direct task_guard.hook
        o1 = make_offer(relay, state, base / 'case2', task='r34-manual', session='sess-A')
        work = o1['work']
        check('fixture-only-relay-marker',
              (work / '.protocol-state' / 'relay-outgoing.json').is_file()
              and not (work / '.protocol-state' / 'workbench.json').exists()
              and not (work / 'TASK_FLOW.json').exists())
        bad_tr = write_jsonl(base / 'case2' / 'bad.jsonl', [make_wb_row('对账已完成，总额 105 元，详见工作区文件。')])
        ev = {'hook_event_name': 'Stop', 'session_id': 'sess-A', 'cwd': str(work), 'transcript_path': str(bad_tr)}
        r_block = tg.hook(work, ev, 2)
        check('manual-no-taskflow-blocks-missing-prompt',
              r_block.get('continue') is False and bool(r_block.get('reason'))
              and bool(r_block.get('stopReason')) and o1['block'] in r_block['reason'], r_block.get('reason', '')[:120])
        r_repeat = tg.hook(work, {**ev, 'stop_hook_active': True}, 2)
        check('manual-same-text-anti-loop',
              r_repeat.get('continue') is True and bool(r_repeat.get('systemMessage')), r_repeat)

        # 5 (covered together): handoff_state resolves base via relay-outgoing.json without workbench.json
        fresh_o1_receipt = o1['base'] / 'handoff-receipts' / (state.sha(o1['ticket'].encode()) + '.json')
        def fenced_handoff(b):
            return '已完成。\n\n```text\n' + b.rstrip() + '\n```'

        unfenced_none = tg.handoff_state(work, {'ticket': o1['ticket'], 'revision': o1['revision']},
                                        {'hook_event_name': 'Stop', 'session_id': 'sess-A',
                                         'last_assistant_message': '已完成。\n\n' + o1['block']})
        unfenced_receipt = json.loads(fresh_o1_receipt.read_text('utf-8'))
        check('handoff-unfenced-full-prompt-not-delivered',
              unfenced_none is not None and unfenced_none.get('continue') is False
              and unfenced_receipt['delivered'] is False,
              (unfenced_none, unfenced_receipt.get('delivered')))

        direct_none = tg.handoff_state(work, {'ticket': o1['ticket'], 'revision': o1['revision']},
                                      {'hook_event_name': 'Stop', 'session_id': 'sess-A',
                                       'last_assistant_message': fenced_handoff(o1['block'])})
        check('handoff-state-uses-relay-outgoing-without-workbench',
              direct_none is None and json.loads(fresh_o1_receipt.read_text('utf-8'))['delivered'] is True)

        good_tr = write_jsonl(base / 'case2' / 'good.jsonl', [make_wb_row(fenced_handoff(o1['block']))])
        r_ok = tg.hook(work, {**ev, 'transcript_path': str(good_tr), 'stop_hook_active': True}, 2)
        receipt = json.loads(fresh_o1_receipt.read_text('utf-8'))
        check('manual-transcript-complete-prompt-allows-and-receipt',
              r_ok.get('continue') is True and receipt.get('delivered') is True, (r_ok, receipt.get('delivered')))

        other_bad_tr = write_jsonl(base / 'case2' / 'other.jsonl', [make_wb_row('另一个会话的普通汇报。')])
        r_other = tg.hook(work, {**ev, 'session_id': 'sess-B', 'transcript_path': str(other_bad_tr)}, 2)
        receipt_after = json.loads(fresh_o1_receipt.read_text('utf-8'))
        check('manual-other-session-not-blocked',
              r_other.get('continue') is True and receipt_after.get('delivered') is True, r_other)

        # 3. Real subprocess via hooks.py --hook --erp-hook --hook-host ide (subdirectory cwd, no TASK_FLOW)
        o2 = make_offer(relay, state, base / 'case3', task='r34-cli', session='sess-CLI')
        sub = o2['work'] / 'sub-dir'
        sub.mkdir()
        cli_bad_tr = write_jsonl(base / 'case3' / 'bad.jsonl',
                                 [make_wb_row('账目核对结束，105 元与原件相符，可以交下一端查看。')])
        ev_cli_bad = {'hook_event_name': 'Stop', 'session_id': 'sess-CLI',
                      'cwd': str(sub), 'transcript_path': str(cli_bad_tr)}
        proc_neg = run_py('hooks.py', '--hook', '--erp-hook', '--hook-host', 'ide',
                          stdin=json.dumps(ev_cli_bad), cwd=str(sub))
        out_neg = json.loads(proc_neg.stdout) if proc_neg.stdout.strip() else {}
        check('hooks-cli-subdir-missing-prompt-exit2',
              proc_neg.returncode == 2 and out_neg.get('continue') is False and bool(out_neg.get('stopReason')),
              f'rc={proc_neg.returncode} out={proc_neg.stdout[:160]} err={proc_neg.stderr[:160]}')

        cli_good_tr = write_jsonl(base / 'case3' / 'good.jsonl',
                                  [make_wb_row('已完成核对。\n\n```text\n' + o2['block'].rstrip() + '\n```')])
        ev_cli_good = {**ev_cli_bad, 'transcript_path': str(cli_good_tr)}
        proc_pos = run_py('hooks.py', '--hook', '--erp-hook', '--hook-host', 'ide',
                          stdin=json.dumps(ev_cli_good), cwd=str(sub))
        out_pos = json.loads(proc_pos.stdout) if proc_pos.stdout.strip() else {}
        check('hooks-cli-subdir-complete-prompt-exit0',
              proc_pos.returncode == 0 and out_pos.get('continue') is True,
              f'rc={proc_pos.returncode} out={proc_pos.stdout[:160]} err={proc_pos.stderr[:160]}')

        # --check-handoff-reply CLI preflight
        draft_bad = base / 'case3' / 'draft-bad.txt'
        draft_bad.write_text('核对完了，请审核。', encoding='utf-8')
        pre_bad = run_py('task_guard.py', '--root', str(o2['work']), '--check-handoff-reply', str(draft_bad))
        draft_plain = base / 'case3' / 'draft-plain.txt'
        draft_plain.write_text('核对完了。\n\n' + o2['block'], encoding='utf-8')
        pre_plain = run_py('task_guard.py', '--root', str(o2['work']), '--check-handoff-reply', str(draft_plain))
        draft_ok = base / 'case3' / 'draft-ok.txt'
        draft_ok.write_text('核对完了。\n\n```text\n' + o2['block'].rstrip() + '\n```', encoding='utf-8')
        pre_ok = run_py('task_guard.py', '--root', str(o2['work']), '--check-handoff-reply', str(draft_ok))
        check('check-handoff-reply-cli',
              pre_bad.returncode == 1 and json.loads(pre_bad.stdout)['delivered'] is False
              and pre_plain.returncode == 1 and json.loads(pre_plain.stdout)['delivered'] is False
              and pre_ok.returncode == 0 and json.loads(pre_ok.stdout)['delivered'] is True,
              f'bad={pre_bad.returncode} plain={pre_plain.returncode} ok={pre_ok.returncode}')

        # 4. generic_handoff_check: no-relay chats
        gdir = base / 'generic-chat'
        gdir.mkdir()
        vague = '请把下面这段复制给审核端：去审核一下刚才的结果。' + '补充背景说明文字。' * 20
        ev_g = {'hook_event_name': 'Stop', 'session_id': 'g-sess', 'cwd': str(gdir),
                'last_assistant_message': vague}
        gr1 = tg.generic_handoff_check(gdir, ev_g)
        gr2 = tg.generic_handoff_check(gdir, ev_g)
        check('generic-handoff-blocks-once-then-allows',
              gr1 is not None and gr1.get('continue') is False and bool(gr1.get('stopReason'))
              and gr2 is not None and gr2.get('continue') is True, (gr1, gr2))

        normal_replies = [
            '我已完成修改，测试全部通过。',
            '已完成三项核对：价格、条款和排期，均符合原定判据，结果见 result.txt。',
            '报告已保存到 result.txt，总金额为 105 元，明细与原件一致。',
        ]
        normal_ok = all(tg.generic_handoff_check(gdir, {'hook_event_name': 'Stop', 'last_assistant_message': t}) is None
                        for t in normal_replies)
        code_block_body = ('任务目标：核对账期报告与冻结判据是否一致；验收判据：总额等于 105 且证据路径可复算。证据文件：result.txt。' * 8)
        good_block_text = '请把下面这段复制给审核端：\n\n```\n' + code_block_body + '\n```\n'
        good_generic = tg.generic_handoff_check(gdir, {'hook_event_name': 'Stop', 'last_assistant_message': good_block_text})
        check('generic-handoff-normal-and-codeblock-not-blocked',
              normal_ok and good_generic is None and len(code_block_body) >= 300,
              f'normal={normal_ok} good={good_generic}')

        # 4b. Quoted / negated / code-block-only mentions must NOT trigger; real handoff still must.
        os.environ['ERP_HOOK_STATE_DIR'] = str(base / 'hook-state-isolated')
        user_report_text = (
            '把“请把下面的内容复制给审核端 Codex”后面的接力内容发给 Codex 前，建议按以下要点检查：'
            '第一，核对信息完整性，确认里面写清了本次审核对象与版本或修订哈希、相关文件的绝对路径、已冻结的验收判据、'
            '生产端实际执行的验证命令与关键输出，以及自审和隐藏问题排查的结论，不能只有一句“请审核”或笼统的完成声明。'
            '第二，检查可复制性，确认整段提示词连续完整、没有被对话截断、没有残留待填占位符。'
            '第三，核对边界与权限，明确告知 Codex 只读审核、不修改业务原件、产出写入指定新目录。'
        )
        quoted_cases = [
            user_report_text,
            '建议提示词里写清楚："请把下面的内容复制给审核端 Codex 并要求它只读审核"，然后检查长度是否足够。' + '这里只是讨论措辞规范，并不是真的要现在交棒出去。' * 5,
            '把「把提示词转交给审核端」这句话改成「把完整交接块贴给审核端」会更清楚，避免产生歧义。' + '以上是对术语的讨论。' * 8,
            '```bash\necho "复制给审核端"\n```\n上面是代码块里的示例字样，正文虽然超过一百二十个字但也不构成真的转交请求。' * 3,
        ]
        quote_ok = all(
            tg.generic_handoff_check(gdir, {'hook_event_name': 'Stop', 'session_id': 'quote-s', 'last_assistant_message': qt}) is None
            for qt in quoted_cases
        )
        check('generic-quoted-and-codeblock-mentions-not-blocked', quote_ok, f'quote_ok={quote_ok}')

        neg_text = (
            '日常协作中大家请注意：千万不要把未自审的草稿内容复制给审核端，'
            '同时避免把没有证据支撑的结论转交给审核；也禁止把口头的一句话直接粘贴给审核端就算交棒。'
            '正确的做法是先把验收判据和证据路径整理好。' + '以上是团队规范宣导内容。' * 6
        )
        neg_res = tg.generic_handoff_check(gdir, {'hook_event_name': 'Stop', 'session_id': 'neg-s', 'last_assistant_message': neg_text})
        check('generic-negated-mentions-not-blocked', neg_res is None, str(neg_res))

        # Words containing 别 (特别/分别/识别/级别) must NOT be mistaken for negation
        bie_compounds = [
            '请把这段特别重要的交接提示词复制给审核端 Codex，让它直接开始审核，不要拖延。' + '这次改动比较关键请务必细看。' * 12,
            '麻烦把下面三个模块分别转交给审核端并行处理，具体任务和判据见下，' + '各模块都已经自测通过。' * 15,
            '请识别下面这段问题后把结论复制给审核端，让它确认根因是否找对了，' + '我们这边已经排查了很久。' * 12,
        ]
        assert all(len(bt) > 120 for bt in bie_compounds), [len(bt) for bt in bie_compounds]
        bie_ok = all(
            (r := tg.generic_handoff_check(gdir, {'hook_event_name': 'Stop', 'session_id': 'bie-s', 'last_assistant_message': bt})) is not None
            and r.get('continue') is False
            for bt in bie_compounds
        )
        check('generic-bie-compounds-not-false-negation', bie_ok, f'bie_ok={bie_ok}')

        mixed_text = (
            '平时请不要把不完整的草稿复制给审核端，那样只会浪费来回次数。'
            '但这次已经按规则完成自审，请把下面的内容复制给审核端 Codex 直接开始审核：' + '本轮改动涉及三个核心模块与配套测试。' * 6
        )
        mix_res = tg.generic_handoff_check(gdir, {'hook_event_name': 'Stop', 'session_id': 'mix-s', 'last_assistant_message': mixed_text})
        check('generic-negation-plus-real-handoff-still-blocks',
              mix_res is not None and mix_res.get('continue') is False, str(mix_res))

        clean_dir_ok = not (gdir / '.protocol-state').exists()
        defaults_ok = (hi.default_settings_path() == Path.home() / '.workbuddy' / 'settings.json'
                       and set(hi.default_settings_paths()) == {Path.home() / '.workbuddy' / 'settings.json', Path.home() / '.codebuddy' / 'settings.json'})
        check('generic-no-dotdir-pollution-and-wb-default-path', clean_dir_ok and defaults_ok,
              f'clean={clean_dir_ok} defaults={defaults_ok}')

        # 6. hook_install merge into temp settings and run the generated command for real
        settings_path = base / 'fake-home' / '.codebuddy' / 'settings.json'
        settings_path.parent.mkdir(parents=True)
        user_settings = {'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'echo user-keep'}]}]},
                         'customKey': 'keep'}
        settings_path.write_text(json.dumps(user_settings, ensure_ascii=False, indent=2), encoding='utf-8')
        inst = hi.install(settings_path, iso_scripts)
        st = hi.status(settings_path, iso_scripts)
        merged = json.loads(settings_path.read_text('utf-8'))
        stop_cmds = [h['command'] for g in merged['hooks']['Stop'] for h in g['hooks']]
        erp_cmd = next((c for c in stop_cmds if '--erp-hook' in c and 'hooks.py' in c), None)
        check('hook-install-merge-status',
              inst['state'] in ('installed', 'unchanged') and st['installed'] is True
              and 'echo user-keep' in stop_cmds and merged.get('customKey') == 'keep' and erp_cmd is not None,
              stop_cmds)
        if erp_cmd:
            # fresh session marker + bad text so this run is a clean first-time block
            o4 = make_offer(relay, state, base / 'case6', task='r34-installed', session='sess-INST')
            inst_bad_tr = write_jsonl(base / 'case6' / 'bad.jsonl', [make_wb_row('结果已经整理好，直接结束。')])
            inst_good_tr = write_jsonl(base / 'case6' / 'good.jsonl',
                                       [make_wb_row('结果如下：\n\n```text\n' + o4['block'].rstrip() + '\n```')])
            e_bad = {'hook_event_name': 'Stop', 'session_id': 'sess-INST', 'cwd': str(o4['work']),
                     'transcript_path': str(inst_bad_tr)}
            e_good = {**e_bad, 'transcript_path': str(inst_good_tr)}
            p_bad = run_py(erp_cmd, stdin=json.dumps(e_bad), cwd=str(o4['work']), shell=True)
            p_good = run_py(erp_cmd, stdin=json.dumps(e_good), cwd=str(o4['work']), shell=True)
            b_json = json.loads(p_bad.stdout) if p_bad.stdout.strip() else {}
            g_json = json.loads(p_good.stdout) if p_good.stdout.strip() else {}
            check('installed-erp-command-blocks-and-allows',
                  p_bad.returncode == 2 and b_json.get('continue') is False
                  and p_good.returncode == 0 and g_json.get('continue') is True,
                  f'bad_rc={p_bad.returncode} bad_out={p_bad.stdout[:120]} err={p_bad.stderr[:120]} '
                  f'good_rc={p_good.returncode} good_out={p_good.stdout[:120]}')
        un = hi.uninstall(settings_path, iso_scripts)
        after_un = json.loads(settings_path.read_text('utf-8'))
        check('hook-install-uninstall-restores-user',
              un['state'] == 'uninstalled' and after_un == user_settings, after_un)

        # Public surface from hooks.py unchanged & handle Stop forwards for non-project cwd
        fwd_calls = []
        orig_fwd = hk._forward_guard
        try:
            def fake_fwd(root_arg, event_arg, host_arg):
                fwd_calls.append((Path(root_arg), event_arg.get('cwd')))
                print(json.dumps({'continue': True}))
                return 0
            hk._forward_guard = fake_fwd
            cwd_before = str(o1['work'] / 'plain-sub')
            Path(cwd_before).mkdir(parents=True, exist_ok=True)
            rc_h = hk.handle({'hook_event_name': 'Stop', 'session_id': 'none', 'cwd': cwd_before}, host='ide')
            check('hooks-handle-stop-forwards-with-original-cwd',
                  rc_h == 0 and bool(fwd_calls) and fwd_calls[0][1] == cwd_before, fwd_calls)
        finally:
            hk._forward_guard = orig_fwd

        # Run hook_install.py --self-test in the isolated copy as well
        hp = run_py('hook_install.py', '--self-test')
        hp_last = [ln for ln in hp.stdout.splitlines() if ln.strip()]
        check('hook-install-self-test-subprocess',
              hp.returncode == 0 and hp_last and hp_last[-1].startswith('[PASS]'),
              f'rc={hp.returncode} out={hp.stdout[-160:]} err={hp.stderr[-160:]}')

        # Regressions in the isolated snapshot
        reg_results = run_regressions(iso_scripts, src_scripts, base / 'reg-baselines', run_py)

    passed = sum(1 for x in CHECKS if x)
    total = len(CHECKS)
    print(f'R34-handoff-hooks {passed}/{total}', flush=True)
    if passed != total:
        print('FAILED CHECKS:', total - passed, flush=True)
        return 1
    print(f'[PASS] r34 handoff hooks + installer + isolated regressions {passed}/{total}', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(self_test())
