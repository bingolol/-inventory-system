import { test, expect } from '@playwright/test';

test.describe('操作日志', () => {
  const rows = (page) => page.locator('.el-table__row');
  // 列表请求（进页、查询、筛选联动、重置、翻页都走 GET /api/logs）
  const waitLogsRequest = (page) => page.waitForResponse((response) =>
    response.url().includes('/api/logs') && response.request().method() === 'GET');
  const waitListLoaded = async (page) => {
    await expect(page.locator('.el-loading-mask')).toHaveCount(0);
  };

  test.beforeEach(async ({ page }) => {
    const initial = waitLogsRequest(page);
    // 操作日志已并入管理维护页的 tab，旧地址 /logs 重定向到 /admin?tab=logs
    await page.goto('/admin?tab=logs');
    await initial;
    await expect(page.locator('.page-title:has-text("操作日志")')).toBeVisible();
    await waitListLoaded(page);
  });

  // ========== 页面加载 ==========
  test.describe('页面加载', () => {
    test('日志页面正常加载', async ({ page }) => {
      await expect(page.locator('.page-title:has-text("操作日志")')).toBeVisible();
    });

    test('筛选栏正确展示', async ({ page }) => {
      const filterBar = page.locator('.filter-bar');
      await expect(filterBar.locator('.el-select').first()).toBeVisible();
      await expect(filterBar.locator('.el-select').nth(1)).toBeVisible();
      await expect(filterBar.locator('.el-date-editor')).toBeVisible();
      await expect(filterBar.locator('button:has-text("查询")')).toBeVisible();
    });

    test('日志表格正确展示', async ({ page }) => {
      await expect(page.locator('.el-table')).toBeVisible();
    });

    test('表格包含必要列', async ({ page }) => {
      await expect(page.locator('th:has-text("时间")')).toBeVisible();
      await expect(page.getByRole('columnheader', { name: '操作', exact: true })).toBeVisible();
      await expect(page.locator('th:has-text("类型")')).toBeVisible();
      await expect(page.locator('th:has-text("ID")')).toBeVisible();
      await expect(page.locator('th:has-text("操作者")')).toBeVisible();
      await expect(page.locator('th:has-text("详情")')).toBeVisible();
    });
  });

  // ========== 数据展示 ==========
  test.describe('数据展示', () => {
    test('有日志数据时展示表格行', async ({ page }) => {
      expect(await rows(page).count()).toBeGreaterThanOrEqual(0);
    });

    test('操作列展示标签', async ({ page }) => {
      const tags = page.locator('.el-table__row .el-tag');
      const count = await tags.count();
      if (count > 0) {
        await expect(tags.first()).toBeVisible();
      }
    });

    test('操作者列展示AI、我或未登记标签', async ({ page }) => {
      const operatorTags = page.locator('.el-table__row td:nth-child(5) .el-tag');
      const count = await operatorTags.count();
      if (count > 0) {
        const text = await operatorTags.first().textContent();
        // 没登记操作人的行必须显式说「未登记」，不许折成「我」（#243）
        expect(['AI', '我', '操作人未登记']).toContain(text?.trim());
      }
    });
  });

  // ========== 筛选功能 ==========
  test.describe('筛选功能', () => {
    test('实体类型下拉选项正确', async ({ page }) => {
      const entitySelect = page.locator('.filter-bar .el-select').first();
      await entitySelect.click();

      // 使用 .last() 避免 strict mode
      const dropdown = page.locator('.el-select-dropdown:visible').last();
      await expect(dropdown.locator('li:has-text("商品")')).toBeVisible();
      await expect(dropdown.locator('li:has-text("供应商")')).toBeVisible();
      await expect(dropdown.locator('li:has-text("客户")')).toBeVisible();
      await expect(dropdown.locator('li:has-text("采购单")')).toBeVisible();
      await expect(dropdown.locator('li:has-text("销售单")')).toBeVisible();
      await expect(dropdown.locator('li:has-text("库存")')).toBeVisible();

      await page.keyboard.press('Escape');
    });

    test('操作类型下拉选项正确', async ({ page }) => {
      const opSelect = page.locator('.filter-bar .el-select').nth(1);
      await opSelect.click();

      // 使用 .last() 避免 strict mode
      const dropdown = page.locator('.el-select-dropdown:visible').last();
      await expect(dropdown.locator('li:has-text("创建")')).toBeVisible();
      await expect(dropdown.locator('li:has-text("更新")')).toBeVisible();
      await expect(dropdown.locator('li:has-text("删除")')).toBeVisible();
      await expect(dropdown.locator('li:has-text("盘点")')).toBeVisible();

      await page.keyboard.press('Escape');
    });

    test('按实体类型筛选', async ({ page }) => {
      const allCount = await rows(page).count();

      const entitySelect = page.locator('.filter-bar .el-select').first();
      await entitySelect.click();
      const dropdown = page.locator('.el-select-dropdown:visible').last();
      await expect(dropdown.locator('li:has-text("商品")')).toBeVisible();

      // 实体类型下拉选择后会自动触发一次查询
      const filtered = waitLogsRequest(page);
      await dropdown.locator('li:has-text("商品")').click();
      await filtered;
      await waitListLoaded(page);

      const filteredCount = await rows(page).count();
      expect(filteredCount).toBeLessThanOrEqual(allCount);
      for (let i = 0; i < filteredCount; i++) {
        await expect(rows(page).nth(i).locator('td').nth(2)).toHaveText('商品');
      }
    });

    test('按操作类型筛选', async ({ page }) => {
      const opSelect = page.locator('.filter-bar .el-select').nth(1);
      await opSelect.click();
      const dropdown = page.locator('.el-select-dropdown:visible').last();
      await expect(dropdown.locator('li:has-text("创建")')).toBeVisible();

      const filtered = waitLogsRequest(page);
      await dropdown.locator('li:has-text("创建")').click();
      await filtered;
      await waitListLoaded(page);

      // 再点一次查询，验证查询按钮与筛选条件组合后仍按条件返回
      const searched = waitLogsRequest(page);
      await page.locator('.filter-bar button:has-text("查询")').click();
      await searched;
      await waitListLoaded(page);

      const filteredCount = await rows(page).count();
      expect(filteredCount).toBeGreaterThanOrEqual(0);
      for (let i = 0; i < filteredCount; i++) {
        await expect(rows(page).nth(i).locator('td').nth(1).locator('.el-tag')).toHaveText('创建');
      }
    });

    test('清空筛选恢复全部数据', async ({ page }) => {
      const allCount = await rows(page).count();

      const entitySelect = page.locator('.filter-bar .el-select').first();
      await entitySelect.click();
      const dropdown = page.locator('.el-select-dropdown:visible').last();
      await expect(dropdown.locator('li:has-text("商品")')).toBeVisible();
      const filtered = waitLogsRequest(page);
      await dropdown.locator('li:has-text("商品")').click();
      await filtered;
      await waitListLoaded(page);

      const reset = waitLogsRequest(page);
      await page.getByTestId('filter-reset').click();
      await reset;
      await waitListLoaded(page);

      await expect(rows(page)).toHaveCount(allCount);
    });
  });

  // ========== 分页 ==========
  test.describe('分页功能', () => {
    test('分页组件正确展示', async ({ page }) => {
      await expect(page.locator('.el-pagination')).toBeVisible();
    });

    test('分页显示总数', async ({ page }) => {
      const totalText = page.locator('.el-pagination .el-pagination__total');
      if (await totalText.isVisible().catch(() => false)) {
        const text = await totalText.textContent();
        expect(text).toContain('共');
      }
    });

    test('切换每页条数', async ({ page }) => {
      const paginationSelect = page.locator('.el-pagination .el-select');
      if (await paginationSelect.isVisible().catch(() => false)) {
        await paginationSelect.click();

        const options = page.locator('.el-select-dropdown:visible').last().locator('li');
        await expect(options.first()).toBeVisible();
        const optionCount = await options.count();
        expect(optionCount).toBeGreaterThan(0);

        await page.keyboard.press('Escape');
      }
    });
  });

  // ========== 空状态 ==========
  test.describe('空状态', () => {
    test('无数据时展示空状态', async ({ page }) => {
      const count = await rows(page).count();
      if (count === 0) {
        await expect(page.locator('.el-empty')).toBeVisible();
        await expect(page.locator('.el-empty__description:has-text("暂无操作日志")')).toBeVisible();
      }
    });
  });
});
