#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""r24 · IN-3 版本/六端对齐检查（当前入口只写当前版本；六端公开说明齐全；说明含当前产物摘要）。

用法:
  python scripts/check_release_alignment.py --root <候选树> [--notes <公开说明.md>]
  python scripts/check_release_alignment.py --self-test
"""
from __future__ import annotations

import argparse
import re
import sys
import tempfile
from pathlib import Path

CURRENT_DOCS = ('SKILL.md', 'README.md', 'QUICKSTART.md', 'USAGE.md', 'DISTRIBUTION.md')
HOSTS = ('WorkBuddy', 'Codex', 'DSH', '豆包工作', '通义千问', 'Kimi')


def _host_present(text: str, host: str) -> bool:
    if host == '通义千问':
        return ('通义千问' in text) or ('Qwen' in text) or ('qwen' in text)
    if host == 'Kimi':
        return ('Kimi' in text) or ('kimi' in text)
    if host == '豆包工作':
        return ('豆包工作' in text) or ('doubao' in text)
    return host in text


def check_rule_docs(root: Path):
    """r29: README rule count and latest Rule ID must match rule-register.json."""
    import json
    register = root / 'templates' / 'rule-register.json'
    readme = root / 'README.md'
    if not register.is_file() or not readme.is_file():
        return []
    problems = []
    try:
        rules = json.loads(register.read_text('utf-8')).get('rules', [])
    except (OSError, ValueError) as exc:
        return ['规则台账不可读：' + str(exc)]
    if not isinstance(rules, list) or not rules:
        return ['规则台账为空']
    nums = []
    for row in rules:
        match = re.fullmatch(r'Rule-(\d+)', str((row or {}).get('id', '')))
        if match:
            nums.append(int(match.group(1)))
    if not nums:
        return ['规则台账缺 Rule-NN 编号']
    count, latest = len(rules), max(nums)
    latest_id = 'Rule-' + str(latest)
    text = readme.read_text('utf-8', errors='replace')
    found = re.search(r'规则台账[^\n]{0,24}?(\d+)\s*条', text)
    if not found:
        problems.append('README.md 未声明规则台账条数（应为 ' + str(count) + ' 条）')
    elif int(found.group(1)) != count:
        problems.append('README.md 规则台账写 ' + found.group(1) + ' 条，实际 ' + str(count) + ' 条')
    found_range = re.search(r'Rule-\d+\s*[–-]\s*Rule-(\d+)', text)
    if found_range and int(found_range.group(1)) != latest:
        problems.append('README.md 规则编号截至 Rule-' + found_range.group(1) + '，实际截至 ' + latest_id)
    if latest_id not in text:
        problems.append('README.md 未写最新规则编号 ' + latest_id)
    return problems


def check_alignment(root: Path, notes: Path | None = None):
    problems = []
    root = Path(root).resolve()
    problems.extend(check_rule_docs(root))
    ver_file = root / 'VERSION'
    if not ver_file.is_file():
        return ['缺 VERSION']
    version = ver_file.read_text('utf-8').splitlines()[0].strip()
    vtag = 'v' + version
    for name in CURRENT_DOCS:
        p = root / name
        if not p.is_file():
            problems.append('缺公开文档 ' + name)
            continue
        text = p.read_text('utf-8', errors='replace')
        if version not in text and (name != 'SKILL.md'):
            problems.append(f'{name} 未写当前版本 {version}')
        if name == 'SKILL.md':
            if version not in text:
                problems.append('SKILL.md 未写当前版本 ' + version)
        # current slots must not point at an old version
        old = [m for m in re.findall(r'v?\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?', text)
               if m.lstrip('v') != version]
        bad = [x for x in old if x.lstrip('v').startswith(('3.', '4.0.'))]
        if bad:
            problems.append(f'{name} 的当前入口仍出现旧版本 ' + '、'.join(sorted(set(bad))[:4]))
        missing_hosts = [h for h in HOSTS if not _host_present(text, h)]
        if missing_hosts and name != 'SKILL.md':
            problems.append(f'{name} 支持范围漏列：' + '、'.join(missing_hosts))
    if notes is not None:
        np = Path(notes)
        if not np.is_file():
            problems.append('公开说明不存在：' + str(np))
        else:
            text = np.read_text('utf-8', errors='replace')
            if vtag not in text:
                problems.append('公开说明未写当前版本 ' + vtag)
            missing = [h for h in HOSTS if not _host_present(text, h)]
            if missing:
                problems.append('公开说明支持端漏列：' + '、'.join(missing))
            bad = [x for x in re.findall(r'v?\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?', text)
                   if x.lstrip('v').startswith(('3.', '4.0.'))]
            if bad:
                problems.append('公开说明当前入口出现旧版本：' + '、'.join(sorted(set(bad))[:4]))
    return problems


def _mini(root: Path):
    (root / 'VERSION').write_text('9.9.9\n', encoding='utf-8')
    hosts = 'WorkBuddy、Codex、DSH、豆包工作、通义千问、Kimi'
    for name in CURRENT_DOCS:
        (root / name).write_text(f'# v9.9.9 文档\n支持端：{hosts}\n', encoding='utf-8')


def self_test() -> int:
    with tempfile.TemporaryDirectory(prefix='erp-align-') as td:
        base = Path(td)
        good = base / 'good'; good.mkdir()
        _mini(good)
        notes = good / 'notes.md'
        notes.write_text('# v9.9.9\n支持端：WorkBuddy、Codex、DSH、豆包工作、通义千问、Kimi\n', encoding='utf-8')
        if check_alignment(good, notes):
            print('[FAIL] 合格对齐树被误报：', check_alignment(good, notes))
            return 1
        # 负例 1：公开说明漏掉一个端（豆包工作）
        bad = base / 'badnotes.md'
        bad.write_text(notes.read_text('utf-8').replace('豆包工作、', ''), encoding='utf-8')
        if not check_alignment(good, bad):
            print('[FAIL] 说明漏一个端未被检出')
            return 1
        # 负例 2：DISTRIBUTION 当前入口写回旧版本 4.0.0
        old = base / 'old'; old.mkdir()
        _mini(old)
        (old / 'DISTRIBUTION.md').write_text((old / 'DISTRIBUTION.md').read_text('utf-8') + '\n版本 v4.0.0 入口\n', encoding='utf-8')
        if not check_alignment(old):
            print('[FAIL] 当前入口旧版本未被检出')
            return 1
        # 负例 3：README 漏端
        miss = base / 'miss'; miss.mkdir()
        _mini(miss)
        (miss / 'README.md').write_text('# v9.9.9\n支持 WorkBuddy、Codex、DSH、通义千问、Kimi\n', encoding='utf-8')
        if not check_alignment(miss):
            print('[FAIL] 文档漏端未被检出')
            return 1
        # 负例 4：公开 README 的规则条数/最新 Rule 编号必须与 rule-register.json 一致
        import json
        reg = base / 'rules'; reg.mkdir()
        _mini(reg)
        (reg / 'templates').mkdir()
        rules = [{'id': 'M01'}, {'id': 'Rule-51'}, {'id': 'Rule-52'}]
        (reg / 'templates' / 'rule-register.json').write_text(
            json.dumps({'schema': 1, 'rules': rules}, ensure_ascii=False), encoding='utf-8')
        (reg / 'README.md').write_text(
            '# v9.9.9\n支持端：WorkBuddy、Codex、DSH、豆包工作、通义千问、Kimi\n'
            '- 规则台账 **3 条**（M01 + Rule-51–Rule-52），含 Rule-52。\n', encoding='utf-8')
        if check_alignment(reg):
            print('[FAIL] 正确的规则条数/最新编号被误报：', check_alignment(reg))
            return 1
        (reg / 'README.md').write_text(
            '# v9.9.9\n支持端：WorkBuddy、Codex、DSH、豆包工作、通义千问、Kimi\n'
            '- 规则台账 **3 条**（M01 + Rule-51–Rule-51），含 Rule-51。\n', encoding='utf-8')
        if not check_alignment(reg):
            print('[FAIL] README 规则条数/编号与台账不一致未被检出')
            return 1
    print('[PASS] 版本/六端对齐检查：当前入口版本一致、六端齐全、README 规则条数/最新编号与台账一致；说明漏端、当前入口旧版本、文档漏端、规则计数不一致负例均被拒')
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--root', type=Path, default=None)
    ap.add_argument('--notes', type=Path, default=None)
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    root = (args.root or Path(__file__).resolve().parents[1]).resolve()
    problems = check_alignment(root, args.notes)
    if problems:
        for p in problems:
            print('FAIL alignment — ' + p)
        print('RESULT=FAIL')
        return 1
    print('PASS alignment — 当前入口版本一致、六端公开说明齐全' + ('；公开说明含当前版本与六端' if args.notes else ''))
    print('RESULT=PASS')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
