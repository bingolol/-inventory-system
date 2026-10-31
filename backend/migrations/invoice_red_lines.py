"""invoice_items 红冲行级关联迁移。

变更：
- 新增 original_invoice_item_id（自关联蓝票行，可空）
- 去掉 uix_invoice_item_product（允许红票同商品多行分别关联不同蓝票行）
- 新增 uix_invoice_item_original（每张红票同一原行只允许一行；NULL 不受限）

SQLite 不支持 ALTER COLUMN / DROP CONSTRAINT，重建表；幂等启动检查。
"""
from sqlalchemy import inspect
from sqlalchemy.schema import CreateTable

TABLE = "invoice_items"
NEW_TABLE = "invoice_items_new"
OLD_UNIQUE = "uix_invoice_item_product"
INDEXES = (
    "CREATE INDEX ix_invoice_items_id ON invoice_items (id)",
    "CREATE INDEX ix_invoice_items_invoice_id ON invoice_items (invoice_id)",
    "CREATE INDEX ix_invoice_items_original_invoice_item_id "
    "ON invoice_items (original_invoice_item_id)",
)


def _has_old_unique(inspector) -> bool:
    if not inspector.has_table(TABLE):
        return False
    names = {
        item.get("name") for item in inspector.get_unique_constraints(TABLE)
    }
    names.update(
        item.get("name") for item in inspector.get_indexes(TABLE) if item.get("unique")
    )
    return OLD_UNIQUE in names


def run(engine, Base):
    if engine.dialect.name != "sqlite":
        return
    inspector = inspect(engine)
    if not inspector.has_table(TABLE):
        return
    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    needs_rebuild = "original_invoice_item_id" not in columns or _has_old_unique(inspector)
    if not needs_rebuild:
        return

    from models import InvoiceItem

    ddl = str(CreateTable(InvoiceItem.__table__).compile(engine))
    ddl = ddl.replace(f"CREATE TABLE {TABLE} ", f"CREATE TABLE {NEW_TABLE} ", 1)
    old_columns = [column["name"] for column in inspector.get_columns(TABLE)]
    column_list = ", ".join(old_columns)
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
                raise RuntimeError(f"invoice_red_lines 外键校验失败: {violations[:5]}")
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
    print("[InvoiceRedLines] invoice_items 已重建（原票行关联 + 去掉商品唯一约束）")
