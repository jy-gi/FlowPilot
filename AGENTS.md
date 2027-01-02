# FlowPilot 开发导航

本文件面向参与 FlowPilot 开发的 Agent，用于快速定位代码、遵守架构边界和协作交付。行为以最新源码与测试为准；更完整的设计背景见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)、[`docs/UI-STANDARD.md`](docs/UI-STANDARD.md)、[`docs/DATA-FLOW-AND-PERMISSIONS.md`](docs/DATA-FLOW-AND-PERMISSIONS.md) 和 [`docs/FlowPilot构建与协作贡献规范.md`](docs/FlowPilot构建与协作贡献规范.md)。

## 项目架构

FlowPilot 是本地优先的多 Agent 代码工作台：FastAPI 在本机提供 API 和静态页面，SQLite 保存需求、会话、任务与证据，Git 管理工作树和交付，模型或 CLI 按用户确认的权限执行。当前主导航为 Git 树、需求看板、Agent 规则、主 Agent、冲突合并 Agent、需求分析和使用指南；后端仍保留 DAG 文档工作流及 `/workbench/` 预览能力。

| 领域 | 源码路径 | 职责与关键入口 |
| --- | --- | --- |
| 应用与运行隔离 | `backend/main.py`、`workbench.py`、`runtime_isolation.py`、`runtime_instance.py`、`desktop_control.py`、`sqlite_runtime.py`、`process_tree.py` | `app_factory` 创建应用并托管页面；`workbench.py` 注册 `/api/workbench`；运行隔离阻止关联 Worktree 连接主数据库，SQLite 工具统一超时和短事务；`runtime_instance.py` 保证同一数据库仅一个后端并支持桌面重开接管，`process_tree.py` 用 Job Object 终止后端进程树，`desktop_control.py` 提供关闭确认所需的运行任务查询与受控退出。 |
| 需求分析与看板 | `backend/panorama.py`、`panorama_ai.py`、`panorama_planning.py`、`kanban.py`、`requirement_attachments.py`、`github_issues.py` | 需求拆分、已提交源码声明提取、接口契约与并行建议、看板状态、依赖、附件、GitHub Issues 同步和领取。领取会核对主线并创建工作树与主 Agent 会话。 |
| 主 Agent 与执行器 | `backend/main_agents.py`、`main_agent_*.py`、`codex_main_agent.py`、`codex_rpc.py`、`cli_agents.py`、`dsh_adapter.py`、`attachments.py`、`backend/harness/` | 会话上下文、CLI 能力与路由、Codex App Server、DeepSeek Harness 一次性 overlay、通用 CLI 沙箱、附件、运行状态、Commit/PR 预览和验收。主 Agent 路由从 `main_agents.py` 查起。 |
| Git 与 Worktree | `backend/git_tree.py`、`git_proxy.py`、`worktree_env.py`、`worktree_ops.py`、`github_pr.py` | 分支拓扑、差异、合并与同步、Worktree 生命周期、GitHub OAuth/PR、代理和受控删除。所有 Git 写操作集中在此领域。 |
| 冲突与交付集成 | `backend/conflict_agent.py`、`conflict_batch_integration.py`、`conflict_cli_workspace.py`、`conflict_local.py`、`conflict_lease.py`、`conflict_refs.py`、`conflict_report.py` | 远端 PR、本机 Worktree 与整批 Agent 会话、隔离编辑、仓库执行轮次、固定引用、快照核对和人工验收发布。 |
| 工作台与验证 | `backend/workbench.py`、`repositories.py`、`changes.py`、`change_*.py`、`checks.py`、`verification.py`、`scheduler.py`、`peer_review.py` | 仓库绑定、只读分析、隔离修改、候选快照、检查执行、证据失效、独立审查、队列恢复和验收。 |
| 并行与协作 | `backend/parallel.py`、`parallel_git.py`、`parallel_planner.py`、`workflow_templates.py`、`policy_resolver.py`、`pty_manager.py`、`collab_hub.py` | 多 Worktree 并行开发、集成与返工、模板策略、实时终端、Diff 批注和人工决策。 |
| 文档工作流 | `backend/engine.py`、`planner.py`、`agents.py`、`document_tools.py`、`office_documents.py`、`providers.py`、`key_store.py` | 保留的 DAG 工具、文档解析、结构化评审、模型协议和 DPAPI 密钥存储；新增工具需同步目录与测试。 |
| 维护与恢复 | `backend/maintenance.py`、`backend/log_export.py`、`backend/log_export_samples.py`、`scripts/recovery.py`、`scripts/release_check.py` | 备份、诊断与模块日志脱敏导出、可选开发样例、白名单清理、恢复演练与发布一致性检查。 |
| 前端 | `frontend/dist/`、`frontend/workbench/`、`frontend/collab-flow/` | `frontend/dist/` 是实际静态根目录；`shell.js` 组装当前导航与页面，`shell.css` / `controls.css` / `motion.css` 与各页面样式维护天空透底与轻度 Glisse 液态玻璃体系，`press.js` / `sheet-motion.js` 负责果冻与喇叭形动效，工作台和协作流图由源码构建。 |
| 桌面与脚本 | `desktop/FlowPilot.cs`、`desktop/host.py`、`scripts/` | 桌面壳启动本地服务；`setup.ps1`、`dev.ps1`、`build.ps1`、`preview.ps1` 负责环境、开发和隔离预览。 |
| 测试与文档 | `backend/tests/`、`frontend/*.test.mjs`、`docs/` | pytest、Node 测试、浏览器/桌面冒烟，以及架构、UI、权限、迁移和协作规范。 |

核心启动链路：`desktop/FlowPilot.cs` → `desktop/host.py` → `backend/main.py:app_factory` → `frontend/dist/index.html` → `frontend/dist/shell.js`。主 Agent 的 HTTP 与动态协作工具入口在 `backend/main_agents.py`，Worktree 与 Git 入口在 `backend/git_tree.py`。

## 设计约束

- **本地优先与运行隔离**：服务默认绑定 `127.0.0.1`，禁止硬编码本机绝对路径或固定 IP。主数据库位于 `data/flowpilot.sqlite3`；关联 Worktree 必须使用 `data/worktrees/` 下的独立数据库，`runtime_isolation.py` 会拒绝连接主数据库。同一数据库只允许一个后端实例（`runtime_instance.py`），桌面关闭或重开时必须限时终止该数据库对应的后端、调度器、worker 及其子进程并释放端口和运行锁，不得影响其他 Worktree、测试实例或用户自行启动的 Codex。
- **密钥与授权**：模型、CLI 第三方 API 和 GitHub 凭据使用 Windows DPAPI 保存，不得在接口、页面、日志或仓库中返回明文。外部模型/CLI、代码写入、命令执行、Commit、Push 和合并都必须经过明确的用户确认，并绑定实际范围或确认摘要。
- **契约与状态**：请求和持久化对象使用 Pydantic 或集中模型严格校验；状态使用有限枚举。写操作应支持幂等键或操作编号，冲突时拒绝静默覆盖；失败、取消、阻塞和未验证必须如实记录，不能伪造成功或测试通过。
- **SQLite 并发**：使用 `sqlite_runtime.connect` 和 `short_transaction` / `release_write_transaction`，避免长事务持有写锁。数据库忙超时与锁错误应保留具体操作和可执行的恢复提示。
- **Git 安全**：Git 子进程使用参数数组和 `shell=False`，路径与引用必须校验。写前检查脏工作树、锁定和未完成 Git 操作；禁止擅自强推、reset、覆盖历史或清理非本任务 Worktree。删除 Worktree 时，未提交的已跟踪改动始终禁止；未跟踪或忽略内容须先展示清理范围与风险，并用内容快照令牌确认一次，确认后内容变化须重新提示。共享 `.venv`、`node_modules` 联接在删除时只能解除链接，不能删除目标目录。
- **冲突合并安全**：远端 PR、本机 Worktree 与整批冲突都由一个 Agent 在隔离目录中自主合并、测试和修复，平台只准备仓库执行轮次、固定引用和候选快照。远端批次中的每个 PR 独立生成双亲合并提交；验收前禁止写远端，人工通过后仅普通快进更新目标。遇基线、源提交或候选变化立即停止，保留原工作树、会话和记录。
- **验证可追溯**：候选修改、检查、独立审查和人工接受绑定当前提交与内容；代码或基线变化后旧证据必须失效。缺少必选检查、环境阻塞或结果过期时不得接受；Change 修改与验收成功不等于已合并或已发布。
- **工作流与交接**：文档 DAG 保存或执行前必须通过 `compile_graph`；Agent 间使用明确的数据结构交接，不拼接无限制聊天历史。子任务派发用自然语言写清目标、预期结果和必要边界，`task_type` 仅是可选路由提示；权限、工作区和执行器由系统按能力与资源自动约束。
- **模块日志导出**：`GET/POST /api/workbench/maintenance/logs/*` 只读聚合各模块既有持久化事件表，按固定模块与字段白名单取数并统一经 `maintenance.sanitize_value` 脱敏；不导出聊天正文、任务指令、PR 正文或原始大输出，并限制单来源条数与导出体积。主工作台左下角入口必须先预览再下载；`FLOWPILOT_LOG_SAMPLES=1` 仅用于隔离验收库的合成样例，正式环境默认不加载。
- **模块边界**：各领域负责自身校验、持久化和状态转换，跨模块通过领域服务或适配器交互，不直接读写内部表。GitHub、CLI、模型和外部存储放在可替换适配层后；新能力优先独立模块或清晰扩展点。
- **前端边界**：不要清空或整体覆盖 `frontend/dist/`。外层独立脚本直接在该目录维护；修改 `frontend/workbench/` 或 `frontend/collab-flow/` 后运行 `npm run build`，不手改生成目录 `frontend/dist/workbench/` 及生成的 `collab-flow.js/css`。界面与控件遵循 `docs/UI-STANDARD.md`：采用 PR #157 经典天空透底（`.fp-sky`）与轻度 Glisse 液态玻璃视觉体系（不铺不透明纯白遮盖天空背景，不隐藏 `.lg-drawn` 或覆盖 `--lg-rim`）；分段控件、搜索框和下拉分别复用 Glisse `SegmentedControl`、`SearchField` 与 `controls.js` 的 `Choice`，页面样式须排除 `:not([class*="lg-"])` 以免形成双框；统一天空玻璃勾选框在 `controls.css` 定义，全站果冻与喇叭形弹窗动效由 `motion.css`、`press.js` 与 `sheet-motion.js` 维护；`frontend/dist/vendor/glisse.js` 由 `node frontend/vendor-glisse.cjs` 生成，禁止直接修改。

## 协作规范

### 主 Agent 与子 Agent

- 主 Agent 负责理解需求、核对上下文、拆分可独立验收的工作、决定串并行、整合结果和最终验证。平台不根据用户消息关键词追加拆分、选测或报告格式指令。简单问答与小改动直接处理，不无故全仓扫描。
- 实现可试用的功能改动时，主 Agent 在被开发项目的代码或版本化夹具中准备仅开发/测试环境加载的最小合成验收样例，复用原有启动命令和实际页面；不得用 FlowPilot 对话、主 Agent 页面里的演示面板、独立 HTML 或文字说明替代，也不改变正式环境默认行为和原有操作流程。
- 子任务用自然语言说明目标、预期结果和必要边界；`task_type` 只是可选路由提示，不要求填写内部任务分类或单独的 `scope`。FlowPilot 按权限、执行器能力和工作区自动路由，仅在缺少可用执行器或必要权限时拒绝。
- 一个需求的父会话与所有子 Agent 共用绑定的 Worktree、分支和未提交修改，不创建子任务 Worktree；冲突合并的专用隔离目录按独立安全规则保留。子任务只读可并行，写任务独占同一 Worktree 的读写调度；写失败或取消保留现场并暂停后续写任务，由主 Agent 核对实际 diff 与测试后决定重新派发。等待任务进入持久化队列，不预建线程或占用执行槽。
- 子任务完成后，结果通过现有父会话消息队列只回注一次；主 Agent 可继续无依赖只读工作或先结束当前回合，有写子任务排队或运行时不得修改同一 Worktree，需要结果时再调用 `wait_tasks` 或 `list_tasks`。执行器返回非空文本只表示“执行器已返回”，验收以实际 Worktree diff 与测试结果为准，由主 Agent 判断是否继续、返工、接受或整合。
- 保留重复派发、连续无效调用、真实超时和失活恢复保护；子 Agent 不自行 Commit、Push、合并或清理 Worktree。独立审查优先选择与实现执行器不同来源的模型；证据冲突时回到源码和测试核实。

### Worktree 管理

- 一个需求对应一个分支和独立 Worktree。只在当前绑定 Worktree 工作，不修改主工作区或其他 Worktree；开始时查看 `git status`，保留与任务无关的既有改动。
- Worktree 可能通过目录联接复用主仓库依赖。缺少依赖时按脚本准备，不删除联接目标；`scripts/dev.ps1` 会为关联 Worktree 选择独立数据库和端口。
- 除非当前任务明确授权，不执行 Commit、Push、Merge、Rebase、Reset、Cherry-pick 或删除 Worktree。测试后关闭本任务启动的进程，尤其是浏览器、服务端和子 Agent CLI。

### 交付格式

- 交付时说明 Worktree 路径、改动摘要、验证命令与结果、遗留风险和 Git 状态。
- 涉及页面或交互的改动，交付必须单独一行写明“手动试用”命令：在 Worktree 根目录运行 `.\.venv\Scripts\python.exe desktop\host.py`，并说明打开终端输出的地址后的操作和预期变化；同时附上验收用例命令。`dev.ps1` 仅作备选。

### PR 提交与集成

1. 完成范围内实现与分层验证后检查完整 diff，只提交本任务文件，并写清变更目的、验证证据、风险和关联需求；未经用户确认不提交或推送。
2. 从任务分支向约定集成分支或 `main` 创建 PR。涉及 GitHub 时保持 `upstream`（原始仓库）→ `origin`（Fork）→ `local` 的边界，不把 `origin` 误当作上游。
3. 独立审查与项目 checks 必须验证 PR 头提交；新提交会使旧审查/检查失效，需重跑受影响项。必选检查失败或证据不完整时不得进入合并。
4. 集成前同步最新目标分支，只在授权范围内使用仓库约定的 Merge/Rebase。冲突必须保留可恢复状态，解决后重跑验证，再普通合并；禁止 force-push 或改写共享历史。
5. PR 就绪后由授权集成者或冲突合并 Agent 完成合并，更新需求为已完成并回写 Issue。PR、分支和 Worktree 清理需要明确授权，清理前检查运行、锁定和未提交状态。
6. 新建远端 PR 批次以仓库为单位独占执行，其他批次排队。同一批次内由 Agent 自主决定合并顺序、测试、子任务和返工；不提供手动插队入口，历史批次按已保存队列续跑。可选持续发现在原会话追加新 PR 或新提交。暂停和退出保留编辑目录及测试进度。恢复与验收前重新核对锁和快照，已批准的发布只续办未确认项。

## 验证方式

环境要求：Windows 10/11、Python 3.12+、Node.js 22+、Git；桌面端还需 Microsoft Edge 与 WebView2 Runtime。

```powershell
# 初始化和桌面构建
.\scripts\setup.ps1
npm ci
.\scripts\build.ps1

# 浏览器开发：打开终端输出的地址
.\scripts\dev.ps1

# 可选：使用独立数据库在 Agent 规则页试跑离线 CLI
.\scripts\dev.ps1 -CliSamples

# GitHub 同步验收样例（独立数据库、关闭自动同步）
.\scripts\dev.ps1 -GithubSyncDemo restore
.\scripts\dev.ps1 -GithubSyncDemo error

# 修改工作台或协作流图源码后构建
npm run build

# 隔离数据库预览
.\scripts\preview.ps1
```

按改动范围选择验证：

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pytest -q backend/tests/test_main_agents.py backend/tests/test_git_tree.py
npm test
npm run preview:test
npm run smoke
npm run smoke:guide
npm run smoke:ui-motion
.\desktop\smoke.ps1
```

新增或修改 API、状态转换、Git 操作、权限边界、Agent 路由和前端交互时必须补充对应测试。外部 GitHub、模型和 CLI 调用在自动化测试中使用 mock/fake，不依赖真实密钥和公网。纯文档改动至少验证 Markdown 链接、图片和源码路径；若改变文档中的命令或环境要求，应实际执行受影响命令。

### 冲突处理最低验证规则

- 冲突合并的远端 PR 与本机 Worktree 都采用单 Agent 薄编排。FlowPilot 只准备仓库执行轮次、无远端的隔离编辑目录、固定引用、候选快照和人工验收边界；Agent 自主决定合并顺序、解决冲突、选择并执行测试、复核和修复，按需通过主 Agent 的子任务路由派发，交付前整合结果。平台不预合并、不选测、不自动追加 pytest 或发起修复轮。
- 冲突 Agent 及其子任务的 Git 子进程只允许本地 `file` 协议并禁用交互凭据和 hooks，既阻止网络远端访问，也不得误伤仓库通过临时本地仓库执行的测试夹具。
- 本机模式由 `backend/conflict_local.py` 管理源/目标工作树绑定、独立候选、执行轮次与快进验收。隔离目录只暴露 `refs/flowpilot/local-source` 和 `refs/flowpilot/local-target`，禁止配置远端或 push；Agent 使用普通 `git merge --no-ff` 并自行提交，平台核对干净工作树、双亲合并提交、固定基线与候选快照后记录 `agent_review`。人工确认后只能快进本地目标，保留源工作树；源、目标或候选变化必须拒绝旧验收。用 `backend/tests/test_conflict_local.py` 和 `node frontend/conflict-batch-smoke.cjs` 验证。
- 每个 PR 保留独立双亲合并提交。平台核对工作树、固定源与目标、集成提交和目录树后记录 `agent_review`，该状态只表示待人工验收。验收前再次核对全部快照，仅允许普通快进发布；退回意见交还原会话。
- 冲突子任务继承隔离模式，禁止访问远端 Git；父 Agent 核对、整合并提交子任务结果。平台提供的主 Agent 子任务路由、等待任务和返工能力必须保持可用。
- Agent 可以补充测试并选择必要验证，但不得通过跳过、删除、改名规避或放宽断言制造通过。Agent 必须如实汇总实际命令、退出码、结果和未验证项；平台不把 Agent 自述改写为测试通过。验证超时或环境异常不能判定通过，旧验证事实在代码变化后只作为历史记录。
- 删除对话时，批次作为一个整体原子归档、恢复或删除，不能遗留成员重新拼成孤立批次；终态历史批次升级为同一 owner 视图以保持可删除。默认保留源、目标、候选工作树、分支与提交。
- 平台不读取 `.flowpilot/conflict-tests.json`，不运行固定门禁、选测脚本、失败归类、自动修复轮或 CI 等待。旧固定门禁模块与逐条执行分支不保留兼容入口，数据库旧列和历史记录只做无损迁移。

标准测试与检查入口：

| 目的 | 命令 | 目录或范围 |
| --- | --- | --- |
| Python 单元/集成测试 | `.\.venv\Scripts\python.exe -m pytest -q` | `backend/tests/`，优先精确到 `文件::用例` |
| 前端单元测试 | `node --test` | `frontend/*.test.mjs` |
| 项目 JavaScript 测试入口 | `npm test` | `package.json` 中 `scripts.test` 覆盖的测试 |
| 前端及资源构建 | `npm run build` | `frontend/workbench/`、`frontend/collab-flow/` 及静态资源 |
| Python 静态编译检查 | `.\.venv\Scripts\python.exe -m compileall -q backend` | 后端源码，仅用于缺少测试时的补充 |
| 浏览器与桌面冒烟 | `npm run smoke`、`npm run smoke:guide`、`npm run smoke:ui-motion`、`.\desktop\smoke.ps1` | 受影响界面或桌面壳 |

上表供 Agent 按目标仓库规则和改动范围自行选择验证，不是平台固定门禁清单。

## 增量维护

- 模块职责、关键入口、架构约束、协作流程或验证命令变化时，在同一提交中更新本文件；使用者步骤变化时同步更新 `README.md`。
- 普通内部实现或局部缺陷修复无需机械更新本文件；只有开发导航或约束真正变化才更新。
- 保持精简：不复述源码，不记录流水账，不写个人路径、临时状态或易过期数量；详细设计放 `docs/`，面向使用者的步骤和截图放 `README.md`。
