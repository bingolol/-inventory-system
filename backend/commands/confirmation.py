"""命令层确认闸：不可逆写操作在真正执行前，先落一条待确认记录。

为什么在命令层
--------------
系统只接受前端与 MCP 两个操作入口。确认闸原先是 HTTP 中间件按 `X-Operator: ai`
判定的，AI 的 HTTP 写通道关闭后它再也不会被触发；而 MCP 工具直接调命令层，
不经过任何 HTTP 中间件。闸要拦住不可逆操作，就必须挂在两个入口都会经过的地方
——`commands.base.dispatch`。

闸怎么工作
----------
1. 命令在自己的契约里声明 `confirmation=ConfirmationDecl(summary=...)`，表明这是
   不可逆操作。
2. dispatch 走到闸时，若本次调用带了 `confirm_token`：校验令牌与命令、账本、
   参数快照三者一致（换一笔操作/换一个账本就不算同一张确认），且该记录已由
   前端写入批准时间，才放行并消费令牌。
3. 没带令牌或没批准：落一条待确认记录（形状是「命令类名 + 参数」而不是 HTTP
   请求），抛 `ConfirmationRequired`，由调用方（MCP 工具 / 路由）翻译成
   「已提交待确认」。

确认之后谁来执行
----------------
确认端点只把记录标成「已批准」，不执行命令。执行仍由发起方带同一张令牌重试
`dispatch` 完成——工具按自己的入参重建命令，回执就是工具原本的结构。之所以不在
确认端点里按 payload 反推命令：反推要处理嵌套对象、Decimal、缺字段等映射，得到的
是一条「看起来等价」的命令，而工具手上本来就有最原始的入参。

令牌不是放行凭据，`approved_at` 才是：令牌会随工具返回回传给 AI（否则 AI 无法
带令牌重试），手握令牌不等于有人点过确认。
"""

from __future__ import annotations

import contextvars
from contextlib import nullcontext
import json
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Optional

from operation_result import EntityType

# 令牌有效期（秒）。确认要人切到界面、看清是哪一笔再点，再回到对话让 AI 重试，
# 这个来回需要时间；过期后 AI 重新发起即可拿到新令牌。
TOKEN_TTL = 1800

# 「本轮调用视为用户已确认」的开关，只给测试与内部编排用。
# 系统只有前端与 MCP 两个操作入口，不可逆操作要人确认；测试扮演的正是
# 「用户点了确认」的那个前端，所以它们不该为了过闸把每条用例都改成两步。
# 生产代码不设置它——没有环境变量、没有配置项，只能由代码显式进出作用域。
_auto_confirm: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "confirm_auto_confirm", default=False)


def is_auto_confirmed() -> bool:
    return _auto_confirm.get()


@dataclass(frozen=True)
class ConfirmationDecl:
    """命令的确认声明：这条命令不可逆，执行前必须有人确认。

    `summary` 是给人看的一句话（「红冲销售单 #12」），写进待确认列表；
    `reversible=False` 时前端会额外提示「不可撤销」。
    """

    summary: str
    reversible: bool = False
    require_all_operators: bool = False
    # 当前只供全额原子收款：业务键只用来拦相互冲突的卡，批准仍绑定完整快照。
    reuse_exact_pending: bool = False
    # Optional business-owned read-only proof; the confirmation gate only binds and compares it.
    target_stamp: Optional[Callable[[Any, Any], str | None]] = None
    # A formally approved parent may cover an exactly-once child only under
    # the central transaction's existing source and effect obligations.
    # New-source children are explicit: their durable identity is created by
    # the same approved composite, not borrowed from an existing record.
    approved_existing_source_children: frozenset[str] = frozenset()
    approved_new_source_children: frozenset[str] = frozenset()

    def __post_init__(self):
        if not self.summary or not self.summary.strip():
            raise RuntimeError("确认声明必须写清「要对什么做什么」，不能留空")
        if self.target_stamp is not None and not callable(self.target_stamp):
            raise RuntimeError("确认原业务证据须由可调用的只读回调提供")
        existing = self.approved_existing_source_children
        new = self.approved_new_source_children
        if (not isinstance(existing, frozenset) or not isinstance(new, frozenset)
                or existing & new or any(not isinstance(name, str) or not name.strip() for name in existing | new)):
            raise RuntimeError("父审批覆盖的子业务必须以互斥的确切名称集合声明")


# 不可逆命令的确认登记表：命令名 → 摘要模板。
# 存量命令大多还没迁到 CommandContract（在 contract_baseline.LEGACY_COMMANDS 里），
# 给它们逐个补完整契约（校验 + 审计 + 幂等）是另一件独立工程；确认闸不该等它。
# 这张表只登记「这条命令不可逆」，摘要里的 {字段} 取命令上同名字段；编号藏在
# 嵌套入参里时（如项目结转的 data.transfer_id），按同名属性往里找一层。
IRREVERSIBLE_COMMANDS: dict[str, str] = {
    # 红冲类
    "ReverseExpense": "红冲费用 #{expense_id}",
    "ReversePayment": "红冲付款 #{payment_id}",
    "ReverseReceipt": "红冲收款 #{receipt_id}",
    "ReverseInvoice": "红冲发票 #{original_invoice_id}",
    "ReverseBankTransaction": "红冲银行流水 #{bank_transaction_id}",
    "ReverseCashFlowTransaction": "红冲现金流水 #{transaction_id}",
    "ReverseJournal": "红冲 {source_type} #{source_id} 的凭证",
    "ReversePersonalAdvance": "红冲个人垫付 #{advance_id}",
    "ReversePersonalAdvanceRepayment": "红冲垫付偿还 #{repayment_id}",
    "ReverseUnallocatedRepayment": "红冲待分配偿还 #{repayment_id}",
    "ReverseRepaymentAllocation": "撤销偿还分配 #{allocation_id}",
    "ReverseProjectCostTransfer": "红冲项目结转 #{transfer_id}",
    "ReverseInventoryAdjustment": "红冲库存调整 调整单 #{adj_id}",
    "ReverseDepreciation": "红冲折旧 #{depreciation_id}",
    "ReverseAssetDisposal": "红冲资产处置 #{asset_id}",
    # 取消/退货类
    "CancelOrder": "取消{order_type}单 #{order_id}{cash_handling_label}",
    "ReturnOrder": "退货{order_type}单 #{order_id}",
    "DisposeFixedAsset": "处置固定资产 #{asset_id}",
    # 库存盘点类：盘点既改库存数量又出凭证，且「盘亏转管理费用、盘盈转营业外收入」
    # 会直接改利润总额。纳入确认的理由不是金额大小，而是它常常被当成「补库存」
    # 随手调用——期初建账应走期初余额/商品初始库存，走盘点会把业主自有存货记成
    # 白得的货并冲减管理费用，利润被凭空抬高。审批转销是 1901 → 损益的最终一步，
    # 系统没有对应的撤销命令，必须确认。
    "AdjustInventory": "盘点调整商品 #{product_id} 库存至 {quantity}（原因：{reason}）",
    "ApproveInventoryAdjustment": "盘盈盘亏转销 调整单 #{adj_id}（不可撤销）",
    # 结构性口径变更：改的不是某一笔单据，而是后续所有期间的算法前提。
    # 固定资产改折旧参数只影响后续计提，但会让若干月份的折旧额与之前不同；
    # 纳税人身份切换决定税率与申报周期，改错了整本账口径都歪，且没有撤销命令。
    "UpdateFixedAsset": "修改固定资产 #{asset_id} 的卡片参数（折旧参数只影响后续计提）",
    "SwitchTaxpayerType": "纳税人身份切换为 {taxpayer_type}，自 {effective_date} 起生效",
    # 删除类
    "DeleteExpense": "删除费用 #{expense_id}",
    "DeleteProduct": "删除商品 #{product_id}",
    "DeletePartner": "删除往来单位 #{partner_id}",
    "DeletePersonalTransaction": "删除个人流水 #{tx_id}",
    "DeleteCashFlowTransaction": "删除现金流水 #{transaction_id}",
    "DeleteBankAccount": "删除银行账户 #{bank_account_id}",
    "DeleteInvoiceIntake": "删除收件草稿 #{intake_id}",
}


def confirmation_template(cmd: Any) -> Optional[ConfirmationDecl]:
    """只取确认要求。客户、金额等展示内容在业务校验之后才能生成。"""
    contract = getattr(type(cmd), "contract", None)
    declared = getattr(contract, "confirmation", None)
    if declared is not None:
        return declared
    template = IRREVERSIBLE_COMMANDS.get(type(cmd).__name__)
    return ConfirmationDecl(summary=template) if template is not None else None


def declaration_for(cmd: Any) -> Optional[ConfirmationDecl]:
    """按已核验的命令内容生成确认摘要。"""
    declaration = confirmation_template(cmd)
    if declaration is None:
        return None
    return replace(declaration, summary=_render_summary(declaration.summary, cmd))


_VALUE_LABELS = {
    ("order_type", "sale"): "销售",
    ("order_type", "purchase"): "采购",
}


def _lookup(cmd: Any, name: str) -> Any:
    """取摘要或对象描述要用的值：先看命令自己的字段，没有再往嵌套入参里找一层。"""
    value = getattr(cmd, name, None)
    if value is not None:
        return value
    for nested in (vars(cmd).values() if hasattr(cmd, "__dict__") else ()):
        value = getattr(nested, name, None)
        if value is not None:
            return value
    return None


def _render_summary(template: str, cmd: Any) -> str:
    """把摘要模板里的 {字段} 换成命令上的实际值；取不到就写成「?」。"""

    class _Safe(dict):
        def __missing__(self, key):
            value = _lookup(cmd, key)
            return "?" if value is None else _VALUE_LABELS.get((key, str(value)), str(value))

    return template.format_map(_Safe())


# 待确认摘要补充的对象信息：命令名 →（命令上的编号字段, 模型名, 取哪些列）。
# 只取名称、金额、日期这类能让人认出「是哪一笔」的列；银行账户只给开户行，不展示账号。
# 模型名写成 {order_type} / {partner_type} 时，按命令上的类型字段选销售/采购、客户/供应商。
_DETAIL_TARGETS = {
    "ReverseExpense": ("expense_id", "Expense", ("category", "amount_l1", "expense_date_l1", "description")),
    "DeleteExpense": ("expense_id", "Expense", ("category", "amount_l1", "expense_date_l1", "description")),
    "ReversePayment": ("payment_id", "Payment", ("payment_type", "amount_l1", "payment_date_l1", "description")),
    "ReverseReceipt": ("receipt_id", "Receipt", ("receipt_type", "amount_l1", "receipt_date_l1", "description")),
    "ReverseInvoice": ("original_invoice_id", "Invoice",
                       ("invoice_no", "counterparty_name", "amount_with_tax_l1", "issue_date_l1")),
    "ReverseBankTransaction": ("bank_transaction_id", "BankTransaction",
                               ("transaction_type", "amount_l1", "transaction_date_l1", "description")),
    "ReverseCashFlowTransaction": ("transaction_id", "CashFlowTransaction",
                                   ("amount_l1", "transaction_date_l1", "description")),
    "DeleteCashFlowTransaction": ("transaction_id", "CashFlowTransaction",
                                  ("amount_l1", "transaction_date_l1", "description")),
    "ReversePersonalAdvance": ("advance_id", "PersonalAdvance",
                               ("advancer_name", "amount_l1", "advance_date_l1", "description")),
    "ReversePersonalAdvanceRepayment": ("repayment_id", "PersonalAdvanceRepayment",
                                        ("amount_l1", "repayment_date_l1")),
    "ReverseUnallocatedRepayment": ("repayment_id", "PersonalAdvanceRepayment",
                                    ("amount_l1", "repayment_date_l1")),
    "ReverseRepaymentAllocation": ("allocation_id", "PersonalAdvanceRepaymentAllocation", ("amount_l1",)),
    "ReverseProjectCostTransfer": ("transfer_id", "ProjectCostTransfer", ("amount_l1", "transfer_date")),
    "ReverseInventoryAdjustment": ("product_id", "Product", ("name", "sku")),
    "AdjustInventory": ("product_id", "Product", ("name", "sku")),
    "ApproveInventoryAdjustment": ("product_id", "Product", ("name", "sku")),
    "ReverseDepreciation": ("asset_id", "FixedAsset", ("asset_code", "name")),
    "ReverseAssetDisposal": ("asset_id", "FixedAsset", ("asset_code", "name", "original_value_l1")),
    "DisposeFixedAsset": ("asset_id", "FixedAsset", ("asset_code", "name", "original_value_l1")),
    "UpdateFixedAsset": ("asset_id", "FixedAsset", ("asset_code", "name")),
    "CancelOrder": ("order_id", "{order_type}", ("order_no", "total_price_l1", "sale_date_l1", "purchase_date_l1")),
    "ReturnOrder": ("order_id", "{order_type}", ("order_no", "total_price_l1", "sale_date_l1", "purchase_date_l1")),
    "DeleteProduct": ("product_id", "Product", ("name", "sku")),
    "DeletePartner": ("partner_id", "{partner_type}", ("name",)),
    "DeletePersonalTransaction": ("tx_id", "PersonalTransaction",
                                  ("category", "amount_l1", "date_l1", "description")),
    "DeleteBankAccount": ("bank_account_id", "BankAccount", ("bank_name",)),
    "ConvertTaxPaymentRegistration": ("registration_id", "TaxPaymentRegistration",
        ("tax_type", "tax_period", "amount_l1", "tax_office_query_date_l1",
         "personal_payment_date_l1", "payer_name_l1", "declaration_id")),
    "DeleteInvoiceIntake": ("intake_id", "InvoiceIntake",
                            ("invoice_no", "counterparty_name", "original_filename")),
}
_TYPE_MODELS = {
    "order_type": {"sale": "SaleOrder", "purchase": "PurchaseOrder"},
    "partner_type": {"customer": "Customer", "supplier": "Supplier"},
}
_MONEY_COLUMNS = frozenset({"amount_l1", "amount_with_tax_l1", "total_price_l1", "original_value_l1"})
_TEXT_LABELS = {
    ("payment_type", EntityType.EXPENSE.value): "费用付款",
    ("payment_type", "purchase"): "采购付款",
    ("payment_type", "salary"): "工资",
    ("payment_type", "tax"): "缴税",
    ("receipt_type", "sale"): "销售收款",
    ("tax_type", "vat"): "增值税",
    ("tax_type", "surcharge"): "附加税",
    ("tax_type", "income_tax"): "企业所得税",
    ("tax_type", "iit"): "个人所得税",
}
_DESCRIPTION_LIMIT = 30


def _cell(column: str, value: Any) -> str:
    if column in _MONEY_COLUMNS:
        return f"{value:,.2f} 元"
    if "date" in column and hasattr(value, "date"):
        value = value.date()
    text = _TEXT_LABELS.get((column, str(value)), str(value))
    text = text if len(text) <= _DESCRIPTION_LIMIT else text[:_DESCRIPTION_LIMIT] + "…"
    labels = {"tax_office_query_date_l1": "税局缴款日 ", "personal_payment_date_l1": "实际个人付款日 ",
              "declaration_id": "原申报版本 #"}
    return labels.get(column, "") + text


def _target(db, cmd):
    source = _DETAIL_TARGETS.get(type(cmd).__name__)
    if source is None:
        return None, ()
    id_field, model_name, columns = source
    for type_field, options in _TYPE_MODELS.items():
        if model_name == "{" + type_field + "}":
            model_name = options.get(str(getattr(cmd, type_field, "")), "")
    import models
    if model_name == "TaxPaymentRegistration":
        from models_finance import TaxPaymentRegistration
        model = TaxPaymentRegistration
    else:
        model = getattr(models, model_name, None)
    row_id = getattr(cmd, id_field, None)
    if model is None or row_id is None:
        return None, ()
    return db.query(model).filter(model.id == row_id, model.account_id == cmd.account_id).first(), columns


def target_detail(db: Any, cmd: Any) -> str:
    """被操作对象的名称、金额、日期；对象在当前账本查不到时返回空串。"""
    row, columns = _target(db, cmd)
    if row is None:
        return ""
    return "，".join(
        _cell(column, value)
        for column in columns
        for value in (getattr(row, column, None),)
        if value not in (None, "")
    )


def confirmation_target_stamp(db, cmd) -> str | None:
    """Ask this command's declaration for its actual business proof, if required."""
    declaration = confirmation_template(cmd)
    if declaration is None or declaration.target_stamp is None:
        return None
    return declaration.target_stamp(db, cmd)


def confirmation_facts_digest(facts: dict) -> str:
    """Stable digest of exact JSON-compatible facts; never infer business fields."""
    from hashlib import sha256
    return sha256(json.dumps(_plain(facts), ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def pending_summary(cmd: Any, db: Any, declaration: ConfirmationDecl) -> str:
    """写进待确认记录的摘要：声明的一句话，加上被操作对象的名称、金额、日期。"""
    detail = target_detail(db, cmd)
    return f"{declaration.summary}（{detail}）" if detail else declaration.summary


class ConfirmationRequired(Exception):
    """命令需要人工确认后才能执行；携带待确认令牌与摘要。"""

    def __init__(self, token: str, summary: str, expires_at: float):
        self.token = token
        self.summary = summary
        self.expires_at = expires_at
        super().__init__(summary)


@dataclass
class PendingCommand:
    """一条待确认的命令记录（内存态，落库由 store 负责）。

    `approved_at` 是闸门的真正判据：令牌只证明「知道这条待确认记录」，不能
    证明「有人点过确认」。令牌会回传给 AI（否则它无法重试），所以放行必须看
    前端写入的批准时间，而不是「调用方手里有没有令牌」。
    """

    token: str
    command_name: str
    summary: str
    payload: dict = field(default_factory=dict)
    created_at: float = 0.0
    account_id: Optional[int] = None
    operator: str = ""
    approved_at: float = 0.0
    approver_user_id: int | None = None
    approver_session_uid: str | None = None
    approver_membership_generation: str | None = None

    @property
    def approved(self) -> bool:
        return self.approved_at > 0


def new_token() -> str:
    return uuid.uuid4().hex


def serialize_command(cmd: Any) -> dict:
    """把命令参数抽成可 JSON 化的快照，随待确认记录一起存下来。

    这份快照只用于让用户看清「被拦下的是哪一笔操作」，不用于重建命令执行：
    执行由发起方带令牌重试完成。参数里出现不能 JSON 化的对象时仍然直接失败，
    不静默丢弃——半份参数会让待确认记录描述的操作与实际不符。
    """
    from dataclasses import fields, is_dataclass

    if not is_dataclass(cmd):
        raise TypeError(f"{type(cmd).__name__} 不是 dataclass，无法抽取待确认参数")

    payload: dict[str, Any] = {}
    for item in fields(cmd):
        # account_id / operator 由入口注入；confirm_token 是「带哪张令牌重试」的
        # 传输字段，不是业务参数——把它算进快照会让「批准后带令牌重试」永远对不上。
        if item.name in ("account_id", "operator", "confirm_token"):
            continue
        value = getattr(cmd, item.name)
        if value is None or isinstance(value, (str, int, float, bool)):
            payload[item.name] = value
            continue
        # 嵌套 dataclass / pydantic 模型：递归取字段，保持可重建
        if is_dataclass(value):
            payload[item.name] = {f.name: _plain(getattr(value, f.name))
                                  for f in fields(value)}
            continue
        model_dump = getattr(value, "model_dump", None)
        if callable(model_dump):
            payload[item.name] = model_dump(mode="json")
            continue
        payload[item.name] = _plain(value)
    return payload


def _plain(value: Any) -> Any:
    """尽量转成可 JSON 化的值；转不了就抛错，不静默变成字符串。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return isoformat()
    from decimal import Decimal

    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"待确认参数里有无法序列化的值：{type(value).__name__}")


def _card_session_is_live(connection, *, account_id, epoch, user_id, session_uid, generation,
                          kind="browser", workspace_id=None) -> bool:
    from datetime import datetime
    from ledger_authority import _membership_generation_sql, valid_membership_generation
    from ledger_identity import valid_ledger_uid

    if type(user_id) is not int or not valid_ledger_uid(session_uid) or not valid_membership_generation(generation):
        return False
    if kind == "mcp_device":
        from ledger_authority import active_mcp_device_principal
        live = active_mcp_device_principal(lambda sql, args: connection.exec_driver_sql(sql, args).fetchone(),
            workspace_id=workspace_id, restore_epoch=epoch, now=datetime.now().isoformat(sep=" "), pairing_id=session_uid)
        return (live is not None and live[0] == user_id and live[7] == account_id
                and live[4] == generation and live[5] == "read_write")
    if kind != "browser":
        return False
    return connection.exec_driver_sql(
        "SELECT 1 FROM user_tokens t JOIN users u ON u.id=t.user_id "
        "WHERE t.session_uid=? AND t.restore_epoch=? AND t.user_id=? "
        "AND t.access_expires_at>? AND u.is_active=1 AND u.must_change_password=0 "
        "AND " + _membership_generation_sql("?") + "=?",
        (session_uid, epoch, user_id, datetime.now().isoformat(sep=" "), account_id, generation),
    ).first() is not None


def scoped_card_is_live(connection, record: PendingCommand, scope, *, requestor_only=False) -> bool:
    """在同一授权连接核对发起者、批准者、账套代际与恢复批次。"""
    if (record is None or record.account_id != scope.account_id
            or record.payload.get("_ledger_uid") != scope.ledger_uid
            or record.payload.get("_restore_epoch") != scope.restore_epoch
            or record.payload.get("_lifecycle_revision") != scope.lifecycle_revision):
        return False
    user_id = record.payload.get("_requestor_user_id")
    session_uid = record.payload.get("_requestor_session_uid")
    if requestor_only and (user_id, session_uid) != (scope.authenticated_user_id, scope.session_uid):
        return False
    kind = record.payload.get("_requestor_session_kind", "browser")
    generation = record.payload.get("_requestor_membership_generation")
    if requestor_only and (kind, generation) != (scope.session_kind, scope.membership_generation):
        return False
    if not _card_session_is_live(connection, account_id=scope.account_id,
            epoch=scope.restore_epoch, user_id=user_id, session_uid=session_uid, generation=generation,
            kind=kind, workspace_id=scope.workspace_id):
        return False
    return not record.approved or _card_session_is_live(connection, account_id=scope.account_id,
        epoch=scope.restore_epoch, user_id=record.approver_user_id, session_uid=record.approver_session_uid,
        generation=record.approver_membership_generation)


def require_live_approval(connection, record: PendingCommand) -> None:
    """消费之前在实际连接核验当前账套授权、原发起者与批准者。"""
    from errors import BusinessError, ErrorCode
    from ledger_authority import authorize_ledger_on_connection, current_ledger_authority

    caller = current_ledger_authority()
    if caller is None or not record.approved:
        raise BusinessError(code=ErrorCode.CONFIRMATION_CARD_MISMATCH)
    scope = authorize_ledger_on_connection(
        lambda sql, parameters: connection.exec_driver_sql(sql, parameters).fetchone(),
        account_id=caller.account_id, authority=caller, write=True)
    if not scoped_card_is_live(connection, record, scope, requestor_only=True):
        raise BusinessError(code=ErrorCode.CONFIRMATION_CARD_MISMATCH)


def _object_payload(raw) -> dict:
    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


class PendingCommandStore:
    """待确认命令的存储：与 HTTP 确认闸共用同一张表，用 kind 区分形状。

    - kind="http"  ：旧的 HTTP 请求形状（method/path/body），重放走 HTTP
    - kind="command"：命令形状（command_name + payload），重放走 dispatch

    两种形状并存是为了让「前端已弹出的待确认项」在升级后仍然可确认；
    新产生的记录一律是 command 形状。
    """

    TABLE = "pending_command_confirms"

    @staticmethod
    def _dml_table():
        from sqlalchemy import column, table
        return table("pending_command_confirms", column("token"), column("command_name"),
                     column("summary"), column("payload"), column("account_id"),
                     column("operator"), column("created_at"), column("approved_at"), schema="main")

    def __init__(self) -> None:
        # 记录「在哪个库上建过表」而不是布尔值：测试与多工作区会切库，
        # 布尔缓存会让新库里没有表却以为已建好（no such table）。
        self._table_db: Optional[str] = None

    def _ensure_table(self) -> None:
        # 表由启动前迁移建立；任何查询入口均不能隐式修改库结构。
        from sqlalchemy import inspect
        from errors import BusinessError, ErrorCode

        if self._table_db == self._current_db_key():
            return
        with self._engine_connect() as conn:
            inspector = inspect(conn)
            if not inspector.has_table(self.TABLE):
                raise BusinessError(code=ErrorCode.INTERNAL_ERROR, data={"reason_code":"confirmation_storage_unverified"})
        self._table_db = self._current_db_key()

    @staticmethod
    def _current_db_key() -> str:
        """当前库的标识：引擎 URL 变化即视为换了库。"""
        from database import _engine
        try:
            return str(_engine.url)
        except Exception:  # pragma: no cover - 引擎未就绪时按「未知库」处理
            return "unknown"

    def _engine_connect(self):
        from database import _engine
        return _engine.connect()

    def put(self, record: PendingCommand) -> None:
        from database import control_table_write
        from sqlalchemy import text

        # created_at 缺值（0.0）时补当前时间：0 会被 get() 的过期判定当成早已过期，
        # 记录刚落库就读不回来。补在这里而不是给字段默认 time.time()，
        # 是因为命令 dataclass 的默认值会被 G-46 判成「构造缺值静默顶替」。
        if not record.created_at:
            record.created_at = time.time()

        self._ensure_table()
        with self._engine_connect() as conn, control_table_write(conn, self.TABLE):
            conn.execute(self._dml_table().delete().where(text("token = :t")),
                         {"t": record.token})
            self._insert(conn, record)
            conn.commit()

    def _insert(self, conn, record: PendingCommand) -> None:
        conn.execute(self._dml_table().insert().values(
            token=record.token, command_name=record.command_name, summary=record.summary,
            payload=json.dumps(record.payload, ensure_ascii=False),
            account_id=record.account_id, operator=record.operator,
            created_at=record.created_at, approved_at=record.approved_at))

    @staticmethod
    def _scoped_key(payload: Any) -> str | None:
        """只读出该 opt-in 的业务键；金额、客户等仍按完整快照比对。"""
        if not isinstance(payload, dict):
            return None
        data = payload.get("data")
        sale = data.get("sale") if isinstance(data, dict) else None
        key = sale.get("idempotency_key") if isinstance(sale, dict) else None
        return (key.strip() or None) if isinstance(key, str) else None

    def resolve_scoped(self, candidate: PendingCommand, presented_token: str | None) -> PendingCommand | None:
        """复用、申请或原子消费仅限 opt-in 命令；None 表示本轮明确消费已批准的原卡。"""
        from errors import BusinessError, ErrorCode
        from database import control_table_write
        from sqlalchemy import text

        key = self._scoped_key(candidate.payload)
        if key is None:
            raise BusinessError(code=ErrorCode.CONFIRMATION_CARD_MISMATCH)

        self._ensure_table()
        with self._engine_connect() as conn, control_table_write(conn, self.TABLE):
            # SQLite 跨进程串行：查旧卡、插新卡或消费已批卡必须是同一个写事务。
            conn.execute(text("BEGIN IMMEDIATE"))
            now = time.time()
            rows = conn.execute(text(
                "SELECT token, summary, payload, created_at, approved_at, operator, "
                "approver_user_id, approver_session_uid, approver_membership_generation FROM " + self.TABLE
                + " WHERE command_name = :name AND account_id = :account_id AND created_at >= :cutoff"
                " AND CASE WHEN json_valid(payload) THEN json_extract(payload, '$._ledger_uid') END = :ledger_uid"
                " AND CASE WHEN json_valid(payload) THEN json_extract(payload, '$._restore_epoch') END = :epoch"
                " AND CASE WHEN json_valid(payload) THEN json_extract(payload, '$._lifecycle_revision') END = :revision"
                " ORDER BY (approved_at > 0) DESC, created_at ASC, token ASC"
            ), {"name": candidate.command_name, "account_id": candidate.account_id,
                "ledger_uid": candidate.payload.get("_ledger_uid"), "cutoff": now - TOKEN_TTL,
                "epoch": candidate.payload.get("_restore_epoch"),
                "revision": candidate.payload.get("_lifecycle_revision")}).fetchall()

            exact = []
            conflicts = set()
            for token, summary, raw, created, approved, operator, approver_id, approver_session, approver_generation in rows:
                try:
                    snapshot = json.loads(raw) if raw else None
                except (TypeError, ValueError):
                    snapshot = None
                from ledger_authority import current_ledger_authority
                caller = current_ledger_authority()
                if caller is None or not isinstance(snapshot, dict) or not _card_session_is_live(
                    conn, account_id=candidate.account_id, epoch=caller.restore_epoch,
                    user_id=snapshot.get("_requestor_user_id"), session_uid=snapshot.get("_requestor_session_uid"),
                    generation=snapshot.get("_requestor_membership_generation"),
                    kind=snapshot.get("_requestor_session_kind", "browser"), workspace_id=caller.workspace_id
                ) or (approved and not _card_session_is_live(conn, account_id=candidate.account_id,
                    epoch=caller.restore_epoch, user_id=approver_id, session_uid=approver_session,
                    generation=approver_generation)):
                    continue
                stored_key = self._scoped_key(snapshot)
                if stored_key is None:
                    conflicts.add("unknown")
                    continue
                if stored_key != key:
                    continue
                if (operator or "") != candidate.operator or snapshot != candidate.payload:
                    conflicts.add("approved" if approved else "pending")
                    continue
                exact.append(PendingCommand(token=token, command_name=candidate.command_name,
                                            summary=summary, payload=snapshot, created_at=created,
                                            account_id=candidate.account_id, operator=operator or "",
                                            approved_at=approved or 0.0, approver_user_id=approver_id,
                                            approver_session_uid=approver_session,
                                            approver_membership_generation=approver_generation))

            matched = next((item for item in exact if item.token == presented_token), None)
            if presented_token is not None and matched is None:
                # 不区分错账本、错操作者、改参、撤销或过期，避免把别人的卡信息当回执。
                raise BusinessError(code=ErrorCode.CONFIRMATION_CARD_MISMATCH)
            if conflicts:
                state = "unknown" if "unknown" in conflicts else "approved" if "approved" in conflicts else "pending"
                raise BusinessError(code=ErrorCode.CONFIRMATION_CANDIDATE_CONFLICT, data={"state": state})

            # 参数相同不代表卡上的内容仍准确。这里仅核对已展示的摘要；连版本升级
            # 引起的摘要格式改变也须重新确认。不换卡、不消费原批准，并保留原状态。
            if any(item.summary != candidate.summary for item in exact):
                state = "approved" if any(item.approved for item in exact) else "pending"
                raise BusinessError(code=ErrorCode.CONFIRMATION_SUMMARY_CHANGED, data={"state": state})

            if matched is not None and matched.approved:
                self._consume_approved(conn, matched)
                conn.commit()
                return None

            if exact:
                conn.commit()
                # 仅持原未批准令牌时续等；无令牌时若原卡已批准，调用方不得回传令牌。
                return matched or exact[0]

            candidate.created_at = now
            self._insert(conn, candidate)
            conn.commit()
            return candidate

    def _consume_approved(self, conn, record: PendingCommand) -> None:
        """Consume only the exact live approved card, inside the caller's write lock."""
        from errors import BusinessError, ErrorCode
        from sqlalchemy import text

        require_live_approval(conn, record)
        result = conn.execute(self._dml_table().delete().where(text(
            "token = :token AND command_name = :name"
            " AND account_id = :account_id AND operator = :operator AND created_at = :created"
            " AND approved_at = :approved AND approved_at > 0 AND created_at >= :cutoff"
        )), {"token": record.token, "name": record.command_name, "account_id": record.account_id,
            "operator": record.operator, "created": record.created_at,
            "approved": record.approved_at, "cutoff": time.time() - TOKEN_TTL})
        if result.rowcount != 1:
            raise BusinessError(code=ErrorCode.CONFIRMATION_CARD_MISMATCH)

    def resolve_presented(self, candidate: PendingCommand, presented_token: str | None) -> PendingCommand | None:
        """Ordinary cards do not deduplicate by business key, but consume under the same lock."""
        from errors import BusinessError, ErrorCode
        from database import control_table_write
        from sqlalchemy import text

        self._ensure_table()
        with self._engine_connect() as conn, control_table_write(conn, self.TABLE):
            conn.execute(text("BEGIN IMMEDIATE"))
            record = self.get(presented_token, connection=conn) if presented_token else None
            if record is not None and record.payload.get("_ledger_uid") != candidate.payload.get("_ledger_uid"):
                raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
            if (record is not None and record.command_name == candidate.command_name
                    and record.account_id == candidate.account_id and record.operator == candidate.operator
                    and record.payload == candidate.payload):
                if record.summary != candidate.summary:
                    raise BusinessError(code=ErrorCode.CONFIRMATION_SUMMARY_CHANGED,
                                        data={"state": "approved" if record.approved else "pending"})
                if record.approved:
                    self._consume_approved(conn, record)
                    conn.commit()
                    return None
                conn.commit()
                return record
            # Missing/consumed or changed command: a fresh, unapproved card,
            # never reuse the old approval. Preserve the ordinary-card policy.
            candidate.created_at = time.time()
            self._insert(conn, candidate)
            conn.commit()
            return candidate

    def approve_verified(self, db, token: str, scope) -> bool:
        from sqlalchemy import text
        result = db.execute(text(
            "UPDATE " + self.TABLE + " SET approved_at=:now,approver_user_id=:user,approver_session_uid=:session,"
            "approver_membership_generation=:generation "
            "WHERE token=:token AND account_id=:account AND approved_at<=0 AND created_at>=:cutoff "
            "AND CASE WHEN json_valid(payload) THEN json_extract(payload, '$._ledger_uid') END=:uid "
            "AND CASE WHEN json_valid(payload) THEN json_extract(payload, '$._restore_epoch') END=:epoch "
            "AND CASE WHEN json_valid(payload) THEN json_extract(payload, '$._lifecycle_revision') END=:revision "
            "AND CASE WHEN json_valid(payload) THEN json_extract(payload, '$._requestor_session_uid') END IS NOT NULL"
        ), {"now": time.time(), "cutoff": time.time() - TOKEN_TTL, "token": token,
            "account": scope.account_id, "uid": scope.ledger_uid, "epoch": scope.restore_epoch,
            "user": scope.authenticated_user_id, "session": scope.session_uid,
            "generation": scope.membership_generation, "revision": scope.lifecycle_revision})
        return result.rowcount == 1

    def approve(self, token: str) -> bool:
        """标记「用户已在前端点过确认」；返回是否命中一条未过期的待确认记录。

        只写批准时间，不执行命令：执行仍由调用方带令牌重试完成，两条入口
        （前端/MCP）共用同一条落地路径，后端不必按 payload 重建命令。
        """
        from database import control_table_write
        from sqlalchemy import text

        self._ensure_table()
        with self._engine_connect() as conn, control_table_write(conn, self.TABLE):
            result = conn.execute(self._dml_table().update().values(approved_at=time.time())
                                  .where(text("token = :t AND approved_at <= 0")), {"t": token})
            conn.commit()
            return result.rowcount > 0

    def get(self, token: str, *, connection=None) -> Optional[PendingCommand]:
        from sqlalchemy import text

        if connection is None:
            self._ensure_table()
        with (self._engine_connect() if connection is None else nullcontext(connection)) as conn:
            row = conn.execute(text(
                "SELECT command_name, summary, payload, account_id, operator, "
                "       created_at, approved_at, approver_user_id, approver_session_uid, approver_membership_generation "
                "FROM " + self.TABLE + " WHERE token = :t"
            ), {"t": token}).fetchone()
        if row is None:
            return None
        if time.time() - row[5] > TOKEN_TTL:
            return None
        return PendingCommand(
            token=token,
            command_name=row[0],
            summary=row[1],
            payload=_object_payload(row[2]),
            created_at=row[5],
            account_id=row[3],
            operator=row[4] or "",
            approved_at=row[6] or 0.0,
            approver_user_id=row[7], approver_session_uid=row[8], approver_membership_generation=row[9],
        )

    def remove(self, token: str) -> None:
        from database import control_table_write
        from sqlalchemy import text

        self._ensure_table()
        with self._engine_connect() as conn, control_table_write(conn, self.TABLE):
            conn.execute(self._dml_table().delete().where(text("token = :t")),
                         {"t": token})
            conn.commit()

    def purge_expired(self) -> None:
        """清掉已过期的记录：没人重试的待确认不会再被取用，留着只会越积越多。"""
        from database import control_table_write
        from sqlalchemy import text

        self._ensure_table()
        with self._engine_connect() as conn, control_table_write(conn, self.TABLE):
            conn.execute(self._dml_table().delete().where(text(":now - created_at > :ttl")),
                         {"now": time.time(), "ttl": TOKEN_TTL})
            conn.commit()

    def list_pending(self, *, connection=None, scope=None, requestor_only=False) -> list[dict]:
        from sqlalchemy import text

        if connection is None:
            self._ensure_table()
        now = time.time()
        with (self._engine_connect() if connection is None else nullcontext(connection)) as conn:
            rows = conn.execute(text(
                "SELECT token, command_name, summary, account_id, operator, created_at, "
                "approved_at, payload, approver_user_id, approver_session_uid, approver_membership_generation "
                "FROM " + self.TABLE + " WHERE created_at>=:cutoff "
                "AND (:aid IS NULL OR (account_id=:aid AND "
                "CASE WHEN json_valid(payload) THEN json_extract(payload, '$._ledger_uid') END=:uid AND "
                "CASE WHEN json_valid(payload) THEN json_extract(payload, '$._restore_epoch') END=:epoch AND "
                "CASE WHEN json_valid(payload) THEN json_extract(payload, '$._lifecycle_revision') END=:revision)) "
                "ORDER BY created_at DESC"
            ), {"cutoff": now - TOKEN_TTL, "aid": scope.account_id if scope else None,
                "uid": scope.ledger_uid if scope else None, "epoch": scope.restore_epoch if scope else None,
                "revision": scope.lifecycle_revision if scope else None}).fetchall()
            result = []
            for token, name, summary, aid, operator, created, approved, raw, approver_id, approver_session, approver_generation in rows:
                instance = PendingCommand(token=token, command_name=name, summary=summary, account_id=aid,
                    operator=operator or "", created_at=created, approved_at=approved or 0,
                    payload=_object_payload(raw), approver_user_id=approver_id, approver_session_uid=approver_session,
                    approver_membership_generation=approver_generation)
                if scope is not None and not scoped_card_is_live(
                        conn, instance, scope, requestor_only=requestor_only):
                    continue
                result.append({"token": token, "confirm_token": token, "kind": "command",
                    "command_name": name, "summary": summary, "account_id": aid, "operator": operator,
                    "created_at": created, "expires_at": created + TOKEN_TTL, "approved": bool(approved),
                    "ledger_uid": instance.payload.get("_ledger_uid")})
            return result


pending_command_store = PendingCommandStore()
