# 严谨研发协议（Engineering Research Protocol）v4.1.0-rc.3 · 公共测试版

一套给个人与小团队用的**常开工程协作规则与工具集**：让 WorkBuddy、Codex、DSH、豆包工作、通义千问（Qwen Code）、Kimi 在同一任务上少犯错、可复核、能接力地完成研究、工程、设计、办公、写作、数据分析与项目推进。

> 状态：**公共测试候选（v4.1.0-rc.3）**。规则、脚本与本地自测完整；各宿主是否实际加载见下方三级状态表。静态检查、临时目录安装不等于宿主新会话已取回。

## 支持范围与验证状态

状态分三层，互不替代：**文件就位** = 安装规则/入口文件写入且 `--check` 可核；**本次请求实际取回** = 该宿主在安装后**新会话**里实际读到 v4.1.0-rc.3 规则；**实际业务走通** = 在该宿主用真实请求产出成品并留下回执。未测写「未实测」。

| 端（agent id） | 安装方式 / 位置（默认） | 文件就位 | 本次请求实际取回 | 实际业务走通 |
| --- | --- | --- | --- | --- |
| `workbuddy` | 技能目录 `$WORKBUDDY_HOME/skills/engineering-research-protocol`（默认 `~/.workbuddy`）+ 设置页指令 | ✓ 本机安装 v4.1.0-rc.3、`--check` 与设置正文同步 | 未在新会话确认：当前窗口启动于安装前，Skill 工具仍返回启动前加载的旧缓存（非当前候选）；磁盘 `VERSION`/`SKILL.md` 回读为 v4.1.0-rc.3，请新开窗口复核 | 当前真实 WorkBuddy 会话按磁盘 v4.1.0-rc.3 规则完成过一次发布核对并保留工具与成品证据；**新会话自动取回下尚未复验** |
| `codex` | 受管区块 `$CODEX_HOME/AGENTS.md`（默认 `~/.codex/AGENTS.md`） | 安装规则/临时目录测试通过；未写入真实 Codex 配置 | 未实测 | 未实测 |
| `dsh` | 受管区块 `$DSH_HOME/AGENTS.md`（默认 `~/.dsh/AGENTS.md`） | 安装规则/临时目录测试通过；插件启用需宿主核 | 未实测 | 未实测 |
| `doubao` | 技能目录 `$DOUBAO_WORK_SKILLS_DIR/engineering-research-protocol`（必须显式配置） | 接口就绪（安装/缺配置拒绝自测通过；**已放弃真机实测**，只保留接口） | — | — |
| `qwen` | 受管区块 `$QWEN_HOME/QWEN.md`（默认 `~/.qwen/QWEN.md`） | 接口就绪（安装规则/临时目录测试通过；**已放弃真机实测**，只保留接口） | — | — |
| `kimi` | 受管区块 `$KIMI_CODE_HOME/AGENTS.md`（默认 `~/.kimi-code/AGENTS.md`） | 接口就绪（安装规则/临时目录测试通过；**已放弃真机实测**，只保留接口） | — | — |

- 豆包工作的用户 Skills 目录随客户端版本与配置而异，Windows 无公开固定路径：**必须显式给出**，未给出时脚本返回 `UNVERIFIABLE` 并说明，不猜测。
- 说明与依据见 [SOURCES.md](SOURCES.md)；安装与核对详见 [QUICKSTART.md](QUICKSTART.md) 与 [DISTRIBUTION.md](DISTRIBUTION.md)。

## v4.1.0-rc.3 有什么

- **v4.1.0-rc.3 增量修复**：① 修正 WorkBuddy 5.x 桌面版用户级配置路径为 `~/.workbuddy/settings.json`（原默认仅写 `~/.codebuddy/settings.json` 导致桌面版不加载钩子）；② 口头转交通用拦截剔除引号引用段与否定句、防重回执改存 `~/.workbuddy/protocol-state/` 不污染工作目录。以下为 rc.2 起的基础修复：① 专业思维不再只挂文档——`thinking_router.py` + [thinking-playbook](references/thinking-playbook.md) 23 法按需触发并在 self-check/review 强制校验；② 送审前强制 `hidden_audit`（≥4 类攻击向量 + ≥2 对抗异议）并可用 `probe_runner.py` 绑定成品哈希实证；③ 审核退回强制 `pass_test` 正反例与 `resubmit_conditions`/`scope_freeze_ack` 准出承诺，杜绝「达到什么标准才过」不清和挤牙膏；④ 交棒提示词多层兜底（`handoff_delivery.prompt`、角色化提示词、`--check-handoff-reply` 自检、修复 transcript JSONL 解析与用户级 Stop hook）：`python -B -X utf8 scripts/hook_install.py --install` 推荐用 `install.py --targets workbuddy --install-hooks`（自动绑定持久安装目录的 `scripts`；`--check --install-hooks` 缺钩子/错绑定/坏 matcher/脚本缺失返回非零），独立 `hook_install.py` 默认同时合并 `~/.workbuddy/settings.json` 与 `~/.codebuddy/settings.json`（可 `--uninstall` 还原，未改原文件时逐字节恢复）；非合同跨端 `publish --to` 也须带 `handoff_check`。规则台账新增 **Rule-53**、**Rule-54**、**Rule-55**。

- **六端统一注册与安装**：`scripts/protocol_lib/agents.py` 统一登记六端的安装位置、环境变量、别名与协作身份；`install.py --targets` 支持六端与别名，`--list-targets` 查看每端状态。
- **新用户首跑可用**：`workbench.py --archive-root "<根>" init --project <项目>` 显式初始化空白归档根与首个项目；未初始化给出指引，非法名/文件占用/只读/重复领取被拒。
- **协作更稳**：`relay.py` 共同归档接力、`workbench.py` 工作台、`relay_receiver.py` 接收器共用统一端名；接收器持久质量流程与重启恢复有诊断回归（`test_relay_receiver.py`）。
- **更专业的任务规则**：新增 [全任务诊断与专业路线](references/task-router.md)、[写作与表达线](references/writing-line.md)、[数据分析线](references/analysis-line.md)、[公开发行、脱敏与 GitHub 交付](references/public-release.md)；待分流口语请求不获执行权限，必答澄清拒绝「收到/知道了/不知道/随便/未展开指代」；规则台账 **55 条**（M01–M35 + Rule-36–Rule-55），含 Rule-45（首跑）、Rule-46（待分流与澄清）、Rule-47（协作减负）、Rule-48（口语化先问清）、Rule-49（反幻觉）、Rule-50（归档整理）、Rule-51（编程精简门 / Ponytail）、Rule-52（工作区卫生与空间回收）、Rule-53（专业思维按需路由与 thinking 硬门）、Rule-54（送审前隐藏问题狩猎与探针实证）、Rule-55（审核准出判据 pass_test 与交棒提示词硬门）。
- **公共测试包就绪**：`build_import.py` 产出安装 ZIP 与试用 ZIP；`check_public.py` + `check_bundle.py` 把源树、两个 ZIP 内外层、公开说明与 Git 仓库放在一次分发检查里。

## 安装（Python 3.10+，仅用标准库）

在解压后的技能目录（或本仓库根目录）运行：

```bash
# 源门禁
python -B -X utf8 scripts/prepack_check.py --root .

# 先看六端清单与当前探测状态
python -B -X utf8 scripts/install.py --list-targets

# 预览 + 安装 WorkBuddy（其他端按需加入，逗号分隔）
python -B -X utf8 scripts/install.py --targets workbuddy --dry-run
python -B -X utf8 scripts/install.py --targets workbuddy
python -B -X utf8 scripts/install.py --targets workbuddy --check

# 示例：WorkBuddy + Codex + 通义千问 + Kimi；豆包工作单独用 --doubao-skills-dir
python -B -X utf8 scripts/install.py --targets workbuddy,codex,qwen,kimi
python -B -X utf8 scripts/install.py --targets doubao --doubao-skills-dir "<豆包工作用户 Skills 目录>"
```

WorkBuddy 安装完成后，把 [templates/WORKBUDDY.txt](templates/WORKBUDDY.txt) 的正文（不含首行版本标题）贴进设置自定义指令，并**新开一个窗口**核对取回。

## 快速使用（从空白归档到第一张协作票据）

```bash
# 1) 新用户先初始化共同归档根与首个项目（只建目录，不覆盖已有文件；可重复执行）
python -B -X utf8 scripts/workbench.py --archive-root "<本机可写目录>/erp-archive" init --project demo

# 2) 查询状态 / 打开工作台
python -B -X utf8 scripts/workbench.py --archive-root "<本机可写目录>/erp-archive" status
python -B -X utf8 scripts/workbench.py --archive-root "<本机可写目录>/erp-archive" open
```

- 未初始化时 `status/open` 会退出 1 并提示先运行 `init`；项目名只允许小写字母、数字、下划线和连字符。
- 每个协作端各准备一个空的本机工作区目录（不要放在归档根内部），例如 `wb-work` 与 `codex-work`；Agent 以 `task_guard.py --root <工作区> --init <任务ID> --daily` 开工，完成后由工作台/`relay.py publish --to <端>` 发出，再由另一工作区 `claim` 同一票据（详见 [QUICKSTART.md](QUICKSTART.md)）。
- 想加一个新宿主：只改 `scripts/protocol_lib/agents.py` 一处注册表并补自测（见 CONTRIBUTING.md），不要在其他脚本另写名单。

## 验证与已知边界

```bash
python -B -X utf8 scripts/prepack_check.py --root . --release   # 对解包后的发行 ZIP
python -B -X utf8 scripts/check_public.py --root .             # 单树脱敏与仓库就绪
python -B -X utf8 scripts/check_bundle.py --self-test            # 分发组合检查自测
python -B -X utf8 scripts/test_first_run.py --self-test
python -B -X utf8 scripts/test_intent.py --self-test
```

- 本发行包只含可分发技能材料；**不含** `personal/` 私人画像、运行状态、本机用户路径与会话标识。
- 豆包工作 / 通义千问 / Kimi：**按所有者决定放弃真机实测，只保留安装与协作接口**（注册表、受管区块/技能目录位置、`stdin-json` 自定义命令适配器）。接口就绪不等于在对应宿主实测通过；使用 `relay_receiver.py` 时模型与账号由操作者本机配置。
- 发布边界（所有者 2026-12-17 决定）：公共测试版以接口可用为目标；WorkBuddy 新会话取回与 Codex 复审仍按实况记录；豆包/千问/Kimi 不做真机验证。
- WorkBuddy 的实际新会话取回仍需在新窗口按 [QUICKSTART.md](QUICKSTART.md) 再核；本仓库不把旧窗口缓存的规则正文当作 v4.1.0-rc.3 已生效。
- 规则效果随宿主模型、模式与版本变化；发现失效请按 SECURITY.md / CONTRIBUTING.md 反馈。

## 文档

- [QUICKSTART.md](QUICKSTART.md) · 入门、初始化与安装核对
- [USAGE.md](USAGE.md) · 日常项目用法
- [DISTRIBUTION.md](DISTRIBUTION.md) · 发行、升级、恢复与分发组合检查
- [CHANGELOG.md](CHANGELOG.md) · 版本变更
- [CONTRIBUTING.md](CONTRIBUTING.md) · 贡献与本地检查
- [SECURITY.md](SECURITY.md) · 安全与隐私边界
- [SOURCES.md](SOURCES.md) · 公开依据

## 许可

MIT，见 [LICENSE](LICENSE)。
