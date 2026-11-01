import { test, expect } from '@playwright/test';
import { formatMoney } from '../../src/utils/format.js';
import { loadIsolatedRuntime } from '../support/isolated-runtime.js';

// 看板金额字段（data-field）→ 申报口径利润表响应键。
// 与 src/composables/useDashboardData.js 的 DASHBOARD_PROFIT_FIELD_KEYS 一致，
// 该表由 tests/e2e/test_dashboard_filing_caliber.py 与利润表真实响应对照（#169）。
const PROFIT_FIELD_KEYS = [
  ['total_revenue', 'revenue'],
  ['total_cost', 'cost_of_goods_sold'],
  ['total_expenses', 'total_operating_expenses'],
  ['gross_profit', 'gross_profit'],
  ['net_profit', 'net_profit'],
];

test.describe('仪表盘', () => {
  test.beforeEach(async ({ page }) => {
    // 等仪表盘首个汇总接口返回，再交给断言自动重试，不靠固定睡眠等渲染。
    const overviewLoaded = page.waitForResponse(res => res.url().includes('/api/reports/overview'));
    await page.goto('/dashboard');
    await overviewLoaded;
  });

  // ========== 页面加载 ==========
  test.describe('页面加载', () => {
    test('仪表盘页面正常加载', async ({ page }) => {
      await expect(page.locator('.d')).toBeVisible();
    });

    test('四个统计卡片正确展示', async ({ page }) => {
      const statCards = page.locator('.d-c');
      await expect(statCards).toHaveCount(4);

      await expect(page.locator('.d-cl:has-text("本月净利润")')).toBeVisible();
      await expect(page.locator('.d-cl:has-text("别人欠我")')).toBeVisible();
      await expect(page.locator('.d-cl:has-text("我欠别人")')).toBeVisible();
      await expect(page.locator('.d-cl:has-text("库存资金")')).toBeVisible();
    });
  });

  // ========== 统计数据展示 ==========
  test.describe('统计数据展示', () => {
    test('商品种类数值为数字', async ({ page }) => {
      const value = page.locator('.d-civ:has-text("种")').first();
      await expect(value).toBeVisible();
      const text = await value.textContent();
      expect(Number(text?.replace(/[^0-9.-]/g, '').trim())).not.toBeNaN();
    });

    test('库存总量数值为数字', async ({ page }) => {
      const value = page.locator('.d-civ:has-text("件")').first();
      await expect(value).toBeVisible();
      const text = await value.textContent();
      expect(Number(text?.replace(/[^0-9.-]/g, '').trim())).not.toBeNaN();
    });

    test('库存资金金额为有效金额格式', async ({ page }) => {
      const card = page.locator('.d-c').filter({ hasText: '库存资金' });
      const value = card.locator('.d-cv').first();
      await expect(value).toBeVisible();
      const text = await value.textContent();
      expect(text).toMatch(/^-?[\d,]+\.\d{2}$/);
    });

    test('本月净利润金额为有效金额格式', async ({ page }) => {
      const card = page.locator('.d-c').filter({ hasText: '本月净利润' });
      const value = card.locator('.d-cv').first();
      await expect(value).toBeVisible();
      const text = await value.textContent();
      expect(text).toMatch(/^-?[\d,]+\.\d{2}$/);
    });
  });

  // ========== 趋势分析图表 ==========
  test.describe('趋势分析', () => {
    test('趋势分析卡片正确展示', async ({ page }) => {
      await expect(page.locator('.d-bt:has-text("收入趋势")')).toBeVisible();
      await expect(page.locator('v-chart, canvas')).toBeVisible();
    });
  });

  // ========== 库存预警 ==========
  test.describe('库存预警', () => {
    test('库存预警卡片正确展示', async ({ page }) => {
      await expect(page.locator('.d-bt:has-text("库存预警")')).toBeVisible();
    });

    test('有预警数据时展示表格或空状态', async ({ page }) => {
      const box = page.locator('.d-box').filter({ hasText: '库存预警' });
      const table = box.locator('.d-tbl');
      const empty = box.locator('div:has-text("暂无预警，库存状况良好")');

      const tableVisible = await table.isVisible().catch(() => false);
      const emptyVisible = await empty.isVisible().catch(() => false);

      expect(tableVisible || emptyVisible).toBeTruthy();
    });

    test('预警表格包含必要列', async ({ page }) => {
      const box = page.locator('.d-box').filter({ hasText: '库存预警' });
      const table = box.locator('.d-tbl');
      if (await table.isVisible().catch(() => false)) {
        await expect(box.locator('th:has-text("商品")')).toBeVisible();
        await expect(box.locator('th:has-text("编码")')).toBeVisible();
        await expect(box.locator('th:has-text("库存")')).toBeVisible();
      }
    });
  });

  // ========== 库存价值 ==========
  test.describe('库存价值', () => {
    test('库存资金卡片正确展示', async ({ page }) => {
      await expect(page.locator('.d-cl:has-text("库存资金")')).toBeVisible();
    });

    test('库存资金金额为有效金额格式', async ({ page }) => {
      const card = page.locator('.d-c').filter({ hasText: '库存资金' });
      const value = card.locator('.d-cv').first();
      if (await value.isVisible().catch(() => false)) {
        const text = await value.textContent();
        expect(text).toMatch(/^-?[\d,]+\.\d{2}$/);
      }
    });
  });
});

// ========== 看板金额取申报口径（#169） ==========
test.describe('看板金额取申报口径', () => {
  const incomeStatementRoute = url => url.pathname.endsWith('/api/financial-reports/income-statement');

  async function loadDashboard(page) {
    const statementLoaded = page.waitForResponse(res => res.url().includes('/api/financial-reports/income-statement'));
    const salesLoaded = page.waitForResponse(res => res.url().includes('/api/sales') && res.url().includes('status=completed'));
    await page.goto('/dashboard');
    const response = await statementLoaded;
    const query = new URL(response.url()).searchParams;
    const salesResponse = await salesLoaded;
    const salesParams = new URL(salesResponse.url()).searchParams;
    return {
      statement: await response.json(),
      startDate: query.get('start_date'),
      endDate: query.get('end_date'),
      saleOrders: await salesResponse.json(),
      saleCountParams: {
        startDate: salesParams.get('start_date'),
        endDate: salesParams.get('end_date'),
        status: salesParams.get('status'),
      },
    };
  }

  test('看板五项金额与利润表页同期数值逐项相等', async ({ page }) => {
    const { statement, startDate, endDate, saleOrders, saleCountParams } = await loadDashboard(page);
    // 门槛：隔离环境本月已预置销售单，金额为 0 说明这条断言在空库上空转
    expect(statement.revenue).toBeGreaterThan(0);
    test.info().annotations.push({
      type: '看板同期数值（申报口径利润表）',
      description: JSON.stringify({
        period: [startDate, endDate],
        revenue: statement.revenue,
        cost_of_goods_sold: statement.cost_of_goods_sold,
        total_operating_expenses: statement.total_operating_expenses,
        gross_profit: statement.gross_profit,
        net_profit: statement.net_profit,
        sale_count: saleOrders.total,
      }),
    });
    expect(saleCountParams).toEqual({ startDate, endDate, status: 'completed' });

    const card = page.locator('.d-c').filter({ hasText: '本月净利润' });
    for (const [field, key] of PROFIT_FIELD_KEYS) {
      await expect(card.locator(`[data-field="${field}"]`)).toHaveText(formatMoney(statement[key]));
    }
    const runtime = loadIsolatedRuntime();
    // 只等本页自己的遮罩（.d 的直接子节点），嵌套卡片各自还有 v-loading
    await expect(page.locator('.d > .el-loading-mask')).toBeHidden({ timeout: 15000 });
    await page.screenshot({ path: `${runtime.output_dir}/dashboard-profit-card.png`, animations: 'disabled' });

    // 利润表页切到同一区间，逐项与看板比对同一批响应键
    await page.goto('/financial-reports');
    await page.waitForSelector('.is-top input');
    await page.locator('.is-top input').nth(0).fill(startDate);
    await page.keyboard.press('Enter');
    await page.locator('.is-top input').nth(1).fill(endDate);
    await page.keyboard.press('Enter');
    const reportLoaded = page.waitForResponse(res => res.url().includes('/api/financial-reports/income-statement'));
    await page.locator('.is-top button').click();
    const reportResponse = await reportLoaded;
    const reportQuery = new URL(reportResponse.url()).searchParams;
    expect(reportQuery.get('start_date')).toBe(startDate);
    expect(reportQuery.get('end_date')).toBe(endDate);

    // 「营业收入/营业成本」在毛利润卡的公式说明里也出现，取 first 即卡片自身顺序
    const isCardValue = title => page.locator('.is-card').filter({ hasText: title }).locator('.is-card-value').first();
    await expect(isCardValue('营业收入')).toHaveText(formatMoney(statement.revenue));
    await expect(isCardValue('营业成本')).toHaveText(formatMoney(statement.cost_of_goods_sold));
    await expect(isCardValue('毛利润')).toHaveText(formatMoney(statement.gross_profit));
    await expect(page.locator('.is-bd-total .is-bd-value')).toHaveText(formatMoney(statement.total_operating_expenses));
    await expect(page.locator('.is-hero-value')).toHaveText(formatMoney(statement.net_profit));
    await page.screenshot({ path: `${runtime.output_dir}/income-statement-same-period.png`, fullPage: true, animations: 'disabled' });
  });

  test('看板明示统计区间，销售笔数取订单计数并与金额分开标注', async ({ page }) => {
    const { saleOrders } = await loadDashboard(page);
    expect(saleOrders.total).toBeGreaterThan(0);

    const cardRow = page.locator('.d-ci').filter({ hasText: '销售笔数' });
    await expect(cardRow.locator('.d-civ')).toHaveText(String(saleOrders.total));
    await expect(cardRow.locator('.d-csrc')).toContainText('订单计数');
    const summaryItem = page.locator('.d-si').filter({ hasText: '销售笔数' });
    await expect(summaryItem.locator('.d-siv')).toHaveText(String(saleOrders.total));

    const card = page.locator('.d-c').filter({ hasText: '本月净利润' });
    await expect(card.locator('.d-cp')).toContainText(/\d{4}-\d{2}/);
    await expect(card.locator('.d-cp')).toContainText('金额取自利润表');
  });

  test('利润表接口失败时看板显示取数失败而不是 0', async ({ page }) => {
    await page.route(incomeStatementRoute, route => route.abort());
    await page.goto('/dashboard');

    const card = page.locator('.d-c').filter({ hasText: '本月净利润' });
    for (const [field] of PROFIT_FIELD_KEYS) {
      await expect(card.locator(`[data-field="${field}"]`)).toHaveText('取数失败');
    }
    await expect(card.locator('[data-field="total_revenue"]')).not.toContainText('0.00');
    await expect(page.locator('.el-alert')).toBeVisible();
  });
});
