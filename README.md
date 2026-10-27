---
doc-type: reference
---

# 进销存管理系统（Inventory System）

> 面向中小企业的全栈业务管理平台 —— 库存 · 采购销售 · 财务税务报表 · 个人流水，一站式记账。
>
> **职责范围**：安装、启动、打包等运行命令，AI Agent 操作铁律与文档导航的唯一权威（面向使用者）。
> **边界**：架构与业务规则看 [CONTEXT.md](./CONTEXT.md)；代码结构看 [docs/架构/CODE_WIKI.md](docs/架构/CODE_WIKI.md)；生产部署与回滚看 [docs/操作/生产环境部署指南.md](docs/操作/生产环境部署指南.md)；全部文档清单看 [docs/INDEX.md](./docs/INDEX.md)。命令变了先改本文，别处只放指针。

![Vue](https://img.shields.io/badge/Vue-3.4-42b883) ![FastAPI](https://img.shields.io/badge/FastAPI-0.110+-009688) ![SQLite](https://img.shields.io/badge/SQLite-sqlalchemy2-003b57) ![Python](https://img.shields.io/badge/Python-3.10+-blue) ![Platform](https://img.shields.io/badge/Platform-Windows-lightgrey)

---

## 目录

- [快速开始](#快速开始)
- [一键打包](#一键打包)
- [🤖 AI Agent 使用手册](#-ai-agent-使用手册)
- [环境变量](#环境变量)
- [测试](#测试)
- [文档导航](#文档导航)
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

- `dist/进销存管理系统` —— 应用主程序（exe + 资源）
- `dist/进销存管理系统安装包.exe` —— 单文件安装器（tkinter GUI）

> 若 PyInstaller 报 `missing module`，在虚拟环境中安装缺失包，或将其加入 `inventory.spec` 的 `hiddenimports`。

---

## 🤖 AI Agent 使用手册

本系统为 AI Agent（Claude / GPT / GLM 等）提供**完整的 REST API 操作能力**。所有记账操作都应通过 API 完成，禁止用文本/表格/笔记替代。

### 快速入门（30 秒上手）

```bash
# 1. 健康检查
curl http://localhost:8000/api/health

# 2. 确认账本（不确定时先问用户）
curl -H "X-Account-ID: 1" http://localhost:8000/api/accounts

# 3. 开一张销项发票（自动生成销售单；税额按票面填写，系统不推导）
curl -X POST http://localhost:8000/api/invoices/quick \
  -H "X-Account-ID: 1" \
  -H "X-Operator: ai" \
  -H "Content-Type: application/json" \
  -d '{"invoice_no":"20260001","direction":"out","invoice_type":"ordinary","amount_with_tax":113.00,"tax_amount":13.00,"tax_rate":0.13,"counterparty_name":"张三","seller_name":"日运办公","buyer_name":"张三","issue_date":"2026-10-27","items":[{"product_id":1,"quantity":2,"unit_price":50.00,"tax_rate":0.13}],"sale_order_action":"auto_create"}'
```

**必填请求头**：

| Header | 说明 |
|--------|------|
| `X-Account-ID` | 账本 ID（区分多套账，缺失返回 401） |
| `X-Operator: ai` | AI 请求标识（写入操作日志） |
| `Content-Type: application/json` | 写操作必需 |

### 完整手册（按需深入）

| 文档 | 内容 | 适用场景 |
|------|------|----------|
| 📇 **[docs/操作/模板/README.md](docs/操作/模板/README.md)** | API 操作模板 + 记账场景 + 字段速查 | **AI 按模板记账** |
| 📇 **[docs/规范/开发规范.md](docs/规范/开发规范.md)** | 开发流程 + 编码规范 + 反模式红线 | **改代码前必读** |
| 🧭 **[AGENTS.md](./AGENTS.md)** | 项目地图、稳定规则、工作入口 | Agent 接手本仓库时先读 |
| 🗂️ **[CONTEXT.md](./CONTEXT.md)** | 项目上下文 + 业务规则（BR） | 改业务逻辑前查已确认决策 |

**操作铁律**（详见 [`docs/操作/模板/README.md`](docs/操作/模板/README.md)）：

1. 必须调用 API 获取真实数据，禁止假设/编造
2. 所有记账走本系统 API，禁止用文本/表格替代
3. 所有请求必须带 `X-Account-ID` header
4. 先查后写（幂等创建，避免重复）
5. 发票录入优先用 `POST /api/invoices/quick`；税额按票面填写，系统不推导

### 默认账本

| 账本名称 | 代码 | 类型 |
|---------|------|------|
| 日运办公 | riyun | 公司 |
| 巧游电子科技有限公司 | qiaoyou | 公司 |
| 个人 | personal | 个人 |
| 李友桥个人流水账 | liyouqiao | 个人 |

> ID 可能变化，最终以 `GET /api/accounts` 返回为准。

---

## 环境变量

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

```bash
pytest
```

包含单元测试（`tests/unit/`）、集成测试（`tests/integration/`）、E2E 测试（`tests/e2e/`，基于 FastAPI TestClient + 真实 SQLite）。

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
