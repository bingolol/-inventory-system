---
doc-type: reference
---


# Triage Labels

> **职责范围**：Issue 分类标签与五种 triage 角色映射的唯一权威。
> **边界**：Issue 操作命令看 [issue-tracker.md](./issue-tracker.md)。

The skills speak in terms of five canonical triage roles. This file maps those roles to the actual label strings used in this repo's issue tracker.

| Label in mattpocock/skills | Label in our tracker | Meaning                                  |
| -------------------------- | -------------------- | ---------------------------------------- |
| `needs-triage`             | `needs-triage`       | Maintainer needs to evaluate this issue  |
| `needs-info`               | `needs-info`         | Waiting on reporter for more information |
| `ready-for-agent`          | `ready-for-agent`    | Fully specified, ready for an AFK agent  |
| `ready-for-human`          | `ready-for-human`    | Requires human implementation            |
| `wontfix`                  | `wontfix`            | Will not be actioned                     |

When a skill mentions a role (e.g. "apply the AFK-ready triage label"), use the corresponding label string from this table.

Edit the right-hand column to match whatever vocabulary you actually use.

## 主线标签（并行实现的归属标记）

triage 角色回答「这张票能不能开工」，主线标签回答「这张票属于哪条并行线、由哪个会话实现」。一条主线 = 一个独立 worktree + 一个独立会话；成员票保留 open 与原 triage 标签，只额外挂主线标签。

| 主线标签 | 名称 | 核心需求（验收目标） | 独占落点 |
| -------- | ---- | -------------------- | -------- |
| `mainline-a-numbers` | A 算得对 | 报表数字不再静默错记（期初门禁、COGS、附加税属期、月结失败吞异常、缴款属期表达、脚本毁库与旧口令） | `backend/engine_journal.py`、`backend/accounting_guide/tax_modules.py`、`backend/commands/tax_declaration_commands.py`、`backend/routers/opening_balances.py`、`backend/routers/auth.py`、`backend/scripts/qiaoyou_sim/` |
| `mainline-b-lineage` | B 追得到 | 报表每一行能点到具体发票/费用类别（血缘锚点、版本固化落来源链、来源类型词汇收敛） | `backend/source_ref.py`、`backend/lineage/`、`backend/commands/report_version_commands.py`、`backend/services/report_labels.py`、`backend/enums.py` 的来源族成员 |
| `mainline-c-project` | C 归得进 | 项目成本进得了报表、进得了真实账本（台账页 + 垫付归集线 + 前端项目页） | `backend/commands/project_commands.py`、`backend/routers/projects.py`、`frontend/src/views/` 项目页 |
| `mainline-d-guards` | D 守得住 | 护栏管得住新写法、门禁不产假红、真相源存量清零 | `tests/guard/rules.py`、`tests/guard/allowlist.py`、`backend/events.py`、`backend/middleware/`、`backend/account_codes.py` |

跨线共用的文件（`backend/enums.py`、`docs/`、`frontend/src/api/`）由归属线独占改动；其他线需要同一文件的改动时，等归属线并入 master 后再在自己的分支上改，冲突由总指挥会话在合并时解。

