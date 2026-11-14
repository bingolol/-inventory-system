# REST API 概览

<cite>
**本文引用的文件**   
- [backend/main.py](file://backend/main.py)
- [backend/routers/auth.py](file://backend/routers/auth.py)
- [backend/dependencies.py](file://backend/dependencies.py)
- [backend/errors.py](file://backend/errors.py)
- [backend/middleware/readonly_middleware.py](file://backend/middleware/readonly_middleware.py)
- [backend/middleware/write_permission.py](file://backend/middleware/write_permission.py)
- [backend/middleware/instance_binding.py](file://backend/middleware/instance_binding.py)
- [README.md](file://README.md)
</cite>

## 目录
1. [引言](#引言)
2. [项目结构与入口](#项目结构与入口)
3. [路由、前缀与版本策略](#路由前缀与版本策略)
4. [认证与会话机制](#认证与会话机制)
5. [请求与响应格式约定](#请求与响应格式约定)
6. [分页与过滤参数约定](#分页与过滤参数约定)
7. [全局错误码与异常处理](#全局错误码与异常处理)
8. [中间件与安全行为](#中间件与安全行为)
9. [基础 curl 示例](#基础-curl-示例)
10. [业务域导航](#业务域导航)
11. [故障排查要点](#故障排查要点)
12. [结论](#结论)

## 引言
本概览面向使用 FastAPI 后端 REST API 的客户端、前端和 AI Agent。它说明应用的启动入口、统一 URL 前缀、鉴权方式、通用请求与响应结构、分页与日期过滤约定、全局错误码，以及中间件对只读保护、实例绑定和写权限的影响。具体业务接口（商品、采购、销售、发票、财务报表等）请跳转到第 10 节的业务域导航。

## 项目结构与入口
FastAPI 应用由 `backend/main.py` 创建并暴露全局 `app` 对象。应用通过 `lifespan` 生命周期完成以下关键初始化：
- 创建工作区与日志输出。
- 初始化数据库连接并执行迁移。
- 清理确认令牌过期数据。
- 注册事件总线、审计监听器和中间件。
- 挂载静态前端资源。

应用标题为“进销存管理系统”，OpenAPI 元数据中的版本为 `1.0.0`。生产部署可通过根目录 README 中的命令启动，调试模式使用 uvicorn 直接运行 `main:app`。

```mermaid
flowchart TD
    Start["进程启动"] --> LoadMain["加载 backend/main.py"]
    LoadMain --> CreateApp["创建 FastAPI 应用<br/>设置 title 与 version"]
    CreateApp --> Lifespan["注册 lifespan 生命周期"]
    Lifespan --> Startup["启动阶段：工作区、数据库、中间件、审计"]
    Startup --> Ready["应用就绪，接受 HTTP 请求"]
    Ready --> Shutdown["关闭阶段：释放日志句柄等资源"]
```

**图表来源**
- [backend/main.py:1-60](file://backend/main.py#L1-L60)

**章节来源**
- [backend/main.py:1-60](file://backend/main.py#L1-L60)
- [README.md:25-70](file://README.md#L25-L70)

## 路由、前缀与版本策略
所有业务 API 以 `/api` 作为统一路径前缀。认证相关接口也位于 `/api/auth/*`，因此客户端不应把认证视为无前缀或独立域名服务。

主要路由分组如下：

| 业务域 | 路由前缀 | OpenAPI 标签 |
|---|---|---|
| 认证 | `/api/auth` | 认证 |
| 发票 | `/api/invoices` | 发票管理 |
| 资料收件 | `/api/intakes` | 资料收件 |
| 增值税报表 | `/api/tax-report` | 增值税报表 |
| 企业所得税报表 | `/api/income-tax-report` | 企业所得税报表 |
| 费用 | `/api/expenses` | 费用管理 |
| 固定资产 | `/api/fixed-assets` | 固定资产管理 |
| 商品 | `/api/products` | 商品管理 |
| 供应商 | `/api/suppliers` | 供应商管理 |
| 客户 | `/api/customers` | 客户管理 |
| 采购 | `/api/purchases` | 采购管理 |
| 销售 | `/api/sales` | 销售管理 |
| 库存 | `/api/inventory` | 库存管理 |
| 报表统计 | `/api/reports` | 报表统计 |
| 数据导出 | `/api/export` | 数据导出 |
| 操作日志 | `/api/logs` | 操作日志 |
| 个人流水账 | `/api/personal` | 个人流水账 |
| 其他应付款/个人垫付 | `/api/personal-advances` | 其他应付款/个人垫付 |
| 项目成本归集 | `/api/projects` | 项目成本归集 |
| 期初余额 | `/api/opening-balances` | 期初余额 |
| 财务报表 | `/api/financial-reports` | 财务报表 |
| 现金流量 | `/api/cash-flows` | 现金流量 |
| 热备份 | `/api/backup` | 热备份 |
| 对账管理 | `/api/reconciliations` | 对账管理 |
| 操作确认 | `/api/confirm` | 操作确认 |
| 银行账户 | `/api/bank-accounts` | 银行账户 |
| 银行流水 | `/api/bank-transactions` | 银行流水 |
| 付款管理 | `/api/payments` | 付款管理 |
| 收款管理 | `/api/receipts` | 收款管理 |
| 前置条件检查 | `/api/check` | 前置条件检查 |
| 会计准则约束检查 | `/api/accounting` | 会计准则约束检查 |
| 财务管理查询 | `/api/finance` | 财务管理查询 |
| 应收核销 | `/api/finance/receivable-reconciliation` | 应收核销 |
| 月末结账 | `/api/finance` | 月末结账 |
| 税务核对 | `/api/tax` | 税务核对 |
| 税务申报 | `/api/tax` | 税务申报 |
| 知识规则库 | `/api/knowledge` | 知识规则库 |
| AI 能力发现 | `/api/_ai` | AI 能力发现 |
| 初始化 | `/api/bootstrap` | 初始化 |

系统没有采用多版本 URL 前缀（例如 `/v1/...`）。版本信息仅出现在 FastAPI 应用元数据中；新增或破坏性变更应通过向后兼容设计、字段扩展、弃用标记和业务文档演进来处理，而不是引入新 URL 版本段。

```mermaid
graph TB
    Client["客户端"] --> Gateway["AIGatewayMiddleware"]
    Gateway --> WritePerm["WritePermissionMiddleware"]
    WritePerm --> Readonly["ReadonlyMiddleware"]
    Readonly --> Confirm["ConfirmMiddleware"]
    Confirm --> Router["FastAPI 路由层"]
    Router --> Auth["/api/auth"]
    Router --> Invoices["/api/invoices"]
    Router --> Sales["/api/sales"]
    Router --> Purchases["/api/purchases"]
    Router --> Reports["/api/reports"]
```

**图表来源**
- [backend/main.py:60-120](file://backend/main.py#L60-L120)
- [backend/main.py:380-431](file://backend/main.py#L380-L431)

**章节来源**
- [backend/main.py:380-431](file://backend/main.py#L380-L431)

## 认证与会话机制
认证接口集中在 `backend/routers/auth.py`，提供用户注册、登录、自动初始化登录、刷新访问令牌、修改密码、查看当前用户信息和登出。

### 令牌模型
- **访问令牌**：短期凭据，默认有效期约 2 小时。
- **刷新令牌**：长期凭据，默认有效期约 7 天。
- 令牌值不直接存入数据库，而是存储其哈希值，并与用户、账本关联。
- 登录失败有进程内频率限制：在 5 分钟窗口内同一用户名最多允许一定次数尝试，超出后返回临时拒绝。

### 登录流程
```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant Auth as "认证路由"
    participant DB as "数据库"
    participant App as "FastAPI 应用"

    Client->>Auth: POST /api/auth/login
    Auth->>Auth: 校验用户名与密码
    Auth->>DB: 查询用户与活跃状态
    DB-->>Auth: 用户记录
    Auth->>DB: 插入访问令牌与刷新令牌哈希
    DB-->>Auth: 提交成功
    Auth-->>Client: 返回访问令牌、刷新令牌、用户名、账本编号、过期时间
```

**图表来源**
- [backend/routers/auth.py:128-170](file://backend/routers/auth.py#L128-L170)

### 会话与身份传递
该实现未使用传统服务器端 Session Cookie 维持登录态；客户端通常通过调用 `/api/auth/login` 获取访问令牌，并在后续请求中携带身份上下文。仓库还包含一个实例绑定中间件，要求写请求或非空 `x-instance-id` 请求头匹配运行时实例 ID，否则返回冲突错误。因此，跨实例或多账本场景下，客户端需要正确传递实例标识。

**章节来源**
- [backend/routers/auth.py:1-200](file://backend/routers/auth.py#L1-L200)
- [backend/middleware/instance_binding.py:1-22](file://backend/middleware/instance_binding.py#L1-L22)

## 请求与响应格式约定
### 请求格式
- 内容类型：JSON。
- 路径前缀：除内部或特殊路由外，绝大多数接口以 `/api` 开头。
- 必要请求头：
  - `X-Account-ID`：选择目标账本。
  - `X-Operator`：记录操作人。
  - `X-Instance-ID`：实例身份标识，写请求或非 GET/HEAD/OPTIONS 请求通常需要匹配运行时实例。
- 认证凭据：访问令牌和刷新令牌通过认证接口获取；其余接口的具体鉴权依赖各路由的依赖函数。

### 响应格式
- 成功响应：由各路由定义的具体数据结构返回，例如登录接口返回访问令牌、刷新令牌、用户名、账本编号和过期时间。
- 业务错误响应：由全局异常处理器将 `BusinessError` 转换为结构化 JSON，包含错误码、消息、动作指令、AI 指令和数据字段。
- 参数校验错误：FastAPI 的 `RequestValidationError` 被统一转换为 422 响应，包含字段列表和中文错误详情。
- 数据库完整性冲突：唯一键冲突返回 409 与重复条目错误码。
- 数据库异常：记录日志后返回 500 与内部错误。
- 未捕获异常：记录原始异常类型和消息到 data 字段，不直接暴露敏感堆栈给客户端。

```mermaid
flowchart TD
    Request["HTTP 请求"] --> Validate["FastAPI 参数校验"]
    Validate --> Valid{"校验通过？"}
    Valid -->|否| ValidationErr["422 验证错误"]
    Valid -->|是| Business["业务逻辑处理"]
    Business --> Success{"是否抛出 BusinessError？"}
    Success -->|是| BusinessErr["4xx + 结构化错误"]
    Success -->|否| OK["业务成功响应"]
    Business --> DbErr{"数据库异常？"}
    DbErr -->|是| InternalErr["500 内部错误"]
    DbErr -->|否| Generic["未捕获异常 -> 500"]
```

**图表来源**
- [backend/main.py:200-379](file://backend/main.py#L200-L379)
- [backend/errors.py:740-789](file://backend/errors.py#L740-L789)

**章节来源**
- [backend/main.py:200-379](file://backend/main.py#L200-L379)
- [backend/routers/auth.py:128-170](file://backend/routers/auth.py#L128-L170)

## 分页与过滤参数约定
系统提供通用的分页和日期范围工具类：

| 参数 | 类型 | 默认值 | 含义 |
|---|---|---:|---|
| `page` | 整数 | 1 | 页码，最小值为 1 |
| `page_size` | 整数 | 20 | 每页数量，最大值为 1000 |
| `start_date` | 字符串 | 可选 | 开始日期，格式 `YYYY-MM-DD` |
| `end_date` | 字符串 | 可选 | 结束日期，格式 `YYYY-MM-DD`；若提供则按当天结束时刻处理 |

分页计算方式为：
- `skip = (page - 1) × page_size`
- `limit = page_size`

日期过滤通常用于订单、凭证、现金流、报表等业务列表接口。客户端应避免自行拼接复杂 SQL，而优先使用接口提供的查询参数。

```mermaid
flowchart TD
    Start(["进入列表接口"]) --> ReadPage["读取 page 与 page_size"]
    ReadPage --> ValidatePage{"page ≥ 1 且 page_size ∈ [1,1000]？"}
    ValidatePage -->|否| ParamErr["422 参数校验错误"]
    ValidatePage -->|是| ComputeSkip["skip = (page - 1) × page_size"]
    ComputeSkip --> SetLimit["limit = page_size"]
    SetLimit --> ReadDate["读取 start_date 与 end_date"]
    ReadDate --> ApplyFilter["按日期范围过滤"]
    ApplyFilter --> Query["查询数据库"]
    Query --> ReturnList["返回分页结果"]
```

**图表来源**
- [backend/dependencies.py:1-41](file://backend/dependencies.py#L1-L41)

**章节来源**
- [backend/dependencies.py:1-41](file://backend/dependencies.py#L1-L41)

## 全局错误码与异常处理
错误体系围绕三个核心概念构建：
- `ErrorCode`：按领域分组的错误枚举。
- `ActionType`：指示客户端或 AI Agent 应采取的操作，例如重试、提示用户输入、联系管理员。
- `BusinessError`：业务逻辑抛出的统一异常，最终被全局异常处理器转换为 JSON。

### 常见错误类别
| 类别 | 典型错误码 | 语义 |
|---|---|---|
| 库存 | `INVENTORY_INSUFFICIENT` | 库存不足 |
| 订单 | `ORDER_NOT_FOUND`、`ORDER_INVALID_STATE` | 订单不存在或状态不允许操作 |
| 发票 | `INVOICE_NOT_FOUND`、`INVOICE_DUPLICATE_NUMBER` | 发票不存在或号码重复 |
| 财务 | `PERIOD_CLOSED`、`REVERSAL_ALREADY_DONE` | 期间已月结或已红冲 |
| 商品 | `PRODUCT_NOT_FOUND` | 商品不存在 |
| 账本 | `ACCOUNT_NOT_FOUND`、`INSTANCE_MISMATCH` | 账本不存在或实例不一致 |
| 合作伙伴 | `SUPPLIER_NOT_FOUND`、`CUSTOMER_NOT_FOUND` | 供应商或客户不存在 |
| 参数校验 | `VALIDATION_ERROR` | 请求体或查询参数校验失败 |
| 重复写入 | `DUPLICATE_ENTRY` | 唯一键冲突 |
| 只读保护 | `READONLY_DATA` | 禁止直接删除或覆盖历史数据 |
| 实例绑定 | `INSTANCE_MISMATCH` | 缺少或错误的实例标识 |
| 内部错误 | `INTERNAL_ERROR` | 未预期异常或数据库异常 |

### 错误响应结构
业务错误响应至少包含：
- `code`：稳定错误码。
- `message`：面向用户或 Agent 的中文消息。
- `action`：建议操作类型。
- `ai_instruction`：面向 AI Agent 的执行约束。
- `data`：附加字段，如缺失字段、冲突值、详情文本等。

```mermaid
classDiagram
    class ErrorCode {
        <<enum>>
        +TODO_INPUT_INVALID
        +INVOICE_NOT_FOUND
        +ORDER_NOT_FOUND
        +PERIOD_CLOSED
        +PRODUCT_NOT_FOUND
        +INSTANCE_MISMATCH
        +VALIDATION_ERROR
        +DUPLICATE_ENTRY
        +READONLY_DATA
        +INTERNAL_ERROR
    }

    class ActionType {
        <<enum>>
        +NONE
        +RETRY
        +USER_CONFIRM
        +USER_INPUT
        +USER_SELECT
        +LOGIN
        +CONTACT_ADMIN
    }

    class BusinessError {
        +code
        +message
        +action
        +ai_instruction
        +data
        +to_dict()
    }

    BusinessError --> ErrorCode : "使用"
    BusinessError --> ActionType : "使用"
```

**图表来源**
- [backend/errors.py:1-200](file://backend/errors.py#L1-L200)
- [backend/errors.py:740-789](file://backend/errors.py#L740-L789)

**章节来源**
- [backend/errors.py:1-200](file://backend/errors.py#L1-L200)
- [backend/errors.py:711-789](file://backend/errors.py#L711-L789)

## 中间件与安全行为
中间件从外层到内层的执行顺序为：
1. `AIGatewayMiddleware`：AI 网关白名单校验。
2. `WritePermissionMiddleware`：为写请求设置写权限上下文。
3. `ReadonlyMiddleware`：阻止直接修改或删除关键历史数据。
4. `ConfirmMiddleware`：危险写操作的二次确认。
5. `InstanceBindingMiddleware`：校验实例身份。

### 只读保护
`ReadonlyMiddleware` 明确拦截以下高风险直接删除或更新：
- 期初余额的直接更新。
- 发票的直接删除。
- 固定资产的直接删除。
- 费用的直接删除。
- 现金流水的直接删除。
- 销售单的直接删除。
- 采购单的直接删除。
- 个人垫付单及其偿还记录的直接删除。

这些操作必须走系统设计的替代流程，例如红冲、取消、处置等。

### 写权限标记
`WritePermissionMiddleware` 对 POST、PUT、DELETE、PATCH 请求设置写权限标记，供下游逻辑判断是否处于写路径。

### 实例绑定
`InstanceBindingMiddleware` 对所有 `/api/` 路径进行检查：如果请求不是只读方法，或者请求显式携带了 `x-instance-id`，但该值不等于运行时实例 ID，则返回 409 冲突错误。

```mermaid
flowchart TD
    Req["HTTP 请求"] --> InstanceCheck["实例绑定检查"]
    InstanceCheck --> InstanceOK{"实例匹配？"}
    InstanceOK -->|否| Conflict["409 实例不一致"]
    InstanceOK -->|是| MethodCheck{"是否为写请求？"}
    MethodCheck -->|是| WriteMark["设置写权限标记"]
    MethodCheck -->|否| Route["进入路由"]
    WriteMark --> Readonly["只读规则检查"]
    Readonly --> Allowed{"是否被拦截？"}
    Allowed -->|是| Forbidden["403 只读保护"]
    Allowed -->|否| Route
    Route --> Handler["业务处理器"]
```

**图表来源**
- [backend/middleware/instance_binding.py:1-22](file://backend/middleware/instance_binding.py#L1-L22)
- [backend/middleware/write_permission.py:1-24](file://backend/middleware/write_permission.py#L1-L24)
- [backend/middleware/readonly_middleware.py:1-56](file://backend/middleware/readonly_middleware.py#L1-L56)

**章节来源**
- [backend/middleware/readonly_middleware.py:1-56](file://backend/middleware/readonly_middleware.py#L1-L56)
- [backend/middleware/write_permission.py:1-24](file://backend/middleware/write_permission.py#L1-L24)
- [backend/middleware/instance_binding.py:1-22](file://backend/middleware/instance_binding.py#L1-L22)

## 基础 curl 示例
以下示例展示登录、获取资源列表和处理错误的典型流程。实际端口取决于部署配置，默认调试端口为 8000。

### 登录
```bash
curl -X POST http://localhost:8000/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"你的用户名","password":"你的密码"}'
```
成功后会返回访问令牌、刷新令牌、用户名、账本编号和过期时间。

### 获取资源列表
以商品列表为例，假设分页参数为第 1 页、每页 20 条：
```bash
curl -X GET "http://localhost:8000/api/products?page=1&page_size=20" \
  -H "X-Account-ID: 你的账本编号" \
  -H "X-Operator: 操作人标识"
```
如需按日期过滤，可添加 `start_date` 与 `end_date`，例如：
```bash
curl -X GET "http://localhost:8000/api/products?start_date=2026-01-01&end_date=2026-01-31" \
  -H "X-Account-ID: 你的账本编号"
```

### 处理错误
- 参数错误时，返回 422，包含 `VALIDATION_ERROR` 和字段详情。
- 资源不存在时，返回 404 与对应领域错误码。
- 重复写入或冲突时，返回 409。
- 尝试直接删除受保护的历史数据时，返回 403 与 `READONLY_DATA`。
- 实例标识错误或账本不一致时，返回 409 与 `INSTANCE_MISMATCH`。
- 数据库或未知异常时，返回 500 与内部错误。

## 业务域导航
本概览不展开各业务域的完整接口定义。请根据下表跳转至对应详细文档：

| 文档位置 | 内容 |
|---|---|
| [README.md](file://README.md) | 快速开始、环境变量、打包与测试入口 |
| [docs/操作/模板/README.md](file://docs/操作/模板/README.md) | API 操作模板、记账场景、字段速查 |
| [docs/规范/开发规范.md](file://docs/规范/开发规范.md) | 开发流程与编码规范 |
| [CONTEXT.md](file://CONTEXT.md) | 项目上下文、技术栈、架构分层、业务规则 |
| [docs/INDEX.md](file://docs/INDEX.md) | 完整文档索引 |

每个业务模块的路由已在 `backend/main.py` 中集中注册，包括商品、供应商、客户、采购、销售、库存、发票、费用、固定资产、报表、现金流、银行流水、应收应付、税务、知识规则和备份等。

**章节来源**
- [README.md:1-165](file://README.md#L1-L165)
- [backend/main.py:380-431](file://backend/main.py#L380-L431)

## 故障排查要点
1. **登录失败**
   - 检查用户名、密码是否正确。
   - 确认未触发登录频率限制。
   - 若是首次初始化，可使用自动登录或注册接口，但需确保系统尚未存在用户。

2. **参数校验失败**
   - 查看 422 响应中的字段列表与中文详情。
   - 注意枚举值、必填字段、日期格式和数值范围。

3. **只读保护报错**
   - 不要直接 DELETE 发票、销售单、采购单、费用、固定资产、现金流水或个人垫付单。
   - 改用接口设计的红冲、取消、处置或更正流程。

4. **实例不一致**
   - 写请求或未省略 `x-instance-id` 时必须传入正确的实例 ID。
   - 多实例或容器化部署时需确保实例标识一致。

5. **数据库冲突**
   - 唯一键冲突返回重复条目错误。
   - 其他数据库异常返回内部错误，应检查数据库状态和日志。

**章节来源**
- [backend/routers/auth.py:1-170](file://backend/routers/auth.py#L1-L170)
- [backend/middleware/readonly_middleware.py:1-56](file://backend/middleware/readonly_middleware.py#L1-L56)
- [backend/middleware/instance_binding.py:1-22](file://backend/middleware/instance_binding.py#L1-L22)
- [backend/main.py:200-379](file://backend/main.py#L200-L379)

## 结论
该 FastAPI 应用以 `/api` 为统一前缀，通过集中路由注册组织多业务域接口；认证基于访问令牌与刷新令牌，并结合实例绑定、写权限标记和只读中间件保障安全与审计轨迹。客户端应遵循统一的请求头、分页与日期过滤约定，并根据结构化错误响应决定重试、提示用户或联系管理员。具体业务接口请参考各路由模块的详细文档与操作模板。