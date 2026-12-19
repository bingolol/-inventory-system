import { test, expect } from '@playwright/test'
import { loadIsolatedRuntime } from '../support/isolated-runtime'
import { createIsolatedApi } from '../support/isolated-api'

const runtime = loadIsolatedRuntime()
const period = '2026-03'
const browserPath = '/bank-reconcile?period=' + period

async function payload(response) {
  expect(response.ok(), await response.text()).toBeTruthy()
  return response.json()
}

test('银行对账页面分清未导入、已导入、已生成、读取失败，两本账不会混用', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '验收分支合成银行对账')
  try {
    async function company(code, name) {
      return payload(await api.post('/api/accounts', { data: {
        code, name, type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city',
      } }))
    }
    const companyA = await company('E2E-ACCEPT-REC-A', '合成对账样本甲')
    const companyB = await company('E2E-ACCEPT-REC-B', '合成对账样本乙')
    const headersA = { 'X-Account-ID': String(companyA.id) }
    const headersB = { 'X-Account-ID': String(companyB.id) }
    const open = await api.post('/api/opening-balances', { headers: headersA, data: {
      date: '2026-02-01', cash_balance: '0', bank_balance: '120.00', accounts_receivable: '0',
      inventory_value: '0', fixed_assets_original: '0', accumulated_depreciation: '0',
      intangible_assets_original: '0', accumulated_amortization: '0', accounts_payable: '0',
      tax_payable: '0', long_term_borrowings: '0', paid_in_capital: '120.00', retained_earnings: '0', force: false,
    } })
    expect(open.ok(), await open.text()).toBeTruthy()
    const priorBanks = await payload(await api.get('/api/bank-accounts', { headers: headersA }))
    const bank = priorBanks.items[0] || await payload(await api.post('/api/bank-accounts', { headers: headersA,
      data: { bank_name: '合成甲银行', account_number: 'ACCEPT-A', balance: '0.00' },
    }))
    const another = await payload(await api.post('/api/bank-accounts', { headers: headersA,
      data: { bank_name: '合成甲另一银行', account_number: 'ACCEPT-AA', balance: '0.00' },
    }))
    await payload(await api.post('/api/bank-accounts', { headers: headersB,
      data: { bank_name: '合成乙银行', account_number: 'ACCEPT-B', balance: '0.00' },
    }))
    const journal = () => payloadRequest('/api/finance/journal/moves', headersA)
    async function payloadRequest(path, headers, params) {
      return payload(await api.get(path, { headers, params }))
    }
    const journalBefore = await journal()
    const read = (headers, bankId) => payloadRequest('/api/bank/reconciliation', headers,
      { period, ...(bankId ? { bank_account_id: bankId } : {}) })
    await page.goto(browserPath)
    async function select(ledger) {
      const apart = page.locator('.side-acct .el-select')
      await apart.click()
      await page.getByRole('option', { name: ledger.name, exact: true }).click()
      await expect(page.locator('.side-acct')).toContainText(ledger.name)
    }
    await select(companyA)
    const run = page.getByRole('button', { name: '执行对账', exact: true })
    await expect(page.getByText('未导入', { exact: true })).toBeVisible()
    await expect(run).toBeDisabled()
    expect(await read(headersA, bank.id)).toMatchObject({ exists: false, statement_imported: false })

    await payload(await api.post('/api/bank/statement', { headers: headersA, data: {
      bank_account_id: bank.id, period_start: '2026-03-01', period_end: '2026-03-31',
      opening_balance: '120.00', closing_balance: '120.00', basis_source_type: 'system_query',
      basis_source_detail: '合成对账单：期初和期末均120元，当月无银行流水', basis_confirmed: true, lines: [],
    } }))
    await page.reload()
    await expect(page.getByText('已导入', { exact: true })).toBeVisible()
    await expect(page.getByText('调节表摘要', { exact: true })).toHaveCount(0)
    await expect(run).toBeEnabled()
    const imported = await read(headersA, bank.id)
    expect(imported).toMatchObject({ exists: false, statement_imported: true, bank_account_id: bank.id })
    expect(imported.statement_ids).toHaveLength(1)
    expect(await read(headersA, another.id)).toMatchObject({ exists: false, statement_imported: false, statement_ids: [] })
    expect(await read(headersB)).toMatchObject({ exists: false, statement_imported: false })
    const wrong = await api.get('/api/bank/reconciliation', { headers: headersB, params: { period, bank_account_id: bank.id } })
    expect(wrong.ok()).toBe(false)
    expect((await wrong.json()).error.code).toBe('BANK_ACCOUNT_NOT_FOUND')

    const writes = []
    page.on('request', request => {
      if (request.method() !== 'GET') {
        const pathname = new URL(request.url()).pathname
        if (pathname.startsWith('/api/bank/')) writes.push([request.method(), pathname])
      }
    })
    const generated = page.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname === '/api/bank/reconcile')
    await run.click()
    expect((await generated).ok()).toBe(true)
    await expect(page.getByText('调节表摘要', { exact: true })).toBeVisible()
    await expect(page.getByText('公司账面余额（总账银行存款）', { exact: true })).toBeVisible()
    await expect(page.getByText(/先看差异明细，再决定是否生成凭证或确认/)).toBeVisible()
    const saved = await read(headersA, bank.id)
    expect(saved).toMatchObject({ exists: true, statement_imported: true, book_balance_scope: 'ledger_bank_deposits' })
    expect(saved.statement_balance).toBe(120)

    await select(companyB)
    await expect(page.getByText('未导入', { exact: true })).toBeVisible()
    await expect(page.getByText('调节表摘要', { exact: true })).toHaveCount(0)
    await expect(run).toBeDisabled()
    await select(companyA)
    await expect(page.getByText('调节表摘要', { exact: true })).toBeVisible()

    const request = '**/api/bank/reconciliation?*'
    await page.route(request, route => route.abort())
    await page.reload()
    await expect(page.getByTestId('reconcile-load-error')).toBeVisible()
    await expect(page.getByText('未导入', { exact: true })).toHaveCount(0)
    await expect(page.getByText('调节表摘要', { exact: true })).toHaveCount(0)
    await expect(run).toBeDisabled()
    await page.unroute(request)
    await page.getByRole('button', { name: '重新读取', exact: true }).click()
    await expect(page.getByText('调节表摘要', { exact: true })).toBeVisible()
    expect(await read(headersA, bank.id)).toEqual(saved)
    expect(writes).toEqual([['POST', '/api/bank/reconcile']])
    expect((await journal()).total).toBe(journalBefore.total)
  } finally {
    await api.dispose()
  }
})
