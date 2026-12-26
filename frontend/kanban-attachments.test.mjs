import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { validateAttachmentSelection, withAttachmentName } from './dist/kanban.js'

const source = readFileSync(new URL('./dist/kanban.js', import.meta.url), 'utf8')
const styles = readFileSync(new URL('./dist/collaboration.css', import.meta.url), 'utf8')

test('需求看板支持附件上传、删除、图片缩略图和大图查看', () => {
  assert.match(source, /new FormData\(\)/)
  assert.match(source, /\/kanban\/' \+ encodeURIComponent\(targetId\) \+ '\/attachments'/)
  assert.match(source, /onPaste: handleAttachmentPaste/)
  assert.match(source, /clipboardData\?\.items/)
  assert.match(source, /getAsFile\(\)/)
  assert.match(source, /className: 'kanban-card-image'/)
  assert.match(source, /kanban-image-viewer-dialog/)
  assert.match(source, /openAttachmentViewer\(editing, attachmentsItem, '返回编辑'\)/)
  assert.match(source, /btn\(viewer\.returnLabel \|\| '返回'/)
  assert.match(source, /\/attachments\/' \+ encodeURIComponent\((?:attachment|latest)\.id\)/)
  assert.match(source, /\?download=1/)
})

test('新建需求可以暂存、移除附件并随需求原子创建上传', () => {
  assert.match(source, /\/api\/kanban\/create-with-attachments/)
  assert.match(source, /form\.append\('payload', JSON\.stringify\(payload\(\)\)\)/)
  assert.match(source, /form\.append\('files', item\.file, item\.filename\)/)
  assert.match(source, /const \[pendingAttachments, setPendingAttachments\] = useState\(\[\]\)/)
  assert.match(source, /function clearPendingAttachments\(\)/)
  assert.match(source, /pendingAttachmentsRef\.current/)
  assert.match(source, /保存前可预览、移除，保存时一并上传/)
  assert.match(source, /pendingAttachments\.length > 0/)
  assert.match(source, /if \(!editing\?\.id\) \{\s*removePendingAttachment\(attachment\.id\)/)
  assert.match(source, /clearPendingAttachments\(\)\s*setEditing\(null\)/)
})

test('附件前端口径与后端限制一致并处理粘贴文件名称', () => {
  const file = (name, size = 1) => ({name, size})

  assert.equal(validateAttachmentSelection([file('REPORT.PDF')], 0), '')
  assert.match(validateAttachmentSelection([file('legacy.doc')], 0), /旧版 Office/)
  assert.match(validateAttachmentSelection([file('payload.exe')], 0), /不支持的文件类型/)
  assert.match(validateAttachmentSelection([file('empty.txt', 0)], 0), /内容为空/)
  assert.match(
    validateAttachmentSelection([file('large.txt', 20 * 1024 * 1024 + 1)], 0),
    /超过单文件大小上限/,
  )
  assert.match(
    validateAttachmentSelection(Array.from({length: 11}, (_, index) => file(`${index}.txt`)), 0),
    /单次最多上传 10 个附件/,
  )
  assert.match(validateAttachmentSelection([file('overflow.txt')], 20), /最多保留 20 个附件/)
  assert.match(
    validateAttachmentSelection(
      [file('first.txt', 15 * 1024 * 1024), file('second.txt', 15 * 1024 * 1024)],
      0,
      60 * 1024 * 1024,
    ),
    /单次上传总量不能超过 80 MB/,
  )

  const pasted = new File([new Uint8Array([1, 2, 3])], '截图', {type: 'image/png'})
  const renamed = withAttachmentName(pasted)
  assert.equal(renamed.name, '截图.png')
  assert.equal(renamed.type, 'image/png')
  assert.equal(withAttachmentName(new File(['text'], '说明.txt')).name, '说明.txt')
})

test('需求附件样式覆盖卡片缩略图、上传区和大图预览', () => {
  assert.match(styles, /\.kanban-card-image-grid\{/)
  assert.match(styles, /\.kanban-attachment-box\{/)
  assert.match(styles, /\.kanban-attachment-box\.drag-active\{/)
  assert.match(styles, /\.kanban-image-viewer-stage img\{/)
  assert.match(styles, /\.kanban-image-viewer-thumb\.active\{/)
  assert.match(
    styles,
    /\.kanban-attachment-item button\.kanban-attachment-name\{[^}]*display:block[^}]*width:100%[^}]*text-align:left/,
  )
})

test('需求附件展示 GitHub 同步状态并保护 Issue 正文内嵌图片', () => {
  assert.match(source, /已同步 GitHub/)
  assert.match(source, /GitHub 同步失败/)
  assert.match(source, /待同步 GitHub/)
  assert.match(source, /attachmentsItem\.can_delete === false/)
  assert.match(source, /href: attachmentsItem\.remote_url/)
})

test('需求附件操作前核对状态并处理旧弹窗、删除收敛与刷新', () => {
  assert.match(source, /fetchAttachments/)
  assert.match(source, /checkAttachmentCurrent/)
  assert.match(source, /X-Attachment-Revision/)
  assert.match(source, /附件已在其他位置更新，请刷新后再操作。/)
  assert.match(source, /已在其他位置删除，界面已刷新。/)
  assert.match(source, /already_deleted/)
  assert.match(source, /刷新附件列表/)
  assert.match(source, /response\.status === 409/)
  assert.match(source, /response\.status === 404/)
  assert.match(source, /errorCode !== 'attachment_updated'/)
  assert.match(source, /downloadAttachment\(card\.id, attachment\)/)
  assert.match(source, /sync_status === 'error'/)
  assert.match(source, /等待重试同步/)
  assert.match(source, /missingContent/)
  assert.match(source, /onError: handleViewerImageError/)
  assert.match(source, /attachmentPreviewUrl/)
  assert.match(source, /openAttachmentViewer\(editing, attachmentsItem, '返回编辑'\)/)
  assert.match(styles, /\.kanban-attachment-refresh\{/)
})
