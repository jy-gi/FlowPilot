const labels = {
  passed: '通过', blocked: '无法验证', failed: '阻断提交', deferred: '既有失败，不阻断',
  pending: '待执行', queued: '排队中', running: '运行中',
  resolving: '正在处理冲突', testing: '正在验证',
  new: '新增失败', related: '既有相关失败', unrelated: '既有无关失败',
  missing: '无此测试文件', skipped: '未运行', repairing: '正在修复', unknown: '归属未知',
}
const scopeLabels = {
  docs_only: '仅文档，跳过功能测试',
  affected_modules: '受影响模块',
  conflict_modules: '冲突模块及相关功能',
  integration: '跨模块集成验证',
  broad: '扩大验证范围',
  full: '全量验证',
}
const selectionSourceLabels = {
  agent: 'Agent 选测',
  rule_skip: '按规则跳过',
  selection_failed: '选测失败',
  user_full: '用户要求全量',
}

export function conflictTestStatusLabel(test) {
  return test?.timed_out ? '超时，需人工确认' : labels[test?.status] || '执行中'
}

export function createConflictTestTriage(React, Button) {
  const h = React.createElement
  const finished = status => !['pending', 'queued', 'running'].includes(status)
  const seconds = value => {
    const number = Number(value)
    return Number.isFinite(number) ? `${Number.isInteger(number) ? number : number.toFixed(1)} 秒` : ''
  }
  const statusLabel = conflictTestStatusLabel
  const attemptStatus = attempt => attempt.timed_out ? '超时' : labels[attempt.status] || attempt.status || '执行中'

  return function ConflictTestTriage({report, disabled, onFollowup}) {
    if (!report) return null
    const tests = report.tests || []
    const planned = Number.isInteger(report.planned) ? report.planned : tests.length
    const completed = tests.filter(test => finished(test.status) && test.comparison?.status !== 'running').length
    const runningTests = tests.map(test => test.comparison?.status === 'running'
      ? {...test.comparison, file: '基线 · ' + test.file} : test).filter(test => test.status === 'running')
    const queued = tests.filter(test =>
      ['pending', 'queued'].includes(test.status)
      || ['pending', 'queued'].includes(test.comparison?.status)).length
    const attemptCount = tests.reduce((total, test) => {
      const attempts = value => Math.max(
        Number(value?.attempt) || 0, value?.attempts?.length || 0,
      )
      return total + attempts(test) + attempts(test.comparison)
    }, 0)
    const concurrencyLimit = Number.isInteger(report.test_concurrency_limit)
      ? report.test_concurrency_limit : 4
    const active = runningTests.length > 0
    const attention = ['failed', 'manual', 'blocked'].includes(report.status)
      || tests.some(test => test.failures?.length || test.status === 'blocked')
    const selecting = report.selection_source === 'selecting'
    const selectionFailed = report.selection_source === 'selection_failed'
    const result = selecting ? 'Agent 正在选测'
      : selectionFailed ? '选测失败 · 验证受阻'
      : report.selection_source === 'rule_skip' ? '按规则跳过'
      : attention ? (report.summary || '需检查')
      : report.status === 'passed' ? `${tests.filter(test => test.status === 'passed').length}/${planned} 项通过`
      : active ? `${completed}/${planned} 项完成`
      : labels[report.status] || report.status
    return h('details', {
      className: 'ca-fold' + (attention ? ' ca-warning' : ''),
      key: String(attention) + ':' + String(active),
      open: attention || active,
    },
      h('summary', null, '提交前测试', h('span', null, result)),
      report.summary && !attention && report.selection_source !== 'rule_skip' && h('p', null, report.summary),
      report.selection_source === 'rule_skip'
        ? h('p', {className: 'ca-selection-scope'},
          `按规则跳过功能测试`
            + ` · ${report.selection_skip_reason || report.selection_summary || report.summary || '无净改动或仅文档改动'}`)
        : report.selection_source === 'selection_failed'
          ? h('p', {className: 'ca-selection-scope ca-warning'},
            `选测失败：${report.selection_error || report.selection_summary || 'Agent 清单缺失或无效'}`)
          : report.selection_scope && h('p', {className: 'ca-selection-scope'},
            `${selectionSourceLabels[report.selection_source] ? selectionSourceLabels[report.selection_source] + ' · ' : ''}`
            + `选测范围：${scopeLabels[report.selection_scope] || report.selection_scope}`
            + (report.selection_summary ? ` · ${report.selection_summary}` : '')),
      report.selection_limitations?.length > 0 && h('ul', {
        className: 'ca-selection-limitations', 'aria-label': '验证局限',
      }, report.selection_limitations.map((item, index) =>
        h('li', {key: index}, item))),
      report.base && h('p', null, `目标分支基线 ${report.base.slice(0, 12)}`),
      report.conflicts?.length > 0 && h('details', null,
        h('summary', null, `冲突文件（${report.conflicts.length}）`),
        h('pre', null, report.conflicts.join('\n'))),
      (selecting || selectionFailed) && h('p', {role: 'status'},
        `选测尝试 ${report.selection_attempts || 0} 次 · ${selecting ? '正在核对用例与覆盖范围' : '本轮测试尚未启动'}`),
      !selecting && !selectionFailed && planned > 0 && h('div', {className: 'ca-test-overview', role: 'status'},
        h('strong', null, active
          ? `当前文件：${runningTests.map(test => test.file).join('、')}`
          : `验证进度：${completed}/${planned} 项完成`),
        h('span', null, active && `${completed}/${planned} 项完成`),
        h('small', {className: 'ca-test-concurrency'},
          `测试配置上限 ${concurrencyLimit} · 运行 ${runningTests.length} · `
          + `排队 ${queued} · 尝试 ${attemptCount} 次`),
        runningTests.map(test => h('small', {key: test.file},
          `${test.file} · 已用 ${seconds(test.elapsed_seconds) || '0.0 秒'}`
          + ` · 已完成 ${test.completed_cases ?? 0} 个用例`
          + (test.attempt > 1 ? ` · 第 ${test.attempt} 次尝试` : '')))),
      tests.map(test => h('article', {key: test.file, className: 'ca-event'},
        h('div', {className: 'ca-event-head'},
          h('span', null, test.required ? '必跑' : '按改动选测'),
          h('strong', null, test.file),
          h('span', null, statusLabel(test), test.cached && ' · 已复用')),
        h('small', {className: 'ca-test-meta'}, [
          `选测原因：${test.selection_reason || '未记录'}`,
          test.timeout != null && `时限 ${seconds(test.timeout)}`,
          test.elapsed_seconds != null && `已用 ${seconds(test.elapsed_seconds)}`,
          test.completed_cases != null && `已完成 ${test.completed_cases} 个用例`,
          test.attempt && `第 ${test.attempt} 次尝试`,
          test.cached && '复用已通过结果',
          test.baseline && (test.baseline === 'failed' ? '基线也失败' : `基线 ${labels[test.baseline]}`),
        ].filter(Boolean).join(' · ')),
        test.reason && h('small', {className: 'ca-test-reason'}, test.reason),
        test.cases?.length && h('div', {className: 'ca-required-cases'},
          h('strong', null, `必跑用例清单（${test.cases.length}）`),
          h('ul', {'aria-label': '必跑用例清单'},
            test.cases.map((item, index) => h('li', {key: item.id || index},
              h('strong', null, item.name || item.id),
              h('span', null, ` · ${labels[item.status] || item.status || '待执行'}`),
              h('small', null, ` · 选择原因：${item.reason || '必跑'}`))))),
        test.comparison?.timed_out && h('details', {className: 'ca-test-output'},
          h('summary', null, '基线超时记录'),
          test.comparison.attempts?.map((attempt, index) => h('div', {key: index},
            h('small', null, `第 ${index + 1} 次 · ${seconds(attempt.elapsed_seconds)} · 已完成 ${attempt.completed_cases} 个用例`),
            h('pre', null, attempt.output)))),
        test.attempts?.length > 1 && h('details', {className: 'ca-test-attempts'},
          h('summary', null, `尝试记录（${test.attempts.length}）`),
          test.attempts.map((attempt, index) => h('div', {key: index, className: 'ca-test-attempt'},
            h('strong', null, `第 ${index + 1} 次 · ${attemptStatus(attempt)}`),
            h('small', null, [
              attempt.timeout != null && `时限 ${seconds(attempt.timeout)}`,
              attempt.elapsed_seconds != null && `已用 ${seconds(attempt.elapsed_seconds)}`,
              attempt.completed_cases != null && `已完成 ${attempt.completed_cases} 个用例`,
            ].filter(Boolean).join(' · ')),
            attempt.output && h('pre', null, attempt.output)))),
        test.output && h('details', {className: 'ca-test-output'},
          h('summary', null, '查看最后输出'), h('pre', null, test.output)),
        test.failures?.map(failure => h('div', {key: failure.id, className: 'ca-event'},
          h('strong', null, labels[failure.kind], ' · ', failure.case),
          h('pre', null, failure.detail),
          (failure.requirement_id
            ? h('small', {role: 'status'}, '已转需求待办')
            : h(Button, {
              type: 'button', size: 'sm', disabled,
              onClick: () => onFollowup(failure.id),
            }, '转需求待办')))))))
  }
}
