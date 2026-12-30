import { test, expect } from '@playwright/test'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()

test('保存固定口径后账面变化，网页保留原版本并展示差额', async ({ page }) => {
  await page.goto('/financial-reports')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const baseHeaders = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user', Authorization: `Bearer ${token}` }
  const created = await page.request.post(`${runtime.backend_url}/api/accounts`, {
    headers: baseHeaders, data: { name: '版本网页专用公司', code: 'REPORT-VERSION-BROWSER', type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city' },
  })
  expect(created.status()).toBe(200)
  const { id: accountId, ledger_uid: ledgerUid } = await created.json()
  const headers = { ...baseHeaders, 'X-Account-ID': String(accountId), 'X-Ledger-UID': ledgerUid }
  const opening = await page.request.post(`${runtime.backend_url}/api/opening-balances`, {
    headers, data: {
      date: '2026-01-01',
      cash_balance: 0, bank_balance: '1.00', accounts_receivable: 0, inventory_value: 0,
      fixed_assets_original: 0, accumulated_depreciation: 0,
      intangible_assets_original: 0, accumulated_amortization: 0,
      accounts_payable: 0, tax_payable: 0, long_term_borrowings: 0,
      paid_in_capital: '1.00', retained_earnings: 0, force: false,
    },
  })
  expect(opening.status()).toBe(200)
  await page.reload()
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '版本网页专用公司', exact: true }).click()
  await page.getByRole('tab', { name: '小企业会计准则报表', exact: true }).click()
  const report = page.getByTestId('cwbb-report')
  await report.getByLabel('报表日期', { exact: true }).fill('2026-09-30')
  await report.getByLabel('报表日期', { exact: true }).press('Tab')
  const panel = page.getByTestId('report-versions')
  const save = panel.getByRole('button', { name: '保存本地版本', exact: true })
  await expect(save).toBeDisabled()
  await panel.getByLabel('本次报表口径说明').fill('按已确认业务保存，本地版本不代表外部报送')
  await save.click()
  const detail = page.getByTestId('report-version-detail')
  await expect(detail).toContainText('当前账面与保存快照一致')
  await expect(detail).toContainText('尚无外部报送或缴款证明')
  const savedVersions = await page.request.get(`${runtime.backend_url}/api/report-versions`, { headers })
  const id = (await savedVersions.json()).items[0].id
  const expense = await page.request.post(`${runtime.backend_url}/api/expenses`, {
    headers, data: { category: '房租', functional_category: '管理费用', amount: '123.45', expense_date: '2026-09-01', payment_method: 'company', payment_status: 'unpaid' },
  })
  expect(expense.status()).toBe(200)
  await panel.getByRole('button', { name: '刷新版本列表', exact: true }).click()
  await panel.locator('.el-select').click()
  await page.getByRole('option', { name: new RegExp(`版本${id}.*已过期`) }).click()
  await expect(detail).toContainText('已过期')
  await expect(detail).toContainText('123.45')
  await expect(detail).toContainText('管理费用')
  await page.screenshot({ path: `${runtime.output_dir}/report-version-stale.png`, fullPage: true, animations: 'disabled' })
  await save.click()
  await expect(panel.getByRole('alert')).toContainText('查看后报表已变化')
  const unchanged = await page.request.get(`${runtime.backend_url}/api/report-versions`, { headers })
  expect((await unchanged.json()).items).toHaveLength(1)
  await Promise.all([
    page.waitForResponse(response => response.url().includes('/api/financial-reports/cwbb-xqykjzz') && response.request().method() === 'GET'),
    report.getByRole('button', { name: '查询', exact: true }).click(),
  ])
  await expect(save).toBeEnabled()
  await save.click()
  await expect(detail).toContainText('当前账面与保存快照一致')
  const refreshed = await page.request.get(`${runtime.backend_url}/api/report-versions`, { headers })
  expect((await refreshed.json()).items).toHaveLength(2)
  const anotherExpense = await page.request.post(`${runtime.backend_url}/api/expenses`, {
    headers, data: { category: '水电', functional_category: '管理费用', amount: '1.00', expense_date: '2026-09-02', payment_method: 'company', payment_status: 'unpaid' },
  })
  expect(anotherExpense.status()).toBe(200)
  await Promise.all([
    page.waitForResponse(response => response.url().includes('/api/financial-reports/cwbb-xqykjzz') && response.request().method() === 'GET'),
    report.getByRole('button', { name: '查询', exact: true }).click(),
  ])
  await expect(detail).toHaveCount(0)
  await expect(save).toBeEnabled()
  await panel.locator('.el-select').click()
  await page.getByRole('option', { name: /已过期/ }).first().click()
  await expect(detail).toContainText('已过期')
})
