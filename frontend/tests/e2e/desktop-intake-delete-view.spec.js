import { test, expect } from '@playwright/test'
import path from 'node:path'
import { loadIsolatedRuntime } from '../support/isolated-runtime'

const runtime = loadIsolatedRuntime()
test.use({ viewport: { width: 1024, height: 768 }, deviceScaleFactor: 2, colorScheme: 'dark' })

test('本次收件逐份反馈可收合；删除窗口点保留后，原件仍能通过实际入口读取', async ({ page }) => {
  await page.goto('/intake')
  async function file(name) { return { name, mimeType: 'application/pdf', buffer: Buffer.from(`%PDF-1.4\n% synthetic proof: ${name}\n%%EOF`) } }
  const first = '虚构资料｜门店上门服务长文件名示例.pdf'
  const second = '虚构资料｜办公设备巡检.pdf'
  await page.locator('.intake-container input[type=file]').setInputFiles([await file(first), await file(second)])
  const upload = page.getByTestId('upload-results')
  const report = upload.locator('li')
  await expect(report).toHaveCount(2)
  await expect(report.filter({ hasText: first })).toBeVisible()
  await expect(report.filter({ hasText: second })).toBeVisible()
  await upload.getByText('本次上传结果（逐份处理）', { exact: true }).click()
  await expect(report.first()).toBeHidden()
  await upload.getByText('本次上传结果（逐份处理）', { exact: true }).click()
  await expect(report.first()).toBeVisible()
  const writeDeletes = []
  page.on('request', req => {
    if (req.method() === 'DELETE' && new URL(req.url()).pathname.startsWith('/api/intakes/')) writeDeletes.push(req.method())
  })
  const row = page.getByRole('row').filter({ hasText: first })
  await row.getByRole('button', { name: '删除', exact: true }).click()
  const keep = page.getByRole('dialog', { name: '删除未入账资料', exact: true })
  const note = keep.locator('.el-message-box__message p')
  await expect(note).toHaveCSS('white-space', 'pre-line')
  expect((await note.textContent()).split('\n').length).toBe(3)
  await expect(note).toContainText(first)
  await expect(note).toContainText('原件、提取候选和已保存的草稿都会移除')
  await keep.locator('.el-message-box').screenshot({ path: path.join(runtime.output_dir, 'intake-delete-confirm-1024-dark.png'), animations: 'disabled' })
  await keep.getByRole('button', { name: '保留资料', exact: true }).click()
  await expect(keep).toBeHidden()
  const [original] = await Promise.all([
    page.waitForResponse(res => /\/api\/intakes\/\d+\/file$/.test(new URL(res.url()).pathname)),
    row.getByRole('button', { name: '原件', exact: true }).click(),
  ])
  expect(original.ok()).toBeTruthy()
  await expect(page.getByRole('dialog', { name: '原件预览' }).getByTitle('上传的原件')).toBeVisible()
  expect(writeDeletes).toEqual([])
})
