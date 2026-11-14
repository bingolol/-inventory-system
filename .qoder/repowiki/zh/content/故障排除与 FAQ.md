# 故障排除与 FAQ

<cite>
**本文引用的文件**   
- [README.md](file://README.md)
- [backend/main.py](file://backend/main.py)
- [backend/errors.py](file://backend/errors.py)
- [backend/ai_gateway.py](file://backend/ai_gateway.py)
- [backend/database.py](file://backend/database.py)
- [backend/single_instance.py](file://backend/single_instance.py)
- [backend/handlers.py](file://backend/handlers.py)
- [launcher.py](file://launcher.py)
- [build.py](file://build.py)
- [installer.py](file://installer.py)
- [scripts/diag/check_db.py](file://scripts/diag/check_db.py)
</cite>

## 目录

1. [文档目标与适用对象](#文档目标与适用对象)
2. [快速诊断流程](#快速诊断流程)
3. [安装失败](#安装失败)
4. [端口冲突与服务无法启动](#端口冲突与服务无法启动)
5. [SQLite 权限错误与数据库损坏](#sqlite-权限错误与数据库损坏)
6. [AI 调用超时与接口被拦截](#ai-调用超时与接口被拦截)
7. [财务计算异常](#财务计算异常)
8. [报表数据不一致](#报表数据不一致)
9. [错误码参考](#错误码参考)
10. [日志定位方法](#日志定位方法)
11. [诊断脚本使用指南](#诊断脚本使用指南)
12. [性能瓶颈分析](#性能瓶颈分析)
13. [已知问题、规避方案与修复计划](#已知问题规避方案与修复计划)
14. [给运维的排障清单](#给运维的排障清单)
15. [结论](#结论)

## 文档目标与适用对象

本文面向运维人员和高级开发者，目标是把常见故障从“现象”收敛到“根因”，并提供可复用的排查步骤：

- 安装失败、打包失败、PyInstaller 缺少模块。
- 端口冲突、多实例访问 SQLite、工作区路径错误。
- AI 调用返回 403、白名单未覆盖、请求头缺失。
- 财务计算抛出会计错误或余额不平衡。
- 报表导出失败、版本过期、证据校验不通过。
- 统一错误码、日志位置、诊断脚本和性能观察点。

本仓库的权威运行说明在 [README.md](file://README.md)，生产部署文档在 `docs/操作/生产环境部署指南.md`；本文只解释“出了问题怎么办”。

**本节来源**
- [README.md:1-40](file://README.md#L1-L40)
- [README.md:41-110](file://README.md#L41-L110)

## 快速诊断流程

遇到系统不可用或结果异常时，按以下顺序执行，避免直接重启掩盖根因。

```mermaid
flowchart TD
    Start["开始：发现异常"] --> CheckProcess["检查是否已有进程占用端口"]
    CheckProcess -->|是| KillOld["关闭旧进程或指定新端口"]
    CheckProcess -->|否| CheckWorkspace["检查工作区目录是否存在且可写"]
    CheckWorkspace --> CheckDB["检查 inventory.db 是否存在、权限正常"]
    CheckDB --> CheckLog["查看 app.log 最新错误"]
    CheckLog --> CheckHealth["调用 /api/health 确认后端就绪"]
    CheckHealth --> IsAI["是否为 AI 调用？"]
    IsAI -->|是| CheckHeaders["检查 X-Operator 与规范接口白名单"]
    IsAI -->|否| CheckBusiness["根据业务领域定位错误码"]
    CheckHeaders --> Resolve["解决后重试"]
    CheckBusiness --> Resolve
    KillOld --> Resolve
```

**图示来源**
- [launcher.py:46-93](file://launcher.py#L46-L93)
- [launcher.py:200-232](file://launcher.py#L200-L232)
- [backend/main.py:306-374](file://backend/main.py#L306-L374)
- [backend/ai_gateway.py:336-385](file://backend/ai_gateway.py#L336-L385)

**本节来源**
- [launcher.py:46-93](file://launcher.py#L46-L93)
- [launcher.py:200-232](file://launcher.py#L200-L232)
- [backend/main.py:306-374](file://backend/main.py#L306-L374)
- [backend/ai_gateway.py:293-418](file://backend/ai_gateway.py#L293-L418)

## 安装失败

### 典型现象

- 双击安装包无响应。
- 安装向导弹出“安装失败”。
- 构建时报 PyInstaller 缺少模块。
- 桌面快捷方式已创建但双击后闪退。
- 前端构建产物不存在导致打包失败。

### 根因分类

| 现象 | 可能原因 | 对应实现 |
|---|---|---|
| 安装包 GUI 崩溃 | tkinter 依赖缺失、安装包资源目录不存在 | [installer.py:1-191](file://installer.py#L1-L191) |
| 复制程序文件失败 | `_internal`、exe、图标等资源未随包发布 | [installer.py:128-166](file://installer.py#L128-L166) |
| 快捷方式创建失败 | PowerShell 执行策略限制或 COM 对象不可用 | [installer.py:49-72](file://installer.py#L49-L72) |
| 打包找不到 exe | PyInstaller 未生成预期输出 | [build.py:130-158](file://build.py#L130-L158) |
| 前端构建失败 | node_modules 缺失或 `frontend/dist` 不存在 | [build.py:28-56](file://build.py#L28-L56) |
| PyInstaller 报 missing module | 虚拟环境中未安装缺失包 | [README.md:96-107](file://README.md#L96-L107) |

### 处理步骤

1. **先确认安装包是否完整。**  
   检查 dist 目录下是否存在应用主程序和安装包。若只有源码，需要先执行构建脚本。

2. **开发模式构建：**  
   ```text
   python build.py
   ```
   该脚本会依次执行前端构建、数据库模板创建、PyInstaller 打包和安装器生成。

3. **前端构建失败：**  
   进入 `frontend` 目录，执行 `npm install` 后再执行 `npm run build`，确保 `frontend/dist` 存在。

4. **PyInstaller 缺少模块：**  
   在虚拟环境中安装缺失包，或将模块加入 `inventory.spec` 的隐藏导入项。

5. **安装向导报错：**  
   查看弹窗中的异常信息；如果提示安装包数据不存在，说明打包资源不完整，应重新构建。

6. **快捷方式失败：**  
   以管理员身份打开 PowerShell，检查执行策略；或直接手动创建桌面快捷方式，目标指向生成的 exe。

7. **双击 exe 闪退：**  
   检查 `%APPDATA%\进销存管理系统\app.log`，并查看桌面是否生成了“进销存管理系统_启动失败.txt”。

**本节来源**
- [README.md:96-110](file://README.md#L96-L110)
- [build.py:28-56](file://build.py#L28-L56)
- [build.py:110-158](file://build.py#L110-L158)
- [installer.py:49-72](file://installer.py#L49-L72)
- [installer.py:120-178](file://installer.py#L120-L178)
- [launcher.py:150-199](file://launcher.py#L150-L199)

## 端口冲突与服务无法启动

### 典型现象

- 启动时报端口已被占用。
- 同时运行多个实例后 SQLite 出现并发写入错误。
- 设置 `INVENTORY_PORT` 无效。
- 启动器等待 `/api/health` 超时。

### 设计约束

系统通过两种方式防止多实例访问同一 SQLite：

1. 启动器自动检测可用端口，默认从 8000 扫描到 8099。
2. `single_instance.py` 提供单实例保护，若端口已绑定则打印友好提示并退出。
3. 工作区内的 `port.txt` 记录当前服务使用的端口。

```mermaid
sequenceDiagram
    participant User as "用户"
    participant Launcher as "launcher.py"
    participant OS as "操作系统"
    participant Uvicorn as "uvicorn"
    participant API as "FastAPI"
    
    User->>Launcher: 启动系统
    Launcher->>OS: 检测 INVENTORY_PORT
    alt 环境变量指定端口
        Launcher->>Launcher: 验证端口号
    else 自动检测
        Launcher->>OS: 逐个探测 8000~8099
    end
    Launcher->>Uvicorn: 启动后端服务
    Uvicorn->>API: 初始化应用生命周期
    API->>API: 初始化数据库与工作区
    Launcher->>API: 轮询 /api/health
    API-->>Launcher: 200 就绪
    Launcher-->>User: 打开应用窗口
```

**图示来源**
- [launcher.py:46-93](file://launcher.py#L46-L93)
- [launcher.py:150-232](file://launcher.py#L150-L232)
- [backend/main.py:46-84](file://backend/main.py#L46-L84)

### 处理步骤

1. **检查是否已有进程占用端口。**  
   Windows 下可使用任务管理器或命令行查找占用 8000 端口的进程。

2. **强制指定端口：**  
   设置环境变量 `INVENTORY_PORT=8080`，跳过自动检测。

3. **清理旧进程：**  
   如果残留 Python、uvicorn 或打包后的进程仍在运行，先结束进程再重新启动。

4. **不要并行启动多个实例：**  
   多个进程共享同一个 SQLite 会导致数据库锁、数据损坏和随机读取不一致。

5. **确认健康检查：**  
   服务启动后应能访问 `http://localhost:<端口>/api/health`。

6. **启动器超时：**  
   如果 launcher 报“后端服务启动超时”，说明 FastAPI 未能在 30 秒内返回健康响应，应优先查看 `app.log`。

**本节来源**
- [launcher.py:46-93](file://launcher.py#L46-L93)
- [launcher.py:150-232](file://launcher.py#L150-L232)
- [backend/single_instance.py:1-28](file://backend/single_instance.py#L1-L28)
- [README.md:110-140](file://README.md#L110-L140)

## SQLite 权限错误与数据库损坏

### 典型现象

- 启动时报 SQLite 权限错误。
- 写入时提示数据库被锁定。
- 直接通过 SQLAlchemy text 执行 DML 被拒绝。
- ORM flush 时被拦截。
- 数据库文件位于不可写目录。

### 工作区布局

工作区根目录包含：

- `inventory.db`：SQLite 数据库。
- `uploads/images`：上传文件。
- `app.log`：应用日志。
- `port.txt`：当前运行端口。

默认工作区为 `%APPDATA%\进销存管理系统`，可通过 `INVENTORY_WORKSPACE` 覆盖。

### 安全拦截机制

数据库层对非 API 直写有严格防护：

- DDL（drop、alter、create、truncate）直接拒绝。
- ORM 的 Insert、Update、Delete 在非维护模式下拒绝。
- raw SQL 中的 DML 会被字符串检测拦截。
- Session flush 阶段对新增、修改、删除也做拦截。
- 所有违规都返回 `SECURITY_VIOLATION`。

```mermaid
flowchart TD
    Enter["SQL 执行入口"] --> Maintenance{"维护模式？"}
    Maintenance -->|是| Allow["允许执行"]
    Maintenance -->|否| CheckDDL{"是否 DDL？"}
    CheckDDL -->|是| BlockDDL["拒绝：禁止结构变更"]
    CheckDDL -->|否| CheckORM{"是否 ORM 写？"}
    CheckORM -->|是| BlockORM["拒绝：请通过合规 API"]
    CheckORM -->|否| CheckRaw{"是否 Raw SQL DML？"}
    CheckRaw -->|是| BlockRaw["拒绝：CTE 内 DML 被拦截"]
    CheckRaw -->|否| Allow
```

**图示来源**
- [backend/database.py:31-71](file://backend/database.py#L31-L71)
- [backend/database.py:114-120](file://backend/database.py#L114-L120)

### 处理步骤

1. **确认数据库文件可写。**  
   检查 `%APPDATA%\进销存管理系统\inventory.db` 及其父目录的读写权限。

2. **不要用外部工具直接写入业务表。**  
   所有写操作必须通过后端 API；数据库层的 `before_flush` 和 `before_execute` 会拦截直接写。

3. **不要手动执行 drop/alter/create/truncate。**  
   这些 DDL 会被视为安全违规。

4. **数据库被锁定：**  
   通常是因为存在另一个进程持有写锁，或上一个实例未正常退出。先终止旧进程，再重试。

5. **WAL 模式：**  
   系统初始化时会启用 SQLite WAL 模式，改善并发读性能和一致性，但不能替代“单实例访问”约束。

6. **需要直连数据库时：**  
   仅用于运维查询，不要执行写操作。引擎由 `database.get_engine()` 暴露，但业务代码应走 ORM。

**本节来源**
- [README.md:110-140](file://README.md#L110-L140)
- [backend/database.py:31-71](file://backend/database.py#L31-L71)
- [backend/database.py:77-85](file://backend/database.py#L77-L85)
- [backend/database.py:114-120](file://backend/database.py#L114-L120)
- [scripts/diag/check_db.py:1-3](file://scripts/diag/check_db.py#L1-L3)

## AI 调用超时与接口被拦截

### 典型现象

- AI 调用 POST/PUT/DELETE/PATCH 返回 403。
- curl 直调写接口被拒绝。
- AI Agent 使用了已废弃的变体接口。
- 调用成功但没有期望的状态返回。
- AI 反复重试被拦截接口。

### 网关行为

AI 网关是中间件栈最外层，核心规则如下：

| 请求类型 | 行为 |
|---|---|
| GET / HEAD | 查询全部放行 |
| 写操作 + 无 `X-Operator` | 403，要求设置 user 或 ai |
| 写操作 + `X-Operator: user` | 前端正常操作，全部放行 |
| 写操作 + `X-Operator: ai` | 白名单匹配，命中放行 |
| 写操作 + `X-Operator: ai` + 未命中白名单 | 403，附带建议端点 |
| 基础设施前缀 | `/api/_ai`、`/api/bootstrap`、`/api/confirm`、`/api/health`、`/api/enums`、`/api/accounts`、`/api/auth` 始终放行 |

```mermaid
sequenceDiagram
    participant Client as "AI 客户端"
    participant Gateway as "AIGatewayMiddleware"
    participant Router as "后端路由"
    participant Handler as "业务处理器"
    
    Client->>Gateway: 写请求
    Gateway->>Gateway: 检查 X-Operator
    alt 无 X-Operator
        Gateway-->>Client: 403 拒绝
    else X-Operator = user
        Gateway->>Router: 放行
    else X-Operator = ai
        Gateway->>Gateway: 匹配 AI_CAPABILITIES
        alt 白名单命中
            Gateway->>Router: 放行并包装 state_after
        else 未命中
            Gateway-->>Client: 403 + 建议端点
        end
    end
```

**图示来源**
- [backend/ai_gateway.py:293-418](file://backend/ai_gateway.py#L293-L418)

### 处理步骤

1. **curl 直调写接口：**  
   必须添加 `X-Operator: user` 或 `X-Operator: ai`。前端会自动设置 `user`，脚本不会自动设置。

2. **AI Agent 返回 403：**  
   确认使用的是 `AI_CAPABILITIES` 中定义的规范接口，而不是历史变体端点。

3. **查看响应中的建议字段：**  
   被拦截时，网关会尝试给出应使用的规范端点，AI 不应继续重试被明确标记为“STOP_RETRYING”的请求。

4. **状态丢失：**  
   白名单接口的响应会被包装，内部处理器可以通过 `_state_after` 或 `OperationResult.changes` 返回状态快照。

5. **AI 超时：**  
   403 不是网络超时。若确认为网络或上游 LLM 超时，应在客户端侧配置合理的连接与读取超时，并只对幂等接口重试。

**本节来源**
- [backend/ai_gateway.py:1-60](file://backend/ai_gateway.py#L1-L60)
- [backend/ai_gateway.py:176-198](file://backend/ai_gateway.py#L176-L198)
- [backend/ai_gateway.py:293-418](file://backend/ai_gateway.py#L293-L418)
- [backend/errors.py:700-725](file://backend/errors.py#L700-L725)

## 财务计算异常

### 典型现象

- 凭证过账失败。
- 资产负债表不平衡。
- 费用分摊异常。
- 固定资产折旧计算错误。
- 银行手续费或利息凭证异常。
- 月末结账抛会计错误。

### 错误模型

财务相关异常通常由会计引擎抛出 `AccountingError`，再由主应用的异常处理器转为结构化响应。业务逻辑错误应使用 `BusinessError`，而非裸 `ValueError` 或 `HTTPException`。

关键映射：

- `BusinessError` → 由 `main.py` 的异常处理器转换为 JSON，状态码来自 `ERROR_STATUS_MAP`。
- `AccountingError` → 转为 422，保留法规依据、计算明细和 AI 引导。
- `IntegrityError` → 转为 500，表示数据库完整性错误。
- 其他未捕获异常 → 转为 500。

```mermaid
flowchart TD
    Request["业务请求"] --> Engine["财务/库存/税务引擎"]
    Engine --> Valid{"计算有效？"}
    Valid -->|是| Commit["提交事务"]
    Valid -->|否| BusinessErr["抛出 BusinessError"]
    BusinessErr --> Mapper["ERROR_STATUS_MAP 映射状态码"]
    Mapper --> Response["结构化错误响应"]
    Commit --> Done["完成"]
```

**图示来源**
- [backend/main.py:306-374](file://backend/main.py#L306-L374)
- [backend/errors.py:700-789](file://backend/errors.py#L700-L789)

### 处理步骤

1. **优先看错误码。**  
   财务异常多数是业务约束触发，例如科目不匹配、期间已关闭、发票认证状态不正确、税额不一致等。

2. **区分业务错误与系统错误：**  
   - 业务错误：通常是 422，带有 `action`、`action_data`、`data`。
   - 系统错误：可能是 500，表示数据库、依赖或服务异常。

3. **检查期间状态：**  
   若涉及月末结账、税费申报，确认期间未被关闭。

4. **核对发票与订单金额：**  
   价税合计、不含税金额、税额必须一致；发票行级税明细缺失也会触发校验错误。

5. **检查会计科目配置：**  
   固定资产、无形资产、存货、银行账户等都有科目映射，科目缺失或不匹配会导致过账失败。

6. **调试会计引擎：**  
   关注 `accounting_engine`、`engine_journal`、`finance_integration` 以及各资产引擎抛出的会计错误。

**本节来源**
- [backend/main.py:306-374](file://backend/main.py#L306-L374)
- [backend/errors.py:1-120](file://backend/errors.py#L1-L120)
- [backend/errors.py:700-789](file://backend/errors.py#L700-L789)

## 报表数据不一致

### 典型现象

- 报表导出失败。
- 报表版本未找到或版本过期。
- 报表证据校验失败。
- 固定版本模板预检失败。
- 导出回读与保存不一致。
- 报表数据与总账、明细不一致。

### 相关错误码

报表领域的主要错误码包括：

- `REPORT_TEMPLATE_REQUIRED`：报表模板缺失。
- `REPORT_VERSION_NOT_FOUND`：报表版本不存在。
- `REPORT_VERSION_INPUT_INVALID`：版本输入非法。
- `REPORT_VERSION_STALE`：版本已过期。
- `REPORT_EVIDENCE_INVALID`：证据无效。
- `REPORT_EVIDENCE_NOT_FOUND`：证据未找到。
- `REPORT_EVIDENCE_STALE`：证据已过期。
- `REPORT_EVIDENCE_CONFLICT`：证据冲突。
- `REPORT_SELECTION_INVALID`：报表选择非法。
- `REPORT_TEMPLATE_INVALID`：模板非法。
- `REPORT_PREVIEW_STALE`：预览数据过期。
- `REPORT_NOT_READY`：报表尚未就绪。
- `REPORT_EXPORT_VERIFICATION_FAILED`：导出校验失败。
- `REPORT_CONTRACT_INVALID`：报表合同无效。
- `REPORT_WARNING_NOT_FOUND`：预警记录未找到。
- `REPORT_BASELINE_NOT_FOUND`：基线未找到。
- `REPORT_EXPLANATION_NOT_FOUND`：说明未找到。
- `REPORT_TRACE_INVALID`：追溯链无效。

### 处理步骤

1. **确认报表模板存在且版本正确。**  
   若提示模板缺失或版本非法，应先恢复或更新模板。

2. **确认报表版本未过期。**  
   若版本 stale，需要重新生成报表快照。

3. **检查证据链：**  
   报表版本可能依赖原件、人工核对记录、报送声明或合同；任一缺失都会导致导出失败。

4. **核对导出预检：**  
   使用导出预检接口确认模板回读是否正常，再执行正式导出。

5. **审计日志定位：**  
   报表版本创建、证据登记、核对记录都会通过事件处理器写入统一操作日志，便于追踪谁在何时修改了口径。

**本节来源**
- [backend/errors.py:1-120](file://backend/errors.py#L1-L120)
- [backend/handlers.py:1-79](file://backend/handlers.py#L1-L79)
- [backend/ai_gateway.py:109-115](file://backend/ai_gateway.py#L109-L115)

## 错误码参考

### 错误响应结构

所有 `BusinessError` 序列化为统一结构：

| 字段 | 含义 |
|---|---|
| `error.code` | 业务错误码 |
| `error.message` | 用户可读消息 |
| `error.action` | 客户端动作指令 |
| `error.action_data` | 动作所需参数，如字段名列表 |
| `error.data` | 上下文数据 |
| `error.ai_instruction` | AI 客户端专用指令 |

常用动作：

| 动作 | 含义 |
|---|---|
| `none` | 无需特殊操作 |
| `retry` | 可重试 |
| `user_confirm` | 需要用户确认 |
| `user_input` | 需要用户修改输入 |
| `user_select` | 需要用户选择 |
| `login` | 需要重新登录 |
| `contact_admin` | 联系管理员 |

### 重点错误码分组

| 分组 | 代表错误码 | 典型场景 |
|---|---|---|
| 库存 | `INVENTORY_INSUFFICIENT`、`INVENTORY_NEGATIVE_AMOUNT` | 库存不足、负库存 |
| 订单 | `ORDER_NOT_FOUND`、`ORDER_INVALID_STATE` | 订单不存在、状态机不允许的操作 |
| 发票 | `INVOICE_NOT_FOUND`、`INVOICE_DUPLICATE_NUMBER`、`INVOICE_FACE_INVALID` | 发票重复、票面字段缺失 |
| 财务 | `BALANCE_SHEET_UNBALANCED`、`PERIOD_CLOSED`、`TAX_CHECK_PARAMETERS_INVALID` | 报表不平衡、期间关闭 |
| 商品 | `PRODUCT_NOT_FOUND`、`PRODUCT_HAS_TRANSACTIONS` | 商品不存在、仍有交易 |
| 合作伙伴 | `SUPPLIER_NOT_FOUND`、`CUSTOMER_NOT_FOUND` | 供应商或客户不存在 |
| 个人流水 | `PERSONAL_CATEGORY_INVALID` | 个人流水类别非法 |
| 项目成本 | `PROJECT_NOT_FOUND`、`PROJECT_COST_SOURCE_FORBIDDEN` | 项目成本归集约束 |
| 会计准则 | `RULE_VIOLATION` | 会计规则违规 |
| 通用 | `VALIDATION_ERROR`、`TRUTH_SOURCE_FIELD_MISSING`、`DUPLICATE_ENTRY` | 通用校验与真相源缺失 |
| 安全 | `SECURITY_VIOLATION` | 直接写数据库、执行 DDL、绕过 API |

注意：`SECURITY_VIOLATION` 的 HTTP 状态码为 403，AI 指令通常为“停止重试”，因为这是安全策略拦截，不是网络错误。

**本节来源**
- [backend/errors.py:1-120](file://backend/errors.py#L1-L120)
- [backend/errors.py:700-789](file://backend/errors.py#L700-L789)
- [backend/main.py:306-374](file://backend/main.py#L306-L374)
- [backend/ai_gateway.py:336-385](file://backend/ai_gateway.py#L336-L385)

## 日志定位方法

### 日志位置

| 组件 | 日志位置 |
|---|---|
| 应用日志 | 工作区 `app.log` |
| 启动器日志 | 控制台或打包后的 stderr |
| uvicorn 访问日志 | 由 launcher 配置的 stdout/stderr |
| 桌面崩溃报告 | 桌面“进销存管理系统_启动失败.txt” |
| 端口信息 | 工作区 `port.txt` |

### 日志格式

应用日志格式为：

```text
时间 [级别] 日志名称: 消息
```

后端通过 `logging.basicConfig` 同时输出到文件和标准流，并在 Windows 下强制 UTF-8 编码，避免中文乱码。

### 定位技巧

1. **先看最近 100 行错误日志。**  
   优先找 `ERROR` 和 `Exception`。

2. **关联请求：**  
   若知道业务单据编号、订单号、发票号，可在日志中搜索对应标识。

3. **区分启动期与运行期：**  
   启动期错误多出现在 `lifespan`、`init_db`、`ensure_workspace`；运行期错误多出现在路由、命令、引擎层。

4. **操作审计：**  
   订单创建、取消、退货、删除等操作会通过事件处理器写入统一操作日志，便于还原业务轨迹。

5. **启动失败：**  
   如果 launcher 无法启动后端，检查桌面崩溃报告和 `app.log`。

**本节来源**
- [backend/main.py:20-44](file://backend/main.py#L20-L44)
- [launcher.py:150-199](file://launcher.py#L150-L199)
- [launcher.py:200-232](file://launcher.py#L200-L232)
- [backend/handlers.py:1-79](file://backend/handlers.py#L1-L79)

## 诊断脚本使用指南

### 内置诊断脚本

仓库中包含一个轻量数据库诊断脚本：

- 路径：`scripts/diag/check_db.py`
- 作用：使用 sqlite3 直连 `inventory.db`，适合快速判断数据库文件是否可打开。

使用方式：

```text
cd backend
python ../scripts/diag/check_db.py
```

如果脚本无法连接数据库，通常意味着：

- 数据库文件不存在。
- 文件被其他进程锁定。
- 当前用户没有读写权限。
- 工作区路径与实际数据库路径不一致。

### 其他运维脚本

仓库还包含迁移、补数、审计、回归测试等脚本，例如：

- `scripts/backfill_vat_output_tax.py`：增值税销项税补数。
- `scripts/migrate_account_renumber.py`：科目重编号迁移。
- `scripts/migrate_6711_late_fee.py`：滞纳金迁移。
- `scripts/run_isolated_backend_tests.py`：隔离后端测试。
- `scripts/l2_smoke.py`：冒烟测试。

这些脚本通常用于数据修复或质量验证，不建议在生产环境随意运行；执行前应备份数据库。

**本节来源**
- [scripts/diag/check_db.py:1-3](file://scripts/diag/check_db.py#L1-L3)
- [scripts/backfill_vat_output_tax.py:32-47](file://scripts/backfill_vat_output_tax.py#L32-L47)
- [scripts/migrate_6711_late_fee.py:71-82](file://scripts/migrate_6711_late_fee.py#L71-L82)

## 性能瓶颈分析

### SQLite 特性

本项目使用 SQLite，优点是可部署简单、单文件数据库；代价是并发写能力有限。系统通过以下方式缓解：

- 启用 WAL 模式。
- 使用 SQLAlchemy 连接池与 ORM。
- 通过中间件和安全层限制非 API 写操作。
- 通过单实例保护避免多进程竞争。

### 主要瓶颈位置

| 场景 | 潜在瓶颈 | 优化建议 |
|---|---|---|
| 高并发写入 | SQLite 写锁 | 保持单实例，避免并行写入 |
| 大报表导出 | 全量聚合 SQL | 分批查询、增加索引、缩小查询范围 |
| 库存盘点 | 大量库存调整 | 分批次审批转销 |
| 月末结账 | 税费计算+凭证生成 | 避开高峰时段，提前准备基础数据 |
| AI 批量调用 | 白名单匹配与响应包装 | 减少无效重试，复用连接 |
| 前端静态资源 | 打包后静态文件体积 | 按需构建前端，缓存静态资源 |

### 观察指标

- `app.log` 中频繁出现的相同错误。
- 数据库文件大小增长异常。
- 报表生成耗时。
- 月末结账耗时。
- AI 调用重试次数。
- SQLite 文件句柄是否被长期占用。

**本节来源**
- [backend/database.py:77-85](file://backend/database.py#L77-L85)
- [backend/single_instance.py:1-28](file://backend/single_instance.py#L1-L28)
- [backend/main.py:306-374](file://backend/main.py#L306-L374)

## 已知问题、规避方案与修复计划

### 已知问题

1. **直接写数据库会被拦截。**  
   系统通过 `before_flush`、`before_execute`、DDL/DML 关键词检测阻止非 API 写操作。这不是 bug，而是安全设计。

2. **AI 非白名单接口返回 403。**  
   这是网关的正常行为。新增 AI 能力应扩展 `AI_CAPABILITIES`，而不是开放任意路由。

3. **SQLite 不适合多进程并发写。**  
   即使开启 WAL，仍应避免多个进程同时写入同一数据库。

4. **打包依赖缺失。**  
   PyInstaller 需要完整的虚拟环境和正确的 spec 配置。

5. **报表版本过期会导致导出失败。**  
   这是为了防止基于过期快照导出不一致数据。

### 临时规避方案

| 问题 | 临时方案 | 风险 |
|---|---|---|
| 端口冲突 | 设置 `INVENTORY_PORT` 指定空闲端口 | 需确保端口不被其他服务占用 |
| AI 调用 403 | 使用白名单中的规范接口 | 不得绕过网关直接调用内部路由 |
| 数据库被锁定 | 关闭旧进程，只保留一个实例 | 不能掩盖数据竞争根因 |
| 直接写库需求 | 通过 API 或命令层封装 | 绕过安全层可能造成数据不一致 |
| 报表版本过期 | 重新生成报表快照 | 不能跳过证据核对 |

### 修复计划建议

- 将常见错误码补充到前端和用户可见的错误提示中。
- 为 AI 网关增加更明确的“推荐端点”提示。
- 为高频报表增加分页、缓存或异步导出。
- 为安装器增加更明确的错误位置和解决方案提示。
- 为 SQLite 数据库增加定期备份与健康检查。
- 为财务引擎增加更细粒度的失败定位，例如具体分录、科目、期间。

**本节来源**
- [backend/database.py:31-71](file://backend/database.py#L31-L71)
- [backend/ai_gateway.py:60-198](file://backend/ai_gateway.py#L60-L198)
- [backend/errors.py:700-789](file://backend/errors.py#L700-L789)
- [README.md:96-110](file://README.md#L96-L110)

## 给运维的排障清单

### 启动类

- [ ] 是否已有 Python 或打包进程占用端口。
- [ ] `INVENTORY_PORT` 是否指向有效端口。
- [ ] 工作区目录是否存在且可写。
- [ ] `inventory.db` 是否存在且未被锁定。
- [ ] `app.log` 是否有启动错误。
- [ ] `/api/health` 是否返回 200。

### AI 调用类

- [ ] 是否携带 `X-Operator`。
- [ ] 是否使用 `AI_CAPABILITIES` 中的规范接口。
- [ ] 是否误用已废弃变体端点。
- [ ] 是否对 403 无限重试。
- [ ] 是否配置合理的网络超时。

### 财务类

- [ ] 是否处于已关闭期间。
- [ ] 发票价税合计是否与明细一致。
- [ ] 会计科目是否配置正确。
- [ ] 固定资产、无形资产、存货是否完成必要初始化。
- [ ] 是否通过 API 触发记账，而不是直写数据库。

### 报表类

- [ ] 报表模板是否存在。
- [ ] 报表版本是否过期。
- [ ] 证据链是否完整。
- [ ] 导出预检是否通过。
- [ ] 审计日志中是否有口径变更记录。

### 数据修复类

- [ ] 是否已备份数据库。
- [ ] 是否理解脚本的影响范围。
- [ ] 是否在测试环境验证过。
- [ ] 是否记录修复工单和回滚方案。

**本节来源**
- [launcher.py:46-93](file://launcher.py#L46-L93)
- [launcher.py:150-232](file://launcher.py#L150-L232)
- [backend/ai_gateway.py:293-418](file://backend/ai_gateway.py#L293-L418)
- [backend/errors.py:1-120](file://backend/errors.py#L1-L120)
- [backend/handlers.py:1-79](file://backend/handlers.py#L1-L79)

## 结论

本系统的故障排除应以“错误码 + 日志 + 工作区 + 数据库”为核心线索：

- 安装失败优先检查构建产物、安装包资源和桌面崩溃报告。
- 端口冲突优先检查进程占用和 `INVENTORY_PORT`。
- SQLite 错误优先检查权限、锁和工作区路径，不要绕过安全层。
- AI 403 优先检查请求头和规范接口白名单。
- 财务异常优先看 `BusinessError` 或 `AccountingError` 的结构化响应。
- 报表不一致优先检查模板、版本、证据和审计日志。

这套工具箱适用于日常运维、上线回滚和数据修复；对于复杂问题，应结合 `app.log`、数据库备份和测试脚本逐步缩小根因。