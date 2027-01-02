"""版本资料的读取与状态；上传原件不等于成功回执或缴款。"""
from __future__ import annotations

from services.tax_declaration_versions import active_version

from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy.orm import Session

import models
from models import Payment
from models_finance import AccountMove, IncomeTaxDeclaration, SurchargeDeclaration, VATDeclaration
from models_reporting import ReportEvidence, ReportEvidenceReview, ReportVersion
from utils import _d, Q2
from utils.period import tax_period_bounds
from errors import BusinessError, ErrorCode
from operation_result import EntityType

# 已入账只认账内未冲红凭证；导出文件、回执和缴款凭证都不是入账依据。
POSTING_SOURCE_MODELS = (EntityType.PAYMENT.value, EntityType.VAT_TRANSFER_OUT.value, EntityType.TAX_SURCHARGE.value, EntityType.TAX_INCOME.value)
POSTING_SOURCE_LABELS = {EntityType.PAYMENT.value: '税款缴款', 'vat_transfer_out': '增值税结转',
    'tax_surcharge': '附加税计提', 'tax_income': '企业所得税计提'}
ARCHIVE_KIND = 'archive_record'
SUBMISSION_CHAIN_STATES = {'receipt_confirmed': 'confirmed', 'receipt_failed': 'failed',
    'receipt_conflict': 'conflict', 'user_declared': 'declared'}
PAYMENT_CHAIN_STATES = {'payment_proof_confirmed': 'confirmed', 'payment_failed': 'failed',
    'documents_only': 'documents_only'}


def load_evidence(db: Session, account_id: int, version_id: int, evidence_id: int) -> ReportEvidence:
    """按账本与版本同时过滤原件，避免跨版本引用。"""
    evidence = db.query(ReportEvidence).filter_by(account_id=account_id, version_id=version_id, id=evidence_id).first()
    if evidence is None:
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_NOT_FOUND)
    return evidence


def evidence_detail(db: Session, evidence: ReportEvidence) -> dict:
    """返回来源与候选，原件字节仅通过受控下载接口交付。"""
    reviews = db.query(ReportEvidenceReview).filter_by(account_id=evidence.account_id, evidence_id=evidence.id).order_by(ReportEvidenceReview.revision).all()
    return {'id': evidence.id, 'version_id': evidence.version_id, 'kind': evidence.kind,
        'filename': evidence.filename, 'sha256': evidence.sha256, 'size': len(evidence.content),
        'created_at': evidence.created_at.isoformat(),
        'revision': reviews[-1].revision if reviews else 0, 'review': reviews[-1].payload if reviews else None,
        'review_id': reviews[-1].id if reviews else None,
        'reviews': [{'revision': row.revision, 'payload': row.payload, 'created_at': row.created_at.isoformat()} for row in reviews],
        **evidence.extraction}


def external_status_text(status: str, exported: bool) -> str:
    """把外部状态翻成不夸大受理结果的一句话；导出和声明都不等于受理。"""
    if status == 'receipt_confirmed':
        return '外部回执已核对：报送成功'
    if status == 'receipt_failed':
        return '外部回执已核对：报送失败'
    if status == 'receipt_conflict':
        return '同日回执结果冲突，须核对实际报送与回执次序'
    if status == 'user_declared':
        return '资料已收到 / 外部状态待确认' if exported else '用户声明已报送，外部状态待确认'
    if status == 'documents_only':
        return '仅有资料待核对，外部状态待确认'
    if exported:
        return '文件已导出，尚未记录报送；导出不等于申报或受理'
    return '尚未记录报送与回执，外部状态未知'


def external_results(evidence: list[dict]) -> dict:
    """人工声明、核对回执与实际缴款证明各自判断，不互相替代。"""
    states = dict.fromkeys(('financial_report', 'income_tax'), 'no_evidence')
    for item in evidence:
        if item['kind'] == 'user_declaration' and item.get('declaration'):
            states[item['declaration']['submission_kind']] = 'user_declared'
    if states['financial_report'] == 'no_evidence' and any(item['kind'] in ('historical_report', 'submission_receipt') for item in evidence):
        states['financial_report'] = 'documents_only'
    reviewed = [item for item in evidence if item['review']]
    receipt_events = {scope: [] for scope in states}
    receipts = []
    paid = []
    failed_payments = False
    for item in reviewed:
        facts = item['review']
        if item['kind'] == 'submission_receipt':
            receipt_events[facts['submission_kind']].append(facts)
            receipts.append({'evidence_id': item['id'], 'submission_kind': facts['submission_kind'],
                'receipt_no': facts['receipt_no'], 'occurred_on': facts['occurred_on'], 'outcome': facts['outcome']})
        if item['kind'] == 'payment_receipt':
            if facts['outcome'] == 'success':
                paid.append({'evidence_id': item['id'], 'tax_kind': facts['tax_kind'], 'receipt_no': facts['receipt_no'],
                    'paid_on': facts['occurred_on'], 'amount': str((_d(facts['amount']) * (10000 if facts['amount_unit'] == '万元' else 1)).quantize(Q2, rounding=ROUND_HALF_UP))})
            else:
                failed_payments = True
    for scope, events in receipt_events.items():
        if events:
            latest_date = max(item['occurred_on'] for item in events)
            outcomes = {item['outcome'] for item in events if item['occurred_on'] == latest_date}
            states[scope] = ('receipt_conflict' if len(outcomes) > 1 else
                'receipt_confirmed' if 'success' in outcomes else 'receipt_failed')
    income_paid = [item for item in paid if item['tax_kind'] == 'income_tax']
    payment_status = ('payment_proof_confirmed' if paid else 'payment_failed' if failed_payments else
        'documents_only' if any(item['kind'] == 'payment_receipt' for item in evidence) else 'no_evidence')
    exports = [{'evidence_id': item['id'], 'filename': item['filename'], 'created_at': item['created_at']}
        for item in evidence if item['kind'] == 'export_file']
    declarations = [{'evidence_id': item['id'], 'submission_kind': item['declaration']['submission_kind'],
        'submitted_on': item['declaration']['submitted_on'], 'note': item['declaration'].get('note', '')}
        for item in evidence if item['kind'] == 'user_declaration' and item.get('declaration')]
    export_status = 'exported' if exports else 'not_exported'
    return {'submission_status': states['financial_report'], 'income_tax_submission_status': states['income_tax'],
        'payment_status': payment_status, 'confirmed_payments': paid,
        'confirmed_income_tax_paid': str(sum((_d(item['amount']) for item in income_paid), Decimal('0')).quantize(Q2, rounding=ROUND_HALF_UP)) if income_paid else None,
        'payment_note': '仅列已人工核对的实际缴款凭证，不证明全部缴清，也不自动冲减账面税款。',
        'external_status': states['financial_report'],
        'external_status_text': external_status_text(states['financial_report'], bool(exports)),
        'export_status': export_status, 'export_files': exports, 'declarations': declarations,
        'receipt_events': receipts}


def _period_bounds(version: ReportVersion) -> tuple[date, date]:
    """版本所属期按明确日历日解析，不用当前日期补缺。"""
    return date.fromisoformat(version.period_start), date.fromisoformat(version.period_end)


def _overlaps(start: date, end: date, row_start: date, row_end: date) -> bool:
    """申报属期与版本期间有交集才算本期应缴税款。"""
    return row_start <= end and row_end >= start


def _tax_period_range(period: str | None) -> tuple[date, date] | None:
    """把缴款的税款属期（YYYY-MM / YYYY-Qn / YYYY）换成日历范围；未知属期返回 None。

    年度 YYYY 覆盖 1 月 1 日至 12 月 31 日，年度缴款按属期归属到本版本，
    不再回落凭证日归属；畸形属期仍按未知处理，兜底语义不变。
    """
    return tax_period_bounds(period)


def tax_due_rows(db: Session, account_id: int, version: ReportVersion) -> list[dict]:
    """只从申报快照取应缴事实，不用账面余额或当前税率倒推。"""
    start, end = _period_bounds(version)
    rows = []
    for row in db.query(VATDeclaration).filter(active_version(VATDeclaration), VATDeclaration.account_id == account_id).all():
        actual=row.declared_vat_l1 is not None
        amount=row.declared_vat_l1 if actual else row.vat_payable_l1
        if amount is not None and amount>0 and _overlaps(start, end, row.period_start, row.period_end):
            rows.append({'tax_type': 'vat', 'period': row.period, 'declaration_id':row.id,
                'amount': str(_d(amount).quantize(Q2, rounding=ROUND_HALF_UP)), 'source': 'vat_declaration',
                'basis':'actual_declared' if actual else 'suggested_only'})
    surcharges = db.query(SurchargeDeclaration, VATDeclaration).join(
        VATDeclaration, SurchargeDeclaration.vat_declaration_id == VATDeclaration.id).filter(
        active_version(SurchargeDeclaration), SurchargeDeclaration.account_id == account_id,
        VATDeclaration.account_id == account_id, SurchargeDeclaration.total_l1 > 0).all()
    for surcharge, vat in surcharges:
        if _overlaps(start, end, vat.period_start, vat.period_end):
            rows.append({'tax_type': 'surcharge', 'period': surcharge.period,
                'amount': str(_d(surcharge.total_l1).quantize(Q2, rounding=ROUND_HALF_UP)), 'source': 'surcharge_declaration'})
    for row in db.query(IncomeTaxDeclaration).filter(active_version(IncomeTaxDeclaration), IncomeTaxDeclaration.account_id == account_id,
            IncomeTaxDeclaration.tax_supplement_l1 > 0).all():
        if _overlaps(start, end, row.period_start, row.period_end):
            rows.append({'tax_type': 'income_tax', 'period': row.period,
                'amount': str(_d(row.tax_supplement_l1).quantize(Q2, rounding=ROUND_HALF_UP)), 'source': 'income_tax_declaration'})
    return rows


def _snapshot_tax_payable_due(version: ReportVersion) -> str | None:
    """版本资产负债表第36行应交税费期末为正，说明本期期末仍有应缴税款。"""
    row = next((item for item in (version.snapshot.get('balance_sheet') or [])
                if item.get('line_no') == 36), None)
    amount = _d(row.get('end_amount')) if row else Decimal('0')
    return str(amount.quantize(Q2, rounding=ROUND_HALF_UP)) if amount > 0 else None


def tax_posting(db: Session, account_id: int, version: ReportVersion, confirmed_payments: list[dict]) -> dict:
    """已入账只由未冲红税款凭证推导；无凭证待入账，无应缴税款不适用。"""
    start, end = _period_bounds(version)
    account = db.get(models.Account, account_id)
    from services.general_ledger_identity import get_existing_ledger
    ledger = get_existing_ledger(db, account_id) if account else None
    moves = []
    if ledger is not None:
        candidates = db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger.id,
            AccountMove.date_l1 >= start, AccountMove.date_l1 <= end,
            AccountMove.source_type.in_([model for model in POSTING_SOURCE_MODELS if model != EntityType.PAYMENT.value]),
            AccountMove.state == 'posted',
            AccountMove.is_reversal == False,
        ).order_by(AccountMove.date_l1, AccountMove.id).all()
        payments = {}
        # 缴款可能发生在版本期末之后，按缴款的税款属期归属到本版本，而不是按付款日期。
        paid_rows = db.query(AccountMove, Payment).join(
            Payment, Payment.id == AccountMove.source_id).filter(
            AccountMove.ledger_id == ledger.id, AccountMove.source_type == EntityType.PAYMENT.value,
            AccountMove.state == 'posted', AccountMove.is_reversal == False,
            Payment.account_id == account_id,
            Payment.payment_type == 'tax').order_by(AccountMove.date_l1, AccountMove.id).all()
        for move, payment in paid_rows:
            tax_range = _tax_period_range(payment.tax_period)
            if tax_range is not None:
                if not _overlaps(start, end, *tax_range):
                    continue
            elif not (start <= move.date_l1 <= end):
                continue
            payments[move.id] = payment
            candidates.append(move)
        candidates.sort(key=lambda move: (move.date_l1, move.id))
        reversed_ids = {row[0] for row in db.query(AccountMove.reversed_entry_id).filter(
            AccountMove.state == 'posted',
            AccountMove.is_reversal == True,
            AccountMove.reversed_entry_id.in_([move.id for move in candidates]),
        ).all() if row[0]} if candidates else set()
        for move in candidates:
            if move.id in reversed_ids:
                continue
            payment = payments.get(move.id)
            from services.tax_voucher_source import describe_tax_voucher_reference
            from services.tax_declaration_versions import describe_payment_declaration_reference
            tax_ref = describe_payment_declaration_reference(db,account_id,payment) if payment else describe_tax_voucher_reference(db,account_id,move)
            moves.append({'id': move.id, 'name': move.name or f'凭证#{move.id}',
                'date': move.date_l1.isoformat(), 'source_model': move.source_type,
                'source_label': POSTING_SOURCE_LABELS[move.source_type],
                'amount': str(_d(move.amount_total_l2).quantize(Q2, rounding=ROUND_HALF_UP)),
                'tax_type': payment.tax_type if payment else tax_ref.get('accounting_tax_kind') or tax_ref['tax_declaration_kind'],
                'period': payment.tax_period if payment else tax_ref.get('accounting_period') or tax_ref['tax_declaration_period'],
                'account_period_id':tax_ref.get('account_period_id'),'period_source_status':tax_ref.get('period_source_status'),
                'tax_declaration_id': tax_ref['tax_declaration_id'],
                'tax_source_status': tax_ref['tax_source_status']})
    due = tax_due_rows(db, account_id, version)
    for item in confirmed_payments:
        due.append({'tax_type': item['tax_kind'], 'period': None, 'amount': item['amount'],
            'source': 'payment_receipt'})
    snapshot_due = _snapshot_tax_payable_due(version)
    if snapshot_due and not due:
        due.append({'tax_type': 'balance_sheet', 'period': version.period_end,
            'amount': snapshot_due, 'source': 'balance_sheet_tax_payable'})
    if moves:
        status = 'posted'
        note = '凭证号来自账内已过账且未冲红的凭证；不代表外部申报或缴款成功，不提供手工置位。'
    elif due:
        status = 'pending'
        note = '本期存在应缴税款，账内暂未找到未冲红的缴款或计提凭证；显示待入账，不手工置位。'
    elif ledger is None or any(
        issue.get('code') == 'ledger_missing'
        for issue in (version.snapshot.get('precheck') or {}).get('issues', [])
    ):
        # 账套已建、总账未初始化；后来补建也不能把当时的未知改成零。
        status = 'unknown'
        note = '本版账簿资料不全，应缴税款待核对。请核实账簿和原始资料，不能按零处理。'
    else:
        status = 'not_applicable'
        note = '本版本期间没有应缴税款，未生成缴款或计提凭证；显示不适用，不手工置位。'
    return {'status': status, 'moves': moves, 'voucher_numbers': [move['name'] for move in moves],
        'due': due, 'note': note}


def archive_status(evidence: list[dict]) -> dict:
    """归档由人工登记的证据推导；归档不改变申报或缴款状态。"""
    records = [{'evidence_id': item['id'], **item['archive']} for item in evidence
        if item['kind'] == ARCHIVE_KIND and item.get('archive')]
    if not records:
        return {'status': 'not_archived', 'records': [], 'latest': None,
            'note': '尚无归档记录；归档需登记存储位置、归档日期和核对结果。'}
    records.sort(key=lambda item: (item['archived_on'], item['evidence_id']))
    latest = records[-1]
    status = 'archived' if latest['verification_result'] == 'matched' else 'archived_with_difference'
    return {'status': status, 'records': records, 'latest': latest,
        'note': '归档记录是人工登记的外部存储证据，不改变申报、缴款或入账状态。'}


def status_chain(results: dict, posting: dict, archive: dict) -> list[dict]:
    """六态独立呈现，任一状态都不由另一状态推定。"""
    submission = results['submission_status']
    receipt_state = ('confirmed' if submission == 'receipt_confirmed' else
        'failed' if submission == 'receipt_failed' else
        'conflict' if submission == 'receipt_conflict' else 'none')
    return [
        {'key': 'exported', 'label': '已导出', 'state': results['export_status'],
         'detail': {'count': len(results['export_files']), 'files': results['export_files']}},
        {'key': 'submitted', 'label': '已申报',
         'state': SUBMISSION_CHAIN_STATES.get(submission, 'none'),
         'detail': {'evidence_status': submission, 'declarations': results['declarations']}},
        {'key': EntityType.RECEIPT.value, 'label': '有回执', 'state': receipt_state,
         'detail': {'receipts': results['receipt_events']}},
        {'key': 'paid', 'label': '已缴款',
         'state': PAYMENT_CHAIN_STATES.get(results['payment_status'], 'none'),
         'detail': {'evidence_status': results['payment_status'],
             'confirmed_income_tax_paid': results['confirmed_income_tax_paid'],
             'payments': results['confirmed_payments']}},
        {'key': 'posted', 'label': '已入账', 'state': posting['status'],
         'detail': {'voucher_numbers': posting['voucher_numbers'], 'moves': posting['moves'], 'due': posting['due']}},
        {'key': 'archived', 'label': '已归档', 'state': archive['status'],
         'detail': {'latest': archive['latest'], 'records': archive['records']}},
    ]


def evidence_summary(db: Session, account_id: int, version_id: int, current: dict) -> dict:
    """此处只把持有原件表示为资料待核对。"""
    rows = db.query(ReportEvidence).filter_by(account_id=account_id, version_id=version_id).order_by(ReportEvidence.id).all()
    evidence = [evidence_detail(db, row) for row in rows]
    version = db.get(ReportVersion, version_id)
    from services.report_metrics import metric_comparison, review_history_rows
    comparisons = []
    for item in evidence:
        if item['kind'] != 'historical_report' or item['review'] is None:
            continue
        differences = review_history_rows(version.snapshot, current, item['review'])
        comparisons.append({'evidence_id': item['id'], 'revision': item['revision'], 'rows': differences,
            'effect': '差异只用于核对原业务和历史口径，不自动改账或编造当期费用。'})
    results = external_results(evidence)
    metrics = [{'evidence_id': item['id'], 'revision': item['revision'],
        **metric_comparison(version.snapshot, current, item['review'], results['confirmed_income_tax_paid'])}
        for item in evidence if item['kind'] == 'historical_report' and item['review'] and
        (item['review'].get('asset_quarters') or item['review'].get('tax_metrics'))]
    posting = tax_posting(db, account_id, version, results['confirmed_payments'])
    archive = archive_status(evidence)
    return {'evidence': evidence, 'history_comparisons': comparisons, 'metric_comparisons': metrics, **results,
        'status_chain': status_chain(results, posting, archive),
        'posted_status': posting['status'], 'posted_moves': posting['moves'], 'tax_due': posting['due'],
        'posting_note': posting['note'],
        'archive_status': archive['status'], 'archive_records': archive['records'], 'archive_note': archive['note']}
