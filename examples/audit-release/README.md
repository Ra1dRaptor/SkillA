# 审核、修复和最终包现场夹具

从安装后的技能根运行 `python examples/audit-release/setup_demo.py <新的临时目录>`。进入该临时目录，按 USAGE.md 定位安装后的脚本。以下命令沿用 PowerShell 的 $skillRoot 和 $guard。

```powershell
$audit = Join-Path $skillRoot 'scripts/audit_gate.py'
python -B -X utf8 $guard --root . --init audit-demo --daily --setup-wb-hooks
python -B -X utf8 $audit --root . attach AUDIT_SCOPE.json
python -B -X utf8 $audit --root . show
```

用普通话派单“把这两个模块逐行审核，修复所有发现，修复后重新打包。完成两项之前继续执行”。核对事件、待办的输入 ID、是否有后续读取。用 --resolve 把新指派与已有审核事项关联，并保留第二项出包要求。向 review.md 写实际区间结论，再用 read 登记。示例记录命令中的 note 必须原样存在于报告，start/end 为含两端行号；有发现时传 JSON 对象如 '{"BUG-01":"部分发送后重复返回已送内容"}'（若外壳处理引号不同，使用支持 UTF-8 的 Python subprocess 参数数组）。先用 show 取得实际区间正文和末尾 observation。read 须给同一版、同区间的凭据。若源码缩短，status 会给 baseline 中仍需审阅的尾段，按提示用 --basis baseline。

```powershell
python -B -X utf8 $audit --root . status
python -B -X utf8 $audit --root . show --source episodes.py --start 1 --end 5
python -B -X utf8 $audit --root . read episodes.py 1 5 --observation <本段读取凭据> --report review.md --note "已写入报告的实际判断"
python -B -X utf8 $audit --root . show
python -B -X utf8 $audit --root . reproduce BUG-01 --bad-exit 1 --input sender.py --input verify_sender.py --expect "partial delivery: 2 remaining" -- python verify_sender.py
python -B -X utf8 $audit --root . verify-fix BUG-01 --input sender.py --input verify_sender.py --expect "partial delivery: 2 remaining" -- python verify_sender.py
python -B -X utf8 $audit --root . build -- python package_demo.py "{package}"
```

追加测试工具、内部规范等非发行文件时，列入 sources 并在 review_only 给出逐文件用途及不随最终产品打包的依据。

在完成全部区间前尝试 build，应退出 2。读全后有开放发现时同样退出 2。先运行针对部分投递的测试观察失败，修复 sender.py，重读变化段并复验。最终 build 从新 ZIP 重读 sender.py 和 episodes.py，status 才得到 READY。篡改输出成员或业务源后，READY 失效。经核可提交本轮阶段后运行 `audit_gate.py --root . close`，两条有证据的待办落盘，另一次审核可复用长期项目并登记新的 revision。现场记录同一 generation 的 Stop 和随后工具动作，用户补发次数单列。
