"""Original manual-return business identity and immutable receipt.

The row is the original source, not a second attempt registry. An old row
without its key/fingerprint remains unknown and cannot be guessed or replaced.
"""
from decimal import Decimal
import hashlib
import json
from datetime import datetime

from enums import AccountMoveState
from commands.idempotency import normalize_key
from errors import BusinessError, ErrorCode
from finance_integration import get_existing_ledger_id
from operation_result import EntityType
from policy.business_date import as_local_datetime, as_business_date, require_return_not_before_order
from services.order_receipt_projection import original_return_receipt


def _reject_missing():
    return BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
        "field": "idempotency_key",
        "details": "退货正式登记必须使用首次实际用户意图的稳定键。旧客户端未提供，本次未记账。",
    }, ai_instruction="STOP_RETRYING. 先查原单已存在的退货，若是上次断响应沿用原已固定键；"
                      "未知原次成功与否不能随机换键。仅确认是真实另一笔退货时才建立该次意图的稳定键。")


def return_request_identity(cmd):
    key = normalize_key(cmd.idempotency_key)
    if not key or len(key) > 128:
        raise _reject_missing()
    if cmd.order_type not in ("sale", "purchase"):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details":"退货类型须为销售或采购"})
    if not cmd.return_date:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details":"实际退货日期必填"})
    # Same actual local business occurrence, not an arbitrary corrected date.
    try:
        original_date = cmd.return_date if isinstance(cmd.return_date,datetime) else datetime.fromisoformat(str(cmd.return_date))
        original_date = as_local_datetime(original_date)
    except (ValueError,TypeError) as exc:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details":"实际退货日期格式错误"}) from exc
    values = []
    for item in cmd.items:
        pid, qty = item["product_id"], Decimal(str(item["quantity"]))
        if type(pid) is not int or pid <= 0 or not qty.is_finite() or qty <= 0 or qty != qty.to_integral_value():
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details":"退货明细必须使用原单商品ID和正整数实际数量"})
        values.append((pid,int(qty)))
    if not values or len({p for p,_ in values}) != len(values):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details":"退货明细为空或同一商品重复"})
    facts=[cmd.order_type,cmd.order_id,original_date.isoformat(),cmd.reason,
           sorted(values),cmd.red_invoice_id]
    digest=hashlib.sha256(json.dumps(facts,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
    return key,digest




def _return_models(cmd):
    from models import PurchaseOrder, SaleOrder
    from models_finance import PurchaseReturn, SaleReturn
    return (SaleOrder,SaleReturn,EntityType.SALE_RETURN.value) if cmd.order_type=="sale" else (
        PurchaseOrder,PurchaseReturn,EntityType.PURCHASE_RETURN.value)


def read_return_replay(cmd,db):
    from models_finance import AccountMove
    key,fingerprint=return_request_identity(cmd)
    model,ret_model,source_kind=_return_models(cmd)
    ledger=get_existing_ledger_id(db,cmd.account_id)
    if ledger is None:
        return None
    rows=db.query(ret_model).filter_by(ledger_id=ledger,idempotency_key=key).all()
    if not rows:
        return None
    if len(rows)!=1 or rows[0].request_fingerprint!=fingerprint or rows[0].original_order_id!=cmd.order_id:
        raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,data={
            "details":"同一稳定键的原次退货事实不同或证据冲突。本次没有登记，请核对原单。",
        },ai_instruction="STOP_RETRYING. 修改事实不是另一笔；先核对原回执，不要换键重录。")
    doc=rows[0]
    order=db.query(model).filter_by(account_id=cmd.account_id,id=doc.original_order_id).one_or_none()
    move=db.query(AccountMove).filter_by(id=doc.move_id,ledger_id=ledger,source_type=source_kind,
                                          source_id=doc.id,state=AccountMoveState.POSTED,is_reversal=False).one_or_none()
    if (order is None or move is None or doc.status!="posted"
            or move.date_l1!=as_business_date(doc.return_date_l1)):
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={
            "field":"original_return_receipt","field_label":"原退货回执、原单及历史原凭证，待核对",
        })
    order.return_receipt=original_return_receipt(doc)
    order.idempotent_replay=True
    return order


def validate_return_request(cmd,db):
    return_request_identity(cmd)
    model,_,_= _return_models(cmd)
    order=db.query(model).filter_by(account_id=cmd.account_id,id=cmd.order_id).one_or_none()
    if order is None:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,data={"order_type":"销售单" if cmd.order_type=="sale" else "采购单",
                                                                  "order_id":cmd.order_id})
    require_return_not_before_order(cmd.return_date,order.sale_date_l1 if cmd.order_type=="sale" else order.purchase_date_l1,order.order_no)
    from enums import OrderStatus
    from models import Product
    from ._no_invoice_receipt import _approval_label, _product_label
    if order.status != OrderStatus.COMPLETED:
        raise BusinessError(code=ErrorCode.ORDER_INVALID_STATE,
                            data={"status":order.status,"action":"退货"})
    original={item.product_id:item.quantity_l1 for item in order.items}
    labels=[]
    for item in cmd.items:
        product=db.query(Product).filter_by(account_id=cmd.account_id,id=item["product_id"]).one_or_none()
        if product is None or original.get(item["product_id"],0)<item["quantity"]:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details":"退货商品或实际数量不属于原单"})
        labels.append(f"「{_product_label(product.name)[:36]}」#{product.id}×{item['quantity']}")
    label="销售退货" if cmd.order_type=="sale" else "采购退货"
    details="；".join(labels[:4])
    if len(labels)>4:
        details+=f"；另{len(labels)-4}项见实际预演明细"
    red=f"；依据红票#{cmd.red_invoice_id}" if cmd.red_invoice_id is not None else ""
    cmd.approval_summary=(f"{label}，原单「{_approval_label(order.order_no)}」#{order.id}，"
                          f"实际日期{as_business_date(cmd.return_date)}；{details}{red}；不自动登记退款")
    if cmd.order_type=="purchase":
        if cmd.red_invoice_id is not None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"采购红票走实际红票来源入口，不混在普通退货请求"})
        from services.personal_advance_link import require_independent_purchase_return_source
        require_independent_purchase_return_source(db,cmd.account_id,order)


def preview_purchase_return(cmd, db, *, write_intent):
    """Read-only source/amount preparation for the real purchase return request.

    This neither reserves a confirmation nor writes an allocation. The caller
    provides a fresh actual write-intent proof checked within its read snapshot;
    the formal dispatcher independently reacquires authority and the write lock.
    """
    from commands.base import _assert_period_open
    from ledger_authority import require_authorized_ledger
    from ._purchase import prepare_purchase_return

    require_authorized_ledger(db,account_id=cmd.account_id,authority=write_intent,
                              write=False,check_write_intent=True)
    if cmd.order_type != "purchase":
        raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"本预演仅用于采购退货"})
    # An exact old receipt may be read before the current-period/advance gates,
    # just as the formal replay. Changing the request under its key is rejected.
    prior=read_return_replay(cmd,db)
    if prior is not None:
        receipt=prior.return_receipt
        return {"preview_scope":"original_receipt","status":"already_recorded","idempotent_replay":True,
                "return_receipt":receipt,"amount_with_tax":receipt["total_with_tax"],
                "message":"已找到同一原次退货回执，只读回显；未新增退货、凭证或退款。"}
    _assert_period_open(cmd,db)
    validate_return_request(cmd,db)
    order,return_dt,_,_,cost,tax,gross=prepare_purchase_return(db,cmd.account_id,cmd.order_id,
                                                                      cmd.return_date,cmd.items)
    return {"preview_scope":"source_facts","order_id":order.id,"return_date":return_dt.date().isoformat(),
            "idempotent_replay":False,"amount_with_tax":format(gross,"f"),
            "cost_return":format(cost,"f"),"input_vat_reversal":format(tax,"f"),
            "message":"已核原采购来源、垫付责任及本次退货金额；仅只读预演，未写入、未发起确认。"
                      "正式提交仍须重新核实权限、期间及实际库存，不自动登记退款。"}


def record_return_request(cmd,db,result):
    from commands.contract import AuditRecord
    receipt=result.return_receipt
    return (AuditRecord("record_return_request",EntityType.SALE_RETURN.value if cmd.order_type=="sale" else EntityType.PURCHASE_RETURN.value,
                        receipt["return_id"],"记录本次正式退货原次回执",
                        business_source={"original_purchase_or_sale_id":cmd.order_id,"kind":"manual_return_request_v1",
                                         "original_receipt":receipt,"fingerprint":return_request_identity(cmd)[1]}),)
