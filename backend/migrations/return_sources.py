"""分摊按来源类型和主键唯一。仅采信分摊中明确记录的业务动作，未知来源留空。"""
from sqlalchemy import inspect
from sqlalchemy.schema import CreateTable

from operation_result import EntityType


def run(engine, Base):
    table = Base.metadata.tables["return_allocations"]
    if engine.dialect.name != "sqlite":
        return
    with engine.begin() as conn:
        columns = {c["name"] for c in inspect(conn).get_columns(table.name)}
        if "return_type" in columns:
            return
        if columns != set(table.columns.keys()) - {"return_type"}:
            raise RuntimeError("退货分摊表结构不匹配，请先核实字段")
        # SQLite 的表内唯一约束需重建。所有原列原样复制，索引和触发器原样恢复。
        conn.exec_driver_sql("SAVEPOINT return_sources")
        schema = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE tbl_name = 'return_allocations' "
            "AND type IN ('index','trigger') AND sql IS NOT NULL").scalars().all()
        ddl = str(CreateTable(table).compile(engine)).replace(
            "CREATE TABLE return_allocations ", "CREATE TABLE return_allocations_new ", 1)
        conn.exec_driver_sql(ddl)
        names = ", ".join(sorted(columns))
        conn.exec_driver_sql(f"""
            INSERT INTO return_allocations_new ({names}, return_type)
            SELECT {names}, CASE WHEN json_valid(basis_json) THEN
                CASE json_extract(basis_json, '$.source')
                    WHEN 'return_purchase_order' THEN ?
                    WHEN 'return_sale_order' THEN ?
                    WHEN 'red_invoice' THEN ?
                    WHEN 'red_invoice_no_lines' THEN ?
                END END FROM return_allocations
        """, (EntityType.PURCHASE_RETURN.value, EntityType.SALE_RETURN.value,
              EntityType.INVOICE.value, EntityType.INVOICE.value))
        conn.exec_driver_sql("DROP TABLE return_allocations")
        conn.exec_driver_sql("ALTER TABLE return_allocations_new RENAME TO return_allocations")
        for statement in schema:
            conn.exec_driver_sql(statement)
        if conn.exec_driver_sql("PRAGMA foreign_key_check(return_allocations)").first():
            raise RuntimeError("退货分摊外键校验失败")
        conn.exec_driver_sql("RELEASE return_sources")
