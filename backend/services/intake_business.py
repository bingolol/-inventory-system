"""已确认事实到既有业务命令的编排；不提交事务，不根据票面猜测交付或支付。"""
import hashlib
import json
from datetime import date
from decimal import Decimal
from sqlalchemy import func
import models
from models_finance import AccountMove, AccountPeriod, LedgerAccount
from schemas.intake_business import (BusinessFacts, asks_input_tax_deducted,
                                     assert_settlement_matches_kind,
                                     missing_fact_fields, FACT_LABELS)
from schemas.intake import missing_posting_fields
from domain.line_tax import resolve_line_tax, summary_tax_rate
from errors import BusinessError, ErrorCode
from services.taxpayer_history import resolve_identity_record
from utils import Q2
from utils.price import line_amount_from, ROUND_HALF_UP
from enums import (INTAKE_EXCLUDED_EXPENSE_CATEGORIES, INTAKE_EXPENSE_PURPOSE_VALUES,
                   INTAKE_FIXED_ASSET_PURPOSE_VALUES, INTAKE_SALE_PURPOSE_VALUES,
                   PURCHASE_PURPOSE_VALUES)
from operation_result import EntityType


def input_tax_deductible(db, account_id, intake, facts):
    """这张票的进项税是否可能抵扣：专用发票，且账本在业务日期是一般纳税人。

    事实还不够判定（业务类型、实际日期未定）或业务日期的身份无法确定时返回 False：
    不可能或判定不了的抵扣不向用户追问。身份问题不在这里下结论，预演时由
    validate_business 的身份解析照常报出。
    """
    if not asks_input_tax_deducted(facts) or intake.invoice_type != 'special':
        return False
    actual_date = facts.get('actual_date')
    if not actual_date:
        return False
    account = db.get(models.Account, account_id)
    try:
        identity = resolve_identity_record(db, account, date.fromisoformat(str(actual_date)[:10]))
    except BusinessError as error:
        if error.code is ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED:
            return False
        raise
    return identity['taxpayer_type_l3'] == 'general'


def intake_tax_rate(intake, business):
    """入账用的整票税率：票面给了单税率摘要就用它，否则由已确认的明细行税率汇总。"""
    if intake.tax_rate is not None:
        return intake.tax_rate
    return summary_tax_rate([item.tax_rate for item in business.items or []])


def booking_facts(facts, business):
    """下游自动建单与记凭证按字典读取的入账事实。

    用户确认的事实原样带上，再加进系统按身份与票种定下的进项抵扣事实
    （validate_business 已把不可能抵扣的定为 False）——它们不写回用户确认的事实，
    只在入账时按业务日期的身份解析一次。
    """
    return {**facts, 'input_tax_deducted': business.input_tax_deducted}


def business_face_fields(intake, facts):
    """恢复查询和正式预演共用票面必填口径，业务类型未定时暂不追问整票税率。"""
    if facts.get("business_kind") == EntityType.EXPENSE.value and facts.get("has_invoice") is False:
        return []
    line_rates = bool(facts.get("items")) if facts.get("business_kind") else None
    return missing_posting_fields(intake, line_rates=line_rates)


def validate_business(db, account_id, intake, facts):
    deductible = input_tax_deductible(db, account_id, intake, facts)
    missing = missing_fact_fields(facts, deductible)
    if missing:
        raise BusinessError(code=ErrorCode.INTAKE_FACTS_INCOMPLETE, data={'fields': '、'.join(FACT_LABELS[key] for key in missing), 'missing_fields': missing})
    has_invoice = facts.get('business_kind') != EntityType.EXPENSE.value or facts.get('has_invoice')
    missing_face_fields = business_face_fields(intake, facts)
    if has_invoice and missing_face_fields:
        raise BusinessError(
            code=ErrorCode.INTAKE_FACE_INCOMPLETE,
            data={'fields': '、'.join(missing_face_fields), 'missing_fields': missing_face_fields},
        )
    f = BusinessFacts.model_validate(facts)
    if asks_input_tax_deducted(facts) and not deductible and f.input_tax_deducted is None:
        # 不可能抵扣的票（小规模纳税人，或不是专用发票）：抵扣事实由身份与票种定为「未抵扣」
        f.input_tax_deducted = False
    if not f.delivery_completed:
        raise BusinessError(code=ErrorCode.INTAKE_DELIVERY_PENDING)
    if f.business_kind == 'purchase' and (intake.direction != 'in' or f.purpose not in PURCHASE_PURPOSE_VALUES):
        raise BusinessError(code=ErrorCode.INTAKE_PURPOSE_INVALID)
    if f.business_kind == 'sale' and (intake.direction != 'out' or f.purpose not in INTAKE_SALE_PURPOSE_VALUES):
        raise BusinessError(code=ErrorCode.INTAKE_PURPOSE_INVALID)
    if f.business_kind == EntityType.FIXED_ASSET.value and (intake.direction != 'in' or f.purpose not in INTAKE_FIXED_ASSET_PURPOSE_VALUES):
        raise BusinessError(code=ErrorCode.INTAKE_PURPOSE_INVALID)
    if has_invoice and (f.amount_with_tax != intake.amount_with_tax or f.tax_amount != intake.tax_amount):
        raise BusinessError(code=ErrorCode.INTAKE_AMOUNT_CONFLICT)
    if f.tax_amount >= f.amount_with_tax:
        raise BusinessError(code=ErrorCode.INTAKE_AMOUNT_CONFLICT)
    # 明细单价为含税口径：各行含税合计必须等于价税合计，与票面习惯一致
    if f.business_kind in ('purchase', 'sale') and sum(line_amount_from(it.quantity, it.unit_price) for it in f.items) != f.amount_with_tax:
        raise BusinessError(code=ErrorCode.INTAKE_AMOUNT_CONFLICT)
    if f.business_kind in ('purchase', 'sale') and f.items:
        raw_line_taxes = [item.tax_amount for item in f.items]
        resolved_line_taxes = [
            resolve_line_tax(
                item.tax_amount,
                line_count=len(f.items),
                header_tax=f.tax_amount,
                line_index=index,
            )
            for index, item in enumerate(f.items, start=1)
        ]
        if any(value is not None for value in raw_line_taxes):
            line_tax_sum = sum(resolved_line_taxes, Decimal('0')).quantize(Q2, rounding=ROUND_HALF_UP)
            if line_tax_sum != f.tax_amount.quantize(Q2, rounding=ROUND_HALF_UP):
                raise BusinessError(
                    code=ErrorCode.INTAKE_LINE_TAX_CONFLICT,
                    data={'reason': '行税额合计与整票税额不一致，请核对票面逐行税额'},
                )
    if f.business_kind != EntityType.EXPENSE.value:
        partner_model = models.Customer if f.business_kind == 'sale' else models.Supplier
        partner = db.query(partner_model).filter_by(id=f.partner_id, account_id=account_id).first()
        if not partner or partner.name != intake.counterparty_name:
            raise BusinessError(code=ErrorCode.INTAKE_PARTNER_INVALID)
    elif (f.purpose not in INTAKE_EXPENSE_PURPOSE_VALUES or (has_invoice and f.input_tax_deducted) or
          f.expense_category in INTAKE_EXCLUDED_EXPENSE_CATEGORIES or
          (has_invoice and intake.direction != 'in') or (not has_invoice and f.tax_amount != 0)):
        raise BusinessError(code=ErrorCode.INTAKE_PURPOSE_INVALID)
    for item in (f.items or []) if f.business_kind in ('purchase', 'sale') else []:
        product = db.query(models.Product).filter_by(id=item.product_id, account_id=account_id).first()
        expected_inventory = f.purpose != 'service'
        if not product or product.track_inventory_l3 != expected_inventory:
            track_hint = '管理库存（track_inventory=true）' if expected_inventory else '不管理库存（track_inventory=false）'
            reason = (f'当前账本缺少编号 {item.product_id} 的产品' if not product else
                      f'产品“{product.name}”的库存管理设置与用途“{f.purpose}”不符，应选{track_hint}的产品')
            raise BusinessError(
                code=ErrorCode.INTAKE_PRODUCT_INVALID,
                data={
                    'reason': reason,
                    'product_id': item.product_id,
                    'purpose': f.purpose,
                    'expected_track_inventory': expected_inventory,
                },
            )
    account = db.get(models.Account, account_id)
    identity = (resolve_identity_record(db, account, f.actual_date)
                if f.business_kind in ('sale', 'purchase', EntityType.FIXED_ASSET.value) else None)
    if f.business_kind in ('purchase', EntityType.FIXED_ASSET.value) and f.input_tax_deducted and (identity['taxpayer_type_l3'] != 'general' or intake.invoice_type != 'special'):
        raise BusinessError(code=ErrorCode.INTAKE_VAT_INVALID)
    if f.business_kind in ('purchase', EntityType.FIXED_ASSET.value) and f.input_tax_deducted and f.input_tax_deduction_date < intake.issue_date.date():
        raise BusinessError(code=ErrorCode.INTAKE_VAT_INVALID)
    assert_settlement_matches_kind(facts)
    if f.settlement != 'unpaid':
        if f.settlement_date < f.actual_date:
            raise BusinessError(code=ErrorCode.INTAKE_SETTLEMENT_INVALID, data={'reason': '付款早于交付，涉及预付款，请保留事实并单独核对预付业务'})
        if f.settlement_amount > f.amount_with_tax:
            raise BusinessError(code=ErrorCode.INTAKE_SETTLEMENT_INVALID, data={'reason': '本次收付款不能超过该笔业务金额'})
        if f.settlement == 'company' and not db.query(models.BankAccount).filter_by(
                id=f.bank_account_id, account_id=account_id).first():
            raise BusinessError(code=ErrorCode.INTAKE_SETTLEMENT_INVALID, data={'reason': '请明确选择当前账本的公司银行账户'})
    return f


def fingerprint(db, account_id, intake, row):
    """预演后事实、票面、政策或库存/银行状态变化必须重新核对。"""
    data = {'revision': row.revision, 'facts': row.facts,
        'intake': {c.name: getattr(intake, c.name) for c in intake.__table__.columns
                   if c.name not in ('updated_at', 'created_at')}, 'dependencies': {}}
    for model in (models.Account, models.Product, models.Supplier, models.Customer, models.Inventory, models.BankAccount, models.TaxpayerTypeHistory):
        query = db.query(model)
        query = query.filter(model.id == account_id) if model == models.Account else query.filter(model.account_id == account_id)
        data['dependencies'][model.__tablename__] = [
            {c.name: getattr(obj, c.name) for c in model.__table__.columns} for obj in query.order_by(model.id)]
    data['last_move'] = last_move_id(db, account_id)
    from services.general_ledger_identity import get_existing_ledger_id
    ledger_id = get_existing_ledger_id(db, account_id)
    data['periods'] = [{c.name: getattr(period, c.name) for c in AccountPeriod.__table__.columns}
        for period in db.query(AccountPeriod).filter(AccountPeriod.ledger_id == ledger_id).order_by(AccountPeriod.id)]
    return hashlib.sha256(json.dumps(data, default=str, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def account_moves(db, account_id):
    from services.general_ledger_identity import get_existing_ledger_id
    return db.query(AccountMove).filter(AccountMove.ledger_id == get_existing_ledger_id(db, account_id))


def last_move_id(db, account_id):
    return account_moves(db, account_id).with_entities(func.max(AccountMove.id)).scalar() or 0


def voucher_summary(db, account_id, after_id=0, include_ids=False):
    moves = account_moves(db, account_id).filter(AccountMove.id > after_id).order_by(AccountMove.id).all()
    result = []
    for move in moves:
        entry = {'date': move.date_l1.isoformat(), 'source_model': move.source_type,
            'lines': [{'account_code': db.get(LedgerAccount, line.ledger_account_id).code,
                       'debit': str(line.debit_l2.quantize(Q2, rounding=ROUND_HALF_UP)), 'credit': str(line.credit_l2.quantize(Q2, rounding=ROUND_HALF_UP))}
                      for line in move.line_ids]}
        if include_ids:
            entry.update(id=move.id, name=move.name, source_id=move.source_id)
        result.append(entry)
    return result


def authorized_preview_stamp(db, account_id) -> str:
    """现有资料事实指纹之外，绑定实际调用人、会话、成员授予和恢复批次。"""
    import hashlib
    import json
    from ledger_authority import require_authorized_ledger

    scope = require_authorized_ledger(db, account_id=account_id)
    identity = (scope.account_id, scope.ledger_uid, scope.workspace_id, scope.instance_id,
        scope.restore_epoch, scope.lifecycle_revision, scope.authenticated_user_id, scope.session_kind,
        scope.session_uid, scope.membership_generation)
    return hashlib.sha256(json.dumps(identity, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()
