# 事务与 Unit of Work

<cite>
**本文引用的文件**
- [backend/uow.py](file://backend/uow.py)
- [backend/main.py](file://backend/main.py)
- [backend/commands/cash_commands.py](file://backend/commands/cash_commands.py)
- [backend/routers/month_end.py](file://backend/routers/month_end.py)
- [backend/commands/month_end.py](file://backend/commands/month_end.py)
</cite>

## 目录
1. [引言](#引言)
2. [项目结构定位](#项目结构定位)
3. [核心组件：uow.py](#核心组件uowpy)
4. [架构总览：HTTP 请求到数据库事务](#架构总览http-请求到数据库事务)
5. [详细组件分析](#详细组件分析)
6. [依赖关系分析](#依赖关系分析)
7. [复杂业务事务写法](#复杂业务事务写法)
8. [性能与一致性特征](#性能与一致性特征)
9. [常见陷阱清单](#常见陷阱清单)
10. [结论](#结论)

## 引言
本文围绕仓库中的事务边界与 Unit of Work 设计展开，重点解释 `backend/uow.py` 中两个上下文管理器的行为：
- `unit_of_work(db)`：写操作事务边界，负责 commit 或 rollback。
- `read_only(db)`：只读查询边界，自动关闭 session，不提交。

同时说明以下约束：
- 所有写操作必须在 `with unit_of_work(db)` 内执行。
- CRUD 函数只能调用 `db.flush()`，不能直接 `commit()` 或 `rollback()`。
- HTTP 层抛出的异常会触发自动回滚。
- `db.refresh()` 应放在 `unit_of_work` 块外执行。
- 复杂命令如财务命令、月结、冲红等，通过命令处理器在事务内完成多表写入、日志同步和引擎调用。

## 项目结构定位
本项目的数据访问采用“路由层 → 命令/服务层 → ORM/审计 → 数据库”的分层结构。事务边界集中在 `backend/uow.py`，由路由层或上层入口包裹整个业务处理过程。

```mermaid
graph TB
    Router["HTTP 路由层<br/>main.py / routers/*"] --> Command["Command Handler<br/>finance_commands / month_end / cash_commands"]
    Command --> UOW["Unit of Work<br/>uow.py"]
    Command --> ORM["SQLAlchemy Session / Models"]
    Command --> Audit["审计日志 log_op"]
    Command --> Engine["业务引擎<br/>finance_orchestrator / tax engine"]
    UOW --> DB["数据库"]
    ORM --> DB
    Audit --> DB
    Engine --> DB
```

**图表来源**
- [backend/uow.py:1-38](file://backend/uow.py#L1-L38)
- [backend/main.py:620-740](file://backend/main.py#L620-L740)
- [backend/commands/month_end.py:1-204](file://backend/commands/month_end.py#L1-L204)

**章节来源**
- [backend/uow.py:1-38](file://backend/uow.py#L1-L38)
- [backend/main.py:620-740](file://backend/main.py#L620-L740)

## 核心组件：uow.py
`backend/uow.py` 是事务管理的单一权威实现，包含两个上下文管理器。

### `unit_of_work(db)`
作用：
- 作为写操作的统一事务边界。
- `with` 块成功结束时调用 `db.commit()`。
- 块内抛出任何异常时调用 `db.rollback()`，并重新抛出异常。
- 文档明确约定：CRUD 函数只做 `db.flush()`，不调用 `commit()/rollback()`；审计日志也只做 flush，使日志和业务数据在同一事务中；`db.refresh()` 应在 `unit_of_work` 块外执行。

语义等价流程：
```mermaid
flowchart TD
    Start(["进入 unit_of_work"]) --> TryBlock["执行 with 块内的业务逻辑"]
    TryBlock --> Success{"是否抛出异常？"}
    Success -->|否| Commit["db.commit()"]
    Success -->|是| Rollback["db.rollback()"]
    Commit --> Exit(["退出，返回结果"])
    Rollback --> Raise["重新抛出异常"]
    Raise --> Exit
```

**图表来源**
- [backend/uow.py:9-31](file://backend/uow.py#L9-L31)

### `read_only(db)`
作用：
- 用于只读查询场景。
- 不提交、不回滚。
- `finally` 分支中调用 `db.close()`，确保 session 被释放。

使用建议：
- 纯查询逻辑可包裹在 `read_only(db)` 中，以显式表达“不修改状态”。
- 如果查询需要复用 session 且后续可能写数据，则不应使用 `read_only`，因为 exit 时会关闭 session。

**章节来源**
- [backend/uow.py:1-38](file://backend/uow.py#L1-L38)

## 架构总览：HTTP 请求到数据库事务
路由层负责解析请求、选择业务处理器，并在关键写接口上包裹 `unit_of_work(db)`。例如账号创建、更新、删除等操作都在路由层使用事务边界。

```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant Router as "HTTP 路由层"
    participant Service as "服务/CRUD 函数"
    participant UOW as "unit_of_work"
    participant DB as "数据库"

    Client->>Router: "POST /api/accounts"
    Router->>UOW: "进入 unit_of_work(db)"
    UOW->>Service: "调用 crud.create_account"
    Service->>DB: "ORM add + flush"
    DB-->>Service: "会话已缓冲变更"
    Service-->>UOW: "返回 ORM 对象"
    UOW->>DB: "db.commit()"
    Router->>Router: "db.refresh(account)"
    Router-->>Client: "返回账户响应"
```

**图表来源**
- [backend/main.py:641-660](file://backend/main.py#L641-L660)
- [backend/uow.py:9-31](file://backend/uow.py#L9-L31)

当业务中出现校验失败或业务错误时，HTTP 层通常将底层异常包装为业务异常。由于这些异常仍在 `unit_of_work` 内部抛出，事务会自动回滚。

```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant Router as "HTTP 路由层"
    participant UOW as "unit_of_work"
    participant Service as "服务/CRUD 函数"
    participant DB as "数据库"

    Client->>Router: "POST /api/accounts"
    Router->>UOW: "进入 unit_of_work(db)"
    UOW->>Service: "调用 create_account"
    Service->>DB: "ORM add + flush"
    Service-->>UOW: "抛出业务异常"
    UOW->>DB: "db.rollback()"
    UOW-->>Router: "重新抛出异常"
    Router-->>Client: "返回错误响应"
```

**图表来源**
- [backend/uow.py:22-31](file://backend/uow.py#L22-L31)
- [backend/main.py:641-660](file://backend/main.py#L641-L660)

**章节来源**
- [backend/main.py:620-740](file://backend/main.py#L620-L740)
- [backend/uow.py:9-31](file://backend/uow.py#L9-L31)

## 详细组件分析

### `unit_of_work` 的边界规则
- **提交边界**：只有 `with unit_of_work(db)` 正常结束才会提交。
- **回滚边界**：块内抛出任意异常都会回滚。
- **flush 责任**：CRUD 函数负责把 ORM 变更推送到会话，但不提交。
- **refresh 位置**：获取自增 ID 或刷新后值应在事务结束后进行。
- **审计日志位置**：审计日志也应处于同一事务内，保证业务数据和审计记录原子性。

这些规则直接体现在 `uow.py` 的注释和实现中。

**章节来源**
- [backend/uow.py:1-31](file://backend/uow.py#L1-L31)

### `read_only` 的使用限制
- 不提交、不显式回滚。
- 出口阶段一定关闭 session。
- 不适合需要在同一个 session 中继续写数据的场景。
- 适合只读报表、统计、查询类逻辑。

**章节来源**
- [backend/uow.py:33-38](file://backend/uow.py#L33-L38)

## 依赖关系分析
从当前代码看，事务相关依赖如下：

```mermaid
graph LR
    UOW["uow.py"] --> Session["SQLAlchemy Session"]
    Main["main.py"] --> UOW
    CashCommands["cash_commands.py"] --> UOW
    MonthEndRouter["routers/month_end.py"] --> UOW
    MonthEndHandler["commands/month_end.py"] --> MainEngines["财务/税务引擎"]
```

- `main.py` 在多个写接口中直接使用 `unit_of_work(db)`。
- `cash_commands.py` 引入 `unit_of_work`，表明现金流命令也遵循相同事务边界。
- `routers/month_end.py` 调用 `MonthEndClose`，并将月结整体包裹在事务中。
- `commands/month_end.py` 编排折旧、摊销、税务计提、损益结转和税务核对，但具体 commit 仍由外层 `unit_of_work` 控制。

**图表来源**
- [backend/main.py:620-740](file://backend/main.py#L620-L740)
- [backend/commands/cash_commands.py:1-40](file://backend/commands/cash_commands.py#L1-L40)
- [backend/routers/month_end.py:1-41](file://backend/routers/month_end.py#L1-L41)
- [backend/commands/month_end.py:1-204](file://backend/commands/month_end.py#L1-L204)

**章节来源**
- [backend/main.py:620-740](file://backend/main.py#L620-L740)
- [backend/commands/cash_commands.py:1-40](file://backend/commands/cash_commands.py#L1-L40)
- [backend/routers/month_end.py:1-41](file://backend/routers/month_end.py#L1-L41)
- [backend/commands/month_end.py:1-204](file://backend/commands/month_end.py#L1-L204)

## 复杂业务事务写法

### 财务命令：期初余额
`finance_commands.py` 展示了典型复杂写事务模式：
1. 校验输入（日期重复、资产负债表不平衡）。
2. 创建主表 ORM 对象。
3. 调用 `post_journal` 生成总账分录。
4. 同步辅助字段（如 `BankAccount.balance`）。
5. 调用 `log_op` 写入审计日志。
6. 多次调用 `db.flush()`，最终由外层 `unit_of_work(db)` 提交。

该命令体现的设计要点：
- 所有写操作在主事务内。
- 业务数据、总账分录、辅助字段、审计日志必须原子生效。
- 若任一校验失败或写入失败，整个期初余额登记回滚。

**章节来源**
- [backend/commands/finance_commands.py:1-200](file://backend/commands/finance_commands.py#L1-L200)

### 月结：多引擎协作的事务
`routers/month_end.py` 将 `MonthEndClose` 命令包裹在 `unit_of_work(db)` 中；`commands/month_end.py` 负责编排月结流程：

```mermaid
flowchart TD
    Start(["进入月结事务"]) --> PreCheck["前置检查：<br/>银行对账确认、未结转项目提示"]
    PreCheck --> Depreciate["批量计提折旧"]
    Depreciate --> Amortize["批量计提摊销"]
    Amortize --> TaxAccrual["税务计提引擎执行"]
    TaxAccrual --> ClosePeriod["损益结转 / 年结"]
    ClosePeriod --> TaxCheck["税务核对引擎执行"]
    TaxCheck --> LogOp["写入审计日志"]
    LogOp --> Flush["db.flush()"]
    Flush --> Commit["unit_of_work 提交"]
```

**图表来源**
- [backend/routers/month_end.py:34-41](file://backend/routers/month_end.py#L34-L41)
- [backend/commands/month_end.py:150-204](file://backend/commands/month_end.py#L150-L204)

月结的关键事务属性：
- 折旧、摊销、税务计提、损益结转、税务核对、审计日志都属于同一次月结业务。
- 前置校验失败时抛出业务错误，事务回滚。
- 最终 `db.flush()` 之后由 `unit_of_work` 提交。

**章节来源**
- [backend/routers/month_end.py:1-41](file://backend/routers/month_end.py#L1-L41)
- [backend/commands/month_end.py:1-204](file://backend/commands/month_end.py#L1-L204)

### 冲红操作：reversal_ops 的调用点
`cash_commands.py` 引入了 `reversal_ops`，并通过 `reverse_single_payment`、`reverse_single_receipt` 实现付款和收款的冲红逻辑。虽然该文件截断内容未显示完整实现，但从导入和使用方式可以确定：
- 冲红属于写操作，必须位于 `unit_of_work(db)` 内。
- 冲红通常会涉及原单状态变更、凭证反向生成、往来余额调整、审计日志记录。
- 若冲红过程中发生错误，整笔冲红应回滚，避免部分凭证或部分状态生效。

**章节来源**
- [backend/commands/cash_commands.py:1-40](file://backend/commands/cash_commands.py#L1-L40)

### 为什么所有写操作必须在 `unit_of_work(db)` 内
原因有三：
1. **原子性**：一笔业务可能涉及多张表，例如业务表、总账表、辅助余额表、审计日志表。只有统一提交才能避免部分写入。
2. **一致性**：校验失败时必须回滚，防止脏数据进入数据库。
3. **可观测性**：审计日志与业务数据在同一事务中，便于问题追踪。

路由层的账号接口已经示范了这一模式：写操作放在 `with unit_of_work(db)` 中，成功后再调用 `db.refresh()` 读取最新值。

**章节来源**
- [backend/main.py:641-704](file://backend/main.py#L641-L704)
- [backend/uow.py:9-31](file://backend/uow.py#L9-L31)

## 性能与一致性特征
- **单次提交**：`unit_of_work` 保证每个事务最多一次 commit，减少数据库提交开销。
- **延迟刷新**：CRUD 函数集中 flush，避免中间状态过早落库。
- **只读优化**：`read_only` 明确关闭 session，避免长时间占用连接。
- **异常安全**：异常路径统一回滚，降低人工修复成本。
- **复杂事务风险**：月结、期初余额等长事务会持有锁更久，应避免在事务内执行耗时外部 I/O。

[本节为通用性能讨论，不直接分析具体代码行]

## 常见陷阱清单

### 陷阱一：在 `unit_of_work` 外刷新自增 ID
**现象**：在 `unit_of_work` 块内没有提交，却期望能读到新生成的自增 ID。  
**原因**：`db.refresh()` 依赖已提交的持久化状态。  
**正确做法**：先退出 `unit_of_work`，再对 ORM 对象执行 `db.refresh()`，或直接使用已在会话中生成的对象。

**参考路径**
- [backend/uow.py:22-22](file://backend/uow.py#L22-L22)
- [backend/main.py:641-660](file://backend/main.py#L641-L660)

### 陷阱二：忘记包裹写操作
**现象**：CRUD 函数直接修改 ORM 对象并提交，绕过 `unit_of_work`。  
**后果**：无法保证复合业务的原子性，审计日志可能不同步。  
**正确做法**：让上层路由或命令处理器包裹 `unit_of_work(db)`，CRUD 函数只做 flush。

**参考路径**
- [backend/uow.py:12-22](file://backend/uow.py#L12-L22)
- [backend/main.py:641-704](file://backend/main.py#L641-L704)

### 陷阱三：嵌套事务误用
**现象**：在 `unit_of_work` 内部再次调用另一个 `unit_of_work`。  
**风险**：外层失败时依赖外层 rollback；内层单独 commit 可能造成部分提交。  
**正确做法**：一个业务入口只拥有一个 `unit_of_work`，内部子函数共享同一个 session。

**参考路径**
- [backend/uow.py:9-31](file://backend/uow.py#L9-L31)

### 陷阱四：只读 session 被意外提交
**现象**：在 `read_only(db)` 中执行了写操作，期望它不会提交。  
**现实**：`read_only` 不提交，也不主动 rollback，只关闭 session；若在块内写数据，行为取决于底层 session 状态。  
**正确做法**：纯查询用 `read_only`；需要写数据时用 `unit_of_work`。

**参考路径**
- [backend/uow.py:33-38](file://backend/uow.py#L33-L38)

### 陷阱五：在事务内做高延迟外部调用
**现象**：月结、财务命令中调用外部系统或长时间计算。  
**风险**：延长锁持有时间，增加死锁和超时概率。  
**正确做法**：将非数据库计算尽量移到事务外；事务内只做必要的数据读写。

**参考路径**
- [backend/commands/month_end.py:150-204](file://backend/commands/month_end.py#L150-L204)

### 陷阱六：审计日志脱离事务
**现象**：业务数据 flush 后直接 commit，审计日志再单独提交。  
**后果**：业务数据存在而审计缺失，影响审计真相源。  
**正确做法**：审计日志与业务数据在同一 `unit_of_work` 中。

**参考路径**
- [backend/uow.py:18-22](file://backend/uow.py#L18-L22)
- [backend/commands/month_end.py:199-204](file://backend/commands/month_end.py#L199-L204)

## 结论
本项目的事务模型非常清晰：
- `backend/uow.py` 是唯一的事务边界定义处。
- `unit_of_work(db)` 负责写事务的 commit 与 rollback。
- `read_only(db)` 负责只读查询的 session 生命周期。
- 所有写操作应通过路由或命令处理器包裹在 `unit_of_work` 中。
- CRUD 函数只负责 flush，不提交。
- 复杂业务如期初余额、月结、冲红，都应在一个事务中完成多表写入、引擎调用和审计日志同步。
- 开发时应避免在事务外 refresh、忘记包裹写操作、误用嵌套事务、以及误用只读 session。

遵循这些约束，可以在保持 SQLAlchemy 简单性的同时，获得可靠的事务一致性和审计完整性。