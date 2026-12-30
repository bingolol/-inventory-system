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

### 已有账库的升级与回退（含免安装版）

**仅更换 EXE 不会迁移原账库。** 打包版启动时会校验表、列、视图和单据写保护触发器；结构不匹配就拒绝启动，不会悄悄补齐。新版空模板只用于首次建库，不得覆盖有业务记录的旧库。

1. 先用仍能正常运行的旧版生成并下载热备份，记录余额、往来及凭证等核对依据；保留旧程序和备份。随后关闭旧应用和使用同一工作区的 MCP/后台服务，确认没有其他进程写入该账库。最终备份之后不得再办理新业务；如果还有写入，必须重新制作包含最后一笔业务的最终备份。
2. 在另一个目录解出备份（例如 `D:\升级副本\进销存账库`），确保其中已有 `inventory.db`，并保留相应的 `uploads`、`pdfs` 等附件目录。若改用停机后的工作区整体副本，必须保留数据库及尚存在的 WAL 等伴随文件，不能只拷贝仍在使用的数据库主文件。原工作区和旧版备份保持原样。
3. 在已安装 Python 3.11 和 `backend/requirements.txt` 依赖的**目标版本源码目录**中，对刚创建的升级副本运行下面的命令。它调用项目已有的源码模式初始化/迁移入口 `backend/database.py: init_db()`，不启动业务服务、不需要修改打包版的校验政策。示例路径必须换成自己的**副本**；绝不要指向现用、默认工作区或空目录。

```powershell
# 从目标版本的项目根目录运行；先亲自确认这里是升级副本，不是现用账库。
$copy = (Resolve-Path -LiteralPath 'D:\升级副本\进销存账库').Path
if (-not (Test-Path -LiteralPath (Join-Path $copy 'inventory.db') -PathType Leaf)) {
    throw '升级副本没有 inventory.db，停止'
}
$defaultSource = (Resolve-Path -LiteralPath '.\\backend').Path
$defaultPackaged = Join-Path $env:APPDATA '进销存管理系统'
if ($copy -eq $defaultSource -or $copy -eq $defaultPackaged) {
    throw '不能迁移默认工作区；请选择另外建立的副本'
}
if ($env:INVENTORY_WORKSPACE -and (Test-Path -LiteralPath $env:INVENTORY_WORKSPACE)) {
    if ($copy -eq (Resolve-Path -LiteralPath $env:INVENTORY_WORKSPACE).Path) {
        throw '不能把当前指定工作区当升级副本，请另建目录'
    }
}
$previousWorkspace = $env:INVENTORY_WORKSPACE
try {
    $env:INVENTORY_WORKSPACE = $copy
    Push-Location -LiteralPath .\backend
    try {
        @'
import os
import sqlite3
from contextlib import closing
from pathlib import Path

expected = Path(os.environ["INVENTORY_WORKSPACE"]).resolve() / "inventory.db"
if not expected.is_file():
    raise RuntimeError("升级副本数据库不存在")
import workspace
if workspace.is_frozen() or Path(workspace.get_db_path()).resolve() != expected:
    raise RuntimeError("不是指定的源码模式升级副本")
import database

try:
    workspace.ensure_workspace()
    database.init_db()
    database.verify_schema_matches_models(database.get_engine())
finally:
    database.get_engine().dispose()

with closing(sqlite3.connect(expected.as_uri() + "?mode=ro", uri=True)) as db:
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise RuntimeError("数据库完整性校验未通过")
    if db.execute("PRAGMA foreign_key_check").fetchall():
        raise RuntimeError("数据库外键校验未通过")
print("升级副本通过新版结构、完整性和外键校验")
'@ | python -B -
        if ($LASTEXITCODE -ne 0) { throw '升级检查失败，不要切换账库' }
    } finally {
        Pop-Location
    }
} finally {
    $env:INVENTORY_WORKSPACE = $previousWorkspace
}
```

4. 校验成功后仍须用目标版本在**副本**中核对原单、库存、银行余额、往来款、已过账凭证及附件。只有读回结果符合原业务事实、能正常建立新版备份，才可决定切换工作区。启动新版应用及其 MCP 时都明确绑定这份已迁移的副本（同一个 `INVENTORY_WORKSPACE`）；上面一次性迁移命令不会自动更改后续启动配置。
5. 若迁移、启动或核对失败，停止切换，使用保留的旧程序和旧工作区/旧备份继续原流程。不要用旧程序写入已迁移的数据，也不要拿空模板替换旧数据。若新版已经发生后续业务写入，不能简单用旧备份覆盖丢掉这些记录，应先核对并安排回退。

兼容性边界：旧版备份可以是完整的 SQLite 快照，但只要缺少新版要求的结构或触发器，就不能作为新版的合格备份，也不能直接交给新版 EXE 启动。应先按上面方法迁移副本再校验；旧备份仍保留作旧版本回退依据。源码目录附带的 `更新系统.bat` 通过运行 `python main.py` 走源码自动迁移，但不会为用户挑选升级副本，不应不经确认直接运行它来迁移实际工作区。

本轮迁移验证范围：从此前 `3a481f61` 版本的空模板及该版本正常业务接口生成的合成账库热备份，分别迁移到新增写保护的结构；后一份已核对所有表的行数、收付款/库存/凭证/核销明细、余额和完整性，旧备份保持原样。验证了源码迁移和打包模式所调用的结构检查，不是实际打包 EXE 的完整安装验证，也不代表所有更早版本或所有真实历史账库均已覆盖。真实升级必须逐账复核。

---

## 🤖 AI Agent 使用手册

本系统为 AI Agent（Claude / GPT / GLM 等）提供**完整的 REST API 操作能力**。所有记账操作都应通过 API 完成，禁止用文本/表格/笔记替代。

账本数据 HTTP 读写须从经授权的账本列表核对数字号与不可变代际，并携带 `X-Account-ID`、`X-Ledger-UID`；网页写入另带实例、登录凭证及 `X-Operator: user`。MCP 先用 `get_connection_context` 发现目标，再在 `set_current_account` 传 `account_id`、`instance_id`、`ledger_uid`。缺代际或错配时先核对旧请求，不自动补头重试。详见 [账本身份与离线升级](docs/规范/账本身份与离线升级.md)。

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
