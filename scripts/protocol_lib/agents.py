"""Unified host registry for supported agents (install targets + relay identities).

One source of truth for canonical ids, labels, aliases, installation layout and
environment overrides.  The installer, workbench, relay receiver and tests all
read this table instead of carrying their own hard-coded host lists.
"""
from __future__ import annotations

import os
from pathlib import Path

SKILL_NAME = "engineering-research-protocol"


class MissingConfiguration(ValueError):
    """The host needs an operator-confirmed path before it can be installed or read."""


# Ordered: canonical id -> descriptor.  Do not add local user paths here.
SPECS = {
    "workbuddy": {
        "label": "WorkBuddy",
        "aliases": ("wb",),
        "kind": "skill_dir",
        "env": "WORKBUDDY_HOME",
        "home": ".workbuddy",
        "skill_rel": ("skills", SKILL_NAME),
        "note": "目录复制；设置页另贴 templates/WORKBUDDY.txt 并新开会话核对取回",
    },
    "codex": {
        "label": "Codex",
        "aliases": (),
        "kind": "managed_block",
        "env": "CODEX_HOME",
        "home": ".codex",
        "entry_rel": ("AGENTS.md",),
        "note": "AGENTS.md 受管区块；超过 32 KiB 预算可能被截断",
    },
    "dsh": {
        "label": "DSH",
        "aliases": (),
        "kind": "managed_block",
        "env": "DSH_HOME",
        "home": ".dsh",
        "entry_rel": ("AGENTS.md",),
        "note": "AGENTS.md 受管区块；agent-instructions 插件是否启用需宿主核验",
    },
    "doubao": {
        "label": "豆包工作",
        "aliases": ("doubao-work", "doubaowork", "doubao_work"),
        "kind": "skill_dir",
        "env": "DOUBAO_WORK_SKILLS_DIR",
        "home": None,
        "skill_rel": (),
        "explicit": True,
        "note": "豆包工作用户 Skills 目录随客户端配置而异；用 --doubao-skills-dir 或 DOUBAO_WORK_SKILLS_DIR 显式指定，不能凭空猜测路径",
    },
    "qwen": {
        "label": "通义千问",
        "aliases": ("qwen-code", "qianwen"),
        "kind": "managed_block",
        "env": "QWEN_HOME",
        "home": ".qwen",
        "entry_rel": ("QWEN.md",),
        "note": "Qwen Code 用户级 QWEN.md 受管区块；亦可被 AGENTS.md 兼容读取",
    },
    "kimi": {
        "label": "Kimi",
        "aliases": ("kimi-code", "moonshot"),
        "kind": "managed_block",
        "env": "KIMI_CODE_HOME",
        "home": ".kimi-code",
        "entry_rel": ("AGENTS.md",),
        "note": "Kimi Code 全局 AGENTS.md 受管区块；Skills 位于 $KIMI_CODE_HOME/skills/",
    },
}

ALIASES = {name: name for name in SPECS}
for _cid, _spec in SPECS.items():
    for _alias in _spec["aliases"]:
        ALIASES[_alias.casefold()] = _cid


def ids() -> tuple:
    return tuple(SPECS)


def canonical(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("缺少 agent 名称；支持：" + "、".join(ids()))
    value = ALIASES.get(name.strip().casefold())
    if not value:
        raise ValueError("不支持的 agent「" + name.strip() + "」；支持：" + "、".join(ids()))
    return value


def spec(agent: str) -> dict:
    return SPECS[canonical(agent)]


def kind(agent: str) -> str:
    return spec(agent)["kind"]


def label(agent: str) -> str:
    return spec(agent)["label"]


def labels() -> dict:
    return {cid: item["label"] for cid, item in SPECS.items()}


def _env(name: str, env):
    source = os.environ if env is None else env
    value = source.get(name)
    return Path(os.path.expanduser(value)).resolve() if value else None


def root_path(agent: str, env=None) -> Path:
    """Return the host data/config root, honouring its documented env override."""
    cid = canonical(agent)
    item = SPECS[cid]
    override = _env(item["env"], env)
    if override is not None:
        return override
    if item.get("home") is None:
        raise MissingConfiguration(
            f"{item['label']} 需要显式配置：设 {item['env']} 或传 --doubao-skills-dir；" + item["note"]
        )
    return (Path.home() / item["home"]).resolve()


def entry_path(agent: str, env=None) -> Path:
    """Instructions file for managed-block hosts."""
    cid = canonical(agent)
    item = SPECS[cid]
    if item["kind"] != "managed_block":
        raise ValueError(f"{item['label']} 使用技能目录而不是指令文件入口")
    return root_path(cid, env).joinpath(*item["entry_rel"])


def skill_dir(agent: str, env=None) -> Path:
    """Install directory of this skill for a skill-directory host."""
    cid = canonical(agent)
    item = SPECS[cid]
    if item["kind"] != "skill_dir":
        raise ValueError(f"{item['label']} 使用受管指令区块而不是技能目录")
    base = root_path(cid, env)
    if item.get("explicit"):
        # Env points to the host's user Skills directory that already exists.
        if not base.is_dir():
            raise MissingConfiguration(
                f"{item['label']} 用户 Skills 目录不存在：{base}；请先在豆包工作新建一次任务并核对实际目录，或修正 {item['env']}"
            )
        return base / SKILL_NAME
    return base.joinpath(*item["skill_rel"])


def payload_dir(agent: str, env=None) -> Path:
    """Directory holding the skill copy associated with a managed-block host."""
    cid = canonical(agent)
    item = SPECS[cid]
    if item["kind"] != "managed_block":
        return skill_dir(cid, env)
    return root_path(cid, env) / "skills" / SKILL_NAME


def is_configured(agent: str, env=None) -> bool:
    """True when the host appears present/pointed at by an existing directory or entry."""
    cid = canonical(agent)
    item = SPECS[cid]
    try:
        root = root_path(cid, env)
    except MissingConfiguration:
        return False
    if item["kind"] == "managed_block":
        return (root / item["entry_rel"][0]).exists() or root.exists()
    return root.exists()


def host_note(agent: str, env=None) -> str:
    cid = canonical(agent)
    item = SPECS[cid]
    try:
        root = root_path(cid, env)
        where = f"{item['env']}={root}"
    except MissingConfiguration:
        where = f"{item['env']}=未配置"
    return f"{where}；{item['note']}"
