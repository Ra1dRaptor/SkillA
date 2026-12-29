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

- 配置文件：用户主目录 `~/.erp-hygiene.json`（可用环境变量 `ERP_HYGIENE_CONFIG` 覆盖）。字段：`archive_root`、`temp_root`、`temp_quota_bytes`（默认 2 GiB，允许范围 **[1 MiB, 512 GiB]**，1 字节等荒谬配额直接拒绝）、`sweep_stale_hours`（默认 24h）、`keep_latest_releases`（默认 2）、`archive_root_id`/`temp_root_id`（根目录 `volume`/`file_id`/`final_path` 身份固定记录）、`quota_mode`。
- **首次配置必须先询问用户**：列出各盘真实可用空间并推荐非系统盘方案，**必须向用户展示盘位空间并询问用户选定后**再写配置；非交互环境无参数调用 `configure` 退出码 2 并返回 `NEED_USER_CHOICE`。
- **路径逐段 no-follow 核验（HYG-09）**：`archive_root` 与 `temp_root` 必须是绝对路径的具体子目录，禁止 UNC/网络重定向、盘根、系统/个人关键目录；两个根不得相同或互相包含。Windows 下对从盘符开始的**每一段已存在组件**用 `CreateFileW(FILE_FLAG_OPEN_REPARSE_POINT)` 打开，核验 reparse 属性、卷序列号、文件索引（fileID）与 `GetFinalPathNameByHandleW` final_path 一致性；每次 `closeout`/`init`/`sweep` 的 apply 前重新核验当前身份与配置保存时 `archive_root_id`/`temp_root_id` 一致，根被替换或中途变成 junction 立即拒绝。

## WH10 每次任务的临时命名空间与归属凭证（provenance + MAC + 可信签发台账）

- 临时命名空间目录名直接由**完整未截断** `[task_id, session_id]` 规范 JSON 的 SHA-256 联合哈希（**完整 64 hex 位，零截断、无 slug 前缀**）生成；两个前 32 字相同的长任务得到**不同目录、不同 token 与独立台账**（HYG-07）。目录已存在但 owner 身份不符或为 reparse 时抛错拒绝重用。
- **归属凭证防伪（HYG-02）**：`init` 写入的 `.erp-owner.json` 为 `schema: 2`，含随机 `owner_token`、`generation`、`root_volume`、`root_file_id` 与 **HMAC-SHA256 签名**（密钥存放于独立于工作区的状态目录 `owner-mac.key`），并同步写入独立 **SQLite 签发台账**。`_valid_owner` 同时验证 schema、HMAC、实时目录 handle fileID/volume 与 SQLite 签发记录；手写 32 字符 token、篡改 `created_at`/`session_id`、跨目录复制 marker 或旧版 `version:1` marker **一律判无效**。
- **disposable 只限本 session 新建（HYG-01 + HYG-11）**：用 `create_disposable` 创建本 session 专属 `.scratch/<子目录>`（冻结 `.scratch` 根与子目录的 `finalPath/fileID/volume` 及 MAC 并写入 SQLite disposable 台账）；`register_disposable` **拒绝追认**预存非空目录、其他任务目录或借用他人 session ID。`closeout` 与 `register_disposable` 对每个登记项同时复核：① `.scratch` 根与子目录 no-follow 句柄 `fileID/volume/finalPath` ② `disposable_mac` 的 **HMAC-SHA256 重算**（绑定 rel/task/session/created_at/根与子目录身份）③ 目录内 `.erp-owner.json` 的 `schema=2`+`mac` HMAC+`namespaces` 台账+`kind=scratch-disposable` ④ 独立 SQLite `disposable` 台账一致性——四项交叉验证缺一即拒。即便攻击者直接改写 SQLite `disposable` 行的 `session_id` 或 `hygiene-owned.json` 也**无法绕过 HMAC 与 `.erp-owner.json` 复核**。若 `.scratch` 根被替换为 junction 或身份改变，拒绝删除且回执返回非 DONE 与非零退出码，外部哨兵完整保留。
- **无凭证目录不自动删**：任何无合法 HMAC+台账凭证的目录一律视为归属不明，自动收尾只跳过并计入 `unowned_skipped`。

## WH11 任务收尾：旧源码快照 + 活跃包保护 + 真实删除回执与空间口径

- 收尾命令：`python -B -X utf8 scripts/session_hygiene.py closeout --work <工作区> [--task <ID>] [--session <SID>] [--snapshot-source <源码目录>] [--release-dir <发布目录>] --apply`（不带 `--apply` 为只读计划，不改文件）。
- **旧源码快照**：Git 源优先 `git bundle`（附 `UNCOMMITTED_STATUS.txt`），非 Git 用 `source.tar.gz`（复制前递归 no-follow 检查拒绝 reparse）；未提交源码保留不动。
- **活跃 release 保护优先于 mtime（HYG-03）**：`archive_old_releases` 在制定方案及提交前读取 `CURRENT.json`、`QUALITY.json`、`TASK_FLOW.json`、`PENDING.md`、`HANDOFF.md`、`MANIFEST.json` 与活动交接引用；凡处于 `reviewing/closure_reviewing/AWAIT_USER_REVIEW/OFFERED` 或被上述文件引用的发布目录一律列入 `protected_active` 保留原路径，**绝不被旧包轮换移走**。无引用旧目录才按 mtime 保留最新 N 个。为防止扫描后竞态：归档全程持有 `archive_root` 跨进程互斥锁，staging 副本 SHA 核验后**立即二次读取活动引用与引用文件摘要并核源清单 CAS**（发现新增引用即撤销已生成归档副本、保留源原路径），源移除前再做一次最终引用复核，源移除后做第三次复核——若删除期间新增引用则**从已核验副本自动补偿恢复源目录与原路径**并记入 `protected_active`/`race_deferred`。
- **Junction 防污染与 staging 原子提交（HYG-05）**：复制前对源目录及中间组件做递归 no-follow 预扫，发现任何 junction/symlink/reparse 立即拒绝（`shutil.copytree` 默认跟随链接的坑被根除）；只写入归档目标卷上的**唯一 staging 目录**，逐文件核对 SHA-256 一致后原子 rename 为正式目标，任何失败清理 staging 且不留下半成品目标目录，源目录保持不动。
- **禁止虚假 DONE（HYG-12）**：原生 `os.unlink`/`os.rmdir` 删除（不进回收站、不调用 `shutil.rmtree`）逐项记录成功或失败原因；遇到文件被无 `FILE_SHARE_DELETE` 句柄锁定、权限拒绝或目录残留时，返回 **`PARTIAL`（exit 2）或 `FAILED`（exit 1）**，失败项列入 `failed_items` 保留可重试（重试幂等）。只有全部目标实测消失、无未处理错误、且回执文件原子写盘并读回 JSON 一致时才返回 **`DONE`（exit 0）**。
- **空间口径三分离（HYG-19）**：回执 `space_accounting` 分别给出逻辑字节（`released_logical_bytes`，仅代表逻辑大小）、分配字节（`allocated_bytes`：Windows 用 `GetFileInformationByHandleEx(FileStandardInfo)` 读取 NTFS `AllocationSize`，POSIX 用 `st_blocks*512`，并按 `(volume, file_id)` **以 receipt 级共享 `seen_ids` 集合跨全部目录合并硬链接去重**——不同命名空间/目录之间的跨目录 hardlink 在 `allocated_bytes_before` 中也只计一次分配；不可读取时标 `UNVERIFIABLE`）与各卷 `volume_free_delta_bytes`（卷空闲字节前后差值，注明受并发进程影响）。不得把逻辑字节直接宣称为已释放磁盘分配空间。

## WH12 写前绑定、可信会话生命周期、宿主协议与安装器自整洁

- **配额真实边界（HYG-08）**：`write_temp_file`（及 CLI `write-temp`）在 SQLite `BEGIN IMMEDIATE` 跨进程事务锁内核验命名空间配额并原子写入，支持 limit-1/limit 通过、limit+1/并发双写超限拒绝且总量不超 limit。不走该 API 的宿主 shell/第三方直接写入**如实标 `UNVERIFIABLE`**（配置 `quota_unintercepted_writes` 明确记录），绝不夸称所有宿主写工具已被全局硬拦截。
- **首个受管临时写前硬绑定（HYG-18）**：卫生钩子挂载 `PreToolUse`、`SessionStart`、`UserPromptSubmit`、`Stop`、`SessionEnd`（Kimi 另挂官方 `SessionHeartbeat` 每 60 秒心跳续租）。`SessionStart/UserPromptSubmit` 不仅注入提示还执行 lease 心跳登记；`PreToolUse` 在写工具目标指向受管 `temp_root` 或 `.scratch` 时核验工作区与 `session_id` 绑定及命名空间 HMAC 凭证：**未注册绑定、缺失 `.erp-owner.json` HMAC 凭证或写入非本 session 所有临时目录一律按宿主协议阻断，严禁自动追认注册**（须先经 `session_hygiene.py init` 显式初始化绑定）；身份冲突或配额不足同样阻断。Kimi remote 会话（钩子在 Kimi 本机执行而非远端目标）禁用自动删除并保留目录。
- **可信会话租约与孤儿清扫（HYG-06）**：SQLite `sessions` 表记录 `active / ended`、`lease_expires_at`、`last_heartbeat`、`ended_at`。`sweep_stale` **只对存在可信 `ended` 记录且超过 `sweep_stale_hours` 宽限期**的会话命名空间执行清理；缺 `SessionEnd`、钩子被禁用、租约过期但结束状态不可观测或状态冲突的长会话一律保留并计入 `retained_unobservable_count` 报告，绝不靠目录 mtime 猜死。跨两个真实并发 session 测试验证互不清理。
- **安装与卸载 CAS 事务（HYG-04）**：`hygiene_hooks.py` 安装和卸载逐目标做 Compare-And-Swap：写前核对当前字节仍等于预检字节；写后记录本事务写入的字节 digest。任何目标写失败回滚时，**只有当前字节仍等于本事务最后写入值**才恢复原件；目标 A 写入后宿主外部并发保存了 theme/hooks，目标 B 再失败时，A 的外部保存字节**原样保留不覆盖**，并在抛出的 `RuntimeError` 中列出外部冲突路径。
- **按目标+宿主独立备份池（HYG-10）**：备份主键为 `(规范目标路径 target_key, host_id, content_sha256)`，按 `(target_key, host_id)` 分池每池最多轮转 5 份，先写备份并读回校验 SHA-256 再改设置；被安装器 sidecar 引用的备份永不轮转删除；同内容幂等不重复建备份。host-A 的 `settings.json` 频繁变更绝不会删 host-B 的同名 `settings.json` 唯一原始备份。
- **跨端钩子协议差异（HYG-14，按官方文档适配而非一刀切 `continue:false`）**：
  - WorkBuddy（`~/.workbuddy/settings.json`，桌面真实读取路径）与 CodeBuddy（`~/.codebuddy/settings.json`）：`Stop` 续跑用 `continue:false + reason`，`PreToolUse` 拒绝用 `permissionDecision:deny`。
  - Codex（`hooks.json`）：`Stop` 要求 stdout 输出合法 JSON，续跑用 `{"decision":"block","reason":...}`（**严禁 `continue:false`**，因为它表示停止钩子运行）；`SessionEnd` 为观测性事件，`timeout` 上限 3 秒（本安装器设 `timeout:3`）；非托管钩子必须在 `/hooks` 按**精确 definition hash** 信任（hash 变更旧信任失效）。未核验信任库前 `approved_or_trusted="UNKNOWN"`，绝不声称活跃。
  - Qwen（`settings.json`）：`command + args` 直调；`onFailure:"block"` **仅对官方 8 个支持事件**（`PreToolUse/PostToolUse/PostToolBatch/UserPromptSubmit/UserPromptExpansion/PreCompact/PermissionRequest/TodoCreated`）生效，**不含 `Stop`/`SessionEnd`**；`status` 与配置校验显式检查 `disableAllHooks`、`enabled:false` 和 `hooks.disabled`。
  - Kimi（`config.toml`）：`[[hooks]]` 严格只含 `event/command/timeout`（`matcher` 可选），`timeout` 为 1–600 整数；阻断用 **exit 2 + stderr**（或 `hookSpecificOutput.permissionDecision=deny`），错误/超时一律 **fail-open**；`SessionEnd` 为只观测事件不可阻断；remote 会话钩子运行在 Kimi 本机。
  - 钩子是辅助防线，**不作为不可逆删除的唯一安全授权层**；不可真实核验的宿主运行态一律记 `UNVERIFIABLE` 并移除“已生效”声明。
- **状态分态核查 GATE-03（HYG-13）**：`hygiene_hooks.py --status` 按 `configured / enabled / approved_or_trusted / loaded / invoked / verified / last_event` 分字段输出，附 `overall`（`PASS / FAIL / UNVERIFIABLE / NOT_CONFIGURED`）。`verified=true` 只有在 `configured`、`enabled`、`approved_or_trusted`、`invoked` 全部实测为 true 且有 `last_event` 记录时才成立；任何 `UNKNOWN` 字段使 `overall` 只能为 `UNVERIFIABLE` 而非 `PASS`。
- **发布硬门与 55 条规则多维覆盖（HYG-15/16/17，GATE-01/02/03）**：
  - `rule-register.json` 采用 `schema:3` 多维 `gates[]` 数组，M01–M35 全部补齐结构化入口/正反判据/失败态/唯一决策权威；`templates/rule-coverage-manifest.json` 逐行绑定摘要；`prepack --release` 实跑 `test_rule_coverage.py` 并拒绝任何入口缺失、负例未执行、孤儿/重复 ID 或摘要漂移，且 machine/human/host 三层覆盖率**分别报告不混算**（human 结构绑定不冒充语义真值，host 未触发保持 UNVERIFIABLE）。
  - 审核发现通过结构化 `findings[]`/`scope_coverage` 与 hash 绑定报告进入闭环；计划外未关闭阻断、报告藏 BLOCKER/未通过/待修复文本、少项/多项、复用旧候选日志、PENDING 与计划不一致均在写 `CURRENT.json`/快照前拒绝（退出非 0 且 `CURRENT.json` 与回执逐字节不变）。普通轮次与 closure 预算由 SQLite 原子账本持久化（普通 3 轮上限、`max_closure_attempts=3`），换票/换会话/换模型/repack/hold/replace-held 均不能清零，第 4 次 closure 硬拒绝；只有可核的 owner 新授权事件才能开启新 `batch_id` 代次。
  - **存量历史残留边界**：对无本协议 HMAC 凭证的历史遗留 Temp 目录只通过 `space-report`/只读盘点输出报告，由用户圈选批准后清理。
