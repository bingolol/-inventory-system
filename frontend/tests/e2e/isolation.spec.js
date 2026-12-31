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
    'X-Account-ID': String(runtime.account_id), 'X-Ledger-UID': runtime.ledger_uid, 'X-Operator': 'user', Authorization: `Bearer ${token}` }
  const original = Buffer.from('%PDF-1.4\n% isolated fixture\n%%EOF\n')
  // #396 片②：上传只落文件并返回路径，建票单独走 /api/invoices（蓝票必须给建单动作）
  const upload = await page.request.post(`${runtime.backend_url}/api/invoices/upload`, {
    headers, multipart: { file: { name: 'isolated-original.pdf', mimeType: 'application/pdf', buffer: original } },
  })
  expect(upload.ok(), await upload.text()).toBe(true)
  const { pdf_path: pdfPath } = await upload.json()
  const products = await page.request.get(`${runtime.backend_url}/api/products?page_size=1`, { headers })
  expect(products.ok(), await products.text()).toBe(true)
  const productId = (await products.json()).items[0].id
  const supplierName = '虚构隔离供应商-' + runtime.run_id.slice(0, 8)
  const supplier = await page.request.post(`${runtime.backend_url}/api/suppliers`, {
    headers, data: { name: supplierName, confirm_duplicate_name: true },
  })
  expect(supplier.ok(), await supplier.text()).toBe(true)
  const partnerId = (await supplier.json()).entity_id
  expect(partnerId).toBeGreaterThan(0)
  const created = await page.request.post(`${runtime.backend_url}/api/invoices`, {
    headers, data: {
      invoice_no: `TEST-${runtime.run_id}`, direction: 'in', invoice_type: 'ordinary',
      amount_without_tax: '100.00', amount_with_tax: '101.00', tax_amount: '1.00', tax_rate: '0.01',
      counterparty_name: supplierName, partner_id: partnerId,
      issue_date: '2026-07-01', business_date: '2026-07-01', purpose: 'resale', payment_method: 'company', is_red_invoice: false,
      certification_status: 'n_a',
      pdf_path: pdfPath, purchase_order_action: 'auto_create',
      items: [{ product_id: productId, quantity: 1, unit_price: '100.00', tax_rate: '0.01',
        tax_amount: '1.00', amount_with_tax: '101.00' }],
    },
  })
  expect(created.ok(), await created.text()).toBe(true)
  const invoice = (await created.json()).data
  const saved = await page.request.get(`${runtime.backend_url}/api/invoices/${invoice.id}/pdf`, { headers })
  expect(saved.ok()).toBe(true)
  expect(await saved.body()).toEqual(original)
})
