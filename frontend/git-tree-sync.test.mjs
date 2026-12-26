import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'

import {
  agentWorktreeLabel,
  branchSyncItems,
  defaultSyncBranch,
  gitTreeErrorDetail,
  ignoreCandidateFiles,
  loadTopology,
  parseWorktreeDeleteConfirmation,
  preloadTopology,
  preferredRepoPath,
  removeRecentPath,
  switchableBranches,
  topologyBranch,
  watchUpstreamMain,
  worktreeBatchConfirmationTokens,
  worktreeBatchDeleteConfirmations,
} from './dist/git-tree.js'

test('branch sync options include remote-only branches with a clear label', () => {
  const items = branchSyncItems(
    ['main', 'feat/a'],
    ['feat/a', 'feat/remote-only'],
    'feat/remote-only',
  )

  assert.deepEqual(items, [
    {value: 'feat/remote-only', label: 'feat/remote-only（仅远端）'},
    {value: 'main', label: 'main'},
    {value: 'feat/a', label: 'feat/a'},
  ])
})

test('agent task worktree labels stay textual for API objects', () => {
  assert.equal(
    agentWorktreeLabel({label: '主工作树', branch: 'main', path: 'D:/repo'}),
    '主工作树',
  )
  assert.equal(agentWorktreeLabel({branch: 'feat/a'}), 'feat/a')
  assert.equal(agentWorktreeLabel('WT1'), 'WT1')
  assert.equal(agentWorktreeLabel(null), '')
})

test('sync defaults to main when the local main branch exists', () => {
  assert.equal(defaultSyncBranch(['feat/a', 'main'], 'feat/a'), 'main')
  assert.equal(defaultSyncBranch(['feat/a'], 'feat/a'), 'feat/a')
})

test('branch actions resolve branches retained outside filtered lanes', () => {
  const hidden = {branch: 'feat/filtered', sha: 'a'.repeat(40)}
  const visible = {branch: 'feat/visible', sha: 'b'.repeat(40)}
  const primary = {branch: 'main', sha: 'c'.repeat(40)}

  assert.equal(topologyBranch({all_lanes: [hidden], lanes: [], primary}, 'feat/filtered'), hidden)
  assert.equal(topologyBranch({all_lanes: [], lanes: [visible], primary}, 'feat/visible'), visible)
  assert.equal(topologyBranch({all_lanes: [], lanes: [], primary}, 'main'), primary)
  assert.equal(topologyBranch({all_lanes: [], lanes: [], primary}, 'missing'), null)
})

test('last selected repository wins and recent history is the fallback', () => {
  assert.equal(preferredRepoPath('D:/repo/current', ['D:/repo/old']), 'D:/repo/current')
  assert.equal(preferredRepoPath('', ['D:/repo/old', 'D:/repo/older']), 'D:/repo/old')
  assert.equal(preferredRepoPath('   ', []), '')
})

test('worktree branch switching excludes branches checked out elsewhere', () => {
  const trees = [
    {path: 'D:/repo', branch: 'main'},
    {path: 'D:/repo-wt', branch: 'feat/a'},
  ]
  assert.deepEqual(
    switchableBranches(trees[1], trees, ['main', 'feat/a', 'feat/b', 'feat/b']),
    ['feat/b'],
  )
  assert.deepEqual(
    switchableBranches({path: 'D:/detached', branch: ''}, trees, ['main', 'feat/a', 'feat/b']),
    ['feat/b'],
  )
})

test('manual gitignore selection lists only untracked files except gitignore itself', () => {
  const files = [
    {path: 'build.log', untracked: true, conflict: false},
    {path: 'src/app.js', untracked: false, conflict: false},
    {path: '.gitignore', untracked: true, conflict: false},
    {path: 'conflict.tmp', untracked: true, conflict: true},
  ]
  assert.deepEqual(ignoreCandidateFiles(files), [
    {path: 'build.log', untracked: true, conflict: false},
  ])
})

test('worktree deletion extracts one-time cleanup confirmation without treating stale errors as prompts', () => {
  const confirmation = {
    token: 'snapshot-a',
    scope: {untracked: [], ignored: ['.trash/']},
    message: '将清理 .trash/',
  }
  assert.deepEqual(
    parseWorktreeDeleteConfirmation({
      code: 'worktree_delete_confirmation_required',
      confirmation,
    }),
    confirmation,
  )
  assert.equal(parseWorktreeDeleteConfirmation({code: 'other', confirmation}), null)
  assert.equal(parseWorktreeDeleteConfirmation(null), null)
  const serialized = {
    code: 'worktree_delete_confirmation_required',
    confirmation,
    message: '请确认',
  }
  const problem = Object.assign(new Error(JSON.stringify(serialized)), {detail: undefined})
  assert.deepEqual(gitTreeErrorDetail(problem), serialized)
  assert.deepEqual(parseWorktreeDeleteConfirmation(problem), confirmation)
  assert.equal(gitTreeErrorDetail(new Error('plain failure')), null)
})

test('batch worktree confirmation tokens stay bound to each selected path', () => {
  const detail = {
    code: 'worktree_delete_confirmation_required',
    items: [
      {path: 'D:/repo-a', confirmation: {token: 'token-a'}},
      {path: 'D:/repo-b', error: '已锁定'},
      {path: 'D:/repo-c', confirmation: {token: 'token-c'}},
    ],
  }
  const items = worktreeBatchDeleteConfirmations(detail)
  assert.deepEqual(items.map(item => item.path), ['D:/repo-a', 'D:/repo-c'])
  assert.deepEqual(worktreeBatchConfirmationTokens(items), {
    'D:/repo-a': 'token-a',
    'D:/repo-c': 'token-c',
  })
  const source = readFileSync(new URL('./dist/git-tree.js', import.meta.url), 'utf8')
  assert.doesNotMatch(source, /强制删除有未提交改动的工作树/)
  assert.match(source, /worktree_delete_confirmation_required/)
  assert.match(source, /confirmation_token:/)
  assert.match(source, /parseWorktreeDeleteConfirmation\(problem\)/)
  assert.match(source, /worktreeBatchDeleteConfirmations\(problem\)/)
})

test('removing one recent repository keeps every other history item', () => {
  assert.deepEqual(removeRecentPath(['D\\one', 'D\\two', 'D\\three'], 'D\\two'),
    ['D\\one', 'D\\three'])
  assert.deepEqual(removeRecentPath(null, 'D\\two'), [])
})

test('recent repositories are removed from a right-click confirmation without visible buttons', () => {
  const controls = readFileSync(new URL('./dist/controls.js', import.meta.url), 'utf8')
  const project = readFileSync(new URL('./dist/project-settings.js', import.meta.url), 'utf8')

  assert.match(controls, /onContextMenu:onItemRemove/)
  assert.doesNotMatch(controls, /fp-option-remove|'×'/)
  assert.doesNotMatch(project, /window\.confirm/)
  assert.match(project, /ConfirmDialog|createConfirmDialog/)
  assert.match(project, /只删除历史记录，不会删除磁盘目录/)
  assert.match(project, /danger:\s*true/)
})

function pollingBrowser() {
  const timers = new Map()
  const focus = new Set()
  let now = 0
  return {
    Date: {now: () => now},
    setTimeout: (callback, delay) => { timers.set(callback, now + delay); return callback },
    clearTimeout: callback => timers.delete(callback),
    addEventListener: (_, callback) => focus.add(callback),
    removeEventListener: (_, callback) => focus.delete(callback),
    focus: () => { for (const callback of focus) callback() },
    tick: (elapsed = 60_000) => {
      now += elapsed
      for (const [callback, due] of [...timers]) {
        if (due > now) continue
        timers.delete(callback)
        callback()
      }
    },
  }
}

const changedMain = {remote: 'upstream', sha: 'a'.repeat(40), remote_changed: true}
const flushPolling = () => new Promise(resolve => setImmediate(resolve))

test('a delayed first poll and a focus event do not skip the next minute', async () => {
  const browser = pollingBrowser()
  let requests = 0
  const stop = watchUpstreamMain(async () => {
    requests++
    return {remote_changed: false}
  }, 'repo', {isCurrent: () => true, onStatus: () => {}}, browser)
  await flushPolling()
  browser.tick(60_012)
  await flushPolling()
  browser.tick(59_988)
  browser.focus()
  assert.equal(requests, 2)
  browser.tick(12)
  assert.equal(requests, 3)
  stop()
  await flushPolling()
  browser.tick()
  assert.equal(requests, 3)
})

test('upstream main polls automatically and retries the same SHA without overlapping requests', async () => {
  const browser = pollingBrowser()
  const repo = 'D:/软件项目'
  const calls = []
  const events = []
  let rejectFetch
  const stop = watchUpstreamMain(async (path, method, body) => {
    calls.push({path, method, body})
    if (!method) {
      if (calls.length === 1) throw new Error('status unavailable')
      return {...changedMain, remote_changed: !events.includes('fetched')}
    }
    if (!rejectFetch) return new Promise((_, reject) => { rejectFetch = reject })
  }, repo, {
    isCurrent: () => true,
    onStatus: () => events.push('current'),
    onFetch: () => events.push('fetch'),
    onFetched: () => events.push('fetched'),
    onFetchError: (_, problem) => events.push(problem.message),
  }, browser)
  try {
    await flushPolling()
    browser.focus()
    assert.equal(calls.length, 1)
    browser.tick()
    await flushPolling()
    browser.tick()
    browser.focus()
    assert.equal(calls.length, 3)
    assert.equal(new URL(calls[1].path, 'http://localhost').searchParams.get('repo'), repo)
    assert.deepEqual(calls[2], {path: '/git/fetch', method: 'POST', body: {
      repo, remote: 'upstream', prune: false, expected_main_sha: changedMain.sha,
    }})

    rejectFetch(new Error('fetch failed'))
    await flushPolling()
    browser.tick()
    await flushPolling()
    browser.focus()
    assert.deepEqual(events, ['fetch', 'fetch failed', 'fetch', 'fetched'])
    assert.equal(calls.length, 5)
    browser.tick()
    await flushPolling()
    assert.equal(calls.length, 6)
    assert.equal(events.at(-1), 'current')
  } finally {
    stop()
  }
})

test('switching repositories ignores an old probe and old fetch completion', async () => {
  const browser = pollingBrowser()
  const events = []
  const posts = []
  let resolveProbe
  let resolveFetch
  let current = 'A'
  function watch(repo) {
    return watchUpstreamMain(async (path, method, body) => {
      if (!method) {
        if (repo === 'A') return new Promise(resolve => { resolveProbe = resolve })
        return changedMain
      }
      posts.push(body.repo)
      if (repo === 'B') return new Promise(resolve => { resolveFetch = resolve })
    }, repo, {
      isCurrent: () => current === repo,
      onStatus: () => events.push('status ' + repo),
      onFetch: () => events.push('fetch ' + repo),
      onFetched: () => events.push('fetched ' + repo),
      onFetchError: () => assert.fail('unexpected fetch error'),
    }, browser)
  }

  const stopA = watch('A')
  current = 'B'
  const stopB = watch('B')
  resolveProbe(changedMain)
  await flushPolling()
  stopA()
  current = 'C'
  stopB()
  const stopC = watch('C')
  resolveFetch()
  await flushPolling()
  stopC()
  browser.tick()
  browser.focus()
  assert.deepEqual(posts, ['B', 'C'])
  assert.deepEqual(events, ['fetch B', 'fetch C', 'fetched C'])
})

test('git tree exposes worktree branch switching and commit-time gitignore editing', () => {
  const tree = readFileSync(new URL('./dist/git-tree.js', import.meta.url), 'utf8')
  assert.match(tree, /切换工作分支/)
  assert.doesNotMatch(tree, /切换到此工作树/)
  assert.doesNotMatch(tree, /将工作树切换到此分支/)
  assert.match(tree, /选择忽略文件/)
  assert.match(tree, /高级：直接编辑 \.gitignore/)
  assert.match(tree, /\/git\/gitignore\/files/)
  assert.match(tree, /\/git\/gitignore/)
  assert.match(tree, /saveGitignore/)
})

test('git tree exposes one-click upstream main sync to fork and local main', () => {
  const tree = readFileSync(new URL('./dist/git-tree.js', import.meta.url), 'utf8')

  assert.match(tree, /一键同步 main/)
  assert.match(tree, /\/git\/fork\/sync-main/)
  assert.match(tree, /fork_remote: 'origin', upstream_remote: 'upstream'/)
  assert.match(tree, /不强推、不 reset/)
})

test('topology branch labels open branch actions without hijacking commit clicks', () => {
  const tree = readFileSync(new URL('./dist/git-tree.js', import.meta.url), 'utf8')
  const branchLabel = tree.slice(
    tree.indexOf('function openBranchMenu('),
    tree.indexOf('function node(n)'),
  )
  const node = tree.slice(
    tree.indexOf('function node(n)'),
    tree.indexOf('function card(lane)'),
  )

  assert.match(branchLabel, /event\.stopPropagation\(\)/)
  assert.match(branchLabel, /type: 'branch', branch, x, y/)
  assert.match(node, /className: 'gt-pin-ref'/)
  assert.match(node, /onClick: event => openBranchMenu\(name, event\)/)
  assert.match(node, /onContextMenu: event => openBranchMenu\(name, event\)/)
  assert.match(node, /onClick: \(\) => \{ setFocus\(n\.sha\); onSelect\(n\.sha\) \}/)
  assert.match(tree, /const lane = topologyBranch\(data, (?:activeM|m)enu\.branch\)/)
})

test('collaboration views retain their last repository and cached content', () => {
  const tree = readFileSync(new URL('./dist/git-tree.js', import.meta.url), 'utf8')
  const kanban = readFileSync(new URL('./dist/kanban.js', import.meta.url), 'utf8')
  assert.match(tree, /LAST_REPO_KEY/)
  assert.match(tree, /TOPOLOGY_CACHE/)
  assert.match(tree, /rememberTopologyCache/)
  const project = readFileSync(new URL('./dist/project-settings.js', import.meta.url), 'utf8')
  assert.match(project, /request\('\/kanban\/settings', 'PUT'/)
  assert.match(project, /request\('\/github\/status'/)
  for (const view of [kanban, tree]) {
    assert.doesNotMatch(view, /gh-account-chip|GitHub 登录状态|\/github\/status|kanban-repo-form|git-repo-form/)
  }
  assert.match(kanban, /KANBAN_CARDS_CACHE/)
  assert.match(kanban, /rememberKanbanCards/)
})

test('git-tree createGitTree hooks and topology refreshDeleteJobsRef', () => {
  const tree = readFileSync(new URL('./dist/git-tree.js', import.meta.url), 'utf8')
  const match = tree.match(/const\s+\{([^}]+)\}\s*=\s*React/)
  assert.ok(match, 'React destructuring found')
  const destructured = match[1]
  for (const hook of ['useCallback', 'useEffect', 'useMemo', 'useRef', 'useState']) {
    assert.match(destructured, new RegExp(`\\b${hook}\\b`))
  }
  assert.match(tree, /refreshDeleteJobsRef\.current\s*\(\s*\)/)
})

test('git tree worktree manager supports batch delete with selection', () => {
  const tree = readFileSync(new URL('./dist/git-tree.js', import.meta.url), 'utf8')
  assert.match(tree, /\/git\/worktrees\/delete\/batch/)
  assert.match(tree, /批量删除工作树/)
  assert.match(tree, /选择全部可删除工作树/)
  assert.match(tree, /submitBatchDelete/)
})

test('topology preloading shares requests and separates repositories and focus', async () => {
  const calls = []
  const request = async url => {
    calls.push(url)
    return {name: url}
  }
  preloadTopology(request, 'A')
  await loadTopology(request, 'A', '', [], 'all')
  preloadTopology(request, 'A')
  assert.equal(calls.length, 1)
  await Promise.all([
    loadTopology(request, 'B', '', [], 'all'),
    loadTopology(request, 'A', '', ['main'], 'all'),
  ])
  assert.equal(calls.length, 3)
})

test('a superseded topology request cannot evict a newer pending refresh', async () => {
  const jobs = []
  const request = () => new Promise(resolve => jobs.push(resolve))
  const load = force => loadTopology(request, 'C', '', [], 'all', force)
  const first = load(false)
  const refresh = load(true)
  jobs[0]({name: 'stale'})
  await first
  assert.equal(load(false), refresh)
  jobs[1]({name: 'fresh'})
  assert.deepEqual(await refresh, {name: 'fresh'})
})
