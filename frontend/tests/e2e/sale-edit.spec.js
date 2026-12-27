import { test, expect } from '@playwright/test'
import { createIsolatedApi } from '../support/isolated-api.js'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'

test('已入账的有票和无票销售都不可改，删除后保留原金额和明细', async ({ page }) => {
  const api = await createIsolatedApi(loadIsolatedRuntime(), '销售明细')
  const tag = 'Edit' + Date.now()
  const date = new Date().toLocaleDateString('sv-SE')
  async function create(path, data) {
    const response = await api.post(path, { data })
    expect(response.ok(), await response.text()).toBeTruthy()
    const result = await response.json()
    return result.data ?? result
  }
  try {
    const product = await create('/api/products', {
      name: tag, sku: tag, category: '服务', unit: '次', track_inventory: false,
      purchase_price: 0, sale_price: 100, min_stock: 0, initial_stock: 0,
    })
    const sale = await create('/api/sales/no-invoice', {
      business_date: date, payment_status: 'unpaid', notes: tag + '-A', idempotency_key: tag,
      items: [{ product_id: product.id, quantity: 1, gross_unit_price: 226 }],
    })
    await create('/api/invoices/quick', {
      invoice_no: tag, direction: 'out', invoice_type: 'ordinary', certification_status: 'n_a',
      is_red_invoice: false, amount_with_tax: 101, tax_amount: 1, tax_rate: 0.01,
      counterparty_name: tag, buyer_name: tag, seller_name: '隔离测试公司',
      issue_date: date, business_date: date, sale_order_action: 'auto_create',
      items: [{ product_id: product.id, quantity: 1, unit_price: 100, tax_rate: 0.01,
        tax_amount: 1, amount_with_tax: 101 }],
    })
    await page.goto('/sales-customers')
    const rows = page.locator('.el-tab-pane:visible .el-table__row')
    const original = rows.filter({ hasText: tag + '-A' }).first()
    const linked = rows.filter({ hasText: tag }).filter({ hasNotText: tag + '-A' }).first()
    for (const row of [original, linked]) {
      await expect(row).toBeVisible()
      await expect(row.getByRole('button', { name: '编辑', exact: true })).toHaveCount(0)
      await expect(row.getByRole('button', { name: '删除', exact: true })).toBeVisible()
    }
    const dialog = page.getByRole('dialog', { name: '删除销售单？' })
    await original.getByRole('button', { name: '删除', exact: true }).click()
    await expect(dialog).toContainText('保留原单')
    await expect(dialog.getByRole('checkbox')).toHaveCount(0)
    const saved = page.waitForResponse(response => response.request().method() === 'POST' &&
      new URL(response.url()).pathname === '/api/sales/' + sale.sale_id + '/cancel')
    await dialog.getByRole('button', { name: '删除此单' }).click()
    const response = await saved
    expect(response.ok(), await response.text()).toBeTruthy()
    expect(new URL(response.url()).searchParams.has('cash_handling')).toBe(false)
    await expect(original).toContainText('已取消')
    await expect(original).toContainText('226.00')
    await expect(original.getByRole('button', { name: /编辑|恢复|删除/ })).toHaveCount(0)
    const history = await api.get('/api/sales/' + sale.sale_id)
    expect(history.ok(), await history.text()).toBeTruthy()
    const record = await history.json()
    expect(record.status).toBe('cancelled')
    expect(record.notes).toBe(tag + '-A')
    expect(record.items).toHaveLength(1)
    expect(Number(record.items[0].quantity)).toBe(1)
    expect(Number(record.items[0].gross_unit_price)).toBe(226)
  } finally {
    await api.dispose()
  }
})
