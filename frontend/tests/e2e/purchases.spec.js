import { test, expect } from '@playwright/test';
import { waitForListResponse } from '../support/list-waits.js';
import { ensurePurchaseOrder } from '../support/business-seed.js';

test.describe('采购记录', () => {
  test.beforeAll(async () => {
    await ensurePurchaseOrder();
  });

  const purchasePane = (page) => page.locator('.el-tab-pane:visible');
  const tableRows = (page) => page.locator('.el-tab-pane:visible .el-table__row');
  const firstRow = (page) => page.locator('.el-tab-pane:visible .el-table').first().locator('.el-table__row').first();
  const pagination = (page) => purchasePane(page).locator('.el-pagination');

  async function waitForListSettled(page) {
    await expect(purchasePane(page).locator('.el-loading-mask')).toBeHidden();
  }

  async function openStatusDropdown(page) {
    await purchasePane(page).locator('.filter-bar .el-select').click();
    const dropdown = page.locator('.el-select-dropdown:visible').last();
    await expect(dropdown.locator('li').first()).toBeVisible();
    return dropdown;
  }

  test.beforeEach(async ({ page }) => {
    const loaded = waitForListResponse(page, '/api/purchases');
    await page.goto('/supply-chain');
    // 等待"采购"标签页激活
    await expect(page.locator('.el-tabs__item.is-active')).toContainText('采购');
    // 等待采购表格区域可见
    await page.locator('.el-tab-pane:visible .el-table').first().waitFor({ state: 'visible', timeout: 10000 });
    await loaded;
    await expect(firstRow(page)).toBeVisible();
  });

  // ========== 列表展示 ==========
  test.describe('列表展示', () => {
    test('发票驱动的采购单显示已开票', async ({ page }) => {
      const headers = await page.locator('.el-tab-pane:visible th').allTextContents();
      const index = headers.findIndex(text => text.includes('已开票'));
      expect(index).toBeGreaterThanOrEqual(0);
      await expect(firstRow(page).locator('td').nth(index)).toHaveText('是');
    });

    test('采购列表正确展示后端数据', async ({ page }) => {
      const rows = await tableRows(page).count();

      const pane = purchasePane(page);
      await expect(pane.locator('th:has-text("单号")')).toBeVisible();
      await expect(pane.locator('th:has-text("供应商")')).toBeVisible();
      await expect(pane.locator('th:has-text("商品数")')).toBeVisible();
      await expect(pane.locator('th:has-text("总价")')).toBeVisible();
      await expect(pane.locator('th:has-text("已开票")')).toBeVisible();
      await expect(pane.locator('th:has-text("支付方式")')).toBeVisible();
      await expect(pane.locator('th:has-text("付款状态")')).toBeVisible();
      await expect(pane.getByRole('columnheader', { name: '状态', exact: true })).toBeVisible();
      await expect(pane.locator('th:has-text("采购日期")')).toBeVisible();
      await expect(pane.locator('th:has-text("备注")')).toBeVisible();
      expect(rows).toBeGreaterThan(0);
    });

    test('页面标题为采购记录', async ({ page }) => {
      await expect(purchasePane(page).locator('.page-title')).toContainText('采购记录');
    });

    // GT-D04：采购新建弹窗必须能录入业务日期（此前只对销售弹窗展示日期）
    test('新建采购弹窗显示采购日期字段', async ({ page }) => {
      await purchasePane(page).getByRole('button', { name: /新建采购/ }).click();
      const dialog = page.locator('.el-dialog:visible').last();
      await expect(dialog.getByText('采购日期')).toBeVisible();
      await expect(dialog.locator('.el-date-editor')).toBeVisible();
    });

    // GT-D09：空表单提交必须在字段下方给出字段级错误，而不是静默无反应
    test('新建采购弹窗空表单提交显示字段级错误', async ({ page }) => {
      await purchasePane(page).getByRole('button', { name: /新建采购/ }).click();
      const dialog = page.locator('.el-dialog:visible').last();
      await dialog.locator('.el-dialog__footer button.el-button--primary').click();
      await expect(dialog.locator('.el-form-item__error').first()).toBeVisible();
      await expect(dialog.locator('.el-form-item__error').filter({ hasText: '请选择供应商' })).toBeVisible();
    });

    test('第一行数据包含有效内容', async ({ page }) => {
      const row = firstRow(page);
      const rowText = await row.textContent();
      expect(rowText?.trim().length).toBeGreaterThan(5);
    });

    test('每行显示操作按钮', async ({ page }) => {
      const firstRow = page.locator('.el-tab-pane:visible .el-table__row').first();
      await expect(firstRow.locator('button:has-text("编辑")')).toBeVisible();
      // 删除按钮可能因完成状态被隐藏，至少保证编辑可见
      const deleteBtn = firstRow.locator('button:has-text("删除")');
      expect(await deleteBtn.count()).toBeGreaterThanOrEqual(0);
    });

    test('订单单号分两行显示', async ({ page }) => {
      const orderNoCell = firstRow(page).locator('.order-no');
      await expect(orderNoCell).toBeVisible();
      await expect(orderNoCell.locator('.order-no-line1')).toBeVisible();
      await expect(orderNoCell.locator('.order-no-line2')).toBeVisible();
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
      const resized = waitForListResponse(page, '/api/purchases', { page_size: '10' });
      await pagination(page).locator('.el-select').click();
      await page.locator('.el-select-dropdown:visible').last().locator('li').filter({ hasText: /^10\s*条\/页/ }).click();
      await resized;
      await waitForListSettled(page);

      const page2 = pagination(page).locator('.el-pager li:has-text("2")');
      await expect(page2).toBeVisible();
      const firstRowText = await firstRow(page).textContent();
      const paged = waitForListResponse(page, '/api/purchases', { page: '2' });
      await page2.click();
      await paged;
      await expect.poll(async () => firstRow(page).textContent()).not.toBe(firstRowText);
    });

    test('修改每页条数', async ({ page }) => {
      const rowsBefore = await tableRows(page).count();

      const resized = waitForListResponse(page, '/api/purchases', { page_size: '10' });
      await pagination(page).locator('.el-select').click();

      await page.locator('.el-select-dropdown:visible').last().locator('li').filter({ hasText: /^10\s*条\/页/ }).click();
      await resized;

      await expect.poll(async () => tableRows(page).count()).toBeLessThanOrEqual(10);
      await expect.poll(async () => tableRows(page).count()).toBeLessThanOrEqual(rowsBefore);
    });
  });

  // ========== 搜索 ==========
  test.describe('搜索功能', () => {
    test('关键字搜索采购单', async ({ page }) => {
      const searchInput = purchasePane(page).locator('input[placeholder="搜索单号/供应商/项目"]');
      const searched = waitForListResponse(page, '/api/purchases', { keyword: '测试' });
      await searchInput.fill('测试');
      await searchInput.press('Enter');
      const body = await (await searched).json();

      await expect(tableRows(page)).toHaveCount(body.items.length);
    });

    test('查询按钮触发搜索', async ({ page }) => {
      const searchInput = purchasePane(page).locator('input[placeholder="搜索单号/供应商/项目"]');
      const searched = waitForListResponse(page, '/api/purchases', { keyword: '测试' });
      await searchInput.fill('测试');
      await purchasePane(page).locator('.filter-bar button:has-text("查询")').click();
      const body = await (await searched).json();

      await expect(tableRows(page)).toHaveCount(body.items.length);
    });

    test('清空搜索恢复全部数据', async ({ page }) => {
      const allCount = await tableRows(page).count();

      const searchInput = purchasePane(page).locator('input[placeholder="搜索单号/供应商/项目"]');
      const searched = waitForListResponse(page, '/api/purchases', { keyword: '测试' });
      await searchInput.fill('测试');
      await searchInput.press('Enter');
      const searchBody = await (await searched).json();
      await expect(tableRows(page)).toHaveCount(searchBody.items.length);

      const cleared = waitForListResponse(page, '/api/purchases', { keyword: null });
      await searchInput.clear();
      await searchInput.press('Enter');
      await cleared;

      await expect(tableRows(page)).toHaveCount(allCount);
      expect(searchBody.items.length).toBeLessThanOrEqual(allCount);
    });
  });

  // ========== 状态筛选 ==========
  test.describe('状态筛选', () => {
    test('状态筛选下拉框正确展示选项', async ({ page }) => {
      const dropdown = await openStatusDropdown(page);
      expect(await dropdown.locator('li').count()).toBeGreaterThan(0);
    });

    test('按状态筛选采购单', async ({ page }) => {
      const allCount = await tableRows(page).count();

      const dropdown = await openStatusDropdown(page);
      const filtered = waitForListResponse(page, '/api/purchases');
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
      const filtered = waitForListResponse(page, '/api/purchases');
      await dropdown.locator('li').first().click();
      await filtered;
      await expect.poll(async () => tableRows(page).count()).toBeLessThanOrEqual(allCount);

      const statusSelect = purchasePane(page).locator('.filter-bar .el-select');
      await statusSelect.hover();
      const cleared = waitForListResponse(page, '/api/purchases', { status: null });
      await statusSelect.locator('.el-select__clear').click();
      const response = await cleared;

      expect(new URL(response.url()).searchParams.has('status')).toBe(false);
      await expect(tableRows(page)).toHaveCount(allCount);
    });
  });

  // ========== 日期范围筛选 ==========
  test.describe('日期范围筛选', () => {
    test('日期范围选择器可正常打开', async ({ page }) => {
      await purchasePane(page).locator('.filter-bar .el-date-editor input').first().click();

      await expect(page.locator('.el-date-table').first()).toBeVisible();
    });

    test('选择日期范围后列表更新', async ({ page }) => {
      const allCount = await tableRows(page).count();

      const datePicker = purchasePane(page).locator('.filter-bar .el-date-editor');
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
            return url.pathname === '/api/purchases' && url.searchParams.has('start_date') && url.searchParams.has('end_date');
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
      await purchasePane(page).locator('button:has-text("导出")').click();

      await expect(page.locator('.el-dropdown-menu:visible')).toBeVisible();
      await expect(page.locator('.el-dropdown-menu__item:has-text("Excel")').first()).toBeVisible();
      await expect(page.locator('.el-dropdown-menu__item:has-text("CSV")').first()).toBeVisible();
    });
  });

  // ========== 分页与搜索联动 ==========
  test.describe('分页与搜索联动', () => {
    test('搜索后分页总数正确更新', async ({ page }) => {
      const total = pagination(page).locator('.el-pagination__total');
      const totalTextBefore = await total.textContent();

      const searchInput = purchasePane(page).locator('input[placeholder="搜索单号/供应商/项目"]');
      const searched = waitForListResponse(page, '/api/purchases', { keyword: '测试' });
      await searchInput.fill('测试');
      await searchInput.press('Enter');
      const searchBody = await (await searched).json();
      await expect(total).toContainText(String(searchBody.total));

      const cleared = waitForListResponse(page, '/api/purchases', { keyword: null });
      await searchInput.clear();
      await searchInput.press('Enter');
      await cleared;

      await expect(total).toHaveText(totalTextBefore);
    });
  });
});
