import {commitBranchContext, foldMergedTracks, focusKeepingBranch, graphGeometry, layoutGraph,
  remoteFocus, soloFocus, squashMergeLinks, summarizeRefs, topologyLayout}
  from './git-graph.js?v=glisse5'
import {connectionFor} from './model-profiles.js'
import {createGitHubPR} from './github-pr.js'
import {ciMeta, ciState, ciSummaryText} from './ci-status.js'
import {createJellyCollapse, useAnimatedPresence} from './sheet-motion.js'

const STATUS = {
  developing: {label: '开发中', tone: 'doing'},
  testing: {label: '测试通过', tone: 'testing'},
  ready: {label: '待提交', tone: 'ready'},
  blocked: {label: '阻塞', tone: 'blocked'},
  integrated: {label: '已集成', tone: 'done'},
}
const STATUS_ITEMS = Object.entries(STATUS).map(([value, item]) => ({value, label: item.label}))
const AGENT_STATUS = {
  task_ready: '任务已生成',
  dispatched: '已派发',
  working: '处理中',
  conflict_pending: '等待下一轮冲突处理',
  git_completed: 'Git 已完成',
  verification_pending: '验证待运行',
  verification_passed: '验证通过',
  verification_failed: '验证失败',
  blocked: '已阻塞',
  paused: '已暂停',
  manual: '人工接管',
  failed: '执行失败',
  resolved: '已解决',
}
const RECENT_KEY = 'flowpilot.git.repos'
const LAST_REPO_KEY = 'flowpilot.git.lastRepo'
const FOLD_KEY = 'flowpilot.git.foldMerged'
const COLLAPSE_KEY = 'flowpilot.git.collapseCommits'
const FOCUS_PREFIX = 'flowpilot.git.focus:'
const INTEGRATION_PREFIX = 'flowpilot.git.integration:'
const AGENT_PREFIX = 'flowpilot.git.agentAssist:'
const AGENT_SESSION_PREFIX = 'flowpilot.git.agentSession:'
const FOCUS_LIMIT = 64
const UPSTREAM_POLL_MS = 60_000
const TOPOLOGY_CACHE_LIMIT = 24
const TOPOLOGY_CACHE_TTL = 30_000
const TOPOLOGY_CACHE = new Map()
const LANE_WIDTH = 18
const ROW_HEIGHT = 46
const SYNC_DIRECTION_ITEMS = [
  {value: 'both', label: '自动同步（推荐）'},
  {value: 'remote-to-local', label: '仅拉取远端更新'},
  {value: 'local-to-remote', label: '仅推送本地提交'},
]

function onMenuKey(event) {
  const items = Array.from(event.currentTarget.querySelectorAll('[role="menuitem"]'))
    .filter(node => !node.disabled)
  if (!items.length) return
  const index = items.indexOf(document.activeElement)
  let next = -1
  if (event.key === 'ArrowDown') next = (index + 1 + items.length) % items.length
  else if (event.key === 'ArrowUp') next = (index - 1 + items.length) % items.length
  else if (event.key === 'Home') next = 0
  else if (event.key === 'End') next = items.length - 1
  if (next >= 0) { event.preventDefault(); items[next].focus() }
}

export function branchSyncItems(localBranches = [], remoteBranches = [], selected = '') {
  const local = new Set(localBranches)
  return [...new Set([selected, ...localBranches, ...remoteBranches].filter(Boolean))]
    .map(name => ({value: name, label: local.has(name) ? name : `${name}（仅远端）`}))
}

export function agentWorktreeLabel(worktree) {
  if (typeof worktree === 'string') return worktree
  if (!worktree || typeof worktree !== 'object') return ''
  return worktree.label || worktree.branch || worktree.path || ''
}

export function defaultSyncBranch(localBranches = [], fallback = '') {
  return localBranches.includes('main')
    ? 'main' : (fallback || localBranches[0] || '')
}

export function topologyBranch(data, branch) {
  if (!data || !branch) return null
  return (data.all_lanes || []).find(row => row.branch === branch)
    || (data.lanes || []).find(row => row.branch === branch)
    || (data.primary?.branch === branch ? data.primary : null)
}

export function preferredRepoPath(stored = '', recent = []) {
  return typeof stored === 'string' && stored.trim()
    ? stored.trim() : (Array.isArray(recent) ? recent[0] || '' : '')
}

export function switchableBranches(worktree, worktrees = [], branches = []) {
  const current = worktree?.branch || ''
  const occupied = new Set((worktrees || [])
    .filter(item => item?.branch && item.path !== worktree?.path)
    .map(item => item.branch))
  return [...new Set((branches || []).filter(name => name
    && name !== current && !occupied.has(name)))]
}

export function ignoreCandidateFiles(files = []) {
  return (files || []).filter(file => file?.untracked && !file.conflict
    && file.path && file.path !== '.gitignore')
}

export function gitTreeErrorDetail(problem) {
  if (problem && typeof problem === 'object'
      && (typeof problem.code === 'string' || 'requires_confirmation' in problem)) {
    return problem
  }
  const values = [problem?.detail, problem?.message]
  for (const value of values) {
    if (value && typeof value === 'object') return value
    if (typeof value !== 'string' || !value.trim().startsWith('{')) continue
    try {
      const parsed = JSON.parse(value)
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed
    } catch {
      // Non-JSON messages are ordinary errors.
    }
  }
  return null
}

export function parseWorktreeDeleteConfirmation(detail) {
  detail = gitTreeErrorDetail(detail)
  if (detail?.code !== 'worktree_delete_confirmation_required' || !detail.confirmation) {
    return null
  }
  return detail.confirmation
}

export function worktreeBatchDeleteConfirmations(detail) {
  detail = gitTreeErrorDetail(detail)
  if (detail?.code !== 'worktree_delete_confirmation_required'
      || !Array.isArray(detail.items)) {
    return []
  }
  return detail.items.filter(item => item?.path && item?.confirmation?.token)
}

export function worktreeBatchConfirmationTokens(items = []) {
  return Object.fromEntries((items || [])
    .filter(item => item?.path && item?.confirmation?.token)
    .map(item => [item.path, item.confirmation.token]))
}

function dateText(value) {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', {
    month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
  })
}

function shortRef(ref) {
  if (ref.group === 'tag') return `tag ${ref.name}`
  return ref.name
}

function refKind(ref) {
  if (ref.group === 'tag') return '标签'
  if (ref.group === 'remote') return '远端'
  if (ref.group === 'head') return 'HEAD'
  return '分支'
}

function withRepo(repo, params = {}) {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (Array.isArray(value)) {
      for (const item of value) {
        if (item !== undefined && item !== null && String(item) !== '') {
          search.append(key, String(item))
        }
      }
    } else if (value !== undefined && value !== null && String(value) !== '') {
      search.set(key, String(value))
    }
  }
  if (repo) search.set('repo', repo)
  const text = search.toString()
  return text ? `?${text}` : ''
}

function problemText(problem) {
  const detail = gitTreeErrorDetail(problem)
  if (typeof detail?.message === 'string' && detail.message.trim()) return detail.message
  return String(problem).replace(/^Error:\s*/, '')
}

function upstreamUpdateSummary(info) {
  if (!info) return ''
  return [
    info.remote_changed && `远端 ${info.short}`,
    info.origin_differs && 'origin/main 不同',
    info.local_differs && '本地 main 不同',
  ].filter(Boolean).join(' · ')
}

export function readRecent() {
  try {
    const value = JSON.parse(localStorage.getItem(RECENT_KEY) || '[]')
    return Array.isArray(value) ? value.filter(item => typeof item === 'string').slice(0, 6) : []
  } catch {
    return []
  }
}

export function rememberRecent(path) {
  if (!path) return readRecent()
  const next = [path, ...readRecent().filter(item => item !== path)].slice(0, 6)
  try {
    localStorage.setItem(RECENT_KEY, JSON.stringify(next))
  } catch {
    // Local storage is optional; the path stays usable for this session.
  }
  return next
}

export function readLastRepo() {
  let stored = ''
  try {
    stored = localStorage.getItem(LAST_REPO_KEY) || ''
  } catch {
    // Fall back to recent history when storage is unavailable.
  }
  return preferredRepoPath(stored, readRecent())
}

export function rememberLastRepo(path) {
  try {
    if (path) localStorage.setItem(LAST_REPO_KEY, path)
    else localStorage.removeItem(LAST_REPO_KEY)
  } catch {
    // The current session still keeps the selected path.
  }
}

export function removeRecentPath(recent, path) {
  return (Array.isArray(recent) ? recent : []).filter(item => item !== path)
}

export function watchUpstreamMain(request, repo, {isCurrent, onStatus, onFetch, onFetched,
  onFetchError}, browser = window) {
  let stopped = false
  let checking = false
  let timer
  let nextCheckAt = 0
  const active = () => !stopped && isCurrent()

  async function check() {
    if (!active() || checking) return
    const now = browser.Date.now()
    browser.clearTimeout(timer)
    if (now < nextCheckAt) {
      timer = browser.setTimeout(check, nextCheckAt - now)
      return
    }
    checking = true
    nextCheckAt = now + UPSTREAM_POLL_MS
    try {
      let result
      try {
        result = await request('/github/upstream-branch' + withRepo(repo, {branch: 'main'}))
      } catch {
        // Keep the last known status and retry on the next poll.
        return
      }
      if (!active()) return
      if (!result.remote_changed || !result.sha) {
        onStatus(result)
        return
      }
      onFetch(result)
      try {
        await request('/git/fetch', 'POST', {
          repo, remote: result.remote || 'upstream', prune: false, expected_main_sha: result.sha,
        })
      } catch (problem) {
        if (active()) onFetchError(result, problem)
        return
      }
      if (active()) onFetched(result)
    } finally {
      checking = false
      if (active()) timer = browser.setTimeout(check, Math.max(0, nextCheckAt - browser.Date.now()))
    }
  }

  check()
  browser.addEventListener('focus', check)
  return () => {
    stopped = true
    browser.clearTimeout(timer)
    browser.removeEventListener('focus', check)
  }
}

export function forgetRecent(path) {
  const next = removeRecentPath(readRecent(), path)
  try {
    if (next.length) localStorage.setItem(RECENT_KEY, JSON.stringify(next))
    else localStorage.removeItem(RECENT_KEY)
  } catch {
    // The current session still updates even if storage is unavailable.
  }
  return next
}

function readFoldMerged() {
  try {
    return localStorage.getItem(FOLD_KEY) !== '0'
  } catch {
    return true
  }
}

function rememberFoldMerged(value) {
  try {
    localStorage.setItem(FOLD_KEY, value ? '1' : '0')
  } catch {
    // The current session still keeps the selected state.
  }
}

function readDisplayFlag(key, fallback) {
  try {
    const value = localStorage.getItem(key)
    return value === null ? fallback : value === '1'
  } catch {
    return fallback
  }
}

function rememberDisplayFlag(key, value) {
  try {
    localStorage.setItem(key, value ? '1' : '0')
  } catch {
    // The current session still keeps the selected state.
  }
}

function summarizeFoldableTracks(data, focused) {
  const focusedNames = new Set(focused || [])
  const headBranch = data?.head?.branch || ''
  const mergedLocalRefs = (Array.isArray(data?.merged_local_refs)
    ? data.merged_local_refs
    : (data?.lanes || []).filter(lane => lane.merged).map(lane => lane.branch))
    .filter(name => name && name !== headBranch && !focusedNames.has(name))
  const mergedRemoteRefs = (data?.merged_remote_refs || [])
    .filter(name => !focusedNames.has(name))
  return {
    focusedNames,
    mergedLocalRefs,
    mergedRemoteRefs,
    names: [...mergedLocalRefs, ...mergedRemoteRefs],
  }
}

function readAgentSession(key) {
  try {
    const saved = localStorage.getItem(AGENT_SESSION_PREFIX + key)
    if (saved) return saved
    const created = (globalThis.crypto?.randomUUID?.()
      || `git-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`)
    localStorage.setItem(AGENT_SESSION_PREFIX + key, created)
    return created
  } catch {
    return `git-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
  }
}

function readFocus(key) {
  try {
    const raw = localStorage.getItem(FOCUS_PREFIX + key)
    if (raw === null) return null
    const value = JSON.parse(raw)
    if (Array.isArray(value)) {
      return {mode: 'custom',
        branches: value.filter(item => typeof item === 'string').slice(0, FOCUS_LIMIT)}
    }
    if (!value || typeof value !== 'object') return null
    const mode = ['solo', 'remote', 'all', 'custom'].includes(value.mode)
      ? value.mode : 'custom'
    return {mode,
      branches: Array.isArray(value.branches)
        ? value.branches.filter(item => typeof item === 'string').slice(0, FOCUS_LIMIT) : []}
  } catch {
    return null
  }
}

function writeFocus(key, value) {
  try {
    localStorage.setItem(FOCUS_PREFIX + key, JSON.stringify({
      mode: value?.mode || 'custom',
      branches: Array.isArray(value?.branches) ? value.branches.slice(0, FOCUS_LIMIT) : [],
    }))
  } catch {
    // Focus selection still works for this session.
  }
}

function readIntegration(key) {
  try {
    return localStorage.getItem(INTEGRATION_PREFIX + key) || ''
  } catch {
    return ''
  }
}

function writeIntegration(key, value) {
  try {
    if (value) localStorage.setItem(INTEGRATION_PREFIX + key, value)
    else localStorage.removeItem(INTEGRATION_PREFIX + key)
  } catch {
    // The selected integration still works for this session.
  }
}

function topologyCacheKey(path, integration, focus, scope) {
  return [
    path || '',
    integration || '',
    scope || 'all',
    ...[...(focus || [])].map(String).sort(),
  ].join('\u0001')
}

function readTopologyCache(key) {
  return TOPOLOGY_CACHE.get(key) || null
}

function rememberTopologyCache(key, data, at = Date.now()) {
  if (!key || !data) return
  TOPOLOGY_CACHE.set(key, {data, at})
  while (TOPOLOGY_CACHE.size > TOPOLOGY_CACHE_LIMIT) {
    TOPOLOGY_CACHE.delete(TOPOLOGY_CACHE.keys().next().value)
  }
}

const pendingTopology = new Map()

export function loadTopology(request, path, integration, focus, scope, force = false) {
  const key = topologyCacheKey(path, integration, focus, scope)
  if (!force && pendingTopology.has(key)) return pendingTopology.get(key)
  const pending = request('/git/topology' + withRepo(path, {
    integration, branches: focus, scope,
  })).then(graph => {
    if (pendingTopology.get(key) === pending) rememberTopologyCache(key, graph)
    return graph
  }).finally(() => {
    if (pendingTopology.get(key) === pending) pendingTopology.delete(key)
  })
  pendingTopology.set(key, pending)
  return pending
}

export function preloadTopology(request, path) {
  if (!path) return
  const integration = readIntegration(path)
  const focus = readFocus(path)?.branches || []
  const cached = readTopologyCache(topologyCacheKey(path, integration, focus, 'all'))
  if (!cached || Date.now() - cached.at >= TOPOLOGY_CACHE_TTL) {
    loadTopology(request, path, integration, focus, 'all').catch(() => {})
  }
}

function statusTone(status) {
  return STATUS[status]?.tone || 'doing'
}

function statusLabel(status) {
  return STATUS[status]?.label || status || '未设置'
}

export function createGitTree(React, glass, request, Choice) {
  const {createElement: h, useCallback, useEffect, useMemo, useRef, useState} = React
  const JellyCollapse = createJellyCollapse(React)
  const {Button, Input, Modal, SearchField, SegmentedControl} = glass
  const GitHubPR = createGitHubPR(React, glass, request, Choice)
  const glyph = path => h('svg', {viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor',
    strokeWidth: 1.7, strokeLinecap: 'round', strokeLinejoin: 'round', 'aria-hidden': true},
  h('path', {d: path}))
  const icons = {
    refresh: glyph('M20 11a8 8 0 1 0-2.3 6M20 4v7h-7'),
    copy: glyph('M8 8h12v12H8zM16 5V3H4v12h2'),
    external: glyph('M14 4h6v6M20 4l-9 9M18 14v5H5V6h5'),
    folder: glyph('M2 6Q2 4 4 4H9L12 7H20Q22 7 22 9V18Q22 20 20 20H4Q2 20 2 18ZM2 10H22'),
    branch: glyph('M6 4v12a3 3 0 0 0 3 3h3M6 9h6a3 3 0 0 1 3 3v1M6 21a2 2 0 1 0 0-4 2 2 0 0 0 0 4ZM15 9a2 2 0 1 0 0-4 2 2 0 0 0 0 4Z'),
    fork: glyph('M7 3v6a4 4 0 0 0 4 4h6M7 21v-4a4 4 0 0 1 4-4M17 9l4 4-4 4'),
    sliders: glyph('M4 7h10M18 7h2M4 17h4M12 17h8M14 4v6M8 14v6'),
    close: glyph('M6 6l12 12M18 6 6 18'),
    file: glyph('M9 6 4 12l5 6M15 6l5 6-5 6'),
    more: h('svg', {viewBox: '0 0 24 24', fill: 'currentColor', 'aria-hidden': true},
      h('circle', {cx: 5, cy: 12, r: 1.65}), h('circle', {cx: 12, cy: 12, r: 1.65}), h('circle', {cx: 19, cy: 12, r: 1.65})),
  }
  const btn = (label, onClick, props = {}) => h(Button, {type: 'button', onClick, ...props}, label)

  function RefBadge({item, current}) {
    return h('span', {className: `git-ref ${item.group}${current ? ' current' : ''}`,
      title: `${refKind(item)} · ${item.name}`},
    item.group === 'head' ? 'HEAD' : shortRef(item))
  }

  function CopyButton({value, label = '复制'}) {
    const [done, setDone] = useState(false)
    async function copy() {
      try {
        await navigator.clipboard.writeText(value)
      } catch {
        const area = document.createElement('textarea')
        area.value = value
        area.style.position = 'fixed'
        area.style.opacity = '0'
        document.body.appendChild(area)
        area.select()
        document.execCommand('copy')
        area.remove()
      }
      setDone(true)
      window.setTimeout(() => setDone(false), 1400)
    }
    return btn(done ? '已复制' : label, copy, {size: 'sm', icon: icons.copy})
  }

  function AgentTaskCard(props) {
    try {
      return AgentTaskCardBody(props)
    } catch (problem) {
      return h('p', {className: 'git-error', role: 'alert'},
        'Agent 任务卡渲染失败：' + problemText(problem))
    }
  }

  function agentFlowSteps(runBusy, run) {
    const session = run?.session
    const rounds = run?.rounds || []
    const status = session?.status || ''
    const validation = session?.validation || {}
    const modified = rounds.length > 0
    const gitDone = ['git_completed', 'verification_pending',
      'verification_passed', 'verification_failed'].includes(status)
    const failed = status === 'failed' || status === 'blocked'
    const passed = validation.status === 'passed'
    const tested = validation.status === 'passed' || validation.status === 'failed'
    return [
      {label: '分析双方改动与冲突', state: modified ? 'done'
        : runBusy ? 'active' : 'pending'},
      {label: '修复中 · 修改相关代码', state: modified ? 'done'
        : 'pending'},
      {label: '校验中 · 检查冲突标记与文件修改', state: modified ? 'done'
        : 'pending'},
      {label: '继续 Rebase / Merge', state: gitDone ? 'done'
        : runBusy && modified ? 'active' : failed ? 'failed' : 'pending'},
      {label: '集成验证 · 测试与必要修复', state: passed ? 'done'
        : validation.status === 'failed' ? 'failed'
          : gitDone ? 'pending' : 'pending'},
      {label: '完成 · 摘要与测试结果', state: passed ? 'done'
        : failed ? 'failed' : gitDone ? 'pending' : 'pending'},
    ].map((item, index) => ({...item, step: index + 1}))
  }

  function AgentTaskCardBody({task, busy, error, note, onNoteChange, onRefresh,
    refreshLabel = '分析风险', compact = false, profile, onConfigure, onRun,
    runBusy = false, run = null, onPause, forceRun = false, embedded = false,
    showSteps = false, showModelPicker = false, models, onSelectModel}) {
    const items = task?.items || (task?.kind ? [task] : [])
    const phaseText = {
      analyze: '操作前风险分析',
      conflict: '冲突处理',
      verify: '集成后验证',
    }[task?.phase || items[0]?.phase] || 'Agent 辅助'
    const session = run?.session
    const statusText = runBusy ? '自动处理中'
      : error ? '执行失败'
        : session ? (AGENT_STATUS[session.status] || session.status)
          : task ? '任务已生成' : '待启动'
    const riskOrder = {low: 1, medium: 2, high: 3}
    const risk = task?.risk && riskOrder[task.risk]
      ? task.risk
      : items.reduce((value, item) =>
        (riskOrder[item.risk] || 0) > (riskOrder[value] || 0) ? item.risk : value, 'low')
    const overlaps = [...new Set(task?.overlap_files
      || items.flatMap(item => item.overlap_files || []))]
    const commits = task?.commit_count
      ?? items.reduce((total, item) => total + (item.commits?.length || 0), 0)
    const validation = session?.validation || task?.validation
    const summary = session?.summary || run?.summary || ''
    const rounds = run?.rounds || []
    const changed = [...new Set([
      ...(session?.changed_files || []),
      ...rounds.flatMap(item => item.files || []),
    ])]
    const tests = session?.tests || []
    const canRun = !!onRun && (forceRun || (!!task && (task.phase === 'conflict'
      || task.requested_phase === 'conflict'
      || items.some(item => item.phase === 'conflict'))))
    const providerItems = (models?.profiles || []).map(item => ({
      value: item.id,
      label: `${item.name} · ${item.model || '选择模型'}`,
    }))
    const modelText = profile
      ? `${profile.name || '本机供应商'} · ${profile.model || '未选择模型'}`
      : '未读取到模型配置'
    const validationText = validation?.passed ? '集成验证已通过'
      : validation?.status === 'failed' ? `集成验证失败：${validation.reason || '请查看测试结果'}`
        : validation?.status === 'not_run'
          ? '测试尚未运行，Git 完成不等于验证通过'
          : '等待实际测试反馈'
    const testText = tests.length
      ? tests.map(item => `${item.name}：${item.status}`).join(' · ')
      : '测试尚未运行'
    const steps = showSteps ? agentFlowSteps(runBusy, run) : []
    return h('section', {className: 'gt-agent-card'
        + (busy || runBusy ? ' busy' : '') + (task || session ? ' ready' : '')
        + (compact ? ' compact' : '') + (embedded ? ' embedded' : '')},
    !embedded && h('header', {className: 'gt-agent-card-head'},
      h('div', {className: 'gt-agent-card-title'},
        h('i', {className: 'gt-agent-dot'}),
        h('strong', null, phaseText),
        h('small', null, statusText)),
      h('div', {className: 'gt-agent-card-actions'},
        runBusy && onPause && btn('暂停 / 人工接管', onPause, {size: 'sm'}),
        onRefresh && btn(busy ? '生成中…' : refreshLabel, onRefresh,
          {size: 'sm', disabled: busy || runBusy}))),
    showModelPicker
      ? h('div', {className: 'gt-agent-model-row'},
        h(Choice, {className: 'gt-agent-model-select', items: providerItems,
          value: profile?.id || '', placeholder: '选择模型',
          onValueChange: value => onSelectModel?.(value),
          'aria-label': 'Agent 使用的模型'}),
        onConfigure && btn(null, onConfigure, {size: 'sm', icon: icons.sliders,
          className: 'gt-agent-gear', 'aria-label': '模型与密钥设置',
          title: '模型与密钥设置'}))
      : h('div', {className: 'gt-agent-executor'},
        h('span', null, '执行器', h('b', null, modelText))),
    !profile?.key && h('p', {className: 'gt-agent-hint'},
      '尚未配置 API Key，请点击右侧设置填写；密钥只保存在本机。'),
    onNoteChange && h('label', {className: 'gt-agent-note'},
      h('span', null, '补充要求（可选）'),
      h('input', {value: note || '', maxLength: 2000,
        placeholder: '例如：保留双方功能、保持接口兼容',
        onChange: event => onNoteChange(event.target.value),
        'aria-label': '给 Agent 的补充要求'})),
    error && h('p', {className: 'git-error', role: 'alert'}, error),
    task && !embedded && h('div', {className: 'gt-agent-meta'},
      h('span', {className: `risk ${risk || 'low'}`},
        {high: '高风险', medium: '中风险', low: '低风险'}[risk || 'low']),
      h('span', null, `${items.length} 个待处理工作树`),
      h('span', null, `${commits} 个独立提交`),
      overlaps.length > 0 && h('span', null, `${overlaps.length} 个重叠文件`)),
    steps.length > 0 && h('div', {className: 'gt-agent-flow'},
      ...steps.map(item => h('div', {key: item.step,
        className: 'gt-agent-flow-step ' + item.state},
      h('i', null),
      h('span', null, `${item.step}. ${item.label}`),
      h('small', null, {done: '完成', active: '进行中', failed: '需处理',
        pending: item.step === 5 && validation?.status === 'not_run'
          ? '待运行' : '待执行'}[item.state])))),
    summary && h('p', {className: 'gt-agent-summary'}, summary),
    changed.length > 0 && h('div', {className: 'gt-agent-files'},
      h('span', null, '已修改'),
      ...changed.slice(0, 8).map(name => h('code', {key: name}, name))),
    (session || validation) && !showSteps
      && h('div', {className: 'gt-agent-test-state'},
        h('span', null, testText),
        h('small', null, validationText)),
    showSteps && (session || validation) && h('div', {className: 'gt-agent-test-state'},
      h('span', null, tests.length ? testText : '测试尚未运行'),
      h('small', null, validationText)),
    rounds.length > 0 && !showSteps && h('div', {className: 'gt-agent-progress'},
      h('span', null, `处理进度 ${rounds.length} 轮`),
      ...rounds.slice(-3).map(item => h('small', {key: item.index},
        `第 ${item.index} 轮 · ${item.operation || '冲突'} · `
        + `${item.files?.length || 0} 个文件 · ${AGENT_STATUS[item.status] || item.status}`))),
    task && !embedded && h('div', {className: 'gt-agent-items'},
      items.slice(0, compact ? 2 : 12).map((item, index) => h('article',
        {key: `${item.path || item.repo}-${index}`, className: 'gt-agent-item'},
        h('b', null, agentWorktreeLabel(item.worktree)
          || item.path || item.operation_label || 'Git 操作'),
        h('small', null, item.phase === 'conflict'
          ? `${item.operation_label || '冲突'} · ${item.files?.length || 0} 个冲突文件`
          : `${item.head?.branch || item.head?.short || 'HEAD'} → ${item.target || '目标分支'}`
            + `${item.overlap_files?.length
              ? ` · 重叠 ${item.overlap_files.join('、')}` : ''}`),
        item.suggested_prompt && h('p', null, item.suggested_prompt)))),
    overlaps.length > 0 && !items.some(item => item.suggested_prompt)
      && !embedded && h('p', {className: 'gt-agent-prompt'},
        `重点检查重叠文件：${overlaps.slice(0, 6).join('、')}`),
    canRun && h(Button, {type: 'button', variant: 'filled',
      className: 'gt-agent-primary', loading: runBusy, disabled: runBusy,
      onClick: onRun},
    runBusy ? 'Agent 自动处理中…' : '交给 Agent 自动处理'),
    embedded && runBusy && onPause && btn('暂停 / 人工接管', onPause,
      {size: 'sm', className: 'gt-agent-pause'}),
    canRun && (!profile?.key || !profile?.model) && h('p', {className: 'gt-agent-hint'},
      profile?.key ? '请先选择模型。' : '请先在模型与密钥设置中保存 API Key。'),
    !task && !session && !busy && !runBusy && !error && !embedded
      && h('p', {className: 'gt-agent-empty'},
        'FlowPilot 负责写回、暂存和继续 Git 操作。'),
    (task || session) && !embedded && h('footer', {className: 'gt-agent-foot'},
      h('span', null, `会话 ${(session || task).session || '当前仓库'}`
        + ` · ${session?.executor || task.harness || 'model'}`),
      h('small', null, session?.status === 'blocked' ? '需要人工处理'
        : session?.status === 'paused' ? '已暂停，未写回本轮结果'
          : validation?.passed ? '验证已通过'
            : 'Git 状态与验证状态分开记录')))
  }

  function Diff({text}) {
    const lines = (text || '').split('\n')
    const shown = lines.length > 4000 ? lines.slice(0, 4000) : lines
    return h('pre', {className: 'git-diff'},
      ...shown.map((line, index) => {
        let tone = 'ctx'
        if (line.startsWith('+++') || line.startsWith('---')) tone = 'meta'
        else if (line.startsWith('@@')) tone = 'hunk'
        else if (line.startsWith('+')) tone = 'add'
        else if (line.startsWith('-')) tone = 'del'
        return h('span', {key: index, className: tone}, line + '\n')
      }))
  }

  function BranchContext({context}) {
    if (!context) return null
    return h('section', {className: 'git-branch-context', 'aria-label': '分支情况'},
      h('div', {className: 'git-branch-context-head'},
        h('strong', null, '分支情况'),
        h('small', null, '这个提交与主线、分支和工作树的关系')),
      context.rows?.length
        ? h('div', {className: 'git-branch-context-list'},
          ...context.rows.map((row, index) => h('div', {key: index,
            className: 'git-branch-context-row ' + (row.tone || '')},
          h('span', {className: 'git-branch-context-kind'}, row.kind),
          h('code', {className: 'git-branch-context-name'}, row.name),
          h('span', {className: 'git-branch-context-note'}, row.note))))
        : h('p', {className: 'git-branch-context-empty'},
          context.summary || '没有可说明的分支关系。'))
  }

  function CommitDetail({detail, busy, error, onSelect, onClose, branchContext}) {
    const closeButton = onClose && btn(null, onClose, {size: 'sm', icon: icons.close,
      className: 'git-detail-close', 'aria-label': '关闭提交详情', title: '关闭提交详情'})
    if (busy) return h('aside', {className: 'git-detail'},
      h('div', {className: 'git-detail-head'}, h('strong', null, '正在读取提交…'), closeButton))
    if (error) return h('aside', {className: 'git-detail'},
      h('div', {className: 'git-detail-head'}, h('strong', null, '无法读取提交'), closeButton),
      h('p', {className: 'git-error', role: 'alert'}, error))
    if (!detail) return null
    return h('aside', {className: 'git-detail'},
      h('div', {className: 'git-detail-head'},
        h('div', {className: 'git-detail-title'},
          h('strong', {className: 'git-detail-subject'}, detail.subject),
          h('code', null, detail.short)),
        h('div', {className: 'git-detail-tools'},
          h(CopyButton, {value: detail.sha, label: '复制编号'}), closeButton)),
      detail.refs.length > 0 && h('div', {className: 'git-refs inline'},
        ...detail.refs.map((item, index) => h(RefBadge, {key: index, item}))),
      h(BranchContext, {context: branchContext}),
      h('dl', {className: 'git-meta-grid'},
        h('div', null, h('dt', null, '作者'),
          h('dd', null, detail.author, h('small', null, ` <${detail.email}>`))),
        h('div', null, h('dt', null, '提交时间'), h('dd', null, dateText(detail.created))),
        h('div', null, h('dt', null, '父提交'), h('dd', null,
          detail.parents.length
            ? detail.parents.map(parent => h('button', {key: parent, className: 'git-parent',
              onClick: () => onSelect(parent), title: parent}, parent.slice(0, 7)))
            : '初始提交')),
        h('div', null, h('dt', null, '变更'), h('dd', null,
          `${detail.files.length} 个文件 · +${detail.additions} / -${detail.deletions}`))),
      detail.github_url && h('div', {className: 'git-detail-actions'},
        h('a', {className: 'git-link', href: detail.github_url, target: '_blank',
          rel: 'noreferrer'}, icons.external, '在 GitHub 打开')),
      detail.body && h('pre', {className: 'git-body'}, detail.body),
      h('h3', null, `修改文件 · ${detail.files.length}`),
      h('ul', {className: 'git-files'},
        ...detail.files.map(file => h('li', {key: file.path},
          h('span', {title: file.path}, file.path),
          h('code', {className: file.binary ? 'binary' : ''},
            file.binary ? '二进制' : `+${file.additions} -${file.deletions}`)))),
      h('h3', null, '差异'),
      h('div', {className: 'git-diff-wrap'}, h(Diff, {text: detail.patch})))
  }

  function useCommitDetail(repo, sha, refresh) {
    const [detail, setDetail] = useState(null)
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    useEffect(() => {
      if (!sha) { setDetail(null); setError(''); setBusy(false); return }
      let live = true
      setBusy(true)
      setDetail(null)
      setError('')
      request('/git/commits/' + sha + withRepo(repo)).then(result => {
        if (live) setDetail(result)
      }).catch(problem => {
        if (live) setError(String(problem))
      }).finally(() => {
        if (live) setBusy(false)
      })
      return () => { live = false }
    }, [repo, sha, refresh])
    return {detail, busy, error}
  }

  function RowGraph({row, width, head, laneCount}) {
    const geometry = graphGeometry(row, 13, ROW_HEIGHT)
    const offset = (width - (laneCount - 1) * 13 - 18) / 2
    return h('svg', {className: 'git-row-graph',
      viewBox: `0 0 ${laneCount * LANE_WIDTH} ${ROW_HEIGHT}`,
      width, height: ROW_HEIGHT, 'aria-hidden': 'true'},
    h('g', {transform: `translate(${Math.max(0, offset)}, 0)`},
      ...geometry.segments.map((segment, index) => h('line', {key: `s${index}`,
        x1: segment.x, y1: segment.from, x2: segment.x, y2: segment.to,
        stroke: segment.color, strokeWidth: 2, opacity: 0.55})),
      ...geometry.links.map((link, index) => h('path', {key: `e${index}`,
        d: `M ${link.from} ${geometry.nodeY} C ${link.from} ${ROW_HEIGHT - 2}, ${link.to} ${ROW_HEIGHT - 2}, ${link.to} ${ROW_HEIGHT}`,
        fill: 'none', stroke: link.color, strokeWidth: 2, opacity: 0.9})),
      h('circle', {cx: geometry.nodeX, cy: geometry.nodeY, r: head ? 7 : 6,
        fill: head ? geometry.nodeColor : '#ffffff', stroke: geometry.nodeColor, strokeWidth: 2.4}),
      head && h('circle', {cx: geometry.nodeX, cy: geometry.nodeY, r: 2.4, fill: '#ffffff'})))
  }

  function Graph({data, repo, onSelect, onEdit, onManage, onContext, page, setPage, filtered,
    foldMerged, collapseCommits, onCloseView,
    preview, previewBusy, previewShared, previewError, onPreviewShared,
    onPreviewExecute, onPreviewAdjust, onPreviewClose, agentTask, agentBusy,
    agentError, onAgentRefresh, profile, onConfigure, onRun, runBusy, run, onPause,
    githubPulls = [], onOpenGitHub, onSyncBranch, onPush, originRepoName = '',
    forkReady = false, prNeedsUpstream = false, onOpenForkSync}) {
    const [expanded, setExpanded] = useState(new Set())
    const [panel, setPanel] = useState(false)
    const cardsMotion = useAnimatedPresence(React, panel, {mode: 'popover'})
    useEffect(() => {
      if (!panel) return undefined
      const onPointerDown = event => {
        if (event.target?.closest?.('.gt-cards, .gt-cards-trigger')) return
        setPanel(false)
      }
      const onKeyDown = event => {
        if (event.key === 'Escape') {
          event.preventDefault()
          event.stopPropagation()
          setPanel(false)
        }
      }
      document.addEventListener('pointerdown', onPointerDown, true)
      document.addEventListener('keydown', onKeyDown, true)
      return () => {
        document.removeEventListener('pointerdown', onPointerDown, true)
        document.removeEventListener('keydown', onKeyDown, true)
      }
    }, [panel])
    const [expandedCard, setExpandedCard] = useState('')
    const [camera, setCamera] = useState({left: 0, top: 0, zoom: 1})
    const {left, top, zoom} = camera
    const [focus, setFocus] = useState(data.head.sha)
    const [hover, setHover] = useState('')
    const [loading, setLoading] = useState(false)
    const [error, setError] = useState('')
    const viewport = React.useRef(null)
    const drag = React.useRef(null)
    const pending = React.useRef('')
    const [size, setSize] = useState([900, 400])
    const foldable = useMemo(
      () => summarizeFoldableTracks(data, data.filter?.branches || []), [data])
    const {focusedNames, names: foldableNames} = foldable
    const foldedNames = useMemo(() => new Set(foldMerged
      ? foldableNames.filter(name => !focusedNames.has(name)) : []),
    [foldMerged, foldableNames, focusedNames])
    const model = useMemo(() => ({
      ...data,
      lanes: foldMerged
        ? data.lanes.filter(lane => !foldedNames.has(lane.branch)) : data.lanes,
      refs: data.refs.filter(ref => {
        if (focusedNames.size > 0 && ref.group !== 'tag' && !focusedNames.has(ref.name)) {
          return false
        }
        if (foldMerged && ref.group === 'branch' && foldedNames.has(ref.name)) return false
        if (foldMerged && ref.group === 'remote' && foldedNames.has(ref.name)) return false
        return true
      }),
    }), [data, foldMerged, foldedNames, focusedNames])
    const displayCommits = useMemo(() => foldMerged
      ? foldMergedTracks(page.commits, model) : page.commits, [foldMerged, page, model])
    const layout = useMemo(() => topologyLayout(displayCommits, model, expanded, collapseCommits),
      [displayCommits, model, expanded, collapseCommits])
    const {nodes, edges, columns, rows} = layout
    const squashLinks = useMemo(() => squashMergeLinks(
      page.commits, githubPulls, data.merge_records || [],
    ).filter(link => nodes.has(link.sourceSha) && nodes.has(link.targetSha)),
    [page.commits, githubPulls, data.merge_records, nodes])
    const branches = [data.primary, ...(data.all_lanes || data.lanes || [])].filter(Boolean)
    const rowGap = rows > 4 ? 112 : 154
    const height = rows * rowGap + 48
    const fitY = Math.max(.65, Math.min(1, (size[1] - 80) / height))
    const gap = Math.max(52, Math.min(108, (size[0] / fitY - 443) / Math.max(1, columns)))
    const width = columns * gap + 443
    const x = n => 110 + n.column * gap
    const y = n => 88 + n.row * rowGap
    const edgeObstacles = useMemo(() => edges.flatMap(edge =>
      [.12, .22, .32, .42, .52, .62, .72, .82, .9].map(t => edgePointAt(edge, t))),
    [edges, gap])
    const localBranches = data.refs.filter(ref => ref.group === 'branch').map(ref => ref.name)
    const current = nodes.get(hover) || nodes.get(focus)
    const active = nodes.get(focus) || nodes.values().next().value
    useEffect(() => {
      const el = viewport.current
      const observer = new ResizeObserver(() => setSize([el.clientWidth, el.clientHeight]))
      observer.observe(el)
      return () => observer.disconnect()
    }, [])
    function center(n, scale = zoom) {
      setCamera({left: size[0] / 2 - (n ? x(n) : width / 2) * scale,
        top: size[1] / 2 - (n ? y(n) : height / 2 + 14) * scale, zoom: scale})
    }

    function fit() {
      const scale = Math.min(1.25, size[0] / width, (size[1] - 80) / height)
      center(scale < .49 ? active : null, scale < .49 ? .85 : scale)
    }

    function magnify(factor, px = size[0] / 2, py = size[1] / 2) {
      setCamera(old => {
        const scale = Math.min(3, Math.max(.25, old.zoom * factor))
        return {zoom: scale, left: px - (px - old.left) * scale / old.zoom,
          top: py - (py - old.top) * scale / old.zoom}
      })
    }

    useEffect(() => {
      if (pending.current && nodes.has(pending.current)) center(nodes.get(pending.current))
      else fit()
      pending.current = ''
    }, [size, layout])
    useEffect(() => {
      const el = viewport.current
      function wheel(e) {
        e.preventDefault()
        const rect = el.getBoundingClientRect()
        magnify(Math.exp(-Math.max(-200, Math.min(200, e.deltaY)) * .0018),
          e.clientX - rect.left, e.clientY - rect.top)
      }
      el.addEventListener('wheel', wheel, {passive: false})
      return () => el.removeEventListener('wheel', wheel)
    }, [])

    async function loadMore(target) {
      if (loading) return
      setLoading(true)
      setError('')
      try {
        let next = page
        do {
          const result = await request('/git/graph' + withRepo(repo, {skip: next.commits.length}))
          next = {...result, commits: next.commits.concat(result.commits)}
        } while (target && next.truncated && !next.commits.some(c => c.sha === target)
          && next.commits.length < page.commits.length + 1500)
        pending.current = target || ''
        setPage(next)
        if (target && !next.commits.some(c => c.sha === target))
          setError('定位点超出已加载的历史范围，可继续加载或打开提交详情。')
      } catch (problem) { setError(String(problem)) }
      finally { setLoading(false) }
    }

    function locate(sha, open = false) {
      setError('')
      setFocus(sha)
      setHover('')
      const n = nodes.get(sha)
      setPanel(false)
      if (n) center(n)
      else if (page.truncated) loadMore(sha)
      if (open) onSelect(sha)
    }

    function edge({parent, child, merge}) {
      const a = x(parent), b = x(child), u = y(parent), v = y(child)
      const selected = hover && (hover === parent.sha || hover === child.sha)
      const stroke = merge ? parent.color : child.color
      const bend = Math.min(94, (b - a) * .38)
      const d = u === v ? `M${a},${u} H${b}` :
        `M${a},${u} C${a + bend},${u} ${b - bend},${v} ${b},${v}`
      return h('g', {key: parent.sha + child.sha, opacity: hover && !selected ? .24 : 1},
        h('path', {d, stroke: '#f4f9ff', strokeWidth: selected ? 10 : 7, fill: 'none'}),
        h('path', {d, stroke, strokeWidth: selected ? 6 : 4, fill: 'none'}),
        (selected || u !== v) && h('path', {fill: stroke,
          d: `M${b-10},${v} l-11,-6 v12 Z`, transform:
            `rotate(${Math.atan2(v-u, b-a)*30} ${b} ${v})`}))
    }

    function edgePointAt({parent, child}, t) {
      const a = x(parent), b = x(child), u = y(parent), v = y(child)
      if (u === v) return [a + (b - a) * t, u]
      const bend = Math.min(94, (b - a) * .38)
      const rest = 1 - t
      return [
        rest ** 3 * a + 3 * rest ** 2 * t * (a + bend)
          + 3 * rest * t ** 2 * (b - bend) + t ** 3 * b,
        rest ** 3 * u + 3 * rest ** 2 * t * u
          + 3 * rest * t ** 2 * v + t ** 3 * v,
      ]
    }

    function chooseSquashCurve(source, target) {
      const a = x(source), b = x(target), u = y(source), v = y(target)
      const dx = b - a, dy = v - u
      const length = Math.hypot(dx, dy) || 1
      const normalX = dy / length, normalY = -dx / length
      const base = Math.min(88, Math.max(44, length * .2))
      const nodePoints = [...nodes.values()]
        .filter(item => item.sha !== source.sha && item.sha !== target.sha)
        .map(item => [x(item), y(item)])
      let best = null
      let bestScore = -Infinity
      for (const sign of [1, -1]) {
        for (const factor of [1, 1.35, 1.7]) {
          const bend = Math.min(132, base * factor)
          const cx = (a + b) / 2 + normalX * bend * sign
          const cy = (u + v) / 2 + normalY * bend * sign
          let edgeDistance = Infinity
          let nodeDistance = Infinity
          for (const t of [.18, .28, .38, .48, .58, .68, .78, .86]) {
            const rest = 1 - t
            const px = rest * rest * a + 2 * rest * t * cx + t * t * b
            const py = rest * rest * u + 2 * rest * t * cy + t * t * v
            for (const [ox, oy] of edgeObstacles) {
              edgeDistance = Math.min(edgeDistance, Math.hypot(px - ox, py - oy))
            }
            for (const [ox, oy] of nodePoints) {
              nodeDistance = Math.min(nodeDistance, Math.hypot(px - ox, py - oy))
            }
          }
          const score = Math.min(edgeDistance, nodeDistance * .8) - factor * 2
          if (score > bestScore) {
            bestScore = score
            best = {cx, cy}
          }
        }
      }
      return best
    }

    function squashEdge(link) {
      const source = nodes.get(link.sourceSha)
      const target = nodes.get(link.targetSha)
      if (!source || !target) return null
      const a = x(source), b = x(target), u = y(source), v = y(target)
      const {cx, cy} = chooseSquashCurve(source, target)
      const startDx = cx - a, startDy = cy - u
      const startLength = Math.hypot(startDx, startDy) || 1
      const sx = a + (startDx / startLength) * 10
      const sy = u + (startDy / startLength) * 10
      const endDx = b - cx, endDy = v - cy
      const endLength = Math.hypot(endDx, endDy) || 1
      const ux = endDx / endLength, uy = endDy / endLength
      const endX = b - ux * 20, endY = v - uy * 20
      const tipX = b - ux * 9, tipY = v - uy * 9
      const px = -uy, py = ux
      const t = .56, rest = 1 - t
      const labelX = rest * rest * a + 2 * rest * t * cx + t * t * b
      const labelY = rest * rest * u + 2 * rest * t * cy + t * t * v
      const pillWidth = Math.max(100, link.label.length * 7 + 20)
      const d = `M${sx},${sy} Q${cx},${cy} ${endX},${endY}`
      const arrow = `${tipX},${tipY} ${endX + px * 4.6},${endY + py * 4.6} `
        + `${endX - px * 4.6},${endY - py * 4.6}`
      return h('g', {key: link.key, className: 'gt-squash-link'},
        h('title', null, `${link.label} · ${source.short} → ${target.short}`),
        h('path', {className: 'gt-squash-halo', d}),
        h('path', {className: 'gt-squash-path', d}),
        h('polygon', {className: 'gt-squash-arrow', points: arrow}),
        h('g', {className: 'gt-squash-pill'},
          h('rect', {x: labelX - pillWidth / 2, y: labelY - 11,
            width: pillWidth, height: 22, rx: 8}),
          h('text', {x: labelX, y: labelY + 4, textAnchor: 'middle'}, link.label)))
    }

    function openBranchMenu(branch, event) {
      event.preventDefault()
      event.stopPropagation()
      const rect = event.currentTarget.getBoundingClientRect()
      const contextual = event.type === 'contextmenu'
      const x = contextual ? event.clientX : rect.left
      const y = contextual ? event.clientY : rect.bottom + 4
      onContext({type: 'branch', branch, x, y})
    }

    function node(n) {
      if (n.folded) return h('button', {key: n.sha, className: 'gt-fold',
        style: {left: x(n), top: y(n), '--track': n.color},
        title: '展开 ' + n.folded.length + ' 条连续提交',
        onClick: () => setExpanded(old => new Set([...old, n.sha]))}, '+' + n.folded.length)
      const adjacent = hover && (current?.children.includes(n.sha) || current?.parents.includes(n.sha))
      const head = n.sha === data.head.sha
      const fork = n.children.length > 1
      const merge = n.parents.length > 1
      const refSummary = summarizeRefs(n.labels, 3)
      const refByName = new Map((n.labels || [])
        .filter(ref => ref?.name).map(ref => [ref.name, ref]))
      const refs = refSummary.all
      const trees = n.trees.map(w => w.label)
      const flags = [head && 'HEAD', fork && '分叉', merge && '合并'].filter(Boolean)
      const relation = current?.parents.includes(n.sha) ? '父提交' : '子提交'
      const label = [...refs, ...trees]
      const title = [...flags, ...label, n.short, n.subject, n.author, dateText(n.created)].join(' · ')
      return h('div', {key: n.sha,
        className: 'gt-dot' + (!n.children.length ? ' terminal' : '') + (adjacent ? ' adjacent' : '') + (head ? ' head' : '') + (focus === n.sha ? ' focused' : ''),
        style: {left: x(n), top: y(n), '--track': n.color},
        onMouseEnter: () => setHover(n.sha), onMouseLeave: () => setHover(''),
        onFocus: e => { if (e.target.matches(':focus-visible')) { center(n); setHover(n.sha) } }, onBlur: () => setHover(''),
        onClick: () => { setFocus(n.sha); onSelect(n.sha) },
        onContextMenu: event => {
          event.preventDefault()
          event.stopPropagation()
          onContext({type: 'commit', sha: n.sha, x: event.clientX, y: event.clientY})
        }},
        h('button', {type: 'button', className: 'gt-dot-btn', title, 'aria-label': title},
          h('i', {className: merge ? 'merge' : fork ? 'fork' : ''})),
        label.length > 0 && h('span', {className: 'gt-pin'},
          refSummary.names.length > 0
            ? h('span', {className: 'gt-pin-refs'},
              ...refSummary.names.map(name => {
                const group = refByName.get(name)?.group || 'branch'
                if (group !== 'branch') {
                  return h('b', {key: name, className: group}, name)
                }
                return h('button', {
                  key: name, type: 'button', className: 'gt-pin-ref',
                  title: `操作分支 ${name}`, 'aria-label': `操作分支 ${name}`,
                  'aria-haspopup': 'menu',
                  onClick: event => openBranchMenu(name, event),
                  onContextMenu: event => openBranchMenu(name, event),
                }, h('b', {className: group}, name))
              }),
              refSummary.extra > 0 && h('small', null, `另有 ${refSummary.extra} 个引用`))
            : h('b', null, '分离 HEAD'),
          trees.length > 0 && h('small', {className: 'gt-pin-trees'}, trees.join(' · '))),
        (adjacent || flags.length > 0 || focus === n.sha) && h('span', {className: 'gt-flag'},
          adjacent ? relation : flags.join(' · ') || n.short))
    }

    function card(lane) {
      const trees = data.worktrees.filter(w => w.branch === lane.branch)
      const same = lane.sha === data.main_sha
      const main = lane === data.primary
      const rebaseReady = trees.some(wt => wt.dirty === 0 && !wt.locked && !wt.bare)
      const mergeTargets = localBranches.filter(name => name !== lane.branch
        && data.worktrees.some(wt => wt.branch === name && wt.dirty === 0 && !wt.locked && !wt.bare))
      const base = same ? '与主线同点' : lane.merged ? '主线已包含' : !lane.fork ? '无共同祖先'
        : lane.fork === data.main_sha ? '基于主线顶端' : '共同祖先'
      const branchPrs = githubPulls.filter(pr => pr.state === 'open'
        && !pr.merged && pr.head?.ref === lane.branch
        && (!originRepoName || !pr.head?.repo
          || pr.head.repo.toLowerCase() === originRepoName.toLowerCase()))
      const prAction = prNeedsUpstream
        ? () => onOpenGitHub?.('list')
        : branchPrs.length
          ? () => onOpenGitHub?.('detail', {number: branchPrs[0].number})
          : lane.branch === data.main
            ? () => onOpenGitHub?.('list')
            : () => onOpenGitHub?.('create', {branch: lane.branch})
      const prLabel = prNeedsUpstream ? '配置原始仓库'
        : branchPrs.length ? `PR #${branchPrs[0].number}`
          : lane.branch === data.main ? 'Pull Requests' : '创建 PR'
      return h('article', {key: lane.branch, className: 'gt-card' + (lane.sha === focus ? ' selected' : ''),
        style: {'--track': nodes.get(lane.sha)?.color || lane.color},
        onContextMenu: event => {
          event.preventDefault()
          event.stopPropagation()
          onContext({type: 'branch', branch: lane.branch, x: event.clientX, y: event.clientY})
        }},
        h('div', {className: 'gt-card-head'},
          h('button', {className: 'gt-name', title: lane.branch, onClick: () => locate(lane.sha)},
            icons.branch, h('span', null, lane.branch)),
          h('button', {className: 'gt-hash', onClick: () => locate(lane.sha, true)}, lane.short)),
        h('div', {className: 'gt-card-track'}, main ? '集成主线' : base,
          !main && !same && lane.fork && h('button', {className: 'gt-hash',
            title: '定位与 ' + data.main + ' 的共同祖先并查看提交',
            onClick: () => locate(lane.fork, true)}, lane.fork_short),
          !main && h('span', null, `↑${lane.ahead} ↓${lane.behind}`)),
        h('div', {className: 'gt-card-upstream', title: '相对本地记录的上游状态'}, lane.upstream
          ? `${lane.upstream}  ↑${lane.up_ahead} ↓${lane.up_behind}` : '未设置上游'),
        trees.map(treeLink),
        branchPrs.length > 0 && h('div', {className: 'gt-card-prs'},
          ...branchPrs.slice(0, 2).map(pr => {
            const ci = pr.checks ? ciMeta(ciState(pr.checks)) : null
            const ciText = pr.checks ? ciSummaryText(pr.checks) : ''
            return h('button', {key: pr.number,
              type: 'button', className: 'gt-pr-badge',
              title: ciText ? `${pr.title} · ${ciText}` : pr.title,
              onClick: () => onOpenGitHub?.('detail', {number: pr.number})},
            `PR #${pr.number}`, h('small', null, pr.draft ? '草稿' : '打开'),
            ci && h('small', {className: `gt-pr-ci ${ci.tone}`}, ci.short))
          })),
        h('div', {className: 'gt-card-actions'},
          !main && btn('合并', () => onManage(lane, 'merge'), {size: 'sm', disabled: !mergeTargets.length,
            title: mergeTargets.length ? '合并到另一个有干净工作树的分支'
              : '没有其他带干净工作树的目标分支'}),
          !main && btn('变基', () => onManage(lane, 'rebase'), {size: 'sm', disabled: !rebaseReady,
            title: rebaseReady ? '把当前分支变基到另一个分支'
              : 'Rebase 需要源分支有干净的已检出工作树'}),
          btn('同步', () => onSyncBranch?.(lane.branch), {size: 'sm',
            title: '同步本地分支与远端上游，自动拉取或推送，分叉时停止'}),
          h('button', {
            type: 'button', className: 'gt-card-more-btn',
            'aria-expanded': expandedCard === lane.branch,
            'aria-label': `更多分支操作 ${lane.branch}`, title: '更多分支操作',
            onClick: () => setExpandedCard(current => current === lane.branch ? '' : lane.branch),
          }, '更多')),
        h(JellyCollapse, {open: expandedCard === lane.branch},
          h('div', {className: 'gt-card-more-actions'},
            btn('Push 到远端', () => onPush?.(lane), {size: 'sm',
              title: '推送当前分支到远端'}),
            data.remote && btn(prLabel, prAction, {size: 'sm'}),
            forkReady && btn('Fork 同步', () => onOpenForkSync?.(lane.branch), {size: 'sm',
              title: '将上游仓库同步到个人 Fork（upstream → origin），仅快进，不强推'}),
            btn('编辑', () => onEdit(lane), {size: 'sm', title: lane.note || '编辑负责人、状态与备注'}),
            !main && btn('删除', () => onManage(lane, 'delete'), {size: 'sm', className: 'gt-danger'}))),
        h('div', {className: 'gt-card-owner', title: lane.note || '负责人、状态与备注'},
          h('span', null, lane.agent ? `${lane.agent} · ` : '', statusLabel(lane.status)),
          lane.note && h('small', null, lane.note)))
    }

    function treeLink(wt) {
      const state = [wt.dirty == null ? '不可用' : wt.dirty ? `${wt.dirty} 项改动` : '干净',
        wt.ahead || wt.behind ? `↑${wt.ahead} ↓${wt.behind}` : '',
        wt.base ? `目标 ${wt.base}` : '',
        wt.operation ? `正在 ${wt.operation}` : '',
        wt.agent ? wt.agent : wt.status ? statusLabel(wt.status) : '',
      ].filter(Boolean).join(' · ')
      return h('button', {key: wt.path, className: 'gt-wt',
        title: state ? `${wt.path} · ${state}` : wt.path,
        disabled: !wt.head || !/[^0]/.test(wt.head),
        onClick: () => locate(wt.head, true),
        onContextMenu: event => {
          event.preventDefault()
          event.stopPropagation()
          onContext({type: 'worktree', path: wt.path, x: event.clientX, y: event.clientY})
        }}, icons.folder,
        h('span', null,
          h('b', null, wt.label, ' · ',
            wt.detached ? '分离 HEAD' : wt.branch || '分离 HEAD',
            wt.locked ? ' · 锁定' : ''),
          h('small', null, state),
          h('small', null, wt.path)))
    }

    return h('div', {className: 'gt-space'},
      h('div', {className: 'gt-map'},
        h('div', {className: 'gt-key'},
          h('span', null, '旧 → 新'), h('span', null, '主线 · ', data.main),
          squashLinks.length > 0 && h('span', {className: 'gt-key-squash'},
            '虚线 · Squash 合入'),
          h('span', null, '拖动画布 · 滚轮缩放')),
        h('div', {className: 'gt-controls'},
          btn('−', () => magnify(1/1.2), {size: 'sm', 'aria-label': '缩小'}),
          btn(Math.round(zoom * 100) + '%', () => magnify(1 / zoom), {size: 'sm', title: '重置缩放'}),
          btn('+', () => magnify(1.2), {size: 'sm', 'aria-label': '放大'})),
        h('div', {className: 'gt-tools'},
          btn(null, () => locate(data.head.sha), {size: 'sm', disabled: !data.head.sha,
            icon: glyph('M3 12h4m10 0h4M12 3v4m0 10v4M5 12a7 7 0 1 0 14 0 7 7 0 1 0-14 0M11 12h2'),
            title: '定位 HEAD', 'aria-label': '定位 HEAD'}),
          btn(null, fit, {size: 'sm', title: '恢复视图', 'aria-label': '恢复视图',
            icon: glyph('M4 9V4h5m6 0h5v5m0 6v5h-5m-6 0H4v-5M9 9h6v6H9z')})),
        h('div', {className: 'gt-browser'},
          expanded.size > 0 && btn('收起连续提交', () => setExpanded(new Set()), {size: 'sm'}),
          page.truncated && !filtered && btn(loading ? '加载中…' : '更早提交',
            () => loadMore(), {disabled: loading, size: 'sm'}),
          btn('分支与工作树', () => setPanel(!panel), {className: 'gt-cards-trigger', icon: icons.branch, 'aria-expanded': panel})),
        error && h('p', {className: 'git-error'}, error),
        h('div', {className: 'gt-viewport', ref: viewport,
          onPointerDown: e => {
            if (e.target.closest('button, .gt-dot') || e.button) return
            const el = e.currentTarget
            el.setPointerCapture(e.pointerId)
            drag.current = [left - e.clientX, top - e.clientY]
            setPanel(false)
            onCloseView()
          },
          onPointerMove: e => {
            if (drag.current && (e.buttons & 1)) setCamera({zoom, left: drag.current[0] + e.clientX, top: drag.current[1] + e.clientY})
          },
          onPointerUp: () => { drag.current = null },
          onPointerCancel: () => { drag.current = null },
          onLostPointerCapture: () => { drag.current = null }},
          nodes.size ? h('div', {className: 'gt-world', style: {width, height, '--pin-scale': Math.max(1, Math.min(1.55, .94 / zoom)), transform: `translate(${left}px,${top}px) scale(${zoom})`}},
            h('svg', {width, height, 'aria-hidden': true},
              edges.map(edge), squashLinks.map(squashEdge)),
            [...nodes.values()].map(node))
            : h('p', {className: 'git-empty'}, '这个仓库还没有提交。')),
        hover && current && h('div', {className: 'gt-preview'},
          h('code', null, current.short), h('strong', null, current.subject),
          h('span', null, current.author, ' · ', dateText(current.created)))),
      preview && h('section', {className: 'gt-virtual-preview'
          + (preview.dry_run ? '' : ' done') + (preview.ok ? ' ok' : ''),
        'aria-label': preview.dry_run ? '集成预览，尚未执行' : '集成执行结果'},
      h('header', {className: 'gt-virtual-head'},
        h('div', null,
          h('strong', null, preview.dry_run ? '虚拟拓扑预览' : '集成执行结果'),
          h('small', null, preview.dry_run
            ? '虚线节点是 Rebase 后的预测状态，尚未写入仓库'
            : '真实结果已刷新到当前 Git 树')),
        h('div', {className: 'gt-virtual-actions'},
          preview.dry_run && btn('返回调整', onPreviewAdjust, {size: 'sm'}),
          preview.dry_run
            ? h(Button, {type: 'button', variant: 'filled', size: 'sm', loading: previewBusy,
              disabled: previewBusy || !preview.ok
                || (preview.shared_warning && !previewShared),
              onClick: onPreviewExecute}, '执行集成')
            : btn('关闭', onPreviewClose, {size: 'sm'}),
          preview.dry_run && btn('取消预览', onPreviewClose, {size: 'sm'}))),
      h('div', {className: 'gt-virtual-legend'},
        h('span', {className: 'gt-virtual-legend-real'}, '真实提交'),
        h('span', {className: 'gt-virtual-legend-ghost'}, '虚线 · 预测提交'),
        h('code', null, '未执行')),
      agentTask || agentBusy || agentError
        ? h(AgentTaskCard, {task: agentTask, busy: agentBusy, error: agentError,
          onRefresh: onAgentRefresh, refreshLabel: '重查风险', compact: true,
          profile, onConfigure, onRun, runBusy, run, onPause})
        : null,
      h('div', {className: 'gt-virtual-body'},
        h('div', {className: 'gt-virtual-base'},
          h('i', {className: 'gt-virtual-real'}),
          h('span', null, `${preview.steps[0]?.target || data.main} 当前顶端`),
          h('code', null, preview.steps[0]?.target_short || data.primary?.short || '')),
        ...preview.steps.map(step => {
          const lane = data.lanes.find(item => item.branch === step.source_branch)
          const color = lane?.color || data.primary?.color || '#4f7fbf'
          const commits = step.preview_commits || []
          const visible = commits.slice(0, 8)
          const extra = commits.length - visible.length
          const status = step.status === 'success' ? '已快进合并'
            : step.status === 'conflict' ? '冲突暂停'
              : step.status === 'failed' ? '失败' : ''
          return h('article', {key: step.index,
            className: 'gt-virtual-step' + (step.ready === false ? ' blocked' : '')
              + (status ? ' result' : ''), style: {'--track': color}},
          h('div', {className: 'gt-virtual-step-head'},
            h('b', null, `${step.index}. ${step.label || step.path}`),
            h('span', null, step.source_branch || '分离 HEAD', ' → ', step.target)),
          !step.ready && !step.status
            ? h('p', {className: 'gt-virtual-reason'}, step.reason)
            : h('div', {className: 'gt-virtual-track'},
              h('i', {className: 'gt-virtual-start'}),
              h('span', {className: 'gt-virtual-line'}),
              ...visible.map((commit, index) => h('i', {key: commit.short + index,
                className: 'gt-virtual-node', title: `${commit.short} ${commit.subject}`},
              h('em', null, index + 1))),
              extra > 0 && h('b', {className: 'gt-virtual-more'}, `+${extra}`),
              h('span', {className: 'gt-virtual-tip'}, '预测',
                h('small', null, `${commits.length} 个提交`))),
          h('div', {className: 'gt-virtual-step-foot'},
            h('span', null, step.status
              ? `${status}${step.message ? ` · ${step.message}` : ''}`
              : step.ready === false ? '尚未就绪'
                : `Rebase 到 ${step.target} 后快进 ${commits.length} 个提交`),
            step.source_sha && h('code', null, step.source_sha.slice(0, 7),
              ' → ', step.target)))
        })),
      preview.shared_warning && preview.dry_run
        && h('label', {className: 'git-force gt-virtual-shared'},
          h('input', {type: 'checkbox', checked: !!previewShared,
            onChange: onPreviewShared}),
          '源分支已有远端引用；确认这次 Rebase 只会重写自己的共享历史'),
      preview.reason && h('p', {className: 'git-op-warning'}, preview.reason),
      previewError && h('p', {className: 'git-error', role: 'alert'}, previewError),
      previewBusy && h('p', {className: 'gt-virtual-busy'}, '正在执行 Git 操作…')),
      cardsMotion.present && h('div', {ref: cardsMotion.ref, className: 'gt-cards', role: 'region', 'aria-label': '分支与工作树',
        style: cardsMotion.exiting ? {pointerEvents: 'none'} : undefined},
        h('div', {className: 'gt-cards-head'},
          h('div', null,
            h('strong', null, '分支与工作树'),
            h('small', null, '点击定位 · 点击编号查看提交')),
          btn(null, () => setPanel(false), {size: 'sm', icon: icons.close,
            'aria-label': '关闭分支与工作树面板'})),
        branches.map(card),
        data.worktrees.filter(w => !branches.some(l => l.branch === w.branch)
          && !foldedNames.has(w.branch)).map(w =>
          h('article', {className: 'gt-card', key: w.path},
            h('strong', null, w.branch || '分离 HEAD', ' · ', w.short), treeLink(w))),
        data.refs.filter(r => r.group === 'remote' && !foldedNames.has(r.name)).map(r =>
          h('article', {className: 'gt-card remote', key: 'remote:' + r.name},
            h('button', {className: 'gt-name', title: r.name, onClick: () => locate(r.sha)}, icons.branch, h('span', null, r.name)),
            h('div', null, '远端跟踪', h('button', {className: 'gt-hash',
              onClick: () => locate(r.sha, true)}, r.short))))))
  }

  function History({repo, topo}) {
    const [ref, setRef] = useState('')
    const [query, setQuery] = useState('')
    const [skip, setSkip] = useState(0)
    const [data, setData] = useState(null)
    const [selected, setSelected] = useState('')
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    const [tick, setTick] = useState(0)
    const detail = useCommitDetail(repo, selected, tick)

    useEffect(() => {
      let live = true
      const timer = window.setTimeout(async () => {
        setBusy(true)
        setError('')
        try {
          const params = {limit: 80, skip, ref, query: query.trim()}
          const result = await request('/git/commits' + withRepo(repo, params))
          if (!live) return
          setData(old => skip && old ? {...result, commits: [...old.commits, ...result.commits]} : result)
          setSelected(current => skip || result.commits.some(item => item.sha === current)
            ? current : result.commits[0]?.sha || '')
        } catch (problem) {
          if (live) setError(String(problem))
        } finally {
          if (live) setBusy(false)
        }
      }, query.trim() ? 260 : 0)
      return () => { live = false; window.clearTimeout(timer) }
    }, [repo, ref, query, skip, tick])

    const layout = useMemo(() => layoutGraph(data?.commits || []), [data])
    const branchContext = useMemo(() => commitBranchContext(topo, selected), [topo, selected])
    const laneCount = Math.max(layout.width, 1)
    const graphWidth = laneCount * LANE_WIDTH
    const refItems = useMemo(() => {
      const items = [{value: '', label: '全部引用'}]
      for (const item of topo?.refs || []) {
        const prefix = item.group === 'branch' ? 'refs/heads/'
          : item.group === 'remote' ? 'refs/remotes/' : 'refs/tags/'
        items.push({value: prefix + item.name, label: `${refKind(item)} · ${item.name}`})
      }
      return items
    }, [topo])

    return h('div', {className: 'git-workbench'},
      h('section', {className: 'git-panel git-history'},
        h('div', {className: 'git-toolbar'},
          h(Choice, {items: refItems, value: ref, onValueChange: v => { setSkip(0); setRef(v) },
            'aria-label': '筛选分支或标签'}),
          h(SearchField, {className: 'git-filter', value: query, onValueChange: v => { setSkip(0); setQuery(v) },
            placeholder: '搜索最近 1000 条提交、作者或引用…', 'aria-label': '搜索提交'}),
          btn(null, () => { setSkip(0); setTick(value => value + 1) }, {size: 'sm', icon: icons.refresh,
            'aria-label': '刷新 Git 历史', title: '刷新 Git 历史'})),
        error && h('p', {className: 'git-error', role: 'alert'}, error),
        !data && busy && h('p', {className: 'git-empty'}, '正在读取 Git 历史…'),
        data && !data.commits.length && h('p', {className: 'git-empty'}, '没有匹配的提交。'),
        data && data.commits.length > 0 && h('div', {className: 'git-graph-scroll'},
          h('div', {className: 'git-graph history', style: {'--git-lane-width': `${LANE_WIDTH}px`,
            '--git-graph-width': `${graphWidth}px`, '--git-row-height': `${ROW_HEIGHT}px`}},
          ...layout.rows.map(row => h('button', {key: row.sha, type: 'button',
            className: 'git-graph-row' + (selected === row.sha ? ' chosen' : ''),
            onClick: () => setSelected(row.sha), title: row.subject},
          h(RowGraph, {row, width: graphWidth, head: row.sha === topo?.head?.sha, laneCount}),
          h('span', {className: 'git-row-main'},
            h('span', {className: 'git-row-subject'}, row.subject),
            h('span', {className: 'git-row-meta'},
              h('code', null, row.short),
              h('span', null, row.author),
              h('span', null, dateText(row.created)))),
          h('span', {className: 'git-row-refs'},
            ...row.refs.map((item, index) => h(RefBadge, {key: index, item,
              current: item.group === 'branch' && item.name === topo?.head?.branch}))))))),
        data?.has_more && h('div', {className: 'git-more'},
          btn('加载更多提交', () => setSkip(data.commits.length), {size: 'md', disabled: busy})),
      ),
      h(CommitDetail, {...detail, branchContext, onSelect: setSelected,
        onClose: () => setSelected('')}))
  }

  function Topology({repo, data, focus, focusMode, scope, onFocus, onScope,
    onChanged, onNotify, onOpenPath, onSelectCommit, selectedCommit, models,
    githubPulls = [], onOpenGitHub, originRepoName = '', onOpenForkSync,
    forkReady = false, prNeedsUpstream = false, active = true, actionsRef}) {
    const [page, setPage] = useState(data.graph)
    useEffect(() => { setPage(data.graph) }, [data.graph])
    const [editing, setEditing] = useState(null)
    const [form, setForm] = useState({agent: '', status: 'developing', note: ''})
    const [saving, setSaving] = useState(false)
    const [error, setError] = useState('')
    const [managing, setManaging] = useState(null)
    const [operation, setOperation] = useState('merge')
    const [target, setTarget] = useState('')
    const [deleteForce, setDeleteForce] = useState(false)
    const [actionBusy, setActionBusy] = useState(false)
    const [actionError, setActionError] = useState('')
    const [gitState, setGitState] = useState(null)
    const [conflictOpen, setConflictOpen] = useState(false)
    const [conflictPath, setConflictPath] = useState('')
    const [manualOpen, setManualOpen] = useState(false)
    const [conflictMore, setConflictMore] = useState(false)
    const [conflictFile, setConflictFile] = useState('')
    const [conflictDetail, setConflictDetail] = useState(null)
    const [conflictBusy, setConflictBusy] = useState(false)
    const [conflictActing, setConflictActing] = useState(false)
    const [conflictError, setConflictError] = useState('')
    const [logOpen, setLogOpen] = useState(false)
    const [logData, setLogData] = useState([])
    const [reflogData, setReflogData] = useState(null)
    const [logBusy, setLogBusy] = useState(false)
    const [logActing, setLogActing] = useState(false)
    const [logError, setLogError] = useState('')
    const [batchOpen, setBatchOpen] = useState(false)
    const [batchMode, setBatchMode] = useState('rebase')
    const [batchSelected, setBatchSelected] = useState([])
    const [batchPreview, setBatchPreview] = useState(null)
    const [batchBusy, setBatchBusy] = useState(false)
    const [batchError, setBatchError] = useState('')
    const [createOpen, setCreateOpen] = useState(false)
    const [createStart, setCreateStart] = useState('')
    const [createName, setCreateName] = useState('')
    const [menu, setMenu] = useState(null)
    const lastMenuRef = useRef(menu)
    if (menu) lastMenuRef.current = menu
    const activeMenu = menu || lastMenuRef.current
    const menuOriginRect = activeMenu ? {left: activeMenu.x, top: activeMenu.y, width: 16, height: 16} : undefined
    const contextMenuMotion = useAnimatedPresence(React, !!menu, {mode: 'popover', originRect: menuOriginRect})
    const [commitOpen, setCommitOpen] = useState(false)
    const [commitForm, setCommitForm] = useState({path: '', message: '', selected: []})
    const [commitFiles, setCommitFiles] = useState([])
    const [commitLoading, setCommitLoading] = useState(false)
    const [commitLoadError, setCommitLoadError] = useState('')
    const [ignoreOpen, setIgnoreOpen] = useState(false)
    const [ignoreMode, setIgnoreMode] = useState('files')
    const [ignoreSelected, setIgnoreSelected] = useState([])
    const [ignoreContent, setIgnoreContent] = useState('')
    const [ignoreLoading, setIgnoreLoading] = useState(false)
    const [ignoreSaving, setIgnoreSaving] = useState(false)
    const [ignoreError, setIgnoreError] = useState('')
    const commitMessageRef = useRef(null)
    const [fetchOpen, setFetchOpen] = useState(false)
    const [fetchForm, setFetchForm] = useState({remote: 'origin', prune: true})
    const [pushOpen, setPushOpen] = useState(false)
    const [pushForm, setPushForm] = useState({branch: '', remote: 'origin', force: false})
    const [syncOpen, setSyncOpen] = useState(false)
    const [syncForm, setSyncForm] = useState({
      branch: '', remote: 'origin', direction: 'both',
    })
    const [syncBusy, setSyncBusy] = useState(false)
    const [syncError, setSyncError] = useState('')
    const [syncResult, setSyncResult] = useState(null)
    const [mainSyncBusy, setMainSyncBusy] = useState(false)
    const [syncRemoteBranches, setSyncRemoteBranches] = useState([])
    const [syncRemoteNotice, setSyncRemoteNotice] = useState('')
    const [worktreeOpen, setWorktreeOpen] = useState(false)
    const [worktreeAction, setWorktreeAction] = useState(null)
    const [deleteJobs, setDeleteJobs] = useState([])
    const [cancellingJobId, setCancellingJobId] = useState('')
    const [worktreeSelected, setWorktreeSelected] = useState([])
    const [batchDeleteOpen, setBatchDeleteOpen] = useState(false)
    const [worktreeDeleteConfirmation, setWorktreeDeleteConfirmation] = useState(null)
    const [batchDeleteConfirmations, setBatchDeleteConfirmations] = useState([])
    const [batchDeleteBusy, setBatchDeleteBusy] = useState(false)
    const [batchDeleteError, setBatchDeleteError] = useState('')
    const seenFinishedJobs = useRef(new Set())
    const [switchOpen, setSwitchOpen] = useState(false)
    const [switchTree, setSwitchTree] = useState(null)
    const [switchBranch, setSwitchBranch] = useState('')
    const [switchBusy, setSwitchBusy] = useState(false)
    const [switchError, setSwitchError] = useState('')
    const [worktreeForm, setWorktreeForm] = useState({
      mode: 'branch', path: '', branch: '', base: data.main || '',
      start: data.main || data.head?.branch || 'HEAD', source: data.main || '', strategy: 'auto',
      remote: 'origin',
    })
    const [integrateOpen, setIntegrateOpen] = useState(false)
    const [integrateSelected, setIntegrateSelected] = useState([])
    const [integrateTargets, setIntegrateTargets] = useState({})
    const [integratePreview, setIntegratePreview] = useState(null)
    const [integrateAllowShared, setIntegrateAllowShared] = useState(false)
    const [integrateBusy, setIntegrateBusy] = useState(false)
    const [integrateError, setIntegrateError] = useState('')
    const [integrateResume, setIntegrateResume] = useState(null)
    const [agentAssist, setAgentAssist] = useState(
      () => readDisplayFlag(AGENT_PREFIX + (repo || '__current__'), true))
    const [agentSession] = useState(() => readAgentSession(repo || '__current__'))
    const [agentTask, setAgentTask] = useState(null)
    const [agentBusy, setAgentBusy] = useState(false)
    const [agentError, setAgentError] = useState('')
    const [agentNote, setAgentNote] = useState('')
    const [agentRun, setAgentRun] = useState(null)
    const [agentRunBusy, setAgentRunBusy] = useState(false)
    const [agentPauseBusy, setAgentPauseBusy] = useState(false)
    const profile = models?.active
    const agentConnection = profile ? connectionFor(profile) : null
    const [picked, setPicked] = useState(null)
    const [pickedTarget, setPickedTarget] = useState('')
    const [pushForce, setPushForce] = useState(false)
    const [viewOpen, setViewOpen] = useState(false)
    const viewPanelMotion = useAnimatedPresence(React, viewOpen, {mode: 'popover'})
    const [viewAnchor, setViewAnchor] = useState({
      left: 16, top: 70, bottom: null, maxHeight: '720px',
    })
    const [foldMerged, setFoldMerged] = useState(readFoldMerged)
    const [collapseCommits, setCollapseCommits] = useState(
      () => readDisplayFlag(COLLAPSE_KEY, true))
    const detail = useCommitDetail(repo, selectedCommit, 0)
    const localBranches = data.refs.filter(ref => ref.group === 'branch').map(ref => ref.name)
    const remotes = data.remotes || []
    const worktrees = data.worktrees.filter(item => !item.bare)
    const cleanWorktrees = worktrees.filter(item => item.dirty === 0 && !item.locked)
    const currentTree = worktrees.find(item => item.branch === data.head?.branch) || worktrees[0]
    const commitTarget = worktrees.find(item => item.path === commitForm.path) || currentTree
    const commitBranch = commitTarget?.branch || data.head?.branch || 'HEAD'
    const commitSelectedSet = new Set(commitForm.selected)
    const commitSelectedCount = commitFiles.filter(file => commitSelectedSet.has(file.path)).length
    const commitAllSelected = commitFiles.length > 0 && commitSelectedCount === commitFiles.length
    const commitPartial = commitSelectedCount > 0 && !commitAllSelected
    const commitRemaining = Math.max(0, commitFiles.length - commitSelectedCount)
    const ignoreCandidates = ignoreCandidateFiles(commitFiles)
    const ignoreSelectedSet = new Set(ignoreSelected)
    const commitDisabled = actionBusy || commitLoading || !!commitLoadError
      || ignoreOpen || !commitFiles.length || !commitSelectedCount
      || !commitForm.message.trim()
    const worktreeItems = worktrees.map(item => ({
      value: item.path,
      label: `${item.label} · ${item.branch || '分离 HEAD'}`,
    }))
    const remoteItems = remotes.map(name => ({value: name, label: name}))
    const branchItems = localBranches.map(name => ({value: name, label: name}))
    const switchBranchItems = switchableBranches(
      switchTree, worktrees, localBranches,
    ).map(name => ({value: name, label: name}))
    const switchBlockedReason = !switchTree ? ''
      : switchTree.locked ? '工作树已锁定，解锁后才能切换分支。'
        : switchTree.dirty == null ? '无法读取工作树状态，暂时不能切换分支。'
          : switchTree.dirty > 0
            ? `工作树有 ${switchTree.dirty} 个未提交改动，可以提交，或使用下面的“携带改动切换”。`
            : switchTree.operation ? `工作树正在 ${switchTree.operation}，请先继续或中止。`
              : !switchBranchItems.length ? '没有其他可用的本地分支。' : ''
    const switchCanCarry = !!switchTree && switchTree.dirty > 0
      && !switchTree.locked && !switchTree.operation
      && !!switchBranch && switchBranchItems.some(item => item.value === switchBranch)
    const syncBranchItems = branchSyncItems(
      localBranches, syncRemoteBranches, syncForm.branch,
    )
    const syncBranchLocal = localBranches.includes(syncForm.branch)
    function preferredRemote(branch) {
      const lane = data.lanes.find(item => item.branch === branch)
        || (data.primary?.branch === branch ? data.primary : null)
      const upstream = lane?.upstream || ''
      const matched = remotes.filter(name => upstream.startsWith(name + '/'))
        .sort((a, b) => b.length - a.length)[0]
      return matched || (remotes.includes('origin') ? 'origin' : remotes[0] || '')
    }
    const cleanBranchItems = localBranches.filter(name => cleanWorktrees.some(
      item => item.branch === name)).map(name => ({value: name, label: name}))
    const focusRefs = data.refs.filter(ref => ref.group === 'branch' || ref.group === 'remote')
    const focusSet = new Set(focus)
    const localFocusRefs = focusRefs.filter(ref => ref.group === 'branch')
    const remoteFocusRefs = focusRefs.filter(ref => ref.group === 'remote')
    const focusModeLabel = {solo: '单人开发', remote: '远端协作', all: '全部分支',
      custom: '自定义'}[focusMode] || '自定义'
    const foldSummary = useMemo(() => summarizeFoldableTracks(data, focus), [data, focus])
    const foldableCount = foldSummary.names.length
    const canFoldMerged = focusMode !== 'all' && scope === 'all' && foldableCount > 0
    const activeFoldMerged = foldMerged && focusMode !== 'all' && scope === 'all'
    const viewAdjusted = focusMode !== 'solo' || scope === 'unmerged'
      || !collapseCommits || (!foldMerged && focusMode !== 'all' && scope === 'all')
    const batchBranches = localBranches.filter(name => name !== data.main)
    const batchTrees = worktrees.filter(item => item.dirty === 0 && !item.locked)
    const occupiedBranches = new Set(worktrees.map(item => item.branch).filter(Boolean))
    const availableBranches = localBranches.filter(name => !occupiedBranches.has(name))
    const availableBranchItems = availableBranches.map(name => ({value: name, label: name}))
    const integrationCandidates = worktrees.filter(item => item.head && !item.locked
      && item.dirty === 0 && !item.operation)
    const deletableWorktrees = worktrees.filter(item => item.label !== '主工作树')
    const selectedWorktreeSet = new Set(worktreeSelected)
    const selectedWorktrees = deletableWorktrees.filter(item => selectedWorktreeSet.has(item.path))
    const allWorktreesSelected = deletableWorktrees.length > 0
      && selectedWorktrees.length === deletableWorktrees.length
    const managedTree = managing
      ? worktrees.find(item => item.branch === managing.branch) : null
    const syncLane = data.lanes.find(item => item.branch === syncForm.branch)
      || (data.primary?.branch === syncForm.branch ? data.primary : null)
    const syncUpstream = syncLane?.upstream || ''
    const syncUpstreamMatches = !!syncForm.remote
      && syncUpstream.startsWith(syncForm.remote + '/')
    const conflictLabel = gitState?.in_progress
      ? (gitState.conflict_count ? `冲突 ${gitState.conflict_count}`
        : `${gitState.label}待继续`) : '冲突'
    const conflictContext = conflictDetail?.context || gitState?.context || {}
    const conflictOperation = conflictContext.operation || gitState?.operation || ''
    const conflictActions = {
      merge: {ours: '采用当前分支版本', theirs: '采用被合并分支版本'},
      rebase: {ours: '采用 HEAD 版本', theirs: '采用原始提交版本'},
      'cherry-pick': {ours: '采用当前分支版本', theirs: '采用选中提交侧版本'},
      revert: {ours: '采用当前分支版本', theirs: '采用被回滚提交之前版本'},
    }[conflictOperation] || {ours: '采用我方', theirs: '采用对方'}
    const continueLabel = {
      merge: '继续合并', rebase: '继续 Rebase',
      'cherry-pick': '继续 Cherry-pick', revert: '继续 Revert',
    }[conflictOperation] || '继续操作'
    const operationCopy = {
      merge: {title: '合并分支', submit: '开始合并'},
      rebase: {title: 'Rebase 分支', submit: '开始 Rebase'},
      push: {title: '推送分支',
        submit: managing?.branch === data.head?.branch ? '推送当前分支' : '推送分支'},
      delete: {title: '删除分支', submit: '删除分支'},
    }[operation] || {title: managing?.branch ? `管理 ${managing.branch}` : '',
      submit: '确认执行'}

    useEffect(() => {
      let live = true
      request('/git/state' + withRepo(repo)).then(state => {
        if (live) setGitState(state)
      }).catch(() => {})
      return () => { live = false }
    }, [repo, data.head?.sha, data.dirty])

    useEffect(() => {
      if (!syncOpen || !syncForm.remote) {
        setSyncRemoteBranches([])
        setSyncRemoteNotice('')
        return undefined
      }
      let live = true
      setSyncRemoteBranches([])
      setSyncRemoteNotice('')
      request('/git/remotes/branches' + withRepo(repo, {remote: syncForm.remote}))
        .then(result => {
          if (!live) return
          setSyncRemoteBranches(Array.isArray(result.branches) ? result.branches : [])
        })
        .catch(problem => {
          if (!live) return
          setSyncRemoteBranches([])
          setSyncRemoteNotice(`读取远端分支失败：${problemText(problem)}`)
        })
      return () => { live = false }
    }, [syncOpen, syncForm.remote, repo])

    useEffect(() => {
      if (!commitOpen) return
      let live = true
      setCommitLoading(true)
      setCommitLoadError('')
      setCommitFiles([])
      request('/git/changes' + withRepo(repo, {path: commitForm.path}))
        .then(result => {
          if (!live) return
          const files = Array.isArray(result?.files) ? result.files : []
          setCommitFiles(files)
          setCommitForm(old => old.path === commitForm.path
            ? {...old, selected: files.map(file => file.path)} : old)
        }).catch(problem => {
          if (!live) return
          setCommitFiles([])
          setCommitLoadError(problemText(problem))
        }).finally(() => {
          if (live) setCommitLoading(false)
        })
      return () => { live = false }
    }, [commitOpen, commitForm.path, repo])

    useEffect(() => {
      if (!commitOpen) return
      const frame = requestAnimationFrame(() => {
        const input = commitMessageRef.current
        if (!input || input.disabled) return
        input.focus({preventScroll: true})
        input.setSelectionRange(input.value.length, input.value.length)
      })
      return () => cancelAnimationFrame(frame)
    }, [commitOpen])

    useEffect(() => {
      if (!commitOpen) return
      const calm = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false
      let frame = 0
      let active = null
      function cancelGlide() {
        if (frame) cancelAnimationFrame(frame)
        frame = 0
        active = null
      }
      function glide(now) {
        frame = 0
        if (!active) return
        const node = active.node
        if (!node.isConnected) {
          active = null
          return
        }
        const max = Math.max(0, node.scrollHeight - node.clientHeight)
        const target = Math.min(max, Math.max(0, active.target))
        active.target = target
        const remaining = target - active.position
        if (Math.abs(remaining) < 0.5) {
          node.scrollTop = target
          active = null
          return
        }
        const elapsed = active.time ? Math.min(50, Math.max(1, now - active.time)) : 16
        active.time = now
        active.position += remaining * (1 - Math.exp(-elapsed / 52))
        node.scrollTop = active.position
        frame = requestAnimationFrame(glide)
      }
      function moveTo(node, target) {
        if (calm) {
          cancelGlide()
          node.scrollTop = target
          return
        }
        if (active && active.node !== node) cancelGlide()
        if (!active) active = {node, target, position: node.scrollTop, time: 0}
        else active.target = target
        if (!frame) frame = requestAnimationFrame(glide)
      }
      function wheel(event) {
        if (event.defaultPrevented || event.ctrlKey || event.metaKey
            || event.altKey || event.shiftKey || !event.deltaY) return
        const origin = event.target instanceof Element ? event.target : null
        const dialog = origin?.closest('.git-commit-dialog')
        if (!dialog) return
        let node = origin
        while (node && node !== dialog) {
          if (node.scrollHeight > node.clientHeight + 1) {
            const style = getComputedStyle(node)
            if (/(auto|scroll)/.test(style.overflowY)) {
              const lineHeight = parseFloat(style.lineHeight) || 16
              const delta = event.deltaMode === 1 ? event.deltaY * lineHeight
                : event.deltaMode === 2 ? event.deltaY * node.clientHeight
                  : event.deltaY
              const step = Math.sign(delta) * Math.min(Math.abs(delta) * 1.08, 120)
              const max = Math.max(0, node.scrollHeight - node.clientHeight)
              const activeHere = active && active.node === node
              const from = activeHere ? active.target : node.scrollTop
              const target = Math.min(max, Math.max(0, from + step))
              if (Math.abs(target - from) > 0.5) {
                event.preventDefault()
                moveTo(node, target)
                return
              }
              if (activeHere) {
                event.preventDefault()
                return
              }
            }
          }
          node = node.parentElement
        }
      }
      document.addEventListener('wheel', wheel, {passive: false})
      return () => {
        document.removeEventListener('wheel', wheel)
        cancelGlide()
      }
    }, [commitOpen])

    function refreshState() {
      return request('/git/state' + withRepo(repo)).then(state => {
        setGitState(state)
        return state
      }).catch(() => null)
    }

    useEffect(() => {
      if (!menu) return
      const frame = requestAnimationFrame(() => {
        document.querySelector('.gt-context-menu [role="menuitem"]:not([disabled])')?.focus()
      })
      function close() { setMenu(null) }
      function key(event) { if (event.key === 'Escape') setMenu(null) }
      document.addEventListener('pointerdown', close)
      document.addEventListener('keydown', key)
      return () => {
        cancelAnimationFrame(frame)
        document.removeEventListener('pointerdown', close)
        document.removeEventListener('keydown', key)
      }
    }, [menu])

    useEffect(() => {
      if (!viewOpen) return
      function close(event) {
        if (event.target.closest?.('.gt-view-panel, .gt-view-trigger')) return
        setViewOpen(false)
      }
      function key(event) {
        if (event.key === 'Escape') setViewOpen(false)
      }
      document.addEventListener('pointerdown', close)
      document.addEventListener('keydown', key)
      return () => {
        document.removeEventListener('pointerdown', close)
        document.removeEventListener('keydown', key)
      }
    }, [viewOpen])

    useEffect(() => {
      if (active) return
      setMenu(null)
      setViewOpen(false)
    }, [active])

    function toggleFocus(name, checked) {
      const next = new Set(focus)
      if (checked) {
        if (next.size >= FOCUS_LIMIT) {
          onNotify(`最多同时关注 ${FOCUS_LIMIT} 个分支`)
          return
        }
        next.add(name)
      } else {
        next.delete(name)
      }
      if (!next.size) {
        onFocus({mode: 'all', branches: []})
        return
      }
      onFocus({mode: 'custom',
        branches: focusRefs.map(ref => ref.name).filter(item => next.has(item))})
    }

    function applyFocusPreset(mode) {
      const branches = mode === 'solo' ? soloFocus(data)
        : mode === 'remote' ? remoteFocus(data) : []
      onFocus({mode, branches})
    }

    function resetView() {
      onFocus({mode: 'solo', branches: soloFocus(data)})
      onScope('all')
      setCollapseCommits(true)
      rememberDisplayFlag(COLLAPSE_KEY, true)
      setFoldMerged(true)
      rememberFoldMerged(true)
    }

    function openViewMenu(anchor) {
      const target = anchor?.currentTarget || anchor
      const rect = target?.getBoundingClientRect?.()
        || {left: window.innerWidth - 400, right: window.innerWidth - 12, top: 64, bottom: 64}
      const width = Math.min(380, window.innerWidth - 20)
      const left = Math.max(10, Math.min(rect.left, window.innerWidth - width - 10))
      const spaceBelow = window.innerHeight - rect.bottom - 20
      const spaceAbove = rect.top - 18
      const openAbove = spaceBelow < 360 && spaceAbove > spaceBelow
      const available = openAbove ? spaceAbove : spaceBelow
      const viewportCap = Math.min(520, Math.round(window.innerHeight * 0.68))
      setViewAnchor({
        left,
        top: openAbove ? null : rect.bottom + 8,
        bottom: openAbove ? window.innerHeight - rect.top + 8 : null,
        maxHeight: `${Math.max(180, Math.min(viewportCap, available))}px`,
      })
      setViewOpen(value => !value)
    }

    function viewLabel() {
      const parts = []
      if (focus.length) parts.push(`关注 ${focus.length}`)
      if (scope === 'unmerged') parts.push('仅未合并')
      return parts.length ? `视图 · ${parts.join(' · ')}` : '视图设置'
    }

    function focusGroup(title, refs) {
      if (!refs.length) return null
      return h('div', {className: 'gt-focus-group'},
        h('b', {className: 'gt-focus-group-title'}, title),
        ...refs.map(ref => {
          const checked = focusSet.has(ref.name)
          const disabled = !checked && focus.length >= FOCUS_LIMIT
          return h('label', {key: ref.name,
            className: 'gt-focus-row' + (checked ? ' on' : '') + (disabled ? ' disabled' : '')},
          h('input', {type: 'checkbox', checked, disabled,
            onChange: event => toggleFocus(ref.name, event.target.checked)}),
          h('span', {className: 'gt-focus-name'},
            h('i', {className: 'gt-focus-dot'}),
            h('span', {title: ref.name}, ref.name),
            ref.name === data.main && h('em', null, '集成'),
            ref.name === data.head?.branch && h('em', null, 'HEAD')))
        }))
    }

    function targetItems(source, mode) {
      if (mode === 'checkout') {
        return worktreeItems.filter(item => item.value !== (currentTree?.path || ''))
      }
      if (mode === 'push') return remoteItems
      if (mode === 'delete') return []
      return localBranches.filter(name => name !== source && (mode !== 'merge'
        || cleanWorktrees.some(wt => wt.branch === name))).map(name => ({value: name, label: name}))
    }

    function defaultTarget(source, mode) {
      const names = targetItems(source, mode).map(item => item.value)
      if (mode === 'push') {
        return names.includes('origin') ? 'origin' : names[0] || ''
      }
      if (mode === 'checkout') {
        const preferred = data.primary?.worktree
        return names.includes(preferred) ? preferred : names[0] || ''
      }
      if (names.includes(data.main)) return data.main
      if (names.includes(data.head?.branch)) return data.head.branch
      return names[0] || ''
    }

    function defaultCommitTarget() {
      const names = cleanBranchItems.map(item => item.value)
      if (names.includes(data.main)) return data.main
      if (names.includes(data.head?.branch)) return data.head.branch
      return names[0] || ''
    }

    function openCommit() {
      setCommitForm({path: currentTree?.path || worktrees[0]?.path || '',
        message: '', selected: []})
      setCommitFiles([])
      setCommitLoading(false)
      setCommitLoadError('')
      setIgnoreOpen(false)
      setIgnoreMode('files')
      setIgnoreSelected([])
      setIgnoreContent('')
      setIgnoreLoading(false)
      setIgnoreSaving(false)
      setIgnoreError('')
      setActionError('')
      setCommitOpen(true)
    }

    function changeCommitPath(value) {
      if (value === commitForm.path) return
      setCommitFiles([])
      setCommitLoadError('')
      setIgnoreOpen(false)
      setIgnoreMode('files')
      setIgnoreSelected([])
      setIgnoreContent('')
      setIgnoreLoading(false)
      setIgnoreError('')
      setActionError('')
      setCommitForm(old => ({...old, path: value, selected: []}))
    }

    function openIgnorePicker() {
      if (actionBusy) return
      setIgnoreOpen(true)
      setIgnoreMode('files')
      setIgnoreSelected([])
      setIgnoreContent('')
      setIgnoreLoading(false)
      setIgnoreError('')
    }

    function closeIgnorePanel() {
      setIgnoreOpen(false)
      setIgnoreMode('files')
      setIgnoreSelected([])
      setIgnoreError('')
    }

    function toggleIgnoreFile(path, checked) {
      setIgnoreError('')
      setIgnoreSelected(old => {
        const chosen = new Set(old)
        if (checked) chosen.add(path)
        else chosen.delete(path)
        return ignoreCandidates.map(file => file.path)
          .filter(item => chosen.has(item))
      })
    }

    async function openGitignoreEditor() {
      if (actionBusy || ignoreLoading) return
      setIgnoreOpen(true)
      setIgnoreMode('text')
      setIgnoreSelected([])
      setIgnoreLoading(true)
      setIgnoreContent('')
      setIgnoreError('')
      try {
        const result = await request(
          '/git/gitignore' + withRepo(repo, {path: commitForm.path}),
        )
        setIgnoreContent(result?.content || '')
      } catch (problem) {
        setIgnoreError(problemText(problem))
      } finally {
        setIgnoreLoading(false)
      }
    }

    async function saveGitignore(event) {
      event?.preventDefault()
      if (ignoreSaving || actionBusy) return
      setIgnoreSaving(true)
      setIgnoreError('')
      try {
        const result = await request('/git/gitignore', 'PUT', {
          repo, path: commitForm.path, content: ignoreContent,
        })
        const listing = await request(
          '/git/changes' + withRepo(repo, {path: commitForm.path}),
        )
        const files = Array.isArray(listing?.files) ? listing.files : []
        setCommitFiles(files)
        setCommitForm(old => ({
          ...old, selected: files.map(file => file.path),
        }))
        setIgnoreOpen(false)
        setIgnoreMode('files')
        setIgnoreSelected([])
        const listed = files.some(file => file.path === '.gitignore')
        onNotify(result.changed
          ? `.gitignore 已保存${listed ? '，并已加入本次提交' : ''}`
          : '.gitignore 没有改动')
        if (result.changed) onChanged()
      } catch (problem) {
        setIgnoreError(problemText(problem))
      } finally {
        setIgnoreSaving(false)
      }
    }

    async function saveIgnoreFiles(event) {
      event?.preventDefault()
      if (ignoreSaving || actionBusy) return
      const chosen = ignoreCandidates.map(file => file.path)
        .filter(path => ignoreSelectedSet.has(path))
      if (!chosen.length) {
        setIgnoreError('请至少选择一个要忽略的文件。')
        return
      }
      setIgnoreSaving(true)
      setIgnoreError('')
      try {
        const result = await request('/git/gitignore/files', 'POST', {
          repo, path: commitForm.path, files: chosen,
        })
        const listing = await request(
          '/git/changes' + withRepo(repo, {path: commitForm.path}),
        )
        const files = Array.isArray(listing?.files) ? listing.files : []
        setCommitFiles(files)
        setCommitForm(old => ({
          ...old, selected: files.map(file => file.path),
        }))
        setIgnoreOpen(false)
        setIgnoreMode('files')
        setIgnoreSelected([])
        const count = Array.isArray(result.added) ? result.added.length : chosen.length
        onNotify(`已将 ${count} 个文件加入 .gitignore，提交列表已刷新`)
        onChanged()
      } catch (problem) {
        setIgnoreError(problemText(problem))
      } finally {
        setIgnoreSaving(false)
      }
    }

    function toggleCommitFile(path, checked) {
      setActionError('')
      setCommitForm(old => {
        const chosen = new Set(old.selected)
        if (checked) chosen.add(path)
        else chosen.delete(path)
        return {...old, selected: commitFiles.map(file => file.path)
          .filter(item => chosen.has(item))}
      })
    }

    function toggleCommitAll() {
      setActionError('')
      setCommitForm(old => ({
        ...old,
        selected: commitAllSelected ? [] : commitFiles.map(file => file.path),
      }))
    }

    function openFetch() {
      const remote = remotes.includes('origin') ? 'origin' : remotes[0] || 'origin'
      setFetchForm({remote, prune: true})
      setActionError('')
      setFetchOpen(true)
    }

    function openPush(lane) {
      setPushForm({branch: lane?.branch || data.head?.branch || '', remote:
        remotes.includes('origin') ? 'origin' : remotes[0] || 'origin', force: false})
      setActionError('')
      setPushOpen(true)
    }

    function openBranchSync(branch) {
      const selected = branch || defaultSyncBranch(
        localBranches, data.main || data.head?.branch || '',
      )
      setSyncForm({
        branch: selected,
        remote: preferredRemote(selected),
        direction: 'both',
      })
      setSyncError('')
      setSyncResult(null)
      setSyncOpen(true)
    }

    function openWorktrees(branch = '') {
      setWorktreeAction(null)
      setWorktreeForm({
        mode: 'branch', path: '', branch: '', base: data.main || '',
        start: branch || data.main || data.head?.branch || 'HEAD',
        source: data.main || '', strategy: 'auto',
        remote: remotes.includes('origin') ? 'origin' : remotes[0] || 'origin',
      })
      setWorktreeDeleteConfirmation(null)
      setBatchDeleteConfirmations([])
      setActionError('')
      setWorktreeOpen(true)
    }

    function openWorktreeAction(kind, worktree) {
      setWorktreeAction({kind, worktree})
      setBatchDeleteOpen(false)
      setBatchDeleteError('')
      setWorktreeDeleteConfirmation(null)
      setBatchDeleteConfirmations([])
      setWorktreeForm(old => ({
        source: worktree.base && worktree.base !== worktree.branch
          ? worktree.base : data.main || '', strategy: 'auto',
        remote: remotes.includes('origin') ? 'origin' : remotes[0] || 'origin'}))
      setActionError('')
      setWorktreeOpen(true)
    }

    function openSwitchBranch(worktree) {
      if (!worktree) return
      const candidates = switchableBranches(worktree, worktrees, localBranches)
      setSwitchTree(worktree)
      setSwitchBranch(candidates[0] || '')
      setSwitchError('')
      setSwitchOpen(true)
    }

    async function performSwitchBranch(carryChanges) {
      if (!switchTree || !switchBranch || switchBusy) return
      setSwitchBusy(true)
      setSwitchError('')
      try {
        const result = await request('/git/checkout', 'POST', {
          repo, path: switchTree.path, branch: switchBranch,
          carry_changes: !!carryChanges,
        })
        const previous = switchTree.branch
          || (switchTree.detached ? '分离 HEAD' : 'HEAD')
        setSwitchOpen(false)
        onNotify(result.restore_conflict
          ? `已切换到 ${result.branch}，但未提交改动恢复冲突，改动仍保存在 ${result.stash_ref || 'stash@{0}'}`
          : `已将 ${switchTree.label} 的工作分支从 ${previous} 切换到 `
            + `${result.branch} · ${result.short || ''}`.trimEnd()
            + (result.carried_changes ? '（已携带未提交改动）' : ''))
        onChanged()
      } catch (problem) {
        setSwitchError(problemText(problem))
      } finally {
        setSwitchBusy(false)
      }
    }

    function submitSwitchBranch(event) {
      event.preventDefault()
      performSwitchBranch(false)
    }

    function defaultIntegrationTarget(worktree) {
      const names = cleanBranchItems.map(item => item.value)
      if (worktree.base && worktree.base !== worktree.branch
          && names.includes(worktree.base)) return worktree.base
      if (names.includes(data.main) && data.main !== worktree.branch) return data.main
      return names.find(name => name !== worktree.branch) || ''
    }

    function toggleAgentAssist(value) {
      setAgentAssist(value)
      rememberDisplayFlag(AGENT_PREFIX + (repo || '__current__'), value)
      if (!value) {
        setAgentTask(null)
        setAgentError('')
        setAgentRun(null)
      }
    }

    async function requestAgentTask(phase, options = {}) {
      const conflict = phase === 'conflict'
      const sourceItems = conflict
        ? [{path: options.path || conflictPath || '',
          target: options.target || gitState?.context?.target_ref || ''}]
        : (options.items || integrateSelected.map(path => ({
          path, target: integrateTargets[path] || '',
        })))
      if (!sourceItems.length) {
        setAgentError('请先选择要分析的工作树。')
        return null
      }
      if (sourceItems.some(item => conflict ? false : (!item.path || !item.target))) {
        setAgentError('每个待分析工作树都需要目标和集成分支。')
        return null
      }
      setAgentBusy(true)
      setAgentError('')
      setAgentRun(null)
      setAgentPauseBusy(false)
      try {
        const results = await Promise.all(sourceItems.map(item =>
          request('/git/agent/task', 'POST', {
            repo, path: item.path, target: item.target || '', phase,
            agent: 'Codex', session: agentSession, harness: 'external',
            note: agentNote.trim(),
          })))
        const riskOrder = {low: 1, medium: 2, high: 3}
        const risk = results.reduce((value, item) =>
          (riskOrder[item.risk] || 0) > (riskOrder[value] || 0) ? item.risk : value, 'low')
        const aggregate = {
          kind: 'flowpilot.git-agent-batch',
          version: 1,
          phase,
          status: 'ready',
          generated_at: new Date().toISOString(),
          agent: 'Codex',
          harness: 'external',
          session: agentSession,
          note: agentNote.trim(),
          risk: conflict ? 'high' : risk,
          overlap_files: [...new Set(results.flatMap(item =>
            item.overlap_files || []))],
          commit_count: results.reduce((total, item) =>
            total + (item.commits?.length || 0), 0),
          validation: {
            status: 'not_run',
            passed: false,
            reason: 'Git 操作完成不等于集成验证通过。',
          },
          items: results,
        }
        setAgentTask(aggregate)
        if (!options.silent) {
          onNotify(conflict
            ? `Agent 冲突任务已就绪 · ${results[0].files?.length || 0} 个冲突文件`
            : `Agent ${phase === 'verify' ? '验证' : '风险分析'}任务已就绪 · `
              + `${results.length} 个工作树`)
        }
        return aggregate
      } catch (problem) {
        setAgentTask(null)
        setAgentError(problemText(problem))
        return null
      } finally {
        setAgentBusy(false)
      }
    }

    async function runAgentResolution() {
      if (!profile || !agentConnection) {
        setAgentError('请先在“模型与密钥”中配置供应商和模型。')
        if (models?.edit) models.edit(profile)
        return
      }
      if (!profile.key) {
        setAgentError('当前模型还没有保存 API Key。密钥只保存在本机。')
        if (models?.edit) models.edit(profile)
        return
      }
      if (!agentConnection.model) {
        setAgentError('请先选择要处理冲突的模型。')
        if (models?.edit) models.edit(profile)
        return
      }
      if (!agentTask) {
        const generated = await requestAgentTask('conflict', {silent: true})
        if (!generated) return
      }
      setAgentRunBusy(true)
      setAgentPauseBusy(false)
      setAgentError('')
      try {
        const result = await request('/git/agent/resolve', 'POST', {
          repo,
          session: agentSession,
          executor: 'model',
          connection: agentConnection,
          note: agentNote.trim(),
          max_rounds: agentAssist ? 6 : 1,
        }, profile.key)
        setAgentRun(result)
        if (result.git_state) setGitState(result.git_state)
        if (result.git_state?.in_progress) {
          setConflictOpen(true)
          if (result.git_state.conflicted?.[0]) {
            await loadConflictFile(result.git_state.conflicted[0].path, conflictPath)
          }
        } else if (result.ok) {
          setConflictFile('')
          setConflictDetail(null)
        }
        if (result.paused) {
          onNotify('Agent 已暂停；本轮模型结果没有写回工作树')
        } else if (result.ok) {
          const changed = [...new Set((result.rounds || [])
            .flatMap(item => item.files || []))].length
          onNotify(`Agent 已完成 Git 冲突处理 · ${changed} 个文件`
            + `${result.verification_task ? ' · 验证待运行' : ''}`)
        } else {
          onNotify(result.reason || 'Agent 未能完成冲突处理，请查看状态')
        }
        await refreshState()
        onChanged()
      } catch (problem) {
        setAgentError(problemText(problem))
      } finally {
        setAgentRunBusy(false)
      }
    }

    async function pauseAgentResolution() {
      setAgentPauseBusy(true)
      try {
        const session = await request('/git/agent/pause', 'POST', {
          repo, session: agentSession, note: '人工暂停 / 接管',
        })
        setAgentRun(old => ({...(old || {}), session, paused: true}))
        onNotify('已请求暂停；当前模型调用结束后不会再写回本轮结果')
      } catch (problem) {
        setAgentError(problemText(problem))
      } finally {
        setAgentPauseBusy(false)
      }
    }

    function configureAgentModel() {
      if (models?.edit) models.edit(profile)
    }

    function selectAgentModel(id) {
      const next = models?.profiles?.find(item => item.id === id)
      if (next && models?.commit) models.commit(next)
    }

    function openIntegrate(worktree = null) {
      const candidates = worktree
        ? integrationCandidates.filter(item => item.path === worktree.path)
        : integrationCandidates
      const selected = (worktree ? candidates : candidates.filter(item => item.ahead > 0))
        .map(item => item.path)
      const targets = {}
      for (const item of candidates) targets[item.path] = defaultIntegrationTarget(item)
      setIntegrateSelected(selected)
      setIntegrateTargets(targets)
      setIntegratePreview(null)
      setIntegrateAllowShared(false)
      setIntegrateError('')
      setAgentTask(null)
      setAgentError('')
      setIntegrateOpen(true)
    }

    function toggleIntegrate(path) {
      setIntegrateSelected(old => old.includes(path)
        ? old.filter(item => item !== path) : [...old, path])
      setIntegratePreview(null)
    }

    function moveIntegrate(path, delta) {
      setIntegrateSelected(old => {
        const index = old.indexOf(path)
        const next = index + delta
        if (index < 0 || next < 0 || next >= old.length) return old
        const copy = [...old]
        copy.splice(index, 1)
        copy.splice(next, 0, path)
        return copy
      })
      setIntegratePreview(null)
    }

    async function runIntegration(dryRun, overrideItems = null) {
      const items = overrideItems || integrateSelected.map(path => ({
        path, target: integrateTargets[path] || '',
      }))
      if (!items.length) {
        setIntegrateError('请至少选择一个工作树。')
        return
      }
      if (items.some(item => !item.target)) {
        setIntegrateError('每一项都需要选择目标分支。')
        return
      }
      setIntegrateBusy(true)
      setIntegrateError('')
      try {
        if (agentAssist && (dryRun || !agentTask)) {
          await requestAgentTask('analyze', {items, silent: true})
        }
        const result = await request('/git/worktrees/integrate', 'POST', {
          repo, items, dry_run: dryRun, stop_on_error: true,
          confirm_shared: dryRun ? false : integrateAllowShared,
        })
        setIntegratePreview(result)
        if (!dryRun) {
          const conflict = result.steps.find(step => step.status === 'conflict')
          setIntegrateResume(conflict
            ? {items, index: Math.max(1, conflict.index)} : null)
          onNotify(result.ok ? `集成完成，共 ${result.steps.length} 个工作树`
            : `集成在第 ${result.stopped_at} 项暂停`)
          await refreshState()
          onChanged()
          if (conflict) await openConflicts(conflict.path)
          else if (agentAssist && result.ok) {
            await requestAgentTask('verify', {items, silent: true})
          }
        } else {
          setIntegrateOpen(false)
        }
      } catch (problem) {
        setIntegrateError(problemText(problem))
      } finally {
        setIntegrateBusy(false)
      }
    }

    function closeIntegrationPreview() {
      setIntegratePreview(null)
      setIntegrateAllowShared(false)
    }

    async function loadConflictFile(file, path = conflictPath) {
      setConflictFile(file)
      setConflictDetail(null)
      setConflictError('')
      try {
        const detail = await request('/git/conflicts' + withRepo(repo, {file, path}))
        setConflictDetail(detail)
      } catch (problem) {
        setConflictError(problemText(problem))
      }
    }

    async function openConflicts(path = '') {
      setConflictOpen(true)
      setConflictPath(path)
      setConflictBusy(true)
      setConflictError('')
      setManualOpen(false)
      setConflictMore(false)
      setConflictFile('')
      setConflictDetail(null)
      try {
        const state = await request('/git/state' + withRepo(repo, {path}))
        setGitState(state)
        if (state?.conflicted?.[0]) await loadConflictFile(state.conflicted[0].path, path)
        if (agentAssist && state?.in_progress) {
          await requestAgentTask('conflict', {path, silent: true})
        }
      } catch (problem) {
        setConflictError(problemText(problem))
      } finally {
        setConflictBusy(false)
      }
    }

    async function runConflict(action, file = '') {
      setConflictBusy(true)
      setConflictActing(true)
      setConflictError('')
      try {
        const state = await request('/git/conflicts/action', 'POST', {
          repo, action, file, path: conflictPath,
        })
        setGitState(state)
        const label = {continue: '已继续', abort: '已中止', skip: '已跳过',
          'take-ours': '已采用我方版本', 'take-theirs': '已采用对方版本',
          'mark-resolved': '已标记解决'}[action] || '已处理'
        onNotify(`${label}${state.in_progress
          ? (state.conflict_count ? ` · 仍有 ${state.conflict_count} 个冲突` : ' · 可继续操作')
          : ''}`)
        if (state.in_progress && state.conflicted?.length) {
          await loadConflictFile(state.conflicted[0].path)
        } else {
          setConflictFile('')
          setConflictDetail(null)
        }
        if (['continue', 'abort', 'skip'].includes(action) && !state.in_progress) {
          const resume = integrateResume
          setIntegrateResume(null)
          if (resume && action === 'abort') {
            onNotify('已中止集成队列；后续工作树保持未集成')
          } else if (resume) {
            const current = resume.items[resume.index - 1]
            const finished = await request('/git/worktrees/integrate/finish', 'POST', {
              repo, path: current.path, target: current.target,
            })
            onNotify(`${finished.source} 已快进合并到 ${finished.target}`)
            await refreshState()
            onChanged()
            if (agentAssist) {
              await requestAgentTask('verify', {items: [current], silent: true})
            }
            const remaining = resume.items.slice(resume.index)
            if (remaining.length) {
              await runIntegration(false, remaining)
            }
          }
          setConflictOpen(false)
        }
        onChanged()
      } catch (problem) {
        setConflictError(problemText(problem))
      } finally {
        setConflictBusy(false)
        setConflictActing(false)
      }
    }

    async function prepareConflictAgentTask() {
      await requestAgentTask('conflict', {path: conflictPath})
    }

    async function openLogs() {
      setLogOpen(true)
      setLogBusy(true)
      setLogError('')
      try {
        const [log, reflog] = await Promise.all([
          request('/git/operations/log' + withRepo(repo, {limit: 40})),
          request('/git/reflog' + withRepo(repo, {ref: data.head?.branch || 'HEAD'})),
        ])
        setLogData(log.entries || [])
        setReflogData(reflog)
      } catch (problem) {
        setLogError(problemText(problem))
      } finally {
        setLogBusy(false)
      }
    }

    async function restoreEntry(entry) {
      setLogBusy(true)
      setLogActing(true)
      setLogError('')
      try {
        const result = await request('/git/reflog/restore', 'POST', {
          repo, ref: reflogData?.ref || 'HEAD', sha: entry.sha, mode: 'branch',
        })
        onNotify(`已创建恢复分支 ${result.branch} · ${result.short}`)
        await openLogs()
        onChanged()
      } catch (problem) {
        setLogError(problemText(problem))
      } finally {
        setLogBusy(false)
        setLogActing(false)
      }
    }

    async function copyHandoff() {
      try {
        const state = await refreshState()
        let entries = logData
        if (!entries.length) {
          const result = await request('/git/operations/log' + withRepo(repo, {limit: 8}))
          entries = result.entries || []
        }
        const lines = [
          '# FlowPilot Git 交接摘要',
          `- 仓库：${data.path}`,
          `- 集成分支：${data.main} @ ${data.main_sha.slice(0, 7)}`,
          `- HEAD：${data.head.detached ? 'detached' : data.head.branch} @ ${data.head.short}`,
          `- 上游：${data.upstream ? `${data.upstream} ↑${data.ahead} ↓${data.behind}` : '未设置'}`,
          `- 工作区：${data.dirty ? `${data.dirty} 个未提交文件` : '干净'}`,
          `- 当前关注：${focus.length ? `${focusModeLabel} · ${focus.join('、')}` : '全部分支'}`
            + ` · ${scope === 'unmerged' ? '仅未合并' : '全部提交'}`,
          `- 未完成操作：${state?.in_progress ? `${state.label} · ${state.conflict_count} 个冲突` : '无'}`,
          '',
          '## 工作树',
          ...data.worktrees.filter(item => !item.bare).map(item =>
            `- ${item.label} · ${item.branch || '分离 HEAD'} · ${item.path} · `
            + `${item.dirty ? `${item.dirty} 项改动` : '干净'}${item.locked ? ' · 已锁定' : ''}`),
          '',
          '## 未合并分支',
          ...(data.lanes.filter(lane => !lane.merged).length
            ? data.lanes.filter(lane => !lane.merged).map(lane =>
              `- ${lane.branch} @ ${lane.short} · ↑${lane.ahead} ↓${lane.behind}`
              + `${lane.agent ? ` · ${lane.agent}` : ''} · ${statusLabel(lane.status)}`)
            : ['- 无']),
          '',
          '## 最近操作',
          ...(entries.length ? entries.map(entry =>
            `- ${entry.created} · ${entry.action} · ${entry.status} · `
            + `${entry.target || entry.branch} · ${entry.before_short}→${entry.after_short}`)
            : ['- 无']),
        ]
        await navigator.clipboard.writeText(lines.join('\n'))
        onNotify('已复制交接摘要，可直接粘贴给下一个 Agent')
      } catch (problem) {
        onNotify('复制失败：' + problemText(problem))
      }
    }

    function batchDefaults(mode) {
      if (mode === 'sync') {
        return batchTrees.map(item => item.path)
      }
      return batchBranches.filter(name => cleanWorktrees.some(item => item.branch === name)
        && !data.lanes.find(lane => lane.branch === name)?.merged)
    }

    function openBatch() {
      setBatchOpen(true)
      setBatchError('')
      setBatchPreview(null)
      setBatchSelected(batchDefaults(batchMode))
    }

    function changeBatchMode(mode) {
      setBatchMode(mode)
      setBatchPreview(null)
      setBatchError('')
      setBatchSelected(batchDefaults(mode))
    }

    function toggleBatchItem(value) {
      setBatchSelected(old => old.includes(value)
        ? old.filter(item => item !== value) : [...old, value])
      setBatchPreview(null)
    }

    function batchSteps() {
      if (batchMode === 'sync') {
        return batchSelected.map(path => ({
          type: 'sync-worktree', path,
          remote: remotes.includes('origin') ? 'origin' : remotes[0] || 'origin',
        }))
      }
      return batchSelected.map(source => ({
        type: batchMode === 'rebase' ? 'rebase' : 'merge',
        source, target: data.main, ff_only: batchMode !== 'rebase',
      }))
    }

    async function runBatch(dryRun) {
      const steps = batchSteps()
      if (!steps.length) {
        setBatchError('请至少选择一个分支或工作树。')
        return
      }
      setBatchBusy(true)
      setBatchError('')
      try {
        const result = await request('/git/batch', 'POST', {
          repo, steps, dry_run: dryRun, stop_on_error: true,
        })
        setBatchPreview(result)
        if (!dryRun) {
          onNotify(result.ok ? `批量操作完成，共 ${result.steps.length} 步`
            : `批量操作在第 ${result.stopped_at} 步暂停`)
          await refreshState()
          onChanged()
        }
      } catch (problem) {
        setBatchError(problemText(problem))
      } finally {
        setBatchBusy(false)
      }
    }

    async function toggleWorktreeLock(worktree) {
      setActionBusy(true)
      setActionError('')
      try {
        const result = await request('/git/worktrees/lock', 'POST', {
          repo, path: worktree.path, locked: !worktree.locked,
          reason: worktree.locked ? '' : 'FlowPilot 锁定',
        })
        onNotify(`${result.locked ? '已锁定' : '已解锁'} ${result.path}`)
        onChanged()
      } catch (problem) {
        setActionError(problemText(problem))
      } finally {
        setActionBusy(false)
      }
    }

    function openPicked(action, sha) {
      const commit = page.commits.find(item => item.sha === sha)
      setPicked({action, sha, short: commit?.short || sha.slice(0, 7),
        subject: commit?.subject || detail.detail?.subject || ''})
      setPickedTarget(defaultCommitTarget())
      setActionError('')
    }

    function openEditor(lane) {
      setEditing(lane)
      setForm({agent: lane.agent || '', status: lane.status || 'developing', note: lane.note || ''})
      setError('')
    }

    function openManager(lane, nextOperation) {
      setManaging(lane)
      setOperation(nextOperation)
      setDeleteForce(false)
      setPushForce(false)
      setActionError('')
      setAgentTask(null)
      setAgentError('')
      const nextTarget = nextOperation === 'delete'
        ? '' : defaultTarget(lane.branch, nextOperation)
      setTarget(nextTarget)
      const operationTree = worktrees.find(item => item.branch === lane.branch)
      if (agentAssist && operationTree && ['merge', 'rebase'].includes(nextOperation)
          && nextTarget) {
        requestAgentTask('analyze', {
          items: [{path: operationTree.path, target: nextTarget}], silent: true,
        })
      }
    }

    function openCreate(start) {
      setCreateStart(start || '')
      setCreateName('')
      setActionError('')
      setCreateOpen(true)
    }

    async function createBranch(event) {
      event.preventDefault()
      const name = createName.trim()
      if (!name) {
        setActionError('请输入分支名。')
        return
      }
      setActionBusy(true)
      setActionError('')
      try {
        const result = await request('/git/branches', 'POST', {
          repo, name, start: createStart,
        })
        setCreateOpen(false)
        onNotify(`已从 ${createStart.slice(0, 7)} 创建分支 ${result.branch}`)
        onChanged()
      } catch (problem) {
        setActionError(problemText(problem))
      } finally {
        setActionBusy(false)
      }
    }

    async function runOperation(event) {
      event.preventDefault()
      if (!managing) return
      if (operation !== 'delete' && !target) {
        setActionError('请选择目标分支。')
        return
      }
      setActionBusy(true)
      setActionError('')
      try {
        const operationTree = worktrees.find(item => item.branch === managing.branch)
        if (operation === 'delete') {
          const result = await request('/git/branches/delete', 'POST', {
            repo, branch: managing.branch, force: deleteForce,
          })
          onNotify(`已删除分支 ${result.branch}`)
        } else if (operation === 'checkout') {
          const result = await request('/git/checkout', 'POST', {
            repo, branch: managing.branch, path: target,
          })
          onNotify(`已切换 ${result.branch} · ${result.short}`)
        } else if (operation === 'push') {
          const result = await request('/git/push', 'POST', {
            repo, branch: managing.branch, remote: target,
            set_upstream: true, force: pushForce,
          })
          onNotify(`已推送 ${result.branch} → ${result.remote}`
            + (result.force ? '（force-with-lease）' : ''))
        } else {
          const result = await request('/git/operations', 'POST', {
            repo, action: operation, source: managing.branch, target,
          })
          onNotify(`${operation === 'merge' ? '合并' : 'Rebase'}完成：`
            + `${result.source} → ${result.target} · ${result.short}`)
          if (agentAssist && operationTree) {
            await requestAgentTask('verify', {
              items: [{path: operationTree.path, target}], silent: true,
            })
          }
        }
        setManaging(null)
        onChanged()
      } catch (problem) {
        setActionError(problemText(problem))
        const state = await refreshState()
        const operationTree = worktrees.find(item => item.branch === managing.branch)
        if (state?.in_progress && operationTree) {
          setManaging(null)
          await openConflicts(operationTree.path)
        }
      } finally {
        setActionBusy(false)
      }
    }

    async function submitCommit(event) {
      event.preventDefault()
      if (actionBusy) return
      const message = commitForm.message.trim()
      if (!message) {
        setActionError('请输入提交说明。')
        return
      }
      if (!commitFiles.length) {
        setActionError('当前工作树没有可提交的改动。')
        return
      }
      const selected = commitFiles.map(file => file.path)
        .filter(path => commitForm.selected.includes(path))
      if (!selected.length) {
        setActionError('请至少选择一个要提交的文件。')
        return
      }
      setActionBusy(true)
      setActionError('')
      try {
        const result = await request('/git/commit', 'POST', {
          repo, path: commitForm.path, message, files: selected,
        })
        setCommitOpen(false)
        onNotify(`已提交 ${result.count ?? selected.length} 个文件 · `
          + `${result.short} · ${result.subject}`)
        onChanged()
      } catch (problem) {
        setActionError(problemText(problem))
      } finally {
        setActionBusy(false)
      }
    }

    async function submitFetch(event) {
      event.preventDefault()
      setActionBusy(true)
      setActionError('')
      try {
        const result = await request('/git/fetch', 'POST', {
          repo, remote: fetchForm.remote, prune: fetchForm.prune,
        })
        setFetchOpen(false)
        onNotify(`Fetch 完成：${result.remote}${result.prune ? ' · 已清理失效引用' : ''}`)
        onChanged()
      } catch (problem) {
        setActionError(problemText(problem))
      } finally {
        setActionBusy(false)
      }
    }

    async function syncMainFromUpstream() {
      if (mainSyncBusy) return
      setMainSyncBusy(true)
      try {
        const result = await request('/git/fork/sync-main', 'POST', {
          repo, fork_remote: 'origin', upstream_remote: 'upstream',
        })
        onNotify(result.message || 'upstream/main 已同步到 origin/main 与本地 main。')
        onChanged()
      } catch (problem) {
        onNotify(`一键同步 main 失败：${problemText(problem)}`)
      } finally {
        setMainSyncBusy(false)
      }
    }

    async function submitPush(event) {
      event.preventDefault()
      if (!pushForm.branch || !pushForm.remote) {
        setActionError('请选择要推送的分支和远端。')
        return
      }
      setActionBusy(true)
      setActionError('')
      try {
        const result = await request('/git/push', 'POST', {
          repo, branch: pushForm.branch, remote: pushForm.remote,
          set_upstream: true, force: pushForm.force,
        })
        setPushOpen(false)
        onNotify(`已推送 ${result.branch} → ${result.remote}`
          + (result.force ? '（force-with-lease）' : ''))
        onChanged()
      } catch (problem) {
        setActionError(problemText(problem))
      } finally {
        setActionBusy(false)
      }
    }

    async function submitBranchSync(event) {
      event.preventDefault()
      if (!syncForm.branch || !syncForm.remote) {
        setSyncError('请选择要同步的分支和远端。')
        return
      }
      setSyncBusy(true)
      setSyncError('')
      setSyncResult(null)
      try {
        const result = await request('/git/branches/sync', 'POST', {
          repo, branch: syncForm.branch, remote: syncForm.remote,
          direction: syncForm.direction,
        })
        setSyncResult(result)
        onNotify(result.message)
        onChanged()
      } catch (problem) {
        setSyncError(problemText(problem))
      } finally {
        setSyncBusy(false)
      }
    }

    async function runPicked(event) {
      event.preventDefault()
      if (!picked || !pickedTarget) {
        setActionError('请选择目标分支。')
        return
      }
      setActionBusy(true)
      setActionError('')
      try {
        const result = await request('/git/commits/action', 'POST', {
          repo, action: picked.action, commit: picked.sha, target: pickedTarget,
        })
        setPicked(null)
        onNotify(`${picked.action === 'cherry-pick' ? 'Cherry-pick' : 'Revert'} 完成：`
          + `${picked.short} → ${pickedTarget} · ${result.short}`)
        onChanged()
      } catch (problem) {
        setActionError(problemText(problem))
      } finally {
        setActionBusy(false)
      }
    }

    const runningDeleteJobs = useMemo(
      () => deleteJobs.filter(job => job.status === 'running'),
      [deleteJobs],
    )
    const findDeleteJobForPath = useCallback(targetPath => {
      const needle = String(targetPath || '').toLowerCase()
      if (!needle) return null
      return deleteJobs.find(job => String(job.path || '').toLowerCase() === needle && job.status === 'running')
        || deleteJobs.find(job => String(job.path || '').toLowerCase() === needle)
        || null
    }, [deleteJobs])

    const refreshDeleteJobs = useCallback(async () => {
      try {
        const query = repo ? `?repo=${encodeURIComponent(repo)}` : ''
        const res = await request(`/git/worktrees/delete/jobs${query}`)
        const items = Array.isArray(res?.items) ? res.items : []
        setDeleteJobs(items)
        for (const job of items) {
          if (job.status === 'running' || seenFinishedJobs.current.has(job.job_id)) continue
          seenFinishedJobs.current.add(job.job_id)
          if (job.status === 'succeeded') {
            const branch = job.branch || ''
            if (branch && focusMode !== 'all') {
              onFocus(focusKeepingBranch({mode: focusMode, branches: focus}, branch))
            }
            onNotify(`已删除工作树 ${job.path}`
              + (branch ? `；分支 ${branch} 仍保留，已继续显示在 Git 树中` : ''))
            setWorktreeAction(current => (
              current?.kind === 'delete'
                && String(current.worktree?.path || '').toLowerCase() === String(job.path || '').toLowerCase()
                ? null : current
            ))
            onChanged()
          } else if (job.status === 'cancelled') {
            onNotify(`已取消删除工作树 ${job.path}，未删除目录`)
            setActionError('')
          } else if (job.status === 'failed') {
            const msg = job.error || '工作树删除失败'
            setActionError(msg)
            onNotify(`删除工作树失败：${msg}`)
          }
        }
      } catch {}
    }, [repo, focusMode, focus, onFocus, onNotify, onChanged])

    const refreshDeleteJobsRef = useRef(refreshDeleteJobs)
    refreshDeleteJobsRef.current = refreshDeleteJobs

    useEffect(() => {
      refreshDeleteJobsRef.current()
    }, [repo])

    useEffect(() => {
      setWorktreeSelected([])
      setBatchDeleteOpen(false)
      setBatchDeleteError('')
      setBatchDeleteConfirmations([])
      setWorktreeDeleteConfirmation(null)
    }, [repo])

    useEffect(() => {
      if (!worktreeOpen && !runningDeleteJobs.length) return
      refreshDeleteJobs()
      if (!runningDeleteJobs.length) return
      const timer = setInterval(refreshDeleteJobs, 700)
      return () => clearInterval(timer)
    }, [worktreeOpen, runningDeleteJobs.length, refreshDeleteJobs])

    async function cancelDeleteJob(job) {
      if (!job?.job_id || cancellingJobId === job.job_id) return
      setCancellingJobId(job.job_id)
      setActionError('')
      try {
        await request(`/git/worktrees/delete/jobs/${encodeURIComponent(job.job_id)}/cancel`, 'POST', {})
        await refreshDeleteJobs()
      } catch (problem) {
        setActionError(problemText(problem))
      } finally {
        setCancellingJobId('')
      }
    }

    function toggleWorktreeSelected(targetPath, checked) {
      setBatchDeleteConfirmations([])
      setWorktreeSelected(previous => checked
        ? (previous.includes(targetPath) ? previous : [...previous, targetPath])
        : previous.filter(item => item !== targetPath))
    }

    function toggleAllWorktrees(checked) {
      setBatchDeleteConfirmations([])
      setWorktreeSelected(checked ? deletableWorktrees.map(item => item.path) : [])
    }

    function openBatchDelete() {
      if (!selectedWorktrees.length) return
      setWorktreeAction(null)
      setActionError('')
      setBatchDeleteError('')
      setWorktreeDeleteConfirmation(null)
      setBatchDeleteConfirmations([])
      setBatchDeleteOpen(true)
    }

    async function submitBatchDelete(event) {
      event.preventDefault()
      if (!selectedWorktrees.length || batchDeleteBusy) return
      setBatchDeleteBusy(true)
      setBatchDeleteError('')
      setActionError('')
      try {
        const confirmations = worktreeBatchConfirmationTokens(batchDeleteConfirmations)
        const result = await request('/git/worktrees/delete/batch', 'POST', {
          repo,
          paths: selectedWorktrees.map(item => item.path),
          confirmations,
        })
        setBatchDeleteConfirmations([])
        const items = Array.isArray(result?.items) ? result.items : []
        const startedJobs = items
          .filter(item => item.ok && item.job?.job_id)
          .map(item => item.job)
        const failures = items.filter(item => !item.ok)
        if (startedJobs.length) {
          setDeleteJobs(previous => [
            ...startedJobs,
            ...previous.filter(item => !startedJobs.some(job => job.job_id === item.job_id)),
          ])
          const startedPaths = new Set(items.filter(item => item.ok).map(item => item.path))
          setWorktreeSelected(previous => previous.filter(item => !startedPaths.has(item)))
          onNotify(`已开始删除 ${startedJobs.length} 个工作树，分支会保留`)
        }
        if (failures.length) {
          const message = failures
            .map(item => `${item.path}（${item.error || '未知错误'}）`)
            .join('；')
          setBatchDeleteError(`${failures.length} 个工作树未能开始删除：${message}`)
          onNotify(`批量删除：${startedJobs.length} 个已开始，${failures.length} 个失败`)
        }
        if (!failures.length) setBatchDeleteOpen(false)
      } catch (problem) {
          const confirmations = worktreeBatchDeleteConfirmations(problem)
        if (confirmations.length) {
          setBatchDeleteConfirmations(confirmations)
          setBatchDeleteError('')
          return
        }
        setBatchDeleteError(problemText(problem))
      } finally {
        setBatchDeleteBusy(false)
      }
    }

    async function submitWorktree(event) {
      event.preventDefault()
      if (worktreeAction?.kind === 'delete') {
        const existing = findDeleteJobForPath(worktreeAction.worktree.path)
        if (existing && existing.status === 'running') return
        setActionError('')
        try {
          const started = await request('/git/worktrees/delete/start', 'POST', {
            repo,
            path: worktreeAction.worktree.path,
            confirmation_token: worktreeDeleteConfirmation?.token || '',
          })
          setWorktreeDeleteConfirmation(null)
          setDeleteJobs(prev => [started, ...prev.filter(item => item.job_id !== started.job_id)])
        } catch (problem) {
          const confirmation = parseWorktreeDeleteConfirmation(problem)
          if (confirmation) {
            setWorktreeDeleteConfirmation(confirmation)
            setActionError('')
            return
          }
          setWorktreeDeleteConfirmation(null)
          setActionError(problemText(problem))
        }
        return
      }
      setActionBusy(true)
      setActionError('')
      try {
        if (worktreeAction?.kind === 'sync') {
          const result = await request('/git/worktrees/sync', 'POST', {
            repo, path: worktreeAction.worktree.path, remote: worktreeForm.remote,
          })
          onNotify(`${result.branch} 同步完成：${result.message}`)
        } else if (worktreeAction?.kind === 'sync-target') {
          if (!worktreeForm.source) {
            setActionError('请选择要同步的目标分支。')
            return
          }
          const result = await request('/git/worktrees/sync-target', 'POST', {
            repo, path: worktreeAction.worktree.path, source: worktreeForm.source,
            strategy: worktreeForm.strategy,
          })
          onNotify(`${result.branch || '工作树'} 同步完成：${result.message}`)
        } else {
          const mode = worktreeForm.mode
          if (mode === 'branch' && !worktreeForm.branch.trim()) {
            setActionError('请填写新分支名称。')
            return
          }
          if (mode === 'detached' && !worktreeForm.start.trim()) {
            setActionError('请填写分离 HEAD 的起点分支或提交。')
            return
          }
          if (mode === 'existing' && !worktreeForm.branch) {
            setActionError('请选择要检出的已有分支。')
            return
          }
          const result = await request('/git/worktrees/create', 'POST', {
            repo, mode, path: worktreeForm.path.trim(), branch: worktreeForm.branch.trim(),
            base: worktreeForm.base || '', start: worktreeForm.start.trim() || 'HEAD',
          })
          onNotify(`已创建工作树 ${result.branch || '分离 HEAD'} · ${result.path}`)
        }
        setWorktreeOpen(false)
        setWorktreeAction(null)
        onChanged()
      } catch (problem) {
        setActionError(problemText(problem))
      } finally {
        setActionBusy(false)
      }
    }

    async function saveNote(event) {
      event.preventDefault()
      if (!editing) return
      setSaving(true)
      setError('')
      try {
        await request('/git/topology/notes', 'PUT', {repo, branch: editing.branch, ...form})
        setEditing(null)
        onChanged()
      } catch (problem) {
        setError(String(problem))
      } finally {
        setSaving(false)
      }
    }

    function contextMenu() {
      if (!contextMenuMotion.present || !activeMenu) return null
      const item = (label, action, danger = false) => h('button', {
        type: 'button', role: 'menuitem',
        className: 'gt-menu-item' + (danger ? ' danger' : ''),
        onClick: () => { setMenu(null); action() },
      }, label)
      let body = null
      let menuLabel = '操作菜单'
      if (activeMenu.type === 'commit') {
        menuLabel = '提交操作菜单'
        const commit = page.commits.find(row => row.sha === activeMenu.sha)
        body = h(React.Fragment, null,
          h('strong', {className: 'gt-menu-title'}, commit?.short || activeMenu.sha.slice(0, 7)),
          item('查看提交详情', () => onSelectCommit(activeMenu.sha)),
          item('从此提交新建分支', () => openCreate(activeMenu.sha)),
          item('Cherry-pick 到…', () => openPicked('cherry-pick', activeMenu.sha)),
          item('Revert 到…', () => openPicked('revert', activeMenu.sha)),
          h('hr', {className: 'gt-menu-sep', role: 'separator'}),
          item('复制提交编号', () => {
            navigator.clipboard?.writeText(activeMenu.sha).catch(() => {})
            onNotify(`已复制 ${activeMenu.sha.slice(0, 7)}`)
          }))
      } else if (activeMenu.type === 'branch') {
        menuLabel = '分支操作菜单'
        const lane = topologyBranch(data, activeMenu.branch)
        if (!lane) return null
        const branchPrs = githubPulls.filter(pr => pr.state === 'open'
          && !pr.merged && pr.head?.ref === lane.branch
          && (!originRepoName || !pr.head?.repo
            || pr.head.repo.toLowerCase() === originRepoName.toLowerCase()))
        const prAction = prNeedsUpstream
          ? () => onOpenGitHub?.('list')
          : branchPrs.length
            ? () => onOpenGitHub?.('detail', {number: branchPrs[0].number})
            : lane.branch === data.main
              ? () => onOpenGitHub?.('list')
              : () => onOpenGitHub?.('create', {branch: lane.branch})
        const prLabel = prNeedsUpstream
          ? '配置原始仓库（upstream）…'
          : branchPrs.length
            ? `查看 PR #${branchPrs[0].number}${
              branchPrs[0].checks
                ? ` · ${ciMeta(ciState(branchPrs[0].checks)).short}` : ''}`
            : lane.branch === data.main ? '查看 Pull Requests' : '创建 Pull Request'
        body = h(React.Fragment, null,
          h('strong', {className: 'gt-menu-title'}, lane.branch),
          item('查看分支提交', () => onSelectCommit(lane.sha)),
          item('从此分支新建工作树', () => openWorktrees(lane.branch)),
          item('Push 到远端', () => openPush(lane)),
          item('同步分支…', () => openBranchSync(lane.branch)),
          forkReady && item('Fork 同步（上游 → origin）…',
            () => onOpenForkSync?.(lane.branch)),
          data.remote && item(prLabel, prAction),
          h('hr', {className: 'gt-menu-sep', role: 'separator'}),
          item('合并到…', () => openManager(lane, 'merge')),
          item('Rebase 到…', () => openManager(lane, 'rebase')),
          item('编辑负责人与备注', () => openEditor(lane)),
          item('删除分支', () => openManager(lane, 'delete'), true))
      } else if (activeMenu.type === 'worktree') {
        menuLabel = '工作树操作菜单'
        const worktree = data.worktrees.find(row => row.path === activeMenu.path)
        if (!worktree) return null
        body = h(React.Fragment, null,
          h('strong', {className: 'gt-menu-title'}, worktree.label),
          item('设为当前工作树', () => onOpenPath(worktree.path)),
          item('切换工作分支…', () => openSwitchBranch(worktree)),
          item('集成到目标分支…', () => openIntegrate(worktree)),
          item('同步目标分支…', () => openWorktreeAction('sync-target', worktree)),
          item('同步上游', () => openWorktreeAction('sync', worktree)),
          worktree.branch && item('同步分支…', () => openBranchSync(worktree.branch)),
          worktree.branch && forkReady
            && item('Fork 同步（上游 → origin）…', () => onOpenForkSync?.(worktree.branch)),
          item('删除工作树', () => openWorktreeAction('delete', worktree), true))
      }
      if (!body) return null
      function onMenuKey(event) {
        const items = Array.from(event.currentTarget.querySelectorAll('[role="menuitem"]'))
          .filter(node => !node.disabled)
        if (!items.length) return
        const index = items.indexOf(document.activeElement)
        let next = -1
        if (event.key === 'ArrowDown') next = (index + 1 + items.length) % items.length
        else if (event.key === 'ArrowUp') next = (index - 1 + items.length) % items.length
        else if (event.key === 'Home') next = 0
        else if (event.key === 'End') next = items.length - 1
        if (next >= 0) { event.preventDefault(); items[next].focus() }
      }
      return h('div', {ref: contextMenuMotion.ref, className: 'gt-context-menu', role: 'menu', 'aria-label': menuLabel,
        style: {left: Math.max(8, Math.min(activeMenu.x, window.innerWidth - 238)),
          top: Math.max(8, Math.min(activeMenu.y, window.innerHeight - 380)),
          ...(contextMenuMotion.exiting ? {pointerEvents: 'none'} : null)},
        onKeyDown: onMenuKey,
        onPointerDown: event => event.stopPropagation()}, body)
    }

    if (actionsRef) actionsRef.current = {
      openCommit,
      openFetch,
      openPush: lane => openPush(lane),
      openSync: () => openBranchSync(defaultSyncBranch(
        localBranches, data.main || data.head?.branch || '',
      )),
      openForkSync: () => onOpenForkSync?.(defaultSyncBranch(
        localBranches, data.main || data.head?.branch || '',
      )),
      openMainSync: syncMainFromUpstream,
      mainSyncBusy,
      forkReady,
      openWorktrees: () => openWorktrees(),
      openConflicts: () => openConflicts(),
      openBatch,
      openLogs,
      copyHandoff,
      openView: anchor => openViewMenu(anchor),
      closeView: () => setViewOpen(false),
      conflictLabel,
      conflictActive: !!gitState?.in_progress,
      viewLabel: viewLabel(),
      viewAdjusted,
    }

    return h('div', {className: 'git-topology-view' + (active ? '' : ' is-background')},
      active && h(React.Fragment, null,
        !worktreeOpen && runningDeleteJobs.length > 0 && h('div', {
          className: 'gt-worktree-bg-banner',
          role: 'status',
        },
        runningDeleteJobs.map(job => h(React.Fragment, {key: job.job_id},
          h('span', null, `后台正在删除工作树 ${job.branch || job.path}：${job.phase_label || '处理中'}…`),
          btn('查看状态', () => {
            const wt = worktrees.find(item => String(item.path || '').toLowerCase() === String(job.path || '').toLowerCase())
            if (wt) setWorktreeAction({kind: 'delete', worktree: wt})
            setWorktreeOpen(true)
          }, {size: 'sm'}),
          job.cancelable && btn(cancellingJobId === job.job_id ? '取消中…' : '取消删除',
            () => cancelDeleteJob(job), {size: 'sm', disabled: cancellingJobId === job.job_id})))),
        h(Graph, {repo, data, page, setPage, onSelect: onSelectCommit, onEdit: openEditor,
          onManage: openManager, onContext: setMenu,
          filtered: focus.length > 0 || scope === 'unmerged',
          foldMerged: activeFoldMerged, collapseCommits,
          onCloseView: () => setViewOpen(false),
          preview: integratePreview, previewBusy: integrateBusy,
          previewShared: integrateAllowShared, previewError: integrateError,
          onPreviewShared: () => setIntegrateAllowShared(value => !value),
          onPreviewExecute: () => runIntegration(false),
          onPreviewAdjust: () => { setIntegrateOpen(true); setIntegratePreview(null) },
          onPreviewClose: closeIntegrationPreview,
          agentTask, agentBusy, agentError,
          onAgentRefresh: () => requestAgentTask('analyze'),
          profile, onConfigure: configureAgentModel, onRun: runAgentResolution,
          runBusy: agentRunBusy, run: agentRun,
          onPause: pauseAgentResolution,
          githubPulls, onOpenGitHub, onSyncBranch: openBranchSync, onPush: openPush,
          originRepoName, forkReady, prNeedsUpstream, onOpenForkSync})),
      viewPanelMotion.present && h('div', {ref: viewPanelMotion.ref, className: 'gt-view-panel',
        style: {left: `${viewAnchor.left}px`,
          top: viewAnchor.top == null ? undefined : `${viewAnchor.top}px`,
          bottom: viewAnchor.bottom == null ? undefined : `${viewAnchor.bottom}px`,
          maxHeight: viewAnchor.maxHeight,
          ...(viewPanelMotion.exiting ? {pointerEvents: 'none'} : null)},
        role: 'dialog', 'aria-label': 'Git 树视图设置'},
      h('div', {className: 'gt-view-head'},
        h('div', null, h('strong', null, 'Git 树视图'),
          h('small', null, '统一控制分支范围、提交范围与拓扑精简')),
        btn(null, () => setViewOpen(false), {size: 'sm', icon: icons.close,
          'aria-label': '关闭视图设置'})),
      h('div', {className: 'gt-view-scroll'},
        h('section', {className: 'gt-view-section'},
          h('div', {className: 'gt-view-section-head'},
            h('b', null, '关注分支'),
            h('small', null, '勾选项始终保留；远端标签随关注项显示')),
          h('div', {className: 'gt-view-presets'},
            btn('单人开发', () => applyFocusPreset('solo'), {size: 'sm',
              className: 'gt-view-preset' + (focusMode === 'solo' ? ' on' : ''),
              title: '集成主线、HEAD、工作树、远端主线和跟踪分支'}),
            btn('远端协作', () => applyFocusPreset('remote'), {size: 'sm',
              className: 'gt-view-preset' + (focusMode === 'remote' ? ' on' : ''),
              title: '在单人开发基础上显示全部远端分支'}),
            btn('全部分支', () => applyFocusPreset('all'), {size: 'sm',
              className: 'gt-view-preset' + (focusMode === 'all' ? ' on' : ''),
              title: '不限制分支范围，并保留全部历史侧枝'})),
          focusGroup('本地分支', localFocusRefs),
          focusGroup('远端分支', remoteFocusRefs),
          !focusRefs.length && h('p', {className: 'gt-focus-empty'},
            '仓库里还没有可关注的分支。'),
          data.filter?.missing?.length > 0 && h('p', {className: 'gt-view-warning'},
            `已自动忽略 ${data.filter.missing.length} 个不存在的分支`)),
        h('section', {className: 'gt-view-section'},
          h('div', {className: 'gt-view-section-head'},
            h('b', null, '提交范围'),
            h('small', null, '在关注分支的祖先集合内选择')),
          h(SegmentedControl, {className: 'gt-view-scope', 'aria-label': '提交范围',
            items: [
              {value: 'all', label: '全部提交'},
              {value: 'unmerged', label: '仅未合并'},
            ], value: scope, onValueChange: onScope}),
          h('p', {className: 'gt-view-note'}, scope === 'unmerged'
            ? '仅保留尚未并入集成分支的提交。'
            : '显示当前关注范围能够到达的全部提交。')),
        h('section', {className: 'gt-view-section'},
          h('div', {className: 'gt-view-section-head'},
            h('b', null, '拓扑精简'),
            h('small', null, '只影响显示，不修改仓库')),
          h('div', {className: 'gt-display-group'},
            h('label', {className: 'gt-display-row' + (canFoldMerged ? '' : ' disabled')},
              h('input', {type: 'checkbox', checked: activeFoldMerged,
                disabled: !canFoldMerged,
                onChange: event => {
                  const value = event.target.checked
                  setFoldMerged(value)
                  rememberFoldMerged(value)
                }}),
              h('span', null, h('b', null, '隐藏未关注的已合并侧枝'),
                h('small', null, focusMode === 'all'
                  ? '“全部分支”模式保留全部历史侧枝'
                  : scope === 'unmerged' ? '“仅未合并”范围已移除已合并侧枝'
                    : foldableCount ? `已识别 ${foldableCount} 条可精简轨迹`
                      : '当前没有可精简的已合并侧枝'))),
            h('label', {className: 'gt-display-row'},
              h('input', {type: 'checkbox', checked: collapseCommits,
                onChange: event => {
                  const value = event.target.checked
                  setCollapseCommits(value)
                  rememberDisplayFlag(COLLAPSE_KEY, value)
                }}),
              h('span', null, h('b', null, '折叠连续历史提交'),
                h('small', null, '把长直线上连续提交收成 +N')))))),
      h('div', {className: 'gt-view-foot'},
        h('span', null, focusMode === 'all'
          ? '全部分支 · 保留全部历史侧枝'
          : `${focusModeLabel} · 已关注 ${focus.length} / ${focusRefs.length}`),
        h('div', {className: 'gt-view-foot-actions'},
          viewAdjusted && btn('恢复默认', resetView, {size: 'sm',
            className: 'gt-view-reset', title: '恢复单人开发、全部提交与默认精简'}),
          h('small', null, focusMode === 'all'
            ? '未限制分支范围' : `最多 ${FOCUS_LIMIT} 个`)))),
      active && contextMenu(),
      h(Modal, {className: 'fp-dialog gt-dialog gt-conflict-dialog', open: conflictOpen,
        title: gitState?.in_progress ? `${gitState.label} · 冲突处理` : 'Git 操作状态',
        closeButton: true,
        onOpenChange: open => { if (!open && !conflictActing) setConflictOpen(false) },
        footer: h(React.Fragment, null,
          gitState?.can_abort && btn('中止操作', () => runConflict('abort'),
            {disabled: conflictBusy, className: 'gt-danger'}),
          gitState?.can_skip && btn(conflictMore ? '收起更多' : '更多操作…',
            () => setConflictMore(value => !value), {size: 'sm'}),
          gitState?.can_skip && conflictMore && btn('跳过当前提交',
            () => runConflict('skip'), {disabled: conflictBusy, size: 'sm'}),
          gitState?.can_continue && h(Button, {type: 'button', variant: 'filled',
            disabled: conflictBusy || (gitState.conflict_count > 0),
            onClick: () => runConflict('continue')}, continueLabel),
          btn('关闭', () => setConflictOpen(false), {disabled: conflictActing}))},
      h('div', {className: 'gt-conflict-body'},
        h('div', {className: 'gt-conflict-head'},
          h('div', null,
            h('strong', null, gitState?.in_progress
              ? `${gitState.label} 尚未完成` : '没有未完成的 Git 操作'),
            h('small', null, gitState?.path || data.path)),
          h('span', {className: 'gt-conflict-count'
            + (gitState?.conflict_count ? ' on' : '')},
          `${gitState?.conflict_count || 0} 个冲突`)),
        conflictContext.operation && h('div', {className: 'gt-conflict-context'},
          h('section', null,
            h('b', null, conflictContext.ours_label || '当前版本'),
            h('code', null, conflictContext.ours_ref || conflictContext.ours_short || ''),
            conflictContext.ours_subject && h('small', null, conflictContext.ours_subject)),
          h('span', {className: 'gt-conflict-vs'}, 'VS'),
          h('section', null,
            h('b', null, conflictContext.theirs_label || '对方版本'),
            h('code', null, conflictContext.theirs_short || conflictContext.theirs_ref || ''),
            conflictContext.theirs_subject && h('small', null, conflictContext.theirs_subject),
            conflictContext.step && h('em', null, conflictContext.step)),
          h('span', {className: 'gt-conflict-branch'},
            '当前检出 ', conflictContext.branch || '分离 HEAD')),
        gitState?.in_progress && h('div', {className: 'gt-conflict-agent'},
          h('label', {className: 'gt-agent-toggle' + (agentAssist ? ' on' : '')},
            h('input', {type: 'checkbox', checked: agentAssist,
              onChange: event => toggleAgentAssist(event.target.checked)}),
            h('span', null,
              h('b', null, 'Agent 辅助 · 连续自动处理'),
              h('small', null, '遇到下一轮冲突时复用同一会话；关闭后只处理当前冲突'))),
          h(AgentTaskCard, {
            task: agentTask, busy: agentBusy, error: agentError,
            note: agentNote, onNoteChange: setAgentNote,
            compact: true,
            profile, onConfigure: configureAgentModel, onRun: runAgentResolution,
            runBusy: agentRunBusy, run: agentRun,
            onPause: pauseAgentResolution, forceRun: true, embedded: true,
            showSteps: true, showModelPicker: true, models,
            onSelectModel: selectAgentModel,
          })),
        conflictError && h('p', {className: 'git-error', role: 'alert'}, conflictError),
        conflictBusy && !gitState && h('p', {className: 'git-empty'}, '正在读取冲突状态…'),
        gitState?.in_progress && h('div', {className: 'gt-manual'},
          h('button', {type: 'button', className: 'gt-manual-toggle',
            'aria-expanded': manualOpen,
            onClick: () => setManualOpen(value => !value)},
          h('b', null, `冲突文件（${gitState?.conflicted?.length || 0}）`),
          h('span', null, manualOpen ? '收起手动处理' : '手动处理')),
          h(JellyCollapse, {open: manualOpen},
            h('div', {className: 'gt-manual-body'},
            h('div', {className: 'gt-conflict-list'},
              ...(gitState?.conflicted || []).map(item => h('button',
                {key: item.path, type: 'button',
                  className: 'gt-conflict-file'
                    + (conflictFile === item.path ? ' active' : ''),
                  onClick: () => loadConflictFile(item.path)},
                h('span', null, item.path),
                h('small', null, [item.ours && (conflictContext.ours_ref
                  ? `我方 · ${conflictContext.ours_ref}` : '我方'),
                item.theirs && (conflictContext.theirs_ref
                  ? `对方 · ${conflictContext.theirs_ref}` : '对方')]
                  .filter(Boolean).join(' · ') || '无三方版本')))),
            conflictDetail && h('div', {className: 'gt-conflict-detail'},
              h('div', {className: 'gt-conflict-detail-head'},
                h('strong', null, conflictDetail.file),
                h('div', {className: 'gt-conflict-file-actions'},
                  btn(conflictActions.ours,
                    () => runConflict('take-ours', conflictDetail.file),
                    {size: 'sm', disabled: conflictBusy
                      || !conflictDetail.stages.includes(2)}),
                  btn(conflictActions.theirs,
                    () => runConflict('take-theirs', conflictDetail.file),
                    {size: 'sm', disabled: conflictBusy
                      || !conflictDetail.stages.includes(3)}),
                  btn('标记已解决',
                    () => runConflict('mark-resolved', conflictDetail.file),
                    {size: 'sm', disabled: conflictBusy}))),
              conflictDetail.truncated && h('p', {className: 'git-op-warning'},
                '文件较大，下面只展示前面的内容。'),
              conflictDetail.binary ? h('p', {className: 'git-empty'},
                '这是二进制文件，请在本地编辑器中处理。')
                : h('div', {className: 'gt-three-way'},
                  ...[['共同祖先', conflictDetail.base],
                    [conflictContext.ours_label || '我方 OURS', conflictDetail.ours],
                    [conflictContext.theirs_label || '对方 THEIRS', conflictDetail.theirs],
                    ['当前工作区', conflictDetail.working]].map(([label, text]) =>
                    h('section', {key: label},
                      h('h4', null, label),
                      h('pre', null, text || '（无内容）'))))))))),
        gitState?.in_progress && gitState.conflict_count === 0
          && h('p', {className: 'gt-conflict-ready'}, '冲突文件已经全部解决，可以继续完成操作。'),
        integrateResume && h('p', {className: 'git-op-warning'},
          '这是工作树集成队列的暂停点。解决冲突并继续后，FlowPilot 会完成 Rebase、'
          + '快进合并目标分支，然后从下一项继续集成。')),
      h(Modal, {className: 'fp-dialog gt-dialog gt-log-dialog', open: logOpen,
        title: '操作记录与恢复', closeButton: true,
        onOpenChange: open => { if (!open && !logActing) setLogOpen(false) },
        footer: h(React.Fragment, null,
          btn('复制交接摘要', copyHandoff, {disabled: logBusy}),
          btn(logBusy ? '刷新中…' : '刷新', openLogs, {disabled: logBusy}),
          btn('关闭', () => setLogOpen(false)))},
      h('div', {className: 'gt-log-body'},
        logError && h('p', {className: 'git-error', role: 'alert'}, logError),
        h('h3', null, 'FlowPilot 操作日志'),
        logData.length ? h('ol', {className: 'gt-log-list'},
          ...logData.map(entry => h('li', {key: entry.id,
            className: 'gt-log-row ' + entry.status},
          h('span', {className: 'gt-log-dot'}),
          h('div', {className: 'gt-log-main'},
            h('strong', null, entry.action, ' · ',
              entry.status === 'success' ? '成功' : '失败'),
            h('span', null, entry.branch || entry.target || '—',
              entry.target && entry.branch ? ` → ${entry.target}` : ''),
            h('small', null, `${entry.before_short || '—'} → ${entry.after_short || '—'}`
              + (entry.ref_count ? ` · 记录 ${entry.ref_count} 个引用` : '')
              + (entry.message ? ` · ${entry.message}` : ''))),
          h('time', null, dateText(entry.created)))))
          : !logBusy && h('p', {className: 'git-empty'}, '还没有由 FlowPilot 执行的操作。'),
        h('h3', null, `Reflog · ${reflogData?.ref || data.head?.branch || 'HEAD'}`),
        reflogData?.entries?.length ? h('ol', {className: 'gt-reflog-list'},
          ...reflogData.entries.map(entry => h('li', {key: entry.selector + entry.sha},
            h('code', null, entry.selector),
            h('div', {className: 'gt-reflog-main'},
              h('strong', null, entry.subject || '（无说明）'),
              h('small', null, `${entry.short} · ${entry.author} · ${dateText(entry.created)}`)),
            btn('建恢复分支', () => restoreEntry(entry),
              {size: 'sm', disabled: logBusy}))))
          : !logBusy && h('p', {className: 'git-empty'}, '这个引用还没有 Reflog 记录。'))),
      h(Modal, {className: 'fp-dialog gt-dialog gt-batch-dialog', open: batchOpen,
        title: '批量 Git 操作', closeButton: true,
        onOpenChange: open => { if (!open && !batchBusy) setBatchOpen(false) },
        footer: h(React.Fragment, null,
          btn('预览影响', () => runBatch(true), {disabled: batchBusy}),
          h(Button, {type: 'button', variant: 'filled', loading: batchBusy,
            onClick: () => runBatch(false),
            disabled: batchBusy || !batchSelected.length}, '执行批量操作'),
          btn('关闭', () => setBatchOpen(false), {disabled: batchBusy}))},
      h('div', {className: 'gt-batch-body'},
        h(Choice, {items: [
          {value: 'rebase', label: '依次 Rebase 到主线'},
          {value: 'merge', label: '快进合并到主线'},
          {value: 'sync', label: '同步工作树'},
        ], value: batchMode, onValueChange: changeBatchMode, 'aria-label': '批量操作类型'}),
        h('p', {className: 'gt-batch-hint'},
          batchMode === 'rebase'
            ? '按勾选顺序把分支 Rebase 到集成分支，遇到冲突立即暂停。'
            : batchMode === 'merge'
              ? '只允许快进合并；不能快进的分支会保持未就绪，不会产生合并提交。'
              : '对干净且未锁定的工作树执行 Fetch + 快进到上游。'),
        batchError && h('p', {className: 'git-error', role: 'alert'}, batchError),
        h('div', {className: 'gt-batch-items'},
          batchMode === 'sync'
            ? batchTrees.map(item => h('label', {key: item.path, className: 'gt-batch-item'},
              h('input', {type: 'checkbox', checked: batchSelected.includes(item.path),
                onChange: () => toggleBatchItem(item.path)}),
              h('span', null, h('b', null, `${item.label} · ${item.branch || '分离 HEAD'}`),
                h('small', null, item.path))))
            : batchBranches.map(name => {
              const lane = data.lanes.find(item => item.branch === name)
              return h('label', {key: name, className: 'gt-batch-item'},
                h('input', {type: 'checkbox', checked: batchSelected.includes(name),
                  onChange: () => toggleBatchItem(name)}),
                h('span', null, h('b', null, name),
                  h('small', null, lane
                    ? `↑${lane.ahead} ↓${lane.behind}${lane.merged ? ' · 已合并' : ''}`
                    : '没有可用的干净工作树')))
            })),
        batchPreview && h('div', {className: 'gt-batch-preview'},
          h('h3', null, batchPreview.dry_run ? '影响预览' : '执行结果'),
          h('ol', {className: 'gt-batch-plan'},
            ...batchPreview.steps.map(step => h('li', {key: step.index,
              className: step.ready === false ? 'blocked' : step.status || ''},
            h('strong', null, `${step.index}. ${
              {rebase: 'Rebase', merge: '快进合并', 'sync-worktree': '同步工作树',
                push: 'Push'}[step.type] || step.type} · ${step.branch || step.source}`),
            step.ready === false
              ? h('small', {className: 'gt-danger'}, step.reason)
              : h('code', null, step.command),
            step.status && h('small', null, `${
              {success: '成功', failed: '失败', conflict: '冲突暂停'}[step.status]
              || step.status}${step.message ? ` · ${step.message}` : ''}`))))))),
      h(Modal, {className: 'fp-dialog gt-dialog', open: !!selectedCommit, title: '提交详情',
        onOpenChange: open => { if (!open) onSelectCommit('') }},
        page.commits.some(c => c.parents.includes(selectedCommit)) && h('div', {className: 'gt-context'},
          h('div', {className: 'gt-children'},
            '直接子提交', page.commits.filter(c => c.parents.includes(selectedCommit)).map(c =>
              h('button', {key: c.sha, className: 'git-parent', title: c.subject,
                onClick: () => onSelectCommit(c.sha)}, c.short)))),
        h('div', {className: 'gt-detail-actions'},
          btn('从此提交新建分支', () => {
            const start = selectedCommit
            onSelectCommit('')
            openCreate(start)
          }, {size: 'sm', icon: icons.branch}),
          btn('Cherry-pick…', () => {
            const sha = selectedCommit
            onSelectCommit('')
            openPicked('cherry-pick', sha)
          }, {size: 'sm'}),
          btn('Revert…', () => {
            const sha = selectedCommit
            onSelectCommit('')
            openPicked('revert', sha)
          }, {size: 'sm'})),
        h(CommitDetail, {...detail,
          branchContext: commitBranchContext(data, selectedCommit),
          onSelect: onSelectCommit})),
      h(Modal, {className: 'fp-dialog git-action-dialog', open: !!managing,
        title: operationCopy.title, closeButton: true,
        onOpenChange: open => { if (!open && !actionBusy) setManaging(null) },
        footer: h(React.Fragment, null,
          btn('取消', () => setManaging(null), {disabled: actionBusy}),
          h(Button, {type: 'submit', form: 'git-operation-form',
            variant: operation === 'delete' ? 'glass' : 'filled',
            destructive: operation === 'delete', loading: actionBusy,
            disabled: actionBusy || (operation !== 'delete' && !target)},
          operationCopy.submit))},
      h('form', {id: 'git-operation-form', className: 'git-operation-form',
        onSubmit: runOperation},
        h('div', {className: 'git-op-summary'},
          h('code', null, managing?.branch || ''),
          operation !== 'delete' && h('span', null, '→'),
          operation !== 'delete' && h('code', null,
            operation === 'checkout'
              ? (worktrees.find(item => item.path === target)?.label || target || '选择工作树')
              : target || '选择目标')),
        (operation === 'merge' || operation === 'rebase') && managedTree
          && h(React.Fragment, null,
            h('label', {className: 'gt-agent-toggle' + (agentAssist ? ' on' : '')},
              h('input', {type: 'checkbox', checked: agentAssist,
                onChange: event => toggleAgentAssist(event.target.checked)}),
              h('span', null,
                h('b', null, 'Agent 辅助'),
                h('small', null, '分析双方改动与冲突风险；可由外部 Agent 接管'))),
            h(AgentTaskCard, {
              task: agentTask, busy: agentBusy, error: agentError,
              note: agentNote, onNoteChange: setAgentNote,
              onRefresh: () => requestAgentTask('analyze', {
                items: [{path: managedTree.path, target}],
              }),
              refreshLabel: '分析风险', compact: true,
              profile, onConfigure: configureAgentModel, onRun: runAgentResolution,
              runBusy: agentRunBusy, run: agentRun,
              onPause: pauseAgentResolution,
            })),
        operation !== 'delete' && h('label', null,
          operation === 'checkout' ? '要切换的工作树' : operation === 'push' ? '远端' : '目标分支',
          h(Choice, {items: targetItems(managing?.branch || '', operation), value: target,
            onValueChange: value => {
              setTarget(value)
              setAgentTask(null)
              setAgentError('')
            }, 'aria-label': '操作目标'})),
        operation === 'delete' ? h(React.Fragment, null,
          h('p', {className: 'git-op-warning danger'},
            '只会删除本地分支，不会删除远端分支；强制删除可能丢弃尚未合并的提交。'),
          h('label', {className: 'git-force'},
            h('input', {type: 'checkbox', checked: deleteForce,
              onChange: event => setDeleteForce(event.target.checked)}),
            '强制删除尚未完全合并的分支'))
          : operation === 'push' ? h(React.Fragment, null,
            h('p', {className: 'git-op-warning'},
              '推送后会把远端分支设置为当前上游；只有确认需要改写远端历史时才勾选强制推送。'),
            h('label', {className: 'git-force'},
              h('input', {type: 'checkbox', checked: pushForce,
                onChange: event => setPushForce(event.target.checked)}),
              '强制推送（--force-with-lease）'),
            pushForce && h('p', {className: 'git-op-warning danger'},
              '强制推送会改写远端历史，请确认没有覆盖协作者的新提交。'))
            : h('p', {className: 'git-op-warning'},
              operation === 'merge'
                ? '目标分支必须有干净的已检出工作树。发生冲突时，操作会停在冲突状态。'
                : operation === 'rebase'
                  ? 'Rebase 会改写源分支的提交历史，源分支必须有干净的已检出工作树。'
                  : '目标工作树必须干净，且该分支不能已在其他工作树中检出。'),
        actionError && h('p', {className: 'git-error', role: 'alert'}, actionError))),
      h(Modal, {className: 'fp-dialog git-action-dialog', open: createOpen,
        title: '新建分支', closeButton: true,
        onOpenChange: open => { if (!open && !actionBusy) setCreateOpen(false) },
        footer: h(React.Fragment, null,
          btn('取消', () => setCreateOpen(false), {disabled: actionBusy}),
          h(Button, {type: 'submit', form: 'git-create-form', variant: 'filled',
            loading: actionBusy, disabled: actionBusy || !createName.trim()}, '创建分支'))},
      h('form', {id: 'git-create-form', className: 'git-create-form', onSubmit: createBranch},
        h('p', {className: 'git-create-start'},
          '起点 ', h('code', null, createStart.slice(0, 7))),
        h('label', null, '新分支名',
          h(Input, {value: createName, onValueChange: setCreateName,
            placeholder: '例如 feature/new-panel', autoFocus: true,
            'aria-label': '新分支名'})),
        h('p', {className: 'git-op-note'},
          '只创建本地分支，不切换当前分支，也不会修改工作区。'),
        actionError && h('p', {className: 'git-error', role: 'alert'}, actionError))),
      h(Modal, {className: 'fp-dialog git-note-dialog', open: !!editing,
        title: editing ? `编辑 ${editing.branch}` : '', closeButton: true,
        onOpenChange: open => { if (!open && !saving) setEditing(null) },
        footer: h(React.Fragment, null,
          btn('取消', () => setEditing(null), {disabled: saving}),
          h(Button, {type: 'submit', form: 'git-note-form', variant: 'filled', loading: saving}, '保存'))},
      h('form', {id: 'git-note-form', className: 'git-note-form', onSubmit: saveNote},
        h('label', null, '负责 Agent',
          h(Input, {value: form.agent, onValueChange: value => setForm({...form, agent: value}),
            placeholder: 'Codex、Claude Code、DeepSeek…', 'aria-label': '负责 Agent'})),
        h('label', null, '开发状态',
          h(Choice, {items: STATUS_ITEMS, value: form.status,
            onValueChange: value => setForm({...form, status: value}), 'aria-label': '开发状态'})),
        h('label', null, '备注',
          h('textarea', {className: 'git-note-text', value: form.note, maxLength: 1000,
            onChange: event => setForm({...form, note: event.target.value}),
            placeholder: '例如：等待接口联调，或需要先合并上游修复。'})),
        error && h('p', {className: 'git-error', role: 'alert'}, error))),
      h(Modal, {className: 'fp-dialog git-commit-dialog', open: commitOpen,
        title: '创建提交', closeButton: true,
        onOpenChange: open => {
          if (!open && !actionBusy && !ignoreLoading && !ignoreSaving) setCommitOpen(false)
        },
        footer: h(Button, {type: 'submit', form: 'git-commit-form', variant: 'filled',
          className: 'git-commit-submit', loading: actionBusy, disabled: commitDisabled,
          title: '提交所选文件（Ctrl / Cmd + Enter）',
          'aria-keyshortcuts': 'Control+Enter Meta+Enter'},
        actionBusy ? '正在提交…'
          : commitSelectedCount ? `提交 ${commitSelectedCount} 个文件` : '提交')},
      h('form', {id: 'git-commit-form', className: 'git-commit-form', onSubmit: submitCommit,
        onKeyDown: event => {
          if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
            event.preventDefault()
            if (!commitDisabled && !ignoreOpen) submitCommit(event)
          }
        }},
      h('div', {className: 'git-commit-context'},
        h('div', {className: 'git-commit-branch'},
          h('span', {className: 'git-commit-branch-icon'}, icons.branch),
          h('div', {className: 'git-commit-branch-copy'},
            h('code', {title: commitBranch}, commitBranch),
            h('span', null, commitTarget?.label || '主工作树'))),
        worktrees.length > 1 && h('div', {className: 'git-commit-worktree'},
          h('span', {className: 'git-commit-worktree-label'}, '工作树'),
          h(Choice, {className: 'git-commit-worktree-select', items: worktreeItems, value: commitForm.path,
            disabled: actionBusy || ignoreOpen || ignoreSaving,
            onValueChange: changeCommitPath,
            'aria-label': '提交所在工作树'}))),
      h('div', {className: 'git-commit-divider'}),
      h('section', {className: 'git-commit-files'},
        h('div', {className: 'git-commit-files-head'},
          h('strong', null, '本次提交的文件'),
          h('div', {className: 'git-commit-files-tools'},
            h('span', null, commitLoading ? '读取中…'
              : `已选择 ${commitSelectedCount}/${commitFiles.length}`),
            btn(ignoreOpen ? '收起忽略设置' : '选择忽略文件', () => {
              if (ignoreOpen) closeIgnorePanel()
              else openIgnorePicker()
            }, {size: 'sm', disabled: actionBusy || ignoreSaving,
              title: '勾选当前工作树中不想提交的文件'}))),
        ignoreOpen && h('section', {className: 'git-ignore-editor',
          'aria-label': '忽略文件设置'},
        h('div', {className: 'git-ignore-editor-head'},
          h('strong', null, ignoreMode === 'files'
            ? '选择要忽略的文件' : '高级：直接编辑 .gitignore'),
          h('small', null, `${commitBranch} · ${commitTarget?.label || '当前工作树'}`)),
        ignoreMode === 'files'
          ? (ignoreCandidates.length
            ? h('div', {className: 'git-ignore-file-list', role: 'group',
              'aria-label': '可忽略的未跟踪文件'},
            ...ignoreCandidates.map(file => {
              const checked = ignoreSelectedSet.has(file.path)
              return h('label', {key: file.path,
                className: 'git-ignore-file' + (checked ? ' on' : ''),
                title: file.path},
              h('input', {type: 'checkbox', className: 'git-commit-check',
                checked, disabled: ignoreSaving,
                onChange: event => toggleIgnoreFile(
                  file.path, event.target.checked,
                )}),
              h('span', {className: 'git-commit-file-icon'}, icons.file),
              h('span', {className: 'git-commit-file-name'}, file.path),
              h('small', null, '未跟踪'))}))
            : h('p', {className: 'git-commit-state' + (commitLoadError ? ' error' : '')},
              commitLoading ? '正在读取待提交文件…'
                : commitLoadError || '当前没有可新忽略的未跟踪文件。'))
          : ignoreLoading
            ? h('p', {className: 'git-commit-state'}, '正在读取 .gitignore…')
            : h('textarea', {
              className: 'git-note-text git-ignore-text',
              value: ignoreContent,
              maxLength: 400000,
              disabled: ignoreSaving,
              spellCheck: false,
              onChange: event => {
                setIgnoreContent(event.target.value)
                setIgnoreError('')
              },
              placeholder: '# 每行一个要忽略的文件、目录或模式\nnode_modules/\n*.log',
              'aria-label': '.gitignore 内容',
            }),
        ignoreError && h('p', {className: 'git-error', role: 'alert'}, ignoreError),
        h('div', {className: 'git-ignore-actions'},
          ignoreMode === 'files'
            ? h(React.Fragment, null,
              btn('取消', closeIgnorePanel,
                {size: 'sm', disabled: ignoreSaving}),
              btn('高级规则', openGitignoreEditor,
                {size: 'sm', disabled: ignoreSaving}),
              h(Button, {type: 'button', variant: 'filled', size: 'sm',
                loading: ignoreSaving,
                disabled: ignoreSaving || commitLoading || !ignoreSelected.length,
                onClick: saveIgnoreFiles},
              ignoreSelected.length
                ? `忽略并刷新 (${ignoreSelected.length})` : '忽略并刷新'),
              h('small', null,
                '会为新选文件追加精确路径规则；文件本身不会被删除。'))
            : h(React.Fragment, null,
              btn('返回文件选择', openIgnorePicker,
                {size: 'sm', disabled: ignoreSaving}),
              btn('取消', closeIgnorePanel,
                {size: 'sm', disabled: ignoreSaving}),
              h(Button, {type: 'button', variant: 'filled', size: 'sm',
                loading: ignoreSaving, disabled: ignoreLoading || ignoreSaving,
                onClick: saveGitignore}, '保存并刷新'),
              h('small', null,
                '保存后会自动重新读取并选中可提交的 .gitignore 文件')))),
        commitLoading
          ? h('p', {className: 'git-commit-state'}, '正在读取未提交改动…')
          : commitLoadError
            ? h('p', {className: 'git-commit-state error', role: 'alert'}, commitLoadError)
            : !commitFiles.length
              ? h('p', {className: 'git-commit-state'},
                '当前工作树没有未提交改动，工作区是干净的。')
              : ignoreOpen ? null
              : h(React.Fragment, null,
                h('label', {className: 'git-commit-select-all'},
                  h('input', {type: 'checkbox', className: 'git-commit-check',
                    checked: commitAllSelected, disabled: actionBusy,
                    ref: node => { if (node) node.indeterminate = commitPartial },
                    onChange: toggleCommitAll, 'aria-label': '全选改动'}),
                  h('span', null, '全选改动')),
                h('div', {className: 'git-commit-file-list', role: 'group',
                  'aria-label': '本次提交的文件'},
                ...commitFiles.map(file => {
                  const checked = commitSelectedSet.has(file.path)
                  const code = String(file.code || 'M').toLowerCase()
                  return h('label', {key: file.path,
                    className: 'git-commit-file' + (checked ? ' on' : '')
                      + (file.conflict ? ' conflict' : ''),
                    title: file.old_path ? `${file.old_path} → ${file.path}` : file.path},
                  h('input', {type: 'checkbox', className: 'git-commit-check',
                    checked, disabled: actionBusy,
                    onChange: event => toggleCommitFile(file.path, event.target.checked)}),
                  h('span', {className: 'git-commit-file-icon'}, icons.file),
                  h('span', {className: 'git-commit-file-copy'},
                    h('span', {className: 'git-commit-file-name'}, file.path),
                    file.old_path && h('small', {className: 'git-commit-file-old'},
                      `来自 ${file.old_path}`)),
                  h('span', {className: `git-commit-file-status is-${code}`},
                    `${file.code || 'M'} · ${file.label || '修改'}`))})
              ))),
      h('div', {className: 'git-commit-divider'}),
      h('label', {className: 'git-commit-message'},
        h('span', null, '提交说明'),
        h('textarea', {className: 'git-note-text git-commit-text',
          ref: commitMessageRef,
          value: commitForm.message, maxLength: 2000, disabled: actionBusy,
          onChange: event => {
            setCommitForm({...commitForm, message: event.target.value})
            setActionError('')
          },
          placeholder: '例如：feat: 完善 Git Agent 工作流', autoFocus: true,
          'aria-label': '提交说明'})),
      h('div', {className: 'git-commit-preview'},
        h('strong', null, '本次操作预览'),
        h('p', null, `暂存并提交 ${commitSelectedCount} 个文件`),
        h('p', null, `其余 ${commitRemaining} 个文件的改动保留在工作区`),
        h('p', {className: 'git-commit-preview-note'}, '仅创建本地提交，不合并、不推送。')),
      actionError && h('p', {className: 'git-error', role: 'alert'}, actionError))),
      h(Modal, {className: 'fp-dialog git-action-dialog', open: fetchOpen,
        title: 'Fetch 远端更新', closeButton: true,
        onOpenChange: open => { if (!open && !actionBusy) setFetchOpen(false) },
        footer: h(React.Fragment, null,
          btn('取消', () => setFetchOpen(false), {disabled: actionBusy}),
          h(Button, {type: 'submit', form: 'git-fetch-form', variant: 'filled',
            loading: actionBusy,
            disabled: actionBusy || !remotes.length || !fetchForm.remote}, '开始 Fetch'))},
      h('form', {id: 'git-fetch-form', className: 'git-operation-form', onSubmit: submitFetch},
        h('div', {className: 'gt-dir-preview'},
          h('code', null, fetchForm.remote || '远端'), h('span', null, '→'),
          h('code', null, '所有远端跟踪引用')),
        remotes.length ? h('label', null, '远端',
          h(Choice, {items: remoteItems, value: fetchForm.remote, disabled: actionBusy,
            onValueChange: value => setFetchForm({...fetchForm, remote: value}),
            'aria-label': 'Fetch 远端'}))
          : h('p', {className: 'git-op-warning'}, '未配置远端仓库。'),
        h('label', {className: 'git-force'},
          h('input', {type: 'checkbox', checked: fetchForm.prune,
            disabled: actionBusy,
            onChange: event => setFetchForm({...fetchForm, prune: event.target.checked})}),
          '同时清理远端已删除的引用（--prune）'),
        h('p', {className: 'git-op-note'},
          '只更新远端跟踪引用，不会合并或修改本地分支。'),
        actionError && h('p', {className: 'git-error', role: 'alert'}, actionError))),
      h(Modal, {className: 'fp-dialog git-action-dialog', open: pushOpen,
        title: '推送到远端', closeButton: true,
        onOpenChange: open => { if (!open && !actionBusy) setPushOpen(false) },
        footer: h(React.Fragment, null,
          btn('取消', () => setPushOpen(false), {disabled: actionBusy}),
          h(Button, {type: 'submit', form: 'git-push-form', variant: 'filled',
            loading: actionBusy,
            disabled: actionBusy || !remotes.length
              || !pushForm.branch || !pushForm.remote},
          pushForm.branch === data.head?.branch ? '推送当前分支' : '推送分支'))},
      h('form', {id: 'git-push-form', className: 'git-operation-form', onSubmit: submitPush},
        h('div', {className: 'gt-dir-preview'},
          h('code', null, pushForm.branch || '当前分支'), h('span', null, '→'),
          h('code', null, `${pushForm.remote || '远端'}/${pushForm.branch || '…'}`)),
        h('label', null, '本地分支',
          h(Choice, {items: branchItems, value: pushForm.branch, disabled: actionBusy,
            onValueChange: value => setPushForm({...pushForm, branch: value}),
            'aria-label': '要推送的分支'})),
        remotes.length ? h('label', null, '远端',
          h(Choice, {items: remoteItems, value: pushForm.remote, disabled: actionBusy,
            onValueChange: value => setPushForm({...pushForm, remote: value}),
            'aria-label': '推送远端'}))
          : h('p', {className: 'git-op-warning'}, '未配置远端仓库。'),
        h('label', {className: 'git-force'},
          h('input', {type: 'checkbox', checked: pushForm.force,
            disabled: actionBusy,
            onChange: event => setPushForm({...pushForm, force: event.target.checked})}),
          '强制推送（--force-with-lease）'),
        pushForm.force && h('p', {className: 'git-op-warning danger'},
          '强制推送会改写远端历史，请确认没有覆盖协作者的新提交。'),
        h('p', {className: 'git-op-note'},
          '推送后会建立当前分支与远端分支的上游跟踪关系。'),
        actionError && h('p', {className: 'git-error', role: 'alert'}, actionError))),
      h(Modal, {className: 'fp-dialog git-action-dialog', open: syncOpen,
        title: '分支同步', closeButton: true,
        onOpenChange: open => { if (!open && !syncBusy) setSyncOpen(false) },
        footer: h(React.Fragment, null,
          btn('关闭', () => setSyncOpen(false), {disabled: syncBusy}),
          h(Button, {type: 'submit', form: 'git-branch-sync-form', variant: 'filled',
            loading: syncBusy,
            disabled: syncBusy || !remotes.length || !syncForm.branch || !syncForm.remote
              || (!syncBranchLocal && syncForm.direction === 'local-to-remote')},
          syncForm.direction === 'remote-to-local' ? '拉取远端更新'
            : syncForm.direction === 'local-to-remote' ? '推送本地提交' : '开始同步'))},
      h('form', {id: 'git-branch-sync-form', className: 'git-operation-form',
        onSubmit: submitBranchSync},
      h('div', {className: 'gt-dir-preview'},
        h('div', {className: 'gt-sync-end'},
          h('span', {className: 'gt-sync-end-label'}, '本地分支'),
          h('code', null, syncForm.branch
            ? (syncBranchLocal ? syncForm.branch : `${syncForm.branch}（尚未创建）`)
            : '请选择分支')),
        h('span', null, syncForm.direction === 'remote-to-local' ? '←'
          : syncForm.direction === 'local-to-remote' ? '→' : '↔'),
        h('div', {className: 'gt-sync-end'},
          h('span', {className: 'gt-sync-end-label'}, '远程分支'),
          h('code', null, `${syncForm.remote || '远程仓库'}/${
            syncUpstreamMatches
              ? syncUpstream.slice((syncForm.remote || '').length + 1)
              : syncForm.branch || '…'}`))),
      h('label', null, '分支',
        h(Choice, {items: syncBranchItems, value: syncForm.branch, disabled: syncBusy,
          onValueChange: value => {
            setSyncForm({...syncForm, branch: value,
              remote: localBranches.includes(value)
                ? (preferredRemote(value) || syncForm.remote) : syncForm.remote})
            setSyncResult(null)
            setSyncError('')
          }, 'aria-label': '要同步的分支'})),
      remotes.length ? h('label', null, '远程仓库',
        h(Choice, {items: remoteItems, value: syncForm.remote, disabled: syncBusy,
          onValueChange: value => {
            setSyncForm({...syncForm, remote: value})
            setSyncResult(null)
            setSyncError('')
          }, 'aria-label': '分支同步远端'}))
        : h('p', {className: 'git-op-warning'}, '未配置远端仓库。'),
      syncRemoteNotice && h('p', {className: 'git-op-warning'}, syncRemoteNotice),
      h('label', null, '同步方式',
        h(Choice, {items: SYNC_DIRECTION_ITEMS, value: syncForm.direction,
          disabled: syncBusy,
          onValueChange: value => {
            setSyncForm({...syncForm, direction: value})
            setSyncResult(null)
            setSyncError('')
          }, 'aria-label': '分支同步方式'})),
      !syncBranchLocal && syncForm.branch && syncForm.direction === 'local-to-remote'
        && h('p', {className: 'git-op-warning'},
          '本地没有这个分支，不能仅推送；请选择“自动同步”或“仅拉取远端更新”。'),
      h('p', {className: 'git-op-note'}, !syncBranchLocal && syncForm.branch
        ? `本地尚无分支 ${syncForm.branch}；拉取或双向同步会从 ${syncForm.remote}/${syncForm.branch} 创建本地分支并建立跟踪关系。`
        : syncUpstream
        ? syncUpstreamMatches
          ? `当前跟踪的远程分支：${syncUpstream} · ↑${syncLane.up_ahead} ↓${syncLane.up_behind}；同步会先 Fetch，再按实际关系拉取或推送。`
          : `本地分支跟踪 ${syncUpstream}，与所选远程仓库不同；对 ${syncForm.remote} 将按同名分支处理。`
        : `本地分支 ${syncForm.branch || ''} 尚未设置跟踪的远程分支；推送到远程仓库时会自动建立跟踪关系。`),
      h('p', {className: 'git-op-note'},
        syncForm.direction === 'remote-to-local'
          ? 'Fetch 只更新远端跟踪引用；本操作会继续快进本地分支，本地没有该分支时会创建并建立跟踪关系。未提交改动、锁定或分叉时会停止。'
          : syncForm.direction === 'local-to-remote'
            ? '先 Fetch 核对远端与上游关系，再把本地提交普通推送到远端；远端领先或分叉时停止，绝不强推。'
            : '远端领先时快进本地分支，本地领先时普通 Push 到远端；本地没有该分支时从远端创建并建立跟踪关系；一致时不写入，分叉时停止，不强推、不重置。'),
      syncResult && h('div', {className: 'gt-sync-result'},
        h('strong', null, syncResult.message || '同步完成'),
        h('ol', null, ...(syncResult.steps || []).map((step, index) => h('li',
          {key: index, className: step.status},
        h('span', null, {fetch: 'Fetch', 'fast-forward': '快进', create: '创建分支',
          push: 'Push'}[step.action] || step.action),
        h('b', null, {success: '完成', none: '无需执行',
          skipped: '跳过', failed: '失败'}[step.status] || step.status),
        h('small', null, step.message))))),
      syncError && h('p', {className: 'git-error', role: 'alert'}, syncError))),
      h(Modal, {className: 'fp-dialog git-action-dialog', open: !!picked,
        title: picked ? (picked.action === 'cherry-pick' ? 'Cherry-pick 提交' : 'Revert 提交') : '',
        closeButton: true,
        onOpenChange: open => { if (!open && !actionBusy) setPicked(null) },
        footer: h(React.Fragment, null,
          btn('取消', () => setPicked(null), {disabled: actionBusy}),
          h(Button, {type: 'submit', form: 'git-picked-form', variant: 'filled',
            loading: actionBusy, disabled: actionBusy || !picked || !pickedTarget},
          picked?.action === 'cherry-pick' ? 'Cherry-pick 到此分支' : 'Revert 到此分支'))},
      h('form', {id: 'git-picked-form', className: 'git-operation-form', onSubmit: runPicked},
        h('div', {className: 'gt-dir-preview'},
          h('code', null, picked?.short || ''), h('span', null, '→'),
          h('code', null, pickedTarget || '选择目标')),
        picked?.subject && h('p', {className: 'git-create-start'}, picked.subject),
        h('label', null, '目标分支',
          h(Choice, {items: cleanBranchItems, value: pickedTarget, disabled: actionBusy,
            onValueChange: setPickedTarget, 'aria-label': '目标分支'})),
        h('p', {className: 'git-op-warning'},
          '目标分支必须有干净的已检出工作树。发生冲突时，操作会停在冲突状态。'),
        actionError && h('p', {className: 'git-error', role: 'alert'}, actionError))),
      h(Modal, {className: 'fp-dialog git-worktree-dialog', open: worktreeOpen,
        title: '工作树管理', closeButton: true,
        onOpenChange: open => {
          if (!open) {
            setWorktreeOpen(false)
            setBatchDeleteOpen(false)
            setBatchDeleteError('')
          }
        },
        footer: btn('关闭', () => setWorktreeOpen(false))},
      h('div', {className: 'gt-worktree-batchbar'},
        h('label', {className: 'gt-worktree-selectall'},
          h('input', {type: 'checkbox', checked: allWorktreesSelected,
            disabled: !deletableWorktrees.length,
            onChange: event => toggleAllWorktrees(event.target.checked),
            'aria-label': '选择全部可删除工作树'}),
          h('span', null, `选择可删除工作树（${selectedWorktrees.length}/${deletableWorktrees.length}）`)),
        h('div', {className: 'gt-worktree-batch-actions'},
          btn('多工作树集成…', () => { setWorktreeOpen(false); openIntegrate() }, {size: 'sm',
            icon: icons.branch, disabled: !integrationCandidates.length,
            title: '把多个工作树分支依次集成到目标分支'}),
          btn(batchDeleteOpen ? '收起批量删除' : `批量删除所选（${selectedWorktrees.length}）`, () => {
            if (batchDeleteOpen) {
              setBatchDeleteOpen(false)
              setBatchDeleteError('')
            } else {
              openBatchDelete()
            }
          }, {size: 'sm', className: 'gt-danger',
            disabled: !selectedWorktrees.length && !batchDeleteOpen,
            title: '批量移除所选工作树目录和 Git 工作树登记，保留分支'}))),
      h('div', {className: 'gt-worktree-list'},
        worktrees.map(item => {
          const current = item.path === data.path
          const extra = [
            item.lock_reason ? `锁定原因：${item.lock_reason}` : '',
            item.agent || item.status
              ? `${item.agent || '未指派'} · ${item.status ? statusLabel(item.status) : '未设置'}` : '',
          ].filter(Boolean).join(' · ')
          return h('div', {className: 'gt-worktree-row', key: item.path},
            h('div', {className: 'gt-worktree-meta'},
              item.label !== '主工作树' && h('label', {className: 'gt-worktree-select'},
                h('input', {type: 'checkbox', checked: selectedWorktreeSet.has(item.path),
                  disabled: Boolean(findDeleteJobForPath(item.path)?.status === 'running'),
                  onChange: event => toggleWorktreeSelected(item.path, event.target.checked)}),
                h('span', null, '选择此工作树')),
              h('div', {className: 'gt-worktree-title'},
                h('strong', {title: item.label}, item.label),
                h('code', {className: 'gt-worktree-branch',
                  title: item.detached ? '分离 HEAD' : item.branch || '分离 HEAD'},
                  item.detached ? '分离 HEAD' : item.branch || '分离 HEAD')),
              h('small', {className: 'gt-worktree-path', title: item.path}, item.path),
              h('div', {className: 'gt-worktree-tags'},
                current && h('span', {className: 'gt-worktree-tag current'}, '当前工作树'),
                h('span', {className: 'gt-worktree-tag ' + (item.dirty ? 'warn' : 'clean')},
                  item.dirty ? `${item.dirty} 个未提交` : '工作区干净'),
                item.locked && h('span', {className: 'gt-worktree-tag danger'}, '已锁定'),
                item.operation && h('span', {className: 'gt-worktree-tag warn'},
                  `正在 ${item.operation}`),
                item.base && h('span', {className: 'gt-worktree-tag'}, `目标 ${item.base}`),
                (item.ahead || item.behind) && h('span', {className: 'gt-worktree-tag'},
                  `↑${item.ahead} ↓${item.behind}`)),
              extra && h('small', {className: 'gt-worktree-extra'}, extra)),
            h('div', {className: 'gt-worktree-actions'},
              !current && btn('设为当前', () => {
                onOpenPath(item.path)
                setWorktreeOpen(false)
              }, {size: 'sm', title: '设为当前工作树：切换 FlowPilot 当前打开和操作的工作树，不改变任何 Git 分支'}),
              btn('切换分支', () => {
                setWorktreeOpen(false)
                openSwitchBranch(item)
              }, {size: 'sm', title: '切换工作分支：把这个工作树切换到另一个本地分支'}),
              btn('集成', () => { setWorktreeOpen(false); openIntegrate(item) }, {size: 'sm',
                disabled: item.dirty > 0 || item.locked || !!item.operation,
                title: 'Rebase 到目标分支最新提交，再快进合并'}),
              h('details', {className: 'gt-worktree-more'},
                h('summary', null, '更多'),
                h('div', {className: 'gt-worktree-more-menu'},
                  btn('同步目标', () => openWorktreeAction('sync-target', item), {size: 'sm',
                    disabled: item.locked || item.dirty > 0,
                    title: '把目标分支的最新提交同步到这个工作树'}),
                  btn('同步上游', () => openWorktreeAction('sync', item), {size: 'sm',
                    title: 'Fetch 并快进到分支的远端上游'}),
                  item.label !== '主工作树' && btn(item.locked ? '解锁' : '锁定',
                    () => toggleWorktreeLock(item), {size: 'sm', disabled: actionBusy}),
                  item.label !== '主工作树' && (() => {
                    const rowJob = findDeleteJobForPath(item.path)
                    const rowDeleting = rowJob && rowJob.status === 'running'
                    return btn(rowDeleting ? `删除中（${rowJob.phase_label}）` : '删除工作树',
                      () => openWorktreeAction('delete', item),
                      {size: 'sm', className: 'gt-danger'})
                  })()))))
        })),
      batchDeleteOpen && h('form', {className: 'git-operation-form gt-worktree-confirm',
        onSubmit: submitBatchDelete},
        h('h3', null, `批量删除工作树（${selectedWorktrees.length}）`),
        h('div', {className: 'gt-worktree-batch-list'},
          selectedWorktrees.map(item => h('div', {className: 'gt-worktree-batch-item', key: item.path},
            h('strong', {title: item.label}, item.label),
            h('code', {className: 'gt-worktree-branch',
              title: item.detached ? '分离 HEAD' : item.branch || '分离 HEAD'},
              item.detached ? '分离 HEAD' : item.branch || '分离 HEAD'),
            item.dirty > 0 && h('span', {className: 'gt-worktree-tag warn'},
              `${item.dirty} 个未提交`),
            item.locked && h('span', {className: 'gt-worktree-tag danger'}, '已锁定'),
            h('small', {title: item.path}, item.path)))),
        batchDeleteConfirmations.length > 0 && h('div', {className: 'gt-delete-confirm-scope'},
          batchDeleteConfirmations.map(item => h('div', {key: item.path, className: 'gt-delete-confirm-item'},
            h('strong', {title: item.path}, item.path),
            h('p', null, item.confirmation?.message || item.error || '请确认删除范围。')))),
        h('p', {className: 'git-op-note'},
          '移除所选工作树的目录和 Git 工作树登记，分支会保留。检测到未跟踪或忽略内容时会先列出范围与风险，确认一次后再清理；已跟踪未提交改动仍禁止删除。'),
        batchDeleteError && h('p', {className: 'git-error', role: 'alert'}, batchDeleteError),
        h('div', {className: 'gt-menu-actions'},
          btn('取消', () => {
            setBatchDeleteOpen(false)
            setBatchDeleteError('')
            setBatchDeleteConfirmations([])
          }, {size: 'sm', disabled: batchDeleteBusy}),
          h(Button, {type: 'submit', size: 'sm', loading: batchDeleteBusy,
            variant: 'glass', destructive: true,
            disabled: batchDeleteBusy || !selectedWorktrees.length},
          batchDeleteConfirmations.length
            ? `确认清理并删除 ${selectedWorktrees.length} 个工作树`
            : `确认删除 ${selectedWorktrees.length} 个工作树`))),
      worktreeAction
        ? h('form', {className: 'git-operation-form gt-worktree-confirm', onSubmit: submitWorktree},
          h('h3', null, worktreeAction.kind === 'sync' ? '同步上游'
            : worktreeAction.kind === 'sync-target' ? '同步目标分支'
              : worktreeAction.kind === 'delete' ? '删除工作树' : '工作树操作'),
          h('div', {className: 'gt-dir-preview'},
            h('code', null, worktreeAction.worktree.label), h('span', null, '→'),
            h('code', null, worktreeAction.kind === 'sync' ? '远端上游最新'
              : worktreeAction.kind === 'sync-target' ? (worktreeForm.source || '目标分支')
                : '移除工作树')),
          worktreeAction.kind === 'sync' && (remotes.length
            ? h('label', null, '远端',
              h(Choice, {items: remoteItems, value: worktreeForm.remote, disabled: actionBusy,
                onValueChange: value => setWorktreeForm({...worktreeForm, remote: value}),
                'aria-label': '同步远端'}))
            : h('p', {className: 'git-op-warning'}, '未配置远端，无法同步。')),
          worktreeAction.kind === 'sync-target' && h(React.Fragment, null,
            h('label', null, '目标分支',
              h(Choice, {items: branchItems, value: worktreeForm.source, disabled: actionBusy,
                onValueChange: value => setWorktreeForm({...worktreeForm, source: value}),
                'aria-label': '同步目标分支'})),
            h('label', null, '同步方式',
              h(Choice, {items: [
                {value: 'auto', label: '自动（无分叉时快进）'},
                {value: 'rebase', label: 'Rebase 到目标分支'},
                {value: 'merge', label: 'Merge 目标分支'},
              ], value: worktreeForm.strategy, disabled: actionBusy,
              onValueChange: value => setWorktreeForm({...worktreeForm, strategy: value}),
              'aria-label': '同步方式'})),
            h('p', {className: 'git-op-warning'},
              '工作树有独立提交且与目标分支分叉时，必须明确选择 Rebase 或 Merge；'
              + '不会用 Reset 覆盖提交或未提交文件。')),
          worktreeAction.kind === 'delete' && (() => {
            const activeJob = findDeleteJobForPath(worktreeAction.worktree.path)
            const deleting = Boolean(activeJob && activeJob.status === 'running')
            return h(React.Fragment, null,
              worktreeDeleteConfirmation && h('div', {className: 'gt-delete-confirm-scope'},
                h('strong', null, '将一并清理以下内容'),
                h('p', null, worktreeDeleteConfirmation.message || '请确认删除范围。')),
              deleting && h('p', {className: 'git-op-warning', role: 'status'},
                activeJob.cancelable
                  ? `正在${activeJob.phase_label}… 尚未开始物理删除，可点击“取消”终止任务，或直接关闭弹窗在后台运行。`
                  : `正在${activeJob.phase_label}… 已进入物理删除阶段，暂不可中断；您可以先关闭弹窗查看其他内容。`))
          })(),
          actionError && h('p', {className: 'git-error', role: 'alert'}, actionError),
          (() => {
            const activeJob = worktreeAction.kind === 'delete'
              ? findDeleteJobForPath(worktreeAction.worktree.path) : null
            const deleting = Boolean(activeJob && activeJob.status === 'running')
            const cancelDisabled = deleting && (!activeJob.cancelable || cancellingJobId === activeJob.job_id)
            return h('div', {className: 'gt-menu-actions'},
              btn(
                deleting ? (cancellingJobId === activeJob.job_id ? '取消中…' : '取消') : '取消',
                () => {
                  if (deleting) {
                    if (activeJob.cancelable) cancelDeleteJob(activeJob)
                  } else {
                    setWorktreeAction(null)
                    setActionError('')
                    setWorktreeDeleteConfirmation(null)
                  }
                },
                {size: 'sm', disabled: cancelDisabled},
              ),
              h(Button, {type: 'submit', size: 'sm', loading: actionBusy || deleting,
                variant: worktreeAction.kind === 'delete' ? 'glass' : 'filled',
                destructive: worktreeAction.kind === 'delete',
                disabled: actionBusy || deleting
                  || (worktreeAction.kind === 'sync' && !remotes.length)
                  || (worktreeAction.kind === 'sync-target' && !worktreeForm.source)},
                worktreeAction.kind === 'sync' ? '确认同步'
                  : worktreeAction.kind === 'sync-target' ? '开始同步'
                    : deleting ? `${activeJob.phase_label}…`
                      : worktreeDeleteConfirmation ? '确认清理并删除' : '删除工作树'))
          })())
        : h('form', {className: 'git-operation-form gt-worktree-create', onSubmit: submitWorktree},
          h('h3', null, '新建工作树'),
          h(SegmentedControl, {className: 'gt-worktree-modes', items: [
            {value: 'branch', label: '新建分支'},
            {value: 'detached', label: '分离 HEAD'},
            {value: 'existing', label: '使用已有分支'},
          ], value: worktreeForm.mode,
          onValueChange: value => setWorktreeForm({...worktreeForm, mode: value,
            path: '', branch: value === 'branch' ? worktreeForm.branch : ''})}),
          h('div', {className: 'gt-dir-preview'},
            h('code', null, worktreeForm.mode === 'existing' ? (worktreeForm.branch || '选择分支')
              : (worktreeForm.start || 'HEAD').slice(0, 7)
                + (worktreeForm.mode === 'branch' && worktreeForm.branch
                  ? ` → ${worktreeForm.branch}` : '')),
            h('span', null, '→'),
            h('code', {title: worktreeForm.path || '自动生成路径'}, worktreeForm.path || '自动生成路径')),
          h('label', null, '基准分支（默认集成目标）',
            h(Choice, {items: branchItems, value: worktreeForm.base, disabled: actionBusy,
              onValueChange: value => setWorktreeForm({...worktreeForm, base: value}),
              'aria-label': '基准分支'})),
          worktreeForm.mode === 'branch' && h('label', null, '起点分支或提交',
            h(Input, {value: worktreeForm.start,
              onValueChange: value => setWorktreeForm({...worktreeForm, start: value}),
              placeholder: '例如 main 或提交编号', 'aria-label': '工作树起点'})),
          worktreeForm.mode === 'detached' && h('label', null, '分离 HEAD 的起点',
            h(Input, {value: worktreeForm.start,
              onValueChange: value => setWorktreeForm({...worktreeForm, start: value}),
              placeholder: '例如 main 或提交编号', 'aria-label': '分离 HEAD 起点'})),
          worktreeForm.mode === 'branch' && h('label', null, '新分支名称',
            h(Input, {value: worktreeForm.branch,
              onValueChange: value => setWorktreeForm({...worktreeForm, branch: value}),
              placeholder: '例如 feature/new-panel', 'aria-label': '工作树分支'})),
          worktreeForm.mode === 'existing' && h('label', null, '已有本地分支',
            h(Choice, {items: availableBranchItems, value: worktreeForm.branch, disabled: actionBusy,
              onValueChange: value => setWorktreeForm({...worktreeForm, branch: value}),
              'aria-label': '已有本地分支', placeholder: '选择未被工作树占用的分支'})),
          worktreeForm.mode === 'existing' && !availableBranchItems.length
            && h('p', {className: 'git-op-warning'}, '本地分支均已被工作树占用。'),
          h('label', null, '工作树路径（可留空）',
            h(Input, {value: worktreeForm.path,
              onValueChange: value => setWorktreeForm({...worktreeForm, path: value}),
              placeholder: '留空则自动生成不重复路径', 'aria-label': '工作树路径'})),
          h('p', {className: 'gt-worktree-note'},
            worktreeForm.mode === 'branch'
              ? '从起点创建新分支和独立工作树，适合正式开发和多人协作。'
              : worktreeForm.mode === 'detached'
                ? '只创建工作树，不创建分支；集成时会保存 HEAD 锚点，避免清理工作树后丢失提交。'
                : '检出已有分支，不会新建分支；该分支必须先脱离其他工作树。'),
          actionError && h('p', {className: 'git-error', role: 'alert'}, actionError),
          h('div', {className: 'gt-menu-actions'},
            h(Button, {type: 'submit', variant: 'filled', size: 'sm', loading: actionBusy,
              disabled: actionBusy
                || (worktreeForm.mode === 'branch' && !worktreeForm.branch.trim())
                || (worktreeForm.mode === 'existing' && !worktreeForm.branch)},
              '创建工作树')))),
      h(Modal, {className: 'fp-dialog git-action-dialog', open: switchOpen,
        title: switchTree ? `切换 ${switchTree.label} 的工作分支` : '切换工作分支',
        closeButton: true,
        onOpenChange: open => { if (!open && !switchBusy) setSwitchOpen(false) },
        footer: h(React.Fragment, null,
          btn('取消', () => setSwitchOpen(false), {disabled: switchBusy}),
          switchCanCarry && h(Button, {
            type: 'button',
            variant: 'filled',
            loading: switchBusy,
            disabled: switchBusy || !switchBranch,
            onClick: () => performSwitchBranch(true),
          }, '携带改动切换'),
          !switchCanCarry && h(Button, {type: 'submit', form: 'git-switch-worktree-form',
            variant: 'filled', loading: switchBusy,
            disabled: switchBusy || !switchBranch || !!switchBlockedReason},
          '切换工作分支'))},
      h('form', {id: 'git-switch-worktree-form', className: 'git-operation-form',
        onSubmit: submitSwitchBranch},
      h('div', {className: 'git-op-summary'},
        h('code', null, switchTree?.branch
          || (switchTree?.detached ? '分离 HEAD' : '当前分支')),
        h('span', null, '→'),
        h('code', null, switchBranch || '选择目标分支')),
      h('p', {className: 'git-op-note'},
        switchTree?.path || '选择一个工作树'),
      h('label', null, '目标本地分支',
        h(Choice, {items: switchBranchItems, value: switchBranch, disabled: switchBusy,
          onValueChange: value => { setSwitchBranch(value); setSwitchError('') },
          'aria-label': '工作树目标分支', placeholder: '选择另一个本地分支'})),
      switchBlockedReason
        ? h('p', {className: 'git-op-warning danger'}, switchBlockedReason)
        : h('p', {className: 'git-op-warning'},
          '只切换所选工作树，不影响其他工作树。目标分支不能已在其他工作树中检出，'
          + '工作树必须干净、未锁定且没有未完成的 Git 操作。'),
      switchTree?.dirty > 0 && h('p', {className: 'git-op-note'},
        'Git 的“暂存”通常指把改动加入暂存区，并不会让工作树变干净。'
        + '“携带改动切换”会先用 git stash 收起已跟踪和未跟踪改动，切换后再尝试恢复；'
        + '若恢复冲突，改动仍保留在 stash@{0}。'),
      switchError && h('p', {className: 'git-error', role: 'alert'}, switchError))),
      h(Modal, {className: 'fp-dialog gt-dialog gt-integrate-dialog', open: integrateOpen,
        title: '集成工作树到目标分支', closeButton: true,
        onOpenChange: open => { if (!open && !integrateBusy) setIntegrateOpen(false) },
        footer: h(React.Fragment, null,
          h(Button, {type: 'button', variant: 'filled', loading: integrateBusy,
            disabled: integrateBusy || !integrateSelected.length,
            onClick: () => runIntegration(true)}, '在 Git 树上预览'),
          btn('关闭', () => setIntegrateOpen(false), {disabled: integrateBusy}))},
      h('div', {className: 'gt-integrate-body'},
        h('p', {className: 'gt-batch-hint'},
          '按下方顺序逐个执行：先把工作树 Rebase 到目标分支最新提交，再在目标分支工作树中快进合并。'
          + '每一项都基于前一项完成后的最新目标分支。遇到冲突、未提交修改或锁定会暂停队列。'),
        h('label', {className: 'gt-agent-toggle' + (agentAssist ? ' on' : '')},
          h('input', {type: 'checkbox', checked: agentAssist,
            onChange: event => toggleAgentAssist(event.target.checked)}),
          h('span', null,
            h('b', null, 'Agent 自动辅助'),
            h('small', null, '自动生成风险分析、冲突接管和集成后验证任务；Git 命令仍由 FlowPilot 执行'))),
        (agentAssist || agentTask || agentError) && h(AgentTaskCard, {
          task: agentTask, busy: agentBusy, error: agentError,
          note: agentNote, onNoteChange: setAgentNote,
          onRefresh: () => requestAgentTask('analyze'),
          refreshLabel: agentTask?.phase === 'verify' ? '重新验证' : '分析风险',
          profile, onConfigure: configureAgentModel, onRun: runAgentResolution,
          runBusy: agentRunBusy, run: agentRun,
          onPause: pauseAgentResolution,
        }),
        !integrationCandidates.length && h('p', {className: 'gt-focus-empty'},
          '没有干净、未锁定且可用的工作树。'),
        integrateError && h('p', {className: 'git-error', role: 'alert'}, integrateError),
        h('div', {className: 'gt-integrate-items'},
          integrationCandidates.map(item => {
            const index = integrateSelected.indexOf(item.path)
            const selected = index >= 0
            const targets = cleanBranchItems.filter(option => option.value !== item.branch)
            return h('div', {key: item.path,
              className: 'gt-integrate-item' + (selected ? ' on' : '')},
            h('label', {className: 'gt-integrate-check'},
              h('input', {type: 'checkbox', checked: selected,
                onChange: () => toggleIntegrate(item.path)}),
              h('span', {className: 'gt-integrate-order'}, selected ? index + 1 : '—'),
              h('span', {className: 'gt-integrate-meta'},
                h('b', null, item.label, ' · ', item.detached ? '分离 HEAD' : item.branch || '分离 HEAD'),
                h('small', null,
                  [item.path, item.base ? `目标 ${item.base}` : '',
                    item.ahead || item.behind ? `↑${item.ahead} ↓${item.behind}` : '']
                    .filter(Boolean).join(' · ')))),
            selected && h('div', {className: 'gt-integrate-controls'},
              btn('↑', () => moveIntegrate(item.path, -1), {size: 'sm',
                disabled: index === 0, 'aria-label': '上移集成顺序'}),
              btn('↓', () => moveIntegrate(item.path, 1), {size: 'sm',
                disabled: index === integrateSelected.length - 1, 'aria-label': '下移集成顺序'}),
              h(Choice, {items: targets, value: integrateTargets[item.path] || '',
                onValueChange: value => { setIntegrateTargets(old => ({...old, [item.path]: value}))
                  setIntegratePreview(null) },
                'aria-label': `${item.label} 的集成目标`})))
          })),
        h('p', {className: 'gt-worktree-note'},
          '预览会关闭本面板，并在 Git 树上用虚线节点展示 Rebase 与快进后的虚拟状态；'
          + '确认后才执行真实操作。'))))
  }

  return function GitTree({models, path, githubStatus, loadGitHubStatus, onOpenPath}) {
    const [mode, setMode] = useState('topology')
    const [integration, setIntegration] = useState(
      () => readIntegration(path || '__current__'))
    const [focusState, setFocusState] = useState(() =>
      readFocus(path || '__current__') || {mode: 'solo', branches: []})
    const [scope, setScope] = useState('all')
    const [topo, setTopo] = useState(() => {
      const key = topologyCacheKey(
        path, integration, focusState?.branches || [], scope,
      )
      return readTopologyCache(key)?.data || null
    })
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    const [refresh, setRefresh] = useState(0)
    const [refreshing, setRefreshing] = useState(false)
    const [selectedCommit, setSelectedCommit] = useState('')
    const [notice, setNotice] = useState('')
    const [githubPulls, setGithubPulls] = useState([])
    const [githubOpen, setGithubOpen] = useState(false)
    const [githubInitialView, setGithubInitialView] = useState('list')
    const [githubInitialBranch, setGithubInitialBranch] = useState('')
    const [githubInitialNumber, setGithubInitialNumber] = useState(0)
    const [githubRevision, setGithubRevision] = useState(0)
    const [githubIgnoreUpstream, setGithubIgnoreUpstream] = useState(false)
    const [upstreamUpdate, setUpstreamUpdate] = useState(null)
    const [moreOpen, setMoreOpen] = useState(false)
    const moreMenuMotion = useAnimatedPresence(React, moreOpen, {mode: 'popover'})
    const [morePos, setMorePos] = useState({left: 0, top: 0, maxHeight: 360})
    const moreTrigger = useRef(null)
    const moreMenu = useRef(null)
    const actionsRef = useRef(null)
    const dataKey = useRef([path, integration].join('|'))
    const lastTopology = useRef(topo)
    const upstreamNotified = useRef('')

    useEffect(() => {
      if (!moreOpen) return undefined
      const close = event => {
        if (moreMenu.current?.contains(event.target) || moreTrigger.current?.contains(event.target)) return
        setMoreOpen(false)
      }
      const key = event => {
        if (event.key === 'Escape') {
          setMoreOpen(false)
          moreTrigger.current?.focus?.()
        }
      }
      const reposition = () => setMoreOpen(false)
      const frame = window.requestAnimationFrame(() => {
        moreMenu.current?.querySelector('[role="menuitem"]:not([disabled])')?.focus()
      })
      document.addEventListener('pointerdown', close, true)
      document.addEventListener('keydown', key)
      window.addEventListener('resize', reposition)
      return () => {
        window.cancelAnimationFrame(frame)
        document.removeEventListener('pointerdown', close, true)
        document.removeEventListener('keydown', key)
        window.removeEventListener('resize', reposition)
      }
    }, [moreOpen])

    function openMore(event) {
      const trigger = event.currentTarget
      moreTrigger.current = trigger
      if (moreOpen) {
        setMoreOpen(false)
        return
      }
      actionsRef.current?.closeView?.()
      const rect = trigger.getBoundingClientRect()
      const width = Math.min(244, window.innerWidth - 24)
      const spaceBelow = window.innerHeight - rect.bottom - 20
      const spaceAbove = rect.top - 12
      const openAbove = spaceBelow < 320 && spaceAbove > spaceBelow
      setMorePos({
        left: Math.max(12, Math.min(rect.right - width, window.innerWidth - width - 12)),
        top: openAbove ? Math.max(12, rect.top - 8 - Math.min(420, spaceAbove)) : rect.bottom + 8,
        maxHeight: Math.max(180, Math.min(420, openAbove ? spaceAbove : spaceBelow)),
      })
      setMoreOpen(true)
    }

    function openGitHub(view = 'list', options = {}) {
      setGithubInitialView(view)
      setGithubInitialBranch(options.branch || '')
      setGithubInitialNumber(Number(options.number) || 0)
      setGithubIgnoreUpstream(!!options.loginOnly)
      setGithubOpen(true)
      loadGitHubStatus()
      if (view === 'list' || view === 'detail') {
        setGithubRevision(value => value + 1)
      }
    }

    useEffect(() => {
      let live = true
      const focus = focusState?.branches || []
      const focusMode = focusState?.mode || 'solo'
      const identity = [path, integration].join('|')
      const cacheKey = topologyCacheKey(path, integration, focus, scope)
      const cached = readTopologyCache(cacheKey)
      const hasCached = !!cached?.data
      setError('')
      if (cached?.data || dataKey.current !== identity) lastTopology.current = cached?.data || null
      if (cached?.data) setTopo(cached.data)
      if (dataKey.current !== identity) {
        dataKey.current = identity
        setSelectedCommit('')
        if (!cached?.data) setTopo(null)
      }
      if (cached?.data && refresh === 0
          && Date.now() - cached.at < TOPOLOGY_CACHE_TTL) {
        setBusy(false)
        const next = reconcileFocus(focusState, cached.data)
        if (next !== focusState
            && (next.mode !== focusMode
              || next.branches.join('\u0001') !== focus.join('\u0001'))) {
          setFocusState(next)
          writeFocus(path || '__current__', next)
        }
        return undefined
      }
      setBusy(true)
      loadTopology(request, path, integration, focus, scope, refresh > 0).then(graph => {
        if (!live) return
        lastTopology.current = graph
        setTopo(graph)
        const next = reconcileFocus(focusState, graph)
        if (next !== focusState
            && (next.mode !== focusMode
              || next.branches.join('\u0001') !== focus.join('\u0001'))) {
          const nextSet = new Set(next.branches || [])
          const allShown = next.mode === 'all'
            || (focus.length === 0 && (graph.lanes || []).every(lane => nextSet.has(lane.branch)))
          rememberTopologyCache(
            topologyCacheKey(path, integration, next.branches || [], scope),
            graph, allShown ? Date.now() : 0,
          )
          setFocusState(next)
          writeFocus(path || '__current__', next)
        }
      }).catch(problem => {
        if (!live) return
        if (hasCached) {
          setNotice(`Git 拓扑刷新失败，继续显示上次缓存：${problemText(problem)}`)
          return
        }
        if (integration && problemText(problem).includes('找不到这个集成分支')) {
          setIntegration('')
          writeIntegration(path || '__current__', '')
          setNotice('保存的集成分支已不存在，已自动回退到默认集成。')
          return
        }
        setError(String(problem))
      }).finally(() => {
        if (live) {
          setBusy(false)
          setRefreshing(false)
        }
      })
      return () => { live = false }
    }, [path, integration, focusState, scope, refresh])


    useEffect(() => {
      let live = true
      if (!githubStatus?.connected || !githubStatus?.fork?.is_fork) {
        setGithubPulls([])
        return () => { live = false }
      }
      request('/github/pulls' + withRepo(path, {
        state: 'all', per_page: 100, page: 1, include_checks: 1,
      })).then(result => {
        if (live) setGithubPulls(result.pulls || [])
      }).catch(() => {
        if (live) setGithubPulls([])
      })
      return () => { live = false }
    }, [path, githubStatus?.connected, githubStatus?.fork?.is_fork,
      githubStatus?.repository?.full_name, githubRevision])

    function reconcileFocus(state, graph) {
      if (!state) return {mode: 'solo', branches: soloFocus(graph)}
      if (state.mode === 'all') return state.branches.length ? {...state, branches: []} : state
      if (state.mode === 'solo' || state.mode === 'remote') {
        const branches = state.mode === 'solo' ? soloFocus(graph) : remoteFocus(graph)
        if (branches.join('\u0001') === state.branches.join('\u0001')) return state
        return {mode: state.mode, branches}
      }
      const missing = new Set(graph.filter?.missing || [])
      if (!missing.size) return state
      const branches = state.branches.filter(name => !missing.has(name))
      return branches.length ? {mode: 'custom', branches} : {mode: 'all', branches: []}
    }

    useEffect(() => {
      if (!notice) return
      const timer = window.setTimeout(() => setNotice(''), 5000)
      return () => window.clearTimeout(timer)
    }, [notice])


    function chooseIntegration(value) {
      setIntegration(value)
      writeIntegration(path || '__current__', value)
    }

    function chooseFocus(value) {
      setFocusState(value)
      writeFocus(path || '__current__', value)
    }

    const head = topo?.head
    const forkReady = githubStatus?.fork?.is_fork === true
    const openGithubPullCount = githubPulls.filter(
      pull => pull.state === 'open' && !pull.merged,
    ).length
    const localMainDifference = useMemo(() => {
      const refs = new Map((topo?.refs || [])
        .filter(ref => ref.group === 'branch' || ref.group === 'remote')
        .map(ref => [ref.name, ref.sha]))
      const upstreamSha = refs.get('upstream/main')
      if (!upstreamSha) return null
      const originSha = refs.get('origin/main') || ''
      const localSha = refs.get('main') || ''
      const originDiffers = !!originSha && originSha !== upstreamSha
      const localDiffers = !!localSha && localSha !== upstreamSha
      if (!originDiffers && !localDiffers) return null
      return {
        upstream_sha: upstreamSha,
        upstream_short: upstreamSha.slice(0, 7),
        origin_sha: originSha,
        origin_short: originSha.slice(0, 7),
        local_sha: localSha,
        local_short: localSha.slice(0, 7),
        remote_changed: false,
        origin_differs: originDiffers,
        local_differs: localDiffers,
      }
    }, [topo])
    const upstreamHint = upstreamUpdate || localMainDifference
    useEffect(() => {
      upstreamNotified.current = ''
      setUpstreamUpdate(null)
      if (!githubStatus?.connected || !forkReady) return
      return watchUpstreamMain(request, path, {
        isCurrent: () => true,
        onStatus(result) {
          const refs = lastTopology.current?.refs
          const tracking = refs?.find(ref => ref.group === 'remote'
            && ref.name === 'upstream/main')
          if (refs && (tracking?.sha || '') !== result.upstream_sha) {
            setRefresh(value => value + 1)
          }
          setUpstreamUpdate(result.updated ? result : null)
          const signature = result.updated
            ? [result.sha, result.origin_differs, result.local_differs].join(':') : ''
          if (signature && upstreamNotified.current !== signature) {
            setNotice(`upstream/main 提示：${upstreamUpdateSummary(result)}。`
              + '点击顶部提示可前往 Fork 同步。')
          }
          upstreamNotified.current = signature
        },
        onFetch(result) {
          setUpstreamUpdate(result)
          setNotice(`检测到 ${result.remote}/main 已更新，正在自动 Fetch 远端跟踪引用…`)
        },
        onFetched(result) {
          setUpstreamUpdate(null)
          setNotice(`已自动 Fetch ${result.remote}：${result.remote}/main 远端跟踪引用已刷新。`)
          setRefresh(value => value + 1)
        },
        onFetchError(result, problem) {
          setNotice(`检测到 ${result.remote}/main 已更新，但自动 Fetch 失败：`
            + `${problemText(problem)}。将按轮询间隔重试。`)
        },
      })
    }, [path, githubStatus?.connected, forkReady])
    const prNeedsUpstream = !!githubStatus && !githubStatus.repository_error && !forkReady
      && githubStatus.upstream_required === true
    const integrationItems = useMemo(() => [
      {value: '', label: '自动选择集成分支'},
      ...(topo?.refs || []).filter(item => item.group === 'branch' || item.group === 'remote')
        .map(item => ({value: item.name,
          label: `${item.group === 'remote' ? '远端' : '本地'} · ${item.name}`})),
    ], [topo])
    const repoName = topo?.name || (path || '').split(/[\\/]/).filter(Boolean).pop() || 'Git 树'
    const actions = actionsRef.current || {}
    const triggerRefresh = () => {
      if (refreshing) return
      setRefreshing(true)
      setRefresh(value => value + 1)
    }
    const menuItem = (label, action, props = {}) => h('button', {
      type: 'button', role: 'menuitem', className: 'gt-menu-item', ...props,
      onClick: () => { setMoreOpen(false); action?.() },
    }, label)
    return h('section', {className: 'git-view'},
      h('header', {className: 'git-view-head'},
        h('div', {className: 'git-view-head-top'},
          h('div', {className: 'git-repo-line'},
            h('h1', {className: 'git-repo-title', title: path || ''}, repoName),
            topo && h('span', {className: 'git-integration'},
              h(Choice, {items: integrationItems, value: integration,
                onValueChange: chooseIntegration, 'aria-label': '集成分支'})),
            head && h('span', {className: 'git-head'},
              head.detached ? `detached · ${head.short}` : head.branch || '空仓库'),
            topo?.upstream && h('span', {className: 'git-upstream'},
              `上游 ${topo.upstream} · ↑${topo.ahead} ↓${topo.behind}`),
            upstreamHint && h('button', {type: 'button', className: 'git-upstream-update',
              title: `${upstreamUpdate?.remote_changed ? `远端 ${upstreamUpdate.short} · ` : ''}`
                + `本地跟踪 ${upstreamHint.upstream_short || '未获取'} · origin/main `
                + `${upstreamHint.origin_short || '未获取'} · 本地 main `
                + `${upstreamHint.local_short || '未获取'}，点击前往 Fork 同步`,
              onClick: () => openGitHub('fork', {branch: 'main'})},
            'upstream/main 提示 · ', h('span', null,
              upstreamUpdateSummary(upstreamHint))),
            topo && h('span', {className: 'git-dirty' + (topo.dirty ? ' on' : '')},
              topo.dirty ? `${topo.dirty} 改动` : '干净'),
            topo?.worktrees?.length > 0 && h('span', {className: 'git-upstream git-worktree-count'},
              `${topo.worktrees.length} 工作树`)),
          h(SegmentedControl, {className: 'git-view-switch', items: [
            {value: 'topology', label: '开发拓扑'},
            {value: 'history', label: '提交历史'},
          ], value: mode, onValueChange: value => {
            actionsRef.current?.closeView?.()
            setMode(value)
          }})),
        h('div', {className: 'git-view-tools'},
          btn('刷新', triggerRefresh, {
            size: 'sm', className: 'git-secondary-btn',
            loading: refreshing, disabled: refreshing,
            title: '刷新 Git 信息',
          }),
          btn('Fetch', () => actionsRef.current?.openFetch?.(), {
            size: 'sm', className: 'git-secondary-btn',
          }),
          btn('同步分支', () => actionsRef.current?.openSync?.(), {
            size: 'sm', className: 'git-secondary-btn',
            title: '本地分支与远程分支自动同步，分叉时停止',
          }),
          actions.forkReady && btn('Fork 同步', () => actionsRef.current?.openForkSync?.(), {
            size: 'sm', className: 'git-secondary-btn',
            title: '将上游仓库同步到个人 Fork（upstream → origin），仅快进，不强推',
          }),
          actions.forkReady && btn(actions.mainSyncBusy ? '同步 main 中…' : '一键同步 main',
            () => actionsRef.current?.openMainSync?.(), {
              size: 'sm', className: 'git-secondary-btn',
              disabled: !!actions.mainSyncBusy,
              title: '将 upstream/main 快进同步到 origin/main 与本地 main，不强推、不 reset',
            }),
          btn('工作树', () => actionsRef.current?.openWorktrees?.(), {
            size: 'sm', className: 'git-secondary-btn',
          }),
          btn('提交', () => actionsRef.current?.openCommit?.(), {
            variant: 'filled', size: 'sm', className: 'git-primary-btn',
          }),
          btn('Push', () => actionsRef.current?.openPush?.(), {
            size: 'sm', className: 'git-secondary-btn',
            title: '推送当前分支到远端',
          }),
          btn(prNeedsUpstream ? '配置原始仓库'
            : githubStatus?.connected && githubStatus.repository && openGithubPullCount
              ? `PR · ${openGithubPullCount}` : 'PR',
          () => openGitHub('list'),
          {size: 'sm',
            className: 'gt-pr-trigger git-secondary-btn'
              + (githubStatus?.connected && githubStatus.repository ? ' on' : '')
              + (prNeedsUpstream ? ' setup' : ''),
            title: prNeedsUpstream
              ? '尚未配置原始 GitHub 仓库（upstream），点击查看配置方法'
              : githubStatus?.connected && githubStatus.repository
                ? '查看 Pull Requests 或创建新的 PR'
                : '配置 GitHub 并管理 Pull Request'}),
          btn(actions.conflictLabel || '冲突处理',
            () => actionsRef.current?.openConflicts?.(), {
              size: 'sm',
              className: 'git-secondary-btn' + (actions.conflictActive ? ' gt-alert' : ''),
            }),
          btn('批量操作', () => actionsRef.current?.openBatch?.(), {
            size: 'sm', className: 'git-secondary-btn',
          }),
          btn('操作记录', () => actionsRef.current?.openLogs?.(), {
            size: 'sm', className: 'git-secondary-btn',
          }),
          btn('交接信息', () => actionsRef.current?.copyHandoff?.(), {
            size: 'sm', className: 'git-secondary-btn',
          }),
          btn(actions.viewAdjusted ? (actions.viewLabel || '视图设置') : '视图设置',
            event => actionsRef.current?.openView?.(event?.currentTarget), {
              size: 'sm',
              className: 'git-secondary-btn gt-view-trigger' + (actions.viewAdjusted ? ' gt-filter-on' : ''),
              title: '统一设置关注分支、提交范围和拓扑精简',
            }))),
      error && h('p', {className: 'git-error', role: 'alert'}, error),
      notice && h('p', {className: 'git-notice', role: 'status'}, notice),
      busy && !topo && h('p', {className: 'git-empty'}, '正在读取仓库拓扑…'),
      topo && h(Topology, {key: `topo:${path}:${integration}`,
        repo: path, data: topo, active: mode === 'topology', actionsRef,
        focus: focusState?.branches || [], focusMode: focusState?.mode || 'solo', scope,
        onFocus: chooseFocus, onScope: setScope,
        onChanged: () => setRefresh(value => value + 1), onNotify: setNotice, onOpenPath,
        selectedCommit, onSelectCommit: setSelectedCommit, models,
        githubPulls, onOpenGitHub: openGitHub,
        originRepoName: githubStatus?.origin_repository?.full_name || '',
        forkReady, prNeedsUpstream,
        onOpenForkSync: branch => openGitHub('fork', {branch: branch || ''})}),
      mode === 'history' && topo && h(History, {key: `history:${path}:${integration}`, repo: path, topo}),
      h(GitHubPR, {
        repo: path, data: topo, status: githubStatus, open: githubOpen,
        initialView: githubInitialView, initialBranch: githubInitialBranch,
        initialNumber: githubInitialNumber, ignoreUpstream: githubIgnoreUpstream,
        onOpenChange: setGithubOpen,
        onStatusRefresh: loadGitHubStatus,
        onChanged: () => {
          setRefresh(value => value + 1)
          setGithubRevision(value => value + 1)
        },
        onNotify: setNotice,
      }))
  }
}
