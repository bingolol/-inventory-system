# 库存、供应链与销售 API

<cite>
**本文引用的文件**   
- [backend/main.py](file://backend/backend/main.py)
- [backend/routers/products.py](file://backend/routers/products.py)
- [backend/routers/intakes.py](file://backend/routers/intakes.py)
- [backend/routers/purchases.py](file://backend/routers/purchases.py)
- [backend/routers/sales.py](file://backend/routers/sales.py)
- [backend/routers/inventory.py](file://backend/routers/inventory.py)
- [backend/routers/suppliers.py](file://backend/routers/suppliers.py)
- [backend/routers/customers.py](file://backend/routers/customers.py)
- [backend/routers/receipts.py](file://backend/routers/receipts.py)
- [backend/routers/payments.py](file://backend/routers/payments.py)
- [backend/routers/invoices.py](file://backend/routers/invoices.py)
- [backend/routers/confirm.py](file://backend/routers/confirm.py)
- [backend/engine_inventory.py](file://backend/backend/engine_inventory.py)
- [backend/engine_receivable.py](file://backend/backend/engine_receivable.py)
- [backend/engine_journal.py](file://backend/backend/engine_journal.py)
- [backend/engine_tax.py](file://backend/backend/engine_tax.py)
- [backend/errors.py](file://backend/backend/errors.py)
</cite>

## 目录
1. [引言](#引言)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [接口规范](#接口规范)
6. [典型业务流程序列](#典型业务流程序列)
7. [依赖与集成分析](#依赖与集成分析)
8. [性能与并发控制](#性能与并发控制)
9. [故障排查指南](#故障排查指南)
10. [结论](#结论)

## 引言
本文面向库存、供应链与销售相关 API，覆盖商品管理、资料收件（入库）、采购订单、供应商、销售订单、客户、收款、付款、发票等接口的 HTTP 方法、URL 路径、请求体结构、响应字段、状态码和错误语义。同时说明这些接口如何驱动库存变动、应付应收、价税分离与会计凭证生成，并给出从采购下单到入库入账、从销售出库到开票收款的调用序列及 curl 示例。文档还解释写操作的二次确认、幂等性、并发控制以及与财务、税务、银行对账等模块的集成点。

## 项目结构
后端采用 FastAPI 应用，路由通过 `include_router` 挂载到 `/api/*` 前缀下。库存、供应链与销售相关的路由集中在独立文件中：

- 商品：`/api/products`
- 资料收件（入库）：`/api/intakes`
- 采购订单：`/api/purchases`
- 销售订单：`/api/sales`
- 库存调整与预警：`/api/inventory`
- 供应商：`/api/suppliers`
- 客户：`/api/customers`
- 收款：`/api/receipts`
- 付款：`/api/payments`
- 发票：`/api/invoices`
- 二次确认：`/api/confirm`

```mermaid
graph TB
    Client["客户端"] --> Main["FastAPI 应用<br/>backend/main.py"]
    Main --> Products["商品路由<br/>routers/products.py"]
    Main --> Intakes["资料收件路由<br/>routers/intakes.py"]
    Main --> Purchases["采购路由<br/>routers/purchases.py"]
    Main --> Sales["销售路由<br/>routers/sales.py"]
    Main --> Inventory["库存路由<br/>routers/inventory.py"]
    Main --> Suppliers["供应商路由<br/>routers/suppliers.py"]
    Main --> Customers["客户路由<br/>routers/customers.py"]
    Main --> Receipts["收款路由<br/>routers/receipts.py"]
    Main --> Payments["付款路由<br/>routers/payments.py"]
    Main --> Invoices["发票路由<br/>routers/invoices.py"]
    Main --> Confirm["二次确认路由<br/>routers/confirm.py"]
```

**图示来源**
- [backend/main.py:380-431](file://backend/backend/main.py#L380-L431)

**章节来源**
- [backend/main.py:380-431](file://backend/backend/main.py#L380-L431)

## 核心组件
- 路由层：定义 HTTP 方法与 URL，接收参数，返回响应模型。
- Schema 层：定义请求体与响应的 Pydantic 模型。
- 领域引擎：库存引擎、应收引擎、记账引擎、税务引擎负责业务计算与账务处理。
- 命令与服务：封装复杂流程，如资料收件执行、订单取消/退货、开票校验与红冲等。
- 中间件与约束：权限、实例绑定、只读模式、写操作二次确认。

**章节来源**
- [backend/main.py:380-431](file://backend/backend/main.py#L380-L431)

## 架构总览
以下图展示从前端到领域引擎的数据流，以及库存、应收、应付、价税与凭证的联动关系。

```mermaid
sequenceDiagram
    participant C as "客户端"
    participant R as "路由层"
    participant S as "服务/命令层"
    participant I as "库存引擎"
    participant AR as "应收引擎"
    participant AJ as "记账引擎"
    participant TX as "税务引擎"

    C->>R: 提交业务请求
    R->>S: 校验参数、权限与业务规则
    S->>I: 计算库存数量变动
    S->>AR: 计算应收/应付余额
    S->>TX: 计算增值税及其他税费
    S->>AJ: 生成会计分录
    AJ-->>C: 返回结果或确认令牌
    C->>R: 二次确认提交
    R->>S: 最终落库并提交事务
```

**图示来源**
- [backend/routers/intakes.py:276-277](file://backend/routers/intakes.py#L276-L277)
- [backend/routers/confirm.py:58-59](file://backend/routers/confirm.py#L58-L59)
- [backend/engine_inventory.py:1-50](file://backend/backend/engine_inventory.py#L1-L50)
- [backend/engine_receivable.py:1-50](file://backend/backend/engine_receivable.py#L1-L50)
- [backend/engine_journal.py:1-50](file://backend/backend/engine_journal.py#L1-L50)
- [backend/engine_tax.py:1-50](file://backend/backend/engine_tax.py#L1-L50)

## 接口规范

### 通用约定
- 基础路径：所有业务接口以 `/api` 为前缀。
- 认证与租户：多数接口通过依赖注入获取当前账号 ID 与操作人。
- 分页与筛选：列表接口通常支持分页对象与关键词、日期范围、状态等筛选。
- 响应格式：成功时返回数据对象或列表；失败时返回标准错误信息。
- 状态码：
  - 200：查询成功。
  - 201：创建成功。
  - 204：删除成功。
  - 400：请求参数或业务校验失败。
  - 401：未认证或无权限。
  - 404：资源不存在。
  - 409：冲突，如重复提交、库存不足、状态不允许操作。
  - 500：服务器内部错误。

**章节来源**
- [backend/main.py:380-431](file://backend/backend/main.py#L380-L431)

### 商品管理
- 列出商品
  - 方法：GET
  - 路径：`/api/products`
  - 查询参数：分页、搜索关键字、SKU、分类、账号 ID
  - 响应：商品列表
- 创建商品
  - 方法：POST
  - 路径：`/api/products`
  - 请求体：商品创建 schema
  - 响应：新建商品
- 查看商品
  - 方法：GET
  - 路径：`/api/products/{product_id}`
  - 响应：商品详情
- 更新商品
  - 方法：PUT
  - 路径：`/api/products/{product_id}`
  - 请求体：商品更新 schema
  - 响应：更新后的商品
- 删除商品
  - 方法：DELETE
  - 路径：`/api/products/{product_id}`
  - 响应：空内容
- 分类列表
  - 方法：GET
  - 路径：`/api/products/categories/list`
  - 响应：分类列表

**章节来源**
- [backend/routers/products.py:17-134](file://backend/routers/products.py#L17-L134)

### 供应商管理
- 列出供应商
  - 方法：GET
  - 路径：`/api/suppliers`
  - 查询参数：分页、搜索、账号 ID
  - 响应：供应商列表
- 创建供应商
  - 方法：POST
  - 路径：`/api/suppliers`
  - 请求体：供应商创建 schema
  - 响应：新建供应商
- 查看供应商
  - 方法：GET
  - 路径：`/api/suppliers/{supplier_id}`
  - 响应：供应商详情
- 更新供应商
  - 方法：PUT
  - 路径：`/api/suppliers/{supplier_id}`
  - 请求体：供应商更新 schema
  - 响应：更新后的供应商
- 删除供应商
  - 方法：DELETE
  - 路径：`/api/suppliers/{supplier_id}`
  - 响应：空内容

**章节来源**
- [backend/routers/suppliers.py:16-88](file://backend/routers/suppliers.py#L16-L88)

### 客户管理
- 列出客户
  - 方法：GET
  - 路径：`/api/customers`
  - 查询参数：分页、搜索、账号 ID
  - 响应：客户列表
- 创建客户
  - 方法：POST
  - 路径：`/api/customers`
  - 请求体：客户创建 schema
  - 响应：新建客户
- 查看客户
  - 方法：GET
  - 路径：`/api/customers/{customer_id}`
  - 响应：客户详情
- 更新客户
  - 方法：PUT
  - 路径：`/api/customers/{customer_id}`
  - 请求体：客户更新 schema
  - 响应：更新后的客户
- 删除客户
  - 方法：DELETE
  - 路径：`/api/customers/{customer_id}`
  - 响应：空内容

**章节来源**
- [backend/routers/customers.py:16-83](file://backend/routers/customers.py#L16-L83)

### 资料收件（入库）
资料收件是入库的核心入口，支持上传、解析、业务事实编辑、预览与执行，最终触发库存与账务。

- 上传资料
  - 方法：POST
  - 路径：`/api/intakes/upload`
  - 请求体：多部分表单（含附件）
  - 响应：资料收件记录
- 列出资料
  - 方法：GET
  - 路径：`/api/intakes`
  - 查询参数：分页、账号 ID
  - 响应：资料收件列表
- 查看资料
  - 方法：GET
  - 路径：`/api/intakes/{intake_id}`
  - 响应：资料详情
- 更新资料
  - 方法：PATCH
  - 路径：`/api/intakes/{intake_id}`
  - 请求体：资料更新 schema
  - 响应：更新后的资料
- 更新备注
  - 方法：PATCH
  - 路径：`/api/intakes/{intake_id}/notes`
  - 请求体：备注更新 schema
  - 响应：更新后的资料
- 过账
  - 方法：POST
  - 路径：`/api/intakes/{intake_id}/post`
  - 响应：过账后的资料
- 提取数据
  - 方法：POST
  - 路径：`/api/intakes/{intake_id}/extract`
  - 响应：提取后的资料
- 删除资料
  - 方法：DELETE
  - 路径：`/api/intakes/{intake_id}`
  - 响应：空内容
- 下载附件
  - 方法：GET
  - 路径：`/api/intakes/{intake_id}/file`
  - 响应：文件流
- 查看业务事实
  - 方法：GET
  - 路径：`/api/intakes/{intake_id}/business`
  - 响应：业务事实
- 保存业务事实
  - 方法：PATCH
  - 路径：`/api/intakes/{intake_id}/business/facts`
  - 请求体：保存业务事实输入
  - 响应：业务事实
- 预览业务执行
  - 方法：POST
  - 路径：`/api/intakes/{intake_id}/business/preview`
  - 响应：预览的业务事实
- 执行业务
  - 方法：POST
  - 路径：`/api/intakes/{intake_id}/business/execute`
  - 请求体：执行业务输入
  - 响应：执行后的业务事实

**章节来源**
- [backend/routers/intakes.py:45-277](file://backend/routers/intakes.py#L45-L277)

### 采购订单
采购订单用于记录向供应商购买商品的业务，支持创建、更新、取消、挂起确认、退货与删除。

- 列出采购订单
  - 方法：GET
  - 路径：`/api/purchases`
  - 查询参数：分页、日期范围、状态、关键词、订单类型、账号 ID
  - 响应：采购订单列表
- 创建采购订单
  - 方法：POST
  - 路径：`/api/purchases`
  - 请求体：采购订单创建 schema
  - 响应：新建采购订单
- 查看采购订单
  - 方法：GET
  - 路径：`/api/purchases/{purchase_id}`
  - 响应：采购订单详情
- 更新采购订单
  - 方法：PUT
  - 路径：`/api/purchases/{purchase_id}`
  - 请求体：采购订单更新 schema
  - 响应：更新后的采购订单
- 取消采购订单
  - 方法：POST
  - 路径：`/api/purchases/{purchase_id}/cancel`
  - 响应：取消后的采购订单
- 确认挂起采购
  - 方法：POST
  - 路径：`/api/purchases/{purchase_id}/confirm-suspension`
  - 响应：确认后状态
- 退货
  - 方法：POST
  - 路径：`/api/purchases/{purchase_id}/return`
  - 响应：退货后的采购订单
- 删除采购订单
  - 方法：DELETE
  - 路径：`/api/purchases/{purchase_id}`
  - 响应：空内容

**章节来源**
- [backend/routers/purchases.py:26-297](file://backend/routers/purchases.py#L26-L297)

### 销售订单
销售订单用于记录向客户销售商品的业务，支持创建、更新、取消、挂起确认、退货与删除。

- 列出销售订单
  - 方法：GET
  - 路径：`/api/sales`
  - 查询参数：分页、日期范围、状态、订单类型、客户名称、收款状态、账号 ID
  - 响应：销售订单列表
- 创建销售订单
  - 方法：POST
  - 路径：`/api/sales`
  - 请求体：销售订单创建 schema
  - 响应：新建销售订单
- 查看销售订单
  - 方法：GET
  - 路径：`/api/sales/{sale_id}`
  - 响应：销售订单详情
- 更新销售订单
  - 方法：PUT
  - 路径：`/api/sales/{sale_id}`
  - 请求体：销售订单更新 schema
  - 响应：更新后的销售订单
- 取消销售订单
  - 方法：POST
  - 路径：`/api/sales/{sale_id}/cancel`
  - 响应：取消后的销售订单
- 确认挂起销售
  - 方法：POST
  - 路径：`/api/sales/{sale_id}/confirm-suspension`
  - 响应：确认后状态
- 退货
  - 方法：POST
  - 路径：`/api/sales/{sale_id}/return`
  - 响应：退货后的销售订单
- 删除销售订单
  - 方法：DELETE
  - 路径：`/api/sales/{sale_id}`
  - 响应：空内容

**章节来源**
- [backend/routers/sales.py:26-306](file://backend/routers/sales.py#L26-L306)

### 库存调整与预警
- 列出库存
  - 方法：GET
  - 路径：`/api/inventory`
  - 查询参数：分页、仅预警、搜索、分类、账号 ID
  - 响应：库存列表
- 获取库存预警
  - 方法：GET
  - 路径：`/api/inventory/alerts`
  - 响应：预警商品列表
- 库存调整
  - 方法：PUT
  - 路径：`/api/inventory/{product_id}`
  - 请求体：库存调整 schema
  - 响应：调整后库存
- 审批库存调整
  - 方法：POST
  - 路径：`/api/inventory/{product_id}/approve`
  - 请求体：库存审批 schema
  - 响应：审批后库存

**章节来源**
- [backend/routers/inventory.py:16-97](file://backend/routers/inventory.py#L16-L97)

### 收款
- 列出收款
  - 方法：GET
  - 路径：`/api/receipts`
  - 查询参数：分页、账号 ID
  - 响应：收款列表
- 查看收款
  - 方法：GET
  - 路径：`/api/receipts/{receipt_id}`
  - 响应：收款详情
- 创建收款
  - 方法：POST
  - 路径：`/api/receipts`
  - 请求体：收款创建 schema
  - 响应：新建收款
- 红冲收款
  - 方法：POST
  - 路径：`/api/receipts/{receipt_id}/reverse`
  - 响应：红冲后的收款

**章节来源**
- [backend/routers/receipts.py:24-73](file://backend/routers/receipts.py#L24-L73)

### 付款
- 列出付款
  - 方法：GET
  - 路径：`/api/payments`
  - 查询参数：分页、账号 ID
  - 响应：付款列表
- 查看付款
  - 方法：GET
  - 路径：`/api/payments/{payment_id}`
  - 响应：付款详情
- 创建付款
  - 方法：POST
  - 路径：`/api/payments`
  - 请求体：付款创建 schema
  - 响应：新建付款
- 红冲付款
  - 方法：POST
  - 路径：`/api/payments/{payment_id}/reverse`
  - 响应：红冲后的付款

**章节来源**
- [backend/routers/payments.py:32-109](file://backend/routers/payments.py#L32-L109)

### 发票
- 列出发票
  - 方法：GET
  - 路径：`/api/invoices`
  - 查询参数：分页、账号 ID
  - 响应：发票列表
- 创建发票
  - 方法：POST
  - 路径：`/api/invoices`
  - 请求体：发票创建 schema
  - 响应：新建发票
- 快速开票
  - 方法：POST
  - 路径：`/api/invoices/quick`
  - 请求体：快速开票输入
  - 响应：新建发票
- 上传 PDF
  - 方法：POST
  - 路径：`/api/invoices/upload`
  - 请求体：PDF 文件
  - 响应：导入的发票
- 查看发票
  - 方法：GET
  - 路径：`/api/invoices/{invoice_id}`
  - 响应：发票详情
- 下载发票 PDF
  - 方法：GET
  - 路径：`/api/invoices/{invoice_id}/pdf`
  - 响应：PDF 文件流
- 发票认证
  - 方法：POST
  - 路径：`/api/invoices/{invoice_id}/certify`
  - 响应：认证结果
- 红冲发票
  - 方法：POST
  - 路径：`/api/invoices/{invoice_id}/reverse`
  - 响应：红冲后的发票
- 更新发票
  - 方法：PUT
  - 路径：`/api/invoices/{invoice_id}`
  - 请求体：发票更新 schema
  - 响应：更新后的发票
- 删除发票
  - 方法：DELETE
  - 路径：`/api/invoices/{invoice_id}`
  - 响应：空内容
- 推导金额
  - 方法：POST
  - 路径：`/api/invoices/derive-amounts`
  - 请求体：行级金额推导输入
  - 响应：价税分离结果

**章节来源**
- [backend/routers/invoices.py:53-658](file://backend/routers/invoices.py#L53-L658)

### 二次确认
二次确认用于高风险写操作的最终提交，避免误操作与并发冲突。

- 列出待确认项
  - 方法：GET
  - 路径：`/api/confirm/pending`
  - 响应：待确认令牌列表
- 查询确认状态
  - 方法：GET
  - 路径：`/api/confirm/{token}/status`
  - 响应：确认状态
- 取消确认
  - 方法：DELETE
  - 路径：`/api/confirm/{token}`
  - 响应：取消结果
- 提交确认
  - 方法：POST
  - 路径：`/api/confirm/{token}`
  - 请求体：原始请求体（例如执行业务、开票、库存调整等）
  - 响应：最终执行结果

**章节来源**
- [backend/routers/confirm.py:21-59](file://backend/routers/confirm.py#L21-L59)

## 典型业务流程序列

### 从采购下单到入库入账
该流程涉及采购订单、供应商、资料收件、库存与应付、凭证生成。

```mermaid
sequenceDiagram
    participant C as "客户端"
    participant P as "采购路由"
    participant V as "供应商"
    participant I as "资料收件路由"
    participant INV as "库存引擎"
    participant AR as "应付/应收引擎"
    participant J as "记账引擎"
    participant T as "税务引擎"

    C->>P: POST /api/purchases
    P-->>C: 201 创建采购订单
    C->>I: POST /api/intakes/upload
    I-->>C: 201 创建资料收件
    C->>I: PATCH /api/intakes/{id}/business/facts
    C->>I: POST /api/intakes/{id}/business/preview
    C->>I: POST /api/intakes/{id}/business/execute
    I->>INV: 计算入库数量
    I->>T: 计算进项税额
    I->>AR: 增加应付
    I->>J: 生成入库与进项凭证
    J-->>C: 返回凭证与业务事实
```

curl 示例（示意）：
- 创建采购订单：`curl -X POST http://localhost/api/purchases -H "Content-Type: application/json" -d '{"supplier_id":1,"lines":[{"product_id":1,"quantity":10,"unit_price":100}]}'`
- 上传资料收件：`curl -X POST http://localhost/api/intakes/upload -F "file=@receipt.pdf"`
- 执行业务：`curl -X POST http://localhost/api/intakes/{id}/business/execute -H "Content-Type: application/json" -d '{}'`

**图示来源**
- [backend/routers/purchases.py:77-97](file://backend/routers/purchases.py#L77-L97)
- [backend/routers/intakes.py:52-77](file://backend/routers/intakes.py#L52-L77)
- [backend/routers/intakes.py:258-277](file://backend/routers/intakes.py#L258-L277)
- [backend/engine_inventory.py:1-50](file://backend/backend/engine_inventory.py#L1-L50)
- [backend/engine_journal.py:1-50](file://backend/backend/engine_journal.py#L1-L50)
- [backend/engine_tax.py:1-50](file://backend/backend/engine_tax.py#L1-L50)

### 从销售出库到开票收款
该流程涉及销售订单、客户、库存、应收、发票、收款与凭证生成。

```mermaid
sequenceDiagram
    participant C as "客户端"
    participant S as "销售路由"
    participant INV as "库存引擎"
    participant AR as "应收引擎"
    participant F as "发票路由"
    participant R as "收款路由"
    participant J as "记账引擎"

    C->>S: POST /api/sales
    S-->>C: 201 创建销售订单
    C->>S: PUT /api/sales/{id}
    S->>INV: 扣减库存
    S->>AR: 增加应收
    S->>J: 生成销售与销项凭证
    C->>F: POST /api/invoices
    F-->>C: 201 创建发票
    C->>R: POST /api/receipts
    R->>AR: 核销应收
    R->>J: 生成收款凭证
```

curl 示例（示意）：
- 创建销售订单：`curl -X POST http://localhost/api/sales -H "Content-Type: application/json" -d '{"customer_id":1,"lines":[{"product_id":1,"quantity":5,"unit_price":200}]}'`
- 开票：`curl -X POST http://localhost/api/invoices -H "Content-Type: application/json" -d '{"sale_id":1,"lines":[{"tax_rate":0.13}]}'`
- 收款：`curl -X POST http://localhost/api/receipts -H "Content-Type: application/json" -d '{"sale_id":1,"amount":1000}'`

**图示来源**
- [backend/routers/sales.py:75-104](file://backend/routers/sales.py#L75-L104)
- [backend/routers/invoices.py:174-229](file://backend/routers/invoices.py#L174-L229)
- [backend/routers/receipts.py:59-73](file://backend/routers/receipts.py#L59-L73)
- [backend/engine_inventory.py:1-50](file://backend/backend/engine_inventory.py#L1-L50)
- [backend/engine_receivable.py:1-50](file://backend/backend/engine_receivable.py#L1-L50)
- [backend/engine_journal.py:1-50](file://backend/backend/engine_journal.py#L1-L50)

## 依赖与集成分析

### 库存变动
- 入库：资料收件执行业务后调用库存引擎，增加在途或在库数量，并根据成本引擎计算成本。
- 出库：销售订单更新或发货动作扣减库存，触发库存预警检查。
- 调整：库存调整接口允许人工修正库存数量，需经审批流程。

```mermaid
flowchart TD
    Start(["业务事件"]) --> CheckType{"业务类型"}
    CheckType -->|入库| Intake["资料收件执行业务"]
    CheckType -->|销售| Sale["销售订单更新"]
    CheckType -->|调整| Adjust["库存调整"]
    Intake --> AddStock["库存引擎增加数量"]
    Sale --> DeductStock["库存引擎扣减数量"]
    Adjust --> PendingApproval["待审批"]
    PendingApproval --> Approve{"是否批准"}
    Approve -->|是| ApplyAdjust["应用库存调整"]
    Approve -->|否| Reject["拒绝调整"]
    AddStock --> End(["完成"])
    DeductStock --> End
    ApplyAdjust --> End
    Reject --> End
```

**图示来源**
- [backend/routers/intakes.py:276-277](file://backend/routers/intakes.py#L276-L277)
- [backend/routers/sales.py:103-104](file://backend/routers/sales.py#L103-L104)
- [backend/routers/inventory.py:60-97](file://backend/routers/inventory.py#L60-L97)
- [backend/engine_inventory.py:1-50](file://backend/backend/engine_inventory.py#L1-L50)

### 应付与应收
- 应付：采购订单与资料收件产生应付余额，付款核销应付。
- 应收：销售订单与发票产生应收余额，收款核销应收。

```mermaid
graph LR
    Purchase["采购订单"] --> Payable["应付余额"]
    Invoice["发票"] --> Receivable["应收余额"]
    Payment["付款"] --> Payable
    Receipt["收款"] --> Receivable
```

**图示来源**
- [backend/routers/purchases.py:77-97](file://backend/routers/purchases.py#L77-L97)
- [backend/routers/invoices.py:174-229](file://backend/routers/invoices.py#L174-L229)
- [backend/routers/payments.py:90-109](file://backend/routers/payments.py#L90-L109)
- [backend/routers/receipts.py:59-73](file://backend/routers/receipts.py#L59-L73)
- [backend/engine_receivable.py:1-50](file://backend/backend/engine_receivable.py#L1-L50)

### 价税分离与凭证生成
- 价税分离：发票接口提供金额推导接口，按税率拆分不含税金额与税额。
- 凭证生成：库存、应收、应付、费用、资产等业务均通过记账引擎生成借贷分录。

```mermaid
sequenceDiagram
    participant Inv as "发票路由"
    participant Tax as "税务引擎"
    participant Journal as "记账引擎"

    Inv->>Tax: 推导行级金额与税额
    Tax-->>Inv: 返回不含税金额与税额
    Inv->>Journal: 根据业务生成凭证
    Journal-->>Inv: 返回凭证编号与分录
```

**图示来源**
- [backend/routers/invoices.py:657-658](file://backend/routers/invoices.py#L657-L658)
- [backend/engine_tax.py:1-50](file://backend/backend/engine_tax.py#L1-L50)
- [backend/engine_journal.py:1-50](file://backend/backend/engine_journal.py#L1-L50)

## 性能与并发控制

### 幂等性
- 幂等键：系统通过迁移与模型设计引入幂等键，防止重复提交导致重复记账或重复扣库存。
- 建议：客户端在重试场景携带幂等键，服务端据此去重。

**章节来源**
- [backend/migrations/idempotency_keys.py:1-50](file://backend/backend/migrations/idempotency_keys.py#L1-L50)

### 二次确认
- 适用场景：高风险写操作（执行业务、库存调整、红冲等）。
- 流程：先提交获得令牌，再使用令牌最终确认执行。
- 优点：降低误操作风险，便于审计与回滚。

**章节来源**
- [backend/routers/confirm.py:21-59](file://backend/routers/confirm.py#L21-L59)

### 并发控制
- 乐观锁：资源更新建议使用版本字段或条件更新，避免覆盖。
- 状态机：订单与资料收件具有明确状态转换，非法状态变更应抛冲突错误。
- 库存并发：扣减库存前应校验可用量，并在事务内锁定相应行。

**章节来源**
- [backend/routers/sales.py:103-104](file://backend/routers/sales.py#L103-L104)
- [backend/routers/purchases.py:180-218](file://backend/routers/purchases.py#L180-L218)
- [backend/routers/intakes.py:183-205](file://backend/routers/intakes.py#L183-L205)

### 与其他模块的集成点
- 财务：记账引擎与财务报表、月末结账、应收应付报表。
- 税务：增值税申报、企业所得税、税务核对。
- 银行：银行账户、银行流水、银行对账。
- 固定资产、个人垫付、项目成本归集等扩展模块。

**章节来源**
- [backend/main.py:380-431](file://backend/backend/main.py#L380-L431)

## 故障排查指南

### 常见错误与定位
- 400 参数错误：检查必填字段、枚举值、金额与税率合法性。
- 404 资源不存在：确认 ID 正确且属于当前账号。
- 409 冲突：检查订单状态、库存可用性、重复提交。
- 500 服务器错误：查看日志与数据库约束。

### 关键排查步骤
1. 查看接口返回的错误信息。
2. 检查资源状态是否与期望一致。
3. 核对价税分离与税额计算是否正确。
4. 查看凭证生成是否成功。
5. 对高风险操作启用二次确认并重新提交。

**章节来源**
- [backend/errors.py:1-50](file://backend/backend/errors.py#L1-L50)

## 结论
本文梳理了库存、供应链与销售相关 API 的路径、方法与数据流，说明了它们如何驱动库存变动、应付应收、价税分离与凭证生成。通过二次确认、幂等键与状态机机制，系统在易用性与安全性之间取得平衡。实际集成时，建议遵循本文的流程与约束，结合具体业务场景补充幂等键、重试策略与审计日志。