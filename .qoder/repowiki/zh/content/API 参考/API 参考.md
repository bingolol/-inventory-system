# API 参考

<cite>
**本文引用的文件**
- [README.md](file://README.md)
- [backend/main.py](file://backend/main.py)
- [backend/errors.py](file://backend/errors.py)
- [backend/routers/auth.py](file://backend/routers/auth.py)
- [backend/routers/products.py](file://backend/routers/products.py)
- [backend/routers/ai_capabilities.py](file://backend/routers/ai_capabilities.py)
- [mcp_server/server.py](file://mcp_server/server.py)
- [mcp_server/tools.py](file://mcp_server/tools.py)
- [mcp_server/tool_dispatcher.py](file://mcp_server/tool_dispatcher.py)
- [mcp_server/account_context.py](file://mcp_server/account_context.py)
</cite>

## 目录
1. [简介](#简介)
2. [项目结构与入口](#项目结构与入口)
3. [RESTful API 总览](#restful-api-总览)
4. [认证与鉴权](#认证与鉴权)
5. [错误码与异常处理](#错误码与异常处理)
6. [业务域接口说明](#业务域接口说明)
7. [MCP 协议接口](#mcp-协议接口)
8. [调用示例与调试技巧](#调用示例与调试技巧)
9. [性能与安全注意事项](#性能与安全注意事项)
10. [结论](#结论)

## 简介
本系统是一个面向中小企业的进销存管理平台，提供库存、采购销售、财务税务、银行流水、固定资产、个人财务、项目管理等业务的 RESTful API，并提供 MCP（Model Context Protocol）工具能力供 AI Agent 直接调用记账流程。

后端基于 FastAPI，通过中间件栈实现跨源访问、AI 网关、写权限控制、操作二次确认和实例绑定；前端静态资源由启动器托管在默认端口。所有写操作应优先使用规范 API，AI Agent 的权威写入口清单可通过 `/api/_ai/capabilities` 发现。

**章节来源**
- [README.md:1-165](file://README.md#L1-L165)

## 项目结构与入口
应用主进程在 `backend/main.py` 中创建 FastAPI 实例、注册全局异常处理器、挂载中间件，并按业务域引入路由前缀。启动时执行工作区初始化、数据库初始化、Truth Source 约束检查、中间件注册和审计监听。

```mermaid
graph TB
    Main["FastAPI 应用<br/>backend/main.py"] --> Routers["路由模块集合<br/>products / sales / purchases / inventory / ..."]
    Main --> Middleware["中间件栈<br/>CORS / AIGateway / WritePermission / Readonly / Confirm"]
    Main --> Errors["全局异常处理器<br/>BusinessError / AccountingError / Validation / Integrity / DB"]
    Main --> Static["前端静态资源<br/>frontend_static.py"]
    Routers --> Commands["命令层 dispatch"]
    Commands --> DB["数据库会话"]
```

**图示来源**
- [backend/main.py:1-200](file://backend/main.py#L1-L200)
- [backend/main.py:201-512](file://backend/main.py#L201-L512)

**章节来源**
- [backend/main.py:1-200](file://backend/main.py#L1-L200)
- [backend/main.py:201-512](file://backend/main.py#L201-L512)

## RESTful API 总览
后端按领域划分路由，统一挂载到 `/api/*` 前缀。典型分组如下：

| 领域 | URL 前缀 | 主要职责 |
|---|---|---|
| 认证 | `/api/auth` | 用户注册、登录、刷新令牌、修改密码、查询当前用户、登出 |
| 商品 | `/api/products` | 商品列表、详情、创建、更新、删除、分类枚举 |
| 供应商 | `/api/suppliers` | 供应商管理 |
| 客户 | `/api/customers` | 客户管理 |
| 采购 | `/api/purchases` | 采购订单、入库相关能力 |
| 销售 | `/api/sales` | 销售订单、开票、收款关联 |
| 库存 | `/api/inventory` | 库存查询、调整、盘点相关 |
| 发票 | `/api/invoices` | 发票登记、上传、认证、冲红、金额推导 |
| 费用 | `/api/expenses` | 费用录入与管理 |
| 固定资产 | `/api/fixed-assets` | 资产新增、折旧、状态管理 |
| 银行账户 | `/api/bank-accounts` | 银行账户主数据 |
| 银行流水 | `/api/bank-transactions` | 银行流水记录 |
| 付款 | `/api/payments` | 付款单管理 |
| 收款 | `/api/receipts` | 收款单管理 |
| 个人流水 | `/api/personal` | 个人收支流水 |
| 个人垫付 | `/api/personal-advances` | 其他应付款与个人垫付 |
| 项目成本 | `/api/projects` | 项目归集、成本来源、完工结转 |
| 期初余额 | `/api/opening-balances` | 期初账套数据 |
| 财务报表 | `/api/financial-reports` | 资产负债表、利润表、汇总、明细报表 |
| 现金流量 | `/api/cash-flows` | 现金流方向与记录 |
| 增值税报表 | `/api/tax-report` | 增值税申报数据 |
| 企业所得税报表 | `/api/income-tax-report` | 企业所得税申报数据 |
| 税务核对 | `/api/tax` | 税务差异检查与核对 |
| 税务申报 | `/api/tax` | 税务申报入口 |
| 对账管理 | `/api/reconciliations` | 对账任务与结果 |
| 银行对账 | `/api` | 银行对账专用路径 |
| 会计规则指引 | `/api` | 会计规则与指引 |
| 真实业务待办 | `/api/business-todos` | 真实业务待办查询与决策 |
| 历史税务证据 | `/api/historical-tax-evidence` | 历史证据材料管理 |
| 业务事实 | `/api/business-facts` | 业务事实登记 |
| 报表版本 | `/api/report-versions` | 报表版本快照 |
| 知识规则库 | `/api/knowledge` | 知识规则增删改查 |
| 数据导出 | `/api/export` | 报表或数据导出 |
| 操作日志 | `/api/logs` | 系统操作审计日志 |
| 热备份 | `/api/backup` | 数据库热备份 |
| 初始化 | `/api/bootstrap` | 首次初始化引导 |
| AI 能力发现 | `/api/_ai` | AI 可写端点清单 |
| 应收核销 | `/api/finance/receivable-reconciliation` | 应收账款核销 |
| 财务管理查询 | `/api/finance` | 财务查询与月末结账 |
| 前置条件检查 | `/api/check` | 销售/采购/费用入账前置校验 |
| 会计准则约束检查 | `/api/accounting` | 会计准则一致性检查 |
| 资料收件 | `/api/intakes` | 票据原件采集与预演 |
| 报表解释与警告 | `/api` | 报表下钻、告警、填列建议、说明草稿 |

以上分组由 `backend/main.py` 中的 `app.include_router(...)` 声明决定。GET 查询类接口通常开放给 AI；POST/PUT/DELETE/PATCH 写接口受 AIGatewayMiddleware 控制，非规范写入口会返回 403。

**章节来源**
- [backend/main.py:201-512](file://backend/main.py#L201-L512)

## 认证与鉴权
### 认证方式
系统采用基于令牌的认证机制，适用于 Web 前端和外部客户端。

| 接口 | 方法 | 说明 | 认证要求 |
|---|---:|---|---|
| `/api/auth/register` | POST | 首次注册管理员账号并创建默认账本 | 无 |
| `/api/auth/auto-login` | POST | 首次自动登录，仅数据库无用户时可用 | 无 |
| `/api/auth/login` | POST | 用户名密码登录，返回 access_token 和 refresh_token | 无 |
| `/api/auth/refresh` | POST | 刷新 access_token | 无（需要有效 refresh_token） |
| `/api/auth/change-password` | POST | 修改密码 | Bearer Token |
| `/api/auth/me` | GET | 获取当前用户信息 | Bearer Token |
| `/api/auth/logout` | POST | 登出并清除当前 access_token | Bearer Token |
| `/api/auth/has-users` | GET | 判断是否已有用户 | 无 |

请求体字段包括用户名、密码、新旧密码、刷新令牌等，具体以对应 Pydantic schema 为准；响应包含令牌、过期时间、用户名和账本编号。

### 鉴权与上下文头
除认证接口外，大多数业务接口依赖以下上下文：

| 头部 | 用途 | 说明 |
|---|---|---|
| `Authorization` | 用户登录态 | 格式为 `Bearer <access_token>` |
| `X-Account-ID` | 当前账本 | 必填的业务账本编号 |
| `X-Operator` | 操作者标识 | 用于审计追踪 |

AI Agent 通过 MCP 工具调用时，由工具调度器注入 `operator='ai'` 和当前账本上下文，无需手动设置这些头。

### 安全中间件
后端中间件栈从外到内包括：

1. **AIGatewayMiddleware**：限制 AI 调用的写接口，只允许 `/api/_ai/capabilities` 返回的规范写端点。
2. **WritePermissionMiddleware**：为放行后的写请求设置写权限上下文。
3. **ReadonlyMiddleware**：阻止删除历史数据的危险写操作。
4. **ConfirmMiddleware**：对高风险写操作触发二次确认。
5. **InstanceBindingMiddleware**：确保请求属于同一运行实例。

```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant Gateway as "AIGatewayMiddleware"
    participant Perm as "WritePermissionMiddleware"
    participant ReadOnly as "ReadonlyMiddleware"
    participant Confirm as "ConfirmMiddleware"
    participant Router as "业务路由"
    
    Client->>Gateway: HTTP 请求
    Gateway->>Perm: 白名单检查
    Perm->>ReadOnly: 写入权限判定
    ReadOnly->>Confirm: 危险操作二次确认
    Confirm->>Router: 进入控制器
    Router-->>Client: JSON 响应
```

**图示来源**
- [backend/main.py:1-200](file://backend/main.py#L1-L200)

**章节来源**
- [backend/routers/auth.py:1-298](file://backend/routers/auth.py#L1-L298)
- [backend/main.py:1-200](file://backend/main.py#L1-L200)

## 错误码与异常处理
系统统一通过 `BusinessError` 表达业务错误，并通过全局异常处理器转换为结构化 JSON 响应。通用结构包含错误码、消息、action 指令、action_data、附加 data 和 ai_instruction。

### 常见 HTTP 状态码

| 状态码 | 含义 | 典型场景 |
|---:|---|---|
| 200 | 成功 | 查询、创建、更新、删除成功 |
| 400 | 请求参数错误 | 字段缺失、类型错误、枚举非法 |
| 401 | 未认证 | 令牌无效、用户不存在 |
| 403 | 禁止访问 | AI 调用非规范写端点、实例不匹配 |
| 404 | 资源不存在 | 商品、供应商、客户、订单等实体找不到 |
| 409 | 数据冲突 | SKU 重复、唯一约束冲突 |
| 422 | 参数校验失败 | Pydantic 校验失败、业务规则校验失败 |
| 429 | 频率限制 | 登录尝试过多 |
| 500 | 内部错误 | 数据库异常、未处理异常 |

### 业务错误码分组
错误码集中在 `backend/errors.py`，按领域分组：

| 领域 | 代表性错误码 |
|---|---|
| 库存 | `INVENTORY_INSUFFICIENT`、`INVENTORY_NEGATIVE_AMOUNT` |
| 订单 | `ORDER_NOT_FOUND`、`ORDER_INVALID_STATE`、`ORDER_EMPTY_ITEMS` |
| 发票 | `INVOICE_NOT_FOUND`、`INVOICE_DUPLICATE_NUMBER`、`INTAKE_*` |
| 财务 | `BALANCE_ALREADY_EXISTS`、`PERIOD_CLOSED`、`DUPLICATE_DECLARATION` |
| 商品 | `PRODUCT_NOT_FOUND`、`PRODUCT_HAS_TRANSACTIONS` |
| 账本 | `ACCOUNT_NOT_FOUND`、`ACCOUNT_SELECTION_REQUIRED`、`INSTANCE_MISMATCH` |
| 合作伙伴 | `SUPPLIER_NOT_FOUND`、`CUSTOMER_NOT_FOUND` |
| 现金流 | `CASH_FLOW_NOT_FOUND` |
| 费用 | `EXPENSE_NOT_FOUND`、`EXPENSE_CATEGORY_INVALID` |
| 固定资产 | `FIXED_ASSET_NOT_FOUND` |
| 银行账户 | `BANK_ACCOUNT_NOT_FOUND` |
| 个人财务 | `PERSONAL_CATEGORY_INVALID` |
| 项目成本 | `PROJECT_NOT_FOUND`、`PROJECT_COST_SOURCE_FORBIDDEN` |
| 会计准则 | `RULE_VIOLATION` |
| 通用 | `VALIDATION_ERROR`、`TRUTH_SOURCE_FIELD_MISSING`、`DUPLICATE_ENTRY` |

当出现 `BusinessError` 时，HTTP 状态码由 `ERROR_STATUS_MAP` 映射；`AccountingError` 会保留法规依据、计算明细和 AI 修正提示；Pydantic 校验错误会被翻译为中文字段名和合法值提示；数据库唯一冲突返回 409 并提示 SKU 重复。

**章节来源**
- [backend/errors.py:1-200](file://backend/errors.py#L1-L200)
- [backend/main.py:201-512](file://backend/main.py#L201-L512)

## 业务域接口说明
下面以商品管理和认证为例，说明接口风格、请求响应结构和错误处理方式。其他业务域遵循相同模式：查询返回分页或实体对象，写操作返回 `OperationResult` 风格的摘要、实体类型、实体 ID 和 AI 提示。

### 商品管理
| 方法 | URL | 说明 | 主要参数 | 响应 |
|---|---|---|---|---|
| GET | `/api/products` | 商品列表 | `skip`、`limit`、`search`、`sku`、`category` | 分页对象 |
| POST | `/api/products` | 创建商品 | 名称、编码、分类、单位、进价、售价、最低库存、是否管理库存、描述、初始库存及日期 | 创建结果 |
| GET | `/api/products/{product_id}` | 商品详情 | 路径参数 `product_id` | 商品对象 |
| PUT | `/api/products/{product_id}` | 更新商品 | 同上部分字段 | 更新结果 |
| DELETE | `/api/products/{product_id}` | 删除商品 | 路径参数 `product_id` | 删除结果 |
| GET | `/api/products/categories/list` | 分类枚举 | 无 | 分类字符串列表 |

商品列表返回 `current_stock`，即 L4 层级库存数量；创建、更新、删除均通过命令层 `dispatch` 执行业务逻辑，并由 `unit_of_work` 管理事务。

**章节来源**
- [backend/routers/products.py:1-156](file://backend/routers/products.py#L1-L156)

### 认证接口
| 方法 | URL | 说明 | 请求体关键字段 | 响应关键字段 |
|---|---:|---|---|---|
| GET | `/api/auth/has-users` | 是否已有用户 | 无 | `hasUsers` |
| POST | `/api/auth/register` | 注册管理员 | `username`、`password` | `access_token`、`refresh_token`、`username`、`account_id`、`expires_in` |
| POST | `/api/auth/auto-login` | 首次自动登录 | 无 | 同登录响应 |
| POST | `/api/auth/login` | 登录 | `username`、`password` | 同注册响应 |
| POST | `/api/auth/refresh` | 刷新令牌 | `refresh_token` | `access_token`、`expires_in` |
| POST | `/api/auth/change-password` | 修改密码 | `old_password`、`new_password` | 成功消息 |
| GET | `/api/auth/me` | 当前用户 | 无 | `username`、`account_id`、`is_active` |
| POST | `/api/auth/logout` | 登出 | 无 | `message` |

登录接口有进程内登录频率限制，5 分钟内超过阈值返回 429；旧哈希密码兼容迁移；登出仅删除当前 access_token 哈希，不影响其他设备。

**章节来源**
- [backend/routers/auth.py:1-298](file://backend/routers/auth.py#L1-L298)

### 其他业务域
由于路由数量较多，其余领域接口遵循以下统一约定：

- 查询接口：GET，支持分页、搜索、过滤，返回 `PaginatedResponse` 或实体对象。
- 创建接口：POST，请求体对应 Pydantic Create Schema，成功后返回 `OperationResult`。
- 更新接口：PUT，请求体对应 Update Schema。
- 删除接口：DELETE，返回被删除实体的摘要。
- 状态机接口：如订单确认、冲红、认证、反月结等，通常结合前置检查和确认流程。
- 报表接口：GET，按期间、模板、锚点查询，可能返回多张报表或带缺失项的填充建议。
- 风险接口：如删除历史数据、覆盖申报、反月结，通常会触发 ConfirmMiddleware 二次确认。

具体 URL 与字段定义应以各路由文件和对应 `schemas` 为准。

## MCP 协议接口
MCP Server 是独立进程，通过标准输入输出与 AI Agent 通信，负责暴露记账工具、资源和提示词模板，并将调用桥接到后端命令层。

### 连接协议
- 传输方式：stdio
- 启动方式：`python -m mcp_server.server`
- 服务器名称：`inventory-mcp`
- 服务器版本：`0.1.0`
- 能力：Tools、Resources、Prompts

MCP 客户端应先调用 `initialize`，再调用 `tools/list` 获取工具列表，然后按需调用 `tools/call`。

```mermaid
sequenceDiagram
    participant Agent as "AI Agent"
    participant MCP as "MCP Server"
    participant Dispatcher as "Tool Dispatcher"
    participant Commands as "Commands Layer"
    participant DB as "Database"
    
    Agent->>MCP: initialize
    MCP->>DB: init_db()
    MCP->>MCP: init_default_account()
    Agent->>MCP: tools/list
    MCP-->>Agent: Tool[]
    Agent->>MCP: tools/call(name, arguments)
    MCP->>Dispatcher: execute_command(...)
    Dispatcher->>Commands: dispatch(cmd, db)
    Commands->>DB: 读写业务数据
    DB-->>Commands: OperationResult
    Commands-->>Dispatcher: 结果
    Dispatcher-->>MCP: 结果
    MCP-->>Agent: CallToolResult
```

**图示来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)

### 消息格式
- `tools/list`：返回工具名称、描述和输入 JSON Schema。
- `tools/call`：传入工具名和参数字典；成功返回文本内容，失败返回 `CallToolResult(isError=True)`。
- `resources/read`：读取 URI 对应的资源，返回 JSON 字符串。
- `prompts/get`：渲染提示词模板，返回结构化消息。

### 工具定义
`mcp_server/tools.py` 维护 `TOOL_TEMPLATES` 和 `TOOL_HANDLERS`，将工具名映射到 Python 函数。工具类别包括：

| 类别 | 工具示例 | 职责 |
|---|---|---|
| 上下文 | `set_current_account` | 设置当前账本 |
| 基础数据 | `setup_basic_data`、`list_products`、`list_customers`、`list_suppliers`、`list_bank_accounts` | 主数据准备与查询 |
| 销售 | `create_sale_order_with_invoice`、`create_receipt` | 发票驱动销售、收款 |
| 采购 | `create_purchase_order_with_invoice` | 发票驱动采购 |
| 费用 | `create_expense` | 费用入账 |
| 银行 | `create_bank_entry` | 银行分录 |
| 固定资产 | `create_fixed_asset`、`batch_depreciate` | 资产新增与批量折旧 |
| 税务申报 | `declare_vat`、`declare_surcharge`、`declare_income_tax` | 增值税、附加税、企业所得税 |
| 月结 | `month_end_close` | 期末损益结转 |
| 报表 | `get_balance_sheet`、`get_income_statement` | 资产负债表、利润表 |
| 资料收件 | `get_invoice_intake`、`extract_invoice_intake`、`save_intake_business_facts`、`preview_intake_business`、`execute_intake_business` | 票据采集、事实补充、预演和执行 |
| 报表版本 | `save_report_version`、`attach_report_evidence`、`review_report_evidence`、`declare_report_submission`、`export_report_version` | 版本快照、证据、报送声明 |
| 业务待办 | `get_business_todos`、`save_todo_decision` | 真实业务待办 |
| 财务报表 | `get_financial_report` | 统一分类报表 |
| 税务核对 | `check_tax` | 税务差异检查 |
| 报表解释 | `get_number_trace`、`list_report_warnings`、`get_report_fill_list`、`decide_report_warning`、`save_report_baseline`、`save_explanation_draft`、`confirm_explanation_draft` | 数字下钻、告警、填列建议、说明草稿 |
| 连接上下文 | `get_connection_context` | 返回实例身份和可选账本 |

所有写工具返回结构化结果，包含 `ok`、`dry_run`、`operation`、`message`、`accounting_hint`、金额信息和额外数据；失败时抛出 `BusinessError`，由 MCP 包装为 `isError=True` 的结果。

### 上下文管理
`mcp_server/account_context.py` 维护进程级当前账本 ID：

- 启动时从环境变量 `MCP_ACCOUNT_ID` 读取。
- 未配置时保持未选择，不会自动取数据库第一个账本。
- 通过 `set_current_account` 工具切换账本。
- 需要写操作的 tool 调用 `require_account_id()`，未选择账本时报 `ACCOUNT_SELECTION_REQUIRED`。
- 切换账本时会校验实例 ID 和账本存在性。

```mermaid
flowchart TD
    Start["MCP 进程启动"] --> CheckEnv{"是否配置 MCP_ACCOUNT_ID"}
    CheckEnv -->|是| SetDefault["设置默认账本"]
    CheckEnv -->|否| Idle["保持未选择"]
    SetDefault --> Ready["就绪"]
    Idle --> Ready
    Ready --> ToolCall{"是否调用写工具"}
    ToolCall -->|是| RequireAccount["require_account_id()"]
    RequireAccount --> HasAccount{"是否已选账本"}
    HasAccount -->|否| Error["返回 ACCOUNT_SELECTION_REQUIRED"]
    HasAccount -->|是| Execute["执行命令"]
    ToolCall -->|否| Return["返回只读结果"]
```

**图示来源**
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)

### 安全限制
- 写操作必须走 `commands.dispatch`，禁止 MCP server 直接 UPDATE 真相源表。
- 写操作强制 `operator='ai'`，便于审计追溯。
- 数据库会话关闭时关闭 `expire_on_commit`，避免 agent 无法序列化新建对象的 id。
- 写权限通过 `_request_write_perm` 上下文变量注入，与后端 `WritePermissionMiddleware` 等价。
- 异常不吞，全部透传给 agent；`BusinessError` 被格式化为六字段 MCP 错误。
- 账本切换需匹配实例 ID，防止跨实例误操作。

**章节来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/tools.py:1-500](file://mcp_server/tools.py#L1-L500)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

## 调用示例与调试技巧
### curl 示例
以下为常见 REST 接口的调用思路。实际字段请以对应 schema 为准。

- 注册管理员：
  ```bash
  curl -X POST http://localhost:8000/api/auth/register \
    -H "Content-Type: application/json" \
    -d '{"username":"admin","password":"your_password"}'
  ```

- 登录：
  ```bash
  curl -X POST http://localhost:8000/api/auth/login \
    -H "Content-Type: application/json" \
    -d '{"username":"admin","password":"your_password"}'
  ```

- 刷新令牌：
  ```bash
  curl -X POST http://localhost:8000/api/auth/refresh \
    -H "Content-Type: application/json" \
    -d '{"refresh_token":"your_refresh_token"}'
  ```

- 查询当前用户：
  ```bash
  curl http://localhost:8000/api/auth/me \
    -H "Authorization: Bearer your_access_token"
  ```

- 创建商品：
  ```bash
  curl -X POST http://localhost:8000/api/products \
    -H "Content-Type: application/json" \
    -H "X-Account-ID: 1" \
    -H "X-Operator: admin" \
    -d '{
      "name":"示例商品",
      "sku":"SKU-001",
      "category":"标准品",
      "unit":"件",
      "purchase_price":100,
      "sale_price":150,
      "min_stock":10,
      "track_inventory":true,
      "description":"测试商品"
    }'
  ```

- 查询商品列表：
  ```bash
  curl "http://localhost:8000/api/products?search=示例&sku=SKU-001&skip=0&limit=20" \
    -H "X-Account-ID: 1"
  ```

- 查询 AI 能力：
  ```bash
  curl http://localhost:8000/api/_ai/capabilities
  ```

### MCP 调用思路
MCP 客户端不应直接拼接 HTTP 调用 MCP Server，而应使用 MCP SDK 或支持 stdio 的 MCP client：

1. 启动 MCP Server：`python -m mcp_server.server`
2. 初始化连接：`initialize(server_name="inventory-mcp")`
3. 列出工具：`tools/list`
4. 选择账本：`tools/call("set_current_account", {"account_id": 1})`
5. 调用记账工具：`tools/call("create_sale_order_with_invoice", {...})`
6. 处理返回：成功为文本 JSON，失败为 `isError=True` 的结构化错误。

### 常见错误处理
| 现象 | 可能原因 | 处理建议 |
|---|---|---|
| 401 | 缺少 Authorization、token 过期或无效 | 重新登录或刷新 token |
| 403 | AI 调用了非规范写端点 | 先调用 `/api/_ai/capabilities`，改用规范端点 |
| 404 | 实体 ID 不存在 | 检查路径参数和业务依赖实体是否存在 |
| 409 | SKU 重复或唯一约束冲突 | 更换编码或清理冲突数据 |
| 422 | 字段缺失、类型错误或枚举非法 | 查看响应中的 `details`、`fields` 和 `ai_instruction` |
| 429 | 登录尝试过多 | 等待 5 分钟后再试 |
| 500 | 数据库或未知异常 | 查看服务端日志，不要盲目重试 |
| MCP `isError=true` | BusinessError 或工具参数错误 | 解析返回 JSON 中的 code、message、action、data |

### 调试技巧
- 后端调试模式可通过 uvicorn 启动：`uvicorn main:app --reload --host 127.0.0.1 --port 8000`。
- 日志写入工作区 `app.log`，同时输出到 stdout/stderr。
- 环境变量 `SKIP_HARD_CONSTRAINTS=1` 可跳过启动硬约束检查，仅用于调试。
- 环境变量 `CORS_ORIGINS` 可追加允许的前端源。
- 工作区根目录包含 `inventory.db`、`uploads/images`、`app.log`、`port.txt`。
- 如果 AI 报“未知 tool”，检查 MCP Server 是否正确加载 `tools.TOOL_TEMPLATES`。
- 如果 MCP 报账本未选择，先调用 `get_connection_context` 或 `set_current_account`。
- 如果业务报错包含 `ai_instruction`，应按其指示停止重试、修正字段或联系管理员。

**章节来源**
- [README.md:1-165](file://README.md#L1-L165)
- [backend/routers/auth.py:1-298](file://backend/routers/auth.py#L1-L298)
- [backend/routers/products.py:1-156](file://backend/routers/products.py#L1-L156)
- [backend/routers/ai_capabilities.py:1-35](file://backend/routers/ai_capabilities.py#L1-L35)
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/tools.py:1-500](file://mcp_server/tools.py#L1-L500)

## 性能与安全注意事项
- 查询接口应使用分页参数，避免一次性拉取大量主数据。
- 写接口应优先使用命令层，避免绕过业务规则和审计。
- AI 写操作必须使用规范端点，否则会被网关拦截。
- 高并发场景下注意登录频率限制和数据库会话生命周期。
- 生产环境应限制 CORS 来源，不要使用通配符。
- 敏感信息如密码不应出现在日志或 API 响应中。
- MCP 工具返回的金额建议使用浮点数或字符串序列化，避免 Decimal 直接暴露给 AI。
- 重要写操作应结合 ConfirmMiddleware 进行二次确认。

[本节为通用指导，不直接分析具体代码文件]

## 结论
本系统的 REST API 以领域路由组织，覆盖库存、供应链、销售、财务、税务、银行、资产、个人财务、项目管理等业务；认证采用 Bearer Token，上下文依赖 `X-Account-ID` 和 `X-Operator`；所有业务错误通过 `BusinessError` 结构化返回。MCP 协议则提供标准化的工具接口，让 AI Agent 通过 `tools/list` 和 `tools/call` 调用记账能力，并在工具调度层保证审计、事务、账本上下文和安全限制。

对于集成方，建议：

1. 先调用 `/api/_ai/capabilities` 确认 AI 可写端点。
2. 使用认证接口获取 token，或在 MCP 环境中通过 `get_connection_context` 发现账本。
3. 严格处理 4xx/5xx 和 MCP `isError` 响应。
4. 遇到 422 时根据 `details` 和 `ai_instruction` 修正输入。
5. 所有写操作优先使用命令层封装的规范接口，不自行拼 SQL 或直接改表。

[本节为总结，不直接分析具体代码文件]