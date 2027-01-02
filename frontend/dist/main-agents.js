import {createAgentReply} from './agent-reply.js'
import {createVirtualRow, fetchTimelinePages, mergeTimeline} from './main-agent-timeline.js'
import {collectImages, groupActivityTimeline, summarizeActivities} from './main-agent-activity.js'
const timelines = new Map()
let cachedAgentList = []
let cachedAgentListReady = false
const agentListGate = {revision: 0, issued: 0, applied: 0}
let catalogPromise, catalogUntil = 0
import {createCliModelField} from './cli-model-field.js'
import {subscribeDrafts, getDraft, setDraftText, beginDraftSend, finishDraftSend} from './main-agent-drafts.js'
import {
  acknowledgePreview,
  beginPreview,
  clearPreview,
  closePreview,
  consumeCompletedPreviewNotices,
  failPreview,
  failPreviewSubmit,
  finishPreview,
  finishPreviewSubmit,
  getPreview,
  getPreviewRevision,
  startPreviewSubmit,
  subscribePreviews,
  updatePreview,
} from './main-agent-previews.js'
import {
  clearOneClickPrState,
  getOneClickPrRevision,
  getOneClickPrState,
  isMainWorktreeTarget,
  isOneClickPrRunning,
  ONE_CLICK_PR_STEPS,
  oneClickPrProgressLabel,
  oneClickPrRetryLabel,
  oneClickPrStepNumber,
  startOneClickPr,
  subscribeOneClickPr,
} from './main-agent-one-click-pr.js'
import {createMainAgentSideChat} from './main-agent-side-chat.js'
import {createMainAgentCache} from './main-agent-cache.js'
import {createConfirmDialog, createConfirmController} from './confirm-dialog.js'
import {animateClothOpen, createJellyCollapse, getElementOriginRect, useAnimatedPresence, useJellyCollapse} from './sheet-motion.js'
let sessionToken = ''
const mainAgentCache = createMainAgentCache()

export const DEFAULT_MAIN_AGENT_PROMPT = '实现需求，可以积极派发子agent'

export function composerSendMode(event) {
  if (!event || event.key !== 'Enter' || event.repeat) return ''
  if (event.shiftKey || event.altKey) return ''
  if (event.nativeEvent?.isComposing || event.keyCode === 229) return ''
  return event.ctrlKey || event.metaKey ? 'queue' : 'steer'
}

export function shouldFillSuggestedPrompt(event, draft = '', busy = false) {
  if (!event || event.key !== 'Tab' || event.repeat) return false
  if (event.shiftKey || event.ctrlKey || event.metaKey || event.altKey) return false
  if (event.nativeEvent?.isComposing || busy) return false
  return !String(draft || '').trim()
}

export function pendingSummaryLabel(pendingMessages = [], busy = false, liveSteer = false) {
  const list = Array.isArray(pendingMessages) ? pendingMessages : []
  if (!list.length) return ''
  if (!busy) return `待执行消息（${list.length}），发送后继续`
  if (!liveSteer) return `待执行消息（${list.length}）`
  const queued = list.filter(item => item?.delivery === 'queue').length
  const steer = list.length - queued
  if (queued && !steer) return `排队消息（${list.length}），本轮结束后发送`
  if (queued && steer) return `待发送消息（${list.length}）· 排队 ${queued}`
  return `待接入消息（${list.length}）`
}

async function ensureToken(force = false) {
  if (sessionToken && !force) return sessionToken
  const response = await fetch('/api/workbench/session', {credentials: 'same-origin'})
  if (!response.ok) throw new Error('无法连接本地代码工作台。')
  const data = await response.json()
  sessionToken = String(data.token || '')
  if (!sessionToken) throw new Error('工作台会话中没有可用令牌。')
  return sessionToken
}

export async function request(path, options = {}, retry = true) {
  const token = await ensureToken(false)
  const headers = new Headers(options.headers || {})
  headers.set('X-Workbench-Token', token)
  if (options.body && !(options.body instanceof FormData) && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
  const response = await fetch('/api/workbench' + path, {
    credentials: 'same-origin',
    ...options,
    headers,
  })
  if (response.status === 403 && retry) {
    sessionToken = ''
    await ensureToken(true)
    return request(path, options, false)
  }
  let data = null
  try { data = await response.json() } catch {}
  if (!response.ok) {
    const message = data?.detail
    const text = typeof message === 'string'
      ? message
      : (message?.message || `请求失败（${response.status}）`)
    const error = new Error(text)
    error.status = response.status
    error.detail = message
    throw error
  }
  return data
}

const COLLAB_SNAPSHOT_FRESH_MS = 1500
const COLLAB_FLOW_POLL_MS = 4000
let collabFlowModule = null
let collabFlowModulePromise = null
let collabSnapshotPromise = null
let collabSnapshotCache = {
  mainAgents: [],
  conflicts: [],
  overview: null,
  errors: [],
  settled: false,
  refreshing: false,
  updatedAt: 0,
}
const collabSnapshotListeners = new Set()

function publishCollabSnapshot(patch) {
  collabSnapshotCache = {...collabSnapshotCache, ...patch}
  for (const listener of collabSnapshotListeners) {
    try { listener(collabSnapshotCache) } catch {}
  }
  return collabSnapshotCache
}

export function normalizeCollabAgent(agent) {
  if (!agent || typeof agent !== 'object') return agent
  const packet = agent.context_packet && typeof agent.context_packet === 'object'
    ? agent.context_packet
    : {}
  const tasks = Array.isArray(agent.tasks)
    ? agent.tasks
    : (Array.isArray(packet.tasks) ? packet.tasks : [])
  const taskStates = agent.task_states && typeof agent.task_states === 'object' && !Array.isArray(agent.task_states)
    ? agent.task_states
    : (
        packet.task_states
        && typeof packet.task_states === 'object'
        && !Array.isArray(packet.task_states)
          ? packet.task_states
          : {}
      )
  return {...agent, tasks, task_states: taskStates}
}

export function collabSnapshotForUi(cache = collabSnapshotCache) {
  return {
    mainAgents: Array.isArray(cache.mainAgents) ? cache.mainAgents.slice() : [],
    conflicts: Array.isArray(cache.conflicts) ? cache.conflicts.slice() : [],
    overview: cache.overview || null,
    errors: Array.isArray(cache.errors) ? cache.errors.slice() : [],
    loading: !cache.settled,
    refreshing: Boolean(cache.settled && cache.refreshing),
    hasCache: Boolean(cache.settled),
  }
}

function preloadCollabFlowModule() {
  if (collabFlowModule) return Promise.resolve(collabFlowModule)
  if (!collabFlowModulePromise) {
    collabFlowModulePromise = import('./collab-flow.js')
      .then(mod => {
        collabFlowModule = mod
        return mod
      })
      .catch(problem => {
        collabFlowModulePromise = null
        throw problem
      })
  }
  return collabFlowModulePromise
}

function refreshCollabSnapshot({force = false} = {}) {
  if (collabSnapshotPromise) return collabSnapshotPromise
  if (
    !force
    && collabSnapshotCache.settled
    && Date.now() - collabSnapshotCache.updatedAt < COLLAB_SNAPSHOT_FRESH_MS
  ) {
    return Promise.resolve(collabSnapshotCache)
  }
  publishCollabSnapshot({refreshing: true})

  async function read(path, label, apply) {
    try {
      const data = await request(path)
      apply(data)
      return {ok: true}
    } catch (problem) {
      return {ok: false, error: `${label} · ${problem?.message || String(problem)}`}
    }
  }

  const pending = Promise.all([
    read('/main-agents?view=all&include_tasks=true', '主 Agent', data => {
      const items = Array.isArray(data?.items) ? data.items.map(normalizeCollabAgent) : []
      publishCollabSnapshot({mainAgents: items, settled: true, updatedAt: Date.now()})
    }),
    read('/conflict-agents/sessions?include_archived=true', '冲突会话', data => {
      publishCollabSnapshot({conflicts: Array.isArray(data?.sessions) ? data.sessions : []})
    }),
    read('/overview', '代码任务', data => {
      publishCollabSnapshot({overview: data || {}})
    }),
  ]).then(results => publishCollabSnapshot({
    errors: results.filter(item => !item.ok).map(item => item.error),
    settled: true,
    refreshing: false,
    updatedAt: results.some(item => item.ok) ? Date.now() : collabSnapshotCache.updatedAt,
  }))
  collabSnapshotPromise = pending.finally(() => {
    collabSnapshotPromise = null
  })
  return collabSnapshotPromise
}

function preloadCollabWorkbench() {
  preloadCollabFlowModule().catch(() => {})
  refreshCollabSnapshot().catch(() => {})
}

export function workspaceCleanupConfirmation(detail) {
  return detail?.code === 'worktree_delete_confirmation_required' ? detail : null
}

export function workspaceBatchCleanupPlan(targets = [], previewItems = []) {
  const pending = (previewItems || []).filter(
    item => item?.requires_confirmation && item?.confirmation,
  )
  const blocked = (previewItems || []).filter(item => item && !item.ok)
  const tokens = Object.fromEntries(pending.map(item => [
    item.agent_id, String(item.confirmation?.token || ''),
  ]))
  let message = ''
  if (pending.length) {
    const sections = pending.slice(0, 5)
      .map(item => `${item.worktree_path}\n${item.confirmation.message || item.error || ''}`)
      .join('\n\n')
    const remaining = pending.length > 5
      ? `\n\n另有 ${pending.length - 5} 个工作树需要确认。`
      : ''
    message = `检测到以下工作树包含未跟踪或忽略内容。继续后将清理并删除这些工作树及本地内容（分支保留）：\n\n${sections}${remaining}`
  } else {
    message = `将清除 ${(targets || []).length} 个已完成工作树：移除工作树目录及 Git 工作树登记，删除未跟踪或忽略内容（包括 data/、.trash/ 和缓存），保留 Git 分支；已跟踪但未提交的代码改动会被阻止。`
  }
  if (blocked.length) {
    message += `\n\n以下工作树当前不会清除：\n${blocked.slice(0, 5)
      .map(item => `${item.worktree_path}（${item.error || '状态已变化'}）`)
      .join('\n')}`
  }
  message += '\n\n确认一次处理全部目标吗？'
  return {
    pending,
    blocked,
    tokens,
    message,
    confirmLabel: pending.length ? '确认清理并删除' : '清除工作树',
  }
}

const STATUS = {
  needs_selection: {label: '待选择执行器', tone: 'setup'},
  waiting: {label: '等待发送', tone: 'ready'},
  queued: {label: '排队中', tone: 'busy'},
  running: {label: '执行中', tone: 'busy'},
  error: {label: '执行失败', tone: 'error'},
  cancelled: {label: '已取消', tone: 'idle'},
  timeout: {label: '已超时', tone: 'error'},
  done: {label: '已完成', tone: 'ready'},
  failed: {label: '失败', tone: 'error'},
  blocked: {label: '冲突阻塞', tone: 'error'},
}

export function statusOf(agent) {
  if (agent?.status === 'done' && agent?.requirement_status === 'ready') {
    return {label: '待合并', tone: 'merge'}
  }
  return STATUS[agent?.status] || {label: agent?.status || '未知', tone: 'idle'}
}

export function isCompletedWorkspace(agent) {
  return Boolean(
    agent?.can_cleanup
    && agent?.requirement_status === 'done'
    && agent?.requirement_pr_state === 'merged'
    && agent?.workspace_exists
    && !['queued', 'running'].includes(agent?.status)
    && !agent?.cleanup_active
  )
}

export function isCompletedConversation(agent) {
  return Boolean(
    agent?.can_clear_conversation
    && agent?.requirement_status === 'done'
    && !['queued', 'running'].includes(agent?.status)
    && !agent?.cleanup_active
  )
}

export function currentSubtaskStatus(task, messages = []) {
  if (task?.status) return task.status
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const status = messages[index]?.metadata?.status
    if (status) return status
  }
  return 'queued'
}

export function subtaskTypeLabel(task = {}) {
  const taskType = task?.task_type == null ? '' : String(task.task_type).trim()
  if (!taskType) return '未分类'
  const taskTitle = task?.task_title == null ? '' : String(task.task_title).trim()
  return taskTitle || taskType
}

export function groupSubtaskStatusMessages(messages = []) {
  const groups = new Map()
  for (const [index, message] of messages.entries()) {
    const metadata = message?.metadata || {}
    if (metadata.event !== 'subtask_status') continue
    const taskId = metadata.task_id ? String(metadata.task_id) : ''
    const key = taskId ? `task:${taskId}` : `message:${message.id ?? index}`
    const group = groups.get(key) || {key, taskId, messages: []}
    group.messages.push(message)
    groups.set(key, group)
  }
  return [...groups.values()].map(group => ({
    ...group,
    latest: group.messages.at(-1),
  }))
}

export function groupSubagentEvents(events = []) {
  const groups = new Map()
  for (const event of Array.isArray(events) ? events : []) {
    if (event?.actor !== 'sub_agent' || !event.task_id) continue
    const taskId = String(event.task_id)
    const items = groups.get(taskId) || []
    items.push(event)
    groups.set(taskId, items)
  }
  return groups
}

export function appendTraceEvents(current = [], incoming = []) {
  const merged = Array.isArray(current) ? current.slice() : []
  const seen = new Set(merged.map(event => event?.id).filter(Boolean))
  for (const event of Array.isArray(incoming) ? incoming : []) {
    if (!event) continue
    if (event.id) {
      if (seen.has(event.id)) continue
      seen.add(event.id)
    }
    merged.push(event)
  }
  return merged
}

function formatTraceValue(value) {
  if (typeof value === 'string') return value
  try { return JSON.stringify(value ?? {}, null, 2) } catch { return String(value ?? '') }
}

function traceEventItems(event = {}) {
  const items = event.data?.items
  return Array.isArray(items) ? items.filter(item => item && typeof item === 'object') : []
}

function traceOutputValue(output) {
  if (output == null || output === '') return ''
  const reference = output && typeof output === 'object' && output.id && output.has_raw !== false
  return reference ? '' : formatTraceValue(output)
}

function traceToolName(event = {}) {
  const data = event.data || {}
  if (data.tool || data.name) return String(data.tool || data.name)
  const match = String(event.title || '').match(/[:：]\s*(.+)$/)
  return match ? match[1].trim() : ''
}

export function traceEventLabel(event = {}) {
  const data = event.data || {}
  const tool = traceToolName(event)
  if (event.kind === 'command') {
    if (data.phase === 'started') return '命令开始'
    if (data.phase === 'completed') return '命令结束'
    return '终端命令'
  }
  if (event.kind === 'tool_call') return tool ? `工具调用 · ${tool}` : '工具调用'
  if (event.kind === 'tool_result') return tool ? `工具返回 · ${tool}` : '工具返回'
  if (event.kind === 'file_change') return '文件变更'
  if (event.kind === 'error') return event.title || '执行异常'
  if (event.kind === 'text') return event.title || '模型输出'
  if (event.kind === 'progress') return event.title || '执行进度'
  return event.title || event.kind || '执行记录'
}

function commandActivitySummary(command) {
  const script = String(command || '')
  if (/\b(pytest|vitest|npm test|node --test)\b/i.test(script)) return '运行测试'
  if (/\bgit (status|diff|log)\b/i.test(script)) return '核对 Git 变更'
  if (/\b(rg|Select-String|grep)\b/i.test(script)) return '搜索代码'
  if (/\b(Get-Content|read_text|cat)\b/i.test(script)) return '读取文件'
  if (/\b(Get-ChildItem|ls|dir)\b/i.test(script)) return '浏览目录'
  return '运行终端命令'
}

const ACTIVITY_ACTIONS = {
  read_file: '读取文件', list_files: '浏览目录', search_code: '搜索代码', run_command: '运行命令',
  write_file: '写入文件', apply_patch: '修改文件', delegate_task: '派发子任务',
  wait_tasks: '等待子任务', list_tasks: '查看任务进度', update_context_notes: '更新会话笔记',
}

export function describeActivity(event = {}) {
  const data = event?.data || {}
  const args = data.args || {}
  const tool = data.tool || data.name
  if (data.diagnostic) {
    return [event.title || (data.recoverable ? '可恢复工具错误' : 'CLI 诊断'), tool]
      .filter(Boolean)
      .map(value => String(value).slice(0, 64))
      .join(' · ')
  }
  const command = data.command || args.command
  if (command) return commandActivitySummary(command)
  const target = args.title || args.path || args.query
  const label = ACTIVITY_ACTIONS[tool] || (tool ? '调用工具' : event.title)
  return [label, target && String(target).slice(0, 64)].filter(Boolean).join(' · ')
}

function compactSubtaskSummary(value) {
  const text = String(value || '').replace(/\s+/g, ' ').trim()
  return text.length > 120 ? `${text.slice(0, 119)}…` : text
}

function subtaskEventSummary(event = {}) {
  const kind = event.kind || ''
  const data = event.data || {}
  const command = data.command || data.args?.command
  if (command) return commandActivitySummary(command)
  if (kind === 'progress') {
    const summary = compactSubtaskSummary([event.title, event.detail].filter(Boolean).join(' · '))
    return summary || '正在处理'
  }
  if (['tool_call', 'tool_result', 'file_change', 'text'].includes(kind)) return traceEventLabel(event)
  if (kind === 'error') return '执行遇到错误'
  return '正在处理'
}

export function subtaskProgressSummary(status, events = []) {
  const state = String(status || 'queued')
  if (!['queued', 'running'].includes(state)) return ''
  const latest = [...(Array.isArray(events) ? events : [])]
    .reverse()
    .find(event => event && (event.kind || event.title || event.detail))
  const summary = latest ? subtaskEventSummary(latest) : ''
  if (summary) return summary
  return state === 'queued' ? '等待执行' : '正在处理'
}

export function subtaskStatusLabel(status) {
  const state = String(status || 'queued')
  if (state === 'failed' || state === 'error') return '执行失败'
  if (state === 'timeout') return '执行超时'
  if (state === 'blocked') return '已暂停'
  return statusOf({status: state}).label
}

export function traceEventText(event = {}) {
  const data = event.data || {}
  const detail = String(event.detail || '')
  if (event.kind === 'command') {
    const items = traceEventItems(event)
    if (items.length) {
      return items.map(item => {
        const itemData = item.data || {}
        const command = String(itemData.command || item.detail || '').trim()
        const lines = []
        if (command) lines.push('$ ' + command)
        if (itemData.phase === 'completed') {
          if (itemData.exit_code != null) lines.push('exit code: ' + itemData.exit_code)
          const output = traceOutputValue(itemData.output)
          if (output) lines.push(output)
        } else if (itemData.phase === 'started') {
          lines.push('命令正在执行…')
        }
        return lines.join('\n')
      }).filter(Boolean).join('\n\n') || detail || event.title || ''
    }
    const command = String(data.command || detail || '').trim()
    const lines = []
    if (command) lines.push('$ ' + command)
    if (data.phase === 'completed') {
      if (data.exit_code != null) lines.push('exit code: ' + data.exit_code)
      const output = traceOutputValue(data.output)
      if (output) lines.push(output)
    } else if (data.phase === 'started') {
      lines.push('命令正在执行…')
    }
    return lines.join('\n') || detail || event.title || ''
  }
  if (event.kind === 'tool_call') {
    const items = traceEventItems(event)
    if (items.length) {
      return items.map(item => {
        const itemData = item.data || {}
        const requested = itemData.args ?? itemData.arguments
        return [item.detail, requested == null ? '' : formatTraceValue(requested)].filter(Boolean).join('\n')
      }).filter(Boolean).join('\n\n') || detail || event.title || ''
    }
    return [detail, formatTraceValue(data.args ?? data.arguments ?? {})].filter(Boolean).join('\n')
  }
  if (event.kind === 'tool_result') {
    const items = traceEventItems(event)
    if (items.length) {
      return items.map(item => {
        const itemData = item.data || {}
        return [item.detail, itemData.result == null ? '' : formatTraceValue(itemData.result)].filter(Boolean).join('\n')
      }).filter(Boolean).join('\n\n') || detail || event.title || ''
    }
    return [detail, data.result == null ? '' : formatTraceValue(data.result)].filter(Boolean).join('\n')
  }
  if (event.kind === 'file_change') {
    const changes = Array.isArray(data.changes) ? data.changes : []
    if (changes.length) {
      return changes.map(change =>
        [change?.status || change?.kind || 'changed', change?.path || change?.file || ''].filter(Boolean).join(' ')
      ).join('\n')
    }
    return detail || event.title || ''
  }
  return detail || event.title || ''
}

function traceNarrativeText(event = {}) {
  return String(event.detail || event.data?.text || event.data?.content || '').trim()
}

function traceEventTone(event = {}) {
  const data = event.data || {}
  if (
    event.kind === 'error'
    || data.fatal
    || data.ok === false
    || (event.kind === 'command' && data.exit_code != null && data.exit_code !== 0)
    || (event.kind === 'tool_result' && data.result?.ok === false)
  ) return ' error'
  if (event.kind === 'command') {
    if (data.phase === 'started') return ' task-running'
    if (data.phase === 'completed' && data.exit_code === 0) return ' task-done'
  }
  if (event.kind === 'progress' && event.title === 'CLI 执行') return ' task-running'
  return ''
}

export function indexSubtaskTasks(tasks = [], taskStates = {}) {
  const index = new Map((Array.isArray(tasks) ? tasks : [])
    .filter(task => task?.id)
    .map(task => [String(task.id), task]))
  for (const [id, state] of Object.entries(taskStates || {})) {
    if (!state) continue
    const existing = index.get(id)
    if (!existing) {
      index.set(id, {...state, id})
      continue
    }
    const merged = {...state, ...existing, id}
    for (const key of ['task_type', 'task_title']) {
      if (!String(existing[key] || '').trim() && String(state[key] || '').trim()) merged[key] = state[key]
    }
    index.set(id, merged)
  }
  return index
}

export function orderAgentsForDisplay(agents) {
  const priority = agent => {
    if (agent?.status === 'waiting') return 2
    if (agent?.status === 'done' && agent?.requirement_status === 'ready') return 0
    return 1
  }
  return (Array.isArray(agents) ? agents : [])
    .map((agent, index) => ({agent, index}))
    .sort((left, right) => {
      return priority(right.agent) - priority(left.agent) || left.index - right.index
    })
    .map(item => item.agent)
}

export function chooseAgentId(agents, {
  preferredId = '',
  selectedId = '',
  showArchived = false,
  silent = false,
} = {}) {
  const visible = orderAgentsForDisplay((Array.isArray(agents) ? agents : [])
    .filter(agent => showArchived ? agent.archived : !agent.archived))
  const wanted = preferredId || selectedId
  if (wanted && visible.some(agent => agent.id === wanted)) return wanted
  if (silent && selectedId) return selectedId
  return visible[0]?.id || ''
}

export function updateAgentArchived(items, agentId, archived, patch = {}) {
  const nextArchived = Boolean(archived)
  return (Array.isArray(items) ? items : []).map(item => {
    if (item.id !== agentId) return item
    return {
      ...item,
      archived: nextArchived,
      archived_at: nextArchived
        ? String(patch.archived_at ?? item.archived_at ?? '')
        : '',
      ...(patch.updated !== undefined ? {updated: patch.updated} : {}),
    }
  })
}

export function removeAgentById(items, agentId) {
  return (Array.isArray(items) ? items : []).filter(item => item.id !== agentId)
}

export function restoreAgentAt(items, index, agent) {
  const remaining = removeAgentById(items, agent.id)
  const target = Number.isInteger(index) ? index : remaining.length
  const at = Math.max(0, Math.min(target, remaining.length))
  return [...remaining.slice(0, at), agent, ...remaining.slice(at)]
}

export function sessionsForTab(items, archived) {
  const rank = item => {
    if (item.status === 'waiting') return -1
    if (item.status !== 'done') return 0
    return item.requirement_status === 'ready' ? 1 : 2
  }
  return (Array.isArray(items) ? items : [])
    .filter(item => Boolean(item.archived) === Boolean(archived))
    .sort((a, b) => rank(a) - rank(b))
}

export function nextSelectionAfterListChange(before, after, selectedId, archived) {
  if (!selectedId) return ''
  const afterVisible = sessionsForTab(after, archived)
  if (afterVisible.some(item => item.id === selectedId)) return selectedId
  const beforeVisible = sessionsForTab(before, archived)
  const index = beforeVisible.findIndex(item => item.id === selectedId)
  if (index < 0) return selectedId
  if (!afterVisible.length) return ''
  return afterVisible[Math.min(index, afterVisible.length - 1)].id
}

export function mergeAgentList(current, incoming, preserveOrder = true) {
  const currentItems = Array.isArray(current) ? current : []
  const incomingItems = Array.isArray(incoming) ? incoming : []
  if (!preserveOrder) return incomingItems.slice()
  const freshById = new Map(incomingItems.map(item => [item.id, item]))
  const merged = []
  const knownIds = new Set()
  for (const item of currentItems) {
    knownIds.add(item.id)
    const fresh = freshById.get(item.id)
    if (fresh) merged.push({...item, ...fresh})
  }
  for (const item of incomingItems) {
    if (!knownIds.has(item.id)) merged.push(item)
  }
  return merged
}

export function beginAgentListRequest(gate) {
  gate.issued += 1
  return {revision: gate.revision, requestId: gate.issued}
}

export function invalidateAgentListRequests(gate) {
  gate.revision += 1
}

export function acceptAgentListResponse(gate, request) {
  if (!request || request.revision !== gate.revision || request.requestId <= gate.applied) {
    return false
  }
  gate.applied = request.requestId
  return true
}

export function canRestoreAgentSelection(current, expected) {
  return current.selectionRevision === expected.selectionRevision
    && current.tab === expected.tab
    && current.selectedId === expected.selectedId
}

export function clampListScroll(value, scrollHeight, clientHeight) {
  const target = Number.isFinite(Number(value)) ? Number(value) : 0
  const limit = Math.max(0, Number(scrollHeight || 0) - Number(clientHeight || 0))
  return Math.max(0, Math.min(target, limit))
}

export function orderMessagesChronologically(messages) {
  const items = (Array.isArray(messages) ? messages : []).map((message, index) => {
    const stamp = Date.parse(message?.created || '')
    return {message, index, stamp: Number.isFinite(stamp) ? stamp : null}
  })
  items.sort((left, right) => {
    if (left.stamp != null && right.stamp != null && left.stamp !== right.stamp) {
      return left.stamp - right.stamp
    }
    return left.index - right.index
  })
  return items.map(item => item.message)
}

function leafName(value) {
  return String(value || '').replace(/[\\/]+$/, '').split(/[\\/]/).filter(Boolean).at(-1) || '未命名'
}

function formatTime(value) {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleString('zh-CN', {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'})
}

const MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
const MAX_ATTACHMENTS_PER_MESSAGE = 10
const ATTACHMENT_ACCEPT = [
  '.png', '.jpg', '.jpeg', '.webp', '.gif',
  '.pdf', '.docx', '.pptx', '.xlsx',
  '.csv', '.tsv', '.txt', '.md', '.markdown',
  '.json', '.yaml', '.yml', '.xml', '.log',
  '.py', '.js', '.jsx', '.ts', '.tsx', '.mjs',
  '.css', '.html', '.sql', '.sh', '.bat', '.ps1',
  '.toml', '.ini', '.cfg', '.rst',
].join(',')

function formatFileSize(bytes) {
  const value = Number(bytes || 0)
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(value < 10 * 1024 ? 1 : 0)} KB`
  return `${(value / (1024 * 1024)).toFixed(1)} MB`
}

function attachmentBadge(att) {
  const ext = String(att?.ext || '').replace(/^\./, '').toUpperCase()
  if (ext) return ext.slice(0, 5)
  const kind = String(att?.kind || 'file').toUpperCase()
  return kind.slice(0, 5)
}

function attachmentSummaryText(att) {
  const parts = [formatFileSize(att?.size_bytes)]
  const summary = att?.summary || {}
  if (att?.kind === 'image' && summary.width && summary.height) {
    parts.push(`${summary.width}×${summary.height}`)
  } else if (att?.kind === 'pdf' && summary.page_count) {
    parts.push(`${summary.page_count} 页`)
    if (summary.is_scanned_likely) parts.push('可能为扫描件')
  } else if (att?.kind === 'pptx' && summary.slide_count) {
    parts.push(`${summary.slide_count} 页幻灯片`)
  } else if (att?.kind === 'xlsx' && Array.isArray(summary.sheet_names) && summary.sheet_names.length) {
    parts.push(`${summary.sheet_names.length} 个工作表`)
  } else if (att?.kind === 'docx' && summary.paragraph_count) {
    parts.push(`${summary.paragraph_count} 段`)
  }
  return parts.filter(Boolean).join(' · ')
}

function attachmentContentUrl(agentId, attId) {
  return `/api/workbench/main-agents/${encodeURIComponent(agentId)}/attachments/${encodeURIComponent(attId)}/content`
}

const attachmentBlobCache = new Map()
const attachmentBlobPending = new Map()

async function fetchAuthorizedBlob(url, retry = true) {
  const token = await ensureToken(false)
  const response = await fetch(url, {
    credentials: 'same-origin',
    headers: {'X-Workbench-Token': token},
  })
  if (response.status === 403 && retry) {
    sessionToken = ''
    await ensureToken(true)
    return fetchAuthorizedBlob(url, false)
  }
  if (!response.ok) throw new Error(`加载附件失败（${response.status}）`)
  return response.blob()
}

function loadAuthorizedBlobUrl(url) {
  if (!url) return Promise.resolve('')
  if (attachmentBlobCache.has(url)) return Promise.resolve(attachmentBlobCache.get(url))
  if (attachmentBlobPending.has(url)) return attachmentBlobPending.get(url)
  const task = fetchAuthorizedBlob(url)
    .then(blob => {
      const objectUrl = URL.createObjectURL(blob)
      attachmentBlobCache.set(url, objectUrl)
      return objectUrl
    })
    .finally(() => {
      attachmentBlobPending.delete(url)
    })
  attachmentBlobPending.set(url, task)
  return task
}

async function downloadAuthorizedAttachment(url, filename) {
  if (/^https?:\/\//i.test(String(url || ''))) {
    const link = document.createElement('a')
    link.href = url
    link.target = '_blank'
    link.rel = 'noreferrer'
    link.download = filename || ''
    document.body.appendChild(link)
    link.click()
    link.remove()
    return
  }
  const blob = await fetchAuthorizedBlob(url)
  const objectUrl = URL.createObjectURL(blob)
  try {
    const link = document.createElement('a')
    link.href = objectUrl
    link.download = filename || 'attachment'
    document.body.appendChild(link)
    link.click()
    link.remove()
  } finally {
    setTimeout(() => URL.revokeObjectURL(objectUrl), 1000)
  }
}

function executorSummary(agent) {
  if (!agent?.executor_kind) return '尚未选择'
  const model = agent.model || agent.effective_model
    || agent.context_packet?.main_executor?.effective_model
    || (agent.executor_kind === 'cli' ? '跟随 CLI 默认' : '')
  return [agent.executor_name || agent.executor_id, model, agent.reasoning_effort ? `思考 ${agent.reasoning_effort}` : ''].filter(Boolean).join(' · ')
}

function executorModel(item) {
  return item?.effective_model || item?.selected_model || '跟随 CLI 默认'
}

const RUN_STATUS = {
  idle: {label: '未运行', tone: 'idle'},
  queued: {label: '排队中', tone: 'busy'},
  starting: {label: '启动中', tone: 'busy'},
  dispatching: {label: '派发中', tone: 'busy'},
  waiting_tasks: {label: '等待子任务', tone: 'busy'},
  summarizing: {label: '汇总中', tone: 'busy'},
  running: {label: '运行中', tone: 'busy'},
  cancelling: {label: '取消中', tone: 'busy'},
  completed: {label: '已完成', tone: 'ready'},
  cancelled: {label: '已取消', tone: 'idle'},
  timeout: {label: '已超时', tone: 'error'},
  failed: {label: '失败', tone: 'error'},
  blocked: {label: '执行已中断', tone: 'busy'},
  uncertain: {label: '状态待确认', tone: 'busy'},
  cancel_uncertain: {label: '取消状态待确认', tone: 'busy'},
}

export function mergeSelectedAgent(list, detail) {
  if (!list || !detail) return detail || list
  if (list.id !== detail.id) return list
  const selected = {...list, ...detail}
  // The timeline and list poll independently. Queue metadata belongs to the list snapshot.
  if (list.state_revision > detail.state_revision) {
    for (const key of ['state_revision', 'status', 'run_status', 'queue_id', 'run_started', 'run_finished', 'last_error']) {
      selected[key] = list[key]
    }
  } else if (detail.state_revision > list.state_revision) {
    selected.queue_status = ''
  }
  return selected
}

const RUNNING_PHASES = new Set(['starting', 'dispatching', 'waiting_tasks', 'summarizing', 'running'])

export function runStatusOf(agent) {
  const queueStatus = agent?.queue_status || ''
  const runStatus = agent?.run_status || ''
  const status = agent?.status || ''
  if (queueStatus === 'cancelling') return RUN_STATUS.cancelling
  if (queueStatus && !QUEUE_BUSY_STATUSES.has(queueStatus) && ['queued', 'running'].includes(runStatus)) {
    if (queueStatus === 'completed') return RUN_STATUS.completed
    if (['cancelled', 'stopped_dispatch'].includes(queueStatus)) return RUN_STATUS.cancelled
    if (queueStatus === 'interrupted') return RUN_STATUS.blocked
    if (queueStatus === 'uncertain') return RUN_STATUS.uncertain
    if (queueStatus === 'cancel_uncertain') return RUN_STATUS.cancel_uncertain
    return RUN_STATUS.failed
  }
  if ((queueStatus === 'running' || status === 'running') && (!runStatus || ['idle', 'queued'].includes(runStatus))) return RUN_STATUS.running
  if (queueStatus === 'queued' && !RUNNING_PHASES.has(runStatus) && runStatus !== 'cancelling') return RUN_STATUS.queued
  if (!runStatus && status === 'queued') return RUN_STATUS.queued
  return RUN_STATUS[runStatus] || {label: runStatus || '未运行', tone: 'idle'}
}

const QUEUE_BUSY_STATUSES = new Set(['queued', 'running', 'cancelling'])
const QUEUE_TERMINAL_VIEW = {
  completed: {key: 'waiting', label: '等待发送', tone: 'ready', hint: ''},
  cancelled: {key: 'cancelled', label: '已取消', tone: 'idle', hint: ''},
  stopped_dispatch: {key: 'cancelled', label: '已取消', tone: 'idle', hint: ''},
  failed: {key: 'error', label: '执行失败', tone: 'error', hint: ''},
  interrupted: {
    key: 'blocked', label: '已中断 · 待处理', tone: 'busy', busy: false,
    hint: '执行已中断；子任务与工作区保留，可直接发送消息继续',
  },
  uncertain: {
    key: 'uncertain', label: '状态待确认', tone: 'busy', busy: true,
    hint: '原进程状态不确定；保留写锁与子任务',
  },
  cancel_uncertain: {
    key: 'cancel_uncertain', label: '取消状态待确认', tone: 'busy', busy: true,
    hint: '无法确认原进程已退出；保留写锁与子任务',
  },
}

export function activityOf(agent) {
  const status = agent?.status || ''
  const runStatus = agent?.run_status || ''
  const queueStatus = agent?.queue_status || ''
  if (runStatus === 'cancelling' || queueStatus === 'cancelling') {
    return {key: 'cancelling', busy: true, cancelling: true, label: '取消中', tone: 'busy', hint: '正在取消执行'}
  }
  if (queueStatus && QUEUE_TERMINAL_VIEW[queueStatus] && ['queued', 'running'].includes(status)) {
    const view = QUEUE_TERMINAL_VIEW[queueStatus]
    return {...view, busy: Boolean(view.busy), cancelling: false}
  }
  if (queueStatus === 'running' || status === 'running' || (status === 'queued' && RUNNING_PHASES.has(runStatus))) {
    return {key: 'running', busy: true, cancelling: false, label: '执行中', tone: 'busy', hint: '主 Agent 正在处理任务'}
  }
  if (queueStatus === 'queued' || status === 'queued') {
    return {key: 'queued', busy: true, cancelling: false, label: '排队中', tone: 'busy', hint: '已进入执行队列，等待空闲执行位'}
  }
  const badge = statusOf(agent)
  return {key: status || 'idle', busy: false, cancelling: false, label: badge.label, tone: badge.tone, hint: ''}
}

export function activityCountsOf(agents = []) {
  const counts = {running: 0, queued: 0, pending: 0}
  for (const agent of agents) {
    const activity = activityOf(agent)
    if (activity.key === 'running' || activity.key === 'cancelling') counts.running += 1
    else if (activity.key === 'queued') counts.queued += 1
    else if (['blocked', 'uncertain', 'cancel_uncertain'].includes(activity.key)) counts.pending += 1
  }
  return counts
}

export function activitySummaryLabel(counts) {
  return [
    counts?.running ? `${counts.running} 个执行中` : '',
    counts?.queued ? `${counts.queued} 个排队中` : '',
    counts?.pending ? `${counts.pending} 个待处理` : '',
  ].filter(Boolean).join(' · ')
}

function requirementStateOf(agent) {
  const status = agent?.requirement_status || ''
  if (status === 'done') return {label: '已完成', tone: 'ready'}
  if (status === 'ready') return {label: '待合并', tone: 'merge'}
  if (agent?.local_accepted_at) return {label: '已 Commit，待 PR', tone: 'ready'}
  if (status === 'doing') return {label: '开发中', tone: 'busy'}
  if (status === 'backlog') return {label: '待办', tone: 'idle'}
  return {label: status || '未知', tone: 'idle'}
}

function harnessLabel(agent) {
  if (agent?.harness_type === 'codex_app_server') return 'Codex App Server 结构化会话'
  if (agent?.harness_type === 'api_tools') return 'API 工具调用'
  if (agent?.harness_type === 'cli_oneshot') return 'CLI 一次性执行'
  return agent?.executor_kind ? '尚未启动' : '尚未选择'
}

function modeLabel(agent) {
  return {
    readonly: '只读',
    code: 'Worktree 读写',
    full: '完全访问',
  }[agent?.execution_mode] || '可在 Worktree 读写'
}

const EFFORT_NAMES = {minimal: '极低', low: '低', medium: '中', high: '高', xhigh: '极高', max: '最高'}
const effortName = value => EFFORT_NAMES[value] || value

// 同一次 run_command 先记录退出码，再记录工具结果。按轮次和子任务配对，保留两条原始日志。
export function failedEvents(events) {
  const failures = new Set()
  const previous = new Map()
  for (const event of events) {
    const {kind, data} = event
    const key = JSON.stringify([event.turn_message_id, event.task_id, event.actor])
    const prior = previous.get(key)
    previous.set(key, event)
    if (kind === 'tool_result' && data?.name === 'run_command' && prior?.kind === 'command' &&
        failures.has(prior) && prior.data?.exit_code === data.result?.exit_code) continue
    if (kind === 'error' || data?.ok === false || data?.result?.ok === false ||
        (data?.exit_code != null && data.exit_code !== 0)) failures.add(event)
  }
  return failures
}

export function previewPromptFor(agentId) {
  const states = [
    ['Commit', getPreview('commit', agentId)],
    ['PR', getPreview('accept', agentId)],
  ]
  const messages = []
  const tones = []
  for (const [label, state] of states) {
    if (state.submitting) {
      messages.push(`${label} 提交中`)
      tones.push('busy')
    } else if (state.generating) {
      messages.push(`${label} 文案生成中`)
      tones.push('busy')
    } else if (state.completed && state.attention) {
      messages.push(`${label} 已提交成功，点击查看`)
      tones.push('ready')
    } else if (state.attention && state.errorKind === 'submit') {
      messages.push(`${label} 提交失败，点击重试`)
      tones.push('error')
    } else if (state.attention && state.error) {
      messages.push(`${label} 文案生成失败，点击查看`)
      tones.push('error')
    } else if (state.ready && state.attention) {
      messages.push(`${label} 文案已生成，点击查看`)
      tones.push('ready')
    }
  }
  if (!messages.length) return null
  const tone = tones.includes('error') ? 'error' : tones.includes('ready') ? 'ready' : 'busy'
  return {
    tone,
    label: messages.join(' · '),
  }
}

export function activateReadyPreview(agentId) {
  const entries = ['commit', 'accept'].map(kind => ({kind, state: getPreview(kind, agentId)}))
  const candidates = entries
    .filter(entry => entry.state.ready && !entry.state.completed && !entry.state.submitting
      && (entry.state.open || entry.state.attention))
    .sort((left, right) => Number(right.state.open) - Number(left.state.open)
      || (right.state.completedAt || 0) - (left.state.completedAt || 0))
  const target = candidates[0]
  if (!target) return null
  for (const entry of entries) {
    if (entry.state.ready && !entry.state.completed && !entry.state.submitting
        && entry.state.open !== (entry.kind === target.kind)) {
      updatePreview(entry.kind, agentId, {open: entry.kind === target.kind})
    }
  }
  return target
}

export function outputReference(item) {
  const candidates = [item?.output, item?.metadata?.output, item?.data?.output]
  return candidates.find(reference =>
    reference && typeof reference === 'object' && reference.id && reference.has_raw !== false
  ) || null
}

export function outputOwnerId(reference, agentId = '') {
  return String(reference?.agent_id || agentId || '')
}

export function appendOutputText(current, page) {
  return String(current || '') + String(page?.text || '')
}

export function outputPageUrl(agentId, reference, offset = 0, limit = 20000) {
  return `/main-agents/${encodeURIComponent(agentId)}/outputs/${encodeURIComponent(reference?.id || '')}` +
    `?offset=${Math.max(0, Number(offset) || 0)}&limit=${Math.max(1, Number(limit) || 20000)}`
}

export function createMainAgents(React, glass, Choice) {
  const VirtualRow = createVirtualRow(React)
  const h = React.createElement
  const {useCallback, useEffect, useMemo, useRef, useState} = React
  const {Button, SegmentedControl, Modal, Input} = glass
  const AgentReply = createAgentReply(React)
  const SideChat = createMainAgentSideChat(React, glass, request, AgentReply)
  const ConfirmDialog = createConfirmDialog(React, glass)
  const useConfirmDialog = createConfirmController(React, ConfirmDialog)
  const JellyCollapse = createJellyCollapse(React)

  // Keep a details popup menu inside the viewport while keeping it anchored to
  // its trigger. The menu stays in the header stacking context (absolute), so
  // clamping is expressed as an offset from the trigger box.
  function useClampedMenu() {
    const ref = useRef(null)
    useEffect(() => {
      const details = ref.current
      if (!details) return
      const place = () => {
        if (!details.open) return
        const popup = details.querySelector(':scope > .ma-head-more-menu')
        const summary = details.querySelector(':scope > summary')
        if (!popup || !summary) return
        const trigger = summary.getBoundingClientRect()
        const margin = 12
        const width = popup.offsetWidth
        const maxLeft = Math.max(margin, window.innerWidth - width - margin)
        const leftInViewport = Math.min(Math.max(trigger.right - width, margin), maxLeft)
        popup.style.right = 'auto'
        popup.style.left = Math.round(leftInViewport - trigger.left) + 'px'
        animateClothOpen(popup, {mode: 'popover', originRect: getElementOriginRect(summary)})
      }
      const onResize = () => { if (details.open) place() }
      details.addEventListener('toggle', place)
      window.addEventListener('resize', onResize)
      return () => {
        details.removeEventListener('toggle', place)
        window.removeEventListener('resize', onResize)
      }
    }, [])
    return ref
  }

  function MainReply({message, messages}) {
    const [open, setOpen] = useState(false)
    const collapse = useJellyCollapse(React, open)
    const original = message.metadata?.full_reply || message.content
    const request = messages.slice(0, messages.indexOf(message)).findLast(m => m.role === 'user')
    const match = request?.content.match(/(?:最多|不超过|限)\s*(\d{1,5})\s*字|(\d{1,5})\s*字(?:以内|之内|以下)/)
    const limit = Number(match?.[1] || match?.[2]) || 800
    if (original.length <= limit && !message.metadata?.full_reply) return h(AgentReply, {text: original})
    const brief = message.metadata?.full_reply ? message.content : original.slice(0, limit - 1).trimEnd() + '…'
    return h('div', null,
      collapse.present
        ? h('div', {
            ref: collapse.ref,
            className: 'fp-jelly-collapse',
            style: collapse.exiting ? {pointerEvents: 'none'} : undefined,
          }, h(AgentReply, {text: original}))
        : h(AgentReply, {text: brief}),
      h('button', {type:'button', className:'ma-task-head', 'aria-expanded':open, onClick:()=>setOpen(!open)},
        open ? '⌄ 收起完整报告' : '› 查看完整报告与证据 · ' + original.length + ' 字'))
  }

  function UserInputRequestCard({request, disabled, onAnswer}) {
    const questions = (Array.isArray(request?.questions) ? request.questions : [])
      .filter(question => question && question.id && question.question)
    const [selected, setSelected] = useState({})
    const [draftValues, setDraftValues] = useState({})
    const [submitting, setSubmitting] = useState(false)
    const [submitted, setSubmitted] = useState(false)
    const answered = submitted || (request?.status && request.status !== 'pending')
    const ready = questions.every(question =>
      String(selected[question.id] ?? draftValues[question.id] ?? '').trim()
    )
    if (!questions.length) return null

    async function submitAnswers(override = {}) {
      if (disabled || submitting || submitted || !ready) return
      const answers = {}
      for (const question of questions) {
        const value = String(
          override[question.id] ?? selected[question.id] ?? draftValues[question.id] ?? ''
        ).trim()
        if (value) answers[question.id] = [value]
      }
      if (!Object.keys(answers).length) return
      setSubmitting(true)
      try {
        const sent = await onAnswer(request.id || request.prompt_id, answers)
        if (sent) setSubmitted(true)
      } finally {
        setSubmitting(false)
      }
    }

    function chooseOption(question, option) {
      if (disabled || submitting) return
      const value = typeof option === 'string' ? option : String(option?.label || '')
      if (!value) return
      setSelected(current => ({...current, [question.id]: value}))
      setDraftValues(current => ({...current, [question.id]: ''}))
      if (questions.length === 1) submitAnswers({[question.id]: value})
    }

    function setFreeValue(question, value) {
      setDraftValues(current => ({...current, [question.id]: value}))
      setSelected(current => ({...current, [question.id]: ''}))
    }

    return h('article', {
      className: `ma-question-card${answered ? ' ma-question-card-answered' : ''}`,
      'aria-label': '主 Agent 请求选择',
    },
      h('div', {className: 'ma-question-card-head'},
        h('strong', null, answered ? '已提交选择' : '主 Agent 需要你选择'),
        answered && h('span', null, '主 Agent 将继续执行')),
      questions.map(question => {
        const options = Array.isArray(question.options) ? question.options : []
        const current = selected[question.id] || draftValues[question.id] || ''
        return h('section', {className: 'ma-question-item', key: question.id},
          question.header && h('small', {className: 'ma-question-header'}, question.header),
          h('div', {className: 'ma-question-title'}, question.question),
          options.length > 0 && h('div', {className: 'ma-question-options'}, options.map(option => {
            const label = typeof option === 'string' ? option : String(option?.label || '')
            const description = typeof option === 'string' ? '' : String(option?.description || '')
            if (!label) return null
            return h('button', {
              key: label,
              type: 'button',
              className: `ma-question-option${current === label ? ' selected' : ''}`,
              disabled: disabled || submitting || submitted,
              onClick: () => chooseOption(question, option),
            },
              h('strong', null, label),
              description && h('span', null, description))
          })),
          (!options.length || question.is_other) && h('div', {className: 'ma-question-free'},
            h('input', {
              type: question.is_secret ? 'password' : 'text',
              value: draftValues[question.id] || '',
              disabled: disabled || submitting || submitted,
              maxLength: 4000,
              placeholder: options.length ? '其他（请输入）' : '输入你的回答',
              'aria-label': question.question,
              onChange: event => setFreeValue(question, event.target.value),
              onKeyDown: event => {
                if (event.key === 'Enter' && !event.shiftKey) {
                  event.preventDefault()
                  submitAnswers({[question.id]: event.currentTarget.value})
                }
              },
            }),
            questions.length === 1 && h(Button, {
              type: 'button',
              size: 'sm',
              variant: 'outline',
              disabled: disabled || submitting || submitted || !String(current).trim(),
              onClick: () => submitAnswers(),
            }, submitting ? '提交中…' : '提交')))
      }),
      questions.length > 1 && h('div', {className: 'ma-question-submit'},
        h(Button, {
          type: 'button',
          size: 'sm',
          variant: 'filled',
          className: 'ma-send-cobalt',
          disabled: disabled || submitting || submitted || !ready,
          onClick: () => submitAnswers(),
        }, submitting ? '提交中…' : '提交选择')))
  }

  function AsyncQuestionChoices({questions, disabled, busy, interactive, onChoose}) {
    const items = (Array.isArray(questions) ? questions : []).map(question => ({
      title: String(question?.title || question?.question || '').trim(),
      options: (Array.isArray(question?.options) ? question.options : [])
        .map(option => typeof option === 'string' ? option : String(option?.label || ''))
        .filter(Boolean),
    })).filter(question => question.title && question.options.length)
    const [selected, setSelected] = useState({})
    const [submitted, setSubmitted] = useState(false)
    if (!items.length) return null
    const ready = items.every((_, index) => Boolean(selected[index]))
    const locked = disabled || busy || submitted || !interactive

    async function submitChoices(choices = selected) {
      if (locked || !items.every((_, index) => Boolean(choices[index]))) return
      const content = items.length === 1
        ? choices[0]
        : items.map((question, index) => `${question.title}：${choices[index]}`).join('\n')
      const sent = await onChoose(content)
      if (sent) setSubmitted(true)
    }

    function choose(index, value) {
      if (locked) return
      const next = {...selected, [index]: value}
      setSelected(next)
      if (items.length === 1) submitChoices(next)
    }

    return h('section', {className: 'ma-async-questions', 'aria-label': '主 Agent 提供的选项'},
      items.map((question, index) => h('div', {className: 'ma-question-item', key: index},
        h('div', {className: 'ma-question-title'}, question.title),
        h('div', {className: 'ma-question-options'}, question.options.map(option =>
          h('button', {
            key: option,
            type: 'button',
            className: `ma-question-option${selected[index] === option ? ' selected' : ''}`,
            disabled: locked,
            onClick: () => choose(index, option),
          }, h('strong', null, option)))))),
      items.length > 1 && h('div', {className: 'ma-question-submit'},
        h(Button, {
          type: 'button',
          size: 'sm',
          variant: 'filled',
          className: 'ma-send-cobalt',
          disabled: locked || !ready,
          onClick: () => submitChoices(),
        }, busy ? '发送中…' : submitted ? '已发送' : '发送选择')))
  }

  function StatusBadge({agent, archived = false}) {
    const state = archived ? {label: '已归档', tone: 'idle'} : activityOf(agent)
    return h('span', {className: `ma-status ma-status-${state.tone}`},
      h('i', null), state.label)
  }

  const Icon = (paths, size = 16, strokeWidth = 1.7) => h('svg', {
    width: size, height: size, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor',
    strokeWidth, strokeLinecap: 'round', strokeLinejoin: 'round', 'aria-hidden': true,
  }, paths.map(path => h('path', {key: path, d: path})))

  const CHAT_ICON = ['M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z']
  const MORE_ICON = ['M5 12h.01', 'M12 12h.01', 'M19 12h.01']
  const TRASH_ICON = ['M4 7h16', 'M9 7V4h6v3', 'M6 7l1 13h10l1-13', 'M10 11v5', 'M14 11v5']
  const FOLDER_ICON = ['M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z']
  const DOC_ICON = ['M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z', 'M14 3v5h5', 'M9 13h6', 'M9 17h4']
  const CLIP_ICON = ['M21.4 11.05l-9.19 9.19a5 5 0 0 1-7.07-7.07l9.19-9.19a3.5 3.5 0 0 1 4.95 4.95l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48']
  const IMAGE_ICON = ['M4 5h16v14H4z', 'M8.5 10a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3z', 'M21 15l-5-5L6 19']

  function AgentListItem({
    agent,
    statusAgent = agent,
    active,
    archived,
    actionBusy,
    clearing,
    preview,
    onSelect,
    onArchive,
    onRestore,
    onDelete,
    onClearWorkspace,
    onClearConversation,
  }) {
    const executing = activityOf(statusAgent).busy
    const disabled = executing || Boolean(actionBusy) || Boolean(clearing)
    const previewText = agent.last_message?.content
      ? (agent.last_message.role === 'tool' ? '工具执行记录' :
          agent.last_message.content.replace(/[#*`|]/g, '').replace(/\s+/g, ' ').trim().slice(0, 76))
      : ''
    const updated = formatTime(agent.updated || agent.created)
    return h('article', {
      className: `ma-agent-item${active ? ' active' : ''}${archived ? ' archived' : ''}`,
      role: 'listitem',
    },
      h('button', {
        type: 'button',
        className: 'ma-agent-open',
        onClick: () => onSelect(agent.id),
        'aria-current': active ? 'true' : undefined,
      },
        h('span', {className: 'ma-agent-item-top'},
          h('strong', {className: 'ma-agent-item-title', title:agent.requirement_title}, agent.requirement_title),
          h(StatusBadge, {agent: statusAgent, archived})),
        h('span', {className: 'ma-agent-item-meta'},
          agent.branch && h('span', {className: 'ma-agent-branch', title:agent.worktree_path}, agent.branch),
          agent.executor_kind && h('span', {className: 'ma-agent-executor', title:executorSummary(agent)}, executorSummary(agent)),
          updated && h('span', {className: 'ma-agent-time'}, updated)),
        previewText && h('span', {className: 'ma-agent-preview'}, previewText),
        preview && h('span', {className: `ma-agent-preview-prompt ${preview.tone}`, role: 'status'},
          h('i', null), h('span', null, preview.label))),
      h('div', {className: 'ma-agent-actions', role: 'group', 'aria-label': '会话操作'},
        archived
          ? h('button', {
              type: 'button',
              className: 'ma-agent-action',
              disabled,
              title: executing ? '主 Agent 正在执行，暂不能恢复。' : '恢复到会话列表',
              onClick: () => onRestore(agent),
            }, actionBusy === 'restore' ? '恢复中…' : '恢复')
          : h('button', {
              type: 'button',
              className: 'ma-agent-action',
              disabled,
              title: executing ? '主 Agent 正在执行，暂不能归档。' : '移出会话列表，可随时恢复',
              onClick: () => onArchive(agent),
            }, actionBusy === 'archive' ? '归档中…' : '归档'),
        agent.can_cleanup && isCompletedWorkspace(agent) && h('button', {
          type: 'button',
          className: 'ma-agent-action',
          disabled,
          title: '移除工作树目录及 Git 登记，删除全部本地内容，保留分支',
          onClick: () => onClearWorkspace(agent),
        }, '清除工作树'),
        agent.can_clear_conversation && isCompletedConversation(agent) && h('button', {
          type: 'button',
          className: 'ma-agent-action danger',
          disabled,
          title: '对话记录不可恢复',
          onClick: () => onClearConversation(agent),
        }, actionBusy === 'clear' ? '清除中…' : '清除对话'),
        !isCompletedConversation(agent) && h('button', {
          type: 'button',
          className: 'ma-agent-action danger',
          disabled,
          title: executing ? '主 Agent 正在执行，暂不能删除。' : '永久删除这条会话记录',
          onClick: () => onDelete(agent),
        }, actionBusy === 'delete' ? '删除中…' : '删除')))
  }

  const CliModelField = createCliModelField(React)

  function SessionSetup({agent, executors, disabled, saving, onChoose, onRules, onBack, onRefreshModels, refreshingCliId = ''}) {
    const options = [...executors.api, ...executors.cli]
    const current = options.find(item => item.kind === agent.executor_kind && item.id === agent.executor_id)
    const [picked, setPicked] = useState(null)
    const selected = picked
      ? options.find(item => item.kind === picked.kind && item.id === picked.id)
      : current || options.find(item => item.available)
    const [draft, setDraft] = useState(null)
    const isCli = selected?.kind === 'cli'
    const selectedBaseId = selected ? (selected.base_executor_id || selected.id) : ''
    const isRefreshingModels = Boolean(isCli && selectedBaseId && refreshingCliId === selectedBaseId)
    useEffect(() => {
      if (isCli && selected?.available && onRefreshModels) {
        onRefreshModels(selected, false)
      }
    }, [isCli, selected?.id, selected?.available, onRefreshModels])
    const isCurrent = current && selected === current
    const model = draft?.model ?? (isCurrent ? agent.model : selected?.selected_model) ?? ''
    const effort = draft?.effort ?? (isCurrent ? agent.reasoning_effort : selected?.reasoning_effort) ?? ''
    const apiModel = model || selected?.models?.[0] || ''
    const unchanged = isCurrent && model === (agent.model || '') && effort === (agent.reasoning_effort || '')
    const pick = item => {
      if (selected === item) return
      setPicked({id:item.id, kind:item.kind})
      setDraft(null)
    }
    const confirm = () => {
      if (unchanged) return onBack()
      onChoose(selected, isCli ? model.trim() : apiModel, isCli ? effort : '', isCli && !!draft)
    }
    return h('section', {className:'ma-setup'},
      h('div', {className:'ma-setup-head'},
        h('h3', null, agent.executor_kind ? '更换执行器' : '选择主执行器'),
        onRules && h(Button, {type:'button', size:'sm', onClick:onRules}, '管理执行器规则')),
      !options.length
        ? h('div', {className:'ma-setup-none'}, '还没有执行器。请先在规则页添加本机 CLI。')
        : h(React.Fragment, null,
            h('div', {className:'ma-setup-grid'},
            h('div', {className:'ma-pick-list', role:'group', 'aria-label':'选择主执行器'},
              ...options.map(item => h('button', {
                key:`${item.kind}:${item.id}`, type:'button', className:'ma-pick', disabled:!!saving || !item.available,
                'aria-pressed':item === selected, onClick:()=>pick(item),
              },
                h('i', {className:'ma-pick-radio', 'aria-hidden':true}),
                h('span', {className:'ma-pick-body'},
                  h('span', {className:'ma-pick-name'},
                    h('strong', null, item.name),
                    h('span', {className:`ma-pick-kind ma-pick-kind-${item.kind}`}, item.kind.toUpperCase()),
                    item === current && h('span', {className:'ma-pick-current'}, '当前使用')),
                  h('small', null, !item.available ? item.reason || '暂不可用' :
                    [executorModel(item), item.main_mode === 'readonly' ? '只读' : '可读写'].filter(Boolean).join(' · ')))))),
            selected ? h('div', {className:'ma-setup-fields'},
              h('h4', null, selected.name),
              isCli
                ? h('div', {className:'ma-field'}, h(CliModelField, {
                    models:selected.models, value:model,
                    onChange:value=>{setPicked(selected);setDraft({model:value,effort})},
                    onOpen:()=>onRefreshModels?.(selected, false),
                    onRefresh:()=>onRefreshModels?.(selected, true),
                    refreshing:isRefreshingModels,
                    placeholder:`留空跟随 CLI 当前模型（${selected.effective_model || '读取 CLI 配置'}）`,
                  }))
                : h('label', {className:'ma-field'}, h('span', {className:'ma-field-label'}, '模型'), h(Choice, {
                    'aria-label':'选择 API 模型', items:(selected.models || []).map(value=>({value,label:value})),
                    value:apiModel, onValueChange:value=>{setPicked(selected);setDraft({model:value,effort:''})}})),
              isCli && selected.supports_reasoning_effort && h('label', {className:'ma-field'}, h('span', {className:'ma-field-label'}, '思考强度'),
                h(Choice, {items:[{value:'',label:'跟随 CLI 默认'}, ...(selected.reasoning_efforts || []).map(value=>({value,label:value}))],
                  'aria-label':'选择思考强度',value:effort,onValueChange:value=>{setPicked(selected);setDraft({model,effort:value})}})))
            : h('div',{className:'ma-setup-none'},'暂无可用执行器，请在规则页检查启用状态和认证配置。')),
            selected && h('div', {className:'ma-setup-confirm'},
              h('p', null, '只对本会话生效，发送消息后才开始执行。'),
              h(Button, {type:'button',variant:'filled',onClick:confirm,
                disabled: !!saving || (!unchanged && (disabled || !selected.available || (!isCli && !apiModel)))},
                saving ? '保存中…' : unchanged ? '返回对话' : '确认并进入对话'))))
  }

  function TaskTrace({agentId, task, messages, close, onPreview}) {
    const [events, setEvents] = useState([])
    const [snapshot, setSnapshot] = useState(task)
    const [problem, setProblem] = useState('')
    const [attempt, retry] = useState(0)
    const [visible, setVisible] = useState(20)
    const [loading, setLoading] = useState(true)
    const activitySummary = useMemo(
      () => summarizeActivities({events, agentId}),
      [events, agentId],
    )
    useEffect(() => {
      let active = true, cursor = 0, timer
      setEvents([])
      setProblem('')
      setLoading(true)
      async function sync() {
        try {
          const data = await request(
            '/main-agents/' + encodeURIComponent(agentId) + '/tasks/' + encodeURIComponent(task.id) + '?after_rowid=' + cursor,
            {cache: 'no-store'},
          )
          if (!active) return
          setLoading(false)
          setSnapshot(data.task)
          const incoming = Array.isArray(data.events) ? data.events : []
          if (incoming.length) {
            const lastRowid = Number(incoming.at(-1)?.rowid)
            if (Number.isFinite(lastRowid) && lastRowid > cursor) cursor = lastRowid
            setEvents(old => appendTraceEvents(old, incoming))
          }
          const hasMore = Boolean(data.more && incoming.length)
          if (hasMore || ['queued', 'running'].includes(data.task?.status)) {
            timer = setTimeout(sync, hasMore ? 0 : 1200)
          }
        } catch (error) {
          if (active) {
            setLoading(false)
            setProblem(error?.message || String(error))
          }
        }
      }
      sync()
      return () => { active = false; clearTimeout(timer) }
    }, [agentId, task.id, attempt])
    const source = messages.find(m => m.id === snapshot.turn_message_id)
    const reply = messages.find(m => m.role === 'assistant' && m.metadata?.delegated_task_ids?.includes(task.id))
    const time = value => value && new Date(value).toLocaleTimeString('zh-CN', {hour12: false})
    const stream = useRef(null)
    const follow = useRef(!task.finished)
    useEffect(() => {
      const el = stream.current
      if (follow.current) el.scrollTop = el.scrollHeight
    }, [events.length, snapshot.status, reply?.id])
    const running = ['running', 'queued'].includes(snapshot.status)
    const last = events.at(-1)
    function progressText(event) {
      if (!event) return snapshot.status === 'queued' ? '已接收任务，等待执行' : '已开始处理，等待第一条操作记录'
      const label = traceEventLabel(event)
      const text = traceEventText(event).replace(/\s+/g, ' ').trim()
      return text ? `${label} · ${text.slice(0, 120)}${text.length > 120 ? '…' : ''}` : label
    }
    const message = (role, title, at, ...content) => h('article', {className: 'ma-message ma-message-' + role},
      h('div', {className: 'ma-message-head'}, h('strong', null, title), h('span', null, formatTime(at))),
      ...content)
    const resultText = String(snapshot.result || '').trim()
    let duplicateResultIndex = -1
    if (resultText) {
      for (let index = events.length - 1; index >= 0; index -= 1) {
        const event = events[index]
        const narrative = traceNarrativeText(event)
        if (event?.kind === 'text' && narrative && (
          narrative === resultText ||
          resultText.startsWith(narrative) ||
          narrative.startsWith(resultText)
        )) {
          duplicateResultIndex = index
          break
        }
      }
    }
    const timelineEvents = duplicateResultIndex >= 0
      ? events.filter((_, index) => index !== duplicateResultIndex)
      : events
    const displayed = timelineEvents.slice(-visible)
    const timelineRows = groupActivityTimeline(displayed)
    const failures = failedEvents(events).size
    const typeLabel = subtaskTypeLabel(snapshot)
    const activityDigest = [
      activitySummary.commands.length > 0 && `${activitySummary.commands.length} 条命令`,
      activitySummary.images.length > 0 && `${activitySummary.images.length} 张图像`,
      failures > 0 && `${failures} 条异常`,
    ].filter(Boolean).join(' · ')
    return h('main', {className: 'ma-workspace ma-child-thread', 'aria-label': '子 Agent 会话'},
      h('header', {className: 'ma-child-header'},
        h(Button, {type: 'button', size: 'sm', onClick: close}, '← 返回主会话'),
        h('div', {className: 'ma-child-heading'},
          h('h2', null, snapshot.title),
          h('span', {className: 'ma-subtask-type', title: typeLabel}, typeLabel)),
        h(StatusBadge, {agent: snapshot})),
      h('section', {className: 'ma-panel ma-chat-panel'},
        h('div', {className: 'ma-child-meta'},
          h('strong', null, '子 Agent'),
          [snapshot.executor_name || snapshot.executor_id, snapshot.model,
            snapshot.permission === 'readonly' ? '只读' : '可修改'].filter(Boolean).join(' · ')),
        h('div', {className: 'ma-messages', ref: stream, onScroll: e => {
          const el = e.currentTarget
          follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40
        }},
          message('user', '主 Agent · 派发任务', snapshot.created,
            h('div', {className: 'ma-message-body'}, snapshot.instruction),
            snapshot.scope && h('details', null, h('summary', null, '查看任务范围'), h('p', null, snapshot.scope)),
            source && h('details', null, h('summary', null, '查看原始请求'), h('p', null, source.content))),
          message('assistant', '子 Agent · 执行过程', snapshot.started || snapshot.created,
            h('div', {role: 'status', 'aria-live': 'polite'}, problem ? '同步已暂停' :
              loading && events.length === 0 ? '正在同步执行过程…' :
                running ? progressText(last) : statusOf(snapshot).label,
              activityDigest && ' · ' + activityDigest,
              !problem && running && ' · 自动更新'),
            problem && h('div', {role: 'alert'}, problem, h(Button, {onClick: () => retry(x => x + 1)}, '重试')),
            timelineEvents.length > visible && h(Button, {
              size: 'sm',
              onClick: () => setVisible(n => n + 40),
            }, `加载更早记录（已显示最近 ${displayed.length} / ${timelineEvents.length} 条）`),
            !loading && timelineEvents.length === 0 && h('div', {className: 'ma-trace-empty'},
              snapshot.status === 'queued' ? '已接收任务，等待执行。' : '执行开始后，工具调用、命令和输出会同步显示在这里。'),
            displayed.length > 0 && h('div', {className: 'ma-child-timeline'},
              timelineRows.map((row, index) => {
                if (row.type === 'activity') {
                  return h(ActivityGroup, {
                    key: `trace-activity-${row.items[0]?.id || index}`,
                    events: row.items,
                    agentId,
                    onPreview,
                    className: 'ma-trace-activity',
                  })
                }
                const narrative = traceNarrativeText(row.item)
                if (!narrative) return null
                return h(React.Fragment, {key: row.item.id || `trace-narrative-${index}`},
                  message('assistant', `子 Agent · ${traceEventLabel(row.item)}`, row.item.created,
                    h('div', {className: 'ma-message-body'}, h(AgentReply, {text: narrative}))))
              }))),
          snapshot.finished && (snapshot.result || snapshot.error) && message('assistant',
            snapshot.error ? '子 Agent · 执行失败' : '子 Agent · 返回结果', snapshot.finished,
            h(AgentReply, {text: snapshot.error || snapshot.result})),
          reply && message('assistant', '主 Agent · 关联回复', reply.created,
            h('details', null, h('summary', null, '查看主 Agent 回复'), h(AgentReply, {text: reply.content}))))))
  }

  function RouteMessage({message}) {
    const route = message.metadata?.route || {}
    const selected = route.selected || null
    const fallbacks = route.fallbacks || []
    return h('article', {className: `ma-route-event${selected ? '' : ' empty'}`},
      h('div', {className: 'ma-route-event-head'},
        h('div', null,
          h('span', null, '子任务分派'),
          h('strong', null, '本次路由')),
        h('span', {className: 'ma-route-source'},
          route.selection_source === 'explicit' ? '用户指定'
            : route.selection_source === 'preferred' ? '路由首选'
              : route.selection_source === 'fallback' ? '路由备选'
                : route.selection_source === 'score' ? '评分兜底' : '无匹配')),
      h('div', {className: 'ma-route-grid'},
        h('div', null, h('span', null, '任务类型'), h('strong', null, route.task_title || route.task_type || '未指定')),
        h('div', null, h('span', null, '工作方式'), h('strong', null, route.work_method || '—')),
        h('div', null, h('span', null, '选用执行器'), h('strong', null, selected ? `${selected.name} · ${executorModel(selected)}` : '没有符合规则的执行器')),
        h('div', null, h('span', null, '来源'), h('strong', null, selected?.source || '—')),
        h('div', {className: 'wide'}, h('span', null, '选择原因'), h('p', null, route.reason || '—')),
        h('div', {className: 'wide'}, h('span', null, '备用执行器'),
          fallbacks.length
            ? h('div', {className: 'ma-route-fallbacks'},
                ...fallbacks.map(item => h('span', {key: `${item.kind}:${item.id}`}, `${item.name} · ${executorModel(item)}`)))
            : h('p', null, '无')),
        (route.skipped || []).length > 0 && h('div', {className: 'wide ma-route-skipped'},
          h('span', null, '未采用'),
          h('p', null, route.skipped.map(item => `${item.name}：${item.reason}`).join('；'))),
        h('div', {className: 'wide'}, h('span', null, '允许范围'), h('p', null, route.allowed_scope || '—')),
        h('div', {className: 'wide'}, h('span', null, '预期产物'), h('p', null, route.expected_output || '—'))),
      h('div', {className: 'ma-route-delegate-warning'},
        h('strong', null, '尚未自动派发'),
        h('span', null, route.delegate_status || '当前会话仍由页面选中的主 Agent 执行器处理。')))
  }

  function DeliverablesCard({items, onOpen, onContextMenu}) {
    if (!Array.isArray(items) || !items.length) return null
    return h('div', {className: 'ma-deliverables'},
      h('div', {className: 'ma-deliverables-head'},
        h('strong', null, `交付产物（${items.length}）`),
        h('span', null, '点击直接打开 · 右键在文件资源管理器中打开')),
      h('div', {className: 'ma-deliverables-list'},
        ...items.map((item, idx) => {
          const statusKind = item.status === 'created' ? '新增' : item.status === 'modified' ? '修改' : '产物'
          const isDir = item.kind === 'dir' || item.kind === 'directory' || item.is_directory
          return h('div', {key: item.path || idx, className: 'ma-deliverable-row'},
            h('button', {
              type: 'button',
              className: 'ma-deliverable-item',
              title: item.path,
              onClick: () => onOpen(item),
              onContextMenu: e => onContextMenu(e, item),
            },
              h('span', {className: 'ma-deliverable-icon', 'aria-hidden': true}, Icon(isDir ? FOLDER_ICON : DOC_ICON, 16)),
              h('div', {className: 'ma-deliverable-info'},
                h('strong', null, item.name || leafName(item.path)),
                h('code', null, item.display_path || item.path)),
              h('div', {className: 'ma-deliverable-tags'},
                item.is_executable && h('span', {className: 'ma-deliverable-exec-tag'}, '可执行'),
                h('span', {className: 'ma-deliverable-tag'}, statusKind))))
        })))
  }

  function formatOutputValue(value) {
    if (typeof value === 'string') return value
    try { return JSON.stringify(value ?? {}, null, 2) } catch { return String(value ?? '') }
  }

  function logEventText(event) {
    return [
      event.title,
      event.data?.command,
      event.detail,
      event.data?.result == null ? '' : formatOutputValue(event.data.result),
    ].filter(Boolean).join('\n')
  }

  function OutputText({item, text, agentId, title = '查看原文'}) {
    const reference = outputReference(item)
    const ownerId = outputOwnerId(reference, agentId)
    const [open, setOpen] = useState(false)
    const [content, setContent] = useState('')
    const [nextOffset, setNextOffset] = useState(0)
    const [totalChars, setTotalChars] = useState(Number(reference?.chars) || 0)
    const [hasMore, setHasMore] = useState(false)
    const [loaded, setLoaded] = useState(false)
    const [busy, setBusy] = useState(false)
    const [problem, setProblem] = useState('')
    const [copyState, setCopyState] = useState('')
    const revision = useRef(0)

    useEffect(() => {
      revision.current += 1
      setOpen(false)
      setContent('')
      setNextOffset(0)
      setTotalChars(Number(reference?.chars) || 0)
      setHasMore(false)
      setLoaded(false)
      setBusy(false)
      setProblem('')
      setCopyState('')
    }, [reference?.id])

    useEffect(() => () => { revision.current += 1 }, [])

    async function load(append = false) {
      if (!reference?.id) {
        setProblem('无法定位原文内容。')
        return
      }
      if (!ownerId) {
        setProblem('缺少主 Agent 会话标识，无法读取原文。')
        return
      }
      const currentRevision = revision.current
      const offset = append ? nextOffset : 0
      setCopyState('')
      setBusy(true)
      setProblem('')
      try {
        const page = await request(outputPageUrl(ownerId, reference, offset, 20000))
        if (revision.current !== currentRevision) return
        setContent(current => append ? appendOutputText(current, page) : String(page?.text || ''))
        setNextOffset(Number(page?.next_offset) || 0)
        setTotalChars(Number(page?.total_chars) || 0)
        setHasMore(Boolean(page?.has_more))
        setLoaded(true)
      } catch (error) {
        if (revision.current === currentRevision) {
          setProblem(error?.message || String(error))
        }
      } finally {
        if (revision.current === currentRevision) setBusy(false)
      }
    }

    function toggle() {
      const next = !open
      setOpen(next)
      if (next && !loaded && !busy) load(false)
    }

    async function copyLoaded() {
      try {
        if (!navigator.clipboard?.writeText) throw new Error('clipboard unavailable')
        await navigator.clipboard.writeText(content)
        setCopyState('copied')
      } catch {
        setCopyState('failed')
      }
    }

    const status = copyState === 'copied' ? '已复制已载入内容'
      : copyState === 'failed' ? '复制失败，请手动选择文本复制'
        : problem ? '读取失败'
          : busy ? (content ? '正在继续读取…' : '正在读取原文…')
            : nextOffset > 0 ? `已载入 ${nextOffset} / ${totalChars} 字`
              : totalChars ? `共 ${totalChars} 字` : '原文'

    return h('div', {className: 'ma-output-view'},
      h('pre', null, text || '（无内容）'),
      reference && h('div', {className: 'ma-output-actions'},
        h('button', {
          type: 'button',
          className: 'ma-output-toggle',
          'aria-expanded': open,
          onClick: toggle,
        }, open ? '收起原文' : busy ? '正在读取原文…' : `查看原文${totalChars ? ` · ${totalChars} 字` : ''}`)),
      reference && open && h(Modal, {
        className: 'fp-dialog ma-output-dialog',
        open: true,
        title: title || '查看原文',
        closeButton: true,
        dismissible: true,
        onOpenChange: next => { if (!next) setOpen(false) },
        footer: h('div', {className: 'ma-output-dialog-footer'},
          h('span', {className: 'ma-output-dialog-status'}, status),
          h('div', {className: 'ma-output-dialog-actions'},
            hasMore && h(Button, {
              type: 'button',
              size: 'sm',
              disabled: busy,
              onClick: () => load(true),
            }, busy ? '正在加载…' : '加载更多'),
            h(Button, {
              type: 'button',
              size: 'sm',
              disabled: !content || busy,
              onClick: copyLoaded,
            }, hasMore ? '复制已载入' : '复制原文'),
            h(Button, {
              type: 'button',
              size: 'sm',
              variant: 'filled',
              onClick: () => setOpen(false),
            }, '关闭'))),
      },
        h('div', {className: 'ma-output-dialog-body'},
          busy && !content && h('div', {className: 'ma-output-loading'}, '正在读取原文…'),
          content && h('pre', {className: 'ma-output-dialog-pre', tabIndex: 0}, content),
          !busy && loaded && !content && !problem && h('div', {className: 'ma-output-empty'}, '（原文为空）'),
          problem && h('div', {className: 'ma-output-error', role: 'alert'},
            problem,
            h('button', {type: 'button', onClick: () => load(Boolean(content))}, '重试')))))
  }

  function TimelineEventLog({events = [], messages = [], agentId, onPreview}) {
    return h(ActivityGroup, {events, messages, agentId, onPreview})
  }

  function groupLogMessages(messages, events = []) {
    const logEvents = new Set([
      'command_call', 'command_result', 'tool_call', 'tool_result', 'file_change',
      'image_view', 'image',
    ])
    const subtaskByMessage = new Map()
    for (const subtask of groupSubtaskStatusMessages(messages)) {
      for (const message of subtask.messages) subtaskByMessage.set(message, subtask)
    }
    const eventsByTurn = new Map()
    for (const event of events) {
      if (event.actor !== 'main_agent' || !event.turn_message_id) continue
      const items = eventsByTurn.get(event.turn_message_id) || []
      items.push(event)
      eventsByTurn.set(event.turn_message_id, items)
    }
    const subtaskEvents = groupSubagentEvents(events)
    const messageRows = groupActivityTimeline(messages, {
      isActivity: message => Boolean(message?.metadata?.event && logEvents.has(message.metadata.event)) ||
        (!message?.metadata?.event && message?.role === 'tool'),
      isNarrative: () => false,
    })

    const rows = []
    const emittedEventTurns = new Set()
    let reportRow
    const appendTurnEvents = turnId => {
      if (!turnId || emittedEventTurns.has(turnId)) return
      const turnEvents = eventsByTurn.get(turnId) || []
      if (!turnEvents.length) return
      emittedEventTurns.add(turnId)
      rows.push({
        id: `activity-events-${turnId}`,
        entries: [],
        events: turnEvents,
      })
    }
    for (const [rowIndex, segment] of messageRows.entries()) {
      if (segment.type === 'activity') {
        rows.push({
          id: `activity-${segment.items[0]?.id || rowIndex}`,
          entries: segment.items,
          events: [],
        })
        continue
      }
      const message = segment.item
      if (message.role === 'user') {
        if (reportRow) rows.push(reportRow)
        reportRow = message.metadata?.report && {id: message.id + '-report', report: message.metadata.report}
        rows.push(message)
        appendTurnEvents(message.id)
        continue
      }
      const {event} = message.metadata || {}
      if (event === 'subtask_status') {
        const subtask = subtaskByMessage.get(message)
        if (subtask?.latest === message) {
          rows.push({
            id: `subtask-${subtask.key}`,
            subtask,
            events: subtaskEvents.get(String(subtask.taskId || '')) || [],
          })
        }
        continue
      }
      rows.push(message)
    }
    if (reportRow) rows.push(reportRow)
    for (const turnId of eventsByTurn.keys()) {
      if (emittedEventTurns.has(turnId)) continue
      const turnEvents = eventsByTurn.get(turnId) || []
      if (!turnEvents.length) continue
      rows.push({id: `activity-events-${turnId}`, entries: [], events: turnEvents})
      emittedEventTurns.add(turnId)
    }
    return rows
  }

  function ActivityLog({entries = [], events = [], agentId, onPreview}) {
    return h(ActivityGroup, {events, messages: entries, agentId, onPreview})
  }

  function ToolEventMessage({message, agentId}) {
    const meta = message.metadata || {}
    const event = meta.event || ''
    const format = value => {
      if (typeof value === 'string') return value
      try { return JSON.stringify(value ?? {}, null, 2) } catch { return String(value ?? '') }
    }
    const eventLabel = {
      tool_call: '协作工具调用',
      tool_result: '协作工具结果',
      command_call: '终端命令调用',
      command_result: '终端命令结果',
      file_change: '文件修改',
      subtask_status: '子任务状态',
      subtask_summary: '子任务汇总',
      cancelled: '执行已取消',
      run_error: '执行失败',
    }[event] || '执行事件'
    const tone = event === 'run_error' || meta.success === false || meta.status === 'failed'
      ? ' error'
      : event === 'cancelled' ? ' muted'
        : event === 'subtask_status' ? ` task-${meta.status || 'queued'}` : ''
    let detail = ''
    if (event === 'tool_call') {
      detail = format(meta.arguments || {})
    } else if (event === 'tool_result') {
      detail = format(meta.result ?? message.content)
    } else if (event === 'command_call') {
      detail = meta.command || message.content
    } else if (event === 'command_result') {
      detail = [
        meta.command ? `$ ${meta.command}` : '',
        meta.exit_code == null ? '' : `exit code: ${meta.exit_code}`,
        message.content || '',
      ].filter(Boolean).join('\n')
    } else if (event === 'file_change') {
      detail = format(meta.changes || [])
    } else if (event === 'subtask_status') {
      const subtaskState = {
        queued: '等待执行',
        running: '正在执行',
        done: '已完成',
        failed: '执行失败',
        blocked: '等待主 Agent 处理',
      }[meta.status] || meta.status || '状态更新'
      detail = [
        meta.title || meta.task_id || '',
        subtaskState,
        meta.executor_name || meta.executor_id || '',
      ].filter(Boolean).join(' · ')
    } else if (event === 'subtask_summary') {
      detail = format((meta.tasks || []).map(task => ({
        task_id: task.task_id,
        title: task.title,
        status: task.status,
        executor: task.executor,
        result: task.result,
        error: task.error,
      })))
    } else {
      detail = message.content
    }
    return h('article', {className: `ma-tool-event${tone}`},
      h('div', {className: 'ma-tool-event-head'},
        h('strong', null,
          meta.tool ? `${eventLabel} · ${meta.tool}` : eventLabel),
        h('span', null, formatTime(message.created))),
      h(OutputText, {item: message, text: detail || message.content || '（无内容）', agentId, title: eventLabel}))
  }

  function SubtaskStatusEvent({message, task, events = [], onOpen}) {
    const meta = message.metadata || {}
    const status = currentSubtaskStatus(task, [message])
    const title = task?.title || meta.title || '子任务'
    const typeLabel = subtaskTypeLabel({
      task_type: task?.task_type || meta.task_type,
      task_title: task?.task_title || meta.task_title,
    })
    const executor = task?.executor_name || task?.executor_id
      || meta.executor_name || meta.executor_id || ''
    const progressSummary = subtaskProgressSummary(status, events)
    const canOpen = Boolean(task?.id && onOpen)
    const failed = ['failed', 'error', 'timeout'].includes(status)
    const statusTone = failed ? 'failed' : status
    const body = h(React.Fragment, null,
      h('span', {className: 'ma-subtask-event-actor'}, '子 Agent'),
      h('strong', {title}, title),
      h('span', {className: 'ma-subtask-type', title: typeLabel}, typeLabel),
      h('span', {className: 'ma-task-status'}, subtaskStatusLabel(status)),
      executor && h('span', {className: 'ma-subtask-event-executor', title: executor}, executor),
      canOpen && h('span', {className: 'ma-trace-link'}, '查看详情 ›'))
    return h('article', {className: `ma-subtask-event ma-task-${statusTone}`},
      canOpen
        ? h('button', {
            type: 'button',
            className: 'ma-subtask-event-main',
            'aria-label': `查看子 Agent 详情：${title}`,
            onClick: () => onOpen(task.id),
          }, body)
        : h('div', {className: 'ma-subtask-event-main'}, body),
      progressSummary && h('div', {
        className: 'ma-subtask-progress',
        role: 'status',
        'aria-live': 'polite',
      },
        h('span', null, status === 'queued' ? '任务进度' : '实时进度'),
        h('p', {title: progressSummary}, progressSummary)))
  }

  function AuthorizedImage({url, localUrl = '', alt = '', className = ''}) {
    const externalUrl = /^https?:\/\//i.test(String(url || ''))
    const [src, setSrc] = useState(() =>
      localUrl || (externalUrl ? url : '') || attachmentBlobCache.get(url) || '')
    useEffect(() => {
      if (localUrl) {
        setSrc(localUrl)
        return
      }
      if (!url) {
        setSrc('')
        return
      }
      if (/^https?:\/\//i.test(String(url))) {
        setSrc(url)
        return
      }
      if (attachmentBlobCache.has(url)) {
        setSrc(attachmentBlobCache.get(url))
        return
      }
      let cancelled = false
      loadAuthorizedBlobUrl(url)
        .then(objectUrl => { if (!cancelled) setSrc(objectUrl) })
        .catch(() => { if (!cancelled) setSrc('') })
      return () => { cancelled = true }
    }, [url, localUrl])
    if (!src) {
      return h('span', {className: `ma-img-loading ${className}`.trim(), 'aria-label': alt || '图片加载中'}, 'IMG')
    }
    return h('img', {src, alt, className, loading: 'lazy'})
  }

  function ImageGallery({images = [], agentId = '', onPreview, compact = false}) {
    const gallery = Array.isArray(images) ? images.filter(image => image?.url) : []
    if (!gallery.length) return null
    return h('details', {
      className: `ma-image-gallery${compact ? ' ma-image-gallery-compact' : ''}`,
    },
      h('summary', {className: 'ma-gallery-summary', title: '展开查看图像缩略图'},
        h('span', {className: 'ma-gallery-glyph', 'aria-hidden': true},
          Icon(IMAGE_ICON, 14)),
        h('strong', null, `已查看 ${gallery.length} 张图像`)),
      h('div', {className: 'ma-gallery-strip', role: 'list'},
        gallery.map((image, index) => h('button', {
          key: image.key || image.url || `${index}-${image.filename || 'image'}`,
          type: 'button',
          role: 'listitem',
          className: 'ma-gallery-thumb',
          title: image.filename || image.title || `查看图像 ${index + 1}`,
          'aria-label': `放大查看 ${image.filename || image.title || '图像'}，第 ${index + 1} 张，共 ${gallery.length} 张`,
          onClick: () => onPreview?.(gallery, index),
        },
          h('span', {className: 'ma-gallery-thumb-frame'},
            h(AuthorizedImage, {
              url: image.url,
              alt: image.filename || image.title || `图像 ${index + 1}`,
              className: 'ma-gallery-thumb-img',
            }))))))
  }

  function ImageLightbox({images = [], index = 0, agentId = '', onChange, onClose, onDownloadError}) {
    const gallery = Array.isArray(images) ? images.filter(image => image?.url) : []
    const currentIndex = Math.max(0, Math.min(gallery.length - 1, Number(index) || 0))
    const active = gallery[currentIndex]
    useEffect(() => {
      const onKeyDown = event => {
        if (event.key === 'Escape') {
          event.preventDefault()
          onClose?.()
        } else if (event.key === 'ArrowLeft') {
          event.preventDefault()
          onChange?.(-1)
        } else if (event.key === 'ArrowRight') {
          event.preventDefault()
          onChange?.(1)
        }
      }
      window.addEventListener('keydown', onKeyDown)
      return () => window.removeEventListener('keydown', onKeyDown)
    }, [onChange, onClose])
    if (!active) return null
    const filename = active.filename || active.title || `图像 ${currentIndex + 1}`
    const meta = [filename, active.mime, active.path].filter(Boolean).join(' · ')
    const canPrevious = currentIndex > 0
    const canNext = currentIndex < gallery.length - 1
    return h(Modal, {
      className: 'fp-dialog ma-preview-dialog ma-lightbox-dialog',
      open: true,
      title: gallery.length > 1 ? `${currentIndex + 1} / ${gallery.length} · ${filename}` : filename,
      closeButton: true,
      dismissible: true,
      onOpenChange: open => { if (!open) onClose?.() },
      footer: h('div', {className: 'ma-preview-footer ma-lightbox-footer'},
        gallery.length > 1 && h('div', {className: 'ma-lightbox-nav'},
          h(Button, {
            type: 'button',
            size: 'sm',
            disabled: !canPrevious,
            'aria-label': '上一张图像',
            onClick: () => onChange?.(-1),
          }, '‹ 上一张'),
          h('span', {className: 'ma-lightbox-counter'}, `${currentIndex + 1} / ${gallery.length}`),
          h(Button, {
            type: 'button',
            size: 'sm',
            disabled: !canNext,
            'aria-label': '下一张图像',
            onClick: () => onChange?.(1),
          }, '下一张 ›')),
        h('span', {className: 'ma-lightbox-meta', title: meta}, meta),
        h(Button, {
          type: 'button',
          size: 'sm',
          onClick: () => downloadAuthorizedAttachment(active.url, filename).catch(err =>
            onDownloadError?.(err.message || '下载原图失败')),
        }, '下载原图')),
    },
      h('div', {className: 'ma-preview-body ma-lightbox-body'},
        gallery.length > 1 && h('button', {
          type: 'button',
          className: 'ma-lightbox-arrow ma-lightbox-arrow-prev',
          disabled: !canPrevious,
          'aria-label': '上一张图像',
          onClick: () => onChange?.(-1),
        }, '‹'),
        h(AuthorizedImage, {
          key: active.url,
          url: active.url,
          alt: filename,
          className: 'ma-preview-img ma-lightbox-img',
        }),
        gallery.length > 1 && h('button', {
          type: 'button',
          className: 'ma-lightbox-arrow ma-lightbox-arrow-next',
          disabled: !canNext,
          'aria-label': '下一张图像',
          onClick: () => onChange?.(1),
        }, '›')))
  }

  function failedCommand(command) {
    const status = String(command?.status || '').toLowerCase()
    return ['failed', 'failure', 'error', 'timeout', 'cancelled', 'canceled'].includes(status) ||
      (command?.exitCode != null && Number(command.exitCode) !== 0)
  }

  function commandStatusLabel(command) {
    if (command?.exitCode != null) return `退出码 ${command.exitCode}`
    const status = String(command?.status || command?.phase || '').toLowerCase()
    if (['running', 'started', 'pending', 'in_progress'].includes(status)) return '运行中'
    if (failedCommand(command)) return '失败'
    return '已完成'
  }

  function ActivityRawItem({item, agentId}) {
    if (item?.role) return h(ToolEventMessage, {message: item, agentId})
    return h('details', {className: 'ma-event-detail'},
      h('summary', null,
        formatTime(item.created), ' · ',
        item.actor === 'sub_agent' ? '子 Agent · ' : '主 Agent · ',
        describeActivity(item)),
      h(OutputText, {
        item,
        text: logEventText(item),
        agentId,
        title: describeActivity(item),
      }))
  }

  function ActivitySummary({items, agentId, onPreview}) {
    const summary = useMemo(
      () => summarizeActivities({events: items, agentId}),
      [items, agentId],
    )
    const failures = summary.commands.filter(failedCommand).length
    const extras = [...summary.tools, ...summary.other]
    if (!summary.commands.length && !summary.images.length && !extras.length) return null
    return h(React.Fragment, null,
      summary.images.length > 0 && h(ImageGallery, {
        images: summary.images,
        agentId,
        onPreview,
      }),
      summary.commands.length > 0 && h('details', {className: 'ma-terminal-log ma-command-log'},
        h('summary', {className: 'ma-activity-summary'},
          h('span', {className: 'ma-activity-symbol', 'aria-hidden': true}, '>_'),
          h('strong', null, `已运行 ${summary.commands.length} 条命令`),
          failures > 0 && h('span', {className: 'ma-terminal-failure'}, `${failures} 条异常`)),
        h('div', {className: 'ma-command-list'},
          summary.commands.map((command, index) => {
            const failed = failedCommand(command)
            return h('details', {
              key: command.key || `${index}-${command.label || command.command}`,
              className: `ma-command-event${failed ? ' is-error' : ''}`,
            },
              h('summary', {className: 'ma-command-summary'},
                h('span', {className: 'ma-command-ordinal'}, String(index + 1).padStart(2, '0')),
                h('code', {className: 'ma-command-line'}, command.command || command.label || '命令'),
                h('span', {className: 'ma-command-state'}, commandStatusLabel(command))),
              command.outputRef
                ? h(OutputText, {
                    item: {data: {output: command.outputRef}},
                    text: command.output || '输出已折叠，请点击“查看原文”读取完整内容。',
                    agentId,
                    title: `命令输出 · ${command.command || command.label || '命令'}`,
                  })
                : command.output
                  ? h('pre', {className: 'ma-command-output', tabIndex: 0}, command.output)
                  : h('div', {className: 'ma-command-empty'}, '暂无输出'))
          }))),
      extras.length > 0 && h('details', {className: 'ma-terminal-log ma-extra-log'},
        h('summary', {className: 'ma-activity-summary'},
          h('span', {className: 'ma-activity-symbol', 'aria-hidden': true}, '⋯'),
          h('strong', null, `其他执行细节 · ${extras.length}`)),
        h('div', {className: 'ma-event-list'},
          extras.map((item, index) => h(ActivityRawItem, {
            key: item.id || `${item.kind || item.role || 'activity'}-${index}`,
            item,
            agentId,
          })))))
  }

  function ActivityGroup({
    events = [],
    messages = [],
    agentId = '',
    onPreview,
    className = '',
  }) {
    const rows = useMemo(
      () => groupActivityTimeline([...events, ...messages], {isNarrative: () => false}),
      [events, messages],
    )
    const activities = rows
      .filter(row => row.type === 'activity')
      .map(row => row.items)
    if (!activities.length) return null
    return h('div', {className: `ma-activity-group ${className}`.trim()},
      activities.map((items, index) => h(ActivitySummary, {
        key: `activity-summary-${items[0]?.id || index}`,
        items,
        agentId,
        onPreview,
      })))
  }

  function CollabWorkbenchView({
    currentAgentId = '',
    onOpenMainAgent,
    onOpenSubAgent,
    onOpenConflictSession,
    onOpenKanban,
    onOpenGit,
    onBackToConversation,
  }) {
    const containerRef = useRef(null)
    const instanceRef = useRef(null)
    const [snapshot, setSnapshot] = useState(() => collabSnapshotForUi())
    const [revision, setRevision] = useState(0)
    const [moduleReady, setModuleReady] = useState(false)
    const [moduleError, setModuleError] = useState('')
    const [moduleAttempt, setModuleAttempt] = useState(0)
    const triggerRefresh = React.useCallback(() => setRevision(v => v + 1), [])

    useEffect(() => {
      let stopped = false
      let timer = null
      const applySnapshot = next => {
        if (!stopped) setSnapshot(collabSnapshotForUi(next))
      }
      collabSnapshotListeners.add(applySnapshot)
      applySnapshot(collabSnapshotCache)

      function scheduleRefresh() {
        if (stopped) return
        clearTimeout(timer)
        timer = setTimeout(() => {
          timer = null
          if (stopped) return
          if (typeof document !== 'undefined' && document.hidden) {
            scheduleRefresh()
            return
          }
          refreshCollabSnapshot({force: true}).finally(() => {
            if (!stopped) scheduleRefresh()
          })
        }, COLLAB_FLOW_POLL_MS)
      }

      function loadNow(force = false) {
        clearTimeout(timer)
        timer = null
        refreshCollabSnapshot({force}).finally(() => {
          if (!stopped) scheduleRefresh()
        })
      }

      function handleVisibilityChange() {
        if (stopped) return
        if (typeof document !== 'undefined' && document.hidden) {
          clearTimeout(timer)
          timer = null
          return
        }
        loadNow()
      }

      if (typeof document !== 'undefined') {
        document.addEventListener('visibilitychange', handleVisibilityChange)
      }
      loadNow(revision > 0)
      return () => {
        stopped = true
        clearTimeout(timer)
        collabSnapshotListeners.delete(applySnapshot)
        if (typeof document !== 'undefined') {
          document.removeEventListener('visibilitychange', handleVisibilityChange)
        }
      }
    }, [revision])

    const latestPropsRef = useRef(null)
    latestPropsRef.current = {
      mainAgents: snapshot.mainAgents,
      conflicts: snapshot.conflicts,
      overview: snapshot.overview,
      loading: snapshot.loading,
      refreshing: snapshot.refreshing,
      errors: snapshot.errors,
      currentAgentId,
      onOpenMainAgent,
      onOpenSubAgent,
      onOpenConflictSession,
      onOpenKanban,
      onOpenGit,
      onRefresh: triggerRefresh,
      onBackToConversation,
    }

    useEffect(() => {
      let cancelled = false
      setModuleError('')
      setModuleReady(false)
      preloadCollabFlowModule()
        .then(mod => {
          if (cancelled || !containerRef.current) return
          if (!mod?.mountCollabFlow) throw new Error('协作工作台模块缺少挂载入口')
          instanceRef.current = mod.mountCollabFlow(containerRef.current, latestPropsRef.current)
          setModuleReady(true)
        })
        .catch(err => {
          if (!cancelled) {
            setModuleError(`协作工作台加载失败 · ${err?.message || String(err)}`)
          }
        })
      return () => {
        cancelled = true
        instanceRef.current?.unmount?.()
        instanceRef.current = null
      }
    }, [moduleAttempt])

    useEffect(() => {
      instanceRef.current?.update?.(latestPropsRef.current)
    }, [snapshot, currentAgentId, onOpenMainAgent, onOpenSubAgent, onOpenConflictSession, onOpenKanban, onOpenGit, triggerRefresh, onBackToConversation])

    return h('div', {className: 'ma-collab-host'},
      h('div', {className: 'ma-collab-stage', ref: containerRef}),
      !moduleReady && h('div', {
        className: `ma-collab-loading${moduleError ? ' is-error' : ''}`,
        role: moduleError ? 'alert' : 'status',
        'aria-live': 'polite',
      },
        h('div', {className: 'ma-collab-loading-card'},
          moduleError
            ? h(React.Fragment, null,
                h('strong', null, '协作工作台加载失败'),
                h('p', null, moduleError),
                h('button', {
                  type: 'button', className: 'ma-collab-retry',
                  onClick: () => setModuleAttempt(value => value + 1),
                }, '重试'))
            : h(React.Fragment, null,
                h('span', {className: 'ma-collab-spinner', 'aria-hidden': true}),
                h('strong', null, '正在加载协作工作台…'),
                h('p', null, snapshot.hasCache
                  ? '正在恢复上次视图并刷新协作数据。'
                  : '正在汇总主 Agent、子任务与冲突会话。')))))
  }

  return function MainAgents({
    initialAgentId = '',
    onSessionChange,
    onOpenKanban,
    onOpenAgentRules,
    onOpenConflictSession,
    onOpenGit,
    view: controlledView,
    onViewChange,
    initialView = 'setup',
  } = {}) {
    const [agents, setAgents] = useState(() => cachedAgentList.slice())
    const [selectedId, setSelectedId] = useState('')
    const [agentActions, setAgentActions] = useState({})
    const deleteBusy = Boolean(selectedId && agentActions[selectedId] === 'delete')
    const [detail, setDetail] = useState(null)
    const [confirm, confirmDialog] = useConfirmDialog()
    const [executors, setExecutors] = useState({api: [], cli: []})
    const [loading, setLoading] = useState(!cachedAgentListReady)
    const [detailLoading, setDetailLoading] = useState(false)
    const [error, setErrorState] = useState('')
    const errorRef = useRef('')
    const setError = useCallback((message = '') => {
      const next = message ? String(message) : ''
      errorRef.current = next
      setErrorState(next)
    }, [])
    const lastTimelineError = useRef('')
    const [traceId, setTraceId] = useState('')
    const pendingTraceRef = useRef('')
    const [sideChatId, setSideChatId] = useState('')
    const [notice, setNotice] = useState('')
    const {text: draft, sending} = React.useSyncExternalStore(subscribeDrafts, () => getDraft(selectedId))
    const [draftAttachmentsMap, setDraftAttachmentsMap] = useState({})
    const draftAttachments = draftAttachmentsMap[selectedId] || []
    const [attachmentError, setAttachmentError] = useState('')
    const [dragActive, setDragActive] = useState(false)
    const [previewGallery, setPreviewGallery] = useState(null)
    const openImageGallery = useCallback((images, index = 0) => {
      const gallery = Array.isArray(images) ? images.filter(image => image?.url) : []
      if (!gallery.length) return
      const safeIndex = Math.max(0, Math.min(gallery.length - 1, Number(index) || 0))
      setPreviewGallery({images: gallery, index: safeIndex})
    }, [])
    const stepPreviewGallery = useCallback(delta => {
      setPreviewGallery(current => {
        if (!current?.images?.length) return null
        const nextIndex = Math.max(
          0,
          Math.min(current.images.length - 1, (Number(current.index) || 0) + Number(delta || 0)),
        )
        if (nextIndex === current.index) return current
        return {...current, index: nextIndex}
      })
    }, [])
    const closeImageGallery = useCallback(() => setPreviewGallery(null), [])
    const fileInputRef = useRef(null)
    const [drafts, setDrafts] = useState({})
    const [cancelling, setCancelling] = useState(false)
    const [cancellingPendingId, setCancellingPendingId] = useState('')
    const [answeringQuestion, setAnsweringQuestion] = useState('')
    const [quickReplyBusy, setQuickReplyBusy] = useState('')
    const [selectionBusy, setSelectionBusy] = useState('')
    const [permissionBusy, setPermissionBusy] = useState(false)
    const conversation = useRef(null)
    const refreshing = useRef(new Set())
    const [paging, setPaging] = useState(false)
    const follow = useRef(true)
    const [cleaning, setCleaning] = useState(false)
    const [cleanupJob, setCleanupJob] = useState(null)
    const [cancellingCleanup, setCancellingCleanup] = useState(false)
    const seenCleanupJobs = useRef(new Set())
    const [batchCleanup, setBatchCleanup] = useState('')
    const [rebindOpen, setRebindOpen] = useState(false)
    const [rebindLoading, setRebindLoading] = useState(false)
    const [rebindData, setRebindData] = useState(null)
    const [rebindPath, setRebindPath] = useState('')
    const [rebindBusy, setRebindBusy] = useState(false)
    const previewRevision = React.useSyncExternalStore(subscribePreviews, getPreviewRevision)
    const commitPreviewState = getPreview('commit', selectedId)
    const acceptPreviewState = getPreview('accept', selectedId)
    const commitPreviewBusy = commitPreviewState.generating
    const commitBusy = commitPreviewState.submitting
    const commitOpen = commitPreviewState.ready && commitPreviewState.open
    const commitForm = commitPreviewState.form || {title:'', body:''}
    const commitGeneratedBy = commitPreviewState.generatedBy || ''
    const commitMainWorktree = Boolean(commitPreviewState.mainWorktree)
    const commitConfirmed = Boolean(commitPreviewState.confirmed)
    const acceptPreviewBusy = acceptPreviewState.generating
    const acceptBusy = acceptPreviewState.submitting
    const previewSubmitting = commitBusy || acceptBusy
    React.useSyncExternalStore(subscribeOneClickPr, getOneClickPrRevision)
    const oneClickState = getOneClickPrState(selectedId)
    const oneClickStepNumber = oneClickPrStepNumber(oneClickState.step)
    const oneClickRunning = oneClickState.status === 'running' || isOneClickPrRunning(selectedId)
    const acceptOpen = acceptPreviewState.ready && acceptPreviewState.open
    const acceptPreview = acceptPreviewState.preview || null
    const acceptForm = acceptPreviewState.form || {pr_title:'',pr_body:'',pr_head:'',pr_base:'main'}
    const [showArchived, setShowArchived] = useState(false)
    const [deliverableMenu, setDeliverableMenu] = useState(null)
    const lastDeliverableMenuRef = useRef(deliverableMenu)
    if (deliverableMenu) lastDeliverableMenuRef.current = deliverableMenu
    const activeDeliverableMenu = deliverableMenu || lastDeliverableMenuRef.current
    const deliverableMenuOrigin = activeDeliverableMenu
      ? {left: activeDeliverableMenu.x, top: activeDeliverableMenu.y, width: 16, height: 16}
      : undefined
    const deliverableMenuMotion = useAnimatedPresence(React, !!deliverableMenu, {
      mode: 'popover',
      originRect: deliverableMenuOrigin,
    })

    async function openDeliverable(item, action = 'open') {
      if (!selectedId || !item?.path) return
      if (action === 'open' && item.is_executable) {
        const confirmed = await confirm({
          title: '确认打开可执行文件',
          message: `安全提示：“${item.name || leafName(item.path)}”属于可执行文件或脚本。\n\n路径：${item.path}\n\n直接打开可能会执行该程序。确认要直接打开吗？\n（取消后可右键选择“在文件资源管理器中打开”）`,
          confirmLabel: '直接打开',
          cancelLabel: '取消',
          danger: true,
        })
        if (!confirmed) return
      }
      setDeliverableMenu(null)
      try {
        const res = await request(`/main-agents/${encodeURIComponent(selectedId)}/deliverables/open`, {
          method: 'POST',
          body: JSON.stringify({
            path: item.path,
            action,
            confirm_executable: Boolean(action === 'open' && item.is_executable),
          }),
        })
        const name = item.name || leafName(item.path)
        if (action === 'reveal') {
          setNotice(`已在文件资源管理器中打开：${name}`)
        } else {
          setNotice(`已打开：${name}`)
        }
      } catch (problem) {
        setError(problem.message || String(problem))
      }
    }

    function openDeliverableMenu(event, item) {
      event.preventDefault()
      event.stopPropagation()
      const x = Math.min(event.clientX, window.innerWidth - 220)
      const y = Math.min(event.clientY, window.innerHeight - 150)
      setDeliverableMenu({x, y, item})
    }

    useEffect(() => {
      if (!deliverableMenu) return
      const closeMenu = () => setDeliverableMenu(null)
      const onPointerDown = e => {
        if (e.target?.closest?.('.ma-context-menu')) return
        setDeliverableMenu(null)
      }
      const onKeyDown = e => { if (e.key === 'Escape') setDeliverableMenu(null) }
      window.addEventListener('pointerdown', onPointerDown, true)
      window.addEventListener('scroll', closeMenu, true)
      window.addEventListener('keydown', onKeyDown)
      return () => {
        window.removeEventListener('pointerdown', onPointerDown, true)
        window.removeEventListener('scroll', closeMenu, true)
        window.removeEventListener('keydown', onKeyDown)
      }
    }, [deliverableMenu])
    const [localView, setLocalView] = useState(initialView)
    const requestedView = controlledView || localView
    const changeView = next => {
      if (onViewChange) onViewChange(next)
      else setLocalView(next)
    }
    const agentsRef = useRef([])
    agentsRef.current = agents
    const listRef = useRef(null)
    const scrollByTabRef = useRef({active: 0, archived: 0})
    const selectedByTabRef = useRef({active: '', archived: ''})
    const hadCachedListRef = useRef(cachedAgentListReady)
    const selectionVersionRef = useRef(0)
    const listGateRef = useRef(agentListGate)
    const rosterMoreRef = useClampedMenu()
    const headMoreRef = useClampedMenu()
    const pendingAgentActionsRef = useRef(new Set())
    const selectedRef = useRef('')
    selectedRef.current = selectedId
    const mountedRef = useRef(true)
    useEffect(() => {
      mountedRef.current = true
      return () => { mountedRef.current = false }
    }, [])
    const showArchivedRef = useRef(false)
    showArchivedRef.current = showArchived

    const [refreshingCliId, setRefreshingCliId] = useState('')
    const cliRefreshedAt = useRef({})
    const cliRefreshInFlight = useRef(new Set())

    function commitAgents(update) {
      const current = agentsRef.current
      const next = typeof update === 'function' ? update(current) : update
      agentsRef.current = Array.isArray(next) ? next : []
      cachedAgentList = agentsRef.current.slice()
      cachedAgentListReady = true
      setAgents(agentsRef.current)
      return agentsRef.current
    }

    function blockOneClickConflict(agentId) {
      if (!isOneClickPrRunning(agentId)) return false
      setError('一键 PR 正在执行，请等待完成后再操作此会话。')
      return true
    }

    function commitSelection(next) {
      const tab = showArchivedRef.current ? 'archived' : 'active'
      selectedRef.current = next
      selectedByTabRef.current[tab] = next || ''
      setSelectedId(next)
    }

    function setAgentAction(agentId, action) {
      setAgentActions(current => {
        const next = {...current}
        if (action) next[agentId] = action
        else delete next[agentId]
        return next
      })
    }

    function rememberListScroll() {
      const list = listRef.current
      if (!list) return
      const tab = showArchivedRef.current ? 'archived' : 'active'
      scrollByTabRef.current[tab] = list.scrollTop
    }

    const loadExecutors = useCallback(async () => {
      if (!catalogPromise || Date.now() >= catalogUntil) {
        catalogUntil = Date.now() + 30000
        catalogPromise = request('/main-agents/executors').catch(error => {
          catalogPromise = null
          throw error
        })
      }
      const data = await catalogPromise
      setExecutors({
        api: Array.isArray(data?.api) ? data.api : [],
        cli: Array.isArray(data?.cli) ? data.cli : [],
      })
    }, [])

    const refreshExecutorModels = useCallback(async (item, force = false) => {
      if (!item || item.kind !== 'cli' || !item.available) return
      const baseId = item.base_executor_id || item.id
      if (!baseId || cliRefreshInFlight.current.has(baseId)) return
      const lastTs = cliRefreshedAt.current[baseId] || 0
      const hasModels = Array.isArray(item.models) && item.models.length > 1
      if (!force && hasModels && (Date.now() - lastTs) < 300000) return
      cliRefreshInFlight.current.add(baseId)
      setRefreshingCliId(baseId)
      try {
        const res = await request(`/main-agent-rules/cli/${encodeURIComponent(item.id)}/refresh-models`, {
          method: 'POST',
        })
        cliRefreshedAt.current[baseId] = Date.now()
        const freshModels = Array.isArray(res?.models) ? res.models : null
        if (freshModels) {
          setExecutors(prev => ({
            ...prev,
            cli: (prev.cli || []).map(entry => {
              const entryBase = entry.base_executor_id || entry.id
              if (entryBase !== baseId) return entry
              return {
                ...entry,
                models: freshModels,
                effective_model: (entry.id === item.id && res?.effective_model) ? res.effective_model : entry.effective_model,
              }
            }),
          }))
        }
      } catch {} finally {
        cliRefreshInFlight.current.delete(baseId)
        setRefreshingCliId(cur => (cur === baseId ? '' : cur))
      }
    }, [])

    const listInFlight = useRef(0)

    const loadAgents = useCallback(async (preferredId = '', silent = false) => {
      if (pendingAgentActionsRef.current.size) return
      const gate = listGateRef.current
      const listRequest = beginAgentListRequest(gate)
      const softRefresh = silent || hadCachedListRef.current
      listInFlight.current += 1
      if (!softRefresh) setLoading(true)
      try {
        const data = await request('/main-agents?view=all')
        const items = Array.isArray(data?.items) ? data.items : []
        if (!acceptAgentListResponse(gate, listRequest)) return
        const before = agentsRef.current
        const merged = mergeAgentList(before, items, softRefresh)
        commitAgents(merged)
        const selectedBefore = selectedRef.current
        if (preferredId && items.some(item => item.id === preferredId && item.archived) && !showArchivedRef.current) {
          showArchivedRef.current = true
          setShowArchived(true)
        }
        const visible = sessionsForTab(merged, showArchivedRef.current)
        if (softRefresh) {
          const nextSelected = !selectedBefore
            ? (
                preferredId && visible.some(item => item.id === preferredId)
                  ? preferredId
                  : visible[0]?.id || ''
              )
            : nextSelectionAfterListChange(
                before,
                merged,
                selectedBefore,
                showArchivedRef.current,
              )
          if (nextSelected !== selectedBefore) {
            commitSelection(nextSelected)
            setDetail(null)
          }
        } else {
          const wanted = preferredId || selectedBefore
          const nextSelected = wanted && visible.some(item => item.id === wanted)
            ? wanted
            : visible[0]?.id || ''
          if (nextSelected !== selectedBefore) commitSelection(nextSelected)
          if (!nextSelected || nextSelected !== selectedBefore) setDetail(null)
          setError('')
        }
      } catch (problem) {
        if (!softRefresh) setError(problem.message || String(problem))
      } finally {
        listInFlight.current = Math.max(0, listInFlight.current - 1)
        if (!softRefresh) setLoading(false)
        hadCachedListRef.current = false
      }
    }, [])

    const loadDetail = useCallback(async (agentId, silent = false) => {
      if (!agentId || refreshing.current.has(agentId)) return
      refreshing.current.add(agentId)
      if (!silent && !timelines.has(agentId)) setDetailLoading(true)
      try {
        await fetchTimelinePages(
          timelines.get(agentId) || {},
          cursor => request('/main-agents/' + encodeURIComponent(agentId) + '/timeline?cursor=' + encodeURIComponent(cursor)),
          next => {
            timelines.set(agentId, next)
            if (selectedRef.current === agentId) setDetail(next)
          },
        )
        const previousError = lastTimelineError.current
        lastTimelineError.current = ''
        if (previousError && errorRef.current === previousError) setError('')
      } catch (problem) {
        const message = problem.message || String(problem)
        if (selectedRef.current === agentId && lastTimelineError.current !== message) {
          lastTimelineError.current = message
          setError(message)
        }
      } finally {
        refreshing.current.delete(agentId)
        if (selectedRef.current === agentId) setDetailLoading(false)
      }
    }, [setError])

    async function loadEarlier() {
      const page = timelines.get(selectedId)
      if (!page || paging) return
      setPaging(true)
      try {
        const query = new URLSearchParams({before:page.before || 0, before_event:page.before_event || 0})
        const older = await request('/main-agents/' + encodeURIComponent(selectedId) + '/timeline?' + query)
        if (selectedRef.current !== selectedId || !timelines.has(selectedId)) return
        const el = conversation.current
        const height = el?.scrollHeight
        follow.current = false
        const next = mergeTimeline(timelines.get(selectedId), older)
        timelines.set(selectedId, next)
        setDetail(next)
        requestAnimationFrame(() => {
          if (el && el === conversation.current) el.scrollTop += el.scrollHeight - height
        })
      } catch (problem) {
        setError(problem.message)
      } finally {
        setPaging(false)
      }
    }

    useEffect(() => {
      if (initialAgentId && initialAgentId === selectedRef.current) return
      let active = true
      Promise.all([loadExecutors(), loadAgents(initialAgentId)]).catch(problem => {
        if (active) setError(problem.message || String(problem))
      })
      return () => { active = false }
    }, [initialAgentId, loadAgents, loadExecutors])

    const loadDraftAttachments = useCallback(async (agentId) => {
      if (!agentId) return
      try {
        const data = await request(`/main-agents/${encodeURIComponent(agentId)}/attachments`)
        const items = Array.isArray(data?.attachments) ? data.attachments : []
        if (selectedRef.current === agentId) {
          setDraftAttachmentsMap(prev => {
            const pending = (prev[agentId] || []).filter(item => item._uploading)
            return {...prev, [agentId]: [...items, ...pending]}
          })
        }
      } catch {}
    }, [])

    useEffect(() => {
      if (selectedId) onSessionChange?.(selectedId)
    }, [selectedId, onSessionChange])

    const refreshCleanupJob = useCallback(async (agentId) => {
      if (!agentId) return
      try {
        const data = await request(`/main-agents/${encodeURIComponent(agentId)}/workspace/cleanup`)
        if (selectedRef.current !== agentId) return
        const job = data?.active || data?.latest || null
        setCleanupJob(job)
        setCleaning(Boolean(job && job.status === 'running'))
        if (job && job.status !== 'running' && !seenCleanupJobs.current.has(job.job_id)) {
          seenCleanupJobs.current.add(job.job_id)
          if (job.status === 'succeeded') {
            setNotice('工作树已清理，分支、提交和会话记录已保留。')
            loadDetail(agentId, true)
            loadAgents('', true)
          } else if (job.status === 'cancelled') {
            setNotice('已取消清理工作树，未删除目录。')
          } else if (job.status === 'failed') {
            setError(job.error || '工作树清理失败')
          }
        }
      } catch {}
    }, [loadDetail, loadAgents])

    useEffect(() => {
      if (!selectedId) return
      follow.current = true
      setDetail(timelines.get(selectedId) || null)
      setNotice('')
      setAttachmentError('')
      setDragActive(false)
      setPreviewGallery(null)
      setCleanupJob(null)
      setCleaning(false)
      setRebindOpen(false)
      setRebindPath('')
      setRebindData(null)
      const pendingTrace = pendingTraceRef.current
      pendingTraceRef.current = ''
      setTraceId(pendingTrace)
      setTreeOpen(true)
      loadDetail(selectedId)
      loadDraftAttachments(selectedId)
      refreshCleanupJob(selectedId)
    }, [selectedId, loadDetail, loadDraftAttachments, refreshCleanupJob])

    const selectedIsActive = Boolean(
      detail && ['queued', 'running'].includes(detail.status)
    )
    useEffect(() => {
      if (!selectedId) return
      const intervalMs = selectedIsActive ? 1500 : 6000
      const timer = setInterval(() => {
        if (refreshing.current.has(selectedId) || (typeof document !== 'undefined' && document.hidden)) return
        loadDetail(selectedId, true)
      }, intervalMs)
      return () => clearInterval(timer)
    }, [selectedId, selectedIsActive, loadDetail])

    useEffect(() => {
      if (!selectedId || !cleaning) return
      const timer = setInterval(() => refreshCleanupJob(selectedId), 700)
      return () => clearInterval(timer)
    }, [selectedId, cleaning, refreshCleanupJob])

    useEffect(() => {
      if (requestedView === 'setup') {
        loadExecutors().catch(() => {})
      }
    }, [requestedView, loadExecutors])

    useEffect(() => {
      let cancelled = false
      let idleId = null
      let timer = null
      const warm = () => {
        if (!cancelled) preloadCollabWorkbench()
      }
      if (typeof window !== 'undefined' && typeof window.requestIdleCallback === 'function') {
        idleId = window.requestIdleCallback(warm, {timeout: 1800})
      } else {
        timer = setTimeout(warm, 600)
      }
      return () => {
        cancelled = true
        if (
          idleId !== null
          && typeof window !== 'undefined'
          && typeof window.cancelIdleCallback === 'function'
        ) {
          window.cancelIdleCallback(idleId)
        }
        if (timer) clearTimeout(timer)
      }
    }, [])

    useEffect(() => {
      if (!selectedId) return
      if (requestedView !== 'collab') {
        const completedNotices = consumeCompletedPreviewNotices(selectedId)
        if (completedNotices.length) {
          setNotice(completedNotices.map(item => item.notice).join('；'))
        }
      }
      for (const kind of ['commit', 'accept']) {
        const preview = getPreview(kind, selectedId)
        if (preview.ready && preview.open && preview.attention) {
          acknowledgePreview(kind, selectedId)
        }
      }
    }, [selectedId, previewRevision, requestedView])


    const pollingAgents = useMemo(
      () => agents.filter(agent => {
        const activity = activityOf(agent)
        return activity.busy || ['blocked', 'uncertain', 'cancel_uncertain'].includes(activity.key)
      }).length,
      [agents],
    )
    const activityCounts = useMemo(() => activityCountsOf(agents), [agents])
    const activitySummary = activitySummaryLabel(activityCounts)

    useEffect(() => {
      const intervalMs = pollingAgents > 0 ? 4000 : 12000
      const timer = setInterval(() => {
        if (listInFlight.current || (typeof document !== 'undefined' && document.hidden)) return
        loadAgents('', true)
      }, intervalMs)
      return () => clearInterval(timer)
    }, [pollingAgents, loadAgents])

    async function toggleRebind(open) {
      const nextOpen = open !== undefined ? open : !rebindOpen
      if (nextOpen && (oneClickRunning || isOneClickPrRunning(selectedId))) {
        setRebindOpen(false)
        setError('一键 PR 正在执行，完成后再换绑 Worktree。')
        return
      }
      setRebindOpen(nextOpen)
      if (nextOpen && selectedId) {
        setRebindLoading(true)
        try {
          const data = await request(`/main-agents/${selectedId}/worktrees`)
          setRebindData(data)
        } catch (problem) {
          setError(problem.message || String(problem))
        } finally {
          setRebindLoading(false)
        }
      }
    }

    async function executeRebind(targetPath, targetBranch = '') {
      if (!selectedId || rebindBusy) return
      if (oneClickRunning || isOneClickPrRunning(selectedId)) {
        setRebindOpen(false)
        setError('一键 PR 正在执行，完成后再换绑 Worktree。')
        return
      }
      setRebindBusy(true)
      setError('')
      try {
        await request(`/main-agents/${selectedId}/workspace`, {
          method: 'PUT',
          body: JSON.stringify({worktree_path: targetPath, branch: targetBranch, repo_root: rebindData?.repo_root || ''}),
        })
        setNotice('Worktree 换绑成功。')
        setRebindOpen(false)
        await Promise.all([loadDetail(selectedId), loadAgents(selectedId, true)])
      } catch (problem) {
        setError(problem.message || String(problem))
      } finally {
        setRebindBusy(false)
      }
    }

    async function cleanupWorkspaceWithConfirmation(action) {
      let token = ''
      for (let attempt = 0; attempt < 3; attempt += 1) {
        try {
          return await action(token)
        } catch (problem) {
          const detail = workspaceCleanupConfirmation(problem?.detail)
          if (!detail) throw problem
          const confirmation = detail.confirmation || {}
          const confirmed = await confirm({
            title: '确认清理工作树',
            message: confirmation.message || detail.message || '检测到未跟踪或忽略内容。',
            confirmLabel: '确认清理并删除',
            cancelLabel: '取消',
            danger: true,
          })
          if (!confirmed) return null
          token = String(confirmation.token || '')
          if (!token) throw problem
        }
      }
      throw new Error('工作树内容在确认期间发生变化，请稍后重试。')
    }

    async function releaseWorkspace(target = selected) {
      if (!target?.can_cleanup || cleaning || !isCompletedWorkspace(target) || blockOneClickConflict(target.id)) return
      const agentId = target.id
      setCleaning(true)
      setError('')
      try {
        const started = await cleanupWorkspaceWithConfirmation(
          token => request('/main-agents/' + encodeURIComponent(agentId) + '/workspace/cleanup', {
            method: 'POST',
            body: JSON.stringify({
              worktree_path: target.worktree_path,
              branch: target.branch,
              confirmation_token: token,
            }),
          }),
        )
        if (!started) {
          setCleaning(false)
          return
        }
        if (selectedRef.current === agentId) setCleanupJob(started)
        setCleaning(started?.status === 'running')
      } catch (problem) {
        setError(problem.message || String(problem))
        setCleaning(false)
      }
    }

    async function cancelCleanup() {
      if (!cleanupJob?.job_id || !selectedId || cancellingCleanup) return
      setCancellingCleanup(true)
      setError('')
      try {
        const updated = await request(
          `/main-agents/${encodeURIComponent(selectedId)}/workspace/cleanup/${encodeURIComponent(cleanupJob.job_id)}/cancel`,
          {method: 'POST', body: JSON.stringify({})},
        )
        setCleanupJob(updated)
        setCleaning(updated?.status === 'running')
        if (updated?.status === 'cancelled') {
          seenCleanupJobs.current.add(updated.job_id)
          setNotice('已取消清理工作树，未删除目录。')
        }
      } catch (problem) {
        setError(problem.message || String(problem))
      } finally {
        setCancellingCleanup(false)
      }
    }

    async function deleteSession(resetRequirement = false) {
      if (!selectedId || deleteBusy) return
      const agent = agentsRef.current.find(item => item.id === selectedId)
      if (!agent) return
      if (blockOneClickConflict(agent.id)) return
      const promptText = resetRequirement
        ? '确定要删除此主 Agent 会话，并将关联需求退回需求池（状态变为 backlog）吗？'
        : '确定要删除此主 Agent 会话吗？（磁盘上的文件和 Git 分支不会被删除）'
      if (!await confirm({
        title: '删除主 Agent 会话',
        message: promptText,
        confirmLabel: '删除',
        cancelLabel: '取消',
        danger: true,
      })) return
      await removeAgentRecord(
        agent,
        resetRequirement,
        resetRequirement ? '主 Agent 会话已删除，关联需求已退回需求池。' : '主 Agent 会话已删除。',
      )
    }
    async function chooseExecutor(item, model, reasoningEffort, overrideDefaults = false) {
      if (!selectedId) return
      const key = `${item.kind}:${item.id}:${model || ''}`
      setSelectionBusy(key)
      setError('')
      try {
        const updated = await request(`/main-agents/${selectedId}/executor`, {
          method: 'PUT',
          body: JSON.stringify({kind: item.kind, executor_id: item.id, model: model ?? '', reasoning_effort: reasoningEffort ?? '', override_defaults: Boolean(overrideDefaults)}),
        })
        if (selectedRef.current !== selectedId) return
        setNotice('')
        if (updated && typeof updated === 'object') {
          setDetail(prev => (prev && prev.id === selectedId ? {...prev, ...updated} : prev))
          commitAgents(prev => prev.map(agent => (agent.id === selectedId ? {...agent, ...updated} : agent)))
        }
        changeView('conversation')
        loadDetail(selectedId, true).catch(() => {})
      } catch (problem) {
        setError(problem.message || String(problem))
      } finally {
        setSelectionBusy('')
      }
    }

    async function uploadFiles(fileList) {
      const targetAgentId = selectedRef.current
      if (!targetAgentId || !fileList?.length) return
      if (selected?.archived || selected?.workspace_released) return
      const files = Array.from(fileList)
      const existing = draftAttachmentsMap[targetAgentId] || []
      if (existing.length + files.length > MAX_ATTACHMENTS_PER_MESSAGE) {
        setAttachmentError(`单条消息最多附加 ${MAX_ATTACHMENTS_PER_MESSAGE} 个文件（当前已有 ${existing.length} 个）。`)
        return
      }
      setAttachmentError('')
      for (const file of files) {
        if (file.size === 0) {
          setAttachmentError(`附件「${file.name}」内容为空。`)
          continue
        }
        if (file.size > MAX_ATTACHMENT_BYTES) {
          setAttachmentError(`附件「${file.name}」超过单文件大小上限（20 MB）。`)
          continue
        }
        const tempId = `tmp-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
        const isImg = /^image\//.test(file.type || '') || /\.(png|jpe?g|webp|gif)$/i.test(file.name || '')
        const localUrl = isImg ? URL.createObjectURL(file) : ''
        const optimistic = {
          id: tempId,
          filename: file.name || '未命名文件',
          ext: (file.name || '').includes('.') ? '.' + file.name.split('.').pop().toLowerCase() : '',
          kind: isImg ? 'image' : 'text',
          size_bytes: file.size,
          parse_status: 'uploading',
          summary: {},
          error: '',
          _uploading: true,
          _localUrl: localUrl,
        }
        setDraftAttachmentsMap(prev => ({
          ...prev,
          [targetAgentId]: [...(prev[targetAgentId] || []), optimistic],
        }))
        try {
          const form = new FormData()
          form.append('file', file, file.name || 'attachment')
          const data = await request(`/main-agents/${encodeURIComponent(targetAgentId)}/attachments`, {
            method: 'POST',
            body: form,
          })
          const uploaded = data?.attachment || (Array.isArray(data?.attachments) ? data.attachments[0] : null)
          if (!uploaded) throw new Error('服务器未返回附件信息')
          setDraftAttachmentsMap(prev => ({
            ...prev,
            [targetAgentId]: (prev[targetAgentId] || []).map(item =>
              item.id === tempId ? uploaded : item
            ),
          }))
        } catch (problem) {
          setAttachmentError(problem.message || `上传「${file.name}」失败`)
          setDraftAttachmentsMap(prev => ({
            ...prev,
            [targetAgentId]: (prev[targetAgentId] || []).filter(item => item.id !== tempId),
          }))
        } finally {
          if (localUrl) URL.revokeObjectURL(localUrl)
        }
      }
    }

    async function removeDraftAttachment(att) {
      const targetAgentId = selectedRef.current
      if (!targetAgentId || !att?.id) return
      setAttachmentError('')
      setDraftAttachmentsMap(prev => ({
        ...prev,
        [targetAgentId]: (prev[targetAgentId] || []).filter(item => item.id !== att.id),
      }))
      if (att._uploading) return
      try {
        await request(`/main-agents/${encodeURIComponent(targetAgentId)}/attachments/${encodeURIComponent(att.id)}`, {
          method: 'DELETE',
        })
      } catch (problem) {
        setAttachmentError(problem.message || '移除附件失败')
        loadDraftAttachments(targetAgentId)
      }
    }

    async function changePermission(executionMode) {
      const current = selected?.execution_mode || 'code'
      if (!selectedId || chatSettingsDisabled || !permissionModes.includes(executionMode) || executionMode === current) return
      if (executionMode === 'full' && !await confirm({
        title: '开启完全访问',
        message: '完全访问将允许主 Agent 读取和修改当前 Worktree 以外的文件。确定为当前会话开启，直到手动切换权限吗？',
        confirmLabel: '开启完全访问',
        cancelLabel: '取消',
        danger: true,
      })) return
      setPermissionBusy(true)
      setError('')
      try {
        await request(`/main-agents/${selectedId}/permissions`, {
          method: 'PUT',
          body: JSON.stringify({execution_mode: executionMode}),
        })
        if (selectedRef.current !== selectedId) return
        setNotice(executionMode === 'full'
          ? '当前会话已切换为完全访问，下一条消息生效。'
          : `当前会话已切换为${modeLabel({execution_mode: executionMode})}，下一条消息生效。`)
        await Promise.all([loadDetail(selectedId), loadAgents('', true)])
      } catch (problem) {
        setError(problem.message || String(problem))
      } finally {
        setPermissionBusy(false)
      }
    }

    async function sendMessage(delivery = 'steer') {
      if (needsExecutor) return
      const content = draft.trim()
      const currentAtts = draftAttachmentsMap[selectedId] || []
      const uploading = currentAtts.some(item => item._uploading)
      const readyIds = currentAtts.filter(item => !item._uploading && item.id).map(item => item.id)
      if (needsExecutor || permissionBusy || selectionBusy || oneClickRunning || previewSubmitting || (!content && readyIds.length === 0) || uploading || !selectedId || sending || selected?.archived || selected?.workspace_released) return
      if (!selectedId || !selected?.executor_kind || archived || selected.workspace_released || cancelling
          || activityOf(selected).cancelling) return
      const submitted = beginDraftSend(selectedId, readyIds.length > 0)
      if (!submitted) return
      follow.current = true
      setError('')
      setAttachmentError('')
      let accepted = false
      try {
        const result = await request(`/main-agents/${encodeURIComponent(selectedId)}/messages`, {
          method: 'POST',
          body: JSON.stringify({
            content,
            attachment_ids: readyIds,
            reasoning_effort: turnEffort || undefined,
            delivery: delivery === 'queue' ? 'queue' : 'steer',
          }),
        })
        accepted = true
        setDrafts(items => ({...items, [selectedId]: {}}))
        setDraftAttachmentsMap(prev => ({...prev, [selectedId]: (prev[selectedId] || []).filter(item => !readyIds.includes(item.id))}))
        if (selectedRef.current === selectedId) {
          setNotice(result.delivery === 'steer'
            ? '补充消息已提交，将直接接入当前对话。'
            : result.delivery === 'queue' && busy
              ? delivery === 'queue'
                ? '补充消息已加入排队队列，将在本轮执行结束后发送。'
                : '补充消息已排队，将按顺序接续。'
              : '消息已进入执行队列。')
        }
      } catch (problem) {
        if (selectedRef.current === selectedId) setError(problem.message || String(problem))
      } finally {
        finishDraftSend(selectedId, submitted, accepted)
      }
      if (accepted) await Promise.all([loadDetail(selectedId, true), loadAgents('', true)])
    }

    async function cancelPendingMessage(message) {
      if (!selectedId || !message?.id || message.delivery !== 'queue' || cancellingPendingId) return
      const agentId = selectedId
      const messageId = message.id
      setCancellingPendingId(messageId)
      setError('')
      try {
        await request(
          `/main-agents/${encodeURIComponent(agentId)}/pending-messages/${encodeURIComponent(messageId)}`,
          {method: 'DELETE'},
        )
        if (selectedRef.current === agentId) setNotice('已撤销这条排队消息。')
      } catch (problem) {
        if (selectedRef.current === agentId) setError(problem.message || String(problem))
      } finally {
        if (selectedRef.current === agentId) await loadDetail(agentId, true)
        setCancellingPendingId('')
      }
    }

    async function answerUserInput(promptId, answers) {
      if (!selectedId || !promptId || answeringQuestion) return false
      const agentId = selectedId
      setAnsweringQuestion(promptId)
      setError('')
      try {
        await request(
          `/main-agents/${encodeURIComponent(agentId)}/user-input/${encodeURIComponent(promptId)}/answer`,
          {method: 'POST', body: JSON.stringify({answers})},
        )
        if (selectedRef.current === agentId) setNotice('已提交选择，主 Agent 将继续执行。')
        await Promise.all([loadDetail(agentId, true), loadAgents('', true)])
        return true
      } catch (problem) {
        if (selectedRef.current === agentId) setError(problem.message || String(problem))
        return false
      } finally {
        setAnsweringQuestion('')
      }
    }

    async function sendQuickReply(content) {
      if (!selectedId || !selected || archived || selected.workspace_released || !content || quickReplyBusy) return false
      const agentId = selectedId
      setQuickReplyBusy(content)
      setError('')
      try {
        const result = await request(`/main-agents/${encodeURIComponent(agentId)}/messages`, {
          method: 'POST',
          body: JSON.stringify({content}),
        })
        if (selectedRef.current === agentId) {
          setNotice(result.delivery === 'steer'
            ? '已选择选项，并同步到当前主 Agent 对话。'
            : '已选择选项并发送给主 Agent。')
        }
        await Promise.all([loadDetail(agentId, true), loadAgents('', true)])
        return true
      } catch (problem) {
        if (selectedRef.current === agentId) setError(problem.message || String(problem))
        return false
      } finally {
        setQuickReplyBusy('')
      }
    }

    async function runOneClickPr() {
      if (!selectedId || !selected || oneClickRunning || rebindBusy || busy || archived
          || selected.workspace_released || selected.requirement_status === 'done') return
      const agentId = selectedId
      const workspace = selected.context_packet?.workspace || selected.workspace || {}
      const worktreePath = String(selected.worktree_path || workspace.worktree_path || '').trim()
      const branch = String(selected.branch || workspace.branch || '').trim()
      if (!worktreePath || !branch) {
        setError('当前会话缺少 Worktree 或分支绑定，无法执行一键 PR。')
        return
      }
      const state = getOneClickPrState(agentId)
      const resumingFromCommit = state.status === 'error' && state.commitSubmitted
      const mainWorktree = !resumingFromCommit && (
        isMainWorktreeTarget(selected) || Boolean(commitPreviewState.mainWorktree)
      )
      if (mainWorktree) {
        const confirmed = await confirm({
          title: '确认一键 PR（主工作树）',
          message: `当前会话绑定的是仓库主工作树：${selected.worktree_path || selected.repo_root}\n\n`
            + '点击“一键 PR”将依次生成 Commit 文案、Commit、生成 PR 文案、Push 并创建或更新 PR。\n\n'
            + '其中 Commit 会提交当前主工作树中的全部未提交改动，可能包含与本次需求无关的文件。'
            + '请先在 Git 树核对差异，确认继续吗？',
          confirmLabel: '确认并执行一键 PR',
          cancelLabel: '取消',
          danger: true,
        })
        if (!confirmed) return
        if (selectedRef.current !== agentId || isOneClickPrRunning(agentId)) return
      }
      setError('')
      const result = await startOneClickPr({
        agentId,
        request,
        branch,
        worktreePath,
        mainWorktree,
        confirmMainWorktree: mainWorktree,
        refresh: refreshedId => Promise.allSettled([
          loadDetail(refreshedId, true),
          loadAgents(refreshedId, true),
        ]),
      })
      if (result && !result.ok && result.error && result.state?.status !== 'error'
          && selectedRef.current === agentId) {
        setError(result.error)
      }
    }

    async function openCommit() {
      if (!selectedId || isOneClickPrRunning(selectedId)) return
      const agentId = selectedId
      const current = getPreview('commit', agentId)
      if (current.generating || current.submitting) return
      if (current.ready && current.errorKind === 'submit') {
        setError('')
        updatePreview('commit', agentId, {open: true})
        return
      }
      if (!beginPreview('commit', agentId)) return
      setError('')
      try {
        const data = await request(`/main-agents/${encodeURIComponent(agentId)}/commit-preview`)
        const other = getPreview('accept', agentId)
        finishPreview('commit', agentId, {
          form: {title:data.title || '', body:data.body || ''},
          generatedBy: data.generated_by || '',
          mainWorktree: Boolean(data.main_worktree),
          confirmed: !data.main_worktree,
        }, {
          open: selectedRef.current === agentId && !(other.ready && other.open),
        })
      } catch (problem) {
        const message = problem.message || String(problem)
        failPreview('commit', agentId, message)
        if (selectedRef.current === agentId) {
          setError(message)
          acknowledgePreview('commit', agentId)
        }
      }
    }

    function submitCommit(event) {
      event.preventDefault()
      if (!selectedId || isOneClickPrRunning(selectedId)) return
      const agentId = selectedId
      const preview = getPreview('commit', agentId)
      if (getPreview('accept', agentId).submitting) return
      const form = preview.form || {title:'', body:''}
      if (!preview.ready || preview.submitting || !form.title.trim()
          || (preview.mainWorktree && !preview.confirmed) || !startPreviewSubmit('commit', agentId)) return
      clearOneClickPrState(agentId)
      setError('')
      const title = form.title.trim()
      request(`/main-agents/${encodeURIComponent(agentId)}/commit`, {
        method:'POST',
        body:JSON.stringify({
          title,
          body:form.body,
          confirm_main_worktree:preview.mainWorktree && preview.confirmed,
        }),
      }).then(data => {
        const notice = `已 Commit ${data.commit?.short || ''}：${data.commit?.subject || title}`
        finishPreviewSubmit('commit', agentId, {notice})
        if (!mountedRef.current) return
        Promise.allSettled([loadDetail(agentId), loadAgents(agentId, true)])
      }, problem => {
        const message = problem.message || String(problem)
        failPreviewSubmit('commit', agentId, message)
        if (mountedRef.current && selectedRef.current === agentId) setError(message)
      })
    }

    async function openAcceptance() {
      if (!selectedId || isOneClickPrRunning(selectedId)) return
      const agentId = selectedId
      if (getPreview('commit', agentId).submitting) return
      const current = getPreview('accept', agentId)
      if (current.generating || current.submitting) return
      if (current.ready && current.errorKind === 'submit') {
        setError('')
        updatePreview('accept', agentId, {open: true})
        return
      }
      const branch = selected?.branch || ''
      if (!beginPreview('accept', agentId)) return
      setError('')
      try {
        const data = await request(`/main-agents/${encodeURIComponent(agentId)}/acceptance-preview`)
        const other = getPreview('commit', agentId)
        finishPreview('accept', agentId, {
          preview: data,
          form: {
            pr_title:data.pr_title || '',
            pr_body:data.pr_body || '',
            pr_head:data.pr_head || branch,
            pr_base:data.pr_base || 'main',
          },
        }, {
          open: selectedRef.current === agentId && !(other.ready && other.open),
        })
      } catch (problem) {
        const message = problem.message || String(problem)
        failPreview('accept', agentId, message)
        if (selectedRef.current === agentId) {
          setError(message)
          acknowledgePreview('accept', agentId)
        }
      }
    }

    function submitAcceptance(event) {
      event.preventDefault()
      if (!selectedId || isOneClickPrRunning(selectedId)) return
      const agentId = selectedId
      const preview = getPreview('accept', agentId)
      if (getPreview('commit', agentId).submitting) return
      const form = preview.form || {pr_title:'',pr_body:'',pr_head:'',pr_base:'main'}
      if (!preview.ready || preview.submitting || !form.pr_title.trim() || !startPreviewSubmit('accept', agentId)) return
      clearOneClickPrState(agentId)
      setError('')
      const body = {...form, create_pr:true}
      request(`/main-agents/${encodeURIComponent(agentId)}/accept`, {method:'POST', body:JSON.stringify(body)})
        .then(() => {
          const notice = 'PR 已创建或更新，需求已进入待合并。'
          finishPreviewSubmit('accept', agentId, {notice})
          if (!mountedRef.current) return
          Promise.allSettled([loadDetail(agentId), loadAgents(agentId, true)])
        }, problem => {
          const message = problem.message || String(problem)
          failPreviewSubmit('accept', agentId, message)
          if (mountedRef.current && selectedRef.current === agentId) setError(message)
        })
    }

    function selectAgent(agentId) {
      selectionVersionRef.current += 1
      pendingTraceRef.current = ''
      setTraceId('')
      commitSelection(agentId)
      setRosterOpen(false)
      changeView('conversation')
      if (activateReadyPreview(agentId)) return
      for (const kind of ['commit', 'accept']) {
        const preview = getPreview(kind, agentId)
        if (preview.error && preview.attention) {
          setError(preview.error)
          acknowledgePreview(kind, agentId)
          break
        }
      }
    }

    function switchArchiveView(next) {
      if (next === showArchivedRef.current) {
        changeView('conversation')
        return
      }
      rememberListScroll()
      selectionVersionRef.current += 1
      const visible = sessionsForTab(agentsRef.current, next)
      const cached = selectedByTabRef.current[next ? 'archived' : 'active']
      const nextId = visible.some(item => item.id === cached)
        ? cached
        : visible[0]?.id || ''
      showArchivedRef.current = next
      setShowArchived(next)
      changeView('conversation')
      commitSelection(nextId)
      if (nextId !== selectedId) setDetail(null)
      setError('')
    }

    function restoreSelectionAfterFailure({
      selectionRevision,
      tabBefore,
      selectionAfter,
      selectionBefore,
    }) {
      const canRestore = canRestoreAgentSelection(
        {
          selectionRevision: selectionVersionRef.current,
          tab: showArchivedRef.current,
          selectedId: selectedRef.current,
        },
        {
          selectionRevision,
          tab: tabBefore,
          selectedId: selectionAfter,
        },
      )
      if (!canRestore) return
      commitSelection(selectionBefore)
    }

    async function changeAgentArchive(agent, nextArchived) {
      if (!agent || pendingAgentActionsRef.current.has(agent.id)) return
      if (blockOneClickConflict(agent.id)) return
      const before = agentsRef.current
      const index = before.findIndex(item => item.id === agent.id)
      const previous = before[index]
      if (!previous) return
      const kind = nextArchived ? 'archive' : 'restore'
      const tabBefore = showArchivedRef.current
      const selectionBefore = selectedRef.current
      const selectionRevision = selectionVersionRef.current
      pendingAgentActionsRef.current.add(agent.id)
      setAgentAction(agent.id, kind)
      rememberListScroll()
      setError('')
      invalidateAgentListRequests(listGateRef.current)
      const after = updateAgentArchived(before, agent.id, nextArchived)
      commitAgents(after)
      const selectionAfter = nextSelectionAfterListChange(before, after, selectionBefore, tabBefore)
      if (selectionAfter !== selectionBefore) {
        commitSelection(selectionAfter)
        setDetail(null)
      }
      try {
        const result = await request(
          `/main-agents/${encodeURIComponent(agent.id)}/${kind}`,
          {method: 'POST'},
        )
        commitAgents(updateAgentArchived(
          agentsRef.current,
          agent.id,
          nextArchived,
          {archived_at: result?.archived_at, updated: result?.updated},
        ))
        setNotice(nextArchived
          ? `已归档“${agent.requirement_title}”；可在“已归档”中恢复。`
          : `已恢复“${agent.requirement_title}”。`)
      } catch (problem) {
        invalidateAgentListRequests(listGateRef.current)
        commitAgents(restoreAgentAt(agentsRef.current, index, previous))
        restoreSelectionAfterFailure({
          selectionRevision,
          tabBefore,
          selectionAfter,
          selectionBefore,
        })
        setError(problem.message || String(problem))
      } finally {
        invalidateAgentListRequests(listGateRef.current)
        pendingAgentActionsRef.current.delete(agent.id)
        setAgentAction(agent.id, '')
      }
    }

    function archiveAgent(agent) {
      return changeAgentArchive(agent, true)
    }

    function restoreAgent(agent) {
      return changeAgentArchive(agent, false)
    }

    async function removeAgentRecord(agent, resetRequirement = false, noticeText = '', options = {}) {
      if (!agent || pendingAgentActionsRef.current.has(agent.id)) return
      if (blockOneClickConflict(agent.id)) return
      const before = agentsRef.current
      const index = before.findIndex(item => item.id === agent.id)
      const previous = before[index]
      if (!previous) return
      const tabBefore = showArchivedRef.current
      const selectionBefore = selectedRef.current
      const selectionRevision = selectionVersionRef.current
      const action = options.action || 'delete'
      const path = options.path || (
        `/main-agents/${encodeURIComponent(agent.id)}${resetRequirement ? '?reset_requirement=true' : ''}`
      )
      pendingAgentActionsRef.current.add(agent.id)
      setAgentAction(agent.id, action)
      rememberListScroll()
      setError('')
      invalidateAgentListRequests(listGateRef.current)
      const after = removeAgentById(before, agent.id)
      commitAgents(after)
      const selectionAfter = nextSelectionAfterListChange(before, after, selectionBefore, tabBefore)
      if (selectionAfter !== selectionBefore) {
        commitSelection(selectionAfter)
        setDetail(null)
      }
      try {
        await request(path, {method: 'DELETE'})
        clearPreview('commit', agent.id)
        clearPreview('accept', agent.id)
        clearOneClickPrState(agent.id)
        timelines.delete(agent.id)
        setNotice(noticeText || '主 Agent 会话已删除。')
      } catch (problem) {
        invalidateAgentListRequests(listGateRef.current)
        commitAgents(restoreAgentAt(agentsRef.current, index, previous))
        restoreSelectionAfterFailure({
          selectionRevision,
          tabBefore,
          selectionAfter,
          selectionBefore,
        })
        setError(problem.message || String(problem))
      } finally {
        invalidateAgentListRequests(listGateRef.current)
        pendingAgentActionsRef.current.delete(agent.id)
        setAgentAction(agent.id, '')
      }
    }

    async function deleteAgent(agent) {
      if (blockOneClickConflict(agent?.id)) return
      const confirmed = await confirm({
        title: '永久删除主 Agent 会话',
        message: `永久删除“${agent.requirement_title}”的主 Agent 会话？

`
          + '会删除全部消息、子任务记录和会话配置，无法恢复。'
          + '不会删除需求、分支、Worktree 或其中的文件，之后也不会自动恢复这条会话。',
        confirmLabel: '永久删除',
        cancelLabel: '取消',
        danger: true,
      })
      if (!confirmed) return
      await removeAgentRecord(
        agent,
        false,
        `已永久删除“${agent.requirement_title}”的主 Agent 会话。`,
      )
    }

    async function clearAgentWorkspace(agent) {
      if (!isCompletedWorkspace(agent) || cleaning) return
      if (blockOneClickConflict(agent.id)) return
      if (selectedRef.current === agent.id) {
        await releaseWorkspace(agent)
        return
      }
      setCleaning(true)
      setError('')
      try {
        const removed = await cleanupWorkspaceWithConfirmation(
          token => request(`/main-agents/${encodeURIComponent(agent.id)}/workspace`, {
            method: 'DELETE',
            body: JSON.stringify({
              worktree_path: agent.worktree_path,
              branch: agent.branch,
              confirmation_token: token,
            }),
          }),
        )
        if (!removed) return
        setNotice(`已清除“${agent.requirement_title}”的工作树，分支已保留。`)
        await loadAgents(selectedId, true)
      } catch (problem) {
        setError(problem.message || String(problem))
      } finally {
        setCleaning(false)
      }
    }

    async function clearAgentConversation(agent) {
      if (!isCompletedConversation(agent)) return
      await removeAgentRecord(
        agent,
        false,
        `已清除“${agent.requirement_title}”的对话。`,
        {
          action: 'clear',
          path: `/main-agents/${encodeURIComponent(agent.id)}/conversation`,
        },
      )
    }

    async function cleanupCompletedWorktrees() {
      const targets = agents.filter(isCompletedWorkspace)
      if (!targets.length || batchCleanup) return
      setBatchCleanup('worktrees')
      setError('')
      try {
        const items = targets.map(agent => ({
          agent_id: agent.id,
          worktree_path: agent.worktree_path,
          branch: agent.branch,
        }))
        let data = null
        for (let attempt = 0; attempt < 3; attempt += 1) {
          const preview = await request('/main-agents/cleanup/worktrees', {
            method: 'POST',
            body: JSON.stringify({dry_run: true, items}),
          })
          const previewItems = Array.isArray(preview?.items) ? preview.items : []
          const plan = workspaceBatchCleanupPlan(targets, previewItems)
          const confirmed = await confirm({
            title: '清除已完成工作树',
            message: plan.message,
            confirmLabel: plan.confirmLabel,
            cancelLabel: '取消',
            danger: true,
          })
          if (!confirmed) return
          try {
            data = await request('/main-agents/cleanup/worktrees', {
              method: 'POST',
              body: JSON.stringify({
                items: items.map(item => ({
                  ...item,
                  confirmation_token: plan.tokens[item.agent_id] || '',
                })),
              }),
            })
            break
          } catch (problem) {
            if (workspaceCleanupConfirmation(problem?.detail)
                && attempt < 2) continue
            throw problem
          }
        }
        if (!data) return
        const failed = (data?.items || []).filter(item => !item.ok)
        await loadAgents(selectedId, true)
        if (selectedId) await loadDetail(selectedId, true)
        setNotice(`已清除 ${data?.succeeded || 0} 个已完成工作树。`)
        if (failed.length) {
          setError(`${failed.length} 个工作树未清除：${failed[0].error || '未知原因'}`)
        }
      } catch (problem) {
        setError(problem.message || String(problem))
      } finally {
        setBatchCleanup('')
      }
    }

    async function cleanupCompletedConversations() {
      const targets = agents.filter(isCompletedConversation)
      if (!targets.length || batchCleanup) return
      const confirmed = await confirm({
        title: '清除已完成对话',
        message: `将清除 ${targets.length} 个已完成对话，对话记录不可恢复。\n\n确认一次清除全部目标吗？`,
        confirmLabel: '清除对话',
        cancelLabel: '取消',
        danger: true,
      })
      if (!confirmed) return
      setBatchCleanup('conversations')
      setError('')
      try {
        const data = await request('/main-agents/cleanup/conversations', {
          method: 'POST',
          body: JSON.stringify({
            items: targets.map(agent => ({agent_id: agent.id})),
          }),
        })
        const deletedIds = new Set(
          (data?.items || []).filter(item => item.ok).map(item => item.agent_id)
        )
        const failed = (data?.items || []).filter(item => !item.ok)
        for (const agentId of deletedIds) mainAgentCache.removeAgent(agentId)
        const selectedDeleted = deletedIds.has(selectedRef.current)
        if (selectedDeleted) setDetail(null)
        await loadAgents(selectedDeleted ? '' : selectedId, !selectedDeleted)
        setNotice(`已清除 ${data?.succeeded || 0} 个已完成对话。`)
        if (failed.length) {
          setError(`${failed.length} 个对话未清除：${failed[0].error || '未知原因'}`)
        }
      } catch (problem) {
        setError(problem.message || String(problem))
      } finally {
        setBatchCleanup('')
      }
    }

    async function cancelRun() {
      if (!selectedId || cancelling) return
      setCancelling(true)
      setError('')
      try {
        const result = await request(`/main-agents/${encodeURIComponent(selectedId)}/cancel`, {
          method: 'POST',
        })
        setNotice(result.cancelled ? '主 Agent 执行已取消。' : '已请求取消，正在等待执行器停止。')
        await Promise.all([loadDetail(selectedId, true), loadAgents(selectedId, true)])
      } catch (problem) {
        setError(problem.message || String(problem))
      } finally {
        setCancelling(false)
      }
    }

    const listSelected = agents.find(agent => agent.id === selectedId)
    const selected = mergeSelectedAgent(listSelected, detail?.id === selectedId ? detail : null)
    const selectedActivity = activityOf(selected)
    const busy = selectedActivity.busy
    const cancellingNow = cancelling || selectedActivity.cancelling
    const archived = Boolean(selected?.archived)
    const view = requestedView === 'collab'
      ? 'collab'
      : (selected && !selected.executor_kind && !archived ? 'setup' : requestedView)
    const viewSwitchItems = selected && (selected.executor_kind || archived)
      ? [
          {value: 'conversation', label: '对话'},
          {value: 'collab', label: '协作工作台'},
          {value: 'setup', label: '执行器设置'},
        ]
      : selected
        ? [
            {value: 'setup', label: '选择执行器'},
            {value: 'collab', label: '协作工作台'},
          ]
        : [
            {value: 'conversation', label: '对话'},
            {value: 'collab', label: '协作工作台'},
          ]
    const currentExecutor = executors[selected?.executor_kind]?.find(item => item.id === selected.executor_id)
    const sideChatAvailable = Boolean(
      selected
      && selected.executor_kind === 'cli'
      && currentExecutor?.available !== false
      && !selected.workspace_released
      && selected.workspace_exists !== false
      && !archived
    )
    const sideChatOpen = Boolean(
      selected && sideChatId === selected.id && !archived && view === 'conversation'
    )
    useEffect(() => {
      if (detail?.id === selectedId && !busy && (
        notice === '消息已发给主 Agent，正在后台执行。'
        || notice === '已请求取消，正在等待执行器停止。'
      )) {
        setNotice('')
      }
    }, [detail?.id, selectedId, busy, notice])
    useEffect(() => {
      if (!notice || notice === '消息已发给主 Agent，正在后台执行。' || notice === '已请求取消，正在等待执行器停止。') return
      const timer = setTimeout(() => setNotice(''), 4500)
      return () => clearTimeout(timer)
    }, [notice])
    const needsExecutor = !currentExecutor || currentExecutor.available === false
    const permissionModes = selected?.execution_modes || currentExecutor?.execution_modes || []
    const openSetup = () => {
      if (!executors.cli.length && onOpenAgentRules) onOpenAgentRules(selected.id)
      else changeView('setup')
    }
    const effortLevels = currentExecutor?.supports_reasoning_effort ? currentExecutor.reasoning_efforts || [] : []
    const draftEffort = drafts[selectedId]
    const turnEffort = draftEffort?.executorId === selected?.executor_id && effortLevels.includes(draftEffort?.effort)
      ? draftEffort.effort : ''
    const chatSettingsDisabled = busy || archived || sending || permissionBusy || Boolean(selectionBusy) || oneClickRunning
      || selected?.workspace_released || !selected?.executor_kind
    const requirementState = requirementStateOf(selected)
    const waitingForPr = Boolean(selected?.local_accepted_at)
      && !['ready', 'done'].includes(selected?.requirement_status)
    const archivedCount = agents.filter(agent => agent.archived).length
    const activeCount = agents.length - archivedCount
    const visibleAgents = sessionsForTab(agents, showArchived)
    const visibleAgentOrder = visibleAgents.map(agent => agent.id).join('\u0000')
    const completedWorkspaceTargets = agents.filter(isCompletedWorkspace)
    const completedConversationTargets = agents.filter(isCompletedConversation)
    React.useLayoutEffect(() => {
      const list = listRef.current
      if (!list) return
      const tab = showArchived ? 'archived' : 'active'
      list.scrollTop = clampListScroll(
        scrollByTabRef.current[tab],
        list.scrollHeight,
        list.clientHeight,
      )
    }, [showArchived, visibleAgentOrder])
    const packet = selected?.context_packet || {}
    const requirement = packet.requirement || {}
    const workspace = packet.workspace || {}
    const messages = selected?.messages || []
    const orderedMessages = useMemo(() => orderMessagesChronologically(messages), [messages])
    const pendingMessages = selected?.pending_messages || []
    const pendingQuestions = selected?.pending_questions || []
    const events = selected?.events || []
    const groupedMessages = groupLogMessages(orderedMessages, events)
    const lastUserMessageIndex = groupedMessages.findLastIndex(item => item.role === 'user')
    const liveSteer = busy && selected?.harness_type === 'codex_app_server'
    const currentTurn = orderedMessages.findLast(item => item.role === 'user')
    const latestEvent = events.findLast(item => item.turn_message_id === currentTurn?.id)
    const lastMessage = orderedMessages.at(-1)
    useEffect(() => {
      const el = conversation.current
      if (el && follow.current) el.scrollTop = el.scrollHeight
    }, [selectedId, view, lastMessage?.id, pendingMessages.at(-1)?.id, pendingQuestions.at(-1)?.id])
    const tasks = Array.isArray(packet.tasks) ? packet.tasks : []
    const taskStates = packet.task_states && typeof packet.task_states === 'object'
      ? packet.task_states
      : {}
    const taskIndex = indexSubtaskTasks(tasks, taskStates)
    const rosterTasks = Object.keys(taskStates).length
      ? Object.keys(taskStates).map(id => taskIndex.get(id)).filter(Boolean)
      : tasks
    const [treeOpen, setTreeOpen] = useState(true)
    const [rosterOpen,setRosterOpen] = useState(false)
    const trace = view === 'conversation' && taskIndex.get(traceId)
    function openThread(id) {
      setTreeOpen(true)
      setTraceId(id)
      setRosterOpen(false)
      changeView('conversation')
    }
    const activeTasks = rosterTasks.filter(task => ['running', 'queued'].includes(task.status))
    const sessionHead = h('header', {className:'ma-session-head'},
      selected
        ? h('div', {className:'ma-session-title'},
            h('h2', {title:selected.requirement_title},selected.requirement_title),
            h('div', {className:'ma-session-meta'},h(StatusBadge, {agent:selected,archived}),
              h('span', {title:selected.worktree_path}, selected.branch),
              selected.executor_kind && h('span', {title:executorSummary(selected)}, executorSummary(selected))))
        : h('div', {className:'ma-session-title'},
            h('h2', null, '协作工作台'),
            h('div', {className:'ma-session-meta'}, h('span', null, '查看全部主 Agent 的协作关系'))),
      h('div', {className:'ma-session-tools'},
        selected && !archived && h('button', {
          type: 'button', className: 'ma-icon-btn ma-side-chat-toggle', 'aria-label': '侧边聊天',
          'aria-controls': 'main-agent-side-chat',
          'aria-pressed': sideChatOpen,
          'aria-hidden': view === 'conversation' ? undefined : true,
          tabIndex: view === 'conversation' ? 0 : -1,
          style: {visibility: view === 'conversation' ? 'visible' : 'hidden'},
          disabled: view !== 'conversation' || !sideChatAvailable,
          title: sideChatAvailable
            ? '在主对话右侧打开或收起侧边聊天'
            : '侧边聊天需要可用且绑定工作树的 CLI 主 Agent',
          onClick: () => setSideChatId(current => current === selected.id ? '' : selected.id),
        }, Icon(CHAT_ICON)),
        selected?.workspace_exists && h(Button, {
          type: 'button', size: 'sm', variant: 'outline', className: 'ma-worktree-btn',
          title: `在文件资源管理器中打开工作树：${selected.worktree_path}`,
          'aria-label': `打开工作树资源管理器：${selected.worktree_path}`,
          onClick: () => openDeliverable({path: selected.worktree_path}, 'reveal'),
        }, Icon(FOLDER_ICON, 15), h('span', null, '打开资源管理器')),
        selected && h('details', {className: 'ma-head-more', ref: headMoreRef},
          h('summary', {'aria-label': '更多操作', title: '更多操作'}, Icon(MORE_ICON)),
          h('div', {className: 'ma-head-more-menu'},
            h(Button, {type: 'button', size: 'sm', disabled: oneClickRunning, onClick: () => toggleRebind()}, rebindOpen ? '收起换绑' : '换绑 Worktree'),
            h(Button, {type: 'button', size: 'sm', variant: 'outline', disabled: deleteBusy, onClick: () => deleteSession(false)}, '删除会话'))),
        h(SegmentedControl, {
          key: viewSwitchItems.map(item => item.value).join('|'),
          className:'ma-view-switch',size:'md',
          items: viewSwitchItems,
          value:view,onValueChange:changeView,'aria-label':'主 Agent 页面',
        })))

    return h('section', {className: `ma-page ma-view-${view}${sideChatOpen ? ' ma-side-chat-open' : ''}`},
      h('aside', {className: 'ma-roster' + (rosterOpen ? ' expanded' : '')},
        h('div', {className: 'ma-roster-head'},
          h('div', {className: 'ma-roster-heading'},
            h('h1', null, '主 Agent'),
            h('p', null, `${showArchived ? archivedCount : activeCount} 个${showArchived ? '已归档会话' : '会话'}${activitySummary ? ` · ${activitySummary}` : ''}`)),
          h('div', {className: 'ma-roster-head-tools'},
            h('details', {className: 'ma-roster-more', ref: rosterMoreRef},
              h('summary', {'aria-label': '批量清理', title: '批量清理已完成的工作树与对话'}, Icon(TRASH_ICON)),
              h('div', {className: 'ma-head-more-menu'},
                h('button', {
                  type: 'button',
                  className: 'ma-menu-item',
                  disabled: Boolean(batchCleanup) || !completedWorkspaceTargets.length,
                  onClick: cleanupCompletedWorktrees,
                }, batchCleanup === 'worktrees' ? '清除工作树中…' : `一键清除已完成工作树（${completedWorkspaceTargets.length}）`),
                h('button', {
                  type: 'button',
                  className: 'ma-menu-item',
                  disabled: Boolean(batchCleanup) || !completedConversationTargets.length,
                  onClick: cleanupCompletedConversations,
                }, batchCleanup === 'conversations' ? '清除对话中…' : `一键清除已完成对话（${completedConversationTargets.length}）`)))),
          h('button',{className:'ma-show-roster',type:'button','aria-expanded':rosterOpen,
            onClick:()=>setRosterOpen(open=>!open)},rosterOpen ? '收起列表' : '切换会话')),
        SegmentedControl
          ? h(SegmentedControl, {
              className: 'ma-roster-segmented',
              size: 'md',
              'aria-label': '主 Agent 会话范围',
              value: showArchived ? 'archived' : 'active',
              onValueChange: value => switchArchiveView(value === 'archived'),
              items: [
                {value: 'active', label: `会话 ${activeCount}`},
                {value: 'archived', label: `已归档 ${archivedCount}`},
              ],
            })
          : h('div', {className: 'ma-roster-tabs', role: 'tablist', 'aria-label': '主 Agent 会话范围'},
              h('button', {
                type: 'button',
                role: 'tab',
                className: showArchived ? '' : 'active',
                'aria-selected': !showArchived,
                onClick: () => switchArchiveView(false),
              }, '会话 ', h('span', null, activeCount)),
              h('button', {
                type: 'button',
                role: 'tab',
                className: showArchived ? 'active' : '',
                'aria-selected': showArchived,
                onClick: () => switchArchiveView(true),
              }, '已归档 ', h('span', null, archivedCount))),
        h('div', {
          className: 'ma-agent-list',
          role: 'list',
          ref: listRef,
          onScroll: rememberListScroll,
        },
          loading
            ? h('div', {className: 'ma-empty'}, '正在读取主 Agent…')
            : visibleAgents.length
              ? visibleAgents.map(agent => h('div', {key: agent.id, style: {flexShrink: 0}},
                h(AgentListItem, {
                  agent,
                  statusAgent: agent.id === selectedId ? selected : agent,
                  active: agent.id === selectedId,
                  archived: showArchived,
                  preview: previewPromptFor(agent.id),
                  clearing: cleaning || Boolean(batchCleanup),
                  actionBusy: agentActions[agent.id] || '',
                  onSelect: selectAgent,
                  onArchive: archiveAgent,
                  onRestore: restoreAgent,
                  onDelete: deleteAgent,
                  onClearWorkspace: clearAgentWorkspace,
                  onClearConversation: clearAgentConversation,
                }),
                agent.id === selectedId && rosterTasks.length > 0 && h('div', {className: 'ma-child-tree'},
                  h('button', {type: 'button', 'aria-expanded': treeOpen, onClick: () => setTreeOpen(open => !open)},
                    treeOpen ? '⌄ ' : '› ', '子 Agent · ', rosterTasks.length,
                    activeTasks.length > 0 && ' · ' + activeTasks.length + ' 执行中'),
                  h(JellyCollapse, {open: treeOpen},
                    rosterTasks.slice().reverse().map(task =>
                      h('button', {type: 'button', key: task.id, className: 'ma-child-link',
                        'aria-current': trace?.id === task.id ? 'true' : undefined,
                        onClick: () => openThread(task.id), title: task.title},
                        h('span', null, task.title),
                        h('span', {className: 'ma-subtask-type', title: subtaskTypeLabel(task)}, subtaskTypeLabel(task)),
                        h(StatusBadge, {agent: task})))))))
              : h('div', {className: 'ma-empty'},
                  showArchived ? '暂无已归档会话' : '暂无会话'))),

      (selected || view === 'collab') && sessionHead,

      trace && h(TaskTrace, {
        key: trace.id,
        task: trace,
        messages,
        agentId: selected.id,
        close: () => setTraceId(''),
        onPreview: openImageGallery,
      }),
      h('main', {className: 'ma-workspace', hidden: Boolean(trace)},
        view === 'collab'
          ? h(React.Fragment, null,
              h(CollabWorkbenchView, {
                currentAgentId: selectedId,
                onOpenMainAgent: (agentId, configured = true) => {
                  if (agentId) {
                    selectionVersionRef.current += 1
                    commitSelection(String(agentId))
                  }
                  setTraceId('')
                  changeView(configured ? 'conversation' : 'setup')
                },
                onOpenSubAgent: (agentId, taskId) => {
                  if (!agentId || !taskId) return
                  const sameAgent = String(selectedRef.current || '') === String(agentId)
                  if (!sameAgent) pendingTraceRef.current = String(taskId)
                  selectionVersionRef.current += 1
                  if (!sameAgent) commitSelection(String(agentId))
                  setTraceId(String(taskId))
                  setTreeOpen(true)
                  changeView('conversation')
                },
                onOpenConflictSession,
                onOpenKanban,
                onOpenGit,
                onBackToConversation: () => changeView('conversation'),
              }))
          : h(React.Fragment, null,
        error && h('div', {className: 'ma-notice error', role: 'alert'},
          h('span', null, error),
          h('button', {type: 'button', onClick: () => setError('')}, '×')),
        notice && h('div', {className: 'ma-notice success', role: 'status'},
          h('span', null, notice),
          h('button', {type: 'button', onClick: () => setNotice('')}, '×')),
        archived && selected && h('div', {className: 'ma-archived-banner', role: 'status'},
          h('strong', null, '此会话已归档'),
          h('span', null, '历史消息仍可查看；恢复后才能继续发送消息或切换执行器。')),
        !selected
          ? h('div', {className: 'ma-welcome'},
              h('div', {className:'ma-welcome-mark', 'aria-hidden':true}, h('svg',{width:28,height:28,viewBox:'0 0 24 24',stroke:'currentColor',
                strokeWidth:1.6,fill:'none',strokeLinejoin:'round'},h('path',{d:'M3 4h18v13H9l-6 4z M7 9h10 M7 13h6'}))),
              h('h2', null, loading ? '正在读取会话…' : showArchived ? '暂无归档会话' : '从一条需求开始'),
              !loading && h(React.Fragment,null,
                h('p', null, showArchived
                  ? '归档后的会话会显示在这里，可恢复或永久删除。'
                  : '在看板领取需求，即可选择执行器并发送任务。'),
                h('div', {className: 'ma-welcome-actions'},
                  !showArchived && onOpenKanban && h(Button, {type:'button',variant:'filled',onClick:onOpenKanban}, '打开需求看板'),
                  h(Button, {type:'button',variant:'outline',onClick:()=>changeView('collab')}, '打开协作工作台'))))
          : h(React.Fragment, null,
              selected.can_cleanup && h('section', {className: 'ma-panel ma-release'},
                h('div', null, h('strong', null, '已完成工作树'),
                  h('p', null, '清除后移除目录及 Git 工作树登记，删除全部本地内容，保留 Git 分支。')),
                cleaning && cleanupJob?.status === 'running'
                  ? h('div', null,
                      h('p', {role: 'status'},
                        cleanupJob.cancelable
                          ? `正在${cleanupJob.phase_label || '检查工作树'}… 尚未开始物理删除，可点击“取消”终止清理任务。`
                          : `正在${cleanupJob.phase_label || '删除工作树'}… 已进入物理删除阶段，暂不可中断，可先查看其他内容。`),
                      h('div', {className: 'ma-head-actions'},
                        cleanupJob.cancelable && h(Button, {
                          size: 'sm',
                          disabled: cancellingCleanup,
                          onClick: cancelCleanup,
                        }, cancellingCleanup ? '取消中…' : '取消清理'),
                        h(Button, {size: 'sm', disabled: true}, `${cleanupJob.phase_label || '清理中'}…`)))
                  : h(Button, {
                      size: 'sm',
                      variant: 'outline',
                      disabled: busy || cleaning || oneClickRunning,
                      onClick: () => releaseWorkspace(selected),
                    }, '清除工作树')),
              selected.workspace_released && h('div', {className: 'ma-notice success'}, '工作树已清理，分支与会话记录已保留。'),
              selected.workspace_released && selected.can_clear_conversation && h('section', {className: 'ma-panel ma-release'},
                h('div', null, h('strong', null, '已完成对话'),
                  h('p', null, '工作树已删除，清除后不可恢复。')),
                h(Button, {
                  size: 'sm',
                  variant: 'outline',
                  disabled: busy || deleteBusy || oneClickRunning,
                  onClick: () => clearAgentConversation(selected),
                }, agentActions[selected.id] === 'clear' ? '清除中…' : '清除对话')),
              !selected.workspace_released && selected.workspace_exists === false && h('div', {className: 'ma-workspace-missing', role: 'alert'},
                h('div', null,
                  h('strong', null, '绑定 Worktree 已不存在')),
                h('div', {className: 'ma-missing-actions'},
                  h(Button, {type: 'button', size: 'sm', disabled: oneClickRunning, onClick: () => toggleRebind(true)}, '换绑 Worktree'),
                  h(Button, {type: 'button', size: 'sm', variant: 'outline', disabled: deleteBusy, onClick: () => deleteSession(false)}, '删除会话'),
                  h(Button, {type: 'button', size: 'sm', variant: 'outline', disabled: deleteBusy, onClick: () => deleteSession(true)}, '删除并退回需求池'))),
              h(JellyCollapse, {open: rebindOpen},
                h('section', {className: 'ma-panel ma-rebind-panel'},
                h('div', {className: 'ma-panel-head'},
                  h('div', null,
                    h('span', {className: 'ma-panel-index'}, 'WB'),
                    h('h3', null, '换绑 Worktree'),
                    h('p', null, '选择可用 Worktree 或输入路径')),
                  h(Button, {type: 'button', size: 'sm', onClick: () => toggleRebind(false)}, '关闭')),
                rebindLoading && h('div', {className: 'ma-loading'}, '正在读取仓库内可用 Worktree…'),
                !rebindLoading && rebindData && h('div', {className: 'ma-rebind-content'},
                  h('div', {className: 'ma-rebind-list'},
                    (rebindData.items || []).length
                      ? (rebindData.items || []).map(item => h('div', {
                          key: item.worktree_path,
                          className: `ma-rebind-item${item.is_current ? ' current' : ''}${item.occupied_by_other ? ' occupied' : ''}${!item.exists ? ' missing' : ''}`,
                        },
                          h('div', {className: 'ma-rebind-info'},
                            h('strong', null, leafName(item.worktree_path)),
                            h('code', null, item.worktree_path),
                            h('div', {className: 'ma-rebind-tags'},
                              h('span', null, item.branch || 'detached'),
                              item.is_current && h('span', {className: 'ma-tag current'}, '当前会话'),
                              item.occupied_by_other && h('span', {className: 'ma-tag occupied'}, '已被其他会话占用'),
                              !item.exists && h('span', {className: 'ma-tag missing'}, '目录不存在'))),
                          h('div', {className: 'ma-rebind-action'},
                            h(Button, {
                              type: 'button',
                              size: 'sm',
                              variant: item.is_current ? 'outline' : 'filled',
                              disabled: rebindBusy || oneClickRunning || item.is_current || item.occupied_by_other || !item.exists,
                              onClick: () => executeRebind(item.worktree_path, item.branch),
                            }, item.is_current ? '当前绑定' : '选用此 Worktree'))))
                      : h('div', {className: 'ma-card-empty'}, '当前仓库没有发现其他可用 Worktree。')),
                  h('div', {className: 'ma-rebind-manual'},
                    h('label', null, '或手动输入 Worktree 完整路径：'),
                    h('div', {className: 'ma-rebind-manual-row'},
                      h('input', {
                        type: 'text',
                        value: rebindPath,
                        placeholder: '例如 C:\\projects\\my-worktree 或 /path/to/worktree',
                        disabled: rebindBusy || oneClickRunning,
                        onChange: e => setRebindPath(e.target.value),
                      }),
                      h(Button, {
                        type: 'button',
                        disabled: rebindBusy || oneClickRunning || !rebindPath.trim(),
                        onClick: () => executeRebind(rebindPath.trim()),
                      }, rebindBusy ? '换绑中…' : '确认换绑')))))),
              detailLoading && !detail && h('div', {className:'ma-loading'}, '正在读取会话…'),
              h('details', {key:'info-'+selected.id,className:'ma-session-info'},
                h('summary', null,
                  h('strong', {className: 'ma-session-info-title'}, '需求与工作区'),
                  h('span', null, requirement.detail || leafName(selected.worktree_path))),
                h('div', {className: 'ma-session-info-body'},
                  h('div', {className: 'ma-context-grid'},
                    h('article', {className: 'ma-context-card'},
                      h('span', null, '需求'),
                      h('strong', null, requirement.title || selected.requirement_title),
                      h('p', null, requirement.detail || '以需求卡片中的说明和验收条件为准。'),
                      h('div', {className: 'ma-context-tags'},
                        h('span', null, requirement.priority || 'medium'),
                        selected.requirement_id && h('span', {className: 'ma-context-id', title: '需求 ID: ' + selected.requirement_id}, '#' + selected.requirement_id.slice(0, 8)),
                        ...(requirement.tags || []).slice(0, 4).map(tag => h('span', {key: tag}, tag)))),
                    h('article', {className: 'ma-context-card'},
                      h('span', null, '工作区'),
                      h('strong', null, leafName(workspace.worktree_path || selected.worktree_path)),
                      h('code', null, workspace.worktree_path || selected.worktree_path),
                      h('p', {className: 'ma-context-branch'},
                        h('span', null, '分支 ', workspace.branch || selected.branch),
                        selected.base_commit && h('span', {className: 'ma-context-base', title: '基准提交: ' + selected.base_commit}, '基准 ' + selected.base_commit.slice(0, 8)))),
                    h('article', {className: 'ma-context-card'},
                      h('span', null, '协调边界'),
                      h('strong', null, '主 Agent 协调'),
                      h('p', null, '按路由派发子任务，未经授权不提交或推送。'),
                      h('p', {className: 'ma-context-branch'}, '已注入 ',
                        executors.cli.length, ' 个执行器能力'))),

                  h('section', {className: 'ma-runtime-strip', 'aria-label': '需求与 CLI 会话状态'},
                    h('div', {className: 'ma-runtime-cell'},
                      h('span', null, '需求状态'),
                      h('strong', {className: `ma-run-state ${requirementState.tone}`},
                        requirementState.label)),
                    h('div', {className: 'ma-runtime-cell wide'},
                      h('span', null, '执行方式'),
                      h('strong', null, harnessLabel(selected))),
                    h('div', {className: 'ma-runtime-cell'},
                      h('span', null, '会话权限'),
                      h('strong', null, selected.executor_kind ? modeLabel(selected) : '待选择执行器')),
                    h('div', {className: 'ma-runtime-cell'},
                      h('span', null, '本次运行'),
                      h('strong', {className: `ma-run-state ${runStatusOf(selected).tone}`},
                        runStatusOf(selected).label)),
                    h('div', {className: 'ma-runtime-cell wide'},
                      h('span', null, '外部会话 ID'),
                      selected.external_session_id
                        ? h('code', {title: selected.external_session_id}, selected.external_session_id)
                        : h('em', null, '下一条消息将创建或确认外部会话'))))),
              view === 'setup' && h(SessionSetup, {
                key:selected.id, agent:selected,executors,disabled:busy || archived,saving:selectionBusy,
                onChoose:chooseExecutor,onBack:()=>changeView('conversation'),
                onRules:onOpenAgentRules && (()=>onOpenAgentRules(selected.id)),
                onRefreshModels:refreshExecutorModels,
                refreshingCliId,
              }),
              view === 'conversation' && h('div', {className: 'ma-conversation-stage'},
                h('section', {className: 'ma-panel ma-chat-panel'},
                selected.local_accepted_at && h('div', {className: 'ma-accept-notice'},
                  h('span', null, waitingForPr
                    ? '已 Commit 本地改动；可继续 Commit 补充提交，或点击 PR 进入待合并'
                    : selected.requirement_status === 'ready'
                      ? 'PR 已提交，需求已进入待合并'
                      : '已 Commit 本地改动'),
                  h('div', {className: 'ma-accept-notice-actions'},
                    h(Button, {type:'button', size:'sm', onClick: () => onOpenKanban?.()}, '前往需求看板'))),
                h('div', {className: 'ma-messages', ref: conversation, onScroll: e => {
                  const el = e.currentTarget
                  follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40
                }},
                  (selected.before || selected.before_event) ? h('button', {
                    type:'button', onClick:loadEarlier, disabled:paging, style:{flex:'none'},
                  }, paging ? '正在读取…' : '加载更早记录') : null,
                  !orderedMessages.length && h('div', {className: 'ma-ready-card'},
                    h('span', {className: 'ma-ready-icon'}, '✓'),
                    h('div', null,
                      h('strong', null, archived ? '没有历史消息' : '准备就绪'),
                      !archived && h('p', null, '已载入需求与工作区。输入第一条消息开始任务。'))),
                  groupedMessages.map((item, messageIndex, rows) => {
                    const render = message => {
                      if (message.subtask) {
                        const subtask = message.subtask
                        const task = subtask.taskId
                          ? taskIndex.get(subtask.taskId)
                          : null
                        return h(SubtaskStatusEvent, {
                          key: message.id,
                          message: subtask.latest,
                          task,
                          events: message.events || [],
                          onOpen: openThread,
                        })
                      }
                    if (message.events || message.entries) {
                      return h(ActivityGroup, {
                        key: message.id,
                        events: message.events || [],
                        messages: message.entries || [],
                        agentId: selectedId,
                        onPreview: openImageGallery,
                      })
                    }
                    const event = message.metadata?.event || ''
                    if (event === 'route') return h(RouteMessage, {key: message.id, message})
                    if (event === 'local_accepted') {
                      return h('article', {key:message.id, className:'ma-accepted-card'},
                        h('div', {className:'ma-accepted-card-head'},
                          h('strong', null, '✓ 本地确认已完成，等待 PR'),
                          h('span', null, formatTime(message.created))))
                    }
                    if (event === 'committed') {
                      const meta = message.metadata || {}
                      const commit = meta.commit || {}
                      return h('article', {key:message.id, className:'ma-accepted-card'},
                        h('div', {className:'ma-accepted-card-head'},
                          h('strong', null, `✓ Commit ${commit.short || ''} 已完成`),
                          h('span', null, formatTime(message.created))),
                        commit.subject && h('div', {className:'ma-accepted-pr'}, h('span', null, commit.subject)))
                    }
                    if (event === 'accepted') {
                      const meta = message.metadata || {}
                      const prNumber = meta.pr_number ?? meta.pr?.number
                      const prTitle = meta.pr_title || meta.pr?.title
                      const prUrl = meta.pr_url || meta.pr?.html_url || meta.pr?.url
                      return h('article', {key:message.id, className:'ma-accepted-card'},
                        h('div', {className:'ma-accepted-card-head'}, h('strong', null, '✓ PR 已提交，需求已进入待合并'), h('span', null, formatTime(message.created))),
                        (prNumber || prTitle) && h('div', {className:'ma-accepted-pr'}, prNumber && h('strong', null, `PR #${prNumber}`), prTitle && (prUrl ? h('a', {href:prUrl, target:'_blank', rel:'noreferrer'}, prTitle) : h('span', null, prTitle))))
                    }
                    if (['cancelled', 'run_error'].includes(event)) {
                      const deliverables = message.metadata?.deliverables || []
                      return h(React.Fragment, {key: message.id},
                        h(ToolEventMessage, {message, agentId: selectedId}),
                        deliverables.length > 0 && h(DeliverablesCard, {
                          items: deliverables,
                          onOpen: item => openDeliverable(item, 'open'),
                          onContextMenu: openDeliverableMenu,
                        }))
                    }
                    const deliverables = message.metadata?.deliverables || []
                    const messageImages = collectImages({messages: [message], agentId: selectedId})
                    const imageAttachments = (message.metadata?.attachments || []).filter(att => att.kind === 'image')
                    const galleryImages = messageImages.length > 0 ? messageImages : imageAttachments.map((att, index) => ({
                      key: att.id || `attachment-${index}`,
                      url: attachmentContentUrl(selectedId, att.id),
                      attachmentId: att.id || '',
                      filename: att.filename || '',
                      mime: att.mime_type || att.mime || '',
                      title: att.filename || '',
                      order: index,
                    }))
                    return h('article', {
                      key: message.id,
                      className: `ma-message ma-message-${message.role}`,
                    },
                      h('div', {className: 'ma-message-head'},
                        h('strong', null,
                          event === 'followup_cancelled' ? '已取消发送'
                            : message.role === 'user' ? '你'
                            : message.role === 'assistant' ? '主 Agent'
                              : message.role === 'tool' ? '工具' : '系统'),
                        h('span', null, formatTime(message.created))),
                      message.role === 'assistant'
                        ? h(React.Fragment, null,
                            h(MainReply, {message, messages: orderedMessages}),
                            h(AsyncQuestionChoices, {
                              questions: message.metadata?.questions,
                              disabled: archived || selected.workspace_released,
                              busy: Boolean(quickReplyBusy),
                              interactive: messageIndex > lastUserMessageIndex && !archived,
                              onChoose: sendQuickReply,
                            }),
                            deliverables.length > 0 && h(DeliverablesCard, {
                              items: deliverables,
                              onOpen: item => openDeliverable(item, 'open'),
                              onContextMenu: openDeliverableMenu,
                            }))
                        : h('div', {className: 'ma-message-body'}, message.content),
                      Array.isArray(message.metadata?.attachments) && message.metadata.attachments.length > 0 && h('div', {className: 'ma-msg-atts'},
                        message.metadata.attachments.map(att => {
                          const url = attachmentContentUrl(selectedId, att.id)
                          if (att.kind === 'image') {
                            const imageIndex = Math.max(0, galleryImages.findIndex(image =>
                              image.attachmentId === att.id || image.url === url
                            ))
                            return h('button', {
                              key: att.id,
                              type: 'button',
                              className: 'ma-msg-att-img',
                              title: `点击查看大图 · ${att.filename}`,
                              onClick: () => openImageGallery(galleryImages, imageIndex),
                            },
                              h(AuthorizedImage, {url, alt: att.filename, className: 'ma-msg-att-img-el'}),
                              h('span', {className: 'ma-msg-att-img-name'}, att.filename))
                          }
                          return h('button', {
                            key: att.id,
                            type: 'button',
                            className: 'ma-msg-att-doc',
                            title: `下载 ${att.filename}`,
                            onClick: () => downloadAuthorizedAttachment(url, att.filename).catch(err => setError(err.message || '下载附件失败')),
                          },
                            h('span', {className: `ma-att-badge ma-att-badge-${att.kind || 'text'}`}, attachmentBadge(att)),
                            h('div', {className: 'ma-msg-att-doc-info'},
                              h('strong', null, att.filename),
                              h('small', null, att.parse_status === 'failed' ? `解析失败：${att.error || '未知错误'}` : attachmentSummaryText(att))))
                        })))
                    }
                    return messageIndex < rows.length - 15
                      ? h(VirtualRow, {key: item.id, item, render})
                      : render(item)
                  }),
                  pendingQuestions.map(request => h(UserInputRequestCard, {
                    key: request.id || request.prompt_id,
                    request,
                    disabled: archived || selected.workspace_released || Boolean(answeringQuestion),
                    onAnswer: answerUserInput,
                  })),
                ),
                h('form', {
                  className: `ma-composer${dragActive ? ' ma-composer-drag' : ''}`,
                  onSubmit: event => {
                    event.preventDefault()
                    sendMessage('steer')
                  },
                  onDragEnter: event => {
                    if (cancellingNow || archived || selected.workspace_released || !selected.executor_kind) return
                    event.preventDefault()
                    setDragActive(true)
                  },
                  onDragOver: event => {
                    if (cancellingNow || archived || selected.workspace_released || !selected.executor_kind) return
                    event.preventDefault()
                    if (!dragActive) setDragActive(true)
                  },
                  onDragLeave: event => {
                    if (event.currentTarget.contains(event.relatedTarget)) return
                    setDragActive(false)
                  },
                  onDrop: event => {
                    event.preventDefault()
                    setDragActive(false)
                    if (cancellingNow || archived || selected.workspace_released || !selected.executor_kind) return
                    if (event.dataTransfer?.files?.length) {
                      uploadFiles(event.dataTransfer.files)
                    }
                  },
                },
                  dragActive && h('div', {className: 'ma-drop-hint'}, '松开以上传附件（支持图片、PDF、DOCX、PPTX、XLSX、TXT 等）'),
                  pendingMessages.length > 0 && h('details', {className: 'ma-pending'},
                    h('summary', null, pendingSummaryLabel(pendingMessages, busy, liveSteer)),
                    h('ol', {className: 'ma-pending-list'}, pendingMessages.map(message => h('li', {
                      key: message.id,
                      className: 'ma-pending-item',
                    },
                      h('span', {className: 'ma-pending-text'},
                        message.delivery === 'queue' && h('em', {className: 'ma-pending-tag'}, '排队'),
                        message.content || '仅附件消息'),
                      message.delivery === 'queue' && h('button', {
                        type: 'button',
                        className: 'ma-pending-cancel',
                        disabled: Boolean(cancellingPendingId) || archived || selected.workspace_released,
                        'aria-label': '撤销这条排队消息',
                        onClick: event => {
                          event.preventDefault()
                          event.stopPropagation()
                          cancelPendingMessage(message)
                        },
                      }, cancellingPendingId === message.id ? '撤销中…' : '撤销'))))),
                  busy && h('div', {className: 'ma-thinking ma-live', role: 'status'},
                    h('i', null), h('i', null), h('i', null),
                    h('span', null, selectedActivity.cancelling ? '正在取消执行'
                      : selectedActivity.key === 'queued' ? '已进入执行队列'
                      : latestEvent ? (latestEvent.actor === 'sub_agent' ? '子 Agent · ' : '主 Agent · ') + describeActivity(latestEvent)
                      : lastMessage?.metadata?.event === 'command_call'
                        ? describeActivity({data: lastMessage.metadata}) : '主 Agent 正在处理任务')),
                  attachmentError && h('div', {className: 'ma-att-error', role: 'alert'},
                    h('span', null, attachmentError),
                    h('button', {type: 'button', className: 'ma-att-error-close', 'aria-label': '关闭提示', onClick: () => setAttachmentError('')}, '×')),
                  draftAttachments.length > 0 && h('div', {className: 'ma-att-strip', 'aria-label': '待发送附件'},
                    draftAttachments.map(att => {
                      const remoteImgUrl = att.kind === 'image' && !att._uploading
                        ? attachmentContentUrl(selectedId, att.id)
                        : ''
                      const statusText = att._uploading ? '上传中…'
                        : att.parse_status === 'failed' ? '解析失败'
                        : attachmentSummaryText(att)
                      return h('div', {
                        key: att.id,
                        className: `ma-att-chip${att._uploading ? ' uploading' : ''}${att.parse_status === 'failed' ? ' failed' : ''}`,
                        title: att.parse_status === 'failed' ? (att.error || att.filename) : att.filename,
                      },
                        att.kind === 'image'
                          ? h(AuthorizedImage, {url: remoteImgUrl, localUrl: att._localUrl || '', alt: att.filename, className: 'ma-att-thumb'})
                          : h('span', {className: `ma-att-badge ma-att-badge-${att.kind || 'text'}`}, attachmentBadge(att)),
                        h('div', {className: 'ma-att-meta'},
                          h('span', {className: 'ma-att-name'}, att.filename),
                          h('small', {className: 'ma-att-sub'}, statusText)),
                        h('button', {
                          type: 'button',
                          className: 'ma-att-remove',
                          'aria-label': `移除 ${att.filename}`,
                          onClick: () => removeDraftAttachment(att),
                        }, '×'))
                    })),
                  h('input', {
                    ref: fileInputRef,
                    type: 'file',
                    multiple: true,
                    accept: ATTACHMENT_ACCEPT,
                    className: 'ma-file-input-hidden',
                    onChange: event => {
                      if (event.target.files?.length) uploadFiles(event.target.files)
                      event.target.value = ''
                    },
                  }),
                  h('textarea', {
                    value: draft,
                    rows: 2,
                    maxLength: 12000,
                    disabled: archived || selected.workspace_released || !selected.executor_kind,
                    onChange: event => setDraftText(selectedId, event.target.value),
                    onPaste: event => {
                      const items = Array.from(event.clipboardData?.items || [])
                      const imageFiles = items
                        .filter(item => item.kind === 'file' && item.type.startsWith('image/'))
                        .map(item => item.getAsFile())
                        .filter(Boolean)
                      if (imageFiles.length > 0) {
                        event.preventDefault()
                        uploadFiles(imageFiles)
                      }
                    },
                    onKeyDown: event => {
                      const sendMode = composerSendMode(event)
                      if (sendMode) {
                        event.preventDefault()
                        sendMessage(sendMode)
                        return
                      }
                      if (shouldFillSuggestedPrompt(event, draft, busy)) {
                        event.preventDefault()
                        setDraftText(selectedId, DEFAULT_MAIN_AGENT_PROMPT)
                      }
                    },
                    placeholder: archived
                      ? '此会话已归档，请先恢复后再发送消息…'
                      : !selected.executor_kind
                        ? '请先选择 CLI 执行器…'
                        : oneClickRunning
                          ? '一键 PR 正在后台执行，完成后可继续发送消息…'
                        : previewSubmitting
                          ? '正在后台提交 Commit/PR，完成后可继续发送消息…'
                        : busy
                          ? liveSteer
                            ? '输入补充消息，将直接接入当前主对话…'
                            : '输入补充消息，当前执行结束后按顺序处理…'
                          : DEFAULT_MAIN_AGENT_PROMPT,
                    'aria-label': '给主 Agent 发送消息',
                  }),
                  selected.executor_kind && h('div', {className: 'ma-composer-settings'},
                    h('div', null,
                      h('span', null, '本轮思考强度'),
                      needsExecutor || !effortLevels.length ? h(Button, {
                        type:'button', size:'sm', variant:'outline', disabled:archived || busy,
                        onClick:openSetup, title:'配置支持思考强度的 CLI 执行器',
                      }, needsExecutor ? '配置执行器 ↗' : '当前不支持 · 更换 ↗') : h(Choice, {
                        items: [
                          {value: '', label: selected.reasoning_effort
                            ? `会话默认（${effortName(selected.reasoning_effort)}）` : 'CLI 默认'},
                          ...effortLevels.map(value => ({value, label: effortName(value)})),
                        ],
                        value: turnEffort,
                        disabled: chatSettingsDisabled,
                        'aria-label': '本轮思考强度',
                        onValueChange: effort => setDrafts(items => ({
                          ...items, [selectedId]: {...items[selectedId], effort, executorId: selected.executor_id},
                        })),
                      })),
                    h('div', null,
                      h('span', null, '会话权限'),
                      !needsExecutor && permissionModes.length > 1 ? h(Choice, {
                        className: `ma-permission-choice mode-${selected.execution_mode || 'code'}`,
                        items: permissionModes.map(mode => ({value: mode, label: modeLabel({execution_mode: mode})})),
                        value: selected.execution_mode || 'code',
                        disabled: chatSettingsDisabled,
                        'aria-label': '当前会话权限',
                        onValueChange: changePermission,
                      }) : h(Button, {
                        type:'button', size:'sm', variant:'outline', disabled:archived || busy,
                        title:'在 Agent 规则中查看允许的权限', onClick:()=>onOpenAgentRules ? onOpenAgentRules(selected.id) : openSetup(),
                      }, modeLabel(selected) + ' ↗')),
                    needsExecutor && !archived && h('small', {role:'status'},
                      !executors.cli.length ? '尚未添加 CLI，配置后可发送消息。' : '当前执行器不可用，请重新选择。'),
                    selected.execution_mode === 'full' && h('span', {className: 'ma-permission-warning', role: 'status'},
                      '完全访问可读写 Worktree 外的文件')),
                  oneClickState.status !== 'idle' && h('div', {
                    className: `ma-one-click-pr-status ${oneClickState.status}`,
                    role: oneClickState.status === 'error' ? 'alert' : 'status',
                    'aria-live': 'polite',
                  },
                    h('div', {className: 'ma-one-click-pr-copy'},
                      oneClickState.status === 'running' && h('div', {
                        className: 'ma-one-click-pr-rail',
                        'aria-hidden': 'true',
                      }, ONE_CLICK_PR_STEPS.map((step, index) => h('span', {
                        key: step,
                        className: index < oneClickStepNumber - 1
                          ? 'complete'
                          : index === oneClickStepNumber - 1 ? 'active' : '',
                      }))),
                      h('strong', null,
                        oneClickState.status === 'running'
                          ? '一键 PR 进行中'
                          : oneClickState.status === 'error'
                            ? '一键 PR 已暂停'
                            : '一键 PR 已完成'),
                      h('span', null, oneClickPrProgressLabel(oneClickState)),
                      oneClickState.status === 'running' && h('small', null,
                        '可切换对话、协作工作台或顶部页面，流程会在后台继续。')),
                    oneClickState.status === 'error' && h(Button, {
                      type: 'button',
                      size: 'sm',
                      variant: 'outline',
                      className: 'ma-one-click-pr-retry',
                      disabled: busy || archived || rebindBusy || selected.workspace_released
                        || selected.requirement_status === 'done' || commitPreviewBusy
                        || commitBusy || acceptPreviewBusy || acceptBusy || oneClickRunning,
                      title: oneClickState.commitSubmitted
                        ? '跳过已完成的 Commit，直接补齐 PR 文案与提交'
                        : '从生成 Commit 文案开始重试',
                      onClick: runOneClickPr,
                    }, oneClickPrRetryLabel(oneClickState)),
                    (oneClickState.status === 'done' || oneClickState.status === 'error') && h('button', {
                      type: 'button',
                      className: 'ma-one-click-pr-dismiss',
                      'aria-label': oneClickState.status === 'error' ? '关闭失败提示' : '关闭完成提示',
                      title: oneClickState.status === 'error' ? '关闭失败提示' : '关闭完成提示',
                      onClick: () => clearOneClickPrState(selectedId),
                    }, '×')),
                  h('div', {className: 'ma-composer-foot'},
                    h('div', {className: 'ma-composer-left'},
                      h('button', {
                        type: 'button',
                        className: 'ma-attach-btn',
                        disabled: cancellingNow || archived || selected.workspace_released || !selected.executor_kind || draftAttachments.length >= MAX_ATTACHMENTS_PER_MESSAGE,
                        title: '上传附件（图片、PDF、DOCX、PPTX、XLSX、CSV、TXT，单文件 ≤ 20 MB，最多 10 个）',
                        onClick: () => fileInputRef.current?.click(),
                      },
                        h('span', {className: 'ma-attach-icon', 'aria-hidden': 'true'}, Icon(CLIP_ICON, 15)),
                        h('span', null, draftAttachments.length ? `附件 ${draftAttachments.length}/${MAX_ATTACHMENTS_PER_MESSAGE}` : '上传附件')),
                      h('span', {className: 'ma-composer-tip'}, draft.length
                        ? draft.length + ' / 12000 · Enter 发送 · Ctrl + Enter 排队'
                        : busy
                          ? liveSteer ? 'Enter 直接接续 · Ctrl + Enter 本轮结束后发送' : 'Enter 发送 · Ctrl + Enter 本轮结束后发送'
                          : 'Tab 填入建议 · Enter 发送 · Ctrl + Enter 排队')),
                    h('div', {className: 'ma-composer-actions'},
                      !busy && !archived && selected && messages.some(m => m.role === 'assistant')
                        && selected.requirement_status !== 'done' && h(React.Fragment, null,
                          h(Button, {
                            type:'button', size:'sm', variant:'outline', className:'ma-one-click-pr-btn',
                            disabled:busy || archived || rebindBusy || selected.workspace_released || oneClickRunning || commitPreviewBusy || commitBusy || acceptPreviewBusy || acceptBusy,
                            title:'一键完成：生成 Commit 文案 → Commit → 生成 PR 文案 → Push 并创建/更新 PR；可随时切换主 Agent 视图或顶部页面，流程继续。',
                            onClick:runOneClickPr,
                          }, oneClickRunning ? `一键 PR ${oneClickStepNumber || 1}/4…` : '一键 PR'),
                          h(Button, {
                            type:'button', size:'sm', variant:'outline',
                            disabled:busy || archived || selected.workspace_released || commitPreviewBusy || commitBusy || acceptBusy || oneClickRunning,
                            onClick:openCommit,
                          }, commitPreviewBusy ? '生成 Commit 文案…' : commitBusy ? 'Commit 提交中…' : 'Commit'),
                          h(Button, {
                            type:'button', size:'sm', variant:'outline',
                            disabled:busy || archived || selected.workspace_released || acceptPreviewBusy || acceptBusy || commitBusy || oneClickRunning,
                            onClick:openAcceptance,
                          }, acceptPreviewBusy ? '生成 PR 文案…' : acceptBusy ? 'PR 提交中…' : 'PR')),
                      busy && h(Button, {
                        type: 'button',
                        size: 'sm',
                        disabled: cancellingNow,
                        onClick: cancelRun,
                        title: '取消当前执行及待执行消息',
                      }, cancellingNow ? '取消中…' : '取消执行'),
                      h(Button, {
                        type: 'submit',
                        variant: 'filled',
                        className: 'ma-send-cobalt',
                        disabled: needsExecutor || permissionBusy || Boolean(selectionBusy) || cancellingNow || archived || selected.workspace_released || !selected.executor_kind || oneClickRunning || previewSubmitting || (!draft.trim() && !draftAttachments.some(a => !a._uploading)) || draftAttachments.some(a => a._uploading) || sending,
                        }, sending ? '发送中…' : oneClickRunning ? `一键 PR ${oneClickStepNumber || 1}/4…` : draftAttachments.some(a => a._uploading) ? '附件上传中…' : previewSubmitting ? '后台提交中…' : busy ? (liveSteer ? '直接接续发送' : '发送补充消息') : '发送给主 Agent'
                ))))),
                sideChatOpen && h(SideChat, {
                  key: selected.id,
                  agent: selected,
                  confirm,
                  onClose: () => setSideChatId(current => (
                    current === selected.id ? '' : current
                  )),
                }))))),
      previewGallery?.images?.length && h(ImageLightbox, {
        images: previewGallery.images,
        index: previewGallery.index,
        agentId: selectedId,
        onChange: stepPreviewGallery,
        onClose: closeImageGallery,
        onDownloadError: message => setError(message),
      }),
      commitOpen && h(Modal, {className:'fp-dialog ma-commit-dialog', open:true, title:'Commit 改动', closeButton:true, dismissible:true, onOpenChange: open => { if (!open) closePreview('commit', selectedId) }, footer:h('div', {className:'ma-accept-modal-actions'},
        h(Button, {type:'button', onClick:() => closePreview('commit', selectedId)}, '取消'),
        h(Button, {type:'submit', form:'ma-commit-form', variant:'filled', disabled:commitBusy || acceptBusy || !commitForm.title.trim() || (commitMainWorktree && !commitConfirmed)}, commitBusy ? '提交中…' : '确认 Commit'))},
        h('div', {className:'ma-accept-source'},
          `${commitGeneratedBy || '主 Agent'} 已结合最近对话与当前工作树未提交的改动生成 Commit 标题和说明`
          + '（临时只读分析，不写入原对话），可直接编辑。'),
        commitPreviewState.errorKind === 'submit' && commitPreviewState.error
          && h('div', {className:'ma-submit-error', role:'alert'}, commitPreviewState.error),
        commitMainWorktree && h('div', {className:'ma-commit-warning', role:'alert'},
          h('strong', null, '当前为仓库主工作树'),
          h('p', null, '确认后会提交当前工作树中的全部未提交改动，请先在 Git 树核对差异，避免带入无关文件。'),
          h('label', null,
            h('input', {type:'checkbox', checked:commitConfirmed, onChange:e => updatePreview('commit', selectedId, {confirmed:e.target.checked})}),
            '我已确认只提交本次需求相关改动')),
        h('form', {id:'ma-commit-form', className:'ma-accept-form', onSubmit:submitCommit},
          h('label', null, 'Commit 标题', h(Input, {value:commitForm.title, onValueChange: value => updatePreview('commit', selectedId, state => ({form:{...(state.form || {}), title:value}}))})),
          h('label', null, 'Commit 说明', h('textarea', {rows:10, value:commitForm.body, onChange:e => updatePreview('commit', selectedId, state => ({form:{...(state.form || {}), body:e.target.value}}))})),
          h('p', {className:'ma-accept-source'}, commitMainWorktree
            ? `将提交仓库主工作树中的全部未提交改动到 ${selected.branch}。`
            : `提交到 ${selected.branch}，只包含当前需求工作树中的改动。`))),
      acceptOpen && h(Modal, {className:'fp-dialog ma-accept-dialog', open:true, title:acceptPreview?.matched ? '更新并绑定 PR' : '创建 PR', closeButton:true, dismissible:true, onOpenChange: open => { if (!open) closePreview('accept', selectedId) }, footer:h('div', {className:'ma-accept-modal-actions'},
        h(Button, {type:'button', onClick:() => closePreview('accept', selectedId)}, '取消'),
        h(Button, {type:'submit', form:'ma-accept-form', variant:'filled', disabled:acceptBusy || commitBusy || !acceptForm.pr_title.trim()}, acceptBusy ? '提交中…' : acceptPreview?.matched ? '更新并绑定 PR' : '创建 PR'))},
        h('div', {className:'ma-accept-source'},
          `${acceptPreview?.generated_by || '主 Agent'} `
          + (acceptPreview?.matched
            ? `已重新读取最近对话与当前分支相对 ${acceptPreview?.pr_base || 'main'} 的全部改动并更新标题与正文`
            : `已结合最近对话与当前分支相对 ${acceptPreview?.pr_base || 'main'} 的全部改动生成标题和正文，包含背景、改动内容、兼容性说明与验证结果`)
          + '（临时只读分析，不写入原对话）。'),
        acceptPreview?.matched && h('div', {className:'ma-accept-source'},
          `将更新现有 PR #${acceptPreview.pr_number || ''}；确认后推送到 GitHub。`),
        acceptPreviewState.errorKind === 'submit' && acceptPreviewState.error
          && h('div', {className:'ma-submit-error', role:'alert'}, acceptPreviewState.error),
        h('form', {id:'ma-accept-form', className:'ma-accept-form', onSubmit:submitAcceptance},
          h('label', null, 'PR 标题', h(Input, {value:acceptForm.pr_title, onValueChange: value => updatePreview('accept', selectedId, state => ({form:{...(state.form || {}), pr_title:value}}))})),
          h('label', null, 'PR 正文', h('textarea', {rows:16, value:acceptForm.pr_body, onChange:e => updatePreview('accept', selectedId, state => ({form:{...(state.form || {}), pr_body:e.target.value}}))})),
          h('p', {className:'ma-accept-source'}, `源分支 ${acceptForm.pr_head || selected.branch} → ${acceptForm.pr_base || 'main'}；请先 Commit 所有改动，再创建或更新 PR。`))),
      deliverableMenuMotion.present && activeDeliverableMenu && h('div', {
        ref: deliverableMenuMotion.ref,
        className: 'ma-context-menu',
        role: 'menu',
        style: {
          left: activeDeliverableMenu.x + 'px',
          top: activeDeliverableMenu.y + 'px',
          ...(deliverableMenuMotion.exiting ? {pointerEvents: 'none'} : null),
        },
      },
        h('button', {
          type: 'button',
          role: 'menuitem',
          onClick: () => openDeliverable(activeDeliverableMenu.item, 'open'),
        }, activeDeliverableMenu.item.is_executable ? '直接打开（需安全确认）' : '直接打开'),
        h('button', {
          type: 'button',
          role: 'menuitem',
          onClick: () => openDeliverable(activeDeliverableMenu.item, 'reveal'),
        }, '在文件资源管理器中打开'),
        h('button', {
          type: 'button',
          role: 'menuitem',
          onClick: () => {
            const path = activeDeliverableMenu.item.path
            navigator.clipboard?.writeText(path)
            setNotice('已复制路径：' + path)
            setDeliverableMenu(null)
          },
        }, '复制完整路径')),
      confirmDialog)
  }
}
