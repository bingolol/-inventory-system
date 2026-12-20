import { expect, test } from '@playwright/test'
import path from 'node:path'
import { createIsolatedApi } from '../support/isolated-api.js'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()
const bankType = 'bank_fee_entry'
const bankLabel = '银行手续费／利息'
const accountName = '合成凭证类型验收账本'

test.use({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2 })

test('中文凭证类型可查询且与明细、深链一致，原始过滤值不变', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '凭证类型展示')
  async function read(response) {
    expect(response.ok(), await response.text()).toBeTruthy()
    return response.json()
  }
  try {
    const account = await read(await api.post('/api/accounts', { data: {
      name: accountName, code: 'E2E-JOURNAL-MOVE-TYPE', type: 'company',
      taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city',
    } }))
    const headers = { 'X-Account-ID': String(account.id) }
    await read(await api.post('/api/opening-balances', { headers, data: {
      date: '2026-01-01', cash_balance: '0', bank_balance: '100.00', accounts_receivable: '0',
      inventory_value: '0', fixed_assets_original: '0', accumulated_depreciation: '0',
      intangible_assets_original: '0', accumulated_amortization: '0', accounts_payable: '0',
      tax_payable: '0', long_term_borrowings: '0', paid_in_capital: '100.00', retained_earnings: '0', force: false,
    } }))
    const bank = await read(await api.post('/api/bank-accounts', { headers, data: {
      bank_name: '合成经营银行', account_number: 'JOURNAL-TYPE-ONLY', balance: '0.00',
    } }))
    await read(await api.post('/api/bank/entry', { headers, data: {
      entry_type: 'interest_income', amount: '6.25', bank_account_id: bank.id,
      transaction_date: '2026-09-15', description: '合成利息凭证',
    } }))
    const seed = await read(await api.get('/api/finance/journal/moves', { headers }))
    const voucher = seed.items.find(row => row.move_type === bankType)
    expect(voucher).toBeTruthy()
    expect(seed.items.some(row => row.move_type === 'opening_balance')).toBe(true)

    await page.goto('/finance/books?tab=journal')
    await page.locator('.side-acct .el-select').click()
    await page.getByRole('option', { name: accountName, exact: true }).click()
    const entry = page.getByRole('button', { name: `查看凭证 ${voucher.id}`, exact: true })
    const row = page.getByRole('row').filter({ has: entry })
    await expect(row.getByText(bankLabel, { exact: true })).toBeVisible()
    await expect(row.getByRole('cell', { name: '6.25', exact: true })).toBeVisible()
    await expect(row.getByText(bankType, { exact: true })).toHaveCount(0)
    await expect(page.getByRole('cell', { name: '期初余额', exact: true })).toBeVisible()

    await page.getByTestId('journal-type-filter').click()
    await expect(page.getByRole('option', { name: '库存盘亏转销', exact: true })).toBeVisible()
    await expect(page.getByRole('option', { name: '个人垫付还款', exact: true })).toBeVisible()
    const filtered = page.waitForResponse(r => {
      const url = new URL(r.url())
      return url.pathname === '/api/finance/journal/moves' && url.searchParams.get('move_type') === bankType
    })
    await page.getByRole('option', { name: bankLabel, exact: true }).click()
    const result = await read(await filtered)
    expect(result.items.map(item => item.move_type)).toEqual([bankType])
    await expect(page.getByRole('cell', { name: '期初余额', exact: true })).toHaveCount(0)
    await page.screenshot({ path: path.join(runtime.output_dir, '凭证类型-列表和筛选.png'), animations: 'disabled' })

    await entry.click()
    const detail = page.getByTestId('journal-detail-review')
    await expect(detail.getByText(bankLabel, { exact: true })).toBeVisible()
    await expect(detail).toContainText('¥6.25')
    await expect(detail).not.toContainText(bankType)
    await page.getByRole('dialog', { name: `凭证 ${voucher.id}`, exact: true }).screenshot({
      path: path.join(runtime.output_dir, '凭证类型-详情.png'), animations: 'disabled',
    })

    await page.setViewportSize({ width: 390, height: 844 })
    await page.goto(`/finance/books?tab=journal&move_id=${voucher.id}`)
    await expect(detail.getByText(bankLabel, { exact: true })).toBeVisible()
    await expect(detail).toContainText(accountName)
  } finally {
    await api.dispose()
  }
})
