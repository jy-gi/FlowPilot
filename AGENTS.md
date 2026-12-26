# FlowPilot 开发导航

本文件面向参与 FlowPilot 开发的 Agent，用于快速定位代码、遵守架构边界和协作交付。行为以最新源码与测试为准；更完整的设计背景见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)、[`docs/UI-STANDARD.md`](docs/UI-STANDARD.md)、[`docs/DATA-FLOW-AND-PERMISSIONS.md`](docs/DATA-FLOW-AND-PERMISSIONS.md) 和 [`docs/FlowPilot构建与协作贡献规范.md`](docs/FlowPilot构建与协作贡献规范.md)。

## 项目架构

FlowPilot 是本地优先的多 Agent 代码工作台：FastAPI 在本机提供 API 和静态页面，SQLite 保存需求、会话、任务与证据，Git 管理工作树和交付，模型或 CLI 按用户确认的权限执行。当前主导航为 Git 树、需求看板、Agent 规则、主 Agent、冲突合并 Agent、需求分析和使用指南；后端仍保留 DAG 文档工作流及 `/workbench/` 预览能力。

| 领域 | 源码路径 | 职责与关键入口 |
| --- | --- | --- |
| 应用与运行隔离 | `backend/main.py`、`workbench.py`、`runtime_isolation.py`、`sqlite_runtime.py` | `app_factory` 创建应用并托管页面；`workbench.py` 注册 `/api/workbench`；运行隔离阻止关联 Worktree 连接主数据库，SQLite 工具统一超时和短事务。 |
| 需求分析与看板 | `backend/panorama.py`、`panorama_ai.py`、`kanban.py`、`requirement_attachments.py`、`github_issues.py` | 需求目标与范围分析、看板状态、依赖、附件、GitHub Issues 同步和领取；领取会核对主线并创建工作树与主 Agent 会话。 |
| 主 Agent 与执行器 | `backend/main_agents.py`、`main_agent_*.py`、`codex_main_agent.py`、`codex_rpc.py`、`cli_agents.py`、`attachments.py`、`backend/harness/` | 会话上下文、CLI 能力与路由、Codex App Server、通用 CLI 沙箱、附件、运行状态、Commit/PR 预览和验收。主 Agent 路由从 `main_agents.py` 查起。 |
| Git 与 Worktree | `backend/git_tree.py`、`git_proxy.py`、`worktree_env.py`、`worktree_ops.py`、`github_pr.py` | 分支拓扑、差异、合并与同步、Worktree 生命周期、GitHub OAuth/PR、代理和受控删除。所有 Git 写操作集中在此领域。 |
| 冲突与交付集成 | `backend/conflict_agent.py`、`conflict_*.py`、`pr_integration.py`、`agent_delivery.py`、`process_tree.py` | 冲突检测、批量 PR 会话、独立冲突工作树、长期集成工作树顺序合入、候选预览、相关测试选择、返工/续跑、合并以及子进程树终止。 |
| 工作台与验证 | `backend/workbench.py`、`repositories.py`、`changes.py`、`change_*.py`、`checks.py`、`verification.py`、`scheduler.py`、`peer_review.py` | 仓库绑定、只读分析、隔离修改、候选快照、检查执行、证据失效、独立审查、队列恢复和验收。 |
| 并行与协作 | `backend/parallel.py`、`parallel_git.py`、`parallel_planner.py`、`workflow_templates.py`、`policy_resolver.py`、`pty_manager.py`、`collab_hub.py` | 多 Worktree 并行开发、集成与返工、模板策略、实时终端、Diff 批注和人工决策。 |
| 文档工作流 | `backend/engine.py`、`planner.py`、`agents.py`、`document_tools.py`、`office_documents.py`、`providers.py`、`key_store.py` | 保留的 DAG 工具、文档解析、结构化评审、模型协议和 DPAPI 密钥存储；新增工具需同步目录与测试。 |
| 维护与恢复 | `backend/maintenance.py`、`scripts/recovery.py`、`scripts/release_check.py` | 备份、诊断脱敏、白名单清理、恢复演练与发布一致性检查。 |
| 前端 | `frontend/dist/`、`frontend/workbench/`、`frontend/collab-flow/` | `frontend/dist/` 是实际静态根目录；`shell.js` 组装当前导航与页面，`shell.css` / `controls.css` / `motion.css` 与各页面样式维护天空透底与轻度 Glisse 液态玻璃体系，`press.js` / `sheet-motion.js` 负责果冻与喇叭形动效，工作台和协作流图由源码构建。 |
| 桌面与脚本 | `desktop/FlowPilot.cs`、`desktop/host.py`、`scripts/` | 桌面壳启动本地服务；`setup.ps1`、`dev.ps1`、`build.ps1`、`preview.ps1` 负责环境、开发和隔离预览。 |
| 测试与文档 | `backend/tests/`、`frontend/*.test.mjs`、`docs/` | pytest、Node 测试、浏览器/桌面冒烟，以及架构、UI、权限、迁移和协作规范。 |

核心启动链路：`desktop/FlowPilot.cs` → `desktop/host.py` → `backend/main.py:app_factory` → `frontend/dist/index.html` → `frontend/dist/shell.js`。主 Agent 的 HTTP 与动态协作工具入口在 `backend/main_agents.py`，Worktree 与 Git 入口在 `backend/git_tree.py`。

## 设计约束

- **本地优先与运行隔离**：服务默认绑定 `127.0.0.1`，禁止硬编码本机绝对路径或固定 IP。主数据库位于 `data/flowpilot.sqlite3`；关联 Worktree 必须使用 `data/worktrees/` 下的独立数据库，`runtime_isolation.py` 会拒绝连接主数据库。
- **密钥与授权**：模型、CLI 第三方 API 和 GitHub 凭据使用 Windows DPAPI 保存，不得在接口、页面、日志或仓库中返回明文。外部模型/CLI、代码写入、命令执行、Commit、Push 和合并都必须经过明确的用户确认，并绑定实际范围或确认摘要。
- **契约与状态**：请求和持久化对象使用 Pydantic 或集中模型严格校验；状态使用有限枚举。写操作应支持幂等键或操作编号，冲突时拒绝静默覆盖；失败、取消、阻塞和未验证必须如实记录，不能伪造成功或测试通过。
- **SQLite 并发**：使用 `sqlite_runtime.connect` 和 `short_transaction` / `release_write_transaction`，避免长事务持有写锁。数据库忙超时与锁错误应保留具体操作和可执行的恢复提示。
- **Git 安全**：Git 子进程使用参数数组和 `shell=False`，路径与引用必须校验。写前检查脏工作树、锁定和未完成 Git 操作；禁止擅自强推、reset、覆盖历史或清理非本任务 Worktree。共享 `.venv`、`node_modules` 联接在删除时只能解除链接，不能删除目标目录。
- **多 PR 集成安全**：每条待处理 PR 使用独立工作树，不同 PR 的文件、测试和会话互不共用；每个仓库/目标分支使用一个长期集成工作树顺序合入。验收合并前必须重新同步目标分支，并核对已验证目录树、PR 头提交、当前批次归属和仓库锁；目标分支变化后不得沿用旧验证。只有确认合入或明确放弃且任务空闲、没有未保存改动时才能清理工作树，清理前保存恢复引用并保留分支、提交和会话记录。
- **验证可追溯**：候选修改、检查、独立审查和人工接受绑定当前提交与内容；代码或基线变化后旧证据必须失效。缺少必选检查、环境阻塞或结果过期时不得接受；Change 修改与验收成功不等于已合并或已发布。
- **工作流与交接**：文档 DAG 保存或执行前必须通过 `compile_graph`；Agent 间使用明确的数据结构交接，不拼接无限制聊天历史。任务派发写清 scope、权限、限制和验收边界。
- **模块边界**：各领域负责自身校验、持久化和状态转换，跨模块通过领域服务或适配器交互，不直接读写内部表。GitHub、CLI、模型和外部存储放在可替换适配层后；新能力优先独立模块或清晰扩展点。
- **前端边界**：不要清空或整体覆盖 `frontend/dist/`。外层独立脚本直接在该目录维护；修改 `frontend/workbench/` 或 `frontend/collab-flow/` 后运行 `npm run build`，不手改生成目录 `frontend/dist/workbench/` 及生成的 `collab-flow.js/css`。界面与控件遵循 `docs/UI-STANDARD.md`：采用 PR #157 经典天空透底（`.fp-sky`）与轻度 Glisse 液态玻璃视觉体系（不铺不透明纯白遮盖天空背景，不隐藏 `.lg-drawn` 或覆盖 `--lg-rim`）；分段控件、搜索框和下拉分别复用 Glisse `SegmentedControl`、`SearchField` 与 `controls.js` 的 `Choice`，页面样式须排除 `:not([class*="lg-"])` 以免形成双框；统一天空玻璃勾选框在 `controls.css` 定义，全站果冻与喇叭形弹窗动效由 `motion.css`、`press.js` 与 `sheet-motion.js` 维护；`frontend/dist/vendor/glisse.js` 由 `node frontend/vendor-glisse.cjs` 生成，禁止直接修改。

## 协作规范

### 主 Agent 与子 Agent

- 主 Agent 负责理解需求、核对上下文、拆分可独立验收的工作、决定串并行、整合结果和最终验证。简单问答与小改动直接处理，不无故全仓扫描。
- 子任务必须包含目标、允许修改或只读范围、适用限制、预期产物和验收方式。只读任务保持只读；可写任务不得超出 scope 或借派发绕过权限和全局硬约束。
- 同一 Worktree 的写任务串行执行；只读调研和基于已完成改动的独立审查可并行。独立审查优先选择与实现执行器不同来源的模型；证据冲突时回到源码和测试核实。
- 主 Agent 交付前必须查询并整合所有子任务结果，核实失败、超时和未完成项；跨轮事实写入工作记忆。子 Agent 返回改动、验证、风险和未解决项，不自行 Commit、Push、合并或清理 Worktree。
- 子任务并发由 `_TASK_GATE` 限制；每个主 Agent 会话的执行中与排队中未完成任务合计受容量约束（默认 16，可在「Agent 规则 → 全局硬约束」调整）。满额时主 Agent 应先用 `wait_tasks` 等待部分子任务完成释放容量再继续派发，不再按单轮累计数量封顶；重复派发与连续无效调用会被检测并复用或拒绝，失去执行线程的停滞任务由 `reconcile_stale_subtasks` 回收。

### Worktree 管理

- 一个需求对应一个分支和独立 Worktree。只在当前绑定 Worktree 工作，不修改主工作区或其他 Worktree；开始时查看 `git status`，保留与任务无关的既有改动。
- Worktree 可能通过目录联接复用主仓库依赖。缺少依赖时按脚本准备，不删除联接目标；`scripts/dev.ps1` 会为关联 Worktree 选择独立数据库和端口。
- 除非当前任务明确授权，不执行 Commit、Push、Merge、Rebase、Reset、Cherry-pick 或删除 Worktree。测试后关闭本任务启动的进程，尤其是浏览器、服务端和子 Agent CLI。
- 交付时说明 Worktree 路径、改动摘要、验证命令与结果、遗留风险和 Git 状态。

### PR 提交与集成

1. 完成范围内实现与分层验证后检查完整 diff，只提交本任务文件，并写清变更目的、验证证据、风险和关联需求；未经用户确认不提交或推送。
2. 从任务分支向约定集成分支或 `main` 创建 PR。涉及 GitHub 时保持 `upstream`（原始仓库）→ `origin`（Fork）→ `local` 的边界，不把 `origin` 误当作上游。
3. 独立审查与项目 checks 必须验证 PR 头提交；新提交会使旧审查/检查失效，需重跑受影响项。必选检查失败或证据不完整时不得进入合并。
4. 集成前同步最新目标分支，只在授权范围内使用仓库约定的 Merge/Rebase。冲突必须保留可恢复状态，解决后重跑验证，再普通合并；禁止 force-push 或改写共享历史。
5. PR 就绪后由授权集成者或冲突合并 Agent 完成合并，更新需求为已完成并回写 Issue。PR、分支和 Worktree 清理需要明确授权，清理前检查运行、锁定和未提交状态。
6. 批量处理远端 PR 时，同一仓库同一时间只允许一个冲突执行轮次进入 Agent 修改、测试、推送或验收合并；同批次后续 PR 与同仓库其他批次排队等待。只有当前 PR 合并完成且目标分支更新后，下一条才能开始并基于最新目标分支重新验证。只读准备可按需并行，但不得并行测试或占用最终集成锁。

## 验证方式

环境要求：Windows 10/11、Python 3.12+、Node.js 22+、Git；桌面端还需 Microsoft Edge 与 WebView2 Runtime。

```powershell
# 初始化和桌面构建
.\scripts\setup.ps1
npm ci
.\scripts\build.ps1

# 浏览器开发：打开终端输出的地址
.\scripts\dev.ps1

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
.\desktop\smoke.ps1
```

新增或修改 API、状态转换、Git 操作、权限边界、Agent 路由和前端交互时必须补充对应测试。外部 GitHub、模型和 CLI 调用在自动化测试中使用 mock/fake，不依赖真实密钥和公网。纯文档改动至少验证 Markdown 链接、图片和源码路径；若改变文档中的命令或环境要求，应实际执行受影响命令。

### 冲突处理最低验证规则

- 冲突处理 Agent 根据待合并改动、冲突内容和真实依赖关系自主选择测试文件、具体用例及必要的构建或静态检查，不维护源码到测试的固定映射。测试用例必须动态选择，不能因为同文件还有一个无关用例就运行整份文件。
- 仅文档冲突时跳过功能测试，核对路径、链接和源码引用即可。
- 无净改动（合并结果目录树与目标基线一致）或仅文档改动时直接按规则跳过功能测试并记录原因，不调用选测 Agent，也不跑全量套件；无文件冲突但存在源码改动时，必须调用只读「仅选测」Agent，Agent 只返回选测 JSON，不修改工作区、不执行测试。
- 无冲突源码改动至少验证受影响模块；源码冲突至少验证冲突模块及相关功能；跨模块冲突补充集成测试；涉及公共接口、核心逻辑或影响范围不清时扩大范围，必要时执行全量测试。
- 缺少对应自动化测试时，从下表选择构建或静态检查补充，并明确标记无法覆盖的运行时行为。
- 每个 pytest 或 Node 用例在 `checks` 单独列一项，填写实际的 `selector`，并在 `coverage` 引用对应 ID。`integration` 和 `broad` 范围必须在真实集成用例上标记 `"integration": true`，说明验证的模块交互。
- Agent 产出的选测清单是本轮规则下限的直接证据。FlowPilot 校验路径覆盖、具体用例存在性和标准命令白名单；Agent 可以补充，不能删减、改名规避、跳过或弱化既有必跑项。
- Agent 清单缺失或无效时先补选一次，仍无效标记选测失败/验证受阻，不自动回退全量，也不能判定通过；重试时丢弃尚未通过校验的旧选测项，已进入验证的必跑项继续保留。全量测试仅在 Agent 明确判断需要或用户显式要求时执行。
- Agent 修复代码后会产生新的改动，FlowPilot 必须重新计算最低范围；保留原必跑项，并为新改动补充测试，不能沿用旧清单直接放行。
- 新增失败必须修复；main 上已有的失败单独记录、判断，能安全修复的也要顺手在当前 PR 修复，无法安全修复的再按既有链路转待办；依赖、程序、配置等环境异常标记为验证受阻，不能算作测试通过。
- 修复后重新执行仍保留并动态补充的完整必跑清单；通过后才进入集成、推送或合并。

标准测试与检查入口：

| 目的 | 命令 | 目录或范围 |
| --- | --- | --- |
| Python 单元/集成测试 | `.\.venv\Scripts\python.exe -m pytest -q` | `backend/tests/`，优先精确到 `文件::用例` |
| 前端单元测试 | `node --test` | `frontend/*.test.mjs` |
| 项目 JavaScript 测试入口 | `npm test` | `package.json` 中 `scripts.test` 覆盖的测试 |
| 前端及资源构建 | `npm run build` | `frontend/workbench/`、`frontend/collab-flow/` 及静态资源 |
| Python 静态编译检查 | `.\.venv\Scripts\python.exe -m compileall -q backend` | 后端源码，仅用于缺少测试时的补充 |
| 浏览器与桌面冒烟 | `npm run smoke`、`npm run smoke:guide`、`.\desktop\smoke.ps1` | 受影响界面或桌面壳 |

命令白名单来自目标基线本文件中的标准入口。若只声明了 `npm test`，仅允许对基线和候选中一致、直接调用 `node --test` 的单一路径模式做范围内的精确选测；FlowPilot 不接受 Agent 临时拼接任意 shell 命令。具体用例、检查组合和是否需要全量套件由冲突处理 Agent 按本轮事实决定。

## 增量维护

- 模块职责、关键入口、架构约束、协作流程或验证命令变化时，在同一提交中更新本文件；使用者步骤变化时同步更新 `README.md`。
- 普通内部实现或局部缺陷修复无需机械更新本文件；只有开发导航或约束真正变化才更新。
- 保持精简：不复述源码，不记录流水账，不写个人路径、临时状态或易过期数量；详细设计放 `docs/`，面向使用者的步骤和截图放 `README.md`。
