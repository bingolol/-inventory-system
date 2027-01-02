"""税款缴款差异视图 schema（只读展示）— 与写路径 schema（schemas/finance.py）分文件。

每行并列三个口径：申报（declared_amount_for 口径）、正式缴款（tax_paid_amount
口径）、缴款登记（登记行合计）；缺申报快照时申报侧为 None，不当作 0。
"""
from __future__ import annotations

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
    declaration_id: Optional[int] = None
    payment_date: Optional[date] = None
    amount: Decimal


class TaxPaymentRegisteredEntryOut(BaseModel):
    """登记行逐笔来源：双日期并存保留，不覆盖任何一方。"""
    registration_id: int
    declaration_id: Optional[int] = None
    amount: Decimal
    tax_office_query_date: Optional[date] = None
    personal_payment_date: Optional[date] = None
    payer_name: Optional[str] = None
    verification_status: str
    date_relation_status: str


class IncomeTaxDebitBalanceEntryOut(BaseModel):
    """借方余额构成里的单笔缴款：属期、金额、日期与同属期申报快照缺口。"""
    payment_id: int
    tax_period: Optional[str] = None
    payment_date: Optional[date] = None
    amount: Decimal
    declaration_snapshot_id: Optional[int] = None


class IncomeTaxDebitBalanceOut(BaseModel):
    """222105 借方余额视角（#296）：缴款已入账而计提未核实时性质待核。

    口径与月结引擎一致：accrued_net=计提族净发生（贷方为正）；paid_net=缴款族
    净发生（借方为正）；恒等式 借差 = paid_net − accrued_net + other_net；
    debit_balance=借差为正时的绝对值。只读展示，不推定性质。
    """
    account_code: str
    account_name: str
    debit_balance: Decimal
    accrued_net: Decimal
    paid_net: Decimal
    other_net: Decimal
    entries: list[IncomeTaxDebitBalanceEntryOut] = []
    status: str
    status_label: str
    note: str


class TaxPaymentVersionEvidenceOut(BaseModel):
    paid_by_version: dict[str, Decimal]
    payment_count_by_version: dict[str, int]
    registration_count_by_version: dict[str, int]
    review_required: bool


class TaxPaymentDifferenceRowOut(BaseModel):
    tax_type: str
    tax_type_label: str
    period: str
    declared_amount: Optional[Decimal] = None
    paid_amount: Decimal
    registered_amount: Decimal
    total_paid_amount: Decimal
    difference: Optional[Decimal] = None
    unverified_arithmetic_difference: Optional[Decimal] = None
    basis_review_required: bool
    payment_version_evidence: TaxPaymentVersionEvidenceOut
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
    declaration_incomplete: int
    declaration_basis_review: int


class TaxPaymentDifferencesOut(BaseModel):
    rows: list[TaxPaymentDifferenceRowOut] = []
    counts: TaxPaymentDifferenceCountsOut
    notes: list[str] = []
    income_tax_debit_balance: Optional[IncomeTaxDebitBalanceOut] = None
    income_tax_debit_balance: Optional[IncomeTaxDebitBalanceOut] = None
