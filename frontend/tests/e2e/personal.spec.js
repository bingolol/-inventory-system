import { test, expect } from '@playwright/test';
import { loadIsolatedRuntime } from '../support/isolated-runtime.js';
const runtime = loadIsolatedRuntime();

const getAuth = async (page) => page.evaluate(() => ({
  token: localStorage.getItem('auth_access_token'),
  accountId: localStorage.getItem('auth_account_id')
}));

const apiHeaders = (auth) => ({
  'Authorization': `Bearer ${auth.token}`,
  'X-Account-ID': String(runtime.personal_account_id),
  'X-Instance-ID': runtime.identity.instance_id,
  'X-Operator': 'user',
  'Content-Type': 'application/json'
});

const cleanupPersonalTransactions = async (page) => {
  const auth = await getAuth(page);
  const listRes = await page.request.get(`${runtime.backend_url}/api/personal?page=1&page_size=1000`, {
    headers: apiHeaders(auth)
  });
  if (!listRes.ok()) return;
  const listData = await listRes.json();
  for (const item of listData.items || []) {
    await page.request.delete(`${runtime.backend_url}/api/personal/${item.id}`, {
      headers: apiHeaders(auth)
    });
  }
};

const createPersonalTransaction = async (page, data) => {
  const auth = await getAuth(page);
  const res = await page.request.post(`${runtime.backend_url}/api/personal`, {
    headers: apiHeaders(auth),
    data
  });
  if (!res.ok()) {
    const text = await res.text().catch(() => '');
    expect(res.ok(), `创建个人收支失败: ${res.status()} ${text}`).toBeTruthy();
  }
  return res;
};

test.describe('个人收支', () => {
  test.beforeEach(async ({ page }) => {
    // 流水账数据按个人账本隔离：页面默认停在公司账本时会读到空列表，
    // 先把当前账本切到隔离的个人账本，页面请求与下方接口造数才是同一账本。
    await page.goto('/personal');
    await page.evaluate(id => localStorage.setItem('currentAccountId', String(id)), runtime.personal_account_id);

    // 清理历史测试数据并创建一条干净的测试记录
    await cleanupPersonalTransactions(page);
    const today = new Date().toISOString().split('T')[0];
    await createPersonalTransaction(page, {
      type: 'expense',
      amount: 12.5,
      date: today,
      category: '餐饮',
      description: 'E2E测试数据'
    });

    const reloadedList = page.waitForResponse(res => res.url().includes('/api/personal?'));
    await page.reload();
    await reloadedList;
    await page.waitForSelector('.el-table__row', { timeout: 10000 });
  });

  // ========== 列表展示 ==========
  test.describe('列表展示', () => {
    test('收支列表正确展示后端数据', async ({ page }) => {
      const rows = await page.locator('.el-table__row').count();
      expect(rows).toBeGreaterThan(0);

      await expect(page.locator('th:has-text("日期")')).toBeVisible();
      await expect(page.locator('th:has-text("类型")')).toBeVisible();
      await expect(page.locator('th:has-text("分类")')).toBeVisible();
      await expect(page.locator('th:has-text("金额")')).toBeVisible();
      await expect(page.locator('th:has-text("备注")')).toBeVisible();
      await expect(page.locator('th:has-text("操作")')).toBeVisible();
    });

    test('第一行数据包含有效内容', async ({ page }) => {
      const firstRow = page.locator('.el-table__row').first();
      const rowText = await firstRow.textContent();
      expect(rowText?.trim().length).toBeGreaterThan(5);
    });

    test('金额显示包含货币符号', async ({ page }) => {
      const firstRow = page.locator('.el-table__row').first();
      const amountCell = firstRow.locator('td').nth(3);
      const amountText = await amountCell.textContent();
      expect(amountText?.trim()).toMatch(/^[+-]¥[\d,.]+$/);
    });

    test('日期格式正确', async ({ page }) => {
      const firstRow = page.locator('.el-table__row').first();
      const dateCell = firstRow.locator('td').nth(0);
      const dateText = await dateCell.textContent();
      expect(dateText?.trim()).toMatch(/^\d{4}-\d{2}-\d{2}/);
    });

    test('类型标签显示正确', async ({ page }) => {
      const firstRow = page.locator('.el-table__row').first();
      const typeCell = firstRow.locator('td').nth(1);
      const typeText = await typeCell.textContent();
      expect(typeText?.trim()).toMatch(/^(收入|支出)$/);
    });
  });

  // ========== 汇总卡片 ==========
  test.describe('汇总卡片', () => {
    test('本月收入卡片显示', async ({ page }) => {
      const incomeCard = page.locator('.stat-mini').filter({ hasText: '本月收入' });
      await expect(incomeCard.locator('.stat-mini-label')).toHaveText('本月收入');
      await expect(incomeCard.locator('.stat-mini-value')).toContainText('¥');
    });

    test('本月支出卡片显示', async ({ page }) => {
      const expenseCard = page.locator('.stat-mini').filter({ hasText: '本月支出' });
      await expect(expenseCard.locator('.stat-mini-label')).toHaveText('本月支出');
      await expect(expenseCard.locator('.stat-mini-value')).toContainText('¥');
    });

    test('本月结余卡片显示', async ({ page }) => {
      const balanceCard = page.locator('.stat-mini').filter({ hasText: '本月结余' });
      await expect(balanceCard.locator('.stat-mini-label')).toHaveText('本月结余');
      await expect(balanceCard.locator('.stat-mini-value')).toContainText('¥');
    });
  });

  // ========== 筛选功能 ==========
  test.describe('筛选功能', () => {
    test('按类型筛选收支', async ({ page }) => {
      const allCount = await page.locator('.el-table__row').count();

      const typeSelect = page.locator('.el-select:has-text("类型筛选")');
      await typeSelect.click();
      // 使用 .last() 避免 strict mode 冲突
      const incomeOption = page.locator('.el-select-dropdown:visible').last().locator('li').filter({ hasText: '收入' });
      await expect(incomeOption).toBeVisible();
      const filtered = page.waitForResponse(res => res.url().includes('/api/personal?') && res.url().includes('type=income'));
      await incomeOption.click();
      await filtered;

      const filteredCount = await page.locator('.el-table__row').count();
      expect(filteredCount).toBeGreaterThanOrEqual(0);
      expect(filteredCount).toBeLessThanOrEqual(allCount);
    });

    test('按分类筛选收支', async ({ page }) => {
      const allCount = await page.locator('.el-table__row').count();

      const categorySelect = page.locator('.el-select:has-text("分类筛选")');
      await categorySelect.click();
      const dropdown = page.locator('.el-select-dropdown:visible').last();
      const options = dropdown.locator('li');
      await expect(options.first()).toBeVisible();
      const optionCount = await options.count();

      if (optionCount > 0) {
        const filtered = page.waitForResponse(res => res.url().includes('/api/personal?') && res.url().includes('category='));
        await options.first().click();
        await filtered;

        const filteredCount = await page.locator('.el-table__row').count();
        expect(filteredCount).toBeGreaterThanOrEqual(0);
        expect(filteredCount).toBeLessThanOrEqual(allCount);
      }
    });

    test('按日期范围筛选收支', async ({ page }) => {
      const allCount = await page.locator('.el-table__row').count();

      const datePicker = page.locator('.el-date-editor--daterange');
      await datePicker.click();

      // 选择本月1号到今天
      const today = new Date();
      const day = String(today.getDate()).padStart(2, '0');

      const startCell = page.locator(`.el-date-table td:has-text("1"):not(.is-disabled):not(.prev-month):not(.next-month)`).first();
      await expect(startCell).toBeVisible();
      await startCell.click();

      const endCell = page.locator(`.el-date-table td:has-text("${day}"):not(.is-disabled):not(.prev-month):not(.next-month)`).first();
      await expect(endCell).toBeVisible();
      await endCell.click();

      await page.keyboard.press('Escape');

      const filtered = page.waitForResponse(res => res.url().includes('/api/personal?') && res.url().includes('start_date='));
      await page.locator('button:has-text("查询")').click();
      await filtered;

      const filteredCount = await page.locator('.el-table__row').count();
      expect(filteredCount).toBeGreaterThanOrEqual(0);
      expect(filteredCount).toBeLessThanOrEqual(allCount);
    });

    test('组合筛选收支', async ({ page }) => {
      const allCount = await page.locator('.el-table__row').count();

      const typeSelect = page.locator('.el-select:has-text("类型筛选")');
      await typeSelect.click();

      // 使用 .last() 避免 strict mode 冲突
      const expenseOption = page.locator('.el-select-dropdown:visible').last().locator('li').filter({ hasText: '支出' });
      await expect(expenseOption).toBeVisible();
      await expenseOption.click();

      const queried = page.waitForResponse(res => res.url().includes('/api/personal?') && res.url().includes('type=expense'));
      await page.locator('button:has-text("查询")').click();
      await queried;

      const filteredCount = await page.locator('.el-table__row').count();
      expect(filteredCount).toBeGreaterThanOrEqual(0);
      expect(filteredCount).toBeLessThanOrEqual(allCount);
    });
  });

  // ========== 筛选合计 ==========
  test.describe('筛选合计', () => {
    test('筛选合计显示收入和支出', async ({ page }) => {
      const summaryArea = page.locator('div').filter({ hasText: /^筛选合计：/ }).first();
      await expect(summaryArea).toBeVisible();
      await expect(summaryArea).toContainText('收入');
      await expect(summaryArea).toContainText('支出');
      await expect(summaryArea).toContainText('结余');
    });
  });

  // ========== 分页功能 ==========
  test.describe('分页功能', () => {
    test('切换页码加载不同数据', async ({ page }) => {
      // 个人账本每条用例前都被 cleanupPersonalTransactions 清空，环境级预置到不了这里，
      // 翻页所需的行数只能在本用例内补足（10 条/页 → 需要 11 行）
      const today = new Date().toISOString().split('T')[0];
      for (let index = 0; index < 10; index += 1) {
        await createPersonalTransaction(page, {
          type: 'expense',
          amount: 1 + index * 0.5,
          date: today,
          category: '餐饮',
          description: `E2E翻页数据${index + 1}`,
        });
      }

      // 先切换到10条/页确保有多页数据
      await page.locator('.el-pagination .el-select').click();
      const dropdown = page.locator('.el-select-dropdown:visible').last();
      const size10 = dropdown.locator('.el-select-dropdown__item').filter({ hasText: /^10条\/页$/ });
      await expect(size10).toBeVisible();
      const resized = page.waitForResponse(res => res.url().includes('/api/personal?') && res.url().includes('page_size=10'));
      await size10.click();
      await resized;

      const page2 = page.locator('.el-pager li').nth(1);
      await expect(page2).toBeVisible();
      const firstRowText = await page.locator('.el-table__row').first().textContent();
      const page2Loaded = page.waitForResponse(res => res.url().includes('/api/personal?') && res.url().includes('page=2'));
      await page2.click();
      await page2Loaded;
      await expect.poll(async () => page.locator('.el-table__row').first().textContent()).not.toBe(firstRowText);
    });

    test('修改每页条数', async ({ page }) => {
      const rowsBefore = await page.locator('.el-table__row').count();

      await page.locator('.el-pagination .el-select').click();

      // 使用精确匹配避免 strict mode
      const size10 = page.locator('.el-select-dropdown:visible').last().locator('.el-select-dropdown__item').filter({ hasText: /^10条\/页$/ });
      await expect(size10).toBeVisible();
      const resized = page.waitForResponse(res => res.url().includes('/api/personal?') && res.url().includes('page_size=10'));
      await size10.click();
      await resized;
      await expect(page.locator('.el-pagination .el-select')).toContainText('10条/页');

      const rowsAfter = await page.locator('.el-table__row').count();
      expect(rowsAfter).toBeLessThanOrEqual(10);
      expect(rowsAfter).toBeLessThanOrEqual(rowsBefore);
    });
  });

  // ========== 新增记录 ==========
  test.describe('新增记录', () => {
    test('打开记一笔对话框', async ({ page }) => {
      await page.locator('button:has-text("记一笔")').click();
      await expect(page.locator('.el-dialog')).toBeVisible();
      await expect(page.locator('.el-dialog__title')).toContainText('记一笔');
    });

    test('关闭记一笔对话框', async ({ page }) => {
      await page.locator('button:has-text("记一笔")').click();
      await expect(page.locator('.el-dialog')).toBeVisible();

      await page.locator('.el-dialog__footer button:has-text("取消")').click();
      await expect(page.locator('.el-dialog')).not.toBeVisible();
    });

    test('表单默认选中支出类型', async ({ page }) => {
      await page.locator('button:has-text("记一笔")').click();
      await expect(page.locator('.el-dialog')).toBeVisible();

      const expenseRadio = page.locator('.el-dialog .el-radio-button:has-text("支出")');
      await expect(expenseRadio).toHaveClass(/is-active/);
    });

    test('新增记录成功', async ({ page }) => {
      const timestamp = Date.now();
      await page.locator('button:has-text("记一笔")').click();
      await expect(page.locator('.el-dialog')).toBeVisible();

      const dialog = page.locator('.el-dialog');
      await dialog.locator('.el-input-number input').fill('88.88');
      await dialog.locator('.el-select').click();
      await page.locator('.el-select-dropdown:visible').last().locator('li').first().click();
      await dialog.locator('.el-textarea textarea').fill(`新增测试-${timestamp}`);

      await dialog.locator('.el-dialog__footer button:has-text("保存")').click();
      await expect(page.locator('.el-message--success').filter({ hasText: '记录成功' })).toBeVisible({ timeout: 5000 });
      await expect(dialog).not.toBeVisible();

      await expect(page.locator('.el-table__row').filter({ hasText: `新增测试-${timestamp}` })).toBeVisible();
    });
  });

  // ========== 编辑记录 ==========
  test.describe('编辑记录', () => {
    test('打开编辑对话框', async ({ page }) => {
      await page.locator('.el-table__row').first().locator('button:has-text("编辑")').click();
      await expect(page.locator('.el-dialog')).toBeVisible();
      await expect(page.locator('.el-dialog__title')).toContainText('编辑记录');
    });

    test('关闭编辑对话框', async ({ page }) => {
      await page.locator('.el-table__row').first().locator('button:has-text("编辑")').click();
      await expect(page.locator('.el-dialog')).toBeVisible();

      await page.locator('.el-dialog__footer button:has-text("取消")').click();
      await expect(page.locator('.el-dialog')).not.toBeVisible();
    });

    test('编辑记录保存成功', async ({ page }) => {
      const timestamp = Date.now();
      await page.locator('.el-table__row').first().locator('button:has-text("编辑")').click();

      const dialog = page.locator('.el-dialog');
      await expect(dialog).toBeVisible();

      const textarea = dialog.locator('.el-textarea textarea');
      await textarea.clear();
      await textarea.fill(`编辑后-${timestamp}`);

      await dialog.locator('.el-dialog__footer button:has-text("保存")').click();
      await expect(page.locator('.el-message--success').filter({ hasText: '更新成功' })).toBeVisible({ timeout: 5000 });
      await expect(dialog).not.toBeVisible();

      await expect(page.locator('.el-table__row').first()).toContainText(`编辑后-${timestamp}`);
    });
  });

  // ========== 删除记录 ==========
  test.describe('删除记录', () => {
    test('点击删除按钮显示确认', async ({ page }) => {
      await page.locator('.el-table__row').first().locator('button:has-text("删除")').click();
      await expect(page.locator('.el-popconfirm')).toBeVisible();
    });

    test('取消删除操作', async ({ page }) => {
      const firstRow = page.locator('.el-table__row').first();
      const firstDesc = await firstRow.locator('td').nth(4).textContent();

      await firstRow.locator('button:has-text("删除")').click();
      await expect(page.locator('.el-popconfirm')).toBeVisible();

      await page.locator('.el-popconfirm button:has-text("取消")').click();
      await expect(firstRow).toContainText(firstDesc?.trim() || '');
    });

    test('确认删除记录', async ({ page }) => {
      const timestamp = Date.now();
      // 先新增一条专门用于删除的记录
      await page.locator('button:has-text("记一笔")').click();
      const dialog = page.locator('.el-dialog');
      await dialog.locator('.el-input-number input').fill('66.66');
      await dialog.locator('.el-select').click();
      await page.locator('.el-select-dropdown:visible').last().locator('li').first().click();
      await dialog.locator('.el-textarea textarea').fill(`待删除-${timestamp}`);
      await dialog.locator('.el-dialog__footer button:has-text("保存")').click();
      await expect(page.locator('.el-message--success').filter({ hasText: '记录成功' })).toBeVisible({ timeout: 5000 });

      const targetRow = page.locator('.el-table__row').filter({ hasText: `待删除-${timestamp}` }).first();
      await expect(targetRow).toBeVisible();
      await targetRow.locator('button:has-text("删除")').click();
      await expect(page.locator('.el-popconfirm')).toBeVisible();

      await page.locator('.el-popconfirm button:has-text("确定")').click();
      await expect(page.locator('.el-message--success').filter({ hasText: '已删除' })).toBeVisible({ timeout: 5000 });

      await expect(page.locator('.el-table__body')).not.toContainText(`待删除-${timestamp}`);
    });
  });

  // ========== 图表 ==========
  test.describe('图表展示', () => {
    test('分类统计图表显示', async ({ page }) => {
      const categoryChart = page.locator('.el-card:has-text("分类统计")');
      await expect(categoryChart).toBeVisible();
    });

    test('月度趋势图表显示', async ({ page }) => {
      const monthlyChart = page.locator('.el-card:has-text("月度趋势")');
      await expect(monthlyChart).toBeVisible();
    });

    test('切换分类统计图表类型', async ({ page }) => {
      const categoryChart = page.locator('.el-card:has-text("分类统计")');

      const incomeRadio = categoryChart.locator('.el-radio-button:has-text("收入")');
      await incomeRadio.click();

      await expect(incomeRadio).toHaveClass(/is-active/);
    });

    test('切换月度趋势图表类型', async ({ page }) => {
      const monthlyChart = page.locator('.el-card:has-text("月度趋势")');

      const expenseRadio = monthlyChart.locator('.el-radio-button:has-text("支出")');
      await expenseRadio.click();

      await expect(expenseRadio).toHaveClass(/is-active/);
    });
  });
});
