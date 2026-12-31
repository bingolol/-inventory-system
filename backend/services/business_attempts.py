"""One persisted original business attempt and its authorized source receipt.

Reuses the existing pending_no_invoice_attempts control table. The immutable
business receipt remains the actual order/return row, never this control row.
"""
import hashlib
import json
from uuid import uuid4

from commands.impact_runtime import actual_auth_scope
from errors import BusinessError, ErrorCode
from models_facts import PendingNoInvoiceAttempt
from operation_result import EntityType
from policy.business_date import as_business_date
from pydantic import ValidationError

ENTRY_KINDS = frozenset({"sale","purchase",EntityType.SALE_RETURN.value,EntityType.PURCHASE_RETURN.value,"inventory_adjust"})


def invalid(message="原次请求或原单指向无法安全核对，请先人工确认，不能另录同一笔"):
    return BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details":message})


def _identity_error():
    return BusinessError(code=ErrorCode.INSTANCE_MISMATCH,
                         data={"reason_code":"attempt_authority_unverified"})


def require_entry(entry):
    if entry not in ENTRY_KINDS:
        raise invalid("未知原次业务类型")
    return entry


def attempt_scope(db,account_id):
    return actual_auth_scope(db,account_id,write=False)


def load_slot(db,scope,entry,attempt_id=None):
    require_entry(entry)
    query=db.query(PendingNoInvoiceAttempt).filter_by(
        account_id=scope.account_id,ledger_uid=scope.ledger_uid,workspace_id=scope.workspace_id,
        user_id=int(scope.authenticated_user_id),entry=entry)
    if attempt_id:
        query=query.filter_by(attempt_id=attempt_id)
    row=query.one_or_none()
    if row is None:
        if attempt_id:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,data={"order_type":"待核对业务原次","order_id":0})
        foreign=db.query(PendingNoInvoiceAttempt).filter(
            PendingNoInvoiceAttempt.ledger_uid==scope.ledger_uid,
            PendingNoInvoiceAttempt.user_id==int(scope.authenticated_user_id),
            PendingNoInvoiceAttempt.entry==entry,
            PendingNoInvoiceAttempt.workspace_id!=scope.workspace_id).first()
        if foreign:
            raise _identity_error()
    return row


def source_scope(row,scope):
    """Historical missing facts are never labelled as current authorization."""
    if (row.account_id!=scope.account_id or row.ledger_uid!=scope.ledger_uid
            or row.workspace_id!=scope.workspace_id or row.user_id!=int(scope.authenticated_user_id)):
        raise _identity_error()
    if not all((row.instance_id,row.restore_epoch,row.session_uid,row.lifecycle_revision,
                row.request_fingerprint,row.business_date)):
        return "unknown"
    if row.instance_id!=scope.instance_id or row.restore_epoch!=scope.restore_epoch:
        return "unknown"
    if type(row.lifecycle_revision) is not int or not 0<row.lifecycle_revision<=scope.lifecycle_revision:
        return "unknown"
    if row.lifecycle_revision<scope.lifecycle_revision:
        # Same durable owner and restore generation, but the old write authority
        # is no longer valid. Only explicitly reviewed control resolution is allowed.
        return "lifecycle_changed"
    return "current" if row.session_uid==scope.session_uid else "session_changed"


def review_fingerprint(row,scope):
    if source_scope(row,scope)!="lifecycle_changed":
        return row.request_fingerprint
    # Do not let a confirmation displayed before disable/re-enable authorize a
    # disposal in the new generation. Bind review to actual current authority.
    facts=("resolve_stale_lifecycle_attempt",row.attempt_id,row.request_fingerprint,
           row.lifecycle_revision,scope.account_id,scope.ledger_uid,scope.workspace_id,
           scope.instance_id,scope.restore_epoch,scope.authenticated_user_id,
           scope.session_uid,scope.lifecycle_revision,scope.membership_generation)
    return hashlib.sha256(json.dumps(facts,separators=(",",":")).encode()).hexdigest()


def child_spec(entry):
    from commands.orders import CreateNoInvoicePurchase,CreateNoInvoiceSale,ReturnOrder
    from commands.product_commands import AdjustInventory
    from schemas.order import NoInvoicePurchaseCreate,NoInvoiceSaleCreate,PurchaseReturnCreate,SaleReturnCreate,InventoryAttemptCreate

    return {
        "sale":(CreateNoInvoiceSale,NoInvoiceSaleCreate),
        "purchase":(CreateNoInvoicePurchase,NoInvoicePurchaseCreate),
        "sale_return":(ReturnOrder,SaleReturnCreate),
        "purchase_return":(ReturnOrder,PurchaseReturnCreate),
        "inventory_adjust":(AdjustInventory,InventoryAttemptCreate),
    }[require_entry(entry)]


def normalize_request(entry,payload,key):
    """The server allocates a stable key only on the first real prepared intent."""
    _,schema=child_spec(entry)
    facts=dict(payload)
    facts["idempotency_key"]=key
    if entry.endswith("_return"):
        order_id=facts.pop("order_id",None)
        if type(order_id) is not int or order_id<=0:
            raise invalid("先明确实际退货原单")
        try:
            request=schema.model_validate(facts).model_dump(mode="json")
        except ValidationError as exc:
            raise invalid("原次事实不符合实际退货输入规则") from exc
        request["order_id"]=order_id
        business_date=as_business_date(request["return_date"])
    else:
        try:
            request=schema.model_validate(facts).model_dump(mode="json")
        except ValidationError as exc:
            raise invalid("原次事实不符合实际购销输入规则") from exc
        if entry=="purchase" and request.get("payment_method")=="company":
            request.pop("advancer_name",None);request.pop("advance_date",None)
        business_date=as_business_date(request["adjust_date"] if entry=="inventory_adjust" else request["business_date"])
    raw=json.dumps(request,sort_keys=True,ensure_ascii=False,separators=(",",":"))
    return request, hashlib.sha256(raw.encode()).hexdigest(), business_date


def stored_request(row):
    if not row.request_json or row.result_order_id is not None:
        raise invalid()
    raw=json.loads(row.request_json)
    data,fingerprint,day=normalize_request(row.entry,raw,row.request_key)
    if raw!=data or (row.request_fingerprint is not None and row.request_fingerprint!=fingerprint):
        raise invalid("原次请求摘要不一致，禁止执行")
    if row.business_date is not None and row.business_date!=day:
        raise invalid("原次业务日期与持久事实不一致")
    return data,fingerprint,day


def prepare_identity(scope,entry,payload):
    attempt_id=uuid4().hex
    key=f"business-attempt-{scope.ledger_uid}-{attempt_id}"
    data,fingerprint,day=normalize_request(entry,payload,key)
    return attempt_id,key,data,fingerprint,day


def create_slot(db,scope,entry,identity):
    attempt_id,key,data,fingerprint,day=identity
    row=PendingNoInvoiceAttempt(
        attempt_id=attempt_id,workspace_id=scope.workspace_id,account_id=scope.account_id,
        ledger_uid=scope.ledger_uid,user_id=int(scope.authenticated_user_id),entry=entry,
        request_key=key,request_json=json.dumps(data,sort_keys=True,ensure_ascii=False,separators=(",",":")),
        instance_id=scope.instance_id,restore_epoch=scope.restore_epoch,session_uid=scope.session_uid,
        lifecycle_revision=scope.lifecycle_revision,request_fingerprint=fingerprint,business_date=day)
    db.add(row);db.flush()
    return row


def source_receipt(db,scope,row):
    """Read durable result through actual original-row keys and same ledger ownership."""
    import models
    from models_finance import AccountMove,PurchaseReturn,SaleReturn
    from services.no_invoice_receipt_status import current_order_state,read_original_receipt,original_request_history
    from commands.orders._return_request import original_return_receipt

    if row.entry=="inventory_adjust":
        from services.inventory_adjustment_source import original,receipt
        stock=db.query(models.StockMove).filter_by(account_id=scope.account_id,adjustment_request_key=row.request_key).one_or_none()
        if stock is None:return None
        verified=original(db,scope.account_id,stock.product_id,stock.source_id)
        record=receipt(db,scope.account_id,scope.gl_ledger_id,verified)
        return stock.source_id,stock.id,stock.adjustment_request_fingerprint,record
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
                 source_type=ret_kind,source_id=ret.id,state="posted",is_reversal=False).one_or_none()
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
    if not sale and order.payment_method=="private_advance":
        from commands.orders._no_invoice import _order_payload
        verified=_order_payload(db,order,replay=True)
        record["personal_advance"]=verified["original_receipt"]["personal_advance"]
        record["current"]=verified["current"]
    return order.id,order.id,history.get("fingerprint") if history else None,record


def verify_committed(db,scope,row):
    result=source_receipt(db,scope,row)
    if (result is None or row.result_order_id!=result[0] or row.request_json is not None
            or (row.result_entity_id is not None and row.result_entity_id!=result[1])
            or (row.result_fingerprint is not None and row.result_fingerprint!=result[2])):
        raise invalid("持久原次与原成功回执不一致")
    return result


def require_unrecorded(db,scope,row):
    """Prove that only the control row was prepared, never a real posting.

    The original child and its voucher/stock/payment evidence commit atomically.
    Check the actual keyed source *and* the successful parent audit; partial or
    contradictory evidence is not a license to discard.
    """
    from models import OperationLog

    stored_request(row)
    if row.result_entity_id is not None or row.result_fingerprint is not None:
        raise invalid("原次存在部分成功回执，不能当作未登记放弃")
    if source_receipt(db,scope,row) is not None:
        raise invalid("真实原单已经存在，不得以放弃未登记来清理")
    if db.query(OperationLog.id).filter(
            OperationLog.account_id==scope.account_id,
            OperationLog.operation=="execute_business_attempt",
            OperationLog.business_source["attempt_id"].as_string()==row.attempt_id).first():
        raise invalid("已有成功原次审计，不得以放弃未登记来清理")


def describe_attempt(db,scope,row):
    if row is None:return None
    state_scope=source_scope(row,scope)
    base={"attempt_id":row.attempt_id,"entry":row.entry,"scope_state":state_scope,
          "requires_reauthorization":state_scope in ("session_changed","lifecycle_changed"),
          "review_fingerprint":review_fingerprint(row,scope)}
    if row.result_order_id is not None:
        result=verify_committed(db,scope,row)
        return {**base,"state":"committed" if result[2] else "needs_review",
                "receipt":result[3],"original_facts_available":bool(result[2])}
    data,_,_=stored_request(row)
    review={k:data[k] for k in ("business_date","items","payment_status","payment_method","purpose",
                                "tax_rate","return_date","order_id","red_invoice_id") if k in data}
    if state_scope!="unknown" and row.entry=="purchase" and data.get("payment_method")=="private_advance":
        review["advancer_name"]=data.get("advancer_name");review["advance_date"]=data.get("advance_date")
    review["partner_id"]=data.get("customer_id",data.get("supplier_id"))
    review["has_notes"]=bool(data.get("notes")); review["has_evidence"]=bool(data.get("evidence"))
    review["has_reason"]=bool(data.get("reason"))
    if row.entry=="inventory_adjust":
        from models import Product
        product=db.query(Product).filter_by(account_id=scope.account_id,id=data["product_id"]).one_or_none()
        review.update({k:data[k] for k in ("product_id","quantity","adjust_date","reason","unit_cost","approved","disposition","gain_account_code") if k in data})
        review["product_name"]=product.name if product else None
    if row.entry.endswith("_return"):
        from models import SaleOrder,PurchaseOrder,Product
        model=SaleOrder if row.entry=="sale_return" else PurchaseOrder
        order=db.query(model).filter_by(account_id=scope.account_id,id=data.get("order_id")).one_or_none()
        if order is not None:
            review["order_no"]=order.order_no
            review["original_order_total"]=str(order.total_price_l1)
            original={item.product_id:item.quantity_l1 for item in order.items}
            product_ids={item.get("product_id") for item in review.get("items",[])}
            products={p.id:p.name for p in db.query(Product).filter(Product.account_id==scope.account_id,Product.id.in_(product_ids))}
            review["items"]=[dict(item,product_name=products.get(item["product_id"]),
                                  original_quantity=original.get(item["product_id"])) for item in review.get("items",[])]
        review["reason"]=data.get("reason")
    if state_scope=="lifecycle_changed":
        try:
            require_unrecorded(db,scope,row)
        except BusinessError:
            # A contradiction may require human reconciliation, never old execution.
            return {**base,"state":"needs_review","review":review,
                    "original_facts_available":True,"can_discard_not_recorded":False}
        return {**base,"state":"reserved","review":review,
                "original_facts_available":True,"can_discard_not_recorded":True}
    return {**base,"state":"reserved" if state_scope!="unknown" else "needs_review","review":review,
            "original_facts_available":state_scope!="unknown"}


def child_command(row,scope,operator):
    data,_,_=stored_request(row)
    command,schema=child_spec(row.entry)
    account=scope.account_id
    if row.entry.endswith("_return"):
        order_id=data.pop("order_id")
        info=schema.model_validate(data)
        return command(account_id=account,operator=operator,order_type=row.entry.split("_")[0],
                       order_id=order_id,return_date=info.return_date,reason=info.reason,
                       items=[{"product_id":i.product_id,"quantity":i.quantity} for i in info.items],
                       idempotency_key=row.request_key,red_invoice_id=getattr(info,"red_invoice_id",None))
    if row.entry=="inventory_adjust":
        return command(account_id=account,operator=operator,**schema.model_validate(data).model_dump())
    return command(account_id=account,operator=operator,data=schema.model_validate(data))
