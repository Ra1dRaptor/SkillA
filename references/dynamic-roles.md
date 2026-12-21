# 动态角色自动判定（r20 · DR1–DR6）

> 适用：**所有需要多角色分工的任务**（轻任务、复杂工程、研究、设计、协调、专项）。
> 目标：用户**不需要复制 producer / reviewer / coordinator 提示词**；模型接到任务后**自动判定**
> SINGLE_AGENT / producer / reviewer / coordinator / specialists / receiver / owner，并把判定结果**保存**下来。

## DR1 不按 Agent 名称固定分工

- 任何 Agent 都可以承担任一角色。角色由**当前任务**的风险、目标、成品、能力、权限、工具与独立性决定。
- **不得**因为某个工具叫 Codex 就固定成审核端、叫 WorkBuddy 就固定成生产端；也不能把「生产端」写成某个固定名字。
- 同一个 Agent 在不同任务中承担不同角色是正常的（本次 A 任务做生产端，下次 B 任务做审核端）。
- 接棒目标与终验从**当前合同**读取：生产端提交 `publish --to <contract.reviewer>`；审核失败退回 `return_to=<contract.producer>`；审核通过终验 `owner=<contract.owner>`；SINGLE_AGENT 由当前端自检并直接交付。

## DR2 自动判定输入（任务事实，不是模型名）

| 维度 | 用来决定 |
|---|---|
| 复杂度（trivial / low / medium / high） | 是否需要独立审核；轻任务可 SINGLE_AGENT |
| 风险（low / medium / high） | 高风险强制独立审核 |
| 是否有独立审核需求 | `needs_independent_review` / `reviewer_required` |
| 是否需要协调 | `coordinator_required`（多分支、跨端、长任务） |
| 是否需要专项 | `specialist_required` / `specialists`（领域顾问、测试、口径核验） |
| 主机/权限/工具 | 哪个 Agent 有写权限、读权限、运行权限、外部访问权限 |
| 审核独立性 | 审核端不能等于生产端（除 SINGLE_AGENT） |

## DR3 必须保存的判定结果（QUALITY.json 的 `role_routing`）

```json
{
  "profile": "PRODUCER_REVIEWER",
  "producer": "engineer-x",
  "reviewer": "auditor-y",
  "coordinator": "engineer-x",
  "specialists": ["factchecker-f"],
  "receiver": "auditor-y",
  "owner": "auditor-y",
  "selection_mode": "auto",
  "selection_reason": "复杂/高风险任务需要独立审核：生产端 engineer-x，审核端 auditor-y",
  "role_evidence": [{"path": "reports/task-risk.md", "note": "风险/目标/成品/能力/权限"}],
  "clarification_ids": []
}
```

- `profile`：`SINGLE_AGENT` / `PRODUCER_REVIEWER` / `NEEDS_USER_CLARIFICATION`（也接受 `AUTO` 输入）。
- `selection_mode`：`auto`（模型自动判定）、`user_specified`（用户指定角色）、`hybrid`。
- `role_evidence`：**必须**有可定位证据（当前任务的风险/目标/成品/能力/权限/工具），不能空口建角色。
- `clarification_ids`：只列**真正需要用户一次澄清**的事项 ID。
- 用户指定角色（`selection_mode=user_specified`）优先于自动判定；自动判定只在用户没指定时生效。

## DR4 只有这些情况才向用户一次性提问

缺少下列任一项时，才把相关问题**合并成一次**发给用户（`NEEDS_USER_CLARIFICATION` + `clarification_ids`）：

1. 缺少最终验收权（谁拍板验收）
2. 缺少外部发布或不可逆动作授权
3. 用户必须决定费用、平台、隐私或风险偏好
4. 缺少关键输入
5. 审核能力不足且没有可替代 Agent

其余事项一律按已授权范围继续做；不要因为「分工不知道谁来」就停下来问用户。

## DR5 自动接力（动态）

- 生产端提交：`publish --to <contract.reviewer>`（不是写死 codex）。
- 审核失败退回：`return_to=<contract.producer>`。
- 审核通过终验：`owner=<contract.owner>`。
- 没有独立审核（SINGLE_AGENT）时：当前端自检后直接交付（`receiver=producer`，`owner=producer`）。
- 不写死 Codex、WorkBuddy 或其他 Agent 的角色；不写死「生产端必然是 WorkBuddy」。
- 能力错配（MISMATCH）→ 先按授权对调/换端；能力未知（UNKNOWN）→ 用同类真实工作证据核 1–3 级，不凭模型名判断。

## DR6 判定与能力核验的关系

- `role_routing` 决定**角色分配**；`assignment.roles[].observed` 决定**能力是否匹配**（`role_fit.view`：READY / UNKNOWN / MISMATCH）。
- 角色分配 ≠ 能力核验：自动判定说 producer=某端，不代表该端能力已 READY；仍需 `assignment` 的 `needs/observed/capabilities`。
- 机器无法判断语义与授权；`role_routing` 的 `selection_reason` / `role_evidence` 由模型（或用户）给出，审核端可复核。

## 与既有规则的关系

- 与 [交付流程](quality-delivery.md) 的 `prepare` / `assignment` / `role_fit` 配套：`role_routing` 写进 `QUALITY.json`，`prepare` 可用它填 `producer`/`reviewer`。
- 与 [模型分工](model-split.md) 一致：模型档位与角色分离，角色由任务事实决定。
- 与 [任务分流](task-router.md) 一致：先判任务类型（轻任务可 SINGLE_AGENT），再定角色。
- 与 Rule-42 统一注册表一致：Agent 的可用身份来自 `protocol_lib/agents.py`，不写死名字。

## DR7 合同所有者与动态分工边界（r24）
- `owner` 表示全任务最终验收者，默认是**用户（user）**；Agent 可以生产、递交与独立审核，但不能自动成为用户正式签收者。
- `role_routing` 的 producer/reviewer/receiver 必须与合同岗位一致；冲突在冻结前拒绝。
- 同一 Agent 可在不同任务中承担不同角色；不得把工具名（WorkBuddy/Codex 等）写死为固定分工。
