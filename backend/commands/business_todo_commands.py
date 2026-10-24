"""待办决定经统一命令追加保存，不改业务或会计分录。"""
from dataclasses import dataclass
from sqlalchemy.exc import IntegrityError
from commands.base import Command, CommandHandler, register
from schemas.business_todo import TodoDecisionInput
from models_todos import TodoDecision
from services.business_todos import list_business_todos
from errors import BusinessError, ErrorCode
from events import emit


@dataclass
class SaveTodoDecision(Command):
    data: TodoDecisionInput = None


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
        if data.deadline and (data.deadline.tax_kind != task['tax_kind'] or
                str(data.deadline.period_start) != task['period_start'] or str(data.deadline.period_end) != task['period_end'] or
                data.deadline.taxpayer_type != task['taxpayer_identity']['type'] or
                (data.deadline.tax_kind != 'none' and data.deadline.taxpayer_type == 'unverified')):
            raise BusinessError(code=ErrorCode.TODO_INPUT_INVALID)
        row = TodoDecision(account_id=cmd.account_id, task_key=data.key, revision=data.expected_revision + 1,
            fingerprint=task['fingerprint'], payload=data.model_dump(mode='json', include={'action', 'reason', 'deadline'}), operator=cmd.operator)
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
        except IntegrityError:
            raise BusinessError(code=ErrorCode.TODO_STALE)
        import handlers  # noqa: F401  确保独立助手也注册日志事件
        emit('todo.decided', db=db, account_id=cmd.account_id, operator=cmd.operator, entity_id=row.id,
            log_detail=f'待办 {data.key}：{data.reason}')
        return list_business_todos(db, cmd.account_id, data.as_of)
