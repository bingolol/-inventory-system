"""待办决定只追加原意图和审计；差额标识不是会计调整或核销。"""
from datetime import datetime
from dataclasses import dataclass

import models
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from commands.impact_internal_evidence import TODO_DECISION_IMPACT, bind_actual_evidence_operator
from errors import BusinessError, ErrorCode
from events import emit
from schemas.business_todo import TodoDecisionInput
from services.business_todos import list_business_todos, taxpayer_identity
from services.todo_decisions import append_decision


def _discrepancy(db, account_id, source_id):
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
        discrepancy = _discrepancy(db, cmd.account_id, source.get('discrepancy_id'))
        if discrepancy.status != 'pending' or (discrepancy.invoice_id, discrepancy.purchase_order_id) != (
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


def _validate_todo(cmd, db):
    checked_todo(cmd, db)


def _todo_audit(cmd, db, result):
    from commands.impact_internal_evidence import actual_todo_decision
    data = TodoDecisionInput.model_validate(cmd.data)
    row = actual_todo_decision(db, cmd.account_id, data)
    if row is None:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "未找到本次实际待办决定。"})
    import handlers  # noqa: F401  共用唯一待办操作日志监听者
    emit('todo.decided', db=db, account_id=cmd.account_id, operator=cmd.operator, entity_id=row.id,
         log_detail=f'待办 {data.key}：{data.reason}')
    if data.action != 'resolve_invoice_discrepancy':
        return ()
    source_id = db.info.pop("_actual_discrepancy_decision", None)
    source = _discrepancy(db, cmd.account_id, source_id)
    if source.status != 'resolved' or source.resolved_by != row.operator or source.resolved_at is None:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "未保存本次差额处理标记。"})
    detail = (f'后补发票差额登记 #{source.id} 标记已处理：发票 {source.invoice_total_l1} 元与采购 '
              f'{source.purchase_total_l1} 元差 {source.difference_l1} 元，成本口径已人工决定')
    return (AuditRecord('update', 'purchase_invoice_discrepancy', source.id, detail),)


@dataclass
class SaveTodoDecision(Command):
    business_date_field = NO_BUSINESS_DATE  # 只记在办状态和人工决定，不变动应付、税额、凭证或库存
    data: TodoDecisionInput = None
    contract = CommandContract(validation=(ValidationCheck("actual_actor", bind_actual_evidence_operator),
                                           ValidationCheck("current_todo_fingerprint_and_actual_origin", _validate_todo)),
                               audit=_todo_audit, impact=TODO_DECISION_IMPACT)


@register(SaveTodoDecision)
class SaveTodoDecisionHandler(CommandHandler):
    def handle(self, cmd, db):
        data, task, discrepancy = checked_todo(cmd, db)
        append_decision(
            db=db, account_id=cmd.account_id, task_key=data.key, expected_revision=data.expected_revision,
            expected_fingerprint=task['fingerprint'],
            payload=data.model_dump(mode='json', include={'action', 'reason', 'deadline'}), operator=cmd.operator,
        )
        if discrepancy is not None:
            discrepancy.status = 'resolved'
            discrepancy.resolved_by = cmd.operator
            discrepancy.resolved_at = datetime.now()
            db.info["_actual_discrepancy_decision"] = discrepancy.id
            db.flush()
        return list_business_todos(db, cmd.account_id, data.as_of)
