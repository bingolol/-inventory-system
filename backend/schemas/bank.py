"""银行账户/流水 Schema"""

from pydantic import BaseModel, Field, ConfigDict, PrivateAttr, field_validator, model_validator
from typing import Optional, List, Literal
from datetime import date, datetime, time, timezone
from decimal import Decimal

from enums import BANK_BALANCE_STATUS_PATTERN, TRANSACTION_TYPE_PATTERN
from .common import BusinessDate, PaginatedResponse, validate_cny_currency


class BankAccountBase(BaseModel):
    bank_name: str = Field(..., max_length=100, description="银行名称")
    account_number: str = Field(..., max_length=50, description="银行账号")
    balance: Decimal = Field(ge=0, max_digits=12, decimal_places=2, description="当前余额")
    description: str = Field(default="", max_length=500, description="描述")


class BankAccountCreate(BankAccountBase):
    opening_balance_id: Optional[int] = Field(None, gt=0, description="兼容旧联动参数：开户不接受绑定；请先零开户再明确绑定原期初")
    currency: Optional[str] = Field(None, description="币种；仅支持 CNY")

    @field_validator("currency")
    @classmethod
    def _currency_only_cny(cls, value):
        return validate_cny_currency(value)


class BankAccountUpdate(BaseModel):
    bank_name: Optional[str] = None
    account_number: Optional[str] = None
    balance: Optional[Decimal] = None
    description: Optional[str] = None
    currency: Optional[str] = Field(None, description="币种；仅支持 CNY")

    @field_validator("currency")
    @classmethod
    def _currency_only_cny(cls, value):
        return validate_cny_currency(value)


class BankAccountOut(BankAccountBase):
    id: int
    account_id: int
    created_at: datetime
    balance: Decimal = Field(default=Decimal('0'), validation_alias="balance_l4")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class BankAccountList(BaseModel):
    total: int
    items: List[BankAccountOut]


# ── 银行流水 Schema ──

class BankTransactionBase(BaseModel):
    bank_account_id: int = Field(..., description="银行账户ID")
    transaction_type: str = Field(..., pattern=TRANSACTION_TYPE_PATTERN, description="类型: inflow/outflow")
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2, description="金额")
    transaction_date: datetime = Field(..., description="交易日期")
    description: str = Field(default="", max_length=500, description="描述")
    reference_no: str = Field(default="", max_length=100, description="银行流水号（为空时系统自动分配）")
    # 调用方传键（#306，形态照 Payment.client_request_id_l1）：可选；同账本同请求号
    # 只落一笔流水，重复提交返回首次结果；不传时不做重试判定（兼容旧行为）
    client_request_id_l1: Optional[str] = Field(
        None, max_length=100,
        description="客户端生成的幂等请求号；同一账本内相同请求号只落一笔流水，"
                    "重复提交返回首次结果；不传时不做重试判定")

    @field_validator("client_request_id_l1")
    @classmethod
    def _strip_client_request_id(cls, value):
        return (value or "").strip() or None


def _legacy_parse(source) -> tuple[Optional[datetime], bool]:
    """按旧版 datetime 解析口径复算原始输入的挂钟时刻（只用于旧流水查重）。

    纯数字与数字按 Unix 秒（UTC）解释；ISO 文本保留文本自身时区下的挂钟时刻。
    返回 (naive 挂钟时刻, 旧解析是否带时区)。
    """
    if isinstance(source, datetime):
        return source.replace(tzinfo=None), source.tzinfo is not None
    if isinstance(source, date):
        return datetime.combine(source, time.min), False
    if isinstance(source, bool):
        return None, False
    if isinstance(source, (int, float, Decimal)):
        try:
            return datetime.fromtimestamp(float(source), timezone.utc).replace(tzinfo=None), True
        except (OverflowError, OSError, ValueError):
            return None, False
    if isinstance(source, str):
        text = source.strip()
        if text and text.isascii() and text.isdigit():
            try:
                return datetime.fromtimestamp(float(text), timezone.utc).replace(tzinfo=None), True
            except (OverflowError, OSError, ValueError):
                return None, False
        try:
            if len(text) == 10:
                return datetime.combine(date.fromisoformat(text), time.min), False
            parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
            return parsed.replace(tzinfo=None), parsed.tzinfo is not None
        except ValueError:
            return None, False
    return None, False


class BankTransactionCreate(BankTransactionBase):
    # 输入契约只声明日期；回显（BankTransactionOut）仍是库里的时间戳类型
    transaction_date: BusinessDate = Field(..., description="交易日期")
    # 保留原解析只为旧请求号查重。日期格式的内部判据不作为 API 可写字段。
    _calendar_input: bool = PrivateAttr(default=True)
    _legacy_wall: Optional[datetime] = PrivateAttr(default=None)
    _legacy_aware: bool = PrivateAttr(default=False)

    @model_validator(mode="wrap")
    @classmethod
    def _calendar_origin(cls, values, handler):
        parsed = handler(values)
        if isinstance(values, dict):
            source = values.get("transaction_date")
            if isinstance(source, (int, float, Decimal, str)):
                text = source.strip() if isinstance(source, str) else ""
                parsed._calendar_input = len(text) >= 10 and text[4] == "-" and text[7] == "-"
            parsed._legacy_wall, parsed._legacy_aware = _legacy_parse(source)
        return parsed

    @property
    def calendar_input(self) -> bool:
        return self._calendar_input

    @property
    def legacy_wall(self) -> Optional[datetime]:
        return self._legacy_wall

    @property
    def legacy_aware(self) -> bool:
        return self._legacy_aware


class BankBalanceBasis(BaseModel):
    """逐笔余额的来源观察点：statement_id 可回查 GET /api/bank/statement/{id}。"""
    statement_id: int = Field(..., description="对账单 ID")
    kind: str = Field(..., description="观察点口径: closing=该日日终 / opening=该日日初")
    boundary_date: str = Field(..., description="生效边界日期 YYYY-MM-DD")
    amount: Decimal = Field(..., description="银行原文给出的余额")
    source_type: str = Field(..., description="依据录入方式，取值见 enums.EvidenceSourceType")
    source_label: str = Field(..., description="录入方式中文标签")
    source_detail: str = Field(..., description="依据正文：原件路径与指纹、观察时点")


class BankAuthoritySourceRef(BaseModel):
    entity_type: str
    entity_id: int = Field(gt=0)


class BankAuthorityAction(BaseModel):
    allowed: bool
    reason_code: Optional[str]
    source_ref: Optional[BankAuthoritySourceRef]
    period: Optional[str]


class BankAuthorityActions(BaseModel):
    recognize_interest: BankAuthorityAction
    recognize_fee: BankAuthorityAction
    create_unallocated_repayment: BankAuthorityAction
    reverse: BankAuthorityAction
    classify: BankAuthorityAction
    revoke_classification: BankAuthorityAction


class BankSourceAuthority(BaseModel):
    """Only the server resolves source facts and action eligibility."""
    status: Literal["unclaimed", "bank_entry", "linked_document", "unallocated_repayment",
                    "reversed", "reversal", "conflict", "unknown"]
    source_refs: List[BankAuthoritySourceRef]
    voucher_id: Optional[int]
    original_transaction_id: Optional[int]
    reversal_transaction_id: Optional[int]
    repayment_allocation_status: Optional[str]
    actions: BankAuthorityActions


class BankTransactionOut(BankTransactionBase):
    id: int
    account_id: int
    amount: Decimal = Field(validation_alias="amount_l1")
    transaction_date: datetime = Field(validation_alias="transaction_date_l1")
    # 余额四字段一律由读侧计算入口填（services.bank_balance），必填且无默认：
    # balance_after_l4 是录入顺序缓存，补录历史流水时与银行该时点余额不符，不再透传。
    balance_after: Optional[Decimal] = Field(
        ..., description="账内计算余额；未核实时为空，不是 0")
    balance_status: str = Field(
        ..., pattern=BANK_BALANCE_STATUS_PATTERN,
        description="计算状态，取值见 enums.BankBalanceStatus")
    balance_basis: Optional[BankBalanceBasis] = Field(
        ..., description="余额来源观察点；无依据时为空")
    balance_order_basis: str = Field(
        ..., description="排序依据口径说明（账内计算顺序，非银行原文序号）")
    # 对外字段名保持 related_entity_*，列已统一为 source_type/source_id（#211）
    related_entity_type: Optional[str] = Field(None, validation_alias="source_type")
    related_entity_id: Optional[int] = Field(None, validation_alias="source_id")
    # 已冲红流水不再提供「确认性质」入口（前端按此列隐藏操作，冲红镜像行天然带来源列）
    is_reversed: bool = Field(default=False, description="是否已冲红")
    source_authority: BankSourceAuthority = Field(..., description="已核对的当前来源与允许的动作，不由客户端猜测")
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class BankTransactionRecognize(BaseModel):
    """确认已有流水的业务性质并生成利息/手续费凭证。

    金额、日期、银行账户、流入流出方向一律取流水真相源，请求体不得携带
    （extra=forbid）——流水是已发生的银行事实，本操作只补总账侧凭证，
    不新建流水、不改银行余额。
    """
    entry_type: str = Field(..., description="业务性质: interest_income(利息收入,流入)/bank_fee(手续费,流出)")
    basis: str = Field(default="", max_length=500, description="确认依据（如银行回单、扣费短信、对账单说明）")
    note: str = Field(default="", max_length=500, description="必要说明")

    model_config = ConfigDict(extra="forbid")


class BankTransactionClassify(BaseModel):
    """指定这笔流水属于现金流量表的哪一行（用户明确认领）。

    现金流量表的每一行都要求「这笔钱是什么」，而系统只认可回查的依据
    （关联单据、对方科目、手工指定）。没有依据的流水不会被猜进任何一行，
    而是留在待确认清单里等用户认领——本接口就是认领动作。

    项目码取 `crud.finance.cash_flow_classifier.CF_LINE_MAP` 的键
    （CF01~CF06、CF08~CF12、CF14~CF18），不接受任意字符串。
    """
    cash_flow_item_code: str = Field(
        ..., description="现金流量表项目码，如 CF01（销售收到的现金）、CF05（支付的税费）")
    basis: str = Field(
        default="", max_length=500,
        description="认领依据（如银行回单、合同、业务说明）；认领是人工判断，记下依据便于日后复核")

    model_config = ConfigDict(extra="forbid")


class BankTransactionListSummary(BaseModel):
    """银行流水合计（#180）：该账户全部流水的后端聚合，不受分页影响。

    inflow_total/outflow_total 是整个账户按流水类型分别求和；
    前端不得对已加载流水 filter+reduce，否则超过一页就静默少算。
    """
    inflow_total: Decimal = Field(..., description="全部流入合计")
    outflow_total: Decimal = Field(..., description="全部流出合计")


class BankTransactionListResponse(PaginatedResponse[BankTransactionOut]):
    summary: BankTransactionListSummary
