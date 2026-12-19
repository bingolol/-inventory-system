import { test, expect } from '@playwright/test'
import { createIsolatedApi } from '../support/isolated-api'
import { loadIsolatedRuntime } from '../support/isolated-runtime'

const runtime = loadIsolatedRuntime()
test.use({ viewport: { width: 1024, height: 768 }, colorScheme: 'dark' })

test('原期初保留时，查得到旧实数且重建请求永不发出', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '期初风险提示，只用新合成账本')
  try {
    const book = await api.post('/api/accounts', { data: { name: '合成期初确认账本', code: 'E2E-OPENING-REVIEW',
      type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city' } })
    expect(book.status(), await book.text()).toBe(200)
    const headers = { 'X-Account-ID': String((await book.json()).id) }
    const seeded = await api.post('/api/opening-balances', { headers, data: {
      date: '2026-01-01', cash_balance: 0, bank_balance: '100.00', accounts_receivable: 0, inventory_value: 0,
      fixed_assets_original: 0, accumulated_depreciation: 0, intangible_assets_original: 0, accumulated_amortization: 0,
      accounts_payable: 0, tax_payable: 0, long_term_borrowings: 0, paid_in_capital: '100.00', retained_earnings: 0, force: false,
    } })
    expect(seeded.status(), await seeded.text()).toBe(200)
    const old = await api.get('/api/opening-balances', { headers })
    expect(old.ok()).toBeTruthy()
    const snapshot = await old.json()
    const writes = []
    page.on('request', req => {
      if (req.method() !== 'GET' && new URL(req.url()).pathname.startsWith('/api/opening-balances')) {
        writes.push({ verb: req.method(), force: req.postDataJSON()?.force })
      }
    })
    await page.goto('/financial-reports?tab=opening-balance')
    await page.locator('.side-acct .el-select').click()
    await page.getByRole('option', { name: '合成期初确认账本', exact: true }).click()
    const opening = page.getByRole('tabpanel', { name: '期初余额', exact: true })
    const history = opening.getByRole('row').filter({ hasText: '2026-01-01' })
    await expect(history).toContainText('¥100.00')
    await history.getByRole('button', { name: '删除', exact: true }).click()
    const drop = page.locator('.decision-review-popper:visible')
    await expect(drop).toContainText('期初日期：2026-01-01')
    await expect(drop).toContainText('资产合计：¥100.00')
    await drop.getByRole('button', { name: '保留期初', exact: true }).click()
    await expect(drop).toHaveCount(0)
    expect(writes).toEqual([])
    await opening.getByPlaceholder('选择日期', { exact: true }).fill('2026-01-02')
    await opening.getByPlaceholder('选择日期', { exact: true }).press('Tab')
    for (const label of ['银行存款', '实收资本']) {
      const field = opening.locator('.ob-field').filter({ has: page.getByText(label, { exact: true }) }).getByRole('spinbutton')
      await field.fill('200')
      await field.press('Tab')
    }
    await expect(opening.locator('.ob-bar')).toContainText('资产负债平衡')
    await opening.getByRole('button', { name: '保存期初', exact: true }).click()
    const rebuild = page.getByRole('dialog', { name: '要重建该账本的期初吗？', exact: true })
    await expect(rebuild.locator('.el-message-box__message p')).toHaveCSS('white-space', 'pre-line')
    await expect(rebuild).toContainText('本次期初日期：2026-01-02')
    await expect(rebuild).toContainText('资产 ¥200.00')
    await expect(rebuild).toContainText('冲红旧期初凭证')
    await rebuild.getByRole('button', { name: '保留原期初', exact: true }).click()
    await expect(rebuild).toBeHidden()
    expect(writes).toEqual([{ verb: 'POST', force: false }])
    const saved = await api.get('/api/opening-balances', { headers })
    expect(saved.ok()).toBeTruthy()
    expect(await saved.json()).toEqual(snapshot)
  } finally {
    await api.dispose()
  }
})
