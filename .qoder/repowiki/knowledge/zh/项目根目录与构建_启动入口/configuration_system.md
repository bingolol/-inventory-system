## 1. 总体方案

本项目没有引入任何第三方配置库（如 pydantic-settings、python-dotenv、pyyaml），也没有统一的 `config.py`/`settings.py`。运行时配置完全通过 **操作系统环境变量** 与 **工作区文件** 两个渠道注入，由 `backend/workspace.py` 提供路径解析的单一来源。

- 后端（FastAPI + uvicorn）：纯 `os.environ.get(...)` 直读。
- 前端（Vite + Electron）：使用 Vite 内置的 `.env.development` / `.env.production`，变量名以 `VITE_` 前缀暴露给浏览器。
- 打包入口 `launcher.py`：PyInstaller 启动器，负责端口探测与工作区初始化。

## 2. 关键文件

- `backend/workspace.py`：工作区路径唯一来源（AP-8 注释标注），所有数据文件路径均基于 `get_workspace_root()` 派生。
- `backend/main.py`：FastAPI 应用启动点，读取 `CORS_ORIGINS`、`SKIP_HARD_CONSTRAINTS`、`ENV`/`DEV` 等运行开关。
- `launcher.py`：PyInstaller 入口，读取 `INVENTORY_PORT`、`WEBVIEW_DEBUG`、`APPDATA`。
- `backend/instance_identity.py`：进程级实例身份（project root + workspace root → SHA256），不依赖数据库。
- `frontend/.env.development`、`frontend/.env.production`：Vite 构建期环境变量（仅含 `VITE_API_BASE_URL`）。

## 3. 架构与约定

### 3.1 工作区目录优先级（workspace.py）

```text
1. INVENTORY_WORKSPACE（最高优先级，用于自定义部署 / 测试隔离）
2. PyInstaller 打包模式 → %APPDATA%/进销存管理系统
3. 开发模式 → backend/ 源码目录（向后兼容）
```

工作区自动创建子目录：`uploads/images`、`pdfs`、`hot_backup`；首次安装时从内嵌模板复制 `inventory.db.template`。

### 3.2 环境变量命名空间

| 变量 | 位置 | 用途 | 默认值 / 行为 |
|---|---|---|---|
| `INVENTORY_WORKSPACE` | workspace.py | 覆盖工作区根目录 | 未设置时回退到 APPDATA 或源码目录 |
| `INVENTORY_TEST_MODE` | workspace.py | 开启测试模式校验 | 必须配合 `INVENTORY_TEST_RUN_ID` 与 `.inventory-test-workspace.json` 标记，否则抛 `RuntimeError` |
| `INVENTORY_TEST_RUN_ID` | workspace.py | 测试工作区所有权标识 | 测试模式下必填 |
| `INVENTORY_PORT` | launcher.py | 指定监听端口 | 未在范围内则抛错，提示手动指定 |
| `WEBVIEW_DEBUG` | launcher.py | 启用 WebView 调试 | `'1'` 时打开 devtools |
| `CORS_ORIGINS` | main.py | 追加 CORS 白名单来源 | 逗号分隔字符串，空串时仅允许 `localhost:517x/4173/8000` |
| `SKIP_HARD_CONSTRAINTS` | main.py | 跳过 Truth Source 硬约束 | `'1'` 时跳过 |
| `ENV` / `DEV` | main.py | 判断开发环境 | 任一为 `development` / `1` 即视为开发模式 |
| `INVENTORY_DB` | scripts/*.py | 脚本专用数据库路径 | `--db` > 环境变量 > 仓库内 `backend/inventory.db` |
| `INVENTORY_API_BASE` | docs/操作/模板/_client.py | 外部调用客户端 API 地址 | `http://localhost:8000` |
| `INVENTORY_INSTANCE_ID` | docs/操作/模板/_client.py | 请求头 `X-Instance-ID` | 可选，跨实例路由用 |
| `INVENTORY_E2E_MANIFEST` | tests/... | E2E 产物清单路径 | 测试驱动脚本注入 |
| `INVENTORY_TEST_PYTHON` | tests/... | 测试子进程 Python 解释器 | 测试基础设施注入 |
| `INVENTORY_ACCEPTANCE_EVIDENCE` | scripts/run_product_acceptance.py | 验收证据输出目录 | 测试基础设施注入 |
| `INVENTORY_TEST_PYCACHE_SHARED` | test_support/runtime.py | 是否共享 pycache | `'1'` 共享，`'0'` 每工作区独立缓存 |

### 3.3 前端环境变量

Vite 只消费 `VITE_` 前缀变量：
- `.env.development`：留空，Vite proxy 已代理 `/api` → `localhost:8000`。
- `.env.production`：`VITE_API_BASE_URL=`（空值表示相对路径 `/api`，避免 127.0.0.1/localhost 跨域）。

### 3.4 实例身份隔离

`instance_identity.py` 将 `sys.executable`（或项目根）+ `workspace_root` 做 SHA256，生成 `instance_id` 和 `workspace_id`。服务启动后挂在 `app.state.instance_identity`，并通过 `/api/health` 暴露。调用方通过 `probe_backend(expected, health_url)` 校验目标服务属于同一项目/工作区，不一致则抛 `InstanceMismatchError`。

## 4. 约定与约束

- **配置源统一走 `os.environ`**：后端没有任何配置文件加载逻辑，所有运行时参数均为环境变量直读。该约束由代码实现直接体现（grep `os.environ.get` 即可定位全部配置点）。
- **工作区路径必须经 `workspace.py`**：除极少数脚本外，业务代码不直接拼接工作区路径，而是调用 `get_db_path()`、`get_log_path()`、`get_uploads_dir()` 等访问器，保证开发与打包模式路径一致。
- **测试工作区强校验**：当 `INVENTORY_TEST_MODE=1` 时，`workspace._validate_test_workspace` 要求同时存在 `INVENTORY_WORKSPACE`、`INVENTORY_TEST_RUN_ID`，且工作区目录下必须有 `.inventory-test-workspace.json` 且内容匹配 `{"run_id": run_id, "root": str(location)}`，否则抛出 `RuntimeError('测试工作区配置不完整，拒绝加载业务数据库。')` —— 这是代码层面的硬性阻断，不是建议性约定。
- **端口冲突保护**：`launcher.find_available_port` 在 `DEFAULT_PORT=8000` 起扫描最多 `MAX_PORT_TRIES=100` 个端口，失败抛 `RuntimeError`，并提示可通过 `INVENTORY_PORT` 手动指定。
- **CORS 白名单默认收紧**：未设置 `CORS_ORIGINS` 时，正则仅允许 `localhost` 与 `127.0.0.1` 的 `517x`、`4173`、`8000` 端口；生产部署需显式设置 `CORS_ORIGINS` 追加来源。
- **Truth Source 硬约束可被跳过但会告警**：`SKIP_HARD_CONSTRAINTS=1` 仅在启动时绕过静态扫描，不影响后续运行——这是安全护栏的可配置旁路，而非持久化开关。
- **日志输出强制 UTF-8**：Windows 下 `sys.stdout.encoding` 可能为 GBK，`main.py` 显式用 `io.TextIOWrapper(..., encoding='utf-8')` 包装 StreamHandler，避免中文乱码。
- **前端构建变量仅限 `VITE_*`**：`.env.*` 中的非 `VITE_` 前缀变量不会被 Vite 注入浏览器，当前文件中仅有 `VITE_API_BASE_URL`，其余说明性注释不构成运行时配置。

## 5. 总结

该项目采用“零框架”的配置策略：核心是 `backend/workspace.py` 提供的工作区路径抽象，辅以一组以 `INVENTORY_` 前缀命名的环境变量控制运行行为。没有集中式 schema、没有类型化的 settings 对象、没有加密的 secrets 管理——敏感信息（如旧口令密钥）按最近提交改为读环境变量并在缺失时报错。新增配置项应遵循现有模式：在对应模块中 `os.environ.get(...)` 读取，并在文档或注释中声明默认值与语义。