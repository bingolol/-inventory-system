"""Read-only projections of original order and return receipts."""
import models

from enums import AccountMoveState, PaymentMethod
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from services.no_invoice_receipt_status import current_order_state, make_original_receipt, read_original_receipt

def purchase_receipt_payload(db, order: models.PurchaseOrder, *, replay: bool) -> dict:
    kind = EntityType.PURCHASE_ORDER.value
    original = read_original_receipt(db, order, kind) if replay else make_original_receipt(order, kind)
    advance_state=None
    if order.payment_method==PaymentMethod.PRIVATE_ADVANCE:
        rows=db.query(models.PersonalAdvance).filter_by(account_id=order.account_id,settled_entity_type=kind,settled_entity_id=order.id).all()
        if len(rows)!=1:
            raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"personal_advance","field_label":"原实际个人垫付明细（旧缺证待核）"})
        pa=rows[0];amount=pa.amount_l2 if pa.amount_l2 is not None else pa.amount_l1
        advance_state={"advance_id":pa.id,"advancer_name":pa.advancer_name,"advance_date":pa.advance_date_l1.date().isoformat(),
                         "amount":format(amount,"f"),"repayment_status":pa.repayment_status,"is_reversed":bool(pa.is_reversed)}
        if not replay:
            original["personal_advance"]={k:advance_state[k] for k in ("advance_id","advancer_name","advance_date","amount")}
        elif original is None or original.get(EntityType.PERSONAL_ADVANCE.value)!={k:advance_state[k] for k in ("advance_id","advancer_name","advance_date","amount")}:
            raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"original_personal_advance_receipt",
                "field_label":"原个人垫付首次成功回执，旧缺证仅待核不重录"})
    return {
        "purchase_id": order.id,
        "order_no": order.order_no,
        "source_type": order.source_type,
        "supplier_id": order.supplier_id,
        "inventory_account_code": order.inventory_account_code_l3,
        "payment_method": order.payment_method,
        "payment_status": order.payment_status,
        "total_price": order.total_price_l1,
        "tax_amount": order.tax_amount_l1,
        "idempotent_replay": replay,
        "original_receipt": original,
        "current": {**current_order_state(db, order, kind),"personal_advance":advance_state},
    }


def sale_receipt_payload(db, order: models.SaleOrder, *, replay: bool) -> dict:
    kind = EntityType.SALE_ORDER.value
    original = read_original_receipt(db, order, kind) if replay else make_original_receipt(order, kind)
    return {
        "sale_id": order.id,
        "order_no": order.order_no,
        "source_type": order.source_type,
        "customer_id": order.customer_id,
        "total_price": order.total_price_l1,
        "tax_amount": order.tax_amount_l1,
        "payment_status": order.payment_status,
        "idempotent_replay": replay,
        "original_receipt": original,
        "current": current_order_state(db, order, kind),
    }


def original_return_receipt(doc):
    return {
        "return_id":doc.id, "order_id":doc.original_order_id, "return_no":doc.return_no,
        "return_date":doc.return_date_l1.isoformat(),
        "total_with_tax":format(doc.total_with_tax_l1,"f"), "move_id":doc.move_id,
    }



def attempt_order_receipt(db,scope,row):
    """Read the actual order/return evidence for a durable attempt."""
    from models_finance import AccountMove, PurchaseReturn, SaleReturn
    from policy.business_date import as_business_date
    from services.no_invoice_receipt_status import current_order_state, read_original_receipt, original_request_history

    def invalid(message="原次请求或原单指向无法安全核对，请先人工确认，不能另录同一笔"):
        return BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": message})

    sale=row.entry.startswith("sale")
    kind=EntityType.SALE_ORDER.value if sale else EntityType.PURCHASE_ORDER.value
    model=models.SaleOrder if sale else models.PurchaseOrder
    if row.entry.endswith("_return"):
        ret_model=SaleReturn if sale else PurchaseReturn
        ret_kind=EntityType.SALE_RETURN.value if sale else EntityType.PURCHASE_RETURN.value
        ret=db.query(ret_model).filter_by(ledger_id=scope.gl_ledger_id,idempotency_key=row.request_key).one_or_none()
        if ret is None:return None
        order=db.query(model).filter_by(account_id=scope.account_id,id=ret.original_order_id).one_or_none()
        move=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,id=ret.move_id,
                 source_type=ret_kind,source_id=ret.id,state=AccountMoveState.POSTED,is_reversal=False).one_or_none()
        if order is None or move is None or ret.status!="posted" or move.date_l1!=as_business_date(ret.return_date_l1):
            raise invalid("原退货回执、原单和原凭证未核实")
        if not ret.request_fingerprint:
            raise invalid("原退货缺真实首次摘要，不能解释成成功新原次")
        record=original_return_receipt(ret)
        record["current"]=current_order_state(db,order,kind)
        return order.id,ret.id,ret.request_fingerprint,record
    order=db.query(model).filter_by(account_id=scope.account_id,idempotency_key=row.request_key).one_or_none()
    if order is None:return None
    if order.source_type!="no_invoice":
        raise invalid()
    origin=read_original_receipt(db,order,kind)
    history=original_request_history(db,scope.account_id,kind,order.id)
    record={"order_id":order.id,"order_no":origin["order_no"] if origin else order.order_no,
            "total_price":origin["total_price"] if origin else None,"tax_amount":origin["tax_amount"] if origin else None,
            "inventory_account_code":origin["inventory_account_code"] if origin else None,
            "original_facts_available":origin is not None,"current":current_order_state(db,order,kind)}
    if not sale:
        # The direct purchase receipt and the durable attempt must use the
        # same current-state projection, including an explicit null advance
        # for company-paid purchases. Never infer a personal advance.
        verified=purchase_receipt_payload(db,order,replay=True)
        if order.payment_method=="private_advance":
            record["personal_advance"]=verified["original_receipt"]["personal_advance"]
        record["current"]=verified["current"]
    return order.id,order.id,history.get("fingerprint") if history else None,record
