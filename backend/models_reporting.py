"""报表版本及外部资料的独立记录，不承载会计分录。"""
from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Integer, JSON, String, Text, LargeBinary, UniqueConstraint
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


class ReportEvidence(Base):
    """固定版本的原件；保留字节及候选，不据此认定报送成功。"""
    __tablename__ = 'report_evidence'
    __table_args__ = (UniqueConstraint('account_id', 'version_id', 'kind', 'sha256'),)
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey('accounts.id'), nullable=False, index=True)
    version_id = Column(Integer, ForeignKey('report_versions.id'), nullable=False, index=True)
    kind = Column(String(30), nullable=False)
    filename = Column(String(255), nullable=False)
    content = Column(LargeBinary, nullable=False)
    sha256 = Column(String(64), nullable=False)
    extraction = Column(JSON, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.now)


class ReportEvidenceReview(Base):
    """每次核对追加一版，原记录及原件不覆盖。"""
    __tablename__ = 'report_evidence_reviews'
    __table_args__ = (UniqueConstraint('evidence_id', 'revision'),)
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey('accounts.id'), nullable=False, index=True)
    evidence_id = Column(Integer, ForeignKey('report_evidence.id'), nullable=False, index=True)
    revision = Column(Integer, nullable=False)
    payload = Column(JSON, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.now)


class ReportReceiptClaim(Base):
    """凭证编号归属原件，数据库约束防止并发重复计入；旧编号不静默转移。"""
    __tablename__ = 'report_receipt_claims'
    __table_args__ = (UniqueConstraint('account_id', 'version_id', 'kind', 'scope', 'receipt_no'),)
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey('accounts.id'), nullable=False, index=True)
    version_id = Column(Integer, ForeignKey('report_versions.id'), nullable=False, index=True)
    evidence_id = Column(Integer, ForeignKey('report_evidence.id'), nullable=False)
    kind = Column(String(30), nullable=False)
    scope = Column(String(30), nullable=False)
    receipt_no = Column(String(100), nullable=False)
