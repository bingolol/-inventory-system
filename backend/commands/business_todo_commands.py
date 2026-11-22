"""待办决定经统一命令追加保存；差额登记类决定同时把业务行置已处理。"""
from datetime import datetime

import models
from dataclasses import dataclass
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from schemas.business_todo import TodoDecisionInput
from services.business_todos import list_business_todos, taxpayer_identity
from services.todo_decisions import append_decision
from crud.base import log_op
from errors import BusinessError, ErrorCode
from events import emit

# 差额登记待办的 task_key 前缀，与 services.business_todos._discrepancies 的键生成一致
_DISCREPANCY_KEY_PREFIX = 'invoice_discrepancy:'


@dataclass
class SaveTodoDecision(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: TodoDecisionInput = None


def _resolve_invoice_discrepancy(db, account_id: int, task_key: str, operator: str) -> None:
    """resolve_invoice_discrepancy 决定的业务侧落点：差异行置 resolved。

    待办消失靠扫描器只出 pending 行；决定本身照旧追加 TodoDecision 留审计，
    不另设第二套关闭通道。行已处理或不存在时按待办不存在拒绝。
    """
    if not task_key.startswith(_DISCREPANCY_KEY_PREFIX):
        raise BusinessError(code=ErrorCode.TODO_INPUT_INVALID)
    row = db.query(models.PurchaseInvoiceDiscrepancy).filter(
        models.PurchaseInvoiceDiscrepancy.account_id == account_id,
        models.PurchaseInvoiceDiscrepancy.id == int(task_key[len(_DISCREPANCY_KEY_PREFIX):]),
    ).first()
    if row is None or row.status != 'pending':
        raise BusinessError(code=ErrorCode.TODO_NOT_FOUND)
    row.status = 'resolved'
    row.resolved_by = operator
    row.resolved_at = datetime.now()
    log_op(db, account_id, 'update', 'purchase_invoice_discrepancy', row.id,
           f'后补发票差额登记 #{row.id} 标记已处理：发票 {row.invoice_total_l1} 元与采购 '
           f'{row.purchase_total_l1} 元差 {row.difference_l1} 元，成本口径已人工决定',
           operator=operator)
    db.flush()


@register(SaveTodoDecision)
class SaveTodoDecisionHandler(CommandHandler):
    def handle(self, cmd, db):
        data = TodoDecisionInput.model_validate(cmd.data)
        tasks = list_business_todos(db, cmd.account_id, data.as_of)
        task = next((item for item in tasks['items'] if item['key'] == data.key), None)
        if task is None:
            raise BusinessError(code=ErrorCode.TODO_NOT_FOUND)
        if task['fingerprint'] != data.expected_fingerprint or task['decision_revision'] != data.expected_revision:
            raise BusinessError(code=ErrorCode.TODO_STALE)
        # resolve_invoice_discrepancy 会改业务状态（差异行置 resolved），只对差额登记类
        # 待办放行，防止拿它关掉其他 kind 的待办
        if (data.action == 'resolve_invoice_discrepancy'
                and task['kind'] != 'invoice_discrepancy'):
            raise BusinessError(code=ErrorCode.TODO_INPUT_INVALID)
        if data.deadline:
            deadline = data.deadline
            unknown_certification_period = task['kind'] == 'pending_certification' and task['source']['deduction_period'] is None
            identity = taxpayer_identity(db, cmd.account_id, str(deadline.period_end))['type']
            start_identity = taxpayer_identity(db, cmd.account_id, str(deadline.period_start))['type']
            if (deadline.tax_kind != task['tax_kind'] or
                    (not unknown_certification_period and (str(deadline.period_start) != task['period_start'] or str(deadline.period_end) != task['period_end'])) or
                    deadline.taxpayer_type != identity or start_identity != identity or
                    (deadline.tax_kind != 'none' and deadline.taxpayer_type == 'unverified')):
                raise BusinessError(code=ErrorCode.TODO_INPUT_INVALID)
        row = append_decision(
            db=db, account_id=cmd.account_id, task_key=data.key,
            expected_revision=data.expected_revision,
            expected_fingerprint=task['fingerprint'],
            payload=data.model_dump(mode='json', include={'action', 'reason', 'deadline'}),
            operator=cmd.operator,
        )
        if data.action == 'resolve_invoice_discrepancy':
            _resolve_invoice_discrepancy(db, cmd.account_id, data.key, cmd.operator)
        import handlers  # noqa: F401  确保独立助手也注册日志事件
        emit('todo.decided', db=db, account_id=cmd.account_id, operator=cmd.operator, entity_id=row.id,
            log_detail=f'待办 {data.key}：{data.reason}')
        return list_business_todos(db, cmd.account_id, data.as_of)
