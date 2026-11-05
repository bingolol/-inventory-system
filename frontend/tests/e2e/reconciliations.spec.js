import { test, expect } from '@playwright/test';
import { loadIsolatedRuntime } from '../support/isolated-runtime.js';

const runtime = loadIsolatedRuntime();

const CUSTOMER = 'E2E往来对账客户';
const PRODUCT = 'E2E往来对账服务';
const SEED_NO = `E2E-RC-${runtime.run_id.slice(0, 12)}`;

const pad = (value) => String(value).padStart(2, '0');
const ymd = (date) => `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
const localToday = () => ymd(new Date());
// 早期区间：系统内不会有 2020 年的单据，期初与本期都为空，用于验证空状态。
const EMPTY_PERIOD = { start: '2020-01-01', end: '2020-12-31' };

test.describe('往来管理', () => {
  const pane = (page) => page.locator('.el-tab-pane:visible');
  const searchButton = (page) => pane(page).getByTestId('filter-search');

  test.beforeAll(async () => {
    // 造数：一张销项发票 → 自动生成客户与已完成销售单，对账汇总才有可断言的往来行。
    const headers = { 'Content-Type': 'application/json', 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user' };
    const post = async (path, data, extraHeaders = {}) => {
      const response = await fetch(`${runtime.backend_url}/api/${path}`, {
        method: 'POST',
        headers: { ...headers, ...extraHeaders },
        body: JSON.stringify(data),
      });
      const body = await response.json().catch(() => ({}));
      expect(response.ok, `${path} 失败：${JSON.stringify(body)}`).toBe(true);
      return body;
    };
    const login = await post('auth/login', { username: runtime.username, password: runtime.password });
    expect(login.access_token, '隔离测试登录应返回令牌').toBeTruthy();
    const auth = { Authorization: `Bearer ${login.access_token}`, 'X-Account-ID': String(runtime.account_id) };

    const product = await post('products', {
      name: PRODUCT,
      sku: SEED_NO,
      unit: '次',
      purchase_price: '0.00',
      sale_price: '100.00',
      min_stock: 0,
      track_inventory: false,
      initial_stock: 0,
    }, auth);
    const productId = product.entity_id || product.id;
    expect(productId, `商品创建未返回 id：${JSON.stringify(product)}`).toBeTruthy();

    const invoice = await post('invoices/quick', {
      invoice_no: SEED_NO,
      direction: 'out',
      invoice_type: 'ordinary',
      amount_with_tax: '101.00',
      tax_amount: '1.00',
      tax_rate: 0.01,
      counterparty_name: CUSTOMER,
      seller_name: 'E2E隔离测试公司',
      buyer_name: CUSTOMER,
      issue_date: localToday(),
      items: [{ product_id: productId, quantity: 1, unit_price: '100.00', tax_rate: 0.01 }],
      sale_order_action: 'auto_create',
      is_red_invoice: false,
    }, auth);
    expect(invoice.entity_id, `发票创建失败：${JSON.stringify(invoice)}`).toBeTruthy();
  });

  test.beforeEach(async ({ page }) => {
    await page.goto('/finance/receivable/aging');
    await expect(page.locator('.el-tabs__item.is-active')).toContainText('对账汇总');
    // 进页即按默认日期范围自动拉一次对账汇总；等汇总卡片出现再操作，避免与点击查询的响应混淆。
    await expect(pane(page).locator('.rc-stats')).toBeVisible();
  });

  const queryReconciliations = async (page) => {
    const pending = page.waitForResponse((response) =>
      response.url().includes('/api/reconciliations?') && response.request().method() === 'GET');
    await searchButton(page).click();
    const response = await pending;
    expect(response.ok(), await response.text()).toBe(true);
  };

  // ========== 页面加载 ==========
  test.describe('页面加载', () => {
    test('筛选区域正确显示', async ({ page }) => {
      const bar = pane(page).locator('.filter-bar');
      await expect(bar).toBeVisible();
      await expect(bar.locator('input[placeholder="开始日期"]')).toBeVisible();
      await expect(bar.locator('input[placeholder="结束日期"]')).toBeVisible();
      await expect(bar.getByTestId('filter-search')).toHaveText(/查询/);
      await expect(bar.getByTestId('filter-reset')).toHaveText(/重置/);
    });

    test('默认选中客户类型', async ({ page }) => {
      const customerRadio = page.locator('.el-radio:has-text("客户")').first();
      await expect(customerRadio).toHaveClass(/is-checked/);
    });

    test('默认日期范围为当月', async ({ page }) => {
      const now = new Date();
      const year = now.getFullYear();
      const month = String(now.getMonth() + 1).padStart(2, '0');

      const startInput = pane(page).locator('input[placeholder="开始日期"]');
      const endInput = pane(page).locator('input[placeholder="结束日期"]');

      await expect(startInput).toHaveValue(`${year}-${month}-01`);
      await expect(endInput).toHaveValue(new RegExp(`${year}-${month}-\\d{2}`));
    });
  });

  // ========== 筛选功能 ==========
  test.describe('筛选功能', () => {
    test('切换到供应商类型', async ({ page }) => {
      const pending = page.waitForResponse((response) =>
        response.url().includes('/api/suppliers') && response.request().method() === 'GET');
      await page.locator('.el-radio:has-text("供应商")').first().click();
      const response = await pending;
      expect(response.ok(), await response.text()).toBe(true);

      const supplierRadio = page.locator('.el-radio:has-text("供应商")').first();
      await expect(supplierRadio).toHaveClass(/is-checked/);
    });

    test('查询对账数据', async ({ page }) => {
      await queryReconciliations(page);

      const summaryRow = pane(page).locator('.rc-stats');
      await expect(summaryRow).toBeVisible();
      await expect(pane(page).locator('.el-table__row', { hasText: CUSTOMER })).toBeVisible();
    });
  });

  // ========== 数据展示 ==========
  test.describe('数据展示', () => {
    test('查询后显示汇总卡片', async ({ page }) => {
      await queryReconciliations(page);

      const stats = pane(page).locator('.rc-stats');
      await expect(stats).toBeVisible();
      for (const label of ['对方数量', '期初欠款', '本期发生', '已收/已付', '期末欠款', '发票金额']) {
        await expect(stats.locator('.rc-stat', { hasText: label })).toBeVisible();
      }
    });

    test('对账汇总表格列头正确', async ({ page }) => {
      await queryReconciliations(page);

      const table = pane(page).locator('.el-table').first();
      await expect(table).toBeVisible();
      for (const header of ['对方名称', '期初欠款', '本期发生', '已收/已付', '期末欠款', '发票金额', '单据数', '未结清']) {
        await expect(table.locator('th', { hasText: header })).toBeVisible();
      }
    });

    test('表格有数据时显示行', async ({ page }) => {
      await queryReconciliations(page);

      const rows = pane(page).locator('.el-table__row');
      expect(await rows.count()).toBeGreaterThan(0);
      const row = rows.filter({ hasText: CUSTOMER });
      await expect(row).toBeVisible();
      await expect(row).toContainText('101.00');
      await expect(row.locator('.status-badge')).toHaveText('1');
    });
  });

  // ========== 明细抽屉 ==========
  test.describe('明细抽屉', () => {
    const openDetail = async (page) => {
      await queryReconciliations(page);
      const row = pane(page).locator('.el-table__row', { hasText: CUSTOMER });
      await expect(row).toBeVisible();
      await row.getByRole('button', { name: '明细' }).click();
      await expect(page.locator('.el-drawer')).toBeVisible();
    };

    test('点击明细按钮打开抽屉', async ({ page }) => {
      await openDetail(page);

      const drawer = page.locator('.el-drawer');
      await expect(drawer).toContainText(`${CUSTOMER} - 对账明细`);
      await expect(drawer).toContainText('期末欠款');
    });

    test('明细抽屉包含对账明细表格', async ({ page }) => {
      await openDetail(page);

      const drawer = page.locator('.el-drawer');
      for (const header of ['日期', '描述', '金额', '状态']) {
        await expect(drawer.locator('th', { hasText: header })).toBeVisible();
      }
      await expect(drawer.locator('.el-table__row', { hasText: '销售单' })).toBeVisible();
    });
  });

  // ========== 空状态 ==========
  test.describe('空状态', () => {
    test('无数据显示空状态', async ({ page }) => {
      const range = EMPTY_PERIOD;
      const startInput = pane(page).locator('input[placeholder="开始日期"]');
      const endInput = pane(page).locator('input[placeholder="结束日期"]');
      await startInput.fill(range.start);
      await startInput.press('Enter');
      await endInput.fill(range.end);
      await endInput.press('Enter');
      await expect(startInput).toHaveValue(range.start);
      await expect(endInput).toHaveValue(range.end);

      await queryReconciliations(page);

      await expect(pane(page).locator('.el-empty__description')).toContainText('暂无数据');
    });
  });
});
