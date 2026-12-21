# 贡献指南

欢迎提交问题、改进规则与新增宿主适配。本项目以「可运行、可复核、不夸大」为协作底线。

## 开始之前

- 运行环境：Python 3.10+，仅使用标准库。
- 不在仓库中提交 `personal/`、`.protocol-state/`、本机路径、凭据或真实用户数据；公开示例使用虚构名称或 `example.com`。
- 涉及规则语义变更时，请同时更新：对应 `references/*.md`、`SKILL.md` 引用、`templates/entry-policy.json` 路由（运行 `entry_templates.py --write` 重生成模板）、必要时规则台账与 `BEHAVIOR.baseline.json`。

## 本地检查（提交前必跑）

```bash
python -B -X utf8 scripts/entry_templates.py --root .        # 入口模板与共同源一致
python -B -X utf8 scripts/prepack_check.py --root .          # 源码门禁
python -B -X utf8 scripts/check_public.py --root .           # 脱敏与公开文件
python -B -X utf8 scripts/check_bundle.py --self-test        # 分发组合检查自测
python -B -X utf8 scripts/test_agents.py --self-test
python -B -X utf8 scripts/test_router.py --self-test
python -B -X utf8 scripts/test_first_run.py --self-test
python -B -X utf8 scripts/test_intent.py --self-test
python -B -X utf8 scripts/relay.py --self-test
python -B -X utf8 scripts/workbench.py --self-test
python -B -X utf8 scripts/test_relay_receiver.py --self-test
python -B -X utf8 scripts/test_quality.py --self-test
```

改动安装/协作/规则时还应跑相关自测；打包后的发行件需在解包目录再跑：

```bash
python -B -X utf8 scripts/prepack_check.py --root <解包目录> --release
python -B -X utf8 scripts/check_public.py --root <解包目录>
python -B -X utf8 scripts/check_bundle.py --root . --install-zip <安装.zip> --trial-zip <试用.zip> --notes <公开说明.md> --git-repo <仓库> --version <版本>
```

## 新增或修改宿主

1. 只在 `scripts/protocol_lib/agents.py` 的 `SPECS` 中登记该端：标签、别名、安装方式（`skill_dir` 或 `managed_block`）、环境变量、默认路径与已核实说明。
2. 若为 `managed_block`，确认其指令文件名（`AGENTS.md`、`QWEN.md` 等）有官方文档依据并写入 `SOURCES.md`。
3. 在 `scripts/test_agents.py` 加入临时目录安装、路径解析与缺失配置负例；在工作台/接收器自测中确认统一注册表生效。
4. 不要在其他脚本或前端里复制第二份端名单。

## 提交与评审

- 每个 PR 说明：改了什么、为什么、怎么验证（命令与结果）、未验证的边界。
- 规则与脚本变更遵循 `SKILL.md` 的五条铁律；涉及对外发布流程的改动请附带脱敏检查结果。
- 发现安全问题不要公开贴细节，按 [SECURITY.md](SECURITY.md) 私下报告。
