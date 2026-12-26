import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'

import {
  createConflictAgent,
  conflictBatchStatusLabel,
  conflictCandidateUrl,
  conflictInstructionPulls,
  conflictPathHint,
  conflictStageLabel,
  conflictStatusLabel,
  conflictPrDetailTarget,
  conflictPrMergeReady,
  conflictWorktreeState,
  prHeadLabel,
} from './dist/conflict-agent.js'
import {conflictProgress, conflictReviewable, conflictReviewQueue, createConflictFeedback} from './dist/conflict-chat.js'

// Drive component callbacks with persistent hook slots, without a browser or network.
function batchPage(request, initialSessionId, projectRepo = 'D:/项目 A', sessionList = []) {
  const slots = [], effects = []
  let index, tree
  const React = {
    createElement: (tag, props, ...children) => ({tag, props, children}),
    useState(initial) {
      const i = index++
      if (!(i in slots)) slots[i] = initial
      return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value }]
    },
    useRef(initial) { return React.useState({current: initial})[0] },
    useEffect(fn, deps) {
      const i = index++
      if (!slots[i] || deps.some((dep, k) => dep !== slots[i].deps[k])) {
        slots[i]?.cleanup?.()
        slots[i] = {deps}
        effects.push(() => { slots[i].cleanup = fn() })
      }
    },
  }
  const Page = createConflictAgent(React, {Button: 'button'}, 'select', async (path, options) => {
    if (path.endsWith('/config')) return {clis: [], providers: []}
    return request(path, options)
  })
  function walk(node) {
    if (Array.isArray(node)) return node.flatMap(walk)
    return node?.children ? [node, ...walk(node.children)] : []
  }
  function render() {
    index = 0
    tree = walk(Page({
      projectRepo, initialSessionId,
      sessionIndex: {sessions: sessionList, refresh: async () => {}},
    }))
    effects.splice(0).forEach(run => run())
  }
  return {
    project(repo) { projectRepo = repo },
    select(id) { initialSessionId = id },
    async draw() {
      render()
      await new Promise(resolve => setImmediate(resolve))
      render()
    },
    input: value => tree.find(n => n.tag === 'input' && (n.props.value === value || n.props.type === value)).props,
    button: text => tree.find(n => n.tag === 'button' && n.children.includes(text))?.props,
    nodes: () => tree,
    text: () => tree.flatMap(n => n.children).filter(s => typeof s === 'string').join(' '),
    close: () => slots.forEach(slot => slot?.cleanup?.()),
  }
}

test('远端 PR 跟随项目切换，忽略旧请求并清空已选 PR', async t => {
  const calls = []
  let finish
  const page = batchPage(path => {
    calls.push(path)
    if (calls.length === 2) return new Promise(resolve => { finish = resolve })
    return {pulls: [{number: 4}], repository: {full_name: 'demo/A'}}
  }, '', '')
  t.after(page.close)
  await page.draw()
  assert.equal(page.button('同步远端开放 PR').disabled, true)
  await page.button('同步远端开放 PR').onClick()
  assert.deepEqual(calls, [])
  page.project('D:/项目 A')
  await page.draw()
  await page.button('同步远端开放 PR').onClick()
  await page.draw()
  assert.match(page.text(), /demo\/A/)
  page.input('checkbox').onChange({target: {checked: true}})
  await page.draw()
  assert.equal(page.button('开始批量处理').disabled, false)
  const pending = page.button('同步远端开放 PR').onClick()
  page.project('D:/B')
  await page.draw()
  finish({pulls: [{number: 4}], repository: {full_name: 'demo/A'}})
  await pending
  await page.draw()
  assert.match(page.text(), /D:\/B/)
  assert.doesNotMatch(page.text(), /demo\/A/)
  assert.equal(page.button('开始批量处理').disabled, true)
  await page.button('同步远端开放 PR').onClick()
  assert.equal(calls.at(-1), '/conflict-agents/pulls?repo=D%3A%2FB')
})

test('批次创建默认逐条验收，自动合并仅对本次生效', async t => {
  t.mock.timers.enable({apis: ['setTimeout']})
  const sent = []
  const page = batchPage((path, options) => {
    if (path === '/conflict-agents/pulls?repo=' + encodeURIComponent('D:/项目 A')) return {pulls: [{number: 4}]}
    assert.equal(path, '/conflict-agents/batches')
    sent.push(JSON.parse(options.body))
    return {}
  })
  await page.draw()
  await page.button('同步远端开放 PR').onClick()
  for (const mode of ['manual', 'auto']) {
    await page.draw()
    assert.equal(page.input('manual').checked, true)
    page.input('checkbox').onChange({target: {checked: true}})
    if (mode === 'auto') page.input(mode).onChange()
    await page.draw()
    assert.equal(page.button('开始批量处理').disabled, false)
    await page.button('开始批量处理').onClick()
    assert.equal(sent.at(-1).merge_mode, mode)
    assert.equal(sent.at(-1).repo, 'D:/项目 A')
    assert.deepEqual(sent.at(-1).pr_numbers, [4])
    assert.equal(sent.at(-1).watch_new_prs, false)
    assert.equal(sent.at(-1).parallel_prepare, true)
    assert.doesNotMatch(page.text(), /并行准备 PR 工作树/)
  }
  await page.draw()
  assert.equal(page.input('manual').checked, true)
})

test('当前批次可追加未开启持续发现的开放 PR 并保留原批次', async t => {
  const calls = []
  const batch = {
    id: 'batch/one', status: 'processing', current_session_id: 'one',
    merge_mode: 'manual',
  }
  const page = batchPage((path, options) => {
    if (path.startsWith('/conflict-agents/pulls?')) return {pulls: [{
      number: 8, title: '待追加', state: 'open', base: {ref: 'main'},
      head: {sha: 'head-8', ref: 'feature-8'},
    }]}
    if (path === '/conflict-agents/batches/batch%2Fone/pulls') {
      calls.push([path, JSON.parse(options.body)])
      return {
        batch, session_id: 'one', added: ['two'],
        sessions: [
          {id: 'one', pr_number: 7, batch},
          {id: 'two', pr_number: 8, batch},
        ],
      }
    }
    const id = path.split('/').at(-1)
    return {
      session: {
        id, pr_number: id === 'one' ? 7 : 8, status: 'ready', batch,
      },
      batch_summary: [
        {pr_number: 7, status: 'ready'},
        {pr_number: 8, status: 'ready'},
      ],
    }
  }, 'one', 'D:/项目 A', [{id: 'one', pr_number: 7, status: 'ready', batch}])
  t.after(page.close)
  await page.draw()
  await page.button('远端 PR').onClick()
  await page.draw()
  await page.button('同步远端开放 PR').onClick()
  await page.draw()
  page.input('checkbox').onChange({target: {checked: true}})
  await page.draw()
  const pending = page.button('加入当前批次（1）').onClick()
  await pending
  await page.draw()
  assert.deepEqual(calls, [[
    '/conflict-agents/batches/batch%2Fone/pulls',
    {pr_numbers: [8], expected_heads: {8: 'head-8'}},
  ]])
  assert.match(page.text(), /已将 1 条 PR 加入当前批次/)
})

test('统一复选框悬浮时不改变选中态外观', () => {
  const css = readFileSync(new URL('./dist/controls.css', import.meta.url), 'utf8')
  assert.doesNotMatch(css, /input\[type="checkbox"\][^{]*:hover/)
})

test('自动批次状态文案区分检查条件、合并和失败，人工验收保持原样', () => {
  const auto = {status: 'waiting_acceptance', merge_mode: 'auto'}
  const manual = {status: 'waiting_acceptance', merge_mode: 'manual'}
  const checking = {status: 'awaiting_acceptance', batch: auto}
  assert.equal(conflictBatchStatusLabel('waiting_acceptance', auto, checking), '检查自动合并条件')
  assert.equal(conflictBatchStatusLabel(
    'awaiting_acceptance', auto, {...checking, lock: {phase: '验收合并'}},
  ), '正在自动合并 PR')
  assert.equal(conflictBatchStatusLabel('failed', {...auto, status: 'failed'}, checking), '自动合并未完成')
  assert.equal(conflictBatchStatusLabel('awaiting_acceptance', manual, {
    ...checking, batch: manual,
  }), '待人工验收')
  assert.equal(conflictBatchStatusLabel(
    'awaiting_acceptance', manual, {...checking, batch: manual, lock: {phase: '验收合并'}}, true,
  ), '待人工验收')
  assert.equal(conflictStageLabel({...checking, lock: {phase: '验收合并'}}), '正在自动合并 PR')
  assert.equal(conflictStageLabel({
    status: 'failed', batch: {...auto, status: 'failed'},
  }), '自动合并未完成')
})

test('同仓库后续 PR 显示等待中的占用 PR，不显示处理中', () => {
  const batch = {status: 'queued', merge_mode: 'auto'}
  const waiting = {
    status: 'queued', batch,
    waiting_reason: '等待 PR #7 合并',
    waiting_for: {pr_number: 7, reason: '等待 PR #7 合并'},
  }
  assert.equal(
    conflictBatchStatusLabel('queued', batch, waiting),
    '等待中 · 等待 PR #7 合并',
  )
  assert.equal(
    conflictStageLabel(waiting),
    '等待中 · 等待 PR #7 合并',
  )
  assert.doesNotMatch(conflictBatchStatusLabel('queued', batch, waiting), /处理中/)
  const failed = {...waiting, status: 'failed', batch: {...batch, status: 'failed'}}
  assert.equal(
    conflictBatchStatusLabel('failed', failed.batch, failed),
    '自动合并未完成',
  )
  assert.equal(conflictStageLabel(failed), '自动合并未完成')
})

test('自动合并失败在顶部、详情和摘要中同时显示原因', async t => {
  const batch = {
    id: 'auto-batch', status: 'failed', current_session_id: 'one',
    merge_mode: 'auto', last_error: '远端检查尚未通过',
  }
  const session = {
    id: 'one', pr_number: 8, status: 'failed', batch,
    last_error: '远端检查尚未通过',
  }
  const page = batchPage(() => ({
    session,
    batch_summary: [{
      pr_number: 8, status: 'failed', last_error: '远端检查尚未通过',
    }],
  }), 'one', 'D:/项目 A', [{...session, batch}])
  t.after(page.close)
  await page.draw()
  assert.ok((page.text().match(/自动合并未完成/g) || []).length >= 3)
  assert.match(page.text(), /远端检查尚未通过/)
  assert.ok(page.button('重试'))
})

test('未开启自动清理时已合并 PR 仍可从工作树卡片手动清理', async t => {
  const calls = []
  const batch = {
    id: 'done', status: 'completed', current_session_id: 'one',
    merge_mode: 'manual', auto_cleanup_worktree: false,
  }
  const session = {
    id: 'one', source_kind: 'github_pr', pr_number: 8,
    status: 'merged', pr_state: 'merged',
    worktree_path: 'D:/worktrees/pr-8', worktree_exists: true,
    batch, base_branch: 'main',
  }
  const page = batchPage((path, options) => {
    if (options) {
      calls.push([path, options.method])
      return {session, worktree_cleanup: {deleted: true}}
    }
    return {session, batch_summary: [{pr_number: 8, status: 'merged'}]}
  }, 'one', 'D:/项目 A', [session])
  t.after(page.close)
  await page.draw()
  const pending = page.button('清理 PR 工作树').onClick()
  await page.draw()
  const dialog = page.nodes().find(node => node.props?.open && node.props?.onConfirm)
  assert.match(dialog.props.message, /分支和提交将保留/)
  dialog.props.onConfirm()
  await pending
  await page.draw()
  assert.deepEqual(calls, [['/conflict-agents/sessions/one/complete', 'POST']])
})

test('一句话只预览当前项目开放的 main PR，保留指定顺序并拒绝不明确的范围', () => {
  const pulls = [8, 7, 9, 10].map(number => ({
    number, state: 'open', base: {ref: number === 9 ? 'dev' : 'main'}, head: {sha: String(number)}, draft: number === 10,
  }))
  const planned = instruction => conflictInstructionPulls(instruction, pulls).map(pull => pull.number)
  assert.deepEqual(planned('依次 merge PR 到 main 注意处理冲突'), [7, 8])
  assert.deepEqual(planned('合并 PR 8、#7、#8 到 main'), [8, 7])
  for (const instruction of ['PR #9', '#10', '合并 PR #8、7', '除了 #7', '看一下有哪些 PR']) {
    assert.throws(() => planned(instruction))
  }
})

test('一句话发起先确认范围，模式由控件决定，取消不会提交', async t => {
  t.mock.timers.enable({apis: ['setTimeout']})
  const sent = []
  const page = batchPage((path, options) => {
    if (path.startsWith('/conflict-agents/pulls')) return {pulls: [
      {number: 7, state: 'open', base: {ref: 'main'}, head: {sha: 'head-7'}},
    ]}
    assert.equal(path, '/conflict-agents/batches')
    sent.push(JSON.parse(options.body))
    return {}
  })
  t.after(page.close)
  await page.draw()
  const instruction = '依次合并 PR 到 main，注意处理冲突'
  page.nodes().find(node => node.props?.['aria-label'] === '批次补充说明').props.onChange({target: {value: instruction}})
  await page.draw()
  for (const cancel of [true, false]) {
    const pending = page.button('预览处理范围').onClick()
    await page.draw()
    const dialog = page.nodes().find(node => node.props?.open && node.props?.onConfirm)
    assert.match(dialog.props.message, /main.*#7.*验收/s)
    assert.equal(sent.length, 0)
    if (cancel) dialog.props.onCancel()
    else dialog.props.onConfirm()
    await pending
    await page.draw()
  }
  assert.equal(sent[0].merge_mode, 'manual')
  assert.deepEqual(sent[0].pr_numbers, [7])
  assert.deepEqual(sent[0].expected_heads, {7: 'head-7'})
  assert.equal(sent[0].instruction, instruction)
})

test('运行反馈区分 CLI 静默、测试基线对照和已结束状态', () => {
  const session = {status: 'running', live: {phase: '排查并修复测试失败', updated: '2026-12-26T00:00:00Z'}}
  assert.match(conflictProgress(session, Date.parse('2026-12-26T00:05:01Z')), /排查并修复测试失败.*5 分 1 秒没有新输出/)
  session.status = 'cancelled'
  assert.equal(conflictProgress(session), '')
  const tests = [{status: 'failed', file: 'case.py', comparison: {status: 'running', completed_cases: 3}}]
  assert.match(conflictProgress({status: 'running', triage: {tests}}), /对照 main case.py.*3 个用例/)
  assert.equal(conflictWorktreeState({cleanup_state: 'blocked', cleanup_reason: 'notes.txt'}).label, '清理受阻')
})

test('批次控制按状态开放，保留错误和摘要，重试后切换到返回会话', async t => {
  let status = 'failed'
  const calls = []
  const page = batchPage((path, options) => {
    const batch = {id: 'a/b', status, current_session_id: status === 'completed' ? 'two' : 'one', merge_mode: 'auto'}
    if (options) {
      calls.push([path, options.method])
      status = 'completed'
      return {batch: {...batch, status}, session_id: 'two'}
    }
    const id = path.split('/').at(-1)
    return {session: {id, batch, pr_number: id === 'one' ? 4 : 5, status, last_error: '缺少有效测试'},
      batch_summary: [{pr_number: 4, conflicts: ['a.py'], status: 'failed', test_result: '无法验证', last_error: '缺少有效测试'}]}
  }, 'one')
  t.after(page.close)
  await page.draw()
  for (const value of ['缺少有效测试', 'a.py', '无法验证', '批次待人工处理']) assert.ok(page.text().includes(value))
  assert.ok(page.button('跳过') && page.button('终止批次') && !page.button('暂停'))
  await page.button('重试').onClick()
  await page.draw()
  assert.deepEqual(calls, [['/conflict-agents/batches/a%2Fb/retry', 'POST']])
  assert.match(page.text(), /PR #5/)
  assert.ok(!page.button('跳过') && !page.button('终止批次'))
})

test('单条完成后继续跟踪批次，自动切换到暂停的 PR', async t => {
  let reads = 0
  const page = batchPage(path => {
    const id = path.split('/').at(-1)
    const batch = {id: 'b', status: id === 'one' ? 'processing' : 'paused',
      current_session_id: ++reads === 1 ? 'one' : 'two', merge_mode: 'auto'}
    return {session: {id, batch, status: 'completed', pr_number: id === 'one' ? 1 : 2}}
  }, 'one')
  t.after(page.close)
  await page.draw()
  assert.ok(page.button('暂停') && !page.button('跳过'))
  await page.draw()
  assert.match(page.text(), /PR #2/)
  assert.ok(page.button('恢复') && page.button('跳过'))
})

test('冷启动即查询待验收结果，冲突页面可直达当前手动验收', async t => {
  const paths = []
  const {useConflictSessions} = createConflictFeedback({
    useState: value => [value, () => {}], useRef: current => ({current}),
    useCallback: fn => fn, useEffect: fn => fn(),
  }, {}, async path => { paths.push(path); return {sessions: []} })
  useConflictSessions(false)
  assert.ok(paths[0].includes('/conflict-agents/sessions'))
  const session = {id: 'one', status: 'awaiting_acceptance', pr_number: 9, source_kind: 'github_pr',
    last_output: '保留双方功能\n<<<FLOWPILOT_TEST_PLAN>>>{"checks":[]}<<<END_FLOWPILOT_TEST_PLAN>>>',
    batch: {id: 'b', merge_mode: 'manual', status: 'waiting_acceptance', current_session_id: 'one'}}
  const page = batchPage(() => ({session, triage: {
    status: 'skipped', selection_source: 'rule_skip', summary: '仅文档改动，按规则跳过功能测试。',
  }}), '', 'repo', [session])
  t.after(page.close)
  await page.draw()
  await page.button('验收 PR #9').onClick()
  await page.draw()
  const text = page.text()
  assert.match(text, /仅文档改动/)
  assert.match(text, /保留双方功能/)
  assert.doesNotMatch(text, /FLOWPILOT_TEST_PLAN|尚未生成|先运行处理/)
  assert.ok(page.button('验收通过并合并 PR'))
  assert.ok(text.indexOf('验收通过并合并 PR') < text.indexOf('冲突处理摘要'))
  assert.ok(text.indexOf('退回修复并重跑') < text.indexOf('本 PR 工作树'))
})

test('自动等待远端检查时不显示正在合并', () => {
  const session = {status: 'awaiting_acceptance', repo_lock_phase: '验收合并',
    batch: {merge_mode: 'auto', status: 'processing'}, events: [{title: '等待 GitHub CI'}]}
  assert.equal(conflictStageLabel(session), '等待 GitHub 检查')
  assert.equal(conflictBatchStatusLabel('processing', session.batch, session), '等待 GitHub 检查')
})

test('验收启动当前候选并带上说明退回修复', async t => {
  const calls = []
  const page = batchPage((path, options) => {
    if (options) {
      calls.push([path, JSON.parse(options.body)])
      return {message: '候选已启动', status: 'queued', events: []}
    }
    return {session: {id: 'one', status: 'awaiting_acceptance', pr_number: 9, last_output: '保留双方功能',
      batch: {id: 'b', merge_mode: 'manual', status: 'waiting_acceptance', current_session_id: 'one'}},
      triage: {conflicts: ['core.py'], tests: [{file: 'test_core.py', status: 'passed'}]}}
  }, 'one')
  t.after(page.close)
  await page.draw()
  assert.match(page.text(), /保留双方功能/)
  assert.match(page.text(), /test_core.py/)
  assert.ok(page.button('跳过此 PR'))
  await page.button('启动候选版本').onClick()
  await page.draw()
  assert.match(calls[0][0], /one\/launch$/)
  const feedback = page.nodes().find(n => n.props?.['aria-label'] === '退回修复说明')
  feedback.props.onChange({target: {value: '恢复搜索'}})
  await page.draw()
  await page.button('退回修复并重跑').onClick()
  assert.match(calls[1][0], /one\/run$/)
  assert.equal(calls[1][1].instruction, '恢复搜索')
})

test('候选入口限本机，失败状态优先于旧测试进度', () => {
  assert.equal(conflictCandidateUrl('http://127.0.0.1:8131'), 'http://127.0.0.1:8131/')
  assert.equal(conflictCandidateUrl('https://example.org'), '')
  assert.equal(conflictStageLabel({status: 'failed', triage: {status: 'testing'}}), '失败待处理')
})

test('旧轮询迟到时保留用户手动选择的会话', async t => {
  const delayed = Promise.withResolvers()
  let reads = 0
  const page = batchPage(path => {
    if (path.endsWith('/history')) return {session: {id: 'history', status: 'completed', pr_number: 9}}
    if (++reads === 1) return {session: {id: 'one', status: 'running', pr_number: 1,
      batch: {status: 'processing', current_session_id: 'one'}}}
    return delayed.promise
  }, 'one')
  t.after(page.close)
  await page.draw()
  assert.equal(reads, 2)
  page.select('history')
  await page.draw()
  delayed.resolve({session: {id: 'one', status: 'completed', batch: {current_session_id: 'two'}}})
  await page.draw()
  assert.equal(reads, 2)
  assert.match(page.text(), /PR #9/)
})

test('自动合并不弹人工验收，批次异常通知打开当前 PR', () => {
  const session = {id: 's', status: 'awaiting_acceptance',
    batch: {current_session_id: 's', merge_mode: 'auto', status: 'processing'}}
  assert.deepEqual(conflictReviewQueue([session]), [])
  const {ReviewNotice} = createConflictFeedback({createElement: (tag, props, child) => ({props, child})}, {})
  session.batch.status = 'paused'
  const notice = ReviewNotice({sessions: [session], onOpen: id => id})
  assert.equal(notice.props.role, 'alert')
  assert.equal(notice.child.props.onClick(), 's')
})

test('review queue excludes archived sessions', () => {
  assert.deepEqual(conflictReviewQueue([
    {id: 'active', status: 'awaiting_acceptance', pr_state: 'open'},
    {id: 'archived', archived: 1, status: 'awaiting_acceptance', pr_state: 'open'},
  ]).map(session => session.id), ['active'])
})

test('remote PR batch exposes the manual acceptance gate', () => {
  assert.equal(conflictStatusLabel('awaiting_acceptance'), '待人工验收')
  assert.equal(conflictStatusLabel('queued'), '排队中')
})

test('remote PR labels keep the fork repository beside its branch', () => {
  assert.equal(
    prHeadLabel({
      head: {repo: 'other/fork', ref: 'feature/fix'},
      base: {ref: 'main'},
    }),
    'other/fork:feature/fix → main',
  )
})

test('conflict PR detail target prefers the delivery pull and ignores issue numbers', () => {
  assert.deepEqual(conflictPrDetailTarget({
    pr_number: 4, pr_url: 'https://github.com/acme/demo/pull/4',
    repo_root: 'D:/repo',
  }), {number: 4, repo: 'D:/repo'})
  assert.deepEqual(conflictPrDetailTarget({
    pr_number: 4, pr_url: 'https://github.com/acme/demo/pull/4',
    delivery_pr_number: 9, delivery_pr_url: 'https://github.com/acme/demo/pull/9',
    repo_root: 'D:/repo',
  }), {number: 9, repo: 'D:/repo'})
  assert.equal(conflictPrDetailTarget({pr_number: 4, pr_url: ''}), null)
  assert.equal(conflictPrDetailTarget(null), null)
})

test('closed pull requests are no longer reviewable for merge', () => {
  assert.equal(conflictReviewable({
    id: 'closed', status: 'awaiting_acceptance', pr_state: 'closed',
  }), false)
})

test('PR modal merge is bound to the selected reviewable conflict session', () => {
  const session = {
    id: 'ready', status: 'awaiting_acceptance', pr_state: 'open',
    pr_number: 4, pr_url: 'https://github.com/acme/demo/pull/4',
  }
  assert.equal(conflictPrMergeReady(session, {number: 4}), true)
  assert.equal(conflictPrMergeReady(session, {number: 5}), false)
  assert.equal(conflictPrMergeReady({...session, status: 'running'}, {number: 4}), false)
  assert.equal(conflictPrMergeReady({...session, pr_state: 'closed'}, {number: 4}), false)
})

test('conflict agent UI uses PR batches and explicit acceptance before merge', () => {
  const source = readFileSync(
    new URL('./dist/conflict-agent.js', import.meta.url),
    'utf8',
  )
  assert.match(source, /\/conflict-agents\/batches/)
  assert.match(source, /\/accept/)
  assert.match(source, /验收通过并合并 PR/)
  assert.match(source, /createGitHubPR/)
  assert.match(source, /查看 PR 详情/)
  assert.match(source, /PR 详情与处理/)
  assert.match(source, /mergeFromPrDetail/)
  assert.doesNotMatch(source, /测试推送后自动合并 PR 到主分支/)
  assert.match(source, /归档对话/)
  assert.match(source, /恢复对话/)
  assert.match(source, /删除对话/)
  assert.match(source, /force_release_lock=true/)
})

import {createConflictTestTriage} from './dist/conflict-test-triage.js'

test('unresolved failures offer follow-up actions without duplicating tracked cards', () => {
  const h = (tag, props, ...children) => ({tag, props, children})
  const Button = Symbol('Button')
  const Triage = createConflictTestTriage({createElement: h}, Button)
  const clicked = []
  const result = Triage({
    report: {status: 'failed', base: '1234567890abcdef', conflicts: [], planned: 1, tests: [{
      file: 'test_sample.py', status: 'failed', failures: [
        {id: 'new', kind: 'new', case: 'regression'},
        {id: 'old', kind: 'unrelated', case: 'existing'},
        {id: 'saved', kind: 'unrelated', case: 'tracked', requirement_id: 'card'},
      ],
    }]},
    onFollowup: id => clicked.push(id),
  })
  function walk(node) {
    if (Array.isArray(node)) return node.flatMap(walk)
    if (!node || typeof node !== 'object') return []
    return [node, ...walk(node.children)]
  }
  const nodes = walk(result)
  const actions = nodes.filter(node => node.tag === Button)
  assert.equal(actions.length, 2)
  actions.forEach(action => action.props.onClick())
  assert.deepEqual(clicked, ['new', 'old'])
  assert.ok(nodes.some(node => node.children.includes('已转需求待办')))
})

test('test triage shows selection reasons, live progress, timeouts and retained attempts', () => {
  const h = (tag, props, ...children) => ({
    tag, props,
    children: children.flatMap(child => Array.isArray(child) ? child : [child]),
  })
  const Triage = createConflictTestTriage({createElement: h}, 'button')
  const report = {
    status: 'testing', test_concurrency_limit: 4,
    planned: 4,
    selection_scope: 'conflict_modules',
    selection_summary: '依据真实依赖选择 core 与 widget 测试',
    selection_limitations: ['未覆盖浏览器交互'],
    tests: [
      {
        file: 'frontend/a.test.mjs', status: 'running', selection_reason: '直接改动测试文件',
        timeout: 120, elapsed_seconds: 73.4, completed_cases: 8, attempt: 2, cached: false,
        cases: [
          {id: 'frontend/a.test.mjs::同步状态', name: '同步状态', status: 'running', reason: '直接改动'},
        ],
        attempts: [
          {
            status: 'blocked', timed_out: true, timeout: 120, elapsed_seconds: 120,
            completed_cases: 11, output: '第一次尝试的最后输出',
          },
        ],
      },
      {
        file: 'backend/test_b.py', status: 'passed', selection_reason: '后端源码名称匹配',
        timeout: 600, elapsed_seconds: 55, completed_cases: 42, attempt: 1, cached: true,
      },
      {
        file: 'backend/test_c.py', status: 'blocked', timed_out: true,
        selection_reason: '前端测试内容引用', reason: '放宽预算后仍超时，需人工确认。',
        timeout: 1200, elapsed_seconds: 2400, completed_cases: 100, attempt: 2, cached: false,
        output: '最后一次尝试的尾部输出',
        attempts: [
          {
            status: 'blocked', timed_out: true, timeout: 1200, elapsed_seconds: 1200,
            completed_cases: 50, output: '第一次尝试的尾部输出',
          },
          {
            status: 'blocked', timed_out: true, timeout: 2400, elapsed_seconds: 2400,
            completed_cases: 100, output: '第二次尝试的尾部输出',
          },
        ],
      },
      {file: 'backend/test_d.py', status: 'pending', selection_reason: '等待空闲槽位'},
    ],
  }
  const result = Triage({report, disabled: false, onFollowup() {}})
  function textContent(node) {
    if (typeof node === 'string') return node
    if (Array.isArray(node)) return node.map(textContent).join(' ')
    if (!node || typeof node !== 'object') return ''
    return textContent(node.children)
  }
  const text = textContent(result)
  assert.equal(result.props.open, true)
  for (const value of [
    '当前文件：frontend/a.test.mjs', '2/4 项完成', '已用 73.4 秒', '已完成 8 个用例',
    '测试配置上限 4 · 运行 1 · 排队 1 · 尝试 5 次',
    '选测范围：冲突模块及相关功能 · 依据真实依赖选择 core 与 widget 测试',
    '未覆盖浏览器交互',
    '选测原因：直接改动测试文件', '第 2 次尝试', '时限 120 秒', '已复用',
    '必跑用例清单', '同步状态', '选择原因：直接改动',
    '选测原因：后端源码名称匹配', '复用已通过结果',
    '选测原因：前端测试内容引用', '超时，需人工确认', '时限 1200 秒',
    '第 2 次尝试', '尝试记录（2）', '第一次尝试的尾部输出',
    '第二次尝试的尾部输出', '查看最后输出', '最后一次尝试的尾部输出',
    '选测原因：等待空闲槽位',
  ]) assert.ok(text.includes(value), value)
})

test('test triage distinguishes rule skip, agent selection, selection failure and user full', () => {
  const h = (tag, props, ...children) => ({
    tag, props,
    children: children.flatMap(child => Array.isArray(child) ? child : [child]),
  })
  const Triage = createConflictTestTriage({createElement: h}, 'button')
  const text = report => {
    const walk = node => {
      if (typeof node === 'string') return node
      if (Array.isArray(node)) return node.map(walk).join(' ')
      if (!node || typeof node !== 'object') return ''
      return walk(node.children)
    }
    return walk(Triage({report, disabled: false, onFollowup() {}}))
  }
  const skipped = text({
    status: 'skipped', summary: '仅文档改动，按规则跳过功能测试。',
    selection_source: 'rule_skip',
    selection_skip_reason: '仅文档改动，按规则跳过功能测试。',
  })
  assert.ok(skipped.includes('按规则跳过功能测试'))
  assert.ok(skipped.includes('仅文档改动，按规则跳过功能测试。'))
  assert.ok(!skipped.includes('尚未收到 Agent 具体清单'))

  const agent = text({
    status: 'passed', planned: 1, tests: [{file: 'test_core.py', status: 'passed'}],
    selection_source: 'agent', selection_scope: 'affected_modules',
    selection_summary: 'core.py 改动由 test_core.py::test_value 覆盖',
  })
  assert.ok(agent.includes('Agent 选测 · 选测范围：受影响模块'))
  assert.ok(agent.includes('core.py 改动由 test_core.py::test_value 覆盖'))

  const failed = text({
    status: 'failed', summary: '选测清单未通过规则校验',
    selection_source: 'selection_failed',
    selection_error: '选测清单未覆盖规则要求的改动或冲突路径：core.py',
  })
  assert.ok(failed.includes('选测失败：选测清单未覆盖规则要求的改动或冲突路径：core.py'))
  assert.ok(!failed.includes('尚未收到 Agent 具体清单'))
  assert.ok(failed.includes('本轮测试尚未启动'))
  assert.ok(!failed.includes('验证进度：0/0'))

  const userFull = text({
    status: 'passed', planned: 1, tests: [{file: 'pytest', status: 'passed'}],
    selection_source: 'user_full', selection_scope: 'full',
    selection_summary: '用户明确要求执行全量测试，运行 pytest 与 npm test',
  })
  assert.ok(userFull.includes('用户要求全量 · 选测范围：全量验证'))
  assert.ok(userFull.includes('用户明确要求执行全量测试'))
})

import {createConflictChat} from './dist/conflict-chat.js'

test('conflict log expands stderr and keeps diagnostics after truncation', () => {
  const logs = []
  const Chat = createConflictChat({
    createElement(tag, props, ...children) {
      if (tag === 'details' && props.className === 'ca-event') logs.push(children.at(-1))
      return {tag, children}
    },
    useEffect() {}, useRef: () => ({}), useState: value => [value],
  }, {Button: 'button'})
  const events = [false, true].map(truncated => ({
    title: 'CLI 日志', detail: '末尾诊断',
    data: JSON.stringify({stream: 'stderr', raw: '首行\n第二行', truncated}),
  }))
  Chat({session: {messages: [], events}})
  assert.equal(logs[0].children[0], '首行\n第二行')
  assert.match(logs[1].children[0], /^首行\n第二行\n.*已截断.*\n末尾诊断$/)
})

test('冲突助手复用安全的 Markdown 渲染，用户输入保持原文', () => {
  const h = (tag, props, ...children) =>
    typeof tag === 'function' ? tag(props) : {tag, children}
  const Chat = createConflictChat({
    createElement: h, useEffect() {}, useRef: () => ({}), useState: value => [value],
  }, {Button: 'button'})
  const content = '**修复** `price` <img>\n|文件|结果|\n|---|---|\n|price.py|通过|'
  const result = JSON.stringify(Chat({session: {events: [], messages: [
    {role:'assistant', content}, {role:'user', content:'**原文**'},
  ]}}))
  for (const tag of ['strong', 'code', 'table']) assert.ok(result.includes('"tag":"' + tag + '"'))
  assert.ok(result.includes('**原文**') && !result.includes('**修复**'))
  assert.ok(!result.includes('"tag":"img"'))
})

test('运行中补充消息输入与停止执行并存，并展示待生效消息', () => {
  const h = (tag, props, ...children) => ({
    tag, props: props || {}, children: children.flat(Infinity),
  })
  const Chat = createConflictChat({
    createElement: h, useEffect() {}, useRef: () => ({current: {}}),
    useState: value => [value, () => {}],
  }, {Button: 'button'})
  const tree = Chat({
    session: {
      status: 'running', pr_state: 'open', messages: [], events: [],
      pending_messages: [{id: 'p1', content: '补充要求', created: '2026-12-25T00:00:00Z'}],
    },
    draft: '继续补充', onDraft() {}, onRun() {}, onStop() {}, blocked: true,
  })
  function walk(node) {
    if (Array.isArray(node)) return node.flatMap(walk)
    if (!node || typeof node !== 'object') return []
    return [node, ...walk(node.children)]
  }
  const nodes = walk(tree)
  const textarea = nodes.find(node => node.tag === 'textarea')
  const send = nodes.find(node => node.tag === 'button' && node.children.includes('发送补充消息'))
  const stop = nodes.find(node => node.tag === 'button' && node.children.includes('停止执行'))
  assert.equal(textarea.props.disabled, false)
  assert.equal(send.props.disabled, false)
  assert.ok(stop)
  const text = nodes.flatMap(node => node.children).filter(value => typeof value === 'string').join(' ')
  assert.match(text, /你 · 待生效/)
  assert.match(text, /有 1 条补充消息/)
  assert.match(text, /补充要求/)
})

test('批次运行中可提交补充消息并更新待生效列表', async t => {
  let sent = null
  const page = batchPage((path, options) => {
    const pending = sent ? [{id: 'pending-1', content: sent.instruction, created: '2026-12-25T00:00:00Z'}] : []
    const session = {
      id: 'one', status: 'running', pr_number: 4, messages: [], events: [],
      pending_messages: pending,
      batch: {id: 'b', status: 'processing', current_session_id: 'one', merge_mode: 'manual'},
    }
    if (path.endsWith('/sessions/one/run') && options) {
      sent = JSON.parse(options.body)
      return {
        session_id: 'one', status: 'running', events: [], followup: true,
        pending_messages: [{id: 'pending-1', content: sent.instruction, created: '2026-12-25T00:00:00Z'}],
      }
    }
    if (path.endsWith('/sessions/one')) return {session}
    return {}
  }, 'one')
  t.after(page.close)
  await page.draw()
  const chat = () => page.nodes().find(node => typeof node.tag === 'function' && node.props.onRun && node.props.onDraft)
  assert.equal(chat().props.session.status, 'running')
  chat().props.onDraft('补充验收条件')
  await page.draw()
  await chat().props.onRun()
  await new Promise(resolve => setImmediate(resolve))
  await page.draw()
  assert.equal(sent.instruction, '补充验收条件')
  assert.equal(chat().props.session.pending_messages[0].content, '补充验收条件')
})

test('工作树路径与状态辅助函数区分共享集成树和单个 PR 树', () => {
  assert.equal(
    conflictPathHint('D:/FlowPilot/backend/data/worktrees/conflict-208'),
    '…/worktrees/conflict-208',
  )
  assert.equal(conflictPathHint('D:/wt'), 'D:/wt')
  assert.equal(conflictWorktreeState({
    worktree_path: 'D:/wt/pr-208', worktree_exists: true,
  }).label, '可用')
  assert.equal(conflictWorktreeState({
    worktree_path: 'D:/wt/pr-208', worktree_exists: false,
  }).label, '缺失')
  assert.equal(conflictWorktreeState({
    worktree_path: '', worktree_deleted: false,
  }).label, '待创建')
  assert.equal(conflictWorktreeState({
    worktree_path: 'D:/wt/pr-208', worktree_deleted: true,
  }).label, '已清理')
})

test('冲突详情持续展示统一工作树和每个 PR 工作树位置', async t => {
  const integration = {
    repo_root: 'D:/repo',
    branch: 'flowpilot/integration/main',
    base_branch: 'main',
    worktree_path: 'D:/FlowPilot/data/worktrees/integration-main',
    head_sha: 'abcdef1234567890',
  }
  const session = {
    id: 'one', pr_number: 208, pr_title: '分离分支标签与提交节点交互',
    pr_head_ref: 'fix/git-tree-branch-actions', base_branch: 'main',
    source_kind: 'github_pr', status: 'running',
    worktree_path: 'D:/FlowPilot/data/worktrees/conflict-208',
    worktree_exists: true, integration,
    batch: {id: 'batch', status: 'processing', current_session_id: 'one', merge_mode: 'manual'},
    batch_total: 2, batch_position: 1,
  }
  const otherSession = {
    id: 'two', pr_number: 209, pr_title: '保留另一条 PR 工作树',
    status: 'pending', worktree_path: 'D:/FlowPilot/data/worktrees/conflict-209',
    worktree_exists: true,
  }
  const page = batchPage(path => {
    return {
      session,
      batch_summary: [
        {pr_number: 208, status: 'running', worktree_path: session.worktree_path},
        {
          pr_number: 209, status: 'pending',
          worktree_path: 'D:/FlowPilot/data/worktrees/conflict-209',
          lifecycle_state: 'abandoned', worktree_deleted: true,
        },
      ],
    }
  }, 'one', 'D:/repo', [session, otherSession])
  t.after(page.close)
  await page.draw()
  const nodes = page.nodes()
  const treeMap = nodes.find(node => node.props?.className === 'ca-tree-map')
  assert.ok(treeMap, '详情应包含固定可见的工作树位置区')
  const nodeText = node => typeof node === 'string' ? node
    : Array.isArray(node) ? node.map(nodeText).join(' ')
      : node?.children ? node.children.map(nodeText).join(' ') : ''
  const treeText = nodeText(treeMap)
  for (const value of [
    '统一合并工作树', integration.worktree_path,
    'flowpilot/integration/main', 'HEAD abcdef123456',
    '本 PR 工作树', session.worktree_path,
  ]) assert.ok(treeText.includes(value), value)

  const sidebarTrees = nodes.filter(node =>
    typeof node.props?.className === 'string'
      && node.props.className.includes('ca-session-worktree'),
  ).map(nodeText)
  assert.ok(sidebarTrees.some(text => text.includes('conflict-208')))
  assert.ok(sidebarTrees.some(text => text.includes('conflict-209')))

  const rowTrees = nodes.filter(node => node.props?.className === 'ca-result-worktree')
  assert.equal(rowTrees.length, 2)
  assert.ok(rowTrees[0].children.join(' ').includes(session.worktree_path))
  assert.ok(rowTrees[1].children.join(' ').includes('conflict-209'))
  assert.ok(rowTrees[1].children.join(' ').includes('分支与恢复引用已保留'))
})
