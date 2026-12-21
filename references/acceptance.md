# 业务验收和正式签发

合同的唯一必需项数组为 `required`，每条有 id、check、expect，待办 ID 不同则显式给 pending_ids。任务含 task_id，正式路径还须 revision。旧合同如有 required_ids，两套集合须一致。检查器对每项返回 PASS、REJECT、UNVERIFIABLE。执行、保存、候选通过、独立签收、对外发布各自对应不同事件。

| 检查 | 输入与结果 |
|---|---|
| ledger_total | 冻结流水列、where 的期间/币种、确认标签、小数位与预期。最终件以唯一 period_label/label、JSON 字段、Word 段落/表格或 Excel 的 sheet/cell 核验。公式需要计算引擎复核。 |
| tests_pass | 正常入口 command、expect_exit 与 stdout_exact 或 stdout_json.path/equals。仅测试摘要用于回归计数。stdout/stderr 分存。文本包含适用于候选提示语检查。 |
| contrast | 静态实际 HTML、targets、viewport 使用浏览器测目标文字、合成背景、字号与阈值。复杂效果、动态状态或缺浏览器时交目标环境复核。 |
| claims_sourced | 每条实质主张列引用编号，S 编号有可定位来源。upstream 标记共同上游。独立来源数和事实支持力度分别复核。 |
| values_match | 为每项 claim/source 指定含一个捕获组的表达式或 JSON 字段，可限定 period、unit。多个候选值待定位。 |
| milestones | 指定 ids、count，核成果文件和接收方独立签名。旧签名不签改变的文件或修订。 |
| diff_scope | Git 基线完整提交摘要，比较其后提交、工作树、未跟踪文件；或使用独立冻结的文件摘要快照。allowed 为精确路径或以 / 结尾的目录。 |
| files_present | 非空普通文件齐备。有业务目标时另附领域检查。 |

`accept.py --root <任务>` 每次先公布 RUNNING，再原子保存运行结果。机器读 `验收/CURRENT.json`，人读同目录 CURRENT.md。历史和旧格式仅供追溯，输入变动后重验。用 `check_pending.py --root <任务> --release` 复算当前工件、合同、规则和待办，返回候选结果。检查期间更新的运行不能被迟到结果覆盖。普通文件环境下掌握写权限的人能改记录，重大交付用分离权限的接收端。

协作时的本轮用户确认只处理当前轮次。由最后一端按本次业务结果送终验，正式发布前按接收方要求另核。工作台和接力用法见 [交接细则](handoff.md)。

正式签发由接收方管理外部 `ERP_ALLOWED_SIGNERS`、`ERP_APPROVER` 和 `ERP_APPROVAL_DIR`。公钥列表采用 OpenSSH allowed_signers 格式，批准记录保存同名 .json 和 .json.sig。签名命名空间为 `engineering-research-protocol-v1`。维护者可用 `approval_subject.py rule-release|contract-freeze|milestone|acceptance --root <任务> --out-dir <待审目录>` 生成待审对象。接收者核对象和证据后独立签发。里程碑对象另给 --milestone。

核通过规则批准、合同冻结后运行 `accept.py --require-frozen --require-lock`；最后对当前运行签发 acceptance，执行 `check_pending.py --release --formal --run-id <本次运行号>`。接收者撤回签名或原件换版时重新核准。普通试用按候选路径运行。

## v3.8 成品检查的使用条件

- **对账**。CSV 金额、状态和筛选列均须唯一。原件有重复列名、丢列或串列时先核原始导出。冻结 `where`、`period_label`、`display_unit` 与 `minor_units`。用目标金额紧邻的单位核实数量级。若指定口径，JSON 同时提供 `period_field`、`unit_field`，XLSX 提供 `period_cell`、`unit_cell`，工作表同名期间可直接定位。金额表若用复杂合并单元格、依赖公式或仅由格式显示单位，交实际阅读器复核。
- **工程**。`tests_pass.expect.entrypoint` 可以明确给交付目录内相对路径。正式验收取实际启动命令中的主脚本、模块或程序，读取对应文件摘要，按 `stdout_exact` 或 `stdout_json` 验证。只有进程退出码、内联打印预期值或纯摘要时保留候选层观察。宿主包装器、远程 API、复杂运行时动态解析的入口另交有能力的接收者核实。命令只在确认授权和目标执行环境后运行。
- **研究**。结构化主张每条单列，来源编号写在同一条末尾。多来源共同支持一条时并列多个编号。`min_claims`、`min_roots`、`min_roots_per_claim` 分别约束条目数、全局来源数和单条来源数。内容相同的本地材料合并到同一指纹。网址忽略锚点和常见推广参数，带不同业务参数的页面保留独立定位。相关材料的共同上游由 `upstream` 指明。验证者还须核对具体事实、原文、版本和因果范围。
- **数值比较**。每侧表达式只捕获一个完整数值，包含实际符号、小数和千分位。每项以同一行里就近的期间标记为准。JSON 设定期间或单位后分别指定 `source_period_field`、`claim_period_field` 或 `source_unit_field`、`claim_unit_field`。有不同口径时保留待核。
- **设计**。`objective` 仅在用户确实交付配色方案时使用 `palette`。纯色样按给定颜色对验收。页面正式接收要求浏览器测到目标节点、样本与实际阈值。动态视图、叠层、缺浏览器等无法采样的情形保留待核。
- **项目**。里程碑 `verified_by` 与接收方信任的 `ERP_APPROVER` 身份一致，`evidence` 引用实际非空工件。待复核、撤销或拒收状态需先解除。正式签收读取时再核本次里程碑批准。
- **范围与签收**。`diff_scope` 的 snapshot 模式用于正式签收时，在冻结合同的 `expect.snapshot_sha256` 填独立快照文件本身的完整 SHA-256。候选路径仍可直接读取原版本快照。`scripts/test_business380.py --self-test --json` 逐项显示五线测试输入的预期与实测依据。项目组在元数据用例中使用仅限临时夹具的签名验证替身，另由 `regression_v370.py` 复验隔离的 OpenSSH 签收流程。
