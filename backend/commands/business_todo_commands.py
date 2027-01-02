"""待办决定只追加原意图和审计；差额标识不是会计调整或核销。"""
from services.business_todo_facts import checked_todo, load_invoice_discrepancy

from enums import PurchaseInvoiceDiscrepancyStatus
from datetime import datetime
from dataclasses import dataclass

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from commands.impact_internal_evidence import TODO_DECISION_IMPACT, bind_actual_evidence_operator
from errors import BusinessError, ErrorCode
from events import emit
from schemas.business_todo import TodoDecisionInput
from services.business_todos import list_business_todos
from services.todo_decisions import append_decision






def _validate_todo(cmd, db):
    checked_todo(cmd, db)


def _todo_audit(cmd, db, result):
    from commands.impact_internal_evidence import actual_todo_decision
    data = TodoDecisionInput.model_validate(cmd.data)
    row = actual_todo_decision(db, cmd.account_id, data)
    if row is None:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "未找到本次实际待办决定。"})
    emit('todo.decided', db=db, account_id=cmd.account_id, operator=cmd.operator, entity_id=row.id,
         log_detail=f'待办 {data.key}：{data.reason}')
    if data.action != 'resolve_invoice_discrepancy':
        return ()
    source_id = db.info.pop("_actual_discrepancy_decision", None)
    source = load_invoice_discrepancy(db, cmd.account_id, source_id)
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
            discrepancy.status = PurchaseInvoiceDiscrepancyStatus.RESOLVED
            discrepancy.resolved_by = cmd.operator
            discrepancy.resolved_at = datetime.now()
            db.info["_actual_discrepancy_decision"] = discrepancy.id
            db.flush()
        return list_business_todos(db, cmd.account_id, data.as_of)
