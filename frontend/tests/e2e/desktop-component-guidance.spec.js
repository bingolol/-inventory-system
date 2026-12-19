import { test, expect } from '@playwright/test'
import path from 'node:path'
import { loadIsolatedRuntime } from '../support/isolated-runtime'

const runtime = loadIsolatedRuntime()
const title = (page) => page.locator('.app-bar-title')
const proof = (page, name) => page.screenshot({
  path: path.join(runtime.output_dir, name + '.png'),
  animations: 'disabled',
  style: '.user-dropdown-trigger { visibility: hidden !important; }',
})
test.use({ viewport: { width: 1440, height: 900 } })

test('财务总览的资产负债表入口直接打开相应页签，利润表显示已查询区间', async ({ page }) => {
  await page.goto('/financial-overview')
  await expect(title(page)).toHaveText('财务总览')
  await expect(page.locator('.fo-dates')).toContainText('资产负债截至')
  await proof(page, 'desktop-financial-overview')
  await page.getByRole('button', { name: /查看资产负债表/ }).first().click()
  await expect(page).toHaveURL(/tab=balance-sheet$/)
  await expect(page.getByRole('tab', { name: '资产负债表', exact: true })).toHaveAttribute('aria-selected', 'true')
  await page.getByRole('tab', { name: '利润表', exact: true }).click()
  await expect(page.locator('.is-hero-period')).toHaveText(/\d{4}.*\d{4}/)
  await expect(page.locator('.is-hero-value')).toBeVisible()
  await proof(page, 'desktop-income-statement')
  const revenue = page.getByRole('button', { name: '展开 营业收入 的组成项', exact: true })
  await revenue.click()
  await expect(revenue).toHaveAttribute('aria-expanded', 'true')
  const details = page.getByTestId('report-field-drill')
  await expect(details.getByText('净贡献金额', { exact: true })).toBeVisible()
  await expect(details.getByText('销售订单', { exact: true }).first()).toBeVisible()
  await details.getByText('凭证行（审计轨迹）', { exact: true }).click()
  await expect(details.locator('.rfd-list li').first()).toBeVisible()
  await proof(page, 'desktop-income-detail')
})

test('现金流量表显示已查询期间，报告失败不会冒充空；桌面不提供手工现金写入', async ({ page }) => {
  const cashWrites = []
  page.on('request', r => {
    if (r.method() !== 'GET' && new URL(r.url()).pathname.startsWith('/api/cash-flows/')) cashWrites.push(r.method())
  })
  await page.goto('/cash-flows')
  await expect(title(page)).toHaveText('现金流量表')
  await expect(page.getByTestId('cash-statement-period')).toContainText('统计期间')
  await expect(page.getByText('期末余额', { exact: true })).toBeVisible()
  await expect(page.getByText(/手工新增和冲红未开放/)).toBeVisible()
  await expect(page.getByRole('button', { name: '新增流水', exact: true })).toHaveCount(0)
  await proof(page, 'desktop-cash-flow')
  await page.route('**/api/cash-flows/statement?**', route => route.fulfill({ status: 503 }))
  await page.getByTestId('filter-search').click()
  await expect(page.getByTestId('cash-statement-state')).toContainText('现金流量表读取失败')
  await expect(page.getByTestId('cash-statement-period')).toHaveCount(0)
  await page.unroute('**/api/cash-flows/statement?**')
  await page.getByTestId('cash-statement-state').getByRole('button', { name: '重新加载' }).click()
  await expect(page.getByTestId('cash-statement-period')).toBeVisible()
  expect(cashWrites).toEqual([])
})

test('会计账簿按条件查询且可用键盘打开已有凭证，试算明确截止日', async ({ page }) => {
  await page.goto('/finance/books')
  await expect(title(page)).toHaveText('会计账簿')
  const open = page.getByRole('button', { name: /^查看凭证 \d/ }).first()
  await expect(open).toBeVisible()
  await open.focus()
  await page.keyboard.press('Enter')
  const drawer = page.getByRole('dialog', { name: /^凭证/ })
  await expect(drawer.getByText('科目名称', { exact: true })).toBeVisible()
  await expect(drawer.getByText('借方', { exact: true })).toBeVisible()
  await proof(page, 'desktop-journal-detail')
  await drawer.locator('.el-drawer__close-btn').click()
  await page.getByRole('tab', { name: '试算平衡表', exact: true }).click()
  await expect(page.locator('.tb-date')).toContainText('已查询截至')
  await expect(page.getByText('借方发生额', { exact: true })).toBeVisible()
  await proof(page, 'desktop-trial-balance')
})

test('采购先查询再展开，提交前提示和资金保存提示不改变实际动作', async ({ page }) => {
  await page.goto('/supply-chain')
  await expect(title(page)).toHaveText('采购入库')
  await expect(page.getByTestId('filter-bar')).toContainText('展开对应行')
  await page.locator('.el-table__expand-icon').first().click()
  await expect(page.getByText('小计', { exact: true }).first()).toBeVisible()
  await proof(page, 'desktop-purchase-list')
  await page.getByRole('button', { name: '新建无票采购', exact: true }).click()
  const purchase = page.getByRole('dialog', { name: '新建无票采购' })
  await expect(purchase.getByTestId('no-invoice-review')).toContainText('不是草稿')
  await expect(purchase.getByRole('button', { name: '提交', exact: true })).toBeVisible()
  await proof(page, 'desktop-no-invoice-purchase')
  await purchase.getByRole('button', { name: '关闭', exact: true }).click()

  await page.goto('/funds/transactions')
  await page.getByRole('button', { name: '新增收款', exact: false }).click()
  const receipt = page.getByRole('dialog', { name: '新增收款' })
  await expect(receipt.getByTestId('fund-save-review')).toContainText('未选银行账户')
  await expect(receipt.getByRole('button', { name: '保存', exact: true })).toHaveCount(1)
  await proof(page, 'desktop-fund-review')
  await receipt.getByRole('button', { name: '取消', exact: true }).click()
})

test('工作台能直达缺资料记录；补事实期间不提供正式入账', async ({ page }) => {
  await page.goto('/')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const headers = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Account-ID': String(runtime.account_id),
    'X-Operator': 'user', Authorization: `Bearer ${token}` }
  const upload = await page.request.post('/api/intakes/upload', { headers, multipart: {
    file: { name: '虚构下一步示例.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-1.4\n% synthetic guidance fixture\n%%EOF\n') },
  } })
  expect(upload.ok()).toBe(true)
  await page.reload()
  const next = page.getByTestId('workbench-next')
  await expect(next.getByRole('button', { name: '继续填写', exact: true })).toBeVisible()
  await expect(page.locator('.d-metrics')).not.toHaveAttribute('aria-busy', 'true')
  await expect(page.locator('.d > .el-loading-mask')).toBeHidden()
  await proof(page, 'desktop-workbench-next')
  await next.getByRole('button', { name: '继续填写', exact: true }).click()
  await expect(page).toHaveURL(/\/intake\?intake=\d+/)
  const drawer = page.getByRole('dialog', { name: '确认业务与入账' })
  await expect(drawer.getByTestId('intake-next-action')).toContainText('核对并保存事实')
  await expect(drawer.getByRole('button', { name: '查看入账预演', exact: true })).toBeDisabled()
  await expect(drawer.getByRole('button', { name: '确认执行入账', exact: true })).toBeDisabled()
  await proof(page, 'desktop-intake-guidance')
})

test('库存预警过滤可定位商品，390 窄屏入口继续可用', async ({ page }) => {
  await page.goto('/inventory-goods?tab=inventory')
  await expect(title(page)).toHaveText('库存商品')
  const panel = page.getByRole('tabpanel', { name: '库存明细' })
  await expect(panel.getByTestId('filter-bar')).toContainText('仅显示预警')
  await expect(panel.getByText('当前库存', { exact: true })).toBeVisible()
  await panel.locator('.el-switch__core').click()
  await expect(panel.getByRole('switch')).toHaveAttribute('aria-checked', 'true')
  await proof(page, 'desktop-stock-lookup')
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/supply-chain')
  await expect(title(page)).toHaveText('采购入库')
  await expect(page.getByRole('button', { name: '新建无票采购', exact: true })).toBeVisible()
  await expect(page.getByTestId('workbench-next')).toHaveCount(0)
})
