import { test, expect } from '@playwright/test';
import { waitForListResponse } from '../support/list-waits.js';

test.describe('税务报表', () => {
  test.beforeEach(async ({ page }) => {
    // 内外两个报表组件在"税务报表"标签页挂载时同时取数；先登记再导航，避免竞态
    const initialReport = waitForListResponse(page, '/api/tax-report');
    const initialIncomeReport = waitForListResponse(page, '/api/income-tax-report');
    await page.goto('/period-end-tax');
    // 等待外层"税务报表"标签页激活；启动链含每请求 health 预检，负载重的机器需更长余量
    await expect(page.locator('.el-tabs__item.is-active').first()).toContainText('税务报表', { timeout: 15000 });
    expect((await initialReport).status()).toBe(200);
    expect((await initialIncomeReport).status()).toBe(200);
  });

  const taxReportCard = (page) => page.locator('.el-tab-pane:visible');
  const visibleSection = (page) => taxReportCard(page).locator('.el-tab-pane:visible');

  // 打开年份下拉并选中第一个选项（最早年份）；等下拉收起后返回年份文本
  async function selectFirstYear(page, section) {
    await section.locator('.filter-bar .el-select').first().click();
    const dropdown = page.locator('.el-select-dropdown:visible').last();
    const firstOption = dropdown.locator('.el-select-dropdown__item').first();
    await expect(firstOption).toBeVisible();
    const year = ((await firstOption.textContent()) || '').trim();
    expect(year).toMatch(/^\d{4}$/);
    await firstOption.click();
    await expect(dropdown).toBeHidden();
    return year;
  }

  // 点查询并等对应报表接口返回；params 用来锁定本次查询条件
  async function queryReport(page, section, pathname, params = {}) {
    const loaded = waitForListResponse(page, pathname, params);
    await section.locator('[data-testid="filter-search"]').click();
    expect((await loaded).status()).toBe(200);
  }

  // 切换季度/月份会立即重新取数；等接口返回后再断言表单与报表
  async function switchReportType(page, section, label, pathname) {
    const loaded = waitForListResponse(page, pathname);
    await section.locator(`.el-radio-button:has-text("${label}")`).click();
    expect((await loaded).status()).toBe(200);
  }

  // ========== 页面加载 ==========
  test.describe('页面加载', () => {
    test('页面标题正确显示', async ({ page }) => {
      await expect(taxReportCard(page).locator('.page-title')).toContainText('税务报表');
    });

    test('标签页正确显示', async ({ page }) => {
      await expect(page.locator('.el-tabs__item:has-text("增值税报表")').first()).toBeVisible();
      await expect(page.locator('.el-tabs__item:has-text("企业所得税")').first()).toBeVisible();
    });

    test('默认选中增值税报表标签页', async ({ page }) => {
      const activeTab = page.locator('.el-tabs__item.is-active');
      // 外层标签页是税务报表，内层标签页是增值税报表
      await expect(activeTab.filter({ hasText: '增值税报表' }).first()).toContainText('增值税报表');
    });
  });

  // ========== 增值税报表 ==========
  test.describe('增值税报表', () => {
    test('增值税报表筛选区域正确展示', async ({ page }) => {
      const vatSection = visibleSection(page);
      await expect(vatSection.locator('.el-radio-button:has-text("按季度")')).toBeVisible();
      await expect(vatSection.locator('.el-radio-button:has-text("按月份")')).toBeVisible();
    });

    test('默认按季度模式展示', async ({ page }) => {
      const vatSection = visibleSection(page);
      // 按季度模式下，季度筛选表单可见
      await expect(vatSection.locator('.filter-bar .el-select').nth(1)).toBeVisible();
      const quarterSelect = vatSection.locator('.filter-bar .el-select').nth(1);
      await quarterSelect.click();
      await expect(page.locator('.el-select-dropdown:visible').last().locator('li:has-text("季度")').first()).toBeVisible();
      await page.keyboard.press('Escape');
    });

    test('季度筛选表单正确展示', async ({ page }) => {
      const vatSection = visibleSection(page);
      const selects = vatSection.locator('.filter-bar .el-select');
      await expect(selects).toHaveCount(2);
      await expect(vatSection.locator('.filter-bar button:has-text("查询")')).toBeVisible();
    });

    test('按季度查询增值税报表', async ({ page }) => {
      const vatSection = visibleSection(page);

      const year = await selectFirstYear(page, vatSection);
      await queryReport(page, vatSection, '/api/tax-report', { year });

      const reportCard = vatSection.locator('.vat-report');
      await expect(reportCard).toBeVisible();
      await expect(reportCard.locator('.vat-report-title')).toContainText('增值税报表');
      await expect(reportCard.locator('.vat-period')).toContainText(`${year}-`);
      await expect(reportCard.locator('.el-table')).toBeVisible();
    });

    test('切换到按月份模式', async ({ page }) => {
      const vatSection = visibleSection(page);
      await switchReportType(page, vatSection, '按月份', '/api/tax-report/monthly');

      // 切换后月份筛选表单可见（两个下拉 + 查询按钮）
      const selects = vatSection.locator('.filter-bar .el-select');
      await expect(selects).toHaveCount(2);
      await expect(vatSection.locator('.filter-bar button:has-text("查询")')).toBeVisible();
      await expect(vatSection.locator('.vat-report')).toBeVisible();
    });

    test('月份筛选表单正确展示', async ({ page }) => {
      const vatSection = visibleSection(page);
      await switchReportType(page, vatSection, '按月份', '/api/tax-report/monthly');

      const selects = vatSection.locator('.filter-bar .el-select');
      await expect(selects).toHaveCount(2);
      await expect(vatSection.locator('.filter-bar button:has-text("查询")')).toBeVisible();
    });

    test('按月份查询增值税报表', async ({ page }) => {
      const vatSection = visibleSection(page);
      await switchReportType(page, vatSection, '按月份', '/api/tax-report/monthly');

      const year = await selectFirstYear(page, vatSection);
      await queryReport(page, vatSection, '/api/tax-report/monthly', { year });

      const reportCard = vatSection.locator('.vat-report');
      await expect(reportCard).toBeVisible();
      await expect(reportCard.locator('.vat-report-title')).toContainText('增值税报表');
      await expect(reportCard.locator('.vat-period')).toContainText(`${year}-`);
    });

    test('报表内容区域正确展示', async ({ page }) => {
      const vatSection = visibleSection(page);

      const year = await selectFirstYear(page, vatSection);
      await queryReport(page, vatSection, '/api/tax-report', { year });

      const reportCard = vatSection.locator('.vat-report');
      await expect(reportCard).toBeVisible();
      await expect(reportCard.locator('.vat-period')).toContainText(`${year}-`);
      await expect(reportCard.locator('.el-table')).toBeVisible();
    });
  });

  // ========== 企业所得税 ==========
  test.describe('企业所得税', () => {
    test.beforeEach(async ({ page }) => {
      // 所得税组件已随页面挂载并取数（外层 beforeEach 已等接口）；切到内层标签页并等报表渲染
      await page.locator('.el-tabs__item:has-text("企业所得税")').first().click();
      const incomeSection = visibleSection(page);
      await expect(incomeSection.locator('.filter-bar')).toBeVisible();
      await expect(incomeSection.locator('.it-page')).toBeVisible();
    });

    test('企业所得税筛选区域正确展示', async ({ page }) => {
      const incomeSection = visibleSection(page);
      const selects = incomeSection.locator('.filter-bar .el-select');
      await expect(selects).toHaveCount(2);
      await expect(incomeSection.locator('.filter-bar button:has-text("查询")')).toBeVisible();
      await expect(incomeSection.locator('.it-page')).toBeVisible();
    });

    test('按季度查询企业所得税报表', async ({ page }) => {
      const incomeSection = visibleSection(page);

      const year = await selectFirstYear(page, incomeSection);
      await queryReport(page, incomeSection, '/api/income-tax-report', { year });

      const reportCard = incomeSection.locator('.it-page');
      await expect(reportCard).toBeVisible();
      await expect(reportCard.locator('.it-period')).toContainText(`${year} 年第`);
      await expect(reportCard.locator('.it-waterfall')).toBeVisible();
    });

    test('企业所得税报表内容区域正确展示', async ({ page }) => {
      const incomeSection = visibleSection(page);

      const year = await selectFirstYear(page, incomeSection);
      await queryReport(page, incomeSection, '/api/income-tax-report', { year });

      const reportCard = incomeSection.locator('.it-page');
      await expect(reportCard).toBeVisible();
      await expect(reportCard.locator('.it-hero')).toBeVisible();
      await expect(reportCard.locator('.it-waterfall')).toBeVisible();
    });
  });

  // ========== 标签页切换 ==========
  test.describe('标签页切换', () => {
    test('在不同标签页之间切换', async ({ page }) => {
      await page.locator('.el-tabs__item:has-text("企业所得税")').first().click();
      await expect(page.locator('.el-tabs__item.is-active').filter({ hasText: '企业所得税' }).first()).toContainText('企业所得税');

      await page.locator('.el-tabs__item:has-text("增值税报表")').first().click();
      await expect(page.locator('.el-tabs__item.is-active').filter({ hasText: '增值税报表' }).first()).toContainText('增值税报表');
    });

    test('切换标签页后筛选条件保持', async ({ page }) => {
      const filterBar = visibleSection(page).locator('.filter-bar');

      // 初始状态筛选表单可见
      await expect(filterBar).toBeVisible();

      // 切换到企业所得税再切回来
      await page.locator('.el-tabs__item:has-text("企业所得税")').first().click();

      await page.locator('.el-tabs__item:has-text("增值税报表")').first().click();
      await expect(page.locator('.el-tabs__item.is-active').filter({ hasText: '增值税报表' }).first()).toContainText('增值税报表');

      // 验证筛选表单仍然可见
      await expect(visibleSection(page).locator('.filter-bar')).toBeVisible();
    });
  });
});
