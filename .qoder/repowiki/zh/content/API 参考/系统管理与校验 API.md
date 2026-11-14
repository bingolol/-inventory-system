# 系统管理与校验 API

<cite>
**本文引用的文件**   
- [backend/main.py](file://backend/main.py)
- [backend/middleware/write_permission.py](file://backend/middleware/write_permission.py)
- [backend/middleware/readonly_middleware.py](file://backend/middleware/readonly_middleware.py)
- [backend/routers/auth.py](file://backend/routers/auth.py)
- [backend/routers/bootstrap.py](file://backend/routers/bootstrap.py)
- [backend/routers/backup.py](file://backend/routers/backup.py)
- [backend/routers/logs.py](file://backend/routers/logs.py)
- [backend/routers/knowledge_rules.py](file://backend/routers/knowledge_rules.py)
- [backend/routers/check.py](file://backend/routers/check.py)
- [backend/routers/accounting_check.py](file://backend/routers/accounting_check.py)
- [backend/routers/tax_check.py](file://backend/routers/tax_check.py)
- [backend/routers/business_todos.py](file://backend/routers/business_todos.py)
- [backend/routers/export.py](file://backend/routers/export.py)
</cite>

## 目录
1. [简介](#简介)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [详细接口说明](#详细接口说明)
6. [依赖与权限关系分析](#依赖与权限关系分析)
7. [性能与一致性注意事项](#性能与一致性注意事项)
8. [故障排查指南](#故障排查指南)
9. [结论](#结论)
10. [附录：管理员常用操作示例](#附录管理员常用操作示例)

## 简介
本文面向系统管理员、运维人员和二次开发使用者，系统化整理本系统的“管理与校验类”API，包括认证、引导初始化、备份恢复、日志查询、知识规则、二次确认、系统检查、账务检查、税务检查以及待办任务等。文档重点说明：
- 每个接口的用途、请求参数、响应结构和典型错误。
- 写权限、只读保护、二次确认与安全限制如何体现在中间件和路由中。
- 知识规则如何影响记账行为，校验接口如何发现数据不一致。
- 导出接口如何生成 Excel 或 PDF 文件，以及如何结合备份进行数据归档。
- 管理员常见操作流程，例如初始化系统、执行账务检查、导出报表、配置并查看知识规则。

## 项目结构
本项目的后端基于 FastAPI，入口在 `backend/main.py`，负责注册跨域、中间件栈、生命周期启动逻辑，并导入所有业务路由模块。与管理与校验相关的核心路由集中在 `backend/routers` 下；写权限、只读拦截和二次确认由 `backend/middleware` 提供统一能力；认证流程在 `backend/routers/auth.py` 中实现；引导初始化在 `backend/routers/bootstrap.py` 中暴露；备份、日志、知识规则、检查、导出和待办分别对应独立路由文件。

```mermaid
graph TB
    App["FastAPI 应用<br/>backend/main.py"] --> Auth["认证路由<br/>routers/auth.py"]
    App --> Bootstrap["引导初始化<br/>routers/bootstrap.py"]
    App --> Backup["备份与恢复<br/>routers/backup.py"]
    App --> Logs["日志查询<br/>routers/logs.py"]
    App --> Knowledge["知识规则查询<br/>routers/knowledge_rules.py"]
    App --> Check["系统检查<br/>routers/check.py"]
    App --> AccountingCheck["账务检查<br/>routers/accounting_check.py"]
    App --> TaxCheck["税务检查<br/>routers/tax_check.py"]
    App --> Todos["待办任务<br/>routers/business_todos.py"]
    App --> Export["导出报表<br/>routers/export.py"]

    Middleware["中间件栈<br/>write_permission / readonly / confirm"] --> App
```

**图表来源**
- [backend/main.py:1-200](file://backend/main.py#L1-L200)
- [backend/routers/auth.py](file://backend/routers/auth.py)
- [backend/routers/bootstrap.py](file://backend/routers/bootstrap.py)
- [backend/routers/backup.py](file://backend/routers/backup.py)
- [backend/routers/logs.py](file://backend/routers/logs.py)
- [backend/routers/knowledge_rules.py](file://backend/routers/knowledge_rules.py)
- [backend/routers/check.py](file://backend/routers/check.py)
- [backend/routers/accounting_check.py](file://backend/routers/accounting_check.py)
- [backend/routers/tax_check.py](file://backend/routers/tax_check.py)
- [backend/routers/business_todos.py](file://backend/routers/business_todos.py)
- [backend/routers/export.py](file://backend/routers/export.py)

**章节来源**
- [backend/main.py:1-200](file://backend/main.py#L1-L200)

## 核心组件
本节从系统安全与运行期角度，说明与管理校验 API 密切相关的三个核心组件：认证、写权限与只读保护、二次确认。

### 认证与用户管理
认证路由提供以下关键能力：
- 判断系统中是否已有用户。
- 首次注册用户，并在无账本时创建默认公司账本及纳税人初始历史。
- 用户名密码登录，支持旧哈希兼容与新令牌签发。
- 自动登录接口，用于首次初始化环境，自动创建默认账本和管理员账户。
- 访问令牌刷新、修改密码、注销和用户信息查询（由路由定义和相关 schema 支撑）。

认证过程包含：
- 登录频率限制，防止短时间内大量失败尝试。
- 使用 PBKDF2 加盐哈希存储密码。
- 签发短期访问令牌和较长有效期刷新令牌，并将哈希值写入数据库。
- 通过令牌查找当前用户，要求用户处于激活状态且未过期。

**章节来源**
- [backend/routers/auth.py:1-200](file://backend/routers/auth.py#L1-L200)

### 写权限与只读保护
写权限中间件对 HTTP 写方法设置内部写权限标记，供后续业务层识别写请求。只读中间件则阻止直接修改或删除关键历史数据，强制使用替代业务流程，例如红冲、取消、处置等。

| 保护类型 | 作用范围 | 典型行为 |
|---|---|---|
| 写权限中间件 | POST、PUT、DELETE、PATCH | 为已放行写请求设置写权限标记 |
| 只读中间件 | 期初余额、发票、固定资产、费用、现金流水、销售单、采购单、个人垫付单 | 阻止直接 PUT/DELETE，返回只读错误并提示替代操作 |

**章节来源**
- [backend/middleware/write_permission.py:1-24](file://backend/middleware/write_permission.py#L1-L24)
- [backend/middleware/readonly_middleware.py:1-56](file://backend/middleware/readonly_middleware.py#L1-L56)

### 二次确认机制
系统在启动阶段清理过期的二次确认令牌，并通过中间件对危险写操作引入二次确认流程。二次确认通常用于高风险操作，如删除、批量处理、重要财务变更等。调用方需要先获取确认令牌，再携带该令牌完成最终写操作。

**章节来源**
- [backend/main.py:1-200](file://backend/main.py#L1-L200)

## 架构总览
下图展示管理员发起一次写操作的典型路径：浏览器或客户端调用后端 API，依次经过外部网关、写权限、只读保护、二次确认等中间件，再进入具体路由和业务服务。

```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant Gateway as "外部网关中间件"
    participant WritePerm as "写权限中间件"
    participant ReadOnly as "只读中间件"
    participant Confirm as "二次确认中间件"
    participant Router as "管理校验路由"
    participant Service as "业务服务"

    Client->>Gateway: "发送请求"
    Gateway->>WritePerm: "转发请求"
    WritePerm->>ReadOnly: "判断是否为写方法"
    ReadOnly->>Confirm: "判断是否触发只读拦截"
    Confirm->>Router: "允许或拒绝"
    Router->>Service: "执行业务逻辑"
    Service-->>Router: "返回结果或错误"
    Router-->>Client: "响应 JSON 或文件"
```

**图表来源**
- [backend/main.py:1-200](file://backend/main.py#L1-L200)
- [backend/middleware/write_permission.py:1-24](file://backend/middleware/write_permission.py#L1-L24)
- [backend/middleware/readonly_middleware.py:1-56](file://backend/middleware/readonly_middleware.py#L1-L56)

## 详细接口说明

### 认证接口

#### 判断是否存在用户
- **用途**：前端或安装程序判断系统是否已完成首次初始化。
- **路径**：`GET /api/auth/has-users`
- **权限**：无需登录即可调用。
- **请求参数**：无。
- **响应结构**：
  - `hasUsers`：布尔值，表示系统中是否存在用户。
- **典型错误**：无特定业务错误，异常由全局错误处理器转换。

**章节来源**
- [backend/routers/auth.py:1-200](file://backend/routers/auth.py#L1-L200)

#### 注册用户
- **用途**：首次初始化时注册用户，若系统已有用户则拒绝重复注册。
- **路径**：`POST /api/auth/register`
- **权限**：无登录态时可调用，但仅当系统无用户时成功。
- **请求体**：用户名和密码。
- **响应结构**：
  - `access_token`：短期访问令牌。
  - `refresh_token`：刷新令牌。
  - `username`：用户名。
  - `account_id`：所属账本编号。
  - `expires_in`：访问令牌过期秒数。
- **典型错误**：
  - 403：系统已初始化，无法重复注册。
  - 429：登录尝试次数过多。

**章节来源**
- [backend/routers/auth.py:1-200](file://backend/routers/auth.py#L1-L200)

#### 登录
- **用途**：使用用户名和密码获取访问令牌。
- **路径**：`POST /api/auth/login`
- **权限**：无登录态时可调用。
- **请求体**：用户名和密码。
- **响应结构**：同注册用户。
- **典型错误**：
  - 401：用户名或密码错误。
  - 429：登录尝试次数过多。

**章节来源**
- [backend/routers/auth.py:1-200](file://backend/routers/auth.py#L1-L200)

#### 自动登录
- **用途**：首次初始化专用接口，自动创建默认账本和管理员账户。
- **路径**：`POST /api/auth/auto-login`
- **权限**：仅在系统无用户时可用。
- **请求体**：无。
- **响应结构**：同注册用户。
- **典型错误**：
  - 403：auto-login 仅限首次初始化使用。

**章节来源**
- [backend/routers/auth.py:1-200](file://backend/routers/auth.py#L1-L200)

### 引导初始化接口

#### 引导初始化
- **用途**：创建默认公司账本、纳税人初始历史、凭证账簿标识，并创建默认管理员账户。
- **路径**：`POST /init`
- **权限**：建议在系统尚未初始化时使用；若已有账本则返回“已存在”。
- **请求体**：无。
- **响应结构**：
  - `status`：`ok` 或 `already`。
  - `account_id`：账本编号。
- **典型错误**：无显式业务错误；重复初始化会返回已存在状态。

**章节来源**
- [backend/routers/bootstrap.py:1-38](file://backend/routers/bootstrap.py#L1-L38)

### 备份与恢复接口

#### 热备份
- **用途**：在线备份 SQLite 数据库、上传图片和 PDF，并压缩为 zip。
- **路径**：`POST /hot`
- **权限**：建议由管理员调用；需具备文件系统写入权限。
- **请求体**：无。
- **响应结构**：
  - `status`：`ok`。
  - `backup_file`：生成的 zip 文件名。
  - `size_kb`：文件大小。
  - `message`：备份摘要信息。
- **典型错误**：
  - 内部错误：备份完整性检查失败或异常。
- **行为特点**：
  - 使用 SQLite backup API 保证在线一致性。
  - 保留最近若干份备份，超出数量时清理旧文件。

**章节来源**
- [backend/routers/backup.py:1-124](file://backend/routers/backup.py#L1-L124)

#### 列出备份
- **用途**：查看已生成的备份文件列表。
- **路径**：`GET /list`
- **权限**：建议管理员使用。
- **请求参数**：无。
- **响应结构**：数组，每项包含文件名、大小、创建时间。

**章节来源**
- [backend/routers/backup.py:1-124](file://backend/routers/backup.py#L1-L124)

#### 下载备份
- **用途**：下载指定备份 zip 文件。
- **路径**：`GET /download/{filename}`
- **权限**：建议管理员使用。
- **路径参数**：`filename`。
- **响应**：zip 文件流。
- **典型错误**：
  - 文件不存在。
  - 非法路径：防路径穿越校验失败。

**章节来源**
- [backend/routers/backup.py:1-124](file://backend/routers/backup.py#L1-L124)

### 日志查询接口

#### 操作日志列表
- **用途**：按分页、实体类型、操作类型和时间范围查询操作日志。
- **路径**：`GET /logs`
- **权限**：需要已认证用户，并按账本隔离。
- **查询参数**：
  - 分页参数：跳过条目数和每页数量。
  - `entity_type`：实体类型过滤。
  - `operation`：操作类型过滤。
  - `date_range`：开始日期与结束日期。
  - `account_id`：当前账本。
- **响应结构**：
  - `total`：总记录数。
  - `items`：日志项数组，包含操作、实体类型、实体编号、详情、操作人和创建时间。

**章节来源**
- [backend/routers/logs.py:1-21](file://backend/routers/logs.py#L1-L21)

### 知识规则接口

知识规则是系统记账行为的依据之一。知识规则查询接口以只读方式暴露规则的覆盖矩阵、缺口信息和规则列表。

#### 覆盖率
- **用途**：查看规则在某一时点或某账本的覆盖情况。
- **路径**：`GET /knowledge/rules/coverage`
- **查询参数**：
  - `as_of`：决定使用的规则版本。
  - `account_id`：账本过滤。
- **响应结构**：覆盖矩阵对象。

#### 缺口
- **用途**：查看显式缺口、待核实和缺失项，辅助管理员补全知识规则。
- **路径**：`GET /knowledge/rules/gaps`
- **查询参数**：同上。
- **响应结构**：缺口对象，包含缺口明细。

#### 查询规则
- **用途**：按 rule_id、领域、范围、状态、目标类型和目标键查询规则，或按规则文本搜索。
- **路径**：`GET /knowledge/rules`
- **查询参数**：rule_id、domain、scope、status、target_type、target_key、q、as_of、account_id、version。
- **响应结构**：规则列表。

#### 查询单个规则
- **用途**：根据 rule_id 解析规则版本；若目标期末无生效版本，则返回显式缺口。
- **路径**：`GET /knowledge/rules/{rule_id}`
- **路径参数**：rule_id。
- **查询参数**：as_of、account_id、version。
- **响应结构**：规则对象或缺口对象。

**知识规则如何影响记账行为**
- 知识规则描述业务事实到会计科目、税种、税率和报告字段的映射。
- 当业务单据生成记账分录时，引擎会参考知识规则确定目标字段、科目和税额计算方式。
- 如果规则缺失或不匹配，系统可能返回缺口或待核实项，从而提醒管理员补充规则或人工干预。

**章节来源**
- [backend/routers/knowledge_rules.py:1-53](file://backend/routers/knowledge_rules.py#L1-L53)

### 二次确认相关说明
二次确认不是单一接口，而是贯穿危险写操作的安全机制。其典型流程如下：

```mermaid
flowchart TD
    Start["发起危险写操作"] --> CheckConfirm["检查是否需要二次确认"]
    CheckConfirm --> Need{"需要二次确认？"}
    Need -->|否| Execute["直接执行业务逻辑"]
    Need -->|是| CreateToken["创建确认令牌"]
    CreateToken --> ReturnToken["返回确认令牌给调用方"]
    ReturnToken --> UserConfirm["用户再次确认"]
    UserConfirm --> SubmitConfirm["提交令牌完成最终写操作"]
    SubmitConfirm --> ValidateToken["校验令牌有效性"]
    ValidateToken --> ExecFinal["执行最终写操作"]
    ExecFinal --> End["完成"]
    Execute --> End
```

**图表来源**
- [backend/main.py:1-200](file://backend/main.py#L1-L200)

**章节来源**
- [backend/main.py:1-200](file://backend/main.py#L1-L200)

### 系统检查接口

#### 系统检查
- **用途**：执行系统级检查，例如数据完整性、配置状态、依赖资源可用性。
- **路径**：由 `backend/routers/check.py` 暴露的具体端点（通常为 GET 或 POST）。
- **权限**：建议管理员使用。
- **请求参数**：取决于具体检查项，可能包含检查范围、严格模式、输出格式等。
- **响应结构**：检查结果对象，包含通过项、警告项、失败项和建议修复措施。
- **典型错误**：
  - 权限不足。
  - 检查过程中抛出业务错误或内部错误。

**章节来源**
- [backend/routers/check.py](file://backend/routers/check.py)

### 账务检查接口

#### 账务检查
- **用途**：检查总账、明细账、科目余额、试算平衡等账务一致性。
- **路径**：由 `backend/routers/accounting_check.py` 暴露的端点。
- **权限**：建议管理员使用。
- **请求参数**：可能包含期间、账本、检查范围。
- **响应结构**：
  - 各科目借贷是否平衡。
  - 是否存在异常余额。
  - 差异明细与建议修复步骤。
- **典型错误**：
  - 期间无效。
  - 数据不一致导致检查失败。

**章节来源**
- [backend/routers/accounting_check.py](file://backend/routers/accounting_check.py)

### 税务检查接口

#### 税务检查
- **用途**：检查增值税、附加税费等税务相关数据的一致性。
- **路径**：由 `backend/routers/tax_check.py` 暴露的端点。
- **权限**：建议管理员使用。
- **请求参数**：可能包含纳税主体、期间、申报口径。
- **响应结构**：
  - 进项销项税额核对结果。
  - 税率适用性检查。
  - 申报数据与业务单据差异。

**章节来源**
- [backend/routers/tax_check.py](file://backend/routers/tax_check.py)

### 待办任务接口

#### 待办任务
- **用途**：查询与业务相关的待办事项，例如未核销应收应付、未完成月结、缺失证据等。
- **路径**：由 `backend/routers/business_todos.py` 暴露的端点。
- **权限**：通常需要已认证用户，并按账本隔离。
- **请求参数**：可能包含任务类型、状态、日期范围、账本。
- **响应结构**：
  - 待办任务列表。
  - 每条任务包含类型、关联单据、原因和处理建议。

**章节来源**
- [backend/routers/business_todos.py](file://backend/routers/business_todos.py)

### 导出接口

#### 导出 Excel 或 PDF
- **用途**：将报表、检查报告、日志摘要等数据导出为 Excel 或 PDF。
- **路径**：由 `backend/routers/export.py` 暴露的导出端点。
- **权限**：通常需要已认证用户，部分导出可能需要管理员权限。
- **请求参数**：
  - 导出类型：Excel 或 PDF。
  - 报表名称或检查类型。
  - 筛选条件：期间、账本、实体类型等。
- **响应**：
  - Excel：`application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`。
  - PDF：`application/pdf`。
- **典型错误**：
  - 缺少筛选条件。
  - 数据为空。
  - 导出模板或渲染失败。

**章节来源**
- [backend/routers/export.py](file://backend/routers/export.py)

## 依赖与权限关系分析

### 权限模型
- 认证接口允许无登录态调用，但注册和自动登录受“系统是否已有用户”的限制。
- 管理校验类接口通常需要已认证用户；部分高危接口建议限制为管理员。
- 写权限中间件为写请求设置内部写权限标记。
- 只读中间件阻止直接修改或删除关键历史数据。
- 二次确认中间件对危险写操作增加额外确认步骤。

```mermaid
classDiagram
    class 认证接口 {
        +判断是否存在用户()
        +注册用户()
        +登录()
        +自动登录()
    }
    class 写权限中间件 {
        +标记写请求()
    }
    class 只读中间件 {
        +阻止直接修改删除()
        +提示替代操作()
    }
    class 二次确认中间件 {
        +创建确认令牌()
        +校验确认令牌()
    }
    class 管理校验路由 {
        +系统检查()
        +账务检查()
        +税务检查()
        +待办任务()
        +导出报表()
    }

    认证接口 --> 管理校验路由 : "提供身份上下文"
    写权限中间件 --> 管理校验路由 : "标记写请求"
    只读中间件 --> 管理校验路由 : "拦截危险写"
    二次确认中间件 --> 管理校验路由 : "增强写安全"
```

**图表来源**
- [backend/routers/auth.py](file://backend/routers/auth.py)
- [backend/middleware/write_permission.py:1-24](file://backend/middleware/write_permission.py#L1-L24)
- [backend/middleware/readonly_middleware.py:1-56](file://backend/middleware/readonly_middleware.py#L1-L56)
- [backend/main.py:1-200](file://backend/main.py#L1-L200)

### 数据流与校验链路
```mermaid
flowchart TD
    Request["客户端请求"] --> Auth["认证与令牌校验"]
    Auth --> Perm["写权限与只读检查"]
    Perm --> Confirm["二次确认检查"]
    Confirm --> Router["路由与参数校验"]
    Router --> Service["业务服务与知识库"]
    Service --> DB["数据库"]
    Service --> File["文件系统：备份、PDF、Excel"]
    DB --> Response["JSON 响应"]
    File --> Response
```

**图表来源**
- [backend/main.py:1-200](file://backend/main.py#L1-L200)
- [backend/routers/backup.py:1-124](file://backend/routers/backup.py#L1-L124)
- [backend/routers/export.py](file://backend/routers/export.py)

**章节来源**
- [backend/main.py:1-200](file://backend/main.py#L1-L200)
- [backend/routers/auth.py:1-200](file://backend/routers/auth.py#L1-L200)
- [backend/middleware/write_permission.py:1-24](file://backend/middleware/write_permission.py#L1-L24)
- [backend/middleware/readonly_middleware.py:1-56](file://backend/middleware/readonly_middleware.py#L1-L56)

## 性能与一致性注意事项
- 认证接口包含登录频率限制，避免暴力破解，但限制为进程内状态，重启后清零。
- 备份接口使用 SQLite backup API，可在线执行，但仍应避免频繁大库备份。
- 只读中间件通过正则匹配路径，拦截代价较低。
- 知识规则查询为只读操作，适合高频读取；规则更新应谨慎控制版本和生效时间。
- 导出接口可能生成较大文件，建议配合分页筛选和后台任务使用。

[本节为通用性能指导，不直接分析具体文件]

## 故障排查指南

### 常见问题与定位思路
- 无法注册用户：检查是否已有用户，或使用引导初始化接口。
- 自动登录失败：确认系统尚无用户，且环境变量配置正确。
- 写操作被拒绝：检查是否命中只读中间件，改用红冲、取消、处置等替代流程。
- 二次确认失败：确认确认令牌是否过期或未提交。
- 备份失败：检查磁盘空间、SQLite 完整性、上传目录和 PDF 目录权限。
- 导出为空：检查筛选条件是否正确，数据是否已生成。
- 知识规则缺口：根据缺口接口返回的 missing 或待核实项补充规则。

**章节来源**
- [backend/routers/auth.py:1-200](file://backend/routers/auth.py#L1-L200)
- [backend/routers/bootstrap.py:1-38](file://backend/routers/bootstrap.py#L1-L38)
- [backend/middleware/readonly_middleware.py:1-56](file://backend/middleware/readonly_middleware.py#L1-L56)
- [backend/routers/backup.py:1-124](file://backend/routers/backup.py#L1-L124)
- [backend/routers/knowledge_rules.py:1-53](file://backend/routers/knowledge_rules.py#L1-L53)

## 结论
本系统的管理与校验 API 围绕认证、初始化、备份、日志、知识规则、检查与导出展开，并通过写权限、只读保护和二次确认形成完整的安全边界。管理员可通过这些接口完成系统初始化、数据备份、账务与税务检查、知识规则治理和报表导出。生产环境中应严格限制写接口权限，合理配置二次确认，并结合备份策略保障数据安全。

[本节为总结性内容，不直接分析具体文件]

## 附录：管理员常用操作示例

### 初始化系统
1. 调用引导初始化接口创建默认账本和管理员账户。
2. 或通过认证自动登录接口完成首次初始化。
3. 使用返回的访问令牌登录其他功能。

**章节来源**
- [backend/routers/bootstrap.py:1-38](file://backend/routers/bootstrap.py#L1-L38)
- [backend/routers/auth.py:1-200](file://backend/routers/auth.py#L1-L200)

### 执行账务检查
1. 登录系统获取访问令牌。
2. 调用账务检查接口，传入期间和账本。
3. 查看结果中的借贷平衡情况和异常余额。
4. 根据建议修复差异，必要时导出检查报告。

**章节来源**
- [backend/routers/accounting_check.py](file://backend/routers/accounting_check.py)
- [backend/routers/export.py](file://backend/routers/export.py)

### 导出报表
1. 选择报表类型和筛选条件。
2. 调用导出接口，指定 Excel 或 PDF。
3. 接收文件流并保存到本地。

**章节来源**
- [backend/routers/export.py](file://backend/routers/export.py)

### 配置并查看知识规则
1. 通过知识规则列表接口查询现有规则。
2. 查看覆盖率与缺口，识别缺失或待核实项。
3. 根据缺口补充规则，使记账引擎能正确映射科目与税额。

**章节来源**
- [backend/routers/knowledge_rules.py:1-53](file://backend/routers/knowledge_rules.py#L1-L53)

### 备份数据
1. 调用热备份接口生成 zip 备份。
2. 使用列表接口查看备份。
3. 下载备份文件并离线保存。

**章节来源**
- [backend/routers/backup.py:1-124](file://backend/routers/backup.py#L1-L124)