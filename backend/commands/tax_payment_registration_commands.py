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
from services.tax_payment_registration_facts import (
    _unverified_fields_of,
    _registration_digest, _registration_payload_matches, validate_registration_input,
    load_registration, prepare_registration_correction, validate_convert_registration,
)

from enums import PaymentMethod
from utils.dataclass_compat import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from .base import NO_BUSINESS_DATE, Command, CommandHandler, dispatch, register
from .contract import CommandContract, IdempotencyDecl, ValidationCheck, AuditRecord
from .confirmation import ConfirmationDecl, confirmation_facts_digest
from .impact_tax_evidence import TAX_REGISTRATION_IMPACT
from commands.payment_commands import CreatePayment
from finance_integration import get_existing_ledger_id
from models_finance import AccountMove, TaxPaymentRegistration
from errors import BusinessError, ErrorCode
from lineage import writes
from operation_result import EntityType
from schemas.payment import PaymentCreate
from services.personal_advance_link import get_linked_advance
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from services.tax_declaration_versions import (
    registration_payment_version_matches,
)
from uow import begin_immediate

# 字段级待核登记范围：登记时可缺证的申报/证据字段。
# amount_l1 是登记行的核心事实（建行必填），不在待核范围；
# status/payment_id 由转付款（T2）语义接管，订正不得触碰。

# 订正可填范围 = 待核字段 + 日期关系确认说明。确认说明是关系确认不是缺证字段，
# 不进 unverified_fields 派生（双日期相同或缺证时它无意义，不该把整行拖成待核）。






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








def _reg_audit(cmd,db,result):
    if result.get('idempotent_replay'):
        return []
    data=result.get('registration',result)
    name=type(cmd).__name__
    detail=f'{name}: 缴款登记#{data["id"]}，原申报版本={data.get("declaration_id")}，转付款={result.get("payment_id")}'
    return [AuditRecord('create' if name=='RegisterTaxPayment' else 'update','tax_payment_registration',data['id'],detail,
                        business_source={'registration_id':data['id'],'original_declaration_id':data.get('declaration_id'),'payment_id':result.get('payment_id')})]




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


def _registration_confirmation_stamp(db, cmd):
    """Bind conversion approval to the same ledger's original tax evidence."""
    row = db.query(TaxPaymentRegistration).filter(
        TaxPaymentRegistration.id == cmd.registration_id,
        TaxPaymentRegistration.account_id == cmd.account_id).first()
    if row is None:
        return None
    fields = ("tax_type", "tax_period", "amount_l1", "tax_office_query_date_l1",
              "personal_payment_date_l1", "payer_name_l1", "declaration_id",
              "source_evidence", "declared_source_evidence", "verification_status",
              "date_relation_note", "status")
    return confirmation_facts_digest({name: getattr(row, name, None) for name in fields})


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
        confirmation=ConfirmationDecl(summary='核实转正缴款原登记 #{registration_id}（实际日期、原申报及资金来源已核对）', target_stamp=_registration_confirmation_stamp))

    def replay_if_already_applied(self,db):
        return _conversion_replay(self,db)




def _conversion_replay(cmd,db):
    from models import Payment
    registration=load_registration(db,cmd.account_id,cmd.registration_id)
    if registration.status!='converted':return None
    payment=db.get(Payment,registration.payment_id) if registration.payment_id else None
    if payment is None or payment.account_id!=cmd.account_id or payment.tax_type!=registration.tax_type or payment.tax_period!=registration.tax_period or payment.amount_l1!=registration.amount_l1:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'原转正付款事实或账套不再可核，不自动重入。'})
    if not registration_payment_version_matches(db,registration,payment):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'原登记与实际转正付款的申报版本证据缺失或不一致，请核对历史原件；不自动关联或重入。'})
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
            payment_method=PaymentMethod.PRIVATE_ADVANCE,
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
        if payment is None or payment.account_id!=account_id or not registration_payment_version_matches(db,registration,payment):
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'转正实际付款与明确原申报版本不一致，整笔回滚。'})
        registration.status = "converted"
        registration.payment_id = payment_id
        db.flush()

        return _convert_result(db, account_id, registration, payment_id)
