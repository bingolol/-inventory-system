// @ts-check
// 巧游电子 真实数据 E2E —— 运行在沙箱副本上（INVENTORY_WORKSPACE 后端 :8001）
//
// 黄金基准：《巧游电子_完整账务数据与操作困难总结.md》
// 口径纪律：税率/税额是票面事实（L1 输入），测试只验证"表单输入 → 落库保真"，绝不推断税率。
import { test, expect } from '@playwright/test';

const BASE = 'http://localhost:5173';
const API = process.env.E2E_BACKEND_URL || 'http://localhost:8001';
const HEADERS = { 'X-Account-ID': '1' };
const CUSTOMER = '四川南山射钉紧固器材有限公司';

async function apiGet(request, path) {
  const res = await request.get(`${API}${path}`, { headers: HEADERS });
  expect(res.ok(), `GET ${path} -> ${res.status()}`).toBeTruthy();
  return res.json();
}

// ─────────────────────────────────────────────────────────
// 黄金预检（只读）：沙箱库与文档逐票核对
// ─────────────────────────────────────────────────────────
test('黄金预检：历史发票票面税率/税额与文档一致', async ({ request }) => {
  // 南山射钉 7 张维修专票全部 1%（小规模期间票面事实）
  const ns = await apiGet(request, `/api/invoices?counterparty_name=${encodeURIComponent('南山射钉')}&limit=50`);
  const docInvoices = [
    { without: 495.05, tax: 4.95, with: 500.0 },    // 线切割维修
    { without: 1485.15, tax: 14.85, with: 1500.0 }, // 维修扫地机
    { without: 990.1, tax: 9.9, with: 1000.0 },     // 变频器维修
    { without: 4950.5, tax: 49.5, with: 5000.0 },   // 行车维修
    { without: 1188.12, tax: 11.88, with: 1200.0 }, // 温度模块维修
    { without: 2376.24, tax: 23.76, with: 2400.0 }, // 除湿机压缩机更换
    { without: 1782.18, tax: 17.82, with: 1800.0 }, // PLC工时费
  ];
  for (const d of docInvoices) {
    const hit = ns.items.find(
      (i) => Math.abs(Number(i.amount_without_tax) - d.without) < 0.01
    );
    expect(hit, `文档发票 ${d.without} 应存在于系统`).toBeTruthy();
    expect(Number(hit.tax_rate), `${d.without} 票面税率应 1%`).toBeCloseTo(0.01, 4);
    expect(Number(hit.tax_amount)).toBeCloseTo(d.tax, 2);
    expect(Number(hit.amount_with_tax)).toBeCloseTo(d.with, 2);
  }

  // 联通信息系统服务 6%（一般纳税人票面事实）
  const lt = await apiGet(request, `/api/invoices?counterparty_name=${encodeURIComponent('联通')}&limit=20`);
  const ltInv = lt.items.find((i) => Math.abs(Number(i.amount_without_tax) - 20600) < 0.01);
  expect(ltInv, '联通 20600 发票应存在').toBeTruthy();
  expect(Number(ltInv.tax_rate)).toBeCloseTo(0.06, 4);
  expect(Number(ltInv.tax_amount)).toBeCloseTo(1236, 2);
  expect(Number(ltInv.amount_with_tax)).toBeCloseTo(21836, 2);
});

test('黄金预检：BS 自洽平衡 + 输出与文档的差异清单（审计发现，不作失败）', async ({ request }) => {
  const bs = await apiGet(request, '/api/financial-reports/balance-sheet?date=2026-06-30&reconcile=true');
  expect(bs.balanced, 'BS 必须借贷平衡').toBe(true);
  expect(bs._reconciliation.summary.all_matched, '双路径对账必须全部匹配').toBe(true);

  const DOC = {
    total_assets: 36705.20,
    other_payable: 25088.33,
    ending_bank: 35015.04,
    other_receivable: 112.41,
    surcharge_liability: 44.71,
  };
  console.log('════ 巧游 BS 对照（2026-06-30）：系统实际 vs 文档 ════');
  for (const [k, docV] of Object.entries(DOC)) {
    const actual = Number(bs[k]);
    const diff = (actual - docV).toFixed(2);
    console.log(`${diff === '0.00' ? '✓' : '✗'} ${k}: 实际=${actual} 文档=${docV} 差异=${diff}`);
  }
  console.log(`ℹ 已知审计发现：历史销售单 total_price 存在双重计税污染（行价存了含税值又加税），见会话报告`);
});

// ─────────────────────────────────────────────────────────
// 写入流（鼠标模拟）：A1 自动带价 → A2 保存并新增 → 落库核对 → A3 收款找单闭环 → A4 税率记忆
// ─────────────────────────────────────────────────────────
test('销售录入全流程：自动带价/连续录单/落库保真/收款找单/税率记忆', async ({ page, request }) => {
  test.setTimeout(120000);
  const ts = Date.now();
  const INV_A = `INV-E2E-${ts}-A`;
  const INV_B = `INV-E2E-${ts}-B`;

  await page.goto(`${BASE}/sales-customers`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: '新建销售' }).click();
  const dlg = page.locator('.el-dialog:visible');
  await expect(dlg).toBeVisible();

  const formItem = (label) => dlg.locator('.el-form-item').filter({ hasText: label });
  const pickSelectOption = async (text) => {
    await page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
      .filter({ hasText: text }).first().click();
  };

  // 客户（allow-create 下拉选已有客户）
  await formItem('客户').locator('.el-select').first().click();
  await pickSelectOption(CUSTOMER);
  await expect(formItem('客户').locator('.el-select').first()).toContainText(CUSTOMER);

  // 税率：显式选择 1% —— 与该客户历史票面一致（操作者照抄发票，系统不得代选）
  await formItem('税率').locator('.el-select').click();
  await pickSelectOption('1%');

  // 发票号码 + 商品（服务类，track_inventory=false）
  await formItem('发票号码').locator('input').fill(INV_A);
  await dlg.locator('.el-table .el-select').first().click();
  await pickSelectOption('线切割维修');

  // A1：选商品后单价自动带出 495.05（Product.sale_price_l3，不含税口径）
  const priceInput = dlg.locator('.el-table__row').first().locator('.el-input-number input').nth(1);
  await expect(priceInput).toHaveValue(/495\.05/);

  // A2：保存并新增 —— 弹窗不关、表头保留、明细与发票号清空
  await dlg.getByRole('button', { name: '保存并新增' }).click();
  await expect(dlg.locator('.el-alert').filter({ hasText: '销售成功' })).toBeVisible();
  await expect(formItem('客户').locator('.el-select input').first()).toHaveValue(CUSTOMER);
  await expect(formItem('发票号码').locator('input')).toHaveValue('');
  const priceAfterReset = dlg.locator('.el-table__row').first().locator('.el-input-number input').nth(1);
  await expect(priceAfterReset).not.toHaveValue(/495\.05/);

  // 连续录第二张（同客户同商品，新发票号）
  await formItem('发票号码').locator('input').fill(INV_B);
  await dlg.locator('.el-table .el-select').first().click();
  await pickSelectOption('线切割维修');
  await expect(dlg.locator('.el-table__row').first().locator('.el-input-number input').nth(1))
    .toHaveValue(/495\.05/);
  await dlg.getByRole('button', { name: '确认销售' }).click();
  await expect(dlg).toBeHidden();

  // ── 落库核对：表单输入 → API 保真（税率跟随表单选择，不推导）──
  const sales = await apiGet(request, `/api/sales?customer_name=${encodeURIComponent(CUSTOMER)}&limit=50`);
  const mine = sales.items.filter((o) => (o.notes || '').includes(ts));
  expect(mine, '应找到本次创建的两张销售单').toHaveLength(2);
  for (const o of mine) {
    expect(o.items[0].unit_price).toBeCloseTo(495.05, 4);
    expect(Number(o.items[0].tax_rate)).toBeCloseTo(0.01, 4);
    expect(o.payment_status).toBe('unpaid');
  }

  const invList = await apiGet(request, `/api/invoices?counterparty_name=${encodeURIComponent(CUSTOMER)}&limit=50`);
  for (const no of [INV_A, INV_B]) {
    const inv = invList.items.find((i) => i.invoice_no === no);
    expect(inv, `发票 ${no} 应存在`).toBeTruthy();
    expect(Number(inv.amount_without_tax)).toBeCloseTo(495.05, 2);
    expect(Number(inv.tax_amount)).toBeCloseTo(4.95, 2);
    expect(Number(inv.amount_with_tax)).toBeCloseTo(500.0, 2);
    expect(Number(inv.tax_rate)).toBeCloseTo(0.01, 4);
  }
  const saleIds = mine.map((o) => o.id);

  // ── A3：收款找单 —— 客户筛选后下拉只出该客户的未结清单，含本次两张 ──
  await page.goto(`${BASE}/funds/transactions`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: '新增收款' }).click();
  const rdlg = page.locator('.el-dialog:visible');
  await expect(rdlg).toBeVisible();

  await rdlg.locator('.el-form-item').filter({ hasText: '客户（筛选）' }).locator('.el-select').click();
  // 选客户会按客户拉取未结清销售单；等该请求返回再打开关联单据下拉
  const refsLoaded = page.waitForResponse((res) =>
    res.url().includes('/api/sales?') && res.url().includes('payment_status=unpaid'));
  await page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: CUSTOMER }).first().click();
  await refsLoaded;

  await rdlg.locator('.el-form-item').filter({ hasText: '关联单据' }).locator('.el-select').click();
  const optionTexts = await page.locator('.el-select-dropdown:visible .el-select-dropdown__item').allInnerTexts();
  const myOrders = mine.map((o) => o.order_no);
  const matched = optionTexts.filter((t) => myOrders.some((no) => t.includes(no)));
  expect(matched.length, `未结清下拉应包含本次两张新单，实际选项: ${optionTexts.join(' | ')}`).toBe(2);
  await page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: myOrders[0] }).first().click();

  await rdlg.locator('.el-form-item').filter({ hasText: '收款金额' }).locator('input').fill('500');
  await rdlg.getByRole('button', { name: '保存' }).click();
  await expect(rdlg).toBeHidden({ timeout: 15000 });

  // 收款后：第一张变 paid，第二张仍 unpaid
  const paidList = await apiGet(request, `/api/sales?customer_name=${encodeURIComponent(CUSTOMER)}&payment_status=paid&limit=50`);
  expect(paidList.items.map((o) => o.id)).toContain(saleIds[0]);
  const unpaidList = await apiGet(request, `/api/sales?customer_name=${encodeURIComponent(CUSTOMER)}&payment_status=unpaid&limit=50`);
  expect(unpaidList.items.map((o) => o.id)).not.toContain(saleIds[0]);
  expect(unpaidList.items.map((o) => o.id)).toContain(saleIds[1]);

  // ── A4：税率记忆 —— 重开弹窗选同客户，预填上次使用的 1%，且可改 ──
  await page.goto(`${BASE}/sales-customers`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: '新建销售' }).click();
  const dlg2 = page.locator('.el-dialog:visible');
  await expect(dlg2).toBeVisible();
  await dlg2.locator('.el-form-item').filter({ hasText: '客户' }).locator('.el-select').first().click();
  await page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: CUSTOMER }).first().click();
  await expect(dlg2.locator('.el-form-item').filter({ hasText: '税率' }).locator('.el-select input').first())
    .toHaveValue(/1%/);
  await dlg2.getByRole('button', { name: '取消' }).click();

  // ── 终检：BS 仍然平衡 ──
  const bsAfter = await apiGet(request, '/api/financial-reports/balance-sheet?date=2026-08-23&reconcile=true');
  expect(bsAfter.balanced).toBe(true);
});
