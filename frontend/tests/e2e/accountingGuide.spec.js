import { test, expect } from '@playwright/test';

test.describe('会计规则指引', () => {
  const consoleErrors = [];
  const consoleWarnings = [];

  test.beforeEach(async ({ page }) => {
    consoleErrors.length = 0;
    consoleWarnings.length = 0;

    page.on('console', msg => {
      if (msg.type() === 'error') consoleErrors.push(msg.text());
      if (msg.type() === 'warning') consoleWarnings.push(msg.text());
    });

    page.on('pageerror', err => {
      consoleErrors.push(err.message);
    });

    // 等指引数据接口返回再等主体渲染，不用固定睡眠。
    const guideLoaded = page.waitForResponse(res => res.url().includes('/api/accounting-guide'));
    await page.goto('/accounting-guide');
    await guideLoaded;
    await page.waitForSelector('.ag-shell, .el-empty', { timeout: 10000 });
  });

  test.afterEach(async () => {
    if (consoleErrors.length) {
      console.error('Console errors:', consoleErrors);
    }
    if (consoleWarnings.length) {
      console.warn('Console warnings:', consoleWarnings);
    }
    expect(consoleErrors).toEqual([]);
  });

  test('页面标题与导航正确显示', async ({ page }) => {
    await expect(page.locator('.ag-nav-hd')).toContainText('会计规则指引');
    await expect(page.locator('.ag-nav-item').first()).toBeVisible();
  });

  test('顶部信息栏展示账本与期间', async ({ page }) => {
    await expect(page.locator('.ag-info-bar')).toBeVisible();
  });

  test('九个模块全部渲染', async ({ page }) => {
    for (let i = 1; i <= 9; i++) {
      await expect(page.locator(`#module-${i}`)).toBeVisible();
    }
  });

  test('年份/季度筛选可切换并重新加载', async ({ page }) => {
    const yearSelect = page.locator('.ag-filters .el-select').first();
    await yearSelect.click();
    const options = page.locator('.el-select-dropdown__list:visible li');
    await expect(options.first()).toBeVisible();
    await options.first().click();
    await expect(page.locator('.el-select-dropdown:visible')).toHaveCount(0);

    await expect(page.locator('.ag-info-bar')).toBeVisible();
  });

  test('左侧导航点击可滚动到模块', async ({ page }) => {
    const nav = page.locator('.ag-nav-item').nth(3);
    await nav.click();
    await expect(nav).toHaveClass(/active/);
  });

  test('两笔示例模块渲染，自测可展开（无样例显示提示不折算）', async ({ page }) => {
    const module1b = page.locator('#module-1b');
    await expect(module1b).toBeVisible();
    await expect(module1b.getByText('第一笔：赊销（货已交付，钱还没到）')).toBeVisible();
    await expect(module1b.getByText('第二笔：收款（钱到了，收入不再增加）')).toBeVisible();
    // 有样例显示业务句子，无样例显示「没有可用样例」提示——二者必有其一，不允许 0 折算
    const saleSentence = await module1b.locator('p:has-text("不含税收入")').count();
    const saleEmptyTip = await module1b.getByTestId('ag-example-sale-empty').count();
    expect(saleSentence + saleEmptyTip).toBeGreaterThanOrEqual(1);
    const receiptSentence = await module1b.locator('p:has-text("现金增加了")').count();
    const receiptEmptyTip = await module1b.getByTestId('ag-example-receipt-empty').count();
    expect(receiptSentence + receiptEmptyTip).toBeGreaterThanOrEqual(1);
    // 自测折叠块可展开并显示答案
    await module1b.locator('.el-collapse-item__header').click();
    await expect(module1b.getByText('不会。收入在销售确认时已经计入')).toBeVisible();
  });
});
