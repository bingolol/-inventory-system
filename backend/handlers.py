# handlers.py — 事件处理器注册（声明式）

"""事件 handler 注册模块。

设计：Emit-as-Log（单一 seam）
- 写操作的日志由 Command 通过 emit() 触发
- 本模块是 OperationLog 的唯一写入点
- 使用声明式 EVENT_LOG_RULES 替代 12 个重复的 2 行 handler 函数
"""

from events import on
from crud.base import log_op
from errors import BusinessError, ErrorCode
from operation_result import EntityType


def _emit_log(order, default_action: str, entity_type: str, default_detail: str, **kw):
    entity_id = order.id if order is not None else kw.get('entity_id')
    operator = kw.get('operator')
    if not operator:
        # 操作人由 Command 一路带上来；这里缺值就拒，不兜底成 'user'（#243）
        raise BusinessError(code=ErrorCode.OPERATOR_NOT_IDENTIFIED)
    log_op(
        kw['db'], kw['account_id'],
        kw.get('log_action', default_action),
        entity_type,
        entity_id,
        kw.get('log_detail', default_detail),
        operator=operator,
    )


EVENT_LOG_RULES = [
    ("sale_order.created",        "create", EntityType.SALE_ORDER.value,     "销售单创建"),
    ("sale_order.cancelled",      "update", EntityType.SALE_ORDER.value,     "销售单取消"),
    ("sale_order.returned",       "return", EntityType.SALE_ORDER.value,     "销售退货"),
    ("sale_order.restored",       "update", EntityType.SALE_ORDER.value,     "销售单恢复"),
    ("sale_order.deleted",        "delete", EntityType.SALE_ORDER.value,     "销售单删除"),
    ("sale_order.items_updated",  "update", EntityType.SALE_ORDER.value,     "更新销售单明细"),
    ("sale_order.fields_updated", "update", EntityType.SALE_ORDER.value,     "更新销售单字段"),
    ("purchase_order.created",    "create", EntityType.PURCHASE_ORDER.value, "采购单创建"),
    ("purchase_order.cancelled",  "update", EntityType.PURCHASE_ORDER.value, "采购单取消"),
    ("purchase_order.updated",    "update", EntityType.PURCHASE_ORDER.value, "采购单更新"),
    ("purchase_order.returned",   "return", EntityType.PURCHASE_ORDER.value, "采购退货"),
    ("purchase_order.deleted",    "delete", EntityType.PURCHASE_ORDER.value, "采购单删除"),
]


def _register():
    for event_name, action, entity_type, label in EVENT_LOG_RULES:
        def _handler(order, _action=action, _etype=entity_type, _label=label, **kw):
            _emit_log(order, _action, _etype, f"{_label}: {order.order_no}", **kw)
        _handler.__name__ = f"_log_{event_name.replace('.', '_')}"
        on(event_name, priority=100, name=_handler.__name__)(_handler)


_register()


@on('report_version.created', priority=100)
def _log_report_version(version, **kwargs):
    """报表版本只在统一事件处理器中记录一次操作日志。"""
    _emit_log(None, 'create', 'report_version', '保存报表版本及明确口径', entity_id=version.id, **kwargs)


@on('todo.decided', priority=100)
def _log_todo_decision(**kwargs):
    """待办决定记录独立日志，不冒充账务核销。"""
    _emit_log(None, 'create', 'todo_decision', '保存待办处理决定', **kwargs)


@on('report_evidence.changed', priority=100)
def _log_report_evidence(**kwargs):
    """资料登记及核对使用独立日志，不冒充账务完成。"""
    _emit_log(None, 'create', 'report_evidence', '登记报表资料', **kwargs)


@on('business_fact.recorded', priority=100)
def _log_business_fact(**kwargs):
    """业务事实只记录人工来源与状态，不改账面余额。"""
    _emit_log(None, 'update', 'business_fact', '记录业务事实', **kwargs)


@on('recurring_plan.created', priority=100)
def _log_recurring_plan(**kwargs):
    """计划登记留痕；幂等重放由命令层拦下，不重复记。"""
    _emit_log(None, 'create', 'recurring_expense_plan', '登记周期费用计划', **kwargs)


@on('recurring_plan_period.decided', priority=100)
def _log_recurring_plan_period(**kwargs):
    """逐月判定每次表态（含改判）单独留痕，不用创建者字段代替变更历史。"""
    _emit_log(None, 'update', 'recurring_expense_plan_period', '逐月判定周期费用计划', **kwargs)


@on('recurring_plan_expense.linked', priority=100)
def _log_recurring_plan_expense_linked(**kwargs):
    """跨期关联留痕：一次批量请求记一条，逐期明细在属期行上可回查。"""
    _emit_log(None, 'update', 'recurring_expense_plan_period', '周期费用计划关联已有费用', **kwargs)


@on('recurring_plan_expense.unlinked', priority=100)
def _log_recurring_plan_expense_unlinked(**kwargs):
    """撤销关联留痕：原费用单与分摊金额在属期行保留，可回查撤销前的状态。"""
    _emit_log(None, 'update', 'recurring_expense_plan_period', '周期费用计划撤销费用关联', **kwargs)

# 注册订单业务事件处理器（库存/财务联动）
from commands.orders import _event_handlers  # noqa: E402,F401
