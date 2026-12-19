import { test, expect } from '@playwright/test'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()
const WARNING_TEXT = [
  '项目\t本年累计\t本期\t上期累计\t结果',
  '营业收入\t34011.03\t2123.89\t7128.72\t不相等',
  '税金及附加\t56.86\t9.66\t2.49\t不相等',
  '销售费用\t3,500.00\t0.00\t0.00\t不相等',
  '管理费用\t22670.17\t4391.88\t6848.90\t不相等',
  '财务费用\t143.83\t-4.34\t149.40\t不相等',
  '其中：利息费用\t-6.17\t-4.34\t0.00\t不相等',
  '营业外支出\t3.98\t0.00\t0.00\t不相等',
  '其中：税收滞纳金\t3.98\t0.00\t0.00\t不相等',
  '所得税费用\t381.81\t-113.67\t0.00\t不相等',
].join('\n')

test('照填清单、警告工作台和说明草稿可操作且不改账', async ({ page }) => {
  await page.goto('/')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const baseHeaders = {
    'X-Instance-ID': runtime.identity.instance_id,
    'X-Operator': 'user',
    Authorization: `Bearer ${token}`,
  }
  const created = await page.request.post(`${runtime.backend_url}/api/accounts`, {
    headers: baseHeaders,
    data: { name: '填报网页专用公司', code: `REPORT-FILL-${runtime.run_id}`, type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city' },
  })
  expect(created.status()).toBe(200)
  const accountId = (await created.json()).id
  const headers = { ...baseHeaders, 'X-Account-ID': String(accountId) }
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
  const expense = await page.request.post(`${runtime.backend_url}/api/expenses`, {
    headers,
    data: {
      category: '房租', functional_category: '管理费用', amount: '123.45', expense_date: '2026-09-01',
      payment_method: 'company', payment_status: 'unpaid',
    },
  })
  expect(expense.status()).toBe(200)
  const reportUrl = `${runtime.backend_url}/api/financial-reports/cwbb-xqykjzz`
  const reportParams = { report_type: 'quarterly', date: '2026-09-30' }
  const reportBefore = await page.request.get(reportUrl, { headers, params: reportParams })
  expect(reportBefore.status()).toBe(200)
  const fingerprint = (await reportBefore.json()).prepared_fingerprint

  await page.goto('/report-filling')
  await page.locator('.side-acct .el-select').click()
  await Promise.all([
    page.waitForResponse(response => response.url().includes('/api/report-fill-list')
      && response.request().method() === 'GET'),
    page.getByRole('option', { name: '填报网页专用公司', exact: true }).click(),
  ])
  const dateInput = page.getByPlaceholder('报表日期')
  await dateInput.fill('2026-09-30')
  await dateInput.press('Tab')
  await Promise.all([
    page.waitForResponse(response => response.url().includes('/api/report-fill-list')
      && response.request().method() === 'GET'),
    page.getByRole('button', { name: '查询', exact: true }).click(),
  ])

  const fillPanel = page.getByTestId('report-fill-list')
  await expect(fillPanel).toContainText('2026-07-01 至 2026-09-30')
  await expect(fillPanel).toContainText('利润表（会小企02表）')
  await expect(fillPanel).toContainText('管理费用')
  await expect(fillPanel).toContainText('123.45')

  await page.context().grantPermissions(['clipboard-read', 'clipboard-write'])
  await page.getByRole('button', { name: '复制清单', exact: true }).click()
  const clipboard = await page.evaluate(() => navigator.clipboard.readText())
  expect(clipboard.split(/\r?\n/)[0].trimEnd())
    .toBe('表名\t属期\t行次\t项目\t列名\t单位\t建议值\t来源\t旧值\t新值\t理由')
  expect(clipboard).toContain('管理费用')

  await page.getByRole('tab', { name: /警告工作台/ }).click()
  await page.getByRole('button', { name: '导入税务网页警告', exact: true }).click()
  await page.getByPlaceholder(/示例/).fill(WARNING_TEXT)
  await page.getByRole('button', { name: '解析预览', exact: true }).click()
  await expect(page.getByText('识别 9 条，未识别 0 条')).toBeVisible()
  await page.getByRole('button', { name: '确认导入', exact: true }).click()
  const workbench = page.getByTestId('report-warning-workbench')
  await expect(workbench).toContainText('营业收入')
  await expect(workbench).toContainText('共 9 条')

  await workbench.getByRole('button', { name: '记录决定', exact: true }).first().click()
  const decisionDialog = page.locator('.el-dialog').filter({ hasText: '记录警告处理决定' })
  await decisionDialog.locator('.el-radio-button').filter({ hasText: '需核实' }).click()
  await decisionDialog.getByPlaceholder('说明核对结果、依据或为什么暂不修改')
    .fill('页面提示需核对上期累计来源')
  await decisionDialog.getByRole('button', { name: '保存决定', exact: true }).click()
  await expect(workbench).toContainText('已决定')
  await expect(workbench).toContainText('需核实')

  await workbench.getByRole('button', { name: '生成说明', exact: true }).first().click()
  const draftDialog = page.locator('.el-dialog').filter({ hasText: '生成说明草稿' })
  await expect(draftDialog.locator('textarea'))
    .toHaveValue(/不在系统中修改本期发生额/)
  await draftDialog.getByRole('button', { name: '保存草稿', exact: true }).click()

  await page.getByRole('tab', { name: /说明草稿/ }).click()
  const explanationPanel = page.getByTestId('report-explanation-panel')
  await expect(explanationPanel).toContainText('草稿')
  await explanationPanel.getByRole('button', { name: '编辑', exact: true }).click()
  const draftEdit = page.getByRole('dialog', { name: '编辑说明草稿', exact: true })
  await expect(draftEdit.getByText('先核对说明引用的报告期间与依据', { exact: true })).toBeVisible()
  const body = draftEdit.locator('textarea')
  const originalBody = await body.inputValue()
  expect(originalBody).toContain('不在系统中修改本期发生额')
  await body.fill('只为验收临时输入，不保存')
  await draftEdit.getByRole('button', { name: '取消', exact: true }).click()
  await expect(draftEdit).toBeHidden()
  await explanationPanel.getByRole('button', { name: '编辑', exact: true }).click()
  await expect(draftEdit.locator('textarea')).toHaveValue(originalBody)
  await draftEdit.getByRole('button', { name: '取消', exact: true }).click()
  await explanationPanel.getByRole('button', { name: '确认', exact: true }).click()
  const confirmCopy = page.getByRole('dialog', { name: '确认说明草稿' })
  const explanationCopy = confirmCopy.locator('.el-message-box__message p')
  await expect(explanationCopy).toHaveCSS('white-space', 'pre-line')
  expect((await explanationCopy.textContent()).split('\n')).toContain('不会改变账务数字，也不会提交外部申报。')
  await confirmCopy.getByRole('button', { name: '确认', exact: true }).click()
  await expect(explanationPanel).toContainText('已确认')
  await explanationPanel.getByRole('button', { name: '归档', exact: true }).click()
  const archive = page.getByRole('dialog', { name: '归档说明草稿' })
  await expect(archive).toContainText('原记录仍保留，不会删除。')
  await archive.getByRole('button', { name: '取消', exact: true }).click()
  await expect(archive).toBeHidden()
  await expect(explanationPanel).toContainText('已确认')

  await page.getByRole('tab', { name: '照填清单', exact: true }).click()
  await page.getByRole('button', { name: '下钻', exact: true }).first().click()
  await expect(page.getByTestId('report-trace-drawer')).toContainText('规则依据')
  await page.keyboard.press('Escape')

  const reportAfter = await page.request.get(reportUrl, { headers, params: reportParams })
  expect(reportAfter.status()).toBe(200)
  expect((await reportAfter.json()).prepared_fingerprint).toBe(fingerprint)
  await page.screenshot({
    path: `${runtime.output_dir}/report-filling.png`, fullPage: true, animations: 'disabled',
  })
})
