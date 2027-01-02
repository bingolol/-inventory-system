"""Only the current version is an operative fact. Original declarations stay addressable."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import hashlib
import json

from errors import BusinessError, ErrorCode
from models_finance import VATDeclaration, SurchargeDeclaration, IncomeTaxDeclaration

DECLARATION_MODELS = {'vat': VATDeclaration, 'surcharge': SurchargeDeclaration, 'income_tax': IncomeTaxDeclaration}


def active_version(model):
    return model.is_current.is_(True)


def active_declarations(db, model, account_id):
    return db.query(model).filter(model.account_id == account_id, active_version(model))


def active_declaration(db, model, account_id, period):
    return active_declarations(db, model, account_id).filter(model.period == period).one_or_none()


def _serialize(value):
    if isinstance(value, Decimal):
        return format(value.normalize() if value else Decimal(0), 'f')
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError(type(value).__name__)


def request_digest(facts):
    return hashlib.sha256(json.dumps(facts, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                                     default=_serialize).encode('utf-8')).hexdigest()


def find_revision_replay(db, model, account_id, period, expected_current_id, digest):
    if expected_current_id is not None:
        old = db.query(model).filter_by(account_id=account_id, period=period, id=expected_current_id).one_or_none()
        if old is not None:
            child = db.query(model).filter_by(account_id=account_id, period=period, supersedes_id=old.id).one_or_none()
            if child is not None and child.revision_request_digest == digest:
                return child
    return None


def revision_target(db, model, account_id, period, current, *, expected_current_id, revision_reason, source_evidence, digest):
    """Under the business write lock: a stale expected version never overwrites newer evidence.

    A retry of an explicitly named revision returns that exact stored event; it may no
    longer be the current version. No distinct request is identified by amount alone.
    """
    replay = find_revision_replay(db, model, account_id, period, expected_current_id, digest)
    if replay is not None:
        return replay
    if current is None:
        if expected_current_id is not None or revision_reason:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={'details': '更正必须明确指向当前申报版本；本属期无活动原申报。'})
        return None
    if expected_current_id != current.id:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={'details': '原申报版本已变化或未核对；请重读当前版本后明确更正，不能重用旧批准。', 'current_declaration_id': current.id})
    if not isinstance(revision_reason, str) or not revision_reason.strip() or not isinstance(source_evidence, str) or not source_evidence.strip():
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={'details': '新增更正版本必须填写真实更正原因与申报来源证据；不得用系统推测替代。'})
    return None


def replace_current(db, old, new, revision_reason, digest):
    if old is not None:
        old.is_current = False
        db.flush()
        new.supersedes_id = old.id
        new.revision_reason = revision_reason.strip()
        new.revision_request_digest = digest
    db.add(new)
    db.flush()
    return new


def version_fields(row):
    return {'id': row.id, 'is_current': row.is_current, 'supersedes_id': row.supersedes_id,
            'revision_reason': row.revision_reason}


def revision_history(db, tax_type, account_id, period):
    model = DECLARATION_MODELS[tax_type]
    rows = db.query(model).filter_by(account_id=account_id, period=period).order_by(model.id.asc()).all()
    # No synthetic reconstructed historical version. Old source ID/evidence is explicit,
    # including missing dates and linked VAT records.
    return [{column.name: getattr(row, column.name) for column in model.__table__.columns
             if column.name != 'revision_request_digest'} for row in rows]


def require_declaration_reference(db, account_id, tax_type, tax_period, declaration_id):
    model = DECLARATION_MODELS.get(tax_type)
    row = (db.query(model).filter_by(account_id=account_id, period=tax_period, id=declaration_id).one_or_none()
           if model is not None else None)
    if row is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={'details': '申报版本不属于所选账套、税种、属期；不得根据金额猜关联。'})
    return row


def registration_payment_version_matches(db, registration, payment):
    """Prove the original filing link, not equality with today's active filing.

    IIT has no declaration-version model and retains its existing no-link
    path. For the three modeled taxes an absent or mismatched historical link
    is unresolved, even when the actual paid amount is known.
    """
    if payment is None or payment.tax_declaration_id != registration.declaration_id:
        return False
    if registration.declaration_id is None:
        from enums import PaymentTaxType
        return registration.tax_type == PaymentTaxType.IIT
    try:
        require_declaration_reference(
            db, registration.account_id, registration.tax_type,
            registration.tax_period, registration.declaration_id,
        )
    except BusinessError:
        return False
    return True


def payment_version_evidence(db, account_id, tax_type, period, current):
    """Read actual cash/registration source associations, never attach by period alone."""
    import models
    from models_finance import TaxPaymentRegistration
    from decimal import Decimal
    current_id = current.id if current is not None else None
    amounts = {'current': Decimal(0), 'prior': Decimal(0), 'unknown': Decimal(0)}
    counts = {'current': 0, 'prior': 0, 'unknown': 0}
    registrations = {'current': 0, 'prior': 0, 'unknown': 0}
    model = DECLARATION_MODELS.get(tax_type)
    def kind(reference):
        if reference is None or model is None:
            return 'unknown'
        row = db.query(model).filter_by(id=reference, account_id=account_id, period=period).one_or_none()
        if row is None:
            return 'unknown'
        return 'current' if current_id is not None and reference == current_id else 'prior'
    for row in db.query(models.Payment).filter_by(account_id=account_id, payment_type='tax', tax_type=tax_type, tax_period=period):
        category = kind(row.tax_declaration_id)
        amounts[category] += Decimal(str(row.amount_l1))
        counts[category] += 1
    for row in db.query(TaxPaymentRegistration).filter_by(account_id=account_id, tax_type=tax_type, tax_period=period, status='registered'):
        registrations[kind(row.declaration_id)] += 1
    return {'paid_by_version': amounts, 'payment_count_by_version': counts, 'registration_count_by_version': registrations,
            'review_required': bool(counts['prior'] or counts['unknown'] or registrations['prior'] or registrations['unknown'])}


def declaration_payment_basis(db, account_id, tax_type, period, current):
    """One version-evidence decision for read status and new payment admission.

    The amount and the historical payer facts remain unchanged. A previous
    VAT basis or an unresolved older payment reference cannot authorize a new
    payment against today's current declaration.
    """
    evidence = payment_version_evidence(db, account_id, tax_type, period, current)
    reason = None
    if current is not None:
        if tax_type == 'surcharge':
            vat = active_declaration(db, VATDeclaration, account_id, period)
            if vat is None or current.vat_declaration_id != vat.id:
                reason = 'vat_declaration_version_changed'
        if reason is None and evidence['review_required']:
            reason = 'payment_original_declaration_review_required'
    return reason, evidence


def describe_payment_declaration_reference(db, account_id, payment):
    """Do not claim that a tax payment's original version equals today's active one."""
    result={'tax_declaration_id':None,'tax_declaration_kind':payment.tax_type,'tax_source_status':'unknown','tax_declaration_period':None}
    if payment.tax_declaration_id is None:
        return result
    if payment.account_id!=account_id:
        return {**result,'tax_source_status':'conflict'}
    try:
        row=require_declaration_reference(db,account_id,payment.tax_type,payment.tax_period,payment.tax_declaration_id)
    except BusinessError:
        return {**result,'tax_source_status':'conflict'}
    return {'tax_declaration_id':row.id,'tax_declaration_kind':payment.tax_type,'tax_source_status':'known','tax_declaration_period':row.period}
