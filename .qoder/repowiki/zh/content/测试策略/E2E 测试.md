# E2E 测试

<cite>
**本文引用的文件**   
- [playwright.config.js](file://frontend/playwright.config.js)
- [global-setup.js](file://frontend/tests/e2e/global-setup.js)
- [core-flow.spec.js](file://frontend/e2e/core-flow.spec.js)
- [qiaoyou-full-replay.spec.js](file://frontend/tests/e2e/qiaoyou-full-replay.spec.js)
- [run_isolated_browser_tests.py](file://scripts/run_isolated_browser_tests.py)
- [test-isolation.yml](file://.github/workflows/test-isolation.yml)
- [conftest.py](file://tests/e2e/conftest.py)
- [payments.py](file://backend/routers/payments.py)
- [payment.py](file://backend/schemas/payment.py)
</cite>

## 目录
1. [引言](#引言)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [详细组件分析](#详细组件分析)
6. [依赖关系分析](#依赖关系分析)
7. [性能与并行策略](#性能与并行策略)
8. [关键用户场景自动化指南](#关键用户场景自动化指南)
9. [故障排查](#故障排查)
10. [结论](#结论)

## 引言
本文件面向参与进销存系统端到端（E2E）测试的工程师和产品人员，说明基于 Playwright 的浏览器自动化测试体系。文档重点包括：

- Playwright 配置、域名过滤和断言超时策略。
- E2E 测试模块分组：基础数据、业务单据、资金费用、收件流程、账簿报表、税务、系统巡检。
- 独立测试工作区与后端服务的隔离机制。
- 前端测试与后端服务的关系：认证状态注入、实例身份校验、请求头约束。
- 典型业务流程的自动化编写方法：登录、数据录入、采购销售、报表生成等。
- **巧游全量回放测试的特殊规则**：税款缴款改走 `/api/payments` 并校验申报状态、三笔采购改判为公司采购不再传垫付参数、纳税人切换改用正式 API 接口；增强发票定位逻辑与双路径对账失败时的详细报错输出。

## 项目结构
仓库中的 E2E 测试由"前端 Playwright 用例"和"Python 集成/引导脚本"共同组成：

- 前端 Playwright 测试位于 `frontend/tests/e2e`，通过 `frontend/playwright.config.js` 统一配置。
- 浏览器用例也包含一个示例入口 `frontend/e2e/core-flow.spec.js`，用于演示完整业务闭环。
- **巧游回放专项测试**：`frontend/tests/e2e/qiaoyou-full-replay.spec.js` 模拟前端点击录入 67 笔业务并进行黄金报表校验。
- Python 侧提供 `scripts/run_isolated_browser_tests.py`，负责创建临时工作区、启动后端和前端、预构建静态资源，并按域调用 Playwright。
- GitHub Actions 中 `.github/workflows/test-isolation.yml` 定义 CI 上的实例隔离检查与关键 E2E 子集验证。
- `tests/e2e/conftest.py` 提供 Python 侧 HTTP 集成测试共享基础设施，确保数据库和工作区自举。

```mermaid
graph TB
    A["Playwright 配置<br/>frontend/playwright.config.js"] --> B["全局初始化<br/>frontend/tests/e2e/global-setup.js"]
    A --> C["浏览器测试用例<br/>frontend/tests/e2e/*.spec.js"]
    D["巧游回放测试<br/>frontend/tests/e2e/qiaoyou-full-replay.spec.js"] --> C
    E["浏览器测试引导脚本<br/>scripts/run_isolated_browser_tests.py"] --> F["独立测试工作区"]
    E --> G["后端服务<br/>uvicorn main:app"]
    E --> H["前端预览服务<br/>vite preview"]
    I["CI 工作流<br/>.github/workflows/test-isolation.yml"] --> E
    J["Python e2e 基础设施<br/>tests/e2e/conftest.py"] --> G
```

**图表来源**
- [playwright.config.js:1-36](file://frontend/playwright.config.js#L1-L36)
- [global-setup.js:1-42](file://frontend/tests/e2e/global-setup.js#L1-L42)
- [qiaoyou-full-replay.spec.js:1-50](file://frontend/tests/e2e/qiaoyou-full-replay.spec.js#L1-L50)
- [run_isolated_browser_tests.py:1-258](file://scripts/run_isolated_browser_tests.py#L1-L258)
- [test-isolation.yml:1-97](file://.github/workflows/test-isolation.yml#L1-L97)
- [conftest.py:1-98](file://tests/e2e/conftest.py#L1-L98)

**章节来源**
- [playwright.config.js:1-36](file://frontend/playwright.config.js#L1-L36)
- [qiaoyou-full-replay.spec.js:1-50](file://frontend/tests/e2e/qiaoyou-full-replay.spec.js#L1-L50)
- [run_isolated_browser_tests.py:1-258](file://scripts/run_isolated_browser_tests.py#L1-L258)
- [test-isolation.yml:1-97](file://.github/workflows/test-isolation.yml#L1-L97)
- [conftest.py:1-98](file://tests/e2e/conftest.py#L1-L98)

## 核心组件
本节按职责梳理 E2E 体系的核心文件。

### Playwright 配置
`frontend/playwright.config.js` 是浏览器测试的统一入口配置，主要职责包括：

| 配置项 | 行为说明 |
|---|---|
| `testDir` | 指定测试目录为 `./tests/e2e`。 |
| `testIgnore` | 根据环境变量 `PLAYWRIGHT_QIAYOU` 决定是否忽略巧游回放相关用例；始终忽略编号后缀 `_(.*)` 和 `debug-*` 用例。 |
| `timeout` | 本地 30 秒，CI 默认 60 秒，避免慢机器上轮询误判。 |
| `retries` | 设为 0，避免掩盖真实不稳定问题。 |
| `expect.timeout` | 断言全局超时 10 秒，缓解高负载机器链式失败。 |
| `workers` | 强制串行执行，避免多 worker 共享同一隔离后端导致账本守卫状态互相污染。 |
| `outputDir` | 测试结果输出到隔离运行时提供的目录。 |
| `reporter` | 使用 list 和 JSON reporter，结果落盘到 `runtime.output_dir/report.json`。 |
| `globalSetup` | 在浏览器打开前执行全局初始化，完成身份校验与存储注入。 |
| `use.baseURL` | 前端地址来自隔离运行时，不是硬编码 localhost。 |
| `use.headless` | 默认无头运行，适合 CI。 |
| `use.screenshot` | 仅失败时截图。 |
| `use.trace` | 失败时保留 trace。 |
| `use.storageState` | 使用已生成的认证状态文件，跳过浏览器登录页。 |
| `use.extraHTTPHeaders` | 注入 `X-Instance-ID`，确保请求属于本次测试实例。 |

**章节来源**
- [playwright.config.js:1-36](file://frontend/playwright.config.js#L1-L36)

### 全局初始化
`frontend/tests/e2e/global-setup.js` 在 Playwright 启动浏览器之前执行，核心逻辑如下：

1. 加载隔离运行时信息，包括后端 URL、前端 URL、实例身份、用户名密码、认证状态路径等。
2. 访问后端和前端的 `/api/health`，验证服务可用且身份匹配。
3. 向后端发起 `/api/auth/login`，携带实例 ID 和操作者标识。
4. 将返回的 token、账户 ID、过期时间等信息写入 `storageState`，让后续每个 spec 无需再登录。
5. 调用分页种子工具，保证常用列表有足够数据可翻页。

该设计把"登录"从 UI 自动化中剥离出来，避免页面异步初始化干扰测试账本选择，同时保证只有属于当前测试实例的请求才被允许写入。

**章节来源**
- [global-setup.js:1-42](file://frontend/tests/e2e/global-setup.js#L1-L42)

### 巧游全量回放测试
`frontend/tests/e2e/qiaoyou-full-replay.spec.js` 是专门针对巧游电子账务重演的 E2E 测试，模拟前端点击录入 67 笔业务并进行黄金报表校验。该测试遵循以下特殊规则：

#### 渠道策略
- **UI 点击**：主数据（除商品）、销售、收款、银行直录、垫付费用、月结、附加税申报
- **API 降级**（前端缺口）：商品创建（无 track_inventory 字段）、VAT 申报（无 UI 入口）、缴税付款（走 `/api/payments`，税款不走个人垫付入口）、纳税人切换（有 HTTP 端点但无 UI）

#### 三条已上线规则对齐

**1. 税款缴款改走 `/api/payments` 并校验申报状态**

从提交 `9d2b00df` 起，所有 `2221xx` 借方科目的税款缴款必须通过 `/api/payments` 接口登记税种与所属期。测试中的 `apiTaxPayment` 函数实现如下：

```javascript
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
    description: desc,
  });
  // 回读申报状态：缴款金额必须与申报快照逐分对齐并缴清，不留待缴余额
  const rows = await apiGet(request,
    `/api/tax/declaration-status?period=${encodeURIComponent(period)}&tax_type=${taxType}`);
  const row = rows.find((r) => r.period === period && r.tax_type === taxType);
  expect(row, `${period} ${taxType} 申报状态应可查`).toBeTruthy();
  expect(row.status, `${period} ${taxType} 应已缴清`).toBe('已缴清');
  expect(Number(row.paid_amount), `${period} ${taxType} 已缴金额`).toBeCloseTo(amount, 2);
  expect(Number(row.remaining_amount), `${period} ${taxType} 剩余应缴`).toBeCloseTo(0, 2);
  return row;
}
```

关键要点：
- 个人垫付的表达 = `payment_method=private_advance` + `advancer_name`，且不得带 `bank_account_id`
- 借方科目由后端按申报快照派生（调用方不传），垫付明细自动生成
- 缴款后必须校验申报状态，确保缴款金额与申报快照逐分对齐并缴清

**章节来源**
- [qiaoyou-full-replay.spec.js:157-177](file://frontend/tests/e2e/qiaoyou-full-replay.spec.js#L157-L177)
- [payments.py:85-100](file://backend/routers/payments.py#L85-L100)
- [payment.py:25-68](file://backend/schemas/payment.py#L25-L68)

**2. 三笔采购改判为公司采购不再传垫付参数**

2026-11-03 需求方拍定：京东定时器、京东工业安全带、小米技术服务费这三笔按公司采购入账（`payment_method=company`，贷 2202 应付），原归档脚本票面备注"陈洪亮垫付"作废，不再传 `advancer_name` / `advance_date`。

依据：重建草稿里没有这三张票（草稿进项只有设备 11050@2026-09-28 与 4 批维修材料 2182.60@04-20/24/21/20），实际采购日期与垫付日期都没有底稿真值。旧归档脚本只传开票日，而当年代码正是把开票日默认当采购日，那是 `96491c6a` 反猜值规则拦的猜测。三要素只在 `private_advance` 下必填，因此改判后不填、不猜；底稿也没有这三笔的付款记录，不编付款 —— 这笔应付保持未付，在 P6 单列成行。

测试中的 `apiCreatePurchase` 函数实现：

```javascript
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
    payment_method: 'company',  // ★ 改判为公司采购
  });
  // 改判的落地校验：往来必须是"公司采购 + 应付未付"
  const inv = await findInvoice(request, 'in', no);
  expect(inv, `采购发票 ${no} 应存在`).toBeTruthy();
  expect(inv.related_order_id, `${no} 应自动生成采购单`).toBeTruthy();
  const order = await apiGet(request, `/api/purchases/${inv.related_order_id}`);
  expect(order.payment_method, `${no} 应记为公司采购`).toBe('company');
  expect(order.payment_status, `${no} 应付应挂未付（底稿无付款记录）`).toBe('unpaid');
}
```

**章节来源**
- [qiaoyou-full-replay.spec.js:103-130](file://frontend/tests/e2e/qiaoyou-full-replay.spec.js#L103-L130)

**3. 纳税人切换改用正式 API 接口**

纳税人身份切换走正式入口 `PUT /api/accounts/{id}`，该入口同时回写 `accounts.taxpayer_type_l3` 并追加已确认的身份历史（含生效日与依据）。PUT 是全量更新，name 必填 —— 回填当前账本名，不借机改名。

底稿真值：草稿身份历史 2026-06-17 转一般纳税人，依据为"用户确认日期；登记原件尚未归档"。

测试中的 `apiSwitchTaxpayer` 函数实现：

```javascript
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
```

**章节来源**
- [qiaoyou-full-replay.spec.js:184-195](file://frontend/tests/e2e/qiaoyou-full-replay.spec.js#L184-L195)

#### 增强发票定位逻辑

`/api/invoices` 只支持 `direction/invoice_type/year/quarter/certification_status` 筛选，没有 `counterparty_name`，分页参数是 `page/page_size`（limit 会被忽略）；而 globalSetup 的分页预置会先占掉 1..22 号，按默认 20 条一页取不到本回放的票 —— 所以按方向整页取回后在本地按票号定位，客户归属改用下面的断言校验。

```javascript
async function findInvoice(request, direction, invoiceNo) {
  const data = await apiGet(request, `/api/invoices?direction=${direction}&page_size=500`);
  return data.items.find((i) => i.invoice_no === invoiceNo);
}
```

**章节来源**
- [qiaoyou-full-replay.spec.js:132-137](file://frontend/tests/e2e/qiaoyou-full-replay.spec.js#L132-L137)

#### 双路径对账失败时的详细报错输出

在 P6 黄金校验阶段，测试会对资产负债表进行双路径对账（引擎计算值 vs 独立 SQL 查询值），失败时会输出详细的字段级差异信息：

```javascript
const recon = bs._reconciliation ?? {};
const bad = (recon.fields ?? []).filter((f) => !f.matched && !f.skipped);
console.log(`all_matched=${recon.summary?.all_matched} ${JSON.stringify(recon.summary ?? {})}`);
if (bad.length) {
  console.table(bad.map((f) => ({ 字段: f.key, 标签: f.label, 引擎值: f.engine_value, 独立SQL: f.sql_value, 差额: f.diff, 说明: f.note })));
}
// 失败信息点名到字段，便于直接判归因（不放松：任何一条不匹配仍算不过）
expect(bad.map((f) => `${f.key}(${f.label}) 引擎=${f.engine_value} SQL=${f.sql_value} 差=${f.diff}`).join('; '),
  '双路径对账全部匹配').toBe('');
```

此外，测试还会与底稿数字对照，输出差异原因表：

```javascript
const DIFF_REASONS = {
  other_receivable: '已归因：2026-Q1 所得税多缴 112.41 未挂 1221 —— 三笔所得税按 2026-11-03 拍板不入回放（底稿「尚未入账」），系统该行为 0',
  fixed_assets_net: '已归因：显示器经 1601 个人垫付入账、无正式固定资产卡，batch-depreciate 无卡可提，累计折旧=0；差额 87.92 = 底稿 43.96 × 2026-05/06 两月',
  other_payable: '部分归因：系统比文档低 1534.39 = 202.05（三笔采购改判公司采购，改挂 2202 应付）+ 206.57（87.76+6.40+112.41 三笔所得税个人垫付未入）+ 1125.77 未归因',
  surcharge_liability: '已归因：差额 1.45 正是 2026-Q2 城建税，底稿 2026-06-26 已缴（PA-2026-0019／payment #13），故 6-30 期末不再是负债；文档把它列为未缴',
  tax_payable: '部分归因：系统 1830.10 = 未交增值税净额 1228.53 + 城建税 43.26 + 应交所得税 558.31；与文档差 0.02 无法拆到行，需原文档分项表',
  total_assets: '已归因：−24.48 = 固资净值 +87.92 − 其他应收 112.41 + 应收账款 0.01（SALE-2026-0013 借 5000.01、实收 5000.00 的票面尾差）',
};
```

**章节来源**
- [qiaoyou-full-replay.spec.js:620-680](file://frontend/tests/e2e/qiaoyou-full-replay.spec.js#L620-L680)

### 浏览器测试用例目录
`frontend/tests/e2e` 下存放所有 Playwright spec 文件，例如：

- 基础数据：`products.spec.js`、`inventory.spec.js`、`suppliers.spec.js`、`customers.spec.js`
- 业务单据：`purchases.spec.js`、`sales.spec.js`、`invoices.spec.js`
- 资金费用：`expenses.spec.js`、`cashflow.spec.js`
- 收件流程：`intake-extraction.spec.js`、`intake.spec.js`、`intake-business.spec.js`
- 账簿报表：`reports.spec.js`、`financial-reports.spec.js`、`report-template.spec.js`、`report-filling.spec.js`、`report-evidence.spec.js`、`report-versions.spec.js`、`reconciliations.spec.js`、`logs.spec.js`、`knowledge.spec.js`
- 税务：`tax-report.spec.js`、`tax-check.spec.js`、`tax-payment.spec.js`、`tax-evidence.spec.js`
- 系统巡检：`dashboard.spec.js`、`business-todos.spec.js`、`navigation.spec.js`、`personal.spec.js`、`backup.spec.js`、`isolation.spec.js`、`accountingGuide.spec.js`、`consoleErrors.spec.js`
- 巧游回放：`qiaoyou-full-replay.spec.js`、`qiaoyou-fresh-start.spec.js`、`qiaoyou-real-data.spec.js`

这些用例以 spec 为单位组织，通常聚焦单一业务域或单页交互，而不是把整个产品链路塞进一个巨型用例。

**章节来源**
- [run_isolated_browser_tests.py:1-258](file://scripts/run_isolated_browser_tests.py#L1-L258)

### Python 侧 e2e 基础设施
`tests/e2e/conftest.py` 为 Python 侧 HTTP 集成测试提供共享基础设施，职责包括：

- 初始化工作区和数据库。
- 确保存在测试账本及纳税人类型确认基线。
- 提供 `account_id` fixture。
- 提供带 `user` 身份的 `TestClient` fixture，并注入 `X-Operator` 和 `X-Account-ID` 请求头。

该文件强调：账本身份必须在 fixture 装配期解析，不能只在 conftest 加载期快照，否则在不同 test path 顺序下可能读写不同数据库。

**章节来源**
- [conftest.py:1-98](file://tests/e2e/conftest.py#L1-L98)

## 架构总览
E2E 测试并不是直接复用开发者正在运行的后端服务，而是每次运行都创建独立工作区、独立后端进程、独立前端预览进程。

```mermaid
sequenceDiagram
    participant Dev as "开发者或 CI"
    participant Runner as "浏览器测试引导脚本"
    participant Workspace as "独立测试工作区"
    participant Backend as "后端服务"
    participant Frontend as "前端预览服务"
    participant Browser as "Playwright 浏览器"
    participant Spec as "单个 spec 用例"

    Dev->>Runner: 执行浏览器测试
    Runner->>Workspace: 创建临时工作区
    Runner->>Backend: 启动 uvicorn 后端
    Runner->>Frontend: 预构建并启动 vite preview
    Runner->>Browser: 启动 Playwright
    Browser->>GlobalSetup: 执行 globalSetup
    GlobalSetup->>Backend: 调用健康接口
    GlobalSetup->>Backend: 登录并获取 token
    GlobalSetup-->>Browser: 写入 storageState
    Browser->>Spec: 加载被测前端
    Spec->>Frontend: 访问页面
    Frontend->>Backend: 发起 API 请求
    Backend-->>Spec: 返回业务数据
    Spec-->>Dev: 输出测试报告
```

**图表来源**
- [run_isolated_browser_tests.py:1-258](file://scripts/run_isolated_browser_tests.py#L1-L258)
- [playwright.config.js:1-36](file://frontend/playwright.config.js#L1-L36)
- [global-setup.js:1-42](file://frontend/tests/e2e/global-setup.js#L1-L42)

## 详细组件分析

### 浏览器测试引导脚本
`scripts/run_isolated_browser_tests.py` 是整个 E2E 执行的编排中心。它承担以下职责：

1. **模块分组**  
   定义八个业务域：基础数据、业务单据、资金费用、收件流程、账簿报表、税务、系统巡检、巧游回放。每个域对应一组 spec 名称。

2. **域名短名映射**  
   提供 ASCII 短名如 `base`、`bills`、`funds`、`intake`、`books`、`tax`、`system`、`qiaoyou`，避免中文参数在 Windows 命令行中出现编码问题。

3. **参数解析**  
   - `--keep`：保留临时日志和测试结果。
   - `--fail-fast`：某个模块失败后停止后续模块。
   - `--parallel`：模块级并行度，仅在未传具体 spec 的全量模式下生效。
   - 位置参数可以是 spec 文件名或域名。

4. **域名过滤规则**  
   - 如果传入多个短名，脚本会报错，要求一次只跑一个域。
   - 如果混用域名和 spec 名，也会报错。
   - 不传参数时按模块顺序执行全量。
   - 支持直接传多个 spec 名，例如 `tax-report.spec consoleErrors.spec`。

5. **模块级并行实现**  
   当启用 `--parallel` 且不传具体 spec 时，脚本会为每个模块启动独立子进程，每个子进程再次调用自身执行对应模块。每个子进程拥有自己的独立后端、前端、工作区和账号，从而绕过 Playwright 内 `workers > 1` 共享后端导致的假失败。

6. **独立后端启动**  
   - 随机分配后端端口和前端端口。
   - 通过 `/api/health` 轮询等待后端就绪。
   - 校验返回的身份是否与本次 manifest 一致。
   - 校验 `test_run_id` 必须等于 manifest 中的 `run_id`，防止误连其他测试实例。

7. **测试账号与基础数据**  
   - 为公司和个人各创建一个隔离测试账本。
   - 注册测试用户。
   - 通过 MCP 工具设置当前账本并插入基础商品，验证助手链路。

8. **前端预构建**  
   使用 Vite 预构建到临时目录，再用 `preview` 启动静态服务。相比开发服务器，预构建能减少每个页面的按需编译，显著提速。

9. **Playwright 调用**  
   最终通过 Node 调用 Playwright，并传入隔离运行时 manifest 路径，让 Playwright 读取前端 URL、认证状态、输出目录等。

```mermaid
flowchart TD
    Start["开始"] --> Parse["解析参数<br/>--keep/--fail-fast/--parallel/spec/域名"]
    Parse --> Parallel{"是否全量模式<br/>且启用并行"}
    Parallel -->|是| Spawn["为每个模块启动子进程"]
    Parallel -->|否| CreateWS["创建独立测试工作区"]
    CreateWS --> Ports["分配后端和前端端口"]
    Ports --> Manifest["生成 manifest<br/>包含 identity、URL、auth_state 等"]
    Manifest --> Backend["启动后端服务"]
    Backend --> Health["轮询 /api/health<br/>校验实例身份"]
    Health --> Accounts["创建公司和个人测试账本"]
    Accounts --> Register["注册测试用户"]
    Register --> Agent["执行助手基础数据验证"]
    Agent --> Build["Vite 预构建前端"]
    Build --> Preview["启动前端预览服务"]
    Preview --> Playwright["调用 Playwright 执行模块"]
    Spawn --> Playwright
    Playwright --> Result["汇总模块结果"]
    Result --> End["结束"]
```

**图表来源**
- [run_isolated_browser_tests.py:1-258](file://scripts/run_isolated_browser_tests.py#L1-L258)

**章节来源**
- [run_isolated_browser_tests.py:1-258](file://scripts/run_isolated_browser_tests.py#L1-L258)

### 域名过滤与测试分组
脚本内部维护 `E2E_MODULES` 数组，把 spec 按业务域分组。分组方式体现测试边界：

| 模块名称 | 覆盖范围 |
|---|---|
| 基础数据 | 商品、库存、供应商、客户 |
| 业务单据 | 采购单、销售单、发票 |
| 资金费用 | 费用、现金流 |
| 收件流程 | 资料提取、收件箱、收件业务确认 |
| 账簿报表 | 报表、财务报表、模板、填报、凭证证据、版本、对账、日志、知识库 |
| 税务 | 税表、税务检查、税款支付、税务证据 |
| 系统巡检 | 看板、待办、导航、个人、备份、隔离、会计指南、控制台错误 |
| 巧游回放 | 巧游完整回放 |

过滤策略有两层：

1. **Playwright 层**：`testIgnore` 忽略 `_(.*)` 和 `debug-*` 用例；当 `PLAYWRIGHT_QIAYOU=1` 时还忽略 `qiaoyou-*`。
2. **脚本层**：按模块名或 spec 名过滤，并把短名映射回中文模块名。

需要注意：过滤词是按绝对路径正则匹配的，必须带 `.spec` 后缀，否则会意外匹配仓库根目录名，退化为全量执行。

**章节来源**
- [playwright.config.js:1-36](file://frontend/playwright.config.js#L1-L36)
- [run_isolated_browser_tests.py:1-258](file://scripts/run_isolated_browser_tests.py#L1-L258)

### 前端测试与后端服务的关系
前端测试并不直接操作数据库，而是通过浏览器访问前端页面，再由前端调用后端 API。为保障隔离性，系统采用多重约束：

| 层面 | 机制 |
|---|---|
| 网络层 | 前端通过 `baseURL` 访问隔离的前端预览服务。 |
| 认证层 | `global-setup.js` 先调用后端登录，再把 token 写入 `storageState`，避免 UI 登录页干扰。 |
| 实例层 | 所有请求携带 `X-Instance-ID`，后端拒绝不属于当前实例的请求。 |
| 运行层 | 每个测试工作区有独立 `instance_id`、`run_id`、后端端口、前端端口、账号和密码。 |
| 数据层 | 每个模块在独立数据库中创建测试账本和数据，互不污染。 |
| 报告层 | 每个模块的输出目录和 report.json 独立保存。 |

```mermaid
flowchart LR
    A["Playwright 浏览器"] --> B["前端页面"]
    B --> C["前端 API 客户端"]
    C --> D["后端服务"]
    D --> E["隔离数据库"]
    F["global-setup.js"] --> A
    F --> D
    F --> G["storageState"]
    A --> H["spec 用例"]
    H --> B
```

**图表来源**
- [playwright.config.js:1-36](file://frontend/playwright.config.js#L1-L36)
- [global-setup.js:1-42](file://frontend/tests/e2e/global-setup.js#L1-L42)
- [run_isolated_browser_tests.py:1-258](file://scripts/run_isolated_browser_tests.py#L1-L258)

**章节来源**
- [playwright.config.js:1-36](file://frontend/playwright.config.js#L1-L36)
- [global-setup.js:1-42](file://frontend/tests/e2e/global-setup.js#L1-L42)
- [run_isolated_browser_tests.py:1-258](file://scripts/run_isolated_browser_tests.py#L1-L258)

### 关键用户场景自动化编写方法
`frontend/e2e/core-flow.spec.js` 是一个完整的业务闭环示例，涵盖：

1. 首页加载。
2. 设置期初余额。
3. 新建商品。
4. 新建供应商。
5. 新建客户。
6. 创建采购单并入库。
7. 创建销售单并出库。
8. 编辑商品售价。
9. 后续还包括供应商编辑、报表查看等步骤。

编写此类场景时应遵循：

- 优先使用语义化定位器，例如按钮文本、标签名称、角色。
- 使用 `waitForLoadState('networkidle')` 等待网络空闲。
- 对弹窗使用可见对话框容器，而不是全局模糊选择器。
- 表单填写后显式点击保存，并处理可能的自动关闭或遮罩残留。
- 对关键节点截图，便于失败回溯。
- 对耗时较长的页面交互适当增加等待，但避免滥用固定延时。
- 保持用例幂等：删除或更新时使用唯一命名，避免与其他 spec 冲突。

该用例展示了如何把一个真实用户旅程拆成可重复执行的自动化步骤，而不是简单验证某个按钮能否点击。

**章节来源**
- [core-flow.spec.js:1-200](file://frontend/e2e/core-flow.spec.js#L1-L200)

### CI 中的 E2E 验证
`.github/workflows/test-isolation.yml` 定义了 master 推送、pull request 和手动触发的隔离检查。关键步骤包括：

- 安装 Python 3.11 和 Node 22。
- 安装后端隔离依赖和前端依赖。
- 安装 Chromium。
- 验证实例、助手及浏览器隔离。
- 验证测试引导、网页写保护、连接目标。
- 运行关键 E2E 子集：收件提取、收件业务、税务检查、报表模板、报表版本、报表证据、业务待办。
- 失败时拷贝临时工作区中的 playwright-results 和后端日志作为 artifact。
- 继续运行更多集成测试，例如业务待办、产品验收等。

```mermaid
flowchart TD
    Trigger["触发事件<br/>push/pr/dispatch"] --> Setup["安装 Python 与 Node"]
    Setup --> InstallDeps["安装后端与前端依赖"]
    InstallDeps --> InstallBrowser["安装 Chromium"]
    InstallBrowser --> IsolationTests["运行隔离检查"]
    IsolationTests --> BootstrapProbe["验证引导与写保护"]
    BootstrapProbe --> ConnectionCheck["验证网页连接"]
    ConnectionCheck --> E2ESubset["运行关键 E2E 子集"]
    E2ESubset --> Artifacts{"是否失败"}
    Artifacts -->|是| Upload["上传失败现场"]
    Artifacts -->|否| MoreTests["运行更多集成测试"]
    Upload --> End["结束"]
    MoreTests --> End
```

**图表来源**
- [test-isolation.yml:1-97](file://.github/workflows/test-isolation.yml#L1-L97)

**章节来源**
- [test-isolation.yml:1-97](file://.github/workflows/test-isolation.yml#L1-L97)

## 依赖关系分析
E2E 体系的依赖关系可以概括为三层：

| 层级 | 组件 | 依赖方向 |
|---|---|---|
| 编排层 | `run_isolated_browser_tests.py` | 依赖 Python 运行时、Uvicorn、Node、Vite、Playwright |
| 配置层 | `playwright.config.js`、`global-setup.js` | 依赖 Playwright、隔离运行时、后端健康接口 |
| 用例层 | `frontend/tests/e2e/*.spec.js` | 依赖前端页面、后端 API、storageState |
| 平台层 | `.github/workflows/test-isolation.yml` | 依赖 GitHub Actions、Python、Node、Chromium |

```mermaid
graph TB
    A[".github/workflows/test-isolation.yml"] --> B["scripts/run_isolated_browser_tests.py"]
    B --> C["frontend/playwright.config.js"]
    C --> D["frontend/tests/e2e/global-setup.js"]
    C --> E["frontend/tests/e2e/*.spec.js"]
    B --> F["backend/main:app"]
    B --> G["frontend/vite preview"]
```

**图表来源**
- [test-isolation.yml:1-97](file://.github/workflows/test-isolation.yml#L1-L97)
- [run_isolated_browser_tests.py:1-258](file://scripts/run_isolated_browser_tests.py#L1-L258)
- [playwright.config.js:1-36](file://frontend/playwright.config.js#L1-L36)
- [global-setup.js:1-42](file://frontend/tests/e2e/global-setup.js#L1-L42)

**章节来源**
- [test-isolation.yml:1-97](file://.github/workflows/test-isolation.yml#L1-L97)
- [run_isolated_browser_tests.py:1-258](file://scripts/run_isolated_browser_tests.py#L1-L258)
- [playwright.config.js:1-36](file://frontend/playwright.config.js#L1-L36)
- [global-setup.js:1-42](file://frontend/tests/e2e/global-setup.js#L1-L42)

## 性能与并行策略
当前体系对性能和不稳定性做了明确权衡：

| 维度 | 当前策略 | 原因 |
|---|---|---|
| Playwright workers | 强制为 1 | 多 worker 共享同一隔离后端时，账本守卫状态互相污染，曾出现大量假失败。 |
| 断言超时 | 10 秒 | 高负载机器启动链较慢，默认 5 秒余量不足。 |
| 用例超时 | 本地 30 秒，CI 60 秒 | 本地快速失败让位；CI 给慢用例留余量。 |
| 重试次数 | 0 | 避免掩盖不稳定问题。 |
| 前端加载 | 预构建 + preview | 减少 dev server 按需编译开销。 |
| 模块级并行 | 可选 `--parallel` | 每个模块独立后端，从根源规避共享后端问题。 |
| 报告 | JSON + list | 便于 CI 归档和分析。 |

如果需要进一步提速，建议：

- 继续按域拆分 spec，保持每个 spec 尽量短小。
- 使用 `--parallel` 在本地或 CI 中并发运行多个域。
- 避免在 spec 中使用固定长时间等待，改用网络空闲或元素可见等待。
- 对大数据量列表使用分页种子，而不是在每个 spec 中重复造数。
- 谨慎扩大 Playwright `workers`，除非已完成 per-worker 独立后端改造。

**章节来源**
- [playwright.config.js:1-36](file://frontend/playwright.config.js#L1-L36)
- [run_isolated_browser_tests.py:1-258](file://scripts/run_isolated_browser_tests.py#L1-L258)

## 关键用户场景自动化指南
下面给出常见 E2E 场景的编写要点，结合现有 spec 风格进行说明。

### 登录场景
由于 `global-setup.js` 已注入 `storageState`，普通 spec 不需要再模拟登录页。若需要验证登录态失效或刷新行为，应：

- 清空或修改 `storageState` 后再访问受保护页面。
- 捕获跳转到登录页的行为。
- 校验登录后回到预期页面。
- 注意不要影响其他 spec，因为 `storageState` 是全局会话状态。

参考路径：[global-setup.js:1-42](file://frontend/tests/e2e/global-setup.js#L1-L42)

### 数据录入场景
以商品、供应商、客户为例，推荐步骤：

1. 进入对应管理页面。
2. 点击新增按钮。
3. 填写必填字段，使用唯一名称避免冲突。
4. 提交表单。
5. 等待对话框关闭或遮罩消失。
6. 在列表中验证新增记录存在。
7. 必要时截图。

参考路径：[core-flow.spec.js:1-200](file://frontend/e2e/core-flow.spec.js#L1-L200)

### 业务单据场景
采购和销售单据涉及关联选择，推荐：

- 先创建基础数据（商品、供应商、客户）。
- 在单据中选择关联实体。
- 填写数量、单价，确认金额计算符合预期。
- 提交后检查库存、往来、财务变化。
- 对异常路径补充负向用例，例如库存不足、单价异常。

参考路径：[core-flow.spec.js:1-200](file://frontend/e2e/core-flow.spec.js#L1-L200)

### 报表生成场景
报表类用例应关注：

- 报表入口是否可达。
- 筛选条件是否生效。
- 合计、分页、排序是否符合预期。
- 凭证证据、报表版本、模板是否可追溯。
- 失败时保留截图和 trace。

参考路径：[playwright.config.js:1-36](file://frontend/playwright.config.js#L1-L36)

### 完整业务流程
`core-flow.spec.js` 展示了从期初余额到采购、销售、报表的完整链路。编写类似长流程时，建议：

- 拆分为多个 spec，每个 spec 专注一个主流程。
- 共享基础数据，避免重复构造。
- 对跨页跳转使用路由或页面标题断言。
- 对关键节点添加注释和截图。
- 对可能失败的中间步骤增加容错等待。

参考路径：[core-flow.spec.js:1-200](file://frontend/e2e/core-flow.spec.js#L1-L200)

### 巧游回放特殊场景

#### 税款缴款场景
税款缴款必须通过 `/api/payments` 接口，并在校验申报状态：

1. 调用 `POST /api/payments`，传入 `payment_type=tax`、`tax_type`、`tax_period`、`payment_method=private_advance`、`advancer_name`。
2. 回读 `/api/tax/declaration-status`，校验申报状态为"已缴清"。
3. 校验已缴金额与申报快照逐分对齐，剩余应缴为 0。
4. 注意：滞纳金（6711）仍走个人垫付入口，不在缴税改道范围内。

参考路径：[qiaoyou-full-replay.spec.js:157-177](file://frontend/tests/e2e/qiaoyou-full-replay.spec.js#L157-L177)

#### 公司采购场景
对于改判为公司采购的场景：

1. 调用 `/api/invoices/quick` 创建采购发票，传入 `payment_method=company`。
2. 不传 `advancer_name` 和 `advance_date`。
3. 校验生成的采购单 `payment_method=company` 且 `payment_status=unpaid`。
4. 在黄金校验阶段，单独列出改判形成的未付应付，不与测试通过合并。

参考路径：[qiaoyou-full-replay.spec.js:103-130](file://frontend/tests/e2e/qiaoyou-full-replay.spec.js#L103-L130)

#### 纳税人切换场景
纳税人身份切换使用正式 API 接口：

1. 调用 `GET /api/accounts` 获取当前账本信息。
2. 调用 `PUT /api/accounts/{id}`，传入 `name`（必填，回填当前账本名）、`taxpayer_type`、`effective_date`、`basis`。
3. 回读 `/api/accounts/{id}/taxpayer-identities`，校验身份历史记录。
4. 校验身份记录的 `confirmation_status=confirmed` 且 `basis` 已落库。

参考路径：[qiaoyou-full-replay.spec.js:184-195](file://frontend/tests/e2e/qiaoyou-full-replay.spec.js#L184-L195)

#### 双路径对账失败排查
当双路径对账失败时：

1. 查看控制台输出的 `console.table`，包含字段名、标签、引擎值、独立 SQL 值、差额、说明。
2. 查看与底稿数字对照的差异原因表，每条差异都有可核实的原因说明。
3. 对于改判公司采购形成的未付应付，单独查看第④部分的输出。
4. 失败信息会点名到字段级别，便于直接判归因。

参考路径：[qiaoyou-full-replay.spec.js:620-680](file://frontend/tests/e2e/qiaoyou-full-replay.spec.js#L620-L680)

## 故障排查
常见问题和定位方式：

| 现象 | 可能原因 | 排查建议 |
|---|---|---|
| 登录失败 | 后端不可用或实例身份不匹配 | 检查 `/api/health` 返回，确认 `X-Instance-ID` 正确。 |
| 用例找不到 | 过滤参数错误或 spec 名不完整 | 确认传入的是 `.spec.js` 完整文件名，或使用域名短名。 |
| 并行失败 | 多 worker 共享后端 | 保持 `workers=1`，或使用 `--parallel` 做模块级并行。 |
| 前端白屏 | 前端预览服务未启动或端口冲突 | 检查前端日志，确认 Vite preview 成功绑定端口。 |
| 后端启动超时 | 数据库迁移或初始化失败 | 查看后端进程日志，确认健康接口可访问。 |
| 数据污染 | 多个测试共用同一个数据库 | 确认使用独立工作区和隔离账号。 |
| 截图缺失 | 未失败或截图策略限制 | 检查 `screenshot: only-on-failure`，失败时查看 trace。 |
| CI 失败但本地通过 | 环境差异或速度慢 | 查看 CI 上传的 playwright-results 和后端日志。 |
| 税款缴款失败 | 未先申报或申报金额不匹配 | 确认先调用 VAT 申报接口，缴款金额必须与申报快照逐分对齐。 |
| 采购单状态异常 | 传了垫付参数或 payment_method 错误 | 确认改判公司采购时传 `payment_method=company`，不传 `advancer_name`。 |
| 纳税人切换失败 | 缺少必填字段或依据未落库 | 确认 PUT 请求包含 `name`、`taxpayer_type`、`effective_date`、`basis`。 |
| 双路径对账失败 | 引擎计算与独立 SQL 不一致 | 查看控制台输出的字段级差异表和差异原因说明。 |

定位时优先查看：

- `backend-process.log`：后端启动、健康检查、账户创建、MCP 助手验证日志。
- `frontend-process.log`：Vite build 和 preview 输出。
- `playwright-results/report.json`：Playwright 结构化报告。
- `browser-runtime.json`：隔离运行时 manifest，包含 identity、URL、账号信息等。
- 巧游回放测试的控制台输出：包含 BS 平衡、双路径对账、底稿数字对照、改判公司采购未付应付等详细信息。

**章节来源**
- [run_isolated_browser_tests.py:1-258](file://scripts/run_isolated_browser_tests.py#L1-L258)
- [test-isolation.yml:1-97](file://.github/workflows/test-isolation.yml#L1-L97)
- [playwright.config.js:1-36](file://frontend/playwright.config.js#L1-L36)
- [qiaoyou-full-replay.spec.js:620-680](file://frontend/tests/e2e/qiaoyou-full-replay.spec.js#L620-L680)

## 结论
本项目的 E2E 测试体系以 Playwright 为核心，通过 Python 引导脚本创建完全隔离的后端、前端、数据库和账号环境。Playwright 配置强制串行执行，避免共享后端导致的假失败；而模块级并行则通过多进程各自独立的服务实例实现真正隔离。全局初始化负责安全登录和存储注入，spec 用例专注于页面交互和业务断言。CI 工作流覆盖实例隔离、关键收件、税务、报表和待办等核心场景，并在失败时保留完整现场。

**巧游全量回放测试**作为特殊的 E2E 用例，模拟前端点击录入 67 笔业务并进行黄金报表校验，遵循三条已上线规则：税款缴款改走 `/api/payments` 并校验申报状态、三笔采购改判为公司采购不再传垫付参数、纳税人切换改用正式 API 接口；同时增强了发票定位逻辑与双路径对账失败时的详细报错输出。

对于新增测试，建议遵循现有模块划分，优先编写短小、稳定、可复用的 spec，并通过 `scripts/run_isolated_browser_tests.py` 的域名短名或 spec 名精准运行。只有在明确具备 per-worker 独立后端能力后，才考虑调整 Playwright `workers`。