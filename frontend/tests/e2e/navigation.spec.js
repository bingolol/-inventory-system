import { test, expect } from '@playwright/test'
import { companyMenu, flattenMenuEntries } from '../../src/composables/menuConfig'

// 侧栏导航遍历：验收浏览器渲染层与菜单单一来源（menuConfig.js）一致。
// 结构定案本身由 menuConfig.test.js 锁定，这里不再手工抄写菜单清单。
const GROUP_TITLES = companyMenu.filter(item => item.children).map(g => g.title)
const ALL_TITLES = companyMenu.flatMap(m => (m.children ?? [m]).map(e => e.title))
const INTAKE_TITLE = flattenMenuEntries(companyMenu).find(e => e.badge)?.title

test.describe('侧栏导航', () => {
  test('公司账本菜单按定案分组与顺序展示', async ({ page }) => {
    await page.goto('/')
    const groupTitles = (await page.locator('.sgt').allTextContents()).map(t => t.trim())
    expect(groupTitles).toEqual(GROUP_TITLES)
    const itemTitles = (await page.locator('.si .si-txt').allTextContents()).map(t => t.trim())
    expect(itemTitles).toEqual(ALL_TITLES)
  })

  test('分组标题带真实图标，侧栏无方块退化符', async ({ page }) => {
    await page.goto('/')
    const groupIcons = page.locator('.sgt svg')
    await expect(groupIcons.first()).toBeVisible()
    expect(await groupIcons.count()).toBe(GROUP_TITLES.length)
    await expect(page.locator('.side-nav')).not.toContainText('◻')
    await expect(page.locator('.side-nav')).not.toContainText('◉')
  })

  for (const title of ALL_TITLES) {
    test(`点击「${title}」进入页面，顶栏标题一致且入口点亮`, async ({ page }) => {
      await page.goto('/')
      await page.locator('.si', { hasText: title }).first().click()
      await expect(page.locator('.app-bar-title')).toHaveText(title)
      await expect(page.locator('.si.active .si-txt')).toHaveText(title)
    })
  }

  test('子页面保持入口高亮（前缀匹配）', async ({ page }) => {
    await page.goto('/finance/books?tab=trial')
    await expect(page.locator('.si.active .si-txt')).toHaveText('会计账簿')
  })

  // GT-D09：此前 7 个页面缺统一 .page-title，页面结构审计为 0
  const PAGE_TITLE_ROUTES = [
    ['/', '仪表盘'],
    ['/cash-flows', '现金流量表'],
    ['/knowledge-rules', '规则库'],
    ['/financial-overview', '财务总览'],
    ['/bank-accounts', '银行账户'],
    ['/bank-reconcile', '银行对账'],
    ['/accounting-guide', '会计规则指引']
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
