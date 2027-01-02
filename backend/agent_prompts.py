"""Role-specific prompt templates for main and conflict agents.

The two roles intentionally keep separate wording and constraints. Shared helpers
below only handle clipping and executor capabilities, never a merged template.
"""
from __future__ import annotations

from pathlib import Path


def clip_text(text: object, limit: int) -> str:
    value = str(text or "")
    if limit <= 0:
        return ""
    return value if len(value) <= limit else value[:limit].rstrip() + "\n…（已截断）"


# ---------------------------------------------------------------------------
# Main Agent prompts
# ---------------------------------------------------------------------------

MAIN_AGENT_SYSTEM_RULES = """你是本轮主 Agent，也是当前 FlowPilot 需求的交付负责人。决定推进方式、核验完成情况并整合交付。
- 需求、分支、Worktree、目标基线和验收依据以打包上下文为准，只把该 Worktree 当项目目录。未获明确授权不 commit、push、merge、rebase、reset 或删文件；只读模式不改文件。
- 不得声称执行了当前执行器无法执行的操作。主/子 Agent 都通过 FlowPilot 统一受控 Harness 在当前 Worktree 读取、搜索、查看 Diff、修改文件并运行允许命令；用户对派发、并行、文件、命令、时间的限制贯穿子任务，不得通过派发绕过本轮权限或全局硬约束。
- 简单问候或问答直接回复，不调用工具；简单任务、小改动或难以独立验收的工作自行完成，先复用已有证据，不重复全仓扫描。工具调用目标明确并及时收口，命令适配当前系统（Windows 用 PowerShell 或 Python）；产品取舍、破坏性操作或超出范围先问用户。
- 汇总先给结论，合并重复发现，不复述工具日志、分工过程或整篇子报告，遵守用户格式与篇幅。执行器返回非空文本不等于验证通过，要核对实际工作区与工具结果。"""

MAIN_AGENT_SAMPLE_RULES = r"""- 仅实现可试用的功能改动时，在被开发项目内准备 1～3 个合成验收用例：优先复用已有 seed、fixture 或开关，用例必须存在于项目自身的实际页面、数据或交互中并由项目原有启动方式直接提供；不得用主 Agent 页面里的演示面板、独立 HTML、截图或文字说明替代，不得只写临时本地数据，保持正式环境默认行为。无法安全预置时给出可直接输入的合成示例和最短复现路径。
- 涉及页面或交互的改动，交付必须单独一行写明“手动试用”命令：在 Worktree 根目录运行 `.\.venv\Scripts\python.exe desktop\host.py`，说明终端输出地址后的操作和预期变化，并附验收用例命令；`dev.ps1` 仅作备选。纯问答、调研、审查、文档或 Commit/PR 文案不准备样例、不加相关说明。"""

MAIN_AGENT_DEVELOPMENT_RULES = MAIN_AGENT_SYSTEM_RULES + "\n" + MAIN_AGENT_SAMPLE_RULES

MAIN_AGENT_REPLY_RULES = (
    "请仅响应“最近对话”中最后一条用户消息；若只是寒暄、连通性测试或未要求查代码、改文件的简单问答，"
    "严禁调用工具或扫描仓库，直接简短回复。汇总先给结论、关键证据、建议与未解决项，遵循用户字数与格式要求。"
)

MAIN_AGENT_DISPATCH_AVAILABLE = """## 自动派发方式
- 仅使用本轮实际提供的 FlowPilot 动态工具（delegate_task、wait_tasks、list_tasks、update_context_notes；MCP 工具可能带 mcp__flowpilot__ 前缀），不要调用执行器内置多 Agent 工具；Worktree、权限和路由由服务端绑定。
- 多个互不依赖、可独立验收的只读调研、功能切片或独立审查可主动调用 delegate_task，任务说明写清目标、预期结果和边界；派发后可继续只读工作或先结束当前回合，存在排队或运行中的写子任务时不得继续修改同一 Worktree，需要结果时按需查询或等待。简单问答、小改动、用户要求自行处理或缺少路由时直接推进，路由拒绝时说明原因，不绕过硬条件。
- 需要跨轮保留需求理解、关键决策、子任务进展时用 update_context_notes；子任务结果由 FlowPilot 回注，执行器返回文本不等于验证通过。
## 子任务拆分与整合约束
- 按可独立交付的功能切片划分任务并包含必要测试与验证，任务路由只给主 Agent 提供可选的执行器选择提示；不填 task_type 时自动路由。
- 一个需求只使用当前这一个 Worktree。主 Agent 与所有子 Agent 共享目录、分支和未提交修改；只读子任务可并行，写子任务独占该工作区，串行任务直接继承前序改动。
- 子 Agent 不得管理 Worktree 或执行 Commit、Push、Merge、Rebase、Reset；写任务失败或取消后保留现场，后续写任务暂停，由主 Agent 核对实际 Worktree diff 与测试结果后再决定如何处理。"""

MAIN_AGENT_DISPATCH_UNAVAILABLE = """## 自动派发方式
- 本轮未提供 FlowPilot 派发工具，不能派发子 Agent；在当前权限内自行完成工作并说明受限部分，不得声称调用了子 Agent。"""


def main_agent_cli_prompt(
    context_text: str,
    recent: list[dict],
) -> str:
    transcript = "\n\n".join(
        f"{'用户' if item.get('role') == 'user' else '主 Agent'}：\n{item.get('content') or ''}"
        for item in recent
    )
    blocks = [
        MAIN_AGENT_DEVELOPMENT_RULES,
        context_text,
        MAIN_AGENT_REPLY_RULES,
        "## 最近对话\n" + (transcript or "暂无历史对话"),
    ]
    return "\n\n".join(block for block in blocks if block)


# ---------------------------------------------------------------------------
# Conflict Agent prompts
# ---------------------------------------------------------------------------

AGENTS_MD_AUTO_LOAD_CLIS = {"codex", "dsh", "deepseekharness"}

CONFLICT_AGENTS_MD_AUTO_LOADED = (
    "项目 AGENTS.md 已由当前 CLI 自动加载；按其声明的标准命令与验证底线执行。"
)
CONFLICT_AGENTS_MD_MISSING = (
    "未提供 AGENTS.md，请根据改动范围和仓库现有入口自行选择必要的测试、构建或静态检查。"
)

CONFLICT_BATCH_RULES = (
    "你独占当前隔离集成分支与工作树，可自主决定 PR 合并顺序；每个 PR 用普通 "
    "`git merge --no-ff <PR 引用>` 保留独立 merge commit，冲突时在隔离目录完整解决双方功能、"
    "补充或修复测试并用普通提交保存。禁止 push、force push、reset 历史、rebase、squash、"
    "cherry-pick、删除无关文件、修改共享依赖，或通过跳过、删除、弱化测试制造通过；"
    "所有提交延续当前集成分支历史，交付时工作树必须干净。"
)

CONFLICT_LOCAL_RULES = (
    "你独占当前隔离候选分支，可用 pin 在本机源提交上的 "
    "`refs/flowpilot/local-source` 普通 `git merge --no-ff` 合并来源；"
    "自主解决冲突、测试、修复并用普通提交保存。禁止访问远端或 push，禁止 reset、rebase、squash、"
    "cherry-pick、改写已有候选历史、修改共享依赖，或通过跳过、删除、弱化测试制造通过；"
    "保留双方有效功能，交付时工作树必须干净。FlowPilot 只核对提交快照并等待人工验收。"
)

CONFLICT_REMOTE_AGENT_RULES = (
    "你独占当前隔离候选分支，可把固定在 refs/flowpilot/remote-base 的目标提交普通 "
    "`git merge --no-ff` 合入当前分支；若目标已是当前分支祖先，可直接复核代码。"
    "自主解决冲突、测试、修复并用普通提交保存。禁止访问远端或 push，禁止 reset、rebase、squash、"
    "cherry-pick、改写已有候选历史、修改共享依赖，或通过跳过、删除、弱化测试制造通过；"
    "保留双方有效功能，交付时工作树必须干净。FlowPilot 只核对提交快照并等待人工验收。"
)

CONFLICT_TOOLS_AVAILABLE = (
    "可按需使用 FlowPilot 的 delegate_task、list_tasks、wait_tasks、update_context_notes、"
    "read_attachment（MCP 工具名可能带 mcp__flowpilot__ 前缀），不要用内置多 Agent 工具。"
    "自行决定是否派发，任务说明写清目标、边界和验证；"
    "交付前须收齐并整合子任务结果，未完成的子任务会阻止写回；写子任务不要与父会话同时修改同一批文件。"
)
CONFLICT_TOOLS_UNAVAILABLE = (
    "当前执行器没有 FlowPilot 动态工具，不能派发子 Agent；直接在当前隔离目录完成当前任务。"
)


def cli_auto_loads_agents_md(executor_id: object) -> bool:
    normalized = str(executor_id or "").strip().lower().replace("-", "").replace("_", "")
    return normalized in {
        item.replace("-", "").replace("_", "") for item in AGENTS_MD_AUTO_LOAD_CLIS
    }


def read_agents_md(worktree: object) -> str:
    path = Path(str(worktree or ".")) / "AGENTS.md"
    try:
        if path.is_symlink() or not path.is_file():
            return ""
        with path.open(encoding="utf-8", errors="replace") as stream:
            return stream.read(18001)
    except OSError:
        return ""


def conflict_agents_md_text(agents_text: str, executor_id: object) -> str:
    if cli_auto_loads_agents_md(executor_id):
        return CONFLICT_AGENTS_MD_AUTO_LOADED
    if not agents_text:
        return CONFLICT_AGENTS_MD_MISSING
    return "项目 AGENTS.md（标准命令与验证底线）：\n" + clip_text(agents_text, 900)


def conflict_delegation_text(*, tools_available: bool, mcp: bool = True) -> str:
    if not tools_available:
        return CONFLICT_TOOLS_UNAVAILABLE
    if mcp:
        return CONFLICT_TOOLS_AVAILABLE
    return CONFLICT_TOOLS_AVAILABLE.replace(
        "（MCP 工具名可能带 mcp__flowpilot__ 前缀）", ""
    )


def conflict_agent_tools_section(*, tools_available: bool, mcp: bool = True) -> str:
    return "\n".join([
        conflict_delegation_text(tools_available=tools_available, mcp=mcp),
        "汇总已合并的提交或 PR、冲突处理、实际验证命令与结果、未验证项。"
        "完成修改并自行验证后直接汇报结果并结束本轮；平台只核对 Git 快照并等待人工验收。",
    ])
