"""资料收件命令：上传后草稿、补全、查重与正式入账

登记、修正、提取与入账命令由HTTP路由和助手工具共用。
正式开票仍由既有 CreateInvoice 完成，本模块不复制开票/凭证逻辑。
"""

from utils.dataclass_compat import dataclass
from datetime import date, datetime
import json
from typing import Any, List, Optional

import models
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.impact_intake_evidence import audited_intake, intake_evidence_contract
from crud.intake import invoice_order_status, matching_numbers
from enums import INVOICE_DIRECTION_VALUES, INVOICE_TYPE_VALUES, IntakeSource, IntakeStatus, PaymentMethod
from errors import BusinessError, ErrorCode, invoice_input_error
from policy.business_date import as_business_date
from schemas.intake import missing_posting_fields
from utils import Q2, to_decimal
from utils.price import without_tax_from, ROUND_HALF_UP
from operation_result import EntityType

# 入账前必须齐备的票面字段（唯一定义在 schemas/intake.py）
_TEXT_FIELDS = (
    "invoice_no",
    "direction",
    "invoice_type",
    "counterparty_name",
    "seller_name",
    "buyer_name",
)
_DECIMAL_FIELDS = ("tax_rate", "amount_with_tax", "tax_amount")
_VALID_DIRECTIONS = INVOICE_DIRECTION_VALUES
_VALID_INVOICE_TYPES = INVOICE_TYPE_VALUES

_FACE_LABELS = {'direction': '进销方向', 'invoice_type': '发票类型', 'counterparty_name': '交易对方',
                'seller_name': '销方名称', 'buyer_name': '买方名称', 'issue_date': '开票日期', 'business_date': '业务日期',
                'purpose': '采购用途', 'payment_method': '付款方式', 'advancer_name': '垫付人',
                'advance_date': '垫付日期', 'items': '发票明细', 'related_order_type': '关联单据类型',
                'amount_with_tax': '价税合计', 'tax_amount': '票面税额', 'tax_rate': '票面税率'}


def _face_conflict(invoice_no: str, conflicts: List[str], **references) -> BusinessError:
    """中文说明冲突，同时保留机器可定位字段及来源引用。"""
    return BusinessError(code=ErrorCode.INTAKE_FACE_CONFLICT,
        data={'invoice_number': invoice_no, 'conflicts': conflicts,
              'fields': '、'.join(_FACE_LABELS[name] for name in conflicts), **references},
        action_data={'fields': conflicts})


def _clean_text(value: Any) -> Optional[str]:
    """空字符串视为未填写，避免把空值当已确认事实"""
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return str(value)


def _parse_issue_date(value: Any) -> Optional[datetime]:
    """开票日期只接受明确传入的日期，不用今天补齐

    日期口径统一取 policy.business_date：给了带时区的时刻按北京时间取日期，
    否则 2026-12-07T16:30:00Z（北京已是 12 月 8 日）会被记到前一天。
    """
    if value is None or value == "":
        return None
    try:
        return datetime.combine(as_business_date(value), datetime.min.time())
    except BusinessError:
        raise BusinessError(code=ErrorCode.INVOICE_INVALID_DATE, data={"date": value}) from None


def _load_intake(db: Any, account_id: int, intake_id: int) -> models.InvoiceIntake:
    intake = db.query(models.InvoiceIntake).filter(
        models.InvoiceIntake.id == intake_id,
        models.InvoiceIntake.account_id == account_id,
    ).first()
    if not intake:
        raise BusinessError(code=ErrorCode.INTAKE_NOT_FOUND, data={"intake_id": intake_id})
    return intake


def _sync_amount_without_tax(intake: models.InvoiceIntake) -> None:
    """价税合计与税额均为外部输入；两者齐备才派生不含税金额"""
    if intake.amount_with_tax is None or intake.tax_amount is None:
        intake.amount_without_tax = None
        return
    amount_without_tax = without_tax_from(to_decimal(intake.amount_with_tax), to_decimal(intake.tax_amount)).quantize(Q2, rounding=ROUND_HALF_UP)
    if amount_without_tax < 0:
        raise invoice_input_error('tax_amount', '税额不能大于价税合计',
                                  amount_with_tax=str(intake.amount_with_tax), tax_amount=str(intake.tax_amount))
    intake.amount_without_tax = amount_without_tax


def _field_conflicts(intake: models.InvoiceIntake, invoice: models.Invoice) -> List[str]:
    """比较草稿已填字段与既有发票；未填字段不参与比较"""
    conflicts: List[str] = []
    if intake.direction and intake.direction != invoice.direction:
        conflicts.append("direction")
    if intake.invoice_type and intake.invoice_type != invoice.invoice_type:
        conflicts.append("invoice_type")
    if intake.counterparty_name and intake.counterparty_name != invoice.counterparty_name:
        conflicts.append("counterparty_name")
    for name in ('seller_name', 'buyer_name'):
        if getattr(intake, name) and getattr(invoice, name) and getattr(intake, name) != getattr(invoice, name):
            conflicts.append(name)
    if intake.issue_date and invoice.issue_date_l1:
        if intake.issue_date.date() != invoice.issue_date_l1.date():
            conflicts.append("issue_date")
    if intake.amount_with_tax is not None and to_decimal(intake.amount_with_tax) != to_decimal(invoice.amount_with_tax_l1):
        conflicts.append("amount_with_tax")
    if intake.tax_amount is not None and to_decimal(intake.tax_amount) != to_decimal(invoice.tax_amount_l1):
        conflicts.append("tax_amount")
    if intake.tax_rate is not None and (
            invoice.tax_rate_l1 is None or to_decimal(intake.tax_rate) != to_decimal(invoice.tax_rate_l1)):
        conflicts.append('tax_rate')
    return conflicts


def _changes_conflict_with_intake(existing: models.InvoiceIntake, changes: dict) -> List[str]:
    """同一票号再次登记时，比较本次传入字段与已有收件"""
    conflicts: List[str] = []
    for name in ("direction", "invoice_type", "counterparty_name"):
        if name in changes and _clean_text(changes[name]) != getattr(existing, name):
            conflicts.append(name)
    for name in ('seller_name', 'buyer_name'):
        if changes.get(name) and getattr(existing, name) and _clean_text(changes[name]) != getattr(existing, name):
            conflicts.append(name)
    for name in ("issue_date", "business_date"):
        if name in changes:
            incoming = _parse_issue_date(changes[name])
            saved = getattr(existing, name)
            if incoming != saved:
                conflicts.append(name)
    for name in ("amount_with_tax", "tax_amount", "tax_rate"):
        if name in changes and changes[name] not in (None, ""):
            if getattr(existing, name) is None or to_decimal(changes[name]) != to_decimal(getattr(existing, name)):
                conflicts.append(name)
    if "tax_rate" in changes and changes["tax_rate"] is None and existing.tax_rate is not None:
        conflicts.append("tax_rate")
    return conflicts


def _unique_invoice(db, account_id, number):
    from schemas.invoice import normalize_invoice_no
    matches = db.query(models.Invoice).filter_by(
        account_id=account_id, invoice_no=normalize_invoice_no(number)).limit(2).all()
    if len(matches) > 1:
        raise invoice_input_error("invoice_no", "同号发票不唯一，请核对发票代码，不可自动关联。")
    return matches[0] if matches else None


def _resolve_invoice_no(db: Any, account_id: int, intake: models.InvoiceIntake) -> None:
    """票号命中正式发票则关联；字段不一致或命中其他收件则拒绝覆盖

    命中检测按 normalize_invoice_no 归一化后比对：正式发票落库前统一归一化
    （CreateInvoice handler），收件原文「ABC 123」要能命中发票「ABC123」；
    收件表按原文存（uix_account_intake_invoice_no 钉原文），升级建票时由
    handler 再做同一归一化。
    """
    invoice_no = _clean_text(intake.invoice_no)
    intake.invoice_no = invoice_no

    if invoice_no is None:
        intake.status = IntakeStatus.PENDING
        intake.invoice_id = None
        return

    # 避免查询触发 autoflush，把尚未核对的新票号先写进唯一约束
    with db.no_autoflush:
        from schemas.invoice import normalize_invoice_no

        # 先看正式发票：票号已入账时，票面字段不一致才是最有信息量的答复
        # （哪几项对不上），不能先被「收件表同号」的笼统重复错误盖掉。
        existing_invoice = _unique_invoice(db, account_id, invoice_no)
        if existing_invoice:
            conflicts = _field_conflicts(intake, existing_invoice)
            if conflicts:
                raise _face_conflict(invoice_no, conflicts, existing_invoice_id=existing_invoice.id)
            intake.status = IntakeStatus.LINKED
            intake.invoice_id = existing_invoice.id
            return

        # 正式发票没有，才看收件表里的同号草稿。
        others = [r for r in matching_numbers(db, account_id, normalize_invoice_no(invoice_no)) if r.id != intake.id]
        if len(others) > 1:
            raise invoice_input_error("invoice_no", "同号收件不唯一，请按收件编号核对。")
        if others:
            other = _load_intake(db, account_id, others[0].id)
            raise BusinessError(
                code=ErrorCode.INVOICE_DUPLICATE_NUMBER,
                data={"invoice_number": invoice_no, "existing_intake_id": other.id,
                      "existing_id": other.id,
                      "existing_invoice_no": other.invoice_no or "",
                      "existing_invoice_code": "",
                      "counterparty_name": other.counterparty_name or ""},
            )

    intake.status = IntakeStatus.PENDING
    intake.invoice_id = None


def _apply_changes(intake: models.InvoiceIntake, changes: dict) -> None:
    """按提供的字段更新草稿；未提供的字段保持不变"""
    for name in _TEXT_FIELDS:
        if name in changes:
            setattr(intake, name, _clean_text(changes[name]))
    if "notes" in changes:
        intake.notes = changes["notes"] or ""
    if "issue_date" in changes:
        intake.issue_date = _parse_issue_date(changes["issue_date"])
    if "business_date" in changes:
        intake.business_date = _parse_issue_date(changes["business_date"])
    for name in _DECIMAL_FIELDS:
        if name in changes:
            value = changes[name]
            setattr(intake, name, None if value in (None, "") else to_decimal(value))

    if intake.direction not in (None, *_VALID_DIRECTIONS):
        raise invoice_input_error('direction', '请选择进项或销项', value=intake.direction)
    if intake.invoice_type not in (None, *_VALID_INVOICE_TYPES):
        raise invoice_input_error('invoice_type', '请选择普通发票或专用发票', value=intake.invoice_type)



@dataclass
class ExtractInvoiceIntake(Command):
    contract = intake_evidence_contract()
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    intake_id: int = 0


@register(ExtractInvoiceIntake)
class ExtractInvoiceIntakeHandler(CommandHandler):
    def handle(self, cmd: ExtractInvoiceIntake, db: Any) -> models.InvoiceIntake:
        from services.invoice_text import extract_invoice_text
        intake = _load_intake(db, cmd.account_id, cmd.intake_id)
        if not intake.file_path:
            raise BusinessError(code=ErrorCode.INTAKE_ORIGINAL_REQUIRED, data={'intake_id': intake.id})
        from services.attachments import read_intake_original
        result = extract_invoice_text(str(read_intake_original(db, intake)))
        if intake.extraction is None:
            intake.extraction = models.InvoiceIntakeExtraction(result=result)
        else:
            intake.extraction.result = result
        db.flush()
        return audited_intake(intake, "extract", intake.id, "本机提取资料候选：" + result["status"])


def register_uploaded_original(db, account_id, operator, original):
    """明确锁住实际账户，再查重、保存原件与提取草稿；提交点归实际 HTTP/MCP 入口。"""
    from commands.base import dispatch
    from crud.intake import find_by_file_sha
    from ledger_authority import require_authorized_ledger
    from uow import command_batch_scope

    scope = require_authorized_ledger(db, account_id=account_id, write=True)
    existing = find_by_file_sha(db, account_id, original.digest)
    if existing is not None:
        return existing, True
    file_path = original.store(scope)
    with command_batch_scope(db):
        draft = dispatch(CreateInvoiceIntake(account_id=account_id, operator=operator,
            source=IntakeSource.UPLOAD, original_filename=original.filename, file_path=file_path,
            file_sha256=original.digest, changes={}), db)
        dispatch(ExtractInvoiceIntake(account_id=account_id, operator=operator, intake_id=draft.id), db)
    return draft, False


# ═══════════════════════════════════════════════════════════
# 1. CreateInvoiceIntake — 登记资料收件草稿
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class CreateInvoiceIntake(Command):
    contract = intake_evidence_contract()
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    source: str
    file_path: Optional[str] = None
    original_filename: Optional[str] = None
    file_sha256: Optional[str] = None
    changes: dict


@register(CreateInvoiceIntake)
class CreateInvoiceIntakeHandler(CommandHandler):
    def handle(self, cmd: CreateInvoiceIntake, db: Any) -> models.InvoiceIntake:
        # 同一票号再次登记：数据一致则复用已有收件，字段冲突则明确报错
        incoming_no = _clean_text(cmd.changes.get("invoice_no"))
        if incoming_no:
            from schemas.invoice import normalize_invoice_no
            matches = matching_numbers(db, cmd.account_id, normalize_invoice_no(incoming_no))
            if len(matches) > 1:
                raise invoice_input_error("invoice_no", "同号收件不唯一，请按收件编号核对。")
            if matches:
                existing_intake = _load_intake(db, cmd.account_id, matches[0].id)
                conflicts = _changes_conflict_with_intake(existing_intake, cmd.changes)
                if conflicts:
                    raise _face_conflict(incoming_no, conflicts, existing_intake_id=existing_intake.id)
                return existing_intake

        intake = models.InvoiceIntake(
            account_id=cmd.account_id,
            source=cmd.source,
            status=IntakeStatus.PENDING,
            file_path=cmd.file_path,
            original_filename=cmd.original_filename,
            file_sha256=cmd.file_sha256,
        )
        db.add(intake)
        db.flush()

        _apply_changes(intake, cmd.changes)
        _sync_amount_without_tax(intake)
        _resolve_invoice_no(db, cmd.account_id, intake)
        db.flush()

        return audited_intake(intake, "create", intake.id,
                              f"登记资料收件: {intake.original_filename or intake.invoice_no or intake.id}")


# ═══════════════════════════════════════════════════════════
# 2. UpdateInvoiceIntake — 补全/修正票面草稿
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class UpdateInvoiceIntake(Command):
    contract = intake_evidence_contract()
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    intake_id: int = 0
    changes: dict


@register(UpdateInvoiceIntake)
class UpdateInvoiceIntakeHandler(CommandHandler):
    def handle(self, cmd: UpdateInvoiceIntake, db: Any) -> models.InvoiceIntake:
        intake = _load_intake(db, cmd.account_id, cmd.intake_id)
        if intake.status != IntakeStatus.PENDING:
            raise BusinessError(
                code=ErrorCode.INTAKE_BUSINESS_LOCKED,
                data={"intake_id": intake.id, "status": intake.status},
            )

        _apply_changes(intake, cmd.changes)
        _sync_amount_without_tax(intake)
        if "invoice_no" in cmd.changes:
            _resolve_invoice_no(db, cmd.account_id, intake)
        db.flush()

        return audited_intake(intake, "update", intake.id, f"补全资料收件: {intake.invoice_no or intake.id}")


# ═══════════════════════════════════════════════════════════
# 3. UpdateIntakeNotes — 只更正备注，保留前后值、原因和操作者审计
# ═══════════════════════════════════════════════════════════

@dataclass
class UpdateIntakeNotes(Command):
    contract = intake_evidence_contract()
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    intake_id: int = 0
    notes: str = ""
    reason: str = ""


@register(UpdateIntakeNotes)
class UpdateIntakeNotesHandler(CommandHandler):
    """只改备注，不触碰票面、关联、发票、单据、库存、凭证和银行流水"""

    def handle(self, cmd: UpdateIntakeNotes, db: Any) -> models.InvoiceIntake:
        intake = _load_intake(db, cmd.account_id, cmd.intake_id)
        if intake.status == IntakeStatus.POSTED:
            raise BusinessError(
                code=ErrorCode.INTAKE_BUSINESS_LOCKED,
                data={"intake_id": intake.id, "status": intake.status},
            )
        reason = (cmd.reason or "").strip()
        if not reason:
            raise BusinessError(
                code=ErrorCode.INTAKE_NOTE_REASON_REQUIRED,
                data={"intake_id": intake.id},
            )

        before = intake.notes or ""
        after = cmd.notes or ""
        intake.notes = after
        db.flush()

        return audited_intake(intake, "update_notes", intake.id,
            "更正资料收件备注；原因：{}；更正前：{}；更正后：{}".format(
                reason, json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False)))


# ═══════════════════════════════════════════════════════════
# 4. PostInvoiceIntake — 确认后正式入账
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class PostInvoiceIntake(Command):
    contract = intake_evidence_contract()
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    intake_id: int = 0
    items: List[dict]
    sale_order_action: Optional[str] = None
    purchase_order_action: Optional[str] = None
    related_order_id: Optional[int] = None
    payment_method: str
    purpose: Optional[str] = None
    advancer_name: Optional[str] = None
    advance_date: Optional[date] = None


def _check_order_replay(db, cmd, intake, invoice):
    """快捷重试只在本次事实与原单一致时返回原单，不能把新输入当作已保存的事实。"""
    from domain.purchase_purpose import resolve_inventory_account_code
    from services.personal_advance_link import get_linked_purchase_advance

    purchase = cmd.purchase_order_action == "auto_create"
    expected = EntityType.PURCHASE_ORDER if purchase else EntityType.SALE_ORDER
    if invoice.related_order_type != expected.value:
        raise _face_conflict(invoice.invoice_no, ["related_order_type"], existing_invoice_id=invoice.id)
    model = models.PurchaseOrder if purchase else models.SaleOrder
    order = db.query(model).filter_by(account_id=cmd.account_id, id=invoice.related_order_id).one_or_none()
    if order is None:
        raise _face_conflict(invoice.invoice_no, ["related_order_type"], existing_invoice_id=invoice.id)
    conflicts = []
    order_date = order.purchase_date_l1 if purchase else order.sale_date_l1
    if intake.business_date is None or intake.business_date.date() != order_date.date():
        conflicts.append("business_date")
    if purchase:
        if order.inventory_account_code_l3 != resolve_inventory_account_code(cmd.purpose):
            conflicts.append("purpose")
        if order.payment_method != cmd.payment_method:
            conflicts.append("payment_method")
        elif order.payment_method == PaymentMethod.PRIVATE_ADVANCE:
            advance = get_linked_purchase_advance(db, cmd.account_id, order.id)
            if advance is None or advance.is_reversed or advance.advancer_name != _clean_text(cmd.advancer_name):
                conflicts.append("advancer_name")
            if advance is None or advance.advance_date_l1.date() != cmd.advance_date:
                conflicts.append("advance_date")
    if not _same_invoice_lines(invoice, cmd.items):
        conflicts.append("items")
    if conflicts:
        raise _face_conflict(invoice.invoice_no, conflicts, existing_invoice_id=invoice.id)


def _same_invoice_lines(invoice, items):
    saved = {i.product_id: i for i in invoice.items}
    if len(saved) != len(items) or set(saved) != {i["product_id"] for i in items}:
        return False
    for item in items:
        row = saved[item["product_id"]]
        if (item["quantity"] != row.quantity_l1 or to_decimal(item["unit_price"]) != row.unit_price_l1
                or to_decimal(item["tax_rate"]) != row.tax_rate_l1
                or (item.get("tax_amount") is not None and to_decimal(item["tax_amount"]) != row.tax_amount_l1)):
            return False
    return True


def _post_result(db, cmd, intake, invoice, *, already_posted):
    if (already_posted and cmd.operator == "ai" and cmd.items
            and (cmd.purchase_order_action == "auto_create" or cmd.sale_order_action == "auto_create")):
        _check_order_replay(db, cmd, intake, invoice)
    return {"intake": intake, EntityType.INVOICE.value: invoice, "already_posted": already_posted,
            "order_status": invoice_order_status(db, invoice)}


@register(PostInvoiceIntake)
class PostInvoiceIntakeHandler(CommandHandler):
    def handle(self, cmd: PostInvoiceIntake, db: Any) -> dict:
        from commands.base import dispatch
        from commands.orders import CreateInvoice

        intake = _load_intake(db, cmd.account_id, cmd.intake_id)

        # 已入账/已关联：幂等返回现有发票，不重复创建
        if intake.status in (IntakeStatus.POSTED, IntakeStatus.LINKED) and intake.invoice_id:
            invoice = db.query(models.Invoice).filter(
                models.Invoice.id == intake.invoice_id,
                models.Invoice.account_id == cmd.account_id,
            ).first()
            if invoice:
                return _post_result(db, cmd, intake, invoice, already_posted=True)

        # 已进入事实确认流程的资料必须使用对应预演标识执行；旧接口不能绕过。
        if db.query(models.IntakeBusiness).filter_by(intake_id=intake.id).first():
            raise BusinessError(code=ErrorCode.INTAKE_CONFIRMATION_REQUIRED)

        # 入账前再次核对票号，避免并发下重复创建
        if intake.invoice_no:
            existing_invoice = _unique_invoice(db, cmd.account_id, intake.invoice_no)
            if existing_invoice:
                # 票号相同不代表票面一致；正式发票可能在草稿保存后由其他入口创建。
                _resolve_invoice_no(db, cmd.account_id, intake)
                intake.status = IntakeStatus.LINKED
                intake.invoice_id = existing_invoice.id
                db.flush()
                result = _post_result(db, cmd, intake, existing_invoice, already_posted=True)
                return audited_intake(result, "link", intake.id, f"资料收件关联既有发票: {existing_invoice.invoice_no}")

        missing = missing_posting_fields(intake, line_rates=bool(cmd.items))
        if missing:
            raise BusinessError(
                code=ErrorCode.INTAKE_FACE_INCOMPLETE,
                data={"fields": '、'.join(missing), "missing_fields": missing, "intake_id": intake.id},
                action_data={'fields': missing},
            )

        from services.attachments import intake_invoice_original
        with intake_invoice_original(db, intake):
            invoice = dispatch(
                CreateInvoice(
                    account_id=cmd.account_id,
                    operator=cmd.operator,
                    invoice_no=intake.invoice_no,
                    direction=intake.direction,
                    invoice_type=intake.invoice_type,
                    tax_rate=intake.tax_rate,
                    amount_without_tax=intake.amount_without_tax,
                    tax_amount=intake.tax_amount,
                    amount_with_tax=intake.amount_with_tax,
                    counterparty_name=intake.counterparty_name,
                    seller_name=intake.seller_name or "",
                    buyer_name=intake.buyer_name or "",
                    issue_date=intake.issue_date,
                    business_date=intake.business_date,
                    pdf_path=intake.file_path,
                    notes=intake.notes or "",
                    items=cmd.items,
                    sale_order_action=cmd.sale_order_action,
                    purchase_order_action=cmd.purchase_order_action,
                    related_order_id=cmd.related_order_id,
                    payment_method=cmd.payment_method,
                    purpose=cmd.purpose,
                    advancer_name=cmd.advancer_name,
                    advance_date=cmd.advance_date,
                    # 认证状态由票面种类推导：专票待认证、普票不适用（与资料收件执行路径同判据）
                    certification_status=('pending' if intake.invoice_type == 'special' else 'n_a')),
                db,
            )

        intake.status = IntakeStatus.POSTED
        intake.invoice_id = invoice.id
        db.flush()

        result = _post_result(db, cmd, intake, invoice, already_posted=False)
        return audited_intake(result, "post", intake.id, f"资料收件正式入账: {invoice.invoice_no}")


# ═══════════════════════════════════════════════════════════
# 5. DeleteInvoiceIntake — 删除未入账资料收件
# ═══════════════════════════════════════════════════════════

@dataclass
class DeleteInvoiceIntake(Command):
    contract = intake_evidence_contract()
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    intake_id: int = 0


@register(DeleteInvoiceIntake)
class DeleteInvoiceIntakeHandler(CommandHandler):
    def handle(self, cmd: DeleteInvoiceIntake, db: Any) -> dict:
        """仅待补全（未关联、未入账）的收件可删除；草稿事实一并清除，审计日志保留。"""
        intake = _load_intake(db, cmd.account_id, cmd.intake_id)
        if intake.status != IntakeStatus.PENDING:
            raise BusinessError(
                code=ErrorCode.INTAKE_BUSINESS_LOCKED,
                data={"intake_id": intake.id, "status": intake.status},
            )
        file_path = intake.file_path
        facts = db.query(models.IntakeBusiness).filter_by(intake_id=intake.id).one_or_none()
        removed_facts = int(facts is not None)
        if facts is not None:
            db.delete(facts)
        db.delete(intake)
        db.flush()
        result = {'intake_id': cmd.intake_id, 'removed_facts': removed_facts, 'file_path': file_path}
        return audited_intake(result, "delete", cmd.intake_id,
            f"删除未入账资料收件: {intake.invoice_no or cmd.intake_id}（含事实草稿{removed_facts}条）")
