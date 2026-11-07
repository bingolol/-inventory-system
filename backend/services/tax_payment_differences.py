"""税款缴款差异汇总 — 申报 / 正式缴款 / 缴款登记三口径并列，只展示不调平（票 #289）。

三个金额各自保留来源与日期，允许暂时不一致：
- declared_amount：申报快照缴款基准（declared_amount_for 口径：vat 实际申报数优先、
  缺证回落系统建议值；附加税按合计；所得税按第 32 行）。
- paid_amount：正式缴款净额（tax_paid_amount 口径，红冲负数为反向记录）。
- registered_amount：缴款登记行合计（status=registered；已转付款的登记行已计入
  正式缴款，不再重复计入，同一笔钱不出现两遍）。
difference = declared_amount −（paid_amount + registered_amount）；缺申报快照时
difference 保持 None，不当作 0。本模块只读：不生成凭证、不退税、不抵减下期。
"""
from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

import models
from commands.cash_commands import TAX_TYPE_LABELS
from crud.finance.tax_declarations import declared_amount_for, tax_paid_amount
from models_finance import (
    IncomeTaxDeclaration, SurchargeDeclaration, TaxPaymentRegistration, VATDeclaration,
)
from services.report_contract import format_amount
from utils import Q2, _d
from utils.period import tax_period_bounds
from utils.price import ROUND_HALF_UP

DECLARATION_TABLES = {
    'vat': VATDeclaration,
    'surcharge': SurchargeDeclaration,
    'income_tax': IncomeTaxDeclaration,
}

STATUS_LABELS = {
    'matched': '申报与实缴一致',
    'unmatched': '申报与实缴未匹配',
    'declared_unpaid': '已申报无缴款',
    'payment_without_declaration': '有缴款无申报快照',
}

DIFFERENCE_NOTES = (
    '三个口径并列：申报快照（declared_amount_for 口径）、正式缴款（tax_paid_amount 口径）、'
    '缴款登记行（status=registered 合计，登记≠过账）。',
    '差额 = 申报 −（正式缴款 + 未转付款登记）；登记转付款后计入正式缴款，同一笔缴款不重复计算。',
    '正差额表示申报大于实缴合计，负差额表示实缴合计大于申报；只展示差额来源，'
    '不自动补税、退税或抵减下期。',
    '缺申报快照时申报侧保持未知（不是 0），差异原因确认前不推定少缴或多缴。',
    '小企业资产负债表「应交税费」项目可以反映未交或多交税费；具体差异需结合事实判断。',
)


def _tax_type_label(tax_type: str) -> str:
    return TAX_TYPE_LABELS.get(tax_type, tax_type)


def _q2(value: Decimal) -> Decimal:
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _declared_fact(db: Session, account_id: int, tax_type: str, period: str) -> dict | None:
    """申报快照侧事实：快照 id、缴款基准、基准依据与申报日期；未申报返回 None。"""
    snapshot_id, declared = declared_amount_for(db, account_id, tax_type, period)
    if snapshot_id is None:
        return None
    basis = '申报快照'
    if tax_type == 'vat':
        row = db.query(VATDeclaration).filter(
            VATDeclaration.account_id == account_id,
            VATDeclaration.period == period,
        ).first()
        if row is not None and row.declared_vat_l1 is None:
            basis = '缺证回落系统建议值'
    declared_at = None
    table = DECLARATION_TABLES.get(tax_type)
    if table is not None:
        row = db.query(table).filter(table.account_id == account_id, table.period == period).first()
        declared_at = row.declared_at.date() if row is not None and row.declared_at else None
    return {'snapshot_id': snapshot_id, 'basis': basis, 'declared_date': declared_at,
            'amount': _q2(declared)}


def _paid_entries(db: Session, account_id: int, tax_type: str, period: str) -> list[dict]:
    rows = db.query(models.Payment).filter(
        models.Payment.account_id == account_id,
        models.Payment.payment_type == 'tax',
        models.Payment.tax_type == tax_type,
        models.Payment.tax_period == period,
    ).order_by(models.Payment.id).all()
    return [{'payment_id': row.id, 'payment_date': row.payment_date_l1.date(),
             'amount': _q2(row.amount_l1)} for row in rows]


def _registered_entries(db: Session, account_id: int, tax_type: str, period: str) -> list[dict]:
    rows = db.query(TaxPaymentRegistration).filter(
        TaxPaymentRegistration.account_id == account_id,
        TaxPaymentRegistration.tax_type == tax_type,
        TaxPaymentRegistration.tax_period == period,
        TaxPaymentRegistration.status == 'registered',
    ).order_by(TaxPaymentRegistration.id).all()
    return [{
        'registration_id': row.id,
        'amount': _q2(row.amount_l1),
        'tax_office_query_date': row.tax_office_query_date_l1,
        'personal_payment_date': row.personal_payment_date_l1,
        'payer_name': row.payer_name_l1,
        'verification_status': row.verification_status,
        'date_relation_status': row.date_relation_status,
    } for row in rows]


def collect_tax_payment_differences(db: Session, account_id: int) -> list[dict]:
    """全账本扫描申报三表、正式缴款与缴款登记，按（税种, 属期）并列三口径。"""
    keys: set[tuple[str, str]] = set()
    for period, in db.query(VATDeclaration.period).filter(
            VATDeclaration.account_id == account_id).distinct():
        keys.add(('vat', period))
    for period, in db.query(SurchargeDeclaration.period).filter(
            SurchargeDeclaration.account_id == account_id).distinct():
        keys.add(('surcharge', period))
    for period, in db.query(IncomeTaxDeclaration.period).filter(
            IncomeTaxDeclaration.account_id == account_id).distinct():
        keys.add(('income_tax', period))
    for tax_type, tax_period in db.query(
            models.Payment.tax_type, models.Payment.tax_period).filter(
            models.Payment.account_id == account_id,
            models.Payment.payment_type == 'tax',
            models.Payment.tax_type.isnot(None),
            models.Payment.tax_period.isnot(None)).distinct():
        keys.add((tax_type, tax_period))
    for tax_type, tax_period in db.query(
            TaxPaymentRegistration.tax_type, TaxPaymentRegistration.tax_period).filter(
            TaxPaymentRegistration.account_id == account_id).distinct():
        keys.add((tax_type, tax_period))

    rows = []
    for tax_type, period in sorted(keys):
        declared = _declared_fact(db, account_id, tax_type, period)
        paid_source = _paid_entries(db, account_id, tax_type, period)
        registered_source = _registered_entries(db, account_id, tax_type, period)
        paid = sum((entry['amount'] for entry in paid_source), Decimal('0.00'))
        registered_total = sum((entry['amount'] for entry in registered_source), Decimal('0.00'))
        if declared is None and not paid_source and not registered_source:
            continue
        total_paid = paid + registered_total
        difference = (declared['amount'] - total_paid).quantize(Q2, rounding=ROUND_HALF_UP) \
            if declared is not None else None
        if declared is None:
            status = 'payment_without_declaration'
        elif difference == 0:
            status = 'matched'
        elif total_paid == 0:
            status = 'declared_unpaid'
        else:
            status = 'unmatched'
        rows.append({
            'tax_type': tax_type,
            'tax_type_label': _tax_type_label(tax_type),
            'period': period,
            'declared_amount': declared['amount'] if declared is not None else None,
            'paid_amount': paid,
            'registered_amount': registered_total,
            'total_paid_amount': total_paid,
            'difference': difference,
            'status': status,
            'status_label': STATUS_LABELS[status],
            'declared_source': ({'snapshot_id': declared['snapshot_id'], 'basis': declared['basis'],
                                 'declared_date': declared['declared_date']} if declared is not None else None),
            'paid_source': paid_source,
            'registered_source': registered_source,
        })
    return rows


def payment_differences_view(db: Session, account_id: int) -> dict:
    """差异汇总视图：rows + counts + notes；只读，不调平。"""
    rows = collect_tax_payment_differences(db, account_id)
    counts = {key: 0 for key in ('rows', 'matched', 'unmatched', 'declared_unpaid',
                                 'payment_without_declaration')}
    for row in rows:
        counts[row['status']] += 1
    counts['rows'] = len(rows)
    return {'rows': rows, 'counts': counts, 'notes': list(DIFFERENCE_NOTES)}


def _row_explanation(row: dict) -> str:
    if row['status'] == 'payment_without_declaration':
        return '有缴款或登记，但缺同属期申报快照，差额未知；缺证不当作 0。'
    if row['status'] == 'declared_unpaid':
        return '有申报快照、尚无任何缴款或登记；是否已缴需核对电子税务局，不当作已缴清。'
    declared = format_amount(row['declared_amount'])
    paid = format_amount(row['total_paid_amount'])
    return (f'申报 {declared}，实缴合计（正式缴款 + 登记）{paid}；'
            '原因确认前只展示，不自动补税、退税或抵减。')


def tax_payment_mismatch_for_window(db: Session, account_id: int,
                                    period_start: date, period_end: date) -> dict:
    """申报与缴款未匹配提示（桥差形状）：columns/differences/notes，只展示不推定。

    供报表预检与照填清单共用：属期与报表窗口有交集的申报快照、正式缴款和缴款
    登记并列合计；申报与实缴合计对不上时 has_mismatch=True。只列差额来源，
    不改报表数字、不推定少缴或多缴。
    """
    rows = []
    for row in collect_tax_payment_differences(db, account_id):
        bounds = tax_period_bounds(row['period'])
        if bounds is None:
            continue
        start, end = bounds
        if start <= period_end and end >= period_start:
            rows.append(row)

    declared_known = any(row['declared_amount'] is not None for row in rows)
    declared_total = sum((row['declared_amount'] for row in rows
                          if row['declared_amount'] is not None), Decimal('0.00'))
    paid_total = sum((row['paid_amount'] for row in rows), Decimal('0.00'))
    registered_total = sum((row['registered_amount'] for row in rows), Decimal('0.00'))
    unmatched = [row for row in rows if row['status'] != 'matched']

    snapshot_ids = sorted(row['declared_source']['snapshot_id'] for row in rows
                          if row['declared_source'] is not None)
    payment_ids = sorted(entry['payment_id'] for row in rows for entry in row['paid_source'])
    registration_ids = sorted(entry['registration_id'] for row in rows
                              for entry in row['registered_source'])
    columns = [
        {'key': 'declared', 'label': '申报快照应缴合计（窗口内各属期）',
         'amount': format_amount(declared_total) if declared_known else None,
         'source': ('申报快照 #' + ','.join(str(i) for i in snapshot_ids)) if snapshot_ids else '窗口内无申报快照',
         'note': 'declared_amount_for 口径；缺快照保持未知，不当作 0'},
        {'key': 'paid', 'label': '正式缴款合计',
         'amount': format_amount(paid_total),
         'source': ('缴款记录 #' + ','.join(str(i) for i in payment_ids)) if payment_ids else '窗口内无正式缴款记录',
         'note': 'tax_paid_amount 口径，只含已入账付款；没有记录时合计为 0'},
        {'key': 'registered', 'label': '缴款登记合计（未转付款）',
         'amount': format_amount(registered_total),
         'source': ('缴款登记 #' + ','.join(str(i) for i in registration_ids)) if registration_ids else '窗口内无缴款登记行',
         'note': '登记≠过账；转付款后计入正式缴款，不重复计算'},
    ]
    differences = [{
        'key': f"{row['tax_type']}:{row['period']}",
        'label': f"{row['tax_type_label']} {row['period']}：申报 − 实缴合计",
        'amount': format_amount(row['difference']),
        'explanation': _row_explanation(row),
    } for row in unmatched]
    notes = [
        '申报与缴款允许暂时不一致：本提示只并列各口径与差额来源，不推定少缴或多缴，不自动调平。',
        '小企业资产负债表「应交税费」项目可以反映未交或多交税费；具体差异需结合事实判断，本提示不改报表数字。',
    ]
    if rows and not declared_known:
        notes.append('窗口内所有属期都缺申报快照，申报侧保持未知，不当作 0。')
    elif rows and any(row['declared_amount'] is None for row in rows):
        notes.append('部分属期缺申报快照，申报合计只含已知部分。')
    if any(row['status'] == 'declared_unpaid' for row in rows):
        notes.append('存在已申报无缴款的属期：申报与缴款尚未匹配，请先核对实际缴纳情况。')
    return {
        'has_mismatch': bool(unmatched),
        'rows_count': len(rows),
        'columns': columns,
        'differences': differences,
        'notes': notes,
    }
