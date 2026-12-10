"""工具执行适配器 — 写工具共用的「预演 → 执行 → 结果信封」。

每个写工具只交一张 `WriteTool` 规格，四个钩子各管一件事:

- prepare(arguments): 参数转换与必填校验；可跑只读闸门, 不许写库
- preview(payload): 预演附加字段、金额与会计提示；可跑只读闸门
- execute(payload): 调命令层正式执行 (只经 tool_dispatcher)
- shape(result, payload): 正式执行结果整形

dry_run 判定、预演信封字段、全部工具共用的提示文案收在本模块；改预演语义改这里。

铁律不变: 写操作只走 commands 层, 事务/权限/审计仍由 tool_dispatcher 负责。
"""
from dataclasses import dataclass, field
from typing import Any, Callable

DRY_RUN_MESSAGE = "dry_run=True, 未实际写库。确认无误后重调本 tool 并传 dry_run=False。"


def wants_dry_run(arguments: dict) -> bool:
    """调用方是否要求预演。缺省按正式执行。"""
    return bool(arguments.get("dry_run", False))


@dataclass(frozen=True)
class Preview:
    """预演内容: 金额字段 + 附加字段 + 会计提示。"""
    accounting_hint: str = ""
    amount_with_tax: Any = None
    tax_amount: Any = None
    amount_without_tax: Any = None
    extra: dict = field(default_factory=dict)


@dataclass(frozen=True)
class WriteTool:
    """一张写工具规格: 参数、预演、执行、结果整形。"""
    operation: str
    prepare: Callable[[dict], Any]
    preview: Callable[[Any], Preview]
    execute: Callable[[Any], Any]
    shape: Callable[[Any, Any], dict]


def run(spec: WriteTool, arguments: dict) -> dict:
    """按规格执行一个写工具: 预演走 preview, 否则走 execute + shape。"""
    payload = spec.prepare(arguments)
    if wants_dry_run(arguments):
        out = {
            "ok": True,
            "dry_run": True,
            "operation": spec.operation,
            "message": DRY_RUN_MESSAGE,
        }
        preview = spec.preview(payload)
        out["accounting_hint"] = preview.accounting_hint
        if preview.amount_with_tax is not None:
            out["amount_with_tax"] = float(preview.amount_with_tax)
        if preview.tax_amount is not None:
            out["tax_amount"] = float(preview.tax_amount)
        if preview.amount_without_tax is not None:
            out["amount_without_tax"] = float(preview.amount_without_tax)
        if preview.extra:
            out.update(preview.extra)
        return out
    return spec.shape(spec.execute(payload), payload)
