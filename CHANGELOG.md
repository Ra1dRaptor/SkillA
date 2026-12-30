# 变更记录
## v4.2.0（升版测试发行 · r10-hardening 已签收加固基线正式升版）

- **升版基线与不变性**：以已通过独立审核与所有者正式签收（`DONE`）的 `r10-hardening` 基线（commit `56228b6`、基线安装包 SHA-256 `c513f68f20131c0722f5910155c01e298f9cf54723d83bd73d96b5b6857f8838`）为唯一基线升版至 `4.2.0`；保留已签收协议行为，不修改协议语义、不放松任何门禁、不改写冻结判据。
- **相对 4.1.0-rc.3 初版的核心加固（随本版正式发行）**：
  - 发布准出硬门 `GATE-01` / `GATE-02` / `GATE-03`：结构化发现与静态阻断双路闭环、普通与 closure 预算 SQLite 持久账本（`max_closure_attempts=3`）、宿主状态多维分态与原生来源磁盘复核（`evidence_source` 回读日志/脚本/ZIP/rollout/当前配置摘要）。
  - 当前试验会话绑定与 `UNVERIFIABLE` 三态：跨端卫生守卫状态入口支持 `--session-id` 显式绑定当前试验会话（别名 `--session` / `--trial-session-id`），其它历史会话事件仅作 `historical_observations` 观察；`verified=True` 在自检、发布与 `inspect` 全链路强制核对 `trial_session_id`；已配置未信任/禁用或 `loaded=UNKNOWN` 整体如实报 `UNVERIFIABLE`（否定原因单列），不再混入 `PASS` 或误标 `FAIL`。
  - 原生信任与零 bypass 实测：Codex 钩子信任走官方 `config/batchWrite` RPC 与 `hooks/list` 核对，忽略测试侧车信任文件；无原生信任时实测宿主不执行钩子，授信后零 bypass 触发验证。
  - `HYG-06` 生命周期一致性与并发健壮性：清扫与 `init` 续接共用同进程按路径 `RLock` + 跨进程文件锁的两级生命周期互斥锁；`ended→active` 复活轮换 `generation` 并在提交事务内 CAS 复核 `state`/`ended_at`/`generation`/目录 fileID 后才撤收并写生命周期回执；修复 `msvcrt.locking` 同进程线程不互斥、ctypes 共享 `argtypes` 并发覆盖与原子替换瞬时占用重试。
  - 专业思维、隐藏问题狩猎与审核准出硬门（`Rule-53`–`Rule-55`）：`thinking_router.py` 按需触发与自检/审核 `thinking` 机器校验、`hidden_audit` 对抗探针与异议处置、`pass_test` 正反例与 `resubmit_conditions`/`scope_freeze_ack` 一次找全承诺。
- **验收边界如实声明**：`HYG-06` 按所有者显式批准的替代判据验收（保留 `sweep_stale_hours=24` 即 86400 秒配置，受控时钟核验 86399/86400 秒边界 + 并发续接/清扫一致性测试），**未做真实 24 小时墙钟实测**。豆包工作、通义千问、Kimi 按所有者决定仅保留安装与协作接口（放弃真机实测）；DSH 与 Kimi/Qwen 本版未做新增真机验证。

## v4.1.0-rc.3（本地自检候选 · WorkBuddy 用户级 Hook 路径与防误伤修正）

- **第 2 轮独立审核 9 项阻断同批收口**（版本号保持 `4.1.0-rc.3` 未升格，未对外发布）：
  - R1-02 事务写入每个 settings 前重读目标当前字节，若宿主在两次替换之间保存了新字段则基于最新内容重新合并（不覆盖外部新值），保留常规回滚矩阵；
  - R1-03 区分「原本无文件 / 原 `hooks:null` / 用户整文件干净替换 / 仅改键后重绑」：原本无文件且卸载无用户键时移除新建 settings 文件；重绑不再把含旧 ERP 钩子的中间备份误记为原始基线；用 `baseline_dirty` 记录两次安装间的用户编辑并在卸载语义合并时保留用户 `theme`、用户后加空事件与 `hooks:null` 原形态；
  - R2-02 围栏识别强制行首开始与配对闭合行（兼容 CRLF），行中伪围栏/未闭合块不计交付；
  - R2-03 只从本轮最后一条有正文 assistant 消息回扫收集相邻助手正文块，遇工具/函数边界即停（工具前中途草稿不算终答）；
  - R2-04 正文不可读且宿主显式 `stop_hook_active=true` 重入、且所有回执/计数/回退目录均不可写时做无存储依赖的有界放行（`delivered` 保持 False 并给恢复动作），存储恢复且补全完整围栏提示后正常记 `delivered=true`；
  - R3-01 `thinking.applied[].evidence` 提供时必须为有效文件/行引用并在磁盘实测绑定哈希、保存在返回记录与快照中；self-check 后该证据被改则 publish 拒绝；
  - R4-03 手工实测按规范化文本内容去重（统一 LF/CRLF、空行与空白），同一句只换行尾不计多类，并拒绝非数组类型的 `probe_run_ids`；
  - R4-05 非合同交棒 `verified` 匹配 `completed` 事项时校验证据关联（直接引用完成证据、同内容等价件、显式引用完成证据文件或共享具体数值/事实要点的独立等价证据才放行）；
  - R5-01 叙述型/整体冻结准入条件自动核验并生成与候选证据/成品哈希绑定的逐条件 `condition_receipts`，产物缺要求小节或证据自述缺失时 `self-check` 与 `publish` 双双拒绝；
  - 新增随包回归 `test_r36_rework_gates.py`（19 项真实子进程正反例）并纳入 `prepack --release`。

- **修正用户级 Hook 默认写入路径**：WorkBuddy 桌面版 5.x 主进程将 `CODEBUDDY_CONFIG_DIR` 设为 `~/.workbuddy`，引擎按 `getHomeDir()/settings.json` 读取用户配置；原默认只写 `~/.codebuddy/settings.json` 导致桌面版不触发钩子。`hook_install.py` 默认改为同时合并 `~/.workbuddy/settings.json` 与 `~/.codebuddy/settings.json`（`default_settings_path()` 返回 `~/.workbuddy/settings.json`），显式传 `settings_path` 时行为不变；卸载后若无剩余 hook 则移除空 `hooks` 键以还原原文件结构。
- **generic 口头转交拦截防误伤与目录卫生**：匹配前先剔除围栏代码块与引号引用段，跳过同分句内含否定词（不要/禁止/避免等）的匹配；防重复拦截回执统一写到 `~/.workbuddy/protocol-state/generic-handoff/`（按会话+文本哈希、支持 `ERP_HOOK_STATE_DIR` 覆盖），不再在用户工作目录创建 `.protocol-state`。
- **送审前自猎加固**：`hook_install.py` 默认多文件安装/卸载前先对全部目标做 `_preflight_paths` 预检（任一目标 JSON 损坏则整体拒绝且零落盘）；否定句匹配采用带排除复合词环视的正则（`特别/分别/识别/级别/辨别/性别` 中的 `别` 不算否定，避免真实交棒被漏拦）。
- **测试**：`test_r34_handoff_hooks.py` 扩充至 30 项（含本次用户实测漏拦原文阴性对照、否定句、`特别/分别` 复合词正例、混排真实转交、无目录污染与双默认路径断言）；`hook_install.py --self-test` 新增默认双目录安装/幂等/卸载还原与预检零部分写入用例。

## v4.1.0-rc.2（公共测试候选 · 协作防来回、自审实证与专业思维按需硬门）

- **规则不生效根因修复（交棒提示词）**：原 Stop hook 读取宿主不传的 `last_assistant_message` 导致恒 `None` 放行，且依赖 `TASK_FLOW.json`/`workbench.json`/项目根 cwd 才触发；本机 `~/.codebuddy/settings.json` 未安装。现改为从 `transcript_path` JSONL 提取末条 assistant 正文，支持 `relay-outgoing.json` 定位、`hooks.py` 全 Stop 转发、无 `TASK_FLOW` 拦截与口头转交无代码块拦截；新增 `hook_install.py`（合并进 `~/.codebuddy/settings.json`，仅管理 `--erp-hook` 项、内容哈希备份、`--install/--status/--check/--uninstall`）与 `task_guard.py --check-handoff-reply`；`relay.py` 的 `prompt` 按审核/返工/首送/普通交棒注入精确操作指令并统一返回 `handoff_delivery.prompt`（`required_in_final_reply`）。
- **准出判据硬门（Rule-55）**：`review` 非通过项强制 `pass_test`（`verify_by`/`positive`/`negative` 各≥10字非套话、正反例不同）与非套话 `expected`；退回强制 `scope_freeze_ack=true` 与 `resubmit_conditions` 并写入 `REPAIR_CONTRACT.md`；复审新阻断须附 `escape_note`；语义类阻断 `repairs` 复用冻结失败证据拒绝；非质量合同跨端 `publish --to` 强制 `handoff_check`。
- **自审实证与隐藏问题狩猎（Rule-54）**：`self-check` 强制 `hidden_audit`（≥4 攻击面类别、独立证据、≥2 对抗异议 refuted/fixed、`no_unresolved_defects=true`）+ `thinking`；新增 `probe_runner.py` 真实执行探针并绑定成品 SHA-256 与日志哈希（探针后改成品禁止送审）；提供 `gate_kit.py` 防照抄空骨架。
- **专业思维按需调用（Rule-53）**：新增 `thinking_router.py`（23 法目录 + 阶段基线 + 关键词触发、单次 2–5 法上限）与 `references/thinking-playbook.md` 作战手册，覆盖第一性原理、对抗式审查、PDCA/PDCAR、Ponytail（纳入实现类 self-check 基线）、预尸检、5Whys、MECE、二阶思维、假设证伪、FMEA 等；`prepare` 可带 `thinking`，`self-check`/`review` 强制 `thinking` 机器校验。
- **测试与规则台账**：规则台账 52 → 55 条（Rule-53/54/55）；新增 `test_r34_gates.py`（真实子进程 CLI 46 项硬门正/负断言）、`test_r34_handoff_hooks.py`（25 项 Stop/transcript/安装器断言）、`hook_install.py --self-test` 及单元自测接入 `prepack_check --release`；规则锁与 MANIFEST 重生成。

## v4.1.0-rc.1（公共测试候选 · r33 收敛修复）

- **V-03#360f52ca 正常入口贯通**：`task_guard --submit` 生成的 `IN-*` 原始编号保留并贯通 `--decide/--plan/--report/--review accept` 与工作台；小写别名不可覆盖真实待办；父工作区钩子按有效 `TASK_FLOW` 项目状态识别（目录名可不同于 `task_id`、含续接工作副本），绝对/相对目标转发同一完整 `task_guard --hook`。
- **大清单与严格依赖**：`--decide` 严格绑定当前 PENDING 的 task_id、item_id、目标、验收判据、依赖与显式写集；支持 33 项完整登记，超单波容量时按有效槽位（宿主/项目上限/最多 4 支）自动合法分波，严格控制依赖留在后续波次；每波记录剩余波次与事项；工作台显示当前、已完成与剩余波次。
- **失效贯穿波次链路**：目标、判据、依赖或写集修订后，旧 decision/wave/report/review accept 与引用旧版本的依赖回执全部失效（保留为历史，不可验收或满足新依赖）；撤回仅关闭调度，业务写入须重新 `--decide/--plan`；模型缺证据必须登记 UNKNOWN 并给可执行核验方法。
- **三轮闭环运行时**：稳定 `batch_id`、`batch_round` 与同批历史继承；同批同轮多个关联阻断只增加一次轮次；第 3 轮仍失败进入 CONVERGING，第 4 次普通 `publish --to` 硬拒绝；换票、换 Agent、换模型、改预算、重命名与重打包均不清零；仅绑定当前候选摘要与全部冻结判据的结构化独立结案核验（closure）可进入用户终验，结案失败保留同批与生产工作、不生成普通退回轮次。
- **回归**：新增 `test_r33_entry.py`（真实 CLI 与生成钩子覆盖 IN-*、33 项分波、父工作区路由、PENDING 事实绑定、修订失效、撤回）与 `test_r33_rounds.py`（三轮闭环、第四次硬拒绝、结案正反例、预算修改不清零），接入 `prepack_check --release`。

## v4.1.0-rc.1（公共测试候选 · r31 返工）

- **V-03 父工作区 hook 路由**：`scripts/hooks.py` 按写入目标（绝对路径或相对 event cwd）定位最近子项目，并把完整事件转发给该子项目 `task_guard --hook`；不再只运行 triage。未判定复杂任务 deny→`DISPATCH-DECIDE`，parallel 未 plan deny→`DISPATCH-PLAN`，事实串行与单任务放行。
- **V-03 判定绑定当前任务项指纹**：`dispatch_guard --decide` 保存 PENDING 任务项 ID、目标、验收判据、依赖、写集快照与摘要；`task_guard`、`--decide`、`--plan` 使用前重算。实质修订后旧 decision/wave 失效并要求新 `wave_id`；无实质变化可复用。
- **真实入口回归**：`scripts/test_r31_hooks.py` 通过 WorkBuddy `hooks.py --cli` 生成的真实 hook 命令复验父 cwd + 子项目绝对/相对目标、项目根入口、serial/parallel/单任务与四类指纹修订，共 28 项；已接入 `prepack_check --release`。
- **保留 r29 门禁**：项目根无判定拒写、PARALLEL_GO 单支/省开销/未父审依赖拒绝、模型 UNKNOWN+verify、六态 13/13、浏览器 24/24 保持。

## v4.1.0-rc.1（公共测试候选 · r29 返工）

- **V-02 并发状态由 ledger 推导**：`dispatch_guard.concurrency_view` 区分「已判定待派遣 / 已派遣或运行中 / 等待子 Agent 回报 / 等待父级复核 / 已复核回收 / 已撤回」六态；`--decide` 后尚未 `--plan` 只显示待派遣与下一步，不再误报已回收复核；CLI、工作台 API 与浏览器渲染一致。
- **V-03 正常入口闭环**：`task_guard` 的复杂任务决策与 `PreToolUse` 业务写入门接入 `dispatch_guard` 前置判定：登记多个可验收项但无覆盖判定时拒绝业务写入并要求先 `--decide`；单任务或按事实串行的任务照常执行；`--plan` 拒绝 `PARALLEL_GO` 单支降级、拒绝以 `single_reason`/省 token/积分/额度/时间/费用降级、拒绝依赖未完成父级验收的分支同波派遣；无当前宿主证据的模型名/档位必须登记 UNKNOWN 并给可执行 verify，`unknown=false` 不成立。
- **普通 WorkBuddy Craft 无提示试验**：另见 `reports/R29_*`；用户消息只给业务目标与原始输入，不出现并发/parallel/子 Agent/自动派遣/重叠/Rule-37 提示，也不先要求编测试脚本。
- **IN-3 公开材料与规则台账一致**：README、发布说明与当前变更统一声明 **52 条**、截至 **Rule-52**；`check_release_alignment.py` 校验 README 规则条数/最新规则编号与 `templates/rule-register.json` 一致并带负例。

## v4.1.0-rc.1（公共测试候选 · r27 返工）

- **复杂任务前置并发判定（Rule-37 / 行为准则 §6 / 入口）**：`SKILL.md`、`references/multi-agent.md`（B0）、`references/model-capability.md`（§7）、`templates/entry-policy.json` 与同源入口模板、Rule-37 与 M06/M18 更新。常规入口先拆验收项/依赖/写集并核宿主子 Agent 工具、授权、槽位与模型凭据（`dispatch_guard.py --decide`）；≥2 个独立互斥项且宿主可用/已授权/有槽位时必须自动并发（无需用户提醒，上限 min(宿主槽位,项目上限,4)），父级统一复核合入；仅单任务/严格依赖/写冲突/未授权/宿主不可用/槽位满可按对应 reason_code+evidence 串行；以节省 token/积分/额度/时间/费用的理由直接拒绝；模型名称/档位未知登记 UNKNOWN 并写核验方法，自称最高档须有宿主凭据。用户订阅与额度偏好仅存本机 `personal/PROFILE-LOCAL.md`，公共包不含私人偏好。
- **机器门与界面**：`dispatch_guard.py` schema 2（`decisions / waves / observations`）；`--decide` 前置判定门；`--plan` 强制先判定、分支写集/判据与判定一致、槽位 cap 与写集互斥；`--observe` 要求 `host` + `tool_call_id`、拒绝缺字段/重复调用凭据/错宿主/越界写/超额并持久化窗口；`--status` 与 `concurrency_view` 供工作台/HANDOFF；工作台新增「并发判定与子 Agent 窗口」面板，`HANDOFF.md` 新增对应节（判定、模型凭据、波次上限、开始/结束、写集、回收、父复核、下一步）；缺宿主事件标 UNVERIFIABLE。`test_dispatch` 78/78 覆盖 3 独立项并行、冲突写集、严格依赖、宿主不可用、未授权、槽位满、无理由串行、省开销理由、缺模型核验、自称最高档无凭据、超槽、伪造事件等正反例。
- **真实 WorkBuddy Craft 现场试验**：3 个独立且写集互斥的工作，任务文本不含并发提示；WorkBuddy 会话用 Agent 工具并行启动 3 个后台子 Agent，记录真实开始/结束时间、tool_call_id、隔离写集、父级逐支复核与合入、实际模型凭据（tier UNKNOWN + 核验方法）；证据见 `reports/R27_*`。

## v4.1.0-rc.1（公共测试候选 · r26 返工）

- **提交前自审门加固（owner r26）**：`quality.self_check` 增记工作区全量文件摘要 `workspace`；`quality.candidate`/`relay.publish` 在自审后工作区任何文件新增/修改/删除时直接拒绝提交，必须重新 `self-check` 全部判据通过才放行；`test_quality` 增加自审后新增文件的拒绝用例；`references/quality-delivery.md` 增「提交前自审门（硬约束）」，Rule-39 同步。
- **工作区卫生（桌面不落临时物）**：`SKILL.md`/`references/workspace-hygiene.md` 明确临时/构建/探针目录只放工作区 `.scratch/` 或系统临时目录，不得在桌面等用户目录根创建；已落桌面的 agent 临时目录按 L1 可逆归档到项目 `90_archive/`，留 `MANIFEST.json`（逐文件 SHA-256）与 `RESTORE.md`；Rule-52 同步。r25 票据已 hold 并以 r26 替换，不改变冻结目标与判据。
- **交接读写稳定性**：`state.atomic_file` 在 Windows 并发读取时对 `os.replace` 的瞬时 `PermissionError` 重试（最高约 10s 封顶退避）；`test_relay_receiver` 的 hang 心跳夹具窗口放宽（12s/15s/25s），避免高负载下把正常接收器误判为失败。

## v4.1.0-rc.1（公共测试候选 · r24 返工）

- **完整再送审契约**：`protocol_lib/repair_gate.py` + `quality.review/self_check/candidate` + `relay.review/return_to_producer`：子问题 ID、原失败入口/冻结实测/预期、字段类机械复验、同件多缺陷不可互相替代；HANDOFF 与快照写 `REPAIR_CONTRACT.md`；原样/无关/漏项/假证据被拒。
- **分次澄清与角色一致性**：无合同可从 relay 分次累计答复（`ROLE_ROUTING_PARTIAL`），ACK/拒绝不算答复；既有合同追加澄清保持 WAIT；`role_routing` 与合同岗位冲突拒绝；`owner` 默认终验用户；工作台显示六角色/selection/当前会话模型或未知。
- **Git 与发行件一致**：`check_bundle` 将 RC tag 解引用到候选 commit 并逐 Blob 对照安装 ZIP；错 tag 负例 FAIL；附 Git bundle 与 40 位 commit 复算记录。
- **Skill 头部同源**：通用 `SKILL.md` 只用 Agent Skills 参考验证器允许的顶层字段（显示名/双语/版本/作者入 `metadata`）；`scripts/skill_market.py` 从同一正文生成 WorkBuddy 市场版 `templates/skill-market/SKILL.md` 并校验 8 字段/版本/正文摘要；缺 author、非白名单字段、改正文、错版本均失败。
- **版本/六端对齐**：公开入口与说明只写当前 v4.1.0-rc.1、六端齐全；`check_release_alignment.py` 检查与负例；合同目标/判据/范围文本修订经 `change_source` 记录。
- **工作区整理（Rule-52 / IN-4）重写**：计划/批准绑定与 plan_id 完整性；junction/reparse 剪枝与路径组件拒绝；硬链接按文件 ID 合并；逻辑/分配字节与安全释放上下界；已验证备份只在同摘要时恢复；事务 pending 意图/续跑/幂等；任务索引/分组排行/超 50 条完整索引；`test_workspace_organizer` 12 组（含真实小文件与 5 任务 20 GiB 模拟）。
- `check_bundle` 自测新增错 tag 负例；`check_public` 拆为 `skill-frontmatter` + `market-metadata` 同源校验；`test_repair_gate` 新自测。

## v4.1.0-rc.1（公共测试候选 · r22 返工）

- **IN-4 / Rule-52 工作区卫生、产出契约与空间回收**：`scripts/workspace_organizer.py`（inventory/plan/apply/restore/verify/space-report）；`references/workspace-hygiene.md`；`scripts/test_workspace_organizer.py` 17 项（5 任务 20GB 样例）；L0/L1/L2/L3；保护 active/交付物/证据/Git tracked/敏感/用户保留/唯一源；SHA-256 重复分组；年龄不作为唯一判据；默认不删除。
- **动态角色端到端澄清门**：quality.prepare 拒绝建合同、relay 拒绝发布/接力、task_guard WAIT、workbench 等待用户答复；答复收齐才冻结角色；`scripts/test_clarification_gate.py` 10 项。
- **工作台动态角色显示**：roleRoutingPanel 显示 当前 Agent/角色、producer/reviewer/coordinator/specialists/receiver/owner、selection_mode/selection_reason、当前模型/能力证据。
- **Git 与发行件一致**：干净仓库含 dynamic-roles.md/role_routing.py/test_role_routing.py（+ workspace_organizer/test_clarification_gate）；check_bundle 默认环境 6/6。
- **归档机器字段**：当前计划/self-check binding/HANDOFF 只绑 v4.1.0-rc.1 三件；v4.0.0 仅历史。
- 规则台账 52 条（新增 Rule-52）；machine 23 / human 16 / host 13。

## v4.1.0-rc.1（公共测试候选 · r20 返工）

- **动态角色自动判定**：`protocol_lib/role_routing.py`（SINGLE_AGENT / producer / reviewer / coordinator / specialists / receiver / owner；保存 selection_mode/selection_reason/role_evidence/clarification_ids）；不按 Agent 名称固定分工；`references/dynamic-roles.md`；`scripts/test_role_routing.py` 14 项。
- **统一预算门语义**：SKILL / quality-delivery / many-hands-off / 入口模板 / 运行时同一语义（无实质变化禁止重复送审；真实修复+新证据可在原授权内继续；预算不是用户审批门）。
- **Rule-49/50/51 三层拆分**：mode=human + verification_parts（machine 只核结构/哈希/依赖/diff/调用方测试/显式安全条件；语义/抽象/授权/平台归 human/host）；test_round4 新增 rule-layer 正反例。
- **发行入口统一 v4.1.0-rc.1**：DISTRIBUTION/QUICKSTART/USAGE/multi-agent/public-release 旧 v4.0.0 入口全部改到 v4.1.0-rc.1；发布说明去掉摘要/文件名多余 s。
- **发行门禁稳定**：`check_bundle` git 子进程加 `core.longpaths=true`（深路径默认环境 6/6）；`test_relay_receiver` 持久接收器超时放宽到 90s/110s 且超时输出 phase 轨迹（不再假失败）。
- 版本号仍为 `4.1.0-rc.1`；不覆盖 GitHub 既有 v4.0.0 tag。

## v4.1.0-rc.1（公共测试候选 · r18）

- **Rule-49 反幻觉测试直调真检查器**：`accept.check_claims_sourced` 缺失即失败；补齐虚构 URL / 无来源主张 / 重复来源根反例；结构 PASS ≠ 事实已核验。
- **归档校验修复 false green**：`check_hygiene` 的 WARN/UNVERIFIABLE 不再映射 PASS（REVIEW/UNVERIFIABLE），JSON 状态与退出码一致；`check_archive --no-recursive` 未递归时判「无法判定」；MANIFEST/SHA256 唯一格式与文档统一。
- **普适性收窄**：AH/DOC/FO 按风险/语言/体裁/隐私/授权分 machine/human/host；FO 盘点不默认写全文、不强制每 10 个文件暂停。
- **Rule-51 编程精简门（Ponytail）**：`references/coding-minimality.md` CM1–CM5，挂入 engineering-line E4 代码质量门；不以行数减少代替验收。
- **预算门语义修正**：达到评审轮次上限后，真实修复+新证据可继续送同一审核端（不再要用户批准）；无变化重复送审仍被拦；只有真实用户决定/授权/关键输入缺失才等待用户。
- **模型角色适配**：`role_fit.view` 增加 `next_steps`（能力未知给补核方法；审核端偏弱给任务级警示）。
- **工作台全任务状态**：新增 `task_state` / `task_complete`，生产 100% 且仍有审核阻断时显示「独立审核中（生产 100% 不代表全任务完成）」。
- **Skill Market 元数据**：`SKILL.md` 增 `display_name/display_name_en/description_en/description_zh/version/author`；`check_public` 增 `market-metadata` 检查与缺字段负例；作者字段需所有者确认。
- 规则台账 51 条（新增 Rule-51）；`test_round4` 44/44；`prepack_check --release` 硬门禁。
- 版本号升 `4.1.0-rc.1`；**不覆盖 GitHub 既有 v4.0.0 tag**（v4.1.0-rc.1 新 tag 由所有者授权后推送）。


## v4.0.0（第 4 修订，2026-12-17）

第 3 版独立复审三项阻断修复：

- **手动接力（P1-02B）**：`relay.py prompt` 与 `inspect`/工作台同源输出当前票据可复制指令；`task_guard.py` Stop 钩子在 OFFERED 且未配置就绪接收器时核对 `last_assistant_message`，漏附指令拦截并给出同票据文本，送达记 `handoff-receipts/`。新增 `scripts/hooks.py` 工作区级包装器，解决 Craft 在父工作区打开、项目在子目录时项目钩子不触发的问题。
- **工作台三栏（P1-02C）**：生产待办 / 独立审核 / 最终验收分开展示；返工未领取显示"待返工"、清空百分比与估算并投影重开项；首屏显示当前版次、处理方与用户是否需操作。
- **意图转入与澄清（P1-03A/B）**：待分流输入可在同一事件用 `--plan-for` 转为可执行待办（单/多项，检查器同步接受）；仅待分流且无其他开放项时写业务文件被 PreToolUse 拦截；组合确认语（收到，谢谢 / 好的，明白了 / 收到收到等）不再关闭必答问题。
- **无进展复审（P1-03D）**：业务成品摘要与执行证据摘要分开；同一缺陷仅刷新日志时自检被拒，复审无变化重复发现进入 `diagnose` 阶段留在当前生产端诊断，不再自动退回往返。
- **实质进展硬拦截（A 案）**：`relay.publish` 返工轮要求 `completed` 至少一条且证据文件可核；与上一轮相同或无新凭据时拒绝送审；入口模板/SKILL/交付细则补"一次做到位、一次退回、少人工接力"话术。
- 规则台账 46 → 47 条（新增 Rule-47 机器检查，`test_round4.py` 10/10），走查卡 W33。

## v4.0.0 — 2026-12-16（公共测试候选）

### 新增

- **六端统一注册表**：新增 `scripts/protocol_lib/agents.py`，集中登记 WorkBuddy、Codex、DSH、豆包工作、通义千问（Qwen Code）、Kimi 的标签、别名、安装方式、环境变量与入口路径。
- **三端安装支持**：`install.py --targets` 新增 `doubao`、`qwen`、`kimi` 及别名；新增 `--doubao-skills-dir` 与 `--list-targets`；豆包路径未配置时显式返回 `UNVERIFIABLE`。
- **协作端扩展**：`relay_receiver.py`、`workbench.py` 与工作台前端改为使用统一注册表，支持六端中文标签与接收端目录。
- **专业规则线**：
  - `references/task-router.md`：TR1–TR6 全任务五问诊断、八类任务路线与专业操作六步。
  - `references/writing-line.md`：W1–W5 写作与表达。
  - `references/analysis-line.md`：A1–A5 数据分析与因果边界。
  - `references/public-release.md`：PR1–PR5 公开发行、脱敏与 GitHub 交付。
- **规则台账与机器检查**：新增 Rule-42（`test_agents.py`）、Rule-43（`check_public.py`）、Rule-44（`test_router.py`）、Rule-45（`test_first_run.py`）、Rule-46（`test_intent.py`）；规则台账 41 → 46 条（machine 20）。
- **公共仓库就绪**：新增 `CHANGELOG.md`、`CONTRIBUTING.md`、`SECURITY.md`、`.gitignore`、`.github/workflows/ci.yml`；README 重写为 v4 公共测试导览与三层验证状态表。
- **更新 `QUICKSTART.md` / `DISTRIBUTION.md` / `SOURCES.md`** 覆盖六端与公开依据。

### 返工修订（2026-12-17，独立复审响应）

- **首次启动初始化**：`workbench.py init --project <项目>` 显式创建共同归档根与首个项目（`projects/<项目>/{handoffs,tasks}`），不覆盖已有文件；未初始化 `status/open` 退出 1 并提示 `init` 命令；非法名、大小写别名、文件占用与只读目录被拒。
- **待分流不再放行**：`task_guard` 把未消解的口语/指代 `triage` 输入隔离出 `ready`，仅返回 `WAIT/triage` 并提示先核语境、整理成品判据或集中澄清；独立已授权任务仍可继续。
- **澄清答复需实质**：`quality.clarify` 拒绝确认/寒暄/不知道/推回/未展开指代答复并保留原待答状态；已接受的部分答案不受影响；来源需可定位；算法与测试见 `test_intent.py`（16 组）。
- **规则表述修订**：`task-router.md` 移除固定代码提问与无依据的「≤1 分钟」，加入待分流/回话分类/指代解析/可逆默认委托与八类任务专业验收；`capability-adapt.md` 去除对所有任务的固定开场问题。
- **公开材料分开与整体检查**：公开发行说明与本机交接材料拆分；新增 `scripts/check_bundle.py` 联合检查源树、安装 ZIP、试用 ZIP 外层/内嵌、公开说明与 Git 仓库，查绝对路径、凭据、会话 UUID、私有文件、摘要一致性与 Git=ZIP 逐字节一致。
- **验证状态如实化**：README 用「文件就位 / 本次请求实际取回 / 实际业务走通」三列，不再把旧窗口或静态安装写成宿主实测；WorkBuddy 新会话取回仍待窗口复核。
- **接收器自测稳定性**：质量流程持久接收器等待窗口放宽到 45s 并新增票据/领取状态/子进程退出/输出尾部诊断；断言失败时输出当前修订与接收端状态。
- **首测输出**：工作台首跑、待分流与澄清反例、分发组合检查均由独立自测覆盖并纳入 `prepack_check --release` 自测清单。

### 变更

- `SKILL.md` 升级至 v4.0.0：新增 §23 全任务专业路线、§24 公开发行与 GitHub 分发；§14 补充六端安装与统一注册表；入口模板同步重新生成。
- 工作台 agent 标签由服务端下发，前端默认映射覆盖六端。
- `rule_lock.py` 基线范围纳入新增公开文档与工作流文件，发行 ZIP 同样带公开文档。

### 兼容与升级

- `install.py --targets workbuddy,codex,dsh` 的旧调用保持可用；仍在旧路径的安装可直接覆盖升级。
- 旧版 `relay` 任务、工作台记录与规则台账 schema 保持兼容；未登录的宿主状态照旧显示「未知 / 未核」。
- 豆包工作、通义千问、Kimi 为本次新增支持，**真实宿主加载与自动领取尚未在这些运行时上现场实测**；已通过统一注册表自测、临时目录安装/对账与配置缺失负例。

## v3.10.0 — 2026-12-16

上一基线：集中澄清、生产自检、独立审核一次汇总、内部返工与终验；工作台协作与两级验收。详见 v3.10.0 归档交接报告。
- **轮次预算与收敛（A+B 案，第 4 修订补丁）**：`business_signature` 收窄为仅成品（artifacts）字节，日志不再算业务进展；`prepare` 支持 `round_budget`（默认 3）；`review` 达上限仍有阻断进入 `escalate`，`publish` 拒绝继续自动送审；入口模板/交付细则写明轮次预算与"到上限请用户裁定"。
