from __future__ import annotations

from typing import TypeVar, Generic, Optional
try:
    from typing import Annotated
except ImportError:  # Python 3.8
    from typing_extensions import Annotated
from datetime import date, datetime
from pydantic import BaseModel, BeforeValidator, AfterValidator, ConfigDict
from pydantic.json_schema import WithJsonSchema
from decimal import Decimal

from errors import BusinessError, ErrorCode
from policy.business_date import as_business_date, as_local_datetime

T = TypeVar("T")


class ReportOverview(BaseModel):
    total_products: int
    total_stock_value: Decimal
    total_inventory_quantity: int
    positive_stock_count: int = 0
    negative_stock_count: int = 0
    today_purchase_count: int
    today_purchase_amount: Decimal
    today_sale_count: int
    today_sale_amount: Decimal
    low_stock_count: int


class PaginatedResponse(BaseModel, Generic[T]):
    total: int
    items: list[T]


class PersonalSummary(BaseModel):
    month_income: Decimal
    month_expense: Decimal
    month_balance: Decimal
    total_income: Decimal
    total_expense: Decimal
    total_balance: Decimal


class OperationResultOut(BaseModel):
    """OperationResult.to_dict() 的响应契约。

    收付款这类「命令派发」端点把 handler 的 OperationResult 原样透传，
    之前没有 response_model，契约只能靠静态解析 handler 的 return 分支推断；
    handler 一旦多出分支（如跨日重放）就解析不出唯一键集。这里把信封的
    八个键显式声明成契约，`data` 保留为开放字典：它的内容随业务实体变化
    （付款/收款字段由各自的 *Out 模型与用例钉住）。

    `extra="allow"` 是必须的：handler 还会在信封上补下划线开头的业务标记
    （`_idempotent` 表示「这是原单重放、没有新增」，`_legacy_date_replay`
    表示「按旧日期格式找回的原单」）。它们是业务语义而不是调试残留——
    裁掉之后调用方读不到「这是重放」，会把重放当新建。契约的作用是钉住
    固定键、不是禁止扩展，所以这里放行额外键。
    """
    model_config = ConfigDict(extra="allow")

    success: bool
    operation: str
    entity_type: str
    entity_id: int
    summary: str
    changes: dict = {}
    ai_hint: str = ""
    data: dict = {}

def validate_cny_currency(value):
    """多币种未实现：只接受 CNY；外币输入必须明确 422，不静默忽略。"""
    if value and str(value).upper() != "CNY":
        raise ValueError("多币种暂未实现，仅支持 CNY")
    return value


def reject_blank_name(value):
    """主数据名称只拒绝全空白（strip 后为空），#309 发票号码空白拒绝的同款口径。

    只挂在 Create/Update 录入 schema 上：Out 继承 Base 的回显路径不能因
    存量空名变成 500。不改存储值（不 strip 落库）、不加 min_length 硬切。
    """
    if value is not None and not str(value).strip():
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "名称不能为空"},
            ai_instruction="STOP_RETRYING. 请提供真实名称；纯空格不是有效名称。",
        )
    return value


def blank_to_none(value):
    """可选文本留空 = 未填，不按非法值判（#191：界面下拉未选时送空串）。"""
    return None if isinstance(value, str) and not value.strip() else value


# 资产类别入参：留空按「未填」放行，非空值由字段自己的枚举 pattern 判合法值
AssetCategoryInput = Annotated[Optional[str], BeforeValidator(blank_to_none)]

# 输入模型里的日期字段：契约写 YYYY-MM-DD；给了带时间的写法也接，带时区的按北京时间取日期。
# 用 BeforeValidator 而不是 AfterValidator：pydantic 自带的 date 解析只认纯日期，
# 带时间的字符串会在进校验之前就被拒（与「带时区按北京时间换算」相悖）。
BusinessDate = Annotated[date, BeforeValidator(as_business_date)]
# 输入模型里的时间字段：带时区的换成北京时间并去掉时区，与库里不带时区的时间列一致
LocalDatetime = Annotated[datetime, AfterValidator(as_local_datetime)]
# 输入模型里的日历日期字段：对外 JSON 契约只声明 format: date（YYYY-MM-DD），
# 助手与按 format 校验的客户端因此只会看到日期；带时区的时刻仍按北京时间归一化，
# 那是入口兼容，不是注释里的契约承诺，契约只说日期。
CalendarDate = Annotated[
    datetime,
    AfterValidator(as_local_datetime),
    WithJsonSchema({"type": "string", "format": "date"}),
]
