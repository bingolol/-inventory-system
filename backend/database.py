import contextvars
from contextlib import contextmanager
import re
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker, Session, DeclarativeBase
from sqlalchemy.sql.dml import Update, Delete, Insert
from sqlalchemy.sql.selectable import TableClause
from errors import BusinessError, ErrorCode
from ledger_identity import current_ledger_write_binding
import signed_ledger_view
import workspace

from workspace import get_db_path as _get_db_path

# ── 全局状态 ──
_request_write_perm = contextvars.ContextVar('_request_write_perm', default=False)
_maintenance_mode = False


# These are protocol/control records, not accounting business writes.  A
# grant is local to one context AND the exact checked-out connection.
_CONTROL_WRITES = {
    "pending_confirms": (Insert, Update, Delete),
    "pending_command_confirms": (Insert, Update, Delete),
    "auth_audit_logs": (Insert,),
}
_control_writes = contextvars.ContextVar("_control_writes", default=())


@contextmanager
def control_table_write(connection, table_name: str):
    """Internal, single-table authority; never a general write/maintenance grant."""
    if table_name not in _CONTROL_WRITES:
        raise BusinessError(code=ErrorCode.SECURITY_VIOLATION)
    active = _control_writes.get()
    if any(conn is connection and table != table_name for conn, table in active):
        raise BusinessError(code=ErrorCode.SECURITY_VIOLATION)
    token = _control_writes.set((*active, (connection, table_name)))
    try:
        yield
    finally:
        _control_writes.reset(token)


def _control_table(connection):
    return next((table for conn, table in reversed(_control_writes.get())
                 if conn is connection), None)


def _control_dml_allowed(statement, table_name):
    table = getattr(statement, "table", None)
    return (isinstance(statement, _CONTROL_WRITES[table_name])
            and isinstance(table, TableClause) and table.name == table_name
            and table.schema == "main")


def _guard_control_cursor(conn, _cursor, statement, _parameters, context, _executemany):
    """Require actual compiled DML target; raw/CTE/DDL cannot impersonate it."""
    table_name = _control_table(conn)
    if table_name is None:
        return
    compiled = getattr(getattr(context, "compiled", None), "statement", None)
    if _control_dml_allowed(compiled, table_name):
        return
    # Protocol stores use SELECT and one explicit transaction-start only.
    # No raw DML, PRAGMA, CTE, attach, or schema changes on this connection.
    words = statement.strip().split()
    if words and (words[0].lower() == "select" or statement.strip().lower() == "begin immediate"):
        return
    raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                        data={"message": "控制表授权不能执行其他数据或结构写入"})


def _is_write_permitted() -> bool:
    return _maintenance_mode or _request_write_perm.get()


def set_maintenance_mode(val: bool):
    global _maintenance_mode
    _maintenance_mode = val


# ── Engine 私有化 ──
DB_PATH = _get_db_path()
DATABASE_URL = f"sqlite:///{DB_PATH}"

_DDL_KEYWORDS = {"drop", "alter", "create", "truncate"}
_DML_KEYWORDS = {"insert", "update", "delete", "replace"}


# SQLite accepts leading SQL comments and empty statements. All guards must
# classify the same first real keyword, including on the physical execution path.
_SQL_PREFIX = re.compile(r"\A(?:\s|;|--[^\r\n]*(?:\r?\n|$)|/\*.*?\*/)*", re.DOTALL)


def _first_sql_word(statement: str) -> str:
    match = re.match(r"[a-z_]+", _SQL_PREFIX.sub("", statement, count=1).lower())
    return match.group() if match else ""


def _guard_text_dml(stmt_str: str, first_word: str):
    """非 ORM 写操作拦截（覆盖 text() CTE 绕过）"""
    if not _is_write_permitted():
        if first_word in _DML_KEYWORDS:
            raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                                data={"message": "禁止直接写数据库，请调用合规 API"})
        if first_word == "with" and _WITH_DML.search(stmt_str):
            raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                                data={"message": "禁止直接写数据库（CTE 内 DML 被拦截）"})
        for kw in _DML_KEYWORDS:
            if re.search(rf'\b{kw}\b', stmt_str):
                # 放行 SELECT ... FOR UPDATE（行锁，非 DML）
                if kw == "update" and re.search(r'\bfor\s+update\b', stmt_str):
                    continue
                raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                                    data={"message": "禁止直接写数据库（CTE 内 DML 被拦截）"})


def _guard_raw_sql(statement: str):
    stmt_str = statement.lower()
    first_word = _first_sql_word(stmt_str)
    if first_word in _DDL_KEYWORDS:
        raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                            data={"message": "禁止执行结构变更(DDL)"})
    _guard_text_dml(stmt_str, first_word)


def _guard_driver_cursor(conn, _cursor, statement, _parameters, context, _executemany):
    """exec_driver_sql bypasses before_execute; apply the same SQL guard here."""
    if context.compiled is not None or _control_table(conn) is not None or _maintenance_mode:
        # Compiled statements already passed before_execute; control writes
        # already passed the narrower control cursor guard, which runs first.
        return
    _guard_raw_sql(statement)


def _guard_execute(conn, clauseelement, multiparams, params, execution_options):
    table_name = _control_table(conn)
    if table_name is not None:
        if _control_dml_allowed(clauseelement, table_name):
            return
        if isinstance(clauseelement, (Update, Delete, Insert)):
            raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                                data={"message": "控制表授权不适用于其他写入"})
    if _maintenance_mode:
        return

    # ORM-level DML
    if isinstance(clauseelement, (Update, Delete, Insert)):
        if not _is_write_permitted():
            raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                                data={"message": "禁止直接写数据库，请调用合规 API"})
        return

    # Raw SQL DML（text()、TextClause 等全靠字符串检测）
    _guard_raw_sql(str(clauseelement))


# SQLite 写锁等待上限（秒）。桌面版主进程与 MCP 独立进程共用同一个工作区库，
# WAL 只让读写不互斥，写-写冲突仍会立刻抛 "database is locked"；busy_timeout
# 让后到的写者排队等锁而不是直接失败。
SQLITE_BUSY_TIMEOUT_SECONDS = 30


_LEDGER_WRITE_CHECK = "ledger_write_check"
_WITH_DML = re.compile(r"\b(?:insert|update|delete|replace)\b", re.IGNORECASE)


def _is_scoped_dml(statement, context):
    method = _first_sql_word(statement)
    return (context.isinsert or context.isupdate or context.isdelete
            or method in _DML_KEYWORDS or (method == "with" and _WITH_DML.search(statement)))


def _guard_impact_connection(conn, _cursor, statement, _parameters, context, _executemany):
    if _is_scoped_dml(statement, context):
        from uow import reject_foreign_impact_connection
        reject_foreign_impact_connection(conn)


def _observe_executed_dml(conn, cursor, statement, _parameters, context, executemany):
    if not _is_scoped_dml(statement, context):
        return
    from domain.pre_commit_scope import note_executed_dml
    operation = ("insert" if context.isinsert else "update" if context.isupdate else
                 "delete" if context.isdelete else None)
    typed = getattr(getattr(context, "compiled", None), "statement", None)
    table = getattr(getattr(typed, "table", None), "name", None)
    note_executed_dml(conn, table=table, operation=operation, rowcount=cursor.rowcount,
                      executemany=executemany, context=context)


def _guard_ledger_write(conn, cursor, statement, _parameters, context, _executemany):
    """实际写入连接取锁后核验账本，避免在入口预检通过后被并发删除。"""
    binding = current_ledger_write_binding()
    if binding is None or _maintenance_mode:
        return
    if not _is_scoped_dml(statement, context):
        return

    from ledger_authority import authorize_ledger_on_connection, current_ledger_authority
    authority = current_ledger_authority()
    root_transaction = conn.get_transaction()
    checked = conn.info.get(_LEDGER_WRITE_CHECK)
    if cursor.connection.in_transaction:
        if checked == (root_transaction, binding, authority):
            return
    else:
        # SQLite 默认 SELECT 不拿事务锁。先取得写锁，校验和业务 DML 再共用它。
        # 如命令已经持锁（含 SAVEPOINT），保留其事务所有权，不另开或提交。
        cursor.execute("BEGIN IMMEDIATE")

    account_id, ledger_uid = binding
    if authority is not None:
        if authority.ledger_uid != ledger_uid:
            raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
        authorize_ledger_on_connection(lambda sql, params: cursor.execute(sql, params).fetchone(),
                                       account_id=account_id, authority=authority, write=True)
    else:
        from instance_identity import get_runtime_identity
        if get_runtime_identity().get("restore_epoch"):
            raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
        row = cursor.execute("SELECT ledger_uid,lifecycle_state FROM accounts WHERE id=?", (account_id,)).fetchone()
        if row is None or row[0] != ledger_uid:
            raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
        if row[1] != "active":
            raise BusinessError(code=ErrorCode.LEDGER_READ_ONLY)
    conn.info[_LEDGER_WRITE_CHECK] = (root_transaction, binding, authority)


def _guard_ledger_read(conn, cursor, statement, _parameters, context, _executemany):
    """业务读取和表单查询在实际取数连接先查真实授权，不能用另一个会话的预检替代。"""
    from ledger_authority import authorize_ledger_on_connection, current_ledger_authority
    authority = current_ledger_authority()
    if authority is None:
        return
    method = _first_sql_word(statement)
    if method not in {"select", "with"} or context.isinsert or context.isupdate or context.isdelete:
        return
    if method == "with" and _WITH_DML.search(statement):
        return
    root = conn.get_transaction()
    if authority.read_only and not cursor.connection.in_transaction:
        # 真只读事务；不取 SQLite 写锁。授权与实际业务行来自同一快照。
        cursor.execute("BEGIN")
    cache = "ledger_checked_read"
    if cursor.connection.in_transaction and conn.info.get(cache) == (root, authority):
        return
    authorize_ledger_on_connection(lambda sql, params: cursor.execute(sql, params).fetchone(),
                                   account_id=authority.account_id, authority=authority, write=False)
    if cursor.connection.in_transaction:
        conn.info[cache] = (root, authority)


def attach_impact_observers(engine):
    """Bind physical write evidence to every engine, including isolated test engines."""
    event.listen(engine, "before_cursor_execute", _guard_impact_connection)
    event.listen(engine, "after_cursor_execute", _observe_executed_dml)


def _make_engine(db_url: str, *, runtime_authority=None):
    e = create_engine(db_url, connect_args={
        "check_same_thread": False,
        "timeout": SQLITE_BUSY_TIMEOUT_SECONDS,
    })
    @event.listens_for(e, "connect")
    def _protect_replacement(connection, _record):
        # 冲突替换隐含 DELETE，必须同样触发所有历史保护。
        connection.execute("PRAGMA recursive_triggers=ON")
        from workspace_seal import bind_sqlite_writer
        bind_sqlite_writer(connection, e.url.database, runtime_authority)

    event.listen(e, 'before_execute', _guard_execute)
    event.listen(e, 'before_cursor_execute', _guard_control_cursor)
    event.listen(e, 'before_cursor_execute', _guard_driver_cursor)
    attach_impact_observers(e)
    event.listen(e, 'before_cursor_execute', _guard_ledger_read)
    event.listen(e, 'before_cursor_execute', _guard_ledger_write)
    return e


def _enable_wal(engine):
    """SQLite WAL 模式：读写不互斥，始终读到最新已提交数据。"""
    import re
    if re.search(r'sqlite', str(engine.url), re.IGNORECASE):
        with engine.connect() as conn:
            conn.execute(text("PRAGMA journal_mode=WAL"))
            conn.commit()


_engine = _make_engine(DATABASE_URL)
_runtime_authority_configured = False


def configure_runtime_authority(authority) -> None:
    """仅在服务启动前接入已选工作区租约，不能把现有池迁给另一个工作区。"""
    global _engine, _runtime_authority_configured
    if authority.allow_for(_engine.url.database) is None:
        raise RuntimeError("恢复批次租约不属于当前数据库。")
    url = str(_engine.url)
    _engine.dispose()
    _engine = _make_engine(url, runtime_authority=authority)
    SessionLocal.configure(bind=_engine)
    _runtime_authority_configured = True


def get_db_url() -> str:
    return str(_engine.url)


def get_engine():
    """返回当前底层 SQLAlchemy Engine（供测试/运维做原生查询用）。

    业务代码应通过 SessionLocal 走 ORM；仅在需要 raw_connection 等底层能力时使用。
    """
    return _engine


def configure_engine(db_url: str):
    global _engine, SessionLocal
    _engine = _make_engine(db_url)
    SessionLocal = sessionmaker(class_=SecureSession, bind=_engine)


# ── SecureSession ──
class SecureSession(Session):
    pass


SessionLocal = sessionmaker(class_=SecureSession, bind=_engine)


@event.listens_for(SecureSession, 'before_flush')
def _guard_flush(session, context, instances):
    if _is_write_permitted():
        return
    if session.new or session.dirty or session.deleted:
        raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                            data={"message": "ORM 操作被拦截：请通过 API 操作"})


class Base(DeclarativeBase):
    pass


# 带号分录行视图是视图不是表，进不了 ORM 元数据；挂到 create_all，
# 生产建库与测试建库走同一条 DDL 路径，不需要各自再建一次。
signed_ledger_view.register_metadata(Base.metadata)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class SchemaMismatchError(RuntimeError):
    """上线版本的库结构与代码对不上。

    上线产物不带迁移，不能补结构，所以结构漂移必须在这里显式失败。
    """


def _import_model_modules():
    """导入全部模型模块，让 Base.metadata 收齐表定义（建表与结构比对都靠它）。"""
    import models  # noqa: F401  导入即向 Base.metadata 注册表定义
    import models_finance  # noqa: F401
    import models_bank  # noqa: F401
    import models_attachments  # noqa: F401
    import models_knowledge  # noqa: F401


def run_schema_migrations(engine):
    """建表、迁移与防线触发器整段执行——只在开发环境调用。

    顺序不可重排：knowledge_rules_v2 在 create_all 之前跑，immutable_triggers 在
    全部数据迁移之后才装。
    """
    from migrations import (
        auto_migrate, bank_flow_classification, formal_identity_indexes, idempotency_alias, idempotency_keys,
        immutable_triggers,
        invoice_line_tax, invoice_red_backfill, invoice_red_lines, ledger_identity,
        knowledge_rules_v2, payment_idempotency, pending_confirms,
        repayment_allocations, repayment_unallocated, return_sources, user_accounts,
        uq_bank_reference_opening,
        uq_document_sequences, uq_expenses_request_id, uq_invoice_blue_product,
        uq_invoices_code_no, uq_move_bank_entry_active, uq_move_supplement_purchase,
        uq_partner_tax_id, uq_products_sku, uq_recurring_plan_request_id,
        uq_bank_txn_client_request,
    )

    set_maintenance_mode(True)
    try:
        knowledge_rules_v2.run(engine, Base)
        Base.metadata.create_all(bind=engine)
        invoice_red_lines.run(engine, Base)
        uq_invoice_blue_product.run(engine, Base)
        return_sources.run(engine, Base)
        ledger_identity.run(engine)
        formal_identity_indexes.ensure_additive_references(engine, Base.metadata)
        auto_migrate.run(engine, Base)
        uq_products_sku.run(engine, Base)
        uq_partner_tax_id.run(engine, Base)
        uq_invoices_code_no.run(engine, Base)
        uq_document_sequences.run(engine, Base)
        uq_expenses_request_id.run(engine, Base)
        uq_recurring_plan_request_id.run(engine, Base)
        uq_bank_reference_opening.run(engine, Base)
        uq_move_supplement_purchase.run(engine, Base)
        uq_move_bank_entry_active.run(engine, Base)
        uq_bank_txn_client_request.run(engine, Base)
        user_accounts.run(engine, Base)
        repayment_unallocated.run(engine, Base)
        repayment_allocations.run(engine, Base)
        invoice_red_backfill.run(engine, Base)
        idempotency_keys.run(engine, Base)
        invoice_line_tax.run(engine, Base)
        payment_idempotency.run(engine, Base)
        idempotency_alias.run(engine, Base)
        immutable_triggers.run(engine)
        pending_confirms.run(engine)
        bank_flow_classification.run(engine)
        formal_identity_indexes.run(engine, Base.metadata)
    finally:
        set_maintenance_mode(False)


def verify_schema_matches_models(engine):
    """上线版本：只读比对库结构与模型，缺表缺列缺视图就报错，不改结构。

    结构对不上必须在这里点名是哪张表哪一列；否则错误会推迟到某张报表查询时才以
    「no such column」的面目出现。
    """
    from sqlalchemy import inspect

    inspector = inspect(engine)
    problems = []
    for table_name, table in sorted(Base.metadata.tables.items()):
        if not inspector.has_table(table_name):
            problems.append(f"缺表 {table_name}")
            continue
        installed = {col["name"] for col in inspector.get_columns(table_name)}
        for column in table.columns:
            if column.name not in installed:
                problems.append(f"缺列 {table_name}.{column.name}")
    # 只查名字存在不够：升级改了定号 SQL 后库里的旧视图不会被重建（上线不带迁移），
    # 只比名字会静默放行、按旧口径算错借贷方向。这里比定义文本，与开发态的
    # ensure_view 用同一判据（_is_current）。
    with engine.connect() as connection:
        installed_view = signed_ledger_view._installed_sql(connection)
        from posted_document_guards import declared_triggers
        installed = dict(connection.execute(text(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger'"
        )).all())
        from ledger_identity import general_ledger_ownership_problems, schema_problems as ledger_identity_problems
        if not problems:
            problems.extend(ledger_identity_problems(connection))
            problems.extend(general_ledger_ownership_problems(connection))
            from migrations.pending_confirms import schema_problems as pending_confirmation_problems
            problems.extend(pending_confirmation_problems(connection))
            from migrations import formal_identity_indexes, tax_declaration_versions
            problems.extend(formal_identity_indexes.schema_problems(connection, Base.metadata))
            problems.extend(tax_declaration_versions.schema_problems(connection))
        for name, definition in declared_triggers():
            if installed.get(name) != definition:
                problems.append(f"单据写保护缺失或过期 {name}")
    if installed_view is None:
        problems.append(f"缺视图 {signed_ledger_view.VIEW_NAME}")
    elif not signed_ledger_view._is_current(installed_view):
        problems.append(
            f"视图 {signed_ledger_view.VIEW_NAME} 定义与代码不一致"
            "（库里是旧定义，升级改过定号 SQL 但上线版本不会重建）"
        )

    if problems:
        raise SchemaMismatchError(
            "库结构与代码不一致，上线版本不带迁移，不会自动补齐结构：\n"
            + "\n".join(f"  - {problem}" for problem in problems)
            + f"\n库文件：{engine.url}"
        )


def init_db():
    _import_model_modules()
    if workspace.is_frozen() or _runtime_authority_configured:
        verify_schema_matches_models(_engine)
        _enable_wal(_engine)
    else:
        _enable_wal(_engine)
        run_schema_migrations(_engine)
    # One shared process-wide snapshot listener registration, including MCP.
    from utils.audit import register_listeners
    register_listeners()

