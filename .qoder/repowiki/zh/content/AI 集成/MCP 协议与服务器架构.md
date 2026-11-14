# MCP 协议与服务器架构

<cite>
**本文引用的文件**   
- [mcp_server/server.py](file://mcp_server/server.py)
- [mcp_server/tools.py](file://mcp_server/tools.py)
- [mcp_server/tool_dispatcher.py](file://mcp_server/tool_dispatcher.py)
- [mcp_server/resources.py](file://mcp_server/resources.py)
- [mcp_server/prompts.py](file://mcp_server/prompts.py)
- [mcp_server/account_context.py](file://mcp_server/account_context.py)
</cite>

## 目录
1. [简介](#简介)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [详细组件分析](#详细组件分析)
6. [依赖关系分析](#依赖关系分析)
7. [性能与并发特性](#性能与并发特性)
8. [客户端连接、消息格式与调试](#客户端连接消息格式与调试)
9. [进程生命周期与 Electron 集成](#进程生命周期与-electron-集成)
10. [故障排查](#故障排查)
11. [结论](#结论)

## 简介
本文面向 Model Context Protocol（MCP）客户端、Agent 和后端维护者，说明本仓库中 `inventory-mcp` MCP 服务器的实现方式。重点包括：
- stdio 传输机制与服务启动流程
- Server 能力声明：ToolsCapability、ResourcesCapability、PromptsCapability
- 工具注册与分发、资源模板与读取、提示词接口
- server.py 如何桥接 mcp.server 与后端命令层
- 数据库 WAL 模式初始化、账本上下文注入、异常处理策略
- 进程生命周期管理、Electron 集成方式与错误恢复建议

## 项目结构
MCP 相关代码集中在 `mcp_server/` 目录，采用“入口 + 领域模块”的扁平组织：
- `server.py`：MCP 服务入口、stdio 主循环、能力注册
- `tools.py`：工具元数据、参数校验、业务工具处理器
- `tool_dispatcher.py`：MCP 工具调用与后端 `commands` 层的桥梁
- `resources.py`：只读资源 URI 解析器
- `prompts.py`：预置提示词模板与渲染逻辑
- `account_context.py`：当前账本会话状态、实例身份校验

```mermaid
graph TB
    Client["MCP 客户端<br/>Agent / IDE / CLI"]
    Stdio["stdio 传输层<br/>mcp.server.stdio"]
    Server["MCP Server 实例<br/>inventory-mcp"]
    Tools["工具层<br/>tools.py"]
    Dispatcher["命令调度器<br/>tool_dispatcher.py"]
    Resources["资源层<br/>resources.py"]
    Prompts["提示词层<br/>prompts.py"]
    Account["账本上下文<br/>account_context.py"]
    Backend["后端命令层<br/>commands / database"]

    Client --> Stdio
    Stdio --> Server
    Server --> Tools
    Server --> Resources
    Server --> Prompts
    Tools --> Dispatcher
    Dispatcher --> Backend
    Server --> Account
```

**图示来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/tools.py:3260-4236](file://mcp_server/tools.py#L3260-L4236)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/resources.py:1-352](file://mcp_server/resources.py#L1-L352)
- [mcp_server/prompts.py:1-584](file://mcp_server/prompts.py#L1-L584)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

**章节来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)

## 核心组件
- **MCP Server 实例**：命名为 `inventory-mcp`，在 `main()` 中通过 `mcp.server.Server` 创建，并通过 `InitializationOptions` 暴露工具、资源、提示词能力。
- **工具系统**：由 `tools.TOOL_TEMPLATES` 描述输入 Schema，`tools.TOOL_HANDLERS` 将工具名映射到 Python 函数；`call_tool` 统一路由并包装返回结果。
- **命令调度器**：`tool_dispatcher.execute_command` 负责构造 Command、打开数据库 Session、设置写权限、执行命令并提交或回滚。
- **资源系统**：`resources.read_resource` 根据 `accounting://` URI 路由到增值税政策、报表、科目表等只读数据。
- **提示词系统**：`prompts.get_prompt` 根据 prompt 名称渲染结构化消息，注入主体画像与政策快照。
- **账本上下文**：`account_context` 维护进程级当前账本 ID，支持从环境变量初始化、通过工具切换，并在需要时强制要求选择账本。

**章节来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/tools.py:3260-4236](file://mcp_server/tools.py#L3260-L4236)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/resources.py:1-352](file://mcp_server/resources.py#L1-L352)
- [mcp_server/prompts.py:1-584](file://mcp_server/prompts.py#L1-L584)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

## 架构总览
MCP 服务器以标准 I/O 为通信通道：客户端向 stdin 发送 JSON-RPC 风格请求，服务器从 stdout 输出响应；日志写入 stderr，避免污染通信流。

```mermaid
sequenceDiagram
    participant Client as "MCP 客户端"
    participant Stdio as "stdio_server"
    participant Srv as "Server.inventory-mcp"
    participant ToolReg as "list_tools/call_tool"
    participant Disp as "tool_dispatcher.execute_command"
    participant DB as "database.SessionLocal"
    participant Cmd as "commands.dispatch"

    Client->>Stdio: "initialize / tools/list"
    Stdio->>Srv: "run(read_stream, write_stream, capabilities)"
    Srv-->>Client: "capabilities: tools/resources/prompts"

    Client->>Stdio: "tools/call {name, arguments}"
    Stdio->>ToolReg: "call_tool(name, arguments)"
    ToolReg->>Disp: "execute_command(cmd_cls, ...)"
    Disp->>DB: "SessionLocal()"
    Disp->>Cmd: "dispatch(cmd, db)"
    Cmd-->>Disp: "result or BusinessError"
    Disp->>DB: "commit() / rollback()"
    Disp-->>ToolReg: "result"
    ToolReg-->>Client: "CallToolResult | isError"
```

**图示来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)

**章节来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)

## 详细组件分析

### stdio 传输与服务启动
`server.py` 的 `main()` 完成以下工作：
1. 配置日志级别与输出流，确保日志写入 `stderr`。
2. 调用 `_init_database()` 初始化数据库，包括 WAL 模式、迁移和触发器。
3. 调用 `_init_context()` 初始化默认账本上下文。
4. 使用 `mcp.server.stdio.stdio_server()` 获取读写流。
5. 调用 `server.run()` 传入 `InitializationOptions`，声明支持的 `ServerCapabilities`。

能力声明包括：
- `ToolsCapability()`：暴露工具列表与调用入口。
- `ResourcesCapability()`：暴露资源列表与读取入口。
- `PromptsCapability()`：暴露提示词列表与获取入口。
- `Logging=None`：未启用 MCP 内置日志能力，改用 Python logging。

**章节来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)

### 工具注册与分发流程
工具系统分为两层：
- **元数据层**：`tools.TOOL_TEMPLATES` 定义工具名、描述与 `inputSchema`。
- **实现层**：`tools.TOOL_HANDLERS` 将工具名映射到具体函数，如 `set_current_account`、`create_sale_order_with_invoice`、`declare_vat` 等。

`server.list_tools()` 遍历 `TOOL_TEMPLATES`，向 MCP 客户端暴露工具元信息。  
`server.call_tool()` 是统一分发点：
1. 从 `TOOL_HANDLERS` 查找 handler。
2. 未找到时返回 `isError=True` 的 `CallToolResult`。
3. 成功时调用 handler，并将返回值序列化为 JSON 文本。
4. 捕获 `BusinessError`，使用 `tool_dispatcher.format_business_error` 转为结构化错误。
5. 其他异常记录日志并返回通用错误文本。

```mermaid
flowchart TD
    Start["收到 call_tool(name, arguments)"] --> Lookup["查找 TOOL_HANDLERS[name]"]
    Lookup --> Found{"是否找到处理器?"}
    Found -->|否| NotFound["返回 isError=True 未知 tool"]
    Found -->|是| TryCall["调用 handler(arguments)"]
    TryCall --> Success{"是否抛出 BusinessError?"}
    Success -->|否| Serialize["JSON 序列化结果"]
    Serialize --> ReturnOK["返回 TextContent"]
    Success -->|是| FormatErr["format_business_error"]
    FormatErr --> ReturnErr["返回 isError=True 结构化错误"]
    TryCall --> OtherErr["其他异常"]
    OtherErr --> LogErr["记录日志"]
    LogErr --> ReturnGeneric["返回通用错误文本"]
```

**图示来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/tools.py:3260-4236](file://mcp_server/tools.py#L3260-L4236)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)

**章节来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/tools.py:3260-4236](file://mcp_server/tools.py#L3260-L4236)

### 工具处理器与命令层桥接
`tool_dispatcher.execute_command` 是 MCP 工具与后端命令层的唯一写入口：
- 自动注入 `account_id`：优先使用 kwargs，否则调用 `account_context.require_account_id()`。
- 强制审计 operator：默认 `operator='ai'`，除非显式覆盖。
- 创建数据库 Session：关闭 `expire_on_commit`，避免提交后 ORM 对象属性过期导致序列化失败。
- 设置写权限 token：与后端写权限中间件等价。
- 执行命令：调用 `commands.dispatch(cmd, db)`。
- 事务语义：成功 commit，异常 rollback。
- 清理：无论成功或异常都重置权限 token 并关闭 Session。

只读查询使用 `run_readonly(fn, *args, **kwargs)`，不设置写权限，仅打开 Session 并执行回调。

```mermaid
classDiagram
    class ToolDispatcher {
        +execute_command(cmd_cls, kwargs) Any
        +run_readonly(fn, args, kwargs) Any
        +format_business_error(err) dict
    }

    class AccountContext {
        +require_account_id() int
        +get_connection_context() dict
    }

    class Database {
        +SessionLocal() Session
        +commit() void
        +rollback() void
        +close() void
    }

    class Commands {
        +dispatch(cmd, db) Any
    }

    ToolDispatcher --> AccountContext : "注入 account_id"
    ToolDispatcher --> Database : "创建 Session / 提交 / 回滚"
    ToolDispatcher --> Commands : "执行业务命令"
```

**图示来源**
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

**章节来源**
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

### 资源模板与读取流程
资源提供只读数据，URI 前缀为 `accounting://`。`resources.RESOURCE_TEMPLATES` 声明：
- `accounting://policy/vat?ref_date={ref_date}`：增值税政策快照。
- `accounting://policy/vat/applicable?period={period}`：按期间判断小规模免征与适用税率。
- `accounting://report/balance-sheet?date={date}`：资产负债表及追溯链。
- `accounting://report/income-statement?start={start}&end={end}`：利润表及追溯链。
- `accounting://ledger/accounts`：会计科目表。

`server.list_resource_templates()` 将模板暴露给 MCP 客户端；`server.read_resource()` 解析 URI 并调用 `resources.read_resource()`。对 `BusinessError` 也采用结构化错误封装。

```mermaid
sequenceDiagram
    participant Client as "MCP 客户端"
    participant Srv as "read_resource(uri)"
    participant Res as "resources.read_resource"
    participant DB as "SessionLocal"

    Client->>Srv: "resources/read {uri}"
    Srv->>Res: "解析 accounting:// 路径与查询参数"
    alt 政策类资源
        Res->>DB: "加载政策事实 / 主体画像"
        DB-->>Res: "vat_facts / profile"
    else 报表类资源
        Res->>DB: "查询报表快照 / 总账"
        DB-->>Res: "报表数据"
    end
    Res-->>Srv: "dict 结果"
    Srv-->>Client: "ReadResourceResult(JSON)"
```

**图示来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/resources.py:1-352](file://mcp_server/resources.py#L1-L352)

**章节来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/resources.py:1-352](file://mcp_server/resources.py#L1-L352)

### 提示词接口实现
提示词用于引导 Agent 对话，而非直接执行业务操作。`prompts.PROMPT_TEMPLATES` 声明：
- `system_overview`：系统总览与工作流引导。
- `guide_month_close`：月结五步引导。
- `explain_report`：报表字段解释。
- `guide_purchase`：采购与进项发票引导。
- `guide_tax_declaration`：增值税与附加税申报引导。
- `guide_surcharge_declaration`：附加税申报专门引导。

`server.list_prompts()` 暴露 Prompt 元数据；`server.get_prompt()` 调用 `prompts.get_prompt()`，将返回的消息转换为 `PromptMessage`，其中内容类型统一为 `TextContent`。

```mermaid
sequenceDiagram
    participant Client as "MCP 客户端"
    participant Srv as "get_prompt(name, arguments)"
    participant Prom as "prompts.get_prompt"
    participant Ctx as "_load_context"
    participant DB as "SessionLocal"

    Client->>Srv: "prompts/get {name, arguments}"
    Srv->>Prom: "解析 prompt 名称与参数"
    Prom->>Ctx: "加载主体画像与政策快照"
    Ctx->>DB: "查询 Account / 构建 Profile"
    DB-->>Ctx: "账户与画像"
    Ctx-->>Prom: "上下文字典"
    Prom-->>Srv: "messages 列表"
    Srv-->>Client: "GetPromptResult(messages)"
```

**图示来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/prompts.py:1-584](file://mcp_server/prompts.py#L1-L584)

**章节来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/prompts.py:1-584](file://mcp_server/prompts.py#L1-L584)

### 账本上下文与身份校验
`account_context` 维护进程级全局变量 `_current_account_id`，并提供：
- `init_default_account()`：从环境变量 `MCP_ACCOUNT_ID` 初始化。
- `get_connection_context()`：返回运行时实例身份、可用账本列表与当前账本。
- `set_current_account_id(account_id, instance_id)`：校验实例 ID 与账本存在性后更新上下文。
- `require_account_id()`：若当前未选择账本，抛出 `ACCOUNT_SELECTION_REQUIRED`。

这保证 Agent 必须显式核对实例并选择账本，而不是静默使用数据库中的第一个账本。

**章节来源**
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)
- [mcp_server/tools.py:490-520](file://mcp_server/tools.py#L490-L520)

## 依赖关系分析

```mermaid
graph LR
    A["server.py"] --> B["tools.py"]
    A --> C["resources.py"]
    A --> D["prompts.py"]
    A --> E["account_context.py"]
    B --> F["tool_dispatcher.py"]
    F --> G["database.SessionLocal"]
    F --> H["commands.dispatch"]
    C --> G
    D --> G
    E --> G
```

**图示来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/tools.py:3260-4236](file://mcp_server/tools.py#L3260-L4236)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/resources.py:1-352](file://mcp_server/resources.py#L1-L352)
- [mcp_server/prompts.py:1-584](file://mcp_server/prompts.py#L1-L584)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

关键依赖特征：
- `server.py` 是 MCP 协议与后端模块的边界。
- 写操作必须经过 `tool_dispatcher.execute_command`，禁止绕过命令层直接写库。
- 所有模块共享 `database.SessionLocal`，但写权限通过 contextvar 控制。
- `account_context` 与 `tools.set_current_account` 共同约束“先选账本再操作”。

**章节来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

## 性能与并发特性
- **异步运行**：`main()` 使用 `asyncio.run`，`stdio_server()` 与 `server.run()` 基于异步事件循环。
- **同步工具处理器**：当前 `call_tool` 直接调用同步 handler；如果后续 handler 引入阻塞 IO，应考虑在事件循环外线程执行。
- **数据库 Session 复用边界**：每个命令调用新建 Session，提交后关闭，避免跨请求共享连接状态。
- **ORM 过期行为**：显式关闭 `expire_on_commit`，防止新建对象属性在序列化时为空。
- **日志隔离**：日志写入 `stderr`，不影响 MCP stdio 消息。

优化建议：
- 对高频只读查询可考虑连接池或缓存，但需保持账本上下文隔离。
- 对批量工具调用可考虑批处理命令，减少多次 Session 打开与提交。
- 对高延迟外部调用应加入超时与重试策略。

[本节为通用性能讨论，不直接分析具体代码行]

## 客户端连接、消息格式与调试

### 连接方式
MCP 服务器通过标准输入输出通信：
- 启动方式：`python -m mcp_server.server`
- 客户端向 stdin 写入 MCP 请求 JSON。
- 服务器从 stdout 返回 MCP 响应 JSON。
- 服务端日志写入 stderr，便于独立查看。

### 主要能力与消息
- **initialize**：客户端首先发送 initialize，服务器返回 capabilities。
- **tools/list**：获取工具元数据，对应 `server.list_tools()`。
- **tools/call**：调用工具，对应 `server.call_tool()`。
- **resources/list**：静态资源列表为空，动态资源通过模板提供。
- **resources/read**：读取资源，对应 `server.read_resource()`。
- **prompts/list**：获取提示词列表，对应 `server.list_prompts()`。
- **prompts/get**：获取提示词消息，对应 `server.get_prompt()`。

### 工具返回格式
- 成功：`CallToolResult` 包含 `TextContent`，内容为 JSON 字符串。
- 业务错误：`CallToolResult(isError=True)`，content 为包含结构化错误的 JSON。
- 未知工具：`isError=True`，提示未知工具名。
- 其他异常：`isError=True`，返回异常类型与消息。

### 资源返回格式
- 成功：`ReadResourceResult`，内容为 JSON 字符串。
- 业务错误：返回包含结构化错误的 JSON。
- 其他异常：返回通用错误文本。

### 提示词返回格式
- 成功：`GetPromptResult(messages)`，每条消息为 `PromptMessage`，内容类型为 `TextContent`。
- 业务错误：返回一条 assistant 消息，内容为结构化错误 JSON。
- 其他异常：返回提示渲染失败的通用文本。

### 调试方法
1. 启动服务后观察 stderr 日志，确认数据库初始化与账本选择结果。
2. 使用 MCP 客户端列出 tools、resources、prompts，验证能力暴露。
3. 先调用 `get_connection_context`，核对实例身份与可用账本。
4. 再调用 `set_current_account` 选择目标账本。
5. 调用业务工具，检查返回是否为 `isError=True` 以及 error 字段是否结构化。
6. 对资源调用，检查 URI 是否符合 `accounting://` 模板。
7. 对提示词调用，检查 messages 数组结构与 role/content。

[本节为通用客户端与调试说明，不直接分析具体代码行]

## 进程生命周期与 Electron 集成

### 进程生命周期
- 入口：`if __name__ == "__main__": asyncio.run(main())`
- 初始化阶段：
  - 配置日志。
  - 初始化数据库。
  - 初始化账本上下文。
- 运行阶段：
  - 进入 `stdio_server()` 异步上下文。
  - 调用 `server.run()` 持续处理 MCP 请求。
- 退出阶段：
  - 异步上下文结束。
  - 每个命令内部已负责 Session 关闭与权限 token 重置。

### 数据库 WAL 模式初始化
`_init_database()` 调用后端 `database.init_db()`，注释说明其职责包括：
- 确保数据库 schema 最新。
- 开启 WAL 模式。
- 初始化写保护触发器。
- 幂等执行，重复启动不会破坏已有数据。

### Electron 集成方式
文档注释指出 MCP 服务器也由 Electron 主进程 spawn，随系统启动。这意味着：
- Electron 作为父进程管理 MCP 子进程。
- MCP 子进程通过 stdio 与 Electron 或上层 Agent 通信。
- 若 Electron 重启，MCP 进程可能重新启动，账本上下文为进程内状态，需要重新选择账本。
- 建议 Electron 侧监控子进程状态，捕获崩溃并重启，同时保留用户选择的账本上下文。

### 错误恢复机制
- 业务错误：通过 `BusinessError` 透传，携带 code、message、action、action_data、data、ai_instruction。
- 非业务异常：记录完整堆栈日志，返回通用错误文本。
- 数据库异常：`execute_command` 中 catch 异常后 rollback，并向上抛出，避免部分提交。
- 上下文异常：`set_current_account_id` 在实例 ID 或账本不存在时抛错，保留原选择。

```mermaid
stateDiagram-v2
    [*] --> 启动
    启动 --> 初始化数据库
    初始化数据库 --> 初始化账本上下文
    初始化账本上下文 --> 运行stdio
    运行stdio --> 处理工具调用
    处理工具调用 --> 处理资源读取
    处理资源读取 --> 处理提示词
    处理提示词 --> 运行stdio
    运行stdio --> 退出
    退出 --> [*]
```

**图示来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)

**章节来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)

## 故障排查

### 常见错误与定位
- **未知 tool**：`call_tool` 未找到 handler，检查 `TOOL_HANDLERS` 是否包含该工具名。
- **缺少账本**：`require_account_id` 返回 `ACCOUNT_SELECTION_REQUIRED`，应先调用 `get_connection_context` 与 `set_current_account`。
- **实例不匹配**：`set_current_account_id` 校验 `instance_id`，需与软件运行时身份一致。
- **BusinessError**：查看返回 error 的结构化字段，特别是 code、message、action、ai_instruction。
- **数据库初始化失败**：检查 stderr 日志中 `_init_database` 警告信息。
- **资源 URI 不支持**：`resources.read_resource` 抛出 `ValueError`，检查 URI 是否在 `RESOURCE_TEMPLATES` 中。
- **提示词名称未知**：`prompts.get_prompt` 抛出 `ValueError`，检查 PROMPT_TEMPLATES。

### 排查步骤
1. 查看 stderr 日志，确认服务是否正常启动。
2. 调用 `tools/list`，确认工具已暴露。
3. 调用 `get_connection_context`，核对实例身份。
4. 调用 `set_current_account`，确认当前账本。
5. 调用目标工具，检查返回是否为结构化错误。
6. 对资源调用，检查 URI 模板与查询参数。
7. 对提示词调用，检查 prompt 名称与参数。
8. 如仍失败，结合后端命令层日志进一步定位。

**章节来源**
- [mcp_server/server.py:1-256](file://mcp_server/server.py#L1-L256)
- [mcp_server/tool_dispatcher.py:1-85](file://mcp_server/tool_dispatcher.py#L1-L85)
- [mcp_server/resources.py:1-352](file://mcp_server/resources.py#L1-L352)
- [mcp_server/prompts.py:1-584](file://mcp_server/prompts.py#L1-L584)
- [mcp_server/account_context.py:1-92](file://mcp_server/account_context.py#L1-L92)

## 结论
本 MCP 服务器以 `server.py` 为入口，通过 stdio 与客户端通信，并声明工具、资源、提示词三类能力。工具调用经由 `tool_dispatcher` 桥接到后端命令层，确保写操作具备审计追踪、事务语义与写权限控制。资源与提示词分别提供只读数据与引导消息，配合 `account_context` 的进程级账本状态，形成“先选账本、再操作”的安全模型。对于 Electron 集成场景，需注意进程生命周期与上下文重建问题；对于生产环境，应加强外部调用超时、连接池管理与子进程健康检查。