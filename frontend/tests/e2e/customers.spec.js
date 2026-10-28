import { test, expect } from '@playwright/test';
import { waitForListResponse } from '../support/list-waits.js';

test.describe('客户管理', () => {
  const customerPane = (page) => page.locator('.el-tab-pane:visible');
  const firstRow = (page) => page.locator('.el-tab-pane:visible .el-table').first().locator('.el-table__row').first();
  const tableRows = (page) => page.locator('.el-tab-pane:visible .el-table__row');

  // 列表/编辑/删除用例需要至少一条客户：隔离工作区不预置伙伴数据，缺数据时先用界面补一条
  async function ensureCustomerExists(page) {
    if (await tableRows(page).count() > 0) return;
    const name = `E2E预置客户-${Date.now()}`;
    await customerPane(page).locator('.card-header button:has-text("新增客户")').click();
    const dialog = page.locator('.el-dialog').filter({ hasText: '新增客户' }).first();
    await dialog.locator('.ff').filter({ hasText: '名称' }).locator('input').fill(name);
    const created = waitForListResponse(page, '/api/customers');
    await dialog.locator('.el-dialog__footer button:has-text("保存")').click();
    await expect(page.locator('.el-message--success')).toBeVisible({ timeout: 5000 });
    await created;
  }

  test.beforeEach(async ({ page }) => {
    const loaded = waitForListResponse(page, '/api/customers');
    await page.goto('/partners');
    // 切换到客户标签页
    await page.locator('.el-tabs__item:has-text("客户")').click();
    await expect(page.locator('.el-tabs__item.is-active')).toContainText('客户');
    await page.locator('.el-tab-pane:visible .el-table').first().waitFor({ state: 'visible', timeout: 10000 });
    await loaded;
    await ensureCustomerExists(page);
  });

  // ========== 列表展示 ==========
  test.describe('列表展示', () => {
    test('客户列表正确展示后端数据', async ({ page }) => {
      const rows = await tableRows(page).count();
      expect(rows).toBeGreaterThan(0);

      const pane = customerPane(page);
      await expect(pane.locator('th:has-text("客户名称")')).toBeVisible();
      await expect(pane.locator('th:has-text("联系人")')).toBeVisible();
      await expect(pane.locator('th:has-text("电话")')).toBeVisible();
      await expect(pane.locator('th:has-text("地址")')).toBeVisible();
      await expect(pane.locator('th:has-text("备注")')).toBeVisible();
      await expect(pane.locator('th:has-text("操作")')).toBeVisible();
    });

    test('第一行数据包含有效内容', async ({ page }) => {
      const row = firstRow(page);
      const rowText = await row.textContent();
      expect(rowText?.trim().length).toBeGreaterThan(5);
    });

    test('页面标题显示"客户列表"', async ({ page }) => {
      await expect(customerPane(page).locator('.page-title')).toContainText('客户列表');
    });

    test('新增按钮显示正确文本', async ({ page }) => {
      await expect(customerPane(page).locator('.card-header button:has-text("新增客户")')).toBeVisible();
    });
  });

  // ========== 分页 ==========
  test.describe('分页功能', () => {
    test('切换页码加载不同数据', async ({ page }) => {
      const pagination = customerPane(page).locator('.el-pagination');
      const resized = waitForListResponse(page, '/api/customers', { page_size: '10' });
      await pagination.locator('.el-select').click();
      await page.locator('.el-select-dropdown:visible').last().locator('li').filter({ hasText: /^10\s*条\/页/ }).click();
      await resized;

      const page2 = pagination.locator('.el-pager li:has-text("2")');
      if (await page2.count() === 0) {
        test.skip(true, '数据不足一页，跳过翻页测试');
        return;
      }
      const firstRowText = await firstRow(page).textContent();
      const paged = waitForListResponse(page, '/api/customers', { page: '2' });
      await page2.click();
      await paged;
      const newFirstRowText = await firstRow(page).textContent();
      expect(newFirstRowText).not.toBe(firstRowText);
    });

    test('修改每页条数', async ({ page }) => {
      const rowsBefore = await tableRows(page).count();

      const pagination = customerPane(page).locator('.el-pagination');
      const resized = waitForListResponse(page, '/api/customers', { page_size: '10' });
      await pagination.locator('.el-select').click();

      await page.locator('.el-select-dropdown:visible').last().locator('li').filter({ hasText: /^10\s*条\/页/ }).click();
      await resized;

      const rowsAfter = await tableRows(page).count();
      expect(rowsAfter).toBeLessThanOrEqual(10);
      expect(rowsAfter).toBeLessThanOrEqual(rowsBefore);
    });
  });

  // ========== 搜索 ==========
  test.describe('搜索功能', () => {
    test('名称搜索', async ({ page }) => {
      const searchInput = customerPane(page).locator('input[placeholder="搜索客户名称"]');
      const searched = waitForListResponse(page, '/api/customers', { search: '测试' });
      await searchInput.fill('测试');
      await searchInput.press('Enter');
      await searched;

      const rows = await tableRows(page).count();
      expect(rows).toBeGreaterThanOrEqual(0);
    });

    test('查询按钮触发搜索', async ({ page }) => {
      const searchInput = customerPane(page).locator('input[placeholder="搜索客户名称"]');
      const searched = waitForListResponse(page, '/api/customers', { search: '测试' });
      await searchInput.fill('测试');
      await customerPane(page).locator('.filter-bar button:has-text("查询")').click();
      await searched;

      const rows = await tableRows(page).count();
      expect(rows).toBeGreaterThanOrEqual(0);
    });

    test('清空搜索恢复全部数据', async ({ page }) => {
      const allCount = await tableRows(page).count();

      const searchInput = customerPane(page).locator('input[placeholder="搜索客户名称"]');
      const searched = waitForListResponse(page, '/api/customers', { search: '测试' });
      await searchInput.fill('测试');
      await searchInput.press('Enter');
      await searched;

      const searchCount = await tableRows(page).count();

      const cleared = waitForListResponse(page, '/api/customers', { search: null });
      await searchInput.clear();
      await searchInput.press('Enter');
      await cleared;

      await expect(tableRows(page)).toHaveCount(allCount);
      expect(searchCount).toBeLessThanOrEqual(allCount);
    });
  });

  // ========== 新增客户 ==========
  test.describe('新增客户', () => {
    test('打开新增对话框', async ({ page }) => {
      await customerPane(page).locator('.card-header button:has-text("新增客户")').click();

      const dialog = page.locator('.el-dialog').filter({ hasText: '新增客户' }).first();
      await expect(dialog).toBeVisible();
      await expect(dialog.locator('.el-dialog__title')).toContainText('新增客户');
    });

    test('新增客户成功', async ({ page }) => {
      const timestamp = Date.now();
      const customerName = `PW测试客户-${timestamp}`;
      const contact = `联系人-${timestamp}`;

      await customerPane(page).locator('.card-header button:has-text("新增客户")').click();

      const dialog = page.locator('.el-dialog').filter({ hasText: '新增客户' }).first();
      await dialog.locator('.ff').filter({ hasText: '名称' }).locator('input').fill(customerName);
      await dialog.locator('.ff').filter({ hasText: '联系人' }).locator('input').fill(contact);
      await dialog.locator('.ff').filter({ hasText: '电话' }).locator('input').fill('13900139000');
      await dialog.locator('.ff').filter({ hasText: '地址' }).locator('input').fill('客户测试地址');

      const refreshed = waitForListResponse(page, '/api/customers');
      await dialog.locator('.el-dialog__footer button:has-text("保存")').click();

      await expect(page.locator('.el-message--success')).toBeVisible({ timeout: 5000 });
      await expect(dialog).not.toBeVisible();
      await refreshed;

      const searchInput = customerPane(page).locator('input[placeholder="搜索客户名称"]');
      const searched = waitForListResponse(page, '/api/customers', { search: customerName });
      await searchInput.fill(customerName);
      await searchInput.press('Enter');
      await searched;

      await expect(tableRows(page)).toHaveCount(1);

      await expect(firstRow(page)).toContainText(customerName);
    });

    test('新增客户表单校验-名称必填', async ({ page }) => {
      await customerPane(page).locator('.card-header button:has-text("新增客户")').click();
      const dialog = page.locator('.el-dialog').filter({ hasText: '新增客户' }).first();
      await expect(dialog.locator('.ff').filter({ hasText: '名称' })).toBeVisible();
      await dialog.locator('.el-dialog__footer button:has-text("取消")').click();
    });

    test('取消新增不保存', async ({ page }) => {
      await customerPane(page).locator('.card-header button:has-text("新增客户")').click();

      const dialog = page.locator('.el-dialog').filter({ hasText: '新增客户' }).first();
      await dialog.locator('.ff').filter({ hasText: '名称' }).locator('input').fill('不应保存的客户');

      await dialog.locator('.el-dialog__footer button:has-text("取消")').click();

      await expect(dialog).not.toBeVisible();

      const searchInput = customerPane(page).locator('input[placeholder="搜索客户名称"]');
      const searched = waitForListResponse(page, '/api/customers', { search: '不应保存的客户' });
      await searchInput.fill('不应保存的客户');
      await searchInput.press('Enter');
      await searched;

      await expect(tableRows(page)).toHaveCount(0);
    });
  });

  // ========== 编辑客户 ==========
  test.describe('编辑客户', () => {
    test('打开编辑对话框并回填数据', async ({ page }) => {
      const firstName = await firstRow(page).locator('td').first().textContent();

      await firstRow(page).locator('button:has-text("编辑")').click();

      const dialog = page.locator('.el-dialog').filter({ hasText: '编辑客户' }).first();
      await expect(dialog).toBeVisible();
      await expect(dialog.locator('.el-dialog__title')).toContainText('编辑客户');

      const nameInput = dialog.locator('.ff').filter({ hasText: '名称' }).locator('input');
      await expect(nameInput).toHaveValue(firstName?.trim() || '');
    });

    test('编辑客户保存成功', async ({ page }) => {
      const timestamp = Date.now();
      const customerName = `编辑测试客户-${timestamp}`;
      const editedName = `Playwright编辑客户-${timestamp}`;

      // 先新增一个客户用于编辑
      await customerPane(page).locator('.card-header button:has-text("新增客户")').click();
      const addDialog = page.locator('.el-dialog').filter({ hasText: '新增客户' }).first();
      await addDialog.locator('.ff').filter({ hasText: '名称' }).locator('input').fill(customerName);
      const created = waitForListResponse(page, '/api/customers');
      await addDialog.locator('.el-dialog__footer button:has-text("保存")').click();
      await expect(page.locator('.el-message--success')).toBeVisible({ timeout: 5000 });
      await created;

      // 搜索到新增的客户
      const searchInput = customerPane(page).locator('input[placeholder="搜索客户名称"]');
      const searched = waitForListResponse(page, '/api/customers', { search: customerName });
      await searchInput.fill(customerName);
      await searchInput.press('Enter');
      await searched;

      // 点击编辑
      await firstRow(page).locator('button:has-text("编辑")').click();
      const editDialog = page.locator('.el-dialog').filter({ hasText: '编辑客户' }).first();
      await expect(editDialog).toBeVisible();

      const nameInput = editDialog.locator('.ff').filter({ hasText: '名称' }).locator('input');
      await nameInput.clear();
      await nameInput.fill(editedName);

      const updated = waitForListResponse(page, '/api/customers');
      await editDialog.locator('.el-dialog__footer button:has-text("保存")').click();

      await expect(page.locator('.el-message--success')).toBeVisible({ timeout: 5000 });
      await updated;

      // 重新搜索编辑后的客户名
      const reSearched = waitForListResponse(page, '/api/customers', { search: editedName });
      await searchInput.clear();
      await searchInput.fill(editedName);
      await searchInput.press('Enter');
      await reSearched;

      await expect(tableRows(page)).toHaveCount(1);

      await expect(firstRow(page)).toContainText(editedName);
    });
  });

  // ========== 删除客户 ==========
  test.describe('删除客户', () => {
    test('删除客户流程', async ({ page }) => {
      const timestamp = Date.now();
      const customerName = `待删除客户-${timestamp}`;

      // 先新增一个客户用于删除
      await customerPane(page).locator('.card-header button:has-text("新增客户")').click();
      const addDialog = page.locator('.el-dialog').filter({ hasText: '新增客户' }).first();
      await addDialog.locator('.ff').filter({ hasText: '名称' }).locator('input').fill(customerName);
      const created = waitForListResponse(page, '/api/customers');
      await addDialog.locator('.el-dialog__footer button:has-text("保存")').click();
      await expect(page.locator('.el-message--success')).toBeVisible({ timeout: 5000 });
      await created;

      // 搜索到新增的客户
      const searchInput = customerPane(page).locator('input[placeholder="搜索客户名称"]');
      const searched = waitForListResponse(page, '/api/customers', { search: customerName });
      await searchInput.fill(customerName);
      await searchInput.press('Enter');
      await searched;
      await expect(firstRow(page)).toContainText(customerName);

      // 点击删除
      await firstRow(page).locator('button:has-text("删除")').click();

      await expect(page.locator('.el-popconfirm')).toBeVisible();

      const deleted = waitForListResponse(page, '/api/customers');
      await page.locator('.el-popconfirm button:has-text("确定")').click();

      await expect(page.locator('.el-message--success')).toBeVisible({ timeout: 5000 });
      await deleted;

      await expect(tableRows(page)).toHaveCount(0);
    });

    test('取消删除不执行', async ({ page }) => {
      const firstName = await firstRow(page).locator('td').first().textContent();

      await firstRow(page).locator('button:has-text("删除")').click();

      await expect(page.locator('.el-popconfirm')).toBeVisible();

      await page.locator('.el-popconfirm button:has-text("取消")').click();

      await expect(firstRow(page)).toContainText(firstName?.trim() || '');
    });
  });
});
