import contextvars
import re
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker, Session, DeclarativeBase
from sqlalchemy.sql.dml import Update, Delete, Insert
from errors import BusinessError, ErrorCode
from migrations import signed_ledger_view

from workspace import get_db_path as _get_db_path

# ── 全局状态 ──
_request_write_perm = contextvars.ContextVar('_request_write_perm', default=False)
_maintenance_mode = False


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


def _guard_text_dml(stmt_str: str, first_word: str):
    """非 ORM 写操作拦截（覆盖 text() CTE 绕过）"""
    if not _is_write_permitted():
        if first_word in _DML_KEYWORDS:
            raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                                data={"message": "禁止直接写数据库，请调用合规 API"})
        for kw in _DML_KEYWORDS:
            if re.search(rf'\b{kw}\b', stmt_str):
                # 放行 SELECT ... FOR UPDATE（行锁，非 DML）
                if kw == "update" and re.search(r'\bfor\s+update\b', stmt_str):
                    continue
                raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                                    data={"message": "禁止直接写数据库（CTE 内 DML 被拦截）"})


def _guard_execute(conn, clauseelement, multiparams, params, execution_options):
    if _maintenance_mode:
        return

    stmt_str = str(clauseelement).lower()
    first_word = stmt_str.strip().split()[0] if stmt_str.strip() else ""

    # DDL 红线（首单词检测，防表名含关键字误杀）
    if first_word in _DDL_KEYWORDS:
        raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                            data={"message": "禁止执行结构变更(DDL)"})

    # ORM-level DML
    if isinstance(clauseelement, (Update, Delete, Insert)):
        if not _is_write_permitted():
            raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                                data={"message": "禁止直接写数据库，请调用合规 API"})
        return

    # Raw SQL DML（text()、TextClause 等全靠字符串检测）
    _guard_text_dml(stmt_str, first_word)


def _make_engine(db_url: str):
    e = create_engine(db_url, connect_args={"check_same_thread": False})
    event.listen(e, 'before_execute', _guard_execute)
    return e


def _enable_wal(engine):
    """SQLite WAL 模式：读写不互斥，始终读到最新已提交数据。"""
    import re
    if re.search(r'sqlite', str(engine.url), re.IGNORECASE):
        with engine.connect() as conn:
            conn.execute(text("PRAGMA journal_mode=WAL"))
            conn.commit()


_engine = _make_engine(DATABASE_URL)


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


def init_db():
    _enable_wal(_engine)
    import models
    import models_finance
    import models_bank
    import models_knowledge
    from migrations import (
        auto_migrate, bank_flow_classification, idempotency_alias, idempotency_keys,
        immutable_triggers,
        invoice_line_tax, invoice_red_backfill, invoice_red_lines,
        knowledge_rules_v2, payment_idempotency, pending_confirms,
        repayment_allocations, repayment_unallocated, user_accounts,
        uq_bank_reference_opening,
        uq_document_sequences, uq_expenses_request_id, uq_invoice_blue_product,
        uq_invoices_code_no, uq_move_bank_entry_active, uq_move_supplement_purchase,
        uq_partner_tax_id, uq_products_sku, uq_recurring_plan_request_id,
        uq_bank_txn_client_request,
    )

    set_maintenance_mode(True)
    try:
        knowledge_rules_v2.run(_engine, Base)
        Base.metadata.create_all(bind=_engine)
        invoice_red_lines.run(_engine, Base)
        uq_invoice_blue_product.run(_engine, Base)
        auto_migrate.run(_engine, Base)
        uq_products_sku.run(_engine, Base)
        uq_partner_tax_id.run(_engine, Base)
        uq_invoices_code_no.run(_engine, Base)
        uq_document_sequences.run(_engine, Base)
        uq_expenses_request_id.run(_engine, Base)
        uq_recurring_plan_request_id.run(_engine, Base)
        uq_bank_reference_opening.run(_engine, Base)
        uq_move_supplement_purchase.run(_engine, Base)
        uq_move_bank_entry_active.run(_engine, Base)
        uq_bank_txn_client_request.run(_engine, Base)
        user_accounts.run(_engine, Base)
        repayment_unallocated.run(_engine, Base)
        repayment_allocations.run(_engine, Base)
        invoice_red_backfill.run(_engine, Base)
        idempotency_keys.run(_engine, Base)
        invoice_line_tax.run(_engine, Base)
        payment_idempotency.run(_engine, Base)
        idempotency_alias.run(_engine, Base)
        immutable_triggers.run(_engine)
        pending_confirms.run(_engine)
        bank_flow_classification.run(_engine)
    finally:
        set_maintenance_mode(False)

