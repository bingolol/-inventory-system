"""税款缴款登记 Command — 事实层登记（登记≠过账）+ 核实转正入账

TaxPaymentRegistration：外部缴款事实先登记，凭证与 Payment 由核实转正命令产生。
登记命令只增改登记行。字段级缺证走 unverified_fields：登记/订正后按「字段是否为空」
重算清单，verification_status 由清单派生（空=verified、非空=pending），
与三张申报表的派生惯例一致。

转正（ConvertTaxPaymentRegistration）只收 verified 登记行：构造 payment_type=tax 的
PaymentCreate 走 CreatePayment 现成校验链（申报快照闸/重复缴款闸/金额逐分闸），
垫付按登记行 payer_name 走 private_advance + create_linked_advance 现成模式；
登记行 status 与付款幂等键、post_journal source 幂等构成双层防重。
"""
from utils.dataclass_compat import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from .base import NO_BUSINESS_DATE, Command, CommandHandler, dispatch, register
from .contract import CommandContract, IdempotencyDecl
from .cash_commands import CreatePayment
from crud.base import log_op
from finance_integration import get_or_create_ledger_id
from models import Payment
from models_finance import AccountMove, TaxPaymentRegistration
from errors import BusinessError, ErrorCode
from lineage import writes
from operation_result import EntityType
from schemas.payment import PaymentCreate
from services.personal_advance_link import get_linked_advance
from utils import _d, Q2
from utils.price import ROUND_HALF_UP

# 字段级待核登记范围：登记时可缺证的申报/证据字段。
# amount_l1 是登记行的核心事实（建行必填），不在待核范围；
# status/payment_id 由转付款（T2）语义接管，订正不得触碰。
VERIFIABLE_FIELDS = (
    "declared_amount_l1",
    "tax_office_query_date_l1",
    "personal_payment_date_l1",
    "payer_name_l1",
    "source_evidence",
    "declared_source_evidence",
    "declared_date",
)

# 订正可填范围 = 待核字段 + 日期关系确认说明。确认说明是关系确认不是缺证字段，
# 不进 unverified_fields 派生（双日期相同或缺证时它无意义，不该把整行拖成待核）。
CORRECTABLE_FIELDS = VERIFIABLE_FIELDS + ("date_relation_note",)


def _field_is_empty(value: Any) -> bool:
    """字段缺证判定：None 或空白文本为空；0 是金额值不是空值。"""
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    return False


def _unverified_fields_of(registration: TaxPaymentRegistration) -> list:
    """按字段是否为空重算待核清单：填了值即自动移出，清单与值恒一致。"""
    return [name for name in VERIFIABLE_FIELDS
            if _field_is_empty(getattr(registration, name))]


def _registration_data(registration: TaxPaymentRegistration) -> dict:
    declared_amount = (_d(registration.declared_amount_l1).quantize(Q2, rounding=ROUND_HALF_UP)
                       if registration.declared_amount_l1 is not None else None)
    return {
        "id": registration.id,
        "tax_type": registration.tax_type,
        "tax_period": registration.tax_period,
        "amount_l1": _d(registration.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP),
        "declared_amount_l1": declared_amount,
        "tax_office_query_date_l1": (
            registration.tax_office_query_date_l1.isoformat()
            if registration.tax_office_query_date_l1 else None),
        "personal_payment_date_l1": (
            registration.personal_payment_date_l1.isoformat()
            if registration.personal_payment_date_l1 else None),
        "payer_name_l1": registration.payer_name_l1,
        "source_evidence": registration.source_evidence,
        "declared_source_evidence": registration.declared_source_evidence,
        "declared_date": (registration.declared_date.isoformat()
                          if registration.declared_date else None),
        "date_relation_note": registration.date_relation_note,
        "date_relation_status": registration.date_relation_status,
        "unverified_fields": list(registration.unverified_fields or []),
        "verification_status": registration.verification_status,
        "idempotency_key": registration.idempotency_key,
        "status": registration.status,
        "payment_id": registration.payment_id,
        "created_at": registration.created_at.isoformat(),
        "updated_at": registration.updated_at.isoformat(),
    }


def _registration_payload_matches(registration: TaxPaymentRegistration,
                                  cmd: "RegisterTaxPayment") -> bool:
    return (
        registration.tax_type == cmd.tax_type
        and registration.tax_period == cmd.tax_period
        and _d(registration.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP)
        == _d(cmd.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP)
        and (registration.declared_amount_l1 is None) == (cmd.declared_amount_l1 is None)
        and (registration.declared_amount_l1 is None
             or _d(registration.declared_amount_l1).quantize(Q2, rounding=ROUND_HALF_UP)
             == _d(cmd.declared_amount_l1).quantize(Q2, rounding=ROUND_HALF_UP))
        and registration.tax_office_query_date_l1 == cmd.tax_office_query_date_l1
        and registration.personal_payment_date_l1 == cmd.personal_payment_date_l1
        and (registration.payer_name_l1 or None) == (cmd.payer_name_l1 or None)
        and (registration.source_evidence or "") == (cmd.source_evidence or "")
        and (registration.declared_source_evidence or "") == (cmd.declared_source_evidence or "")
        and registration.declared_date == cmd.declared_date
    )


@dataclass(kw_only=True)
class RegisterTaxPayment(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    tax_type: str
    tax_period: str
    amount_l1: Decimal
    declared_amount_l1: Optional[Decimal] = None
    tax_office_query_date_l1: Optional[date] = None
    personal_payment_date_l1: Optional[date] = None
    payer_name_l1: Optional[str] = None
    source_evidence: str = ""
    declared_source_evidence: str = ""
    declared_date: Optional[date] = None
    idempotency_key: Optional[str] = None

    contract = CommandContract(
        validation_waiver=(
            "缴款登记校验（税种与属期合法、金额为正、缺证字段进待核清单）在 "
            "tax_payment_registration_commands 的登记函数里一次完成，且排在重放判定"
            "之后；提到声明单上会重复同一批判定。"),
        idempotency=IdempotencyDecl(
            key="idempotency_key",
            source="调用方生成的幂等键：同账本同键且登记内容逐字段一致返回原登记，"
                   "键被另一内容占用按重复登记拒绝"),
        audit_waiver=(
            "本批只立契约与幂等；登记的 log_op 仍在 handler 内，"
            "文案迁移随审计一族另批进行。"),
    )

    def replay_if_already_applied(self, db: Any) -> Any:
        """幂等重放早于月结闸门：同键重试返回原登记（装配与 handler 共用）。"""
        return _registration_replay(db, self)


def _registration_replay(db: Any, cmd: RegisterTaxPayment):
    """幂等命中装配：同键重放返回原登记，键被另一内容占用则拒绝；
    钩子与 handler 回退共用同一份实现。"""
    if not cmd.idempotency_key:
        return None
    existing = db.query(TaxPaymentRegistration).filter(
        TaxPaymentRegistration.account_id == cmd.account_id,
        TaxPaymentRegistration.idempotency_key == cmd.idempotency_key,
    ).first()
    if existing is None:
        return None
    if not _registration_payload_matches(existing, cmd):
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": (
                f"幂等键已用于另一笔缴款登记 #{existing.id}，请使用新的幂等键"),
                "registration_id": existing.id},
        )
    result = _registration_data(existing)
    result["idempotent_replay"] = True
    return result


@register(RegisterTaxPayment)
class RegisterTaxPaymentHandler(CommandHandler):
    # lineage 只声明 _l1 后缀列；source_evidence/unverified_fields/verification_status/
    # status 等非后缀列与 SurchargeDeclaration 同例，不在血缘声明范围
    @writes(TaxPaymentRegistration.amount_l1)
    @writes(TaxPaymentRegistration.declared_amount_l1)
    @writes(TaxPaymentRegistration.tax_office_query_date_l1)
    @writes(TaxPaymentRegistration.personal_payment_date_l1)
    @writes(TaxPaymentRegistration.payer_name_l1)
    def handle(self, cmd: RegisterTaxPayment, db: Any) -> Any:
        # 幂等：同账本同键重放返回原登记；重放装配与钩子共用 _registration_replay
        replay = _registration_replay(db, cmd)
        if replay is not None:
            return replay

        registration = TaxPaymentRegistration(
            account_id=cmd.account_id,
            tax_type=cmd.tax_type,
            tax_period=cmd.tax_period,
            amount_l1=_d(cmd.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP),
            declared_amount_l1=(
                _d(cmd.declared_amount_l1).quantize(Q2, rounding=ROUND_HALF_UP)
                if cmd.declared_amount_l1 is not None else None),
            tax_office_query_date_l1=cmd.tax_office_query_date_l1,
            personal_payment_date_l1=cmd.personal_payment_date_l1,
            payer_name_l1=cmd.payer_name_l1,
            source_evidence=cmd.source_evidence,
            declared_source_evidence=cmd.declared_source_evidence,
            declared_date=cmd.declared_date,
            idempotency_key=cmd.idempotency_key,
            status="registered",
        )
        registration.unverified_fields = _unverified_fields_of(registration)
        registration.verification_status = (
            "verified" if not registration.unverified_fields else "pending")
        db.add(registration)
        db.flush()

        log_op(db, cmd.account_id, "create", "tax_payment_registration", registration.id,
               f"缴款登记: 税种={cmd.tax_type}, 属期={cmd.tax_period}, "
               f"实缴={registration.amount_l1}, 待核字段={registration.unverified_fields}",
               operator=cmd.operator)
        db.flush()
        return _registration_data(registration)


@dataclass(kw_only=True)
class CorrectTaxPaymentRegistration(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    """核实订正：changes 是路由层 model_dump(exclude_unset=True) 的「字段→新值」。"""
    registration_id: int
    changes: dict


@register(CorrectTaxPaymentRegistration)
class CorrectTaxPaymentRegistrationHandler(CommandHandler):
    @writes(TaxPaymentRegistration.declared_amount_l1)
    @writes(TaxPaymentRegistration.tax_office_query_date_l1)
    @writes(TaxPaymentRegistration.personal_payment_date_l1)
    @writes(TaxPaymentRegistration.payer_name_l1)
    def handle(self, cmd: CorrectTaxPaymentRegistration, db: Any) -> Any:
        registration = db.query(TaxPaymentRegistration).filter(
            TaxPaymentRegistration.account_id == cmd.account_id,
            TaxPaymentRegistration.id == cmd.registration_id,
        ).first()
        if registration is None:
            raise BusinessError(
                code=ErrorCode.TAX_PAYMENT_REGISTRATION_NOT_FOUND,
                data={"registration_id": cmd.registration_id},
            )

        changes = cmd.changes or {}
        unknown = sorted(name for name in changes if name not in CORRECTABLE_FIELDS)
        if unknown:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"字段不是可订正的待核字段: {', '.join(unknown)}"},
            )
        nulls = sorted(name for name, value in changes.items() if value is None)
        if nulls:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"核实订正不支持清空字段: {', '.join(nulls)}；缺证字段保留在待核清单"},
            )
        note = changes.get("date_relation_note")
        if note is not None and not note.strip():
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "日期关系确认说明不能为空；确认请写明两个日期各自真实的核对依据"},
            )
        if not changes:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "没有提供任何订正字段"},
            )

        for name, value in changes.items():
            if name in ("declared_amount_l1",):
                value = _d(value).quantize(Q2, rounding=ROUND_HALF_UP)
            setattr(registration, name, value)

        registration.unverified_fields = _unverified_fields_of(registration)
        registration.verification_status = (
            "verified" if not registration.unverified_fields else "pending")

        log_op(db, cmd.account_id, "update", "tax_payment_registration", registration.id,
               f"缴款登记核实订正: 填值字段={sorted(changes)}, "
               f"待核字段={registration.unverified_fields}",
               operator=cmd.operator)
        db.flush()
        return _registration_data(registration)


def _payment_move_id(db: Any, account_id: int, payment_id: int) -> Optional[int]:
    """付款的过账凭证 ID（非冲红）；未过账返回 None。"""
    ledger_id = get_or_create_ledger_id(db, account_id)
    move = db.query(AccountMove.id).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == EntityType.PAYMENT.value,
        AccountMove.source_id == payment_id,
        AccountMove.is_reversal == False,
    ).first()
    return move[0] if move else None


def _convert_result(db: Any, account_id: int, registration: TaxPaymentRegistration,
                    payment_id: int) -> dict:
    """转正回执：登记行现况 + 缴款→凭证→垫付链引用，重放与首次同构。"""
    linked = get_linked_advance(db, account_id, payment_id)
    return {
        "registration": _registration_data(registration),
        "payment_id": payment_id,
        "advance_id": linked.id if linked else None,
        "move_id": _payment_move_id(db, account_id, payment_id),
    }


@dataclass(kw_only=True)
class ConvertTaxPaymentRegistration(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    """核实转正：把已核实的登记行生成为正式缴款（Payment + 垫付 + 凭证）。

    只读参数是 registration_id：转正条件全部由登记行事实派生
    （verified + 同属期申报快照存在），调用方不再传金额或日期，不给猜测入口。
    所得税按登记实缴金额入账（#298），申报与实缴差异保留展示不冲平；
    增值税/附加税仍须与快照剩余应缴等额（MISMATCH 拒绝）。
    """
    registration_id: int


@register(ConvertTaxPaymentRegistration)
class ConvertTaxPaymentRegistrationHandler(CommandHandler):
    # 回填的 status/payment_id 是非 _l1 后缀列，与 SurchargeDeclaration 同例，
    # 不在血缘声明范围；Payment 侧写入由嵌套的 CreatePayment handler 自行声明
    def handle(self, cmd: ConvertTaxPaymentRegistration, db: Any) -> Any:
        account_id = cmd.account_id
        registration = db.query(TaxPaymentRegistration).filter(
            TaxPaymentRegistration.account_id == account_id,
            TaxPaymentRegistration.id == cmd.registration_id,
        ).first()
        if registration is None:
            raise BusinessError(
                code=ErrorCode.TAX_PAYMENT_REGISTRATION_NOT_FOUND,
                data={"registration_id": cmd.registration_id},
            )

        # 防重第一层：已转正的登记行重放返回原缴款，不新建 Payment/凭证/垫付。
        # 无请求参数可变，重放无需内容比对（与 RegisterTaxPayment 的重放比对不同）。
        if registration.status == "converted":
            if registration.payment_id is None:
                raise BusinessError(
                    code=ErrorCode.DATA_INTEGRITY_ERROR,
                    data={"details": f"缴款登记 #{registration.id} 状态为已转付款但没有付款单引用"},
                )
            result = _convert_result(db, account_id, registration, registration.payment_id)
            result["idempotent_replay"] = True
            return result

        if registration.unverified_fields:
            raise BusinessError(
                code=ErrorCode.TAX_PAYMENT_REGISTRATION_NOT_VERIFIED,
                data={"registration_id": registration.id,
                      "fields": ", ".join(registration.unverified_fields)},
            )
        # verified 由 unverified_fields 派生（declared_amount_l1 在待核范围内），
        # 此闸独立于清单派生兜底：转正必须有申报口径金额，缺证一律不入账。
        if registration.declared_amount_l1 is None:
            raise BusinessError(
                code=ErrorCode.TAX_PAYMENT_REGISTRATION_NOT_VERIFIED,
                data={"registration_id": registration.id, "fields": "declared_amount_l1"},
            )
        # 双日期不同是事实差异：字段齐全不代表关系已核实，显式确认前不入账
        if registration.date_relation_status == "pending":
            raise BusinessError(
                code=ErrorCode.TAX_PAYMENT_REGISTRATION_DATE_RELATION_PENDING,
                data={"registration_id": registration.id,
                      "tax_office_query_date": registration.tax_office_query_date_l1.isoformat(),
                      "personal_payment_date": registration.personal_payment_date_l1.isoformat()},
            )

        # 付款日期取税务查询缴款日（电子税务局查得的缴款日，登记行 verified 时必有值）；
        # 个人付款日与它并存于登记行，转正不覆盖任何一方。
        payment_data = PaymentCreate(
            payment_type="tax",
            related_entity_type=EntityType.TAX_PAYABLE.value,
            related_entity_id=0,
            amount=_d(registration.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP),
            withholding_tax_amount=Decimal("0"),
            payment_method="private_advance",
            advancer_name=(registration.payer_name_l1 or "").strip(),
            payment_date=datetime.combine(registration.tax_office_query_date_l1,
                                          datetime.min.time()),
            tax_type=registration.tax_type,
            tax_period=registration.tax_period,
            description=f"缴款登记 #{registration.id} 核实转正",
            # 显式幂等键按登记行派生：即使登记行 status 被意外回拨，
            # 同一登记行重放也只会命中原缴款（防重第二层）
            idempotency_key=f"taxreg:{registration.id}",
        )
        try:
            payment_result = dispatch(CreatePayment(
                account_id=account_id, operator=cmd.operator, data=payment_data,
            ), db)
        except BusinessError as exc:
            # 增值税/附加税等额不平拒绝转正，按票面提示走差异流程（不自动补税/退税/抵下期）；
            # 所得税按实缴入账（#298），不会走到 MISMATCH；无快照/重复缴款等其余闸错误保持原语义冒泡。
            if exc.code == ErrorCode.TAX_PAYMENT_AMOUNT_MISMATCH:
                raise BusinessError(
                    code=ErrorCode.TAX_PAYMENT_REGISTRATION_CONVERT_MISMATCH,
                    data={**(exc.data or {}), "registration_id": registration.id},
                ) from exc
            raise

        payment_id = payment_result["entity_id"]
        registration.status = "converted"
        registration.payment_id = payment_id
        db.flush()

        log_op(db, account_id, "update", "tax_payment_registration", registration.id,
               f"缴款登记转正: 登记行 #{registration.id} → 付款 #{payment_id} "
               f"→ 凭证 #{_payment_move_id(db, account_id, payment_id)}",
               operator=cmd.operator)
        db.flush()
        return _convert_result(db, account_id, registration, payment_id)
