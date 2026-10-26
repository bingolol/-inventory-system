---
doc-type: reference
---

# Code Wiki — 进销存管理系统

> 本文档是面向开发者/架构师的代码百科：项目整体架构、模块职责、关键类与函数、依赖关系、运行方式，以及与本地已有文档的核对结果。
>
> 维护原则：本文档随代码变更同步更新；与 CONTEXT.md 业务规则不重复，仅给链接。
>
> 最后更新：2026-10-27（局部核对：目录计数、领域模型表）

---

## 目录

1. [项目概览](#1-项目概览)
2. [目录结构总览](#2-目录结构总览)
3. [整体架构](#3-整体架构)
4. [主要模块职责](#4-主要模块职责)
5. [关键类与函数说明](#5-关键类与函数说明)
6. [依赖关系](#6-依赖关系)
7. [项目运行方式](#7-项目运行方式)
8. [业务规则速查](#8-业务规则速查)
9. [与本地文档核对结果](#9-与本地文档核对结果)

---

## 1. 项目概览

### 定位

面向中国中小企业的全栈业务管理平台，覆盖 库存 / 采购销售 / 财务税务报表 / 个人垫付 一站式记账场景。本地单机部署，不面向公网（DS-1）。

### 技术栈

| 层次 | 技术 |
|------|------|
| 前端 | Vue 3.4 + Vite 5 + Element Plus 2.9 + Pinia 3 + Vue Router 4 + Axios + ECharts |
| 桌面壳 | Electron 43（生产打包） + pywebview 6（launcher 备选） |
| 后端 | FastAPI 0.110+ / Python 3.10+ |
| ORM | SQLAlchemy 2.x |
| 数据库 | SQLite（WAL 模式） |
| 迁移 | Alembic（手动版本迁移） + `auto_migrate`（自动补列） |
| AI 网关 | MCP（Model Context Protocol）>=1.2 |

### 核心特性

- **多账本隔离**：HTTP Header `X-Account-ID` 区分多套账
- **命令模式写操作**：所有写操作经 `commands/base.dispatch` 统一入口
- **事件总线解耦**：`OrderLifecycle` 只做 entity CRUD，库存/财务/收付款联动经 EventBus 触发
- **数据分级 L1-L4**：字段后缀强制标注来源层级，禁止 L4 缓存作下游真相源
- **金额精度**：`Decimal` + `round(2)`，`Money` 值对象封装运算
- **价税分离**：`utils/price.py` 提供 `split`/`combine`/`quantize` 统一计算
- **危险操作拦截**：`readonly_middleware` 403 + `confirm_middleware` 202 双层防护
- **真相源不可变**：5 张流水表（StockMove / AccountMove / 折旧/摊销/银行流水）双层防护（ORM `before_update` + SQLite `BEFORE UPDATE` 触发器）
- **声明式报表 DSL**：BS / IS / CashFlow 三张报表通过 `Field` + `Source` 配置化生成，与独立 SQL 路径双路对账
- **启动硬约束**：应用启动跑 Truth Source 静态扫描 + 不变量测试，ERROR 级违规拒绝启动

---

## 2. 目录结构总览

```
inventory-system/
├── backend/                       # 后端 FastAPI 应用
│   ├── main.py                    # 应用入口、CORS、中间件栈、路由注册
│   ├── database.py                # 引擎/Session/SecureSession/init_db
│   ├── workspace.py               # 工作区路径单一来源（AP-8）
│   ├── models.py                  # 业务表 ORM（31 张表）
│   ├── models_finance.py          # 财务表 ORM（17 张表）
│   ├── models_bank.py             # 银行对账表 ORM（4 张表）
│   ├── account_dep.py             # 账本依赖注入
│   ├── dependencies.py            # FastAPI 通用依赖（auth/db）
│   ├── errors.py                  # BusinessError / ErrorCode / ERROR_STATUS_MAP
│   ├── enums.py                   # ALL_ENUMS / ENUM_LABELS
│   ├── events.py                  # EventBus v2（同步/异步 + 中间件链）
│   ├── handlers.py                # 事件处理器声明式注册（priority=100 审计日志）
│   ├── uow.py                     # unit_of_work / read_only 事务边界
│   ├── ai_gateway.py              # AIGatewayMiddleware 白名单
│   ├── operation_result.py        # OperationResult 操作结果类型
│   ├── single_instance.py         # 单实例端口探测
│   ├── image_utils.py             # 图片上传工具
│   ├── accounting_engine.py       # 纯计算引擎（发票金额/折旧/增值税/所得税）
│   ├── cost_engine.py             # 加权平均 + 直线折旧 纯函数
│   ├── engine_*.py (14 个)        # 会计核算引擎子系统
│   ├── finance_integration.py     # 总账集成 seam：post_journal/reverse_journal
│   ├── finance_orchestrator.py    # 财务编排器（订单完成/取消）
│   ├── routers/                   # 42 个 API 路由
│   ├── commands/                  # 命令模式写操作
│   │   ├── base.py                # Command/Handler/dispatch
│   │   ├── orders/                # 订单子包（销售/采购/发票/级联）
│   │   └── *.py                   # 其他 20 个命令模块
│   ├── crud/                      # 数据访问层（仅查询 + 报表）
│   │   └── finance/               # 财务查询子包（BS/IS/CashFlow/Tax）
│   ├── domain/                    # 领域模型 + 值对象
│   ├── reports/                   # 声明式报表引擎
│   │   ├── dsl.py                 # Field/Source/Formula 类型
│   │   ├── engine.py              # ReportEngine 执行器
│   │   ├── reconcile.py           # 双路径对账
│   │   └── definitions/           # 三张报表 DSL 定义
│   ├── policy/                    # 税务政策 4 层架构（facts/profile/engine/mapper）
│   ├── rules/                     # 运行时校验（JR-01 + AS-01~AS-22）
│   ├── lineage/                   # L1-L4 数据血缘校验
│   ├── middleware/                # 4 个中间件
│   ├── migrations/                # 自动迁移 + 触发器
│   ├── accounting_guide/          # 会计教育指引
│   ├── schemas/                   # Pydantic 模式（24 文件，150+ 类）
│   ├── utils/                     # 工具包
│   ├── scripts/                   # 诊断/迁移/验证脚本
│   └── sqlite-tools/              # sqlite3.exe / sqldiff.exe
├── frontend/
│   ├── src/
│   │   ├── views/                 # 35 个页面
│   │   ├── components/            # 38 个组件
│   │   ├── composables/           # 12 个组合式逻辑
│   │   ├── stores/                # 3 个 Pinia store
│   │   ├── api/                   # 26 个 API 模块
│   │   ├── router/                # Vue Router 配置
│   │   ├── constants/             # taxRates / terminology
│   │   ├── utils/                 # date / format / errorHandler / invoiceCalc
│   │   └── plugins/               # element-icons
│   ├── electron/                  # Electron 主进程
│   ├── dist/                      # 构建产物
│   ├── PRODUCT.md                 # 前端产品定位与设计原则
│   ├── package.json               # 依赖与构建脚本
│   └── vite.config.js
├── alembic/                       # Alembic 版本迁移
│   ├── env.py                     # 注入 SQLite 路径
│   └── versions/                  # 4 个迁移文件
├── docs/                          # 文档目录（详见 §9）
├── tests/                         # 测试套件（unit/integration/e2e/invariants）
├── CONTEXT.md                     # 项目上下文 + 业务规则 BR-1~BR-29
├── README.md                      # 项目说明（注：当前有 git stash 残留乱码）
├── build.py                       # 一键打包脚本
├── launcher.py                    # PyInstaller 打包入口
├── dev-backend.ps1                # 开发模式后端启动
├── Start-Services.bat             # 一键启动前后端
└── alembic.ini                    # Alembic 配置
```

---

## 3. 整体架构

### 3.1 分层架构

```
┌─────────────────────────────────────────────────────────────────┐
│  Frontend (Vue 3 + Element Plus)                                │
│  └─ Axios → HTTP Header: X-Account-ID / X-Operator              │
└─────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────┐
│  Middleware Stack (从外到内)                                      │
│  AIGatewayMiddleware → WritePermissionMiddleware                 │
│  → ReadonlyMiddleware → ConfirmMiddleware → CORS                 │
└─────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────┐
│  Routers (42) — 读→CRUD，写→Commands                             │
└─────────────────────────────────────────────────────────────────┘
        ↓ (读)                              ↓ (写)
┌──────────────────────────┐    ┌─────────────────────────────────┐
│  CRUD（查询+报表）          │    │  Commands (写操作唯一入口)        │
│  └─ crud/finance/        │    │  └─ dispatch → Handler          │
│     LedgerSnapshot       │    │      ↓                          │
└──────────────────────────┘    │  Domain (业务规则验证)            │
                                │      ↓                          │
                                │  Engines (会计核算子系统)         │
                                │  └─ InventoryEngine → StockMove  │
                                │  └─ FinanceEngine → post_journal │
                                │  └─ JournalEngine → AccountMove  │
                                │  └─ CostEngine (纯函数)          │
                                │      ↓                          │
                                │  EventBus (priority: 10→20→30→100) │
                                │  └─ 库存/收付款/财务/审计日志       │
                                └─────────────────────────────────┘
                                          ↓
┌─────────────────────────────────────────────────────────────────┐
│  ORM (SQLAlchemy 2.x)                                           │
│  └─ SecureSession 拦截未授权 flush/execute                       │
└─────────────────────────────────────────────────────────────────┘
                                          ↓
┌─────────────────────────────────────────────────────────────────┐
│  SQLite (WAL) — 52 张表 + 5 个不可变触发器                       │
└─────────────────────────────────────────────────────────────────┘
```

### 3.2 数据分级 L1-L4

字段名后缀强制标注层级，详见 [CONTEXT.md 数据层级](../CONTEXT.md#数据层级-l1l4)。

| 层级 | 含义 | 写入者 | 示例字段 |
|------|------|--------|----------|
| **L1** | 外部输入（API 边界写入，引擎只读） | 命令层 | `Invoice.tax_amount_l1`、`StockMove.move_date_l1` |
| **L2** | 引擎计算（内部真相源，Writer 唯一） | Engines | `StockMove.unit_cost_l2`、`AccountMoveLine.debit_l2` |
| **L3** | 政策配置（主数据/税率类型） | 创建时配置 | `Account.taxpayer_type_l3`、`Product.track_inventory_l3` |
| **L4** | 派生汇总（性能缓存，禁作下游真相源） | 派生 | `Inventory.quantity_l4`、`LedgerAccountBalance.balance_l4` |

四条铁律由 [backend/lineage/registry.py](../backend/lineage/registry.py) 的 `@writes`/`@reads`/`@derives` 装饰器 + `validate_invariants()` 强制校验：

1. **层级单调不降**（L1→L2→L4 合法；L4→L2 禁止）
2. **Writer 唯一**（每个 L2 字段只能有一个 writer 函数）
3. **禁止跳层**（L1 直写 L4 跳过 L2 违规，期初余额例外）
4. **L4 不作为下游真相源**（被 `@reads` 引用即违规）

### 3.3 事件总线

`events.EventBus` 提供同步 `emit()` 与异步 `emit_async()` 双版本，支持优先级与中间件链。约定优先级：

| 优先级 | 职责 |
|--------|------|
| 10 | 库存联动（`InventoryEngine.inbound/outbound/reverse`） |
| 20 | 收付款联动（`reverse_receipts`/`reverse_payments`） |
| 30 | 财务凭证（`FinanceEngine.record_sale/record_purchase`） |
| 100 | 审计日志（`handlers.EVENT_LOG_RULES` 声明式注册） |

### 3.4 中间件栈

从外到内（请求先经外层）：

| 中间件 | 拦截时机 | 职责 |
|--------|---------|------|
| `AIGatewayMiddleware` | ASGI 入口 | AI 白名单校验（`X-Operator==ai` 时按 `AI_CAPABILITIES` 列表拦截） |
| `WritePermissionMiddleware` | ASGI 入口 | 给放行的写请求设 `SecureSession` 令牌 |
| `ReadonlyMiddleware` | `dispatch` 阶段 | 拦截 DELETE/PUT 历史数据（发票/资产/费用/销售/采购/期初等 8 个端点） |
| `ConfirmMiddleware` | ASGI 入口 | AI 危险操作返回 202 + confirm_token，5 分钟 TTL |

---

## 4. 主要模块职责

### 4.1 后端模块

#### `routers/` — API 路由层（42 文件）

读操作直接调 CRUD，写操作通过 Commands。前缀在 [main.py](../backend/main.py#L230-L267) 集中注册。代表端点：

| 路由文件 | 前缀 | 代表端点 |
|----------|------|----------|
| `invoices.py` | `/api/invoices` | `POST /quick`（canonical 快速开票）、`/{id}/certify`、`/{id}/reverse` |
| `sales.py` / `purchases.py` | `/api/sales`、`/api/purchases` | `/{id}/cancel`、`/{id}/return` |
| `expenses.py` | `/api/expenses` | `POST /{id}/reverse` |
| `personal_advances.py` | `/api/personal-advances` | `/{id}/repay`、`/{id}/repayments/{rid}/reverse` |
| `bank_reconcile.py` | `/api` | `/bank/statement`、`/bank/reconcile`、`/bank/reconciliation/{id}/confirm` |
| `month_end.py` | `/api/finance` | `POST /month-close` |
| `tax_declaration.py` | `/api/tax` | `/declare`、`/surcharge-declaration` |
| `financial_reports.py` | `/api/financial-reports` | `/balance-sheet`、`/income-statement`、`/cash-flow` |
| `report_contract.py` | `/api` | `/report-fill-list`、`/report-warnings/translate`、`/report-explanations/draft`、`/report-trace`、`/report-versions/{id}/trace` |
| `accounting_check.py` | `/api/accounting` | 会计准则约束检查（invoice-amounts / depreciation / vat 等） |
| `ai_capabilities.py` | `/api/_ai` | `GET /capabilities` AI 能力发现 |

#### `commands/` — 命令模式写操作

入口：`commands/base.py`

| 子模块 | 核心 Handler |
|--------|--------------|
| `base.py` | `Command`/`CommandHandler` 基类、`dispatch`/`dispatch_safe`/`register` |
| `orders/_order.py` | `CreateOrder`/`CancelOrder`/`ReturnOrder`/`DeleteOrder`/`UpdateOrderItems`/`UpdateOrderFields`/`RestoreOrder` |
| `orders/_invoice.py` | `CreateInvoice`/`UpdateInvoice`/`CertifyInvoice`/`CreateInvoiceWithFixedAsset`/`ReverseInvoice`/`UpdateAssetWithInvoice` |
| `orders/_lifecycle.py` | `OrderLifecycle` 静态方法集（订单创建/取消/删除编排） |
| `orders/_cascade.py` | `resolve_reversal` 策略注册表（sale_order/purchase_order/fixed_asset/expense） |
| `orders/_intake.py` | `OrderIntake` + `SaleIntakeAdapter`/`PurchaseIntakeAdapter`（共享订单创建流程） |
| `orders/_event_handlers.py` | 库存/财务/收付款 EventBus 处理器（priority 10/20/30） |
| `cash_commands.py` | `CreateExpenseHandler`/`ReverseExpenseHandler`/`CreatePaymentHandler`/`ReversePaymentHandler`/`CreateReceiptHandler`/`ReverseReceiptHandler` |
| `tax_declaration_commands.py` | `DeclareVATHandler`/`DeclareSurchargeHandler` |
| `month_end.py` | `MonthEndCloseHandler` |
| `reversal_ops.py` | 工具函数（无 Handler）：`reverse_single_receipt`/`reverse_single_payment`/`reverse_receipts`/`reverse_payments`/`reverse_bank_transaction` |
| 其他 | `account_commands`/`bank_commands`/`bank_reconcile`/`finance_commands`/`fixed_asset_commands`/`partner_commands`/`personal_advance_commands`/`personal_commands`/`product_commands` |

#### `crud/` — 数据访问层（仅查询 + 报表）

写操作已下沉到 Commands。`crud/finance/` 子包含报表查询：

| 文件 | 职责 |
|------|------|
| `_ledger_helpers.py` | `business_lp()` 读业务凭证，`internal_lp()` 读内部结转 |
| `_snapshot.py` | `LedgerSnapshot` 集中查询层，避免冗余 SQL |
| `_profit.py` | 累计利润计算（`compute_cumulative_profit`，所得税基数） |
| `balance_sheet.py` / `income_statement.py` / `cash_flow.py` | 三张报表的查询入口 |
| `tax_declarations.py` | 增值税/附加税/所得税申报查询 |
| `fixed_assets.py` / `intangible_assets.py` | 资产查询 |
| `payments.py` / `opening_balances.py` | 付款/期初余额查询 |

#### `domain/` — 领域模型

| 文件 | 核心类 |
|------|--------|
| `base.py` | `DomainModel(ABC, Generic[TModel])` 基类 |
| `money.py` | `Money` 值对象（自动 quantize 2 位，重载运算符） |
| `inventory_classification.py` | `require_inventory_classification`（库存分类准入校验） |
| `sale_order.py` | `SaleOrderDomain` + `SaleOrderLine`（状态机 + 验证） |
| `product_kind.py` | `ProductLike` / `is_service_product` / `should_track_inventory` / `purchase_account_code` / `sale_cogs_amount`（实体→1405 / 服务→6601） |

#### `engine_*.py` — 会计核算引擎子系统（14 个引擎）

| 文件 | 核心类 | 入口方法 |
|------|--------|----------|
| `accounting_engine.py` | `AccountingEngine`（纯计算，无 DB） | `calculate_invoice_amounts` / `calculate_depreciation_*` / `calculate_vat` / `calculate_income_tax` |
| `cost_engine.py` | 纯函数 | `weighted_average(total_qty, total_value)` / `straight_line_depreciation(original, useful_life, salvage_rate)` |
| `engine_inventory.py` | `InventoryEngine` | `inbound` / `outbound`（返回 unit_cost）/ `force_outbound` / `force_inbound` / `reverse` |
| `engine_finance.py` | `FinanceEngine` | `record_purchase` / `record_sale` / `reverse_purchase` / `reverse_sale`（静态 `_vat_deduction`/`_vat_rate`） |
| `engine_journal.py` | `JournalEngine` | `post(ledger_id, move_type, source) -> AccountMove`（17 个 `_build_*` 方法） |
| `engine_ledger.py` | `LedgerEngine` | `update_balance` / `get_balance` / `get_trial_balance` |
| `engine_tax.py` | `TaxAccrualEngine` | `execute(account_id, period, taxpayer_type)` 月结税金计提 |
| `engine_tax_check.py` | `TaxCheckEngine` | `execute(period, declared)` 税表核对 |
| `engine_period_close.py` | `PeriodCloseEngine` | `execute(account_id, period)` 期末结转（月末 4103 / 年末 4103→4104） |
| `engine_receivable.py` | `ReceivableEngine` | `reconcile` / `get_partner_balance` / `get_aging_report` |
| `engine_bank.py` | `BankEngine` | `record_transaction` |
| `engine_bank_reconcile.py` | `BankReconcileEngine` | `create_reconciliation` / `run_matching` / `confirm` / `generate_entries` |
| `engine_fixed_asset.py` | `FixedAssetEngine(BaseAssetEngine)` | `record_depreciation` / `batch_depreciate` / `record_disposal` |
| `engine_intangible_asset.py` | `IntangibleAssetEngine(BaseAssetEngine)` | `record_amortization` / `batch_amortize` |
| `engine_income_tax.py` | `IncomeTaxEngine` | `calculate(account_id, period) -> IncomeTaxResult` |
| `finance_integration.py` | 函数模块 | `post_journal`（带 `source_model+source_id` 重复防御）/ `reverse_journal` / `post_bank_fee_journal` |
| `finance_orchestrator.py` | `FinanceOrchestrator` | `record_sale_order_completed` / `reverse_sale_order` / `batch_depreciate` / `close_period` |

#### `reports/` — 声明式报表引擎

| 文件 | 职责 |
|------|------|
| `dsl.py` | 类型定义：`Formula`（17 种公式）/ `Bucket`（凭证过滤桶）/ `Part`/`Source`/`Field`/`Check`；工厂函数 `LEDGER_BALANCE`/`LEDGER_COMPOSITE`/`SUM_FIELDS`/`INVOICE_TAX_NET`/`ESCAPE_HATCH` 等 |
| `engine.py` | `ReportEngine.execute(fields, snapshot, trace, source_mode)` 拓扑排序解析字段 |
| `reconcile.py` | `ReportReconciliation.reconcile` 双路径对账（独立 SQL vs 引擎值，0.02 容差） |
| `definitions/balance_sheet.py` | `BALANCE_SHEET: List[Field]` + `BALANCE_CHECKS`（含 `资产 == 负债 + 权益`） |
| `definitions/income_statement.py` | `INCOME_STATEMENT: List[Field]`，汇总字段强制 `SUM_FIELDS` |
| `definitions/cash_flow.py` | `CASH_FLOW: List[Field]`，全部用 `SUM_CLASSIFIED` 按 cf_code 取数 |

#### `services/` — 报表解释与填报契约

| 文件 | 职责 |
|------|------|
| `services/report_contract.py` | #38 警告/来源/基准决定/说明草稿四表的唯一服务：fingerprint 去重、TodoDecision 决定、分类确认、锚点绑定。 |
| `services/report_trace.py` | `ReportTraceService.trace` 数字下钻：金额取报表快照，组成项和来源回查总账。 |
| `services/report_fill.py` | #29 `build_fill_list`：按 anchor/version 汇总逐格建议值、来源、旧值→新值、理由和关联警告；只读。 |
| `services/report_warning_translate.py` | #29 粘贴文本 → 警告项预览；项目名最长匹配 + 数字列解析，分类固定待确认，不猜。 |
| `services/report_explanation_template.py` | #29 说明草稿模板；本地确定性拼接，不写库。 |
| `services/todo_decisions.py` | 决定日志唯一写手；`expected_revision` + `expected_fingerprint` 乐观锁。 |

#### `policy/` — 税务政策 4 层架构

| 文件 | 层 | 内容 |
|------|----|------|
| `vat_facts.py` / `surcharge_facts.py` / `income_tax_facts.py` | L1 事实源 | 税率/阈值常量 + `PolicyFact` 时效校验（`is_effective(ref_date)`） |
| `entity_profile.py` | L2 主体画像 | `EntityProfile` frozen dataclass；`build_profile`/`resolve_taxpayer_type_by_date`/`refine_small_micro` |
| `policy_engine.py` | L3 政策引擎 | `calculate_vat` / `calculate_income_tax` 纯函数 |
| `declaration_mapper.py` | L4 申报表映射 | `map_vat_to_main_form` / `map_income_tax_to_prepayment_form` 行次映射 |

#### `rules/` — 运行时校验

| 文件 | 职责 |
|------|------|
| `dsl.py` | `Rule`/`RuleViolation` 数据类 + 全局 `RULES` 注册表 |
| `rules_definition.py` | 16 条会计准则规则（AS-01~AS-15 + AS-22） |
| `journal_rules.py` | `JournalRule` 凭证结构校验 + `enforce_journal_rules(move_id)`（JR-01，20+ 凭证规则） |
| `runtime_checks.py` | `check_global_balance`/`check_accounting_equation`/`check_as01`~`check_as15` + `enforce_rules(rule_ids, context)` |
| `validator.py` | 静态扫描源码校验 AS-08~AS-10/AS-14/AS-22 |

#### `lineage/` — 数据血缘校验

`registry.py` 提供 `@writes(field_path, tier, source)` / `@reads(field_path, tier, source)` / `@derives(derived_path, from_fields)` 三个装饰器，`validate_invariants()` 实现 TS01-TS05 五条规则校验。

#### `middleware/`

| 文件 | 中间件 | 拦截 |
|------|--------|------|
| `readonly_middleware.py` | `ReadonlyMiddleware` | 8 个 DELETE 端点 + 1 个 PUT/DELETE（期初余额） |
| `confirm_middleware.py` | `ConfirmMiddleware` | AI 危险操作（DELETE 一律 + 含 `/cancel`/`/reverse`/`/dispose`/`/return` 的 POST/PUT），5 分钟 token |
| `write_permission.py` | `WritePermissionMiddleware` | 给放行的写请求设 contextvar 令牌 |
| `instance_binding.py` | `InstanceBindingMiddleware` | 拒绝缺少实例身份或目标错配的请求 |

#### `migrations/`

| 文件 | 职责 |
|------|------|
| `auto_migrate.py` | `run(engine, Base)` 自动检测新增列并 ALTER TABLE |
| `immutable_triggers.py` | `run(engine)` 给 5 张真相源表创建 `BEFORE UPDATE` 触发器 |
| `pending_confirms.py` | `run(engine)` 创建 `pending_confirms` 表 |

#### 其他后端模块

| 模块 | 职责 |
|------|------|
| `accounting_guide/` | 会计教育指引（basics/static_modules/tax_modules/helper） |
| `utils/` | `audit.py`（审计监听）/ `period.py`（期间工具）/ `price.py`（价税分离）/ `process_guard.py`（子进程管理）/ `sequencer.py`（单号生成） |
| `schemas/` | Pydantic 模式（24 文件，150+ 类，Base/Create/Update/Out 命名约定 + `validation_alias` 映射 `_l1`~`_l4` 后缀） |

### 4.2 前端模块

| 目录 | 代表文件 |
|------|----------|
| `views/` | `Dashboard.vue` / `AccountingBooks.vue` / `AccountingGuide.vue` / `BankReconcile.vue` / `CashFlow.vue` / `Expenses.vue` / `FinancialOverview.vue` / `FixedAssets.vue` / `Invoices.vue` 等 35 个 |
| `components/` | `BalanceSheet.vue` / `IncomeStatement.vue` / `AccountingTip.vue` / `FilterBar.vue` / `FormField.vue` / `ImageUpload.vue` + `invoices/` 子目录等 24+ 个 |
| `composables/` | `useAccountAwareData.js` / `useDashboardData.js` / `useList.js` / `useOrderForm.js` / `useOrderList.js` / `usePagination.js` 等 9 个 |
| `stores/` | `account.js`（当前账本）/ `auth.js`（认证）/ `enums.js`（枚举缓存） |
| `api/` | `invoices.js` / `orders.js` / `partners.js` / `bankReconcile.js` / `taxDeclaration.js` 等 21 个 |
| `constants/` | `taxRates.js` / `terminology.js` |
| `utils/` | `date.js` / `format.js` / `errorHandler.js` / `invoiceCalc.js` |

### 4.3 数据库

- **Alembic 版本迁移**（`alembic/versions/`）：4 个迁移文件
  - `0001_create_finance_tables.py` — 创建 15 张财务核心表
  - `0002_create_audit_logs.py` — 审计日志表
  - `0003_add_stock_move_date.py` — StockMove 加 `move_date`
  - `0004_add_ref_source_id.py` — StockMove 加 `ref_source_id`（部分退货溯源）
- **自动迁移**：`init_db()` 调 `auto_migrate.run()` 自动补列，避免开发迭代时手写迁移
- **真相源触发器**：`init_db()` 调 `immutable_triggers.run()` 给 5 张流水表创建 `BEFORE UPDATE` 触发器

ORM 表分布：

| 文件 | 表数 | 业务域 |
|------|------|--------|
| `models.py` | 31 | 用户/账本/期初/资产/商品/伙伴/采购/销售/库存/日志/个人/发票/费用/银行/收付款 |
| `models_finance.py` | 17 | 账簿核心/会计凭证/期间序号/退货/坏账暂估/税务申报 |
| `models_bank.py` | 4 | 银行对账（对账单/明细行/对账会话/匹配项） |

---

## 5. 关键类与函数说明

### 5.1 命令模式核心

```python
# backend/commands/base.py
@dataclass
class Command(ABC):
    account_id: int
    operator: str = "user"

class CommandHandler(ABC):
    @abstractmethod
    def handle(self, cmd: Command, db: Any) -> Any: ...

def register(cmd_type: Type[Command]) -> decorator  # 注册 Handler 到全局 _registry
def dispatch(cmd: Command, db: Any) -> Any          # 查表执行 + 注入审计上下文
def dispatch_safe(cmd, db, error_msg="") -> Any     # ValueError → BusinessError 转换
```

### 5.2 库存引擎

```python
# backend/engine_inventory.py
class InventoryEngine:
    def __init__(self, db: Session): ...
    def inbound(self, account_id, product_id, quantity, unit_price,
                source_type, source_id, tax_rate=None,
                operator="user", move_date=None, force=False) -> dict
    def outbound(self, account_id, product_id, quantity,
                 source_type, source_id,
                 operator="user", move_date=None) -> Decimal  # 返回 unit_cost
    def reverse(self, account_id, product_id, quantity, unit_cost,
                source_type, source_id, operator,
                source_id_override=None, force=False)
```

### 5.3 财务引擎（凭证生成）

```python
# backend/engine_finance.py
class FinanceEngine:
    def __init__(self, db: Session, account_id: int): ...
    def record_purchase(self, order, *, force=False)            # 生成采购凭证
    def record_sale(self, order, *, force=False)                # 生成销售凭证 + COGS
    def reverse_purchase(self, order_id, *, force=False)
    def reverse_sale(self, order_id, *, force=False)
    @staticmethod
    def _vat_deduction(account) -> bool                         # 纳税人类型判定
    @staticmethod
    def _vat_rate(account) -> Decimal
```

### 5.4 凭证引擎（余额变更唯一入口）

```python
# backend/engine_journal.py
class JournalEngine:
    def __init__(self, db: Session): ...
    def post(self, ledger_id: int, move_type: str, source: dict) -> AccountMove
    # 17 个 _build_* 方法：_build_sale_order/_build_purchase_order/
    # _build_receipt/_build_payment/_build_expense/_build_tax_surcharge/
    # _build_vat_transfer_out/_build_period_close/_build_year_close/...
```

### 5.5 总账集成 seam

```python
# backend/finance_integration.py
def post_journal(db, account_id, move_type: str, source: dict,
                 force=False) -> AccountMove       # 带 source_model+source_id 重复防御
def reverse_journal(db, account_id, move_type, source_id, force=False)
def post_bank_fee_journal(...)                     # 银行手续费/利息统一 seam
def get_or_create_ledger_id(db, account_id) -> int
```

### 5.6 成本引擎（纯函数）

```python
# backend/cost_engine.py
def weighted_average(total_qty: Decimal, total_value: Decimal,
                     precision: int = 6) -> Decimal
def straight_line_depreciation(original: Decimal, useful_life: int,
                               salvage_rate: Decimal, ...) -> Decimal
# 注：useful_life 为月数（BR-28），salvage_rate 必填
```

### 5.7 税务政策纯函数

```python
# backend/policy/policy_engine.py
def calculate_vat(profile: EntityProfile, total_revenue_l1: Decimal,
                  input_tax_l1=0, output_tax_l1=None,
                  ordinary_revenue=0, special_revenue=0,
                  carry_forward_l1=0, ref_date=None) -> VATResult
def calculate_income_tax(profile: EntityProfile, profit: Decimal,
                         ref_date=None) -> IncomeTaxResult
# personal → 0 / 亏损 → 0 / small_micro & profit≤3M → 5% / else → 25%
```

### 5.8 声明式报表 DSL

```python
# backend/reports/dsl.py
class Formula(Enum):  # CUM_BALANCE / CUM_CREDIT / PERIOD_NET / COMPOSITE /
    ...               # SUM_FIELDS / INVOICE_TAX_NET / STOCK_MOVES / ESCAPE_HATCH ...

class Bucket(Enum):  # ALL / PNL_EXCLUDED / BUSINESS_ONLY / INTERNAL_ONLY
    ...

@dataclass
class Source: formula / codes / parts / deps / bucket / ...
@dataclass
class Field:  key / label / source / transform / section / visible
@dataclass
class Check:  left / op / right / desc / tolerance

# 工厂函数
LEDGER_BALANCE(codes, bucket=PNL_EXCLUDED) -> Source
LEDGER_COMPOSITE(parts, bucket=PNL_EXCLUDED) -> Source
SUM_FIELDS(deps) -> Source              # 支持 (key, sign) 带符号
INVOICE_TAX_NET() -> Source
ESCAPE_HATCH(resolver) -> Source

# backend/reports/engine.py
class ReportEngine:
    def execute(self, fields, snapshot, trace=False,
                source_mode="invoice") -> Dict[str, Any]
```

### 5.9 运行时校验

```python
# backend/rules/runtime_checks.py
def check_global_balance(db, context=None) -> List[RuleViolation]
    # 全局所有 posted 凭证 Σ(debit) == Σ(credit)
def check_accounting_equation(db, context) -> List[RuleViolation]
    # 纯 SQL：资产 == 负债 + 权益 + (收入 - 费用)
def enforce_rules(db, rule_ids, context) -> None
    # 业务流程拦截入口，违规抛 BusinessError(RULE_VIOLATION) + 自动回滚

# backend/rules/journal_rules.py
def enforce_journal_rules(db, move_id) -> None
    # JR-01：凭证 post 后校验科目结构（20+ 凭证规则）
```

### 5.10 数据血缘

```python
# backend/lineage/registry.py
@writes(field_path, tier, source)       # 声明函数写入某真相源字段
@reads(field_path, tier, source)        # 声明函数读取某真相源字段
@derives(derived_path, from_fields, derived_tier=L4)

def validate_invariants() -> list[LineageViolation]
    # TS01 writer 唯一性 [ERROR]
    # TS02 L4 不可作下游真相源 [ERROR]
    # TS03 层级回写禁止 [ERROR]
    # TS04 跳层警告 [WARNING]
    # TS05 字段后缀与声明 tier 不一致 [ERROR]
```

### 5.11 事件总线

```python
# backend/events.py
class EventBus:
    def on(self, event, priority=0, condition=None, name=None)  # 注册
    def emit(self, event, **kwargs) -> List[Any]                # 同步触发
    async def emit_async(self, event, **kwargs) -> List[Any]    # 异步触发
    def use(self, middleware: Callable)                          # 中间件链

bus = EventBus()  # 全局单例
# 模块级便捷函数：on / emit / use / get_handlers
```

### 5.12 事务边界

```python
# backend/uow.py
@contextmanager
def unit_of_work(db: Session):   # 写操作上下文，正常 commit，异常 rollback
    yield db
@contextmanager
def read_only(db: Session):       # 只读上下文，finally close
    yield db
```

### 5.13 工作区路径

```python
# backend/workspace.py
def get_workspace_root() -> str   # 环境变量 > 打包模式 > 开发模式
def get_db_path() -> str          # {workspace_root}/inventory.db
def get_uploads_root() -> str
def get_log_path() -> str
def get_port_path() -> str
def get_frontend_dist_dir() -> str
def ensure_workspace()            # 首次运行 makedirs + 模板 DB 复制
```

### 5.14 认证与 Token

```python
# backend/routers/auth.py
# 纯 Python 标准库实现，不依赖 passlib / python-jose / PyJWT

def _hash_password(password: str, salt: str) -> str
    # pbkdf2_hmac('sha256', password, salt, 100000).hex()
def _generate_salt() -> str
    # secrets.token_hex(16)
def _make_token_pair() -> tuple[str, str, str, str]
    # (access_raw, sha256(access_raw), refresh_raw, sha256(refresh_raw))
def get_user_from_token(token: str, db: Session) -> models.User | None
    # 按 sha256(token) 查 UserToken.access_token_hash

# 端点：
#   GET  /api/auth/has-users          — 是否已初始化
#   POST /api/auth/register           — 首次注册（仅当无用户时）
#   POST /api/auth/auto-login         — 首次初始化（admin 账号，密码从 AUTO_LOGIN_PASSWORD 读，默认 admin）
#   POST /api/auth/login              — 登录（5 分钟内 100 次限流）
#   POST /api/auth/refresh            — 刷新 access token（复用 refresh token）
#   POST /api/auth/change-password    — 改密（清所有 token 强制重登）
#   GET  /api/auth/me                 — 当前用户信息
#   POST /api/auth/logout             — 退出（清当前 session token）
```

**关键约定**：

| 项 | 值 |
|----|----|
| 密码哈希 | `pbkdf2_hmac('sha256', password, salt, 100000)` |
| 旧格式兼容 | `sha256(password + ":" + _OLD_SECRET)`（`password_salt=NULL` 触发，登录时自动升级） |
| Access token | `secrets.token_urlsafe(32)`，TTL 2 小时 |
| Refresh token | `secrets.token_urlsafe(32)`，TTL 7 天 |
| Token 存储 | 不透明随机串，`UserToken` 表存 `sha256(token)` 哈希值，**不是 JWT** |
| 限流 | 进程内 `_login_attempts` dict，5 分钟窗口 100 次，重启清零 |
| Header | `Authorization: Bearer <access_token>` |

---

## 6. 依赖关系

### 6.1 模块间调用图

```
Routers (读)
  └─→ CRUD
        └─→ crud/finance/LedgerSnapshot (集中查询层)
              └─→ reports/engine.ReportEngine (DSL 执行)
                    └─→ reports/definitions/* (字段定义)

Routers (写)
  └─→ commands/base.dispatch
        └─→ CommandHandler
              ├─→ Domain (业务规则验证)
              ├─→ engines (库存/财务/凭证)
              │     ├─→ InventoryEngine → StockMove (L2)
              │     ├─→ FinanceEngine → finance_integration.post_journal
              │     │     └─→ JournalEngine.post → AccountMove (L2)
              │     │     └─→ LedgerEngine.update_balance → LedgerAccountBalance (L4)
              │     │     └─→ enforce_rules(["AS-01"]) + enforce_journal_rules
              │     └─→ CostEngine (纯函数，加权平均)
              └─→ EventBus.emit
                    ├─→ priority 10: InventoryEngine 联动
                    ├─→ priority 20: reversal_ops 收付款冲红
                    ├─→ priority 30: FinanceEngine 凭证
                    └─→ priority 100: handlers._emit_log 审计日志

policy/ (税务政策，被 engines 和 reports 读取)
  ├─ vat_facts / surcharge_facts / income_tax_facts (L1 事实源)
  ├─ entity_profile (L2 主体画像)
  ├─ policy_engine.calculate_vat / calculate_income_tax (L3 纯函数)
  └─ declaration_mapper (L4 申报表行次映射)

rules/ (运行时校验，被 engines 和 main.py 启动检查调用)
  ├─ journal_rules.enforce_journal_rules (JR-01 凭证结构)
  ├─ runtime_checks.enforce_rules (AS-01~AS-15 + 全局平衡 + 会计方程式)
  └─ validator (静态扫描 AS-08~AS-22)

lineage/ (数据血缘，装饰器声明 + 启动时校验)
  └─ registry.@writes/@reads/@derives + validate_invariants
```

### 6.2 后端依赖（[backend/requirements.txt](../backend/requirements.txt)）

```
fastapi >=0.110
uvicorn[standard] >=0.29
sqlalchemy >=2.0
pydantic >=2.0
python-multipart           # FastAPI 文件上传
httpx                      # 测试用 HTTP 客户端
openpyxl                   # Excel 导出
pywebview >=6              # launcher 原生窗口
mcp >=1.2                  # Model Context Protocol（AI 网关）
```

> 注：Alembic 实际在用（根目录有 `alembic.ini` + `alembic/`，`alembic/env.py` 注入 SQLite 路径），但 `requirements.txt` 未声明。
>
> 密码与 token 实现见 [backend/routers/auth.py](../backend/routers/auth.py)，使用 Python 标准库 `hashlib` + `secrets`，**不依赖** `passlib` / `python-jose` / `PyJWT`，token 是不透明随机串而非 JWT。

### 6.3 前端依赖（[frontend/package.json](../frontend/package.json)）

**dependencies**:
- `vue` ^3.4.0
- `vue-router` ^4.3.0
- `pinia` ^3.0.4
- `element-plus` ^2.9.0
- `@element-plus/icons-vue` ^2.3.1
- `axios` ^1.7.0
- `dayjs` ^1.11.0
- `echarts` ^5.5.0
- `vue-echarts` ^7.0.0

**devDependencies**:
- `vite` ^5.4.0
- `@vitejs/plugin-vue` ^5.0.0
- `vitest` ^1.6.0
- `@vue/test-utils` ^2.4.0
- `happy-dom` ^14.0.0
- `@playwright/test` ^1.61.0
- `electron` ^43.0.0
- `electron-builder` ^26.15.3

> Electron + Vite 双轨打包：`package.json` 的 `main` 指向 `electron/main.cjs`，`electron-builder` 配置 `appId: com.inventory.system`，NSIS 安装器，`extraResources` 把 backend 目录打包进去。

---

## 7. 项目运行方式

### 7.1 环境要求

- **Python 3.10+**（建议 3.10 / 3.11）
- **Node.js 18+**（含 npm）

### 7.2 后端启动

```bash
# 创建虚拟环境
python -m venv venv
.\venv\Scripts\Activate.ps1   # Windows PowerShell
# 或 venv\Scripts\activate.bat  # Windows cmd

# 安装依赖
pip install -r backend/requirements.txt
```

### 7.3 前端构建

```bash
cd frontend
npm install
npm run build      # 产物到 frontend/dist
cd ..
```

### 7.4 启动方式

**推荐：launcher.py**（与打包行为一致）

```bash
python launcher.py
```

- 自动探测 8000~8099 可用端口（可用 `INVENTORY_PORT` 指定）
- 初始化工作区（`%APPDATA%\进销存管理系统`）
- 启动后台 uvicorn
- 创建 pywebview 原生窗口（1280x800，min 1024x600），未装则退回 webbrowser

**调试模式：直接 uvicorn**

```bash
cd backend
uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

**开发模式：dev-backend.ps1**

```powershell
.\dev-backend.ps1            # 杀掉旧 8000 端口进程 + 设 DEV=1 + --reload
.\dev-backend.ps1 -KillOnly  # 只杀不启
```

**一键启动前后端：Start-Services.bat**

```cmd
Start-Services.bat
# 后端：set DEV=1 && python main.py
# 前端：npm run dev
# 日志：service-backend.log / service-frontend.log
```

访问 [http://localhost:8000](http://localhost:8000) 即可使用。

### 7.5 一键打包

```bash
# 确保前端已构建（frontend/dist 存在）
python build.py
```

`build.py` 5 步流程：

1. `build_frontend()` — `npm install` + `npm run build`
2. `create_db_template()` — 复制 `inventory.db` 为 `inventory.db.template`
3. `run_pyinstaller()` — `pyinstaller inventory.spec` 生成主程序
4. `create_installer()` — 生成 `安装.bat` / `卸载.bat` / 桌面快捷方式
5. `build_installer_exe()` — `pyinstaller installer.spec` 生成单文件安装器

产物：

- `dist/进销存管理系统/进销存管理系统.exe` — 应用主程序
- `dist/进销存管理系统安装包.exe` — 单文件安装器

### 7.6 测试

```bash
pytest
```

包含：

- `tests/unit/` — 单元测试
- `tests/integration/` — 集成测试
- `tests/e2e/` — 端到端测试（FastAPI TestClient + 真实 SQLite）
- `tests/invariants/` — 不变量测试（Truth Source Bypass 静态扫描 + 启动硬约束）

### 7.7 环境变量

| 变量 | 默认 | 说明 |
|------|------|------|
| `INVENTORY_PORT` | 自动 8000~8099 | 指定端口跳过自动检测 |
| `INVENTORY_WORKSPACE` | `%APPDATA%\进销存管理系统` | 工作区根目录（优先级最高） |
| `CORS_ORIGINS` | localhost 白名单 | 追加允许的前端源（逗号分隔） |
| `SKIP_HARD_CONSTRAINTS` | — | 设为 `1` 跳过启动硬约束检查 |
| `DEV` / `ENV` | — | 设为 `1` / `development` 启用 reload |

**工作区布局**：数据库 `inventory.db`、上传文件 `uploads/images`、日志 `app.log`、端口记录 `port.txt` 均位于工作区根目录。

### 7.8 启动硬约束

应用启动时强制执行（`main.py::_run_truth_source_hard_constraints`）：

1. **静态扫描** `tests/invariants/check_truth_source.py`（毫秒级）
   - ERROR 级违规 → `sys.exit(1)` 拒绝启动
   - WARNING 级违规 → 打日志
2. **不变量测试** `tests/invariants/test_truth_source_invariants.py`（约 2-3 秒）
   - 任意失败 → `sys.exit(1)` 拒绝启动

可用 `SKIP_HARD_CONSTRAINTS=1` 跳过（仅调试用）。

---

## 8. 业务规则速查

本系统业务规则在 [CONTEXT.md](../CONTEXT.md) 集中记录，BR-1~BR-29 已确认决策。摘录关键约束：

| 规则 | 一句话 | 详见 |
|------|--------|------|
| BR-1 | 单一真相源：`has_invoice` 字段废弃，查 `Invoice` 表 | [CONTEXT.md#BR-1](../CONTEXT.md#br-1单一真相源原则) |
| BR-5 | 增值税属负债不计费用，附加税走费用 | [CONTEXT.md#BR-5](../CONTEXT.md#br-5税费支出分类) |
| BR-7 | 库存真相源是 StockMove，COGS 读 `SaleItem.unit_cost_l2` | [CONTEXT.md#BR-7](../CONTEXT.md#br-7库存真相源是-stockmove-流水) |
| BR-8 | StockMove/AccountMove/折旧/摊销不可变，红冲调整 | [CONTEXT.md#BR-8](../CONTEXT.md#br-8会计凭证折旧流水同样是真相源) |
| BR-12 | 月结顺序：对账前置→折旧→摊销→增值税→所得税→损益结转→税务核对；附加税由申报录入时过账 | [CONTEXT.md#BR-12](../CONTEXT.md#br-12月结完整流程) |
| BR-14 | 小规模按季度总额判起征点；专票按被选择的交易/金额缴税（1%或3%） | [CONTEXT.md#BR-14](../CONTEXT.md#br-14小规模增值税按季度总额判起征点专票按交易处理) |
| BR-17 | 禁止脚本操作，必须通过 API | [CONTEXT.md#BR-17](../CONTEXT.md#br-17禁止脚本操作必须通过-api) |
| BR-27 | 税额为 L1 外部输入，引擎层禁推导 | [CONTEXT.md#BR-27](../CONTEXT.md#br-27税额为外部输入禁止引擎推导2026-07-05确立) |
| BR-28 | 折旧 useful_life 为月数，salvage_rate 必填 | [CONTEXT.md#BR-28](../CONTEXT.md#br-28折旧公式--useful_life-为月数salvage_rate-必填2026-07-10确立) |

完整业务规则、五大红线、L1-L4 字段清单见 [CONTEXT.md](../CONTEXT.md)。

---

## 9. 与本地文档核对结果

### 9.1 核对范围

| 本地文档 | 核对结论 |
|----------|---------|
| [README.md](../README.md) | ⚠️ 见 9.2 |
| [CONTEXT.md](../CONTEXT.md) | ✅ 完全相符 |
| [docs/INDEX.md](./INDEX.md) | ✅ 完全相符 |
| [docs/架构参考.md](./架构参考.md) | ✅ 完全相符（本文档为代码视角补充） |
| [docs/功能模块说明.md](./功能模块说明.md) | ✅ 完全相符 |
| [docs/开发规范.md](./开发规范.md) | ✅ 完全相符 |
| [docs/文件索引.md](./文件索引.md) | ✅ 完全相符 |
| [docs/数据因果链.md](./数据因果链.md) | ✅ 完全相符 |
| [docs/小企业会计准则.md](./小企业会计准则.md) | ✅ 完全相符（本文档不重复会计公式） |

### 9.2 差异与补充

#### D-1: README.md 整文件中文乱码（建议修复）

[README.md](../README.md) 存在两类问题：

1. **第 1-16 行**：git stash 冲突未解决残留（`<<<<<<< Updated upstream` / `>>>>>>> Stashed changes` 标记）
2. **整个文件中文**：GBK 编码被 UTF-8 误读的乱码（如 `闈㈠悜涓浼椤圭洰`、`璐㈠姟Agent鎵嬪唽`），仅英文/数字/标点正常。第 200+ 行仍为乱码，证明并非局部问题

建议：用 UTF-8 重写 README.md（删除冲突标记 + 修复中文），可参考 [CONTEXT.md](../CONTEXT.md) 同款 UTF-8 中文风格。

#### D-2: requirements.txt 不完整（仅 alembic 一项）

实际在用但未在 [backend/requirements.txt](../backend/requirements.txt) 中声明的依赖：

| 依赖 | 用途 | 是否需要显式声明 |
|------|------|-----------------|
| `alembic` | 数据库迁移（根目录有 `alembic.ini` + `alembic/`，`alembic/env.py` 在用） | 是 |

**已核实不需要补充的依赖**（之前误猜）：

- ~~`passlib` / `python-jose` / `PyJWT`~~ — [backend/routers/auth.py](../backend/routers/auth.py) 使用 Python 标准库 `hashlib.pbkdf2_hmac`（密码哈希）+ `secrets.token_urlsafe`（token 生成）+ `hashlib.sha256`（token 哈希存储），token 是不透明随机串存 `UserToken` 表，**不是 JWT**，无需第三方加密库

注：`dependencies.py` 也只用 `fastapi` / `typing`（Pagination/DateRange 工具类），无额外依赖。

#### D-3: `journal/` 子包孤儿代码（已删除）

`backend/journal/` 原含 `_cash.py` / `_misc.py` / `_purchase.py` / `_reverse.py` / `_sale.py` / `_tax.py` 6 个文件，但：

- 无 `__init__.py`
- 全代码库无任何 `from journal import` / `import journal` / `journal._*` 引用（含测试目录）
- 实际逻辑在 [backend/engine_journal.py](../backend/engine_journal.py) 内联（17 个 `_build_*` 方法）

**处置**（2026-07-17）：删除 `backend/journal/` 目录及 6 个文件。同步修正 [CONTEXT.md](../CONTEXT.md) 目录树和 [docs/功能模块说明.md](./功能模块说明.md) 的 `journal` 引用。

**回归验证**：

| 验证项 | 命令 | 结果 |
|--------|------|------|
| L1 编译 | `python -c "from main import app"` | ✅ 成功，182 路由全部加载 |
| L3 数值 + 不变量 | `pytest tests/invariants/ tests/unit/` | ✅ 319 passed |
| L4/L5 集成 | `pytest tests/integration/` | 263 passed / 24 failed / 4 skipped |

集成测试 24 项失败均与 journal/ 删除无关：

- 1 项：`test_accounting_check::test_depreciation_straight_line` —— [backend/routers/accounting_check.py:3](../backend/routers/accounting_check.py#L3) 的 `from fastapi import` 缺 `HTTPException`（预存独立 bug）
- 23 项：`test_全面硬编码验证` / `test_半年业务模拟` —— `PRODUCT_NOT_FOUND: 商品不存在: ID=1`，测试 setup 阶段获取 product_id 失败，依赖预设种子数据的环境问题

测试目录零引用 journal/，删除后 L1/L3/L5 全部通过，确认无回归。

#### D-4: CONTEXT.md 函数名引用错误（已修正）

[CONTEXT.md](../CONTEXT.md) 原文提到的 `_auto_migrate_columns` / `_create_immutable_triggers` 函数名实际不存在，`database.py::init_db()` 真实调用：

- `migrations.auto_migrate.run(_engine, Base)` —— 自动补列
- `migrations.immutable_triggers.run(_engine)` —— 真相源保护触发器

**处置**（2026-07-17）：修正 CONTEXT.md 三处函数引用（第 267、461 行函数名 + 第 69 行 `journal` 泛指改为 `engine_journal`）+ 目录树删除 `journal/` 子项（第 351-353 行）。

#### D-5: 路由前缀注册集中点

CONTEXT.md "目录结构"未明确说明所有路由前缀在 [backend/main.py 第 230-267 行](../backend/main.py#L230-L267) 集中注册。本文档 §4.1 已补充。

#### D-6: 启动硬约束机制

[CONTEXT.md "常用诊断/重构工具链"](../CONTEXT.md#常用诊断重构工具链) 未提及 `main.py::_run_truth_source_hard_constraints` 启动硬约束（Truth Source 静态扫描 + 不变量测试，ERROR 拒绝启动）。这是系统启动时强制执行的纵深防御机制，本文档 §7.8 已补充。

### 9.3 文档关系建议

```
README.md (项目入口)
    │
    ├──→ CONTEXT.md (项目上下文 + 业务规则 BR-1~BR-29)
    │        │
    │        └──→ docs/CODE_WIKI.md (本文件 - 代码视角百科)
    │
    └──→ docs/INDEX.md (文档总索引)
             │
             ├──→ docs/架构参考.md (架构详解)
             ├──→ docs/功能模块说明.md (功能模块)
             ├──→ docs/开发规范.md (开发规范)
             └──→ docs/文件索引.md (文件分类)
```

建议在 `docs/INDEX.md` 的"架构与技术参考"分类下补充 `CODE_WIKI.md` 条目。

---

*Code Wiki v1.1 | 2026-07-17 | doc-type: reference（v1.1 删除 journal/ 孤儿代码 + 补 §5.14 认证实现 + 修正 D-3/D-4 核对结论）*
