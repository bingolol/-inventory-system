import { test, expect } from '@playwright/test'
import path from 'node:path'
import { loadIsolatedRuntime } from '../support/isolated-runtime'
import { createIsolatedApi } from '../support/isolated-api'
import { ensureExpense } from '../support/fund-seed'

const runtime = loadIsolatedRuntime()
const proof = (page, name) => page.screenshot({
  path: path.join(runtime.output_dir, name + '.png'),
  animations: 'disabled',
  style: '.user-dropdown-trigger { visibility: hidden !important; }',
})
test.use({ viewport: { width: 1440, height: 900 } })

test('费用原单与实际付款在不同弹窗，查看或取消不提交', async ({ page }) => {
  await ensureExpense()
  const writes = []
  page.on('request', r => {
    if (r.method() !== 'GET' && /^\/api\/(expenses|payments)(\/|$)/.test(new URL(r.url()).pathname)) writes.push(r.url())
  })
  await page.goto('/expense-outlay')
  await page.getByRole('button', { name: '新增费用', exact: true }).click()
  const form = page.getByRole('dialog', { name: '新增费用' })
  await expect(form.getByText('先核对费用事实', { exact: true })).toBeVisible()
  await expect(form.getByText(/先登记费用和应付，不从银行扣款/)).toBeVisible()
  await form.getByRole('button', { name: '取消', exact: true }).click()

  await page.getByRole('button', { name: '付款', exact: true }).first().click()
  const payment = page.getByRole('dialog', { name: '费用付款' })
  await expect(payment.getByTestId('expense-payment-next')).toContainText('实付金额与付款日期')
  await expect(payment.getByRole('button', { name: '确认付款', exact: true })).toBeVisible()
  await proof(page, 'desktop-expense-payment')
  await payment.getByRole('button', { name: '取消', exact: true }).click()

  await page.getByRole('button', { name: '周期费用计划', exact: true }).click()
  await expect(page.getByRole('dialog', { name: '周期费用计划' }).getByText('费用计划与已发生费用分开')).toBeVisible()
  expect(writes).toEqual([])
})

test('红票先从蓝票开始，保存与正式红冲仍是不同动作', async ({ page }) => {
  await page.goto('/invoices')
  await page.getByRole('button', { name: '红字发票', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '红字发票录入' })
  await expect(dialog.getByTestId('red-invoice-next')).toContainText('开票错误')
  await expect(dialog.getByRole('button', { name: '保存红票', exact: true })).toBeVisible()
  await expect(dialog.getByRole('button', { name: '保存并红冲', exact: true })).toBeVisible()
  await proof(page, 'desktop-red-invoice')
})

test('资产入账提示单位与公司应付，暗色下检查弹窗操作区', async ({ page }) => {
  await page.emulateMedia({ colorScheme: 'dark' })
  await page.goto('/fixed-assets')
  await page.getByRole('button', { name: '新增资产', exact: false }).click()
  const dialog = page.getByRole('dialog', { name: '新增固定资产' })
  await expect(dialog.getByTestId('fixed-asset-next')).toContainText('不直接扣银行款')
  await expect(dialog.getByText('使用寿命（月）', { exact: true })).toBeVisible()
  await expect(dialog.getByRole('button', { name: '确认入账', exact: true })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(1440)
  await proof(page, 'desktop-asset-create-dark')
  await dialog.getByRole('button', { name: '取消', exact: true }).click()
  await expect(dialog).toBeHidden()
})

test('真实项目主档与成本台账空明细能区分，不把新增项目算作入账', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '桌面项目引导')
  const projectName = '虚构勘查服务项目'
  try {
    const response = await api.post('/api/projects', { data: { name: projectName, status: 'active' } })
    expect(response.ok()).toBeTruthy()
  } finally {
    await api.dispose()
  }
  await page.goto('/project-cost')
  await page.getByRole('button', { name: '新建项目', exact: false }).click()
  const add = page.getByRole('dialog', { name: '新建项目' })
  await expect(add.getByTestId('project-create-next')).toContainText('不等于归集成本')
  await add.getByRole('button', { name: '取消', exact: true }).click()
  await page.getByRole('row').filter({ hasText: projectName }).getByRole('button', { name: '成本台账' }).click()
  const ledger = page.getByRole('dialog', { name: `成本台账 - ${projectName}` })
  await expect(ledger.getByText('归集行明细', { exact: true })).toBeVisible()
  await expect(ledger.getByText('还没有归集成本', { exact: true })).toBeVisible()
  await proof(page, 'desktop-project-ledger')
})

test('银行账户先核对已有条目，账单导入与正式对账分开', async ({ page }) => {
  await page.goto('/bank-accounts')
  await page.getByRole('button', { name: '管理账户', exact: true }).click()
  const management = page.getByRole('dialog', { name: '管理银行账户' })
  await expect(management.getByTestId('bank-account-next')).toContainText('账户名称和尾号')
  const add = management.getByRole('button', { name: '+ 添加银行账户', exact: true })
  await add.focus()
  await page.keyboard.press('Enter')
  await expect(page.getByRole('dialog', { name: '新增银行账户' })).toBeVisible()
  await page.goto('/bank-reconcile')
  await page.getByRole('button', { name: '导入对账单', exact: true }).click()
  const importDialog = page.getByRole('dialog', { name: '导入银行对账单' })
  await expect(importDialog.getByTestId('bank-import-next')).toContainText('导入后再执行对账')
  await proof(page, 'desktop-bank-statement-import')
  await importDialog.getByRole('button', { name: '取消', exact: true }).click()
  await expect(page.getByRole('button', { name: '执行对账', exact: true })).toBeDisabled()
})

test('往来汇总沿用实查区间，切供应商查询，读取失败不会伪装无数据', async ({ page }) => {
  await page.goto('/finance/receivable/aging')
  const summary = page.getByRole('tabpanel', { name: '对账汇总' })
  await expect(summary.getByTestId('reconcile-applied-period')).toContainText(/已查询：\d{4}/)
  await summary.getByRole('button', { name: '明细', exact: true }).first().click()
  const detail = page.getByRole('dialog', { name: /对账明细/ })
  await expect(detail.getByText(/汇总期间：/)).toBeVisible()
  await expect(detail.getByText('期末欠款', { exact: true })).toBeVisible()
  await proof(page, 'desktop-partner-balance-detail')
  await detail.locator('.el-drawer__close-btn').click()
  const supplier = page.waitForResponse(r => new URL(r.url()).pathname === '/api/reconciliations'
    && new URL(r.url()).searchParams.get('party_type') === 'supplier' && r.status() === 200)
  await page.getByText('供应商', { exact: true }).click()
  await supplier
  await page.route('**/api/reconciliations?**', route => route.fulfill({ status: 503 }))
  await summary.getByTestId('filter-search').click()
  await expect(summary.getByRole('alert')).toContainText('对账汇总读取失败')
  await expect(summary.getByText('查询期间内没有往来明细。', { exact: true })).toHaveCount(0)
  await page.unroute('**/api/reconciliations?**')
  await summary.getByRole('button', { name: '重新加载', exact: true }).click()
  await expect(summary.getByTestId('reconcile-applied-period')).toBeVisible()
})
