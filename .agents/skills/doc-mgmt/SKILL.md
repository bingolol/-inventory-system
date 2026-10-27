---
name: doc-mgmt
description: >-
  Organize, audit, and sync project markdown documentation. Designs a folder
  taxonomy and migrates docs without breaking links; finds stale, orphaned, or
  superseded docs and decides whether to delete; maps code changes to the docs
  that must change. Use when the user mentions doc audit, doc cleanup, stale
  docs, orphaned files, doc sync, update docs, docs reorg, docs folder
  structure, too many markdown files, 文档整理, 文档重组, 分类文件夹,
  文档太乱, or asks to review, move, or reorganize markdown files.
---

# Doc Management

> 文档不是仓库，是导航：让下一个读者在正确的位置找到唯一权威，然后做出正确决定。

## 先选一条路

| 你遇到的情况 | 走哪条 | 详细步骤 |
|---|---|---|
| 文档平铺、找不到、分类不清 | **布局重组** | [LAYOUT.md](LAYOUT.md) |
| 文档过期、孤儿、重复、该不该删 | **审计清理** | [AUDIT.md](AUDIT.md) |
| 代码改完，不知道哪些文档跟着改 | **代码同步** | [SYNC.md](SYNC.md) |

三条路共用下面的底线和验收；先读完本节，再进具体文件。

## 五条底线

1. **一类内容一个权威**：其他位置只留“一句话 + 指针”，不复制。
2. **只写当前有效内容**：被取代的进 `docs/历史/`，演进过程进 ADR 或 Mnemon。
3. **根目录只做入口**：`docs/INDEX.md` 留根，其余文档按主题下放。
4. **搬迁是重构**：链接、代码常量、测试断言一起改；链接检查 0 错才算完。
5. **可运行性优先于整齐**：被代码/测试直接引用的非文档资产不强行搬。

## 动笔前先三问

1. 这份文档的下一个读者是谁？
2. 他在什么场景下读它？
3. 读完会比现在多知道什么、少误解什么？

答不上来 = 不需要改这份文档。同一个变更，只写给需要调整行为的读者。

## 快速验收

```bash
python .agents/skills/doc-mgmt/scripts/check_links.py
```

默认范围是根目录 Markdown + `docs/` + `.agents/skills/`（含本技能自身）。别的项目目录不叫 `docs/` 时用 `--scope doc` 换前缀，`--all` 扫全仓，`--no-git` 走目录遍历。

- [ ] 链接检查 `errors: 0`（`.gitignore` 排除的历史证据文件单独判断，不盲删链接）
- [ ] `docs/INDEX.md` 覆盖所有现行文档
- [ ] 旧路径 0 残留：`git grep -F "docs/旧路径"`（历史区正文除外，那里是叙述，按规矩保留）
- [ ] 直接读取 `docs/` 的测试通过（如 `tests/unit/test_knowledge_rules_36.py`）
- [ ] 历史文档只修链接，不重写正文（正文里的旧路径是叙述，保留原样）
- [ ] 改过这两个脚本就跑 `pytest tests/unit/test_doc_mgmt_scripts.py -q`

## 文件地图

- [LAYOUT.md](LAYOUT.md) — 分类设计、搬迁流程、相对路径坑、并行 worktree
- [AUDIT.md](AUDIT.md) — doc-type、A–E 分类、删除决策、编码修复
- [SYNC.md](SYNC.md) — 变更分类、模块→文档映射、按读者粒度写
- [scripts/check_links.py](scripts/check_links.py) — 相对链接与锚点检查
- [scripts/reorg_docs.py](scripts/reorg_docs.py) — 按 `moves.json` 搬迁并重写引用

不适用：纯文案润色、代码架构设计、issue 分类；那些走对应技能。
