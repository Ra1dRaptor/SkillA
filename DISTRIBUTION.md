# v4.1.0-rc.1 发行、升级与恢复

从解压包用 `python scripts/install.py --targets workbuddy --dry-run` 预览，再按目标运行；可同时指定六个端（逗号分隔，支持别名），查看六端探测状态用 `--list-targets`。完成后用 `--check` 回读。用 `python scripts/prepack_check.py --root . --release` 核发行清单、规则锁及台账，用 `python scripts/check_public.py --root .` 核公开发行脱敏。

## 六端安装位置与覆盖规则

| 端 | 入口 | 正文位置 |
| --- | --- | --- |
| `workbuddy`（WorkBuddy） | `$WORKBUDDY_HOME/skills/engineering-research-protocol` | 同左（整目录） |
| `codex`（Codex） | `$CODEX_HOME/AGENTS.md` 受管区块 | 同装 WorkBuddy 时引用其目录；否则 `$CODEX_HOME/skills/engineering-research-protocol` |
| `dsh`（DSH） | `$DSH_HOME/AGENTS.md` 受管区块 | 同上，落于 `$DSH_HOME/skills/...` |
| `doubao`（豆包工作） | `$DOUBAO_WORK_SKILLS_DIR/engineering-research-protocol`（或 `--doubao-skills-dir`） | 同左；目录必须已存在，未配置记 `UNVERIFIABLE` |
| `qwen`（通义千问） | `$QWEN_HOME/QWEN.md` 受管区块（默认 `~/.qwen/QWEN.md`） | 同装 WorkBuddy 时引用其目录；否则 `$QWEN_HOME/skills/engineering-research-protocol` |
| `kimi`（Kimi） | `$KIMI_CODE_HOME/AGENTS.md` 受管区块（默认 `~/.kimi-code/AGENTS.md`） | 同上，落于 `$KIMI_CODE_HOME/skills/...` |

- 受管区块以 `<!-- BEGIN engineering-research-protocol ... -->` 与 `<!-- END engineering-research-protocol -->` 包裹；区块外原始字节、编码与换行（CRLF/LF）保持不变；重复区块用 `--clean` 合并并备份。
- 新增宿主只在 `scripts/protocol_lib/agents.py` 注册；安装器、工作台与接收器自动读取。

## 升级与回滚

升级对照宿主 `skill-installations/` 上次安装记录。首次跨旧版优先读取旧包留下的 MANIFEST。上次内容与当前实物的差异属于本地修改，有可信差异时列清被修改或删除的文件。单纯新版内容变化属于上游更新。旧基线缺失时明确报告未知，全部原文件仍可恢复。

备份和事务存放宿主 `skill-backups/` 与 `skill-installations/`，在 `skills/` 之外。快照的原内容用摘要命名，原路径在 `index.json` 中。现有可识别的旧目录也进入这套快照。保留活动安装下的个人配置和独立文件。可能干扰新规则摘要的旧本地扩展在 `PRESERVED.json` 列出原字节位置，复用时先核其兼容性。`personal/` 从不随升级覆盖或删除。

`python scripts/install.py --backup <实际外置备份目录> --restore-to <扫描范围外的新目录>` 逐字节恢复，并可比对其原包。正式回退使用实测可恢复的旧版安装源，授权的 `--allow-downgrade` 只作用于对应目标。AGENTS 区块和项目钩子的历史备份分别保留。

## 打包与公开发行

`python scripts/build_import.py --out <输出目录>` 生成 `engineering-research-protocol_v<version>.zip`（安装用，根为 `engineering-research-protocol/`）；`--form bundle` 生成 `engineering-research-protocol_trial_v<version>.zip`（外层带 README/QUICKSTART 等与安装包）。默认输出到当前工作区 `交付物/`，可改用当前工作区或共同归档内的具体目录。`build_import.py` 排除 `personal/`、`.protocol-state/`、缓存、备份、状态与私密文件。

发布前：

```bash
python scripts/build_import.py --out dist
python -B -X utf8 -c "import zipfile; zipfile.ZipFile('dist/engineering-research-protocol_v4.1.0-rc.1.zip').extractall('/tmp/unpack')"
python -B -X utf8 /tmp/unpack/engineering-research-protocol/scripts/prepack_check.py --root /tmp/unpack/engineering-research-protocol --release
python -B -X utf8 /tmp/unpack/engineering-research-protocol/scripts/check_public.py --root /tmp/unpack/engineering-research-protocol
# 分发组合：源树 + 安装 ZIP + 试用 ZIP（外层/内嵌） + 公开说明 + Git 仓库 一起核
python -B -X utf8 scripts/check_bundle.py --root . --install-zip dist/engineering-research-protocol_v4.1.0-rc.1.zip \
  --trial-zip dist/engineering-research-protocol_trial_v4.1.0-rc.1.zip --notes <公开说明.md> --git-repo <干净Git仓库> --version 4.1.0-rc.1
```

**公开说明与内部交接分开**：给测试者/Release 的 Markdown（`交付物/发布说明_v4.1.0-rc.1.md`）只含通用安装入口、支持范围与三级状态、已知限制、反馈办法、版本与两个 ZIP 的 SHA-256；本机会话 ID、绝对路径、任务编号与证据索引留在本地 `reports/` 内部交接，不进入安装 ZIP、试用包外层、Git 仓库或 Release 文案。`check_bundle.py` 会逐项扫描外层文档与公开说明，并核对 Git tracked 与安装 ZIP 逐字节一致、公开说明摘要与实际产物一致。

新用户首次使用共同归档前，先运行 `python -B -X utf8 scripts/workbench.py --archive-root "<本机可写目录>" init --project <项目名>`；`init` 只建目录，不覆盖已有文件。上传 GitHub、推送公开仓库、发布 Release 或对外发链接前，按 `references/public-release.md` 取得仓库、账号与可见性的明确批准。候选与正式批准的边界沿用 `references/acceptance.md`。
