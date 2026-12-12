"""纳税人身份 Command + Handler

身份是按日分段的：一次变更会让「从生效日起」的每个期间按新身份解析。
所以这条命令改的不是某笔业务，而是整本账后续所有期间的口径——写入必须走
命令层（确认闸 + 审计日志），并拦住「改到已申报期间之前」这种会让已申报
税额口径悄悄漂移的操作。
"""

from datetime import date, datetime
from typing import Any, Optional

import models
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from enums import ACCOUNT_SETUP_TAXPAYER_TYPES
from errors import BusinessError, ErrorCode
from services.taxpayer_history import record_type_change, recorded_taxpayer_type
from utils.dataclass_compat import dataclass

# 操作日志的实体类型：身份不是业务单据，用独立取值与单据类日志区分开
LOG_ENTITY_TYPE = "taxpayer_identity"

_TYPE_LABELS = {"small_scale": "小规模纳税人", "general": "一般纳税人"}


def _latest_declared_period_end(db: Any, account_id: int) -> Optional[date]:
    """本账本已固化申报的最晚属期末日（增值税 + 企业所得税取较晚者）。

    申报快照是「提交即固化」的：行存在就代表该属期已按当时的身份口径申报过。
    """
    from models_finance import IncomeTaxDeclaration, VATDeclaration

    latest: Optional[date] = None
    for column in (VATDeclaration.period_end, IncomeTaxDeclaration.period_end):
        row = (db.query(column)
               .filter_by(account_id=account_id)
               .order_by(column.desc())
               .first())
        if row and row[0] and (latest is None or row[0] > latest):
            latest = row[0]
    return latest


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
    """已申报期间的身份口径已按当时身份固化，生效日不能落在其末端之前。"""
    effective = _parse_effective_date(cmd.effective_date)
    latest_declared_end = _latest_declared_period_end(db, cmd.account_id)
    if latest_declared_end is None or effective > latest_declared_end:
        return
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={
            "details": (
                f"生效日期 {effective.isoformat()} 不晚于已申报属期末日 "
                f"{latest_declared_end.isoformat()}：改到这里会让已申报期间的"
                "纳税人身份按新口径重算，已申报税额与重算结果会对不上。"
                "请把生效日改到该属期之后；如果历史申报本身错了，走更正申报。"
            ),
            "field": "effective_date",
            "effective_date": effective.isoformat(),
            "latest_declared_period_end": latest_declared_end.isoformat(),
        },
        ai_instruction=(
            "STOP_RETRYING. 生效日期必须晚于已申报属期末日；"
            "历史申报错了要更正申报，不能靠改身份生效日把口径挪过去。"
        ),
    )


@dataclass
class SwitchTaxpayerType(Command):
    business_date_field = NO_BUSINESS_DATE  # 生效日期是身份分界，不是某笔业务的发生日
    taxpayer_type: str = ""
    effective_date: str = ""   # YYYY-MM-DD
    basis: str = ""

    contract = CommandContract(
        validation=(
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
        basis = (cmd.basis or "").strip() or (
            f"切换纳税人类型（生效日期 {effective.isoformat()}，操作人 {cmd.operator}）")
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
