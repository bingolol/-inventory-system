"""Canonical tax journal source relations and exact original voucher evidence; no tax estimation."""
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enums import AccountMoveState
from errors import BusinessError, ErrorCode
from models_finance import VATDeclaration, SurchargeDeclaration, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from utils.period import period_hash
from utils import _d

# source_type is already the immutable typed relation. Numeric IDs are not a
# global namespace; the existing source type distinguishes both tables.
TAX_VOUCHER_SOURCES = {EntityType.VAT_TRANSFER_OUT.value: (VATDeclaration, 'vat_xfer'),
                       EntityType.TAX_SURCHARGE.value: (SurchargeDeclaration, 'surcharge')}


def _fail(detail):
    return BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={'details':detail})


def _day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def declaration_day(db, model, row):
    if model is VATDeclaration:
        return row.period_end
    vat = db.get(VATDeclaration, row.vat_declaration_id)
    if vat is None or vat.account_id != row.account_id or vat.period != row.period:
        raise _fail('附加税原VAT版本归属未知；不能生成或推定原凭证。')
    return vat.period_end


def require_tax_voucher_source(db, ledger_id, source_type, source_id, declaration_id, actual_date):
    from services.general_ledger_identity import get_existing_ledger_id
    source = TAX_VOUCHER_SOURCES.get(source_type)
    if source is None or type(declaration_id) is not int or declaration_id <= 0:
        raise _fail('税凭证须明确类型和真实申报版本ID。')
    model, suffix = source
    row = db.get(model, declaration_id)
    if row is None or get_existing_ledger_id(db, row.account_id) != ledger_id:
        raise _fail('税凭证与申报版本永久账套归属不一致。')
    if source_id != period_hash(row.period, suffix) or _day(actual_date) != declaration_day(db, model, row):
        raise _fail('税凭证来源属期与实际日期不属于明确申报版本。')
    return row


def _require_verified_accounting_vat_origin(db,revision,original,*,correction_id=None):
    """An explicitly corrected VAT version may recognize one already-accounted original.
    This proves actual period identity, not a guessed historical tax-version ID.
    """
    from services.period_voucher_source import require_period_voucher_source
    from models_finance import AccountMove,AccountMoveLine,LedgerAccount
    from account_codes import VAT_UNPAID,VAT_UNPAID_TRANSFER
    if not isinstance(revision,VATDeclaration) or original.source_type!=EntityType.VAT_TRANSFER_OUT.value or original.tax_declaration_id is not None:
        raise _fail('只有明确会计期间转出未交VAT原凭证可作为正式VAT订正来源')
    row=require_period_voucher_source(db,original.ledger_id,original.source_type,original.source_id,
        original.account_period_id,original.date_l1)
    require_tax_voucher_source(db,original.ledger_id,original.source_type,original.source_id,revision.id,original.date_l1)
    if (revision.period!=row.name or original.is_reversal or original.state!='posted'
            or row.date_end!=revision.period_end or row.date_start!=revision.period_start):
        raise _fail('原会计期间凭证与明确VAT申报所属期不一致，不能按同金额推定')
    candidates=active_tax_move(db,revision.account_id,original.source_type,revision.period)
    if candidates is None or candidates.id!=original.id:
        # During final reversal readback the exact original has just been
        # reversed. Its actual single same-source original can still be proved
        # by the unique physical link, never by choosing a recent equal value.
        links=db.query(AccountMove).filter_by(ledger_id=original.ledger_id,reversed_entry_id=original.id,state=AccountMoveState.POSTED,is_reversal=True).all()
        if (correction_id is None or len(links)!=1 or links[0].source_id!=original.source_id
                or links[0].source_type!=original.source_type or links[0].date_l1!=original.date_l1
                or links[0].tax_declaration_id!=correction_id):
            raise _fail('VAT会计转出存在重复/未知候选原凭证')
    lines=db.query(AccountMoveLine,LedgerAccount).join(LedgerAccount,LedgerAccount.id==AccountMoveLine.ledger_account_id).filter(
        AccountMoveLine.move_id==original.id,LedgerAccount.ledger_id==original.ledger_id).all()
    target=revision.vat_payable_l1
    if target is None or target<=0 or len(lines)!=2 or {
        (account.code,line.debit_l2,line.credit_l2) for line,account in lines
    }!={(VAT_UNPAID_TRANSFER,target,0),(VAT_UNPAID,0,target)}:
        raise _fail('原会计转出VAT实际分录金额与明确被订正申报版本不能独立对应，保持待核')
    return revision


def require_tax_original_ancestor(db, revision, original):
    """Original cause must be an exact persisted predecessor, never a guessed period ID."""
    model = type(revision)
    if original.tax_declaration_id is None:
        if getattr(original,'account_period_id',None) is None:
            raise _fail('原税凭证未保存明确申报版本或会计期间来源（历史待核），不得按属期或金额猜关联并冲红')
        if not isinstance(revision,VATDeclaration) or revision.supersedes_id is None:
            raise _fail('仅正式VAT新更正版本的真实原申报可关联该会计期间凭证')
        # Only the exact immediate prior declaration, not an arbitrary
        # matching amount or older version, may authorize a new correction.
        previous=db.get(VATDeclaration,revision.supersedes_id)
        if previous is None or previous.account_id!=revision.account_id or previous.period!=revision.period:
            raise _fail('VAT明确被订正原版本归属不符')
        return _require_verified_accounting_vat_origin(db,previous,original,correction_id=revision.id)
    source = TAX_VOUCHER_SOURCES.get(original.source_type)
    if source is None or source[0] is not model or original.is_reversal or original.state != 'posted':
        raise _fail('原税凭证不是已过账的相同税种正向凭证。')
    prior = require_tax_voucher_source(db, original.ledger_id, original.source_type, original.source_id,
                                        original.tax_declaration_id, original.date_l1)
    seen = {revision.id}
    cursor = revision
    while cursor.supersedes_id is not None:
        if cursor.supersedes_id in seen:
            raise _fail('申报版本链循环，须核对原事实。')
        next_row = db.get(model, cursor.supersedes_id)
        if next_row is None or next_row.account_id != revision.account_id or next_row.period != revision.period:
            raise _fail('申报原版本链的账套或所属期不一致。')
        if next_row.id == prior.id:
            return prior
        seen.add(next_row.id)
        cursor = next_row
    raise _fail('原税凭证不属于该更正版本的明确原申报链。')


def active_tax_move(db, account_id, source_type, period):
    """Exact active posted source graph; a historic NULL relation remains unknown."""
    from sqlalchemy.orm import aliased
    from services.general_ledger_identity import get_existing_ledger_id
    from models_finance import AccountMove
    source = TAX_VOUCHER_SOURCES.get(source_type)
    if source is None:
        raise _fail('不是正式税申报凭证来源。')
    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        return None
    reverse = aliased(AccountMove)
    rows = db.query(AccountMove).filter(AccountMove.ledger_id == ledger_id, AccountMove.state == 'posted',
        AccountMove.source_type == source_type, AccountMove.source_id == period_hash(period, source[1]),
        AccountMove.is_reversal.is_(False), ~db.query(reverse.id).filter(reverse.ledger_id == ledger_id,
          reverse.state == 'posted', reverse.is_reversal.is_(True), reverse.reversed_entry_id == AccountMove.id).exists()).all()
    if len(rows) > 1:
        raise _fail('同税种属期存在多个有效原凭证，不能按编号推定。')
    return rows[0] if rows else None


def require_original_for_current(db, current, original):
    """Before creating a correction, the actual original is current or an exact ancestor."""
    if original.tax_declaration_id is None and getattr(original,'account_period_id',None) is not None:
        return _require_verified_accounting_vat_origin(db,current,original)
    if original.tax_declaration_id == current.id:
        prior = require_tax_voucher_source(db, original.ledger_id, original.source_type, original.source_id,
                                            original.tax_declaration_id, original.date_l1)
        if type(prior) is type(current) and prior.account_id == current.account_id and not original.is_reversal and original.state == 'posted':
            return prior
    return require_tax_original_ancestor(db, current, original)


def describe_tax_voucher_reference(db, account_id, move):
    """Read-only exact original relation for reports/browser/MCP; no period-hash guessing."""
    from services.period_voucher_source import PERIOD_POST_SOURCES,require_period_voucher_source
    from services.general_ledger_identity import get_existing_ledger_id
    if getattr(move,'account_period_id',None) is not None:
        period_result={'account_period_id':move.account_period_id,'accounting_period':None,'period_source_status':'conflict',
                       'tax_declaration_id':None,'tax_declaration_kind':None,'tax_declaration_period':None,'tax_source_status':'conflict'}
        try:
            row=require_period_voucher_source(db,move.ledger_id,move.source_type,move.source_id,move.account_period_id,
                move.date_l1,original_id=move.reversed_entry_id if move.is_reversal else None)
            if get_existing_ledger_id(db,account_id)!=row.ledger_id:return period_result
            return {**period_result,'accounting_period':row.name,'period_source_status':'known','tax_source_status':'accounting_period',
                    'accounting_tax_kind':('vat' if move.source_type in (EntityType.VAT_TRANSFER_OUT.value,EntityType.VAT_EXEMPTION.value)
                      else 'income_tax' if move.source_type in (EntityType.TAX_INCOME.value,EntityType.TAX_INCOME_REVERSAL.value) else None)}
        except BusinessError:
            return period_result
    pair = TAX_VOUCHER_SOURCES.get(move.source_type)
    if pair is None:
        return {'tax_declaration_id':None,'tax_declaration_kind':None,'tax_source_status':None,'tax_declaration_period':None,
                'account_period_id':None,'accounting_period':None,
                'period_source_status':'unknown' if move.source_type in PERIOD_POST_SOURCES else None}
    kind='vat' if pair[0] is VATDeclaration else 'surcharge'
    missing={'tax_declaration_id':None,'tax_declaration_kind':kind,'tax_source_status':'unknown','tax_declaration_period':None}
    if move.tax_declaration_id is None:
        return missing
    try:
        row=require_tax_voucher_source(db,move.ledger_id,move.source_type,move.source_id,move.tax_declaration_id,move.date_l1)
        if row.account_id!=account_id:
            return {**missing,'tax_source_status':'conflict'}
        if move.is_reversal:
            from models_finance import AccountMove
            original=db.get(AccountMove,move.reversed_entry_id)
            if original is None:
                return {**missing,'tax_source_status':'conflict'}
            require_tax_original_ancestor(db,row,original)
        return {'tax_declaration_id':row.id,'tax_declaration_kind':kind,'tax_source_status':'known','tax_declaration_period':row.period}
    except BusinessError:
        return {**missing,'tax_source_status':'conflict'}


def active_vat_transfer(db, account_id, period):
    """Read exact actual posted original and its two accounting sides, not first row/order."""
    from services.voucher_derivation import find_reversible_original_move
    from models_finance import AccountMoveLine, LedgerAccount
    from account_codes import VAT_UNPAID, VAT_UNPAID_TRANSFER
    original = active_tax_move(db, account_id, EntityType.VAT_TRANSFER_OUT.value, period)
    if original is None:
        return None, Decimal(0)
    source_id = period_hash(period, 'vat_xfer')
    candidate = find_reversible_original_move(db, original.ledger_id, EntityType.VAT_TRANSFER_OUT.value, source_id, force=True)
    if candidate is None or candidate.id != original.id:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={'details': 'VAT转出旧凭证冲红来源冲突，不能猜最新编号。'})
    lines = db.query(AccountMoveLine, LedgerAccount.code).join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
        AccountMoveLine.move_id == original.id, LedgerAccount.ledger_id == original.ledger_id).all()
    amount = _d(original.amount_total_l2)
    actual = {(code, _d(line.debit_l2), _d(line.credit_l2)) for line, code in lines}
    if amount <= 0 or len(lines) != 2 or actual != {(VAT_UNPAID_TRANSFER, amount, Decimal(0)), (VAT_UNPAID, Decimal(0), amount)}:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={'details': 'VAT转出原凭证借贷事实不明或冲突，不能按金额猜。'})
    return original, amount


def surcharge_components(row):
    return (row.urban_construction_tax_l1, row.education_surcharge_l1, row.local_education_surcharge_l1)


def _declared_amount(value):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise _fail('税凭证声明金额事实未明确')
    if not amount.is_finite() or amount < 0:
        raise _fail('税凭证声明金额事实未明确')
    return amount


def _surcharge_lines(row):
    from account_codes import (TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_EDUCATION,
        TAX_SURCHARGE_LOCAL_EDUCATION, CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE,
        LOCAL_EDUCATION_SURCHARGE_PAYABLE)
    components = tuple(_declared_amount(value) for value in surcharge_components(row))
    if sum(components) != _declared_amount(row.total_l1):
        raise _fail('附加税声明三项金额或合计事实不明确')
    result = []
    for expense, liability, amount in zip(
        (TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_EDUCATION, TAX_SURCHARGE_LOCAL_EDUCATION),
        (CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE),
        components):
        if amount > 0:
            result.extend(((expense, amount, Decimal(0)), (liability, Decimal(0), amount)))
    return result


def verify_declaration_voucher_lines(row, lines, *, reversal=False):
    """Verify actual layout against persisted tax facts, never total alone.

    For a reversal row is the proven *original* declaration (including the
    explicit accounting-period VAT case), not the new correction's amount.
    """
    if isinstance(row, VATDeclaration):
        from account_codes import VAT_UNPAID_TRANSFER, VAT_UNPAID
        amount = _declared_amount(row.vat_payable_l1)
        if amount <= 0:
            raise _fail('VAT转出申报未有明确正向应纳金额')
        expected = [(VAT_UNPAID_TRANSFER, amount, Decimal(0)), (VAT_UNPAID, Decimal(0), amount)]
    elif isinstance(row, SurchargeDeclaration):
        expected = _surcharge_lines(row)
    else:
        raise _fail('未知实际税声明类型')
    if reversal:
        expected = [(code, credit, debit) for code, debit, credit in expected]
    actual = [(line['account_code'], line['debit'], line['credit']) for line in lines]
    if not expected or Counter(actual) != Counter(expected):
        raise _fail('税凭证真实逐项科目与借贷金额和明确申报版本不一致')


def surcharge_original(db, account_id, period, existing):
    original = active_tax_move(db, account_id, EntityType.TAX_SURCHARGE.value, period)
    if existing is None:
        if original is not None:
            raise _fail('已存在附加税凭证但没有当前明确申报原件，待核，不新记第二张。')
        return None
    if bool(original) != bool(existing.total_l1 > 0):
        raise _fail('原附加税分项事实与有效凭证存在缺口，须先独立核对。')
    if original is not None:
        lines = db.query(AccountMoveLine, LedgerAccount.code).join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
            AccountMoveLine.move_id == original.id, LedgerAccount.ledger_id == original.ledger_id).all()
        verify_declaration_voucher_lines(existing, [{"account_code": code, "debit": line.debit_l2,
                                                   "credit": line.credit_l2} for line, code in lines])
    return original
