import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'

import {
  agentWorktreeLabel,
  branchSyncItems,
  createGitViewStore,
  defaultSyncBranch,
  ignoreCandidateFiles,
  loadTopology,
  preloadTopology,
  preferredRepoPath,
  removeRecentPath,
  switchableBranches,
  topologyBranch,
  watchUpstreamMain,
} from './dist/git-tree.js'

test('Git 树视图 store 通知最新快照并忽略无变化更新', () => {
  const store = createGitViewStore()
  const seen = []
  const unsubscribe = store.subscribe(value => seen.push(value))
  store.set(current => ({...current, open: true}))
  assert.equal(seen.length, 1)
  assert.equal(seen[0].open, true)
  store.set(current => ({...current, open: true}))
  assert.equal(seen.length, 1)
  unsubscribe()
  store.set(current => ({...current, open: false}))
  assert.equal(seen.length, 1)
})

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

test('Git 树保持 PR187 前的画布功能条与右上模式/PR/刷新', () => {
  const source = readFileSync(new URL('./dist/git-tree.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/collaboration.css', import.meta.url), 'utf8')
  const topo = source.indexOf('function Topology(')
  const topoView = source.indexOf("className: 'git-topology-view'", topo)
  const actionbar = source.indexOf("className: 'gt-actionbar'", topo)
  const graph = source.indexOf('h(Graph', actionbar)
  assert.ok(topo >= 0 && topoView > topo && actionbar > topoView && graph > actionbar)
  assert.match(source.slice(topoView, actionbar), /active && h\(React\.Fragment/)

  const gitTree = source.indexOf('return function GitTree(')
  const head = source.indexOf("className: 'git-view-head'", gitTree)
  const tools = source.indexOf("className: 'git-view-tools'", head)
  const pr = source.indexOf("className: 'gt-pr-trigger'", tools)
  const refresh = source.indexOf("className: 'git-refresh-btn'", tools)
  const topologyMount = source.indexOf('h(Topology', tools)
  assert.ok(head > gitTree && tools > head)
  assert.ok(pr > tools && refresh > pr && topologyMount > refresh)
  const header = source.slice(head, topologyMount)
  assert.doesNotMatch(header, /git-more-btn|git-more-menu|git-primary-btn|更多 Git 操作/)
  assert.doesNotMatch(header, /btn\('提交'/)
  assert.doesNotMatch(source, /git-more-btn|git-more-menu/)
  assert.doesNotMatch(source, /git-view-head-top/)

  const bar = source.slice(actionbar, graph)
  for (const action of [
    'openCommit', 'openFetch', 'openPush', 'openBranchSync', 'onOpenForkSync',
    'syncMainFromUpstream', 'openWorktrees', 'openConflicts', 'openBatch',
    'openLogs', 'copyHandoff', 'openViewMenu',
  ]) {
    assert.ok(bar.includes(action), `missing ${action}`)
  }

  assert.match(css, /\.git-view-head\{[^}]*display:flex[^}]*flex-wrap:wrap/)
  assert.doesNotMatch(css, /\.git-view-head\{[^}]*flex-direction:column/)
  assert.match(css, /\.git-view-tools\{[^}]*display:flex[^}]*flex:none/)
  assert.match(css, /\.gt-actionbar\{[^}]*position:absolute[^}]*top:10px/)
  assert.match(css, /\.gt-actionbar\{[^}]*overflow-x:auto/)
})

test('Git 树视图弹层不触发拓扑整树重绘并避免高成本模糊', () => {
  const source = readFileSync(new URL('./dist/git-tree.js', import.meta.url), 'utf8')
  const css = readFileSync(new URL('./dist/collaboration.css', import.meta.url), 'utf8')

  assert.match(source, /function createGitViewStore\(\)/)
  assert.match(source, /function GitViewPanel\(\{store, renderContent\}\)[\s\S]*?useGitViewStore\(store\)/)
  assert.match(source, /h\(GitViewTrigger, \{[\s\S]*?store: viewStore/)
  assert.match(source, /h\(GitViewPanel, \{store: viewStore, renderContent: renderViewPanelContent\}\)/)
  assert.doesNotMatch(source, /const \[viewOpen, setViewOpen\] = useState/)
  assert.doesNotMatch(source, /viewPanelMotion/)
  assert.doesNotMatch(css, /\.gt-view-panel\{[^}]*backdrop-filter/)
  assert.match(css, /\.gt-focus-row\{[^}]*content-visibility:auto/)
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
