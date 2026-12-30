import { test, expect } from '@playwright/test'
import { execFileSync } from 'node:child_process'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()

test('批量资料逐份显示候选或手动原因，核对后填入并修正草稿', async ({ page }) => {
  const pdf = Buffer.from(execFileSync(process.env.INVENTORY_TEST_PYTHON || 'python', ['../tests/fixtures/invoice_text_pdf.py'], { encoding: 'utf8' }).trim(), 'base64')
  await page.goto('/intake')
  await page.locator('.intake-container input[type=file]').setInputFiles([
    { name: '文字发票.pdf', mimeType: 'application/pdf', buffer: pdf },
    { name: '损坏原件.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-broken') },
    { name: '扫描原件.png', mimeType: 'image/png', buffer: Buffer.from('fictional image') },
    { name: '不支持.txt', mimeType: 'text/plain', buffer: Buffer.from('fictional unsupported') },
  ])
  const rows = page.getByTestId('intake-table').locator('.el-table__body-wrapper .el-table__row')
  const extracted = rows.filter({ hasText: '文字发票.pdf' }).first()
  await expect(extracted).toContainText('候选待核对')
  await expect(rows.filter({ hasText: '损坏原件.pdf' }).first()).toContainText('需手动填写')
  await expect(rows.filter({ hasText: '扫描原件.png' }).first()).toContainText('需手动填写')
  await expect(page.getByTestId('upload-results')).toContainText('损坏原件.pdf')
  const unsupported = page.getByTestId('upload-results').getByRole('listitem').filter({ hasText: '不支持.txt' })
  await expect(unsupported).toContainText('未上传：支持PDF或图片原件')
  await extracted.getByRole('button', { name: '补全' }).click()
  const dialog = page.getByRole('dialog', { name: '补全票面信息' })
  await expect(dialog).toContainText('99990000000000000041')
  await expect(dialog).toContainText('虚构测试销方有限公司')
  await expect(dialog).toContainText('多种税率')
  await expect(dialog).toContainText('第1页')
  const candidate = dialog.getByRole('region', { name: '本机提取候选', exact: true })
  const numberSource = candidate.getByRole('row').filter({ has: page.getByRole('rowheader', { name: '发票号码', exact: true }) }).locator('details')
  const detailSource = candidate.getByRole('row').filter({ hasText: '过滤器' }).locator('details').first()
  await numberSource.locator('summary').press('Enter')
  await expect(numberSource.locator('pre')).toContainText('99990000000000000041')
  await expect(numberSource.locator('pre')).toBeVisible()
  await detailSource.locator('summary').click()
  await expect(detailSource.locator('pre')).toContainText('过滤器')
  await expect(detailSource.locator('pre')).toBeVisible()
  const raw = candidate.locator('.extracted-text')
  await raw.getByText('查看提取原文', { exact: true }).click()
  await expect(raw.locator('pre')).toContainText('价税合计')
  await expect(raw.locator('pre')).toBeVisible()
  await expect(candidate).toContainText('不会覆盖已填写的值')
  await page.screenshot({ path: `${runtime.output_dir}/candidate-review.png`, fullPage: true, animations: 'disabled' })
  const number = dialog.locator('.el-form-item', { hasText: '发票号码' }).locator('input')
  await expect(number).toHaveValue('')
  await dialog.getByRole('button', { name: '填入空白字段' }).click()
  await expect(number).toHaveValue('99990000000000000041')
  const tax = dialog.locator('.el-form-item', { hasText: '税额' }).locator('input')
  await expect(tax).toHaveValue('19.00')
  await tax.fill('18.00')
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect(dialog).toBeHidden()
  await extracted.getByRole('button', { name: '补全' }).click()
  await expect(tax).toHaveValue('18')
  await expect(dialog).toContainText('19.00')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const response = await page.request.get(`${runtime.backend_url}/api/intakes`, { headers: {
    'X-Instance-ID': runtime.identity.instance_id, 'X-Account-ID': String(runtime.account_id), 'X-Ledger-UID': runtime.ledger_uid, Authorization: `Bearer ${token}`,
  } })
  const record = (await response.json()).items.find(row => row.original_filename === '文字发票.pdf')
  expect(record.status).toBe('pending')
  expect(record.invoice_id).toBeNull()
  expect(Number(record.tax_amount)).toBe(18)
})
