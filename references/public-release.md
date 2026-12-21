# 公开发行、脱敏与 GitHub 交付（PR1–PR5）

> 适用：把技能/套件包装成可给外部用户试用的公共包、上传 GitHub、发布 Release、给测试者发 ZIP 或公开链接。
> 遵循主文件 §18 配置变更与跨端同步、T5 授权边界：读取与打包可做，**推送公开仓库、发布 Release、对外发链接属于 A3 外部可见操作，须有对应仓库/账号/可见性的明确批准**。

## PR1 发行内容边界（先分私有/公开）

| 内容 | 是否进入公开发行包 | 说明 |
|---|---|---|
| 规则正文、脚本、模板、示例、公开文档 | ✅ | 必须与发行版本一致并有清单摘要 |
| `personal/`（用户画像、记忆）、本机私有配置 | ❌ 禁止 | 打包时整目录排除；在 `.gitignore` 中也排除 |
| `.protocol-state/`、`验收/`、备份、`.local-changes/`、缓存 | ❌ | 本机运行状态与审计痕迹，不属于分发件 |
| 绝对用户路径（含用户名）、机器名、本机日志 | ❌ | 文档/示例用相对路径或占位符；报告避免泄露目录结构 |
| 密钥、令牌、Cookie、`.env`、私钥、账号凭据 | ❌ 禁止 | 一旦误入须立刻轮换凭据，不是仅删文件 |
| 许可证、README、变更记录、贡献/安全说明、CI | ✅ 必需 | 见 PR2；GitHub 上可发现可参与 |

**判断原则**：凡与「本机这个使用者」绑定的内容默认私有；凡用于让任何读者运行同一套规则的内容才公开。不确定时默认不打包并问。

## PR2 版本、文档与仓库骨架

公开发行至少具备：

- `VERSION`（与 SKILL 的 frontmatter、description、H1 三处一致）。
- `LICENSE`（默认 MIT，保留版权行）。
- `README.md`：这是什么、解决什么问题、支持哪些宿主、30 秒上手、验证方式、边界与已知限制。
- `QUICKSTART.md`：一步步安装/试跑/自查命令；标明 Python 3.10+。
- `CHANGELOG.md`：本版本新增、变更、修复、升级注意；不编造历史。
- `CONTRIBUTING.md`：如何提 issue/PR、本地检查命令、提交范围。
- `SECURITY.md`：报告漏洞的私下渠道与不要公开敏感信息；支持范围。
- `.gitignore`：排除 `personal/`、`.protocol-state/`、`__pycache__/`、`.local-changes/`、`*.bak-*`、`.env` 等。
- `.github/workflows/ci.yml`：在常见 Python 版本上跑 `prepack_check --root .`、`check_public.py`、`check_bundle.py --self-test` 与关键自测。
- **公开说明与本机交接分开**：给测试者/Release 的 Markdown 只写安装入口、支持范围与实测状态、已知限制、反馈方式、版本号与两个 ZIP 的 SHA-256；生产会话 ID、内部任务 ID、本机绝对路径、原始证据索引只留在本地 `reports/` 内部交接，不进入公开材料、安装 ZIP、Git 仓库或 Release 文案。README 的兼容表用三列陈述证据层级：**文件就位**（安装规则/临时目录可核）、**本次请求实际取回**（宿主实际加载/读取）、**实际业务走通**（真实任务成品与回执）；未实测写「未实测」，不得用「本机实测」一栏混同三层。所有者决定放弃真机实测的端（豆包工作/通义千问/Kimi）在表中写「接口就绪（已放弃真机实测，只保留接口）」，三列记「—」，不写「未实测」也不写成已通过。
- 建议的发行结构（供 GitHub Release 附件或安装 ZIP）：
  1. `engineering-research-protocol_vX.Y.Z.zip`：解压后为 `engineering-research-protocol/`，内含 `SKILL.md`，供 WorkBuddy/豆包等导入或安装脚本使用。
  2. `engineering-research-protocol_trial_vX.Y.Z.zip`：外层带 README/QUICKSTART/设置指令与安装 ZIP，供发给测试者。
  3. Git 仓库：推荐把技能目录作为仓库根（`SKILL.md` 可直接被读取）或明确 `engineering-research-protocol/` 子目录；仓库内提交**不含**构建产生的私人日志与 `.protocol-state`。

## PR3 脱敏与发行前安全检查

- 运行发行脱敏检查（例如 `python scripts/check_public.py --root <解压后的发行树>`），覆盖：
  - 存在 `personal/`、秘密文件扩展名、备份/缓存/状态目录 → 失败。
  - 文本中出现绝对用户目录（如 `C:\Users\<name>\`、`/Users/<name>/`、`/home/<name>/`）或本机路径泄露 → 失败或人工核查。
  - 常见密钥模式（私钥头、`sk-`、`ghp_`、`AKIA`、Bearer 令牌等）或 Markdown 中的内部会话 UUID → 失败。
  - 必填公开文件（README/QUICKSTART/LICENSE/VERSION 等）缺失 → 失败。
- **分发组合整体检查**：用一个清单把拟分发的全部对象一起扫描，不能只查 ZIP 内层而漏掉外层文档或独立 Release 说明：
  - Git 树（可选 `--git-repo`）、安装 ZIP、试用 ZIP 外层与内嵌安装 ZIP、独立公开说明 Markdown 一起交给 `python scripts/check_bundle.py --root <源树> --install-zip <安装.zip> --trial-zip <试用.zip> --notes <公开说明.md> --git-repo <仓库> --version <版本>`。
  - 该检查还核对：Git 干净且 tracked 文件与安装 ZIP 成员逐字节一致；试用包内嵌安装 ZIP 与实际安装 ZIP 同摘要；公开说明列出两个 ZIP 的 SHA-256、版本、安装/支持/限制/反馈章节；任一成员/外层/说明含用户绝对路径、UUID 或私有目录即失败。
  - 公开说明之外的内部交接文件不参与打包、不进入仓库、不附 Release；检查输入不得含内部 reports 目录。
- 复核示例与测试夹具：示例中的人名/邮箱/机构用虚构或用 `example.com` 占位；不要复制真实客户、同事、伴侣、住址或聊天记录。
- 复核构建产物的清单：ZIP 成员清单、`RULES.lock.json`、`MANIFEST.json` 与源一致；ZIP 中不得有 `personal/`、`.pyc`、系统垃圾文件。
- 复核 Git 提交内容与提交作者身份：不把本机绝对路径、私有邮箱（如不想公开）写进 commit 说明或 README；需要时用仓库局部 `user.name/user.email`。
- **误泄处置**：已公开的凭据立即撤销/轮换，再清理历史；个人数据泄露按授权与法规通知处理，不能只 force-push 后当作没发生。

## PR4 可复现构建与验证

1. 源目录从干净状态跑 `prepack_check.py --root .`（源码门禁）。
2. 打包：`build_import.py --out <输出目录>`（技能 ZIP）与 `--form bundle`（试用包）。
3. 解包 ZIP 到空白目录，跑 `prepack_check.py --root <解包技能根> --release`（清单、规则锁、行为回归、全量自测）。
4. 对解包发行树跑公开检查 `check_public.py --root ... --json`，再跑 `check_bundle.py` 把源、两个 ZIP、公开说明与 Git 仓库作为同一分发清单核对。
5. 在至少一个真实宿主（如 WorkBuddy）按三列层级实测：「文件就位」、当前新请求「实际取回」、至少一个真实「业务走通」并留模型/请求/工具/产物/回执；其他宿主如实记未实测，不把静态检查写成宿主实测通过；所有者明确放弃真机实测的端（豆包工作/通义千问/Kimi）只保留接口（注册表+受管区块/技能目录+stdin-json 适配器），不要求也不冒充真机实测。
6. 计算并公开各发行 ZIP 的 SHA-256；公开说明/Release Notes 列出版本、安装路径、支持范围、已知限制、反馈方式与两个校验值，内部会话与绝对路径只留本地报告。

## PR5 GitHub 上传与测试者分发

- **上传前需要用户明确确认**：仓库 URL/所有者、仓库名、公开或私有、许可证、是否打 tag/Release、README 中对外称呼/联系方式。未确认前只在本地准备可推送内容，不执行 `git push`。
- 推荐流程：
  1. 在本地仓库执行检查与提交（`git status` 干净，确认无私有文件）。
  2. 创建 tag（如 `v4.1.0-rc.1`），附 Release notes 与两个 ZIP 的 SHA-256。
  3. 推送前再次核对远端/可见性；推送后核对远端文件与本地摘要一致。
  4. 给测试者的说明只含：安装步骤、支持端、已知限制、问题反馈方式、安全/隐私边界；不要暗示「正式稳定」而阻塞问题仍开放。
- **回滚/撤回**：Release 可标 prerelease/撤回；已发出的测试包记录版本；发现隐私/安全问题按 PR3 处置。
- **协作与权限**：公开仓库不等于可以替其他端安装；CI 使用最小权限令牌；发布动作与规则变更由同一授权链留痕。

## 常见失败形态

- 把整个本机工作目录（含 `personal/`、`.protocol-state/`、绝对路径日志）直接推上 GitHub。
- README 只写宣传口号，没有可执行的安装/验证步骤；或写了未经实测的「支持全部功能」。
- 改了 VERSION 却没更新 SKILL.md 三处、MANIFEST/RULES.lock，解包后 `--release` 失败。
- 把测试夹具里的真实名字/邮箱/账号当示例；把 CI 密钥写进 workflow。
- 未确认仓库与可见性就擅自 `git push` 或对外发链接。

## 主文件条款

本线落实主文件 §1 T5、§13 归档线、§15 红线与 §18 配置变更与跨端同步。公开发行前先过 [task-router](task-router.md) 定类、[quality-delivery](quality-delivery.md) 定独立复核，再执行 PR1–PR5。
