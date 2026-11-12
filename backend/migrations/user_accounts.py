"""user_accounts 历史回填（幂等）：每个用户一条默认账本成员行。

新表由 Base.metadata.create_all 建立；这里只补历史数据，不改业务表。
granted_by 用 system:backfill 标明来源，便于审计追溯。
"""


def run(engine, base=None):
    from sqlalchemy import text
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO user_accounts (user_id, account_id, granted_by, created_at) "
            "SELECT u.id, u.account_id, 'system:backfill', CURRENT_TIMESTAMP "
            "FROM users u "
            "WHERE NOT EXISTS ("
            "  SELECT 1 FROM user_accounts m "
            "  WHERE m.user_id = u.id AND m.account_id = u.account_id"
            ")"
        ))
