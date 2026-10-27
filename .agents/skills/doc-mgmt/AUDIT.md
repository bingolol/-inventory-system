# 审计清理（AUDIT）

> 审计的目的不是“同步一下”，是判断这份文档还有没有用、该不该留、留着会误导谁。

## 一、先克制：不给不该看的人看

一个代码变更影响范围多大，不等于文档更新范围多大。引擎内部重构、函数签名变了——跟记账 Agent 没关系，它调的是 API；API 没变就别往它手册里塞。

**反模式**：看到一个变更“很重要”，就同步到所有文档。结果每份文档都膨胀、每个读者都读到无关内容。

**正确做法**：拿着变更逐个文档问——这个读者需要因为这次变更调整行为吗？不需要 = 不写。

### 更新前先三问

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

## 二、doc-type 头部

```yaml
---
doc-type: catalog     # 目录索引 — 代码变则更新
doc-type: snapshot    # 代码快照 — 代码变则重验
doc-type: reference   # 参考/约定 — 不需同步但应保持准确
---
```

| 状态 | 动作 |
|---|---|
| 缺失 | 补头部 |
| `catalog` 过期 | 必须更新 |
| `snapshot` 过期 | 重验受影响章节 |
| `reference` | 检查准确性，不强制同步 |

应用规则：

- `docs/INDEX.md`、`docs/架构/文件索引.md` → `catalog`
- `docs/架构/数据因果链.md` → `snapshot`
- 其余文档 → `reference`

## 三、盘点

```bash
git ls-files 'docs/**/*.md' 'docs/*.md'
python .agents/skills/doc-mgmt/scripts/check_links.py
```

交叉核对：

- `docs/INDEX.md` 是否覆盖所有现行文档。
- `docs/架构/文件索引.md` 的文档区是否只留指针（不重复清单）。
- 每份文档是否有 `doc-type`。
- 历史区是否混入了现行文档。

## 四、分类

| Class | 标签 | 说明 |
|---|---|---|
| A | **Active** | 有索引/交叉链接，内容准确 |
| B | **Stale** | 仍被引用但过期——更新，不删 |
| C | **Historical** | 有记录价值但不再是现行依据 |
| D | **Orphaned** | 没有索引或交叉链接引用 |
| E | **Superseded** | 已被新文档取代——先查入链再处理 |

## 五、删除决策

| Class | 默认 | 保留条件 |
|---|---|---|
| C | **删除**（Git 保留历史） | 合规/审计要求 |
| D | 问 bigboss | 外部链接或唯一内容 |
| E | 确认无入链后删除 | 先改链接，再删 |
| B | 不删 | 更新到准确 |

删除前必须回答：**删掉后，谁会在什么场景下失去什么？** 答不上来才删。

## 六、交叉引用健康

- 断链（文件、锚点）。
- 中文乱码（PUA 字符）。
- 指向已删除文件/章节的旧引用。
- `INDEX.md`、`文件索引.md` 漏项。
- 缺 `doc-type`。
- 正文提到已不存在的实体（字段、接口、模块）。

## 七、编码问题检测与修复

```python
def file_is_healthy(filepath):
    with open(filepath, 'r', encoding='utf-8') as f:
        text = f.read(5000)
    pua = sum(1 for c in text if '\ue000' <= c <= '\uf8ff')
    return pua < 5
```

修复用 Python 直接读写 UTF-8，绕开终端编码：

```python
from pathlib import Path
path = Path('docs/xxx.md')
text = path.read_text(encoding='utf-8')
path.write_text(text.replace(old, new), encoding='utf-8', newline='')
```

## 八、报告格式

### 审计

```
### [文件] — [Class] — [doc-type] — [读者]
- 过期？是/否
- 可删？是/否
- 删除损失：高/中/低
- 动作：保留/更新/删除
```

### 代码变更同步

见 [SYNC.md](SYNC.md) 的报告格式。

## 九、文档腐烂速度

| 类型 | 速度 | 原因 |
|---|---|---|
| API routes / 文件索引 | 快 | 端点常变 |
| 调用链 / 因果链（snapshot） | 快 | 每次重构重验 |
| 功能模块说明 | 中 | 新模块才变 |
| 业务规则（BR） | 慢 | 已确认少变 |
| 编码规范 | 慢 | 稳定 |

审计频率跟着腐烂速度走：快变的每次代码变更后看，慢变的季度或大版本前看。
