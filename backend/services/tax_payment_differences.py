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
from __future__ import annotations

from services.tax_declaration_versions import (
    active_version, active_declaration, declaration_payment_basis, describe_payment_declaration_reference,
)

from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

import models
from account_codes import INCOME_TAX_PAYABLE
from enums import PAYMENT_TAX_TYPE_LABELS
from crud.finance._snapshot import LedgerSnapshot
from crud.finance.tax_declarations import declared_amount_for
from models_finance import (
    AccountMoveLine,
    IncomeTaxDeclaration, SurchargeDeclaration, TaxPaymentRegistration, VATDeclaration,
)
from operation_result import EntityType
from services.report_contract import format_amount
from utils import Q2
from utils.period import tax_period_bounds
from utils.price import quantize, ROUND_HALF_UP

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
    'declaration_incomplete': '申报快照缺应补事实（缺项待核）',
    'declaration_basis_review': '原申报版本/缴款依据待核（不自动认定实缴匹配）',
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

# 222105 借方余额视角（#296）：口径与月结引擎一致（#295）——
# 已计提=计提族净发生，缴款净额=缴款族净发生；红冲与缴款同 source_type，一并归缴款族。
INCOME_TAX_ACCRUAL_SOURCE_TYPES = frozenset({
    EntityType.TAX_INCOME.value,
    EntityType.TAX_INCOME_REVERSAL.value,
    EntityType.TAX_INCOME_PRIOR_YEAR.value,
    EntityType.TAX_INCOME_PRIOR_YEAR_REVERSAL.value,
})
INCOME_TAX_PAYMENT_SOURCE_TYPES = frozenset({EntityType.PAYMENT.value})
# trace 接口与快照加载都要求显式日期窗口；借方余额是科目级累计事实，不限属期，
# 统一取远期窗口（快照 max_date 由 bs_cutoff 给出，不传就一行都不加载）
_TRACE_ALL_START = datetime(2000, 1, 1)
_TRACE_ALL_END = datetime(2100, 1, 1)

DEBIT_BALANCE_NOTE = (
    '借方余额=缴款已入账而计提未核实（或计提不足）形成的差额；'
    '性质是本期预缴、多缴还是错记待核，确认前不当作可退税，'
    '月结也不自动补计提抹平，核对后走计提或调整凭证处理。'
)


def _tax_type_label(tax_type: str) -> str:
    return PAYMENT_TAX_TYPE_LABELS.get(tax_type, tax_type)


# 金额对齐到分的唯一出处是 utils.price.quantize（AP-7.2/§2.5）；本地只留调用别名。
_q2 = quantize


def _declared_fact(db: Session, account_id: int, tax_type: str, period: str) -> dict | None:
    """申报快照侧事实：快照 id、缴款基准、基准依据与申报日期；未申报返回 None。

    income_tax 应补事实缺项（新口径未录入）时快照存在但金额未知：amount 保持 None，
    不拿 0 或系统测算值顶替，缺口由 status=declaration_incomplete 标缺项待核。
    """
    snapshot_id, declared = declared_amount_for(db, account_id, tax_type, period)
    if snapshot_id is None:
        return None
    basis = '申报快照'
    if tax_type == 'vat':
        row = db.query(VATDeclaration).filter(active_version(VATDeclaration),
            VATDeclaration.account_id == account_id,
            VATDeclaration.period == period,
        ).first()
        if row is not None and row.declared_vat_l1 is None:
            basis = '缺证回落系统建议值'
    if tax_type == 'income_tax' and declared is None:
        basis = '申报快照缺应补事实（缺项待核）'
    declared_at = None
    table = DECLARATION_TABLES.get(tax_type)
    if table is not None:
        row = active_declaration(db, table, account_id, period)
        declared_at = row.declared_at.date() if row is not None and row.declared_at else None
    return {'snapshot_id': snapshot_id, 'basis': basis, 'declared_date': declared_at,
            'amount': None if declared is None else _q2(declared)}


def _paid_entries(db: Session, account_id: int, tax_type: str, period: str) -> list[dict]:
    rows = db.query(models.Payment).filter(
        models.Payment.account_id == account_id,
        models.Payment.payment_type == 'tax',
        models.Payment.tax_type == tax_type,
        models.Payment.tax_period == period,
    ).order_by(models.Payment.id).all()
    return [{'payment_id': row.id, 'declaration_id': row.tax_declaration_id, 'payment_date': row.payment_date_l1.date(),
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
        'declaration_id': row.declaration_id,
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
        declared_amount = declared['amount'] if declared is not None else None
        difference = (declared_amount - total_paid).quantize(Q2, rounding=ROUND_HALF_UP) \
            if declared_amount is not None else None
        model = DECLARATION_TABLES.get(tax_type)
        active = active_declaration(db, model, account_id, period) if model is not None else None
        basis_reason, evidence = declaration_payment_basis(db, account_id, tax_type, period, active)
        basis_changed = basis_reason is not None
        apparent_difference = difference
        if basis_changed:
            difference = None
        if declared is None:
            status = 'payment_without_declaration'
        elif basis_changed:
            status = 'declaration_basis_review'
        elif declared_amount is None:
            # 快照存在但官方应补事实缺项：金额未知标缺项待核，不当作 0 参与差额
            status = 'declaration_incomplete'
        elif difference == 0:
            status = 'matched'
        elif total_paid == 0:
            status = 'declared_unpaid'
        else:
            status = 'unmatched'
        rows.append({
            'basis_review_required': basis_changed,
            'payment_version_evidence': evidence,
            'unverified_arithmetic_difference': apparent_difference if basis_changed else None,
            'tax_type': tax_type,
            'tax_type_label': _tax_type_label(tax_type),
            'period': period,
            'declared_amount': declared_amount,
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


def income_tax_debit_balance_view(db: Session, account_id: int) -> Optional[dict]:
    """222105 应交所得税借方余额视角（#296）：只读展示，不推定性质、不隐藏、不补提。

    口径与月结引擎一致：已计提=计提族净发生（缴款不冲抵计提），缴款净额=缴款族
    净发生；借方余额=科目总净额为负时的绝对值。entries 只列缴款族借方行
    （现金结算事实），并标注同属期申报快照缺口；222105 无任何发生时返回 None。
    """
    sn = LedgerSnapshot(db, account_id, bs_cutoff=_TRACE_ALL_END)
    total_d, total_c, _ = sn.trace_per_dc_prefix(
        INCOME_TAX_PAYABLE, _TRACE_ALL_START, _TRACE_ALL_END)
    if total_d == 0 and total_c == 0:
        return None
    accrual_d, accrual_c, _ = sn.trace_per_dc_prefix(
        INCOME_TAX_PAYABLE, _TRACE_ALL_START, _TRACE_ALL_END,
        include=INCOME_TAX_ACCRUAL_SOURCE_TYPES)
    paid_d, paid_c, paid_ids = sn.trace_per_dc_prefix(
        INCOME_TAX_PAYABLE, _TRACE_ALL_START, _TRACE_ALL_END,
        include=INCOME_TAX_PAYMENT_SOURCE_TYPES)

    # 恒等式（借方为正）：总借差 = 缴款净额 − 计提净额 + 其他净差。
    # accrued_net 取贷方为正（计提净额，与月结引擎口径一致）；
    # paid_net 取借方为正（缴款净额，展示口径）；other_net 为残差（借方为正）。
    accrual_net = (accrual_c - accrual_d).quantize(Q2, rounding=ROUND_HALF_UP)
    paid_net = (paid_d - paid_c).quantize(Q2, rounding=ROUND_HALF_UP)
    debit_total = (total_d - total_c).quantize(Q2, rounding=ROUND_HALF_UP)
    other_net = (debit_total - paid_net + accrual_net).quantize(Q2, rounding=ROUND_HALF_UP)
    debit_balance = max(debit_total, Decimal('0.00'))

    entries = []
    if paid_ids:
        metas = sn.get_move_meta(set(paid_ids))
        aml_rows = db.query(AccountMoveLine).filter(
            AccountMoveLine.id.in_(set(paid_ids))).all()
        for line in aml_rows:
            if not line.debit_l2 or line.debit_l2 <= 0:
                continue
            meta = metas.get(line.id, {})
            payment = db.query(models.Payment).filter(
                models.Payment.id == meta.get('source_id'),
                models.Payment.account_id == account_id,
                models.Payment.payment_type == 'tax',
                models.Payment.tax_type == 'income_tax',
            ).first()
            tax_period = payment.tax_period if payment is not None else None
            # The displayed ID alongside a specific paid voucher is the actual
            # originally referenced declaration, not today's active period
            # snapshot. Unknown/conflicting legacy links remain unknown.
            snapshot_id = (describe_payment_declaration_reference(
                db, account_id, payment)['tax_declaration_id'] if payment is not None else None)
            move_date = meta.get('move_date')
            if isinstance(move_date, datetime):
                move_date = move_date.date()
            entries.append({
                'payment_id': int(meta.get('source_id') or 0),
                'tax_period': tax_period,
                'payment_date': move_date,
                'amount': _q2(line.debit_l2),
                'declaration_snapshot_id': snapshot_id,
            })
    entries.sort(key=lambda item: (item['payment_date'] or date(2000, 1, 1),
                                   item['payment_id']))

    has_debit = debit_balance > 0
    note = DEBIT_BALANCE_NOTE if has_debit else '222105 无借方余额。'
    if other_net != 0:
        note += (f'另有其他来源净差 {format_amount(other_net)}（借方为正），'
                 '构成见 222105 凭证明细。')
    return {
        'account_code': INCOME_TAX_PAYABLE,
        'account_name': '应交所得税',
        'debit_balance': debit_balance,
        'accrued_net': accrual_net,
        'paid_net': paid_net,
        'other_net': other_net,
        'entries': entries,
        'status': 'pending_verify' if has_debit else 'balanced',
        'status_label': '性质待核' if has_debit else '无借方余额',
        'note': note,
    }


def payment_differences_view(db: Session, account_id: int) -> dict:
    """差异汇总视图：rows + counts + notes + 222105 借方余额视角；只读，不调平。"""
    rows = collect_tax_payment_differences(db, account_id)
    # Count all supported statuses, including an unverified declaration basis.
    counts = {key: 0 for key in STATUS_LABELS}
    for row in rows:
        counts[row['status']] += 1
    counts['rows'] = len(rows)
    return {'rows': rows, 'counts': counts, 'notes': list(DIFFERENCE_NOTES),
            'income_tax_debit_balance': income_tax_debit_balance_view(db, account_id)}


def _row_explanation(row: dict) -> str:
    if row['status'] == 'payment_without_declaration':
        return '有缴款或登记，但缺同属期申报快照，差额未知；缺证不当作 0。'
    if row['status'] == 'declaration_incomplete':
        return '有同属期申报快照，但官方应补（退）事实缺项待核，金额未知；缺证不当作 0。'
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
