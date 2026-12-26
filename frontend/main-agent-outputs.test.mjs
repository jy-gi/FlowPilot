import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {
  appendOutputText,
  outputOwnerId,
  outputPageUrl,
  outputReference,
} from './dist/main-agents.js'


test('日志摘要从消息元数据或事件数据中识别原文引用', () => {
  const reference = {id: 'out-1', has_raw: true, chars: 4200}
  assert.equal(outputReference({metadata: {output: reference}}), reference)
  assert.equal(outputReference({data: {output: reference}}), reference)
  assert.equal(outputReference({output: reference}), reference)
  assert.equal(outputReference({metadata: {output: {id: 'off', has_raw: false}}}), null)
  assert.equal(outputReference({metadata: {}}), null)
})


test('原文分页地址编码会话与输出标识并保持偏移量', () => {
  assert.equal(
    outputPageUrl('agent/a', {id: 'out?1'}, 800, 12000),
    '/main-agents/agent%2Fa/outputs/out%3F1?offset=800&limit=12000',
  )
  assert.equal(outputPageUrl('a', {id: 'o'}, -2, 0), '/main-agents/a/outputs/o?offset=0&limit=20000')
})


test('原文所属会话优先使用引用自带的 agent_id 并兼容旧调用方', () => {
  assert.equal(outputOwnerId({id: 'out-1', agent_id: 'agent-ref'}, 'agent-prop'), 'agent-ref')
  assert.equal(outputOwnerId({id: 'out-2'}, 'agent-prop'), 'agent-prop')
  assert.equal(outputOwnerId({id: 'out-3'}, ''), '')
  assert.equal(outputOwnerId(null, 'agent-prop'), 'agent-prop')
})


test('子 Agent 原文引用缺调用方会话标识时仍可读取主会话输出原文', () => {
  const reference = {
    id: 'out-subagent-1',
    output_id: 'out-subagent-1',
    agent_id: 'agent-main',
    has_raw: true,
    stored: true,
    source: 'output',
    chars: 4118,
  }
  const ownerId = outputOwnerId(reference, '')
  assert.equal(ownerId, 'agent-main')
  assert.equal(
    outputPageUrl(ownerId, reference, 0, 20000),
    '/main-agents/agent-main/outputs/out-subagent-1?offset=0&limit=20000',
  )
})


test('原文分页按后端 next_offset 顺序拼接且不重复摘要', () => {
  const first = {text: '第一页\n', next_offset: 4, has_more: true}
  const second = {text: '第二页', next_offset: 7, has_more: false}
  assert.equal(appendOutputText('', first), '第一页\n')
  assert.equal(appendOutputText('第一页\n', second), '第一页\n第二页')
})


test('日志原文通过弹窗预览并按会话分页读取', () => {
  const source = readFileSync(new URL('./dist/main-agents.js', import.meta.url), 'utf8')
  const outputText = source.slice(
    source.indexOf('function OutputText('),
    source.indexOf('function TimelineEventLog('),
  )
  assert.match(outputText, /function OutputText\(\{item, text, agentId, title = '查看原文'\}\)/)
  assert.match(outputText, /const ownerId = outputOwnerId\(reference, agentId\)/)
  assert.match(outputText, /if \(next && !loaded && !busy\) load\(false\)/)
  assert.match(outputText, /outputPageUrl\(ownerId, reference, offset, 20000\)/)
  assert.match(outputText, /缺少主 Agent 会话标识，无法读取原文/)
  assert.match(outputText, /!busy && loaded && !content && !problem && h\('div', \{className: 'ma-output-empty'\}, '（原文为空）'\)/)
  assert.doesNotMatch(outputText, /selectedId/)
  assert.match(outputText, /open && h\(Modal, \{/)
  assert.match(outputText, /className: 'fp-dialog ma-output-dialog'/)
  assert.match(outputText, /className: 'ma-output-dialog-pre'/)
  assert.match(outputText, /onClick: \(\) => load\(true\)/)
  assert.match(outputText, /navigator\.clipboard\.writeText\(content\)/)
  assert.match(outputText, /onClick: copyLoaded/)
  assert.doesNotMatch(outputText, /ma-output-raw/)
  assert.match(source, /function TimelineEventLog\(\{events = \[\], messages = \[\], agentId, onPreview\}\)[\s\S]*?return h\(ActivityGroup, \{events, messages, agentId, onPreview\}\)/)
  assert.match(source, /function ActivityLog\(\{entries = \[\], events = \[\], agentId, onPreview\}\)[\s\S]*?return h\(ActivityGroup, \{events, messages: entries, agentId, onPreview\}\)/)
  assert.match(source, /function TaskTrace\(\{agentId[\s\S]*?h\(ActivityGroup, \{[\s\S]*?agentId,/)
  assert.match(source, /trace && h\(TaskTrace, \{[\s\S]*?agentId: selected\.id/)
  assert.match(source, /h\(ActivityGroup, \{[\s\S]*?command\.outputRef[\s\S]*?h\(OutputText, \{[\s\S]*?agentId,/)
  assert.match(source, /function ActivityRawItem\(\{item, agentId\}\)/)
  assert.match(source, /h\(OutputText, \{[\s\S]*?item,[\s\S]*?text: logEventText\(item\)/)
  assert.match(source, /command\.outputRef[\s\S]*?h\(OutputText, \{/)
  assert.match(source, /function ToolEventMessage\(\{message, agentId\}\)/)
  assert.match(source, /h\(OutputText, \{item: message, text: detail \|\| message\.content \|\| '（无内容）', agentId, title: eventLabel\}\)/)
  assert.match(source, /function SubtaskStatusEvent\(\{message, task, events = \[\], onOpen\}\)/)
  const subtaskRenderCall = source.match(/h\(SubtaskStatusEvent, \{[\s\S]*?\n\s*\}\)/)?.[0] || ''
  assert.match(subtaskRenderCall, /events: message\.events \|\| \[\]/)
  assert.match(subtaskRenderCall, /onOpen: openThread/)
  assert.doesNotMatch(subtaskRenderCall, /history:|agentId:|onPreview:/)
  assert.match(source, /h\(ActivityGroup, \{[\s\S]*?key: message\.id,[\s\S]*?events: message\.events \|\| \[\],[\s\S]*?messages: message\.entries \|\| \[\],[\s\S]*?agentId: selectedId,[\s\S]*?onPreview: openImageGallery/)
  assert.match(source, /h\(ToolEventMessage, \{message, agentId: selectedId\}\)/)
  const subtaskCard = source.slice(
    source.indexOf('function SubtaskStatusEvent'),
    source.indexOf('function AuthorizedImage'),
  )
  assert.doesNotMatch(subtaskCard, /OutputText|outputReference|AgentReply/)
})
