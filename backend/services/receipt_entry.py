"""Read-only receipt source preparation shared by posting, audit and impact verification."""


from typing import Any

from services.bank_account_source import require_bank_account
from enums import (
    ENUM_LABELS,
    InvoiceDirection,
    OrderStatus,
    PaymentMethod,
)
from errors import BusinessError, ErrorCode
from models import Invoice, SaleOrder
from operation_result import EntityType
from schemas.receipt import ReceiptCreate
from services.receivable_status import invoice_linked_customer_sale


def _require_live_receipt_invoice(db: Any, account_id: int, invoice_id: int):
    invoice = db.query(Invoice).filter(Invoice.id == invoice_id, Invoice.account_id == account_id).first()
    if invoice is None:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": "当前账本的发票", "order_id": invoice_id})
    if invoice.direction != InvoiceDirection.OUT or invoice.is_reversed or invoice.is_red_invoice:
        raise BusinessError(code=ErrorCode.ORDER_INVALID_STATE,
                            data={"status": "非有效销项蓝票", "action": "登记客户收款"},
                            ai_instruction="STOP_RETRYING. 先核对有效原单，不拿进项、红票或已冲红发票收款。")
    order = invoice_linked_customer_sale(db, account_id, invoice_id)
    if order is None:
        raise BusinessError(
            code=ErrorCode.ORDER_INVALID_STATE,
            data={"status": "发票未关联本账本有明确客户的有效销售单", "action": "登记客户收款"},
            ai_instruction="STOP_RETRYING. 先核对发票、销售单和客户归属，不能按名称猜客户或借别的销售单入账。",
        )
    return order


def prepare_receipt(db: Any, account_id: int, data: ReceiptCreate):
    """收款写入前的唯一准备入口，正式执行与 MCP 预演共用。"""
    sale_order = None
    if data.related_entity_type == EntityType.INVOICE.value:
        sale_order = _require_live_receipt_invoice(db, account_id, data.related_entity_id)
    if data.related_entity_type == EntityType.SALE_ORDER.value:
        sale_order = db.query(SaleOrder).filter(
            SaleOrder.id == data.related_entity_id,
            SaleOrder.account_id == account_id,
        ).first()
        # 核销对象必须查得回原表：单号对不上就不收款，不留挂空的核销引用
        if sale_order is None:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                data={"order_type": "销售单", "order_id": data.related_entity_id})
        if sale_order.status != OrderStatus.COMPLETED:
            raise BusinessError(
                code=ErrorCode.ORDER_INVALID_STATE,
                data={"status": ENUM_LABELS["order_status"].get(sale_order.status, "未确认"), "action": "收款"},
                ai_instruction="STOP_RETRYING. 仅可对已确认入账的销售单收款，提前到账请按预收处理。",
            )
    if data.receipt_method != PaymentMethod.COMPANY or data.bank_account_id is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "bank_account_id", "field_label": "本账本实际公司到账账户",
                  "details": "个人代收、现金及账户不明的收款本次不登记。"},
            ai_instruction="STOP_RETRYING. 先核对到账凭据和本账本账户，不默认首户、不改记银行或个人垫付。",
        )
    require_bank_account(db, account_id, data.bank_account_id)
    return sale_order
