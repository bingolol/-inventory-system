# 财务与总账 API

<cite>
**本文引用的文件**   
- [backend/routers/accounting_guide.py](file://backend/routers/accounting_guide.py)
- [backend/routers/business_facts.py](file://backend/routers/business_facts.py)
- [backend/routers/opening_balances.py](file://backend/routers/opening_balances.py)
- [backend/routers/month_end.py](file://backend/routers/month_end.py)
- [backend/routers/cash_flows.py](file://backend/routers/cash_flows.py)
- [backend/routers/financial_reports.py](file://backend/routers/financial_reports.py)
- [backend/routers/report_versions.py](file://backend/routers/report_versions.py)
- [backend/routers/_commands.py](file://backend/routers/_commands.py)
- [backend/schemas/business_fact.py](file://backend/schemas/business_fact.py)
- [backend/schemas/finance.py](file://backend/schemas/finance.py)
- [backend/schemas/financial_report.py](file://backend/schemas/financial_report.py)
- [backend/schemas/report_version.py](file://backend/schemas/report_version.py)
- [backend/services/business_facts.py](file://backend/services/business_facts.py)
</cite>

## 目录
1. [引言](#引言)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [详细接口分析](#详细接口分析)
6. [依赖关系分析](#依赖关系分析)
7. [性能与一致性](#性能与一致性)
8. [常见问题排查](#常见问题排查)
9. [结论](#结论)
10. [附录：常用场景](#附录常用场景)

## 引言
本文面向财务与总账相关 API，覆盖以下能力：会计指南、业务事实、期初余额、月末结账、现金流量、财务报表与报告版本。文档重点说明每个接口的请求参数、响应字段、业务约束和返回数据含义，并解释凭证分录、借贷平衡、科目余额、报表聚合如何通过这些接口被触发或查询。

系统采用 FastAPI 路由层 + Pydantic Schema + 命令模式（Command）+ 工作单元（unit_of_work）的分层结构：路由负责 HTTP 契约，Schema 负责输入校验，命令封装写操作，服务与仓储负责读数据和领域计算。只读报表接口通过快照和报告引擎生成结果；写操作通过命令在事务中持久化，并在需要时触发总账、凭证、报表等下游处理。

## 项目结构
与本文目标直接相关的后端路径如下：

```mermaid
graph TB
    subgraph "HTTP 路由层"
        R_Facts["business_facts.py"]
        R_Opening["opening_balances.py"]
        R_MonthEnd["month_end.py"]
        R_CashFlow["cash_flows.py"]
        R_Reports["financial_reports.py"]
        R_Versions["report_versions.py"]
        R_Guide["accounting_guide.py"]
        R_Commands["_commands.py"]
    end

    subgraph "输入模型"
        S_BFact["schemas/business_fact.py"]
        S_Finance["schemas/finance.py"]
        S_ReportSel["schemas/financial_report.py"]
        S_Version["schemas/report_version.py"]
    end

    subgraph "服务与命令"
        SVC_BFact["services/business_facts.py"]
        CMD_Dispatch["commands.base.dispatch<br/>routers._commands.dispatch_endpoint"]
    end

    R_Facts --> S_BFact
    R_Facts --> SVC_BFact
    R_Opening --> S_Finance
    R_MonthEnd --> CMD_Dispatch
    R_CashFlow --> S_Finance
    R_Reports --> S_ReportSel
    R_Versions --> S_Version
    R_Guide -.-> R_Commands
    R_Commands --> CMD_Dispatch
```

**图表来源**
- [backend/routers/business_facts.py:1-20](file://backend/routers/business_facts.py#L1-L20)
- [backend/routers/opening_balances.py:1-179](file://backend/routers/opening_balances.py#L1-L179)
- [backend/routers/month_end.py:1-48](file://backend/routers/month_end.py#L1-L48)
- [backend/routers/cash_flows.py:1-162](file://backend/routers/cash_flows.py#L1-L162)
- [backend/routers/financial_reports.py:1-116](file://backend/routers/financial_reports.py#L1-L116)
- [backend/routers/report_versions.py:1-110](file://backend/routers/report_versions.py#L1-L110)
- [backend/routers/accounting_guide.py:1-1](file://backend/routers/accounting_guide.py#L1-L1)
- [backend/routers/_commands.py:1-21](file://backend/routers/_commands.py#L1-L21)
- [backend/schemas/business_fact.py:1-31](file://backend/schemas/business_fact.py#L1-L31)
- [backend/schemas/finance.py:17-74](file://backend/schemas/finance.py#L17-L74)
- [backend/schemas/financial_report.py:1-39](file://backend/schemas/financial_report.py#L1-L39)
- [backend/schemas/report_version.py:1-22](file://backend/schemas/report_version.py#L1-L22)
- [backend/services/business_facts.py:1-200](file://backend/services/business_facts.py#L1-L200)

**章节来源**
- [backend/routers/business_facts.py:1-20](file://backend/routers/business_facts.py#L1-L20)
- [backend/routers/opening_balances.py:1-179](file://backend/routers/opening_balances.py#L1-L179)
- [backend/routers/month_end.py:1-48](file://backend/routers/month_end.py#L1-L48)
- [backend/routers/cash_flows.py:1-162](file://backend/routers/cash_flows.py#L1-L162)
- [backend/routers/financial_reports.py:1-116](file://backend/routers/financial_reports.py#L1-L116)
- [backend/routers/report_versions.py:1-110](file://backend/routers/report_versions.py#L1-L110)
- [backend/routers/accounting_guide.py:1-1](file://backend/routers/accounting_guide.py#L1-L1)
- [backend/routers/_commands.py:1-21](file://backend/routers/_commands.py#L1-L21)

## 核心组件
- **业务事实**：记录产品领用、个人垫付报销状态、项目成本用工性质等“事实”，并与系统推导值比较，冲突时显示“待核对”。
- **期初余额**：定义企业初始资产负债权益口径，支持创建、查询、更新、删除，并在存在业务数据后锁定。
- **月末结账**：对指定期间执行月结，支持强制重跑和未结转项确认通道。
- **现金流量**：维护现金流水、生成现金流量表，支持红冲与审计轨迹。
- **财务报表**：资产负债表、利润表、财务汇总及小企业会计准则报表模板数据聚合。
- **报告版本**：保存、查看、归档、导出固定版本的报表及其证据材料，提供状态链和对外申报关联。

**章节来源**
- [backend/routers/business_facts.py:1-20](file://backend/routers/business_facts.py#L1-L20)
- [backend/routers/opening_balances.py:1-179](file://backend/routers/opening_balances.py#L1-L179)
- [backend/routers/month_end.py:1-48](file://backend/routers/month_end.py#L1-L48)
- [backend/routers/cash_flows.py:1-162](file://backend/routers/cash_flows.py#L1-L162)
- [backend/routers/financial_reports.py:1-116](file://backend/routers/financial_reports.py#L1-L116)
- [backend/routers/report_versions.py:1-110](file://backend/routers/report_versions.py#L1-L110)

## 架构总览
财务与总账 API 的关键流程如下：

```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant Router as "FastAPI 路由"
    participant Schema as "Pydantic 输入模型"
    participant Command as "命令/调度器"
    participant Service as "服务/仓储"
    participant DB as "数据库"

    Client->>Router: "发起财务接口请求"
    Router->>Schema: "解析并校验请求参数"
    alt 写操作
        Router->>Command: "封装 command(data, account_id, operator)"
        Command->>DB: "在工作单元中执行持久化"
        DB-->>Command: "返回持久化结果"
        Command-->>Router: "OperationResult 或领域结果"
    else 读操作
        Router->>Service: "读取数据或聚合报表"
        Service->>DB: "查询快照/明细"
        DB-->>Service: "返回数据"
        Service-->>Router: "结构化响应"
    end
    Router-->>Client: "HTTP 响应"
```

该图体现三层职责：路由暴露 HTTP 边界，Schema 保证输入契约，命令和服务负责业务逻辑与数据访问。

**图表来源**
- [backend/routers/_commands.py:1-21](file://backend/routers/_commands.py#L1-L21)
- [backend/routers/business_facts.py:1-20](file://backend/routers/business_facts.py#L1-L20)
- [backend/routers/opening_balances.py:1-179](file://backend/routers/opening_balances.py#L1-L179)
- [backend/routers/cash_flows.py:1-162](file://backend/routers/cash_flows.py#L1-L162)
- [backend/routers/financial_reports.py:1-116](file://backend/routers/financial_reports.py#L1-L116)
- [backend/routers/report_versions.py:1-110](file://backend/routers/report_versions.py#L1-L110)

## 详细接口分析

### 会计指南接口
当前 `accounting_guide.py` 仅导入外部模块中的路由器，自身不暴露具体端点。它表明会计指南功能由独立模块注册到主应用，但本仓库快照未包含其实现细节。因此，本文不对其请求与响应 schema 做具体断言。

**章节来源**
- [backend/routers/accounting_guide.py:1-1](file://backend/routers/accounting_guide.py#L1-L1)

### 业务事实接口

#### 录入业务事实
- **接口**：`POST /api/business-facts`
- **请求体**：`FactRecordInput`
  - `as_of`：截至日期，必填。
  - `subject_type`：主体类型，允许 `product`、`personal_advance`、`project_cost_entry`。
  - `subject_id`：主体 ID，必须大于 0。
  - `fact_kind`：事实类型，允许 `usage`（领用）、`reimbursement`（报销）、`labor_engagement`（用工性质）。
  - `value`：人工记录值，长度不超过 20。
  - `source_type`：来源类型，允许 `user_statement`、`screenshot`、`system_query`、`file_recognition`。
  - `source_detail`：来源详情，长度不超过 2000。
  - `confirmed`：是否已确认。
- **响应**：由命令层返回统一写入结果，通常包含操作类型、实体类型、实体 ID、摘要、AI 提示及数据。
- **业务约束**：
  - 事实类型与主体类型的对应关系受服务层约束：`usage` 对应商品，`reimbursement` 对应个人垫付，`labor_engagement` 对应项目成本归集行。
  - 同一事实只保留一个人工记录；若人工记录与系统推导不一致，查询结果会标记为“待核对”，不会自动合并或修改账面金额。
  - 用工性质是纯人工判断字段，系统不推导默认值。

#### 查询业务事实
- **接口**：`GET /api/business-facts?as_of=YYYY-MM-DD&account_id=...`
- **响应字段要点**：
  - 每条事实包含 `fact_kind`、`fact_label`、`value`、`source`、`source_label`、`source_detail`、`updated_at`、`confirmed`、`conflict`。
  - 当存在冲突时，`value` 为“待核对”，并同时返回 `recorded`（人工记录）和 `derived`（系统推导依据）。
  - 查询还会补充主体信息，如商品名称、SKU、垫付单号、项目成本归集行备注等。
- **触发关系**：
  - 业务事实本身不直接生成凭证分录；它是业务状态的权威来源之一。
  - 当库存流水、个人垫付偿还记录变化时，服务层重新推导事实；如果前端随后提交人工记录，则用于校正或补充系统无法判断的状态。

```mermaid
flowchart TD
    Start(["接收 as_of 查询"]) --> LoadRecords["加载已记录事实"]
    LoadRecords --> Derive["按库存流水或偿还记录推导事实"]
    Derive --> Compare{"人工记录与推导一致？"}
    Compare -->|是| UseRecorded["返回人工或推导值"]
    Compare -->|否| MarkConflict["标记为待核对<br/>保留双方依据"]
    UseRecorded --> Enrich["补充主体名称与标签"]
    MarkConflict --> Enrich
    Enrich --> End(["返回事实列表"])
```

**图表来源**
- [backend/services/business_facts.py:1-200](file://backend/services/business_facts.py#L1-L200)
- [backend/schemas/business_fact.py:1-31](file://backend/schemas/business_fact.py#L1-L31)
- [backend/routers/business_facts.py:1-20](file://backend/routers/business_facts.py#L1-L20)

**章节来源**
- [backend/routers/business_facts.py:1-20](file://backend/routers/business_facts.py#L1-L20)
- [backend/schemas/business_fact.py:1-31](file://backend/schemas/business_fact.py#L1-L31)
- [backend/services/business_facts.py:1-200](file://backend/services/business_facts.py#L1-L200)

### 期初余额接口

#### 创建期初余额
- **接口**：`POST /api/opening-balances`
- **请求体**：`OpeningBalanceCreate`
  - `date`：期初日期，格式 YYYY-MM-DD。
  - 资产类：`cash_balance`、`bank_balance`、`accounts_receivable`、`inventory_value`、`fixed_assets_original`、`accumulated_depreciation`、`intangible_assets_original`、`accumulated_amortization`。
  - 负债类：`accounts_payable`、`tax_payable`、`long_term_borrowings`。
  - 权益类：`paid_in_capital`、`retained_earnings`。
  - 所有数值字段均为 Decimal，最多 12 位整数部分加 2 位小数；资产类字段要求非负。
- **响应**：`OperationResult`，包含：
  - `operation`：`CREATE`。
  - `entity_type`：`OPENING_BALANCE`。
  - `entity_id`：新建期初余额 ID。
  - `summary`：成功摘要，含日期。
  - `ai_hint`：引导后续录入业务数据。
  - `data`：期初余额输出对象，包含 `id`、`account_id`、`date`、各余额字段、`created_at`、`updated_at`。
- **业务约束**：
  - 禁止全部数值字段为 0 的静默空期初；若确实为零，仍需至少填写一项非零记录。
  - 创建后返回标准操作结果，便于调用方统一处理。

#### 查询期初余额
- **接口**：
  - `GET /api/opening-balances`：列出所有期初余额。
  - `GET /api/opening-balances/latest?date=YYYY-MM-DD`：获取指定日期之前最新的期初余额。
  - `GET /api/opening-balances/{opening_balance_id}`：按 ID 查询。
- **响应**：数组或单个期初余额对象，字段与创建响应中的 `data` 一致。
- **异常**：找不到最新期初余额时返回“订单未找到”类错误，错误数据中包含 `order_type` 和 `order_id`。

#### 更新与删除期初余额
- **接口**：
  - `PUT /api/opening-balances/{opening_balance_id}`
  - `DELETE /api/opening-balances/{opening_balance_id}`
- **请求体**：更新使用 `OpeningBalanceUpdate`，字段可选；删除无需请求体。
- **业务约束**：
  - 若存在采购单、销售单或费用等业务数据，禁止更新或删除期初余额。
  - 更新/删除失败时返回验证错误或未找到错误。
- **返回值**：
  - 更新返回期初余额对象。
  - 删除返回消息型响应。

```mermaid
flowchart TD
    Input["收到创建/更新/删除请求"] --> CheckZero["创建时检查是否全零"]
    CheckZero -->|全零| RejectAllZero["拒绝：疑似漏传数据"]
    CheckZero -->|有非零| WriteCmd["执行业务命令"]
    WriteCmd --> HasBusiness["是否存在采购/销售/费用？"]
    HasBusiness -->|是| LockOB["拒绝更新或删除"]
    HasBusiness -->|否| Persist["持久化期初余额"]
    Persist --> Return["返回 OperationResult 或余额对象"]
```

**图表来源**
- [backend/routers/opening_balances.py:1-179](file://backend/routers/opening_balances.py#L1-L179)
- [backend/schemas/finance.py:17-74](file://backend/schemas/finance.py#L17-L74)

**章节来源**
- [backend/routers/opening_balances.py:1-179](file://backend/routers/opening_balances.py#L1-L179)
- [backend/schemas/finance.py:17-74](file://backend/schemas/finance.py#L17-L74)

### 月末结账接口

#### 执行月末结账
- **接口**：`POST /api/finance/month-close`
- **请求体**：`MonthEndCloseRequest`
  - `period`：会计期间，格式 YYYY-MM，正则校验。
  - `force`：是否强制重跑；为真时会冲红旧 `period_close`/`year_close` 凭证并重做。
  - `require_confirm`：是否启用未结转项目确认通道；为真且存在未结转项目时，返回需确认状态而非直接阻断。
- **响应**：由 `MonthEndClose` 命令返回的结果，通常为包含结账摘要、影响范围、凭证信息的结构化字典。
- **业务约束**：
  - 期间格式严格校验。
  - 强制重跑会影响历史结账凭证，应谨慎使用。
  - 未结转项目确认通道用于在“提示但不阻断”和“确认后继续”之间切换行为。

```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant Router as "month_end.py"
    participant UoW as "unit_of_work"
    participant Cmd as "MonthEndClose"
    participant DB as "数据库"

    Client->>Router: "POST month-close {period, force, require_confirm}"
    Router->>UoW: "开启工作单元"
    Router->>Cmd: "构造命令并 dispatch"
    Cmd->>DB: "校验期间、查找未结转项目、生成或冲红凭证"
    DB-->>Cmd: "返回结账结果"
    Cmd-->>Router: "返回 OperationResult 风格结果"
    Router-->>Client: "HTTP 响应"
```

**图表来源**
- [backend/routers/month_end.py:1-48](file://backend/routers/month_end.py#L1-L48)

**章节来源**
- [backend/routers/month_end.py:1-48](file://backend/routers/month_end.py#L1-L48)

### 现金流量接口

#### 生成现金流量表
- **接口**：`GET /api/cash-flows/statement?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD`
- **响应**：`CashFlowStatement`
  - `period`：统计期间。
  - `operating_activities`：经营活动现金流分类汇总。
  - `investing_activities`：投资活动现金流分类汇总。
  - `financing_activities`：筹资活动现金流分类汇总。
  - `net_cash_flow`：净现金流。
  - `beginning_cash_balance`：期初现金余额。
  - `ending_cash_balance`：期末现金余额。
- **异常**：生成失败时包装为内部错误。

#### 维护现金流水
- **创建**：`POST /api/cash-flows/transactions`
  - 请求体：`CashFlowTransactionCreate`
    - `type`：交易类型，需匹配交易类型模式。
    - `amount`：金额，必须大于 0。
    - `flow_category`：现金流量分类，默认 `operating`，需匹配流量分类模式。
    - `description`：描述。
    - `transaction_date`：交易日期。
    - `counter_account_code`：对方科目编码，默认应付账款科目。
    - `related_entity_type`、`related_entity_id`：可选关联实体。
  - 响应：`CashFlowTransactionOut`。
- **分页查询**：`GET /api/cash-flows/transactions`
  - 支持分页、日期范围和现金流量分类过滤。
  - 响应：`PaginatedResponse[CashFlowTransactionOut]`。
- **更新**：`PUT /api/cash-flows/transactions/{transaction_id}`
  - 请求体：`CashFlowTransactionUpdate`，字段可选。
  - 不存在时返回现金流水未找到错误。
- **红冲**：`POST /api/cash-flows/transactions/{transaction_id}/reverse`
  - 已红冲的交易不可重复红冲。
  - 会调用总账冲红逻辑，并标记 `is_reversed=true`，保留审计轨迹。
  - 返回 `OperationResult`，摘要和 AI 提示说明已冲红。
- **删除**：`DELETE /api/cash-flows/transactions/{transaction_id}`
  - 不存在时返回现金流水未找到错误。
  - 成功后返回消息型响应。

```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant Router as "cash_flows.py"
    participant UoW as "unit_of_work"
    participant Cmd as "Create/Update/Delete CashFlowCommand"
    participant Ledger as "reverse_journal"
    participant DB as "数据库"

    Client->>Router: "POST transactions"
    Router->>UoW: "开启工作单元"
    Router->>Cmd: "创建现金流水"
    Cmd->>DB: "持久化流水"
    DB-->>Cmd: "返回流水对象"
    Cmd-->>Router: "返回 CashFlowTransactionOut"

    Client->>Router: "POST transactions/{id}/reverse"
    Router->>UoW: "开启工作单元"
    Router->>Ledger: "冲红总账凭证"
    Router->>DB: "标记 is_reversed=true"
    Router-->>Client: "OperationResult"
```

**图表来源**
- [backend/routers/cash_flows.py:1-162](file://backend/routers/cash_flows.py#L1-L162)
- [backend/schemas/finance.py:407-450](file://backend/schemas/finance.py#L407-L450)

**章节来源**
- [backend/routers/cash_flows.py:1-162](file://backend/routers/cash_flows.py#L1-L162)
- [backend/schemas/finance.py:407-450](file://backend/schemas/finance.py#L407-L450)

### 财务报表接口

#### 资产负债表
- **接口**：`GET /api/reports/balance-sheet`
- **查询参数**：
  - `date`：报表日期，格式 YYYY-MM-DD。
  - `trace`：是否返回追溯链；为真时节点值为 `{value: ...}` 结构。
  - `reconcile`：是否返回双路径对账结果。
  - `source_mode`：取数口径，允许 `invoice`、`ledger`、`both`，默认发票口径。
- **响应字段**：
  - 报表节点值，包括总资产、总负债及所有者权益等。
  - `balanced`：根据总资产与总负债及所有者权益差值是否小于货币容差判定。
  - 当 `reconcile=true` 时，附加 `_reconciliation` 对账结果；若 `source_mode` 不是发票口径，会额外以发票口径再执行一次以便对账。
- **触发关系**：
  - 接口从 `LedgerSnapshot` 读取科目余额快照。
  - 通过 `ReportEngine` 执行资产负债表定义进行聚合。
  - 可配合 `ReportReconciliation` 对比不同取数口径。

#### 利润表
- **接口**：`GET /api/reports/income-statement`
- **查询参数**：
  - `start_date`、`end_date`：期间起止日期。
  - `trace`、`reconcile`：同资产负债表。
- **响应字段**：
  - 收入、成本、利润等节点值。
  - 当 `reconcile=true` 时，附加 `_reconciliation` 对账结果。
- **触发关系**：
  - 构建带期间起止和截止日的 `LedgerSnapshot`。
  - 通过报告引擎执行利润表定义。

#### 财务汇总
- **接口**：`GET /api/reports/financial-summary?date=YYYY-MM-DD`
- **响应字段**：
  - `balance_sheet`：资产负债表结果。
  - `opening_balance_exists`：是否存在期初余额。
  - `opening_balance_date`：最近一期期初余额日期。

#### 小企业会计准则财务报表
- **接口**：`GET /api/reports/cwbb-xqykjzz?report_type=monthly|quarterly|annual&date=YYYY-MM-DD`
- **响应**：由仓储生成的模板数据聚合结果，对应会小企 01/02/03 表。
- **参数校验**：通过 `FinancialReportSelection.parse_report_selection` 校验报表类型和日历日期。

```mermaid
flowchart TD
    Req["GET /reports/balance-sheet"] --> ParseDate["解析 date 并取当日结束时间"]
    ParseDate --> Snapshot["构造 LedgerSnapshot"]
    Snapshot --> Engine["ReportEngine 执行资产负债表"]
    Engine --> Balanced["计算 balanced 标志"]
    Balanced --> Reconcile{"reconcile=true?"}
    Reconcile -->|是| Recon["ReportReconciliation 计算对账"]
    Reconcile -->|否| Return["返回报表"]
    Recon --> Return
```

**图表来源**
- [backend/routers/financial_reports.py:1-116](file://backend/routers/financial_reports.py#L1-L116)
- [backend/schemas/financial_report.py:1-39](file://backend/schemas/financial_report.py#L1-L39)

**章节来源**
- [backend/routers/financial_reports.py:1-116](file://backend/routers/financial_reports.py#L1-L116)
- [backend/schemas/financial_report.py:1-39](file://backend/schemas/financial_report.py#L1-L39)

### 报告版本接口

#### 保存报表版本
- **接口**：`POST /api/report-versions`
- **请求体**：`ReportVersionCreate`
  - 继承 `FinancialReportSelection`：`report_type`、`date`。
  - `basis_note`：记账依据说明，必填且不能为空或纯空白字符。
  - `expected_fingerprint`：期望指纹，长度为 64 的十六进制字符串。
- **响应**：由命令返回的保存结果，通常包含版本 ID 和相关元信息。
- **参数校验**：助手与网页共用 `parse_version_input`，严格拒绝未知字段和非法日期。

#### 列出与查看版本
- **接口**：
  - `GET /api/report-versions?limit=N`：列出最近 N 个版本，默认 20，上限 100。
  - `GET /api/report-versions/{version_id}`：读取原快照及当前差异。
- **响应**：`version_detail` 返回的版本详情，包含状态链、对外状态文本、申报状态、缴款状态、入账状态、归档状态等。

#### 查看版本状态
- **接口**：`GET /api/report-versions/{version_id}/status`
- **响应字段**：
  - `version_id`
  - `status_chain`：六态状态链。
  - `external_status_text`：对外状态文本。
  - `submission_status`、`income_tax_submission_status`：申报状态。
  - `payment_status`：缴款状态。
  - `posted_status`、`posted_moves`：入账状态与入账分录。
  - `tax_due`：应纳税额。
  - `posting_note`：入账备注。
  - `archive_status`、`archive_records`、`archive_note`：归档状态、归档记录与备注。
- **约束**：只读，不修改状态列。

#### 登记归档证据
- **接口**：`POST /api/report-versions/{version_id}/archive`
- **请求体**：`ArchiveRecordInput`
  - `storage_location`：存储位置。
  - `archived_on`：归档日期。
  - `verification_result`：核对结果。
  - `note`：备注。
- **语义**：登记归档证据，不改变申报或缴款状态。

#### 上传与下载原件
- **上传**：`POST /api/report-versions/{version_id}/evidence`
  - 表单字段：`kind`、`file`。
  - 先读取有界字节，再交给命令登记；原件不进入发票入账流程。
- **下载**：`GET /api/report-versions/{version_id}/evidence/{evidence_id}/file`
  - 返回附件形式，不执行原件内容。

#### 导出报表版本
- **预览**：`POST /api/report-versions/{version_id}/export/preview`
  - 上传模板文件，有界读取，对照固定版本做只读预检。
- **正式导出**：`POST /api/report-versions/{version_id}/export`
  - 表单字段：`template`、`expected_fingerprint`。
  - 回读成功后交付 Excel 文件，并保存明确版本关联。
  - 响应头包含 `X-Report-Version-ID` 和 `X-Report-Export-ID`。

```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant Router as "report_versions.py"
    participant UoW as "unit_of_work"
    participant Cmd as "Save/Review/Declare/Export Commands"
    participant Storage as "证据存储"
    participant DB as "数据库"

    Client->>Router: "POST report-versions (保存版本)"
    Router->>UoW: "开启工作单元"
    Router->>Cmd: "SaveReportVersion"
    Cmd->>DB: "保存版本快照"
    DB-->>Cmd: "返回版本 ID"
    Cmd-->>Router: "返回保存结果"

    Client->>Router: "POST evidence (上传原件)"
    Router->>Storage: "读取有界字节"
    Router->>Cmd: "AttachReportEvidence"
    Cmd->>DB: "登记证据"

    Client->>Router: "POST export (导出)"
    Router->>Cmd: "ExportSavedReport"
    Cmd-->>Router: "返回 Excel 二进制"
```

**图表来源**
- [backend/routers/report_versions.py:1-110](file://backend/routers/report_versions.py#L1-L110)
- [backend/schemas/report_version.py:1-22](file://backend/schemas/report_version.py#L1-L22)
- [backend/schemas/financial_report.py:1-39](file://backend/schemas/financial_report.py#L1-L39)

**章节来源**
- [backend/routers/report_versions.py:1-110](file://backend/routers/report_versions.py#L1-L110)
- [backend/schemas/report_version.py:1-22](file://backend/schemas/report_version.py#L1-L22)
- [backend/schemas/financial_report.py:1-39](file://backend/schemas/financial_report.py#L1-L39)

## 依赖关系分析

```mermaid
graph LR
    A["business_facts.py"] --> B["schemas/business_fact.py"]
    A --> C["services/business_facts.py"]
    D["opening_balances.py"] --> E["schemas/finance.py"]
    F["cash_flows.py"] --> E
    G["financial_reports.py"] --> H["schemas/financial_report.py"]
    I["report_versions.py"] --> J["schemas/report_version.py"]
    I --> K["schemas/financial_report.py"]
    L["accounting_guide.py"] -.-> M["_commands.py"]
    A --> M
    D --> M
    F --> M
    G --> N["reports.engine.ReportEngine"]
    G --> O["reports.reconcile.ReportReconciliation"]
```

**图表来源**
- [backend/routers/business_facts.py:1-20](file://backend/routers/business_facts.py#L1-L20)
- [backend/routers/opening_balances.py:1-179](file://backend/routers/opening_balances.py#L1-L179)
- [backend/routers/cash_flows.py:1-162](file://backend/routers/cash_flows.py#L1-L162)
- [backend/routers/financial_reports.py:1-116](file://backend/routers/financial_reports.py#L1-L116)
- [backend/routers/report_versions.py:1-110](file://backend/routers/report_versions.py#L1-L110)
- [backend/routers/accounting_guide.py:1-1](file://backend/routers/accounting_guide.py#L1-L1)
- [backend/routers/_commands.py:1-21](file://backend/routers/_commands.py#L1-L21)
- [backend/schemas/business_fact.py:1-31](file://backend/schemas/business_fact.py#L1-L31)
- [backend/schemas/finance.py:17-74](file://backend/schemas/finance.py#L17-L74)
- [backend/schemas/financial_report.py:1-39](file://backend/schemas/financial_report.py#L1-L39)
- [backend/schemas/report_version.py:1-22](file://backend/schemas/report_version.py#L1-L22)

**章节来源**
- [backend/routers/business_facts.py:1-20](file://backend/routers/business_facts.py#L1-L20)
- [backend/routers/opening_balances.py:1-179](file://backend/routers/opening_balances.py#L1-L179)
- [backend/routers/cash_flows.py:1-162](file://backend/routers/cash_flows.py#L1-L162)
- [backend/routers/financial_reports.py:1-116](file://backend/routers/financial_reports.py#L1-L116)
- [backend/routers/report_versions.py:1-110](file://backend/routers/report_versions.py#L1-L110)
- [backend/routers/_commands.py:1-21](file://backend/routers/_commands.py#L1-L21)

## 性能与一致性
- **事务边界**：写操作普遍通过 `unit_of_work` 包裹命令执行，确保数据库变更在同一事务内完成。
- **幂等性**：现金流水红冲调用总账冲红逻辑，注释指出该逻辑自带幂等，避免重复冲红导致重复凭证。
- **报表一致性**：资产负债表通过总资产与总负债及所有者权益差值判断 `balanced`；支持 `trace` 和 `reconcile` 辅助定位差异。
- **数据口径**：财务报表接口支持 `source_mode`，可在发票口径、总账口径或两者之间选择；对账时优先使用发票口径，避免混合口径导致的嵌套结构干扰。
- **版本安全**：报告版本导出前支持模板预览，导出时传入 `expected_fingerprint`，并返回明确的版本与导出标识，便于审计追踪。

[本节为通用指导，不直接分析具体文件]

## 常见问题排查

### 期初余额全零被拒绝
- **现象**：创建期初余额时返回验证错误，提示全零期初可能漏传。
- **原因**：服务端检测所有数值字段均为 0。
- **处理**：逐项核对资产负债表项目，至少填写一项非零记录。

**章节来源**
- [backend/routers/opening_balances.py:1-179](file://backend/routers/opening_balances.py#L1-L179)

### 期初余额被锁定
- **现象**：更新或删除期初余额时报错，提示存在业务数据。
- **原因**：系统中已有采购单、销售单或费用。
- **处理**：先清除相关业务数据后再修改期初余额。

**章节来源**
- [backend/routers/opening_balances.py:1-179](file://backend/routers/opening_balances.py#L1-L179)

### 业务事实显示“待核对”
- **现象**：查询业务事实时 `value` 为“待核对”，并返回 `conflict=true`。
- **原因**：人工记录与系统推导不一致。
- **处理**：检查库存流水或个人垫付偿还记录是否正确；必要时修正人工记录的来源与依据。

**章节来源**
- [backend/services/business_facts.py:1-200](file://backend/services/business_facts.py#L1-L200)
- [backend/schemas/business_fact.py:1-31](file://backend/schemas/business_fact.py#L1-L31)

### 现金流量红冲重复
- **现象**：对已红冲的现金流水再次红冲报错。
- **原因**：已设置 `is_reversed=true`。
- **处理**：确认是否需要新增反向流水而不是重复红冲。

**章节来源**
- [backend/routers/cash_flows.py:1-162](file://backend/routers/cash_flows.py#L1-L162)

### 月末结账未结转项阻断
- **现象**：月末结账返回需确认状态，提示存在未结转项目。
- **原因**：`require_confirm=true` 时，未结转项目会被阻断在确认阶段。
- **处理**：补录或确认未结转项目后，以 `require_confirm=false` 重新调用。

**章节来源**
- [backend/routers/month_end.py:1-48](file://backend/routers/month_end.py#L1-L48)

### 报表不平衡
- **现象**：资产负债表 `balanced=false`。
- **原因**：总资产与总负债及所有者权益差值超过货币容差。
- **处理**：启用 `trace=true` 查看追溯链；启用 `reconcile=true` 查看双路径对账；检查凭证分录、科目余额和期初余额。

**章节来源**
- [backend/routers/financial_reports.py:1-116](file://backend/routers/financial_reports.py#L1-L116)

### 报告版本输入无效
- **现象**：保存报告版本时返回输入无效错误。
- **原因**：`basis_note` 或 `expected_fingerprint` 不符合校验规则。
- **处理**：确保依据说明非空且不含纯空白字符；指纹必须是 64 位十六进制字符串。

**章节来源**
- [backend/schemas/report_version.py:1-22](file://backend/schemas/report_version.py#L1-L22)

## 结论
财务与总账 API 将业务事实、期初余额、月末结账、现金流量、财务报表和报告版本拆分为清晰的可组合接口。写操作通过命令与工作单元保证一致性，只读报表通过快照与报告引擎生成结果。用户应遵循以下原则：
- 先录入业务事实与期初余额，再产生业务单据和凭证。
- 月末结账前先处理未结转项目，必要时使用确认通道。
- 查看报表时使用 `trace` 和 `reconcile` 定位差异。
- 报告版本导出前使用预览校验模板，并保留版本指纹与导出标识。

[本节为总结性内容，不直接分析具体文件]

## 附录：常用场景

### 场景一：录入业务事实
1. 确定 `as_of` 日期。
2. 选择 `subject_type` 与 `subject_id`。
3. 填写 `fact_kind`、`value`、`source_type`、`source_detail`。
4. 调用 `POST /api/business-facts`。
5. 如需确认冲突，查看 `GET /api/business-facts` 返回的 `conflict` 与双方依据。

**章节来源**
- [backend/routers/business_facts.py:1-20](file://backend/routers/business_facts.py#L1-L20)
- [backend/schemas/business_fact.py:1-31](file://backend/schemas/business_fact.py#L1-L31)
- [backend/services/business_facts.py:1-200](file://backend/services/business_facts.py#L1-L200)

### 场景二：初始化期初余额
1. 准备资产负债表各项目数值。
2. 调用 `POST /api/opening-balances`。
3. 若返回全零错误，逐项核对。
4. 在存在业务数据前，可通过 `GET /api/opening-balances/latest` 确认最近期初。

**章节来源**
- [backend/routers/opening_balances.py:1-179](file://backend/routers/opening_balances.py#L1-L179)
- [backend/schemas/finance.py:17-74](file://backend/schemas/finance.py#L17-L74)

### 场景三：执行月末结账
1. 确认 `period` 格式为 YYYY-MM。
2. 决定 `force` 与 `require_confirm`。
3. 调用 `POST /api/finance/month-close`。
4. 若返回需确认状态，补齐未结转项目后重试。

**章节来源**
- [backend/routers/month_end.py:1-48](file://backend/routers/month_end.py#L1-L48)

### 场景四：查看资产负债表
1. 指定 `date`。
2. 先调用 `GET /api/reports/balance-sheet`。
3. 若 `balanced=false`，启用 `trace=true` 或 `reconcile=true`。
4. 根据 `_reconciliation` 或追溯链定位问题分录。

**章节来源**
- [backend/routers/financial_reports.py:1-116](file://backend/routers/financial_reports.py#L1-L116)

### 场景五：查看利润表
1. 指定 `start_date` 与 `end_date`。
2. 调用 `GET /api/reports/income-statement`。
3. 如需对账，启用 `reconcile=true`。

**章节来源**
- [backend/routers/financial_reports.py:1-116](file://backend/routers/financial_reports.py#L1-L116)

### 场景六：管理现金流量
1. 录入现金流水：`POST /api/cash-flows/transactions`。
2. 分页查询：`GET /api/cash-flows/transactions`。
3. 生成现金流量表：`GET /api/cash-flows/statement`。
4. 如需更正，使用红冲或更新接口。

**章节来源**
- [backend/routers/cash_flows.py:1-162](file://backend/routers/cash_flows.py#L1-L162)
- [backend/schemas/finance.py:407-450](file://backend/schemas/finance.py#L407-L450)

### 场景七：保存与导出报告版本
1. 选择报表类型与日期，填写依据与指纹。
2. 调用 `POST /api/report-versions`。
3. 使用 `GET /api/report-versions` 与 `/status` 查看状态。
4. 上传证据、归档，并使用预览后导出。

**章节来源**
- [backend/routers/report_versions.py:1-110](file://backend/routers/report_versions.py#L1-L110)
- [backend/schemas/report_version.py:1-22](file://backend/schemas/report_version.py#L1-L22)