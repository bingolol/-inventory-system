"""受授权附件的持久归属，不修改已过账业务原记录。"""
from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, text

from database import Base


class BusinessImageAttachment(Base):
    __tablename__ = "business_image_attachments"
    id = Column(String(32), primary_key=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True)
    ledger_uid = Column(String(32), ForeignKey("accounts.ledger_uid"), nullable=False)
    entity_kind = Column(String(20), nullable=False)
    entity_id = Column(Integer, nullable=True)
    uploader_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    filename = Column(String(255), nullable=False)
    mime_type = Column(String(30), nullable=False)
    legacy_ref = Column(String(500), nullable=True)
    legacy_digest = Column(String(64), nullable=True)
    stored_name = Column(String(45), nullable=False, unique=True)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    retired_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index("uq_active_business_image", "ledger_uid", "entity_kind", "entity_id",
              unique=True, sqlite_where=text("retired_at IS NULL AND entity_id IS NOT NULL")),
    )


class BusinessPdfOriginal(Base):
    """只用不透明ID和已核实实际发票关联，不把旧机器绝对路径当权限。"""
    __tablename__ = "business_pdf_originals"

    id = Column(String(32), primary_key=True)
    account_id = Column(Integer, ForeignKey("accounts.id"), nullable=False, index=True)
    ledger_uid = Column(String(32), ForeignKey("accounts.ledger_uid"), nullable=False)
    uploader_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    invoice_id = Column(Integer, ForeignKey("invoices.id"), nullable=True, index=True)
    stored_name = Column(String(45), nullable=False, unique=True)
    digest = Column(String(64), nullable=False)
    legacy_ref = Column(String(500), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
