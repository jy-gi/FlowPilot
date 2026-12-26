import {
  conflictLive,
  conflictRunning as running,
  createConflictChat,
  conflictReviewable,
  conflictReviewQueue,
} from './conflict-chat.js'
import {createConflictTestTriage, conflictTestStatusLabel} from './conflict-test-triage.js'
import {createGitHubPR} from './github-pr.js'
import {createConfirmDialog, createConfirmController} from './confirm-dialog.js'
import {useJellyCollapse} from './sheet-motion.js'

export function conflictStatusLabel(status) {
  return {
    draft: '待执行',
    ready: '待执行',
    queued: '排队中',
    running: '执行中',
    processing: '处理中',
    waiting_acceptance: '待人工验收',
    paused: '已暂停',
    terminated: '已终止',
    skipped: '已跳过',
    merged: '已合并',
    pending: '待处理',
    awaiting_acceptance: '待人工验收',
    completed: '已处理',
    failed: '失败',
    cancelled: '已取消',
    merged_cleaned: '已合并清理',
    waiting: '等待处理',
    awaiting: '待验收',
    abandoned: '已放弃',
    watching: '持续发现新 PR',
  }[status] || status || '待执行'
}

function conflictWaitingLabel(value) {
  const reason = value?.waiting_for?.reason || value?.waiting_reason || ''
  if (!reason) return ''
  const status = value?.status || ''
  if (!['ready', 'queued', 'waiting', 'watching', ''].includes(status)) return ''
  return reason.startsWith('等待') ? `等待中 · ${reason}` : `等待中 · 等待${reason}`
}

function waitingForCI(session) {
  return session?.status === 'awaiting_acceptance'
    && /等待.*(?:CI|GitHub)/i.test(session.events?.at(-1)?.title || '')
}

export function conflictBatchStatusLabel(status, batch, session, merging = false) {
  const waiting = conflictWaitingLabel(session || {status})
  if (waiting && !merging) return waiting
  const automatic = batch?.merge_mode === 'auto' || session?.batch?.merge_mode === 'auto'
  if (!automatic) return conflictStatusLabel(status)
  const phase = session?.lock?.phase || session?.repo_lock_phase || ''
  if (status === 'failed' || batch?.status === 'failed') return '自动合并未完成'
  if (waitingForCI(session)) return '等待 GitHub 检查'
  if (merging || phase === '验收合并') return '正在自动合并 PR'
  if (status === 'awaiting_acceptance' || status === 'waiting_acceptance'
    || session?.status === 'awaiting_acceptance') return '检查自动合并条件'
  return conflictStatusLabel(status)
}

export function conflictCandidateUrl(value) {
  if (!value) return ''
  try {
    const url = new URL(String(value).trim())
    return ['http:', 'https:'].includes(url.protocol) && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)
      && !url.username && !url.password ? url.href : ''
  } catch {
    return ''
  }
}

export function conflictReviewDigest(session, report, row) {
  const text = [session?.last_output, report?.selection_summary, session?.context_summary]
    .map(value => String(value || '').replace(/<<<FLOWPILOT_TEST_PLAN>>>[\s\S]*?(?:<<<END_FLOWPILOT_TEST_PLAN>>>|$)/g, '').trim())
    .find(Boolean)
  const tests = report?.tests || []
  const result = report?.selection_source === 'rule_skip'
    ? report.skip_reason || report.selection_skip_reason || report.summary || '按规则跳过功能测试'
    : tests.length && tests.every(test => test.status === 'passed')
      ? tests.length + ' 项检查通过'
      : report?.summary || '请核对提交前验证记录'
  const conflicts = [
    ...(report?.conflicts || []),
    ...(row?.conflicts || []),
    ...(session?.conflicts || []),
    ...(session?.conflict_files || []),
  ].filter(value => typeof value === 'string' && value.trim())
  return {
    summary: text?.trim() || '',
    conflicts: [...new Set(conflicts)],
    tests, result,
  }
}

export function conflictStageLabel(value) {
  const report = value?.status === 'running' ? value.triage || value.report : null
  const automatic = value?.batch?.merge_mode === 'auto'
  if (automatic && waitingForCI(value) && value.batch.status !== 'failed') return '等待 GitHub 检查'
  if (automatic && (value?.lock?.phase === '验收合并' || value?.repo_lock_phase === '验收合并')) {
    return '正在自动合并 PR'
  }
  if (automatic && (value?.status === 'failed' || value?.batch?.status === 'failed')) {
    return '自动合并未完成'
  }
  const waiting = conflictWaitingLabel(value)
  if (waiting) return waiting
  if (value?.status === 'awaiting_acceptance' && value.batch?.merge_mode === 'auto') return '检查自动合并条件'
  if (value?.lock?.phase === '验收合并') return '验收合并'
  if (value?.lock?.phase === '推送') return '提交并推送'
  const tests = report?.tests || []
  if (tests.some(test => test.status === 'running' || test.comparison?.status === 'running')) {
    return '正在运行测试'
  }
  if (report?.status === 'testing') return '准备测试'
  if (report?.status === 'resolving') return '分析并解决冲突'
  return {
    draft: '等待执行',
    ready: '等待执行',
    queued: '排队等待',
    running: '处理冲突',
    processing: '处理冲突',
    awaiting_acceptance: '人工验收',
    waiting_acceptance: '人工验收',
    paused: '已暂停，等待恢复',
    failed: '失败待处理',
    skipped: '已跳过',
    completed: '本地处理完成',
    merged: '已合并',
    merged_cleaned: '已合并并清理',
    cancelled: '已取消',
    terminated: '已终止',
  }[value?.status] || conflictStatusLabel(value?.status)
}

export function conflictLockLabel(value) {
  const lock = value?.lock
  const phase = lock?.phase || value?.repo_lock_phase || ''
  if (lock?.lost || value?.lock_lost || value?.lock_status === 'lost'
    || (value?.repo_lock_oid && value?.repo_lock_held === 0)) {
    return `仓库锁已失联${phase ? ' · ' + phase : ''}`
  }
  if (lock || value?.repo_lock_oid || value?.repo_lock_held) {
    return `仓库锁使用中${phase ? ' · ' + phase : ''}`
  }
  return '未持有仓库锁'
}

const modes = {manual: '逐条人工验收', auto: '自动合并'}

export function conflictInstructionPulls(instruction, pulls) {
  const eligible = pulls.filter(pull => !pull.draft && pull.state === 'open'
    && pull.base?.ref === 'main' && pull.head?.sha)
  const numbers = [...new Set(Array.from(instruction.matchAll(/(?:pr\s*#?|#)\s*(\d+)/gi),
    match => Number(match[1])))]
  const remaining = instruction.replace(/(?:pr\s*#?|#)\s*\d+/gi, '')
  if (/\d/.test(remaining) || /排除|除了|跳过|不要合并|不合并|除外|仅限|except|exclude/i.test(instruction)) {
    throw new Error('请明确写出要处理的 PR 编号（如 #12、#15），或在列表中勾选。')
  }
  if (!numbers.length) {
    if (!/pr/i.test(instruction) || !/合并|合入|merge/i.test(instruction) || !/main/i.test(instruction)) {
      throw new Error('请指定 PR 编号，或输入“依次合并开放 PR 到 main，注意处理冲突”。')
    }
    if (!eligible.length) throw new Error('当前列表中没有目标为 main 的开放非草稿 PR。')
    return eligible.sort((left, right) => left.number - right.number)
  }
  return numbers.map(number => {
    const pull = eligible.find(item => item.number === number)
    if (!pull) throw new Error(`PR #${number} 不在可处理列表中，请核对编号、草稿状态和目标分支。`)
    return pull
  })
}
function displayRepoName(value) {
  const clean = String(value || '').trim().replace(/[\\/]+$/, '')
  if (!clean) return ''
  const parts = clean.split(/[\\/]/).filter(Boolean)
  return parts.length > 2 || clean.length > 28 ? (parts.at(-1) || clean) : clean
}
export function conflictPathHint(value) {
  const clean = String(value || '').trim().replace(/[\\/]+$/, '')
  if (!clean) return ''
  const parts = clean.split(/[\\/]/).filter(Boolean)
  return parts.length > 2 ? `…/${parts.slice(-2).join('/')}` : parts.join('/')
}
export function conflictWorktreeState(session) {
  if (!session) return {label: '未知', note: '等待工作树信息', tone: 'pending'}
  if (session.worktree_deleted) {
    return {label: '已清理', note: '分支与恢复引用已保留', tone: 'cleared'}
  }
  if (session.cleanup_state === 'blocked') {
    return {label: '清理受阻', note: session.cleanup_reason, tone: 'warning'}
  }
  if (!session.worktree_path) return {label: '待创建', note: '执行时按需创建', tone: 'pending'}
  if (session.worktree_exists === false) {
    return {label: '缺失', note: '执行时自动重建', tone: 'warning'}
  }
  return {label: '可用', note: '独立改动区', tone: 'ready'}
}
const actionNames = {pause: '暂停', resume: '恢复', retry: '重试', skip: '跳过', terminate: '终止批次'}
const actions = {
  processing: ['pause', 'terminate'],
  watching: ['pause', 'terminate'],
  waiting_acceptance: ['skip', 'terminate'],
  paused: ['resume', 'retry', 'skip', 'terminate'],
  failed: ['retry', 'skip', 'terminate'],
}

export function prHeadLabel(pull) {
  const head = pull?.head || {}
  const base = pull?.base || {}
  const repo = head.repo ? `${head.repo}:` : ''
  return `${repo}${head.ref || '未知分支'} → ${base.ref || 'main'}`
}

export function conflictPrDetailTarget(session) {
  if (!session) return null
  const delivery = Number(session.delivery_pr_number || 0)
  const number = delivery || Number(session.pr_number || 0)
  const url = delivery ? session.delivery_pr_url : session.pr_url
  if (!number || !url) return null
  return {number, repo: session.repo_root || ''}
}

export function conflictPrMergeReady(session, prDialog) {
  const target = conflictPrDetailTarget(session)
  if (!target || !prDialog || Number(prDialog.number) !== target.number) return false
  return conflictReviewable(session)
}

export function createConflictAgent(React, glass, Choice, request, githubRequest) {
  const h = React.createElement
  const {useEffect, useRef, useState} = React
  const {Button} = glass
  const ConflictChat = createConflictChat(React, glass)
  const ConflictTestTriage = createConflictTestTriage(React, Button)
  const GitHubPR = githubRequest
    ? createGitHubPR(React, glass, githubRequest, Choice)
    : null
  const ConfirmDialog = createConfirmDialog(React, glass)
  const useConfirmDialog = createConfirmController(
    typeof React.useCallback === 'function' ? React : {...React, useCallback: fn => fn},
    ConfirmDialog
  )
  const packSession = res => ({
    ...(res?.session || res || {}),
    batch_summary: res?.batch_summary ?? res?.session?.batch_summary ?? [],
    triage: res?.triage ?? res?.session?.triage ?? null,
    messages: res?.messages || res?.session?.messages || [],
    events: res?.events || res?.session?.events || [],
  })
  return function ConflictAgent({
    projectRepo = '',
    initialRequirementId, onConsumedRequirement, initialSessionId, onConsumedSession,
    onOpenKanban, sessionIndex: {sessions, refresh, problem: listError},
  }) {
    const [confirm, confirmDialog] = useConfirmDialog()
    const [panel, setPanel] = useState(null)
    const openPanel = panel ?? (sessions.length ? '' : 'pulls')
    const [config, setConfig] = useState({clis: [], providers: []})
    const [pulls, setPulls] = useState([])
    const pullRepo = projectRepo.trim()
    const currentRepo = useRef(pullRepo)
    const pullRequest = useRef(0)
    const [pullRepoLabel, setPullRepoLabel] = useState('')
    const [selectedPulls, setSelectedPulls] = useState([])
    const [pullError, setPullError] = useState('')
    const [pullBusy, setPullBusy] = useState(false)
    const [batchBusy, setBatchBusy] = useState(false)
    const [mergeMode, setMergeMode] = useState('manual')
    const [watchNewPrs, setWatchNewPrs] = useState(false)
    const [pending, setPending] = useState(null)
    const [pollError, setPollError] = useState('')
    const [selectedId, setSelectedId] = useState('')
    const [showArchived, setShowArchived] = useState(false)
    const configCollapse = useJellyCollapse(React, openPanel === 'config')
    const pullsCollapse = useJellyCollapse(React, openPanel === 'pulls')
    const archivedCollapse = useJellyCollapse(React, showArchived)
    const [detail, setDetail] = useState(null)
    const [prDialog, setPrDialog] = useState(null)
    const [prStatus, setPrStatus] = useState(null)
    const prLoad = useRef(0)
    const selection = useRef(0)
    const loading = useRef(null)
    const detailPane = useRef(null)
    const revealResult = useRef(false)
    const [error, setError] = useState('')
    const [notice, setNotice] = useState('')
    const [cli, setCli] = useState('')
    const [provider, setProvider] = useState('')
    const [model, setModel] = useState('')
    const [effort, setEffort] = useState('')
    const [manual, setManual] = useState(false)
    const [refreshing, setRefreshing] = useState(false)
    const [baseUrl, setBaseUrl] = useState('')
    const [apiKey, setApiKey] = useState('')
    const [clearKey, setClearKey] = useState(false)
    const [autoTest, setAutoTest] = useState(true)
    const [autoPush, setAutoPush] = useState(true)
    const [autoCleanup, setAutoCleanup] = useState(false)
    const [batchCleanup, setBatchCleanup] = useState(null)
    const cleanupEnabled = batchCleanup ?? Boolean(autoCleanup || watchNewPrs)
    const [drafts, setDrafts] = useState({})
    const [batchInstruction, setBatchInstruction] = useState('')
    const [busy, setBusy] = useState(false)
    const [stopping, setStopping] = useState(false)
    const [merging, setMerging] = useState(false)
    const [launching, setLaunching] = useState(false)
    const [launchState, setLaunchState] = useState(null)
    const [sessionMaintenance, setSessionMaintenance] = useState(null)
    const [lockBusy, setLockBusy] = useState(false)
    const [actor, setActor] = useState('')
    const [reason, setReason] = useState('')
    const [followupBusy, setFollowupBusy] = useState(false)
    const currentCli = config.clis?.find(item => item.id === cli) || config.clis?.[0]
    const currentProvider = config.providers?.find(item => item.id === provider) || config.providers?.[0]

    const load = async (id, reveal = false, followBatch = false) => {
      const version = ++selection.current
      loading.current = version
      setPollError('')
      setError('')
      try {
        const value = packSession(await request(
          `/conflict-agents/sessions/${encodeURIComponent(id)}`
        ))
        if (version !== selection.current) return
        const next = value.batch?.current_session_id
        if (followBatch && next && next !== value.id) return load(next, reveal)
        revealResult.current = reveal
        setDetail(value)
        setSelectedId(value.id)
        setPanel('')
        setActor('')
        setReason('')
      } catch (problem) {
        if (version === selection.current) setError(problem.message)
      } finally {
        if (loading.current === version) loading.current = null
      }
    }
    const createFollowup = async fingerprint => {
      const id = detail.id
      setFollowupBusy(true)
      setError('')
      try {
        await request(`/conflict-agents/sessions/${encodeURIComponent(id)}/failures/${encodeURIComponent(fingerprint)}/followup`, {
          method: 'POST',
        })
        const fresh = packSession(await request(`/conflict-agents/sessions/${encodeURIComponent(id)}`))
        setDetail(current => current?.id === id ? fresh : current)
      } catch (err) {
        setError(err.message)
      } finally {
        setFollowupBusy(false)
      }
    }
    useEffect(() => {
      currentRepo.current = pullRepo
      setPulls([])
      setPullRepoLabel('')
      setSelectedPulls([])
      setBatchInstruction('')
      setBatchCleanup(null)
      setMergeMode('manual')
      setWatchNewPrs(false)
      setPullError('')
      setPullBusy(false)
      return () => {
        currentRepo.current = ''
        pullRequest.current++
      }
    }, [pullRepo])

    const refreshPulls = async () => {
      if (!pullRepo || currentRepo.current !== pullRepo) return
      const version = ++pullRequest.current
      setPullBusy(true)
      setPullError('')
      try {
        const data = await request(`/conflict-agents/pulls?repo=${encodeURIComponent(pullRepo)}`)
        if (version !== pullRequest.current) return
        setPulls(data.pulls || [])
        setPullRepoLabel(data.repository?.full_name || data.repo || '')
        setSelectedPulls(ids => ids.filter(id => (data.pulls || []).some(pull => pull.number === id)))
        return data
      } catch (problem) {
        if (version === pullRequest.current) setPullError(problem.message)
      } finally {
        if (version === pullRequest.current) setPullBusy(false)
      }
    }
    const reloadModels = async () => {
      setRefreshing(true)
      try {
        const next = await request('/conflict-agents/config')
        setConfig(prev => ({...prev, clis: next.clis}))
        setNotice('模型列表已刷新')
        setTimeout(() => setNotice(''), 2500)
        setError('')
      } catch (problem) {
        setError(problem.message)
      } finally {
        setRefreshing(false)
      }
    }

    useEffect(() => {
      request('/conflict-agents/config').then(c => {
        const cfg = c.config || {}
        setConfig(c)
        setCli(cfg.cli_id || c.clis?.[0]?.id || '')
        setProvider(cfg.provider_id || (cfg.provider_mode === 'official' ? 'official' : 'custom'))
        setModel(cfg.model || '')
        setEffort(cfg.reasoning_effort || '')
        setBaseUrl(cfg.api_base_url || '')
        setAutoTest(cfg.auto_test ?? true)
        setAutoPush(cfg.auto_commit_push ?? true)
        setAutoCleanup(cfg.auto_cleanup_worktree ?? false)
      }).catch(problem => setError(problem.message))
    }, [])

    useEffect(() => {
      if (!initialRequirementId) return
      let live = true
      const version = ++selection.current
      request(
        `/conflict-agents/from-requirement/${encodeURIComponent(initialRequirementId)}`,
        {method: 'POST', body: '{}'}
      ).then(async value => {
        if (!live || version !== selection.current) return
        const session = packSession(value)
        setSelectedId(session.id)
        setDetail(session)
        await refresh()
        onConsumedRequirement?.()
      }).catch(problem => live && setError(problem.message))
      return () => { live = false }
    }, [initialRequirementId])

    useEffect(() => {
      if (initialSessionId) load(initialSessionId, true).then(onConsumedSession)
    }, [initialSessionId])

    useEffect(() => {
      if (!revealResult.current) return
      revealResult.current = false
      detailPane.current?.focus({preventScroll: true})
      detailPane.current?.scrollIntoView({block: 'start'})
    }, [detail])

    const executing = running(detail?.status)
    const batch = detail?.batch
    const listed = sessions.find(item => item.id === selectedId)
    const processing = batch?.status === 'processing'
    const watching = conflictLive(detail) || conflictLive(listed)
    useEffect(() => {
      if (!selectedId || !watching || batchBusy || merging || busy) return
      let live = true
      let timer
      let delay = executing || processing ? 1500 : 3000
      const poll = async () => {
        if (loading.current === selection.current) {
          timer = setTimeout(poll, 1500)
          return
        }
        const version = selection.current
        try {
          let value = packSession(await request(
            `/conflict-agents/sessions/${encodeURIComponent(selectedId)}`
          ))
          if (!live) return
          const next = value.batch?.current_session_id
          if (version === selection.current && next && next !== selectedId
            && batch?.current_session_id === selectedId) {
            value = packSession(await request(`/conflict-agents/sessions/${encodeURIComponent(next)}`))
          }
          if (live && version === selection.current) {
            setPollError('')
            if (value.id !== selectedId) {
              selection.current++
              setSelectedId(value.id)
              setActor('')
              setReason('')
            }
            setDetail(value)
            delay = running(value.status) || value.batch?.status === 'processing' ? 1500 : 3000
            const done = !conflictLive(value)
            if (done || value.id !== selectedId) {
              await refresh()
              if (value.batch && pulls.length) await refreshPulls()
              return
            }
          }
        } catch (problem) {
          if (live && version === selection.current) setPollError(problem.message)
        }
        if (live) timer = setTimeout(poll, delay)
      }
      poll()
      return () => { live = false; clearTimeout(timer) }
    }, [selectedId, watching, processing, batch?.current_session_id, batchBusy, merging, busy])

    const save = async (showNotice = true) => {
      setError('')
      const body = {
        cli_id: cli,
        provider_mode: currentProvider?.mode || currentProvider?.provider_mode || 'official',
        provider_id: provider,
        model,
        reasoning_effort: effort,
        api_base_url: baseUrl,
        clear_api_key: clearKey,
        auto_test: autoTest,
        auto_commit_push: autoPush,
        auto_cleanup_worktree: autoCleanup,
        auto_merge_pr: false,
      }
      if (apiKey) body.api_key = apiKey
      const res = await request('/conflict-agents/config', {
        method: 'PUT',
        body: JSON.stringify(body),
      })
      setConfig(prev => ({...prev, ...res, config: res.config || prev.config}))
      setApiKey('')
      setClearKey(false)
      if (showNotice) {
        setNotice('配置已保存')
        setTimeout(() => setNotice(''), 2500)
      }
      return res
    }
    const saveClick = async () => {
      try {
        await save()
      } catch (problem) {
        setError(problem.message)
      }
    }
    const togglePull = (number, checked) => {
      setSelectedPulls(ids => checked
        ? [...new Set([...ids, number])]
        : ids.filter(id => id !== number))
    }
    const startBatch = async () => {
      const instruction = batchInstruction.trim()
      const fromInstruction = !selectedPulls.length && !!instruction
      if (!pullRepo || currentRepo.current !== pullRepo
        || (!selectedPulls.length && !watchNewPrs && !fromInstruction) || batchBusy || pullBusy) return
      if (!autoTest || !autoPush) {
        setError('批量处理前请开启自动测试与自动提交推送。')
        return
      }
      const version = selection.current
      setBatchBusy(true)
      setError('')
      try {
        let ordered = [...selectedPulls]
        let expectedHeads
        if (fromInstruction) {
          const data = await refreshPulls()
          if (!data || currentRepo.current !== pullRepo) return
          const planned = conflictInstructionPulls(instruction, data.pulls || [])
          ordered = planned.map(pull => pull.number)
          expectedHeads = Object.fromEntries(planned.map(pull => [pull.number, pull.head.sha]))
          const scope = ordered.map(number => '#' + number).join(' → ')
          if (!await confirm({
            title: `${modes[mergeMode]} · ${planned.length} 条 PR`,
            message: `${data.repository?.full_name || pullRepo} → main\n${scope}\n`
              + '将按顺序处理冲突、验证并按需提交推送。'
              + (mergeMode === 'auto' ? '满足条件时自动合并。' : '每条都等你验收后再合并。')
              + (cleanupEnabled ? '合并、跳过或终止后清理空闲 PR 工作树。' : '保留 PR 工作树。')
              + (watchNewPrs ? '持续发现后续 PR 已开启。' : ''),
            confirmLabel: mergeMode === 'auto' ? '确认自动合并' : '开始逐条处理',
          }) || currentRepo.current !== pullRepo || selection.current !== version) return
        }
        await save(false)
        if (currentRepo.current !== pullRepo) return
        const result = await request('/conflict-agents/batches', {
          method: 'POST',
          body: JSON.stringify({
            repo: pullRepo,
            pr_numbers: ordered,
            merge_mode: mergeMode,
            instruction,
            expected_heads: expectedHeads,
            auto_cleanup_worktree: cleanupEnabled,
            cli_id: cli,
            provider_mode: currentProvider?.mode || currentProvider?.provider_mode || 'official',
            provider_id: provider,
            model,
            reasoning_effort: effort,
            watch_new_prs: watchNewPrs,
            parallel_prepare: true,
          }),
        })
        if (currentRepo.current !== pullRepo) return refresh()
        setSelectedPulls([])
        setBatchInstruction('')
        setBatchCleanup(null)
        setMergeMode('manual')
        setWatchNewPrs(false)
        setNotice(`已创建 ${ordered.length} 条冲突处理会话 · ${modes[mergeMode]}`
          + (watchNewPrs ? ' · 持续发现后续 PR' : ''))
        setTimeout(() => setNotice(''), 5000)
        const first = result.session_id || result.batch?.current_session_id || result.sessions?.[0]?.id
        if (first && version === selection.current) await load(first, false, true)
        await Promise.all([refresh(), refreshPulls()])
      } catch (problem) {
        setError(problem.message)
      } finally {
        setBatchBusy(false)
      }
    }
    const appendSelectedToBatch = async () => {
      const target = detail?.batch
      if (!target || target.status === 'terminated' || !selectedPulls.length || batchBusy) return
      const selected = selectedPulls
        .map(number => pulls.find(pull => pull.number === number))
        .filter(Boolean)
      const expectedHeads = selected.every(pull => pull.head?.sha)
        ? Object.fromEntries(selected
          .map(pull => [pull.number, pull.head.sha]))
        : undefined
      setBatchBusy(true)
      setError('')
      try {
        const result = await request(`/conflict-agents/batches/${encodeURIComponent(target.id)}/pulls`, {
          method: 'POST',
          body: JSON.stringify({
            pr_numbers: [...selectedPulls],
            expected_heads: expectedHeads,
          }),
        })
        const added = result.added?.length || 0
        const existing = selectedPulls.length - added
        setSelectedPulls([])
        setNotice(added
          ? `已将 ${added} 条 PR 加入当前批次${existing ? `，${existing} 条原本就在批次中` : ''}`
          : '所选 PR 已全部在当前批次中')
        setTimeout(() => setNotice(''), 5000)
        const nextId = result.session_id || result.batch?.current_session_id || target.current_session_id || selectedId
        if (nextId) await load(nextId, false, true)
        await Promise.all([refresh(), refreshPulls()])
      } catch (problem) {
        setError(problem.message)
      } finally {
        setBatchBusy(false)
      }
    }
    const control = async action => {
      if (batchBusy || merging || !actions[batch.status]?.includes(action)) return
      if (action === 'terminate' && !await confirm({
        title: '终止整个批次',
        message: '终止整个批次？' + (batch.auto_cleanup_worktree
          ? '将清理空闲的 PR 工作树。仅撤销与验证快照完全一致的未完成合并，保留分支和恢复引用。'
          : '保留工作树，之后可单独清理。'),
        confirmLabel: '终止批次',
        cancelLabel: '取消',
        danger: true,
      })) return
      if (action === 'skip' && !await confirm({
        title: '跳过当前 PR',
        message: `跳过当前 PR #${detail.pr_number} 并继续批次？`
          + (batch.auto_cleanup_worktree ? '将尝试清理该 PR 的干净工作树，保留分支和提交。' : ''),
        confirmLabel: '跳过',
        cancelLabel: '取消',
      })) return
      const version = ++selection.current
      setBatchBusy(true)
      setError('')
      try {
        const result = await request(`/conflict-agents/batches/${encodeURIComponent(batch.id)}/${action}`,
          {method: 'POST', body: '{}'})
        setPending(processing && result.batch.status === 'processing' ? {id: batch.id, action} : null)
        if (version === selection.current) {
          setDetail(prev => ({...prev, batch: result.batch}))
          await load(result.session_id || result.batch.current_session_id || detail.id, false, true)
        }
        await Promise.all([refresh(), refreshPulls()])
      } catch (problem) {
        if (version === selection.current) setError(problem.message)
      } finally {
        setBatchBusy(false)
      }
    }
    const run = async () => {
      const id = detail.id
      const instruction = (drafts[id] || '').trim()
      if (busy || merging || (running(detail.status) && !instruction)) return
      const version = selection.current
      setBusy(true)
      setLaunchState(null)
      setError('')
      try {
        const result = await request(`/conflict-agents/sessions/${encodeURIComponent(id)}/run`, {
          method: 'POST',
          body: JSON.stringify({
            cli_id: cli,
            provider_mode: currentProvider?.mode || 'official',
            provider_id: provider,
            model,
            reasoning_effort: effort,
            instruction,
          }),
        })
        setDrafts(prev => ({...prev, [id]: ''}))
        if (version === selection.current) {
          setDetail(prev => prev?.id === id ? {
            ...prev,
            status: result.status || prev.status,
            events: result.events || prev.events,
            pending_messages: result.pending_messages || prev.pending_messages || [],
          } : prev)
          if (result.followup) {
            setNotice('补充消息已提交，将在当前步骤的安全点生效')
            setTimeout(() => setNotice(''), 3500)
          }
        }
        await refresh()
      } catch (problem) {
        setError(problem.message)
      } finally {
        setBusy(false)
      }
    }
    const launchCandidate = async () => {
      if (!detail || launching || busy || merging || running(detail.status)) return
      const id = detail.id
      const version = selection.current
      setLaunching(true)
      setError('')
      try {
        const value = await request(
          `/conflict-agents/sessions/${encodeURIComponent(id)}/launch`,
          {method: 'POST', body: '{}'},
        )
        const url = conflictCandidateUrl(value?.url)
        const message = value?.message || '候选版本已启动'
        if (version === selection.current) {
          setLaunchState({sessionId: id, message, url})
        }
        setNotice(message)
        setTimeout(() => setNotice(''), 5000)
        if (url && typeof window !== 'undefined' && typeof window.open === 'function') {
          window.open(url, '_blank', 'noopener,noreferrer')
        }
      } catch (problem) {
        setError(problem.message)
      } finally {
        setLaunching(false)
      }
    }
    const lock = detail?.lock
    const lockRequest = async action => {
      const id = detail.id
      const version = selection.current
      const url = `/conflict-agents/sessions/${encodeURIComponent(id)}/lock`
      const title = action === 'release' ? '手动释放' : '接管并重新处理'
      if (action && !await confirm({
        title,
        message: `确认${title} PR #${lock.pr || '?'} 的仓库锁？旧执行将失效。\n操作者：${actor}\n原因：${reason}`,
        confirmLabel: title,
        cancelLabel: '取消',
        danger: true,
      })) return
      setLockBusy(true)
      setError('')
      try {
        if (action) {
          await request(`${url}/${action}`, {
            method: 'POST',
            body: JSON.stringify({oid: lock.oid, actor: actor.trim(), reason: reason.trim(), confirm: true}),
          })
          setReason('')
          if (version === selection.current) await load(id)
          await refresh()
        } else {
          const value = await request(url)
          setDetail(prev => prev?.id === id ? {...prev, lock: value.lock} : prev)
        }
      } catch (problem) {
        setError(problem.message)
      } finally {
        setLockBusy(false)
      }
    }
    const cancel = async () => {
      const version = selection.current
      setStopping(true)
      setError('')
      try {
        await request(`/conflict-agents/sessions/${encodeURIComponent(detail.id)}/cancel`, {
          method: 'POST', body: '{}',
        })
        if (version === selection.current) await load(detail.id)
        await Promise.all([refresh(), refreshPulls()])
      } catch (problem) {
        setError(problem.message)
      } finally {
        setStopping(false)
      }
    }
    const complete = async force => {
      if (sessionMaintenance) return
      const version = selection.current
      setSessionMaintenance({id: detail.id, action: 'cleanup'})
      setError('')
      try {
        await request(
          `/conflict-agents/sessions/${encodeURIComponent(detail.id)}/complete`,
          {method: 'POST', body: JSON.stringify({force})}
        )
        if (version === selection.current) await load(detail.id)
        await refresh()
      } catch (problem) {
        setError(problem.message)
      } finally {
        setSessionMaintenance(null)
      }
    }
    const cleanWorktree = async () => {
      if (!detail?.worktree_path || !canComplete || sessionMaintenance) return
      if (!await confirm({
        title: '核对并清理工作树',
        message: '确认清理工作树 ' + detail.worktree_path
          + '？分支和提交将保留。未完成的合并仅在与验证快照完全一致时撤销。',
        confirmLabel: '核对并清理',
        cancelLabel: '取消',
        danger: true,
      })) return
      await complete(false)
    }
    const archive = async restore => {
      if (!detail || running(detail.status) || sessionMaintenance) return
      const id = detail.id
      const version = selection.current
      setSessionMaintenance({id, action: restore ? 'restore' : 'archive'})
      setError('')
      try {
        const action = restore ? 'restore' : 'archive'
        const value = await request(
          `/conflict-agents/sessions/${encodeURIComponent(id)}/${action}`,
          {method: 'POST', body: '{}'},
        )
        if (version === selection.current) setDetail(prev => ({...prev, ...value.session}))
        setNotice(restore ? '对话已恢复' : '对话已归档')
        setTimeout(() => setNotice(''), 3500)
        Promise.resolve(refresh()).catch(problem => setError(problem.message))
      } catch (problem) {
        setError(problem.message)
      } finally {
        setSessionMaintenance(current => current?.id === id ? null : current)
      }
    }
    const deleteConversation = async forceRelease => {
      if (!detail || running(detail.status) || sessionMaintenance) return
      const id = detail.id
      const version = selection.current
      const remove = force => request(
        `/conflict-agents/sessions/${encodeURIComponent(id)}${force ? '?force_release_lock=true' : ''}`,
        {method: 'DELETE'},
      )
      setSessionMaintenance({id, action: 'delete'})
      setError('')
      try {
        try {
          await remove(forceRelease)
        } catch (problem) {
          if (forceRelease || !String(problem.message).includes('仓库锁')
            || !await confirm({
              title: '强制释放仓库锁',
              message: '此会话仍持有远端仓库锁。强制释放锁并删除对话？',
              confirmLabel: '强制释放并删除',
              cancelLabel: '取消',
              danger: true,
            })) {
            throw problem
          }
          await remove(true)
        }
        if (version === selection.current) {
          selection.current++
          setDetail(null)
          setSelectedId('')
        }
        setNotice('对话已删除')
        setTimeout(() => setNotice(''), 3500)
        Promise.all([refresh(), refreshPulls()]).catch(problem => setError(problem.message))
      } catch (problem) {
        setError(problem.message)
      } finally {
        setSessionMaintenance(current => current?.id === id ? null : current)
      }
    }
    const accept = async () => {
      if (!detail || merging || running(detail.status)) return
      const version = selection.current
      const delivery = detail.delivery_pr_number && detail.delivery_pr_number !== detail.pr_number
        ? `交付 PR #${detail.delivery_pr_number}` : `PR #${detail.pr_number || ''}`
      const message = `人工验收已通过吗？确认将${delivery} 合并到远端 ${detail.base_branch || 'main'}。`
      if (!await confirm({
        title: '确认合并 PR',
        message,
        confirmLabel: '确认合并',
        cancelLabel: '取消',
      })) return
      setMerging(true)
      setError('')
      try {
        const value = await request(
          `/conflict-agents/sessions/${encodeURIComponent(detail.id)}/accept`,
          {method: 'POST', body: JSON.stringify({method: 'merge'})}
        )
        if (version === selection.current) setDetail(packSession(value))
        setNotice(
          `PR #${value.merge?.number || detail.pr_number || ''} 已合并到远端主分支`
          + (value.next_session ? '，下一条冲突处理已开始。'
            : value.next_error ? `；下一条未启动：${value.next_error}` : '')
        )
        setTimeout(() => setNotice(''), 5000)
        if (version === selection.current && value.next_session?.id) await load(value.next_session.id, false, true)
        await Promise.all([refresh(), refreshPulls()])
      } catch (problem) {
        if (version === selection.current) await load(detail.id)
        setError(problem.message)
      } finally {
        setMerging(false)
      }
    }
    const fetchPrStatus = async repo => {
      const query = repo ? `?repo=${encodeURIComponent(repo)}` : ''
      try {
        return await githubRequest(`/github/status${query}`)
      } catch (problem) {
        return {
          configured: false, connected: false, needs_reconnect: false,
          account: null, repository: null, origin_repository: null,
          upstream_repository: null, fork: null, upstream_url: '',
          upstream_required: false, proxy_enabled: false,
          repository_error: problem?.message || String(problem),
          storage: 'windows-dpapi',
        }
      }
    }
    const openPrDetail = (number, repo = '') => {
      if (!GitHubPR || !number) return
      const version = ++prLoad.current
      const target = Number(number)
      setPrStatus(null)
      setPrDialog({number: target, repo: String(repo || '')})
      fetchPrStatus(repo).then(status => {
        if (version === prLoad.current) setPrStatus(status)
      })
    }
    const refreshPrStatus = async repo => {
      const status = await fetchPrStatus(repo)
      setPrStatus(status)
      return status
    }
    const mergeFromPrDetail = async ({method}) => {
      if (!detail?.id) throw new Error('当前没有可验收合并的冲突会话。')
      const version = selection.current
      const value = await request(
        `/conflict-agents/sessions/${encodeURIComponent(detail.id)}/accept`,
        {method: 'POST', body: JSON.stringify({method})}
      )
      if (version === selection.current && value.session) {
        setDetail(packSession(value))
        const mergedNumber = value.merge?.number || detail.delivery_pr_number || detail.pr_number || ''
        setNotice(
          `PR #${mergedNumber} 已合并到远端主分支`
          + (value.next_session ? '，下一条冲突处理已开始。'
            : value.next_error ? `；下一条未启动：${value.next_error}` : '')
        )
        setTimeout(() => setNotice(''), 5000)
      }
      await Promise.all([refresh?.(), refreshPulls?.()])
      if (version === selection.current && value.next_session?.id) {
        await load(value.next_session.id, false, true)
      }
      return value.merge || {message: 'Pull Request 已合并。', local_sync: {message: ''}}
    }
    const handlePrChanged = change => {
      if (change?.number && prDialog?.number === change.number) {
        if (change.type === 'state') {
          setDetail(previous => previous ? {...previous, pr_state: change.state} : previous)
        } else if (change.type === 'edit') {
          setDetail(previous => previous ? {
            ...previous, pr_title: change.title, pr_body: change.body,
          } : previous)
        }
      }
      refresh?.()
    }

    const options = rows => (rows || []).map(item => ({value: item.id, label: item.name}))
    const changeCli = value => {
      const next = config.clis.find(item => item.id === value)
      setCli(value)
      setManual(false)
      if (value === 'flowpilot-deepseek') {
        setProvider('official')
        setModel('deepseek-v4.1-flash')
      } else if (!next?.models?.includes(model)) setModel('')
      if (!next?.reasoning_efforts?.includes(effort)) setEffort('')
    }
    const models = [...new Set([...(currentCli?.models || []), model].filter(Boolean))]
    const field = (label, items, value, onValueChange) => h(
      'label', null, label,
      h(Choice, {items, value, onValueChange, 'aria-label': label})
    )
    const modelField = manual
      ? h('label', null, '模型', h('div', {className: 'ca-manual'},
          h('input', {
            autoFocus: true, 'aria-label': '模型名称', value: model,
            onChange: event => setModel(event.target.value),
            placeholder: '留空继承本机 CLI',
          }),
          h('button', {type: 'button', onClick: () => setManual(false)}, '返回列表')))
      : field('模型', [
          {value: '', label: '默认（继承本机 CLI）'},
          ...models.map(value => ({value, label: value})),
          {value: null, label: '手动输入模型名…'},
        ], model, value => value === null ? setManual(true) : setModel(value))
    const canAccept = detail && conflictReviewable(detail)
    const pendingReview = conflictReviewQueue(sessions).find(item => item.id !== selectedId
      && (!pullRepo || !item.repo_root || item.repo_root === pullRepo))
    const prTarget = conflictPrDetailTarget(detail)
    const prDialogMatchesSession = Boolean(
      prDialog && prTarget && prDialog.number === prTarget.number
    )
    const prMergeEnabled = conflictPrMergeReady(detail, prDialog)
    const prMergeDisabledReason = prMergeEnabled
      ? ''
      : prDialogMatchesSession
        ? '请先完成当前冲突处理、测试和推送，再从冲突会话中验收合并。'
        : '请从对应的冲突处理会话完成测试和推送后，再验收合并。'
    const canComplete = detail?.worktree_path && !running(detail.status) && !detail.worktree_deleted
      && (detail.source_kind !== 'github_pr'
        || detail.pr_state === 'merged' || detail.status === 'skipped' || batch?.status === 'terminated')
    const other = batch?.current_session_id && batch.current_session_id !== selectedId
    const batchBlocked = batch && (other || !['waiting_acceptance', 'failed'].includes(batch.status))
    const sessionPending = sessionMaintenance && sessionMaintenance.id === detail?.id
      ? sessionMaintenance.action : ''
    const protectedSession = executing || batchBusy || merging || launching || !!sessionPending
      || !!actions[batch?.status]
    const pendingAction = processing && pending && pending.id === batch.id && pending.action
    const settling = executing && !other && ['paused', 'terminated'].includes(batch?.status)
    useEffect(() => {
      if (pending && !processing && pending.id === batch?.id) setPending(null)
    }, [processing, batch?.id, pending])
    const needsHelp = ['paused', 'failed'].includes(batch?.status)
    const currentRow = detail?.batch_summary.find(row => row.pr_number === detail.pr_number)
    const reviewDigest = conflictReviewDigest(detail, detail?.triage, currentRow)
    const currentLaunch = launchState?.sessionId === detail?.id ? launchState : null
    const candidateUrl = conflictCandidateUrl(currentLaunch?.url)
    const reviewBusy = busy || merging || batchBusy || launching || running(detail?.status)
    const diagnostic = batch?.last_error || (!other && (detail?.last_error || currentRow?.last_error))
    const activeBatch = sessions.find(item =>
      pullRepo && item.repo_root === pullRepo && item.batch && actions[item.batch.status] && item.batch.current_session_id === item.id
    )
    const issue = sessions.find(item => !item.archived && item.batch && item.batch.id !== batch?.id
      && item.batch.current_session_id === item.id && ['failed', 'paused'].includes(item.batch.status))
    const prWorktree = conflictWorktreeState(detail)
    const integration = detail?.integration
    const integrationPath = String(integration?.worktree_path || '')
    const integrationHead = String(integration?.head_sha || '').slice(0, 12)

    return h('section', {className: 'ca-root'},
      h('header', {className: 'ca-heading'},
        h('div', {className: 'ca-heading-copy'},
          h('h1', null, '冲突合并 Agent'),
          h('p', null, '逐条处理 PR 冲突，验证后人工验收或自动合并到 main。')),
        h('div', {className: 'ca-actions'},
          pendingReview && h(Button, {
            type: 'button', size: 'sm', variant: 'filled', onClick: () => load(pendingReview.id, true),
          }, '验收 PR #' + (pendingReview.delivery_pr_number || pendingReview.pr_number)),
          [['config', '执行器配置'], ['pulls', '远端 PR']].map(([id, label]) =>
            h(Button, {key: id, type: 'button', size: 'sm',
              className: 'ca-panel-toggle' + (openPanel === id ? ' active' : ''),
              'aria-expanded': openPanel === id,
              onClick: () => setPanel(openPanel === id ? '' : id)},
            label)))),
      prDialog && GitHubPR && h(GitHubPR, {
        repo: prDialog.repo,
        status: prStatus,
        open: true,
        initialView: 'detail',
        initialNumber: prDialog.number,
        mergeHandler: prMergeEnabled ? mergeFromPrDetail : undefined,
        mergeDisabledReason: prMergeDisabledReason,
        onOpenChange: open => {
          if (open) return
          prLoad.current++
          setPrDialog(null)
          setPrStatus(null)
        },
        onStatusRefresh: () => refreshPrStatus(prDialog.repo),
        onChanged: handlePrChanged,
        onNotify: message => setNotice(message),
      }),
      notice && h('p', {className: 'ca-notice', role: 'status'}, notice),
      issue && h('div', {className: 'ca-error', role: 'alert'},
        `PR #${issue.pr_number} · ${conflictBatchStatusLabel(issue.batch.status, issue.batch, issue)} · `,
        issue.batch.last_error || issue.last_error || conflictStatusLabel(issue.batch.status),
        h(Button, {type: 'button', size: 'sm', onClick: () => load(issue.id)}, '查看当前 PR')),
      error && h('p', {className: 'ca-error', role: 'alert'}, error),
      pollError && h('p', {className: 'ca-error', role: 'alert'}, '刷新失败，正在重试 · ', pollError),
      listError && h('p', {className: 'ca-error', role: 'alert'}, listError,
        ' ', h(Button, {type: 'button', size: 'sm', onClick: refresh}, '重试刷新会话')),
      configCollapse.present && h('div', {
        ref: configCollapse.ref,
        className: 'fp-jelly-collapse',
        style: configCollapse.exiting ? {pointerEvents: 'none'} : undefined,
      },
        h('div', {className: 'ca-config'},
        h('div', {className: 'ca-config-grid'},
          field('本地 CLI', options(config.clis), cli, changeCli),
          field('供应商', options(config.providers.map(item => cli === 'flowpilot-deepseek' && item.id === 'official'
            ? {...item, name:'百炼 · 使用已绑定密钥'} : item)), provider, setProvider),
          modelField,
          field('思考强度', [
            {value: '', label: '默认'},
            ...(currentCli?.reasoning_efforts || []).map(value => ({value, label: value})),
          ], effort, setEffort)),
        (currentProvider?.mode === 'third_party' || currentProvider?.provider_mode === 'third_party')
          && h('div', {className: 'ca-credentials'},
            h('input', {
              placeholder: 'Base URL', value: baseUrl,
              onChange: event => setBaseUrl(event.target.value),
            }),
            h('input', {
              type: 'password', placeholder: config.config?.api_key_hint || '留空保持不变',
              value: apiKey, onChange: event => setApiKey(event.target.value),
            }),
            h('button', {type: 'button', onClick: () => setClearKey(true)}, '清空 API Key')),
        h('div', {className: 'ca-config-foot'},
          h('div', {className: 'ca-checks'}, [
            ['自动选测改动文件', autoTest, setAutoTest],
            ['通过后自动提交并推送', autoPush, setAutoPush],
            ['自动清理已合并工作树', autoCleanup, setAutoCleanup],
          ].map(([label, value, set]) => h('label', {key: label},
            h('input', {
              type: 'checkbox', checked: value,
              onChange: event => set(event.target.checked),
            }), label))),
          h('div', {className: 'ca-save'},
            h(Button, {type: 'button', size: 'sm', variant: 'filled', onClick: saveClick}, '保存配置'),
            h(Button, {type: 'button', size: 'sm', onClick: reloadModels, disabled: refreshing || !cli},
              refreshing ? '正在读取…' : '刷新 CLI 模型'))))),
      pullsCollapse.present && h('div', {
        ref: pullsCollapse.ref,
        className: 'fp-jelly-collapse',
        style: pullsCollapse.exiting ? {pointerEvents: 'none'} : undefined,
      },
        h('section', {className: 'ca-pulls'},
        h('div', {className: 'ca-pulls-head'},
          h('div', null,
            h('strong', null, '远端开放 PR'),
            h('p', {className: 'ca-pull-repo', title: pullRepo}, pullRepo
              ? `当前项目：${displayRepoName(pullRepo)}${pullRepoLabel ? ' · ' + pullRepoLabel : ''}`
              : '请先在侧栏的「项目设置」中选择 Git 仓库。')),
          h('div', {className: 'ca-pulls-tools'},
            h(Button, {
              type: 'button', size: 'sm', onClick: refreshPulls, disabled: !pullRepo || pullBusy,
            }, pullBusy ? '同步中…' : '同步远端开放 PR'))),
        pullError && h('p', {className: 'ca-error', role: 'alert'}, pullError),
        pulls.length > 0
          ? h('div', {className: 'ca-pull-list'}, pulls.map(pull =>
              h('div', {
                key: pull.number,
                className: `ca-pull-row${selectedPulls.includes(pull.number) ? ' selected' : ''}`,
              },
              h('label', {className: 'ca-pull-select'},
                h('input', {
                  type: 'checkbox',
                  checked: selectedPulls.includes(pull.number),
                  onChange: event => togglePull(pull.number, event.target.checked),
                }),
                h('span', {className: 'ca-pull-main'},
                  h('strong', null, `PR #${pull.number} · ${pull.title || ''}`),
                  h('small', null, prHeadLabel(pull)),
                  pull.conflict_session?.worktree_path && h('small', {
                    className: 'ca-pull-worktree',
                    title: pull.conflict_session.worktree_path,
                  }, 'PR 工作树 · ', conflictPathHint(pull.conflict_session.worktree_path),
                  pull.conflict_session.cleanup_state === 'deleted' ? ' · 已清理' : ''))),
              h('span', {className: 'ca-pull-actions'},
                h('span', {
                  className: 'ca-pull-badge'
                    + (pull.mergeable_state === 'dirty' ? ' conflict' : ''),
                }, pull.conflict_session
                  ? conflictBatchStatusLabel(
                    pull.conflict_session.lifecycle_state || pull.conflict_session.status,
                    sessions.find(item => item.id === pull.conflict_session.id)?.batch
                      || (pull.conflict_session.batch_id === batch?.id ? batch : null),
                    sessions.find(item => item.id === pull.conflict_session.id))
                  : pull.mergeable_state === 'dirty' ? '有冲突' : '开放'),
                h(Button, {
                  type: 'button', size: 'sm',
                  disabled: !GitHubPR,
                  onClick: () => openPrDetail(pull.number, pullRepo.trim()),
                }, '查看详情')))))
          : pullRepo && h('p', {className: 'ca-pull-empty'}, '点击“同步远端开放 PR”读取列表。'),
        h('div', {className: 'ca-batch-bar'},
          h('div', {className: 'ca-mode', role: 'radiogroup', 'aria-label': '合并模式'},
            Object.entries(modes).map(([value, label]) => h('label', {key: value},
              h('input', {type: 'radio', name: 'merge_mode', value, checked: mergeMode === value,
                disabled: batchBusy, onChange: () => setMergeMode(value)}), label))),
          h('span', null, `已按勾选顺序选择 ${selectedPulls.length} 条`),
          h('label', {className: 'ca-batch-option'},
            h('input', {type: 'checkbox', checked: watchNewPrs,
              disabled: batchBusy, onChange: event => setWatchNewPrs(event.target.checked)}),
            '持续发现后续 PR'),
          h('label', {className: 'ca-batch-option'},
            h('input', {type: 'checkbox', checked: cleanupEnabled,
              disabled: batchBusy, onChange: event => setBatchCleanup(event.target.checked)}),
            '合并、跳过或终止后清理 PR 工作树'),
          h('input', {
            className: 'ca-batch-instruction', value: batchInstruction, disabled: batchBusy,
            'aria-label': '批次补充说明', placeholder: selectedPulls.length ? '批次补充说明（可选）'
              : '依次合并 PR 到 main，注意处理冲突',
            onChange: event => setBatchInstruction(event.target.value),
            onKeyDown: event => {
              if (event.key !== 'Enter' || event.nativeEvent?.isComposing || event.keyCode === 229) return
              event.preventDefault()
              startBatch()
            },
          }),
          h(Button, {
            type: 'button', variant: 'filled',
            disabled: !pullRepo || (!selectedPulls.length && !watchNewPrs && !batchInstruction.trim())
              || batchBusy || pullBusy || !autoTest || !autoPush,
            onClick: startBatch,
          }, batchBusy ? '处理中…' : !selectedPulls.length && batchInstruction.trim() ? '预览处理范围' : '开始批量处理')),
        h('p', {className: 'ca-mode-hint'}, !autoTest || !autoPush
          ? '请在执行器配置中开启自动测试和自动提交推送。'
          : mergeMode === 'auto'
            ? '测试通过或仅有既有失败且远端允许时，将自动合并到目标分支并继续下一条。异常时暂停。'
            : '每条 PR 测试推送后等待人工验收，确认合并后继续下一条。'),
        activeBatch && h(Button, {type: 'button', size: 'sm', onClick: () => load(activeBatch.id)},
          `查看当前批次 · PR #${activeBatch.pr_number} · ${conflictBatchStatusLabel(
            activeBatch.batch.status, activeBatch.batch, activeBatch)}`))),
      h('div', {className: 'ca-workspace'},
        !!sessions.length && h('aside', {className: 'ca-sessions'},
          ...sessions.filter(session => !session.archived).map(session => {
            const worktree = conflictWorktreeState(session)
            return h('button', {
              type: 'button', key: session.id,
              className: session.id === selectedId ? 'active' : '',
              onClick: () => load(session.id),
            },
            h('strong', null,
              `${session.pr_number ? 'PR #' + session.pr_number + ' · ' : ''}`
              + `${session.pr_title || session.requirement_title || session.title || '未命名 PR'}`),
            h('small', {className: 'ca-state-' + session.status},
              conflictBatchStatusLabel(session.status, session.batch, session),
              session.batch?.current_session_id === session.id && !!actions[session.batch.status]
                && conflictBatchStatusLabel(session.status, session.batch, session)
                  !== conflictBatchStatusLabel(session.batch.status, session.batch, session)
                && ` · ${conflictBatchStatusLabel(session.batch.status, session.batch, session)}`,
              session.batch_total > 1 && ` · 批次 ${session.batch_position}/${session.batch_total}`,
              session.worktree_deleted ? ' · PR 工作树已清理' : ''),
            h('span', {
              className: `ca-session-worktree ca-tree-tone-${worktree.tone}`,
              title: session.worktree_path || worktree.note,
            },
            h('span', {className: 'ca-session-worktree-label'}, 'PR 工作树'),
            h('code', null, session.worktree_path ? conflictPathHint(session.worktree_path) : worktree.label)))
          }),
          h('button', {type: 'button', className: 'ca-archive-toggle', 'aria-expanded': showArchived, onClick: () => setShowArchived(value => !value)}, `${showArchived ? '收起' : '展开'}已归档（${sessions.filter(session => session.archived).length}）`),
          archivedCollapse.present && h('div', {
            ref: archivedCollapse.ref,
            className: 'fp-jelly-collapse',
            style: archivedCollapse.exiting ? {pointerEvents: 'none'} : undefined,
          },
            sessions.filter(session => session.archived).map(session => {
              const worktree = conflictWorktreeState(session)
              return h('button', {
                type: 'button', key: session.id, className: session.id === selectedId ? 'active' : '', onClick: () => load(session.id),
              }, h('strong', null, `${session.pr_number ? 'PR #' + session.pr_number + ' · ' : ''}${session.pr_title || session.requirement_title || session.title || '未命名会话'}`),
              h('small', null, `${session.branch || ''} · ${conflictStatusLabel(session.status)} · 已归档`),
              h('span', {
                className: `ca-session-worktree ca-tree-tone-${worktree.tone}`,
                title: session.worktree_path || worktree.note,
              },
              h('span', {className: 'ca-session-worktree-label'}, 'PR 工作树'),
              h('code', null, session.worktree_path ? conflictPathHint(session.worktree_path) : worktree.label)))
            }))),
        !detail && cli && h('div', {
          className: 'ca-welcome', style: {gridColumn: sessions.length ? 'auto' : '1 / -1'},
        },
          h('div', null,
            h('strong', null, sessions.length ? '选择一个合并会话' : '暂无合并会话'),
            h('p', null, sessions.length
              ? '从列表打开会话，查看 PR 详情和执行记录。'
              : openPanel === 'pulls'
                ? '选择一个远端 PR 或需求即可开始合并。'
                : '点击上方「远端 PR」同步并选择待处理 PR。')),
          onOpenKanban && h(Button, {
            type: 'button', size: 'sm', onClick: onOpenKanban,
          }, '打开需求看板')),
        detail && h('article', {
          className: 'ca-detail', ref: detailPane, tabIndex: -1, 'aria-busy': !!sessionPending,
        },
          batch && h('section', {className: 'ca-progress', 'aria-label': '批次进度'},
            h('div', {className: 'ca-progress-head'},
              h('strong', {role: 'status'}, modes[batch.merge_mode] || modes.manual,
                ' · ', batch.status === 'completed' ? '批次已完成'
                  : conflictBatchStatusLabel(batch.status, batch, detail, merging),
                detail.batch_total && ` · 第 ${detail.batch_position}/${detail.batch_total} 条`),
              other && actions[batch.status]
                ? h(Button, {type: 'button', size: 'sm', onClick: () => load(batch.current_session_id)}, '查看当前 PR')
                : (actions[batch.status] || []).filter(action => !canAccept || action !== 'skip').map(action => h(Button, {
                    type: 'button', size: 'sm', key: action,
                    disabled: batchBusy || merging || busy || !!pendingAction || (settling && action !== 'terminate'),
                    onClick: () => control(action),
                  }, actionNames[action]))),
              batch.status !== 'terminated' && h(Button, {
                type: 'button', size: 'sm',
                disabled: batchBusy || merging || busy || !!pendingAction || (settling && batch.status !== 'paused'),
                onClick: selectedPulls.length ? appendSelectedToBatch : () => setPanel('pulls'),
              }, selectedPulls.length ? `加入当前批次（${selectedPulls.length}）` : '添加 PR'),
            settling && h('small', {role: 'status'}, '等待当前操作到达安全点并释放仓库锁。'),
            processing && h('small', {role: 'status'}, pendingAction
              ? `已请求${actionNames[pendingAction]}，等待安全点生效。` : '暂停或终止将在安全点生效。'),
            needsHelp && h('p', {role: 'alert', className: 'ca-error'},
              '批次待人工处理 · ', diagnostic || '请检查当前 PR 的测试结果和执行记录。'),
            h('details', {className: 'ca-fold', key: batch.id + batch.status, open: needsHelp || !actions[batch.status]},
              h('summary', null, `批次摘要（${detail.batch_summary.length}）`),
              !detail.batch_summary.length && h('small', null, '暂无批次摘要'),
              detail.batch_summary.map(row => {
                const related = row.pr_number === detail.pr_number ? detail : sessions.find(item =>
                  item.batch?.id === batch.id && item.pr_number === row.pr_number)
                const state = {...related, ...row, triage: related?.triage || row.triage}
                return h('article', {key: row.pr_number, className: 'ca-result'},
                  h('strong', null, `PR #${row.pr_number} · `
                    + conflictBatchStatusLabel(row.status, batch, state)),
                  h('span', {className: 'ca-batch-stage'}, '处理阶段 · ', conflictStageLabel(state)),
                  h('span', {className: 'ca-batch-lock'}, conflictLockLabel(state)),
                  h('code', {
                    className: 'ca-result-worktree',
                    title: row.worktree_path || '',
                  }, 'PR 工作树 · ',
                  row.worktree_path || conflictWorktreeState(row).label,
                  (row.lifecycle_state === 'merged' || row.lifecycle_state === 'abandoned')
                    && (row.worktree_retained ? ' · 已保留' : ' · 分支与恢复引用已保留')),
                  h('span', null, row.conflicts?.length ? '冲突文件 · ' + row.conflicts.join('、')
                    : ['pending', 'queued', 'draft', 'ready', 'skipped'].includes(row.status) ? '未记录冲突' : '无冲突'),
                  h('span', null, row.test_result || '暂无测试结果'),
                  row.last_error && h('span', {className: 'ca-state-failed'},
                    '失败原因 · ', row.last_error),
                  row.cleanup_reason && h('span', {className: 'ca-state-failed'}, '工作树保留 · ', row.cleanup_reason))
              }))),
          h('div', {className: 'ca-summary'},
            h('div', {className: 'ca-title'},
              h('strong', null, `PR #${detail.pr_number || '—'} · ${detail.pr_title || detail.requirement_title || ''}`),
              prTarget && h(Button, {
                type: 'button', size: 'sm', disabled: !GitHubPR,
                onClick: () => openPrDetail(prTarget.number, prTarget.repo),
              }, '查看 PR 详情'),
              h('span', {className: 'ca-state-' + detail.status},
                conflictBatchStatusLabel(detail.status, batch, detail, merging))),
            h('p', {className: 'ca-branch'}, `${detail.pr_head_ref || detail.branch || ''} → ${detail.base_branch || 'main'}`),
            canAccept && h('section', {className: 'ca-review', 'aria-label': '人工验收'},
              h('div', {className: 'ca-review-head'},
                h('div', null,
                  h('strong', {role: 'status'}, '待人工验收 · ', reviewDigest.result),
                  h('small', null, '核对改动和测试结果，验收通过后合并。有问题可填写说明退回修复。')),
                prTarget && h(Button, {
                  type: 'button', size: 'sm', disabled: !GitHubPR,
                  onClick: () => openPrDetail(prTarget.number, prTarget.repo),
                }, 'PR 详情与处理'),
                (detail.delivery_pr_url || detail.pr_url) && h('a', {
                  href: detail.delivery_pr_url || detail.pr_url, target: '_blank', rel: 'noreferrer',
                }, `查看 PR #${detail.delivery_pr_number || detail.pr_number}`)),
              h('div', {className: 'ca-review-launch'},
                h('div', null,
                  h('strong', null, '候选版本'),
                  h('small', null, '将在本机运行该 PR 的代码。请确认来源可信，再启动并核对双方功能。')),
                h(Button, {
                  type: 'button', disabled: reviewBusy, onClick: launchCandidate,
                }, launching ? '正在启动…' : '启动候选版本'),
                currentLaunch && h('p', {role: 'status'}, currentLaunch.message,
                  candidateUrl && ' ',
                  candidateUrl && h('a', {
                    href: candidateUrl, target: '_blank', rel: 'noreferrer',
                  }, '打开候选版本'))),
              h('div', {className: 'ca-review-actions'},
                h(Button, {
                  type: 'button', variant: 'filled', disabled: reviewBusy, onClick: accept,
                }, merging ? '合并中…' : '验收通过并合并 PR'),
                batch && actions[batch.status]?.includes('skip') && h(Button, {
                  type: 'button', disabled: reviewBusy || !!pendingAction, onClick: () => control('skip'),
                }, '跳过此 PR')),
              h('div', {className: 'ca-review-return'},
                h('label', {htmlFor: 'ca-review-instruction-' + detail.id}, '退回修复说明'),
                h('textarea', {
                  id: 'ca-review-instruction-' + detail.id,
                  'aria-label': '退回修复说明',
                  rows: 2,
                  value: drafts[detail.id] || '',
                  disabled: reviewBusy || batchBlocked,
                  placeholder: '说明需要保留的功能、失败用例或验收问题',
                  onChange: event => setDrafts(prev => ({...prev, [detail.id]: event.target.value})),
                }),
                h(Button, {
                  type: 'button', disabled: reviewBusy || batchBlocked || !(drafts[detail.id] || '').trim(),
                  onClick: run,
                }, busy ? '正在退回…' : '退回修复并重跑')),
              h('div', {className: 'ca-review-block'},
                h('h3', null, '冲突处理摘要'),
                h('p', null, reviewDigest.summary
                  || 'Agent 尚未生成文字摘要，请结合下方冲突文件和测试清单验收。'),
                reviewDigest.conflicts.length
                  ? h('div', {className: 'ca-conflict-files', 'aria-label': '冲突文件'},
                      h('span', null, '冲突文件'),
                      reviewDigest.conflicts.map(file => h('code', {key: file}, file)))
                  : h('small', null, '无冲突文件记录')),
              h('details', {className: 'ca-review-block'},
                h('summary', null, '测试清单与选择原因'),
                reviewDigest.tests.length
                  ? h('ul', {className: 'ca-review-tests'},
                      reviewDigest.tests.map(test => h('li', {key: test.file},
                        h('div', null,
                          h('strong', null, test.file),
                          h('span', {
                            className: test.status === 'passed' ? 'ca-test-passed' : 'ca-test-pending',
                          }, conflictTestStatusLabel(test))),
                        h('small', null, [
                          test.required ? '必跑' : '按改动选测',
                          test.selection_reason,
                          test.failures?.length && `失败 ${test.failures.length} 项`,
                        ].filter(Boolean).join(' · ')),
                        test.cases?.map(item => h('small', {key: item.id},
                          item.name || item.id, ' · ', conflictTestStatusLabel(item), ' · ', item.reason || '必跑')),
                        test.failures?.map(failure => h('small', {
                          key: failure.id, className: 'ca-test-failure',
                        }, `${failure.kind} · ${failure.case}`)))))
                  : h('p', null, reviewDigest.result))),
            (detail.source_kind === 'github_pr' || detail.batch || integration) && h('section', {
              className: 'ca-tree-map', 'aria-label': '工作树位置',
            },
            h('article', {className: 'ca-tree-card ca-tree-integration'},
              h('div', {className: 'ca-tree-head'},
                h('span', {className: 'ca-tree-label'}, '统一合并工作树'),
                h('span', {className: 'ca-tree-badge'}, integration ? '批次共享' : '待创建')),
              h('code', {
                className: 'ca-tree-path' + (integrationPath ? '' : ' is-empty'),
                title: integrationPath,
              }, integrationPath || '首次合入时按需创建'),
              h('div', {className: 'ca-tree-meta'},
                integration?.branch && h('span', null, integration.branch),
                integration && h('span', null, `目标 ${integration.base_branch || detail.base_branch || 'main'}`),
                integration && h('span', null, `HEAD ${integrationHead || '等待首次同步'}`))),
            h('article', {className: `ca-tree-card ca-tree-pr ca-tree-tone-${prWorktree.tone}`},
              h('div', {className: 'ca-tree-head'},
                h('span', {className: 'ca-tree-label'}, `PR #${detail.pr_number || '—'} · 本 PR 工作树`),
                h('span', {className: 'ca-tree-badge'}, prWorktree.label),
                canComplete && detail.source_kind === 'github_pr' && h(Button, {
                  type: 'button', size: 'sm', disabled: !!sessionPending,
                  onClick: cleanWorktree,
                }, sessionPending === 'cleanup' ? '清理中…' : detail.cleanup_reason
                  ? '重试清理工作树' : '清理 PR 工作树')),
              h('code', {
                className: 'ca-tree-path' + (detail.worktree_path ? '' : ' is-empty'),
                title: detail.worktree_path || '',
              }, detail.worktree_path || prWorktree.note),
              h('div', {className: 'ca-tree-meta'},
                detail.pr_head_ref || detail.branch
                  ? h('span', null, detail.pr_head_ref || detail.branch)
                  : null,
                detail.worktree_path && prWorktree.note && h('span', null, prWorktree.note),
                detail.base_branch && h('span', null, `目标 ${detail.base_branch}`)))),
            detail.external_session_id && h('span', {className: 'ca-session-badge'}, '支持续聊'),
            detail.context_summary && h('details', {className: 'ca-memory'}, h('summary', null, '工作记忆摘要'), h('p', null, detail.context_summary))),
          (detail.status === 'completed' || detail.status === 'merged_cleaned')
            && h('p', {className: 'ca-notice', role: 'status'},
              detail.pr_state === 'merged'
                ? `PR 已合并${detail.worktree_deleted ? '，工作树已清理' : ''}。`
                : '本地冲突处理已完成。请查看 Agent 回复和执行记录。'),
          detail.status === 'cancelled' && h('p', {className: 'ca-notice', role: 'status'}, '已停止冲突处理。'),
          detail.cleanup_reason && h('p', {className: 'ca-notice', role: 'status'},
            '工作树清理受阻 · ', detail.cleanup_reason),
          detail.status === 'failed' && detail.last_error && (!needsHelp || diagnostic !== detail.last_error)
            && h('div', {className: 'ca-error-card', role: 'alert'},
            h('strong', null, '执行失败'),
            h('p', null, detail.last_error)),
          h('div', {className: 'ca-info', key: 'info-' + detail.id},
            h(ConflictTestTriage, {
              report: detail.triage, disabled: followupBusy || running(detail.status), onFollowup: createFollowup,
            }),
            h('details', {className: 'ca-fold'},
              h('summary', null, 'PR 详情与工作树'),
              h('div', {className: 'ca-pr-info'},
                prTarget && h(Button, {
                  type: 'button', size: 'sm', disabled: !GitHubPR,
                  onClick: () => openPrDetail(prTarget.number, prTarget.repo),
                }, '打开 PR 处理面板'),
                detail.pr_url && h('a', {href: detail.pr_url, target: '_blank', rel: 'noreferrer'},
                  `${detail.pr_head_repo || ''} #${detail.pr_number}`),
                !!detail.delivery_pr_number && detail.delivery_pr_number !== detail.pr_number &&
                  h('p', null, '交付 PR ', detail.delivery_pr_url
                    ? h('a', {href: detail.delivery_pr_url, target: '_blank', rel: 'noreferrer'}, '#' + detail.delivery_pr_number)
                    : '#' + detail.delivery_pr_number),
                h('p', null, detail.pr_body || '（无 PR 描述）'),
                h('code', null, detail.worktree_path || '', detail.worktree_deleted ? ' · 工作树已清理' : !detail.worktree_path ? '工作树待按需创建' : detail.worktree_exists === false ? ' · 工作树缺失（执行时自动重建）' : ''))),
            h('details', {className: 'ca-fold' + (lock?.lost ? ' ca-warning' : ''), key: String(!!lock?.lost), open: !!lock?.lost},
              h('summary', null, '仓库锁', h('span', null, lock ? (lock.lost ? '已失联' : `使用中 · ${lock.phase}`) : '本会话未持锁')),
              h(Button, {type: 'button', size: 'sm', disabled: lockBusy, onClick: () => lockRequest()},
                lockBusy ? '查询中…' : '刷新远端锁'),
              lock && h('p', {role: 'status'},
                `PR #${lock.pr || '?'} · ${lock.phase} · 会话 ${lock.session_id} · v${lock.version || 0}`,
                h('br'), `获取：${lock.acquired ? new Date(lock.acquired).toLocaleString() : '未知'}`,
                ` · 最近续期：${lock.renewed ? new Date(lock.renewed).toLocaleString() : '未知'}`,
                lock.lost ? '。续期已中断，请核实后释放或接管。'
                  : lock.session_id !== detail.id && '。请等待该阶段结束后重试。'),
              lock && (lock.lost || (lock.local && lock.phase === '冲突处理')) && h('div', {className: 'ca-actions'},
                h('input', {'aria-label': '操作者', placeholder: '操作者', value: actor,
                  onChange: e => setActor(e.target.value)}),
                h('input', {'aria-label': '操作原因', placeholder: '操作原因', value: reason,
                  onChange: e => setReason(e.target.value)}),
                h(Button, {type: 'button', disabled: lockBusy || !actor.trim() || !reason.trim(),
                  onClick: () => lockRequest('release')}, '手动释放'),
                lock.lost && !executing && !batchBlocked && h(Button, {
                  type: 'button', disabled: lockBusy || !actor.trim() || !reason.trim(),
                  onClick: () => lockRequest('takeover'),
                }, '接管并重新处理')))),
          h(ConflictChat, {
            key: detail.id, session: detail, draft: drafts[detail.id] || '',
            onDraft: value => setDrafts(prev => ({...prev, [detail.id]: value})),
            onRun: run, onStop: processing || settling ? null : cancel, busy: busy || merging || batchBusy, stopping,
            blocked: batchBlocked,
          }),
          h('div', {className: 'ca-actions'},
            h(Button, {type: 'button', disabled: protectedSession, onClick: () => archive(Boolean(detail.archived))},
              sessionPending === 'archive' ? '归档中…'
                : sessionPending === 'restore' ? '恢复中…'
                  : detail.archived ? '恢复对话' : '归档对话'),
            h(Button, {type: 'button', disabled: protectedSession, onClick: async () => {
              if (!await confirm({
                title: '删除对话',
                message: `确定删除此对话？${detail.source_kind === 'github_pr' ? '远端 PR 会话会同步清理临时工作树与临时分支。' : '需求会话会保留需求工作树。'}`,
                confirmLabel: '删除',
                cancelLabel: '取消',
                danger: true,
              })) return
              deleteConversation(false)
            }}, sessionPending === 'delete' ? '删除中…' : '删除对话'),
            canComplete && detail.source_kind !== 'github_pr' && h(Button, {
              type: 'button', disabled: !!sessionPending, onClick: cleanWorktree,
            }, sessionPending === 'cleanup' ? '清理中…' : detail.cleanup_reason ? '重试清理工作树'
              : '核对已完成并清理工作树'))),
        confirmDialog))
  }
}
