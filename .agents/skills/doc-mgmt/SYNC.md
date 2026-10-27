# 代码变更同步（SYNC）

> 代码改了，不等于所有文档都要改。只写给“因为这次变更需要调整行为”的读者。

## 一、提取变更

```bash
git diff --stat HEAD
git diff HEAD
```

先分清“内部重构”和“对外行为变化”。前者多数文档不用写，后者才需要。

## 二、变更分类

| 变更类型 | 判别 | 文档动作 |
|---|---|---|
| 新文件 | untracked / `A` | catalog 新增条目；snapshot 新增章节 |
| 删除 | `D` | catalog 移除引用；查入链 |
| 重构 | 签名变更、参数重塑 | reference 更新；snapshot 重验 |
| Bug 修复 | 逻辑修正 | 涉及 BR 则更新 BR 章节 |
| 新功能 | 新函数/类/引擎/API | catalog + snapshot + reference |
| 新 BR | 业务规则、税务政策 | `CONTEXT.md` + 会计实务 + 业务因果链 |

## 三、模块 → 文档映射

拿着变更文件找映射，然后**逐个文档问：这个读者需要知道吗？**

```
backend/models.py, models_finance.py
  → CONTEXT.md, docs/架构/架构参考.md, docs/架构/数据因果链.md,
    docs/业务/功能模块说明.md, docs/架构/单一真相源原则.md

backend/engine_*.py
  → docs/业务/会计实务.md, docs/架构/单一真相源原则.md, CONTEXT.md
  ⚠️ 内部重构 API 不变 → .agents/skills/finance-agent/SKILL.md 不写

backend/policy/*.py
  → CONTEXT.md (BR), docs/业务/会计实务.md, docs/业务/业务因果链.md

backend/commands/*.py
  → .agents/skills/finance-agent/SKILL.md, docs/架构/数据因果链.md,
    docs/业务/会计实务.md

backend/crud/finance/*.py
  → docs/业务/会计实务.md, docs/架构/单一真相源原则.md, CONTEXT.md

backend/utils/*.py
  → docs/业务/功能模块说明.md, docs/架构/单一真相源原则.md, CONTEXT.md

backend/routers/*.py
  → .agents/skills/finance-agent/SKILL.md, docs/INDEX.md,
    docs/架构/文件索引.md

backend/domain/*.py
  → docs/业务/功能模块说明.md, CONTEXT.md, docs/业务/会计实务.md

tests/*.py
  → docs/规范/测试规范.md

frontend/src/**/*.vue
  → docs/规范/前端规范.md, docs/业务/功能模块说明.md
```

映射是起点，不是清单。每一条都要落到“读者是否需要调整行为”。

## 四、按读者粒度写

| 文档 | 读者 | 只写什么 |
|---|---|---|
| `CONTEXT.md` | 开发 Agent（每次启动必读） | BR 一字不差，架构约束精确 |
| `.agents/skills/finance-agent/SKILL.md` | 记账 Agent（每次操作必读） | API 参数、流程、规则；不写引擎内部实现 |
| `docs/业务/会计实务.md` | 人 | 解释为什么，不罗列改了什么 |
| `docs/业务/业务因果链.md` | 人 + Agent | 因果链正确，不要 API 级细节 |
| `docs/业务/功能模块说明.md` | 人（快速了解） | 新增模块要列，内部重构不写 |
| `docs/架构/单一真相源原则.md` | 开发 Agent（审计时） | 字段映射、读写权限精确 |
| `docs/INDEX.md` | 找文档的人 | 一条文档一行，一句话说用途 |
| `docs/架构/文件索引.md` | 找代码的人 | 文件位置与职责，不复制业务规则 |

### 更新前先三问

一个代码变更影响范围多大，不等于文档更新范围多大。引擎内部重构、函数签名变了——跟记账 Agent 没关系，它调的是 API；API 没变就别往它手册里塞。

**反模式**：看到一个变更“很重要”，就同步到所有文档。结果每份文档都膨胀、每个读者都读到无关内容。

**正确做法**：拿着变更逐个文档问——这个读者需要因为这次变更调整行为吗？不需要 = 不写。

| # | 问题 | 倾向 |
|---|---|---|
| 1 | 这份文档是给谁看的？开发 Agent？记账 Agent？人？ | 不是给这个人看的 → 一个字都别塞 |
| 2 | 这个读者需要因为这次变更调整行为吗？ | 不需要 → 不写 |
| 3 | 这次更新值得花 token 吗？每次启动都读的东西，塞进去就永远在消费 | 不值得 → 写进 commit message |

### 同一变更，不同读者

`engine_tax.py` 附加税减半改为读 `surcharge_halved`：

| 读者 | 要不要写 | 写什么 |
|---|---|---|
| 开发 Agent（`CONTEXT.md`） | 写 | BR-25：`income_type` → `Account.surcharge_halved` |
| 记账 Agent（`.agents/skills/finance-agent/SKILL.md`） | 写 | §11：附加税减半不再跟所得税走，创建账本时独立配置 |
| 人类开发者（`docs/业务/会计实务.md`） | 写 | §3.2：原因和背景 |
| `docs/规范/测试规范.md` | 不写 | 跟测试无关 |
| `docs/业务/功能模块说明.md` | 不写 | 引擎没新增，只是改了内部逻辑 |

### 不更新的代价

1. Agent 读旧文档 → 按错误规则决策 → 写出 bug。
2. 新人读旧文档 → 理解偏差 → 在别处重复同样的错。
3. 多份文档互相矛盾 → 不知道该信哪一个。

## 五、一致性检查

同一个事实，在所有需要它的文档中描述一致：

- [ ] 新 BR 在 `CONTEXT.md` / `docs/业务/会计实务.md` / `docs/业务/业务因果链.md` 中都有？
- [ ] `docs/INDEX.md` 覆盖所有 `docs/` 下现行 `.md`（含子目录）？
- [ ] `CONTEXT.md` 目录树包含所有新增模块？
- [ ] `docs/业务/功能模块说明.md` 的表格覆盖所有新增模块？
- [ ] `.agents/skills/finance-agent/SKILL.md` 覆盖新增 router（但不要写引擎内部实现）？
- [ ] `docs/规范/测试规范.md` 列出新增测试文件？
- [ ] 被修改文档的 footer 日期已更新？
- [ ] 合并前跑 `python .agents/skills/doc-mgmt/scripts/check_links.py`？

## 六、报告格式

```
## 变更
| 文件 | 模块 | 类型 | 哪些读者需要知道？ |

## 逐文档
### docs/业务/会计实务.md → 读者: 人
- [x] 需要写 A — 原因
- [ ] 不需要写 B — API 没变，跟这个读者无关

## 一致性
- [x] BR-XX 在三份文档中一致
- [x] INDEX 已收录新文档
```

## 七、常见误写

| 误写 | 后果 | 正确做法 |
|---|---|---|
| 引擎内部重构写进记账 Agent 手册 | Agent 读到无关实现，token 浪费 | 只写 API 行为变化 |
| 业务规则只改一份文档 | 三份文档互相矛盾 | CONTEXT + 会计实务 + 业务因果链同步 |
| 新文档不登记 INDEX | 下一个读者找不到 | 先登记归属，再写正文 |
| 把历史方案当现行规则更新 | 读者按废弃方案决策 | 现行内容进权威，历史只留链接 |
| 改了文档路径不跑链接检查 | 搬迁后一片断链 | 搬完立刻 `check_links.py` |
