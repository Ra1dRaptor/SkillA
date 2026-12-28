#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R37 convergence/closure regression: round-3 seven remaining blockers (R1-02, R1-03, R2-02, R2-03,
R3-01, R4-05, R5-01). Self-contained; all subprocesses strip PYTHONPATH and isolate HOME/TEMP.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import hook_install as hi  # noqa: E402
import task_guard as tg  # noqa: E402
from test_gate_fixtures import make_thinking  # noqa: E402
import test_r35_core_gates as fx  # noqa: E402
from protocol_lib import quality, repair_gate  # noqa: E402

CHECKS = []


def check(name, ok, detail=''):
    CHECKS.append(bool(ok))
    print('[PASS]' if ok else '[FAIL]', name, str(detail)[:220], flush=True)


def run_py(script, args, cwd, env, stdin=None, timeout=90):
    p = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(script)), *[str(a) for a in args]],
                       cwd=str(cwd), env=env, input=stdin, capture_output=True, text=True,
                       encoding='utf-8', timeout=timeout)
    try:
        body = json.loads(p.stdout)
    except (ValueError, TypeError):
        body = {}
    return p.returncode, body, p.stdout or '', p.stderr or ''


def base_env(root):
    e = {k: v for k, v in os.environ.items() if k.upper() != 'PYTHONPATH'}
    home = root / 'fake-home'
    home.mkdir(parents=True, exist_ok=True)
    e.update({'PYTHONUTF8': '1', 'PYTHONDONTWRITEBYTECODE': '1', 'CODEBUDDY_SAFE_DELETE_ENABLED': '0',
              'HOME': str(home), 'USERPROFILE': str(home), 'TEMP': str(root), 'TMP': str(root),
              'TMPDIR': str(root), 'ERP_HOOK_STATE_DIR': str(root / 'hs')})
    return e


def section_r1(root):
    sdir = SCRIPTS
    # R1-02: external save during tx + second target PermissionError, 4 combinations.
    for mode in ('install', 'uninstall'):
        for idx in (0, 1):
            sub = root / f'tx-{mode}-{idx}'
            sub.mkdir(parents=True)
            a, b = sub / 'wb/settings.json', sub / 'cb/settings.json'
            for p in (a, b):
                p.parent.mkdir(parents=True)
                p.write_text(json.dumps({'theme': 'initial', 'hooks': {'Notification': []}}) + '\n', encoding='utf-8')
            if mode == 'uninstall':
                hi.install(a, sdir)
                hi.install(b, sdir)
            prev_a, prev_b = a.read_bytes(), b.read_bytes()
            saved_file = (a, b)[idx]
            untouched = (b, a)[idx]
            prev_untouched = prev_b if untouched == b else prev_a
            real_w = hi._write_atomic
            app_raw = {}

            def inter(t, payload, _saved=saved_file):
                if Path(t) == a and not app_raw:
                    real_w(t, payload)
                    cur = json.loads(_saved.read_text('utf-8-sig'))
                    cur['theme'] = 'external save during tx'
                    raw = (json.dumps(cur, ensure_ascii=False) + '\n').encode('utf-8')
                    app_raw['raw'] = raw
                    real_w(_saved, raw)
                    return
                if Path(t) == b:
                    raise PermissionError('simulated second replace failure')
                real_w(t, payload)

            err = None
            with patch.object(hi, 'default_settings_paths', return_value=[a, b]), \
                    patch.object(hi, 'default_settings_path', return_value=a), \
                    patch.object(hi, '_write_atomic', side_effect=inter):
                try:
                    hi.install(scripts_dir=sdir) if mode == 'install' else hi.uninstall()
                except Exception as exc:  # noqa: BLE001
                    err = exc
            check(f'r37-R1-02-{mode}-extsave-{idx}-preserved',
                  err is not None and saved_file.read_bytes() == app_raw.get('raw') and untouched.read_bytes() == prev_untouched,
                  f'err={type(err).__name__ if err else None}')

    # Pure second-target failure without external save still rolls back both targets and re-raises PermissionError.
    sub = root / 'pure-rb'
    a, b = sub / 'wb/settings.json', sub / 'cb/settings.json'
    for p in (a, b):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"theme":"orig"}\n', encoding='utf-8')
    ba, bb = a.read_bytes(), b.read_bytes()
    real_w = hi._write_atomic

    def fail_b(t, payload):
        if Path(t) == b:
            raise PermissionError('pure second failure')
        real_w(t, payload)

    pure_err = None
    with patch.object(hi, 'default_settings_paths', return_value=[a, b]), \
            patch.object(hi, 'default_settings_path', return_value=a), \
            patch.object(hi, '_write_atomic', side_effect=fail_b):
        try:
            hi.install(scripts_dir=sdir)
        except Exception as exc:  # noqa: BLE001
            pure_err = exc
    check('r37-R1-02-pure-second-failure-full-rollback', isinstance(pure_err, PermissionError)
          and a.read_bytes() == ba and b.read_bytes() == bb)

    # R1-03: concurrent external save during install survives later public CLI uninstall (exists True & False).
    for existed in (True, False):
        sub = root / f'cu-{existed}'
        first, second = sub / 'f/settings.json', sub / 's/settings.json'
        first.parent.mkdir(parents=True)
        second.parent.mkdir(parents=True)
        first.write_text('{"theme":"initial","hooks":{"Notification":[]}}\n', encoding='utf-8')
        if existed:
            second.write_text('{"theme":"initial","hooks":{"Notification":[]}}\n', encoding='utf-8')
        pref = b'{"theme":"new application preference","hooks":{"Notification":[]}}\n'
        real_w2 = hi._write_atomic
        did = []

        def save_second(t, payload):
            real_w2(t, payload)
            if Path(t) == first and not did:
                real_w2(second, pref)
                did.append(True)

        with patch.object(hi, 'default_settings_paths', return_value=[first, second]), \
                patch.object(hi, 'default_settings_path', return_value=first), \
                patch.object(hi, '_write_atomic', side_effect=save_second):
            hi.install(scripts_dir=sdir)
        env = base_env(sub)
        rc_u, body_u, _, _ = run_py(sdir / 'hook_install.py', ['--settings', second, '--uninstall'], sub, env)
        after = json.loads(second.read_text('utf-8')) if second.is_file() else {}
        check(f'r37-R1-03-concurrent-save-uninstall-existed-{existed}',
              rc_u == 0 and second.is_file() and after.get('theme') == 'new application preference'
              and after.get('hooks') == {'Notification': []}, f'rc={rc_u} theme={after.get("theme")}')

    # R1-03 damaged backup: edited valid-JSON backup must not replace theme with bogus value.
    bd = root / 'badbak'
    bd.mkdir()
    bs = bd / 'settings.json'
    bs.write_text('{"theme":"original","hooks":{"Notification":[]}}\n', encoding='utf-8')
    env = base_env(bd)
    assert run_py(sdir / 'hook_install.py', ['--settings', bs, '--install', '--scripts-dir', sdir], bd, env)[0] == 0
    baks = list(bd.glob('settings-backup-*.json'))
    assert len(baks) == 1
    baks[0].write_text('{"theme":"forged theme","hooks":{"Notification":[]}}\n', encoding='utf-8')
    before_u = bs.read_bytes()
    rc_db, _, _, _ = run_py(sdir / 'hook_install.py', ['--settings', bs, '--uninstall'], bd, env)
    val_db = json.loads(bs.read_text('utf-8-sig')).get('theme') if bs.is_file() else None
    check('r37-R1-03-tampered-backup-not-trusted',
          (rc_db == 0 and val_db == 'original') or (rc_db != 0 and bs.read_bytes() == before_u))


def _offer_plain(archive, work, env, label):
    work.mkdir(parents=True, exist_ok=True)
    (work / 'result.txt').write_text('台账 A=2，B=3，合计 total=5。\n', encoding='utf-8')
    (work / 'counts.txt').write_text('原始数量 A=2，B=3，手工复算总和为 5。\n', encoding='utf-8')
    draft = {'goal': '交接台账合计并复核', 'stage': '已完成台账复算', 'scope': '本端仅交合计', 'next': '独立复算 2+3',
             'files': ['result.txt'], 'changes': [], 'decisions': [], 'attempts': [],
             'completed': [{'item': '台账合计复算为5', 'evidence': 'counts.txt'}], 'open': [],
             'handoff_check': {
                 'verified': [{'item': '台账合计复算为5', 'evidence': 'counts.txt'}],
                 'criteria_for_receiver': ['读取 counts.txt 与 result.txt 核对合计 total=5 与原件一致'],
                 'thinking': make_thinking('handoff', '交接台账合计并复核'),
             }}
    rf = work.parent / f'req-{label}.json'
    rf.write_text(json.dumps(draft, ensure_ascii=False), encoding='utf-8')
    rc, body, _, _ = run_py(SCRIPTS / 'relay.py', [
        '--archive-root', archive, '--project', 'demo', '--task', label, 'publish', '--agent', 'workbuddy',
        '--session', 'sess-' + label, '--workspace', work, '--to', 'codex', '--request', rf], work, env)
    return rc, body, draft


def _stop_and_precheck(root, task, offer_body, sess, work, env, text, label):
    sub = work / ('sub-' + label)
    sub.mkdir(parents=True, exist_ok=True)
    block = offer_body['handoff_delivery']['prompt']
    tr = sub / (label + '.jsonl')
    rows = [{'type': 'message', 'role': 'user', 'id': 'u1', 'content': '请附交接提示'},
            {'type': 'message', 'role': 'assistant', 'id': 'a-final', 'content': [{'type': 'output_text', 'text': text}]}]
    tr.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
    ev = {'hook_event_name': 'Stop', 'session_id': sess, 'cwd': str(sub), 'stop_hook_active': False,
          'transcript_path': str(tr)}
    rc_s, out_s, _, _ = run_py(SCRIPTS / 'hooks.py', ['--hook', '--erp-hook', '--hook-host', 'ide'], sub, env,
                               stdin=json.dumps(ev, ensure_ascii=False))
    fpath = sub / (label + '-reply.md')
    fpath.write_text(text, encoding='utf-8')
    rc_p, body_p, _, _ = run_py(SCRIPTS / 'task_guard.py', ['--root', work, '--check-handoff-reply', fpath], sub, env)
    rdir = Path(offer_body['archive_snapshot']).parents[1] / 'handoff-receipts'
    receipts = [json.loads(p.read_text('utf-8')) for p in rdir.glob('*.json')] if rdir.is_dir() else []
    delivered_recs = [r for r in receipts if r.get('ticket') == offer_body['ticket'] and r.get('delivered') is True]
    text_sha = hashlib.sha256(text.encode('utf-8')).hexdigest()
    bound = bool(delivered_recs) and any(r.get('assistant_text_sha256') == text_sha for r in delivered_recs)
    return rc_s, rc_p, body_p.get('delivered'), bound


def section_r2(root):
    archive = root / 'arch-r2'
    assert run_py(SCRIPTS / 'workbench.py', ['--archive-root', archive, 'init', '--project', 'demo'], root, base_env(root))[0] == 0
    # Ordinary publish dual surfaces.
    w1 = root / 'prod1'
    env1 = base_env(root / 'env1')
    rc, offer, _ = _offer_plain(archive, w1, env1, 'r37-ord')
    assert rc == 0 and offer.get('state') == 'OFFERED', offer
    p_text = offer['handoff_delivery']['prompt']
    stored = (Path(offer['archive_snapshot']) / '复制给下一端.txt').read_text('utf-8')
    fence_p = '```text\n' + p_text.rstrip() + '\n```\n'
    rc_s1, rc_p1, d_p1, bound1 = _stop_and_precheck(root, 'r37-ord', offer, 'sess-r37-ord', w1, env1, fence_p, 'ok')
    # Negative: missing segment (drop 当前动作 line) must fail both precheck and Stop.
    # Run negative on a separate fresh ticket so prior delivered receipt never masks it.
    w1n = root / 'prod1-neg-t'
    rc2, offer_neg, _ = _offer_plain(archive, w1n, base_env(root / 'env1n'), 'r37-ord-neg')
    pn = offer_neg['handoff_delivery']['prompt']
    bad_n = '```text\n' + '\n'.join(ln for ln in pn.rstrip().splitlines() if not ln.startswith('当前动作：')) + '\n```\n'
    rc_s2, rc_p2, d_p2, bound2 = _stop_and_precheck(root, 'r37-ord-neg', offer_neg, 'sess-r37-ord-neg', w1n,
                                                    base_env(root / 'env1n'), bad_n, 'neg')
    check('r37-R2-02-ordinary-dual-source-identical-and-delivered',
          p_text == stored and rc_s1 == 0 and rc_p1 == 0 and d_p1 is True and bound1,
          f'same={p_text == stored} stop={rc_s1} pre={rc_p1}')
    check('r37-R2-02-missing-section-fence-rejected-both',
          rc_s2 == 2 and rc_p2 == 1 and d_p2 is False and not bound2, f'stop={rc_s2} pre={rc_p2}')

    # Review return OFFERED dual surfaces.
    t_ret = 'r37-ret'
    w0 = fx.init_proj(root / 'r2q', t_ret, 'total=100\n', criterion='total=105')
    fx.ENV.update({k: v for k, v in base_env(root / 'fxenv').items() if k in ('TEMP', 'TMP', 'HOME', 'USERPROFILE', 'ERP_HOOK_STATE_DIR')})
    archive_q = root / 'arch-r2q'
    run_py(SCRIPTS / 'workbench.py', ['--archive-root', archive_q, 'init', '--project', 'demo'], root, fx.ENV)
    fx.run_cli('workbench.py', '--archive-root', archive_q, 'init', '--project', 'demo')
    fx.relay = fx.relay  # use custom runner below with clean env
    def rcall(task, action, work, agent, session, req=None, ticket=None, receiver=None):
        Path(work).mkdir(parents=True, exist_ok=True)
        args = ['--archive-root', archive_q, '--project', 'demo', '--task', task, action,
                '--agent', agent, '--session', session, '--workspace', work]
        if ticket:
            args += ['--parent-ticket' if action == 'publish' else '--ticket', ticket]
        if action == 'publish' and receiver:
            args += ['--to', receiver]
        reqp = Path(work).parent / f'req-{task}-{action}-{len(list(Path(work).parent.glob("req-*.json")))}.json'
        if req is not None:
            reqp.write_text(json.dumps(req, ensure_ascii=False), encoding='utf-8')
            args += ['--request', reqp]
        p = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'relay.py'), *map(str, args)],
                           cwd=str(work), env=fx.ENV, capture_output=True, text=True, encoding='utf-8', timeout=90)
        return p.returncode, json.loads(p.stdout) if p.stdout.strip().startswith('{') else {}
    rc_p0, plan_b = rcall(t_ret, 'prepare', w0, 'workbuddy', 'p0',
                          {'goal': '金额105', 'producer': 'workbuddy', 'reviewer': 'codex', 'items': ['E-01'], 'artifacts': ['out.txt']})
    plan = plan_b['plan']
    (w0 / 'init.log').write_text('初版100\n', encoding='utf-8')
    fx.close_e01(w0, 'init.log')
    assert rcall(t_ret, 'self-check', w0, 'workbuddy', 'p0',
                 {'checks': [{'id': 'E-01', 'observed': '初版100', 'evidence': 'init.log'}],
                  'thinking': make_thinking('self_check', quality._task_text(plan, {})),
                  'hidden_audit': fx.f34.manual_audit(w0, 'q0')})[0] == 0
    off_q = rcall(t_ret, 'publish', w0, 'workbuddy', 'p0', fx.draft_for(plan['goal'], 'init.log'), receiver='codex')[1]
    cl_q = rcall(t_ret, 'claim', root / 'r2q-claim', 'codex', 'c1', ticket=off_q['ticket'], req=None)
    rw_q = Path(cl_q[1]['continuation_workspace'])
    (rw_q / 'fail.log').write_text('实测 total=100 不符\n', encoding='utf-8')
    rev_q = {'checks': [{'id': 'E-01', 'outcome': 'fail', 'observed': 'total=100', 'expected': 'total=105', 'next': '改为105',
                         'evidence': 'fail.log', 'pass_test': {'verify_by': '读取 out.txt 核对 total 字段',
                                                              'positive': 'total=105 且原入口退出码为 0',
                                                              'negative': 'total=100 或缺少 total 字段时拒绝'}}],
             'thinking': make_thinking('review', quality._task_text(plan, {})), 'scope_freeze_ack': True,
             'resubmit_conditions': ['直接读取 out.txt 核对 total 精确等于 105 再送审']}
    rc_rv, ret_body = rcall(t_ret, 'review', rw_q, 'codex', 'c1', rev_q, ticket=off_q['ticket'])
    assert rc_rv == 0 and ret_body.get('state') == 'OFFERED', ret_body
    snap_ret = Path(ret_body['archive_snapshot'])
    rp_text = ret_body['handoff_delivery']['prompt']
    rs_text = (snap_ret / '复制给下一端.txt').read_text('utf-8')
    # Run precheck/Stop BEFORE producer claim while ticket is OFFERED and producer w0 has relay-outgoing link.
    rdir_b = Path(archive_q) / 'projects/demo/handoffs' / t_ret / 'handoff-receipts'
    sub_b = rw_q / 'stop-cwd'
    sub_b.mkdir(parents=True, exist_ok=True)
    env_b = fx.ENV
    tr_b = sub_b / 't.jsonl'
    fence_r = '```text\n' + rp_text.rstrip() + '\n```'
    tr_b.write_text(json.dumps({'type': 'message', 'role': 'user', 'id': 'u', 'content': '继续'}) + '\n' +
                    json.dumps({'type': 'message', 'role': 'assistant', 'id': 'm-fin', 'content': [{'type': 'output_text', 'text': fence_r}]}) + '\n',
                    encoding='utf-8')
    ev_b = {'hook_event_name': 'Stop', 'session_id': 'p1', 'cwd': str(sub_b), 'stop_hook_active': False, 'transcript_path': str(tr_b)}
    rc_sb, out_sb, _, _ = run_py(SCRIPTS / 'hooks.py', ['--hook', '--erp-hook', '--hook-host', 'ide'], sub_b, env_b,
                                 stdin=json.dumps(ev_b, ensure_ascii=False))
    f_b = sub_b / 'r.md'
    f_b.write_text(fence_r, encoding='utf-8')
    # precheck resolves relay-outgoing from producer w0; pass --root w0.
    rc_pb, bp_b, _, _ = run_py(SCRIPTS / 'task_guard.py', ['--root', w0, '--check-handoff-reply', f_b], sub_b, env_b)
    check('r37-R2-02-review-return-dual-source-identical',
          rp_text == rs_text and rc_sb == 0 and rc_pb == 0 and bp_b.get('delivered') is True,
          f'same={rp_text == rs_text} stop={rc_sb} pre={rc_pb}')

    # R2-03 message boundary cases on ordinary OFFERED.
    w3 = root / 'prod-r203'
    env3 = base_env(root / 'env3')
    rc3, off3, _ = _offer_plain(archive, w3, env3, 'r37-203')
    blk = '```text\n' + off3['handoff_delivery']['prompt'].rstrip() + '\n```'
    u = {'type': 'message', 'role': 'user', 'id': 'u1', 'content': '继续'}

    def stop_rows(tag, rows):
        sub = w3 / tag
        sub.mkdir(parents=True, exist_ok=True)
        tr = sub / 't.jsonl'
        tr.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
        ev = {'hook_event_name': 'Stop', 'session_id': 'sess-r37-203', 'cwd': str(sub), 'stop_hook_active': False, 'transcript_path': str(tr)}
        rc_h, _, _, _ = run_py(SCRIPTS / 'hooks.py', ['--hook', '--erp-hook', '--hook-host', 'ide'], sub, env3,
                               stdin=json.dumps(ev, ensure_ascii=False))
        rdir = Path(off3['archive_snapshot']).parents[1] / 'handoff-receipts'
        recs = [json.loads(p.read_text('utf-8')) for p in rdir.glob('*.json')]
        return rc_h, [r.get('delivered') for r in recs]

    rc_a, del_a = stop_rows('preview-diff-id', [u, tg_row('预览\n' + blk, 'p-msg'), tg_row('只有结果正文。', 'f-msg')])
    rc_b, del_b = stop_rows('tool-no-final', [u, tg_row('预览\n' + blk, 'd-msg'),
                                             {'type': 'message', 'role': 'tool', 'id': 't1', 'content': 'done'}])
    rc_c, del_c = stop_rows('final-has-block', [u, tg_row('进度摘要', 'p2-msg'), tg_row('终答。\n' + blk, 'f2-msg')])
    cut = blk.index('\n')
    rc_d, del_d = stop_rows('split-fence-cont', [u, tg_row(blk[:cut], 's1'), tg_row(blk[cut + 1:], 's2')])
    check('r37-R2-03-four-transcript-boundaries',
          rc_a == 2 and rc_b == 2 and rc_c == 0 and rc_d == 0
          and del_a == [False] and del_b == [False] and True in del_c and True in del_d,
          f'rcs={(rc_a, rc_b, rc_c, rc_d)}')


def tg_row(text, mid):
    return {'type': 'message', 'role': 'assistant', 'id': mid, 'content': [{'type': 'output_text', 'text': text}]}


def section_r3_r4(root):
    archive = root / 'arch-r34'
    run_py(SCRIPTS / 'workbench.py', ['--archive-root', archive, 'init', '--project', 'demo'], root, base_env(root))

    def rcall(task, action, work, agent, session, req=None, ticket=None, receiver=None):
        Path(work).mkdir(parents=True, exist_ok=True)
        env = base_env(root / ('env-' + task[:8]))
        env['HOME'] = env['USERPROFILE']
        args = ['--archive-root', archive, '--project', 'demo', '--task', task, action,
                '--agent', agent, '--session', session, '--workspace', work]
        if ticket:
            args += ['--parent-ticket' if action == 'publish' else '--ticket', ticket]
        if action == 'publish' and receiver:
            args += ['--to', receiver]
        if req is not None:
            reqp = Path(work).parent / f'req-{task}-{action}-{hashlib.sha256(json.dumps(req, sort_keys=True).encode()).hexdigest()[:8]}.json'
            reqp.write_text(json.dumps(req, ensure_ascii=False), encoding='utf-8')
            args += ['--request', reqp]
        p = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'relay.py'), *map(str, args)],
                           cwd=str(work), env=env, capture_output=True, text=True, encoding='utf-8', timeout=90)
        return p.returncode, json.loads(p.stdout) if p.stdout.strip().startswith('{') else {}

    # R3-01 real self-check and review.
    t3 = 'r37-r3'
    w3 = fx.init_proj(root / 'r3base', t3, 'total=6\n', criterion='样本合计为6')
    (w3 / 'original.txt').write_text('1\n2\n3\n', encoding='utf-8')
    (w3 / 'criterion.log').write_text('生产复算：原始三项 1、2、3 得到总数 6。\n', encoding='utf-8')
    (w3 / 'room-calendar.log').write_text('周四东楼会议室关闭，改订西楼会议室。\n', encoding='utf-8')
    pr = rcall(t3, 'prepare', w3, 'workbuddy', 'p0',
               {'goal': '样本汇总6', 'producer': 'workbuddy', 'reviewer': 'codex', 'items': ['E-01'], 'artifacts': ['out.txt']})
    plan = pr[1]['plan']
    fx.close_e01(w3, 'criterion.log')

    def sc_with_ev(ref):
        th = make_thinking('self_check', quality._task_text(plan, {}))
        th['applied'][0]['evidence'] = ref
        th['applied'][0]['finding'] = '独立读取原始样本清单首行 1 并逐行复算，三条数值 1、2、3 的总和等于 6。'
        return {'checks': [{'id': 'E-01', 'observed': '样本三笔数值合计 6', 'evidence': 'criterion.log'}],
                'thinking': th, 'hidden_audit': fx.f34.manual_audit(w3, 'm' + str(abs(hash(ref)) % 9999))}

    # Use unique non-colliding tag for manual audit logs
    def sc_ev(ref, tag):
        req = sc_with_ev(ref)
        req['hidden_audit'] = fx.f34.manual_audit(w3, tag)
        return rcall(t3, 'self-check', w3, 'workbuddy', 'p0', req)[0]

    # Write good baseline first (no evidence field on thinking) for publish -> review negatives
    base_sc = {'checks': [{'id': 'E-01', 'observed': '样本三笔数值合计 6', 'evidence': 'criterion.log'}],
               'thinking': make_thinking('self_check', quality._task_text(plan, {})),
               'hidden_audit': fx.f34.manual_audit(w3, 'base')}
    rc_cur = sc_ev('original.txt#L1', 'cur')
    rc_cal = sc_ev('room-calendar.log', 'cal')
    rc_mis = sc_ev('not-there.log', 'mis')
    check('r37-R3-01-self-check-relevance', (rc_cur, rc_cal, rc_mis) == (0, 1, 1), (rc_cur, rc_cal, rc_mis))

    assert rcall(t3, 'self-check', w3, 'workbuddy', 'p0', base_sc)[0] == 0
    off3 = rcall(t3, 'publish', w3, 'workbuddy', 'p0', fx.draft_for(plan['goal'], 'criterion.log'), receiver='codex')[1]
    assert off3.get('state') == 'OFFERED'

    # Review in two independent tasks to avoid one failed review polluting next ticket state: build two offers.
    rcs_rv = {}
    for label, ref, exp in (('cur', 'original.txt#L1', 0), ('cal', 'room-calendar.log', 1)):
        tk = t3 + '-' + label
        wt = fx.init_proj(root / ('r3-' + label), tk, 'total=6\n', criterion='样本合计为6')
        for fn in ('original.txt', 'criterion.log'):
            (wt / fn).write_bytes((w3 / fn).read_bytes())
        (wt / 'room-calendar.log').write_text('周四东楼会议室关闭，改订西楼会议室。\n', encoding='utf-8')
        plan_t = rcall(tk, 'prepare', wt, 'workbuddy', 'p0',
                       {'goal': '样本汇总6', 'producer': 'workbuddy', 'reviewer': 'codex', 'items': ['E-01'], 'artifacts': ['out.txt']})[1]['plan']
        fx.close_e01(wt, 'criterion.log')
        base_sc_t = {'checks': [{'id': 'E-01', 'observed': '样本三笔数值合计 6', 'evidence': 'criterion.log'}],
                     'thinking': make_thinking('self_check', quality._task_text(plan_t, {})),
                     'hidden_audit': fx.f34.manual_audit(wt, 'base-' + label)}
        assert rcall(tk, 'self-check', wt, 'workbuddy', 'p0', base_sc_t)[0] == 0
        o_t = rcall(tk, 'publish', wt, 'workbuddy', 'p0', fx.draft_for(plan_t['goal'], 'criterion.log'), receiver='codex')[1]
        cw = Path(rcall(tk, 'claim', root / ('rv-' + label), 'codex', 'c-' + label, ticket=o_t['ticket'])[1]['continuation_workspace'])
        for fn in ('original.txt', 'room-calendar.log'):
            (cw / fn).write_bytes((w3 / fn).read_bytes())
        (cw / 'indep.log').write_text('审核端独立复算 1+2+3=6。\n', encoding='utf-8')
        th_r = make_thinking('review', quality._task_text(plan_t, {}))
        th_r['applied'][0]['evidence'] = ref
        th_r['applied'][0]['finding'] = '独立读取原始样本清单首行 1 并逐行复算，三条数值 1、2、3 的总和等于 6。'
        r_rc = rcall(tk, 'review', cw, 'codex', 'c-' + label,
                     {'checks': [{'id': 'E-01', 'outcome': 'pass', 'observed': '合计6', 'evidence': 'indep.log'}],
                      'thinking': th_r}, ticket=o_t['ticket'])[0]
        rcs_rv[label] = (r_rc == exp)
    check('r37-R3-01-review-relevance', all(rcs_rv.values()), rcs_rv)

    # R4-05 plain handoff ID/description mix, same-number wrong fact, filename-only mention.
    def plain_case(label, comp_item, ver_item, ev_content, ev_name='indep.log'):
        t = 'r37-' + label
        w = root / ('p-' + label)
        w.mkdir()
        (w / 'PENDING.md').write_text('- [ ] E-01 汇总\n  - 验收判据：合计6\n  - 依赖：无\n', encoding='utf-8')
        (w / 'out.txt').write_text('total=6\n', encoding='utf-8')
        (w / 'criterion.log').write_text('生产复算：原始三项 1、2、3 得到总数 6。\n', encoding='utf-8')
        if ev_name != 'criterion.log':
            (w / ev_name).write_text(ev_content, encoding='utf-8')
        subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'task_guard.py'), '--root', str(w),
                        '--init', t, '--session-id', 's1'], cwd=str(w), env=base_env(root / ('pe-' + label)),
                       capture_output=True, check=True)
        body = {'goal': '合计交接', 'scope': '本端核对', 'stage': '已核', 'next': '复核', 'files': ['out.txt'],
                'changes': [], 'decisions': [], 'attempts': [], 'completed': [{'item': comp_item, 'evidence': 'criterion.log'}],
                'open': [], 'handoff_check': {
                    'verified': [{'item': ver_item, 'evidence': ev_name}],
                    'criteria_for_receiver': ['读取 out.txt 复算 total 等于 6 并与原件一致'],
                    'thinking': make_thinking('handoff', '合计交接'), }}
        rf = root / f'req-{t}.json'
        rf.write_text(json.dumps(body, ensure_ascii=False), encoding='utf-8')
        rc, out_b, _, _ = run_py(SCRIPTS / 'relay.py', [
            '--archive-root', archive, '--project', 'demo', '--task', t, 'publish', '--agent', 'workbuddy',
            '--session', 's-' + label, '--workspace', w, '--to', 'codex', '--request', rf], w, base_env(root / ('pe2-' + label)))
        return rc, bool(out_b.get('ticket'))

    r_eq = plain_case('eq', 'E-01', 'E-01', '重算原始清单的 1、2、3 三条数量，合计 6 项，和汇总表 total=6 一致。\n')
    r_mix = plain_case('mix', 'E-01', 'E-01 样本清单复算复核',
                       'E-01 复算：对原始三项 1、2、3 重算得到总数 6，和 total=6 一致。\n')
    r_num = plain_case('num', 'E-01', 'E-01', '培训签到有 6 人，会议室选定东楼。\n')
    r_fn = plain_case('fn', 'E-01', 'E-01', '本附件参照 criterion.log 归档，其他内容另行整理。\n')
    r_desc = plain_case('desc', 'E-01', '复算三项原记录并核对汇总为六项', '周四东楼会议室关闭，改订西楼会议室。\n')
    check('r37-R4-05-five-attribution-cases',
          r_eq == (0, True) and r_mix == (0, True) and r_num == (1, False)
          and r_fn == (1, False) and r_desc == (1, False),
          (r_eq, r_mix, r_num, r_fn, r_desc))


def section_r5(root):
    # Real review creating date rule + section condition + 3-store condition.
    t = 'r37-r5'
    w0 = fx.init_proj(root / 'r5b', t, 'total=100\ndate=2026/12/25\n', criterion='金额日期与签收')
    (w0 / 'init.log').write_text('初版100斜杠日期\n', encoding='utf-8')
    fx.close_e01(w0, 'init.log')
    arch = root / 'arch-r5'

    r5_env = base_env(root / 'r5-shared-env')

    def rcall(task, action, work, agent, session, req=None, ticket=None, receiver=None):
        Path(work).mkdir(parents=True, exist_ok=True)
        env = dict(r5_env)
        args = ['--archive-root', arch, '--project', 'demo', '--task', task, action,
                '--agent', agent, '--session', session, '--workspace', work]
        if ticket:
            args += ['--parent-ticket' if action == 'publish' else '--ticket', ticket]
        if action == 'publish' and receiver:
            args += ['--to', receiver]
        if req is not None:
            rp = Path(work).parent / f'req-{action}-{hashlib.sha256(json.dumps(req, sort_keys=True, default=str).encode()).hexdigest()[:10]}.json'
            rp.write_text(json.dumps(req, ensure_ascii=False), encoding='utf-8')
            args += ['--request', rp]
        p = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / 'relay.py'), *map(str, args)],
                           cwd=str(work), env=env, capture_output=True, text=True, encoding='utf-8', timeout=90)
        return p.returncode, json.loads(p.stdout) if p.stdout.strip().startswith('{') else {}

    run_py(SCRIPTS / 'workbench.py', ['--archive-root', arch, 'init', '--project', 'demo'], root, base_env(root / 'r5init'))
    pr = rcall(t, 'prepare', w0, 'workbuddy', 'p0',
               {'goal': '交付对账与三店单据', 'producer': 'workbuddy', 'reviewer': 'codex', 'items': ['E-01'], 'artifacts': ['out.txt']})
    plan = pr[1]['plan']
    assert rcall(t, 'self-check', w0, 'workbuddy', 'p0',
                 {'checks': [{'id': 'E-01', 'observed': '初版', 'evidence': 'init.log'}],
                  'thinking': make_thinking('self_check', quality._task_text(plan, {})),
                  'hidden_audit': fx.f34.manual_audit(w0, 'i')})[0] == 0
    off = rcall(t, 'publish', w0, 'workbuddy', 'p0', fx.draft_for(plan['goal'], 'init.log'), receiver='codex')[1]
    cl_res = rcall(t, 'claim', root / 'r5cl', 'codex', 'c0', ticket=off['ticket'])
    assert cl_res[0] == 0, cl_res[1]
    cl = cl_res[1]
    rw = Path(cl['continuation_workspace'])
    (rw / 'rf.log').write_text('独立实测 total=100 且斜杠日期。\n', encoding='utf-8')
    always = '直接读取 out.txt，date 必须精确等于 2026-12-25，外观使用斜杠时拒绝再次送审。'
    narrative = '核对报告结尾是否包含明确的「对账签收」小节。缺少对账签收小节时保留待验并拒绝送审。'
    origin_c = '从原始台账核对三家分店均有原始单据。复验报告应明确列出东店、西店和南店的各张单据编号。'
    rreq = {'checks': [{'id': 'E-01', 'outcome': 'fail', 'observed': 'total=100', 'expected': 'total=105 且横杠日期', 'next': '修正',
                        'evidence': 'rf.log', 'pass_test': {'verify_by': '读取 out.txt 核对 total 与 date',
                                                            'positive': 'total=105 且 date=2026-12-25',
                                                            'negative': 'total 非105或日期斜杠时拒绝'}}],
            'thinking': make_thinking('review', quality._task_text(plan, {})), 'scope_freeze_ack': True,
            'resubmit_conditions': [always, narrative, origin_c]}
    ret = rcall(t, 'review', rw, 'codex', 'c0', rreq, ticket=off['ticket'])[1]
    assert ret.get('state') == 'OFFERED', ret
    contract = ret['quality']['repair_contract']
    clp_res = rcall(t, 'claim', root / 'r5pl', 'workbuddy', 'p1', ticket=ret['ticket'])
    assert clp_res[0] == 0, clp_res[1]
    clp = clp_res[1]
    pw = Path(clp['continuation_workspace'])
    (pw / 'new.log').write_text('重新清点待办\n', encoding='utf-8')
    fx.close_e01(pw, 'new.log')

    def run_case(tag, section, sources, explicit=None):
        (pw / 'out.txt').write_text('total=105\ndate=2026-12-25\n' + section + sources, encoding='utf-8')
        (pw / 'ledger.log').write_text('复算 total=105 date=2026-12-25。\n' + sources, encoding='utf-8')
        req = {'checks': [{'id': 'E-01', 'observed': '本轮复验金额日期与单据', 'evidence': 'ledger.log'}],
               'thinking': make_thinking('self_check', quality._task_text(plan, ret.get('quality') or {})),
               'hidden_audit': fx.f34.manual_audit(pw, tag),
               'repairs': [{'id': 'E-01', 'item': 'E-01', 'repair_id': contract['issues'][0]['repair_id'],
                            'change': '重新按原账页复算并补齐全部主体单据与签收节', 'evidence': 'ledger.log'}]}
        if explicit is not None:
            req['condition_receipts'] = [{'condition_text': origin_c, 'passed': explicit}] if isinstance(explicit, bool) else [
                {'condition_text': origin_c, **explicit}]
        r_sc = rcall(t, 'self-check', pw, 'workbuddy', 'p1', req, ticket=ret['ticket'])
        r_pub = rcall(t, 'publish', pw, 'workbuddy', 'p1', fx.draft_for(plan['goal'], 'ledger.log'), ticket=ret['ticket'], receiver='codex')
        mode_found = [v.get('mode') for v in (r_sc[1].get('condition_receipts') or {}).values()
                      if v.get('condition_text') == origin_c]
        return r_sc[0], r_pub[0], mode_found

    matched = '\n对账签收\n核对人已按原件复算。\n'
    all_src = '东店单据东一，西店单据西一，南店单据南一。\n'
    c1 = run_case('ok', matched, all_src)
    c2 = run_case('miss', matched, '东店单据东一。\n')
    c3 = run_case('unv', matched, '东店单据东一。\n', explicit={'status': 'unverified'})
    c4 = run_case('note', '\n附注。下期再整理对账签收材料。\n', all_src)
    # Restore positive state after negatives so last self-check failure does not matter (end of test).
    check('r37-R5-01-condition-exits-and-per-entity-proof',
          c1[0] == 0 and c1[1] == 0 and 'entity-proof' in c1[2]
          and c2 == (1, 1, []) and c3 == (1, 1, []) and c4 == (1, 1, []),
          f'c1={c1} c2={c2[:2]} c3={c3[:2]} c4={c4[:2]}')


def section_selfaudit(root: Path):
    """Pre-claim adversarial self-audit variants (Codex next-round attack shapes)."""
    import hashlib
    import task_guard
    from protocol_lib import repair_gate, quality, submit_gates
    root.mkdir(parents=True, exist_ok=True)

    # SA-1: entity proof negation + cross-clause contamination vs Codex positive format.
    d1 = root / 'sa1'
    d1.mkdir()
    (d1 / 'ok.log').write_text('东店单据东一，西店单据西一，南店单据南一。\n', encoding='utf-8')
    (d1 / 'neg.log').write_text('东店单据：已核。\n西店单据：已核。\n南店单据未收到，缺失原件。\n', encoding='utf-8')
    (d1 / 'cross.log').write_text('东店无单据，西店单据西一，南店单据南一。\n', encoding='utf-8')
    cond_ent = {'issues': [], 'condition_rules': [],
                'reviewer_conditions': ['东店、西店、南店的对账单据均须提供原件核验'], 'resubmit_conditions': []}
    ok_e = repair_gate.verify_condition_rules(d1, cond_ent, receipts=[{'evidence_path': 'ok.log'}])[0]
    neg_e = repair_gate.verify_condition_rules(d1, cond_ent, receipts=[{'evidence_path': 'neg.log'}])[0]
    cross_e = repair_gate.verify_condition_rules(d1, cond_ent, receipts=[{'evidence_path': 'cross.log'}])[0]
    check('sa-R5-01-negation-and-cross-clause-proof',
          ok_e == [] and len(neg_e) > 0 and len(cross_e) > 0, (len(ok_e), len(neg_e), len(cross_e)))

    # SA-2: section body self-admits unmet ('暂无/尚未完成') vs clean positive body with '无缺失项'.
    d2 = root / 'sa2'
    d2.mkdir()
    cond_sec = {'issues': [], 'condition_rules': [], 'reviewer_conditions': ['产物须包含「对账签收」小节'],
                'resubmit_conditions': [], 'artifacts': ['report.md']}
    (d2 / 'report.md').write_text('# 汇总\n\n## 对账签收\n暂无签收记录，尚未完成。\n', encoding='utf-8')
    neg_s = repair_gate.verify_condition_rules(d2, cond_sec, receipts=[])[0]
    (d2 / 'report.md').write_text('# 汇总\n\n## 对账签收\n东店、西店、南店单据均已核对签收，无缺失项。\n', encoding='utf-8')
    pos_s = repair_gate.verify_condition_rules(d2, cond_sec, receipts=[])[0]
    check('sa-R5-01-section-body-self-admit-unmet', len(neg_s) > 0 and pos_s == [], (len(neg_s), pos_s))

    # SA-3: thinking isolated scalar #L1 (room capacity 6) rejected unless file/line+value cited.
    d3 = root / 'sa3'
    d3.mkdir()
    (d3 / 'room-cap.log').write_text('6\n', encoding='utf-8')
    (d3 / 'original.txt').write_text('1\n2\n3\n', encoding='utf-8')
    try:
        quality._bind_thinking_evidence(
            d3, {'applied': [{'id': 'first_principles', 'finding': '清单汇总合计为 6 项，三项数值复算相符',
                              'evidence': 'room-cap.log#L1'}]}, context_text='清单汇总合计为 6 项', bound_paths=[])
        sa3_neg = False
    except ValueError:
        sa3_neg = True
    try:
        quality._bind_thinking_evidence(
            d3, {'applied': [{'id': 'first_principles', 'finding': '独立读取原始样本清单首行 1 并逐行复算，总和为 6',
                              'evidence': 'original.txt#L1'}]}, context_text='复算', bound_paths=[])
        sa3_pos = True
    except ValueError:
        sa3_pos = False
    check('sa-R3-01-isolated-scalar-line-relevance', sa3_neg and sa3_pos, (sa3_neg, sa3_pos))

    # SA-4: unclosed ordinary code block in final message must NOT absorb closed preview block from id1.
    prev_block = '```text\n请在你自己的工作区接手任务 ABC\n票据 123\n```'
    rows = [
        {'role': 'user', 'content': [{'type': 'text', 'text': 'go'}]},
        {'id': 'm1', 'role': 'assistant', 'type': 'message',
         'content': [{'type': 'text', 'text': '预览如下：\n' + prev_block}]},
        {'id': 'm2', 'role': 'assistant', 'type': 'message',
         'content': [{'type': 'text', 'text': '下面执行命令：\n```bash\nls -la'}]},
    ]
    tp = root / 'sa4.jsonl'
    tp.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows), encoding='utf-8')
    ext = task_guard.extract_assistant_text({'transcript_path': str(tp)})
    check('sa-R2-03-unclosed-bash-does-not-absorb-preview', ext == '下面执行命令：\n```bash\nls -la', ext[:80])

    # SA-5: ambiguous verified.item matching 2 completed items rejected; exact ID passes.
    d5 = root / 'sa5'
    d5.mkdir()
    (d5 / 'c1.log').write_text('原始清单三条数量 1、2、3，汇总 total=6 项。\n', encoding='utf-8')
    (d5 / 'c2.log').write_text('原始清单复核记录 B 组汇总 total=8 项。\n', encoding='utf-8')
    (d5 / 'v.log').write_text('重算原始清单 1、2、3 合计 total=6 项。\n', encoding='utf-8')
    comp5 = [
        ('E-01 原始清单汇总复核', {'path': 'c1.log', 'file_sha256': hashlib.sha256((d5 / 'c1.log').read_bytes()).hexdigest(), 'sha256': ''}),
        ('E-02 原始清单汇总复核补充', {'path': 'c2.log', 'file_sha256': hashlib.sha256((d5 / 'c2.log').read_bytes()).hexdigest(), 'sha256': ''}),
    ]
    ev5 = {'path': 'v.log', 'file_sha256': hashlib.sha256((d5 / 'v.log').read_bytes()).hexdigest(), 'sha256': ''}
    try:
        submit_gates._assert_verified_evidence_related(d5, '原始清单汇总复核', ev5, comp5, 0)
        amb_rej = False
    except ValueError:
        amb_rej = True
    try:
        submit_gates._assert_verified_evidence_related(d5, 'E-01 原始清单汇总复核', ev5, comp5, 0)
        amb_pos = True
    except ValueError:
        amb_pos = False
    check('sa-R4-05-ambiguous-verified-item-rejected', amb_rej and amb_pos, (amb_rej, amb_pos))

    # SA-6: cross-domain same-number equivalence ('清单核对培训签到 6 人' vs '清单合计 6 项') rejected;
    # Codex equivalent positive still accepted.
    d6 = root / 'sa6'
    d6.mkdir()
    (d6 / 'criterion.log').write_text('生产复算：原始三项 1、2、3 得到总数 6。\n', encoding='utf-8')
    (d6 / 'ev_bad.log').write_text('清单核对培训签到：6 人参加培训签到，共 3 批，第 2 批签到完毕。\n', encoding='utf-8')
    (d6 / 'ev_good.log').write_text('重算原始清单的 1、2、3 三条数量，合计 6 项，和汇总表 total=6 一致。\n', encoding='utf-8')
    comp6 = [('E-01', {'path': 'criterion.log', 'file_sha256': hashlib.sha256((d6 / 'criterion.log').read_bytes()).hexdigest(), 'sha256': ''})]
    ev6_bad = {'path': 'ev_bad.log', 'file_sha256': hashlib.sha256((d6 / 'ev_bad.log').read_bytes()).hexdigest(), 'sha256': ''}
    ev6_good = {'path': 'ev_good.log', 'file_sha256': hashlib.sha256((d6 / 'ev_good.log').read_bytes()).hexdigest(), 'sha256': ''}
    try:
        submit_gates._assert_verified_evidence_related(d6, 'E-01', ev6_bad, comp6, 0)
        d2_rej = False
    except ValueError:
        d2_rej = True
    try:
        submit_gates._assert_verified_evidence_related(d6, 'E-01', ev6_good, comp6, 0)
        d2_pos = True
    except ValueError:
        d2_pos = False
    check('sa-R4-05-cross-domain-measure-conflict-rejected', d2_rej and d2_pos, (d2_rej, d2_pos))


def main():
    with tempfile.TemporaryDirectory(prefix='r37-closure-') as td:
        root = Path(td).resolve()
        section_r1(root / 'r1')
        section_r2(root / 'r2')
        section_r3_r4(root / 'r34')
        section_r5(root / 'r5')
        section_selfaudit(root / 'selfaudit')
    passed, total = sum(CHECKS), len(CHECKS)
    print(f'R37-closure-gates {passed}/{total}', flush=True)
    return 0 if passed == total and total > 0 else 1


if __name__ == '__main__':
    sys.exit(main())
