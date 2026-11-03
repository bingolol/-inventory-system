"""付款幂等键唯一索引。

列 client_request_id_l1 由 models.Payment / auto_migrate 负责新增；这里只补唯一索引，
保证并发重试也最多落一笔。幂等：索引已存在时跳过。
"""
from sqlalchemy import inspect, text

INDEX_NAME = "uq_payments_account_client_request_l1"


def run(engine, Base):
    if engine.dialect.name != "sqlite":
        return
    inspector = inspect(engine)
    if not inspector.has_table("payments"):
        return
    columns = {column["name"] for column in inspector.get_columns("payments")}
    if "client_request_id_l1" not in columns:
        return
    with engine.begin() as conn:
        conn.execute(text(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {INDEX_NAME} "
            "ON payments (account_id, client_request_id_l1) "
            "WHERE client_request_id_l1 IS NOT NULL"
        ))
