"""税款缴款差异视图 schema（只读展示）— 与写路径 schema（schemas/finance.py）分文件。

每行并列三个口径：申报（declared_amount_for 口径）、正式缴款（tax_paid_amount
口径）、缴款登记（登记行合计）；缺申报快照时申报侧为 None，不当作 0。
"""
from datetime import date
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel


class TaxPaymentDeclaredSourceOut(BaseModel):
    """申报侧来源：快照 id + 基准依据 + 申报日期（缺证待核时日期为空）。"""
    snapshot_id: int
    basis: str
    declared_date: Optional[date] = None


class TaxPaymentPaidEntryOut(BaseModel):
    """正式缴款逐笔来源。"""
    payment_id: int
    payment_date: Optional[date] = None
    amount: Decimal


class TaxPaymentRegisteredEntryOut(BaseModel):
    """登记行逐笔来源：双日期并存保留，不覆盖任何一方。"""
    registration_id: int
    amount: Decimal
    tax_office_query_date: Optional[date] = None
    personal_payment_date: Optional[date] = None
    payer_name: Optional[str] = None
    verification_status: str
    date_relation_status: str


class TaxPaymentDifferenceRowOut(BaseModel):
    tax_type: str
    tax_type_label: str
    period: str
    declared_amount: Optional[Decimal] = None
    paid_amount: Decimal
    registered_amount: Decimal
    total_paid_amount: Decimal
    difference: Optional[Decimal] = None
    status: str
    status_label: str
    declared_source: Optional[TaxPaymentDeclaredSourceOut] = None
    paid_source: list[TaxPaymentPaidEntryOut] = []
    registered_source: list[TaxPaymentRegisteredEntryOut] = []


class TaxPaymentDifferenceCountsOut(BaseModel):
    rows: int
    matched: int
    unmatched: int
    declared_unpaid: int
    payment_without_declaration: int


class TaxPaymentDifferencesOut(BaseModel):
    rows: list[TaxPaymentDifferenceRowOut] = []
    counts: TaxPaymentDifferenceCountsOut
    notes: list[str] = []
