import {request as agentRequest} from './main-agents.js'
import {createConfirmDialog, createConfirmController} from './confirm-dialog.js'
import {useAnimatedPresence} from './sheet-motion.js'
import {
  COLUMNS, PRIORITIES, PRIORITY_LABELS, STATUS_LABELS,
  agentConnection, boardCards, claimBranchName, decompositionAgentOptions, decompositionPayload,
  moveCard, githubAutoSyncWarning, kanbanCacheKey, kanbanPrDetails, parseTags, pendingReviewCards,
  sortCards, visibleCards,
} from './kanban-model.js'

const STATUS_ITEMS = COLUMNS.map(item => ({value: item.id, label: item.label}))
const PRIORITY_FILTER_ITEMS = [
  {value: '', label: '全部优先级'},
  {value: 'high', label: '高优先级'},
  {value: 'medium', label: '中优先级'},
  {value: 'low', label: '低优先级'},
]
const KANBAN_HELP_SECTIONS = [
  {
    title: '1. 新建需求',
    items: [
      '本机需求池：点击“新建需求”后直接进入待办。',
      'GitHub 需求池：仓库 owner 或具备 write、maintain、admin 权限的账号会自动批准，并直接加入待办。',
      '其他用户提交的 GitHub 需求进入“待审核”，通过评审后才能加入待办。',
      'Agent 拆解遵循相同规则：有权限时逐条批准入待办，否则逐条进入待审核。',
    ],
  },
  {
    title: '2. 批准的判断',
    items: [
      '除 fp:approved 标签外，系统还会核验批准人权限，以及批准时的标题和说明。',
      '单独手工添加标签，或批准后修改标题、说明，都不会视为有效批准。',
      '历史已完成的 Issue 和已经分配负责人并处于开发中的 Issue 保持原状态，无需补批准；重新打开并清空负责人后才按新规则评审。',
    ],
  },
  {
    title: '3. 开发与完成',
    items: [
      '待办：通过评审，可以领取并创建独立分支和 worktree。',
      '开发中：已经领取并分配负责人；提交 PR 后进入待合并。',
      '待合并：等待 PR 验证、合并或人工验收。',
      '已完成：需求已经关闭或交付完成。',
    ],
  },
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

function comparePlanKeys(left, right) {
  const leftMatch = /^(\d+)([A-Z]+)$/.exec(String(left || ''))
  const rightMatch = /^(\d+)([A-Z]+)$/.exec(String(right || ''))
  if (leftMatch && rightMatch) {
    const numberDiff = Number(leftMatch[1]) - Number(rightMatch[1])
    return numberDiff || leftMatch[2].localeCompare(rightMatch[2])
  }
  return String(left || '').localeCompare(String(right || ''), 'en', {numeric: true})
}
const CLAIM_WORKTREE_KEY = 'flowpilot.kanban.claimWorktree'
const KANBAN_CACHE_LIMIT = 16
const KANBAN_CACHE_FRESH_MS = 5000
const AUTO_SYNC_STATUS_REFRESH_MS = 5000
const CLAIM_PROGRESS_POLL_MS = 650
const CLAIM_DEFAULT_PROGRESS = '正在加载，请稍候…'
const KANBAN_CARDS_CACHE = new Map()


function readKanbanCache(repo) {
  if (!repo) return null
  return KANBAN_CARDS_CACHE.get(repo) || null
}

function rememberKanbanCards(repo, cards) {
  if (KANBAN_CARDS_CACHE.get(repo)?.cards === cards) return
  if (!repo || !Array.isArray(cards)) return
  KANBAN_CARDS_CACHE.set(repo, {cards, at: Date.now()})
  while (KANBAN_CARDS_CACHE.size > KANBAN_CACHE_LIMIT) {
    KANBAN_CARDS_CACHE.delete(KANBAN_CARDS_CACHE.keys().next().value)
  }
}

function readClaimMemory(repo) {
  if (!repo) return ''
  try {
    const saved = JSON.parse(localStorage.getItem(CLAIM_WORKTREE_KEY) || '{}')
    return saved?.repo === repo && typeof saved.path === 'string' ? saved.path : ''
  } catch { /* Local storage is optional. */ }
  return ''
}

function rememberClaimMemory(repo, path) {
  try {
    localStorage.setItem(CLAIM_WORKTREE_KEY, JSON.stringify({repo, path}))
  } catch { /* The claim itself does not depend on local storage. */ }
}

function defaultWorktreeRoot(repo) {
  const clean = String(repo || '').trim().replace(/[\\/]+$/, '')
  const slash = Math.max(clean.lastIndexOf('\\'), clean.lastIndexOf('/'))
  if (!clean || slash < 0) return ''
  const separator = clean[slash] === '\\' ? '\\' : '/'
  const name = clean.slice(slash + 1).toLowerCase()
  return `${clean.slice(0, slash)}${separator}worktrees${separator}${name}`
}

function pathName(value) {
  return String(value || '').split(/[\\/]/).filter(Boolean).at(-1) || ''
}

export function startClaimProgressPolling(itemId, request, onProgress, options = {}) {
  const pollMs = Math.max(1, Number(options.pollMs) || CLAIM_PROGRESS_POLL_MS)
  const elapsedMs = Math.max(1, Number(options.elapsedMs) || 1000)
  const now = typeof options.now === 'function' ? options.now : () => Date.now()
  const startedAt = now()
  let stopped = false
  let inFlight = false
  let lastElapsed = 0
  const reportElapsed = () => {
    if (stopped) return
    const seconds = Math.max(0, Math.floor((now() - startedAt) / 1000))
    if (seconds === lastElapsed) return
    lastElapsed = seconds
    if (typeof options.onElapsed === 'function') options.onElapsed(seconds)
  }
  const poll = async () => {
    if (stopped || inFlight) return
    inFlight = true
    try {
      const progress = await request('/kanban/' + encodeURIComponent(itemId) + '/claim-progress')
      if (stopped) return
      const message = typeof progress?.message === 'string' ? progress.message.trim() : ''
      if (progress?.active !== false && message && typeof onProgress === 'function') {
        onProgress(message)
      }
    } catch {
      /* Progress polling is best-effort and must never interrupt claiming. */
    } finally {
      inFlight = false
    }
  }
  poll()
  const pollTimer = setInterval(poll, pollMs)
  const elapsedTimer = setInterval(reportElapsed, elapsedMs)
  return () => {
    stopped = true
    clearInterval(pollTimer)
    clearInterval(elapsedTimer)
  }
}

const MAX_REQUIREMENT_ATTACHMENTS = 20
const MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
const MAX_ATTACHMENT_BATCH_BYTES = 80 * 1024 * 1024
const MAX_FILES_PER_UPLOAD = 10
const LEGACY_OFFICE_EXTENSIONS = new Set(['.doc', '.ppt', '.xls'])
const ATTACHMENT_ACCEPT = [
  '.png', '.jpg', '.jpeg', '.webp', '.gif', '.pdf', '.docx', '.pptx', '.xlsx',
  '.csv', '.tsv', '.txt', '.md', '.markdown', '.json', '.yaml', '.yml', '.xml',
  '.log', '.py', '.js', '.jsx', '.ts', '.tsx', '.mjs', '.css', '.html', '.sql',
  '.sh', '.bat', '.ps1', '.toml', '.ini', '.cfg', '.rst',
].join(',')
const ATTACHMENT_EXTENSIONS = new Set(ATTACHMENT_ACCEPT.split(','))
const IMAGE_ATTACHMENT_EXTENSIONS = new Set(['.png', '.jpg', '.jpeg', '.webp', '.gif'])
const PASTE_EXTENSIONS = {
  'image/png': '.png',
  'image/jpeg': '.jpg',
  'image/webp': '.webp',
  'image/gif': '.gif',
  'application/pdf': '.pdf',
  'text/plain': '.txt',
  'text/markdown': '.md',
}

function formatFileSize(bytes) {
  const value = Number(bytes || 0)
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(value < 10 * 1024 ? 1 : 0)} KB`
  return `${(value / 1024 / 1024).toFixed(value < 10 * 1024 * 1024 ? 1 : 0)} MB`
}

function attachmentExtension(filename) {
  const match = /\.([^./\\\s]+)$/.exec(String(filename || '').trim())
  return match ? `.${match[1].toLowerCase()}` : ''
}

export function withAttachmentName(file) {
  if (!file) return file
  const name = String(file.name || '').trim()
  if (name && attachmentExtension(name)) return file
  const extension = PASTE_EXTENSIONS[file.type] || ''
  return new File(
    [file],
    (name || '粘贴的附件') + extension,
    {type: file.type || 'application/octet-stream'},
  )
}

export function validateAttachmentSelection(files, existingCount, existingBytes = 0) {
  if (files.length > MAX_FILES_PER_UPLOAD) {
    return `单次最多上传 ${MAX_FILES_PER_UPLOAD} 个附件。`
  }
  if (existingCount + files.length > MAX_REQUIREMENT_ATTACHMENTS) {
    return `每条需求最多保留 ${MAX_REQUIREMENT_ATTACHMENTS} 个附件，`
      + `当前还可上传 ${Math.max(0, MAX_REQUIREMENT_ATTACHMENTS - existingCount)} 个。`
  }
  const oversized = files.find(file => file.size > MAX_ATTACHMENT_BYTES)
  if (oversized) return `附件「${oversized.name}」超过单文件大小上限（20 MB）。`
  const empty = files.find(file => file.size === 0)
  if (empty) return `附件「${empty.name}」内容为空。`
  for (const file of files) {
    const extension = attachmentExtension(file.name)
    if (LEGACY_OFFICE_EXTENSIONS.has(extension)) {
      return '暂不支持旧版 Office 格式（.doc/.ppt/.xls），请另存为新版格式后上传。'
    }
    if (!ATTACHMENT_EXTENSIONS.has(extension)) {
      return `不支持的文件类型：${extension || '无扩展名'}。`
    }
  }
  const totalBytes = existingBytes + files.reduce((sum, file) => sum + file.size, 0)
  if (totalBytes > MAX_ATTACHMENT_BATCH_BYTES) {
    return '单次上传总量不能超过 80 MB。'
  }
  return ''
}

function buildPendingAttachment(file, sequence) {
  const filename = String(file.name || '').trim() || '未命名附件'
  const kind = IMAGE_ATTACHMENT_EXTENSIONS.has(attachmentExtension(filename)) ? 'image' : 'file'
  return {
    id: `pending-${sequence}`,
    pending: true,
    file,
    filename,
    size_bytes: file.size,
    kind,
    previewUrl: kind === 'image' ? URL.createObjectURL(file) : '',
  }
}

function emptyForm(status = 'backlog') {
  return {title: '', detail: '', status, priority: 'medium', assignee: '', tags: '', attachments: []}
}

function fromCard(card) {
  return {
    id: card.id,
    source: card.source || 'local',
    github_url: card.github_url || '',
    github_number: card.github_number || 0,
    github_repo: card.github_repo || '',
    title: card.title,
    detail: card.detail || '',
    status: card.status,
    priority: card.priority,
    assignee: card.assignee || '',
    tags: (card.tags || []).join('，'),
    attachments: Array.isArray(card.attachments) ? card.attachments : [],
  }
}

export function createKanban(React, glass, request, Choice) {
  const {createElement: h, useEffect, useMemo, useRef, useState} = React
  const {Button, Input, Modal, SearchField} = glass
  const ConfirmDialog = createConfirmDialog(React, glass)
  const useConfirmDialog = createConfirmController(React, ConfirmDialog)
  const glyph = path => h('svg', {viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor',
    strokeWidth: 1.7, strokeLinecap: 'round', strokeLinejoin: 'round', 'aria-hidden': true},
  h('path', {d: path}))
  const icons = {
    plus: glyph('M12 4v16M4 12h16'),
    arrowLeft: glyph('M15 5l-7 7 7 7'),
    arrowRight: glyph('M9 5l7 7-7 7'),
    edit: glyph('M4 20h4L19 9l-4-4L4 16ZM14 6l4 4'),
    folder: glyph('M3 6Q3 4 5 4H9L12 7H19Q21 7 21 9V18Q21 20 19 20H5Q3 20 3 18Z'),
    refresh: glyph('M20 11a8 8 0 1 0-2.3 6M20 4v7h-7'),
    more: h('svg', {viewBox: '0 0 24 24', fill: 'currentColor', 'aria-hidden': true},
      h('circle', {cx: 5, cy: 12, r: 1.65}), h('circle', {cx: 12, cy: 12, r: 1.65}), h('circle', {cx: 19, cy: 12, r: 1.65})),
    paperclip: glyph('M20 11 11 20A6 6 0 0 1 3 12L13 2A4 4 0 0 1 19 8L9 18A2 2 0 0 1 6 15L15 6'),
    upload: glyph('M12 16V4M7 9l5-5 5 5M4 20h16'),
    download: glyph('M12 4v12M7 11l5 5 5-5M4 20h16'),
    file: glyph('M6 3h8l4 4v14H6ZM14 3v5h5'),
    trash: glyph('M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v6M14 11v6'),
  }
  const btn = (label, onClick, props = {}) => h(Button, {type: 'button', onClick, ...props}, label)

  function canShowMainAgent(card, currentUser) {
    if (!card || card.status !== 'doing') return false
    const assignee = String(card.assignee || '').trim().toLowerCase()
    const me = String(currentUser || '').trim().toLowerCase()
    if (assignee) return Boolean(me) && assignee === me
    return Boolean(card.worktree)
  }

  function Card({card, currentUser = '', onEdit, onMove, onClaim, onOpenPr, onSession, onViewAttachment, onDragStart, onDragOver, onDrop, dragging, dropBefore, blockedBy = []}) {
    const repoName = pathName(card.repo)
    const attachments = Array.isArray(card.attachments) ? card.attachments : []
    const images = attachments.filter(item => item.kind === 'image')
    const files = attachments.filter(item => item.kind !== 'image')
    return h('article', {
      className: 'kanban-card' + (dragging ? ' dragging' : '') + (dropBefore ? ' drop-before' : ''),
      draggable: true,
      onClick: event => {
        if (event.defaultPrevented) return
        if (typeof window !== 'undefined' && window.getSelection?.()?.toString()) return
        if (event.target?.closest?.('button, a, input, textarea, select, [role="button"], .kanban-card-actions, .kanban-attachment-thumb')) return
        onEdit(card)
      },
      onDragStart: event => onDragStart(event, card),
      onDragOver: event => onDragOver(event, card),
      onDrop: event => onDrop(event, card.status, card.id),
    },
    h('div', {className: 'kanban-card-top'},
      h('span', {className: 'kanban-card-meta'},
        h('span', {className: `kanban-priority ${card.priority}`}, PRIORITY_LABELS[card.priority] || '中'),
        (card.pr_number || card.pr_title || card.pr_url) && h('a', {className:'kanban-pr-badge', href:card.pr_url||undefined, target:card.pr_url?'_blank':undefined, rel:'noopener noreferrer', onClick:event=>event.stopPropagation()}, card.pr_number ? `PR #${card.pr_number}` : 'PR'),
        card.github_url && h('a', {
          className: 'kanban-github-link',
          href: card.github_url, target: '_blank', rel: 'noopener noreferrer',
          title: `在 GitHub 打开 Issue #${card.github_number}`,
          onClick: event => event.stopPropagation(),
        }, `#${card.github_number}`)),
      h('span', {className: 'kanban-card-side'},
        attachments.length > 0 && h('span', {
          className: 'kanban-attachment-count',
          title: `${attachments.length} 个附件`,
          'aria-label': `${attachments.length} 个附件`,
        }, icons.paperclip, attachments.length),
        h('span', {className: 'kanban-updated'}, new Date(card.updated).toLocaleDateString('zh-CN',
          {month: '2-digit', day: '2-digit'})))),
    h('button', {
      type: 'button',
      className: 'kanban-card-title-btn',
      title: card.title,
      'aria-label': `编辑需求 ${card.title}`,
      onClick: () => onEdit(card),
    }, h('span', {className: 'kanban-card-title'}, card.title)),
    (card.plan_key || card.stage > 1 || card.depends_on?.length > 0) && h('div', {className: 'kanban-plan-meta'},
      card.plan_key && h('span', {className: 'kanban-plan-key'}, card.plan_key),
      !card.depends_on?.length && h('span', {className: 'kanban-plan-parallel'}, '可并行'),
      card.depends_on?.length > 0 && h('span', {className: 'kanban-plan-deps'},
        `需先完成 ${card.depends_on.join('、')}`)),
    card.detail && h('p', {className: 'kanban-card-detail'}, card.detail),
    attachments.length > 0 && h('div', {className: 'kanban-card-attachments'},
      images.length > 0 && h('div', {className: 'kanban-card-image-grid'},
        ...images.slice(0, 4).map((attachment, index) => h('button', {
          key: attachment.id,
          type: 'button',
          className: 'kanban-card-image',
          title: `查看图片：${attachment.filename}`,
          'aria-label': `查看图片：${attachment.filename}`,
          draggable: false,
          onClick: event => {
            event.stopPropagation()
            onViewAttachment(card, attachment)
          },
        },
        h('img', {src: attachment.url, alt: attachment.filename, loading: 'lazy', draggable: false}),
        index === 3 && images.length > 4 && h('span', {className: 'kanban-card-image-more'},
          `+${images.length - 4}`)))),
      files.length > 0 && h('div', {className: 'kanban-card-files'},
        ...files.slice(0, 3).map(attachment => h('a', {
          key: attachment.id,
          className: 'kanban-card-file',
          href: attachment.url + '?download=1',
          download: attachment.filename,
          title: `下载附件：${attachment.filename}`,
          onClick: event => {
            event.preventDefault()
            event.stopPropagation()
            downloadAttachment(card.id, attachment)
          },
        }, icons.file, h('span', null, attachment.filename))),
        files.length > 3 && h('span', {className: 'kanban-card-file-more'}, `+${files.length - 3}`))),
    card.worktree && h('div', {className: 'kanban-worktree', title: card.worktree},
      h('span', null, [repoName, card.branch || '已领取'].filter(Boolean).join(' · ')),
      h('code', null, pathName(card.worktree))),
    card.tags?.length > 0 && h('div', {className: 'kanban-tags'},
      ...card.tags.map(tag => h('span', {key: tag}, tag))),
    h('div', {className: 'kanban-card-foot'},
      h('span', {className: 'kanban-assignee', title: card.assignee || '未指派'},
        card.assignee ? card.assignee.slice(0, 1).toLocaleUpperCase() : '·',
        h('small', null, card.assignee || '未指派')),
      h('div', {className: 'kanban-card-actions'},
        card.status === 'ready' && h('button', {
          type: 'button', className: 'kanban-claim-btn', title: '查看 PR 详情', 'aria-haspopup': 'dialog',
          onClick: event => { event.stopPropagation(); onOpenPr(card) },
        }, 'PR'),
        card.status === 'backlog' && h('button', {type: 'button', className: 'kanban-claim-btn is-primary',
          disabled: blockedBy.length > 0,
          title: blockedBy.length
            ? `需先完成 ${blockedBy.join('、')} 才能领取`
            : '先检查 main，再创建分支和 worktree',
          onClick: event => { event.stopPropagation(); onClaim(card)}}, '领取'),
        canShowMainAgent(card, currentUser) && onSession && h('button', {
          type: 'button', className: 'kanban-claim-btn is-agent',
          title: card.worktree ? '打开对应需求的主 Agent' : '补建工作树并拉起主 Agent',
          onClick: event => { event.stopPropagation(); onSession(card) }
        }, '主 Agent'),
        h('span', {className: 'kanban-move'},
          h('button', {type: 'button', title: '移到上一列', 'aria-label': '移到上一列',
            onClick: event => { event.stopPropagation(); onMove(card, -1) }}, icons.arrowLeft),
          h('button', {type: 'button', title: '移到下一列', 'aria-label': '移到下一列',
            onClick: event => { event.stopPropagation(); onMove(card, 1) }}, icons.arrowRight)))))
  }

  function buildPlanTracks(tasks) {
    const byNumber = new Map()
    for (const task of tasks) {
      const match = /^(\d+)([A-Z]+)$/.exec(String(task.plan_key || ''))
      const number = match ? match[1] : '其他'
      if (!byNumber.has(number)) byNumber.set(number, [])
      byNumber.get(number).push(task)
    }
    return [...byNumber.entries()].sort((left, right) => {
      const numeric = Number(left[0]) - Number(right[0])
      return Number.isNaN(numeric) || numeric === 0
        ? String(left[0]).localeCompare(String(right[0]))
        : numeric
    }).map(([number, items]) => {
      const ordered = [...items].sort((left, right) => comparePlanKeys(left.plan_key, right.plan_key))
      const current = ordered.find(task => task.status !== 'done')
      return {
        number,
        tasks: ordered,
        summary: current
          ? `进行到 ${current.plan_key || current.title} · ${STATUS_LABELS[current.status] || current.status}`
          : '全部完成',
      }
    })
  }

  function FlowBoard({tracks, activeId = '', onSelect}) {
    return h('div', {className: 'kanban-plan-tracks'},
      ...tracks.map(track => h('div', {key: track.number, className: 'kanban-plan-track'},
        ...track.tasks.map(task => h('button', {
              key: task.id,
              type: 'button',
              className: 'kanban-flow-light status-' + task.status
                + (task.id === activeId ? ' active' : ''),
              title: `${task.plan_key || ''} ${task.title} · ${STATUS_LABELS[task.status] || task.status}`,
              'aria-label': `${task.plan_key || task.id}，${STATUS_LABELS[task.status] || task.status}`,
              onClick: () => onSelect?.(task),
            },
              h('span', null, task.plan_key || task.id),
              h('i', {'aria-hidden': true}))))))
  }

  // The standalone workbench also embeds this view without the desktop shell.
  return function Kanban(props) {
    const [fallback, setFallback] = useState(null)
    useEffect(() => {
      if (props.project) return
      let live = true
      request('/kanban/settings').then(value => {
        if (live) setFallback(value)
      }).catch(error => {
        if (live) setFallback({error: String(error)})
      })
      return () => { live = false }
    }, [props.project])
    const project = props.project || fallback
    if (!project) return null
    if (project.error) return h('p', {role: 'alert'}, project.error)
    return h(Board, {...props, project, key: kanbanCacheKey(project.repo, project.source, project.github_remote)})
  }

  function Board({models, githubLogin = '', onOpenMainAgent, onGuide, onGit, onOpenConflict, project}) {
    const {repo: boardRepo = '', source: boardSource = 'local', github_remote: githubRemote = 'upstream'} = project
    const boardCacheKey = kanbanCacheKey(boardRepo, boardSource, githubRemote)
    const [confirm, confirmDialog] = useConfirmDialog()
    const [confirming, setConfirming] = useState(false)
    const [cards, setCards] = useState(() => readKanbanCache(boardCacheKey)?.cards || null)
    const [query, setQuery] = useState('')
    const [priorityFilter, setPriorityFilter] = useState('')
    const [editing, setEditing] = useState(null)
    const [prDetails, setPrDetails] = useState(null)
    const [busy, setBusy] = useState(false)
    const [action, setAction] = useState('')
    const [error, setError] = useState('')
    const [notice, setNotice] = useState('')
    const [agentId, setAgentId] = useState('')
    const [githubTarget, setGithubTarget] = useState(project.github_target || null)
    const [progressOpen, setProgressOpen] = useState(false)
    const [helpOpen, setHelpOpen] = useState(false)
    const [syncBusy, setSyncBusy] = useState(false)
    const [autoSync, setAutoSync] = useState(null)
    const [trashOpen, setTrashOpen] = useState(false)
    const [trash, setTrash] = useState([])
    const [trashBusy, setTrashBusy] = useState(false)
    const [restoreBusy, setRestoreBusy] = useState('')
    const [trashError, setTrashError] = useState('')
    const [trashClearBusy, setTrashClearBusy] = useState(false)
    const [reviewOpen, setReviewOpen] = useState(false)
    const [reviewPermission, setReviewPermission] = useState(null)
    const [reviewBusy, setReviewBusy] = useState('')
    const [reviewError, setReviewError] = useState('')
    const [reviewQuery, setReviewQuery] = useState('')
    const [claiming, setClaiming] = useState(null)
    const [claimForm, setClaimForm] = useState({path: '', branch: ''})
    const [claimBusy, setClaimBusy] = useState(false)
    const [claimProgress, setClaimProgress] = useState('')
    const [claimElapsed, setClaimElapsed] = useState(0)
    const [nameBusy, setNameBusy] = useState(false)
    const [claimError, setClaimError] = useState('')
    const [dragging, setDragging] = useState('')
    const [drop, setDrop] = useState(null)
    const [moreOpen, setMoreOpen] = useState(false)
    const moreMenuMotion = useAnimatedPresence(React, moreOpen, {mode: 'popover'})
    const [morePos, setMorePos] = useState({left: 0, top: 0, maxHeight: 360})
    const [attachmentBusy, setAttachmentBusy] = useState(false)
    const [attachmentError, setAttachmentError] = useState('')
    const [attachmentStale, setAttachmentStale] = useState(false)
    const [attachmentDrop, setAttachmentDrop] = useState(false)
    const [pendingAttachments, setPendingAttachments] = useState([])
    const [viewer, setViewer] = useState(null)
    const drag = useRef(null)
    const ignoreClick = useRef(false)
    const mutating = useRef(false)
    const pollingPaused = useRef(false)
    const moreTrigger = useRef(null)
    const moreMenu = useRef(null)
    const uploadInput = useRef(null)
    const pendingAttachmentsRef = useRef([])
    const pendingSequence = useRef(0)
    const claimProgressStop = useRef(null)
    const profiles = models?.profiles
    const agentOptions = useMemo(() => decompositionAgentOptions(profiles), [profiles])
    const preferredAgent = agentOptions.find(item => item.value === models?.active?.id)?.value
      || agentOptions[0]?.value || ''
    const selectedAgent = (profiles || []).find(profile =>
      profile.id === agentId && profile.key && String(profile.model || '').trim())
    pollingPaused.current = busy || attachmentBusy || claimBusy || nameBusy || syncBusy || trashBusy
      || !!restoreBusy || trashClearBusy || !!editing || !!prDetails || !!claiming || confirming
      || !!viewer || trashOpen || reviewOpen || helpOpen

    useEffect(() => {
      if (!viewer) return undefined
      function onKeyDown(event) {
        if (event.key === 'ArrowLeft' && viewer.images.length > 1) {
          event.preventDefault()
          stepViewer(-1)
        } else if (event.key === 'ArrowRight' && viewer.images.length > 1) {
          event.preventDefault()
          stepViewer(1)
        }
      }
      window.addEventListener('keydown', onKeyDown)
      return () => window.removeEventListener('keydown', onKeyDown)
    }, [viewer])

    useEffect(() => () => {
      claimProgressStop.current?.()
      claimProgressStop.current = null
      for (const item of pendingAttachmentsRef.current) {
        if (item.previewUrl) URL.revokeObjectURL(item.previewUrl)
      }
      pendingAttachmentsRef.current = []
    }, [])

    function replacePendingAttachments(next) {
      pendingAttachmentsRef.current = next
      setPendingAttachments(next)
    }

    function clearPendingAttachments() {
      for (const item of pendingAttachmentsRef.current) {
        if (item.previewUrl) URL.revokeObjectURL(item.previewUrl)
      }
      replacePendingAttachments([])
    }

    function addPendingAttachments(files) {
      const created = files.map(file => {
        pendingSequence.current += 1
        return buildPendingAttachment(file, pendingSequence.current)
      })
      replacePendingAttachments([...pendingAttachmentsRef.current, ...created])
    }

    function removePendingAttachment(attachmentId) {
      const target = pendingAttachmentsRef.current.find(item => item.id === attachmentId)
      if (target?.previewUrl) URL.revokeObjectURL(target.previewUrl)
      replacePendingAttachments(
        pendingAttachmentsRef.current.filter(item => item.id !== attachmentId),
      )
      setAttachmentError('')
    }

    async function openSession(card) {
      try {
        const {items} = await agentRequest('/main-agents')
        const session = items.find(item => item.requirement_id === card.id)
        if (!session) {
          if (!card.worktree) {
            openClaim(card)
            return
          }
          setError('未找到对应会话，请在主 Agent 页面检查已归档会话。')
          return
        }
        onOpenMainAgent(session.id, Boolean(session.executor_kind))
      } catch (problem) {
        setError(problem.message)
      }
    }


    useEffect(() => {
      if (boardSource !== 'github' || !boardRepo) {
        setAutoSync(null)
        return undefined
      }
      let live = true
      async function loadAutoSync() {
        if (document.hidden) return
        try {
          const status = await request('/kanban/github/auto-sync')
          if (live) setAutoSync(status)
        } catch {
          if (live) setAutoSync(null)
        }
      }
      loadAutoSync()
      const timer = window.setInterval(loadAutoSync, AUTO_SYNC_STATUS_REFRESH_MS)
      const focused = () => loadAutoSync()
      window.addEventListener('focus', focused)
      return () => {
        live = false
        window.clearInterval(timer)
        window.removeEventListener('focus', focused)
      }
    }, [boardSource, boardRepo])

    useEffect(() => {
      if (boardSource !== 'github' || !boardRepo) {
        setReviewPermission(null)
        return undefined
      }
      let live = true
      setReviewPermission({loading: true})
      request('/kanban/review-permission?repo=' + encodeURIComponent(boardRepo))
        .then(permission => { if (live) setReviewPermission({...permission, loading: false}) })
        .catch(problem => {
          if (live) setReviewPermission({
            allowed: false,
            loading: false,
            reason: '无法确认 GitHub 新建权限：' + String(problem),
          })
        })
      return () => { live = false }
    }, [boardSource, boardRepo])

    useEffect(() => {
      let live = true
      if (!boardRepo) {
        setCards([])
        return () => { live = false }
      }
      const cached = readKanbanCache(boardCacheKey)
      setCards(cached?.cards || null)
      const query = encodeURIComponent(boardRepo)
      async function load(background = false) {
        if (background && (pollingPaused.current || mutating.current)) return
        try {
          const items = await request('/kanban?repo=' + query)
          if (!live) return
          setCards(sortCards(items))
          if (!background) setError('')
        } catch (problem) {
          if (live && !background) setError(String(problem))
        }
      }
      if (!cached || Date.now() - cached.at >= KANBAN_CACHE_FRESH_MS) {
        load(!!cached)
      }
      const timer = window.setInterval(() => {
        if (!document.hidden) load(true)
      }, 5000)
      const focused = () => load(true)
      window.addEventListener('focus', focused)
      return () => {
        live = false
        window.clearInterval(timer)
        window.removeEventListener('focus', focused)
      }
    }, [boardRepo, boardCacheKey])

    useEffect(() => {
      if (boardCacheKey && Array.isArray(cards)) rememberKanbanCards(boardCacheKey, cards)
    }, [boardCacheKey, cards])

    useEffect(() => {
      if (!agentId || !agentOptions.some(item => item.value === agentId)) setAgentId(preferredAgent)
    }, [agentId, preferredAgent, agentOptions])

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
      const rect = trigger.getBoundingClientRect()
      const width = Math.min(232, window.innerWidth - 24)
      setMorePos({
        left: Math.max(12, Math.min(rect.right - width, window.innerWidth - width - 12)),
        top: rect.bottom + 8,
        maxHeight: Math.max(180, Math.min(360, window.innerHeight - rect.bottom - 20)),
      })
      setMoreOpen(true)
    }

    const filtered = useMemo(() => visibleCards(cards || [], query)
      .filter(card => !priorityFilter || card.priority === priorityFilter),
    [cards, query, priorityFilter])
    const pendingReview = useMemo(() => pendingReviewCards(cards || []), [cards])
    const visibleReview = useMemo(
      () => visibleCards(pendingReview, reviewQuery),
      [pendingReview, reviewQuery],
    )
    const visibleBoardCount = useMemo(() => boardCards(cards || []).length, [cards])
    const grouped = useMemo(() => Object.fromEntries(COLUMNS.map(column => {
      const entries = filtered.filter(card => card.status === column.id)
      if (column.id !== 'backlog') return [column.id, entries]
      const groupOrder = new Map()
      for (const card of entries) {
        if (card.plan_group && !groupOrder.has(card.plan_group)) {
          groupOrder.set(card.plan_group, groupOrder.size)
        }
      }
      const ordered = [...entries].sort((left, right) => {
        if (!!left.plan_group !== !!right.plan_group) return left.plan_group ? -1 : 1
        if (left.plan_group) {
          if (left.plan_group !== right.plan_group) {
            return (groupOrder.get(left.plan_group) ?? 0) - (groupOrder.get(right.plan_group) ?? 0)
          }
          return comparePlanKeys(left.plan_key, right.plan_key)
        }
        return (left.position ?? 0) - (right.position ?? 0)
      })
      return [column.id, ordered]
    })), [filtered])
    const counts = useMemo(() => Object.fromEntries(
      COLUMNS.map(column => [column.id, (cards || []).filter(card => card.status === column.id).length])
    ), [cards])
    const githubSyncWarning = boardSource === 'github' && autoSync?.enabled
      ? githubAutoSyncWarning(autoSync) : ''

    function pendingDependencies(card) {
      const dependencies = Array.isArray(card?.depends_on) ? card.depends_on : []
      if (!dependencies.length || !card?.plan_group) return []
      return dependencies.filter(key => {
        const dependency = (cards || []).find(item =>
          item.plan_group === card.plan_group && item.plan_key === key)
        return !dependency || dependency.status !== 'done'
      })
    }

    function openNew(status = 'backlog') {
      if (!boardRepo) {
        setNotice('请先在侧栏设置项目，再新建需求。')
        return
      }
      clearPendingAttachments()
      setEditing(emptyForm(status))
      setAgentId(preferredAgent)
      setAttachmentError('')
      setAttachmentStale(false)
      setAttachmentDrop(false)
      setError('')
      setNotice('')
    }

    function openEdit(card) {
      if (ignoreClick.current) return
      clearPendingAttachments()
      setEditing(fromCard(card))
      setAttachmentError('')
      setAttachmentStale(false)
      setAttachmentDrop(false)
      setError('')
      setNotice('')
    }

    function attachmentPreviewUrl(item) {
      if (item?.pending) return item.previewUrl || item.url || ''
      const base = item?.previewUrl || item?.url || ''
      if (!base || item?.revision == null) return base
      return base + (base.includes('?') ? '&' : '?')
        + 'revision=' + encodeURIComponent(String(item.revision))
    }

    function mergeAttachments(existing, incoming) {
      const merged = new Map((existing || []).map(item => [item.id, item]))
      for (const item of incoming || []) {
        if (item?.id) merged.set(item.id, item)
      }
      return [...merged.values()]
    }

    function applyAttachments(targetId, items) {
      setEditing(current => current?.id === targetId
        ? {...current, attachments: items}
        : current)
      setCards(current => Array.isArray(current)
        ? current.map(card => card.id === targetId ? {...card, attachments: items} : card)
        : current)
    }

    async function fetchAttachments(targetId) {
      const response = await fetch(
        '/api/kanban/' + encodeURIComponent(targetId) + '/attachments',
        {credentials: 'same-origin'},
      )
      const data = await readKanbanResponse(response, '读取附件')
      return Array.isArray(data?.attachments) ? data.attachments : []
    }

    function syncViewerAttachments(targetId, items) {
      setViewer(current => {
        if (!current || current.requirementId !== targetId || current.pending) return current
        const currentImage = current.images[current.index]
        const images = items.filter(item => item.kind === 'image')
        const index = images.findIndex(item => item.id === currentImage?.id)
        if (index < 0) return null
        return {...current, images, index}
      })
    }

    async function refreshAttachmentList(targetId = editing?.id) {
      if (!targetId || attachmentBusy) return null
      setAttachmentBusy(true)
      try {
        const items = await fetchAttachments(targetId)
        applyAttachments(targetId, items)
        syncViewerAttachments(targetId, items)
        setAttachmentStale(false)
        setAttachmentError('')
        setNotice('附件列表已刷新。')
        return items
      } catch (problem) {
        setAttachmentError(problem?.message || String(problem))
        return null
      } finally {
        setAttachmentBusy(false)
      }
    }

    async function checkAttachmentCurrent(targetId, attachment) {
      const items = await fetchAttachments(targetId)
      applyAttachments(targetId, items)
      syncViewerAttachments(targetId, items)
      const latest = items.find(item => item.id === attachment.id)
      if (!latest) {
        setAttachmentStale(false)
        setAttachmentError('')
        setNotice(`附件「${attachment.filename}」已在其他位置删除，界面已刷新。`)
        return {status: 'deleted', items}
      }
      const revisionChanged = attachment.revision != null
        && latest.revision != null
        && Number(attachment.revision) !== Number(latest.revision)
      const legacyChanged = attachment.revision == null && (
        latest.remote_url !== attachment.remote_url
        || latest.sha256 !== attachment.sha256
        || latest.filename !== attachment.filename
      )
      if (revisionChanged || legacyChanged) {
        if (editing?.id === targetId) {
          setAttachmentStale(true)
          setAttachmentError('附件已在其他位置更新，请刷新后再操作。')
        } else {
          setError('附件已在其他位置更新，请刷新看板后重试。')
        }
        return {status: 'changed', items, latest}
      }
      setAttachmentStale(false)
      return {status: 'current', items, latest}
    }

    function reportAttachmentProblem(problem) {
      const message = problem?.message || String(problem)
      if (editing?.id) setAttachmentError(message)
      else setError(message)
    }

    function showAttachmentProblem(message, stale = false) {
      if (editing?.id) {
        setAttachmentStale(stale)
        setAttachmentError(message)
      } else {
        setAttachmentStale(false)
        setError(message)
      }
    }

    async function openAttachmentViewer(card, attachment, returnLabel = '返回看板') {
      let currentCard = card
      if (!attachment?.pending && card?.id && attachment?.id) {
        try {
          const checked = await checkAttachmentCurrent(card.id, attachment)
          if (checked.status !== 'current') return
          currentCard = {...card, attachments: checked.items}
        } catch (problem) {
          reportAttachmentProblem(problem)
          return
        }
      }
      const images = (currentCard.attachments || []).filter(item => item.kind === 'image')
      const index = images.findIndex(item => item.id === attachment.id)
      if (index < 0) return
      setViewer({
        requirementId: currentCard.id || '',
        cardTitle: currentCard.title,
        images,
        index,
        returnLabel,
        pending: Boolean(attachment.pending),
      })
    }

    async function handleViewerImageError() {
      const current = viewer
      if (!current || current.pending || !current.requirementId) return
      const image = current.images[current.index]
      try {
        const items = await fetchAttachments(current.requirementId)
        applyAttachments(current.requirementId, items)
        const latest = items.find(item => item.id === image?.id)
        if (!latest) {
          setViewer(null)
          setNotice(`图片「${image?.filename || ''}」已在其他位置删除，界面已刷新。`)
          return
        }
        const sameRevision = (latest.revision == null && image?.revision == null)
          || Number(latest.revision) === Number(image?.revision)
        if (sameRevision) {
          setViewer(null)
          const message = latest.sync_status === 'error' && latest.sync_error
            ? latest.sync_error
            : '图片文件暂不可用，请刷新附件列表。'
          if (editing?.id === current.requirementId) {
            if (latest.sync_status === 'error') {
              setAttachmentStale(false)
              setAttachmentError(message)
            } else {
              setAttachmentStale(true)
              setAttachmentError(message)
            }
          } else {
            setError(message)
          }
          return
        }
        const images = items.filter(item => item.kind === 'image')
        const index = images.findIndex(item => item.id === latest.id)
        setAttachmentStale(false)
        if (index < 0) setViewer(null)
        else setViewer({...current, images, index})
      } catch (problem) {
        setViewer(null)
        reportAttachmentProblem(problem)
      }
    }

    function stepViewer(delta) {
      setViewer(current => current?.images?.length
        ? {
            ...current,
            index: (current.index + delta + current.images.length) % current.images.length,
          }
        : current)
    }

    function openPendingAttachmentViewer(attachment) {
      const images = pendingAttachmentsRef.current
        .filter(item => item.kind === 'image')
        .map(item => ({
          id: item.id,
          kind: 'image',
          filename: item.filename,
          size_bytes: item.size_bytes,
          url: item.previewUrl,
          pending: true,
        }))
      const index = images.findIndex(item => item.id === attachment.id)
      if (index < 0) return
      setViewer({
        cardTitle: editing?.title?.trim() || '新建需求',
        images,
        index,
        returnLabel: '返回新建',
      })
    }

    async function readKanbanResponse(response, fallbackLabel = '请求') {
      let data = null
      try { data = await response.json() } catch { /* The error response may be empty. */ }
      if (!response.ok) {
        const detail = data?.detail
        const message = typeof detail === 'string'
          ? detail
          : detail?.message
            || (detail ? JSON.stringify(detail) : `${fallbackLabel}失败（${response.status}）`)
        const error = new Error(message)
        error.status = response.status
        error.code = typeof detail === 'object' ? detail?.code : data?.code
        error.current = typeof detail === 'object' ? detail?.attachment : null
        throw error
      }
      return data
    }

    async function uploadAttachments(fileList) {
      const files = Array.from(fileList || []).filter(Boolean).map(withAttachmentName)
      if (!files.length || attachmentBusy || busy || !editing) return
      if (!editing?.id) {
        const pending = pendingAttachmentsRef.current
        const pendingBytes = pending.reduce((sum, item) => sum + Number(item.size_bytes || 0), 0)
        const invalid = validateAttachmentSelection(files, pending.length, pendingBytes)
        if (invalid) {
          setAttachmentError(invalid)
          return
        }
        setAttachmentError('')
        addPendingAttachments(files)
        return
      }
      const currentAttachments = Array.isArray(editing.attachments) ? editing.attachments : []
      const invalid = validateAttachmentSelection(files, currentAttachments.length)
      if (invalid) {
        setAttachmentError(invalid)
        return
      }
      const targetId = editing.id
      setAttachmentBusy(true)
      setAttachmentError('')
      try {
        const form = new FormData()
        for (const file of files) form.append('files', file)
        const response = await fetch('/api/kanban/' + encodeURIComponent(targetId) + '/attachments', {
          method: 'POST',
          credentials: 'same-origin',
          body: form,
        })
        const data = await readKanbanResponse(response, '上传')
        const items = Array.isArray(data?.attachments) ? data.attachments : []
        if (!items.length) throw Error('服务端未返回已上传的附件。')
        setAttachmentStale(false)
        setEditing(current => current?.id === targetId
          ? {...current, attachments: mergeAttachments(current.attachments, items)}
          : current)
        setCards(current => Array.isArray(current)
          ? current.map(card => card.id === targetId
            ? {...card, attachments: mergeAttachments(card.attachments, items)}
            : card)
          : current)
        const syncErrors = items.filter(item => item.sync_error)
        setNotice(syncErrors.length
          ? `已上传 ${items.length} 个附件，其中 ${syncErrors.length} 个未同步到 GitHub。`
          : `已上传 ${items.length} 个附件。`)
        if (syncErrors.length) {
          setAttachmentError(syncErrors
            .map(item => `${item.filename}：${item.sync_error}`)
            .join('；'))
        }
      } catch (problem) {
        setAttachmentError(problem?.message || String(problem))
      } finally {
        setAttachmentBusy(false)
      }
    }

    function handleAttachmentInput(event) {
      const files = Array.from(event.target.files || [])
      event.target.value = ''
      uploadAttachments(files)
    }

    function handleAttachmentDrop(event) {
      event.preventDefault()
      event.stopPropagation()
      setAttachmentDrop(false)
      if (attachmentBusy || busy || !editing) return
      uploadAttachments(event.dataTransfer?.files || [])
    }

    function handleAttachmentPaste(event) {
      const itemFiles = Array.from(event.clipboardData?.items || [])
        .filter(item => item.kind === 'file')
        .map(item => item.getAsFile())
        .filter(Boolean)
      const files = itemFiles.length
        ? itemFiles
        : Array.from(event.clipboardData?.files || [])
      if (!files.length) return
      event.preventDefault()
      uploadAttachments(files)
    }

    async function removeAttachment(attachment) {
      if (attachmentBusy || busy) return
      if (attachment.can_delete === false) {
        setAttachmentError('该图片直接写入 GitHub Issue 正文，请到 GitHub 中移除。')
        return
      }
      if (!editing?.id) {
        removePendingAttachment(attachment.id)
        return
      }
      if (!window.confirm(`确定删除附件「${attachment.filename}」吗？`)) return
      const targetId = editing.id
      setAttachmentBusy(true)
      setAttachmentError('')
      setAttachmentStale(false)
      try {
        const checked = await checkAttachmentCurrent(targetId, attachment)
        if (checked.status === 'deleted') {
          setNotice(`附件「${attachment.filename}」已在其他位置删除，界面已刷新。`)
          return
        }
        if (checked.status !== 'current') return
        const latest = checked.latest
        const headers = latest.revision != null
          ? {'X-Attachment-Revision': String(latest.revision)}
          : {}
        const response = await fetch(
          '/api/kanban/' + encodeURIComponent(targetId)
            + '/attachments/' + encodeURIComponent(latest.id),
          {method: 'DELETE', credentials: 'same-origin', headers},
        )
        if (response.status === 409 || response.status === 404) {
          const errorData = await response.json().catch(() => null)
          const errorDetail = errorData?.detail
          const errorCode = typeof errorDetail === 'object'
            ? errorDetail?.code
            : errorData?.code
          const errorMessage = typeof errorDetail === 'string'
            ? errorDetail
            : errorDetail?.message || ''
          if (response.status === 409 && errorCode !== 'attachment_updated') {
            setAttachmentStale(false)
            setAttachmentError(errorMessage || '删除附件失败（409）。')
            return
          }
          const items = await fetchAttachments(targetId).catch(() => null)
          if (items) {
            applyAttachments(targetId, items)
            syncViewerAttachments(targetId, items)
          }
          if (response.status === 409) {
            setAttachmentStale(true)
            setAttachmentError('附件已在其他位置更新，请刷新后再操作。')
            return
          }
          const currentItem = items?.find(item => item.id === attachment.id)
          if (items && !currentItem) {
            setAttachmentStale(false)
            setAttachmentError('')
            setNotice(`附件「${attachment.filename}」已在其他位置删除，界面已刷新。`)
          } else {
            setAttachmentStale(false)
            setAttachmentError(errorMessage || '删除附件失败（404）。')
          }
          return
        }
        const data = await readKanbanResponse(response, '删除')
        setAttachmentStale(false)
        let items = null
        try {
          items = await fetchAttachments(targetId)
        } catch { /* Fall back to the local removal below. */ }
        if (items) {
          applyAttachments(targetId, items)
          syncViewerAttachments(targetId, items)
        } else {
          setEditing(current => current?.id === targetId
            ? {...current, attachments: (current.attachments || []).filter(item => item.id !== attachment.id)}
            : current)
          setCards(current => Array.isArray(current)
            ? current.map(card => card.id === targetId
              ? {...card, attachments: (card.attachments || []).filter(item => item.id !== attachment.id)}
              : card)
            : current)
        }
        setNotice(data?.already_deleted
          ? `附件「${attachment.filename}」已在其他位置删除，界面已刷新。`
          : `已删除附件「${attachment.filename}」。`)
      } catch (problem) {
        setAttachmentError(problem?.message || String(problem))
      } finally {
        setAttachmentBusy(false)
      }
    }

    async function downloadAttachment(targetId, attachment) {
      if (!targetId || !attachment?.id || attachment.pending || attachmentBusy || busy) return
      setAttachmentBusy(true)
      if (editing?.id) setAttachmentError('')
      else setError('')
      try {
        const checked = await checkAttachmentCurrent(targetId, attachment)
        if (checked.status !== 'current') return
        const latest = checked.latest
        const headers = latest.revision != null
          ? {'X-Attachment-Revision': String(latest.revision)}
          : {}
        const response = await fetch(
          '/api/kanban/' + encodeURIComponent(targetId)
            + '/attachments/' + encodeURIComponent(latest.id) + '/content?download=1',
          {credentials: 'same-origin', headers},
        )
        if (!response.ok) {
          if (response.status === 404 || response.status === 409) {
            const errorData = await response.json().catch(() => null)
            const errorDetail = errorData?.detail
            const errorCode = typeof errorDetail === 'object'
              ? errorDetail?.code
              : errorData?.code
            const errorMessage = typeof errorDetail === 'string'
              ? errorDetail
              : errorDetail?.message || ''
            const items = await fetchAttachments(targetId).catch(() => null)
            if (items) {
              applyAttachments(targetId, items)
              syncViewerAttachments(targetId, items)
            }
            const currentItem = (items || checked.items)
              .find(item => item.id === attachment.id)
            if (response.status === 409) {
              if (errorCode === 'attachment_updated') {
                showAttachmentProblem('附件已在其他位置更新，请刷新后再操作。', true)
              } else {
                showAttachmentProblem(errorMessage || '下载附件失败（409）。')
              }
            } else if (errorMessage.includes('文件不存在')) {
              showAttachmentProblem(errorMessage || '附件文件暂不可用，请稍后重试。')
            } else if (currentItem?.sync_status === 'error') {
              showAttachmentProblem(
                currentItem.sync_error || '附件文件尚未同步完成，请稍后重试。'
              )
            } else {
              if (editing?.id) {
                setAttachmentStale(false)
                setAttachmentError('')
              }
              setNotice(`附件「${attachment.filename}」已在其他位置删除，界面已刷新。`)
            }
            return
          }
          const data = await response.json().catch(() => null)
          const detail = data?.detail
          throw new Error(typeof detail === 'string'
            ? detail
            : detail?.message || `下载失败（${response.status}）`)
        }
        const blob = await response.blob()
        const objectUrl = URL.createObjectURL(blob)
        const anchor = document.createElement('a')
        anchor.href = objectUrl
        anchor.download = latest.filename || attachment.filename
        document.body.appendChild(anchor)
        anchor.click()
        anchor.remove()
        window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000)
      } catch (problem) {
        reportAttachmentProblem(problem)
      } finally {
        setAttachmentBusy(false)
      }
    }

    function downloadViewerImage() {
      if (!viewer) return
      const image = viewer.images[viewer.index]
      if (!image) return
      if (viewer.pending) {
        const anchor = document.createElement('a')
        anchor.href = image.url
        anchor.download = image.filename || ''
        document.body.appendChild(anchor)
        anchor.click()
        anchor.remove()
        return
      }
      downloadAttachment(viewer.requirementId, image)
    }

    function openClaim(card) {
      if (!boardRepo) {
        setNotice('请先在侧栏设置项目，再领取需求。')
        return
      }
      setClaiming(card)
      setClaimForm({
        path: readClaimMemory(boardRepo) || defaultWorktreeRoot(boardRepo),
        branch: claimBranchName(card.id),
      })
      setClaimError('')
      setNotice('')
    }

    async function syncGithub(targetRepo = boardRepo) {
      if (!targetRepo || syncBusy) return
      setSyncBusy(true)
      setError('')
      try {
        const result = await request('/kanban/github/sync', 'POST', {repo: targetRepo})
        const items = await request('/kanban?repo=' + encodeURIComponent(targetRepo))
        setCards(sortCards(items))
        setGithubTarget(current => ({
          ...(current || {}), full_name: result.repository || '', github_url: result.github_url || '',
        }))
        setNotice(`已同步 GitHub · ${result.repository || ''}：新增 ${result.imported ?? 0} 条，`
          + `更新 ${result.updated ?? 0} 条，共 ${result.total ?? items.length} 条需求。`)
      } catch (problem) {
        setError(String(problem))
      } finally {
        setSyncBusy(false)
      }
    }

    async function openTrash() {
      setTrashOpen(true)
      setTrashBusy(true)
      setTrashError('')
      try {
        const items = await request('/kanban/trash?repo=' + encodeURIComponent(boardRepo))
        setTrash(items)
      } catch (problem) {
        setTrashError(String(problem))
      } finally {
        setTrashBusy(false)
      }
    }

    async function openReview() {
      setReviewOpen(true)
      setReviewError('')
      setReviewQuery('')
      setReviewPermission({loading: true})
      if (boardSource !== 'github' || !boardRepo) {
        setReviewPermission({
          allowed: false,
          reason: '仅 GitHub 需求池支持待审核流程与评审权限校验。',
        })
        return
      }
      try {
        const permission = await request(
          '/kanban/review-permission?repo=' + encodeURIComponent(boardRepo),
        )
        setReviewPermission({...permission, loading: false})
      } catch (problem) {
        setReviewPermission({
          allowed: false,
          reason: '无法确认 GitHub 评审权限：' + String(problem),
        })
      }
    }

    async function approveReview(card) {
      if (!card || reviewBusy) return
      setReviewBusy(card.id)
      setReviewError('')
      try {
        const saved = await request('/kanban/' + card.id + '/approve', 'POST')
        setCards(items => sortCards([
          ...(items || []).filter(item => item.id !== saved.id),
          saved,
        ]))
        setNotice(`已通过「${saved.title}」的评审，需求已加入待办。`)
      } catch (problem) {
        setReviewError(String(problem))
      } finally {
        setReviewBusy('')
      }
    }

    async function restore(item) {
      if (!item || restoreBusy) return
      setRestoreBusy(item.id)
      setTrashError('')
      try {
        const saved = await request('/kanban/' + item.id + '/restore', 'POST')
        setTrash(items => items.filter(current => current.id !== item.id))
        setCards(items => sortCards([...(items || []), saved]))
        setNotice(`已恢复「${saved.title}」`
          + (saved.source === 'github' && saved.status !== 'done' ? '，GitHub Issue 已重新打开。' : '。'))
      } catch (problem) {
        setTrashError(String(problem))
      } finally {
        setRestoreBusy('')
      }
    }

    async function clearTrash() {
      if (trashClearBusy || !trash.length) return
      setConfirming(true)
      const ok = await confirm({
        title: '确认清空当前看板的回收站？',
        message: '当前看板回收站中的需求将被永久移除；已关闭的 GitHub Issue 不会在后续同步时重新出现在看板中。',
        confirmLabel: '确认清空',
        cancelLabel: '取消',
        danger: true,
      })
      setConfirming(false)
      if (!ok) return
      setTrashClearBusy(true)
      setTrashError('')
      try {
        const result = await request('/kanban/trash?repo=' + encodeURIComponent(boardRepo), 'DELETE')
        setTrash([])
        setNotice(`已清空回收站${result?.cleared ? `，共移除 ${result.cleared} 条记录` : ''}。`)
      } catch (problem) {
        setTrashError(String(problem))
      } finally {
        setTrashClearBusy(false)
      }
    }

    function close() {
      if (!busy && !attachmentBusy) {
        clearPendingAttachments()
        setEditing(null)
        setAttachmentError('')
        setAttachmentStale(false)
        setAttachmentDrop(false)
        setError('')
      }
    }

    function payload() {
      const data = {
        title: editing.title.trim(),
        detail: editing.detail.trim(),
        status: !editing.id && boardSource === 'github' ? 'backlog' : editing.status,
        priority: editing.priority,
        assignee: editing.assignee.trim(),
        tags: parseTags(editing.tags),
      }
      if (!editing.id) data.project_repo = boardRepo
      return data
    }

    async function save(event) {
      event.preventDefault()
      if (!editing || busy || attachmentBusy || !editing.title.trim()) return
      const targetId = editing.id
      const pending = targetId ? [] : [...pendingAttachmentsRef.current]
      setBusy(true)
      setAction('save')
      setError('')
      setAttachmentError('')
      try {
        const creating = !targetId
        let saved
        if (!targetId && pending.length) {
          const form = new FormData()
          form.append('payload', JSON.stringify(payload()))
          for (const item of pending) {
            form.append('files', item.file, item.filename)
          }
          const response = await fetch('/api/kanban/create-with-attachments', {
            method: 'POST',
            credentials: 'same-origin',
            body: form,
          })
          const data = await readKanbanResponse(response, '创建需求')
          if (!data || typeof data.id !== 'string') {
            throw Error('服务端未返回已创建的需求。')
          }
          saved = {...data, attachments: Array.isArray(data.attachments) ? data.attachments : []}
        } else if (targetId) {
          saved = await request('/kanban/' + targetId, 'PATCH', payload())
        } else {
          const data = await request('/kanban', 'POST', payload())
          saved = {...data, attachments: Array.isArray(data?.attachments) ? data.attachments : []}
        }
        setCards(items => sortCards(targetId
          ? items.map(item => item.id === saved.id
            ? {...saved, attachments: editing.attachments || saved.attachments || []}
            : item)
          : [...(items || []), saved]))
        if (pending.length) {
          clearPendingAttachments()
          setNotice(`已新建需求并上传 ${saved.attachments.length} 个附件。`)
        }
        setEditing(null)
        if (creating && boardSource === 'github') {
          setNotice(saved.approval_warning || (saved.status === 'backlog'
            ? '已自动批准并加入待办。'
            : '已提交，等待评审后加入待办。'))
        }
      } catch (problem) {
        const message = problem?.message || String(problem)
        if (pending.length && (problem?.status === 400 || problem?.status === 413)) {
          setAttachmentError(message)
        } else {
          setError(message)
        }
      } finally {
        setBusy(false)
        setAction('')
      }
    }

    async function decompose() {
      if (!editing || editing.id || busy || attachmentBusy || !editing.title.trim() || !selectedAgent) return
      if (pendingAttachmentsRef.current.length) {
        setError('待上传附件只能随需求保存一并上传，请先移除附件，或直接点击“保存”。')
        return
      }
      setBusy(true)
      setAction('decompose')
      setError('')
      try {
        const result = await request('/kanban/decompose', 'POST',
          {...decompositionPayload(editing, selectedAgent), project_repo: boardRepo},
          selectedAgent.key)
        const created = result.items || []
        setCards(items => sortCards([...items, ...created]))
        setEditing(null)
        if (boardSource === 'github') {
          const backlogCount = created.filter(item => item.status === 'backlog').length
          const pendingCount = created.filter(item => item.status === 'pending_review').length
          setNotice(pendingCount && backlogCount
            ? `已拆解 ${created.length} 条：${backlogCount} 条已批准进入待办，${pendingCount} 条进入待审核。`
            : pendingCount
              ? `已拆解 ${created.length} 条需求，均在待审核中。`
              : `已拆解并发起 ${created.length} 条需求，均已批准进入待办。`)
        }
      } catch (problem) {
        setError(String(problem))
      } finally {
        setBusy(false)
        setAction('')
      }
    }

    async function removeEditing() {
      const target = editing
      if (!target?.id || busy) return
      setEditing(null)
      setConfirming(true)
      const ok = await confirm({
        title: target.source === 'github' ? '将这条 GitHub 需求移入回收站？' : '将这条需求移入回收站？',
        message: h('span', {className: 'kanban-confirm-copy'},
          target.source === 'github'
            ? `「${target.title}」将关闭 Issue ${target.github_number ? `#${target.github_number}` : ''} 并移入回收站，可随时恢复。`
            : `「${target.title}」将移入回收站，可随时恢复。`),
        confirmLabel: '移入回收站',
        cancelLabel: '取消',
        danger: true,
      })
      setConfirming(false)
      if (!ok) {
        setEditing(target)
        return
      }
      setBusy(true)
      setAction('delete')
      setError('')
      try {
        await request('/kanban/' + target.id, 'DELETE')
        setCards(items => (items || []).filter(item => item.id !== target.id))
        setEditing(current => (current?.id === target.id ? null : current))
        setNotice(`已将「${target.title}」移入回收站。`)
      } catch (problem) {
        setError(String(problem))
        setEditing(current => current || target)
      } finally {
        setBusy(false)
        setAction('')
      }
    }

    async function claim(event) {
      event.preventDefault()
      if (!claiming || claimBusy || nameBusy) return
      const targetId = claiming.id
      const path = claimForm.path.trim()
      const branch = claimForm.branch.trim()
      if (!boardRepo) {
        setClaimError('请先在侧栏设置项目。')
        return
      }
      if (!branch) {
        setClaimError('请填写分支名称，或先用 Agent 生成。')
        return
      }
      setClaimBusy(true)
      setClaimError('')
      setClaimProgress('')
      setClaimElapsed(0)
      claimProgressStop.current?.()
      claimProgressStop.current = startClaimProgressPolling(
        targetId, request, setClaimProgress,
        {onElapsed: setClaimElapsed},
      )
      try {
        const saved = await request('/kanban/' + targetId + '/claim', 'POST', {path, branch, sync_main: true})
        setCards(items => sortCards(items.map(item => item.id === saved.id ? saved : item)))
        rememberClaimMemory(boardRepo, path)
        setNotice(`已领取「${saved.title}」，分支 ${saved.branch} 已创建。工作树位置：${saved.worktree}`)
        setClaiming(null)
        if (saved.main_agent_id && onOpenMainAgent) onOpenMainAgent(saved.main_agent_id, saved.main_agent_status !== 'needs_selection')
      } catch (problem) {
        setClaimError(String(problem))
      } finally {
        claimProgressStop.current?.()
        claimProgressStop.current = null
        setClaimBusy(false)
        setClaimProgress('')
        setClaimElapsed(0)
      }
    }

    async function suggestNames() {
      if (!claiming || nameBusy || claimBusy || !selectedAgent) return
      setNameBusy(true)
      setClaimError('')
      try {
        const result = await request('/kanban/' + claiming.id + '/suggest-names', 'POST',
          {connection: agentConnection(selectedAgent)}, selectedAgent.key)
        setClaimForm(current => ({
          ...current,
          branch: result.branch || current.branch,
        }))
      } catch (problem) {
        setClaimError(String(problem))
      } finally {
        setNameBusy(false)
      }
    }

    function moveTo(card, status, beforeId = null) {
      const result = moveCard(cards, card.id, status, beforeId)
      if (!result.patch) return
      const previous = cards
      mutating.current = true
      setCards(result.cards)
      setError('')
      request('/kanban/' + card.id, 'PATCH', result.patch).then(saved => {
        setCards(items => sortCards(items.map(item => item.id === saved.id ? saved : item)))
      }).catch(problem => {
        setCards(previous)
        setError(String(problem))
      }).finally(() => {
        mutating.current = false
      })
    }

    function shift(card, direction) {
      const index = COLUMNS.findIndex(column => column.id === card.status)
      const next = COLUMNS[index + direction]
      if (next) moveTo(card, next.id, null)
    }

    function onDragStart(event, card) {
      drag.current = card
      ignoreClick.current = true
      event.dataTransfer.effectAllowed = 'move'
      event.dataTransfer.setData('text/plain', card.id)
      setDragging(card.id)
    }

    function onCardDragOver(event, card) {
      event.preventDefault()
      event.stopPropagation()
      setDrop({status: card.status, before: card.id})
    }

    function onColumnDragOver(event, status) {
      event.preventDefault()
      setDrop(current => current?.status === status && !current.before ? current : {status, before: null})
    }

    function onDrop(event, status, before = null) {
      event.preventDefault()
      event.stopPropagation()
      const card = drag.current
      drag.current = null
      setDragging('')
      setDrop(null)
      if (card) moveTo(card, status, before)
      window.setTimeout(() => { ignoreClick.current = false }, 180)
    }

    function renderAttachmentManager() {
      const isDraft = !editing?.id
      const serverAttachments = isDraft || !Array.isArray(editing.attachments)
        ? [] : editing.attachments
      const pending = isDraft ? pendingAttachments : []
      const attachments = isDraft ? pending : serverAttachments
      const totalCount = serverAttachments.length + pending.length
      const limitReached = totalCount >= MAX_REQUIREMENT_ATTACHMENTS
      const locked = busy || attachmentBusy
      const hasFiles = event => Array.from(event.dataTransfer?.types || []).includes('Files')
      return h('section', {
        className: 'kanban-attachment-box' + (attachmentDrop ? ' drag-active' : ''),
        'aria-label': '需求附件',
        onDragEnter: event => {
          if (!hasFiles(event) || locked) return
          event.preventDefault()
          setAttachmentDrop(true)
        },
        onDragOver: event => {
          if (!hasFiles(event) || locked) return
          event.preventDefault()
          event.dataTransfer.dropEffect = 'copy'
          setAttachmentDrop(true)
        },
        onDragLeave: event => {
          if (!event.currentTarget.contains(event.relatedTarget)) setAttachmentDrop(false)
        },
        onDrop: handleAttachmentDrop,
      },
      h('div', {className: 'kanban-attachment-head'},
        h('div', {className: 'kanban-attachment-title'},
          h('strong', null, '附件'),
            h('span', {'aria-live': 'polite'},
              `${totalCount} / ${MAX_REQUIREMENT_ATTACHMENTS}`)),
        h('div', {className: 'kanban-attachment-actions'},
          h('input', {
            ref: uploadInput,
            type: 'file',
            multiple: true,
            accept: ATTACHMENT_ACCEPT,
            style: {display: 'none'},
            onChange: handleAttachmentInput,
            'aria-label': '选择附件',
          }),
          h('button', {
            type: 'button',
            className: 'kanban-upload-btn',
              disabled: locked || limitReached,
              'aria-describedby': 'kanban-attachment-hint',
            onClick: () => uploadInput.current?.click(),
            }, icons.upload, h('span', null, isDraft
              ? '添加附件'
              : attachmentBusy ? '上传中…' : '上传附件')))),
      h('p', {className: 'kanban-attachment-hint', id: 'kanban-attachment-hint'},
        isDraft
          ? '保存前可预览、移除，保存时一并上传。支持图片、PDF、Office 与文本；单文件不超过 20 MB，最多 20 个，可拖拽或粘贴。'
          : '支持图片、PDF、Office 文档与文本文件；单文件不超过 20 MB，最多 20 个。支持拖拽或粘贴图片。'),
      attachments.length > 0
        ? h('div', {className: 'kanban-attachment-list'},
          ...attachments.map(attachmentsItem => {
            const isPending = Boolean(attachmentsItem.pending)
            const missingContent = !isPending
              && attachmentsItem.sync_status === 'error'
              && !Number(attachmentsItem.size_bytes || 0)
            const canPreview = attachmentsItem.kind === 'image' && !missingContent
            const previewUrl = attachmentPreviewUrl(attachmentsItem)
            const openPreview = () => isPending
              ? openPendingAttachmentViewer(attachmentsItem)
              : openAttachmentViewer(editing, attachmentsItem, '返回编辑')
            return h('div', {
              key: attachmentsItem.id,
              className: 'kanban-attachment-item',
            },
            canPreview
              ? h('button', {
                  type: 'button',
                  className: 'kanban-attachment-thumb',
                  title: `放大查看：${attachmentsItem.filename}`,
                  'aria-label': `放大查看图片：${attachmentsItem.filename}`,
                  onClick: openPreview,
                }, h('img', {src: previewUrl, alt: attachmentsItem.filename, loading: 'lazy'}))
              : h('span', {className: 'kanban-attachment-icon'}, icons.file),
            h('div', {className: 'kanban-attachment-info'},
              canPreview
                ? h('button', {
                    type: 'button',
                    className: 'kanban-attachment-name',
                    title: `放大查看：${attachmentsItem.filename}`,
                    onClick: openPreview,
                  }, attachmentsItem.filename)
                : isPending || missingContent
                  ? h('span', {
                      className: 'kanban-attachment-name',
                      title: attachmentsItem.filename,
                    }, attachmentsItem.filename)
                  : h('a', {
                      className: 'kanban-attachment-name',
                      href: attachmentsItem.url + '?download=1',
                      download: attachmentsItem.filename,
                      title: `下载附件：${attachmentsItem.filename}`,
                      onClick: event => {
                        event.preventDefault()
                        downloadAttachment(editing.id, attachmentsItem)
                      },
                    }, attachmentsItem.filename),
              h('span', {
                title: attachmentsItem.sync_error || undefined,
                'aria-label': attachmentsItem.sync_error
                  ? `GitHub 同步失败：${attachmentsItem.sync_error}`
                  : undefined,
              }, (missingContent ? '等待重试同步' : formatFileSize(attachmentsItem.size_bytes))
                + (attachmentsItem.summary?.width
                  ? ` · ${attachmentsItem.summary.width}×${attachmentsItem.summary.height}`
                  : '')
                + (isPending ? ' · 待上传' : '')
                + (attachmentsItem.sync_status === 'error'
                  ? ' · GitHub 同步失败'
                  : attachmentsItem.remote_url
                    ? (attachmentsItem.sync_status === 'pending'
                      ? ' · 待同步 GitHub'
                      : ' · 已同步 GitHub')
                    : ''),
                attachmentsItem.remote_url && h('a', {
                  href: attachmentsItem.remote_url,
                  target: '_blank',
                  rel: 'noopener noreferrer',
                  title: '在 GitHub 查看附件',
                  onClick: event => event.stopPropagation(),
                }, ' 查看'))),
            !isPending && !missingContent && h('a', {
              className: 'kanban-attachment-download',
              href: attachmentsItem.url + '?download=1',
              download: attachmentsItem.filename,
              title: '下载附件',
              'aria-label': `下载附件：${attachmentsItem.filename}`,
              onClick: event => {
                event.preventDefault()
                downloadAttachment(editing.id, attachmentsItem)
              },
            }, icons.download),
            h('button', {
              type: 'button',
              className: 'kanban-attachment-remove',
              disabled: locked || attachmentStale || attachmentsItem.can_delete === false,
              title: attachmentsItem.can_delete === false
                ? 'GitHub Issue 正文图片请在 GitHub 中移除'
                : isPending ? '移除待上传附件' : '删除附件',
              'aria-label': attachmentsItem.can_delete === false
                ? `请在 GitHub 中移除正文图片：${attachmentsItem.filename}`
                : isPending
                  ? `移除待上传附件：${attachmentsItem.filename}`
                  : `删除附件：${attachmentsItem.filename}`,
              onClick: () => removeAttachment(attachmentsItem),
            }, icons.trash))
          }))
        : h('p', {className: 'kanban-attachment-empty'},
          isDraft
            ? '还没有待上传附件，可选择、拖拽或粘贴文件。'
            : attachmentBusy ? '正在上传附件…' : '还没有附件。'),
      (attachmentError || attachmentStale) && h('div', {className: 'kanban-attachment-alert'},
        attachmentError && h('p', {className: 'kanban-attachment-error', role: 'alert'}, attachmentError),
        attachmentStale && h('button', {
          type: 'button',
          className: 'kanban-attachment-refresh',
          disabled: locked,
          onClick: () => refreshAttachmentList(editing?.id),
        }, '刷新附件列表')))
    }

    const dialogTitle = editing?.id ? '编辑需求' : '新建需求'
    const boardName = pathName(boardRepo)
    const planTasks = editing?.plan_group
      ? [...(cards || [])]
        .filter(item => item.plan_group === editing.plan_group)
        .sort((left, right) => comparePlanKeys(left.plan_key, right.plan_key))
      : []
    const planTracks = planTasks.length > 1 ? buildPlanTracks(planTasks) : []
    const workflowMap = new Map()
    for (const card of cards || []) {
      if (!card.plan_group) continue
      if (!workflowMap.has(card.plan_group)) workflowMap.set(card.plan_group, [])
      workflowMap.get(card.plan_group).push(card)
    }
    const workflowGroups = [...workflowMap.entries()].map(([groupId, tasks]) => {
      const ordered = [...tasks].sort((left, right) => comparePlanKeys(left.plan_key, right.plan_key))
      return {
        id: groupId,
        tasks: ordered,
        tracks: buildPlanTracks(ordered),
        done: ordered.filter(item => item.status === 'done').length,
      }
    })
    const menuItem = (label, action, props = {}) => h('button', {
      type: 'button', role: 'menuitem', className: 'gt-menu-item', ...props,
      onClick: () => { setMoreOpen(false); action?.() },
    }, label)
    const sourceLabel = boardSource === 'github'
      ? (githubTarget?.full_name ? `GitHub · ${githubTarget.full_name}` : 'GitHub Issues')
      : '本机'
    const reviewAllowed = reviewPermission?.allowed === true
    const creatingGithub = !editing?.id && boardSource === 'github'
    const directGithubEntry = creatingGithub && reviewAllowed
    const checkingGithubEntry = creatingGithub && (!reviewPermission || reviewPermission.loading)
    const reviewPermissionText = reviewPermission?.loading
      ? '正在确认当前 GitHub 账号的评审权限…'
      : reviewAllowed
        ? `当前账号 @${reviewPermission.login || 'GitHub 用户'} 可评审`
          + (reviewPermission.role_name ? `（${reviewPermission.role_name}）` : '')
          + '，通过后会加入待办。'
        : reviewPermission?.reason
          || '仅仓库 owner 或具备写入权限的 collaborator 可通过评审。'
    return h('section', {className: 'kanban-view'},
      h('header', {className: 'kanban-head'},
        h('div', {className: 'kanban-head-main'},
          h('h1', {className: 'kanban-title'}, '需求看板'),
          h('div', {className: 'kanban-head-status'},
            boardRepo && h('span', {className: 'kanban-repo', title: boardRepo}, boardName),
            boardRepo && h('span', {
              className: 'kanban-source ' + boardSource,
              title: boardSource === 'github'
                ? (githubTarget ? `Issue 仓库：${githubTarget.full_name}（${githubTarget.remote || githubRemote}）` : '')
                : '需求数据保存在本机',
            }, sourceLabel),
            boardRepo && boardSource === 'github' && autoSync?.enabled && h('span', {
              className: 'kanban-sync-state' + (autoSync.last_error ? ' is-warning' : ''),
              title: `每 ${Math.round(autoSync.interval_seconds)} 秒自动从 GitHub Issues 拉取最新需求`
                + (autoSync.last_error ? `；上次同步失败：${autoSync.last_error}` : ''),
            }, autoSync.last_error ? '自动同步异常' : '自动同步'),
            h('span', {className: 'kanban-count'},
              !boardRepo ? '尚未选择项目'
                : cards === null ? '正在读取…'
                  : `${visibleBoardCount} 条需求`
                    + (pendingReview.length ? ` · ${pendingReview.length} 条待审核` : '')))),
        h('div', {className: 'kanban-head-actions'},
          boardRepo && boardSource === 'github' && btn('同步 GitHub', () => syncGithub(), {
            size: 'md', className: 'kanban-secondary-btn', disabled: syncBusy, loading: syncBusy,
            icon: icons.refresh, title: autoSync?.enabled
              ? '也可点击立即从 GitHub Issues 拉取最新需求'
              : '从 GitHub Issues 拉取最新需求'}),
          btn('流程帮助', () => setHelpOpen(true), {
            size: 'md',
            className: 'kanban-secondary-btn',
            title: '查看需求如何新建、评审、领取和完成',
          }),
          (boardSource === 'github' || pendingReview.length > 0) && h('button', {
            type: 'button',
            className: 'kanban-review-trigger' + (pendingReview.length ? ' has-items' : ''),
            onClick: openReview,
            'aria-haspopup': 'dialog',
            'aria-label': `查看待审核需求，共 ${pendingReview.length} 条`,
            title: '查看尚未加入待办的 GitHub Issue，并评审是否加入待办',
          },
          h('span', null, '待审核需求'),
          h('b', null, pendingReview.length)),
          h('button', {
            type: 'button', className: 'kanban-more-btn', onClick: openMore,
            'aria-label': '更多操作', 'aria-haspopup': 'menu', 'aria-expanded': moreOpen, title: '更多操作',
          }, icons.more),
          btn('新建需求', () => openNew(), {
            variant: 'filled', size: 'md', className: 'kanban-primary-btn',
            icon: icons.plus, disabled: !cards,
          }))),
      moreMenuMotion.present && h('div', {
        ref: node => { moreMenu.current = node; moreMenuMotion.ref.current = node },
        className: 'gt-context-menu kanban-more-menu', role: 'menu',
        'aria-label': '看板更多操作', onKeyDown: onMenuKey,
        style: {left: morePos.left, top: morePos.top, maxHeight: morePos.maxHeight,
          ...(moreMenuMotion.exiting ? {pointerEvents: 'none'} : null)},
      },
        onGuide && menuItem('领取与交付', onGuide),
        menuItem('流程进度', () => setProgressOpen(true), {title: '查看各任务的流程进度'}),
        onOpenConflict && menuItem('冲突合并', onOpenConflict, {title: '进入冲突合并页'}),
        boardRepo && menuItem('回收站', openTrash, {title: '查看误删的需求并恢复到看板'})),
      h('div', {className: 'kanban-tools'},
        h(SearchField, {className: 'kanban-search', value: query, onValueChange: setQuery,
          placeholder: '搜索需求、负责人或标签…', 'aria-label': '搜索需求'}),
        h('div', {className: 'kanban-tools-side'},
          h('div', {className: 'kanban-priority-filter'},
            h(Choice, {items: PRIORITY_FILTER_ITEMS, value: priorityFilter,
              onValueChange: setPriorityFilter, 'aria-label': '按优先级筛选'})),
          (query || priorityFilter) && h('span', {className: 'kanban-filter-count'}, `${filtered.length} 条`))),
      githubSyncWarning && h('div', {className: 'kanban-sync-warning', role: 'alert'},
        h('strong', null, 'GitHub 自动同步失败'),
        h('span', null, githubSyncWarning)),
      error && !editing && h('p', {className: 'kanban-error', role: 'alert'}, error),
      notice && h('p', {className: 'kanban-notice', role: 'status'}, notice),
      h('div', {className: 'kanban-board'},
        ...COLUMNS.map(column => h('section', {key: column.id,
          className: 'kanban-column'
            + (drop?.status === column.id ? ' over' : ''),
          'data-status': column.id,
          onDragOver: event => onColumnDragOver(event, column.id),
          onDrop: event => onDrop(event, column.id)},
        h('header', {className: 'kanban-column-head', title: column.hint},
          h('span', {className: 'kanban-dot ' + column.id}),
          h('span', {className: 'kanban-column-title'}, column.label),
          h('span', {className: 'kanban-column-count'}, counts[column.id] ?? 0),
          btn(null, () => openNew(column.id), {size: 'sm', icon: icons.plus, className: 'kanban-column-add',
            'aria-label': `在${column.label}中新建需求`, title: `在${column.label}中新建需求`})),
        h('div', {className: 'kanban-cards'},
          grouped[column.id].map(card => h(Card, {key: card.id, card, currentUser: githubLogin,
            blockedBy: pendingDependencies(card),
            onEdit: openEdit, onMove: shift, onClaim: openClaim, onOpenPr: card => setPrDetails(kanbanPrDetails(card)),
            onViewAttachment: openAttachmentViewer,
            onSession: onOpenMainAgent && openSession,
            onDragStart, onDragOver: onCardDragOver,
            onDrop: (event, status, before) => onDrop(event, status, before),
            dragging: dragging === card.id,
            dropBefore: drop?.before === card.id})),
          !grouped[column.id].length && h('p', {className: 'kanban-empty'},
            !boardRepo ? '请先在侧栏设置项目'
              : cards === null ? '正在读取当前项目需求…'
              : query || priorityFilter ? '没有匹配的需求' : '暂无需求，点击 + 新建'))))),
      h(Modal, {className: 'fp-dialog kanban-dialog', open: !!prDetails, title: prDetails?.heading,
        closeButton: true,
        onOpenChange: open => { if (!open) setPrDetails(null) },
        footer: btn('关闭', () => setPrDetails(null), {size: 'md'})},
      h('div', {className: 'kanban-form'},
        h('div', {className: 'github-pr-hero-title'}, h('strong', null, prDetails?.title)),
        h('pre', {className: 'github-pr-description'}, prDetails?.body))),
      h(Modal, {
        className: 'fp-dialog kanban-dialog kanban-image-viewer-dialog',
        open: !!viewer,
        title: viewer?.images?.[viewer.index]?.filename || '图片预览',
        onOpenChange: open => { if (!open) setViewer(null) },
        footer: viewer && h(React.Fragment, null,
          viewer.images.length > 1 && btn('上一张', () => stepViewer(-1), {icon: icons.arrowLeft}),
          viewer.images.length > 1 && btn('下一张', () => stepViewer(1), {icon: icons.arrowRight}),
          h('button', {
            type: 'button',
            className: 'kanban-viewer-download',
            onClick: downloadViewerImage,
          }, icons.download, '下载原图'),
          btn(viewer.returnLabel || '返回', () => setViewer(null))),
      },
      viewer && h('div', {className: 'kanban-image-viewer'},
        h('div', {className: 'kanban-image-viewer-meta'},
          h('span', null, viewer.cardTitle),
          viewer.images.length > 1 && h('span', null, `${viewer.index + 1} / ${viewer.images.length}`)),
        h('div', {className: 'kanban-image-viewer-stage'},
          h('img', {
            src: attachmentPreviewUrl(viewer.images[viewer.index]),
            alt: viewer.images[viewer.index]?.filename || '',
            draggable: false,
            onError: handleViewerImageError,
          })),
        viewer.images.length > 1 && h('div', {className: 'kanban-image-viewer-thumbs'},
          ...viewer.images.map((image, index) => h('button', {
            key: image.id,
            type: 'button',
            className: 'kanban-image-viewer-thumb' + (index === viewer.index ? ' active' : ''),
            'aria-label': `查看第 ${index + 1} 张图片：${image.filename}`,
            onClick: () => setViewer({...viewer, index}),
          }, h('img', {src: attachmentPreviewUrl(image), alt: '', loading: 'lazy'})))))),
      h(Modal, {className: 'fp-dialog kanban-dialog', open: !!editing, title: dialogTitle,
        closeButton: true, dismissible: !(busy || attachmentBusy),
        onOpenChange: open => { if (!open) close() },
        footer: h(React.Fragment, null,
          editing?.id && btn('删除', removeEditing, {size: 'md', className: 'fp-btn-danger',
            disabled: busy || attachmentBusy}),
          btn('取消', close, {size: 'md', disabled: busy || attachmentBusy}),
          !editing?.id && h(Button, {type: 'button', size: 'md', onClick: decompose, disabled: busy || attachmentBusy
            || pendingAttachments.length > 0 || checkingGithubEntry || !editing?.title?.trim() || !selectedAgent,
            title: pendingAttachments.length
              ? '有附件时请直接保存需求，Agent 拆解不会上传附件' : undefined,
            loading: busy && action === 'decompose'},
          directGithubEntry ? 'Agent 拆解到待办'
            : creatingGithub ? 'Agent 拆解后待审核' : 'Agent 拆解到待办'),
          h(Button, {type: 'submit', form: 'kanban-form', variant: 'filled', size: 'md', loading: busy,
            disabled: busy || attachmentBusy || checkingGithubEntry || !editing?.title?.trim()},
          creatingGithub
            ? (checkingGithubEntry ? '正在确认权限…' : directGithubEntry ? '新建并加入待办' : '提交待审核')
            : '保存'))},
      h('form', {id: 'kanban-form', className: 'kanban-form', onSubmit: save, onPaste: handleAttachmentPaste},
        creatingGithub && h('p', {className: 'kanban-agent-note kanban-tier-note', role: 'status'},
          checkingGithubEntry
            ? '正在确认当前 GitHub 账号的新建权限…'
            : directGithubEntry
              ? '当前账号具备仓库写权限，提交后会自动批准并直接进入待办。'
              : '提交后进入待审核，通过评审后才会加入待办。'),
        h('label', null, '标题',
          h(Input, {value: editing?.title || '', maxLength: 200,
            onValueChange: value => setEditing({...editing, title: value}),
            placeholder: '例如：补充分支拓扑的上游状态', 'aria-label': '需求标题'})),
        h('label', null, '说明',
          h('textarea', {className: 'kanban-textarea', value: editing?.detail || '', maxLength: 5000,
            onChange: event => setEditing({...editing, detail: event.target.value}),
            placeholder: '补充验收标准、边界条件或实现提示。'})),
        !editing?.id && h('section', {className: 'kanban-agent-box', 'aria-label': 'Agent 需求拆解'},
          h('div', {className: 'kanban-agent-head'},
            h('strong', null, 'Agent 拆解'),
            h('span', null, agentOptions.length ? `${agentOptions.length} 个可用 Agent` : '尚未配置')),
          agentOptions.length > 0
            ? h('label', null, '拆解 Agent',
              h(Choice, {items: agentOptions, value: agentId, disabled: busy,
                onValueChange: setAgentId, 'aria-label': '拆解 Agent'}))
            : h('p', {className: 'kanban-agent-note'},
              '请先在「模型与密钥」配置模型与密钥。'),
          agentOptions.length > 0 && h('p', {className: 'kanban-agent-note'},
            directGithubEntry ? '拆解结果会分别批准并写入「待办」。'
              : creatingGithub ? '拆解结果会分别进入「待审核」。'
                : '拆解结果将写入「待办」。')),
        h('div', {className: 'kanban-form-grid'},
          h('label', null, '状态',
            creatingGithub
              ? h('span', {className: 'kanban-agent-note'},
                checkingGithubEntry ? '正在确认权限' : directGithubEntry ? '待办（自动批准）' : '待审核')
              : h(Choice, {items: STATUS_ITEMS, value: editing?.status || 'backlog',
                onValueChange: value => setEditing({...editing, status: value}), 'aria-label': '需求状态'})),
          h('label', null, '优先级',
            h(Choice, {items: PRIORITIES, value: editing?.priority || 'medium',
              onValueChange: value => setEditing({...editing, priority: value}), 'aria-label': '需求优先级'}))),
        h('label', null, '负责人',
          h(Input, {value: editing?.assignee || '', maxLength: 80,
            onValueChange: value => setEditing({...editing, assignee: value}),
            placeholder: boardSource === 'github' ? 'GitHub 用户名，例如 octocat' : '例如：Codex、Claude Code、DeepSeek',
            'aria-label': '负责人'})),
        h('label', null, '标签',
          h(Input, {value: editing?.tags || '', maxLength: 300,
            onValueChange: value => setEditing({...editing, tags: value}),
            placeholder: '用逗号分隔，例如：UI、Git、评审', 'aria-label': '需求标签'})),
        renderAttachmentManager(),
        editing?.source === 'github' && h('p', {className: 'kanban-agent-note'},
          '来自 GitHub ',
          editing.github_repo ? `${editing.github_repo} ` : '',
          editing.github_url
            ? h('a', {href: editing.github_url, target: '_blank', rel: 'noopener noreferrer'},
              `#${editing.github_number}`)
            : `#${editing.github_number}`,
          '（移入回收站会关闭 Issue，恢复时重新打开）。'),
        planTasks.length > 1 && h('section', {className: 'kanban-plan-progress', 'aria-label': '工作流程进度'},
          h('div', {className: 'kanban-plan-progress-head'},
            h('strong', null, '工作流程进度')),
          h(FlowBoard, {tracks: planTracks, activeId: editing.id, onSelect: task => {
            setEditing({...task, tags: task.tags || [], attachments: task.attachments || []})
            setError('')
          }})),
        error && h('p', {className: 'kanban-error', role: 'alert'}, error))),
      h(Modal, {className: 'fp-dialog kanban-dialog kanban-help-dialog', open: helpOpen,
        title: '需求看板工作流程', closeButton: true, onOpenChange: setHelpOpen,
        footer: btn('知道了', () => setHelpOpen(false), {size: 'md'})},
      h('div', {className: 'kanban-help'},
        KANBAN_HELP_SECTIONS.map(section => h('section', {
          key: section.title, className: 'kanban-agent-box',
        },
          h('strong', {className: 'kanban-help-title'}, section.title),
          h('ul', {className: 'kanban-help-list'},
            ...section.items.map(item => h('li', {key: item}, item))))))),
      h(Modal, {className: 'fp-dialog kanban-dialog kanban-progress-dialog', open: progressOpen,
        title: '流程进度', closeButton: true, onOpenChange: setProgressOpen,
        footer: btn('关闭', () => setProgressOpen(false), {size: 'md'})},
      h('div', {className: 'kanban-form'},
        !workflowGroups.length && h('div', {className: 'kanban-empty kanban-progress-empty'}, '暂无流程记录'),
        ...workflowGroups.map(group => h('section', {
          key: group.id, className: 'kanban-progress-group',
        },
          h(FlowBoard, {tracks: group.tracks, onSelect: task => {
            setProgressOpen(false)
            setEditing(fromCard(task))
            setError('')
            setNotice('')
          }}))))),
      h(Modal, {className: 'fp-dialog kanban-dialog kanban-claim-dialog', open: !!claiming,
        title: '领取需求', closeButton: true, dismissible: !claimBusy && !nameBusy,
        onOpenChange: open => {
          if (!open && !claimBusy && !nameBusy) { setClaiming(null); setClaimError('') }
        },
        footer: h(React.Fragment, null,
          btn('取消', () => { setClaiming(null); setClaimError('') },
            {size: 'md', disabled: claimBusy || nameBusy}),
          h(Button, {type: 'submit', form: 'kanban-claim-form', variant: 'filled', size: 'md',
            loading: claimBusy,
            disabled: claimBusy || nameBusy || !boardRepo || !claimForm.branch.trim()},
          '确认领取'))},
      h('form', {id: 'kanban-claim-form', className: 'kanban-form', onSubmit: claim},
        h('div', {className: 'kanban-claim-summary'},
          h('div', {className: 'kanban-claim-requirement'},
            h('span', {className: 'kanban-claim-requirement-label'}, '需求标题'),
            h('strong', {className: 'kanban-claim-title'}, claiming?.title || '')),
          h('p', {className: 'kanban-claim-copy'},
            '确认后将同步 main，并创建独立分支与 Worktree，完成后打开主 Agent。')),
        claimBusy && h('div', {className: 'kanban-claim-progress', role: 'status', 'aria-live': 'polite'},
          h('span', {className: 'kanban-claim-spinner', 'aria-hidden': true}),
          h('div', {className: 'kanban-claim-progress-copy'},
            h('strong', null, claimProgress || CLAIM_DEFAULT_PROGRESS),
            h('span', null, `已用时 ${claimElapsed} 秒`))),
        h('div', {className: 'kanban-claim-repo'},
          h('div', null,
            h('span', null, '看板项目仓库'),
            h('code', {title: boardRepo}, pathName(boardRepo)))),
        h('section', {className: 'kanban-agent-box', 'aria-label': 'Agent 生成名称'},
          h('div', {className: 'kanban-agent-head'},
            h('strong', null, 'Agent 生成名称'),
            h('span', null, agentOptions.length ? `${agentOptions.length} 个可用 Agent` : '尚未配置')),
          agentOptions.length > 0
            ? h(Choice, {items: agentOptions, value: agentId, disabled: claimBusy || nameBusy,
              onValueChange: setAgentId, 'aria-label': '命名 Agent'})
            : h('p', {className: 'kanban-agent-note'},
              '请先在「模型与密钥」配置模型与密钥。'),
          agentOptions.length > 0 && h(Button, {type: 'button', size: 'md', onClick: suggestNames,
            loading: nameBusy, disabled: claimBusy || nameBusy || !selectedAgent}, 'Agent 生成名称'),
          agentOptions.length > 0 && h('p', {className: 'kanban-agent-note'},
            '仅发送标题与说明生成分支名，可手动修改。')),
        h('label', null, '分支名称',
          h(Input, {value: claimForm.branch, maxLength: 200, disabled: claimBusy,
            onValueChange: value => setClaimForm({...claimForm, branch: value}),
            placeholder: '例如：feat/agent-name-worktree', 'aria-label': '领取分支名称'})),
        h('label', null, 'Worktree 根目录',
          h(Input, {value: claimForm.path, maxLength: 4096, disabled: claimBusy,
            onValueChange: value => setClaimForm({...claimForm, path: value}),
            placeholder: '例如：D:\\GithubProjects\\worktrees\\flowpilot',
            'aria-label': 'Worktree 根目录'})),
        h('p', {className: 'kanban-agent-note'},
          '将在该目录下按分支名创建子文件夹，并按项目记住。'),
        onGit && claimError.includes('本地 main 与') && h('div', {className: 'kanban-claim-repo'},
          h('span', null, '请先核对 main 上游并同步主线。'),
          btn('前往 Git 树', onGit, {size: 'md'})),
        claimError && h('p', {className: 'kanban-error', role: 'alert'}, claimError))),
      confirmDialog,
      h(Modal, {className: 'fp-dialog kanban-dialog kanban-review-dialog', open: reviewOpen,
        title: '待审核需求', closeButton: false, dismissible: !reviewBusy,
        onOpenChange: open => {
          if (!open && !reviewBusy) { setReviewOpen(false); setReviewError('') }
        },
        footer: h(React.Fragment, null,
          h('span', {className: 'kanban-review-count'},
            visibleReview.length === pendingReview.length
              ? `共 ${pendingReview.length} 条`
              : `显示 ${visibleReview.length} / 共 ${pendingReview.length} 条`),
          btn(reviewBusy ? '处理中…' : '关闭', () => {
            if (!reviewBusy) { setReviewOpen(false); setReviewError('') }
          }, {disabled: !!reviewBusy}))},
      h('div', {className: 'kanban-review-body'},
        h('div', {
          className: 'kanban-review-permission ' + (reviewAllowed ? 'allowed' : 'denied'),
          role: 'status',
        },
          h('span', {className: 'kanban-review-permission-dot', 'aria-hidden': true}),
          h('span', null, reviewPermissionText)),
        pendingReview.length > 0 && h(SearchField, {
          className: 'kanban-search kanban-review-search',
          value: reviewQuery,
          onValueChange: setReviewQuery,
          placeholder: '搜索待审核需求的标题、描述、负责人或标签…',
          'aria-label': '搜索待审核需求',
        }),
        reviewError && h('p', {className: 'kanban-error', role: 'alert'}, reviewError),
        !visibleReview.length && h('div', {className: 'kanban-review-empty'},
          h('strong', null, pendingReview.length ? '没有匹配的待审核需求' : '没有待审核需求'),
          h('p', null, pendingReview.length
            ? '可以调整搜索条件，或清空搜索后查看全部待审核需求。'
            : '新的未评审 GitHub Issue 会在同步后出现在这里。')),
        visibleReview.length > 0 && h('div', {className: 'kanban-review-list'},
          ...(visibleReview.map(card => h('article', {key: card.id, className: 'kanban-review-item'},
            h('div', {className: 'kanban-review-item-main'},
              h('div', {className: 'kanban-review-meta'},
                h('span', {className: `kanban-priority ${card.priority}`},
                  PRIORITY_LABELS[card.priority] || '中'),
                card.github_url
                  ? h('a', {
                    className: 'kanban-github-link', href: card.github_url, target: '_blank',
                    rel: 'noopener noreferrer',
                  }, `Issue #${card.github_number}`)
                  : h('span', {className: 'kanban-review-issue'},
                    `Issue #${card.github_number || '—'}`),
                card.updated && h('span', {className: 'kanban-updated'},
                  new Date(card.updated).toLocaleDateString('zh-CN',
                    {month: '2-digit', day: '2-digit'}))),
              h('strong', {className: 'kanban-review-title'}, card.title),
              card.tags?.length > 0 && h('div', {className: 'kanban-tags'},
                ...card.tags.map(tag => h('span', {key: tag}, tag))),
              h(Button, {
                type: 'button', size: 'sm', variant: 'filled',
                loading: reviewBusy === card.id,
                disabled: !reviewAllowed || !!reviewBusy,
                title: reviewAllowed ? '通过评审后进入待办，之后可以领取' : reviewPermissionText,
                'aria-label': `通过「${card.title}」的评审`,
                onClick: () => approveReview(card),
              }, '通过评审')),
            h('div', {className: 'kanban-review-description'},
              h('span', {className: 'kanban-review-description-label'}, '需求描述'),
              h('p', {className: card.detail ? '' : 'is-empty'},
                card.detail || '未填写需求描述')))))))),
      h(Modal, {className: 'fp-dialog kanban-dialog kanban-trash-dialog', open: trashOpen,
        title: '需求回收站', closeButton: true,
        onOpenChange: open => {
          if (!open && !restoreBusy && !trashClearBusy) setTrashOpen(false)
        },
        footer: h(React.Fragment, null,
          btn('清空回收站', clearTrash, {
            size: 'md', className: 'fp-btn-danger',
            disabled: trashBusy || !!restoreBusy || trashClearBusy || !trash.length,
          }),
          btn('关闭', () => setTrashOpen(false), {size: 'md', disabled: !!restoreBusy}))},
      h('div', {className: 'kanban-trash-list'},
        trashError && h('p', {className: 'kanban-error', role: 'alert'}, trashError),
        trashBusy && h('p', {className: 'kanban-agent-note'}, '正在读取回收站…'),
        !trashBusy && !trashError && !trash.length && h('p', {className: 'kanban-agent-note'}, '回收站是空的。'),
        ...trash.map(item => h('article', {key: item.id, className: 'kanban-trash-item'},
          h('div', {className: 'kanban-trash-copy'},
            h('strong', null, item.title),
            h('span', null,
              (item.source === 'github'
                ? `GitHub ${item.github_repo || ''} #${item.github_number || ''}`
                : '本机需求'),
              ' · ', item.deleted_at
                ? new Date(item.deleted_at).toLocaleString('zh-CN', {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'})
                : '')),
          btn(restoreBusy === item.id ? '恢复中…' : '恢复', () => restore(item), {
            size: 'md', className: 'kanban-secondary-btn',
            disabled: !!restoreBusy || trashClearBusy,
          }))))))
  }
}
