import { test, expect } from '@playwright/test'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()
// 固定到第一个属期：本期金额与上期累计都从年初起点算，避免打开页面当天的日期影响累计衔接。
const REPORT_DATE = '2026-01-31'
const ANCHOR = 'monthly:2026-01-01:2026-01-31'
const WAIVE_REASON = '上一年度未建立账簿，年初余额没有上年度年报可核对，本测试按豁免处理'

async function refreshPrecheck(page, headers, anchorKey) {
  const response = await page.request.post(`${runtime.backend_url}/api/report-precheck/refresh`, {
    headers, data: { anchor_key: anchorKey },
  })
  expect(response.status()).toBe(200)
  return response.json()
}

async function listWarnings(page, headers, anchorKey) {
  const response = await page.request.get(`${runtime.backend_url}/api/report-warnings`, {
    headers, params: { anchor_key: anchorKey },
  })
  expect(response.status()).toBe(200)
  return (await response.json()).items
}

async function decideWarning(page, headers, warning, decision, reason) {
  const response = await page.request.post(
    `${runtime.backend_url}/api/report-warnings/${warning.id}/decision`, {
      headers,
      data: {
        warning_id: warning.id,
        expected_revision: warning.decision_revision || 0,
        expected_fingerprint: warning.fingerprint,
        decision,
        reason,
      },
    })
  expect(response.status()).toBe(200)
  return response.json()
}

test('模板预检通过后被未处理警告阻断，记录豁免理由后导出，变更期间后须重新预检', async ({ page }) => {
  await page.goto('/financial-reports')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const requestHeaders = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user', Authorization: `Bearer ${token}` }
  const created = await page.request.post(`${runtime.backend_url}/api/accounts`, {
    headers: requestHeaders, data: { name: '报表模板专用测试公司', code: 'REPORT-TEMPLATE-BROWSER', type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city' },
  })
  expect(created.status()).toBe(200)
  const { id: accountId, ledger_uid: ledgerUid } = await created.json()
  const headers = { ...requestHeaders, 'X-Account-ID': String(accountId), 'X-Ledger-UID': ledgerUid }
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

  // 走既有预检刷新 API，把年初待确认写成 internal_check 警告；刷新只更新警告，不改账。
  const refreshed = await refreshPrecheck(page, headers, ANCHOR)
  const openingCheck = refreshed.checks.find(check => check.check_code === 'opening_balance_check')
  expect(openingCheck?.level).toBe('pending')
  expect(openingCheck.warning_id).toBeTruthy()
  const warnings = await listWarnings(page, headers, ANCHOR)
  const blocking = warnings.find(item => item.id === openingCheck.warning_id)
  expect(blocking.status).toBe('open')
  expect(blocking.category).toBe('pending_confirm')
  expect(blocking.source).toBe('internal_check')
  // 这个测试账户只应被年初待确认阻断；出现其他未处理警告说明场景已变，必须显式更新用例。
  expect(warnings.filter(item => item.status === 'open').map(item => item.check_code))
    .toEqual(['opening_balance_check'])

  await page.reload()
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '报表模板专用测试公司', exact: true }).click()
  await page.getByRole('tab', { name: '小企业会计准则报表', exact: true }).click()
  const report = page.getByTestId('cwbb-report')
  const exportButton = report.getByRole('button', { name: '导出已核对文件', exact: true })
  await expect(exportButton).toBeDisabled()
  const dateInput = report.getByLabel('报表日期', { exact: true })
  const reportLoaded = page.waitForResponse(response =>
    response.url().includes('/api/financial-reports/cwbb-xqykjzz')
      && response.url().includes(`date=${REPORT_DATE}`)
      && response.request().method() === 'GET')
  await dateInput.fill(REPORT_DATE)
  await dateInput.press('Tab')
  await reportLoaded

  const template = Buffer.from(execFileSync(process.env.INVENTORY_TEST_PYTHON || 'python', ['../tests/fixtures/report_xls_template.py'], { encoding: 'utf8' }).trim(), 'base64')
  await report.locator('input[type=file]').setInputFiles({ name: '自选税务模板.xls', mimeType: 'application/vnd.ms-excel', buffer: template })
  await report.getByRole('button', { name: '模板预检', exact: true }).click()
  // 模板结构可以识别，但警告未处理前导出门必须保持关闭。
  await expect(report).toContainText('模板结构已识别')
  await expect(report.getByTestId('template-preview')).toContainText('暂不能导出')
  await expect(report.getByTestId('template-gate-blockers')).toContainText('opening_balance_check')
  await expect(exportButton).toBeDisabled()

  // 记录“豁免 + 理由”后再预检；决定只写日志，不改账、不放宽门本身。
  const decided = await decideWarning(page, headers, blocking, 'waive', WAIVE_REASON)
  expect(decided.warning.status).toBe('waived')
  expect(decided.warning.decision.reason).toBe(WAIVE_REASON)

  await report.getByRole('button', { name: '模板预检', exact: true }).click()
  await expect(report.getByTestId('template-preview')).toContainText('当前报表预检通过，可以导出。')
  await expect(report.getByTestId('template-gate-blockers')).toHaveCount(0)
  await expect(exportButton).toBeEnabled()

  const pendingDownload = page.waitForEvent('download')
  await exportButton.click()
  const download = await pendingDownload
  const target = `${runtime.output_dir}/verified-report.xls`
  await download.saveAs(target)
  expect(fs.statSync(target).size).toBeGreaterThan(1000)
  await expect(page.getByText('文件已导出并回读核对，尚未报送')).toBeVisible()
  await expect(report).toContainText('导出不等于报送成功')

  await dateInput.fill('2026-02-28')
  await dateInput.press('Tab')
  await expect(exportButton).toBeDisabled()
  await expect(report.getByTestId('template-preview')).toHaveCount(0)
  await page.screenshot({ path: `${runtime.output_dir}/report-template.png`, fullPage: true, animations: 'disabled' })
})

test('历史存货缺少分类时显示待确认，模板结构通过也不能导出', async ({ page }) => {
  await page.goto('/financial-reports')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const requestHeaders = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user', Authorization: `Bearer ${token}` }
  const created = await page.request.post(`${runtime.backend_url}/api/accounts`, {
    headers: requestHeaders, data: { name: '报表待确认专用公司', code: 'REPORT-PENDING-BROWSER', type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city' },
  })
  expect(created.status()).toBe(200)
  const { id: accountId, ledger_uid: ledgerUid } = await created.json()
  const opening = await page.request.post(`${runtime.backend_url}/api/opening-balances`, {
    headers: { ...requestHeaders, 'X-Account-ID': String(accountId), 'X-Ledger-UID': ledgerUid },
    data: {
      date: '2026-01-01',
      cash_balance: 0, bank_balance: 0, accounts_receivable: 0, inventory_value: '113.00',
      fixed_assets_original: 0, accumulated_depreciation: 0,
      intangible_assets_original: 0, accumulated_amortization: 0,
      accounts_payable: 0, tax_payable: 0, long_term_borrowings: 0,
      paid_in_capital: '113.00', retained_earnings: 0, force: false,
    },
  })
  expect(opening.status()).toBe(200)
  await page.reload()
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '报表待确认专用公司', exact: true }).click()
  await page.getByRole('tab', { name: '小企业会计准则报表', exact: true }).click()
  const report = page.getByTestId('cwbb-report')
  await expect(report).toContainText('尚缺材料/商品分类依据')
  // 待确认标记在模板预览的表格里；页面默认落在表格视图，先切到模板预览再断言
  await report.getByText('模板预览', { exact: true }).click()
  await expect(report.locator('.tt-bs')).toContainText('待确认')
  const template = Buffer.from(execFileSync(process.env.INVENTORY_TEST_PYTHON || 'python', ['../tests/fixtures/report_xls_template.py'], { encoding: 'utf8' }).trim(), 'base64')
  await report.locator('input[type=file]').setInputFiles({ name: '待确认模板.xls', mimeType: 'application/vnd.ms-excel', buffer: template })
  await report.getByRole('button', { name: '模板预检', exact: true }).click()
  await expect(report.getByTestId('template-preview')).toContainText('暂不能导出')
  await expect(report.getByRole('button', { name: '导出已核对文件', exact: true })).toBeDisabled()
  await page.screenshot({ path: `${runtime.output_dir}/report-pending.png`, fullPage: true, animations: 'disabled' })
})
