"""账本设置：名称与纳税人身份变更的业务编排。"""
from __future__ import annotations

import logging
from datetime import date
from typing import Optional

from sqlalchemy.orm import Session

import models
from crud.base import log_op, require_explicit_operator, update_account
from enums import (AccountMoveState, ACCOUNT_KIND_INDIVIDUAL_BUSINESS, INDIVIDUAL_CONFIG_FIELD_LABELS,
                   INCOME_TAX_METHOD_VALUES, URBAN_TAX_RATE_TIER_VALUES,
                   VAT_FILING_CYCLE_VALUES)
from errors import BusinessError, ErrorCode
from lineage import writes
from services.taxpayer_history import record_type_change

logger = logging.getLogger("inventory")

_MISSING_FIELD_LABELS = {"effective_date": "生效日期", "basis": "依据"}

# 个体工商户专属配置：输入字段名 → (模型列名, 中文名, 合法值)，只在该类型账本上可写。
_INDIVIDUAL_CONFIG = {
    field: (f"{field}_l3", INDIVIDUAL_CONFIG_FIELD_LABELS[field], legal_values)
    for field, legal_values in (("income_tax_method", INCOME_TAX_METHOD_VALUES),
                                ("vat_filing_cycle", VAT_FILING_CYCLE_VALUES))
}


def _missing_change_fields(effective_date, basis) -> list[str]:
    missing = []
    if effective_date is None:
        missing.append("effective_date")
    if not (basis or "").strip():
        missing.append("basis")
    return missing


def _require_cycle_initial_only(db: Session, account, value: str | None) -> None:
    """单列无生效日期历史，只允许无业务、无申报证据时明确建立配置。"""
    if value is None or value == account.vat_filing_cycle_l3:
        return
    from models_finance import (AccountMove, AccountPeriod, VATDeclaration, SurchargeDeclaration, TaxPaymentRegistration)
    from models_tax_evidence import HistoricalTaxEvidence
    from services.general_ledger_identity import get_existing_ledger
    ledger = get_existing_ledger(db, account.id)
    has_ledger_history = ledger is not None and (
        db.query(AccountMove.id).filter(AccountMove.ledger_id == ledger.id).first()
        or db.query(AccountPeriod.id).filter(AccountPeriod.ledger_id == ledger.id).first())
    has_source_history = any(db.query(model.id).filter(model.account_id == account.id).first()
                             for model in (models.Invoice, models.SaleOrder, models.PurchaseOrder,
                                           models.Payment, models.OpeningBalance, VATDeclaration,
                                           SurchargeDeclaration, TaxPaymentRegistration, HistoricalTaxEvidence))
    if has_ledger_history or has_source_history:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": "已有账务或税务历史；当前单列配置不能记录周期变更生效日。"
                       "请核对税务机关确认证据，不允许覆盖历史周期。",
            "field": "vat_filing_cycle",
        })


def _require_unversioned_tax_config_no_seals(db,account,field,value):
    column=f'{field}_l3'
    if value is None or value==getattr(account,column): return
    from models_finance import VATDeclaration,IncomeTaxDeclaration,SurchargeDeclaration,AccountPeriod,AccountMove
    from models_tax_evidence import HistoricalTaxEvidence
    from services.general_ledger_identity import get_existing_ledger
    from services.accounting_periods import is_period_closed
    from operation_result import EntityType
    has_tax_history=any(db.query(model.id).filter_by(account_id=account.id).first() for model in
                         (VATDeclaration,IncomeTaxDeclaration,SurchargeDeclaration,HistoricalTaxEvidence))
    ledger=get_existing_ledger(db,account.id)
    dates=set()
    if ledger is not None:
        dates={row[0] for row in db.query(AccountPeriod.date_end).filter_by(ledger_id=ledger.id).all() if row[0] is not None}
        dates.update(item[0] for item in db.query(AccountMove.date_l1).filter_by(ledger_id=ledger.id,source_type=EntityType.PERIOD_CLOSE.value,state=AccountMoveState.POSTED,is_reversal=False).all() if item[0])
    if has_tax_history or any(is_period_closed(db,account.id,when) for when in dates):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'已有真实税务或关期历史；此配置尚无有效期版本，不能普通改值重算旧期。未来变更须明确主管依据和生效期正式追加。','field':field})


def prepare_account_profile(db,account_id,name,*,taxpayer_type=None,effective_date=None,basis=None,
                            urban_tax_rate_tier=None,income_tax_method=None,vat_filing_cycle=None,employee_count=None,total_assets=None):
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

    individual_config = {"income_tax_method": income_tax_method,
                         "vat_filing_cycle": vat_filing_cycle}
    provided = {field: value for field, value in individual_config.items() if value is not None}
    if provided and account.type != ACCOUNT_KIND_INDIVIDUAL_BUSINESS:
        labels = "、".join(_INDIVIDUAL_CONFIG[field][1] for field in provided)
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"{labels}只适用于个体工商户账本；当前账本不是个体工商户",
                  "fields": list(provided)},
        )
    for field, value in provided.items():
        column, label, legal_values = _INDIVIDUAL_CONFIG[field]
        if value not in legal_values:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"{label}不合法：{value}",
                      "legal_values": list(legal_values),
                      "field": field},
            )

    _require_cycle_initial_only(db, account, vat_filing_cycle)
    _require_unversioned_tax_config_no_seals(db,account,'urban_tax_rate_tier',urban_tax_rate_tier)
    _require_unversioned_tax_config_no_seals(db,account,'income_tax_method',income_tax_method)

    if taxpayer_type is not None and taxpayer_type != account.taxpayer_type_l3:
        missing=_missing_change_fields(effective_date,basis)
        if missing:
            labels='、'.join(_MISSING_FIELD_LABELS[field] for field in missing)
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':f'修改纳税人类型必须提供生效日期和依据；缺少：{labels}','missing_fields':missing})
        from services.taxpayer_history import validate_identity_change
        validate_identity_change(db,account,taxpayer_type,effective_date,basis)
    return account,provided


@writes(models.Account.vat_filing_cycle_l3)
@writes(models.Account.urban_tax_rate_tier_l3)
@writes(models.Account.employee_count_l3)
@writes(models.Account.total_assets_l3)
def update_account_profile(db: Session, account_id: int, name: str,
                           taxpayer_type: Optional[str] = None,
                           effective_date: Optional[date] = None,
                           basis: Optional[str] = None,
                           urban_tax_rate_tier: Optional[str] = None,
                           income_tax_method: Optional[str] = None,
                           vat_filing_cycle: Optional[str] = None,
                           employee_count: Optional[int] = None,
                           total_assets=None, *, operator: str):
    """更新账本名称、纳税人身份、城建税档次与个体工商户配置；改类型必须提供生效日期和依据。

    身份记录由 record_type_change 追加，CRUD 只负责持久化。
    城建税档次是 L3 政策配置，不追溯历史期间，只影响之后读取配置的计算入口。
    经营所得征收方式与增值税申报周期只在个体工商户账本上可写，其他账本传值即拒。
    """
    require_explicit_operator(operator)
    # Account policy changes and the actual identity history check share the
    # same transaction; a concurrent filing or close must not race the decision.
    from uow import begin_immediate
    begin_immediate(db)
    account,provided=prepare_account_profile(db,account_id,name,taxpayer_type=taxpayer_type,effective_date=effective_date,basis=basis,
        urban_tax_rate_tier=urban_tax_rate_tier,income_tax_method=income_tax_method,vat_filing_cycle=vat_filing_cycle,employee_count=employee_count,total_assets=total_assets)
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
               f"纳税人类型变更: {old_type} -> {taxpayer_type}", operator=operator)
    else:
        if effective_date is not None or (basis or "").strip():
            logger.info("账本 %s 纳税人类型未变化，忽略传入的生效日期和依据", account_id)
        update_account(db, account, name)
    if urban_tax_rate_tier is not None and urban_tax_rate_tier != account.urban_tax_rate_tier_l3:
        old_tier = account.urban_tax_rate_tier_l3
        account.urban_tax_rate_tier_l3 = urban_tax_rate_tier
        log_op(db, account_id, "update", "account", account_id,
               f"城建税档次变更: {old_tier} -> {urban_tax_rate_tier}", operator=operator)
    for field, value in provided.items():
        column, label, _ = _INDIVIDUAL_CONFIG[field]
        old_value = getattr(account, column)
        if value == old_value:
            continue
        setattr(account, column, value)
        log_op(db, account_id, "update", "account", account_id,
               f"{label}变更: {old_value} -> {value}", operator=operator)
    # GT-D10：小型微利两项法定条件的采集值；只写显式传入的项，缺值保持 NULL
    for column, label, value in (
        ("employee_count_l3", "从业人数", employee_count),
        ("total_assets_l3", "资产总额", total_assets),
    ):
        if value is None:
            continue
        old_value = getattr(account, column)
        if value == old_value:
            continue
        setattr(account, column, value)
        log_op(db, account_id, "update", "account", account_id,
               f"{label}变更: {old_value} -> {value}", operator=operator)
    db.flush()
    return account


def profile_actual_changes(account,data):
    values={'name':data.name,'urban_tax_rate_tier_l3':data.urban_tax_rate_tier,'income_tax_method_l3':data.income_tax_method,
            'vat_filing_cycle_l3':data.vat_filing_cycle,'employee_count_l3':data.employee_count,'total_assets_l3':data.total_assets}
    return {key:value for key,value in values.items() if value is not None and getattr(account,key)!=value}


def apply_profile_configuration(db,account,changes):
    """Only the parent command's own validated configuration effects; never identity/history or audit itself."""
    for name,value in changes.items():setattr(account,name,value)
    db.flush()
    return account
