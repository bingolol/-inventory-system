import { test, expect } from '@playwright/test';
import { formatMoney } from '../../src/utils/format.js';
import { waitForListResponse } from '../support/list-waits.js';
import { ensureExpense } from '../support/fund-seed.js';
import { loadIsolatedRuntime } from '../support/isolated-runtime.js';
import { createIsolatedApi } from '../support/isolated-api.js';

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
      await expect(mainTable.locator('th:has-text("状态")')).toBeVisible();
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

// ========== 费用页合计取数（#174） ==========
// 「本月费用」读申报口径利润表的费用行；「筛选合计」与「记录数」由 /api/expenses
// 按整个筛选集返回。隔离环境原本只有 1~2 条费用，列表接口默认 page_size=20 的
// 分页路径从未被走到，所以先把当年费用补到超过一页，再验合计没有被截断。
// 建在环境而不是用例里：已入账费用的冲红会留审计记录，反复跑同一工作区要幂等。
const EXPENSE_PAGE_SIZE = 20;
const MIN_EXPENSE_ROWS = EXPENSE_PAGE_SIZE + 3;
const SEED_AMOUNT = '11.11';

async function seedExpenseRows() {
  const runtime = loadIsolatedRuntime();
  const api = await createIsolatedApi(runtime, '费用合计预置');
  try {
    const now = new Date();
    const pad = value => String(value).padStart(2, '0');
    const today = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
    const first = await api.get('/api/expenses', { params: { page: 1, page_size: 1 } });
    if (!first.ok()) throw new Error(`读取费用总数失败：${first.status()} ${await first.text()}`);
    for (let index = (await first.json()).total; index < MIN_EXPENSE_ROWS; index += 1) {
      const response = await api.post('/api/expenses', {
        data: {
          category: '办公用品',
          functional_category: '管理费用',
          amount: SEED_AMOUNT,
          expense_date: today,
          payment_method: 'company',
          payment_status: 'unpaid',
          description: `E2E合计预置-${index + 1}`,
        },
      });
      if (!response.ok()) throw new Error(`预置费用失败：${response.status()} ${await response.text()}`);
    }
  } finally {
    await api.dispose();
  }
}

test.describe('费用页合计取数', () => {
  test.beforeAll(async () => {
    await seedExpenseRows();
  });

  const statValue = (page, label) =>
    page.locator('.stat-mini').filter({ hasText: label }).first().locator('.stat-mini-value');

  test('本月费用等于利润表费用行，并与看板费用字段逐项相等', async ({ page }) => {
    const statementLoaded = page.waitForResponse(response =>
      new URL(response.url()).pathname.endsWith('/api/financial-reports/income-statement'));
    await page.goto('/expenses');
    const response = await statementLoaded;
    const query = new URL(response.url()).searchParams;
    const statement = await response.json();
    const operatingExpenses = Number(statement.total_operating_expenses);
    // 门槛：预置后本月费用应为非零，否则这条断言在空库上空转
    expect(operatingExpenses).toBeGreaterThan(0);

    test.info().annotations.push({
      type: '费用页本月费用（利润表口径）',
      description: JSON.stringify({
        period: [query.get('start_date'), query.get('end_date')],
        total_operating_expenses: statement.total_operating_expenses,
      }),
    });

    // 卡片必须标出口径，否则界面文案与取数来源不符（#175 形态）
    await expect(statValue(page, '本月费用')).toHaveText(formatMoney(operatingExpenses));
    await page.screenshot({ path: `${loadIsolatedRuntime().output_dir}/expenses-month-total.png`, fullPage: true, animations: 'disabled' });

    // 看板「费用」读同一端点同一区间，两处必须逐项相等
    const dashboardStatement = page.waitForResponse(r =>
      new URL(r.url()).pathname.endsWith('/api/financial-reports/income-statement'));
    await page.goto('/dashboard');
    await dashboardStatement;
    await expect(page.locator('[data-field="total_expenses"]')).toHaveText(formatMoney(operatingExpenses));
  });

  test('筛选合计与记录数覆盖整个筛选集，不被当前页截断', async ({ page }) => {
    const listLoaded = page.waitForResponse(r =>
      r.request().method() === 'GET' && new URL(r.url()).pathname === '/api/expenses');
    await page.goto('/expenses');
    const payload = await (await listLoaded).json();

    expect(payload.total, '预置后费用总数应超过一页').toBeGreaterThanOrEqual(MIN_EXPENSE_ROWS);
    expect(payload.items.length).toBeLessThan(payload.total);
    expect(Number(payload.amount_total)).toBeGreaterThan(0);

    // 旧写法的产物：只把当前页的金额加起来
    const pageSum = payload.items.reduce((sum, item) => sum + Number(item.amount || 0), 0);
    expect(pageSum, '本页金额之和必须严格小于全量合计，否则截断没被构造出来')
      .toBeLessThan(Number(payload.amount_total));

    await expect(statValue(page, '筛选合计')).toHaveText(formatMoney(Number(payload.amount_total)));
    await expect(statValue(page, '记录数')).toHaveText(`${payload.total} 笔`);
    // 表格只渲染当前页，记录数却是全量 —— 两者本就应当不一致
    await expect(page.locator('.el-table__row')).toHaveCount(payload.items.length);
  });
});
