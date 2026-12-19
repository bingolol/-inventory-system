import { test, expect } from '@playwright/test'
import path from 'node:path'
import { loadIsolatedRuntime } from '../support/isolated-runtime'
import { createIsolatedApi } from '../support/isolated-api'
import { today } from '../../src/utils/date'

const runtime = loadIsolatedRuntime()
const proof = (page, name) => page.screenshot({
  path: path.join(runtime.output_dir, name + '.png'),
  animations: 'disabled',
  style: '.user-dropdown-trigger { visibility: hidden !important; }',
})
test.use({ viewport: { width: 1440, height: 900 } })

test('销售开单分清原票和实际收款；客户子页是独立资料，不是欠款登记', async ({ page }) => {
  await page.goto('/sales-customers')
  const salePanel = page.getByRole('tabpanel', { name: '销售', exact: true })
  await salePanel.getByRole('button', { name: '新建销售', exact: true }).click()
  const sale = page.getByRole('dialog', { name: '新建销售单' })
  await expect(sale.getByTestId('order-form-next')).toContainText('不是登记实际收款')
  await expect(sale.getByText('发票号码', { exact: true })).toBeVisible()
  await sale.locator('.el-dialog__headerbtn').click()
  await page.getByRole('tab', { name: '客户', exact: true }).click()
  await page.getByRole('tabpanel', { name: '客户' }).getByRole('button', { name: '新增客户' }).click()
  const customer = page.getByRole('dialog', { name: '新增客户' })
  await expect(customer.getByTestId('partner-master-next')).toContainText('不会录订单')
  await proof(page, 'desktop-sales-customer-master')
})

test('采购内库存盘点填盘点后数量，没原因和差异不执行', async ({ page }) => {
  await page.goto('/supply-chain')
  await page.getByRole('tab', { name: '库存', exact: true }).click()
  await page.getByRole('tabpanel', { name: '库存', exact: true }).getByRole('button', { name: '盘点', exact: true }).first().click()
  const count = page.getByRole('dialog', { name: '库存盘点调整' })
  await expect(count.getByTestId('inventory-count-next')).toContainText('不是增加或减少几件')
  await expect(count.getByRole('button', { name: '确认调整', exact: true })).toBeDisabled()
  await proof(page, 'desktop-stock-count')
})

test('商品目录与伙伴入口的供应商资料都有真实独立表单', async ({ page }) => {
  await page.goto('/inventory-goods')
  await page.getByRole('tab', { name: '商品目录', exact: true }).click()
  await page.getByRole('tabpanel', { name: '商品目录' }).getByRole('button', { name: '新增商品' }).click()
  const product = page.getByRole('dialog', { name: '新增商品' })
  await expect(product.getByTestId('product-master-next')).toContainText('要纠正现存数量')
  await product.getByRole('button', { name: '取消', exact: true }).click()
  await page.goto('/partners')
  await page.getByRole('tab', { name: '供应商', exact: true }).click()
  await page.getByRole('tabpanel', { name: '供应商' }).getByRole('button', { name: '新增供应商' }).click()
  const supplier = page.getByRole('dialog', { name: '新增供应商' })
  await expect(supplier.getByTestId('partner-master-next')).toContainText('同名对象')
  await expect(supplier.getByRole('button', { name: '保存', exact: true })).toBeVisible()
})

test('垫付偿还不会引导改记现金，原单历史可区分读取失败和确实没有记录', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '桌面个人垫付引导')
  const advancer = '虚构垫付人引导'
  try {
    const response = await api.post('/api/personal-advances', {
      data: { advancer_name: advancer, amount: '123.00', advance_date: today(), debit_account_code: '6601', description: '合成垫付预置' },
    })
    expect(response.ok()).toBeTruthy()
  } finally {
    await api.dispose()
  }
  const writes = []
  page.on('request', r => {
    if (r.method() !== 'GET' && new URL(r.url()).pathname.startsWith('/api/personal-advances')) writes.push(r.url())
  })
  await page.goto('/personal-advances')
  const row = page.getByRole('row').filter({ hasText: advancer })
  await row.getByRole('button', { name: '偿还', exact: true }).click()
  const repayment = page.getByRole('dialog', { name: /^偿还垫付单/ })
  await expect(repayment.getByText('选择本账本实际出款银行', { exact: true })).toBeVisible()
  await expect(repayment.getByTestId('advance-repay-next')).toContainText('现金或出款账户尚不明确就先停')
  await expect(repayment.getByText('选择银行账户（留空=现金）', { exact: true })).toHaveCount(0)
  await proof(page, 'desktop-advance-repay')
  await repayment.getByRole('button', { name: '取消', exact: true }).click()

  await page.route('**/api/personal-advances/*/repayments', route => route.fulfill({ status: 503 }))
  await row.getByRole('button', { name: '偿还记录', exact: true }).click()
  const history = page.getByRole('dialog', { name: /^偿还记录/ })
  await expect(history.getByRole('alert')).toContainText('不代表这张单没有偿还过')
  await page.unroute('**/api/personal-advances/*/repayments')
  await history.getByRole('button', { name: '重新加载', exact: true }).click()
  await expect(history.getByRole('status')).toContainText('这张垫付单还没有偿还记录')
  expect(writes).toEqual([])
})

test('报表子页显示实查截至、期初范围和税务模板下钻，未经预检不能导出', async ({ page }) => {
  await page.goto('/financial-reports?tab=balance-sheet')
  await expect(page.locator('.bs-title-date')).toContainText(/截至 \d{4}/)
  const assets = page.getByRole('button', { name: '展开 应收账款 的组成项', exact: true })
  await assets.click()
  await expect(page.getByTestId('report-field-drill').getByText('单据号', { exact: true })).toBeVisible()
  await page.getByRole('tab', { name: '期初余额', exact: true }).click()
  await expect(page.getByTestId('opening-balance-next')).toContainText('不是登记新收款')
  await page.getByRole('tab', { name: '小企业会计准则报表', exact: true }).click()
  const reports = page.getByTestId('cwbb-report')
  await expect(reports.getByText(/所属期：/)).toBeVisible()
  await expect(reports.getByRole('button', { name: '导出已核对文件', exact: true })).toBeDisabled()
  await reports.getByRole('tab', { name: '现金流量表（会小企03表）', exact: true }).click()
  const current = reports.getByRole('tabpanel', { name: '现金流量表（会小企03表）', exact: true })
  await current.getByRole('button', { name: /下钻/ }).first().click()
  const trace = page.getByTestId('report-trace-drawer')
  await expect(trace.getByText('先核对金额来源和差额，再决定是否留说明')).toBeVisible()
  await proof(page, 'desktop-statement-source')
})

test('报表填报四个子页各自可点，重查失败不会拿上期结果冒充本期', async ({ page }) => {
  await page.goto('/report-filling')
  await expect(page.getByTestId('filling-applied-period')).toContainText(/当前结果期间：\d{4}/)
  for (const caption of ['照填清单', '警告工作台', '说明草稿', '预检']) {
    const tab = page.getByRole('tab', { name: new RegExp(`^${caption}`) })
    await tab.click()
    await expect(tab).toHaveAttribute('aria-selected', 'true')
  }
  await expect(page.getByRole('button', { name: '刷新预检' })).toBeVisible()
  await proof(page, 'desktop-filing-precheck')
  await page.route('**/api/financial-reports/cwbb-xqykjzz?**', route => route.fulfill({ status: 503 }))
  await page.getByRole('button', { name: '查询', exact: true }).click()
  await expect(page.getByTestId('filling-applied-period')).toHaveCount(0)
  await expect(page.getByRole('tab', { name: '照填清单' })).toHaveCount(0)
  await expect(page.locator('.filling-error')).toBeVisible()
  await page.unroute('**/api/financial-reports/cwbb-xqykjzz?**')
  await page.getByRole('button', { name: '查询', exact: true }).click()
  await expect(page.getByTestId('filling-applied-period')).toBeVisible()
})
