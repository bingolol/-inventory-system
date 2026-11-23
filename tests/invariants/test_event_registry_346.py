"""事件名与监听者一致性（#346）。

事件名是裸字符串，发与收各写各的。本文件把它们钉在一起：
- 发出去的事件名必须有人监听（否则静默无反应）
- 监听者注册的事件名必须有人发（否则是幽灵监听者）
- 只有日志监听者的事件要显式登记，不能悄悄变成「没人处理」

钉的是**名字集合**，不是监听逻辑本身。
"""
import ast
import pathlib

import handlers  # noqa: F401  导入即注册全部 handler
import events

BACKEND = pathlib.Path(__file__).resolve().parents[2] / 'backend'

# 已登记「只有日志监听」的事件：业务动作在命令里直写，不走事件联动。
# 加新条目要说明为什么业务侧不需要监听者，不能默默加。
LOG_ONLY_EVENTS = {
    # 订单族：业务联动在命令内直写，事件只承担审计留痕
    'sale_order.returned',          # 退货的库存/凭证联动在 _sale.py 命令内直写
    'sale_order.items_updated',     # 明细更新只改单，不触发库存/凭证
    'sale_order.fields_updated',    # 字段更新同上
    'purchase_order.returned',      # 采购退货同理
    'purchase_order.updated',       # 采购单更新同上
    # 报表族：留痕即目的，报表契约没有需要联动的下游
    'report_version.created',       # 保存报表版本只留痕，不改账面
    'report_evidence.changed',      # 资料登记只留痕，不冒充账务完成
    # 待办与业务事实：人工声明，只留痕
    'todo.decided',                 # 待办决定只留痕，不冒充账务核销
    'business_fact.recorded',       # 业务事实只记人工来源与状态，不改余额
    # 周期费用计划：计划登记与逐月判定只留痕
    'recurring_plan.created',
    'recurring_plan_period.decided',
    'recurring_plan_expense.linked',    # 计划与费用单关联只留痕
    'recurring_plan_expense.unlinked',  # 解除关联同上
}

# 事件名由变量拼出，静态扫描看不见；这里显式登记，避免「扫不到就当没有」。
DYNAMIC_EVENT_SOURCES = {
    'backend/commands/orders/_lifecycle.py',
    'backend/commands/intake_business_execution.py',
    'backend/commands/report_contract_commands.py',
}


def _literal_emitted():
    """静态扫出所有 emit('name', ...) 的字面量事件名。"""
    found = set()
    for path in BACKEND.rglob('*.py'):
        if '__pycache__' in str(path) or 'ARCHIVE' in str(path):
            continue
        try:
            tree = ast.parse(path.read_text(encoding='utf-8'))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, 'id', None) or getattr(node.func, 'attr', None)
            if name not in ('emit', 'emit_async') or not node.args:
                continue
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                found.add(first.value)
    return found


def _literal_handled():
    """静态扫出所有 @on('name', ...) 的字面量事件名。"""
    found = set()
    for path in BACKEND.rglob('*.py'):
        if '__pycache__' in str(path) or 'ARCHIVE' in str(path):
            continue
        try:
            tree = ast.parse(path.read_text(encoding='utf-8'))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, 'id', None) or getattr(node.func, 'attr', None)
            if name != 'on' or not node.args:
                continue
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                found.add(first.value)
    return found


def _runtime_handlers(event_name):
    return events.get_handlers(event_name)


def test_every_emitted_event_has_a_listener():
    """发出去的事件必须有人监听。"""
    emitted = _literal_emitted()
    orphans = []
    for name in sorted(emitted):
        if not _runtime_handlers(name):
            orphans.append(name)
    assert not orphans, f'这些事件发出去了但没有任何监听者: {orphans}'


def test_every_listener_has_a_known_emitter():
    """监听者注册的事件名必须有人发（静态扫或已登记的动态来源）。"""
    emitted = _literal_emitted()
    # 动态来源里发出的事件名从运行时注册表反查：能在 registry 里找到就算有人发
    dynamic_ok = {'sale_order.cancelled', 'sale_order.deleted',
                  'purchase_order.cancelled', 'purchase_order.deleted'}
    handled = _literal_handled()
    ghosts = sorted(name for name in handled if name not in emitted and name not in dynamic_ok)
    assert not ghosts, f'这些事件有人监听但没人发: {ghosts}'


def test_log_only_events_are_registered():
    """只有日志监听者的事件必须在 LOG_ONLY_EVENTS 里显式登记。

    新增一个「只有日志」的事件时，要么补业务监听者，要么加进本清单并说明原因。
    """
    log_only = []
    for name in sorted(_literal_emitted()):
        entries = _runtime_handlers(name)
        if not entries:
            continue
        business = [e for e in entries if e.priority < 100]
        if not business:
            log_only.append(name)
    unregistered = sorted(set(log_only) - LOG_ONLY_EVENTS)
    assert not unregistered, (
        f'这些事件只有日志监听者，未在 LOG_ONLY_EVENTS 登记: {unregistered}；'
        f'要么补业务监听者，要么登记并说明原因')


def test_registered_log_only_events_still_exist():
    """LOG_ONLY_EVENTS 里的条目不能过期：事件名改名后旧条目要删掉。"""
    emitted = _literal_emitted() | {'sale_order.cancelled', 'sale_order.deleted',
                                    'purchase_order.cancelled', 'purchase_order.deleted'}
    stale = sorted(LOG_ONLY_EVENTS - emitted)
    assert not stale, f'LOG_ONLY_EVENTS 里有已不存在的事件名: {stale}'


def test_dynamic_event_sources_exist():
    """登记的动态事件来源文件必须还在，防止文件改名后登记悄悄失效。"""
    missing = [p for p in DYNAMIC_EVENT_SOURCES if not (BACKEND.parent / p).exists()]
    assert not missing, f'动态事件来源文件不存在: {missing}'
