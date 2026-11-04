"""报表版本及外部资料的独立记录，不承载会计分录。"""
from datetime import datetime

from sqlalchemy import (
    Column, DateTime, ForeignKey, Index, Integer, JSON, Numeric, String, Text,
    LargeBinary, UniqueConstraint,
)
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


# ═══════════════════════════════════════════════════════════
# #38 报表解释与警告共享契约
# ═══════════════════════════════════════════════════════════

class ReportWarning(Base):
    """报表警告；数字只描述定位与差额，不复制报表金额来源。"""
    __tablename__ = 'report_warnings'
    __table_args__ = (
        UniqueConstraint('account_id', 'anchor_key', 'fingerprint',
                         name='uq_report_warning_anchor_fingerprint'),
        Index('ix_report_warning_account_anchor', 'account_id', 'anchor_key'),
    )
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey('accounts.id'), nullable=False, index=True)
    anchor_key = Column(String(64), nullable=False)
    version_id = Column(Integer, ForeignKey('report_versions.id'), nullable=True, index=True)
    source = Column(String(30), nullable=False)
    # 内部检查的稳定身份；外部警告保持金额指纹，此列留空。
    check_code = Column(String(40), nullable=True)
    report_type = Column(String(16), nullable=False)
    period_start = Column(String(10), nullable=False)
    period_end = Column(String(10), nullable=False)
    row_code = Column(String(32), nullable=False)
    column_code = Column(String(32), nullable=False, default='end_amount')
    field_label = Column(String(200), nullable=False, default='')
    current_value = Column(Numeric(18, 4), nullable=True)
    expected_value = Column(Numeric(18, 4), nullable=True)
    unit = Column(String(10), nullable=False, default='元')
    source_text = Column(Text, nullable=False, default='')
    source_url = Column(String(1000), nullable=False, default='')
    source_date = Column(String(10), nullable=False, default='')
    category = Column(String(30), nullable=False, default='pending_confirm')
    status = Column(String(20), nullable=False, default='open')
    fingerprint = Column(String(64), nullable=False)
    import_batch_id = Column(String(32), nullable=True, index=True)
    last_seen_at = Column(DateTime, nullable=False, default=datetime.now)
    seen_count = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, nullable=False, default=datetime.now)


class ReportSourceLink(Base):
    """全系统唯一的报表来源引用表。"""
    __tablename__ = 'report_source_links'
    __table_args__ = (
        Index('ix_report_source_target', 'account_id', 'target_type', 'target_key'),
    )
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey('accounts.id'), nullable=False, index=True)
    target_type = Column(String(20), nullable=False)
    target_key = Column(String(160), nullable=False)
    source_type = Column(String(30), nullable=False, comment='来源类型（EntityType 单据族或 ReportSourceKind 报表族成员值）')
    # 复合键例外（#203 第 11 条）：本列要指向原件文件与报表行次锚这类非数字定位符，
    # 所以保留 String 而不是像其余来源指针那样用 Integer 主键；写入仍走 source_ref.SourceRef。
    source_id = Column(String(100), nullable=True, comment='来源定位符（数字主键或原件/行次锚复合键）；空值即不可回查，落显式缺口')
    role = Column(String(20), nullable=False, default='evidence')
    amount = Column(Numeric(18, 4), nullable=True)
    period = Column(String(20), nullable=True)
    as_of = Column(String(10), nullable=True)
    verification = Column(String(20), nullable=False, default='unverified')
    note = Column(Text, nullable=False, default='')
    created_at = Column(DateTime, nullable=False, default=datetime.now)


class ReportBaselineDecision(Base):
    """历史报表基准决定；只追加修订，不静默覆盖旧决定。"""
    __tablename__ = 'report_baseline_decisions'
    __table_args__ = (
        Index('ix_report_baseline_period', 'account_id', 'period', 'scope'),
    )
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey('accounts.id'), nullable=False, index=True)
    period = Column(String(20), nullable=False)
    baseline_version_id = Column(Integer, ForeignKey('report_versions.id'), nullable=False, index=True)
    baseline_source = Column(String(30), nullable=False)
    decision_type = Column(String(30), nullable=False)
    scope = Column(String(20), nullable=False)
    difference_items = Column(JSON, nullable=False, default=list)
    evidence_refs = Column(JSON, nullable=False, default=list)
    status = Column(String(20), nullable=False, default='active')
    revision = Column(Integer, nullable=False, default=1)
    supersedes_id = Column(Integer, ForeignKey('report_baseline_decisions.id'), nullable=True)
    note = Column(Text, nullable=False, default='')
    # 操作人由调用方声明；不给列默认，缺值撞 NOT NULL 报错，不补一个看起来真实的身份（#243）
    operator = Column(String(50), nullable=False, comment='操作者；由调用方带入')
    created_at = Column(DateTime, nullable=False, default=datetime.now)


class ReportExplanationDraft(Base):
    """说明草稿；confirmed 后不可改，只能追加新修订。"""
    __tablename__ = 'report_explanation_drafts'
    __table_args__ = (
        Index('ix_report_explanation_anchor', 'account_id', 'anchor_key', 'target_key'),
    )
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey('accounts.id'), nullable=False, index=True)
    anchor_key = Column(String(64), nullable=False)
    version_id = Column(Integer, ForeignKey('report_versions.id'), nullable=True, index=True)
    warning_id = Column(Integer, ForeignKey('report_warnings.id'), nullable=True, index=True)
    baseline_decision_id = Column(Integer, ForeignKey('report_baseline_decisions.id'),
                                  nullable=True, index=True)
    target_key = Column(String(160), nullable=False)
    title = Column(String(200), nullable=False)
    body_markdown = Column(Text, nullable=False, default='')
    body_plain = Column(Text, nullable=False, default='')
    rule_ids = Column(JSON, nullable=False, default=list)
    status = Column(String(20), nullable=False, default='draft')
    revision = Column(Integer, nullable=False, default=1)
    supersedes_id = Column(Integer, ForeignKey('report_explanation_drafts.id'), nullable=True)
    created_by = Column(String(50), nullable=False, default='user')
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    confirmed_at = Column(DateTime, nullable=True)
