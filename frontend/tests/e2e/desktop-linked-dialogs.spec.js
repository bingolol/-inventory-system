import { test, expect } from '@playwright/test'

test.use({ viewport: { width: 1440, height: 900 } })

test('两个实际库存入口逐行写清盘点前后，取消不发库存写请求', async ({ page }) => {
  const writes = []
  page.on('request', r => {
    const pathname = new URL(r.url()).pathname
    if (r.method() !== 'GET' && /\/api\/(products|inventory)/.test(pathname)) writes.push(pathname)
  })
  for (const [route, label, next, width] of [
    ['/inventory-goods?tab=inventory', '库存明细', 'stock-ledger-count-next', 1440],
    ['/supply-chain?tab=inventory', '库存', 'inventory-count-next', 1024],
  ]) {
    await page.setViewportSize({ width, height: 850 })
    await page.goto(route)
    const tab = page.getByRole('tabpanel', { name: label, exact: true })
    await tab.getByRole('button', { name: '盘点', exact: true }).first().click()
    const count = page.getByRole('dialog', { name: '库存盘点调整' })
    await expect(count.getByTestId(next)).toBeVisible()
    const confirm = count.getByRole('button', { name: '确认调整', exact: true })
    await expect(confirm).toBeDisabled()
    const quantity = count.getByRole('spinbutton').first()
    const before = Number(await quantity.inputValue())
    await quantity.fill(String(before + 1))
    await quantity.press('Tab')
    await count.locator('textarea').fill('合成库存盘点复核')
    await confirm.click()
    const popup = page.locator('.decision-review-popper:visible')
    const review = popup.locator('.el-popconfirm__main')
    await expect(review).toHaveCSS('white-space', 'pre-line')
    const lines = (await review.textContent()).split('\n')
    expect(lines).toContain('当前库存：' + before)
    expect(lines).toContain('盘点后的实数：' + (before + 1))
    await popup.getByRole('button', { name: '继续核对', exact: true }).click()
    await expect(popup).toBeHidden()
    await count.getByRole('button', { name: '取消', exact: true }).click()
    await expect(count).toBeHidden()
  }
  expect(writes).toEqual([])
})

test('采购内供应商和商品、伙伴管理客户是可进入的实际子页', async ({ page }) => {
  await page.goto('/supply-chain')
  await page.getByRole('tab', { name: '供应商', exact: true }).click()
  const suppliers = page.getByRole('tabpanel', { name: '供应商', exact: true })
  await expect(suppliers.getByRole('button', { name: '新增供应商' })).toBeVisible()
  await page.getByRole('tab', { name: '商品', exact: true }).click()
  const goods = page.getByRole('tabpanel', { name: '商品', exact: true })
  await expect(goods.getByText('编码精确查询适合核对同名商品', { exact: false })).toBeVisible()
  await page.goto('/partners')
  await page.getByRole('tab', { name: '客户', exact: true }).click()
  const customers = page.getByRole('tabpanel', { name: '客户', exact: true })
  await expect(customers.getByRole('button', { name: '新增客户' })).toBeVisible()
})

test('小企利润子表的金额明细与变化解释分别可打开', async ({ page }) => {
  await page.goto('/financial-reports?tab=cwbb-xqykjzz')
  const table = page.getByTestId('cwbb-report')
  await table.getByRole('tab', { name: '利润表（会小企02表）', exact: true }).click()
  await table.getByRole('tabpanel', { name: '利润表（会小企02表）', exact: true }).getByRole('button', { name: /^下钻/ }).first().click()
  const trace = page.getByTestId('report-trace-drawer')
  await trace.getByText(/^金额构成与解释（组成项/).click()
  await expect(trace.getByTestId('trace-unexplained')).toBeVisible()
  await trace.getByText(/^变化解释（/).click()
  await expect(trace.getByText('变化解释', { exact: false }).first()).toBeVisible()
})

test('密码维护仅打开当前账号，银行直录与原流水解释不同', async ({ page }) => {
  await page.goto('/')
  await page.locator('.user-dropdown-trigger').click()
  await page.getByRole('menuitem', { name: /修改密码/ }).click()
  const password = page.getByRole('dialog', { name: '修改密码', exact: true })
  await expect(password.getByText('这里只修改自己的登录密码', { exact: true })).toBeVisible()
  await expect(password.getByLabel('当前密码', { exact: true })).toBeVisible()
  await password.getByRole('button', { name: '取消', exact: true }).click()
  await page.goto('/bank-reconcile')
  await page.getByRole('button', { name: '银行手续费/利息', exact: true }).click()
  const entry = page.getByRole('dialog', { name: '银行手续费/利息直录', exact: true })
  await expect(entry.getByText('先查这笔手续费或利息有没有录过', { exact: true })).toBeVisible()
  await entry.getByRole('button', { name: '取消', exact: true }).click()
  await expect(entry).toBeHidden()
})

test('新建个人垫付与偿还入口分开，打开完整事实表单后取消无写入', async ({ page }) => {
  const writes = []
  page.on('request', req => {
    if (req.method() !== 'GET' && new URL(req.url()).pathname.startsWith('/api/personal-advances')) writes.push(req.method())
  })
  await page.goto('/personal-advances')
  await page.getByRole('button', { name: '新增垫付', exact: false }).click()
  const dialog = page.getByRole('dialog', { name: '新增个人垫付', exact: true })
  await expect(dialog.getByText(/这里只记个人先付的事实，不是公司已偿还/)).toBeVisible()
  await expect(dialog.getByText('垫付人', { exact: true })).toBeVisible()
  await expect(dialog.getByText('垫付日期', { exact: true })).toBeVisible()
  await expect(dialog.getByRole('button', { name: '保存垫付', exact: true })).toBeInViewport()
  await dialog.getByRole('button', { name: '取消', exact: true }).click()
  await expect(dialog).toBeHidden()
  expect(writes).toEqual([])
})
