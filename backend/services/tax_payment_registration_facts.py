"""税款登记的真实来源、订正与转正校验，供写入和效果契约共用。"""
from typing import Any
from decimal import ROUND_HALF_UP

from errors import BusinessError, ErrorCode
from models_finance import TaxPaymentRegistration
from services.tax_declaration_versions import (
    DECLARATION_MODELS, active_declaration, require_declaration_reference, request_digest,
)
from utils import _d, Q2


VERIFIABLE_FIELDS = (
    "declared_amount_l1",
    "tax_office_query_date_l1",
    "personal_payment_date_l1",
    "payer_name_l1",
    "source_evidence",
    "declared_source_evidence",
    "declared_date",
)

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

def _registration_digest(cmd):
    fields=('tax_type','tax_period','declaration_id','amount_l1','declared_amount_l1','tax_office_query_date_l1',
            'personal_payment_date_l1','payer_name_l1','source_evidence','declared_source_evidence','declared_date','idempotency_key')
    return request_digest({field:getattr(cmd,field) for field in fields})

def _registration_payload_matches(registration: TaxPaymentRegistration,
                                  cmd: Any) -> bool:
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

def load_registration(db,account_id,registration_id):
    row=db.query(TaxPaymentRegistration).filter_by(account_id=account_id,id=registration_id).one_or_none()
    if row is None:
        raise BusinessError(code=ErrorCode.TAX_PAYMENT_REGISTRATION_NOT_FOUND,data={'registration_id':registration_id})
    return row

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
