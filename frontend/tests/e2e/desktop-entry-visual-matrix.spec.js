import { test, expect } from '@playwright/test'
import { loadIsolatedRuntime } from '../support/isolated-runtime'

const runtime = loadIsolatedRuntime()
const companyPages = [
  ['/', '工作台', '.workbench-next'],
  ['/intake', '收件箱', '[data-testid="intake-table"]'],
  ['/supply-chain', '采购入库', '[role="tab"][aria-selected="true"]'],
  ['/sales-customers', '销售开单', '[role="tab"][aria-selected="true"]'],
  ['/expense-outlay', '费用管理', '[data-testid="filter-bar"]'],
  ['/invoices', '发票录入', '.invoices-container'],
  ['/fixed-assets', '固定资产', '.fixed-assets-tab'],
  ['/project-cost', '项目成本', '[data-testid="filter-bar"]'],
  ['/funds/transactions', '资金流水', '.el-table'],
  ['/personal-advances', '个人垫付', '[data-testid="filter-bar"]'],
  ['/bank-accounts', '银行账户', '.tbl, .bt'],
  ['/bank-reconcile', '银行对账', '.flow-guidance'],
  ['/inventory-goods', '库存商品', '[role="tab"][aria-selected="true"]'],
  ['/partners', '伙伴管理', '[role="tab"][aria-selected="true"]'],
  ['/finance/receivable/aging', '往来管理', '[role="tab"][aria-selected="true"]'],
  ['/financial-overview', '财务总览', '.fo-dates'],
  ['/financial-reports', '资产负债表/利润表', '[role="tab"][aria-selected="true"]'],
  ['/cash-flows', '现金流量表', '[data-testid="cash-statement-period"]'],
  ['/finance/books', '会计账簿', '[role="tab"][aria-selected="true"]'],
  ['/report-filling', '报表填报', '[role="tab"][aria-selected="true"]'],
  ['/period-end-tax', '月结与办税', '[data-testid="tax-stages-next"]'],
  ['/tax-payment-register', '缴款登记', '[data-testid="tax-payment-differences"]'],
  ['/accounting-guide', '学财会', '.ag-info-bar'],
  ['/admin', '管理维护', '[data-testid="admin-page"]'],
]

const viewportModes = [
  { width: 1440, height: 900, colorScheme: 'light' },
  { width: 1440, height: 900, colorScheme: 'dark' },
  { width: 1024, height: 768, colorScheme: 'dark' },
]
async function expectShellBoundary(page, path) {
  const boundaries = await page.locator('.app-body').evaluate(el => ({
    viewportOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    pageOverflow: el.scrollWidth - el.clientWidth,
  }))
  expect.soft(boundaries.viewportOverflow, path).toBeLessThanOrEqual(1)
  expect.soft(boundaries.pageOverflow, path).toBeLessThanOrEqual(1)
}

for (const mode of viewportModes) {
  test(`全桌面公司入口可加载且内部滚动不撑网页：${mode.width} ${mode.colorScheme}`, async ({ page }) => {
    test.setTimeout(100000)
    await page.setViewportSize({ width: mode.width, height: mode.height })
    await page.emulateMedia({ colorScheme: mode.colorScheme, reducedMotion: 'reduce' })
    for (const [path, title, selector] of companyPages) {
      await page.goto(path)
      await expect.soft(page.locator('.app-bar-title'), path).toHaveText(title, { timeout: 5000 })
      await expect.soft(page.locator('.app-body').locator(selector).filter({ visible: true }).first(), path).toBeVisible({ timeout: 5000 })
      await expectShellBoundary(page, path)
    }
  })
}

test('个人入口和未登录入口的桌面和窄屏窗口均可用', async ({ page, browser }) => {
  await page.addInitScript(([account, instance]) => {
    localStorage.setItem('currentAccountId', String(account))
    localStorage.setItem('currentAccountInstanceId', instance)
  }, [runtime.personal_account_id, runtime.identity.instance_id])
  for (const width of [1440, 1024, 390]) {
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/personal')
    await expect(page.getByRole('button', { name: '记一笔', exact: true })).toBeVisible()
    await expectShellBoundary(page, '/personal')
    if (width < 500) {
      await page.getByRole('button', { name: '折叠菜单', exact: true }).click()
      await expect(page.getByRole('button', { name: '展开菜单', exact: true })).toBeVisible()
      await expectShellBoundary(page, '/personal（折叠菜单）')
      const footer = page.locator('.personal-summary')
      const pagination = footer.locator('.el-pagination')
      await pagination.scrollIntoViewIfNeeded()
      const rects = await footer.evaluate(el => ({
        right: el.getBoundingClientRect().right,
        paginationRight: el.querySelector('.el-pagination').getBoundingClientRect().right,
      }))
      expect(rects.paginationRight).toBeLessThanOrEqual(rects.right)
      await page.getByRole('button', { name: '记一笔', exact: true }).click()
      const dialog = page.getByRole('dialog', { name: '记一笔', exact: true })
      await expect(dialog.getByRole('button', { name: '取消', exact: true })).toBeVisible()
      await dialog.getByRole('button', { name: '取消', exact: true }).click()
      await expect(dialog).toBeHidden()
    }
  }
  const context = await browser.newContext({ storageState: { cookies: [], origins: [] }, colorScheme: 'light' })
  try {
    const signIn = await context.newPage()
    for (const width of [1440, 1024, 390]) {
      await signIn.setViewportSize({ width, height: 900 })
      await signIn.goto(runtime.frontend_url + '/login')
      await expect(signIn.getByPlaceholder('用户名')).toBeVisible()
      await expect(signIn.getByRole('button', { name: '登 录' })).toBeVisible()
      expect(await signIn.evaluate(() => document.documentElement.scrollWidth)).toBe(width)
    }
  } finally {
    await context.close()
  }
})
