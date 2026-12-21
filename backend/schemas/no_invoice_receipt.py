"""无票销售和一笔公司全额收款的原始事实。"""
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from enums import PaymentStatus
from schemas.order import NoInvoiceSaleCreate, NoInvoiceSaleItem
from .common import CalendarDate


class _SaleItem(NoInvoiceSaleItem):
    model_config = ConfigDict(extra="forbid")


class _UnpaidSale(NoInvoiceSaleCreate):
    model_config = ConfigDict(extra="forbid")
    customer_id: int = Field(gt=0, description="本账本内已核实的买方 ID")
    payment_status: str = Field(
        default=PaymentStatus.UNPAID,
        description="销售初始状态只能是 unpaid，可省略；全额收款关联后自动结清，不能直接传 paid 或 partial。",
    )
    items: list[_SaleItem] = Field(
        min_length=1,
        description="至少一行。商品和服务均用本账本的 product_id、正整数 quantity 和含税成交单价 gross_unit_price。",
    )

    @field_validator("payment_status")
    @classmethod
    def _only_unpaid(cls, value):
        if value != PaymentStatus.UNPAID:
            raise ValueError("销售初始状态必须为未收款，最终状态由真实收款派生")
        return value


class NoInvoiceSaleWithReceiptCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sale: _UnpaidSale
    receipt_date: CalendarDate = Field(description="实际银行到账日期")
    bank_account_id: int = Field(gt=0, description="已核实的本账本公司到账账户 ID")
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2,
                            description="实际到账全款，必须与含税销售合计一致")
