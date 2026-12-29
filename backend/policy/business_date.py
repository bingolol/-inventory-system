"""业务日期判定单一入口 — 未来日期挂起/到期规则只在这里定义

业务日期晚于今天＝未来日期：允许录入，但单据进入挂起状态，不进库存、不生成凭证、
不参与本期出数；到期后必须由人确认才入账。调用方不得自行用 `date.today()` 比较，
否则会出现"一处放行、另一处拒绝"或"悄悄把未来日期改成今天"的口径漂移。

账务日期一律按北京时间理解：带时区的时间先换成北京时间再取日期，不带时区的
时间本来就是北京时间。

`today` 参数仅供测试注入，生产调用不得传入。
"""

from datetime import date, datetime, timedelta, timezone

from errors import BusinessError, ErrorCode

# 中国自 1991 年起不实行夏令时，固定 +08:00 就是北京时间，不依赖系统时区库
BEIJING_TIME = timezone(timedelta(hours=8), "北京时间")


def _today() -> date:
    """当前日期入口；仅供测试 monkeypatch 模拟时间流逝，生产不得替换。"""
    return date.today()


def beijing_time(moment: datetime) -> datetime:
    """带时区的时间换成北京时间；不带时区的按北京时间理解，原样返回。"""
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(BEIJING_TIME)


def as_business_date(value) -> date:
    """把 datetime / date / 日期或时间字符串统一成 date；非法值明确报错。

    字符串接受 YYYY-MM-DD，也接受带时间的 ISO 写法（2026-12-07T16:30:00Z、
    2026-12-08 09:00:00）。带时区的先换成北京时间再取日期：
    2026-12-07T16:30:00Z 在北京已是 12 月 8 日，直接截取会记到前一天。
    """
    if isinstance(value, datetime):
        return beijing_time(value).date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            if len(text) == 10:
                return date.fromisoformat(text)
            # Python 3.10 的 fromisoformat 不认结尾的 Z
            parsed = datetime.fromisoformat(
                text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
        except ValueError as error:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"业务日期必须为 YYYY-MM-DD：{value}"},
            ) from error
        return beijing_time(parsed).date()
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": f"业务日期非法：{value}"},
    )


def as_local_datetime(value):
    """输入模型里的时间字段归一：带时区的换成北京时间并去掉时区，其余原样返回。

    库里的时间列不带时区、按北京时间存。带时区的值原样落库，取日期时会差一天。
    """
    if isinstance(value, datetime):
        return beijing_time(value).replace(tzinfo=None)
    return value


def require_return_not_before_order(value, order_date, order_no) -> None:
    # 与月结守卫使用同一北京时间口径，不按服务器日期推断。
    day, original = as_business_date(value), as_business_date(order_date)
    if day < original:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"field": "return_date", "return_date": day.isoformat(),
                  "original_business_date": original.isoformat(),
                  "details": f"退货日期 {day} 早于原单 {order_no} 的业务日期 {original}；本次退货未入账。"},
            ai_instruction="STOP_RETRYING. 核对原单和实际退货日期，不要自行改日期。",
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
