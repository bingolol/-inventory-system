# ⚠️ DANGEROUS — 高危数据操作脚本隔离区

本目录脚本会**直接修改或清空数据库**，仅供紧急恢复/重置场景手动使用。

## 禁止事项

- ❌ 不得被任何自动化流程（CI/调度/MCP/agent）调用
- ❌ 不得在未确认目标数据库与备份的情况下执行
- ❌ 生产数据操作前必须先做独立文件备份

## 清单

| 脚本 | 危险性 |
|------|--------|
| `clear_qiaoyou.py` / `_cleanup_qiaoyou.py` | 清空/删除巧游账本业务数据 |
| `recover_deleted_moves.py` | 从审计日志恢复已删除凭证（写库） |
| `restore_from_audit.py` | 按审计日志回写数据库（写库） |
| `map_and_restore.py` / `map_lost_found.py` / `inspect_lost_found.py` | 备份映射与数据恢复（写库） |
| `search_deleted_data.py` | 检索已删除数据（只读，但属恢复流程入口） |

> 注意：`qiaoyou_sim/reset_and_run_all.py` 会重置模拟数据后全量重跑，
> 保留在 sim 套件内，执行前同样需要确认目标环境。
>
> 账号密码重置不在本目录：见 `backend/scripts/auth_admin.py`（支持交互输入或
> 一次性随机临时密码，重置后强制改密并吊销会话）。
