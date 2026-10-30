"""把 invoices.tax_rate_l1 从 NOT NULL 改为可空，支持多税率发票。

SQLite 不支持 ALTER COLUMN，必须重建表：新建 invoices_new、复制数据、
删除旧表、改名，再恢复索引。invoice_items / invoice_intakes 的外键仍指向
invoices 这个名字；重建期间关闭外键并在结束后用 foreign_key_check 验证。

没有迁移版本表，保留为幂等启动检查：这是 schema 演进，不是一次性数据修复
（开发规范 P4 只限定数据修复脚本）。旧库升级后列已可空，后续启动自然跳过。
"""
from sqlalchemy import Column, Integer, MetaData, Table, inspect
from sqlalchemy.schema import CreateTable

TABLE = "invoices"
NEW_TABLE = "invoices_new"
INDEXES = (
    "CREATE INDEX ix_invoices_id ON invoices (id)",
    "CREATE INDEX ix_invoices_account_id ON invoices (account_id)",
)


def run(engine, Base):
    """把 invoices.tax_rate_l1 从 NOT NULL 重建为可空；幂等，非 SQLite 跳过。"""
    if engine.dialect.name != "sqlite":
        return
    inspector = inspect(engine)
    if not inspector.has_table(TABLE):
        return
    columns = {column["name"]: column for column in inspector.get_columns(TABLE)}
    rate = columns.get("tax_rate_l1")
    if rate is None or rate["nullable"]:
        return

    from models import Invoice

    metadata = MetaData()
    # 仅用于解析 invoices.account_id 的外键目标，不创建这张占位表
    Table("accounts", metadata, Column("id", Integer, primary_key=True))
    new_table = Invoice.__table__.to_metadata(metadata, name=NEW_TABLE)
    new_table.c.tax_rate_l1.nullable = True
    ddl = str(CreateTable(new_table).compile(engine))
    column_names = [column.name for column in Invoice.__table__.columns]
    column_list = ", ".join(column_names)
    copy_sql = (
        f"INSERT INTO {NEW_TABLE} ({column_list}) "
        f"SELECT {column_list} FROM {TABLE}"
    )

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
            for statement in INDEXES:
                cursor.execute(statement)
            violations = cursor.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(f"invoice_line_tax 外键校验失败: {violations[:5]}")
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
    print("[InvoiceLineTax] invoices.tax_rate_l1 已改为可空（表重建）")
