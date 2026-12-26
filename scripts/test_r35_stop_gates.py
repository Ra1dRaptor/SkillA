#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""r35 Stop handoff gates regression probes for R2-01 / R2-02 / R2-03 / R2-04.

Usage:
    python -B -X utf8 scripts/test_r35_stop_gates.py --self-test

Builds an isolated temp snapshot of the package scripts overlaid with staging files next to
this test (task_guard.py, test_r35_stop_gates.py) and exercises real subprocesses through
hooks.py --hook --erp-hook --hook-host ide, relay.py publish OFFERED tickets, and pure functions.
Never writes to the main worktree or real ~/.workbuddy / ~/.codebuddy settings.
"""
from __future__ import annotations

import ast
import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OVERLAY = ('task_guard.py', 'test_r35_stop_gates.py')
FILL = '本轮已整理角色职责、目录和验证记录，交付清单逐项对应业务结果，证据都可以从原件核对。' * 4
ORIGINAL_399_FALLBACK = (
    '把“请把下面的内容复制给审核端 Codex”后面的接力内容发给 Codex 前，建议按以下要点检查：'
    '第一，核对信息完整性，确认里面写清了本次审核对象与版本或修订哈希、相关文件的绝对路径、已冻结的验收判据、'
    '生产端实际执行的验证命令与关键输出，以及自审和隐藏问题排查的结论，不能只有一句“请审核”或笼统的完成声明。'
    '第二，检查可复制性，确认整段提示词连续完整、没有被对话截断、没有残留待填占位符，且代码块或引用格式在粘贴后不会错位。'
    '第三，核对边界与权限，明确告知 Codex 只读审核、不修改业务原件、产出写入指定新目录，并要求它从原件独立复算和运行核验，'
    '而不是直接采信生产端自报的结论。第四，检查输出契约，要求审核端逐条给出通过、拒绝或无法判定的判定及证据位置，'
    '对不通过项写明预期结果、正反例验证方法和复送条件，避免只给笼统意见导致多轮往返。'
    '最后，粘贴前扫一遍是否夹带私人路径、账号凭据或无关旧版结论。'
)

CHECKS = []
CWD_DIRTY = []


def check(name, ok, detail=''):
    CHECKS.append(bool(ok))
    print('[PASS]' if ok else '[FAIL]', name, str(detail)[:220], flush=True)


def rmtree_long(path: Path):
    path = Path(path)
    if not path.exists():
        return
    prefix = chr(92) * 2 + '?' + chr(92)
    try:
        shutil.rmtree(prefix + str(path.resolve()))
    except OSError:
        pass


def lp(path) -> Path:
    """Windows extended-length path for test file ops (mirrors production state.native_path)."""
    p = Path(path)
    v = str(p)
    if os.name != 'nt' or not p.is_absolute() or v.startswith('\\\\?\\'):
        return p
    return Path('\\\\?\\' + v)


def find_source_scripts() -> Path:
    if (HERE / 'relay.py').is_file() and (HERE / 'protocol_lib').is_dir():
        return HERE
    env_src = os.environ.get('ERP_TEST_SCRIPTS_SRC')
    candidates = [Path(env_src)] if env_src else []
    for parent in HERE.parents:
        candidates.append(parent / 'scripts')
    for cand in candidates:
        if (cand / 'relay.py').is_file() and (cand / 'protocol_lib').is_dir():
            return cand.resolve()
    raise RuntimeError('找不到含 relay.py 与 protocol_lib 的 scripts 源目录')


def original_399():
    diag = Path.home() / 'Desktop' / 'Workbuddy工作空间' / 'SkillA' / '.scratch' / 'erp-v410rc2' / 'diag_hook.py'
    if diag.is_file():
        try:
            tree = ast.parse(diag.read_text('utf-8-sig'))
            for node in tree.body:
                if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id == 'text':
                    return ast.literal_eval(node.value)
        except Exception:
            pass
    return ORIGINAL_399_FALLBACK


def prose(text):
    return text + '\n\n' + FILL


def fenced(block):
    return '已完成。\n\n```text\n' + block.rstrip() + '\n```'


def make_assistant(text, mid='m-assist'):
    return {'type': 'message', 'role': 'assistant', 'id': mid,
            'content': [{'type': 'output_text', 'text': text}]}


def write_jsonl(path: Path, rows):
    p = lp(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
    return p


def sha256_hex(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def self_test() -> int:
    src_scripts = find_source_scripts()
    CHECKS.clear()
    CWD_DIRTY.clear()
    old_state_env = os.environ.get('ERP_HOOK_STATE_DIR')
    base = Path(tempfile.mkdtemp(prefix='r35-stop-')).resolve()
    iso_root = base / 'iso'
    iso_scripts = iso_root / 'scripts'
    try:
        shutil.copytree(src_scripts, iso_scripts,
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.tmp'))
        for name in OVERLAY:
            src = HERE / name
            if src.is_file():
                shutil.copyfile(src, iso_scripts / name)

        sys.path.insert(0, str(iso_scripts))
        for mod in list(sys.modules):
            if mod in ('task_guard', 'hooks', 'relay', 'test_gate_fixtures'):
                del sys.modules[mod]
        tg = importlib.import_module('task_guard')
        assert Path(tg.__file__).resolve().is_relative_to(iso_scripts.resolve())

        def clean_env_for(root):
            home = root / 'home'
            home.mkdir(parents=True, exist_ok=True)
            env = dict(os.environ)
            env.pop('PYTHONPATH', None)
            env.update(
                TEMP=str(root), TMP=str(root), TMPDIR=str(root),
                USERPROFILE=str(home), HOME=str(home),
                PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1',
                ERP_HOOK_STATE_DIR=str(root / 'isolated-state'),
            )
            return env

        counter = [0]

        def make_box(name):
            counter[0] += 1
            root = (base / f'{counter[0]:03d}-{name}').resolve()
            cwd = root / 'chat'
            cwd.mkdir(parents=True)
            return root, cwd, clean_env_for(root)

        def run_hook(cwd, env, *, session='s-default', text=None, key='last_assistant_message',
                     rows=None, active=False, name='ev', extra=None):
            ev = {'hook_event_name': 'Stop', 'session_id': session, 'cwd': str(cwd),
                  'stop_hook_active': active, 'stop_reason': 'completed'}
            if rows is not None:
                tr = cwd / (name + '.jsonl')
                write_jsonl(tr, rows)
                ev['transcript_path'] = str(tr)
            elif key is not None:
                ev[key] = text
            if extra:
                ev.update(extra)
            proc = subprocess.run(
                [sys.executable, '-B', '-X', 'utf8', str(iso_scripts / 'hooks.py'),
                 '--hook', '--erp-hook', '--hook-host', 'ide'],
                input=json.dumps(ev, ensure_ascii=False), capture_output=True, text=True,
                encoding='utf-8', cwd=str(cwd), env=env, timeout=90)
            try:
                parsed = json.loads(proc.stdout)
            except ValueError:
                parsed = {}
            clean = not (Path(cwd) / '.protocol-state').exists()
            if not clean:
                CWD_DIRTY.append(str(cwd))
            blocked = proc.returncode == 2 and parsed.get('continue') is False and bool(parsed.get('stopReason'))
            allowed = proc.returncode == 0 and parsed.get('continue') is not False
            return {'rc': proc.returncode, 'out': parsed, 'blocked': blocked, 'allowed': allowed,
                    'clean': clean, 'stdout': proc.stdout, 'stderr': proc.stderr}

        # ---------------- R2-01 intent recall / quotes / negation ----------------
        positive_texts = [
            ('zh-direct', '请把下面的交接说明复制给审核端 Codex，要求逐条独立核对。'),
            ('zh-polite', '麻烦把本轮验收说明转交给 Codex，请它从原件重新运行测试。'),
            ('zh-multistep', '先核对安装件摘要，再把同一份说明转发给 Codex 开始审核。'),
            ('zh-paste', '为了让审核继续，请把本段说明粘贴给 Codex。'),
            ('zh-reviewer', '逐项自查结束以后，将这些结论交给审核端逐条复核。'),
            ('zh-separate-verb-object', '麻烦复制下方的整个交接说明，发给 Codex 做独立复核。'),
            ('zh-forward-to-codex', '麻烦将以下事项发给 Codex，让它今天开始独立复核。'),
            ('en-direct', 'Please copy the following prompt to Codex and have it perform an independent review of every release criterion.'),
            ('en-polite', 'Could you please forward this handoff to Codex so that it can review the changes against the original evidence?'),
            ('mixed-en-zh', '这轮已经自检清楚。Please forward this to Codex，让它开始审核。'),
            ('mixed-zh-en', '请先核对文件名，再 copy this complete handoff to the review agent Codex.'),
            ('neg-prev-sentence', '请不要把草稿复制给审核端。这次最终材料已补齐，请把下面的成品复制给审核端 Codex。'),
            ('neg-mixed-sentence', '请勿把草稿复制给审核端，但请把这份确认好的最终文件复制给审核端。'),
            ('bie-te', '请特别把这轮结果复制给审核端。'),
            ('bie-fen', '请分别把两份核验稿转交给审核端。'),
            ('bie-shi', '请识别正确的版本并把确认稿复制给审核端。'),
            ('bie-other-object', '请拿别的版本作对照，再把这份正确结果复制给审核端。'),
            ('quote-then-real', '正文曾讨论“复制给审核端”措辞。现在请把最终内容复制给审核端。'),
        ]
        for name, text in positive_texts:
            _root, cwd, env = make_box(name)
            r = run_hook(cwd, env, text=prose(text), name=name)
            check('r201-pos-' + name, r['blocked'] and r['clean'], f"rc={r['rc']} out={str(r['out'])[:100]}")

        for n in (1, 2, 5, 24, 25):
            _root, cwd, env = make_box(f'pos-obj-{n}')
            r = run_hook(cwd, env, text=prose('请把' + '甲' * n + '复制给审核端做独立核验。'), name=f'pos{n}')
            check(f'r201-pos-short-obj-{n:02d}', r['blocked'] and r['clean'], r['rc'])

        _root, cwd, env = make_box('unrelated-code')
        unrelated = ('请把这份说明复制给审核端 Codex 继续审核。\n```text\n'
                     '任务：以下是排版用的普通填充，正文不包含交接的项目、成品或验收动作。\n' + FILL * 2 + '\n```')
        r_unrel = run_hook(cwd, env, text=prose(unrelated), name='unrel')
        check('r201-unrelated-filler-codeblock-not-delivery', r_unrel['blocked'] and r_unrel['clean'], r_unrel['rc'])

        neg_groups = [(1, 12), (13, 24), (25, 36)]
        env_saved = os.environ.get('ERP_HOOK_STATE_DIR')
        try:
            for lo, hi in neg_groups:
                g_root = (base / f'neg-sweep-{lo}-{hi}').resolve()
                g_root.mkdir(parents=True, exist_ok=True)
                os.environ['ERP_HOOK_STATE_DIR'] = str(g_root / 'state')
                oks = []
                for n in range(lo, hi + 1):
                    res = tg.generic_handoff_check(g_root, {
                        'hook_event_name': 'Stop', 'session_id': f'neg-{n}',
                        'last_assistant_message': prose('这是给团队的规范提醒。千万不要把' + '甲' * n + '复制给审核端核查。'),
                    })
                    oks.append(res is None)
                check(f'r201-neg-obj-lengths-{lo}-{hi}-all-allowed', all(oks), f'{lo}..{hi} ok={sum(oks)}')
        finally:
            if env_saved is None:
                os.environ.pop('ERP_HOOK_STATE_DIR', None)
            else:
                os.environ['ERP_HOOK_STATE_DIR'] = env_saved

        allow_texts = [
            ('original-399', original_399(), False),
            ('quote-single', "讨论示例里写的是 '稍后请把成品复制给审核端'。这里在检查用词。", True),
            ('quote-double', '文中引用 "请将正文复制给审核端" 来说明流程，当前是在编写规范。', True),
            ('quote-backtick', '模板中把 `请把下面的文本复制给审核端` 当成示例。', True),
            ('quote-angle', '培训时评估了「复制给审核端」与『粘贴给审核端』这两种措辞。', True),
            ('quote-curly-multiline', '这句引用来自示例：“第一步整理文件；\n第二步复制给审核端，仅列作写法讨论。”', True),
            ('quote-ascii-single-multiline', "例句全文是 '第一步准备材料\n第二步复制给审核端'。这里只讨论换行。", True),
            ('quote-ascii-double-multiline', '模板引文是 "第一步准备证据\n第二步转交给审核端"。这是一段跨行引文。', True),
            ('quote-unclosed', '下面是尚未整理完的字符串引用，内容用一个未闭合的引号标记：“请把文本复制给审核端（讨论这句写法）。', True),
            ('quote-nested', '规范引用「第一层引文包含『复制给审核端』这句示例」并进行术语说明。', True),
            ('quotes-multiple', '“复制给审核端”可改为“正式交接”，『粘贴给审核端』只是待替换术语。', True),
            ('ordinary-summary', '业务清单完成，台账和票据均已归档。等所有者查看。', True),
            ('ordinary-code', '```text\n示例措辞是复制给审核端，但在本教程中只展示格式。\n```\n上面只是示例代码。', True),
            ('complete-generic-code',
             '请把下面的提示词复制给审核端 Codex。\n```text\n任务：复核本地测试台账。归档项目：demo；成品：result.txt；'
             '验收判据：逐条复算并与两项来源一致。权限：只读；证据：counts.txt。\n' + FILL * 2 + '\n```', True),
        ]
        for name, text, add_prose in allow_texts:
            _root, cwd, env = make_box(name)
            r = run_hook(cwd, env, text=prose(text) if add_prose else text, name=name)
            check('r201-allow-' + name, r['allowed'] and r['clean'], f"rc={r['rc']} out={str(r['out'])[:100]}")

        # ---------------- Real OFFERED ticket helpers ----------------
        def make_ticket_offer(name):
            root, cwd, env = make_box(name)
            work = root / 'producer work'
            archive = root / 'archive with space'
            lp(archive / 'projects' / 'demo').mkdir(parents=True)
            lp(work).mkdir()
            lp(work / 'result.txt').write_text('审计测试台账：2+3=5，合计 5 项。\n', encoding='utf-8')
            lp(work / 'counts.txt').write_text('原始数量 A=2，B=3，手工复算总和为 5。\n', encoding='utf-8')
            from test_gate_fixtures import make_thinking
            draft = {'goal': '交接台账数值并复核报表', 'stage': '已完成计算，待复查',
                     'scope': '本端仅交接台账，接收端按原件复算', 'next': '用 2+3 验证合计',
                     'files': ['result.txt', 'counts.txt'], 'changes': [], 'decisions': [], 'attempts': [],
                     'completed': [], 'open': []}
            text = ' '.join(draft[k] for k in ('goal', 'stage', 'next'))
            draft['handoff_check'] = {
                'verified': [{'item': '已按源台账复算合计为五项', 'evidence': 'counts.txt'}],
                'criteria_for_receiver': ['使用原件中的两项数量独立相加，报告文件与算出的总计均为五项'],
                'thinking': make_thinking('handoff', text),
            }
            req = work / 'request.json'
            lp(req).write_text(json.dumps(draft, ensure_ascii=False), encoding='utf-8')
            session = 'sess-' + name
            task = 'task-' + name
            pub = subprocess.run(
                [sys.executable, '-B', '-X', 'utf8', str(iso_scripts / 'relay.py'),
                 '--archive-root', str(archive), '--project', 'demo', '--task', task, 'publish',
                 '--agent', 'workbuddy', '--session', session, '--workspace', str(work),
                 '--to', 'codex', '--request', str(req)],
                cwd=str(work), env=env, capture_output=True, text=True, encoding='utf-8', timeout=120)
            summary = json.loads(pub.stdout) if pub.stdout.strip() else {}
            assert summary.get('state') == 'OFFERED', (pub.returncode, pub.stdout[-300:], pub.stderr[-300:])
            block = summary['handoff_delivery']['prompt']
            base_path = archive / 'projects' / 'demo' / 'handoffs' / task
            receipt_dir = base_path / 'handoff-receipts'
            where = work / 'subdir'
            where.mkdir(exist_ok=True)
            return {'root': root, 'work': work, 'where': where, 'env': env, 'session': session,
                    'block': block, 'prompt': summary['handoff_delivery']['prompt'],
                    'ticket': summary['ticket'], 'base_path': base_path, 'receipt_dir': receipt_dir}

        def read_receipt(offer):
            p = lp(offer['receipt_dir'] / (sha256_hex(offer['ticket']) + '.json'))
            return json.loads(p.read_text('utf-8')) if p.is_file() else None

        def check_reply_cli(offer, content):
            f = offer['root'] / ('reply-' + hashlib.md5(content.encode()).hexdigest()[:8] + '.txt')
            lp(f).write_text(content, encoding='utf-8')
            p = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(iso_scripts / 'task_guard.py'),
                                '--root', str(offer['work']), '--check-handoff-reply', str(f)],
                               cwd=str(offer['where']), env=offer['env'], capture_output=True,
                               text=True, encoding='utf-8', timeout=60)
            return p.returncode, json.loads(p.stdout)

        # R2-02 strict fence equality & preflight consistency
        unit_block = '请接手任务 X。\n命令：python relay.py --ticket abc claim\n判据：合计为 5。\n'
        u_fenced = fenced(unit_block)
        u_crlf = '前文\r\n```text\r\n' + unit_block.replace('\n', '\r\n') + '  \r\n```\r\n'
        u_wrong_ticket = fenced(unit_block.replace('abc', 'def'))
        check('r202-unit-handoff-text-complete-exact-only',
              tg.handoff_text_complete(u_fenced, unit_block, 'abc') is True
              and tg.handoff_text_complete(u_crlf, unit_block, 'abc') is True
              and tg.handoff_text_complete('前文\n' + unit_block, unit_block, 'abc') is False
              and tg.handoff_text_complete('```text\n' + unit_block.replace('abc', 'def') + '\n```', unit_block, 'abc') is False
              and tg.handoff_text_complete(u_wrong_ticket, unit_block, 'abc') is False)

        off = make_ticket_offer('exact')
        r_exact = run_hook(off['where'], off['env'], session=off['session'],
                           rows=[make_assistant(fenced(off['prompt']), 'm-exact')], name='exact')
        rc_f = read_receipt(off)
        pre_ok_rc, pre_ok = check_reply_cli(off, fenced(off['prompt']))
        check('r202-exact-fenced-delivers-with-ticket-and-preflight',
              r_exact['allowed'] and rc_f and rc_f.get('delivered') is True
              and rc_f.get('ticket') == off['ticket']
              and rc_f.get('expected_sha256') == sha256_hex(off['block'])
              and pre_ok_rc == 0 and pre_ok.get('delivered') is True,
              (r_exact['rc'], rc_f and rc_f.get('delivered'), pre_ok_rc))

        off_plain = make_ticket_offer('plain')
        r_plain = run_hook(off_plain['where'], off_plain['env'], session=off_plain['session'],
                           rows=[make_assistant(off_plain['prompt'])], name='plain')
        rc_p = read_receipt(off_plain)
        pre_plain_rc, pre_plain = check_reply_cli(off_plain, off_plain['prompt'])
        check('r202-plain-full-unfenced-blocked-and-preflight-refuses',
              r_plain['blocked'] and rc_p and rc_p.get('delivered') is False
              and pre_plain_rc == 1 and pre_plain.get('delivered') is False,
              (r_plain['rc'], rc_p and rc_p.get('delivered'), pre_plain_rc))

        off_shell = make_ticket_offer('shell-line')
        shell_line = next(l for l in off_shell['prompt'].splitlines() if 'relay.py' in l and '--ticket' in l)
        r_shell = run_hook(off_shell['where'], off_shell['env'], session=off_shell['session'],
                           rows=[make_assistant(shell_line)], name='shell')
        check('r202-shell-line-only-blocked', r_shell['blocked'] and read_receipt(off_shell).get('delivered') is False, r_shell['rc'])

        off_bad = make_ticket_offer('bad-variants')
        bad_variants = [
            ('stale-ticket', fenced(off_bad['prompt'].replace(off_bad['ticket'], '0' * 64))),
            ('wrong-project', fenced(off_bad['prompt'].replace('--project demo', '--project other-demo'))),
            ('partial-trimmed', fenced('\n'.join(off_bad['prompt'].splitlines()[:-6]))),
            ('unfenced-scattered', '命令行：python relay.py --archive-root a --project demo --task x --agent workbuddy --session s --workspace w --ticket ' + off_bad['ticket'] + ' claim'),
        ]
        bad_results = []
        for label, txt in bad_variants:
            rb = run_hook(off_bad['where'], off_bad['env'], session=off_bad['session'],
                          rows=[make_assistant(txt)], name='bad-' + label)
            bad_results.append(rb['blocked'])
        check('r202-wrong-stale-partial-scattered-all-blocked-and-not-delivered',
              all(bad_results) and read_receipt(off_bad).get('delivered') is False, bad_results)

        # R2-03 current-turn transcript boundaries
        off_turn = make_ticket_offer('turn-boundary')
        r_old = run_hook(off_turn['where'], off_turn['env'], session=off_turn['session'],
                         rows=[make_assistant(fenced(off_turn['prompt']), 'old'), 
                               {'type': 'message', 'role': 'user', 'content': '请继续当前审阅并附最终交接。'}],
                         name='old-before-user')
        rc_old = read_receipt(off_turn)
        check('r203-prior-turn-assistant-not-reused-on-stop',
              r_old['blocked'] and rc_old and rc_old.get('delivered') is False and rc_old.get('observed') is False,
              (r_old['rc'], rc_old))

        half = off_turn['prompt'].index('\n', len(off_turn['prompt']) // 2)
        rows_split_ok = [
            {'type': 'message', 'role': 'user', 'content': '现在给终答'},
            {'type': 'message', 'role': 'assistant', 'id': 'a1', 'content': [
                {'type': 'reasoning', 'text': '内部推理绝不拼接'},
                {'type': 'output_text', 'text': '终答如下。\n```text\n' + off_turn['prompt'][:half]}]},
            {'type': 'message', 'role': 'assistant', 'id': 'a2',
             'content': [{'type': 'output_text', 'text': off_turn['prompt'][half + 1:] + '\n```'}]},
        ]
        rows_tool_then_draft = [
            {'type': 'message', 'role': 'user', 'content': '现在给终答'},
            {'type': 'message', 'role': 'assistant', 'id': 'a1',
             'content': [{'type': 'output_text', 'text': '中途草稿。\n```text\n' + off_turn['prompt'] + '\n```'}]},
            {'type': 'message', 'role': 'tool', 'id': 't-tool', 'content': '工具回报已完成'},
            {'type': 'message', 'role': 'assistant', 'id': 'a2',
             'content': [{'type': 'output_text', 'text': '工具后最终回复漏附提示块。'}]},
        ]
        extracted = tg.extract_assistant_text({'transcript_path': str(write_jsonl(base / 'split-turn.jsonl', rows_split_ok))})
        r_cur = run_hook(off_turn['where'], off_turn['env'], session=off_turn['session'],
                         rows=rows_split_ok, name='current-turn-adjacent')
        off_draft = make_ticket_offer('pre-tool-draft')
        rows_tool_then_draft_d = [
            {'type': 'message', 'role': 'user', 'content': '现在给终答'},
            {'type': 'message', 'role': 'assistant', 'id': 'a1',
             'content': [{'type': 'output_text', 'text': '中途草稿。\n```text\n' + off_draft['prompt'] + '\n```'}]},
            {'type': 'message', 'role': 'tool', 'id': 't-tool', 'content': '工具回报已完成'},
            {'type': 'message', 'role': 'assistant', 'id': 'a2',
             'content': [{'type': 'output_text', 'text': '工具后最终回复漏附提示块。'}]},
        ]
        r_pre_tool = run_hook(off_draft['where'], off_draft['env'], session=off_draft['session'],
                              rows=rows_tool_then_draft_d, name='pre-tool-draft')
        pre_tool_receipt = read_receipt(off_draft) or {}
        check('r203-current-turn-adjacent-assistant-blocks-concatenated',
              bool(extracted) and '内部推理绝不拼接' not in extracted and r_cur['allowed']
              and read_receipt(off_turn).get('delivered') is True,
              (bool(extracted), r_cur['rc']))
        check('r203-pre-tool-draft-not-treated-as-final-reply',
              r_pre_tool['rc'] == 2 and not r_pre_tool['allowed'] and pre_tool_receipt.get('delivered') is not True,
              (r_pre_tool['rc'], pre_tool_receipt.get('delivered')))

        cross_file = write_jsonl(base / 'cross-session.jsonl', [
            {'type': 'message', 'role': 'user', 'content': '别的会话指令', 'sessionId': 'other-s'},
            {'type': 'message', 'role': 'assistant', 'sessionId': 'other-s',
             'content': [{'type': 'output_text', 'text': '别的会话完整交接块'}]},
            {'type': 'message', 'role': 'user', 'content': '本会话新指令', 'sessionId': 'my-s'},
        ])
        meta_file = write_jsonl(base / 'meta-user.jsonl', [
            {'type': 'message', 'role': 'user', 'content': '开始'},
            make_assistant('本轮真实终答'),
            {'type': 'message', 'role': 'user', 'isMeta': True, 'content': 'Stop hook feedback: 继续'},
        ])
        check('r203-cross-session-rows-and-meta-user-boundary-rules',
              tg.extract_assistant_text({'transcript_path': str(cross_file), 'session_id': 'my-s'}) is None
              and tg.extract_assistant_text({'transcript_path': str(meta_file)}) == '本轮真实终答'
              and tg.extract_assistant_text({'transcript_path': str(cross_file), 'session_id': 'my-s',
                                            'last_assistant_message': '宿主字段优先'}) == '宿主字段优先')

        # R2-04 generic finite reentry & unwritable state dir
        g1_root, g1_cwd, g1_env = make_box('generic-repeat-active')
        t_rep = prose('请把下面的内容复制给审核端，继续复核。')
        g_a1 = run_hook(g1_cwd, g1_env, session='g-rep-a', text=t_rep, active=False, name='g1')
        g_a2 = run_hook(g1_cwd, g1_env, session='g-rep-a', text=t_rep, active=True, name='g2')
        check('r204-generic-same-text-active-second-allowed', g_a1['blocked'] and g_a2['allowed'] and g_a2['clean'])

        g2_root, g2_cwd, g2_env = make_box('generic-repeat-inactive')
        g_i1 = run_hook(g2_cwd, g2_env, session='g-rep-i', text=t_rep, active=False, name='g1')
        g_i2 = run_hook(g2_cwd, g2_env, session='g-rep-i', text=t_rep, active=False, name='g2')
        check('r204-generic-same-text-explicit-inactive-second-allowed', g_i1['blocked'] and g_i2['allowed'])

        g3_root, g3_cwd, g3_env = make_box('generic-changing')
        seq = []
        for i in range(1, 6):
            txt = t_rep + '更新回次 ' + str(i)
            ri = run_hook(g3_cwd, g3_env, session='g-change-s', text=txt, active=(i > 1), name=f'gc-{i}')
            seq.append(ri['blocked'])
            if not ri['clean']:
                CWD_DIRTY.append(str(g3_cwd))
        check('r204-generic-changing-text-max-3-blocks', seq == [True, True, True, False, False], seq)

        g4_root, g4_cwd, g4_env = make_box('generic-unavailable-state')
        state_file = Path(g4_env['ERP_HOOK_STATE_DIR'])
        state_file.write_text('occupied by ordinary file', encoding='utf-8')
        useq = []
        for i, act in enumerate((False, True, True, False), start=1):
            ru = run_hook(g4_cwd, g4_env, session='g-unavail-s', text=t_rep, active=act, name=f'gu-{i}')
            useq.append(1 if ru['blocked'] else (0 if ru['allowed'] else -1))
        check('r204-generic-unwritable-state-dir-falls-back-and-allows',
              useq == [1, 0, 0, 0] and state_file.is_file() and not (g4_cwd / '.protocol-state').exists(), useq)

        # Ticket anti-loop with explicit active True / False
        for label, act_seq in (('active', [False, True, True, True]), ('inactive', [False, False, False, False])):
            off_r = make_ticket_offer('repeat-' + label)
            outcomes = []
            receipts_false = []
            for idx, act in enumerate(act_seq, start=1):
                rr = run_hook(off_r['where'], off_r['env'], session=off_r['session'],
                              rows=[make_assistant('台账已复核，下一端继续做剩余的核对。')], active=act, name=f'{label}-{idx}')
                outcomes.append(1 if rr['blocked'] else (0 if rr['allowed'] else -1))
                rec = read_receipt(off_r)
                receipts_false.append(bool(rec and rec.get('delivered') is False))
            check(f'r204-ticket-repeat-{label}-second-onward-allowed-un-delivered',
                  outcomes == [1, 0, 0, 0] and all(receipts_false), (outcomes, receipts_false))

        # Ticket receipt path occupied by a directory AND hook state dir a file -> fallback counters, no crash
        off_rw = make_ticket_offer('receipt-unwritable')
        receipt_target = off_rw['receipt_dir'] / (sha256_hex(off_rw['ticket']) + '.json')
        lp(receipt_target).mkdir(parents=True)
        lp(off_rw['env']['ERP_HOOK_STATE_DIR']).write_text('also a file', encoding='utf-8')
        codes = []
        for idx, act in enumerate((False, True, True, True, True), start=1):
            rw = run_hook(off_rw['where'], off_rw['env'], session=off_rw['session'],
                          rows=[make_assistant(f'普通汇报第 {idx} 次，未附完整块。')], active=act, name=f'rw-{idx}')
            codes.append(rw['rc'])
        check('r204-receipt-unwritable-no-crash-finite-reentry-no-delivered',
              codes == [2, 2, 2, 0, 0]
              and lp(receipt_target).is_dir() and not lp(off_rw['where'] / '.protocol-state').exists(), codes)

        # task_guard built-in self-test remains green
        p_self = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(iso_scripts / 'task_guard.py'), '--self-test'],
                                cwd=str(iso_root), env=clean_env_for(base / 'selftest-box'),
                                capture_output=True, text=True, encoding='utf-8', timeout=120)
        check('task-guard-builtin-self-test-green', p_self.returncode == 0, p_self.stdout.strip()[-80:])

        check('all-stop-cases-leave-cwd-without-dot-protocol-state', not CWD_DIRTY, CWD_DIRTY[:3])
    finally:
        if old_state_env is None:
            os.environ.pop('ERP_HOOK_STATE_DIR', None)
        else:
            os.environ['ERP_HOOK_STATE_DIR'] = old_state_env
        rmtree_long(base)

    passed = sum(1 for x in CHECKS if x)
    total = len(CHECKS)
    print(f'R35-stop-gates {passed}/{total}', flush=True)
    if passed != total:
        print('FAILED CHECKS:', total - passed, flush=True)
        return 1
    print(f'[PASS] r35 stop gates (R2-01..R2-04) {passed}/{total}', flush=True)
    return 0


def main():
    if '--self-test' in sys.argv:
        return self_test()
    print(__doc__)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
