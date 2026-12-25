# 安装和首个试验

要求 Python 3.10+，只使用标准库。直接上传技能 ZIP 时选择内部带 `engineering-research-protocol/SKILL.md` 的 `engineering-research-protocol_v4.1.0-rc.3.zip`；在 WorkBuddy 的技能上传入口导入后，把 [templates/WORKBUDDY.txt](templates/WORKBUDDY.txt) 的正文（不含首行版本标题）贴入设置自定义指令，再新开 Craft 会话核对取回。若上传后没有实际规则目录，或要安装到 Codex/DSH/豆包工作/通义千问/Kimi，从解压后的技能目录运行安装器。

```bash
# 源门禁（在解压后的技能目录，含 scripts/ 与 SKILL.md）
python -B -X utf8 scripts/prepack_check.py --root .

# 看六端清单：每端的标签、方式、环境变量、探测状态与实际安装位置
python -B -X utf8 scripts/install.py --list-targets

# WorkBuddy：预览 -> 安装 -> 对账
python -B -X utf8 scripts/install.py --targets workbuddy --dry-run
python -B -X utf8 scripts/install.py --targets workbuddy
python -B -X utf8 scripts/install.py --targets workbuddy --check
```

按需要把 `--targets` 改为逗号分隔的其余端或别名：

| 端 | targets 写法 | 说明 |
| --- | --- | --- |
| WorkBuddy | `workbuddy` | 技能目录 + 设置页指令 |
| Codex | `codex` | 写入 `$CODEX_HOME/AGENTS.md` 受管区块（需在该端已有 `AGENTS.md` 或首次运行时创建） |
| DSH | `dsh` | 写入 `$DSH_HOME/AGENTS.md` 受管区块 |
| 豆包工作 | `doubao` | 必须显式给出目录：`--doubao-skills-dir "<用户 Skills 目录>"` 或设 `DOUBAO_WORK_SKILLS_DIR` |
| 通义千问 | `qwen` | 写入 `$QWEN_HOME/QWEN.md` 受管区块（默认 `~/.qwen/QWEN.md`） |
| Kimi | `kimi` | 写入 `$KIMI_CODE_HOME/AGENTS.md` 受管区块（默认 `~/.kimi-code/AGENTS.md`） |

示例：

```bash
# WorkBuddy、Codex、通义千问、Kimi 一起安装（共用 WorkBuddy 的持久技能目录作为正文来源）
python -B -X utf8 scripts/install.py --targets workbuddy,codex,qwen,kimi
python -B -X utf8 scripts/install.py --targets workbuddy,codex,qwen,kimi --check

# 豆包工作：先在客户端开始一次任务并核对它的用户 Skills 目录，再显式安装
python -B -X utf8 scripts/install.py --targets doubao --doubao-skills-dir "实际路径"
```

- 仅装 Codex/DSH/千问/Kimi 而不装 WorkBuddy 时，安装器会为每个受管入口端把技能正文复制到其自身数据目录的 `skills/engineering-research-protocol/`，区块引用该路径。
- 豆包工作目录未提供或不存在时脚本打印 `UNVERIFIABLE` 并退出 2，不会猜测路径。
- 安装完成后，在目标宿主新开会话并按实际加载结果核对；静态 `--check` 只能证明文件已写入且区块一致。
- 自动接收器对新增端默认使用 `--adapter stdin-json` 搭配你自己核实的本机命令（见 [references/local-receiver.md](references/local-receiver.md)）。

## 从零开始：初始化共同归档与第一张协作任务

**新用户只需先做一个明确初始化步骤**，之后工作台和接力命令才可用。选择一个本机可写目录作为共同归档根（可以尚不存在；不要选技能安装目录、系统目录或已有资料目录）：

```bash
# 1) 初始化归档根与首个项目（只需一次；可重复运行，不覆盖已有文件）
python -B -X utf8 scripts/workbench.py --archive-root "<本机可写目录>/erp-archive" init --project demo

# 2) 查看工作台状态（初始化后返回空任务列表）；随后启动界面
python -B -X utf8 scripts/workbench.py --archive-root "<本机可写目录>/erp-archive" status
python -B -X utf8 scripts/workbench.py --archive-root "<本机可写目录>/erp-archive" open
```

- `init` 只创建 `<归档根>/projects/<项目>/{handoffs,tasks}` 目录，不写任务或占位文件；项目名只用小写字母、数字、下划线、连字符（非系统保留名）。
- 未初始化的归档运行 `status` / `open` 会退出 1 并给出上述 `init` 命令；同名文件占用、非法名、只读目录会被拒绝，原文件不动。
- 各协作端另建一个自己的空工作区目录（例如 `wb-work` 与 `codex-work`），**不要放在归档根内部**，也不要把多个端指向同一工作区。`open` 会按需启动本机服务（默认端口 8769，可用 `--port` 指定）；只查看状态可运行 `serve --port 8769`。
- 没有桌面快捷方式时，用 `python -B -X utf8 scripts/workbench.py --archive-root "<归档根>" open`；`--archive-root` 必须放在 `init/status/open/record` 之前。
- 打开界面后，Agent 负责登记和推进；若只是手工试一次：创建任务工作区与待办 → 用 `task_guard.py --root <任务工作区> --init <任务ID> --daily` → 完成后用 `relay.py publish --to codex` 发出（请求 JSON 格式见 `templates/WORKBENCH.request.json` 与 `references/handoff.md`）→ 另一空工作区按 `复制给下一端.txt` 的 `relay.py claim` 命令领取同一票据。可用 `python -B -X utf8 scripts/relay.py --archive-root "<归档根>" --project demo --task <任务ID> inspect` 回核。
- 各宿主真实启动、模型取回和工具权限仍需该宿主会话实测；无内置 CLI 适配器的端使用 `stdin-json` 自定义命令或手工 `claim`，不假定会自动运行。

## 工作台与首个试验

工作台界面会打开任务列表，支持复制接力提示和对当前成品给出验收反馈；页面的返回状态与操作记录来自同一共同归档，不依赖模型调用。详见 [工作台细则](references/workbench.md)。

首次使用时直接给 Agent 说明要达到的目标和最后要拿到的成果；当前端判断任务路线与是否协作。前面口语化请求会先进入待分流，Agent 给你可纠正的成品理解或集中问真正缺的信息，确认前不执行；待办进度和协作状态可在工作台查看。

先在临时工作区跑对账示例（`examples/audit-release/README.md`），再验证普通派单、Stop 事件和中途汇报之后的业务调用。发布前检查发行包见 [DISTRIBUTION.md](DISTRIBUTION.md)、`check_public.py` 与 `check_bundle.py`。

### WorkBuddy 用户级 Stop 交棒门禁（建议启用）

为避免跨窗交棒漏贴「复制给下一端」提示词，推荐用组合安装入口一次装好持久技能目录并合并用户级 hook（在技能源目录或解包目录运行均可，配置会绑定**持久安装目录**下的 `scripts`）：

```bash
python -B -X utf8 scripts/install.py --targets workbuddy --install-hooks
python -B -X utf8 scripts/install.py --targets workbuddy --check --install-hooks
```

第二条命令（`--check --install-hooks`）在双配置任一缺少受管项、命令未指向持久脚本、`PreToolUse` matcher 不符、存在重复受管项或目标 `hooks.py` 不存在时，打印 `[UNVERIFIABLE]` 并返回非零退出码（不会假报 `[PASS]`）。即使之后删了解包目录，持久安装目录里的 `hook_install.py --check` 也照常可用。

若已安装技能、只想单独维护 hook，请在**持久安装目录** `~/.workbuddy/skills/engineering-research-protocol` 下运行 `python -B -X utf8 scripts/hook_install.py --install` / `--check` / `--uninstall`。如果必须从解包源目录调用 `hook_install.py --install`，必须显式传 `--scripts-dir "<持久技能目录>/scripts"`。

它默认往 `~/.workbuddy/settings.json`（WorkBuddy 桌面版用户配置）和 `~/.codebuddy/settings.json`（CodeBuddy CLI）合并受管 Stop/PreToolUse 项，按内容哈希备份原文件并保留你的其他键、自定义钩子和空事件（只移除「python 可执行 + hooks.py 路径参数 + 独立 `--hook` 与 `--erp-hook`」的受管项，不误删文字里提到这两个词的自定义命令）。配置未被你后续修改时，`--uninstall` 逐字节还原原文件（含 BOM、CRLF 与原空 `hooks`/`null` 形态）；若安装后你修改过配置，卸载只剥离受管项并保留你的后续修改。已启用 hook 后仍需在**新开的会话**里实测交棒；其他宿主（Codex/DSH/豆包工作/通义千问/Kimi）不读此配置，协议改由 `relay.py` 返回的 `handoff_delivery.prompt` 与 `quality.py` 机器硬门约束。详见 [many-hands-off](references/many-hands-off.md)。
