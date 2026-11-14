## 1. 构建体系概览

仓库是一个 Python FastAPI 后端 + Vue/Vite 前端（可 Electron 打包）+ MCP Server 的桌面应用，构建链路分为两条并行线：
- **Python 后端**：`backend/requirements.txt` 声明依赖，通过 `uvicorn` 运行；数据库迁移使用 Alembic（`alembic.ini` + `alembic/versions/`）。
- **前端**：`frontend/package.json` 基于 Vite + Vitest + Playwright + electron-builder。
- **统一入口**：根目录 `build.py` 串联「前端构建 → 数据库模板 → PyInstaller → 安装脚本」四步流程，输出 Windows 桌面安装包。
- **CI**：GitHub Actions `.github/workflows/test-isolation.yml` 在 `windows-latest` 上执行实例隔离、浏览器 E2E、单元测试等校验。

## 2. 关键文件

| 路径 | 角色 |
|---|---|
| `build.py` | 一键构建脚本：npm build → 生成 `inventory.db.template` → pyinstaller → 写入 `安装.bat` / `卸载.bat` / `create_shortcut.ps1` |
| `installer.py` | Tkinter 安装向导（运行时由 PyInstaller 内嵌 `_MEIPASS/app_files/installer.py`），默认安装到 `%LOCALAPPDATA%\Programs\进销存管理系统` |
| `inventory.spec` | PyInstaller spec（被 `build.py` 调用） |
| `package.json` | 根 npm 脚本：`dev:backend`、`dev:frontend`、`dev`（concurrently）、`build:frontend` |
| `frontend/package.json` | Vite/Electron/electron-builder 配置，NSIS 安装器，`extraResources.backend` 将后端源码打入 AppData |
| `backend/requirements.txt` | 后端 pip 依赖（FastAPI、SQLAlchemy、mcp、ruff、pypdf 等） |
| `tests/requirements-isolation.txt` | CI 中单独安装的测试依赖 |
| `pytest.ini` | pytest 全局配置，定义 `integration`/`unit`/`golden`/`router_smoke` markers |
| `scripts/run_isolated_backend_tests.py` | 按组（unit/invariants/golden/integration/transaction/e2e/isolation/launcher）子进程跑 unittest/pytest |
| `scripts/run_isolated_browser_tests.py` | 自建测试工作区、独占 uvicorn 服务 + vite preview，再驱动 Playwright E2E |
| `.github/workflows/test-isolation.yml` | GitHub Actions 流水线 |
| `alembic.ini` | Alembic 迁移配置 |
| `ruff.toml` | Ruff lint 规则（后端代码质量） |

## 3. 架构与约定

### 3.1 构建管线（`build.py`）
`build.py` 是仓库唯一的一键构建入口，顺序为：
1. `frontend/node_modules` 不存在则 `npm install`，然后 `npm run build`（Vite），产物落 `frontend/dist`。
2. 若 `backend/inventory.db` 存在则复制为 `backend/inventory.db.template`，否则通过 `from database import init_db; init_db()` 创建空库再复制。
3. 检查并自动 `pip install pyinstaller`，清理 `build/`、`dist/`，执行 `pyinstaller inventory.spec`。
4. 在 `dist/进销存管理系统/` 动态生成 `安装.bat`、`create_shortcut.ps1`、`卸载.bat`。

### 3.2 桌面打包与安装
- **PyInstaller 方案**：`build.py` 直接调用 `pyinstaller inventory.spec`，输出 `dist/进销存管理系统/进销存管理系统.exe`。
- **Electron 备选**：`frontend/package.json` 中定义了 `electron:build`（vite build + electron-builder NSIS），可作为替代打包路径。
- **安装程序**：`installer.py` 用 tkinter 提供 GUI，从 PyInstaller 的 `_MEIPASS/app_files/` 解压 `app_icon.ico`、`_internal/`、`进销存管理系统.exe`，支持选择安装目录、勾选「创建桌面快捷方式」「立即启动」。
- **数据位置**：安装程序提示业务数据保存在 `%APPDATA%\进销存管理系统`。

### 3.3 开发模式
根 `package.json` 提供 `npm run dev`，同时启动 `dev:backend`（`python -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload`）和 `dev:frontend`（`cd frontend && npm run dev`）。另有 `dev-backend.ps1` 及多个 `.bat` / `.vbs` 快捷启动脚本（`Start-Services.bat`、`start.bat`、`启动系统.vbs`、`启动进销存系统.bat`）。

### 3.4 测试体系
- **分组隔离**：`scripts/run_isolated_backend_tests.py` 把测试划分为 `unit`、`invariants`、`golden`、`integration`、`transaction`、`e2e`、`isolation`、`launcher` 八组，每组独立子进程，失败数上限 `--maxfail=5`。
- **浏览器 E2E 隔离**：`scripts/run_isolated_browser_tests.py` 通过 `test_support.runtime.OwnedTestWorkspace` 创建临时目录，随机端口启动 `uvicorn` + `vite preview`，注入 `INVENTORY_E2E_MANIFEST`（含 `run_id`、`identity`、后端/前端 URL），并用 `require_matching_identity` 拒绝非本次实例的登录/写入。E2E 模块按业务域分组（基础数据、业务单据、资金费用、收件流程、账簿报表、税务、系统巡检、巧游回放），支持域名别名（base/bills/funds/intake/books/tax/system/qiaoyou）和模块级并行。
- **pytest 标记**：`pytest.ini` 定义 `integration`（需数据库）、`unit`（无外部依赖）、`golden`（回归快照）、`router_smoke`（路由冒烟 <30s）markers。
- **Playwright**：`frontend/playwright.config.js` 配合 `@playwright/test`，Chrome/Chromium 浏览器。

### 3.5 CI 流水线（`.github/workflows/test-isolation.yml`）
- 触发条件：`push` 仅对 `master`，`pull_request` 全分支，以及 `workflow_dispatch`。
- 环境：`windows-latest`，Python 3.11（缓存 `backend/requirements.txt`、`tests/requirements-isolation.txt`），Node 22（缓存 `frontend/package-lock.json`）。
- 步骤顺序：安装依赖 → `python -m unittest discover -s tests/launcher`（实例/助手/浏览器隔离）→ 引导探针 + AI Gateway + Security Middleware → 前端 `instanceConnection.test.js` → 一组 integration 用例 → 库存真相源/资产税 → 旧资产税额/冲红 → Playwright E2E（PowerShell 收集失败现场到 `e2e-artifacts`）→ 真实业务待办 + 产品验收 → 前端 DashboardTodo 单元测试。
- 并发：`concurrency.group` + `cancel-in-progress: true` 避免重复构建。

### 3.6 数据库迁移
Alembic 位于 `alembic/`，`alembic.ini` 指向 `script_location = %(here)s/alembic`，`sqlalchemy.url` 占位符由用户维护；未启用 post_write_hooks（black/ruff 钩子被注释掉）。

## 4. 约定与约束

- **构建入口约定**：仓库根的一键构建只通过 `python build.py` 执行，该脚本负责前端 npm build、数据库模板生成、PyInstaller 打包和安装脚本生成（见 `build.py` docstring 与 `run_pyinstaller`/`create_installer` 实现）。
- **依赖声明分离**：后端依赖在 `backend/requirements.txt`，CI 额外测试依赖在 `tests/requirements-isolation.txt`，两者分别作为 pip cache key（见 workflow 的 `cache-dependency-path`）。
- **前端构建产物**：Vite 产物固定落 `frontend/dist`，`build.py` 明确断言该目录存在，否则退出码 1。
- **PyInstaller 产物路径**：最终 exe 必须位于 `dist/进销存管理系统/进销存管理系统.exe`，否则 `build.py` 报错退出。
- **测试分组枚举受保护**：`scripts/run_isolated_backend_tests.py` 显式白名单 `GROUPS = ('unit', 'invariants', 'golden', 'integration', 'transaction', 'e2e', 'isolation', 'launcher')`，传入未知组会 `parser.error`。
- **E2E 域名别名限制**：一次只能传一个域名，多个域名或混用 spec 名会抛出解析错误（见 `scripts/run_isolated_browser_tests.py` 的 `parser.error`）。
- **实例身份校验**：E2E 脚本通过 `require_matching_identity(manifest['identity'], payload)` 校验健康接口返回的实例 ID，非本次测试实例的请求会被拒绝（见 `wait_for_identity`）。
- **pytest 过滤**：`pytest.ini` 设置 `testpaths = tests`，忽略 `.git`、`__pycache__`、`.venv`、`.hypothesis`，并将 `DeprecationWarning` 过滤掉。
- **CI 平台约束**：所有流水线 job 固定在 `windows-latest`，因为桌面安装器（tkinter + PowerShell + NSIS）依赖 Windows 环境。
- **版本管理**：根 `package.json` 与 `frontend/package.json` 版本号均为 `1.0.0`，未见自动递增逻辑；发布版本由人工维护。