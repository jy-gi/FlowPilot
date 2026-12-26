const MAX_IMAGE_REF_LENGTH = 4096

const COMMAND_KINDS = new Set(['command', 'command_call', 'command_result'])
const TOOL_KINDS = new Set(['tool_call', 'tool_result', 'tool_use', 'file_change'])
const IMAGE_KINDS = new Set(['image', 'image_view'])
const OTHER_ACTIVITY_KINDS = new Set([
  'progress',
  'error',
  'cancelled',
  'canceled',
  'warning',
  'checkpoint',
  'subtask_status',
  'subtask_summary',
  'subtask_result',
  'subtask_error',
])
const ORDINARY_KINDS = new Set([
  'text',
  'message',
  'agent_message',
  'assistant',
  'user',
  'system',
  'status',
  'usage',
  'token',
  'tokens',
  'token_usage',
  'token_usage_update',
  'thread_ready',
  'turn_started',
  'steered',
  'reasoning',
  'thought',
])
const STARTED_PHASES = new Set([
  'started',
  'start',
  'starting',
  'running',
  'in_progress',
  'inprogress',
  'pending',
  'queued',
])
const COMPLETED_PHASES = new Set([
  'completed',
  'complete',
  'finished',
  'finish',
  'done',
  'success',
  'succeeded',
  'failed',
  'failure',
  'error',
  'cancelled',
  'canceled',
  'declined',
  'exited',
])
const IMAGE_MIME_BY_EXTENSION = {
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  gif: 'image/gif',
  webp: 'image/webp',
  bmp: 'image/bmp',
  svg: 'image/svg+xml',
  avif: 'image/avif',
  tif: 'image/tiff',
  tiff: 'image/tiff',
  ico: 'image/x-icon',
}

function isObject(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function text(value) {
  if (value == null) return ''
  if (typeof value === 'string') return value.trim()
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  return ''
}

function firstText(...values) {
  for (const value of values) {
    const normalized = text(value)
    if (normalized) return normalized
  }
  return ''
}

function addValue(boxes, value) {
  if (isObject(value)) boxes.push(value)
}

function parseMaybeJson(value) {
  if (typeof value !== 'string') return value
  const source = value.trim()
  if (!source || source.length > 100000 || !source.startsWith('{') || !source.endsWith('}')) {
    return value
  }
  try {
    const parsed = JSON.parse(source)
    return isObject(parsed) ? parsed : value
  } catch {
    return value
  }
}

function valueBoxes(record) {
  const boxes = []
  addValue(boxes, parseMaybeJson(record.data))
  addValue(boxes, record.metadata)
  addValue(boxes, parseMaybeJson(record.input))
  addValue(boxes, parseMaybeJson(record.arguments))
  addValue(boxes, parseMaybeJson(record.args))
  addValue(boxes, parseMaybeJson(record.tool_input))
  addValue(boxes, parseMaybeJson(record.toolInput))
  if (isObject(record.tool)) {
    addValue(boxes, parseMaybeJson(record.tool.input))
    addValue(boxes, parseMaybeJson(record.tool.arguments))
  }
  if (isObject(record.result)) addValue(boxes, record.result)
  addValue(boxes, record)
  for (const owner of [...boxes]) {
    for (const key of ['arguments', 'args', 'input', 'payload', 'tool_input', 'toolInput']) {
      if (!(key in owner)) continue
      const nested = parseMaybeJson(owner[key])
      if (isObject(nested)) boxes.push(nested)
    }
  }
  return boxes
}

function eventNames(record) {
  const names = []
  const add = value => {
    const name = text(value).toLowerCase()
    if (name && !names.includes(name)) names.push(name)
  }
  add(record.kind)
  add(record.event)
  add(record.type)
  for (const box of [record.metadata, record.data]) {
    if (!isObject(box)) continue
    add(box.kind)
    add(box.event)
    add(box.type)
  }
  return names
}

function readField(record, keys, {allowEmpty = false} = {}) {
  for (const box of valueBoxes(record)) {
    for (const key of keys) {
      if (!(key in box)) continue
      const value = box[key]
      if (value == null) continue
      const normalized = text(value)
      if (normalized || allowEmpty) return normalized
    }
  }
  return ''
}

function normalizeCommandValue(value) {
  if (Array.isArray(value)) {
    const parts = value
      .map(item => (typeof item === 'string' ? item.trim() : text(item)))
      .filter(Boolean)
    return parts.join(' ')
  }
  if (isObject(value)) {
    return normalizeCommandValue(value.command ?? value.cmd)
  }
  return text(value)
}

function extractCommand(record) {
  for (const box of valueBoxes(record)) {
    for (const key of ['command', 'cmd', 'shell_command']) {
      if (!(key in box)) continue
      const command = normalizeCommandValue(box[key])
      if (command) return command
    }
  }
  return ''
}

function parseExitCode(value) {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null
  const source = text(value)
  if (!/^-?\d+$/.test(source)) return null
  const parsed = Number(source)
  return Number.isFinite(parsed) ? parsed : null
}

function extractExitCode(record) {
  for (const box of valueBoxes(record)) {
    for (const key of ['exit_code', 'exitCode', 'return_code', 'returnCode', 'returncode']) {
      if (!(key in box) || box[key] == null || box[key] === '') continue
      const parsed = parseExitCode(box[key])
      if (parsed !== null) return parsed
    }
  }
  return null
}

function normalizePhaseToken(value) {
  const token = text(value)
    .toLowerCase()
    .replace(/[\s-]+/g, '_')
  if (STARTED_PHASES.has(token)) return 'started'
  if (COMPLETED_PHASES.has(token)) return 'completed'
  return ''
}

function stringifyOutput(value, depth = 0) {
  if (value == null) return undefined
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  if (depth > 4) return String(value)
  if (Array.isArray(value)) {
    if (!value.length) return ''
    const parts = value
      .map(item => {
        if (isObject(item)) {
          if (typeof item.text === 'string') return item.text
          if (typeof item.content === 'string' || Array.isArray(item.content)) {
            return stringifyOutput(item.content, depth + 1)
          }
          return stringifyOutput(item, depth + 1)
        }
        return stringifyOutput(item, depth + 1)
      })
      .filter(item => item !== undefined)
    return parts.join('\n')
  }
  if (isObject(value)) {
    if (value.output !== undefined && value.output !== null) {
      return stringifyOutput(value.output, depth + 1)
    }
    if (value.content !== undefined && value.content !== null) {
      return stringifyOutput(value.content, depth + 1)
    }
    if (typeof value.text === 'string') return value.text
    if (value.stdout != null || value.stderr != null) {
      return [value.stdout, value.stderr]
        .map(part => (part == null ? '' : String(part)))
        .filter(Boolean)
        .join('\n')
    }
    try {
      return JSON.stringify(value)
    } catch {
      return String(value)
    }
  }
  return String(value)
}

function hasNonEmptyOutputField(record) {
  for (const box of valueBoxes(record)) {
    for (const key of ['output', 'aggregatedOutput', 'aggregated_output', 'stdout', 'content']) {
      if (!(key in box) || box[key] == null) continue
      if (typeof box[key] === 'string' && box[key].trim()) return true
      if (typeof box[key] !== 'string') return true
    }
  }
  return false
}

function isOutputReference(value) {
  return Boolean(
    isObject(value) &&
    value.id &&
    (value.has_raw === true || value.stored === true || value.output_id === value.id),
  )
}

function extractOutputReference(record) {
  for (const box of valueBoxes(record)) {
    for (const key of ['output', 'outputReference', 'output_reference', 'raw_output']) {
      if (isOutputReference(box[key])) return box[key]
    }
  }
  return null
}

function extractOutput(record, phase, isMessage) {
  for (const box of valueBoxes(record)) {
    for (const key of ['output', 'aggregatedOutput', 'aggregated_output', 'stdout']) {
      if (!(key in box) || box[key] == null) continue
      if (isOutputReference(box[key])) continue
      return stringifyOutput(box[key])
    }
    if ('result' in box && box.result != null) {
      if (isOutputReference(box.result)) continue
      const result = stringifyOutput(box.result)
      if (result !== undefined) return result
    }
  }
  if (record.content != null && phase === 'completed') {
    return stringifyOutput(record.content)
  }
  return undefined
}

function extractScope(record) {
  const actor = firstText(
    record.actor,
    isObject(record.data) ? record.data.actor : '',
    isObject(record.metadata) ? record.metadata.actor : '',
  ) || 'main_agent'
  const taskId = firstText(
    record.task_id,
    record.taskId,
    isObject(record.data) ? record.data.task_id : '',
    isObject(record.data) ? record.data.taskId : '',
    isObject(record.metadata) ? record.metadata.task_id : '',
    isObject(record.metadata) ? record.metadata.taskId : '',
  )
  const turnMessageId = firstText(
    record.turn_message_id,
    record.turnMessageId,
    isObject(record.data) ? record.data.turn_message_id : '',
    isObject(record.data) ? record.data.turnMessageId : '',
    isObject(record.metadata) ? record.metadata.turn_message_id : '',
    isObject(record.metadata) ? record.metadata.turnMessageId : '',
  )
  return {actor, taskId, turnMessageId}
}

function scopeKey(scope) {
  return JSON.stringify([scope.actor, scope.taskId, scope.turnMessageId])
}

function defaultCompletedStatus(exitCode) {
  if (exitCode !== null && exitCode !== 0) return 'failed'
  return 'completed'
}

function describeCommandRecord(record, sourceKind) {
  const names = eventNames(record)
  const command = extractCommand(record)
  const commandKind = names.some(name => COMMAND_KINDS.has(name))
  const toolKind = names.some(name => TOOL_KINDS.has(name))
  const role = text(record.role).toLowerCase()
  const toolContext = toolKind || role === 'tool' || Boolean(
    firstText(record.tool, isObject(record.data) ? record.data.tool : '', isObject(record.metadata) ? record.metadata.tool : ''),
  )
  const isCommandRecord = commandKind || (toolContext && Boolean(command))

  const callId = readField(record, [
    'call_id',
    'callId',
    'tool_call_id',
    'toolCallId',
    'tool_use_id',
    'toolUseId',
  ]) || (names.includes('tool_use') ? text(record.id) : '')
  const itemId = readField(record, ['item_id', 'itemId'])
  const isResultLike = names.some(name => name === 'command_result' || name === 'tool_result')
  const hasToolResultKind = names.includes('tool_result')
  const looksLikeStandaloneCommandResult = (
    !command &&
    (callId || itemId) &&
    (isResultLike || (commandKind && !names.some(name => name === 'command_call' || name === 'tool_call' || name === 'tool_use')))
  )

  if (!isCommandRecord && !looksLikeStandaloneCommandResult) return null

  const rawPhase = readField(record, ['phase'])
  const rawStatus = readField(record, ['status', 'state'])
  const exitCode = extractExitCode(record)
  let phase = normalizePhaseToken(rawPhase) || normalizePhaseToken(rawStatus)
  if (!phase) {
    if (isResultLike) phase = 'completed'
    else if (names.some(name => name === 'command_call' || name === 'tool_call' || name === 'tool_use')) phase = 'started'
    else if (exitCode !== null || hasNonEmptyOutputField(record)) phase = 'completed'
    else phase = 'started'
  }

  const isMessage = sourceKind === 'message'
  const outputReference = extractOutputReference(record)
  let output = extractOutput(record, phase, isMessage)
  if (output === undefined && outputReference) {
    output = firstText(
      record.detail,
      isObject(record.metadata) ? record.metadata.detail : '',
      isObject(record.data) ? record.data.detail : '',
    )
  }
  const status = rawStatus || (phase === 'completed' ? defaultCompletedStatus(exitCode) : 'running')
  const scope = extractScope(record)

  return {
    command,
    output,
    outputReference,
    phase,
    status,
    exitCode,
    callId,
    itemId,
    ...scope,
    scopeKey: scopeKey(scope),
    sourceSequence: -1,
    isResultLike: isResultLike || hasToolResultKind,
    potentialCompletion: !command && looksLikeStandaloneCommandResult,
  }
}

function identityKeys(info) {
  const keys = []
  if (info.callId) keys.push(`call:${info.callId}`)
  if (info.itemId) keys.push(`item:${info.itemId}`)
  return keys
}

function hasIdentity(entry) {
  return Boolean(entry.callId || entry.itemId)
}

function fillIdentity(entry, info) {
  if (!entry.callId && info.callId) entry.callId = info.callId
  if (!entry.itemId && info.itemId) entry.itemId = info.itemId
}

function commandLabel(command) {
  return command.replace(/\s+/g, ' ').trim()
}

function createCommandEntry(info, firstSequence) {
  return {
    key: '',
    firstSequence,
    command: info.command,
    output: info.output === undefined ? '' : info.output,
    outputReference: info.outputReference || null,
    status: info.status,
    phase: info.phase,
    exitCode: info.exitCode,
    callId: info.callId,
    itemId: info.itemId,
    actor: info.actor,
    taskId: info.taskId,
    turnMessageId: info.turnMessageId,
    label: commandLabel(info.command),
  }
}

function mergeStarted(entry, info) {
  fillIdentity(entry, info)
  if (entry.phase === 'completed') return
  if (info.command) {
    entry.command = info.command
    entry.label = commandLabel(info.command)
  }
  if (info.output !== undefined && !entry.output) entry.output = info.output
  if (!entry.outputReference && info.outputReference) entry.outputReference = info.outputReference
  if (info.status && !entry.status) entry.status = info.status
  if (entry.exitCode === null && info.exitCode !== null) entry.exitCode = info.exitCode
}

function mergeCompleted(entry, info) {
  fillIdentity(entry, info)
  if (info.command) {
    entry.command = info.command
    entry.label = commandLabel(info.command)
  }
  entry.phase = 'completed'
  if (info.output !== undefined) entry.output = info.output
  if (info.outputReference) entry.outputReference = info.outputReference
  entry.status = info.status || defaultCompletedStatus(info.exitCode)
  entry.exitCode = info.exitCode
}

function findCommandEntry(bucket, info) {
  if (!bucket.length) return null

  let match = null
  if (info.callId) match = bucket.find(entry => entry.callId === info.callId) || null
  if (!match && info.itemId) match = bucket.find(entry => entry.itemId === info.itemId) || null
  if (match) return match

  const candidateHasId = hasIdentity(info)
  if (info.phase === 'completed') {
    if (candidateHasId) {
      return bucket.find(entry => (
        entry.phase === 'started' &&
        entry.command === info.command &&
        !hasIdentity(entry)
      )) || null
    }
    return bucket.find(entry => entry.phase === 'started' && entry.command === info.command) || null
  }

  if (!candidateHasId) {
    return bucket.find(entry => (
      entry.phase === 'started' &&
      entry.command === info.command &&
      !hasIdentity(entry)
    )) || null
  }
  return bucket.find(entry => (
    entry.phase === 'started' &&
    entry.command === info.command &&
    !hasIdentity(entry)
  )) || null
}

function analyzeCommands(sources) {
  const entries = []
  const buckets = new Map()
  const pending = new Map()
  const consumed = new Set()
  const usedBaseKeys = new Map()

  for (const source of sources) {
    const info = describeCommandRecord(source.record, source.kind)
    if (!info) continue
    info.sourceSequence = source.sequence

    if (info.potentialCompletion) {
      const bucket = buckets.get(info.scopeKey) || []
      let match = null
      if (info.callId) match = bucket.find(entry => entry.callId === info.callId) || null
      if (!match && info.itemId) match = bucket.find(entry => entry.itemId === info.itemId) || null
      if (match) {
        mergeCompleted(match, info)
        consumed.add(source.sequence)
        continue
      }
      const candidate = {info, source, used: false}
      for (const key of identityKeys(info)) {
        if (!pending.has(key)) pending.set(key, [])
        pending.get(key).push(candidate)
      }
      continue
    }
    if (!info.command) continue

    if (!buckets.has(info.scopeKey)) buckets.set(info.scopeKey, [])
    const bucket = buckets.get(info.scopeKey)
    let entry = findCommandEntry(bucket, info)
    if (!entry) {
      entry = createCommandEntry(info, source.sequence)
      entries.push(entry)
      bucket.push(entry)
    } else if (info.phase === 'completed') {
      mergeCompleted(entry, info)
    } else {
      mergeStarted(entry, info)
    }
    consumed.add(source.sequence)

    const pendingMatches = new Set()
    for (const key of identityKeys(info)) {
      for (const candidate of pending.get(key) || []) pendingMatches.add(candidate)
    }
    for (const candidate of pendingMatches) {
      if (candidate.used) continue
      candidate.used = true
      mergeCompleted(entry, candidate.info)
      consumed.add(candidate.source.sequence)
      entry.firstSequence = Math.min(entry.firstSequence, candidate.source.sequence)
    }
  }

  entries.sort((left, right) => left.firstSequence - right.firstSequence)
  return {
    items: entries.map((entry, order) => {
      const identity = entry.callId
        ? `call:${entry.callId}`
        : entry.itemId
          ? `item:${entry.itemId}`
          : `command:${entry.command}`
      const base = `${entry.actor}|${entry.taskId}|${entry.turnMessageId}|${identity}`
      const occurrence = usedBaseKeys.get(base) || 0
      usedBaseKeys.set(base, occurrence + 1)
      return {
        key: occurrence ? `${base}#${occurrence + 1}` : base,
        command: entry.command,
        output: entry.output,
        outputRef: entry.outputReference || null,
        status: entry.status,
        phase: entry.phase,
        exitCode: entry.exitCode,
        callId: entry.callId,
        itemId: entry.itemId,
        actor: entry.actor,
        taskId: entry.taskId,
        turnMessageId: entry.turnMessageId,
        order,
        label: entry.label,
      }
    }),
    consumed,
  }
}

function cleanImageRef(value) {
  if (typeof value !== 'string' && typeof value !== 'number') return ''
  const raw = text(value)
  if (!raw || raw.length > MAX_IMAGE_REF_LENGTH) return ''
  if (/[\u0000-\u001f\u007f]/.test(raw)) return ''
  const lowered = raw.toLowerCase()
  if (lowered.startsWith('data:') || lowered.includes('base64,')) return ''
  return raw
}

export function safeImageUrl(value) {
  const raw = cleanImageRef(value)
  if (!raw) return ''
  const lowered = raw.toLowerCase()
  if (lowered.startsWith('http://') || lowered.startsWith('https://')) {
    try {
      const parsed = new URL(raw)
      return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? raw : ''
    } catch {
      return ''
    }
  }
  if (raw.startsWith('/') && !raw.startsWith('//') && !raw.startsWith('/\\')) return raw
  return ''
}

function localPathFromFileUrl(value) {
  const raw = cleanImageRef(value)
  if (!raw || !raw.toLowerCase().startsWith('file://')) return ''
  try {
    const parsed = new URL(raw)
    if (parsed.protocol !== 'file:') return ''
    if (parsed.hostname && parsed.hostname.toLowerCase() !== 'localhost') return ''
    let pathname = decodeURIComponent(parsed.pathname || '')
    if (/^\/[A-Za-z]:/.test(pathname)) pathname = pathname.slice(1)
    return pathname
  } catch {
    return ''
  }
}

function normalizeWorkspacePath(value) {
  const raw = cleanImageRef(value)
  if (!raw) return ''
  if (/^https?:\/\//i.test(raw)) return ''
  const localPath = localPathFromFileUrl(raw)
  if (localPath) return localPath
  if (/^[a-z][a-z0-9+.-]*:/i.test(raw) && !/^[a-zA-Z]:[\\/]/.test(raw)) return ''
  return raw
}

function isWorkspaceRelativePath(value) {
  const raw = cleanImageRef(value)
  if (!raw) return false
  if (/^[a-zA-Z]:[\\/]/.test(raw) || raw.startsWith('/') || raw.startsWith('\\\\')) return false
  return !raw.split(/[\\/]+/).some(segment => segment === '..')
}

function encodedAgentId(agentId) {
  const raw = text(agentId)
  if (!raw) return ''
  try {
    return encodeURIComponent(raw)
  } catch {
    return ''
  }
}

function attachmentImageUrl(agentId, attachmentId) {
  const owner = encodedAgentId(agentId)
  const id = text(attachmentId)
  if (!owner || !id) return ''
  try {
    return `/api/workbench/main-agents/${owner}/attachments/${encodeURIComponent(id)}/content`
  } catch {
    return ''
  }
}

export function workspaceImageUrl(agentId, path) {
  const owner = encodedAgentId(agentId)
  const normalizedPath = normalizeWorkspacePath(path)
  if (!owner || !normalizedPath || !isWorkspaceRelativePath(normalizedPath)) return ''
  try {
    return `/api/workbench/main-agents/${owner}/workspace-images?path=${encodeURIComponent(normalizedPath)}`
  } catch {
    return ''
  }
}

function looksLikeImageReference(value) {
  const raw = cleanImageRef(value)
  if (!raw) return false
  if (safeImageUrl(raw) || localPathFromFileUrl(raw)) return true
  if (/^[a-zA-Z]:[\\/]/.test(raw)) return true
  if (raw.startsWith('/') || raw.startsWith('./') || raw.startsWith('../') || raw.includes('/') || raw.includes('\\')) {
    return true
  }
  return /^[^\s:：]+\.(?:png|jpe?g|gif|webp|bmp|svg|avif|tiff?|ico)$/i.test(raw)
}

function imageMimeFromName(name) {
  const clean = text(name).split(/[?#]/, 1)[0]
  const match = /\.([a-z0-9]+)$/i.exec(clean)
  return match ? IMAGE_MIME_BY_EXTENSION[match[1].toLowerCase()] || '' : ''
}

function filenameFromReference(value) {
  const raw = cleanImageRef(value)
  if (!raw) return ''
  const withoutQuery = raw.split(/[?#]/, 1)[0].replace(/\\/g, '/')
  if (/\/api\/workbench\/main-agents\/.+\/attachments\/.+\/content$/.test(withoutQuery)) return ''
  const name = withoutQuery.split('/').filter(Boolean).pop() || ''
  if (!name) return ''
  try {
    return decodeURIComponent(name)
  } catch {
    return name
  }
}

function isImageAttachment(item) {
  if (typeof item === 'string') return looksLikeImageReference(item)
  if (!isObject(item)) return false
  const kind = text(item.kind).toLowerCase()
  if (kind) return kind === 'image'
  const mime = firstText(item.mime, item.mime_type, item.content_type, item.contentType).toLowerCase()
  if (mime) return mime.startsWith('image/')
  return Boolean(imageMimeFromName(firstText(item.filename, item.name, item.path, item.url)))
}

function hasImageResourceFields(item) {
  if (!isObject(item)) return false
  return [
    'url',
    'src',
    'image_url',
    'imageUrl',
    'content_url',
    'contentUrl',
    'path',
    'file_path',
    'filePath',
    'local_path',
    'localPath',
    'internal_path',
    'internalPath',
    'attachment_id',
    'attachmentId',
  ].some(key => item[key] != null && text(item[key]))
}

function hasNonEmptyCollection(value) {
  if (Array.isArray(value)) return value.length > 0
  if (isObject(value)) return Object.keys(value).length > 0
  return Boolean(text(value))
}

function addCollection(target, value, context) {
  if (value == null) return
  if (Array.isArray(value)) {
    for (const item of value) {
      if (context.attachments) {
        if (isImageAttachment(item)) target.push({item, ...context})
      } else if (typeof item === 'string') {
        if (looksLikeImageReference(item)) target.push({item, ...context})
      } else if (isObject(item)) {
        target.push({item, ...context})
      }
    }
    return
  }
  if (context.attachments) {
    if (isImageAttachment(value)) target.push({item: value, ...context})
  } else if (typeof value === 'string') {
    if (looksLikeImageReference(value)) target.push({item: value, ...context})
  } else if (isObject(value)) {
    target.push({item: value, ...context})
  }
}

function describeImage(item, context, agentId) {
  let source = item
  if (typeof source === 'string') {
    const reference = cleanImageRef(source)
    if (!reference) return null
    const safeUrl = safeImageUrl(reference)
    const path = safeUrl ? '' : normalizeWorkspacePath(reference)
    if (!safeUrl && !path) return null
    source = safeUrl ? {url: reference} : {path}
  }
  if (!isObject(source)) return null
  if (source.previewable === false) return null

  const safeUrlCandidates = [
    source.url,
    source.src,
    source.image_url,
    source.imageUrl,
    source.content_url,
    source.contentUrl,
  ]
  let safeUrl = ''
  for (const value of safeUrlCandidates) {
    const candidate = safeImageUrl(value)
    if (candidate) {
      safeUrl = candidate
      break
    }
  }
  if (!safeUrl) {
    for (const value of [
      source.path,
      source.file_path,
      source.filePath,
      source.local_path,
      source.localPath,
      source.internal_path,
      source.internalPath,
    ]) {
      if (!/^https?:\/\//i.test(text(value))) continue
      const candidate = safeImageUrl(value)
      if (candidate) {
        safeUrl = candidate
        break
      }
    }
  }

  let workspacePath = ''
  for (const value of [
    source.path,
    source.file_path,
    source.filePath,
    source.local_path,
    source.localPath,
    source.internal_path,
    source.internalPath,
  ]) {
    const candidate = normalizeWorkspacePath(value)
    if (candidate) {
      workspacePath = candidate
      break
    }
  }
  if (!workspacePath) {
    for (const value of [source.url, source.src]) {
      if (safeImageUrl(value)) continue
      const candidate = normalizeWorkspacePath(value)
      if (candidate) {
        workspacePath = candidate
        break
      }
    }
  }

  let attachmentId = firstText(source.attachment_id, source.attachmentId)
  if (!attachmentId && context.attachments) attachmentId = firstText(source.id)

  let url = safeUrl
  if (!url && attachmentId) url = attachmentImageUrl(agentId, attachmentId)
  if (!url && workspacePath) url = workspaceImageUrl(agentId, workspacePath)
  if (!url) return null

  const filename = firstText(
    source.filename,
    source.name,
    filenameFromReference(workspacePath),
    filenameFromReference(safeUrl),
  )
  const mime = firstText(
    source.mime,
    source.mime_type,
    source.content_type,
    source.contentType,
  ) || imageMimeFromName(filename || workspacePath || safeUrl)
  const title = firstText(source.title, context.title, filename)
  const scope = {
    actor: firstText(source.actor, context.actor) || 'main_agent',
    taskId: firstText(source.task_id, source.taskId, context.taskId),
    turnMessageId: firstText(
      source.turn_message_id,
      source.turnMessageId,
      context.turnMessageId,
    ),
  }

  return {
    key: '',
    url,
    path: workspacePath,
    attachmentId,
    filename,
    mime,
    title,
    ...scope,
    order: -1,
  }
}

function imageSourceCandidates(source) {
  const record = source.record
  const metadata = isObject(record.metadata) ? record.metadata : {}
  const data = isObject(record.data) ? record.data : {}
  const names = eventNames(record)
  const isImageEvent = names.some(name => IMAGE_KINDS.has(name))
  const title = firstText(record.title, data.title, metadata.title)
  const scope = extractScope(record)
  const baseContext = {
    title,
    actor: scope.actor,
    taskId: scope.taskId,
    turnMessageId: scope.turnMessageId,
  }
  const imageContext = {...baseContext, attachments: false}
  const attachmentContext = {...baseContext, attachments: true}
  const candidates = []

  if (isImageEvent) {
    if (hasImageResourceFields(data)) candidates.push({item: data, ...imageContext})
    if (hasImageResourceFields(record)) candidates.push({item: record, ...imageContext})
    addCollection(candidates, data.images, imageContext)
    addCollection(candidates, data.image, imageContext)
    addCollection(candidates, record.images, imageContext)
    addCollection(candidates, record.image, imageContext)
  }

  addCollection(candidates, metadata.images, imageContext)
  if (
    metadata.image != null &&
    (
      !hasNonEmptyCollection(metadata.images) ||
      isObject(metadata.image) ||
      Boolean(safeImageUrl(metadata.image))
    )
  ) {
    addCollection(candidates, metadata.image, imageContext)
  }

  if (!isImageEvent) {
    addCollection(candidates, data.images, imageContext)
    if (data.image != null && !hasNonEmptyCollection(data.images)) {
      addCollection(candidates, data.image, imageContext)
    }
    addCollection(candidates, record.images, imageContext)
    if (record.image != null && !hasNonEmptyCollection(record.images)) {
      addCollection(candidates, record.image, imageContext)
    }
  }

  addCollection(candidates, record.attachments, attachmentContext)
  addCollection(candidates, metadata.attachments, attachmentContext)
  addCollection(candidates, data.attachments, attachmentContext)
  return candidates
}

function canonicalPathKey(path) {
  return path
    .trim()
    .replace(/\\/g, '/')
    .replace(/\/+/g, '/')
    .replace(/^\.\//, '')
    .replace(/^([A-Za-z]):/, (_, drive) => `${drive.toLowerCase()}:`)
}

function imageIdentityAliases(image) {
  const keys = []
  if (image.attachmentId) keys.push(`attachment:${image.attachmentId}`)
  if (image.path) keys.push(`path:${canonicalPathKey(image.path)}`)
  if (image.url) keys.push(`url:${image.url}`)
  if (!keys.length && image.filename) keys.push(`filename:${image.filename}:${image.order}`)
  return keys
}

function imageKeyBase(image) {
  if (image.attachmentId) return `attachment:${image.attachmentId}`
  if (image.path) return `path:${canonicalPathKey(image.path)}`
  if (image.url) return `url:${image.url}`
  return `filename:${image.filename}:${image.order}`
}

function analyzeImages(sources, attachments, agentId) {
  const rawCandidates = []
  for (const source of sources) {
    rawCandidates.push(...imageSourceCandidates(source))
  }
  if (attachments != null) {
    addCollection(rawCandidates, attachments, {
      title: '',
      actor: 'main_agent',
      taskId: '',
      turnMessageId: '',
      attachments: true,
    })
  }

  const images = []
  const seenAliases = new Set()
  const usedBaseKeys = new Map()
  for (const candidate of rawCandidates) {
    const image = describeImage(candidate.item, candidate, agentId)
    if (!image) continue
    image.order = images.length
    const aliases = imageIdentityAliases(image)
    if (aliases.some(alias => seenAliases.has(alias))) continue
    for (const alias of aliases) seenAliases.add(alias)
    const base = imageKeyBase(image)
    const occurrence = usedBaseKeys.get(base) || 0
    usedBaseKeys.set(base, occurrence + 1)
    image.key = occurrence ? `image:${base}#${occurrence + 1}` : `image:${base}`
    images.push(image)
  }
  return images
}

function expandAggregateCommandRecord(record) {
  if (!isObject(record)) return []
  const names = eventNames(record)
  if (!names.some(name => COMMAND_KINDS.has(name)) || extractCommand(record)) {
    return [record]
  }
  const data = isObject(record.data) ? record.data : {}
  const items = Array.isArray(data.items)
    ? data.items
    : Array.isArray(record.items)
      ? record.items
      : []
  if (!items.length) return [record]

  const outerScope = extractScope(record)
  const expanded = []
  for (const [index, item] of items.entries()) {
    if (!isObject(item)) continue
    const itemData = isObject(item.data) ? item.data : {}
    const payload = extractCommand(itemData)
      ? itemData
      : extractCommand(item)
        ? item
        : null
    if (!payload) continue
    expanded.push({
      kind: 'command',
      id: `${record.id || 'aggregate-command'}-${index}`,
      actor: firstText(payload.actor, item.actor, outerScope.actor),
      task_id: firstText(
        payload.task_id,
        payload.taskId,
        item.task_id,
        item.taskId,
        outerScope.taskId,
      ),
      turn_message_id: firstText(
        payload.turn_message_id,
        payload.turnMessageId,
        item.turn_message_id,
        item.turnMessageId,
        outerScope.turnMessageId,
      ),
      title: firstText(item.title, payload.title, record.title),
      detail: firstText(item.detail, payload.detail, record.detail),
      data: payload,
      created: firstText(item.created, payload.created, record.created),
    })
  }
  return expanded.length ? expanded : [record]
}

function buildSources(events, messages) {
  const sources = []
  if (Array.isArray(events)) {
    events.forEach((record, index) => {
      if (!isObject(record)) return
      for (const expanded of expandAggregateCommandRecord(record)) {
        sources.push({record: expanded, kind: 'event', index, sequence: sources.length})
      }
    })
  }
  if (Array.isArray(messages)) {
    messages.forEach((record, index) => {
      if (isObject(record)) {
        sources.push({record, kind: 'message', index, sequence: sources.length})
      }
    })
  }
  return sources
}

function hasToolMessageFields(record) {
  const metadata = isObject(record.metadata) ? record.metadata : {}
  const data = isObject(record.data) ? record.data : {}
  return Boolean(firstText(
    record.tool,
    metadata.tool,
    data.tool,
    metadata.call_id,
    metadata.callId,
    metadata.item_id,
    metadata.itemId,
    record.tool_call_id,
    record.toolCallId,
  )) || ['arguments', 'result', 'call_id', 'item_id', 'tool'].some(key => key in metadata)
}

function classifyRecord(record, kind) {
  const names = eventNames(record)
  const command = extractCommand(record)
  const role = text(record.role).toLowerCase()
  const commandKind = names.some(name => COMMAND_KINDS.has(name))
  const toolKind = names.some(name => TOOL_KINDS.has(name))
  const imageKind = names.some(name => IMAGE_KINDS.has(name))
  const toolContext = toolKind || role === 'tool' || Boolean(firstText(
    record.tool,
    isObject(record.data) ? record.data.tool : '',
    isObject(record.metadata) ? record.metadata.tool : '',
  ))
  const hasActivityKind = names.some(name => (
    COMMAND_KINDS.has(name) ||
    TOOL_KINDS.has(name) ||
    IMAGE_KINDS.has(name) ||
    OTHER_ACTIVITY_KINDS.has(name)
  ))

  if (commandKind || (toolContext && command)) return 'command'
  if (imageKind) return 'image'
  if (toolKind) return 'tool'
  if (role === 'tool' && hasToolMessageFields(record)) return 'tool'
  if (names.some(name => OTHER_ACTIVITY_KINDS.has(name))) return 'other'
  if (names.length && names.every(name => ORDINARY_KINDS.has(name))) return 'ignored'
  if (['user', 'assistant', 'system'].includes(role) && !hasActivityKind) return 'ignored'
  if (kind === 'message' && !hasActivityKind && !hasToolMessageFields(record)) return 'ignored'
  if (!names.length) return 'ignored'
  return 'other'
}

function normalizeInput(input) {
  if (Array.isArray(input)) return {events: input}
  return isObject(input) ? input : {}
}

function isTimelineActivityRecord(record) {
  if (!isObject(record)) return false
  const names = eventNames(record)
  if (names.some(name => (
    COMMAND_KINDS.has(name) ||
    TOOL_KINDS.has(name) ||
    IMAGE_KINDS.has(name) ||
    OTHER_ACTIVITY_KINDS.has(name)
  ))) return true
  const metadata = isObject(record.metadata) ? record.metadata : {}
  if (!metadata.event && text(record.role).toLowerCase() === 'tool') return true
  return ['command', 'image', 'tool', 'other'].includes(classifyRecord(record, 'event'))
}

function isTimelineNarrativeRecord(record) {
  if (!isObject(record) || isTimelineActivityRecord(record)) return false
  return ['kind', 'event', 'type'].some(key => text(record[key]).toLowerCase() === 'text') ||
    ['kind', 'event', 'type'].some(key =>
      text(isObject(record.metadata) ? record.metadata[key] : '').toLowerCase() === 'text'
    )
}

function timelineActivityFamily(record) {
  const names = eventNames(record)
  if (names.some(name => IMAGE_KINDS.has(name))) return 'image'
  if (names.some(name => COMMAND_KINDS.has(name))) return 'command'
  return 'detail'
}

export function groupActivityTimeline(items = [], {
  isActivity = isTimelineActivityRecord,
  isNarrative = isTimelineNarrativeRecord,
} = {}) {
  const rows = []
  let activity = []
  let activityFamily = ''
  const flushActivity = () => {
    if (!activity.length) return
    rows.push({type: 'activity', items: activity})
    activity = []
    activityFamily = ''
  }
  for (const item of Array.isArray(items) ? items : []) {
    if (isActivity(item)) {
      const family = timelineActivityFamily(item)
      if (activity.length && family !== activityFamily) flushActivity()
      activityFamily = family
      activity.push(item)
      continue
    }
    flushActivity()
    rows.push({type: isNarrative(item) ? 'narrative' : 'item', item})
  }
  flushActivity()
  return rows
}

export function collectCommands(input = {}) {
  const {events = [], messages = []} = normalizeInput(input)
  return analyzeCommands(buildSources(events, messages)).items
}

export function collectImages(input = {}) {
  const {events = [], messages = [], attachments = [], agentId = ''} = normalizeInput(input)
  return analyzeImages(buildSources(events, messages), attachments, agentId)
}

export function summarizeActivities(input = {}) {
  const {events = [], messages = [], attachments = [], agentId = ''} = normalizeInput(input)
  const sources = buildSources(events, messages)
  const commandResult = analyzeCommands(sources)
  const images = analyzeImages(sources, attachments, agentId)
  const tools = []
  const other = []

  for (const source of sources) {
    if (commandResult.consumed.has(source.sequence)) continue
    const category = classifyRecord(source.record, source.kind)
    if (category === 'tool') tools.push(source.record)
    else if (category === 'other') other.push(source.record)
  }

  return {
    commands: commandResult.items,
    images,
    tools,
    other,
  }
}

export function countCommands(input = {}) {
  return collectCommands(input).length
}

export function countImages(input = {}) {
  return collectImages(input).length
}
