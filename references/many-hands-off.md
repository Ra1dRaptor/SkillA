# 少来回：协作防来回倒的硬规则（MH1–MH4）

> 适用：任何跨端/跨模型协作（生产端 ⊕ 独立审核端，或用户终验）。目标是**在尽可能少的来回内把事做成**：不反复倒手、不无限返工、不让用户当搬运工。
> 配套：quality-delivery（流程）、self-check-gates（自检）、clarify-first（口语化先问清）。

## MH1 一次受理，判据冻结

- 受理时一次把最终目标、全部待办 ID、全部验收判据与交付类型冻结在 `relay.py prepare`；后续只按同一任务修订，不零碎追加。
- 判据写明**可观察的通过条件**（看到什么算对），而不是「做好」「优化一下」。
- 未冻结的判据不能反复追加；发现新要求走正常派单修订并记录来源，旧证据保留。

## MH2 生产端：一次做到位，半成品不送审

- `self-check` 先按**全部冻结判据**逐项实做并绑定证据（id + observed + evidence），再 `publish --to`。
- 不交半成品让审核端替你找问题；一次只修一个点、留一堆同类问题，视为未完成准备。
- 返工轮 `completed` 必须列出本轮可核的新变化（item + evidence）；业务成品与上一轮相同且无新凭据的送审会被拒绝。
- 同缺陷无业务变化时**留在生产端诊断**（`self-check` 附新的 `diagnosis.cause/changed/next`），不要换个人再来回。

## MH3 审核端：一次给全，批量退回

- 一次 `review` 覆盖**全部冻结判据**，逐条给 pass / fail / unverifiable；首轮尽量把问题找全。
- 所有查实的阻断项**一次退回**（整批发回原生产端，重开受影响待办与依赖），不要挤牙膏式分多轮才说。
- 某个判据有多项问题时，把观察与对应修复步骤写在同一条里。
- 未变项可沿用旧通过结果并标 `reused_from_revision`；`fail/unverifiable` 永不因 `defer` 放行。

## MH4 同类或同批阻断最多三轮

### 合并与计数

- 以同一任务与原验收契约为范围。记录稳定阻断编号、受影响入口、失效的验收条件及判定依据。相同根因、同一验收行为的不同失效路径和同批有依赖的阻断合并追踪。审核端负责说明拆分或合并依据。
- 从首次正式指出阻断的独立审核起计第 1 轮。同一候选的一次有效审核对同批最多计 1 轮，覆盖多个阻断仍合并提交。读盘、领取、拒绝的提交、重复回执、自动接力和本地排错均不增加轮次。
- 同批补入的相关失败继承既有轮次，有证据关闭的项保留历史。改名、换票、换模型、换角色、重启、更新文件摘要、改任务标签或提高 `round_budget` 都不能重置旧批次。具备独立授权和可分开验收的新范围可单独登记，并保留原批次阻断。
- 整体 `round_budget.max_review_rounds` 默认 2，用于规划人工协作。三轮是每组关联阻断的常规闭环硬上限。已有任务从有效独立审核历史恢复计数，去重并保留原票据。

### 每轮必须交付的结果

| 轮次 | 执行与验收 |
|---|---|
| 第 1 轮 | 审核端按全部冻结判据一次找全，给完整再送审契约。逐项写明原失败入口、实测、预期、正反例、受影响调用方或下游和复验命令。生产端一次修完同批已知项并做全量自检。 |
| 第 2 轮 | 审核端对照原入口和受影响依赖独立复验。仍失败时，保留所有通过证据。先在同一任务内联合诊断，确定根因、修复边界和完整回归，再进入第 3 轮。 |
| 第 3 轮 | 在共享的完整验收矩阵上集中修复、全量自检与独立复核。每条已知阻断均须取得当前候选的通过证据。仍有阻断时保留失败状态、尚缺证据和负责人，进入收敛诊断。 |

### 达到上限后的处理

- 阻止同批的第四次常规 `publish --to` 及重复退回接力。已有授权内继续诊断、修复、补证和自动核验。优先复用共同归档和已授权的执行或核验能力，统一给用户真实状态。
- 收敛后在同一任务办理结案核验，通过凭据应绑定当前候选、全量冻结判据和独立审核身份。结案核验走原任务内的收敛流程，禁止借此重新启动普通往返或把失败标成通过。只有独立通过后才进入用户终验。
- 无实质业务变化禁止重复送审。新证据要能复算原入口；换行、改名、重打包、刷新日志和自报结论不算进展。原授权内可以继续，只有真实用户决定、授权或关键输入缺失时才请求用户。预算不是用户审批门。
- 稳定归组需要审核端的工程判断。机器核实编号、历史回执、去重、轮次、全量修复证据、门禁状态和签收绑定。

## 产出一道协作的最短路径

1. 首端受理：`prepare`（目标 + 全部判据 + 分工 + 交付类型 + 预算）。
2. 生产：`self-check`（全部判据逐项实做）→ `publish --to`。
3. 审核：一次 `review`（全部判据 + 全部阻断批量退回）。
4. 返工：一次修全 → `self-check` → `publish --to`。
5. 审核通过 → `publish --review` 送用户终验；退回按原任务修订后复验再送。

> 正常路径为初审与一轮综合复审。第 2 轮仍未通过时，先集中定位并消除同批根因，再进行第 3 轮。

## MH5 下次送审准入标准与隐藏问题狩猎（v4.1.0-rc.2 运行时硬门，Rule-53–55）

### 生产端：self-check 不是勾选，是送审前最后一道攻击演练
- `self-check` 请求除全量 `checks` 与修复回执 `repairs` 外，顶层必须带：
  - `thinking`：先运行 `python scripts/thinking_router.py --stage self_check --task "<目标与改动>"` 获取必需方法（实现类含对抗式审查、预尸检、边界等价类与 Ponytail），逐条写 `id/trigger/finding/decision_change`；缺必需 ID、写「已思考」「符合预期」或复制同一句话会被拒。
  - `hidden_audit`：自审完还要主动找「自己没想到的隐藏问题」：
    - `probes` 至少 4 个不同攻击面类别（`boundary`、`failure_recovery`、`state_concurrency`、`compat_caller`、`security_scope`、`integration_flow`、`regression_side_effect`；方案类文档用 `ambiguity` 等文档类别）。
    - 推荐 `probe_run` 模式：先 `python scripts/probe_runner.py run --workspace <工作区> --spec <spec.json>` 真实执行探针命令，再把 `probe_run_id` 和每项 `id + hypothesis` 写进 `hidden_audit`。机器核验：探针 ok=true、日志哈希未变、探针时的成品 SHA-256 与当前磁盘完全一致（自审后又改文件，旧探针作废）。
    - 也可用 `manual_files` 模式：每项写具体 `hypothesis`（≥12字且互不重复）、`method`、`evidence`（真实文件或 `file#L行号`，不可全部指向同一内容）、`observed`、`outcome`（clean/fixed）。
    - `adversarial_objections` ≥2 条最强对抗异议，`disposition` 只能是 `refuted` 或 `fixed`（不能用「不重要」放过疑点），附 `reason` 与 `evidence`。
    - `no_unresolved_defects: true`：有已知未修缺陷禁止送审。
- `publish --to` 会在发布时重算 `thinking` 与 `hidden_audit` 证据/探针成品哈希，任何改动都拒绝；`self-check` 通过后到 `publish` 之间不要改工作区文件。

### 审核端：把「达到什么详细标准才能下次送审」写死到机器判据
- `review` 请求顶层必须带 `thinking`（stage=review，用 `thinking_router.py --stage review` 查询）。
- 每条 `fail`/`unverifiable` 除原有字段外必须带 `pass_test`：
  - `verify_by`（≥10字）：用什么命令/脚本/入口复验；
  - `positive`（≥10字）：正例看到什么算过（具体数值、字段、退出码）；
  - `negative`（≥10字）：反例出现什么必须拒；`positive` 不能等于 `negative`，三者都不接受「符合预期」「修好即可」。
- 有阻断退回时还必须给 `scope_freeze_ack: true` 与 `resubmit_conditions`（至少 1 条 ≥10 字的整体准入条件字符串）。机器自动合并生成 `REPAIR_CONTRACT.md` 的「下次送审准入标准」。
- `scope_freeze_ack` 是硬承诺：生产端满足全部准入条件且未引入新回归即应判 pass；审核端不得在无新证据时追加未冻结主观偏好。复审（第 2 轮起）新出现的阻断必须附 `escape_note`（`kind_reason` ∈ `repair_regression`/`prior_untestable_now_verified`/`frozen_criterion_missed_initially` 与 `why_missed`），不阻止真实缺陷上报，但把漏检原因摊开记录。
- 非字段类（`semantic`）阻断的 `repairs` 回执若引用与审核冻结失败证据完全相同的文件与内容，会被判「未重新实测」拒绝。

### 交棒提示词：从「规则提醒」升级为多层拦截
- `publish`（OFFERED）与退回返回 JSON 均带 `handoff_delivery.prompt`（与 `prompt`、工作台 `handoff_block` 完全一致），并按接收角色内嵌 `thinking_router`、自审/准出判据命令说明。
- 人工接力最终回复末尾必须原样附该 prompt 完整代码块；发送前可运行 `python scripts/task_guard.py --root <工作区> --check-handoff-reply <终答草稿.txt>`（`delivered=true` 退出码 0，否则 1）。
- WorkBuddy 用户级 Stop 门禁：推荐运行 `python -B -X utf8 scripts/install.py --targets workbuddy --install-hooks`（自动绑定持久安装目录 `scripts`），并用 `--check --install-hooks` 核验（缺项/错绑定/matcher 不符/脚本缺失非零退出）。也可在**持久安装目录**运行 `python scripts/hook_install.py --install`（若从解包树运行必须加 `--scripts-dir "<持久目录>/scripts"`），默认同时合并 `~/.workbuddy/settings.json` 与 `~/.codebuddy/settings.json`，也可 `--settings <路径>` 指定单一文件（只管理含 `--erp-hook` 的项、自动按内容哈希备份、可 `--uninstall` 还原）。Stop 事件从 `transcript_path`（JSONL）提取最后一条 assistant 正文（不再依赖宿主不提供的 `last_assistant_message`），没有 `TASK_FLOW.json` 的普通任务窗与无 `workbench.json` 的工作区也能拦截漏贴提示词与「口头让转交但不给代码块」；同一文本在 `stop_hook_active` 续跑链中不无限重拦。Codex/DSH 等无该 hook 的端由 `relay.py` 返回的 `handoff_delivery` 与协议正文约束。

补充（v4.1.0-rc.3）：无质量票据的纯文本「口头让转交但不给代码块」拦截，会先剔除围栏代码块与引号内引用段（如 `“…复制给…”`），并跳过同分句内带「不要/禁止/避免/无需」等否定前缀的匹配，避免讨论措辞规范时误伤；防重复回执写到 `~/.workbuddy/protocol-state/generic-handoff/`（可用 `ERP_HOOK_STATE_DIR` 覆盖），不再往当前工作目录新建 `.protocol-state`。

### 跨端提示词严格围栏与本轮回执边界
- 对真实 `OFFERED` 票据的 `Stop` 门禁：只有终答中至少一个 ` ``` ` 围栏代码块正文与当前票据完整 `handoff_block`（即 `handoff_delivery.prompt`）规范化相等，才登记 `delivered=true`；纯领取命令行、无围栏散落字段、旧票、部分文本一律不算交付。`task_guard.py --check-handoff-reply` 与 Stop 用同一判定。
- 从 `transcript_path` 读取正文时只取**最新一条真实 user 消息之后**的本轮 assistant 文本（若仅有 assistant 消息则取最后一条）；上一轮完整提示不能充当本轮送达。同一未交付票据/同一 generic 会话设有限重入次数上界，状态目录不可写时回退临时目录计数，防重放行永不写 `delivered=true`。
