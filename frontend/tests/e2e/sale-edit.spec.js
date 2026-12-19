import { test, expect } from '@playwright/test'
import { createIsolatedApi } from '../support/isolated-api.js'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'

test('销售明细按含税成交价编辑，已关联发票只保存备注', async ({ page }) => {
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
    const invoice = await create('/api/invoices/quick', {
      invoice_no: tag, direction: 'out', invoice_type: 'ordinary', certification_status: 'n_a',
      is_red_invoice: false, amount_with_tax: 101, tax_amount: 1, tax_rate: 0.01,
      counterparty_name: tag, buyer_name: tag, seller_name: '隔离测试公司',
      issue_date: date, business_date: date, sale_order_action: 'auto_create',
      items: [{ product_id: product.id, quantity: 1, unit_price: 100, tax_rate: 0.01,
        tax_amount: 1, amount_with_tax: 101 }],
    })
    await page.goto('/sales-customers')
    const dialog = page.getByRole('dialog', { name: '编辑销售单' })
    async function edit(label) {
      await page.locator('.el-tab-pane:visible .el-table__row').filter({hasText: label})
        .first().getByRole('button', { name: '编辑' }).click()
      await expect(dialog).toBeVisible()
    }
    async function save(id) {
      const response = page.waitForResponse(r => r.request().method() === 'PUT' &&
        new URL(r.url()).pathname === '/api/sales/' + id)
      await dialog.getByRole('button', { name: '保存修改' }).click()
      const saved = await response
      expect(saved.ok(), await saved.text()).toBeTruthy()
      await expect(dialog).toBeHidden()
      return saved
    }
    await edit(tag + '-A')
    const guidance = dialog.getByTestId('order-form-next')
    await expect(guidance).toContainText('按含税成交价核对')
    await dialog.locator('.el-table .el-button--danger').click()
    await expect(guidance).toContainText('整单作废请回列表使用取消操作')
    await expect(guidance).not.toContainText('删空明细后保存将删除')
    await dialog.getByRole('button', { name: '取消', exact: true }).click()
    await expect(dialog).toBeHidden()
    await edit(tag + '-A')
    await expect(dialog.getByText('含税成交单价')).toBeVisible()
    await expect(dialog.getByText('锁定总额', { exact: false })).toHaveCount(0)
    const quantity = dialog.getByRole('spinbutton').first()
    await quantity.fill('5')
    await quantity.blur()
    await expect(dialog.locator('.total-amount')).toContainText(/1,?130.00/)
    const saved = await save(sale.sale_id)
    expect(Number((await saved.json()).data.total_price)).toBe(1130)
    const cancelled = await api.post('/api/sales/' + sale.sale_id + '/cancel')
    expect(cancelled.ok(), await cancelled.text()).toBeTruthy()
    await page.reload()
    await edit(tag + '-A')
    await expect(dialog.locator('.el-select').first().locator('input').first()).toBeDisabled()
    await dialog.getByRole('button', { name: '取消' }).click()
    await expect(dialog).toBeHidden()
    await page.locator('.el-tab-pane:visible .el-table__row').filter({hasText: tag})
      .filter({hasNotText: tag + '-A'}).first().getByRole('button', {name: '编辑'}).click()
    await expect(dialog.getByText(/已关联发票/)).toBeVisible()
    await expect(guidance).toContainText('本单明细按下方关联原因锁定')
    await expect(dialog.getByRole('spinbutton')).toHaveCount(0)
    await dialog.locator('textarea').fill('仅改备注')
    const notes = await save(invoice.related_order_id)
    expect(notes.request().postDataJSON()).toEqual({ notes: '仅改备注' })
  } finally {
    await api.dispose()
  }
})
