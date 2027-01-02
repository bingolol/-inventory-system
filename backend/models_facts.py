"""业务事实的人工记录：同一事实只保留一个当前记录，来源与更新时间必填。

推导优先：领用状态先取库存流水，报销状态先取垫付偿还记录；人工记录只在无法推导
或用户明确更正时写入。两者冲突时显示「待核对」，不自动合并。
"""
from datetime import datetime
from sqlalchemy import Date, Boolean, Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from database import Base


class BusinessFactRecord(Base):
    __tablename__ = 'business_fact_records'
    __table_args__ = (
        UniqueConstraint('account_id', 'subject_type', 'subject_id', 'fact_kind',
                         name='uq_business_fact_subject'),
    )
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey('accounts.id'), nullable=False, index=True, comment='所属账本')
    subject_type = Column(String(30), nullable=False, comment='对象类型: product/personal_advance')
    subject_id = Column(Integer, nullable=False, comment='对象编号')
    fact_kind = Column(String(30), nullable=False, comment='事实类型: usage/reimbursement')
    value = Column(String(20), nullable=False, comment='人工记录的状态值')
    # 「这条事实是怎么录进来的」，不是「来自哪张单」——与 source_ref 的来源引用是两套
    # 词汇，不参与 #203 第 11 条的形状统一，取值也不得并入 EntityType/ReportSourceKind。
    source_type = Column(String(30), nullable=False,
                         comment='录入方式（非来源引用）: user_statement/screenshot/system_query/file_recognition')
    source_detail = Column(Text, nullable=False, comment='来源依据：原件页、截图或查询时间等')
    confirmed = Column(Boolean, nullable=False, comment='人工记录是否已核对确认')
    # 操作人由录入调用方声明；不给列默认，缺值撞 NOT NULL 报错，不补一个看起来真实的身份（#243）
    operator = Column(String(50), nullable=False, comment='操作者；由调用方带入')
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    updated_at = Column(DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)

class PendingNoInvoiceAttempt(Base):
    """用户手工无票原次；隔离、原键和回执是控制记录，不是会计分录。"""

    __tablename__ = "pending_no_invoice_attempts"
    __table_args__ = (
        UniqueConstraint("workspace_id", "ledger_uid", "user_id", "entry",
                         name="uq_no_invoice_attempt_scope"),
    )
    attempt_id = Column(String(32), primary_key=True)
    workspace_id = Column(String(64), nullable=False)
    ledger_uid = Column(String(32), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True)
    entry = Column(String(24), nullable=False)
    request_key = Column(String(128), nullable=False, unique=True)
    # 原快照只供服务端选定命令恢复；成功后仅存原订单 ID 以便查回执，不再保留原文字事实。
    request_json = Column(Text, nullable=True)
    result_order_id = Column(Integer, nullable=True)
    # Additive original scope/evidence. Historical NULL means unverified;
    # restore/session changes never silently recover an old business intent.
    instance_id = Column(String(64), nullable=True)
    restore_epoch = Column(String(64), nullable=True)
    session_uid = Column(String(128), nullable=True)
    lifecycle_revision = Column(Integer, nullable=True)
    # The actual original member grant, not a credential or a guessed backfill.
    # Older unresolved rows have no proof and may only be explicitly resolved.
    membership_generation = Column(String(32), nullable=True)
    request_fingerprint = Column(String(64), nullable=True)
    business_date = Column(Date, nullable=True)
    result_entity_id = Column(Integer, nullable=True)
    result_fingerprint = Column(String(64), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
