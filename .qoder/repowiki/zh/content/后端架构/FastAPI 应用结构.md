# FastAPI 应用结构

<cite>
**本文引用的文件**   
- [backend/main.py](file://backend/main.py)
- [backend/ai_gateway.py](file://backend/ai_gateway.py)
- [backend/middleware/__init__.py](file://backend/middleware/__init__.py)
- [backend/middleware/confirm_middleware.py](file://backend/middleware/confirm_middleware.py)
- [backend/middleware/write_permission.py](file://backend/middleware/write_permission.py)
- [backend/middleware/readonly_middleware.py](file://backend/middleware/readonly_middleware.py)
- [backend/middleware/instance_binding.py](file://backend/middleware/instance_binding.py)
- [backend/database.py](file://backend/database.py)
</cite>

## 目录
1. [引言](#引言)
2. [项目结构与入口](#项目结构与入口)
3. [核心组件总览](#核心组件总览)
4. [架构总览与请求链路](#架构总览与请求链路)
5. [FastAPI 应用初始化与生命周期](#fastapi-应用初始化与生命周期)
6. [中间件栈与执行顺序](#中间件栈与执行顺序)
7. [依赖注入与安全机制](#依赖注入与安全机制)
8. [异常处理体系](#异常处理体系)
9. [典型请求调用链示例](#典型请求调用链示例)
10. [扩展指南：新增全局中间件与异常处理器](#扩展指南新增全局中间件与异常处理器)
11. [性能与健壮性特征](#性能与健壮性特征)
12. [故障排查要点](#故障排查要点)
13. [结论](#结论)

## 引言
本文面向后端开发者，系统性解析该进销存管理系统中 FastAPI 应用的启动方式、生命周期、CORS、中间件栈、依赖注入、审计事件注册以及 AI 网关白名单校验机制。重点说明 `backend/main.py` 如何组织应用实例、注册路由、挂载静态资源，并通过中间件把“AI 网关 → 写权限 → 只读保护 → 危险操作确认 → 实例绑定”这一安全边界串联起来。

## 项目结构与入口
FastAPI 应用位于仓库的 `backend/main.py`。它负责：
- 创建 FastAPI 实例并配置 lifespan；
- 设置运行时实例身份；
- 配置 CORS；
- 注册全局中间件；
- 注册全局异常处理器；
- 导入并挂载所有业务路由；
- 提供图片上传、账本枚举、健康检查等基础接口；
- 在开发模式下通过 uvicorn 启动服务。

```mermaid
graph TB
    A["backend/main.py<br/>FastAPI 应用入口"] --> B["CORS 中间件"]
    A --> C["AIGatewayMiddleware<br/>AI 白名单校验"]
    A --> D["WritePermissionMiddleware<br/>写权限令牌"]
    A --> E["ReadonlyMiddleware<br/>历史数据只读保护"]
    A --> F["ConfirmMiddleware<br/>危险操作二次确认"]
    A --> G["InstanceBindingMiddleware<br/>实例身份绑定"]
    A --> H["业务路由<br/>/api/*"]
    A --> I["静态资源<br/>/uploads / 前端 dist"]
```

**图示来源**  
- [backend/main.py:1-200](file://backend/main.py#L1-L200)  
- [backend/main.py:201-512](file://backend/main.py#L201-L512)  
- [backend/main.py:513-773](file://backend/main.py#L513-L773)

**章节来源**  
- [backend/main.py:1-200](file://backend/main.py#L1-L200)  
- [backend/main.py:201-512](file://backend/main.py#L201-L512)  
- [backend/main.py:513-773](file://backend/main.py#L513-L773)

## 核心组件总览
| 组件 | 职责 | 关键行为 |
|---|---|---|
| FastAPI 应用 | 应用容器 | 创建 app、挂载 lifespan、注册中间件和路由 |
| CORS 中间件 | 跨域策略 | 允许 localhost 正则来源，支持环境变量追加来源 |
| AIGatewayMiddleware | AI 规范接口白名单 | 拦截非 GET/HEAD 写请求，校验 `X-Operator` 与能力表 |
| WritePermissionMiddleware | 写权限上下文 | 为写请求设置数据库写许可标记 |
| ReadonlyMiddleware | 历史数据只读 | 禁止直接删除或修改已过账单据 |
| ConfirmMiddleware | 危险操作确认 | 对 DELETE 和部分 PUT/POST 生成确认 token |
| InstanceBindingMiddleware | 实例绑定 | 拒绝缺少或错配的 `x-instance-id` |
| database | 会话与写守护 | 提供 Session 依赖、WAL、DDL/DML 守护、maintenance_mode |

**章节来源**  
- [backend/main.py:1-200](file://backend/main.py#L1-L200)  
- [backend/ai_gateway.py:1-200](file://backend/ai_gateway.py#L1-L200)  
- [backend/middleware/write_permission.py:1-24](file://backend/middleware/write_permission.py#L1-L24)  
- [backend/middleware/readonly_middleware.py:1-56](file://backend/middleware/readonly_middleware.py#L1-L56)  
- [backend/middleware/confirm_middleware.py:1-200](file://backend/middleware/confirm_middleware.py#L1-L200)  
- [backend/middleware/instance_binding.py:1-22](file://backend/middleware/instance_binding.py#L1-L22)  
- [backend/database.py:1-162](file://backend/database.py#L1-L162)

## 架构总览与请求链路
从外部请求到业务路由的典型路径如下：

```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant ASGI as "ASGI 服务器"
    participant CORS as "CORS 中间件"
    participant AI as "AIGatewayMiddleware"
    participant WP as "WritePermissionMiddleware"
    participant RO as "ReadonlyMiddleware"
    participant CF as "ConfirmMiddleware"
    participant IB as "InstanceBindingMiddleware"
    participant Router as "FastAPI 路由"
    participant Service as "业务路由处理函数"

    Client->>ASGI: HTTP 请求
    ASGI->>CORS: 处理跨域
    CORS-->>ASGI: 放行或返回预检响应
    ASGI->>AI: 校验 AI 白名单
    alt AI 是写请求且来自 AI
        AI-->>Client: 403 或包装 response
    else 非 AI 写请求或允许
        ASGI->>WP: 设置写权限
        ASGI->>RO: 检查只读规则
        alt 只读拦截
            RO-->>Client: 403
        else 通过
            ASGI->>CF: 检查危险操作
            alt 需要确认
                CF-->>Client: 202 + confirm_token
            else 通过
                ASGI->>IB: 校验实例身份
                alt 实例不匹配
                    IB-->>Client: 409
                else 匹配
                    ASGI->>Router: 路由分发
                    Router->>Service: 调用处理函数
                    Service-->>Router: 业务结果
                    Router-->>Client: JSONResponse
                end
            end
        end
    end
```

**图示来源**  
- [backend/main.py:1-200](file://backend/main.py#L1-L200)  
- [backend/ai_gateway.py:1-200](file://backend/ai_gateway.py#L1-L200)  
- [backend/middleware/confirm_middleware.py:1-200](file://backend/middleware/confirm_middleware.py#L1-L200)  
- [backend/middleware/readonly_middleware.py:1-56](file://backend/middleware/readonly_middleware.py#L1-L56)  
- [backend/middleware/write_permission.py:1-24](file://backend/middleware/write_permission.py#L1-L24)  
- [backend/middleware/instance_binding.py:1-22](file://backend/middleware/instance_binding.py#L1-L22)

## FastAPI 应用初始化与生命周期

### 应用实例与运行身份
- 应用标题为“进销存管理系统”，版本为 `1.0.0`。
- 通过 `lifespan` 替代已废弃的 `@app.on_event`。
- 将运行时实例身份写入 `app.state.instance_identity`，供后续中间件使用。

**章节来源**  
- [backend/main.py:1-200](file://backend/main.py#L1-L200)

### 启动流程 `_startup`
启动阶段按以下顺序执行：
1. 确保工作空间存在。
2. 进入维护模式，初始化数据库。
3. 关闭维护模式。
4. 执行 Truth Source 硬约束扫描。
5. 清理过期确认 token。
6. 注册 EventBus 中间件，并导入 handlers 与 commands。
7. 注册审计日志监听器。
8. 输出启动完成日志。

```mermaid
flowchart TD
    Start(["应用启动"]) --> Workspace["创建工作空间"]
    Workspace --> MaintenanceOn["进入维护模式"]
    MaintenanceOn --> InitDB["初始化数据库"]
    InitDB --> MaintenanceOff["退出维护模式"]
    MaintenanceOff --> TruthScan["Truth Source 静态扫描与不变量测试"]
    TruthScan --> CleanupToken["清理过期确认 token"]
    CleanupToken --> RegisterBus["注册 EventBus 中间件"]
    RegisterBus --> AuditListeners["注册审计日志监听器"]
    AuditListeners --> Ready(["应用就绪"])
```

**图示来源**  
- [backend/main.py:1-200](file://backend/main.py#L1-L200)  
- [backend/main.py:513-773](file://backend/main.py#L513-L773)

**章节来源**  
- [backend/main.py:1-200](file://backend/main.py#L1-L200)  
- [backend/main.py:513-773](file://backend/main.py#L513-L773)

### 关闭流程 `_shutdown`
关闭时遍历所有日志处理器并尝试关闭句柄，避免资源警告。

**章节来源**  
- [backend/main.py:1-200](file://backend/main.py#L1-L200)

## 中间件栈与执行顺序

### 添加顺序与实际执行顺序
`main.py` 中使用多次 `add_middleware` 注册中间件。FastAPI 的中间件栈遵循“后注册的在外层、先注册的在内层”的规则。代码中的添加顺序如下：

1. `CORSMiddleware`
2. `ConfirmMiddleware`
3. `ReadonlyMiddleware`
4. `WritePermissionMiddleware`
5. `AIGatewayMiddleware`
6. `InstanceBindingMiddleware`

因此，一个普通请求的实际执行顺序是：

```mermaid
flowchart LR
    Outer["最外层"] --> CORS["CORS"]
    CORS --> AI["AIGatewayMiddleware"]
    AI --> WP["WritePermissionMiddleware"]
    WP --> RO["ReadonlyMiddleware"]
    RO --> CF["ConfirmMiddleware"]
    CF --> IB["InstanceBindingMiddleware"]
    IB --> Inner["最内层<br/>路由处理"]
```

**图示来源**  
- [backend/main.py:1-200](file://backend/main.py#L1-L200)

### 各中间件的安全职责

| 中间件 | 位置 | 主要职责 | 典型拦截结果 |
|---|---|---|---|
| `CORSMiddleware` | 最外层之一 | 控制跨域来源、方法、头、凭据 | 浏览器预检失败时由 FastAPI/CORS 返回错误 |
| `AIGatewayMiddleware` | 靠近外层 | 仅允许 AI 调用白名单中的规范接口；非 AI 写请求若无 `X-Operator: user` 则拒绝 | 403 或包装后的带状态响应 |
| `WritePermissionMiddleware` | 中间层 | 为 POST/PUT/DELETE/PATCH 设置数据库写许可上下文变量 | 正常放行，但允许底层数据库守护拒绝未授权写 |
| `ReadonlyMiddleware` | 中间层 | 阻止直接修改或删除已锁定历史数据 | 403 |
| `ConfirmMiddleware` | 靠近内层 | 对 DELETE 和部分 PUT/POST 拦截并返回待确认 token | 202 Accepted |
| `InstanceBindingMiddleware` | 最内层 | 对 `/api/` 写请求或携带 `x-instance-id` 的请求校验实例 ID | 409 |

**章节来源**  
- [backend/main.py:1-200](file://backend/main.py#L1-L200)  
- [backend/ai_gateway.py:1-200](file://backend/ai_gateway.py#L1-L200)  
- [backend/middleware/write_permission.py:1-24](file://backend/middleware/write_permission.py#L1-L24)  
- [backend/middleware/readonly_middleware.py:1-56](file://backend/middleware/readonly_middleware.py#L1-L56)  
- [backend/middleware/confirm_middleware.py:1-200](file://backend/middleware/confirm_middleware.py#L1-L200)  
- [backend/middleware/instance_binding.py:1-22](file://backend/middleware/instance_binding.py#L1-L22)

## 依赖注入与安全机制

### 数据库会话依赖
数据库会话通过 `database.get_db` 注入。每个请求由 SQLAlchemy SessionLocal 创建会话，并在请求结束后关闭。

- `get_db()` 返回可 yield 的会话依赖。
- `SessionLocal` 绑定 `SecureSession`。
- 应用通过 `Depends(get_db)` 在路由函数中获取当前请求的数据库会话。

**章节来源**  
- [backend/database.py:1-162](file://backend/database.py#L1-L162)  
- [backend/main.py:513-773](file://backend/main.py#L513-L773)

### 工作空间初始化
启动时调用 `workspace.ensure_workspace()`，确保日志、数据库、上传目录等工作空间可用。

**章节来源**  
- [backend/main.py:1-200](file://backend/main.py#L1-L200)

### 审计日志监听器注册
启动流程中导入 `utils.audit.register_listeners` 并调用，用于注册审计事件监听器。EventBus 中间件还通过 `middleware.__init__.register_middleware` 注册日志中间件与不变量校验中间件。

**章节来源**  
- [backend/main.py:1-200](file://backend/main.py#L1-L200)  
- [backend/middleware/__init__.py:1-45](file://backend/middleware/__init__.py#L1-L45)

### AI 网关白名单校验
`AIGatewayMiddleware` 的核心规则：
- GET/HEAD 查询全部放行。
- 写请求若没有 `X-Operator`，返回 403。
- `X-Operator: user` 代表前端用户，直接放行。
- `X-Operator: ai` 必须命中 `AI_CAPABILITIES` 白名单。
- 白名单以 `Capability` 数据结构定义，包含方法、路径、描述、参数提示、被取代端点等。
- `/api/_ai`、`/api/bootstrap`、`/api/confirm`、`/api/health`、`/api/enums`、`/api/accounts`、`/api/auth` 等基础设施路径跳过白名单校验。

```mermaid
flowchart TD
    Req["HTTP 请求"] --> CheckMethod{"是否 GET/HEAD？"}
    CheckMethod -->|是| AllowQuery["放行查询请求"]
    CheckMethod -->|否| CheckHeader{"是否有 X-Operator？"}
    CheckHeader -->|无| DenyNoHeader["403 拒绝"]
    CheckHeader -->|user| AllowUser["放行前端写请求"]
    CheckHeader -->|ai| MatchWhitelist{"是否命中 AI_CAPABILITIES？"}
    MatchWhitelist -->|是| AllowAI["放行 AI 规范接口"]
    MatchWhitelist -->|否| DenyAI["403 拒绝"]
```

**图示来源**  
- [backend/ai_gateway.py:1-200](file://backend/ai_gateway.py#L1-L200)

**章节来源**  
- [backend/ai_gateway.py:1-200](file://backend/ai_gateway.py#L1-L200)

## 异常处理体系
`main.py` 集中注册多种异常处理器，将内部异常转换为统一的 `BusinessError` JSON 响应。

| 异常类型 | 处理方式 | 典型状态码 |
|---|---|---|
| `BusinessError` | 使用 `ERROR_STATUS_MAP` 映射状态码，返回结构化业务错误 | 4xx 为主 |
| `AccountingError` | 保留会计计算错误详情，便于 AI Agent 修正输入 | 422 或自定义 http_status |
| `RequestValidationError` | 将 Pydantic 校验错误转为用户友好的中文字段名、非法值与合法值列表 | 422 |
| `IntegrityError` | 识别重复键冲突，返回 409 | 409 |
| `SQLAlchemyError` | 记录数据库错误日志，返回通用内部错误 | 500 |
| 其他 `Exception` | 记录未处理异常，返回内部错误，原始信息放入 data | 500 |

```mermaid
flowchart TD
    Route["路由处理"] --> TryBlock{"是否抛出异常？"}
    TryBlock -->|否| Success["返回成功响应"]
    TryBlock -->|是| HandlerType{"异常类型"}
    HandlerType --> Business["BusinessError"]
    HandlerType --> Accounting["AccountingError"]
    HandlerType --> Validation["RequestValidationError"]
    HandlerType --> Integrity["IntegrityError"]
    HandlerType --> SQL["SQLAlchemyError"]
    HandlerType --> Generic["其他 Exception"]
    Business --> Json["JSONResponse"]
    Accounting --> Json
    Validation --> Json
    Integrity --> Json
    SQL --> Json
    Generic --> Json
```

**图示来源**  
- [backend/main.py:201-512](file://backend/main.py#L201-L512)

**章节来源**  
- [backend/main.py:201-512](file://backend/main.py#L201-L512)

## 典型请求调用链示例

### 示例一：前端创建商品
假设前端发起 `POST /api/products`，携带 `X-Operator: user`。

1. CORS 中间件检查来源。
2. `AIGatewayMiddleware` 判断为非 AI 写请求，放行。
3. `WritePermissionMiddleware` 设置写权限上下文变量。
4. `ReadonlyMiddleware` 检查是否命中只读规则，商品创建不在黑名单。
5. `ConfirmMiddleware` 检查是否为危险操作，普通创建不需要确认。
6. `InstanceBindingMiddleware` 校验 `x-instance-id`。
7. FastAPI 路由分派到商品路由。
8. 路由函数通过 `Depends(get_db)` 获取数据库会话。
9. 业务逻辑写入数据库，事务由 `unit_of_work` 管理。
10. 返回 JSON 响应。

```mermaid
sequenceDiagram
    participant Client as "前端"
    participant CORS as "CORS"
    participant AI as "AIGatewayMiddleware"
    participant WP as "WritePermissionMiddleware"
    participant RO as "ReadonlyMiddleware"
    participant CF as "ConfirmMiddleware"
    participant IB as "InstanceBindingMiddleware"
    participant Router as "产品路由"
    participant DB as "数据库会话"

    Client->>CORS: POST /api/products
    CORS-->>AI: 放行
    AI-->>WP: 非 AI 写请求放行
    WP-->>RO: 设置写权限
    RO-->>CF: 非危险操作放行
    CF-->>IB: 非确认操作放行
    IB-->>Router: 实例身份匹配
    Router->>DB: Depends(get_db)
    DB-->>Router: Session
    Router-->>Client: 创建结果
```

**图示来源**  
- [backend/main.py:1-200](file://backend/main.py#L1-L200)  
- [backend/database.py:1-162](file://backend/database.py#L1-L162)

### 示例二：AI 调用发票红冲
假设 AI 调用 `POST /api/invoices/{id}/reverse`，携带 `X-Operator: ai`。

1. CORS 放行。
2. `AIGatewayMiddleware` 校验该方法与路径是否在 `AI_CAPABILITIES` 中。
3. 若命中，继续进入下游。
4. `WritePermissionMiddleware` 设置写权限。
5. `ReadonlyMiddleware` 不拦截该路径。
6. `ConfirmMiddleware` 识别为危险操作，存储原始请求并返回 202。
7. 前端轮询确认接口，确认后重放请求。
8. 最终执行业务逻辑并返回真实结果。

**章节来源**  
- [backend/ai_gateway.py:1-200](file://backend/ai_gateway.py#L1-L200)  
- [backend/middleware/confirm_middleware.py:1-200](file://backend/middleware/confirm_middleware.py#L1-L200)

## 扩展指南：新增全局中间件与异常处理器

### 添加新的全局中间件
推荐步骤：
1. 在 `backend/middleware/` 下新建中间件模块，实现 ASGI 或基于 Starlette 的中间件。
2. 明确中间件职责：例如审计、限流、签名校验、租户隔离等。
3. 在 `backend/main.py` 中添加 `app.add_middleware(YourMiddleware, ...)`。
4. 注意添加顺序：越晚添加的中间件越靠外层，越早添加的越靠内层。
5. 如果新中间件依赖数据库写，应配合 `WritePermissionMiddleware` 与 `database._request_write_perm`。
6. 如果新中间件涉及危险操作，应评估是否需要 `ConfirmMiddleware` 的确认流程。

建议插入位置：
- 放在 `AIGatewayMiddleware` 之后、`WritePermissionMiddleware` 之前，适合做 AI 请求进一步过滤。
- 放在 `WritePermissionMiddleware` 之后、`ReadonlyMiddleware` 之前，适合做业务级权限校验。
- 放在 `ConfirmMiddleware` 之后、`InstanceBindingMiddleware` 之前，适合做实例级或租户级校验。

**章节来源**  
- [backend/main.py:1-200](file://backend/main.py#L1-L200)  
- [backend/middleware/write_permission.py:1-24](file://backend/middleware/write_permission.py#L1-L24)

### 添加新的全局异常处理器
推荐步骤：
1. 定义业务异常类，继承现有错误模型或使用 `BusinessError`。
2. 在 `backend/main.py` 中使用 `@app.exception_handler(YourException)` 注册处理器。
3. 处理器返回 `JSONResponse`，尽量使用结构化业务错误格式。
4. 不要直接暴露原始异常消息给用户，敏感信息应放入 `data` 字段供排查。
5. 如果异常对应固定业务语义，优先复用 `ErrorCode` 和 `ERROR_STATUS_MAP`。

**章节来源**  
- [backend/main.py:201-512](file://backend/main.py#L201-L512)

## 性能与健壮性特征
- SQLite WAL 模式：减少读写互斥，提高并发读取一致性。
- 启动阶段强制 Truth Source 静态扫描与不变量测试，失败时拒绝启动。
- Ruff F821 检查未定义名称，F401 检查未使用导入，作为启动期质量门禁。
- 数据库层拦截 DDL、DML 及 text() 中的危险写操作，防止绕过 ORM 的直写。
- 中间件分层处理安全、确认、只读、实例绑定等横切关注点，降低单点风险。

**章节来源**  
- [backend/database.py:1-162](file://backend/database.py#L1-L162)  
- [backend/main.py:513-773](file://backend/main.py#L513-L773)

## 故障排查要点
| 现象 | 可能原因 | 排查方向 |
|---|---|---|
| AI 调用被 403 拒绝 | `X-Operator` 缺失、值为空或未在白名单中 | 检查请求头与 `AI_CAPABILITIES` |
| 前端写请求触发数据库写守卫 | 写权限上下文未设置 | 检查是否经过 `WritePermissionMiddleware` |
| 删除已过账单据返回 403 | 命中 `ReadonlyMiddleware` 黑名单 | 改用红冲、取消、处置等替代接口 |
| 危险操作返回 202 | 命中 `ConfirmMiddleware` | 轮询确认接口并完成确认 |
| 多实例部署出现 409 | `x-instance-id` 与运行时实例身份不一致 | 检查代理或客户端传递的实例 ID |
| 启动时报 Truth Source 或不变量测试失败 | 代码违反硬约束 | 根据启动日志修复违规代码 |
| 数据库报错 500 | SQLAlchemy 异常或完整性冲突 | 查看日志，区分唯一冲突与连接问题 |

**章节来源**  
- [backend/ai_gateway.py:1-200](file://backend/ai_gateway.py#L1-L200)  
- [backend/middleware/readonly_middleware.py:1-56](file://backend/middleware/readonly_middleware.py#L1-L56)  
- [backend/middleware/confirm_middleware.py:1-200](file://backend/middleware/confirm_middleware.py#L1-L200)  
- [backend/middleware/instance_binding.py:1-22](file://backend/middleware/instance_binding.py#L1-L22)  
- [backend/database.py:1-162](file://backend/database.py#L1-L162)  
- [backend/main.py:201-512](file://backend/main.py#L201-L512)

## 结论
该 FastAPI 应用以 `backend/main.py` 为中心，围绕 lifespan 启动流程、CORS、中间件栈、异常处理和依赖注入构建了一个层次清晰的安全边界。AI 白名单、写权限、只读保护、危险操作确认和实例绑定共同构成请求进入业务逻辑前的完整护栏。扩展时应优先复用现有中间件和异常处理约定，避免绕过安全层直接操作数据库，并确保新增中间件的添加顺序符合“外层拦截、内层放行”的设计意图。