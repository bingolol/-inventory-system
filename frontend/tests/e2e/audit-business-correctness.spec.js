import { test, expect } from '@playwright/test'
import { randomUUID } from 'node:crypto'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'
import { createIsolatedApi } from '../support/isolated-api.js'

const runtime = loadIsolatedRuntime()
const fundPage = '/funds/transactions'

async function payload(response) {
  expect(response.ok(), await response.text()).toBeTruthy()
  return response.json()
}

for (const reverseBeforeRetry of [false, true]) {
test(reverseBeforeRetry ? 'rechecking a reversed receipt does not post again'
  : 'two equal receipts are distinct; lost response checks the same original registration', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '同日分笔及回执重试，仅合成数据')
  const tag = randomUUID().slice(0, 8)
  try {
    const customer = await payload(await api.post('/api/customers', { data: { name: '分笔测试' + tag, confirm_duplicate_name: true } }))
    const product = await payload(await api.post('/api/products', { data: {
      name: '隔离服务' + tag, sku: 'service-' + tag, unit: '项', category: '服务',
      purchase_price: 0, sale_price: 200, initial_stock: 0, min_stock: 0, track_inventory: false,
    } }))
    const bank = await payload(await api.post('/api/bank-accounts', { data: {
      bank_name: '分笔测试行' + tag, account_number: tag, balance: 0,
    } }))
    const sale = await payload(await api.post('/api/sales/no-invoice', { data: {
      customer_id: customer.id ?? customer.entity_id, business_date: '2026-06-05', payment_status: 'unpaid',
      idempotency_key: tag, items: [{ product_id: product.id ?? product.entity_id, quantity: 1, gross_unit_price: '200.00' }],
    } }))
    const orderId = sale.data.sale_id
    const order = await payload(await api.get('/api/sales/' + orderId))

    await page.goto(fundPage)
    const dialog = page.getByRole('dialog', { name: '新增收款', exact: true })
    const field = label => dialog.locator('.ff').filter({ has: page.locator('.fl', { hasText: label }) }).first()
    const option = text => page.getByRole('option').filter({ hasText: text })
    const save = () => dialog.getByRole('button', { name: '保存', exact: true })
    // Hold the first real pending-order read to exercise the disabled control deterministically.
    let markFirstSalesRead, releaseFirstSalesRead
    const firstSalesRequested = new Promise(resolve => { markFirstSalesRead = resolve })
    const firstSalesAllowed = new Promise(resolve => { releaseFirstSalesRead = resolve })
    let firstSalesPending = true
    await page.route(url => url.pathname === '/api/sales' && url.searchParams.get('include_receivable') === 'true', async route => {
      if (route.request().method() === 'GET' && firstSalesPending) {
        firstSalesPending = false
        markFirstSalesRead()
        await firstSalesAllowed
      }
      await route.continue()
    })
    let firstOpen = true
    async function openReceipt() {
      await page.getByRole('button', { name: '新增收款', exact: true }).click()
      await field('收款金额').locator('input').fill('100')
      const saleSelect = field('关联单据').getByRole('combobox')
      if (firstOpen) {
        firstOpen = false
        try {
          await firstSalesRequested
          await expect(saleSelect).toBeDisabled()
        } finally {
          releaseFirstSalesRead()
        }
      }
      // The outer .el-select div is still clickable during loading; wait on the real combobox.
      await expect(saleSelect).toBeEnabled()
      await field('关联单据').locator('.el-select').click()
      await expect(saleSelect).toHaveAttribute('aria-expanded', 'true')
      await option(order.order_no).click()
      await field('银行账户').locator('.el-select').click()
      await option(bank.bank_name).click()
    }

    const seen = []
    let commitFirst
    const firstResponse = new Promise(resolve => { commitFirst = resolve })
    const receiptPath = url => url.pathname === '/api/receipts'
    await page.route(receiptPath, async route => {
      if (route.request().method() !== 'POST') return route.continue()
      seen.push(route.request().postDataJSON())
      const res = await route.fetch()
      if (seen.length === 1) {
        commitFirst(await payload(res))
        // The backend has actually committed; only this browser's response is lost.
        await route.abort('failed')
        return
      }
      await route.fulfill({ response: res })
    })

    await openReceipt()
    await save().click()
    const original = await firstResponse
    await expect(dialog.getByText('没有收到收款结果', { exact: false })).toBeVisible()
    await expect(field('收款金额').locator('input')).toBeDisabled()
    const check = dialog.getByRole('button', { name: '核对原次登记', exact: true })
    if (reverseBeforeRetry) {
      await payload(await api.post('/api/receipts/' + original.entity_id + '/reverse'))
      const retried = page.waitForResponse(res => receiptPath(new URL(res.url())) && res.request().method() === 'POST')
      await check.click()
      const rejected = await retried
      expect(rejected.status()).toBe(409)
      expect((await rejected.json()).error.data.status).toBe('reversed')
      await expect(dialog).toBeHidden()
      await expect(page.getByText(/原收款.*本次核对没有新增收款/)).toBeVisible()
      expect(seen).toEqual([seen[0], seen[0]])
      const bankRows = await payload(await api.get('/api/bank-transactions', { params: { bank_account_id: bank.id } }))
      expect(bankRows.total).toBe(2) // Only the initial receipt and its inverse.
      expect((await payload(await api.get('/api/sales/' + orderId))).payment_status).toBe('unpaid')
      return
    }
    await check.click()
    await expect(page.getByText('已返回原登记，未重复记账', { exact: true })).toBeVisible()
    await expect(dialog).toBeHidden()
    expect(seen[1]).toEqual(seen[0])
    expect(original.entity_id).toBeGreaterThan(0)

    await openReceipt()
    await save().click()
    await expect(dialog).toBeHidden()
    expect(seen).toHaveLength(3)
    expect(seen[2].idempotency_key).not.toBe(seen[0].idempotency_key)
    const savedBankRows = await payload(await api.get('/api/bank-transactions', { params: { bank_account_id: bank.id } }))
    expect(savedBankRows.total).toBe(2)
    expect((await payload(await api.get('/api/sales/' + orderId))).payment_status).toBe('paid')
  } finally {
    await api.dispose()
  }
})
}

test('historical cash pagination reads the next slice and does not post', async ({ page }) => {
  const seen = []
  const rows = Array.from({ length: 21 }, (_, index) => ({
    id: index + 1, transaction_date: '2026-06-22', type: 'inflow', amount: '1.00',
    description: '虚构历史流水 ' + (index + 1),
  }))
  await page.route(url => url.pathname === '/api/cash-flows/transactions', async route => {
    expect(route.request().method()).toBe('GET')
    const params = new URL(route.request().url()).searchParams
    seen.push(Number(params.get('page')))
    const size = Number(params.get('page_size'))
    const start = (seen.at(-1) - 1) * size
    await route.fulfill({ json: { items: rows.slice(start, start + size), total: rows.length } })
  })
  await page.goto('/cash-flows')
  const history = page.locator('.cash-history')
  await expect(history.getByText('虚构历史流水 1', { exact: true })).toBeVisible()
  await expect(history.getByText('虚构历史流水 21', { exact: true })).toHaveCount(0)
  await history.locator('button.btn-next').click()
  await expect(history.getByText('虚构历史流水 21', { exact: true })).toBeVisible()
  await expect(history.getByText('虚构历史流水 1', { exact: true })).toHaveCount(0)
  expect(seen).toContain(2)
})


test('intake shows products and suppliers beyond the API default page', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '收件匹配列表，只造虚构基础资料')
  const tag = randomUUID().slice(0, 8)
  try {
    for (let n = 0; n < 21; n++) {
      const name = tag + '-' + n
      await payload(await api.post('/api/products', { data: {
        name: '测试产品-' + name, sku: 'audit-product-' + name, unit: '件', category: '测试',
        purchase_price: 10, sale_price: 20, initial_stock: 0, min_stock: 0, track_inventory: true,
      } }))
      await payload(await api.post('/api/suppliers', { data: { name: '测试供应商-' + name, confirm_duplicate_name: true } }))
    }
    await page.goto('/intake')
    const filename = 'isolation-intake-' + tag + '.pdf'
    await page.locator('.intake-container input[type=file]').setInputFiles({
      name: filename, mimeType: 'application/pdf', buffer: Buffer.from('%PDF-testing-choices'),
    })
    const row = page.getByTestId('intake-table').locator('.el-table__body-wrapper .el-table__row').filter({ hasText: filename })
    await row.getByRole('button', { name: '业务确认' }).click()
    const drawer = page.getByRole('dialog', { name: '确认业务与入账' })
    await drawer.getByLabel('业务类型', { exact: true }).press('ArrowDown')
    await page.getByRole('option', { name: '购入材料或商品', exact: true }).click()
    const supplier = drawer.locator('#business-partner_id')
    await supplier.press('ArrowDown')
    await expect(page.getByRole('option', { name: '测试供应商-' + tag + '-20', exact: true })).toHaveCount(1)
    await page.getByRole('option', { name: '测试供应商-' + tag + '-20', exact: true }).click()
    const item = drawer.locator('#business-product-0')
    if (!await item.count()) await drawer.getByRole('button', { name: '添加产品明细', exact: true }).click()
    await item.press('ArrowDown')
    await expect(page.getByRole('option', { name: '测试产品-' + tag + '-20', exact: true })).toHaveCount(1)
  } finally {
    await api.dispose()
  }
})
