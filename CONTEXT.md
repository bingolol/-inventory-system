# CONTEXT.md - 进销存管理系统

> **职责范围**：项目概述、技术栈、架构核心约束（层级职责 + 五大红线）、数据分级（L1–L4）、业务规则（BR-x）总表、诊断/重构工具链的唯一权威。
> **边界**：Agent 流程与偏好看 [AGENTS.md](AGENTS.md)；产品定位与设计原则看 [PRODUCT.md](PRODUCT.md)；文档目录与各文档边界看 [docs/INDEX.md](docs/INDEX.md)；代码结构与模块详解看 [docs/架构/CODE_WIKI.md](docs/架构/CODE_WIKI.md)；自检分层（L1–L5）与 Golden Tests 看 [docs/规范/测试规范.md](docs/规范/测试规范.md)。新业务规则先加进本文 BR 表，其他文档只放指针。

## 项目概述

面向中小企业的全栈业务管理平台，涵盖库存管理、采购/销售、项目归集、财务报表及个人账单等核心模块。

## 架构核心约束（改代码前必背）

| 层级 | 职责 | 关键文件 |
|------|------|---------|
| **Routers** | 读→CRUD，写→Commands | `backend/routers/` |
| **Commands** | 封装**所有写操作**，显式编排库存/财务联动 | `backend/commands/*.py` |
| **CRUD** | 仅查询+报表，**写操作已下沉** | `backend/crud/*.py` |
| **Domain** | 业务规则验证（库存/采购/销售单） | `backend/domain/*.py` |
| **Engines** | 会计核算子系统，直连 ORM | `backend/engine_*.py` |
| **EventBus** | 日志+汇总重算，解耦副作用 | `backend/events.py` |

**五大红线**：
- ❌ 读 `has_invoice` 做分支 → ✅ 查 `Invoice` 表（BR-1）
- ❌ 读 `Product.purchase_price_l3` 算成本 → ✅ 读 `SaleItem.unit_cost_l2`（BR-7）
- ❌ 直接 UPDATE `StockMove`/`AccountMove` → ✅ 只 INSERT 反向记录（BR-8）
- ❌ 增值税进费用 → ✅ 仅进负债 2221（BR-5）
- ❌ 绕过 API 直连 DB/脚本 → ✅ 全走 API（BR-17）
- ❌ 凭证科目/方向用错 → ✅ `enforce_journal_rules`（JR-01）校验科目结构
- ❌ 引擎内推导税额 → ✅ 税额是实体字段，命令层写入，引擎只读（BR-27）

---

## 常用诊断/重构工具链

| 场景 | 推荐工具/入口 |
|------|-------------|
| **报表不平 / 读数疑绕过真相源 / 疑难 Bug / 架构深化 / 新功能** | 技能目录见 [`docs/agents/agent_skills.md`](docs/agents/agent_skills.md)：`bs-diag`、`audit-truth-source`、`diagnose`、`tdd`、`improve-codebase-architecture` |
| **Router 层 NameError/import 缺漏排查** | `./scripts/test-router-smoke.ps1`（< 35s 冒烟）+ `ruff check backend/ --select F821`（启动硬约束已内置） |

---

## 技术栈

本节是技术栈的唯一权威；逐项依赖版本清单看 [docs/架构/CODE_WIKI.md §6 依赖关系](docs/架构/CODE_WIKI.md#6-依赖关系)。

| 层次 | 技术 |
|------|------|
| 前端 | Vue 3.4 + Vite 5 + Element Plus 2.9 + Pinia 3 + Vue Router 4 + Axios + ECharts |
| 桌面壳 | Electron 43（生产打包） + pywebview 6（launcher 备选） |
| 后端 | FastAPI 0.110+ / Python 3.10+ |
| ORM | SQLAlchemy 2.x |
| 数据库 | SQLite（WAL 模式） |
| 迁移 | Alembic（手动版本迁移） + `auto_migrate`（自动补列） |
| AI 网关 | MCP（Model Context Protocol）>=1.2 |

## 架构分层

### 业务操作层 (业务联动)

```
Routers → Commands → CRUD / Domain → Events → EventBus
```

### 会计核算层 (财务引擎)

```
Routers → (Commands / 直接调用) → FinanceEngines → ORM
```

### 核心模块

- **Routers**: API 路由层，处理 HTTP 请求。读操作直接调用 CRUD，写操作通过 Commands
- **Commands**: 命令模式，封装全部写操作。伙伴管理统一用通用 Partner 命令
- **CRUD**: 数据访问层。写操作全部在 Commands，本层只做查询和报表
- **Domain**: 领域模型，业务规则验证
- **Events**: 领域事件
- **EventBus**: 事件总线，负责日志和汇总重算
- **FinanceEngines**: 会计核算引擎子系统，含总账引擎、凭证引擎、往来账引擎、库存引擎、成本引擎(`cost_engine.py`)、财务引擎(`engine_finance.py`)、税务引擎(`engine_tax.py`)、税务核对引擎(`engine_tax_check.py`)、银行对账引擎(`engine_bank_reconcile.py`)、固定资产引擎(`engine_fixed_asset.py`)，独立于 Commands 层面直接操作 ORM。银行手续费/利息统一通过 `finance_integration.py` 的 `post_bank_fee_journal()` seam 生成凭证

### 数据层级 (L1–L4)

所有数据字段按"数字源原则"分为四层，字段名末尾标注层级（`_l1`/`_l2`/`_l3`/`_l4`）。

#### L1 — 外部输入（API 边界写入，引擎层只读）

用户/发票/银行流水等外部来源的原始数据，命令层接收后写入。

| 分类 | 字段 |
|------|------|
| **税率 / 税额** | `Invoice.tax_rate_l1`, `Invoice.tax_amount_l1`, `PurchaseItem.tax_rate_l1`, `SaleItem.tax_rate_l1`, `PurchaseOrder.tax_amount_l1`, `SaleOrder.tax_amount_l1` |
| **金额 / 数量** | `Invoice.amount_with_tax_l1`, `Invoice.amount_without_tax_l1`, `PurchaseOrder.total_price_l1`, `SaleOrder.total_price_l1`, `PurchaseItem.unit_price_l1`, `PurchaseItem.quantity_l1`, `SaleItem.unit_price_l1`, `SaleItem.quantity_l1`, `Expense.amount_l1`, `Receipt.amount_l1`, `Payment.amount_l1` |
| **日期** | `Invoice.issue_date_l1`, `PurchaseOrder.purchase_date_l1`, `SaleOrder.sale_date_l1`, `Expense.expense_date_l1`, `Payment.payment_date_l1`, `StockMove.move_date_l1`(取源单据日期) |
| **数量方向** | `StockMove.quantity_l1`（正=入/负=出，值来自源单据） |

#### L2 — 引擎计算（内部真相源，Writer 唯一）

引擎层从 L1 数据计算出的不可变事实。

| 分类 | 字段 | 写入者 |
|------|------|--------|
| **库存成本** | `StockMove.unit_cost_l2`, `StockMove.total_cost_l2` | `InventoryEngine.inbound/outbound/reverse` |
| **加权平均** | `CostEngine.weighted_average()`（纯函数，无表字段） | `InventoryEngine.inbound/reverse` 调用 |
| **出库锁定** | `SaleItem.unit_cost_l2`（出库时冻结的加权平均） | `InventoryEngine.outbound() → item.set_calculated_cost()` |
| **凭证分录** | `AccountMoveLine.debit_l2`, `AccountMoveLine.credit_l2`, `AccountMove.amount_total_l2`, `AccountMove.amount_untaxed_l2`, `AccountMove.amount_tax_l2` | `JournalEngine.post()` |
| **折旧 / 摊销** | `FixedAssetDepreciation.amount_l2`, `IntangibleAssetAmortization.amount_l2` | `FixedAssetEngine` / `IntangibleAssetEngine` |
| **现金流分类** | `BankTransaction.flow_category_l2`, `BankTransaction.cash_flow_item_code_l2` | `BankEngine` |

#### L3 — 政策配置（创建时配置，引擎做分支判断）

主数据、税率类型、库存策略等政策选择，不是计算产出。

| 分类 | 字段 |
|------|------|
| **纳税人类型** | `Account.taxpayer_type_l3`（general / small_scale；仅表示账本当前值，历史业务日期一律走身份解析器） |
| **纳税人身份历史** | `TaxpayerTypeHistory`（`effective_date` + `basis` + `confirmation_status` + `superseded_by_id`）：建账写已确认初始记录，初始生效日默认 2025-12-01（身份历史定稿基线，L3 政策配置）；改类型必须带生效日期和依据，追加新记录，不原地改；**生效日期不得早于任一已固化申报属期的末日**（否则已申报税额与按新身份重算的结果对不上，历史申报错了走更正申报）；解析器按业务日期取最近一条未更正且已确认的记录，缺生效日、未确认、早于基线或无记录时阻断过账与申报；旧库不迁移、不补录 |
| **个体工商户建账配置** | `Account.income_tax_method_l3`（经营所得征收方式：deemed / audit / unset）、`Account.vat_filing_cycle_l3`（增值税申报周期：monthly / quarterly）：仅个体工商户账本有值，其他账本保持 NULL；个体户建账申报周期必填，征收方式不填落 unset（显式「未定」，不按缺值推断核定或查账）；是政策配置文本，不参与金额推导，读写边界见 [功能模块说明「账本管理」](docs/业务/功能模块说明.md) |
| **商品属性** | `Product.track_inventory_l3`（是否追踪库存）, `Product.purchase_price_l3`, `Product.sale_price_l3`, `Product.min_stock_l3` |
| **固定资产参数** | `FixedAsset.depreciation_method_l3`, `FixedAsset.useful_life_l3`, `FixedAsset.salvage_rate_l3`。改这些参数（含 `original_value_l1` / `start_date_l1`）只影响**后续月份**计提，已提月份不追溯重算也不出调整凭证；`accumulated_depreciation_l4` 是派生字段，只能由折旧引擎写，手改一律拒绝（要改历史折旧先红冲该月计提再重提） |
| **发票认证** | `Invoice.certification_status_l3` |

#### L4 — 派生汇总（性能缓存，仅供报表/API 查询）

从 L2 自动派生的缓存值，禁止作为计算输入。

| 分类 | 字段 |
|------|------|
| **库存缓存** | `Inventory.quantity_l4`, `Inventory.average_cost_l4`, `Inventory.total_value_l4` |
| **科目余额** | `LedgerAccountBalance.balance_l4`, `LedgerAccountBalance.debit_total_l4`, `LedgerAccountBalance.credit_total_l4` |
| **银行余额** | `BankAccount.balance_l4` |
| **累计折旧** | `FixedAsset.accumulated_depreciation_l4` |
| **已偿还垫付** | `PersonalAdvance.paid_amount_l4` |

#### 四条铁律（`backend/lineage/registry.py` 强制校验）

| # | 规则 | 说明 |
|---|------|------|
| 1 | 层级单调不降 | L1→L2→L3 合法；L4→L2 禁止（缓存不得作为计算输入） |
| 2 | Writer 唯一 | 每个 L2 字段只能有一个写入函数（避免双算法不一致） |
| 3 | 禁止跳层 | L1 直写 L4 跳过 L2 计算环节属违规（期初余额例外） |
| 4 | L4 不作为下游真相源 | L4 字段被 `@reads` 装饰器引用即违规 |

#### 本系统的追溯链

```
L1 发票 (Invoice/PurchaseOrder)
  → L2 原始凭证 (StockMove)
  → L2 内部计算 (CostEngine.weighted_average)
  → L4 缓存 (Inventory) + 凭证 COGS (AccountMove)
```

## 关键特性

- 多账本隔离（X-Account-ID）
- 命令模式写操作
- 显式编排（Command Handler 直接调用库存和收入联动）
- 领域模型业务规则验证（含 `domain/product_kind.py` 商品类型判定：实体/服务、科目映射）
- 金额精度（Decimal + round(2)）
- 价税分离工具（`utils/price.py` — `split_amounts`/`without_tax_from`/`quantize` 统一计算，全系统唯一实现）
- 危险操作拦截（readonly_middleware 403 + confirm_middleware 202）
- 数据库自动迁移（启动时自动检测并 ALTER TABLE 新增列，`database.py::init_db()` 调 `migrations.auto_migrate.run`）

## 目录结构

顶层：`backend/`（routers → commands → crud/engine）、`frontend/`、`tests/`、`mcp_server/`、`scripts/`、`docs/`。
完整文件清单与逐文件职责见 [`docs/架构/文件索引.md`](docs/架构/文件索引.md)。

## 业务规则(已确认决策)

> 本节记录已与业务方确认的规则。Agent 修改相关逻辑前必读,不得"修复"此处标记为"故意设计"的行为。
> 新规则按编号顺序追加，不修改已确认条目。

### BR-1:单一真相源原则

"某记录是否有发票"这个事实,**唯一真相**是发票表是否存在指向该记录的关联(Invoice.related_order_id + related_order_type)。
订单/采购/费用表上的 `has_invoice` 布尔字段是历史遗留副本。
新增逻辑不得依赖 `has_invoice` 字段做业务分支,应查询发票表。

### BR-3:开票与销售单的关系

- 开发票与创建销售单**同步进行**:开票时同步添加销售单,`has_invoice=True` 即代表"已开票"的既成事实。
- **不存在**"标了 has_invoice=True 但还没开发票"的时间差状态(此场景按业务方确认不会发生)。
- 因此 `has_invoice` 语义为"已开票事实",非"开票意图",无需区分意图/事实两层状态。

### BR-4:销售两条通道（有票发票驱动 / 无票显式入口）

- **有票销售**只能由销项发票产生(发票录入时关联已有销售单或自动生成),通用建单接口 `POST /api/sales` 保持停用。
- **无票销售**走独立入口 `POST /api/sales/no-invoice`：录入实际成交**含税**金额,系统按业务日期所属身份的征收率价税分离,收入进 6001、销项税进 222103(小规模)/222101(一般纳税人);不生成发票、不写票号,幂等键必填。
- **销售改明细**只允许来源明确的无票单，按原销售日期检查月结。已关联发票、已退货或已月结均拒绝。逐行提交含税成交单价，不锁总额，不从净价反推。已入账的单据冲销后按新明细重新出库、记账、核销并重算收款状态，新总额不得低于累计净收款。
- **销售单编辑边界**：已入账或有发票、收款、退货记录时禁止直接换客户。非空明细不能同时切换状态；备注与附件可独立保存。页面作废走取消入口，接口空列表 `items=[]` 表示整单作废。
- 增值税报表的销售额与销项税额 = 销项发票票面 + 无票销售单(`SaleOrder.source_type='no_invoice'`);申报时后者按**未开票收入**填报。
- 发票号码是业务追溯依据:录入与更正时空号码、纯空格一律拒绝,系统不替用户编造号码;无票销售的单据不写票号列,也不允许把「无票」二字填成票号。

### BR-5:税费支出分类

月末交税走费用支出(Expense),按税种分类:

| 税种 | 是否走费用支出 | category | functional_category | 说明 | 法律依据 |
|------|---------------|----------|---------------------|------|---------|
| 企业所得税 | ✅ 是费用 | `所得税` | `税金及附加` | 月末计提:借所得税费用,贷应交税费;缴纳:借应交税费,贷银行存款 | 企业所得税法第五条 |
| 附加税(城建/教育/地方教育) | ✅ 是费用 | `税金及附加` | `税金及附加` | 跟随增值税,属税金及附加科目 | 城市维护建设税法第四条 |
| 增值税 | ❌ 不是费用 | 不走费用 | 不走费用 | 属负债(代收代付),缴纳只是清负债,不计入费用。若入费用会虚增费用、少计利润 | 增值税暂行条例 |

- **禁止**把增值税塞进费用支出。
- 分录依据: [小企业会计准则.md §4.4 应交税费](docs/业务/小企业会计准则.md#44-应交税费)

### BR-6:冲销生成反向分录（非删除）

冲销收款/付款时,系统生成反向分录(红字冲销法),而非直接删除原记录:
- 冲销收款: 生成反向 Receipt + 反向 BankTransaction + 回滚银行余额
- 冲销付款: 生成反向 Payment + 反向 BankTransaction + 回滚银行余额
- 冲销银行交易: 生成反向 BankTransaction + 反向凭证（先冲红原凭证，未找到则走 post_journal 补反向分录）
- 原记录保留,审计痕迹完整
- 冲销后自动重置订单 payment_status 为 unpaid（涉及订单时）

依据: 《会计基础工作规范》第五十一条 — 错误更正使用红字冲销法
系统实现: `commands/reversal_ops.py`（含 `reverse_receipts`、`reverse_payments`、`reverse_single_receipt`、`reverse_single_payment`、`reverse_bank_transaction`）

**整单取消与收付款**: 仍有有效收付款（未冲销的收款/付款）的销售单或采购单，默认取消一律拒绝，
提示列出关联款项与处理入口；须先逐笔单独冲销关联收付款（各自冲红对应凭证），确认银行和往来回到预期后再取消。
用户明确确认钱已实际退回时，可在取消时显式声明「已实际退款」（`cash_handling=refund`，专用取消、网页改状态/批量作废、助手取消工具等全部取消入口一致）：
取消同时复用单笔冲销逐笔冲销有效收付款（负数收付款 + 反向银行流水 + 冲红原收付款凭证 + 释放核销），
结果与「先逐笔冲销再取消」逐项一致；已冲销的收付款不会重复冲销、不生成重复反向凭证。
系统不因取消推断钱已退回，也不把款项自动转为预收/预付；批量冲销（红字发票级联等）同样逐笔冲红收付款凭证，不跳过。
取消口径只有两种取值：`reject`（默认，带有效收付款时拒绝）与 `refund`（已实际退款，同时逐笔冲销关联收付款）；
「保留预收/预付」不设第三种取值、也不由系统自动把款项转预收/预付——确需保留款项时，先按逐笔冲销处理原收付款、
按实际业务另行登记预收/预付，再取消订单。网页订单列表的取消菜单提供「取消(已实际退款)」入口（二次确认后带
`cash_handling=refund`），默认取消仍走 `reject`。
守卫与口径见 `services/order_cancel_guard.py`。

### BR-7:库存真相源是 StockMove 流水

库存数据的**唯一真相源**是 `StockMove` 流水表，`Inventory` 表仅为性能缓存：

| 来源 | 写入 StockMove | 更新 Inventory | 说明 |
|------|---------------|---------------|------|
| 采购入库 | `InventoryEngine.inbound()` | 增加 quantity + 移动加权平均 | |
| 销售出库 | `InventoryEngine.outbound()` | 减少 quantity | 锁定 unit_cost 到 SaleItem |
| 商品期初入库 | `InventoryEngine.inbound()` | 增加 quantity + 移动加权平均 | source_type = `product_opening` |
| 库存调整单 | `InventoryEngine.inbound/outbound()` | ± quantity | 记录 InventoryAdjustment 原因 |
| 取消订单 | `InventoryEngine.reverse()` | 回退 quantity | source_type = `xxx_reversal` |

- StockMove 一旦生成**严禁修改或删除**，错误修正通过红冲调整单实现
- 期初存货只走期初余额（`create_opening_balance` 的 `items`）：明细与存货总额配对校验（`Σ 数量×单价 = inventory_value`，差额只能是舍入尾差），流水 `source_type = product_opening`、日期取期初日期，总账 1405 与库存明细同一事务、同一 `source_id`。商品建档不再接受期初库存（`initial_stock > 0` 直接拒绝，只写库存流水会造成有货无账）；非期初的库存通过采购单/调整单创建
- **COGS 真相源**: 所有涉及销售成本的查询/报表必须读 `SaleItem.unit_cost_l2`（出库时锁定的移动加权平均成本），禁止读 `Product.purchase_price_l3`。见 [docs/架构/单一真相源原则.md](docs/架构/单一真相源原则.md)
- **出库尾差**: 出库使库存数量归零时，最后一笔按账面剩余可结转成本结转（余值归零，消除分批出库累计的舍入尾差），其 `unit_cost_l2` 由锁定结转金额按数量反算（6 位小数），舍入依据写入 `StockMove.cost_basis_json`（原均价、按均价计算额、剩余余值、实结金额、尾差、舍入规则）；销售成本、盘亏凭证与退货分摊沿用该锁定成本。未清空但按均价计算额超过账面余值时，以账面余值为上限结转，库存余值不为负；账面价值为负时拒绝出库
- 系统实现: `backend/engine_inventory.py`（写入 StockMove），`backend/cost_engine.py`（加权平均 L2 计算真相源）

### BR-8:会计凭证/折旧流水同样是真相源

`FixedAssetDepreciation` 和 `AccountMove` 与 `StockMove` 同等保护，双层防护：
- **ORM 层**: `before_update` 事件监听器拦截 ORM UPDATE（`db.query().update()` 或修改对象后 commit）
- **数据库层**: SQLite `BEFORE UPDATE` 触发器拦截原始 SQL UPDATE（`db.execute(text("UPDATE ..."))`）
- `SaleItem.unit_cost_l2` 由 `set_calculated_cost()` 写入；当前没有 ORM/DB 不可变触发器，禁止直接赋值依赖代码审查

| 表 | ORM 防护 | DB 触发器 | 代码位置 |
|----|----------|----------|----------|
| `StockMove` | `before_update` 全拦 | `trg_immutable_stock_moves` | `models.py` + `database.py` |
| `FixedAssetDepreciation` | `before_update` 全拦 | `trg_immutable_depreciations` | `models.py` + `database.py` |
| `AccountMove` | `before_update` 全拦 | `trg_immutable_account_moves` | `models_finance.py` + `database.py` |
| `SaleItem.unit_cost_l2` | 无 ORM 防护；`set_calculated_cost()` 写入 | — | `models.py` |

触发器在 `init_db()` 中通过 `migrations.immutable_triggers.run` 自动创建，幂等可重复执行。系统内部冲红/反向操作均通过 INSERT 新记录实现，不 UPDATE 既有记录。

### BR-9: 收款/付款默认关联银行账户（故意设计）

创建收款/付款时如果不传 `bank_account_id`，系统自动绑定该账本第一个银行账户。这不是遗漏检测的 bug，而是便利性设计——实务中绝大多数收款/付款都走银行。如果业务需要走现金（1001），仍可显式传 `bank_account_id=null`。

### BR-10: 银行调节表确认前置（故意设计）

`POST /api/bank/reconciliation/{id}/confirm` 发现未处理的费用/利息项时拒绝确认，要求先调 `generate-entry`。这不是 bug——会计实务中调节表确认是最后一步，确认前必须有财务人员审核每一笔入账分录。

### BR-11: 增值税结转遵循财会〔2016〕22号

月末销项>进项时，系统自动生成 `dr 222106(转出未交增值税) cr 222107(未交增值税)`。留抵不作专门分录，自然体现在应交增值税科目借方余额中。附加税以当期`curr_vat`为基数计提（12%），不是等到次月实缴才计提。

### BR-12: 月结完整流程

`POST /api/finance/month-close` 按固定顺序执行：银行对账前置检查 → 折旧计提（`FixedAssetEngine.batch_depreciate`）→ 无形资产摊销 → 增值税计算 → 所得税计提 → **损益结转**（`PeriodCloseEngine` 将收入/费用科目余额结转到 4103 本年利润，12 月追加 4103→4104 年结）→ 税务核对。折旧和摊销计入费用从而影响所得税。月结返回含 `depreciation_count`、`amortization_count`、`period_close_count` 字段。**附加税不在月结自动计提**：由税务申报录入时过账（`DeclareSurcharge` → `tax_surcharge`）。

银行对账前置与展示共用 `commands.month_end.read_bank_reconciliation_status`，但两者表达不同的事：执行门禁只拦"本属期已有调节表且状态非 confirmed"；没有调节表的账户**不阻断**月结，但显示为"未对账"（`state=not_started`），不得当作已对账。聚合状态取 `enums.BankReconciliationState`：`no_accounts` / `not_started` / `unconfirmed` / `confirmed` / `unavailable`（读取失败不冒充已确认）。

`GET /api/finance/month-close/preview`（只读，与执行共用同一读法）分别返回：`closed_state`（已月结与否，判据只取 `services.accounting_periods.is_period_closed`）、`can_close`（只由阻断项决定）、`bank_reconciliation`、`pending_items`（待核事项汇总：待处理原件、用工性质待核、待分配偿还、银行对账未完成、未结转项目成本）。"已月结"不等于"资料已核清"，两者分开展示。

### BR-12a: 周期费用计划只提示，不猜支出

用户登记周期费用计划（房租每月 1300、水电约 120 等）后，系统在某属期未见该类别费用时给出漏录提示。三条边界：

- **没有计划就没有提示**：程序不推断「应该有什么支出」，只检查用户已登记的计划。
- **计划 ≠ 费用 ≠ 付款**：计划只写 `recurring_expense_plans`，不自动生成费用单、凭证或银行流水；补录一律走既有 `CreateExpense`（期间锁与审计照旧），付款另走真实付款事实。
- **估计金额不是实付**：`amount_kind=estimated` 只用于提示口径，永不写成费用金额、不进凭证、不进可抵扣进项；`unknown` 时金额必须为空（DB 约束兜底），0 是金额值不是「不知道」。

逐月状态 `recurring_expense_plan_periods` 只记录用户的显式判定：`not_applicable`（本月不适用）/ `missing`（确认本月未发生）/ `expense_linked`（已落实，由同类别费用单自动判定）。没有记录 = 尚未处理 = 漏录提示。计划生效区间按计划自己的 `period_start`/`period_end` 判断，不按当前配置追溯。

接口：`GET/POST /api/recurring-expense-plans`、`GET /api/recurring-expense-plans/gaps?period=YYYY-MM`、`POST /api/recurring-expense-plans/periods`。

### BR-13: 银行手续费/利息统一走 post_journal

`POST /api/bank/entry`（直录）和 `POST /api/bank/reconciliation/{id}/generate-entry`（对账补录）均通过 `post_journal` → `JournalEngine.post()` → `engine_journal._build_bank_fee_entry` 生成凭证，保证幂等检查（`source_model + source_id`）和借贷平衡校验。

两种方式对应不同记账时机（见 [docs/业务/会计实务.md §1](docs/业务/会计实务.md#一银行记账实务)）：
- **直录** — 平时实时记账，同时生成 BankTransaction + 会计凭证
- **对账流程** — 期末对账时补录，只生成会计凭证（银行流水已在银行对账单上）

### BR-14: 小规模增值税按季度总额判起征点、专票按交易处理

小规模纳税人先按季度全部销售额（普票+专票合计，不含税）判断起征点，再按被选择的交易/金额处理专票：

| 季度总销售额 | 普票/未开票交易 | 被选择放弃免税/减税的专票交易 |
|---|---|---|
| 未达到30万元（不含30万元） | 免征 | 仅该交易缴税：继续减税按1%，放弃减税按3%；不适用1%的按法定征收率 |
| 达到30万元（含正好30万元） | 全部计税（符合条件按1%） | 全部计税；该交易可选1%或3% |

- 专票不是整季开关：只有被选择放弃免税/减税的那笔（或那部分金额）缴税，其他交易继续享受原优惠；单笔放弃不影响其他交易（国家税务总局公告2026年第4号）。
- 放弃免税/减税的专票金额仍计入季度总销售额；若因此达到30万元，全部销售额计税，其他普票也不再免税。
- 小规模纳税人不适用放弃优惠后36个月不得再享受的限制（《增值税法》第二十七条）。
- 2023—2025年按当期有效政策（2023年第1号、2023年第19号）；2022年及以前按所属期版本，不套用2023年口径；2026年起按上表，不能混用。
- 系统实现：`policy/vat_facts.py` 拆成 2023—2025、2026—2027 两套事实；`policy/policy_engine.py`、`engine_tax.py`、`accounting_guide/tax_modules.py`、MCP 资源统一调用 `is_small_scale_at_or_above_threshold`；专票按发票税率拆 1%/3%；2022 年及以前所属期和 1%/3% 以外的专票税率显式报错。申报与报表规则只引用该口径。
- 附加税只基于实际缴纳的增值税计算，免税部分不计附加税。

依据：《增值税法》第二十三、二十七条；财政部 税务总局公告2026年第10号；国家税务总局公告2026年第4号。

### BR-15: 亏损不抛异常，返回 0

`calculate_income_tax()` 亏损时返回 `tax_payable=0` + `reduction_item="亏损，不计提所得税"`，不再抛 `INCOME_TAX_PROFIT_NEGATIVE` 异常。与 `engine_tax.py` 月结 `max(cumulative_profit * rate, 0)` 逻辑一致。

### BR-16: 账本类型与所得税口径（公司 / 个人流水 / 个体工商户）

`Account.type` 三类账本（值集经 `/api/enums` 的 `account_kind` 下发）。类型只决定账本口径（是否有公司主体），不决定税务口径：
- `company` 公司账本 → 正常计算企业所得税（小微 5% / 一般 25%）
- `personal` 个人流水账 → 不缴企业所得税，`calculate_income_tax()` 返回 0，个人所得税不在系统内处理
- `individual_business` 个体工商户 → 与个人流水账共用 personal 所得税口径，企业所得税返回 0；经营所得个人所得税不在系统内计算，申报由经营者自行处理

企业所得税各计算入口统一先经 `policy/entity_profile.py` 归类 income_type（personal 与 individual_business 同归 `personal` 口径），月结计提（`engine_tax.py` 调 `engine_income_tax.py`）、所得税报表与预缴申报表共用同一真相源；报表下钻本例判断（`knowledge/case_judgement.py`）对两类账本的所得税行返回「需人工判断」。

个体工商户建账配置（`income_tax_method_l3` / `vat_filing_cycle_l3`）的口径与读写边界见 [功能模块说明「账本管理」](docs/业务/功能模块说明.md)。

### BR-17: 禁止脚本操作，必须通过 API

本系统所有数据操作**禁止使用脚本**（包括但不限于 Python 脚本、SQL 直连、数据库管理工具）。一切读写必须通过 API 接口完成：
- 脚本绕过 API 会破坏事件总线、审计日志、库存引擎等联动逻辑
- ORM 模型不在 API 层复用可能导致数据不一致
- 调试/运维场景如需批量操作，通过 API 循环调用实现

### BR-18: 红字发票冲红

发票通过 `POST /api/invoices/{id}/reverse` 冲红，而非物理删除：

```
冲红流程：
  1. 标记原发票 is_reversed=True, reversed_at=now
  2. 创建红字发票（负数金额，方向不变，发票号 H-原号）
  3. 级联冲红：
     ├─ 销项发票（关联销售单）→ reverse_sale 冲红凭证 + InventoryEngine.reverse 库存回退
     ├─ 进项发票（关联采购单）→ reverse_purchase 冲红凭证 + InventoryEngine.reverse 库存退回
     ├─ 费用发票 → 无库存冲红
     ├─ 固定资产发票 → 资产冲红需人工处理
     └─ 独立发票 → 无级联冲红
```

- 红字发票金额负数是税法要求，`InvoiceOut` schema 不限制 `ge=0`
- 幂等防御：已冲红发票再次冲红报错；DELETE 被 403 拦截

系统实现: `commands/invoice_commands.py` `ReverseInvoice` + `routers/invoices.py`

### BR-19: 危险操作拦截 — 已过账数据禁止物理删除

`readonly_middleware.py` 拦截以下 DELETE 操作，强制走冲红/取消流程：

| 被拦截的 DELETE | 替代操作 | 理由 |
|----------------|---------|------|
| `/api/invoices/{id}` | `POST /{id}/reverse` | 发票红冲 |
| `/api/fixed-assets/{id}` | `POST /{id}/dispose` | 资产处置 |
| `/api/expenses/{id}` | `POST /{id}/reverse` | 费用冲红（冲红总账凭证+保留审计轨迹） |
| `/api/cash-flows/transactions/{id}` | `POST /transactions/{id}/reverse` | 现金流水冲红 |
| `/api/sales/{id}` | `POST /{id}/cancel` | 销售单取消（保留审计轨迹+冲红凭证库存） |
| `/api/purchases/{id}` | `POST /{id}/cancel` | 采购单取消（同上） |
| `/api/opening-balances/{id}` | 无（期初余额锁定） | 期初余额创建后不可修改 |

新增冲红接口：
- `POST /api/expenses/{id}/reverse` — 冲红总账凭证 + 标记 `is_reversed=True`
- `POST /api/cash-flows/transactions/{id}/reverse` — 冲红总账凭证 + 标记 `is_reversed=True`

所有冲红接口统一遵循：不物理删除、冲红总账凭证、幂等防御、操作日志。

系统实现: `middleware/readonly_middleware.py` + `routers/expenses.py` + `routers/cash_flows.py`

### BR-20: 库存调整必须填写原因

库存盘点调整（增加或减少）必须填写 `reason` 字段，前端弹窗二次确认：

```
盘点按钮 → 对话框（填新库存量 + 调整原因）
  ├─ 原因为空或数量未变 → 确认按钮禁用
  └─ 点击确认 → PopConfirm "确认将库存从 X 调整为 Y？"
      └─ 确认 → 调 API（带 reason）→ 完成
```

- 后端校验：`delta != 0` 且 `reason` 为空 → 报错
- 日志记录格式：`库存盘点: 100→95（原因: 盘亏）`
- 系统实现: `commands/product_commands.py` `AdjustInventory` + `frontend/src/views/Inventory.vue`

### BR-21: 采购/销售业务日期必填

创建采购单/销售单时业务日期（`purchase_date`/`sale_date`）必填，不允许用 `datetime.now()` 兜底：

- 业务日期级联到凭证日期（`AccountMove.date_l1`）和库存移动日期（`StockMove.move_date_l1`）
- 用当前时间兜底会导致：BS 按日期过滤时凭证被错误排除、利润表期间归属错误
- 系统实现: `commands/orders/_purchase.py` + `commands/orders/_sale.py`

### BR-22: BS 应交税费包含小规模纳税人科目

资产负债表 `tax_payable` 必须同时读取两种纳税人的应交增值税科目：

| 纳税人类型 | 销项税科目 | 月结结转 | 最终余额科目 |
|-----------|-----------|---------|-------------|
| 一般纳税人 | 222101 | 222101→222106→222107 | 222107 |
| 小规模纳税人 | 222103 | 不走转出未交增值税 | 222103 |

```python
vat_payable = _credit_balance("222107") + _credit_balance("222103")
```

小规模纳税人没有"转出未交增值税"子科目，222103 本身就是负债科目。

### BR-23: 报表科目完整覆盖

BS 和利润表必须覆盖科目表中全部损益类科目：

| 科目 | 名称 | BS | 利润表 |
|------|------|----|--------|
| 6001 | 主营业务收入 | ✓ | ✓ |
| 6051 | 其他业务收入 | ✓ | ✓ |
| 6111 | 资产处置收益 | ✓ | ✓ |
| 6401 | 主营业务成本 | ✓ | ✓ |
| 6403 | 税金及附加 | ✓ | ✓ |
| 6601 | 管理费用 | ✓ | ✓ |
| 6602 | 销售费用 | ✓ | ✓ |
| 6603 | 财务费用 | ✓ | ✓ |
| 6301 | 营业外收入-税收减免 | ✓ | ✓ |
| 6701 | 营业外支出 | ✓ | ✓ |
| 6711 | 营业外支出—税收滞纳金 | ✓ | ✓ |
| 6801 | 所得税费用 | ✓ | ✓ |

BS 利润公式：`收入 - 成本 - 期间费用 - 税金及附加 - 所得税 + 营业外收入 - 营业外支出`

- 6711 是系统内部“营业外支出—税收滞纳金”明细编码，不是财政部 5711 科目编号；在系统未建立父子关系前，不写成 6701 的正式子科目。报表第29行必须结合个人垫付业务单据、业务性质和历史分类取数，来源不清显示待确认。

### BR-24: 其他应付款/个人垫付模块

老板/员工用个人资金替公司垫付费用（如零星采购、办公费用、固定资产）时，公司形成一笔对个人的负债，挂账"其他应付款"科目（2241）。

**业务流程**：

1. **创建垫付单** `POST /api/personal-advances`：借 debit_account_code（默认 6601 管理费用）贷 2241 其他应付款。
2. **偿还** `POST /api/personal-advances/{id}/repay`：支持部分偿还，多次累计。借 2241 贷 1002 银行存款（或 1001 库存现金）。带 `bank_account_id` 时自动生成 BankTransaction 并扣减银行余额。
3. **红冲垫付单** `POST /api/personal-advances/{id}/reverse`：冲红总账凭证 + 标记 `is_reversed=True`。**前置约束**：必须先红冲所有未冲红的偿还记录。由付款单自动生成的垫付明细不单独过账，必须通过 `POST /api/payments/{id}/reverse` 冲红付款。
4. **红冲单笔偿还** `POST /api/personal-advances/{id}/repayments/{rid}/reverse`：冲红总账凭证 + 反向银行流水（如有）+ 累减 paid_amount + 重算 repayment_status。
5. **付款单直接使用个人垫付** `POST /api/payments`（`payment_method=private_advance`）：必须显式提供实际垫付人 `advancer_name`，不得使用系统默认姓名。付款凭证贷 2241，同时生成关联垫付明细（`settled_entity_type=payment`、`settled_entity_id=付款ID`），明细不另过账；响应返回 `personal_advance_id`，偿还走垫付偿还接口，冲红走付款冲红。旧付款可用 `POST /api/personal-advances` 带 `payment_id` 补建明细，补建前必须核对原付款凭证确实贷记 2241。
6. **费用直接使用个人垫付** `POST /api/expenses`：必须提供实际垫付人 `advancer_name` 与垫付日期 `advance_date`，且垫付日期与费用日期相同；日期不同时先登记公司应付费用，再按实际付款日期登记个人垫付款。直接垫付费用生成一张费用凭证及一条关联垫付明细（`settled_entity_type=expense_direct`），明细不另过账；偿还走垫付偿还接口，冲红原费用前须先冲红所有偿还。
7. **快捷发票采购使用个人垫付** `POST /api/invoices/quick`（进项 `payment_method=private_advance` + `purchase_order_action=auto_create`）：必须显式提供实际采购日期 `business_date`、垫付人 `advancer_name`、垫付日期 `advance_date`，日期不明时不得默认为发票日期；垫付日期早于采购日期属预付场景，拒绝按采购后付款处理。采购凭证贷 2241 价税合计、采购单日期取 `business_date`，同时生成关联垫付明细（`settled_entity_type=purchase_order`、`settled_entity_id=采购单ID`），明细不另过账，不产生银行流水；偿还走垫付偿还接口，冲红/取消采购单时同步关账垫付明细（有未冲红偿还时先阻止）。旧采购可用 `POST /api/personal-advances` 带 `purchase_order_id` 补建明细，补建前必须核对原采购凭证确实贷记 2241；个人垫付采购暂不支持部分退货冲减，需整单冲红后重录。

**关键规则**：

- 借方科目白名单（`enums.PERSONAL_ADVANCE_DEBIT_ACCOUNTS`）：费用、资产、应交税费、应付职工薪酬、其他应收款等；由 schemas 层校验。
- 垫付人（债权人）按人名自由填写（`advancer_name`），不维护独立的人员表；付款自动生成明细时必须由调用方显式提供。
- 一笔付款最多关联一条垫付明细；补建明细不生成第二张凭证，2241 余额不变。
- 税款缴付应通过带税种及所属期的缴税付款登记，不能以直接新增税款垫付凭证替代。
- 垫付单号格式：`PA-YYYY-NNNN`（账本内年度递增），与采购/销售单号格式不同。
- 偿还金额 ≤ `remaining_amount`（amount - paid_amount），禁止超额偿还。
- BS 报表 `total_current_liabilities` 必须包含 `other_payable`（2241 余额），否则资产与权益错配不平。
- 偿还流程的多步原子性（实体写 + 总账 + 银行流水 + 状态更新）由 `unit_of_work(db)` 包裹，与 `expenses` / `payments` 路由模式一致，不走 Command 层。
- AI 写操作一律走 MCP 工具（AI 侧 HTTP 写通道已关闭，HTTP 写请求只接受前端 `X-Operator: user`）；不可逆操作在命令层确认闸落待确认记录，由用户确认后带 `confirm_token` 重试才执行。

---

### BR-24A: 费用/采购累计付款与付款状态

费用单、采购单的付款状态由**累计净付款**计算，不能按单笔付款直接标记已付清，也不接受手工改状态：

1. **状态口径**：累计净付款 = 该单据本类型付款记录净额（含冲红负数）+ 未冲红的关联垫付明细；费用带分摊行时按分摊行逐张计入（冲红付款镜像负数分摊），主费用不再重复相加。0 为未付，小于单据金额为部分付款，达到/超过为已付清。费用金额取 `Expense.amount_l1`，采购单取 `PurchaseOrder.total_price_l1`（价税合计）。
2. **付款前核对剩余应付**：付款类型为 expense/purchase 时，先按累计口径核对；剩余 0 时阻断并提示“该单据已付清，剩余应付 0 元”；超过剩余应付时阻断并提示先核实是否属于其他单据、预付款或重复付款。不得把其他单据、预付款或重复付款直接挂到已付清单据。
3. **分期与付清**：允许分多次付款直到剩余应付为 0；已付清后公司付款和个人垫付都阻断，不生成付款单、凭证或 2241 欠款。
4. **偿还垫付人不是新付款**：公司偿还个人垫付走 `POST /api/personal-advances/{id}/repay`，不生成采购单/费用单的新付款。个人垫付形成的 2241 负债不能再用 `/api/payments` 重复登记。
5. **冲红重算**：冲红分期中的一笔后按累计净付款重算状态（部分付款/未付）；不能一冲红就简单置未付。
6. **幂等键**：`POST /api/payments` 与 `POST /api/receipts` 以 `idempotency_key` 为唯一幂等真相源（入参 ≤100 字符，库内 120）。同一账本内同一键重复提交只落一笔并返回原记录；键被另一笔不同付款/收款复用时返回 409。`client_request_id` 是过渡别名，请求层统一映射为 `client:<值>`；同时传两者但指向不同标识时返回 422。新调用只传 `idempotency_key`。都不传时按业务内容生成自动键（付款含垫付人与分摊明细），完全相同的请求视为重复；同一天同额的真实分期必须传不同的显式键。原记录被红冲后重提同一键生成代际键（`#1`、`#2`），不会返回已冲销记录。
7. **固定资产付款边界**：有来源应付的固定资产只支持单次付款，重复付款阻断；带固定资产发票时超额付款阻断。无来源应付的固定资产仍由原应付凭证校验阻断，不纳入分期口径。
8. **入口约束**：采购单创建/更新不再接受手工 `payment_status`；费用部分付款后禁止直接修改金额或类别，需先冲红付款；采购单已有付款/垫付记录时禁止直接修改付款方式。
9. **一笔付款分摊多张费用**：`POST /api/payments` 在 `payment_type=expense` 时可传 `expense_allocations=[{expense_id,amount}]`。分摊合计必须等于付款金额；费用须同账本、未冲红、为 2202 应付账款费用（工资类和个人垫付费用不走分摊）；`related_entity_id` 指向的主费用必须在分摊内；每条不超过该费用剩余应付。付款凭证按分摊生成多条 2202 借方行并逐条定向核销，费用 2202 贷方以 `partner_type=expense`、`partner_id=费用ID` 为稳定往来键；费用累计净付款与状态逐张重算，冲红付款镜像负数分摊后逐张回落。2241 贷方不进“未核销收付款”待办，偿还进度按个人垫付明细与按人欠款跟踪；费用已被分摊付款核销时，须先冲红付款再冲红费用。
10. **退货净额与待核（#477）**：采购单、销售单的有效退货（已过账的采购/销售退货单，以及按行级联的红字发票实物退货）先从原单价税合计中冲减，再按冲减后的应结总额与累计净付款/净收款比对派生状态与剩余金额（销售 202 退 101 收 101 即已结清；采购 100 退 50 付 50 后剩余应付为 0，再付款阻断）。存在退货分摊记录、库存冲回流水却找不到可追溯退货单或红票金额、或累计退货超过原单总额时，状态为 `needs_review`（待核），总额与剩余金额不猜，不按原单总额继续付款或催收（采购付款返回 `ORDER_SETTLEMENT_NEEDS_REVIEW`）。状态派生统一走 `services/settlement_status.py` 的共享纯函数（#381 共用），退货净额取数在 `services/return_netting.py`。

---

### BR-25: 附加税减半独立配置 + 事实源集中管理

附加税减半判定不再跟随 `income_type`（所得税小型微利），而是独立从 `Account.surcharge_halved_l3` 字段读取：

| 判定 | 真相源 | 更新时机 |
|------|--------|---------|
| 附加税减半 | `Account.surcharge_halved_l3` 布尔字段 | 创建账本时配置，**年末评估待实现** |
| 所得税小型微利（`income_type`） | 纳税人类型 + 当年累计利润 ≤ 300万 | 月结时实时计算 |

**待实现**：`POST /api/finance/assess-surcharge` 年末自动评估路由 + `policy/annual_revenue_assessment.py`。当前需手动通过 API 更新 `Account.surcharge_halved_l3`。

**附加税税率事实源集中管理**：所有附加税税率（城建税 7%/5%/1%、教育费附加 3%、地方教育附加 2%）从 `policy/surcharge_facts.py` 读取，`accounting_guide/tax_modules.py` 等模块不再硬编码 `Decimal("0.07")` / `Decimal("0.12")` 等字面量。加征比例（六税两费减半 0.5）也记录在 `surcharge_facts.py` 中。`surcharge_facts.py` 仅提供政策参考常量，不参与附加税额计算。

**教育费附加/地方教育附加季度免征**（财税〔2016〕12 号）：季度不含税销售额 ≤ 30 万时，教育费附加（3%）和地方教育附加（2%）免征，城建税（7%）照常征收。`policy/vat_facts.py` 的 `SmallScaleVATPolicy.quarterly_threshold` 提供季度免征阈值供政策参考。**附加税额为 L1 外部输入**：由用户在 `declare_surcharge` 接口显式输入 `urban_construction_tax`/`education_surcharge`/`local_education_surcharge` 三个税额（依据用户根据增值税报表实际申报得出），系统不做自动计算、不派生、不从 VAT 反推。系统职责仅限于：将用户输入的三个税额过账为凭证（借 640302/640303/640304，贷 222110/222111/222112）、级联重算所得税与期间损益结转、在报表中动态反映（IS 的 `tax_surcharges` 字段读 6403 子科目，BS 的 `surcharge_liability` 字段读 222110/111/112 贷方余额）。月结引擎 `engine_tax.py` 不包含附加税计算或计提逻辑。

### BR-26: 运行时校验护栏（纵深防御）

除五大红线和 BR-8 防护外，系统提供两个独立校验工具（`backend/rules/runtime_checks.py`）：

| 函数 | 功能 | 调用场景 |
|------|------|---------|
| `check_global_balance()` | 全局借贷平衡校验：所有 posted 凭证 Σ(debit) == Σ(credit) | 月结/运维兜底，发现 AS-01 漏检或 DB 直写导致的失衡 |
| `check_accounting_equation()` | 会计方程式：资产 == 负债 + 权益 + (收入 - 费用)，纯 SQL，不经 BS 报表 | 与 BS 报表走两条独立路径，互为对账验证 |

- `check_accounting_equation` 按 `LedgerAccount.account_type` 分组求和，`asset_contra` 型科目（累计折旧/摊销）正确作为资产减项
- 损益净额 = 收入 - 费用（年结前直接参与方程式；年结后已转到 4103，收入/费用归零）

### BR-27: 税额为外部输入，禁止引擎推导

税额（`tax_amount_l1`）是业务凭证（发票、订单）上的**外部事实**，不是引擎内部的推导值。

- **写入**：税额在命令层（API 边界）写入 `Order.tax_amount_l1` / `Invoice.tax_amount_l1`。如果调用方仅提供含税金额+税率，命令层可调用 `split()`/`combine()` **一次**补全缺失项，此后再不重算。
- **读取**：引擎层（`engine_finance`、`engine_inventory`、`tax_declarations`）只读实体上的 `tax_amount_l1`，严禁调用 `split()`/`combine()`。
- **退货**：退货单的税额按原单税额 ×（退货金额/原单金额）比例计算，不重新推导。
- **禁止**：`split()` 和 `combine()` 不可出现在 `backend/engine_*.py` 或 `backend/crud/finance/*.py` 的 import 中。
- **固定资产发票**：`CreateInvoiceWithFixedAsset` 的 `tax_amount` 必须显式传入，禁止从含税金额+税率推导。

### BR-28: 折旧公式 — useful_life 为月数，salvage_rate 必填

`straight_line_depreciation()` 的 `useful_life` 是**月**数，不是“年×12”：

| 参数 / 字段 | 要求 |
|------|------|
| `useful_life` | 月数；月折旧额 =（原值 − 残值）÷ useful_life |
| `salvage_rate` | 必填参数，调用方显式传入；无形资产无残值，传 `Decimal("0")` |
| `FixedAssetBase.salvage_rate`、`InvoiceWithFixedAssetCreate.salvage_rate`、`FixedAssetBlock.salvage_rate` | 必填，无默认值 |

`cost_engine.py`、`rules_definition.py` 的规则定义、`runtime_checks.py` 的 AS-05 校验都按上述公式实现。

### BR-29: 税率字段必填

`PurchaseItem.tax_rate_l1`、`SaleItem.tax_rate_l1`、`InvoiceItem.tax_rate_l1` 均无默认值，前端/API 调用方必须显式传入：

| 字段 | 要求 |
|------|------|
| `PurchaseItem.tax_rate_l1` | 必填 |
| `SaleItem.tax_rate_l1` | 必填 |
| `InvoiceItem.tax_rate_l1` | 必填 |

命令层（`_lifecycle.py`、`_purchase.py`、`_sale.py`、`_invoice.py`）直接读取 `it['tax_rate']`，禁止 `it.get('tax_rate', default)` 兜底；Schema 层用 `Field(...)` 必填，禁止 `Field(default=...)`。

**例外**：销售/采购退货的 `return_sale_order()`/`return_purchase_order()` 不走 items 创建，退货税额按比例计算，不涉及 tax_rate 默认值。

### BR-30: 税款申报快照与缴款归属

每笔税款必须有「申报快照 → 缴款记录 → 会计凭证 → 账面核对」链条，缴款不能自由录入：

| 税种 | 申报快照 | 缴款借方 | 金额来源 |
|------|---------|---------|---------|
| 增值税（一般） | `VATDeclaration` | `222107` | `vat_payable_l1` |
| 增值税（小规模） | `VATDeclaration` | `222103` | `vat_payable_l1` |
| 附加税 | `SurchargeDeclaration` | `222110/222111/222112` 三行 | 三个分项金额 |
| 企业所得税 | `IncomeTaxDeclaration`（新增，`YYYY-Qn`） | `222105` | `tax_supplement_l1` |
| 个人所得税 | 预留，未实现 | `222108` | — |

- 新增缴款必须传 `Payment.tax_type` + `tax_period`，且与申报快照期间完全一致；金额必须等于快照应缴未缴额，超出、负数、部分缴纳都拒绝；同一税种/属期已有缴款时拒绝重复缴款（红冲后净额为 0 可重缴）。
- 历史缴款 `tax_type/tax_period` 保持 NULL，标「未归属」，不做数据回填。
- `IncomeTaxDeclaration` 只保存 A200000 外部申报事实：第30行「本年累计已预缴所得税额」、第32行「本期应补（退）所得税额」、申报时间、表单版本、来源证据；系统测算额实时另算，不写入申报表。
- `TaxCheckEngine.execute(period)` 未显式传 `declared` 时自动装载三张申报快照；区分 `no_data` / `mismatch` / `ok`；同时返回 `income_tax_summary`（系统测算/实际申报/实际缴款三额与差异）和 `declaration_status`（未申报/已申报未缴/已缴清、未归属缴款数量）。
- 申报状态由「快照 + 归属缴款」派生，不建状态表；月结核对自动使用申报快照。
- 移除 222104：新账本不再创建该科目，BS/报表不再读取；历史余额用 `scripts/migrate_222104.py` 先审计，0 余额停用，非 0 必须拆分到 222110/111/112 后生成重分类凭证，无法拆分标「待核实」。
- 费用映射：`税金及附加`→`6403`、`所得税`→`6801`，费用入账优先按 `category` 选择科目，避免回退 6601。
- 同一属期重复申报一律拒绝，增值税与所得税共用 `DECLARATION_OVERRIDE_CONFIRM_REQUIRED`：载荷 `changes` 逐项给出旧值/新值/差额（一侧缺值时差额为 null，不折 0），`side_effects` 说明覆盖会删除旧快照与证据、增值税还会冲红该属期转出未交增值税凭证。用户确认后才允许 `force=True` 覆盖；`dry_run` 预览返回同一份 `override` 差异，覆盖前必须先报差异再取确认。

### BR-31: 报表解释与警告共享契约

#29/#30/#32/#34 之前先共用一套模型、服务、接口和状态，禁止各写一套「下钻/来源/基准决定/说明草稿」：

| 对象 | 表 | 关键约束 |
|------|----|---------|
| 警告 | `report_warnings` | 唯一 `(account_id, anchor_key, fingerprint)`；仅存定位与差额，不复制报表金额来源 |
| 来源引用 | `report_source_links` | 全系统唯一来源表；警告/草稿/基准/下钻都走它 |
| 基准决定 | `report_baseline_decisions` | 只追加修订；`supersedes_id` + `revision`，旧报表按绑定版本解释 |
| 说明草稿 | `report_explanation_drafts` | 可挂警告/基准，也可仅挂报表行（`anchor_key` 或 `version_id` + `target_key=报表类型:行次`）；`draft` 可改，`confirmed` 后不可改，只能新增修订 |

- 当前未保存报表用 `anchor_key = report_type:period_start:period_end` + `version_id=NULL`；保存版本后不自动改挂，用户显式调用 `POST /api/report-versions/{id}/bind-anchor` 绑定 open 警告 / draft 草稿；confirmed/archived 不改绑。
- 说明草稿的 `target_key` 必须能定位到真实报表行（如 `balance_sheet:BS-36`）；锚点必须与实时报表或保存版本一致。确认只改草稿状态，不改账、不代表税务页面已接受。
- 警告批量导入 `POST /api/report-warnings/import`：金额先归一（元 0.01、万元 0.0001，ROUND_HALF_UP；空/未知保持 null），fingerprint 不含原文/链接/日期；重复导入只更新来源和 `seen_count`，不覆盖已有分类或决定。分类默认 `pending_confirm`。
- 警告决定只写 `TodoDecision`，key 为 `report-warning:<id>`；基准用 `report-baseline:<id>`；统一服务和 `expected_revision` + `expected_fingerprint` 乐观锁，冲突 `TODO_STALE`。
- 数字下钻 `ReportTraceService`：`GET /api/report-versions/{id}/trace` 或 `GET /api/report-trace?anchor_key=...`；返回金额、公式、组成项、来源、行级 `source_links`、来源摘要 `source_summary`、规则与税种规则编号 `tax_rule_ids`、未知项、警告、草稿、基准差异、`unexplained_balance` 和 `coverage_status`。金额只取 `ReportVersion.snapshot`（或 live report），不复制到警告/草稿。
- 规则只引用 #36/#37 的 `rule_id`；规则库未提供时显示「规则待补充」+ `gap_reason`，正文没有「为什么放这里」时显示「规则未说明」，税种口径未覆盖时显示「口径待核实」；规则正文由页面按 `rule_id` 读取，不复制进下钻结果。
- MCP 六个工具：`get_number_trace`、`list_report_warnings`、`decide_report_warning`、`save_report_baseline`、`save_explanation_draft`、`confirm_explanation_draft`；输入 schema 统一在 `schemas/report_contract.py`，显式 `account_id` 必须等于当前选中账本。

### BR-32: 跨年补提所得税走以前年度损益调整

- 判定：业务日期所在年早于当前会计年度（按自然年）即为以前年度；`TaxAccrualEngine.execute` 返回 `is_prior_year`。
- 以前年度补提：`dr 6901 以前年度损益调整 cr 222105 应交所得税`，同笔结转 `dr 3004 利润分配—未分配利润 cr 6901`；冲回反向。6901 必须结平，不进入当期利润表。
- 当年月结保持 `dr 6801 所得税费用 cr 222105`，行为不变。
- 资产负债表留存收益 = 期初留存 + 4103 + 4104 + 3004，保证 A = L + E。
- 系统实现：`engine_tax.py`、`accounting_engine.is_prior_year_period`、`engine_journal` 凭证类型 `tax_income_prior_year*`。

### BR-33: 库存盘盈盘亏两阶段（1901 过渡 + 审批转销）

- `AdjustInventory` 默认 `approved=false`：盘亏 `dr 1901 cr 1405`，盘盈 `dr 1405 cr 1901`，只挂待处理财产损溢。
- 审批转销 `POST /api/inventory/{product_id}/approve`：盘亏按 `disposition` 转 `6601`（管理责任/正常损耗）、`1221`（赔偿）、`6701`（非常损失）；盘盈转 `6601` 或 `6301`。税收滞纳金单独走 6711，不用于盘亏。
- 小企业简化路径：调整时 `approved=true` 在同一事务完成两阶段，1901 最终归零。
- 历史调整的 1901 余额不自动处理，可按 `adj_id` 补审批；冲红调整时审批凭证一并冲红。
- 系统实现：`commands/product_commands.py`、`routers/inventory.py`、凭证类型 `inventory_loss/gain(_approved)`。

### BR-34: 业务事实来源与状态推导

业务事实（交付日期、用途、个人垫付、领用、报销等）按来源标注并区分确认状态：

| 对象 | 表/接口 | 规则 |
|------|---------|------|
| 人工事实记录 | `business_fact_records` + `GET/POST /api/business-facts` | 同一事实只保留一条当前记录（唯一约束）；必须写来源（用户口述/网页截图/系统查询/文件识别）、依据和更新时间；`confirmed=false` 列为未确认，不当作已确认事实 |
| 报销状态 | 个人垫付偿还记录推导 | 已偿还 ≥ 垫付金额为「已报销」，否则「未报销」；显示偿还笔数和金额依据 |
| 领用状态 | 库存流水净数量推导 | 净数量 > 0 为「在库」；流水分歧时显示推导依据；「备用」属于在库用途，与推导不冲突 |

- 能推导的优先推导，人工记录只作更正或补充；人工记录与推导不一致时显示「待核对」，保留双方依据，不自动合并、不改账面金额。
- 待办新增来源：个人垫付未入账（`unposted_advance`，事实已确认但未生成垫付单和凭证）、疑似测试库存（`suspicious_inventory`，库存调整日志含测试且仍有账面净额，只提示核对）、已申报未缴（`declared_unpaid`，由申报快照 + 归属缴款派生，不只靠缴款凭证）。
- 暂缓只记录处理意图，不改余额；事实或待办查询失败必须显式报错，不能显示「没有待办 / 没有事实」。

### BR-35: 切换月税务核对按身份段拆窗、一次返回两段

纳税人身份在核对月内发生切换（一般↔小规模）时，税务核对（`GET /api/tax/check`）按已确认身份段逐段核对，一次返回该月涉及的全部段，不只取月末身份那一段：

- 段切分唯一入口 `services/vat_periods.declaration_periods_for_window`（与 `#82` 的 `declaration-status`、`declaration-status` 内嵌字段共用同一套 `identity_segments` 解析，不得再写第二套段切分或按月末身份二选一）。小规模段按季（`YYYY-Qn`）、一般纳税人段按月（`YYYY-MM`），每段区间取该属期完整身份边界；属期内多次切换无法用单一区间覆盖时由 `resolve_vat_period` 显式报错（`VALIDATION_ERROR`），不静默合并两段。
- 响应 `segments` 逐段给出：段属期、身份、该段发票窗口、该段账面窗口、该段 8 项核对与该段发票明细；顶层 `checks`、`invoice_lines` 是各段并集，保证一张应计入发票都不被静默丢弃（#88 反向切换曾把一般段 6% 发票悄悄漏掉）。
- 窗口口径统一：每个 segment 的账面侧窗口 = 该段窗口与核对月日历的交集，与该段发票侧同基准；未交增值税等累计余额取该段期末，跨期口径差异由每行 `basis` 与本行 `period_start/period_end` 显式写明，不靠注释。非切换月只有一个段，账面侧等价于整月/季，与历史行为一致。
- 落不进任何身份段窗口的应计入发票（销项全部、已认证专票）必须出现在 `warnings`（点名发票号与开票日，标「未纳入核对」），不得无声少算。

### BR-36: 多币种未实现（仅 CNY）

系统当前只支持人民币记账，不实现外币账户/汇率/外币报表：

- `BankAccountCreate/Update`、`ExpenseCreate/Update` 的 `currency` 仅接受空或 `CNY`；其他值返回 422（「多币种暂未实现，仅支持 CNY」），不静默忽略。
- 不接受 200/422 双口径，也不允许 golden 测试 skip；`test_golden_007_multicurrency.py` 断言 USD 输入被明确拒绝、CNY 账户仍可创建。
- 实现多币种属于新功能，须另立 ADR/票，先定义外币金额层级、汇率来源与折算规则。

### BR-37: 同一张蓝票同商品多行禁止

同一张蓝票不得出现两行同一商品；这是正式业务规则，不做“范围外新增”处理。

- **挡掉的是什么**：同一张蓝票把同一商品拆成两行（例如把一次采购拆成两行同商品）。不挡“同一张票有多行不同商品”，也不挡把一张票拆成多张票分别开。
- **合法替代做法**：① 不同商品各占一行；② 同一商品的不同批次/不同用途拆成不同发票；③ 折扣、赠品、运费等价差用金额或数量调整表达，不要用同商品重复行承载。
- **执行层**：应用层在蓝票开票/更新时统计 `items` 的 `product_id`，重复即 422 `ORDER_DUPLICATE_PRODUCT`（`commands/orders/_invoice.py` 开票与更新、固资开票三条路径）；DB 部分唯一索引 `uq_invoice_items_blue_product` 兜底（`models.py` InvoiceItem）。红票行携带 `original_invoice_item_id`，不在索引范围内。
- **错误顺位**：同一请求可能同时违反多条，固定为「票号唯一 409 `INVOICE_DUPLICATE_NUMBER` → 同商品重复 422 `ORDER_DUPLICATE_PRODUCT` → 税率身份 422」；票号重复是账套污染源，必须最先报。
- **红票为什么不受影响**：红票行必须关联同一张原发票的原票行（`services/red_invoice.py:374`）且商品一致（同文件 `:379`），而一张原发票里不可能有两条同商品蓝票行。因此“同商品两行红票各冲两个蓝票行”本身不成立，不算未覆盖项。
- **若将来要放开**：至少同时改三处——① 应用层重复商品校验；② DB 部分唯一索引 `uq_invoice_items_blue_product` 及迁移/回滚；③ 红票映射限制，并补多行同商品的税额/库存分摊与红冲用例。当前不实现。

### BR-38: 采购单编辑边界：已入账或有发票、付款、垫付、退货记录时禁止直接换供应商

总账应付分录的往来对象取入账当时供应商，对账单按订单当前供应商归集；只改订单上的供应商字段会让两套口径指向不同的人。与销售单换客户同口径（BR-4）锁定：

- 采购单状态为已完成、已关联发票、已有付款或垫付记录、已有退货记录，或已生成过采购凭证（含取消后的冲红凭证）时，修改供应商一律 422 `PURCHASE_SUPPLIER_LOCKED`，拒绝发生在写库前，订单、明细、总账、对账单均不变。
- 字段更新与明细更新两个入口共用同一守卫（`commands/orders/_purchase.py`）；原样回传当前供应商、只改备注/附件不受影响。未入账、无发票的挂起单仍可改供应商。
- 填错供应商的已入账采购单走红冲重录流程更正，不直接改原单往来对象。


## 产品设计原则

产品定位与设计原则（PR-1 前端隐藏专业术语、PR-2 报表直击痛点）的唯一权威是 [PRODUCT.md](PRODUCT.md#产品设计原则pr)。

---

## 部署与安全上下文

### DS-1: 本地单机系统（已确认决策）

本系统设计为**本地单机部署**（localhost / 内网），不面向公网暴露；因此 localStorage 存 token、不做公网级 CSRF/XSS 纵深加固、HTTPS 仅建议经反向代理启用，都是与部署环境匹配的故意取舍，不是疏漏。

完整决策表、理由与「何时必须重评」见 [docs/adr/设计决策.md](docs/adr/设计决策.md) D-10；生产部署与回滚步骤见 [docs/操作/生产环境部署指南.md](docs/操作/生产环境部署指南.md)。
