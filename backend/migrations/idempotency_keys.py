"""收付款业务幂等键索引（幂等启动检查）。

新增列由 auto_migrate 补；这里只补 SQLite 的部分唯一索引，确保同一账本内
相同业务幂等键只能落一条记录。旧库没有非空幂等键，不影响既有数据。
purchase_orders/sale_orders 的幂等键只由无票入口写入，发票驱动与旧单为 NULL。
"""


def run(engine, Base):
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    statements = []
    for table in ("payments", "receipts", "project_cost_entries",
                  "purchase_orders", "sale_orders"):
        if not inspector.has_table(table):
            continue
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "idempotency_key" not in columns:
            continue
        index_name = f"uq_{table}_account_idempotency"
        statements.append(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {index_name} "
            f"ON {table} (account_id, idempotency_key) "
            f"WHERE idempotency_key IS NOT NULL"
        )

    for table in ("purchase_orders","sale_orders"):
        if inspector.has_table(table):
            columns={c["name"] for c in inspector.get_columns(table)}
            if "source_invoice_id" in columns:
                statements.append(f"CREATE UNIQUE INDEX IF NOT EXISTS uq_{table}_source_invoice "
                                  f"ON {table} (account_id,source_invoice_id) WHERE source_invoice_id IS NOT NULL")
    if inspector.has_table("stock_moves"):
        columns = {column["name"] for column in inspector.get_columns("stock_moves")}
        if "adjustment_request_key" in columns:
            statements.append("CREATE UNIQUE INDEX IF NOT EXISTS uq_stock_moves_account_adjustment_request "
                              "ON stock_moves (account_id, adjustment_request_key) "
                              "WHERE adjustment_request_key IS NOT NULL")

    if not statements:
        return
    with engine.connect() as conn:
        for statement in statements:
            conn.execute(text(statement))
        conn.commit()
