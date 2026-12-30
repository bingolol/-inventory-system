import { test, expect } from '@playwright/test'
import path from 'node:path'
import { loadIsolatedRuntime } from '../support/isolated-runtime'
import { createIsolatedApi } from '../support/isolated-api'
import { ensurePurchaseOrder } from '../support/business-seed'
import { formatMoney } from '../../src/utils/format'

const runtime = loadIsolatedRuntime()
test.use({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2 })
const shot = (locator, name) => locator.screenshot({ path: path.join(runtime.output_dir, name + '.png'), animations: 'disabled' })

test('高密度凭证明细按真实名称与日期定位，显示十余条同宽借贷分录', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '凭证密度实测')
  try {
    const book = await api.post('/api/accounts', {
      data: { name: '合成凭证密度账本', code: 'E2E-JOURNAL-DENSITY', type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city' },
    })
    expect(book.ok()).toBeTruthy()
    const ledger = (await book.json()).id
    const headers = { 'X-Account-ID': String(ledger) }
    const opening = await api.post('/api/opening-balances', { headers, data: {
      date: '2026-01-01', cash_balance: '0', bank_balance: '1234567.89', accounts_receivable: '328918.27',
      inventory_value: '0', fixed_assets_original: '328761.38', accumulated_depreciation: '19237.67',
      intangible_assets_original: '89500.25', accumulated_amortization: '6900.15',
      accounts_payable: '82321.27', tax_payable: '1989.50', long_term_borrowings: '116000.00',
      paid_in_capital: '1500000.00', retained_earnings: '255299.20', force: false,
    } })
    expect(opening.status(), await opening.text()).toBe(200)
    const listing = await api.get('/api/finance/journal/moves', { headers })
    expect(listing.ok()).toBeTruthy()
    const move = (await listing.json()).items.find(item => item.move_type === 'opening_balance')
    expect(move.name).toBeTruthy()
    const read = await api.get('/api/finance/journal/moves/' + move.id, { headers })
    expect(read.ok()).toBeTruthy()
    const raw = await read.json()
    expect(raw.lines.length).toBeGreaterThanOrEqual(10)
    const writes = []
    page.on('request', req => {
      if (req.method() !== 'GET' && new URL(req.url()).pathname.startsWith('/api/finance/journal/')) writes.push(req.method())
    })
    await page.goto('/finance/books')
    await page.locator('.side-acct .el-select').click()
    await page.getByRole('option', { name: '合成凭证密度账本', exact: true }).click()
    const entry = page.getByRole('button', { name: `查看凭证 ${move.id}`, exact: true })
    await expect(entry).toBeVisible()
    await expect(page.getByRole('row').filter({ has: entry })).toContainText(move.name)
    await entry.focus()
    await page.keyboard.press('Enter')
    const drawer = page.getByRole('dialog', { name: `凭证 ${move.id}`, exact: true })
    const overview = drawer.getByTestId('journal-detail-review')
    await expect(overview).toContainText(raw.name)
    await expect(overview).toContainText('账本：合成凭证密度账本')
    await expect(overview).toContainText('2026-01-01')
    await expect(overview).toContainText('已过账')
    await expect(overview).toContainText('¥' + formatMoney(raw.amount_total))
    const rows = drawer.locator('.jm-lines .el-table__body tr')
    await expect(rows).toHaveCount(raw.lines.length)
    for (const [i, line] of raw.lines.entries()) {
      const cells = rows.nth(i).getByRole('cell')
      await expect(cells.nth(0)).toHaveText(line.account_code)
      await expect(cells.nth(1)).toHaveText(line.account_name)
      await expect(cells.nth(2)).toHaveText(formatMoney(line.debit))
      await expect(cells.nth(3)).toHaveText(formatMoney(line.credit))
    }
    const footer = drawer.locator('.el-table__footer')
    await expect(footer).toContainText('合计')
    await expect(footer.getByText(formatMoney(raw.amount_total), { exact: true })).toHaveCount(2)
    for (const [width, height, scheme] of [[1440, 900, 'light'], [1024, 768, 'dark']]) {
      await page.setViewportSize({ width, height })
      await page.emulateMedia({ colorScheme: scheme, reducedMotion: 'reduce' })
      const details = drawer.locator('.el-drawer__body')
      const geometry = await details.evaluate(el => ({
        pageOver: el.scrollWidth - el.clientWidth,
        numericWhiteSpace: getComputedStyle(el.querySelector('.jm-amount')).whiteSpace,
        valuesWhiteSpace: getComputedStyle(el.querySelector('.el-table__body .jm-amount')).whiteSpace,
      }))
      expect(geometry).toEqual({ pageOver: 0, numericWhiteSpace: 'nowrap', valuesWhiteSpace: 'nowrap' })
      await expect(footer).toBeInViewport()
      await shot(drawer, `journal-dense-${width}-${scheme}`)
    }
    expect(writes).toEqual([])
  } finally {
    await api.dispose()
  }
})

test('采购付款核对金额、真实原单和长银行名称，选择后取消不登记', async ({ page }) => {
  await ensurePurchaseOrder()
  const api = await createIsolatedApi(runtime, '采购付款密度实测')
  const bankName = '合成经营微信商户款专用账户（门店与上门业务）'
  let order
  try {
    const purchase = await api.get('/api/purchases', { params: { status: 'completed', limit: 200 } })
    expect(purchase.ok()).toBeTruthy()
    order = (await purchase.json()).items.find(item => item.payment_status === 'unpaid')
    expect(order.order_no).toBeTruthy()
    const bank = await api.post('/api/bank-accounts', { data: { bank_name: bankName, account_number: 'E2E-DENSITY-BANK', balance: '0.00' } })
    expect(bank.status(), await bank.text()).toBe(200)
  } finally {
    await api.dispose()
  }
  const writes = []
  page.on('request', req => {
    if (req.method() !== 'GET' && new URL(req.url()).pathname.startsWith('/api/payments')) writes.push(req.method())
  })
  await page.goto('/funds/transactions')
  await page.locator('label.el-radio').filter({ hasText: /^付款$/ }).click()
  await expect(page.getByRole('radio', { name: '付款', exact: true })).toBeChecked()
  await page.getByRole('button', { name: '新增付款', exact: false }).click()
  const pay = page.getByRole('dialog', { name: '新增付款', exact: true })
  const summary = pay.getByTestId('fund-save-review')
  const field = label => pay.locator('.ff').filter({ has: page.getByText(label, { exact: true }) })
  await expect(summary).toContainText('未选关联单据')
  await expect(summary).toContainText('未选银行账户')
  const amount = (Math.min(80.25, Number(order.total_price) / 2)).toFixed(2)
  expect(Number(amount)).toBeGreaterThan(0)
  await field('付款金额').getByRole('textbox').fill(amount)
  await field('关联单据').locator('.el-select').click()
  await page.getByRole('option', { name: new RegExp(order.order_no) }).click()
  await field('银行账户').locator('.el-select').click()
  await page.getByRole('option', { name: bankName, exact: true }).click()
  await expect(summary.locator('.fund-review-facts div').filter({ hasText: '金额' })).toContainText('¥' + formatMoney(amount))
  await expect(summary.locator('.fund-review-facts div').filter({ hasText: '原单' })).toContainText(order.order_no)
  await expect(summary.locator('.fund-review-facts div').filter({ hasText: '银行账户' })).toContainText(bankName)
  await expect(summary).toContainText('银行账单请到「银行对账」核对')
  for (const [width, height, scheme] of [[1440, 900, 'light'], [1024, 768, 'dark']]) {
    await page.setViewportSize({ width, height })
    await page.emulateMedia({ colorScheme: scheme, reducedMotion: 'reduce' })
    await expect(pay.getByRole('button', { name: '保存', exact: true })).toBeInViewport()
    const footer = pay.locator('.el-dialog__footer')
    expect(await footer.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
    await shot(footer, `purchase-payment-closeup-${width}-${scheme}`)
  }
  await pay.getByRole('button', { name: '取消', exact: true }).click()
  await expect(pay).toBeHidden()
  expect(writes).toEqual([])
})

test('处置窗识别长资产名、编码、实际日期和处置后果，关闭不发出处置', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '固定资产处置阅读')
  const assetName = '合成门店维保检测设备（两台打印机工作站共用）'
  try {
    const create = await api.post('/api/fixed-assets', { data: {
      asset_code: 'E2E-FA-DENSITY', name: assetName, category: '办公设备', original_value: '18009.90', salvage_rate: '0.05',
      useful_life: 60, depreciation_method: '年限平均法', start_date: '2026-12-01', accumulated_depreciation: '0.00',
      status: '在用', tax_rate: '0.00', payment_method: 'company',
    } })
    expect(create.status(), await create.text()).toBe(200)
    const created = await create.json()
    const writes = []
    page.on('request', req => {
      if (req.method() !== 'GET' && new URL(req.url()).pathname.startsWith('/api/fixed-assets')) writes.push(req.method())
    })
    await page.goto('/fixed-assets')
    const row = page.getByRole('row').filter({ hasText: assetName })
    await row.getByRole('button', { name: '编辑', exact: true }).click()
    const edit = page.getByRole('dialog', { name: '编辑固定资产', exact: true })
    await expect(edit.getByPlaceholder('如 办公电脑')).toHaveValue(assetName)
    await expect(edit.getByTestId('fixed-asset-next')).toContainText('资产档案')
    await edit.getByRole('button', { name: '取消', exact: true }).click()
    await expect(edit).toBeHidden()
    await row.getByRole('button', { name: '处置', exact: true }).click()
    const dispose = page.getByRole('dialog', { name: '处置固定资产', exact: true })
    await expect(dispose.getByRole('heading', { name: '这项资产已经报废或出售了吗？' })).toBeVisible()
    await expect(dispose.getByText(assetName, { exact: true })).toBeVisible()
    await expect(dispose.getByText('E2E-FA-DENSITY', { exact: true })).toBeVisible()
    await expect(dispose.getByText('处置日期', { exact: true })).toBeVisible()
    await expect(dispose.getByText('实际到账金额', { exact: true })).toBeVisible()
    await expect(dispose.getByText('更新资产状态并生成处置凭证。', { exact: false })).toBeVisible()
    await expect(dispose.getByText('零价报废不生成银行收款；正价处置仅处理尚未登记的真实到账，不适用预计售价或待收款。不能借通用凭证冲红代替原资产操作。', { exact: true })).toBeVisible()
    await page.setViewportSize({ width: 1024, height: 768 })
    await page.emulateMedia({ colorScheme: 'dark', reducedMotion: 'reduce' })
    await expect(dispose.getByRole('button', { name: '确认处置', exact: true })).toBeInViewport()
    await shot(dispose.locator('.el-dialog'), 'asset-disposition-1024-dark')
    await dispose.getByRole('button', { name: '取消', exact: true }).click()
    await expect(dispose).toBeHidden()
    const before = await api.get('/api/fixed-assets')
    expect(before.ok()).toBeTruthy()
    expect((await before.json()).items.find(asset => asset.id === created.id)).toMatchObject({ name: assetName, status: '在用' })
    expect(writes).toEqual([])
  } finally {
    await api.dispose()
  }
})

test('从红票草稿回看真实原票，已冲与剩余额度不混淆，不发红冲请求', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '原发票和红票草稿阅读')
  try {
    const productList = await api.get('/api/products')
    expect(productList.ok()).toBeTruthy()
    const product = (await productList.json()).items.find(item => item.track_inventory)
    const supplier = '合成原票交易方（办公设备部和上门维修项目）'
    const partner = await api.post('/api/suppliers', { data: { name: supplier, confirm_duplicate_name: false } })
    expect(partner.status(), await partner.text()).toBe(200)
    const blueResponse = await api.post('/api/invoices/quick', { data: {
      invoice_no: 'E2E-DENSITY-ORIGINAL', direction: 'in', invoice_type: 'ordinary', is_red_invoice: false,
      amount_with_tax: '505.00', tax_amount: '5.00', tax_rate: '0.01', counterparty_name: supplier,
      seller_name: supplier, buyer_name: '隔离测试公司', issue_date: '2026-12-16', business_date: '2026-12-16',
      items: [{ product_id: product.id, quantity: 5, unit_price: '100.00', tax_rate: '0.01' }],
      purchase_order_action: 'auto_create', payment_method: 'company',
    } })
    expect(blueResponse.status(), await blueResponse.text()).toBe(200)
    const blueId = (await blueResponse.json()).data.id
    const original = await api.get('/api/invoices/' + blueId)
    expect(original.ok()).toBeTruthy()
    const blue = await original.json()
    const redResponse = await api.post('/api/invoices/quick', { data: {
      invoice_no: 'E2E-DENSITY-RED-DRAFT', direction: 'in', invoice_type: 'ordinary', is_red_invoice: true,
      amount_with_tax: '-101.00', tax_amount: '-1.00', tax_rate: null, counterparty_name: supplier,
      seller_name: supplier, buyer_name: '隔离测试公司', issue_date: '2026-12-17',
      related_original_invoice_id: blue.id, change_type: 'return', change_date: '2026-12-17',
      items: [{ product_id: product.id, quantity: 1, unit_price: '100.00', tax_rate: '0.01',
        amount_without_tax: '-100.00', tax_amount: '-1.00', amount_with_tax: '-101.00', original_invoice_item_id: blue.items[0].id }],
    } })
    expect(redResponse.status(), await redResponse.text()).toBe(200)
    const red = (await redResponse.json()).data
    expect(red.is_red_invoice).toBe(true)
    expect(red.booked_date ?? null).toBeNull()
    const writes = []
    page.on('request', req => {
      if (req.method() !== 'GET' && new URL(req.url()).pathname.startsWith('/api/invoices')) writes.push(req.method())
    })
    await page.setViewportSize({ width: 1024, height: 768 })
    await page.emulateMedia({ colorScheme: 'dark', reducedMotion: 'reduce' })
    await page.goto('/invoices')
    const setSize = page.locator('.pagination-bar .el-select')
    await setSize.click()
    await page.getByRole('option', { name: '50条/页', exact: true }).click()
    const row = page.getByRole('row').filter({ hasText: 'E2E-DENSITY-RED-DRAFT' })
    await expect(row).toBeVisible()
    await row.getByRole('button', { name: '原票', exact: true }).click()
    const invoice = page.getByRole('dialog', { name: '原发票详情' })
    await expect(invoice.getByRole('heading', { name: '原票还能冲多少？' })).toBeVisible()
    await expect(invoice.locator('.original-summary')).toContainText(blue.invoice_no)
    await expect(invoice.locator('.original-summary')).toContainText(supplier)
    await expect(invoice.locator('.original-summary')).toContainText('2026-12-16')
    await expect(invoice.locator('.original-amounts div').filter({ hasText: '已红冲' })).toContainText('¥0.00')
    await expect(invoice.locator('.original-amounts div').filter({ hasText: '剩余可冲' })).toContainText('¥505.00')
    await expect(invoice.getByText('另有 1 张红票草稿。草稿未入账，不计入已红冲金额。', { exact: true })).toBeVisible()
    const detail = invoice.locator('.original-lines tbody tr')
    await expect(detail).toHaveCount(1)
    await expect(detail.getByRole('cell').last()).toHaveText('505.00')
    await shot(invoice.locator('.el-dialog'), 'invoice-original-1024-dark')
    await invoice.locator('.el-dialog__headerbtn').click()
    const after = await api.get('/api/invoices/' + blue.id)
    expect(after.ok()).toBeTruthy()
    expect((await after.json()).remaining_with_tax).toEqual(blue.remaining_with_tax)
    expect(writes).toEqual([])
  } finally {
    await api.dispose()
  }
})

test('凭证读取失败时留在查看窗口可重试，不把旧数据当结果', async ({ page }) => {
  await page.goto('/finance/books')
  const entry = page.getByRole('button', { name: /^查看凭证 \d+/ }).first()
  await expect(entry).toBeVisible()
  const label = await entry.getAttribute('aria-label')
  const id = label.match(/\d+$/)[0]
  const url = '**/api/finance/journal/moves/' + id
  await page.route(url, route => route.fulfill({ status: 503, body: 'synthetic unavailable' }))
  await entry.click()
  const unavailable = page.getByRole('dialog', { name: '凭证详情', exact: true })
  await expect(unavailable).toContainText('未展示旧凭证，请重试')
  await expect(unavailable.getByTestId('journal-detail-review')).toHaveCount(0)
  await page.unroute(url)
  await unavailable.getByRole('button', { name: '重新加载', exact: true }).click()
  const loaded = page.getByRole('dialog', { name: '凭证 ' + id, exact: true })
  await expect(loaded.getByTestId('journal-detail-review')).toBeVisible()
  await expect(loaded.getByText('会计日期', { exact: true })).toBeVisible()
})
