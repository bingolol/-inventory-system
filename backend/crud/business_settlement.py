"""从已过账的原业务定位应付往来；不以订单编号充当交易方编号。"""
import models
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from errors import BusinessError, ErrorCode


def payable_partner(db, account_id, entity_type, entity_id):
    source = {'purchase_order': 'purchase_order', 'expense': 'expense', 'fixed_asset': 'fixed_asset_purchase'}.get(entity_type)
    account = db.get(models.Account, account_id)
    line = db.query(AccountMoveLine).join(AccountMove).join(Ledger, Ledger.id == AccountMove.ledger_id).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
        Ledger.code == account.code, AccountMove.source_model == source,
        AccountMove.source_id == entity_id, AccountMove.state == 'posted',
        AccountMove.is_reversal == False, LedgerAccount.code == '2202', AccountMoveLine.credit_l2 > 0).first()
    if line is None or source is None:
        raise BusinessError(code=ErrorCode.SOURCE_PAYABLE_NOT_FOUND, data={'entity_type': entity_type, 'entity_id': entity_id})
    return line.partner_id, line.partner_type
