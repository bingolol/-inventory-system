"""统一单号生成器

所有单据编号的单一真相源。序号来自 document_sequences 持久序列，
按账本+单据类型+周期原子取号；禁止 COUNT(*)+1 / max+1，
避免删除单据后号码复用或并发取到同号。
"""

from datetime import datetime
from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session


def _next_sequence(db: Session, account_id: int, doc_type: str,
                   period_key: str) -> int:
    """原子取下一个序号；并发安全，失败回滚不影响已落库单据。"""
    from models import DocumentSequence
    from domain.pre_commit_scope import begin_core_sequence, complete_core_sequence
    table = DocumentSequence.__table__
    previous = db.execute(select(table.c.id, table.c.last_number).where(
        table.c.account_id == account_id, table.c.doc_type == doc_type,
        table.c.period_key == period_key,
    )).first()
    observed = begin_core_sequence(db, account_id=account_id, doc_type=doc_type,
                                   period_key=period_key, previous=tuple(previous) if previous else None)
    statement = insert(table).values(
        account_id=account_id, doc_type=doc_type, period_key=period_key,
        last_number=1, updated_at=func.current_timestamp(),
    ).on_conflict_do_update(
        index_elements=["account_id", "doc_type", "period_key"],
        set_={"last_number": table.c.last_number + 1, "updated_at": func.current_timestamp()},
    ).returning(table.c.id, table.c.last_number)
    identity, last_number = db.execute(statement).one()
    if observed:
        complete_core_sequence(db, identity, last_number)
    return int(last_number)



def next_order_no(db: Session, account_id: int, prefix: str,
                  business_date: datetime) -> str:
    """生成采购/销售订单号

    格式: {中文前缀}{年}—{月}-{日}-{时}:{分}-{序号}（月、日补零）
    例: CG2026—02-17-20:01-01
    """
    prefix_map = {"PO": "CG", "PL": "RG", "SO": "XS", "PS": "XS"}
    cn_prefix = prefix_map.get(prefix, prefix)

    dt = business_date
    day_padded = f"{dt.year}—{dt.month:02d}-{dt.day:02d}"
    period_key = f"{dt.year}-{dt.month:02d}-{dt.day:02d}"
    seq = _next_sequence(db, account_id, cn_prefix, period_key)
    time_part = f"{dt.hour:02d}:{dt.minute:02d}"
    return f"{cn_prefix}{day_padded}-{time_part}-{seq:02d}"


def next_advance_no(db: Session, account_id: int) -> str:
    """生成垫付单号: PA-YYYY-NNNN（账本内年度递增，持久序列）"""
    year = datetime.now().year
    seq = _next_sequence(db, account_id, "PA", str(year))
    return f"PA-{year}-{seq:04d}"


def next_invoice_no(db: Session, account_id: int) -> str:
    """生成发票号: INV-YYYY-NNNN（账本内年度递增，持久序列）"""
    year = datetime.now().year
    seq = _next_sequence(db, account_id, "INV", str(year))
    return f"INV-{year}-{seq:04d}"
