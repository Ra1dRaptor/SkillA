#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""r24 · IN-1: 通用 Agent Skills 与 WorkBuddy Skill Market 头部同源生成/校验。

设计:
  - 通用发行 `SKILL.md` 只使用 Agent Skills 官方参考验证器允许的顶层字段
    (name, description, license, compatibility, metadata, allowed-tools)；
    显示名/双语描述/版本/作者放进允许的 `metadata` 嵌套块。
  - WorkBuddy Skill Market 需要的 8 个平铺字段
    (name, display_name, display_name_en, description, description_zh, description_en, version, author)
    由同一正文与同一 metadata 生成到 templates/skill-market/SKILL.md；
    正文摘要、版本、元数据值必须与通用件一致。

用法:
  python scripts/skill_market.py --root . --verify
  python scripts/skill_market.py --root . --generate
  python scripts/skill_market.py --self-test
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
import tempfile
from pathlib import Path

GENERIC_ALLOWED = ('name', 'description', 'license', 'compatibility', 'metadata', 'allowed-tools')
MARKET_REQUIRED = ('name', 'display_name', 'display_name_en', 'description',
                   'description_zh', 'description_en', 'version', 'author')
MARKET_PATH = 'templates/skill-market/SKILL.md'
META_KEYS = ('display_name', 'display_name_en', 'description_zh', 'description_en', 'version', 'author')


def _strip(value: str) -> str:
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
        v = v[1:-1]
    return v.strip()


def split_doc(text: str):
    """Return (frontmatter: dict with top-level + metadata dict, body: str)."""
    if not text.startswith('---\n'):
        raise ValueError('缺少 frontmatter 起始 --- 行')
    end = text.find('\n---\n', 4)
    if end < 0:
        if text.endswith('\n---'):
            end = len(text) - 4
            body = ''
        else:
            raise ValueError('frontmatter 未闭合')
    else:
        body = text[end + 5:]
    raw = text[4:end]
    top, meta = {}, {}
    in_meta = False
    for line in raw.split('\n'):
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        indented = line[:1] in (' ', '\t')
        if not indented and line.rstrip() == 'metadata:':
            in_meta = True
            continue
        if ':' not in line:
            raise ValueError('frontmatter 行无效：' + line[:60])
        key, value = line.split(':', 1)
        key = key.strip()
        if indented and in_meta:
            meta[key] = _strip(value)
        else:
            in_meta = False
            top[key] = _strip(value)
    if meta:
        top['metadata'] = meta
    return top, body


def body_sha(body: str) -> str:
    return hashlib.sha256(body.encode('utf-8')).hexdigest()


def verify_generic(text: str):
    """Validate the generic SKILL.md header against the Agent Skills allowlist."""
    problems = []
    top, body = split_doc(text)
    extra = sorted(k for k in top if k not in GENERIC_ALLOWED)
    if extra:
        problems.append('通用 SKILL.md 顶层含参考验证器不允许的字段：' + '、'.join(extra))
    if not top.get('name'):
        problems.append('通用 SKILL.md 缺 name')
    if not top.get('description'):
        problems.append('通用 SKILL.md 缺 description')
    meta = top.get('metadata') if isinstance(top.get('metadata'), dict) else {}
    for key in ('display_name', 'display_name_en', 'description_zh', 'description_en', 'version', 'author'):
        if not meta.get(key):
            problems.append('通用 SKILL.md metadata 缺 ' + key)
    return problems, top, body


def expected_market_text(text: str) -> str:
    top, body = split_doc(text)
    meta = top.get('metadata') if isinstance(top.get('metadata'), dict) else {}
    rows = [
        ('name', top.get('name', '')),
        ('display_name', meta.get('display_name', '')),
        ('display_name_en', meta.get('display_name_en', '')),
        ('description', top.get('description', '')),
        ('description_zh', meta.get('description_zh', '')),
        ('description_en', meta.get('description_en', '')),
        ('version', meta.get('version', '')),
        ('author', meta.get('author', '')),
    ]
    lines = ['---'] + [f'{k}: "{v}"' if k == 'version' else f'{k}: {v}' for k, v in rows] + ['---']
    return '\n'.join(lines) + '\n' + body


def verify_market(root: Path, generic_text: str | None = None):
    problems = []
    sk = root / 'SKILL.md'
    market = root / MARKET_PATH
    if generic_text is None:
        if not sk.is_file():
            return ['缺 SKILL.md']
        generic_text = sk.read_text('utf-8')
    if not market.is_file():
        return ['缺 WorkBuddy 市场版 ' + MARKET_PATH]
    try:
        mtext = market.read_text('utf-8')
        top, body = split_doc(mtext)
        gtop, gbody = split_doc(generic_text)
    except ValueError as exc:
        return ['市场版/通用版 frontmatter 非法：' + str(exc)]
    missing = [k for k in MARKET_REQUIRED if not str(top.get(k, '')).strip()]
    if missing:
        problems.append('WorkBuddy 市场版缺必填字段：' + '、'.join(missing))
    extra = sorted(k for k in top if k not in MARKET_REQUIRED)
    if extra:
        problems.append('WorkBuddy 市场版含未约定字段：' + '、'.join(extra))
    gmeta = gtop.get('metadata') if isinstance(gtop.get('metadata'), dict) else {}
    if str(top.get('name', '')) != str(gtop.get('name', '')):
        problems.append('市场版 name 与通用版不同源')
    if str(top.get('description', '')) != str(gtop.get('description', '')):
        problems.append('市场版 description 与通用版不同源')
    for key in ('display_name', 'display_name_en', 'description_zh', 'description_en', 'version', 'author'):
        if str(top.get(key, '')) != str(gmeta.get(key, '')):
            problems.append(f'市场版 {key} 与通用版 metadata 不同源')
    ver_file = root / 'VERSION'
    if ver_file.is_file():
        expected_ver = ver_file.read_text('utf-8').splitlines()[0].strip()
        if str(top.get('version', '')).strip('"') != expected_ver:
            problems.append(f"市场版 version={top.get('version')} 与 VERSION={expected_ver} 不一致")
    if body_sha(body) != body_sha(gbody):
        problems.append('市场版正文摘要与通用版正文不一致（必须同源生成）')
    return problems


def verify(root: Path):
    root = Path(root).resolve()
    sk = root / 'SKILL.md'
    if not sk.is_file():
        return [('skill-frontmatter', False, '缺 SKILL.md')], [('market-metadata', False, '缺 SKILL.md')]
    text = sk.read_text('utf-8')
    gprobs, top, _ = verify_generic(text)
    mprobs = verify_market(root, text)
    g = ('skill-frontmatter', not gprobs,
         '通用 Agent Skills 头部允许字段：' + '、'.join(sorted(top.keys())) if not gprobs else '；'.join(gprobs))
    m = ('market-metadata', not mprobs,
         'WorkBuddy 市场版 8 字段 + 版本 + 正文同源：' + '、'.join(MARKET_REQUIRED) if not mprobs else '；'.join(mprobs))
    return [g], [m]


def generate(root: Path) -> Path:
    root = Path(root).resolve()
    text = (root / 'SKILL.md').read_text('utf-8')
    probs, _, _ = verify_generic(text)
    if probs:
        raise ValueError('通用 SKILL.md 头部不合规：' + '；'.join(probs))
    target = root / MARKET_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(expected_market_text(text), encoding='utf-8', newline='\n')
    return target


def _mini(root: Path):
    (root / 'templates').mkdir(parents=True, exist_ok=True)
    (root / 'VERSION').write_text('9.9.9\n', encoding='utf-8')
    (root / 'SKILL.md').write_text(
        '---\nname: test-skill\ndescription: 测试技能 v9.9.9，用于自测\nlicense: MIT\n'
        'compatibility: WorkBuddy / Codex\nmetadata:\n'
        '  display_name: 测试技能\n  display_name_en: Test Skill\n'
        '  description_zh: 测试技能中文描述\n  description_en: Test Skill English description\n'
        '  version: "9.9.9"\n  author: Test Author\n---\n\n# 测试技能 v9.9.9\n\n正文保持同源。\n',
        encoding='utf-8', newline='\n')


def self_test() -> int:
    with tempfile.TemporaryDirectory(prefix='erp-market-') as td:
        base = Path(td).resolve()
        good = base / 'good'
        _mini(good)
        generate(good)
        g, m = verify(good)
        if not (g[0][1] and m[0][1]):
            print('[FAIL] 合格同源市场包被误报：', g, m)
            return 1
        # 负例 1：通用 SKILL.md 顶层出现参考验证器不允许的扩展字段
        extra = base / 'extra'
        _mini(extra)
        generate(extra)
        text = (extra / 'SKILL.md').read_text('utf-8')
        (extra / 'SKILL.md').write_text(text.replace('license: MIT\n', 'license: MIT\nauthor: FlatAuthor\n'), encoding='utf-8')
        g2, _ = verify(extra)
        if g2[0][1]:
            print('[FAIL] 通用头部顶层扩展字段未被检出')
            return 1
        # 负例 2：市场版缺 author
        noauthor = base / 'noauthor'
        _mini(noauthor)
        generate(noauthor)
        market = noauthor / MARKET_PATH
        mt = market.read_text('utf-8')
        market.write_text(re.sub(r'^author:.*\n', '', mt, flags=re.M), encoding='utf-8')
        _, m2 = verify(noauthor)
        if m2[0][1]:
            print('[FAIL] 市场版缺 author 未被检出')
            return 1
        # 负例 3：市场版正文被改动（不同源）
        tampered = base / 'tampered'
        _mini(tampered)
        generate(tampered)
        mk = tampered / MARKET_PATH
        mk.write_text(mk.read_text('utf-8') + '\n偷偷改动正文。\n', encoding='utf-8')
        _, m3 = verify(tampered)
        if m3[0][1]:
            print('[FAIL] 市场版正文不同源未被检出')
            return 1
        # 负例 4：市场版版本与 VERSION 不一致
        badver = base / 'badver'
        _mini(badver)
        generate(badver)
        mv = badver / MARKET_PATH
        mv.write_text(mv.read_text('utf-8').replace('version: "9.9.9"', 'version: "1.0.0"', 1), encoding='utf-8')
        _, m4 = verify(badver)
        if m4[0][1]:
            print('[FAIL] 市场版版本不一致未被检出')
            return 1
    print('[PASS] SKILL 头部同源校验：通用件仅允许参考验证器字段；市场版 8 字段/版本/正文同源；缺 author、非白名单顶层字段、改正文、错版本负例均被拒')
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--root', type=Path, default=None)
    ap.add_argument('--verify', action='store_true')
    ap.add_argument('--generate', action='store_true')
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    root = (args.root or Path(__file__).resolve().parents[1]).resolve()
    if args.generate:
        print('generated', generate(root))
        return 0
    g, m = verify(root)
    ok = g[0][1] and m[0][1]
    for row in g + m:
        print(('PASS' if row[1] else 'FAIL'), row[0], '—', row[2])
    print('RESULT=' + ('PASS' if ok else 'FAIL'))
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
