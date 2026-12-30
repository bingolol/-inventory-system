"""原位登记账本代际和数字高水位；不重建 accounts，不移动业务外键。"""

from sqlalchemy import inspect, text

from ledger_identity import _GUARDS, _UID_INDEX, _UID_INDEX_SQL, _installed, new_ledger_uid, schema_problems


def _previous_high_water(conn) -> int:
    # 删除日志、离线审计等可以比现有账本保留更大的旧号。只读取编号极值，
    # 不试图替已发生、无法区分代际的历史数据重新归属。
    inspector = inspect(conn)
    quote = conn.dialect.identifier_preparer.quote
    high = conn.execute(text("SELECT COALESCE(MAX(id), 0) FROM accounts")).scalar_one()
    for table in inspector.get_table_names():
        if any(col["name"] == "account_id" for col in inspector.get_columns(table)):
            old = conn.execute(text(f"SELECT MAX(account_id) FROM {quote(table)}")).scalar()
            if isinstance(old, int):
                high = max(high, old)
    return high


def run(engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("BEGIN IMMEDIATE"))
        inspector = inspect(conn)
        columns = {c["name"] for c in inspector.get_columns("accounts")}
        bootstrap = _UID_INDEX not in _installed(conn, "index")
        if "ledger_uid" not in columns:
            # SQLite 旧表 ADD COLUMN 不能用每行不同的动态 NOT NULL 默认值。
            # 同一事务填满后，触发器对新插入及身份更新实施同等约束。
            conn.execute(text("ALTER TABLE accounts ADD COLUMN ledger_uid VARCHAR(32)"))
        if bootstrap:
            for (account_id,) in conn.execute(text("SELECT id FROM accounts WHERE ledger_uid IS NULL")):
                conn.execute(text("UPDATE accounts SET ledger_uid = :uid WHERE id = :id"),
                             {"uid": new_ledger_uid(), "id": account_id})
            conn.execute(text(_UID_INDEX_SQL))
            conn.execute(text(
                "INSERT INTO account_id_high_water (id, max_account_id) VALUES (1, :high) "
                "ON CONFLICT (id) DO UPDATE SET max_account_id = "
                "MAX(account_id_high_water.max_account_id, excluded.max_account_id)"
            ), {"high": _previous_high_water(conn)})
        installed = _installed(conn, "trigger")
        for name, sql in _GUARDS.items():
            if name not in installed:
                conn.execute(text(sql))
        problems = schema_problems(conn)
        if problems:
            raise RuntimeError("账本身份迁移失败：" + "；".join(problems))
