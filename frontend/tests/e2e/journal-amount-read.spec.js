import { expect, test } from '@playwright/test'
import { createIsolatedApi } from '../support/isolated-api.js'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()

test('银行利息实际过账后，凭证列表和详情读取同一个非零金额', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '会计凭证只读金额')
  const accountName = '合成凭证金额验收账本'
  const path = '/api/finance/journal/moves'
  async function data(response) {
    expect(response.ok(), await response.text()).toBeTruthy()
    return response.json()
  }
  try {
    const account = await data(await api.post('/api/accounts', { data: {
      name: accountName, code: 'E2E-JOURNAL-AMOUNT', type: 'company',
      taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city',
    } }))
    const headers = { 'X-Account-ID': String(account.id) }
    await data(await api.post('/api/opening-balances', { headers, data: {
      date: '2026-01-01', cash_balance: '0', bank_balance: '100.00', accounts_receivable: '0',
      inventory_value: '0', fixed_assets_original: '0', accumulated_depreciation: '0',
      intangible_assets_original: '0', accumulated_amortization: '0', accounts_payable: '0',
      tax_payable: '0', long_term_borrowings: '0', paid_in_capital: '100.00', retained_earnings: '0', force: false,
    } }))
    const bank = await data(await api.post('/api/bank-accounts', { headers, data: {
      bank_name: '合成经营银行', account_number: 'E2E-JOURNAL-AMOUNT', balance: '0.00',
    } }))
    await data(await api.post('/api/bank/entry', { headers, data: {
      entry_type: 'interest_income', amount: '6.25', bank_account_id: bank.id,
      transaction_date: '2026-09-15', description: '合成银行利息',
    } }))
    const list = await data(await api.get(path, { headers, params: { move_type: 'bank_fee_entry' } }))
    expect(list.items).toHaveLength(1)
    const voucher = list.items[0]
    const detail = await data(await api.get(path + '/' + voucher.id, { headers }))
    expect(Number(detail.amount_total)).toBe(6.25)
    expect(Number(voucher.amount_total)).toBe(6.25)
    const writes = []
    page.on('request', request => {
      if (new URL(request.url()).pathname.startsWith(path) && request.method() !== 'GET') writes.push(request.method())
    })

    await page.goto('/finance/books?tab=journal')
    await page.locator('.side-acct .el-select').click()
    await page.getByRole('option', { name: accountName, exact: true }).click()
    const entry = page.getByRole('button', { name: `查看凭证 ${voucher.id}`, exact: true })
    const row = page.getByRole('row').filter({ has: entry })
    await expect(row.getByRole('cell', { name: '6.25', exact: true })).toBeVisible()
    await entry.click()
    const review = page.getByTestId('journal-detail-review')
    await expect(review).toContainText('¥6.25')
    await expect(review).toContainText(accountName)
    expect(writes).toEqual([])
  } finally {
    await api.dispose()
  }
})
