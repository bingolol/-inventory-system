# MCP AI Agent 接口

<cite>
**本文引用的文件**   
- [mcp_server/server.py](file://mcp_server/server.py)
- [mcp_server/tools.py](file://mcp_server/tools.py)
- [mcp_server/tool_dispatcher.py](file://mcp_server/tool_dispatcher.py)
- [mcp_server/account_context.py](file://mcp_server/account_context.py)
- [mcp_server/prompts.py](file://mcp_server/prompts.py)
- [mcp_server/resources.py](file://mcp_server/resources.py)
</cite>

## 目录
1. [引言](#引言)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [详细组件分析](#详细组件分析)
6. [工具函数参考](#工具函数参考)
7. [依赖关系分析](#依赖关系分析)
8. [性能与稳定性特征](#性能与稳定性特征)
9. [AI Agent 调用示例](#ai-agent-调用示例)
10. [安全限制与边界](#安全限制与边界)
11. [故障排查](#故障排查)
12. [结论](#结论)

## 引言
本文面向通过 MCP（Model Context Protocol）接入的 AI Agent，说明如何连接 inventory-mcp server、使用 tools / resources / prompts 三类能力，并解释 agent 如何通过 tool_dispatcher 调用后端记账命令。文档重点包括：
- MCP 协议连接方式、stdio 传输、工具注册与分发流程。
- tools.py 暴露的全部工具函数名称、参数 schema、返回值、业务含义、前置条件、副作用和错误处理。
- account_context 如何维护当前账本上下文。
- prompts 如何提供模板，resources 如何暴露只读资源。
- 典型任务调用示例：查询库存、创建采购入库、生成凭证、执行月末结账等。
- 安全限制、只读模式、二次确认、对后端 REST API 的调用边界。

## 项目结构
MCP AI Agent 相关代码集中在 `mcp_server` 目录下，采用“入口服务 + 能力分层”的组织方式：

```mermaid
graph TB
    Server["server.py<br/>MCP stdio 入口"] --> Tools["tools.py<br/>工具实现"]
    Server --> ToolDispatcher["tool_dispatcher.py<br/>命令调度器"]
    Server --> Resources["resources.py<br/>只读资源"]
    Server --> Prompts["prompts.py<br/>提示模板"]
    ToolDispatcher --> AccountContext["account_context.py<br/>账本上下文"]
    Tools --> AccountContext
    Tools --> ToolDispatcher
    Prompts --> AccountContext
    Resources --> AccountContext
```

**图示来源**
- [mcp_server/server.py:1-200](file://mcp_server/server.py#L1-L200)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

**章节来源**
- [mcp_server/server.py:1-200](file://mcp_server/server.py#L1-L200)

## 核心组件
| 组件 | 职责 | 关键行为 |
|---|---|---|
| MCP Server | 启动 stdio 服务，注册 tools、resources、prompts | 初始化数据库、初始化默认账本、列出/调用工具、读取资源、获取提示 |
| Tools | 定义工具模板、输入 schema、具体 handler | 校验参数、检查月结状态、构造 dry_run、调用 tool_dispatcher、返回结构化结果 |
| Tool Dispatcher | 桥接 MCP tool 与后端 commands 层 | 注入 account_id、operator='ai'、开启写权限、commit/rollback、格式化 BusinessError |
| Account Context | 维护进程内当前账本 ID | 从环境变量初始化、校验实例身份、切换账本、提供 require_account_id |
| Prompts | 预置对话模板 | 加载主体画像和政策快照，按 prompt name 渲染 messages |
| Resources | 暴露只读数据 URI | 解析 accounting:// 路径，返回政策快照、报表、科目表等 |

**章节来源**
- [mcp_server/server.py:1-200](file://mcp_server/server.py#L1-L200)
- [mcp_server/tools.py:1-200](file://mcp_server/tools.py#L1-L200)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)
- [mcp_server/prompts.py:1-200](file://mcp_server/prompts.py#L1-L200)
- [mcp_server/resources.py:1-200](file://mcp_server/resources.py#L1-L200)

## 架构总览
MCP Server 是 AI Agent 的唯一入口；Agent 不直接访问数据库或后端 REST API，而是通过 MCP 协议调用工具，再由 tool_dispatcher 统一进入后端命令层。

```mermaid
sequenceDiagram
    participant Agent as "AI Agent"
    participant Server as "MCP Server"
    participant Tools as "tools.py"
    participant Dispatcher as "tool_dispatcher.py"
    participant Commands as "后端命令层"
    participant DB as "数据库会话"

    Agent->>Server: "list_tools()"
    Server-->>Agent: "工具列表"

    Agent->>Server: "call_tool(name, arguments)"
    Server->>Tools: "查找并调用对应 handler"
    Tools->>Dispatcher: "execute_command(CommandClass, ...)"
    Dispatcher->>DB: "创建 SessionLocal"
    Dispatcher->>Commands: "dispatch(cmd, db)"
    Commands-->>Dispatcher: "业务结果或 BusinessError"
    Dispatcher-->>Tools: "返回结果或抛出异常"
    Tools-->>Server: "结构化结果或 BusinessError"
    Server-->>Agent: "TextContent 或 isError=True"
```

**图示来源**
- [mcp_server/server.py:40-120](file://mcp_server/server.py#L40-L120)
- [mcp_server/tool_dispatcher.py:15-85](file://mcp_server/tool_dispatcher.py#L15-L85)

**章节来源**
- [mcp_server/server.py:1-200](file://mcp_server/server.py#L1-L200)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)

## 详细组件分析

### MCP Server：stdio 入口与能力注册
server.py 负责：
- 将 backend 目录加入 sys.path，使 mcp_server 可导入 commands/policy/reports 等后端模块。
- 初始化数据库（WAL 模式、自动迁移、触发器）。
- 初始化默认账本上下文。
- 注册 `list_tools`、`call_tool`、`list_resources`、`list_resource_templates`、`read_resource`、`list_prompts`、`get_prompt`。
- 将 BusinessError 转换为 MCP 的 `CallToolResult(isError=True)`，避免 client 端误判成功。

关键流程：
- `list_tools` 从 `tools.TOOL_TEMPLATES` 生成 MCP Tool 列表。
- `call_tool` 根据 name 查 `tools.TOOL_HANDLERS`，调用 handler，捕获 BusinessError 并格式化错误。
- `read_resource` 调用 `resources.read_resource`，同样把 BusinessError 转为结构化错误。
- `get_prompt` 调用 `prompts.get_prompt`，将消息内容包装为 PromptMessage。

**章节来源**
- [mcp_server/server.py:1-200](file://mcp_server/server.py#L1-L200)

### Tool Dispatcher：命令调度与安全写保护
tool_dispatcher.py 是 MCP 与后端命令层的唯一桥梁，铁律如下：
- 写操作必须走 `commands.dispatch`，禁止 server 直接 UPDATE 真相源表。
- operator 强制为 `'ai'`，便于审计追溯。
- 所有异常透传，不吞异常。

主要方法：
- `execute_command(cmd_cls, **kwargs)`：创建 Command、注入 account_id 和 operator，设置写权限 contextvar，commit 后关闭 session。
- `run_readonly(fn, *args, **kwargs)`：执行只读函数，不开写权限，适合查询类逻辑。
- `format_business_error(err)`：将 BusinessError 格式化为包含 code、message、action、action_data、data、ai_instruction 的结构。

**章节来源**
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)

### Account Context：当前账本上下文
account_context.py 维护进程级当前账本 ID，用于避免每次工具调用都显式传入 account_id。

关键行为：
- `init_default_account()`：从环境变量 `MCP_ACCOUNT_ID` 初始化；未配置时保持未选择。
- `set_current_account_id(account_id, instance_id)`：校验实例身份和账本存在后切换。
- `require_account_id()`：若当前无账本则抛 BusinessError，要求先选择账本。
- `get_connection_context()`：返回实例 identity、全部账本列表、当前账本。

上下文策略强调：
- 不使用数据库第一个账本作为默认值。
- 通过 MCP tool 或环境绑定明确选择账本。
- 实例身份不匹配时拒绝切换。

**章节来源**
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

### Prompts：预置对话模板
prompts.py 提供 system_overview、guide_month_close、explain_report、guide_purchase、guide_tax_declaration、guide_surcharge_declaration 等 prompt。

设计要点：
- 每个 prompt 会加载当前主体画像和政策快照。
- 若 period 未确认，不会用今天日期猜历史属期政策，而是返回取数指引。
- 渲染结果为 messages 列表，支持 text 和其他类型（其他类型暂按 text 处理）。
- prompts 本身不写库，主要用于引导 agent 和用户正确理解业务流程。

**章节来源**
- [mcp_server/prompts.py:1-200](file://mcp_server/prompts.py#L1-L200)

### Resources：只读数据资源
resources.py 暴露 `accounting://` URI 类型的只读资源，包括：
- `policy/vat`：增值税政策快照，ref_date 必填。
- `policy/vat/applicable`：结合当前账本数据的增值税适用判断。
- `report/balance-sheet`：资产负债表及 trace。
- `report/income-statement`：利润表。
- `ledger/accounts`：会计科目表。

特点：
- 仅读取，不产生副作用。
- 对政策类 resource 严格区分所属期 ref_date。
- 对需要当前账本的 resource，通过 account_context.require_account_id 校验。

**章节来源**
- [mcp_server/resources.py:1-200](file://mcp_server/resources.py#L1-L200)

## 工具函数参考
tools.py 暴露 18 个主工具，分为上下文、基础数据、销售、采购、费用、银行、固定资产、税务申报、月结、报表等类别。以下表格按职责分组说明名称、参数 schema、返回值、业务含义、前置条件、副作用和错误处理。

> 说明：参数 schema 由 `tools.TOOL_TEMPLATES` 中的 `inputSchema` 决定；实际调用时由 MCP Server 根据 name 查找 `tools.TOOL_HANDLERS` 执行。

| 工具名称 | 参数 schema | 返回值 | 业务含义 | 前置条件 | 副作用 | 错误处理 |
|---|---|---|---|---|---|---|
| `set_current_account` | `{account_id, instance_id}` | 结构化成功或错误信息 | 切换 MCP 进程当前账本 | instance_id 必须匹配运行时实例 | 修改全局 `_current_account_id` | 实例不匹配抛 BusinessError；账本不存在抛 BusinessError |
| `setup_basic_data` | 基础数据字段集合 | 成功或失败结果 | 初始化产品、客户、供应商、银行账户等基础数据 | 通常需在首次使用前运行 | 写入主数据 | 参数缺失抛 BusinessError |
| `list_products` | 可选筛选参数 | 产品列表 | 查询产品主数据 | 已选择账本 | 无写操作 | 未选择账本抛 BusinessError |
| `list_customers` | 可选筛选参数 | 客户列表 | 查询客户主数据 | 已选择账本 | 无写操作 | 未选择账本抛 BusinessError |
| `list_suppliers` | 可选筛选参数 | 供应商列表 | 查询供应商主数据 | 已选择账本 | 无写操作 | 未选择账本抛 BusinessError |
| `list_bank_accounts` | 可选筛选参数 | 银行账户列表 | 查询银行账户主数据 | 已选择账本 | 无写操作 | 未选择账本抛 BusinessError |
| `create_sale_order_with_invoice` | `{customer_name, sale_date, issue_date, invoice_no, amount_with_tax, tax_amount, items, payment_method}` | 订单、发票、分录预告、dry_run 标志 | 销售单加销项发票入账 | 真实票面信息完整；items 不含税合计与价税合计一致 | 登记 InvoiceIntake 草稿并派发 PostInvoiceIntake 正式入账 | 票号重复返回 already_posted；参数非法抛 BusinessError |
| `create_receipt` | `{receipt_type, amount, receipt_date, related_entity_type, related_entity_id, bank_account_id}` | 收款记录、分录预告 | 客户收款清应收账款 | 相关应收单据存在 | 生成收款凭证 | 金额或关联实体非法抛 BusinessError |
| `create_purchase_order_with_invoice` | `{supplier_name, purchase_date, issue_date, invoice_no, amount_with_tax, tax_amount, items, payment_method}` | 订单、发票、分录预告 | 采购单加进项发票入账 | 真实票面信息完整 | 登记收件草稿并正式入账 | 票号重复返回 already_posted |
| `create_expense` | `{category, amount, expense_date, functional_category, payment_method, description}` | 费用记录、分录预告 | 管理费用或其他费用录入 | 费用分类有效 | 生成费用凭证 | 分类或金额非法抛 BusinessError |
| `create_bank_entry` | `{entry_type, amount, transaction_date, description, bank_account_id}` | 银行流水、分录预告 | 银行手续费或利息处理 | 银行账户存在 | 生成银行分录 | 账户或金额非法抛 BusinessError |
| `create_fixed_asset` | `{name, cost, purchase_date, useful_life, salvage_rate, category}` | 固定资产记录 | 固定资产入账 | 成本和使用期限合理 | 生成固定资产凭证 | 资产数据非法抛 BusinessError |
| `batch_depreciate` | `{period}` | 折旧计提结果 | 批量计提固定资产折旧 | period 为 YYYY-MM | 生成折旧分录 | 期间格式非法抛 BusinessError |
| `declare_vat` | `{period, taxpayer_type}` | 增值税申报结果 | 按发票汇总计算增值税申报 | period 支持 YYYY-QQ 或 YYYY-MM | 生成增值税申报表 | 期间格式非法抛 BusinessError |
| `declare_surcharge` | `{period, urban_construction_tax_l1, education_surcharge_l1, local_education_surcharge_l1}` | 附加税申报结果 | 附加税申报 | 用户抄录 L1 金额 | 生成附加税申报表 | 期间或金额非法抛 BusinessError |
| `declare_income_tax` | `{period, declared_prepaid_cumulative, tax_supplement, actual_tax_payable, force}` | 企业所得税申报结果 | 企业所得税申报 | 期间合法；force 控制强制提交 | 生成所得税申报表 | 参数非法抛 BusinessError |
| `month_end_close` | `{period, taxpayer_type, require_confirm}` | 月结结果 | 5 步月结：折旧、算税、结转损益、年结、税务核对 | 月份未提前月结；通常需要二次确认 | 写入 PeriodClose 并影响报表 | 已月结月份拒绝写；未确认时返回需确认结果 |

通用约束：
- 真实票据规则：票号、开票日期、税额来自票面，不得编造或推导。
- 发票驱动：销售/采购工具先登记收件草稿，再派发正式入账。
- 会计分录预告：每个写 tool 返回 accounting_hint，说明借贷科目。
- operator='ai'：所有写操作走审计路径。
- 跨期和月结检查：业务日期早于当前月份且该月已月结时，应被拒绝或警告。

**章节来源**
- [mcp_server/tools.py:1-200](file://mcp_server/tools.py#L1-L200)

## 依赖关系分析
MCP 工具链依赖关系如下：

```mermaid
flowchart TD
    MCP["MCP Server"] --> TOOLS["tools.py"]
    MCP --> RES["resources.py"]
    MCP --> PROMPTS["prompts.py"]
    TOOLS --> DISPATCH["tool_dispatcher.py"]
    TOOLS --> CTX["account_context.py"]
    DISPATCH --> CMD["backend commands"]
    DISPATCH --> DB["database.SessionLocal"]
    RES --> CTX
    PROMPTS --> CTX
```

依赖特征：
- server.py 作为入口，耦合 tools、resources、prompts。
- tools.py 强依赖 tool_dispatcher 和 account_context。
- tool_dispatcher 反向依赖 database 和 backend commands。
- account_context 依赖 models、instance_identity、errors。
- resources.py 依赖 policy、reports、crud 等后端模块。

**图示来源**
- [mcp_server/server.py:1-200](file://mcp_server/server.py#L1-L200)
- [mcp_server/tools.py:1-200](file://mcp_server/tools.py#L1-L200)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)
- [mcp_server/resources.py:1-200](file://mcp_server/resources.py#L1-L200)
- [mcp_server/prompts.py:1-200](file://mcp_server/prompts.py#L1-L200)

**章节来源**
- [mcp_server/server.py:1-200](file://mcp_server/server.py#L1-L200)
- [mcp_server/tools.py:1-200](file://mcp_server/tools.py#L1-L200)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)

## 性能与稳定性特征
- 数据库初始化幂等：WAL 模式、自动迁移、触发器在 MCP server 启动时确保就绪。
- 写操作事务化：execute_command 在 dispatch 成功后 commit，失败时 rollback。
- 只读查询隔离：run_readonly 不开写权限，降低并发写冲突风险。
- 异常分层：BusinessError 走结构化错误；其他异常记录日志并返回 isError。
- 上下文线程安全：account_context 使用锁保护当前账本 ID。

优化建议：
- 对高频查询工具可考虑缓存只读结果，但需注意账本切换后的失效策略。
- 对跨期检查可复用已有 ledger/snapshot 查询，避免重复扫描 AccountMove。
- 对批量工具如 batch_depreciate 可增加进度反馈和分片提交。

[本节为一般性指导，不直接分析特定代码片段]

## AI Agent 调用示例

### 示例一：查询库存或主数据
目标：查看产品、客户、供应商或银行账户。

步骤：
1. 调用 `list_products`、`list_customers`、`list_suppliers` 或 `list_bank_accounts`。
2. 若返回未选择账本错误，先调用 `set_current_account` 或从 resources 中读取可用账本。
3. 对返回结果进行过滤、排序和展示。

注意：
- 这些工具只读，无副作用。
- 若未选择账本，会抛 BusinessError，要求先完成账本选择。

**章节来源**
- [mcp_server/tools.py:1-200](file://mcp_server/tools.py#L1-L200)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

### 示例二：创建采购入库
目标：根据真实发票创建采购订单并生成进项凭证。

步骤：
1. 从用户处取得供应商名称、采购日期、开票日期、真实票号、价税合计、税额、明细行、付款方式。
2. 调用 `create_purchase_order_with_invoice`。
3. 若返回 dry_run，向用户展示 accounting_hint 和金额摘要，请求确认。
4. 确认后再次调用同一工具并传入 `dry_run=False`。
5. 若票号已存在，系统返回关联已有发票，避免重复入账。

约束：
- 票号、开票日期、税额必须原样来自票面。
- items 的不含税合计须等于 `amount_with_tax - tax_amount`，允许微小舍入差。
- 若业务日期属于已过去月份且该月已月结，应提示补录会影响报表。

**章节来源**
- [mcp_server/tools.py:1-200](file://mcp_server/tools.py#L1-L200)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)

### 示例三：生成凭证
目标：通过业务单据自动生成会计分录。

说明：
- MCP 不提供独立“生成凭证”工具；凭证由业务工具（销售、采购、收款、付款、费用、银行、固定资产、折旧、月结、税务）自动产生。
- 可通过 `list_journal_entries`、`get_balance_sheet`、`get_income_statement` 查看凭证和报表。
- 若需要解释某笔分录，可使用 prompts 的 `explain_report` 或查询 resources 的资产负债表。

**章节来源**
- [mcp_server/tools.py:1-200](file://mcp_server/tools.py#L1-L200)
- [mcp_server/prompts.py:1-200](file://mcp_server/prompts.py#L1-L200)
- [mcp_server/resources.py:1-200](file://mcp_server/resources.py#L1-L200)

### 示例四：执行月末结账
目标：对指定月份执行月结。

步骤：
1. 确认 period 为 YYYY-MM。
2. 调用 `month_end_close(period, taxpayer_type, require_confirm=True)`。
3. 若返回需确认结果，向用户展示月结步骤和影响。
4. 用户确认后再次调用并传入 `require_confirm=False`。
5. 若该月已月结，系统应拒绝再次月结。

约束：
- 月结是危险操作，不可逆。
- 必须先完成折旧、算税、结转损益等前置步骤。
- 对历史期间补录需谨慎，避免破坏报表一致性。

**章节来源**
- [mcp_server/tools.py:1-200](file://mcp_server/tools.py#L1-L200)

## 安全限制与边界

### 安全限制
- 实例身份校验：切换账本时必须匹配运行时实例，否则抛 BusinessError。
- 账本选择强制：需要写操作的 tool 在未完成账本选择时会抛 BusinessError。
- 审计追踪：所有写操作 operator='ai'，便于审计。
- 写权限隔离：write permission contextvar 仅在 execute_command 作用域内开启。
- 真实票据约束：禁止伪造票号、开票日期、税额；票面信息不全时应询问用户。

### 只读模式
- resources 只提供只读数据。
- run_readonly 不设置写权限。
- list_*、get_*、prompt、resource 调用不应产生持久化写操作。

### 二次确认
- month_end_close 支持 require_confirm。
- dry_run 机制让 agent 先预览分录和金额，再执行真实写入。
- 对高风险操作，agent 应主动解释后果并等待用户确认。

### 对后端 REST API 的调用边界
- MCP server 通过 tool_dispatcher 调用后端 commands 层，不直接访问 REST API。
- 如果业务需要通过 REST API 集成外部系统，应在 backend services 或 commands 中实现，而不是在 MCP tools 中直接发起网络请求。
- 这样可保证 MCP 接口稳定、可审计、可测试，并与本地数据库事务保持一致。

**章节来源**
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/tools.py:1-200](file://mcp_server/tools.py#L1-L200)

## 故障排查

### 常见错误与定位
| 现象 | 可能原因 | 排查方式 |
|---|---|---|
| call_tool 返回未知 tool | name 不在 TOOL_HANDLERS | 检查 MCP client 是否调用已注册工具 |
| BusinessError 被误判为成功 | MCP Server 未设置 isError | 确认 server.py 捕获 BusinessError 并返回 isError=True |
| 未选择账本报错 | 未调用 set_current_account 或 MCP_ACCOUNT_ID 未配置 | 使用 get_connection_context 或 list_all_accounts 检查 |
| 实例不匹配 | instance_id 与运行时实例不一致 | 检查 MCP 客户端配置和服务器实例身份 |
| 月结失败 | 月份已月结或参数 period 格式错误 | 检查 period 是否为 YYYY-MM，并确认该月未月结 |
| 政策查询失败 | VAT 政策 ref_date 缺失或历史口径不支持 | 使用 resources 的 policy/vat 并传入正确 ref_date |

### 调试建议
- 查看 server.py 的日志输出，确认数据库初始化、账本选择和 tool 调用情况。
- 优先使用只读工具验证数据，再执行写操作。
- 对 dry_run 结果进行人工复核后再提交。
- 对 BusinessError 使用 format_business_error 的结构字段定位 code、message、action、ai_instruction。

**章节来源**
- [mcp_server/server.py:40-120](file://mcp_server/server.py#L40-L120)
- [mcp_server/tool_dispatcher.py:60-85](file://mcp_server/tool_dispatcher.py#L60-L85)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

## 结论
MCP AI Agent 接口以 server.py 为入口，通过 tools、resources、prompts 三类能力对外暴露记账系统。tool_dispatcher 是唯一写通道，确保所有写操作经过 commands 层、带上 operator='ai'、受写权限保护并可审计。account_context 保证多轮对话中能稳定维护当前账本。对于 AI Agent，最佳实践是先查询、再预览 dry_run、最后执行写操作；对高风险操作启用二次确认，对真实票据和数据来源保持严谨，对政策与报表使用 resources 和 prompts 提供的权威口径。