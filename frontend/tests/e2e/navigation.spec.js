import { test, expect } from '@playwright/test'
import { companyMenu, flattenMenuEntries } from '../../src/composables/menuConfig'

// 侧栏与页内二级导航遍历：验收浏览器渲染层与菜单单一来源（menuConfig.js）一致。
// 结构定案本身由 menuConfig.test.js 锁定，这里不再手工抄写菜单清单。
const SECTION_TITLES = companyMenu.map(item => item.title)
const INTAKE_TITLE = flattenMenuEntries(companyMenu).find(e => e.badge)?.title
// 二级导航样本取有 children 的一级节点；/financial-reports 所属 section（报表与办税）条目最多，顺序断言最强。
const SAMPLE_SECTION = companyMenu.find(s => s.children?.some(c => c.path === '/financial-reports'))

test.describe('侧栏导航', () => {
  test('公司账本侧栏按定案一级入口与顺序展示', async ({ page }) => {
    await page.goto('/')
    const itemTitles = (await page.locator('.si .si-txt').allTextContents()).map(t => t.trim())
    expect(itemTitles).toEqual(SECTION_TITLES)
  })

  test('一级入口带真实图标，侧栏无方块退化符', async ({ page }) => {
    await page.goto('/')
    const icons = page.locator('.side-nav .si-ic svg')
    await expect(icons.first()).toBeVisible()
    expect(await icons.count()).toBe(SECTION_TITLES.length)
    await expect(page.locator('.side-nav')).not.toContainText('◻')
    await expect(page.locator('.side-nav')).not.toContainText('◉')
  })

  test('二级页页内导航与当前 section 的 children 一致（样本 /financial-reports）', async ({ page }) => {
    await page.goto('/financial-reports')
    const sectionNav = page.locator('[data-testid="section-nav"]')
    await expect(sectionNav).toBeVisible()
    const itemTitles = (await sectionNav.locator('.sn-item').allTextContents()).map(t => t.trim())
    expect(itemTitles).toEqual(SAMPLE_SECTION.children.map(c => c.title))
    await expect(sectionNav.locator('.sn-item.active')).toHaveText(
      SAMPLE_SECTION.children.find(c => c.path === '/financial-reports').title)
  })

  test('叶子入口（工作台、收件箱）不渲染页内二级导航', async ({ page }) => {
    await page.goto('/')
    await expect(page.locator('[data-testid="section-nav"]')).toHaveCount(0)
    await page.goto('/intake')
    await expect(page.locator('[data-testid="section-nav"]')).toHaveCount(0)
  })

  for (const section of companyMenu) {
    test(`点击「${section.title}」进入入口默认页，入口点亮`, async ({ page }) => {
      await page.goto('/')
      await page.locator('.si', { hasText: section.title }).first().click()
      await expect(page.locator('.si.active .si-txt')).toHaveText(section.title)
      const firstChild = section.children?.[0]
      if (firstChild) {
        // 有 children 的一级入口落到落地页，由落地页 replace 到首个二级页
        await expect(page).toHaveURL(new RegExp(firstChild.path + '$'))
        await expect(page.locator('.app-bar-title')).toHaveText(firstChild.title)
        const sectionNav = page.locator('[data-testid="section-nav"]')
        await expect(sectionNav).toBeVisible()
        await expect(sectionNav.locator('.sn-item')).toHaveCount(section.children.length)
        await expect(sectionNav.locator('.sn-item.active')).toHaveText(firstChild.title)
      } else {
        await expect(page.locator('.app-bar-title')).toHaveText(section.title)
        await expect(page.locator('[data-testid="section-nav"]')).toHaveCount(0)
      }
    })
  }

  test('子页面保持一级入口高亮，页内导航点亮当前页', async ({ page }) => {
    await page.goto('/finance/books?tab=trial')
    await expect(page.locator('.si.active .si-txt')).toHaveText('报表与办税')
    await expect(page.locator('[data-testid="section-nav"] .sn-item.active')).toHaveText('会计账簿')
  })

  // GT-D09：每个页面统一带 .page-title（页面结构审计判据）；/knowledge-rules 是旧地址，落在 /admin 管理维护页。
  const PAGE_TITLE_ROUTES = [
    ['/', '工作台'],
    ['/cash-flows', '现金流量表'],
    ['/knowledge-rules', '管理维护'],
    ['/financial-overview', '财务总览'],
    ['/bank-accounts', '银行账户'],
    ['/bank-reconcile', '银行对账'],
    ['/accounting-guide', '会计规则指引'],
    ['/admin', '管理维护']
  ]
  for (const [route, title] of PAGE_TITLE_ROUTES) {
    test(`页面 ${route} 有统一 .page-title`, async ({ page }) => {
      await page.goto(route)
      const pageTitle = page.locator('.page-title').first()
      await expect(pageTitle).toBeVisible()
      await expect(pageTitle).toHaveText(title)
    })
  }

  test('个人账本页可达且页内标题为菜单名', async ({ page }) => {
    await page.goto('/personal')
    await expect(page.locator('.app-bar-title')).toHaveText('流水账')
  })

  test('折叠：变窄、隐藏文字、有悬停提示，刷新后保持', async ({ page }) => {
    await page.goto('/')
    await page.locator('.side-toggle').click()
    await expect(page.locator('.side')).toHaveClass(/collapsed/)
    await expect(page.locator('.side .si-txt').first()).toBeHidden()
    await expect(page.locator('.side.collapsed .si').first()).toHaveAttribute('title', /.+/)
    await page.reload()
    await expect(page.locator('.side')).toHaveClass(/collapsed/)
    await page.locator('.side-toggle').click()
    await expect(page.locator('.side')).not.toHaveClass(/collapsed/)
  })

  test('有待整理资料时徽标显示数字，折叠态显示圆点且提示带数量', async ({ page }) => {
    await page.goto('/')
    // 用接口直接造一条待整理资料（与收件箱页面上传等价的数据来源）
    const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
    const instanceId = await page.evaluate(() => JSON.parse(localStorage.getItem('inventory_connection_identity') || '{}').instance_id)
    const accountId = await page.evaluate(() => localStorage.getItem('currentAccountId'))
    const upload = await page.request.post('/api/intakes/upload', {
      headers: { Authorization: `Bearer ${token}`, 'X-Instance-ID': instanceId, 'X-Account-ID': String(accountId), 'X-Operator': 'user' },
      multipart: {
        file: { name: '导航徽标样例.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-1.4\n% nav badge fixture\n%%EOF\n') },
      },
    })
    expect(upload.ok(), await upload.text()).toBe(true)

    // 接口直传不经过前端事件通知，刷新页面触发徽标重新拉取
    await page.reload()
    const item = page.locator('.si', { hasText: INTAKE_TITLE })
    await expect(item.locator('.si-badge')).toHaveText(/^\d+$/)
    expect(Number(await item.locator('.si-badge').textContent())).toBeGreaterThan(0)

    await page.locator('.side-toggle').click()
    await expect(item.locator('.si-dot')).toBeVisible()
    await expect(item).toHaveAttribute('title', /待整理 \d+ 份/)
  })
})

test('桌面收付款状态与总价相邻，切到手机宽度恢复原顺序且只显示一列', async ({ page }) => {
  await page.setViewportSize({ width: 1366, height: 768 })
  for (const [route, caption] of [['/supply-chain', '付款状态'], ['/sales-customers', '收款状态']]) {
    await page.goto(route)
    const columns = page.locator('.app-body .el-table:visible').first().locator('.el-table__header-wrapper th')
    const headings = async () => (await columns.allTextContents()).map(value => value.trim())
    await expect.poll(async () => (await headings()).filter(label => label === caption)).toEqual([caption])
    const desktop = await headings()
    expect(desktop.indexOf(caption)).toBe(desktop.indexOf('总价') + 1)

    await page.setViewportSize({ width: 740, height: 768 })
    await expect.poll(async () => (await headings()).indexOf(caption)).toBeGreaterThan(desktop.indexOf(caption))
    const compact = await headings()
    expect(compact.filter(label => label === caption)).toEqual([caption])
    expect(compact.indexOf(caption)).toBeGreaterThan(compact.indexOf('来源'))

    await page.setViewportSize({ width: 1366, height: 768 })
    await expect.poll(headings).toEqual(desktop)
  }
})

test('电脑销售单显示枚举提供的中文订单状态，不混淆收款状态', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/sales-customers')
  const table = page.locator('.app-body .el-table:visible').first()
  const first = table.locator('.el-table__body tr.el-table__row').first()
  await expect(first).toBeVisible()
  const headings = (await table.locator('.el-table__header-wrapper th').allTextContents()).map(label => label.trim())
  await expect(first.locator('td').nth(headings.indexOf('状态'))).toHaveText('已完成')
  await expect(first.locator('td').nth(headings.indexOf('收款状态'))).toHaveText('未支付')

  await page.setViewportSize({ width: 740, height: 900 })
  const narrowHeadings = async () => (await table.locator('.el-table__header-wrapper th').allTextContents()).map(label => label.trim())
  await expect.poll(async () => (await narrowHeadings()).indexOf('收款状态')).toBeGreaterThan(headings.indexOf('收款状态'))
  await expect(first.locator('td').nth((await narrowHeadings()).indexOf('状态'))).toHaveText('已完成')
})

for (const width of [768, 960, 1024]) {
  test(`高缩放桌面采购 ${width}：金额和付款状态完整，横滚后可删除重录`, async ({ page }) => {
    await page.setViewportSize({ width, height: 640 })
    await page.goto('/supply-chain')
    const table = page.locator('.app-body .el-table:visible').first()
    const row = table.locator('.el-table__body tr.el-table__row').filter({ hasText: '已完成' }).first()
    const money = row.locator('.money').first()
    await expect(money).toHaveText('¥101.00')
    await row.scrollIntoViewIfNeeded()
    const scroller = table.locator('.el-table__body-wrapper .el-scrollbar__wrap').first()
    await scroller.evaluate(element => { element.scrollLeft = 0 })
    const fullyVisible = element => {
      const { left, right, top, height } = element.getBoundingClientRect()
      return [left + 1, right - 1].every(x => element.contains(document.elementFromPoint(x, top + height / 2)))
    }
    await expect.poll(() => money.evaluate(fullyVisible)).toBe(true)
    await expect.poll(() => row.getByText('未支付', { exact: true }).evaluate(fullyVisible)).toBe(true)
    await expect(page.getByText('横向滚动可查看后续列和操作', { exact: true })).toBeVisible()
    const rect = await scroller.boundingBox()
    await page.mouse.move(rect.x + 100, Math.min(604, rect.y + 32))
    await page.mouse.wheel(1800, 0)
    await expect(row.getByRole('button', { name: '编辑', exact: true })).toHaveCount(0)
    await expect(row.getByRole('button', { name: '删除', exact: true })).toBeInViewport()
  })
}

test('高缩放桌面顶栏：说明可截短，今天日期和账户入口仍完整', async ({ page }) => {
  await page.setViewportSize({ width: 768, height: 576 })
  await page.goto('/')
  const header = page.locator('.app-bar')
  await header.getByTestId('admin-entry').click()
  await expect(page).toHaveURL(/\/admin$/)
  const date = header.locator('.app-bar-date')
  await expect(date).toBeInViewport({ ratio: .99 })
  await expect(date).toHaveText(/^今天\d{4}.+\d{2}.+\d{2}/)
  await expect(header.locator('.app-bar-title')).toHaveText('管理维护')
  await expect(header.locator('.app-bar-desc')).toBeHidden()
  const accountMenu = header.locator('.user-dropdown-trigger')
  await expect(accountMenu).toBeInViewport({ ratio: .99 })
  await accountMenu.click()
  await expect(page.getByRole('menuitem', { name: /修改密码/ })).toBeVisible()

  await page.setViewportSize({ width: 761, height: 576 })
  await page.goto('/financial-reports')
  const reportTitle = header.locator('.app-bar-title')
  await expect(reportTitle).toHaveText('资产负债表/利润表')
  await expect.poll(() => reportTitle.evaluate(element => {
    const rect = element.getBoundingClientRect()
    return element.contains(document.elementFromPoint(rect.right - 1, rect.y + rect.height / 2))
  })).toBe(true)
  await expect(date).toBeInViewport({ ratio: .99 })

  await page.setViewportSize({ width: 960, height: 640 })
  await page.goto('/supply-chain')
  await expect(date).toBeInViewport({ ratio: .99 })
  await page.getByRole('button', { name: '新建采购', exact: true }).click()
  const orderForm = page.getByRole('dialog').filter({ visible: true }).last()
  await expect(orderForm.getByPlaceholder('选择日期')).toBeVisible()
  await orderForm.getByRole('button', { name: '取消', exact: true }).click()
  await expect(orderForm).toBeHidden()
})

for (const { width, route, amount } of [
  { width: 1920, route: '/supply-chain', amount: '¥1,111.00' },
  { width: 2560, route: '/sales-customers', amount: '¥111.10' },
]) {
  test(`宽桌面 ${width} 订单：查询靠近条件，合计标签不折行`, async ({ page }) => {
    await page.setViewportSize({ width, height: 1080 })
    await page.goto(route)
    const filter = page.getByTestId('filter-bar').filter({ visible: true }).first()
    const fields = filter.getByTestId('filter-bar-fields')
    const query = filter.getByTestId('filter-search')
    await expect(query).toBeVisible()
    const fieldRect = await fields.boundingBox()
    const queryRect = await query.boundingBox()
    expect(queryRect.x - fieldRect.x - fieldRect.width).toBeGreaterThanOrEqual(0)
    expect(queryRect.x - fieldRect.x - fieldRect.width).toBeLessThanOrEqual(32)
    expect(Math.abs(queryRect.y - fieldRect.y)).toBeLessThan(8)
    const summary = page.locator('.app-body .el-table:visible').first().locator('.el-table__footer-wrapper')
    await expect(summary.getByText(amount, { exact: true })).toBeVisible()
    const labelLines = await summary.getByText('合计', { exact: true }).evaluate(element => {
      const range = document.createRange()
      range.selectNodeContents(element)
      return new Set([...range.getClientRects()].map(rect => rect.top)).size
    })
    expect(labelLines).toBe(1)
  })
}

test('桌面资金只有原保存流程，已有控件完整可读', async ({ page }) => {
  await page.setViewportSize({ width: 1366, height: 900 })
  await page.goto('/funds/transactions')
  await page.getByRole('button', { name: '新增收款', exact: true }).click()
  const receipt = page.getByRole('dialog', { name: '新增收款', exact: true })
  await expect(receipt.getByRole('button', { name: '保存', exact: true })).toBeVisible()
  await expect(receipt.getByTestId('fund-review')).toHaveCount(0)
  const bank = receipt.locator('.ff').filter({ has: page.getByText('银行账户', { exact: true }) })
  const wrapper = bank.locator('.el-select__wrapper')
  await expect(wrapper).toBeVisible()
  await expect(wrapper).toContainText('选择本账本实际收付款账户')
  await expect(receipt.getByTestId('fund-save-review')).toContainText('未选银行账户')
  expect((await wrapper.boundingBox()).width).toBeGreaterThan(250)
  await receipt.getByRole('button', { name: '取消', exact: true }).click()
  await expect(receipt).toBeHidden()
})
