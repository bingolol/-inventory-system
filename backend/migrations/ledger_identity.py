"""原位登记账本代际和数字高水位；不重建 accounts，不移动业务外键。"""

from sqlalchemy import inspect, text

from ledger_identity import (
    _GL_GUARDS, _GL_UID_INDEX_SQL, _GUARDS, _UID_INDEX, _UID_INDEX_SQL, _installed,
    general_ledger_ownership_problems, new_ledger_uid, schema_problems,
)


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


def _install_general_ledger_ownership(conn, inspector, account_columns) -> None:
    tables = set(inspector.get_table_names())
    if "gl_ownership_verified" not in account_columns:
        conn.execute(text("ALTER TABLE accounts ADD COLUMN gl_ownership_verified BOOLEAN NOT NULL DEFAULT 0"))
        # 仅在整个历史库没有任何总账、分录原单或期间时，才可证实没有旧总账可串。
        historical = any(conn.execute(text(f"SELECT 1 FROM {table} LIMIT 1")).first() is not None
                         for table in ("ledgers", "account_moves", "account_periods") if table in tables)
        if not historical:
            conn.execute(text("UPDATE accounts SET gl_ownership_verified=1"))
    if "ledgers" not in tables:
        return
    if "account_uid" not in {c["name"] for c in inspector.get_columns("ledgers")}:
        conn.execute(text("ALTER TABLE ledgers ADD COLUMN account_uid VARCHAR(32) REFERENCES accounts(ledger_uid)"))
        # 留空待核，不按旧可复用代码回填任何现存总账。
    if "uq_ledgers_account_uid" not in _installed(conn, "index"):
        conn.execute(text(_GL_UID_INDEX_SQL))
    installed = _installed(conn, "trigger")
    for name, ddl in _GL_GUARDS.items():
        if name not in installed:
            conn.execute(text(ddl))


def run(engine) -> None:
    from models import DeletedLedgerIdentity

    with engine.begin() as conn:
        conn.execute(text("BEGIN IMMEDIATE"))
        DeletedLedgerIdentity.__table__.create(conn, checkfirst=True)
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
        if "lifecycle_state" not in columns:
            conn.execute(text("ALTER TABLE accounts ADD COLUMN lifecycle_state VARCHAR(12) NOT NULL DEFAULT 'active'"))
        if "lifecycle_revision" not in columns:
            conn.execute(text("ALTER TABLE accounts ADD COLUMN lifecycle_revision INTEGER NOT NULL DEFAULT 1"))
        if inspector.has_table("user_tokens"):
            token_cols = {column["name"] for column in inspector.get_columns("user_tokens")}
            if "restore_epoch" not in token_cols:
                conn.execute(text("ALTER TABLE user_tokens ADD COLUMN restore_epoch VARCHAR(32)"))
            if "session_uid" not in token_cols:
                conn.execute(text("ALTER TABLE user_tokens ADD COLUMN session_uid VARCHAR(32)"))
                conn.execute(text("CREATE UNIQUE INDEX uq_user_tokens_session_uid ON user_tokens(session_uid)"))
        _install_general_ledger_ownership(conn, inspector, columns)
        problems = schema_problems(conn) + general_ledger_ownership_problems(conn)
        if problems:
            raise RuntimeError("账本身份迁移失败：" + "；".join(problems))
