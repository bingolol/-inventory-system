# API 客户端与服务层

<cite>
**本文引用的文件**   
- [frontend/src/api/index.js](file://frontend/src/api/index.js)
- [frontend/src/api/products.js](file://frontend/src/api/products.js)
- [frontend/src/api/invoices.js](file://frontend/src/api/invoices.js)
- [frontend/src/api/bankAccounts.js](file://frontend/src/api/bankAccounts.js)
- [frontend/src/api/common.js](file://frontend/src/api/common.js)
- [frontend/src/api/upload.js](file://frontend/src/api/upload.js)
- [frontend/src/api/export.js](file://frontend/src/api/export.js)
- [frontend/src/api/backup.js](file://frontend/src/api/backup.js)
- [frontend/src/utils/errorHandler.js](file://frontend/src/utils/errorHandler.js)
- [frontend/src/stores/account.js](file://frontend/src/stores/account.js)
- [frontend/src/stores/auth.js](file://frontend/src/stores/auth.js)
</cite>

## 目录
1. [简介](#简介)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [详细组件分析](#详细组件分析)
6. [依赖关系分析](#依赖关系分析)
7. [性能考虑](#性能考虑)
8. [故障排查指南](#故障排查指南)
9. [结论](#结论)
10. [附录：新增业务 API 与调用示例](#附录新增业务-api-与调用示例)

## 简介
本文件面向前端 API 客户端与服务层，系统性说明 `frontend/src/api` 下按领域组织的请求模块如何封装后端 REST 接口。重点包括：
- 统一 Axios 实例、请求拦截器、响应拦截器的设计
- 身份校验缓存、账本绑定、权限头注入
- 401 自动刷新 Token 与并发重试
- 结构化错误处理与动作分发
- 分页与筛选参数传递
- 表单提交、文件上传与 Blob 导出
- 新增业务 API 的标准做法与完整调用示例

## 项目结构
`frontend/src/api` 采用“领域 + 通用能力”的组织方式：
- 领域 API：products、invoices、bankAccounts、orders、payments、receipts、expenses、fixedAssets、intake、taxDeclaration、reportFill、reportVersions、businessFacts、businessTodos、knowledge、historicalTaxEvidence、personal、partners、accountingGuide、instanceConnection、finance、bankTransactions、bankReconcile 等
- 通用能力：common（枚举、日志、对账）、upload（图片上传）、export（文件导出）、backup（备份）
- 基础设施：index（Axios 实例、拦截器、身份缓存、URL 解析）

```mermaid
graph TB
  UI["页面与组件"] --> DomainAPI["领域 API<br/>products / invoices / bankAccounts / ..."]
  DomainAPI --> CommonAPI["通用 API<br/>common / upload / export / backup"]
  CommonAPI --> Infra["API 基础设施<br/>axios 实例 / 拦截器 / 错误处理"]
  Infra --> StoreAccount["账户状态 store<br/>currentAccountId / instanceId"]
  Infra --> StoreAuth["认证状态 store<br/>accessToken / refreshToken"]
  Infra --> Backend["后端 REST API"]
```

**图表来源**
- [frontend/src/api/index.js:1-200](file://frontend/src/api/index.js#L1-L200)
- [frontend/src/api/products.js:1-15](file://frontend/src/api/products.js#L1-L15)
- [frontend/src/api/invoices.js:1-21](file://frontend/src/api/invoices.js#L1-L21)
- [frontend/src/api/bankAccounts.js:1-8](file://frontend/src/api/bankAccounts.js#L1-L8)
- [frontend/src/api/common.js:1-28](file://frontend/src/api/common.js#L1-L28)
- [frontend/src/api/upload.js:1-24](file://frontend/src/api/upload.js#L1-L24)
- [frontend/src/api/export.js:1-77](file://frontend/src/api/export.js#L1-L77)
- [frontend/src/api/backup.js:1-7](file://frontend/src/api/backup.js#L1-L7)
- [frontend/src/stores/account.js:1-35](file://frontend/src/stores/account.js#L1-L35)
- [frontend/src/stores/auth.js:1-126](file://frontend/src/stores/auth.js#L1-L126)

**章节来源**
- [frontend/src/api/index.js:1-200](file://frontend/src/api/index.js#L1-L200)
- [frontend/src/api/products.js:1-15](file://frontend/src/api/products.js#L1-L15)
- [frontend/src/api/invoices.js:1-21](file://frontend/src/api/invoices.js#L1-L21)
- [frontend/src/api/bankAccounts.js:1-8](file://frontend/src/api/bankAccounts.js#L1-L8)
- [frontend/src/api/common.js:1-28](file://frontend/src/api/common.js#L1-L28)

## 核心组件
- 统一请求封装：通过 axios.create 创建实例，设置 baseURL 与超时时间；对外暴露 baseURL、handleError、resolveImageUrl 以及内部测试辅助方法。
- 请求拦截器：
  - 加载并缓存服务身份（health → verifyConnection），注入 X-Instance-ID
  - 根据是否公开端点决定是否注入 Authorization、X-Account-ID、X-Operator
  - 切换实例或账本时取消本次请求并抛出结构化错误
- 响应拦截器：
  - 202 异步确认流程：返回 _pending_confirm 标记，触发弹窗轮询
  - responseType 为 blob 时直接透传原始响应
  - 其他响应解包 res.data
  - 401 自动刷新 token 的集中处理，支持并发等待刷新完成
- 错误处理：统一解析后端结构化 error，并根据 action 分发给 UI 提示、重试、用户确认、选择等操作。

**章节来源**
- [frontend/src/api/index.js:1-200](file://frontend/src/api/index.js#L1-L200)
- [frontend/src/utils/errorHandler.js:1-152](file://frontend/src/utils/errorHandler.js#L1-L152)

## 架构总览
```mermaid
sequenceDiagram
  participant Page as "页面"
  participant Api as "领域 API"
  participant Axios as "Axios 实例"
  participant ReqInt as "请求拦截器"
  participant RespInt as "响应拦截器"
  participant Err as "错误处理器"
  participant Svc as "后端服务"

  Page->>Api: 调用 getProducts(params)
  Api->>Axios: GET /products?params=...
  Axios->>ReqInt: 组装 headers、身份、账本
  ReqInt->>Svc: 发起 HTTP 请求
  Svc-->>RespInt: 返回响应
  RespInt->>RespInt: 解包 data / 处理 202
  RespInt-->>Api: 返回数据
  Api-->>Page: Promise 结果

  Note over RespInt,Err: 若出现后端结构化错误，Err 根据 action 展示提示或触发重试
```

**图表来源**
- [frontend/src/api/products.js:1-15](file://frontend/src/api/products.js#L1-L15)
- [frontend/src/api/index.js:1-200](file://frontend/src/api/index.js#L1-L200)
- [frontend/src/utils/errorHandler.js:1-152](file://frontend/src/utils/errorHandler.js#L1-L152)

## 详细组件分析

### 统一 API 基础设施（index.js）
- 实例配置：baseURL 由环境变量 VITE_API_BASE_URL 决定；默认 /api；超时 10000ms。
- 身份预检缓存：
  - IDENTITY_TTL_MS = 3000ms 内复用上一次 health 结果
  - 并发请求共享 inflight 任务，避免重复 health 往返
  - 命中 INSTANCE_MISMATCH 时主动失效缓存，下次强校验
- 请求头注入：
  - X-Instance-ID：绑定当前实例
  - X-Account-ID：绑定当前账本
  - X-Operator：非 GET/HEAD 写操作注入 user
  - Authorization：Bearer token（从 localStorage 读取）
- 公共端点白名单：GET /accounts、POST /accounts、GET /health 及 /auth/* 不强制要求账本与鉴权头。
- 401 刷新机制：
  - 去重：仅对非认证相关路径进行刷新
  - 并发：_isRefreshing 标志与 pendingRequests 队列
  - 失败：清空会话并重定向登录页
- 响应转换：
  - 202 异步确认：包装返回体，触发 window.__confirmDialogPoll
  - blob 响应：直接返回原始响应对象
  - 普通响应：返回 res.data

```mermaid
flowchart TD
  Start(["进入请求拦截器"]) --> LoadIdentity["加载并缓存服务身份"]
  LoadIdentity --> CheckInstance{"请求绑定的实例是否变化？"}
  CheckInstance -->|是| Cancel["抛错取消本次请求"]
  CheckInstance -->|否| InjectHeaders["注入实例/账本/操作者/鉴权头"]
  InjectHeaders --> PublicCheck{"是否公共端点？"}
  PublicCheck -->|是| SkipAuth["跳过鉴权头"]
  PublicCheck -->|否| AccountCheck{"是否存在有效账本ID？"}
  AccountCheck -->|否| NoAccount["抛 ACCOUNT_NOT_FOUND 或 NO_ACCOUNT"]
  AccountCheck -->|是| DoneReq["继续发送请求"]
  Cancel --> End(["结束"])
  SkipAuth --> DoneReq
  NoAccount --> End
  DoneReq --> End
```

**图表来源**
- [frontend/src/api/index.js:1-200](file://frontend/src/api/index.js#L1-L200)

**章节来源**
- [frontend/src/api/index.js:1-200](file://frontend/src/api/index.js#L1-L200)
- [frontend/src/stores/account.js:1-35](file://frontend/src/stores/account.js#L1-L35)
- [frontend/src/stores/auth.js:1-126](file://frontend/src/stores/auth.js#L1-L126)

### 领域 API：商品与库存（products.js）
- 商品 CRUD：getProducts、createProduct、updateProduct、deleteProduct
- 分类查询：getCategories
- 库存查询与调整：getInventory、getAlerts、adjustInventory
- 分页与筛选：getProducts、getInventory 通过 params 传入后端分页与筛选条件

调用示例（描述性）：
- 获取商品列表：调用 getProducts({ page: 1, size: 20, keyword: '...' })，返回后端分页数据。
- 创建商品：调用 createProduct({ name, category, price, ... })，成功后页面刷新列表。
- 调整库存：调用 adjustInventory(productId, { quantity, reason })，用于盘点或出入库调整。

**章节来源**
- [frontend/src/api/products.js:1-15](file://frontend/src/api/products.js#L1-L15)

### 领域 API：发票与税务（invoices.js）
- 发票 CRUD：getInvoices、getInvoice、createInvoice、updateInvoice
- 发票业务：certifyInvoice、reverseInvoice、quickCreateInvoice
- 金额推导：deriveAmounts(lines)，金额计算逻辑在后端唯一真相源实现
- 税务报表：getTaxReport、getIncomeTaxReport、getTaxReportMonthly、taxCheck
- 分页与筛选：getInvoices、taxCheck 通过 params 传入年份、季度、月份等筛选条件

调用示例（描述性）：
- 获取发票列表：getInvoices({ year, quarter, status, keyword })
- 抵扣认证：certifyInvoice(invoiceId)
- 冲红作废：reverseInvoice(invoiceId, reason)
- 快速开票：quickCreateInvoice({ lines, customer, taxType })
- 税额校验：taxCheck({ year, quarter })

**章节来源**
- [frontend/src/api/invoices.js:1-21](file://frontend/src/api/invoices.js#L1-L21)

### 领域 API：银行账户（bankAccounts.js）
- 银行账号 CRUD：getBankAccounts、createBankAccount、updateBankAccount、deleteBankAccount
- 典型用途：维护企业银行账户信息，供收付款、对账使用

调用示例（描述性）：
- 获取银行账号：getBankAccounts()
- 新建银行账号：createBankAccount({ name, bankCode, accountNo, branch })
- 更新银行账号：updateBankAccount(id, { bankName, accountNo })
- 删除银行账号：deleteBankAccount(id)

**章节来源**
- [frontend/src/api/bankAccounts.js:1-8](file://frontend/src/api/bankAccounts.js#L1-L8)

### 通用 API：枚举、日志、对账、上传、导出、备份（common.js、upload.js、export.js、backup.js）
- common.js：聚合枚举、日志、对账接口，并重新导出 accounts、export、upload、backup 子模块
- upload.js：
  - uploadImage(formData, businessType='expense', recordId=0)
  - replaceImage(formData, businessType, recordId, oldImageUrl)
  - deleteImage(imageUrl)
  - Content-Type 设为 multipart/form-data，超时 30000ms
- export.js：
  - getExportUrl(type, format, params)：生成可直接下载的 URL
  - exportFile(type, format, params)：Blob 下载，自动解析 content-disposition 文件名
  - exportProductsBatch(productIds, format)：批量商品导出
  - previewCWBBXQYKJZZ、exportCWBBXQYKJZZ：财务报表导出，包含 Blob 错误转 JSON 兼容处理
- backup.js：hotBackup、listBackups、getBackupDownloadUrl

调用示例（描述性）：
- 上传图片：构建 FormData，append 业务类型与记录 ID，调用 uploadImage
- 导出 Excel：调用 exportFile('products', 'excel', { status: 'active' })
- 备份：调用 hotBackup() 后 listBackups()，再 getBackupDownloadUrl(filename) 下载

**章节来源**
- [frontend/src/api/common.js:1-28](file://frontend/src/api/common.js#L1-L28)
- [frontend/src/api/upload.js:1-24](file://frontend/src/api/upload.js#L1-L24)
- [frontend/src/api/export.js:1-77](file://frontend/src/api/export.js#L1-L77)
- [frontend/src/api/backup.js:1-7](file://frontend/src/api/backup.js#L1-L7)

### 错误处理模型（errorHandler.js）
- parseError：
  - 优先解析新格式 error.response.data.error（code、message、action、action_data、data、ai_instruction）
  - 兼容旧格式 detail
  - 网络异常映射为 NETWORK_ERROR，action=retry
- handleError：
  - 支持 defaultMsg、onRetry、onConfirm、onSelect、feedback 控制
  - action 分发：none、retry、user_confirm、user_input、user_select、login、contact_admin
- 常见场景：
  - 网络连接失败：提示并建议重试
  - 需要用户确认：弹出确认框，执行回调
  - 需要用户输入：高亮表单字段并滚动定位
  - 登录过期：跳转登录页

**章节来源**
- [frontend/src/utils/errorHandler.js:1-152](file://frontend/src/utils/errorHandler.js#L1-L152)

## 依赖关系分析
```mermaid
graph LR
  Index["api/index.js"] --> AccountsStore["stores/account.js"]
  Index --> AuthStore["stores/auth.js"]
  Index --> ErrorHandler["utils/errorHandler.js"]
  Products["api/products.js"] --> Index
  Invoices["api/invoices.js"] --> Index
  BankAccounts["api/bankAccounts.js"] --> Index
  Common["api/common.js"] --> Index
  Upload["api/upload.js"] --> Index
  Export["api/export.js"] --> Index
  Backup["api/backup.js"] --> Index
```

**图表来源**
- [frontend/src/api/index.js:1-200](file://frontend/src/api/index.js#L1-L200)
- [frontend/src/api/products.js:1-15](file://frontend/src/api/products.js#L1-L15)
- [frontend/src/api/invoices.js:1-21](file://frontend/src/api/invoices.js#L1-L21)
- [frontend/src/api/bankAccounts.js:1-8](file://frontend/src/api/bankAccounts.js#L1-L8)
- [frontend/src/api/common.js:1-28](file://frontend/src/api/common.js#L1-L28)
- [frontend/src/api/upload.js:1-24](file://frontend/src/api/upload.js#L1-L24)
- [frontend/src/api/export.js:1-77](file://frontend/src/api/export.js#L1-L77)
- [frontend/src/api/backup.js:1-7](file://frontend/src/api/backup.js#L1-L7)
- [frontend/src/stores/account.js:1-35](file://frontend/src/stores/account.js#L1-L35)
- [frontend/src/stores/auth.js:1-126](file://frontend/src/stores/auth.js#L1-L126)

**章节来源**
- [frontend/src/api/index.js:1-200](file://frontend/src/api/index.js#L1-L200)

## 性能考虑
- 身份预检缓存：IDENTITY_TTL_MS=3000ms 将每次请求的 health 往返收敛为一次，减少首次与短周期内的额外往返；并发请求共享 inflight 避免重复请求。
- 公共端点优化：对 /auth/* 与 /accounts、/health 等白名单路径跳过鉴权头注入，降低无效开销。
- 响应解包：普通响应直接返回 res.data，减少调用方解包成本。
- 文件导出：使用 Blob + URL.createObjectURL，避免内存中多次复制；content-disposition 自动解析文件名。
- 上传超时：文件上传独立设置 30000ms 超时，避免大文件阻塞默认 10000ms。
- 建议优化：
  - 对高频只读列表接口启用前端缓存策略（如基于 key 的本地缓存 + TTL）
  - 对分页列表增加服务端排序与字段裁剪，减少 payload 体积
  - 对导出任务采用长轮询或 WebSocket 通知，避免频繁轮询
  - 对图片上传增加进度条与断点续传（视后端能力）

[本节为通用性能指导，不直接分析具体文件]

## 故障排查指南
- 401 未授权：
  - 现象：刷新 Token 失败或刷新期间并发请求失败
  - 排查：检查 localStorage 中 refresh_token 与 access_token 是否有效；确认 /auth/refresh 是否可访问；观察是否被重定向到 /login
  - 行为：刷新期间挂起待办请求，刷新成功则补发；失败则清理会话并跳转登录页
- INSTANCE_MISMATCH：
  - 现象：后端检测到实例变更，返回该错误码
  - 行为：立即失效身份缓存，下一次请求重新强校验 health
- ACCOUNT_NOT_FOUND：
  - 现象：当前账本不存在
  - 行为：失效身份缓存，清空 currentAccountId，重置账户状态
- 网络连接失败：
  - 现象：无 response，errorHandler 解析为 NETWORK_ERROR
  - 行为：提示网络异常，action=retry，可由调用方提供 onRetry 重试
- 202 异步确认：
  - 现象：响应携带 confirm_token 且 _pending_confirm 为 true
  - 行为：触发 window.__confirmDialogPoll，前端需实现轮询以获取最终结果
- 导出报错但返回 Blob：
  - 现象：导出接口返回 Blob，但实际是 JSON 错误
  - 行为：exportCWBBXQYKJZZ 已尝试将 Blob 解析为 JSON，以便统一错误处理器提示

**章节来源**
- [frontend/src/api/index.js:1-200](file://frontend/src/api/index.js#L1-L200)
- [frontend/src/utils/errorHandler.js:1-152](file://frontend/src/utils/errorHandler.js#L1-L152)
- [frontend/src/api/export.js:1-77](file://frontend/src/api/export.js#L1-L77)

## 结论
该 API 客户端通过统一的 Axios 实例与拦截器实现了身份校验、账本绑定、鉴权头注入、401 自动刷新与并发重试；通过 errorHandler 实现了结构化错误处理与动作分发；领域 API 聚焦于资源 CRUD 与业务接口，通用 API 覆盖枚举、日志、对账、上传、导出、备份等横切能力。整体架构清晰、职责分明，便于扩展与维护。

[本节为总结性内容，不直接分析具体文件]

## 附录：新增业务 API 与调用示例

### 新增业务 API 步骤
1. 在对应领域文件中新增函数，例如 products.js：
   - 命名规范：动词 + 资源名（如 getProductById、batchUpdateProducts）
   - 使用 api.get/post/put/delete，并传入 params 或 data
2. 如需分页与筛选：
   - 在函数签名中接受 params 对象，并在调用处传入 page、size、keyword、status 等
3. 如需表单提交：
   - 使用 FormData，并明确 append 必要字段
4. 如需文件上传：
   - 使用 upload.js 提供的 uploadImage/replaceImage，或直接在领域 API 中使用 api.post 并设置 headers['Content-Type'] = 'multipart/form-data'
5. 如需导出：
   - 使用 export.js 的 exportFile/getExportUrl/exportProductsBatch

### 调用后端接口的完整示例（描述性）
- 获取商品列表（含分页与筛选）：
  - 调用 getProducts({ page: 1, size: 20, keyword: '手机', category: '电子' })
  - 成功：页面渲染表格数据
  - 失败：errorHandler 根据 action 提示或重试
- 创建发票（带明细行）：
  - 调用 createInvoice({ customer, lines: [{ product, qty, unitPrice }] })
  - 成功后刷新发票列表
- 上传图片：
  - 构造 FormData，append file、business_type、record_id
  - 调用 uploadImage(formData, 'invoice', invoiceId)
  - 成功后显示缩略图
- 导出商品：
  - 调用 exportFile('products', 'excel', { status: 'active' })
  - 浏览器自动下载 .xlsx 文件

### 错误码映射与处理建议
- NETWORK_ERROR：网络不可达，提示重试
- ACCOUNT_CHANGED：账本在核对连接期间切换，取消本次请求
- NO_ACCOUNT：未选择账本，提示先选择账本
- ACCOUNT_NOT_FOUND：账本不存在，清空账本状态并提示
- INSTANCE_MISMATCH：实例不匹配，失效身份缓存并重新校验
- 401：自动刷新 Token，刷新失败则登出并跳转登录页

**章节来源**
- [frontend/src/api/products.js:1-15](file://frontend/src/api/products.js#L1-L15)
- [frontend/src/api/invoices.js:1-21](file://frontend/src/api/invoices.js#L1-L21)
- [frontend/src/api/upload.js:1-24](file://frontend/src/api/upload.js#L1-L24)
- [frontend/src/api/export.js:1-77](file://frontend/src/api/export.js#L1-L77)
- [frontend/src/api/index.js:1-200](file://frontend/src/api/index.js#L1-L200)
- [frontend/src/utils/errorHandler.js:1-152](file://frontend/src/utils/errorHandler.js#L1-L152)