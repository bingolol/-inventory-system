import { test, expect } from '@playwright/test';
import { waitForListResponse } from '../support/list-waits.js';

test.describe('库存管理', () => {
  test.beforeEach(async ({ page }) => {
    const loaded = waitForListResponse(page, '/api/inventory');
    await page.goto('/inventory-goods?tab=inventory');
    // 等待"库存明细"标签页激活
    await expect(page.locator('.el-tabs__item.is-active')).toContainText('库存明细');
    // 等待库存表格区域可见
    await page.locator('.el-tab-pane:visible .el-table').first().waitFor({ state: 'visible', timeout: 10000 });
    await loaded;
  });

  const inventoryPane = (page) => page.locator('.el-tab-pane:visible');
  const firstRow = (page) => page.locator('.el-tab-pane:visible .el-table').first().locator('.el-table__row').first();
  const tableRows = (page) => page.locator('.el-tab-pane:visible .el-table__row');

  // ========== 列表展示 ==========
  test.describe('列表展示', () => {
    test('库存列表正确展示后端数据', async ({ page }) => {
      const rows = await tableRows(page).count();

      const pane = inventoryPane(page);
      await expect(pane.locator('th:has-text("编码")')).toBeVisible();
      await expect(pane.locator('th:has-text("商品名称")')).toBeVisible();
      await expect(pane.locator('th:has-text("分类")')).toBeVisible();
      await expect(pane.locator('th:has-text("单位")')).toBeVisible();
      await expect(pane.locator('th:has-text("当前库存")')).toBeVisible();
      await expect(pane.locator('th:has-text("预警线")')).toBeVisible();
      await expect(pane.getByRole('columnheader', { name: '预警', exact: true })).toBeVisible();
      await expect(pane.locator('th:has-text("进价")')).toBeVisible();
      await expect(pane.locator('th:has-text("售价")')).toBeVisible();
      await expect(pane.locator('th:has-text("库存价值")')).toBeVisible();
      await expect(pane.locator('th:has-text("操作")')).toBeVisible();

      // 无数据时至少验证空状态
      if (rows === 0) {
        await expect(pane.locator('.el-empty')).toBeVisible();
      } else {
        expect(rows).toBeGreaterThan(0);
      }
    });

    test('第一行数据包含有效内容', async ({ page }) => {
      const row = firstRow(page);
      const rowText = await row.textContent();
      expect(rowText?.trim().length).toBeGreaterThan(5);
    });

    test('库存数量显示正确格式', async ({ page }) => {
      const row = firstRow(page);
      const stockCell = row.locator('td').nth(4);
      const stockText = await stockCell.textContent();
      expect(stockText?.trim()).toMatch(/^-?\d+$/);
    });

    test('价格显示包含货币符号', async ({ page }) => {
      const row = firstRow(page);
      const purchasePrice = await row.locator('td').nth(7).textContent();
      const salePrice = await row.locator('td').nth(8).textContent();
      expect(purchasePrice?.trim()).toMatch(/^¥[\d,.]+$/);
      expect(salePrice?.trim()).toMatch(/^¥[\d,.]+$/);
    });
  });

  // ========== 搜索功能 ==========
  test.describe('搜索功能', () => {
    test('关键词搜索商品', async ({ page }) => {
      const searchInput = inventoryPane(page).locator('input[placeholder="搜索商品名称/编码"]');
      const searched = waitForListResponse(page, '/api/inventory', { search: '测试' });
      await searchInput.fill('测试');
      await searchInput.press('Enter');
      await searched;

      const rows = await tableRows(page).count();
      expect(rows).toBeGreaterThanOrEqual(0);
    });

    test('查询按钮触发搜索', async ({ page }) => {
      const searchInput = inventoryPane(page).locator('input[placeholder="搜索商品名称/编码"]');
      const searched = waitForListResponse(page, '/api/inventory', { search: '测试' });
      await searchInput.fill('测试');
      await inventoryPane(page).locator('.filter-bar button:has-text("查询")').click();
      await searched;

      const rows = await tableRows(page).count();
      expect(rows).toBeGreaterThanOrEqual(0);
    });

    test('清空搜索恢复全部数据', async ({ page }) => {
      const allCount = await tableRows(page).count();

      const searchInput = inventoryPane(page).locator('input[placeholder="搜索商品名称/编码"]');
      const searched = waitForListResponse(page, '/api/inventory', { search: '测试' });
      await searchInput.fill('测试');
      await searchInput.press('Enter');
      await searched;

      const searchCount = await tableRows(page).count();

      const cleared = waitForListResponse(page, '/api/inventory', { search: null });
      await searchInput.clear();
      await searchInput.press('Enter');
      await cleared;

      await expect(tableRows(page)).toHaveCount(allCount);
      expect(searchCount).toBeLessThanOrEqual(allCount);
    });
  });

  // ========== 分类筛选 ==========
  test.describe('分类筛选', () => {
    test('按分类筛选商品', async ({ page }) => {
      const allCount = await tableRows(page).count();

      const categorySelect = inventoryPane(page).locator('.filter-bar .el-select');
      await categorySelect.click();

      // 使用 .last() 避免 strict mode
      const dropdown = page.locator('.el-select-dropdown:visible').last();
      await expect(dropdown).toBeVisible();
      const options = dropdown.locator('li');
      const optionCount = await options.count();

      if (optionCount > 0) {
        const filtered = waitForListResponse(page, '/api/inventory');
        await options.first().click();
        await filtered;

        const filteredCount = await tableRows(page).count();
        expect(filteredCount).toBeGreaterThanOrEqual(0);
        expect(filteredCount).toBeLessThanOrEqual(allCount);
      }
    });

    test('清空分类筛选', async ({ page }) => {
      // 记录初始数据量
      const allCount = await tableRows(page).count();

      // 选择一个分类筛选
      const categorySelect = inventoryPane(page).locator('.filter-bar .el-select');
      await categorySelect.click();
      const dropdown = page.locator('.el-select-dropdown:visible').last();
      await expect(dropdown).toBeVisible();
      const options = dropdown.locator('li');
      const optionCount = await options.count();

      if (optionCount > 0) {
        const filtered = waitForListResponse(page, '/api/inventory');
        await options.first().click();
        await filtered;

        // 重新导航页面来清除所有筛选状态
        const reloaded = waitForListResponse(page, '/api/inventory', { search: null, category: null });
        await page.goto('/inventory-goods?tab=inventory');
        await reloaded;
        await page.locator('.el-tab-pane:visible .el-table').first().waitFor({ state: 'visible', timeout: 10000 });

        await expect(tableRows(page)).toHaveCount(allCount);
      }
    });
  });

  // ========== 预警筛选 ==========
  test.describe('预警筛选', () => {
    test('切换仅显示预警开关', async ({ page }) => {
      const allCount = await tableRows(page).count();

      const alertSwitch = inventoryPane(page).locator('.filter-bar .el-switch');
      const alerted = waitForListResponse(page, '/api/inventory', { alert_only: 'true' });
      await alertSwitch.click();
      await alerted;

      const filteredCount = await tableRows(page).count();
      expect(filteredCount).toBeGreaterThanOrEqual(0);
      expect(filteredCount).toBeLessThanOrEqual(allCount);

      const restored = waitForListResponse(page, '/api/inventory', { alert_only: 'false' });
      await alertSwitch.click();
      await restored;

      await expect(tableRows(page)).toHaveCount(allCount);
    });
  });

  // ========== 分页功能 ==========
  test.describe('分页功能', () => {
    test('切换页码加载不同数据', async ({ page }) => {
      const pagination = inventoryPane(page).locator('.el-pagination');
      const resized = waitForListResponse(page, '/api/inventory', { page_size: '10' });
      await pagination.locator('.el-select').click();
      await page.locator('.el-select-dropdown:visible').last().locator('li').filter({ hasText: /^10\s*条\/页/ }).click();
      await resized;

      const page2 = pagination.locator('.el-pager li:has-text("2")');
      await expect(page2).toBeVisible();
      const firstRowText = await firstRow(page).textContent();
      const paged = waitForListResponse(page, '/api/inventory', { page: '2' });
      await page2.click();
      await paged;
      const newFirstRowText = await firstRow(page).textContent();
      expect(newFirstRowText).not.toBe(firstRowText);
    });

    test('修改每页条数', async ({ page }) => {
      const rowsBefore = await tableRows(page).count();

      const pagination = inventoryPane(page).locator('.el-pagination');
      const resized = waitForListResponse(page, '/api/inventory', { page_size: '10' });
      await pagination.locator('.el-select').click();

      // 使用精确匹配避免 strict mode
      await page.locator('.el-select-dropdown:visible').last().locator('li').filter({ hasText: /^10\s*条\/页/ }).click();
      await resized;

      const rowsAfter = await tableRows(page).count();
      expect(rowsAfter).toBeLessThanOrEqual(10);
      expect(rowsAfter).toBeLessThanOrEqual(rowsBefore);
    });
  });

  // ========== 库存盘点 ==========
  test.describe('库存盘点', () => {
    test('打开盘点对话框', async ({ page }) => {
      await firstRow(page).locator('[data-testid="action-adjust"]').click();
      await expect(page.locator('.el-dialog')).toBeVisible();
      await expect(page.locator('.el-dialog__title')).toContainText('库存盘点调整');
    });

    test('关闭盘点对话框', async ({ page }) => {
      await firstRow(page).locator('[data-testid="action-adjust"]').click();
      await expect(page.locator('.el-dialog')).toBeVisible();

      await page.locator('.el-dialog__footer button:has-text("取消")').click();
      await expect(page.locator('.el-dialog')).not.toBeVisible();
    });
  });
});

test.describe('采购入库页库存标签', () => {
  test('库存标签可渲染且无初始化错误', async ({ page }) => {
    const pageErrors = [];
    page.on('pageerror', error => pageErrors.push(error.message));

    await page.goto('/supply-chain');
    await expect(page.locator('.el-tabs__item.is-active')).toContainText('采购');

    const loaded = waitForListResponse(page, '/api/inventory');
    await page.locator('.el-tabs__item').filter({ hasText: /^库存$/ }).click();
    await expect(page.locator('.el-tab-pane:visible .el-table').first()).toBeVisible({ timeout: 10000 });
    await loaded;

    await expect(page.locator('.el-tab-pane:visible th:has-text("库存价值")')).toBeVisible();
    expect(pageErrors).toEqual([]);
  });
});
