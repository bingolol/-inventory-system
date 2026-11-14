# AI 集成

<cite>
**本文引用的文件**
- [README.md](file://README.md)
- [mcp_server/__init__.py](file://mcp_server/__init__.py)
- [mcp_server/server.py](file://mcp_server/server.py)
- [mcp_server/tool_dispatcher.py](file://mcp_server/tool_dispatcher.py)
- [mcp_server/account_context.py](file://mcp_server/account_context.py)
- [mcp_server/prompts.py](file://mcp_server/prompts.py)
- [mcp_server/resources.py](file://mcp_server/resources.py)
- [mcp_server/tools.py](file://mcp_server/tools.py)
- [backend/ai_gateway.py](file://backend/ai_gateway.py)
</cite>

## 目录
1. [简介](#简介)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [详细组件分析](#详细组件分析)
6. [依赖关系分析](#依赖关系分析)
7. [性能与并发特性](#性能与并发特性)
8. [安全边界与二次确认](#安全边界与二次确认)
9. [Agent 集成示例](#agent-集成示例)
10. [自定义工具开发指南](#自定义工具开发指南)
11. [调试方法](#调试方法)
12. [错误处理规范](#错误处理规范)
13. [外部 AI 模型适配](#外部-ai-模型适配)
14. [结论](#结论)

## 简介
本文件系统化说明基于 Model Context Protocol（MCP）的 AI 集成实现。MCP server 作为端侧 Agent 与进销存系统之间的协议适配层，负责：
- 暴露工具、提示词模板和只读资源；
- 管理当前账本上下文；
- 将 MCP 调用桥接到后端命令层；
- 统一错误格式、审计写操作并限制 Agent 只能访问受控能力。

面向使用者的入口文档位于仓库根 README，其中明确“AI Agent 使用手册”应遵循 `docs/操作/模板/README.md`，并要求所有记账操作通过 API 完成，禁止用文本或表格替代真实业务录入。

**章节来源**
- [README.md:1-165](file://README.md#L1-L165)

## 项目结构
MCP 相关代码集中在 `mcp_server` 包中，按职责拆分为服务器入口、工具分发、工具实现、账本上下文、提示词模板和资源访问器。后端提供 AI 接口网关，用于对 REST API 进行 Agent 白名单控制；MCP 则通过 stdio 协议直接驱动 Python 后端命令层。

```mermaid
graph TB
    subgraph "MCP 服务"
        Server["server.py<br/>MCP 服务器入口"]
        Dispatcher["tool_dispatcher.py<br/>命令分发与事务"]
        Tools["tools.py<br/>业务工具实现"]
        Context["account_context.py<br/>账本上下文"]
        Prompts["prompts.py<br/>提示词模板"]
        Resources["resources.py<br/>只读资源"]
    end

    subgraph "后端系统"
        BackendDB["database.py<br/>数据库会话"]
        Commands["commands/*<br/>业务命令层"]
        Policies["policy/*<br/>政策快照"]
        Reports["reports/*<br/>报表引擎"]
    end

    subgraph "外部"
        Agent["外部 AI Agent"]
        RESTAPI["REST API + AI 网关"]
    end

    Agent --> Server
    Server --> Dispatcher
    Server --> Prompts
    Server --> Resources
    Dispatcher --> Commands
    Dispatcher --> BackendDB
    Tools --> Dispatcher
    Tools --> Context
    Prompts --> Context
    Resources --> Context
    RESTAPI --> BackendDB
```

**图表来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/tools.py:1-200](file://mcp_server/tools.py#L1-L200)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)
- [mcp_server/prompts.py:1-200](file://mcp_server/prompts.py#L1-L200)
- [mcp_server/resources.py:1-200](file://mcp_server/resources.py#L1-L200)
- [backend/ai_gateway.py:1-200](file://backend/ai_gateway.py#L1-L200)

**章节来源**
- [mcp_server/__init__.py:1-10](file://mcp_server/__init__.py#L1-L10)
- [mcp_server/server.py:1-60](file://mcp_server/server.py#L1-L60)

## 核心组件
- **MCP 服务器**：注册工具列表、提示词模板和只读资源模板，处理 `call_tool` 和 `read_resource` 请求。
- **工具分发器**：创建数据库会话、注入当前账本、设置写权限上下文、强制 `operator='ai'`、提交或回滚事务，并将 `BusinessError` 转换为 MCP 错误结构。
- **工具实现**：封装发票驱动的销售、采购、费用、银行、固定资产、税务申报、月结和报表等工具，提供参数校验、预演结果和会计分录提示。
- **账本上下文**：维护进程级当前账本 ID，支持环境变量绑定、实例身份校验、账本切换和选择缺失时的错误提示。
- **提示词模板**：为 Agent 提供系统总览、月结引导、报表解释、采购引导和税务申报引导，并注入主体画像和政策快照。
- **资源访问器**：提供增值税政策快照、资产负债表、利润表和科目表等只读数据，URI 寻址并按所属期加载政策。
- **AI 接口网关**：对 REST API 暴露规范写接口白名单，拦截未授权 Agent 写操作，并与 MCP 形成互补的安全边界。

**章节来源**
- [mcp_server/server.py:61-170](file://mcp_server/server.py#L61-L170)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/tools.py:1-120](file://mcp_server/tools.py#L1-L120)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)
- [mcp_server/prompts.py:1-120](file://mcp_server/prompts.py#L1-L120)
- [mcp_server/resources.py:1-120](file://mcp_server/resources.py#L1-L120)
- [backend/ai_gateway.py:1-120](file://backend/ai_gateway.py#L1-L120)

## 架构总览
MCP 架构采用“协议适配层 + 命令层”分离：MCP server 不直接修改真相源表，而是把写操作交给 `commands.dispatch`，由后端领域逻辑保证一致性。读操作通过只读函数执行查询，避免误开写权限。

```mermaid
sequenceDiagram
    participant Agent as "外部 AI Agent"
    participant MCP as "MCP 服务器"
    participant Dispatcher as "工具分发器"
    participant DB as "数据库会话"
    participant Commands as "命令层"
    participant Policy as "政策模块"

    Agent->>MCP: "调用 call_tool"
    MCP->>Dispatcher: "execute_command(cmd, kwargs)"
    Dispatcher->>DB: "创建会话并设置写权限"
    Dispatcher->>Commands: "dispatch(cmd)"
    Commands->>Policy: "读取政策快照"
    Policy-->>Commands: "返回适用口径"
    Commands->>DB: "写入业务数据"
    DB-->>Commands: "提交成功"
    Commands-->>Dispatcher: "返回结果"
    Dispatcher-->>MCP: "JSON 结果"
    MCP-->>Agent: "TextContent 或错误"
```

**图表来源**
- [mcp_server/server.py:90-140](file://mcp_server/server.py#L90-L140)
- [mcp_server/tool_dispatcher.py:20-70](file://mcp_server/tool_dispatcher.py#L20-L70)
- [mcp_server/tools.py:1-120](file://mcp_server/tools.py#L1-L120)

**章节来源**
- [mcp_server/server.py:1-120](file://mcp_server/server.py#L1-L120)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)

## 详细组件分析

### MCP 服务器：工具注册、提示词与资源
服务器模块是 MCP stdio 协议的入口，主要职责包括：
- 初始化数据库连接；
- 初始化默认账本上下文；
- 注册 `list_tools`、`call_tool`、`list_resources`、`list_resource_templates`、`read_resource`、`list_prompts`、`get_prompt`；
- 捕获 `BusinessError` 并将其包装为 MCP 错误响应；
- 将资源返回内容序列化为 JSON。

```mermaid
flowchart TD
    Start["启动 MCP 服务器"] --> InitDB["初始化数据库"]
    InitDB --> InitContext["初始化账本上下文"]
    InitContext --> RegisterTools["注册工具列表"]
    RegisterTools --> RegisterPrompts["注册提示词模板"]
    RegisterPrompts --> RegisterResources["注册只读资源模板"]
    RegisterResources --> Loop["进入 MCP stdio 主循环"]
    Loop --> CallTool["接收 call_tool 请求"]
    CallTool --> Dispatch["调用 tools.TOOL_HANDLERS"]
    Dispatch --> Result["返回 TextContent 或错误"]
```

**图表来源**
- [mcp_server/server.py:1-120](file://mcp_server/server.py#L1-L120)

**章节来源**
- [mcp_server/server.py:1-120](file://mcp_server/server.py#L1-L120)

### 工具分发器：事务、权限与审计
工具分发器承担 MCP 与后端命令层之间的桥梁职责：
- 自动注入 `account_id`；
- 强制 `operator='ai'`；
- 使用 `SessionLocal` 管理数据库会话；
- 开启写权限上下文变量；
- 成功时提交事务，失败时回滚；
- 格式化 `BusinessError` 为 MCP 错误结构；
- 提供 `run_readonly` 供查询类工具使用。

```mermaid
classDiagram
    class ToolDispatcher {
        +execute_command(cmd_cls, kwargs) Any
        +run_readonly(fn, args, kwargs) Any
        +format_business_error(err) dict
    }

    class SessionLocal {
        +__enter__()
        +__exit__()
        +expire_on_commit bool
    }

    class BusinessError {
        +code
        +message
        +action
        +action_data
        +data
        +ai_instruction
    }

    ToolDispatcher --> SessionLocal : "创建会话"
    ToolDispatcher --> BusinessError : "转换错误"
```

**图表来源**
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)

**章节来源**
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)

### 工具实现：发票驱动的业务录入与查询
工具模块是 MCP 对外暴露的业务能力集合，包含上下文、基础数据、销售、采购、费用、银行、固定资产、税务申报、月结和报表等工具。其设计铁律包括：
- 真实票据字段必须来自票面；
- 发票驱动先登记收件草稿再正式入账；
- 每个写工具返回会计分录提示；
- 所有写操作标记 `operator='ai'`；
- 提供 dry_run 预演能力；
- 校验业务日期、期间格式、必填参数。

```mermaid
flowchart TD
    Entry["工具调用入口"] --> Validate["参数校验"]
    Validate --> PeriodCheck{"期间是否有效?"}
    PeriodCheck -->|否| Error["返回 BusinessError"]
    PeriodCheck -->|是| DryRun{"dry_run?"}
    DryRun -->|是| Preview["生成预演结果"]
    DryRun -->|否| Execute["调用命令层执行业务"]
    Execute --> Commit["提交事务"]
    Commit --> Hint["附加会计分录提示"]
    Hint --> Return["返回工具结果"]
    Preview --> Return
    Error --> Return
```

**图表来源**
- [mcp_server/tools.py:1-200](file://mcp_server/tools.py#L1-L200)

**章节来源**
- [mcp_server/tools.py:1-200](file://mcp_server/tools.py#L1-L200)

### 账本上下文：当前账本与实例身份
账本上下文维护进程内当前账本 ID，并提供：
- 从环境变量 `MCP_ACCOUNT_ID` 初始化默认账本；
- 获取当前账本 ID；
- 获取连接上下文（实例身份、可用账本、当前账本）；
- 切换当前账本前校验实例 ID 和账本存在性；
- 要求当前账本已选择，否则抛出账户选择缺失错误；
- 列出所有账本供 Agent 选择。

```mermaid
stateDiagram-v2
    [*] --> 未选择
    未选择 --> 已选择 : "set_current_account_id(账本ID, 实例ID)"
    已选择 --> 已选择 : "切换其他账本"
    未选择 --> 错误 : "require_account_id() 且未选择"
    已选择 --> 错误 : "实例ID不匹配或账本不存在"
```

**图表来源**
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

**章节来源**
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

### 提示词模板：对话脚手架与政策注入
提示词模块提供多个引导模板，包括系统总览、月结引导、报表解释、采购引导和税务申报引导。每个模板会：
- 读取当前账本；
- 构建主体画像；
- 根据可选 `period` 参数加载所属期增值税政策快照；
- 在未确认所属期时给出取数指引，而不是用今天日期猜测历史政策；
- 返回多轮消息结构供 MCP 渲染。

**章节来源**
- [mcp_server/prompts.py:1-200](file://mcp_server/prompts.py#L1-L200)

### 资源访问器：只读数据 URI
资源模块提供 URI 寻址的只读数据接口，支持：
- `accounting://policy/vat?ref_date=YYYY-MM-DD`：增值税政策快照；
- `accounting://policy/vat/applicable?period=YYYY-QQ|YYYY-MM`：政策适用判断；
- `accounting://report/balance-sheet?date=YYYY-MM-DD`：资产负债表；
- `accounting://report/income-statement?date=YYYY-MM-DD`：利润表；
- `accounting://ledger/accounts`：会计科目表。

资源读取器严格区分 URI 路径，不支持的路径直接报错；政策读取要求 `ref_date`，避免用当前日期推断历史属期。

**章节来源**
- [mcp_server/resources.py:1-200](file://mcp_server/resources.py#L1-L200)

## 依赖关系分析
MCP 模块依赖后端 `database`、`commands`、`errors`、`policy`、`reports` 等子系统，同时通过 `account_context` 和 `tool_dispatcher` 约束 Agent 行为。

```mermaid
graph LR
    MCP_Server["server.py"] --> MCP_Tools["tools.py"]
    MCP_Server --> MCP_Dispatcher["tool_dispatcher.py"]
    MCP_Server --> MCP_Prompts["prompts.py"]
    MCP_Server --> MCP_Resources["resources.py"]
    MCP_Tools --> MCP_Context["account_context.py"]
    MCP_Tools --> Backend_Commands["commands/*"]
    MCP_Dispatcher --> Backend_DB["database.py"]
    MCP_Dispatcher --> Backend_Errors["errors.py"]
    MCP_Resources --> Backend_Policy["policy/*"]
    MCP_Resources --> Backend_Reports["reports/*"]
    REST_Gateway["backend/ai_gateway.py"] --> Backend_API["FastAPI 路由"]
```

**图表来源**
- [mcp_server/server.py:1-120](file://mcp_server/server.py#L1-L120)
- [mcp_server/tools.py:1-120](file://mcp_server/tools.py#L1-L120)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/resources.py:1-120](file://mcp_server/resources.py#L1-L120)
- [backend/ai_gateway.py:1-120](file://backend/ai_gateway.py#L1-L120)

**章节来源**
- [mcp_server/server.py:1-120](file://mcp_server/server.py#L1-L120)
- [mcp_server/tools.py:1-120](file://mcp_server/tools.py#L1-L120)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/resources.py:1-120](file://mcp_server/resources.py#L1-L120)
- [backend/ai_gateway.py:1-120](file://backend/ai_gateway.py#L1-L120)

## 性能与并发特性
- MCP server 使用 stdio 协议，适合被 Electron 主进程或其他宿主 spawn 调用。
- 数据库会话在每次命令执行时创建，并在 finally 中关闭，避免连接泄漏。
- 写操作启用 `expire_on_commit = False`，使新建对象属性可序列化，便于 Agent 获取新记录 ID。
- 查询类工具使用 `run_readonly`，不打开写权限上下文，降低写保护中间件压力。
- 政策加载和报表计算属于较重的 I/O 与计算路径，建议 Agent 避免高频重复调用，优先缓存稳定参考数据。

[本节为通用性能指导，不直接分析具体源码行]

## 安全边界与二次确认
系统提供两层安全机制：

1. **MCP 层**
   - 写操作必须通过 `tool_dispatcher.execute_command`，强制 `operator='ai'`；
   - 所有异常透传，不吞错；
   - 账本上下文要求显式选择当前账本，防止跨账本误操作；
   - 实例身份校验防止不同实例间串账。

2. **REST API 层**
   - `backend/ai_gateway.py` 定义 AI 规范写接口白名单 `AI_CAPABILITY`；
   - GET/HEAD 放行，POST/PUT/DELETE/PATCH 需带 `X-Operator`；
   - `X-Operator: ai` 仅放行白名单中的规范端点；
   - 危险操作如红冲、删除在白名单中标注，并由确认中间件二次确认；
   - 基础设施接口如 `/api/_ai`、`/api/bootstrap`、`/api/confirm`、`/api/health` 等始终放行。

```mermaid
flowchart TD
    Request["Agent 发起写请求"] --> CheckHeader{"是否带 X-Operator?"}
    CheckHeader -->|无| Block["403 拒绝"]
    CheckHeader -->|有| CheckValue{"X-Operator == ai ?"}
    CheckValue -->|否| AllowFrontend["前端 user 放行"]
    CheckValue -->|是| MatchWhite["匹配 AI_CAPABILITY 白名单"]
    MatchWhite -->|命中| AllowWrite["允许写操作"]
    MatchWhite -->|未命中| Block
    AllowWrite --> ConfirmDanger{"是否危险操作?"}
    ConfirmDanger -->|是| SecondConfirm["二次确认流程"]
    ConfirmDanger -->|否| Proceed["直接执行"]
```

**图表来源**
- [backend/ai_gateway.py:1-200](file://backend/ai_gateway.py#L1-L200)

**章节来源**
- [backend/ai_gateway.py:1-200](file://backend/ai_gateway.py#L1-L200)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

## Agent 集成示例
以下示例描述 Agent 如何通过 MCP 执行常见任务。实际调用方式取决于 MCP 客户端实现，但语义一致：

- **执行记账**
  - 先选择账本；
  - 调用销售或采购发票工具；
  - 读取会计分录提示；
  - 必要时调用收款或付款工具核销。

- **查询库存与主数据**
  - 使用 `list_products`、`list_customers`、`list_suppliers`、`list_bank_accounts`；
  - 如需财务报表，使用 `get_balance_sheet`、`get_income_statement`。

- **生成凭证**
  - 凭证由后端命令层自动生成；
  - Agent 不应直接构造凭证，而应通过业务工具触发；
  - 可通过凭证查询工具核对生成结果。

- **税务申报**
  - 先确认纳税人类型和所属期；
  - 调用增值税、附加税或企业所得税申报工具；
  - 申报金额来自发票汇总或用户输入，Agent 不得自行计算税额。

- **月结**
  - 月结是危险操作；
  - Agent 应先提示风险，等待用户确认；
  - 传入 `require_confirm=true`（若工具支持）；
  - 检查月份是否已月结，避免重复月结。

**章节来源**
- [mcp_server/tools.py:1-200](file://mcp_server/tools.py#L1-L200)
- [mcp_server/prompts.py:1-200](file://mcp_server/prompts.py#L1-L200)

## 自定义工具开发指南
新增 MCP 工具应遵循现有模式：

1. **定义工具元数据**
   - 在工具模块中扩展工具模板，声明名称、描述和输入 Schema；
   - 保持参数命名清晰，避免模糊字段。

2. **实现工具处理器**
   - 校验必填参数；
   - 解析日期和期间；
   - 调用 `tool_dispatcher.execute_command` 执行写操作；
   - 对查询类操作使用 `tool_dispatcher.run_readonly`；
   - 返回结构化结果，包含 `ok`、`dry_run`、`accounting_hint` 等字段。

3. **错误处理**
   - 使用 `BusinessError` 表达业务校验失败；
   - 不要吞异常，让 MCP server 统一包装；
   - 对 Agent 友好的错误信息放在 `ai_instruction` 中。

4. **审计与安全**
   - 写操作必须走命令层；
   - 保持 `operator='ai'`；
   - 如涉及敏感操作，增加二次确认逻辑。

5. **测试建议**
   - 单元测试覆盖参数校验、期间校验和错误分支；
   - 集成测试覆盖命令层事务提交与回滚；
   - 验证 MCP 返回的 `isError` 与错误结构。

**章节来源**
- [mcp_server/server.py:90-140](file://mcp_server/server.py#L90-L140)
- [mcp_server/tool_dispatcher.py:20-70](file://mcp_server/tool_dispatcher.py#L20-L70)
- [mcp_server/tools.py:1-120](file://mcp_server/tools.py#L1-L120)

## 调试方法
推荐调试步骤：

1. **本地启动 MCP server**
   - 使用 `python -m mcp_server.server` 启动 stdio 服务；
   - 观察日志输出，确认数据库初始化、账本选择和工具调用。

2. **检查账本上下文**
   - 通过 `get_connection_context` 查看实例身份和可用账本；
   - 确认 `MCP_ACCOUNT_ID` 是否正确；
   - 若未选择账本，先调用选择账本工具。

3. **验证工具参数**
   - 对必填字段缺失场景，检查是否返回 `TRUTH_SOURCE_FIELD_MISSING`；
   - 对期间格式错误，检查是否返回 `VALIDATION_ERROR`；
   - 对跨期或已月结场景，检查警告信息。

4. **定位后端错误**
   - 关注 `BusinessError` 的 `code`、`message`、`action`、`data`、`ai_instruction`；
   - 使用 `tool_dispatcher.format_business_error` 输出的结构对照 MCP 错误响应。

5. **对比 REST API 与 MCP**
   - 若 Agent 同时调用 REST API，检查 `X-Operator` 和白名单；
   - 确认 MCP 写操作与 REST API 写操作走相同命令层。

**章节来源**
- [mcp_server/server.py:1-120](file://mcp_server/server.py#L1-L120)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)
- [mcp_server/tool_dispatcher.py:60-85](file://mcp_server/tool_dispatcher.py#L60-L85)
- [backend/ai_gateway.py:1-200](file://backend/ai_gateway.py#L1-L200)

## 错误处理规范
MCP 层的错误处理原则：

- **业务错误**：由工具或资源模块抛出 `BusinessError`，MCP server 捕获后返回 `CallToolResult(isError=True)`，内容为结构化错误 JSON。
- **未知工具**：返回 `unknown tool` 错误，提示 Agent 检查工具名。
- **资源读取错误**：BusinessError 走结构化错误，非 BusinessError 走普通异常字符串。
- **异常日志**：server 层记录异常堆栈，便于排查。
- **Agent 可读指令**：错误结构中 `ai_instruction` 应给出下一步建议，例如“请先选择账本”“请补全票号”“该月已月结”。

```mermaid
flowchart TD
    Try["执行工具或资源"] --> Success{"是否成功?"}
    Success -->|是| ReturnOK["返回正常结果"]
    Success -->|否| IsBusiness{"是否为 BusinessError?"}
    IsBusiness -->|是| FormatErr["格式化 MCP 错误结构"]
    IsBusiness -->|否| LogErr["记录异常堆栈"]
    FormatErr --> ReturnError["返回 isError=True"]
    LogErr --> ReturnGeneric["返回通用错误文本"]
```

**图表来源**
- [mcp_server/server.py:90-170](file://mcp_server/server.py#L90-L170)

**章节来源**
- [mcp_server/server.py:90-170](file://mcp_server/server.py#L90-L170)
- [mcp_server/tool_dispatcher.py:60-85](file://mcp_server/tool_dispatcher.py#L60-L85)

## 外部 AI 模型适配
MCP 协议本身与外部 AI 模型解耦，适配重点在于：

- **传输通道**
  - MCP server 通过 stdio 通信，可由 Electron、CLI、Node MCP client 或其他 MCP host 启动；
  - 外部模型通过 MCP client 向 server 发送工具调用、资源读取和提示词请求。

- **能力发现**
  - Agent 先调用 `list_tools` 获取可用工具；
  - 调用 `list_prompts` 获取引导模板；
  - 调用 `list_resource_templates` 获取只读资源 URI 模板。

- **上下文管理**
  - 首次对话应引导 Agent 选择账本；
  - 后续工具调用自动注入当前账本；
  - 跨账本切换需显式调用上下文工具。

- **安全策略**
  - 若同时使用 REST API，确保 Agent 携带 `X-Operator: ai`；
  - 仅调用白名单中的规范端点；
  - 危险操作需二次确认。

- **模型差异**
  - 不同模型对 JSON 结构、长度、重试策略有不同表现；
  - 建议在 MCP 层返回结构化、可机读的错误，减少模型幻觉；
  - 对复杂工作流（月结、申报）拆分多步工具调用，降低单次 Prompt 复杂度。

[本节为通用适配指导，不直接分析具体源码行]

## 结论
MCP 集成在本项目中承担 Agent 接入的统一入口角色：它不直接修改数据库，而是通过命令层执行写操作，通过政策模块加载适用规则，通过资源模块提供只读数据。结合账本上下文、错误规范和 REST API 白名单，系统在灵活性与安全边界之间取得平衡。Agent 应遵循真实票据、发票驱动、参数必填、期间校验、审计可追溯等铁律，避免编造数据或直接改写底层表。

[本节为总结性内容，不直接分析具体源码行]