import { test, expect } from '@playwright/test'
import { loadIsolatedRuntime, assertTestHealth } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()

test('上传原件、补全票面并与助手共享事实后预演入账', async ({ page }) => {
  const health = await page.request.get(`${runtime.backend_url}/api/health`)
  assertTestHealth(runtime, await health.json())

  await page.goto('/intake')
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '隔离测试公司', exact: true }).click()
  await expect(page.getByTestId('page-title')).toHaveText('资料收件箱')

  const invoiceNo = `INTAKE-${runtime.run_id.slice(0, 8).toUpperCase()}`
  await page.locator('.intake-container input[type=file]').setInputFiles({
    name: '虚构发票.pdf',
    mimeType: 'application/pdf',
    buffer: Buffer.from('%PDF-1.4\n% intake ui fixture\n%%EOF\n'),
  })

  const row = page.locator('.el-table__row').filter({ hasText: '虚构发票.pdf' }).first()
  await expect(row).toBeVisible()
  await expect(row).toContainText('待补全')

  // 侧栏徽标：上传后待整理数大于 0（事件通知 + 重新拉取 total）
  const inbox = page.getByRole('link', { name: /^收件箱\s+[1-9]\d*$/ })
  await expect(inbox).toHaveAttribute('href', '/intake')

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

  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const headers = {
    'X-Instance-ID': runtime.identity.instance_id,
    'X-Account-ID': String(runtime.account_id), 'X-Ledger-UID': runtime.ledger_uid,
    'X-Operator': 'user',
    Authorization: `Bearer ${token}`,
  }
  // 既有助手通过共用受控接口保存独立确认事实；网页读取后预演、明确执行。
  const create = async (path, data) => {
    const response = await page.request.post(`${runtime.backend_url}/api/${path}`, { headers, data })
    expect(response.ok(), await response.text()).toBe(true)
    const body = await response.json()
    return body.entity_id || body.id
  }
  const supplierId = await create('suppliers', { name: '虚构隔离供应商', confirm_duplicate_name: false })
  const productId = await create('products', {
    name: '虚构隔离转售商品', sku: `UI-${runtime.run_id}`,
    unit: '个', purchase_price: 0, sale_price: 0, min_stock: 0, track_inventory: true, initial_stock: 0,
  })
  const intakeRows = await (await page.request.get(`${runtime.backend_url}/api/intakes`, { headers })).json()
  const intakeId = intakeRows.items.find(item => item.invoice_no === invoiceNo).id
  const facts = await page.request.patch(`${runtime.backend_url}/api/intakes/${intakeId}/business/facts`, {
    headers, data: { expected_revision: 0, changes: {
      business_kind: 'purchase', purpose: 'resale', actual_date: '2026-09-29', delivery_completed: true,
      partner_id: supplierId, amount_with_tax: '1010.00', tax_amount: '10.00', input_tax_deducted: false,
      // 业务确认界面的单价字段是含税单价：含税合计必须等于价税合计 1010
      items: [{ product_id: productId, quantity: 1, unit_price: '1010.00', tax_rate: '0.01' }], settlement: 'unpaid',
    } },
  })
  expect(facts.ok(), await facts.text()).toBe(true)
  await row.getByRole('button', { name: '业务确认' }).click()
  const business = page.getByRole('dialog', { name: '确认业务与入账' })
  await expect(business.getByLabel('实际交付或服务日期', { exact: true })).toHaveValue('2026-09-29')
  await business.getByRole('button', { name: '查看入账预演', exact: true }).click()
  await expect(business).toContainText('预演已就绪，尚未入账')
  await business.getByRole('button', { name: '确认执行入账', exact: true }).click()
  await page.getByRole('dialog', { name: '执行当前预演' }).getByRole('button', { name: '确认入账', exact: true }).click()
  await expect(business).toContainText('已执行入账')
  await expect(business).toContainText('采购记录')
  const invoices = await page.request.get(`${runtime.backend_url}/api/invoices?page=1&page_size=100`, { headers })
  expect(invoices.ok(), await invoices.text()).toBe(true)
  const payload = await invoices.json()
  const saved = (payload.items || []).find(item => item.invoice_no === invoiceNo)
  expect(saved, '入账后应能在发票列表中找到真实票号').toBeTruthy()
  expect(String(saved.issue_date).slice(0, 10)).toBe('2026-09-28')
  expect(Number(saved.tax_amount)).toBe(10)
})
