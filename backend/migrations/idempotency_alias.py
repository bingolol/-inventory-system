"""幂等键别名回填：把旧列 client_request_id 迁移到统一真相源 idempotency_key。

client_request_id 是过渡输入别名，统一映射为 client:<值>；旧行只有旧列，
回填后重试仍能命中同一笔付款。幂等：只更新 idempotency_key 为空的行。
"""
from sqlalchemy import inspect, text


def run(engine, Base):
    inspector = inspect(engine)
    if not inspector.has_table("payments"):
        return
    columns = {column["name"] for column in inspector.get_columns("payments")}
    if "client_request_id" not in columns or "idempotency_key" not in columns:
        return
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE payments SET idempotency_key = 'client:' || TRIM(client_request_id) "
            "WHERE client_request_id IS NOT NULL "
            "AND TRIM(client_request_id) <> '' "
            "AND idempotency_key IS NULL "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM payments AS existing "
            "  WHERE existing.account_id = payments.account_id "
            "  AND existing.idempotency_key = 'client:' || TRIM(payments.client_request_id)"
            ")"
        ))
