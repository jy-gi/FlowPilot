import {createAgentReply} from './agent-reply.js'
export const conflictRunning = status => status === 'queued' || status === 'running'

export function conflictProgress(session, now = Date.now()) {
  if (!conflictRunning(session.status)) return ''
  if (session.status === 'queued') return '已进入执行队列'
  const live = session.live
  if (live) {
    const seconds = Math.max(0, Math.floor((now - Date.parse(live.updated)) / 1000))
    return [live.phase, live.activity, !live.text && '等待 Agent 返回文字',
      seconds >= 30 && `已 ${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒没有新输出`,
    ].filter(Boolean).join(' · ')
  }
  const tests = session.triage?.tests || []
  const active = tests.filter(test => test.status === 'running' || test.comparison?.status === 'running')
  if (active.length) {
    const finished = tests.filter(test => !['running', 'pending'].includes(test.status)).length
    return `已完成 ${finished}/${tests.length} 项 · ` + active.map(test => {
      const comparing = test.comparison?.status === 'running'
      const run = comparing ? test.comparison : test
      return (comparing ? '对照 main ' : '正在验证 ') + test.file
        + (run.completed_cases ? `（已执行 ${run.completed_cases} 个用例）` : '')
    }).join('、')
  }
  const last = session.events.at(-1)
  return last?.title || '正在处理冲突'
}

export function conflictLive(session) {
  if (!session || session.archived) return false
  return ['queued', 'running', 'awaiting_acceptance', 'failed', 'paused', 'cancelling']
    .includes(session.status)
    || ['processing', 'waiting_acceptance', 'failed', 'paused']
      .includes(session.batch?.status)
}

export function conflictReviewable(session) {
  const batch = session.batch
  return session.status === 'awaiting_acceptance'
    && !['merged', 'closed'].includes(session.pr_state)
    && (!batch || (batch.merge_mode !== 'auto' && batch.status === 'waiting_acceptance'
      && (!batch.current_session_id || batch.current_session_id === session.id)))
}

export function conflictReviewQueue(sessions) {
  return sessions.filter(session => !session.archived && conflictReviewable(session))
}

export function createConflictFeedback(React, {Button}, request) {
  const {createElement: h, useCallback, useEffect, useRef, useState} = React

  function useConflictSessions(open) {
    const [sessions, setSessions] = useState([])
    const [problem, setProblem] = useState('')
    const issued = useRef(0)
    const refresh = useCallback(async () => {
      const version = ++issued.current
      try {
        const result = await request('/conflict-agents/sessions?include_archived=1')
        if (version === issued.current) {
          setSessions(result.sessions)
          setProblem('')
        }
      } catch (error) {
        if (version === issued.current) setProblem(error.message)
      }
    }, [])
    useEffect(() => {
      if (open) refresh()
    }, [open, refresh])
    const active = sessions.some(session => conflictRunning(session.status) || session.batch?.status === 'processing')
    const live = sessions.some(conflictLive)
    useEffect(() => {
      if (!live || (!open && !active)) return
      let timer
      let connected = true
      const poll = async () => {
        await refresh()
        if (connected) timer = setTimeout(poll, active ? 1500 : 3000)
      }
      timer = setTimeout(poll, active ? 1500 : 3000)
      return () => { connected = false; clearTimeout(timer) }
    }, [open, active, live, refresh])
    return {sessions, refresh, problem}
  }

  function ReviewNotice({sessions, onOpen}) {
    const issue = sessions.find(item => !item.archived && item.batch?.current_session_id === item.id
      && ['paused', 'failed'].includes(item.batch.status))
    if (issue) return h('div', {className: 'ca-review-notice', role: 'alert'},
      h(Button, {type: 'button', variant: 'filled', onClick: () => onOpen(issue.id)},
        `PR #${issue.pr_number} 批次待处理 · 查看原因`))
    const pending = conflictReviewQueue(sessions)
    const first = pending[0]
    return h('div', {className: 'ca-review-notice', role: 'status'},
      first && h(Button, {
        type: 'button', variant: 'filled', onClick: () => onOpen(first.id),
      }, pending.length > 1 ? `${pending.length} 条冲突处理待验收 · 查看结果`
        : `PR #${first.delivery_pr_number || first.pr_number} 待验收 · 查看结果`))
  }

  return {useConflictSessions, ReviewNotice}
}

export function createConflictChat(React, {Button}) {
  const {createElement: h, useEffect, useRef, useState} = React
  const AgentReply = createAgentReply(React)
  const timeLabel = value => value && new Date(value).toLocaleTimeString('zh-CN', {hour12: false})
  const kindLabels = {
    tool_call: '工具', tool_result: '结果', command: '命令', file_change: '文件',
    thinking: '思考', error: '错误', result: '结果', text: '输出',
  }

  function eventDetail(event) {
    const data = typeof event.data === 'string' ? JSON.parse(event.data) : event.data
    if (data?.stream !== 'stderr' || !data.raw) return event.detail
    if (!data.truncated) return data.raw
    return [data.raw, '…（日志已截断，以下为末尾诊断）', event.detail].join('\n')
  }

  function messageBody(message) {
    if (message.role === 'system' && message.metadata) {
      const meta = typeof message.metadata === 'string' ? JSON.parse(message.metadata) : message.metadata
      if (meta.event === 'pr_context_injected') {
        const context = JSON.parse(message.content)
        return `已载入 PR 上下文 · ${context.head} → ${context.base} · ${context.title}`
      }
    }
    return message.content
  }

  return function ConflictChat({
    session, draft, onDraft, onRun, onStop, busy, stopping, blocked, error,
  }) {
    const stream = useRef(null)
    const follow = useRef(true)
    const [expanded, setExpanded] = useState(false)
    const {messages, events} = session
    const pending = session.pending_messages || []
    const last = events.at(-1)
    const waiting = session.status === 'awaiting_acceptance'
    const history = []
    const visible = messages.filter(message => {
      if (message.role !== 'system' || !message.metadata) return true
      const meta = typeof message.metadata === 'string' ? JSON.parse(message.metadata) : message.metadata
      if (meta.event !== 'pr_context_injected') return true
      history.push(message)
      return false
    })
    const running = conflictRunning(session.status)
    const live = running && session.live
    const progress = conflictProgress(session)
    const disabled = busy || stopping || (blocked && !running) || session.pr_state === 'merged'
      || session.status === 'merged_cleaned'
    const canSubmit = !disabled && (!running || Boolean(draft.trim()))
    useEffect(() => {
      if (follow.current) stream.current.scrollTop = stream.current.scrollHeight
    }, [messages.at(-1)?.id, pending.at(-1)?.id, last?.id, session.status, live?.updated])

    return h('section', {className: 'ma-panel ma-chat-panel ca-chat', 'aria-label': '冲突处理对话'},
      h('div', {className: 'ma-panel-head'}, h('strong', null, '冲突处理对话')),
      h('div', {className: 'ma-messages ca-thread', ref: stream, onScroll: event => {
        const el = event.currentTarget
        follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40
      }},
      ...visible.map(message => h('article', {
        key: message.id, className: 'ma-message ma-message-' + message.role,
      },
      h('div', {className: 'ma-message-head'},
        h('strong', null, message.role === 'user' ? '你'
          : message.role === 'assistant' ? '冲突合并 Agent' : '系统'),
        h('time', null, timeLabel(message.created))),
      message.role === 'assistant'
        ? h(AgentReply, {text: message.content})
        : h('div', {className: 'ma-message-body'}, messageBody(message)))),
      live?.text && h('article', {className: 'ma-message ma-message-assistant', 'aria-live': 'polite'},
        h('div', {className: 'ma-message-head'},
          h('strong', null, '冲突合并 Agent · 处理中')),
        h(AgentReply, {text: live.text})),
      ...pending.map(message => h('article', {
        key: 'pending-' + message.id, className: 'ma-message ma-message-user ca-pending-message',
      },
      h('div', {className: 'ma-message-head'},
        h('strong', null, '你 · 待生效'),
        h('time', null, timeLabel(message.created))),
      h('div', {className: 'ma-message-body'}, message.content))),
      pending.length > 0 && h('p', {className: 'ca-notice', role: 'status'},
        `有 ${pending.length} 条补充消息，将在当前步骤的安全点生效。`),
      (events.length > 0 || history.length > 0) && h('details', {className: 'ca-fold ca-chat-log'},
        h('summary', null, events.length ? `执行过程 · ${events.length} 条记录` : '系统消息'),
        history.map(item => h('p', {key: item.id}, timeLabel(item.created), ' · ', messageBody(item))),
        events.length > 15 && h(Button, {type: 'button', size: 'sm',
          onClick: () => setExpanded(value => !value),
        }, expanded ? '仅显示最近 15 条' : '展开全部记录'),
        ...(expanded ? events : events.slice(-15)).map(event =>
          h('details', {key: event.id, className: 'ca-event'},
            h('summary', null, [timeLabel(event.created), kindLabels[event.kind], event.title]
              .filter(Boolean).join(' · ')),
            event.detail && h('pre', null, eventDetail(event)))))),
      error && h('p', {className: 'ca-error', role: 'alert'}, error),
      session.pr_state !== 'merged' && session.status !== 'merged_cleaned' &&
      h(waiting ? 'details' : 'div', {className: waiting ? 'ca-fold ca-retry' : 'ca-input'},
      waiting && h('summary', null, '补充说明并重新处理'),
      h('form', {className: 'ma-composer', onSubmit: event => {
        event.preventDefault()
        if (canSubmit) onRun()
      }},
      running && h('div', {className: 'ma-thinking ma-live', role: 'status'},
        h('i', null), h('i', null), h('i', null),
        h('span', null, stopping ? '正在停止执行…'
          : [session.cli_id, session.model, progress].filter(Boolean).join(' · '))),
      h('textarea', {
        rows: 2, value: draft, disabled, 'aria-label': '给冲突合并 Agent 补充说明',
        placeholder: running
          ? '输入运行中补充消息，将在当前步骤安全点生效（Enter 发送，Shift+Enter 换行）'
          : '补充测试命令或合并要求（可选，Enter 发送，Shift+Enter 换行）',
        onChange: event => onDraft(event.target.value),
        onKeyDown: event => {
          if (event.key !== 'Enter' || event.shiftKey || event.altKey
            || event.nativeEvent.isComposing || event.keyCode === 229) return
          event.preventDefault()
          event.currentTarget.form?.requestSubmit()
        },
      }),
      h('div', {className: 'ma-composer-foot'},
        h('span', null),
        h('div', {className: 'ma-composer-actions'},
          running
            ? [
                h(Button, {
                  key: 'send', type: 'submit', variant: 'filled',
                  disabled: !canSubmit,
                }, busy ? '发送中…' : '发送补充消息'),
                onStop && h(Button, {
                  key: 'stop', type: 'button', disabled: stopping, onClick: onStop,
                }, stopping ? '正在停止…' : '停止执行'),
              ]
            : h(Button, {type: 'submit', variant: 'filled', disabled},
                busy ? '正在发送…' : blocked ? '由批次控制'
                  : session.status === 'awaiting_acceptance' ? '重新处理并测试'
                    : session.status === 'failed' || session.status === 'cancelled' ? '重新执行'
                      : '开始解决冲突'))))))
  }
}
