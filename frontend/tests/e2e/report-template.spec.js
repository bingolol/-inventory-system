import { test, expect } from '@playwright/test'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()

test('选择税务模板、查看预检、下载回读已核对文件，变更期间后须重新预检', async ({ page }) => {
  await page.goto('/financial-reports')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const requestHeaders = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user', Authorization: `Bearer ${token}` }
  const created = await page.request.post(`${runtime.backend_url}/api/accounts`, {
    headers: requestHeaders, data: { name: '报表模板专用测试公司', code: 'REPORT-TEMPLATE-BROWSER', type: 'company' },
  })
  expect(created.status()).toBe(200)
  const accountId = (await created.json()).id
  const opening = await page.request.post(`${runtime.backend_url}/api/opening-balances`, {
    headers: { ...requestHeaders, 'X-Account-ID': String(accountId) },
    data: { date: '2026-01-01', bank_balance: '1.00', paid_in_capital: '1.00' },
  })
  expect(opening.status()).toBe(200)
  await page.reload()
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '报表模板专用测试公司', exact: true }).click()
  await page.getByRole('tab', { name: '小企业会计准则报表', exact: true }).click()
  const report = page.getByTestId('cwbb-report')
  const exportButton = report.getByRole('button', { name: '导出已核对文件', exact: true })
  await expect(exportButton).toBeDisabled()
  const template = Buffer.from(execFileSync(process.env.INVENTORY_TEST_PYTHON || 'python', ['../tests/fixtures/report_xls_template.py'], { encoding: 'utf8' }).trim(), 'base64')
  await report.locator('input[type=file]').setInputFiles({ name: '自选税务模板.xls', mimeType: 'application/vnd.ms-excel', buffer: template })
  await report.getByRole('button', { name: '模板预检', exact: true }).click()
  await expect(report).toContainText('模板结构已识别')
  await expect(exportButton).toBeEnabled()
  const pendingDownload = page.waitForEvent('download')
  await exportButton.click()
  const download = await pendingDownload
  const target = `${runtime.output_dir}/verified-report.xls`
  await download.saveAs(target)
  expect(fs.statSync(target).size).toBeGreaterThan(1000)
  await expect(report).toContainText('导出不等于报送成功')
  await report.getByLabel('报表日期', { exact: true }).fill('2026-09-30')
  await report.getByLabel('报表日期', { exact: true }).press('Tab')
  await expect(exportButton).toBeDisabled()
  await expect(report.getByTestId('template-preview')).toHaveCount(0)
  await page.screenshot({ path: `${runtime.output_dir}/report-template.png`, fullPage: true, animations: 'disabled' })
})

test('历史存货缺少分类时显示待确认，模板结构通过也不能导出', async ({ page }) => {
  await page.goto('/financial-reports')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const requestHeaders = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user', Authorization: `Bearer ${token}` }
  const created = await page.request.post(`${runtime.backend_url}/api/accounts`, {
    headers: requestHeaders, data: { name: '报表待确认专用公司', code: 'REPORT-PENDING-BROWSER', type: 'company' },
  })
  expect(created.status()).toBe(200)
  const accountId = (await created.json()).id
  const opening = await page.request.post(`${runtime.backend_url}/api/opening-balances`, {
    headers: { ...requestHeaders, 'X-Account-ID': String(accountId) },
    data: { date: '2026-01-01', inventory_value: '113.00', paid_in_capital: '113.00' },
  })
  expect(opening.status()).toBe(200)
  await page.reload()
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '报表待确认专用公司', exact: true }).click()
  await page.getByRole('tab', { name: '小企业会计准则报表', exact: true }).click()
  const report = page.getByTestId('cwbb-report')
  await expect(report).toContainText('尚缺材料/商品分类依据')
  await expect(report.locator('.tt-bs')).toContainText('待确认')
  const template = Buffer.from(execFileSync(process.env.INVENTORY_TEST_PYTHON || 'python', ['../tests/fixtures/report_xls_template.py'], { encoding: 'utf8' }).trim(), 'base64')
  await report.locator('input[type=file]').setInputFiles({ name: '待确认模板.xls', mimeType: 'application/vnd.ms-excel', buffer: template })
  await report.getByRole('button', { name: '模板预检', exact: true }).click()
  await expect(report.getByTestId('template-preview')).toContainText('暂不能导出')
  await expect(report.getByRole('button', { name: '导出已核对文件', exact: true })).toBeDisabled()
  await page.screenshot({ path: `${runtime.output_dir}/report-pending.png`, fullPage: true, animations: 'disabled' })
})
