// @ts-check
// 巧游电子 全量账务重演 E2E —— 模拟前端点击录入 67 笔业务 + 黄金报表校验
// 运行环境：沙箱副本后端 :8001（INVENTORY_WORKSPACE），真库零触碰
//
// 渠道策略（前后端验证视角）：
//   UI 点击：主数据(除商品)/销售/收款/银行直录/垫付费用/月结/附加税申报
//   API 降级（前端缺口，见报告）：商品创建(无 track_inventory 字段)/VAT 申报(无 UI 入口)/
//            缴税付款(走 /api/payments，税款不走个人垫付入口)/纳税人切换(有 HTTP 端点但无 UI)
// 黄金基准：巧游电子独立重建草稿（Desktop/inventory-system/巧游电子_独立重建草稿_20261030）
//   各笔税款的 tax_type/tax_period/金额/缴款日期取自草稿 payments 表已入账的真实缴款记录。
import { test, expect } from '@playwright/test';
import fs from 'node:fs';
import { loadIsolatedRuntime } from '../support/isolated-runtime.js';

const runtime = loadIsolatedRuntime({ required: false });
const BASE = runtime?.frontend_url || 'http://localhost:5173';
const API = runtime?.backend_url || process.env.E2E_BACKEND_URL || 'http://127.0.0.1:8001';
const HEADERS = {
  'X-Account-ID': String(runtime?.account_id || 1),
  'X-Operator': 'user',
};
if (runtime) {
  HEADERS['X-Instance-ID'] = runtime.identity.instance_id;
  const state = JSON.parse(fs.readFileSync(runtime.auth_state, 'utf8'));
  const origin = state.origins.find(entry =>
    entry.localStorage?.some(item => item.name === 'auth_access_token'));
  const values = Object.fromEntries(origin.localStorage.map(item => [item.name, item.value]));
  HEADERS.Authorization = `Bearer ${values.auth_access_token}`;
}
const ACCOUNT_ID = Number(runtime?.account_id || 1);

const CUSTOMER_NS = '四川南山射钉紧固器材有限公司';
const CUSTOMER_LT = '中国联通宜宾分公司';
const ADVANCER = '陈洪亮';

// ── 商品（服务类 track_inventory=false；进价/售价均为不含税口径）──
const PRODUCTS = [
  { name: '线切割维修', unit: '次', sale: 495.05 },
  { name: '维修扫地机换电池', unit: '组', sale: 1485.15 },
  { name: '一体机变频器维修', unit: '次', sale: 990.10 },
  { name: '行车维修', unit: '次', sale: 4950.50 },
  { name: '温度模块维修', unit: '次', sale: 1188.12 },
  { name: '除湿机压缩机更换', unit: '次', sale: 2376.24 },
  { name: 'PLC工时费+欧姆龙模块', unit: '次', sale: 1782.18 },
  { name: '信息系统服务', unit: '次', sale: 20600.00 },
  { name: '技术服务费-小米', unit: '次', purchase: 124.71 },
  { name: '安全带-京东工业', unit: '个', purchase: 37.15 },
  { name: '定时器-成都京东', unit: '个', purchase: 24.67 },
];

// ── 南山射钉销售专票 ×7 ──
const SALES_NS = [
  { date: '2025-12-12', product: '线切割维修', no: '25512000000304166686' },
  { date: '2025-12-12', product: '维修扫地机换电池', no: '25512000000304163606' },
  { date: '2026-01-19', product: '一体机变频器维修', no: '26512000000246621721' },
  { date: '2026-01-19', product: '行车维修', no: '26512000000246592186' },
  { date: '2026-03-14', product: '温度模块维修', no: '26514000000054632956' },
  { date: '2026-04-21', product: '除湿机压缩机更换', no: '26512000001644328636' },
  { date: '2026-04-21', product: 'PLC工时费+欧姆龙模块', no: '26512000001644158521' },
];
// 联通销售专票 @6%
const SALE_LT = { date: '2026-06-17', product: '信息系统服务', no: 'QY-LT-2026001', rate: '6%', amount: 21836 };

// 收款（南山射钉）
const RECEIPTS_NS = [
  { amount: 500.00, date: '2025-12-18' },
  { amount: 1500.00, date: '2025-12-18' },
  { amount: 1000.00, date: '2026-02-05' },
  { amount: 5000.00, date: '2026-02-05' },
  { amount: 1200.00, date: '2026-05-20' },
  { amount: 2400.00, date: '2026-05-20' },
  { amount: 1800.00, date: '2026-05-20' },
];

// 银行直录（利息收入 / 银行手续费）
const BANK_ENTRIES = [
  { type: '利息收入', amount: 0.01, date: '2025-12-21', desc: '农行利息' },
  { type: '银行手续费', amount: 50.00, date: '2025-12-24', desc: '开户费' },
  { type: '银行手续费', amount: 22.80, date: '2025-12-24', desc: '信息费' },
  { type: '银行手续费', amount: 150.00, date: '2026-01-24', desc: '账户年费' },
  { type: '利息收入', amount: 0.60, date: '2026-03-21', desc: '农行利息' },
  { type: '利息收入', amount: 1.23, date: '2026-06-21', desc: '农行利息' },
];

// 垫付费用（UI 科目下拉可覆盖：管理费用/销售费用/固定资产）
const RENT_DATES = ['2025-12-31', '2026-01-15', '2026-02-15', '2026-03-15', '2026-04-30', '2026-05-31', '2026-06-30'];
const ADVANCES_UI = [
  ...RENT_DATES.flatMap((d) => ([
    { subject: '管理费用', amount: 1300.00, date: d, desc: '房租' },
    { subject: '管理费用', amount: 120.00, date: d, desc: '水电' },
  ])),
  { subject: '管理费用', amount: 2518.90, date: '2026-03-21', desc: 'CPU+主板' },
  { subject: '管理费用', amount: 69.90, date: '2026-03-27', desc: '电脑机箱' },
  { subject: '固定资产', amount: 1665.67, date: '2026-04-04', desc: '显示器(拼多多)' },
  { subject: '管理费用', amount: 5387.00, date: '2026-06-17', desc: '联通项目硬件成本(白条)' },
  { subject: '管理费用', amount: 1500.00, date: '2026-06-17', desc: '联通项目安装费(白条)' },
  { subject: '销售费用', amount: 3500.00, date: '2026-06-17', desc: '联通项目销售佣金(白条)' },
];

// 缴税付款（API 降级：税款不走进个人垫付入口 —— 9d2b00df 起 2221xx 借方一律改道 /api/payments）
// tax_type/tax_period/金额/缴款日期逐笔照抄重建草稿 payments 表已入账的真实缴款记录。
const TAX_PAYMENTS = [
  { taxType: 'vat', period: '2025-Q4', amount: 19.80, date: '2026-01-07', desc: '缴Q4增值税' },
  { taxType: 'surcharge', period: '2025-Q4', amount: 0.69, date: '2026-01-07', desc: '缴Q4城建税' },
  { taxType: 'vat', period: '2026-Q1', amount: 71.28, date: '2026-04-19', desc: '缴Q1增值税' },
  { taxType: 'surcharge', period: '2026-Q1', amount: 2.49, date: '2026-04-19', desc: '缴Q1城建税' },
  { taxType: 'vat', period: '2026-Q2', amount: 41.58, date: '2026-06-26', desc: '缴Q2小规模增值税' },
  { taxType: 'surcharge', period: '2026-Q2', amount: 1.45, date: '2026-06-26', desc: '缴Q2城建税' },
  { taxType: 'vat', period: '2026-06', amount: 1236.00, date: '2026-07-14', desc: '缴6月增值税' },
  { taxType: 'surcharge', period: '2026-06', amount: 43.26, date: '2026-07-14', desc: '缴6月城建税' },
];

// 滞纳金仍走个人垫付入口：6711 不以 222 开头，不在改道范围内（草稿 PA-2026-0006）
const LATE_FEE_ADVANCES = [
  { code: '6711', amount: 3.98, date: '2026-06-26', desc: 'Q1所得税滞纳金（缴款书351156260600038409）' },
];

// 三笔企业所得税不入回放：2025年度申报87.84/实缴87.76、2026-Q1申报应补6.39/实缴118.81
// 均未在底稿入账，且 /api/payments 要求所得税属期为季度、金额逐分等于申报快照剩余应缴；
// 底稿明确「不通过伪造季度申报或修改历史数额绕过校验」（代码待修清单第15行、重建核对第28行）。
// 2026-11-03 bigboss 拍板：与底稿保持一致，三笔均不录入，差额在 P6 文档对照表单列。

// VAT 申报（API 降级）→ [期间, 纳税人类型, 底稿实际申报数, 原申报日期(底稿有则填), 来源证据]
const VAT_DECLARATIONS = [
  ['2025-Q4', 'small_scale', 19.80, '2026-01-07', '税务申报及缴款查询；草稿 2025Q4 核对快照'],
  ['2026-Q1', 'small_scale', 71.28, '2026-04-17', '税务申报查询原申报数71.28（系统计算建议71.29）'],
  ['2026-Q2', 'small_scale', 41.58, null, '历史小规模增值税申报与缴款查询'],
  ['2026-06', 'general', 1236.00, null, '历史增值税申报与缴款查询'],
];

// 附加税申报（UI 录入，税局 L1 数）→ [期间, 城建, 教育, 地方教育]
const SURCHARGES = [
  ['2025-Q4', 0.69, 0, 0],
  ['2026-Q1', 2.49, 0, 0],
  ['2026-Q2', 1.45, 0, 0],
  ['2026-06', 43.26, 0, 0],
];

// 采购发票（API 降级：采购弹窗无业务日期字段）→ 不含税单价 ×税率
// 2026-11-03 需求方拍定：这三笔按公司采购入账（payment_method=company，贷 2202 应付），
// 原归档脚本票面备注「陈洪亮垫付」作废，不再传 advancer_name / advance_date。
// 依据：重建草稿里没有这三张票（草稿进项只有设备 11050@2026-09-28 与 4 批维修材料
// 2182.60@04-20/24/21/20），实际采购日期与垫付日期都没有底稿真值 —— 旧归档脚本只传
// 开票日，而当年代码正是把开票日默认当采购日，那是 96491c6a 反猜值规则拦的猜测。
// 三要素只在 private_advance 下必填，因此改判后不填、不猜；底稿也没有这三笔的付款记录，
// 不编付款 —— 这笔应付保持未付，在 P6 单列成行。
const PURCHASES = [
  { supplier: '成都京东', product: '定时器-成都京东', rate: '13%', type: '普通发票', date: '2026-06-02', no: '26517000000432107562' },
  { supplier: '京东工业', product: '安全带-京东工业', rate: '13%', type: '普通发票', date: '2026-06-23', no: '26117000000919330358' },
  { supplier: '小米', product: '技术服务费-小米', rate: '6%', type: '专用发票', date: '2026-06-25', no: '26117000000605776711' },
];


// ───────────────────────── helpers ─────────────────────────
async function apiGet(request, path) {
  const res = await request.get(`${API}${path}`, { headers: HEADERS });
  expect(res.ok(), `GET ${path} -> ${res.status()}`).toBeTruthy();
  return res.json();
}
async function apiPost(request, path, data) {
  const res = await request.post(`${API}${path}`, { data, headers: HEADERS });
  expect(res.ok(), `POST ${path} -> ${res.status()}: ${await res.text().catch(() => '')}`).toBeTruthy();
  return res.json().catch(() => ({}));
}
async function apiPut(request, path, data) {
  const res = await request.put(`${API}${path}`, { data, headers: HEADERS });
  expect(res.ok(), `PUT ${path} -> ${res.status()}: ${await res.text().catch(() => '')}`).toBeTruthy();
  return res.json().catch(() => ({}));
}
const dlgOf = (page) => page.locator('.el-dialog:visible');
// 通用字段定位：页面混用 el-form-item 与自定义 FormField(.ff)/p-field/pl-field
const formItem = (scope, label) => scope.locator(':is(.el-form-item, .ff, .p-field, .pl-field)').filter({ hasText: label });
async function pick(page, text) {
  await page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: text }).first().click();
  // 等下拉真正收起（v-show 关闭即不可见），替代等动画的固定睡眠
  await expect(page.locator('.el-select-dropdown:visible')).toHaveCount(0);
}

/** el-date-picker 输入业务日期（value-format YYYY-MM-DD） */
async function fillDate(page, scope, value) {
  const input = scope.locator('input').first();
  await input.click();
  await input.fill(value);
  await input.press('Enter');
  // Enter 提交后面板收起，等面板不可见
  await expect(page.locator('.el-picker-panel:visible')).toHaveCount(0);
}

/** 按票号定位发票。
 *  /api/invoices 只支持 direction/invoice_type/year/quarter/certification_status 筛选，
 *  没有 counterparty_name，分页参数是 page/page_size（limit 会被忽略）；
 *  而 globalSetup 的分页预置会先占掉 1..22 号，按默认 20 条一页取不到本回放的票 ——
 *  所以按方向整页取回后在本地按票号定位，客户归属改用下面的断言校验。 */
async function findInvoice(request, direction, invoiceNo) {
  const data = await apiGet(request, `/api/invoices?direction=${direction}&page_size=500`);
  return data.items.find((i) => i.invoice_no === invoiceNo);
}

/** UI：新建一笔销售专票 */
async function uiCreateSale(page, { customer, rate = '1%', no, date, product }) {
  await page.goto(`${BASE}/sales-customers`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: '新建销售' }).click();
  const dlg = dlgOf(page);
  await expect(dlg).toBeVisible();

  const custSel = formItem(dlg, '客户').locator('.el-select').first();
  await custSel.click();
  await pick(page, customer);

  await formItem(dlg, '税率').locator('.el-select').first().click();
  await pick(page, rate);

  await formItem(dlg, '发票号码').locator('input').fill(no);
  await formItem(dlg, '发票类型').locator('.el-select').click();
  await pick(page, '专用发票');

  await fillDate(page, formItem(dlg, '日期'), date);

  const sel = dlg.locator('.el-table .el-select').first();
  await expect(sel).toBeVisible();
  await sel.click({ force: true }); // 表格内 select 动画不稳定，force 规避
  await pick(page, product);

  await expect(dlg.locator('.el-table__row').first().locator('.el-input-number input').nth(1))
    .not.toHaveValue(/^0/);

  await dlg.getByRole('button', { name: /确认销售/ }).click();
  await expect(dlg).toBeHidden({ timeout: 20000 });
}

/** API：采购发票（缺口 #6：采购弹窗 show-date=false，业务日期无法按票面录入） */
async function apiCreatePurchase(request, { supplier, product, rate, type, date, no }) {
  const rateNum = parseFloat(rate) / 100;
  const without = Math.round((PRODUCTS.find((x) => x.name === product).purchase + Number.EPSILON) * 100) / 100;
  const tax = Math.round((without * rateNum + Number.EPSILON) * 100) / 100;
  let pid = productIds[product];
  if (!pid) {
    const list = await apiGet(request, `/api/products?page_size=50`);
    pid = list.items.find((x) => x.name === product)?.id;
  }
  expect(pid, `商品 ${product} 应存在`).toBeTruthy();
  await apiPost(request, '/api/invoices/quick', {
    invoice_no: no,
    direction: 'in',
    invoice_type: type === '专用发票' ? 'special' : 'ordinary',
    amount_without_tax: without,
    tax_amount: tax,
    amount_with_tax: Math.round((without + tax + Number.EPSILON) * 100) / 100,
    tax_rate: rateNum,
    counterparty_name: supplier,
    seller_name: supplier,
    buyer_name: '公司账本',
    issue_date: date,
    items: [{ product_id: pid, quantity: 1, unit_price: without, tax_rate: rateNum }],
    purchase_order_action: 'auto_create',
    payment_method: 'company',
    is_red_invoice: false,
  });
  // 改判的落地校验：往来必须是"公司采购 + 应付未付"。底稿没有这三笔的付款记录，
  // 所以不编付款，只锁住它挂着未付；P6 把这笔应付余额差异单列成行。
  const inv = await findInvoice(request, 'in', no);
  expect(inv, `采购发票 ${no} 应存在`).toBeTruthy();
  expect(inv.related_order_id, `${no} 应自动生成采购单`).toBeTruthy();
  const order = await apiGet(request, `/api/purchases/${inv.related_order_id}`);
  expect(order.payment_method, `${no} 应记为公司采购`).toBe('company');
  expect(order.payment_status, `${no} 应付应挂未付（底稿无付款记录）`).toBe('unpaid');
}


/** UI：收款找单（按金额匹配该客户未结单） */
async function uiReceipt(page, request, { customer, amount, date }) {
  const unpaid = await apiGet(request, `/api/sales?customer_name=${encodeURIComponent(customer)}&payment_status=unpaid&page_size=200`);
  const target = unpaid.items.find((o) => Math.abs(Number(o.total_price) - amount) < 0.05); // 系统 1 分舍入容差
  expect(target, `未结销售单(金额 ${amount})应存在`).toBeTruthy();

  await page.goto(`${BASE}/funds/transactions`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: /新增收款/ }).click();
  const dlg = dlgOf(page);
  await expect(dlg).toBeVisible();

  await formItem(dlg, '客户').locator('.el-select').first().click();
  // 选客户会按客户拉取未结清销售单；等该请求返回再打开关联单据下拉
  const refsLoaded = page.waitForResponse((res) =>
    res.url().includes('/api/sales?') && res.url().includes('payment_status=unpaid'));
  await pick(page, customer);
  await refsLoaded;

  await formItem(dlg, '关联单据').locator('.el-select').click();
  await page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: target.order_no }).first().click();

  await formItem(dlg, '金额').locator('input').fill(String(amount));
  await fillDate(page, formItem(dlg, '日期'), date);

  await dlg.getByRole('button', { name: '保存' }).click({ force: true });
  await expect(dlg).toBeHidden({ timeout: 20000 });
}

/** UI：银行手续费/利息直录 */
async function uiBankEntry(page, { type, amount, date, desc }) {
  await page.goto(`${BASE}/bank-reconcile`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: /银行手续费\/利息/ }).click();
  const dlg = dlgOf(page);
  await expect(dlg).toBeVisible();

  await formItem(dlg, '类型').locator('.el-select').click();
  await pick(page, type);

  await formItem(dlg, '金额').locator('input').fill(String(amount));
  await fillDate(page, formItem(dlg, '日期'), date);
  await formItem(dlg, '描述').locator('input').fill(desc);

  await dlg.getByRole('button', { name: '录入' }).click({ force: true });
  await expect(dlg).toBeHidden({ timeout: 20000 });
}

/** UI：新增个人垫付（费用类，科目下拉可覆盖） */
async function uiAdvance(page, { subject, amount, date, desc }) {
  await page.goto(`${BASE}/expense-outlay?tab=advances`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: /新增垫付/ }).click();
  const dlg = dlgOf(page);
  await expect(dlg).toBeVisible();

  await formItem(dlg, '垫付人').locator('input').first().fill(ADVANCER);
  await formItem(dlg, '金额').locator('input').first().fill(String(amount));
  await formItem(dlg, '用途').locator('.el-select').click();
  await pick(page, subject);
  await fillDate(page, formItem(dlg, '日期'), date);
  if (desc) await formItem(dlg, '说明').locator('textarea').fill(desc);

  await dlg.getByRole('button', { name: '保存' }).click({ force: true });
  await expect(dlg).toBeHidden({ timeout: 20000 });
}

/** API：缴税付款（9d2b00df 起 2221xx 借方必须走 /api/payments 登记税种与所属期）
 *  个人垫付的表达 = payment_method=private_advance + advancer_name，且不得带 bank_account_id；
 *  借方科目由后端按申报快照派生（调用方不传），垫付明细自动生成，不在此处再建 PersonalAdvance。 */
async function apiTaxPayment(request, { taxType, period, amount, date, desc }) {
  await apiPost(request, '/api/payments', {
    payment_type: 'tax',
    related_entity_type: 'tax_payable',
    related_entity_id: 0,
    amount,
    payment_date: `${date}T00:00:00`,
    tax_type: taxType,
    tax_period: period,
    payment_method: 'private_advance',
    advancer_name: ADVANCER,
    // 缴税不涉及代扣个税，显式传 0（T4 要求无代扣也必须显式给出）
    withholding_tax_amount: 0,
    description: desc,
  });
  // 回读申报状态：缴款金额必须与申报快照逐分对齐并缴清，不留待缴余额
  const rows = await apiGet(request,
    `/api/tax/declaration-status?period=${encodeURIComponent(period)}&tax_type=${taxType}`);
  const row = rows.find((r) => r.period === period && r.tax_type === taxType);
  expect(row, `${period} ${taxType} 申报状态应可查（返回 ${rows.length} 行）`).toBeTruthy();
  expect(row.status, `${period} ${taxType} 应已缴清`).toBe('已缴清');
  expect(Number(row.paid_amount), `${period} ${taxType} 已缴金额`).toBeCloseTo(amount, 2);
  expect(Number(row.remaining_amount), `${period} ${taxType} 剩余应缴`).toBeCloseTo(0, 2);
  return row;
}

/** API：滞纳金仍走个人垫付（6711 不以 222 开头，不在缴税改道范围；business_nature 必填） */
async function apiLateFeeAdvance(request, { code, amount, date, desc }) {
  expect(code, '仅 6711 税收滞纳金保留个人垫付入口').toBe('6711');
  return apiPost(request, '/api/personal-advances', {
    advancer_name: ADVANCER, amount, advance_date: date,
    debit_account_code: code, business_nature: 'tax_late_fee', description: desc,
  });
}

/** API：纳税人身份切换走正式入口 PUT /api/accounts/{id}
 *  该入口同时回写 accounts.taxpayer_type_l3 并追加已确认的身份历史（含生效日与依据）；
 *  PUT 是全量更新，name 必填 —— 回填当前账本名，不借机改名。
 *  底稿真值：草稿身份历史 2026-06-17 转一般纳税人，依据为"用户确认日期；登记原件尚未归档"。 */
async function apiSwitchTaxpayer(request, accountId, { taxpayerType, effectiveDate, basis }) {
  const accounts = await apiGet(request, '/api/accounts');
  const acct = accounts.find((a) => a.id === accountId);
  expect(acct, `账本 ${accountId} 应存在`).toBeTruthy();
  await apiPut(request, `/api/accounts/${accountId}`, {
    name: acct.name,
    taxpayer_type: taxpayerType,
    effective_date: effectiveDate,
    basis,
  });
  const history = await apiGet(request, `/api/accounts/${accountId}/taxpayer-identities`);
  const hit = history.find((r) => String(r.effective_date).startsWith(effectiveDate)
    && !r.superseded_by_id);
  expect(hit, `身份历史应含生效日 ${effectiveDate}`).toBeTruthy();
  expect(hit.taxpayer_type, `身份 ${effectiveDate} 类型`).toBe(taxpayerType);
  expect(hit.confirmation_status, '身份记录应为已确认').toBe('confirmed');
  expect(hit.basis, '身份依据必须落库').toBe(basis);
}

/** API：VAT 申报（缺 UI 入口）；declared_vat_l1 传底稿的实际申报数，缴款基准按实际数校验 */
async function apiDeclareVat(request, [period, taxpayerType, declaredVat, declaredAt, evidence]) {
  const body = { period, taxpayer_type: taxpayerType, force: true, source_evidence: evidence };
  if (declaredVat !== null) body.declared_vat_l1 = declaredVat;
  if (declaredAt) body.declared_at = `${declaredAt}T00:00:00`;
  return apiPost(request, '/api/tax/declare', body);
}

/** 申报后回读：缴款基准（实际申报数优先）必须等于底稿该期税额 */
async function assertVatDeclared(request, period, expected) {
  const rows = await apiGet(request, `/api/tax/declaration-status?period=${encodeURIComponent(period)}&tax_type=vat`);
  const row = rows.find((r) => r.period === period && r.tax_type === 'vat');
  expect(row, `${period} VAT 申报状态应可查（返回 ${rows.length} 行）`).toBeTruthy();
  expect(Number(row.declared_amount), `${period} 缴款基准应等于底稿实际申报数`).toBeCloseTo(expected, 2);
  return row;
}

/** API：附加税申报（缺口 #7：申报页只列当年期间，2025-Q4 跨年无 UI 入口） */
async function apiSurcharge(request, [period, urban, edu, localEdu]) {
  return apiPost(request, '/api/tax/surcharge-declaration', {
    period,
    urban_construction_tax_l1: urban,
    education_surcharge_l1: edu,
    local_education_surcharge_l1: localEdu,
  });
}

/** UI：附加税申报（期末税务 → 附加税申报 tab） */
async function uiSurcharge(page, request, [period, urban, edu, localEdu]) {
  // 前置：该期间增值税必须已申报（pending 列表状态 vat_declared 才出现录入按钮）
  await page.goto(`${BASE}/period-end-tax?tab=surcharge`);
  await page.waitForLoadState('networkidle');
  const row = page.locator('.el-table__row').filter({ hasText: period });
  await expect(row.first()).toBeVisible({ timeout: 10000 });
  await row.getByRole('button', { name: /录入附加税|申报/ }).first().click();
  const dlg = dlgOf(page);
  await expect(dlg).toBeVisible();

  await formItem(dlg, '城建税').locator('input').first().fill(String(urban));
  await formItem(dlg, '教育费附加').locator('input').first().fill(String(edu));
  await formItem(dlg, '地方教育附加').locator('input').first().fill(String(localEdu));

  await dlg.getByRole('button', { name: /保存|申报|确定|确认录入/ }).click();
  await expect(dlg).toBeHidden({ timeout: 20000 });

  // 回归护栏（缺口 #9）：金额必须真实落库，不允许静默存 0
  const decls = await apiGet(request, '/api/tax/declarations');
  const hit = decls.find((d) => d.period === period);
  expect(hit, `期间 ${period} 申报记录应存在`).toBeTruthy();
  expect(Number(hit.surcharge_total), `${period} surcharge_total 应等于录入合计`).toBeCloseTo(urban + edu + localEdu, 2);
}

/** UI：月结（期末税务 → 期末处理 tab） */
async function uiMonthClose(page, period) {
  await page.goto(`${BASE}/period-end-tax?tab=close`);
  await page.waitForLoadState('networkidle');
  await page.getByPlaceholder('选择月份').fill(period);
  await page.keyboard.press('Enter');
  await expect(page.locator('.el-picker-panel:visible')).toHaveCount(0);
  await page.getByRole('button', { name: '执行月结' }).click();
  const box = page.locator('.el-message-box:visible');
  await box.getByRole('button', { name: /执行月结|确定/ }).click();
  await expect(page.locator('.el-message').filter({ hasText: '月结完成' })).toBeVisible({ timeout: 60000 });
}


// ───────────────────────── 测试主体（串行，共享沙箱库） ─────────────────────────
test.setTimeout(300000);
let productIds = {};

test('P0 主数据：客户/供应商/银行账户(UI) + 商品(API 降级)', async ({ page, request }) => {
  // 客户 ×2
  for (const name of [CUSTOMER_NS, CUSTOMER_LT]) {
    await page.goto(`${BASE}/partners`);
    await page.waitForLoadState('networkidle');
    await page.getByRole('button', { name: /新增客户/ }).click();
    const dlg = dlgOf(page);
    await formItem(dlg, '名称').locator('input').fill(name);
    await dlg.getByRole('button', { name: '保存' }).click({ force: true });
    await expect(dlg).toBeHidden();
  }
  // 供应商 ×3
  for (const name of ['小米', '成都京东', '京东工业']) {
    await page.goto(`${BASE}/partners?tab=suppliers`);
    await page.waitForLoadState('networkidle');
    await page.getByRole('button', { name: /新增供应商/ }).click();
    const dlg = dlgOf(page);
    await formItem(dlg, '名称').locator('input').fill(name);
    await dlg.getByRole('button', { name: '保存' }).click({ force: true });
    await expect(dlg).toBeHidden();
  }
  // 银行账户（农行）：管理账户 → + 添加银行账户 → 创建
  await page.goto(`${BASE}/bank-accounts`);
  await page.waitForLoadState('networkidle');
  await page.getByRole('button', { name: '管理账户' }).click();
  const mgmt = dlgOf(page);
  await expect(mgmt).toBeVisible();
  await mgmt.getByText('+ 添加银行账户').click();
  const bd = page.locator('.el-dialog:visible').filter({ hasText: '新增银行账户' });
  await expect(bd).toBeVisible();
  await formItem(bd, '银行名称').locator('input').fill('中国农业银行宜宾南溪支行');
  await formItem(bd, '账号').locator('input').fill('22-478401040025143');
  await bd.getByRole('button', { name: '创建' }).click();
  await expect(bd).toBeHidden({ timeout: 10000 });
  await page.keyboard.press('Escape'); // 关管理弹窗

  // 商品 ×11 —— API 降级：前端商品弹窗无 track_inventory 字段（缺口 #5）
  for (const p of PRODUCTS) {
    const r = await apiPost(request, '/api/products', {
      name: p.name, sku: `QY-${p.name}`, category: '服务',
      unit: p.unit, purchase_price: p.purchase || 0,
      sale_price: p.sale || 0, min_stock: 0, initial_stock: 0,
      track_inventory: false,
    });
    productIds[p.name] = r.entity?.id ?? r.id;
  }
  const prods = await apiGet(request, '/api/products?page_size=50');
  expect(prods.items.length).toBeGreaterThanOrEqual(11);
  const qiaoyouNames = new Set(PRODUCTS.map(item => item.name));
  for (const it of prods.items.filter(item => qiaoyouNames.has(item.name))) {
    expect(it.track_inventory, `${it.name} 应为服务类`).toBe(false);
  }
});

test('P1 2025-12：销售×2 → 收款×2 → 银行×3 → 垫付×2 → VAT+附加税申报(Q4)', async ({ page, request }) => {
  for (const s of SALES_NS.slice(0, 2)) {
    await uiCreateSale(page, { customer: CUSTOMER_NS, rate: '1%', no: s.no, date: s.date, product: s.product });
  }
  // 票面保真断言
  for (const [no, w, t, withTax] of [
    ['25512000000304166686', 495.05, 4.95, 500], ['25512000000304163606', 1485.15, 14.85, 1500],
  ]) {
    const inv = await findInvoice(request, 'out', no);
    expect(inv, `发票 ${no} 应存在`).toBeTruthy();
    expect(inv.counterparty_name, `发票 ${no} 的客户`).toBe(CUSTOMER_NS);
    expect(Number(inv.amount_without_tax)).toBeCloseTo(w, 2);
    expect(Number(inv.tax_amount)).toBeCloseTo(t, 2);
    expect(Number(inv.amount_with_tax)).toBeCloseTo(withTax, 2);
    expect(Number(inv.tax_rate)).toBeCloseTo(0.01, 4);
    expect(inv.invoice_type).toBe('special');
  }
  for (const r of RECEIPTS_NS.slice(0, 2)) await uiReceipt(page, request, { customer: CUSTOMER_NS, ...r });
  for (const b of BANK_ENTRIES.slice(0, 3)) await uiBankEntry(page, b);
  for (const a of ADVANCES_UI.slice(0, 2)) await uiAdvance(page, a);
});

test('P1S Q4 申报：VAT(API)=19.80 + 附加税(API)=0.69', async ({ page, request }) => {
  await apiDeclareVat(request, VAT_DECLARATIONS[0]);
  await assertVatDeclared(request, '2025-Q4', 19.80);
  await apiSurcharge(request, SURCHARGES[0]); // 缺口#7 跨年期间无 UI 行
});


test('P2 2026-01~03：销售×3 → 收款×2 → 银行×2 → 垫付×8+缴税×2(API) → 3月月结', async ({ page, request }) => {
  for (const s of SALES_NS.slice(2, 4)) await uiCreateSale(page, { customer: CUSTOMER_NS, rate: '1%', no: s.no, date: s.date, product: s.product });
  await uiCreateSale(page, { customer: CUSTOMER_NS, rate: '1%', no: SALES_NS[4].no, date: SALES_NS[4].date, product: SALES_NS[4].product });
  for (const r of RECEIPTS_NS.slice(2, 4)) await uiReceipt(page, request, { customer: CUSTOMER_NS, ...r });
  await uiBankEntry(page, BANK_ENTRIES[3]);
  // 房租水电 ×3 个月（1/2/3月）
  for (const a of ADVANCES_UI.slice(2, 8)) await uiAdvance(page, a);
  // CPU + 机箱
  await uiAdvance(page, ADVANCES_UI[8]);
  await uiAdvance(page, ADVANCES_UI[9]);
  // Q4 增值税 19.80 + 城建税 0.69（2026-01-07 税务缴款查询日，走 /api/payments）
  for (const t of TAX_PAYMENTS.slice(0, 2)) await apiTaxPayment(request, t);
  // 3月利息
  await uiBankEntry(page, BANK_ENTRIES[4]);
});

test('P2S 2026-03 月结（Q1 关账）', async ({ page }) => { await uiMonthClose(page, '2026-03'); });

test('P3 2026-04~05：显示器垫付(1601) → 销售×2 → 收款×3 → 垫付房租水电×4 → Q1申报 → 缴税×2(API)', async ({ page, request }) => {
  await uiAdvance(page, ADVANCES_UI.find((a) => a.subject === '固定资产'));
  for (const s of SALES_NS.slice(5)) await uiCreateSale(page, { customer: CUSTOMER_NS, rate: '1%', no: s.no, date: s.date, product: s.product });
  for (const r of RECEIPTS_NS.slice(4)) await uiReceipt(page, request, { customer: CUSTOMER_NS, ...r });
  for (const a of ADVANCES_UI.filter((x) => ['2026-04-30', '2026-05-31'].includes(x.date))) await uiAdvance(page, a);
  // Q1 增值税 + 城建税先申报（属期 2026-Q1），缴款按申报快照校验，必须先申报后缴款
  await apiDeclareVat(request, VAT_DECLARATIONS[1]);
  await assertVatDeclared(request, '2026-Q1', 71.28);
  await uiSurcharge(page, request, SURCHARGES[1]);
  for (const t of TAX_PAYMENTS.slice(2, 4)) await apiTaxPayment(request, t);
});

test('P4 2026-06 上半场：京东采购×2(API) → 白条×3 → 滞纳金垫付 → 利息 → 房租水电', async ({ page, request }) => {
  await apiCreatePurchase(request, PURCHASES[0]); // 缺口#6 采购无日期字段 → API
  await apiCreatePurchase(request, PURCHASES[1]);
  // 白条三连（硬件/安装→管理费用，佣金→销售费用）
  for (const d of ['联通项目硬件成本(白条)', '联通项目安装费(白条)', '联通项目销售佣金(白条)']) {
    await uiAdvance(page, ADVANCES_UI.find((a) => a.desc === d));
  }
  await uiBankEntry(page, BANK_ENTRIES[5]);
  // 6711 税收滞纳金仍走个人垫付入口（草稿 PA-2026-0006，2026-06-26 陈洪亮个人支付）
  for (const t of LATE_FEE_ADVANCES) await apiLateFeeAdvance(request, t);
  for (const a of ADVANCES_UI.filter((x) => x.date === '2026-06-30')) await uiAdvance(page, a);
});


test('P4S 5月折旧补提 + Q2申报与缴款 + 纳税人切换(正式接口) + 6月申报 + 6月月结', async ({ page, request }) => {
  // 显示器 4-04 购入 → 5月起折旧；6月月结只会提 2026-06，需先补提 2026-05
  await apiPost(request, '/api/fixed-assets/batch-depreciate?period=2026-05', {});

  // Q2 小规模申报（切换前，UI pending 行才可见）；此时尚未录入 6-21 联通 6% 专票
  await apiDeclareVat(request, VAT_DECLARATIONS[2]);
  await assertVatDeclared(request, '2026-Q2', 41.58);
  await uiSurcharge(page, request, SURCHARGES[2]);
  // Q2 缴款（底稿 2026-06-26）——切换前缴，借方按小规模快照派生 222103/222110
  for (const t of TAX_PAYMENTS.slice(4, 6)) await apiTaxPayment(request, t);

  // ★ 纳税人切换 —— 正式入口 PUT /api/accounts/{id}，生效日与依据取底稿真值
  await apiSwitchTaxpayer(request, ACCOUNT_ID, {
    taxpayerType: 'general',
    effectiveDate: '2026-06-17',
    basis: '用户确认日期；税务机关登记记录尚未归档，正式使用前核对',
  });
  const acct = await apiGet(request, '/api/accounts');
  expect(acct.find((a) => a.id === ACCOUNT_ID).taxpayer_type).toBe('general');

  // 切换后再录 6-21 联通 6% 专票与收款；小米专票也必须切换后录入才能抵扣 7.48
  await apiCreatePurchase(request, PURCHASES[2]);
  const xm = await findInvoice(request, 'in', PURCHASES[2].no);
  expect(xm, `小米专票 ${PURCHASES[2].no} 应存在`).toBeTruthy();
  expect(Number(xm.tax_amount)).toBeCloseTo(7.48, 2);
  await uiCreateSale(page, { customer: CUSTOMER_LT, rate: SALE_LT.rate, no: SALE_LT.no, date: SALE_LT.date, product: SALE_LT.product });
  const ltInv = await findInvoice(request, 'out', SALE_LT.no);
  expect(ltInv, `联通销售专票 ${SALE_LT.no} 应存在`).toBeTruthy();
  expect(ltInv.counterparty_name, '联通专票的客户').toBe(CUSTOMER_LT);
  expect(Number(ltInv.amount_without_tax)).toBeCloseTo(20600, 2);
  expect(Number(ltInv.tax_amount)).toBeCloseTo(1236, 2);
  expect(Number(ltInv.tax_rate)).toBeCloseTo(0.06, 4);
  await uiReceipt(page, request, { customer: CUSTOMER_LT, amount: 21836, date: '2026-06-21' });

  await apiDeclareVat(request, VAT_DECLARATIONS[3]);
  await assertVatDeclared(request, '2026-06', 1236.00);
  await uiSurcharge(page, request, SURCHARGES[3]);
  await uiMonthClose(page, '2026-06');
});

test('P5 2026-07：6月增值税/城建税缴款×2（API）', async ({ request }) => {
  for (const t of TAX_PAYMENTS.slice(6)) {
    const row = await apiTaxPayment(request, t);
    console.log(`缴税 ${t.desc} ${t.period}: 基准=${row.declared_amount} 已缴=${row.paid_amount} 借方=${(row.debit_lines || []).map((l) => l.account_code).join(',')}`);
  }
});

test('P6 黄金校验：BS 平衡 + 双路径对账 + 文档数字对照', async ({ request }) => {
  const bs = await apiGet(request, '/api/financial-reports/balance-sheet?date=2026-06-30&reconcile=true');
  console.log('════ ① BS 平衡 2026-06-30 ═══');
  console.log(`balanced=${bs.balanced} total_assets=${bs.total_assets} 银行=${bs.ending_bank} 其他应收=${bs.other_receivable} 固资净值=${bs.fixed_assets_net ?? bs.fixed_assets} 其他应付=${bs.other_payable} 留存=${bs.retained_earnings}`);
  expect(bs.balanced, 'BS 必须借贷平衡').toBe(true);

  console.log('════ ② 双路径对账 ═══');
  const recon = bs._reconciliation ?? {};
  const bad = (recon.fields ?? []).filter((f) => !f.matched && !f.skipped);
  console.log(`all_matched=${recon.summary?.all_matched} ${JSON.stringify(recon.summary ?? {})}`);
  if (bad.length) {
    console.table(bad.map((f) => ({ 字段: f.key, 标签: f.label, 引擎值: f.engine_value, 独立SQL: f.sql_value, 差额: f.diff, 说明: f.note })));
  }
  // 失败信息点名到字段，便于直接判归因（不放松：任何一条不匹配仍算不过）
  expect(bad.map((f) => `${f.key}(${f.label}) 引擎=${f.engine_value} SQL=${f.sql_value} 差=${f.diff}`).join('; '),
    '双路径对账全部匹配').toBe('');

  // ③ 与底稿数字对照：DOC_BS 不改（禁止改本期数凑平），差异逐条列表并给可核实原因
  const DOC_BS = {
    ending_bank: 35015.04,
    other_receivable: 112.41,
    fixed_assets_net: 1577.75,
    other_payable: 25088.33,
    surcharge_liability: 44.71,
    tax_payable: 1830.08,
    total_assets: 36705.20,
  };
  // 差异原因表（可核实出处，非容差；DOC_BS 一个数都不改）
  const DIFF_REASONS = {
    other_receivable: '已归因：2026-Q1 所得税多缴 112.41 未挂 1221 —— 三笔所得税按 2026-11-03 拍板不入回放（底稿「尚未入账」），系统该行为 0',
    fixed_assets_net: '已归因：显示器经 1601 个人垫付入账、无正式固定资产卡，batch-depreciate 无卡可提，累计折旧=0；差额 87.92 = 底稿 43.96 × 2026-05/06 两月',
    other_payable: '部分归因：系统比文档低 1534.39 = 202.05（三笔采购改判公司采购，改挂 2202 应付）+ 206.57（87.76+6.40+112.41 三笔所得税个人垫付未入）+ 1125.77 未归因（需原黄金文档的其他应付分项表，该文档已不在仓库与桌面）',
    surcharge_liability: '已归因：差额 1.45 正是 2026-Q2 城建税，底稿 2026-06-26 已缴（PA-2026-0019／payment #13），故 6-30 期末不再是负债；文档把它列为未缴',
    tax_payable: '部分归因：系统 1830.10 = 未交增值税净额 1228.53 + 城建税 43.26 + 应交所得税 558.31；与文档差 0.02 无法拆到行，需原文档分项表。另记：账面增值税净额 1228.53 与 6 月申报/缴款 1236.00 差 7.47（小米进项 7.48 留抵，一分舍入）',
    total_assets: '已归因：−24.48 = 固资净值 +87.92 − 其他应收 112.41 + 应收账款 0.01（SALE-2026-0013 借 5000.01、实收 5000.00 的票面尾差）',
  };
  const diffs = [];
  let matchCount = 0;
  for (const [k, docV] of Object.entries(DOC_BS)) {
    const actual = Number(bs[k] ?? NaN);
    const ok = Number.isFinite(actual) && Math.abs(actual - docV) < 0.01;
    if (ok) { matchCount++; console.log(`OK   ${k}: 实际=${actual} 文档=${docV}`); }
    else diffs.push({ 项目: k, 系统实际: actual, 旧黄金文档: docV, 差额: Number.isFinite(actual) ? +(actual - docV).toFixed(2) : null, 原因: DIFF_REASONS[k] || '未归因（需单独核查）' });
  }
  console.log(`════ ③ 与底稿数字对照：${matchCount}/${Object.keys(DOC_BS).length} 项精确匹配 ═══`);
  if (diffs.length) console.table(diffs);
  else console.log('（无差异）');

  // ④ 三笔改判公司采购形成的未付应付：单列成行，不并入"测试通过"。
  //    旧文档这三笔走 2241 个人垫付，应付账款为 0；改判后挂 2202 且底稿无付款记录。
  const companyDue = [];
  for (const p of PURCHASES) {
    const inv = await findInvoice(request, 'in', p.no);
    expect(inv, `采购发票 ${p.no} 应存在`).toBeTruthy();
    companyDue.push(Number(inv.amount_with_tax));
  }
  const apDue = Math.round(companyDue.reduce((s, v) => s + v, 0) * 100) / 100;
  console.log('════ ④ 改判公司采购的未付应付（底稿无付款记录，未编造付款）═══');
  console.table([{
    项目: 'accounts_payable', 系统实际: Number(bs.accounts_payable), 旧口径: 0,
    差额: +(Number(bs.accounts_payable) - 0).toFixed(2),
    原因: `三笔改判公司采购且底稿无付款记录（逐笔价税合计 ${companyDue.join(' + ')} = ${apDue}）；`
      + '旧 spec 把这三笔记在 2241 个人垫付，应付账款为 0 —— 该 0 是按旧贷方归属推得，'
      + '原黄金文档分项表已不可得',
  }]);
  expect(Number(bs.accounts_payable), '公司采购应形成等额未付应付').toBeCloseTo(apDue, 2);
  // 改判不动现金：没有付款就没有现金流出，银行存款必须仍与底稿分毫不差
  expect(Number(bs.ending_bank), '银行存款应等于底稿（未付应付不产生现金流出）')
    .toBeCloseTo(DOC_BS.ending_bank, 2);

  // 利润表对照（软断言，输出差异清单）
  const is = await apiGet(request, '/api/financial-reports/income-statement?start_date=2026-04-01&end_date=2026-06-30');
  console.log('════ IS 2026-Q2 ═══');
  console.log(JSON.stringify(is, null, 1).slice(0, 1500));
});

test('P6S VAT 黄金数字核对（申报快照 vs 底稿实际申报数）', async ({ request }) => {
  const decls = await apiGet(request, '/api/tax/declarations');
  const rows = VAT_DECLARATIONS.map(([period, , expected]) => {
    const d = decls.find((x) => x.period === period);
    return {
      期间: period,
      身份: d?.taxpayer_type ?? '缺失',
      系统建议: d ? Number(d.vat_payable_l1) : null,
      底稿实际申报: expected,
      落库实际申报: d ? (d.declared_vat_l1 === null ? null : Number(d.declared_vat_l1)) : null,
      核实状态: d?.vat_verification_status ?? '缺失',
    };
  });
  console.log('════ VAT 黄金数字对照 ═══');
  console.table(rows);
  for (const [period, , expected] of VAT_DECLARATIONS) {
    const d = decls.find((x) => x.period === period);
    expect(d, `VAT 申报 ${period} 应存在`).toBeTruthy();
    expect(Number(d.declared_vat_l1), `${period} 落库的实际申报数应等于底稿`).toBeCloseTo(expected, 2);
  }
});







