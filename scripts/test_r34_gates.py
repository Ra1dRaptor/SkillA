#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4.1.0-rc.2 gate end-to-end CLI tests (no monkeypatching; fresh relay.py processes).

Covers:
  - self-check requires substantive `thinking` (router stage=self_check) and `hidden_audit`
    (>=4 attack categories with real distinct evidence, >=2 adversarial objections, no known open defects);
  - probe_runner probe_run_id binding: publish refused after artifact changes after probing;
  - review requires `thinking`, per-blocker `pass_test` (verify_by/positive/negative non-vague),
    `resubmit_conditions` and `scope_freeze_ack=true`, escape_note on 2nd-round new blockers;
  - semantic blockers refuse repair receipts citing the exact frozen failed evidence again;
  - handoff_delivery.prompt == prompt == handoff_block, role-specific guidance embedded;
  - non-quality cross-agent publish --to refuses without handoff_check.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

CHECKS = []


def check(name, ok, detail=''):
    CHECKS.append(bool(ok))
    if not ok:
        print('[FAIL]', name, str(detail)[:400], flush=True)
    return bool(ok)


def clean_env():
    e = dict(os.environ)
    e.pop('PYTHONPATH', None)
    e['PYTHONUTF8'] = '1'
    e['CODEBUDDY_SAFE_DELETE_ENABLED'] = '0'
    return e


def cli(script, *args, timeout=120):
    return subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / script), *map(str, args)],
                          cwd=str(ROOT), env=clean_env(), capture_output=True, text=True,
                          encoding='utf-8', timeout=timeout)


def rcall(archive, task, action, work, agent, session, req=None, ticket=None, receiver=None, review=False):
    args = ['--archive-root', str(archive), '--project', 'demo', '--task', task, action,
            '--agent', agent, '--session', session, '--workspace', str(work)]
    if ticket:
        args += ['--parent-ticket' if action == 'publish' else '--ticket', ticket]
    if action == 'publish':
        args += ['--to', receiver] if receiver else (['--review'] if review else [])
    if req is not None:
        cfg = Path(work) / ('r34-req-' + action + '.json')
        cfg.write_text(json.dumps(req, ensure_ascii=False), encoding='utf-8', newline='\n')
        args += ['--request', str(cfg)]
    proc = cli('relay.py', *args)
    try:
        body = json.loads(proc.stdout)
    except ValueError:
        body = {'state': 'PARSE_FAIL', 'raw': proc.stdout, 'err': proc.stderr}
    return proc.returncode, body


def rejected(label, rc, body, needle=''):
    reason = str(body.get('reason') or body.get('raw') or '')
    ok = rc != 0 and body.get('state') == 'REJECT' and (not needle or needle in reason)
    return check(label, ok, f'rc={rc} body={reason[:220]} (expect needle {needle!r})')


def make_thinking(stage, text, domain='engineering', deliverable='implementation'):
    import thinking_router
    applied = []
    for m in thinking_router.required_methods(stage, text, domain=domain, deliverable=deliverable):
        mid = m['id']
        steps = thinking_router.METHODS[mid].get('steps') or ['逐项核查']
        applied.append({
            'id': mid,
            'trigger': f'{stage} 阶段与任务特征触发 {mid}',
            'finding': f'用 {m["name"]} 针对当前任务分析发现：{thinking_router.METHODS[mid].get("summary", "")[:45]}（{mid}）',
            'decision_change': f'因此针对 {mid} 调整动作：{str(steps[0])[:45]}，写入本轮必执行清单（{mid}）',
        })
    return {'applied': applied}


def close_item(work, ident, evidence):
    from protocol_lib import checklist
    p = Path(work) / evidence
    if not p.is_file():
        p.write_text(f'closed evidence for {ident}: {evidence}\n', encoding='utf-8')
    if not checklist.close(Path(work), ident, evidence):
        raise RuntimeError('checklist close failed for ' + ident)


def manual_audit(work, tag):
    work = Path(work)
    out = work / 'audit-manual'
    out.mkdir(parents=True, exist_ok=True)
    cats = ['boundary', 'failure_recovery', 'state_concurrency', 'compat_caller']
    probes, evs = [], []
    for i, c in enumerate(cats):
        rel = f'audit-manual/{tag}-{c}.log'
        (work / rel).write_text(f'{c} manual verification {tag}: ran negative input from real entry, observed expected rejection.\n',
                                encoding='utf-8', newline='\n')
        evs.append(rel)
        probes.append({'category': c, 'hypothesis': f'怀疑 {c} 极端输入导致交付出错（{tag}）',
                       'method': f'构造 {c} 非法与极值输入从真实入口实测（{tag}）', 'evidence': rel,
                       'observed': f'{c} 实测拒绝非法输入且输出符合判据（{tag}）', 'outcome': 'clean'})
    return {'probes': probes,
            'adversarial_objections': [
                {'objection': f'最强异议一：非法输入是否被静默吞掉（{tag}）', 'disposition': 'refuted',
                 'reason': f'非空校验实测拒绝非法输入并留日志（{tag}）', 'evidence': evs[0]},
                {'objection': f'最强异议二：重复调用是否产生脏状态（{tag}）', 'disposition': 'fixed',
                 'reason': f'幂等分支复跑两次结果一致（{tag}）', 'evidence': evs[1]}],
            'no_unresolved_defects': True}


def self_test():
    import relay as relay_mod
    from protocol_lib import quality as quality_mod

    with tempfile.TemporaryDirectory(prefix='erp-r34-gates-') as td:
        base_dir = Path(td).resolve()
        archive = base_dir / 'archive'
        check('init-archive', cli('workbench.py', '--archive-root', archive, 'init', '--project', 'demo').returncode == 0)

        # ---------------- Part 1: quality contract self-check / review / repair ----------------
        task = 'r34-q1'
        origin = base_dir / 'origin'
        origin.mkdir()
        (origin / 'PENDING.md').write_text(
            '- [ ] E-01 金额与日期对账\n  - 验收判据：汇总金额等于105且含日期\n  - 依赖：无\n  - 证据：\n'
            '- [ ] E-02 明细说明\n  - 验收判据：每条差异有来源与日期说明\n  - 依赖：无\n  - 证据：\n',
            encoding='utf-8', newline='\n')
        (origin / 'out.txt').write_text('total=100\n', encoding='utf-8')
        check('init-task', cli('task_guard.py', '--root', origin, '--init', task, '--session-id', 'p0').returncode == 0)
        plan_req = {'goal': '交付金额105与日期说明的对账实现', 'producer': 'workbuddy', 'reviewer': 'codex',
                    'items': ['E-01', 'E-02'], 'artifacts': ['out.txt']}
        rc, prep = rcall(archive, task, 'prepare', origin, 'workbuddy', 'p0', plan_req)
        check('prepare-ok', rc == 0, prep)
        plan = prep['plan']
        close_item(origin, 'E-01', 'e0-1.log')
        close_item(origin, 'E-02', 'e0-2.log')
        base_sc = {'checks': [{'id': 'E-01', 'observed': 'total=100 已核', 'evidence': 'e0-1.log'},
                              {'id': 'E-02', 'observed': '明细已说明', 'evidence': 'e0-2.log'}]}
        base_dir_h = relay_mod.location(archive, 'demo', task)
        t_text = quality_mod._task_text(plan, {})
        good_think = make_thinking('self_check', t_text, deliverable='implementation')
        good_ha = manual_audit(origin, 'sc0')

        rc, b = rcall(archive, task, 'self-check', origin, 'workbuddy', 'p0', base_sc)
        rejected('N1 self-check 缺 thinking 拒', rc, b, 'thinking')
        rc, b = rcall(archive, task, 'self-check', origin, 'workbuddy', 'p0', {**base_sc, 'thinking': good_think})
        rejected('N2 self-check 缺 hidden_audit 拒', rc, b, 'hidden_audit')
        bad_t = {'applied': good_think['applied'][1:]}
        rc, b = rcall(archive, task, 'self-check', origin, 'workbuddy', 'p0', {**base_sc, 'thinking': bad_t, 'hidden_audit': good_ha})
        rejected('N3 thinking 缺必需方法ID拒', rc, b)
        fake_t = json.loads(json.dumps(good_think))
        fake_t['applied'][0]['finding'] = '已思考'
        rc, b = rcall(archive, task, 'self-check', origin, 'workbuddy', 'p0', {**base_sc, 'thinking': fake_t, 'hidden_audit': good_ha})
        rejected('N4 thinking 套话拒', rc, b)

        ha_fewer = json.loads(json.dumps(good_ha))
        ha_fewer['probes'] = ha_fewer['probes'][:3]
        rc, b = rcall(archive, task, 'self-check', origin, 'workbuddy', 'p0',
                      {**base_sc, 'thinking': good_think, 'hidden_audit': ha_fewer})
        rejected('N5 hidden_audit 攻击面类别不足4拒', rc, b, '4')
        ha_same_ev = json.loads(json.dumps(good_ha))
        for p in ha_same_ev['probes']:
            p['evidence'] = ha_same_ev['probes'][0]['evidence']
        rc, b = rcall(archive, task, 'self-check', origin, 'workbuddy', 'p0',
                      {**base_sc, 'thinking': good_think, 'hidden_audit': ha_same_ev})
        rejected('N6 hidden_audit 全部共用同一证据拒', rc, b, '同一')
        ha_bad_obj = json.loads(json.dumps(good_ha))
        ha_bad_obj['adversarial_objections'][0]['disposition'] = 'ignore'
        rc, b = rcall(archive, task, 'self-check', origin, 'workbuddy', 'p0',
                      {**base_sc, 'thinking': good_think, 'hidden_audit': ha_bad_obj})
        rejected('N7 对抗异议未反驳/修复拒', rc, b, 'disposition')
        ha_unres = json.loads(json.dumps(good_ha))
        ha_unres['no_unresolved_defects'] = False
        rc, b = rcall(archive, task, 'self-check', origin, 'workbuddy', 'p0',
                      {**base_sc, 'thinking': good_think, 'hidden_audit': ha_unres})
        rejected('N8 声明非无未决缺陷拒', rc, b)

        # Positive P1: real probe_runner run bound to out.txt
        p_spec = {'artifacts': ['out.txt'], 'probes': [
            {'id': f'pp-{i}', 'category': c,
             'command': f'"{sys.executable}" -c "print(\'PASS-{c}\')"', 'contains': f'PASS-{c}'}
            for i, c in enumerate(['boundary', 'failure_recovery', 'state_concurrency', 'compat_caller'])]}
        spec_path = origin / 'probe-spec.json'
        spec_path.write_text(json.dumps(p_spec, ensure_ascii=False), encoding='utf-8')
        proc_run = cli('probe_runner.py', 'run', '--workspace', origin, '--spec', spec_path)
        run_doc = json.loads(proc_run.stdout) if proc_run.stdout.strip() else {}
        check('P1 probe_runner 真实执行全过', proc_run.returncode == 0 and run_doc.get('all_ok') is True, proc_run.stderr)

        run_ha = {'probe_run_id': run_doc.get('run_id'),
                  'probes': [{'id': p['id'], 'hypothesis': f"针对 {p['category']} 猜想会出现越界崩溃或错误输出（探针实测）"}
                             for p in p_spec['probes']],
                  'adversarial_objections': good_ha['adversarial_objections'],
                  'no_unresolved_defects': True}
        sc_req = {**base_sc, 'thinking': good_think, 'hidden_audit': run_ha}
        rc, sc = rcall(archive, task, 'self-check', origin, 'workbuddy', 'p0', sc_req)
        check('P2 probe_run 模式 self-check 通过', rc == 0 and sc.get('next_guidance'), sc)
        hidden_paths = (sc.get('hidden_audit') or {}).get('evidence_paths') or []
        check('P2 探针日志纳入证据路径',
              sum(1 for p in hidden_paths if str(p).startswith('reports/probes/')) >= 4 and len(hidden_paths) >= 6)

        draft = {'goal': plan['goal'], 'scope': '授权内对账交付', 'stage': '自检通过待审核', 'next': '独立审核',
                 'files': ['out.txt'], 'changes': [], 'decisions': [], 'attempts': [],
                 'completed': [{'item': 'E-01', 'evidence': 'e0-1.log'}], 'open': []}
        rc, offer = rcall(archive, task, 'publish', origin, 'workbuddy', 'p0', draft, receiver='codex')
        check('P3 self-check 后 publish --to 成功', rc == 0 and offer.get('state') == 'OFFERED', offer)
        hd = offer.get('handoff_delivery') or {}
        bpath = relay_mod.location(archive, 'demo', task)
        hb = relay_mod.handoff_block(bpath)
        check('P3 handoff_delivery.prompt 与 prompt/handoff_block 一致',
              bool(hd.get('prompt')) and hd['prompt'] == offer.get('prompt') == hb and hd.get('required_in_final_reply') is True)
        check('P3 给审核端提示词内含准出判据与思维指令',
              'pass_test' in offer['prompt'] and 'thinking_router.py' in offer['prompt'] and 'scope_freeze_ack' in offer['prompt'])
        cp = json.loads((Path(offer['archive_snapshot']) / 'checkpoint.json').read_text('utf-8'))
        check('P3 快照打包隐藏狩猎证据日志', set(hidden_paths).issubset(set(cp.get('files', {}))))

        # ---------------- Reviewer gates ----------------
        rev = base_dir / 'rev1'
        rev.mkdir()
        rc, rec = rcall(archive, task, 'claim', rev, 'codex', 'r0', ticket=offer['ticket'])
        check('claim reviewer', rc == 0, rec)
        rw = Path(rec['continuation_workspace'])
        (rw / 'audit-e1.log').write_text('independent check: total=100 date missing\n', encoding='utf-8')
        (rw / 'audit-e2.log').write_text('independent check: details present\n', encoding='utf-8')
        rev_base = {'checks': [
            {'id': 'E-01', 'outcome': 'fail', 'observed': '实测汇总为100且缺少日期字段', 'expected': '汇总金额等于105且含日期字段',
             'next': '修正汇总计算并输出日期', 'evidence': 'audit-e1.log'},
            {'id': 'E-02', 'outcome': 'pass', 'observed': '明细说明齐全', 'evidence': 'audit-e2.log'},
        ]}
        r_text = quality_mod._task_text(plan, rw_quality_history(bpath))
        r_think = make_thinking('review', r_text, deliverable='implementation')

        rc, b = rcall(archive, task, 'review', rw, 'codex', 'r0', rev_base, ticket=offer['ticket'])
        rejected('R1 review 缺 thinking 拒', rc, b, 'thinking')
        rc, b = rcall(archive, task, 'review', rw, 'codex', 'r0', {**rev_base, 'thinking': r_think}, ticket=offer['ticket'])
        rejected('R2 review 非通过项缺 pass_test 拒', rc, b, 'pass_test')

        def with_pt(pt, expected='汇总金额等于105且含日期字段', extra=None):
            rows = json.loads(json.dumps(rev_base['checks']))
            rows[0]['pass_test'] = pt
            rows[0]['expected'] = expected
            body = {'checks': rows, 'thinking': r_think, 'scope_freeze_ack': True,
                    'resubmit_conditions': ['全量对账测试脚本退出码为0且输出 total=105']}
            if extra:
                body.update(extra)
            return body

        good_pt = {'verify_by': '运行 python check_total.py 读取汇总输出并核对日期列',
                   'positive': '输出 total=105 且 date 非空，脚本退出码为 0',
                   'negative': '输出 total=100 或 date 为空，或脚本退出码非 0'}
        rc, b = rcall(archive, task, 'review', rw, 'codex', 'r0', with_pt({**good_pt, 'positive': '符合预期'}), ticket=offer['ticket'])
        rejected('R3 pass_test 套话 positive 拒', rc, b, 'positive')
        rc, b = rcall(archive, task, 'review', rw, 'codex', 'r0', with_pt({**good_pt, 'negative': '不对就拒'}), ticket=offer['ticket'])
        rejected('R4 pass_test 过短 negative 拒', rc, b, 'negative')
        rc, b = rcall(archive, task, 'review', rw, 'codex', 'r0', with_pt({**good_pt, 'negative': good_pt['positive']}), ticket=offer['ticket'])
        rejected('R5 pass_test 正反例相同拒', rc, b, '相同')
        rc, b = rcall(archive, task, 'review', rw, 'codex', 'r0',
                      with_pt(good_pt, expected='符合要求'), ticket=offer['ticket'])
        rejected('R6 expected 套话拒', rc, b)
        rc, b = rcall(archive, task, 'review', rw, 'codex', 'r0',
                      with_pt(good_pt, extra={'scope_freeze_ack': False}), ticket=offer['ticket'])
        rejected('R7 未确认 scope_freeze_ack 拒', rc, b, 'scope_freeze_ack')
        rc, b = rcall(archive, task, 'review', rw, 'codex', 'r0',
                      with_pt(good_pt, extra={'resubmit_conditions': ['符合要求']}), ticket=offer['ticket'])
        rejected('R8 resubmit_conditions 套话拒', rc, b)

        rc, ret1 = rcall(archive, task, 'review', rw, 'codex', 'r0', with_pt(good_pt), ticket=offer['ticket'])
        check('P4 合格 review 退回并交棒生产端', rc == 0 and ret1.get('state') == 'OFFERED' and ret1.get('receiver') == 'workbuddy', ret1)
        issues = ((ret1.get('quality') or {}).get('repair_contract') or {}).get('issues') or []
        check('P4 repair_contract 携带 pass_test 与具体正反例',
              bool(issues) and issues[0].get('pass_test', {}).get('positive') == good_pt['positive']
              and good_pt['positive'] in str(issues[0].get('positive_example')))
        rc_body = Path(ret1['archive_snapshot']) / 'files' / 'REPAIR_CONTRACT.md'
        check('P4 REPAIR_CONTRACT.md 写入下次送审准入标准',
              rc_body.is_file() and '下次送审准入标准' in rc_body.read_text('utf-8') and good_pt['verify_by'] in rc_body.read_text('utf-8'))
        check('P4 给生产端提示词内含自审与隐藏狩猎指令',
              'hidden_audit' in ret1['prompt'] and 'self-check' in ret1['prompt'] and ret1['handoff_delivery']['prompt'] == ret1['prompt'])

        # ---------------- Producer return: semantic evidence reuse refused, real fix passes ----------------
        p2 = base_dir / 'prod2'
        p2.mkdir()
        rc, rec2 = rcall(archive, task, 'claim', p2, 'workbuddy', 'p1', ticket=ret1['ticket'])
        check('claim producer return', rc == 0, rec2)
        pw = Path(rec2['continuation_workspace'])
        (pw / 'out.txt').write_text('total=105\ndate=2026-12-25\n', encoding='utf-8')
        (pw / 'fix-e1.log').write_text('rerun check: total=105 date=2026-12-25 exit=0\n', encoding='utf-8')
        close_item(pw, 'E-01', 'fix-e1.log')
        close_item(pw, 'E-02', 'e0-2.log')
        hist_pw = quality_mod._task_text(plan, {'blockers': [{'observation': '实测汇总为100且缺少日期字段'}]})
        pthink2 = make_thinking('self_check', hist_pw, deliverable='implementation')
        sc2_base = {'checks': [{'id': 'E-01', 'observed': 'total=105 且含日期', 'evidence': 'fix-e1.log'},
                               {'id': 'E-02', 'observed': '明细齐全', 'evidence': 'e0-2.log'}],
                    'thinking': pthink2, 'hidden_audit': manual_audit(pw, 'sc-ret')}
        # Reuse exact failed evidence file packed in snapshot (audit-e1.log) -> semantic verify must refuse
        sc2_reuse = {**sc2_base, 'repairs': [
            {'id': 'E-01', 'change': '重新计算金额并补充日期字段', 'evidence': 'audit-e1.log'},
            {'id': 'E-02', 'change': '复核明细说明无需变更', 'evidence': 'e0-2.log'}]}
        # Only blockers need repairs; include E-01 using the exact reviewer failed log
        sc2_reuse['repairs'] = [{'id': 'E-01', 'change': '重新计算金额并补充日期字段', 'evidence': 'audit-e1.log'}]
        rc, b = rcall(archive, task, 'self-check', pw, 'workbuddy', 'p1', sc2_reuse, ticket=ret1['ticket'])
        rejected('R9 语义类阻断复用原失败证据被拒', rc, b)

        sc2_good = {**sc2_base, 'repairs': [
            {'id': 'E-01', 'change': '重写汇总读取逻辑输出105并格式化日期列', 'evidence': 'fix-e1.log', 'after': 'total=105'}]}
        # Hidden audit runs AFTER repair verification; sc2_base already has thinking+hidden_audit
        rc, sc2 = rcall(archive, task, 'self-check', pw, 'workbuddy', 'p1', sc2_good, ticket=ret1['ticket'])
        check('P5 真实修复+新证据 self-check 通过', rc == 0, sc2)
        draft2 = {**draft, 'stage': '返工完成再送审', 'completed': [{'item': 'E-01', 'evidence': 'fix-e1.log'}]}
        rc, offer2 = rcall(archive, task, 'publish', pw, 'workbuddy', 'p1', draft2, ticket=ret1['ticket'], receiver='codex')
        check('P6 返工 self-check 后 publish 成功', rc == 0 and offer2.get('state') == 'OFFERED', offer2)

        # Modify artifact AFTER self-check -> publish must refuse (both binding and hidden audit check)
        task_b = 'r34-q2'
        ob = base_dir / 'origin-b'
        ob.mkdir()
        (ob / 'PENDING.md').write_text('- [ ] E-01 汇总\n  - 验收判据：金额为105\n  - 依赖：无\n  - 证据：\n', encoding='utf-8')
        (ob / 'out.txt').write_text('total=105\n', encoding='utf-8')
        cli('task_guard.py', '--root', ob, '--init', task_b, '--session-id', 'pb')
        rcall(archive, task_b, 'prepare', ob, 'workbuddy', 'pb',
              {'goal': '核对汇总金额实现', 'producer': 'workbuddy', 'reviewer': 'codex', 'items': ['E-01'], 'artifacts': ['out.txt']})
        close_item(ob, 'E-01', 'b-e1.log')
        bb = relay_mod.location(archive, 'demo', task_b)
        bplan = json.loads((bb / 'QUALITY.json').read_text('utf-8'))['plan']
        bt = make_thinking('self_check', quality_mod._task_text(bplan, {}), deliverable='implementation')
        rc, scb = rcall(archive, task_b, 'self-check', ob, 'workbuddy', 'pb',
                        {'checks': [{'id': 'E-01', 'observed': 'total=105', 'evidence': 'b-e1.log'}],
                         'thinking': bt, 'hidden_audit': manual_audit(ob, 'b0')})
        check('P7 第二任务 self-check 通过', rc == 0, scb)
        (ob / 'out.txt').write_text('total=105\n# post-selfcheck tamper\n', encoding='utf-8')
        bdraft = {'goal': bplan['goal'], 'scope': '授权内', 'stage': 's', 'next': 'n', 'files': ['out.txt'],
                  'changes': [], 'decisions': [], 'attempts': [], 'open': [], 'completed': [{'item': 'E-01', 'evidence': 'b-e1.log'}]}
        rc, b = rcall(archive, task_b, 'publish', ob, 'workbuddy', 'pb', bdraft, receiver='codex')
        rejected('R10 self-check 后改动成品送审被拒', rc, b)

        # Re-review new blocker escape_note enforcement: reuse offer2 review pass then a fresh review via new return
        # (direct unit call to validate_escape_note path through review on offer2)
        rev2 = base_dir / 'rev2'
        rev2.mkdir()
        rc, rec3 = rcall(archive, task, 'claim', rev2, 'codex', 'r0', ticket=offer2['ticket'])
        rw2 = Path(rec3['continuation_workspace'])
        (rw2 / 'audit2-e1.log').write_text('round2 found date format off: 2026/12/25\n', encoding='utf-8')
        r_text2 = quality_mod._task_text(plan, rw_quality_history(bpath))
        r_think2 = make_thinking('review', r_text2, deliverable='implementation')
        rows2 = [
            {'id': 'E-01', 'outcome': 'fail', 'observed': '日期为斜杠格式与合同不符', 'expected': '日期须为 YYYY-MM-DD 横杠格式',
             'next': '改日期格式化为 YYYY-MM-DD', 'evidence': 'audit2-e1.log',
             'pass_test': {'verify_by': '运行日期格式断言脚本核对 out.txt 的 date 字段正则',
                           'positive': 'date 字段匹配 ^2026-12-25$ 且脚本退出码 0',
                           'negative': 'date 仍为 2026/12/25 斜杠格式或正则断言失败'}},
            {'id': 'E-02', 'outcome': 'pass', 'observed': '明细正常', 'evidence': 'audit-e2.log'},
        ]
        # E-01 was a prior blocker, so escape_note is NOT required for it; force a previously-passing item E-02 to fail:
        rows2[0]['outcome'] = 'pass'
        rows2[0]['observed'] = '金额105与横杠日期均达标'
        rows2[1] = {'id': 'E-02', 'outcome': 'fail', 'observed': '明细缺来源编号', 'expected': '每条明细带来源编号',
                    'next': '在明细行补来源编号', 'evidence': 'audit2-e1.log',
                    'pass_test': {'verify_by': '运行明细来源校验脚本检查每行来源字段非空',
                                  'positive': '全部明细行来源编号非空且脚本退出码 0',
                                  'negative': '任一行来源编号为空或脚本退出码非 0'}}
        body2 = {'checks': rows2, 'thinking': r_think2, 'scope_freeze_ack': True,
                 'resubmit_conditions': ['明细来源校验与金额日期校验均退出码 0']}
        rc, b = rcall(archive, task, 'review', rw2, 'codex', 'r0', body2, ticket=offer2['ticket'])
        rejected('R11 复审新阻断缺 escape_note 拒', rc, b, 'escape_note')
        rows2[1]['escape_note'] = {'kind_reason': 'prior_untestable_now_verified',
                                   'why_missed': '上一轮明细证据只截了汇总段未含完整行，本轮独立重跑全表才发现来源缺失'}
        rc, b = rcall(archive, task, 'review', rw2, 'codex', 'r0', body2, ticket=offer2['ticket'])
        check('P8 复审新阻断附 escape_note 后可录入并一次退回', rc == 0 and b.get('state') == 'OFFERED', b)

        # ---------------- Part 2: non-quality cross-agent publish --to requires handoff_check ----------------
        task_p = 'r34-plain'
        po = base_dir / 'plain-origin'
        po.mkdir()
        (po / 'PENDING.md').write_text('- [ ] P-01 接口联调\n', encoding='utf-8')
        (po / 'input.txt').write_text('payload sample\n', encoding='utf-8')
        cli('task_guard.py', '--root', po, '--init', task_p, '--session-id', 'ps0')
        pdraft = {'goal': '完成接口联调并移交联调记录', 'scope': '本机联调', 'stage': '阶段移交', 'next': '接手端复验接口',
                  'files': ['input.txt'], 'changes': [], 'decisions': [], 'attempts': [],
                  'completed': [{'item': '联调记录', 'evidence': 'input.txt'}], 'open': []}
        rc, b = rcall(archive, task_p, 'publish', po, 'codex', 'ps0', pdraft, receiver='workbuddy')
        rejected('P-neg1 无合同跨端 publish 缺 handoff_check 拒', rc, b, 'handoff_check')
        bad_hc = {'verified': [{'item': '联调记录已自审', 'evidence': 'input.txt'}], 'criteria_for_receiver': []}
        rc, b = rcall(archive, task_p, 'publish', po, 'codex', 'ps0', {**pdraft, 'handoff_check': bad_hc}, receiver='workbuddy')
        rejected('P-neg2 handoff_check 缺接手判据拒', rc, b, 'criteria_for_receiver')
        good_hc = {'verified': [{'item': '联调记录已自审', 'evidence': 'input.txt'}],
                   'criteria_for_receiver': ['接手端读取联调记录并复跑联调脚本退出码为 0'],
                   'thinking': make_thinking('handoff', pdraft['goal'] + ' 阶段移交 接手端复验接口')}
        rc, b = rcall(archive, task_p, 'publish', po, 'codex', 'ps0', {**pdraft, 'handoff_check': good_hc}, receiver='workbuddy')
        check('P-ok 带 handoff_check 普通交棒成功且附提示词',
              rc == 0 and b.get('state') == 'OFFERED' and (b.get('handoff_delivery') or {}).get('prompt') == b.get('prompt'), b)
        cp2 = json.loads((Path(b['archive_snapshot']) / 'checkpoint.json').read_text('utf-8'))
        check('P-ok handoff_check 证据进快照', 'input.txt' in cp2.get('files', {}))

        # gate_kit / probe_runner / thinking_router self-tests pass via CLI
        for s in ('gate_kit.py', 'probe_runner.py', 'thinking_router.py'):
            p = cli(s, '--self-test')
            check('self-test-' + s, p.returncode == 0 and p.stdout.strip().splitlines()[-1].startswith('[PASS]'), p.stderr)

    total = len(CHECKS)
    passed = sum(1 for x in CHECKS if x)
    print(f'[PASS] r34 quality/handoff/escape gates {passed}/{total}' if passed == total else f'[FAIL] {passed}/{total}')
    return 0 if passed == total else 1


def rw_quality_history(base_dir):
    from protocol_lib import state
    cur = state.read_json(Path(base_dir) / 'CURRENT.json')
    cp = state.read_json(Path(base_dir) / cur['snapshot'] / 'checkpoint.json')
    return cp.get('quality') or {}


if __name__ == '__main__':
    raise SystemExit(self_test())
