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

运行前后端响应读键契约（`tests/unit/test_api_response_keys.py`，也包含在
`quick/full`）前须先执行 `cd frontend && npm ci`，以使用锁定的 Vue/Babel AST
测试工具。不再以正则猜读键；缺 Node 或锁定依赖时该门禁明确失败并提示安装，
不会跳过。其他单独后端业务用例未引入此环境依赖。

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

只复制程序，不会复制账本。首次验收必须选新建的独立工作区，不能直接对已有正式账库双击新版；在确认升级及前向承接流程前，保留旧程序、旧工作区、最终备份。目标机的新空账只在首次设置时建立。
若要在同一台 Windows 电脑由外部 AI 客户端使用 stdio MCP，不再只靠 EXE 路径或工作区环境变量取得数据权限。请正常登录新版桌面应用：

1. 在左侧明确选择目标账本，进入「管理维护 → AI 助手连接」。
2. 连接新助手，填写客户端名称，默认只读。只有明确需要时才授权可申请写入；这不是批准任何一笔具体账务。申请先保持待批准状态。
3. 本人核对账本、客户端及权限，输入页面一次性确认码（5 分钟内最多 5 次）。服务端核实后才授权。不要把确认码、网页登录密码或访问令牌交给 AI。
4. 此开发阶段尚未交付对外部客户端可直接使用的安全启动配置。申请/本人批准/撤回并不代表外部客户端连接完成。页面不提供启动路径或配置输出，不根据旧路径猜测、不手工传网页令牌。完整真实宿主配对和续期须待后续安全交付与本机验收；这是正式上线阻断，不能当作助手功能已通过。
5. 已具备真实授权的宿主须先核对服务器实际实例和授权账本，只能访问此次明确的范围。助手连接的读/写权限不替代任何正式业务确认；本人可在「AI 助手连接」中撤回授权。

设备配对秘密由 Windows 当前 OS 用户的 DPAPI 保护，存放在本机独立控制目录，不进入账本备份、配置、剪贴板或原件。它不能防御以同一个 OS 身份运行的恶意进程；只为本人可信客户端配对。复制单文件程序或业务备份到另一台电脑不会复制有效配对授权；换电脑、恢复批次或权限撤回后重新通过上述界面核验。不要尝试手动复制加密凭据、长期使用网页令牌或绕过服务器授权。

上面的冒烟脚本将单文件 EXE 复制到独立测试目录，建立合成账及一次真实、可撤销的只读合成设备授权，验证本地服务、首页、MCP 握手/授权前拒绝、正确授权账本查询、撤回后拒绝和重启同一实例，不执行真实账务。设备秘密只由标准 Windows 当前用户保护存储；脚本撤回自己创设的测试授权，不产生或输出任何真实宿主配置。脚本还不能证明无 WebView2 的干净 Windows、断开外网以及内嵌窗口 DOM 完整渲染，仍须用户本人操作验证。具体固定版来源见 [微软 WebView2 分发说明](https://learn.microsoft.com/zh-cn/microsoft-edge/webview2/concepts/distribution)。

> 若 PyInstaller 报 `missing module`，在虚拟环境中安装缺失包，或将其加入 `inventory.spec` 的 `hiddenimports`。

### 已有账库的升级与回退（含免安装版）

**仅更换 EXE 不会迁移原账库。** 旧程序与新程序绝不能共享活动账库。先关闭使用同一数据位置的桌面、后台及 AI 助手，保留原程序及最后业务之后的真实备份。新建一个与原工作区无关的独立副本，只在副本执行目标版本批准式离线恢复与封印。不得直接运行旧版的源码初始化命令、`更新系统.bat`、普通启动器或手动覆盖当前数据库来升级已有正式账库。

权威操作、源备份/原件摘要核验、确认副本与恢复代际、正式启动及回退边界：见 [账本身份与离线升级](docs/规范/账本身份与离线升级.md)。该流程要求新独立目标；不是把历史备份重新覆盖活动账套。在目标库核对库存、银行、应收应付、凭证、原件、登录及审批等项目之前，不批准启用。若尚未写入新业务，可保留并回到未动的旧程序/旧工作区；若新版已经写入新业务，不得覆盖丢失新事实，须前向承接并由本人核准。正式恢复实测及实际新旧 EXE 拒绝/启用须另行验证。旧程序不一定自行识别新库的所有限制，操作隔离仍不可少。

---

## 🤖 AI Agent 使用手册

本系统为 AI Agent（Claude / GPT / GLM 等）提供**完整的 REST API 操作能力**。所有记账操作都应通过 API 完成，禁止用文本/表格/笔记替代。

账本数据 HTTP 读写须从经授权的账本列表核对数字号与不可变代际，并携带 `X-Account-ID`、`X-Ledger-UID`、`X-Ledger-Revision`、`X-Ledger-Grant`；网页写入另带实例、登录凭证及 `X-Operator: user`。已完成本机明确配对的 MCP 先用 `get_connection_context` 发现目标，再在 `set_current_account` 传 `account_id`、`instance_id`、`ledger_uid`。缺代际或错配时先核对旧请求，不自动补头重试。详见 [账本身份与离线升级](docs/规范/账本身份与离线升级.md)。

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
