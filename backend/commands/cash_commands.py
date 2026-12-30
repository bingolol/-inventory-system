"""现金流相关 Command + Handler

费用(Expense)、付款(Payment)、收款(Receipt) 的写操作统一下沉到本模块，
routers 只负责解析请求并 dispatch。后续业务规则校验只需在 Handler 处注入。
"""

from services.tax_declaration_versions import active_version
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Optional

from commands import idempotency

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.impact_readonly import READONLY_MUTATION_IMPACT
from commands.impact_expense import EXPENSE_IMPACT
from commands.impact_expense_reverse import EXPENSE_REVERSE_IMPACT, EXPENSE_REVERSE_SOURCE_IMPACT
from commands.contract import (
    AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck,
)
from commands.impact_receipt import RECEIPT_IMPACT
from commands.impact_cash_reverse import CASH_REVERSE_IMPACT, replay_cash_reverse, validate_cash_reverse
from commands.impact_payment import PAYMENT_IMPACT
from crud.base import log_op
from crud.invoice_linkage import has_invoice as linkage_has_invoice
from commands.reversal_ops import reverse_single_payment, reverse_single_receipt
from engine_bank import BankEngine
from enums import (
    ENUM_LABELS, PAYMENT_TAX_TYPE_LABELS,
    FlowBusinessKind, InvoiceDirection, OrderStatus, PaymentMethod, PaymentStatus,
    flow_business_kind_for_payment,
)
from errors import BusinessError, ErrorCode
from finance_integration import (
    post_journal, reverse_journal, EXPENSE_ACCOUNT_CODE_MAP,
    resolve_payment_debit_account,
)
from lineage import reads, writes
from models import Expense, FixedAsset, Invoice, Payment, PersonalAdvance, PurchaseOrder, Receipt, SaleOrder
from models_finance import AccountMove, SurchargeDeclaration, VATDeclaration
from operation_result import EntityType, OperationResult, OperationType
from schemas import ExpenseCreate, ExpenseUpdate
from schemas.payment import PaymentCreate, PaymentOut
from schemas.receipt import ReceiptCreate, ReceiptOut
from services.personal_advance_link import create_linked_advance, create_linked_expense_advance, get_linked_advance, get_linked_expense_advance
from services.expense_payment_allocations import allocation_rows, create_payment_allocations
from services.expense_entry import resolve_payment_status, validate_expense_entry
from services.payable_status import (
    active_payments_for_expense,
    ensure_expense_payable,
    ensure_payment_within_remaining,
    recalculate_payment_status,
)
from services.receivable_status import invoice_linked_customer_sale, recalculate_sale_order_status
from services.reversal_status import payment_is_reversed, receipt_is_reversed
from utils import to_decimal, Q2
from utils.price import ROUND_HALF_UP
from utils.period import period_hash
from account_codes import ACCOUNTS_PAYABLE, ADMINISTRATIVE_EXPENSES, CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE, OTHER_PAYABLES, PAYROLL_PAYABLE


# ═══════════════════════════════════════════════════════════
# Expense Commands
# ═══════════════════════════════════════════════════════════

# 同一账本内“内容完全相同”的短时重复窗口：超过该窗口仍允许登记，
# 避免把同一天的两笔同额同摘要费用永久判死。
EXPENSE_DUPLICATE_WINDOW_SECONDS = 60


def _expense_result(db, account_id, db_expense, linked_advance, replayed=False):
    """费用创建/幂等重放共用同一响应结构，避免重放时返回另一种格式。"""
    changes = (
        {"advance_id": linked_advance.id,
         "other_payable": {"amount": f"+{db_expense.amount_l1}"}}
        if linked_advance
        else {"payable": {"amount": f"+{db_expense.amount_l1}"}}
    )
    if replayed:
        changes = {**changes, "replayed": True}
    return OperationResult(
        operation=OperationType.CREATE,
        entity_type=EntityType.EXPENSE,
        entity_id=db_expense.id,
        summary=(f"费用已存在，返回首次创建结果（幂等重放），ID={db_expense.id}"
                 if replayed
                 else f"费用创建成功，类别：{db_expense.category}，金额 {db_expense.amount_l1}"),
        ai_hint=("同一 request_id 已登记过，未重复建单、未重复过账。"
                 if replayed
                 else (f"个人垫付费用已创建并关联垫付明细 #{linked_advance.id}；无需重复付款。"
                       if linked_advance
                       else "费用已创建，状态为未付款。如需付款，请调用 create_payment（付款类型选费用付款）。")),
        data={
            "id": db_expense.id,
            "account_id": db_expense.account_id,
            "category": db_expense.category,
            "functional_category": db_expense.functional_category,
            "amount": float(db_expense.amount_l1),
            "expense_date": (db_expense.expense_date_l1.isoformat()
                             if db_expense.expense_date_l1 else None),
            "has_invoice": linkage_has_invoice(
                db, account_id, EntityType.EXPENSE.value, db_expense.id),
            "payment_method": db_expense.payment_method,
            "payment_status": db_expense.payment_status,
            "description": db_expense.description,
            "image_url": db_expense.image_url or "",
            "request_id": db_expense.request_id,
            "created_at": (db_expense.created_at.isoformat()
                           if db_expense.created_at else None),
        },
        changes=changes, success=True).to_dict()

def _already_applied_expense(db, account_id, expense):
    """同账本内同 request_id 已建单时返回该费用行，否则 None。

    幂等判定的唯一实现：派发器的重放钩子与 handler 都调这里，不各写一份查询。
    """
    if expense is None:
        return None
    request_id = (expense.request_id or "").strip() or None
    if not request_id:
        return None
    existing = db.query(Expense).filter(
        Expense.account_id == account_id,
        Expense.request_id == request_id,
    ).first()
    if existing is None:
        return None

    before_day = existing.expense_date_l1.date() if existing.expense_date_l1 else None
    private_changed = False
    if existing.payment_method == "private_advance":
        from services.personal_advance_link import LINKED_EXPENSE_TYPE
        links = db.query(PersonalAdvance).filter_by(account_id=account_id,
            settled_entity_type=LINKED_EXPENSE_TYPE, settled_entity_id=existing.id).all()
        if len(links) != 1 or links[0].advance_date_l1 is None or links[0].amount_l2 != existing.amount_l1:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                data={"details": "原费用真实垫付人、日期或关联金额未唯一核实，禁止按同键盲目回执"})
        linked = links[0]
        private_changed = (linked.advancer_name != (expense.advancer_name or "").strip()
                           or linked.advance_date_l1.date() != expense.advance_date)
    if (private_changed or existing.amount_l1 != expense.amount
            or before_day != expense.expense_date
            or existing.category != expense.category
            or existing.functional_category != expense.functional_category
            or existing.payment_method != expense.payment_method
            or (existing.description or "") != expense.description
            or (existing.image_url or "") != (expense.image_url or "")):
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"expense_id": existing.id, "amount": float(existing.amount_l1),
                  "details": f"费用单 #{existing.id} 已登记 {existing.amount_l1:.2f} 元，"
                             "与本次提交不同。本次未新增、未修改。"},
            ai_instruction=(
                "STOP_RETRYING. 用 list_expenses 核对本账本原费用、原日期、类别、金额和应付状态。"
                "改口不是第二笔，不要换号重记，也不要说已更新。"
            ),
        )
    return existing


@dataclass
class CreateExpense(Command):
    expense: Optional[ExpenseCreate] = None
    # 同一请求键只允许原事实完全相同的真实重放；HTTP/MCP均无宽松入口。

    # 业务日期在子对象上，不为此改 dataclass 结构；点号路径由派发闸门解析
    business_date_field = "expense.expense_date"

    contract = CommandContract(
        impact=EXPENSE_IMPACT,
        validation_waiver=(
            "费用入参校验的唯一实现在 services.expense_entry.validate_expense_entry"
            "（HTTP 与 MCP 共用），handler 内调用一次；同一份判定再挂到声明单上会"
            "重复查库。迁移方向：把 validate_expense_entry 提成具名步骤。"),
        idempotency=IdempotencyDecl(
            key="expense.request_id",
            source="费用输入契约的 request_id：同账本同号同事实只回原单，改事实冲突且不修改原单"),
        audit_waiver=(
            "本批只立契约与幂等，不改 95 处日志文案；handler 内的 log_op 保留原样，"
            "审计迁移随个人流水一族先行落地。"),
    )

    def assert_not_duplicate(self, db: Any) -> None:
        """窗口内同内容的费用视为重复可疑，抛 409 让人确认。

        handler 与预演共用这一份判定：预演不先拦，用户会以为能记，
        正式执行才撞 409。确认出口只认精确 expense_id（confirm_duplicate_expense_id），
        防止客户端用任意值绕过窗口。
        """
        expense = self.expense
        recent = db.query(Expense).filter(
            Expense.account_id == self.account_id,
            Expense.is_reversed == False,  # noqa: E712 - 与列默认值比较，语义是「未冲红」
            Expense.category == expense.category,
            Expense.functional_category == expense.functional_category,
            Expense.amount_l1 == expense.amount,
            Expense.expense_date_l1 == datetime.combine(expense.expense_date, time.min),
            Expense.payment_method == expense.payment_method,
            Expense.description == expense.description,
            Expense.created_at >= datetime.now() - timedelta(
                seconds=EXPENSE_DUPLICATE_WINDOW_SECONDS),
        ).order_by(Expense.id.desc()).first()
        confirmed = (recent is not None
                     and expense.confirm_duplicate_expense_id == recent.id)
        if recent is not None and not confirmed:
            raise BusinessError(
                code=ErrorCode.EXPENSE_DUPLICATE_SUSPECTED,
                data={
                    "expense_id": recent.id,
                    "window_seconds": EXPENSE_DUPLICATE_WINDOW_SECONDS,
                    "category": expense.category,
                    "amount": f"{expense.amount:.2f}",
                    "confirm_field": "confirm_duplicate_expense_id",
                    "confirm_value": recent.id,
                },
            )

    def replay_if_already_applied(self, db: Any) -> Any:
        """同账本内同 request_id 已建单时返回首次结果（幂等重放）。

        派发器在月结闸门之前调用：重试一笔已成功的费用，即使该期间后来月结，
        也应拿到首次结果而不是 PERIOD_CLOSED。handler 内保留同一段判定，
        使直接实例化 Handler 的调用路径（不经过 dispatch）行为不变。
        """
        existing = _already_applied_expense(
            db, self.account_id, self.expense)
        if existing is None:
            return None
        linked = get_linked_expense_advance(db, self.account_id, existing.id)
        return _expense_result(db, self.account_id, existing, linked, replayed=True)


def expense_journal_source(expense, expense_id=None):
    """Same input fields/settlement mapping for impact planning and actual journal posting."""
    expense_code = (EXPENSE_ACCOUNT_CODE_MAP.get(expense.category)
                    or EXPENSE_ACCOUNT_CODE_MAP.get(expense.functional_category)
                    or ADMINISTRATIVE_EXPENSES)
    credit_code = (OTHER_PAYABLES if expense.payment_method == "private_advance"
                   else PAYROLL_PAYABLE if expense.category == "工资" else ACCOUNTS_PAYABLE)
    payable_key = credit_code == ACCOUNTS_PAYABLE
    return {"amount": expense.amount, "date": expense.expense_date,
            "expense_account_code": expense_code, "credit_account_code": credit_code,
            "bank_account_id": None, "partner_id": expense_id if payable_key else None,
            "partner_type": EntityType.EXPENSE.value if payable_key else None,
            "source_model": EntityType.EXPENSE.value, "source_id": expense_id}


@register(CreateExpense)
class CreateExpenseHandler(CommandHandler):
    @writes(Expense.amount_l1)
    @writes(Expense.expense_date_l1)
    def handle(self, cmd: CreateExpense, db: Any) -> Any:
        account_id = cmd.account_id
        expense = cmd.expense

        # ── 幂等键：同账本内同 request_id 只建一单，重试返回首次结果 ──
        # 派发器在月结闸门之前已调过 cmd.replay_if_already_applied；这里再判一次，
        # 使直接实例化 Handler 的路径（不经过 dispatch）行为不变。
        # 重放必须先于入参校验与月结校验：重试一笔已成功的写入，不该因为期间
        # 后来月结、或同一份入参在业务上已被接受过而被拒。返回写成
        # _expense_result 直接调用，让响应字段护栏能顺着同模块 helper 解析出形状。
        request_id = (expense.request_id or "").strip() or None
        existing = _already_applied_expense(
            db, account_id, expense)
        if existing is not None:
            linked = get_linked_expense_advance(db, account_id, existing.id)
            return _expense_result(db, account_id, existing, linked, replayed=True)

        # 校验只有一份（services.expense_entry）：HTTP 与 MCP 都在写库前经过这里
        validate_expense_entry(db, account_id, expense)

        private_advance = expense.payment_method == "private_advance"

        # ── 同内容短时间重复（无幂等键或换了键）：409 让人确认，不静默建单 ──
        cmd.assert_not_duplicate(db)

        db_expense = Expense(
            account_id=account_id,
            category=expense.category,
            functional_category=expense.functional_category,
            amount_l1=expense.amount,
            expense_date_l1=expense.expense_date,
            payment_method=expense.payment_method,
            payment_status=resolve_payment_status(expense),
            description=expense.description,
            image_url=expense.image_url or "",
            request_id=request_id,
        )
        db.add(db_expense)
        db.flush()

        journal_source = expense_journal_source(expense, db_expense.id)
        post_journal(db, account_id, EntityType.EXPENSE.value, journal_source)
        expense_code = journal_source["expense_account_code"]

        linked_advance = None
        if private_advance:
            linked_advance = create_linked_expense_advance(db, account_id, db_expense, expense.advancer_name, expense_code)

        log_op(db, account_id, "create", EntityType.EXPENSE.value, db_expense.id,
             f"创建费用:{db_expense.category} {db_expense.amount_l1}", operator=cmd.operator)

        db.refresh(db_expense)
        return _expense_result(db, account_id, db_expense, linked_advance)


@dataclass
class UpdateExpense(Command):
    expense_id: Optional[int] = None
    expense_update: Optional[ExpenseUpdate] = None

    # 更新也可能改到已月结期间；expense_date 是 Optional[str]，闸门取值后
    # 交给 is_period_closed 内的 _as_date 解析，为 None 时不拦
    business_date_field = "expense_update.expense_date"
    contract = CommandContract(
        impact=READONLY_MUTATION_IMPACT,
        validation=(ValidationCheck("immutable_posted_expense", lambda cmd, db: _reject_expense_update(cmd, db)),),
        audit=lambda cmd, db, result: (),
    )


@register(UpdateExpense)
class UpdateExpenseHandler(CommandHandler):
    def handle(self, cmd: UpdateExpense, db: Any) -> Any:
        return _reject_expense_update(cmd, db)


def _reject_expense_update(cmd, db):
    account_id = cmd.account_id
    expense_id = cmd.expense_id
    expense_update = cmd.expense_update

    expense = db.query(Expense).filter(
        Expense.id == expense_id,
        Expense.account_id == account_id,
    ).first()
    if not expense:
        raise BusinessError(code=ErrorCode.EXPENSE_NOT_FOUND, data={"expense_id": expense_id})

    if expense.payment_status in (PaymentStatus.PAID, PaymentStatus.PARTIAL):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "已付款费用禁止修改；部分付款费用同样禁止修改，录错请冲红后重新登记",
                  "payment_status": expense.payment_status},
            ai_instruction="STOP_RETRYING. 该费用已有付款凭证，录错请按实际收付款情况冲红后重新登记。",
        )

    update_data = expense_update.model_dump(exclude_unset=True)

    # 进凭证的字段在契约层（services.expense_entry.build_expense_update）已拒绝，
    # 这里再守一道：命令层可能被其他入口直接 dispatch，不能只靠入口自觉。
    _reject_accounting_field_update(update_data)

    raise BusinessError(
        code=ErrorCode.READONLY_DATA,
        data={"details": "已入账费用只读，录错请冲红后重新登记。"},
        ai_instruction="STOP_RETRYING. 请保留原费用单，按冲红流程更正。",
    )


def _reject_accounting_field_update(update_data: dict) -> None:
    """进凭证的字段不许原地改：凭证不可变，改台账不改凭证会造成账账不符。

    金额、类别、功能分类、业务日期都进了总账凭证。凭证表禁止 UPDATE（不可变触发器），
    所以这些字段只能「冲红原单 + 按新值重记」。允许原地改的话，台账变了而凭证没变，
    试算平衡和利润表会长期与台账差一笔，且接口还返回成功。
    """
    guarded = {
        "amount": "金额",
        "category": "费用类别",
        "functional_category": "费用功能分类",
        "expense_date": "业务日期",
    }
    changed = [label for field, label in guarded.items()
               if field in update_data and update_data[field] is not None]
    if changed:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"这些字段已进总账凭证，不能直接修改：{'、'.join(changed)}",
                  "fields": [field for field in guarded if field in update_data]},
            ai_instruction=(
                "STOP_RETRYING. 凭证不可变，改金额/类别/日期必须走「冲红原费用 + 按正确值重新登记」，"
                "否则台账与总账会不一致。先向用户复述原单并确认冲红。"),
        )


def _expense_business_date(cmd, db):
    """费用红冲的实际入账日期：冲红凭证记回原费用日期所在月。

    费用不存在或已冲红时不取日期（闸门放行，由 Handler 报各自的明确错误，不写账）。
    """
    expense = db.query(Expense).filter(
        Expense.id == cmd.expense_id,
        Expense.account_id == cmd.account_id,
    ).first()
    if expense is None or getattr(expense, "is_reversed", False):
        return None
    return cmd.reversal_date or expense.expense_date_l1


@dataclass
class ReverseExpense(Command):
    reversal_date: Optional[date] = None  # internal red-invoice child only
    business_date_field = _expense_business_date
    period_closed_action = "红冲费用"
    cash_handling: Optional[str] = None
    expense_id: Optional[int] = None
    contract = CommandContract(
        impact=EXPENSE_REVERSE_IMPACT,
        validation=(ValidationCheck("original_expense", lambda cmd, db: validate_expense_reverse(cmd,db)),),
        audit=lambda cmd, db, result: (),  # All actual child source operations own their genuine audits.
    )


def validate_expense_reverse(cmd, db):
    account_id = cmd.account_id
    expense_id = cmd.expense_id

    expense = db.query(Expense).filter(
        Expense.id == expense_id,
        Expense.account_id == account_id,
    ).first()
    if not expense:
        raise BusinessError(code=ErrorCode.EXPENSE_NOT_FOUND, data={"expense_id": expense_id})

    if getattr(expense, "is_reversed", False):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"费用 #{expense_id} 已被冲红，不可重复操作"},
            ai_instruction="STOP_RETRYING. 该费用已冲红。",
        )

    from services.expense_payment_allocations import allocated_amount
    if allocated_amount(db, account_id, expense_id) > 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"费用 #{expense_id} 已通过分摊付款结清或部分结清，请先冲红对应付款再冲红费用",
                  "expense_id": expense_id},
            ai_instruction="STOP_RETRYING. 该费用的 2202 已被分摊付款核销，先冲红付款再冲费用。",
        )

    advance = get_linked_expense_advance(db, account_id, expense_id)
    if advance:
        import models
        # 归属真相源是分配明细（#305）：有活跃分配行即视为有未冲红偿还
        active_repayments = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
            models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
            models.PersonalAdvanceRepaymentAllocation.advance_id == advance.id,
            models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
        ).count()
        if active_repayments:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "该费用关联的垫付明细存在未冲红偿还，请先冲红偿还记录"},
                ai_instruction=f"STOP_RETRYING. 请先冲红垫付明细 #{advance.id} 的全部偿还记录。")

    return expense, advance


@register(ReverseExpense)
class ReverseExpenseHandler(CommandHandler):
    def handle(self, cmd: ReverseExpense, db: Any) -> Any:
        from commands.base import dispatch
        expense, _ = validate_expense_reverse(cmd, db)
        reversed_ids = []
        if cmd.cash_handling is not None:
            from services.order_cancel_guard import reverse_expense_payments
            reversed_ids = reverse_expense_payments(db, cmd.account_id, expense, cmd.cash_handling, operator=cmd.operator)
        return dispatch(ReverseExpenseSource(account_id=cmd.account_id,operator=cmd.operator,
            expense_id=cmd.expense_id,cash_handling=cmd.cash_handling,reversal_date=cmd.reversal_date,reversed_ids=tuple(reversed_ids)),db)


@dataclass
class ReverseExpenseSource(Command):
    """Internal child after all exact cash reversal children; original expense only."""
    reversal_date: Optional[date] = None
    business_date_field = _expense_business_date
    expense_id: Optional[int] = None
    cash_handling: Optional[str] = None
    reversed_ids: tuple = ()
    contract = CommandContract(
        impact=EXPENSE_REVERSE_SOURCE_IMPACT,
        validation=(ValidationCheck("original_expense", validate_expense_reverse),),
        audit=lambda cmd, db, result: (AuditRecord(operation="reverse",entity_type=EntityType.EXPENSE.value,
            entity_id=cmd.expense_id,detail=result["summary"]),),
    )


@register(ReverseExpenseSource)
class ReverseExpenseSourceHandler(CommandHandler):
    def handle(self, cmd: ReverseExpenseSource, db: Any) -> Any:
        from commands.base import dispatch
        from commands.personal_advance_commands import CloseLinkedAdvance
        from domain.pre_commit_scope import IMPACT_FRAME_KEY
        frame=db.info.get(IMPACT_FRAME_KEY)
        if frame is None or frame.parent is None or frame.plan.command_name!="ReverseExpenseSource":
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"禁止绕费用父流程直接冲红原源"})
        account_id,expense_id=cmd.account_id,cmd.expense_id
        expense,advance=validate_expense_reverse(cmd,db)
        reversed_ids=list(cmd.reversed_ids)
        reversal = reverse_journal(db, account_id, EntityType.EXPENSE.value, expense_id, reversal_date=cmd.reversal_date)
        if reversal is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"费用 #{expense_id} 没有可冲红的原凭证，操作已取消"})
        if advance and not advance.is_reversed:
            dispatch(CloseLinkedAdvance(account_id=account_id,operator=cmd.operator,
                advance_id=advance.id,source_kind="expense_direct",source_id=expense_id,effective_date=cmd.reversal_date),db)
        expense.is_reversed = True
        expense.reversed_at = datetime.now()

        pending_payments = active_payments_for_expense(db, account_id, expense_id)
        data = {"expense_id": expense_id, "is_reversed": True, "reversal_voucher_id": reversal.id}
        summary = f"费用 #{expense_id} 已红冲"
        ai_hint = "费用凭证已冲红，原费用记录保留（审计可追溯）。"
        if cmd.cash_handling is not None:
            if pending_payments:
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                    data={"details": "仍有关联付款未冲销，费用与付款均未删除"})
            data["reversed_payment_ids"] = reversed_ids
            if reversed_ids:
                summary += f"，一并冲销 {len(reversed_ids)} 笔付款"
        if pending_payments:
            pending_total = sum(
                (to_decimal(item["amount"]) for item in pending_payments), Decimal("0.00")
            ).quantize(Q2, rounding=ROUND_HALF_UP)
            pending_summary = "、".join(
                f"付款 #{item['id']}（{item['date']}，{item['amount']} 元，"
                f"处理入口：{item['ui_entry']}，或助手 {item['mcp_tool']}）"
                for item in pending_payments
            )
            data.update({
                "pending_payments": pending_payments,
                "pending_funds": f"{pending_total:.2f}",
                "pending_summary": pending_summary,
                "pending_handling": (
                    "已付款项仍有效，账上形成应付账款借方余额（性质待核）；"
                    "若为录错，请在资金流水页冲红对应付款（reverse_payment）；"
                    "若已实际退款，请按实际退款事实登记。"
                ),
            })
            summary = (f"费用 #{expense_id} 已红冲；已付款 {pending_total:.2f} 元仍需处理"
                       f"（{pending_summary}）")
            ai_hint = (
                "费用凭证已冲红，原费用记录保留（审计可追溯）。"
                f"该费用此前已付款 {pending_total:.2f} 元，对应{pending_summary}仍有效，"
                "账上形成应付账款借方余额（性质待核）；"
                "若为录错，请调用 reverse_payment 冲红对应付款；"
                "若已实际退款，请按实际退款事实登记，不要静默保留。"
            )

        return OperationResult(
            operation=OperationType.UPDATE,
            entity_type=EntityType.EXPENSE,
            entity_id=expense_id,
            summary=summary,
            ai_hint=ai_hint,
            data=data,changes={}, success=True).to_dict()


@dataclass
class DeleteExpense(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    expense_id: Optional[int] = None
    contract = CommandContract(
        impact=READONLY_MUTATION_IMPACT,
        validation=(ValidationCheck("preserve_posted_expense", lambda cmd, db: _reject_expense_delete(cmd, db)),),
        audit=lambda cmd, db, result: (),
    )


@register(DeleteExpense)
class DeleteExpenseHandler(CommandHandler):
    def handle(self, cmd: DeleteExpense, db: Any) -> Any:
        return _reject_expense_delete(cmd, db)


def _reject_expense_delete(cmd, db):
    account_id = cmd.account_id
    expense_id = cmd.expense_id

    expense = db.query(Expense).filter(
        Expense.id == expense_id,
        Expense.account_id == account_id,
    ).first()
    if not expense:
        raise BusinessError(code=ErrorCode.EXPENSE_NOT_FOUND, data={"expense_id": expense_id})

    raise BusinessError(
        code=ErrorCode.READONLY_DATA,
        data={"details": "费用单和冲红历史不能物理删除。录错请冲红后重新登记。"},
        ai_instruction="STOP_RETRYING. 保留费用记录与附件。",
    )


# ═══════════════════════════════════════════════════════════
# Payment Commands
# ═══════════════════════════════════════════════════════════

AI_PAYMENT_FUNDING_CHECK = (
    "前次结果不明或改口时，先在当前账本查原付款、核销对象、冲红状态与对应银行流水，"
    "核对真实付款凭据；不要按同额猜测、自动重试或换键重录。"
)


def _audit_create_payment(cmd, db, result):
    payment = db.get(Payment, result["entity_id"])
    linked = get_linked_advance(db, cmd.account_id, payment.id)
    note = f"创建付款: {cmd.data.payment_type} {cmd.data.amount}"
    if linked:
        note += f"（垫付人 {linked.advancer_name}，垫付明细 {linked.advance_no}）"
    return (AuditRecord("create", EntityType.PAYMENT.value, payment.id, note),)


@dataclass
class CreatePayment(Command):
    data: Optional[PaymentCreate] = None
    # 仅 create_payment MCP 设置；不是 HTTP 入参，也不改变已存在的键规则。
    verify_ai_funding: bool = False
    # AI 收到跨北京日的显式时区时，保留原解析用于历史键只读比对。
    legacy_payment_date: Optional[date] = None

    business_date_field = "data.payment_date"

    contract = CommandContract(
        validation=(ValidationCheck("付款原始资金、核销对象、日期与税/工资/分摊事实", lambda cmd, db:
            prepare_payment(db, cmd.account_id, cmd.data, verify_ai_funding=cmd.operator == "ai" and cmd.verify_ai_funding)),),
        idempotency=IdempotencyDecl(
            key=lambda cmd, db: _payment_idempotency_key(cmd.data),
            source="显式 idempotency_key（或别名 client_request_id_l1）优先；未给时按"
                   "付款类型、核销对象、业务日期、金额、代扣税、付款方式、垫付人、"
                   "银行账户、税种属期与费用分摊派生内容指纹"),
        audit=_audit_create_payment, impact=PAYMENT_IMPACT,
    )

    def replay_if_already_applied(self, db: Any) -> Any:
        """幂等重放早于月结闸门：同键重试返回首次付款（键家族/冲红判定由模块统一）。"""
        if self.data is None:
            return None
        verify_funding = self.operator == "ai" and self.verify_ai_funding
        existing_payment, effective_key = _resolve_payment_idempotency(db, self.account_id, self.data)
        if verify_funding and self.legacy_payment_date is not None:
            return _replay_payment_across_local_date(
                db, self.account_id, self.data, self.legacy_payment_date, existing_payment, effective_key)
        if existing_payment is not None:
            return _duplicate_payment_result(
                db, self.account_id, existing_payment, self.data, verify_ai_funding=verify_funding,
            )
        return None


# 缴款税种标签唯一出处 enums.PAYMENT_TAX_TYPE_LABELS（经 /api/enums 下发 payment_tax_type）
TAX_TYPE_LABELS = PAYMENT_TAX_TYPE_LABELS


def _money(value: Any) -> Decimal:
    return to_decimal(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _business_date(value: Any):
    return value.date() if hasattr(value, "date") else value


def _fingerprint(prefix: str, fields) -> str:
    return idempotency.fingerprint(prefix, fields)


def _explicit_idempotency_key(data: Any) -> Optional[str]:
    return idempotency.explicit_key(data)


def _allocation_key(data: PaymentCreate) -> list:
    return sorted(
        (item.expense_id, str(_money(item.amount)))
        for item in (data.expense_allocations or [])
    )


def _payment_idempotency_key(data: PaymentCreate) -> str:
    explicit = _explicit_idempotency_key(data)
    if explicit:
        return explicit
    fields = (
        data.payment_type,
        data.related_entity_type,
        data.related_entity_id,
        _business_date(data.payment_date).isoformat(),
        _money(data.amount),
        _money(data.withholding_tax_amount),
        data.payment_method,
        (data.advancer_name or "").strip(),
        data.bank_account_id or "",
        data.tax_type or "",
        data.tax_period or "",
    )
    # 只在确实带分摊时追加：无分摊请求保持原自动键，旧付款重试不会算成新键。
    if data.expense_allocations:
        fields += (tuple(_allocation_key(data)),)
    return _fingerprint(EntityType.PAYMENT.value, fields)


def _receipt_idempotency_key(data: ReceiptCreate) -> str:
    explicit = (data.idempotency_key or "").strip()
    if explicit:
        return f"key:{explicit}"
    return _fingerprint(EntityType.RECEIPT.value, (
        data.receipt_type,
        data.related_entity_type,
        data.related_entity_id,
        _business_date(data.receipt_date).isoformat(),
        _money(data.amount),
        data.receipt_method,
        data.bank_account_id or "",
    ))


def _payment_payload_matches(db: Any, account_id: int, payment: Payment, data: PaymentCreate) -> bool:
    expected_tax_type = data.tax_type if data.payment_type == "tax" else None
    expected_tax_period = data.tax_period if data.payment_type == "tax" else None
    fields_match = (
        payment.payment_type == data.payment_type
        and payment.settled_entity_type == data.related_entity_type
        and payment.settled_entity_id == data.related_entity_id
        and _money(payment.amount_l1) == _money(data.amount)
        and _business_date(payment.payment_date_l1) == _business_date(data.payment_date)
        and payment.payment_method == data.payment_method
        and _money(payment.withholding_tax_amount_l1) == _money(data.withholding_tax_amount)
        and (payment.tax_type or None) == expected_tax_type
        and (payment.tax_period or None) == expected_tax_period
    )
    if not fields_match:
        return False
    stored_allocations = sorted(
        (row.expense_id, str(_money(row.amount_l1)))
        for row in allocation_rows(db, account_id, payment.id)
    )
    if stored_allocations != _allocation_key(data):
        return False
    linked = get_linked_advance(db, account_id, payment.id)
    expected_name = (data.advancer_name or "").strip() or None
    if data.payment_method == "private_advance":
        return linked is not None and linked.advancer_name == expected_name
    return linked is None


def _receipt_payload_matches(receipt: Receipt, data: ReceiptCreate) -> bool:
    return (
        receipt.receipt_type == data.receipt_type
        and receipt.settled_entity_type == data.related_entity_type
        and receipt.settled_entity_id == data.related_entity_id
        and _money(receipt.amount_l1) == _money(data.amount)
        and _business_date(receipt.receipt_date_l1) == _business_date(data.receipt_date)
        and receipt.receipt_method == data.receipt_method
    )


def _resolve_payment_idempotency(db: Any, account_id: int, data: PaymentCreate):
    """键家族/加代/冲红感知解析在 idempotency 模块；这里只声明付款的键与冲红谓词。"""
    return idempotency.resolve_key_family(
        db, Payment, account_id, _payment_idempotency_key(data),
        is_reversed=lambda row: payment_is_reversed(db, row))


_FUND_RECEIPT_DIALOG_KEY_PREFIX = "key:fund-transactions.receipt-intent.v1:"


def _resolve_receipt_idempotency(db: Any, account_id: int, data: ReceiptCreate):
    key = _receipt_idempotency_key(data)
    if key.startswith(_FUND_RECEIPT_DIALOG_KEY_PREFIX):
        # A dialog key identifies one particular receipt, even after the receipt is reversed.
        # Older key families keep their re-registration contract; the browser gives new facts a new key.
        existing = idempotency.find_by_key(db, Receipt, account_id, key)
        if existing is not None and receipt_is_reversed(db, existing):
            _assert_receipt_replay_bank(existing, data)
            raise BusinessError(
                code=ErrorCode.DUPLICATE_ENTRY,
                data={"field": "idempotency_key", "status": "reversed", "receipt_id": existing.id,
                      "details": f"原收款 #{existing.id} 已冲红，本次核对没有新增收款。"},
                ai_instruction="STOP_RETRYING. 原收款已冲红。核对原流水，不要用原登记重新记账。",
            )
        return existing, key
    return idempotency.resolve_key_family(
        db, Receipt, account_id, key,
        is_reversed=lambda row: receipt_is_reversed(db, row))


def _duplicate_payment_result(db: Any, account_id: int, payment: Payment, data: PaymentCreate, *,
                              verify_ai_funding: bool = False):
    matches = _payment_payload_matches(db, account_id, payment, data)
    changed_bank = data.bank_account_id is not None and data.bank_account_id != payment.bank_account_id
    if changed_bank or (verify_ai_funding and not matches):
        field = "bank_account_id" if changed_bank else "idempotency_key"
        details = "付款账户与原付款不同" if changed_bank else "本次事实与原付款不同"
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"field": field, "payment_id": payment.id, "original_bank_account_id": payment.bank_account_id,
                  "details": f"{details}（原付款 #{payment.id}）；本次未新增或改动付款。"},
            ai_instruction="STOP_RETRYING. 同一笔付款的更正不是另一笔新付款。" + AI_PAYMENT_FUNDING_CHECK,
        )
    if not matches:
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": f"付款唯一标识已被另一笔付款使用（原付款 #{payment.id}）；如为新付款请生成新的唯一标识",
                  "payment_id": payment.id},
            ai_instruction="STOP_RETRYING. 幂等键只能重放同一笔付款；新付款必须使用新的唯一标识。",
        )
    linked = get_linked_advance(db, account_id, payment.id)
    payment_out = PaymentOut.model_validate(payment).model_dump()
    payment_out["expense_allocations"] = [
        {"expense_id": row.expense_id, "amount": row.amount_l1}
        for row in allocation_rows(db, account_id, payment.id)
    ]
    changes = {"idempotent_replay": True, "payment_id": payment.id}
    if linked:
        payment_out["personal_advance_id"] = linked.id
        payment_out["advancer_name"] = linked.advancer_name
        changes.update({"advance_id": linked.id, "advance_no": linked.advance_no})
    result = OperationResult(
        operation=OperationType.CREATE,
        entity_type=EntityType.PAYMENT,
        entity_id=payment.id,
        summary=f"付款重复提交，已返回原付款记录 #{payment.id}",
        ai_hint="检测到同一幂等键的重复提交，未新增付款、凭证或垫付明细。",
        data=payment_out,
        changes=changes,success=True).to_dict()
    result["_idempotent"] = True
    return result


def _replay_payment_across_local_date(db, account_id, data, raw_date, current_record, current_key):
    """北京时间跨日时，同时核对转换前后的键；不生成旧键的新世代。"""
    historical_data = data.model_copy(update={"payment_date": raw_date})
    historical, historical_key = _resolve_payment_idempotency(db, account_id, historical_data)
    if historical is not None and current_record is not None and current_record.id != historical.id:
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"field": "payment_date", "payment_ids": [historical.id, current_record.id],
                  "details": "原日期和北京时间各有不同付款记录，本次未新增；请按凭据确认原付款。"},
            ai_instruction="STOP_RETRYING. 日期改写不能选择另一张付款。" + AI_PAYMENT_FUNDING_CHECK,
        )
    if historical is not None and (
        current_record is None or _business_date(historical.payment_date_l1) == _business_date(raw_date)
    ):
        result = _duplicate_payment_result(
            db, account_id, historical, historical_data, verify_ai_funding=True)
        result["_legacy_date_replay"] = True
        return result
    if current_record is not None:
        return _duplicate_payment_result(db, account_id, current_record, data, verify_ai_funding=True)
    if (historical_key != _payment_idempotency_key(historical_data)
            or current_key != _payment_idempotency_key(data)):
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"field": "payment_date", "status": "historical_payment_reversed",
                  "details": "相关日期对应的历史付款已冲红，本次未新增付款；请核对原单和流水。"},
            ai_instruction="STOP_RETRYING. 不用换日期或换键来自动重录已冲红付款。" + AI_PAYMENT_FUNDING_CHECK,
        )
    return None


def _assert_receipt_replay_bank(receipt: Receipt, data: ReceiptCreate) -> None:
    # An old request may have omitted the account. An explicit change is never a replay.
    if data.bank_account_id is not None and data.bank_account_id != receipt.bank_account_id:
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={
                "field": "bank_account_id",
                "receipt_id": receipt.id,
                "original_bank_account_id": receipt.bank_account_id,
                "details": f"本次指定的到账账户与原收款 #{receipt.id} 不同；未新增或改动记录。",
            },
            ai_instruction="STOP_RETRYING. 请核对原收款与到账凭据，不要换键重录同一笔。",
        )


def _duplicate_receipt_result(receipt: Receipt, data: ReceiptCreate):
    _assert_receipt_replay_bank(receipt, data)
    if not _receipt_payload_matches(receipt, data):
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": f"幂等键已用于另一笔收款 #{receipt.id}，请使用新的幂等键"},
        )
    result = OperationResult(
        operation=OperationType.CREATE,
        entity_type=EntityType.RECEIPT,
        entity_id=receipt.id,
        summary=f"重复提交已识别，返回原收款 #{receipt.id}",
        ai_hint="该收款已存在，未重复创建收款、凭证或银行流水。",
        data=ReceiptOut.model_validate(receipt).model_dump(),changes={}, success=True).to_dict()
    result["_idempotent"] = True
    return result


# 附加税缴款的借方拆行按三项附加的申报数等额拆出
@reads(SurchargeDeclaration.urban_construction_tax_l1)
@reads(SurchargeDeclaration.education_surcharge_l1)
@reads(SurchargeDeclaration.local_education_surcharge_l1)
def _resolve_tax_payment(db: Any, account_id: int, data: PaymentCreate) -> tuple[int, list]:
    """同一次读回实际申报版本ID及派生借方行，不按属期重新猜来源。"""
    from crud.finance.tax_declarations import declared_amount_for, tax_paid_amount

    tax_type = data.tax_type
    tax_period = data.tax_period
    label = TAX_TYPE_LABELS.get(tax_type, tax_type)

    if tax_type == "iit":
        raise BusinessError(
            code=ErrorCode.TAX_PAYMENT_UNSUPPORTED,
            data={"tax_type_label": label},
        )
    if tax_type == "income_tax" and (
            not tax_period or ("-Q" not in tax_period and not tax_period.isdigit())):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "企业所得税缴款属期必须是季度 YYYY-Qn 或年度 YYYY，与所得税申报快照一致"},
        )

    snapshot_id, declared = declared_amount_for(db, account_id, tax_type, tax_period)
    if snapshot_id is None:
        raise BusinessError(
            code=ErrorCode.TAX_NOT_DECLARED,
            data={"period": tax_period, "tax_type_label": label},
        )

    paid = tax_paid_amount(db, account_id, tax_type, tax_period)
    if paid > 0:
        raise BusinessError(
            code=ErrorCode.DUPLICATE_TAX_PAYMENT,
            data={"period": tax_period, "tax_type_label": label, "paid": paid},
        )
    amount = to_decimal(data.amount).quantize(Q2, rounding=ROUND_HALF_UP)

    from services.tax_payment_lines import derive_tax_debit_lines

    # 所得税按实缴入账（#298）：实缴是既成事实，不与快照剩余比对——
    # 少缴留申报侧（差异块展示差额），多缴落 222105 借方由借方余额视角标
    # 性质待核；申报快照数值原样保留，不冲平、不改历史数。
    if tax_type == "income_tax":
        return snapshot_id, derive_tax_debit_lines("income_tax", amount)

    declared = declared.quantize(Q2, rounding=ROUND_HALF_UP)
    paid_net = max(paid, Decimal("0"))
    remaining = (declared - paid_net).quantize(Q2, rounding=ROUND_HALF_UP)
    if remaining <= 0:
        raise BusinessError(
            code=ErrorCode.TAX_PAYMENT_ZERO,
            data={"period": tax_period, "tax_type_label": label},
        )
    if amount != remaining:
        raise BusinessError(
            code=ErrorCode.TAX_PAYMENT_AMOUNT_MISMATCH,
            data={"remaining": remaining, "amount": amount},
        )

    if tax_type == "vat":
        from policy.entity_profile import load_profile
        vat = db.query(VATDeclaration).filter(active_version(VATDeclaration),
            VATDeclaration.account_id == account_id,
            VATDeclaration.period == tax_period,
        ).first()
        vat_type = vat.taxpayer_type if vat else load_profile(db, account_id).vat_type
        if vat_type == "general":
            from finance_integration import get_existing_ledger_id
            ledger_id = get_existing_ledger_id(db, account_id)
            transfer = db.query(AccountMove).filter(
                AccountMove.ledger_id == ledger_id,
                AccountMove.source_type == EntityType.VAT_TRANSFER_OUT.value,
                AccountMove.source_id == period_hash(tax_period, "vat_xfer"),
                AccountMove.is_reversal == False,
            ).first()
            if not transfer:
                raise BusinessError(
                    code=ErrorCode.VAT_TRANSFER_OUT_MISSING,
                    data={"period": tax_period},
                )
        return snapshot_id, derive_tax_debit_lines("vat", remaining, vat_type=vat_type)

    if tax_type == "surcharge":
        row = db.query(SurchargeDeclaration).filter(active_version(SurchargeDeclaration),
            SurchargeDeclaration.account_id == account_id,
            SurchargeDeclaration.period == tax_period,
        ).one()
        components = [
            (CITY_CONSTRUCTION_TAX_PAYABLE, row.urban_construction_tax_l1),
            (EDUCATION_SURCHARGE_PAYABLE, row.education_surcharge_l1),
            (LOCAL_EDUCATION_SURCHARGE_PAYABLE, row.local_education_surcharge_l1),
        ]
        debit_lines = derive_tax_debit_lines(
            "surcharge", declared, surcharge_components=components)
        if sum((line["amount"] for line in debit_lines), Decimal("0")) != declared:
            raise BusinessError(
                code=ErrorCode.TAX_DECLARATION_SPLIT_MISMATCH,
                data={"declared": declared},
            )
        return snapshot_id, debit_lines

    raise BusinessError(
        code=ErrorCode.TAX_PAYMENT_UNSUPPORTED,
        data={"tax_type_label": label},
    )


def _expense_allocation_plan(db: Any, account_id: int, data: PaymentCreate):
    """校验费用分摊，返回按费用ID排序的 [(费用, 金额)]；未提供分摊返回 None。

    一张真实付款可覆盖多张费用单（如季度房租一次个人垫付），但必须：
    只用于费用付款、主费用在分摊内、费用同账本未冲红、合计等于付款金额、
    无重复费用、每张费用走原来的剩余应付校验。
    """
    items = data.expense_allocations
    if not items:
        return None
    if data.payment_type != EntityType.EXPENSE.value or data.related_entity_type != EntityType.EXPENSE.value:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "expense_allocations 只用于费用付款（payment_type=expense 且关联费用单）"},
            ai_instruction="STOP_RETRYING. 采购/工资/缴税付款不能分摊到费用单。",
        )
    ids = [item.expense_id for item in items]
    if len(ids) != len(set(ids)):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "分摊明细存在重复费用ID；同一费用只能分摊一次"},
        )
    total = sum((_money(item.amount) for item in items), Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)
    amount = _money(data.amount)
    if total != amount:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"分摊总额 {total} 与付款金额 {amount} 不一致",
                  "allocated_total": str(total), "amount": str(amount)},
            ai_instruction="STOP_RETRYING. 请让分摊合计等于实际付款金额。",
        )
    if data.related_entity_id not in ids:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"分摊明细必须包含 related_entity_id={data.related_entity_id} 指向的主费用"},
            ai_instruction="STOP_RETRYING. 请把主费用也列入分摊明细，或改用对应的费用ID。",
        )
    expenses = db.query(Expense).filter(
        Expense.account_id == account_id,
        Expense.id.in_(ids),
    ).all()
    by_id = {expense.id: expense for expense in expenses}
    missing = [expense_id for expense_id in ids if expense_id not in by_id]
    if missing:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": "费用", "order_ids": missing})
    plan = []
    for item in sorted(items, key=lambda row: row.expense_id):
        expense = by_id[item.expense_id]
        ensure_expense_payable(expense)
        if expense.payment_method == "private_advance" or expense.category == "工资":
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"费用 #{expense.id} 不是 2202 应付账款费用（{expense.category}/{expense.payment_method}），不能按分摊付款"},
                ai_instruction="STOP_RETRYING. 分摊付款只用于普通应付费用；个人垫付费用和工资类费用请走原入口。",
            )
        plan.append((expense, _money(item.amount)))
    return plan


def _require_payment_bank(db: Any, account_id: int, bank_account_id: Optional[int]):
    """不把缺失的付款凭据解释成首户或库存现金。

    两处都用专用错误码：模板本身就带「本次未新增付款」这层结论，用户先知道
    账没有动，再看该补什么。走通用 TRUTH_SOURCE_FIELD_MISSING 只能表达「字段
    缺值」，而补文案又必须绕开 message=（Error-AP2 禁止）。
    """
    if bank_account_id is None:
        raise BusinessError(
            code=ErrorCode.PAYMENT_BANK_FIELD_MISSING,
            data={"field": "bank_account_id", "field_label": "实际扣款的公司银行账户"},
            ai_instruction=(
                "STOP_RETRYING. 先核对原单与 list_bank_accounts，凭实际扣款事实匹配账户，不猜首户或唯一银行。"
                "能从前文及原凭据核实的不重复问；只集中确认仍不明的金额、日期或付款账户。"
                "实际现金付款在本工具不能登记，不要改成银行付款或个人垫付绕过。"
                + AI_PAYMENT_FUNDING_CHECK
            ),
        )
    try:
        return BankEngine(db, account_id).require_account(bank_account_id)
    except BusinessError as error:
        if error.code != ErrorCode.BANK_ACCOUNT_NOT_FOUND:
            raise
        raise BusinessError(
            code=ErrorCode.PAYMENT_BANK_NOT_IN_BOOK,
            data={"field": "bank_account_id", "bank_account_id": bank_account_id},
            ai_instruction=(
                "STOP_RETRYING. 核对原始扣款凭据与当前账本的实际账户，不换到默认银行。"
                + AI_PAYMENT_FUNDING_CHECK
            ),
        ) from error


def prepare_payment(db: Any, account_id: int, data: PaymentCreate, *, verify_ai_funding: bool = False) -> dict:
    """付款写入前的唯一准备与校验入口，正式执行与 MCP 预演共用。"""
    if data.withholding_tax_amount > 0 and data.payment_type != "salary":
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"withholding_tax_amount 仅 payment_type=salary 可用,当前 payment_type={data.payment_type}"},
            ai_instruction="STOP_RETRYING. 代扣个税只在发工资时使用,其他付款类型不应传 withholding_tax_amount。",
        )
    if data.payment_type != "tax" and (data.tax_type or data.tax_period):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "tax_type/tax_period 只在 payment_type=tax 时填写"},
        )
    if data.payment_type == "tax":
        if not data.tax_type or not data.tax_period:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "缴税必须填写 tax_type 和 tax_period，并与申报快照一致"},
                ai_instruction="STOP_RETRYING. 先申报，再按快照税种和属期缴款。",
            )
        if data.related_entity_type != EntityType.TAX_PAYABLE.value:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"缴税的 related_entity_type 必须是 "
                                  f"{EntityType.TAX_PAYABLE.value}，收到 {data.related_entity_type}"},
            )
        tax_declaration_id, debit_lines = _resolve_tax_payment(db, account_id, data)
    else:
        tax_declaration_id, debit_lines = None, None

    if data.payment_type == EntityType.EXPENSE.value and data.related_entity_type != EntityType.EXPENSE.value:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"expense 付款必须关联费用单，收到 {data.related_entity_type}"},
            ai_instruction="STOP_RETRYING. 费用付款的 related_entity_type 必须是 expense。",
        )
    if data.payment_type == "purchase" and data.related_entity_type not in (EntityType.PURCHASE_ORDER.value, EntityType.FIXED_ASSET.value):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"purchase 付款必须关联采购单或固定资产，收到 {data.related_entity_type}"},
            ai_instruction="STOP_RETRYING. 采购付款的 related_entity_type 只能是 purchase_order 或 fixed_asset。",
        )

    private_advance = data.payment_method == "private_advance"
    advancer_name = (data.advancer_name or "").strip()
    if private_advance and not advancer_name:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "个人垫付付款必须明确填写 advancer_name（实际垫付人），不得使用系统默认姓名"},
            ai_instruction="STOP_RETRYING. 请先向用户确认实际垫付人姓名，再提交付款；不得猜测或使用默认姓名。",
        )
    if not private_advance and advancer_name:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "advancer_name 只在 payment_method=private_advance 时填写"},
        )
    if private_advance and data.bank_account_id is not None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "个人垫付付款由个人资金支付，不能指定公司银行账户；请清空 bank_account_id 或改选公司付款"},
            ai_instruction="STOP_RETRYING. payment_method=private_advance 时不得传 bank_account_id。",
        )

    expense = purchase_order = fixed_asset = None
    if data.related_entity_type == EntityType.EXPENSE.value:
        expense = db.query(Expense).filter(
            Expense.id == data.related_entity_id,
            Expense.account_id == account_id,
        ).first()
    elif data.related_entity_type == EntityType.PURCHASE_ORDER.value:
        purchase_order = db.query(PurchaseOrder).filter(
            PurchaseOrder.id == data.related_entity_id,
            PurchaseOrder.account_id == account_id,
        ).first()
        if purchase_order and purchase_order.status != OrderStatus.COMPLETED:
            raise BusinessError(
                code=ErrorCode.ORDER_INVALID_STATE,
                data={"status": ENUM_LABELS["order_status"].get(purchase_order.status, "未确认"), "action": "付款"},
                ai_instruction="STOP_RETRYING. 仅可对已确认入账的采购单付款。",
            )
    elif data.related_entity_type == EntityType.FIXED_ASSET.value:
        if data.payment_type != "purchase":
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "固定资产付款必须使用 payment_type=purchase"},
                ai_instruction="STOP_RETRYING. 固定资产付款只能按采购付款登记。",
            )
        fixed_asset = db.query(FixedAsset).filter(
            FixedAsset.id == data.related_entity_id,
            FixedAsset.account_id == account_id,
        ).first()
        if not fixed_asset:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                data={"order_type": "固定资产", "order_id": data.related_entity_id})
        existing_payment = db.query(Payment.id).filter(
            Payment.account_id == account_id,
            Payment.payment_type == "purchase",
            Payment.settled_entity_type == EntityType.FIXED_ASSET.value,
            Payment.settled_entity_id == fixed_asset.id,
        ).first()
        if existing_payment:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "固定资产付款暂不支持分期或重复付款；请核对原付款或冲红后重录",
                      "fixed_asset_id": fixed_asset.id, "payment_id": existing_payment[0]},
                ai_instruction="STOP_RETRYING. 固定资产只支持单次付款，不要重复登记。",
            )
        asset_invoice = db.query(Invoice).filter(
            Invoice.account_id == account_id,
            Invoice.direction == "in",
            Invoice.related_order_type == EntityType.FIXED_ASSET.value,
            Invoice.related_order_id == fixed_asset.id,
            Invoice.is_red_invoice == False,
        ).order_by(Invoice.id.desc()).first()
        if (asset_invoice and to_decimal(asset_invoice.amount_with_tax_l1) > 0
                and to_decimal(data.amount) > to_decimal(asset_invoice.amount_with_tax_l1)):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"付款金额 {to_decimal(data.amount)} 超过固定资产发票价税合计 {to_decimal(asset_invoice.amount_with_tax_l1)}；请核实其他单据、预付款或重复付款",
                      "fixed_asset_id": fixed_asset.id, "invoice_id": asset_invoice.id},
                ai_instruction="STOP_RETRYING. 先核实固定资产发票金额和付款归属。",
            )
        from crud.business_settlement import fixed_asset_purchase_payable
        company_payable, private_payable = fixed_asset_purchase_payable(db, account_id, fixed_asset.id)
        if private_payable > 0 and company_payable <= 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"固定资产 #{fixed_asset.id} 按个人垫付入账（贷 2241 {private_payable}），不能再用付款接口结算；请通过垫付明细偿还",
                      "fixed_asset_id": fixed_asset.id, "private_payable": str(private_payable)},
                ai_instruction="STOP_RETRYING. 查询该资产的垫付明细，走 repay_personal_advance 偿还。",
            )
        if to_decimal(data.amount) > company_payable:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"付款金额 {to_decimal(data.amount)} 超过固定资产已入账应付 {company_payable}；请核实其他单据、预付款或重复付款",
                      "fixed_asset_id": fixed_asset.id, "payable": str(company_payable),
                      "amount": str(to_decimal(data.amount))},
                ai_instruction="STOP_RETRYING. 不得把其他单据、预付款或重复付款直接挂到本资产；先与用户核实归属。",
            )

    allocation_plan = _expense_allocation_plan(db, account_id, data)
    if expense is not None and not allocation_plan:
        # 普通付款与分摊付款共用同一费用有效性检查；分摊路径已在分摊计划里逐张检查
        ensure_expense_payable(expense)
    if data.payment_type == EntityType.EXPENSE.value:
        if not expense:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                data={"order_type": "费用", "order_id": data.related_entity_id})
        if allocation_plan:
            for allocation_expense, allocation_amount in allocation_plan:
                ensure_payment_within_remaining(
                    db, account_id, EntityType.EXPENSE.value, allocation_expense.id,
                    allocation_amount, entity=allocation_expense)
        else:
            ensure_payment_within_remaining(
                db, account_id, EntityType.EXPENSE.value, expense.id, data.amount, entity=expense)
    elif data.payment_type == "purchase" and data.related_entity_type == EntityType.PURCHASE_ORDER.value:
        if not purchase_order:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                data={"order_type": "采购单", "order_id": data.related_entity_id})
        ensure_payment_within_remaining(
            db, account_id, EntityType.PURCHASE_ORDER.value, purchase_order.id, data.amount,
            entity=purchase_order)

    bank_account_id = None
    verified_bank = None
    if not private_advance:
        bank_account_id = data.bank_account_id
        verified_bank = _require_payment_bank(db, account_id, bank_account_id)

    return {
        "expense": expense,
        "purchase_order": purchase_order,
        "allocation_plan": allocation_plan,
        "debit_lines": debit_lines,
        "private_advance": private_advance,
        "advancer_name": advancer_name,
        "bank_account_id": bank_account_id,
        "verified_bank": verified_bank,
        "tax_declaration_id": tax_declaration_id,
    }


def payment_journal_facts(db, account_id, data, prepared, payment_id=None):
    """Canonical prepared journal inputs, shared by execution and impact planning."""
    expense = prepared["expense"]
    purchase_order = prepared["purchase_order"]
    allocation_plan = prepared["allocation_plan"]
    debit_lines = prepared["debit_lines"]
    bank_account_id = prepared["bank_account_id"]
    if allocation_plan:
        # 每条分摊一条 2202 借方行，各自挂费用往来键，逐条定向核销。
        debit_lines = [
            {"account_code": ACCOUNTS_PAYABLE, "amount": allocation_amount,
             "partner_id": allocation_expense.id, "partner_type": EntityType.EXPENSE.value}
            for allocation_expense, allocation_amount in allocation_plan
        ]
    debit_code = resolve_payment_debit_account(
        data.payment_type, has_allocations=bool(allocation_plan),
        expense=expense, purchase_order=purchase_order,
    )

    partner_id = None if data.payment_type == "tax" else data.related_entity_id
    partner_type = "supplier"
    if debit_code == OTHER_PAYABLES:
        partner_id, partner_type = None, "advancer"
    elif debit_code == ACCOUNTS_PAYABLE and data.related_entity_type in (EntityType.PURCHASE_ORDER.value, EntityType.EXPENSE.value, EntityType.FIXED_ASSET.value):
        from crud.business_settlement import payable_partner
        # 往来类型与应付贷方行保持一致：费用是 expense+费用ID，采购是 supplier。
        partner_id, partner_type = payable_partner(db, account_id, data.related_entity_type, data.related_entity_id)
    journal_source = {
        "amount": to_decimal(data.amount),
        "withholding_tax_amount": to_decimal(data.withholding_tax_amount),
        "date": data.payment_date.strftime("%Y-%m-%d"),
        "debit_account_code": debit_code,
        "debit_lines": debit_lines,
        "partner_id": partner_id,
        "partner_type": partner_type,
        "payment_method": data.payment_method,
        "bank_account_id": bank_account_id,
        # BR-REV: 补 source_model/source_id，使 reverse_journal("payment", payment.id) 能定位原凭证
        "source_model": EntityType.PAYMENT.value,
        "source_id": payment_id,
    }
    return journal_source, debit_lines, debit_code


@register(CreatePayment)
class CreatePaymentHandler(CommandHandler):
    @writes(Payment.amount_l1)
    @writes(Payment.withholding_tax_amount_l1)
    @writes(Payment.payment_date_l1)
    @writes(Payment.client_request_id_l1)
    def handle(self, cmd: CreatePayment, db: Any) -> Any:
        account_id = cmd.account_id
        data = cmd.data

        verify_funding = cmd.operator == "ai" and cmd.verify_ai_funding
        if verify_funding and cmd.legacy_payment_date is not None:
            from uow import begin_immediate

            # 写入前再次比较两个日期的键，不能把写锁前的只读未命中视为授权。
            begin_immediate(db)
            prior = cmd.replay_if_already_applied(db)
            if prior is not None:
                return prior
        existing_payment, idempotency_key = _resolve_payment_idempotency(
            db, account_id, data,
        )
        if existing_payment is not None:
            return _duplicate_payment_result(
                db, account_id, existing_payment, data, verify_ai_funding=verify_funding,
            )

        prepared = prepare_payment(db, account_id, data, verify_ai_funding=verify_funding)
        expense = prepared["expense"]
        purchase_order = prepared["purchase_order"]
        allocation_plan = prepared["allocation_plan"]
        private_advance = prepared["private_advance"]
        advancer_name = prepared["advancer_name"]
        bank_account_id = prepared["bank_account_id"]


        payment = Payment(
            account_id=account_id,
            payment_type=data.payment_type,
            # 核销对象（这笔付款冲的是哪张单）与来源（钱从哪条流水出去）是两个概念（§2.11）：
            # 这里写核销对象；来源在有银行流水时由下面的 bank_transaction 回填。
            settled_entity_type=data.related_entity_type,
            settled_entity_id=data.related_entity_id,
            amount_l1=to_decimal(data.amount),
            withholding_tax_amount_l1=to_decimal(data.withholding_tax_amount),
            payment_method=data.payment_method,
            payment_date_l1=data.payment_date,
            tax_type=data.tax_type if data.payment_type == "tax" else None,
            tax_period=data.tax_period if data.payment_type == "tax" else None,
            tax_declaration_id=prepared["tax_declaration_id"],
            bank_account_id=bank_account_id,
            description=data.description,
            idempotency_key=idempotency_key,
            client_request_id_l1=(getattr(data, "client_request_id_l1", None) or "").strip() or None,
        )
        db.add(payment)
        db.flush()

        if allocation_plan:
            # 先写分摊行：过账时自动核销按分摊解析出每个费用往来键。
            create_payment_allocations(db, account_id, payment, data.expense_allocations)

        if bank_account_id:
            # 经 BankEngine.record_transaction 统一入口写入（含行锁、透支校验、余额同步）
            bank_transaction = BankEngine(db, account_id).record_transaction(
                bank_account_id=bank_account_id,
                transaction_type="outflow",
                amount=data.amount,
                transaction_date=data.payment_date,
                description=f"付款: {data.description}",
                # 分类按业务事实派生（#216）：来源单据是固定资产/无形资产归投资，其余归经营
                business_kind=flow_business_kind_for_payment(payment.settled_entity_type),
                source_type=EntityType.PAYMENT.value,
                source_id=payment.id,
            )
            payment.bank_transaction_id = bank_transaction.id
            # 真来源＝这条银行流水；无流水（现金/私人垫付）时两列留 NULL，落显式缺口
            payment.source_type = EntityType.BANK_ENTRY.value
            payment.source_id = bank_transaction.id

        if data.payment_type == EntityType.EXPENSE.value and allocation_plan:
            for allocation_expense, _allocation_amount in allocation_plan:
                recalculate_payment_status(db, account_id, EntityType.EXPENSE.value, allocation_expense.id)
        elif expense and data.payment_type == EntityType.EXPENSE.value:
            recalculate_payment_status(db, account_id, EntityType.EXPENSE.value, expense.id)

        if purchase_order and data.payment_type == "purchase":
            recalculate_payment_status(db, account_id, EntityType.PURCHASE_ORDER.value, purchase_order.id)

        journal_source, debit_lines, debit_code = payment_journal_facts(db, account_id, data, prepared, payment.id)

        linked_advance = None
        if private_advance:
            advance_debit_code = debit_lines[0]["account_code"] if debit_lines else debit_code
            advance_desc = f"由付款单 #{payment.id} 生成"
            if data.payment_type == "tax":
                advance_desc += f"：{TAX_TYPE_LABELS.get(data.tax_type, data.tax_type)} {data.tax_period}"
            if data.description:
                advance_desc += f"（{data.description}）"
            linked_advance = create_linked_advance(
                db, account_id, payment,
                advancer_name=advancer_name,
                debit_account_code=advance_debit_code,
                description=advance_desc,
            )

        post_journal(db, account_id, EntityType.PAYMENT.value, journal_source)

        db.flush()
        db.refresh(payment)

        changes = {}
        if private_advance:
            changes["other_payable"] = {"amount": f"+{data.amount}"}
        else:
            changes["cash"] = {"amount": f"-{data.amount}"}
        if expense and data.payment_type == EntityType.EXPENSE.value:
            if expense.payment_method == "private_advance":
                changes["other_payable"] = {"amount": f"-{data.amount}"}
            else:
                changes["payable"] = {"amount": f"-{data.amount}"}
        elif purchase_order and data.payment_type == "purchase":
            if purchase_order.payment_method == "private_advance":
                changes["other_payable"] = {"amount": f"-{data.amount}"}
            else:
                changes["payable"] = {"amount": f"-{data.amount}"}
        elif data.related_entity_type == EntityType.TAX_PAYABLE.value:
            # OperationResult.changes 是给人和助手读的展示型描述，全仓没有按键名消费的
            # 地方，因此这里不引用报表行字段键——改名报表行键不应改变操作回执。
            changes["tax_payable"] = {"amount": f"-{data.amount}"}
            changes["note"] = ("缴税:借应交税费,贷其他应付款(个人垫付),清负债不碰利润表"
                               if private_advance
                               else "缴税:借应交税费,贷银行存款,清负债不碰利润表")
        if linked_advance:
            changes["advance_id"] = linked_advance.id
            changes["advance_no"] = linked_advance.advance_no

        payment_out = PaymentOut.model_validate(payment).model_dump()
        if linked_advance:
            payment_out["personal_advance_id"] = linked_advance.id
            payment_out["advancer_name"] = linked_advance.advancer_name
        if allocation_plan:
            payment_out["expense_allocations"] = [
                {"expense_id": allocation_expense.id, "amount": allocation_amount}
                for allocation_expense, allocation_amount in allocation_plan
            ]

        ai_hint = "付款已完成，银行余额已减少。"
        if private_advance and linked_advance:
            ai_hint = (f"个人垫付付款已完成，形成其他应付款，不扣公司银行账户；"
                       f"垫付明细 {linked_advance.advance_no}（#{linked_advance.id}），"
                       f"偿还走 repay_personal_advance（垫付单 #{linked_advance.id}）。")
        if allocation_plan:
            ai_hint += f"已按分摊结清 {len(allocation_plan)} 张费用并逐条核销应付。"

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.PAYMENT,
            entity_id=payment.id,
            summary=f"付款成功，金额 {data.amount}，类型 {data.payment_type}",
            ai_hint=ai_hint,
            data=payment_out,
            changes=changes,success=True).to_dict()


def _reversal_business_date(cmd, db, *, model, id_attr, date_attr, is_reversed):
    """红冲命令的入账日期：记回原单日期所在月。

    找不到原单或已冲红时不取日期：原样重试返回首次冲红结果，不因后来月结被拒。
    """
    record = db.query(model).filter(
        model.id == getattr(cmd, id_attr),
        model.account_id == cmd.account_id,
    ).first()
    if record is None or to_decimal(record.amount_l1) <= 0 or is_reversed(db, record):
        return None
    return getattr(record, date_attr)


def _payment_reverse_date(cmd, db):
    return _reversal_business_date(
        cmd, db, model=Payment, id_attr="payment_id",
        date_attr="payment_date_l1", is_reversed=payment_is_reversed,
    )


def _audit_cash_reverse(cmd, db, result):
    kind = EntityType.PAYMENT.value if isinstance(cmd, ReversePayment) else EntityType.RECEIPT.value
    model = Payment if kind == EntityType.PAYMENT.value else Receipt
    identity = cmd.payment_id if kind == EntityType.PAYMENT.value else cmd.receipt_id
    reversal = db.get(model, result["reversal_id"])
    return (AuditRecord("reverse", kind, identity, f"红冲原收付款: {reversal.amount_l1}"),)


@dataclass
class ReversePayment(Command):
    contract = CommandContract(validation=(ValidationCheck("原付款正向及原资金凭证唯一", validate_cash_reverse),),
        idempotency=IdempotencyDecl(key="payment_id", source="正向原付款+唯一反向实际资金凭证"),
        audit=_audit_cash_reverse, impact=CASH_REVERSE_IMPACT)

    def replay_if_already_applied(self, db):
        return replay_cash_reverse(self, db)

    business_date_field = _payment_reverse_date
    period_closed_action = "红冲付款"
    payment_id: Optional[int] = None


@register(ReversePayment)
class ReversePaymentHandler(CommandHandler):
    def handle(self, cmd: ReversePayment, db: Any) -> Any:
        account_id = cmd.account_id
        payment_id = cmd.payment_id

        reversal = reverse_single_payment(db, account_id, payment_id)
        if not reversal:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "付款记录", "order_id": payment_id})
        return {"status": "reversed", "reversal_id": reversal.id}


# ═══════════════════════════════════════════════════════════
# Receipt Commands
# ═══════════════════════════════════════════════════════════

def replay_receipt_calendar(db, account_id: int, data: ReceiptCreate, normalized: Optional[ReceiptCreate]):
    """MCP 对两个可能日期的只读核对；正式跨日收款还会在写锁内重复此检查。"""
    def stop():
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"field": "receipt_date", "details": "到账日或历史收款不明确。本次未新增，请核对实际到账日 YYYY-MM-DD。"},
            ai_instruction=("STOP_RETRYING. 先核对原单、历史收款及有无冲红。不得把数字当时间戳，"
                            "也不能自动换日期或换键重录。只核对仍不明确的北京时间到账日 YYYY-MM-DD。"
                            "先按原单及银行流水核实，不能据此断言以前未记账。"),
        )

    # 显式键可能指向任一日期；自动键按日期分别查。已冲红的键不能自动续代。
    variants = (data, normalized) if normalized is not None else (data,)
    seen = set()
    matches = {}
    for candidate in variants:
        key = _receipt_idempotency_key(candidate)
        if key in seen:
            continue
        seen.add(key)
        row, resolved = _resolve_receipt_idempotency(db, account_id, candidate)
        if row is None:
            if resolved != key:
                stop()
            continue
        _assert_receipt_replay_bank(row, candidate)
        if row.receipt_date_l1 is None or row.amount_l1 is None:
            stop()
        fact = next((v for v in variants if _receipt_payload_matches(row, v)), None)
        if fact is None:
            stop()
        matches[row.id] = _duplicate_receipt_result(row, fact)
    if len(matches) > 1:
        stop()
    if matches:
        return next(iter(matches.values()))
    if normalized is None:
        stop()

    # 旧数据可能无键或曾用另一个请求号。跨日时同原单有可混淆的记录，先查清。
    days = {_business_date(data.receipt_date), _business_date(normalized.receipt_date)}
    rows = db.query(Receipt).filter(
        Receipt.account_id == account_id,
        Receipt.settled_entity_type == data.related_entity_type,
        Receipt.settled_entity_id == data.related_entity_id,
    ).all()
    for row in rows:
        if row.receipt_date_l1 is None or row.amount_l1 is None:
            stop()
        if row.receipt_date_l1.date() in days and abs(row.amount_l1) == data.amount:
            stop()
    return None


def _validate_receipt_source(cmd, db):
    prepare_receipt(db, cmd.account_id, cmd.data)


def _audit_receipt_source(cmd, db, result):
    from services.receivable_status import snapshot as receipt_status_snapshot
    detail = f"创建收款: {cmd.data.receipt_type} {cmd.data.amount}"
    sale = prepare_receipt(db, cmd.account_id, cmd.data)
    if sale is not None:
        current = receipt_status_snapshot(db, cmd.account_id, sale.id)
        if current and current.get("needs_review"):
            detail += (f"（销售单 #{current['order_id']} 存在退货但退货金额无法核对，"
                       f"累计已收 {current['received']}，收款状态待核）")
        elif current:
            detail += (f"（销售单 #{current['order_id']} 累计已收 {current['received']}，"
                       f"剩余应收 {current['remaining']}）")
    return (AuditRecord("create", EntityType.RECEIPT.value, result["entity_id"], detail),)


@dataclass
class CreateReceipt(Command):
    data: Optional[ReceiptCreate] = None
    # 仅 create_receipt MCP 包装设置；不属于 ReceiptCreate 入参或旧业务事实。
    verify_ai_invoice_link: bool = False
    legacy_receipt_date: Optional[date] = None  # 仅显式时区跨北京日保留旧日期

    business_date_field = "data.receipt_date"

    contract = CommandContract(
        validation=(ValidationCheck("canonical_receipt_source", _validate_receipt_source),),
        impact=RECEIPT_IMPACT,
        idempotency=IdempotencyDecl(
            key=lambda cmd, db: _receipt_idempotency_key(cmd.data),
            source="显式 idempotency_key 优先；未给时按收款类型、核销对象、收款日期、"
                   "金额、收款方式与银行账户派生内容指纹"),
        audit=_audit_receipt_source,
    )

    def replay_if_already_applied(self, db: Any) -> Any:
        """幂等重放早于月结闸门：同键重试返回首次收款。"""
        if self.data is None:
            return None
        if self.operator == "ai" and self.verify_ai_invoice_link and self.legacy_receipt_date is not None:
            legacy = self.data.model_copy(update={"receipt_date": self.legacy_receipt_date})
            return replay_receipt_calendar(db, self.account_id, legacy, self.data)
        existing_receipt, _ = _resolve_receipt_idempotency(db, self.account_id, self.data)
        if existing_receipt is not None:
            return _duplicate_receipt_result(existing_receipt, self.data)
        return None


def _require_live_receipt_invoice(db: Any, account_id: int, invoice_id: int):
    invoice = db.query(Invoice).filter(Invoice.id == invoice_id, Invoice.account_id == account_id).first()
    if invoice is None:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": "当前账本的发票", "order_id": invoice_id})
    if invoice.direction != InvoiceDirection.OUT or invoice.is_reversed or invoice.is_red_invoice:
        raise BusinessError(code=ErrorCode.ORDER_INVALID_STATE,
                            data={"status": "非有效销项蓝票", "action": "登记客户收款"},
                            ai_instruction="STOP_RETRYING. 先核对有效原单，不拿进项、红票或已冲红发票收款。")
    order = invoice_linked_customer_sale(db, account_id, invoice_id)
    if order is None:
        raise BusinessError(
            code=ErrorCode.ORDER_INVALID_STATE,
            data={"status": "发票未关联本账本有明确客户的有效销售单", "action": "登记客户收款"},
            ai_instruction="STOP_RETRYING. 先核对发票、销售单和客户归属，不能按名称猜客户或借别的销售单入账。",
        )
    return order


def prepare_receipt(db: Any, account_id: int, data: ReceiptCreate):
    """收款写入前的唯一准备入口，正式执行与 MCP 预演共用。"""
    sale_order = None
    if data.related_entity_type == EntityType.INVOICE.value:
        sale_order = _require_live_receipt_invoice(db, account_id, data.related_entity_id)
    if data.related_entity_type == EntityType.SALE_ORDER.value:
        sale_order = db.query(SaleOrder).filter(
            SaleOrder.id == data.related_entity_id,
            SaleOrder.account_id == account_id,
        ).first()
        # 核销对象必须查得回原表：单号对不上就不收款，不留挂空的核销引用
        if sale_order is None:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                                data={"order_type": "销售单", "order_id": data.related_entity_id})
        if sale_order.status != OrderStatus.COMPLETED:
            raise BusinessError(
                code=ErrorCode.ORDER_INVALID_STATE,
                data={"status": ENUM_LABELS["order_status"].get(sale_order.status, "未确认"), "action": "收款"},
                ai_instruction="STOP_RETRYING. 仅可对已确认入账的销售单收款，提前到账请按预收处理。",
            )
    if data.receipt_method != PaymentMethod.COMPANY or data.bank_account_id is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "bank_account_id", "field_label": "本账本实际公司到账账户",
                  "details": "个人代收、现金及账户不明的收款本次不登记。"},
            ai_instruction="STOP_RETRYING. 先核对到账凭据和本账本账户，不默认首户、不改记银行或个人垫付。",
        )
    BankEngine(db, account_id).require_account(data.bank_account_id)
    return sale_order


@register(CreateReceipt)
class CreateReceiptHandler(CommandHandler):
    @writes(Receipt.amount_l1)
    @writes(Receipt.receipt_date_l1)
    def handle(self, cmd: CreateReceipt, db: Any) -> Any:
        account_id = cmd.account_id
        data = cmd.data
        verify_invoice = cmd.operator == "ai" and cmd.verify_ai_invoice_link
        cross_day = verify_invoice and cmd.legacy_receipt_date is not None
        if cross_day or data.related_entity_type == EntityType.INVOICE.value:
            from uow import begin_immediate

            # 核对发票关联和跨日双键时，最终判定与写入不可拆开。
            begin_immediate(db)
            if cross_day:
                prior = cmd.replay_if_already_applied(db)
                if prior is not None:
                    return prior

        existing_receipt, idempotency_key = _resolve_receipt_idempotency(
            db, account_id, data,
        )
        if existing_receipt is not None:
            return _duplicate_receipt_result(existing_receipt, data)

        sale_order = prepare_receipt(db, account_id, data)
        receipt_snapshot = None

        receipt = Receipt(
            account_id=account_id,
            receipt_type=data.receipt_type,
            # 核销对象（这笔收款冲的是哪张单）与来源（钱从哪条流水进来）是两个概念（§2.11）：
            # 这里写核销对象；来源在有银行流水时由下面的 bank_transaction 回填。
            settled_entity_type=data.related_entity_type,
            settled_entity_id=data.related_entity_id,
            amount_l1=to_decimal(data.amount),
            receipt_method=data.receipt_method,
            receipt_date_l1=data.receipt_date,
            bank_account_id=data.bank_account_id,
            description=data.description,
            idempotency_key=idempotency_key,
        )
        db.add(receipt)
        db.flush()

        if data.bank_account_id:
            # 经 BankEngine.record_transaction 统一入口写入（含行锁、余额同步）
            bank_transaction = BankEngine(db, account_id).record_transaction(
                bank_account_id=data.bank_account_id,
                transaction_type="inflow",
                amount=data.amount,
                transaction_date=data.receipt_date,
                description=f"收款: {data.description}",
                # 收款（销售/其他经营收款）按业务事实归经营收付（#216）
                business_kind=FlowBusinessKind.PAYMENT_RECEIPT,
                source_type=EntityType.RECEIPT.value,
                source_id=receipt.id,
            )
            receipt.bank_transaction_id = bank_transaction.id
            # 真来源＝这条银行流水；无流水（现金/私人垫付）时两列留 NULL，落显式缺口
            receipt.source_type = EntityType.BANK_ENTRY.value
            receipt.source_id = bank_transaction.id

        if sale_order is not None:
            # Direct and invoice-linked receipts use the same verified order and customer.
            # Excess remains unapplied, never transferred to another order.
            receipt_snapshot = recalculate_sale_order_status(db, account_id, sale_order.id)

        journal_source = {
            "amount": to_decimal(data.amount),
            "date": data.receipt_date.strftime("%Y-%m-%d"),
            "partner_id": sale_order.customer_id if sale_order else None,
            "bank_account_id": data.bank_account_id,
            # BR-REV: 补 source_model/source_id，使 reverse_journal("receipt", receipt.id) 能定位原凭证
            "source_model": EntityType.RECEIPT.value,
            "source_id": receipt.id,
        }
        post_journal(db, account_id, EntityType.RECEIPT.value, journal_source)

        db.flush()
        db.refresh(receipt)

        ai_hint = "收款已完成，银行余额已增加。"
        if receipt_snapshot:
            received = receipt_snapshot["received"]
            if receipt_snapshot.get("needs_review"):
                ai_hint += (
                    f"销售单 #{receipt_snapshot['order_id']} 存在退货记录但退货金额无法核对"
                    f"（{receipt_snapshot['review_reason']}），累计已收 {received}，收款状态待核；"
                    "请先核对退货单、红字发票和库存冲回流水，不要按原单总额催收。"
                )
            else:
                total = receipt_snapshot["total"]
                ai_hint += (
                    f"销售单 #{receipt_snapshot['order_id']} 累计已收 {received}，"
                    f"应收合计 {total}，剩余应收 {receipt_snapshot['remaining']}，"
                    f"收款状态：{ENUM_LABELS['payment_status'][receipt_snapshot['status']]}。"
                )
                if received > total:
                    ai_hint += (f"本次多收 {received - total}，按预收保留在应收科目，"
                                "不会冲抵其他单据；请按应收核销计划继续处理。")
                elif receipt_snapshot["remaining"] > 0:
                    ai_hint += "本单仍有剩余应收，后续收款继续挂同一销售单。"

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.RECEIPT,
            entity_id=receipt.id,
            summary=f"收款成功，金额 {data.amount}，类型 {data.receipt_type}",
            ai_hint=ai_hint,
            data=ReceiptOut.model_validate(receipt).model_dump(),
            changes={"cash": {"amount": f"+{data.amount}"}},success=True).to_dict()


def _receipt_reverse_date(cmd, db):
    return _reversal_business_date(
        cmd, db, model=Receipt, id_attr="receipt_id",
        date_attr="receipt_date_l1", is_reversed=receipt_is_reversed,
    )


@dataclass
class ReverseReceipt(Command):
    contract = CommandContract(validation=(ValidationCheck("原收款正向及原资金凭证唯一", validate_cash_reverse),),
        idempotency=IdempotencyDecl(key="receipt_id", source="正向原收款+唯一反向实际资金凭证"),
        audit=_audit_cash_reverse, impact=CASH_REVERSE_IMPACT)

    def replay_if_already_applied(self, db):
        return replay_cash_reverse(self, db)

    business_date_field = _receipt_reverse_date
    period_closed_action = "红冲收款"
    receipt_id: Optional[int] = None


@register(ReverseReceipt)
class ReverseReceiptHandler(CommandHandler):
    def handle(self, cmd: ReverseReceipt, db: Any) -> Any:
        account_id = cmd.account_id
        receipt_id = cmd.receipt_id

        reversal = reverse_single_receipt(db, account_id, receipt_id)
        if not reversal:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "收款记录", "order_id": receipt_id})
        return {"status": "reversed", "reversal_id": reversal.id}
