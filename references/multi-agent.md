# 多端协作与 Rule-37 复杂任务前置并发判定

## 支持端与统一注册表（v4.1.0-rc.1）

- 目前登记的端：`workbuddy`（WorkBuddy）、`codex`（Codex）、`dsh`（DSH）、`doubao`（豆包工作）、`qwen`（通义千问 / Qwen Code）、`kimi`（Kimi / Kimi Code CLI）。别名为 `wb`、`doubao-work`、`qwen-code`、`kimi-code`、`moonshot` 等。
- 所有端的标签、安装方式、环境变量与默认路径集中在 `scripts/protocol_lib/agents.py`；安装器、工作台、接收器和测试只读这一处。**禁止在其他脚本或前端复制第二份端名单**，否则会出现一端可领、另一端被拒的错配。
- 安装形态：`workbuddy` 与 `doubao` 是技能目录（后者必须显式给出已存在的用户 Skills 目录）；`codex`、`dsh`、`qwen`、`kimi` 是受管指令区块（`AGENTS.md` 或 `QWEN.md`）。默认共享 WorkBuddy 的持久技能目录作为正文来源；只装受管端时各端自行落盘 `skills/engineering-research-protocol/`。
- 协作身份沿用同一 id。自动接收器对 `codex`/`workbuddy` 有内置适配器；`dsh`、`doubao`、`qwen`、`kimi` 使用 `--adapter stdin-json` 搭配操作者已核实的本机命令，模型、账号与权限由该命令决定；没有可核回执时如实记「人工领取 / 未知」，不得声称自动接力完成。
- 新增宿主：只改 `agents.py` 注册表与 `test_agents.py` 自测，不再改多个文件；真实宿主加载留待对应运行环境实测并由使用者记录。

## B0 常规入口的前置并发判定（r27 起为硬前置）

所有复杂任务在常规入口按固定顺序决策，不等待用户提醒「请并发」：

1. **拆解**：把本轮交付拆成验收项 `items`，逐项写可测判据 `criterion`、写集 `writes`（只读给 `[]`）和严格依赖 `depends_on`。
2. **核当前条件**：记录当前宿主子 Agent 工具（`host.platform / subagent_tool / available / max_slots / evidence`）、并发授权（`authorization.parallel / source / evidence`）、当前占用与空闲槽位，以及模型凭据（`model.name / tier / evidence / verify`）。
3. **判定并登记**：运行 `python scripts/dispatch_guard.py --root <项目> --decide <判定.json>`。至少两个独立（无未解依赖）、可验收且写集互斥的子项，同时宿主工具可用、已授权、至少 2 个空闲槽位时，**必须** `decision=parallel`；父级无需用户提醒即派发并发子 Agent（最多 `min(host.max_slots, 项目 limit, 4)` 支），并继续独立事项。
4. **串行仅限六种事实**，且 `reason_code` 与实际事实一致、`reason` 写真实理由、`evidence` 给可核事实或文件：
   `single_task`（只有一个可独立验收子任务）、`hard_dependency`（子项严格依赖）、`write_conflict`（写集冲突只能一个写入者）、`unauthorized`（未获并发授权）、`host_unavailable`（宿主无子 Agent 工具）、`slots_full`（槽位已满或不足）。宿主可用、已授权、槽位足够且存在独立互斥子项时，任何理由的串行都会被机器门拒绝。
5. **禁止以省开销为理由**：不得以节省 token、积分、额度、时间或费用为理由串行或缩减必要查证、实现、反例、测试、审核与模型能力；机器门对这类用词直接拒绝。

`--decide` 判定 JSON 示例：

```json
{
  "task_id": "demo", "wave_id": "day1", "parent": "owner",
  "items": [
    {"id":"a", "criterion":"按原始报价单列币种与单价", "writes":["out/a.md"], "depends_on":[]},
    {"id":"b", "criterion":"回报原货期天数", "writes":[], "depends_on":[]}
  ],
  "host": {"platform":"WorkBuddy Craft", "subagent_tool":"Agent", "available":true, "max_slots":4,
           "evidence":["本会话工具清单含 Agent 子代理工具（run_in_background 可用）"]},
  "authorization": {"parallel":true, "source":"任务授权允许在本机并行子任务", "evidence":["本轮任务说明"]},
  "model": {"name":"<当前会话实际模型>", "tier":"<宿主回显档位或 UNKNOWN>", "evidence":["宿主模型/会话凭据"],
            "verify":"档位不可见时在宿主模型选择器核对并截图/记录"},
  "decision":"parallel", "evidence":["TASK_FLOW.json"]
}
```

- 模型凭据必须来自宿主当前可见证据；名称或档位任一项无证据时，必须把 `name` 与 `tier` 都登记为 `UNKNOWN` 并给 `verify` 实际核验方法；不得保留具体档位或写 `unknown=false`，声称「最高档」必须附证据，不能自报。
- 公共规则只写通用要求（「使用当前用户获准的最高适用能力」）；**用户的订阅档位、积分额度与个人并发偏好属于本机画像**（`personal/PROFILE-LOCAL.md`），不写入公共规则、示例、发行包或团队模板。
- 判定结果、模型凭据、后续波次、窗口、事件与父复核由工作台和 HANDOFF 呈现；无记录时工作台标「尚无前置并发判定」。
- **r29 机器入口闭环**：`task_guard` 普通入口和 `PreToolUse` 对登记多个可验收项的复杂任务检查覆盖判定；没有 `--decide` 时普通入口先指向 `DISPATCH-DECIDE`、业务写入返回 deny，轻量单任务和按事实串行判定放行。`--plan` 在 `PARALLEL_GO` 下至少派两支；拒绝 `single_reason`/省 token/积分/额度/时间/费用降级、拒绝依赖尚未经父级复核验收的分支进入当前波次。
- **并发状态六态**：工作台/API/CLI 统一由 ledger 的 decisions/waves/reports/review 推导「已判定待派遣 / 已派遣或运行中 / 等待子 Agent 回报 / 等待父级复核 / 已复核回收 / 已撤回」；仅 `--decide` 未 `--plan` 只能显示待派遣及下一步，不能显示已回收或已复核。
- **r31 父工作区路由**：WorkBuddy Craft 的 event `cwd` 可以是父工作区；`scripts/hooks.py` 必须按写入目标（绝对路径，或相对 event `cwd` 的路径）定位最近子项目，并把完整事件转发给该子项目 `task_guard --hook`，不得只运行 triage。未判定复杂任务 deny 并指向 `DISPATCH-DECIDE`，parallel 未 plan deny 并指向 `DISPATCH-PLAN`，事实串行与单任务放行。
- **r31 判定指纹**：`--decide` 把当前 PENDING 的任务项 ID、目标、验收判据、依赖与写集快照及摘要写入 decision；`task_guard`、`--decide` 与 `--plan` 在使用前重算。任一实质修订后旧 decision/wave 失效并要求新 `wave_id` 重新判定；无实质变化时原判定可复用。

## B1 谁负责，何时并发

同一轮由用户决定开发、审核、安装和批准角色。所在端名称和模型名称不能代替当前授权。确认各端能否访问同一份工作区。父级为唯一合入者。复杂任务先落清单与 `--decide`；有 2 个以上独立可验收且写集互斥的子项、宿主工具可用、已授权且槽位足够时主动并发，不等用户指出。只有一个轻任务或触发 B0 六种事实之一时串行，并在判定记录写原因与证据。可并行却串行、或用省 token/积分/时间作理由，会被 `--decide` 或 `--plan` 拒绝。父级在期间继续其他已授权步骤；波次切换和等待分支不能充当结束整项任务的理由。

## B2 派遣单

先用 `task_guard.py --root <项目> --init <任务ID> --daily` 初始化新项目；已有 `TASK_FLOW.json` 时沿用任务 ID。先 `--decide`，再运行 `python scripts/dispatch_guard.py --root <项目> --plan <派遣单.json>`。项目相对路径可以含空格或中文。波次和分支 ID 用小写字母、数字、下划线或连字符。下例中 `price.csv` 为实际已有原件。

```json
{
  "task_id": "demo",
  "wave_id": "day1",
  "parent": "owner",
  "sources": ["price.csv"],
  "branches": [
    {"id":"a", "question":"单价是多少", "criterion":"按原始报价单逐项列币种与单价", "writes":["out/a.md"]},
    {"id":"b", "question":"交期有多长", "criterion":"回报原货期字段与天数", "writes":[]}
  ]
}
```

三件套为一句问题、可验收判据和显式写路径数组；只读分支给空数组。分支必须出现在该波次 `--decide` 的 `items` 中，写集和判据与判定一致，否则拒绝。父级把返回的 `branches`、业务上下文和原件位置交给对应分支。`launch=true` 才可按当前授权派发新波次。重复提交同一派遣单只回读已有登记。`RESERVED` 证明本地通过事前检查，实际子代理由宿主启动；`observed_parallelism` 初始为 `UNVERIFIABLE`，须由 B6 宿主事件证实。

## B3 写入互斥与 S32 单提交权威

`writes` 列出将来可能合入的项目相对路径，按文件或目录判定冲突。两个分支分别写 `out` 和 `OUT/a.md` 时拒绝派遣。父目录、大小写、正反斜线、上级跳转、链接和别名均核对；拒绝非普通路径、协议状态文件和父级清单。两支可以读同一原件。

写入分支仅能在 `_work/<波次>/<分支>/` 内按原相对路径生成候选（如 `_work/day1/a/out/a.md`）。父级和其他分支对候选只读。`sources` 列明影响结论的原件，事前固化原件和目标 SHA-256，回报后重核；基线变化保留双方版本并另开修订。

登记和回报在单一项目锁内原子保存于 `.protocol-state/dispatch.json`（schema 2：`decisions / waves / observations`）。同一时间由一个父级持有合入权；已登记波次在父复核或明确收回前持续保留写集合与槽位。父级只在核对 `REVIEWED` 回执和最新目标指纹后合入，并执行正常入口回归。锁只协调经过同一脚本的动作；宿主工具权限、目录隔离和实际写入日志负责拦截绕行。

## B4 数量、槽位、超时与恢复

未返回分支之和与有效槽位 `min(host.max_slots, 项目 limit, 4)` 共同限制：单次请求超槽（如宿主登记 2 槽却申请 3 支）或占用加申请超槽一律拒绝；宿主上限更低时排队分批，或按 `slots_full` 记串行。一次只登记一个独立分支时用 `single_reason`。分支问题重复、跨波次写集重叠、或对串行判定派多支，均拒绝。`--status` 查占用、槽位、待回报分支与待复核波次；存在未收口波次时退出 1。

分支全返回后开始复核。连续两轮无新证据或遇待批准不可逆动作时，父级核实工具状态、暂停受影响分支并继续无依赖项。`timeout_s` 默认 600 秒；超时待回报分支转 `SUSPENDED_CHECK_HOST`，迟到报告拒收，登记仍占槽位。确认宿主已停止该波次或从未派发后，父级用 `--review` 提交 `decision=withdraw`、真实 `host_event` 与 `note`；保留未完成事项并按新波次重派。收回仅是调度状态，不能据此勾选主清单。

## B5 合入前的独立复核

父级逐份执行 `--report <回报.json>`，带 `--root <项目>`。报告给结论、布尔值 `met` 和非空证据数组；只读分支交原件位置，写分支另交隔离候选。证据变化、越界候选、声明达标却缺预期输出，均退回。

```json
{"task_id":"demo","wave_id":"day1","branch_id":"a","conclusion":"单价为 37 元","met":true,"evidence":["price.csv","_work/day1/a/out/a.md"]}
```

```json
{"task_id":"demo","wave_id":"day1","branch_id":"b","conclusion":"交期 8 天","met":true,"evidence":["price.csv"]}
```

无论分支结论一致还是冲突，父级都要重读原件，检查口径、版本和原始记录；冲突未解决保留待核。通过 `--review <复核.json>` 提交逐支核对意见与原件列表，只有全部结论满足验收且重核通过后才可更新主清单并附证据。

```json
{"task_id":"demo","wave_id":"day1","parent":"owner","decision":"accept","originals":["price.csv"],"checks":{"a":"原件第 2 行单价 37 元","b":"同一报价单交期 8 天"},"note":"单位、口径和适用条件已按指定原件复核"}
```

## B6–B8 现场观测、工作台与反例

运行 `python scripts/dispatch_guard.py --root <项目> --observe <宿主记录.jsonl>`。事件行必须带 `task_id / wave_id / branch_id / event_id / event(start|finish) / at（有时区 ISO） / host（与判定登记平台一致） / tool_call_id（宿主真实调用凭据）`；`finish` 另给实际项目相对写路径 `written`（只读分支 `[]`）。同一分支的 start/finish 可共享同一 `tool_call_id`，但不同分支不得复用；缺 host/tool_call_id、重复事件、未知分支、越界写或超额均拒绝。事件全集须覆盖被观察波次的全部分支及同时运行的其他波次。

返回 0 且 `OVERLAP` 表时间区间有交集（`peak` 为实测峰值，窗口和事件写入 `.protocol-state/dispatch.json` 的 `observations`）；1 表示串行、越界写、事件错误或超额；2 表示缺完整起止证据（`UNVERIFIABLE`，不得写成已并发）。相邻时段不算重叠。观察者须核对日志来源与真实角色；脚本只能校验结构、来源绑定与完整性，不能证明任意手填 JSON 来自宿主。

`--self-test` 覆盖：缺三件套、写路径冲突（大小写/目录/别名/上级/保留名）、超槽与第五支、改父版或候选、超时与收回、无理由串行、省 token/积分/时间理由、严格依赖串行、写冲突串行、宿主不可用、未授权、槽位满、缺模型核验、自称最高档无证据、分支写集与判定不一致、伪造事件（缺 host/tool_call_id、重复调用凭据、错宿主）与真事件重叠/SERIAL/UNVERIFIABLE。

**工作台与 HANDOFF 字段**：工作台「并发判定与子 Agent 窗口（Rule-37）」面板与 `relay.py` 生成的 `HANDOFF.md`「并发判定与子 Agent 窗口」节保存：前置判定（decision、reason_code、reason、facts：条目数/可并发对/槽位/冲突）、模型凭据（name/tier/evidence/verify）、波次上限与观测峰值、各子 Agent 的写集/开始/结束/宿主事件 ID/回报、父复核意见与下一步。无真实宿主事件时窗口与观测标 `UNVERIFIABLE / 待观测`。

真实 WorkBuddy Craft 试验记录与负例说明见 `reports/` 中对应版本证据；宿主行为不能仅凭本机离线测试声称通过。

## 双端接力与交接物

接力前及阶段切换时判断是否需要协作，向用户说明实际协作状态、本轮目标、验收方和下一步。由当前端从现有任务登记，继续可独立执行的工作。各轮和最终验收的状态及工具入口见 [接力流程](handoff.md)。

共同工作区采用当前用户明确的本机协作授权。原始工件在本机按字节保留，交接记录写任务 ID、角色、权限边界、父版本、已执行动作、证据位置、开放项、下一步和文件摘要。已有原件可引用实际路径。现有授权允许接力且任务需要另一端时，当前端自主决定何时提交。在最终答复附可复制指令，承接方校验摘要后接手。已获批准的当前工作继续到可验阶段。用户指定的严格输出按交付格式处理。

无共享目录时交换不可变版本。接收端核对文件清单、摘要和实际权限；派生产物另存并标记 `derived_from` 或 `review_of`。同一 Git 仓库可使用隔离分支，合入由授权的提交人执行。同一个 INDEX、SESSION_LOG 或共享清单由其负责人统一更新。跨设备或外部服务传输的对象、范围和接收方按用户的独立授权判断。公开发行只包含可分发的技能材料，私人画像按本机用户决定单独维护。

## 多 Agent 交棒硬约束补充（v4.1.0-rc.2）

- 子 Agent 或跨端交棒前，生产/交付方必须已完成 `self-check`（带 `thinking` + `hidden_audit`）或至少 `handoff_check`；不允许「边做边扔给下家找问题」。
- 交给审核角色的提示词必须使用 `handoff_delivery.prompt`（内含准出判据 `pass_test` 格式与一次找全承诺要求），人工转发时原样放终答代码块。父 Agent 在宿主 Stop hook 可用时由 `task_guard`/`hook_install` 兜底拦截漏贴。
