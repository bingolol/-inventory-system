---
doc-type: catalog
---

# Agent 技能目录

> 项目技能在 `.agents/skills/`（OpenCode 另有 `.opencode/skills/` 同名副本），全局技能在 `~/.agents/skills/`；用 `skill` 工具按名称加载，每个技能的说明已随工具注入，不需要在这里逐个记。
> 本文件只列项目独有、容易用错的四个。
> **职责范围**：项目独有技能（bs-diag / audit-truth-source / finance-agent / doc-mgmt）的触发场景与用法唯一权威。
> **边界**：技能正文在 `.agents/skills/` 各 SKILL.md；通用技能不在此列表；开发流程与审查技能的使用时机看 [AGENTS.md](../../AGENTS.md) §3。

| 技能 | 触发场景 | 何时用 |
|------|----------|--------|
| **bs-diag** | 资产负债表 / 利润表不平 | 按诊断手册排查日期过滤、跨期污染、Decimal 精度 |
| **audit-truth-source** | 报表读数可疑、怀疑绕过真相源 | 扫描代码查“报表读了静态字段而不是引擎实际成本”这类 bug；改完库存/税务流后排查下游读取 |
| **finance-agent** | 记账、录单、开票、月结 | 用自然语言完成采购/销售/发票/费用/资产/收付款/银行/库存/报表/月结/对账/税务核对等财务操作 |
| **doc-mgmt** | 文档整理、重组、审计、代码改后同步 | 建分类文件夹并搬迁、判断过期/孤儿文档、把代码变更映射到该改的文档 |

- 其余技能按描述直接用，清单见 `.agents/skills/` 与 `~/.agents/skills/` 目录。
- 技能用后静默复核；发现技能本身有问题，先问 bigboss 再改对应 SKILL.md。
- 技能加载失败必须停下并告知 bigboss。
