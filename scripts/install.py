#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨平台 / 多 agent 安装与对账（五阶段事务版）。

用法：
    python install.py                          # 安装到全部已探测的 agent
    python install.py --targets codex,dsh      # 只装指定目标
    python install.py --check                  # 只对账，不写文件
    python install.py --dry-run                # 只打印计划
    python install.py --clean                  # 合并重复受管块（先备份）
    python install.py --allow-downgrade         # 允许目标版本高于源时覆盖
    python install.py --archive-root "~/Desktop/项目归档"
    python install.py --self-test

目标（统一由 protocol_lib/agents.py 登记，支持逗号分隔的多个目标或别名）：
    workbuddy  $WORKBUDDY_HOME/skills/engineering-research-protocol/ 或 ~/.workbuddy/skills/...（目录复制）
    codex      $CODEX_HOME/AGENTS.md 或 ~/.codex/AGENTS.md（受管区块）
    dsh        $DSH_HOME/AGENTS.md 或 ~/.dsh/AGENTS.md（受管区块）
    doubao     豆包工作用户 Skills 目录（--doubao-skills-dir 或 DOUBAO_WORK_SKILLS_DIR，显式配置）
    qwen       $QWEN_HOME/QWEN.md 或 ~/.qwen/QWEN.md（受管区块）
    kimi       $KIMI_CODE_HOME/AGENTS.md 或 ~/.kimi-code/AGENTS.md（受管区块）

五阶段事务：
    plan    校验源/目标关系、版本方向、目标可写
    stage   在宿主扫描根之外准备暂存与摘要备份
    verify  暂存内容完整（SKILL.md / VERSION / 区块渲染）
    commit  在持久事务记录保护下切换目录，回读目标与基线
    recover 失败或进程中断时按事务记录恢复上版

退出码：
    0 全部通过 / 1 存在失败项 / 2 无法判定（零目标或目标不可访问）

字节保真（F11）：
    受管区块以外的内容按**原始字节**保留，不重新编码、不改换行符。
    原文件若为 CRLF，替换后的区块也用 CRLF，其余字节完全不动。
"""

from __future__ import annotations

import argparse
import uuid
from protocol_lib import agents as agent_registry, state
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

SKILL_NAME = "engineering-research-protocol"
BEGIN_PREFIX = "<!-- BEGIN engineering-research-protocol"
END_MARK = "<!-- END engineering-research-protocol -->"

BLOCK_BYTES_RE = re.compile(
    rb"<!-- BEGIN engineering-research-protocol.*?-->.*?<!-- END engineering-research-protocol -->",
    re.DOTALL,
)
IGNORE = {"__pycache__", ".git", ".DS_Store", "Thumbs.db", "personal", ".local-changes", ".protocol-state", "PRESERVED.json"}
# personal/ 是本机画像层，绝不可随核心同步或进入工作区/跨端包（审核 F02）

STAMP = time.strftime("%Y%m%d-%H%M%S")


# ── 路径与版本 ────────────────────────────────────────────────
def skill_root() -> Path:
    return Path(__file__).resolve().parent.parent


def home() -> Path:
    return Path.home()


def version_of(root: Path) -> str:
    f = root / "VERSION"
    if not f.exists():
        return "0.0.0"
    return f.read_text(encoding="utf-8").splitlines()[0].strip()


def vtuple(v: str) -> tuple:
    out = []
    for part in re.split(r"[.\-+]", v.strip()):
        out.append(int(part) if part.isdigit() else 0)
    return tuple(out) or (0,)


def version_cmp(a: str, b: str) -> int:
    ta, tb = vtuple(a), vtuple(b)
    n = max(len(ta), len(tb))
    ta = ta + (0,) * (n - len(ta))
    tb = tb + (0,) * (n - len(tb))
    return (ta > tb) - (ta < tb)


def archive_root(explicit):
    src = explicit or os.environ.get("AGENT_ARCHIVE_ROOT")
    if src:
        return Path(os.path.expanduser(src)).resolve(), ("参数" if explicit else "环境变量")
    return (home() / "Desktop" / "项目归档").resolve(), "默认值"


def codex_home() -> Path:
    return agent_registry.root_path("codex")


def dsh_home() -> Path:
    return agent_registry.root_path("dsh")


def target_path(name: str) -> Path:
    """Instructions entry for managed-block hosts, skill directory for directory hosts."""
    agent = agent_registry.canonical(name)
    if agent_registry.kind(agent) == "skill_dir":
        return agent_registry.skill_dir(agent)
    return agent_registry.entry_path(agent)


def render_block(root: Path, arc: Path) -> str:
    tpl = root / "templates" / "AGENTS.block.md"
    if not tpl.exists():
        raise SystemExit(f"[FAIL] 模板缺失：{tpl}")
    text = tpl.read_text(encoding="utf-8")
    return (
        text.replace("{{VERSION}}", version_of(root))
        .replace("{{SKILL_ROOT}}", root.resolve().as_posix())
        .replace("{{ARCHIVE_ROOT}}", arc.as_posix())
    )


# ── 字节级区块处理（F11：区块外逐字节保留） ─────────────────────
def detect_newline(raw: bytes) -> bytes:
    crlf = raw.count(b"\r\n")
    lf = raw.count(b"\n")
    return b"\r\n" if crlf and crlf * 2 >= lf else b"\n"


def normalize_newline(text: str, nl: bytes) -> bytes:
    data = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
    return data.replace(b"\n", nl) if nl == b"\r\n" else data


def count_blocks(raw: bytes) -> int:
    return len(BLOCK_BYTES_RE.findall(raw))


def merge_block_bytes(existing: bytes, block_text: str) -> bytes:
    """替换第一个受管区块；无区块则追加。区块外字节不动。"""
    nl = detect_newline(existing)
    block = normalize_newline(block_text.strip(), nl)
    m = BLOCK_BYTES_RE.search(existing)
    if m:
        return existing[: m.start()] + block + existing[m.end():]
    if not existing.strip():
        return block + nl
    sep = nl + nl if existing.endswith(nl) else nl + nl
    return existing + sep + block + nl


def collapse_blocks(raw: bytes, block_text: str) -> bytes:
    """把多个受管区块合并为一个（保留第一个位置），其余删除。"""
    nl = detect_newline(raw)
    block = normalize_newline(block_text.strip(), nl)
    matches = list(BLOCK_BYTES_RE.finditer(raw))
    if not matches:
        return merge_block_bytes(raw, block_text)
    out = raw[: matches[0].start()] + block
    prev_end = matches[0].end()
    for m in matches[1:]:
        seg = raw[prev_end : m.start()]
        # 删除多余区块时，同时清掉它前后的一个空行，避免留下空洞
        if seg.strip() == b"":
            seg = b""
        out += seg
        prev_end = m.end()
    out += raw[prev_end:]
    return out


# ── 目录复制与校验 ────────────────────────────────────────────
def copy_skill(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    if (src / 'MANIFEST.json').is_file():
        from protocol_lib.upgrade import managed
        for name, digest in managed(src).items():
            item = src/name
            state.runtime_file(src,name)
            if item.is_symlink() or state.file_sha(item) != digest:
                raise ValueError('发行成员与清单不一致 '+name)
            target = state.runtime_file(dst,name)
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(item,target)
        return
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src)
        if any(part in IGNORE for part in rel.parts):
            continue
        t = dst / rel
        if p.is_dir():
            t.mkdir(parents=True, exist_ok=True)
        else:
            t.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, t)


REQUIRED = ("SKILL.md", "VERSION", "templates/AGENTS.block.md")


def verify_tree(root: Path) -> list:
    problems = []
    for rel in REQUIRED:
        if not (root / rel).exists():
            problems.append(f"缺少 {rel}")
    if not (root / "references").is_dir():
        problems.append("缺少 references/")
    return problems


def same_tree(a: Path, b: Path) -> bool:
    """比较两棵树的文件集合与内容哈希（忽略 IGNORE）。"""
    def walk(root: Path):
        out = {}
        for p in root.rglob("*"):
            if p.is_file():
                rel = p.relative_to(root)
                if any(part in IGNORE for part in rel.parts):
                    continue
                out[rel.as_posix()] = p.read_bytes()
        return out
    return walk(a) == walk(b)


# ── 五阶段：workbuddy 目录 ────────────────────────────────────
def plan_dir(src: Path, dst: Path, allow_downgrade: bool) -> tuple:
    """返回 (status, reason)。status: ok 需安装 / skip 无需操作 / fail 拒绝。

    区分 skip 与 fail：把「已经装好了」报成失败，会让安装日志与对账都失去可信度
    （审核 F12 同类问题——检查器自己说假话，比没有检查更糟）。
    """
    if dst.resolve() == src.resolve():
        return "skip", "目标即源目录，无需安装"
    if src.resolve() in dst.resolve().parents or dst.resolve() in src.resolve().parents:
        return "fail", "源与目标存在包含关系，拒绝安装（会自我覆盖）"
    if dst.exists() and (dst / "VERSION").exists():
        tv, sv = version_of(dst), version_of(src)
        if version_cmp(tv, sv) > 0 and not allow_downgrade:
            return "fail", f"目标版本 {tv} 高于源 {sv}，拒绝降级（--allow-downgrade 可强制）"
    problems = verify_tree(src)
    if problems:
        return "fail", "源不完整：" + "；".join(problems)
    return "ok", "可安装"


def install_dir(src: Path, dst: Path, allow_downgrade: bool) -> tuple:
    from protocol_lib import upgrade
    status, reason = plan_dir(src, dst, allow_downgrade)
    if status != "ok":
        return status == "skip", reason
    try:
        return upgrade.replace(src, dst, copy_skill, check_dir)
    except (ValueError, OSError, TypeError) as exc:
        return False, f"安装未提交，保留恢复信息。{exc}"


def check_dir(src: Path, dst: Path) -> tuple:
    if not dst.is_dir():
        return False,"目标目录不存在",1
    allowed_entries = {dst / "SKILL.md", dst / "templates" / "skill-market" / "SKILL.md"}
    if any(p not in allowed_entries for p in dst.rglob("SKILL.md")):
        return False,"本套件出现多份技能入口，需迁出旧备份",1
    problems=verify_tree(dst)
    if problems:
        return False,"；".join(problems),1
    if version_of(src)!=version_of(dst):
        return False,f"版本不一致：目标 {version_of(dst)} / 源 {version_of(src)}",1
    local={"personal","验收","__pycache__",".git",".portable_sandbox",".ruleselftest_sandbox",".local-changes",".protocol-state"}
    bad=[]
    from protocol_lib import upgrade
    for rel in map(Path,upgrade.managed(src)):
        file=src/rel
        if any(part in local for part in rel.parts):
            continue
        if not file.is_file():
            return False,"源清单列出的实物缺失 "+rel.as_posix(),1
        installed=dst/rel
        if not installed.is_file() or state.file_sha(installed)!=state.file_sha(file):
            bad.append(rel.as_posix())
    if bad:
        return False,f"受管文件内容或存在性不同：{bad[:5]}",1
    if (src/"RULES.lock.json").is_file():
        import rule_lock
        rc,why,_=rule_lock.verify(dst)
        if rc:
            return False,why,rc
    return True,f"v{version_of(dst)}，目标受管内容已回读",0


# ── 五阶段：AGENTS.md 区块 ───────────────────────────────────
def check_agents(name: str, path: Path, block: str) -> tuple:
    """返回 (ok, note, code)。code: 0 通过 / 1 失败 / 2 无法判定"""
    if not path.exists():
        return False, "文件不存在（该端可能未安装）", 2
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False, "文件不是 UTF-8，拒绝写入（避免破坏原编码）", 1

    n = count_blocks(raw)
    if n == 0:
        return False, "无受管区块", 1
    if n > 1:
        return False, f"存在 {n} 个受管区块（重复），用 --clean 合并", 1

    m = BLOCK_BYTES_RE.search(raw)
    expected = normalize_newline(block.strip(), detect_newline(raw))
    same = m.group(0) == expected
    notes = [f"受管区块 {len(m.group(0))} 字节，{'一致' if same else '不一致'}", f"整文件 {len(raw)} 字节"]

    if name == "codex":
        if len(raw) > 32768:
            notes.append("[WARN] 超过 Codex 32 KiB 预算，可能被截断")
        ov = path.parent / "AGENTS.override.md"
        if ov.exists():
            notes.append("[WARN] 存在 AGENTS.override.md，优先于 AGENTS.md，本次写入可能不生效")
    notes.append(agent_registry.host_note(name))
    if name == "dsh":
        notes.append("profile 是否启用 agent-instructions 插件：未检查（需宿主运行时确认）")

    return same, "；".join(notes), (0 if same else 1)


def install_agents(name: str, path: Path, block: str, clean: bool) -> tuple:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = path.read_bytes() if path.exists() else b""
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return False, "文件不是 UTF-8，拒绝写入"

    if clean:
        merged = collapse_blocks(raw, block)
    else:
        if count_blocks(raw) > 1:
            return False, f"存在 {count_blocks(raw)} 个受管区块，先 --clean 合并"
        merged = merge_block_bytes(raw, block)

    if merged==raw:
        return True,"受管区块已一致"
    operation=uuid.uuid4().hex
    # 备份：配置了卫生归档库时集中存入归档库备份目录，不在用户配置目录堆积 .bak-* 文件
    backup = None
    if path.exists():
        backup_dir = path.parent
        try:
            from session_hygiene import load_config as _load_hy_cfg
            _arc = (_load_hy_cfg() or {}).get("archive_root")
            if _arc:
                import hashlib as _hl
                backup_dir = Path(_arc) / "installer-backups"
                backup_dir.mkdir(parents=True, exist_ok=True)
                tag = _hl.sha256(str(path).encode("utf-8")).hexdigest()[:10]
                backup = backup_dir / f"{path.name}.{tag}.bak-{STAMP}-{operation}"
        except Exception:
            backup_dir = path.parent
        if backup is None:
            backup = path.with_name(path.name + f".bak-{STAMP}-{operation}")
        shutil.copy2(path, backup)

    tmp = path.with_name(path.name + f".tmp-{STAMP}-{operation}")
    try:
        tmp.write_bytes(merged)
        # verify（暂存读回）
        back = tmp.read_bytes()
        if count_blocks(back) != 1:
            raise ValueError(f"暂存区块数 {count_blocks(back)} != 1")
        if not BLOCK_BYTES_RE.search(back):
            raise ValueError("暂存无受管区块")
        os.replace(tmp, path)
    except Exception as e:
        tmp.unlink(missing_ok=True)
        if backup and backup.exists():
            shutil.copy2(backup, path)
        return False, f"写入失败已回滚：{e}"

    size = len(path.read_bytes())
    return True, f"已写入 {size} 字节" + (f"（备份 {backup.name}）" if backup else "")


# ── 自测（阴性对照） ─────────────────────────────────────────
def self_test() -> int:
    fails = []

    # 1 追加保留原文
    merged = merge_block_bytes("原有内容\n".encode(), "<!-- BEGIN engineering-research-protocol v1 -->\nX\n<!-- END engineering-research-protocol -->")
    if "原有内容".encode() not in merged:
        fails.append("追加丢失原文")

    # 2 替换只改区块
    replaced = merge_block_bytes(merged, "<!-- BEGIN engineering-research-protocol v2 -->\nY\n<!-- END engineering-research-protocol -->")
    if b"\nX\n" in replaced or b"Y" not in replaced or "原有内容".encode() not in replaced:
        fails.append("区块替换不正确")

    # 3 CRLF 保留（F11 V22）：区块外字节必须逐字节一致
    crlf_orig = "第一行\r\n<!-- BEGIN engineering-research-protocol -->\r\n旧\r\n<!-- END engineering-research-protocol -->\r\n末行\r\n".encode()
    out = merge_block_bytes(crlf_orig, "<!-- BEGIN engineering-research-protocol -->\nN\n<!-- END engineering-research-protocol -->")
    if not out.startswith("第一行\r\n".encode()) or not out.endswith("末行\r\n".encode()):
        fails.append("CRLF 区块外字节被改动")
    if b"\r\nN\r\n" not in out:
        fails.append("CRLF 文件中新区块未使用 CRLF")

    # 4 重复块计数与合并
    dup = ("A\n" + "<!-- BEGIN engineering-research-protocol -->\nX\n<!-- END engineering-research-protocol -->\n"
           "B\n<!-- BEGIN engineering-research-protocol -->\nX\n<!-- END engineering-research-protocol -->\nC\n").encode()
    if count_blocks(dup) != 2:
        fails.append("重复块计数错误")
    col = collapse_blocks(dup, "<!-- BEGIN engineering-research-protocol -->\nY\n<!-- END engineering-research-protocol -->")
    if count_blocks(col) != 1 or b"A" not in col or b"C" not in col:
        fails.append("重复块合并后结构错误")

    # 5 版本比较（降级拒绝的依据）
    for a, b, want in (("3.1.0", "3.0.0", 1), ("3.0.0", "3.1.0", -1), ("3.1.0", "3.1.0", 0), ("3.1", "3.1.0", 0)):
        if version_cmp(a, b) != want:
            fails.append(f"版本比较错误 {a} vs {b}")

    # 6 目录事务：安装 → 校验 → 再装一遍（同版重装）
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        t = Path(td)
        src = t / "src"
        (src / "references").mkdir(parents=True)
        (src / "templates").mkdir(parents=True)
        (src / "SKILL.md").write_text("x", encoding="utf-8")
        (src / "VERSION").write_text("9.9.9\n", encoding="utf-8")
        (src / "templates" / "AGENTS.block.md").write_text(
            "<!-- BEGIN engineering-research-protocol v{{VERSION}} -->\nX\n<!-- END engineering-research-protocol -->",
            encoding="utf-8")
        dst = t / "dst"
        ok, note = install_dir(src, dst, False)
        if not ok:
            fails.append(f"目录安装失败：{note}")
        ok2, note2, code2 = check_dir(src, dst)
        if not ok2:
            fails.append(f"目录校验失败：{note2}")
        ok3, note3 = install_dir(src, dst, False)
        if not ok3:
            fails.append(f"同版重装失败：{note3}")

        # 目标即源：必须判 skip 且视为成功，不能报失败
        ok_self, note_self = install_dir(src, src, False)
        if not ok_self or "无需安装" not in note_self:
            fails.append(f"目标即源 skip 判定错误：ok={ok_self} note={note_self}")

        # 降级拒绝：目标版本更高
        (dst / "VERSION").write_text("99.0.0\n", encoding="utf-8")
        ok4, note4 = install_dir(src, dst, False)
        if ok4:
            fails.append("目标版本更高时未拒绝降级")
        ok5, _ = install_dir(src, dst, True)
        if not ok5:
            fails.append("--allow-downgrade 未生效")

    if fails:
        print("[SELF-TEST FAIL] " + "；".join(fails))
        return 1
    # S06 阴性对照：目标端自有文件必须在升级后仍可取回
    import tempfile as _tf
    with _tf.TemporaryDirectory() as td:
        base = Path(td)
        SRC_ROOT = Path(__file__).resolve().parent.parent   # skill 根（自测在这里取源）
        src = base / "src"
        dst = base / "dst"
        copy_skill(SRC_ROOT, src)
        copy_skill(SRC_ROOT, dst)
        extra = dst / "personal" / "PROFILE-LOCAL.md"
        extra.parent.mkdir(parents=True, exist_ok=True)
        extra.write_text("用户画像：不可丢\n", encoding="utf-8")
        stray = dst / "我的笔记.md"
        stray.write_text("本地自己的文件\n", encoding="utf-8")

        ok, note = install_dir(src, dst, True)
        if not ok:
            print(f"[SELF-TEST FAIL] 带自有文件的升级失败：{note}")
            return 1
        if not extra.exists() or "不可丢" not in extra.read_text(encoding="utf-8"):
            print("[SELF-TEST FAIL] 升级后用户画像丢失")
            return 1
        if not stray.exists():
            print("[SELF-TEST FAIL] 升级后目标端未管理文件丢失")
            return 1
        man = dst / "PRESERVED.json"
        if not man.exists():
            print("[SELF-TEST FAIL] 未生成保留清单 PRESERVED.json")
            return 1

    print("[SELF-TEST OK] 追加/替换/CRLF 保真/重复块/版本比较/目录事务/自有文件保留 七类断言通过")
    return 0


# ── 主流程 ──────────────────────────────────────────────────
def main():
    ap=argparse.ArgumentParser(description="安装通用协议到指定宿主的持久位置")
    ap.add_argument("--targets",default="auto")
    ap.add_argument("--doubao-skills-dir",type=Path,
                    help="豆包工作用户 Skills 目录（等价于设置 DOUBAO_WORK_SKILLS_DIR，必须显式提供）")
    ap.add_argument("--list-targets",action="store_true",
                    help="列出六个受支持宿主、各自环境变量、当前探测状态与安装位置")
    ap.add_argument("--archive-root")
    ap.add_argument("--check",action="store_true")
    ap.add_argument("--dry-run",action="store_true")
    ap.add_argument("--clean",action="store_true")
    ap.add_argument("--allow-downgrade",action="store_true")
    ap.add_argument("--self-test",action="store_true")
    ap.add_argument("--install-hooks", action="store_true", help="合并安装（或配合 --check 检查）WorkBuddy 用户级 ~/.workbuddy/settings.json 与 ~/.codebuddy/settings.json 的 Stop/PreToolUse 交棒门禁，绑定持久安装目录 scripts（自动备份，仅管理受管 ERP 项）")
    ap.add_argument("--backup",type=Path,help="已生成的外置备份目录")
    ap.add_argument("--restore-to",type=Path,help="只还原到新的空白目标，供核验")
    a=ap.parse_args()
    if a.self_test:
        return self_test()
    if a.doubao_skills_dir:
        os.environ["DOUBAO_WORK_SKILLS_DIR"] = str(a.doubao_skills_dir.expanduser().resolve())
    from protocol_lib import upgrade
    if a.backup or a.restore_to:
        if not (a.backup and a.restore_to):
            ap.error("请同时提供备份目录与新还原目录")
        return upgrade.restore(a.backup.resolve(),a.restore_to.resolve())
    source=skill_root()
    arc,_=archive_root(a.archive_root)
    hosts=agent_registry.ids()
    if a.list_targets:
        print("agent\t标签\t方式\t环境变量\t状态\t安装位置")
        for cid in hosts:
            item=agent_registry.SPECS[cid]
            try:
                where=(agent_registry.entry_path(cid) if item["kind"]=="managed_block"
                       else agent_registry.skill_dir(cid))
                status="detected" if agent_registry.is_configured(cid) else "absent"
            except agent_registry.MissingConfiguration:
                where="(未配置)"
                status="unverifiable"
            print(f"{cid}\t{item['label']}\t{item['kind']}\t{item['env']}\t{status}\t{where}")
        return 0
    if a.targets=="auto":
        selected=[h for h in hosts if agent_registry.is_configured(h)]
    else:
        try:
            named={agent_registry.canonical(t) for t in a.targets.split(",") if t.strip()}
        except ValueError as exc:
            ap.error(str(exc))
        selected=[h for h in hosts if h in named]
    if not selected:
        print("[UNVERIFIABLE] 未探测到目标，请按需指定 --targets（可用："+"、".join(hosts)+"）")
        return 2
    if (source/"RULES.lock.json").is_file() or (source/"MANIFEST.json").is_file():
        import prepack_check,rule_lock
        integrity=prepack_check.check_manifest(source)
        if any(status!="PASS" for status,_ in integrity) or rule_lock.verify(source)[0]:
            print("[FAIL] 发行件清单或规则锁不一致")
            return 1
    codes=[]
    shared=agent_registry.skill_dir("workbuddy")
    for h in selected:
        kind=agent_registry.kind(h)
        try:
            if h=="workbuddy" or ("workbuddy" in selected and kind=="managed_block"):
                payload=shared
            elif kind=="skill_dir":
                payload=agent_registry.skill_dir(h)
            else:
                payload=agent_registry.payload_dir(h)
        except agent_registry.MissingConfiguration as exc:
            print(f"[UNVERIFIABLE] {h} 未配置，跳过：{exc}")
            codes.append(2)
            continue
        if h=="workbuddy" or kind=="skill_dir" or "workbuddy" not in selected:
            if a.dry_run:
                verdict,reason=plan_dir(source,payload,a.allow_downgrade)
                code=int(verdict=="fail")
            elif a.check:
                _,reason,code=check_dir(source,payload)
                if not code and upgrade.legacy_dirs(payload):
                    reason,code="技能扫描根仍有本套件的旧暂存或备份入口",1
            else:
                with state.short_lock(upgrade.store_root(payload)/"skill-installations"/SKILL_NAME):
                    upgrade.recover(payload)
                    already,_,_=check_dir(source,payload)
                    if already and not upgrade.legacy_dirs(payload) and not (payload/".local-changes").exists():
                        upgrade.record_baseline(source,payload)
                        ok,reason=True,"受管文件已一致"
                    else:
                        ok,reason=install_dir(source,payload,a.allow_downgrade)
                code=0 if ok else 1
            codes.append(code)
            print(f"[{('PASS','FAIL','UNVERIFIABLE')[code]}] {h} 技能目录 {payload}，{reason}")
            if code==1:
                break
        if h=="workbuddy":
            print("设置页入口见 templates/WORKBUDDY.txt。实际取回、动作与业务验收须在新会话核验。")
            continue
        if kind=="skill_dir":
            print(f"[PASS] {h} {agent_registry.label(h)} 技能目录 {payload}；{agent_registry.host_note(h)}")
            continue
        block=render_block(payload if payload.is_dir() else source,arc)
        dst=agent_registry.entry_path(h)
        if a.dry_run:
            print(h,"将写受管区块",len(block.encode("utf-8")),"字节 →",dst)
            continue
        if not a.check:
            with state.short_lock(dst.parent/(".install-"+SKILL_NAME)):
                ok,reason=install_agents(h,dst,block,a.clean)
            if not ok:
                print("[FAIL]",h,reason)
                codes.append(1)
                break
        _,reason,code=check_agents(h,dst,block)
        codes.append(code)
        print(f"[{('PASS','FAIL','UNVERIFIABLE')[code]}] {h} {reason}；当轮取回/执行尚待宿主证明")
    if "workbuddy" in selected:
        if a.install_hooks:
            import hook_install
            # Always bind and check against the persistent installed skill's scripts directory,
            # never against a temporary extraction/source tree (R1-01).
            try:
                persistent_scripts_dir = agent_registry.skill_dir("workbuddy") / "scripts"
            except agent_registry.MissingConfiguration as exc:
                persistent_scripts_dir = shared / "scripts"
                print(f"[UNVERIFIABLE] 用户级 Stop hook 目标目录无法确定：{exc}")
                codes.append(2)
                persistent_scripts_dir = None
            if persistent_scripts_dir is not None:
                if a.check:
                    problems = []
                    if not (persistent_scripts_dir / "hooks.py").is_file():
                        problems.append(f"持久目录缺少脚本 {persistent_scripts_dir / 'hooks.py'}")
                    for sp in hook_install.default_settings_paths():
                        st_one = hook_install.status(sp, persistent_scripts_dir, require_script_exists=True)
                        if not st_one.get("installed"):
                            issues = st_one.get("issues") or ["状态未通过"]
                            for issue in issues:
                                problems.append(f"{sp} -> {issue}")
                    if problems:
                        print(f"[UNVERIFIABLE] 用户级 Stop hook 状态 未通过（期望持久目录 {persistent_scripts_dir}）：" + "；".join(problems))
                        codes.append(2)
                    else:
                        print(f"[PASS] 用户级 Stop hook 状态 scripts_dir={persistent_scripts_dir}，双配置 Stop/PreToolUse 受管项唯一且指向持久脚本")
                elif a.dry_run:
                    st = hook_install.status(scripts_dir=persistent_scripts_dir)
                    print(f"[DRY-RUN] 用户级 Stop hook 将绑定持久目录 {persistent_scripts_dir}（只读未写入），当前 installed={st.get('installed')}")
                else:
                    try:
                        hk = hook_install.install(scripts_dir=persistent_scripts_dir)
                        st = hook_install.status(scripts_dir=persistent_scripts_dir, require_script_exists=True)
                        if not st.get("installed"):
                            codes.append(1)
                            print(f"[FAIL] 用户级 Stop hook 安装后状态核验未通过 {st.get('issues') or st}")
                        else:
                            codes.append(0)
                            print(f"[PASS] 用户级 Stop hook 已合并到持久目录 {persistent_scripts_dir}（{hk.get('path')}，备份 {hk.get('backup')}）")
                    except (ValueError, OSError, RuntimeError) as exc:
                        codes.append(1)
                        print(f"[FAIL] 用户级 Stop hook 合并失败 {exc}")
        else:
            print("提示：运行 python -B -X utf8 scripts/install.py --targets workbuddy --install-hooks（绑定持久安装目录 scripts；独立调用 hook_install.py 时请从持久安装目录运行或加 --scripts-dir）启用用户级 Stop 交棒门禁。")
    return 1 if 1 in codes else 2 if 2 in codes else 0


if __name__ == "__main__":
    sys.exit(main())
