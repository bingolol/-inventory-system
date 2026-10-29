// @ts-check
// 巧游场景 · 从零建账全流程 E2E（空库 bootstrap → 模拟鼠标点击建账 → 黄金数字闭环）
// 运行环境：沙箱副本后端 :8001（INVENTORY_WORKSPACE），真库零触碰
//
// 业务剧本（复刻巧游模式，小规模纳税人 1%）：
//   采购 2 个配件 @100（普票全额入成本）→ 销售两笔 @495.05（1% 专票口径）
//   → 收款一笔 500 → 黄金闭环：
//     银行 500 + 应收 500 = 应付 202 + 销项税 9.90 + 利润 788.10 = 1000
import { test, expect } from '@playwright/test';

const BASE = 'http://localhost:5173';
const API = process.env.E2E_BACKEND_URL || 'http://localhost:8001';
const HEADERS = { 'X-Account-ID': '1' };
const SUPPLIER = '成都京东';
const CUSTOMER = '四川南山射钉紧固器材有限公司';
const PRODUCT = '变频器配件';

async function apiGet(request, path) {
  const res = await request.get(`${API}${path}`, { headers: HEADERS });
  expect(res.ok(), `GET ${path} -> ${res.status()}`).toBeTruthy();
  return res.json();
}

async function pickOption(page, text) {
  await page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: text }).first().click();
}

test('从零建账：主数据 → 采购入库 → 连续销售 → 收款找单 → 黄金闭环', async ({ page, request }) => {
  test.setTimeout(180000);
  const ts = Date.now();

  // ── 1. 建供应商（伙伴页 · 供应商 tab）──
  await page.goto(`${BASE}/partners?tab=suppliers`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: /新增供应商/ }).click();
  let dlg = page.locator('.el-dialog:visible');
  await dlg.locator('.pl-field').filter({ hasText: '名称' }).locator('input').fill(SUPPLIER);
  await dlg.getByRole('button', { name: '保存' }).click();
  await expect(dlg).toBeHidden();

  // ── 2. 建商品（售价 495.05 —— 复刻线切割维修的不含税售价）──
  await page.goto(`${BASE}/inventory-goods`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: /新增商品/ }).click();
  dlg = page.locator('.el-dialog:visible');
  await dlg.locator('.p-field').filter({ hasText: '商品名称' }).locator('input').fill(PRODUCT);
  await dlg.locator('.p-field').filter({ hasText: '编码' }).locator('input').fill(`PART-${ts}`);
  await dlg.locator('.p-field').filter({ hasText: '单位' }).locator('input').fill('个');
  await dlg.locator('.p-field').filter({ hasText: '进价' }).locator('input').fill('100');
  await dlg.locator('.p-field').filter({ hasText: '售价' }).locator('input').fill('495.05');
  await dlg.getByRole('button', { name: '保存' }).click();
  await expect(dlg).toBeHidden();

  // ── 3. 采购 2 个 @100，税率 1%（小规模普票口径）——保存即自动入库 ──
  await page.goto(`${BASE}/supply-chain`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: /新建采购/ }).first().click();
  dlg = page.locator('.el-dialog:visible');
  await expect(dlg).toBeVisible();

  await dlg.locator('.el-form-item').filter({ hasText: '供应商' }).locator('.el-select').first().click();
  await pickOption(page, SUPPLIER);
  await dlg.locator('.el-form-item').filter({ hasText: '税率' }).locator('.el-select').click();
  await pickOption(page, '1%');
  // 采购同走发票驱动：票号必填
  await dlg.locator('.el-form-item').filter({ hasText: '发票号码' }).locator('input').fill(`INV-PUR-${ts}`);
  await dlg.locator('.el-table .el-select').first().click();
  await pickOption(page, PRODUCT);
  // A1-采购侧：选商品自动带进价 100
  await expect(dlg.locator('.el-table__row').first().locator('.el-input-number input').nth(1))
    .toHaveValue(/100/);
  // 数量改 2
  await dlg.locator('.el-table__row').first().locator('.el-input-number input').nth(0).fill('2');
  await dlg.getByRole('button', { name: /确认采购/ }).click();
  await expect(dlg).toBeHidden({ timeout: 20000 });

  // ── 4. 销售 ×2：A1 带价 + A2 连续录单 + A4 记忆写入 ──
  await page.goto(`${BASE}/sales-customers`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: /新建销售/ }).click();
  dlg = page.locator('.el-dialog:visible');

  // 客户 allow-create：输入新客户名并选中创建项
  const custSelect = dlg.locator('.el-form-item').filter({ hasText: '客户' }).locator('.el-select').first();
  await custSelect.click();
  await custSelect.locator('input').last().fill(CUSTOMER);
  // 等 allow-create 生成的同名选项出现再点，替代固定 400ms
  await expect(page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: CUSTOMER }).first()).toBeVisible();
  await pickOption(page, CUSTOMER);

  await dlg.locator('.el-form-item').filter({ hasText: '税率' }).locator('.el-select').click();
  await pickOption(page, '1%');
  await dlg.locator('.el-form-item').filter({ hasText: '发票号码' }).locator('input').fill(`INV-E2E-${ts}-A`);
  await dlg.locator('.el-table .el-select').first().click();
  await pickOption(page, PRODUCT);
  await expect(dlg.locator('.el-table__row').first().locator('.el-input-number input').nth(1))
    .toHaveValue(/495\.05/);

  // A2：保存并新增 —— 不关窗、表头保留、发票号清空
  await dlg.getByRole('button', { name: '保存并新增' }).click();
  await expect(dlg.locator('.el-alert').filter({ hasText: '销售成功' })).toBeVisible();
  await expect(dlg).toBeVisible();
  await expect(dlg.locator('.el-form-item').filter({ hasText: '客户' }).locator('.el-select').first())
    .toContainText(CUSTOMER);
  await expect(dlg.locator('.el-form-item').filter({ hasText: '发票号码' }).locator('input')).toHaveValue('');

  // 第二张
  await dlg.locator('.el-form-item').filter({ hasText: '发票号码' }).locator('input').fill(`INV-E2E-${ts}-B`);
  await dlg.locator('.el-table .el-select').first().click();
  await pickOption(page, PRODUCT);
  await expect(dlg.locator('.el-table__row').first().locator('.el-input-number input').nth(1))
    .toHaveValue(/495\.05/);
  await dlg.getByRole('button', { name: /确认销售/ }).click();
  await expect(dlg).toBeHidden({ timeout: 20000 });

  // ── 落库核对：票面保真（税率跟随表单选择 1%，不推导）──
  const sales = await apiGet(request, `/api/sales?customer_name=${encodeURIComponent(CUSTOMER)}&limit=20`);
  expect(sales.items, '两张销售单应存在').toHaveLength(2);
  for (const o of sales.items) {
    expect(Number(o.items[0].unit_price)).toBeCloseTo(495.05, 4);
    expect(Number(o.items[0].tax_rate)).toBeCloseTo(0.01, 4);
    expect(o.payment_status).toBe('unpaid');
    expect(o.status).toBe('completed');
  }
  const saleIds = sales.items.map((o) => o.id);

  const invs = await apiGet(request, `/api/invoices?counterparty_name=${encodeURIComponent(CUSTOMER)}&limit=20`);
  for (const no of [`INV-E2E-${ts}-A`, `INV-E2E-${ts}-B`]) {
    const inv = invs.items.find((i) => i.invoice_no === no);
    expect(inv, `销项发票 ${no} 应存在`).toBeTruthy();
    expect(Number(inv.amount_without_tax)).toBeCloseTo(495.05, 2);
    expect(Number(inv.tax_amount)).toBeCloseTo(4.95, 2);
    expect(Number(inv.amount_with_tax)).toBeCloseTo(500.0, 2);
    expect(Number(inv.tax_rate)).toBeCloseTo(0.01, 4);
  }

  const pur = await apiGet(request, '/api/purchases?limit=20');
  expect(pur.items, '采购单应存在').toHaveLength(1);
  expect(Number(pur.items[0].items[0].unit_price)).toBeCloseTo(100, 4);

  // 库存：采 2 卖 2 → 归零
  const inv2 = await apiGet(request, '/api/inventory?page_size=50');
  const part = inv2.items.find((i) => i.product_name === PRODUCT);
  expect(part, '商品应有库存记录').toBeTruthy();
  expect(part.quantity, '采购2销售2后库存应为0').toBe(0);

  // ── 5. A3 收款找单：客户筛选 → 只出本客户未结单 → 收一笔 500 ──
  await page.goto(`${BASE}/funds/transactions`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: /新增收款/ }).click();
  const rdlg = page.locator('.el-dialog:visible');
  await expect(rdlg).toBeVisible();

  await rdlg.locator('.el-form-item').filter({ hasText: '客户（筛选）' }).locator('.el-select').click();
  // 选客户会按客户拉取未结清销售单；等该请求返回再打开关联单据下拉
  const refsLoaded = page.waitForResponse((res) =>
    res.url().includes('/api/sales?') && res.url().includes('payment_status=unpaid'));
  await pickOption(page, CUSTOMER);
  await refsLoaded;

  await rdlg.locator('.el-form-item').filter({ hasText: '关联单据' }).locator('.el-select').click();
  const opts = await page.locator('.el-select-dropdown:visible .el-select-dropdown__item').allInnerTexts();
  const nos = sales.items.map((o) => o.order_no);
  expect(opts.filter((t) => nos.some((n) => t.includes(n))), `下拉应含两张新单: ${opts.join('|')}`).toHaveLength(2);
  await page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: nos[0] }).first().click();

  await rdlg.locator('.el-form-item').filter({ hasText: '收款金额' }).locator('input').fill('500');
  await rdlg.getByRole('button', { name: '保存' }).click();
  await expect(rdlg).toBeHidden({ timeout: 20000 });

  const paid = await apiGet(request, `/api/sales?customer_name=${encodeURIComponent(CUSTOMER)}&payment_status=paid&limit=20`);
  const unpaid = await apiGet(request, `/api/sales?customer_name=${encodeURIComponent(CUSTOMER)}&payment_status=unpaid&limit=20`);
  expect(paid.items.map((o) => o.id)).toContain(saleIds[0]);
  expect(unpaid.items.map((o) => o.id)).toEqual([saleIds[1]]);

  // ── 6. A4 税率记忆：重开弹窗选同客户 → 预填上次用的 1% ──
  await page.goto(`${BASE}/sales-customers`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: /新建销售/ }).click();
  const dlg2 = page.locator('.el-dialog:visible');
  await dlg2.locator('.el-form-item').filter({ hasText: '客户' }).locator('.el-select').first().click();
  await pickOption(page, CUSTOMER);
  await expect(dlg2.locator('.el-form-item').filter({ hasText: '税率' }).locator('.el-select input').first())
    .toHaveValue(/1%/);
  await dlg2.getByRole('button', { name: '取消' }).click();

  // ── 7. 黄金闭环：BS 必须平衡且关键数字精确 ──
  const today = new Date().toISOString().slice(0, 10);
  const bs = await apiGet(request, `/api/financial-reports/balance-sheet?date=${today}&reconcile=true`);
  console.log('════ 从零建账 BS（当日）═══');
  console.log(`balanced=${bs.balanced} 银行=${bs.ending_bank} 应收=${bs.accounts_receivable} 存货=${bs.inventory} 应付=${bs.accounts_payable} 留存=${bs.retained_earnings} 总资产=${bs.total_assets}`);
  expect(bs.balanced, 'BS 必须平衡').toBe(true);
  expect(bs._reconciliation.summary.all_matched, '双路径对账全部匹配').toBe(true);
  expect(Number(bs.ending_bank)).toBeCloseTo(500, 2);
  expect(Number(bs.accounts_receivable)).toBeCloseTo(500, 2);
});
