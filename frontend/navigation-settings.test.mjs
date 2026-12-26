import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'

const frontend = join(import.meta.dirname, 'dist')

test('左侧导航和页面逻辑不再包含首页、流程图与对话历史', async () => {
  const shell = await readFile(join(frontend, 'shell.js'), 'utf8')
  assert.doesNotMatch(shell, /label:\s*'首页'/)
  assert.doesNotMatch(shell, /label:\s*'流程图'/)
  assert.doesNotMatch(shell, /label:\s*'对话历史'/)
  assert.doesNotMatch(shell, /page\s*===\s*[013]\b/)
  assert.doesNotMatch(shell, /go\([01]\)/)
  assert.doesNotMatch(shell, /createHomeCode|HomeCodeThread|<Workspace|h\(Workspace/)
})

test('设置弹窗只保留模型与密钥配置', async () => {
  const settings = await readFile(join(frontend, 'app-settings.js'), 'utf8')
  assert.match(settings, /title:\s*'模型与密钥'/)
  assert.doesNotMatch(settings, /通用与专业模式|专业模式|首页文档处理模式|代码任务默认执行引擎/)
  assert.doesNotMatch(settings, /SegmentedControl/)
})

test('GitHub 登录入口在桌面与移动端都保留钥匙图标', async () => {
  const shell = await readFile(join(frontend, 'shell.js'), 'utf8')
  assert.match(shell, /const accountBtn = btn\(accountLabel,[\s\S]*?icon:icon\('key'\)/)
  assert.match(shell, /fp-account-label/)
  assert.match(shell, /fp-account-dot/)
})
