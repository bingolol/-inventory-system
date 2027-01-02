"""从已过账的原业务定位应付往来；不以订单编号充当交易方编号。"""
from decimal import Decimal

from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from errors import BusinessError, ErrorCode
from account_codes import ACCOUNTS_PAYABLE, OTHER_PAYABLES
from domain.ledger_sign import signed_by_side

# 固定资产采购凭证并存两种来源：直接路由（fixed_asset）与采购/收件路径
# （fixed_asset_purchase）；历史凭证不改，定位时同时兼容。
_FIXED_ASSET_SOURCES = (EntityType.FIXED_ASSET.value, EntityType.FIXED_ASSET_PURCHASE.value)

_SOURCE_MODELS_BY_ENTITY = {
    EntityType.PURCHASE_ORDER.value: (EntityType.PURCHASE_ORDER.value,),
    EntityType.EXPENSE.value: (EntityType.EXPENSE.value,),
    EntityType.FIXED_ASSET.value: _FIXED_ASSET_SOURCES,
}


def payable_partner(db, account_id, entity_type, entity_id):
    source_models = _SOURCE_MODELS_BY_ENTITY.get(entity_type)
    if not source_models:
        raise BusinessError(code=ErrorCode.SOURCE_PAYABLE_NOT_FOUND,
                            data={'entity_type': entity_type, 'entity_id': entity_id})
    from finance_integration import get_existing_ledger_id
    ledger_id = get_existing_ledger_id(db, account_id)
    line = db.query(AccountMoveLine).join(AccountMove).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
        AccountMove.ledger_id == ledger_id, AccountMove.source_type.in_(source_models),
        AccountMove.source_id == entity_id, AccountMove.state == 'posted',
        AccountMove.is_reversal == False, LedgerAccount.code == ACCOUNTS_PAYABLE, AccountMoveLine.credit_l2 > 0).first()
    if line is None:
        raise BusinessError(code=ErrorCode.SOURCE_PAYABLE_NOT_FOUND, data={'entity_type': entity_type, 'entity_id': entity_id})
    return line.partner_id, line.partner_type


def fixed_asset_purchase_payable(db, account_id, asset_id):
    """该资产已过账采购凭证的应付入账合计，按科目分桶（兼容两种来源）。

    返回 (公司应付 2202 贷方合计, 个人垫付 2241 贷方合计)；
    冲红凭证按借贷互换等额扣减，口径与余额表一致。
    """
    from finance_integration import get_existing_ledger_id
    ledger_id = get_existing_ledger_id(db, account_id)
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2,
                    AccountMoveLine.credit_l2).join(
        AccountMove, AccountMove.id == AccountMoveLine.move_id).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
        AccountMove.ledger_id == ledger_id, AccountMove.source_type.in_(_FIXED_ASSET_SOURCES),
        AccountMove.source_id == asset_id, AccountMove.state == 'posted',
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code.in_((ACCOUNTS_PAYABLE, OTHER_PAYABLES))).all()
    company = private = Decimal("0")
    for code, debit, credit in rows:
        # 原券贷方增加，冲红借方减少。按实际分录净额，而不是按红冲标记猜符号。
        amount = signed_by_side(Decimal(str(debit or 0)), Decimal(str(credit or 0)), "credit_net")
        if code == ACCOUNTS_PAYABLE:
            company += amount
        else:
            private += amount
    return company, private
