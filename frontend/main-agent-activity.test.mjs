import test from 'node:test'
import assert from 'node:assert/strict'
import {
  collectCommands,
  collectImages,
  countCommands,
  countImages,
  groupActivityTimeline,
  safeImageUrl,
  summarizeActivities,
  workspaceImageUrl,
} from './dist/main-agent-activity.js'

test('结构化命令 started 与 completed 合并为一条并覆盖完成信息', () => {
  const events = [
    {
      kind: 'command',
      actor: 'main_agent',
      task_id: 'task-1',
      turn_message_id: 'turn-1',
      data: {
        phase: 'started',
        call_id: 'call-1',
        item_id: 'item-1',
        command: 'npm test',
        output: 'partial',
      },
    },
    {
      kind: 'command',
      actor: 'main_agent',
      task_id: 'task-1',
      turn_message_id: 'turn-1',
      data: {
        phase: 'completed',
        call_id: 'call-1',
        item_id: 'item-1',
        command: 'npm test',
        output: '12 passed',
        exit_code: 0,
        status: 'completed',
      },
    },
  ]

  const commands = collectCommands({events})
  assert.equal(commands.length, 1)
  assert.equal(countCommands({events}), 1)
  assert.deepEqual(commands[0], {
    key: 'main_agent|task-1|turn-1|call:call-1',
    command: 'npm test',
    output: '12 passed',
    outputRef: null,
    status: 'completed',
    phase: 'completed',
    exitCode: 0,
    callId: 'call-1',
    itemId: 'item-1',
    actor: 'main_agent',
    taskId: 'task-1',
    turnMessageId: 'turn-1',
    order: 0,
    label: 'npm test',
  })
})

test('不同 actor、task 或 turn 的同标识命令互不混淆', () => {
  const command = (actor, taskId, turnMessageId, output) => [
    {
      kind: 'command',
      actor,
      task_id: taskId,
      turn_message_id: turnMessageId,
      data: {phase: 'started', call_id: 'shared-call', command: 'pwd'},
    },
    {
      kind: 'command',
      actor,
      task_id: taskId,
      turn_message_id: turnMessageId,
      data: {
        phase: 'completed',
        call_id: 'shared-call',
        command: 'pwd',
        output,
        exit_code: 0,
      },
    },
  ]
  const events = [
    ...command('main_agent', 'task-1', 'turn-1', 'main-task-1'),
    ...command('sub_agent', 'task-1', 'turn-1', 'sub-task-1'),
    ...command('main_agent', 'task-2', 'turn-1', 'main-task-2'),
    ...command('main_agent', 'task-1', 'turn-2', 'main-turn-2'),
  ]

  const commands = collectCommands({events})
  assert.equal(commands.length, 4)
  assert.deepEqual(commands.map(item => item.output), [
    'main-task-1',
    'sub-task-1',
    'main-task-2',
    'main-turn-2',
  ])
  assert.deepEqual(
    commands.map(item => [item.actor, item.taskId, item.turnMessageId]),
    [
      ['main_agent', 'task-1', 'turn-1'],
      ['sub_agent', 'task-1', 'turn-1'],
      ['main_agent', 'task-2', 'turn-1'],
      ['main_agent', 'task-1', 'turn-2'],
    ],
  )
})

test('旧式 command_call/result 配对去重，仅 result 也保留且普通 Read 不算命令', () => {
  const messages = [
    {
      id: 'call-message',
      role: 'tool',
      content: '执行命令：pytest -q',
      metadata: {
        event: 'command_call',
        item_id: 'legacy-item',
        command: 'pytest -q',
      },
    },
    {
      id: 'result-message',
      role: 'tool',
      content: '7 passed',
      metadata: {
        event: 'command_result',
        item_id: 'legacy-item',
        command: 'pytest -q',
        exit_code: 0,
        status: 'completed',
      },
    },
    {
      id: 'result-only',
      role: 'tool',
      content: 'not a git repository',
      metadata: {
        event: 'command_result',
        command: 'git status',
        exit_code: 128,
      },
    },
    {
      id: 'read-message',
      role: 'tool',
      content: 'file content',
      metadata: {
        event: 'tool_call',
        tool: 'Read',
        arguments: {file_path: 'frontend/dist/main-agents.js'},
      },
    },
  ]

  const commands = collectCommands({messages})
  assert.equal(commands.length, 2)
  assert.equal(commands[0].command, 'pytest -q')
  assert.equal(commands[0].output, '7 passed')
  assert.equal(commands[0].phase, 'completed')
  assert.equal(commands[0].itemId, 'legacy-item')
  assert.equal(commands[1].command, 'git status')
  assert.equal(commands[1].output, 'not a git repository')
  assert.equal(commands[1].exitCode, 128)
  assert.equal(commands[1].status, 'failed')

  const readEvents = [
    {kind: 'tool_call', tool: 'Read', data: {file_path: 'README.md'}},
    {kind: 'tool_call', tool: 'Write', data: {arguments: {file_path: 'output.txt'}}},
  ]
  assert.deepEqual(collectCommands({events: readEvents, messages}), commands)
})

test('兼容 tool_use/tool_result 与嵌套参数的工具命令并合并', () => {
  const events = [
    {
      type: 'tool_use',
      id: 'toolu_123',
      name: 'Bash',
      input: {command: 'git status'},
      actor: 'main_agent',
      task_id: 'task-a',
      turn_message_id: 'turn-a',
    },
    {
      type: 'tool_result',
      tool_use_id: 'toolu_123',
      content: [{type: 'text', text: 'On branch main'}],
      actor: 'main_agent',
      task_id: 'task-a',
      turn_message_id: 'turn-a',
    },
    {
      kind: 'tool_call',
      actor: 'sub_agent',
      task_id: 'task-b',
      turn_message_id: 'turn-a',
      data: {
        name: 'run_command',
        args: {command: 'go test ./...'},
      },
    },
    {
      kind: 'command',
      actor: 'sub_agent',
      task_id: 'task-b',
      turn_message_id: 'turn-a',
      data: {
        command: 'go test ./...',
        exit_code: 0,
        status: 'completed',
        output: 'ok  ./...',
      },
    },
  ]

  const commands = collectCommands({events})
  assert.equal(commands.length, 2)
  assert.equal(commands[0].command, 'git status')
  assert.equal(commands[0].output, 'On branch main')
  assert.equal(commands[0].phase, 'completed')
  assert.equal(commands[0].callId, 'toolu_123')
  assert.equal(commands[1].command, 'go test ./...')
  assert.equal(commands[1].output, 'ok  ./...')
  assert.equal(commands[1].phase, 'completed')
  assert.equal(commands[1].actor, 'sub_agent')
})

test('图片来自事件、metadata、消息附件和传入附件，并按稳定标识去重', () => {
  const input = {
    agentId: 'agent/one',
    events: [
      {
        kind: 'image',
        actor: 'main_agent',
        task_id: 'task-1',
        turn_message_id: 'turn-1',
        title: '主视图',
        data: {
          url: 'https://cdn.example/a.png?v=1',
          path: 'screens/a.png',
          attachment_id: 'att-a',
          filename: 'a.png',
          mime: 'image/png',
        },
      },
      {
        kind: 'tool_call',
        actor: 'sub_agent',
        task_id: 'task-2',
        turn_message_id: 'turn-1',
        metadata: {
          images: [
            {attachment_id: 'att-a', filename: 'duplicate-a.png'},
            {attachment_id: 'att b', filename: 'b.png'},
            {path: 'docs/c d.png', filename: 'c d.png'},
            {path: '/tmp/abs.png', filename: 'abs.png'},
          {
            path: '/worktree/inside.png',
            url: '/api/workbench/main-agents/agent%2Fone/workspace-images?path=inside.png',
            filename: 'inside.png',
          },
            {url: 'https://cdn.example/a.png?v=1', filename: 'duplicate-url.png'},
          ],
        },
      },
      {
        kind: 'image',
        actor: 'main_agent',
        data: {filename: 'missing.png'},
      },
      {
        kind: 'image',
        actor: 'main_agent',
        data: {
          url: 'data:image/png;base64,AAAA',
          attachment_id: 'att-fallback',
          filename: 'fallback.png',
        },
      },
    ],
    messages: [
      {
        id: 'message-1',
        role: 'user',
        attachments: [
          {kind: 'image', id: 'att-a', filename: 'a-again.png'},
          {kind: 'image', id: 'att b', filename: 'b-again.png'},
          {kind: 'pdf', id: 'doc-1', filename: 'doc.pdf'},
        ],
      },
    ],
    attachments: [
      {kind: 'image', id: 'att-e', filename: 'e.png', mime_type: 'image/png'},
      {kind: 'image', path: 'docs/c d.png', filename: 'c-again.png'},
      {kind: 'image', url: 'https://cdn.example/?token=base64,abc', filename: 'bad.png'},
      {kind: 'audio', id: 'audio-1', filename: 'a.mp3'},
    ],
  }

  const images = collectImages(input)
  assert.equal(images.length, 6)
  assert.equal(countImages(input), 6)
  assert.deepEqual(images.map(image => image.order), [0, 1, 2, 3, 4, 5])

  assert.equal(images[0].url, 'https://cdn.example/a.png?v=1')
  assert.equal(images[0].path, 'screens/a.png')
  assert.equal(images[0].attachmentId, 'att-a')
  assert.equal(images[0].title, '主视图')
  assert.equal(images[0].actor, 'main_agent')
  assert.equal(images[0].taskId, 'task-1')
  assert.equal(images[0].turnMessageId, 'turn-1')

  assert.equal(
    images[1].url,
    '/api/workbench/main-agents/agent%2Fone/attachments/att%20b/content',
  )
  assert.equal(images[1].actor, 'sub_agent')
  assert.equal(images[1].taskId, 'task-2')
  assert.equal(images[1].mime, 'image/png')

  assert.equal(
    images[2].url,
    '/api/workbench/main-agents/agent%2Fone/workspace-images?path=docs%2Fc%20d.png',
  )
  assert.equal(images.some(image => image.path === '/tmp/abs.png'), false)
  assert.equal(
    images[3].url,
    '/api/workbench/main-agents/agent%2Fone/workspace-images?path=inside.png',
  )
  assert.equal(
    images[4].url,
    '/api/workbench/main-agents/agent%2Fone/attachments/att-fallback/content',
  )
  assert.equal(images[4].url.includes('base64,'), false)
  assert.equal(
    images[5].url,
    '/api/workbench/main-agents/agent%2Fone/attachments/att-e/content',
  )
  assert.equal(images[5].mime, 'image/png')
})

test('safeImageUrl 与 workspaceImageUrl 拒绝危险内容并编码路径', () => {
  assert.equal(safeImageUrl('https://cdn.example/a.png'), 'https://cdn.example/a.png')
  assert.equal(
    safeImageUrl('/api/workbench/main-agents/a/attachments/b/content'),
    '/api/workbench/main-agents/a/attachments/b/content',
  )
  assert.equal(safeImageUrl('//evil.example/a.png'), '')
  assert.equal(safeImageUrl('javascript:alert(1)'), '')
  assert.equal(safeImageUrl('data:image/png;base64,AAAA'), '')
  assert.equal(safeImageUrl('https://cdn.example/a.png?token=base64,AAAA'), '')
  assert.equal(safeImageUrl('x'.repeat(5000)), '')

  assert.equal(
    workspaceImageUrl('agent/with space', '目录/图片 1.png'),
    `/api/workbench/main-agents/agent%2Fwith%20space/workspace-images?path=${encodeURIComponent('目录/图片 1.png')}`,
  )
  assert.equal(workspaceImageUrl('agent-1', '/tmp/a b.png'), '')
  assert.equal(workspaceImageUrl('agent-1', 'C:\\temp\\a.png'), '')
  assert.equal(workspaceImageUrl('agent-1', '../outside.png'), '')
  assert.equal(workspaceImageUrl('agent-1', 'screens/a.png'), '/api/workbench/main-agents/agent-1/workspace-images?path=screens%2Fa.png')
  assert.equal(workspaceImageUrl('agent-1', 'data:image/png;base64,AAAA'), '')
  assert.equal(workspaceImageUrl('', 'a.png'), '')

  const empty = collectImages({
    agentId: 'agent-1',
    events: [
      {kind: 'image', data: {filename: 'missing.png'}},
      {kind: 'image', data: {url: 'data:image/png;base64,AAAA'}},
      {kind: 'image', data: {url: 'https://cdn.example/a.png?x=base64,foo'}},
      {kind: 'image', data: {path: 'bad\u0000.png'}},
    ],
    attachments: [{kind: 'document', id: 'doc-1', filename: 'a.pdf'}],
  })
  assert.deepEqual(empty, [])

  const unavailable = collectImages({
    agentId: 'agent-1',
    events: [
      {
        kind: 'image_view',
        metadata: {
          event: 'image_view',
          images: [{path: 'C:\\temp\\outside.png', filename: 'outside.png', previewable: false}],
        },
      },
    ],
  })
  assert.deepEqual(unavailable, [])
})

test('summarizeActivities 统一分类命令、图片、工具与其他活动', () => {
  const readCall = {kind: 'tool_call', tool: 'Read', data: {file_path: 'README.md'}}
  const readResult = {kind: 'tool_result', tool: 'Read', data: {ok: true}}
  const fileChange = {
    kind: 'file_change',
    actor: 'sub_agent',
    task_id: 'task-2',
    data: {changes: [{path: 'README.md'}]},
  }
  const progress = {kind: 'progress', actor: 'main_agent', title: '正在处理'}
  const errorEvent = {
    kind: 'error',
    actor: 'sub_agent',
    task_id: 'task-2',
    data: {error: 'failed'},
  }
  const subtaskResult = {
    kind: 'text',
    actor: 'sub_agent',
    task_id: 'task-2',
    detail: '子任务完成',
    data: {event: 'subtask_result'},
  }
  const input = {
    agentId: 'agent-1',
    events: [
      {
        kind: 'command',
        actor: 'main_agent',
        task_id: 'task-1',
        turn_message_id: 'turn-1',
        data: {phase: 'started', call_id: 'call-1', command: 'npm test'},
      },
      {
        kind: 'command',
        actor: 'main_agent',
        task_id: 'task-1',
        turn_message_id: 'turn-1',
        data: {
          phase: 'completed',
          call_id: 'call-1',
          command: 'npm test',
          output: 'ok',
          exit_code: 0,
        },
      },
      readCall,
      readResult,
      fileChange,
      {
        kind: 'image',
        actor: 'main_agent',
        data: {url: 'https://cdn.example/p.png', filename: 'p.png'},
      },
      progress,
      errorEvent,
      subtaskResult,
      {kind: 'text', actor: 'main_agent', detail: '最终回答'},
      {kind: 'status', actor: 'main_agent', detail: 'running'},
      {kind: 'usage', actor: 'main_agent', data: {tokens: 10}},
      {kind: 'token', actor: 'main_agent', data: {count: 10}},
    ],
    messages: [
      {
        id: 'assistant-message',
        role: 'assistant',
        content: 'hello',
        metadata: {event: 'agent_message'},
      },
      {
        id: 'user-message',
        role: 'user',
        content: 'hi',
      },
      {
        id: 'legacy-image-message',
        role: 'tool',
        content: '查看图像：legacy.png',
        metadata: {
          event: 'image_view',
          images: [{url: 'https://cdn.example/legacy.png', filename: 'legacy.png'}],
        },
      },
      {
        id: 'attachment-message',
        role: 'user',
        content: 'see attached',
        attachments: [{kind: 'image', id: 'att-1', filename: 'attach.png'}],
      },
    ],
    attachments: [{kind: 'image', path: 'assets/passed.png'}],
  }

  const summary = summarizeActivities(input)
  assert.equal(summary.commands.length, 1)
  assert.deepEqual(summary.commands, collectCommands(input))
  assert.equal(summary.images.length, 4)
  assert.deepEqual(summary.images, collectImages(input))
  assert.deepEqual(summary.tools, [readCall, readResult, fileChange])
  assert.deepEqual(summary.other, [progress, errorEvent, subtaskResult])
  assert.equal(countCommands(input), 1)
  assert.equal(countImages(input), 4)
})

test('聚合命令事件的 data.items 会展开并按调用标识合并', () => {
  const events = [
    {
      kind: 'command',
      actor: 'main_agent',
      task_id: 'task-1',
      turn_message_id: 'turn-1',
      title: '命令执行 × 2',
      data: {
        count: 3,
        command_count: 2,
        items: [
          {
            title: '执行命令',
            detail: 'npm test',
            data: {
              phase: 'started',
              item_id: 'cmd-1',
              call_id: 'call-1',
              command: 'npm test',
            },
          },
          {
            title: '命令完成',
            detail: 'ok',
            data: {
              phase: 'completed',
              item_id: 'cmd-1',
              call_id: 'call-1',
              command: 'npm test',
              output: 'ok',
              exit_code: 0,
              status: 'completed',
            },
          },
          {
            title: '执行命令',
            detail: 'git status',
            data: {
              phase: 'completed',
              item_id: 'cmd-2',
              call_id: 'call-2',
              command: 'git status',
              output: 'clean',
              exit_code: 0,
            },
          },
        ],
      },
    },
  ]

  const commands = collectCommands({events})
  assert.equal(commands.length, 2)
  assert.deepEqual(commands.map(item => item.command), ['npm test', 'git status'])
  assert.deepEqual(commands.map(item => item.output), ['ok', 'clean'])
  assert.equal(commands[0].callId, 'call-1')
  assert.equal(commands[0].taskId, 'task-1')
  assert.equal(commands[0].turnMessageId, 'turn-1')
  assert.equal(commands[1].exitCode, 0)
  assert.equal(commands[1].status, 'completed')
  assert.equal(countCommands({events}), 2)

  const summary = summarizeActivities({events})
  assert.equal(summary.commands.length, 2)
  assert.deepEqual(summary.tools, [])
  assert.deepEqual(summary.other, [])
})

test('命令输出原文引用保留标识并回退为摘要文本', () => {
  const reference = {
    id: 'out-cmd-1',
    output_id: 'out-cmd-1',
    agent_id: 'agent-cmd-1',
    has_raw: true,
    stored: true,
    source: 'output',
    chars: 12000,
    bytes: 9000,
  }
  const events = [
    {
      kind: 'command',
      actor: 'main_agent',
      detail: '测试输出摘要',
      data: {
        phase: 'completed',
        command: 'pytest -q',
        exit_code: 0,
        status: 'completed',
        output: reference,
      },
    },
  ]

  const commands = collectCommands({events})
  assert.equal(commands.length, 1)
  assert.deepEqual(commands[0].outputRef, reference)
  assert.equal(commands[0].output, '测试输出摘要')
  assert.equal(commands[0].output.includes('out-cmd-1'), false)
})

test('时间线保留回复与连续活动分组的真实先后顺序', () => {
  const replyA = {id: 'reply-a', kind: 'text', detail: '回复 A'}
  const command = {id: 'command', kind: 'command_call', metadata: {event: 'command_call', command: 'pwd'}}
  const secondCommand = {id: 'second-command', kind: 'command_result', metadata: {event: 'command_result', command: 'git status'}}
  const tool = {id: 'tool', kind: 'tool_call', data: {tool: 'Read'}}
  const replyB = {id: 'reply-b', kind: 'text', detail: '回复 B'}
  const image = {id: 'image', kind: 'image_view', metadata: {event: 'image_view', images: []}}

  const rows = groupActivityTimeline([replyA, command, image, secondCommand, tool, replyB, image])

  assert.deepEqual(rows.map(row => (
    row.type === 'activity'
      ? ['activity', row.items.map(item => item.id)]
      : [row.type, row.item.id]
  )), [
    ['narrative', 'reply-a'],
    ['activity', ['command']],
    ['activity', ['image']],
    ['activity', ['second-command']],
    ['activity', ['tool']],
    ['narrative', 'reply-b'],
    ['activity', ['image']],
  ])
  assert.strictEqual(rows[1].items[0], command)
})

test('主会话活动消息按连续段分组且不破坏普通回复', () => {
  const replyA = {id: 'reply-a', role: 'assistant', metadata: {event: 'agent_message'}, content: '回复 A'}
  const commandCall = {id: 'command-call', role: 'tool', metadata: {event: 'command_call'}}
  const commandResult = {id: 'command-result', role: 'tool', metadata: {event: 'command_result'}}
  const imageView = {id: 'image-view', role: 'tool', metadata: {event: 'image_view'}}
  const replyB = {id: 'reply-b', role: 'assistant', metadata: {event: 'agent_message'}, content: '回复 B'}
  const tool = {id: 'tool', role: 'tool', content: '工具结果'}

  const rows = groupActivityTimeline([replyA, commandCall, commandResult, imageView, replyB, tool])

  assert.deepEqual(rows.map(row => (
    row.type === 'activity'
      ? ['activity', row.items.map(item => item.id)]
      : [row.type, row.item.id]
  )), [
    ['item', 'reply-a'],
    ['activity', ['command-call', 'command-result']],
    ['activity', ['image-view']],
    ['item', 'reply-b'],
    ['activity', ['tool']],
  ])
})
