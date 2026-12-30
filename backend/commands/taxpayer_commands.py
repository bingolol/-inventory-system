"""纳税人身份 Command + Handler

身份是按日分段的：一次变更会让「从生效日起」的每个期间按新身份解析。
所以这条命令改的不是某笔业务，而是整本账后续所有期间的口径——写入必须走
命令层（确认闸 + 审计日志），并拦住「改到已申报期间之前」这种会让已申报
税额口径悄悄漂移的操作。
"""

from datetime import date, datetime
from schemas.account import AccountUpdate
from typing import Any

import models
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register, dispatch
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from commands.confirmation import ConfirmationDecl
from commands.impact_taxpayer_identity import ACCOUNT_TAX_PROFILE_IMPACT,TAXPAYER_IDENTITY_IMPACT
from enums import ACCOUNT_SETUP_TAXPAYER_TYPES
from errors import BusinessError, ErrorCode
from services.taxpayer_history import record_type_change, recorded_taxpayer_type, validate_identity_change
from utils.dataclass_compat import dataclass

# 操作日志的实体类型：身份不是业务单据，用独立取值与单据类日志区分开
LOG_ENTITY_TYPE = "taxpayer_identity"

_TYPE_LABELS = {"small_scale": "小规模纳税人", "general": "一般纳税人"}


def _parse_effective_date(raw: Any) -> date:
    """生效日期只接受日级；缺值、只到月份、格式不对都在写库前拒绝。"""
    if not raw:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "生效日期必填（YYYY-MM-DD，必须写明具体生效日）",
                  "field": "effective_date"},
            ai_instruction="STOP_RETRYING. 生效日期必须具体到日，不要用月份或今天顶替。",
        )
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = str(raw).strip()
    if len(text) == 7:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                "生效日期必须为 YYYY-MM-DD，不接受仅月份 YYYY-MM；"
                "请写明具体生效日，不用 1 号代替"
            ), "field": "effective_date", "value": text},
        )
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                f"生效日期必须为 YYYY-MM-DD（如 2026-06-17），收到：{text}"
            ), "field": "effective_date", "value": text},
        ) from None


def _require_legal_type(cmd: "SwitchTaxpayerType", db: Any) -> None:
    if not cmd.taxpayer_type:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "纳税人类型必填：small_scale（小规模纳税人）或 general（一般纳税人）",
                  "field": "taxpayer_type"},
            ai_instruction="STOP_RETRYING. 先问用户要切换到哪种纳税人身份。",
        )
    if cmd.taxpayer_type not in ACCOUNT_SETUP_TAXPAYER_TYPES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                "纳税人类型必须为小规模纳税人（small_scale）或一般纳税人（general），"
                f"收到 {cmd.taxpayer_type}"
            ), "field": "taxpayer_type", "taxpayer_type": cmd.taxpayer_type},
        )


def _require_effective_date(cmd: "SwitchTaxpayerType", db: Any) -> None:
    _parse_effective_date(cmd.effective_date)


def _require_account_exists(cmd: "SwitchTaxpayerType", db: Any) -> None:
    if db.query(models.Account.id).filter(
            models.Account.id == cmd.account_id).first() is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": cmd.account_id})


def _require_not_before_declared_periods(cmd: "SwitchTaxpayerType", db: Any) -> None:
    """Use the same historical guard as the real web account and correction paths."""
    account = db.query(models.Account).filter_by(id=cmd.account_id).first()
    if account is not None:
        validate_identity_change(db, account, cmd.taxpayer_type, _parse_effective_date(cmd.effective_date), cmd.basis)


def _require_identity_admin(cmd,db):
    from ledger_authority import require_account_admin
    return require_account_admin(db,account_id=cmd.account_id,check_write_intent=True)


@dataclass
class SwitchTaxpayerType(Command):
    business_date_field = NO_BUSINESS_DATE  # 生效日期是身份分界，不是某笔业务的发生日
    taxpayer_type: str = ""
    effective_date: str = ""   # YYYY-MM-DD
    basis: str = ""

    contract = CommandContract(
        impact=TAXPAYER_IDENTITY_IMPACT,
        confirmation=ConfirmationDecl(summary="纳税人身份切换为 {taxpayer_type}，自 {effective_date} 起生效；依据：{basis}"),
        validation=(
            ValidationCheck("actual_tax_identity_admin",_require_identity_admin),
            ValidationCheck("taxpayer_type_legal", _require_legal_type),
            ValidationCheck("effective_date_day_level", _require_effective_date),
            ValidationCheck("account_exists", _require_account_exists),
            ValidationCheck("effective_date_after_declared_periods",
                            _require_not_before_declared_periods),
        ),
        audit=lambda cmd, db, result: () if not result.get("changed") else (
            AuditRecord(
                operation="update",
                entity_type=LOG_ENTITY_TYPE,
                entity_id=cmd.account_id,
                detail=result["audit_detail"],
                business_source={"history_id":result["history_id"],"effective_date":result["effective_date"]},
            ),
        ),
    )


@register(SwitchTaxpayerType)
class SwitchTaxpayerTypeHandler(CommandHandler):
    def handle(self, cmd: SwitchTaxpayerType, db: Any) -> Any:
        effective = _parse_effective_date(cmd.effective_date)
        account = db.query(models.Account).filter(
            models.Account.id == cmd.account_id).one()

        old_type = recorded_taxpayer_type(account)
        basis = cmd.basis.strip()  # shared validation requires actual user-supplied evidence
        row = record_type_change(
            db, account, cmd.taxpayer_type,
            effective_date=effective,
            basis=basis,
        )
        if row is None:
            # 类型没变：不写历史、不改账本，如实回一句「没变更」
            return {"old_type": old_type, "new_type": cmd.taxpayer_type,
                    "effective_date": effective.isoformat(), "changed": False}

        detail = (f"纳税人身份 {_TYPE_LABELS.get(old_type, old_type)} → "
                  f"{_TYPE_LABELS[cmd.taxpayer_type]}，自 {effective.isoformat()} 起生效")
        return {"old_type": old_type, "new_type": cmd.taxpayer_type,
                "effective_date": effective.isoformat(), "changed": True,
                "history_id": row.id, "audit_detail": detail}


def _validate_profile(cmd,db):
    from services.accounts import prepare_account_profile
    return prepare_account_profile(db,cmd.account_id,**cmd.data.model_dump())


def _profile_audit(cmd,db,result):
    if not result['profile_changes']:return ()
    return (AuditRecord('update','account',cmd.account_id,'更新当前账套设置（不倒填历史）',business_source=result['profile_changes']),)


@dataclass(kw_only=True)
class UpdateAccountTaxProfile(Command):
    business_date_field=NO_BUSINESS_DATE  # 仅当前政策/资料；实际身份生效由子命令验证
    data: AccountUpdate
    contract=CommandContract(validation=(ValidationCheck('actual_tax_identity_admin',_require_identity_admin),
                    ValidationCheck('profile_source_and_unsealed_policy',_validate_profile)),audit=_profile_audit,impact=ACCOUNT_TAX_PROFILE_IMPACT)


@register(UpdateAccountTaxProfile)
class UpdateAccountTaxProfileHandler(CommandHandler):
    def handle(self,cmd,db):
        from services.accounts import profile_actual_changes,apply_profile_configuration
        account,_=_validate_profile(cmd,db)
        changes=profile_actual_changes(account,cmd.data)
        def safe(value):
            from decimal import Decimal
            return str(value) if isinstance(value,Decimal) else value
        audit_values={key:{'before':safe(getattr(account,key)),'after':safe(value)} for key,value in changes.items()}
        apply_profile_configuration(db,account,changes)
        switched=None
        if cmd.data.taxpayer_type is not None and cmd.data.taxpayer_type!=account.taxpayer_type_l3:
            switched=dispatch(SwitchTaxpayerType(account_id=cmd.account_id,operator=cmd.operator,taxpayer_type=cmd.data.taxpayer_type,
                    effective_date=cmd.data.effective_date.isoformat(),basis=cmd.data.basis),db)
        return {'account_id':account.id,'profile_changes':audit_values,'identity':switched}


def _validate_confirm(cmd,db):
    from services.taxpayer_history import prepare_identity_confirmation
    return prepare_identity_confirmation(db,cmd.record_id,account_id=cmd.account_id,basis=cmd.basis)


def _validate_correction(cmd,db):
    from services.taxpayer_history import prepare_identity_correction
    return prepare_identity_correction(db,cmd.record_id,account_id=cmd.account_id,effective_date=cmd.effective_date,taxpayer_type=cmd.taxpayer_type,basis=cmd.basis)


def _history_audit(cmd,db,result):
    identity=result.get('record_id',result.get('correction_id'))
    return (AuditRecord('update','taxpayer_identity_history',identity,f'追加真实依据身份版本：{cmd.record_id} → {identity}',
                        business_source={'original_record_id':cmd.record_id,'new_record_id':identity,'effective_date':result.get('effective_date')}),)


@dataclass(kw_only=True)
class ConfirmTaxpayerIdentity(Command):
    business_date_field=NO_BUSINESS_DATE  # 真实身份生效/封存走原记录历史校验
    record_id:int
    basis:str
    contract=CommandContract(validation=(ValidationCheck('actual_tax_identity_admin',_require_identity_admin),
        ValidationCheck('actual_original_evidence_and_effective_date',_validate_confirm)),audit=_history_audit,impact=TAXPAYER_IDENTITY_IMPACT)


@register(ConfirmTaxpayerIdentity)
class ConfirmTaxpayerIdentityHandler(CommandHandler):
    def handle(self,cmd,db):
        from services.taxpayer_history import confirm_identity_record
        row=confirm_identity_record(db,cmd.record_id,account_id=cmd.account_id,basis=cmd.basis)
        account=db.get(models.Account,cmd.account_id)
        return {'record_id':row.id,'superseded_record_id':cmd.record_id,'account_id':row.account_id,'taxpayer_type':row.taxpayer_type_l3,
                'effective_date':row.effective_date.isoformat(),'basis':row.basis,'confirmation_status':row.confirmation_status,
                'confirmed_at':row.confirmed_at.isoformat(),'account_taxpayer_type':account.taxpayer_type_l3}


@dataclass(kw_only=True)
class CorrectTaxpayerIdentity(Command):
    business_date_field=NO_BUSINESS_DATE  # 检查旧和新身份生效实际影响，非任意凭证日期
    record_id:int
    effective_date:date
    taxpayer_type:str
    basis:str
    contract=CommandContract(validation=(ValidationCheck('actual_tax_identity_admin',_require_identity_admin),
        ValidationCheck('same_original_and_new_unsealed_dates',_validate_correction)),audit=_history_audit,impact=TAXPAYER_IDENTITY_IMPACT)


@register(CorrectTaxpayerIdentity)
class CorrectTaxpayerIdentityHandler(CommandHandler):
    def handle(self,cmd,db):
        from services.taxpayer_history import correct_identity_record
        row=correct_identity_record(db,cmd.record_id,account_id=cmd.account_id,effective_date=cmd.effective_date,taxpayer_type=cmd.taxpayer_type,basis=cmd.basis.strip())
        return {'correction_id':row.id,'superseded_record_id':cmd.record_id,'account_id':row.account_id,'taxpayer_type':row.taxpayer_type_l3,
                'effective_date':row.effective_date.isoformat(),'basis':row.basis,'confirmation_status':row.confirmation_status}
