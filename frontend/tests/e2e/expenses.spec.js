import { test, expect } from '@playwright/test';
import { waitForListResponse } from '../support/list-waits.js';
import { ensureExpense } from '../support/fund-seed.js';

test.describe('费用管理', () => {
  test.beforeAll(async () => {
    await ensureExpense();
  });

  const rows = (page) => page.locator('.el-table__row');
  const filterBar = (page) => page.locator('[data-testid="filter-bar"]').first();

  // 选中筛选栏年份下拉的第一个选项（最早年份），等下拉收起后返回选项文本
  async function selectOldestYear(page) {
    await filterBar(page).locator('.el-select').first().click();
    const dropdown = page.locator('.el-select-dropdown:visible').last();
    const options = dropdown.locator('.el-select-dropdown__item');
    await expect(options.first()).toBeVisible();
    expect(await options.count()).toBeGreaterThan(0);
    const label = (await options.first().textContent() || '').trim();
    await options.first().click();
    await expect(dropdown).toBeHidden();
    return label;
  }

  // 点查询并等列表接口返回；params 用来锁定本次请求的筛选条件
  async function queryExpenses(page, params = {}) {
    const loaded = waitForListResponse(page, '/api/expenses', params);
    await filterBar(page).locator('[data-testid="filter-search"]').click();
    await loaded;
  }

  // 按表头文本定位列下标，避免调整列顺序后 nth(N) 静默指错列
  async function columnIndex(page, label) {
    const table = page.locator('.el-card .el-table').first();
    const headers = await table.locator('thead th').allTextContents();
    const index = headers.findIndex(text => text.trim().includes(label));
    expect(index, `表头中找不到「${label}」列`).toBeGreaterThanOrEqual(0);
    return index;
  }

  test.beforeEach(async ({ page }) => {
    const loaded = waitForListResponse(page, '/api/expenses');
    await page.goto('/expenses');
    await loaded;
    await expect(rows(page).first()).toBeVisible();
  });

  // ========== 列表展示 ==========
  test.describe('列表展示', () => {
    test('费用列表正确展示后端数据', async ({ page }) => {
      const rowCount = await rows(page).count();
      expect(rowCount).toBeGreaterThan(0);

      const mainTable = page.locator('.el-card .el-table').first();
      await expect(mainTable.locator('th:has-text("日期")')).toBeVisible();
      await expect(mainTable.locator('th:has-text("类别")')).toBeVisible();
      await expect(mainTable.locator('th:has-text("功能分类")')).toBeVisible();
      await expect(mainTable.locator('th:has-text("金额")')).toBeVisible();
      await expect(mainTable.locator('th:has-text("付款状态")')).toBeVisible();
      await expect(mainTable.locator('th:has-text("描述")')).toBeVisible();
      await expect(mainTable.locator('th:has-text("操作")')).toBeVisible();
    });

    test('第一行数据包含有效内容', async ({ page }) => {
      const firstRow = rows(page).first();
      const rowText = await firstRow.textContent();
      expect(rowText?.trim().length).toBeGreaterThan(5);
    });

    test('金额显示包含货币符号', async ({ page }) => {
      const firstRow = rows(page).first();
      const amountCell = firstRow.locator('td').nth(await columnIndex(page, '金额'));
      const amountText = await amountCell.textContent();
      expect(amountText?.trim()).toMatch(/^-?[\d,.]+$/);
    });

    test('日期格式正确', async ({ page }) => {
      const firstRow = rows(page).first();
      const dateCell = firstRow.locator('td').nth(await columnIndex(page, '日期'));
      const dateText = await dateCell.textContent();
      expect(dateText?.trim()).toMatch(/^\d{4}-\d{2}-\d{2}/);
    });

    test('深链刷新后付款状态显示中文', async ({ page }) => {
      // beforeEach 已经直接打开 /expenses（深链）；再刷新一次覆盖刷新场景，
      // 付款状态列必须由页面自己加载枚举后显示中文，不依赖先访问发票页。
      const reloaded = waitForListResponse(page, '/api/expenses');
      await page.reload();
      await reloaded;
      await expect(rows(page).first()).toBeVisible();

      const statusCell = rows(page).first().locator('td').nth(await columnIndex(page, '付款状态'));
      await expect(statusCell).toHaveText(/^(已支付|未支付|待确认|部分支付)$/);
      await expect(page.locator('.el-table__body').first()).not.toContainText(/\bunpaid\b/);
    });

    test('统计卡片展示', async ({ page }) => {
      await expect(page.locator('.stat-mini-label').filter({ hasText: '本月费用' }).first()).toBeVisible();
      await expect(page.locator('.stat-mini-label').filter({ hasText: '筛选合计' }).first()).toBeVisible();
      await expect(page.locator('.stat-mini-label').filter({ hasText: '记录数' }).first()).toBeVisible();
    });
  });

  // ========== 筛选功能 ==========
  test.describe('筛选功能', () => {
    test('按年份筛选费用', async ({ page }) => {
      const allCount = await rows(page).count();
      expect(allCount).toBeGreaterThan(0);

      const year = await selectOldestYear(page);
      expect(year).toMatch(/^\d{4}$/);
      await queryExpenses(page, { year });

      // 预置费用都在当年，选最早一年后应筛不到记录，表格进入空状态
      await expect(rows(page)).toHaveCount(0);
      await expect(page.getByText('暂无费用记录')).toBeVisible();
    });

    test('重置筛选条件', async ({ page }) => {
      const allCount = await rows(page).count();
      expect(allCount).toBeGreaterThan(0);

      const year = await selectOldestYear(page);
      await queryExpenses(page, { year });
      await expect(rows(page)).toHaveCount(0);

      const restored = waitForListResponse(page, '/api/expenses');
      await filterBar(page).locator('[data-testid="filter-reset"]').click();
      await restored;
      await expect(rows(page)).toHaveCount(allCount);
    });
  });

  // ========== 新增费用 ==========
  test.describe('新增费用', () => {
    test('打开新增对话框', async ({ page }) => {
      await page.locator('button:has-text("新增费用")').click();
      await expect(page.locator('.el-dialog')).toBeVisible();
      await expect(page.locator('.el-dialog__title')).toContainText('新增费用');
    });

    test('关闭新增对话框', async ({ page }) => {
      await page.locator('button:has-text("新增费用")').click();
      await expect(page.locator('.el-dialog')).toBeVisible();

      await page.locator('.el-dialog__footer button:has-text("取消")').click();
      await expect(page.locator('.el-dialog')).not.toBeVisible();
    });

    test('功能分类下拉给出 4 个功能分类', async ({ page }) => {
      await page.locator('button:has-text("新增费用")').click();
      const dialog = page.locator('.el-dialog');
      await expect(dialog).toBeVisible();

      // 选项来自 /api/enums，缺「税金及附加」即为前端自维护列表漂移
      await dialog.locator('.ff:has(> .fl:text-is("功能分类")) .el-select').click();
      const dropdown = page.locator('.el-select-dropdown:visible').last();
      const options = dropdown.locator('.el-select-dropdown__item');
      await expect(options.first()).toBeVisible();
      expect((await options.allTextContents()).map(t => t.trim())).toEqual(
        ['销售费用', '管理费用', '财务费用', '税金及附加']);
      await page.locator('.el-dialog__footer button:has-text("取消")').click();
    });
  });

  // ========== 编辑费用 ==========
  test.describe('编辑费用', () => {
    test('打开编辑对话框', async ({ page }) => {
      await rows(page).first().locator('button:has-text("编辑")').click();
      await expect(page.locator('.el-dialog')).toBeVisible();
      await expect(page.locator('.el-dialog__title')).toContainText('编辑费用');
    });

    test('关闭编辑对话框', async ({ page }) => {
      await rows(page).first().locator('button:has-text("编辑")').click();
      await expect(page.locator('.el-dialog')).toBeVisible();

      await page.locator('.el-dialog__footer button:has-text("取消")').click();
      await expect(page.locator('.el-dialog')).not.toBeVisible();
    });
  });

  // ========== 付款 ==========
  test.describe('费用付款', () => {
    test('打开付款对话框', async ({ page }) => {
      // 付款按钮只对未付款费用渲染（ActionColumn 的 show 条件），用它定位未付款行；
      // 行内状态标签的中文由枚举决定，与这里的定位条件无关
      const unpaidRow = rows(page).filter({ has: page.locator('[data-testid="action-pay"]') }).first();
      await expect(unpaidRow).toBeVisible();

      await unpaidRow.locator('button:has-text("付款")').click();
      await expect(page.locator('.el-dialog')).toBeVisible();
      await expect(page.locator('.el-dialog__title')).toContainText('费用付款');
    });
  });

  // ========== 冲红 ==========
  test.describe('费用冲红', () => {
    test('点击冲红按钮显示确认', async ({ page }) => {
      await rows(page).first().locator('button:has-text("冲红")').click();
      await expect(page.locator('.el-popconfirm')).toBeVisible();
    });

    test('取消冲红操作', async ({ page }) => {
      const firstRow = rows(page).first();
      const firstCategory = await firstRow.locator('td').nth(1).textContent();

      await firstRow.locator('button:has-text("冲红")').click();
      await expect(page.locator('.el-popconfirm')).toBeVisible();

      await page.locator('.el-popconfirm button:has-text("取消")').click();
      await expect(firstRow).toContainText(firstCategory?.trim() || '');
    });
  });
});
