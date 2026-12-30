"""user_accounts 历史回填（幂等）：每个用户一条默认账本成员行。

新表由 Base.metadata.create_all 建立；这里只补历史数据，不改业务表。
granted_by 用 system:backfill 标明来源，便于审计追溯。
"""


def run(engine, base=None):
    from sqlalchemy import text
    from ledger_identity import new_ledger_uid
    with engine.begin() as conn:
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(user_accounts)")}
        if "grant_uid" not in columns:
            conn.exec_driver_sql("ALTER TABLE user_accounts ADD COLUMN grant_uid VARCHAR(32)")
        if "must_prove_grant" not in columns:
            conn.exec_driver_sql("ALTER TABLE user_accounts ADD COLUMN must_prove_grant BOOLEAN NOT NULL DEFAULT 0")
        conn.execute(text(
            "INSERT INTO user_accounts (user_id, account_id, granted_by, created_at) "
            "SELECT u.id, u.account_id, 'system:backfill', CURRENT_TIMESTAMP "
            "FROM users u "
            "WHERE NOT EXISTS ("
            "  SELECT 1 FROM user_accounts m "
            "  WHERE m.user_id = u.id AND m.account_id = u.account_id"
            ")"
        ))

        for member_id, in conn.exec_driver_sql("SELECT id FROM user_accounts WHERE grant_uid IS NULL").all():
            conn.exec_driver_sql("UPDATE user_accounts SET grant_uid=? WHERE id=?", (new_ledger_uid(), member_id))
        conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS uq_user_accounts_grant_uid ON user_accounts(grant_uid)")
