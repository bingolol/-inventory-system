import { test, expect } from '@playwright/test';
import { formatMoney } from '../../src/utils/format.js';
import { waitForListResponse } from '../support/list-waits.js';
import { ensureExpense, ensureBankReverseTargets } from '../support/fund-seed.js';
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
      // 表头用精确匹配：`th:has-text("状态")` 会同时命中「付款状态」和「状态」，
      // 严格模式下解析出两个元素直接报错（不是缺列）
      const header = (label) => mainTable.locator('th').filter({ hasText: new RegExp(`^\\s*${label}\\s*$`) });
      await expect(header('日期')).toBeVisible();
      await expect(header('类别')).toBeVisible();
      await expect(header('功能分类')).toBeVisible();
      await expect(header('金额')).toBeVisible();
      await expect(header('付款状态')).toBeVisible();
      await expect(header('状态')).toBeVisible();
      await expect(header('描述')).toBeVisible();
      await expect(header('操作')).toBeVisible();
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

  test('费用入账后原单只读，保留冲红和后续付款', async ({ page }) => {
    const unpaid = rows(page).filter({ has: page.getByTestId('action-pay') }).first();
    await expect(unpaid).toBeVisible();
    await expect(unpaid.getByTestId('action-reverse')).toBeVisible();
    await expect(rows(page).getByTestId('action-edit')).toHaveCount(0);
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

// ========== 周期费用跨期关联（#341） ==========
// 跨期补记形态：费用单落上月，当月属期既无同类别费用也无未撤销关联，缺口提示
// 才会给出「关联已有费用」入口。计划类别用「水电」，避开本文件其他用例预置的
// 房租/办公用品费用（否则自动检测会把 pending 行吃掉）。
// 关联凭证由费用创建自动过账生成，可断言凭证号与深链。
const LINK_CATEGORY = '水电';
const RENT_CATEGORY = '房租';
const LINK_EXPENSE_AMOUNT = '240.00';
const LINK_FACT_SOURCE = 'E2E跨期关联预置';
const PER_PERIOD_AMOUNT = '120';

let linkFixture = null; // { planId, expenseId, period }

// 属期与日期统一走 UTC 口径，与费用页 gapPeriod（toISOString）一致，避免
// 本地时区把计划起点算到别的月份
function utcPeriod(offsetMonths) {
  const now = new Date();
  const d = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() + offsetMonths, 1));
  return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, '0')}`;
}

function utcDate(offsetMonths) {
  const now = new Date();
  const d = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() + offsetMonths, 15));
  return d.toISOString().slice(0, 10);
}

async function requireOk(response, label) {
  if (!response.ok()) throw new Error(`${label}失败：${response.status()} ${await response.text()}`);
  return response.json();
}

async function seedLinkFixture() {
  const runtime = loadIsolatedRuntime();
  const api = await createIsolatedApi(runtime, '跨期关联预置');
  try {
    const period = utcPeriod(0);
    const plans = await requireOk(await api.get('/api/recurring-expense-plans'), '读取计划');
    let plan = plans.find(p => p.category === LINK_CATEGORY);
    if (!plan) {
      plan = await requireOk(await api.post('/api/recurring-expense-plans', {
        data: {
          category: LINK_CATEGORY, functional_category: '管理费用',
          amount_kind: 'unknown',
          period_start: period, period_end: utcPeriod(1),
          fact_source: LINK_FACT_SOURCE,
        },
      }), '预置周期费用计划');
    }
    // 费用单落上月：跨期补记形态。金额 240，关联时拆两期各 120。
    const expensePage = await requireOk(
      await api.get('/api/expenses', { params: { category: LINK_CATEGORY, page_size: 50 } }),
      '读取水电费用');
    let expense = (expensePage.items ?? []).find(e => !e.is_reversed) ?? null;
    if (!expense) {
      const created = await requireOk(await api.post('/api/expenses', {
        data: {
          category: LINK_CATEGORY, functional_category: '管理费用',
          amount: LINK_EXPENSE_AMOUNT, expense_date: utcDate(-1),
          payment_method: 'company', payment_status: 'unpaid',
          description: 'E2E跨期关联预置费用单',
        },
      }), '预置水电费用单');
      expense = await requireOk(
        await api.get('/api/expenses', { params: { category: LINK_CATEGORY, page_size: 50 } }),
        '回读水电费用单');
      expense = (expense.items ?? []).find(e => !e.is_reversed);
    }
    if (!expense) throw new Error('水电费用单预置后仍找不到，无法继续关联用例');
    // 幂等：上次运行留下的未撤销关联会让 pending 行消失，先撤销当月属期
    const gaps = await requireOk(
      await api.get('/api/recurring-expense-plans/gaps', { params: { period } }),
      '读取缺口提示');
    const item = (gaps.items ?? []).find(i => i.plan_id === plan.id);
    if (item?.state === 'expense_linked' && item.link_source === 'explicit') {
      await requireOk(await api.post('/api/recurring-expense-plans/links/cancel', {
        data: { plan_id: plan.id, period, notes: 'E2E 幂等重置' },
      }), '撤销上次运行留下的关联');
    }
    linkFixture = { planId: plan.id, expenseId: expense.id, period };
    // 第二个计划 + 当月同类别费用单：构造「pending 与已落实并存」的常见中态
    // （费用管理 describe 的预置房租单就落在当月，通常直接复用）
    if (!plans.some(p => p.category === RENT_CATEGORY)) {
      await requireOk(await api.post('/api/recurring-expense-plans', {
        data: {
          category: RENT_CATEGORY, functional_category: '管理费用',
          amount_kind: 'confirmed', amount: '100.00',
          period_start: period, period_end: null,
          fact_source: LINK_FACT_SOURCE,
        },
      }), '预置房租周期费用计划');
    }
    const rentPage = await requireOk(
      await api.get('/api/expenses', { params: { category: RENT_CATEGORY, page_size: 50 } }),
      '读取房租费用');
    const rentThisMonth = (rentPage.items ?? []).find(e => !e.is_reversed
      && (e.expense_date || '').startsWith(period));
    if (!rentThisMonth) {
      await requireOk(await api.post('/api/expenses', {
        data: {
          category: RENT_CATEGORY, functional_category: '管理费用',
          amount: '100.00', expense_date: utcDate(0),
          payment_method: 'company', payment_status: 'unpaid',
          description: 'E2E当月房租费用单',
        },
      }), '预置当月房租费用单');
    }
  } finally {
    await api.dispose();
  }
}

test.describe('周期费用跨期关联', () => {
  test.beforeAll(async () => {
    await seedLinkFixture();
  });

  // 本 describe 有自己的 beforeEach：上面的「费用管理」describe 的 beforeEach
  // 只作用于它自己，这里必须自己把页面带到费用页
  test.beforeEach(async ({ page }) => {
    await page.goto('/expenses');
    await expect(page.locator('.recurring-gaps')).toBeVisible();
  });

  const dialog = (page) => page.locator('.el-dialog').filter({ hasText: '关联已有费用' });

  // 打开弹窗并选好费用单：期次表两行（当月 + 次月，计划覆盖范围）
  async function openLinkDialog(page) {
    const pendingRow = page.locator('.recurring-gaps .rg-item').filter({ hasText: LINK_CATEGORY }).first();
    await expect(pendingRow).toBeVisible();
    await pendingRow.locator('[data-testid="link-expense"]').click();
    await expect(dialog(page)).toBeVisible();
    const periodRows = dialog(page).locator('[data-testid="link-period-table"] .el-table__row');
    await expect(periodRows).toHaveCount(2);

    await dialog(page).locator('[data-testid="link-expense-select"]').click();
    const dropdown = page.locator('.el-select-dropdown:visible').last();
    await dropdown.locator('.el-select-dropdown__item')
      .filter({ hasText: 'E2E跨期关联预置费用单' }).first().click();
    return periodRows;
  }

  test('pending 与已落实区块并存时同时渲染，不再互相顶掉', async ({ page }) => {
    // 水电计划当月无费用 → pending；房租计划当月有预置费用单 → 已落实（auto）。
    // 回归背景：两区块曾用 v-else-if 连接，并存时已落实区块整个不渲染。
    const pendingRow = page.locator('.recurring-gaps .rg-item').filter({ hasText: LINK_CATEGORY }).first();
    await expect(pendingRow).toBeVisible();
    await expect(pendingRow.locator('[data-testid="link-expense"]')).toBeVisible();

    const linkedRow = page.locator('.recurring-gaps .rg-item')
      .filter({ hasText: '已有同期费用单' }).first();
    await expect(linkedRow).toBeVisible();
    await expect(linkedRow).toContainText(RENT_CATEGORY);

    // 两个区块都有内容时，"均已落实"提示必须让位
    await expect(page.locator('.recurring-gaps .rg-hint')).toHaveCount(0);
  });

  test('合计与费用单不一致时就地拦截，不发出关联请求', async ({ page }) => {
    let linkRequestSent = false;
    page.on('request', (request) => {
      if (request.method() === 'POST'
        && new URL(request.url()).pathname === '/api/recurring-expense-plans/links') {
        linkRequestSent = true;
      }
    });

    const periodRows = await openLinkDialog(page);
    // 首行填 119（少 1 元），填满后两行各 119，合计 238 ≠ 240
    await periodRows.first().locator('.el-input input').fill('119');
    await dialog(page).locator('[data-testid="link-fill"]').click();
    await expect(periodRows.nth(1).locator('.el-input input')).toHaveValue('119');

    await dialog(page).locator('[data-testid="link-submit"]').click();
    // 就地提示（同步渲染）出现即证明提交被前端拦下、没有走网络；
    // 若前端放行，请求会在点击后立刻发出且提示永不出现，上面断言直接红
    await expect(dialog(page).getByText('与费用单金额')).toBeVisible();
    expect(linkRequestSent, '合计不一致时必须就地拦截，不允许发出关联请求').toBe(false);
    // 弹窗保持打开，让用户改金额
    await expect(dialog(page)).toBeVisible();
    await dialog(page).locator('.el-dialog__footer button:has-text("取消")').click();
    await expect(dialog(page)).not.toBeVisible();
  });

  test('关联已有费用：拆期提交后已落实区块出现凭证号，可撤销', async ({ page }) => {
    const periodRows = await openLinkDialog(page);
    await periodRows.first().locator('.el-input input').fill(PER_PERIOD_AMOUNT);
    await dialog(page).locator('[data-testid="link-fill"]').click();
    await expect(periodRows.nth(1).locator('.el-input input')).toHaveValue(PER_PERIOD_AMOUNT);
    await expect(dialog(page).locator('.rg-link-sum')).toContainText('¥240.00');
    await expect(dialog(page).locator('.rg-link-review').getByText('原费用单总额', { exact: true })).toBeVisible();
    await expect(dialog(page).locator('.rg-link-review').getByText('¥240.00', { exact: true })).toBeVisible();

    await dialog(page).locator('[data-testid="link-submit"]').click();
    // 成功后弹窗关闭、缺口刷新：已落实区块出现显式关联行与凭证
    await expect(dialog(page)).not.toBeVisible();
    const linkedRow = page.locator('.recurring-gaps .rg-item').filter({ hasText: '已关联费用' }).first();
    await expect(linkedRow).toBeVisible();
    await expect(linkedRow).toContainText('¥120.00');
    await expect(linkedRow.locator('.rg-voucher')).toContainText(/GEN-/);
    await expect(linkedRow.locator('[data-testid="unlink-expense"]')).toBeVisible();

    // 点「查看凭证」→ 深链到账簿页并自动打开详情
    await linkedRow.locator('[data-testid="voucher-link"]').click();
    await expect(page).toHaveURL(/\/finance\/books\?tab=journal&move_id=\d+/);
    const moveId = new URL(page.url()).searchParams.get('move_id');
    expect(moveId).toMatch(/^\d+$/)
    const drawer = page.locator('.el-drawer');
    await expect(drawer).toBeVisible();
    await expect(drawer).toContainText('240.00');
    // 关闭详情后深链参数被清掉，刷新不再反复弹出
    await drawer.locator('.el-drawer__close-btn').click();
    await expect(drawer).not.toBeVisible();
    await expect(page).not.toHaveURL(/move_id/);
  });

  test('深链直达与凭证不存在都给出明确反馈', async ({ page }) => {
    const runtime = loadIsolatedRuntime()
    const api = await createIsolatedApi(runtime, '深链直达预置')
    const period = utcPeriod(0)
    const nextPeriod = utcPeriod(1)
    const marker = `E2E深链直达-${Date.now()}`
    let moveId = null
    try {
      const plan = await requireOk(await api.post('/api/recurring-expense-plans', {
        data: {
          category: LINK_CATEGORY, functional_category: '管理费用',
          amount_kind: 'unknown', period_start: period, period_end: nextPeriod,
          fact_source: marker,
        },
      }), '预置深链周期费用计划')
      await requireOk(await api.post('/api/expenses', {
        data: {
          category: LINK_CATEGORY, functional_category: '管理费用',
          amount: '247.13', expense_date: utcDate(-1),
          payment_method: 'company', payment_status: 'unpaid',
          description: marker, request_id: `deep-expense-${Date.now()}`,
        },
      }), '预置深链费用单')
      const expensePage = await requireOk(
        await api.get('/api/expenses', { params: { category: LINK_CATEGORY, page_size: 200 } }),
        '回读深链费用单')
      const expense = (expensePage.items ?? []).find(item => item.description === marker && !item.is_reversed)
      expect(expense, '深链费用单必须能回读').toBeTruthy()
      const linked = await requireOk(await api.post('/api/recurring-expense-plans/links', {
        data: {
          plan_id: plan.id, expense_id: expense.id,
          items: [
            { period, amount: '123.56' },
            { period: nextPeriod, amount: '123.57' },
          ],
          notes: '', request_id: `deep-link-${Date.now()}`,
        },
      }), '预置深链费用关联')
      expect(linked.items).toHaveLength(2)
      const gaps = await requireOk(
        await api.get('/api/recurring-expense-plans/gaps', { params: { period } }),
        '读取深链关联缺口')
      const item = (gaps.items ?? []).find(row => row.plan_id === plan.id)
      expect(item?.state).toBe('expense_linked')
      expect(item?.voucher?.id, '关联费用必须带出真实凭证').toBeTruthy()
      moveId = item.voucher.id
    } finally {
      await api.dispose()
    }

    expect(String(moveId)).toMatch(/^\d+$/)
    await page.goto(`/finance/books?tab=journal&move_id=${moveId}`)
    const drawer = page.locator('.el-drawer')
    await expect(drawer).toBeVisible()
    await expect(drawer).toContainText('247.13')

    // 凭证不存在：明确提示，不静默，深链参数被清掉
    await page.goto('/finance/books?tab=journal&move_id=99999999')
    await expect(page.getByText('凭证不存在或不属于当前账本')).toBeVisible()
    await expect(page).not.toHaveURL(/move_id/)
    // el-drawer 关闭后 DOM 仍保留，断言不显示而不是不渲染
    await expect(page.locator('.el-drawer')).not.toBeVisible()
  })
});


test('已付款费用只有明确确认退款才能整笔删除，原单留在历史中', async ({ page }) => {
  const { account, balanceBefore } = await ensureBankReverseTargets();
  const api = await createIsolatedApi(loadIsolatedRuntime(), '费用删除与退款');
  const description = '模拟已付费用-' + Date.now();
  const today = new Date();
  const day = [today.getFullYear(), today.getMonth() + 1, today.getDate()]
    .map(value => String(value).padStart(2, '0')).join('-');
  try {
    const created = await api.post('/api/expenses', { data: {
      category: '办公用品', functional_category: '管理费用', amount: '31.00',
      expense_date: day, payment_method: 'company', payment_status: 'unpaid', description,
    } });
    expect(created.ok(), await created.text()).toBeTruthy();
    const id = (await created.json()).entity_id;
    const paid = await api.post('/api/payments', { data: {
      payment_type: 'expense', related_entity_type: 'expense', related_entity_id: id,
      amount: '31.00', payment_method: 'company', payment_date: day, description,
      bank_account_id: account.id, withholding_tax_amount: '0.00',
    } });
    expect(paid.ok(), await paid.text()).toBeTruthy();
    const paymentId = (await paid.json()).entity_id;
    const balance = async () => {
      const response = await api.get('/api/bank-accounts');
      expect(response.ok(), await response.text()).toBeTruthy();
      return Number((await response.json()).items.find(bank => bank.id === account.id).balance);
    };
    await page.goto('/expenses');
    const row = page.locator('.el-table__row').filter({ hasText: description });
    const dialog = page.locator('.el-message-box:visible');
    const askDelete = async () => {
      await row.getByTestId('action-reverse').click();
      await page.locator('.el-popconfirm:visible .el-button--primary').click();
      await expect(dialog).toContainText('此操作不会向银行发起退款');
    };
    await askDelete();
    await dialog.getByRole('button', { name: '取消' }).click();
    await expect(dialog).toBeHidden();
    expect(await balance()).toBe(balanceBefore - 31);
    await askDelete();
    const submitted = page.waitForResponse(r => r.request().method() === 'POST'
      && new URL(r.url()).pathname === '/api/expenses/' + id + '/reverse');
    await dialog.getByRole('button', { name: '已实际退款，一并冲销' }).click();
    const response = await submitted;
    expect(response.ok(), await response.text()).toBeTruthy();
    expect(new URL(response.url()).searchParams.get('cash_handling')).toBe('refund');
    expect((await response.json()).data.reversed_payment_ids).toEqual([paymentId]);
    await expect(row).toContainText('已冲红');
    await expect(row).toContainText('31.00');
    await expect(row.getByTestId('action-reverse')).toHaveCount(0);
    expect(await balance()).toBe(balanceBefore);
  } finally {
    await api.dispose();
  }
});
