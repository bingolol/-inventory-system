import { test, expect } from '@playwright/test'
import { randomUUID } from 'node:crypto'
import path from 'node:path'
import { loadIsolatedRuntime } from '../support/isolated-runtime'
import { createIsolatedApi } from '../support/isolated-api'
import { today } from '../../src/utils/date'

const runtime = loadIsolatedRuntime()
const syntheticImage = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAGUlEQVR4nGPU9V/MQApgIkn1qIZRDUNKAwCgeQE/6nEc4AAAAABJRU5ErkJggg==', 'base64')

async function openRowAction(page, row, name) {
  const direct = row.getByRole('button', { name, exact: true })
  if (await direct.count()) await direct.click()
  else {
    await row.getByRole('button', { name: '更多操作', exact: true }).click()
    await page.getByRole('menuitem', { name, exact: true }).click()
  }
}

async function read(response) {
  expect(response.ok(), await response.text()).toBeTruthy()
  return response.json()
}

test('发票图片真实加载，日期和取消认证各说明本地后果，取消不提交', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '合成发票的图片与确认')
  try {
    const invoiceNo = 'DESK-TRACE-' + randomUUID().slice(0, 8).toUpperCase()
    const date = today()
    const account = await read(await api.post('/api/accounts', { data: {
      code: 'DESK-INVOICE-REVIEW', name: '合成发票证据核对账本', type: 'company',
      taxpayer_type: 'general', urban_tax_rate_tier: 'city',
    } }))
    const headers = { 'X-Account-ID': String(account.id) }
    const productResult = await read(await api.post('/api/products', { headers, data: {
      name: '合成票据配件', sku: 'DESK-REVIEW', unit: '个', track_inventory: true,
      purchase_price: 100, sale_price: 113, min_stock: 0, initial_stock: 0,
    } }))
    const product = productResult.data || productResult
    await read(await api.post('/api/suppliers', { headers, data: { name: '合成影像供应商', confirm_duplicate_name: false } }))
    const image = await read(await api.post('/api/upload/image', { headers, multipart: {
      file: { name: 'synthetic-invoice-only.png', mimeType: 'image/png', buffer: syntheticImage },
      business_type: 'invoice', record_id: '0',
    } }))
    const invoice = (await read(await api.post('/api/invoices/quick', { headers, data: {
      invoice_no: invoiceNo, direction: 'in', invoice_type: 'special', is_red_invoice: false,
      amount_with_tax: '113.00', tax_amount: '13.00', tax_rate: '0.13', issue_date: date, business_date: date,
      seller_name: '合成影像供应商', buyer_name: account.name, counterparty_name: '合成影像供应商',
      items: [{ product_id: product.id, quantity: 1, unit_price: '100', tax_rate: '0.13' }],
      purchase_order_action: 'auto_create', payment_method: 'company', image_url: image.image_url,
    } }))).data
    const createdWithImage = await read(await api.get(`/api/invoices/${invoice.id}`, { headers }))
    expect(createdWithImage.image_url).toBe(image.image_url)
    // 正式桌面由后端同源提供 /uploads；Vite 隔离预览只代理 /api。
    // 先用不带令牌的请求核对实际图片响应，再仅把该合成附件原字节交给同一只读入口。
    const originalUrl = new URL(image.image_url, runtime.backend_url)
    expect(originalUrl.origin).toBe(new URL(runtime.backend_url).origin)
    expect(originalUrl.pathname).toMatch(/^\/uploads\/images\//)
    const actualImage = await page.request.get(originalUrl.href)
    expect(actualImage.status()).toBe(200)
    expect(actualImage.headers()['content-type']).toContain('image/png')
    expect(await actualImage.body()).toEqual(syntheticImage)
    await page.route(url => url.origin === new URL(runtime.frontend_url).origin && url.pathname === originalUrl.pathname,
      route => route.fulfill({ response: actualImage }))
    const writes = []
    page.on('request', req => {
      if (req.method() !== 'GET' && new URL(req.url()).pathname.startsWith('/api/invoices')) writes.push(req.method())
    })
    await page.goto('/invoices')
    await page.locator('.side-acct .el-select').click()
    await page.getByRole('option', { name: account.name, exact: true }).click()
    const row = page.getByRole('row').filter({ hasText: invoiceNo })
    await expect(row).toBeVisible()
    await openRowAction(page, row, '图片')
    const picture = page.getByRole('dialog', { name: '图片预览' })
    await expect(picture).toContainText(invoiceNo)
    await expect(picture).toContainText('这里只查看图片，不修改发票')
    await expect.poll(() => picture.locator('img').evaluate(el => el.naturalWidth)).toBe(16)
    await picture.locator('.el-dialog__headerbtn').click()
    await expect(picture).toBeHidden()

    await openRowAction(page, row, '认证')
    const certify = page.getByRole('dialog', { name: '记录这张票的认证日期' })
    const certifyCopy = certify.locator('.el-message-box__message label')
    await expect(certifyCopy).toHaveCSS('white-space', 'pre-line')
    expect((await certifyCopy.textContent()).split('\n')).toContain(`发票号码：${invoiceNo}`)
    await expect(certifyCopy).toContainText('不会替你在平台办理')
    await page.locator('.el-message-box:visible').screenshot({
      path: path.join(runtime.output_dir, 'invoice-certify-review.png'), animations: 'disabled',
    })
    await certify.getByRole('button', { name: '先核对日期' }).click()
    await expect(certify).toBeHidden()
    const unconfirmed = await read(await api.get(`/api/invoices/${invoice.id}`, { headers }))
    expect(unconfirmed.certification_status).not.toBe('certified')
    expect(writes).toEqual([])

    // 只预置下一场景的合成“已认证”状态；浏览器仍只点取消，不报送。
    await read(await api.post(`/api/invoices/${invoice.id}/certify`, { headers, data: { certification_date: date } }))
    await page.reload()
    await expect(row).toContainText('已认证')
    await openRowAction(page, row, '取消认证')
    const undo = page.getByRole('dialog', { name: '取消这张票的认证记录？' })
    await expect(undo).toContainText(invoiceNo)
    await expect(undo).toContainText('不撤销平台上的操作')
    await undo.getByRole('button', { name: '保留已认证' }).click()
    await expect(undo).toBeHidden()
    expect(writes).toEqual([])
    const unchanged = await read(await api.get(`/api/invoices/${invoice.id}`, { headers }))
    expect(unchanged.certification_status).toBe('certified')
    expect(unchanged.image_url).toBe(image.image_url)
  } finally {
    await api.dispose()
  }
})

test('费用重复提示只在真实409时出现，放弃重复写入保留原费用一条', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '合成费用防重确认')
  const date = today()
  const data = { category: '办公用品', functional_category: '管理费用', expense_date: date, amount: '37.28',
    description: '合成同一笔费用，点保留不重复记', payment_method: 'company', payment_status: 'unpaid' }
  try {
    await page.goto('/expense-outlay')
    await page.getByRole('button', { name: /新增费用/ }).click()
    const form = page.getByRole('dialog', { name: '新增费用', exact: true })
    const field = label => form.locator(`.ff:has(> .fl:text-is("${label}"))`)
    await field('日期').locator('input').fill(date)
    await field('日期').locator('input').press('Tab')
    await field('类别').locator('input').fill(data.category)
    await field('金额').locator('input').fill(data.amount)
    await field('描述').locator('textarea').fill(data.description)
    const created = await read(await api.post('/api/expenses', { data }))
    const sourceExpense = created.data || created
    const writes = []
    page.on('response', res => {
      if (res.request().method() === 'POST' && new URL(res.url()).pathname === '/api/expenses') writes.push(res.status())
    })
    await form.getByRole('button', { name: '保存', exact: true }).click()
    const duplicate = page.getByRole('dialog', { name: '疑似重复费用', exact: true })
    const information = duplicate.locator('.el-message-box__message p')
    await expect(information).toHaveCSS('white-space', 'pre-line')
    const lines = (await information.textContent()).split('\n')
    expect(lines).toContain(`已有费用编号：${sourceExpense.id}`)
    expect(lines.join(' ')).toContain('¥37.28')
    await expect(duplicate).toContainText('暂不新增会保留当前输入')
    await page.locator('.el-message-box:visible').screenshot({
      path: path.join(runtime.output_dir, 'expense-duplicate-review.png'), animations: 'disabled',
    })
    await duplicate.getByRole('button', { name: '暂不新增' }).click()
    await expect(duplicate).toBeHidden()
    await expect(form.getByRole('button', { name: '保存', exact: true })).toBeEnabled()
    expect(await page.locator('.el-message--error:visible').count()).toBe(0)
    await expect(field('金额').locator('input')).toHaveValue(data.amount)
    expect(writes).toEqual([409])
    const listing = await read(await api.get('/api/expenses', { params: { page: 1, page_size: 100 } }))
    const matches = listing.items.filter(item => item.description === data.description)
    expect(matches.map(item => item.id)).toEqual([sourceExpense.id])
  } finally {
    await api.dispose()
  }
})
