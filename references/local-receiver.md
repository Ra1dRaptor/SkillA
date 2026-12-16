# 本机自动接力

同一台机器上的两端可以各运行一个任务接收器。每端由操作者指定归档根、项目、任务 ID、接收角色、独立工作区和本机执行命令。接收器只领取该任务发给自己的当前可领取修订，把核验后的快照复制到本端工作区，并从独立可写的接续目录启动执行程序。双方通过共同归档传递修订，普通的生产、审核和返工由接收器继续。

## 配置两端

从已装协议的根目录或测试包解压目录运行。先用实际的 `relay.py inspect` 查项目、任务和接收角色。以下示例使用 PowerShell，替换名称和路径。两端分别在本机终端运行，使用同一归档、项目及任务。代码中展示的文件路径应当由操作者确认。

```powershell
$erpArchive = 'C:\项目归档'
$erpProject = 'demo'
$erpTask = 'audit-001'
$erpCodexWorkspace = 'C:\Codex工作区'
$erpCodexExecutable = (Get-Command codex -CommandType Application).Source
$erpCodexArgv = ConvertTo-Json -InputObject @($erpCodexExecutable) -Compress
python scripts/relay_receiver.py --archive-root $erpArchive --project $erpProject --task $erpTask `
  --agent codex --workspace $erpCodexWorkspace --adapter codex --command-json $erpCodexArgv
```

Codex 接收器使用公开的 `codex exec` stdin 文本和 JSONL 接口。执行从当前接续目录启动，使用 `workspace-write` 沙箱，并将共享归档的授权写路径限定为当前任务目录。模型及账号采用操作者已有 CLI 配置。 [Codex 非交互模式](https://developers.openai.com/codex/noninteractive)

```powershell
$erpArchive = 'C:\项目归档'
$erpProject = 'demo'
$erpTask = 'audit-001'
$erpWbWorkspace = 'C:\WorkBuddy工作区'
$erpWbExecutable = 'C:\已授权工具\codebuddy.exe'
$erpWbArgv = ConvertTo-Json -InputObject @($erpWbExecutable) -Compress
python scripts/relay_receiver.py --archive-root $erpArchive --project $erpProject --task $erpTask `
  --agent workbuddy --workspace $erpWbWorkspace --adapter workbuddy --command-json $erpWbArgv
```

WorkBuddy 角色可以使用已配置的 CodeBuddy Code 命令行。接收器调用 `-p --output-format stream-json --verbose`，把提示词送入文本 stdin。若已安装的 npm 命令是 Windows 脚本入口，可以直接在 argv 中指定 Node 可执行文件及所装 CLI 的实际 JavaScript 入口。需要读写或运行工具时先在独立夹具中核实该 CLI 的登录、模型、隔离目录和工具许可，按账户及组织采用的权限配置运行。官方文档对无头模式提及额外权限条件，Windows 桌面 Craft 使用同一任务时可用手工领取。 [CodeBuddy Code 快速入门](https://www.codebuddy.cn/docs/cli/quickstart) · [CodeBuddy Code 无头模式](https://www.codebuddy.cn/docs/cli/headless)

已有本机授权执行程序可使用 `--adapter stdin-json`。程序收一条 UTF-8 JSON，包含项目、任务、票据、接力会话 ID、接续工作区及快照路径，还有 `prompt`、`quality_route` 和相应 `commands`。程序从接续目录运行，对照快照和权限后执行。操作者可用 `--command-file` 给 UTF-8 argv 数组，文件放在接收工作区和共享归档之外。例如用可信 Python 解释器启动已有本机适配器。

`--agent` 接受统一注册表中的六端：`workbuddy`、`codex`、`dsh`、`doubao`、`qwen`、`kimi`。内置适配器只有 `codex` 与 `workbuddy`；其他端（以及任何自定义 CLI）用 `stdin-json` 并显式提供 `--adapter stdin-json --command-file <argv.json>`，由你的适配器把 JSON 中的 `prompt` 与新会话送入对应宿主 CLI。真实命令行参数与权限请以该宿主官方文档和本机帮助为准，未实测前不要写进文档当成已验证能力。

```json
["C:/Python/python.exe", "C:/已授权工具/receive_task.py"]
```

各端支持 `--from-agent` 限定允许发出修订的另一角色，允许重复指定。临时试用可用 `--expect-ticket` 限定一个已知票据。`--once` 到一轮执行后退出，可用 `--idle-timeout` 指定最长空闲秒数。持续监听适合完整生产、审核和返工链路。默认执行超时为 7200 秒，特殊任务可用 `--run-timeout` 调整，`0` 表示无此接收器执行时间限制。等待时可通过 Ctrl+C 退出。监听过程中出现关单、作废、领取失败或执行失败时，接收器退出并保留可恢复记录。

## 一次需求如何走完

1. 协调端先登记冻结目标、生产端、审核端、全部验收判据和最终工件路径。确需用户回答的事实和决定集中澄清，收到回答后继续可执行工作。
2. 生产端领取后先看只读快照中的 `HANDOFF.md`、`checkpoint.json`，再看接续目录的待办及业务工件。完成实现与可复核自检，用 `relay.py self-check` 登记全部判据，随后 `publish --to <审核端>`。返工时覆盖整批问题，重复项附根因和新证据。
3. 审核端按原要求和实物独立复验。用 `relay.py review` 一次提交全部判据和本端证据。`fail` 或 `unverifiable` 还要给期望与具体修复动作。工具发现阻断时直接产生给生产端的返工修订。生产端完成当前修订后再次交审核。记录显示 `INDEPENDENT_REVIEW_PASSED` 后执行 `relay.py publish --review`，将本次已核成品送用户终验。
4. 用户在工作台确认明确需要其决定的澄清、约定的阶段验收或最终验收。终验退回生成给原生产端的修订，两端沿同一个任务继续。外部操作及正式发布在需要时遵循原项目授权。

`self-check`、`review` 和 `publish` 均绑定当前任务、接收角色、领取 ID、工作区和票据。自动提示词会按角色给出这些命令的确切 argv。宿主自身的会话 ID 在 CLI 返回对应事件时记录于 `host_session`。协议的领取 ID 供发布与续接使用。角色沿既有计划，后续切换同一宿主的模型或会话时使用原任务的 `resume`。两端角色应分别建立独立工作会话与证据，保持当前任务约定的生产和审核分工。 [换模型与手工接力](handoff.md)

## 需要人工介入时

| 状态 | 接续动作 |
| --- | --- |
| 接收器已就绪或正在领取 | 等待自动处理。工作台显示当前修订和心跳。 |
| 接收器未启动、心跳过期或当前票据不在配置范围 | 纠正并启动已授权接收器，或在工作台复制当前接力提示词。 |
| 已限定票据，却选错本机监听角色 | 按提示在票据实际指定端启动。当前票据及领取状态保留。 |
| 快照接收者和冻结角色矛盾 | 保留现有修订，回发出端核对质检阶段、角色和原合同，使用协议支持的方式恢复到已核的可领取修订。 |
| 执行失败、超时或从原位置复工 | 核回执及现有副本后，以相同角色、工作区及票据加 `--retry-ticket <当前票据>`。种子快照、已有改动和领取身份继续使用。切至同角色桌面会话时按 `relay.py resume` 转移持有权。 |
| 工作台显示等用户回答或验收 | 从当前修订提供所需事实或作出明确决定。之后接收器继续。 |

只读命令可以核对当前任务的接收安排。

```text
python scripts/relay_receiver.py --archive-root <共同归档> --project <项目> --task <任务> --status
```

每次执行的票据、结果和日志保存在接收端工作区的 `.protocol-state/relay-receivers/`。共同归档当前任务下的 `receivers/` 保存状态和心跳，供工作台读取。工作台的接收器运行状态指向实际本机进程与最近事件。模型端是否已完成，以当前快照和验收凭据确认。

## 实测与现场验收

运行 `python scripts/test_relay_receiver.py --self-test` 可复现实测。已用独立本机进程经真实接收和 `relay.py` 命令验证普通双端接力、质量自检、独立审核退回、修复复验、最终送验、明确用户批准以及角色错配与恢复。Codex 的实际 CLI 帮助核过参数。本机 WorkBuddy 内置启动文件已做语法检查。实际模型执行、无头权限配置、账号选择和现有 Craft 桌面窗口关联留待目标环境用获授权的小任务现场验收。接收器任何使用的本机工件和工具仍遵循该任务原有权限。
