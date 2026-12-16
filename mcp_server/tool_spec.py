"""工具执行适配器 — 写工具共用的「预演 → 执行 → 结果信封」。

每个写工具只交一张 `WriteTool` 规格，四个钩子各管一件事:

- prepare(arguments): 参数转换与必填校验；可跑只读闸门, 不许写库
- preview(payload): 预演附加字段、金额与会计提示；可跑只读闸门
- execute(payload): 调命令层正式执行 (只经 tool_dispatcher)
- shape: 结果整形；缺省由字段声明拼出, 只有回执形态特殊的工具才自己写
  shape 不写 accounting_hint, 提示只由 spec.hint 在末尾追加一次

正式回执的默认键序: ok, operation, extra, result, amount, after_result, warnings, accounting_hint。
dry_run 判定、预演信封字段、默认整形、全部工具共用的提示文案收在本模块；改预演语义改这里。

铁律不变: 写操作只走 commands 层, 事务/权限/审计仍由 tool_dispatcher 负责。
"""
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable

DRY_RUN_MESSAGE = "dry_run=True, 未实际写库。确认无误后重调本 tool 并传 dry_run=False。"


def wants_dry_run(arguments: dict) -> bool:
    """调用方是否要求预演。缺省按正式执行。"""
    from errors import BusinessError, ErrorCode

    # 常见的大小写、分隔符误写会让预演意图被当成缺省正式执行。
    for key in arguments:
        if key != "dry_run" and key.lower().replace("-", "").replace("_", "").strip() == "dryrun":
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
                "details": f"预演参数名应为 dry_run，收到 {key}。未执行。",
            })
    value = arguments.get("dry_run", False)
    if not isinstance(value, bool):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": "预演开关 dry_run 必须是布尔值。预演请传 true，正式执行请传 false，不加引号。",
        })
    return value


def serialize(obj: Any, _depth: int = 0) -> Any:
    """递归序列化, 处理 Decimal/datetime/ORM 模型。"""
    if _depth > 10:
        return "<truncated>"
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, list):
        return [serialize(x, _depth + 1) for x in obj]
    if isinstance(obj, dict):
        return {k: serialize(v, _depth + 1) for k, v in obj.items()}
    if hasattr(obj, "__dict__"):
        d = {k: v for k, v in obj.__dict__.items() if not k.startswith("_")}
        return {k: serialize(v, _depth + 1) for k, v in d.items()}
    return str(obj)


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
    """一张写工具规格: 参数、预演、执行、结果整形。

    默认整形按固定键序拼回执; 每段钩子都可缺省:
    - extra(result, payload) -> dict: 紧接 operation 的附加字段
    - amount(payload) -> 数值: 回执的 amount
    - after_result(result, payload) -> dict: 紧接 result 的附加字段
    - warnings(result, payload) -> list: 返回 None 时不出该键；空列表原样输出
    - hint: 会计提示常量, 或 hint(result, payload) -> str; 空串不出该键
    """
    operation: str
    prepare: Callable[[dict], Any]
    preview: Callable[[Any], Preview]
    execute: Callable[[Any], Any]
    shape: Callable[[Any, Any], dict] | None = None
    extra: Callable[[Any, Any], dict] | None = None
    amount: Callable[[Any], Any] | None = None
    after_result: Callable[[Any, Any], dict] | None = None
    warnings: Callable[[Any, Any], list] | None = None
    hint: Any = ""


def shape_result(spec: WriteTool, result: Any, payload: Any) -> dict:
    """正式执行结果整形: 有 shape 用 shape, 否则按默认键序拼。

    accounting_hint 只在末尾按 spec.hint 追加一次, shape 不再重复写,
    预演与正式回执因此共用同一句提示。
    """
    if spec.shape is not None:
        out = spec.shape(result, payload)
    else:
        out = {"ok": True, "operation": spec.operation}
        if spec.extra is not None:
            out.update(spec.extra(result, payload))
        out["result"] = serialize(result)
        if spec.amount is not None:
            out["amount"] = float(spec.amount(payload))
        if spec.after_result is not None:
            out.update(spec.after_result(result, payload))
        if spec.warnings is not None:
            warnings = spec.warnings(result, payload)
            if warnings is not None:
                out["warnings"] = warnings
    hint = spec.hint(result, payload) if callable(spec.hint) else spec.hint
    if hint:
        out["accounting_hint"] = hint
    return out


def run(spec: WriteTool, arguments: dict) -> dict:
    """按规格执行一个写工具: 预演走 preview, 否则走 execute + shape。"""
    dry_run = wants_dry_run(arguments)
    payload = spec.prepare(arguments)
    if dry_run:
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
    return shape_result(spec, spec.execute(payload), payload)
