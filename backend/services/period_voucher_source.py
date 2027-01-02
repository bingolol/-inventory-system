"""Actual accounting period source identity, separate from any tax declaration."""
from domain.period_close_accounts import PERIOD_INCOME_CODES, PERIOD_EXPENSE_CODES
from datetime import date,datetime
from enums import AccountMoveState
from errors import BusinessError,ErrorCode
from models_finance import AccountPeriod,AccountMove,AccountMoveLine,LedgerAccount,AccountPartialReconcile
from operation_result import EntityType
from utils.period import period_bounds,period_hash

PERIOD_POST_SOURCES=frozenset((EntityType.VAT_EXEMPTION.value,EntityType.VAT_TRANSFER_OUT.value,
    EntityType.TAX_INCOME.value,EntityType.TAX_INCOME_REVERSAL.value,EntityType.PERIOD_CLOSE.value,EntityType.YEAR_CLOSE.value))
PERIOD_REVERSIBLE_SOURCES=frozenset((EntityType.VAT_EXEMPTION.value,EntityType.PERIOD_CLOSE.value,EntityType.YEAR_CLOSE.value))


def invalid(details):
    return BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':details})


def day_of(value):
    if isinstance(value,datetime):return value.date()
    if isinstance(value,date):return value
    return date.fromisoformat(str(value)[:10])


def require_period_row(db,ledger_id,period_id,period=None):
    if type(period_id) is not int or period_id<=0:
        raise invalid('会计派生凭证需明确真实会计期间ID')
    row=db.get(AccountPeriod,period_id)
    if row is None or row.ledger_id!=ledger_id or (period is not None and row.name!=period):
        raise invalid('会计期间与永久总账归属不一致')
    start,end=period_bounds(row.name)
    if row.date_start!=start or row.date_end!=end:
        raise invalid('实际会计期间起止日不一致')
    return row


def source_key_allowed(period,kind,identity):
    if kind==EntityType.PERIOD_CLOSE.value:return identity==period_hash(period,kind)
    if kind==EntityType.YEAR_CLOSE.value:return period.endswith('-12') and identity==period_hash(period,kind)
    if kind==EntityType.VAT_EXEMPTION.value:
        return identity in (period_hash(period,'monthly_exemption'),period_hash(period,'exemption'))
    if kind==EntityType.VAT_TRANSFER_OUT.value:return identity==period_hash(period,'vat_xfer')
    # IncomeTaxEngine's delta key contains actual same-direction sequence and
    # target amount. Its exact frozen source and amount are checked in each
    # actual child, not guessed from period_hash here.
    return kind in PERIOD_POST_SOURCES and type(identity) is int and identity>0


def require_period_voucher_source(db,ledger_id,kind,identity,period_id,actual_day,*,original_id=None):
    row=require_period_row(db,ledger_id,period_id)
    if kind not in PERIOD_POST_SOURCES or day_of(actual_day)!=row.date_end or not source_key_allowed(row.name,kind,identity):
        raise invalid('派生凭证类型、实际日期及所属会计期间不一致')
    if original_id is not None:
        if kind not in PERIOD_REVERSIBLE_SOURCES:
            raise invalid('该期间税务凭证不允许通用反月结冲销')
        original=db.get(AccountMove,original_id)
        validate_reopen_original(db,ledger_id,row.name,original,row.id)
        if original.source_type!=kind or original.source_id!=identity:
            raise invalid('反月结原凭证类型/来源键不一致')
    return row


def validate_reopen_original(db,ledger_id,period,move,period_id=None):
    """Legacy original may omit new period ID; exact typed hash/date/GL evidence required."""
    _,end=period_bounds(period)
    if (move is None or move.ledger_id!=ledger_id or move.state!='posted' or move.is_reversal
            or move.source_type not in PERIOD_REVERSIBLE_SOURCES or move.date_l1!=end
            or move.tax_declaration_id is not None or not source_key_allowed(period,move.source_type,move.source_id)
            or (move.account_period_id is not None and move.account_period_id!=period_id)):
        raise invalid('反月结需要实际同账/同月末/唯一原结转凭证；历史无法核实不猜')
    if move.source_type==EntityType.VAT_EXEMPTION.value and move.source_id!=period_hash(period,'monthly_exemption'):
        raise invalid('正式反月结仅处理尚未申报的明确月度VAT减免原券')
    # No ordinary tax or settlement voucher, cash, inventory, or unrelated
    # account may be disguised as a period-close reversal.
    from account_codes import VAT_SMALL_SCALE,NON_OPERATING_INCOME,PROFIT_FOR_YEAR,PROFIT_DISTRIBUTION
    lines=db.query(AccountMoveLine,LedgerAccount).join(LedgerAccount,LedgerAccount.id==AccountMoveLine.ledger_account_id).filter(
        AccountMoveLine.move_id==move.id,LedgerAccount.ledger_id==ledger_id).all()
    codes=[account.code for _line,account in lines]
    if len(lines)!=len(move.line_ids) or not lines:
        raise invalid('原结转凭证明细或总账归属不完整')
    if move.source_type==EntityType.PERIOD_CLOSE.value:
        allowed=lambda code: code==PROFIT_FOR_YEAR or any(code.startswith(prefix)
            for prefix in PERIOD_INCOME_CODES+PERIOD_EXPENSE_CODES)
        valid=all(allowed(code) for code in codes)
    elif move.source_type==EntityType.YEAR_CLOSE.value:
        valid=len(codes)==2 and set(codes)=={PROFIT_FOR_YEAR,PROFIT_DISTRIBUTION}
    else:
        valid=len(codes)==2 and set(codes)=={VAT_SMALL_SCALE,NON_OPERATING_INCOME}
    if not valid:
        raise invalid('原期间凭证含非本业务科目，禁止反月结冒充通用红冲')
    if any(line.debit_l2 is None or line.credit_l2 is None or min(line.debit_l2,line.credit_l2)<0
           or bool(line.debit_l2)==bool(line.credit_l2) for line,_account in lines):
        raise invalid('原期间凭证明细缺金额或借贷方向不明确')
    debit=sum(line.debit_l2 for line,_account in lines)
    credit=sum(line.credit_l2 for line,_account in lines)
    if debit<=0 or debit!=credit:
        raise invalid('原期间凭证借贷未平或缺金额，禁止自动反月结')
    ids=[line.id for line,_account in lines]
    if db.query(AccountPartialReconcile.id).filter(
        (AccountPartialReconcile.debit_move_id.in_(ids))|(AccountPartialReconcile.credit_move_id.in_(ids))).first():
        raise invalid('原期间凭证存在核销关系，需正式核对，禁止暗拆')
    reversals=db.query(AccountMove).filter_by(reversed_entry_id=move.id,state=AccountMoveState.POSTED,is_reversal=True).all()
    if len(reversals)>1 or any(r.ledger_id!=ledger_id or r.date_l1!=end or
            r.source_type!=move.source_type or r.source_id!=move.source_id for r in reversals):
        raise invalid('原期间凭证存在冲红来源或期间冲突')
    return move
