"""版本资料的读取与状态；上传原件不等于成功回执或缴款。"""
from sqlalchemy.orm import Session
from decimal import Decimal
from models_reporting import ReportEvidence, ReportEvidenceReview, ReportVersion
from utils import _d, Q2
from errors import BusinessError, ErrorCode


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
        'revision': reviews[-1].revision if reviews else 0, 'review': reviews[-1].payload if reviews else None,
        'review_id': reviews[-1].id if reviews else None,
        'reviews': [{'revision': row.revision, 'payload': row.payload, 'created_at': row.created_at.isoformat()} for row in reviews],
        **evidence.extraction}


def external_results(evidence: list[dict]) -> dict:
    """人工声明、核对回执与实际缴款证明各自判断，不互相替代。"""
    states = dict.fromkeys(('financial_report', 'income_tax'), 'no_evidence')
    for item in evidence:
        if item['kind'] == 'user_declaration':
            states[item['declaration']['submission_kind']] = 'user_declared'
    if states['financial_report'] == 'no_evidence' and any(item['kind'] in ('historical_report', 'submission_receipt') for item in evidence):
        states['financial_report'] = 'documents_only'
    reviewed = [item for item in evidence if item['review']]
    receipt_events = {scope: [] for scope in states}
    paid = []
    failed_payments = False
    for item in reviewed:
        facts = item['review']
        if item['kind'] == 'submission_receipt':
            receipt_events[facts['submission_kind']].append(facts)
        if item['kind'] == 'payment_receipt':
            if facts['outcome'] == 'success':
                paid.append({'evidence_id': item['id'], 'tax_kind': facts['tax_kind'], 'receipt_no': facts['receipt_no'],
                    'paid_on': facts['occurred_on'], 'amount': str((_d(facts['amount']) * (10000 if facts['amount_unit'] == '万元' else 1)).quantize(Q2))})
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
    return {'submission_status': states['financial_report'], 'income_tax_submission_status': states['income_tax'],
        'payment_status': payment_status, 'confirmed_payments': paid,
        'confirmed_income_tax_paid': str(sum((_d(item['amount']) for item in income_paid), Decimal('0')).quantize(Q2)) if income_paid else None,
        'payment_note': '仅列已人工核对的实际缴款凭证，不证明全部缴清，也不自动冲减账面税款。',
        'external_status': states['financial_report']}


def evidence_summary(db: Session, account_id: int, version_id: int, current: dict) -> dict:
    """此处只把持有原件表示为资料待核对。"""
    rows = db.query(ReportEvidence).filter_by(account_id=account_id, version_id=version_id).order_by(ReportEvidence.id).all()
    evidence = [evidence_detail(db, row) for row in rows]
    version = db.get(ReportVersion, version_id)
    comparisons = []
    for item in evidence:
        if item['kind'] != 'historical_report' or item['review'] is None:
            continue
        differences = []
        for value in item['review']['values']:
            saved_row = next(row for row in version.snapshot[value['statement']] if row['line_no'] == value['line_no'])
            current_row = next(row for row in current[value['statement']] if row['line_no'] == value['line_no'])
            amount = (_d(value['amount']) * (10000 if value['unit'] == '万元' else 1)).quantize(Q2)
            saved, now = saved_row[value['column']], current_row[value['column']]
            differences.append({**value, 'name': saved_row['name'], 'external_amount': str(amount),
                'saved_amount': str(_d(saved).quantize(Q2)) if saved is not None else None,
                'current_amount': str(_d(now).quantize(Q2)) if now is not None else None,
                'difference': str((amount - _d(saved)).quantize(Q2)) if saved is not None else None,
                'current_difference': str((amount - _d(now)).quantize(Q2)) if now is not None else None})
        comparisons.append({'evidence_id': item['id'], 'revision': item['revision'], 'rows': differences,
            'effect': '差异只用于核对原业务和历史口径，不自动改账或编造当期费用。'})
    results = external_results(evidence)
    from services.report_metrics import metric_comparison
    metrics = [{'evidence_id': item['id'], 'revision': item['revision'],
        **metric_comparison(version.snapshot, current, item['review'], results['confirmed_income_tax_paid'])}
        for item in evidence if item['kind'] == 'historical_report' and item['review'] and
        (item['review'].get('asset_quarters') or item['review'].get('tax_metrics'))]
    return {'evidence': evidence, 'history_comparisons': comparisons, 'metric_comparisons': metrics, **results}
