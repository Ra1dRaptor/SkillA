#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""思维方法按需路由器与 thinking 硬门校验器（纯标准库，不依赖 protocol_lib）。

用法：
  python scripts/thinking_router.py --stage design --task "设计并发任务队列架构"
  python scripts/thinking_router.py --stage self_check --task "审核缓存改动" --json
  python scripts/thinking_router.py --self-test
"""

from __future__ import annotations

import argparse
import json
import re
import sys

# ---------------------------------------------------------------------------
# 方法目录（23 个方法，ID 稳定，供路由、硬门校验与文档锚点共用）
# ---------------------------------------------------------------------------

METHODS = {
    "first_principles": {
        "name": "第一性原理（First Principles）",
        "summary": "剥掉行业惯例、类比与既有方案，回到不可再分的物理/逻辑事实、资源硬约束与最终目标重新推导。",
        "steps": [
            "把问题改写成『最终要达成什么可验证结果』，列出当前被当作前提的既有假设清单。",
            "逐条追问『这是物理/数学/业务硬约束，还是历史惯例/别人的做法』，剔除后者，保留可量化硬事实。",
            "只用硬事实与目标函数重新推导最少必要路径，并指出与常规做法的差异及理由。",
        ],
        "question": "剥掉经验类比和现有实现后，这件事不可再分的基本事实、硬约束与最终可验证目标是什么？",
        "output_hint": "列出 2-4 条可量化的底层事实/约束，指出被推翻的惯性假设，以及由此重新推导出的目标路径。",
        "fake_example": "finding=已用第一性原理分析；decision_change=按本质办事",
    },
    "adversarial_review": {
        "name": "对抗式审查（Red Team / Adversarial Review）",
        "summary": "站在攻击者、挑刺审核者与极端用户立场，主动寻找能击穿当前方案、代码或论据的具体反例。",
        "steps": [
            "列出本产物最依赖的 3 个信任假设（输入合法、时序确定、权限完备、数据已就绪等）。",
            "针对每条假设构造具体攻击输入、异常时序或矛盾证据，给出能触发的最小复现路径。",
            "逐条给出拦截位置（代码校验、测试用例、证据补强或判据收紧），不只在口头上提醒注意。",
        ],
        "question": "如果我是故意让它失败的黑客或最苛刻审核员，我会用哪几个具体输入、时序或反例击穿它？",
        "output_hint": "写出至少 2 个具体攻击向量/反例及其触发条件，并对应到新增的防御代码、校验门或测试用例。",
        "fake_example": "finding=已做对抗审查未发现漏洞；decision_change=代码没问题通过",
    },
    "pdca": {
        "name": "PDCA / PDCAR 循环（Plan-Do-Check-Act/Review）",
        "summary": "计划—执行—检查—处理/复盘闭环：每轮返工必须对照判据验证、处理根因并把教训固化为下轮检查项。",
        "steps": [
            "Plan：把本轮要消除的失败项写成可测量目标与验收判据，Do：只做针对根因的最小修改。",
            "Check：实际运行测试/门禁/命令，记录真实输出与判据差异，严禁未运行就宣称修复。",
            "Act/Review：根因未除则调整方案进入下一轮；已消除则把该失败模式写入自检清单或回归测试防再犯。",
        ],
        "question": "上一轮具体败在哪条判据、本轮根因改法是什么、用什么命令验证、如何把新教训固化防再犯？",
        "output_hint": "写明上轮失败判据→本轮根因修改点→实际验证命令与结果→新增的预防检查项/回归测试。",
        "fake_example": "finding=本轮继续优化；decision_change=再试一次看看效果",
    },
    "ponytail": {
        "name": "Ponytail 最小充分精简门（Ponytail / CM1–CM5）",
        "summary": "满足需求的最少可读可维护实现：先读调用方、复用 helper 与标准库、修根因不叠补丁、不无据抽象、保留校验与测试。",
        "steps": [
            "CM1/CM2：先读受影响代码、调用方与测试，按『现有 helper→标准库→已装依赖』顺序确认能复用什么。",
            "CM3/CM4：确认改的是根因而非表层补丁，删掉为『未来可能用』预留的抽象层、配置项与包装层。",
            "CM5：核对未误删校验、异常处理与安全逻辑，运行受影响调用方测试并交代剩余限制。",
        ],
        "question": "改动范围内哪些现有 helper/标准库可直接复用、最小根因修改点在哪、哪些抽象其实没必要加？",
        "output_hint": "指明复用的现有函数/标准库、实际改动文件与函数、拒绝添加的无据抽象、保留的校验与运行的测试。",
        "fake_example": "finding=已遵循最小实现；decision_change=少写点代码保持简洁",
    },
    "premortem": {
        "name": "预尸检（Pre-mortem）",
        "summary": "假设交付已经上线翻车或被验收打回，倒推最可能致死的失败路径并提前埋设防线。",
        "steps": [
            "设定时间锚点『一周后交付物在真实环境彻底失败/用户拒收』，写出 3 个最可信的具体死因。",
            "按『发生概率×杀伤力』排序，挑出最可能且当前毫无防护的前 2 条死因。",
            "为每条死因指定一个交付前可执行的检查动作、兜底逻辑或监控/回滚开关。",
        ],
        "question": "假设这次交付上线后三天就翻车被打回，最可能的 3 个具体死因是什么、今天先堵哪一个？",
        "output_hint": "列出具体死因场景（非笼统的『质量不好』）、早期预警信号，以及对应的预防检查或兜底开关。",
        "fake_example": "finding=预想了可能失败；decision_change=到时候小心点",
    },
    "inversion": {
        "name": "逆向思维（Inversion）",
        "summary": "先研究『怎样一定会把这件事搞砸』，再把所有必败路径逐条排除，反过来逼近成功。",
        "steps": [
            "反向提问：如果要保证本次任务失败/返工，最有效率的 3 种做法是什么（如漏读需求、硬编码、跳过边界）。",
            "检查当前方案或习惯里是否已经包含了上述必败动作。",
            "把每条必败动作改写成一条明确禁令或必查项，落到执行步骤里。",
        ],
        "question": "怎样做一定会把这个任务搞砸？当前计划里是否正暗含其中哪几条，如何逐条封堵？",
        "output_hint": "列出 2-3 条『必败配方』与当前方案的对照结果，给出对应的禁令或强制检查步骤。",
        "fake_example": "finding=反过来想过了；decision_change=避免失败因素",
    },
    "five_whys": {
        "name": "5 Whys 根因分析（Five Whys）",
        "summary": "对失败现象连续追问为什么，穿透表层症状直达可干预的系统性根因，避免头痛医头。",
        "steps": [
            "写下客观失败现象（附报错、命令输出或判据），问第 1 个为什么并得到有证据的直接原因。",
            "对上一层原因继续追问为什么，直到落在流程、契约、假设或机制缺陷上（通常 3-5 层）。",
            "区分根因与诱因，针对最底层可干预原因改机制，并验证同因引发的其他症状是否一并消失。",
        ],
        "question": "这次失败/反复 bug 的现象沿因果链往下追 3-5 层，最深层的机制性根因是什么，有何证据？",
        "output_hint": "写出『现象→因为…→因为…→根因…』链条及每步证据，说明针对根因改了什么而非只掩盖症状。",
        "fake_example": "finding=原因是不小心写错了；decision_change=下次仔细一点",
    },
    "mece": {
        "name": "MECE 拆解（Mutually Exclusive, Collectively Exhaustive）",
        "summary": "把复杂目标拆成相互独立、完全穷尽的子项，保证不重叠、不漏项、一次拆全不挤牙膏。",
        "steps": [
            "选定一个清晰的第一层分类维度（如按模块、按用户旅程阶段、按输入类别或按风险源）。",
            "列出该维度下所有子项，两两检查是否有交集，合并重叠项或重新切分边界。",
            "检查子项合集是否覆盖全部目标与边界情况（含异常分支），并为每个子项指定验收产出。",
        ],
        "question": "按什么单一维度拆解能把任务拆成互不重叠且合起来 100% 覆盖目标的子项，有没有漏掉异常分支？",
        "output_hint": "给出分类维度、完整子项清单（互不重叠）与覆盖性核对结论，标明每项对应的交付物。",
        "fake_example": "finding=已分类整理；decision_change=分模块推进",
    },
    "second_order": {
        "name": "二阶思维（Second-Order Thinking）",
        "summary": "不只看直接结果，继续推演后续反应、长期副作用、指标博弈与连锁后果。",
        "steps": [
            "写出一阶直接结果（马上得到的好处或改动效果）。",
            "追问『然后呢』：用户、上下游系统、团队成员会如何适应/博弈这个改动，一周后和一月后各会怎样。",
            "为不可接受的二阶副作用提前设计约束、熔断条件或反向指标。",
        ],
        "question": "这个决定一阶见效快，但二阶/三阶会引发什么适应行为、指标异化或长期连锁副作用？",
        "output_hint": "写出至少一条完整的『直接结果→后续反应→长期副作用』链条，以及针对二阶后果的防护设计。",
        "fake_example": "finding=考虑了长远影响；decision_change=兼顾短期和长期",
    },
    "hypothesis_falsification": {
        "name": "假设驱动与可证伪实验（Hypothesis & Falsification）",
        "summary": "把模糊判断写成可被证据推翻的明确假设，设计最小实验优先证伪它，而不是收集顺耳证据。",
        "steps": [
            "把当前判断改写成可证伪命题：『若 X 成立，则在条件 C 下观测指标 M 必然满足阈值 T』。",
            "设计成本最低、区分度最高的最小实验（单变量对照、最小复现脚本或查询），先去尝试推翻它。",
            "根据实验结果判定假设成立、被推翻或证据不足；被推翻立即换假设，不硬拗解释。",
        ],
        "question": "当前关键假设是什么、出现什么具体观测结果就能证明它错了、最小证伪实验怎么跑？",
        "output_hint": "写出可证伪假设命题、证伪条件、执行的最小实验与真实观测数据及判定结论。",
        "fake_example": "finding=假设应该可行；decision_change=试试看行不行",
    },
    "reversibility": {
        "name": "可逆/不可逆与双向门决策（Reversibility / Two-Way Door）",
        "summary": "区分可低成本撤回的双向门与难撤回的单向门：双向门快速试错，单向门先建快照、备份与回滚路径。",
        "steps": [
            "判断本决策撤回需要付出多大代价（改一行配置即可撤回=双向门；删库、覆盖唯一原件、公开推送=单向门）。",
            "双向门：设定短周期验证指标直接小步快跑；单向门：先列出影响面并冻结不可逆操作清单。",
            "对单向门补齐可逆化措施（备份、快照、灰度、dry-run、事务、回滚脚本）后再执行。",
        ],
        "question": "这个动作是双向门还是单向门？一旦做错撤回成本多大，是否已备好备份/dry-run/回滚路径？",
        "output_hint": "明确标注可逆或不可逆、撤回成本、影响范围，以及执行前落实的备份/快照/dry-run/回滚步骤。",
        "fake_example": "finding=注意风险可逆；decision_change=谨慎操作",
    },
    "contract_boundary": {
        "name": "契约式设计与接口边界（Design by Contract / Interface Boundary）",
        "summary": "明确每个接口的前置条件、后置保证、异常契约、输入输出边界与资源清理责任，防止跨边界误解。",
        "steps": [
            "列出本次改动涉及的所有跨函数/跨模块/跨进程边界（函数签名、API、文件、消息、子进程）。",
            "为每个边界写清前置条件（调用方保证什么）、后置保证（被调方返回什么）、异常与超时语义。",
            "明确边界上的资源清理责任方（句柄、锁、临时文件谁创建谁释放）与非法输入拒绝位置。",
        ],
        "question": "改动涉及哪些接口与信任边界，前置/后置条件、异常语义和资源释放责任各归哪一方？",
        "output_hint": "给出关键接口的前置条件、返回契约、抛错/异常约定与清理责任方，以及对应的边界断言位置。",
        "fake_example": "finding=检查了接口；decision_change=保证接口正常",
    },
    "invariant_state": {
        "name": "不变量与状态机思维（Invariant & State Machine）",
        "summary": "先定义任何时刻都必须成立的不变量与合法状态迁移图，确保并发、重试、中断恢复下状态不腐坏。",
        "steps": [
            "列出系统关键状态集合与允许的状态迁移边（如 pending→running→done/failed），标出非法迁移。",
            "提炼 2-4 条核心不变量（如『库存不为负』『同一任务最多一个执行者』），检查每个迁移是否保持它。",
            "针对重试、超时、并发竞争与中途崩溃，设计幂等键、原子操作、锁粒度或补偿恢复机制。",
        ],
        "question": "哪些核心不变量绝不能破？状态迁移在并发、重试、超时和中途崩溃下会不会进入脏状态？",
        "output_hint": "列出核心不变量、合法状态迁移与非法迁移、幂等/原子/锁机制，以及对应的并发或恢复测试。",
        "fake_example": "finding=状态逻辑没问题；decision_change=注意并发安全",
    },
    "equivalence_boundary_test": {
        "name": "等价类划分与边界值测试（Equivalence Partitioning & Boundary Value）",
        "summary": "把无限输入域切成行为等价类，重点攻击等价类边界、空值/极值/非法值与阴性对照，用最少的用例覆盖最多的失效面。",
        "steps": [
            "按输入特征划分有效等价类与无效等价类（类型、长度、范围、编码、空/满、并发数）。",
            "为每类取代表值与恰好边界值（min-1/min/min+1、max-1/max/max+1、0、空串、None、超长、乱序）。",
            "补阴性对照（明确应被拒绝或报错的输入），断言不仅『能跑』而且『拒绝正确、不静默出错』。",
        ],
        "question": "输入域的有效/无效等价类有哪些，最易出错的临界边界值与阴性对照用例是否都真实测过？",
        "output_hint": "列出划分的等价类、挑出的具体边界测试值与阴性对照用例，以及实际运行结果。",
        "fake_example": "finding=已测边界情况；decision_change=补充测试用例",
    },
    "fmea": {
        "name": "失效模式与影响分析（FMEA）",
        "summary": "系统枚举各组件失效模式，按严重度 S×发生度 O×可探测度 D 评估风险优先级，优先处置高风险失效。",
        "steps": [
            "列出关键步骤/组件的可能失效模式（超时、脏数据、部分写入、依赖不可用、权限失效）。",
            "对每种失效模式评估严重度 S、发生度 O、可探测度 D（各 1-5 分），算风险优先数 RPN=S×O×D。",
            "优先处理高 S 或高 RPN 项：通过降发生度（预防）或升可探测度（断言/监控/告警）落到具体措施。",
        ],
        "question": "哪个环节失效后果最严重又最难被发现？它的 S×O×D 风险等级对应的预防与探测手段是什么？",
        "output_hint": "给出 Top 失效模式清单、S/O/D 评分或排序理由、以及针对最高风险项新增的预防和探测措施。",
        "fake_example": "finding=分析了潜在失效；decision_change=加强风险管控",
    },
    "occam": {
        "name": "奥卡姆剃刀（Occam's Razor）",
        "summary": "在同样能解释现象、满足判据的方案中，优先选假设最少、机制最简单、最可验证的那个。",
        "steps": [
            "列出当前对问题成因或实现方案的候选解释，剔除与已知事实矛盾的选项。",
            "比较剩余候选各自依赖的额外假设数量与新增组件数量。",
            "选假设最少且足以满足验收判据的解释/方案，把多出来的假设列为待验证项而非默认成立。",
        ],
        "question": "能用更少假设和更简单机制解释现象、满足判据的最简方案是哪个，多出来的复杂度换来什么实证收益？",
        "output_hint": "对比至少 2 个候选解释/方案的假设数量，说明为何选最简方案及其适用边界。",
        "fake_example": "finding=选择简单方案；decision_change=从简处理",
    },
    "tradeoff_matrix": {
        "name": "加权决策矩阵（Weighted Trade-off Matrix）",
        "summary": "把选型争议转化为明确的评价维度、权重与打分，量化权衡各候选方案的得失与适用条件。",
        "steps": [
            "列出 2-4 个真实候选方案（含『不改/维持现状』基线）和 4-6 个与目标强相关的评价维度。",
            "按用户目标给维度分配权重（总和 100%），说明为什么这个维度比那个更重要。",
            "给各候选逐项打分并算加权总分，同时写明最终选择依赖的关键前提（权重敏感性）。",
        ],
        "question": "候选方案各是什么、决定胜负的 4-6 个维度与权重怎么定、量化对比后选谁且对哪个权重最敏感？",
        "output_hint": "列出评价维度与权重、各方案得分对比表（文字或表格）与最终选择及敏感前提。",
        "fake_example": "finding=对比了优缺点；decision_change=选最合适的方案",
    },
    "constraint_theory": {
        "name": "约束理论（Theory of Constraints, TOC）",
        "summary": "系统产出由最窄瓶颈决定；先定位并疏通瓶颈、让其他环节迁就瓶颈节奏，而非平均用力优化非瓶颈。",
        "steps": [
            "识别端到端链条中排队最长、利用率最满或吞吐最低的环节（瓶颈），用数据证明而非凭感觉猜。",
            "挖掘瓶颈潜能（减少瓶颈空转、取消重复工作、给瓶颈减负），其他非瓶颈环节主动让路。",
            "若瓶颈仍在再考虑扩产能/加资源；疏通后重新测量吞吐，确认瓶颈没有转移到别处。",
        ],
        "question": "当前限制整体性能/吞吐/交付速度的唯一首要瓶颈在哪，用什么数据证明，怎么给它减负？",
        "output_hint": "给出瓶颈位置与实测证据（耗时占比、队列长度、profiling 数据）及针对瓶颈的减负措施。",
        "fake_example": "finding=排查了性能问题；decision_change=优化慢的地方",
    },
    "fermi": {
        "name": "费米估算（Fermi Estimation）",
        "summary": "把看似无法回答的规模、容量、成本问题拆成若干可估因子做数量级估算，先做 sanity check 防止拍脑袋。",
        "steps": [
            "把目标量写成基本因子的乘积或加和（如 QPS=日活×人均请求/86400×峰值系数）。",
            "给每个因子取有依据的合理值与上下界，算出基准值和最坏/最好数量级区间。",
            "拿估算结果与方案配置（内存、磁盘、并发数、预算）对照，判断现有设计是否差了一个数量级。",
        ],
        "question": "规模/容量/成本的数量级是多少（写出因子分解与数值区间），当前方案资源配置跟它差几个数量级？",
        "output_hint": "给出估算公式、各因子取值与依据、最终数量级区间，以及据此校准的配置或预算结论。",
        "fake_example": "finding=大概估算了一下；decision_change=容量应该够",
    },
    "bayesian_update": {
        "name": "概率思维与贝叶斯更新（Bayesian Update）",
        "summary": "用先验概率加新证据强度动态校准置信度，区分强证据（能大幅改判）与弱噪声（几乎不改判）。",
        "steps": [
            "给出对关键命题的先验判断（如『是缓存问题』约 60%）及先验依据。",
            "评估新到证据的似然比：若假设为真/为假看到该证据的概率各是多少（报错堆栈 vs 用户随口描述）。",
            "更新后置信度并决定下一步：置信度够高就行动，仍低则去找能最大区分假设的证据。",
        ],
        "question": "目前对各可能原因的置信度各是多少，新证据是强信号还是弱噪声，什么证据能最大幅度改变判断？",
        "output_hint": "写出先验置信度→关键证据及其区分力→更新后置信度→据此采取的验证或决策动作。",
        "fake_example": "finding=可能性比较大；decision_change=按概率高的处理",
    },
    "systems_feedback": {
        "name": "系统思考与反馈回路（Systems Thinking & Feedback Loops）",
        "summary": "看见要素之间的因果回路、调节/增强反馈与时间延迟，避免局部干预被系统反弹抵消。",
        "steps": [
            "画出问题相关的核心变量与因果箭头，标出增强回路（滚雪球）与调节回路（负反馈纠偏）。",
            "标出反馈延迟（如改代码到线上指标显现隔了 24 小时），识别因延迟导致的过度反应/震荡。",
            "找到杠杆点（改规则、改信息流或改目标），并设定观察完整延迟周期后再调参的纪律。",
        ],
        "question": "问题背后存在什么增强/调节反馈回路和时间延迟，局部干预会不会在延迟后引发系统反弹？",
        "output_hint": "描述关键反馈回路（含正负号与延迟）及杠杆点干预位置，说明如何避免超调震荡。",
        "fake_example": "finding=系统性地看了问题；decision_change=综合考虑全局",
    },
    "pareto": {
        "name": "帕累托 80/20 法则（Pareto Principle）",
        "summary": "识别贡献 80% 价值、风险或失败量的关键 20% 少数因子，把精力优先压在最高杠杆处。",
        "steps": [
            "列出问题项、缺陷项或价值项的全集，按影响（失败次数、用户价值、风险敞口）排序并量化占比。",
            "找出累计贡献约 80% 的前 20% 关键少数，明确它们为什么比其他项更关键。",
            "把本轮核心资源优先投给关键少数，对其余长尾项明确降级、延后或只做底线保护。",
        ],
        "question": "哪 20% 的关键子项贡献了 80% 的失败风险或用户价值，本轮有限精力先死磕哪几项？",
        "output_hint": "给出排序依据（数据或影响评估）、锁定的关键少数清单，以及对长尾项的取舍安排。",
        "fake_example": "finding=抓住了重点；decision_change=优先做重要的事",
    },
    "aar": {
        "name": "AAR 复盘（After Action Review）",
        "summary": "对照『预期目标 vs 实际结果』，复盘差异根因并沉淀成下次可直接执行的规则、模板或检查单。",
        "steps": [
            "如实写下原本预期发生什么（判据/时间/质量目标）与实际发生了什么（附客观证据）。",
            "分析造成差异的可控原因（准备不足、假设错误、检查缺失）与外部原因，区分运气与能力。",
            "把教训改写成下次触发即执行的 SOP 规则、模板字段或自动化检查项，并指明落点文件。",
        ],
        "question": "预期与实际差在哪、最可控的那条原因是什么、下次用什么具体规则或检查项保证不再踩坑？",
        "output_hint": "写出预期 vs 实际对照、1-2 条可控根因，以及沉淀到哪个文档/脚本/检查单的具体规则文本。",
        "fake_example": "finding=做了复盘总结；decision_change=吸取经验教训",
    },
}

# ---------------------------------------------------------------------------
# 阶段基线与按需触发规则
# ---------------------------------------------------------------------------

STAGES = ("intake", "design", "implement", "self_check", "review", "repair", "handoff")

_STAGE_BASELINE = {
    "intake": ["first_principles", "reversibility"],
    "design": ["first_principles", "reversibility"],
    "implement": ["ponytail", "contract_boundary"],
    "self_check": ["adversarial_review", "premortem"],
    "review": ["adversarial_review", "first_principles"],
    "repair": ["pdca", "five_whys"],
    "handoff": ["first_principles", "mece"],
}

_STAGE_WHY = {
    "intake": "intake 基线：先拆穿惯性假设、对准最终硬目标，并判断动作可逆性以决定推进节奏。",
    "design": "design 基线：方案须从基本事实与硬约束推导，且关键架构决策须区分可逆与不可逆代价。",
    "implement": "implement 基线：实现必须走 Ponytail 最小充分精简门，并守稳接口契约与异常/清理边界。",
    "self_check": "self_check 基线：自检不是报喜，必须用红队视角攻击产物并对上线翻车做预尸检。",
    "review": "review 基线：独立审核以对抗式审查找反例、以第一性原理核对最终目标与判据是否真达成。",
    "repair": "repair 基线：返工轮必须用 PDCA/PDCAR 做验证闭环、用 5 Whys 修根因而非叠补丁。",
    "handoff": "handoff 基线：交接前回到最终目标核对交付完整度，并用 MECE 一次说清状态、遗留与下一步。",
}

# 主触发规则（按优先级排列；在前面的规则先占用最多 5 个名额）
_TRIGGERS = [
    (
        "tradeoff_matrix",
        r"架构|选型|方案对比|技术栈|多方案|权衡|architecture|tech\s*stack|trade[- ]?off|compare\s+options",
        "架构/选型对比",
        "任务命中信号『架构/选型/方案对比』，需用加权维度量化比较候选方案而非凭感觉拍板",
    ),
    (
        "constraint_theory",
        r"性能|很慢|太慢|\b慢\b|瓶颈|并发卡|卡顿|吞吐|延迟高|performance|bottleneck|throughput|latency",
        "性能/瓶颈/吞吐",
        "任务命中信号『性能/慢/瓶颈/吞吐』，需先定位并疏通首要约束瓶颈而非平均优化",
    ),
    (
        "five_whys",
        r"根因|原因不明|反复出现|修了又好|再次失败|屡屡|root\s*cause|recurring|keeps\s+failing",
        "根因/反复失败",
        "任务命中信号『根因/反复出现/修了又好』，需穿透表层症状追到机制性根因",
    ),
    (
        "equivalence_boundary_test",
        r"边界|异常输入|漏测|等价类|极值|越界|edge\s*case|boundary|fuzz|off[- ]by[- ]one",
        "边界/异常输入/漏测",
        "任务命中信号『边界/异常输入/漏测』，需用等价类与边界值及阴性对照补齐测试盲区",
    ),
    (
        "fmea",
        r"隐藏问题|失效模式|潜在失效|\bfmea\b|风险优先级|failure\s*mode",
        "隐藏问题/失效模式",
        "任务命中信号『隐藏问题/失效』，需按严重度与可探测度排序排查高优先失效模式",
    ),
    (
        "fermi",
        r"估算|规模|容量|成本|数量级|预算|多少人|多大并发|estimate|estimation|capacity|cost|budget|magnitude",
        "估算/规模/成本/预算",
        "任务命中信号『估算/规模/容量/成本』，需做数量级 sanity check 校准方案配置",
    ),
    (
        "bayesian_update",
        r"不确定|概率|置信|可能原因|说不定|疑似|uncertain|probabilit|confidence|likely|maybe",
        "不确定/概率/置信",
        "任务命中信号『不确定/概率/置信』，需用先验与新证据区分力校准置信度",
    ),
    (
        "reversibility",
        r"发布|上线|删除|迁移|覆盖|不可逆|回滚|删库|release|deploy|delet|migrat|overwrit|irreversib|rollback",
        "发布/上线/删除/迁移",
        "任务命中信号『发布/上线/删除/迁移/覆盖』，涉及高撤回成本动作须先落实备份与回滚路径",
    ),
    (
        "invariant_state",
        r"状态|流程|幂等|竞态|锁|重试|并发|state|workflow|idempoten|race|mutex|\block\b|retry|concurren",
        "状态/并发/幂等/竞态/锁/重试",
        "任务命中信号『并发/幂等/状态/重试』，需排查竞态与状态一致性、保证核心不变量",
    ),
    (
        "second_order",
        r"长期|指标|副作用|连锁|后续影响|long[- ]term|metric|side[- ]effect|chain\s+reaction",
        "长期/指标/副作用",
        "任务命中信号『长期/指标/副作用』，需推演后续适应行为与二阶连锁后果",
    ),
    (
        "aar",
        r"复盘|总结教训|经验教训|retrospective|lessons\s+learned|\baar\b|postmortem|post-mortem",
        "复盘/总结教训",
        "任务命中信号『复盘/总结教训』，需对照预期与实际把教训沉淀为可执行规则",
    ),
    # 扩展触发：让其余目录方法在明确语境下也能被按需调出
    (
        "inversion",
        r"逆向|反着来|怎么搞砸|避坑|inversion|backwards",
        "逆向/避坑",
        "任务命中信号『逆向/避坑』，先列必败做法再逐条排除",
    ),
    (
        "hypothesis_falsification",
        r"假设验证|可证伪|验证假设|实验验证|hypothes|falsif",
        "假设/可证伪实验",
        "任务命中信号『假设验证』，需设计最小实验优先尝试证伪",
    ),
    (
        "occam",
        r"太复杂|过度设计|简化方案|奥卡姆|over[- ]?engineer|simplest|occam",
        "方案过度复杂",
        "任务命中信号『复杂/过度设计』，需用奥卡姆剃刀保留最少假设的可行解",
    ),
    (
        "systems_feedback",
        r"反馈回路|系统思考|震荡|放大效应|连锁反应|feedback\s*loop|systemic",
        "反馈回路/系统放大",
        "任务命中信号『反馈/震荡』，需分析反馈回路与时间延迟",
    ),
    (
        "pareto",
        r"优先级|二八|80/20|帕累托|抓重点|prioriti[sz]|pareto",
        "优先级/抓重点",
        "任务命中信号『优先级』，需按 80/20 锁定高杠杆少数项",
    ),
    (
        "fmea_extra_marker",
        r"a^",  # 永不命中占位，避免重复键歧义
        "",
        "",
    ),
]

# 清理扩展触发占位项
_TRIGGERS = [t for t in _TRIGGERS if t[0] != "fmea_extra_marker"]

_REVIEW_FAIL_RE = re.compile(
    r"失败|阻断|退回|未过|不过|打回|报错|缺陷|bug|fail|reject|block|review\s*(未过|没过|失败)",
    re.IGNORECASE,
)

_PLACEHOLDER_RE = re.compile(
    r"^(已思考|思考过|已考虑|已应用|已使用|做了|无|没有|暂无|不知道|待定|n/?a|null|none|tbd|todo|ok|okay|好的?|可以|符合要求|符合预期|没问题|通过)[。\.!！\s]*$",
    re.IGNORECASE,
)

_PLACEMENT = {
    "intake": 'prepare / intake 请求 JSON 顶层的 "thinking" 字段（prepare/intake 阶段）',
    "design": 'design（或 prepare 中 design 环节）请求 JSON 顶层的 "thinking" 字段',
    "implement": 'implement / 实现提交请求 JSON 顶层的 "thinking" 字段',
    "self_check": 'self-check 请求 JSON 顶层的 "thinking" 字段',
    "review": 'review 请求 JSON 顶层的 "thinking" 字段',
    "repair": 'repair 请求 JSON 顶层的 "thinking" 字段',
    "handoff": "handoff 请求 JSON 顶层的 \"thinking\" 字段",
}

_MAX_METHODS = 5
_MAX_APPLIED = 8


def _normalize_stage(stage: str) -> str:
    return stage if stage in _STAGE_BASELINE else "intake"


def _task_brief(text: str) -> str:
    compact = re.sub(r"\s+", " ", (text or "")).strip()
    return compact[:60] + ("…" if len(compact) > 60 else "")


def _method_item(mid: str, why: str, text: str = "", trigger_label: str = "") -> dict:
    m = METHODS[mid]
    brief = _task_brief(text)
    q = m["question"]
    if brief:
        q = f"针对当前任务「{brief}」：{q}"
    if trigger_label:
        why = f"{why}（本轮命中：{trigger_label}）"
    return {
        "id": mid,
        "name": m["name"],
        "why": why,
        "question": q,
        "min_length": 14,
    }


def required_methods(
    stage: str,
    text: str = "",
    domain: str = "engineering",
    deliverable: str = "implementation",
) -> list[dict]:
    """返回当前阶段与任务文本需要的思维方法列表（基线为前缀、去重保序、总数 ≤5）。"""
    norm_stage = _normalize_stage(stage)
    text = text or ""
    baseline_ids: list[str] = list(_STAGE_BASELINE[norm_stage])

    if norm_stage == "self_check":
        if domain == "engineering" or deliverable == "implementation":
            if "equivalence_boundary_test" not in baseline_ids:
                baseline_ids.append("equivalence_boundary_test")
        if deliverable == "implementation":
            if "ponytail" not in baseline_ids:
                baseline_ids.append("ponytail")
    elif norm_stage == "review":
        if _REVIEW_FAIL_RE.search(text):
            baseline_ids.append("five_whys")
        if deliverable == "implementation":
            baseline_ids.append("equivalence_boundary_test")

    # 去重并保持基线前缀顺序
    base_unique: list[str] = []
    for mid in baseline_ids:
        if mid not in base_unique:
            base_unique.append(mid)

    items: list[dict] = []
    reasons: dict[str, str] = {}
    for mid in base_unique:
        why = _STAGE_WHY[norm_stage]
        if norm_stage == "self_check" and mid == "equivalence_boundary_test":
            why = "self_check 工程/实现基线：必须按等价类与边界值做阴性对照实测，不能只跑 happy path。"
        elif norm_stage == "self_check" and mid == "ponytail":
            why = "self_check 实现类交付基线：对照 Ponytail 精简门核查是否最小充分、复用现有 helper、修根因且无顺手改动/无据抽象。"
        elif norm_stage == "review" and mid == "five_whys":
            why = "review 文本命中失败/阻断/退回信号：审核须追根因，确认上轮缺陷被真正消除而非换处复发。"
        elif norm_stage == "review" and mid == "equivalence_boundary_test":
            why = "review 实现交付基线：独立核对实现方是否覆盖边界值与无效等价类用例。"
        items.append(_method_item(mid, why, text))
        reasons[mid] = why

    # 按需关键词追加（不超过 _MAX_METHODS 个）
    for mid, pattern, label, trigger_why in _TRIGGERS:
        if len(items) >= _MAX_METHODS:
            break
        match = re.search(pattern, text, re.IGNORECASE)
        if not match:
            continue
        if mid in reasons:
            # 已在基线中的方法不重复添加，但把任务触发原因写进 why
            for it in items:
                if it["id"] == mid:
                    if label not in it["why"]:
                        it["why"] = f"{it['why'].rstrip('。；')}；另{trigger_why}"
                    break
            continue
        reasons[mid] = trigger_why
        items.append(_method_item(mid, trigger_why, text))

    return items[:_MAX_METHODS]


_BOILERPLATE_FULL_RES = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"^(本次)?(已经|已)?(认真|仔细|充分|全面)?思考(过|过了|了)?[，,、\s]*(结果|一切|所有|整体)?(都)?(全部|基本|完全)?(符合预期|符合要求|满足要求|没问题|通过|正常)$",
        r"^(已经|已)?按(照|)(相关|既定|原|既有|之前)?(要求|标准|规范)(执行|检查|处理|修改)?(完毕|完成)?[，,、\s]*(一切|结果)?(均|都)?(符合预期|符合要求|正常|无误)$",
        r"^(只需|仅需)?按(要求|标准)(确认|检查)?(一切|结果)?(符合预期|正常|无误)(即可|就行)?$",
    )
)


def _nfkc(value: str) -> str:
    import unicodedata
    return unicodedata.normalize("NFKC", value)


def _canon_text(value: str) -> str:
    return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", _nfkc(value).lower())


def _is_placeholder(value: str) -> bool:
    s = _nfkc(value).strip()
    compact = re.sub(r"\s+", " ", s)
    if _PLACEHOLDER_RE.match(value.strip()) or _PLACEHOLDER_RE.match(s):
        return True
    if any(p.match(compact) for p in _BOILERPLATE_FULL_RES):
        return True
    canon = _canon_text(s)
    if len(canon) < 6:
        return True
    return False


def validate_thinking(
    stage: str,
    text: str,
    record,
    domain: str = "engineering",
    deliverable: str = "implementation",
) -> dict:
    """硬门校验模型提交的 thinking 记录；不合格抛 ValueError（中文具体原因）。"""
    if not isinstance(record, dict):
        raise ValueError(
            f"thinking 记录必须是 JSON 对象（dict），实际收到 {type(record).__name__}。"
        )
    applied = record.get("applied")
    if not isinstance(applied, list) or not applied:
        raise ValueError("thinking.applied 必须是非空数组（list），至少填写本阶段必需的思维方法记录。")

    norm_stage = _normalize_stage(stage)
    declared_stage = record.get("stage")
    if isinstance(declared_stage, str) and declared_stage.strip() and _normalize_stage(declared_stage) != norm_stage:
        raise ValueError(
            f"thinking 记录声明的 stage={declared_stage!r} 与当前校验阶段 {norm_stage!r} 冲突，拒绝提交。"
        )
    required = required_methods(stage, text or "", domain, deliverable)
    required_ids = [m["id"] for m in required]

    seen_ids = []
    normalized = []
    decision_changes = {}
    for idx, entry in enumerate(applied):
        if not isinstance(entry, dict):
            raise ValueError(f"thinking.applied[{idx}] 必须是对象（dict），包含 id/trigger/finding/decision_change。")
        mid = entry.get("id")
        if not isinstance(mid, str) or mid not in METHODS:
            raise ValueError(
                f"thinking.applied[{idx}] 的 id={mid!r} 不在思维方法目录内（未知方法 id），"
                f"可用 id 参见 scripts/thinking_router.py 的 METHODS。"
            )
        m = METHODS[mid]

        trigger = entry.get("trigger")
        finding = entry.get("finding")
        decision_change = entry.get("decision_change")
        if not isinstance(trigger, str) or len(trigger.strip()) < 4:
            raise ValueError(
                f"方法 {mid} 的 trigger 不合格：必须是字符串且 strip 后 ≥4 字，写清什么具体信号触发使用它。"
            )
        if not isinstance(finding, str) or len(finding.strip()) < 14:
            raise ValueError(
                f"方法 {mid} 的 finding 不合格：必须是字符串且 strip 后 ≥14 字，写出得出的具体结论/发现（当前值={finding!r}）。"
            )
        if not isinstance(decision_change, str) or len(decision_change.strip()) < 10:
            raise ValueError(
                f"方法 {mid} 的 decision_change 不合格：必须是字符串且 strip 后 ≥10 字，写明因此改变或确定了什么具体做法（当前值={decision_change!r}）。"
            )

        t_s, f_s, d_s = trigger.strip(), finding.strip(), decision_change.strip()
        mname = m["name"]
        for fname, fval in (("finding", f_s), ("decision_change", d_s)):
            if _is_placeholder(fval):
                raise ValueError(
                    f"方法 {mid} 的 {fname} 命中套话/占位语（{fval!r}），属于假思考；必须写出具体事实、数据或改动。"
                )
            if fval == mid or fval.lower() == mid.lower() or fval == mname:
                raise ValueError(
                    f"方法 {mid} 的 {fname} 与该方法 id/name 相同（{fval!r}），未提供任何实际思考内容。"
                )

        cf, cd = _canon_text(f_s), _canon_text(d_s)
        if not cf or not cd:
            raise ValueError(f"方法 {mid} 的 finding 或 decision_change 去除标点空白后为空，属于无效内容。")
        if cf == cd:
            raise ValueError(
                f"方法 {mid} 的 finding 与 decision_change 实质相同（{f_s!r}）：发现与决策变化必须分开写。"
            )
        if cd in decision_changes:
            raise ValueError(
                f"方法 {mid} 与 {decision_changes[cd]} 的 decision_change 规范化后重复（仅标点/空格差异也算复制敷衍）：每条方法须对应各自的实际改动。"
            )
        decision_changes[cd] = mid
        seen_ids.append(mid)
        item_norm = {"id": mid, "trigger": t_s, "finding": f_s, "decision_change": d_s}
        if "evidence" in entry and entry.get("evidence") is not None:
            ev_raw = entry.get("evidence")
            if not isinstance(ev_raw, str) or not ev_raw.strip() or len(ev_raw.strip()) > 500:
                raise ValueError(
                    f"方法 {mid} 的 evidence 若提供必须是非空字符串引用（项目内相对路径，可用 #L行号 指定行，长度 ≤500），不能写对象或空串。"
                )
            item_norm["evidence"] = ev_raw.strip()
        normalized.append(item_norm)

    if len(applied) > _MAX_APPLIED:
        raise ValueError(
            f"thinking.applied 共 {len(applied)} 条，超过建议上限 {_MAX_APPLIED} 条，疑似灌水凑数；请聚焦本阶段最相关的方法。"
        )

    missing = [mid for mid in required_ids if mid not in seen_ids]
    if missing:
        raise ValueError(
            f"thinking.applied 缺少 {norm_stage} 阶段必需的思维方法 id：{', '.join(missing)}。"
            f"请补充这些方法的实际思考记录；可先运行 "
            f"python scripts/thinking_router.py --stage {norm_stage} --task \"<任务描述>\" 查询必用清单与问题。"
        )

    return {
        "applied": normalized,
        "stage": norm_stage,
        "required_ids": required_ids,
        "verified_by": "thinking_router",
    }


# ---------------------------------------------------------------------------
# CLI 与自测
# ---------------------------------------------------------------------------

def _build_template(items: list[dict]) -> dict:
    return {
        "thinking": {
            "applied": [
                {"id": m["id"], "trigger": "", "finding": "", "decision_change": ""}
                for m in items
            ],
            "note": "",
        }
    }


def _placement_for(stage: str) -> str:
    return _PLACEMENT.get(_normalize_stage(stage), _PLACEMENT["intake"])


def _self_test() -> None:
    # 1. 各阶段基线（空文本、非 implementation 时纯基线）
    expected_pure = {
        "intake": ["first_principles", "reversibility"],
        "design": ["first_principles", "reversibility"],
        "implement": ["ponytail", "contract_boundary"],
        "self_check": ["adversarial_review", "premortem"],
        "review": ["adversarial_review", "first_principles"],
        "repair": ["pdca", "five_whys"],
        "handoff": ["first_principles", "mece"],
    }
    for st, base in expected_pure.items():
        got = [m["id"] for m in required_methods(st, "", domain="writing", deliverable="report")]
        assert got == base, f"{st} 纯基线不符: {got} != {base}"
        for m in required_methods(st, "", domain="writing", deliverable="report"):
            assert set(m) >= {"id", "name", "why", "question", "min_length"}
            assert m["min_length"] == 14 and len(m["why"]) > 5 and len(m["question"]) > 5

    # 未知 stage 按 intake
    assert [m["id"] for m in required_methods("unknown_stage", "")] == expected_pure["intake"]

    # self_check 工程/实现追加 equivalence_boundary_test
    sc = [m["id"] for m in required_methods("self_check", "", "engineering", "doc")]
    assert sc == ["adversarial_review", "premortem", "equivalence_boundary_test"], sc
    sc2 = [m["id"] for m in required_methods("self_check", "", "doc", "implementation")]
    assert sc2 == ["adversarial_review", "premortem", "equivalence_boundary_test", "ponytail"], sc2

    # review 失败信号与 implementation 追加
    rv = [m["id"] for m in required_methods("review", "上轮审核失败被阻断", "engineering", "implementation")]
    assert rv[:2] == ["adversarial_review", "first_principles"] and "five_whys" in rv and "equivalence_boundary_test" in rv, rv

    # 关键词触发（中英文）与 ≤5 上限、去重
    trigger_cases = [
        ("请做架构选型与技术栈方案对比", "tradeoff_matrix"),
        ("系统性能很慢，瓶颈在吞吐和并发卡", "constraint_theory"),
        ("根因不明且反复出现，修了又好", "five_whys"),
        ("担心边界和异常输入漏测", "equivalence_boundary_test"),
        ("估算容量与成本数量级和预算", "fermi"),
        ("原因不确定，需要评估概率与置信度", "bayesian_update"),
        ("准备上线发布并删除迁移旧表，覆盖配置不可逆", "reversibility"),
        ("并发状态机要保幂等，排查竞态、锁与重试", "invariant_state"),
        ("长期指标可能带来副作用与连锁反应", "second_order"),
        ("项目结束后做复盘总结教训", "aar"),
        ("check architecture trade-off and throughput bottleneck", "tradeoff_matrix"),
    ]
    for txt, expect_id in trigger_cases:
        res = required_methods("intake", txt)
        ids = [m["id"] for m in res]
        assert expect_id in ids, f"{txt!r} 未触发 {expect_id}: {ids}"
        assert len(ids) <= 5 and len(ids) == len(set(ids)), f"超上限或重复: {ids}"
        assert ids[:2] == ["first_principles", "reversibility"], f"基线前缀被破坏: {ids}"

    # 超长信号堆叠也绝不超 5
    stuffed = " ".join(c for c, _ in trigger_cases) + " architecture bottleneck boundary fermi uncertainty"
    ids_stuffed = [m["id"] for m in required_methods("intake", stuffed)]
    assert len(ids_stuffed) == 5 and ids_stuffed[:2] == ["first_principles", "reversibility"], ids_stuffed

    # repair 中 five_whys 不重复
    rp = [m["id"] for m in required_methods("repair", "根因不明反复出现")]
    assert rp.count("five_whys") == 1 and rp[:2] == ["pdca", "five_whys"], rp

    # 2. 合法 record 通过（含非必需已知方法、字段 strip）
    base_req = required_methods("implement", "修复导出边界 bug")
    req_ids = [m["id"] for m in base_req]
    good_applied = []
    for i, mid in enumerate(req_ids):
        good_applied.append(
            {
                "id": mid,
                "trigger": f"  信号{i}：实现阶段基线与边界触发  ",
                "finding": f"  针对第{i}项检查，读源码第42行发现具体缺陷与触发条件存在  ",
                "decision_change": f"  因此将第{i}处改为复用现有校验函数并新增3条测试  ",
            }
        )
    good_applied.append(
        {
            "id": "inversion",
            "trigger": "担心过度修改",
            "finding": "若顺手重构无关模块会扩大回归面并破坏既有快照断言",
            "decision_change": "只改 normalize_export 一个函数，不动相邻模块",
        }
    )
    ok = validate_thinking("implement", "修复导出边界 bug", {"applied": good_applied})
    assert ok["verified_by"] == "thinking_router" and ok["stage"] == "implement"
    assert ok["required_ids"] == req_ids
    assert ok["applied"][0]["finding"] == good_applied[0]["finding"].strip()
    assert ok["applied"][0]["trigger"] == good_applied[0]["trigger"].strip()

    # 3. 阴性对照全部必须抛 ValueError
    def expect_ve(label, stage, text, rec):
        try:
            validate_thinking(stage, text, rec)
        except ValueError:
            return
        raise AssertionError(f"阴性对照未拦截: {label}")

    expect_ve("非 dict record", "implement", "", "not a dict")
    expect_ve("applied 空 list", "implement", "", {"applied": []})
    expect_ve("applied 非 list", "implement", "", {"applied": "x"})
    expect_ve("applied 元素非 dict", "implement", "", {"applied": [1, 2]})

    # 缺必需 id
    expect_ve("缺必需 id", "implement", "", {"applied": good_applied[:1]})
    # id 未知
    bad_unknown = [dict(e) for e in good_applied]
    bad_unknown[0] = dict(bad_unknown[0], id="not_a_method")
    expect_ve("未知 id", "implement", "", {"applied": bad_unknown})
    # finding 太短
    bad_short = [dict(e) for e in good_applied]
    bad_short[0] = dict(bad_short[0], finding="太短了不够十四个字")
    expect_ve("finding 太短", "implement", "", {"applied": bad_short})
    # trigger 太短 / decision_change 太短
    bad_trig = [dict(e) for e in good_applied]
    bad_trig[0] = dict(bad_trig[0], trigger="嗯")
    expect_ve("trigger 太短", "implement", "", {"applied": bad_trig})
    bad_dec = [dict(e) for e in good_applied]
    bad_dec[0] = dict(bad_dec[0], decision_change="改一下")
    expect_ve("decision_change 太短", "implement", "", {"applied": bad_dec})
    # 套话
    for phrase in ("已思考", "符合预期", "没问题。", "N/A", "todo"):
        bad_p = [dict(e) for e in good_applied]
        bad_p[0] = dict(bad_p[0], finding=phrase)
        expect_ve(f"套话 finding {phrase}", "implement", "", {"applied": bad_p})
    # 与 id/name 相同（name 长度可能 <14 先被长度拦截，这里挑长度达标的方法验证等值拦截）
    long_name_mid = next(k for k, v in METHODS.items() if len(v["name"]) >= 14)
    rec_name = {"applied": [
        {"id": m["id"], "trigger": "测试信号触发", "finding": "这是真实且长度达标的具体发现内容", "decision_change": "这是具体且不重复的决策变化内容"}
        for m in required_methods("intake", "")
    ]}
    # 找长度足够 name 的方法塞进 extra
    rec_name["applied"].append(
        {"id": long_name_mid, "trigger": "测试信号触发", "finding": METHODS[long_name_mid]["name"], "decision_change": "这是与 name 同名的拦截验证用决策变化"}
    )
    expect_ve("finding==name", "intake", "", rec_name)

    # 两条 decision_change 相同
    bad_dup = [dict(e) for e in good_applied]
    bad_dup[1] = dict(bad_dup[1], decision_change=bad_dup[0]["decision_change"])
    expect_ve("decision_change 重复", "implement", "", {"applied": bad_dup})
    # finding == decision_change
    same_txt = "发现并决定统一采用同一字符串内容作为测试样本"
    bad_eq = [dict(e) for e in good_applied]
    bad_eq[0] = dict(bad_eq[0], finding=same_txt, decision_change=same_txt)
    expect_ve("finding==decision_change", "implement", "", {"applied": bad_eq})
    # 超过 8 条灌水
    over8 = list(good_applied)
    for extra_mid in list(METHODS.keys()):
        if len(over8) >= 9:
            break
        if any(e["id"] == extra_mid for e in over8):
            continue
        over8.append(
            {"id": extra_mid, "trigger": "额外灌水触发信号", "finding": f"额外灌水的具体发现内容{extra_mid}达标", "decision_change": f"额外灌水的具体决策变化{extra_mid}达标"}
        )
    expect_ve("超过 8 条灌水", "implement", "", {"applied": over8})

    # 目录完整性：23 个 ID 且元数据齐全
    assert len(METHODS) == 23, f"METHODS 应为 23 个，实际 {len(METHODS)}"
    for mid, m in METHODS.items():
        assert m["name"] and m["summary"] and len(m["steps"]) == 3, mid
        assert m["output_hint"] and m["fake_example"] and m["question"], mid


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="思维方法按需路由器（生成 thinking 必答清单与硬门模板）")
    parser.add_argument("--stage", default="intake", help="阶段：intake/design/implement/self_check/review/repair/handoff")
    parser.add_argument("--task", default="", help="任务描述、验收判据或上轮失败原因文本")
    parser.add_argument("--domain", default="engineering", help="领域，默认 engineering")
    parser.add_argument("--deliverable", default="implementation", help="交付物类型，默认 implementation")
    parser.add_argument("--json", action="store_true", help="以纯 JSON 输出结果")
    parser.add_argument("--self-test", action="store_true", help="运行内置自测（含阴性对照）")
    args = parser.parse_args(argv)

    if args.self_test:
        _self_test()
        print("[PASS] thinking_router 自测通过：阶段基线、关键词触发与≤5上限、合法记录、全部阴性对照均符合契约")
        return 0

    items = required_methods(args.stage, args.task, args.domain, args.deliverable)
    norm_stage = _normalize_stage(args.stage)
    placement = _placement_for(args.stage)
    template = _build_template(items)
    notice = "模板只是结构，必须填入真实思考与具体决策变化，空字符串和套话会被机器拒绝；finding≥14字、decision_change≥10字、trigger≥4字，总数≤8且 decision_change 不得重复。"

    payload = {
        "stage": args.stage,
        "normalized_stage": norm_stage,
        "placement": placement,
        "required_methods": items,
        "thinking_template": template,
        "notice": notice,
        "verified_by": "thinking_router",
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"阶段：{args.stage}（按 {norm_stage} 处理）")
    print(f"填写位置：thinking 字段应放在 {placement}")
    print("\n本阶段必用思维方法（基线 + 任务命中追加，硬上限 5 个）：")
    for i, m in enumerate(items, 1):
        print(f"  {i}. [{m['id']}] {m['name']}")
        print(f"     为什么用：{m['why']}")
        print(f"     必答问题：{m['question']}")
    print("\n待填模板（把 thinking 放到上述请求 JSON 对应顶层位置）：")
    print(json.dumps(template, ensure_ascii=False, indent=2))
    print(f"\n注意：{notice}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
