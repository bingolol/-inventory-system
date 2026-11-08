"""personal_advance_repayments.advance_id 放开非约束迁移。

待分配偿还形态下 advance_id 为空（尚未指定冲哪张垫付单），SQLite 不支持
ALTER COLUMN 去掉 NOT NULL，按模型 DDL 重建表并原样搬运存量行；幂等启动检查。
"""
from sqlalchemy import inspect
from sqlalchemy.schema import CreateTable, CreateIndex

TABLE = "personal_advance_repayments"
NEW_TABLE = "personal_advance_repayments_new"


def run(engine, Base):
    if engine.dialect.name != "sqlite":
        return
    inspector = inspect(engine)
    if not inspector.has_table(TABLE):
        return
    old_columns = inspector.get_columns(TABLE)
    advance_id = next((c for c in old_columns if c["name"] == "advance_id"), None)
    if advance_id is None or advance_id["nullable"]:
        return

    from models import PersonalAdvanceRepayment

    table = PersonalAdvanceRepayment.__table__
    ddl = str(CreateTable(table).compile(engine))
    ddl = ddl.replace(f"CREATE TABLE {TABLE} ", f"CREATE TABLE {NEW_TABLE} ", 1)
    column_list = ", ".join(c["name"] for c in old_columns)
    copy_sql = (
        f"INSERT INTO {NEW_TABLE} ({column_list}) "
        f"SELECT {column_list} FROM {TABLE}"
    )
    index_ddls = [str(CreateIndex(index).compile(engine)) for index in table.indexes]

    raw = engine.raw_connection()
    try:
        connection = raw.driver_connection
        previous_isolation = connection.isolation_level
        connection.isolation_level = None
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=OFF")
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute(ddl)
            cursor.execute(copy_sql)
            cursor.execute(f"DROP TABLE {TABLE}")
            cursor.execute(f"ALTER TABLE {NEW_TABLE} RENAME TO {TABLE}")
            for statement in index_ddls:
                cursor.execute(statement)
            violations = cursor.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(f"repayment_unallocated 外键校验失败: {violations[:5]}")
            cursor.execute("COMMIT")
        except Exception:
            try:
                cursor.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()
            connection.isolation_level = previous_isolation
    finally:
        raw.close()
    print("[RepaymentUnallocated] personal_advance_repayments 已重建（advance_id 可空，支持待分配偿还）")