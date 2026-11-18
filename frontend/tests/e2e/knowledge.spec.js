import { test, expect } from '@playwright/test'

test.describe('规则库', () => {
  test('只读页面展示检索、覆盖计数与缺口清单', async ({ page }) => {
    // 规则库已并入管理维护页的 tab，旧地址 /knowledge-rules 重定向到 /admin?tab=rules
    await page.goto('/admin?tab=rules')
    await expect(page.getByTestId('knowledge-rules-page')).toBeVisible()
    await expect(page.getByTestId('kr-coverage')).toBeVisible()
    await expect(page.getByTestId('kr-count-active')).toBeVisible()
    await expect(page.getByTestId('kr-count-gap')).toBeVisible()
    await expect(page.getByTestId('kr-gap-list')).toBeVisible()

    await page.getByTestId('kr-search-keyword').fill('收入')
    await page.getByTestId('kr-search-button').click()
    await expect(page.locator('body')).not.toContainText('读取覆盖矩阵失败')
    await expect(page.locator('body')).not.toContainText('检索规则失败')
  })
})
