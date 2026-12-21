# 公开依据与适用范围

- WorkBuddy Code CLI 给出项目级配置位置、UserPromptSubmit / Stop 输入和命令钩子返回值。Stop 的 continue=false 用于将继续工作的理由交回主代理，用户主动中断时该事件可以不运行。桌面 Craft 是否执行同一接口由 W17–W19 记录。[腾讯官方文档](https://www.codebuddy.cn/docs/cli/hooks)
- Agent Skills 规范定义技能入口和渐进披露。描述、正文与条件细则分别维护。[Agent Skills](https://agentskills.io/specification)
- Anthropic 的长时 agent 工程经验描述跨窗口保存进展、增量工作和端到端验证。取其可操作做法，将待办分解和成品核验落到本地数据。[工程团队文章](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents)
- OpenAI Codex 的 AGENTS.md 文档说明指令发现、项目作用域与大小限制。每个宿主另验实际取回。[官方指南](https://developers.openai.com/codex/guides/agents-md/)
- W3C 正文对比度 AA 通常要求 4.5∶1，大字按 3∶1。选定目标节点、字号与背景之后再测量。[WCAG 2.2](https://www.w3.org/TR/WCAG22/#contrast-minimum)
- OpenSSH 的 SSH 签名与 allowed_signers 将批准文件绑定到接收方信任的身份。使用任务专用命名空间。[OpenBSD ssh-keygen](https://man.openbsd.org/ssh-keygen)
- Qwen Code 文档说明 `QWEN.md` 用户级上下文文件（`~/.qwen/QWEN.md`）与项目级读取，并兼容 `AGENTS.md`；本套件对 `qwen` 端写入全局 `QWEN.md` 受管区块，实际加载由目标宿主复核。[Qwen Code Memory](https://qwenlm.github.io/qwen-code-docs/en/users/features/memory)
- Kimi Code CLI 文档说明数据根 `~/.kimi-code/`（可用 `KIMI_CODE_HOME` 重定位）、全局指令文件 `$KIMI_CODE_HOME/AGENTS.md` 与用户 Skills 目录 `$KIMI_CODE_HOME/skills/`；本套件据此定义 `kimi` 端入口。[Kimi Code CLI 数据路径](https://kimi.moonshot.cn/code/docs/en/kimi-code-cli/configuration/data-locations.html)
- 豆包开放平台技能接入文档说明技能包与「豆包工作」中的技能形态；火山引擎 Agent 自动安装指南指出豆包工作用户 Skills 目录随客户端配置而变、Windows 路径不能照 macOS 推测。因此 `doubao` 端必须显式提供 `DOUBAO_WORK_SKILLS_DIR` 或 `--doubao-skills-dir`。[技能接入指南](https://open.doubao.com/document/doubao-developer-guide/skill-integration-guide) · [Agent 自动安装指南](http://docs.volcengine.com/docs/agent-toolkit/agent-auto-install-guide)

- OpenAI Model Spec 与 Anthropic 的 Agent 实践讨论意图澄清、最小可行流程、按风险审批和先读已有材料；本套件据此要求在待分流/必答问题处先核语境、只问会改变成果且只能由用户给出的信息，并把工具与规则交给确定性检查。[OpenAI Model Spec](https://model-spec.openai.com/2026-10-29.html) · [Anthropic Building Effective Agents](https://www.anthropic.com/research/building-effective-agents)
- GOV.UK 用户需求指南与 Microsoft Human–AI Interaction 指南强调用用户的语言理解真实目的、保留快速纠正入口与可见操作范围；本套件据此使用可纠正复述和回话分类，不设固定开场问题。[GOV.UK User Needs](https://www.gov.uk/service-manual/user-research/start-by-learning-user-needs) · [Microsoft Human-AI Interaction](https://www.microsoft.com/en-us/research/publication/guidelines-for-human-ai-interaction/)
- GitHub Spec Kit 的 clarify 工作流与 obra/Superpowers 的 brainstorming 把影响验收/合规的歧义集中澄清并回写规格；本套件据此拒绝把确认语当答案、保留已答项、让指代须回到唯一有据原件。[GitHub Spec Kit clarify](https://github.com/github/spec-kit/blob/main/templates/commands/clarify.md) · [Superpowers brainstorming](https://github.com/obra/superpowers/blob/main/skills/brainstorming/SKILL.md)

本包采用 MIT 许可，见 LICENSE。说明：上述外部文档仅在编写时用于核对路径、接口约定与工作流做法，本套件不内嵌或分发其内容。

- Ponytail（编程精简原则）：https://github.com/DietrichGebert/ponytail（MIT，commit 96608e0）。本技能 `references/coding-minimality.md`（Rule-51）提炼其工作原则要点（读调用方/复用 helper 与标准库/根因修复/避免无据抽象与依赖/保留行为并按风险测试），未复制其代码；按 MIT 许可注明归属。
