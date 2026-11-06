"""税款缴款登记 Command — 事实层登记（登记≠过账）

TaxPaymentRegistration：外部缴款事实先登记，凭证与 Payment 由 T2 转付款命令产生，
这里只增改登记行。字段级缺证走 unverified_fields：登记/订正后按「字段是否为空」
重算清单，verification_status 由清单派生（空=verified、非空=pending），
与三张申报表的派生惯例一致。
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Optional

from .base import Command, CommandHandler, register
from crud.base import log_op
from models_finance import TaxPaymentRegistration
from errors import BusinessError, ErrorCode
from lineage import writes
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
        # 幂等：同账本同键重放返回原登记；键已被另一内容占用则拒绝（先例 payments）
        if cmd.idempotency_key:
            existing = db.query(TaxPaymentRegistration).filter(
                TaxPaymentRegistration.account_id == cmd.account_id,
                TaxPaymentRegistration.idempotency_key == cmd.idempotency_key,
            ).first()
            if existing is not None:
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
        unknown = sorted(name for name in changes if name not in VERIFIABLE_FIELDS)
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
