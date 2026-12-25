#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R35 core gates regression (R3/R4/R5 branches beyond Codex r3_r4_verify / r5_verify).

All relay/probe scenarios run through real CLI subprocesses with PYTHONPATH stripped.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
ENV = {k: v for k, v in os.environ.items() if k.upper() != 'PYTHONPATH'}
ENV.update({'PYTHONUTF8': '1', 'PYTHONDONTWRITEBYTECODE': '1'})

sys.path.insert(0, str(SCRIPTS))
import test_r34_gates as f34  # noqa: E402
from protocol_lib import quality, repair_gate, submit_gates  # noqa: E402
import thinking_router  # noqa: E402

CHECKS = []


def check(name, ok, detail=''):
    CHECKS.append(bool(ok))
    print('[PASS]' if ok else '[FAIL]', name, str(detail)[:240], flush=True)


def run_cli(script, *args, cwd=None, timeout=120):
    p = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / script), *map(str, args)],
                       cwd=str(cwd or ROOT), env=ENV, capture_output=True, text=True, encoding='utf-8', timeout=timeout)
    try:
        body = json.loads(p.stdout)
    except ValueError:
        body = {'raw': p.stdout, 'err': p.stderr}
    return p.returncode, body, p.stdout, p.stderr


def relay(archive, task, action, work, agent, session, req=None, ticket=None, receiver=None):
    args = ['--archive-root', str(archive), '--project', 'demo', '--task', task, action,
            '--agent', agent, '--session', session, '--workspace', str(work)]
    if ticket:
        args += ['--parent-ticket' if action == 'publish' else '--ticket', ticket]
    if action == 'publish' and receiver:
        args += ['--to', receiver]
    wpath = Path(work)
    wpath.mkdir(parents=True, exist_ok=True)
    if req is not None:
        pfile = wpath / f'req-{action}-{hashlib.sha256(json.dumps(req, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:10]}.json'
        pfile.write_text(json.dumps(req, ensure_ascii=False), encoding='utf-8')
        args += ['--request', str(pfile)]
    return run_cli('relay.py', *args, cwd=wpath)


def cand_q(archive, task):
    b = archive / f'projects/demo/handoffs/{task}'
    if not (b / 'CURRENT.json').is_file():
        return {}
    cur = json.loads((b / 'CURRENT.json').read_text('utf-8'))
    cp = json.loads((b / cur['snapshot'] / 'checkpoint.json').read_text('utf-8'))
    return cp.get('quality') or {}


def sc_th(archive, task, plan, work=None, session_note=''):
    text = quality._task_text(plan, cand_q(archive, task)) + ('；' + session_note if session_note else '')
    return f34.make_thinking('self_check', text)


def rev_th(archive, task, plan):
    return f34.make_thinking('review', quality._task_text(plan, cand_q(archive, task)))


def init_proj(base, task, content, criterion='金额105日期横杠且含币种'):
    work = base / task
    work.mkdir(parents=True)
    (work / 'PENDING.md').write_text(
        f'- [ ] E-01 对账输出\n  - 验收判据：{criterion}\n  - 依赖：无\n  - 证据：\n', encoding='utf-8', newline='\n')
    (work / 'out.txt').write_text(content, encoding='utf-8', newline='\n')
    assert run_cli('task_guard.py', '--root', work, '--init', task, '--session-id', 'p0')[0] == 0
    return work


def close_e01(work, ev):
    return run_cli('task_guard.py', '--root', work, '--close-item', 'E-01', '--evidence', ev)[0]


def draft_for(goal, ev):
    return {'goal': goal, 'scope': '隔离验证', 'stage': '修复复验完成', 'next': '独立复算全部判据',
            'files': ['out.txt'], 'changes': [], 'decisions': [], 'attempts': [],
            'completed': [{'item': 'E-01', 'evidence': ev}], 'open': []}


def section_r3(base):
    def full_rec(stage):
        out = []
        for m in thinking_router.required_methods(stage, '', 'engineering', 'implementation'):
            mid = m['id']
            out.append({'id': mid, 'trigger': f'自检场景触发 {mid}',
                        'finding': f'针对 {mid} 对输入第1至3行独立复算并核对汇总行数一致（{mid}）',
                        'decision_change': f'据此对 {mid} 固定执行第1至3行逐项复算并写入检查清单（{mid}）'})
        return {'applied': out}

    good = full_rec('self_check')
    try:
        thinking_router.validate_thinking('self_check', '', good)
        check('R3-01-good-accepted', True)
    except ValueError as e:
        check('R3-01-good-accepted', False, str(e))

    variants = {}
    v1 = copy.deepcopy(good)
    v1['applied'][0]['finding'] = '符合预期' + '．' * 20
    variants['fullwidth-dots-placeholder'] = v1
    v2 = copy.deepcopy(good)
    v2['applied'][0]['finding'] = '本次已经认真思考过了，结果全部符合预期'
    variants['expanded-boilerplate'] = v2
    v3 = copy.deepcopy(good)
    v3['applied'][1]['decision_change'] = v3['applied'][0]['decision_change'] + '。'
    variants['punctuation-only-decision-repeat'] = v3
    v4 = copy.deepcopy(good)
    v4['stage'] = 'design'
    variants['stage-field-conflict'] = v4
    bad_n = 0
    for label, rec in variants.items():
        try:
            thinking_router.validate_thinking('self_check', '', rec)
        except ValueError:
            bad_n += 1
        else:
            print('  unexpected pass for', label)
    check('R3-01-four-bypass-variants-all-rejected', bad_n == 4, f'{bad_n}/4')

    t12 = copy.deepcopy(good)
    t12['applied'][0]['finding'] = '已思考，按原输入第1至3行逐项复算得到总数6'
    try:
        thinking_router.validate_thinking('self_check', '', t12)
        check('R3-01-concrete-prefix-with-t12-accepted', True)
    except ValueError as e:
        check('R3-01-concrete-prefix-with-t12-accepted', False, str(e))

    archive = base / 'archive-prep'
    run_cli('workbench.py', '--archive-root', archive, 'init', '--project', 'demo')
    w1 = init_proj(base, 'prep-bad1', 'total=105\n')
    req = {'goal': '交付可复算汇总', 'producer': 'workbuddy', 'reviewer': 'codex', 'items': ['E-01'],
           'artifacts': ['out.txt'], 'thinking': {'applied': []}}
    rc, _, _, _ = relay(archive, 'prep-bad1', 'prepare', w1, 'workbuddy', 'p0', req)
    qf1 = archive / 'projects/demo/handoffs/prep-bad1/QUALITY.json'
    check('R3-02-prepare-empty-applied-rc1-no-contract', rc == 1 and not qf1.exists(), f'rc={rc}')

    w2 = init_proj(base, 'prep-bad2', 'total=105\n')
    rc, _, _, _ = relay(archive, 'prep-bad2', 'prepare', w2, 'workbuddy', 'p0', {**req, 'thinking': '已经考虑完毕'})
    qf2 = archive / 'projects/demo/handoffs/prep-bad2/QUALITY.json'
    check('R3-02-prepare-string-thinking-rc1-no-contract', rc == 1 and not qf2.exists(), f'rc={rc}')

    w3 = init_proj(base, 'prep-existing', 'total=105\n')
    ok_req = {'goal': '交付可复算汇总', 'producer': 'workbuddy', 'reviewer': 'codex', 'items': ['E-01'], 'artifacts': ['out.txt']}
    rc, _, _, _ = relay(archive, 'prep-existing', 'prepare', w3, 'workbuddy', 'p0', ok_req)
    qf3 = archive / 'projects/demo/handoffs/prep-existing/QUALITY.json'
    sha_before = hashlib.sha256(qf3.read_bytes()).hexdigest() if qf3.is_file() else None
    rc_bad, _, _, _ = relay(archive, 'prep-existing', 'prepare', w3, 'workbuddy', 'p0',
                            {**ok_req, 'thinking': 'wrong-type-string'})
    sha_after = hashlib.sha256(qf3.read_bytes()).hexdigest() if qf3.is_file() else None
    check('R3-02-prepare-existing-contract-untouched-on-reject',
          rc == 0 and rc_bad == 1 and sha_before is not None and sha_before == sha_after,
          f'init={rc} bad={rc_bad} sha_same={sha_before == sha_after}')

    valid_intake = f34.make_thinking('intake', '交付可复算汇总 金额105')
    rc_v, _, _, _ = relay(archive, 'prep-existing', 'prepare', w3, 'workbuddy', 'p0',
                          {**ok_req, 'thinking': valid_intake})
    q_after = json.loads(qf3.read_text('utf-8')) if qf3.is_file() else {}
    check('R3-02-prepare-valid-intake-stored-readable',
          rc_v == 0 and (q_after.get('intake_thinking') or {}).get('stage') == 'intake', f'rc={rc_v}')


def section_r4(base):
    archive = base / 'archive-r4'
    run_cli('workbench.py', '--archive-root', archive, 'init', '--project', 'demo')
    task = 'probe-e2e'
    work = init_proj(base, task, 'total=6\n', criterion='样本合计为6且保留可复算输入')
    (work / 'input.txt').write_text('1\n2\n3\n', encoding='utf-8')
    (work / 'c.log').write_text('独立核对输入 1、2、3 得到合计 6\n', encoding='utf-8')
    close_e01(work, 'c.log')
    plan_req = {'goal': '交付样本汇总 total=6', 'producer': 'workbuddy', 'reviewer': 'codex',
                'items': ['E-01'], 'artifacts': ['out.txt']}
    rc, pbody, _, _ = relay(archive, task, 'prepare', work, 'workbuddy', 'p0', plan_req)
    assert rc == 0, pbody
    plan = pbody['plan']

    (work / 'manual-orig.log').write_text('人工核对原始三行均非空且与合计口径一致。\n', encoding='utf-8')
    cmd_argv = [sys.executable, '-B', '-X', 'utf8', '-c', "from pathlib import Path; print(Path('out.txt').read_text().strip())"]
    spec = {'run_id': 'run-e2e-01', 'artifacts': ['out.txt'], 'probes': [
        {'id': 'p-b', 'category': 'boundary', 'argv': cmd_argv, 'contains': ['total=6']},
        {'id': 'p-f', 'category': 'failure_recovery', 'argv': cmd_argv, 'contains': ['total=6']},
        {'id': 'p-s', 'category': 'state_concurrency', 'argv': cmd_argv, 'contains': ['total=6']},
        {'id': 'p-m', 'category': 'compat_caller', 'mode': 'manual', 'evidence': 'manual-orig.log',
         'observed': '核对人工台账三行与合计一致'},
    ]}
    spath = base / 'spec-e2e.json'
    spath.write_text(json.dumps(spec, ensure_ascii=False), encoding='utf-8')
    rc, rbody, _, _ = run_cli('probe_runner.py', 'run', '--workspace', work, '--spec', spath)
    check('R4-probe-run-argv-and-manual-ok', rc == 0 and rbody.get('all_ok') is True, f'rc={rc}')

    audit = {
        'probe_run_id': 'run-e2e-01',
        'probes': [
            {'id': 'p-b', 'hypothesis': '输入为空或行数不对时会算错合计'},
            {'id': 'p-f', 'hypothesis': '读取成品文件失败时错误码未按预期返回'},
            {'id': 'p-s', 'hypothesis': '重复执行只读统计探针可能改变业务文件'},
            {'id': 'p-m', 'hypothesis': '原始记录口径与脚本输出字段不一致'},
        ],
        'adversarial_objections': [
            {'objection': '合计可能由重复计入某一行得到正确数值', 'disposition': 'refuted',
             'reason': '独立读取原行并逐行核对唯一性后排除重复计入', 'evidence': 'c.log'},
            {'objection': '输出格式改变会让下游按原键解析失败', 'disposition': 'refuted',
             'reason': '实测输出仍为键值结构且字段名未变化', 'evidence': 'manual-orig.log'},
        ],
        'no_unresolved_defects': True,
    }
    req_sc = {'checks': [{'id': 'E-01', 'observed': 'out.txt 实测为 total=6', 'evidence': 'c.log'}],
              'thinking': sc_th(archive, task, plan), 'hidden_audit': audit}
    rc, sc_body, _, _ = relay(archive, task, 'self-check', work, 'workbuddy', 'p0', req_sc)
    check('R4-self-check-with-bound-probes-pass', rc == 0 and bool((sc_body.get('hidden_audit') or {}).get('ledger_hashes')),
          f'rc={rc} reason={str(sc_body.get("reason"))[:120]}')

    rc, offer, _, _ = relay(archive, task, 'publish', work, 'workbuddy', 'p0',
                            draft_for(plan['goal'], 'c.log'), ticket=None, receiver='codex')
    snap = Path(offer.get('archive_snapshot') or '/nonexistent')
    manifest = json.loads((snap / 'checkpoint.json').read_text('utf-8'))['files'] if (snap / 'checkpoint.json').is_file() else {}
    ledger_rel = 'reports/probes/run-e2e-01/run.json'
    spec_rel = 'reports/probes/run-e2e-01/spec.json'
    check('R4-snapshot-has-ledger-spec-and-manual-original',
          rc == 0 and ledger_rel in manifest and spec_rel in manifest and 'manual-orig.log' in manifest,
          f'rc={rc} ledger={ledger_rel in manifest} spec={spec_rel in manifest} manual={"manual-orig.log" in manifest} reason={str(offer.get("reason"))[:100]}')

    rc_c, claim_body, _, _ = relay(archive, task, 'claim', base / 'recv1', 'codex', 'rev-s1', ticket=offer['ticket'])
    cont = Path(claim_body.get('continuation_workspace') or '/nonexistent')
    rc_v, _, _, _ = run_cli('probe_runner.py', 'verify', '--workspace', cont, '--run-id', 'run-e2e-01')
    check('R4-04-receiver-verify-archived-run-ok', rc_c == 0 and rc_v == 0, f'claim={rc_c} verify={rc_v}')

    neg_results = []
    for idx, mutate in enumerate((
        lambda d: (d / 'reports/probes/run-e2e-01/run.json').unlink(),
        lambda d: (d / 'reports/probes/run-e2e-01/spec.json').write_text('{"tampered":true}\n', encoding='utf-8'),
        lambda d: (d / 'reports/probes/run-e2e-01/p-b.log').write_text('tampered log\n', encoding='utf-8'),
    )):
        dst = base / f'recv-neg-{idx}'
        shutil.copytree(cont, dst)
        mutate(dst)
        rc_n, b_n, _, _ = run_cli('probe_runner.py', 'verify', '--workspace', dst, '--run-id', 'run-e2e-01')
        neg_results.append(rc_n == 1 and b_n.get('state') == 'REJECT')
    check('R4-04-receiver-verify-rejects-missing-or-tampered-ledger-spec-log', all(neg_results), str(neg_results))

    # R4-01 negative
    t2 = 'probe-partial'
    w2 = init_proj(base, t2, 'total=6\n', criterion='样本合计为6且保留可复算输入')
    (w2 / 'input.txt').write_text('1\n2\n3\n', encoding='utf-8')
    (w2 / 'c.log').write_text('核对输入合计 6\n', encoding='utf-8')
    close_e01(w2, 'c.log')
    rc_p, pb2, _, _ = relay(archive, t2, 'prepare', w2, 'workbuddy', 'p0', plan_req)
    plan2 = pb2['plan']
    spec2 = {'run_id': 'run-partial', 'artifacts': ['input.txt'], 'probes': [
        {'id': f'p{i}', 'category': c, 'argv': cmd_argv, 'contains': ['total=6']} for i, c in enumerate(
            ('boundary', 'failure_recovery', 'state_concurrency', 'compat_caller'))]}
    sp2 = base / 'spec-partial.json'
    sp2.write_text(json.dumps(spec2, ensure_ascii=False), encoding='utf-8')
    assert run_cli('probe_runner.py', 'run', '--workspace', w2, '--spec', sp2)[0] == 0
    (w2 / 'out.txt').write_text('total=7\n', encoding='utf-8')
    a2 = {'probe_run_id': 'run-partial', 'probes': [{'id': f'p{i}', 'hypothesis': f'攻击面 {i} 的边界风险假设说明'} for i in range(4)],
          'adversarial_objections': [
              {'objection': '数值汇总可能受单行异常影响', 'disposition': 'refuted', 'reason': '逐行复算未出现偏差', 'evidence': 'c.log'},
              {'objection': '输出格式改变影响下游读取', 'disposition': 'refuted', 'reason': '键名格式保持原样', 'evidence': 'input.txt'}],
          'no_unresolved_defects': True}
    rc_s2, b_s2, _, _ = relay(archive, t2, 'self-check', w2, 'workbuddy', 'p0',
                              {'checks': [{'id': 'E-01', 'observed': '测试未覆盖场景', 'evidence': 'c.log'}],
                               'thinking': sc_th(archive, t2, plan2), 'hidden_audit': a2})
    check('R4-01-unlisted-artifact-rejected-with-name',
          rc_s2 == 1 and 'out.txt' in str(b_s2.get('reason')), f'rc={rc_s2} reason={str(b_s2.get("reason"))[:120]}')

    # R4-02: manual original evidence change after self-check invalidates verify and publish-revalidator
    (work / 'manual-orig.log').write_text('人工原证据在自检后被改动了。\n', encoding='utf-8')
    rc_v2, _, _, _ = run_cli('probe_runner.py', 'verify', '--workspace', work, '--run-id', 'run-e2e-01')
    q_now = json.loads((archive / f'projects/demo/handoffs/{task}/QUALITY.json').read_text('utf-8'))
    rejected_pub = False
    try:
        submit_gates.verify_hidden_audit(work, q_now['self_check']['hidden_audit'])
    except ValueError:
        rejected_pub = True
    check('R4-02-manual-drift-fails-verify-and-publish-revalidator', rc_v2 == 1 and rejected_pub, f'verify_rc={rc_v2}')

    # R4-03 positive: single log four #L refs
    t3 = 'manual-single-log'
    w3 = init_proj(base, t3, 'total=6\n', criterion='样本合计为6且保留可复算输入')
    (w3 / 'obs.log').write_text('边界空表实测返回合计0且无异常\n报错缺文件实测返回非零退出码2\n并发重复只读复算两次哈希完全一致\n兼容旧版键名解析仍得到total字段\n',
                               encoding='utf-8', newline='\n')
    (w3 / 'c.log').write_text('逐行核对合计为6\n', encoding='utf-8')
    close_e01(w3, 'c.log')
    rc_3p, pb3, _, _ = relay(archive, t3, 'prepare', w3, 'workbuddy', 'p0', plan_req)
    plan3 = pb3['plan']
    cats = ('boundary', 'failure_recovery', 'state_concurrency', 'compat_caller')
    m3 = {'probes': [
        {'category': c, 'hypothesis': f'针对 {c} 的具体边界猜想记录', 'method': f'在 obs.log 第 {i+1} 行实测记录复核',
         'evidence': f'obs.log#L{i+1}', 'observed': f'第 {i+1} 行实测观察与预期一致', 'outcome': 'clean'}
        for i, c in enumerate(cats)],
        'adversarial_objections': [
            {'objection': '单行观测被断章取义忽略上下文', 'disposition': 'refuted', 'reason': '四行来自同一完整实测日志按序对应四类场景', 'evidence': 'obs.log#L1'},
            {'objection': '日志事后可被整体替换伪造', 'disposition': 'refuted', 'reason': '自检与发布复核整文件 SHA-256 与切片摘要双重绑定', 'evidence': 'c.log'},
        ], 'no_unresolved_defects': True}
    rc_m3, b_m3, _, _ = relay(archive, t3, 'self-check', w3, 'workbuddy', 'p0',
                              {'checks': [{'id': 'E-01', 'observed': '合计6已核', 'evidence': 'c.log'}],
                               'thinking': sc_th(archive, t3, plan3), 'hidden_audit': m3})
    check('R4-03-single-log-four-line-refs-positive', rc_m3 == 0, f'rc={rc_m3} reason={b_m3.get("reason")}')

    # R4-05 handoff
    t4 = 'plain-hc'
    w4 = init_proj(base, t4, 'total=6\n', criterion='合计6')
    (w4 / 'c.log').write_text('合计复算为6\n', encoding='utf-8')
    (w4 / 'original.txt').write_text('1\n2\n3\n', encoding='utf-8')
    body = {'goal': '交接待复核汇总', 'scope': '本端核对', 'stage': '已核合计', 'next': '独立复核',
            'files': ['out.txt'], 'changes': [], 'decisions': [], 'attempts': [],
            'completed': [{'item': 'E-01', 'evidence': 'c.log'}], 'open': []}
    good_hc = {'verified': [{'item': 'E-01', 'evidence': 'c.log'}],
               'criteria_for_receiver': ['读取 original.txt 复算总数并核对 out.txt 的 total 等于 6'],
               'thinking': f34.make_thinking('handoff', '交接待复核汇总 已核合计 独立复核')}
    bad_hcs = [
        {**good_hc, 'verified': [{'item': '已完成', 'evidence': 'c.log'}]},
        {**good_hc, 'verified': [{'item': 'E-99-UNFINISHED', 'evidence': 'c.log'}]},
        {**good_hc, 'criteria_for_receiver': ['请确认达到了之前要求的标准即可']},
        {**good_hc, 'thinking': {**good_hc['thinking'], 'stage': 'design'}},
    ]
    rej_cnt = 0
    for idx, hc in enumerate(bad_hcs):
        w4_i = Path(f'{w4}-v{idx}')
        shutil.copytree(w4, w4_i)
        rc_h, _, _, _ = relay(archive, t4, 'publish', w4_i, 'workbuddy', 'p0',
                              {**body, 'handoff_check': hc}, receiver='codex')
        if rc_h == 1:
            rej_cnt += 1
    check('R4-05-four-bad-handoff-variants-rejected-no-ticket', rej_cnt == 4, f'{rej_cnt}/4')
    rc_hg, hg_body, _, _ = relay(archive, t4, 'publish', w4, 'workbuddy', 'p0',
                                 {**body, 'handoff_check': good_hc}, receiver='codex')
    check('R4-05-good-handoff-offered', rc_hg == 0 and hg_body.get('state') == 'OFFERED', f'rc={rc_hg}')

    # R4-SEC-01 shell auth & traversal before write
    w5 = init_proj(base, 'probe-sec', 'total=6\n', criterion='合计')
    spec_sh = {'run_id': 'run-sh-auth', 'artifacts': ['out.txt'], 'probes': [
        {'id': 's1', 'category': 'boundary', 'shell': True, 'command': 'echo shell-ok', 'contains': ['shell-ok']}]}
    import probe_runner
    try:
        probe_runner.run_probes(w5, spec_sh)
        denied = False
    except ValueError:
        denied = True
    no_dir = not (w5 / 'reports/probes/run-sh-auth').exists()
    auth_ok = probe_runner.run_probes(w5, spec_sh, allow_shell=True)['all_ok']
    trav_ok = False
    try:
        probe_runner.run_probes(w5, {'run_id': 'safe-id-x', 'artifacts': ['../outside.txt'],
                                     'probes': [{'id': 'x', 'category': 'b', 'command': 'echo hi'}]})
    except ValueError:
        trav_ok = not (w5 / 'reports/probes/safe-id-x').exists()
    check('R4-SEC-01-shell-auth-and-path-traversal-zero-write', denied and no_dir and auth_ok and trav_ok,
          f'denied={denied} no_dir={no_dir} auth_ok={auth_ok} trav_ok={trav_ok}')


def section_r5(base):
    archive = base / 'archive-r5'
    run_cli('workbench.py', '--archive-root', archive, 'init', '--project', 'demo')
    task = 'r5-carry'
    origin = init_proj(base, task, 'total=100\ndate=2026/12/25\n')
    plan_req = {'goal': '交付可复算的汇总对账实例，核对金额日期与币种字段', 'producer': 'workbuddy', 'reviewer': 'codex',
                'items': ['E-01'], 'artifacts': ['out.txt']}
    rc, pbody, _, _ = relay(archive, task, 'prepare', origin, 'workbuddy', 'p0', plan_req)
    assert rc == 0, pbody
    plan = pbody['plan']
    (origin / 'orig-check.txt').write_text('初始复算金额100日期斜杠不符合预期判据\n', encoding='utf-8')
    close_e01(origin, 'orig-check.txt')
    rc, sc0, _, _ = relay(archive, task, 'self-check', origin, 'workbuddy', 'p0',
                          {'checks': [{'id': 'E-01', 'observed': '初始金额100日期斜杠', 'evidence': 'orig-check.txt'}],
                           'thinking': sc_th(archive, task, plan),
                           'hidden_audit': f34.manual_audit(origin, 'init')})
    assert rc == 0, sc0
    rc, offer1, _, _ = relay(archive, task, 'publish', origin, 'workbuddy', 'p0',
                             draft_for(plan['goal'], 'orig-check.txt'), receiver='codex')
    assert rc == 0 and offer1.get('state') == 'OFFERED', offer1

    rc_c, c1, _, _ = relay(archive, task, 'claim', base / 'r1-work', 'codex', 'rev1', ticket=offer1['ticket'])
    r1 = Path(c1['continuation_workspace'])
    (r1 / 'failed-evidence.log').write_text('独立实测总额100且日期为斜杠格式。\n第二行：原始失败记录不得复用。\n', encoding='utf-8')
    pass_test = {'verify_by': '读取 out.txt 后核对 total 和 date 字段的精确格式与值',
                 'positive': 'total=105 且 date=2026-12-25 精确横杠格式',
                 'negative': 'total 不是105或 date 出现斜杠格式时必须拒绝'}
    iso_condition = '直接读取 out.txt，date 必须精确等于 2026-12-25，出现斜杠时拒绝再送审。'
    review1 = {'checks': [{'id': 'E-01', 'sub_issue': 'amount-and-date', 'kind': 'defect', 'outcome': 'fail',
                          'observed': '实测总额100且日期使用斜杠', 'expected': '总额105日期横杠',
                          'next': '修正金额和日期格式并复验', 'evidence': 'failed-evidence.log',
                          'entry': '读取 out.txt 核对金额与日期', 'object': 'out.txt', 'pass_test': pass_test}],
               'scope_freeze_ack': True, 'resubmit_conditions': [iso_condition],
               'thinking': rev_th(archive, task, plan)}
    rc, ret1, _, _ = relay(archive, task, 'review', r1, 'codex', 'rev1', review1, ticket=offer1['ticket'])
    contract1 = (ret1.get('quality') or {}).get('repair_contract') or {}
    check('R5-round1-review-returned-with-rules',
          rc == 0 and ret1.get('state') == 'OFFERED' and bool(contract1.get('condition_rules'))
          and contract1['issues'][0]['verification']['mode'] == 'semantic',
          f'rc={rc} rules={len(contract1.get("condition_rules") or [])}')

    rc_c, pc1, _, _ = relay(archive, task, 'claim', base / 'p1-work', 'workbuddy', 'p1', ticket=ret1['ticket'])
    p1 = Path(pc1['continuation_workspace'])
    shutil.copyfile(p1 / 'failed-evidence.log', p1 / 'renamed-copy.log')
    (p1 / 'pending-reclose-p1.log').write_text('本轮修复后重新核验待办关闭凭据 p1\n', encoding='utf-8')
    close_e01(p1, 'pending-reclose-p1.log')
    issue0 = contract1['issues'][0]

    (p1 / 'out.txt').write_text('total=105\ndate=2026-12-25\n', encoding='utf-8', newline='\n')
    v_bad = []
    for ref in ('failed-evidence.log', 'renamed-copy.log', 'failed-evidence.log#L1', 'failed-evidence.log#L2'):
        ev = quality.evidence(p1, ref)
        pr, _ = repair_gate.verify_contract(p1, contract1, [{
            'repair_id': issue0['repair_id'], 'change': '修正金额日期并复验',
            'evidence_sha256': ev['sha256'], 'evidence_path': ev['path']}])
        v_bad.append(len(pr) > 0)
    check('R5-02-four-old-evidence-variants-rejected-in-verify_contract', all(v_bad), str(v_bad))

    sc_bad = []
    for idx, ref in enumerate(('failed-evidence.log', 'renamed-copy.log', 'failed-evidence.log#L1')):
        repairs = [{'id': 'E-01', 'repair_id': issue0['repair_id'], 'item': 'E-01',
                    'change': '修正金额与日期格式后提交复验说明', 'evidence': ref}]
        rc_b, _, _, _ = relay(archive, task, 'self-check', p1, 'workbuddy', 'p1',
                              {'checks': [{'id': 'E-01', 'observed': '已修金额日期', 'evidence': ref}],
                               'thinking': sc_th(archive, task, plan),
                               'hidden_audit': f34.manual_audit(p1, f'b{idx}'), 'repairs': repairs}, ticket=ret1['ticket'])
        sc_bad.append(rc_b == 1)
    check('R5-02-old-evidence-variants-rejected-on-self-check-cli', all(sc_bad), str(sc_bad))

    def sc_with_out(out_text, tag):
        (p1 / 'out.txt').write_text(out_text, encoding='utf-8', newline='\n')
        rfile = f'ro-{tag}.log'
        (p1 / rfile).write_text(f'本轮 {tag} 从原入口重读结果：{out_text.strip()}，已与源单据逐项核对。\n', encoding='utf-8')
        repairs = [{'id': 'E-01', 'repair_id': issue0['repair_id'], 'item': 'E-01',
                    'change': '修正金额合计与日期输出格式并重新从原入口读取核对', 'evidence': rfile}]
        return relay(archive, task, 'self-check', p1, 'workbuddy', 'p1',
                     {'checks': [{'id': 'E-01', 'observed': out_text.strip(), 'evidence': rfile}],
                      'thinking': sc_th(archive, task, plan),
                      'hidden_audit': f34.manual_audit(p1, tag), 'repairs': repairs}, ticket=ret1['ticket'])

    rc_um, b_um, _, _ = sc_with_out('total=105\ndate=2026/12/25\n', 'um')
    check('R5-01-unmet-date-condition-blocks-self-check',
          rc_um == 1 and '2026-12-25' in str(b_um.get('reason')), f'rc={rc_um} reason={str(b_um.get("reason"))[:140]}')

    rc_ok, b_ok, _, _ = sc_with_out('total=105\ndate=2026-12-25\n', 'ok')
    check('R5-01-compliant-positive-self-check-with-condition-receipts',
          rc_ok == 0 and any(v.get('passed') for v in (b_ok.get('condition_receipts') or {}).values()),
          f'rc={rc_ok} reason={str(b_ok.get("reason"))[:120]}')
    rc_o2, offer2, _, _ = relay(archive, task, 'publish', p1, 'workbuddy', 'p1',
                                draft_for(plan['goal'], 'ro-ok.log'), ticket=ret1['ticket'], receiver='codex')
    check('R5-01-compliant-publish-round2-offered', rc_o2 == 0 and offer2.get('state') == 'OFFERED',
          f'rc={rc_o2} reason={offer2.get("reason")}')

    if not offer2.get('ticket'):
        return
    rc_c2, c2body, _, _ = relay(archive, task, 'claim', base / 'r2-work', 'codex', 'rev2', ticket=offer2['ticket'])
    r2 = Path(c2body['continuation_workspace'])
    (r2 / 'round2-fail.log').write_text('第二轮独立检查发现 out.txt 缺少 currency 字段行。\n', encoding='utf-8')
    cur_row = {'id': 'E-01', 'sub_issue': 'currency-missing', 'outcome': 'fail',
               'observed': '输出缺少 currency 字段行', 'expected': '明确包含 currency=CNY',
               'next': '补充 currency 行并复验', 'entry': '读取 out.txt 的 currency 字段', 'object': 'out.txt',
               'evidence': 'round2-fail.log',
               'pass_test': {'verify_by': '读取 out.txt 核对 currency 字段精确值',
                             'positive': 'currency=CNY 且仅一行币种声明',
                             'negative': '缺少 currency 行或值不为 CNY 时拒绝'}}
    rev2_base = {'checks': [cur_row], 'scope_freeze_ack': True,
                 'resubmit_conditions': ['报告输出必须包含唯一一行 currency=CNY 供原入口检查'],
                 'thinking': rev_th(archive, task, plan)}

    cur_state = json.loads((archive / f'projects/demo/handoffs/{task}/CURRENT.json').read_text('utf-8'))
    rc_e1, _, _, _ = relay(archive, task, 'review', r2, 'codex', 'rev2', rev2_base, ticket=offer2['ticket'])
    cur_after = json.loads((archive / f'projects/demo/handoffs/{task}/CURRENT.json').read_text('utf-8'))
    check('R5-03-new-subissue-without-escape-note-rejected-no-ticket',
          rc_e1 == 1 and cur_after['ticket'] == cur_state['ticket'] and cur_after['revision'] == cur_state['revision'],
          f'rc={rc_e1}')

    cur_vague = dict(cur_row, escape_note={'kind_reason': 'frozen_criterion_missed_initially', 'why_missed': '漏了'})
    rc_e2, _, _, _ = relay(archive, task, 'review', r2, 'codex', 'rev2',
                           {**rev2_base, 'checks': [cur_vague]}, ticket=offer2['ticket'])
    check('R5-03-short-vague-escape-note-rejected', rc_e2 == 1, f'rc={rc_e2}')

    cur_good_escape = dict(cur_row, escape_note={
        'kind_reason': 'frozen_criterion_missed_initially',
        'why_missed': '上一轮初审只聚焦金额和日期两个字段格式，未对币种字段做存在性断言，本轮补齐字段清单核对后新发现'})
    rc_eg, ret2, _, _ = relay(archive, task, 'review', r2, 'codex', 'rev2',
                              {**rev2_base, 'checks': [cur_good_escape]}, ticket=offer2['ticket'])
    c2_contract = (ret2.get('quality') or {}).get('repair_contract') or {}
    snap2 = Path(ret2.get('archive_snapshot') or '/nonexistent')
    md2 = (snap2 / 'files' / 'REPAIR_CONTRACT.md').read_text('utf-8') if (snap2 / 'files' / 'REPAIR_CONTRACT.md').is_file() else ''
    check('R5-01/R5-03-valid-escape-carries-prior-condition-and-rule-forward',
          rc_eg == 0 and iso_condition in (c2_contract.get('resubmit_conditions') or [])
          and any(r.get('field') == 'date' for r in (c2_contract.get('condition_rules') or []))
          and any(r.get('field') == 'currency' for r in (c2_contract.get('condition_rules') or []))
          and '上一轮初审只聚焦金额和日期' in md2,
          f'rc={rc_eg} has_iso={iso_condition in (c2_contract.get("resubmit_conditions") or [])}')

    rc_c2p, pc2, _, _ = relay(archive, task, 'claim', base / 'p2-work', 'workbuddy', 'p2', ticket=ret2['ticket'])
    p2 = Path(pc2['continuation_workspace'])
    (p2 / 'cur-readout-missing.log').write_text('本轮检查仍缺币种字段\n', encoding='utf-8')
    close_e01(p2, 'cur-readout-missing.log')
    (p2 / 'out.txt').write_text('total=105\ndate=2026-12-25\n', encoding='utf-8', newline='\n')
    rep_miss = [{'id': 'currency-missing', 'repair_id': 'currency-missing', 'item': 'E-01',
                 'change': '尝试复验币种字段', 'evidence': 'cur-readout-missing.log'}]
    rc_mm, _, _, _ = relay(archive, task, 'self-check', p2, 'workbuddy', 'p2',
                           {'checks': [{'id': 'E-01', 'observed': 'date 正确但缺 currency', 'evidence': 'cur-readout-missing.log'}],
                            'thinking': sc_th(archive, task, plan),
                            'hidden_audit': f34.manual_audit(p2, 'r2miss'), 'repairs': rep_miss}, ticket=ret2['ticket'])
    check('R5-01-round2-missing-currency-condition-blocks-self-check', rc_mm == 1, f'rc={rc_mm}')

    (p2 / 'out.txt').write_text('total=105\ndate=2026-12-25\ncurrency=CNY\n', encoding='utf-8', newline='\n')
    (p2 / 'cur-readout-ok.log').write_text('本轮完整重读 total=105 date=2026-12-25 currency=CNY 三字段全部一致。\n', encoding='utf-8')
    close_e01(p2, 'cur-readout-ok.log')
    rep_ok = [{'id': 'currency-missing', 'repair_id': 'currency-missing', 'item': 'E-01',
               'change': '补充 currency=CNY 输出并复验全部三字段', 'evidence': 'cur-readout-ok.log', 'root_cause': '初版模板未写入币种字段，已在输出层固定补写 currency'}]
    rc_ok2, b_ok2, _, _ = relay(archive, task, 'self-check', p2, 'workbuddy', 'p2',
                                {'checks': [{'id': 'E-01', 'observed': '金额日期币种三字段均符合', 'evidence': 'cur-readout-ok.log'}],
                                 'thinking': sc_th(archive, task, plan),
                                 'hidden_audit': f34.manual_audit(p2, 'r2ok'), 'repairs': rep_ok}, ticket=ret2['ticket'])
    check('R5-01-round2-all-conditions-met-self-check-pass', rc_ok2 == 0, f'rc={rc_ok2} reason={b_ok2.get("reason")}')

    # ---- Closure mode escape_note ----
    ct = 'closure-escape'
    co = init_proj(base, ct, 'merged: 100\n', criterion='汇总金额可复算且含日期')
    cplan_req = {'goal': '交付对账结果', 'producer': 'workbuddy', 'reviewer': 'codex', 'items': ['E-01'], 'artifacts': ['out.txt']}
    rc, cpb, _, _ = relay(archive, ct, 'prepare', co, 'workbuddy', 'p0', cplan_req)
    assert rc == 0, cpb
    cplan = cpb['plan']
    base_draft = {'goal': cplan['goal'], 'scope': 'isolated', 'stage': 's', 'next': 'n',
                  'files': ['out.txt'], 'changes': [], 'decisions': [], 'attempts': [], 'open': [], 'completed': []}
    (co / 'e0.txt').write_text('初始检查金额100\n', encoding='utf-8')
    close_e01(co, 'e0.txt')
    rc, sc_c0, _, _ = relay(archive, ct, 'self-check', co, 'workbuddy', 'p0',
                            {'checks': [{'id': 'E-01', 'observed': 'merged100', 'evidence': 'e0.txt'}],
                             'thinking': sc_th(archive, ct, cplan), 'hidden_audit': f34.manual_audit(co, 'c0')})
    assert rc == 0, sc_c0
    rc, off_c, _, _ = relay(archive, ct, 'publish', co, 'workbuddy', 'p0',
                            {**base_draft, 'completed': [{'item': 'E-01', 'evidence': 'e0.txt'}]}, receiver='codex')
    assert rc == 0
    ticket = off_c['ticket']
    batch_id = None
    for rnd in (1, 2, 3):
        rc_c, cb, _, _ = relay(archive, ct, 'claim', base / f'c-rev-{rnd}', 'codex', 'rev', ticket=ticket)
        rw = Path(cb['continuation_workspace'])
        evn = f'cfail-{rnd}.txt'
        (rw / evn).write_text(f'第{rnd}轮独立审核：金额仍不符。\n', encoding='utf-8')
        row = {'id': 'E-01', 'sub_issue': f'round-{rnd}-issue', 'outcome': 'fail', 'observed': f'第{rnd}轮数值不符',
               'expected': f'merged 等于 {100 + rnd * 10}', 'next': '继续修正金额', 'evidence': evn,
               'pass_test': {'verify_by': '读取 out.txt 核对 merged 数值等于预期',
                             'positive': f'merged 等于 {100 + rnd * 10} 且复验命令退出码为0',
                             'negative': 'merged 仍为旧值时复验失败'}}
        if rnd > 1:
            row['escape_note'] = {'kind_reason': 'frozen_criterion_missed_initially',
                                  'why_missed': f'第{rnd}轮改用扩展样本区间复算后发现上一轮未覆盖的数值偏差'}
        rc, rbody_c, _, _ = relay(archive, ct, 'review', rw, 'codex', 'rev',
                                  {'checks': [row], 'scope_freeze_ack': True,
                                   'resubmit_conditions': [f'修正 merged 数值达到 {100 + rnd * 10} 并通过原入口复验'],
                                   'thinking': rev_th(archive, ct, cplan)},
                                  ticket=ticket)
        assert rc == 0 and rbody_c.get('state') == 'OFFERED', f'round {rnd} review failed: {rc} {rbody_c}'
        ticket = rbody_c['ticket']
        batch_id = ((rbody_c.get('quality') or {}).get('batch') or {}).get('batch_id') or batch_id
        rc_c, pcb, _, _ = relay(archive, ct, 'claim', base / f'c-prod-{rnd}', 'workbuddy', f'p{rnd}', ticket=ticket)
        p_work = Path(pcb['continuation_workspace'])
        p_sess = f'p{rnd}'
        (p_work / 'out.txt').write_text(f'merged: {100 + rnd * 10}\n', encoding='utf-8')
        evp = f'pev-{rnd}.txt'
        (p_work / evp).write_text(f'本轮修改后复验输出 merged: {100 + rnd * 10}\n', encoding='utf-8')
        close_e01(p_work, evp)
        rid_prev = (((rbody_c.get('quality') or {}).get('repair_contract') or {}).get('issues') or [{}])[0].get('repair_id')
        rep_p = [{'id': f'round-{rnd}-issue', 'repair_id': rid_prev, 'item': 'E-01',
                  'change': '调整汇总金额并复跑原入口记录新输出', 'evidence': evp, 'root_cause': f'汇总系数在第{rnd}轮修正为正确基准'}]
        rc, scb, _, _ = relay(archive, ct, 'self-check', p_work, 'workbuddy', p_sess,
                              {'checks': [{'id': 'E-01', 'observed': f'merged {100 + rnd*10}', 'evidence': evp}],
                               'thinking': sc_th(archive, ct, cplan),
                               'hidden_audit': f34.manual_audit(p_work, f'c{rnd}'), 'repairs': rep_p}, ticket=ticket)
        assert rc == 0, f'round {rnd} producer self-check failed: {scb}'
        last_round_sig = scb.get('signature')
        last_round_ev = evp
        if rnd < 3:
            rc, off_next, _, _ = relay(archive, ct, 'publish', p_work, 'workbuddy', p_sess,
                                       {**base_draft, 'completed': [{'item': 'E-01', 'evidence': evp}]},
                                       ticket=ticket, receiver='codex')
            assert rc == 0 and off_next.get('state') == 'OFFERED', f'round {rnd} publish failed: {off_next}'
            ticket = off_next['ticket']

    sig_for_closure = last_round_sig
    ev_for_closure = last_round_ev

    closure_req = {'mode': 'independent_closure', 'batch_id': batch_id, 'candidate_signature': sig_for_closure,
                   'frozen_items': ['E-01'], 'reviewer': 'codex', 'producer': 'workbuddy'}
    rc, offerc, _, _ = relay(archive, ct, 'publish', p_work, 'workbuddy', p_sess,
                             {**base_draft, 'completed': [{'item': 'E-01', 'evidence': ev_for_closure}],
                              'closure': closure_req}, ticket=ticket, receiver='codex')
    check('R5-closure-setup-reaches-closure-reviewing',
          rc == 0 and offerc.get('state') == 'OFFERED' and (offerc.get('quality') or {}).get('phase') == 'closure_reviewing',
          f'rc={rc} phase={(offerc.get("quality") or {}).get("phase")} reason={str(offerc.get("reason"))[:120]}')

    rc_c, ccb, _, _ = relay(archive, ct, 'claim', base / 'c-closure-rev', 'codex', 'crev', ticket=offerc['ticket'])
    crw = Path(ccb['continuation_workspace'])
    (crw / 'cl-fail.txt').write_text('结案核验发现独立新问题字段 currency 缺失。\n', encoding='utf-8')
    cl_row = {'id': 'E-01', 'sub_issue': 'closure-brand-new-sub', 'outcome': 'fail',
              'observed': '结案阶段发现新的币种字段缺失子问题', 'expected': '含 currency=CNY',
              'next': '补充币种字段', 'evidence': 'cl-fail.txt',
              'pass_test': {'verify_by': '读取 out.txt 核对 currency 字段值',
                            'positive': 'currency=CNY 且复验命令退出码为0',
                            'negative': '缺少 currency 字段时拒绝结案通过'}}
    cl_thinking = f34.make_thinking('review', quality._task_text(cplan, cand_q(archive, ct)))
    cur_t = json.loads((archive / f'projects/demo/handoffs/{ct}/CURRENT.json').read_text('utf-8'))
    rc_noesc, b_ne, _, _ = relay(archive, ct, 'review', crw, 'codex', 'crev',
                                 {'checks': [cl_row], 'scope_freeze_ack': True,
                                  'resubmit_conditions': ['结案补验必须包含唯一一行 currency=CNY 并通过复验命令'],
                                  'thinking': cl_thinking}, ticket=offerc['ticket'])
    after_t = json.loads((archive / f'projects/demo/handoffs/{ct}/CURRENT.json').read_text('utf-8'))
    q_still = json.loads((archive / f'projects/demo/handoffs/{ct}/QUALITY.json').read_text('utf-8'))
    check('R5-03-closure-new-subissue-missing-escape-rejected-no-reset-no-ticket',
          rc_noesc == 1 and after_t['ticket'] == cur_t['ticket'] and after_t['state'] == cur_t['state']
          and after_t['revision'] == cur_t['revision']
          and int((q_still.get('batch') or {}).get('batch_round', 0)) == 3,
          f'rc={rc_noesc} ticket_same={after_t["ticket"] == cur_t["ticket"]} batch_round={(q_still.get("batch") or {}).get("batch_round")}')

    cl_row_ok = dict(cl_row, escape_note={
        'kind_reason': 'prior_untestable_now_verified',
        'why_missed': '前序结案材料缺少币种导出文件无法检查该字段，本轮补齐导出原件后才具备核验条件从而新发现'})
    rc_okc, cf_body, _, _ = relay(archive, ct, 'review', crw, 'codex', 'crev',
                                  {'checks': [cl_row_ok], 'scope_freeze_ack': True,
                                   'resubmit_conditions': ['结案补验必须包含唯一一行 currency=CNY 并通过复验命令'],
                                   'thinking': cl_thinking}, ticket=offerc['ticket'])
    qb = (cf_body.get('quality') or {}).get('batch') or {}
    check('R5-03-closure-valid-escape-explained-failure-stays-batch3-no-ordinary-round',
          rc_okc == 0 and (cf_body.get('quality') or {}).get('batch_round') == 3
          and len(qb.get('history') or []) == 3 and (qb.get('closure') or {}).get('status') == 'failed',
          f'rc={rc_okc} batch_round={(cf_body.get("quality") or {}).get("batch_round")}')


def main():
    with tempfile.TemporaryDirectory(prefix='r35-core-gates-') as td:
        base = Path(td).resolve()
        section_r3(base)
        section_r4(base)
        section_r5(base)
    passed, total = sum(CHECKS), len(CHECKS)
    if passed != total:
        print(f'[FAIL] r35 core gates {passed}/{total}')
        return 1
    print(f'[PASS] r35 core gates {passed}/{total}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
