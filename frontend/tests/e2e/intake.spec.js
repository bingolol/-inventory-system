import { test, expect } from '@playwright/test'
import { loadIsolatedRuntime, assertTestHealth } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()

test('上传原件生成收件草稿，补全票面后确认入账', async ({ page }) => {
  const health = await page.request.get(`${runtime.backend_url}/api/health`)
  assertTestHealth(runtime, await health.json())

  await page.goto('/intake')
  await expect(page.getByTestId('page-title')).toHaveText('资料收件箱')

  const invoiceNo = `INTAKE-${runtime.run_id.slice(0, 8)}`
  await page.locator('.intake-container input[type=file]').setInputFiles({
    name: '虚构发票.pdf',
    mimeType: 'application/pdf',
    buffer: Buffer.from('%PDF-1.4\n% intake ui fixture\n%%EOF\n'),
  })

  const row = page.locator('.el-table__row').filter({ hasText: '虚构发票.pdf' }).first()
  await expect(row).toBeVisible()
  await expect(row).toContainText('待补全')

  await row.getByRole('button', { name: '补全' }).click()
  const dialog = page.locator('.el-dialog:visible')
  await expect(dialog).toBeVisible()

  await dialog.locator('.el-form-item', { hasText: '发票号码' }).locator('input').fill(invoiceNo)
  await dialog.locator('.el-form-item', { hasText: '方向' }).locator('.el-select').click()
  await page.getByRole('option', { name: '进项' }).click()
  await dialog.locator('.el-form-item', { hasText: '发票类型' }).locator('.el-select').click()
  await page.getByRole('option', { name: '普通发票' }).click()
  await dialog.locator('.el-form-item', { hasText: '对方名称' }).locator('input').fill('虚构隔离供应商')
  const dateInput = dialog.locator('.el-form-item', { hasText: '开票日期' }).locator('input')
  await dateInput.fill('2026-09-28')
  await dateInput.press('Enter')
  await dialog.locator('.el-form-item', { hasText: '税率' }).locator('.el-select').click()
  await page.getByRole('option', { name: '1%' }).click()
  await dialog.locator('.el-form-item', { hasText: '价税合计' }).locator('input').fill('1010.00')
  await dialog.locator('.el-form-item', { hasText: '税额' }).locator('input').fill('10.00')
  const [saveResponse] = await Promise.all([
    page.waitForResponse(response =>
      response.url().includes('/api/intakes/') && response.request().method() === 'PATCH'),
    dialog.getByRole('button', { name: '保存' }).click(),
  ])
  expect(saveResponse.ok(), await saveResponse.text()).toBe(true)

  await expect(dialog).toBeHidden()
  await expect(row).toContainText('已齐备')

  await row.getByRole('button', { name: '确认入账' }).click()
  await page.locator('.el-message-box__btns').getByRole('button', { name: '确认入账' }).click()
  await expect(row).toContainText('已入账')
  await expect(row).toContainText(`#`)

  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const headers = {
    'X-Instance-ID': runtime.identity.instance_id,
    'X-Account-ID': String(runtime.account_id),
    'X-Operator': 'user',
    Authorization: `Bearer ${token}`,
  }
  const invoices = await page.request.get(`${runtime.backend_url}/api/invoices?page=1&page_size=100`, { headers })
  expect(invoices.ok(), await invoices.text()).toBe(true)
  const payload = await invoices.json()
  const saved = (payload.items || []).find(item => item.invoice_no === invoiceNo)
  expect(saved, '入账后应能在发票列表中找到真实票号').toBeTruthy()
  expect(String(saved.issue_date).slice(0, 10)).toBe('2026-09-28')
  expect(Number(saved.tax_amount)).toBe(10)
})
