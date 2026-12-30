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
from .contract import CommandContract, IdempotencyDecl, ValidationCheck, AuditRecord
from .confirmation import ConfirmationDecl
from .impact_tax_evidence import TAX_REGISTRATION_IMPACT
from .cash_commands import CreatePayment
from finance_integration import get_existing_ledger_id
from models_finance import AccountMove, TaxPaymentRegistration
from errors import BusinessError, ErrorCode
from lineage import writes
from operation_result import EntityType
from schemas.payment import PaymentCreate
from services.personal_advance_link import get_linked_advance
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from services.tax_declaration_versions import DECLARATION_MODELS, active_declaration, require_declaration_reference, request_digest
from uow import begin_immediate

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
CORRECTABLE_FIELDS = VERIFIABLE_FIELDS + ("date_relation_note", "declaration_id")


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
        "declaration_id": registration.declaration_id,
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


def _registration_digest(cmd):
    fields=('tax_type','tax_period','declaration_id','amount_l1','declared_amount_l1','tax_office_query_date_l1',
            'personal_payment_date_l1','payer_name_l1','source_evidence','declared_source_evidence','declared_date','idempotency_key')
    return request_digest({field:getattr(cmd,field) for field in fields})


def _registration_payload_matches(registration: TaxPaymentRegistration,
                                  cmd: "RegisterTaxPayment") -> bool:
    if registration.registration_request_digest is not None:
        return registration.registration_request_digest == _registration_digest(cmd)
    return (
        registration.tax_type == cmd.tax_type
        and registration.tax_period == cmd.tax_period
        and registration.declaration_id == cmd.declaration_id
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


def validate_registration_input(cmd, db):
    from schemas.finance import TaxPaymentRegistrationCreate
    fields=TaxPaymentRegistrationCreate.model_fields
    try:
        TaxPaymentRegistrationCreate.model_validate({key:getattr(cmd,key) for key in fields})
    except ValueError as exc:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'真实缴款登记字段不合法，请核对税种、属期、金额和来源。'}) from exc
    if cmd.declaration_id is not None:
        require_declaration_reference(db,cmd.account_id,cmd.tax_type,cmd.tax_period,cmd.declaration_id)
        if not (cmd.declared_source_evidence or '').strip():
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'明确原申报版本须提供真实回执来源。'})


def _reg_audit(cmd,db,result):
    if result.get('idempotent_replay'):
        return []
    data=result.get('registration',result)
    name=type(cmd).__name__
    detail=f'{name}: 缴款登记#{data["id"]}，原申报版本={data.get("declaration_id")}，转付款={result.get("payment_id")}'
    return [AuditRecord('create' if name=='RegisterTaxPayment' else 'update','tax_payment_registration',data['id'],detail,
                        business_source={'registration_id':data['id'],'original_declaration_id':data.get('declaration_id'),'payment_id':result.get('payment_id')})]


def load_registration(db,account_id,registration_id):
    row=db.query(TaxPaymentRegistration).filter_by(account_id=account_id,id=registration_id).one_or_none()
    if row is None:
        raise BusinessError(code=ErrorCode.TAX_PAYMENT_REGISTRATION_NOT_FOUND,data={'registration_id':registration_id})
    return row


@dataclass(kw_only=True)
class RegisterTaxPayment(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    tax_type: str
    tax_period: str
    amount_l1: Decimal
    declaration_id: Optional[int] = None
    declared_amount_l1: Optional[Decimal] = None
    tax_office_query_date_l1: Optional[date] = None
    personal_payment_date_l1: Optional[date] = None
    payer_name_l1: Optional[str] = None
    source_evidence: str = ""
    declared_source_evidence: str = ""
    declared_date: Optional[date] = None
    idempotency_key: Optional[str] = None

    contract = CommandContract(
        validation=(ValidationCheck('actual_registration_input_and_source',validate_registration_input),),
        idempotency=IdempotencyDecl(key='idempotency_key',source='同账套原登记意图幂等键及真实原版本事实'),
        audit=_reg_audit,impact=TAX_REGISTRATION_IMPACT)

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
        begin_immediate(db)
        # 幂等：同账本同键重放返回原登记；重放装配与钩子共用 _registration_replay
        replay = _registration_replay(db, cmd)
        if replay is not None:
            return replay

        validate_registration_input(cmd,db)
        registration = TaxPaymentRegistration(
            account_id=cmd.account_id,
            tax_type=cmd.tax_type,
            tax_period=cmd.tax_period,
            declaration_id=cmd.declaration_id,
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
            registration_request_digest=_registration_digest(cmd),
            status="registered",
        )
        registration.unverified_fields = _unverified_fields_of(registration)
        registration.verification_status = (
            "verified" if not registration.unverified_fields else "pending")
        db.add(registration)
        db.flush()

        return _registration_data(registration)


@dataclass(kw_only=True)
class CorrectTaxPaymentRegistration(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    """核实订正：changes 是路由层 model_dump(exclude_unset=True) 的「字段→新值」。"""
    registration_id: int
    changes: dict
    contract=CommandContract(validation=(ValidationCheck('same_account_original_evidence',lambda cmd,db:prepare_registration_correction(cmd,db)),),
                             audit=_reg_audit,impact=TAX_REGISTRATION_IMPACT)


def prepare_registration_correction(cmd,db):
    registration = load_registration(db,cmd.account_id,cmd.registration_id)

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

    from schemas.finance import TaxPaymentRegistrationUpdate
    try:
        changes=TaxPaymentRegistrationUpdate.model_validate(changes).model_dump(exclude_unset=True)
    except ValueError as exc:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'缴款登记核实订正字段不合法。'}) from exc
    # Ordinary verification can fill missing facts only. A known source value
    # cannot be replaced in-place; formal append-only registration correction is
    # a distinct future action. Historical evidence remains separately recordable.
    existing_values=[field for field,value in changes.items() if not _field_is_empty(getattr(registration,field)) and getattr(registration,field)!=value]
    if existing_values:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'已有真实缴款事实不能普通覆写。保留原登记，另记实际更正证据；正式追加更正版本尚未开放。','fields':existing_values})
    if changes.get('declaration_id') is not None:
        if registration.status == 'converted':
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={'details': '已转正的历史登记不得事后猜补申报版本。'})
        require_declaration_reference(db, cmd.account_id, registration.tax_type, registration.tax_period, changes['declaration_id'])
        if not (changes.get('declared_source_evidence', registration.declared_source_evidence) or '').strip():
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={'details': '补原申报版本须填写已核对的真实回执来源。'})

    return registration,changes


@register(CorrectTaxPaymentRegistration)
class CorrectTaxPaymentRegistrationHandler(CommandHandler):
    @writes(TaxPaymentRegistration.declared_amount_l1)
    @writes(TaxPaymentRegistration.tax_office_query_date_l1)
    @writes(TaxPaymentRegistration.personal_payment_date_l1)
    @writes(TaxPaymentRegistration.payer_name_l1)
    def handle(self, cmd: CorrectTaxPaymentRegistration, db: Any) -> Any:
        begin_immediate(db)
        registration, changes = prepare_registration_correction(cmd,db)
        for name, value in changes.items():
            if name in ("declared_amount_l1",):
                value = _d(value).quantize(Q2, rounding=ROUND_HALF_UP)
            setattr(registration, name, value)

        registration.unverified_fields = _unverified_fields_of(registration)
        registration.verification_status = (
            "verified" if not registration.unverified_fields else "pending")

        db.flush()
        return _registration_data(registration)


def _payment_move_id(db: Any, account_id: int, payment_id: int) -> Optional[int]:
    """付款的过账凭证 ID（非冲红）；未过账返回 None。"""
    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        return None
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
    business_date_field = lambda cmd,db:_conversion_day(cmd,db)  # 电子税务局已核实的实际缴款日
    """核实转正：把已核实的登记行生成为正式缴款（Payment + 垫付 + 凭证）。

    只读参数是 registration_id：转正条件全部由登记行事实派生
    （verified + 同属期申报快照存在），调用方不再传金额或日期，不给猜测入口。
    所得税按登记实缴金额入账（#298），申报与实缴差异保留展示不冲平；
    增值税/附加税仍须与快照剩余应缴等额（MISMATCH 拒绝）。
    """
    registration_id: int
    contract=CommandContract(validation=(ValidationCheck('verified_original_tax_payment',lambda cmd,db:_validate_conversion(cmd,db)),),
        idempotency=IdempotencyDecl(key='registration_id',source='唯一原税款登记的真实已转正付款回读'),audit=_reg_audit,impact=TAX_REGISTRATION_IMPACT,
        confirmation=ConfirmationDecl(summary='核实转正缴款原登记 #{registration_id}（实际日期、原申报及资金来源已核对）'))

    def replay_if_already_applied(self,db):
        return _conversion_replay(self,db)


def validate_convert_registration(db,registration):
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

    model = DECLARATION_MODELS.get(registration.tax_type)
    if model is not None:
        active = active_declaration(db, model, registration.account_id, registration.tax_period)
        if active is None:
            raise BusinessError(code=ErrorCode.TAX_NOT_DECLARED,data={'period':registration.tax_period,'tax_type_label':registration.tax_type})
        if registration.declaration_id is None or registration.declaration_id != active.id:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'转正须明确核实原申报版本且对应活动版本，不按期间或金额猜。','registration_id':registration.id})


def _conversion_replay(cmd,db):
    from models import Payment
    registration=load_registration(db,cmd.account_id,cmd.registration_id)
    if registration.status!='converted':return None
    payment=db.get(Payment,registration.payment_id) if registration.payment_id else None
    if payment is None or payment.account_id!=cmd.account_id or payment.tax_type!=registration.tax_type or payment.tax_period!=registration.tax_period or payment.amount_l1!=registration.amount_l1:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'原转正付款事实或账套不再可核，不自动重入。'})
    result=_convert_result(db,cmd.account_id,registration,payment.id)
    result['idempotent_replay']=True
    return result


def _validate_conversion(cmd,db):
    prior=_conversion_replay(cmd,db)
    if prior is not None:return
    validate_convert_registration(db,load_registration(db,cmd.account_id,cmd.registration_id))


def _conversion_day(cmd,db):
    return load_registration(db,cmd.account_id,cmd.registration_id).tax_office_query_date_l1


@register(ConvertTaxPaymentRegistration)
class ConvertTaxPaymentRegistrationHandler(CommandHandler):
    # 回填的 status/payment_id 是非 _l1 后缀列，与 SurchargeDeclaration 同例，
    # 不在血缘声明范围；Payment 侧写入由嵌套的 CreatePayment handler 自行声明
    def handle(self, cmd: ConvertTaxPaymentRegistration, db: Any) -> Any:
        begin_immediate(db)
        account_id = cmd.account_id
        registration=load_registration(db,account_id,cmd.registration_id)
        replay=_conversion_replay(cmd,db)
        if replay is not None:return replay

        validate_convert_registration(db,registration)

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
        from models import Payment
        payment=db.get(Payment,payment_id)
        if payment is None or payment.account_id!=account_id or payment.tax_declaration_id!=registration.declaration_id:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'转正实际付款与明确原申报版本不一致，整笔回滚。'})
        registration.status = "converted"
        registration.payment_id = payment_id
        db.flush()

        return _convert_result(db, account_id, registration, payment_id)
