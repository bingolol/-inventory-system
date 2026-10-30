"""历史税务证据 — 查询 CRUD。"""
from sqlalchemy.orm import Session

from models_tax_evidence import HistoricalTaxEvidence


def list_historical_tax_evidence(db: Session, account_id: int, skip: int = 0, limit: int = 100):
    """按账本返回分页后的历史税务证据与总数。"""
    query = db.query(HistoricalTaxEvidence).filter_by(account_id=account_id)
    total = query.count()
    items = query.order_by(HistoricalTaxEvidence.id).offset(skip).limit(limit).all()
    return total, items
