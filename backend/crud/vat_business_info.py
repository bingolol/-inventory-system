"""增值税业务信息表 CRUD（公告 2026 年第 24 号，2027-01-01 起）

**红线：不给默认值。** 未采集就是 NULL，不默认「非汇总纳税」「内销业务」——
默认值会让缺口看起来像已确认的事实（单一真相源原则 §2.9、G-40）。
"""
from datetime import date
from typing import Any, Optional

from sqlalchemy.orm import Session

import models_finance
from errors import BusinessError, ErrorCode, legal_values_text
from enums import (
    VAT_INFO_BUSINESS_TYPE_VALUES, VAT_INFO_CONSOLIDATION_VALUES,
    VAT_INFO_DECLARATION_TYPE_VALUES, VAT_INFO_FILING_FREQUENCY_VALUES,
    VAT_INFO_FILING_ITEM_VALUES, VAT_INFO_POLICY_TYPE_VALUES,
    VAT_INFO_SPECIAL_TAXPAYER_VALUES,
)
from utils.period import parse_period_bounds


VAT_INFO_FIELDS = (
    "filing_item", "filing_frequency", "declaration_type", "consolidation",
    "taxpayer_qualification", "business_types", "special_taxpayer_types",
    "policy_types", "notes",
)
VAT_INFO_WRITABLE_FIELDS = VAT_INFO_FIELDS + (
    "taxpayer_qualification_effective_from", "taxpayer_qualification_source",
)


def prepare_business_info_payload(period: str, body: dict) -> dict:
    """Validate exactly the self-reported values; missing keys are not changes."""
    if not isinstance(body, dict) or not isinstance(period, str):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "业务信息须为明确属期与字段对象"})
    try:
        parse_period_bounds(period)
    except (TypeError, ValueError) as exc:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "业务信息表所属期格式不合法"}) from exc
    scalar_rules = {
        "filing_item": VAT_INFO_FILING_ITEM_VALUES,
        "filing_frequency": VAT_INFO_FILING_FREQUENCY_VALUES,
        "declaration_type": VAT_INFO_DECLARATION_TYPE_VALUES,
        "consolidation": VAT_INFO_CONSOLIDATION_VALUES,
    }
    for field, allowed in scalar_rules.items():
        value = body.get(field)
        if value is not None and value not in allowed:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
                "details": f"{field} 取值非法：{value!r}；"
                           f"合法值：{legal_values_text(allowed)}"})
    list_rules = {
        "business_types": VAT_INFO_BUSINESS_TYPE_VALUES,
        "special_taxpayer_types": VAT_INFO_SPECIAL_TAXPAYER_VALUES,
        "policy_types": VAT_INFO_POLICY_TYPE_VALUES,
    }
    for field, allowed in list_rules.items():
        value = body.get(field)
        if value is None:
            continue
        if not isinstance(value, list):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
                "details": f"{field} 必须是数组"})
        illegal = [v for v in value if v not in allowed]
        if illegal:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
                "details": f"{field} 含非法取值：{illegal}；"
                           f"合法值：{legal_values_text(allowed)}"})
    payload = {k: v for k, v in body.items() if k in VAT_INFO_FIELDS}
    if "taxpayer_qualification" in body:
        payload["taxpayer_qualification_source"] = "manual"
    if "taxpayer_qualification_effective_from" in body:
        raw = body["taxpayer_qualification_effective_from"]
        try:
            payload["taxpayer_qualification_effective_from"] = date.fromisoformat(raw) if raw else None
        except (TypeError, ValueError) as exc:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "纳税人资格生效日期格式不合法"}) from exc
    return payload


def get_business_info(db: Session, account_id: int, period: str) -> Optional[models_finance.VatBusinessInfo]:
    """取某账本某属期的业务信息表；未采集返回 None（不是空对象）。"""
    return db.query(models_finance.VatBusinessInfo).filter(
        models_finance.VatBusinessInfo.account_id == account_id,
        models_finance.VatBusinessInfo.period == period,
    ).first()


def upsert_business_info(db: Session, account_id: int, period: str,
                         payload: dict[str, Any]) -> models_finance.VatBusinessInfo:
    """录入/更新业务信息表。只写传入的字段，未传的保持原值（不覆盖成默认）。"""
    record = get_business_info(db, account_id, period)
    if record is None:
        record = models_finance.VatBusinessInfo(account_id=account_id, period=period)
        db.add(record)

    # 允许写入的字段白名单：防止调用方塞 account_id/period 等键
    for key in VAT_INFO_WRITABLE_FIELDS:
        if key in payload:
            setattr(record, key, payload[key])

    db.flush()
    return record


def derive_taxpayer_qualification(db: Session, account_id: int,
                                  period_start: date) -> Optional[dict[str, Any]]:
    """从身份历史按属期推导纳税人资格，标明来源。

    返回 None 表示身份历史里查不到（不猜）；查到则返回
    {"value": ..., "source": "derived:taxpayer_type_history"}。
    """
    from services.taxpayer_history import resolve_historical_taxpayer_type
    import models

    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if account is None:
        return None
    try:
        vat_type = resolve_historical_taxpayer_type(db, account, period_start)
    except BusinessError:
        # 身份历史缺记录：这是数据缺口，不拿当前快照顶替（§2.9 禁止跨来源兜底）
        return None
    return {
        "value": vat_type,
        "source": "derived:taxpayer_type_history",
    }
