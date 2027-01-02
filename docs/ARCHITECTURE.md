# FlowPilot 系统架构与后端设计规范

本文档定义 FlowPilot 的整体系统架构、核心模块职责，以及团队成员在扩展后端接口、工作流工具与评审 Agent 时必须遵守的设计规范。

---

## S0 入口和兼容边界

服务继续把 `frontend/dist/` 作为静态根目录。旧页面的哈希资源与独立脚本是一组受保护的运行依赖。历史工程 30b0ef3 可构建，但无法复现 v1.2.0 的对话、上传和模型管理实现，不能用它的构建产物覆盖现有目录。

项目任务原型独立维护在 `frontend/workbench/`。构建器校验引用与脚本语法后，在同一文件系统暂存，再替换带所有权标记的 `dist/workbench/`。桌面默认进入原首页 `/`，侧栏“代码工作台”加载 `/workbench/?embedded=1`。设置 `FLOWPILOT_PREVIEW=1` 且入口资源完整时直接打开 `/workbench/`。单实例桌面壳复用运行中的窗口，切换前要退出原窗口。预览脚本向子进程传入专用数据库与 WebView2 资料路径。

模拟详情通过 `/workbench/#18` 等示例入口访问，仅保留页面内存状态。真实工作台使用 SQLite 保存任务与仓库配置。

### S5 跨 Agent 独立审查与可追踪交接

`backend/review_adapters.py` 封装统一只读审查适配器（`claude` 本机受限只读 CLI、`aliyun` 纯文本结构化审查、`codex_independent` 同工具独立只读会话对照及离线测试替身），并同步细化了 `backend/aliyun_adapter.py` 的脱敏异常分类与 JSON 代码块兼容。

`backend/peer_review.py` 实现持久化交接与状态机：首次升级自动生成 `<库名>.pre-s5-*.sqlite3` 备份后创建 `wb_peer_review`、`wb_review_finding`、`wb_handoff_event` 三表；接入 S4 `WorkbenchScheduler` 以 `exclusive_write=False` 只读并发执行；采用「结果返回持久化 → 转交送达」两阶段模型，支持 `POST /changes/{id}/peer-reviews/{review_id}/redeliver` 仅重试转交而不重跑审查器；按需开启（`FLOWPILOT_PEER_REVIEW=0` 可关闭新发起并保留历史只读）。前端 `frontend/workbench/peer-review.jsx` 嵌入变更审阅页，动态比对当前快照并标记旧意见过期，支持逐条采纳/拒绝（必填理由）与一键 `handoff-revise` 退回开发修正重入 S3。

### S4 多项目任务队列、取消与中断恢复

`backend/scheduler.py` 实现持久化调度队列（`wb_scheduler_config` 默认并发上限 5，范围 1–15；`wb_queue` 记录任务排队、运行、取消与中断恢复状态）及同仓库 `exclusive_write` 写锁。首次升级自动在原库旁创建 `<库名>.pre-s4-*.sqlite3` 备份。

相对 `/api/workbench` 的核心接口：`GET /overview`、`PUT /scheduler/config`、`POST /tasks/{id}/cancel`、`POST /changes/{id}/checks/runs/{run_id}/cancel`、`POST /queue/{id}/cancel`、`POST /items/{kind}/{id}/resolve`、`GET /items/{kind}/{id}/handoff`。

支持四态取消（`stopped_dispatch` / `cancelling` / `cancelled` / `cancel_uncertain`）、Windows 进程树终止、启动时按 PID 存活核对且绝不自动重跑写入任务；全局并发上限在 `frontend/dist/app-settings.js` 的“设置 → 高级设置”中调节，`frontend/workbench/overview.jsx` “任务总览”页只读展示当前值。

### S3.1 项目清单与候选快照

沿用工作台的同源与会话令牌检查。下列路径均相对 `/api/workbench`。

| 接口 | 约定 |
|---|---|
| `GET /repositories/{id}/checks` | 返回当前 revision 和 items。新仓库从第 0 版空清单开始 |
| `PUT /repositories/{id}/checks` | 提交读取时的 revision 和完整 items。事务内核对旧版本，过期返回 409，成功递增版本。只存配置，参数以字符串数组保存，不填写密钥 |
| `GET /changes/{id}/checks/snapshot` | 仅接受待审候选，重新核对工作区归属、任务、基准、目标、候选树、暂存区和文件内容。工作区含额外文件、原始字节与候选不一致或读取不完整时拒绝生成。返回 snapshot、content、revision 和关联提交 |

`wb_checklist` 按仓库和版本保留清单，解除绑定会级联删除该仓库清单。已存在工作台表且尚无检查运行表时，首次升级用 SQLite 备份 API 在原库旁保存 `<库名>.pre-s3-*.sqlite3`，校验后才建表。回退先退出所有实例，另存当前数据库，再用备份副本恢复，Git 分支独立保留。

每项检查包含稳定 id、名称、需求说明、类型、必选标志、程序及参数、相对目录和超时。快照摘要包含任务标识、基准、候选、目标旧值、完整内容摘要和清单版本。原仓库未提交内容不计入隔离候选。核对快照本身不会执行命令或证明需求已经通过。

### S3.2–S3.4 检查执行、返工和接受

在 `/api/workbench/changes/{id}` 下提供以下接口。工作台会话和同源校验沿用 S1。

| 路径 | 输入与结果 |
|---|---|
| `GET /checks` | 返回当前快照、清单、逐项最新结果、证据历史及接受凭据。检查进行中、无必选项、必选结果不完整或过期时不给接受凭据 |
| `POST /checks/preview` | 提交 check_id。返回基准、候选、程序绝对路径、参数、目录、超时、权限提示、环境指纹和确认摘要。预览只读取，不调用程序 |
| `POST /checks/runs` | 提交 check_id、confirmation、confirmed 与 request_id。重新计算确认范围后异步执行。相同请求幂等，同仓库只允许一个检查运行 |
| `POST /checks/manual` | 提交 check_id、snapshot、request_id、status 和非空 note。自动项仅允许登记跳过，人工项可登记通过或失败 |
| `POST /revise` | 提交任务 digest、request_id、confirmed 和反馈 feedback。离线调用另传新 ops。同一任务的新尝试回到草稿，必须重新确认。独立目录和 Git 内部引用按尝试区分 |
| `POST /accept` | 在原修改决策中增加 approval。接受绑定候选、清单、最新证据及目标分支旧值。交付前再读取工作树和 Git 目标，实际交付提交与审核提交相同 |

`backend/verification.py` 管理授权与证据，`wb_check_run` 保存执行和人工记录，`wb_check_invalid` 记录已观察到的证据失效，`wb_candidate_history` 归档退回尝试。已接受任务的 review 字段记录交付依据。服务中断后通过原有租约核对活跃检查，没有持有者的执行记环境阻塞，不自动重试。旧 S2 历史不会补造通过证据。

`backend/check_runner.py` 用 Git 对象按原始字节导出两个临时副本。逐参数启动绝对路径程序，最小环境，运行前核对程序摘要。测试需要可识别的真实执行计数，构建要求正常退出。已有必选失败也阻止接受。工作目录、输出尾部和失败标识随记录保留。没有自动安装依赖、联网隔离或操作系统沙箱。Windows 批处理入口不直接启动，使用解释器或可执行文件。清单和人工记录不要写入秘密。详见 [S3 验收与回退](preview/s3/README.md)。

### S2 隔离修改

默认启用修改任务，设置 `FLOWPILOT_CHANGES=0` 停用新写入。本机 Codex 在独立工作树中自主修改多个文件。阿里云通道限单文件连续行替换，离线调用可以明确指定操作。三者均由 `backend/change_files.py` 校验候选，`backend/change_git.py` 管理工作树和有条件的本地分支交付。工作树隔离不保证进程权限隔离。

### S1 本地仓库边界

进入“代码工作台”后加载同源 `/api/workbench` 接口。服务检查本机 Host、来源和会话令牌。绑定只保存根路径关联。读取由后端限定到 HEAD 普通文件，列表只检查元数据，预览才批量读取所选对象。Windows 桌面宿主用标准输入检测退出，Git 子进程必须使用独立管道或空输入。

SQLite 新增 wb_repo、wb_task、wb_confirmation、wb_attempt、wb_event。预览正文不入库，确认摘要绑定当前服务实例、内容、配置和十分钟有效期。重试保留历史。本机 Codex 使用只读工作树，可不指定文件。退出码非零时拒绝读取报告。详见 [隔离验证](preview/s1/README.md)。

用户主动调用 `POST /api/workbench/tools/isolation-test` 时，仅运行固定的 WSL2 合成用例，不接受路径、命令或仓库内容。使用独立命名空间和临时根目录，返回严格校验的 JSON 证据。该接口不会运行 Linux Codex，也不能更改执行权限。带版本校验的 Linux CLI 专项检测仅供命令行离线复测。

`POST /api/workbench/tools/codex/check` 在独立临时目录中以标准输入输出接入 App Server，使用固定回环模拟服务。只验证合成请求、事件和报告。检查模型输入时须同时检查顶层和消息中的嵌套工具。空环境、只读沙箱和无指令文件来源均不能单独作为放行依据。详见 [接入实测](preview/s1/README.md)。

### S1 阿里云模型执行

`GET /api/workbench/tools/aliyun` 只展示当前库中名称为 `aliyun`、协议为 `openai`、地址为 `https://maas.qianwenaiapi.com/compatible-mode/v1` 的唯一配置及密钥绑定状态。不会切换文档工作流的活动供应商。预览脚本使用独立数据库，不会自动继承个人密钥。

S1 在本机 CLI 可启动且连接可用时预选 `codex_aliyun`。临时 App Server 仅对接一次性回环服务。服务校验末条用户消息和随机标记后调用无参数回调，回调只能发送原先确认的请求。CLI 工具声明、其他上下文和任何新增字段均不转发。校验模型结果与 CLI 返回一致后复核报告和引用。单独的 `aliyun` 选项不经过 CLI。`codex` 订阅直连仍只允许预览。没有自动回退或自动外发。

`POST /api/workbench/tasks/preview` 的 `tool` 支持 `aliyun`。可用 `ranges` 按相对路径指定升序的原始行号，例如 `{"backend/main.py":"40,509-513"}`，未指定的已选文件按全文发送。服务端从 HEAD 重建带行号的片段，问题和片段合计不得超过 96 KiB。页面展示完整 JSON 请求体。目的地、模型、密钥引用指纹、任务范围、版本与内容参与确认摘要，指纹不返回页面。

确认后，服务端重新核对摘要和密钥绑定。后台只向固定的聊天补全接口提交一次纯文本请求，最多输出 1600 tokens，禁止重定向、自动重试和工具调用。报告必须覆盖所有指定文件，且行号不能超出所选范围。结果需人工复核。模型名和可核实用量随尝试保存，历史任务补充默认工具 codex 和空范围，不改动原 run 表。

## 1. 整体架构概览

FlowPilot 采用 **本地优先（Local-First）、单机一体化** 架构，每位开发者在各自电脑的 `127.0.0.1` 上独立运行完整系统：

- **Frontend (`frontend/dist/`)**：基于 Glisse 液态玻璃体系与 React Flow 画布构建的浅色工作台界面。外壳与交互层（`shell.js/css`、`paper.css`、`motion.css`、`rail.js/css`、`controls.js/css`、`toolbar.js`、`sky.js`、`press.js`）为清晰可读的纯文本模块，由后端直接静态托管；最后加载的 `unify.css` 统一定义 `--ui-glass-*` 玻璃令牌与按钮、弹窗、输入、Choice 和原生控件的材质，分段控件、搜索框和下拉分别复用 Glisse `SegmentedControl`、`SearchField` 与 `controls.js` 的 `Choice`，协作工作台与需求分析共用液态玻璃点格画布，规范见 [UI-STANDARD](UI-STANDARD.md)。
- **Backend (`backend/`)**：基于 Python 3.12 + FastAPI + Pydantic v2 + SQLite 构建，提供项目管理、文档解析、DAG 图编译与并发执行、多角色评审 Agent 调度与 DeepSeek 智能规划接口。
- **Desktop (`desktop/`)**：基于 Windows .NET WinForms + WebView2 的轻量高清桌面壳（已开启 Per-Monitor V2 High-DPI 感知并内嵌品牌图标），通过 `desktop/host.py` 启动本地随机端口后端并加载 `frontend/dist/`；启动器读取服务标准输出时忽略日志与通知行，只在解析并校验出合法 HTTP(S) URI 后加载 WebView2。

---

## 2. 后端核心模块职责 (`backend/`)

| 模块文件 | 核心职责 |
| :--- | :--- |
| `main.py` | FastAPI 应用工厂 (`create_app` / `app_factory`)、SQLite 持久化、并发步骤执行器 (`execute_steps`)、运行租约防重入、内置 4 套回放示例与静态前端托管。 |
| `scheduler.py` | 多项目持久化任务队列（`wb_queue`、`wb_scheduler_config`）、全局并发上限控制（1–15）、同仓库写独占锁、四态取消与 Windows 进程树终止、启动中断恢复及脱敏交接摘要（支持 `analyze` / `change` / `check` / `peer_review` / `workstream`）。 |
| `parallel_git.py` / `parallel_planner.py` / `parallel.py` | S6 同一需求并行开发：DAG 方案拆分与范围重叠预警、独立多 worktree 并发写与范围越界拦截、三路合并独立集成与冲突归因、桥接 `wb_change` 复用 S3/S5 验收审查、有限返工停机保护（轮次/时长/无进展）及部分/全部本地分支交付。 |
| `engine.py` | 工作流契约模型 (`Contract` / `Workflow`)、DAG 拓扑编译与校验 (`compile_graph`)、12 项工具目录 (`tool_catalog`) 与节点执行分发 (`evaluate`)。 |
| `agents.py` | 多角色评审 Agent（需求识别 `identify`、风险评估 `risk`、验收标准 `acceptance`、综合评审 `review`），采用结构化交接对象通信，不共享自由聊天历史。 |
| `planner.py` | 任务意图解析与工作流草稿生成，输出严格受 Pydantic 校验，生成草稿绝不自动执行。 |
| `document_tools.py` | 章节切分、长文档分块并发提炼、三级引文校验与 Markdown 报告生成。 |
| `providers.py` | 多供应商模型会话转发、SSE 流式解析及兼容网关降级重试。 |
| `key_store.py` | Windows 本机 DPAPI 安全密钥加密与持久化存储。 |
| `cli_agents.py` | 多 CLI 探测、本机模型发现、参数与环境变量构建。 |
| `main_agents.py` | 需求主 Agent 会话、执行器能力/预设、子任务路由与持久化调度队列。 |
| `attachments.py` | 主 Agent 多格式附件受控存储（`wb_main_agent_attachment`）、图片/PDF/Office/文本解析、摘要注入与分页读取。 |
| `codex_main_agent.py` | Codex App Server 持久化主 Agent 运行器。 |
| `conversations.py` | 多轮对话历史持久化与恢复。 |
| `kanban.py` | 需求看板：待办、开发中、待合并、已完成四列状态，优先级、标签、负责人、位置排序与拖放持久化，可选择 GitHub Issues 作为在线来源。 |
| `github_issues.py` | GitHub Issues 需求池适配器：Issue 与看板字段映射、`fp:*`/`priority:*` 标签写回、分页拉取与本地缓存。 |
| `git_tree.py` | 任意本地仓库/worktree 的 Git 工作台：引用与拓扑、提交历史、worktree 管理、受控写操作、冲突处理、操作日志、Reflog 恢复与批量操作。 |
| `git_proxy.py` | Git 网络操作的代理解析：读取 `FLOWPILOT_GIT_PROXY`、标准代理环境变量或 Windows 系统代理，并为 Git 子进程注入代理配置与清理绕过变量；模型 API 不经过此模块。 |
| `github_pr.py` | 可选的 GitHub Pull Request 协作：复用本机 Git Credential Manager 的浏览器 GitHub OAuth 登录，登录凭据通过 Windows DPAPI 仅保存在本机 SQLite，经 Git 代理访问 GitHub REST API，支持 PR 列表、详情、创建、编辑、评论、状态切换、合并以及合并后的受限本地快进。 |
| `git_agent.py` | Git Agent 执行器适配层：复用本机模型密钥处理冲突，校验并写回完整文件内容，暂存后继续 Git，维护任务派发、执行反馈与验证待运行状态；CLI 执行器接口已预留。 |
| `office_documents.py` | Word（`.docx`）与 PowerPoint（`.pptx`）正文及表格解析。 |
| `deepseek_api.py` | DeepSeek HTTP 客户端封装，统一超时、重试与错误码映射。 |
| `tests/` | 覆盖文档处理、工作流引擎、多供应商调用、智能规划、需求看板与 Git 工作台的 159 项自动化测试。 |

---

### 项目文件

单文件上传上限为 20 MiB。前端各入口共享 documents.js，服务端独立校验扩展名及流式累计大小。engine.py 读取 UTF-8 文本、Markdown 和文本型 PDF，office_documents.py 解析 DOCX、PPTX 正文及表格，按演示顺序读取幻灯片。Office 压缩包单项解压上限 20 MiB，合计 40 MiB。本地读取和报告流程支持大文本，分析节点保留 256000 字符限制。

### 模型调用和首页任务

桌面端的服务端口会变化，非敏感的供应商配置通过 `GET /api/settings/models` 和 `PUT /api/settings/models` 在本地 SQLite 表 `model_settings` 保存并恢复。序列化字段与接口契约均排除 API Key。

首页无附件的普通问答不创建项目。附加文件后发送任务时，通过 `PUT /api/projects/guided/{operation}` 创建新项目，同一个操作编号可安全重试。上传文件后，本地评审使用已有协作模板，原文转报告使用读取与报告节点。新项目先保存已校验的计划，用户确认后才创建运行。

`POST /api/chat` 接收消息、连接配置、可选项目 ID 和默认同供应商最近六轮上下文。通过 /api/conversations 在本地 SQLite 单独保存问答及关联项目 ID，首页和工作台共用对话历史。失败轮保留用户目标，未完成的回答以中断状态代替。切换供应商或接口地址后默认隔离聊天正文。发送“继续”时先尝试从本地记录恢复。仅当用户同意分享上文时才把相应对话发送给新供应商。服务按项目 ID 读取文件名和 ID，不将文件正文带入聊天。高级编辑继续使用原有的 `/plan` 接口。

同一对话保存附件 ID 和经校验的计划快照。恢复计划时检查文件 ID、重新校验流程并展示确认卡，不覆盖已有画布。旧记录缺少快照时用原始任务重新规划。明确的单文档摘要使用本地标准流程并走同一套图与文件校验。`local_only` 请求无法在本机完成规划时会返回 `needs_context`，不会请求模型。只有已展示确认卡、模型配置保持一致时，“继续”才等效于确认运行。

`providers.stream_text` 读取供应商 SSE 正文增量，兼容直接返回 JSON 的服务。`planner.chat` 隔离模型回复末尾的 `<flowpilot-plan>` 草稿，共用规划器的图校验与文件归属检查。浏览器通过 `chat-stream.js` 消费 NDJSON 的 `delta`、`done` 和 `error` 事件。只有完整的 `done/draft` 才能展示可执行计划。停止生成会中止请求，保留已经显示的文本。

`POST /api/providers/models` 和 `POST /api/providers/test` 使用 `connection` 对象，字段为 `protocol`、`base_url` 和 `model`。前者只查模型目录，后者发送单条简短探测消息。规划和运行可携带同一对象。未传对象的旧调用仍使用 DeepSeek。工作流中已有的 `mode: "DeepSeek"` 保持兼容，在界面显示为“在线模型”，实际调用服从本次请求。

`providers.py` 负责 OpenAI 兼容 Chat Completions 与 Anthropic Messages 的协议转换。自定义地址限公网 HTTPS，不跟随重定向。密钥通过请求头中的引用在后端解析，与连接参数一起通过 `ModelSession` 传入规划器和工作线程，不写入流程或全局变量。新增协议需同步测试列模型、探测、结构化输出和异常处理。

### 协作开发数据

协作开发与工作流执行彼此独立，共用同一个本地 SQLite：

- `GET/POST /api/kanban`、`PATCH/DELETE /api/kanban/{id}` 管理需求。每张需求保存 `project_repo` 与 `source`（`local`/`github`）；`GET /api/kanban?repo=…` 只返回该项目当前来源的需求，省略 `repo` 时返回当前来源的全部需求。状态允许 `backlog/doing/ready/done`；旧库初始化时会把 `review` 迁移为 `ready` 并重建 CHECK 约束。GitHub 需求禁止本地删除（返回 409），只调整 `position` 等本地字段时不触发 GitHub 写回。优先级只允许 `high/medium/low`；同一列用浮点 `position` 排序，写入后归一化为整千间隔。旧数据初始化时先继承已领取卡片的仓库；只有一个已领取项目时，同看板的未领取卡片归入同一项目。
- `GET/PUT /api/kanban/settings` 读取和保存当前选中的项目看板与来源（`local`/`github`，按项目保存在 `requirement_project.source`）及 Issue 仓库远端（`github_remote`：`upstream`/`origin`，默认 `upstream`，按项目保存）；设置响应附带解析出的 `github_target`（仓库全名、链接与实际远端）或 `github_target_error`。非空路径先经 Git 树校验为本地 Git 仓库再写入 `requirement_board`；`requirement_project` 保留所有访问过的项目（包括尚无需求的项目）。`GET /api/kanban/projects` 返回已有项目列表，供顶部项目切换器使用。
- `POST /api/kanban/github/sync` 按项目配置的 `github_remote` 解析对应 GitHub 仓库并分页读取全部 Issue（排除 PR）写入本地缓存：标题/正文对应标题/说明，assignee 缺失视为未领取，`fp:doing/fp:ready` 映射进行中/待合并（旧 `fp:review` 自动归入待合并），关闭 Issue 映射已完成，`priority:*` 映射优先级，其余 Label 映射为标签；同步不会覆盖本地的 `repo/branch/worktree/position`。未领取 Issue 只有同时带 `fp:approved` 且存在与当前标题/正文指纹一致、作者具备仓库写权限的 FlowPilot 批准记录时才进入待办，单独添加标签或批准后修改正文都会回到待审核。GitHub 模式下创建、更新、领取、删除与 Agent 拆解都会通过 API 创建、更新或删除 Issue，写回前按需创建控制标签；删除会先调用 GitHub API 删除对应 Issue，成功后再移除本地卡片，失败时保留本地卡片并返回错误；未领取需求写回时清空 assignee 与 `fp:*` 标签，已完成写回为关闭 Issue。领取先由当前 GitHub 账号更新负责人与 `fp:doing` 并复查，再创建 worktree，失败时回滚 Issue 状态。Issue 表单模板位于 `.github/ISSUE_TEMPLATE/requirement.yml`，其优先级下拉在缺少 `priority:*` 标签时作为优先级回退来源。
- `POST /api/kanban/decompose` 使用请求头中已保存的模型密钥和所选连接调用一次 Agent，按真实、可操作、容易复现和验收的功能点把当前需求拆成至少 1 条自包含的子需求（不设固定条数，系统保护上限 50 条）；本机需求直接写入待办，GitHub 模式下逐条创建 Issue，当前账号具备仓库写权限时每条分别记录批准并进入待办，否则进入待审核。模型按 `requirement`（一句大白话需求）与 `acceptance`（一句怎么操作、看到什么就算通过）输出，后端整理成“需求：… / 验收：…”的简洁说明，并兼容旧的 `detail` 格式；拆分不按文件、函数或实现步骤细碎切分，也不需要考虑文件冲突，因为每条子需求之后各自领取并创建独立 worktree。它不保存父需求或模型会话；后端校验 JSON、数量、标题长度和说明完整性，失败时不写入看板。待办列按流程编号（1A、1B、2A…）排序；点击卡片会按流程分组可视化各条链当前进行到哪个阶段。
- 拆解出的每条子需求带 `key`（`S1/S2` 表示串行步骤，`D1/D2` 表示可并行任务）与 `depends_on` 依赖列表；后端按最长依赖链计算阶段，同阶段子需求可并行，`S2` 必须依赖 `S1`，前置未完成时领取接口会返回 409 阻止领取。
- `POST /api/kanban/{id}/suggest-names` 为待办需求一次性调用所选 Agent，仅根据卡片标题和说明生成并净化分支名与 worktree 目录名，返回给领取表单继续修改；不保存模型会话，也不改变需求。分支仅接受 `feat/fix/refactor/test/docs/chore` 前缀和小写 ASCII slug，worktree 名只允许单个安全文件夹名。
- `POST /api/kanban/{id}/claim` 只接受待办需求，填写可选分支名和 worktree 路径，仓库固定取需求自身绑定的 `project_repo`。后端在仓库锁内复用 Git 树的同步与 `create_worktree`：请求 `sync_main=true` 时，Fork 仓库（同时配置 `origin` 与 `upstream`）先复用一键同步逻辑把 `origin/main` 与本地 `main` 快进到 `upstream/main`，普通仓库则把本地 `main` 从其跟踪上游快进；未开启同步时只 Fetch。随后确认本地 `main` 与同步目标提交完全一致，再从本地 `main` 创建指定分支和 worktree；分支留空时使用 `requirement/<需求短编号>`，路径留空时沿用 Git 树的自动命名。只有创建成功才把卡片移到 `doing` 并保存仓库、分支和 worktree 路径，校验或同步失败时卡片保持原状态（GitHub 模式回滚 Issue 状态）。
- `GET /api/git/overview?repo=…`、`GET /api/git/topology?repo=…&integration=…&branches=…&branches=…&scope=…` 读取仓库概览与开发拓扑。`repo` 可省略，省略时使用项目根目录；也可传入任意本地文件夹，后端先验证目录和 `git rev-parse`。`integration` 指定本地或远端集成分支，可省略后自动选择。`branches` 为可重复的关注分支参数，最多 64 个；不存在的分支放入 `filter.missing` 而不阻断其余筛选。兼容旧的单值 `branch` 参数。关注筛选保留各关注引用的完整祖先集合、分叉点和共同祖先，因此合并提交的多个父节点仍可重建；`scope=unmerged` 可在此基础上只保留未并入主线的提交。响应中的 `lanes` 是受图形聚焦和范围过滤的分支，`all_lanes` 始终保留全部本地分支，供“分支与工作树”管理列表使用。
- `GET /api/git/graph?repo=…&skip=…&limit=…` 按拓扑顺序追加更早的提交，每批最多 300 条。首页随拓扑一起返回。
- `GET /api/git/commits?repo=…&ref=…&query=…` 与 `GET /api/git/commits/{sha}?repo=…` 读取提交图、分支/标签装饰、文件 numstat 和 diff。diff 超过 200000 字符时截断并标记。
- `PUT /api/git/topology/notes` 保存分支负责人、状态、备注和颜色。备注以仓库公共 Git 目录为键，因此在主工作树和链接 worktree 中打开同一仓库时共享。
- `POST /api/git/branches`、`POST /api/git/branches/delete` 在指定提交创建本地分支或删除本地分支。删除默认使用安全模式，只有用户勾选后才使用强制删除；正在工作树中检出的分支和 `main`/`master` 会被拒绝。
- `POST /api/git/operations` 执行 `merge` 或 `rebase`；`POST /api/git/worktrees/create|delete|sync|lock` 管理 worktree。删除 Worktree 时，未提交的已跟踪改动始终以 409 禁止；检测到未跟踪或忽略内容（如 `.trash/`、`backend/data/`）时先返回清理范围、风险和内容快照令牌，确认后单次允许清理。确认后内容变化会返回新快照并要求重新确认；批量删除会先预检全部目标，存在待确认项时不会启动任何删除任务。`POST /api/git/commit|checkout|fetch|push` 与 `POST /api/git/commits/action` 执行需要干净工作树的写操作。
- `POST /api/git/branches/sync` 按 `remote-to-local`、`local-to-remote` 或 `both` 同步本地分支与其远端上游。执行前始终 Fetch，优先使用分支已配置的远端上游名；远端领先时在干净工作树中快进（未检出分支只安全更新本地引用），本地领先时普通 Push，分叉、未提交改动、锁定或未完成操作时停止，不使用 force，也不自动 merge/rebase。Fetch 本身仍只更新远端跟踪引用。
- `POST /api/git/fork/sync` 同步 `upstream → origin`：先 Fetch `upstream` 与 `origin`，仅在 `origin` 落后且可快进时把上游引用快进推送到个人 Fork 分支；一致时不写入，Fork 领先时返回 `ahead` 并提示通过 Pull Request 提交，分叉时停止，不使用 force、不自动 merge、不改动本地工作树。`upstream` 领先或缺失分支等失败情况返回明确错误。
- `POST /api/git/fork/sync-main` 一键同步 `upstream/main → origin/main → 本地 main`：先 Fetch 并完整预检 `origin/main` 与本地 `main`，只有两者均可快进且检出本地 `main` 的工作树干净、未锁定、无未完成 Git 操作时才写入；随后不强推地快进个人 Fork，再更新或创建本地 `main`。任一处领先、分叉或被工作树状态阻塞时在推送前停止；不使用 force、不 reset，也不切换当前工作分支。
- GitHub PR 为可选能力：`GET /api/github/status` 返回本机连接与仓库状态；`POST /api/github/login` 发起 GitHub 登录，优先复用 Git Credential Manager 已有授权，否则打开浏览器完成 OAuth；`GET /api/github/login/{id}` 轮询授权结果，`DELETE /api/github/login/{id}` 取消登录并结束本次等待；`DELETE /api/github/connection` 仅断开 FlowPilot 保存的凭据，不影响系统 Git 登录；`PUT /api/github/connection` 保留为兼容入口。`PUT /api/github/upstream` 根据用户输入的 GitHub 网址校验并自动添加或更新 `upstream` 远端；`GET /api/github/upstream-branch` 只读比较 GitHub 上 `upstream/main` 与本地跟踪引用、`origin/main` 和本地 `main`，任一不同即返回更新状态，不执行 Fetch；`GET /api/github/pulls`、`GET/PATCH /api/github/pulls/{number}`、`POST /api/github/pulls`、`POST /api/github/pulls/{number}/comments|merge` 完成列表、详情、创建、编辑、评论和合并。当前仅支持 GitHub.com。状态接口同时解析 `origin` 与 `upstream`：存在不同 GitHub 仓库的 `upstream` 远端时识别为 Fork 协作，PR 列表/详情/创建/合并面向 `upstream` 原始仓库，创建时使用 `forkOwner:branch` 与 `head_repo`；PR 检查读取 `head.repo` 对应的提交；未配置有效 `upstream` 时状态返回 `upstream_required` 且 `repository` 为空，PR 端点以 409 拒绝并提示配置原始仓库，界面只展示网址配置表单，不再把 `origin` 当作原始仓库显示或回退创建同仓库 PR。客户端复用 `git_proxy.proxy_settings()` 且关闭环境变量直连例外，模型 API 不经过此代理；Git Credential Manager 子进程也注入同一代理并移除 NO_PROXY 直连例外。合并后经代理 Fetch 上游，仅在目标集成分支工作树干净且可快进时同步本地，并写入操作日志。Git 拓扑响应附带 `merge_records`，前端结合已合并 PR 和合并记录为 Squash 绘制避让真实连线的独立虚线关系，不修改真实提交父子关系与领先/落后计算；普通 Merge 不额外叠加 PR 标签。
- Git 树在 GitHub Fork 就绪后立即检查上游 main，之后每 60 秒调用 `GET /api/github/upstream-branch`，窗口聚焦沿用同一间隔。上游跟踪引用缺失或 SHA 不同时，调用 `POST /api/git/fetch` 更新该引用并刷新拓扑。失败后在下一轮重试，仓库锁内复核 SHA，避免同一仓库的关联工作树重复 Fetch。
- PR CI 反馈：`GET /api/github/pulls/{number}/checks` 返回该 PR 的 `repository`、`number`、`pull`（状态与 head 信息）、`checks` 和 `warnings`；`GET /api/github/pulls` 支持 `include_checks=true`，仅对当前页开放 PR（最多 20 个）附带轻量 `checks` 摘要，避免列表请求无限制放大 GitHub API 调用。`checks` 将 Check Runs 与提交状态统一归一化为 `success / failure / pending / skipped / neutral / unknown / none`，返回总状态、分类计数 `summary`、逐项 `runs`（含 `state`、`status`、`conclusion`、链接、起止时间和 `app`）及 `statuses`（含 `state`、描述、链接和创建者）；GitHub 权限不足或接口失败不得误报为“未配置 CI”或“检查通过”，列表摘要降级为 `unknown` 并保留错误提示。
- `GET /api/git/state`、`GET /api/git/conflicts` 与 `POST /api/git/conflicts/action` 检测 Merge/Rebase/Cherry-pick/Revert 状态、读取三方版本，并执行采用我方/对方、标记解决、继续、中止和跳过。
- `GET /api/git/operations/log` 读取 SQLite `git_operation_log`；`GET /api/git/reflog` 与 `POST /api/git/reflog/restore` 读取 Reflog 并把恢复点建成分支，重置当前分支必须显式确认且会先写备份引用。
- `POST /api/git/batch` 统一预览或执行多个 Rebase、快进 Merge、worktree 同步和 Push；执行前校验全部步骤，遇到冲突立即暂停。所有写操作由路由层 `_audit` 记录前后提交与引用快照。
- `POST /api/git/agent/task` 生成并落库 Agent 会话；`GET /api/git/agent/session/{session}`、`POST /api/git/agent/session|dispatch|pause|feedback|apply` 维护任务生成、派发、暂停、反馈和人工应用。`GET /api/git/agent/executors` 暴露 `model` 与预留的 `cli` 执行器。
- `POST /api/git/agent/resolve` 使用当前本机模型配置执行冲突闭环：模型可请求 `list/read/search` 获取调用方、类型、测试和相邻实现，再以 `write` 返回全部冲突文件的完整内容。FlowPilot 拒绝路径逃逸、符号链接和残留冲突标记；写回前备份到 `.git/flowpilot-agent/<session>/`，随后暂存并继续 Rebase/Merge。最多 6 轮复用同一会话，完成后创建 `verification_pending` 任务，`validation` 保持 `not_run`，不得把 Git 完成误报为测试通过。当前 `model` 执行器没有终端和测试执行能力；`cli` 执行器只保留统一接口，后续 Harness 需在同一任务状态机上补齐命令执行与测试反馈。

路径参数只用于 `git -C <path>`，不拼接 shell；引用和提交号分别经过正则与 `check-ref-format` 校验，所有 Git 命令 `shell=False`。冲突文件路径拒绝绝对路径、`..` 和 `.git` 内部文件。写操作统一检查工作树是否干净、是否锁定、是否存在未完成的 Git 操作。仓库的 `worktree list --porcelain` 结果会补齐路径、HEAD、detached/bare/locked 与逐 worktree 未提交文件数；分支拓扑并行计算 merge-base、领先/落后、上游与同一提交的远端/标签指向。

`git_proxy.py` 只作用于 Git 子进程。解析顺序为 `FLOWPILOT_GIT_PROXY`、标准代理环境变量、Windows 当前用户系统代理；检测到代理时通过 `-c http.proxy=…` / `-c https.proxy=…` 强制 Git 使用，并从子进程环境中移除 `NO_PROXY` / `no_proxy`，不读取 Windows 的 `ProxyOverride` 本机直连例外。`FLOWPILOT_GIT_PROXY=direct` 可显式关闭。模型与供应商 API 请求不应用这套代理规则。

## 3. 后端设计规范（团队开发必读）

### 3.1 路径与单机独立运行规范
- **禁止硬编码绝对路径或特定 IP**：所有路径必须基于 `ROOT = Path(__file__).resolve().parent.parent` 计算：
  - 前端目录：`ROOT / "frontend" / "dist"`
  - 内置示例：`ROOT / "examples"`
  - 本地数据库：默认 `ROOT / "data" / "flowpilot.sqlite3"`（支持通过 `FLOWPILOT_DB` 环境变量覆盖，便于测试隔离）。
- 后端默认只绑定 `127.0.0.1`，不引入强制账号登录或局域网共享数据库逻辑。

### 3.2 接口与数据契约规范
- **严格 Pydantic 校验**：所有请求体与工作流节点参数均继承 `Contract`（严格字段与类型约束），拒绝未声明或非法参数。
- **确定性 HTTP 错误码**：
  - `400`：参数格式非法（如无效 API Key 字符）
  - `401`：缺少本次请求所需的 DeepSeek API Key
  - `404`：项目、文件、运行记录或报告不存在
  - `409`：需用户确认外部发送范围，或重复提交同一 `run_id`
  - `422`：工作流 DAG 校验失败（存在环路、自环、未知节点、重复连线、缺参、未注册工具、上游类型不匹配等）
- **错误与兼容**：错误信息面向用户、中文说明并给出下一步；不得返回堆栈、内部绝对路径、模型密钥、GitHub Token 或 CLI 敏感环境变量。新增字段优先可选并给默认值，不删除既有路由或改变已有字段语义；对外 ID 作为不透明字符串处理。
- **幂等与并发**：可重试的创建/同步/派发/入队等写请求应支持幂等键或操作编号，客户端超时后可查询原结果；并发修改同一资源时返回冲突并拒绝静默覆盖。

### 3.3 DAG 引擎与多角色 Agent 规范
- **先编译校验，后执行**：任何保存或执行工作流的入口都必须经过 `compile_graph(flow)` 校验，确保有向无环图合法且上下游端口类型匹配。
- **并发与独立分支容错**：`execute_steps` 使用线程池并发执行无依赖节点；单个分支失败时不得破坏互不依赖分支的结果，且必须完整保留运行快照与节点耗时。
- **结构化交接（Agent Handoff）**：新增评审或处理 Agent 时，必须在 `agents.py` 中定义明确的 Pydantic 输出结构，禁止将原始聊天上下文无限制拼接传递。

### 3.4 安全与密钥隔离规范
- **本机密钥** 使用 Windows 当前账户 DPAPI 加密，密文和随机引用保存在 SQLite 的 api_keys 表中，支持重启后恢复。保存新密钥时通过 Authorization 发送，后续仅用引用。服务端校验协议和地址，使用供应商编号、协议和地址绑定密文。移除供应商、变更地址或清除密钥时删除原凭据。禁止明文回退，且绝不写入日志或前端明文。
- **CLI 第三方 API 密钥** 同样经 Windows DPAPI 加密保存在本地 SQLite（`wb_main_agent_rule.api_key_cipher`），接口仅返回脱敏提示，仅在拉起 CLI 子进程时按环境变量映射注入且不写入日志或前端，支持单独保留或清除密钥。
- **GitHub 登录凭据** 同样使用 Windows DPAPI 加密并绑定独立 purpose，仅保存在本地 SQLite `github_connection` 表；接口返回值、日志、仓库与协作状态均不包含明文，断开连接会删除密文，但不会撤销系统 Git Credential Manager 中的 GitHub 授权。
- **外发二次确认**：涉及将本地文档正文发送到外部大模型的执行请求，必须要求前端显式传入 `confirmed=true` 与 `allow_external=true`。

### 3.5 测试与回归规范
- 新增或修改后端工具、API 路由或校验逻辑时，必须在 `backend/tests/` 中补充对应测试用例，且保证 `.\.venv\Scripts\python.exe -m pytest -v` 100% 通过。
- 若新增内置工具，请同步更新 `engine.py` 中的 `tool_catalog()` 与 `backend/tests/test_milestone.py` 中的工具集合断言。
- 外部 GitHub API、CLI Harness 和模型调用在测试中使用 mock/fake，不依赖真实密钥、公网或用户仓库；至少覆盖网络/同步失败、重复入队、脏/锁定 Worktree、分叉、冲突、路径逃逸、`main` 中途更新、测试失败、AI/CLI 不可用、人工取消与暂停后不写回等失败路径。

### 3.6 跨模块与扩展设计约束

- **模块边界即数据所有权边界**：前端外壳、工作台、协作页面、领域模块与外部适配器分层；每个模块负责自身校验、持久化和状态转换。跨模块通过领域 API/服务或明确适配层交互，不直接读写其他模块的内部 SQLite 表或内部字段。
- **前端 UI 统一与控件复用**：全局玻璃令牌与公共控件兜底集中在最后加载的 `frontend/dist/unify.css`，页面样式只保留布局与尺寸，不复制或重绘 Glisse 材质，也不隐藏 `.lg-drawn` 或覆盖 `--lg-rim`；分段控件、搜索框和下拉分别复用 Glisse `SegmentedControl`、`SearchField` 与 `controls.js` 的 `Choice`，禁止新增原生 `<select>`；`frontend/dist/vendor/glisse.js` 由生成脚本产出，禁止手改。规范见 [UI-STANDARD.md](UI-STANDARD.md)。
- **复用与职责分离**：通用工作台与开发协作共用项目、上下文、模型/密钥和执行底座，但不把现有文档评审 Agent 改造成开发 Agent，也不重复实现已有 Git/Worktree 操作；新能力优先独立模块、适配层或清晰扩展点，避免继续膨胀超大文件。
- **本地优先与共享显式**：本地工作台在无外部服务时仍可运行；共享需求、PR/Checks 和合并队列必须有明确共享数据源或协调者，外部系统（GitHub Issues/Projects、PR/Checks、CLI Harness、队列协调器）放在可替换适配器后，便于 mock/fake 测试。同步失败保留待同步标记和重试入口，不伪造成功状态，不把个人 SQLite 当多人数据库。
- **W0 核心对象与不变量**：至少固定“项目 / 需求 / 工作包绑定（需求 ↔ 分支 ↔ Worktree ↔ Agent 会话 ↔ PR ↔ 测试记录）/ 测试记录 / 队列项”概念，字段名由实现决定。一个需求同一时刻对应一个负责人、一个开发分支、一个活跃 Worktree 和一个 PR（人工改绑需留历史）；需求状态只允许 `未做 / 在做 / PR 待审 / 等待合并 / 已合并`，失败退回 `在做`。
- **状态、失败与可恢复**：状态使用有限枚举与集中映射；失败区分参数/配置、冲突、权限、网络、超时、模型/CLI、测试失败；耗时任务（后台工作流、Agent 开发、测试执行、CI/队列轮询）提供可查询进度、取消/重试和恢复入口。轮询在结束、失败或关闭后停止，刷新失败保留上次有效结果并显示错误与更新时间；暂停/取消/人工接管后迟到结果不得写回。
- **Git、Worktree 与队列**：沿用现有 `shell=False`、路径/引用校验、干净/未锁定/无未完成 Git 操作检查、禁止强推/重置等约束。分支同步先 Fetch 再快进或普通 Push；共享合并队列必须由单一协调者/共享锁/GitHub Actions 等串行化，候选必须在隔离 Worktree 中基于最新 `main` 验证，验证期间 `main` 变化时失效重验，禁止拿本地分支直接替换 `main`。
- **开发 Agent 与 CLI Harness**：模型连接/密钥/流式/会话复用现有模块；开发 Agent 使用结构化结果交接，不无限拼接聊天历史；工具白名单限制在所属 Worktree，读/列目录/搜索拒绝路径逃逸，写入前备份且同一文件/目录写操作加锁或串行化，命令/测试统一走测试执行器而非模型拼 Shell。一个需求的父会话与子 Agent 共用同一 Worktree、分支和未提交修改；队列按真实 Worktree 锁键调度，只读任务可并行，写任务与同一工作区的其他读写任务互斥。写任务失败或取消保留现场并暂停后续写任务，不生成独立快照或结构化档案，验收读取实际 Git diff 与测试结果。执行器统一支持 `model` 和 `cli`；CLI 适配器显式配置命令、参数、模型组合、工作目录、超时与取消，参数列表启动并捕获退出码/输出/错误，返回统一结构化结果；支持基于同一底层 CLI 创建多模型/思考强度预设、路由级模型/思考强度覆盖、本机模型缓存动态发现与留空透传以兼容 Magpie 等本地代理网关。验证状态严格区分 `not_run / passed / failed`，Git 完成或模型自述不得当作测试通过。
- **工作流与需求沉淀**：工作流继续“先编译校验，后执行”，新增节点必须经过 `compile_graph`；运行/评审报告/对话进入项目上下文时保留来源（项目、文件、运行/节点/消息 ID）和权限过滤；工作台结果沉淀到共享需求池需保留来源链接并幂等，重复点击不得重复创建等价需求；后台运行与重试沿用现有模式。

## 后台运行与重试

对话和工作台向 `POST /api/projects/{key}/runs` 提交 `background: true`。服务先校验流程和外发授权，再由工作线程取得运行锁、写入运行快照及待执行步骤，提交成功后返回 HTTP 202 和运行 ID。省略该选项仍同步返回完整结果。客户端通过 `/api/runs/{id}/progress` 获取轻量进度，结束后读取详情。切换页面或刷新不会取消已接收的任务。运行依赖本机后台进程，服务异常退出后，下一次启动按运行锁识别中断记录。

对话页丢失响应时先查询原 ID。用户确认重试失败或中断的流程后才生成新 ID，沿用流程快照和项目文件引用，使用当前确认的模型连接。重试会重跑所有节点并保留原记录。模型返回空正文或结构错误时不自动重复调用，旧记录中的空 JSON 解析异常在展示时转换为中文提示。
