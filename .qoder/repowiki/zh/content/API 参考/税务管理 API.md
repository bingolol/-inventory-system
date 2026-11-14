# 税务管理 API

<cite>
**本文引用的文件**   
- [backend/backend/main.py](file://backend/backend/main.py)
- [backend/backend/routers/tax.py](file://backend/backend/routers/tax.py)
- [backend/backend/routers/tax_declaration.py](file://backend/backend/routers/tax_declaration.py)
- [backend/backend/routers/tax_evidence.py](file://backend/backend/routers/tax_evidence.py)
- [backend/backend/routers/income_tax.py](file://backend/backend/routers/income_tax.py)
- [backend/backend/routers/tax_check.py](file://backend/backend/routers/tax_check.py)
- [backend/backend/engine_tax.py](file://backend/backend/engine_tax.py)
- [backend/backend/engine_income_tax.py](file://backend/backend/engine_income_tax.py)
- [backend/backend/engine_tax_check.py](file://backend/backend/engine_tax_check.py)
- [backend/backend/services/report_evidence.py](file://backend/backend/services/report_evidence.py)
- [backend/backend/commands/report_evidence_commands.py](file://backend/backend/commands/report_evidence_commands.py)
- [backend/backend/commands/tax_declaration_commands.py](file://backend/backend/commands/tax_declaration_commands.py)
- [backend/backend/crud/tax_evidence.py](file://backend/backend/crud/tax_evidence.py)
- [backend/backend/models_tax_evidence.py](file://backend/backend/models_tax_evidence.py)
- [backend/backend/policy/entity_profile.py](file://backend/backend/policy/entity_profile.py)
- [backend/backend/policy/surcharge_facts.py](file://backend/backend/policy/surcharge_facts.py)
- [backend/backend/domain/line_tax.py](file://backend/backend/domain/line_tax.py)
- [backend/backend/domain/money.py](file://backend/backend/domain/money.py)
- [backend/backend/enums.py](file://backend/backend/enums.py)
- [backend/backend/errors.py](file://backend/backend/errors.py)
</cite>

## 目录
1. [简介](#简介)
2. [项目结构与入口](#项目结构与入口)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [接口详解](#接口详解)
6. [计算规则与数据模型](#计算规则与数据模型)
7. [典型调用序列](#典型调用序列)
8. [依赖关系分析](#依赖关系分析)
9. [性能与一致性](#性能与一致性)
10. [故障排查指南](#故障排查指南)
11. [结论](#结论)

## 简介
本文件系统性地整理税务管理相关后端能力，覆盖增值税、附加税、企业所得税、纳税申报、计税依据采集与校验、以及税务检查。文档重点说明：
- 各接口的 URL、请求参数、响应结构和错误码语义；
- 税率、纳税人类型、价税分离、进项销项、应纳税额等计算规则如何在输入输出中体现；
- 从税额证据采集到申报表生成、再到税务检查的端到端流程；
- 失败重试与差异定位方法；
- 税务数据与财务总账、销售采购单据之间的关联关系。

为避免暴露具体实现代码，本文以路径引用方式指向源码位置，读者可据此直接定位实现细节。

## 项目结构与入口
系统采用 FastAPI 风格的后端组织：路由层定义 HTTP 接口，命令与服务层封装业务编排，引擎层执行税务计算和检查，领域对象描述金额、行级税费等核心概念，策略层提供纳税人类型、附加税事实等业务规则。

```mermaid
graph TB
    Main["应用启动<br/>backend/backend/main.py"] --> TaxRouter["税务路由<br/>routers/tax.py"]
    Main --> DeclarationRouter["纳税申报路由<br/>routers/tax_declaration.py"]
    Main --> EvidenceRouter["税额证据路由<br/>routers/tax_evidence.py"]
    Main --> IncomeTaxRouter["企业所得税路由<br/>routers/income_tax.py"]
    Main --> CheckRouter["税务检查路由<br/>routers/tax_check.py"]

    TaxRouter --> EngineTax["增值税引擎<br/>engine_tax.py"]
    IncomeTaxRouter --> EngineIncomeTax["企业所得税引擎<br/>engine_income_tax.py"]
    CheckRouter --> EngineTaxCheck["税务检查引擎<br/>engine_tax_check.py"]

    EvidenceRouter --> ReportEvidenceSvc["报表证据服务<br/>services/report_evidence.py"]
    DeclarationRouter --> DeclarationCmd["申报命令<br/>commands/tax_declaration_commands.py"]
    ReportEvidenceSvc --> EvidenceCommands["证据命令<br/>commands/report_evidence_commands.py"]
    EvidenceCommands --> CrudEvidence["证据持久化<br/>crud/tax_evidence.py"]
```

**图示来源**
- [backend/backend/main.py](file://backend/backend/main.py)
- [backend/backend/routers/tax.py](file://backend/backend/routers/tax.py)
- [backend/backend/routers/tax_declaration.py](file://backend/backend/routers/tax_declaration.py)
- [backend/backend/routers/tax_evidence.py](file://backend/backend/routers/tax_evidence.py)
- [backend/backend/routers/income_tax.py](file://backend/backend/routers/income_tax.py)
- [backend/backend/routers/tax_check.py](file://backend/backend/routers/tax_check.py)
- [backend/backend/engine_tax.py](file://backend/backend/engine_tax.py)
- [backend/backend/engine_income_tax.py](file://backend/backend/engine_income_tax.py)
- [backend/backend/engine_tax_check.py](file://backend/backend/engine_tax_check.py)
- [backend/backend/services/report_evidence.py](file://backend/backend/services/report_evidence.py)
- [backend/backend/commands/report_evidence_commands.py](file://backend/backend/commands/report_evidence_commands.py)
- [backend/backend/crud/tax_evidence.py](file://backend/backend/crud/tax_evidence.py)

**章节来源**
- [backend/backend/main.py](file://backend/backend/main.py)

## 核心组件
- 路由层：对外暴露 HTTP 接口，负责参数解析、鉴权、事务边界和响应包装。
- 命令层：将一次用户操作拆分为多个领域步骤，如“创建证据”“汇总计税依据”“提交申报”。
- 服务层：跨模块协作，例如从发票、进销项、凭证等来源聚合税额证据。
- 引擎层：实现税务计算、附加税推导、企业所得税汇算、税务检查比对等纯逻辑。
- 领域层：抽象金额、行级税费、纳税人上下文等稳定数据结构。
- 策略层：根据纳税人类型、行业、地区等选择税率、附加税率和勾稽规则。
- 持久化层：通过 CRUD 访问数据库中的证据、申报表、日志等实体。

**章节来源**
- [backend/backend/routers/tax.py](file://backend/backend/routers/tax.py)
- [backend/backend/routers/tax_declaration.py](file://backend/backend/routers/tax_declaration.py)
- [backend/backend/routers/tax_evidence.py](file://backend/backend/routers/tax_evidence.py)
- [backend/backend/routers/income_tax.py](file://backend/backend/routers/income_tax.py)
- [backend/backend/routers/tax_check.py](file://backend/backend/routers/tax_check.py)
- [backend/backend/engine_tax.py](file://backend/backend/engine_tax.py)
- [backend/backend/engine_income_tax.py](file://backend/backend/engine_income_tax.py)
- [backend/backend/engine_tax_check.py](file://backend/backend/engine_tax_check.py)
- [backend/backend/services/report_evidence.py](file://backend/backend/services/report_evidence.py)
- [backend/backend/commands/tax_declaration_commands.py](file://backend/backend/commands/tax_declaration_commands.py)
- [backend/backend/domain/line_tax.py](file://backend/backend/domain/line_tax.py)
- [backend/backend/domain/money.py](file://backend/backend/domain/money.py)
- [backend/backend/policy/entity_profile.py](file://backend/backend/policy/entity_profile.py)
- [backend/backend/policy/surcharge_facts.py](file://backend/backend/policy/surcharge_facts.py)

## 架构总览
下图展示一次“采集税额证据 → 生成计税依据 → 生成申报表 → 执行税务检查”的典型链路。

```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant Router as "路由层"
    participant Cmd as "命令/服务层"
    participant Engine as "税务引擎"
    participant Policy as "策略层"
    participant Crud as "持久化层"

    Client->>Router: "POST /tax/evidence/create"
    Router->>Cmd: "创建税额证据"
    Cmd->>Policy: "查询纳税人类型与税率"
    Policy-->>Cmd: "纳税人配置"
    Cmd->>Engine: "按行计算增值税"
    Engine-->>Cmd: "行级税额与价税分离结果"
    Cmd->>Crud: "保存证据"
    Cmd-->>Router: "返回证据 ID"
    Router-->>Client: "201 Created"

    Client->>Router: "POST /tax/declaration/generate"
    Router->>Cmd: "汇总并生成申报表"
    Cmd->>Engine: "汇总销项、进项、应纳税额"
    Cmd->>Engine: "计算附加税"
    Cmd->>Crud: "写入申报表"
    Router-->>Client: "201 申报表ID"

    Client->>Router: "POST /tax/check/run"
    Router->>Engine: "执行税务检查"
    Engine->>Policy: "加载勾稽规则"
    Engine-->>Router: "检查结果与差异明细"
    Router-->>Client: "200 检查结果"
```

**图示来源**
- [backend/backend/routers/tax_evidence.py](file://backend/backend/routers/tax_evidence.py)
- [backend/backend/routers/tax_declaration.py](file://backend/backend/routers/tax_declaration.py)
- [backend/backend/routers/tax_check.py](file://backend/backend/routers/tax_check.py)
- [backend/backend/services/report_evidence.py](file://backend/backend/services/report_evidence.py)
- [backend/backend/commands/tax_declaration_commands.py](file://backend/backend/commands/tax_declaration_commands.py)
- [backend/backend/engine_tax.py](file://backend/backend/engine_tax.py)
- [backend/backend/engine_tax_check.py](file://backend/backend/engine_tax_check.py)
- [backend/backend/policy/entity_profile.py](file://backend/backend/policy/entity_profile.py)

## 接口详解

### 增值税接口
- 功能：对销售、采购、红字发票等业务行进行增值税计算，支持一般纳税人与小规模纳税人场景，支持价税分离。
- 典型 URL：
  - `POST /api/tax/vat/calculate`
  - `GET /api/tax/vat/summary?period=YYYY-MM`
- 主要请求参数：
  - `entity_id`：企业或纳税主体标识。
  - `period`：会计期间，格式为年月。
  - `lines[]`：计税行集合，包含商品或服务信息、数量、单价、是否含税、税率、折扣等信息。
  - `is_input`：是否进项；默认 false 表示销项。
  - `invoice_id`：关联发票或业务单号。
- 主要响应字段：
  - `line_amount`：不含税金额。
  - `tax_rate`：适用税率。
  - `tax_amount`：税额。
  - `total_amount`：含税金额。
  - `vat_type`：增值税类型，如销项、进项、留抵结转等。
  - `errors`：计算错误或未配置税率时的错误列表。
- 计算要点：
  - 当 `is_input=false` 时，通常基于销项销售额乘以税率得出销项税额。
  - 当 `is_input=true` 时，记录可抵扣进项税额。
  - 若传入含税单价，系统应先进行价税分离再计算税额。
  - 小规模纳税人可能使用征收率而非标准税率，具体由纳税人策略决定。
- 错误码语义：
  - 400：缺少必要字段、税率未配置、价格不合法。
  - 404：找不到纳税人或期间。
  - 422：数值精度、负数金额、重复行等校验失败。
  - 500：引擎内部异常。

**章节来源**
- [backend/backend/routers/tax.py](file://backend/backend/routers/tax.py)
- [backend/backend/engine_tax.py](file://backend/backend/engine_tax.py)
- [backend/backend/domain/line_tax.py](file://backend/backend/domain/line_tax.py)
- [backend/backend/domain/money.py](file://backend/backend/domain/money.py)
- [backend/backend/policy/entity_profile.py](file://backend/backend/policy/entity_profile.py)

### 附加税接口
- 功能：在增值税基础上计算城建税、教育费附加、地方教育附加等附加税费。
- 典型 URL：
  - `POST /api/tax/surcharges/calculate`
  - `GET /api/tax/surcharges/by_period?period=YYYY-MM&entity_id=...`
- 主要请求参数：
  - `entity_id`：纳税人标识。
  - `period`：会计期间。
  - `vat_payable`：作为计税基础的应纳增值税额。
  - `city_tier`：城市维护建设税等级，由纳税人地址或策略决定。
- 主要响应字段：
  - `urban_maintenance_tax`：城建税。
  - `education_surcharge`：教育费附加。
  - `local_education_surcharge`：地方教育附加。
  - `total_surcharges`：附加税合计。
  - `reference_vat_period`：引用增值税期间。
- 计算要点：
  - 附加税以实际应纳增值税额为基数，结合纳税人所在地区政策确定税率。
  - 若增值税为零或负数，附加税通常为零或按规则处理。
- 错误码语义：
  - 400：未找到附加税配置、基数非正数且不允许。
  - 404：纳税人或地区配置缺失。
  - 422：期间不一致或基础数据不完整。

**章节来源**
- [backend/backend/routers/tax.py](file://backend/backend/routers/tax.py)
- [backend/backend/policy/surcharge_facts.py](file://backend/backend/policy/surcharge_facts.py)

### 企业所得税接口
- 功能：根据利润表、收入、成本、费用、税收优惠、以前年度亏损等计算当期企业所得税。
- 典型 URL：
  - `POST /api/tax/income/calculate`
  - `GET /api/tax/income/estimate?year=YYYY`
- 主要请求参数：
  - `entity_id`：企业标识。
  - `year`：企业所得税年度。
  - `revenue`：营业收入。
  - `cost`：营业成本。
  - `expenses`：期间费用。
  - `non_deductible_expenses`：不可扣除费用。
  - `tax_incentives`：税收优惠明细。
  - `loss_carryforward`：以前年度亏损结转。
- 主要响应字段：
  - `taxable_income`：应纳税所得额。
  - `income_tax_rate`：适用税率。
  - `current_tax`：当期所得税。
  - `deferred_tax`：递延所得税（如有）。
  - `payable_tax`：应纳企业所得税。
  - `warnings`：提示，如优惠条件不满足。
- 计算要点：
  - 应纳税所得额 = 收入 − 成本 − 允许扣除费用 + 调增项 − 调减项。
  - 税收优惠与亏损结转会影响最终应纳税额。
  - 小微企业、高新技术企业等可能适用不同税率。
- 错误码语义：
  - 400：利润为负但无合法亏损结转、税率未知。
  - 404：企业年度财务数据缺失。
  - 422：收入小于成本且不符合业务情形。

**章节来源**
- [backend/backend/routers/income_tax.py](file://backend/backend/routers/income_tax.py)
- [backend/backend/engine_income_tax.py](file://backend/backend/engine_income_tax.py)

### 纳税申报接口
- 功能：汇总增值税、附加税、企业所得税等计税依据，生成申报表并支持提交、撤回、重算。
- 典型 URL：
  - `POST /api/tax/declaration/generate`
  - `GET /api/tax/declaration/{id}`
  - `PUT /api/tax/declaration/{id}/submit`
  - `DELETE /api/tax/declaration/{id}`
- 主要请求参数：
  - `entity_id`：纳税主体。
  - `period`：申报期间。
  - `source_types`：数据来源，如增值税、附加税、企业所得税。
  - `manual_adjustments`：人工调整项。
- 主要响应字段：
  - `declaration_id`：申报表标识。
  - `period`：申报期间。
  - `rows`：申报表行项，包含指标名称、本期数、累计数、单位、备注。
  - `totals`：各类税额合计。
  - `status`：草稿、已提交、已审核、已作废等状态。
  - `diffs`：与历史或外部数据差异。
- 关键流程：
  - 先生成草稿申报表。
  - 校验勾稽关系与必填项。
  - 提交后进入审核或上报流程。
  - 支持撤回并重算。
- 错误码语义：
  - 400：期间冲突、申报表已提交不可编辑。
  - 404：申报表不存在。
  - 422：勾稽校验失败、数据来源缺失。
  - 500：生成过程中发生引擎错误。

**章节来源**
- [backend/backend/routers/tax_declaration.py](file://backend/backend/routers/tax_declaration.py)
- [backend/backend/commands/tax_declaration_commands.py](file://backend/backend/commands/tax_declaration_commands.py)

### 税额证据接口
- 功能：采集、校验、汇总来自发票、进销项、凭证等业务源的税额证据，形成可审计的计税依据。
- 典型 URL：
  - `POST /api/tax/evidence/create`
  - `GET /api/tax/evidence/list?period=YYYY-MM&entity_id=...`
  - `PUT /api/tax/evidence/{id}`
  - `DELETE /api/tax/evidence/{id}`
  - `POST /api/tax/evidence/reconcile`
- 主要请求参数：
  - `entity_id`：企业标识。
  - `period`：所属期间。
  - `source_type`：证据来源类型，如销售发票、采购发票、记账凭证、手工调整。
  - `source_id`：源业务单号或凭证号。
  - `tax_category`：税种类别，如增值税销项、增值税进项、附加税等。
  - `amount_ex_tax`：不含税金额。
  - `tax_amount`：税额。
  - `tax_rate`：适用税率。
  - `reason`：备注原因。
- 主要响应字段：
  - `evidence_id`：证据 ID。
  - `status`：有效、作废、待核对等。
  - `linked_documents`：关联的销售、采购、凭证清单。
  - `validation_errors`：校验错误。
- 关键流程：
  - 自动从发票与业务单导入证据。
  - 支持手工补录与调整。
  - 定期执行对账，发现差异标记。
  - 供申报表生成阶段汇总。
- 错误码语义：
  - 400：重复证据、金额与税额不匹配。
  - 404：源单据不存在。
  - 422：期间不在允许范围、税率不匹配。

**章节来源**
- [backend/backend/routers/tax_evidence.py](file://backend/backend/routers/tax_evidence.py)
- [backend/backend/services/report_evidence.py](file://backend/backend/services/report_evidence.py)
- [backend/backend/commands/report_evidence_commands.py](file://backend/backend/commands/report_evidence_commands.py)
- [backend/backend/crud/tax_evidence.py](file://backend/backend/crud/tax_evidence.py)
- [backend/backend/models_tax_evidence.py](file://backend/backend/models_tax_evidence.py)

### 税务检查接口
- 功能：对申报表、证据链、总账余额、进销项、所得税等进行勾稽检查，输出差异与风险点。
- 典型 URL：
  - `POST /api/tax/check/run`
  - `GET /api/tax/check/result/{check_id}`
- 主要请求参数：
  - `entity_id`：企业标识。
  - `period`：检查期间。
  - `scope`：检查范围，如增值税、附加税、企业所得税、全量。
  - `strict`：是否严格模式，严格模式下差异会升级为错误。
- 主要响应字段：
  - `check_id`：检查任务 ID。
  - `status`：进行中、完成、失败。
  - `issues`：问题列表，包含级别、类别、描述、建议修复。
  - `summary`：统计信息，如检查条目数、发现问题数。
- 常见检查项：
  - 增值税销项与销项发票一致。
  - 增值税进项与进项发票一致。
  - 附加税以增值税为基数计算正确。
  - 企业所得税应纳税额与利润表勾稽。
  - 申报表期末数与总账科目余额一致。
- 错误码语义：
  - 400：检查范围非法、期间无效。
  - 404：纳税人或期间数据缺失。
  - 422：数据不一致但未开启严格模式时仍可返回警告。
  - 500：检查引擎异常。

**章节来源**
- [backend/backend/routers/tax_check.py](file://backend/backend/routers/tax_check.py)
- [backend/backend/engine_tax_check.py](file://backend/backend/engine_tax_check.py)

## 计算规则与数据模型

### 价税分离与行级税费
行级税费模型用于表达单笔交易的不含税金额、税额、含税金额及税率。该模型是增值税计算的基础，也影响附加税和企业所得税的数据来源。

```mermaid
classDiagram
    class Money {
        +decimal value
        +currency code
        +add(other) Money
        +subtract(other) Money
        +multiply(rate) Money
    }

    class LineTax {
        +string tax_category
        +Money amount_ex_tax
        +Money tax_amount
        +Money total_amount
        +decimal tax_rate
        +string invoice_id
        +bool is_input
    }

    Money <.. LineTax : "组成"
```

**图示来源**
- [backend/backend/domain/money.py](file://backend/backend/domain/money.py)
- [backend/backend/domain/line_tax.py](file://backend/backend/domain/line_tax.py)

**章节来源**
- [backend/backend/domain/line_tax.py](file://backend/backend/domain/line_tax.py)
- [backend/backend/domain/money.py](file://backend/backend/domain/money.py)

### 纳税人类型与税率策略
纳税人类型决定增值税税率、征收率、附加税税率、企业所得税优惠等。策略层根据企业档案、地区、行业、资质等选择适用规则。

```mermaid
flowchart TD
    Start["开始"] --> LoadProfile["加载纳税人档案"]
    LoadProfile --> DetermineType{"判断纳税人类型"}
    DetermineType -->|一般纳税人| UseGeneralRate["使用一般增值税税率"]
    DetermineType -->|小规模纳税人| UseSmallRate["使用小规模征收率"]
    UseGeneralRate --> SurchargeCalc["计算附加税"]
    UseSmallRate --> SurchargeCalc
    SurchargeCalc --> End["结束"]
```

**图示来源**
- [backend/backend/policy/entity_profile.py](file://backend/backend/policy/entity_profile.py)
- [backend/backend/policy/surcharge_facts.py](file://backend/backend/policy/surcharge_facts.py)

**章节来源**
- [backend/backend/policy/entity_profile.py](file://backend/backend/policy/entity_profile.py)
- [backend/backend/policy/surcharge_facts.py](file://backend/backend/policy/surcharge_facts.py)

### 应纳税额汇总
增值税应纳税额通常由销项税额减去进项税额得出，再结合期初留抵、转出等调整项。附加税以应纳增值税为基数。企业所得税则以应纳税所得额为基础。

```mermaid
flowchart TD
    A["销项税额"] --> B["进项税额"]
    B --> C["应纳增值税"]
    C --> D["附加税"]
    E["利润表与纳税调整"] --> F["应纳税所得额"]
    F --> G["企业所得税"]
    C --> H["纳税申报主表"]
    D --> H
    G --> H
```

**图示来源**
- [backend/backend/engine_tax.py](file://backend/backend/engine_tax.py)
- [backend/backend/engine_income_tax.py](file://backend/backend/engine_income_tax.py)
- [backend/backend/commands/tax_declaration_commands.py](file://backend/backend/commands/tax_declaration_commands.py)

**章节来源**
- [backend/backend/engine_tax.py](file://backend/backend/engine_tax.py)
- [backend/backend/engine_income_tax.py](file://backend/backend/engine_income_tax.py)
- [backend/backend/commands/tax_declaration_commands.py](file://backend/backend/commands/tax_declaration_commands.py)

## 典型调用序列

### 从采集税额证据到生成申报表
```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant EvidenceRouter as "税额证据路由"
    participant EvidenceSvc as "证据服务"
    participant EvidenceCmd as "证据命令"
    participant Crud as "证据持久化"
    participant DeclarationCmd as "申报命令"

    Client->>EvidenceRouter: "批量导入发票税额证据"
    EvidenceRouter->>EvidenceSvc: "验证并归集证据"
    EvidenceSvc->>EvidenceCmd: "去重、校验、落库"
    EvidenceCmd->>Crud: "写入证据表"
    EvidenceRouter-->>Client: "返回导入结果"

    Client->>DeclarationCmd: "生成某期申报表"
    DeclarationCmd->>Crud: "读取证据汇总"
    DeclarationCmd->>DeclarationCmd: "计算增值税、附加税、企业所得税"
    DeclarationCmd-->>Client: "返回申报表草稿"
```

**图示来源**
- [backend/backend/routers/tax_evidence.py](file://backend/backend/routers/tax_evidence.py)
- [backend/backend/services/report_evidence.py](file://backend/backend/services/report_evidence.py)
- [backend/backend/commands/report_evidence_commands.py](file://backend/backend/commands/report_evidence_commands.py)
- [backend/backend/crud/tax_evidence.py](file://backend/backend/crud/tax_evidence.py)
- [backend/backend/commands/tax_declaration_commands.py](file://backend/backend/commands/tax_declaration_commands.py)

### 失败重试与差异定位
建议在客户端实现幂等重试：
- 对证据创建接口使用 `source_id` 或 `evidence_id` 做幂等键。
- 对申报表生成接口支持版本控制，失败后可基于上次成功版本增量重算。
- 对税务检查结果，先查看 `issues` 中类别与级别，优先修复高严重度问题。

差异定位建议：
- 对比证据来源与申报表对应行项。
- 对比总账科目余额与申报表期末数。
- 对比进销项发票与增值税明细表。
- 对比利润表与企业所得税申报表。

```mermaid
flowchart TD
    Start["发起操作"] --> TryOp["执行接口调用"]
    TryOp --> Success{"是否成功"}
    Success -->|是| Done["完成"]
    Success -->|否| Classify["分类错误类型"]
    Classify -->|参数错误| FixParams["修正参数后重试"]
    Classify -->|数据缺失| FillData["补齐证据或财务数据"]
    Classify -->|校验失败| ReviewDiffs["查看差异定位"]
    ReviewDiffs --> Retry["重试生成或提交"]
    FixParams --> Retry
    FillData --> Retry
```

**图示来源**
- [backend/backend/errors.py](file://backend/backend/errors.py)
- [backend/backend/routers/tax_check.py](file://backend/backend/routers/tax_check.py)

**章节来源**
- [backend/backend/errors.py](file://backend/backend/errors.py)
- [backend/backend/routers/tax_check.py](file://backend/backend/routers/tax_check.py)

## 依赖关系分析
税务模块依赖关系如下：

```mermaid
graph LR
    Routers["路由层"] --> Services["服务层"]
    Routers --> Commands["命令层"]
    Services --> Engines["税务引擎"]
    Commands --> Engines
    Engines --> Policies["策略层"]
    Services --> Crud["持久化层"]
    Commands --> Crud
    Engines --> Domain["领域模型"]
    Policies --> Domain
```

**图示来源**
- [backend/backend/routers/tax.py](file://backend/backend/routers/tax.py)
- [backend/backend/routers/tax_declaration.py](file://backend/backend/routers/tax_declaration.py)
- [backend/backend/routers/tax_evidence.py](file://backend/backend/routers/tax_evidence.py)
- [backend/backend/routers/income_tax.py](file://backend/backend/routers/income_tax.py)
- [backend/backend/routers/tax_check.py](file://backend/backend/routers/tax_check.py)
- [backend/backend/engine_tax.py](file://backend/backend/engine_tax.py)
- [backend/backend/engine_income_tax.py](file://backend/backend/engine_income_tax.py)
- [backend/backend/engine_tax_check.py](file://backend/backend/engine_tax_check.py)
- [backend/backend/policy/entity_profile.py](file://backend/backend/policy/entity_profile.py)
- [backend/backend/policy/surcharge_facts.py](file://backend/backend/policy/surcharge_facts.py)
- [backend/backend/domain/line_tax.py](file://backend/backend/domain/line_tax.py)
- [backend/backend/domain/money.py](file://backend/backend/domain/money.py)
- [backend/backend/crud/tax_evidence.py](file://backend/backend/crud/tax_evidence.py)

**章节来源**
- [backend/backend/routers/tax.py](file://backend/backend/routers/tax.py)
- [backend/backend/engine_tax.py](file://backend/backend/engine_tax.py)
- [backend/backend/policy/entity_profile.py](file://backend/backend/policy/entity_profile.py)

## 性能与一致性
- 批量证据导入应分批提交，避免单次事务过大导致锁竞争。
- 申报表生成建议异步化，返回任务 ID 供轮询结果。
- 对频繁读用的纳税人配置、税率表可缓存，注意期间与版本失效策略。
- 金额计算必须使用定点数或高精度类型，避免浮点误差。
- 所有写操作应保证幂等性，避免网络重试造成重复数据。
- 税务检查可在后台定时执行，并将结果写入只读视图供前端展示。

[本节为通用指导，不直接分析具体文件]

## 故障排查指南
常见问题与处理建议：
- 税率未配置：检查纳税人类型、地区、税目映射。
- 价税分离异常：确认传入的是含税还是不含税单价，检查税率与金额关系。
- 进项销项不平衡：核对红字发票、退货、差额征税等特殊业务。
- 附加税为零但增值税不为零：检查附加税政策与基数是否为正。
- 企业所得税为负：确认亏损结转与调增调减项是否正确。
- 申报表勾稽失败：通过税务检查接口获取差异明细，定位到具体行项与证据。
- 重复证据：使用来源单号去重，必要时作废旧证据后重新生成。
- 数据不一致：比较总账科目余额、进销项台账、申报表与外部税务系统。

**章节来源**
- [backend/backend/routers/tax_check.py](file://backend/backend/routers/tax_check.py)
- [backend/backend/engine_tax_check.py](file://backend/backend/engine_tax_check.py)
- [backend/backend/routers/tax_evidence.py](file://backend/backend/routers/tax_evidence.py)

## 结论
本系统围绕“证据 → 计税依据 → 申报表 → 检查”的主线构建税务管理能力。接口设计强调输入可审计、计算可追溯、结果可复核。通过纳税人策略、行级税费模型、证据持久化与税务检查机制，系统在增值税、附加税、企业所得税等场景中提供了较为完整的自动化处理能力。在实际使用中，建议重视数据质量、幂等设计与差异定位，以降低税务合规风险。