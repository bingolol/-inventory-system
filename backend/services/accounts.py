"""账本设置：名称与纳税人身份变更的业务编排。"""
import logging
from datetime import date
from typing import Optional

from sqlalchemy.orm import Session

import models
from crud.base import log_op, update_account
from enums import URBAN_TAX_RATE_TIER_VALUES
from errors import BusinessError, ErrorCode
from services.taxpayer_history import record_type_change

logger = logging.getLogger("inventory")

_MISSING_FIELD_LABELS = {"effective_date": "生效日期", "basis": "依据"}


def _missing_change_fields(effective_date, basis) -> list[str]:
    missing = []
    if effective_date is None:
        missing.append("effective_date")
    if not (basis or "").strip():
        missing.append("basis")
    return missing


def update_account_profile(db: Session, account_id: int, name: str,
                           taxpayer_type: Optional[str] = None,
                           effective_date: Optional[date] = None,
                           basis: Optional[str] = None,
                           urban_tax_rate_tier: Optional[str] = None):
    """更新账本名称、纳税人身份与城建税档次；改类型必须提供生效日期和依据。

    身份记录由 record_type_change 追加，CRUD 只负责持久化。
    城建税档次是 L3 政策配置，不追溯历史期间，只影响之后读取配置的计算入口。
    """
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id})

    if urban_tax_rate_tier is not None and urban_tax_rate_tier not in URBAN_TAX_RATE_TIER_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"城建税档次不合法：{urban_tax_rate_tier}",
                  "legal_values": list(URBAN_TAX_RATE_TIER_VALUES),
                  "field": "urban_tax_rate_tier"},
        )

    if taxpayer_type is not None and taxpayer_type != account.taxpayer_type_l3:
        missing = _missing_change_fields(effective_date, basis)
        if missing:
            labels = "、".join(_MISSING_FIELD_LABELS[field] for field in missing)
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={
                    "details": f"修改纳税人类型必须提供生效日期和依据；缺少：{labels}",
                    "missing_fields": missing,
                },
            )
        old_type = account.taxpayer_type_l3
        update_account(db, account, name)
        record_type_change(db, account, taxpayer_type,
                           effective_date=effective_date, basis=basis)
        log_op(db, account_id, "update", "account", account_id,
               f"纳税人类型变更: {old_type} -> {taxpayer_type}")
    else:
        if effective_date is not None or (basis or "").strip():
            logger.info("账本 %s 纳税人类型未变化，忽略传入的生效日期和依据", account_id)
        update_account(db, account, name)
    if urban_tax_rate_tier is not None and urban_tax_rate_tier != account.urban_tax_rate_tier_l3:
        old_tier = account.urban_tax_rate_tier_l3
        account.urban_tax_rate_tier_l3 = urban_tax_rate_tier
        log_op(db, account_id, "update", "account", account_id,
               f"城建税档次变更: {old_tier} -> {urban_tax_rate_tier}")
    db.flush()
    return account
