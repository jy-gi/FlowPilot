import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {
  DEFAULT_MAIN_AGENT_PROMPT,
  acceptAgentListResponse,
  activityOf,
  appendTraceEvents,
  beginAgentListRequest,
  canRestoreAgentSelection,
  chooseAgentId,
  clampListScroll,
  composerSendMode,
  currentSubtaskStatus,
  failedEvents,
  groupSubagentEvents,
  groupSubtaskStatusMessages,
  indexSubtaskTasks,
  invalidateAgentListRequests,
  isCompletedConversation,
  isCompletedWorkspace,
  mergeAgentList,
  mergeSelectedAgent,
  nextSelectionAfterListChange,
  orderAgentsForDisplay,
  orderMessagesChronologically,
  pendingSummaryLabel,
  removeAgentById,
  restoreAgentAt,
  runStatusOf,
  shouldFillSuggestedPrompt,
  statusOf,
  subtaskProgressSummary,
  subtaskStatusLabel,
  subtaskTypeLabel,
  traceEventLabel,
  traceEventText,
  updateAgentArchived,
} from './dist/main-agents.js'
import {fetchTimelinePages, mergeTimeline} from './dist/main-agent-timeline.js'
import {
  buildOverviewGraph,
  buildFocusedFlowGraph,
  buildExpandedGraph,
  subtaskTypeLabel as collabSubtaskTypeLabel,
} from './collab-flow/layout.js'

test('时间线增量请求失败后清空旧游标并完整重载', async () => {
  const cursors = []
  const rendered = []
  const previous = {
    cursor: 'old-cursor',
    messages: [{id: 'stale'}],
    events: [{id: 'old-event'}],
    status: 'running',
  }
  const timeline = await fetchTimelinePages(previous, async cursor => {
    cursors.push(cursor)
    if (cursor) throw new Error('请求失败（500）')
    return {
      cursor: 'fresh-cursor',
      messages: [{id: 'current'}],
      events: [],
      status: 'running',
    }
  }, page => rendered.push(page))

  assert.deepEqual(cursors, ['old-cursor', ''])
  assert.deepEqual(rendered[0].messages.map(item => item.id), ['stale'])
  assert.equal(rendered[0].cursor, '')
  assert.deepEqual(timeline.messages.map(item => item.id), ['current'])
  assert.deepEqual(timeline.events, [])
  assert.equal(timeline.cursor, 'fresh-cursor')
})

test('时间线完整重载也失败时只重试一次并保留原始错误', async () => {
  const cursors = []
  await assert.rejects(
    fetchTimelinePages({cursor: 'old-cursor', messages: [{id: 'stale'}]}, async cursor => {
      cursors.push(cursor)
      throw new Error('请求失败（500）')
    }),
    /请求失败（500）/,
  )
  assert.deepEqual(cursors, ['old-cursor', ''])
})

test('主 Agent 时间线轮询会抑制重复错误并自动清除已恢复错误', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  assert.match(source, /fetchTimelinePages\(/)
  assert.match(source, /lastTimelineError\.current !== message/)
  assert.match(source, /errorRef\.current === previousError/)
})

test('子 Agent 事件按 task_id 聚合，主会话只保留紧凑实时进度', () => {
  const events = [
    {id: 'main', actor: 'main_agent', task_id: 'task-a', kind: 'text', detail: '主 Agent'},
    {id: 'queued', actor: 'sub_agent', task_id: 'task-a', kind: 'progress', detail: '开始检索'},
    {id: 'answer', actor: 'sub_agent', task_id: 'task-a', kind: 'text', detail: '子 Agent 最终结论'},
    {id: 'other', actor: 'sub_agent', task_id: 'task-b', kind: 'progress', detail: '另一个任务'},
    {id: 'orphan', actor: 'sub_agent', kind: 'progress', detail: '缺少 task_id'},
  ]
  const groups = groupSubagentEvents(events)
  assert.deepEqual(groups.get('task-a').map(event => event.id), ['queued', 'answer'])
  assert.deepEqual(groups.get('task-b').map(event => event.id), ['other'])
  assert.equal(groups.has(''), false)
  assert.equal(subtaskProgressSummary('queued', []), '等待执行')
  assert.equal(subtaskProgressSummary('running', []), '正在处理')
  assert.equal(
    subtaskProgressSummary('running', [{kind: 'progress', title: '读取文件', detail: '已检查 3 个文件'}]),
    '读取文件 · 已检查 3 个文件',
  )
  assert.equal(
    subtaskProgressSummary('running', [{
      kind: 'command',
      detail: 'pytest -q\n完整命令输出不应进入主会话',
      data: {command: 'pytest -q', output: '完整命令输出不应进入主会话'},
    }]),
    '运行测试',
  )
  assert.equal(subtaskProgressSummary('running', [{kind: 'text', detail: '完整返回内容'}]), '模型输出')
  assert.equal(subtaskProgressSummary('done', groups.get('task-a')), '')
  assert.equal(subtaskProgressSummary('failed', groups.get('task-a')), '')
  assert.equal(subtaskProgressSummary('cancelled', groups.get('task-a')), '')
  assert.equal(subtaskStatusLabel('failed'), '执行失败')
  assert.equal(subtaskStatusLabel('error'), '执行失败')
  assert.equal(subtaskStatusLabel('timeout'), '执行超时')

  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/main-agents.css', import.meta.url), 'utf8')
  const cardStart = source.indexOf('function SubtaskStatusEvent')
  const cardSource = source.slice(cardStart, source.indexOf('function AuthorizedImage', cardStart))
  const renderCall = source.match(/h\(SubtaskStatusEvent, \{[\s\S]*?\n\s*\}\)/)?.[0] || ''
  assert.match(source, /const subtaskEvents = groupSubagentEvents\(events\)/)
  assert.match(source, /events: subtaskEvents\.get\(String\(subtask\.taskId \|\| ''\)\) \|\| \[\]/)
  assert.match(cardSource, /function SubtaskStatusEvent\(\{message, task, events = \[\], onOpen\}\)/)
  assert.match(cardSource, /const progressSummary = subtaskProgressSummary\(status, events\)/)
  assert.match(cardSource, /const canOpen = Boolean\(task\?\.id && onOpen\)/)
  assert.match(cardSource, /canOpen\s*\?\s*h\('button', \{[\s\S]*?type: 'button',[\s\S]*?onClick: \(\) => onOpen\(task\.id\)/)
  assert.match(cardSource, /查看详情 ›/)
  assert.match(cardSource, /progressSummary && h\('div', \{\s*className: 'ma-subtask-progress',\s*role: 'status',\s*'aria-live': 'polite'/)
  assert.doesNotMatch(cardSource, /ActivityGroup|AgentReply|OutputText|ma-subtask-timeline|ma-subtask-result|ma-subtask-history|ma-subtask-event-error|formatTime|<time|task\?\.error|meta\.error/)
  assert.match(renderCall, /events: message\.events \|\| \[\]/)
  assert.doesNotMatch(renderCall, /history:|agentId:|onPreview:/)
  assert.match(css, /\.ma-subtask-progress/)
  assert.match(css, /button\.ma-subtask-event-main:focus-visible/)
  assert.doesNotMatch(css, /\.ma-subtask-(?:timeline|result|history|narrative|activity|event-error)/)
})

test('子任务类型标签使用后端标题，并在缺失、未知和空白值时正确降级', () => {
  assert.equal(subtaskTypeLabel({task_type: 'code_research', task_title: '自定义路由标题'}), '自定义路由标题')
  assert.equal(subtaskTypeLabel({task_type: 'future_custom_type'}), 'future_custom_type')
  assert.equal(subtaskTypeLabel({}), '未分类')
  assert.equal(subtaskTypeLabel({task_type: '  ', task_title: '  '}), '未分类')
  assert.equal(collabSubtaskTypeLabel({task_type: 'frontend_visual', task_title: '前端 / 视觉实现'}), '前端 / 视觉实现')
  assert.equal(collabSubtaskTypeLabel({task_type: 'future_custom_type'}), 'future_custom_type')
  assert.equal(collabSubtaskTypeLabel({}), '未分类')
  const indexed = indexSubtaskTasks(
    [{id: 'task-1', title: '已有任务'}],
    {'task-1': {id: 'task-1', task_type: 'code_research', task_title: '代码调研'}},
  )
  assert.equal(indexed.get('task-1').task_title, '代码调研')

  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/main-agents.css', import.meta.url), 'utf8')
  const nodes = readFileSync(new URL('./collab-flow/nodes.jsx', import.meta.url), 'utf8')
  const collab = readFileSync(new URL('./collab-flow/index.jsx', import.meta.url), 'utf8')
  assert.match(source, /function SubtaskStatusEvent[\s\S]*?className: 'ma-subtask-type'/)
  assert.match(source, /className: 'ma-child-header'[\s\S]*?className: 'ma-subtask-type'/)
  assert.match(source, /className: 'ma-child-heading'[\s\S]*?h\('h2'[\s\S]*?className: 'ma-subtask-type'/)
  assert.match(source, /className: 'ma-child-link'[\s\S]*?className: 'ma-subtask-type'/)
  assert.match(css, /\.ma-subtask-type/)
  assert.match(css, /\.ma-child-heading\s*\{[^}]*display:\s*flex/)
  assert.match(nodes, /subtaskTypeLabel\(task\)/)
  assert.match(nodes, /className="fw-type-pill" title=\{typeLabel\}>\{typeLabel\}/)
  assert.match(collab, /\['任务类型', subtaskTypeLabel\(item\)\]/)

  const task = {id: 'task-1', title: '核对路由', task_type: 'code_research', task_title: '代码调研', status: 'running'}
  const agent = {id: 'agent-1', title: '主任务', status: 'running', context_packet: {tasks: [task]}}
  const overview = buildOverviewGraph([agent], [])
  const focused = buildFocusedFlowGraph(agent, [])
  const expanded = buildExpandedGraph([agent], [])
  assert.equal(overview.nodes[0].data.agent.context_packet.tasks[0].task_title, '代码调研')
  assert.equal(focused.nodes.find(node => node.type === 'subAgentNode').data.task.task_title, '代码调研')
  assert.equal(expanded.nodes.find(node => node.type === 'subAgentNode').data.task.task_type, 'code_research')
})

test('主 Agent 卡片保持拉伸布局并限制长分支文字宽度', () => {
  const css = readFileSync(new URL('./dist/main-agents.css', import.meta.url), 'utf8')
  assert.match(css, /\.fp-shell \.ma-agent-open\s*\{[^}]*display:\s*flex[^}]*flex-direction:\s*column[^}]*align-items:\s*stretch[^}]*justify-content:\s*flex-start/)
  assert.match(css, /\.ma-agent-item-meta \.ma-agent-branch\s*\{[^}]*max-width:\s*100%[^}]*overflow:\s*hidden/)
  assert.match(css, /\.ma-agent-item-meta \.ma-agent-executor\s*\{[^}]*min-width:\s*0[^}]*text-overflow:\s*ellipsis/)
})

test('子 Agent 会话同步工具调用与返回输出，并在进入后直接展示执行时间线', () => {
  const merged = appendTraceEvents(
    [{id: 'event-a', kind: 'progress', detail: '开始检索'}],
    [
      {id: 'event-a', kind: 'progress', detail: '重复事件'},
      {
        id: 'event-b',
        kind: 'command',
        data: {
          phase: 'completed',
          command: 'pytest -q',
          exit_code: 0,
          output: '10 passed',
        },
      },
    ],
  )
  assert.deepEqual(merged.map(event => event.id), ['event-a', 'event-b'])
  assert.equal(merged[0].detail, '开始检索')

  assert.equal(traceEventLabel({kind: 'command', data: {phase: 'started'}}), '命令开始')
  assert.equal(traceEventLabel({kind: 'command', data: {phase: 'completed'}}), '命令结束')
  assert.equal(traceEventLabel({kind: 'tool_call', data: {tool: 'read_file'}}), '工具调用 · read_file')
  assert.equal(traceEventLabel({kind: 'tool_result', data: {tool: 'read_file'}}), '工具返回 · read_file')

  const command = traceEventText({
    kind: 'command',
    data: {
      phase: 'completed',
      command: 'pytest -q',
      exit_code: 0,
      output: '10 passed',
    },
  })
  assert.match(command, /\$ pytest -q/)
  assert.match(command, /exit code: 0/)
  assert.match(command, /10 passed/)

  const toolResult = traceEventText({
    kind: 'tool_result',
    data: {tool: 'read_file', result: {ok: true, text: '文件内容'}},
  })
  assert.match(toolResult, /"ok": true/)
  assert.match(toolResult, /文件内容/)

  const aggregated = traceEventText({
    kind: 'command',
    data: {
      count: 2,
      items: [
        {
          title: '命令结束',
          detail: 'pytest -q',
          data: {
            phase: 'completed',
            command: 'pytest -q',
            exit_code: 0,
            output: '10 passed',
          },
        },
        {
          title: '命令结束',
          detail: 'ruff check .',
          data: {
            phase: 'completed',
            command: 'ruff check .',
            exit_code: 1,
            output: 'E501 line too long',
          },
        },
      ],
    },
  })
  assert.match(aggregated, /\$ pytest -q/)
  assert.match(aggregated, /10 passed/)
  assert.match(aggregated, /\$ ruff check \./)
  assert.match(aggregated, /exit code: 1/)
  assert.match(aggregated, /E501 line too long/)
  assert.equal(
    traceEventLabel({kind: 'tool_call', title: '工具调用: read_file', data: {}}),
    '工具调用 · read_file',
  )

  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/main-agents.css', import.meta.url), 'utf8')
  assert.match(source, /appendTraceEvents\(old, incoming\)/)
  assert.match(source, /cache: 'no-store'/)
  assert.match(source, /const hasMore = Boolean\(data\.more && incoming\.length\)/)
  assert.match(source, /const displayed = timelineEvents\.slice\(-visible\)/)
  assert.match(source, /const timelineRows = groupActivityTimeline\(displayed\)/)
  assert.match(source, /row\.type === 'activity'[\s\S]*?events: row\.items/)
  assert.match(source, /traceNarrativeText\(row\.item\)/)
  assert.match(source, /className: 'ma-child-timeline'/)
  assert.match(source, /displayed\.length > 0 && h\('div', \{className: 'ma-child-timeline'\},[\s\S]*?h\(ActivityGroup, \{/)
  assert.doesNotMatch(source, /className: 'ma-child-log'/)
  assert.match(css, /\.ma-child-timeline/)
  assert.match(css, /\.ma-trace-empty/)
})

test('时间线保留完整 task_states，历史子任务不会从会话树消失', () => {
  const merged = mergeTimeline(
    {context_packet: {tasks: [{id: 'old-task'}], task_states: {oldTask: {id: 'old-task', status: 'running'}}}},
    {
      tasks: [{id: 'new-task'}],
      task_states: {
        'old-task': {id: 'old-task', status: 'done'},
        'new-task': {id: 'new-task', status: 'running'},
      },
    },
  )
  assert.deepEqual(merged.context_packet.tasks, [{id: 'new-task'}])
  assert.equal(merged.context_packet.task_states['old-task'].status, 'done')
  assert.equal(merged.context_packet.task_states['new-task'].status, 'running')

  const unchanged = mergeTimeline(merged, {status: 'running'})
  assert.equal(unchanged.context_packet.task_states['old-task'].status, 'done')
})

test('协作工作台子 Agent 可进入主 Agent 子会话查看执行过程', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const collab = readFileSync(new URL('./collab-flow/index.jsx', import.meta.url), 'utf8')
  assert.match(source, /onOpenSubAgent: \(agentId, taskId\)/)
  assert.match(source, /pendingTraceRef\.current = String\(taskId\)/)
  assert.match(collab, /parentAgent: node\.data\?\.parentAgent/)
  assert.match(collab, /进入子会话/)
})

test('列表与时间线乱序返回时使用较新的会话状态，保留消息和列表摘要', () => {
  const queued = {id: 'a', state_revision: 1, status: 'queued', run_status: 'queued', queue_status: 'queued', last_message: {}}
  const running = {id: 'a', state_revision: 2, status: 'running', run_status: 'starting', messages: []}
  const selected = mergeSelectedAgent(queued, running)
  assert.equal(activityOf(selected).label, '执行中')
  assert.equal(runStatusOf(selected).label, '启动中')
  assert.equal(selected.last_message, queued.last_message)
  const retry = mergeSelectedAgent({...queued, state_revision: 3}, running)
  assert.equal(activityOf(retry).label, '排队中')
  assert.equal(retry.messages, running.messages)
  assert.equal(activityOf(mergeSelectedAgent(queued, {...running, state_revision: 4, status: 'error', run_status: 'failed'})).busy, false)
  const same = mergeSelectedAgent({...queued, queue_status: 'running'}, {id: 'a', state_revision: 1, status: 'queued'})
  assert.equal(activityOf(same).key, 'running')
})

test('调度已启动或主会话已执行时清除滞后的排队提示', () => {
  for (const agent of [
    {status: 'queued', run_status: 'queued', queue_status: 'running'},
    {status: 'running', run_status: 'waiting_tasks', queue_status: 'queued'},
    {status: 'queued', run_status: 'running', queue_status: 'queued'},
  ]) {
    assert.equal(activityOf(agent).key, 'running')
    assert.notEqual(runStatusOf(agent).label, '排队中')
  }
})

test('左侧状态、输入区提示与队列状态保持一致', () => {
  assert.deepEqual(activityOf({status: 'queued', run_status: 'queued', queue_status: 'queued'}), {
    key: 'queued', busy: true, cancelling: false, label: '排队中', tone: 'busy', hint: '已进入执行队列，等待空闲执行位',
  })
  assert.deepEqual(activityOf({status: 'running', run_status: 'cancelling', queue_status: 'cancelling'}), {
    key: 'cancelling', busy: true, cancelling: true, label: '取消中', tone: 'busy', hint: '正在取消执行',
  })
  assert.equal(activityOf({status: 'running', run_status: 'running', queue_status: 'completed'}).busy, false)
  assert.equal(activityOf({status: 'running', run_status: 'running', queue_status: 'failed'}).label, '执行失败')
  assert.equal(activityOf({status: 'waiting', run_status: 'completed', queue_status: 'completed'}).busy, false)
  assert.equal(runStatusOf({status: 'running', run_status: 'idle', queue_status: 'running'}).label, '运行中')
  assert.equal(runStatusOf({status: 'queued', run_status: 'queued', queue_status: 'completed'}).label, '已完成')
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  assert.match(source, /const state = archived \? \{label: '已归档', tone: 'idle'\} : activityOf\(agent\)/)
  assert.match(source, /const selectedActivity = activityOf\(selected\)/)
  assert.match(source, /selectedActivity\.key === 'queued' \? '已进入执行队列'/)
  assert.match(source, /cancellingNow \? '取消中…' : '取消执行'/)
})

test('同一次命令失败只统计一次，主子任务交错和重复执行互不干扰', () => {
  const command = {kind: 'command', data: {exit_code: 2}}
  const result = {kind: 'tool_result', data: {name: 'run_command', result: {ok: false, exit_code: 2}}}
  const child = {...command, task_id: 'child'}
  const retry = {...command}
  const failures = failedEvents([command, child, result, {...result, task_id: 'child'}, retry, result])
  assert.deepEqual([...failures], [command, child, retry])
  assert.equal(failedEvents([result]).size, 1)
  assert.equal(failedEvents([command, {...result, turn_message_id: 'next'}]).size, 2)
  assert.equal(failedEvents([{kind: 'error'}, {kind: 'tool_result', data: {result: {ok: false}}}]).size, 2)
})

test('主 Agent 消息按时间稳定排序，命令和输出保持发生顺序', () => {
  const messages = [
    {id: 'late', created: '2026-12-23T10:00:03+00:00'},
    {id: 'tie-a', created: '2026-12-23T10:00:02+00:00'},
    {id: 'first', created: '2026-12-23T10:00:01+00:00'},
    {id: 'tie-b', created: '2026-12-23T10:00:02+00:00'},
  ]
  assert.deepEqual(orderMessagesChronologically(messages).map(item => item.id), [
    'first', 'tie-a', 'tie-b', 'late',
  ])
})

test('会话页不再把执行过程和子 Agent 固定挂在底部', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/main-agents.css', import.meta.url), 'utf8')
  assert.match(source, /const groupedMessages = groupLogMessages\(orderedMessages, events\)/)
  assert.match(source, /function groupLogMessages[\s\S]*?groupActivityTimeline\(messages/)
  assert.match(source, /if \(segment\.type === 'activity'\)[\s\S]*?entries: segment\.items/)
  assert.doesNotMatch(source, /appendTurnActivity|legacyByTurn/)
  assert.match(source, /groupedMessages\.map/)
  assert.match(source, /orderMessagesChronologically\(messages\)/)
  assert.match(source, /h\(ActivityGroup, \{/)
  assert.match(source, /event === 'subtask_status'/)
  assert.match(source, /h\(SubtaskStatusEvent/)
  assert.doesNotMatch(source, /h\(EventSummary/)
  assert.doesNotMatch(source, /className: 'ma-task-board'/)
  assert.doesNotMatch(source, /ma-chat-panel-tools/)
  assert.match(css, /\.ma-subtask-event/)
})

test('子任务当前状态优先任务表，缺失任务记录时回退最新历史快照', () => {
  const queued = {id: 'queued', metadata: {event: 'subtask_status', task_id: 'task-a', status: 'queued'}}
  const running = {id: 'running', metadata: {event: 'subtask_status', task_id: 'task-a', status: 'running'}}
  const done = {id: 'done', metadata: {event: 'subtask_status', task_id: 'task-a', status: 'done'}}

  assert.equal(currentSubtaskStatus({id: 'task-a', status: 'done'}, [queued, running, done]), 'done')
  assert.equal(currentSubtaskStatus({id: 'task-a', status: 'done'}, [running]), 'done')
  assert.equal(currentSubtaskStatus(null, [queued, running]), 'running')
  assert.equal(currentSubtaskStatus({id: 'task-a'}, [queued, running]), 'running')
  assert.equal(currentSubtaskStatus(null, []), 'queued')
})

test('同一 task_id 的子任务状态只聚合为一个当前入口，不向卡片传历史', () => {
  const status = (id, task_id, value, created) => ({
    id, created, metadata: {event: 'subtask_status', task_id, status: value},
  })
  const messages = [
    status('a-queued', 'task-a', 'queued', '2026-12-24T01:00:00Z'),
    {id: 'unrelated', metadata: {event: 'run_error'}},
    status('a-running', 'task-a', 'running', '2026-12-24T01:01:00Z'),
    status('a-done', 'task-a', 'done', '2026-12-24T01:02:00Z'),
    status('b-running', 'task-b', 'running', '2026-12-24T01:03:00Z'),
    status('legacy', '', 'failed', '2026-12-24T01:04:00Z'),
  ]

  const groups = groupSubtaskStatusMessages(messages)
  assert.equal(groups.length, 3)
  assert.deepEqual(groups[0].messages.map(item => item.id), ['a-queued', 'a-running', 'a-done'])
  assert.equal(groups[0].latest.id, 'a-done')
  assert.equal(groups[1].taskId, 'task-b')
  assert.equal(groups[2].taskId, '')

  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  assert.match(source, /groupSubtaskStatusMessages\(messages\)/)
  assert.match(source, /subtask\?\.latest === message/)
  assert.doesNotMatch(source, /history: subtask\.messages/)
  assert.match(source, /currentSubtaskStatus\(task, \[message\]\)/)
  assert.doesNotMatch(source, /meta\.status \|\| task\?\.status/)
})

test('超出最近任务列表的子任务仍使用后端任务表当前状态', () => {
  const recent = [{id: 'task-new', status: 'running'}]
  const states = {
    'task-old': {id: 'task-old', title: '旧任务', status: 'done', error: ''},
    'task-new': {id: 'task-new', title: '新任务', status: 'failed', error: '不应覆盖'},
  }
  const index = indexSubtaskTasks(recent, states)
  assert.equal(index.get('task-new').status, 'running')
  assert.equal(index.get('task-old').status, 'done')
  assert.equal(index.get('task-old').title, '旧任务')
})

test('Codex 运行中的补充消息提示直接接入当前主对话', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  assert.match(source, /result\.delivery === 'steer'/)
  assert.match(source, /补充消息已提交，将直接接入当前对话/)
  assert.match(source, /selected\?\.harness_type === 'codex_app_server'/)
  assert.match(source, /输入补充消息，将直接接入当前主对话/)
  assert.match(source, /待接入消息/)
})

test('主 Agent 拆分 Commit 与 PR，并按真实差异生成提交和 PR 内容', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  assert.match(source, /commit-preview/)
  assert.match(source, /\/main-agents\/\$\{encodeURIComponent\(agentId\)\}\/commit/)
  assert.match(source, /main-agents\/\$\{encodeURIComponent\(agentId\)\}\/accept/)
  assert.match(source, /当前工作树未提交的改动/)
  assert.match(source, /confirm_main_worktree/)
  assert.match(source, /当前为仓库主工作树/)
  assert.match(source, /我已确认只提交本次需求相关改动/)
  assert.match(source, /结合最近对话与当前工作树未提交的改动生成 Commit 标题和说明/)
  assert.match(source, /临时只读分析，不写入原对话/)
  assert.match(source, /结合最近对话与当前分支相对/)
  assert.match(source, /背景、改动内容、兼容性说明与验证结果/)
  assert.match(source, /requirementStateOf\(selected\)/)
  assert.doesNotMatch(source, /验收通过/)
  assert.doesNotMatch(source, /\/submit-pr/)
  assert.doesNotMatch(source, /setAcceptedNotice/)
  assert.doesNotMatch(source, /交付与集成/)
  assert.doesNotMatch(source, /\/delivery/)
  assert.doesNotMatch(source, /\/integration/)
})

test('Commit 与 PR 后台提交、完成提示、失败重试和防并发形成闭环', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const shell = readFileSync(new URL('./dist/shell.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/main-agents.css', import.meta.url), 'utf8')
  const commitSubmit = source.slice(
    source.indexOf('function submitCommit('),
    source.indexOf('async function openAcceptance('),
  )
  const acceptSubmit = source.slice(
    source.indexOf('function submitAcceptance('),
    source.indexOf('function selectAgent('),
  )

  assert.match(commitSubmit, /startPreviewSubmit\('commit', agentId\)/)
  assert.match(commitSubmit, /getPreview\('accept', agentId\)\.submitting/)
  assert.doesNotMatch(commitSubmit, /await request/)
  assert.doesNotMatch(commitSubmit, /clearPreview/)
  assert.match(commitSubmit, /finishPreviewSubmit\('commit', agentId, \{notice\}\)/)
  assert.match(commitSubmit, /failPreviewSubmit\('commit', agentId, message\)/)
  assert.match(commitSubmit, /mountedRef\.current/)
  assert.match(commitSubmit, /Promise\.allSettled\(\[loadDetail\(agentId\), loadAgents\(agentId, true\)\]\)/)

  assert.match(acceptSubmit, /startPreviewSubmit\('accept', agentId\)/)
  assert.match(acceptSubmit, /getPreview\('commit', agentId\)\.submitting/)
  assert.doesNotMatch(acceptSubmit, /await request/)
  assert.doesNotMatch(acceptSubmit, /clearPreview/)
  assert.match(acceptSubmit, /finishPreviewSubmit\('accept', agentId, \{notice\}\)/)
  assert.match(acceptSubmit, /failPreviewSubmit\('accept', agentId, message\)/)
  assert.match(acceptSubmit, /mountedRef\.current/)

  assert.match(source, /consumeCompletedPreviewNotices\(selectedId\)/)
  assert.match(source, /setNotice\(completedNotices\.map\(item => item\.notice\)\.join\('；'\)\)/)
  assert.match(source, /if \(requestedView !== 'collab'\) \{[\s\S]*?consumeCompletedPreviewNotices\(selectedId\)/)
  assert.match(source, /entry\.state\.ready && !entry\.state\.completed && !entry\.state\.submitting/)
  assert.match(source, /const previewSubmitting = commitBusy \|\| acceptBusy/)
  assert.match(source, /previewSubmitting \|\| \(!content && readyIds\.length === 0\)/)
  assert.match(source, /正在后台提交 Commit\/PR，完成后可继续发送消息/)
  assert.match(source, /previewSubmitting \? '后台提交中…'/)

  assert.match(source, /if \(current\.ready && current\.errorKind === 'submit'\) \{[\s\S]*?updatePreview\('commit', agentId, \{open: true\}\)/)
  assert.match(source, /if \(current\.ready && current\.errorKind === 'submit'\) \{[\s\S]*?updatePreview\('accept', agentId, \{open: true\}\)/)
  assert.match(source, /commitPreviewState\.errorKind === 'submit' && commitPreviewState\.error/)
  assert.match(source, /acceptPreviewState\.errorKind === 'submit' && acceptPreviewState\.error/)
  assert.match(source, /className:'ma-submit-error'/)

  assert.match(source, /disabled:busy \|\| archived \|\| selected\.workspace_released \|\| commitPreviewBusy \|\| commitBusy \|\| acceptBusy/)
  assert.match(source, /disabled:busy \|\| archived \|\| selected\.workspace_released \|\| acceptPreviewBusy \|\| acceptBusy \|\| commitBusy/)
  assert.match(source, /commitPreviewBusy \? '生成 Commit 文案…' : commitBusy \? 'Commit 提交中…' : 'Commit'/)
  assert.match(source, /acceptPreviewBusy \? '生成 PR 文案…' : acceptBusy \? 'PR 提交中…' : 'PR'/)
  assert.match(source, /commitBusy \? '提交中…' : '确认 Commit'/)
  assert.match(source, /acceptBusy \? '提交中…' : acceptPreview\?\.matched/)

  assert.match(shell, /import \{subscribePreviewEvents\} from '\.\/main-agent-previews\.js'/)
  assert.match(shell, /subscribePreviewEvents\(event => \{[\s\S]*?if \(page === 6 && mainAgentView !== 'collab'\) return[\s\S]*?setPreviewNotice\(\{\.\.\.event\}\)/)
  assert.match(shell, /previewNotice && page!==6 && h\('div'/)
  assert.match(shell, /fp-agent-notice ' \+ \(previewNotice\.tone === 'error' \? 'error' : 'success'\)/)
  assert.match(shell, /openMainAgent\(target, true\)/)
  assert.match(shell, /setPreviewNotice\(null\)/)
  assert.match(shell, /fp-agent-notice-close/)
  assert.match(shell, /aria-label':'关闭提示'/)
  assert.match(css, /\.ma-submit-error\s*\{/)
  assert.match(css, /\.fp-agent-notice\s*\{/)
  assert.match(css, /\.fp-agent-notice\.success\s*\{/)
  assert.match(css, /\.fp-agent-notice\.error\s*\{/)
  assert.match(css, /\.fp-agent-notice-main\s*\{/)
  assert.match(css, /\.fp-agent-notice-close\s*\{/)
  assert.match(css, /bottom: 132px/)
})

test('主 Agent 会话可切换完全访问权限并明确提示风险', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/main-agents.css', import.meta.url), 'utf8')
  assert.match(source, /\/main-agents\/\$\{selectedId\}\/permissions/)
  assert.match(source, /当前会话权限/)
  assert.match(source, /完全访问/)
  assert.match(source, /完全访问将允许主 Agent 读取和修改当前 Worktree 以外的文件/)
  assert.match(source, /permissionModes = selected\?\.execution_modes/)
  assert.match(source, /ma-permission-choice mode-\$\{selected\.execution_mode/)
  assert.match(source, /完全访问可读写 Worktree 外的文件/)
  assert.match(css, /\.ma-composer-settings \.mode-full/)
})

test('主 Agent 页面提供 1–15 全局并发上限调节', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/main-agents.css', import.meta.url), 'utf8')
  assert.match(source, /Array\.from\(\{length: 15\}/)
  assert.match(source, /\/scheduler\/config/)
  assert.match(source, /method: 'PUT'/)
  assert.match(source, /onValueChange: updateConcurrencyLimit/)
  assert.match(source, /调度并发上限/)
  assert.match(source, /最高 15/)
  assert.match(source, /ma-concurrency-control/)
  assert.match(css, /\.ma-concurrency-control/)
})

test('提交 PR 后仍可继续 Commit 并重新打开完整 PR 预览', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  assert.match(source, /selected\.requirement_status !== 'done'/)
  assert.doesNotMatch(source, /!\['ready', 'done'\]\.includes\(selected\.requirement_status\)/)
  assert.match(source, /async function openAcceptance\(\)/)
  assert.match(source, /acceptance-preview/)
  assert.match(source, /generated_by/)
  assert.match(source, /重新读取最近对话与当前分支相对/)
  assert.match(source, /将更新现有 PR/)
})

test('PR 提交后显示待合并，后续新对话完成仍切回等待发送', () => {
  assert.deepEqual(statusOf({status: 'done', requirement_status: 'ready'}), {
    label: '待合并', tone: 'merge',
  })
  assert.deepEqual(statusOf({status: 'done', requirement_status: 'done'}), {
    label: '已完成', tone: 'ready',
  })
  assert.deepEqual(statusOf({status: 'waiting', requirement_status: 'ready'}), {
    label: '等待发送', tone: 'ready',
  })
})

test('等待发送置顶、待合并置底，其余会话保持原有顺序', () => {
  const agents = [
    {id: 'running', status: 'running', requirement_status: 'doing'},
    {id: 'merge-a', status: 'done', requirement_status: 'ready'},
    {id: 'done', status: 'done', requirement_status: 'done'},
    {id: 'merge-b', status: 'done', requirement_status: 'ready'},
    {id: 'waiting-a', status: 'waiting', requirement_status: 'ready'},
    {id: 'waiting-b', status: 'waiting', requirement_status: 'doing'},
  ]
  assert.deepEqual(orderAgentsForDisplay(agents).map(agent => agent.id), [
    'waiting-a', 'waiting-b', 'running', 'done', 'merge-a', 'merge-b',
  ])
  assert.deepEqual(agents.map(agent => agent.id), [
    'running', 'merge-a', 'done', 'merge-b', 'waiting-a', 'waiting-b',
  ])
})

test('静默轮询保留当前选择，只有首次加载或主动操作才回退到第一项', () => {
  const agents = [
    {id: 'first', status: 'running'},
    {id: 'second', status: 'running'},
  ]
  const reordered = [
    {id: 'first', status: 'running'},
    {id: 'second', status: 'waiting'},
  ]
  assert.equal(chooseAgentId(reordered, {selectedId: 'first', silent: true}), 'first')
  assert.equal(chooseAgentId(agents, {selectedId: 'second', silent: true}), 'second')
  assert.equal(chooseAgentId([agents[0]], {selectedId: 'second', silent: true}), 'second')
  assert.equal(chooseAgentId(agents, {selectedId: 'missing', silent: false}), 'first')
  assert.equal(chooseAgentId(agents, {selectedId: '', silent: true}), 'first')
  assert.equal(chooseAgentId([], {selectedId: 'second', silent: false}), '')
})

test('主 Agent 标题栏可打开当前工作树，交付文件不再单列资源管理器按钮', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const header = source.slice(source.indexOf("className:'ma-session-head'"), source.indexOf('selected.can_cleanup'))
  assert.match(header, /selected\??\.workspace_exists && h\(Button/)
  assert.match(header, /openDeliverable\(\{path: selected\.worktree_path\}, 'reveal'\)/)
  assert.doesNotMatch(source, /ma-deliverable-reveal|onReveal/)
  assert.match(source, /openDeliverable\((activeDeliverableMenu|deliverableMenu)\.item, 'reveal'\)/)
})

test('只有已合并、已完成且空闲的目标进入工作树和对话清除范围', () => {
  const workspace = {
    can_cleanup: true,
    requirement_status: 'done',
    requirement_pr_state: 'merged',
    workspace_exists: true,
    workspace_released: false,
    status: 'waiting',
  }
  assert.equal(isCompletedWorkspace(workspace), true)
  assert.equal(isCompletedConversation(workspace), false)
  assert.equal(isCompletedWorkspace({...workspace, requirement_status: 'ready'}), false)
  assert.equal(isCompletedWorkspace({...workspace, requirement_pr_state: 'open'}), false)
  assert.equal(isCompletedWorkspace({...workspace, status: 'running'}), false)
  const conversation = {
    ...workspace,
    can_cleanup: false,
    workspace_exists: false,
    workspace_released: true,
    can_clear_conversation: true,
  }
  assert.equal(isCompletedConversation(conversation), true)
  assert.equal(isCompletedConversation({
    ...conversation,
    workspace_exists: false,
    workspace_released: false,
  }), true)
  assert.equal(isCompletedConversation({...conversation, status: 'running'}), false)
})

test('主 Agent 提供单次直接清除和带一次确认的批量清除入口', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  assert.match(source, /一键清除已完成工作树/)
  assert.match(source, /一键清除已完成对话/)
  assert.match(source, /移除工作树目录及 Git 工作树登记/)
  assert.match(source, /对话记录不可恢复/)
  assert.doesNotMatch(source, /确认移除工作树/)
  assert.match(source, /preview: previewPromptFor\(agent\.id\),\s+clearing: cleaning \|\| Boolean\(batchCleanup\),/)
  assert.match(source, /\/main-agents\/cleanup\/worktrees/)
  assert.match(source, /\/main-agents\/cleanup\/conversations/)
})

test('子任务路由将执行器和模型分开配置，并保留备选模型', () => {
  const source = readFileSync(new URL('./dist/main-agent-rules.js', import.meta.url), 'utf8')
  assert.match(source, /function routeExecutorLabel\(item\)/)
  assert.match(source, /function routeModelOptions\(item\)/)
  assert.match(source, /执行器与模型独立配置；模型不受主 Agent 当前模型限制/)
  assert.match(source, /models:\s*routeModelOptions\(preferredExecutor\)/)
  assert.match(source, /label: '备用模型'/)
  assert.match(source, /reasoning_effort: ref\.reasoning_effort \|\| ''/)
  assert.match(source, /onRemoveFallback\(index\)/)
})

test('全局硬约束可配置未完成子任务上限', () => {
  const source = readFileSync(new URL('./dist/main-agent-rules.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/main-agent-rules.css', import.meta.url), 'utf8')
  assert.match(source, /未完成子任务上限/)
  assert.match(source, /max_unfinished_tasks/)
  assert.match(source, /执行中与排队中合计/)
  assert.match(css, /\.mar-capacity-input/)
})

test('主 Agent 同步 CLI 提问选项并支持一键回答', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/main-agents.css', import.meta.url), 'utf8')
  assert.match(source, /selected\?\.pending_questions/)
  assert.match(source, /UserInputRequestCard/)
  assert.match(source, /AsyncQuestionChoices/)
  assert.match(source, /message\.metadata\?\.questions/)
  assert.match(source, /\/user-input\/\$\{encodeURIComponent\(promptId\)\}\/answer/)
  assert.match(source, /onClick: \(\) => chooseOption\(question, option\)/)
  assert.match(source, /onChoose: sendQuickReply/)
  assert.match(source, /messageIndex > lastUserMessageIndex/)
  assert.match(source, /const sent = await onChoose\(content\)/)
  assert.match(source, /if \(sent\) setSubmitted\(true\)/)
  assert.match(css, /\.ma-question-option/)
  assert.match(css, /\.ma-question-card/)
})

test('会话归档与恢复只修改目标摘要，不夹带详情字段', () => {
  const items = [
    {id: 'a', archived: false, archived_at: '', title: 'A', last_message: {content: 'keep'}},
    {id: 'b', archived: true, archived_at: 'before', title: 'B'},
  ]
  const archived = updateAgentArchived(items, 'a', true, {
    archived_at: '2026-12-24T01:02:03Z',
    updated: '2026-12-24T01:02:03Z',
    messages: [{id: 'must-not-enter-summary'}],
  })
  assert.equal(archived[0].archived, true)
  assert.equal(archived[0].archived_at, '2026-12-24T01:02:03Z')
  assert.equal(archived[0].updated, '2026-12-24T01:02:03Z')
  assert.equal(archived[0].messages, undefined)
  assert.equal(archived[1], items[1])
  const restored = updateAgentArchived(archived, 'a', false)
  assert.equal(restored[0].archived, false)
  assert.equal(restored[0].archived_at, '')
})

test('删除当前会话选择相邻会话，失败按原位置恢复', () => {
  const before = [
    {id: 'a', archived: false},
    {id: 'b', archived: false},
    {id: 'c', archived: false},
  ]
  const after = removeAgentById(before, 'b')
  assert.equal(nextSelectionAfterListChange(before, after, 'b', false), 'c')
  assert.equal(nextSelectionAfterListChange(before, after, 'a', false), 'a')
  const restored = restoreAgentAt(after, 1, before[1])
  assert.deepEqual(restored.map(item => item.id), ['a', 'b', 'c'])
  const lastRemoved = removeAgentById(before, 'c')
  assert.equal(nextSelectionAfterListChange(before, lastRemoved, 'c', false), 'b')
  const only = [{id: 'only', archived: false}]
  assert.equal(nextSelectionAfterListChange(only, [], 'only', false), '')
})

test('归档当前会话后从已归档列表邻选，恢复后保持用户最新选择', () => {
  const before = [
    {id: 'a', archived: true},
    {id: 'b', archived: true},
    {id: 'c', archived: false},
  ]
  const after = updateAgentArchived(before, 'a', false)
  assert.equal(nextSelectionAfterListChange(before, after, 'a', true), 'b')
  const expected = {selectionRevision: 4, tab: true, selectedId: 'b'}
  assert.equal(canRestoreAgentSelection({...expected}, expected), true)
  assert.equal(canRestoreAgentSelection({...expected, selectedId: 'c'}, expected), false)
  assert.equal(canRestoreAgentSelection({...expected, tab: false}, expected), false)
  assert.equal(canRestoreAgentSelection({...expected, selectionRevision: 5}, expected), false)
})

test('静默列表合并保留现有顺序，新增会话追加且不覆盖页面状态', () => {
  const current = [
    {id: 'a', status: 'running', archived: false},
    {id: 'removed', status: 'waiting', archived: false},
  ]
  const incoming = [
    {id: 'new', status: 'waiting', archived: false},
    {id: 'a', status: 'done', archived: false},
  ]
  assert.deepEqual(
    mergeAgentList(current, incoming, true).map(item => [item.id, item.status]),
    [['a', 'done'], ['new', 'waiting']],
  )
})

test('列表旧响应和乱序响应不会覆盖更新后的列表', () => {
  const gate = {revision: 0, issued: 0, applied: 0}
  const oldRequest = beginAgentListRequest(gate)
  invalidateAgentListRequests(gate)
  const freshRequest = beginAgentListRequest(gate)
  assert.equal(acceptAgentListResponse(gate, oldRequest), false)
  assert.equal(acceptAgentListResponse(gate, freshRequest), true)

  const first = beginAgentListRequest(gate)
  const second = beginAgentListRequest(gate)
  assert.equal(acceptAgentListResponse(gate, second), true)
  assert.equal(acceptAgentListResponse(gate, first), false)
})

test('会话操作不再重载完整列表，滚动缓存会限制在有效范围', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const actions = source.slice(
    source.indexOf('function switchArchiveView'),
    source.indexOf('async function deleteAgent'),
  )
  assert.doesNotMatch(actions, /loadAgents\(/)
  assert.match(actions, /updateAgentArchived\(before, agent\.id, nextArchived\)/)
  assert.match(actions, /removeAgentById\(before, agent\.id\)/)
  assert.match(actions, /restoreAgentAt\(agentsRef\.current, index, previous\)/)
  assert.match(actions, /canRestoreAgentSelection\(/)
  assert.match(source, /scrollByTabRef/)
  assert.match(source, /selectedByTabRef/)
  assert.match(source, /pendingAgentActionsRef\.current\.size/)
  assert.equal(clampListScroll(360, 1000, 240), 360)
  assert.equal(clampListScroll(900, 1000, 240), 760)
  assert.equal(clampListScroll(-20, 1000, 240), 0)
})

test('主 Agent 输入框 Enter 直接接续发送，Ctrl/Cmd + Enter 等待本轮结束后排队', () => {
  const key = (overrides = {}) => ({
    key: 'Enter', ctrlKey: false, metaKey: false, shiftKey: false, altKey: false,
    repeat: false, keyCode: 13, nativeEvent: {isComposing: false}, ...overrides,
  })
  assert.equal(composerSendMode(key()), 'steer')
  assert.equal(composerSendMode(key({ctrlKey: true})), 'queue')
  assert.equal(composerSendMode(key({metaKey: true})), 'queue')
  assert.equal(composerSendMode(key({shiftKey: true})), '')
  assert.equal(composerSendMode(key({altKey: true})), '')
  assert.equal(composerSendMode(key({repeat: true})), '')
  assert.equal(composerSendMode(key({keyCode: 229})), '')
  assert.equal(composerSendMode(key({nativeEvent: {isComposing: true}})), '')
  assert.equal(composerSendMode(key({key: 'Tab'})), '')
  assert.equal(composerSendMode(null), '')
})

test('主 Agent 默认提示词以虚文字显示，空输入时 Tab 可填入', () => {
  assert.equal(DEFAULT_MAIN_AGENT_PROMPT, '实现需求，可以积极派发子agent')
  const tab = (overrides = {}) => ({
    key: 'Tab', ctrlKey: false, metaKey: false, shiftKey: false, altKey: false,
    repeat: false, nativeEvent: {isComposing: false}, ...overrides,
  })
  assert.equal(shouldFillSuggestedPrompt(tab(), ''), true)
  assert.equal(shouldFillSuggestedPrompt(tab(), '   '), true)
  assert.equal(shouldFillSuggestedPrompt(tab(), '已有内容'), false)
  assert.equal(shouldFillSuggestedPrompt(tab(), '', true), false)
  assert.equal(shouldFillSuggestedPrompt(tab({shiftKey: true}), ''), false)
  assert.equal(shouldFillSuggestedPrompt(tab({ctrlKey: true}), ''), false)
  assert.equal(shouldFillSuggestedPrompt(tab({nativeEvent: {isComposing: true}}), ''), false)
  assert.equal(shouldFillSuggestedPrompt({...tab(), key: 'Enter'}, ''), false)
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  assert.match(source, /placeholder: archived[\s\S]*?: DEFAULT_MAIN_AGENT_PROMPT/)
  assert.match(source, /setDraftText\(selectedId, DEFAULT_MAIN_AGENT_PROMPT\)/)
  assert.match(source, /const sendMode = composerSendMode\(event\)/)
  assert.match(source, /delivery: delivery === 'queue' \? 'queue' : 'steer'/)
  assert.match(source, /Enter 直接接续 · Ctrl \+ Enter 本轮结束后发送/)
  assert.match(source, /补充消息已加入排队队列，将在本轮执行结束后发送/)
})

test('主 Agent 左上角移除协作工作台和同步需求按钮及对应逻辑', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/main-agents.css', import.meta.url), 'utf8')
  assert.doesNotMatch(source, /ma-roster-head-actions/)
  assert.doesNotMatch(source, /syncRequirements/)
  assert.doesNotMatch(source, /\/main-agents\/sync/)
  assert.doesNotMatch(source, /同步已领取需求/)
  assert.doesNotMatch(source, /'同步需求'/)
  assert.doesNotMatch(css, /\.ma-roster-head-actions/)
  assert.match(source, /value: 'collab', label: '协作工作台'/)
})

test('主 Agent 三视图共用固定的右上切换器并直达资源管理器', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/main-agents.css', import.meta.url), 'utf8')
  const collabCss = readFileSync(new URL('./collab-flow/styles.css', import.meta.url), 'utf8')
  assert.match(source, /const viewSwitchItems = selected && \(selected\.executor_kind \|\| archived\)/)
  assert.match(source, /const sessionHead = h\('header'/)
  assert.match(source, /sessionHead,\s*h\(CollabWorkbenchView/)
  assert.match(source, /items: viewSwitchItems/)
  assert.equal((source.match(/className:\s*'ma-view-switch'/g) || []).length, 1)
  assert.doesNotMatch(source, /ma-collab-top-switch/)
  assert.doesNotMatch(source, /ma-view-bar/)
  assert.doesNotMatch(css, /ma-collab-top-switch/)
  assert.doesNotMatch(css, /\.ma-view-bar/)
  assert.match(source, /className: 'ma-worktree-btn'/)
  assert.match(source, /Icon\(FOLDER_ICON, 15\), h\('span', null, '打开资源管理器'\)/)
  assert.equal((source.match(/打开资源管理器/g) || []).length, 1)
  assert.match(css, /\.ma-page\s*\{[\s\S]*--ma-roster-offset: 360px;/)
  assert.match(
    css,
    /\.ma-page\.ma-view-collab \.ma-session-head\s*\{[\s\S]*margin:\s*calc\(var\(--ma-page-pad\) \+ 1px\)\s*calc\(var\(--ma-page-pad\) \+ 1px\)\s*0\s*calc\(var\(--ma-roster-offset\) \+ 1px\)/,
  )
  assert.match(
    css,
    /@media \(max-width: 740px\) \{[\s\S]*\.ma-page\.ma-view-collab \.ma-roster\s*\{[\s\S]*display:\s*flex;[\s\S]*visibility:\s*hidden;/,
  )
  assert.match(
    css,
    /@media \(max-width: 740px\) \{[\s\S]*\.ma-page\.ma-view-collab\s*\{[\s\S]*grid-template-rows:\s*auto minmax\(0, 1fr\);/,
  )
  assert.match(
    css,
    /@media \(max-width: 740px\) \{[\s\S]*\.ma-view-conversation \.ma-session-title h2\s*\{[\s\S]*font-size:\s*18px;/,
  )
  assert.match(collabCss, /\.cf-toolbar\s*\{[\s\S]*top: 14px/)
})

test('侧边聊天与冲突对话同样使用 Enter 发送，Shift + Enter 换行', () => {
  const sideChat = readFileSync(new URL('./dist/main-agent-side-chat.js', import.meta.url), 'utf8')
  const conflictChat = readFileSync(new URL('./dist/conflict-chat.js', import.meta.url), 'utf8')
  for (const source of [sideChat, conflictChat]) {
    assert.match(source, /onKeyDown: event =>/)
    assert.match(source, /event\.key !== 'Enter' \|\| event\.shiftKey/)
    assert.match(source, /event\.currentTarget\.form\?\.requestSubmit\(\)/)
    assert.doesNotMatch(source, /\(event\.ctrlKey \|\| event\.metaKey\) && event\.key === 'Enter'/)
  }
})

test('侧边聊天移除 API 模式并改为非模态持久面板', () => {
  const sideChat = readFileSync(new URL('./dist/main-agent-side-chat.js', import.meta.url), 'utf8')
  const sideChatCss = readFileSync(new URL('./dist/main-agent-side-chat.css', import.meta.url), 'utf8')
  const mainAgents = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const shell = readFileSync(new URL('./dist/shell.js', import.meta.url), 'utf8')
  assert.doesNotMatch(sideChat, /\bModal\b|apiReady|SegmentedControl|已选模型 API|value: 'api'/)
  assert.doesNotMatch(sideChat, /history: messages\.slice/)
  assert.match(sideChat, /return h\('aside'/)
  assert.match(sideChat, /subscribeSideChats/)
  assert.match(sideChat, /loadHistory\(agent\.id, request\)/)
  assert.match(sideChat, /body: JSON\.stringify\(\{content\}\)/)
  assert.doesNotMatch(mainAgents, /sideChatApiReady|setSideChatId\(''\)/)
  assert.doesNotMatch(shell, /sideChatApiReady/)
  assert.match(mainAgents, /ma-side-chat-open/)
  assert.match(mainAgents, /setSideChatId\(current => current === selected\.id \? '' : selected\.id\)/)
  assert.match(sideChatCss, /\.ma-page\.ma-side-chat-open/)
  assert.doesNotMatch(sideChatCss, /\.lg-modal/)
  assert.match(sideChatCss, /position: fixed/)
})

test('侧边聊天按 CLI 执行器开放而不限定 Codex', () => {
  const sideChat = readFileSync(new URL('./dist/main-agent-side-chat.js', import.meta.url), 'utf8')
  const mainAgents = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  assert.doesNotMatch(sideChat, /codex_app_server|Codex CLI/i)
  assert.match(sideChat, /agent\.executor_kind === 'cli'/)
  assert.doesNotMatch(mainAgents, /sideChatAvailable[\s\S]{0,300}codex_app_server/)
  assert.doesNotMatch(mainAgents, /侧边聊天仅支持.*Codex/)
  assert.match(mainAgents, /selected\.executor_kind === 'cli'/)
  assert.match(mainAgents, /currentExecutor\?\.available !== false/)
  assert.match(mainAgents, /侧边聊天需要可用且绑定工作树的 CLI 主 Agent/)
})

test('侧边聊天支持删除后按最新主对话重新创建', () => {
  const sideChat = readFileSync(new URL('./dist/main-agent-side-chat.js', import.meta.url), 'utf8')
  const sideChatCss = readFileSync(new URL('./dist/main-agent-side-chat.css', import.meta.url), 'utf8')
  const mainAgents = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  assert.match(sideChat, /async function deleteSideChat\(agentId, request\)/)
  assert.match(sideChat, /method: 'DELETE'/)
  assert.match(sideChat, /title: '删除侧边聊天'/)
  assert.match(sideChat, /confirmLabel: '删除并重建'/)
  assert.match(sideChat, /loaded: true, clearing: false/)
  assert.match(sideChat, /ma-side-chat-delete/)
  assert.match(mainAgents, /sideChatMotion\.present && activeSideChatAgent && h\(SideChat, \{[\s\S]{0,220}?confirm/)
  assert.match(mainAgents, /panelRef: sideChatMotion\.ref/)
  assert.match(sideChatCss, /\.ma-side-chat-delete/)
})

test('运行中待发送消息区分直接接入与等待本轮结束的排队消息', () => {
  assert.equal(pendingSummaryLabel([], true, true), '')
  assert.equal(pendingSummaryLabel([{delivery: 'queue'}], true, true), '排队消息（1），本轮结束后发送')
  assert.equal(pendingSummaryLabel([{delivery: 'queue'}, {}], true, true), '待发送消息（2）· 排队 1')
  assert.equal(pendingSummaryLabel([{}, {}], true, true), '待接入消息（2）')
  assert.equal(pendingSummaryLabel([{}], true, false), '待执行消息（1）')
  assert.equal(pendingSummaryLabel([{}], false, false), '待执行消息（1），发送后继续')
})

test('排队消息可单条撤销且不会替换输入框内容', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/main-agents.css', import.meta.url), 'utf8')
  assert.match(source, /pending-messages\/\$\{encodeURIComponent\(messageId\)\}/)
  assert.match(source, /message\.delivery === 'queue' && h\('button'/)
  assert.match(source, /className: 'ma-pending-cancel'/)
  assert.match(source, /method: 'DELETE'/)
  assert.match(source, /已撤销这条排队消息/)
  assert.doesNotMatch(source, /setDraftText\([^\n]*message\.content/)
  assert.match(css, /\.ma-pending-item/)
  assert.match(css, /\.ma-pending-cancel/)
})

test('主时间线共享活动折叠，子任务卡仅留摘要，TaskTrace 保留完整执行细节', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/main-agents.css', import.meta.url), 'utf8')

  assert.match(source, /import \{collectImages, groupActivityTimeline, summarizeActivities\} from '\.\/main-agent-activity\.js'/)
  assert.match(source, /summarizeActivities\(\{events(?:: items)?, messages?, agentId\}\)|summarizeActivities\(\{events: items, agentId\}\)/)
  assert.match(source, /summarizeActivities\(\{events, agentId\}\)/)

  assert.match(source, /function ImageGallery\(\{images = \[\], agentId = '', onPreview, compact = false\}\)/)
  assert.match(source, /className: `ma-image-gallery/)
  assert.match(source, /已查看 \$\{gallery\.length\} 张图像/)
  assert.match(source, /className: 'ma-gallery-strip'/)
  assert.match(source, /onClick: \(\) => onPreview\?\.\(gallery, index\)/)

  assert.match(source, /function ImageLightbox\(\{images = \[\], index = 0, agentId = '', onChange, onClose, onDownloadError\}\)/)
  assert.match(source, /event\.key === 'Escape'/)
  assert.match(source, /event\.key === 'ArrowLeft'/)
  assert.match(source, /event\.key === 'ArrowRight'/)
  assert.match(source, /onChange\?\.\(-1\)/)
  assert.match(source, /onChange\?\.\(1\)/)
  assert.match(source, /className: 'ma-lightbox-arrow ma-lightbox-arrow-prev'/)
  assert.match(source, /className: 'ma-lightbox-arrow ma-lightbox-arrow-next'/)

  assert.match(source, /function ActivityGroup\(\{/)
  assert.match(source, /已运行 \$\{summary\.commands\.length\} 条命令/)
  assert.match(source, /className: 'ma-terminal-log ma-command-log'/)
  assert.match(source, /summary\.images\.length > 0 && h\(ImageGallery, \{/)
  assert.match(source, /function TimelineEventLog[\s\S]*?return h\(ActivityGroup, \{events, messages, agentId, onPreview\}\)/)
  assert.match(source, /function ActivityLog[\s\S]*?return h\(ActivityGroup, \{events, messages: entries, agentId, onPreview\}\)/)
  const subtaskCardSource = source.slice(
    source.indexOf('function SubtaskStatusEvent'),
    source.indexOf('function AuthorizedImage'),
  )
  assert.match(subtaskCardSource, /subtaskProgressSummary\(status, events\)/)
  assert.match(subtaskCardSource, /className: 'ma-subtask-progress'/)
  assert.doesNotMatch(subtaskCardSource, /ActivityGroup/)
  assert.match(source, /function TaskTrace[\s\S]*?const timelineRows = groupActivityTimeline\(displayed\)/)
  assert.match(source, /function TaskTrace[\s\S]*?events: row\.items/)
  assert.match(source, /function TaskTrace[\s\S]*?duplicateResultIndex/)
  assert.match(source, /function TaskTrace[\s\S]*?snapshot\.error \?\s*'子 Agent · 执行失败'/)
  assert.match(source, /function TaskTrace[\s\S]*?h\(AgentReply, \{text: snapshot\.error \|\| snapshot\.result\}\)/)
  assert.match(source, /groupedMessages\.map[\s\S]*?h\(ActivityGroup, \{/)

  assert.doesNotMatch(source, /Codex 终端调用|Codex 终端结果|Codex 文件修改/)
  assert.doesNotMatch(source, /representedTurns/)

  assert.match(source, /const \[previewGallery, setPreviewGallery\] = useState\(null\)/)
  assert.match(source, /openImageGallery\(galleryImages, imageIndex\)/)
  assert.match(source, /previewGallery\?\.images\?\.length && h\(ImageLightbox, \{/)

  assert.match(css, /\.ma-gallery-strip \{[\s\S]*?overflow-x: auto/)
  assert.match(css, /\.ma-gallery-thumb-frame \{[\s\S]*?max-width: 220px;[\s\S]*?height: 92px;/)
  assert.match(css, /\.ma-gallery-thumb-img \{[\s\S]*?width: auto;/)
  assert.match(css, /\.ma-lightbox-arrow-prev/)
  assert.match(css, /\.ma-lightbox-arrow-next/)
  assert.match(css, /@media \(max-width: 740px\)[\s\S]*?\.ma-gallery-thumb-frame/)
})
