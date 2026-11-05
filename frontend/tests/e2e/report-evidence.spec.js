import { test, expect } from '@playwright/test'
import { execFileSync } from 'node:child_process'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()
test('原件、人工核对、报送声明、回执与缴款分别关联固定版本', async ({ page }) => {
  await page.goto('/financial-reports')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const base = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user', Authorization: `Bearer ${token}` }
  const created = await page.request.post(`${runtime.backend_url}/api/accounts`, { headers: base,
    data: { name: '外部凭证网页测试公司', code: 'REPORT-EVIDENCE-BROWSER', type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city' } })
  expect(created.status()).toBe(200)
  const headers = { ...base, 'X-Account-ID': String((await created.json()).id) }
  expect((await page.request.post(`${runtime.backend_url}/api/opening-balances`, { headers,
    data: {
      date: '2026-01-01',
      cash_balance: 0, bank_balance: '100.00', accounts_receivable: 0, inventory_value: 0,
      fixed_assets_original: 0, accumulated_depreciation: 0,
      intangible_assets_original: 0, accumulated_amortization: 0,
      accounts_payable: 0, tax_payable: 0, long_term_borrowings: 0,
      paid_in_capital: '100.00', retained_earnings: 0, force: false,
    } })).status()).toBe(200)
  await page.reload()
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '外部凭证网页测试公司', exact: true }).click()
  await page.getByRole('tab', { name: '小企业会计准则报表', exact: true }).click()
  const report = page.getByTestId('cwbb-report')
  await report.getByText('季报', { exact: true }).click()
  await report.getByLabel('报表日期', { exact: true }).fill('2026-09-30')
  await report.getByLabel('报表日期', { exact: true }).press('Tab')
  await page.getByLabel('本次报表口径说明').fill('核对虚构资料，保存独立版本')
  await page.getByRole('button', { name: '保存本地版本', exact: true }).click()
  const panel = page.getByTestId('report-evidence')
  await expect(panel).toBeVisible()
  const pdf = Buffer.from(execFileSync(process.env.INVENTORY_TEST_PYTHON || 'python', ['-c',
    "import sys,base64; sys.path.insert(0,'..'); from tests.fixtures.invoice_text_pdf import make_pdf; print(base64.b64encode(make_pdf(['利润表','金额单位：万元','管理费用 14 0.012345 0.012345'])).decode())"], { encoding: 'utf8' }).trim(), 'base64')
  async function upload(kind, filename) {
    await panel.getByLabel('资料类型', { exact: true }).selectOption(kind)
    await panel.getByLabel('选择外部原件', { exact: true }).setInputFiles({ name: filename, mimeType: 'application/pdf', buffer: pdf })
    await panel.getByRole('button', { name: '保存原件', exact: true }).click()
    await expect(panel.getByTestId('evidence-review')).toBeVisible()
  }
  async function identity() {
    await panel.getByLabel('原件纳税人名称', { exact: true }).fill('外部凭证网页测试公司')
    await panel.getByLabel('原件所属期起', { exact: true }).fill('2026-07-01')
    await panel.getByLabel('原件所属期止', { exact: true }).fill('2026-09-30')
    await panel.getByLabel('核对说明', { exact: true }).fill('已逐项查看虚构原件')
  }
  await upload('historical_report', '虚构历史原件.pdf')
  await expect(panel).toContainText('仅有资料待核对')
  await panel.getByRole('button', { name: '保存核对记录', exact: true }).click()
  await expect(panel.getByRole('alert')).toContainText('原件纳税人名称')
  await panel.getByRole('button', { name: '采用候选到草稿', exact: true }).click()
  await identity()
  await panel.getByRole('button', { name: '保存核对记录', exact: true }).click()
  await expect(panel.getByTestId('history-comparisons')).toContainText('123.45')
  await panel.getByText('记录用户报送声明（尚无成功回执）', { exact: true }).click()
  await panel.getByLabel('声明报送日期', { exact: true }).fill('2026-10-23')
  await panel.getByLabel('声明说明', { exact: true }).fill('用户表示已提交，尚无回执')
  await panel.getByRole('button', { name: '记录报送声明', exact: true }).click()
  await expect(panel.getByTestId('financial-submission-state')).toContainText('用户声明已报送')
  await upload('submission_receipt', '虚构成功回执.pdf')
  await identity()
  await panel.getByLabel('凭证编号', { exact: true }).fill('BROWSER-ACCEPT-01')
  await panel.getByLabel('凭证实际日期', { exact: true }).fill('2026-10-23')
  await panel.getByLabel('凭证结果', { exact: true }).selectOption('success')
  await panel.getByLabel('回执报送事项', { exact: true }).selectOption('financial_report')
  await panel.getByRole('button', { name: '保存核对记录', exact: true }).click()
  await expect(panel.getByTestId('financial-submission-state')).toContainText('成功回执已核对')
  await expect(panel.getByTestId('payment-state')).toContainText('暂无凭证')
  await upload('payment_receipt', '虚构缴款凭证.pdf')
  await identity()
  await panel.getByLabel('凭证编号', { exact: true }).fill('BROWSER-PAY-01')
  await panel.getByLabel('凭证实际日期', { exact: true }).fill('2026-10-24')
  await panel.getByLabel('凭证结果', { exact: true }).selectOption('success')
  await panel.getByLabel('缴款税种', { exact: true }).selectOption('income_tax')
  await panel.getByLabel('凭证金额', { exact: true }).fill('375.42')
  await panel.getByLabel('凭证金额单位', { exact: true }).selectOption('元')
  await panel.getByRole('button', { name: '保存核对记录', exact: true }).click()
  await expect(panel.getByTestId('payment-state')).toContainText('已有缴款证明')
  await expect(panel).toContainText('375.42')
  // 浏览器隔离服务使用实际默认会话配置，覆盖自动刷新下的并发核对。
  const versionList = await (await page.request.get(`${runtime.backend_url}/api/report-versions`, { headers })).json()
  const fixed = versionList.items[0]
  const payment = fixed.evidence.find(item => item.kind === 'payment_receipt')
  const { identity_warning, ...reviewFacts } = payment.review
  const revisionBody = { ...reviewFacts, version_id: fixed.id, evidence_id: payment.id, expected_revision: payment.revision, note: '并发更正同一原件' }
  const concurrent = await Promise.all([1, 2].map(() => page.request.post(`${runtime.backend_url}/api/report-versions/evidence/review`, { headers, data: revisionBody })))
  expect(concurrent.map(response => response.status()).sort()).toEqual([200, 409])
  const rejected = concurrent.find(response => response.status() === 409)
  expect((await rejected.json()).error.code).toBe('REPORT_EVIDENCE_STALE')
  const template = Buffer.from(execFileSync(process.env.INVENTORY_TEST_PYTHON || 'python', ['../tests/fixtures/report_xls_template.py'], { encoding: 'utf8' }).trim(), 'base64')
  await panel.getByLabel('固定版本导出模板', { exact: true }).setInputFiles({ name: '自选税务模板.xls', buffer: template, mimeType: 'application/vnd.ms-excel' })
  await panel.getByRole('button', { name: '固定版本模板预检', exact: true }).click()
  const pending = page.waitForEvent('download')
  await panel.getByRole('button', { name: '导出并保存版本文件', exact: true }).click()
  await (await pending).saveAs(`${runtime.output_dir}/version-evidence-report.xls`)
  await expect(panel).toContainText('导出文件')
  await expect(panel.getByTestId('status-chain')).toBeVisible()
  await expect(panel.getByTestId('status-exported')).toContainText('已导出')
  await expect(panel.getByTestId('status-submitted')).toContainText('已申报')
  await expect(panel.getByTestId('status-receipt')).toContainText('成功回执已核对')
  await expect(panel.getByTestId('status-paid')).toContainText('已有缴款证明')
  await expect(panel.getByTestId('status-posted')).toContainText('待入账')
  await expect(panel.getByTestId('status-archived')).toContainText('未归档')
  await panel.getByText('记录归档（存储位置、日期、核对结果）', { exact: true }).click()
  await panel.getByLabel('归档存储位置', { exact: true }).fill('浏览器归档盘/2026/财务报表')
  await panel.getByLabel('归档日期', { exact: true }).fill('2026-10-25')
  await panel.getByLabel('归档核对结果', { exact: true }).selectOption('matched')
  await panel.getByRole('button', { name: '保存归档记录', exact: true }).click()
  await expect(panel.getByTestId('status-archived')).toContainText('已归档')
  await expect(panel.getByTestId('status-submitted')).toContainText('回执已确认')
  await panel.getByTestId('financial-submission-state').scrollIntoViewIfNeeded()
  await page.screenshot({ path: `${runtime.output_dir}/report-evidence-status.png`, animations: 'disabled' })
  await page.setViewportSize({ width: 390, height: 844 })
  await panel.getByTestId('financial-submission-state').scrollIntoViewIfNeeded()
  await page.screenshot({ path: `${runtime.output_dir}/report-evidence-mobile.png`, animations: 'disabled' })
  await page.screenshot({ path: `${runtime.output_dir}/report-evidence.png`, fullPage: true, animations: 'disabled' })
  await report.getByLabel('报表日期', { exact: true }).fill('2026-12-31')
  await report.getByLabel('报表日期', { exact: true }).press('Tab')
  await expect(panel).toHaveCount(0)
})
