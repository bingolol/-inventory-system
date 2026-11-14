## 1. 使用的系统与框架

本项目使用 **Python 标准库 `logging`**，未引入 structlog、loguru、logbook 等第三方日志框架。所有日志均通过 `logging.getLogger(name)` 获取 logger，并通过 `logging.basicConfig()` 在进程启动时完成全局配置。

## 2. 关键文件与职责划分

- `backend/main.py`：FastAPI 应用装配层，负责为后端服务初始化日志（StreamHandler + FileHandler），并注册 lifespan `_shutdown` 关闭 handler 避免 ResourceWarning。
- `launcher.py`：PyInstaller 桌面启动器，负责启动前追加文件 handler、配置 uvicorn 的 `log_config`（绕过默认 `ColourizedFormatter`）、捕获致命错误并写入工作区日志与桌面崩溃报告。
- `backend/workspace.py`：提供 `get_log_path()`，返回 `<工作区>/app.log`，是日志文件的统一落盘路径。
- `backend/middleware/__init__.py`：EventBus 中间件层，通过 `logging_middleware` 记录事件名、处理器数量与耗时。
- `mcp_server/server.py`、`mcp_server/tools.py`：MCP 子服务各自调用 `logging.basicConfig` 独立初始化自己的日志通道，不依赖 launcher/backend 的全局配置。
- `backend/truth_source_scanner.py`：静态扫描脚本单独 `basicConfig(stream=sys.stdout, format="%(message)s")`，仅输出纯消息行。

## 3. 架构与约定

### 3.1 Logger 命名空间

绝大多数模块使用固定名称：

```python
logger = logging.getLogger("inventory")
```

少数模块使用更细粒度或独立的命名空间：`"truth_source"`、`"launcher"`、`"uvicorn"`、`"uvicorn.access"`、`"uvicorn.error"`。

### 3.2 双 Sinks（控制台 + 文件）

- **控制台**：`StreamHandler`，后端用 `io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', line_buffering=True)` 强制 UTF-8 编码以解决 Windows 下 GBK 导致的中文乱码；launcher 在 PyInstaller 环境（`sys.stdout is None`）时将 stdout/stderr 重定向到 `/dev/null`，避免 uvicorn 的 `ColourizedFormatter` 崩溃。
- **文件**：`FileHandler(workspace.get_log_path(), encoding='utf-8')`，即 `<工作区>/app.log`。

### 3.3 日志格式

统一格式字符串：

```
'%(asctime)s [%(levelname)s] %(name)s: %(message)s'
```

同时用于 StreamHandler 与 FileHandler，以及 uvicorn 的 `default`/`access` formatter。

### 3.4 生命周期管理

- FastAPI 通过 `lifespan=lifespan` 调用 `_startup()` 与 `_shutdown()`。
- `_shutdown()` 遍历 `logging.getLogger().handlers` 逐一 `close()`，避免 PyInstaller 打包后句柄泄漏导致 ResourceWarning。

### 3.5 启动失败兜底

`launcher._write_crash_log()` 将致命错误以分隔线形式追加到工作区日志，并在用户桌面生成 `进销存管理系统_启动失败.txt`，提示将日志文件位置一并发送给技术支持。

### 3.6 MCP 子服务隔离

`mcp_server/server.py` 与 `tools.py` 各自调用 `logging.basicConfig`，形成独立于 launcher/backend 的日志通道，互不影响。

## 4. 约定与约束

- **日志级别**：当前代码中未出现运行时 `setLevel` 或环境变量驱动日志级别的逻辑，默认始终为 `INFO`（`basicConfig(level=logging.INFO)`）。
- **结构化字段**：未发现按 JSON 结构化的日志字段（无 `extra=`、无 `structlog`），所有附加信息均以 `%s` 占位符拼入 `message`（如 `logger.info("[EventBus] %s | handlers=%d | %.1fms", event, handler_count, elapsed)`）。
- **统一 sink 策略**：所有日志同时输出到控制台和 `<工作区>/app.log`，没有按 logger name 路由到不同文件的配置。
- **中文编码保证**：后端 StreamHandler 显式使用 UTF-8 编码包装器，FileHandler 显式指定 `encoding='utf-8'`。
- **uvicorn 日志覆盖**：launcher 通过自定义 `log_config` 禁用默认的 `ColourizedFormatter`，并将 `uvicorn`、`uvicorn.error`、`uvicorn.access` 三个 logger 分别路由到 stderr/stdout，且设置 `propagate=False` 避免重复输出。
- **EventBus 中间件**：`middleware/logging_middleware` 统一记录每个事件的处理器数量与执行耗时，作为事件总线可观测性入口。
- **历史脚本兼容**：`backend/scripts/ARCHIVE/` 下的诊断脚本各自调用 `basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")`，属于已归档的独立工具，不与主流程共享配置。