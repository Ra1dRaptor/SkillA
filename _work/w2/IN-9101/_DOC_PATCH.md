# R1-01 公开文档补丁建议（父级集成时应用到 QUICKSTART.md / README.md）

> 本文件仅给父级合入参考，不进入公开包。原因：R1-01 要求组合安装与独立入口都指向**持久安装目录**的 `scripts`，避免用户清理解包目录后钩子失效。

## 1. `QUICKSTART.md`（约第 73–81 行「WorkBuddy 用户级 Stop 交棒门禁」段）

建议替换为：

````markdown
### WorkBuddy 用户级 Stop 交棒门禁（建议启用）

为避免跨窗交棒漏贴「复制给下一端」提示词，推荐用组合安装入口一次装好持久技能目录并合并用户级 hook（在技能源目录或解包目录运行均可，配置会绑定持久安装目录下的 `scripts`）：

```bash
python -B -X utf8 scripts/install.py --targets workbuddy --install-hooks
python -B -X utf8 scripts/install.py --targets workbuddy --check --install-hooks
```

第二条命令（`--check --install-hooks`）在双配置任一缺少受管项、命令未指向持久脚本、`PreToolUse` matcher 不符、存在重复受管项或目标 `hooks.py` 不存在时，打印 `[UNVERIFIABLE]` 并返回非零退出码。

若已安装技能、只想单独维护 hook，请在**持久安装目录** `~/.workbuddy/skills/engineering-research-protocol`（或 `$WORKBUDDY_HOME/skills/engineering-research-protocol`）下运行：

```bash
python -B -X utf8 scripts/hook_install.py --install
python -B -X utf8 scripts/hook_install.py --check
python -B -X utf8 scripts/hook_install.py --uninstall
```

如果必须从解包源目录调用 `hook_install.py --install`，必须显式传持久脚本目录：`--scripts-dir "<持久技能目录>/scripts"`；否则配置会指向解包目录，解包目录删除后钩子将失效且 `hook_install.py --check` / `install.py --check --install-hooks` 不会通过。

它默认往 `~/.workbuddy/settings.json`（WorkBuddy 桌面版用户配置）和 `~/.codebuddy/settings.json`（CodeBuddy CLI）合并带 `--erp-hook` 标记的 Stop/PreToolUse 项，按内容哈希备份原文件并保留你的其他键、自定义钩子和空事件（不会误删命令文字里仅提到 `--erp-hook` 或 `hooks.py` 的用户项）。配置未被你后续修改时，`--uninstall` 逐字节还原原文件（含 BOM、换行和原 `hooks` 空值/缺失形态）；若安装后你修改过配置，卸载只移除受管 ERP 项并保留你的修改。已启用 hook 后仍需在**新开的会话**里实测交棒；其他宿主（Codex/DSH/豆包/通义/Kimi）不读此配置。
````

## 2. `README.md`（含 `hook_install.py --install` / `--install-hooks` 说明的行）

- 推荐主入口统一写为：`python -B -X utf8 scripts/install.py --targets workbuddy --install-hooks`；检查写为：`python -B -X utf8 scripts/install.py --targets workbuddy --check --install-hooks`（缺钩子/错绑定/坏 matcher/重复项/脚本缺失均非零退出）。
- 说明独立入口 `scripts/hook_install.py --install` 默认以**脚本自身所在目录**作为持久 `scripts` 目录；若从解包树运行必须加 `--scripts-dir "<持久技能目录>/scripts"`。

## 3. `SKILL.md` 与 `templates/skill-market/SKILL.md` 中 hook 提示行

现有「运行 scripts/hook_install.py --install 默认同时合并……」一句可保留为持久目录内用法，建议补充「推荐用 `install.py --targets workbuddy --install-hooks` 安装并绑定持久目录」。

## 4. 父级发布集成清单（非代码断言修改）

1. 将 staging `scripts/hook_install.py`、`scripts/install.py`、`scripts/test_r35_install_atomic.py` 合入工作树。
2. 将 `test_r35_install_atomic` 加入 `scripts/prepack_check.py` 的 `--release` 自检脚本元组（与 `test_upgrade` 等并列），并确认打包构建把新测试文件纳入 `MANIFEST.json`。
3. 重新生成 `MANIFEST.json`、`RULES.lock.json` 与逻辑哈希基线（本分支 staging 只含 3 个脚本文件，未改锁文件，避免与并行分支冲突）。
4. 确认运行时产生的 `.erp-hook-state-<settings_stem>.json` 只出现在用户配置目录（`~/.workbuddy/`、`~/.codebuddy/`），绝不进入技能安装目录或发行 ZIP。
