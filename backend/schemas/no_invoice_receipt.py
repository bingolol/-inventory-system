"""无票销售和一笔公司全额收款的原始事实。"""
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from enums import PaymentStatus
from schemas.order import NoInvoiceSaleCreate, NoInvoiceSaleItem


class _SaleItem(NoInvoiceSaleItem):
    model_config = ConfigDict(extra="forbid")


class _UnpaidSale(NoInvoiceSaleCreate):
    model_config = ConfigDict(extra="forbid")
    customer_id: int = Field(gt=0, description="本账本内已核实的买方 ID")
    payment_status: str = PaymentStatus.UNPAID
    items: list[_SaleItem] = Field(min_length=1)

    @field_validator("payment_status")
    @classmethod
    def _only_unpaid(cls, value):
        if value != PaymentStatus.UNPAID:
            raise ValueError("销售初始状态必须为未收款，最终状态由真实收款派生")
        return value


class NoInvoiceSaleWithReceiptCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sale: _UnpaidSale
    receipt_date: datetime = Field(description="实际银行到账日期")
    bank_account_id: int = Field(gt=0, description="已核实的本账本公司到账账户 ID")
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2,
                            description="实际到账全款，必须与含税销售合计一致")
