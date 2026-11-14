# CRUD 与报表查询

<cite>
**本文引用的文件**   
- [backend/crud/base.py](file://backend/crud/base.py)
- [backend/crud/__init__.py](file://backend/crud/__init__.py)
- [backend/crud/products.py](file://backend/crud/products.py)
- [backend/crud/partners.py](file://backend/crud/partners.py)
- [backend/crud/orders.py](file://backend/crud/orders.py)
- [backend/crud/invoices.py](file://backend/crud/invoices.py)
- [backend/crud/invoice_linkage.py](file://backend/crud/invoice_linkage.py)
- [backend/crud/intake.py](file://backend/crud/intake.py)
- [backend/crud/intake_business.py](file://backend/crud/intake_business.py)
- [backend/crud/inventory_classification.py](file://backend/crud/inventory_classification.py)
- [backend/crud/personal.py](file://backend/crud/personal.py)
- [backend/crud/personal_advances.py](file://backend/crud/personal_advances.py)
- [backend/crud/tax_evidence.py](file://backend/crud/tax_evidence.py)
- [backend/crud/reconciliations.py](file://backend/crud/reconciliations.py)
- [backend/crud/logs.py](file://backend/crud/logs.py)
- [backend/crud/reports.py](file://backend/crud/reports.py)
- [backend/uow.py](file://backend/uow.py)
- [backend/reports/reconcile.py](file://backend/reports/reconcile.py)
- [backend/routers/financial_reports.py](file://backend/routers/financial_reports.py)
</cite>

## 更新摘要
**变更内容**   
- 新增对账取数函数 `values_for_reconcile`，按报表定义声明的字段而非键名前缀判定参与对账的字段
- 解决下划线中间字段被误剔除导致假差异的问题
- 同步更新路由端（financial_reports.py）与验证脚本调用该统一入口
- 在"往来对账"章节补充双路径对账机制说明

## 目录
1. [引言](#引言)
2. [项目结构](#项目结构)
3. [通用查询基础](#通用查询基础)
4. [模块职责划分](#模块职责划分)
5. [事务与提交约定](#事务与提交约定)
6. [架构总览](#架构总览)
7. [详细组件分析](#详细组件分析)
8. [典型查询示例](#典型查询示例)
9. [性能与优化策略](#性能与优化策略)
10. [如何为新报表添加 CRUD 函数](#如何为新报表添加-crud-函数)
11. [何时使用纯 SQL 而非 SQLAlchemy 表达式](#何时使用纯-sql-而非-sqlalchemy-表达式)
12. [依赖关系分析](#依赖关系分析)
13. [故障排查指南](#故障排查指南)
14. [结论](#结论)

## 引言
本文件面向 CRUD 与报表查询的维护者、使用者和审计人员,系统说明 `backend/crud` 下各文件的职责边界、查询模式、事务约定以及报表聚合实现。重点包括:
- `base.py` 提供的通用查询能力与领域辅助函数。
- 各业务模块 CRUD 文件的只读职责与分页、过滤、汇总模式。
- `reports.py` 中的概览、采购/销售报表、趋势聚合。
- `reconcile.py` 中的双路径对账机制与 `values_for_reconcile` 取数逻辑。
- 事务边界由 Unit of Work 管理,CRUD 层只做 `db.flush()`。
- 针对 N+1、重复扫描、金额精度等问题的优化实践。
- 如何扩展新报表函数,以及在什么场景应改用纯 SQL。

## 项目结构
`backend/crud` 采用按领域拆分的方式组织读取操作;写操作已迁移到命令层或路由器编排层,CRUD 包主要保留只读查询和少量仍被路由直接调用的轻量写入。`__init__.py` 统一重新导出常用函数,使调用方可以通过 `crud.xxx` 访问。

```mermaid
graph TB
    subgraph "CRUD 包"
        base["base.py<br/>通用查询、日志、库存辅助"]
        products["products.py<br/>商品与库存查询"]
        partners["partners.py<br/>供应商与客户查询"]
        orders["orders.py<br/>采购单与销售单查询"]
        invoices["invoices.py<br/>发票只读查询"]
        invoice_linkage["invoice_linkage.py<br/>发票关联派生查询"]
        intake["intake.py<br/>资料收件只读"]
        intake_business["intake_business.py<br/>收件业务状态"]
        inventory_classification["inventory_classification.py<br/>采购分类与库存数量"]
        personal["personal.py<br/>个人流水查询与统计"]
        personal_advances["personal_advances.py<br/>个人垫付查询与汇总"]
        tax_evidence["tax_evidence.py<br/>历史税务证据"]
        reconciliations["reconciliations.py<br/>往来对账"]
        logs["logs.py<br/>操作日志查询"]
        reports["reports.py<br/>统计报表"]
        init["__init__.py<br/>统一重新导出"]
    end
    subgraph "报表引擎"
        reconcile["reconcile.py<br/>双路径对账引擎"]
        engine["engine.py<br/>报表执行引擎"]
        definitions["definitions/<br/>报表定义"]
    end
    uow["uow.py<br/>Unit of Work 事务上下文"]
    models["models.py / models_*<br/>ORM 模型"]
    router["financial_reports.py<br/>财务报表路由"]

    base --> models
    products --> base
    orders --> base
    reports --> products
    reports --> models
    reconciliations --> invoice_linkage
    intake_business --> intake
    init --> base
    init --> products
    init --> partners
    init --> orders
    init --> invoices
    init --> personal
    init --> personal_advances
    init --> logs
    init --> reports
    router --> reconcile
    router --> engine
    reconcile --> definitions
```

**图表来源**
- [backend/crud/__init__.py:1-53](file://backend/crud/__init__.py#L1-L53)
- [backend/crud/base.py:1-133](file://backend/crud/base.py#L1-L133)
- [backend/crud/reports.py:1-131](file://backend/crud/reports.py#L1-L131)
- [backend/crud/reconciliations.py:1-244](file://backend/crud/reconciliations.py#L1-L244)
- [backend/reports/reconcile.py:1-120](file://backend/reports/reconcile.py#L1-L120)
- [backend/routers/financial_reports.py:1-100](file://backend/routers/financial_reports.py#L1-L100)

**章节来源**
- [backend/crud/__init__.py:1-53](file://backend/crud/__init__.py#L1-L53)

## 通用查询基础
`base.py` 不只是一个"基础类",而是提供跨领域复用的通用查询与辅助逻辑,主要包括:
- 操作日志写入:`log_op` 创建 `OperationLog` 并执行 `db.add` + `db.flush()`,不负责提交。
- 库存记录获取或创建:`get_or_create_inventory` 根据商品是否跟踪库存决定是否创建库存记录,并在需要时 `db.flush()`。
- 账户查询与生命周期辅助:`list_accounts`、`get_account`、`update_account`、`create_account`、`delete_account`。其中删除账本会检查多张业务表是否存在数据,避免误删有业务的账本。

这些函数的共同特点是:
- 输入为 SQLAlchemy Session 与业务参数。
- 多数写路径仅做 `db.flush()`。
- 错误通过领域错误类型抛出,而不是隐式返回空值。

**章节来源**
- [backend/crud/base.py:1-133](file://backend/crud/base.py#L1-L133)

## 模块职责划分
| 模块 | 主要职责 | 是否包含写操作 | 关键查询模式 |
|---|---|---:|---|
| `base.py` | 通用日志、库存辅助、账户查询 | 是(仅限 flush) | 单表增删改查、业务校验 |
| `products.py` | 商品列表、单品详情、库存清单、低库存预警 | 否 | 带 `joinedload` 的联表、子查询聚合 StockMove |
| `partners.py` | 供应商、客户分页与按名称模糊搜索 | 否 | 简单分页 + 模糊匹配 |
| `orders.py` | 采购单、销售单列表、合计、订单详情、价格分摊逻辑 | 否 | 统一筛选入口 `_purchase_order_query`、`_sale_order_query`,SQL 聚合求和 |
| `invoices.py` | 发票列表、详情、按编号查询活跃发票 | 否 | 方向、类型、年月季度过滤 |
| `invoice_linkage.py` | 发票与订单/费用/固定资产的关联派生查询 | 否 | `exists` 派生判断、批量去重 ID 集合 |
| `intake.py` | 资料收件按指纹、ID、关键词、状态分页 | 否 | 多字段 LIKE 模糊查询 |
| `intake_business.py` | 收件业务状态读取与校验 | 否 | 先校验存在再读取业务行 |
| `inventory_classification.py` | 产品采购分类与库存数量聚合 | 否 | JOIN PurchaseOrder/PurchaseItem、StockMove 分组求和 |
| `personal.py` | 个人流水列表、分类汇总、月度汇总、总览 | 否 | 多次聚合、日期范围、月边界计算 |
| `personal_advances.py` | 个人垫付单、偿还记录、按人汇总、总额汇总 | 否 | 分组聚合、累计差额 |
| `tax_evidence.py` | 历史税务证据分页 | 否 | 简单分页 |
| `reconciliations.py` | 供应商/客户对账汇总与明细 | 否 | 期初余额、期间订单、期间发票、累计收付 |
| `logs.py` | 操作日志分页 | 否 | 实体类型、操作类型、时间范围过滤 |
| `reports.py` | 概览、采购报表、销售报表、近 N 日趋势 | 否 | 多表聚合、条件分支、逐日循环 |
| `reconcile.py` | 双路径对账引擎、独立 SQL 验证 | 否 | 从 DSL 声明派生独立 SQL、对比引擎结果 |

**章节来源**
- [backend/crud/products.py:1-100](file://backend/crud/products.py#L1-L100)
- [backend/crud/partners.py:1-39](file://backend/crud/partners.py#L1-L39)
- [backend/crud/orders.py:1-167](file://backend/crud/orders.py#L1-L167)
- [backend/crud/invoices.py:1-41](file://backend/crud/invoices.py#L1-L41)
- [backend/crud/invoice_linkage.py:1-119](file://backend/crud/invoice_linkage.py#L1-L119)
- [backend/crud/intake.py:1-49](file://backend/crud/intake.py#L1-L49)
- [backend/crud/intake_business.py:1-22](file://backend/crud/intake_business.py#L1-L22)
- [backend/crud/inventory_classification.py:1-19](file://backend/crud/inventory_classification.py#L1-L19)
- [backend/crud/personal.py:1-135](file://backend/crud/personal.py#L1-L135)
- [backend/crud/personal_advances.py:1-122](file://backend/crud/personal_advances.py#L1-L122)
- [backend/crud/tax_evidence.py:1-12](file://backend/crud/tax_evidence.py#L1-L12)
- [backend/crud/reconciliations.py:1-244](file://backend/crud/reconciliations.py#L1-L244)
- [backend/crud/logs.py:1-19](file://backend/crud/logs.py#L1-L19)
- [backend/crud/reports.py:1-131](file://backend/crud/reports.py#L1-L131)
- [backend/reports/reconcile.py:1-120](file://backend/reports/reconcile.py#L1-L120)

## 事务与提交约定
本项目明确区分"查询"和"写事务"的职责:
- CRUD 层负责构建查询、组装结果、必要时做 `db.flush()`。
- Unit of Work 提供 `unit_of_work(db)` 上下文管理器,在 `with` 块结束时统一 `db.commit()`,异常时 `db.rollback()`。
- `log_op` 也只做 `flush()`,保证操作日志与业务数据在同一事务中。
- 只读查询可使用 `read_only(db)` 上下文,自动关闭 session。

```mermaid
flowchart TD
    Start["调用方进入写流程"] --> UOW["unit_of_work(db)"]
    UOW --> CRUDWrite["CRUD 函数执行 db.add/db.flush()"]
    CRUDWrite --> MoreOps{"是否还有写操作?"}
    MoreOps -->|是| CRUDWrite
    MoreOps -->|否| Commit["UOW 提交 db.commit()"]
    UOW --> Exception{"是否发生异常?"}
    Exception -->|是| Rollback["UOW 回滚 db.rollback()"]
    Rollback --> Raise["向上抛出异常"]
    Commit --> End["结束"]
```

**图表来源**
- [backend/uow.py:1-38](file://backend/uow.py#L1-L38)
- [backend/crud/base.py:1-133](file://backend/crud/base.py#L1-L133)

**章节来源**
- [backend/uow.py:1-38](file://backend/uow.py#L1-L38)
- [backend/crud/base.py:1-133](file://backend/crud/base.py#L1-L133)

## 架构总览
CRUD 层处于"路由/命令层"和"ORM 模型层"之间。它不是领域服务的全部,也不是持久化引擎本身,而是以"可复用查询 + 最小副作用"为中心:
- 路由层负责请求解析、鉴权、参数校验、事务编排。
- 命令层负责复杂写操作的状态机、事件、财务引擎调用。
- CRUD 层提供稳定、可测试、可复用的数据读取接口。
- 报表函数既可能是简单聚合,也可能是跨多个模型的组合查询。
- 对账引擎(`reconcile.py`)提供独立于报表引擎的第二条取数路径,用于发现 bug。

```mermaid
graph LR
    Router["路由层<br/>routers/*"] --> Command["命令层<br/>commands/*"]
    Router --> Service["服务层<br/>services/*"]
    Service --> CRUDBase["CRUD 层<br/>backend/crud/*"]
    Command --> CRUDBase
    CRUDBase --> Models["ORM 模型<br/>models.py / models_*"]
    Reports["报表函数<br/>reports.py"] --> CRUDBase
    Reconciliations["对账函数<br/>reconciliations.py"] --> InvoiceLinkage["发票关联<br/>invoice_linkage.py"]
    FinancialRouter["财务报表路由<br/>financial_reports.py"] --> ReconcileEngine["对账引擎<br/>reconcile.py"]
    FinancialRouter --> ReportEngine["报表引擎<br/>engine.py"]
    ReconcileEngine --> Definitions["报表定义<br/>definitions/*"]
```

**图表来源**
- [backend/crud/__init__.py:1-53](file://backend/crud/__init__.py#L1-L53)
- [backend/crud/reports.py:1-131](file://backend/crud/reports.py#L1-L131)
- [backend/crud/reconciliations.py:1-244](file://backend/crud/reconciliations.py#L1-L244)
- [backend/crud/invoice_linkage.py:1-119](file://backend/crud/invoice_linkage.py#L1-L119)
- [backend/reports/reconcile.py:1-120](file://backend/reports/reconcile.py#L1-L120)
- [backend/routers/financial_reports.py:1-100](file://backend/routers/financial_reports.py#L1-L100)

## 详细组件分析

### 商品与库存查询:`products.py`
该模块承担商品与库存相关的主要只读查询:
- `list_products`:支持账号隔离、关键词、SKU、分类过滤,并使用 `joinedload` 预加载库存,减少 N+1。
- `get_product`:按账号和产品 ID 查询,不存在抛业务错误。
- `list_inventory`:基于 `StockMove` 的子查询聚合当前库存数量,支持低库存筛选、搜索、分类。
- `get_stock_alerts`:专门用于低库存预警,同样基于 StockMove 聚合。

复杂度方面:
- 商品列表为 O(N) 主表扫描加可选预加载。
- 库存清单涉及 GROUP BY product_id,复杂度取决于 StockMove 行数与索引情况。
- 低库存预警与库存清单共享同一聚合思路,但前者额外增加阈值比较。

```mermaid
flowchart TD
    Entry["list_inventory/get_stock_alerts"] --> BuildSubq["构建 StockMove 子查询<br/>按 product_id 聚合 quantity_l1"]
    BuildSubq --> JoinProduct["LEFT JOIN Product"]
    JoinProduct --> FilterAccount["过滤 account_id"]
    FilterAccount --> FilterTrackInventory["过滤 track_inventory_l3"]
    FilterTrackAlert{"是否低库存筛选?"}
    FilterTrackAlert -->|是| FilterLowStock["current_qty < min_stock_l3"]
    FilterTrackAlert -->|否| SkipFilter["跳过阈值过滤"]
    FilterLowStock --> Paginate["分页 offset/limit"]
    SkipFilter --> Paginate
    Paginate --> Return["返回 (Product, current_qty)"]
```

**图表来源**
- [backend/crud/products.py:1-100](file://backend/crud/products.py#L1-L100)

**章节来源**
- [backend/crud/products.py:1-100](file://backend/crud/products.py#L1-L100)

### 供应商与客户:`partners.py`
该模块非常简洁,仅提供:
- `list_suppliers`、`list_customers`:分页 + 名称模糊搜索。
- `get_supplier`、`get_customer`:通过通用工具按账号校验并取单条记录。

其设计目标是"可读、可测试、无副作用"的伙伴数据查询。

**章节来源**
- [backend/crud/partners.py:1-39](file://backend/crud/partners.py#L1-L39)

### 采购单与销售单:`orders.py`
该模块强调"单一筛选入口",防止分页与合计口径漂移:
- `_purchase_order_query` 和 `_sale_order_query` 集中处理日期、状态、关键字、客户名称、收款状态等过滤条件。
- `list_purchase_orders`、`list_sale_orders` 使用相同查询构造分页。
- `sum_purchase_order_total_price`、`sum_sale_order_total_price` 使用 SQL 聚合 `SUM(total_price_l1)`,不走分页切片,确保合计准确。
- `_distribute_total_price` 是金额分摊逻辑,用于将目标总额分配到各行单价,处理尾差与零单价行。

性能要点:
- 分页与合计共用条件,避免 SQL 不一致。
- 合计走 SQL 层聚合,降低 Python 侧内存压力。
- 金额使用 Decimal 与量化函数,避免浮点误差。

**章节来源**
- [backend/crud/orders.py:1-167](file://backend/crud/orders.py#L1-L167)

### 发票只读查询:`invoices.py`
该模块提供:
- `list_invoices`:支持方向、类型、年、季度过滤。
- `get_invoice`:按 ID 与账号校验。
- `get_active_invoice_by_no`:按发票号查询未冲红的活跃发票。

注意:税务报表的聚合逻辑不在这里,而在财务相关模块中,保持单一真相源。

**章节来源**
- [backend/crud/invoices.py:1-41](file://backend/crud/invoices.py#L1-L41)

### 发票关联派生查询:`invoice_linkage.py`
这是"是否有发票"的唯一真相源,替代在各单据上维护布尔字段:
- `has_invoice`:用 `exists` 判断某订单或费用是否已有发票关联。
- `bulk_has_invoice`:批量查询一批 ID 中哪些有发票关联,返回去重 ID 集合,避免 N+1。
- `list_invoices`:按订单/费用/固定资产 ID 查询关联发票列表。
- `validate_link_target`:校验关联目标存在,防止孤儿引用。

该模块体现了"派生状态优于冗余字段"的设计:关联关系从 `Invoice.related_order_id/type` 推导,而不是在订单表上缓存布尔值。

**章节来源**
- [backend/crud/invoice_linkage.py:1-119](file://backend/crud/invoice_linkage.py#L1-L119)

### 资料收件:`intake.py` 与 `intake_business.py`
- `intake.py`:按 SHA256、ID、状态、关键词分页查询 `InvoiceIntake`。
- `intake_business.py`:在读取业务状态前先校验收件存在,再读取 `IntakeBusiness`,并把结果转为输出 schema。

这是一个"查询 + 轻量校验"的典型分层。

**章节来源**
- [backend/crud/intake.py:1-49](file://backend/crud/intake.py#L1-L49)
- [backend/crud/intake_business.py:1-22](file://backend/crud/intake_business.py#L1-L22)

### 库存分类与数量:`inventory_classification.py`
该函数同时返回两个映射:
- 每个产品的采购分类代码列表。
- 每个产品的库存数量合计。

它通过一次 JOIN 取分类,再通过分组聚合取库存数量,适合批量传入 `product_ids` 的场景。

**章节来源**
- [backend/crud/inventory_classification.py:1-19](file://backend/crud/inventory_classification.py#L1-L19)

### 个人流水:`personal.py`
该模块提供个人流水的多种查询视图:
- `list_personal_transactions`:分页 + 收入/支出合计。
- `get_personal_category_summary`:按分类汇总。
- `get_personal_monthly_summary`:按月滚动汇总,含月份边界计算。
- `get_personal_summary`:本月与全部收入的收支汇总。

注意:月度汇总内部循环生成月份区间并多次查询数据库,属于"Python 驱动的多轮聚合"。对于长周期或高频调用,应考虑合并为单次 SQL 聚合。

**章节来源**
- [backend/crud/personal.py:1-135](file://backend/crud/personal.py#L1-L135)

### 个人垫付:`personal_advances.py`
该模块提供:
- 垫付单列表与详情。
- 偿还记录列表。
- 按垫付人汇总:笔数、总金额、已还金额、未还余额。
- 全局汇总:未还垫付总额、已还总额、未还余额。

所有金额都经过 Decimal 量化,保证财务报表一致性。

**章节来源**
- [backend/crud/personal_advances.py:1-122](file://backend/crud/personal_advances.py#L1-L122)

### 历史税务证据:`tax_evidence.py`
该模块只提供简单的分页查询,用于展示历史税务证据。更复杂的申报逻辑在其他位置。

**章节来源**
- [backend/crud/tax_evidence.py:1-12](file://backend/crud/tax_evidence.py#L1-L12)

### 往来对账:`reconciliations.py`
该模块实现供应商/客户的对账汇总与明细:
- 按账号、伙伴类型、伙伴 ID、起止时间计算期初未清余额、期间订单、期间发票、累计收付、期末余额。
- 汇总层遍历所有伙伴,计算总计行。
- 明细层混排订单与发票,并按日期排序。
- 使用 `invoice_linkage.has_invoice` 判断订单是否开票。

潜在性能风险:
- 对每个订单调用 `_order_paid` 与 `_order_remaining`,可能触发外部服务或多次查询。
- 对每个订单在明细中调用 `linkage_has_invoice`,若未批量处理,会产生 N+1 查询。

**章节来源**
- [backend/crud/reconciliations.py:1-244](file://backend/crud/reconciliations.py#L1-L244)

### 操作日志查询:`logs.py`
提供按实体类型、操作类型、时间范围的分页查询,用于审计追踪。

**章节来源**
- [backend/crud/logs.py:1-19](file://backend/crud/logs.py#L1-L19)

### 统计报表:`reports.py`
该模块是本次文档的重点之一,包含:
- `get_overview`:商品总数、库存净值、正负库存数量、当日采购/销售单数量与金额、低库存预警数。
- `get_purchase_report`:按日期范围筛选已完成采购单。
- `get_sale_report`:按日期范围筛选已完成销售单。
- `get_trend`:近 N 日每日采购金额与销售金额。

```mermaid
sequenceDiagram
    participant Caller as "调用方"
    participant Reports as "reports.get_overview"
    participant Products as "products.get_stock_alerts"
    participant DB as "数据库"

    Caller->>Reports: 传入 account_id
    Reports->>DB: 统计 Product 总数
    Reports->>DB: 聚合 StockMove 净数量与净值
    Reports->>Products: 查询低库存预警
    Products->>DB: 查询库存低于阈值的商品
    DB-->>Products: 低库存商品列表
    Products-->>Reports: 低库存数量
    Reports->>DB: 查询当日完成采购单
    Reports->>DB: 查询当日完成销售单
    DB-->>Reports: 订单列表
    Reports-->>Caller: ReportOverview 对象
```

**图表来源**
- [backend/crud/reports.py:1-131](file://backend/crud/reports.py#L1-L131)
- [backend/crud/products.py:1-100](file://backend/crud/products.py#L1-L100)

需要注意的性能问题:
- `get_overview` 中分别查询当日采购单和销售单后在 Python 侧求和,存在多次全表扫描风险。
- `get_trend` 对每一天分别查询采购单和销售单,时间跨度越大,SQL 次数越多,容易形成 N+1 式趋势。
- 这些函数目前适合中小规模数据;数据量增长时应考虑改为单次 SQL 聚合或使用窗口函数。

**章节来源**
- [backend/crud/reports.py:1-131](file://backend/crud/reports.py#L1-L131)

### 双路径对账引擎:`reconcile.py`
该模块提供声明式双路径对账能力,用于验证报表引擎计算结果的准确性:

**核心设计原则**:
- 独立 SQL 路径不复用 `snapshot.trace_*` 方法(避免继承同一 bug)。
- 直接用 SQLAlchemy ORM 查 `AccountMoveLine`/`Invoice`/`StockMove` 等表。
- 应用相同的 bucket 过滤(PNL_EXCLUDED/BUSINESS_ONLY/INTERNAL_ONLY)。
- 应用相同的 cutoff(period_start/period_end 或 bs_cutoff)。
- ESCAPE_HATCH / OPENING / CLASSIFIED_SUM 跳过(无法独立验证)。

**关键函数 `values_for_reconcile`**(重构重点):

该函数从 `ReportEngine.execute` 的结果里取出参与双路径对账的数值。判据是"报表定义声明过的字段",不是键名前缀:以下划线开头的中间字段(如 `_ap_credit_part`,可见字段 `accounts_payable` 由 SUM_FIELDS 引用它构成)同样是报表字段,必须带真值进对账;没在定义里声明过的键才是接口自己附加的元字段(如 `_reconciliation`),不参与比对。按前缀剔键会把前者一起丢掉,对账侧就把它们当成不存在的字段比出假差异。

函数签名:
```python
def values_for_reconcile(result: dict, fields: List[Field]) -> Dict[str, Any]
```

实现逻辑:
1. 从 `fields` 参数中提取所有声明过的字段 key 集合。
2. 遍历 `result` 字典,仅保留在声明集合中的键。
3. 对字典类型的值提取 `"value"` 字段,对数值类型直接使用。
4. 返回过滤后的字典供对账引擎使用。

**对账流程**:
1. 路由层调用 `ReportEngine.execute()` 获取报表结果。
2. 调用 `values_for_reconcile(result, fields)` 提取参与对账的字段值。
3. 创建 `ReportReconciliation` 实例,调用 `reconcile(fields, engine_values, source_mode)`。
4. 对账引擎遍历每个字段,根据 Source 公式派生独立 SQL 查询。
5. 对比引擎值与 SQL 值,计算差异并判断是否在容忍度内。
6. 返回 `ReconciliationResult`,包含每个字段的对账详情。

**支持的 Source 公式类型**:
- `CUM_BALANCE`/`CUM_CREDIT`:累计借方/贷方余额。
- `PERIOD_NET`:期间净额。
- `COMPOSITE`:复合科目聚合。
- `INVOICE_TAX_NET`:发票销项税减进项税。
- `STOCK_MOVES`:库存流水聚合。
- `BANK_TXNS`/`CASH_TXNS`:银行/现金流水期末余额。
- `DUAL_SOURCE`:双数据源切换(invoice/ledger 口径)。

**跳过的公式类型**:
- `SUM_FIELDS`:依赖子字段,对账在子字段层验证。
- `ESCAPE_HATCH`:自定义 resolver,无法独立验证。
- `OPENING`:期初数据,不在 SQL 对账范围。
- `CLASSIFIED_SUM`:依赖分类器缓存,需独立验证分类器。

**章节来源**
- [backend/reports/reconcile.py:100-130](file://backend/reports/reconcile.py#L100-L130)
- [backend/reports/reconcile.py:280-350](file://backend/reports/reconcile.py#L280-L350)

### 财务报表路由:`financial_reports.py`
该路由提供资产负债表、利润表等财务报表接口,并集成双路径对账功能:

**资产负债表接口**(`/balance-sheet`):
- 支持 `trace` 参数返回追溯链。
- 支持 `reconcile` 参数返回双路径对账结果。
- 支持 `source_mode` 参数选择取数口径(invoice/ledger/both)。
- 对账时使用 `values_for_reconcile` 提取参与对账的字段值。
- 若 `source_mode != invoice`,则额外用 invoice 口径执行一次报表以获取对账基准值。

**利润表接口**(`/income-statement`):
- 支持 `trace` 参数返回追溯链。
- 支持 `reconcile` 参数返回双路径对账结果。
- 对账时使用 `values_for_reconcile` 提取参与对账的字段值。

**章节来源**
- [backend/routers/financial_reports.py:1-100](file://backend/routers/financial_reports.py#L1-L100)

## 典型查询示例

### 示例一:根据销售订单导出凭证明细
适用场景:用户选择一个或多个销售订单,系统导出与其关联的发票明细。

推荐步骤:
1. 使用 `orders.get_sale_order` 获取单个销售订单,或在路由层使用 `orders.list_sale_orders` 筛选订单。
2. 使用 `invoice_linkage.list_invoices(account_id, "sale_order", order_id)` 获取该订单关联的发票列表。
3. 如需批量判断多个订单是否开票,优先使用 `invoice_linkage.bulk_has_invoice`,避免逐个查询。
4. 如果还需要发票方向、类型、季度等维度,可结合 `invoices.list_invoices` 进一步过滤。

关键点:
- 不要直接读取订单上的冗余布尔字段,应通过 `invoice_linkage` 派生判断。
- 批量场景务必使用 `bulk_has_invoice`,否则会出现 N+1。

**章节来源**
- [backend/crud/orders.py:1-167](file://backend/crud/orders.py#L1-L167)
- [backend/crud/invoice_linkage.py:1-119](file://backend/crud/invoice_linkage.py#L1-L119)
- [backend/crud/invoices.py:1-41](file://backend/crud/invoices.py#L1-L41)

### 示例二:根据商品和分类统计库存
适用场景:管理员查看某分类下商品的当前库存数量,或检查低库存预警。

推荐步骤:
1. 使用 `products.list_inventory(account_id, category=分类, search=关键词, alert_only=是否只看低库存)`。
2. 如果需要更精确的分类来源,例如按最近采购分类统计,可结合 `inventory_classification.inventory_classification_state(product_ids)`。
3. 如果需要库存价值,可参考 `reports.get_overview` 中对 StockMove 的净值聚合思路,但要注意金额列是绝对值与正负数量的组合。

关键点:
- `list_inventory` 已经通过 StockMove 聚合出 `current_qty`,避免 Python 侧逐条累加。
- 低库存预警依赖商品策略字段 `track_inventory_l3` 与 `min_stock_l3`。

**章节来源**
- [backend/crud/products.py:1-100](file://backend/crud/products.py#L1-L100)
- [backend/crud/inventory_classification.py:1-19](file://backend/crud/inventory_classification.py#L1-L19)
- [backend/crud/reports.py:1-131](file://backend/crud/reports.py#L1-L131)

### 示例三:根据税务证据生成申报数据
适用场景:从历史税务证据或发票数据生成增值税、所得税等申报数据。

说明:
- `tax_evidence.py` 只提供历史税务证据的分页查询。
- 真正的税务聚合逻辑在财务相关模块中,例如 `aggregate_vat_invoices`、`generate_vat_declaration` 等,由 `crud/__init__.py` 重新导出。
- 因此,"根据税务证据生成申报数据"不应只停留在 `tax_evidence.py`,而应理解为:先用证据查询作为输入,再交给财务引擎或税务声明函数完成聚合与计算。

建议步骤:
1. 使用 `tax_evidence.list_historical_tax_evidence` 获取分页后的历史证据。
2. 在路由或服务层将证据数据传递给财务聚合函数。
3. 使用 Unit of Work 包裹整个申报流程,确保数据一致性。

**章节来源**
- [backend/crud/tax_evidence.py:1-12](file://backend/crud/tax_evidence.py#L1-L12)
- [backend/crud/__init__.py:1-53](file://backend/crud/__init__.py#L1-L53)
- [backend/uow.py:1-38](file://backend/uow.py#L1-L38)

### 示例四:执行报表双路径对账
适用场景:验证资产负债表或利润表的计算结果是否与独立 SQL 路径一致。

推荐步骤:
1. 在路由层调用报表接口时传入 `reconcile=true` 参数。
2. 路由层使用 `values_for_reconcile(result, fields)` 从报表结果中提取参与对账的字段值。
3. 创建 `ReportReconciliation` 实例,传入 db、snapshot 和报表类型。
4. 调用 `reconcile.reconcile(fields, recon_values, source_mode)` 执行对账。
5. 检查返回结果中的 `mismatched_count`,若大于 0 则存在差异需排查。

关键点:
- `values_for_reconcile` 按报表定义声明的字段判定参与对账的字段,避免以下划线开头的中间字段被误剔除。
- 对账时使用 invoice 口径作为基准,即使报表使用 ledger 或 both 口径生成。
- 差异容忍度由 `RECONCILE_TOLERANCE` 控制,两条独立取数路径各有舍入。

**章节来源**
- [backend/reports/reconcile.py:100-130](file://backend/reports/reconcile.py#L100-L130)
- [backend/routers/financial_reports.py:30-50](file://backend/routers/financial_reports.py#L30-L50)
- [backend/scripts/qiaoyou_sim/run_declarations_and_validate.py:111-135](file://backend/scripts/qiaoyou_sim/run_declarations_and_validate.py#L111-L135)

## 性能与优化策略

### 批量加载与避免 N+1
- 商品列表使用 `joinedload(models.Product.inventory)`,一次性加载库存,避免详情页 N+1。
- 发票关联提供 `bulk_has_invoice`,用于列表页批量判断是否开票。
- 对账明细中仍存在对每个订单调用 `linkage_has_invoice` 的风险,应在未来版本中改为先拉取期间内所有相关发票,再用 Python 集合判断。

### SQL 聚合优先于 Python 累加
- 订单合计使用 `sqlfunc.sum(models.PurchaseOrder.total_price_l1)`,避免拉取全量订单后 Python 求和。
- 库存数量使用 `GROUP BY product_id` 聚合。
- 个人流水分类汇总、垫付单汇总也尽量在 SQL 层使用 `group_by` 和 `coalesce`。

### 金额精度
- 多处使用 `Decimal`、`Q2`、`MONEY_QUANT` 进行金额量化。
- 订单价格分摊逻辑 `_distribute_total_price` 显式处理尾差,确保明细合计等于目标总额。
- 对账差异容忍度使用 `RECONCILE_TOLERANCE`,避免浮点误差导致的假差异。

### 分页与计数
- 大多数列表返回 `(total, items)`,便于前端显示总页数。
- 合计查询独立于分页查询,避免分页截断导致合计不准。

### 已知可优化点
- `reports.get_trend` 对每一天分别查询采购与销售单,天数较多时 SQL 次数线性增长。
- `reports.get_overview` 在 Python 侧对订单列表求和,可考虑改为单次 SQL 聚合。
- `personal.get_personal_monthly_summary` 每月一次聚合,长期月份范围会增加数据库往返。

**章节来源**
- [backend/crud/products.py:1-100](file://backend/crud/products.py#L1-L100)
- [backend/crud/orders.py:1-167](file://backend/crud/orders.py#L1-L167)
- [backend/crud/personal.py:1-135](file://backend/crud/personal.py#L1-L135)
- [backend/crud/personal_advances.py:1-122](file://backend/crud/personal_advances.py#L1-L122)
- [backend/crud/reports.py:1-131](file://backend/crud/reports.py#L1-L131)
- [backend/crud/invoice_linkage.py:1-119](file://backend/crud/invoice_linkage.py#L1-L119)
- [backend/crud/reconciliations.py:201-244](file://backend/crud/reconciliations.py#L201-L244)

## 如何为新报表添加 CRUD 函数

### 选择合适的位置
- 如果是某个领域的聚合查询,优先放在对应模块:
  - 商品/库存聚合 → `products.py`
  - 订单聚合 → `orders.py`
  - 发票聚合 → `invoices.py` 或财务相关模块
  - 个人流水聚合 → `personal.py`
  - 对账聚合 → `reconciliations.py`
- 如果是跨领域的高层报表,放在 `reports.py`。
- 如果需要双路径对账验证,在 `reports/definitions/` 中添加报表定义,并在 `reconcile.py` 中确保对应的 Source 公式有独立 SQL 实现。

### 函数签名约定
建议保持以下风格:
- 第一个参数为 `db: Session`。
- 第二个参数通常为 `account_id: int`,强制多租户隔离。
- 其他参数为过滤条件,如日期范围、状态、关键词。
- 返回列表时使用分页元组 `(total, items)`,或返回明确的汇总结构。

### 是否需要重新导出
如果该函数会被路由层直接调用,应在 `crud/__init__.py` 中重新导出,保持 `crud.xxx` 调用方式。

### 事务约定
- 新函数如果是只读查询,不调用 `commit()`。
- 如果函数内部需要写入(如写日志),只调用 `db.flush()`,由调用方的 Unit of Work 提交。
- 不要在 CRUD 层捕获并吞掉异常;让上层决定如何处理业务错误。

### 对账支持
如果新报表需要双路径对账验证:
1. 在 `reports/definitions/` 中定义报表字段,每个字段包含 `key`、`label`、`source`。
2. 确保 `reconcile.py` 中的 `_reconcile_source` 方法支持该字段的 Source 公式类型。
3. 在路由层使用 `values_for_reconcile(result, fields)` 提取对账值。
4. 创建 `ReportReconciliation` 实例并调用 `reconcile` 方法。

### 示例模板
新增一个"按商品分类统计采购金额"的函数时:
1. 在 `products.py` 或 `orders.py` 中添加函数。
2. 使用统一的订单筛选入口或自定义聚合 SQL。
3. 使用 `sqlfunc.sum` 计算金额合计。
4. 返回结构化结果,避免直接暴露 ORM 对象。
5. 如需被路由调用,更新 `__init__.py`。

**章节来源**
- [backend/crud/__init__.py:1-53](file://backend/crud/__init__.py#L1-L53)
- [backend/crud/orders.py:1-167](file://backend/crud/orders.py#L1-L167)
- [backend/crud/reports.py:1-131](file://backend/crud/reports.py#L1-L131)
- [backend/uow.py:1-38](file://backend/uow.py#L1-L38)
- [backend/reports/reconcile.py:100-130](file://backend/reports/reconcile.py#L100-L130)

## 何时使用纯 SQL 而非 SQLAlchemy 表达式

### 适合继续使用 SQLAlchemy 表达式的场景
- 单表或简单 JOIN 查询。
- 需要 ORM 对象或属性访问的场景。
- 需要统一使用 `account_id` 过滤、分页、排序的场景。
- 需要复用现有筛选入口,例如 `_purchase_order_query`、`_sale_order_query`。

### 适合改用纯 SQL 的场景
- 复杂聚合涉及多层窗口函数、条件聚合、交叉连接。
- 需要直接利用数据库原生优化器特性,例如特定索引提示、物化视图。
- SQLAlchemy 生成的 SQL 可读性差且难以调试。
- 报表查询需要固定 SQL 口径,避免 ORM 表达式演化导致口径漂移。
- 大量历史数据迁移或批处理任务。

### 仓库中的信号
- `reports.get_overview` 中使用 `sqlcase` 和 `sqlfunc.abs` 处理 StockMove 净值,说明当条件聚合较复杂时,可以直接引入 SQLAlchemy 的函数表达式。
- `orders.sum_purchase_order_total_price` 直接使用 `with_entities(sqlfunc.coalesce(sqlfunc.sum(...)))`,说明合计查询可以绕过分页模型,直接走 SQL 聚合。
- `personal.py` 中多处使用 `sqlfunc.sum` 和 `group_by`,体现聚合查询优先在 SQL 层完成。
- `reconcile.py` 中的独立 SQL 查询直接使用 `db.query(func.sum(...))`,避免复用可能存在 bug 的 snapshot 方法。

**章节来源**
- [backend/crud/reports.py:1-131](file://backend/crud/reports.py#L1-L131)
- [backend/crud/orders.py:1-167](file://backend/crud/orders.py#L1-L167)
- [backend/crud/personal.py:1-135](file://backend/crud/personal.py#L1-L135)
- [backend/reports/reconcile.py:140-180](file://backend/reports/reconcile.py#L140-L180)

## 依赖关系分析

```mermaid
graph TD
    Base["base.py"] --> Models["models.py"]
    Products["products.py"] --> Base
    Products --> Models
    Orders["orders.py"] --> Base
    Orders --> Models
    Invoices["invoices.py"] --> Models
    InvoiceLinkage["invoice_linkage.py"] --> Models
    Intake["intake.py"] --> Models
    IntakeBusiness["intake_business.py"] --> Intake
    InventoryClassification["inventory_classification.py"] --> Models
    Personal["personal.py"] --> Models
    PersonalAdvances["personal_advances.py"] --> Models
    TaxEvidence["tax_evidence.py"] --> Models
    Reconciliations["reconciliations.py"] --> InvoiceLinkage
    Reconciliations --> Models
    Logs["logs.py"] --> Models
    Reports["reports.py"] --> Products
    Reports --> Models
    Reconcile["reconcile.py"] --> Engine["engine.py"]
    Reconcile --> Definitions["definitions/*"]
    FinancialRouter["financial_reports.py"] --> Reconcile
    FinancialRouter --> Engine
    Init["__init__.py"] --> Base
    Init --> Products
    Init --> Partners["partners.py"]
    Init --> Orders
    Init --> Invoices
    Init --> Personal
    Init --> PersonalAdvances
    Init --> Logs
    Init --> Reports
```

**图表来源**
- [backend/crud/base.py:1-133](file://backend/crud/base.py#L1-L133)
- [backend/crud/products.py:1-100](file://backend/crud/products.py#L1-L100)
- [backend/crud/orders.py:1-167](file://backend/crud/orders.py#L1-L167)
- [backend/crud/invoices.py:1-41](file://backend/crud/invoices.py#L1-L41)
- [backend/crud/invoice_linkage.py:1-119](file://backend/crud/invoice_linkage.py#L1-L119)
- [backend/crud/intake.py:1-49](file://backend/crud/intake.py#L1-L49)
- [backend/crud/intake_business.py:1-22](file://backend/crud/intake_business.py#L1-L22)
- [backend/crud/inventory_classification.py:1-19](file://backend/crud/inventory_classification.py#L1-L19)
- [backend/crud/personal.py:1-135](file://backend/crud/personal.py#L1-L135)
- [backend/crud/personal_advances.py:1-122](file://backend/crud/personal_advances.py#L1-L122)
- [backend/crud/tax_evidence.py:1-12](file://backend/crud/tax_evidence.py#L1-L12)
- [backend/crud/reconciliations.py:1-244](file://backend/crud/reconciliations.py#L1-L244)
- [backend/crud/logs.py:1-19](file://backend/crud/logs.py#L1-L19)
- [backend/crud/reports.py:1-131](file://backend/crud/reports.py#L1-L131)
- [backend/crud/__init__.py:1-53](file://backend/crud/__init__.py#L1-L53)
- [backend/reports/reconcile.py:1-120](file://backend/reports/reconcile.py#L1-L120)
- [backend/routers/financial_reports.py:1-100](file://backend/routers/financial_reports.py#L1-L100)

## 故障排查指南

### 问题一:提交失败或数据未持久化
- 检查调用方是否使用 `unit_of_work(db)`。
- 确认 CRUD 函数中没有手动调用 `commit()` 或 `rollback()`。
- 确认 `db.refresh()` 放在 UOW 块外执行,因为注释明确指出 refresh 需要在 commit 之后。

**章节来源**
- [backend/uow.py:1-38](file://backend/uow.py#L1-L38)

### 问题二:对账明细中部分订单缺少发票标记
- 检查是否在明细循环中对每个订单调用 `linkage_has_invoice`。
- 如果订单数量较大,考虑改为先批量拉取发票关联,再用 Python 集合判断。
- 确认 `order_type` 传参符合 `INVOICE_LINK_ORDER_TYPE_VALUES`。

**章节来源**
- [backend/crud/reconciliations.py:201-244](file://backend/crud/reconciliations.py#L201-L244)
- [backend/crud/invoice_linkage.py:1-119](file://backend/crud/invoice_linkage.py#L1-L119)

### 问题三:库存数量为负或预警不准确
- 检查商品是否启用库存跟踪 `track_inventory_l3`。
- 检查 StockMove 的 `quantity_l1` 是否符合业务规则。
- 核对 `min_stock_l3` 配置是否正确。

**章节来源**
- [backend/crud/products.py:1-100](file://backend/crud/products.py#L1-L100)

### 问题四:订单合计与列表分页不一致
- 确认合计函数没有使用分页切片。
- 确认列表与合计共用同一筛选入口,例如 `_purchase_order_query`、`_sale_order_query`。

**章节来源**
- [backend/crud/orders.py:1-167](file://backend/crud/orders.py#L1-L167)

### 问题五:趋势报表缓慢
- 检查 `get_trend` 是否按天循环查询。
- 考虑改为单次 SQL 聚合,按日期分组计算采购金额与销售金额。

**章节来源**
- [backend/crud/reports.py:1-131](file://backend/crud/reports.py#L1-L131)

### 问题六:对账出现假差异
- 检查是否使用了旧的按前缀剔键逻辑,应改用 `values_for_reconcile` 按报表定义声明的字段判定。
- 确认报表定义中包含了所有需要参与对账的字段,包括以下划线开头的中间字段。
- 检查差异是否在 `RECONCILE_TOLERANCE` 容忍度内,两条独立取数路径各有舍入。
- 确认对账时使用 invoice 口径作为基准,避免因 source_mode 不同导致嵌套结构。

**章节来源**
- [backend/reports/reconcile.py:100-130](file://backend/reports/reconcile.py#L100-L130)
- [backend/routers/financial_reports.py:30-50](file://backend/routers/financial_reports.py#L30-L50)

## 结论
`backend/crud` 的核心价值在于提供一致、可复用、可审计的数据读取能力。它不是事务边界,也不是完整领域服务,而是"查询契约"的承载者。报表查询则在此基础上叠加聚合、关联与展示逻辑。双路径对账引擎提供了独立于报表引擎的第二条取数路径,用于发现 bug 并确保计算准确性。

维护时应坚持以下原则:
- CRUD 层只做 `db.flush()`,由 Unit of Work 负责提交。
- 只读查询优先使用 SQLAlchemy 表达式;复杂聚合可引入 SQL 函数表达式。
- 批量场景优先使用批量查询,避免 N+1。
- 金额计算必须使用 Decimal 与量化函数。
- 新报表函数应放在语义最接近的模块,并在 `__init__.py` 中重新导出。
- 对账、趋势、概览等高成本查询要定期评估性能,必要时重构为单次 SQL 聚合。
- 对账取数使用 `values_for_reconcile` 按报表定义声明的字段判定,避免以下划线开头的中间字段被误剔除。