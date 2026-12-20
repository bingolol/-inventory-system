---
doc-type: reference
---

# 进销存管理系统（Inventory System）

> 面向中小企业的全栈业务管理平台 —— 库存 · 采购销售 · 财务税务报表 · 个人流水，一站式记账。
>
> **职责范围**：安装、启动、打包等运行命令，环境变量表，AI Agent 操作铁律与文档导航的唯一权威（面向使用者）。
> **边界**：架构与业务规则看 [CONTEXT.md](./CONTEXT.md)；代码结构看 [docs/架构/CODE_WIKI.md](docs/架构/CODE_WIKI.md)；生产部署与回滚看 [docs/操作/生产环境部署指南.md](docs/操作/生产环境部署指南.md)；全部文档清单看 [docs/INDEX.md](./docs/INDEX.md)。命令变了先改本文，别处只放指针。

![Vue](https://img.shields.io/badge/Vue-3.4-42b883) ![FastAPI](https://img.shields.io/badge/FastAPI-0.110+-009688) ![SQLite](https://img.shields.io/badge/SQLite-sqlalchemy2-003b57) ![Python](https://img.shields.io/badge/Python-3.10+-blue) ![Platform](https://img.shields.io/badge/Platform-Windows-lightgrey)

---

## 目录

- [快速开始](#快速开始)
- [一键打包](#一键打包)
- [🤖 AI Agent 使用手册](#-ai-agent-使用手册)
- [文档导航](#文档导航)
- [环境变量](#环境变量)
- [测试](#测试)
- [贡献与许可](#贡献与许可)

---

项目详情（技术栈、架构分层、目录结构、业务规则）请参见 [CONTEXT.md](./CONTEXT.md)。

## 快速开始

### 环境要求

- **Python 3.10+**（建议 3.10 / 3.11）
- **Node.js 18+**（含 npm）

### 1. 克隆仓库

```bash
git clone https://github.com/bingolol/-inventory-system.git
cd -inventory-system
```

### 2. 后端

```bash
# 创建并激活虚拟环境
python -m venv venv
# Windows (PowerShell)
.\venv\Scripts\Activate.ps1
# Windows (cmd)
venv\Scripts\activate.bat

# 安装依赖
pip install -r backend/requirements.txt
```

### 3. 前端

```bash
cd frontend
npm install
npm run build      # 构建生产产物到 frontend/dist
cd ..
```

### 4. 启动应用

**推荐：使用启动器（与打包后行为一致）**

```bash
python launcher.py
```

`launcher.py` 会自动选择 8000~8099 的可用端口（可用 `INVENTORY_PORT` 指定）、初始化工作区（`%APPDATA%\进销存管理系统`）、并在浏览器打开应用。

**调试模式：直接用 uvicorn**

```bash
cd backend
uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

访问 [http://localhost:8000](http://localhost:8000) 即可使用。

## 一键打包

仓库根目录的 `build.py` 串联：前端构建 → 数据库模板创建 → PyInstaller 打包 → 安装器生成。

```bash
# 确保前端已构建（frontend/dist 存在）
python build.py
```

产物：

- `dist/进销存管理系统/进销存.exe` —— 应用主程序（与同目录资源一起运行）
- `dist/进销存管理系统安装包.exe` —— 单文件安装器（tkinter GUI）

覆盖安装时保留「创建桌面快捷方式」，可刷新已有快捷方式的目标；使用解压版时，运行新目录中的「安装.bat」。数据目录不变。

### Windows 单文件免安装版

构建者：在 Windows x64 准备 Python 3.11 x64、Node.js、项目依赖和 PyInstaller 6；从微软下载并完整解压 **WebView2 Fixed Version x64**（不是 Evergreen 在线安装器）。
建议在独立的干净构建工作区执行；单文件命令会重新编译前端，避免打包过时的页面。

```powershell
python -m pip install -r backend/requirements.txt "pyinstaller>=6,<7" "pywebview>=6.1,<7"
python build.py --portable "C:\build-deps\Microsoft.WebView2.FixedVersionRuntime.<版本>.x64"
python scripts/smoke_portable_windows.py .\dist-portable\进销存.exe
```

只复制 `dist-portable/进销存.exe` 到另一台 Windows 10/11 x64 电脑即可尝试运行。目标机不需安装本项目、Python、Node.js 或另外下载 WebView2。
首次启动要解包完整浏览器运行时，需要本地临时磁盘空间，文件会比常规版大。固定版运行时不会自行滚动升级；更新程序时由构建者用微软的新固定版重新打包。
现有常规安装器仍由 `python build.py` 生成，两套产物目录独立。

只复制程序，不会复制账本。已有机器沿用 `%APPDATA%\进销存管理系统`（或原先显式指定的 `INVENTORY_WORKSPACE`）；新机器首次打开为空账，须按正常首次设置操作。换新版前先关闭旧窗口并备份账套。
若要在外部 AI 客户端使用 stdio MCP，首次打开后可从应用日志取得同工作区下的 `portable-mcp/<版本校验值>/inventory-mcp.exe` 路径；自定义工作区时，AI 客户端也须使用同一个 `INVENTORY_WORKSPACE`。桌面应用不会自行启动 MCP 或改变外部 AI 设置。

上面的冒烟脚本只读取复制后的单文件产物，另建测试数据目录验证本地服务、首页以及内置 MCP 的实际握手与工具列表，不调用写账；随后仍应在无 WebView2 的干净 Windows、断开外网，用该文件双击确认窗口能渲染。具体固定版来源见 [微软 WebView2 分发说明](https://learn.microsoft.com/zh-cn/microsoft-edge/webview2/concepts/distribution)。

> 若 PyInstaller 报 `missing module`，在虚拟环境中安装缺失包，或将其加入 `inventory.spec` 的 `hiddenimports`。

---

## 🤖 AI Agent 使用手册

本系统为 AI Agent（Claude / GPT / GLM 等）提供**完整的 REST API 操作能力**。所有记账操作都应通过 API 完成，禁止用文本/表格/笔记替代。

操作铁律、必填请求头（`X-Account-ID` / `X-Operator`）、默认账本、curl 快速入门、模板参数、危险操作确认与错误应对，全部见 **[docs/操作/模板/README.md](docs/操作/模板/README.md)**。

### 文档导航

| 文档 | 内容 | 适用场景 |
|------|------|----------|
| 📇 **[docs/操作/模板/README.md](docs/操作/模板/README.md)** | API 操作模板 + 记账场景 + 字段速查 | **AI 按模板记账** |
| 📇 **[docs/规范/开发规范.md](docs/规范/开发规范.md)** | 开发流程 + 编码规范 + 反模式红线 | **改代码前必读** |
| 🧭 **[AGENTS.md](./AGENTS.md)** | 项目地图、稳定规则、工作入口 | Agent 接手本仓库时先读 |
| 🗂️ **[CONTEXT.md](./CONTEXT.md)** | 项目上下文 + 业务规则（BR） | 改业务逻辑前查已确认决策 |

---

## 环境变量

> 本表是环境变量的唯一权威；[CODE_WIKI.md §7](docs/架构/CODE_WIKI.md#7-项目运行方式) 只保留启动硬约束等代码级说明。

| 变量 | 默认 | 说明 |
|------|------|------|
| `INVENTORY_PORT` | 自动 8000~8099 | 指定端口跳过自动检测 |
| `INVENTORY_WORKSPACE` | `%APPDATA%\进销存管理系统` | 自定义工作区根目录（优先级最高） |
| `CORS_ORIGINS` | localhost 白名单 | 追加允许的前端源（逗号分隔） |
| `SKIP_HARD_CONSTRAINTS` | — | 设为 `1` 跳过启动硬约束检查（仅调试） |
| `DEV` / `ENV` | — | 设为 `1` / `development` 启用 reload |

```bash
# Windows (cmd)
set INVENTORY_PORT=8080
# Windows (PowerShell)
$env:INVENTORY_PORT = '8080'
```

**工作区布局**：数据库 `inventory.db`、上传文件 `uploads/images`、日志 `app.log`、端口记录 `port.txt` 均位于工作区根目录。

## 测试

后端测试入口：`pytest`。测试分层（单元/集成/Golden/不变量/E2E）、前端测试命令与自检 L1–L5 详见 [docs/规范/测试规范.md](docs/规范/测试规范.md)。

## 文档导航

| 文档 | 内容 |
|------|------|
| [AGENTS.md](./AGENTS.md) | Agent 项目地图、稳定规则、工作入口 |
| [CONTEXT.md](./CONTEXT.md) | 项目上下文、技术栈、架构分层、业务规则 |
| [docs/INDEX.md](./docs/INDEX.md) | 完整文档索引 |
| [docs/架构/CODE_WIKI.md](docs/架构/CODE_WIKI.md) | 代码百科：架构、模块、关键类与函数、依赖 |
| [docs/操作/模板/README.md](docs/操作/模板/README.md) | 记账 API 操作模板 |
| [docs/规范/开发规范.md](docs/规范/开发规范.md) | 开发规范与反模式红线 |

## 贡献与许可

- 欢迎 Issue 与 PR：Fork → 新分支 → 添加/更新测试 → PR
- Issue 追踪：GitHub Issues (gh CLI)，详见 [`docs/agents/issue-tracker.md`](./docs/agents/issue-tracker.md)
- 仓库当前未包含 LICENSE 文件，发布前建议补充合适的许可证（如 MIT）

---

<p align="center">Built with Vue 3 · FastAPI · Element Plus</p>
