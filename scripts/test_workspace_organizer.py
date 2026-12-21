#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""r24 · Rule-52 / IN-4 工作区整理与空间回收自测（含 5 任务 20 GB 模拟 + 真实小文件实证）。

覆盖 R23-07A 至 E 与 addendum 机器验收：
- inventory 只读、junction/symlink 剪枝、SHA-256 分组、嵌套 Git tracked / 引用 / 用户保留 / 敏感 / 硬链接保护
- L0 不移动；L1 可逆归档+备份恢复；L2 隔离不删；L3 逐项授权删除（unknown/最后副本永不删）
- 计划/批准绑定（只改模式、改清单/批准路径、无授权、未批准 duplicate 均被拒）
- 生成计划后新增保护（git add）被重检；路径越界与 junction 目的拒绝
- 事务中断恢复（移动后写映射前）、批次续跑、幂等；损坏归档 verify FAIL + 仅从同摘要备份恢复
- 逻辑/分配字节、硬链接合并、边界；任务索引、按 Agent/项目/状态分组、>50 条完整索引
- 真实小文件隔离清理与恢复；5 任务 20 GB 虚拟模拟；CLI JSON 与退出码一致

用法: python scripts/test_workspace_organizer.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import workspace_organizer as wo  # noqa: E402


def _expect(cond, msg):
    if not cond:
        raise AssertionError(msg)


def _tree(base: Path, files: dict):
    for rel, content in files.items():
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, 'utf-8')


def _git(root: Path, *args):
    return subprocess.run(['git', '-c', 'core.longpaths=true', '-c', 'core.autocrlf=false', '-C', str(root), *args],
                          capture_output=True, text=True, encoding='utf-8')


def run_checks():
    checks = []
    with tempfile.TemporaryDirectory(prefix='erp-wo24-') as td:
        T = Path(td).resolve()

        # ---------- A. inventory read-only + junction pruning + protection ----------
        ws = T / 'wsA'
        _tree(ws, {
            '01_active/work.txt': 'active',
            '02_deliverables/final.zip': b'PK\x03\x04final',
            '03_evidence/evidence.md': 'evidence',
            'README.md': 'see [provider](tmp/provider.db) and [ev](01_active/work.txt)\n',
            'tmp/provider.db': 'db bytes',
            'tmp/regenerable.log': 'log ' * 20,
            '.keep.tmp': 'user keep',
            '.env': 'SECRET=1',
            'child-repo/tracked.tmp': 'tracked bytes',
        })
        _git(ws / 'child-repo', 'init', '-q')
        _git(ws / 'child-repo', 'add', 'tracked.tmp')
        before_listing = sorted(str(p.relative_to(ws)) for p in ws.rglob('*'))
        inv = wo.inventory(ws, {'keep': ['.keep.tmp']})
        after_listing = sorted(str(p.relative_to(ws)) for p in ws.rglob('*'))
        if os.name == 'nt':
            # nested .git folder appears in listing equally before/after; compare non-.git and content hashes
            before_files = {p: (ws / p).read_bytes() for p in before_listing if (ws / p).is_file() and '.git' not in p}
            after_files = {p: (ws / p).read_bytes() for p in after_listing if (ws / p).is_file() and '.git' not in p}
            _expect(before_files == after_files, 'inventory 必须只读（不得改动或新增目标文件）')
        rows = {r['path']: r for r in inv['rows']}
        _expect(rows['child-repo/tracked.tmp']['action'] == 'keep' and 'Git tracked' in rows['child-repo/tracked.tmp']['reason'],
                '嵌套 Git tracked 文件必须受保护')
        _expect(rows['tmp/provider.db']['action'] == 'keep' and rows['tmp/provider.db']['referenced'],
                '被 README 相对链接引用的文件必须受保护')
        _expect(rows['.keep.tmp']['action'] == 'keep' and '用户保留项' in rows['.keep.tmp']['reason'],
                '用户保留项必须受保护')
        _expect(rows['.env']['action'] == 'keep' and rows['.env']['sensitive'], '敏感文件必须只隔离候选不自动删除')
        _expect(rows['README.md']['action'] == 'keep', '受控文档保留')
        _expect(rows['02_deliverables/final.zip']['classification'] == 'deliverable', '交付物分类正确')
        _expect(rows['03_evidence/evidence.md']['classification'] == 'evidence', '证据分类正确')
        _expect('alloc' in rows['01_active/work.txt'] and 'file_id' in rows['01_active/work.txt'], '记录逻辑/分配字节与文件ID')
        checks += ['inventory 只读不改动目标', '嵌套 Git tracked 保护', 'Markdown/清单引用保护与用户保留', '敏感/交付物/证据分类保护', '逻辑与分配字节及文件ID记录']

        # junction pruning on Windows
        if os.name == 'nt':
            outside = T / 'outsideA'
            outside.mkdir()
            (outside / 'secret.log').write_text('outside only', 'utf-8')
            jws = T / 'wsJ'
            jws.mkdir()
            (jws / 'x.tmp').write_text('x', 'utf-8')
            junc = jws / 'redirect'
            subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command',
                            f"New-Item -ItemType Junction -Path '{junc}' -Target '{outside}' | Out-Null"],
                           check=True, capture_output=True)
            invj = wo.inventory(jws)
            paths = {r['path'] for r in invj['rows']}
            _expect('redirect' in paths and 'redirect/secret.log' not in paths, 'junction 目录必须剪枝且不读取界外内容')
            jrow = next(r for r in invj['rows'] if r['path'] == 'redirect')
            _expect(jrow['action'] == 'keep' and jrow['sha256'] is None, 'junction 行必须保留且不哈希')
            # junction 目的拒绝
            dest_junc = jws / '99_cache'
            subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command',
                            f"New-Item -ItemType Junction -Path '{dest_junc}' -Target '{outside}' | Out-Null"],
                           check=True, capture_output=True)
            planj = wo.make_plan(wo.inventory(jws), {'mode': 'L1'})
            opj = wo.apply_plan(planj, mode='L1', operation_dir=T / 'opsJ', operation_id='j1')
            _expect((jws / 'x.tmp').is_file() and not (outside / 'x.tmp').exists(), '目的路径含 junction 必须拒绝移动')
            checks += ['junction/reparse 盘点剪枝不读界外', '目的路径含 junction 拒绝移动']

        # ---------- B. L0 / 未授权 / 批准绑定 ----------
        wsb = T / 'wsB'
        wsb.mkdir()
        (wsb / '唯一业务源.bin').write_bytes(b'only unique business source')
        invb = wo.inventory(wsb)
        plan_l0 = wo.make_plan(invb, {'mode': 'L0'})
        _expect(next(i for i in plan_l0['items'] if i['path'] == '唯一业务源.bin')['action'] == 'keep',
                'unknown 唯一源永远 keep')
        try:
            wo.apply_plan(plan_l0, mode='L3', operation_dir=T / 'opsB', operation_id='noauth')
            raise AssertionError('L3 无授权必须拒绝')
        except ValueError as exc:
            _expect('授权' in str(exc), 'L3 授权门提示')
        op_b = wo.apply_plan(plan_l0, mode='L3', operation_dir=T / 'opsB', operation_id='auth', authorize=True)
        _expect(not op_b['deleted'] and (wsb / '唯一业务源.bin').is_file(), 'L0 计划即使 L3 授权也不得删除 unknown')
        # 只改模式/清单 → plan_id 不一致被拒
        tampered = json.loads(json.dumps(plan_l0))
        tampered['mode'] = 'L3'
        try:
            wo.apply_plan(tampered, mode='L3', operation_dir=T / 'opsB', operation_id='t1', authorize=True)
            raise AssertionError('改动计划模式必须被 plan_id 校验拒绝')
        except ValueError as exc:
            _expect('plan_id' in str(exc), 'plan_id 完整性拒绝')
        checks += ['L3 无 --authorize 拒绝', 'unknown 唯一源永不删除', '只改计划模式/清单被 plan_id 拒绝']

        # ---------- C. duplicate: no auto delete all; approved delete keeps survivor ----------
        wsc = T / 'wsC'
        _tree(wsc, {'a.tmp': b'identical cache-named content', 'b.tmp': b'identical cache-named content'})
        invc = wo.inventory(wsc)
        _expect(len(invc['duplicate_groups']) == 1 and invc['duplicate_groups'][0]['kept'] in ('a.tmp', 'b.tmp'),
                'SHA-256 重复分组必须记录保留副本')
        planc = wo.make_plan(invc, {'mode': 'L3'})
        opc = wo.apply_plan(planc, mode='L3', operation_dir=T / 'opsC', operation_id='c1', authorize=True)
        _expect((wsc / 'a.tmp').is_file() and (wsc / 'b.tmp').is_file(), '未经逐项批准的重复副本不得删除（至少保留一份）')
        # 明确批准冗余副本 → 删除冗余，canonical 保留
        keep_path = invc['duplicate_groups'][0]['kept']
        redundant = 'b.tmp' if keep_path == 'a.tmp' else 'a.tmp'
        planc2 = wo.make_plan(invc, {'mode': 'L3', 'approve_items': [redundant], 'approval_event': 'user-msg-dup'})
        _expect([i['path'] for i in planc2['items'] if i['action'] == 'delete'] == [redundant],
                '仅逐项批准的冗余副本可标记 delete')
        try:
            wo.apply_plan(planc2, mode='L3', operation_dir=T / 'opsC', operation_id='c2', authorize=True,
                          approval={'event_id': 'wrong', 'plan_id': planc2['plan_id'], 'paths': [redundant]})
            raise AssertionError('批准事件不一致必须拒绝')
        except ValueError as exc:
            _expect('批准' in str(exc), '批准事件绑定校验')
        opc2 = wo.apply_plan(planc2, mode='L3', operation_dir=T / 'opsC', operation_id='c2', authorize=True)
        _expect((wsc / keep_path).is_file() and not (wsc / redundant).exists(), '批准后仅删冗余副本并保留可取回副本')
        _expect(wo.verify(T / 'opsC' / 'c2')['state'] == 'PASS', '删除后 verify PASS')
        checks += ['SHA-256 重复分组与 canonical 保留副本', '批准事件/路径不一致被拒', '逐项授权仅删冗余副本且保留可取回副本']

        # ---------- D. after-plan late protection rechecked ----------
        wsd = T / 'wsD'
        wsd.mkdir()
        a = wsd / 'newly-tracked.tmp'
        a.write_bytes(b'newly protected after plan')
        pland = wo.make_plan(wo.inventory(wsd), {'mode': 'L3'})
        _git(wsd, 'init', '-q')
        _git(wsd, 'add', 'newly-tracked.tmp')
        opd = wo.apply_plan(pland, mode='L3', operation_dir=T / 'opsD', operation_id='d1', authorize=True)
        _expect(a.is_file() and not opd['deleted'], '生成计划后才被 Git 跟踪的文件必须重检并保留')
        checks += ['生成计划后新增 Git 跟踪保护被重检']

        # ---------- E. L1 archive + restore bytes + idempotent + batch resume ----------
        wse = T / 'wsE'
        _tree(wse, {'x.tmp': b'x cache', 'y.tmp': b'y cache', '01_active/keep.txt': 'keep'})
        plane = wo.make_plan(wo.inventory(wse), {'mode': 'L1'})
        op1 = wo.apply_plan(plane, mode='L1', operation_dir=T / 'opsE', operation_id='e1', batch_limit=1)
        _expect(op1['state'] == 'PARTIAL' and op1['moved'] == 1, '批次上限后必须保持 PARTIAL')
        op2 = wo.apply_plan(plane, mode='L1', operation_dir=T / 'opsE', operation_id='e1', batch_limit=1)
        _expect(op2['state'] == 'DONE' and op2['moved'] == 1, '同 ID 重试续跑剩余项')
        _expect(not (wse / 'x.tmp').exists() and not (wse / 'y.tmp').exists(), '两项均已可逆归档')
        v1 = wo.verify(T / 'opsE' / 'e1')
        _expect(v1['state'] == 'PASS', '归档后 verify PASS: ' + str(v1))
        op_again = wo.apply_plan(plane, mode='L1', operation_dir=T / 'opsE', operation_id='e1')
        _expect(op_again['moved'] == 0, '幂等：已完成操作重试不重复搬移')
        r1 = wo.restore(T / 'opsE' / 'e1' if False else Path(str(T / 'opsE')) / 'e1')
        _expect(r1['restored'] == 2 and (wse / 'x.tmp').read_bytes() == b'x cache', 'restore 恢复原字节')
        _expect(wo.verify(T / 'opsE' / 'e1')['state'] == 'PASS', '恢复后 verify PASS')
        # L2 quarantine
        wse2 = T / 'wsE2'
        _tree(wse2, {'dup_extra.tmp': b'same', 'orig.tmp': b'same'})
        e2inv = wo.inventory(wse2)
        plane2 = wo.make_plan(e2inv, {'mode': 'L2'})
        op_l2 = wo.apply_plan(plane2, mode='L2', operation_dir=T / 'opsE2', operation_id='l2')
        _expect(any('98_quarantine/' in m['to'] for m in op_l2['mappings']), 'L2 必须移入 98_quarantine 而不是删除')
        checks += ['批次上限后 PARTIAL 且同 ID 续跑', '完成后幂等不重复搬移', 'L1 可逆归档并恢复原字节', 'L2 隔离到 98_quarantine 不删除']

        # ---------- F. crash injection mid-transaction ----------
        wsf = T / 'wsF'
        wsf.mkdir()
        (wsf / 'x.tmp').write_text('crash candidate', 'utf-8')
        planf = wo.make_plan(wo.inventory(wsf), {'mode': 'L1'})
        orig_atomic = wo._atomic_json

        def fail_once(path, data):
            if data.get('mappings'):
                raise OSError('simulated interruption after move, before mapping durable')
            return orig_atomic(path, data)

        raised = False
        try:
            with patch.object(wo, '_atomic_json', fail_once):
                wo.apply_plan(planf, mode='L1', operation_dir=T / 'opsF', operation_id='f1')
        except OSError:
            raised = True
        _expect(raised, '中断必须暴露 OSError')
        pre = json.loads((T / 'opsF' / 'f1' / 'operation.json').read_text('utf-8'))
        _expect(pre['state'] in ('RUNNING', 'PENDING') and pre['mappings'] == [] and pre.get('pending'),
                '移动后写映射前中断：意图已持久化、映射尚未记账')
        retried = wo.apply_plan(planf, mode='L1', operation_dir=T / 'opsF', operation_id='f1')
        _expect(retried['state'] == 'DONE' and len(retried['mappings']) == 1, '重试对账并续完')
        rr = wo.restore(T / 'opsF' / 'f1')
        _expect(rr['restored'] == 1 and wo.verify(T / 'opsF' / 'f1')['state'] == 'PASS', '中断事务可恢复并校验')
        checks += ['中断后意图持久化、映射尚未记账', '重试对账续跑并恢复成功']

        # ---------- G. archive corruption: verify FAIL, restore only via verified backup ----------
        wsg = T / 'wsG'
        (wsg / 'temp').mkdir(parents=True)
        gfile = wsg / 'temp' / 'x.log'
        gfile.write_bytes(b'trusted original bytes')
        plang = wo.make_plan(wo.inventory(wsg), {'mode': 'L1'})
        opg = wo.apply_plan(plang, mode='L1', operation_dir=T / 'opsG', operation_id='g1')
        to_path = wsg / opg['mappings'][0]['to']
        to_path.write_bytes(b'changed after archive')
        _expect(wo.verify(T / 'opsG' / 'g1')['state'] == 'FAIL', '归档副本被改后 verify 必须 FAIL')
        rg = wo.restore(T / 'opsG' / 'g1')
        _expect(rg['restored'] == 1 and gfile.read_bytes() == b'trusted original bytes',
                'restore 只能从同摘要备份恢复原始字节，不搬回损坏副本')
        _expect(wo.verify(T / 'opsG' / 'g1')['state'] == 'PASS', '备份恢复后 verify PASS')
        # without backup: tamper archive + delete backup → restore refuses
        wsg2 = T / 'wsG2'
        (wsg2 / 'temp').mkdir(parents=True)
        g2 = wsg2 / 'temp' / 'y.log'
        g2.write_bytes(b'original two')
        plang2 = wo.make_plan(wo.inventory(wsg2), {'mode': 'L1'})
        opg2 = wo.apply_plan(plang2, mode='L1', operation_dir=T / 'opsG2', operation_id='g2')
        (wsg2 / opg2['mappings'][0]['to']).write_bytes(b'corrupted')
        (T / 'opsG2' / 'g2' / 'backup' / 'temp' / 'y.log').unlink()
        rg2 = wo.restore(T / 'opsG2' / 'g2')
        _expect(rg2['restored'] == 0 and rg2['errors'] and not g2.exists(), '无有效备份时拒绝恢复并保留现场')
        checks += ['归档副本被改 verify FAIL', '仅从同摘要已验证备份恢复原字节', '无有效备份时拒绝恢复保留现场']

        # ---------- H. hardlink / actual-space accounting + reappearance ----------
        wsh = T / 'wsH'
        (wsh / '01_active').mkdir(parents=True)
        orig_h = wsh / '01_active' / 'data.blob'
        orig_h.write_bytes(b'a' * 65536)
        os.link(orig_h, wsh / 'second.blob')
        (wsh / 'work.tmp').write_bytes(b'c' * 2048)
        invh = wo.inventory(wsh)
        rowh = {r['path']: r for r in invh['rows']}
        _expect(rowh['second.blob']['action'] == 'keep' and any('硬链接' in x for x in rowh['second.blob']['protection_reasons']),
                '与受保护对象共享硬链接的副本必须保留')
        planh = wo.make_plan(invh, {'mode': 'L3'})
        _expect(planh['expected_release_bytes'] < 65536, '硬链接受保护 65536 字节不得计入预计释放')
        oph = wo.apply_plan(planh, mode='L3', operation_dir=T / 'opsH', operation_id='h1', authorize=True)
        _expect(oph['released_bytes'] > 0 and oph['released_bytes'] < 65536, '实际释放只计唯一分配副本')
        _expect(orig_h.is_file() and orig_h.stat().st_size == 65536, '硬链接原件保留')
        (wsh / 'work.tmp').write_bytes(b'again')  # reappeared deleted path
        vh = wo.verify(T / 'opsH' / 'h1')
        _expect(vh['state'] == 'FAIL' and any('重新出现' in p for p in vh['problems']), '已删路径重现必须 verify FAIL')
        # deleting one of two hardlinked cache names releases 0 allocation (merged by file id)
        wsh2 = T / 'wsH2'
        wsh2.mkdir()
        h1 = wsh2 / 'c1.tmp'; h1.write_bytes(b'h' * 4096)
        os.link(h1, wsh2 / 'c2.tmp')
        invh2 = wo.inventory(wsh2)
        canonical = invh2['duplicate_groups'][0]['kept']
        redundant_h = 'c2.tmp' if canonical == 'c1.tmp' else 'c1.tmp'
        planh2 = wo.make_plan(invh2, {'mode': 'L3', 'approve_items': [redundant_h], 'approval_event': 'evt-hl'})
        oph2 = wo.apply_plan(planh2, mode='L3', operation_dir=T / 'opsH2', operation_id='hl', authorize=True)
        _expect(oph2['released_bytes'] == 0 and oph2['released_logical_bytes'] > 0,
                '删除仍被链接的名字释放分配字节应为 0（只计逻辑字节）')
        checks += ['受保护对象的硬链接副本保留', '硬链接按文件ID合并释放分配字节', '已删除路径重现 verify FAIL', '删除仍被链接的名字释放分配 0 仅计逻辑']

        # ---------- I. bounds / task index / >50 complete index / 5-task 20GB ----------
        wsi = T / 'wsI'
        wsi.mkdir()
        for i in range(60):
            (wsi / f'item-{i:02d}-long-name.dat').write_text(f'unique {i}', 'utf-8')
        invi = wo.inventory(wsi)
        repi = wo.space_report(invi, T / 'repI')
        _expect((T / 'repI' / 'INDEX.md').is_file() and (T / 'repI' / 'SPACE_REPORT.md').is_file(), 'INDEX/SPACE_REPORT 已生成')
        detail = T / 'repI' / 'index-detail' / 'unknown.md'
        _expect(detail.is_file() and 'item-59-long-name.dat' in detail.read_text('utf-8'),
                '超过 50 条必须能从索引进入完整清单（不截断）')
        _expect('safe_release_bounds' in invi or 'candidate_bounds' in repi, '空间报告含可释放上下界')
        demo = wo.demo_20gb(T / 'demo20')
        _expect(5 * 4 * 1024 ** 3 <= demo['total_bytes'] < 5 * 4 * 1024 ** 3 + 1024 * 1024,
                '5 任务模拟总逻辑字节应为 20 GiB（含元数据小文件）')
        _expect(demo['tasks'] == 5 and demo['report']['tasks_indexed'] == 5, '任务索引 5 任务齐备')
        _expect(set(demo['task_states'].values()) == {'running', 'pending_review', 'archived', 'voided', 'cached'},
                '五任务状态（运行/待审/归档/作废/缓存）齐全')
        _expect(set(demo['report']['groups_status']) == {'running', 'pending_review', 'archived', 'voided', 'cached'},
                '按状态分组统计完整')
        checks += ['INDEX/SPACE_REPORT 生成与 >50 条完整清单入口', '任务索引与安全释放上下界', '五任务状态与分组统计齐全', '5 任务 20 GiB 虚拟模拟汇总']

        # ---------- J. real small-file walkthrough ----------
        walk = wo.real_small_walkthrough(T / 'walk')
        _expect(walk['apply_state'] == 'DONE' and walk['verify_after_apply'] == 'PASS'
                and walk['restored'] == 1 and walk['verify_after_restore'] == 'PASS'
                and walk['restored_bytes_equal'] and walk['unknown_kept'], '真实小文件清理与恢复闭环: ' + str(walk))
        checks += ['真实小文件 L1 清理/核验/恢复/再核验字节一致']

        # ---------- K. CLI JSON + exit codes ----------
        wsl = T / 'wsL'
        wsl.mkdir()
        for i in range(3):
            (wsl / f'file-{i}.tmp').write_text(f'cli {i}', 'utf-8')
        prog = str(SCRIPTS / 'workspace_organizer.py')
        env = dict(os.environ); env['CODEBUDDY_SAFE_DELETE_ENABLED'] = '0'
        plans = T / 'cli-plans'; ops = T / 'cli-ops'
        p = subprocess.run([sys.executable, '-B', '-X', 'utf8', prog, 'plan', str(wsl), '--out', str(plans)],
                           capture_output=True, text=True, encoding='utf-8', env=env)
        _expect(p.returncode == 0 and json.loads(p.stdout)['total_items'] == 3, 'CLI plan JSON 可解析')
        p = subprocess.run([sys.executable, '-B', '-X', 'utf8', prog, 'apply', str(plans / 'plan.json'), '--mode', 'L1',
                            '--operation-dir', str(ops), '--operation-id', 'cli1'], capture_output=True, text=True,
                           encoding='utf-8', env=env)
        _expect(p.returncode == 0 and json.loads(p.stdout)['state'] == 'DONE', 'CLI apply JSON 与退出码 0')
        moved = next((wsl / '99_cache').glob('*.tmp'))
        moved.write_bytes(b'changed archived data')
        p = subprocess.run([sys.executable, '-B', '-X', 'utf8', prog, 'verify', 'cli1', '--operation-dir', str(ops)],
                           capture_output=True, text=True, encoding='utf-8', env=env)
        parsed = json.loads(p.stdout)
        _expect(p.returncode == 1 and parsed['state'] == 'FAIL', 'verify 失败时 JSON 可解析且退出码 1')
        checks += ['CLI plan/apply/verify 输出可解析 JSON', 'CLI 失败时退出码 1 与状态一致']

    return checks


def self_test() -> int:
    try:
        checks = run_checks()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f'[FAIL] workspace organizer 自测失败：{type(exc).__name__}: {exc}')
        return 1
    print(f'[PASS] workspace organizer 自测通过：{len(checks)} 组（' + '；'.join(checks) + '）')
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test', action='store_true')
    parser.parse_args()
    raise SystemExit(self_test())
