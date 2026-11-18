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
