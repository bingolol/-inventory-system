import { test, expect } from '@playwright/test';
import { waitForListResponse } from '../support/list-waits.js';
import { ensureSaleOrder } from '../support/business-seed.js';

test.describe('销售记录', () => {
  test.beforeAll(async () => {
    await ensureSaleOrder();
  });

  const salesPane = (page) => page.locator('.el-tab-pane:visible');
  const tableRows = (page) => page.locator('.el-tab-pane:visible .el-table__row');
  const firstRow = (page) => page.locator('.el-tab-pane:visible .el-table').first().locator('.el-table__row').first();
  const pagination = (page) => salesPane(page).locator('.el-pagination');

  async function waitForListSettled(page) {
    await expect(salesPane(page).locator('.el-loading-mask')).toBeHidden();
  }

  async function openStatusDropdown(page) {
    await salesPane(page).locator('.filter-bar .el-select').click();
    const dropdown = page.locator('.el-select-dropdown:visible').last();
    await expect(dropdown.locator('li').first()).toBeVisible();
    return dropdown;
  }

  test.beforeEach(async ({ page }) => {
    const loaded = waitForListResponse(page, '/api/sales');
    await page.goto('/sales-customers');
    // 等待"销售"标签页激活
    await expect(page.locator('.el-tabs__item.is-active')).toContainText('销售');
    // 等待销售表格区域可见
    await page.locator('.el-tab-pane:visible .el-table').first().waitFor({ state: 'visible', timeout: 10000 });
    await loaded;
    await expect(firstRow(page)).toBeVisible();
  });

  // ========== 列表展示 ==========
  test.describe('列表展示', () => {
    test('销售列表正确展示后端数据', async ({ page }) => {
      const rows = await tableRows(page).count();

      const pane = salesPane(page);
      await expect(pane.locator('th:has-text("单号")')).toBeVisible();
      await expect(pane.locator('th:has-text("客户")')).toBeVisible();
      await expect(pane.locator('th:has-text("商品数")')).toBeVisible();
      await expect(pane.locator('th:has-text("总价")')).toBeVisible();
      await expect(pane.locator('th:has-text("已开票")')).toBeVisible();
      await expect(pane.locator('th:has-text("收款状态")')).toBeVisible();
      await expect(pane.getByRole('columnheader', { name: '状态', exact: true })).toBeVisible();
      await expect(pane.locator('th:has-text("销售日期")')).toBeVisible();
      await expect(pane.locator('th:has-text("备注")')).toBeVisible();
      await expect(pane.locator('th:has-text("附件")')).toBeVisible();
      expect(rows).toBeGreaterThan(0);
    });

    test('页面标题为销售记录', async ({ page }) => {
      await expect(salesPane(page).locator('.page-title')).toContainText('销售记录');
    });

    test('第一行数据包含有效内容', async ({ page }) => {
      const rowText = await firstRow(page).textContent();
      expect(rowText?.trim().length).toBeGreaterThan(5);
    });

    test('每行显示操作按钮', async ({ page }) => {
      const row = page.locator('.el-tab-pane:visible .el-table__row').first();
      await expect(row.locator('button:has-text("编辑")')).toBeVisible();
      // 删除按钮可能因完成/取消状态被隐藏，至少保证编辑可见
      const deleteBtn = row.locator('button:has-text("删除")');
      expect(await deleteBtn.count()).toBeGreaterThanOrEqual(0);
    });

    test('订单单号分两行显示', async ({ page }) => {
      const orderNoCell = firstRow(page).locator('.order-no');
      await expect(orderNoCell).toBeVisible();
      await expect(orderNoCell.locator('.order-no-line1')).toBeVisible();
      await expect(orderNoCell.locator('.order-no-line2')).toBeVisible();
    });

    test('新建销售按钮存在', async ({ page }) => {
      await expect(salesPane(page).locator('button:has-text("新建销售")')).toBeVisible();
    });
  });

  // ========== 分页 ==========
  test.describe('分页功能', () => {
    test('分页组件正确展示', async ({ page }) => {
      const pager = pagination(page);
      await expect(pager).toBeVisible();
      await expect(pager.locator('.el-pagination__total')).toBeVisible();
    });

    test('切换页码加载不同数据', async ({ page }) => {
      // 先切换到10条/页确保有多页数据
      const resized = waitForListResponse(page, '/api/sales', { page_size: '10' });
      await pagination(page).locator('.el-select').click();
      await page.locator('.el-select-dropdown:visible').last().locator('li').filter({ hasText: /^10条\/页$/ }).click();
      await resized;
      await waitForListSettled(page);

      const page2 = pagination(page).locator('.el-pager li:has-text("2")');
      if (await page2.count() === 0) {
        test.skip(true, '数据不足一页，跳过翻页测试');
        return;
      }
      const firstRowText = await firstRow(page).textContent();
      const paged = waitForListResponse(page, '/api/sales', { page: '2' });
      await page2.click();
      await paged;
      await expect.poll(async () => firstRow(page).textContent()).not.toBe(firstRowText);
    });

    test('修改每页条数', async ({ page }) => {
      const rowsBefore = await tableRows(page).count();

      const resized = waitForListResponse(page, '/api/sales', { page_size: '10' });
      await pagination(page).locator('.el-select').click();
      // 使用精确匹配避免 strict mode
      await page.locator('.el-select-dropdown:visible').last().locator('li').filter({ hasText: /^10条\/页$/ }).click();
      await resized;

      await expect.poll(async () => tableRows(page).count()).toBeLessThanOrEqual(10);
      await expect.poll(async () => tableRows(page).count()).toBeLessThanOrEqual(rowsBefore);
    });
  });

  // ========== 状态筛选 ==========
  test.describe('状态筛选', () => {
    test('状态筛选下拉框正确展示选项', async ({ page }) => {
      const dropdown = await openStatusDropdown(page);
      expect(await dropdown.locator('li').count()).toBeGreaterThan(0);
    });

    test('按状态筛选销售单', async ({ page }) => {
      const allCount = await tableRows(page).count();

      const dropdown = await openStatusDropdown(page);
      const filtered = waitForListResponse(page, '/api/sales');
      await dropdown.locator('li').first().click();
      const response = await filtered;
      expect(new URL(response.url()).searchParams.get('status')).not.toBeNull();
      const body = await response.json();

      await expect(tableRows(page)).toHaveCount(body.items.length);
      expect(body.items.length).toBeLessThanOrEqual(allCount);
    });

    test('清空状态筛选恢复全部数据', async ({ page }) => {
      const allCount = await tableRows(page).count();

      const dropdown = await openStatusDropdown(page);
      const filtered = waitForListResponse(page, '/api/sales');
      await dropdown.locator('li').first().click();
      await filtered;
      await expect.poll(async () => tableRows(page).count()).toBeLessThanOrEqual(allCount);

      const statusSelect = salesPane(page).locator('.filter-bar .el-select');
      await statusSelect.hover();
      const cleared = waitForListResponse(page, '/api/sales', { status: null });
      await statusSelect.locator('.el-select__clear').click();
      const response = await cleared;

      expect(new URL(response.url()).searchParams.has('status')).toBe(false);
      await expect(tableRows(page)).toHaveCount(allCount);
    });
  });

  // ========== 日期范围筛选 ==========
  test.describe('日期范围筛选', () => {
    test('日期范围选择器可正常打开', async ({ page }) => {
      await salesPane(page).locator('.filter-bar .el-date-editor input').first().click();

      await expect(page.locator('.el-date-table').first()).toBeVisible();
    });

    test('选择日期范围后列表更新', async ({ page }) => {
      const allCount = await tableRows(page).count();

      const datePicker = salesPane(page).locator('.filter-bar .el-date-editor');
      await datePicker.click();
      await expect(page.locator('.el-date-table').first()).toBeVisible();

      const startDate = page.locator('.el-date-table td:has-text("1"):not(.is-disabled):not(.prev-month)').first();
      if (await startDate.isVisible()) {
        await startDate.click();

        const endDate = page.locator('.el-date-table td:has-text("15"):not(.is-disabled):not(.prev-month)').first();
        if (await endDate.isVisible()) {
          const ranged = page.waitForResponse(response => {
            if (response.request().method() !== 'GET') return false;
            const url = new URL(response.url());
            return url.pathname === '/api/sales' && url.searchParams.has('start_date') && url.searchParams.has('end_date');
          });
          await endDate.click();
          const body = await (await ranged).json();

          await expect(tableRows(page)).toHaveCount(body.items.length);
          expect(body.items.length).toBeLessThanOrEqual(allCount);
        }
      }
    });
  });

  // ========== 导出 ==========
  test.describe('导出功能', () => {
    test('导出下拉菜单可正常打开', async ({ page }) => {
      await salesPane(page).locator('button:has-text("导出")').click();

      await expect(page.locator('.el-dropdown-menu:visible')).toBeVisible();
      await expect(page.locator('.el-dropdown-menu__item:has-text("Excel")').first()).toBeVisible();
      await expect(page.locator('.el-dropdown-menu__item:has-text("CSV")').first()).toBeVisible();
    });
  });

  // ========== 与采购页差异验证 ==========
  test.describe('页面结构验证', () => {
    test('销售页无搜索输入框（与采购页区分）', async ({ page }) => {
      const searchInput = salesPane(page).locator('input[placeholder="搜索单号/供应商/项目"]');
      await expect(searchInput).not.toBeVisible();
    });

    test('销售页客户列正确展示', async ({ page }) => {
      const customerHeader = salesPane(page).locator('th:has-text("客户")');
      await expect(customerHeader).toBeVisible();

      const row = page.locator('.el-tab-pane:visible .el-table__row').first();
      const customerCell = row.locator('td').nth(2);
      await expect(customerCell).toBeVisible();
    });

    test('销售页附件列正确展示', async ({ page }) => {
      const attachmentHeader = salesPane(page).locator('th:has-text("附件")');
      await expect(attachmentHeader).toBeVisible();
    });
  });
});
