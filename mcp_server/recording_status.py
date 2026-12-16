"""断线后只核对当前账本已持久化的单据与收件进度。"""

from crud.intake import get_intake, invoice_order_status, matching_numbers
from crud.intake_business import get_business, read_business
from enums import IntakeStatus, OrderStatus
from models import Expense, Invoice
from operation_result import EntityType
from schemas.intake import missing_posting_fields
from schemas.invoice import normalize_invoice_no
from services.intake_business import fingerprint
from utils import normalize_business_key


def _missing():
    return {"status": "not_found", "message": "当前账本未查到。先核对账本、编号和单据列表，勿直接重录。"}


def _inconsistent():
    return {"status": "needs_review", "message": "收件状态与正式记录无法对应。请人工核对，勿重复执行。"}


def _expense(row):
    return {"status": "reversed" if row.is_reversed else "recorded",
            "expense_id": row.id, "request_id": row.request_id,
            "amount": float(row.amount_l1), "expense_date": row.expense_date_l1.date().isoformat(),
            "category": row.category, "message": "已找到原费用，请核对金额和冲红状态，勿重录。"}


def _invoice(db, row):
    order_status = invoice_order_status(db, row)
    status = "reversed" if row.is_reversed else "recorded"
    message = "已找到正式发票，先核对关联单据和冲红状态，勿重录。"
    if not row.is_reversed and row.related_order_type in (EntityType.SALE_ORDER.value, EntityType.PURCHASE_ORDER.value):
        if order_status == OrderStatus.SUSPENDED:
            status, message = "suspended", "订单已挂起，未过账。业务到期后由用户确认，勿重录。"
        elif order_status != OrderStatus.COMPLETED:
            status, message = "needs_review", "发票已存在，关联订单未确认完成，须核对订单状态。"
    return {"status": status, "order_status": order_status,
            "invoice_id": row.id, "invoice_no": row.invoice_no, "invoice_code": row.invoice_code,
            "amount_with_tax": float(row.amount_with_tax_l1), "direction": row.direction,
            "related_order_type": row.related_order_type, "related_order_id": row.related_order_id,
            "message": message}


def _draft(db, account_id, intake):
    business = read_business(db, account_id, intake.id)
    status = business.status
    if status == "executed":
        return _inconsistent()
    if status == "previewed":
        row = get_business(db, account_id, intake.id)
        if row is None or row.preview_fingerprint != fingerprint(db, account_id, intake, row):
            status = "stale"
    messages = {
        "draft": "读取票面和已确认事实，只补缺项，再预演。",
        "previewed": "已有预演，读取并展示预演结果，取得用户明确确认后才能执行。",
        "stale": "预演依据发生变化，请重新预演并确认。",
        "failed": "读取上次失败原因，修正后重新预演。",
        "executing": "正在执行，稍后再查，勿重复提交。",
    }
    face = [] if business.facts.get("has_invoice") is False else missing_posting_fields(intake)
    return {"status": status, "revision": business.revision, "missing_face_fields": face,
            "missing_fields": business.missing_fields, "last_error": business.last_error,
            "message": messages.get(status, "状态待核对，勿重新提交。"),
            "next_action": {"tool": "get_intake_business", "arguments": {"intake_id": intake.id}}}


def _intake(db, account_id, intake):
    if intake.status == IntakeStatus.PENDING and intake.invoice_id is None:
        return _draft(db, account_id, intake)
    if intake.invoice_id is not None and intake.status in (IntakeStatus.POSTED, IntakeStatus.LINKED):
        invoice = db.query(Invoice).filter_by(account_id=account_id, id=intake.invoice_id).one_or_none()
        if invoice and normalize_business_key(intake.invoice_no) == invoice.invoice_no:
            return _invoice(db, invoice)
    if intake.status == IntakeStatus.POSTED and intake.invoice_id is None:
        # 无票费用的执行结果直接指向费用单。
        row = get_business(db, account_id, intake.id)
        if (row and row.status == "executed" and row.result
                and row.result.get("business_type") == EntityType.EXPENSE.value):
            expense = db.query(Expense).filter_by(
                account_id=account_id, id=row.result.get("business_id")).one_or_none()
            if expense:
                return _expense(expense)
    return _inconsistent()


def lookup(db, account_id, *, request_id=None, invoice_no=None, intake_id=None):
    if request_id is not None:
        expense = db.query(Expense).filter_by(account_id=account_id, request_id=request_id.strip()).one_or_none()
        return _expense(expense) if expense else _missing()
    if invoice_no is not None:
        number = normalize_invoice_no(invoice_no)
        invoices = db.query(Invoice).filter_by(account_id=account_id, invoice_no=number).order_by(Invoice.id).all()
        drafts = matching_numbers(db, account_id, number)
        if (len(invoices) > 1 or len(drafts) > 1
                or (invoices and drafts and invoices[0].id != drafts[0].invoice_id)):
            return {"status": "ambiguous", "intake_ids": [r.id for r in drafts],
                    "invoices": [{"invoice_id": r.id, "invoice_code": r.invoice_code} for r in invoices],
                    "message": "同号记录不唯一，请核对发票代码和收件编号，勿自动选择或重录。"}
        if not drafts:
            return _invoice(db, invoices[0]) if invoices else _missing()
        intake_id = drafts[0].id
    intake = get_intake(db, account_id, intake_id)
    if intake is None:
        return _missing()
    return {"intake_id": intake.id, "intake_status": intake.status, **_intake(db, account_id, intake)}
