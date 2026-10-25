import { test, expect } from '@playwright/test'

// 侧栏导航遍历：菜单结构、页内标题统一、高亮、折叠与图标。
// 菜单单一来源是 useMenuConfig.js，这里按定案结构（bigboss 2026-10-25）做浏览器层验收。
const COMPANY_MENU = [
  { title: '仪表盘' },
  { group: '业务处理', items: ['资料收件箱', '发票录入', '销售开单', '采购入库', '资金流水'] },
  { group: '报表与税务', items: ['资产负债表/利润表', '现金流量表', '期末税务'] },
  { group: '财务核算', items: ['财务总览', '费用管理', '固定资产', '银行账户', '银行对账', '往来管理', '会计账簿', '会计规则指引'] },
  { group: '基础数据', items: ['伙伴管理', '库存商品'] },
  { group: '系统管理', items: ['操作日志', '数据备份'] },
]
const ALL_TITLES = COMPANY_MENU.flatMap(m => m.items ?? [m.title])
const GROUP_TITLES = COMPANY_MENU.filter(m => m.group).map(m => m.group)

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
    const item = page.locator('.si', { hasText: '资料收件箱' })
    await expect(item.locator('.si-badge')).toHaveText(/^\d+$/)
    expect(Number(await item.locator('.si-badge').textContent())).toBeGreaterThan(0)

    await page.locator('.side-toggle').click()
    await expect(item.locator('.si-dot')).toBeVisible()
    await expect(item).toHaveAttribute('title', /待整理 \d+ 份/)
  })
})
