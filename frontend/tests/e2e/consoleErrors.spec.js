import { test, expect } from '@playwright/test'
import { companyMenu, personalMenu, flattenMenuEntries } from '../../src/composables/menuConfig'

// 巡检路径的唯一来源是菜单配置：侧栏、路由表、本 spec 同源。
// 手工抄写路由会在改名后静默重定向到首页，导致巡检假绿（2026-10-26 审核结论）。
const menuEntries = [...flattenMenuEntries(companyMenu), ...flattenMenuEntries(personalMenu)]
const byPath = new Map()
for (const entry of menuEntries) {
  if (!byPath.has(entry.path)) byPath.set(entry.path, entry)
}

for (const [route, entry] of byPath) {
  test(`console errors on ${route}`, async ({ page }) => {
    const errors = []
    const warnings = []

    page.on('console', msg => {
      const text = msg.text()
      if (msg.type() === 'error') errors.push(text)
      // Capture Vue prop warnings and similar runtime warnings
      if (msg.type() === 'warning' || (text.includes('Vue warn') || text.includes('Invalid prop') || text.includes('Failed prop'))) {
        warnings.push(text)
      }
    })
    page.on('pageerror', err => errors.push(err.message))

    await page.goto(route)
    // 路由挂载完成的信号：顶栏标题等于菜单标题（menuConfig 单一来源）；
    // 再等网络静默，覆盖页面挂载后的数据请求，替代固定 1.5 秒睡眠。
    await expect(page.locator('.app-bar-title')).toHaveText(entry.title)
    await page.waitForLoadState('networkidle')

    // 路径未落到菜单定义的位置即为重定向/404，不能当作巡检通过
    expect(new URL(page.url()).pathname, `巡检路径被重定向：${route}`).toBe(route)

    if (errors.length) console.error(`Errors on ${route}:`, errors)
    if (warnings.length) console.warn(`Warnings on ${route}:`, warnings)

    expect(errors).toEqual([])
    expect(warnings).toEqual([])
    await expect(page).toHaveTitle(`${entry.title} - 进销存管理系统`)
  })
}
