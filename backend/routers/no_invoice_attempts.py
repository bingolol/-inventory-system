
"""手工无票订单的持久原次，不变更购销命令、金额、凭证和外部旧入口。"""

from dataclasses import dataclass
from uuid import uuid4

from fastapi import APIRouter, Depends, Header
from pydantic import ValidationError
from sqlalchemy.orm import Session

import models
from account_dep import get_account_id
from commands.base import dispatch
from database import get_db
from dependencies import get_user_from_token
from enums import OrderSourceKind
from errors import BusinessError, ErrorCode
from instance_identity import get_runtime_identity
from models_facts import PendingNoInvoiceAttempt
from routers._commands import write_transaction
from uow import begin_immediate


@dataclass(frozen=True)
class VerifiedAttemptScope:
    workspace_id: str
    account_id: int
    ledger_uid: str
    user_id: int
    username: str


def _scope(db, account_id, ledger_uid, authorization):
    if not authorization.startswith("Bearer "):
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    user = get_user_from_token(authorization[7:], db)
    if user is None:
        raise BusinessError(code=ErrorCode.AUTH_TOKEN_INVALID)
    if user.must_change_password:
        raise BusinessError(code=ErrorCode.PASSWORD_CHANGE_REQUIRED)
    if user.role != "admin" and not db.query(models.UserAccount.id).filter_by(
            account_id=account_id, user_id=user.id).first():
        raise BusinessError(code=ErrorCode.ACCOUNT_ACCESS_DENIED)
    account = db.get(models.Account, account_id)
    if account is None or not ledger_uid or account.ledger_uid != ledger_uid:
        raise BusinessError(code=ErrorCode.INSTANCE_MISMATCH,
                            message="原次所属账套身份已变，请重新选择并核对原单")
    return VerifiedAttemptScope(
        get_runtime_identity()["workspace_id"], account.id, account.ledger_uid, user.id, user.username)


def _invalid():
    return BusinessError(code=ErrorCode.VALIDATION_ERROR,
                         message="原次请求或原单指向无法安全核对，请先人工确认，不能另录同一笔")


def _slot(db, scope, entry, attempt_id=None):
    query = db.query(PendingNoInvoiceAttempt).filter_by(
        workspace_id=scope.workspace_id, account_id=scope.account_id, ledger_uid=scope.ledger_uid,
        user_id=scope.user_id, entry=entry)
    if attempt_id is not None:
        query = query.filter_by(attempt_id=attempt_id)
    row = query.one_or_none()
    if row is None and attempt_id is None and db.query(PendingNoInvoiceAttempt.attempt_id).filter(
            PendingNoInvoiceAttempt.workspace_id != scope.workspace_id,
            PendingNoInvoiceAttempt.ledger_uid == scope.ledger_uid,
            PendingNoInvoiceAttempt.entry == entry,
            PendingNoInvoiceAttempt.user_id == scope.user_id).first():
        raise BusinessError(code=ErrorCode.INSTANCE_MISMATCH,
                            message="本副本有来自另一工作区的待核对原次，请先在原工作区核对")
    if row is None and attempt_id is not None:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": "待核对无票单", "order_id": 0})
    return row


def build_no_invoice_attempt_router(*, entry, command, schema, order_model, audit_rejection):
    """购销各自沿用原有输入模型、正式命令及失败留痕。"""
    router = APIRouter(prefix="/no-invoice/attempt")
    order_type = "销售单" if entry == "sale" else "采购单"

    def source_order(db, scope, row):
        order = db.query(order_model).filter_by(
            account_id=scope.account_id, idempotency_key=row.request_key).one_or_none()
        if order is not None and order.source_type != OrderSourceKind.NO_INVOICE:
            raise _invalid()
        return order

    def original(row):
        if not row.request_json or row.result_order_id is not None:
            raise _invalid()
        try:
            stored = schema.model_validate_json(row.request_json)
        except ValidationError as error:
            raise _invalid() from error
        if stored.idempotency_key != row.request_key:
            raise _invalid()
        return stored

    def describe(db, scope, row):
        if row is None:
            return None
        if row.result_order_id is not None:
            order = source_order(db, scope, row)
            if order is None or order.id != row.result_order_id or row.request_json is not None:
                raise _invalid()
            return {"attempt_id": row.attempt_id, "state": "committed", "receipt": {
                "order_no": order.order_no, "order_id": order.id,
                "total_price": order.total_price_l1, "tax_amount": order.tax_amount_l1,
                "inventory_account_code": order.inventory_account_code_l3 if entry == "purchase" else None,
            }}
        data = original(row).model_dump(mode="json")
        return {"attempt_id": row.attempt_id, "state": "reserved", "review": {
            "business_date": data["business_date"],
            "partner_id": data.get("customer_id") if entry == "sale" else data.get("supplier_id"),
            "items": data["items"],
            "payment_status": data["payment_status"],
            "payment_method": data.get("payment_method"),
            "purpose": data.get("purpose"),
            "tax_rate": data.get("tax_rate"),
            "has_notes": bool(data.get("notes")),
            "has_evidence": bool(data.get("evidence")),
        }}

    @router.get("")
    def current(account_id: int = Depends(get_account_id), ledger_uid: str = Header("", alias="X-Ledger-UID"),
                authorization: str = Header("", alias="Authorization"), db: Session = Depends(get_db)):
        scope = _scope(db, account_id, ledger_uid, authorization)
        return {"attempt": describe(db, scope, _slot(db, scope, entry))}

    @router.post("")
    def prepare(data: schema, account_id: int = Depends(get_account_id),
                ledger_uid: str = Header("", alias="X-Ledger-UID"),
                authorization: str = Header("", alias="Authorization"), db: Session = Depends(get_db)):
        with write_transaction(db):
            begin_immediate(db)
            scope = _scope(db, account_id, ledger_uid, authorization)
            row = _slot(db, scope, entry)
            if row is not None:
                return {"created": False, "attempt": describe(db, scope, row)}
            token = uuid4().hex
            key = f"no-invoice-persisted-{scope.ledger_uid}-{token}"
            stored = data.model_copy(update={"idempotency_key": key})
            row = PendingNoInvoiceAttempt(
                attempt_id=token, workspace_id=scope.workspace_id, account_id=scope.account_id,
                ledger_uid=scope.ledger_uid, user_id=scope.user_id, entry=entry,
                request_key=key, request_json=stored.model_dump_json())
            db.add(row)
            return {"created": True, "attempt": describe(db, scope, row)}

    @router.post("/{attempt_id}/execute")
    def execute(attempt_id: str, account_id: int = Depends(get_account_id),
                ledger_uid: str = Header("", alias="X-Ledger-UID"),
                authorization: str = Header("", alias="Authorization"), db: Session = Depends(get_db)):
        data = None
        try:
            with write_transaction(db):
                begin_immediate(db)
                scope = _scope(db, account_id, ledger_uid, authorization)
                row = _slot(db, scope, entry, attempt_id)
                if row.result_order_id is not None:
                    return {"replay": True, "attempt": describe(db, scope, row)}
                data = original(row)
                result = dispatch(command(account_id=scope.account_id, operator=scope.username, data=data), db)
                if not isinstance(result, dict) or result.get("success") is not True or not result.get("entity_id"):
                    raise _invalid()
                row.result_order_id = result["entity_id"]
                row.request_json = None
                return {"replay": bool(result.get("data", {}).get("idempotent_replay")),
                        "attempt": describe(db, scope, row)}
        except BusinessError as error:
            if data is not None:
                audit_rejection(db, scope.account_id, scope.username, data, error)
            raise

    @router.delete("/{attempt_id}")
    def resolve(attempt_id: str, disposition: str, account_id: int = Depends(get_account_id),
                ledger_uid: str = Header("", alias="X-Ledger-UID"),
                authorization: str = Header("", alias="Authorization"), db: Session = Depends(get_db)):
        with write_transaction(db):
            begin_immediate(db)
            scope = _scope(db, account_id, ledger_uid, authorization)
            row = _slot(db, scope, entry, attempt_id)
            if disposition == "acknowledge_recorded":
                if row.result_order_id is None:
                    raise _invalid()
                describe(db, scope, row)
            elif disposition == "discard_not_recorded":
                original(row)
                if source_order(db, scope, row) is not None:
                    raise _invalid()
            else:
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                    data={"details": f"请明确是已核对原{order_type}，还是放弃未登记的原次"})
            db.delete(row)
        return {"resolved": True}

    return router
