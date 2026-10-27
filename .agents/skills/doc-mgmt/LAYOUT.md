# 布局重组（LAYOUT）

> 目标不是“文件摆整齐”，而是让下一个读者不查索引也能找到唯一权威。

## 一、分类设计

### 判断标准

- 新文档 30 秒内能确定该放哪。
- 找一个主题不用先读 `INDEX.md`。
- 同一主题只有一份权威，其他位置只留指针。
- 根目录能一眼看出“入口在哪”。

### 现行目录模板

```
docs/
├── INDEX.md          # 唯一入口：目录结构 + 文档边界
├── 规范/              # 开发、测试、错误信息、前端、记忆系统运维
├── 架构/              # 架构参考、CODE_WIKI、文件索引、单一真相源、数据因果链
├── 业务/              # 业务因果链、会计实务、小企业会计准则、功能模块、知识规则库
├── 设计/              # 产品声明、开发续接、报税闭环、双保险、税务引导
├── 操作/              # 生产部署、Agent 操作模板
│   └── 模板/          # 模板脚本 + 模板说明（整目录，含 .py）
├── agents/            # issue-tracker、triage-labels、domain、agent_skills
├── adr/               # 决策记录
└── 历史/              # 已完成、被取代、只作审计依据
```

根目录例外：被测试直接引用的非文档资产留在 `docs/` 根，不强行搬。当前是 2 份报表模板 xls 和 `data_lineage.*` 图表产物。

### 分类规则

1. **按主题/职责分，不按格式、时间、作者分。**
2. 主题一层，最多两层（`操作/模板/`）；不要 `业务/财务/税务/2026/`。
3. 目录名用项目语言（中文）；`INDEX.md`、`agents/`、`adr/` 保持英文。
4. 每类 3–10 份最舒服；少于 3 份考虑合并，多于 15 份考虑再分。
5. `历史/` 不参与现行分类，只按任务/时间保留；现行文档不进历史区。
6. 目录名一旦定下，只增不改；改名成本远高于新建。

## 二、搬迁流程

### 0. 先判断值不值得搬

| 情况 | 动作 |
|---|---|
| 文档少于 10 份，分类已清楚 | 不搬，只更新 `INDEX.md` |
| 平铺 15 份以上，找文档靠搜索 | 搬 |
| 引用超过 100 处 | 单独排期，先出映射表给 bigboss 确认 |
| 主目录有并行会话在写 | 必须独立 worktree（见 §四） |

### 1. 盘点与引用扫描

```bash
# 现行文档清单（排除历史区）
git ls-files 'docs/*.md' 'docs/**/*.md' | grep -v '^docs/历史/'

# 旧文件路径引用
git grep -n -F "docs/旧文件.md"

# 旧目录引用
git grep -n -F "docs/旧目录"

# 代码、测试、配置里的文档路径
git grep -n -E "docs/[^ )\"']+\.md" -- '*.py' '*.yaml' '*.yml' '*.js' '*.ps1'
```

把引用分三类记下来：

| 类型 | 例子 | 处理 |
|---|---|---|
| Markdown 链接 | `[规范](开发规范.md)` | 按新旧位置重算相对路径 |
| 纯文本路径 | YAML `title`、注释、正文 | 字符串替换成新路径 |
| 代码/测试断言 | `tests/unit/test_knowledge_rules_36.py` | 同步改断言，跑测试 |

本项目的固定引用点，搬前逐个查：

- `AGENTS.md`、`CONTEXT.md`、`PRODUCT.md`、`README.md`
- `backend/data/knowledge_rules/accounts.yaml`（规则来源标题）
- `tests/unit/test_knowledge_rules_36.py`（5 份文档路径）
- `tests/unit/test_test_spec_guard.py`、`tests/invariants/test_error_channels.py`
- `scripts/check-frontend-conventions.ps1`、`frontend/playwright.config.js`
- `.agents/skills/*`、`.lingma/rules/*`

### 2. 出分类映射表

先写“旧路径 → 新路径”表，给 bigboss 确认。这是决策，不是事实，不要自己拍。

- 不确定的文档先留在原处或放 `设计/`，别硬塞。
- 目录映射（整目录搬）和文件映射分开写。
- 同目录的脚本、模板、图片要一起搬，不能只搬 `.md`。

### 3. 开独立 worktree

```bash
git worktree add ../inventory-system-docs -b docs/layout
```

- 一任务一 worktree；主目录只做集成与验收。
- 不碰别人未提交的文件；不在主目录执行 `git add -A`。
- 启动服务时用独立 `INVENTORY_WORKSPACE`，避免抢数据库和 8000 端口。

### 4. 写 moves.json

```json
{
  "moves": {
    "docs/旧文件.md": "docs/规范/旧文件.md",
    "docs/旧目录": "docs/操作/模板"
  }
}
```

- 键可以是文件，也可以是目录；目录键会搬走其下所有已入库文件。
- 显式文件映射优先于目录映射。
- 不要把目录搬进自身（脚本会拒绝）。

### 5. dry-run

```bash
python .agents/skills/doc-mgmt/scripts/reorg_docs.py \
  --moves moves.json --plan
```

检查四件事：

- 源路径全部存在且已入库。
- 目标路径没有同名文件。
- 引用计数符合预期：只有历史区还挂着旧路径是正常的（那里保留原文），其余为 0 才说明没有漏掉的隐藏引用。
- 受影响路径有没有未提交改动（有则 `--apply` 会拒绝）。

### 6. 执行

```bash
python .agents/skills/doc-mgmt/scripts/reorg_docs.py \
  --moves moves.json --apply
```

脚本顺序：读文本 → `git mv` → 重算 Markdown 链接 → 替换纯文本路径 → 删空目录。

`--allow-dirty` 只在确认受影响文件都是自己的改动时用；不要拿它绕过并行会话保护。

### 7. 验证

```bash
python .agents/skills/doc-mgmt/scripts/check_links.py
python -m pytest tests/unit/test_knowledge_rules_36.py tests/unit/test_test_spec_guard.py -q
git status --short
git diff --stat
```

- 链接检查 `errors: 0`（`.gitignore` 排除的证据文件单独判断）。
- 旧路径 0 残留（历史区正文除外）。
- 直接读 `docs/` 的测试通过。
- `git diff` 里只有 rename、路径改写、INDEX/AGENTS 版本行；出现正文改写要回退。

### 8. 收尾

1. 更新 `docs/INDEX.md`：目录结构表、分区标题、版本号与日期。
2. 更新 `AGENTS.md` 地图版本（如 v1.10 → v1.11）。
3. 只提交本次搬迁；提交后 `git show --stat` 核对文件数。
4. 等主目录空闲再合并；cherry-pick 后对比 tree hash。
5. 合并后在主目录再跑一次链接检查。
6. 清理 worktree。

## 三、相对路径：必须按新旧位置重算

这是搬迁最容易踩的坑。三种情况都要处理：

| 情况 | 例子 | 结果 |
|---|---|---|
| 源文件移动，目标没动 | `docs/a.md` → `docs/x/a.md`，链接 `../CONTEXT.md` | 深度变了，要改成 `../../CONTEXT.md` |
| 目标移动，源没动 | 文档里链接 `docs/旧文件.md` | 目标路径变，链接改 `docs/规范/旧文件.md` |
| 源和目标都移动 | 两者都在搬 | 用新位置重算相对路径 |

正确公式：

```python
new_link = relpath(mapped_target, dirname(new_source))
```

不要用字符串替换去凑 `../` 层数。最容易漏的是「源文件移动、目标没动」：源文件下沉后，指向上级的链接要跟着多退一层。

## 四、并行会话安全

- 独立 worktree + 独立分支；主目录只做合并和验收。
- 不执行 `git add`、`commit`、`stash`、`reset`、`checkout` 去动别人的文件。
- 合并前确认主目录 HEAD 是否前进；用具体 SHA，不用 `HEAD`。
- 主目录有会话在跑读取 `docs/` 的测试时，等它收工再合并——文档路径变化会让硬编码路径的测试短暂失败。
- 合并方式优先 cherry-pick：`git cherry-pick <本次提交>`，然后对比 `git show -s --format=%T` 与分支 tree 是否一致。

## 五、整目录、非文档资产与历史区

- **整目录搬**：`docs/操作/模板/` 含 `_client.py`、`verify_all_templates.py`、20 个模板脚本；只搬 `.md` 会留下断脚本。
- **非文档资产**：被 `tests/integration/test_report_template.py` 直接引用的 xls 留在根目录；先 `git grep` 确认引用再决定。
- **gitignore 的证据**：`*.log` 等被忽略的文件会让新克隆的链接检查报错。不要为了 0 错删链接；判断是补入库（脱敏后）还是改成纯文本。
- **历史区**：只修链接，不重写正文；历史文档的“旧路径”如果是叙述的一部分，保留原文并加当前路径指针。（`reorg_docs.py` 默认按 `docs/历史/` 判断，目录名不同时用 `--history-prefix` 指定；搬进历史区的文件同样受保护）
- **空目录**：搬完删除；Git 不跟踪空目录，但本地残留会干扰下一次盘点。

## 六、验收清单

- [ ] 旧路径 0 残留（文件、目录、代码、YAML 各查一遍；`docs/历史/` 正文除外，那里保留原文）
- [ ] `check_links.py` 报 `errors: 0`
- [ ] 代码/测试/配置引用全部指向新路径
- [ ] 直接读 `docs/` 的测试通过
- [ ] `docs/INDEX.md` 覆盖全部现行文档，分区标题与新目录一致
- [ ] 根目录只剩 `INDEX.md` + 已确认的例外资产
- [ ] `git diff` 只有 rename / 路径改写 / 索引更新
- [ ] worktree 已清理，分支已合并

## 七、反模式

- 只搬 `.md`，不搬同目录脚本和模板。
- 手改 `../` 层数，或只改链接不改代码常量。
- 用 `git add -A` 把并行会话的改动带进提交。
- 搬完不做链接检查，靠肉眼抽查。
- 为了“整齐”搬走测试直接引用的 xls/图片。
- 把历史文档正文按新结构重写一遍。
- 在共享工作区直接搬，边搬边被另一个会话提交打断。
