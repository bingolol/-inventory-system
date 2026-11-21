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
      // 钉「N 种」数值格式，占位/失败文案一律不放行；toHaveText 自动重试到真实数值渲染完成
      await expect(value).toHaveText(/^\d+ 种$/);
    });

    test('库存总量数值为数字', async ({ page }) => {
      const value = page.locator('.d-civ:has-text("件")').first();
      // 钉「N 件」数值格式，占位/失败文案一律不放行；toHaveText 自动重试到真实数值渲染完成
      await expect(value).toHaveText(/^\d+ 件$/);
    });

    test('库存资金金额为有效金额格式', async ({ page }) => {
      const card = page.locator('.d-c').filter({ hasText: '库存资金' });
      const value = card.locator('.d-cv').first();
      // 钉金额格式，占位/失败文案一律不放行；toHaveText 自动重试到真实金额渲染完成
      await expect(value).toHaveText(/^-?[\d,]+\.\d{2}$/);
    });

    test('本月净利润金额为有效金额格式', async ({ page }) => {
      const card = page.locator('.d-c').filter({ hasText: '本月净利润' });
      const value = card.locator('.d-cv').first();
      await expect(value).toBeVisible();
      // toHaveText 自动重试到真实数据到达；textContent 只读一次，会钉在「取数中…」上假红
      await expect(value).toHaveText(/^-?[\d,]+\.\d{2}$/);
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
      // 断言无条件执行：元素缺失或占位文本都让用例红，不许静默通过
      await expect(value).toHaveText(/^-?[\d,]+\.\d{2}$/);
    });
  });
});

// ========== 看板往来接总账（#174） ==========
test.describe('看板应收应付接总账', () => {
  // 看板往来字段（data-field）→ 资产负债表响应键（总账 1122 借方 / 2202 贷方）。
  // 与 src/composables/useDashboardData.js 的 DASHBOARD_LEDGER_FIELD_KEYS 一致，
  // 该表由 tests/e2e/test_看板总账往来取数.py 与资产负债表真实响应对照。
  const LEDGER_FIELD_KEYS = [
    ['total_receivable', 'accounts_receivable'],
    ['total_payable', 'accounts_payable'],
  ];
  const balanceSheetPath = url => url.pathname.endsWith('/api/financial-reports/balance-sheet');

  async function loadDashboardBalance(page) {
    const balanceLoaded = page.waitForResponse(res => balanceSheetPath(new URL(res.url())));
    await page.goto('/dashboard');
    const response = await balanceLoaded;
    return {
      balance: await response.json(),
      asOfDate: new URL(response.url()).searchParams.get('date'),
    };
  }

  test('看板应收/应付与资产负债表页同期数值逐项相等', async ({ page }) => {
    const { balance, asOfDate } = await loadDashboardBalance(page);
    // 门槛：隔离环境已预置销售单与挂账费用，两个余额若为 0，这条断言就在空库上空转
    expect(Number(balance.accounts_receivable), '总账应收余额应为非零').toBeGreaterThan(0);
    expect(Number(balance.accounts_payable), '总账应付余额应为非零').toBeGreaterThan(0);

    test.info().annotations.push({
      type: '看板往来（总账余额）',
      description: JSON.stringify({
        as_of: asOfDate,
        accounts_receivable: balance.accounts_receivable,
        accounts_payable: balance.accounts_payable,
      }),
    });

    const receivableCard = page.locator('.d-c').filter({ hasText: '别人欠我' });
    const payableCard = page.locator('.d-c').filter({ hasText: '我欠别人' });
    await expect(receivableCard.locator('[data-field="total_receivable"]'))
      .toHaveText(formatMoney(Number(balance.accounts_receivable)));
    await expect(payableCard.locator('[data-field="total_payable"]'))
      .toHaveText(formatMoney(Number(balance.accounts_payable)));
    // 往来金额来自总账，卡片要标出口径，否则界面文案与取数口径不符（#175 形态）
    await expect(receivableCard.locator('.d-cp')).toContainText('总账');
    await expect(payableCard.locator('.d-cp')).toContainText('总账');

    const runtime = loadIsolatedRuntime();
    await page.screenshot({ path: `${runtime.output_dir}/dashboard-receivable.png`, fullPage: true, animations: 'disabled' });

    // 家数两行原本从被截断的订单列表里去重得来，必须已经不在界面上
    await expect(receivableCard.locator('.d-cil:has-text("未回款客户")')).toHaveCount(0);
    await expect(payableCard.locator('.d-cil:has-text("未付供应商")')).toHaveCount(0);

    // 资产负债表页切到同一天，逐项与看板比对
    await page.goto('/financial-reports');
    const reportLoaded = page.waitForResponse(res => balanceSheetPath(new URL(res.url())));
    await page.locator('[role="tab"]:has-text("资产负债表")').first().click();
    const reportResponse = await reportLoaded;
    expect(new URL(reportResponse.url()).searchParams.get('date')).toBe(asOfDate);

    const bsValue = label => page.locator('.bs-row').filter({ hasText: label }).locator('.bs-val').first();
    await expect(bsValue('应收账款')).toHaveText(formatMoney(Number(balance.accounts_receivable)));
    await expect(bsValue('应付账款')).toHaveText(formatMoney(Number(balance.accounts_payable)));
    await page.screenshot({ path: `${runtime.output_dir}/balance-sheet-same-date.png`, fullPage: true, animations: 'disabled' });
  });

  test('看板不再为往来金额拉全量订单列表', async ({ page }) => {
    const wideRequests = [];
    page.on('request', request => {
      const url = new URL(request.url());
      if (url.pathname.startsWith('/api/sales') || url.pathname.startsWith('/api/purchases')) {
        if (Number(url.searchParams.get('page_size') || 0) > 50) wideRequests.push(url.search);
      }
    });
    const { balance } = await loadDashboardBalance(page);
    expect(Number(balance.accounts_receivable)).toBeGreaterThan(0);
    expect(wideRequests, `看板仍在拉大页订单列表算往来：${wideRequests.join(' | ')}`).toEqual([]);
  });

  test('资产负债表失败时看板往来显示取数失败而不是 0', async ({ page }) => {
    await page.route(url => balanceSheetPath(new URL(url)), route => route.abort());
    await page.goto('/dashboard');

    for (const [field] of LEDGER_FIELD_KEYS) {
      await expect(page.locator(`[data-field="${field}"]`)).toHaveText('取数失败');
    }
    await expect(page.locator('.d-c').filter({ hasText: '别人欠我' }).locator('[data-field="total_receivable"]'))
      .not.toContainText('0.00');
    await expect(page.locator('.el-alert')).toBeVisible();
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
    // 等待器钉到已填参数：首轮挂载的默认参数请求（年初）响应可能迟到，
    // 不钉参数会被误捕当次点击的响应（2026-11-19 全量跑实测偶发）。
    const reportLoaded = page.waitForResponse(res => res.url().includes('/api/financial-reports/income-statement')
      && new URL(res.url()).searchParams.get('start_date') === startDate
      && new URL(res.url()).searchParams.get('end_date') === endDate);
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

// ========== 概览/预警接口失败时数值卡片显式占位（#338） ==========
// 数值卡片（库存资金/库存总量/商品种类/预警项）此前对接口失败用 ?? 0 兜底，
// 把「取数中/取数失败」折算成真实 0 展示；与 #169/#174 的金额占位同型钉住。
test.describe('看板数值卡片失败显式占位', () => {
  const overviewRoute = url => new URL(url).pathname.endsWith('/api/reports/overview');
  const alertsRoute = url => new URL(url).pathname.endsWith('/api/inventory/alerts');

  test('概览接口失败时库存数值显示取数失败而不是 0', async ({ page }) => {
    await page.route(overviewRoute, route => route.abort());
    await page.goto('/dashboard');

    const card = page.locator('.d-c').filter({ hasText: '库存资金' });
    await expect(card.locator('.d-cv')).toHaveText('取数失败');
    await expect(card.locator('.d-ci:has-text("库存总量") .d-civ')).toHaveText('取数失败');
    await expect(card.locator('.d-ci:has-text("商品种类") .d-civ')).toHaveText('取数失败');
    // 占位态不许出现任何数字（0 冒充真实数据是本票原始故障形态）
    await expect(card.locator('.d-cv')).not.toContainText('0');
    await expect(page.locator('.el-alert')).toBeVisible();
  });

  test('预警接口失败时预警项显示取数失败而不是 0', async ({ page }) => {
    await page.route(alertsRoute, route => route.abort());
    await page.goto('/dashboard');

    const card = page.locator('.d-c').filter({ hasText: '库存资金' });
    await expect(card.locator('.d-ci:has-text("预警项") .d-civ')).toHaveText('取数失败');
    await expect(page.locator('.el-alert')).toBeVisible();
  });
});
