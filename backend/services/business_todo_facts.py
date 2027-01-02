"""待办决定的实时原件与版本校验，不执行写入。"""
import models
from enums import PurchaseInvoiceDiscrepancyStatus
from errors import BusinessError, ErrorCode
from schemas.business_todo import TodoDecisionInput
from services.business_todos import list_business_todos, taxpayer_identity


def load_invoice_discrepancy(db, account_id, source_id):
    if type(source_id) is not int or source_id <= 0:
        raise BusinessError(code=ErrorCode.TODO_INPUT_INVALID)
    row = db.query(models.PurchaseInvoiceDiscrepancy).filter_by(account_id=account_id, id=source_id).one_or_none()
    if row is None:
        raise BusinessError(code=ErrorCode.TODO_NOT_FOUND)
    invoice = db.get(models.Invoice, row.invoice_id)
    purchase = db.get(models.PurchaseOrder, row.purchase_order_id)
    if (invoice is None or purchase is None or invoice.account_id != account_id
            or purchase.account_id != account_id):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "原差额对应发票或采购单的账套不符。"})
    return row

def checked_todo(cmd, db):
    data = TodoDecisionInput.model_validate(cmd.data)
    tasks = list_business_todos(db, cmd.account_id, data.as_of)
    task = next((item for item in tasks['items'] if item['key'] == data.key), None)
    if task is None:
        raise BusinessError(code=ErrorCode.TODO_NOT_FOUND)
    if task['fingerprint'] != data.expected_fingerprint or task['decision_revision'] != data.expected_revision:
        raise BusinessError(code=ErrorCode.TODO_STALE)
    discrepancy = None
    if data.action == 'resolve_invoice_discrepancy':
        if task['kind'] != 'invoice_discrepancy':
            raise BusinessError(code=ErrorCode.TODO_INPUT_INVALID)
        source = task['source']
        discrepancy = load_invoice_discrepancy(db, cmd.account_id, source.get('discrepancy_id'))
        if discrepancy.status != PurchaseInvoiceDiscrepancyStatus.PENDING or (discrepancy.invoice_id, discrepancy.purchase_order_id) != (
                source.get('invoice_id'), source.get('purchase_order_id')):
            raise BusinessError(code=ErrorCode.TODO_STALE)
    if data.deadline:
        deadline = data.deadline
        unknown_certification = task['kind'] == 'pending_certification' and task['source']['deduction_period'] is None
        identity = taxpayer_identity(db, cmd.account_id, str(deadline.period_end))['type']
        start_identity = taxpayer_identity(db, cmd.account_id, str(deadline.period_start))['type']
        if (deadline.tax_kind != task['tax_kind']
                or (not unknown_certification and (str(deadline.period_start) != task['period_start']
                                                   or str(deadline.period_end) != task['period_end']))
                or deadline.taxpayer_type != identity or start_identity != identity
                or (deadline.tax_kind != 'none' and deadline.taxpayer_type == 'unverified')):
            raise BusinessError(code=ErrorCode.TODO_INPUT_INVALID)
    return data, task, discrepancy
