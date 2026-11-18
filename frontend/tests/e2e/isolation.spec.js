import { test, expect } from '@playwright/test'
import { loadIsolatedRuntime, assertTestHealth } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()

test('浏览器与独立助手共享测试账本，原件上传后可以回读', async ({ page }) => {
  const health = await page.request.get(`${runtime.backend_url}/api/health`)
  assertTestHealth(runtime, await health.json())
  await page.goto('/inventory-goods')
  // 侧栏账本名显示 currentAccount.name（Layout.vue .side-nm-sub），证明浏览器在隔离账本上
  await expect(page.locator('.side-nm-sub')).toContainText('隔离测试公司')
  await expect(page.locator('.el-tab-pane:visible .el-table__row').filter({ hasText: '助手隔离样例' }).first()).toBeVisible()
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const headers = { 'X-Instance-ID': runtime.identity.instance_id,
    'X-Account-ID': String(runtime.account_id), 'X-Operator': 'user', Authorization: `Bearer ${token}` }
  const original = Buffer.from('%PDF-1.4\n% isolated fixture\n%%EOF\n')
  const upload = await page.request.post(`${runtime.backend_url}/api/invoices/upload`, {
    headers, multipart: { file: { name: 'isolated-original.pdf', mimeType: 'application/pdf', buffer: original },
      invoice_no: `TEST-${runtime.run_id}`, direction: 'in', invoice_type: 'ordinary',
      amount_with_tax: '101.00', tax_amount: '1.00', tax_rate: '0.01',
      counterparty_name: '虚构隔离供应商', issue_date: '2026-07-01' },
  })
  expect(upload.ok(), await upload.text()).toBe(true)
  const invoice = await upload.json()
  const saved = await page.request.get(`${runtime.backend_url}/api/invoices/${invoice.id}/pdf`, { headers })
  expect(saved.ok()).toBe(true)
  expect(await saved.body()).toEqual(original)
})
