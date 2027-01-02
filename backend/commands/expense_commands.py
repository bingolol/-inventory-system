"""Expense commands: expense source, accounting entries and explicit refund orchestration."""


from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Optional

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import (
    AuditRecord,
    CommandContract,
    IdempotencyDecl,
    ValidationCheck,
)
from commands.impact_expense import EXPENSE_IMPACT
from commands.impact_expense_reverse import EXPENSE_REVERSE_IMPACT, EXPENSE_REVERSE_SOURCE_IMPACT
from commands.impact_readonly import READONLY_MUTATION_IMPACT
from crud.base import log_op
from crud.invoice_linkage import has_invoice as linkage_has_invoice
from enums import (
    PaymentStatus,
)
from errors import BusinessError, ErrorCode
from finance_integration import (
    post_journal,
    reverse_journal,
)
from lineage import writes
from models import Expense
from operation_result import EntityType, OperationResult, OperationType
from schemas import ExpenseCreate, ExpenseUpdate
from services.expense_entry import (
    expense_journal_source,
    find_replayed_expense,
    require_expense_reversible,
    resolve_payment_status,
    validate_expense_entry,
)
from services.payable_status import (
    active_payments_for_expense,
)
from services.personal_advance_link import create_linked_expense_advance, get_linked_expense_advance
from utils import Q2, to_decimal
from utils.price import ROUND_HALF_UP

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
        existing = find_replayed_expense(
            db, self.account_id, self.expense)
        if existing is None:
            return None
        linked = get_linked_expense_advance(db, self.account_id, existing.id)
        return _expense_result(db, self.account_id, existing, linked, replayed=True)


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
        existing = find_replayed_expense(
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
    return require_expense_reversible(db, cmd.account_id, cmd.expense_id)


@register(ReverseExpense)
class ReverseExpenseHandler(CommandHandler):
    def handle(self, cmd: ReverseExpense, db: Any) -> Any:
        from commands.base import dispatch
        expense, _ = validate_expense_reverse(cmd, db)
        reversed_ids = []
        if cmd.cash_handling is not None:
            reversed_ids = reverse_expense_payments(db, cmd.account_id, expense, cmd.cash_handling, operator=cmd.operator)
        return dispatch(ReverseExpenseSource(account_id=cmd.account_id,operator=cmd.operator,
            expense_id=cmd.expense_id,cash_handling=cmd.cash_handling,reversal_date=cmd.reversal_date,reversed_ids=tuple(reversed_ids)),db)


@dataclass
class ReverseExpenseSource(Command):
    """Internal child after all exact cash reversal children; original expense only."""
    # The parent must explicitly supply the actual reversed payment IDs, even
    # when there were none. An omitted result is not evidence of an empty set.
    reversed_ids: tuple
    reversal_date: Optional[date] = None
    business_date_field = _expense_business_date
    expense_id: Optional[int] = None
    cash_handling: Optional[str] = None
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


def reverse_expense_payments(db, account_id: int, expense, cash_handling: str, *, operator: str) -> list[int]:
    """仅联动直接付款。调用方已拦截涉及其他费用的分摊付款。"""
    import models
    from commands.base import dispatch
    from commands.payment_commands import ReversePayment
    from enums import OrderCancelCashHandling
    from services.order_cancel_guard import (
        ensure_cash_reversal_periods_open,
        raise_cancel_blocked,
        require_order_cancel_cash_handling,
    )
    from services.payable_status import active_payments_for_expense

    handling = require_order_cancel_cash_handling(cash_handling)
    related = active_payments_for_expense(db, account_id, expense.id)
    if not related:
        return []
    if handling != OrderCancelCashHandling.REFUND:
        raise_cancel_blocked(expense, "费用单", "付款", related, order_no=f"#{expense.id}")

    ids = [item["id"] for item in related]
    payments = db.query(models.Payment).filter(
        models.Payment.account_id == account_id, models.Payment.id.in_(ids),
    ).all()
    ensure_cash_reversal_periods_open(db, account_id, payments, "付款", "payment_date_l1")
    if len(payments) != len(ids):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "关联付款已变化，请刷新费用列表后重新操作"})
    for payment_id in ids:
        result = dispatch(ReversePayment(account_id=account_id,operator=operator,payment_id=payment_id),db)
        if not result.get("reversal_id"):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"付款 #{payment_id} 无法冲销，费用未删除"})
    return ids
