# 每日项目

在已授权写入的固定项目根，用安装后的 task_guard.py 初始化一次。在 Windows PowerShell 中，先定位当前安装版。

```powershell
$skillRoot = Join-Path $env:USERPROFILE '.workbuddy/skills/engineering-research-protocol'
$guard = Join-Path $skillRoot 'scripts/task_guard.py'
python -B -X utf8 $guard --root . --init daily-project --daily --setup-wb-hooks --hook-host cli
```

之后用日常说法派单，例如“把昨天导出的账单按项目拆开，再加一张退款汇总”。检查 PENDING 中的输入 ID、.protocol-state/intake 的事件和 TASK_FLOW.required，开新会话再派一项。重复投递同一宿主 ID 仅记一次。查看状态或点暂停要按原意响应。需要修订既有项时将输入关联其 ID。

在匿名示例测出中途汇报后有真实的下一次读取，再考虑日常项目。桌面未运行本地钩子时，改由当轮模型走 --submit 和停止前决策，标明当前为协作降级；宿主已经结束调用后，这条路径需要宿主提供恢复入口。详见 references/long-running-tasks.md。

桌面 IDE 试验时将 `--hook-host cli` 选为 `--hook-host ide`，按本机实际触发回验。复杂工作用已登记全量清单、实体证据关闭和有权端合入；共同归档接力命令见 references/handoff.md。

多端安装（v4.1.0-rc.1）：`python -B -X utf8 scripts/install.py --list-targets` 查看 WorkBuddy、Codex、DSH、豆包工作、通义千问、Kimi 六端的入口与状态；按需用 `--targets` 安装、`--check` 回读。豆包工作须用 `--doubao-skills-dir` 或 `DOUBAO_WORK_SKILLS_DIR` 显式给出其用户 Skills 目录，未给出时返回 `UNVERIFIABLE`。具体见 QUICKSTART.md。
