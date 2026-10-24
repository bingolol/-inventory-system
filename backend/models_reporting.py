"""报表版本及外部资料的独立记录，不承载会计分录。"""
from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Integer, JSON, String, Text
from database import Base


class ReportVersion(Base):
    """固定账本及期间的不可覆盖快照，过期状态在读取时核对。"""
    __tablename__ = 'report_versions'
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey('accounts.id'), nullable=False, index=True)
    report_type = Column(String(16), nullable=False)
    reference_date = Column(String(10), nullable=False)
    period_start = Column(String(10), nullable=False)
    period_end = Column(String(10), nullable=False)
    basis_note = Column(Text, nullable=False)
    snapshot = Column(JSON, nullable=False)
    snapshot_sha256 = Column(String(64), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
