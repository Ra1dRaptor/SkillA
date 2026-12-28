# 工作区卫生、产出契约与空间回收（Rule-52 / IN-4 · r24）

> 适用双模式：① 存量人工整理（WH1–WH8）：用户说「整理我的工作空间」「按规则摆放」「做好归档」「释放空间」时进入，走 L0–L3 逐项授权；② 日常自动增量收尾（WH9–WH12）：**每次非闲聊任务与每个会话默认执行**，由 `scripts/session_hygiene.py` 与跨端卫生钩子强制落实，防止临时文件堆积。
> 入口：`scripts/workspace_organizer.py`（inventory / plan / apply / restore / verify / space-report）。默认只读；**永不默认永久删除**；L3 必须逐项确认 + `--authorize`。

## WH1 默认目录布局与命名

```text
01_active/       当前处理中（受保护，不清理）
02_deliverables/ 当前交付物（受保护）
03_evidence/     当前证据（受保护）
04_handoffs/     交接材料（受保护）
90_archive/      可逆归档（旧版本/已结束任务；原路径映射可恢复）
98_quarantine/   L2 隔离（疑似重复/敏感/冲突；不删除）
99_cache/        可再生成缓存/临时中间产物（仍需 L3 逐项授权才释放）
INDEX.md         完整索引（超 50 条经 index-detail/<类>.md 访问全量，不静默截断）
SPACE_REPORT.md  空间、分组排行、任务索引与口径报告
```

- 成品命名：`<项目或用途>_<类型>_<v版本或YYYYMMDD>.<ext>`，如 `工程协议_安装包_v4.1.0-rc.1.zip`、`季度对账_说明_20261218.pdf`；原始文件名保留在原路径映射；日期固定 `YYYYMMDD`。
- 已有 `交付物/`、`reports/`、`.protocol-state/`、`.erp-handoffs/` 或用户自定义目录不强制搬迁；建立映射与保护清单。
- 历史/作废/替代版本写入索引或元数据；旧文件不删除。
- **临时/构建/探针目录位置**：一律放在当前项目工作区内（推荐 `<workspace>/.scratch/<task>/`，不随交付快照送出）或系统临时目录；禁止在桌面、文档、下载等用户目录根创建临时/构建/探针目录或散落文件。用户明确指定的交付位置、共同归档根与 `90_archive/` 除外。已落到用户目录的 agent 临时物按 L1 可逆归档迁入项目 `90_archive/`，留 `MANIFEST.json`（逐文件 SHA-256）与 `RESTORE.md`（原路径映射与恢复命令），不得直接删除。

## WH2 盘点（只读）

- `inventory <target>` 生成 `file-inventory.json`：相对路径、逻辑字节 `size`、磁盘分配字节 `alloc`（Windows AllocationSize / POSIX st_blocks×512）、文件 ID 与链接数 `file_id/link_count`、SHA-256、Git tracked、是否被引用、重复角色、敏感标记、分类、动作、原因、保护原因。
- 遍历前**剪枝**符号链接、junction 与任何 reparse 点目录；不跟随、不打开界外内容；跳过的条目作为 `action=keep` 记录并说明原因。
- 嵌套 Git 仓库与 worktree（`.git` 目录或文件）逐仓读取 tracked；`.git` 不进入普通文件清单。
- 引用检测解析 Markdown 相对链接、JSON 清单路径与相对路径提及（按所在目录解析）；被引用文件与目录内文件受保护。

## WH3 分类与保护（受保护项绝不清理）

分类：`active / deliverable / evidence / handoff / archive / duplicate / regenerable / cache / quarantine / unknown`。
**保护优先级高于一切清理候选**：
1. active 目录、当前交付物、证据（含 `reports/`、`.erp-handoffs/`）、交接目录、任务控制/索引文件；
2. 外层与嵌套 Git tracked 文件（唯一源）；
3. 被文档/清单引用对象；用户保留项（`policy.keep`，支持精确/基名/通配）；
4. 敏感文件（`.env`/secret/token/key/`personal/` 等）：只隔离候选，不自动删除；
5. 按**文件 ID 合并硬链接**：任一名字受保护或为多链接文件时，全部名字标记保留（保留副本）；
6. 同哈希重复组必须有**至少一份 canonical 保留副本**且不在删除列表中；删除冗余副本前再次确认其他可校验副本仍存在。
- 不按文件年龄判断无用；`unknown` 一律保留并报告；近似重复只列候选。
- 每行保存 `protection_reasons`，计划/执行/恢复都按它判定。

## WH4 清理级别与批准绑定（R23-07A）

| 级别 | 行为 | 授权与绑定 |
|---|---|---|
| L0 只读 | 仅盘点/报告；计划模式 L0 拒绝任何变更执行 | 默认 |
| L1 可逆归档 | 缓存→`99_cache/<原路径>`，其余候选→`90_archive/<原路径>`；保存映射、SHA-256 与**已验证备份** | 计划模式 ≥ L1 |
| L2 隔离 | 疑似重复/敏感/冲突→`98_quarantine/<原路径>`，不删除 | 计划模式 ≥ L2 |
| L3 释放 | 仅删除逐项确认的再生缓存（`cache` 且计划列出）或用户逐项批准的已隔离候选（`policy.approve_items` + `approval_event`） | **`--authorize`** + 计划 `approval` 绑定 |

- 计划（`plan`）绑定：规范化根 `target`、`mode`、`inventory_sha256`、每项 `path/classification/action/sha256/alloc/release_approved` 与 `approval{event_id, paths, root, mode}`；`plan_id` 由这些内容计算。**只改模式、改动清单/路径、移除保护标记或批准不覆盖路径必须被拒**（`plan_id` 不一致直接报错；批准路径不一致拒绝执行）。
- 执行 `apply`：拒绝请求模式高于计划批准层级（例如 L1 计划要求 L3）；L3 必须 `--authorize`；传入 `--approval` 时 event/plan_id/paths 须与计划完全一致；授权事件与批准对象写入操作记录 `authorization`。
- 每项执行前**重读**当前文件身份/哈希、当前保护状态（Git 状态、引用、继承保留、敏感、硬链接）与路径组件；生成计划后才被 Git 跟踪/引用/改内容的文件一律跳过并记录原因。
- L3 永不删除 `unknown`、受保护对象、同哈希组最后一份可取回副本。

## WH5 路径边界、事务与恢复（R23-07B/C）

- **路径检查**：拒绝绝对路径、盘符、`..`、空组件、`:` 组件与大小写别名冲突；源路径、目的路径、恢复路径、操作日志路径的每一段都必须不是符号链接/junction/reparse；目标、归档根与隔离区都绑定在规范化根内。
- **事务状态**：`PENDING / RUNNING / PARTIAL / DONE / FAILED / RESTORED`；每次移动先持久化 `pending` 意图，再（L1/L2）在操作目录写**已验证备份** `backup/<原路径>`，再移动，最后原子写映射；删除先持久化 `pending_delete` 意图再执行。崩溃后重试先对账 `pending`/`pending_delete`，再继续剩余项。
- **批次续跑**：默认每批 ≤10（可显式设置）；达批仍有剩余动作时状态为 `PARTIAL`，同 ID 重试从剩余项继续，不重复搬移已完成项（幂等）。
- **恢复 `restore`**：先核对归档副本 SHA 与原件摘要；归档副本被改动且存在同摘要备份时，只从**已验证备份**恢复原字节并把损坏副本移入操作目录 `corrupted-archive/`；无有效备份则拒绝恢复并保留现场。原位置已存在不同内容时保留归档副本并报冲突。重复 restore 幂等。
- **核验 `verify`**：检查映射状态、归档/恢复副本哈希、原位置是否残留、已删除路径是否重新出现、未完成意图与释放字节记录一致性；返回 `PASS/FAIL` 与问题清单。
- 输出均为可解析完整 JSON（同时写 `operation.md` 人读摘要）；退出码：`DONE/PASS=0`、`FAIL/FAILED=1`、`PARTIAL=2`、`UNVERIFIABLE=3`。

## WH6 空间口径（R23-07D）

- 同时列**逻辑字节**与**分配字节**；按文件 ID 合并硬链接：删除仍有其他名字的文件不计释放分配空间；只删除最后一个链接名字才计入 `released_bytes`。
- 计划给出 `expected_release_bytes`（分配口径，仅确认可安全释放项）、`expected_release_logical_bytes`、`safe_release_bounds{lower_bytes, upper_bytes, candidate_logical_bytes, candidate_alloc_bytes}`。
- 操作记录：`before_metrics/after_metrics`（logical/allocated）、`released_bytes`（分配口径）、`released_logical_bytes`、`released_allocated_bytes`、`deleted_list` 逐项（size/alloc/links_before/released_alloc_bytes）、`volume{free_before, free_after, observed_delta}`（前后观测，注明可能受其他进程影响）；压缩/稀疏/目录/虚拟盘底层无法确认时标 UNVERIFIABLE，不写成已释放。
- 五任务 20 GiB 样例只验证**模拟分类与汇总**（虚拟大小，非真实磁盘占用）；真实小文件隔离夹具另验清理与恢复字节一致。

## WH7 产出索引与任务状态（R23-07E）

- `space-report` 生成 `SPACE_REPORT.md` + `SPACE_REPORT.json` + `INDEX.md` + `index-detail/<类别>.md`：
  - 按 Agent / 项目 / 任务 / 状态 / 类型 / 类别给出数量、逻辑与分配字节排行；
  - 任务索引表：项目、任务、状态、负责人/Agent、目录、权威成品、证据、恢复/查看入口（读取 `TASK_FLOW.json` / `task.json`）；
  - `INDEX.md` 每个类别链接 `index-detail/<类别>.md` 全量清单（超过 50 条也可访问完整资料），不静默截断；
  - 命名与归档规范、恢复步骤、硬链接与卷空间口径说明。
- 临时清理输出写入 `--out` 指定目录（默认不写目标目录内以免污染盘点）。

## WH8 机器验收（test_workspace_organizer.py）

inventory 只读与 junction 剪枝 / SHA-256 重复分组与保留副本 / 嵌套 Git 与引用与用户保留与敏感保护 / 硬链接合并 / L0 不移动 / L1 可逆移动与备份恢复 / L2 quarantine /
L3 逐项授权删除且永不删 unknown 与最后副本 / 错误批准与仅改模式/清单被拒 / 生成计划后新增保护被重检 /
路径越界与 junction 目的拒绝 / 事务中断恢复（移动后写映射前）/ 批次续跑 / restore 损坏归档拒绝或备份恢复 / verify 已删路径重现与校验失败 /
逻辑/分配字节与边界 / 任务索引与超 50 条完整索引 / 真实小文件清理与恢复 / **5 任务 20 GB 模拟样例** / CLI JSON 与退出码一致。

## 与既有规则的关系

- Rule-50（file-organization）：通用归档；Rule-52 管工作区卫生、空间回收与执行事务。
- Rule-51（coding-minimality）：整理脚本复用标准库与现有工具，保持必要校验与错误处理。
- Rule-49（anti-hallucination）：空间数字与释放字节必须可复算；真实盘未知写 UNVERIFIABLE。

## WH9 每次任务的配置与选盘授权（先问用户、看各盘剩余空间）

- 配置文件：用户主目录 `~/.erp-hygiene.json`（可用环境变量 `ERP_HYGIENE_CONFIG` 覆盖）。字段：`archive_root`（归档库根）、`temp_root`（临时副本根）、`temp_quota_bytes`（默认 2 GiB）、`sweep_stale_hours`（默认 24h）、`keep_latest_releases`（默认 2）、`min_free_warn_bytes`（默认 15 GiB）。
- **首次配置必须先询问用户**：未配置时由模型运行 `python -B -X utf8 scripts/session_hygiene.py configure`，脚本列出各盘真实 `total/free/used_pct` 与推荐方案（推荐非系统盘且可用空间最大者），**必须向用户展示盘位空间并询问用户选定归档库根与临时副本根**后再写入配置；非交互环境无参数调用退出码 2 并返回 `NEED_USER_CHOICE` 与推荐方案，绝不擅自选定盘根创建归档库。
- 路径红线：归档库根与临时根必须是绝对路径的**具体子目录**，禁止指向盘根（如 `E:\`）、`Windows`、桌面、文档、下载等目录。配置修改可随时用 `configure --archive-root <路径> --temp-root <路径> --quota-gib <数值>` 更新。
- **归档库不堆在系统盘**：用户选定非系统盘（如 `E:\ERP_Archive`）后，源码快照、旧版包、安装器备份全部写入该归档库，不在 C 盘重复堆积。

## WH10 每次任务的临时命名空间与归属凭证（provenance）

- 禁止在系统 Temp 根直接散落临时脚本/解包目录（`mkdtemp()` 裸写 Temp 根），也不得在桌面、文档、下载根创建工作目录。
- 需要临时解包、测试矩阵、回放副本或大文件中间数据时，先执行 `session_hygiene.py init --task <任务ID> --session <会话ID> --work <工作区>`，返回本任务专属临时目录 `<temp_root>/<任务>-<hash>/` 及 `owner_token`；该目录含 `.erp-owner.json`（含随机 `owner_token`、`task_id`、`session_id`、`created_at`）作为**归属凭证**。
- 工作区内本任务在 `.scratch/` 下产生的一次性子目录用 `session_hygiene.py register-disposable --work <工作区> --session <会话ID> <相对路径...>` 登记；脚本内部一次性文件优先用 `TemporaryDirectory` 在专属临时根内创建。
- **无凭证目录不自动删**：任何目录若没有合法 `.erp-owner.json`（或不在 `hygiene-owned.json` 登记）一律视为归属不明，自动收尾**只跳过不删除**，绝不靠目录名前缀猜测后强删他人或并行任务文件。

## WH11 任务收尾：旧源码快照 + 只留最新版包 + 一次性文件直删（真实释放空间）

- 收尾命令：`python -B -X utf8 scripts/session_hygiene.py closeout --work <工作区> [--task <ID>] [--session <SID>] [--snapshot-source <源码目录>] [--release-dir <发布目录>] --apply`。不带 `--apply` 为只读计划模式，不改任何文件。
- **旧源码快照保存到归档库**：传 `--snapshot-source` 时，若是 Git 仓库优先生成 `git bundle`（含 `HEAD` 全部提交与 `UNCOMMITTED_STATUS.txt` 未提交变更记录），非 Git 或 bundle 不可用时生成排除 `.git/__pycache__/.scratch/node_modules` 的 `source.tar.gz`；写入 `<archive_root>/snapshots/<YYYYMMDD>/...` 并附 SHA-256 清单（`SNAPSHOT.json`）。**未提交源码本身保留在原工作区，绝不删除或回滚**。
- **本地只留最新版包**：指定 `--release-dir` 时，本地按修改时间只保留最新 `keep_latest_releases` 个发布目录（默认 2 个，覆盖最新正式包与当前在审候选），其余旧发布目录先跨盘复制到 `<archive_root>/old-releases/` 并逐文件核对 SHA-256，核对一致后才删除原位置目录并写 `INDEX.json` 映射（内容不丢失、可恢复）。
- **一次性文件永久直删（不进回收站）**：对带合法归属凭证的本会话临时目录、已登记的 `.scratch` disposable 子目录、`__pycache__` 缓存，使用原生 `os.unlink` + `os.rmdir` 后序删除（**严禁调用 `shutil.rmtree`**，以免被宿主沙箱重定向进回收站而不释放 C 盘空间），Windows 自动加 `\?\` 长路径支持。删除前校验目标不在授权根之外、路径每段无 junction/reparse 穿越、非盘根/系统/个人关键目录，Windows 下进程先切出待删目录避免句柄占用。
- **受保护永不删**：用户提供输入原件、未提交/未跟踪但归属不明的源码文件、最终交付物、`verification-summary.json` / `MANIFEST.json` / `SHA256.txt` / 交接与验收证据文件、共同归档票据快照链（`snapshots/`、`QUALITY.json`、`CURRENT.json`）、敏感文件。收尾回执写入 `reports/hygiene/closeout-*.json`，记录实际删除字节与快照位置。

## WH12 三层清理防线、跨端钩子矩阵与安装器自整洁

- **第 1 层 Stop（准备结束本轮）**：先自动清理工作区 `__pycache__`；普通非项目会话直接清理本会话专属临时根后放行；项目任务若 `PENDING.md` 仍有未完成项不干预；项目待办全部完成后若仍有本会话临时目录/disposable 目录，第一次 `Stop` 提醒模型运行 `closeout`（含源码快照）并 `continue:false` 阻断一次，`stop_hook_active=true` 重入或再次 Stop 时钩子直接自动执行安全 `closeout` 并放行（**绝不死循环**）；目录清理干净后提醒标记自动复位。
- **第 2 层 SessionEnd（会话关闭/退出）**：无条件清理当前 `session_id` 名下带匹配凭证的临时命名空间并写事件日志（滚动保留最近 300 条，日志本身有界）。
- **第 3 层 惰性孤儿清扫（`UserPromptSubmit`/`SessionStart`，每会话每小时最多一次）**：只扫 `<temp_root>/` 与系统 `Temp/erp-run/` 下一级子目录，仅清理**带合法 `.erp-owner.json`、不属于当前会话、距最后修改超过 `sweep_stale_hours`（默认 24h）**的孤儿目录；无凭证目录计入 `unowned_skipped` 保留。进程崩溃/强杀来不及执行清理留下的临时目录由此兜底回收。
- **跨端卫生守卫钩子**由独立安装器 `scripts/hygiene_hooks.py`（`--install` / `--uninstall` / `--status`）安装，命令携带 `--hook --erp-hygiene-hook` 指向 `session_hygiene.py`，**与质量交棒钩子（`hooks.py --erp-hook`）完全独立、互不卸载或误认**：
  - WorkBuddy（`~/.workbuddy/settings.json`）与 CodeBuddy（`~/.codebuddy/settings.json`）：合并 `SessionStart`、`SessionEnd`、`UserPromptSubmit`、`Stop` 事件；
  - Codex（`$CODEX_HOME/hooks.json` 或 `~/.codex/hooks.json`）：按官方 `hooks.json` 格式合并 `SessionStart/SessionEnd/UserPromptSubmit/Stop`。**Codex 非托管钩子必须在 Codex 内执行 `/hooks` 审查并标记信任后才实际运行**，安装后未实测触发前标 `UNVERIFIABLE`；
  - Qwen Code（`~/.qwen/settings.json`）：使用官方 `command` + `args` 直调格式（不经 shell 解析）；
  - Kimi Code（`~/.kimi-code/config.toml`）：`[[hooks]]` **严格只写 `event`、`command`、`timeout`**（Kimi 官方限制多字段会导致加载失败），且包裹在 `# >>> erp-hygiene-hooks >>>` / `# <<< erp-hygiene-hooks <<<` 受管标记内，保留其他所有 TOML 配置与用户原有 `[[hooks]]`。
- 安装器只写入宿主目录已存在（或显式 `--include-missing-hosts`）的目标；采用内存预检 + 失败全量回滚，记录原始事件键与原始字节以便卸载恢复原状（原不存在的空事件不残留，原存在的空事件保留）；**配置备份集中存放于 `<archive_root>/installer-backups/`（或状态目录下专用备份夹），绝不往用户配置目录散落 `.bak` 文件，且每个目标最多轮转保留 5 份历史备份**。`install.py` 在配置归档库后写 `AGENTS.md` 备份同样集中写入该备份目录。
- **存量历史残留边界**：对 Temp 或归档目录中早已存在、无本协议归属凭证的遗留目录（其他项目残留、历史测试矩阵），本规则只通过 `space-report` / 只读盘点输出体积与前缀排行报告，由用户圈选批准后再清理；未经用户逐项/逐批确认绝不自动删除无凭证存量文件。
- 与 WH1–WH8 的关系：WH1–WH8 管「用户发起整理时的存量事务与 L0–L3 审批」；WH9–WH12 管「每次任务与每次会话的日常增量自动收尾」。用户配置卫生归档库并启用卫生守卫钩子，即构成对 WH11 列明「有归属凭证的一次性临时目录与可再生缓存」的长期例行自动清理授权，不再逐项重复询问；对其他一切文件仍按 T5/A2 审批。
