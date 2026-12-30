---
doc-type: reference
---

# Code Wiki — 进销存管理系统

> 本文档是面向开发者/架构师的代码百科：项目整体架构、模块职责、关键类与函数、依赖关系、运行方式。
>
> 维护原则：本文档随代码变更同步更新；与 CONTEXT.md 业务规则不重复，仅给链接。
> **职责范围**：代码结构的唯一权威——模块职责、关键类与函数、依赖关系、目录结构、启动硬约束（§7.2）。
> **边界**：业务规则（BR）看 [CONTEXT.md](../../CONTEXT.md)，只链接不复述；技术栈看 [CONTEXT.md 技术栈](../../CONTEXT.md#技术栈)；运行命令/安装/打包/环境变量看 [README.md](../../README.md)；测试标准看 [测试规范.md](../规范/测试规范.md)；文件位置看 [文件索引.md](文件索引.md)；代码变更后同步更新本文。
>
> 最后更新：2026-10-28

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

---

## 1. 项目概览

### 定位

面向中国中小企业的全栈业务管理平台，覆盖 库存 / 采购销售 / 财务税务报表 / 个人垫付 一站式记账场景。本地单机部署，不面向公网（DS-1）。

### 技术栈

技术栈唯一权威在 [CONTEXT.md 技术栈](../../CONTEXT.md#技术栈)（前端 / 桌面壳 / 后端 / ORM / 数据库 / 迁移 / AI 网关及各版本号）。本文只保留代码级依赖细节：后端依赖清单见 [§6.2](#62-后端依赖backendrequirementstxt)，前端依赖清单见 [§6.3](#63-前端依赖frontendpackagejson)。

### 核心特性

- **多账本隔离**：HTTP Header `X-Account-ID` / `X-Ledger-UID` 核对账本及不可变代际
- **命令模式写操作**：所有写操作经 `commands/base.dispatch` 统一入口
- **事件总线解耦**：`OrderLifecycle` 只做 entity CRUD，库存/财务/收付款联动经 EventBus 触发
- **数据分级 L1-L4**：字段后缀强制标注来源层级，禁止 L4 缓存作下游真相源
- **金额精度**：`Decimal` + `round(2)`，`Money` 值对象封装运算
- **价税分离**：`utils/price.py` 提供 `split`/`combine`/`quantize` 统一计算
- **危险操作拦截**：`readonly_middleware` 403 拦历史数据改删；不可逆操作由命令层确认闸（`commands/confirmation.py`，dispatch 落待确认记录，带 `confirm_token` 重试）拦截
- **真相源不可变**：5 张流水表（StockMove / AccountMove / 折旧/摊销/银行流水）双层防护（ORM `before_update` + SQLite `BEFORE UPDATE` 触发器）
- **声明式报表 DSL**：BS / IS / CashFlow 三张报表通过 `Field` + `Source` 配置化生成，与独立 SQL 路径双路对账
- **启动硬约束**：应用启动跑 Truth Source 静态扫描 + 不变量测试，ERROR 级违规拒绝启动

---

## 2. 目录结构总览

仓库顶层按 `backend/`（FastAPI：routers → commands → crud / engine）、`frontend/`（Vue 3 + Element Plus，构建产物 `frontend/dist`）、`tests/`、`mcp_server/`、`scripts/` 等职责分目录。完整目录树、逐文件职责与新增文件落点见 [文件索引.md](文件索引.md)。

---

## 3. 整体架构

### 3.1 分层架构

```
┌─────────────────────────────────────────────────────────────────┐
│  Frontend (Vue 3 + Element Plus)                                │
│  └─ Axios → HTTP Header: X-Account-ID + X-Ledger-UID / X-Operator │
└─────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────┐
│  Middleware Stack (从外到内)                                      │
│  InstanceBindingMiddleware → AuthGuardMiddleware                 │
│  → AIGatewayMiddleware → WritePermissionMiddleware               │
│  → ReadonlyMiddleware → ConfirmMiddleware → CORS                 │
└─────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────┐
│  Routers (53) — 读→CRUD，写→Commands                             │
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
│  SQLite (WAL) — 5 个不可变触发器；表结构见 backend/models*.py   │
└─────────────────────────────────────────────────────────────────┘
```

### 3.2 数据分级 L1-L4

字段清单、四层定义与四条铁律只维护一处：[CONTEXT.md 数据层级](../../CONTEXT.md#数据层级-l1l4)。

校验实现在 [backend/lineage/registry.py](../../backend/lineage/registry.py)：`@writes`/`@reads`/`@derives` 装饰器 + `validate_invariants()`。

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
| `InstanceBindingMiddleware` | ASGI 入口（最外层） | 拒绝缺少实例身份或目标错配的请求 |
| `AuthGuardMiddleware` | ASGI 入口 | 认证边界（Bearer 令牌解析与拒绝审计） |
| `AIGatewayMiddleware` | ASGI 入口 | 写请求硬拦截：仅放行 `X-Operator: user`；无头或其他值（含 `ai`）一律 403 并指路 MCP |
| `WritePermissionMiddleware` | ASGI 入口 | 给放行的写请求设 `SecureSession` 写权限上下文 |
| `ReadonlyMiddleware` | `dispatch` 阶段 | 拦截 DELETE/PUT 历史数据（发票/资产/费用/销售/采购/期初等 8 个端点） |
| `ConfirmMiddleware` | ASGI 入口（最内层） | 仅匹配 `X-Operator: ai` 的危险路径并返回 202 + confirm_token（5 分钟 TTL）；AI HTTP 写已关闭，经 HTTP 先被 AIGateway 403；现行确认闸在命令层 `commands/confirmation.py` |

---

## 4. 主要模块职责

### 4.1 后端模块

#### `routers/` — API 路由层（53 文件）

读操作直接调 CRUD，写操作通过 Commands。前缀在 [main.py](../../backend/main.py#L230-L267) 集中注册。代表端点：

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
| `accounting_check.py` | `/api/accounting` | 会计准则约束检查（depreciation / amortization / vat / income-tax 等） |
| `ai_capabilities.py` | `/api/_ai` | `GET /capabilities` 下线说明（`status: retired`，指向 MCP `tools/list`） |

#### `commands/` — 命令模式写操作

入口：`commands/base.py`

写命令的门卫顺序固定在 `dispatch` 一处：**查声明 → 开事务 → 重试判定 → 月结闸门 →
跑校验 → 执行业务 → 写审计 → 提交**。命令通过 `ClassVar contract` 交声明单
（`commands/contract.py` 的 `CommandContract`）：有序校验步骤、幂等键与重放钩子、
审计回调。注册期双向校验（声明键必须有钩子、有钩子必须声明键、键路径必须是命令字段、
新命令不得靠豁免理由跳过声明）；未迁移的存量命令登记在
`commands/contract_baseline.py`，三张清单只减不增。

| 子模块 | 核心 Handler |
|--------|--------------|
| `base.py` | `Command`/`CommandHandler` 基类、`dispatch`/`dispatch_safe`/`register`（含门卫顺序） |
| `contract.py` | `CommandContract`/`ValidationCheck`/`IdempotencyDecl`/`AuditRecord`、注册期与派发期校验、唯一 `log_op` 审计 sink |
| `contract_baseline.py` | 存量命令的迁移台账（未声明 / 校验在 handler / 审计在 handler），只能减 |
| `idempotency.py` | 幂等机械件：键归一化、显式键前缀、内容指纹、键家族加代、冲红感知解析 |
| `orders/_order.py` | `CreateOrder`/`CancelOrder`/`ReturnOrder`/`DeleteOrder`/`UpdateOrderItems`/`UpdateOrderFields`/`RestoreOrder` |
| `orders/_invoice.py` | `CreateInvoice`/`UpdateInvoice`/`CertifyInvoice`/`CreateInvoiceWithFixedAsset`/`ReverseInvoice`/`UpdateAssetWithInvoice` |
| `orders/_invoice_lines.py` | 发票行合法性唯一实现：`reject_duplicate_products`/`reject_duplicate_original_lines`/`reject_invalid_invoice_lines` |
| `orders/_lifecycle.py` | `OrderLifecycle` 静态方法集（订单创建/取消/删除编排） |
| `orders/_cascade.py` | `resolve_reversal` 策略注册表（sale_order/purchase_order/fixed_asset/expense） |
| `orders/_intake.py` | `OrderIntake` + `SaleIntakeAdapter`/`PurchaseIntakeAdapter`（共享订单创建流程） |
| `orders/_event_handlers.py` | 库存/财务/收付款 EventBus 处理器（priority 10/20/30） |
| `cash_commands.py` | `CreateExpenseHandler`/`ReverseExpenseHandler`/`CreatePaymentHandler`/`ReversePaymentHandler`/`CreateReceiptHandler`/`ReverseReceiptHandler` |
| `personal_commands.py` | `CreatePersonalTransaction`/`UpdatePersonalTransaction`/`DeletePersonalTransaction`（审计走声明单回调，Handler 不直写 `log_op`） |
| `tax_declaration_commands.py` | `DeclareVATHandler`/`DeclareSurchargeHandler` |
| `month_end.py` | `MonthEndCloseHandler` |
| `reversal_ops.py` | 工具函数（无 Handler）：`reverse_single_receipt`/`reverse_single_payment`/`reverse_receipts`/`reverse_payments`/`reverse_bank_transaction` |
| 其他 | `account_commands`/`bank_commands`/`bank_reconcile`/`finance_commands`/`fixed_asset_commands`/`partner_commands`/`personal_advance_commands`/`product_commands` |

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

这 14 个 `engine_*.py` 与 `accounting_engine.py`、`cost_engine.py` 同放在 `backend/` 顶层：执行栈在 `.importlinter` 里同层登记（平铺名 `engine_*` 与 `backend.engine_*` 双节点），引擎群清单以 `backend/lineage/registry.py` 的 `SCOPES` 与 `backend/truth_source_scanner.py`（扫 `commands/` 与 `engine_*.py`）为权威；迁移进子包需同步改这三处，故保持顶层平铺（详见 [架构参考.md](架构参考.md#分层架构)）。

| 文件 | 核心类 | 入口方法 |
|------|--------|----------|
| `accounting_engine.py` | `AccountingEngine`（纯计算，无 DB） | `calculate_invoice_amounts` / `calculate_return_amounts` / `calculate_depreciation_*` / `calculate_intangible_amortization`（增值税/所得税政策计算在 `policy/policy_engine.py`） |
| `cost_engine.py` | 纯函数 | `weighted_average(total_qty, total_value)` / `straight_line_depreciation(original, useful_life, salvage_rate)` |
| `engine_inventory.py` | `InventoryEngine` | `inbound` / `outbound`（返回 unit_cost）/ `force_outbound` / `force_inbound` / `reverse` |
| `engine_finance.py` | `FinanceEngine` | `record_purchase` / `record_sale` / `reverse_purchase` / `reverse_sale`；身份策略走 `policy.entity_profile.vat_deduction_enabled`，税率 `_vat_rate(taxpayer_type)` |
| `engine_journal.py` | `JournalEngine` | `post(ledger_id, move_type, source) -> AccountMove`（19 个 `_build_*` 方法） |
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
| `dsl.py` | 类型定义：`Formula`（公式类型）/ `Bucket`（凭证过滤桶）/ `Part`/`Source`/`Field`/`Check`；工厂函数 `LEDGER_BALANCE`/`LEDGER_COMPOSITE`/`SUM_FIELDS`/`INVOICE_TAX_NET`/`TAX_BASE_PROFIT` 等 |
| `engine.py` | `ReportEngine.execute(fields, snapshot, trace, source_mode)` 拓扑排序解析字段 |
| `reconcile.py` | `ReportReconciliation.reconcile` 双路径对账（独立 SQL vs 引擎值，0.02 容差） |
| `definitions/balance_sheet.py` | `BALANCE_SHEET: List[Field]` + `BALANCE_CHECKS`（含 `资产 == 负债 + 权益`） |
| `definitions/income_statement.py` | `INCOME_STATEMENT: List[Field]`，汇总字段强制 `SUM_FIELDS` |
| `definitions/cash_flow.py` | `CASH_FLOW: List[Field]`，全部用 `SUM_CLASSIFIED` 按 cf_code 取数 |

#### `services/` — 报表解释与填报契约

| 文件 | 职责 |
|------|------|
| `services/report_contract.py` | #38 警告/来源/基准决定/说明草稿四表的唯一服务：fingerprint 去重、TodoDecision 决定、分类确认、锚点绑定、target-only 草稿定位校验。 |
| `services/report_trace.py` | `ReportTraceService.trace` 数字下钻：金额取报表快照，组成项、行级来源链接、来源摘要、税种规则编号和期末/本期变化解释回查总账；历史报表原件按 external/saved/current 三列对照，不复制规则正文、不改账。 |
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

`registry.py` 提供 `@writes` / `@reads` / `@derives` 三个装饰器，`validate_invariants()` 实现 TS01~TS07 七条判据；`loader.py` 持有「谁接入了血缘」的唯一清单 `DECLARATION_MODULES` 并负责 `load_declarations()`（#204 前这张清单手抄在扫描脚本、可视化脚本与一份用例里，三处互不一致）。

- **声明只有列引用一种写法**：`@writes(StockMove.unit_cost_l2)`，层级取字段名后缀、来源取列元数据 `info["source"]`，参数里没有手写的 tier/source。旧字符串写法 `@writes("StockMove.unit_cost_l2", tier=TIER_L2, source="engine")` 已在 #207 从接口删除：首参是字符串或还带 tier/source 都抛 `LineageDeclarationError`，`tests/invariants/test_lineage_column_ref.py` 的 `Test结构锁` 扫全仓 AST 断言它不回流。
- **存在性校验在 import 期**：装饰器求值时对照 SQLAlchemy 映射，对不上真实列就抛 `LineageDeclarationError`，即导入该模块就失败（桌面打包版也因此起不来，是已确认接受的失效方式）。删列或改名会让声明模块导入失败，扫描器记 TS00；`@derives` 的 `from_fields` 走同一套校验。
- **层级唯一真相 = 字段名后缀 `_l1~_l4`**：列元数据里的 `info["tier"]` 副本已删除，任何列再带上它就是 TS06；列注释的 `[L?-...]` 前缀必须与后缀一致，冲突是 TS07。进入血缘的列必须有该前缀（缺则装饰期报错）。

#### `middleware/`

| 文件 | 中间件 | 拦截 |
|------|--------|------|
| `readonly_middleware.py` | `ReadonlyMiddleware` | 8 个 DELETE 端点 + 1 个 PUT/DELETE（期初余额） |
| `confirm_middleware.py` | `ConfirmMiddleware` | 仅 `X-Operator: ai`：DELETE 一律 + PUT 含 `/cancel`/`/void`/`/confirm` + POST 含 `/reverse`/`/cancel`/`/dispose`/`/return`，返回 202 + 5 分钟 token（AI HTTP 写已关闭，经 HTTP 先被 AIGateway 403；现行确认闸在 `commands/confirmation.py`） |
| `write_permission.py` | `WritePermissionMiddleware` | 给放行的写请求设 contextvar 写权限令牌 |
| `auth_guard.py` | `AuthGuardMiddleware` | 认证边界：从 Bearer 令牌解析用户，缺省开启 |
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
| `schemas/` | Pydantic 模式（34 文件，270+ 类，Base/Create/Update/Out 命名约定 + `validation_alias` 映射 `_l1`~`_l4` 后缀） |

### 4.2 前端模块

| 目录 | 代表文件 |
|------|----------|
| `views/` | `Dashboard.vue` / `AccountingBooks.vue` / `AccountingGuide.vue` / `BankReconcile.vue` / `CashFlow.vue` / `Expenses.vue` / `FinancialOverview.vue` / `FixedAssets.vue` / `Invoices.vue` 等 43 个 |
| `components/` | `BalanceSheet.vue` / `IncomeStatement.vue` / `AccountingTip.vue` / `FilterBar.vue` / `FormField.vue` / `ImageUpload.vue` + `invoices/` 等子目录共 59 个 |
| `composables/` | `useAccountAwareData.js` / `useDashboardData.js` / `useList.js` / `useOrderForm.js` / `useOrderList.js` / `usePagination.js` 等 15 个 |
| `stores/` | `account.js`（当前账本）/ `auth.js`（认证）/ `enums.js`（枚举缓存） |
| `api/` | `invoices.js` / `orders.js` / `partners.js` / `bankReconcile.js` / `taxDeclaration.js` 等 32 个 |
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
| `models.py` | 48 | 用户/账本/期初/资产/商品/伙伴/采购/销售/库存/日志/个人/发票/费用/银行/收付款 |
| `models_finance.py` | 21 | 账簿核心/会计凭证/期间序号/退货/坏账暂估/税务申报 |
| `models_bank.py` | 4 | 银行对账（对账单/明细行/对账会话/匹配项） |
| `models_facts.py` | 1 | 业务事实记录（`business_fact_records`） |
| `models_knowledge.py` | 4 | 知识规则/来源/关联/缺口 |
| `models_reporting.py` | 8 | 报表版本/证据/回执声明/警告/来源链接/基线决定/解释草稿 |
| `models_tax_evidence.py` | 1 | 历史税务证据（`historical_tax_evidence`） |
| `models_todos.py` | 1 | 待办决定（`todo_decisions`） |

---

## 5. 关键类与函数说明

### 5.1 命令模式核心

```python
# backend/commands/base.py
@dataclass
class Command(ABC):
    account_id: int
    operator: str = "user"
    business_date_field: ClassVar[Any]   # 点号路径 / callable / NO_BUSINESS_DATE（必答项）
    contract: ClassVar[CommandContract]  # 写命令声明单：校验步骤 / 幂等键 / 审计回调

class CommandHandler(ABC):
    @abstractmethod
    def handle(self, cmd: Command, db: Any) -> Any: ...

def register(cmd_type: Type[Command]) -> decorator  # 注册 + 注册期契约校验
def dispatch(cmd: Command, db: Any) -> Any          # 门卫顺序执行（见下）
def dispatch_safe(cmd, db, error_msg="") -> Any     # ValueError → BusinessError 转换
```

`dispatch` 的固定顺序：**查声明 → 开事务 → 重试判定 → 月结闸门 → 跑校验 →
执行业务 → 写审计 → 提交**。重放早于闸门与校验（重试一笔已成功的写入不该因后来月结
或入参校验变化被拒）；审计在业务 flush 之后、commit 之前同事务落库，审计写失败整体回滚。

```python
# backend/commands/contract.py
@dataclass(frozen=True)
class ValidationCheck:   # name（失败环节定位名）+ run(cmd, db)
@dataclass(frozen=True)
class IdempotencyDecl:   # key（点号路径或 (cmd, db) 回调）+ source（键从哪来）
@dataclass(frozen=True)
class AuditRecord:       # operation / entity_type / entity_id / detail / business_source
@dataclass(frozen=True)
class CommandContract:   # validation + idempotency + audit（不适用时写 waiver 并说明理由）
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
    def _account_config(self, business_date)                    # 按业务日期解析身份
    @staticmethod
    def _vat_rate(taxpayer_type: str) -> Decimal                # 默认增值税率
# 下单前抵扣资格：policy.entity_profile.vat_deduction_enabled(account)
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
                               accumulated: Decimal,
                               salvage_rate: Decimal) -> Decimal
# 注：useful_life 为月数（BR-28），salvage_rate 必填（漏传会按无残值全额折旧）
```

- 移动加权平均：`avg_cost = total_value / total_qty`，默认 6 位精度；`total_qty <= 0` 时返回 `Decimal("0")`。入参由调用方从 `StockMove` 序列 Σ 得出，出参可对照 `Inventory` 缓存或 COGS 独立验证。追溯链：`Invoice(L1) → StockMove(L2) → CostEngine(L2) → AccountMove COGS`。
- 年限平均法月折旧额 = `原值 × (1 − 残值率) ÷ useful_life`（月数）；已满额返回 0。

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

两个跨调用方约束：

- `IncomeTaxResult.reduction_item`：减免项标签（如「小型微利企业减免（≤300万，实际税负5%）」），由 `engine_income_tax.py` 写入申报表减免税额列。
- 小规模起征点「含本数」判定统一走 `vat_facts.is_small_scale_at_or_above_threshold()`（按所属期分段），`engine_tax.py` / `policy_engine.py` / `accounting_guide/tax_modules.py` / MCP 资源都不得自行比较 `<` 或 `<=`。

### 5.8 声明式报表 DSL

```python
# backend/reports/dsl.py
class Formula(Enum):  # CUM_BALANCE / CUM_CREDIT / PERIOD_NET / COMPOSITE /
    ...               # SUM_FIELDS / INVOICE_TAX_NET / STOCK_MOVES / TAX_BASE_PROFIT ...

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
TAX_BASE_PROFIT() -> Source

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
@writes(column)          # 声明函数写入某真相源字段
@reads(column)           # 声明函数读取某真相源字段
@derives(column, from_fields=[column, ...])
#   首参与源字段都只接列引用：层级取字段名后缀、来源取 info["source"]
#   字符串路径与 tier/source 参数已在 #207 删除，传了就在 import 期抛 LineageDeclarationError
#   列是否存在、有没有 _l1~_l4 后缀、注释层级前缀都在 import 期校验

def validate_invariants() -> list[LineageViolation]
    # TS01 writer 唯一性 [ERROR]
    # TS02 L4 不可作下游计算输入 [ERROR]；出口层的展示读取放行（见下面的 SCOPES）
    # TS03 层级回写禁止 [ERROR]
    # TS04 跳层警告 [WARNING]
    # TS05 字段后缀与声明 tier 不一致 [ERROR]（列引用派生不出不一致，只剩手工构造的记录能触发）
    # TS06 列元数据里还留着层级副本 info["tier"] [ERROR]
    # TS07 列注释 [L?-] 前缀与字段名后缀冲突 [ERROR]

# 读方「作域」分层：L4 展示读取只在出口层放行
SCOPES = {"export": ("routers", "commands")}     # 「哪些模块算出口层」只这一处，判据不散写目录
def in_scope(module_name, scope_name) -> bool    # 按声明的 func_module 顶层包匹配，取不到算不在任何作域
ReadRecord.in_export_scope                       # TS02 / AS-08 / AS-10 共用这一个判定

# backend/lineage/loader.py
DECLARATION_MODULES: tuple[str, ...]   # 「谁接入了血缘」唯一清单
def load_declarations() -> list[str]   # 导入全部声明模块，返回加载失败列表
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
#   POST /api/auth/auto-login         — 首次初始化（admin 账号，口令只取 AUTO_LOGIN_PASSWORD，未配置即拒绝建号）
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

### 5.15 常用工具函数

`backend/utils/` 工厂函数：

| 函数 | 用途 |
|------|------|
| `_d(val)` / `to_decimal(val)` | 安全转换为 Decimal（None→0） |
| `parse_date(s)` | 解析 'YYYY-MM-DD' → datetime |
| `end_of_day(dt)` | 返回当日 23:59:59（截止时间查询统一入口） |
| `get_or_404(db, model, id, account_id)` | 查询实体，不存在抛 BusinessError 404 |

期间/季度/幂等哈希等日期工具统一在 `backend/utils/period.py`（`parse_period`、`period_bounds`、`quarter_bounds`、`month_start`、`next_month_start`、`quarter_start`、`next_quarter_start`、`vat_calendar_window`、`period_hash`）。

`backend/crud/base.py` 公共函数：

| 函数 | 用途 |
|------|------|
| `_generate_order_no(db, prefix, business_date=None)` | 生成订单号（CG/XS 前缀 + 日期 + 序号） |
| `_log(db, account_id, operation, entity_type, entity_id, detail="", operator="user")` | 写操作日志（只 add+flush，不 commit） |
| `get_or_create_inventory(db, account_id, product_id)` | 获取或创建库存记录 |

事务边界（`unit_of_work` / `read_only`）见 [§5.12](#512-事务边界)，事件总线（`on` / `emit` / `emit_async`）见 [§5.11](#511-事件总线)，命令分发（`register` / `dispatch`）见 [§5.1](#51-命令模式核心)；事务/事件/日期工具的规范性使用规则见 [开发规范.md 常用工具函数](../规范/开发规范.md#常用工具函数必须走统一入口)。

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

### 6.2 后端依赖（[backend/requirements.txt](../../backend/requirements.txt)）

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
> 密码与 token 实现见 [backend/routers/auth.py](../../backend/routers/auth.py)，使用 Python 标准库 `hashlib` + `secrets`，**不依赖** `passlib` / `python-jose` / `PyJWT`，token 是不透明随机串而非 JWT。

### 6.3 前端依赖（[frontend/package.json](../../frontend/package.json)）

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

环境要求、启动、打包与测试命令只维护一处：

- 安装与启动：[README.md 快速开始](../../README.md#快速开始)
- 打包与生产部署：[生产环境部署指南.md](../操作/生产环境部署指南.md)
- 测试分层与运行方式：[测试规范.md](../规范/测试规范.md)

### 7.1 环境变量

变量清单、默认值与工作区布局见 [README.md 环境变量](../../README.md#环境变量)。

### 7.2 启动硬约束

应用启动时强制执行（`main.py::_run_truth_source_hard_constraints`）：

1. **静态扫描** `backend/truth_source_scanner.py`（毫秒级）
   - ERROR 级违规 → `sys.exit(1)` 拒绝启动
   - WARNING 级违规 → 打日志
   - 扫描器在后端包内（#204 起）：桌面打包产物不收 `tests/`，留在测试层会让打包版
     加载失败、又只在后台线程里退出，表现为「启动超时」查不到原因。失败原因现在写进
     工作区 `startup_error.txt`，launcher 超时会把它并进崩溃报告。
2. **不变量测试** `tests/invariants/test_truth_source_invariants.py`（约 2-3 秒）
   - 任意失败 → `sys.exit(1)` 拒绝启动

可用 `SKIP_HARD_CONSTRAINTS=1` 跳过（仅调试用）。

---

## 8. 业务规则速查

本系统业务规则在 [CONTEXT.md](../../CONTEXT.md) 集中记录，BR-1~BR-29 已确认决策。摘录关键约束：

| 规则 | 一句话 | 详见 |
|------|--------|------|
| BR-1 | 单一真相源：是否有发票以 `Invoice` 表为准 | [CONTEXT.md#BR-1](../../CONTEXT.md#br-1单一真相源原则) |
| BR-5 | 增值税属负债不计费用，附加税走费用 | [CONTEXT.md#BR-5](../../CONTEXT.md#br-5税费支出分类) |
| BR-7 | 库存真相源是 StockMove，COGS 读 `SaleItem.unit_cost_l2` | [CONTEXT.md#BR-7](../../CONTEXT.md#br-7库存真相源是-stockmove-流水) |
| BR-8 | StockMove/AccountMove/折旧/摊销不可变，红冲调整 | [CONTEXT.md#BR-8](../../CONTEXT.md#br-8会计凭证折旧流水同样是真相源) |
| BR-12 | 月结顺序：对账前置→折旧→摊销→增值税→所得税→损益结转→税务核对；附加税由申报录入时过账 | [CONTEXT.md#BR-12](../../CONTEXT.md#br-12-月结完整流程) |
| BR-14 | 小规模按季度总额判起征点；专票按被选择的交易/金额缴税（1%或3%） | [CONTEXT.md#BR-14](../../CONTEXT.md#br-14-小规模增值税按季度总额判起征点专票按交易处理) |
| BR-17 | 禁止脚本操作，必须通过 API | [CONTEXT.md#BR-17](../../CONTEXT.md#br-17-禁止脚本操作必须通过-api) |
| BR-27 | 税额为 L1 外部输入，引擎层禁推导 | [CONTEXT.md#BR-27](../../CONTEXT.md#br-27-税额为外部输入禁止引擎推导) |
| BR-28 | 折旧 useful_life 为月数，salvage_rate 必填 | [CONTEXT.md#BR-28](../../CONTEXT.md#br-28-折旧公式--useful_life-为月数salvage_rate-必填) |

完整业务规则、五大红线、L1-L4 字段清单见 [CONTEXT.md](../../CONTEXT.md)。

---

*Code Wiki v1.2 | 2026-10-28 | doc-type: reference*
