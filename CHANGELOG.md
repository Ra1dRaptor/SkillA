# 变更记录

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
