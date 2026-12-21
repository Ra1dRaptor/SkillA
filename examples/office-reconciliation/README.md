# 从对账到候选验收

复制本目录到一个独立位置。用技能内 `python scripts/accept.py --root <副本>` 重算流水与最终报表，再执行 `python scripts/check_pending.py --root <副本> --release`。预期分别为 PASS、候选逐项核验齐备（两项）。把对账单中本期字段由 105 改为 135，重验应 REJECT；旧通过结果随即失效。改回 105 再次运行。正式路径及八种检查见 references/acceptance.md。
