import { test, expect } from '@playwright/test'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()

test('税务核对预填账面值，清空字段按未知处理并显示真实差异、口径和期间', async ({ page }) => {
  await page.goto('/period-end-tax')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const created = await page.request.post(`${runtime.backend_url}/api/accounts`, {
    headers: { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user', Authorization: `Bearer ${token}` },
    data: { name: '税务核对专用测试公司', code: 'TAX-CHECK-BROWSER', type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city' },
  })
  expect(created.status()).toBe(200)
  const { id: accountId, ledger_uid: ledgerUid } = await created.json()
  await page.reload()
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '税务核对专用测试公司', exact: true }).click()
  await page.getByRole('button', { name: '税务核对', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '税务核对', exact: true })
  await expect(dialog).toContainText('打开时会按系统账面值预填为建议')
  await expect(dialog.getByLabel('销售额', { exact: true })).toHaveValue('0.00')
  await dialog.getByLabel('期间', { exact: true }).fill('2026-09')
  await dialog.getByLabel('期间', { exact: true }).press('Tab')
  await dialog.getByLabel('销售额', { exact: true }).fill('0')
  await dialog.getByLabel('销项税额', { exact: true }).fill('12.34')
  await dialog.getByLabel('进项税额', { exact: true }).clear()
  await dialog.getByLabel('附加税计税依据', { exact: true }).fill('0')
  const responsePromise = page.waitForResponse(r => r.url().includes('/api/tax/check?'))
  await dialog.getByRole('button', { name: '核对', exact: true }).click()
  const response = await responsePromise
  expect(response.status()).toBe(200)
  expect(new URL(response.url()).searchParams.has('input_vat')).toBe(false)
  expect(new URL(response.url()).searchParams.get('vat_payable_l1')).toBe('0')
  const rows = dialog.getByTestId('tax-check-results').locator('tbody tr')
  await expect(rows).toHaveCount(8)
  await expect(rows.filter({ hasText: '销售额' })).toContainText('匹配')
  await expect(rows.filter({ hasText: '销项税额' })).toContainText('12.34')
  await expect(rows.filter({ hasText: '销项税额' })).toContainText('不匹配')
  await expect(rows.filter({ hasText: '进项税额' })).toContainText('未填写')
  await expect(dialog).toContainText('2026-07-01 至 2026-09-30')
  await expect(dialog).toContainText('不是累计所得税')
  await dialog.getByTestId('tax-check-results').scrollIntoViewIfNeeded()
  await page.screenshot({ path: `${runtime.output_dir}/tax-check-details.png`, fullPage: true, animations: 'disabled' })
  for (const name of ['销售额', '销项税额', '进项税额', '未交增值税余额', '所得税费用', '附加税计税依据', '税金及附加', '利润总额']) {
    await dialog.getByLabel(name, { exact: true }).fill('0')
  }
  await expect(dialog.getByTestId('tax-check-results')).toHaveCount(0)
  await dialog.getByRole('button', { name: '核对', exact: true }).click()
  await expect(dialog).toContainText('缺少会计账簿')
  const opening = await page.request.post(`${runtime.backend_url}/api/opening-balances`, {
    headers: { 'X-Instance-ID': runtime.identity.instance_id, 'X-Account-ID': String(accountId), 'X-Ledger-UID': ledgerUid, 'X-Operator': 'user', Authorization: `Bearer ${token}` },
    data: {
      date: '2026-01-01',
      cash_balance: 0, bank_balance: '1.00', accounts_receivable: 0, inventory_value: 0,
      fixed_assets_original: 0, accumulated_depreciation: 0,
      intangible_assets_original: 0, accumulated_amortization: 0,
      accounts_payable: 0, tax_payable: 0, long_term_borrowings: 0,
      paid_in_capital: '1.00', retained_earnings: 0, force: false,
    },
  })
  expect(opening.status()).toBe(200)
  await dialog.getByRole('button', { name: '核对', exact: true }).click()
  await expect(dialog.getByTestId('tax-check-results').locator('tbody tr').filter({ hasText: '匹配' })).toHaveCount(8)
  await expect(dialog).toContainText('所列金额全部匹配')
  await dialog.getByLabel('销售额', { exact: true }).fill('99999999999999.99')
  await dialog.getByRole('button', { name: '核对', exact: true }).click()
  await expect(dialog.getByTestId('tax-check-results').locator('tbody tr').filter({ hasText: '销售额' })).toContainText('99999999999999.99')
  await dialog.getByLabel('所得税费用', { exact: true }).fill('不是金额')
  await dialog.getByRole('button', { name: '核对', exact: true }).click()
  await expect(dialog.getByRole('alert')).toContainText('核对失败')
  await expect(dialog.getByRole('alert')).toContainText('所得税费用')
  await expect(dialog.getByTestId('tax-check-results')).toHaveCount(0)
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(dialog.getByRole('button', { name: '关闭', exact: true })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await page.screenshot({ path: `${runtime.output_dir}/tax-check-mobile.png`, fullPage: true, animations: 'disabled' })
})

test('核对过程中修改输入或切换账本，旧结果不会恢复', async ({ page }) => {
  await page.goto('/period-end-tax')
  await page.getByRole('button', { name: '税务核对', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '税务核对', exact: true })
  let release
  let ready
  const held = new Promise(resolve => { release = resolve })
  const fetched = new Promise(resolve => { ready = resolve })
  await page.route('**/api/tax/check?*', async route => {
    const response = await route.fetch()
    ready()
    await held
    await route.fulfill({ response })
  })
  await dialog.getByLabel('销售额', { exact: true }).fill('11')
  await dialog.getByRole('button', { name: '核对', exact: true }).click()
  await fetched
  await dialog.getByLabel('销售额', { exact: true }).fill('22')
  const returned = page.waitForResponse(r => r.url().includes('/api/tax/check?'))
  release()
  await returned
  await page.unroute('**/api/tax/check?*')
  await expect(dialog.getByTestId('tax-check-results')).toHaveCount(0)
  await dialog.getByRole('button', { name: '核对', exact: true }).click()
  await expect(dialog.getByTestId('tax-check-results')).toBeVisible()
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '隔离测试个人', exact: true }).click()
  await expect(page.getByRole('heading', { name: '流水账', exact: true })).toBeVisible()
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '隔离测试公司', exact: true }).click()
  await page.goto('/period-end-tax')
  await page.getByRole('button', { name: '税务核对', exact: true }).click()
  await expect(dialog.getByLabel('销售额', { exact: true })).not.toHaveValue('11')
  await expect(dialog.getByTestId('tax-check-results')).toHaveCount(0)
})
