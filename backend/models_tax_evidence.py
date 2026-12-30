"""历史税务凭据事实；只记录来源，不计提、不改变税务申报状态。"""
from datetime import datetime
from sqlalchemy import Column, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint
from database import Base


class HistoricalTaxEvidence(Base):
    """历史申报/缴款证据，只保存来源与事实。"""

    __tablename__ = 'historical_tax_evidence'
    __table_args__ = (UniqueConstraint('account_id', 'source_key', name='uq_tax_evidence_source'),
                      UniqueConstraint('supersedes_id', name='uq_tax_evidence_previous'))
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey('accounts.id'), nullable=False, index=True)
    record_type = Column(String(20), nullable=False)
    tax_name = Column(String(100), nullable=False)
    payment_nature = Column(String(20), nullable=False)
    period_start = Column(Date, nullable=True)
    period_end = Column(Date, nullable=True)
    amount = Column(Numeric(12, 2), nullable=True)
    reported_date = Column(Date, nullable=True)
    payer_date = Column(Date, nullable=True)
    payer_name = Column(String(100), nullable=True)
    payer_basis = Column(Text, nullable=False, default='')
    source_key = Column(String(200), nullable=False)
    source_reference = Column(Text, nullable=False)
    source_position = Column(Text, nullable=False, default='')
    verification_status = Column(String(20), nullable=False)
    notes = Column(Text, nullable=False, default='')
    supersedes_id = Column(Integer, ForeignKey('historical_tax_evidence.id'), nullable=True)
    operator = Column(String(50), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
