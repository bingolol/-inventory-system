# Golden 测试

<cite>
**本文引用的文件**   
- [golden_helpers.py](file://tests/golden/golden_helpers.py)
- [independent_accounting_engine.py](file://tests/golden/independent_accounting_engine.py)
- [test_golden_v2_compliance.py](file://tests/golden/test_golden_v2_compliance.py)
- [test_golden_full_cycle.py](file://tests/golden/test_golden_full_cycle.py)
- [test_golden_002_returns.py](file://tests/golden/test_golden_002_returns.py)
- [test_golden_003_fixed_asset.py](file://tests/golden/test_golden_003_fixed_asset.py)
- [test_golden_004_advance.py](file://tests/golden/test_golden_004_advance.py)
- [test_golden_005_small_scale.py](file://tests/golden/test_golden_005_small_scale.py)
- [test_golden_006_expense_reversal.py](file://tests/golden/test_golden_006_expense_reversal.py)
- [test_golden_007_bank_reconcile.py](file://tests/golden/test_golden_007_bank_reconcile.py)
- [test_golden_007_multicurrency.py](file://tests/golden/test_golden_007_multicurrency.py)
- [test_golden_008_tax_surcharge.py](file://tests/golden/test_golden_008_tax_surcharge.py)
</cite>

## 目录
1. [引言](#引言)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [详细组件分析](#详细组件分析)
6. [依赖关系分析](#依赖关系分析)
7. [基准文件与快照维护](#基准文件与快照维护)
8. [典型场景测试结构](#典型场景测试结构)
9. [性能与稳定性考虑](#性能与稳定性考虑)
10. [故障排查指南](#故障排查指南)
11. [结论](#结论)

## 引言
Golden 测试是本项目中用于保障财务输出稳定性的“黄金断言”测试。它的核心思想不是直接断言数据库内部表或凭证行，而是通过两条相互独立的路径推导同一组业务事实：
- 路径一：被测系统通过 HTTP 报表接口输出资产负债表、利润表等财务结果。
- 路径二：独立的纯 Python 计算引擎根据同一组业务事实重新计算预期值。

如果两者在关键财务指标上相等（允许极小金额容差），则认为系统在对应业务周期内保持了正确的会计处理逻辑。该机制特别适用于退货、固定资产折旧、预收款/个人垫付、小规模纳税人、费用冲销、银行对账、多币种限制、附加税以及全周期合规性等高价值财务场景。

## 项目结构
Golden 测试集中在 `tests/golden` 目录下，主要包含三类文件：
- 公共工具：`golden_helpers.py`，提供隔离的临时 SQLite 引擎和 API 响应 ID 提取工具。
- 独立计算引擎：`independent_accounting_engine.py`，实现不依赖后端代码的期望值计算。
- 场景测试用例：每个 `.py` 文件覆盖一个或多个财务主题，如退货、固定资产、预收款、小规模纳税人、费用冲销、银行对账、多币种、附加税、全周期、合规性等。

```mermaid
graph TB
    subgraph "Golden 测试目录"
        GH["golden_helpers.py"]
        IAE["independent_accounting_engine.py"]
        T1["test_golden_v2_compliance.py"]
        T2["test_golden_full_cycle.py"]
        T3["test_golden_002_returns.py"]
        T4["test_golden_003_fixed_asset.py"]
        T5["test_golden_004_advance.py"]
        T6["test_golden_005_small_scale.py"]
        T7["test_golden_006_expense_reversal.py"]
        T8["test_golden_007_bank_reconcile.py"]
        T9["test_golden_007_multicurrency.py"]
        T10["test_golden_008_tax_surcharge.py"]
    end

    T1 --> GH
    T2 --> GH
    T3 --> GH
    T4 --> GH
    T5 --> GH
    T6 --> GH
    T7 --> GH
    T8 --> GH
    T9 --> GH
    T10 --> GH

    T1 --> IAE
    T2 --> IAE
    T3 --> IAE
    T4 --> IAE
    T5 --> IAE
    T6 --> IAE
    T7 --> IAE
    T8 --> IAE
    T9 --> GH
    T10 --> IAE
```

**图表来源** 
- [golden_helpers.py:1-41](file://tests/golden/golden_helpers.py#L1-L41)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)
- [test_golden_v2_compliance.py:1-200](file://tests/golden/test_golden_v2_compliance.py#L1-L200)
- [test_golden_full_cycle.py:1-200](file://tests/golden/test_golden_full_cycle.py#L1-L200)
- [test_golden_002_returns.py:1-200](file://tests/golden/test_golden_002_returns.py#L1-L200)
- [test_golden_003_fixed_asset.py:1-120](file://tests/golden/test_golden_003_fixed_asset.py#L1-L120)
- [test_golden_004_advance.py:1-149](file://tests/golden/test_golden_004_advance.py#L1-L149)
- [test_golden_005_small_scale.py:1-192](file://tests/golden/test_golden_005_small_scale.py#L1-L192)
- [test_golden_006_expense_reversal.py:1-166](file://tests/golden/test_golden_006_expense_reversal.py#L1-L166)
- [test_golden_007_bank_reconcile.py:1-141](file://tests/golden/test_golden_007_bank_reconcile.py#L1-L141)
- [test_golden_007_multicurrency.py:1-69](file://tests/golden/test_golden_007_multicurrency.py#L1-L69)
- [test_golden_008_tax_surcharge.py:1-200](file://tests/golden/test_golden_008_tax_surcharge.py#L1-L200)

**章节来源**
- [golden_helpers.py:1-41](file://tests/golden/golden_helpers.py#L1-L41)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)
- [test_golden_v2_compliance.py:1-200](file://tests/golden/test_golden_v2_compliance.py#L1-L200)
- [test_golden_full_cycle.py:1-200](file://tests/golden/test_golden_full_cycle.py#L1-L200)
- [test_golden_002_returns.py:1-200](file://tests/golden/test_golden_002_returns.py#L1-L200)
- [test_golden_003_fixed_asset.py:1-120](file://tests/golden/test_golden_003_fixed_asset.py#L1-L120)
- [test_golden_004_advance.py:1-149](file://tests/golden/test_golden_004_advance.py#L1-L149)
- [test_golden_005_small_scale.py:1-192](file://tests/golden/test_golden_005_small_scale.py#L1-L192)
- [test_golden_006_expense_reversal.py:1-166](file://tests/golden/test_golden_006_expense_reversal.py#L1-L166)
- [test_golden_007_bank_reconcile.py:1-141](file://tests/golden/test_golden_007_bank_reconcile.py#L1-L141)
- [test_golden_007_multicurrency.py:1-69](file://tests/golden/test_golden_007_multicurrency.py#L1-L69)
- [test_golden_008_tax_surcharge.py:1-200](file://tests/golden/test_golden_008_tax_surcharge.py#L1-L200)

## 核心组件
Golden 测试由三个关键部分组成：

| 组件 | 职责 | 关键行为 |
|---|---|---|
| `golden_helpers.make_engine` | 创建独立临时 SQLite 引擎 | 为每个测试文件生成唯一临时数据库，避免共享状态 |
| `golden_helpers._get_id` | 从多种 API 响应格式中提取实体 ID | 支持 `entity_id`、`id`、嵌套 `entity.data.id` 等结构 |
| `independent_accounting_engine.calculate` | 根据业务事实计算预期财务报表 | 使用 `Facts`、`Purchase`、`Sale`、`FixedAsset`、`Expense`、`CashFlow`、`EmployeeFundedExpense`、`TaxesAndSurcharges` 等数据类构建期望值 |

这些组件共同构成“输入事实 → 独立引擎 → 预期报表 → 对比系统报表”的闭环。

**章节来源**
- [golden_helpers.py:1-41](file://tests/golden/golden_helpers.py#L1-L41)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)

## 架构总览
Golden 测试的整体流程可以抽象为三层：

| 层级 | 含义 | 验证方式 |
|---|---|---|
| L1 | 业务事实 | 通过 HTTP 接口创建银行账户、期初余额、商品、供应商、客户、发票、付款、收款、固定资产、费用、月结等业务数据 |
| L2 | 独立计算期望值 | 调用 `independent_accounting_engine.calculate(Facts(...))` 得到预期资产负债表和利润表 |
| L3 | 系统报表输出 | 调用 `/api/financial-reports/balance-sheet` 和 `/api/financial-reports/income-statement`，并与 L2 期望值比较 |

```mermaid
sequenceDiagram
    participant Test as "Golden 测试用例"
    participant Client as "HTTP 客户端"
    participant App as "被测应用"
    participant DB as "临时 SQLite 数据库"
    participant Engine as "独立计算引擎"
    
    Test->>Test: "构造 L1 业务事实"
    Test->>Client: "发起 POST/GET 请求"
    Client->>App: "调用业务接口"
    App->>DB: "写入业务数据"
    DB-->>App: "返回持久化结果"
    App-->>Client: "返回 HTTP 响应"
    
    Test->>Engine: "calculate(Facts)"
    Engine-->>Test: "ExpectedReports"
    
    Test->>Client: "GET 财务报表接口"
    Client->>App: "读取报表"
    App-->>Client: "返回资产负债表/利润表"
    Client-->>Test: "实际报表数据"
    
    Test->>Test: "比较实际与期望<br/>容差 ≤ 0.05"
```

**图表来源**
- [test_golden_v2_compliance.py:1-200](file://tests/golden/test_golden_v2_compliance.py#L1-L200)
- [test_golden_full_cycle.py:1-200](file://tests/golden/test_golden_full_cycle.py#L1-L200)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)

## 详细组件分析

### 公共工具：`golden_helpers.py`
该模块只保留与后端完全解耦的工具函数，避免测试耦合到内部数据结构。

- `make_engine()`：
  - 在系统临时目录创建以 UUID 命名的 SQLite 文件。
  - 返回 SQLAlchemy 引擎和 Session 工厂。
  - 保证每个测试文件拥有独立数据库实例。
- `_get_id(resp, label="")`：
  - 兼容多种响应体结构。
  - 优先取顶层 `entity_id` 或 `id`。
  - 回退到 `entity.entity_id`、`entity.id`、`data.id`、`data.entity_id`。
  - 对特殊字段如 `data.advance.id` 做兼容处理。
  - 找不到 ID 时抛出断言错误，便于快速定位响应结构变化。

```mermaid
flowchart TD
    Start(["调用 _get_id"]) --> Parse["解析 JSON 响应"]
    Parse --> TryTop["尝试 entity_id / id"]
    TryTop --> FoundTop{"是否找到？"}
    FoundTop -->|是| ReturnTop["返回顶层 ID"]
    FoundTop -->|否| TryEntity["尝试 entity.entity_id / entity.id"]
    TryEntity --> FoundEntity{"是否找到？"}
    FoundEntity -->|是| ReturnEntity["返回 entity ID"]
    FoundEntity -->|否| TryData["尝试 data.id / data.entity_id"]
    TryData --> FoundData{"是否找到？"}
    FoundData -->|是| ReturnData["返回 data ID"]
    FoundData -->|否| TryAdvance["尝试 data.advance.id"]
    TryAdvance --> FoundAdvance{"是否找到？"}
    FoundAdvance -->|是| ReturnAdvance["返回 advance ID"]
    FoundAdvance -->|否| Fail["断言失败并输出响应摘要"]
```

**图表来源**
- [golden_helpers.py:1-41](file://tests/golden/golden_helpers.py#L1-L41)

**章节来源**
- [golden_helpers.py:1-41](file://tests/golden/golden_helpers.py#L1-L41)

### 独立计算引擎：`independent_accounting_engine.py`
这是 Golden 测试的“预期值引擎”。它不导入后端模块，仅使用 Python 标准库和 `Decimal`，因此可作为会计准则语言版参考实现。

#### 主要数据模型

| 数据类 | 语义 | 关键影响 |
|---|---|---|
| `Purchase` | 采购入库 | 影响存货、应付账款、进项税、银行存款 |
| `Sale` | 销售出库 | 影响收入、应收账款、销项税、银行存款 |
| `Return` | 退货 | 支持采购退货和销售退货；销售退货恢复存货并冲减成本 |
| `FixedAsset` | 固定资产 | 按直线法计提折旧，支持残值率、已计提期数、进项税、现金支付 |
| `Expense` | 期间费用 | 支持挂账和现金支付两种模式 |
| `EmployeeFundedExpense` | 员工垫付 | 支持报销和红冲报销，影响其他应付款和银行存款 |
| `CashFlow` | 收付款事实 | 明确现金流入流出，避免混淆权责发生制与收付实现制 |
| `TaxesAndSurcharges` | 税金及附加 | 城建税、教育费附加、地方教育附加合计 |
| `BalanceSheet` | 资产负债表关键字段 | 资产、负债、权益及勾稽字段 |
| `IncomeStatement` | 利润表关键字段 | 收入、成本、费用、净利润等 |
| `ExpectedReports` | 预期报表封装 | 包含两个报表对象和内部勾稽校验结果 |
| `Facts` | 业务事实输入 | 汇总所有可观测事实供 `calculate` 使用 |

```mermaid
classDiagram
    class Purchase {
        +quantity
        +unit_price
        +tax_rate
    }
    class Sale {
        +quantity
        +unit_price
        +tax_rate
    }
    class Return {
        +direction
        +quantity
        +unit_price
        +unit_cost
        +tax_rate
    }
    class FixedAsset {
        +original_value
        +useful_life_months
        +periods_depreciated
        +tax_rate
        +salvage_rate
        +paid
    }
    class Expense {
        +amount
        +paid
    }
    class EmployeeFundedExpense {
        +amount
        +reimbursed
        +reversed_reimbursement
    }
    class CashFlow {
        +purchase_payment
        +sale_receipt
    }
    class TaxesAndSurcharges {
        +urban_construction
        +education
        +local_education
        +total()
    }
    class BalanceSheet {
        +monetary_funds
        +accounts_receivable
        +inventory
        +fixed_assets_net
        +total_assets
        +total_liabilities
        +total_equity
        +retained_earnings
    }
    class IncomeStatement {
        +revenue
        +cost_of_goods_sold
        +net_profit
        +financial_expenses
        +depreciation_expense
    }
    class Facts {
        +opening_bank
        +opening_paid_in_capital
        +income_tax_rate
        +enable_vat_deduction
        +purchases
        +sales
        +returns
        +fixed_assets
        +expenses
        +employee_funded_expenses
        +cash_flows
        +bank_fees
        +taxes_and_surcharges
    }
    class ExpectedReports {
        +balance_sheet
        +income_statement
        +interlock_ok
        +interlock_messages
    }

    Facts --> Purchase : "包含"
    Facts --> Sale : "包含"
    Facts --> Return : "包含"
    Facts --> FixedAsset : "包含"
    Facts --> Expense : "包含"
    Facts --> EmployeeFundedExpense : "包含"
    Facts --> CashFlow : "包含"
    Facts --> TaxesAndSurcharges : "包含"
    ExpectedReports --> BalanceSheet : "包含"
    ExpectedReports --> IncomeStatement : "包含"
```

**图表来源**
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)

#### 计算入口
`calculate(Facts)` 的核心职责是：
1. 汇总采购、销售、退货对存货、应收应付、税费的影响。
2. 计算固定资产折旧。
3. 确认期间费用和所得税。
4. 汇总现金流量。
5. 生成 `BalanceSheet` 和 `IncomeStatement`。
6. 执行内部勾稽校验，例如资产负债平衡、留存收益与净利润联动等。
7. 返回 `ExpectedReports`，其中 `interlock_ok` 表示独立引擎自身一致性检查是否通过。

```mermaid
flowchart TD
    Start(["输入 Facts"]) --> Normalize["标准化金额<br/>保留两位小数"]
    Normalize --> Trade["处理采购与销售"]
    Trade --> Returns["处理退货"]
    Returns --> Assets["处理固定资产折旧"]
    Assets --> Expenses["处理费用与员工垫付"]
    Expenses --> Taxes["处理增值税、附加税、所得税"]
    Taxes --> Cash["汇总现金流量"]
    Cash --> Reports["生成资产负债表与利润表"]
    Reports --> Interlock["内部勾稽校验"]
    Interlock --> Ok{"校验通过？"}
    Ok -->|是| Output["返回 ExpectedReports"]
    Ok -->|否| Messages["记录 interlock_messages"]
```

**图表来源**
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)

**章节来源**
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)

### 测试用例通用结构
几乎所有 Golden 测试用例都遵循相同生命周期：

1. 使用 `make_engine()` 创建隔离数据库。
2. 通过 `monkeypatch` 替换后端 `database._engine` 和 `SessionLocal`。
3. 调用 `Base.metadata.create_all` 和 `init_db()` 初始化表结构与基础数据。
4. 设置默认账户、纳税人类型、增值税抵扣开关。
5. 覆盖 `app.dependency_overrides[get_db]`，使被测服务使用该临时会话。
6. 使用 pytest 的 `client` 调用业务接口完成 L1 事实。
7. 调用独立引擎计算 L2 期望值。
8. 调用财务报表接口获取 L3 实际值。
9. 使用金额容差（通常为 `Decimal("0.05")`）断言关键指标一致。
10. 清理临时数据库和依赖覆盖。

```mermaid
flowchart TD
    Setup["setup 夹具"] --> Isolate["隔离临时数据库"]
    Isolate --> Init["初始化表与基础账户"]
    Init --> Override["覆盖 get_db 依赖"]
    Override --> Business["执行 L1 业务操作"]
    Business --> Expect["计算 L2 期望值"]
    Expect --> Report["查询 L3 系统报表"]
    Report --> Assert["断言关键财务指标"]
    Assert --> Cleanup["清理依赖与临时数据库"]
```

**图表来源**
- [test_golden_v2_compliance.py:1-200](file://tests/golden/test_golden_v2_compliance.py#L1-L200)
- [test_golden_full_cycle.py:1-200](file://tests/golden/test_golden_full_cycle.py#L1-L200)
- [test_golden_002_returns.py:1-200](file://tests/golden/test_golden_002_returns.py#L1-L200)
- [test_golden_005_small_scale.py:1-192](file://tests/golden/test_golden_005_small_scale.py#L1-L192)

**章节来源**
- [test_golden_v2_compliance.py:1-200](file://tests/golden/test_golden_v2_compliance.py#L1-L200)
- [test_golden_full_cycle.py:1-200](file://tests/golden/test_golden_full_cycle.py#L1-L200)
- [test_golden_002_returns.py:1-200](file://tests/golden/test_golden_002_returns.py#L1-L200)
- [test_golden_005_small_scale.py:1-192](file://tests/golden/test_golden_005_small_scale.py#L1-L192)

## 依赖关系分析

```mermaid
graph LR
    GH["golden_helpers.py"] --> TH["测试用例"]
    IAE["independent_accounting_engine.py"] --> TH
    TH --> API["财务与业务接口"]
    API --> RPT["财务报表接口"]
    RPT --> Compare["与独立引擎期望值比较"]
```

- `golden_helpers.py` 被所有 Golden 测试复用，但只负责基础设施，不参与财务逻辑。
- `independent_accounting_engine.py` 被多数 Golden 测试引用作为期望值来源。
- `test_golden_007_multicurrency.py` 是例外：它不依赖独立引擎，而是断言系统对不支持的多币种输入返回 422，属于“约束型 Golden 测试”。
- 所有 Golden 测试最终都通过 `/api/financial-reports/*` 与独立引擎结果对齐。

**图表来源**
- [golden_helpers.py:1-41](file://tests/golden/golden_helpers.py#L1-L41)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)
- [test_golden_007_multicurrency.py:1-69](file://tests/golden/test_golden_007_multicurrency.py#L1-L69)

**章节来源**
- [golden_helpers.py:1-41](file://tests/golden/golden_helpers.py#L1-L41)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)
- [test_golden_007_multicurrency.py:1-69](file://tests/golden/test_golden_007_multicurrency.py#L1-L69)

## 基准文件与快照维护
Golden 测试与传统“快照比对文件”不同：它没有静态 JSON 基准文件，而是以“业务事实 + 独立引擎 + 报表接口”的动态快照为核心。维护时应关注以下边界：

| 维护目标 | 如何判断需要更新 | 建议操作 |
|---|---|---|
| 业务规则变更 | 独立引擎预期值发生变化 | 先更新 `independent_accounting_engine.py`，再同步修正测试用例中的 `Facts` |
| 财务报表字段变更 | L3 断言因字段名或结构变化失败 | 检查报表接口返回值，并在测试中调整断言字段 |
| 接口响应结构变更 | `_get_id` 无法提取 ID | 扩展 `golden_helpers._get_id` 的兼容逻辑 |
| 多币种策略变更 | 原本拒绝的请求变为接受 | 将 `test_golden_007_multicurrency.py` 从约束测试改为正常 Golden 测试 |
| 税务政策变更 | 附加税、增值税、所得税逻辑变化 | 更新 `TaxesAndSurcharges`、`Facts` 和对应测试事实 |
| 容差策略变更 | 浮点舍入导致不稳定 | 评估是否调整 `tol = Decimal("0.05")`，但需谨慎，避免掩盖真实差异 |

维护顺序建议：
1. 先确认业务事实是否正确。
2. 再确认独立引擎是否符合会计准则。
3. 最后确认系统报表接口是否输出预期字段。
4. 若三者不一致，优先修复系统实现；只有会计准则理解发生变化时才修改独立引擎。

**章节来源**
- [golden_helpers.py:1-41](file://tests/golden/golden_helpers.py#L1-L41)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)
- [test_golden_007_multicurrency.py:1-69](file://tests/golden/test_golden_007_multicurrency.py#L1-L69)

## 典型场景测试结构

### 退货与红冲
- 测试文件：[test_golden_002_returns.py](file://tests/golden/test_golden_002_returns.py)
- 覆盖范围：采购退货、销售出库、进项认证、付款、收款、费用、固定资产、月结。
- 重点断言：资产负债表资产总计、负债合计、权益合计、货币资金、存货、固定资产净值、应付账款、应交所得税、留存收益。
- 独立引擎输入：`Purchase`、`Sale`、`Return(direction="purchase")`、`FixedAsset`、`Expense(paid=True)`、`CashFlow`。

**章节来源**
- [test_golden_002_returns.py:1-200](file://tests/golden/test_golden_002_returns.py#L1-L200)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)

### 固定资产全流程
- 测试文件：[test_golden_003_fixed_asset.py](file://tests/golden/test_golden_003_fixed_asset.py)
- 覆盖范围：固定资产入账、两期月结、累计折旧、净值、利润表营业收入与净利润。
- 关键点：`FixedAsset(periods_depreciated=PERIODS, salvage_rate=SALVAGE)` 模拟跨期折旧。

**章节来源**
- [test_golden_003_fixed_asset.py:1-120](file://tests/golden/test_golden_003_fixed_asset.py#L1-L120)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)

### 预收款与个人垫付
- 测试文件：[test_golden_004_advance.py](file://tests/golden/test_golden_004_advance.py)
- 覆盖范围：个人垫付创建、部分偿还、红冲偿还、全额偿还、月结。
- 关键点：`EmployeeFundedExpense(amount, reimbursed, reversed_reimbursement)` 表达“垫付 → 报销 → 红冲报销”的净效果。

**章节来源**
- [test_golden_004_advance.py:1-149](file://tests/golden/test_golden_004_advance.py#L1-L149)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)

### 小规模纳税人
- 测试文件：[test_golden_005_small_scale.py](file://tests/golden/test_golden_005_small_scale.py)
- 覆盖范围：小规模纳税人买卖、不可抵扣增值税、普通发票、价税合并输入。
- 重要限制：注释明确指出该测试未覆盖季度销售额免征增值税场景；独立引擎在 `enable_vat_deduction=False` 时 `vat_payable_l1` 恒为 0，不能自动发现系统错误计提增值税的问题。

**章节来源**
- [test_golden_005_small_scale.py:1-192](file://tests/golden/test_golden_005_small_scale.py#L1-L192)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)

### 费用冲销
- 测试文件：[test_golden_006_expense_reversal.py](file://tests/golden/test_golden_006_expense_reversal.py)
- 覆盖范围：管理费用、销售费用、财务费用的挂账、付款、费用红冲、付款红冲、月结。
- 重点断言：费用冲销后仍应正确反映管理费用、货币资金、留存收益和净利润。

**章节来源**
- [test_golden_006_expense_reversal.py:1-166](file://tests/golden/test_golden_006_expense_reversal.py#L1-L166)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)

### 银行对账
- 测试文件：[test_golden_007_bank_reconcile.py](file://tests/golden/test_golden_007_bank_reconcile.py)
- 覆盖范围：导入银行对账单、执行对账、生成入账凭证、确认调节表、月结。
- 重点断言：财务费用必须来自银行手续费，且资产负债表与利润表保持一致。

**章节来源**
- [test_golden_007_bank_reconcile.py:1-141](file://tests/golden/test_golden_007_bank_reconcile.py#L1-L141)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)

### 多币种限制
- 测试文件：[test_golden_007_multicurrency.py](file://tests/golden/test_golden_007_multicurrency.py)
- 覆盖范围：美元银行账户创建、美元费用创建均被拒绝；人民币账户仍可创建。
- 设计意图：当前系统未实现多币种，因此不允许“双接受 200/422”，必须明确拒绝外币输入。

**章节来源**
- [test_golden_007_multicurrency.py:1-69](file://tests/golden/test_golden_007_multicurrency.py#L1-L69)

### 附加税
- 测试文件：[test_golden_008_tax_surcharge.py](file://tests/golden/test_golden_008_tax_surcharge.py)
- 覆盖范围：增值税、附加税、固定资产进项税、增值税申报、附加税录入、月结。
- 关键点：`TaxesAndSurcharges` 同时传入城建税、教育费附加、地方教育附加，并验证增值税申报结果与独立引擎一致。

**章节来源**
- [test_golden_008_tax_surcharge.py:1-200](file://tests/golden/test_golden_008_tax_surcharge.py#L1-L200)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)

### 全周期与合规性
- 测试文件：
  - [test_golden_full_cycle.py](file://tests/golden/test_golden_full_cycle.py)
  - [test_golden_v2_compliance.py](file://tests/golden/test_golden_v2_compliance.py)
- 覆盖范围：完整业务周期、采购销售、退货、付款收款、固定资产、费用、月结、准则合规性断言。
- 特点：更接近真实企业流水，适合作为回归主链路测试。

**章节来源**
- [test_golden_full_cycle.py:1-200](file://tests/golden/test_golden_full_cycle.py#L1-L200)
- [test_golden_v2_compliance.py:1-200](file://tests/golden/test_golden_v2_compliance.py#L1-L200)

## 性能与稳定性考虑
- 每个 Golden 测试使用独立临时 SQLite 文件，避免并发干扰，但会增加磁盘 IO 开销。
- 测试通过 `monkeypatch` 替换数据库依赖，避免启动真实后端服务，提升隔离性和可重复性。
- 金额比较使用 `Decimal` 和固定容差，减少浮点数误差带来的不稳定。
- 不建议把 Golden 测试当作单元测试；它们更适合运行在稳定的发布前阶段，因为会触发完整业务流程。

[本节为通用指导，不直接分析具体文件]

## 故障排查指南

| 现象 | 可能原因 | 排查步骤 |
|---|---|---|
| `_get_id` 断言失败 | API 响应结构变化 | 查看失败响应的 JSON，扩展 `golden_helpers._get_id` 分支 |
| 独立引擎 `interlock_ok` 为假 | 业务事实自洽性不成立 | 检查 `Facts` 中输入金额、税率、收付款是否匹配 |
| 资产负债表不平 | 系统侧借贷不平衡 | 分别核对 L1 业务事实和 L2 独立计算逻辑 |
| 报表字段缺失 | 报表接口输出变化 | 打印 L3 实际响应，更新测试断言字段 |
| 多币种测试意外通过 | 系统新增多币种能力 | 将约束测试升级为正常 Golden 测试，并补充预期值 |
| 小规模纳税人 VAT 异常未被发现 | 测试未覆盖免征场景 | 单独编写小规模纳税人免征增值税专项测试 |
| 附件税金额不一致 | 附加税录入或减半规则变化 | 检查 `TaxesAndSurcharges` 和账户配置 |

**章节来源**
- [golden_helpers.py:1-41](file://tests/golden/golden_helpers.py#L1-L41)
- [independent_accounting_engine.py:1-200](file://tests/golden/independent_accounting_engine.py#L1-L200)
- [test_golden_005_small_scale.py:1-192](file://tests/golden/test_golden_005_small_scale.py#L1-L192)
- [test_golden_007_multicurrency.py:1-69](file://tests/golden/test_golden_007_multicurrency.py#L1-L69)
- [test_golden_008_tax_surcharge.py:1-200](file://tests/golden/test_golden_008_tax_surcharge.py#L1-L200)

## 结论
Golden 测试在本项目中承担的是“财务输出契约”角色：它以业务事实为输入，以独立计算引擎为期望值，以财务报表接口为被测输出，形成一条可审计、可回归、可解释的财务质量防线。维护 Golden 测试时，应优先保证业务事实清晰、独立引擎准确、接口输出稳定；任何断言失败都应追溯到具体会计科目、税额、现金流或报表字段，而不是简单放宽容差或跳过测试。这样，退货、固定资产、预收款、小规模纳税人、费用冲销、银行对账、多币种限制、附加税、全周期和合规性等关键财务场景才能得到持续保障。