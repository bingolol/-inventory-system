"""业务日期判定单一入口 — 未来日期挂起/到期规则只在这里定义

业务日期晚于今天＝未来日期：允许录入，但单据进入挂起状态，不进库存、不生成凭证、
不参与本期出数；到期后必须由人确认才入账。调用方不得自行用 `date.today()` 比较，
否则会出现"一处放行、另一处拒绝"或"悄悄把未来日期改成今天"的口径漂移。

`today` 参数仅供测试注入，生产调用不得传入。
"""

from datetime import date, datetime

from errors import BusinessError, ErrorCode


def _today() -> date:
    """当前日期入口；仅供测试 monkeypatch 模拟时间流逝，生产不得替换。"""
    return date.today()


def as_business_date(value) -> date:
    """把 datetime / date / YYYY-MM-DD 字符串统一成 date；非法值明确报错。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError as error:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"业务日期必须为 YYYY-MM-DD：{value}"},
            ) from error
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": f"业务日期非法：{value}"},
    )


def is_future_business_date(value, *, today: date = None) -> bool:
    """业务日期晚于今天＝未来日期。"""
    return as_business_date(value) > (today or _today())


def require_business_date_reached(value, *, today: date = None) -> None:
    """到期确认守卫：业务日期未到就拒绝确认，明确报错，不改日期。"""
    target = as_business_date(value)
    current = today or _today()
    if target > current:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={
                "details": (
                    f"业务日期 {target.isoformat()} 尚未到期（今天 {current.isoformat()}），"
                    "挂起单据到期后才能确认入账；系统不会把业务日期改到今天。"
                ),
                "business_date": target.isoformat(),
                "today": current.isoformat(),
            },
            ai_instruction="STOP_RETRYING. 业务日期未到，不能确认挂起单据。",
        )
