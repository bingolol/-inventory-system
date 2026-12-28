"""真相源流水表 SQLite 触发器（数据库级防护：不可变 + 行级约束）"""
import sqlalchemy

from posted_document_guards import (
    declared_triggers,
    _immutable_update_triggers as _immutable_update_triggers,
    _immutable_delete_triggers as _immutable_delete_triggers,
    _row_constraint_triggers as _row_constraint_triggers,
)


# 早期版本可能残留的命名变体，重建时一并清除，保证幂等
_LEGACY_TRIGGER_NAMES = [
    "trg_immutable_fixed_asset_depreciations",
    "trg_immutable_intangible_asset_amortizations",
]


def run(engine):
    triggers = declared_triggers()
    with engine.connect() as conn:
        # SQLite 不为 DDL 自动起事务。整组约束一次替换，安装失败仍保留原保护。
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        for legacy in _LEGACY_TRIGGER_NAMES:
            conn.execute(sqlalchemy.text(f"DROP TRIGGER IF EXISTS {legacy}"))
        for trg_name, sql in triggers:
            conn.execute(sqlalchemy.text(f"DROP TRIGGER IF EXISTS {trg_name}"))
            conn.execute(sqlalchemy.text(sql))
        conn.commit()
    print(f"[ImmutableTriggers] 已创建 {len(triggers)} 个触发器（不可变 UPDATE/DELETE + 行级约束）")
