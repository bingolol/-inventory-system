# 银行、资产、个人财务与项目 API

<cite>
**本文引用的文件**   
- [backend/main.py](file://backend/main.py)
- [backend/engine_bank_reconcile.py](file://backend/engine_bank_reconcile.py)
- [backend/engine_fixed_asset.py](file://backend/engine_fixed_asset.py)
- [backend/engine_journal.py](file://backend/engine_journal.py)
- [backend/finance_integration.py](file://backend/finance_integration.py)
- [backend/schemas/bank.py](file://backend/schemas/bank.py)
- [backend/schemas/personal_advances.py](file://backend/schemas/personal_advances.py)
- [backend/schemas/project.py](file://backend/schemas/project.py)
- [backend/schemas/receipt.py](file://backend/schemas/receipt.py)
- [backend/schemas/payment.py](file://backend/schemas/payment.py)
- [backend/routers/bank_transactions.py](file://backend/routers/bank_transactions.py)
- [backend/routers/fixed_assets.py](file://backend/routers/fixed_assets.py)
- [backend/routers/personal_advances.py](file://backend/routers/personal_advances.py)
- [backend/routers/projects.py](file://backend/routers/projects.py)
- [backend/routers/reconciliations.py](file://backend/routers/reconciliations.py)
- [backend/routers/payments.py](file://backend/routers/payments.py)
- [backend/routers/receipts.py](file://backend/routers/receipts.py)
- [backend/commands/bank_commands.py](file://backend/commands/bank_commands.py)
- [backend/commands/fixed_asset_commands.py](file://backend/commands/fixed_asset_commands.py)
- [backend/commands/personal_advance_commands.py](file://backend/commands/personal_advance_commands.py)
- [backend/commands/project_transfer_commands.py](file://backend/commands/project_transfer_commands.py)
- [backend/models_bank.py](file://backend/models_bank.py)
- [backend/models_facts.py](file://backend/models_facts.py)
</cite>

## 目录
1. [引言](#引言)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [详细接口说明](#详细接口说明)
6. [依赖关系分析](#依赖关系分析)
7. [性能与一致性](#性能与一致性)
8. [故障排查](#故障排查)
9. [结论](#结论)

## 引言
本文件为“银行、资产、个人财务与项目管理”相关 API 的权威业务文档。目标读者包括：使用 REST API 对接系统的后端开发者、通过前端界面操作的业务人员，以及负责财务对账、资产折旧、个人借款核销和项目成本归集的财务人员。

系统以 FastAPI 提供 REST 接口，将银行账户、银行流水、固定资产、个人收支、个人借款、项目费用等域模型映射到请求和响应对象；所有记账结果统一进入会计引擎生成凭证分录，并写入总账、明细账、现金流量表和辅助核算维度（如项目、个人、供应商、客户）。

## 项目结构
与本文相关的后端代码主要分布在以下位置：
- API 路由层：`backend/routers` 中暴露 `/api/bank-transactions`、`/api/bank-accounts`、`/api/fixed-assets`、`/api/personal-advances`、`/api/projects`、`/api/payments`、`/api/receipts`、`/api/reconciliations` 等端点。
- 领域引擎：`backend/engine_*` 实现银行对账、固定资产、凭证分录、财务集成等核心规则。
- 数据模型：`backend/models_bank.py`、`backend/models_facts.py` 描述账户、流水、事实、辅助核算等持久化结构。
- 命令层：`backend/commands/*_commands.py` 封装跨多个模型的复杂业务流程，如银行流水导入、资产计提折旧、个人借款核销、项目成本归集。
- 模式定义：`backend/schemas/*` 定义 HTTP 请求和响应的字段约束。
- 应用入口：`backend/main.py` 注册中间件、异常处理器，并集中挂载路由。

```mermaid
graph TB
    Client["客户端<br/>浏览器或调用方"] --> Router["FastAPI 路由层<br/>bank_transactions / fixed_assets / personal_advances / projects"]
    Router --> Command["命令层<br/>bank_commands / fixed_asset_commands / personal_advance_commands / project_transfer_commands"]
    Command --> EngineBank["银行引擎<br/>engine_bank_reconcile"]
    Command --> EngineAsset["资产引擎<br/>engine_fixed_asset"]
    Command --> EngineJournal["凭证引擎<br/>engine_journal"]
    EngineJournal --> FinanceInt["财务集成<br/>finance_integration"]
    EngineJournal --> Models["数据模型<br/>models_bank / models_facts"]
    FinanceInt --> Ledger["总账与报表"]
```

**图示来源**
- [backend/main.py:201-450](file://backend/main.py#L201-L450)
- [backend/engine_journal.py:1-200](file://backend/engine_journal.py#L1-L200)
- [backend/engine_bank_reconcile.py:1-200](file://backend/engine_bank_reconcile.py#L1-L200)
- [backend/engine_fixed_asset.py:1-200](file://backend/engine_fixed_asset.py#L1-L200)
- [backend/finance_integration.py:1-200](file://backend/finance_integration.py#L1-L200)

**章节来源**
- [backend/main.py:201-450](file://backend/main.py#L201-L450)

## 核心组件
- 银行账户与银行流水：用于维护企业银行账户余额、记录外部交易流水，并为银行对账提供待匹配数据。
- 银行对账引擎：根据金额、方向、日期、摘要、票据号、关联单号等条件匹配内部账务与外部流水，生成对账结果。
- 固定资产引擎：管理资产卡片、原值、残值率、使用寿命、折旧方法，并按月或按日计提折旧与摊销。
- 个人借款与个人收支：记录员工或其他个人的借款、还款、垫付、报销和个人收支流水。
- 项目成本归集：将采购、费用、人工、间接费用等归集到项目，形成项目成本和项目利润基础。
- 凭证引擎与财务集成：把业务事实转换为会计分录，更新科目余额、辅助核算维度、现金流量表，并与总账对接。

**章节来源**
- [backend/engine_bank_reconcile.py:1-200](file://backend/engine_bank_reconcile.py#L1-L200)
- [backend/engine_fixed_asset.py:1-200](file://backend/engine_fixed_asset.py#L1-L200)
- [backend/engine_journal.py:1-200](file://backend/engine_journal.py#L1-L200)
- [backend/finance_integration.py:1-200](file://backend/finance_integration.py#L1-L200)

## 架构总览
系统采用“路由层 → 命令层 → 领域引擎 → 数据模型/总账”的分层结构：
1. 路由层接收 HTTP 请求，做参数校验和权限检查。
2. 命令层协调多模型操作，完成事务性业务逻辑。
3. 领域引擎实现具体会计规则和匹配算法。
4. 凭证引擎生成借贷分录，更新总账、辅助核算和现金流量。
5. 数据模型持久化业务事实、流水、对账结果、资产卡片和项目成本。

```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant Router as "路由层"
    participant Cmd as "命令层"
    participant Eng as "领域引擎"
    participant Journal as "凭证引擎"
    participant DB as "数据库"

    Client->>Router: "提交银行流水/资产折旧/个人借款/项目费用"
    Router->>Cmd: "校验并调用业务命令"
    Cmd->>Eng: "执行银行对账/折旧/核销/归集"
    Eng-->>Cmd: "返回业务结果"
    Cmd->>Journal: "生成会计分录"
    Journal->>DB: "写入凭证、总账、辅助核算"
    Cmd-->>Router: "返回成功或错误信息"
    Router-->>Client: "HTTP 响应"
```

**图示来源**
- [backend/main.py:201-450](file://backend/main.py#L201-L450)
- [backend/engine_journal.py:1-200](file://backend/engine_journal.py#L1-L200)

## 详细接口说明

### 银行账户接口
- 典型路径：`/api/bank-accounts`
- 职责：创建、查询、更新银行账户，维护账户编号、开户行、币种、初始余额、状态等。
- 常用请求字段：
  - `account_id`：账户编号。
  - `bank_name`：开户行名称。
  - `currency`：币种。
  - `initial_balance`：期初余额。
  - `status`：账户状态。
- 常用响应字段：
  - `id`：记录主键。
  - `account_id`：账户编号。
  - `bank_name`：开户行。
  - `currency`：币种。
  - `balance`：当前余额。
  - `status`：状态。
  - `created_at`：创建时间。
- 业务规则：
  - 账户编号应唯一，重复创建会触发唯一冲突错误。
  - 初始余额会影响后续流水对账和总账期初。
  - 禁用账户不应再产生新流水。

**章节来源**
- [backend/main.py:201-450](file://backend/main.py#L201-L450)
- [backend/models_bank.py:1-200](file://backend/models_bank.py#L1-L200)

### 银行流水接口
- 典型路径：`/api/bank-transactions`
- 职责：导入或登记外部银行流水，作为银行对账的基础数据。
- 常用请求字段：
  - `bank_account_id`：所属银行账户。
  - `transaction_date`：交易日期。
  - `direction`：收入或支出方向。
  - `amount`：金额。
  - `counterparty_name`：交易对方名称。
  - `summary`：摘要或用途。
  - `voucher_no`：票据号或流水号。
  - `related_order_type`：关联业务类型，如付款、收款、费用。
  - `related_order_id`：关联业务单据编号。
  - `flow_category`：现金流分类。
  - `description`：补充说明。
- 常用响应字段：
  - `id`：流水主键。
  - `bank_account_id`：银行账户编号。
  - `transaction_date`：交易日期。
  - `direction`：方向。
  - `amount`：金额。
  - `status`：是否已对账。
  - `reconciled_by`：对账来源或关联记录。
- 业务规则：
  - 同一银行账户内金额必须为正数。
  - 方向影响余额增减：收入增加余额，支出减少余额。
  - 未对账流水参与银行对账匹配；已对账流水通常不应重复匹配。

**章节来源**
- [backend/routers/bank_transactions.py:1-200](file://backend/routers/bank_transactions.py#L1-L200)
- [backend/schemas/bank.py:1-200](file://backend/schemas/bank.py#L1-L200)
- [backend/models_bank.py:1-200](file://backend/models_bank.py#L1-L200)

### 银行对账接口
- 典型路径：`/api/reconciliations` 或与银行模块绑定的对账端点。
- 职责：将银行流水与内部账务进行匹配，标记已对账、差异或未匹配项。
- 常用请求字段：
  - `bank_account_id`：银行账户编号。
  - `business_date`：对账参考日期。
  - `match_rules`：匹配规则，如金额相等、方向相反、摘要相似、票据号一致、关联单号一致。
  - `auto_match`：是否自动匹配。
  - `manual_matches`：人工指定匹配对。
- 常用响应字段：
  - `matched_count`：已匹配数量。
  - `unmatched_items`：未匹配银行流水。
  - `unmatched_book_items`：未匹配内部账务。
  - `errors`：匹配失败原因。
- 匹配逻辑：
  - 优先精确匹配：票据号相同、关联单号相同、金额相同、方向相反。
  - 其次模糊匹配：摘要关键字、交易对方名称近似、日期接近。
  - 最后保留未匹配项供人工处理。
  - 匹配成功后，内部账务状态更新为已对账，并在凭证中体现资金变动。

```mermaid
flowchart TD
    Start["开始银行对账"] --> LoadFlow["加载银行流水"]
    LoadFlow --> FilterAccount["按银行账户过滤"]
    FilterAccount --> CheckAuto{"是否启用自动匹配"}
    CheckAuto -->|是| ExactMatch["精确匹配<br/>票据号/关联单号/金额/方向"]
    CheckAuto -->|否| ManualOnly["仅人工匹配"]
    ExactMatch --> FuzzyMatch["模糊匹配<br/>摘要/对方名称/日期"]
    FuzzyMatch --> MarkMatched["标记已对账"]
    ManualOnly --> MarkMatched
    MarkMatched --> GenerateJournal["生成资金类凭证"]
    GenerateJournal --> UpdateLedger["更新总账与辅助核算"]
    UpdateLedger --> Report["返回对账结果"]
```

**图示来源**
- [backend/engine_bank_reconcile.py:1-200](file://backend/engine_bank_reconcile.py#L1-L200)
- [backend/engine_journal.py:1-200](file://backend/engine_journal.py#L1-L200)

**章节来源**
- [backend/routers/reconciliations.py:1-200](file://backend/routers/reconciliations.py#L1-L200)
- [backend/engine_bank_reconcile.py:1-200](file://backend/engine_bank_reconcile.py#L1-L200)

### 固定资产接口
- 典型路径：`/api/fixed-assets`
- 职责：管理固定资产卡片、启用、停用、报废、盘点、折旧与摊销。
- 常用请求字段：
  - `asset_code`：资产编码。
  - `asset_name`：资产名称。
  - `original_value`：原值。
  - `salvage_rate`：残值率。
  - `useful_life`：使用寿命。
  - `depreciation_method`：折旧方法。
  - `start_date`：启用日期。
  - `status`：资产状态。
- 常用响应字段：
  - `id`：资产主键。
  - `asset_code`：资产编码。
  - `asset_name`：资产名称。
  - `original_value`：原值。
  - `accumulated_depreciation`：累计折旧。
  - `net_value`：净值。
  - `status`：状态。
  - `next_depreciation_date`：下次折旧日期。
- 业务规则：
  - 资产编码唯一。
  - 原值必须大于零。
  - 残值率应在合理范围内。
  - 使用寿命决定折旧期数。
  - 折旧方法影响每月折旧额。
  - 资产停用后不再计提折旧。
  - 报废时冲销原值和累计折旧，差额计入损益。

```mermaid
classDiagram
    class FixedAsset {
        +string asset_code
        +string asset_name
        +decimal original_value
        +decimal salvage_rate
        +int useful_life
        +string depreciation_method
        +date start_date
        +string status
        +decimal accumulated_depreciation
        +decimal net_value
        +compute_depreciation()
        +record_depreciation()
    }

    class DepreciationRecord {
        +string asset_code
        +date period
        +decimal depreciation_amount
        +string journal_ref
    }

    FixedAsset "1" --> "many" DepreciationRecord : "计提折旧"
```

**图示来源**
- [backend/engine_fixed_asset.py:1-200](file://backend/engine_fixed_asset.py#L1-L200)
- [backend/models_facts.py:1-200](file://backend/models_facts.py#L1-L200)

**章节来源**
- [backend/routers/fixed_assets.py:1-200](file://backend/routers/fixed_assets.py#L1-L200)
- [backend/engine_fixed_asset.py:1-200](file://backend/engine_fixed_asset.py#L1-L200)
- [backend/commands/fixed_asset_commands.py:1-200](file://backend/commands/fixed_asset_commands.py#L1-L200)

### 个人借款接口
- 典型路径：`/api/personal-advances`
- 职责：记录个人借款、还款、垫付、报销核销，并更新个人往来余额。
- 常用请求字段：
  - `person_id`：个人或员工编号。
  - `advance_type`：借款类型，如备用金、差旅借款。
  - `amount`：金额。
  - `purpose`：用途。
  - `borrow_date`：借款日期。
  - `repay_status`：还款状态。
  - `related_order_type`：关联业务类型，如费用报销、付款。
  - `related_order_id`：关联单据编号。
- 常用响应字段：
  - `id`：借款记录主键。
  - `person_id`：个人编号。
  - `advance_type`：借款类型。
  - `amount`：借款金额。
  - `repaid_amount`：已还款金额。
  - `outstanding_amount`：未还余额。
  - `repay_status`：还款状态。
  - `audit_status`：审核状态。
- 业务规则：
  - 借款金额必须大于零。
  - 还款金额不能超过未还余额。
  - 报销核销时，费用金额与借款金额可部分核销。
  - 核销后更新个人往来科目余额。
  - 长期未还可能触发预警或坏账处理。

```mermaid
sequenceDiagram
    participant User as "用户"
    participant AdvanceRouter as "个人借款路由"
    participant AdvanceCmd as "个人借款命令"
    participant Journal as "凭证引擎"
    participant DB as "数据库"

    User->>AdvanceRouter: "登记借款"
    AdvanceRouter->>AdvanceCmd: "校验借款人、金额、用途"
    AdvanceCmd->>Journal: "生成借款凭证"
    Journal->>DB: "写入个人往来与凭证"
    AdvanceCmd-->>User: "返回借款编号"

    User->>AdvanceRouter: "还款或报销核销"
    AdvanceRouter->>AdvanceCmd: "校验还款金额与剩余借款"
    AdvanceCmd->>Journal: "生成还款或核销凭证"
    Journal->>DB: "更新个人往来余额"
    AdvanceCmd-->>User: "返回核销结果"
```

**图示来源**
- [backend/routers/personal_advances.py:1-200](file://backend/routers/personal_advances.py#L1-L200)
- [backend/engine_journal.py:1-200](file://backend/engine_journal.py#L1-L200)

**章节来源**
- [backend/routers/personal_advances.py:1-200](file://backend/routers/personal_advances.py#L1-L200)
- [backend/schemas/personal_advances.py:1-200](file://backend/schemas/personal_advances.py#L1-L200)
- [backend/commands/personal_advance_commands.py:1-200](file://backend/commands/personal_advance_commands.py#L1-L200)

### 项目成本归集接口
- 典型路径：`/api/projects`
- 职责：创建项目、登记项目费用、归集成本、计算项目利润。
- 常用请求字段：
  - `project_id`：项目编号。
  - `project_name`：项目名称。
  - `cost_type`：成本类型，如材料、人工、制造费用、管理费用。
  - `expense_date`：费用日期。
  - `amount`：金额。
  - `category`：费用类别。
  - `related_order_type`：关联业务类型，如采购、费用、个人报销。
  - `related_order_id`：关联单据编号。
- 常用响应字段：
  - `project_id`：项目编号。
  - `project_name`：项目名称。
  - `total_cost`：累计成本。
  - `income`：项目收入。
  - `profit`：项目利润。
  - `cost_breakdown`：成本构成明细。
- 业务规则：
  - 项目必须先存在才能归集费用。
  - 费用必须关联实际业务单据，避免虚构成本。
  - 项目成本包含直接成本和分摊的间接成本。
  - 项目收入与成本共同决定项目毛利。
  - 月末可汇总项目报表，支持管理层决策。

```mermaid
flowchart TD
    CreateProject["创建项目"] --> RegisterCost["登记项目费用"]
    RegisterCost --> LinkOrder["关联采购/费用/报销单据"]
    LinkOrder --> Allocate["归集到项目"]
    Allocate --> SumCost["汇总项目成本"]
    SumCost --> RecordIncome["登记项目收入"]
    RecordIncome --> CalcProfit["计算项目利润"]
    CalcProfit --> Report["输出项目报表"]
```

**图示来源**
- [backend/routers/projects.py:1-200](file://backend/routers/projects.py#L1-L200)
- [backend/commands/project_transfer_commands.py:1-200](file://backend/commands/project_transfer_commands.py#L1-L200)

**章节来源**
- [backend/routers/projects.py:1-200](file://backend/routers/projects.py#L1-L200)
- [backend/schemas/project.py:1-200](file://backend/schemas/project.py#L1-L200)
- [backend/commands/project_transfer_commands.py:1-200](file://backend/commands/project_transfer_commands.py#L1-L200)

### 收款与付款接口
- 典型路径：`/api/payments`、`/api/receipts`
- 职责：记录企业对外付款和对内收款，驱动银行流水、应付应收、个人借款核销和项目费用支付。
- 常用请求字段：
  - `payment_id` 或 `receipt_id`：收付款单编号。
  - `bank_account_id`：银行账户。
  - `payer` 或 `payee`：付款方或收款方。
  - `amount`：金额。
  - `payment_method`：付款方式。
  - `payment_date`：业务日期。
  - `purpose`：用途。
  - `related_order_type`：关联业务类型。
  - `related_order_id`：关联单据编号。
- 常用响应字段：
  - `id`：收付款主键。
  - `bank_account_id`：银行账户。
  - `amount`：金额。
  - `status`：状态。
  - `journal_refs`：关联凭证编号。
- 业务规则：
  - 收付款必须对应真实业务，如采购付款、销售收款、个人还款、项目费用支付。
  - 收付款成功后生成资金类凭证，更新银行存款余额。
  - 收付款可与应付应收、个人借款、项目成本联动。

**章节来源**
- [backend/routers/payments.py:1-200](file://backend/routers/payments.py#L1-L200)
- [backend/routers/receipts.py:1-200](file://backend/routers/receipts.py#L1-L200)
- [backend/schemas/payment.py:1-200](file://backend/schemas/payment.py#L1-L200)
- [backend/schemas/receipt.py:1-200](file://backend/schemas/receipt.py#L1-L200)

## 依赖关系分析
- 路由层依赖 FastAPI 的请求解析、中间件、异常处理器。
- 命令层依赖领域引擎和数据访问层。
- 银行对账依赖银行流水、内部账务、凭证引擎。
- 固定资产依赖资产卡片、折旧规则、凭证引擎。
- 个人借款依赖个人档案、往来科目、凭证引擎。
- 项目成本依赖项目主数据、费用单据、辅助核算、凭证引擎。
- 所有记账最终依赖凭证引擎与总账集成。

```mermaid
graph LR
    BankRouter["银行路由"] --> BankCmd["银行命令"]
    AssetRouter["资产路由"] --> AssetCmd["资产命令"]
    AdvanceRouter["个人借款路由"] --> AdvanceCmd["个人借款命令"]
    ProjectRouter["项目路由"] --> ProjectCmd["项目命令"]
    BankCmd --> ReconcileEngine["银行对账引擎"]
    AssetCmd --> FixedAssetEngine["固定资产引擎"]
    AdvanceCmd --> JournalEngine["凭证引擎"]
    ProjectCmd --> JournalEngine
    ReconcileEngine --> JournalEngine
    FixedAssetEngine --> JournalEngine
    JournalEngine --> FinanceIntegration["财务集成"]
    FinanceIntegration --> GeneralLedger["总账"]
```

**图示来源**
- [backend/main.py:201-450](file://backend/main.py#L201-L450)
- [backend/engine_journal.py:1-200](file://backend/engine_journal.py#L1-L200)
- [backend/engine_bank_reconcile.py:1-200](file://backend/engine_bank_reconcile.py#L1-L200)
- [backend/engine_fixed_asset.py:1-200](file://backend/engine_fixed_asset.py#L1-L200)
- [backend/finance_integration.py:1-200](file://backend/finance_integration.py#L1-L200)

**章节来源**
- [backend/main.py:201-450](file://backend/main.py#L201-L450)

## 性能与一致性
- 银行流水批量导入时应分批校验，避免单次请求过大导致超时。
- 银行对账可在后台任务中运行，先返回匹配进度，再轮询结果。
- 固定资产批量折旧应按资产分组，减少重复查询。
- 凭证生成应保证原子性：一笔业务要么全部成功，要么全部回滚。
- 总账余额应与明细账保持一致，可通过月末结账或定期对账校验。
- 大额资金变动应开启二次确认和审计日志。

[本节为通用指导，不直接分析具体文件]

## 故障排查
常见错误及处理方式：
- 参数校验失败：检查字段名、数据类型、枚举值、必填项。
- 唯一冲突：账户编号、资产编码、订单编号重复。
- 金额不合法：负数、超额还款、超额核销。
- 银行对账未匹配：核对票据号、摘要、金额、方向、日期。
- 固定资产折旧失败：检查启用日期、使用寿命、折旧方法、资产状态。
- 个人借款核销失败：检查剩余借款余额、关联单据有效性。
- 项目成本归集失败：检查项目是否存在、费用是否重复归集。
- 总账不平衡：检查凭证借贷是否平衡、辅助核算维度是否正确。

异常处理由应用统一拦截：
- 业务错误返回结构化错误码和提示信息。
- 会计计算错误返回会计规则依据和计算明细。
- 数据库错误返回内部错误提示，并记录日志。
- 未知异常记录异常类型和消息，便于排查。

**章节来源**
- [backend/main.py:201-450](file://backend/main.py#L201-L450)

## 结论
本套 API 将银行、资产、个人财务与项目管理的业务场景映射为清晰的请求与响应结构，并通过命令层和领域引擎将业务规则转化为会计凭证和总账数据。银行对账确保外部流水与内部账务一致；固定资产折旧与摊销反映资产价值消耗；个人借款核销反映往来清理；项目成本归集反映项目盈利情况。正确使用这些接口，可以稳定产生财务事实、更新账户余额，并与总账对接，支撑财务报表和管理决策。