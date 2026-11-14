## 1. 采用的方案

后端采用 **FastAPI + Python**，在 `backend/errors.py` 中集中定义一套统一的业务错误体系，核心由三个构件组成：

- `ErrorCode`（枚举）：按领域分组的唯一错误码，覆盖库存(1xxx)、订单(2xxx)、发票(3xxx)、财务(4xxx)、商品(5xxx)、账本(5.5xxx)、合作伙伴(6xxx)、现金流(7xxx)、费用(8xxx)、固定资产(8.5xxx)、银行账户(9xxx)、个人流水与垫付(9.5xxx)、项目成本归集(9.6xxx)、会计准则违规(10xxx) 等全部业务域。
- `ActionType`（枚举）：描述错误响应应驱动前端/Agent 采取的动作——`NONE`、`RETRY`、`USER_CONFIRM`、`USER_INPUT`、`USER_SELECT`、`LOGIN`、`CONTACT_ADMIN`。
- `BusinessError(Exception)`：所有业务逻辑异常的统一抛出类型，构造函数强制 `code` 必须是 `ErrorCode`，并支持通过模板+data 生成中文消息、注入 `ai_instruction`。

全局注册表 `ERROR_REGISTRY: dict[ErrorCode, tuple[int, ActionType, str, str]]` 将每个错误码映射为 `(HTTP状态码, ActionType, 中文消息模板, AI指令)`；启动时 `_build_maps()` 派生出 `ERROR_STATUS_MAP` / `ERROR_ACTION_MAP` / `ERROR_INSTRUCTION_MAP` 供运行时查询。

## 2. 关键文件

| 文件 | 角色 |
|---|---|
| `backend/errors.py` | 错误码、`BusinessError`、`ActionType`、`ERROR_REGISTRY` 的唯一定义处 |
| `backend/main.py` | FastAPI 应用入口，注册各类 `exception_handler` |
| `backend/middleware/readonly_middleware.py` | 中间件层使用 `BusinessError(ErrorCode.READONLY_DATA)` 拦截非法写操作 |
| `backend/operation_result.py` | 写操作的统一返回结构 `OperationResult`，含 `success`、`changes`、`ai_hint`、`entity_type` |
| `backend/handlers.py` | 声明式事件处理器，把业务事件转为 OperationLog 写入点（审计侧的错误相关输出） |

## 3. 架构与约定

### 3.1 异常冒泡路径

业务层（routers / commands / services / engines / domain / crud）一律抛 `BusinessError(code=ErrorCode.XXX, ...)`，而不是 `ValueError`、`HTTPException` 或裸 `Exception`。`main.py` 中注册的处理器负责最终转换：

```
BusinessError → business_error_handler → JSONResponse(status=ERROR_STATUS_MAP[code], content=exc.to_dict())
AccountingError → accounting_error_handler → JSONResponse(status=exc.http_status, content=exc.to_dict())
RequestValidationError → validation_error_handler → 422 + BusinessError(ErrorCode.VALIDATION_ERROR)
IntegrityError → integrity_error_handler → 409 + BusinessError(ErrorCode.DUPLICATE_ENTRY)
SQLAlchemyError → sqlalchemy_error_handler → 500 + INTERNAL_ERROR
Exception → generic_error_handler → 500 + INTERNAL_ERROR
```

### 3.2 消息模板与 AI 指令

每条 `ErrorCode` 在 `ERROR_REGISTRY` 中都绑定一条中文消息模板和一条面向 Agent 的 `ai_instruction`，模板支持 `{field}` 形式的占位符；构造 `BusinessError` 时若未显式传 `message`，则自动用 `template.format(**data)` 生成。`BusinessError.to_dict()` 序列化出 `code`、`message`、`action`、`action_data`、`data`、`ai_instruction`。

### 3.3 字段校验的错误处理

`RequestValidationError` 处理器在 `main.py` 中被重写：它解析 Pydantic 校验错误，利用 `VALIDATION_FIELD_LABELS` 和 `FIELD_ENUM_MAP_BY_PATH` 把英文字段名映射为中文标签，再用 `legal_values_text()` 拼接合法值列表，最终包装成 `BusinessError(ErrorCode.VALIDATION_ERROR)` 返回。

### 3.4 兜底异常原则

`generic_error_handler` 遵循文档化的“原则4/Error-AP1”：**原始异常不进用户消息**，仅放入 `data.exception_type` 和 `data.detail` 供排查，对外只暴露 `INTERNAL_ERROR`。

### 3.5 中间件中的错误表达

`ReadonlyMiddleware` 对受保护路径（期初余额 PUT/DELETE、发票/固定资产/费用/现金流水/销售单/采购单/个人垫付 DELETE 等）直接返回 `JSONResponse(status_code=403, content=BusinessError(...))`，其中 `ai_instruction` 以 `STOP_RETRYING.` 前缀开头，明确阻止 Agent 重试。

### 3.6 写操作返回值

除错误外，所有写操作通过 `OperationResult` 返回统一结构，包含 `operation`、`entity_type`、`entity_id`、`summary`、`ai_hint`、`data`、`changes`、`success`，序列化为 JSON 时自动处理 `Decimal` 转 `float`。

## 4. 观察到的约定与约束

- **业务错误必须抛 `BusinessError`**：仓库内约 830 处 `raise BusinessError` / `BusinessError(...)` 调用分布在命令、引擎、服务、路由等多个层次，表明这是被广泛采纳的约定。
- **错误码命名规范**：`ErrorCode` 枚举按领域分组，前缀如 `INVENTORY_`、`INVOICE_`、`ORDER_`、`INTAKE_`、`PERIOD_CLOSED` 等，新错误需追加到对应分组。
- **错误码必须有注册项**：`ERROR_REGISTRY` 是 HTTP 状态码、动作、消息模板和 AI 指令的唯一真相源；新增 `ErrorCode` 后若不注册，`business_error_handler` 会回退到 422。
- **AI 指令以 `STOP_RETRYING.` 开头**：多数 `ai_instruction` 以此前缀开始，用于让 Agent 停止无意义重试。
- **数据库异常不向用户暴露堆栈**：`IntegrityError` 被识别为重复条目（检测 `sku`/`unique`），其余 `SQLAlchemyError` 统一返回 500 + `INTERNAL_ERROR`。
- **未捕获异常走通用处理器**：任何未被业务代码捕获的 `Exception` 都会进入 `generic_error_handler`，记录日志并以 500 + `INTERNAL_ERROR` 返回。
- **读保护中间件拒绝直接修改历史数据**：`readonly_middleware.py` 用正则白名单禁止对已过账实体的 DELETE/PUT，要求走红冲/取消等替代流程。
- **`OperationResult` 是写操作的统一返回格式**：其 `EntityType` 枚举是全仓实体类型的单一真相源，被事件处理器、日志系统等多处引用。