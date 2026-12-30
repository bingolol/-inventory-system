"""pending_confirms 表初始化（幂等）"""


def run(engine):
    from sqlalchemy import text
    with engine.connect() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS pending_confirms ("
            "  token VARCHAR(32) PRIMARY KEY,"
            "  method VARCHAR(10) NOT NULL,"
            "  path VARCHAR(500) NOT NULL,"
            "  summary VARCHAR(500) DEFAULT '',"
            "  body BLOB,"
            "  query_string BLOB,"
            "  headers JSON,"
            "  created_at REAL NOT NULL"
            ")"
        ))
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS pending_command_confirms ("
            "token VARCHAR(32) PRIMARY KEY,command_name VARCHAR(120) NOT NULL,"
            "summary VARCHAR(500) NOT NULL DEFAULT '',payload TEXT,account_id INTEGER,"
            "operator VARCHAR(100),created_at REAL NOT NULL,approved_at REAL NOT NULL DEFAULT 0,"
            "approver_user_id INTEGER,approver_session_uid VARCHAR(32),approver_membership_generation VARCHAR(32))"
        ))
        columns = {row[1] for row in conn.execute(text("PRAGMA table_info(pending_command_confirms)"))}
        for name, declaration in (("approved_at", "REAL NOT NULL DEFAULT 0"),
                                  ("approver_user_id", "INTEGER"), ("approver_session_uid", "VARCHAR(32)"),
                                  ("approver_membership_generation", "VARCHAR(32)")):
            if name not in columns:
                conn.execute(text(f"ALTER TABLE pending_command_confirms ADD COLUMN {name} {declaration}"))
        conn.commit()


def schema_problems(connection):
    """Pending approval identity and actual persistence must be present before startup."""
    from sqlalchemy import inspect

    inspector = inspect(connection)
    required = {
        "pending_confirms": ("token", "method", "path", "summary", "body", "query_string", "headers", "created_at"),
        "pending_command_confirms": ("token", "command_name", "summary", "payload", "account_id", "operator",
                                     "created_at", "approved_at", "approver_user_id", "approver_session_uid",
                                     "approver_membership_generation"),
    }
    problems = []
    for table, names in required.items():
        if not inspector.has_table(table):
            problems.append("缺表 " + table)
            continue
        columns = {row["name"]: row for row in inspector.get_columns(table)}
        problems.extend(f"缺列 {table}.{name}" for name in names if name not in columns)
        if inspector.get_pk_constraint(table).get("constrained_columns") != ["token"]:
            problems.append(f"待批准原卡唯一身份缺失或定义不符 {table}.token")
        for name in (("created_at", "approved_at") if table == "pending_command_confirms" else ("created_at",)):
            if name in columns and columns[name]["nullable"]:
                problems.append(f"待批准原卡时间缺乏实际非空约束 {table}.{name}")
    return problems
