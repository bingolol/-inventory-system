import { test, expect } from '@playwright/test';
import { waitForListResponse } from '../support/list-waits.js';

test.describe('发票管理', () => {
  const tableRows = (page) => page.locator('.el-table__row');

  async function selectFirstFilterOption(page, label) {
    const select = page.locator('.filter-bar .el-form-item:has-text("' + label + '") .el-select').first();
    await select.click();

    const dropdown = page.locator('.el-select-dropdown:visible').last();
    const options = dropdown.locator('li');
    await expect(options.first()).toBeVisible();
    const optionCount = await options.count();
    if (optionCount > 0) {
      await options.first().click();
      // 等当前下拉完全收起，避免下一次展开时命中正在消失的旧下拉项
      await expect(dropdown).toBeHidden();
    }
    return optionCount;
  }

  async function clickQuery(page) {
    const queried = waitForListResponse(page, '/api/invoices');
    await page.locator('button:has-text("查询")').click();
    const response = await queried;
    return { response, body: await response.json() };
  }

  test.beforeEach(async ({ page }) => {
    const loaded = waitForListResponse(page, '/api/invoices');
    await page.goto('/invoices');
    await loaded;
    await expect(page.locator('.el-table__row, .el-empty').first()).toBeVisible({ timeout: 10000 });
  });

  // ========== 页面加载 ==========
  test.describe('页面加载', () => {
    test('页面标题正确显示', async ({ page }) => {
      await expect(page.locator('.page-title')).toContainText('发票管理');
    });

    test('筛选表单区域正确展示', async ({ page }) => {
      const filterBar = page.locator('.filter-bar');
      await expect(filterBar).toBeVisible();
      await expect(filterBar.getByText('方向')).toBeVisible();
      await expect(filterBar.getByText('类型')).toBeVisible();
      await expect(filterBar.getByText('年份')).toBeVisible();
      await expect(filterBar.getByText('季度')).toBeVisible();
      await expect(filterBar.getByText('认证状态')).toBeVisible();
    });

    test('税务统计卡片正确展示', async ({ page }) => {
      const stats = page.locator('.inv-stats');
      await expect(stats).toBeVisible();
      await expect(stats.getByText('销项税额')).toBeVisible();
      await expect(stats.getByText('进项税额')).toBeVisible();
      await expect(stats.getByText('应纳税额')).toBeVisible();
    });
  });

  // ========== 列表展示 ==========
  test.describe('列表展示', () => {
    test('发票表格列头正确显示', async ({ page }) => {
      await expect(page.locator('th:has-text("发票号码")')).toBeVisible();
      await expect(page.locator('th:has-text("方向")')).toBeVisible();
      await expect(page.locator('th:has-text("类型")')).toBeVisible();
      await expect(page.locator('th:has-text("税率")')).toBeVisible();
      await expect(page.locator('th:has-text("不含税金额")')).toBeVisible();
      await expect(page.locator('th:has-text("税额")')).toBeVisible();
      await expect(page.locator('th:has-text("价税合计")')).toBeVisible();
      await expect(page.locator('th:has-text("对方名称")')).toBeVisible();
      await expect(page.locator('th:has-text("开票日期")')).toBeVisible();
      await expect(page.locator('th:has-text("认证状态")')).toBeVisible();
    });

    test('发票列表展示数据或空状态', async ({ page }) => {
      const rows = await tableRows(page).count();
      const empty = await page.locator('.el-empty').count();
      expect(rows + empty).toBeGreaterThan(0);
    });

    test('筛选合计区域正确展示', async ({ page }) => {
      const summaryArea = page.locator('div').filter({ hasText: '筛选合计' }).filter({ hasText: '不含税' }).first();
      await expect(summaryArea).toBeVisible();
      await expect(summaryArea).toContainText('税额');
      await expect(summaryArea).toContainText('价税合计');
    });

    test('分页组件正确展示', async ({ page }) => {
      await expect(page.locator('.el-pagination')).toBeVisible();
    });
  });

  // ========== 筛选功能 ==========
  test.describe('筛选功能', () => {
    test('按方向筛选发票', async ({ page }) => {
      const allCount = await tableRows(page).count();

      const optionCount = await selectFirstFilterOption(page, '方向');
      if (optionCount > 0) {
        const { response, body } = await clickQuery(page);

        expect(new URL(response.url()).searchParams.get('direction')).not.toBeNull();
        await expect(tableRows(page)).toHaveCount(body.items.length);
        expect(body.items.length).toBeLessThanOrEqual(allCount);
      }
    });

    test('按类型筛选发票', async ({ page }) => {
      const optionCount = await selectFirstFilterOption(page, '类型');
      if (optionCount > 0) {
        const { response, body } = await clickQuery(page);

        expect(new URL(response.url()).searchParams.get('invoice_type')).not.toBeNull();
        await expect(tableRows(page)).toHaveCount(body.items.length);
      }
    });

    test('按年份筛选发票', async ({ page }) => {
      const optionCount = await selectFirstFilterOption(page, '年份');
      if (optionCount > 0) {
        const { response, body } = await clickQuery(page);

        expect(new URL(response.url()).searchParams.get('year')).not.toBeNull();
        await expect(tableRows(page)).toHaveCount(body.items.length);
      }
    });

    test('按季度筛选发票', async ({ page }) => {
      const optionCount = await selectFirstFilterOption(page, '季度');
      if (optionCount > 0) {
        const { response, body } = await clickQuery(page);

        expect(new URL(response.url()).searchParams.get('quarter')).not.toBeNull();
        await expect(tableRows(page)).toHaveCount(body.items.length);
      }
    });

    test('按认证状态筛选发票', async ({ page }) => {
      const optionCount = await selectFirstFilterOption(page, '认证状态');
      if (optionCount > 0) {
        const { response, body } = await clickQuery(page);

        expect(new URL(response.url()).searchParams.get('certification_status')).not.toBeNull();
        await expect(tableRows(page)).toHaveCount(body.items.length);
      }
    });

    test('重置筛选恢复全部数据', async ({ page }) => {
      const allCount = await tableRows(page).count();

      await selectFirstFilterOption(page, '方向');
      await clickQuery(page);

      const reset = waitForListResponse(page, '/api/invoices');
      await page.locator('button:has-text("重置")').click();
      const response = await reset;
      const body = await response.json();

      expect(new URL(response.url()).searchParams.has('direction')).toBe(false);
      await expect(tableRows(page)).toHaveCount(allCount);
      expect(body.items.length).toBeLessThanOrEqual(allCount);
    });

    test('组合筛选条件', async ({ page }) => {
      await selectFirstFilterOption(page, '年份');
      await selectFirstFilterOption(page, '季度');

      const { response, body } = await clickQuery(page);
      const params = new URL(response.url()).searchParams;

      expect(params.get('year')).not.toBeNull();
      expect(params.get('quarter')).not.toBeNull();
      await expect(tableRows(page)).toHaveCount(body.items.length);
    });
  });

  // ========== 新增发票 ==========
  test.describe('新增发票', () => {
    test('打开新增发票对话框', async ({ page }) => {
      await page.locator('button:has-text("新增发票")').click();

      await expect(page.locator('.el-dialog').filter({ hasText: '新增发票' }).first()).toBeVisible();
      await expect(page.locator('.el-dialog__title:has-text("新增发票")')).toBeVisible();
    });

    test('新增发票对话框包含必要字段', async ({ page }) => {
      await page.locator('button:has-text("新增发票")').click();

      const dialog = page.locator('.el-dialog').filter({ hasText: '新增发票' }).first();
      await expect(dialog.locator('.el-form-item:has-text("发票号码")')).toBeVisible();
      await expect(dialog.locator('.el-form-item:has-text("方向")')).toBeVisible();
      await expect(dialog.locator('.el-form-item:has-text("类型")')).toBeVisible();
      await expect(dialog.locator('.el-form-item:has-text("对方名称")')).toBeVisible();
      await expect(dialog.locator('.el-form-item:has-text("开票日期")')).toBeVisible();
      await expect(dialog.locator('.el-form-item:has-text("税率")')).toBeVisible();
    });

    test('取消新增不保存', async ({ page }) => {
      await page.locator('button:has-text("新增发票")').click();

      const dialog = page.locator('.el-dialog').filter({ hasText: '新增发票' }).first();
      await dialog.locator('.el-form-item:has-text("发票号码") input').fill('TEST-001');

      await page.locator('.el-dialog__footer button:has-text("取消")').click();

      await expect(dialog).not.toBeVisible();
    });

    test('点击遮罩层关闭新增对话框', async ({ page }) => {
      await page.locator('button:has-text("新增发票")').click();

      const dialog = page.locator('.el-dialog').filter({ hasText: '新增发票' }).first();
      await expect(dialog).toBeVisible();

      await page.locator('.el-overlay').first().click({ position: { x: 10, y: 10 } });
      await expect(dialog).not.toBeVisible();
    });

    test('多税率发票留空税率并按整票税额保存', async ({ page }) => {
      const invoiceNo = `E2E-MULTI-${Date.now()}`;
      await page.locator('button:has-text("新增发票")').click();

      const dialog = page.locator('.el-dialog').filter({ hasText: '新增发票' }).first();
      await dialog.locator('.el-form-item', { hasText: '发票号码' }).locator('input').fill(invoiceNo);
      await dialog.locator('.el-form-item', { hasText: '对方名称' }).locator('input').fill('虚构多税率客户');
      const dateInput = dialog.locator('.el-form-item', { hasText: '开票日期' }).locator('input');
      await dateInput.fill('2026-10-20');
      await dateInput.press('Enter');

      await expect(dialog.locator('.multi-rate-hint')).toHaveText('多税率');
      await dialog.locator('.el-form-item', { hasText: '价税合计' }).locator('.el-input__inner').fill('219.00');
      await dialog.locator('.el-form-item', { hasText: '整票税额' }).locator('.el-input__inner').fill('19.00');

      const [saveResponse] = await Promise.all([
        page.waitForResponse(response =>
          response.url().endsWith('/api/invoices') && response.request().method() === 'POST'),
        dialog.getByRole('button', { name: '保存' }).click(),
      ]);
      expect(saveResponse.ok(), await saveResponse.text()).toBe(true);
      const saved = (await saveResponse.json()).data;
      expect(saved.tax_rate).toBeNull();
      expect(saved.amount_with_tax).toBe(219);
      await expect(dialog).toBeHidden();
    });
  });

  // ========== 红字发票 ==========
  test.describe('红字发票', () => {
    test('选择原票后展示逐行已红冲/剩余并可选具体原行', async ({ page }) => {
      await page.locator('button:has-text("红字发票")').click();
      const dialog = page.locator('.el-dialog').filter({ hasText: '红字发票录入' }).first();
      await expect(dialog).toBeVisible();

      const originalSelect = dialog.locator('.el-form-item', { hasText: '原蓝票' }).locator('.el-select');
      await originalSelect.click();
      const options = page.locator('.el-select-dropdown:visible li');
      await expect(options.first()).toBeVisible();
      const [detailResponse] = await Promise.all([
        page.waitForResponse(response =>
          /\/api\/invoices\/\d+$/.test(new URL(response.url()).pathname)
          && response.request().method() === 'GET'),
        options.first().click(),
      ]);
      expect(detailResponse.ok(), await detailResponse.text()).toBe(true);

      await expect(dialog.locator('.red-summary')).toContainText('已入账红冲');
      await expect(dialog.locator('.red-summary')).toContainText('未红冲');
      const linesTable = dialog.locator('.red-lines');
      await expect(linesTable.locator('th:has-text("已红冲")')).toBeVisible();
      await expect(linesTable.locator('th:has-text("剩余可冲")')).toBeVisible();
      const rows = linesTable.locator('.el-table__row');
      await expect(rows.first()).toBeVisible();
      await expect(rows.first()).toContainText('件 / ¥');
      const qtyInput = rows.first().locator('.el-input__inner').first();
      await expect(qtyInput).toBeDisabled();
      await rows.first().locator('.el-checkbox').first().click();
      await expect(qtyInput).not.toBeDisabled();
    });
  });

  // ========== 编辑发票 ==========
  test.describe('编辑发票', () => {
    test('编辑第一行发票回显数据', async ({ page }) => {
      const firstRow = tableRows(page).first();
      // 发票由 global-setup 的分页预置生成（11 采购 + 11 销售各带一张）；
      // 列表空掉说明预置失效，必须红而不是跳过
      await expect(firstRow).toBeVisible();

      await firstRow.locator('.action-column button:has-text("编辑")').click();

      const dialog = page.locator('.el-dialog').filter({ hasText: '编辑发票' }).first();
      await expect(dialog).toBeVisible();
      await expect(dialog.locator('.el-form-item:has-text("发票号码") input')).not.toHaveValue('');
    });
  });

  // ========== 操作列 ==========
  test.describe('操作列', () => {
    test('操作列至少包含编辑按钮', async ({ page }) => {
      const firstRow = tableRows(page).first();
      await expect(firstRow).toBeVisible();

      await expect(firstRow.locator('.action-column button:has-text("编辑")')).toBeVisible();
    });
  });
});
